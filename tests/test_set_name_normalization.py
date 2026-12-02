"""
Isolated offline unit tests for canonical Set name normalization across:
  - Core.database.normalize_set_name & Core.batch_processor.normalize_set_name
  - Inventory load / save / merge / checklist lookup
  - Batch manifest override / commit (v1 & v2) / process_scan_batch flows
  - Core.database.normalize_inventory_set_names (dry_run, atomic apply, idempotency)

All filesystem operations run strictly inside pytest `tmp_path` with zero access to live user data.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from PIL import Image

_WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))


def _patch_isolated_db_paths(monkeypatch, tmp_path: Path) -> dict[str, Path]:
    """Redirects Core.database and Core.batch_processor paths strictly into tmp_path."""
    import Core.batch_processor as bp
    import Core.database as db

    inv_dir = tmp_path / "Data" / "Inventory_Management"
    inv_file = inv_dir / "Inventory.csv"
    active_batch = tmp_path / "Cache" / "Inventory" / "Active_Staging_Batch.csv"
    batches_dir = tmp_path / "SetLib" / "Unprocessed_Cards" / "Batches"
    input_dir = tmp_path / "SetLib" / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = tmp_path / "SetLib" / "_My_Collection"
    ref_dir = tmp_path / "SetLib" / "Reference_Library"
    chk_dir = tmp_path / "Data" / "Checklists_and_Resources"
    chk_file = chk_dir / "Master_Checklist.csv"
    chk_cache = tmp_path / "Cache" / "Checklists" / "checklist_cache_v22.pkl"
    logs_dir = tmp_path / "Cache" / "System"
    arc_scan = tmp_path / "Archive" / "Raw_Scans"
    arc_proc = tmp_path / "Archive" / "Committed_Batches"

    for d in (
        inv_dir,
        active_batch.parent,
        batches_dir,
        input_dir,
        reviewed_dir,
        ref_dir,
        chk_dir,
        chk_cache.parent,
        logs_dir,
        arc_scan,
        arc_proc,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(tmp_path / "SetLib"))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(tmp_path / "Archive"))

    monkeypatch.setattr(db, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(db, "ACTIVE_BATCH_FILE", active_batch)
    monkeypatch.setattr(db, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(db, "INPUT_PATH", input_dir)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(db, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(db, "CHECKLIST_PATH", chk_file)
    monkeypatch.setattr(db, "CHECKLIST_CACHE_FILE", chk_cache)
    monkeypatch.setattr(db, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", logs_dir / "job_state_ingest_inventory.json")
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", logs_dir / "job_log_ingest_inventory.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", logs_dir / "active_job_terminal.log")
    monkeypatch.setattr(db, "ARCHIVE_SCAN_PATH", arc_scan)
    monkeypatch.setattr(db, "PROCESSED_ARCHIVE_DIR", arc_proc)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", input_dir)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)

    # Also patch Core.config constants imported dynamically inside commit_batch_to_inventory_v2
    import Core.config as cfg
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "ARCHIVE_SCAN_PATH", arc_scan)
    monkeypatch.setattr(cfg, "PROCESSED_ARCHIVE_DIR", arc_proc)
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)

    return {
        "inv_file": inv_file,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "reviewed_dir": reviewed_dir,
        "chk_file": chk_file,
    }


# ==============================================================================
# 1. normalize_set_name EDGE CASES & EXPORTS
# ==============================================================================
@pytest.mark.parametrize(
    "raw_val,expected",
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("\t\r\n", ""),
        ("\u00a0\u00a0", ""),
        (float("nan"), ""),
        (np.nan, ""),
        (pd.NA, ""),
        ("2026 Topps Baseball", "2026 Topps Baseball"),
        ("2026 Topps  Baseball", "2026 Topps Baseball"),
        ("2026   Topps    Chrome   Update", "2026 Topps Chrome Update"),
        ("  2026 Topps Baseball  ", "2026 Topps Baseball"),
        ("2026\u00a0Topps\u00a0Baseball", "2026 Topps Baseball"),
        ("2026\tTopps\n\rBaseball", "2026 Topps Baseball"),
        ("\u00a0 2026\u2003Topps\u3000Baseball \t\n", "2026 Topps Baseball"),
        ("2025-26 Topps  Chrome  Basketball", "2025-26 Topps Chrome Basketball"),
    ],
)
def test_normalize_set_name_edge_cases(raw_val, expected):
    from Core.batch_processor import normalize_set_name as bp_normalize_set_name
    from Core.database import normalize_set_name as db_normalize_set_name

    assert bp_normalize_set_name.__module__ == "Core.database"
    assert bp_normalize_set_name.__qualname__ == db_normalize_set_name.__qualname__
    assert bp_normalize_set_name(raw_val) == expected
    assert db_normalize_set_name(raw_val) == expected


# ==============================================================================
# 2. INVENTORY LOAD / SAVE / MERGE / CHECKLIST NORMALIZATION
# ==============================================================================
def test_inventory_load_save_and_merge_collapse_duplicate_sets(monkeypatch, tmp_path):
    import Core.database as db
    from Core.config import INVENTORY_COLUMNS

    paths = _patch_isolated_db_paths(monkeypatch, tmp_path)
    inv_file = paths["inv_file"]

    # Seed dirty Inventory.csv directly on disk with whitespace variants
    dirty_rows = [
        {"SKU": "1000001", "Set": "2026 Topps  Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge"},
        {"SKU": "1000002", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "2", "Player": "Shohei Ohtani"},
        {"SKU": "1000003", "Set": "  2026\u00a0Topps\tBaseball ", "Subset": "Base", "Card Number": "3", "Player": "Juan Soto"},
    ]
    pd.DataFrame(dirty_rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    # load_inventory_df normalizes Set on read
    loaded_df = db.load_inventory_df()
    assert list(loaded_df["Set"]) == ["2026 Topps Baseball"] * 3
    assert set(loaded_df["Set"]) == {"2026 Topps Baseball"}

    # save_inventory_df normalizes Set on write
    to_save = loaded_df.copy()
    to_save.at[0, "Set"] = "2026   Topps\u00a0\u00a0Baseball"
    saved_df = db.save_inventory_df(to_save)
    assert set(saved_df["Set"]) == {"2026 Topps Baseball"}

    raw_after_save = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    assert list(raw_after_save["Set"]) == ["2026 Topps Baseball"] * 3
    assert list(raw_after_save.columns) == db.EFFECTIVE_INVENTORY_COLUMNS

    # merge_inventory_updates_by_sku normalizes incoming Set updates
    upd_df = pd.DataFrame([{"SKU": "1000002", "Set": "2026  Topps\tBaseball "}])
    merged_df = db.merge_inventory_updates_by_sku(upd_df, columns_to_merge=["Set"])
    assert set(merged_df["Set"]) == {"2026 Topps Baseball"}


def test_checklist_load_and_lookup_normalize_set_names(monkeypatch, tmp_path):
    import Core.database as db

    paths = _patch_isolated_db_paths(monkeypatch, tmp_path)
    chk_file = paths["chk_file"]

    pd.DataFrame(
        [
            {
                "Set": "2026 Topps  Baseball",
                "Subset": "Base",
                "Card Number": "99",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Print Run": "",
                "Attributes": "",
            }
        ]
    ).to_csv(chk_file, index=False, encoding="utf-8-sig")

    root_df, parallels_map, _, _ = db.load_master_checklist(checklist_path=chk_file, force_reload=True)
    assert list(root_df["Set"]) == ["2026 Topps Baseball"]
    assert ("2026 Topps Baseball", "99", "AARONJUDGE") in parallels_map
    assert ("2026 Topps Baseball", "99", "Aaron Judge") in parallels_map

    details = db.lookup_card_details(root_df, "2026\u00a0Topps   Baseball", "99")
    assert details["player"] == "Aaron Judge"
    assert details["team"] == "New York Yankees"


# ==============================================================================
# 3. BATCH MANIFEST OVERRIDES, COMMIT (v1 & v2) & PROCESS_SCAN_BATCH
# ==============================================================================
def test_batch_manifest_overrides_and_commit_v2_collapse_sets(monkeypatch, tmp_path):
    import Core.database as db
    from Core.config import BATCH_MANIFEST_COLUMNS

    paths = _patch_isolated_db_paths(monkeypatch, tmp_path)
    batch_dir = paths["batches_dir"] / "Test_Batch_Norm"
    batch_dir.mkdir(parents=True, exist_ok=True)
    man_path = batch_dir / "Batch_Inventory_Manifest.csv"

    def _make_manifest_row(sku: str, set_name: str, cnum: str, player: str) -> dict:
        row = {col: "" for col in BATCH_MANIFEST_COLUMNS}
        row.update(
            {
                "Scan_Order": "1",
                "SKU": sku,
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Needs_Review": "False",
                "Set": set_name,
                "Subset_Parallel": "Base",
                "Card_Number": f"#{cnum}",
                "Player": player,
                "Team": "Yankees",
                "Copy_Number": "1",
                "Source_Batch": batch_dir.name,
            }
        )
        return row

    raw_batch = pd.DataFrame(
        [
            _make_manifest_row("1000010", "2026 Topps  Baseball", "1", "Aaron Judge"),
            _make_manifest_row("1000011", " 2026\u00a0Topps\tBaseball ", "2", "Shohei Ohtani"),
        ],
        columns=BATCH_MANIFEST_COLUMNS,
    )
    raw_batch.to_csv(man_path, index=False, encoding="utf-8-sig")

    # Even with target_skus targeting only 1 row, apply_manifest_overrides_and_rename normalizes Set across manifest
    res_df, _, _ = db.apply_manifest_overrides_and_rename(
        batch_dir,
        target_skus={"1000010"},
        master_df_override=pd.DataFrame(),
    )
    assert list(res_df["Set"]) == ["2026 Topps Baseball", "2026 Topps Baseball"]
    disk_man = pd.read_csv(man_path, dtype=str, keep_default_na=False)
    assert list(disk_man["Set"]) == ["2026 Topps Baseball", "2026 Topps Baseball"]

    # Re-dirty one row on disk and commit via commit_batch_to_inventory_v2
    disk_man.at[0, "Set"] = "2026 Topps  Baseball"
    disk_man.at[1, "Set"] = "2026 Topps Baseball"
    disk_man.to_csv(man_path, index=False, encoding="utf-8-sig")

    commit_res = db.commit_batch_to_inventory_v2(
        batch_dir,
        move_images_and_archive=False,
        recalculate_sales_strategy=False,
    )
    assert commit_res["success"] is True
    assert commit_res["committed_cards"] == 2

    inv_disk = pd.read_csv(paths["inv_file"], dtype=str, keep_default_na=False)
    assert len(inv_disk) == 2
    assert set(inv_disk["Set"]) == {"2026 Topps Baseball"}
    assert list(inv_disk["SKU"]) == ["1000010", "1000011"]


def test_commit_batch_v1_normalizes_set_names(monkeypatch, tmp_path):
    import Core.database as db
    from Core.config import BATCH_MANIFEST_COLUMNS

    paths = _patch_isolated_db_paths(monkeypatch, tmp_path)
    batch_dir = paths["batches_dir"] / "Test_Batch_V1"
    batch_dir.mkdir(parents=True, exist_ok=True)
    man_path = batch_dir / "Batch_Inventory_Manifest.csv"

    row = {col: "" for col in BATCH_MANIFEST_COLUMNS}
    row.update(
        {
            "Scan_Order": "1",
            "SKU": "1000050",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026  Topps\u00a0Baseball ",
            "Subset_Parallel": "Base",
            "Card_Number": "#7",
            "Player": "Bobby Witt Jr.",
            "Team": "Royals",
            "Copy_Number": "1",
            "Source_Batch": batch_dir.name,
        }
    )
    pd.DataFrame([row], columns=BATCH_MANIFEST_COLUMNS).to_csv(man_path, index=False, encoding="utf-8-sig")

    res = db.commit_batch_to_inventory(
        batch_dir,
        move_images_and_archive=False,
        recalculate_sales_strategy=False,
    )
    assert res["committed_cards"] == 1
    inv_disk = pd.read_csv(paths["inv_file"], dtype=str, keep_default_na=False)
    assert list(inv_disk["Set"]) == ["2026 Topps Baseball"]


def test_process_scan_batch_normalizes_locked_and_identified_set_names(monkeypatch, tmp_path):
    import Core.batch_processor as bp
    import Core.vision_grader as vg

    paths = _patch_isolated_db_paths(monkeypatch, tmp_path)
    scan_dir = paths["input_dir"] / "Norm_Batch"
    scan_dir.mkdir(parents=True, exist_ok=True)

    # Create one lossless PNG front/back pair
    for fname in ("PS_1.png", "PS_2.png"):
        Image.new("RGB", (240, 180), (225, 225, 225)).save(scan_dir / fname, format="PNG")

    root_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps  Baseball",
                "Subset": "Base",
                "Card Number": "15",
                "Player": "Mookie Betts",
                "Team": "Dodgers",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": "15",
                "norm_player": "mookiebetts",
                "norm_team": "dodgers",
            }
        ]
    )

    def _fake_preprocess(front_raw, back_raw, **kwargs):
        return SimpleNamespace(
            front_upright_img=front_raw,
            back_upright_img=back_raw,
            front_id_crop_img=None,
            back_id_crop_img=None,
            front_box_px=(10, 10, 230, 170),
            back_box_px=(10, 10, 230, 170),
            ocr_bundle={"back_rotation_angle": 0},
            batch_geometry={"schema_version": 1, "front": {}, "back": {}},
            back_rotation_cw=0,
            pre_cnum="15",
        )

    def _fake_identify(**kwargs):
        # Verify clean_locked_set passed in was normalized
        assert kwargs.get("clean_locked_set") == "2026 Topps Baseball"
        return {
            "Set": " 2026  Topps\u00a0Baseball ",
            "Card_Number": "15",
            "Player": "Mookie Betts",
            "Team": "Dodgers",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 95,
            "OCR_Signals": "TestSignal",
            "Template_Similarity": 0.91,
            "Top_3_Template_Candidates": "Base(0.91)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
        }

    def _fake_pregrade(*args, **kwargs):
        assert kwargs.get("card_meta", {}).get("set_name") == "2026 Topps Baseball"
        return {
            "Centering_LR": "50/50",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Grading_Notes": "Synthetic test",
        }

    with (
        mock.patch.object(vg, "preprocess_raw_scan_pair_for_batch", side_effect=_fake_preprocess),
        mock.patch.object(vg, "identify_and_verify_card_pipeline", side_effect=_fake_identify),
        mock.patch.object(vg, "estimate_card_pregrade", side_effect=_fake_pregrade),
        mock.patch.object(vg, "build_corners_inspection_sheet", side_effect=lambda f, b, **kw: Image.new("RGB", (60, 60))),
        mock.patch.object(vg, "get_grading_diagnostics_path", return_value=tmp_path / "diag.json"),
        mock.patch.object(vg, "_flush_border_sig_cache", return_value=None),
        mock.patch("Core.neural_vision.flush_neural_embeddings_if_dirty", return_value=None),
    ):
        out_dir, manifest_df = bp.process_scan_batch(
            batch_name="Norm_Batch",
            source_folder=scan_dir,
            root_df=root_df,
            locked_set="  2026 Topps  Baseball\t",
            auto_split_flatbed=False,
        )

    assert list(manifest_df["Set"]) == ["2026 Topps Baseball"]
    disk_man = pd.read_csv(out_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert list(disk_man["Set"]) == ["2026 Topps Baseball"]


# ==============================================================================
# 4. normalize_inventory_set_names MAINTENANCE HELPER
# ==============================================================================
def test_normalize_inventory_set_names_dry_run_and_atomic_apply_idempotent(tmp_path):
    from Core.database import normalize_inventory_set_names

    inv_csv = tmp_path / "Inventory.csv"
    rows = [
        {
            "SKU": "1000101",
            "Status": "In Stock",
            "Set": "2026 Topps  Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Raw_Price": "5.00",
            "Custom_Notes": "Keep exact value",
        },
        {
            "SKU": "1000102",
            "Status": "Listed",
            "Set": "2026 Topps Baseball",
            "Subset": "Gold",
            "Card Number": "2",
            "Player": "Shohei Ohtani",
            "Raw_Price": "12.50",
            "Custom_Notes": "Untouched row",
        },
        {
            "SKU": "1000103",
            "Status": "In Stock",
            "Set": " 2026\u00a0Topps\tBaseball\n",
            "Subset": "Rainbow Foil",
            "Card Number": "3",
            "Player": "Juan Soto",
            "Raw_Price": "8.00",
            "Custom_Notes": "NBSP and tab",
        },
        {
            "SKU": "1000104",
            "Status": "PC / Hold",
            "Set": "2025 Bowman   Chrome",
            "Subset": "Prospects",
            "Card Number": "BCP-10",
            "Player": "Top Prospect",
            "Raw_Price": "3.25",
            "Custom_Notes": "Second set",
        },
    ]
    orig_cols = list(rows[0].keys())
    pd.DataFrame(rows, columns=orig_cols).to_csv(inv_csv, index=False, encoding="utf-8-sig")
    orig_bytes = inv_csv.read_bytes()
    orig_mtime = inv_csv.stat().st_mtime_ns
    orig_dir_entries = sorted(p.name for p in tmp_path.iterdir())

    # --- Dry run: reports exact changes, ZERO file mutation or lockfiles ---
    dry_res = normalize_inventory_set_names(inventory_path=inv_csv, dry_run=True)
    assert dry_res["success"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["applied"] is False
    assert dry_res["path"] == str(inv_csv)
    assert dry_res["rows_scanned"] == 4
    assert dry_res["rows_changed"] == 3
    assert dry_res["unique_sets_before"] == 4
    assert dry_res["unique_sets_after"] == 2
    assert dry_res["duplicate_set_variants_collapsed"] == 2
    assert len(dry_res["changed_examples"]) == 3
    assert len(dry_res["changes"]) == 3
    assert inv_csv.read_bytes() == orig_bytes
    assert inv_csv.stat().st_mtime_ns == orig_mtime
    assert sorted(p.name for p in tmp_path.iterdir()) == orig_dir_entries

    # --- Apply run (dry_run=False): atomic rewrite preserving SKUs, column order & other columns ---
    apply_res = normalize_inventory_set_names(inventory_path=inv_csv, dry_run=False)
    assert apply_res["success"] is True
    assert apply_res["dry_run"] is False
    assert apply_res["applied"] is True
    assert apply_res["rows_scanned"] == 4
    assert apply_res["rows_changed"] == 3
    assert apply_res["unique_sets_before"] == 4
    assert apply_res["unique_sets_after"] == 2
    assert apply_res["duplicate_set_variants_collapsed"] == 2

    # Ensure no leftover .tmp or .lock files
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Inventory.csv"]

    cleaned_df = pd.read_csv(inv_csv, dtype=str, keep_default_na=False)
    assert list(cleaned_df.columns) == orig_cols
    assert list(cleaned_df["SKU"]) == ["1000101", "1000102", "1000103", "1000104"]
    assert list(cleaned_df["Set"]) == [
        "2026 Topps Baseball",
        "2026 Topps Baseball",
        "2026 Topps Baseball",
        "2025 Bowman Chrome",
    ]
    assert list(cleaned_df["Status"]) == ["In Stock", "Listed", "In Stock", "PC / Hold"]
    assert list(cleaned_df["Player"]) == ["Aaron Judge", "Shohei Ohtani", "Juan Soto", "Top Prospect"]
    assert list(cleaned_df["Raw_Price"]) == ["5.00", "12.50", "8.00", "3.25"]
    assert list(cleaned_df["Custom_Notes"]) == [
        "Keep exact value",
        "Untouched row",
        "NBSP and tab",
        "Second set",
    ]

    # --- Second run is strictly idempotent (zero changes, no rewrite) ---
    after_first_bytes = inv_csv.read_bytes()
    after_first_mtime = inv_csv.stat().st_mtime_ns
    second_res = normalize_inventory_set_names(inventory_path=inv_csv, dry_run=False)
    assert second_res["success"] is True
    assert second_res["dry_run"] is False
    assert second_res["applied"] is False
    assert second_res["rows_scanned"] == 4
    assert second_res["rows_changed"] == 0
    assert second_res["unique_sets_before"] == 2
    assert second_res["unique_sets_after"] == 2
    assert second_res["duplicate_set_variants_collapsed"] == 0
    assert second_res["changes"] == []
    assert second_res["changed_examples"] == []
    assert inv_csv.read_bytes() == after_first_bytes
    assert inv_csv.stat().st_mtime_ns == after_first_mtime


def test_normalize_inventory_set_names_missing_and_empty_files(monkeypatch, tmp_path):
    import Core.database as db

    # Missing file via default INVENTORY_FILE
    missing_inv = tmp_path / "DoesNotExist.csv"
    monkeypatch.setattr(db, "INVENTORY_FILE", missing_inv)
    res_missing = db.normalize_inventory_set_names(dry_run=False)
    assert res_missing["success"] is True
    assert res_missing["applied"] is False
    assert res_missing["rows_scanned"] == 0
    assert res_missing["rows_changed"] == 0
    assert not missing_inv.exists()

    # CSV without a Set column
    no_set_csv = tmp_path / "NoSet.csv"
    pd.DataFrame([{"SKU": "1000001", "Player": "Test"}]).to_csv(no_set_csv, index=False, encoding="utf-8-sig")
    res_no_set = db.normalize_inventory_set_names(inventory_path=no_set_csv, dry_run=False)
    assert res_no_set["success"] is True
    assert res_no_set["applied"] is False
    assert res_no_set["rows_scanned"] == 1
    assert res_no_set["rows_changed"] == 0
