from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
from PIL import Image, ImageOps

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "card_geometry_config.json"

_DEFAULT_CFG: dict[str, Any] = {
    "aspect_ratio_wh": 0.7142857,
    "aspect_ratio_hw": 1.4,
    "canonical_size_wh": [560, 784],
    "clahe_clip_limit": 2.5,
    "clahe_tile_grid_size": [8, 8],
    "l_edge_weight": 0.55,
    "sat_edge_weight": 0.45,
    "chroma_edge_weight": 0.25,
    "canny_low": 35,
    "canny_high": 110,
    "snap_band_ratio": 0.065,
    "min_quad_area_ratio": 0.12,
    "max_quad_area_ratio": 0.995,
    "obb_default_model_filename": "yolo26n_card_obb.onnx",
    "obb_input_size": [640, 640],
    "obb_conf_threshold": 0.35,
    "work_max_dim": 640,
    "min_natural_dim": 32,
    "l_grad_norm_floor": 28.0,
    "s_grad_norm_floor": 22.0,
    "c_grad_norm_floor": 16.0,
    "single_channel_boost": 0.75,
    "seed_edge_threshold": 0.22,
    "min_component_pixels": 12,
    "edge_search_margin_ratio": 0.03,
    "edge_search_depth_ratio": 0.22,
    "line_band_px": 4,
    "strong_edge_threshold": 0.28,
    "weak_edge_threshold": 0.16,
    "edge_pixel_active_threshold": 0.18,
    "snap_peak_ratio_threshold": 1.15,
    "snap_min_peak_strength": 0.045,
    "snap_min_peak_delta": 0.02,
    "aspect_ratio_tolerance": 0.24,
    "landscape_ratio_threshold": 1.08,
    "outer_corner_span_margin": 0.08,
    "hough_angle_max_deg": 40.0,
    "axis_snap_angle_deg": 1.5,
}


@dataclass
class CardQuadResult:
    """Detected 4-corner card quadrilateral and diagnostic geometry metadata."""

    corners: np.ndarray
    confidence: float
    method: str
    edge_strengths: tuple[float, float, float, float]
    snapped_edge: Optional[str] = None
    is_landscape: bool = False


def load_card_geometry_config(config_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Load card geometry thresholds and ratios from JSON config."""
    cfg = dict(_DEFAULT_CFG)
    target = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    if target.exists():
        with target.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            cfg.update(loaded)
    return cfg


def _to_rgb_uint8(img: Image.Image | np.ndarray) -> np.ndarray:
    """Convert PIL Image or numpy array purely in memory to contiguous RGB uint8."""
    if isinstance(img, Image.Image):
        return np.ascontiguousarray(img.convert("RGB"), dtype=np.uint8)
    arr = np.asarray(img)
    if arr.size == 0:
        return np.zeros((0, 0, 3), dtype=np.uint8)
    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    elif arr.ndim == 3 and arr.shape[2] > 4:
        arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.floating):
            max_v = float(np.max(arr)) if arr.size else 0.0
            if max_v <= 1.0 + 1e-5:
                arr = arr * 255.0
        arr = np.clip(arr, 0.0, 255.0).astype(np.uint8)
    return np.ascontiguousarray(arr, dtype=np.uint8)


def order_quad_corners(pts: np.ndarray) -> np.ndarray:
    """Order 4 (x, y) corner points clockwise as [TL, TR, BR, BL] float32."""
    arr = np.asarray(pts, dtype=np.float32).reshape(4, 2)
    cx, cy = float(np.mean(arr[:, 0])), float(np.mean(arr[:, 1]))
    angles = np.arctan2(arr[:, 1] - cy, arr[:, 0] - cx)
    cw_order = np.argsort(angles)
    ordered = arr[cw_order]
    tl_idx = int(np.argmin(ordered[:, 0] + ordered[:, 1]))
    ordered = np.roll(ordered, -tl_idx, axis=0)
    # Ensure clockwise orientation in image coords (positive signed shoelace area)
    x = ordered[:, 0]
    y = ordered[:, 1]
    signed_area = 0.5 * float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))
    if signed_area < 0.0:
        ordered = np.array([ordered[0], ordered[3], ordered[2], ordered[1]], dtype=np.float32)
    return np.ascontiguousarray(ordered, dtype=np.float32)


def _quad_area(corners: np.ndarray) -> float:
    x = corners[:, 0]
    y = corners[:, 1]
    return abs(0.5 * float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y)))


def _compute_channel_gradients(
    rgb: np.ndarray, cfg: dict[str, Any]
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return CLAHE L*, directional Sobel gradients (gx, gy), and combined hybrid maps."""
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)

    clip_limit = float(cfg.get("clahe_clip_limit", 2.5))
    tile_sz = tuple(int(v) for v in cfg.get("clahe_tile_grid_size", [8, 8]))
    clahe = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=tile_sz)
    l_clahe = clahe.apply(lab[:, :, 0])
    s_chan = hsv[:, :, 1]

    a_c = lab[:, :, 1].astype(np.float32) - 128.0
    b_c = lab[:, :, 2].astype(np.float32) - 128.0
    chroma = np.sqrt(a_c * a_c + b_c * b_c)

    def _sobel_xy(ch: np.ndarray, floor_key: str, default_floor: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        ch_f = ch.astype(np.float32)
        gx = cv2.Sobel(ch_f, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(ch_f, cv2.CV_32F, 0, 1, ksize=3)
        mag = np.hypot(gx, gy)
        p995 = float(np.percentile(mag, 99.5)) if mag.size else 0.0
        max_m = float(np.max(mag)) if mag.size else 0.0
        denom = max(max_m * 0.45, p995, float(cfg.get(floor_key, default_floor)))
        inv_d = 1.0 / denom
        return (
            np.clip(np.abs(gx) * inv_d, 0.0, 1.0),
            np.clip(np.abs(gy) * inv_d, 0.0, 1.0),
            np.clip(mag * inv_d, 0.0, 1.0),
        )

    lx, ly, lm = _sobel_xy(l_clahe, "l_grad_norm_floor", 28.0)
    sx, sy, sm = _sobel_xy(s_chan, "s_grad_norm_floor", 22.0)
    cx, cy, cm = _sobel_xy(chroma, "c_grad_norm_floor", 16.0)

    wl = float(cfg.get("l_edge_weight", 0.55))
    ws = float(cfg.get("sat_edge_weight", 0.45))
    wc = float(cfg.get("chroma_edge_weight", 0.25))
    boost = float(cfg.get("single_channel_boost", 0.75))

    def _fuse(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> np.ndarray:
        weighted = np.clip(wl * a + ws * b + wc * c, 0.0, 1.0)
        peak = boost * np.maximum(a, np.maximum(b, c))
        return np.clip(np.maximum(weighted, peak), 0.0, 1.0).astype(np.float32)

    edge_x = _fuse(lx, sx, cx)
    edge_y = _fuse(ly, sy, cy)
    edge_mag = _fuse(lm, sm, cm)
    return l_clahe, edge_mag, edge_x, edge_y, lm, sm, cm


def compute_hybrid_edge_map(rgb: np.ndarray, cfg: Optional[dict[str, Any]] = None) -> np.ndarray:
    """
    Combine CLAHE(L*) Sobel gradient, HSV Saturation gradient, and Lab chroma gradient
    into a normalized float32 [0.0, 1.0] edge response map.
    """
    conf = cfg if cfg is not None else load_card_geometry_config()
    rgb_u8 = _to_rgb_uint8(rgb)
    if rgb_u8.size == 0 or rgb_u8.shape[0] < 3 or rgb_u8.shape[1] < 3:
        return np.zeros(rgb_u8.shape[:2], dtype=np.float32)
    _, edge_mag, _, _, _, _, _ = _compute_channel_gradients(rgb_u8, conf)
    return edge_mag


def _estimate_dominant_tilt_deg(
    rgb: np.ndarray,
    edge_map: np.ndarray,
    cfg: dict[str, Any],
) -> float:
    """Estimate card tilt angle in [-45, +45) degrees via gradient orientation histogram."""
    seed_thr = float(cfg.get("seed_edge_threshold", 0.22))
    mask = edge_map >= seed_thr
    if int(np.count_nonzero(mask)) < 24:
        return 0.0

    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    clahe = cv2.createCLAHE(
        clipLimit=float(cfg.get("clahe_clip_limit", 2.5)),
        tileGridSize=tuple(int(v) for v in cfg.get("clahe_tile_grid_size", [8, 8])),
    )
    l_f = clahe.apply(lab[:, :, 0]).astype(np.float32)
    s_f = hsv[:, :, 1].astype(np.float32)
    a_c = lab[:, :, 1].astype(np.float32) - 128.0
    b_c = lab[:, :, 2].astype(np.float32) - 128.0
    c_f = np.sqrt(a_c * a_c + b_c * b_c)

    gx_l = cv2.Sobel(l_f, cv2.CV_32F, 1, 0, ksize=3)
    gy_l = cv2.Sobel(l_f, cv2.CV_32F, 0, 1, ksize=3)
    gx_s = cv2.Sobel(s_f, cv2.CV_32F, 1, 0, ksize=3)
    gy_s = cv2.Sobel(s_f, cv2.CV_32F, 0, 1, ksize=3)
    gx_c = cv2.Sobel(c_f, cv2.CV_32F, 1, 0, ksize=3)
    gy_c = cv2.Sobel(c_f, cv2.CV_32F, 0, 1, ksize=3)

    # Pick dominant local gradient vector per pixel to preserve sign
    mag_l = np.hypot(gx_l, gy_l)
    mag_s = np.hypot(gx_s, gy_s) * 1.2
    mag_c = np.hypot(gx_c, gy_c) * 1.4
    use_s = mag_s > mag_l
    gx = np.where(use_s, gx_s, gx_l)
    gy = np.where(use_s, gy_s, gy_l)
    best_m = np.maximum(mag_l, mag_s)
    use_c = mag_c > best_m
    gx = np.where(use_c, gx_c, gx)
    gy = np.where(use_c, gy_c, gy)

    sel_gx = gx[mask]
    sel_gy = gy[mask]
    sel_w = edge_map[mask]

    angles = np.degrees(np.arctan2(sel_gy, sel_gx))
    mod90 = ((angles + 45.0) % 90.0) - 45.0  # [-45, 45)
    hist, _ = np.histogram(mod90, bins=90, range=(-45.0, 45.0), weights=sel_w)
    # Circular 3-tap smoothing
    smooth = 0.25 * np.roll(hist, 1) + 0.50 * hist + 0.25 * np.roll(hist, -1)
    peak_idx = int(np.argmax(smooth))
    alpha_deg = -44.5 + float(peak_idx)
    max_deg = float(cfg.get("hough_angle_max_deg", 40.0))
    if abs(alpha_deg) <= float(cfg.get("axis_snap_angle_deg", 1.5)) or abs(alpha_deg) > max_deg:
        return 0.0
    return alpha_deg


def _rotate_frame(
    rgb: np.ndarray, alpha_deg: float
) -> tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
    """Rotate rgb by +alpha_deg to make card edges axis-aligned; return (rot_rgb, valid_mask, M_inv)."""
    h, w = rgb.shape[:2]
    if abs(alpha_deg) <= 1e-3:
        return rgb, np.ones((h, w), dtype=bool), None
    cx, cy = w * 0.5, h * 0.5
    mat = cv2.getRotationMatrix2D((cx, cy), alpha_deg, 1.0)
    cos_a = abs(float(mat[0, 0]))
    sin_a = abs(float(mat[0, 1]))
    rw = max(w, int(math.ceil(w * cos_a + h * sin_a)))
    rh = max(h, int(math.ceil(w * sin_a + h * cos_a)))
    mat[0, 2] += (rw * 0.5) - cx
    mat[1, 2] += (rh * 0.5) - cy
    rot_rgb = cv2.warpAffine(rgb, mat, (rw, rh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    valid_u8 = cv2.warpAffine(
        np.full((h, w), 255, dtype=np.uint8),
        mat,
        (rw, rh),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    valid_eroded = cv2.erode(valid_u8, np.ones((5, 5), dtype=np.uint8), iterations=1) > 0
    m_inv = cv2.invertAffineTransform(mat)
    return rot_rgb, valid_eroded, m_inv


def _filter_seed_components(edge_map: np.ndarray, valid_mask: np.ndarray, cfg: dict[str, Any]) -> np.ndarray:
    """Keep active edge pixels belonging to non-trivial connected components."""
    thr = float(cfg.get("seed_edge_threshold", 0.22))
    min_px = int(cfg.get("min_component_pixels", 12))
    binary = ((edge_map >= thr) & valid_mask).astype(np.uint8)
    n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    keep = np.zeros_like(binary, dtype=bool)
    for lbl in range(1, n_labels):
        if int(stats[lbl, cv2.CC_STAT_AREA]) >= min_px:
            keep |= labels == lbl
    return keep


def _measure_segment_strength(
    dir_edge: np.ndarray,
    is_horizontal: bool,
    coord: float,
    span_start: int,
    span_end: int,
    cfg: dict[str, Any],
) -> tuple[float, float]:
    """
    Measure edge strength in [0, 1] and outer-corner continuity along a candidate card edge.
    Penalizes inner artwork borders that do not reach the outer card corners.
    """
    h, w = dir_edge.shape[:2]
    band = max(1, int(cfg.get("line_band_px", 4)))
    active_thr = float(cfg.get("edge_pixel_active_threshold", 0.18))
    corner_margin = float(cfg.get("outer_corner_span_margin", 0.08))

    span_len = max(8, span_end - span_start)
    s0 = max(0, span_start + int(round(0.015 * span_len)))
    s1 = min(w if is_horizontal else h, span_end - int(round(0.015 * span_len)))
    if s1 <= s0 + 4:
        return 0.0, 0.0

    c_int = int(round(coord))
    if is_horizontal:
        r0 = max(0, c_int - band)
        r1 = min(h, c_int + band + 1)
        if r1 <= r0:
            return 0.0, 0.0
        strip = np.max(dir_edge[r0:r1, s0:s1], axis=0)
    else:
        c0 = max(0, c_int - band)
        c1 = min(w, c_int + band + 1)
        if c1 <= c0:
            return 0.0, 0.0
        strip = np.max(dir_edge[s0:s1, c0:c1], axis=1)

    if strip.size < 6:
        return 0.0, 0.0

    mean_mag = float(np.mean(strip))
    coverage = float(np.mean(strip >= active_thr))
    n_s = strip.size
    end_w = max(2, int(round(n_s * 0.05)))
    left_end = float(np.mean(strip[:end_w]))
    right_end = float(np.mean(strip[-end_w:]))
    outer_end_max = max(left_end, right_end)

    raw_strength = float(np.clip(0.58 * mean_mag + 0.42 * coverage, 0.0, 1.0))
    # Inner artwork frame edges stop short of BOTH outer card border corners
    if outer_end_max < 0.08 and mean_mag > 0.12:
        raw_strength *= 0.25
    return raw_strength, outer_end_max


def _pick_outer_edge_coord(
    dir_edge: np.ndarray,
    is_horizontal: bool,
    search_lo: int,
    search_hi: int,
    span_lo: int,
    span_hi: int,
    from_low_side: bool,
    cfg: dict[str, Any],
) -> tuple[int, float]:
    """
    Search [search_lo, search_hi) for the outermost strong edge line along the orthogonal span.
    Returns (best_coord, strength).
    """
    h, w = dir_edge.shape[:2]
    limit = h if is_horizontal else w
    lo = max(0, min(limit - 1, search_lo))
    hi = max(lo + 1, min(limit, search_hi))
    span_len = max(8, span_hi - span_lo)
    s0 = max(0, span_lo + int(round(0.05 * span_len)))
    s1 = min(w if is_horizontal else h, span_hi - int(round(0.05 * span_len)))
    if s1 <= s0 + 4:
        return (lo + hi) // 2, 0.0

    if is_horizontal:
        sub = dir_edge[lo:hi, s0:s1]
        profile = 0.65 * np.mean(sub, axis=1) + 0.35 * np.mean(sub >= 0.18, axis=1)
    else:
        sub = dir_edge[s0:s1, lo:hi]
        profile = 0.65 * np.mean(sub, axis=0) + 0.35 * np.mean(sub >= 0.18, axis=0)

    if profile.size == 0:
        return (lo + hi) // 2, 0.0

    peak_val = float(np.max(profile))
    if peak_val < 0.08:
        best_rel = int(np.argmax(profile))
        coord = lo + best_rel
        strength, _ = _measure_segment_strength(dir_edge, is_horizontal, coord, span_lo, span_hi, cfg)
        return coord, strength

    # Prefer the outermost candidate peak that achieves >= 70% of the local max
    outer_thresh = max(0.18, 0.70 * peak_val)
    indices = np.arange(profile.size)
    if not from_low_side:
        indices = indices[::-1]

    chosen_rel: Optional[int] = None
    for idx in indices:
        if float(profile[idx]) >= outer_thresh:
            # Walk locally to the peak crest around this outermost crossing
            win_lo = max(0, idx - 3)
            win_hi = min(profile.size, idx + 4)
            chosen_rel = win_lo + int(np.argmax(profile[win_lo:win_hi]))
            break

    if chosen_rel is None:
        chosen_rel = int(np.argmax(profile))

    coord = lo + chosen_rel
    strength, _ = _measure_segment_strength(dir_edge, is_horizontal, coord, span_lo, span_hi, cfg)
    return coord, strength


def _fit_line_from_band(
    dir_edge: np.ndarray,
    is_horizontal: bool,
    coord: float,
    span_lo: int,
    span_hi: int,
    cfg: dict[str, Any],
) -> tuple[float, float, float]:
    """
    Fit an implicit 2D line (a*x + b*y + c = 0 with a^2 + b^2 = 1) to strong edge pixels
    in a +/-line_band_px strip around `coord`.
    """
    h, w = dir_edge.shape[:2]
    band = max(2, int(cfg.get("line_band_px", 4)))
    span_len = max(8, span_hi - span_lo)
    s0 = max(0, span_lo + int(round(0.05 * span_len)))
    s1 = min(w if is_horizontal else h, span_hi - int(round(0.05 * span_len)))
    c_int = int(round(coord))

    pts: list[tuple[float, float]] = []
    if is_horizontal:
        r0 = max(0, c_int - band)
        r1 = min(h, c_int + band + 1)
        if r1 > r0 and s1 > s0:
            sub = dir_edge[r0:r1, s0:s1]
            best_r = np.argmax(sub, axis=0)
            best_v = sub[best_r, np.arange(sub.shape[1])]
            valid = best_v >= 0.14
            if int(np.count_nonzero(valid)) >= 10:
                xs = (np.arange(s0, s1)[valid]).astype(np.float32)
                ys = (r0 + best_r[valid]).astype(np.float32)
                pts = list(zip(xs.tolist(), ys.tolist()))
    else:
        c0 = max(0, c_int - band)
        c1 = min(w, c_int + band + 1)
        if c1 > c0 and s1 > s0:
            sub = dir_edge[s0:s1, c0:c1]
            best_c = np.argmax(sub, axis=1)
            best_v = sub[np.arange(sub.shape[0]), best_c]
            valid = best_v >= 0.14
            if int(np.count_nonzero(valid)) >= 10:
                ys = (np.arange(s0, s1)[valid]).astype(np.float32)
                xs = (c0 + best_c[valid]).astype(np.float32)
                pts = list(zip(xs.tolist(), ys.tolist()))

    if len(pts) >= 10:
        pts_np = np.asarray(pts, dtype=np.float32).reshape(-1, 1, 2)
        vx, vy, x0, y0 = [float(v) for v in cv2.fitLine(pts_np, cv2.DIST_HUBER, 0, 0.01, 0.01).reshape(4)]
        # Guard against wildly skewed fits on partial segments
        if is_horizontal and abs(vx) > 0.7 and abs(vy / max(abs(vx), 1e-6)) < 0.25:
            a, b = -vy, vx
            norm = math.hypot(a, b) or 1.0
            a, b = a / norm, b / norm
            c = -(a * x0 + b * y0)
            return a, b, c
        if (not is_horizontal) and abs(vy) > 0.7 and abs(vx / max(abs(vy), 1e-6)) < 0.25:
            a, b = -vy, vx
            norm = math.hypot(a, b) or 1.0
            a, b = a / norm, b / norm
            c = -(a * x0 + b * y0)
            return a, b, c

    if is_horizontal:
        return 0.0, 1.0, -float(coord)
    return 1.0, 0.0, -float(coord)


def _intersect_lines(l1: tuple[float, float, float], l2: tuple[float, float, float]) -> Optional[tuple[float, float]]:
    a1, b1, c1 = l1
    a2, b2, c2 = l2
    det = a1 * b2 - a2 * b1
    if abs(det) < 1e-6:
        return None
    x = (b1 * c2 - b2 * c1) / det
    y = (c1 * a2 - c2 * a1) / det
    return float(x), float(y)


def _parallel_line_at_offset(
    opp_line: tuple[float, float, float],
    ref_point: tuple[float, float],
    signed_offset: float,
    is_horizontal: bool,
) -> tuple[float, float, float]:
    """
    Construct a line strictly parallel to `opp_line` shifted by `signed_offset` along +y (if horizontal)
    or +x (if vertical).
    """
    a, b, c = opp_line
    # Ensure normal points in +y (b > 0) for horizontal lines, or +x (a > 0) for vertical lines
    if is_horizontal and b < 0:
        a, b, c = -a, -b, -c
    elif (not is_horizontal) and a < 0:
        a, b, c = -a, -b, -c
    # Signed distance of opp_line at ref_point
    _ = ref_point
    return a, b, c - signed_offset


def _line_coord_at(line: tuple[float, float, float], ortho_val: float, is_horizontal: bool) -> float:
    a, b, c = line
    if is_horizontal:
        return -(a * ortho_val + c) / (b if abs(b) > 1e-6 else 1.0)
    return -(b * ortho_val + c) / (a if abs(a) > 1e-6 else 1.0)


def _snap_missing_edge_3edge(
    missing_side: str,
    lines: dict[str, tuple[float, float, float]],
    coords: dict[str, float],
    edge_h: np.ndarray,
    edge_v: np.ndarray,
    rot_shape: tuple[int, int],
    cfg: dict[str, Any],
) -> tuple[tuple[float, float, float], float, bool, float]:
    """
    3-Edge + Rigid 5:7 Aspect-Ratio Snapper.
    Returns (snapped_line, snapped_coord, is_landscape, snapped_peak_strength).
    """
    rh, rw = rot_shape
    ar_wh = float(cfg.get("aspect_ratio_wh", 5.0 / 7.0))
    ar_hw = float(cfg.get("aspect_ratio_hw", 7.0 / 5.0))
    snap_band_ratio = float(cfg.get("snap_band_ratio", 0.065))
    peak_ratio_thr = float(cfg.get("snap_peak_ratio_threshold", 1.15))
    min_peak_str = float(cfg.get("snap_min_peak_strength", 0.045))
    min_peak_delta = float(cfg.get("snap_min_peak_delta", 0.02))
    land_thr = float(cfg.get("landscape_ratio_threshold", 1.08))

    if missing_side in ("top", "bottom"):
        y_mid = 0.5 * (coords["top"] + coords["bottom"])
        x_l = _line_coord_at(lines["left"], y_mid, is_horizontal=False)
        x_r = _line_coord_at(lines["right"], y_mid, is_horizontal=False)
        width_px = max(16.0, abs(x_r - x_l))
        vis_h = max(0.0, coords["bottom"] - coords["top"])

        # Decide portrait vs landscape from visible extent and image aspect
        h_portrait = width_px * ar_hw
        h_landscape = width_px * ar_wh
        is_landscape = False
        if vis_h < width_px / land_thr and rw > rh * land_thr:
            if missing_side == "bottom" and (coords["top"] + h_portrait > rh * 1.04) and (coords["top"] + h_landscape <= rh * 1.02):
                is_landscape = True
            elif missing_side == "top" and (coords["bottom"] - h_portrait < -rh * 0.04) and (coords["bottom"] - h_landscape >= -rh * 0.02):
                is_landscape = True

        expected_h = h_landscape if is_landscape else h_portrait
        opp_side = "top" if missing_side == "bottom" else "bottom"
        sign = 1.0 if missing_side == "bottom" else -1.0
        opp_line = lines[opp_side]
        x_mid = 0.5 * (x_l + x_r)
        opp_y = _line_coord_at(opp_line, x_mid, is_horizontal=True)
        expected_y = opp_y + sign * expected_h

        band = max(4.0, snap_band_ratio * expected_h)
        y0 = max(0, int(math.floor(expected_y - band)))
        y1 = min(rh, int(math.ceil(expected_y + band)) + 1)

        s0 = max(0, int(round(min(x_l, x_r) + 0.05 * width_px)))
        s1 = min(rw, int(round(max(x_l, x_r) - 0.05 * width_px)))

        snapped_y = expected_y
        peak_strength = 0.0
        if y1 > y0 + 1 and s1 > s0 + 2:
            prof = np.mean(edge_h[y0:y1, s0:s1], axis=1)
            if prof.size > 0:
                best_idx = int(np.argmax(prof))
                peak_strength = float(prof[best_idx])
                med_val = float(np.median(prof))
                if peak_strength >= min_peak_str and (
                    peak_strength >= med_val * peak_ratio_thr or (peak_strength - med_val) >= min_peak_delta
                ):
                    snapped_y = float(y0 + best_idx)

        snapped_y = float(np.clip(snapped_y, 0.0, float(rh - 1)))
        actual_offset = snapped_y - opp_y
        snapped_line = _parallel_line_at_offset(opp_line, (x_mid, opp_y), actual_offset, is_horizontal=True)
        return snapped_line, snapped_y, is_landscape, peak_strength

    # missing_side in ("left", "right")
    x_mid = 0.5 * (coords["left"] + coords["right"])
    y_t = _line_coord_at(lines["top"], x_mid, is_horizontal=True)
    y_b = _line_coord_at(lines["bottom"], x_mid, is_horizontal=True)
    height_px = max(16.0, abs(y_b - y_t))
    vis_w = max(0.0, coords["right"] - coords["left"])

    w_portrait = height_px * ar_wh
    w_landscape = height_px * ar_hw
    is_landscape = vis_w > height_px * land_thr

    expected_w = w_landscape if is_landscape else w_portrait
    opp_side = "left" if missing_side == "right" else "right"
    sign = 1.0 if missing_side == "right" else -1.0
    opp_line = lines[opp_side]
    y_mid = 0.5 * (y_t + y_b)
    opp_x = _line_coord_at(opp_line, y_mid, is_horizontal=False)
    expected_x = opp_x + sign * expected_w

    band = max(4.0, snap_band_ratio * expected_w)
    x0 = max(0, int(math.floor(expected_x - band)))
    x1 = min(rw, int(math.ceil(expected_x + band)) + 1)

    s0 = max(0, int(round(min(y_t, y_b) + 0.05 * height_px)))
    s1 = min(rh, int(round(max(y_t, y_b) - 0.05 * height_px)))

    snapped_x = expected_x
    peak_strength = 0.0
    if x1 > x0 + 1 and s1 > s0 + 2:
        prof = np.mean(edge_v[s0:s1, x0:x1], axis=0)
        if prof.size > 0:
            best_idx = int(np.argmax(prof))
            peak_strength = float(prof[best_idx])
            med_val = float(np.median(prof))
            if peak_strength >= min_peak_str and (
                peak_strength >= med_val * peak_ratio_thr or (peak_strength - med_val) >= min_peak_delta
            ):
                snapped_x = float(x0 + best_idx)

    snapped_x = float(np.clip(snapped_x, 0.0, float(rw - 1)))
    actual_offset = snapped_x - opp_x
    snapped_line = _parallel_line_at_offset(opp_line, (opp_x, y_mid), actual_offset, is_horizontal=False)
    return snapped_line, snapped_x, is_landscape, peak_strength


def _min_area_rect_fallback(
    rgb: np.ndarray,
    edge_map: np.ndarray,
    cfg: dict[str, Any],
) -> Optional[CardQuadResult]:
    """Attempt cv2.minAreaRect on edge/foreground contours before full-image fallback."""
    h, w = rgb.shape[:2]
    img_area = float(h * w)
    min_ratio = float(cfg.get("min_quad_area_ratio", 0.12))
    max_ratio = float(cfg.get("max_quad_area_ratio", 0.995))

    thr = float(cfg.get("seed_edge_threshold", 0.22))
    mask = (edge_map >= thr).astype(np.uint8) * 255
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k_close, iterations=1)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None

    best_box: Optional[np.ndarray] = None
    best_area = 0.0
    for cnt in contours:
        if len(cnt) < 4:
            continue
        rect = cv2.minAreaRect(cnt)
        rw_rect, rh_rect = rect[1]
        if rw_rect < 16.0 or rh_rect < 16.0:
            continue
        box = cv2.boxPoints(rect)
        area = _quad_area(box)
        ratio = area / max(img_area, 1.0)
        if min_ratio <= ratio <= max_ratio and area > best_area:
            best_area = area
            best_box = box

    if best_box is None:
        return None

    corners = order_quad_corners(best_box)
    corners[:, 0] = np.clip(corners[:, 0], 0.0, float(w - 1))
    corners[:, 1] = np.clip(corners[:, 1], 0.0, float(h - 1))
    w_len = 0.5 * (float(np.linalg.norm(corners[1] - corners[0])) + float(np.linalg.norm(corners[2] - corners[3])))
    h_len = 0.5 * (float(np.linalg.norm(corners[3] - corners[0])) + float(np.linalg.norm(corners[2] - corners[1])))
    is_land = bool(w_len > h_len * float(cfg.get("landscape_ratio_threshold", 1.08)))
    return CardQuadResult(
        corners=corners,
        confidence=0.45,
        method="min_area_rect",
        edge_strengths=(0.45, 0.45, 0.45, 0.45),
        snapped_edge=None,
        is_landscape=is_land,
    )


def _full_image_fallback(w: int, h: int, cfg: dict[str, Any]) -> CardQuadResult:
    corners = np.array(
        [[0.0, 0.0], [float(max(1, w - 1)), 0.0], [float(max(1, w - 1)), float(max(1, h - 1))], [0.0, float(max(1, h - 1))]],
        dtype=np.float32,
    )
    is_land = bool(w > h * float(cfg.get("landscape_ratio_threshold", 1.08)))
    return CardQuadResult(
        corners=corners,
        confidence=0.05,
        method="full_image_fallback",
        edge_strengths=(0.0, 0.0, 0.0, 0.0),
        snapped_edge=None,
        is_landscape=is_land,
    )


def _map_quad_to_original(
    corners_rot: np.ndarray,
    m_inv: Optional[np.ndarray],
    scale_x: float,
    scale_y: float,
    orig_w: int,
    orig_h: int,
) -> np.ndarray:
    pts = corners_rot.astype(np.float32)
    if m_inv is not None:
        ones = np.ones((4, 1), dtype=np.float32)
        hom = np.hstack([pts, ones])
        pts = (hom @ m_inv.T).astype(np.float32)
    pts[:, 0] *= scale_x
    pts[:, 1] *= scale_y
    pts[:, 0] = np.clip(pts[:, 0], 0.0, float(max(1, orig_w - 1)))
    pts[:, 1] = np.clip(pts[:, 1], 0.0, float(max(1, orig_h - 1)))
    return order_quad_corners(pts)


def _sample_quad_edge_strengths(
    edge_map: np.ndarray, corners: np.ndarray
) -> tuple[float, float, float, float]:
    """Sample hybrid edge response along [top, right, bottom, left] edges of a quad."""
    h, w = edge_map.shape[:2]
    edges = [(corners[0], corners[1]), (corners[1], corners[2]), (corners[2], corners[3]), (corners[3], corners[0])]
    strengths: list[float] = []
    ts = np.linspace(0.06, 0.94, 48, dtype=np.float32)
    for p0, p1 in edges:
        vals: list[float] = []
        for t in ts:
            px = int(round(float(p0[0] + t * (p1[0] - p0[0]))))
            py = int(round(float(p0[1] + t * (p1[1] - p0[1]))))
            y0, y1 = max(0, py - 2), min(h, py + 3)
            x0, x1 = max(0, px - 2), min(w, px + 3)
            if y1 > y0 and x1 > x0:
                vals.append(float(np.max(edge_map[y0:y1, x0:x1])))
        strengths.append(float(np.clip(np.mean(vals) if vals else 0.0, 0.0, 1.0)))
    return (strengths[0], strengths[1], strengths[2], strengths[3])


def _run_obb_onnx_only(
    rgb: np.ndarray,
    model_path: Optional[Path | str] = None,
    cfg: Optional[dict[str, Any]] = None,
) -> Optional[CardQuadResult]:
    """
    Run YOLO-OBB ONNX inference preferring DmlExecutionProvider -> CPUExecutionProvider.
    Returns CardQuadResult on valid detection or None if weights are absent/invalid.
    """
    conf = cfg if cfg is not None else load_card_geometry_config()
    if model_path is None:
        try:
            from Core.config import NEURAL_MODELS_DIR

            resolved = Path(NEURAL_MODELS_DIR) / str(conf.get("obb_default_model_filename", "yolo26n_card_obb.onnx"))
        except Exception:
            return None
    else:
        resolved = Path(model_path)

    if not resolved.exists() or not resolved.is_file():
        return None

    try:
        import onnxruntime as ort
    except Exception:
        return None

    h0, w0 = rgb.shape[:2]
    if h0 < 8 or w0 < 8:
        return None

    inp_w, inp_h = [int(v) for v in conf.get("obb_input_size", [640, 640])]
    scale_r = min(float(inp_w) / float(w0), float(inp_h) / float(h0))
    new_w = max(1, int(round(w0 * scale_r)))
    new_h = max(1, int(round(h0 * scale_r)))
    resized = cv2.resize(rgb, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    pad_x = 0.5 * (inp_w - new_w)
    pad_y = 0.5 * (inp_h - new_h)
    canvas = np.full((inp_h, inp_w, 3), 114, dtype=np.uint8)
    px0, py0 = int(round(pad_x)), int(round(pad_y))
    canvas[py0 : py0 + new_h, px0 : px0 + new_w] = resized

    tensor = np.ascontiguousarray(
        np.transpose(canvas.astype(np.float32) / 255.0, (2, 0, 1))[None, ...],
        dtype=np.float32,
    )

    try:
        from Core.compute_backend import _is_small_igpu, load_compute_settings, resolve_target_gpu_device
        cfg_gpu = load_compute_settings(probe_vram=False)
        avail = ort.get_available_providers()
        mode_s = str(cfg_gpu.get("compute_mode") or "auto").strip().lower()
        use_dml = (mode_s != "cpu") and ("DmlExecutionProvider" in avail)
        opts = ort.SessionOptions()
        if use_dml:
            dev_id, dev_info = resolve_target_gpu_device(cfg_gpu)
            if mode_s == "auto" and _is_small_igpu(dev_info):
                use_dml = False
        if use_dml:
            opts.enable_mem_pattern = False
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            sess = ort.InferenceSession(
                str(resolved),
                sess_options=opts,
                providers=["DmlExecutionProvider", "CPUExecutionProvider"],
                provider_options=[{"device_id": int(dev_id)}, {}],
            )
        else:
            sess = ort.InferenceSession(str(resolved), sess_options=opts, providers=["CPUExecutionProvider"])
        in_name = sess.get_inputs()[0].name
        out_names = [o.name for o in sess.get_outputs()]
        raw = sess.run(out_names[:1], {in_name: tensor})[0]
    except Exception:
        return None

    arr = np.asarray(raw, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[0]
    if arr.ndim != 2 or arr.size == 0:
        return None

    # Normalize layout to [N, C] supporting both [1, N, 6+] and [1, 6+, N]
    if arr.shape[0] < arr.shape[1] and arr.shape[0] <= 16 and arr.shape[1] > 16:
        arr = arr.T
    elif arr.shape[1] == 1 and arr.shape[0] >= 6:
        arr = arr.T

    if arr.shape[1] < 6:
        return None

    conf_thr = float(conf.get("obb_conf_threshold", 0.35))
    min_ratio = float(conf.get("min_quad_area_ratio", 0.12))
    max_ratio = float(conf.get("max_quad_area_ratio", 0.995))
    img_area = float(w0 * h0)

    best_corners: Optional[np.ndarray] = None
    best_conf = -1.0

    for row in arr:
        c_dim = row.shape[0]
        parsed_pts: Optional[np.ndarray] = None
        det_conf = 0.0

        # 8-coord OBB: [x1, y1, x2, y2, x3, y3, x4, y4, conf(, cls)]
        if c_dim in (9, 10) and 0.0 <= float(row[8]) <= 1.0:
            det_conf = float(row[8])
            if det_conf < conf_thr:
                continue
            pts = row[:8].reshape(4, 2).copy()
            if float(np.max(np.abs(pts))) <= 2.0:
                pts[:, 0] *= float(inp_w)
                pts[:, 1] *= float(inp_h)
            pts[:, 0] = (pts[:, 0] - float(px0)) / scale_r
            pts[:, 1] = (pts[:, 1] - float(py0)) / scale_r
            parsed_pts = pts
        else:
            # Center-size-angle OBB: [cx, cy, w, h, conf, angle_rad] or [cx, cy, w, h, conf, cls, angle_rad]
            if c_dim >= 7 and float(row[5]) >= 0.0 and float(row[5]) == float(int(row[5])) and abs(float(row[6])) <= math.pi + 0.1:
                det_conf = float(row[4])
                angle_rad = float(row[6])
            else:
                det_conf = float(row[4])
                angle_rad = float(row[5])

            if det_conf < conf_thr:
                continue
            cx, cy, bw, bh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
            if max(abs(cx), abs(cy), abs(bw), abs(bh)) <= 2.0:
                cx *= float(inp_w)
                bw *= float(inp_w)
                cy *= float(inp_h)
                bh *= float(inp_h)
            cx_o = (cx - float(px0)) / scale_r
            cy_o = (cy - float(py0)) / scale_r
            bw_o = bw / scale_r
            bh_o = bh / scale_r
            if bw_o < 8.0 or bh_o < 8.0:
                continue
            rect = ((cx_o, cy_o), (bw_o, bh_o), float(math.degrees(angle_rad)))
            parsed_pts = cv2.boxPoints(rect)

        if parsed_pts is None:
            continue
        ordered = order_quad_corners(parsed_pts)
        ordered[:, 0] = np.clip(ordered[:, 0], 0.0, float(w0 - 1))
        ordered[:, 1] = np.clip(ordered[:, 1], 0.0, float(h0 - 1))
        area_ratio = _quad_area(ordered) / max(img_area, 1.0)
        if min_ratio <= area_ratio <= max_ratio and det_conf > best_conf:
            best_conf = det_conf
            best_corners = ordered

    if best_corners is None:
        return None

    edge_map = compute_hybrid_edge_map(rgb, conf)
    edge_strengths = _sample_quad_edge_strengths(edge_map, best_corners)
    w_len = 0.5 * (float(np.linalg.norm(best_corners[1] - best_corners[0])) + float(np.linalg.norm(best_corners[2] - best_corners[3])))
    h_len = 0.5 * (float(np.linalg.norm(best_corners[3] - best_corners[0])) + float(np.linalg.norm(best_corners[2] - best_corners[1])))
    is_land = bool(w_len > h_len * float(conf.get("landscape_ratio_threshold", 1.08)))
    return CardQuadResult(
        corners=best_corners,
        confidence=float(np.clip(best_conf, 0.0, 1.0)),
        method="obb_onnx",
        edge_strengths=edge_strengths,
        snapped_edge=None,
        is_landscape=is_land,
    )


def detect_card_quad_hybrid(
    img: Image.Image | np.ndarray,
    model_path: Optional[Path | str] = None,
    cfg: Optional[dict[str, Any]] = None,
    allow_obb: bool = False,
) -> CardQuadResult:
    """
    Detect card boundary quadrilateral purely in memory using optional YOLO-OBB ONNX
    or hybrid CLAHE(L*) + HSV Saturation + Lab Chroma boundary detection with
    3-Edge + Rigid 5:7 Aspect-Ratio Snapper.
    """
    conf = cfg if cfg is not None else load_card_geometry_config()
    rgb = _to_rgb_uint8(img)
    if rgb.size == 0 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
        h_fb, w_fb = (rgb.shape[0], rgb.shape[1]) if rgb.ndim >= 2 else (32, 32)
        return _full_image_fallback(max(1, w_fb), max(1, h_fb), conf)

    if allow_obb:
        obb_res = _run_obb_onnx_only(rgb, model_path=model_path, cfg=conf)
        if obb_res is not None:
            return obb_res

    h0, w0 = rgb.shape[:2]
    max_dim = int(conf.get("work_max_dim", 640))
    scale = min(1.0, float(max_dim) / float(max(w0, h0)))
    sw = max(32, int(round(w0 * scale)))
    sh = max(32, int(round(h0 * scale)))
    work_rgb = cv2.resize(rgb, (sw, sh), interpolation=cv2.INTER_AREA) if scale < 1.0 else rgb
    scale_x = float(w0) / float(sw)
    scale_y = float(h0) / float(sh)

    work_edge = compute_hybrid_edge_map(work_rgb, conf)
    alpha_deg = _estimate_dominant_tilt_deg(work_rgb, work_edge, conf)
    rot_rgb, valid_mask, m_inv = _rotate_frame(work_rgb, alpha_deg)
    rh, rw = rot_rgb.shape[:2]

    _, rot_edge_raw, rot_ex_raw, rot_ey_raw, _, _, _ = _compute_channel_gradients(rot_rgb, conf)
    vm_f = valid_mask.astype(np.float32)
    rot_edge = rot_edge_raw * vm_f
    rot_ex = rot_ex_raw * vm_f
    rot_ey = rot_ey_raw * vm_f

    active_mask = _filter_seed_components(rot_edge, valid_mask, conf)
    ys, xs = np.where(active_mask)
    if ys.size < 24:
        fb_rect = _min_area_rect_fallback(work_rgb, work_edge, conf)
        if fb_rect is not None:
            fb_rect.corners[:, 0] *= scale_x
            fb_rect.corners[:, 1] *= scale_y
            fb_rect.corners = order_quad_corners(fb_rect.corners)
            return fb_rect
        return _full_image_fallback(w0, h0, conf)

    x_min_e, x_max_e = int(xs.min()), int(xs.max())
    y_min_e, y_max_e = int(ys.min()), int(ys.max())
    span_x = max(16, x_max_e - x_min_e)
    span_y = max(16, y_max_e - y_min_e)

    margin_r = float(conf.get("edge_search_margin_ratio", 0.03))
    depth_r = float(cfg_val := float(conf.get("edge_search_depth_ratio", 0.22)))
    _ = cfg_val
    mx = max(4, int(round(rw * margin_r)))
    my = max(4, int(round(rh * margin_r)))
    dx = max(12, int(round(span_x * depth_r)))
    dy = max(12, int(round(span_y * depth_r)))

    y_top, s_top = _pick_outer_edge_coord(rot_ey, True, y_min_e - my, y_min_e + dy, x_min_e, x_max_e, True, conf)
    y_bot, s_bot = _pick_outer_edge_coord(rot_ey, True, y_max_e - dy, y_max_e + my, x_min_e, x_max_e, False, conf)
    x_left, s_left = _pick_outer_edge_coord(rot_ex, False, x_min_e - mx, x_min_e + dx, y_min_e, y_max_e, True, conf)
    x_right, s_right = _pick_outer_edge_coord(rot_ex, False, x_max_e - dx, x_max_e + mx, y_min_e, y_max_e, False, conf)

    # Re-evaluate edge strengths strictly against the found orthogonal spans
    s_top, _ = _measure_segment_strength(rot_ey, True, y_top, x_left, x_right, conf)
    s_bot, _ = _measure_segment_strength(rot_ey, True, y_bot, x_left, x_right, conf)
    s_left, _ = _measure_segment_strength(rot_ex, False, x_left, y_top, y_bot, conf)
    s_right, _ = _measure_segment_strength(rot_ex, False, x_right, y_top, y_bot, conf)

    strength_map = {"top": s_top, "right": s_right, "bottom": s_bot, "left": s_left}
    coords = {"top": float(y_top), "right": float(x_right), "bottom": float(y_bot), "left": float(x_left)}

    weak_thr = float(conf.get("weak_edge_threshold", 0.16))
    strong_thr = float(conf.get("strong_edge_threshold", 0.28))

    # Check if 1 edge is clearly missing/shadowed OR dropped onto an inner artwork edge with bad aspect ratio
    ordered_names = sorted(strength_map.keys(), key=lambda k: strength_map[k])
    weakest_name = ordered_names[0]
    weakest_val = strength_map[weakest_name]
    other_three_vals = [strength_map[k] for k in ordered_names[1:]]
    other_min = min(other_three_vals)
    other_med = float(np.median(other_three_vals))

    w_cand = max(1.0, coords["right"] - coords["left"])
    h_cand = max(1.0, coords["bottom"] - coords["top"])
    cand_ar = w_cand / h_cand
    ar_wh = float(conf.get("aspect_ratio_wh", 5.0 / 7.0))
    ar_hw = float(conf.get("aspect_ratio_hw", 7.0 / 5.0))
    ar_tol = float(conf.get("aspect_ratio_tolerance", 0.24))
    ar_matches = (abs(cand_ar - ar_wh) <= ar_tol * ar_wh) or (abs(cand_ar - ar_hw) <= ar_tol * ar_hw)

    need_3edge_snap = (
        other_min >= weak_thr
        and (
            weakest_val < weak_thr
            or (
                weakest_val < strong_thr
                and (weakest_val < 0.38 * other_med or (weakest_val < 0.48 * other_med and not ar_matches))
            )
        )
    )

    lines = {
        "top": _fit_line_from_band(rot_ey, True, coords["top"], x_left, x_right, conf),
        "bottom": _fit_line_from_band(rot_ey, True, coords["bottom"], x_left, x_right, conf),
        "left": _fit_line_from_band(rot_ex, False, coords["left"], y_top, y_bot, conf),
        "right": _fit_line_from_band(rot_ex, False, coords["right"], y_top, y_bot, conf),
    }

    snapped_edge: Optional[str] = None
    method = "hybrid_4edge"
    is_landscape = False

    if need_3edge_snap:
        snapped_line, snapped_coord, is_landscape, peak_str = _snap_missing_edge_3edge(
            weakest_name, lines, coords, rot_ey, rot_ex, (rh, rw), conf
        )
        lines[weakest_name] = snapped_line
        coords[weakest_name] = snapped_coord
        strength_map[weakest_name] = float(np.clip(max(weakest_val, peak_str), 0.0, 1.0))
        snapped_edge = weakest_name
        method = "hybrid_3edge_snap"
    else:
        n_good = sum(1 for v in strength_map.values() if v >= weak_thr)
        if n_good < 3:
            fb_rect = _min_area_rect_fallback(work_rgb, work_edge, conf)
            if fb_rect is not None:
                fb_rect.corners[:, 0] *= scale_x
                fb_rect.corners[:, 1] *= scale_y
                fb_rect.corners = order_quad_corners(fb_rect.corners)
                return fb_rect
            return _full_image_fallback(w0, h0, conf)

    p_tl = _intersect_lines(lines["top"], lines["left"])
    p_tr = _intersect_lines(lines["top"], lines["right"])
    p_br = _intersect_lines(lines["bottom"], lines["right"])
    p_bl = _intersect_lines(lines["bottom"], lines["left"])
    if p_tl is None or p_tr is None or p_br is None or p_bl is None:
        fb_rect = _min_area_rect_fallback(work_rgb, work_edge, conf)
        if fb_rect is not None:
            fb_rect.corners[:, 0] *= scale_x
            fb_rect.corners[:, 1] *= scale_y
            fb_rect.corners = order_quad_corners(fb_rect.corners)
            return fb_rect
        return _full_image_fallback(w0, h0, conf)

    corners_rot = np.array([p_tl, p_tr, p_br, p_bl], dtype=np.float32)
    corners_orig = _map_quad_to_original(corners_rot, m_inv, scale_x, scale_y, w0, h0)

    area_ratio = _quad_area(corners_orig) / max(float(w0 * h0), 1.0)
    min_ratio = float(conf.get("min_quad_area_ratio", 0.12))
    max_ratio = float(conf.get("max_quad_area_ratio", 0.995))
    if area_ratio < min_ratio or area_ratio > max_ratio:
        fb_rect = _min_area_rect_fallback(work_rgb, work_edge, conf)
        if fb_rect is not None:
            fb_rect.corners[:, 0] *= scale_x
            fb_rect.corners[:, 1] *= scale_y
            fb_rect.corners = order_quad_corners(fb_rect.corners)
            return fb_rect
        return _full_image_fallback(w0, h0, conf)

    w_len = 0.5 * (float(np.linalg.norm(corners_orig[1] - corners_orig[0])) + float(np.linalg.norm(corners_orig[2] - corners_orig[3])))
    h_len = 0.5 * (float(np.linalg.norm(corners_orig[3] - corners_orig[0])) + float(np.linalg.norm(corners_orig[2] - corners_orig[1])))
    if method == "hybrid_4edge":
        is_landscape = bool(w_len > h_len * float(conf.get("landscape_ratio_threshold", 1.08)))

    edge_tuple = (
        float(np.clip(strength_map["top"], 0.0, 1.0)),
        float(np.clip(strength_map["right"], 0.0, 1.0)),
        float(np.clip(strength_map["bottom"], 0.0, 1.0)),
        float(np.clip(strength_map["left"], 0.0, 1.0)),
    )
    if method == "hybrid_4edge":
        confidence = float(np.clip(0.55 * float(np.mean(edge_tuple)) + 0.45 * float(np.min(edge_tuple)), 0.0, 1.0))
    else:
        top3 = sorted(edge_tuple)[1:]
        confidence = float(np.clip(0.75 * float(np.mean(top3)) + 0.15 * float(min(edge_tuple)), 0.0, 1.0))

    return CardQuadResult(
        corners=corners_orig,
        confidence=confidence,
        method=method,
        edge_strengths=edge_tuple,
        snapped_edge=snapped_edge,
        is_landscape=is_landscape,
    )


def predict_card_quad_obb(
    img: Image.Image | np.ndarray,
    model_path: Optional[Path | str] = None,
    cfg: Optional[dict[str, Any]] = None,
) -> CardQuadResult:
    """
    Predict card OBB quad using ONNX Runtime (DmlExecutionProvider -> CPUExecutionProvider),
    gracefully falling back to `detect_card_quad_hybrid` when weights are absent or inference fails.
    """
    conf = cfg if cfg is not None else load_card_geometry_config()
    rgb = _to_rgb_uint8(img)
    obb_res = _run_obb_onnx_only(rgb, model_path=model_path, cfg=conf)
    if obb_res is not None:
        return obb_res
    return detect_card_quad_hybrid(rgb, model_path=model_path, cfg=conf, allow_obb=False)


def warp_card_to_canonical(
    img: Image.Image | np.ndarray,
    quad: CardQuadResult | np.ndarray,
    out_size: Optional[tuple[int, int]] = (560, 784),
) -> np.ndarray:
    """
    Perspective-warp detected card quad purely in memory into canonical RGB uint8 output.
    When `out_size` is None, computes natural (nat_w, nat_h) >= 32px from opposite quad edge lengths.
    """
    rgb = _to_rgb_uint8(img)
    if rgb.size == 0:
        if out_size is not None:
            return np.zeros((max(1, int(out_size[1])), max(1, int(out_size[0])), 3), dtype=np.uint8)
        return np.zeros((32, 32, 3), dtype=np.uint8)

    raw_pts = quad.corners if isinstance(quad, CardQuadResult) else quad
    src = order_quad_corners(np.asarray(raw_pts, dtype=np.float32))

    if out_size is None:
        w_top = float(np.linalg.norm(src[1] - src[0]))
        w_bot = float(np.linalg.norm(src[2] - src[3]))
        h_left = float(np.linalg.norm(src[3] - src[0]))
        h_right = float(np.linalg.norm(src[2] - src[1]))
        out_w = max(32, int(round(0.5 * (w_top + w_bot))))
        out_h = max(32, int(round(0.5 * (h_left + h_right))))
    else:
        out_w = max(1, int(out_size[0]))
        out_h = max(1, int(out_size[1]))

    dst = np.array(
        [
            [0.0, 0.0],
            [float(max(1, out_w - 1)), 0.0],
            [float(max(1, out_w - 1)), float(max(1, out_h - 1))],
            [0.0, float(max(1, out_h - 1))],
        ],
        dtype=np.float32,
    )
    mat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(
        rgb,
        mat,
        (out_w, out_h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )
    return np.ascontiguousarray(warped, dtype=np.uint8)


# ==============================================================================
# EXACT CLOCKWISE QUARTER-TURN ROTATION & COORDINATE INVARIANCE HELPERS
# ==============================================================================
_CW_SIDE_ORDER: tuple[str, str, str, str] = ("top", "right", "bottom", "left")


def pil_ccw_to_cw_deg(pil_deg: int) -> int:
    """Convert PIL Image.rotate(pil_deg) counter-clockwise degrees to canonical CW degrees (0|90|180|270)."""
    return (360 - (int(round(float(pil_deg))) % 360)) % 360


def _normalize_cw_quarter_turn(cw_deg: int) -> int:
    deg = int(round(float(cw_deg))) % 360
    if deg not in (0, 90, 180, 270):
        raise ValueError(f"Expected quarter-turn CW rotation in (0, 90, 180, 270), got {cw_deg}")
    return deg


def rotate_image_cw(img: Image.Image, cw_deg: int) -> Image.Image:
    """
    Exact lossless clockwise quarter-turn rotation using PIL Image.Transpose:
      - 0   -> unchanged copy/reference
      - 90  -> Image.Transpose.ROTATE_270 (90 deg CW)
      - 180 -> Image.Transpose.ROTATE_180
      - 270 -> Image.Transpose.ROTATE_90  (270 deg CW = 90 deg CCW)
    """
    deg = _normalize_cw_quarter_turn(cw_deg)
    if deg == 0:
        return img
    if deg == 90:
        return img.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    return img.transpose(Image.Transpose.ROTATE_90)


def rotate_point_cw(x: float, y: float, cw_deg: int, old_w: int, old_h: int) -> tuple[float, float]:
    """
    Exact clockwise quarter-turn point transform matching PIL Image.Transpose pixel bounds [0..W] x [0..H]:
      - 0   -> (x, y)
      - 90  -> (old_h - y, x)
      - 180 -> (old_w - x, old_h - y)
      - 270 -> (y, old_w - x)
    """
    deg = _normalize_cw_quarter_turn(cw_deg)
    xf = float(x)
    yf = float(y)
    wf = float(old_w)
    hf = float(old_h)
    if deg == 0:
        return (xf, yf)
    if deg == 90:
        return (hf - yf, xf)
    if deg == 180:
        return (wf - xf, hf - yf)
    return (yf, wf - xf)


def rotate_box_cw(
    box: tuple[int, int, int, int],
    cw_deg: int,
    old_w: int,
    old_h: int,
) -> tuple[int, int, int, int]:
    """Transform an axis-aligned pixel box (x1, y1, x2, y2) under exact CW quarter-turn rotation."""
    deg = _normalize_cw_quarter_turn(cw_deg)
    x1, y1, x2, y2 = [float(v) for v in box]
    new_w, new_h = (int(old_h), int(old_w)) if deg in (90, 270) else (int(old_w), int(old_h))
    pts = [
        rotate_point_cw(x1, y1, deg, old_w, old_h),
        rotate_point_cw(x2, y1, deg, old_w, old_h),
        rotate_point_cw(x2, y2, deg, old_w, old_h),
        rotate_point_cw(x1, y2, deg, old_w, old_h),
    ]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    nx1 = max(0, min(new_w - 1, int(round(min(xs)))))
    ny1 = max(0, min(new_h - 1, int(round(min(ys)))))
    nx2 = max(nx1 + 1, min(new_w, int(round(max(xs)))))
    ny2 = max(ny1 + 1, min(new_h, int(round(max(ys)))))
    return (nx1, ny1, nx2, ny2)


def _rotate_side_name_cw(side_name: Optional[str], cw_deg: int) -> Optional[str]:
    if not side_name:
        return side_name
    s = str(side_name).strip().lower()
    if s not in _CW_SIDE_ORDER:
        return side_name
    steps = _normalize_cw_quarter_turn(cw_deg) // 90
    return _CW_SIDE_ORDER[(_CW_SIDE_ORDER.index(s) + steps) % 4]


def rotate_side_geometry_cw(
    side_geom: dict,
    cw_deg: int,
    old_w: int,
    old_h: int,
) -> dict:
    """
    Transform a batch_geometry side dict (`front` or `back`) cleanly under an exact CW quarter-turn:
    updates `corners_px` (re-ordered [tl, tr, br, bl]), `outer_card_box_px`, `image_size`,
    `outer_card_rect`, `corners`, `edge_inferred_side`, `edge_confidence`, and `rotation_applied_deg`.
    """
    deg = _normalize_cw_quarter_turn(cw_deg)
    ow = max(1, int(old_w))
    oh = max(1, int(old_h))
    new_w, new_h = (oh, ow) if deg in (90, 270) else (ow, oh)

    out = dict(side_geom) if isinstance(side_geom, dict) else {}

    # Resolve source corners_px in [tl, tr, br, bl] order
    raw_cpx = out.get("corners_px")
    src_cpx: dict[str, tuple[float, float]] = {}
    if isinstance(raw_cpx, dict) and all(
        isinstance(raw_cpx.get(k), (list, tuple)) and len(raw_cpx.get(k)) == 2
        for k in ("tl", "tr", "br", "bl")
    ):
        for k in ("tl", "tr", "br", "bl"):
            src_cpx[k] = (float(raw_cpx[k][0]), float(raw_cpx[k][1]))
    elif isinstance(out.get("outer_card_box_px"), (list, tuple)) and len(out["outer_card_box_px"]) == 4:
        bx1, by1, bx2, by2 = [float(v) for v in out["outer_card_box_px"]]
        src_cpx = {"tl": (bx1, by1), "tr": (bx2, by1), "br": (bx2, by2), "bl": (bx1, by2)}
    elif isinstance(out.get("corners"), dict) and all(
        isinstance(out["corners"].get(k), (list, tuple)) and len(out["corners"].get(k)) == 2
        for k in ("tl", "tr", "br", "bl")
    ):
        for k in ("tl", "tr", "br", "bl"):
            src_cpx[k] = (float(out["corners"][k][0]) * ow, float(out["corners"][k][1]) * oh)
    elif isinstance(out.get("outer_card_rect"), (list, tuple)) and len(out["outer_card_rect"]) == 4:
        rx, ry, rw, rh = [float(v) for v in out["outer_card_rect"]]
        bx1, by1 = rx * ow, ry * oh
        bx2, by2 = (rx + rw) * ow, (ry + rh) * oh
        src_cpx = {"tl": (bx1, by1), "tr": (bx2, by1), "br": (bx2, by2), "bl": (bx1, by2)}
    else:
        src_cpx = {"tl": (0.0, 0.0), "tr": (float(ow), 0.0), "br": (float(ow), float(oh)), "bl": (0.0, float(oh))}

    rot_map = {k: rotate_point_cw(pt[0], pt[1], deg, ow, oh) for k, pt in src_cpx.items()}
    if deg == 0:
        reordered = {"tl": rot_map["tl"], "tr": rot_map["tr"], "br": rot_map["br"], "bl": rot_map["bl"]}
    elif deg == 90:
        reordered = {"tl": rot_map["bl"], "tr": rot_map["tl"], "br": rot_map["tr"], "bl": rot_map["br"]}
    elif deg == 180:
        reordered = {"tl": rot_map["br"], "tr": rot_map["bl"], "br": rot_map["tl"], "bl": rot_map["tr"]}
    else:  # 270
        reordered = {"tl": rot_map["tr"], "tr": rot_map["br"], "br": rot_map["bl"], "bl": rot_map["tl"]}

    new_corners_px = {
        k: [
            round(float(np.clip(v[0], 0.0, float(new_w))), 2),
            round(float(np.clip(v[1], 0.0, float(new_h))), 2),
        ]
        for k, v in reordered.items()
    }
    xs = [v[0] for v in new_corners_px.values()]
    ys = [v[1] for v in new_corners_px.values()]
    nx1 = max(0, min(new_w - 1, int(round(min(xs)))))
    ny1 = max(0, min(new_h - 1, int(round(min(ys)))))
    nx2 = max(nx1 + 1, min(new_w, int(round(max(xs)))))
    ny2 = max(ny1 + 1, min(new_h, int(round(max(ys)))))

    out["corners_px"] = new_corners_px
    out["outer_card_box_px"] = [nx1, ny1, nx2, ny2]
    out["image_size"] = [new_w, new_h]
    out["outer_card_rect"] = [
        round(nx1 / float(new_w), 4),
        round(ny1 / float(new_h), 4),
        round((nx2 - nx1) / float(new_w), 4),
        round((ny2 - ny1) / float(new_h), 4),
    ]
    out["corners"] = {
        k: [
            round(float(np.clip(v[0] / float(new_w), 0.0, 1.0)), 4),
            round(float(np.clip(v[1] / float(new_h), 0.0, 1.0)), 4),
        ]
        for k, v in new_corners_px.items()
    }

    if "edge_inferred_side" in out:
        out["edge_inferred_side"] = _rotate_side_name_cw(out.get("edge_inferred_side"), deg)

    raw_ec = out.get("edge_confidence")
    if isinstance(raw_ec, dict):
        new_ec = {}
        for k_side, v_conf in raw_ec.items():
            rk = _rotate_side_name_cw(k_side, deg)
            new_ec[rk if rk is not None else k_side] = v_conf
        out["edge_confidence"] = new_ec

    prev_rot = int(round(float(out.get("rotation_applied_deg") or 0)))
    out["rotation_applied_deg"] = (prev_rot + deg) % 360
    return out


# ==============================================================================
# EXPORT-ONLY SYMMETRICAL CENTERED CROP FOR LISTING UPLOADS
# ==============================================================================
def _resolve_listing_card_box_px(
    side_geom: Any,
    iw: int,
    ih: int,
) -> Optional[tuple[int, int, int, int]]:
    """
    Resolves a physical card bounding box `(x1, y1, x2, y2)` in pixels from a
    `manual_geometry_side` or `batch_geometry_side` dict (or 4-element rect/box).
    Checks normalized `outer_card_rect` first, then `outer_card_box_px` (when
    `image_size` matches `(iw, ih)` within 2 px), then `corners` / `corners_px`.
    """
    if iw < 16 or ih < 16 or side_geom is None:
        return None

    def _clamp_box(bx1: float, by1: float, bx2: float, by2: float) -> Optional[tuple[int, int, int, int]]:
        x1 = max(0, min(iw - 1, int(round(bx1))))
        y1 = max(0, min(ih - 1, int(round(by1))))
        x2 = max(x1 + 1, min(iw, int(round(bx2))))
        y2 = max(y1 + 1, min(ih, int(round(by2))))
        if (x2 - x1) < 24 or (y2 - y1) < 24:
            return None
        return (x1, y1, x2, y2)

    def _from_norm_rect(rect: Any) -> Optional[tuple[int, int, int, int]]:
        if not (isinstance(rect, (list, tuple)) and len(rect) == 4):
            return None
        try:
            ox, oy, ow, oh = [float(v) for v in rect]
        except Exception:
            return None
        if ow <= 0.05 or oh <= 0.05 or ow > 1.05 or oh > 1.05:
            return None
        return _clamp_box(ox * iw, oy * ih, (ox + ow) * iw, (oy + oh) * ih)

    # Support direct 4-element normalized rect [ox, oy, ow, oh] or pixel box [x1, y1, x2, y2]
    if isinstance(side_geom, (list, tuple)) and len(side_geom) == 4:
        try:
            vals = [float(v) for v in side_geom]
            if max(abs(v) for v in vals) <= 1.05:
                return _from_norm_rect(vals)
            if vals[2] > vals[0] and vals[3] > vals[1]:
                return _clamp_box(vals[0], vals[1], vals[2], vals[3])
        except Exception:
            return None
        return None

    if not isinstance(side_geom, dict):
        return None

    # 1. Normalized outer_card_rect [ox, oy, ow, oh]
    box = _from_norm_rect(side_geom.get("outer_card_rect"))
    if box is not None:
        return box

    # Check if pixel coordinates match current image dimensions
    img_sz = side_geom.get("image_size")
    size_ok = True
    if isinstance(img_sz, (list, tuple)) and len(img_sz) == 2:
        try:
            if abs(int(round(float(img_sz[0]))) - iw) > 2 or abs(int(round(float(img_sz[1]))) - ih) > 2:
                size_ok = False
        except Exception:
            size_ok = False

    # 2. Pixel outer_card_box_px [x1, y1, x2, y2]
    if size_ok:
        raw_px = side_geom.get("outer_card_box_px")
        if isinstance(raw_px, (list, tuple)) and len(raw_px) == 4:
            try:
                bx1, by1, bx2, by2 = [float(v) for v in raw_px]
                box = _clamp_box(bx1, by1, bx2, by2)
                if box is not None:
                    return box
            except Exception:
                pass

    # 3. Normalized corners dict {"tl": [x, y], ...}
    raw_corners = side_geom.get("corners")
    if isinstance(raw_corners, dict):
        pts = [
            raw_corners[k]
            for k in ("tl", "tr", "br", "bl")
            if isinstance(raw_corners.get(k), (list, tuple)) and len(raw_corners[k]) == 2
        ]
        if len(pts) == 4:
            try:
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                box = _from_norm_rect([min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)])
                if box is not None:
                    return box
            except Exception:
                pass

    # 4. Pixel corners_px dict
    if size_ok:
        raw_cpx = side_geom.get("corners_px")
        if isinstance(raw_cpx, dict):
            pts = [
                raw_cpx[k]
                for k in ("tl", "tr", "br", "bl")
                if isinstance(raw_cpx.get(k), (list, tuple)) and len(raw_cpx[k]) == 2
            ]
            if len(pts) == 4:
                try:
                    xs = [float(p[0]) for p in pts]
                    ys = [float(p[1]) for p in pts]
                    box = _clamp_box(min(xs), min(ys), max(xs), max(ys))
                    if box is not None:
                        return box
                except Exception:
                    pass

    return None


def _estimate_edge_matched_bed_rgb(
    rgb_np: np.ndarray,
    card_box: tuple[int, int, int, int],
) -> tuple[int, int, int]:
    """
    Estimates scanner-bed RGB luminance/color from margin pixels just outside `card_box`
    (preferring non-pure-white bed pixels when available) so boundary-overflow padding
    blends cleanly with the scan background.
    """
    ih, iw = rgb_np.shape[:2]
    x1, y1, x2, y2 = card_box
    samples: list[np.ndarray] = []
    band = 18

    # Collect immediate background strips outside each side of the physical card
    if x1 >= 2:
        lx0 = max(0, x1 - band)
        lx1 = max(lx0 + 1, x1 - 2) if x1 >= 4 else x1
        strip = rgb_np[max(0, y1) : min(ih, y2), lx0:lx1]
        if strip.size:
            samples.append(strip.reshape(-1, 3))
    if iw - x2 >= 2:
        rx0 = min(iw - 1, x2 + 2) if (iw - x2) >= 4 else x2
        rx1 = min(iw, x2 + band)
        if rx1 > rx0:
            strip = rgb_np[max(0, y1) : min(ih, y2), rx0:rx1]
            if strip.size:
                samples.append(strip.reshape(-1, 3))
    if y1 >= 2:
        ty0 = max(0, y1 - band)
        ty1 = max(ty0 + 1, y1 - 2) if y1 >= 4 else y1
        strip = rgb_np[ty0:ty1, max(0, x1) : min(iw, x2)]
        if strip.size:
            samples.append(strip.reshape(-1, 3))
    if ih - y2 >= 2:
        by0 = min(ih - 1, y2 + 2) if (ih - y2) >= 4 else y2
        by1 = min(ih, y2 + band)
        if by1 > by0:
            strip = rgb_np[by0:by1, max(0, x1) : min(iw, x2)]
            if strip.size:
                samples.append(strip.reshape(-1, 3))

    if samples:
        all_px = np.concatenate(samples, axis=0)
        # Prefer actual scanner bed pixels over pure-white >=254 canvas padding strips
        non_pure_white = all_px[np.min(all_px, axis=1) < 254]
        chosen = non_pure_white if non_pure_white.shape[0] >= 16 else all_px
        med = np.median(chosen, axis=0)
        return (int(round(float(med[0]))), int(round(float(med[1]))), int(round(float(med[2]))))

    # Fallback: outer 4px perimeter of image
    edge_strips = [
        rgb_np[: min(4, ih), :].reshape(-1, 3),
        rgb_np[max(0, ih - 4) :, :].reshape(-1, 3),
        rgb_np[:, : min(4, iw)].reshape(-1, 3),
        rgb_np[:, max(0, iw - 4) :].reshape(-1, 3),
    ]
    all_edge = np.concatenate([s for s in edge_strips if s.size], axis=0)
    if all_edge.size:
        med = np.median(all_edge, axis=0)
        return (int(round(float(med[0]))), int(round(float(med[1]))), int(round(float(med[2]))))
    return (240, 240, 240)


def build_listing_upload_image(
    img: Image.Image | np.ndarray | Path | str,
    batch_geometry_side: Optional[dict] = None,
    manual_geometry_side: Optional[dict] = None,
    holder_type: str = "penny_sleeve",
    padding_pct: Optional[float] = None,
) -> Image.Image:
    """
    Export-only helper for outbound marketplace listing uploads (eBay / CollX / Card Dealer Pro).
    Never alters or overwrites full-frame archived card images on disk.

    1. Resolves the physical card box with strict precedence:
       `manual_geometry_side` > `batch_geometry_side.outer_card_rect` > live `detect_physical_card_box()`.
    2. Crops a symmetrical padded frame centered strictly on the physical card box
       (`pad_x = card_w * pad_pct`, `pad_y = card_h * pad_pct`), reading default per-holder
       padding percentages from `RUNTIME_CONFIG["listing_crop_padding_pct"]`.
    3. When a card sits off-center (e.g. `SR_` semi-rigid scans with an embossed pull-tab on
       one side), trims the excess opposite margin symmetrically; if a side reaches the image
       boundary before `pad_x` / `pad_y`, pads cleanly with edge-matched bed luminance so all
       4 corners remain visible and the card sits dead-center with uniform margins.
    """
    # 1. Load into fresh in-memory RGB PIL Image without mutating input or source file on disk
    if isinstance(img, (Path, str)):
        with Image.open(img) as im_fh:
            rgb_im = ImageOps.exif_transpose(im_fh).convert("RGB")
            rgb_im.load()
    elif isinstance(img, Image.Image):
        rgb_im = img.convert("RGB")
    else:
        rgb_im = Image.fromarray(_to_rgb_uint8(img), mode="RGB")

    iw, ih = rgb_im.size
    if iw < 16 or ih < 16:
        return rgb_im.copy()

    # 2. Resolve holder type & dynamic padding percentage from RUNTIME_CONFIG
    eff_holder = str(holder_type or "").strip().lower()
    if not eff_holder:
        if isinstance(manual_geometry_side, dict) and manual_geometry_side.get("holder_type"):
            eff_holder = str(manual_geometry_side.get("holder_type")).strip().lower()
        elif isinstance(batch_geometry_side, dict) and batch_geometry_side.get("holder_type"):
            eff_holder = str(batch_geometry_side.get("holder_type")).strip().lower()
        else:
            eff_holder = "default"

    if padding_pct is not None:
        pad_f = float(np.clip(float(padding_pct), 0.0, 0.35))
    else:
        pad_map: dict[str, Any] = {}
        try:
            from Core.config import RUNTIME_CONFIG

            raw_pm = RUNTIME_CONFIG.get("listing_crop_padding_pct")
            if isinstance(raw_pm, dict):
                pad_map = raw_pm
        except Exception:
            pad_map = {}
        default_pad = float(pad_map.get("default", 0.045))
        pad_f = float(np.clip(float(pad_map.get(eff_holder, default_pad)), 0.0, 0.35))

    # 3. Strict precedence physical card box resolution:
    #    manual_geometry_side > batch_geometry_side > live detect_physical_card_box()
    card_box = _resolve_listing_card_box_px(manual_geometry_side, iw, ih)
    if card_box is None:
        card_box = _resolve_listing_card_box_px(batch_geometry_side, iw, ih)
    if card_box is None:
        try:
            from Core.vision_grader import detect_physical_card_box

            det_holder = eff_holder if eff_holder in ("penny_sleeve", "toploader", "semi_rigid", "flatbed") else None
            det_box = detect_physical_card_box(rgb_im, holder_type=det_holder)
            card_box = _resolve_listing_card_box_px(list(det_box), iw, ih)
        except Exception:
            card_box = None
    if card_box is None:
        card_box = (0, 0, iw, ih)

    x1, y1, x2, y2 = card_box
    cw = max(1, x2 - x1)
    ch = max(1, y2 - y1)

    pad_x = max(1, int(round(cw * pad_f))) if pad_f > 0.0 else 0
    pad_y = max(1, int(round(ch * pad_f))) if pad_f > 0.0 else 0

    tx1 = x1 - pad_x
    tx2 = x2 + pad_x
    ty1 = y1 - pad_y
    ty2 = y2 + pad_y
    out_w = max(1, tx2 - tx1)
    out_h = max(1, ty2 - ty1)

    # 4. Exact symmetrical crop when full padded frame lies inside source bounds
    if tx1 >= 0 and ty1 >= 0 and tx2 <= iw and ty2 <= ih:
        return rgb_im.crop((tx1, ty1, tx2, ty2))

    # 5. Clean edge-matched bed padding for any side that hits the image boundary before pad_x / pad_y
    rgb_np = np.asarray(rgb_im, dtype=np.uint8)
    bed_rgb = _estimate_edge_matched_bed_rgb(rgb_np, card_box)
    canvas = np.empty((out_h, out_w, 3), dtype=np.uint8)
    canvas[:, :, 0] = bed_rgb[0]
    canvas[:, :, 1] = bed_rgb[1]
    canvas[:, :, 2] = bed_rgb[2]

    sx1 = max(0, tx1)
    sy1 = max(0, ty1)
    sx2 = min(iw, tx2)
    sy2 = min(ih, ty2)
    dx1 = sx1 - tx1
    dy1 = sy1 - ty1
    dx2 = dx1 + (sx2 - sx1)
    dy2 = dy1 + (sy2 - sy1)
    if sx2 > sx1 and sy2 > sy1:
        canvas[dy1:dy2, dx1:dx2] = rgb_np[sy1:sy2, sx1:sx2]

    return Image.fromarray(canvas, mode="RGB")


# ==============================================================================
# CARD SIZE CLASSIFICATION (STANDARD 2.5"x3.5", MINI 1.5"x2.625", OVERSIZED 5"x7")
# ==============================================================================
CARD_SIZE_SPECS_IN: dict[str, tuple[float, float]] = {
    "standard": (2.5, 3.5),
    "mini": (1.5, 2.625),
    "oversized": (5.0, 7.0),
}


def _coerce_box_px(
    raw_box: Optional[tuple[int, int, int, int] | list[float]],
    iw: int,
    ih: int,
) -> Optional[tuple[int, int, int, int]]:
    if raw_box is None or iw < 16 or ih < 16:
        return None
    if not (isinstance(raw_box, (list, tuple)) and len(raw_box) == 4):
        return None
    try:
        vals = [float(v) for v in raw_box]
    except Exception:
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    if max(abs(v) for v in vals) <= 1.05:
        ox, oy, ow, oh = vals
        if ow <= 0.02 or oh <= 0.02:
            return None
        x1 = max(0, min(iw - 1, int(round(ox * iw))))
        y1 = max(0, min(ih - 1, int(round(oy * ih))))
        x2 = max(x1 + 1, min(iw, int(round((ox + ow) * iw))))
        y2 = max(y1 + 1, min(ih, int(round((oy + oh) * ih))))
        return (x1, y1, x2, y2)
    x1, y1, x2, y2 = vals
    if x2 <= x1 or y2 <= y1:
        return None
    ix1 = max(0, min(iw - 1, int(round(x1))))
    iy1 = max(0, min(ih - 1, int(round(y1))))
    ix2 = max(ix1 + 1, min(iw, int(round(x2))))
    iy2 = max(iy1 + 1, min(ih, int(round(y2))))
    return (ix1, iy1, ix2, iy2)


def detect_card_size_class(
    front_img: Image.Image | np.ndarray,
    back_img: Optional[Image.Image | np.ndarray] = None,
    front_box: Optional[tuple[int, int, int, int] | list[float]] = None,
    back_box: Optional[tuple[int, int, int, int] | list[float]] = None,
    holder_box: Optional[tuple[int, int, int, int] | list[float]] = None,
    dpi: Optional[float] = None,
    card_size_hint: str = "auto",
    image_dpi: Optional[tuple[float, float] | list[float] | float] = None,
) -> dict:
    """
    Classifies a card scan into `"standard"` (2.5"x3.5"), `"mini"` (1.5"x2.625"),
    or `"oversized"` (5"x7") using aspect ratio, holder-pocket occupancy ratio,
    calibrated DPI physical dimensions, and optional explicit `card_size_hint`.

    DPI resolution rules:
      - Prefers valid embedded image DPI (`image_dpi` or `front_img.info.get("dpi")`,
        `72.0 <= d <= 2400.0`) over an unverified fallback `dpi` (e.g. default 600).
      - When no verified embedded DPI is available, relies on orientation-normalized
        aspect ratio (`~0.571` / `1.75` mini vs `~0.714` / `1.40` standard) and
        holder-area ratio rather than blindly dividing pixel width by 600 DPI
        (preventing 300-DPI Standard scans from being misclassified as Mini).
      - Explicit `card_size_hint` in `("standard", "mini", "oversized")` always locks
        `effective_card_size` with high confidence.
    """
    if isinstance(front_img, Image.Image):
        f_pil = front_img.convert("RGB")
        pil_dpi_raw = front_img.info.get("dpi")
    else:
        f_pil = Image.fromarray(_to_rgb_uint8(front_img), mode="RGB")
        pil_dpi_raw = None

    fw, fh = max(1, int(f_pil.width)), max(1, int(f_pil.height))
    f_box_px = _coerce_box_px(front_box, fw, fh)
    if f_box_px is None:
        try:
            from Core.vision_grader import detect_physical_card_box

            det_f = detect_physical_card_box(f_pil)
            f_box_px = _coerce_box_px(det_f, fw, fh)
        except Exception:
            f_box_px = None
    if f_box_px is None:
        f_box_px = (0, 0, fw, fh)

    cw_px = float(max(1, f_box_px[2] - f_box_px[0]))
    ch_px = float(max(1, f_box_px[3] - f_box_px[1]))
    card_area = cw_px * ch_px

    # Blend with back_box aspect if provided and valid
    card_ar = min(cw_px, ch_px) / max(cw_px, ch_px)
    if back_img is not None and back_box is not None:
        if isinstance(back_img, Image.Image):
            bw, bh = max(1, int(back_img.width)), max(1, int(back_img.height))
        else:
            b_rgb = _to_rgb_uint8(back_img)
            bh, bw = max(1, int(b_rgb.shape[0])), max(1, int(b_rgb.shape[1]))
        b_box_px = _coerce_box_px(back_box, bw, bh)
        if b_box_px is not None:
            bcw = float(max(1, b_box_px[2] - b_box_px[0]))
            bch = float(max(1, b_box_px[3] - b_box_px[1]))
            b_ar = min(bcw, bch) / max(bcw, bch)
            card_ar = 0.5 * (card_ar + b_ar)

    # Holder occupancy ratio
    h_box_px = _coerce_box_px(holder_box, fw, fh)
    if h_box_px is not None:
        h_area = float(max(1, (h_box_px[2] - h_box_px[0]) * (h_box_px[3] - h_box_px[1])))
        holder_area_ratio = float(np.clip(card_area / h_area, 0.0, 1.0))
        in_holder = True
    else:
        img_area = float(max(1, fw * fh))
        occ = float(np.clip(card_area / img_area, 0.0, 1.0))
        # Treat as inside a holder/bed frame when clear perimeter margins exist around the card
        has_margin = (
            f_box_px[0] >= max(8, int(round(fw * 0.03)))
            or (fw - f_box_px[2]) >= max(8, int(round(fw * 0.03)))
            or f_box_px[1] >= max(8, int(round(fh * 0.03)))
            or (fh - f_box_px[3]) >= max(8, int(round(fh * 0.03)))
        )
        holder_area_ratio = occ if has_margin else 0.0
        in_holder = bool(has_margin and occ < 0.88)

    # Calibrated physical dimensions in inches:
    # Prefer verified embedded image DPI (`image_dpi` or `front_img.info["dpi"]`) in [72, 2400]
    # over an unverified fallback `dpi` argument.
    def _parse_dpi_value(raw_val: Any, min_d: float = 72.0, max_d: float = 2400.0) -> float:
        if raw_val is None:
            return 0.0
        try:
            if isinstance(raw_val, (tuple, list)):
                if not raw_val:
                    return 0.0
                vals = [float(v) for v in raw_val[:2] if v is not None]
                vals = [v for v in vals if math.isfinite(v) and min_d <= v <= max_d]
                if not vals:
                    return 0.0
                return float(sum(vals) / len(vals))
            d_v = float(raw_val)
            if math.isfinite(d_v) and min_d <= d_v <= max_d:
                return d_v
        except Exception:
            return 0.0
        return 0.0

    embedded_src = image_dpi if image_dpi is not None else pil_dpi_raw
    verified_dpi = _parse_dpi_value(embedded_src, min_d=72.0, max_d=2400.0)
    fallback_dpi = _parse_dpi_value(dpi, min_d=50.0, max_d=2400.0)

    if verified_dpi > 0.0:
        eff_dpi = verified_dpi
        dpi_verified = True
    else:
        eff_dpi = fallback_dpi
        dpi_verified = False

    if eff_dpi > 0.0:
        phys_w = round(cw_px / eff_dpi, 3)
        phys_h = round(ch_px / eff_dpi, 3)
    else:
        phys_w = 0.0
        phys_h = 0.0

    min_phys = min(phys_w, phys_h) if (phys_w > 0.0 and phys_h > 0.0) else 0.0
    hint_clean = str(card_size_hint or "auto").strip().lower()
    if hint_clean not in ("standard", "mini", "oversized", "auto"):
        hint_clean = "auto"

    is_std_aspect = bool(0.65 <= card_ar <= 0.79)
    is_mini_aspect = bool(card_ar > 0.0 and card_ar <= 0.625)
    is_mini_holder = bool(in_holder and holder_area_ratio > 0.0 and holder_area_ratio <= 0.36)

    reasons: list[str] = []
    if min_phys >= 4.2 and (dpi_verified or not is_mini_aspect):
        detected_size = "oversized"
        size_conf = 0.96 if dpi_verified else 0.85
        reasons.append(f"physical_short_side={min_phys:.2f}in>=4.2in")
    else:
        mini_signals = 0
        if is_mini_aspect:
            mini_signals += 1
            reasons.append(f"aspect={card_ar:.3f}<=0.625")
        if is_mini_holder:
            mini_signals += 1
            reasons.append(f"holder_area_ratio={holder_area_ratio:.3f}<=0.36")
        if min_phys > 0.0 and min_phys < 2.1:
            if dpi_verified:
                mini_signals += 1
                reasons.append(f"verified_physical_short_side={min_phys:.2f}in<2.1in")
            elif (not is_std_aspect) or eff_dpi < 550.0:
                # Trust explicit lower-DPI calibration (<550 DPI) or non-standard AR;
                # ignore unverified high-DPI fallback (e.g. default 600 DPI) when AR matches Standard (~1.40)
                mini_signals += 1
                reasons.append(f"fallback_physical_short_side={min_phys:.2f}in<2.1in")
            else:
                reasons.append(
                    f"ignored_unverified_dpi_phys={min_phys:.2f}in(std_aspect={card_ar:.3f})"
                )

        if mini_signals > 0:
            detected_size = "mini"
            size_conf = 0.86 if mini_signals == 1 else (0.94 if mini_signals == 2 else 0.98)
        elif hint_clean == "oversized":
            detected_size = "oversized"
            size_conf = 0.95
            reasons.append("explicit_oversized_hint")
        else:
            detected_size = "standard"
            if is_std_aspect:
                size_conf = 0.92
                reasons.append(f"standard_aspect={card_ar:.3f}")
            else:
                size_conf = 0.75
                reasons.append(f"default_standard(aspect={card_ar:.3f})")

    if hint_clean in ("standard", "mini", "oversized"):
        effective_size = hint_clean
        size_conf = max(size_conf, 0.95)
        if hint_clean != detected_size:
            reasons.append(f"hint_override={hint_clean}")
    else:
        effective_size = detected_size

    return {
        "detected_card_size": detected_size,
        "effective_card_size": effective_size,
        "card_aspect_ratio": round(float(card_ar), 4),
        "holder_area_ratio": round(float(holder_area_ratio), 4),
        "physical_width_in": float(phys_w),
        "physical_height_in": float(phys_h),
        "dpi_used": round(float(eff_dpi), 2),
        "dpi_verified": bool(dpi_verified),
        "size_confidence": round(float(size_conf), 3),
        "reason": "; ".join(reasons) if reasons else "standard",
    }


# ==============================================================================
# FRONT <-> BACK HORIZONTAL GEOMETRY MIRRORING & ASSISTED EDGE SNAP
# ==============================================================================
def mirror_geometry_across_card(
    outer_card_rect_norm: list[float] | tuple[float, float, float, float],
    corners_norm: Optional[dict[str, list[float] | tuple[float, float]]] = None,
) -> dict:
    """Horizontally mirrors normalized outer card boundary `[x1, y1, x2, y2]` and
    optional 4-corner quad `{"tl", "tr", "bl", "br"}` across `x -> 1.0 - x` for
    Front <-> Back physical alignment. Never touches inner artwork box.
    """
    if not (isinstance(outer_card_rect_norm, (list, tuple)) and len(outer_card_rect_norm) == 4):
        raise ValueError(f"outer_card_rect_norm must be [x1, y1, x2, y2], got {outer_card_rect_norm!r}")
    x1, y1, x2, y2 = [float(v) for v in outer_card_rect_norm]
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        raise ValueError(f"outer_card_rect_norm contains non-finite values: {outer_card_rect_norm!r}")

    cx1 = float(np.clip(min(x1, x2), 0.0, 1.0))
    cy1 = float(np.clip(min(y1, y2), 0.0, 1.0))
    cx2 = float(np.clip(max(x1, x2), 0.0, 1.0))
    cy2 = float(np.clip(max(y1, y2), 0.0, 1.0))

    mx1 = round(float(np.clip(1.0 - cx2, 0.0, 1.0)), 4)
    my1 = round(float(np.clip(cy1, 0.0, 1.0)), 4)
    mx2 = round(float(np.clip(1.0 - cx1, 0.0, 1.0)), 4)
    my2 = round(float(np.clip(cy2, 0.0, 1.0)), 4)
    mw = round(float(np.clip(mx2 - mx1, 0.0, 1.0)), 4)
    mh = round(float(np.clip(my2 - my1, 0.0, 1.0)), 4)

    src_corners: dict[str, tuple[float, float]] = {
        "tl": (cx1, cy1),
        "tr": (cx2, cy1),
        "bl": (cx1, cy2),
        "br": (cx2, cy2),
    }
    if isinstance(corners_norm, dict) and all(
        isinstance(corners_norm.get(k), (list, tuple)) and len(corners_norm[k]) == 2
        for k in ("tl", "tr", "bl", "br")
    ):
        parsed_c: dict[str, tuple[float, float]] = {}
        valid_c = True
        for k in ("tl", "tr", "bl", "br"):
            try:
                px, py = float(corners_norm[k][0]), float(corners_norm[k][1])
                if not (math.isfinite(px) and math.isfinite(py)):
                    valid_c = False
                    break
                parsed_c[k] = (float(np.clip(px, 0.0, 1.0)), float(np.clip(py, 0.0, 1.0)))
            except Exception:
                valid_c = False
                break
        if valid_c:
            src_corners = parsed_c

    def _m_pt(pt: tuple[float, float]) -> list[float]:
        return [
            round(float(np.clip(1.0 - pt[0], 0.0, 1.0)), 4),
            round(float(np.clip(pt[1], 0.0, 1.0)), 4),
        ]

    mirrored_corners = {
        "tl": _m_pt(src_corners["tr"]),
        "tr": _m_pt(src_corners["tl"]),
        "bl": _m_pt(src_corners["br"]),
        "br": _m_pt(src_corners["bl"]),
    }

    return {
        "outer_card_rect_norm": [mx1, my1, mx2, my2],
        "outer_card_rect": [mx1, my1, mw, mh],
        "corners_norm": mirrored_corners,
    }


def _parabolic_subpixel_peak(arr: np.ndarray, idx: int) -> float:
    """3-point parabolic sub-pixel refinement around integer peak `idx`."""
    n = int(arr.size)
    if idx <= 0 or idx >= n - 1:
        return float(idx)
    y_m = float(arr[idx - 1])
    y_0 = float(arr[idx])
    y_p = float(arr[idx + 1])
    denom = y_m - 2.0 * y_0 + y_p
    if abs(denom) < 1e-6 or denom >= 0.0:
        return float(idx)
    delta = float(np.clip(0.5 * (y_m - y_p) / denom, -0.5, 0.5))
    return float(idx) + delta


def assisted_snap_card_edges(
    image_path: Path | str | Image.Image | np.ndarray,
    rough_outer_rect_norm: list[float] | tuple[float, float, float, float],
    *,
    straighten_deg: float = 0.0,
    band_ratio: float = 0.028,
    card_format: Optional[str] = None,
) -> dict:
    """Snaps a user-supplied rough outer card box `[x1, y1, x2, y2]` (normalized `0..1`)
    strictly within a narrow `±band_ratio` (clamped `8..48px`) corridor around each of
    the 4 rough sides using directional Scharr gradients, dust/glare-resistant aggregation,
    3-point parabolic sub-pixel peak refinement, and Huber line fitting.
    """
    _ = card_format  # reserved for format-aware telemetry/future tuning

    if not (isinstance(rough_outer_rect_norm, (list, tuple)) and len(rough_outer_rect_norm) == 4):
        raise ValueError(f"rough_outer_rect_norm must be [x1, y1, x2, y2], got {rough_outer_rect_norm!r}")
    rx1, ry1, rx2, ry2 = [float(v) for v in rough_outer_rect_norm]
    if not all(math.isfinite(v) for v in (rx1, ry1, rx2, ry2)):
        raise ValueError(f"rough_outer_rect_norm contains non-finite values: {rough_outer_rect_norm!r}")

    rx1 = float(np.clip(rx1, 0.0, 0.98))
    ry1 = float(np.clip(ry1, 0.0, 0.98))
    rx2 = float(np.clip(rx2, rx1 + 0.02, 1.0))
    ry2 = float(np.clip(ry2, ry1 + 0.02, 1.0))

    # Load image into RGB uint8
    if isinstance(image_path, (Path, str)):
        with Image.open(image_path) as im_fh:
            pil_rgb = ImageOps.exif_transpose(im_fh).convert("RGB")
            pil_rgb.load()
    elif isinstance(image_path, Image.Image):
        pil_rgb = image_path.convert("RGB")
    else:
        pil_rgb = Image.fromarray(_to_rgb_uint8(image_path), mode="RGB")

    # Virtually rotate working copy if user has active straighten preview angle
    s_deg = float(straighten_deg or 0.0)
    if math.isfinite(s_deg) and abs(s_deg) >= 1e-4:
        from Core.image_deskew import micro_rotate_card_image

        pil_rgb, _ = micro_rotate_card_image(pil_rgb, s_deg, recrop=True)

    rgb = np.ascontiguousarray(pil_rgb, dtype=np.uint8)
    ih, iw = int(rgb.shape[0]), int(rgb.shape[1])
    if ih < 16 or iw < 16:
        fallback_rect = [round(rx1, 4), round(ry1, 4), round(rx2, 4), round(ry2, 4)]
        return {
            "success": True,
            "snapped_outer_rect_norm": fallback_rect,
            "snapped_outer_rect": [round(rx1, 4), round(ry1, 4), round(rx2 - rx1, 4), round(ry2 - ry1, 4)],
            "snapped_corners_norm": {
                "tl": [round(rx1, 4), round(ry1, 4)],
                "tr": [round(rx2, 4), round(ry1, 4)],
                "bl": [round(rx1, 4), round(ry2, 4)],
                "br": [round(rx2, 4), round(ry2, 4)],
            },
            "suggested_delta_skew_deg": 0.0,
            "edge_confidence": {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0, "overall": 0.0},
            "edge_telemetry": {
                "gradient_polarity": {"left": 0, "right": 0, "top": 0, "bottom": 0, "dominant": "mixed"},
                "mean_edge_strength": 0.0,
                "border_luma_delta": 0.0,
                "card_aspect_ratio": round(min(rx2 - rx1, ry2 - ry1) / max(1e-4, max(rx2 - rx1, ry2 - ry1)), 4),
                "corridor_px": {"x": 8, "y": 8},
            },
            "used_fallback_sides": ["left", "right", "top", "bottom"],
        }

    band_r = float(np.clip(float(band_ratio), 0.005, 0.12))
    corr_x = int(np.clip(round(iw * band_r), 8, 48))
    corr_y = int(np.clip(round(ih * band_r), 8, 48))

    # Effective clamp in pixels so snapped edge never exceeds ±band_ratio OR ±corr_px
    max_dx = float(min(corr_x, max(1, int(math.floor(iw * band_r + 1e-6))))) if iw * band_r >= 8.0 else float(corr_x)
    max_dy = float(min(corr_y, max(1, int(math.floor(ih * band_r + 1e-6))))) if ih * band_r >= 8.0 else float(corr_y)

    px1 = rx1 * iw
    py1 = ry1 * ih
    px2 = rx2 * iw
    py2 = ry2 * ih

    # Compute Lab directional Scharr gradients (perpendicular to each edge)
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    l_ch = lab[:, :, 0]
    a_ch = lab[:, :, 1]
    b_ch = lab[:, :, 2]

    # Mild Gaussian blur (sigma=0.8) suppresses single-pixel scanner sensor noise without shifting edges
    l_sm = cv2.GaussianBlur(l_ch, (3, 3), 0.8)
    a_sm = cv2.GaussianBlur(a_ch, (3, 3), 0.8)
    b_sm = cv2.GaussianBlur(b_ch, (3, 3), 0.8)

    gx_l = cv2.Scharr(l_sm, cv2.CV_32F, 1, 0) / 16.0
    gy_l = cv2.Scharr(l_sm, cv2.CV_32F, 0, 1) / 16.0
    gx_a = cv2.Scharr(a_sm, cv2.CV_32F, 1, 0) / 16.0
    gy_a = cv2.Scharr(a_sm, cv2.CV_32F, 0, 1) / 16.0
    gx_b = cv2.Scharr(b_sm, cv2.CV_32F, 1, 0) / 16.0
    gy_b = cv2.Scharr(b_sm, cv2.CV_32F, 0, 1) / 16.0

    gx_mag = np.sqrt(gx_l * gx_l + 0.75 * gx_a * gx_a + 0.75 * gx_b * gx_b)
    gy_mag = np.sqrt(gy_l * gy_l + 0.75 * gy_a * gy_a + 0.75 * gy_b * gy_b)

    def _find_side_edge(
        side_name: str,
        rough_c: float,
        corr_px: int,
        max_delta: float,
        span_lo_f: float,
        span_hi_f: float,
    ) -> dict[str, Any]:
        is_horiz = side_name in ("top", "bottom")
        inward_sign = 1 if side_name in ("left", "top") else -1
        dim_lim = ih if is_horiz else iw
        ortho_lim = iw if is_horiz else ih

        span_len_raw = max(8.0, span_hi_f - span_lo_f)
        s0 = max(0, min(ortho_lim - 2, int(round(span_lo_f + 0.08 * span_len_raw))))
        s1 = max(s0 + 2, min(ortho_lim, int(round(span_hi_f - 0.08 * span_len_raw))))

        lo = max(0, int(math.floor(rough_c - corr_px)))
        hi = min(dim_lim, int(math.ceil(rough_c + corr_px)) + 1)
        if hi <= lo + 2 or s1 <= s0 + 4:
            line_fb = (0.0, 1.0, -rough_c) if is_horiz else (1.0, 0.0, -rough_c)
            return {
                "coord": rough_c,
                "line": line_fb,
                "conf": 0.0,
                "strength": 0.0,
                "polarity": 0,
                "luma_delta": 0.0,
                "fallback": True,
            }

        if is_horiz:
            g_strip = gy_mag[lo:hi, s0:s1]  # shape (N_search, N_span)
            gs_strip = gy_l[lo:hi, s0:s1]
        else:
            g_strip = gx_mag[s0:s1, lo:hi].T  # shape (N_search, N_span)
            gs_strip = gx_l[s0:s1, lo:hi].T

        n_search, n_span = g_strip.shape
        # Dust-resistant robust profile: clip top 10% outliers per candidate offset
        p90 = np.percentile(g_strip, 90, axis=1, keepdims=True)
        trimmed = np.mean(np.minimum(g_strip, p90), axis=1)

        # Consistency: fraction of span positions with active gradient near candidate offset
        g_max_strip = float(np.max(trimmed)) if trimmed.size else 0.0
        active_thr = max(6.0, 0.28 * g_max_strip)
        # Allow ±1px wobble along span for slight card tilt
        g_pad = np.pad(g_strip, ((1, 1), (0, 0)), mode="edge")
        local_max = np.maximum(np.maximum(g_pad[:-2, :], g_pad[1:-1, :]), g_pad[2:, :])
        consistency = np.mean(local_max >= active_thr, axis=1)

        # Evaluate sustained step-edge support (distinguishes true card edge from thin bright sleeve glare)
        step_support = np.zeros(n_search, dtype=np.float32)
        luma_deltas = np.zeros(n_search, dtype=np.float32)
        band_step = max(3, min(8, dim_lim // 40))
        for i in range(n_search):
            c_pos = lo + i
            out_a = max(0, min(dim_lim, c_pos - inward_sign * (band_step + 2)))
            out_b = max(0, min(dim_lim, c_pos - inward_sign * 2))
            in_a = max(0, min(dim_lim, c_pos + inward_sign * 2))
            in_b = max(0, min(dim_lim, c_pos + inward_sign * (band_step + 2)))
            oa, ob = min(out_a, out_b), max(out_a, out_b)
            ia, ib = min(in_a, in_b), max(in_a, in_b)
            if ob > oa and ib > ia:
                if is_horiz:
                    out_med = np.median(lab[oa:ob, s0:s1, :], axis=(0, 1))
                    in_med = np.median(lab[ia:ib, s0:s1, :], axis=(0, 1))
                else:
                    out_med = np.median(lab[s0:s1, oa:ob, :], axis=(0, 1))
                    in_med = np.median(lab[s0:s1, ia:ib, :], axis=(0, 1))
                diff_lab = float(np.linalg.norm(in_med - out_med))
                step_support[i] = min(1.0, diff_lab / 18.0)
                luma_deltas[i] = abs(float(in_med[0] - out_med[0]))

        # Combined score: dust-trimmed gradient * consistency * step-edge factor
        # Thin specular glare line has near-zero step_support (same bed color on both sides),
        # so weighting by (0.20 + 0.80 * step_support) cleanly rejects outer sleeve glare!
        score = trimmed * (0.30 + 0.70 * consistency) * (0.20 + 0.80 * step_support)

        if score.size == 0 or float(np.max(score)) < 1.5:
            line_fb = (0.0, 1.0, -rough_c) if is_horiz else (1.0, 0.0, -rough_c)
            return {
                "coord": rough_c,
                "line": line_fb,
                "conf": 0.0,
                "strength": 0.0,
                "polarity": 0,
                "luma_delta": 0.0,
                "fallback": True,
            }

        best_idx = int(np.argmax(score))
        best_score = float(score[best_idx])

        # If an inward candidate peak has strong score (>= 0.78 * best) and significantly better step_support
        # (e.g. outer sleeve glare vs true card border), prefer the true inner step edge.
        inward_indices = range(best_idx + 1, n_search) if inward_sign > 0 else range(best_idx - 1, -1, -1)
        for cand_i in inward_indices:
            if float(score[cand_i]) >= 0.78 * best_score and float(step_support[cand_i]) > float(step_support[best_idx]) + 0.18:
                best_idx = cand_i
                best_score = float(score[cand_i])
                break

        sub_idx = _parabolic_subpixel_peak(score, best_idx)
        snapped_c = float(np.clip(lo + sub_idx, rough_c - max_delta, rough_c + max_delta))
        snapped_c = float(np.clip(snapped_c, 0.0, float(dim_lim - 1)))

        med_score = float(np.median(score))
        snr = (best_score - med_score) / max(med_score, 0.5)
        cons_best = float(consistency[best_idx])
        step_best = float(step_support[best_idx])
        abs_factor = min(1.0, best_score / 12.0)
        conf = float(np.clip(abs_factor * (0.45 * cons_best + 0.30 * step_best + 0.25 * min(1.0, snr / 3.0)), 0.0, 1.0))

        if conf < 0.22:
            line_fb = (0.0, 1.0, -rough_c) if is_horiz else (1.0, 0.0, -rough_c)
            return {
                "coord": rough_c,
                "line": line_fb,
                "conf": round(conf, 4),
                "strength": round(min(1.0, float(trimmed[best_idx]) / 40.0), 4),
                "polarity": 0,
                "luma_delta": round(float(luma_deltas[best_idx]), 2),
                "fallback": True,
            }

        # Signed luma polarity across snapped edge going inward (+1 dark->bright, -1 bright->dark)
        signed_med = float(np.median(gs_strip[best_idx, :])) * float(inward_sign)
        polarity = 1 if signed_med > 1.5 else (-1 if signed_med < -1.5 else 0)

        # Fit clean Huber line along the snapped edge within ±3px band
        n_bins = min(24, max(8, n_span // 12))
        edges_idx = np.linspace(0, n_span, n_bins + 1, dtype=int)
        band_half = 3
        b_lo = max(0, best_idx - band_half)
        b_hi = min(n_search, best_idx + band_half + 1)
        fit_pts: list[tuple[float, float]] = []
        for bi in range(n_bins):
            bs0, bs1 = int(edges_idx[bi]), int(edges_idx[bi + 1])
            if bs1 <= bs0:
                continue
            bin_prof = np.mean(g_strip[b_lo:b_hi, bs0:bs1], axis=1)
            if bin_prof.size == 0 or float(np.max(bin_prof)) < active_thr * 0.6:
                continue
            pk_local = int(np.argmax(bin_prof))
            pk_sub = _parabolic_subpixel_peak(bin_prof, pk_local)
            c_fit = float(lo + b_lo + pk_sub)
            o_fit = float(s0 + 0.5 * (bs0 + bs1))
            if is_horiz:
                fit_pts.append((o_fit, c_fit))
            else:
                fit_pts.append((c_fit, o_fit))

        line_abc: tuple[float, float, float]
        if len(fit_pts) >= 5:
            pts_np = np.asarray(fit_pts, dtype=np.float32).reshape(-1, 1, 2)
            vx, vy, x0, y0 = [float(v) for v in cv2.fitLine(pts_np, cv2.DIST_HUBER, 0, 0.01, 0.01).reshape(4)]
            max_slope = math.tan(math.radians(4.5))
            if is_horiz and abs(vx) > 0.7 and abs(vy / max(abs(vx), 1e-6)) <= max_slope:
                a, b = -vy, vx
                nrm = math.hypot(a, b) or 1.0
                a, b = a / nrm, b / nrm
                c = -(a * x0 + b * y0)
                line_abc = (a, b, c)
            elif (not is_horiz) and abs(vy) > 0.7 and abs(vx / max(abs(vy), 1e-6)) <= max_slope:
                a, b = -vy, vx
                nrm = math.hypot(a, b) or 1.0
                a, b = a / nrm, b / nrm
                c = -(a * x0 + b * y0)
                line_abc = (a, b, c)
            else:
                line_abc = (0.0, 1.0, -snapped_c) if is_horiz else (1.0, 0.0, -snapped_c)
        else:
            line_abc = (0.0, 1.0, -snapped_c) if is_horiz else (1.0, 0.0, -snapped_c)

        return {
            "coord": snapped_c,
            "line": line_abc,
            "conf": round(conf, 4),
            "strength": round(min(1.0, float(trimmed[best_idx]) / 40.0), 4),
            "polarity": int(polarity),
            "luma_delta": round(float(luma_deltas[best_idx]), 2),
            "fallback": False,
        }

    res_l = _find_side_edge("left", px1, corr_x, max_dx, py1, py2)
    res_r = _find_side_edge("right", px2, corr_x, max_dx, py1, py2)
    res_t = _find_side_edge("top", py1, corr_y, max_dy, px1, px2)
    res_b = _find_side_edge("bottom", py2, corr_y, max_dy, px1, px2)

    sides_map = {"left": res_l, "right": res_r, "top": res_t, "bottom": res_b}
    used_fallback = [k for k in ("left", "right", "top", "bottom") if sides_map[k]["fallback"]]

    # Intersect fitted lines to extract 4 corners, clamped strictly within corridor
    def _clamp_pt(pt: Optional[tuple[float, float]], ref_x: float, ref_y: float) -> tuple[float, float]:
        if pt is None or not (math.isfinite(pt[0]) and math.isfinite(pt[1])):
            return (ref_x, ref_y)
        cx = float(np.clip(pt[0], max(0.0, ref_x - max_dx), min(float(iw), ref_x + max_dx)))
        cy = float(np.clip(pt[1], max(0.0, ref_y - max_dy), min(float(ih), ref_y + max_dy)))
        return (cx, cy)

    tl_px = _clamp_pt(_intersect_lines(res_t["line"], res_l["line"]), px1, py1)
    tr_px = _clamp_pt(_intersect_lines(res_t["line"], res_r["line"]), px2, py1)
    bl_px = _clamp_pt(_intersect_lines(res_b["line"], res_l["line"]), px1, py2)
    br_px = _clamp_pt(_intersect_lines(res_b["line"], res_r["line"]), px2, py2)

    # Final snapped outer rect clamped strictly within corridor & valid ordering
    sx1 = float(np.clip(res_l["coord"], max(0.0, px1 - max_dx), min(float(iw - 2), px1 + max_dx)))
    sx2 = float(np.clip(res_r["coord"], max(sx1 + 2.0, px2 - max_dx), min(float(iw), px2 + max_dx)))
    sy1 = float(np.clip(res_t["coord"], max(0.0, py1 - max_dy), min(float(ih - 2), py1 + max_dy)))
    sy2 = float(np.clip(res_b["coord"], max(sy1 + 2.0, py2 - max_dy), min(float(ih), py2 + max_dy)))

    nx1 = round(float(np.clip(sx1 / float(iw), 0.0, 1.0)), 4)
    ny1 = round(float(np.clip(sy1 / float(ih), 0.0, 1.0)), 4)
    nx2 = round(float(np.clip(sx2 / float(iw), nx1, 1.0)), 4)
    ny2 = round(float(np.clip(sy2 / float(ih), ny1, 1.0)), 4)
    nw = round(float(np.clip(nx2 - nx1, 0.0, 1.0)), 4)
    nh = round(float(np.clip(ny2 - ny1, 0.0, 1.0)), 4)

    def _norm_pt(pt: tuple[float, float]) -> list[float]:
        return [
            round(float(np.clip(pt[0] / float(iw), 0.0, 1.0)), 4),
            round(float(np.clip(pt[1] / float(ih), 0.0, 1.0)), 4),
        ]

    snapped_corners_norm = {
        "tl": _norm_pt(tl_px),
        "tr": _norm_pt(tr_px),
        "bl": _norm_pt(bl_px),
        "br": _norm_pt(br_px),
    }

    # Residual skew estimate from snapped edges (clamped to [-4.0, +4.0])
    ang_samples: list[tuple[float, float]] = []
    if not res_t["fallback"] and (tr_px[0] - tl_px[0]) > 8.0:
        ang_samples.append((math.degrees(math.atan2(tr_px[1] - tl_px[1], tr_px[0] - tl_px[0])), max(0.1, res_t["conf"])))
    if not res_b["fallback"] and (br_px[0] - bl_px[0]) > 8.0:
        ang_samples.append((math.degrees(math.atan2(br_px[1] - bl_px[1], br_px[0] - bl_px[0])), max(0.1, res_b["conf"])))
    if not res_l["fallback"] and (bl_px[1] - tl_px[1]) > 8.0:
        ang_samples.append((-math.degrees(math.atan2(bl_px[0] - tl_px[0], bl_px[1] - tl_px[1])), max(0.1, res_l["conf"])))
    if not res_r["fallback"] and (br_px[1] - tr_px[1]) > 8.0:
        ang_samples.append((-math.degrees(math.atan2(br_px[0] - tr_px[0], br_px[1] - tr_px[1])), max(0.1, res_r["conf"])))

    if ang_samples:
        w_sum = sum(w for _, w in ang_samples)
        raw_skew = sum(a * w for a, w in ang_samples) / max(1e-6, w_sum)
        suggested_delta_skew_deg = round(float(np.clip(raw_skew, -4.0, 4.0)), 3)
    else:
        suggested_delta_skew_deg = 0.0

    confs = [float(sides_map[k]["conf"]) for k in ("left", "right", "top", "bottom")]
    overall_conf = round(float(np.mean(confs)), 4)
    pol_sum = sum(int(sides_map[k]["polarity"]) for k in ("left", "right", "top", "bottom"))
    dominant_pol = "dark_to_light" if pol_sum > 0 else ("light_to_dark" if pol_sum < 0 else "mixed")
    mean_strength = round(float(np.mean([float(sides_map[k]["strength"]) for k in ("left", "right", "top", "bottom")])), 4)
    luma_vals = [float(sides_map[k]["luma_delta"]) for k in ("left", "right", "top", "bottom") if not sides_map[k]["fallback"]]
    border_luma_delta = round(float(np.mean(luma_vals)) if luma_vals else 0.0, 2)
    sw_px = max(1.0, sx2 - sx1)
    sh_px = max(1.0, sy2 - sy1)
    card_ar = round(min(sw_px, sh_px) / max(sw_px, sh_px), 4)

    return {
        "success": True,
        "snapped_outer_rect_norm": [nx1, ny1, nx2, ny2],
        "snapped_outer_rect": [nx1, ny1, nw, nh],
        "snapped_corners_norm": snapped_corners_norm,
        "suggested_delta_skew_deg": suggested_delta_skew_deg,
        "edge_confidence": {
            "left": round(float(res_l["conf"]), 4),
            "right": round(float(res_r["conf"]), 4),
            "top": round(float(res_t["conf"]), 4),
            "bottom": round(float(res_b["conf"]), 4),
            "overall": overall_conf,
        },
        "edge_telemetry": {
            "gradient_polarity": {
                "left": int(res_l["polarity"]),
                "right": int(res_r["polarity"]),
                "top": int(res_t["polarity"]),
                "bottom": int(res_b["polarity"]),
                "dominant": dominant_pol,
            },
            "mean_edge_strength": mean_strength,
            "border_luma_delta": border_luma_delta,
            "card_aspect_ratio": card_ar,
            "corridor_px": {"x": int(corr_x), "y": int(corr_y)},
        },
        "used_fallback_sides": used_fallback,
    }
