"""
Comprehensive isolated test suite for Batch Processor v2 & Pre-Rotation Geometry Rebuild.

Covers:
  1. Multi-format scan pairing (PNG/JPG odd/even, natural numeric sort, zero-shift orphans,
     explicit _F/_B, parent folder holder hints, legacy 2-page PDFs, flatbed _FBCard PDFs).
  2. Holder-aware 0 deg fanfold pre-rotation edge detection (penny_sleeve Standard & Mini
     shadowless bottom, semi_rigid left vinyl tab + pure-white padding, toploader blue PVC rails).
  3. Sub-degree deskew (cv2.BORDER_REPLICATE, zero black corners) & exact CW rotation coordinate
     invariance (0/90/180/270 deg CW <= 2.0 px error, rotated edge_inferred_side & edge_confidence).
  4. Orientation accuracy (vertical front 90 CW, horizontal front 180 CW, horizontal back 0 CW,
     portrait/inverted backs 90/180 CW).
  5. End-to-end process_scan_batch + estimate_card_pregrade handoff (lossless PNG header,
     atomic manifests, resume/skip, _FBCard PDF, batch_geometry vs manual_override precedence,
     no double-deskew, Deep-Dive Re-Scan force_recompute=True, holder-free ID crops).
  6. API (_discover_incoming_scans) and CLI (--process-scans & scan_ingest) wiring.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw

# Ensure workspace root is importable
_WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))


# ==============================================================================
# SYNTHETIC IMAGE GENERATORS (DETERMINISTIC, FAST)
# ==============================================================================
def _make_blank_png(path: Path, size: tuple[int, int] = (200, 140), color: tuple[int, int, int] = (210, 210, 210)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    im.save(path, format="PNG")
    return path


def _make_two_page_pdf(path: Path, size: tuple[int, int] = (400, 280)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    p1 = Image.new("RGB", size, (220, 222, 226))
    d1 = ImageDraw.Draw(p1)
    d1.rectangle([40, 30, size[0] - 40, size[1] - 30], fill=(35, 75, 130), outline=(245, 245, 245), width=8)
    p2 = Image.new("RGB", size, (220, 222, 226))
    d2 = ImageDraw.Draw(p2)
    d2.rectangle([40, 30, size[0] - 40, size[1] - 30], fill=(235, 232, 220), outline=(40, 40, 40), width=6)
    p1.save(path, format="PDF", save_all=True, append_images=[p2])
    return path


def _make_fanfold_penny_sleeve_scan(
    aspect_ratio: float = 1.40,
    canvas_w: int = 1200,
    canvas_h: int = 900,
    shadowless_bottom: bool = True,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """
    Creates a synthetic landscape 0 deg fanfold penny-sleeve scan:
      - Light scanner bed (~240)
      - Card with dark crisp shadows on TOP, LEFT, RIGHT
      - Optionally shadowless bottom edge (card white border blends into light bed)
    """
    bed_val = 242
    arr = np.full((canvas_h, canvas_w, 3), bed_val, dtype=np.uint8)

    card_w = 840
    card_h = int(round(card_w / float(aspect_ratio)))
    x1 = (canvas_w - card_w) // 2
    y1 = 110
    x2 = x1 + card_w
    y2 = y1 + card_h

    # Outer sleeve faint sheen
    arr[y1 - 8 : y2 + 10, x1 - 8 : x2 + 8] = (238, 240, 244)

    # Strong dark shadows on top, left, right edges
    arr[y1 - 4 : y1 + 3, x1 - 3 : x2 + 3] = (95, 95, 98)   # top shadow
    arr[y1 - 3 : y2 + 2, x1 - 4 : x1 + 3] = (95, 95, 98)   # left shadow
    arr[y1 - 3 : y2 + 2, x2 - 3 : x2 + 4] = (95, 95, 98)   # right shadow
    if not shadowless_bottom:
        arr[y2 - 3 : y2 + 4, x1 - 3 : x2 + 3] = (95, 95, 98)

    # White card border
    arr[y1 + 2 : y2 - 2, x1 + 2 : x2 - 2] = (242, 242, 242)

    # Colored inner artwork (inset ~28 px from card border)
    art_m = 28
    arr[y1 + art_m : y2 - art_m, x1 + art_m : x2 - art_m] = (42, 88, 148)
    # Add inner graphic detail
    arr[y1 + art_m + 30 : y2 - art_m - 30, x1 + art_m + 60 : x2 - art_m - 60] = (185, 65, 55)

    return Image.fromarray(arr), (x1, y1, x2, y2)


def _make_semi_rigid_scan(
    canvas_w: int = 1400,
    canvas_h: int = 920,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """
    Creates a synthetic landscape semi-rigid (Card Saver) scan:
      - Pure-white (>=254) scanner padding strip on far left/top/bottom
      - Embossed left vinyl tab (x < 0.19 * canvas_w) with dark/grey ridges
      - Actual card body sitting to the right of the tab (x1 >= 340)
    """
    arr = np.full((canvas_h, canvas_w, 3), 240, dtype=np.uint8)
    # Pure white scanner canvas padding bands (>= 254)
    arr[:, :60] = 255
    arr[:45, :] = 255
    arr[canvas_h - 45 :, :] = 255

    # Semi-rigid left vinyl tab region (x in [60, 240]) with prominent embossed edges
    arr[90 : canvas_h - 90, 65:235] = (224, 228, 232)
    arr[90:96, 65:235] = (120, 124, 130)
    arr[canvas_h - 96 : canvas_h - 90, 65:235] = (120, 124, 130)
    arr[90 : canvas_h - 90, 65:72] = (110, 115, 122)
    # Embossed tab weld line inside x < 0.19
    arr[120 : canvas_h - 120, 140:146] = (135, 140, 145)

    # Physical card sits inside pouch to the right of the vinyl tab
    card_w = 840
    card_h = 600  # 1.40 standard aspect
    x1 = 360
    y1 = 150
    x2 = x1 + card_w
    y2 = y1 + card_h

    # Crisp shadow perimeter on top, left, right (weak bottom)
    arr[y1 - 4 : y1 + 3, x1 - 3 : x2 + 3] = (88, 88, 92)
    arr[y1 - 3 : y2 + 2, x1 - 4 : x1 + 3] = (88, 88, 92)
    arr[y1 - 3 : y2 + 2, x2 - 3 : x2 + 4] = (88, 88, 92)

    # Card white border + rich interior artwork
    arr[y1 + 2 : y2 - 2, x1 + 2 : x2 - 2] = (242, 242, 240)
    arr[y1 + 26 : y2 - 26, x1 + 26 : x2 - 26] = (34, 96, 72)
    arr[y1 + 65 : y2 - 65, x1 + 90 : x2 - 90] = (210, 165, 55)

    return Image.fromarray(arr), (x1, y1, x2, y2)


def _make_toploader_scan(
    canvas_w: int = 1200,
    canvas_h: int = 900,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """
    Creates a synthetic landscape toploader scan:
      - Outer cool-blue PVC walls (~6-7% ring around inner card)
      - Inner physical card with crisp shadow perimeter
    """
    arr = np.full((canvas_h, canvas_w, 3), 242, dtype=np.uint8)

    # Outer toploader PVC shell fills the auto-cropped scan frame (outer 5-7% PVC rail ring)
    tl_x1, tl_y1, tl_x2, tl_y2 = 12, 12, canvas_w - 12, canvas_h - 12
    arr[tl_y1:tl_y2, tl_x1:tl_x2] = (218, 228, 244)
    # Thick cool-blue PVC outer rails (~48 px -> ~4-5% ring)
    rail = 48
    arr[tl_y1 : tl_y1 + rail, tl_x1:tl_x2] = (175, 198, 228)
    arr[tl_y2 - rail : tl_y2, tl_x1:tl_x2] = (175, 198, 228)
    arr[tl_y1:tl_y2, tl_x1 : tl_x1 + rail] = (175, 198, 228)
    arr[tl_y1:tl_y2, tl_x2 - rail : tl_x2] = (175, 198, 228)
    # Outer PVC edge line
    arr[tl_y1 : tl_y1 + 4, tl_x1:tl_x2] = (120, 145, 185)
    arr[tl_y1:tl_y2, tl_x1 : tl_x1 + 4] = (120, 145, 185)
    arr[tl_y1:tl_y2, tl_x2 - 4 : tl_x2] = (120, 145, 185)

    # Inner physical card well inside the PVC rails
    card_w = 840
    card_h = 600
    x1 = (canvas_w - card_w) // 2  # 180
    y1 = 150
    x2 = x1 + card_w               # 1020
    y2 = y1 + card_h               # 750

    arr[y1 - 4 : y1 + 3, x1 - 3 : x2 + 3] = (82, 82, 86)
    arr[y1 - 3 : y2 + 2, x1 - 4 : x1 + 3] = (82, 82, 86)
    arr[y1 - 3 : y2 + 2, x2 - 3 : x2 + 4] = (82, 82, 86)
    arr[y2 - 3 : y2 + 4, x1 - 3 : x2 + 3] = (82, 82, 86)

    arr[y1 + 2 : y2 - 2, x1 + 2 : x2 - 2] = (244, 244, 242)
    arr[y1 + 28 : y2 - 28, x1 + 28 : x2 - 28] = (125, 45, 58)
    arr[y1 + 70 : y2 - 70, x1 + 90 : x2 - 90] = (235, 200, 95)

    return Image.fromarray(arr), (x1, y1, x2, y2)


# ==============================================================================
# 1. PAIRING, NATURAL SORT, ZERO-SHIFT ORPHANS & HOLDER ROUTING
# ==============================================================================
def test_pairing_natural_sort_zero_shift_orphans_and_holder_routing(tmp_path):
    from Core.batch_processor import detect_holder_type, pair_scan_folder_inputs

    batch_dir = tmp_path / "Mixed_Stack"
    batch_dir.mkdir()

    # Natural numeric sorting (PS_9 / PS_10 / PS_11 / PS_12 + PS_0127 / PS_0128)
    for name in [
        "PS_9.png", "PS_10.png",
        "PS_11.png", "PS_12.png",
        "PS_0127.png", "PS_0128.png",
        # Zero-shift orphan test in TL_ group: TL_0001+0002 pair, TL_0003 missing 0004 (ORPHAN!),
        # TL_0005+0006 must STILL pair cleanly without shifting!
        "TL_0001.png", "TL_0002.png",
        "TL_0003.png",
        "TL_0005.png", "TL_0006.png",
        # Even orphan without odd front in SR_ group: SR_0004.png alone, then SR_0005+SR_0006 pair
        "SR_0004.png",
        "SR_0005.png", "SR_0006.png",
        # Unprefixed Card sequential JPG pair
        "Card1.jpg", "Card2.jpg",
        # Explicit _F / _B pair + explicit orphan
        "CustomCardA_F.png", "CustomCardA_B.png",
        "CustomCardOrphan_F.png",
    ]:
        _make_blank_png(batch_dir / name)

    # Legacy 2-page PDF and flatbed-split _FBCard PDF
    _make_two_page_pdf(batch_dir / "LegacyCard_001.pdf")
    _make_two_page_pdf(batch_dir / "SheetA_s01_FBCard01.pdf")

    units, orphans = pair_scan_folder_inputs(batch_dir)
    unit_map = {u.source_key: u for u in units}
    orphan_map = {o.path.name: o.reason for o in orphans}

    # Verify natural numeric pairing
    assert "PS_9.png+PS_10.png" in unit_map
    assert "PS_11.png+PS_12.png" in unit_map
    assert "PS_0127.png+PS_0128.png" in unit_map
    assert unit_map["PS_9.png+PS_10.png"].holder_type == "penny_sleeve"
    assert unit_map["PS_9.png+PS_10.png"].unit_type == "png_pair"
    assert unit_map["PS_9.png+PS_10.png"].scan_feed == "fanfold_0deg"

    # Verify ordering: PS_9 comes before PS_11 and PS_0127
    ps_keys = [u.source_key for u in units if u.front_path.name.startswith("PS_")]
    assert ps_keys == ["PS_9.png+PS_10.png", "PS_11.png+PS_12.png", "PS_0127.png+PS_0128.png"]

    # Verify ZERO-SHIFT orphan protection in TL_ group
    assert "TL_0001.png+TL_0002.png" in unit_map
    assert "TL_0005.png+TL_0006.png" in unit_map
    assert unit_map["TL_0005.png+TL_0006.png"].holder_type == "toploader"
    assert orphan_map.get("TL_0003.png") == "missing_even_back_for_odd_front"
    # Confirm TL_0003 was NEVER paired with TL_0005
    assert "TL_0003.png+TL_0005.png" not in unit_map

    # Verify even orphan without odd front in SR_ group
    assert orphan_map.get("SR_0004.png") == "missing_odd_front_for_even_back"
    assert "SR_0005.png+SR_0006.png" in unit_map
    assert unit_map["SR_0005.png+SR_0006.png"].holder_type == "semi_rigid"

    # Verify unprefixed JPG pair
    assert "Card1.jpg+Card2.jpg" in unit_map
    assert unit_map["Card1.jpg+Card2.jpg"].unit_type == "jpg_pair"
    assert unit_map["Card1.jpg+Card2.jpg"].holder_type == "penny_sleeve"

    # Verify explicit _F / _B pair & orphan
    assert "CustomCardA_F.png+CustomCardA_B.png" in unit_map
    assert orphan_map.get("CustomCardOrphan_F.png") == "missing_explicit_back"

    # Verify legacy PDF and flatbed _FBCard PDF
    assert "LegacyCard_001.pdf" in unit_map
    assert unit_map["LegacyCard_001.pdf"].unit_type == "pdf"
    assert unit_map["LegacyCard_001.pdf"].holder_type == "penny_sleeve"
    assert "SheetA_s01_FBCard01.pdf" in unit_map
    assert unit_map["SheetA_s01_FBCard01.pdf"].holder_type == "flatbed"
    assert unit_map["SheetA_s01_FBCard01.pdf"].scan_feed == "flatbed"

    # Verify parent folder holder-type hints
    for folder_name, expected_holder in [
        ("Batch_SR_Vintage", "semi_rigid"),
        ("Batch_TL_Chrome", "toploader"),
        ("Batch_PS_Base", "penny_sleeve"),
        ("Batch_flatbed_sheets", "flatbed"),
    ]:
        fdir = tmp_path / folder_name
        fdir.mkdir()
        p1 = _make_blank_png(fdir / "Card001.png")
        assert detect_holder_type(p1, parent_folder=fdir) == expected_holder


# ==============================================================================
# 2. HOLDER-AWARE 0 DEG FANFOLD PRE-ROTATION EDGE DETECTION
# ==============================================================================
def test_holder_aware_penny_sleeve_standard_and_mini_weak_bottom():
    from Core.vision_grader import detect_physical_card_box

    # Standard card (width / 1.40) with shadowless bottom
    img_std, (gx1, gy1, gx2, gy2) = _make_fanfold_penny_sleeve_scan(aspect_ratio=1.40, shadowless_bottom=True)
    box_std, meta_std = detect_physical_card_box(
        img_std,
        return_meta=True,
        side="front",
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box_std
    assert abs(bx1 - gx1) <= 12
    assert abs(bx2 - gx2) <= 12
    assert abs(by1 - gy1) <= 12
    assert abs(by2 - gy2) <= 20
    assert meta_std.get("card_format") in ("standard", "mini", "non_standard")
    assert meta_std.get("edge_solver_used") is True or meta_std.get("edge_inferred_side") == "bottom"

    # Mini card (width / 1.75) with shadowless bottom
    img_mini, (mx1, my1, mx2, my2) = _make_fanfold_penny_sleeve_scan(aspect_ratio=1.75, shadowless_bottom=True)
    box_mini, meta_mini = detect_physical_card_box(
        img_mini,
        return_meta=True,
        side="front",
        expected_format="mini",
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
    )
    mbx1, mby1, mbx2, mby2 = box_mini
    assert abs(mbx1 - mx1) <= 14
    assert abs(mbx2 - mx2) <= 14
    assert abs(mby1 - my1) <= 14
    assert abs(mby2 - my2) <= 24
    assert meta_mini.get("card_format") == "mini"


def test_holder_aware_semi_rigid_excludes_left_tab_and_white_padding():
    from Core.vision_grader import detect_physical_card_box

    img_sr, (gx1, gy1, gx2, gy2) = _make_semi_rigid_scan()
    box_sr, _ = detect_physical_card_box(
        img_sr,
        return_meta=True,
        side="front",
        holder_type="semi_rigid",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box_sr
    # Must NOT be dragged left onto the vinyl tab (x < 0.19 * 1400 = 266) or white padding (x < 60)
    assert bx1 >= int(img_sr.width * 0.22), f"Semi-rigid x1={bx1} dragged onto left vinyl tab!"
    assert abs(bx1 - gx1) <= 18
    assert abs(bx2 - gx2) <= 18
    assert abs(by1 - gy1) <= 18
    assert abs(by2 - gy2) <= 24


def test_holder_aware_toploader_locks_inner_card_not_outer_pvc_rails():
    from Core.vision_grader import detect_physical_card_box

    img_tl, (gx1, gy1, gx2, gy2) = _make_toploader_scan()
    box_tl, _ = detect_physical_card_box(
        img_tl,
        return_meta=True,
        side="front",
        holder_type="toploader",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box_tl
    # Outer PVC shell is at [100, 80, 1100, 820]; inner card is at [180, 150, 1020, 750].
    # Box must lock onto the inner card perimeter, well inside the outer PVC rails!
    assert bx1 > 140, f"Toploader bx1={bx1} snapped to outer PVC rail (100)!"
    assert bx2 < 1060, f"Toploader bx2={bx2} snapped to outer PVC rail (1100)!"
    assert by1 > 115, f"Toploader by1={by1} snapped to outer PVC rail (80)!"
    assert abs(bx1 - gx1) <= 18
    assert abs(bx2 - gx2) <= 18
    assert abs(by1 - gy1) <= 18
    assert abs(by2 - gy2) <= 24


# ==============================================================================
# 3. SUB-DEGREE DESKEW (BORDER_REPLICATE) & CW ROTATION INVARIANCE
# ==============================================================================
def test_deskew_border_replicate_and_cw_rotation_coordinate_invariance():
    from Core.card_geometry import (
        rotate_image_cw,
        rotate_side_geometry_cw,
    )
    from Core.vision_grader import deskew_scan_and_refine_geometry

    # Create a clean synthetic scan and rotate it by +1.5 deg to simulate scanner skew
    base_img, (gx1, gy1, gx2, gy2) = _make_fanfold_penny_sleeve_scan(
        aspect_ratio=1.40,
        canvas_w=1200,
        canvas_h=900,
        shadowless_bottom=False,
    )
    base_np = np.array(base_img)
    h, w = base_np.shape[:2]
    true_skew = 1.5
    M_rot = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), -true_skew, 1.0)
    skewed_np = cv2.warpAffine(base_np, M_rot, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    skewed_img = Image.fromarray(skewed_np)

    # Deskew using BORDER_REPLICATE
    deskewed_img, refined_box, deskew_meta = deskew_scan_and_refine_geometry(
        skewed_img,
        (gx1, gy1, gx2, gy2),
        skew_deg=true_skew,
        edge_meta={"edge_confidence": {"top": 0.9, "right": 0.88, "bottom": 0.32, "left": 0.91}, "edge_inferred_side": "bottom"},
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
        min_abs_deg=0.15,
    )
    assert deskew_meta.get("deskew_applied") is True
    assert abs(float(deskew_meta.get("residual_skew_deg", 0.0))) <= 0.05

    # Verify zero black [0, 0, 0] pixels at all 4 corners (BORDER_REPLICATE preserved light bed)
    d_np = np.array(deskewed_img)
    for (cy, cx) in [(0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)]:
        px = d_np[cy, cx]
        assert int(px[0]) > 150 and int(px[1]) > 150 and int(px[2]) > 150, f"Black border artifact at ({cx},{cy}): {px}"

    # Now test EXACT CW rotation invariance across 0, 90, 180, 270 deg CW on a sharp colored card
    src_w, src_h = 800, 600
    card_box = (110, 75, 670, 495)  # distinct asymmetric margins on all 4 sides
    test_np = np.full((src_h, src_w, 3), 240, dtype=np.uint8)
    test_np[card_box[1] : card_box[3], card_box[0] : card_box[2]] = (25, 110, 200)
    test_img = Image.fromarray(test_np)

    side_geom_0 = {
        "outer_card_box_px": list(card_box),
        "image_size": [src_w, src_h],
        "outer_card_rect": [
            round(card_box[0] / src_w, 4),
            round(card_box[1] / src_h, 4),
            round((card_box[2] - card_box[0]) / src_w, 4),
            round((card_box[3] - card_box[1]) / src_h, 4),
        ],
        "corners_px": {
            "tl": [float(card_box[0]), float(card_box[1])],
            "tr": [float(card_box[2]), float(card_box[1])],
            "br": [float(card_box[2]), float(card_box[3])],
            "bl": [float(card_box[0]), float(card_box[3])],
        },
        "edge_confidence": {"top": 0.91, "right": 0.87, "bottom": 0.31, "left": 0.89},
        "edge_inferred_side": "bottom",
        "rotation_applied_deg": 0,
    }

    expected_inferred_by_cw = {0: "bottom", 90: "left", 180: "top", 270: "right"}
    for cw_deg in (0, 90, 180, 270):
        rot_img = rotate_image_cw(test_img, cw_deg)
        rot_geom = rotate_side_geometry_cw(side_geom_0, cw_deg, src_w, src_h)

        # Ground truth card pixels in rotated image (blue channel > 180, red < 50)
        r_np = np.array(rot_img)
        mask = (r_np[:, :, 2] > 180) & (r_np[:, :, 0] < 50)
        ys, xs = np.where(mask)
        gt_x1, gt_y1 = int(xs.min()), int(ys.min())
        gt_x2, gt_y2 = int(xs.max()) + 1, int(ys.max()) + 1

        rx1, ry1, rx2, ry2 = rot_geom["outer_card_box_px"]
        assert abs(rx1 - gt_x1) <= 2.0, f"cw={cw_deg} rx1={rx1} vs gt={gt_x1}"
        assert abs(ry1 - gt_y1) <= 2.0, f"cw={cw_deg} ry1={ry1} vs gt={gt_y1}"
        assert abs(rx2 - gt_x2) <= 2.0, f"cw={cw_deg} rx2={rx2} vs gt={gt_x2}"
        assert abs(ry2 - gt_y2) <= 2.0, f"cw={cw_deg} ry2={ry2} vs gt={gt_y2}"

        # Normalized outer_card_rect matches pixel box within <= 2.0 px
        rw, rh = rot_img.size
        ox, oy, ow, oh = rot_geom["outer_card_rect"]
        assert abs(ox * rw - gt_x1) <= 2.0
        assert abs(oy * rh - gt_y1) <= 2.0
        assert abs((ox + ow) * rw - gt_x2) <= 2.0
        assert abs((oy + oh) * rh - gt_y2) <= 2.0

        # Edge inferred side & confidence rotated properly
        assert rot_geom["edge_inferred_side"] == expected_inferred_by_cw[cw_deg]
        assert abs(rot_geom["edge_confidence"][expected_inferred_by_cw[cw_deg]] - 0.31) < 1e-6


# ==============================================================================
# 4. ORIENTATION ACCURACY (FRONT & BACK CW ROTATIONS)
# ==============================================================================
def test_orientation_accuracy_front_and_back_with_mocked_ocr():
    import Core.vision_grader as vg

    def _make_ocr_item(text: str, bw: int = 180, bh: int = 24, conf: float = 0.96) -> dict:
        return {"text": text, "conf": conf, "bw": bw, "bh": bh, "cx": 200.0, "cy": 120.0}

    # Helper: encode orientation marker in a tiny unique pixel color on the 4 borders of the card
    # so the mocked OCR knows which CW angle the image is currently at!
    def _make_marked_landscape_card(upright_cw: int) -> tuple[Image.Image, tuple[int, int, int, int]]:
        """
        Creates an 800x600 landscape card where a red marker pixel sits on the side that
        becomes the TOP edge when rotated by `upright_cw` deg CW.
        """
        arr = np.full((600, 800, 3), 230, dtype=np.uint8)
        # Put a bright red band near the edge that will end up at the TOP after `upright_cw`
        if upright_cw == 0:
            arr[15:45, 300:500] = (255, 0, 0)       # already at TOP
        elif upright_cw == 90:
            arr[200:400, 15:45] = (255, 0, 0)       # LEFT -> rotates 90 CW to TOP
        elif upright_cw == 180:
            arr[555:585, 300:500] = (255, 0, 0)     # BOTTOM -> rotates 180 CW to TOP
        elif upright_cw == 270:
            arr[200:400, 755:785] = (255, 0, 0)     # RIGHT -> rotates 270 CW to TOP
        return Image.fromarray(arr), (0, 0, 800, 600)

    def _fake_ocr_detailed(img_np: np.ndarray) -> list[dict]:
        # Check if the red marker is in the TOP 15% of the current rotated image
        top_strip = img_np[: max(1, int(img_np.shape[0] * 0.15)), :, :]
        has_top_marker = bool(np.any((top_strip[:, :, 0] > 220) & (top_strip[:, :, 1] < 40) & (top_strip[:, :, 2] < 40)))
        if has_top_marker:
            return [
                _make_ocr_item("TOPPS BASEBALL"),
                _make_ocr_item("SHOHEI OHTANI"),
                _make_ocr_item("LOS ANGELES DODGERS"),
                _make_ocr_item("PITCHER 2024 AVG .310 HR 54"),
                _make_ocr_item("CARD NO. 100"),
            ]
        return [_make_ocr_item("x", bw=10, bh=12, conf=0.25)]

    with mock.patch.object(vg, "_run_rapidocr_detailed", side_effect=_fake_ocr_detailed), \
         mock.patch.object(vg, "_run_rapidocr_lines", return_value=["SHOHEI OHTANI", "TOPPS 2024"]):
        # 1. Vertical front (fanfold_0deg -> 90 deg CW)
        im_f90, box_f = _make_marked_landscape_card(90)
        _, cw_f90, _ = vg.orient_scan_front_upright(
            im_f90, front_box_px=box_f, holder_type="penny_sleeve", scan_feed="fanfold_0deg"
        )
        assert cw_f90 == 90

        # 2. Naturally horizontal front (fanfold_0deg -> 180 deg CW)
        im_f180, box_f180 = _make_marked_landscape_card(180)
        _, cw_f180, _ = vg.orient_scan_front_upright(
            im_f180, front_box_px=box_f180, holder_type="penny_sleeve", scan_feed="fanfold_0deg"
        )
        assert cw_f180 == 180

        # 3. Horizontal back (0 deg CW fast exit)
        im_b0, box_b0 = _make_marked_landscape_card(0)
        _, cw_b0, reason_b0, _ = vg.orient_scan_back_upright(im_b0, back_box_px=box_b0)
        assert cw_b0 == 0
        assert "FastExit0deg" in reason_b0 or "0deg" in reason_b0

        # 4. Portrait back (90 deg CW)
        im_b90, box_b90 = _make_marked_landscape_card(90)
        _, cw_b90, _, _ = vg.orient_scan_back_upright(im_b90, back_box_px=box_b90)
        assert cw_b90 == 90

        # 5. Inverted back (180 deg CW)
        im_b180, box_b180 = _make_marked_landscape_card(180)
        _, cw_b180, _, _ = vg.orient_scan_back_upright(im_b180, back_box_px=box_b180)
        assert cw_b180 == 180


# ==============================================================================
# 5. END-TO-END PROCESS_SCAN_BATCH + ESTIMATE_CARD_PREGRADE HANDOFF
# ==============================================================================
def test_end_to_end_process_scan_batch_and_pregrade_handoff(tmp_path, monkeypatch):
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.vision_grader as vg

    # Isolate all directories inside tmp_path
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLibrary"
    batches_dir = set_lib / "Unprocessed_Cards"
    input_dir = batches_dir / "Incoming_Scans"
    diag_dir = base_dir / "Cache" / "Grading_Diagnostics"
    for d in (base_dir, set_lib, batches_dir, input_dir, diag_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "FALLBACK_SCAN_PATH", input_dir)
    monkeypatch.setattr(cfg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir)
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", input_dir)
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", input_dir)
    monkeypatch.setattr(vg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir)
    monkeypatch.setitem(cfg.RUNTIME_CONFIG, "batch_preserve_lossless_png", True)

    # Create incoming batch folder with 1 PNG pair (PS_) + 1 flatbed _FBCard PDF
    src_batch = input_dir / "Test_Batch_V2"
    src_batch.mkdir(parents=True, exist_ok=True)
    f_img, _ = _make_fanfold_penny_sleeve_scan(aspect_ratio=1.40, canvas_w=1000, canvas_h=750, shadowless_bottom=False)
    b_img, _ = _make_fanfold_penny_sleeve_scan(aspect_ratio=1.40, canvas_w=1000, canvas_h=750, shadowless_bottom=False)
    f_img.save(src_batch / "PS_0001.png", format="PNG")
    b_img.save(src_batch / "PS_0002.png", format="PNG")
    _make_two_page_pdf(src_batch / "Sheet1_s01_FBCard01.pdf", size=(700, 980))

    # Minimal synthetic root_df
    root_df = pd.DataFrame([
        {
            "Set": "2024 Topps Baseball",
            "Subset": "Base",
            "Card Number": "100",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "norm_cnum": "100",
            "norm_player": "shohei ohtani",
            "norm_team": "los angeles dodgers",
        }
    ])

    # Mock fast deterministic OCR & identification to keep end-to-end test < 3 seconds
    def _fake_ocr_detailed(_np_img):
        return [
            {"text": "TOPPS BASEBALL", "conf": 0.95, "bw": 180, "bh": 24, "cx": 200.0, "cy": 80.0},
            {"text": "SHOHEI OHTANI", "conf": 0.96, "bw": 200, "bh": 26, "cx": 200.0, "cy": 120.0},
            {"text": "LOS ANGELES DODGERS", "conf": 0.94, "bw": 220, "bh": 22, "cx": 200.0, "cy": 160.0},
            {"text": "2024 CARD 100 AVG .310", "conf": 0.95, "bw": 210, "bh": 22, "cx": 200.0, "cy": 200.0},
        ]

    fake_id_res = {
        "Set": "2024 Topps Baseball",
        "Card_Number": "100",
        "Player": "Shohei Ohtani",
        "Team": "Los Angeles Dodgers",
        "Subset": "Base",
        "Attributes": "",
        "valid_subsets": ["Base"],
        "OCR_Confidence": 220,
        "OCR_Signals": "MockOCR",
        "Template_Similarity": 0.0,
        "Top_3_Template_Candidates": "",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Needs_Review": False,
    }

    with mock.patch.object(vg, "_run_rapidocr_detailed", side_effect=_fake_ocr_detailed), \
         mock.patch.object(vg, "_run_rapidocr_lines", return_value=["SHOHEI OHTANI", "2024 TOPPS 100"]), \
         mock.patch.object(vg, "identify_and_verify_card_pipeline", return_value=fake_id_res) as mock_id, \
         mock.patch.object(bp, "get_next_sku_int", return_value=500001), \
         mock.patch.object(bp, "get_existing_copy_count", return_value=0):

        # Verify preprocess_raw_scan_pair_for_batch produces upright holder-free ID crops
        prep = vg.preprocess_raw_scan_pair_for_batch(
            front_img=f_img,
            back_img=b_img,
            holder_type="penny_sleeve",
            scan_feed="fanfold_0deg",
            source_unit_type="png_pair",
            source_files=["PS_0001.png", "PS_0002.png"],
            sku="500001",
            batch_name="Test_Batch_V2",
        )
        assert prep.front_id_crop_img.width < prep.front_upright_img.width
        assert prep.back_id_crop_img.width < prep.back_upright_img.width
        assert prep.batch_geometry["schema_version"] == 1
        assert prep.batch_geometry["holder_type"] == "penny_sleeve"

        # Run full process_scan_batch
        out_dir, df = bp.process_scan_batch(
            batch_name="Test_Batch_V2",
            source_folder=src_batch,
            root_df=root_df,
            parallels_map={},
            ordinary_roots={"Base"},
            print_run_map={},
            template_catalog={},
            reviewed_by_card={},
            reviewed_parallels={},
            auto_split_flatbed=False,
            fast_id_only=False,
        )

        assert len(df) == 2
        # Verify Card ID received upright holder-free crops (smaller than full raw canvas)
        assert mock_id.called

        # Verify atomic manifests exist
        man_csv = out_dir / "Batch_Inventory_Manifest.csv"
        geom_json = out_dir / "batch_geometry_manifest.json"
        report_json = out_dir / "batch_ingest_report.json"
        cp_json = out_dir / ".processed_pdfs.json"
        for p in (man_csv, geom_json, report_json, cp_json):
            assert p.exists(), f"Missing expected artifact: {p.name}"

        # Verify lossless PNG preservation (\x89PNG magic header) for PNG pair
        png_rows = df[df["Front_File"].astype(str).str.lower().str.endswith(".png")]
        assert len(png_rows) == 1
        f_png_path = out_dir / str(png_rows.iloc[0]["Front_File"])
        b_png_path = out_dir / str(png_rows.iloc[0]["Back_File"])
        assert f_png_path.exists() and f_png_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert b_png_path.exists() and b_png_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

        # Verify batch_geometry_manifest.json has entries for both SKUs (including flatbed _FBCard)
        geom_manifest = json.loads(geom_json.read_text(encoding="utf-8"))
        assert len(geom_manifest) == 2
        holder_types_seen = {v.get("holder_type") for v in geom_manifest.values()}
        assert "penny_sleeve" in holder_types_seen
        assert "flatbed" in holder_types_seen

        # Verify resume/skip on re-run processes 0 new cards
        call_count_before = mock_id.call_count
        _, df_rerun = bp.process_scan_batch(
            batch_name="Test_Batch_V2",
            source_folder=src_batch,
            root_df=root_df,
            parallels_map={},
            ordinary_roots={"Base"},
            print_run_map={},
            template_catalog={},
            reviewed_by_card={},
            reviewed_parallels={},
            auto_split_flatbed=False,
            fast_id_only=False,
        )
        assert len(df_rerun) == 2
        assert mock_id.call_count == call_count_before, "Re-run should skip already-processed units!"

        # Verify estimate_card_pregrade() consumes batch_geometry (geometry_source == "batch_geometry", no double-deskew)
        sku_png = str(png_rows.iloc[0]["SKU"])
        bg_entry = geom_manifest[sku_png]
        diag_path_test = diag_dir / f"test_handoff_{sku_png}.json"
        f_pil = Image.open(f_png_path).convert("RGB")
        b_pil = Image.open(b_png_path).convert("RGB")

        with mock.patch.object(vg, "estimate_card_skew_deg", side_effect=AssertionError("Should NOT re-estimate skew when batch_geometry.deskew_applied=True")):
            # Set deskew_applied=True explicitly to verify no double-deskew path
            bg_deskewed = json.loads(json.dumps(bg_entry))
            bg_deskewed["front"]["deskew_applied"] = True
            bg_deskewed["front"]["residual_skew_deg"] = 0.0
            bg_deskewed["back"]["deskew_applied"] = True
            bg_deskewed["back"]["residual_skew_deg"] = 0.0

            vg.estimate_card_pregrade(
                f_pil,
                b_pil,
                diagnostics_path=diag_path_test,
                batch_geometry=bg_deskewed,
            )
            saved_diag = json.loads(diag_path_test.read_text(encoding="utf-8"))
            assert saved_diag.get("batch_geometry") is not None
            assert saved_diag.get("centering", {}).get("front", {}).get("geometry_source") == "batch_geometry"

        # Verify overrides.manual_geometry takes precedence over batch_geometry
        manual_ov = {
            "manual_geometry": {
                "front": {"outer_card_rect": [0.10, 0.10, 0.80, 0.80], "skew_deg": 0.0},
                "back": {"outer_card_rect": [0.10, 0.10, 0.80, 0.80], "skew_deg": 0.0},
            }
        }
        diag_path_ov = diag_dir / f"test_override_{sku_png}.json"
        vg.estimate_card_pregrade(
            f_pil,
            b_pil,
            diagnostics_path=diag_path_ov,
            overrides=manual_ov,
            batch_geometry=bg_entry,
        )
        saved_ov = json.loads(diag_path_ov.read_text(encoding="utf-8"))
        assert saved_ov.get("centering", {}).get("front", {}).get("geometry_source") == "manual_override"

        # Verify Deep-Dive inspect_card_grading_diagnostics(..., force_recompute=True) runs live recomputation (batch_geometry=None)
        res_rescan = vg.inspect_card_grading_diagnostics(
            target_type="batch",
            sku=sku_png,
            batch_name="Test_Batch_V2",
            force_recompute=True,
        )
        assert res_rescan.get("success") is True
        rescan_diag = res_rescan.get("diagnostics") or {}
        assert rescan_diag.get("centering", {}).get("front", {}).get("geometry_source") == "live_detection"


# ==============================================================================
# 6. API (_discover_incoming_scans) & CLI (--process-scans / scan_ingest) WIRING
# ==============================================================================
def test_api_discover_incoming_scans_and_cli_wiring(tmp_path, monkeypatch):
    import cli as cli_mod
    import Core.batch_processor as bp
    import Core.config as cfg
    import launch_tabulas_hub as hub

    input_dir = tmp_path / "Incoming_Scans"
    batch_sub = input_dir / "Mix_Holder_Batch"
    batch_sub.mkdir(parents=True, exist_ok=True)
    _make_blank_png(batch_sub / "PS_0001.png")
    _make_blank_png(batch_sub / "PS_0002.png")
    _make_blank_png(batch_sub / "TL_0001.png")
    _make_blank_png(batch_sub / "TL_0002.png")
    _make_blank_png(batch_sub / "SR_0003.png")  # orphan odd front!
    _make_two_page_pdf(batch_sub / "SheetX_s01_FBCard01.pdf")

    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "FALLBACK_SCAN_PATH", input_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", input_dir)
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", input_dir)

    # 1. Verify launch_tabulas_hub._discover_incoming_scans()
    api_batches = hub._discover_incoming_scans()
    assert len(api_batches) == 1
    b0 = api_batches[0]
    assert b0["batchName"] == "Mix_Holder_Batch"
    # Backward-compatible keys
    assert b0["pdfCount"] == 3
    assert len(b0["samplePdfs"]) == 3
    # New v2 keys
    assert b0["cardCount"] == 3
    assert b0["pngPairCount"] == 2
    assert b0["jpgPairCount"] == 0
    assert b0["pdfOnlyCount"] == 1
    assert b0["orphanCount"] == 1
    assert b0["orphanFiles"] == [{"fileName": "SR_0003.png", "reason": "missing_even_back_for_odd_front"}]
    assert b0["holderCounts"] == {"penny_sleeve": 1, "toploader": 1, "flatbed": 1}
    assert set(b0["holderBadges"]) == {"PS:1", "TL:1", "FB:1"}
    assert len(b0["sampleFiles"]) == 3

    # 2. Verify cli --process-scans routes through discover_incoming_scan_batches & process_scan_batch
    captured_cli_calls = []

    def _fake_process_scan_batch(**kwargs):
        captured_cli_calls.append(kwargs)
        return tmp_path / "out", pd.DataFrame()

    with mock.patch.object(cli_mod, "discover_incoming_scan_batches", wraps=bp.discover_incoming_scan_batches) as mock_disc, \
         mock.patch.object(cli_mod, "process_scan_batch", side_effect=_fake_process_scan_batch), \
         mock.patch.object(cli_mod, "load_master_checklist", return_value=(pd.DataFrame(), {}, {"Base"}, {})), \
         mock.patch.object(cli_mod, "index_set_templates_and_reviewed_cards", return_value=({}, {}, {})), \
         mock.patch.object(sys, "argv", ["cli.py", "--process-scans"]):
        cli_mod.main()

    assert mock_disc.called
    assert len(captured_cli_calls) == 1
    assert captured_cli_calls[0]["batch_name"] == "Mix_Holder_Batch"
    assert len(captured_cli_calls[0]["card_units"]) == 3
    assert len(captured_cli_calls[0]["pdf_files"]) == 1

    # 3. Verify cli run_background_job_from_file for job_type == "scan_ingest"
    logs_dir = tmp_path / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli_mod, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli_mod, "DAILY_LOGS_ROOT", logs_dir)
    monkeypatch.setattr(cfg, "BATCHES_DIR", tmp_path / "Batches")

    payload_file = tmp_path / "scan_ingest_payload.json"
    payload_file.write_text(
        json.dumps({
            "job_type": "scan_ingest",
            "title": "Test Scan Ingest",
            "lane": "slot_1",
            "payload": {
                "batch_names": ["Mix_Holder_Batch"],
                "locked_set": "2024 Topps Baseball",
                "locked_subset": "Base",
                "parallel_heavy_mode": True,
                "auto_split_flatbed": False,
                "enable_cardsight_fallback": False,
                "default_raw_price": 2.50,
                "flatbed_flip_mode": "short_edge",
            },
        }),
        encoding="utf-8",
    )

    captured_worker_calls = []
    worker_logs = []

    def _fake_worker_process_scan_batch(**kwargs):
        captured_worker_calls.append(kwargs)
        cb = kwargs.get("progress_callback")
        if cb:
            cb(1, 3, {"SKU": "900001", "Set": "2024 Topps Baseball", "Card_Number": "1", "Player": "Test", "Subset_Parallel": "Base", "Est_PSA": "9", "Est_BGS": "9", "OCR_Confidence": "200", "Needs_Review": "False"})
        return tmp_path / "Batches" / "Mix_Holder_Batch", pd.DataFrame()

    with mock.patch.object(cli_mod, "discover_incoming_scan_batches", wraps=bp.discover_incoming_scan_batches), \
         mock.patch.object(cli_mod, "process_scan_batch", side_effect=_fake_worker_process_scan_batch), \
         mock.patch.object(cli_mod, "load_master_checklist", return_value=(pd.DataFrame(), {}, {"Base"}, {})), \
         mock.patch.object(cli_mod, "index_set_templates_and_reviewed_cards", return_value=({}, {}, {})), \
         mock.patch.object(cli_mod, "init_worker_compute_backend", return_value=None), \
         mock.patch.object(cli_mod, "release_gpu_worker_slot", return_value=None), \
         mock.patch.object(cli_mod, "append_job_log", side_effect=lambda msg, **kw: worker_logs.append(msg)), \
         mock.patch.object(cli_mod, "write_job_state", return_value=None):
        cli_mod.run_background_job_from_file(payload_file)

    assert len(captured_worker_calls) == 1
    wc = captured_worker_calls[0]
    assert wc["batch_name"] == "Mix_Holder_Batch"
    assert len(wc["card_units"]) == 3
    assert wc["locked_set"] == "2024 Topps Baseball"
    assert wc["locked_subset"] == "Base"
    assert wc["parallel_heavy_mode"] is True
    assert wc["auto_split_flatbed"] is False
    assert wc["default_raw_price"] == 2.50
    assert wc["flatbed_flip_mode"] == "short_edge"
    assert callable(wc["should_stop_cb"])
    assert any("orphan scan file(s) skipped" in m for m in worker_logs)


# ==============================================================================
# 7. REAL-SCAN REGRESSION GUARDS (PENNY SLEEVE, TOPLOADER, SEMI-RIGID, 180 BACK)
# ==============================================================================
def test_penny_sleeve_outer_rim_rejection_on_white_back():
    """
    Regression (Bug 1): When a penny-sleeve scan has a faint outer translucent plastic
    sleeve rim (`L ~ 222` at x=0.04/0.96, y=0.04) surrounding a white-bordered card
    whose physical drop shadows sit further inward (`Top < 140`, `Left/Right < 205`),
    `detect_physical_card_box(..., holder_type='penny_sleeve', weak_edge_hint='bottom')`
    must step past the outer sleeve rim and lock onto the physical card shadow valley.
    """
    from Core.vision_grader import detect_physical_card_box

    cw, ch = 1200, 880
    arr = np.full((ch, cw, 3), 244, dtype=np.uint8)

    # Outer translucent penny sleeve rim (x in [48..1152], y in [36..840])
    sl_x1, sl_y1, sl_x2, sl_y2 = 48, 36, 1152, 840
    arr[sl_y1:sl_y2, sl_x1:sl_x2] = (224, 224, 226)
    # Faint outer plastic sleeve step (~L=218-224)
    arr[sl_y1 : sl_y1 + 4, sl_x1:sl_x2] = (212, 212, 215)
    arr[sl_y1:sl_y2, sl_x1 : sl_x1 + 4] = (218, 218, 220)
    arr[sl_y1:sl_y2, sl_x2 - 4 : sl_x2] = (218, 218, 220)

    # True physical card inside sleeve: white-bordered back (hard case where MORPH_OPEN erases text)
    gx1, gy1, gx2, gy2 = 120, 80, 1100, 780  # w=980, h=700 (exact 1.40 AR)
    # Deep top drop shadow (< 140) and crisp left/right card shadows (< 205)
    arr[gy1 - 4 : gy1 + 3, gx1 - 2 : gx2 + 2] = (72, 72, 74)
    arr[gy1 - 2 : gy2 + 2, gx1 - 4 : gx1 + 3] = (176, 176, 178)
    arr[gy1 - 2 : gy2 + 2, gx2 - 3 : gx2 + 4] = (176, 176, 178)

    # Mostly white cardstock back with thin black text lines (no large dark blob)
    arr[gy1 + 2 : gy2 - 2, gx1 + 2 : gx2 - 2] = (242, 242, 241)
    for row_y in range(gy1 + 90, gy2 - 80, 45):
        arr[row_y : row_y + 4, gx1 + 120 : gx2 - 120] = (45, 45, 48)

    box, meta = detect_physical_card_box(
        Image.fromarray(arr),
        return_meta=True,
        side="back",
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box
    # Must NOT latch onto outer sleeve rim (48, 36, 1152)
    assert bx1 / cw > 0.075, f"Penny sleeve x1={bx1/cw:.3f} latched onto outer sleeve rim!"
    assert bx2 / cw < 0.94, f"Penny sleeve x2={bx2/cw:.3f} latched onto outer sleeve rim!"
    assert by1 / ch > 0.065, f"Penny sleeve y1={by1/ch:.3f} latched onto outer sleeve rim!"
    assert abs(bx1 - gx1) <= 16
    assert abs(bx2 - gx2) <= 16
    assert abs(by1 - gy1) <= 16
    assert abs(by2 - gy2) <= 24
    assert meta.get("edge_solver_used") is True
    assert meta.get("edge_inferred_side") == "bottom"


def test_toploader_white_back_rejects_outer_pvc_rail_without_clipping_bottom_logos():
    """
    Regression (Bug 2): On white-bordered toploader backs (e.g. F1 backs), `detect_physical_card_box`
    must reject the thick outer cool-blue PVC wall (y ~ 0.05..0.105) whose immediate interior is
    still translucent blue-gray PVC, lock `y1 >= 0.11` on the true card top, and project `y2 >= 0.85`
    so bottom Topps/F1 logos are never clipped.
    """
    from Core.vision_grader import detect_physical_card_box

    cw, ch = 1300, 1020
    arr = np.full((ch, cw, 3), 240, dtype=np.uint8)

    # Thick cool-blue outer toploader PVC walls (x in [0.048..0.115] & [0.92..0.96], y in [0.048..0.115] & [0.86..0.945])
    arr[48:965, 62:1248] = (176, 194, 214)  # cool blue-gray PVC (L ~ 196, b* ~ 115)
    # Prominent outer PVC wall rim at y ~ 0.053..0.062 (L ~ 125) that previously trapped y1!
    arr[50:58, 62:1248] = (115, 128, 148)
    arr[86:92, 62:1248] = (142, 156, 178)  # secondary PVC inner ridge
    arr[48:965, 62:70] = (145, 162, 184)
    arr[48:965, 1240:1248] = (145, 162, 184)

    # True white-bordered card inside PVC rails:
    # x1 = 152 (0.117), x2 = 1196 (0.920) -> width = 1044 px -> 1.40 AR height = 746 px -> y2 = 122 + 746 = 868 (0.851)
    gx1, gy1, gx2, gy2 = 152, 122, 1196, 868
    arr[gy1 - 4 : gy1 + 3, gx1 - 2 : gx2 + 2] = (62, 68, 76)     # top card shadow
    arr[gy1 - 2 : gy2 + 2, gx1 - 4 : gx1 + 3] = (138, 146, 158)  # left card shadow
    arr[gy1 - 2 : gy2 + 2, gx2 - 3 : gx2 + 4] = (138, 146, 158)  # right card shadow

    # White cardstock back (slightly blue-tinted through toploader: L ~ 228, b* ~ 122)
    arr[gy1 + 2 : gy2 - 2, gx1 + 2 : gx2 - 2] = (222, 226, 236)
    # Thin text + bottom logos at y = 0.78..0.83 (must NOT be clipped!)
    for row_y in range(gy1 + 140, gy1 + 520, 55):
        arr[row_y : row_y + 5, gx1 + 120 : gx2 - 120] = (50, 52, 58)
    arr[int(ch * 0.78) : int(ch * 0.83), gx1 + 40 : gx1 + 160] = (30, 35, 40)     # Topps logo
    arr[int(ch * 0.78) : int(ch * 0.83), gx2 - 160 : gx2 - 40] = (210, 35, 30)    # Red F1 logo

    box, meta = detect_physical_card_box(
        Image.fromarray(arr),
        return_meta=True,
        side="back",
        holder_type="toploader",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box
    assert by1 / ch >= 0.11, f"Toploader white-back y1={by1/ch:.3f} latched onto outer top PVC rail!"
    assert by2 / ch >= 0.84, f"Toploader white-back y2={by2/ch:.3f} clipped bottom logos!"
    assert abs(bx1 - gx1) <= 18
    assert abs(bx2 - gx2) <= 18
    assert abs(by1 - gy1) <= 18
    assert abs(by2 - gy2) <= 24
    assert meta.get("edge_solver_used") is True


def test_semi_rigid_trims_clear_vinyl_margins_on_all_sides():
    """
    Regression (Bug 3): On semi-rigid scans with pure-white scanner padding, left embossed
    tab (x < 0.19), and translucent cool clear-vinyl pouch borders (`L ~ 195, b* ~ 120`)
    on Left, Top, Right, and Bottom, `detect_physical_card_box` must strip the clear vinyl
    on all 4 sides and lock onto the physical card perimeter.
    """
    from Core.vision_grader import detect_physical_card_box

    cw, ch = 1600, 1110
    arr = np.full((ch, cw, 3), 242, dtype=np.uint8)
    # Pure white scanner canvas padding on Top (y < 0.145)
    arr[:160, :] = 255
    # Left embossed tab (x < 0.19)
    arr[175:1095, 110:300] = (216, 222, 228)
    arr[175:1095, 110:118] = (140, 146, 154)

    # Clear semi-rigid vinyl pouch surrounding card (L ~ 196, cool b* ~ 119)
    arr[185:1095, 300:1495] = (188, 198, 212)
    # Outer clear vinyl seam lines (top y=188, right x=1488) that previously trapped box edges!
    arr[185:193, 300:1495] = (152, 162, 174)
    arr[185:1095, 1485:1495] = (152, 162, 174)

    # True physical card well inside clear vinyl pouch:
    # x1 = 368 (0.230), y1 = 272 (0.245), x2 = 1424 (0.890) -> w=1056, h=754 -> y2=1026 (0.924)
    gx1, gy1, gx2, gy2 = 368, 272, 1424, 1026
    arr[gy1 - 4 : gy1 + 3, gx1 - 2 : gx2 + 2] = (72, 74, 78)
    arr[gy1 - 2 : gy2 + 2, gx1 - 4 : gx1 + 3] = (152, 154, 158)
    arr[gy1 - 2 : gy2 + 2, gx2 - 3 : gx2 + 4] = (152, 154, 158)

    # Warm vintage off-white cardstock border + interior
    arr[gy1 + 2 : gy2 - 2, gx1 + 2 : gx2 - 2] = (224, 221, 214)
    arr[gy1 + 34 : gy2 - 34, gx1 + 34 : gx2 - 34] = (195, 165, 110)

    box, meta = detect_physical_card_box(
        Image.fromarray(arr),
        return_meta=True,
        side="back",
        holder_type="semi_rigid",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box
    # Must exclude left tab AND trim clear vinyl margins on Top, Right, and Bottom
    assert bx1 / cw >= 0.21, f"Semi-rigid x1={bx1/cw:.3f} caught left vinyl margin!"
    assert by1 / ch >= 0.22, f"Semi-rigid y1={by1/ch:.3f} caught top clear vinyl margin!"
    assert bx2 / cw <= 0.91, f"Semi-rigid x2={bx2/cw:.3f} caught right clear vinyl margin!"
    assert abs(bx1 - gx1) <= 22
    assert abs(bx2 - gx2) <= 22
    assert abs(by1 - gy1) <= 22
    assert abs(by2 - gy2) <= 28
    assert meta.get("edge_solver_used") is True


def test_orient_scan_back_upright_catches_inverted_180_horizontal_back():
    """
    Regression (Bug 4): Upside-down (180 deg) horizontal card backs (e.g. SR_0168 Barry Bonds)
    must NOT short-circuit on 0 deg via an angle-agnostic RapidOCR score:
      1. Passes `use_cls=False` to `_run_rapidocr_detailed` when supported.
      2. Even if an OCR stub returns readable horizontal text at BOTH 0 deg and 180 deg
         (angle-agnostic), compares 0 deg vs 180 deg explicitly before fast-exiting and
         rotates 180 deg CW when 180 deg wins upright scoring!
    """
    import Core.vision_grader as vg

    # Create landscape back image with a red marker at the BOTTOM (upright after 180 deg CW)
    arr = np.full((600, 800, 3), 235, dtype=np.uint8)
    arr[555:585, 300:500] = (255, 0, 0)
    im_inv = Image.fromarray(arr)

    seen_use_cls = []

    def _angle_agnostic_ocr(img_np: np.ndarray, use_cls=None) -> list[dict]:
        seen_use_cls.append(use_cls)
        top_strip = img_np[: max(1, int(img_np.shape[0] * 0.15)), :, :]
        bot_strip = img_np[int(img_np.shape[0] * 0.85) :, :, :]
        marker_top = bool(np.any((top_strip[:, :, 0] > 220) & (top_strip[:, :, 1] < 40)))
        marker_bot = bool(np.any((bot_strip[:, :, 0] > 220) & (bot_strip[:, :, 1] < 40)))
        if marker_bot:
            # 0 deg (upside-down): returns readable text with header at bottom & footer at top
            # (still > 110 early_exit_thresh if not compared against 180 deg!)
            return [
                {"text": "THE TOPPS COMPANY MLBPA", "conf": 0.94, "bw": 220, "bh": 22, "cx": 0.5, "cy": 0.15},
                {"text": "BARRY BONDS SAN FRANCISCO GIANTS", "conf": 0.95, "bw": 260, "bh": 24, "cx": 0.5, "cy": 0.85},
                {"text": "1996 PIRATES 42 HR 129 RBI", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.55},
                {"text": "1995 GIANTS 33 HR 104 RBI", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.45},
                {"text": "1994 GIANTS 37 HR 81 RBI", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.35},
                {"text": "BATS LEFT THROWS LEFT BORN 1964", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.78},
            ]
        if marker_top:
            # 180 deg CW (truly upright): header at top, footer at bottom
            return [
                {"text": "BARRY BONDS SAN FRANCISCO GIANTS", "conf": 0.96, "bw": 260, "bh": 24, "cx": 0.5, "cy": 0.12},
                {"text": "BATS LEFT THROWS LEFT BORN 1964", "conf": 0.96, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.22},
                {"text": "1996 PIRATES 42 HR 129 RBI", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.45},
                {"text": "1995 GIANTS 33 HR 104 RBI", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.55},
                {"text": "1994 GIANTS 37 HR 81 RBI", "conf": 0.95, "bw": 240, "bh": 22, "cx": 0.5, "cy": 0.65},
                {"text": "THE TOPPS COMPANY MLBPA", "conf": 0.95, "bw": 220, "bh": 22, "cx": 0.5, "cy": 0.88},
            ]
        return [{"text": "x", "conf": 0.2, "bw": 10, "bh": 12, "cx": 0.5, "cy": 0.5}]

    with mock.patch.object(vg, "_run_rapidocr_detailed", side_effect=_angle_agnostic_ocr), \
         mock.patch.object(vg, "_run_rapidocr_lines", return_value=["BARRY BONDS"]):
        _, cw_deg, _, bundle = vg.orient_scan_back_upright(im_inv, back_box_px=(0, 0, 800, 600))
        assert cw_deg == 180, f"Expected 180 deg CW for inverted horizontal back, got {cw_deg}"
        assert bundle["back_best_score"] > bundle["back_score_0"]
        assert all(v is False for v in seen_use_cls), f"Expected use_cls=False for orientation scoring, got {seen_use_cls}"


def test_orthogonal_grid_snap_deskew_first_locks_skewed_holder_card_to_2px():
    """
    Regression (Orthogonal Grid-Snap Alignment):
    A synthetic 1.2 deg skewed card in a penny sleeve (with shadowless bottom edge and
    diagonal interior artwork) must:
      1. Estimate the rigid 1.2 deg skew via Stage 1 17-strip RANSAC sloped line fits
         with orthogonal angle consensus.
      2. Deskew FIRST (Stage 2, BORDER_REPLICATE) to < 0.15 deg measured residual skew.
      3. Re-snap Top/Left/Right and project the missing Bottom edge on the squared-up
         orthogonal grid (Stage 3) so all 4 corners + projected bottom lock within <= 2.0 px.
    """
    from Core.vision_grader import (
        deskew_scan_and_refine_geometry,
        detect_physical_card_box,
        estimate_card_skew_deg,
    )

    base_img, (gx1, gy1, gx2, gy2) = _make_fanfold_penny_sleeve_scan(
        aspect_ratio=1.40,
        canvas_w=1200,
        canvas_h=900,
        shadowless_bottom=True,
    )
    # Add prominent diagonal interior artwork stripe to verify internal artwork never corrupts skew
    base_np = np.array(base_img)
    cv2.line(base_np, (gx1 + 70, gy1 + 80), (gx2 - 70, gy2 - 120), (220, 45, 45), 14)

    h, w = base_np.shape[:2]
    cx = 0.5 * (gx1 + gx2)
    cy = 0.5 * (gy1 + gy2)
    true_skew = 1.2
    M_rot = cv2.getRotationMatrix2D((cx, cy), -true_skew, 1.0)
    skewed_np = cv2.warpAffine(base_np, M_rot, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    skewed_img = Image.fromarray(skewed_np)

    # Stage 1: Fine-grid sloped line-lock + orthogonal angle consensus
    raw_box, raw_meta = detect_physical_card_box(
        skewed_img,
        return_meta=True,
        side="front",
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
    )
    assert raw_meta.get("orthogonal_agreement") is True
    est_skew = float(raw_meta.get("estimated_skew_deg", 0.0))
    assert abs(est_skew - true_skew) <= 0.20, f"Expected skew ~{true_skew} deg, got {est_skew} deg"

    # Stage 2 (Deskew-First) -> Stage 3 (Grid-Aligned Re-Snap & Missing Bottom Projection)
    deskewed_img, refined_box, side_geom = deskew_scan_and_refine_geometry(
        skewed_img,
        raw_box,
        skew_deg=None,
        edge_meta=raw_meta,
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
    )
    assert side_geom.get("deskew_applied") is True
    assert abs(float(side_geom.get("skew_deg", 0.0)) - true_skew) <= 0.20

    # Verify measured residual skew on the squared-up image is < 0.15 deg
    measured_res_skew = estimate_card_skew_deg(
        deskewed_img,
        refined_box,
        holder_type="penny_sleeve",
        weak_edge_hint="bottom",
    )
    assert abs(measured_res_skew) < 0.15, f"Residual skew after Stage 2 deskew too large: {measured_res_skew} deg"

    # Compute exact expected card corners after applying the Stage 2 rotation M_deskew
    raw_cx = 0.5 * (raw_box[0] + raw_box[2])
    raw_cy = 0.5 * (raw_box[1] + raw_box[3])
    M_stage2 = cv2.getRotationMatrix2D((raw_cx, raw_cy), float(side_geom["skew_deg"]), 1.0)
    gt_corners = np.array([[gx1, gy1, 1.0], [gx2, gy1, 1.0], [gx2, gy2, 1.0], [gx1, gy2, 1.0]], dtype=np.float64)
    # Forward through M_rot (skew) then M_stage2 (deskew)
    tilted_pts = gt_corners @ M_rot.T
    tilted_h = np.hstack([tilted_pts, np.ones((4, 1), dtype=np.float64)])
    exp_pts = tilted_h @ M_stage2.T
    exp_x1 = float(np.mean([exp_pts[0, 0], exp_pts[3, 0]]))
    exp_x2 = float(np.mean([exp_pts[1, 0], exp_pts[2, 0]]))
    exp_y1 = float(np.mean([exp_pts[0, 1], exp_pts[1, 1]]))
    exp_y2 = float(np.mean([exp_pts[2, 1], exp_pts[3, 1]]))

    rx1, ry1, rx2, ry2 = refined_box
    assert abs(rx1 - exp_x1) <= 2.0, f"Stage 3 rx1={rx1} vs expected {exp_x1:.2f}"
    assert abs(rx2 - exp_x2) <= 2.0, f"Stage 3 rx2={rx2} vs expected {exp_x2:.2f}"
    assert abs(ry1 - exp_y1) <= 2.0, f"Stage 3 ry1={ry1} vs expected {exp_y1:.2f}"
    assert abs(ry2 - exp_y2) <= 2.0, f"Stage 3 projected bottom ry2={ry2} vs expected {exp_y2:.2f}"

    # Verify corners_px stored in side_geom match refined_box within <= 2.0 px
    c_px = side_geom["corners_px"]
    assert abs(c_px["tl"][0] - exp_x1) <= 2.0 and abs(c_px["tl"][1] - exp_y1) <= 2.0
    assert abs(c_px["tr"][0] - exp_x2) <= 2.0 and abs(c_px["tr"][1] - exp_y1) <= 2.0
    assert abs(c_px["br"][0] - exp_x2) <= 2.0 and abs(c_px["br"][1] - exp_y2) <= 2.0
    assert abs(c_px["bl"][0] - exp_x1) <= 2.0 and abs(c_px["bl"][1] - exp_y2) <= 2.0


def test_toploader_chrome_checkerboard_front_stops_at_outer_chrome_border():
    """
    Regression (Chrome / Refractor Toploader Front Guard):
    A synthetic Topps Chrome blue/silver checkerboard card inside a smooth blue-tinted
    toploader has an outer Chrome border whose median color lies inside the translucent
    PVC Lab color range, but exhibits strong specular/checkerboard texture and contrast.
    `_strip_is_translucent_holder` and `detect_physical_card_box` must stop cleanly at
    the true outer Chrome border rather than stepping inward past it.
    """
    from Core.vision_grader import _strip_is_translucent_holder, detect_physical_card_box

    cw, ch = 1300, 1020
    arr = np.full((ch, cw, 3), 240, dtype=np.uint8)

    # Smooth cool-blue outer toploader PVC walls
    arr[48:965, 62:1248] = (176, 194, 214)  # smooth PVC (L ~ 196, b* ~ 115)
    arr[50:58, 62:1248] = (118, 132, 152)   # outer PVC rim
    arr[86:92, 62:1248] = (146, 160, 180)   # inner PVC ridge
    arr[48:965, 62:70] = (145, 162, 184)
    arr[48:965, 1240:1248] = (145, 162, 184)

    # True outer Chrome card bounds: y1=122 (0.120), x1=152 (0.117), x2=1196 (0.920), y2=868 (0.851)
    gx1, gy1, gx2, gy2 = 152, 122, 1196, 868
    arr[gy1 - 4 : gy1 + 3, gx1 - 2 : gx2 + 2] = (58, 64, 72)
    arr[gy1 - 2 : gy2 + 2, gx1 - 4 : gx1 + 3] = (92, 98, 108)
    arr[gy1 - 2 : gy2 + 2, gx2 - 3 : gx2 + 4] = (92, 98, 108)

    # Fill card with metallic cool-silver / blue Topps Chrome checkerboard border (58 px wide)
    # whose median color is cool blue-silver (would fool color-only PVC check!)
    tile = 18
    yy_grid, xx_grid = np.ogrid[gy1 + 2 : gy2 - 2, gx1 + 2 : gx2 - 2]
    checker = (((yy_grid - gy1) // tile) + ((xx_grid - gx1) // tile)) % 2 == 0
    chrome_border = np.empty((gy2 - gy1 - 4, gx2 - gx1 - 4, 3), dtype=np.uint8)
    chrome_border[checker] = (205, 222, 240)     # bright cool silver highlight
    chrome_border[~checker] = (102, 138, 188)    # deep metallic Chrome blue facet
    arr[gy1 + 2 : gy2 - 2, gx1 + 2 : gx2 - 2] = chrome_border

    # Dark inner printed frame inset 58 px from the outer Chrome border (at y = 180 / 0.176)
    bm = 58
    arr[gy1 + bm : gy2 - bm, gx1 + bm : gx2 - bm] = (24, 28, 34)
    arr[gy1 + bm + 35 : gy2 - bm - 35, gx1 + bm + 60 : gx2 - bm - 60] = (210, 92, 42)

    # 1. Direct guard check on downscaled 800px representation
    scale = 800.0 / max(cw, ch)
    sw, sh = int(round(cw * scale)), int(round(ch * scale))
    small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB).astype(np.float32)
    hsv_s = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)[:, :, 1].astype(np.float32)
    l_hp = np.abs(lab[:, :, 0] - cv2.GaussianBlur(lab[:, :, 0], (5, 5), 0))
    s_x0, s_x1 = int(round(gx1 * scale + 60)), int(round(gx2 * scale - 60))

    # Smooth blue PVC wall above card -> True (holder)
    assert _strip_is_translucent_holder(
        "top", int(round(62 * scale)), s_x0, s_x1,
        lab[:, :, 0], lab[:, :, 1], lab[:, :, 2], hsv_s, l_hp, "toploader",
    ) is True
    # Metallic blue/silver Chrome checkerboard border -> False (card, NOT holder!)
    assert _strip_is_translucent_holder(
        "top", int(round((gy1 + 6) * scale)), s_x0, s_x1,
        lab[:, :, 0], lab[:, :, 1], lab[:, :, 2], hsv_s, l_hp, "toploader",
    ) is False

    # 2. End-to-end box detection must hug outer Chrome border (y1 ~ 0.120), NOT step inward to 0.176
    box, meta = detect_physical_card_box(
        Image.fromarray(arr),
        return_meta=True,
        side="front",
        holder_type="toploader",
        weak_edge_hint="bottom",
    )
    bx1, by1, bx2, by2 = box
    assert 0.105 <= (by1 / ch) <= 0.135, f"Chrome top y1={by1/ch:.3f} drifted off outer Chrome border (0.120)!"
    assert abs(by1 - gy1) <= 12, f"Chrome by1={by1} vs true outer Chrome top gy1={gy1}"
    assert abs(bx1 - gx1) <= 14, f"Chrome bx1={bx1} vs true outer Chrome left gx1={gx1}"
    assert abs(bx2 - gx2) <= 14, f"Chrome bx2={bx2} vs true outer Chrome right gx2={gx2}"
    assert abs(by2 - gy2) <= 20, f"Chrome by2={by2} vs true outer Chrome bottom gy2={gy2}"
    assert meta.get("edge_solver_used") is True


# ==============================================================================
# 8. LISTING UPLOAD CENTERED CROP, LEGACY PORTRAIT PDF & FRESH DISCOVERY TESTS
# ==============================================================================
def test_build_listing_upload_image_centers_offcenter_semi_rigid_and_preserves_archive(tmp_path, monkeypatch):
    """
    Task 1 Verification:
      1. `build_listing_upload_image()` symmetrically centers an off-center `SR_` semi-rigid card
         (trimming the embossed left pull-tab and cleanly bed-padding any side that hits the
         image boundary before `pad_x`), while leaving the archived source file on disk
         byte-for-byte unchanged.
      2. Strict box precedence: `manual_geometry_side` > `batch_geometry_side.outer_card_rect`
         > live `detect_physical_card_box()`.
      3. Outbound sales export helpers (`render_listing_upload_image_for_card` /
         `stage_listing_upload_images`) honor `RUNTIME_CONFIG["listing_upload_centered_crop"]`
         and never modify the archived source image.
    """
    import hashlib
    import Core.card_geometry as cg
    import Core.config as cfg
    import Core.sales_engine as se

    # Verify dynamic config keys exist in RUNTIME_CONFIG
    assert cfg.RUNTIME_CONFIG.get("listing_upload_centered_crop") is True
    pad_cfg = cfg.RUNTIME_CONFIG.get("listing_crop_padding_pct")
    assert isinstance(pad_cfg, dict)
    assert abs(float(pad_cfg["semi_rigid"]) - 0.055) < 1e-6
    assert abs(float(pad_cfg["penny_sleeve"]) - 0.045) < 1e-6
    assert abs(float(pad_cfg["toploader"]) - 0.055) < 1e-6
    assert abs(float(pad_cfg["flatbed"]) - 0.045) < 1e-6
    assert abs(float(pad_cfg["default"]) - 0.045) < 1e-6

    # Build a synthetic off-center SR_ semi-rigid scan:
    # Wide embossed pull-tab on left (x in [0..340]), physical card pushed near right edge (x in [520..1360], only 40px right margin)
    cw, ch = 1400, 920
    bed_rgb = (238, 239, 241)
    arr = np.full((ch, cw, 3), bed_rgb, dtype=np.uint8)
    # Pure-white scanner padding on far left + embossed pull-tab
    arr[:, :50] = 255
    arr[80 : ch - 80, 60:260] = (212, 218, 224)
    arr[80 : ch - 80, 145:153] = (128, 134, 140)

    gx1, gy1, gx2, gy2 = 520, 160, 1360, 760  # card_w=840, card_h=600; right margin=40px < pad_x=46px
    arr[gy1:gy2, gx1:gx2] = (30, 140, 75)     # distinct solid green card body
    arr[gy1 + 40 : gy2 - 40, gx1 + 60 : gx2 - 60] = (215, 175, 45)

    archive_dir = tmp_path / "_My_Collection" / "2024_Topps"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / "SR_1993_Topps_Bonds_100001_F.png"
    Image.fromarray(arr, mode="RGB").save(archive_path, format="PNG")
    orig_bytes = archive_path.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    batch_side = {
        "outer_card_rect": [
            round(gx1 / cw, 4),
            round(gy1 / ch, 4),
            round((gx2 - gx1) / cw, 4),
            round((gy2 - gy1) / ch, 4),
        ],
        "holder_type": "semi_rigid",
    }

    # 1. Symmetrical crop using batch_geometry_side (semi_rigid -> 5.5% padding: pad_x=46, pad_y=33)
    out_im = cg.build_listing_upload_image(
        archive_path,
        batch_geometry_side=batch_side,
        holder_type="semi_rigid",
    )
    out_np = np.asarray(out_im, dtype=np.uint8)
    oh, ow = out_np.shape[:2]

    # Locate green card body pixels in output
    card_mask = (out_np[:, :, 1] > 120) & (out_np[:, :, 0] < 80) & (out_np[:, :, 2] < 100)
    ys, xs = np.where(card_mask)
    assert xs.size > 1000 and ys.size > 1000
    cx1, cx2 = int(xs.min()), int(xs.max()) + 1
    cy1, cy2 = int(ys.min()), int(ys.max()) + 1

    left_margin = cx1
    right_margin = ow - cx2
    top_margin = cy1
    bottom_margin = oh - cy2

    assert left_margin >= 40 and right_margin >= 40, f"Expected ~46px horizontal margin, got L={left_margin}, R={right_margin}"
    assert top_margin >= 28 and bottom_margin >= 28, f"Expected ~33px vertical margin, got T={top_margin}, B={bottom_margin}"
    assert abs(left_margin - right_margin) <= 2, f"Card not horizontally centered: L={left_margin}, R={right_margin}"
    assert abs(top_margin - bottom_margin) <= 2, f"Card not vertically centered: T={top_margin}, B={bottom_margin}"
    assert abs(((cx1 + cx2) / 2.0) - (ow / 2.0)) <= 1.5
    assert abs(((cy1 + cy2) / 2.0) - (oh / 2.0)) <= 1.5

    # Verify right-edge padded strip matches scanner bed luminance (~238-241), NOT black (0)
    right_pad_med = np.median(out_np[cy1:cy2, ow - 5 : ow], axis=(0, 1))
    assert all(abs(float(right_pad_med[c]) - float(bed_rgb[c])) <= 12.0 for c in range(3)), (
        f"Expected edge-matched bed luminance ~{bed_rgb}, got {right_pad_med}"
    )

    # 2. Strict precedence: manual_geometry_side overrides batch_geometry_side
    manual_side = {"outer_card_rect": [0.50, 0.25, 0.30, 0.40]}
    man_out = cg.build_listing_upload_image(
        archive_path,
        batch_geometry_side=batch_side,
        manual_geometry_side=manual_side,
        holder_type="semi_rigid",
        padding_pct=0.05,
    )
    # Manual box is 420x368 -> with 5% pad (21x18) output should be ~462x404 (distinct from 932x666)
    assert abs(man_out.width - 462) <= 4
    assert abs(man_out.height - 404) <= 4

    # 3. Live detect_physical_card_box fallback when both geometry dicts are None
    fb_out = cg.build_listing_upload_image(
        archive_path,
        batch_geometry_side=None,
        manual_geometry_side=None,
        holder_type="semi_rigid",
    )
    assert fb_out.width < cw and fb_out.height < ch

    # 4. Outbound sales_engine export helper honors RUNTIME_CONFIG toggle and keeps archive untouched
    raw_bytes_on, ctype_on, meta_on = se.render_listing_upload_image_for_card(
        sku="100001",
        side="front",
        image_path=archive_path,
        batch_geometry_side=batch_side,
        holder_type="semi_rigid",
        image_format="JPEG",
    )
    assert ctype_on == "image/jpeg" and len(raw_bytes_on) > 1000
    assert meta_on["centered_crop_applied"] is True
    assert tuple(meta_on["output_size"]) == (ow, oh)

    monkeypatch.setitem(cfg.RUNTIME_CONFIG, "listing_upload_centered_crop", False)
    _, _, meta_off = se.render_listing_upload_image_for_card(
        sku="100001",
        side="front",
        image_path=archive_path,
        batch_geometry_side=batch_side,
        holder_type="semi_rigid",
        image_format="JPEG",
    )
    assert meta_off["centered_crop_applied"] is False
    assert tuple(meta_off["output_size"]) == (cw, ch)

    # Confirm source archive file on disk is 100% byte-for-byte unchanged!
    assert archive_path.read_bytes() == orig_bytes
    assert hashlib.sha256(archive_path.read_bytes()).hexdigest() == orig_sha


def test_legacy_portrait_two_page_pdf_end_to_end_and_resume(tmp_path, monkeypatch):
    """
    Task 2 Verification:
      End-to-end processing of legacy portrait 2-page PDFs (upright portrait front +
      sideways landscape back) inside `process_scan_batch`:
        - Front stays `0 deg` CW upright (NEVER mistakenly rotated `90 deg CW` sideways).
        - Sideways landscape back rotates cleanly upright (`90 deg CW`).
        - `scan_feed == "legacy_portrait_pdf"` and `weak_edge_hint_raw` is NOT forced to `"bottom"`.
        - `.processed_pdfs.json`, `Batch_Inventory_Manifest.csv`, `batch_geometry_manifest.json`,
          and `batch_ingest_report.json` write cleanly and resume without double-processing.
    """
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.vision_grader as vg

    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLibrary"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    diag_dir = base_dir / "Cache" / "Grading_Diagnostics"
    for d in (base_dir, set_lib, batches_dir, input_dir, diag_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "FALLBACK_SCAN_PATH", input_dir)
    monkeypatch.setattr(cfg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir)
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", input_dir)
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", input_dir)
    monkeypatch.setattr(vg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir)
    monkeypatch.setitem(cfg.RUNTIME_CONFIG, "scanner_dpi", 150)

    def _make_legacy_portrait_pdf(pdf_path: Path) -> Path:
        """
        Builds a 2-page portrait PDF (600x840 px at 150 dpi):
          - Page 0 (Front): already-upright portrait card with red top-orientation marker at TOP
          - Page 1 (Back): sideways landscape card inside portrait frame with red top-orientation
            marker along the LEFT edge (becomes TOP after 90 deg CW rotation)
        """
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pw, ph = 600, 840
        # Page 0: upright portrait front
        f_arr = np.full((ph, pw, 3), 240, dtype=np.uint8)
        fx1, fy1, fx2, fy2 = 60, 70, 540, 770
        f_arr[fy1 - 3 : fy2 + 3, fx1 - 3 : fx2 + 3] = (80, 80, 84)
        f_arr[fy1:fy2, fx1:fx2] = (40, 82, 138)
        f_arr[fy1 + 20 : fy1 + 65, fx1 + 120 : fx2 - 120] = (255, 0, 0)  # red TOP marker -> already 0 deg upright!

        # Page 1: sideways landscape back (vertical text at 0 deg; becomes upright horizontal after 90 deg CW!)
        b_arr = np.full((ph, pw, 3), 240, dtype=np.uint8)
        bx1, by1, bx2, by2 = 60, 70, 540, 770
        b_arr[by1 - 3 : by2 + 3, bx1 - 3 : bx2 + 3] = (80, 80, 84)
        b_arr[by1:by2, bx1:bx2] = (232, 228, 214)
        b_arr[by1 + 200 : by2 - 200, bx1 + 20 : bx1 + 65] = (255, 0, 0)  # red LEFT marker -> 90 deg CW puts it at TOP!

        p_front = Image.fromarray(f_arr, mode="RGB")
        p_back = Image.fromarray(b_arr, mode="RGB")
        p_front.save(pdf_path, format="PDF", resolution=150.0, save_all=True, append_images=[p_back])
        return pdf_path

    legacy_folder = input_dir / "Legacy_2Page_PDFs"
    legacy_folder.mkdir(parents=True, exist_ok=True)
    _make_legacy_portrait_pdf(legacy_folder / "LegacyCard_0001.pdf")

    # Verify discovery on a legacy PDF-only folder
    discovered = bp.discover_incoming_scan_batches(scan_roots=[input_dir])
    assert len(discovered) == 1
    assert discovered[0].batch_name == "Legacy_2Page_PDFs"
    assert discovered[0].pdf_unit_count == 1
    assert discovered[0].total_card_units == 1
    assert discovered[0].card_units[0].scan_feed != "fanfold_0deg"

    # Mock OCR that detects the red marker in the TOP 18% of the rotated crop
    def _marker_aware_ocr(img_np: np.ndarray, use_cls=None) -> list[dict]:
        _ = use_cls
        h_n, w_n = img_np.shape[:2]
        top_strip = img_np[: max(1, int(h_n * 0.18)), :, :]
        left_strip = img_np[:, : max(1, int(w_n * 0.18)), :]
        red_top = bool(np.any((top_strip[:, :, 0] > 210) & (top_strip[:, :, 1] < 60) & (top_strip[:, :, 2] < 60)))
        red_left = bool(np.any((left_strip[:, :, 0] > 210) & (left_strip[:, :, 1] < 60) & (left_strip[:, :, 2] < 60)))
        if red_top:
            return [
                {"text": "TOPPS BASEBALL", "conf": 0.96, "bw": 180, "bh": 24, "cx": 0.5, "cy": 0.12},
                {"text": "KEN GRIFFEY JR", "conf": 0.96, "bw": 200, "bh": 26, "cx": 0.5, "cy": 0.22},
                {"text": "SEATTLE MARINERS", "conf": 0.95, "bw": 210, "bh": 22, "cx": 0.5, "cy": 0.45},
                {"text": "1994 STATS HR 40 RBI 90", "conf": 0.95, "bw": 220, "bh": 22, "cx": 0.5, "cy": 0.65},
                {"text": "THE TOPPS COMPANY MLBPA", "conf": 0.94, "bw": 210, "bh": 20, "cx": 0.5, "cy": 0.88},
            ]
        if red_left:
            # Sideways vertical text boxes (bh > bw) -> signals orientation needs 90 deg CW!
            return [
                {"text": "SIDEWAYS TEXT A", "conf": 0.70, "bw": 22, "bh": 180, "cx": 0.2, "cy": 0.5},
                {"text": "SIDEWAYS TEXT B", "conf": 0.70, "bw": 22, "bh": 180, "cx": 0.5, "cy": 0.5},
                {"text": "SIDEWAYS TEXT C", "conf": 0.70, "bw": 22, "bh": 180, "cx": 0.8, "cy": 0.5},
            ]
        return [{"text": "x", "conf": 0.2, "bw": 10, "bh": 12, "cx": 0.5, "cy": 0.5}]

    root_df = pd.DataFrame([
        {
            "Set": "1994 Topps Baseball",
            "Subset": "Base",
            "Card Number": "400",
            "Player": "Ken Griffey Jr.",
            "Team": "Seattle Mariners",
            "Print Run": "",
            "Attributes": "",
            "norm_cnum": "400",
            "norm_player": "ken griffey jr",
            "norm_team": "seattle mariners",
        }
    ])
    fake_id_res = {
        "Set": "1994 Topps Baseball",
        "Card_Number": "400",
        "Player": "Ken Griffey Jr.",
        "Team": "Seattle Mariners",
        "Subset": "Base",
        "Attributes": "",
        "valid_subsets": ["Base"],
        "OCR_Confidence": 215,
        "OCR_Signals": "MockOCR",
        "Template_Similarity": 0.0,
        "Top_3_Template_Candidates": "",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Needs_Review": False,
    }

    # Spy on detect_physical_card_box to prove weak_edge_hint is NEVER forced to "bottom"
    seen_weak_hints = []
    orig_detect = vg.detect_physical_card_box

    def _spy_detect(*args, **kwargs):
        seen_weak_hints.append(kwargs.get("weak_edge_hint"))
        return orig_detect(*args, **kwargs)

    with mock.patch.object(vg, "_run_rapidocr_detailed", side_effect=_marker_aware_ocr), \
         mock.patch.object(vg, "_run_rapidocr_lines", return_value=["KEN GRIFFEY JR", "1994 TOPPS 400"]), \
         mock.patch.object(vg, "identify_and_verify_card_pipeline", return_value=fake_id_res) as mock_id, \
         mock.patch.object(vg, "detect_physical_card_box", side_effect=_spy_detect), \
         mock.patch.object(bp, "get_next_sku_int", return_value=600001), \
         mock.patch.object(bp, "get_existing_copy_count", return_value=0):

        out_dir, df1 = bp.process_scan_batch(
            batch_name="Legacy_2Page_PDFs",
            source_folder=legacy_folder,
            root_df=root_df,
            auto_split_flatbed=True,
            fast_id_only=False,
        )

        assert len(df1) == 1
        assert "bottom" not in seen_weak_hints, f"weak_edge_hint should NOT be forced to 'bottom' on legacy portrait PDF: {seen_weak_hints}"

        # Inspect persisted manifests & geometry
        cp_data = json.loads((out_dir / ".processed_pdfs.json").read_text(encoding="utf-8"))
        geom_data = json.loads((out_dir / "batch_geometry_manifest.json").read_text(encoding="utf-8"))
        assert "legacycard_0001.pdf" in cp_data
        sku1 = str(df1.iloc[0]["SKU"])
        assert sku1 in geom_data
        g1 = geom_data[sku1]

        assert g1["scan_feed"] == "legacy_portrait_pdf"
        assert g1["front"]["rotation_applied_deg"] == 0, f"Portrait front was mistakenly rotated: {g1['front']}"
        assert g1["front"]["weak_edge_hint_raw"] is None
        assert g1["back"]["rotation_applied_deg"] == 90, f"Sideways landscape back did not rotate 90 deg CW upright: {g1['back']}"
        assert g1["back"]["weak_edge_hint_raw"] is None

        # Verify saved front image remained portrait (h > w) and saved back image became landscape (w > h)
        with Image.open(out_dir / str(df1.iloc[0]["Front_File"])) as f_saved:
            assert f_saved.height > f_saved.width
        with Image.open(out_dir / str(df1.iloc[0]["Back_File"])) as b_saved:
            assert b_saved.width > b_saved.height

        # Drop a 2nd legacy portrait PDF and re-run: must resume cleanly without double-processing card 1!
        _make_legacy_portrait_pdf(legacy_folder / "LegacyCard_0002.pdf")
        calls_before_resume = mock_id.call_count
        _, df2 = bp.process_scan_batch(
            batch_name="Legacy_2Page_PDFs",
            source_folder=legacy_folder,
            root_df=root_df,
            auto_split_flatbed=True,
            fast_id_only=False,
        )
        assert len(df2) == 2
        assert mock_id.call_count == calls_before_resume + 1, "Resume should process ONLY the newly added PDF!"
        cp_data_2 = json.loads((out_dir / ".processed_pdfs.json").read_text(encoding="utf-8"))
        geom_data_2 = json.loads((out_dir / "batch_geometry_manifest.json").read_text(encoding="utf-8"))
        assert "legacycard_0001.pdf" in cp_data_2 and "legacycard_0002.pdf" in cp_data_2
        assert len(geom_data_2) == 2


def test_fresh_incoming_scan_discovery_picks_up_newly_dropped_batches_immediately(tmp_path, monkeypatch):
    """
    Task 3 Verification:
      Fresh incoming-scan discovery (`launch_tabulas_hub._discover_incoming_scans(force_refresh=True)`)
      immediately detects newly dropped batch folders (and removals) without server restart,
      reporting accurate PNG/JPG/PDF counts, holder badges, and orphan counts.
    """
    import shutil
    import Core.batch_processor as bp
    import Core.config as cfg
    import launch_tabulas_hub as hub

    input_dir = tmp_path / "Incoming_Scans"
    input_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "FALLBACK_SCAN_PATH", input_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", input_dir)
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", input_dir)

    # Initially empty
    assert hub._discover_incoming_scans(force_refresh=True) == []

    # Drop Batch A (1 PS PNG pair)
    batch_a = input_dir / "Batch_A_Initial"
    batch_a.mkdir()
    _make_blank_png(batch_a / "PS_0001.png")
    _make_blank_png(batch_a / "PS_0002.png")

    scan_1 = hub._discover_incoming_scans(force_refresh=True)
    assert [b["batchName"] for b in scan_1] == ["Batch_A_Initial"]
    assert scan_1[0]["pngPairCount"] == 1
    assert scan_1[0]["holderBadges"] == ["PS:1"]

    # Drop Batch B (1 SR PNG pair + 1 legacy PDF + 1 orphan PNG) without restart
    batch_b = input_dir / "Batch_B_NewlyDropped"
    batch_b.mkdir()
    _make_blank_png(batch_b / "SR_0001.png")
    _make_blank_png(batch_b / "SR_0002.png")
    _make_blank_png(batch_b / "TL_0003.png")  # orphan!
    _make_two_page_pdf(batch_b / "Legacy_001.pdf", size=(300, 420))

    scan_2 = hub._discover_incoming_scans(force_refresh=True)
    by_name = {b["batchName"]: b for b in scan_2}
    assert set(by_name.keys()) == {"Batch_A_Initial", "Batch_B_NewlyDropped"}
    b_new = by_name["Batch_B_NewlyDropped"]
    assert b_new["cardCount"] == 2
    assert b_new["pngPairCount"] == 1
    assert b_new["pdfOnlyCount"] == 1
    assert b_new["orphanCount"] == 1
    assert set(b_new["holderBadges"]) == {"SR:1", "PS:1"}

    # Remove Batch B -> next refresh immediately reflects removal
    shutil.rmtree(batch_b)
    scan_3 = hub._discover_incoming_scans(force_refresh=True)
    assert [b["batchName"] for b in scan_3] == ["Batch_A_Initial"]
