"""
Offline tests for:
  1. Lossless `.png` / `.jpg` / `.jpeg` discovery in `Core/database.py` (with `_C.` corner-sheet skip).
  2. Self-learning prototype commit loop (`commit_batch_to_inventory_v2` -> `LocalScannerPrototypeBank`).

All tests run strictly inside `tmp_path` with isolated env vars and monkeypatched config paths,
never touching any live user directories.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
from Core.color_calibration import LocalScannerPrototypeBank
from Core.parallel_inference import PatchEmbeddingExtractor


def _make_solid_card_rgb(color_rgb: tuple[int, int, int], size: tuple[int, int] = (120, 168)) -> np.ndarray:
    """Create a synthetic RGB card with a distinct colored border and neutral center."""
    w, h = size
    arr = np.full((h, w, 3), 210, dtype=np.uint8)
    bw = max(12, w // 7)
    bh = max(16, h // 7)
    arr[:bh, :] = color_rgb
    arr[-bh:, :] = color_rgb
    arr[:, :bw] = color_rgb
    arr[:, -bw:] = color_rgb
    # Add mild deterministic interior texture
    arr[bh + 10 : h - bh - 10, bw + 10 : w - bw - 10] = (95, 110, 125)
    return arr


def _save_card_image(path: Path, rgb: np.ndarray) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgb, mode="RGB").save(path)
    return path


def _isolate_database_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Redirect every Core.config / Core.database path into `tmp_path`."""
    base_dir = tmp_path / "Base"
    set_lib_dir = tmp_path / "SetLib"
    archive_dir = tmp_path / "Archive"

    data_dir = base_dir / "Data"
    cache_dir = base_dir / "Cache"
    logs_dir = base_dir / "Logs"
    batches_dir = set_lib_dir / "Unprocessed_Cards" / "Batches"
    reviewed_dir = set_lib_dir / "_My_Collection"
    ref_dir = set_lib_dir / "Reference_Library"
    input_dir = set_lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scan_dir = set_lib_dir / "Unprocessed_Cards" / "Raw_Scans"
    archive_scan_dir = archive_dir / "Raw_Scans"
    processed_archive_dir = archive_dir / "Processed_Batches"
    inventory_dir = data_dir
    inventory_file = data_dir / "Inventory.csv"
    active_batch_file = data_dir / "Active_Batch.csv"
    proto_dir = cache_dir / "Scanner_Prototypes"

    for d in (
        base_dir,
        data_dir,
        cache_dir,
        logs_dir,
        batches_dir,
        reviewed_dir,
        ref_dir,
        input_dir,
        fallback_scan_dir,
        archive_scan_dir,
        processed_archive_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    path_attrs = {
        "BASE_DIR": base_dir,
        "CACHE_DIR": cache_dir,
        "NEURAL_MODELS_DIR": cache_dir / "Library" / "Models",
        "LOGS_DIR": logs_dir,
        "BATCHES_DIR": batches_dir,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "REFERENCE_TEMPLATES_DIR": ref_dir,
        "INPUT_PATH": input_dir,
        "FALLBACK_SCAN_PATH": fallback_scan_dir,
        "ARCHIVE_SCAN_PATH": archive_scan_dir,
        "PROCESSED_ARCHIVE_DIR": processed_archive_dir,
        "INVENTORY_DIR": inventory_dir,
        "INVENTORY_FILE": inventory_file,
        "ACTIVE_BATCH_FILE": active_batch_file,
    }
    for attr, val in path_attrs.items():
        if hasattr(cfg, attr):
            monkeypatch.setattr(cfg, attr, val)
        if hasattr(db, attr):
            monkeypatch.setattr(db, attr, val)

    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    return {
        "base_dir": base_dir,
        "cache_dir": cache_dir,
        "proto_dir": proto_dir,
        "batches_dir": batches_dir,
        "reviewed_dir": reviewed_dir,
        "ref_dir": ref_dir,
        "input_dir": input_dir,
        "archive_scan_dir": archive_scan_dir,
        "processed_archive_dir": processed_archive_dir,
        "inventory_file": inventory_file,
    }


def test_database_discovers_png_jpg_jpeg_in_reviewed_and_ref_dirs_skipping_corner_sheets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    paths = _isolate_database_paths(monkeypatch, tmp_path)
    reviewed_set_dir = paths["reviewed_dir"] / "2026_Topps_Series_1"
    ref_set_dir = paths["ref_dir"] / "2026_Topps_Series_1"

    rgb = _make_solid_card_rgb((245, 130, 32))

    # Lossless .png / .PNG, .jpeg, .JPG in REVIEWED_CARDS_DIR plus _C corner sheets
    f1_name, b1_name, c1_name = cfg.build_card_image_filenames(
        "2026 Topps Series 1", "Base", "10", "Mike Trout", "1000105", ext=".png"
    )
    f2_name, _, _ = cfg.build_card_image_filenames(
        "2026 Topps Series 1", "Base", "10", "Mike Trout", "1000108", ext=".jpeg"
    )
    _, _, c_only_name = cfg.build_card_image_filenames(
        "2026 Topps Series 1", "Base", "11", "Aaron Judge", "1000999", ext=".jpg"
    )

    f_png = _save_card_image(reviewed_set_dir / f1_name, rgb)
    b_png = _save_card_image(reviewed_set_dir / (Path(b1_name).stem + ".PNG"), rgb)
    c_png = _save_card_image(reviewed_set_dir / c1_name, rgb)
    f_jpeg = _save_card_image(reviewed_set_dir / f2_name, rgb)
    # Corner-only SKU higher than 1000108 should be ignored by skip_corner_sheets=True
    c_only_jpg = _save_card_image(reviewed_set_dir / (Path(c_only_name).stem + ".JPG"), rgb)

    discovered = db.iter_reviewed_card_images()
    discovered_names = {p.name for p in discovered}
    assert f_png.name in discovered_names
    assert b_png.name in discovered_names
    assert f_jpeg.name in discovered_names
    assert c_png.name not in discovered_names
    assert c_only_jpg.name not in discovered_names

    # get_next_sku_int discovers .png and .jpeg fronts/backs and skips _C corner sheets
    assert db.get_next_sku_int() == 1000109

    # _index_reviewed_cards_by_sku skips _C when include_corner_sheets=False and keeps it by default
    idx_no_c = db._index_reviewed_cards_by_sku(include_corner_sheets=False)
    assert ("1000105", "F") in idx_no_c and idx_no_c[("1000105", "F")] == f_png
    assert ("1000105", "B") in idx_no_c and idx_no_c[("1000105", "B")] == b_png
    assert ("1000105", "C") not in idx_no_c
    assert ("1000999", "C") not in idx_no_c

    idx_with_c = db._index_reviewed_cards_by_sku(include_corner_sheets=True)
    assert ("1000105", "C") in idx_with_c and idx_with_c[("1000105", "C")] == c_png

    # get_existing_copy_count counts .png and .jpeg Fronts accurately and ignores _C.png
    assert db.get_existing_copy_count("2026 Topps Series 1", "Base", "10", "Mike Trout") == 2

    # resolve_template_reference_paths discovers .png references and skips _C.png
    ref_f_name, ref_b_name, ref_c_name = cfg.build_card_image_filenames(
        "2026 Topps Series 1", "Base", "10", "Mike Trout", "CID55", ext=".png"
    )
    _save_card_image(ref_set_dir / ref_c_name, rgb)
    ref_f = _save_card_image(ref_set_dir / ref_f_name, rgb)
    ref_b = _save_card_image(ref_set_dir / (Path(ref_b_name).stem + ".jpeg"), rgb)
    resolved = db.resolve_template_reference_paths("2026 Topps Series 1", "Base", "10")
    assert resolved["match_kind"] == "exact_card"
    assert Path(resolved["front_abs"]) == ref_f
    assert Path(resolved["back_abs"]) == ref_b


def test_commit_batch_v2_records_prototypes_and_reloads_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    paths = _isolate_database_paths(monkeypatch, tmp_path)
    batch_dir = paths["batches_dir"] / "Batch_Proto_Loop_01"
    batch_dir.mkdir(parents=True, exist_ok=True)

    orange_rgb = _make_solid_card_rgb((245, 130, 32))
    base_rgb = _make_solid_card_rgb((242, 242, 242))
    gold_rgb = _make_solid_card_rgb((218, 175, 45))

    # Card 1: PNG Front + Back + Corner sheet (with fanfold_0deg + penny_sleeve geom)
    f1 = "card1_F.png"
    b1 = "card1_B.png"
    c1 = "card1_C.png"
    _save_card_image(batch_dir / f1, orange_rgb)
    _save_card_image(batch_dir / b1, orange_rgb)
    _save_card_image(batch_dir / c1, orange_rgb)

    # Card 2: JPG Front + Back (with flatbed geom)
    f2 = "card2_F.jpg"
    b2 = "card2_B.jpg"
    _save_card_image(batch_dir / f2, base_rgb)
    _save_card_image(batch_dir / b2, base_rgb)

    # Card 3: JPEG Front (no geom entry -> defaults to "local_scanner")
    f3 = "card3_F.jpeg"
    _save_card_image(batch_dir / f3, gold_rgb)

    # Card 4: Missing front file -> should be skipped gracefully without breaking commit
    geom_manifest = {
        "1000201": {
            "schema_version": 1,
            "sku": "1000201",
            "scan_feed": "fanfold_0deg",
            "holder_type": "penny_sleeve",
        },
        "1000202": {
            "schema_version": 1,
            "sku": "1000202",
            "scan_feed": "flatbed",
            "holder_type": "flatbed",
        },
    }
    (batch_dir / "batch_geometry_manifest.json").write_text(
        json.dumps(geom_manifest, indent=2),
        encoding="utf-8",
    )

    manifest_df = pd.DataFrame(
        [
            {
                "SKU": "1000201",
                "Set": "2026 Topps Series 1",
                "Subset_Parallel": "Orange Sandglitter",
                "Card_Number": "10",
                "Player": "Mike Trout",
                "Team": "Angels",
                "Print_Run": "/25",
                "Front_File": f1,
                "Back_File": b1,
                "Corners_File": c1,
            },
            {
                "SKU": "1000202",
                "Set": "2026 Topps Series 1",
                "Subset_Parallel": "Base",
                "Card_Number": "99",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print_Run": "",
                "Front_File": f2,
                "Back_File": b2,
                "Corners_File": "",
            },
            {
                "SKU": "1000203",
                "Set": "2026 Topps Series 1",
                "Subset_Parallel": "Gold",
                "Card_Number": "17",
                "Player": "Shohei Ohtani",
                "Team": "Dodgers",
                "Print_Run": "/2026",
                "Front_File": f3,
                "Back_File": "",
                "Corners_File": "",
            },
            {
                "SKU": "1000204",
                "Set": "2026 Topps Series 1",
                "Subset_Parallel": "Rainbow Foil",
                "Card_Number": "50",
                "Player": "Mookie Betts",
                "Team": "Dodgers",
                "Print_Run": "",
                "Front_File": "does_not_exist_F.png",
                "Back_File": "",
                "Corners_File": "",
            },
        ]
    )
    manifest_df.to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    # Verify save() is called atomically ONCE at the end of commit (not once per card)
    save_calls: list[Path] = []
    orig_save = LocalScannerPrototypeBank.save

    def _spy_save(self: LocalScannerPrototypeBank) -> tuple[Path, Path]:
        save_calls.append(self.storage_dir)
        return orig_save(self)

    monkeypatch.setattr(LocalScannerPrototypeBank, "save", _spy_save)

    res = db.commit_batch_to_inventory_v2(
        batch_dir,
        move_images_and_archive=True,
        recalculate_sales_strategy=False,
    )

    assert res["success"] is True
    assert res["committed_cards"] == 4
    assert res["prototypes_recorded"] == 3
    assert len(save_calls) == 1
    assert save_calls[0] == paths["proto_dir"]

    # Prototype files must exist strictly inside tmp_path's Cache/Scanner_Prototypes
    vec_file = paths["proto_dir"] / "prototypes_vectors.npz"
    meta_file = paths["proto_dir"] / "prototypes_meta.json"
    assert vec_file.is_file()
    assert meta_file.is_file()

    # Reload bank from disk and verify metadata + query fidelity
    reloaded = LocalScannerPrototypeBank(storage_dir=paths["proto_dir"])
    assert len(reloaded) == 3

    meta_payload = json.loads(meta_file.read_text(encoding="utf-8"))
    by_subset = {entry["subset_name"]: entry for entry in meta_payload["prototypes"]}
    assert by_subset["Orange Sandglitter"]["scanner_source"] == "fanfold_0deg:penny_sleeve"
    assert by_subset["Orange Sandglitter"]["sample_count"] == 1
    assert by_subset["Orange Sandglitter"]["has_lab_stats"] is True
    assert by_subset["Base"]["scanner_source"] == "flatbed"
    assert by_subset["Gold"]["scanner_source"] == "local_scanner"

    # Querying reloaded bank with an Orange Sandglitter scan must rank Orange Sandglitter #1
    extractor = PatchEmbeddingExtractor(auto_discover_model=False)
    _, q_border, _ = extractor.extract(orange_rgb)
    q_emb = extractor.pool_border_embedding(q_border)
    matches = reloaded.query(
        set_name="2026 Topps Series 1",
        border_embedding=q_emb,
        card_rgb=orange_rgb,
        top_k=3,
    )
    assert len(matches) == 3
    assert matches[0].subset_name == "Orange Sandglitter"
    assert matches[0].similarity > matches[1].similarity


def test_commit_batch_v2_never_fails_when_prototype_update_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    paths = _isolate_database_paths(monkeypatch, tmp_path)
    batch_dir = paths["batches_dir"] / "Batch_Proto_Error_Guard"
    batch_dir.mkdir(parents=True, exist_ok=True)

    _save_card_image(batch_dir / "guard_F.png", _make_solid_card_rgb((40, 120, 220)))
    pd.DataFrame(
        [
            {
                "SKU": "1000301",
                "Set": "2026 Topps Series 1",
                "Subset_Parallel": "Blue",
                "Card_Number": "7",
                "Player": "Bobby Witt Jr.",
                "Team": "Royals",
                "Print_Run": "/150",
                "Front_File": "guard_F.png",
                "Back_File": "",
                "Corners_File": "",
            }
        ]
    ).to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    def _exploding_extractor(*_args, **_kwargs):
        raise RuntimeError("Simulated ONNX/prototype failure")

    monkeypatch.setattr("Core.parallel_inference.PatchEmbeddingExtractor", _exploding_extractor)

    logs: list[str] = []
    res = db.commit_batch_to_inventory_v2(
        batch_dir,
        move_images_and_archive=False,
        log_cb=logs.append,
        recalculate_sales_strategy=False,
    )

    assert res["success"] is True
    assert res["committed_cards"] == 1
    assert res["prototypes_recorded"] == 0
    assert paths["inventory_file"].is_file()
    inv_df = pd.read_csv(paths["inventory_file"], dtype=str, keep_default_na=False)
    assert len(inv_df) == 1
    assert inv_df.iloc[0]["SKU"] == "1000301"
    assert any("LocalScannerPrototypeBank update skipped" in msg for msg in logs)
