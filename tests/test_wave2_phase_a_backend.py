"""
Wave 2 Phase A Backend Regression & Integration Suite (Isolated tmp_path / Sandbox Only).
Covers Items 1-7:
  1. Multifeed allowlist persistence, PIL.Image post-OCR skip, SKU reuse without counter decrement,
     tightened duplicate_stat_table_headers, and explicit restore/delete counts.
  2. apply_manifest_overrides_and_rename guarding against boolean literal Subset="True"
     and preserving Centering_Manual_Override / boolean Manual_Override.
  3. Bulk Edit case-only Set rename + NTFS 2-step case-safe rename + reload persistence.
  4. Template lookup no-substitution on Base/missing-checklist-pair (#SMLB-56) + zero PIL.Image.open in Rule 3.
  5. Phase 1 commit scoped O(K) Copy_Number (zero rglob("*")) + deferred Phase 2 sales strategy.
  6. Unified /api/jobs/live background + Phase-2 tasks, non-poisoning /api/lanes ETag,
     Copy_Number single-flight + cooldown, auto_clean_on_rebuild=False + cached preview,
     lock-safe active_job_terminal.log rotation, _slice_mode presweep tombstone, and zero fitz imports.
  7. POST /api/batches/stack-selected across all 4 selection combinations.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_card_img(path: Path, size: tuple[int, int] = (250, 350), rgb: tuple[int, int, int] = (200, 210, 220)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    Image.fromarray(arr).save(path, format="JPEG", quality=90)
    return path


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "HubBase"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    for d in (
        base_dir / "Data",
        base_dir / "Cache" / "Inventory",
        base_dir / "Cache" / "System",
        base_dir / "Cache" / "Library",
        base_dir / "Logs",
        set_lib / "_My_Collection",
        set_lib / "Unprocessed_Cards" / "Batches",
        set_lib / "Unprocessed_Cards" / "Incoming_Scans",
        set_lib / "Reference_Library",
        set_lib / "Checklists" / "Set_Checklists",
        archive_dir / "Raw_Scans",
        archive_dir / "Committed_Batches",
        vault_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")

    import Core.config as cfg
    import Core.database as db

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir, raising=False)
    monkeypatch.setattr(cfg, "DATA_DIR", base_dir / "Data", raising=False)
    monkeypatch.setattr(cfg, "CACHE_DIR", base_dir / "Cache", raising=False)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", base_dir / "Cache" / "System", raising=False)
    monkeypatch.setattr(cfg, "CACHE_INVENTORY_DIR", base_dir / "Cache" / "Inventory", raising=False)
    monkeypatch.setattr(cfg, "LOGS_DIR", base_dir / "Logs", raising=False)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", base_dir / "Data" / "Inventory.csv", raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", base_dir / "Data" / "Master_Checklist.csv", raising=False)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_lib / "Checklists" / "Set_Checklists", raising=False)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", set_lib, raising=False)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", set_lib / "_My_Collection", raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", set_lib / "Unprocessed_Cards" / "Batches", raising=False)
    monkeypatch.setattr(cfg, "INPUT_PATH", set_lib / "Unprocessed_Cards" / "Incoming_Scans", raising=False)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", set_lib / "Reference_Library", raising=False)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", archive_dir, raising=False)
    monkeypatch.setattr(cfg, "ARCHIVE_SCAN_PATH", archive_dir / "Raw_Scans", raising=False)
    monkeypatch.setattr(cfg, "PROCESSED_ARCHIVE_DIR", archive_dir / "Committed_Batches", raising=False)

    monkeypatch.setattr(db, "BATCHES_DIR", set_lib / "Unprocessed_Cards" / "Batches", raising=False)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", set_lib / "_My_Collection", raising=False)
    monkeypatch.setattr(db, "INPUT_PATH", set_lib / "Unprocessed_Cards" / "Incoming_Scans", raising=False)
    monkeypatch.setattr(db, "INVENTORY_FILE", base_dir / "Data" / "Inventory.csv", raising=False)
    monkeypatch.setattr(db, "CHECKLIST_PATH", base_dir / "Data" / "Master_Checklist.csv", raising=False)
    monkeypatch.setattr(db, "REFERENCE_TEMPLATES_DIR", set_lib / "Reference_Library", raising=False)
    monkeypatch.setattr(db, "ARCHIVE_SCAN_PATH", archive_dir / "Raw_Scans", raising=False)
    monkeypatch.setattr(db, "PROCESSED_ARCHIVE_DIR", archive_dir / "Committed_Batches", raising=False)
    monkeypatch.setattr(db, "CACHE_DIR", base_dir / "Cache", raising=False)
    monkeypatch.setattr(db, "LOGS_DIR", base_dir / "Logs", raising=False)

    return {
        "base": base_dir,
        "set_lib": set_lib,
        "batches": set_lib / "Unprocessed_Cards" / "Batches",
        "incoming": set_lib / "Unprocessed_Cards" / "Incoming_Scans",
        "reviewed": set_lib / "_My_Collection",
        "templates": set_lib / "Reference_Library",
        "set_checklists": set_lib / "Checklists" / "Set_Checklists",
        "archive": archive_dir,
    }


def _write_batch_manifest(batch_dir: Path, rows: list[dict[str, str]]) -> Path:
    from Core.config import BATCH_MANIFEST_COLUMNS
    from Core.copy_stacker import STACK_MANIFEST_COLUMNS
    from Core.review_api_helpers import write_manifest_csv_rows

    batch_dir.mkdir(parents=True, exist_ok=True)
    cols = list(BATCH_MANIFEST_COLUMNS)
    for c in list(STACK_MANIFEST_COLUMNS) + ["Stack_Detached", "Centering_Manual_Override"]:
        if c not in cols:
            cols.append(c)
    norm_rows = [{k: str(r.get(k, "") or "") for k in cols} for r in rows]
    man_p = batch_dir / "Batch_Inventory_Manifest.csv"
    write_manifest_csv_rows(man_p, cols, norm_rows)
    return man_p


# ==============================================================================
# ITEM 1: Multifeed allowlist, PIL.Image skip, SKU reuse, OCR false positives
# ==============================================================================
def test_item1_multifeed_allowlist_and_ocr_false_positive_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.multifeed_detector as md
    import Core.global_scan_queue as gsq
    import Core.database as db

    # 1A. Legitimate single-card back with header + totals row AND Minor/Major two-block back must NOT trip conf=0.91
    f_img = Image.new("RGB", (250, 350), (220, 220, 220))
    b_img = Image.new("RGB", (250, 350), (230, 230, 230))
    legit_ocr_header_plus_totals = (
        "2026 TOPPS BASEBALL\n"
        "#123 JUAN SOTO\n"
        "MAJOR LEAGUE BATTING RECORD\n"
        "2024 NYY .288 41 109\n"
        "2025 NYM .295 43 112\n"
        "MAJ. LEA. TOTALS .287 244 703\n"
    )
    res_single = md.detect_multifeed_pair(f_img, b_img, back_ocr_text=legit_ocr_header_plus_totals)
    assert res_single["is_multifeed"] is False

    legit_minor_major = (
        "MINOR LEAGUE BATTING RECORD\n"
        "2023 AAA .302 22 80\n"
        "MAJOR LEAGUE BATTING RECORD\n"
        "2024 MLB .275 18 65\n"
        "CAREER TOTALS .280 40 145\n"
    )
    res_two_blk = md.detect_multifeed_pair(f_img, b_img, back_ocr_text=legit_minor_major)
    assert res_two_blk["is_multifeed"] is False

    # Genuine double-feed with TWO separated MAJ. LEA. TOTALS AND seam/geometry still triggers
    dup_totals_ocr = (
        "MAJOR LEAGUE BATTING RECORD\n"
        "2024 NYY .288\n"
        "MAJ. LEA. TOTALS .287\n"
        "SECOND CARD\n"
        "MAJOR LEAGUE BATTING RECORD\n"
        "2024 LAD .310\n"
        "MAJ. LEA. TOTALS .305\n"
    )
    res_dup = md.detect_multifeed_pair(
        Image.new("RGB", (300, 300), (220, 220, 220)),  # extreme square overlap geometry
        Image.new("RGB", (300, 300), (220, 220, 220)),
        back_ocr_text=dup_totals_ocr,
    )
    assert res_dup["is_multifeed"] is True

    # 1B. Allowlist persists across PIL.Image post-OCR calls
    fp = _make_card_img(paths["incoming"] / "BatchA" / "PS_0001.jpg")
    bp = _make_card_img(paths["incoming"] / "BatchA" / "PS_0002.jpg")
    md.add_multifeed_allowlist_entries(
        [{"batch_name": "BatchA", "front_path": fp, "back_path": bp, "source_key": "PS_0001.jpg", "sku": "1000055"}]
    )
    res_wl = md.detect_multifeed_pair(
        Image.new("RGB", (300, 300), (220, 220, 220)),
        Image.new("RGB", (300, 300), (220, 220, 220)),
        back_ocr_text=dup_totals_ocr,
        source_paths=(fp, bp),
        source_key="PS_0001.jpg",
        batch_name="BatchA",
        sku="1000055",
    )
    assert res_wl["is_multifeed"] is False
    assert res_wl["reason"] == "user_restored_whitelist"

    # 1C. Restore reuses preassigned_sku without incrementing or decrementing global SKU counter & returns succeeded/failed/errors
    db_p = paths["base"] / "Cache" / "System" / "global_scan_queue.sqlite3"
    gsq.init_queue_db(db_p)
    q_dir = paths["batches"] / "_Quarantine_Multifeeds" / "BatchA"
    qf = _make_card_img(q_dir / "PS_0010.jpg")
    qb = _make_card_img(q_dir / "PS_0011.jpg")
    manifest = [
        {
            "id": "BatchA::PS_0010.jpg",
            "batch_name": "BatchA",
            "front_file": "PS_0010.jpg",
            "back_file": "PS_0011.jpg",
            "source_key": "PS_0010.jpg",
            "reason": "duplicate_stat_table_headers",
            "signals": ["duplicate_back_structure"],
            "confidence": 0.91,
        }
    ]
    (paths["batches"] / "_Quarantine_Multifeeds" / ".BatchA_quarantine_manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    conn = gsq._open_queue_db(db_p, ensure_schema=True)
    conn.execute(
        "INSERT INTO scan_batches (batch_name, folder_path, out_dir, batting_order, status, total_cards, first_sku, last_sku, created_at, updated_at) "
        "VALUES ('BatchA', ?, ?, 1, 'running', 1, '1000100', '1000100', 1.0, 1.0)",
        (str(paths["incoming"] / "BatchA"), str(paths["batches"] / "BatchA")),
    )
    conn.execute(
        "INSERT INTO scan_card_items (batch_name, batting_order, scan_index, preassigned_sku, source_key, unit_json, status) "
        "VALUES ('BatchA', 1, 0, '1000100', 'PS_0010.jpg', '{}', 'quarantined_multifeed')",
    )
    conn.commit()
    conn.close()

    # Advance global counter past 1000100 concurrently
    higher_sku = db.reserve_next_sku_int(1)
    assert higher_sku >= 1000001
    hw_before = db._read_persisted_sku_high_water()

    rest_res = gsq.restore_quarantined_multifeeds(
        ["BatchA::PS_0010.jpg", "BatchA::MISSING.jpg"],
        batches_dir=paths["batches"],
        input_dir=paths["incoming"],
        inventory_path=paths["base"] / "Data" / "Inventory.csv",
        start_workers=False,
        db_path=db_p,
    )
    assert rest_res["succeeded"] == 1
    assert rest_res["failed"] == 1
    assert len(rest_res["errors"]) == 1
    assert rest_res["reserved_skus"] == ["1000100"]  # Reused original preassigned_sku!
    assert db._read_persisted_sku_high_water() == hw_before  # Never decremented!

    del_res = gsq.delete_quarantined_multifeeds(
        ["BatchA::MISSING2.jpg"],
        batches_dir=paths["batches"],
        archive_dir=paths["archive"],
        db_path=db_p,
    )
    assert del_res["succeeded"] == 0
    assert del_res["failed"] == 1
    assert len(del_res["errors"]) == 1


# ==============================================================================
# ITEM 2: apply_manifest_overrides_and_rename must NOT overwrite Subset with "True"
# ==============================================================================
def test_item2_apply_overrides_never_overwrites_subset_with_true(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.database as db

    b_dir = paths["batches"] / "BatchSubTest"
    f_orig = _make_card_img(b_dir / "2026_Topps_Baseball_[Base]_#1_Aaron_Judge_1019644_F.jpg")
    b_orig = _make_card_img(b_dir / "2026_Topps_Baseball_[Base]_#1_Aaron_Judge_1019644_B.jpg")
    _write_batch_manifest(
        b_dir,
        [
            {
                "Scan_Order": "1",
                "SKU": "1019644",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Front_File": f_orig.name,
                "Back_File": b_orig.name,
                "Manual_Override": "True",
                "Centering_Manual_Override": "True",
            }
        ],
    )

    res_df, _, _ = db.apply_manifest_overrides_and_rename(b_dir, defer_renames=False)
    assert res_df.loc[0, "Subset_Parallel"] == "Base"
    assert res_df.loc[0, "Manual_Override"] == "True"
    assert "Centering_Manual_Override" in res_df.columns
    assert res_df.loc[0, "Centering_Manual_Override"] == "True"
    assert "_[True]_" not in res_df.loc[0, "Front_File"]
    assert (b_dir / res_df.loc[0, "Front_File"]).is_file()


# ==============================================================================
# ITEM 3: Bulk Edit case-only Set rename + NTFS 2-step rename + reload
# ==============================================================================
def test_item3_bulk_edit_case_only_set_rename_persists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.config as cfg
    import Core.review_api_helpers as rah

    # 3A. NTFS-safe 2-step case-only file rename
    f_low = _make_card_img(tmp_path / "2026_topps_baseball_[Base]_#1_Aaron_Judge_1000001_F.jpg")
    f_cap = tmp_path / "2026_Topps_Baseball_[Base]_#1_Aaron_Judge_1000001_F.jpg"
    assert cfg.case_safe_rename_path(f_low, f_cap) is True
    names_on_disk = [e.name for e in os.scandir(tmp_path)]
    assert f_cap.name in names_on_disk

    # 3B. bulk_update_batch_cards case-only Set edit persists & renames materialized files
    b_dir = paths["batches"] / "CaseBatch"
    bf_low = _make_card_img(b_dir / "2026_topps_baseball_[Base]_#1_Aaron_Judge_1000002_F.jpg")
    bb_low = _make_card_img(b_dir / "2026_topps_baseball_[Base]_#1_Aaron_Judge_1000002_B.jpg")
    _write_batch_manifest(
        b_dir,
        [
            {
                "Scan_Order": "1",
                "SKU": "1000002",
                "Set": "2026 topps baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Front_File": bf_low.name,
                "Back_File": bb_low.name,
            }
        ],
    )
    upd = rah.bulk_update_batch_cards(
        b_dir,
        "CaseBatch",
        ["1000002"],
        {"Set": "2026 Topps Baseball"},
        apply_to_stack=False,
    )
    assert upd["ok"] is True
    assert upd["cards"][0]["Set"] == "2026 Topps Baseball"
    assert "2026_Topps_Baseball" in upd["cards"][0]["Front_File"]
    disk_names = [e.name for e in os.scandir(b_dir)]
    assert upd["cards"][0]["Front_File"] in disk_names


# ==============================================================================
# ITEM 4: Template lookup no-substitution (#SMLB-56) + zero PIL.Image.open in Rule 3
# ==============================================================================
def test_item4_template_lookup_no_wrong_card_substitution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.review_api_helpers as rah

    # Seed per-set checklist where #513 is Base + Gold, #999 is Gold, and #SMLB-56 is Stars of MLB (NOT Base)
    chk_csv = paths["set_checklists"] / "2026_Topps_Baseball.csv"
    with open(chk_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["Set", "Subset", "Card Number", "Player", "TCDB_CID"])
        w.writeheader()
        w.writerow({"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "513", "Player": "Tatsuya Imai", "TCDB_CID": "37831249"})
        w.writerow({"Set": "2026 Topps Baseball", "Subset": "Gold", "Card Number": "513", "Player": "Tatsuya Imai", "TCDB_CID": "37831250"})
        w.writerow({"Set": "2026 Topps Baseball", "Subset": "Gold", "Card Number": "999", "Player": "Other Player", "TCDB_CID": "37831251"})
        w.writerow({"Set": "2026 Topps Baseball", "Subset": "Stars of MLB", "Card Number": "SMLB-56", "Player": "Shohei Ohtani", "TCDB_CID": "37839999"})

    # Seed Base #513 and Gold #513 template images on disk
    set_ref_dir = paths["templates"] / "2026_Topps_Baseball"
    _make_card_img(set_ref_dir / "2026_Topps_Baseball_[Base]_#513_Tatsuya_Imai_[TCDB37831249]_F.jpg")
    _make_card_img(set_ref_dir / "2026_Topps_Baseball_[Gold]_#513_Tatsuya_Imai_[TCDB37831250]_F.jpg")

    # Requesting Base / #SMLB-56 MUST NOT substitute #513 Tatsuya Imai!
    res = rah.resolve_parallel_preview(
        "2026 Topps Baseball",
        card_number="SMLB-56",
        subset_parallel="Base",
        reference_templates_dir=paths["templates"],
    )
    assert res["found"] is False
    assert res["front_url"] == ""
    assert "37831249" not in res["cid_tag"]

    # Ensure Rule 3 never calls PIL.Image.open on parallel_sample lookup
    with mock.patch("PIL.Image.open", side_effect=AssertionError("Rule 3 must not call PIL.Image.open")):
        res_par = rah.resolve_parallel_preview(
            "2026 Topps Baseball",
            card_number="999",
            subset_parallel="Gold",
            reference_templates_dir=paths["templates"],
        )
        assert res_par["match_type"] == "parallel_sample"
        assert res_par["found"] is True


# ==============================================================================
# ITEM 5: Fast Phase 1 commit (no rglob("*"), deferred Phase 2 sales strategy)
# ==============================================================================
def test_item5_commit_phase1_scoped_copy_numbers_and_deferred_phase2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.commit_pipeline as cp
    import Core.database as db

    b_dir = paths["batches"] / "FastCommitBatch"
    f1 = _make_card_img(b_dir / "2026_Topps_Baseball_[Base]_#1_Aaron_Judge_1000201_F.jpg")
    b1 = _make_card_img(b_dir / "2026_Topps_Baseball_[Base]_#1_Aaron_Judge_1000201_B.jpg")
    _write_batch_manifest(
        b_dir,
        [
            {
                "Scan_Order": "1",
                "SKU": "1000201",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Front_File": f1.name,
                "Back_File": b1.name,
                "Raw_Price": "2.50",
            }
        ],
    )

    with mock.patch.object(db, "_index_reviewed_cards_by_sku", side_effect=AssertionError("Phase 1 must not rglob")):
        with mock.patch.object(cp, "_spawn_phase2_worker", return_value=43210):
            res = cp.commit_batches("FastCommitBatch", move_images=True, wait_phase2=False, recalculate_sales_strategy=True)

    assert res["success"] is True
    assert res["committed_cards"] == 1
    assert res["phase2_detached"] is True
    assert res["sales_strategy_recalculated"] is False  # Deferred to Phase 2!
    p2_manifest = json.loads(Path(res["phase2_manifest"]).read_text(encoding="utf-8"))
    assert p2_manifest["recalculate_sales_strategy"] is True


# ==============================================================================
# ITEM 6: Unified /api/jobs/live, non-poisoning ETag, Copy_Number cooldown, fitz=0
# ==============================================================================
def test_item6_unified_jobs_etag_cooldown_checklist_log_rotation_and_no_fitz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.maintenance_scheduler as ms
    import Core.health_checks as hc
    import Core.database as db
    import Core.checklist_cleaner as cc
    import cli

    ms.clear_background_task_registry()
    rid = ms.register_background_task("test_bg", "test_job", "Test BG Task", detail="Working...")
    p2_p = paths["base"] / "Cache" / "System" / "commit_phase2_20261214_1.json"
    p2_p.write_text(json.dumps({"status": "running", "stage": "Recalculating sales strategy", "batches": [{"batch_name": "B1"}]}), encoding="utf-8")

    live = hc.build_live_jobs(cli_mod=cli)
    jids = {j["job_id"] for j in live["jobs"]}
    assert rid in jids
    assert "commit_phase2_20261214_1" in jids
    ms.finish_background_task(rid, status="COMPLETED")

    # Copy_Number single-flight + cooldown skips second back-to-back scan
    df_inv = pd.DataFrame([{"SKU": "1000300", "Set": "2026 Topps", "Subset": "Base", "Card Number": "1", "Player": "Judge"}])
    db._COPY_SYNC_LAST_SIG = None
    db._COPY_SYNC_LAST_TS = 0.0
    out1, _ = db.sync_inventory_copy_numbers_and_files(df_inv, cooldown_sec=30.0)
    with mock.patch.object(db, "_sync_inventory_copy_numbers_and_files_inner", side_effect=AssertionError("Cooldown should skip")):
        out2, cnt2 = db.sync_inventory_copy_numbers_and_files(out1, cooldown_sec=30.0)
        assert cnt2 == 0

    # auto_clean_on_rebuild defaults to False & scan_checklist_issues caches identical mtimes
    assert cc._normalize_rules_dict({})["auto_clean_on_rebuild"] is False
    chk_p = paths["base"] / "Data" / "Master_Checklist.csv"
    chk_p.write_text("Set,Subset,Card Number,Player\n2026 Topps,Base,1,Judge\n", encoding="utf-8")
    r1 = cc.scan_checklist_issues(checklist_path=chk_p)
    with mock.patch.object(cc, "_evaluate_checklist_dataframe", side_effect=AssertionError("Cache hit expected")):
        r2 = cc.scan_checklist_issues(checklist_path=chk_p)
        assert r2["total_rows"] == r1["total_rows"]

    # Windows-safe log rotation never raises even if file is open/locked
    big_log = paths["base"] / "Logs" / "active_job_terminal.log"
    big_log.write_bytes(b"line\n" * 50)
    cli._rotate_log_if_oversized(big_log, max_bytes=10, keep_bytes=5)

    # Zero fitz imports remain in repo
    import subprocess

    proc = subprocess.run(["git", "grep", "-n", "-E", r"^\s*(import fitz|from fitz)"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert proc.stdout.strip() == ""

    # Presweep tombstone written on time-budget abort so subsequent 32-card slices do not loop
    import Core.batch_processor as bp

    ps_dir = paths["batches"] / "PresweepTombstone"
    ps_dir.mkdir(parents=True, exist_ok=True)
    ps_img1 = _make_card_img(paths["incoming"] / "PresweepTombstone" / "PS_0001.jpg")
    ps_img2 = _make_card_img(paths["incoming"] / "PresweepTombstone" / "PS_0002.jpg")
    unit_ps1 = bp.ScanCardUnit(
        unit_type="jpg_pair",
        front_path=ps_img1,
        back_path=None,
        source_key="PS_0001.jpg",
        holder_type="penny_sleeve",
        scan_feed="fanfold_0deg",
    )
    unit_ps2 = bp.ScanCardUnit(
        unit_type="jpg_pair",
        front_path=ps_img2,
        back_path=None,
        source_key="PS_0002.jpg",
        holder_type="penny_sleeve",
        scan_feed="fanfold_0deg",
    )
    monkeypatch.setattr(bp, "_presweep_enabled", lambda: True)
    bp.run_front_presweep([unit_ps1, unit_ps2], out_dir=ps_dir, time_budget_s=-1.0)
    tomb = json.loads((ps_dir / bp.FRONT_PRESWEEP_SIDECAR).read_text(encoding="utf-8"))
    assert tomb.get("skipped") is True

    # Non-poisoning /api/lanes ETag: fallback returns previous pair verbatim without stamping a fresh revision
    import launch_tabulas_hub as hub

    prev_pair = hub._LANES_SNAPSHOT_PAIR
    try:
        hub._LANES_SNAPSHOT_PAIR = ("ln-prev-123", {"lanes": {}, "revision": "ln-prev-123"})
        with mock.patch.object(hub, "_get_live_lanes_and_logs", side_effect=RuntimeError("simulated stall")):
            rev_out, data_out = hub._collect_live_lanes_snapshot_once()
        assert rev_out == "ln-prev-123"
        assert data_out["revision"] == "ln-prev-123"
    finally:
        hub._LANES_SNAPSHOT_PAIR = prev_pair


# ==============================================================================
# ITEM 7: stack_selected_batch_cards (4 modes)
# ==============================================================================
def test_item7_stack_selected_all_four_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.review_api_helpers as rah

    b_dir = paths["batches"] / "StackSelBatch"
    rows = []
    for i in range(1, 7):
        sku = f"100040{i}"
        fn_f = f"2026_Topps_[Base]_#{i}_Player{i}_{sku}_F.jpg"
        fn_b = f"2026_Topps_[Base]_#{i}_Player{i}_{sku}_B.jpg"
        _make_card_img(b_dir / fn_f)
        _make_card_img(b_dir / fn_b)
        rows.append(
            {
                "Scan_Order": str(i),
                "SKU": sku,
                "Set": "2026 Topps",
                "Subset_Parallel": "Base",
                "Card_Number": f"#{i}",
                "Player": f"Player{i}",
                "Front_File": fn_f,
                "Back_File": fn_b,
                "Stack_ID": "",
                "Stack_Role": "leader",
                "Stack_Count": "1",
                "Stack_Seq": "1",
            }
        )
    _write_batch_manifest(b_dir, rows)

    # Mode 1: create_stack from 2 singles (1000401, 1000402)
    st1, r1 = rah.stack_selected_batch_cards(paths["batches"], "StackSelBatch", ["1000401", "1000402"])
    assert st1 == 200 and r1["mode"] == "create_stack" and r1["stack_count"] == 2
    sid_a = r1["stack_id"]

    # Mode 2: add_to_stack (add single 1000403 into stack A via its leader 1000401)
    st2, r2 = rah.stack_selected_batch_cards(paths["batches"], "StackSelBatch", ["1000401", "1000403"])
    assert st2 == 200 and r2["mode"] == "add_to_stack" and r2["stack_count"] == 3 and r2["stack_id"] == sid_a

    # Create second stack B from singles (1000404, 1000405)
    st3, r3 = rah.stack_selected_batch_cards(paths["batches"], "StackSelBatch", ["1000404", "1000405"])
    assert st3 == 200 and r3["stack_count"] == 2

    # Mode 3: merge_stacks (select leaders 1000401 + 1000404 -> expands both stacks into 5-card stack)
    st4, r4 = rah.stack_selected_batch_cards(paths["batches"], "StackSelBatch", ["1000401", "1000404"])
    assert st4 == 200 and r4["mode"] == "merge_stacks" and r4["stack_count"] == 5

    # Mode 4: mixed (split 2 stacks again, then merge 2 stacks + 1 single 1000406)
    _, _ = rah.kick_out_batch_stack_sku(paths["batches"], "StackSelBatch", "1000404")
    _, _ = rah.kick_out_batch_stack_sku(paths["batches"], "StackSelBatch", "1000405")
    _, _ = rah.stack_selected_batch_cards(paths["batches"], "StackSelBatch", ["1000404", "1000405"])
    st5, r5 = rah.stack_selected_batch_cards(paths["batches"], "StackSelBatch", ["1000401", "1000404", "1000406"])
    assert st5 == 200 and r5["mode"] == "mixed" and r5["stack_count"] == 6
    assert len(r5["cards"]) == 6
