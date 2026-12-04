from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
from Core.color_calibration import LocalScannerPrototypeBank
from Core.commit_pipeline import commit_batches
from Core.undo_commit import (
    clean_orphan_collection_images,
    execute_undo_commit,
    list_committed_batches,
    load_commit_journal,
    preview_undo_commit,
    scan_orphan_collection_images,
)
from Core.undo_memory_routes import handle_undo_memory_http_request


def _make_img(
    path: Path,
    size: tuple[int, int] = (96, 144),
    color: tuple[int, int, int] = (40, 130, 220),
    fmt: str = "PNG",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color=color)
    im.save(path, format=fmt)
    return path


@pytest.fixture
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolates all 3-drive paths strictly into tmp_path (zero live touches)."""
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    archive_dir = tmp_path / "Archive"

    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    logs_root = base_dir / "Logs"
    daily_logs = logs_root / "Logs"
    labels_dir = inv_dir / "Labels"

    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scan_dir = set_lib / "Unprocessed_Cards" / "Raw_Scans"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"

    arc_scans = archive_dir / "Raw_Scans"
    arc_batches = archive_dir / "Committed_Batches"

    for d in (
        base_dir,
        data_dir,
        inv_dir,
        chk_dir,
        cache_dir,
        cache_sys,
        logs_root,
        daily_logs,
        labels_dir,
        batches_dir,
        input_dir,
        fallback_scan_dir,
        reviewed_dir,
        ref_dir,
        archive_dir,
        arc_scans,
        arc_batches,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    inv_file = inv_dir / "Inventory.csv"
    chk_file = chk_dir / "Master_Checklist.csv"

    attrs = {
        "BASE_DIR": base_dir,
        "DATA_DIR": data_dir,
        "CACHE_DIR": cache_dir,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_ROOT_DIR": logs_root,
        "DAILY_LOGS_ROOT": daily_logs,
        "LOGS_DIR": cache_sys,
        "INVENTORY_DIR": inv_dir,
        "INVENTORY_FILE": inv_file,
        "LABELS_OUTPUT_DIR": labels_dir,
        "CHECKLIST_DIR": chk_dir,
        "CHECKLIST_PATH": chk_file,
        "SET_CHECKLISTS_DIR": chk_dir / "Set_Checklists",
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": batches_dir,
        "INPUT_PATH": input_dir,
        "FALLBACK_SCAN_PATH": fallback_scan_dir,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "REFERENCE_TEMPLATES_DIR": ref_dir,
        "ARCHIVE_DIR": archive_dir,
        "ARCHIVE_SCAN_PATH": arc_scans,
        "PROCESSED_ARCHIVE_DIR": arc_batches,
    }
    for mod in (cfg, db):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", cache_sys / "job_state_ingest_inventory.json")
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", cache_sys / "job_log_ingest_inventory.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", cache_sys / "active_job_terminal.log")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(
        "Core.sales_engine.recalculate_sales_strategy_from_cache",
        lambda **_kw: {"success": True, "summary": {}},
    )
    monkeypatch.setattr("Core.vision_grader.invalidate_all_visual_caches", lambda **_kw: {})

    return {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "inv_dir": inv_dir,
        "inv_file": inv_file,
        "cache_dir": cache_dir,
        "cache_sys": cache_sys,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "reviewed_dir": reviewed_dir,
        "arc_scans": arc_scans,
        "arc_batches": arc_batches,
    }


def _seed_batch_manifest(env: dict[str, Path], batch_name: str, rows: list[dict]) -> Path:
    bdir = env["batches_dir"] / batch_name
    bdir.mkdir(parents=True, exist_ok=True)
    man_cols = list(cfg.BATCH_MANIFEST_COLUMNS)
    for r in rows:
        for k in r.keys():
            if k not in man_cols:
                man_cols.append(k)
    norm_rows = []
    for r in rows:
        rec = {c: "" for c in man_cols}
        rec.update(r)
        norm_rows.append(rec)
    pd.DataFrame(norm_rows, columns=man_cols).to_csv(
        bdir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
    )
    return bdir


# ==============================================================================
# 1. JOURNALED COMMIT -> PREVIEW -> UNDO (`restore_raw_for_reprocess`)
# ==============================================================================
def test_journaled_commit_and_undo_restore_raw_for_reprocess(sandbox_env: dict[str, Path]):
    # Batch 1: valid keeper card (#1 Aaron Judge, Copy 1)
    b_keep = _seed_batch_manifest(
        sandbox_env,
        "Keeper_Batch",
        [
            {
                "SKU": "1000001",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Front_File": "k_f.png",
                "Back_File": "k_b.png",
            }
        ],
    )
    _make_img(b_keep / "k_f.png")
    _make_img(b_keep / "k_b.png")
    res_keep = commit_batches(["Keeper_Batch"], move_images=True, wait_phase2=True)
    assert res_keep["success"] is True

    # Batch 2: mis-identified batch with raw Incoming_Scans + duplicate Judge card (bumps Copy_Number)
    raw_in_dir = sandbox_env["input_dir"] / "Bad_Scan_Run"
    _make_img(raw_in_dir / "scan_0001.png", color=(200, 30, 30))
    _make_img(raw_in_dir / "scan_0002.png", color=(30, 200, 30))

    b_bad = _seed_batch_manifest(
        sandbox_env,
        "Bad_Scan_Run",
        [
            {
                "SKU": "1000002",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Front_File": "bad1_f.png",
                "Back_File": "bad1_b.png",
                "Source_PDF": "scan_0001.png+scan_0002.png",
            },
            {
                "SKU": "1000003",
                "Set": "2025 Topps Stadium Club Baseball",
                "Subset_Parallel": "Red Foil",
                "Card_Number": "#50",
                "Player": "Misidentified Player",
                "Front_File": "bad2_f.png",
                "Back_File": "bad2_b.png",
            },
        ],
    )
    _make_img(b_bad / "bad1_f.png")
    _make_img(b_bad / "bad1_b.png")
    _make_img(b_bad / "bad2_f.png")
    _make_img(b_bad / "bad2_b.png")
    (b_bad / "batch_ingest_report.json").write_text(
        json.dumps({"batch_name": "Bad_Scan_Run", "source_folder": str(raw_in_dir)}),
        encoding="utf-8",
    )

    res_bad = commit_batches(["Bad_Scan_Run"], move_images=True, wait_phase2=True)
    assert res_bad["success"] is True
    assert not raw_in_dir.exists()
    assert (sandbox_env["arc_scans"] / "Bad_Scan_Run").is_dir()

    # Verify Scanner_Prototypes already recorded by Phase 2 (128-d) + add an unrelated F1 prototype
    proto_dir = sandbox_env["cache_dir"] / "Scanner_Prototypes"
    bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
    emb_dim = int(bank._embeddings[0].shape[0]) if bank._embeddings else 128
    rng = np.random.default_rng(42)
    bank.record_confirmed_card(
        set_name="2026 Topps Chrome Formula 1",
        subset_name="Gold Refractor",
        scanner_source="local_scanner",
        border_embedding=rng.normal(size=(emb_dim,)).astype(np.float32),
        auto_save=True,
    )
    meta_sets_before = {m["set_name"] for m in LocalScannerPrototypeBank(storage_dir=proto_dir)._meta}
    assert "2025 Topps Stadium Club Baseball" in meta_sets_before
    assert "2026 Topps Chrome Formula 1" in meta_sets_before

    # Verify commit journal recorded Phase 1 & Phase 2 metadata
    journal = load_commit_journal()
    assert len(journal) == 2
    bad_j = [e for e in journal if e["source_batch"] == "Bad_Scan_Run"][0]
    assert bad_j["skus"] == ["1000002", "1000003"]
    assert bad_j["raw_archive_path"] != ""
    assert bad_j["batch_archive_path"] != ""

    # HTTP GET /api/inventory/committed-batches
    st_list, list_resp = handle_undo_memory_http_request("GET", "/api/inventory/committed-batches")
    assert st_list == 200 and list_resp["ok"] is True
    by_sb = {b["source_batch"]: b for b in list_resp["batches"]}
    assert "Bad_Scan_Run" in by_sb
    assert by_sb["Bad_Scan_Run"]["is_journaled"] is True
    assert by_sb["Bad_Scan_Run"]["sku_count"] == 2
    assert by_sb["Bad_Scan_Run"]["raw_archive_available"] is True

    # HTTP POST /api/inventory/undo-commit/preview (dry-run)
    st_prev, prev_resp = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/undo-commit/preview",
        payload={"source_batch": "Bad_Scan_Run", "mode": "restore_raw_for_reprocess"},
    )
    assert st_prev == 200 and prev_resp["ok"] is True
    assert prev_resp["sku_count"] == 2
    assert prev_resp["image_count"] == 4
    assert prev_resp["raw_archive_available"] is True
    assert prev_resp["prototype_count"] >= 1
    assert len(db.load_inventory_df()) == 3  # Dry-run did not mutate Inventory.csv

    # HTTP POST /api/inventory/undo-commit (`restore_raw_for_reprocess`)
    cache_cleared_calls: list[str] = []
    srv_ctx = {"clear_hub_caches": lambda m: cache_cleared_calls.append(m)}
    st_undo, undo_resp = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/undo-commit",
        payload={"source_batch": "Bad_Scan_Run", "mode": "restore_raw_for_reprocess"},
        server_context=srv_ctx,
    )
    assert st_undo == 200 and undo_resp["success"] is True
    assert undo_resp["removed_sku_count"] == 2
    assert set(undo_resp["removed_skus"]) == {"1000002", "1000003"}
    assert undo_resp["cleaned_images_count"] == 4
    assert undo_resp["prototypes_purged"] >= 1
    assert cache_cleared_calls == ["inventory"]

    # Backup .bak.csv exists with all 3 original rows
    bak_path = Path(undo_resp["backup_path"])
    assert bak_path.is_file() and bak_path.name.endswith(".bak.csv")
    assert len(pd.read_csv(bak_path, dtype=str)) == 3

    # Inventory.csv now has only Keeper_Batch SKU 1000001 with Copy_Number == 1
    rem_df = db.load_inventory_df()
    assert len(rem_df) == 1
    assert rem_df.iloc[0]["SKU"] == "1000001"
    assert rem_df.iloc[0]["Copy_Number"] == "1"

    # Raw scans moved back to Incoming_Scans
    restored_raw = Path(undo_resp["restored_raw_path"])
    assert restored_raw == sandbox_env["input_dir"] / "Bad_Scan_Run"
    assert (restored_raw / "scan_0001.png").is_file()
    assert (restored_raw / "scan_0002.png").is_file()

    # Stadium Club _My_Collection images & poisoned prototype purged; F1 prototype untouched
    assert not (sandbox_env["reviewed_dir"] / "2025_Topps_Stadium_Club_Baseball").exists()
    reloaded_bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
    assert len(reloaded_bank) == 1
    assert reloaded_bank._meta[0]["set_name"] == "2026 Topps Chrome Formula 1"

    # Undone batch no longer listed as active
    after_list = list_committed_batches()
    assert "Bad_Scan_Run" not in {b["source_batch"] for b in after_list["batches"]}


# ==============================================================================
# 2. HISTORICAL PRE-JOURNAL BATCHES (`170740` [29 CARDS] & `145542` [118 CARDS])
# ==============================================================================
def test_historical_pre_journal_batches_29_and_118_cards_both_modes(sandbox_env: dict[str, Path]):
    b_29 = "Toploaders_-_12022026_-_170740"
    b_118 = "Toploaders_-_12022026_-_145542"

    inv_rows: list[dict[str, str]] = []
    set_29 = "2025 Topps Stadium Club Baseball"
    set_118 = "2026 Topps Baseball"
    dir_29 = sandbox_env["reviewed_dir"] / cfg.sanitize_filename_part(set_29)
    dir_118 = sandbox_env["reviewed_dir"] / cfg.sanitize_filename_part(set_118)

    # Seed 29 historical rows for Toploaders_-_12022026_-_170740 (NO commit_history.json!)
    for i in range(1, 30):
        sku = f"{1001000 + i:07d}"
        fn_f, fn_b, _ = cfg.build_card_image_filenames(set_29, "Base", str(i), f"Player {i}", sku, ext=".jpg")
        _make_img(dir_29 / fn_f, fmt="JPEG")
        _make_img(dir_29 / fn_b, fmt="JPEG")
        rec = {col: "" for col in db.EFFECTIVE_INVENTORY_COLUMNS}
        rec.update({
            "SKU": sku,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": set_29,
            "Subset": "Base",
            "Card Number": str(i),
            "Player": f"Player {i}",
            "Copy_Number": "1",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Source_Batch": b_29,
            "Date_Added": "2026-12-02",
            "Front_File": fn_f,
            "Back_File": fn_b,
        })
        inv_rows.append(rec)

    # Seed 118 historical rows for Toploaders_-_12022026_-_145542 (NO commit_history.json, NO Committed_Batches archive!)
    for i in range(1, 119):
        sku = f"{1002000 + i:07d}"
        fn_f, fn_b, _ = cfg.build_card_image_filenames(set_118, "Gold Foil", str(i), f"Star {i}", sku, ext=".jpg")
        _make_img(dir_118 / fn_f, fmt="JPEG")
        _make_img(dir_118 / fn_b, fmt="JPEG")
        rec = {col: "" for col in db.EFFECTIVE_INVENTORY_COLUMNS}
        rec.update({
            "SKU": sku,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": set_118,
            "Subset": "Gold Foil",
            "Card Number": str(i),
            "Player": f"Star {i}",
            "Print Run": "/50",
            "Copy_Number": "1",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Source_Batch": b_118,
            "Date_Added": "2026-12-02",
            "Front_File": fn_f,
            "Back_File": fn_b,
        })
        inv_rows.append(rec)

    db.save_inventory_df(pd.DataFrame(inv_rows, columns=db.EFFECTIVE_INVENTORY_COLUMNS))
    assert not (sandbox_env["inv_dir"] / "commit_history.json").exists()

    # Seed archived raw scan folder with spaces + collision timestamp suffix for 170740
    arc_raw_29 = sandbox_env["arc_scans"] / "Toploaders - 12022026 - 170740_20261202_171500"
    _make_img(arc_raw_29 / "raw_front_01.jpg", fmt="JPEG")
    _make_img(arc_raw_29 / "raw_back_01.jpg", fmt="JPEG")

    # Seed Scanner_Prototypes for Stadium Club Base
    proto_dir = sandbox_env["cache_dir"] / "Scanner_Prototypes"
    bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
    bank.record_confirmed_card(
        set_name=set_29,
        subset_name="Base",
        scanner_source="adf:toploader",
        border_embedding=np.ones((32,), dtype=np.float32),
        auto_save=True,
    )

    # 1. Both historical batches discovered cleanly
    listed = list_committed_batches()
    by_sb = {b["source_batch"]: b for b in listed["batches"]}
    assert by_sb[b_29]["is_journaled"] is False
    assert by_sb[b_29]["sku_count"] == 29
    assert by_sb[b_29]["raw_archive_available"] is True
    assert by_sb[b_118]["is_journaled"] is False
    assert by_sb[b_118]["sku_count"] == 118
    assert by_sb[b_118]["collection_images_found"] == 236

    # 2. Undo 29-card batch via Mode 1 (`restore_raw_for_reprocess`)
    prev_29 = preview_undo_commit(b_29, mode="restore_raw_for_reprocess")
    assert prev_29["sku_count"] == 29
    assert prev_29["image_count"] == 58
    assert prev_29["can_restore_raw"] is True

    res_29 = execute_undo_commit(b_29, mode="restore_raw_for_reprocess")
    assert res_29["success"] is True
    assert res_29["removed_sku_count"] == 29
    assert res_29["cleaned_images_count"] == 58
    assert res_29["prototypes_purged"] == 1
    assert Path(res_29["backup_path"]).is_file()
    assert Path(res_29["restored_raw_path"]).is_dir()
    assert (Path(res_29["restored_raw_path"]) / "raw_front_01.jpg").is_file()
    assert len(db.load_inventory_df()) == 118

    # 3. Undo 118-card batch via Mode 2 (`restore_to_review_batch` with manifest reconstruction!)
    prev_118 = preview_undo_commit(b_118, mode="restore_to_review_batch")
    assert prev_118["sku_count"] == 118
    assert prev_118["batch_archive_available"] is False
    assert prev_118["can_restore_review_batch"] is True

    res_118 = execute_undo_commit(b_118, mode="restore_to_review_batch")
    assert res_118["success"] is True
    assert res_118["removed_sku_count"] == 118
    assert res_118["cleaned_images_count"] == 236
    assert len(db.load_inventory_df()) == 0

    restored_bdir = Path(res_118["restored_batch_path"])
    assert restored_bdir == sandbox_env["batches_dir"] / b_118
    assert not (restored_bdir / "_COMMITTED.lock").exists()
    assert not (restored_bdir / ".committed_skus.json").exists()

    rebuilt_man = pd.read_csv(restored_bdir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert len(rebuilt_man) == 118
    assert rebuilt_man.iloc[0]["Subset_Parallel"] == "Gold Foil"
    assert (restored_bdir / rebuilt_man.iloc[0]["Front_File"]).is_file()
    assert (restored_bdir / rebuilt_man.iloc[0]["Back_File"]).is_file()

    rebuilt_meta = json.loads((restored_bdir / "batch_items_metadata.json").read_text(encoding="utf-8"))
    assert len(rebuilt_meta) == 118


# ==============================================================================
# 3. RESTORE TO REVIEW BATCH WITH ARCHIVED COMMITTED_BATCHES FOLDER -> RE-COMMIT
# ==============================================================================
def test_restore_to_review_batch_from_archive_and_recommit(sandbox_env: dict[str, Path]):
    bdir = _seed_batch_manifest(
        sandbox_env,
        "Review_Roundtrip",
        [
            {
                "SKU": "1005001",
                "Set": "2026 Topps Allen & Ginter Baseball",
                "Subset_Parallel": "Mini A&G Back",
                "Card_Number": "#12",
                "Player": "Shohei Ohtani",
                "Front_File": "ohtani_f.png",
                "Back_File": "ohtani_b.png",
            }
        ],
    )
    _make_img(bdir / "ohtani_f.png")
    _make_img(bdir / "ohtani_b.png")

    c1 = commit_batches(["Review_Roundtrip"], move_images=True, wait_phase2=True)
    assert c1["success"] is True
    assert not bdir.exists()
    assert (sandbox_env["arc_batches"] / "Review_Roundtrip").is_dir()

    undo_res = execute_undo_commit("Review_Roundtrip", mode="restore_to_review_batch")
    assert undo_res["success"] is True
    assert bdir.is_dir()
    assert not (bdir / "_COMMITTED.lock").exists()
    assert not (bdir / ".committed_skus.json").exists()
    assert len(db.load_inventory_df()) == 0

    # Batch can immediately be re-committed cleanly without duplicate-SKU skip!
    c2 = commit_batches(["Review_Roundtrip"], move_images=True, wait_phase2=True)
    assert c2["success"] is True
    assert c2["committed_cards"] == 1
    assert len(db.load_inventory_df()) == 1


# ==============================================================================
# 4. ORPHAN `_My_Collection` SCANNER & CLEANER (QUARANTINE + DELETE + SAFETY)
# ==============================================================================
def test_orphan_collection_images_scan_and_clean(sandbox_env: dict[str, Path]):
    set_name = "2026 Topps Baseball"
    sdir = sandbox_env["reviewed_dir"] / cfg.sanitize_filename_part(set_name)

    # 1 live card in Inventory.csv + its _Raw_Originals sidecar (MUST NEVER be flagged/cleaned)
    live_f, live_b, _ = cfg.build_card_image_filenames(set_name, "Base", "7", "Bobby Witt Jr", "1007001", ext=".png")
    live_f_p = _make_img(sdir / live_f)
    live_b_p = _make_img(sdir / live_b)
    live_raw_sidecar = _make_img(sdir / "_Raw_Originals" / live_f)

    rec = {col: "" for col in db.EFFECTIVE_INVENTORY_COLUMNS}
    rec.update({
        "SKU": "1007001",
        "Status": "In Stock",
        "Set": set_name,
        "Subset": "Base",
        "Card Number": "7",
        "Player": "Bobby Witt Jr",
        "Source_Batch": "Good_Commit",
        "Front_File": live_f,
        "Back_File": live_b,
        "Print Label": "Yes",
    })
    db.save_inventory_df(pd.DataFrame([rec], columns=db.EFFECTIVE_INVENTORY_COLUMNS))

    # Interrupted commit (`Penny_Sleeves_-_12022026_-_181743`) left 3 orphan images in _My_Collection
    _seed_batch_manifest(
        sandbox_env,
        "Penny_Sleeves_-_12022026_-_181743",
        [{"SKU": "1009901", "Set": set_name, "Subset_Parallel": "Base", "Card_Number": "88", "Player": "Paul Skenes"}],
    )
    orph_1_fn, orph_2_fn, _ = cfg.build_card_image_filenames(set_name, "Base", "88", "Paul Skenes", "1009901", ext=".png")
    orph_1 = _make_img(sdir / orph_1_fn)
    orph_2 = _make_img(sdir / orph_2_fn)
    orph_3 = _make_img(sdir / "1009902_F.jpg", fmt="JPEG")

    # HTTP GET /api/dev/orphan-collection-images
    st_scan, scan = handle_undo_memory_http_request("GET", "/api/dev/orphan-collection-images")
    assert st_scan == 200 and scan["ok"] is True
    assert scan["orphan_count"] == 3
    orphan_names = {o["filename"] for o in scan["orphans"]}
    assert orphan_names == {orph_1_fn, orph_2_fn, "1009902_F.jpg"}
    by_fn = {o["filename"]: o for o in scan["orphans"]}
    assert by_fn[orph_1_fn]["source_batch_hint"] == "Penny_Sleeves_-_12022026_-_181743"

    # Dry-run preview mutates nothing
    dry = clean_orphan_collection_images(dry_run=True, action="quarantine")
    assert dry["dry_run"] is True
    assert dry["would_clean_count"] == 3
    assert dry["cleaned_count"] == 0
    assert orph_1.is_file() and orph_2.is_file() and orph_3.is_file()

    # Quarantine first 2 orphans (plus attempt to sneak live_f_p & outside path -> MUST be ignored!)
    outside_dummy = _make_img(sandbox_env["base_dir"] / "outside_keep.png")
    st_q, q_res = handle_undo_memory_http_request(
        "POST",
        "/api/dev/orphan-collection-images/clean",
        payload={
            "dry_run": False,
            "action": "quarantine",
            "paths": [str(orph_1), str(orph_2), str(live_f_p), str(outside_dummy)],
        },
    )
    assert st_q == 200 and q_res["ok"] is True
    assert q_res["cleaned_count"] == 2
    assert q_res["remaining_orphan_count"] == 1
    assert not orph_1.exists() and not orph_2.exists()
    q_dir = Path(q_res["quarantine_dir"])
    assert (q_dir / cfg.sanitize_filename_part(set_name) / orph_1_fn).is_file()

    # Live inventory files & outside file 100% untouched
    assert live_f_p.is_file() and live_b_p.is_file() and live_raw_sidecar.is_file()
    assert outside_dummy.is_file()

    # Delete remaining orphan
    st_d, d_res = handle_undo_memory_http_request(
        "POST",
        "/api/dev/orphan-collection-images/clean",
        payload={"dry_run": False, "action": "delete"},
    )
    assert st_d == 200 and d_res["cleaned_count"] == 1
    assert d_res["remaining_orphan_count"] == 0
    assert not orph_3.exists()
    assert scan_orphan_collection_images()["orphan_count"] == 0
    assert live_f_p.is_file() and live_b_p.is_file()
