"""Isolated offline tests for Deep-Dive Crop, Mirror, Assisted Edge Snap & Session Undo.

All tests run strictly against isolated `tmp_path` environments (`CARDS_BASE_DIR`,
`TABULAS_SET_LIBRARY_DIR`, `TABULAS_ARCHIVE_DIR`) and NEVER modify `sandbox_fixtures/`
or any live user directories.
"""

from __future__ import annotations

import importlib
import json
import shutil
import time
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw

from Core.card_geometry import (
    assisted_snap_card_edges,
    mirror_geometry_across_card,
)
from Core.image_deskew import (
    ensure_deep_dive_session_snapshot,
    ensure_raw_original_backup,
    has_deep_dive_session_snapshot,
    prune_stale_session_snapshots,
    rect_xywh_to_xyxy,
    rect_xyxy_to_xywh,
    render_non_destructive_card_transform,
    resolve_existing_raw_original_path,
    restore_deep_dive_session_snapshot,
)

FIXTURES_REPRO_DIR = Path(__file__).resolve().parents[1] / "sandbox_fixtures" / "deep_dive_repro"


def _make_synthetic_card(
    canvas_w: int,
    canvas_h: int,
    card_box: tuple[int, int, int, int],
    *,
    bed_rgb: tuple[int, int, int] = (242, 242, 240),
    card_rgb: tuple[int, int, int] = (212, 196, 168),
    inner_rgb: tuple[int, int, int] = (38, 72, 134),
    pre_skew_cw_deg: float = 0.0,
    add_sleeve_glare: bool = False,
    add_corner_markers: bool = False,
) -> Image.Image:
    """Builds a crisp synthetic card scan on a uniform scanner bed."""
    arr = np.full((canvas_h, canvas_w, 3), bed_rgb, dtype=np.uint8)
    x1, y1, x2, y2 = card_box
    cw, ch = x2 - x1, y2 - y1

    if add_sleeve_glare:
        # Thin bright 2px specular sleeve glare line 10px outside the true physical card
        gx1, gy1 = max(2, x1 - 10), max(2, y1 - 10)
        gx2, gy2 = min(canvas_w - 3, x2 + 10), min(canvas_h - 3, y2 + 10)
        cv2.rectangle(arr, (gx1, gy1), (gx2, gy2), (255, 255, 255), 2)

    # Physical card exterior with crisp border edge
    cv2.rectangle(arr, (x1, y1), (x2, y2), card_rgb, -1)
    cv2.rectangle(arr, (x1, y1), (x2, y2), (55, 50, 46), 2)

    # Inner artwork frame
    ix1, iy1 = x1 + int(cw * 0.12), y1 + int(ch * 0.12)
    ix2, iy2 = x2 - int(cw * 0.12), y2 - int(ch * 0.12)
    cv2.rectangle(arr, (ix1, iy1), (ix2, iy2), inner_rgb, -1)
    # Asymmetric top-right badge to make 90/180/270 orientation unambiguous
    cv2.rectangle(arr, (ix2 - int(cw * 0.22), iy1 + 6), (ix2 - 6, iy1 + int(ch * 0.18)), (225, 60, 45), -1)

    if add_corner_markers:
        m = max(12, min(20, int(min(cw, ch) * 0.06)))
        arr[y1 : y1 + m, x1 : x1 + m] = (240, 20, 20)      # TL red
        arr[y1 : y1 + m, x2 - m : x2] = (20, 235, 30)      # TR green
        arr[y2 - m : y2, x1 : x1 + m] = (20, 40, 245)      # BL blue
        arr[y2 - m : y2, x2 - m : x2] = (245, 235, 20)     # BR yellow

    if abs(pre_skew_cw_deg) > 1e-4:
        mat = cv2.getRotationMatrix2D((canvas_w * 0.5, canvas_h * 0.5), -pre_skew_cw_deg, 1.0)
        arr = cv2.warpAffine(
            arr,
            mat,
            (canvas_w, canvas_h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=tuple(float(c) for c in bed_rgb),
        )

    return Image.fromarray(arr, mode="RGB")


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache").mkdir(parents=True, exist_ok=True)
    (set_lib / "_My_Collection" / "Test Set").mkdir(parents=True, exist_ok=True)
    (set_lib / "Unprocessed_Cards" / "Batches").mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as idesk
    import Core.vision_grader as vg

    importlib.reload(cfg)
    importlib.reload(db)
    importlib.reload(vg)
    importlib.reload(idesk)
    cfg.ensure_directories()
    return cfg, db, vg, idesk


# ==============================================================================
# 1. COORDINATE CONVERSION HELPERS
# ==============================================================================
def test_rect_coordinate_conversions_roundtrip_and_clamping():
    xywh = [0.12345, 0.2, 0.5, 0.65]
    xyxy = rect_xywh_to_xyxy(xywh)
    assert xyxy == [0.1235, 0.2, 0.6235, 0.85]
    back = rect_xyxy_to_xywh(xyxy)
    assert back == [0.1235, 0.2, 0.5, 0.65]

    # Clamping outside [0, 1]
    assert rect_xywh_to_xyxy([-0.1, 0.8, 0.5, 0.5]) == [0.0, 0.8, 0.4, 1.0]
    assert rect_xyxy_to_xywh([-0.2, 0.1, 1.3, 0.9]) == [0.0, 0.1, 1.0, 0.8]

    # Invalid inputs
    assert rect_xywh_to_xyxy(None) is None
    assert rect_xywh_to_xyxy([0.1, 0.1, 0.0, 0.5]) is None
    assert rect_xyxy_to_xywh([0.5, 0.5, 0.4, 0.8]) is None
    assert rect_xyxy_to_xywh([float("nan"), 0.1, 0.5, 0.8]) is None


# ==============================================================================
# 2. NON-DESTRUCTIVE TRANSFORM RENDERER & ASPECT RATIO INVARIANT
# ==============================================================================
def test_render_non_destructive_mini_and_standard_aspect_ratio_invariant(tmp_path, monkeypatch):
    _, _, _, idesk = _setup_isolated_env(tmp_path, monkeypatch)

    # Synthetic Mini (1.5" x 2.625" = 300 x 525 px, AR = 0.5714) on 600x840 portrait bed
    mini_img = _make_synthetic_card(600, 840, (150, 158, 450, 683))
    mini_p = tmp_path / "mini_card.png"
    mini_img.save(mini_p, format="PNG")

    res_mini = idesk.render_non_destructive_card_transform(
        mini_p,
        coarse_rot_deg=0,
        straighten_deg=0.0,
        crop_mode="auto",
        card_size="mini",
    )
    assert res_mini["success"] is True
    assert res_mini["orientation"] == "portrait"
    assert res_mini["card_size"] == "mini"
    # True Mini AR = 1.5 / 2.625 = 0.5714; uniform 5.5% margin preserves exact AR!
    assert abs(res_mini["aspect_ratio"] - (1.5 / 2.625)) < 0.03

    # Rotate 90 deg CW -> landscape Mini (AR = 2.625 / 1.5 = 1.75)
    res_mini_90 = idesk.render_non_destructive_card_transform(
        mini_p,
        coarse_rot_deg=90,
        straighten_deg=0.0,
        crop_mode="auto",
        card_size="mini",
    )
    assert res_mini_90["orientation"] == "landscape"
    assert abs(res_mini_90["aspect_ratio"] - (2.625 / 1.5)) < 0.06

    # Synthetic Standard (2.5" x 3.5" = 400 x 560 px, AR = 0.7143)
    std_img = _make_synthetic_card(640, 860, (120, 150, 520, 710))
    std_p = tmp_path / "std_card.png"
    std_img.save(std_p, format="PNG")
    res_std = idesk.render_non_destructive_card_transform(
        std_p,
        coarse_rot_deg=0,
        straighten_deg=0.0,
        crop_mode="auto",
        card_size="standard",
    )
    assert res_std["orientation"] == "portrait"
    assert abs(res_std["aspect_ratio"] - (2.5 / 3.5)) < 0.03


def test_render_non_destructive_manual_crop_with_edge_border_expansion(tmp_path, monkeypatch):
    _, _, _, idesk = _setup_isolated_env(tmp_path, monkeypatch)

    bed = (236, 238, 240)
    img = _make_synthetic_card(400, 560, (20, 20, 380, 540), bed_rgb=bed)
    p = tmp_path / "edge_manual.png"
    img.save(p, format="PNG")

    # Expand manual crop 10% beyond left and top scan edges
    res = idesk.render_non_destructive_card_transform(
        p,
        crop_mode="manual",
        manual_crop_box_norm=[-0.10, -0.10, 0.90, 0.90],
        expand_manual_border=True,
    )
    assert res["success"] is True
    assert res["padded"] is True
    assert res["output_size"] == [400, 560]
    arr = np.asarray(res["image"])
    # Expanded top-left margin must be cleanly filled with sampled scanner bed RGB (zero black fill)
    patch = arr[:20, :20]
    assert int(patch.min()) > 200
    assert np.max(np.abs(np.median(patch.reshape(-1, 3), axis=0) - np.array(bed))) <= 5.0


def test_edge_padded_rotation_preserves_all_4_corners_near_border(tmp_path, monkeypatch):
    _, _, _, idesk = _setup_isolated_env(tmp_path, monkeypatch)

    # Mini card sitting tightly 4px from scan edges
    img = _make_synthetic_card(
        320,
        552,
        (4, 4, 316, 548),
        bed_rgb=(240, 240, 238),
        add_corner_markers=True,
    )
    p = tmp_path / "tight_mini.png"
    img.save(p, format="PNG")

    res = idesk.render_non_destructive_card_transform(
        p,
        coarse_rot_deg=0,
        straighten_deg=7.5,
        crop_mode="none",
        pad_edge_rotations=True,
    )
    assert res["success"] is True
    arr = np.asarray(res["image"])
    tl_px = np.count_nonzero((arr[:, :, 0] > 200) & (arr[:, :, 1] < 80) & (arr[:, :, 2] < 80))
    tr_px = np.count_nonzero((arr[:, :, 0] < 80) & (arr[:, :, 1] > 190) & (arr[:, :, 2] < 90))
    bl_px = np.count_nonzero((arr[:, :, 0] < 80) & (arr[:, :, 1] < 100) & (arr[:, :, 2] > 200))
    br_px = np.count_nonzero((arr[:, :, 0] > 200) & (arr[:, :, 1] > 190) & (arr[:, :, 2] < 80))
    assert tl_px >= 180, f"TL corner clipped ({tl_px}px)"
    assert tr_px >= 180, f"TR corner clipped ({tr_px}px)"
    assert bl_px >= 180, f"BL corner clipped ({bl_px}px)"
    assert br_px >= 180, f"BR corner clipped ({br_px}px)"


def test_cumulative_non_destructive_composition_all_orders(tmp_path, monkeypatch):
    """Verifies Straighten -> Auto-Crop, Auto-Crop -> Straighten, and Manual Crop -> Straighten
    all preserve coarse_rot_deg + straighten_deg cleanly via transform_state with zero distortion.
    """
    cfg, db, vg, idesk = _setup_isolated_env(tmp_path, monkeypatch)

    inv_dir = cfg.REVIEWED_CARDS_DIR / "Test Set"
    inv_dir.mkdir(parents=True, exist_ok=True)
    sku = "2001001"
    f_name = "Test_Set_Base_1_Player_2001001_F.png"
    b_name = "Test_Set_Base_1_Player_2001001_B.png"
    f_path = inv_dir / f_name
    b_path = inv_dir / b_name

    # Skewed portrait Standard card on bed
    front_im = _make_synthetic_card(540, 756, (90, 126, 450, 630), pre_skew_cw_deg=-3.5)
    back_im = _make_synthetic_card(540, 756, (90, 126, 450, 630), pre_skew_cw_deg=3.5)
    front_im.save(f_path, format="PNG")
    back_im.save(b_path, format="PNG")

    row = {col: "" for col in cfg.INVENTORY_COLUMNS}
    row.update({
        "SKU": sku,
        "Status": "In Stock",
        "Set": "Test Set",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Test Player",
        "Front_File": f_name,
        "Back_File": b_name,
    })
    db.save_inventory_df(pd.DataFrame([row]))

    # Order 1: Straighten (+3.5 deg) -> Auto-Crop
    r1 = idesk.apply_grading_micro_rotation(
        target_type="inventory",
        sku=sku,
        side="Front",
        angle_deg=3.5,
        mirror_opposite_side=True,
        session_id="sess_order_test",
    )
    assert r1["success"] is True
    assert idesk.has_deep_dive_session_snapshot("sess_order_test", sku) is True
    ts_f1 = r1["diagnostics"]["overrides"]["manual_geometry"]["front"]["transform_state"]
    assert ts_f1["straighten_deg"] == pytest.approx(3.5, abs=1e-3)

    r2 = idesk.apply_grading_uniform_crop(
        target_type="inventory",
        sku=sku,
        side="Front",
        card_size="standard",
        session_id="sess_order_test",
    )
    assert r2["success"] is True
    ts_f2 = r2["diagnostics"]["overrides"]["manual_geometry"]["front"]["transform_state"]
    # Straighten MUST survive Auto-Crop!
    assert ts_f2["straighten_deg"] == pytest.approx(3.5, abs=1e-3)
    assert ts_f2["crop_mode"] == "auto"
    assert abs(r2["cropMeta"]["front"]["aspect_ratio"] - (2.5 / 3.5)) < 0.08

    # Order 2: Auto-Crop -> Straighten (+1.0 deg more -> cumulative 4.5 deg, still auto-cropped!)
    r3 = idesk.apply_grading_micro_rotation(
        target_type="inventory",
        sku=sku,
        side="Front",
        angle_deg=1.0,
        mirror_opposite_side=False,
    )
    assert r3["success"] is True
    ts_f3 = r3["diagnostics"]["overrides"]["manual_geometry"]["front"]["transform_state"]
    assert ts_f3["straighten_deg"] == pytest.approx(4.5, abs=1e-3)
    assert ts_f3["crop_mode"] == "auto"

    # Order 3: Manual Crop -> Straighten (seed manual crop_mode in diagnostics, then straighten)
    diag_p = vg.get_grading_diagnostics_path(sku=sku, target_type="inventory", front_file=f_name)
    diag_data = vg.load_grading_diagnostics(diag_p)
    diag_data["overrides"]["manual_geometry"]["front"]["transform_state"]["crop_mode"] = "manual"
    diag_data["overrides"]["manual_geometry"]["front"]["transform_state"]["manual_crop_box_norm"] = [0.12, 0.12, 0.88, 0.88]
    vg.save_grading_diagnostics(diag_p, diag_data)

    r4 = idesk.apply_grading_micro_rotation(
        target_type="inventory",
        sku=sku,
        side="Front",
        angle_deg=-0.5,
        mirror_opposite_side=False,
    )
    assert r4["success"] is True
    ts_f4 = r4["diagnostics"]["overrides"]["manual_geometry"]["front"]["transform_state"]
    assert ts_f4["straighten_deg"] == pytest.approx(4.0, abs=1e-3)
    assert ts_f4["crop_mode"] == "manual"
    assert ts_f4["manual_crop_box_norm"] == [0.12, 0.12, 0.88, 0.88]


def test_real_repro_fixtures_mini_and_standard_no_aspect_distortion(tmp_path, monkeypatch):
    """Copies real Allen & Ginter Mini & Standard scans from sandbox_fixtures/deep_dive_repro
    into tmp_path and verifies zero aspect distortion including raw-landscape vs working-portrait.
    """
    if not FIXTURES_REPRO_DIR.is_dir():
        pytest.skip("sandbox_fixtures/deep_dive_repro not present")

    _, _, _, idesk = _setup_isolated_env(tmp_path, monkeypatch)

    landscape_mini_fixtures = sorted(FIXTURES_REPRO_DIR.glob("*Mini_50_Fish*"))[:2]
    std_fixtures = sorted(FIXTURES_REPRO_DIR.glob("Card004754_Page_1.jpg"))[:1]
    assert landscape_mini_fixtures, "Expected landscape Mini fixture(s) in deep_dive_repro"

    for src_f in landscape_mini_fixtures:
        work_p = tmp_path / src_f.name
        shutil.copy2(src_f, work_p)
        # Verify source is landscape raw scan, back up raw original, then rotate 90 deg CW to portrait
        with Image.open(work_p) as raw_im:
            assert raw_im.width > raw_im.height
        idesk.ensure_raw_original_backup(work_p)
        res_port = idesk.render_non_destructive_card_transform(
            work_p,
            coarse_rot_deg=90,
            straighten_deg=0.0,
            crop_mode="auto",
            card_size="mini",
            save_to_path=work_p,
        )
        assert res_port["success"] is True
        assert res_port["orientation"] == "portrait"
        # Allen & Ginter Mini physical AR = 1.5 / 2.625 = 0.5714 (allow real-world scan tolerance)
        assert 0.50 <= res_port["aspect_ratio"] <= 0.65, f"Mini AR distorted: {res_port['aspect_ratio']}"

    for src_s in std_fixtures:
        work_s = tmp_path / src_s.name
        shutil.copy2(src_s, work_s)
        res_std = idesk.render_non_destructive_card_transform(
            work_s,
            coarse_rot_deg=0,
            straighten_deg=1.5,
            crop_mode="auto",
            card_size="standard",
        )
        assert res_std["success"] is True
        assert res_std["orientation"] == "portrait"
        assert 0.64 <= res_std["aspect_ratio"] <= 0.78, f"Standard AR distorted: {res_std['aspect_ratio']}"


# ==============================================================================
# 3. HORIZONTAL FRONT <-> BACK GEOMETRY MIRRORING
# ==============================================================================
def test_mirror_geometry_across_card_outer_and_corners_only():
    rect = [0.12, 0.08, 0.82, 0.91]
    corners = {
        "tl": [0.12, 0.08],
        "tr": [0.82, 0.09],
        "bl": [0.13, 0.90],
        "br": [0.81, 0.91],
    }
    m1 = mirror_geometry_across_card(rect, corners)
    assert m1["outer_card_rect_norm"] == [0.18, 0.08, 0.88, 0.91]
    assert m1["outer_card_rect"] == [0.18, 0.08, 0.7, 0.83]
    assert m1["corners_norm"]["tl"] == [0.18, 0.09]
    assert m1["corners_norm"]["tr"] == [0.88, 0.08]
    assert m1["corners_norm"]["bl"] == [0.19, 0.91]
    assert m1["corners_norm"]["br"] == [0.87, 0.90]
    assert "inner_frame_rect" not in m1
    assert "inner_design_rect" not in m1

    # Involution check: mirroring twice recovers original exactly
    m2 = mirror_geometry_across_card(m1["outer_card_rect_norm"], m1["corners_norm"])
    assert m2["outer_card_rect_norm"] == rect
    assert m2["corners_norm"] == corners

    # Derive corners automatically when corners_norm=None
    m_auto = mirror_geometry_across_card(rect)
    assert m_auto["corners_norm"] == {
        "tl": [0.18, 0.08],
        "tr": [0.88, 0.08],
        "bl": [0.18, 0.91],
        "br": [0.88, 0.91],
    }


# ==============================================================================
# 4. ASSISTED EDGE SNAP (SUB-PIXEL ACCURACY, SLEEVE GLARE, CORRIDOR CLAMP)
# ==============================================================================
def test_assisted_snap_card_edges_subpixel_accuracy_and_sleeve_glare_resistance():
    # Standard card at exact [100, 120, 500, 680] inside 600x800 canvas with outer sleeve glare
    true_box = (100, 120, 500, 680)
    img = _make_synthetic_card(
        600,
        800,
        true_box,
        bed_rgb=(240, 240, 238),
        card_rgb=(195, 172, 138),
        add_sleeve_glare=True,
    )
    # Offset rough box by ±1.5% on all 4 sides
    rough_norm = [
        (true_box[0] - 0.015 * 600) / 600.0,
        (true_box[1] + 0.015 * 800) / 800.0,
        (true_box[2] + 0.015 * 600) / 600.0,
        (true_box[3] - 0.015 * 800) / 800.0,
    ]
    res = assisted_snap_card_edges(img, rough_norm, band_ratio=0.028)
    assert res["success"] is True
    assert res["used_fallback_sides"] == []
    assert res["edge_confidence"]["overall"] >= 0.55

    sx1, sy1, sx2, sy2 = res["snapped_outer_rect_norm"]
    err_l = abs(sx1 * 600.0 - true_box[0])
    err_r = abs(sx2 * 600.0 - true_box[2])
    err_t = abs(sy1 * 800.0 - true_box[1])
    err_b = abs(sy2 * 800.0 - true_box[3])
    assert err_l <= 2.0, f"Left snap error {err_l:.2f}px > 2px"
    assert err_r <= 2.0, f"Right snap error {err_r:.2f}px > 2px"
    assert err_t <= 2.0, f"Top snap error {err_t:.2f}px > 2px"
    assert err_b <= 2.0, f"Bottom snap error {err_b:.2f}px > 2px"

    assert -4.0 <= res["suggested_delta_skew_deg"] <= 4.0
    assert abs(res["suggested_delta_skew_deg"]) <= 0.5
    tel = res["edge_telemetry"]
    assert "gradient_polarity" in tel and "dominant" in tel["gradient_polarity"]
    assert tel["border_luma_delta"] > 5.0
    assert tel["corridor_px"]["x"] >= 8
    assert tel["corridor_px"]["y"] >= 8


def test_assisted_snap_corridor_clamp_and_flat_fallback():
    # Completely flat uniform image -> must retain rough box via fallback & never diverge
    flat = Image.new("RGB", (600, 800), (220, 220, 220))
    rough = [0.15, 0.12, 0.85, 0.88]
    res_flat = assisted_snap_card_edges(flat, rough, band_ratio=0.028)
    assert res_flat["snapped_outer_rect_norm"] == rough
    assert set(res_flat["used_fallback_sides"]) == {"left", "right", "top", "bottom"}

    # Strong decoy edge FAR outside the ±2.8% corridor -> must NOT jump to decoy
    arr = np.full((800, 600, 3), (240, 240, 240), dtype=np.uint8)
    cv2.rectangle(arr, (20, 20), (580, 780), (20, 20, 20), 6)  # decoy far outside rough box
    decoy_img = Image.fromarray(arr, mode="RGB")
    res_decoy = assisted_snap_card_edges(decoy_img, rough, band_ratio=0.028)
    for snapped_v, rough_v in zip(res_decoy["snapped_outer_rect_norm"], rough):
        assert abs(snapped_v - rough_v) <= 0.0285, f"Snapped {snapped_v} escaped corridor around {rough_v}"


def test_assisted_snap_with_virtual_straighten_deg():
    # Card pre-tilted by -2.5 deg; passing straighten_deg=+2.5 levels it virtually before snapping
    true_box = (110, 130, 490, 670)
    tilted = _make_synthetic_card(600, 800, true_box, pre_skew_cw_deg=-2.5)
    rough = [
        (true_box[0] - 8) / 600.0,
        (true_box[1] - 8) / 800.0,
        (true_box[2] + 8) / 600.0,
        (true_box[3] + 8) / 800.0,
    ]
    res = assisted_snap_card_edges(tilted, rough, straighten_deg=2.5, band_ratio=0.028)
    assert res["success"] is True
    assert res["edge_confidence"]["overall"] >= 0.50
    assert abs(res["suggested_delta_skew_deg"]) <= 1.0


# ==============================================================================
# 5. DEEP-DIVE SESSION UNDO SNAPSHOT STORE
# ==============================================================================
def test_session_undo_snapshot_byte_for_byte_restore_and_prune(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)

    work_dir = tmp_path / "working_cards"
    work_dir.mkdir(parents=True, exist_ok=True)
    front_p = work_dir / "card_F.png"
    back_p = work_dir / "card_B.png"
    corner_p = work_dir / "card_C.png"
    diag_p = work_dir / "card_diag.json"

    _make_synthetic_card(300, 420, (30, 40, 270, 380)).save(front_p, format="PNG")
    _make_synthetic_card(300, 420, (30, 40, 270, 380), card_rgb=(160, 190, 210)).save(back_p, format="PNG")
    _make_synthetic_card(120, 120, (10, 10, 110, 110)).save(corner_p, format="PNG")
    diag_p.write_text(json.dumps({"version": 1, "sku": "9001"}), encoding="utf-8")

    # Back up _Raw_Originals separately to verify Session Undo NEVER mutates _Raw_Originals
    raw_f = ensure_raw_original_backup(front_p)
    raw_f_bytes_before = raw_f.read_bytes()

    orig_front = front_p.read_bytes()
    orig_back = back_p.read_bytes()
    orig_corner = corner_p.read_bytes()
    orig_diag = diag_p.read_bytes()

    assert has_deep_dive_session_snapshot("sess_A", "9001") is False

    # First call creates snapshot
    s1 = ensure_deep_dive_session_snapshot("sess_A", "9001", front_p, back_p, corner_p, diag_p)
    assert s1["success"] is True
    assert s1["created"] is True
    assert s1["existed"] is False
    assert s1["has_session_snapshot"] is True
    assert has_deep_dive_session_snapshot("sess_A", "9001") is True

    # Mutate all 4 working files
    front_p.write_bytes(b"MUTATED_FRONT")
    back_p.write_bytes(b"MUTATED_BACK")
    corner_p.write_bytes(b"MUTATED_CORNER")
    diag_p.write_text(json.dumps({"version": 99, "mutated": True}), encoding="utf-8")

    # Second call MUST be idempotent (must NOT overwrite snapshot with mutated bytes!)
    s2 = ensure_deep_dive_session_snapshot("sess_A", "9001", front_p, back_p, corner_p, diag_p)
    assert s2["created"] is False
    assert s2["existed"] is True

    # Restore byte-for-byte
    rest = restore_deep_dive_session_snapshot("sess_A", "9001")
    assert rest["success"] is True
    assert rest["has_session_snapshot"] is False
    assert has_deep_dive_session_snapshot("sess_A", "9001") is False
    assert len(rest["restored_files"]) == 4

    assert front_p.read_bytes() == orig_front
    assert back_p.read_bytes() == orig_back
    assert corner_p.read_bytes() == orig_corner
    assert diag_p.read_bytes() == orig_diag

    # _Raw_Originals MUST remain completely intact
    assert resolve_existing_raw_original_path(front_p) == raw_f
    assert raw_f.read_bytes() == raw_f_bytes_before

    # Prune stale snapshots test
    s_old = ensure_deep_dive_session_snapshot("sess_old", "9002", front_p, back_p)
    s_new = ensure_deep_dive_session_snapshot("sess_new", "9003", front_p, back_p)
    assert s_old["created"] and s_new["created"]
    old_man = Path(s_old["snapshot_dir"]) / "manifest.json"
    m_data = json.loads(old_man.read_text(encoding="utf-8"))
    m_data["created_at_epoch"] = time.time() - 48 * 3600.0
    old_man.write_text(json.dumps(m_data), encoding="utf-8")

    pruned = prune_stale_session_snapshots(max_age_hours=24.0)
    assert pruned == 1
    assert has_deep_dive_session_snapshot("sess_old", "9002") is False
    assert has_deep_dive_session_snapshot("sess_new", "9003") is True
