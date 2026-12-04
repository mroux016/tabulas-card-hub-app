from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
from Core.color_calibration import LocalScannerPrototypeBank
from Core.inventory_auditor import (
    repair_inventory_audit,
    run_inventory_audit,
)
from Core.sku_editor import (
    execute_edit_sku,
    preview_edit_sku,
)
from Core.undo_memory_routes import handle_undo_memory_http_request
from tools.dedupe_stadium_club_batch import dedupe_batch_inventory_rows


def _make_img(
    path: Path,
    color: tuple[int, int, int] = (30, 110, 200),
    size: tuple[int, int] = (64, 96),
    fmt: str = "JPEG",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color=color)
    im.save(path, format=fmt)
    return path


def _inv_row(**overrides: str) -> dict[str, str]:
    rec = {c: "" for c in db.EFFECTIVE_INVENTORY_COLUMNS}
    rec.update(
        {
            "SKU": "1000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2025 Topps Stadium Club",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Copy_Number": "1",
            "Centering_LR": "50/50",
            "Centering_TB": "51/49",
            "Est_PSA": "9",
            "OCR_Confidence": "195",
            "Template_Similarity": "0.94",
            "Raw_Price": "5.00",
            "Rec_Sale_Price": "5.00",
            "Min_Sale_Price": "4.00",
            "Valuation_Source": "Manual",
            "Needs_Review": "False",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Is_Graded": "False",
            "Slab_Verified": "False",
            "Skip_Label": "False",
            "Date_Added": "2026-12-02 14:22",
            "Source_Batch": "Batch_Test_01",
        }
    )
    rec.update(overrides)
    return rec


@pytest.fixture
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Strictly isolates all 3-drive paths inside tmp_path (zero live touches)."""
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    archive_dir = tmp_path / "Archive"

    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    proto_dir = cache_dir / "Scanner_Prototypes"
    logs_root = base_dir / "Logs"
    daily_logs = logs_root / "Logs"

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
        proto_dir,
        logs_root,
        daily_logs,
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
    journal_file = inv_dir / "commit_history.json"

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
        "inv_file": inv_file,
        "journal_file": journal_file,
        "cache_dir": cache_dir,
        "proto_dir": proto_dir,
        "reviewed_dir": reviewed_dir,
    }


# ==============================================================================
# 1. INTEGRITY AUDITOR — ALL 5 AUDIT CATEGORIES & ZERO FALSE POSITIVES
# ==============================================================================
def test_inventory_audit_all_five_categories_and_sanitization_safety(sandbox_env: dict[str, Path]):
    rev = sandbox_env["reviewed_dir"]
    inv_file = sandbox_env["inv_file"]
    proto_dir = sandbox_env["proto_dir"]
    set_dir = rev / "2025_Topps_Stadium_Club"

    # Card 1 (1000101): Punctuation / accent sanitization ("Ronald Acuña Jr.") + Stage-1 Fast ID (no _C)
    # Must produce ZERO filename_mismatches and ZERO critical missing_images, while appearing in missing_corners_non_critical!
    f1, b1, c1 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "13", "Ronald Acuña Jr.", "1000101", ext=".jpg"
    )
    _make_img(set_dir / f1)
    _make_img(set_dir / b1)

    # Card 2 (1000102): Punctuation sanitization ("J.T. Realmuto") with all _F, _B, _C present -> 100% clean
    f2, b2, c2 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Red Foil", "25", "J.T. Realmuto", "1000102", ext=".jpg"
    )
    _make_img(set_dir / f2)
    _make_img(set_dir / b2)
    _make_img(set_dir / c2)

    # Card 3 (1000103): Critical missing _B image
    f3, b3, c3 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "44", "Julio Rodriguez", "1000103", ext=".jpg"
    )
    _make_img(set_dir / f3)

    # Card 4 (1000104): Filename mismatch (CSV edited to "Orange Foil" + "Bobby Witt Jr.", disk still "Base" + "Wrong Player")
    old_f4, old_b4, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "7", "Wrong Player", "1000104", ext=".jpg"
    )
    _make_img(set_dir / old_f4)
    _make_img(set_dir / old_b4)

    # Card 5 (1000105 real) + Card 6 (1000106 imageless ghost duplicate with formatting variation "9.0" vs "9", "0.940" vs "0.94")
    f5, b5, c5 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Sepia", "99", "Aaron Judge", "1000105", ext=".jpg"
    )
    _make_img(set_dir / f5)
    _make_img(set_dir / b5)
    _make_img(set_dir / c5)
    f6_ghost, b6_ghost, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Sepia", "99", "Aaron Judge", "1000106", ext=".jpg"
    )

    # Card 7 (1000107) & Card 8 (1000108): Two genuine copies that BOTH have real disk images -> NEVER flagged as ghosts!
    f7, b7, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "50", "Mookie Betts", "1000107", ext=".jpg"
    )
    f8, b8, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "50", "Mookie Betts", "1000108", ext=".jpg"
    )
    _make_img(set_dir / f7)
    _make_img(set_dir / b7)
    _make_img(set_dir / f8)
    _make_img(set_dir / b8)

    # Orphan image in _My_Collection (SKU 1099999 not in Inventory.csv)
    f_orph, _, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "88", "Orphan Card", "1099999", ext=".jpg"
    )
    _make_img(set_dir / f_orph)

    rows = [
        _inv_row(SKU="1000101", Subset="Base", **{"Card Number": "13"}, Player="Ronald Acuña Jr.", Front_File=f1, Back_File=b1, Corners_File=c1),
        _inv_row(SKU="1000102", Subset="Red Foil", **{"Card Number": "25"}, Player="J.T. Realmuto", Front_File=f2, Back_File=b2, Corners_File=c2),
        _inv_row(SKU="1000103", Subset="Base", **{"Card Number": "44"}, Player="Julio Rodriguez", Front_File=f3, Back_File=b3, Corners_File=""),
        _inv_row(SKU="1000104", Subset="Orange Foil", **{"Card Number": "7"}, Player="Bobby Witt Jr.", Front_File=old_f4, Back_File=old_b4, Corners_File=""),
        _inv_row(SKU="1000105", Subset="Sepia", **{"Card Number": "99"}, Player="Aaron Judge", Front_File=f5, Back_File=b5, Corners_File=c5, Est_PSA="9", Template_Similarity="0.94", **{"Print Label": "Yes", "Label_Printed": "False"}),
        _inv_row(SKU="1000106", Subset="Sepia", **{"Card Number": "99"}, Player="Aaron Judge", Front_File=f6_ghost, Back_File=b6_ghost, Corners_File="", Est_PSA="9.0", Template_Similarity="0.940", **{"Print Label": "No", "Label_Printed": "True"}),
        _inv_row(SKU="1000107", Subset="Base", **{"Card Number": "50"}, Player="Mookie Betts", Front_File=f7, Back_File=b7, Corners_File=""),
        _inv_row(SKU="1000108", Subset="Base", **{"Card Number": "50"}, Player="Mookie Betts", Front_File=f8, Back_File=b8, Corners_File=""),
    ]
    pd.DataFrame(rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    # Scanner_Prototypes: 1 valid entry ("2025 Topps Stadium Club", "Red Foil") + 1 orphan entry ("2024 Orphan Set", "Gold")
    bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
    rng = np.random.default_rng(42)
    bank.add_prototype(
        "2025 Topps Stadium Club",
        "Red Foil",
        "Flatbed",
        rng.normal(size=(32,)).astype(np.float32),
        lab_stats=np.ones((12,), dtype=np.float32),
    )
    bank.add_prototype(
        "2024 Orphan Set",
        "Gold",
        "Flatbed",
        rng.normal(size=(32,)).astype(np.float32),
        lab_stats=np.ones((12,), dtype=np.float32),
    )
    bank.save()

    status, audit = handle_undo_memory_http_request("GET", "/api/dev/inventory-audit")
    assert status == 200
    assert audit["ok"] is True
    assert audit["success"] is True

    # Category 1: Critical missing_images = 1000103 + 1000106 (ghost missing _F&_B);
    # 1000101 (Stage-1 Fast ID missing _C only) is in missing_corners_non_critical, NOT missing_images!
    crit_skus = {m["sku"] for m in audit["missing_images"]}
    assert crit_skus == {"1000103", "1000106"}
    assert "1000101" not in crit_skus
    non_crit_skus = {m["sku"] for m in audit["missing_corners_non_critical"]}
    assert "1000101" in non_crit_skus

    # Category 2: Filename mismatches ONLY on 1000104 (F & B), ZERO false positives on Acuña / Realmuto!
    mm_skus = {m["sku"] for m in audit["filename_mismatches"]}
    assert mm_skus == {"1000104"}
    assert len(audit["filename_mismatches"]) == 2
    for mm in audit["filename_mismatches"]:
        assert "subset" in mm["mismatched_fields"]
        assert "player" in mm["mismatched_fields"]

    # Category 3: Orphan image 1099999 detected
    assert audit["summary"]["orphan_images_count"] == 1
    assert audit["orphan_images"][0]["sku"] == "1099999"

    # Category 4: Ghost duplicate 1000106 -> real 1000105, preserving Print Label == "No"; 1000107/1000108 NOT flagged!
    assert audit["summary"]["signature_duplicates_count"] == 1
    dup = audit["signature_duplicates"][0]
    assert dup["ghost_sku"] == "1000106"
    assert dup["real_sku"] == "1000105"
    assert dup["preserved_print_label"] == "No"

    # Category 5: Orphan prototype ("2024 Orphan Set", "Gold") detected
    assert audit["summary"]["orphan_prototypes_count"] == 1
    assert audit["orphan_prototypes"][0]["set_name"] == "2024 Orphan Set"


# ==============================================================================
# 2. SELECTIVE REPAIRS (`POST /api/dev/inventory-audit/repair`)
# ==============================================================================
def test_inventory_audit_selective_repairs_and_print_label_preservation(sandbox_env: dict[str, Path]):
    rev = sandbox_env["reviewed_dir"]
    inv_file = sandbox_env["inv_file"]
    proto_dir = sandbox_env["proto_dir"]
    set_dir = rev / "2025_Topps_Stadium_Club"

    # Real card 1000201 (Print Label = Yes) + Ghost duplicate 1000202 (Print Label = No -> must upgrade 1000201 to No!)
    f_real, b_real, c_real = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "10", "Paul Skenes", "1000201", ext=".jpg"
    )
    _make_img(set_dir / f_real)
    _make_img(set_dir / b_real)
    _make_img(set_dir / c_real)

    # Mismatched card 1000203 (Print Label = No -> must stay No after rename + Copy_Number sync!)
    wrong_f, wrong_b, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "999", "Old Name", "1000203", ext=".jpg"
    )
    _make_img(set_dir / wrong_f)
    _make_img(set_dir / wrong_b)

    # Orphan image 1088888
    orph_f, _, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "77", "Ghost File", "1088888", ext=".jpg"
    )
    _make_img(set_dir / orph_f)

    rows = [
        _inv_row(SKU="1000201", **{"Card Number": "10"}, Player="Paul Skenes", Front_File=f_real, Back_File=b_real, Corners_File=c_real, **{"Print Label": "Yes", "Label_Printed": "False"}),
        _inv_row(SKU="1000202", **{"Card Number": "10"}, Player="Paul Skenes", Front_File="", Back_File="", Corners_File="", **{"Print Label": "No", "Label_Printed": "True"}),
        _inv_row(SKU="1000203", Subset="Chrome", **{"Card Number": "11"}, Player="Elly De La Cruz", Front_File=wrong_f, Back_File=wrong_b, Corners_File="", **{"Print Label": "No", "Label_Printed": "True"}),
    ]
    pd.DataFrame(rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
    bank.add_prototype("2025 Topps Stadium Club", "Base", "Flatbed", np.ones((16,), dtype=np.float32), lab_stats=np.ones((12,), dtype=np.float32))
    bank.add_prototype("2021 Removed Set", "Refractor", "Flatbed", np.ones((16,), dtype=np.float32) * 0.5, lab_stats=np.ones((12,), dtype=np.float32))
    bank.save()

    # Dry run creates NO backup and mutates nothing
    st_dry, res_dry = handle_undo_memory_http_request(
        "POST",
        "/api/dev/inventory-audit/repair",
        payload={"actions": ["remove_ghost_duplicates", "rename_mismatched_files", "quarantine_orphan_images", "purge_orphan_prototypes"], "dry_run": True},
    )
    assert st_dry == 200
    assert res_dry["dry_run"] is True
    assert res_dry["removed_ghost_count"] == 1
    assert res_dry["renamed_files_count"] == 2
    assert res_dry["quarantined_images_count"] == 1
    assert res_dry["purged_prototypes_count"] == 1
    assert list(inv_file.parent.glob("*.bak.csv")) == []

    # Execute all 4 repairs
    st_exec, res_exec = handle_undo_memory_http_request(
        "POST",
        "/api/dev/inventory-audit/repair",
        payload={"action": "all", "dry_run": False},
    )
    assert st_exec == 200
    assert res_exec["ok"] is True
    assert res_exec["backup_path"] and Path(res_exec["backup_path"]).is_file()
    assert res_exec["removed_ghost_skus"] == ["1000202"]
    assert res_exec["renamed_files_count"] == 2
    assert res_exec["quarantined_images_count"] == 1
    assert Path(res_exec["quarantine_dir"]).is_dir()
    assert not (set_dir / orph_f).exists()
    assert res_exec["purged_prototypes_count"] == 1

    # Post-repair audit has zero mismatches, zero orphans, zero ghosts, zero orphan prototypes
    post_summary = res_exec["audit"]["summary"]
    assert post_summary["filename_mismatches_count"] == 0
    assert post_summary["orphan_images_count"] == 0
    assert post_summary["signature_duplicates_count"] == 0
    assert post_summary["orphan_prototypes_count"] == 0

    # Surviving prototypes bank loads cleanly with 1 valid prototype remaining
    reloaded_bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
    assert len(reloaded_bank) == 1

    # Verify CSV state & strict Print Label preservation
    after_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    by_sku = {r["SKU"]: r for r in after_df.to_dict(orient="records")}
    assert set(by_sku.keys()) == {"1000201", "1000203"}
    assert by_sku["1000201"]["Print Label"] == "No"  # Inherited "No" from ghost 1000202!
    assert by_sku["1000203"]["Print Label"] == "No"  # Kept its own "No"!

    exp_f203, exp_b203, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Chrome", "11", "Elly De La Cruz", "1000203", ext=".jpg"
    )
    assert by_sku["1000203"]["Front_File"] == exp_f203
    assert (set_dir / exp_f203).is_file()
    assert (set_dir / exp_b203).is_file()


# ==============================================================================
# 3. STADIUM CLUB 209 -> 143 CLI DEDUPE (`1012450..1012668` REAL vs `1012669..1012734` GHOSTS)
# ==============================================================================
def test_stadium_club_66_ghost_skus_1012669_to_1012734_dedupe(sandbox_env: dict[str, Path]):
    rev = sandbox_env["reviewed_dir"]
    inv_file = sandbox_env["inv_file"]
    batch_name = "Penny_Sleeves_-_12022026_-_142231"
    target_set = "2025 Topps Stadium Club"
    set_dir = rev / "2025_Topps_Stadium_Club"

    rows: list[dict[str, str]] = []
    # 143 real imaged cards spanning SKUs inside 1012450..1012668
    for i in range(143):
        real_sku = f"{1012450 + i:07d}"
        cnum = str(i + 1)
        plr = f"Stadium Star {i + 1}"
        f_n, b_n, _ = cfg.build_card_image_filenames(target_set, "Base", cnum, plr, real_sku, ext=".jpg")
        _make_img(set_dir / f_n)
        _make_img(set_dir / b_n)
        pl = "No" if i < 20 else "Yes"
        rows.append(
            _inv_row(
                SKU=real_sku,
                Set=target_set,
                Subset="Base",
                **{"Card Number": cnum},
                Player=plr,
                Front_File=f_n,
                Back_File=b_n,
                Source_Batch=batch_name,
                **{"Print Label": pl, "Label_Printed": "True" if pl == "No" else "False"},
            )
        )

    # 66 imageless ghost rows 1012669..1012734 duplicating cards 1..66 (no disk files for 1012669..1012734!)
    for g in range(66):
        ghost_sku = f"{1012669 + g:07d}"
        cnum = str(g + 1)
        plr = f"Stadium Star {g + 1}"
        gf_n, gb_n, _ = cfg.build_card_image_filenames(target_set, "Base", cnum, plr, ghost_sku, ext=".jpg")
        pl_g = "No" if (20 <= g < 35) else "Yes"
        rows.append(
            _inv_row(
                SKU=ghost_sku,
                Set=target_set,
                Subset="Base",
                **{"Card Number": cnum},
                Player=plr,
                Front_File=gf_n,
                Back_File=gb_n,
                Source_Batch=batch_name,
                **{"Print Label": pl_g, "Label_Printed": "True" if pl_g == "No" else "False"},
            )
        )

    assert len(rows) == 209
    pd.DataFrame(rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    # Verify auditor catches all 66 ghost rows
    audit_res = run_inventory_audit()
    assert audit_res["summary"]["signature_duplicates_count"] == 66
    assert {d["ghost_sku"] for d in audit_res["signature_duplicates"]} == {
        f"{1012669 + g:07d}" for g in range(66)
    }

    # Verify CLI dedupe dry-run and apply
    sha_before = hashlib.sha256(inv_file.read_bytes()).hexdigest()
    dry = dedupe_batch_inventory_rows(inv_file, source_batch=batch_name, target_set=target_set, apply=False)
    assert dry["duplicates_removed"] == 66
    assert dry["scope_rows_before"] == 209
    assert dry["scope_rows_after"] == 143
    assert hashlib.sha256(inv_file.read_bytes()).hexdigest() == sha_before

    app = dedupe_batch_inventory_rows(inv_file, source_batch=batch_name, target_set=target_set, apply=True)
    assert app["applied"] is True
    assert Path(app["backup_path"]).is_file()
    assert app["duplicates_removed"] == 66
    assert set(app["removed_skus"]) == {f"{1012669 + g:07d}" for g in range(66)}

    after = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    assert len(after) == 143
    by_cnum = {r["Card Number"]: r for r in after.to_dict(orient="records")}
    for c_idx in range(1, 36):
        assert by_cnum[str(c_idx)]["Print Label"] == "No"


# ==============================================================================
# 4. SAFE SKU EDITOR — SINGLE REASSIGN, COLLISION 409, & ATOMIC SAME-DESIGN SWAP
# ==============================================================================
def test_sku_editor_reassign_collision_409_and_atomic_swap(sandbox_env: dict[str, Path]):
    rev = sandbox_env["reviewed_dir"]
    inv_file = sandbox_env["inv_file"]
    journal_file = sandbox_env["journal_file"]
    proto_dir = sandbox_env["proto_dir"]
    set_dir = rev / "2025_Topps_Stadium_Club"

    # Two physical copies of the EXACT SAME card design in the same folder with distinct scan bytes & grading!
    fa, ba, ca = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1012450", ext=".jpg"
    )
    fb, bb, cb = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1012451", ext=".jpg"
    )
    _make_img(set_dir / fa, color=(220, 20, 20))
    _make_img(set_dir / ba, color=(200, 30, 30))
    _make_img(set_dir / ca, color=(180, 40, 40))
    _make_img(set_dir / fb, color=(20, 20, 220))
    _make_img(set_dir / bb, color=(30, 30, 200))
    _make_img(set_dir / cb, color=(40, 40, 180))

    bytes_a_front = (set_dir / fa).read_bytes()
    bytes_b_front = (set_dir / fb).read_bytes()
    assert bytes_a_front != bytes_b_front

    rows = [
        _inv_row(
            SKU="1012450",
            Copy_Number="1",
            Est_PSA="10",
            Raw_Price="25.00",
            Front_File=fa,
            Back_File=ba,
            Corners_File=ca,
            **{"Print Label": "No", "Label_Printed": "True"},
        ),
        _inv_row(
            SKU="1012451",
            Copy_Number="2",
            Est_PSA="8",
            Raw_Price="8.00",
            Front_File=fb,
            Back_File=bb,
            Corners_File=cb,
            **{"Print Label": "Yes", "Label_Printed": "False"},
        ),
    ]
    pd.DataFrame(rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    # Seed commit_history.json and Scanner_Prototypes referencing both SKUs
    journal_payload = {
        "schema_version": 1,
        "commits": [
            {
                "commit_id": "cmt_test_01",
                "source_batch": "Batch_Test_01",
                "skus": ["1012450", "1012451"],
                "moved_files": [
                    {"sku": "1012450", "front_file": fa, "back_file": ba},
                    {"sku": "1012451", "front_file": fb, "back_file": bb},
                ],
                "undone": False,
            }
        ],
    }
    journal_file.write_text(json.dumps(journal_payload, indent=2), encoding="utf-8")
    (proto_dir / "prototypes_meta.json").write_text(
        json.dumps(
            {
                "version": 1,
                "count": 1,
                "prototypes": [
                    {
                        "set_name": "2025 Topps Stadium Club",
                        "subset_name": "Base",
                        "scanner_source": "Flatbed",
                        "sample_count": 2,
                        "has_lab_stats": False,
                        "skus": ["1012450", "1012451"],
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 4A. Preview single SKU reassign to unused printed sticker SKU 1012900
    st_p1, prev_unused = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku/preview",
        payload={"old_sku": "1012450", "new_sku": "1012900", "mode": "auto"},
    )
    assert st_p1 == 200
    assert prev_unused["collision"] is False
    assert prev_unused["target_exists"] is False
    assert prev_unused["recommended_mode"] == "reassign"
    assert len(prev_unused["file_operations"]) == 3

    # Execute single SKU reassign 1012450 -> 1012900
    st_e1, exec_reassign = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku",
        payload={"old_sku": "1012450", "new_sku": "1012900", "mode": "reassign"},
    )
    assert st_e1 == 200
    assert exec_reassign["ok"] is True
    assert exec_reassign["swapped"] is False
    assert Path(exec_reassign["backup_path"]).is_file()
    assert exec_reassign["journal_updated"] is True
    assert exec_reassign["prototypes_updated"] is True

    f_900, b_900, c_900 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1012900", ext=".jpg"
    )
    assert (set_dir / f_900).read_bytes() == bytes_a_front
    assert not (set_dir / fa).exists()

    # 4B. Collision preview returns 200 with collision=True & target_card, while execute without swap returns HTTP 409!
    st_p2, prev_col = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku/preview",
        payload={"old_sku": "1012900", "new_sku": "1012451", "mode": "reassign"},
    )
    assert st_p2 == 200
    assert prev_col["collision"] is True
    assert prev_col["target_exists"] is True
    assert prev_col["can_reassign"] is False
    assert prev_col["can_swap"] is True
    assert prev_col["recommended_mode"] == "swap"
    assert prev_col["target_card"]["sku"] == "1012451"

    st_409, res_409 = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku",
        payload={"old_sku": "1012900", "new_sku": "1012451", "mode": "reassign", "allow_swap": False},
    )
    assert st_409 == 409
    assert res_409["collision"] is True

    # 4C. Atomic Two-Card Swap (1012900 <-> 1012451) on identical card design with ZERO clobbering!
    st_swap, res_swap = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku",
        payload={"old_sku": "1012900", "new_sku": "1012451", "mode": "swap", "allow_swap": True},
    )
    assert st_swap == 200
    assert res_swap["ok"] is True
    assert res_swap["swapped"] is True

    # Card A (PSA 10, Print Label=No, bytes_a_front) now owns SKU 1012451!
    # Card B (PSA 8, Print Label=Yes, bytes_b_front) now owns SKU 1012900!
    assert (set_dir / fb).read_bytes() == bytes_a_front
    assert (set_dir / f_900).read_bytes() == bytes_b_front

    swapped_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    by_sku = {r["SKU"]: r for r in swapped_df.to_dict(orient="records")}
    assert by_sku["1012451"]["Est_PSA"] == "10"
    assert by_sku["1012451"]["Raw_Price"] == "25.00"
    assert by_sku["1012451"]["Print Label"] == "No"
    assert by_sku["1012900"]["Est_PSA"] == "8"
    assert by_sku["1012900"]["Raw_Price"] == "8.00"
    assert by_sku["1012900"]["Print Label"] == "Yes"

    # Journal & Prototypes simultaneously swapped (not collapsed into one SKU!)
    j_after = json.loads(journal_file.read_text(encoding="utf-8"))
    assert j_after["commits"][0]["skus"] == ["1012451", "1012900"]
    p_after = json.loads((proto_dir / "prototypes_meta.json").read_text(encoding="utf-8"))
    assert p_after["prototypes"][0]["skus"] == ["1012451", "1012900"]
