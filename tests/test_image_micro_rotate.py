"""Isolated offline tests for lossless/near-lossless image micro-rotation and
POST /api/grading/micro-rotate-image (both batch and inventory targets).
"""

from __future__ import annotations

import importlib
import io
import json
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw

from Core.image_deskew import (
    micro_rotate_card_image,
    save_card_image_atomic,
)


def _make_fake_post(hub_mod, path: str, payload: dict):
    class _FakeHandler(hub_mod._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses: list[tuple[int, object]] = []
            self.wfile = io.BytesIO()

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

    body = json.dumps(payload).encode("utf-8")
    h = _FakeHandler()
    h.path = path
    h.headers = {"Content-Length": str(len(body))}
    h.rfile = io.BytesIO(body)
    h.do_POST()
    assert h.responses, f"No response recorded for POST {path}"
    return h.responses[0]


def _make_card_on_bed(
    w: int = 500,
    h: int = 700,
    bg_rgb: tuple[int, int, int] = (242, 242, 240),
    margin: int = 45,
    pre_skew_cw_deg: float = 0.0,
) -> Image.Image:
    """Creates a clean synthetic card centered on a scanner bed, optionally pre-tilted."""
    arr = np.full((h, w, 3), bg_rgb, dtype=np.uint8)
    cx1, cy1, cx2, cy2 = margin, margin, w - margin, h - margin
    cv2.rectangle(arr, (cx1 - 2, cy1 - 2), (cx2 + 2, cy2 + 2), (165, 168, 172), 2)
    cv2.rectangle(arr, (cx1, cy1), (cx2, cy2), (244, 244, 242), -1)
    cv2.rectangle(arr, (cx1 + 32, cy1 + 36), (cx2 - 32, cy2 - 36), (48, 86, 142), -1)
    cv2.rectangle(arr, (cx1 + 65, cy1 + 85), (cx2 - 65, cy2 - 85), (175, 184, 196), -1)
    if abs(pre_skew_cw_deg) > 1e-4:
        m = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), -pre_skew_cw_deg, 1.0)
        arr = cv2.warpAffine(
            arr,
            m,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=tuple(float(c) for c in bg_rgb),
        )
    return Image.fromarray(arr, mode="RGB")


def test_micro_rotate_positive_cw_matches_css_convention():
    w, h = 400, 600
    img = Image.new("RGB", (w, h), (240, 240, 240))
    draw = ImageDraw.Draw(img)
    # Place a bright red dot at top-center (x=200, y=100; radius=200 above center y=300)
    draw.ellipse([188, 88, 212, 112], fill=(230, 30, 30))

    rot_cw, meta_cw = micro_rotate_card_image(img, +10.0, recrop=True)
    assert meta_cw["applied_angle_deg"] == pytest.approx(10.0, abs=1e-3)
    assert meta_cw["rotated"] is True

    arr_cw = np.asarray(rot_cw)
    red_mask_cw = (arr_cw[:, :, 0] > 170) & (arr_cw[:, :, 1] < 90) & (arr_cw[:, :, 2] < 90)
    ys_cw, xs_cw = np.nonzero(red_mask_cw)
    assert xs_cw.size > 100
    cx_cw = float(xs_cw.mean())
    # Rotating a top-center point clockwise (+10°) must move it strictly RIGHT (+X), matching CSS rotate(+10deg)
    assert cx_cw > (rot_cw.width * 0.5) + 25.0, f"Expected CW shift right, got cx={cx_cw:.1f} vs mid={rot_cw.width * 0.5}"

    rot_ccw, meta_ccw = micro_rotate_card_image(img, -10.0, recrop=True)
    assert meta_ccw["applied_angle_deg"] == pytest.approx(-10.0, abs=1e-3)
    arr_ccw = np.asarray(rot_ccw)
    red_mask_ccw = (arr_ccw[:, :, 0] > 170) & (arr_ccw[:, :, 1] < 90) & (arr_ccw[:, :, 2] < 90)
    _, xs_ccw = np.nonzero(red_mask_ccw)
    assert xs_ccw.size > 100
    cx_ccw = float(xs_ccw.mean())
    assert cx_ccw < (rot_ccw.width * 0.5) - 25.0, f"Expected CCW shift left, got cx={cx_ccw:.1f}"


@pytest.mark.parametrize(
    "bg_rgb",
    [
        (246, 246, 244),  # bright white scanner bed
        (216, 218, 222),  # light gray scanner bed
        (234, 229, 218),  # warm off-white bed
    ],
)
@pytest.mark.parametrize("recrop", [True, False])
def test_micro_rotate_zero_black_triangles_on_light_gray_white_backgrounds(bg_rgb, recrop):
    img = _make_card_on_bed(w=500, h=700, bg_rgb=bg_rgb, margin=55)
    for angle in (6.5, -7.2):
        out_img, meta = micro_rotate_card_image(img, angle, recrop=recrop)
        arr = np.asarray(out_img)
        oh, ow = arr.shape[:2]

        # Sample all 4 outer 16x16 corner triangles/patches
        corners = [
            arr[:16, :16],
            arr[:16, ow - 16 :],
            arr[oh - 16 :, :16],
            arr[oh - 16 :, ow - 16 :],
        ]
        for idx, patch in enumerate(corners):
            # Zero black pixels anywhere in exposed corners
            assert int(patch.min()) > 175, f"Black/dark corner detected at corner {idx} (min={patch.min()}, bg={bg_rgb})"
            med = np.median(patch.reshape(-1, 3), axis=0)
            max_err = float(np.max(np.abs(med - np.array(bg_rgb))))
            assert max_err <= 5.0, f"Corner {idx} RGB {med} diverged from bg {bg_rgb}"
        assert meta["bg_rgb"] == list(bg_rgb)


def test_micro_rotate_no_card_corner_clipping_near_edge():
    w, h = 420, 588
    bg = (238, 238, 236)
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    # Card sitting tightly just 6px from every edge
    x1, y1, x2, y2 = 6, 6, w - 6, h - 6
    draw.rectangle([x1, y1, x2, y2], fill=(60, 80, 120))
    # Distinct bright markers right at all 4 physical card corners
    draw.rectangle([x1, y1, x1 + 18, y1 + 18], fill=(245, 20, 20))        # TL red
    draw.rectangle([x2 - 18, y1, x2, y1 + 18], fill=(20, 235, 30))        # TR green
    draw.rectangle([x1, y2 - 18, x1 + 18, y2], fill=(20, 40, 245))        # BL blue
    draw.rectangle([x2 - 18, y2 - 18, x2, y2], fill=(245, 235, 20))       # BR yellow

    out_img, meta = micro_rotate_card_image(img, +9.0, recrop=True)
    arr = np.asarray(out_img)

    tl_px = np.count_nonzero((arr[:, :, 0] > 200) & (arr[:, :, 1] < 80) & (arr[:, :, 2] < 80))
    tr_px = np.count_nonzero((arr[:, :, 0] < 80) & (arr[:, :, 1] > 190) & (arr[:, :, 2] < 90))
    bl_px = np.count_nonzero((arr[:, :, 0] < 80) & (arr[:, :, 1] < 100) & (arr[:, :, 2] > 200))
    br_px = np.count_nonzero((arr[:, :, 0] > 200) & (arr[:, :, 1] > 190) & (arr[:, :, 2] < 80))

    # Each 19x19 corner block (~361 px) must remain intact (zero clipped corners!)
    assert tl_px >= 250, f"TL corner clipped: {tl_px} px"
    assert tr_px >= 250, f"TR corner clipped: {tr_px} px"
    assert bl_px >= 250, f"BL corner clipped: {bl_px} px"
    assert br_px >= 250, f"BR corner clipped: {br_px} px"
    assert meta["recropped"] is True
    assert out_img.width <= meta["expanded_size"][0]
    assert out_img.height <= meta["expanded_size"][1]


def test_save_card_image_atomic_lossless_png_and_high_quality_jpg(tmp_path):
    rng = np.random.default_rng(123)
    base_arr = rng.integers(30, 230, size=(180, 128, 3), dtype=np.uint8)
    # Add smooth blocks so JPEG quality check is crisp and deterministic
    base_arr[20:160, 20:108] = (72, 134, 198)
    base_arr[50:130, 40:88] = (232, 236, 240)
    src_img = Image.fromarray(base_arr, mode="RGB")

    png_path = tmp_path / "card_1001_F.png"
    jpg_path = tmp_path / "card_1001_F.jpg"

    res_png = save_card_image_atomic(src_img, png_path)
    res_jpg = save_card_image_atomic(src_img, jpg_path, jpeg_quality=96)

    assert res_png["format"] == "PNG"
    assert res_jpg["format"] == "JPEG"

    with Image.open(png_path) as loaded_png:
        assert loaded_png.format == "PNG"
        assert np.array_equal(np.asarray(loaded_png.convert("RGB")), base_arr)

    with Image.open(jpg_path) as loaded_jpg:
        assert loaded_jpg.format == "JPEG"
        assert loaded_jpg.size == src_img.size
        diff = np.abs(np.asarray(loaded_jpg.convert("RGB"), dtype=np.float32) - base_arr.astype(np.float32))
        assert float(diff.mean()) < 2.5


def test_api_micro_rotate_batch_and_inventory_targets(tmp_path, monkeypatch):
    base_dir = tmp_path / "TabulasBase"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache").mkdir(parents=True, exist_ok=True)
    (set_lib / "_My_Collection" / "Test Micro Set").mkdir(parents=True, exist_ok=True)
    batch_name = "2026-11-30_MicroRotate_Batch"
    batch_dir = set_lib / "Unprocessed_Cards" / "Batches" / batch_name
    batch_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as ideskew
    import Core.vision_grader as vg

    importlib.reload(cfg)
    importlib.reload(db)
    importlib.reload(vg)
    importlib.reload(ideskew)
    cfg.ensure_directories()

    import launch_tabulas_hub as hub
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # ---- 1. INVENTORY TARGET (.png lossless) ----
    inv_sku = "1009901"
    inv_front = "Test_Micro_Set_Base_1_Player_1009901_F.png"
    inv_back = "Test_Micro_Set_Base_1_Player_1009901_B.png"
    inv_dir = cfg.REVIEWED_CARDS_DIR / "Test Micro Set"
    inv_dir.mkdir(parents=True, exist_ok=True)

    skewed_inv_front = _make_card_on_bed(w=520, h=728, bg_rgb=(240, 240, 238), margin=48, pre_skew_cw_deg=-3.0)
    level_inv_back = _make_card_on_bed(w=520, h=728, bg_rgb=(240, 240, 238), margin=48, pre_skew_cw_deg=0.0)
    inv_front_path = inv_dir / inv_front
    inv_back_path = inv_dir / inv_back
    skewed_inv_front.save(inv_front_path, format="PNG")
    level_inv_back.save(inv_back_path, format="PNG")
    orig_inv_bytes = inv_front_path.read_bytes()

    inv_row = {col: "" for col in cfg.INVENTORY_COLUMNS}
    inv_row.update({
        "SKU": inv_sku,
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Set": "Test Micro Set",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Micro Player",
        "Front_File": inv_front,
        "Back_File": inv_back,
        "Raw_Price": "",
        "Valuation_Source": "Uncomped",
    })
    db.save_inventory_df(pd.DataFrame([inv_row]))

    # Seed an initial non-zero skew_deg in manual_geometry
    seed_geom = vg.update_card_grading_geometry(
        target_type="inventory",
        sku=inv_sku,
        payload={"side": "Front", "skew_deg": 3.0},
    )
    assert seed_geom["success"] is True
    assert seed_geom["diagnostics"]["centering"]["front"]["skew_deg"] == 3.0

    # Call POST /api/grading/micro-rotate-image with explicit outer + inner rects
    st_inv, res_inv = _make_fake_post(
        hub,
        "/api/grading/micro-rotate-image",
        {
            "targetType": "inventory",
            "sku": inv_sku,
            "side": "Front",
            "angle_deg": 3.0,
            "outer_card_rect": [0.09, 0.07, 0.82, 0.86],
            "inner_design_rect": [0.15, 0.12, 0.70, 0.76],
        },
    )
    assert st_inv == 200, res_inv
    assert res_inv["success"] is True
    assert res_inv["sku"] == inv_sku
    assert res_inv["side"] == "Front"
    assert res_inv["angleDeg"] == pytest.approx(3.0, abs=1e-3)
    assert isinstance(res_inv["imageCacheBust"], int) and res_inv["imageCacheBust"] > 0
    assert "gradesBefore" in res_inv and "gradesAfter" in res_inv
    assert res_inv["diagnostics"]["centering"]["front"]["skew_deg"] == 0.0
    assert res_inv["diagnostics"]["overrides"]["manual_geometry"]["front"]["skew_deg"] == 0.0
    assert res_inv["diagnostics"]["overrides"]["manual_geometry"]["front"]["outer_card_rect"] == [0.09, 0.07, 0.82, 0.86]
    assert res_inv["diagnostics"]["overrides"]["manual_geometry"]["front"]["inner_frame_rect"] == [0.15, 0.12, 0.70, 0.76]
    assert isinstance(res_inv.get("rows"), list) and len(res_inv["rows"]) == 1

    # Verify PNG file on disk was updated losslessly with zero black corners
    assert inv_front_path.read_bytes() != orig_inv_bytes
    with Image.open(inv_front_path) as reloaded_inv:
        assert reloaded_inv.format == "PNG"
        arr_inv = np.asarray(reloaded_inv.convert("RGB"))
        assert int(arr_inv[:12, :12].min()) > 180

    # ---- 2. BATCH TARGET (.jpg + batch_geometry_manifest.json) ----
    b_sku = "2000101"
    b_front = "Batch_Card_2000101_F.jpg"
    b_back = "Batch_Card_2000101_B.jpg"
    b_front_path = batch_dir / b_front
    b_back_path = batch_dir / b_back

    skewed_b_front = _make_card_on_bed(w=520, h=728, bg_rgb=(236, 238, 240), margin=48, pre_skew_cw_deg=2.5)
    level_b_back = _make_card_on_bed(w=520, h=728, bg_rgb=(236, 238, 240), margin=48, pre_skew_cw_deg=0.0)
    skewed_b_front.save(b_front_path, format="JPEG", quality=96, subsampling=0)
    level_b_back.save(b_back_path, format="JPEG", quality=96, subsampling=0)
    orig_b_bytes = b_front_path.read_bytes()

    b_row = {col: "" for col in cfg.BATCH_MANIFEST_COLUMNS}
    b_row.update({
        "Scan_Order": "1",
        "SKU": b_sku,
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Set": "Test Micro Set",
        "Subset_Parallel": "Base",
        "Card_Number": "#2",
        "Player": "Batch Player",
        "Front_File": b_front,
        "Back_File": b_back,
        "Source_Batch": batch_name,
        "Raw_Price": "",
        "Valuation_Source": "Uncomped",
    })
    pd.DataFrame([b_row]).to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    bm_path = batch_dir / "batch_geometry_manifest.json"
    bm_path.write_text(
        json.dumps(
            {
                b_sku: {
                    "schema_version": 1,
                    "sku": b_sku,
                    "batch_name": batch_name,
                    "front": {
                        "skew_deg": 2.5,
                        "residual_skew_deg": 2.5,
                        "deskew_applied": False,
                        "image_size": [520, 728],
                        "outer_card_rect": [0.09, 0.07, 0.82, 0.86],
                    },
                    "back": {
                        "skew_deg": 0.0,
                        "image_size": [520, 728],
                    },
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    st_b, res_b = _make_fake_post(
        hub,
        "/api/grading/micro-rotate-image",
        {
            "targetType": "batch",
            "batchName": batch_name,
            "sku": b_sku,
            "side": "Front",
            "angle_deg": -2.5,
        },
    )
    assert st_b == 200, res_b
    assert res_b["success"] is True
    assert res_b["sku"] == b_sku
    assert res_b["angleDeg"] == pytest.approx(-2.5, abs=1e-3)
    assert isinstance(res_b["imageCacheBust"], int) and res_b["imageCacheBust"] > 0
    assert res_b["diagnostics"]["centering"]["front"]["skew_deg"] == 0.0
    assert res_b["diagnostics"]["overrides"]["manual_geometry"]["front"]["skew_deg"] == 0.0
    assert isinstance(res_b.get("cards"), list) and len(res_b["cards"]) == 1

    # Verify batch_geometry_manifest.json skew_deg reset to 0.0 on disk
    updated_bm = json.loads(bm_path.read_text(encoding="utf-8"))
    assert updated_bm[b_sku]["front"]["skew_deg"] == 0.0
    assert updated_bm[b_sku]["front"]["residual_skew_deg"] == 0.0
    assert updated_bm[b_sku]["front"]["deskew_applied"] is True

    # Verify JPEG updated on disk with zero black corners
    assert b_front_path.read_bytes() != orig_b_bytes
    with Image.open(b_front_path) as reloaded_b:
        assert reloaded_b.format == "JPEG"
        arr_b = np.asarray(reloaded_b.convert("RGB"))
        assert int(arr_b[:12, :12].min()) > 180

    # ---- 3. VALIDATION ERROR WHEN MISSING angle_deg ----
    st_err, res_err = _make_fake_post(
        hub,
        "/api/grading/micro-rotate-image",
        {"targetType": "inventory", "sku": inv_sku, "side": "Front"},
    )
    assert st_err == 400
    assert res_err["success"] is False
