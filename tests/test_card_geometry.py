from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image

from Core.card_geometry import (
    CardQuadResult,
    compute_hybrid_edge_map,
    detect_card_quad_hybrid,
    load_card_geometry_config,
    order_quad_corners,
    predict_card_quad_obb,
    warp_card_to_canonical,
)
from Core.obb_dataset_tools import export_obb_prelabels


def _make_card_scene(
    img_wh: tuple[int, int] = (720, 960),
    card_rect: tuple[int, int, int, int] = (160, 140, 560, 700),
    bg_rgb: tuple[int, int, int] = (14, 14, 16),
    border_rgb: tuple[int, int, int] = (235, 235, 238),
    inner_rgb: tuple[int, int, int] = (45, 95, 175),
    angle_deg: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Build a synthetic card scene and return (rgb_uint8, gt_corners_4x2)."""
    w, h = img_wh
    x1, y1, x2, y2 = card_rect
    img = np.full((h, w, 3), bg_rgb, dtype=np.uint8)
    cv2.rectangle(img, (x1, y1), (x2, y2), border_rgb, -1)
    bw = max(14, int(round((x2 - x1) * 0.09)))
    bh = max(16, int(round((y2 - y1) * 0.09)))
    cv2.rectangle(img, (x1 + bw, y1 + bh), (x2 - bw, y2 - bh), inner_rgb, -1)

    gt = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float32)
    if abs(angle_deg) > 1e-3:
        cx, cy = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        mat = cv2.getRotationMatrix2D((cx, cy), angle_deg, 1.0)
        img = cv2.warpAffine(img, mat, (w, h), flags=cv2.INTER_LINEAR, borderValue=bg_rgb)
        ones = np.ones((4, 1), dtype=np.float32)
        gt = order_quad_corners((np.hstack([gt, ones]) @ mat.T).astype(np.float32))
    return img, gt


def test_config_loaded_and_contains_required_keys():
    cfg = load_card_geometry_config()
    required = {
        "aspect_ratio_wh",
        "aspect_ratio_hw",
        "canonical_size_wh",
        "clahe_clip_limit",
        "clahe_tile_grid_size",
        "l_edge_weight",
        "sat_edge_weight",
        "chroma_edge_weight",
        "canny_low",
        "canny_high",
        "snap_band_ratio",
        "min_quad_area_ratio",
        "max_quad_area_ratio",
        "obb_default_model_filename",
        "obb_input_size",
        "obb_conf_threshold",
    }
    assert required.issubset(cfg.keys())
    assert abs(cfg["aspect_ratio_wh"] - 5.0 / 7.0) < 1e-4
    assert abs(cfg["aspect_ratio_hw"] - 1.4) < 1e-4
    assert cfg["canonical_size_wh"] == [560, 784]


def test_order_quad_corners_permutations_and_rotated_quad():
    expected = np.array([[100.0, 80.0], [420.0, 120.0], [370.0, 560.0], [50.0, 520.0]], dtype=np.float32)
    for perm in ([2, 0, 3, 1], [3, 2, 1, 0], [1, 3, 0, 2]):
        out = order_quad_corners(expected[perm])
        assert out.dtype == np.float32
        assert out.shape == (4, 2)
        np.testing.assert_allclose(out, expected, atol=1e-4)


def test_compute_hybrid_edge_map_detects_isoluminant_color_border():
    # Match grayscale luminance between background and border while differing strongly in saturation/chroma
    bg_gray = (128, 128, 128)
    # RGB (218, 92, 48) has approx luminance ~ 0.299*218 + 0.587*92 + 0.114*48 = 124.7 ~ 128
    isoluminant_orange = (218, 92, 48)
    img, _ = _make_card_scene(
        img_wh=(500, 680),
        card_rect=(100, 90, 400, 510),
        bg_rgb=bg_gray,
        border_rgb=isoluminant_orange,
        inner_rgb=(128, 128, 128),
    )
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)
    gray_grad = np.hypot(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    hybrid = compute_hybrid_edge_map(img)

    assert hybrid.shape == img.shape[:2]
    assert hybrid.dtype == np.float32
    assert 0.0 <= float(hybrid.min()) and float(hybrid.max()) <= 1.0

    # Along top border edge y=90, x=150..350: grayscale gradient is minimal, hybrid map is strong
    top_gray_grad = float(np.mean(gray_grad[88:93, 150:350]))
    top_hybrid_edge = float(np.max(hybrid[88:93, 150:350]))
    assert top_gray_grad < 25.0
    assert top_hybrid_edge > 0.55


def test_detect_card_quad_hybrid_4edge_axis_aligned_rotated_and_landscape():
    # Axis-aligned portrait card (5:7 -> 350 x 490)
    img_aa, gt_aa = _make_card_scene(img_wh=(640, 820), card_rect=(145, 165, 495, 655))
    res_aa = detect_card_quad_hybrid(Image.fromarray(img_aa))
    assert isinstance(res_aa, CardQuadResult)
    assert res_aa.method == "hybrid_4edge"
    assert res_aa.snapped_edge is None
    assert res_aa.is_landscape is False
    assert res_aa.confidence > 0.55
    assert np.max(np.abs(res_aa.corners - gt_aa)) <= 4.0

    # Rotated 12 deg portrait card
    img_rot, gt_rot = _make_card_scene(img_wh=(720, 900), card_rect=(185, 205, 535, 695), angle_deg=-12.0)
    res_rot = detect_card_quad_hybrid(img_rot)
    assert res_rot.method == "hybrid_4edge"
    assert np.max(np.abs(res_rot.corners - gt_rot)) <= 7.0

    # Landscape card (7:5 -> 490 x 350)
    img_land, gt_land = _make_card_scene(img_wh=(760, 600), card_rect=(135, 125, 625, 475))
    res_land = detect_card_quad_hybrid(img_land)
    assert res_land.method == "hybrid_4edge"
    assert res_land.is_landscape is True
    assert np.max(np.abs(res_land.corners - gt_land)) <= 4.0


def test_detect_card_quad_hybrid_3edge_snap_missing_bottom_and_right():
    # Card 300 x 420 (exact 5:7) on black mat; bottom portion fades smoothly to exact mat color
    w, h = 600, 800
    x1, y1, x2, y2 = 150, 120, 450, 540
    bg = (10, 10, 10)
    fg = (220, 220, 220)
    img = np.full((h, w, 3), bg, dtype=np.uint8)
    for y in range(y1, y2):
        # Smooth cosine shadow fade to exact mat color so bottom edge vanishes cleanly
        t = (y - y1) / float(y2 - y1)
        alpha = 1.0 if t < 0.55 else 0.5 * (1.0 + math.cos(math.pi * min(1.0, (t - 0.55) / 0.40)))
        col = tuple(int(round(bg[i] + alpha * (fg[i] - bg[i]))) for i in range(3))
        img[y, x1:x2] = col

    res_bot = detect_card_quad_hybrid(img)
    assert res_bot.method == "hybrid_3edge_snap"
    assert res_bot.snapped_edge == "bottom"
    assert res_bot.is_landscape is False
    # True bottom y2 = 120 + 300 * 7/5 = 540
    pred_bot_y = 0.5 * (float(res_bot.corners[2, 1]) + float(res_bot.corners[3, 1]))
    assert abs(pred_bot_y - float(y2)) <= 6.0

    # Faint peak inside +/- snap_band_ratio (6.5% of 420 = +/-27 px): place faint 8-level edge at y=554 (+14 px)
    img_faint = img.copy()
    img_faint[554:558, x1:x2] = (18, 18, 18)
    res_faint = detect_card_quad_hybrid(img_faint)
    assert res_faint.method == "hybrid_3edge_snap"
    assert res_faint.snapped_edge == "bottom"
    pred_faint_y = 0.5 * (float(res_faint.corners[2, 1]) + float(res_faint.corners[3, 1]))
    assert abs(pred_faint_y - 554.0) <= 6.0

    # Dark-bottom-border card with strong inner artwork box must NOT lock onto inner box
    img_inner = np.full((h, w, 3), (12, 12, 12), dtype=np.uint8)
    cv2.line(img_inner, (x1, y1), (x2, y1), (200, 200, 200), 3)
    cv2.line(img_inner, (x1, y1), (x1, y2 - 60), (200, 200, 200), 3)
    cv2.line(img_inner, (x2, y1), (x2, y2 - 60), (200, 200, 200), 3)
    cv2.rectangle(img_inner, (x1 + 25, y1 + 30), (x2 - 25, y2 - 40), (40, 80, 140), -1)
    res_inner = detect_card_quad_hybrid(img_inner)
    assert res_inner.method == "hybrid_3edge_snap"
    assert res_inner.snapped_edge == "bottom"
    pred_inner_y = 0.5 * (float(res_inner.corners[2, 1]) + float(res_inner.corners[3, 1]))
    assert abs(pred_inner_y - float(y2)) <= 6.0

    # Missing right edge: 3 strong edges (top, left, bottom), right side fades smoothly to mat color
    img_r = np.full((h, w, 3), bg, dtype=np.uint8)
    for x in range(x1, x2):
        t = (x - x1) / float(x2 - x1)
        alpha = 1.0 if t < 0.55 else 0.5 * (1.0 + math.cos(math.pi * min(1.0, (t - 0.55) / 0.40)))
        col = tuple(int(round(bg[i] + alpha * (fg[i] - bg[i]))) for i in range(3))
        img_r[y1:y2, x] = col

    res_right = detect_card_quad_hybrid(img_r)
    assert res_right.method == "hybrid_3edge_snap"
    assert res_right.snapped_edge == "right"
    pred_right_x = 0.5 * (float(res_right.corners[1, 0]) + float(res_right.corners[2, 0]))
    assert abs(pred_right_x - float(x2)) <= 6.0


def test_detect_card_quad_hybrid_blank_image_fallback():
    blank = np.full((400, 300, 3), 24, dtype=np.uint8)
    res = detect_card_quad_hybrid(blank)
    assert res.method == "full_image_fallback"
    assert res.confidence < 0.2


def test_warp_card_to_canonical_fixed_and_natural_in_memory(tmp_path):
    img, gt = _make_card_scene(img_wh=(720, 900), card_rect=(185, 205, 535, 695), angle_deg=-10.0)
    res = detect_card_quad_hybrid(img)

    # Canonical fixed output (560, 784) -> (784, 560, 3)
    warped_std = warp_card_to_canonical(img, res, out_size=(560, 784))
    assert warped_std.shape == (784, 560, 3)
    assert warped_std.dtype == np.uint8
    # Corner pixels of warped card should be light border, center should be inner blue
    assert float(np.mean(warped_std[12, 12])) > 180.0
    assert float(warped_std[392, 280, 2]) > float(warped_std[392, 280, 0]) + 50.0

    # Natural scale output (out_size=None) preserves original ~350x490 size
    warped_nat = warp_card_to_canonical(img, gt, out_size=None)
    assert warped_nat.dtype == np.uint8
    assert abs(warped_nat.shape[1] - 350) <= 3
    assert abs(warped_nat.shape[0] - 490) <= 3

    # Tiny quad clamps to >= 32px
    tiny_quad = np.array([[10.0, 10.0], [20.0, 10.0], [20.0, 22.0], [10.0, 22.0]], dtype=np.float32)
    warped_tiny = warp_card_to_canonical(img, tiny_quad, out_size=None)
    assert warped_tiny.shape[0] >= 32 and warped_tiny.shape[1] >= 32

    # Purely in-memory: tmp_path stays empty
    assert list(tmp_path.iterdir()) == []


def test_predict_card_quad_obb_missing_weights_and_mocked_onnx(tmp_path, monkeypatch):
    img, _ = _make_card_scene(img_wh=(640, 800), card_rect=(140, 120, 500, 624))

    # Missing ONNX model -> clean fallback to hybrid detector
    fb = predict_card_quad_obb(img, model_path=tmp_path / "missing_obb.onnx")
    assert fb.method == "hybrid_4edge"

    # Mocked ONNX model supporting [1, N, 6] (cx, cy, w, h, conf, angle_rad) and DmlExecutionProvider preference
    dummy_model = tmp_path / "yolo26n_card_obb.onnx"
    dummy_model.write_bytes(b"mock-onnx")

    recorded_providers: list[list[str]] = []

    class _FakeSession:
        def __init__(self, path, sess_options=None, providers=None):
            recorded_providers.append(list(providers or []))

        def get_inputs(self):
            return [SimpleNamespace(name="images")]

        def get_outputs(self):
            return [SimpleNamespace(name="output0")]

        def run(self, out_names, feeds):
            # In 640x640 letterbox for 640x800: scale = 640/800 = 0.8, new_w = 512, pad_x = 64, pad_y = 0
            # Card [140..500, 120..624] -> cx=320, cy=372, w=360, h=504 -> letterboxed cx=320, cy=297.6, w=288, h=403.2
            det = np.array([[[320.0, 297.6, 288.0, 403.2, 0.92, 0.0]]], dtype=np.float32)
            return [det]

    import onnxruntime as ort

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setattr(ort, "InferenceSession", _FakeSession)

    obb = predict_card_quad_obb(img, model_path=dummy_model)
    assert obb.method == "obb_onnx"
    assert abs(obb.confidence - 0.92) < 1e-4
    assert recorded_providers[0] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert "CUDAExecutionProvider" not in recorded_providers[0]
    gt = np.array([[140, 120], [500, 120], [500, 624], [140, 624]], dtype=np.float32)
    assert np.max(np.abs(obb.corners - gt)) <= 3.0

    # Also verify [1, 9, N] transposed 8-coord OBB output format
    class _FakeSession8Coord(_FakeSession):
        def run(self, out_names, feeds):
            pts_lb = np.array(
                [
                    [64.0 + 140.0 * 0.8],
                    [120.0 * 0.8],
                    [64.0 + 500.0 * 0.8],
                    [120.0 * 0.8],
                    [64.0 + 500.0 * 0.8],
                    [624.0 * 0.8],
                    [64.0 + 140.0 * 0.8],
                    [624.0 * 0.8],
                    [0.88],
                ],
                dtype=np.float32,
            )  # (9, 1)
            return [pts_lb[None, ...]]  # [1, 9, 1]

    monkeypatch.setattr(ort, "InferenceSession", _FakeSession8Coord)
    obb8 = predict_card_quad_obb(img, model_path=dummy_model)
    assert obb8.method == "obb_onnx"
    assert abs(obb8.confidence - 0.88) < 1e-4
    assert np.max(np.abs(obb8.corners - gt)) <= 3.0


def test_export_obb_prelabels_writes_labels_images_and_yaml(tmp_path):
    scan_dir = tmp_path / "scans"
    out_dir = tmp_path / "obb_dataset"
    scan_dir.mkdir(parents=True)

    for idx, angle in enumerate((0.0, 5.0, -7.0)):
        img, _ = _make_card_scene(img_wh=(500, 700), card_rect=(100, 105, 400, 525), angle_deg=angle)
        ext = ".png" if idx == 0 else ".jpg"
        Image.fromarray(img).save(scan_dir / f"card_{idx}{ext}")

    summary = export_obb_prelabels(
        scan_dir=scan_dir,
        out_dir=out_dir,
        max_images=2,
        class_id=0,
        class_name="card",
        copy_images=True,
    )

    assert summary["total_scanned"] == 2
    assert summary["labeled_count"] == 2
    assert summary["copied_images_count"] == 2
    assert (out_dir / "dataset.yaml").exists()
    yaml_txt = (out_dir / "dataset.yaml").read_text(encoding="utf-8")
    assert "0: card" in yaml_txt

    lbls = sorted((out_dir / "labels").glob("*.txt"))
    imgs = sorted((out_dir / "images").iterdir())
    assert len(lbls) == 2
    assert len(imgs) == 2

    for lbl in lbls:
        parts = lbl.read_text(encoding="utf-8").strip().split()
        assert len(parts) == 9
        assert parts[0] == "0"
        coords = [float(v) for v in parts[1:]]
        assert all(0.0 <= v <= 1.0 for v in coords)
