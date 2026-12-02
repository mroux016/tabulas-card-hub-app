"""Isolated offline tests for Sprint 1.5 geometry, card-size classification,
auto-place inner box, decoupled save vs reprocess, uniform revertible cropping,
and linked mirror micro-rotation.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw


def _make_mini_in_semi_rigid(
    w: int = 660,
    h: int = 960,
    landscape: bool = False,
) -> tuple[Image.Image, tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Synthesizes a tobacco Mini (1.5"x2.625", AR~0.571) inside an Ultra PRO semi-rigid
    with a visible outer weld seam and wide cool-blue translucent vinyl pocket.
    Returns (img, true_mini_box, holder_box).
    """
    if landscape:
        w, h = 960, 660
    arr = np.full((h, w, 3), (244, 244, 242), dtype=np.uint8)

    if landscape:
        # Left embossed vinyl tab x < 0.19*w, semi-rigid pocket from x=190..920, y=35..625
        holder_box = (190, 35, w - 40, h - 35)
        hx1, hy1, hx2, hy2 = holder_box
        # Translucent cool-blue vinyl pocket
        cv2.rectangle(arr, (hx1, hy1), (hx2, hy2), (194, 206, 218), -1)
        # Outer semi-rigid weld seam
        cv2.rectangle(arr, (hx1, hy1), (hx2, hy2), (140, 152, 166), 4)
        # Landscape tobacco Mini (~420x240, AR=1.75, filling ~24% of pocket)
        mx1, my1, mx2, my2 = 340, 180, 760, 420
    else:
        holder_box = (30, 40, w - 30, h - 40)
        hx1, hy1, hx2, hy2 = holder_box
        # Translucent cool-blue vinyl pocket
        cv2.rectangle(arr, (hx1, hy1), (hx2, hy2), (194, 206, 218), -1)
        # Outer semi-rigid weld seam
        cv2.rectangle(arr, (hx1, hy1), (hx2, hy2), (140, 152, 166), 4)
        # Portrait tobacco Mini (240x420 -> AR=0.5714, filling ~19% of holder)
        mx1, my1, mx2, my2 = 210, 270, 450, 690

    # Physical Mini card stock (warm ivory border + dark colored inner artwork)
    cv2.rectangle(arr, (mx1 - 2, my1 - 2), (mx2 + 2, my2 + 2), (130, 128, 122), 2)
    cv2.rectangle(arr, (mx1, my1), (mx2, my2), (236, 228, 206), -1)
    cv2.rectangle(arr, (mx1 + 22, my1 + 26), (mx2 - 22, my2 - 26), (48, 86, 134), -1)
    cv2.rectangle(arr, (mx1 + 44, my1 + 52), (mx2 - 44, my2 - 52), (186, 148, 92), -1)

    return Image.fromarray(arr, mode="RGB"), (mx1, my1, mx2, my2), holder_box


def _make_standard_or_oversized_card(
    w: int = 600,
    h: int = 840,
    margin: int = 50,
    asymmetric_inner: bool = False,
    with_scratch: bool = False,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    arr = np.full((h, w, 3), (236, 238, 240), dtype=np.uint8)
    cw = w - 2 * margin
    ch = int(round(cw * 1.4))
    margin_y = max(12, int(round((h - ch) * 0.5)))
    cx1, cy1, cx2, cy2 = margin, margin_y, w - margin, margin_y + ch
    cv2.rectangle(arr, (cx1 - 2, cy1 - 2), (cx2 + 2, cy2 + 2), (155, 158, 162), 2)
    cv2.rectangle(arr, (cx1, cy1), (cx2, cy2), (242, 240, 234), -1)
    if asymmetric_inner:
        ix1, iy1, ix2, iy2 = cx1 + 55, cy1 + 42, cx2 - 30, cy2 - 42
    else:
        ix1, iy1, ix2, iy2 = cx1 + 40, cy1 + 44, cx2 - 40, cy2 - 44
    cv2.rectangle(arr, (ix1, iy1), (ix2, iy2), (46, 82, 132), -1)
    cv2.rectangle(arr, (ix1 + 35, iy1 + 45), (ix2 - 35, iy2 - 45), (176, 182, 190), -1)
    if with_scratch:
        cv2.line(arr, (cx1 + 120, cy1 + 200), (cx1 + 260, cy1 + 300), (32, 34, 38), 4)
    return Image.fromarray(arr, mode="RGB"), (cx1, cy1, cx2, cy2)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    base_dir = tmp_path / "TabulasBase"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache").mkdir(parents=True, exist_ok=True)
    (set_lib / "_My_Collection" / "Test Sprint Set").mkdir(parents=True, exist_ok=True)
    batch_name = "2026-12-01_Sprint15_Batch"
    batch_dir = set_lib / "Unprocessed_Cards" / "Batches" / batch_name
    batch_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.card_geometry as cg
    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as ideskew
    import Core.vision_grader as vg

    importlib.reload(cfg)
    importlib.reload(db)
    importlib.reload(cg)
    importlib.reload(vg)
    importlib.reload(ideskew)
    cfg.ensure_directories()

    return {
        "cfg": cfg,
        "db": db,
        "cg": cg,
        "vg": vg,
        "ideskew": ideskew,
        "batch_name": batch_name,
        "batch_dir": batch_dir,
    }


def _seed_inventory_card(env: dict, sku: str = "1050001", with_scratch: bool = True):
    cfg = env["cfg"]
    db = env["db"]
    set_dir = cfg.REVIEWED_CARDS_DIR / "Test Sprint Set"
    set_dir.mkdir(parents=True, exist_ok=True)
    f_name = f"Test_Sprint_Set_Base_1_Player_{sku}_F.png"
    b_name = f"Test_Sprint_Set_Base_1_Player_{sku}_B.png"
    f_img, _ = _make_standard_or_oversized_card(w=600, h=840, margin=50, asymmetric_inner=True, with_scratch=with_scratch)
    b_img, _ = _make_standard_or_oversized_card(w=600, h=840, margin=50, asymmetric_inner=False, with_scratch=False)
    f_path = set_dir / f_name
    b_path = set_dir / b_name
    f_img.save(f_path, format="PNG")
    b_img.save(b_path, format="PNG")

    row = {col: "" for col in cfg.INVENTORY_COLUMNS}
    row.update({
        "SKU": sku,
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Set": "Test Sprint Set",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Sprint Player",
        "Front_File": f_name,
        "Back_File": b_name,
        "Raw_Price": "",
        "Valuation_Source": "Uncomped",
    })
    db.save_inventory_df(pd.DataFrame([row]))
    return sku, f_path, b_path


def _seed_batch_card(env: dict, sku: str = "2050001"):
    cfg = env["cfg"]
    batch_name = env["batch_name"]
    batch_dir = env["batch_dir"]
    f_name = f"Batch_Card_{sku}_F.jpg"
    b_name = f"Batch_Card_{sku}_B.jpg"
    f_img, _ = _make_standard_or_oversized_card(w=600, h=840, margin=50)
    b_img, _ = _make_standard_or_oversized_card(w=600, h=840, margin=50)
    f_path = batch_dir / f_name
    b_path = batch_dir / b_name
    f_img.save(f_path, format="JPEG", quality=96, subsampling=0)
    b_img.save(b_path, format="JPEG", quality=96, subsampling=0)

    b_row = {col: "" for col in cfg.BATCH_MANIFEST_COLUMNS}
    b_row.update({
        "Scan_Order": "1",
        "SKU": sku,
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Set": "Test Sprint Set",
        "Subset_Parallel": "Base",
        "Card_Number": "#2",
        "Player": "Batch Sprint Player",
        "Front_File": f_name,
        "Back_File": b_name,
        "Source_Batch": batch_name,
        "Raw_Price": "",
        "Valuation_Source": "Uncomped",
    })
    pd.DataFrame([b_row]).to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    bm_path = batch_dir / "batch_geometry_manifest.json"
    bm_path.write_text(
        json.dumps(
            {
                sku: {
                    "schema_version": 1,
                    "sku": sku,
                    "batch_name": batch_name,
                    "front": {"skew_deg": 5.5, "residual_skew_deg": 5.5, "deskew_applied": False, "image_size": [600, 840]},
                    "back": {"skew_deg": -5.5, "residual_skew_deg": -5.5, "deskew_applied": False, "image_size": [600, 840]},
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return sku, f_path, b_path, bm_path


# ==============================================================================
# 1. SEMI-RIGID MINI BOXING & CARD SIZE CLASSIFICATION
# ==============================================================================
def test_mini_in_semi_rigid_boxing_and_standard_oversized_preserved(isolated_env):
    vg = isolated_env["vg"]

    # Portrait tobacco Mini in Ultra PRO semi-rigid (with explicit holder_type and auto)
    mini_im, (mx1, my1, mx2, my2), (hx1, hy1, hx2, hy2) = _make_mini_in_semi_rigid(landscape=False)
    for h_arg in ("semi_rigid", None):
        box = vg.detect_physical_card_box(mini_im, holder_type=h_arg)
        # Must lock tightly onto Mini [210..450, 270..690], NOT outer semi-rigid weld seam [30..630, 40..920]
        assert box[0] >= mx1 - 25 and box[0] <= mx1 + 25, f"holder={h_arg} left drifted: {box} vs {(mx1, my1, mx2, my2)}"
        assert box[2] >= mx2 - 25 and box[2] <= mx2 + 25, f"holder={h_arg} right drifted: {box} vs {(mx1, my1, mx2, my2)}"
        assert box[1] >= my1 - 25 and box[1] <= my1 + 25, f"holder={h_arg} top drifted: {box} vs {(mx1, my1, mx2, my2)}"
        assert box[3] >= my2 - 25 and box[3] <= my2 + 25, f"holder={h_arg} bottom drifted: {box} vs {(mx1, my1, mx2, my2)}"
        ar = (box[2] - box[0]) / float(max(1, box[3] - box[1]))
        assert ar <= 0.63, f"Expected Mini aspect <=0.63, got {ar:.3f} (box={box})"

    # Landscape fanfold semi-rigid with Mini
    mini_land, (lmx1, lmy1, lmx2, lmy2), _ = _make_mini_in_semi_rigid(landscape=True)
    lbox = vg.detect_physical_card_box(mini_land, holder_type="semi_rigid", weak_edge_hint="bottom")
    assert lbox[0] >= lmx1 - 30 and lbox[2] <= lmx2 + 30, f"Landscape mini snapped to outer seam: {lbox}"
    assert lbox[1] >= lmy1 - 30 and lbox[3] <= lmy2 + 35, f"Landscape mini height drifted: {lbox}"

    # Standard 2.5x3.5 and Oversized 5x7 preserve full corners without clipping
    std_im, (sx1, sy1, sx2, sy2) = _make_standard_or_oversized_card(w=600, h=840, margin=45)
    sbox = vg.detect_physical_card_box(std_im)
    assert abs(sbox[0] - sx1) <= 18 and abs(sbox[2] - sx2) <= 18
    assert abs(sbox[1] - sy1) <= 18 and abs(sbox[3] - sy2) <= 18

    over_im, (ox1, oy1, ox2, oy2) = _make_standard_or_oversized_card(w=800, h=1120, margin=40)
    obox = vg.detect_physical_card_box(over_im, expected_format="oversized")
    assert abs(obox[0] - ox1) <= 18 and abs(obox[2] - ox2) <= 18
    assert abs(obox[1] - oy1) <= 18 and abs(obox[3] - oy2) <= 18


def test_detect_card_size_class_rules_and_reexport(isolated_env):
    cg = isolated_env["cg"]
    vg = isolated_env["vg"]
    assert vg.detect_card_size_class is cg.detect_card_size_class

    required_keys = {
        "detected_card_size",
        "effective_card_size",
        "card_aspect_ratio",
        "holder_area_ratio",
        "physical_width_in",
        "physical_height_in",
        "size_confidence",
        "reason",
    }

    # 1. Mini via aspect <= 0.625 + holder_area_ratio <= 0.36
    mini_im, mini_box, holder_box = _make_mini_in_semi_rigid(landscape=False)
    res_mini = cg.detect_card_size_class(mini_im, front_box=mini_box, holder_box=holder_box)
    assert required_keys.issubset(res_mini.keys())
    assert res_mini["detected_card_size"] == "mini"
    assert res_mini["effective_card_size"] == "mini"
    assert res_mini["card_aspect_ratio"] <= 0.625
    assert 0.0 < res_mini["holder_area_ratio"] <= 0.36

    # 2. Mini via calibrated DPI (< 2.1 in short side) even with standard aspect box
    std_im, std_box = _make_standard_or_oversized_card(w=600, h=840, margin=50)
    res_mini_dpi = cg.detect_card_size_class(std_im, front_box=std_box, dpi=300.0)
    assert res_mini_dpi["physical_width_in"] < 2.1
    assert res_mini_dpi["detected_card_size"] == "mini"
    assert res_mini_dpi["effective_card_size"] == "mini"

    # 3. Standard via aspect ~0.714 and calibrated 2.5x3.5 in
    res_std = cg.detect_card_size_class(std_im, front_box=std_box, dpi=200.0)
    assert res_std["detected_card_size"] == "standard"
    assert res_std["effective_card_size"] == "standard"
    assert 2.3 <= res_std["physical_width_in"] <= 2.7

    # 4. Oversized via calibrated DPI (min >= 4.2 in)
    res_over_dpi = cg.detect_card_size_class(std_im, front_box=std_box, dpi=100.0)
    assert res_over_dpi["physical_width_in"] >= 4.2
    assert res_over_dpi["detected_card_size"] == "oversized"
    assert res_over_dpi["effective_card_size"] == "oversized"

    # 5. Explicit card_size_hint always sets effective_card_size
    res_hint_over = cg.detect_card_size_class(std_im, front_box=std_box, card_size_hint="oversized")
    assert res_hint_over["effective_card_size"] == "oversized"

    res_hint_std = cg.detect_card_size_class(mini_im, front_box=mini_box, holder_box=holder_box, card_size_hint="standard")
    assert res_hint_std["detected_card_size"] == "mini"
    assert res_hint_std["effective_card_size"] == "standard"


# ==============================================================================
# 2. AUTO-PLACE INNER BOX FROM SAVED OUTER BOX
# ==============================================================================
def test_redetect_inner_box_and_auto_place_without_reprocess(isolated_env, monkeypatch):
    vg = isolated_env["vg"]
    sku, f_path, _ = _seed_inventory_card(isolated_env, sku="1050002", with_scratch=True)

    # Seed initial diagnostics (with planted scratch)
    insp = vg.inspect_card_grading_diagnostics("inventory", sku)
    assert insp["success"] is True
    assert insp["has_raw_original"] is False
    assert insp["has_raw_original_front"] is False
    assert insp["has_raw_original_back"] is False
    initial_defects = list(insp["diagnostics"]["confirmed_defects"])
    assert len(initial_defects) >= 1

    # Direct redetect_inner_box_from_outer must NEVER alter outer_card_rect
    with Image.open(f_path) as im:
        saved_outer = [0.0833, 0.0595, 0.8333, 0.881]
        inner_out = vg.redetect_inner_box_from_outer(im, saved_outer, card_size="standard")
    assert inner_out["outer_card_rect"] == saved_outer
    assert inner_out["inner_design_rect"] == inner_out["inner_frame_rect"]
    ix, iy, iw, ih = inner_out["inner_design_rect"]
    assert ix > saved_outer[0] and (ix + iw) < (saved_outer[0] + saved_outer[2])
    assert iy > saved_outer[1] and (iy + ih) < (saved_outer[1] + saved_outer[3])
    for key in ("lr_ratio", "tb_ratio", "lr_text", "tb_text", "left_pct", "right_pct", "top_pct", "bottom_pct", "centering_subgrade"):
        assert key in inner_out
    assert inner_out["left_pct"] + inner_out["right_pct"] == 100
    assert inner_out["top_pct"] + inner_out["bottom_pct"] == 100

    # Spy on estimate_card_pregrade to prove auto_place_inner_box_for_card NEVER invokes it
    calls = []
    orig_est = vg.estimate_card_pregrade
    monkeypatch.setattr(vg, "estimate_card_pregrade", lambda *a, **kw: (calls.append(1), orig_est(*a, **kw))[1])

    res = vg.auto_place_inner_box_for_card(
        target_type="inventory",
        sku=sku,
        side="Front",
        outer_card_rect=saved_outer,
        card_size="standard",
        save=True,
    )
    assert res["success"] is True
    assert calls == [], "auto_place_inner_box_for_card must NOT call estimate_card_pregrade"
    assert res["outer_card_rect"] == saved_outer
    assert res["inner_design_rect"] == res["inner_frame_rect"]
    assert res["diagnostics"]["overrides"]["manual_geometry"]["front"]["outer_card_rect"] == saved_outer
    assert res["diagnostics"]["overrides"]["manual_geometry"]["front"]["inner_frame_rect"] == res["inner_frame_rect"]
    assert len(res["diagnostics"]["confirmed_defects"]) == len(initial_defects), "Confirmed defects must not be wiped"


# ==============================================================================
# 3. DECOUPLED SAVE VS REPROCESS & HOLDER-EDGE FALSE POSITIVE
# ==============================================================================
def test_decoupled_flag_error_and_geometry_save_vs_reprocess(isolated_env, monkeypatch):
    vg = isolated_env["vg"]
    sku, _, _ = _seed_inventory_card(isolated_env, sku="1050003", with_scratch=True)

    insp = vg.inspect_card_grading_diagnostics("inventory", sku)
    assert insp["success"] is True

    # Inject a synthetic holder-edge false positive defect on Front edges into cached sidecar
    diag_path = vg.get_grading_diagnostics_path(sku=sku, target_type="inventory")
    diag = vg.load_grading_diagnostics(diag_path)
    holder_def = {
        "id": "front-edge-holder-001",
        "side": "Front",
        "category": "edges",
        "target": "edges",
        "type": "edge_chipping",
        "severity": 1.0,
        "penalty": 1.0,
        "confidence": 0.9,
        "bbox_norm": [0.01, 0.20, 0.02, 0.30],
        "marker_style": "arrow",
        "zone": "left-edge",
        "label": "Front edge chipping (left-edge)",
    }
    diag["raw_confirmed_defects"].append(holder_def)
    diag["confirmed_defects"].append(holder_def)
    vg.save_grading_diagnostics(diag_path, diag)

    calls = []
    orig_est = vg.estimate_card_pregrade
    monkeypatch.setattr(vg, "estimate_card_pregrade", lambda *a, **kw: (calls.append(1), orig_est(*a, **kw))[1])

    # 1. flag_grading_error_and_reevaluate with holder_edge_false_positive (default reprocess=False)
    flag_res = vg.flag_grading_error_and_reevaluate(
        target_type="inventory",
        sku=sku,
        payload={
            "errorType": "holder_edge_false_positive",
            "side": "Front",
            "notes": "Edge of Ultra PRO semi-rigid",
        },
    )
    assert flag_res["success"] is True
    assert flag_res["reprocessed"] is False
    assert calls == [], "flag_grading_error_and_reevaluate must NOT run estimate_card_pregrade when reprocess=False"
    assert "front-edge-holder-001" in flag_res["diagnostics"]["overrides"]["dismissed_defect_ids"]
    assert all(d["id"] != "front-edge-holder-001" for d in flag_res["diagnostics"]["confirmed_defects"])

    # 2. update_card_grading_geometry default reprocess=False with inner_design_rect alias & card_format="oversized"
    geom_res = vg.update_card_grading_geometry(
        target_type="inventory",
        sku=sku,
        payload={
            "side": "Front",
            "outer_card_rect": [0.06, 0.05, 0.88, 0.90],
            "inner_design_rect": [0.14, 0.11, 0.72, 0.78],
            "card_format": "oversized",
            "skew_deg": 1.25,
        },
    )
    assert geom_res["success"] is True
    assert geom_res["reprocessed"] is False
    assert calls == [], "update_card_grading_geometry must NOT run estimate_card_pregrade when reprocess=False"
    fc = geom_res["diagnostics"]["centering"]["front"]
    assert fc["outer_card_rect"] == [0.06, 0.05, 0.88, 0.9]
    assert fc["inner_frame_rect"] == [0.14, 0.11, 0.72, 0.78]
    assert fc["card_format"] == "oversized"
    assert fc["skew_deg"] == 1.25
    assert fc["lr"] == "50/50"

    # 3. update_card_grading_geometry with reprocess=True MUST run estimate_card_pregrade
    geom_re = vg.update_card_grading_geometry(
        target_type="inventory",
        sku=sku,
        payload={
            "side": "Front",
            "outer_card_rect": [0.06, 0.05, 0.88, 0.90],
            "inner_design_rect": [0.14, 0.11, 0.72, 0.78],
            "card_format": "oversized",
            "reprocess": True,
        },
    )
    assert geom_re["success"] is True
    assert geom_re["reprocessed"] is True
    assert len(calls) == 1


# ==============================================================================
# 4. UNIFORM REVERTIBLE CROP, RAW BACKUP & NON-DEGRADING RE-CROP
# ==============================================================================
def test_uniform_revertible_crop_raw_backup_and_non_degrading_recrop(isolated_env):
    ideskew = isolated_env["ideskew"]
    vg = isolated_env["vg"]
    sku, f_path, b_path = _seed_inventory_card(isolated_env, sku="1050004", with_scratch=False)

    orig_f_bytes = f_path.read_bytes()
    orig_b_bytes = b_path.read_bytes()

    # Pure helper check: uniform 5.5% margin without clipping corners across Standard/Mini/Oversized
    mini_im, mini_box, _ = _make_mini_in_semi_rigid(landscape=False)
    mw, mh = mini_box[2] - mini_box[0], mini_box[3] - mini_box[1]
    cropped_mini, meta_mini = ideskew.apply_uniform_card_crop(mini_im, card_size="mini", margin_ratio=0.055)
    assert meta_mini["card_size"] == "mini"
    assert meta_mini["margin_ratio"] == pytest.approx(0.055, abs=1e-4)
    # Output must include card + ~11% total margin (5.5% on each side) without clipping
    assert cropped_mini.width >= mw and cropped_mini.height >= mh
    assert cropped_mini.width < mini_im.width and cropped_mini.height < mini_im.height

    # High-level inventory uniform crop (Both sides)
    crop1 = ideskew.apply_grading_uniform_crop("inventory", sku, side="Both", card_size="standard")
    assert crop1["success"] is True
    assert crop1["has_raw_original"] is True
    assert crop1["has_raw_original_front"] is True
    assert crop1["has_raw_original_back"] is True
    assert crop1["frontCacheBust"] > 0 and crop1["backCacheBust"] > 0
    assert isinstance(crop1.get("rows"), list)

    raw_f = ideskew.get_raw_original_path(f_path)
    raw_b = ideskew.get_raw_original_path(b_path)
    assert raw_f.parent.name == ideskew.RAW_ORIGINALS_DIRNAME
    assert raw_f.read_bytes() == orig_f_bytes
    assert raw_b.read_bytes() == orig_b_bytes
    assert f_path.read_bytes() != orig_f_bytes

    # inspect_card_grading_diagnostics reports has_raw_original=True
    insp_after = vg.inspect_card_grading_diagnostics("inventory", sku)
    assert insp_after["has_raw_original"] is True
    assert insp_after["has_raw_original_front"] is True
    assert insp_after["has_raw_original_back"] is True

    # Repeated crop must source from untouched raw original (never degrade or shrink further!)
    with Image.open(f_path) as im_c1:
        size_c1 = im_c1.size
        arr_c1 = np.asarray(im_c1.convert("RGB"))
    crop2 = ideskew.apply_grading_uniform_crop("inventory", sku, side="Front", card_size="standard")
    assert crop2["success"] is True
    assert raw_f.read_bytes() == orig_f_bytes  # Raw backup never overwritten
    with Image.open(f_path) as im_c2:
        assert im_c2.size == size_c1
        assert np.array_equal(np.asarray(im_c2.convert("RGB")), arr_c1)

    # Revert restores byte-for-byte original while keeping raw backup intact
    rev = ideskew.revert_grading_card_raw_image("inventory", sku, side="Both")
    assert rev["success"] is True
    assert rev["has_raw_original"] is True
    assert f_path.read_bytes() == orig_f_bytes
    assert b_path.read_bytes() == orig_b_bytes
    assert raw_f.is_file() and raw_b.is_file()


# ==============================================================================
# 5. LINKED MIRROR ROTATION (+5.5° / -5.5°) VS INDEPENDENT ROTATION
# ==============================================================================
def test_linked_mirror_rotation_and_independent_rotation(isolated_env):
    ideskew = isolated_env["ideskew"]
    batch_name = isolated_env["batch_name"]
    sku, f_path, b_path, bm_path = _seed_batch_card(isolated_env, sku="2050002")

    orig_f_bytes = f_path.read_bytes()
    orig_b_bytes = b_path.read_bytes()

    # 1. Linked mirror rotation: Front +5.5° -> Back automatically rotated -5.5°
    res_linked = ideskew.apply_grading_micro_rotation(
        target_type="batch",
        sku=sku,
        batch_name=batch_name,
        side="Front",
        angle_deg=5.5,
        mirror_opposite_side=True,
    )
    assert res_linked["success"] is True
    assert res_linked["angleDeg"] == pytest.approx(5.5, abs=1e-3)
    assert res_linked["mirrored"] is True
    assert res_linked["mirroredSide"] == "Back"
    assert res_linked["mirroredAngleDeg"] == pytest.approx(-5.5, abs=1e-3)
    assert res_linked["frontCacheBust"] > 0
    assert res_linked["backCacheBust"] > 0
    assert res_linked["has_raw_original"] is True
    assert f_path.read_bytes() != orig_f_bytes
    assert b_path.read_bytes() != orig_b_bytes
    assert ideskew.get_raw_original_path(f_path).read_bytes() == orig_f_bytes
    assert ideskew.get_raw_original_path(b_path).read_bytes() == orig_b_bytes

    bm_data = json.loads(bm_path.read_text(encoding="utf-8"))
    assert bm_data[sku]["front"]["skew_deg"] == 0.0
    assert bm_data[sku]["back"]["skew_deg"] == 0.0
    assert bm_data[sku]["front"]["micro_rotate_deg"] == pytest.approx(5.5, abs=1e-2)
    assert bm_data[sku]["back"]["micro_rotate_deg"] == pytest.approx(-5.5, abs=1e-2)

    # 2. Independent rotation (mirror_opposite_side=False): Back must remain untouched
    b_bytes_before = b_path.read_bytes()
    res_indep = ideskew.apply_grading_micro_rotation(
        target_type="batch",
        sku=sku,
        batch_name=batch_name,
        side="Front",
        angle_deg=-1.5,
        mirror_opposite_side=False,
    )
    assert res_indep["success"] is True
    assert res_indep["mirrored"] is False
    assert res_indep["mirroredSide"] is None
    assert res_indep["backCacheBust"] == 0
    assert b_path.read_bytes() == b_bytes_before
