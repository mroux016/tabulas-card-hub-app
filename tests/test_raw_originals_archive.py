"""Isolated offline tests for Archive-backed `_Raw_Originals`, multi-root migration,
market-data scoping fix, and startup updater version reconciliation.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from PIL import Image


def _make_card_img(path: Path, size: tuple[int, int] = (240, 336), rgb: tuple[int, int, int] = (40, 100, 180)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((size[1], size[0], 3), 245, dtype=np.uint8)
    arr[20 : size[1] - 20, 18 : size[0] - 18] = rgb
    Image.fromarray(arr).save(path, format="PNG" if path.suffix.lower() == ".png" else "JPEG")
    return path


def _setup_isolated_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    base_dir = tmp_path / "HubBase"
    set_lib_dir = tmp_path / "SetLibraryRoot"
    archive_dir = tmp_path / "ArchiveRoot"
    for d in (
        base_dir / "Data" / "Inventory_Management",
        base_dir / "Data" / "Checklists_and_Resources",
        base_dir / "Cache" / "System",
        base_dir / "Logs" / "Logs",
        set_lib_dir / "_My_Collection",
        set_lib_dir / "Unprocessed_Cards" / "Incoming_Scans",
        set_lib_dir / "Unprocessed_Cards" / "Batches",
        set_lib_dir / "Reference_Library",
        archive_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.config as cfg
    import Core.database as db

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "DATA_DIR", base_dir / "Data")
    monkeypatch.setattr(cfg, "CACHE_DIR", base_dir / "Cache")
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", set_lib_dir)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", set_lib_dir / "_My_Collection")
    monkeypatch.setattr(cfg, "INPUT_PATH", set_lib_dir / "Unprocessed_Cards" / "Incoming_Scans")
    monkeypatch.setattr(cfg, "BATCHES_DIR", set_lib_dir / "Unprocessed_Cards" / "Batches")
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", set_lib_dir / "Reference_Library")
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(cfg, "ARCHIVE_SCAN_PATH", archive_dir / "Raw_Scans")
    monkeypatch.setattr(cfg, "PROCESSED_ARCHIVE_DIR", archive_dir / "Committed_Batches")
    monkeypatch.setattr(cfg, "INVENTORY_FILE", base_dir / "Data" / "Inventory_Management" / "Inventory.csv")
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", base_dir / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv")

    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", set_lib_dir / "_My_Collection")
    monkeypatch.setattr(db, "INPUT_PATH", set_lib_dir / "Unprocessed_Cards" / "Incoming_Scans")
    monkeypatch.setattr(db, "BATCHES_DIR", set_lib_dir / "Unprocessed_Cards" / "Batches")
    monkeypatch.setattr(db, "ARCHIVE_SCAN_PATH", archive_dir / "Raw_Scans")
    monkeypatch.setattr(db, "PROCESSED_ARCHIVE_DIR", archive_dir / "Committed_Batches")
    monkeypatch.setattr(db, "INVENTORY_FILE", base_dir / "Data" / "Inventory_Management" / "Inventory.csv")
    monkeypatch.setattr(db, "CHECKLIST_PATH", base_dir / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv")
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    return {
        "base_dir": base_dir,
        "set_lib_dir": set_lib_dir,
        "archive_dir": archive_dir,
        "cfg": cfg,
        "db": db,
    }


def test_multi_root_path_mirroring_no_collisions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    env = _setup_isolated_roots(monkeypatch, tmp_path)
    import Core.image_deskew as ideskew

    arc_root = env["archive_dir"] / "_Raw_Originals"
    assert env["cfg"].get_raw_originals_archive_root() == arc_root

    p_coll = env["set_lib_dir"] / "_My_Collection" / "2026_Topps" / "1007083_F.png"
    p_batch = env["set_lib_dir"] / "Unprocessed_Cards" / "Batches" / "B1" / "PS_0001_F.png"
    p_base = env["base_dir"] / "Data" / "Scans" / "1007083_F.png"
    p_ext1 = tmp_path / "ExternalA" / "card_F.png"
    p_ext2 = tmp_path / "ExternalB" / "card_F.png"

    m_coll = ideskew.get_raw_original_path(p_coll)
    m_batch = ideskew.get_raw_original_path(p_batch)
    m_base = ideskew.get_raw_original_path(p_base)
    m_ext1 = ideskew.get_raw_original_path(p_ext1)
    m_ext2 = ideskew.get_raw_original_path(p_ext2)

    assert m_coll == arc_root / "SetLibrary" / "_My_Collection" / "2026_Topps" / "1007083_F.png"
    assert m_batch == arc_root / "SetLibrary" / "Unprocessed_Cards" / "Batches" / "B1" / "PS_0001_F.png"
    assert m_base == arc_root / "Base" / "Data" / "Scans" / "1007083_F.png"
    assert m_ext1.parent.parent == arc_root / "_external"
    assert m_ext1 != m_ext2


def test_batch_ingest_writes_archive_only_and_crop_rotate_revert(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    env = _setup_isolated_roots(monkeypatch, tmp_path)
    import Core.batch_processor as bp
    import Core.image_deskew as ideskew

    batch_dir = env["set_lib_dir"] / "Unprocessed_Cards" / "Batches" / "Batch_Test_Raw"
    batch_dir.mkdir(parents=True, exist_ok=True)
    src_raw = env["set_lib_dir"] / "Unprocessed_Cards" / "Incoming_Scans" / "Scan1" / "PS_0001_F.png"
    _make_card_img(src_raw, size=(240, 336), rgb=(50, 90, 170))
    work_f = batch_dir / "[2026_Topps]_[Base]_[#1]_[Player]_[1000001]_F.png"
    _make_card_img(work_f, size=(200, 290), rgb=(50, 90, 170))

    raw_dst = bp._save_raw_original_once(None, work_f, ".png", source_file_path=src_raw)
    assert raw_dst is not None
    assert raw_dst == ideskew.get_raw_original_path(work_f)
    assert raw_dst.is_file()
    assert not (batch_dir / "_Raw_Originals").exists()
    assert ideskew.has_raw_original_backup(work_f)

    # Revert restores original 240x336 dimensions from Archive
    rev = ideskew.revert_card_image_to_original(work_f)
    assert rev["success"] is True
    assert (rev["width"], rev["height"]) == (240, 336)

    # Legacy fallback + force_overwrite cleanup
    work_leg = batch_dir / "[2026_Topps]_[Base]_[#2]_[Legacy]_[1000002]_F.png"
    _make_card_img(work_leg, size=(200, 290), rgb=(90, 90, 90))
    leg_backup = ideskew.get_legacy_local_raw_original_path(work_leg)
    _make_card_img(leg_backup, size=(260, 360), rgb=(90, 90, 90))
    assert ideskew.resolve_existing_raw_original_path(work_leg) == leg_backup

    ideskew.ensure_raw_original_backup(work_leg, force_overwrite=True)
    assert ideskew.get_raw_original_path(work_leg).is_file()
    assert not leg_backup.exists()


def test_commit_v1_and_v2_relocate_raw_originals_and_revert(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    env = _setup_isolated_roots(monkeypatch, tmp_path)
    import Core.image_deskew as ideskew
    import Core.vision_grader as vg

    db = env["db"]
    set_name = "2026 Topps"
    man_cols = list(env["cfg"].BATCH_MANIFEST_COLUMNS)

    # --- Commit v2 ---
    b2 = env["set_lib_dir"] / "Unprocessed_Cards" / "Batches" / "B_V2"
    b2.mkdir(parents=True, exist_ok=True)
    f2, b2_fn, c2 = env["cfg"].build_card_image_filenames(set_name, "Base", "1", "Aaron Judge", "1000010", ext=".png")
    _make_card_img(b2 / f2, size=(200, 280))
    _make_card_img(b2 / b2_fn, size=(200, 280))
    _make_card_img(b2 / c2, size=(64, 64))
    _make_card_img(ideskew.get_raw_original_path(b2 / f2), size=(260, 360))
    _make_card_img(ideskew.get_raw_original_path(b2 / b2_fn), size=(260, 360))

    row2 = {c: "" for c in man_cols}
    row2.update({
        "Scan_Order": "1", "SKU": "1000010", "Status": "In Stock", "Hold_Tag": "For Sale",
        "Set": set_name, "Subset_Parallel": "Base", "Card_Number": "#1", "Player": "Aaron Judge",
        "Copy_Number": "1", "Front_File": f2, "Back_File": b2_fn, "Corners_File": c2, "Source_Batch": "B_V2",
    })
    pd.DataFrame([row2], columns=man_cols).to_csv(b2 / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    res_v2 = db.commit_batch_to_inventory_v2(b2, move_images_and_archive=True, recalculate_sales_strategy=False)
    assert res_v2["success"] is True

    dest_dir = env["set_lib_dir"] / "_My_Collection" / env["cfg"].sanitize_filename_part(set_name)
    assert not ideskew.get_raw_original_path(b2 / f2).exists()
    assert not ideskew.get_raw_original_path(b2 / f2).parent.exists()
    assert ideskew.get_raw_original_path(dest_dir / f2).is_file()
    assert ideskew.get_raw_original_path(dest_dir / b2_fn).is_file()

    # Revert committed SKU via revert_grading_card_raw_image
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", env["set_lib_dir"] / "_My_Collection")
    monkeypatch.setattr(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", env["base_dir"] / "Cache" / "Grading_Diagnostics")
    monkeypatch.setattr(vg, "recompute_grades_from_diagnostics", lambda diag, overrides=None: ({}, diag))
    monkeypatch.setattr(vg, "_apply_csv_grade_and_cache_roi", lambda df, idx, g, is_inventory=True: df)
    rev = ideskew.revert_grading_card_raw_image("inventory", "1000010", side="Both")
    assert rev["success"] is True
    assert rev["has_raw_original"] is True
    with Image.open(dest_dir / f2) as im_rev:
        assert im_rev.size == (260, 360)

    # --- Commit v1 ---
    b1 = env["set_lib_dir"] / "Unprocessed_Cards" / "Batches" / "B_V1"
    b1.mkdir(parents=True, exist_ok=True)
    f1, b1_fn, c1 = env["cfg"].build_card_image_filenames(set_name, "Base", "2", "Juan Soto", "1000011", ext=".png")
    _make_card_img(b1 / f1, size=(200, 280))
    _make_card_img(b1 / b1_fn, size=(200, 280))
    _make_card_img(b1 / c1, size=(64, 64))
    _make_card_img(ideskew.get_raw_original_path(b1 / f1), size=(250, 350))
    _make_card_img(ideskew.get_raw_original_path(b1 / b1_fn), size=(250, 350))

    row1 = {c: "" for c in man_cols}
    row1.update({
        "Scan_Order": "1", "SKU": "1000011", "Status": "In Stock", "Hold_Tag": "For Sale",
        "Set": set_name, "Subset_Parallel": "Base", "Card_Number": "#2", "Player": "Juan Soto",
        "Copy_Number": "1", "Front_File": f1, "Back_File": b1_fn, "Corners_File": c1, "Source_Batch": "B_V1",
    })
    pd.DataFrame([row1], columns=man_cols).to_csv(b1 / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    monkeypatch.setattr(db, "load_master_checklist", lambda *a, **kw: pd.DataFrame())
    res_v1 = db.commit_batch_to_inventory(b1, move_images_and_archive=True, recalculate_sales_strategy=False)
    assert res_v1["committed_cards"] == 1
    assert not ideskew.get_raw_original_path(b1 / f1).exists()
    assert ideskew.get_raw_original_path(dest_dir / f1).is_file()


def test_migrate_legacy_raw_originals_multi_root_and_conflicts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    env = _setup_isolated_roots(monkeypatch, tmp_path)
    import Core.image_deskew as ideskew

    # 1. Legacy file in SetLibrary (_My_Collection)
    work_sl = env["set_lib_dir"] / "_My_Collection" / "2026_Topps" / "1000020_F.png"
    _make_card_img(work_sl, size=(200, 280))
    leg_sl = ideskew.get_legacy_local_raw_original_path(work_sl)
    _make_card_img(leg_sl, size=(260, 360), rgb=(20, 140, 200))

    # 2. Legacy file in Base (CARDS_BASE_DIR)
    work_base = env["base_dir"] / "Data" / "Batches" / "B_Legacy" / "1000021_F.png"
    _make_card_img(work_base, size=(200, 280))
    leg_base = ideskew.get_legacy_local_raw_original_path(work_base)
    _make_card_img(leg_base, size=(260, 360), rgb=(200, 120, 20))

    # 3. Identical-size duplicate already in Archive
    work_dup = env["set_lib_dir"] / "_My_Collection" / "2026_Topps" / "1000022_F.png"
    _make_card_img(work_dup, size=(200, 280))
    leg_dup = ideskew.get_legacy_local_raw_original_path(work_dup)
    _make_card_img(leg_dup, size=(240, 336), rgb=(80, 80, 80))
    arc_dup = ideskew.get_raw_original_path(work_dup)
    arc_dup.parent.mkdir(parents=True, exist_ok=True)
    arc_dup.write_bytes(leg_dup.read_bytes())

    # 4. Size-mismatch conflict (must NOT delete source)
    work_conf = env["set_lib_dir"] / "_My_Collection" / "2026_Topps" / "1000023_F.png"
    _make_card_img(work_conf, size=(200, 280))
    leg_conf = ideskew.get_legacy_local_raw_original_path(work_conf)
    _make_card_img(leg_conf, size=(280, 380), rgb=(10, 20, 30))
    arc_conf = ideskew.get_raw_original_path(work_conf)
    _make_card_img(arc_conf, size=(120, 160), rgb=(220, 220, 220))

    # Dry-run preview
    prev = ideskew.migrate_legacy_raw_originals_to_archive(dry_run=True)
    assert prev["success"] is True
    assert prev["dry_run"] is True
    assert len(prev["roots_scanned"]) == 2
    assert prev["folders_found"] == 2
    assert prev["files_to_move"] == 2
    assert prev["files_already_in_archive"] == 1
    assert prev["files_skipped_conflict"] == 1
    assert leg_sl.is_file() and leg_base.is_file() and leg_dup.is_file() and leg_conf.is_file()

    # Apply migration
    res = ideskew.migrate_legacy_raw_originals_to_archive(dry_run=False)
    assert res["success"] is True
    assert res["dry_run"] is False
    assert res["files_moved"] == 2
    assert res["files_deduplicated"] == 1
    assert res["files_skipped_conflict"] == 1
    assert res["folders_removed"] == 1  # leg_base's _Raw_Originals became empty; leg_sl's still holds leg_conf
    assert not leg_sl.exists()
    assert not leg_base.exists()
    assert not leg_dup.exists()
    assert leg_conf.is_file()
    assert ideskew.get_raw_original_path(work_sl).is_file()
    assert ideskew.get_raw_original_path(work_base).is_file()

    # Post-migration revert works seamlessly
    rev = ideskew.revert_card_image_to_original(work_sl)
    assert rev["success"] is True
    assert (rev["width"], rev["height"]) == (260, 360)


def test_http_migrate_raw_originals_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    env = _setup_isolated_roots(monkeypatch, tmp_path)
    import Core.image_deskew as ideskew
    import launch_tabulas_hub as hub

    work_sl = env["set_lib_dir"] / "_My_Collection" / "2026_Topps" / "1000030_F.png"
    _make_card_img(work_sl, size=(200, 280))
    _make_card_img(ideskew.get_legacy_local_raw_original_path(work_sl), size=(260, 360))

    class _FakeHandler(hub._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses = []
            self.wfile = io.BytesIO()

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    def _post(path: str, payload: dict):
        h = _FakeHandler()
        body = json.dumps(payload).encode("utf-8")
        h.path = path
        h.headers = {"Content-Length": str(len(body))}
        h.rfile = io.BytesIO(body)
        h.do_POST()
        return h.responses[0]

    st_dry, res_dry = _post("/api/maintenance/migrate-raw-originals", {"dry_run": True})
    assert st_dry == 200
    assert res_dry["dry_run"] is True
    assert res_dry["files_to_move"] == 1

    st_app, res_app = _post("/api/maintenance/migrate-raw-originals", {"dry_run": False})
    assert st_app == 200
    assert res_app["dry_run"] is False
    assert res_app["files_moved"] == 1
