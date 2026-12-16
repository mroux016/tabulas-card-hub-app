from __future__ import annotations

"""
Core/prototype_composites.py — Zone-Decomposed Card & Parallel Composite Prototype Engine (v0.28.0).

Provides:
  - Reference Cleaner: auto-margin trimmer (1%–4% black/white scanner margins on Set Library `_F`/`_B`
    TCDB uploads), phase-correlation alignment (`cv2.phaseCorrelate`) against canonical `[Base]` `_F`,
    and `<500px` low-resolution down-weighting.
  - Dual Vector Decomposition:
      1. `Subject_Vec` (`160-d` inner `18%–82%` artwork/layout ZNCC + Lab descriptor, plus optional
         DINOv2 semantic vector via `Core.neural_vision` when locally loaded) + `8x12` localized
         patch grid signature (`(12, 8, 6)` catching foil stamps, blue autograph ink & relic windows).
         Averaged across a card and its true parallels to form `Proto_Card[(Set, Design_Family_Root, Card_Number)]`,
         strictly separating shared card numbers across distinct subsets/variations!
      2. `Finish_Vec` (`112-d` inner-card `0.8%–3.3%` border CIELAB histogram + `Med`/`P85`/`P95` chroma
         + spatial hue spread + specular/crackle/glitter/polka-dot texture + card-surface foil summary)
         + `Card-Relative Residual (Variant - Base_of_Same_Card)` isolating pure foil shifts on borderless
         inserts (`Gameday Drip`, `8-Bit Ballers`, `Topps Finest`, `Stadium Club`).
         Averaged across sibling cards to form `Proto_Finish[(Set, Design_Family_Root, Parallel_Subset)]`,
         explicitly marking `Team Color Border` / `Color Match` as `is_team_conditioned=True` (keyed per team,
         NEVER averaged across different MLB/NFL/NBA teams!).
  - Compact `float16` immutable generation cache under `<get_live_base_dir()>/Cache/System/Prototypes/`
    with atomic `prototypes_active.json` pointer.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Optional

import cv2
import numpy as np
from PIL import Image

import Core.config as _cfg
from Core.catalog_mmap import (
    canonical_design_family_key,
    ensure_shared_catalog,
    resolve_design_family_root,
)
from Core.config import (
    atomic_write_bytes,
    atomic_write_text,
    canonical_set_key,
    canonical_subset_key,
    get_live_base_dir,
    get_live_set_library_root,
    interprocess_file_lock,
    norm,
    parse_unified_card_filename,
    prepare_sandbox_cow_write_path,
    resolve_sandbox_read_path,
    resolve_sandbox_write_path,
)
from Core.scope_filters import subset_matches_truncated_prefix

__version__ = "0.28.0-beta.1"

PROTOTYPE_SCHEMA_VERSION = "v28_zone_prototypes_fp16_1"
SUBJECT_DIM = 160
FINISH_DIM = 112
PATCH_GRID_SHAPE = (12, 8, 6)

_TEAM_CONDITIONED_PARALLEL_RE = re.compile(
    r"\b(?:team\s+color(?:\s+border)?|team\s+border|color\s+match)\b",
    re.IGNORECASE,
)

_BORDERLESS_NAME_HINT_RE = re.compile(
    r"\b(?:stadium\s+club|topps\s+finest|finest|chrome\s+cosmic|cosmic\s+chrome|"
    r"gameday\s+drip|8[\s\-]*bit\s+ballers|true\s+photo|gallery|inception|luminaries)\b",
    re.IGNORECASE,
)

_PROTO_CACHE_LOCK = threading.RLock()
_MEM_PROTO_LIBRARIES: dict[tuple[str, int], "PrototypeLibrary"] = {}

_SCANNER_MEM_LOCK = threading.RLock()
_SCANNER_MEM_CACHE: dict[tuple[str, int], dict[tuple[str, str, str], dict[str, Any]]] = {}
_MINI_NAME_HINT_RE = re.compile(
    r"\b(?:mini|tobacco|t206|topps\s+206|a\s*&\s*g\s+back|brooklyn\s+back|no\s+number)\b",
    re.IGNORECASE,
)


def _coerce_bgr(img: np.ndarray | Image.Image) -> np.ndarray:
    if isinstance(img, Image.Image):
        rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    arr = np.asarray(img)
    if arr.size == 0:
        return np.zeros((1, 1, 3), dtype=np.uint8)
    if arr.dtype == np.uint8:
        arr_u8 = arr
    elif arr.dtype == np.uint16:
        arr_u8 = (arr >> 8).astype(np.uint8)
    else:
        arr_f = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=255.0, neginf=0.0)
        f_max = float(arr_f.max()) if arr_f.size > 0 else 0.0
        if 0.0 < f_max <= 1.001 and np.issubdtype(arr.dtype, np.floating):
            arr_f = arr_f * 255.0
        elif f_max > 255.5 and np.issubdtype(arr.dtype, np.integer):
            arr_f = arr_f / 257.0
        arr_u8 = np.clip(np.round(arr_f), 0.0, 255.0).astype(np.uint8)
    if arr_u8.ndim == 2:
        return cv2.cvtColor(arr_u8, cv2.COLOR_GRAY2BGR)
    if arr_u8.ndim == 3:
        ch = arr_u8.shape[2]
        if ch == 1:
            return cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2BGR)
        if ch == 2:
            return cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2BGR)
        if ch == 4:
            return cv2.cvtColor(arr_u8, cv2.COLOR_BGRA2BGR)
        if ch >= 3:
            return np.ascontiguousarray(arr_u8[:, :, :3], dtype=np.uint8)
    return np.zeros((1, 1, 3), dtype=np.uint8)


def _l2_norm(vec: np.ndarray, eps: float = 1e-6) -> np.ndarray:
    arr = np.nan_to_num(np.asarray(vec, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    n = float(np.linalg.norm(arr))
    return (arr / n).astype(np.float32) if n > eps else np.zeros_like(arr, dtype=np.float32)


def is_team_conditioned_parallel(subset_name: str) -> bool:
    """Returns True for `Team Color Border` / `Team Color` / `Color Match` parallels."""
    return bool(_TEAM_CONDITIONED_PARALLEL_RE.search(str(subset_name or "")))


def compute_low_res_weight(height: int, width: int) -> float:
    """
    Down-weights low-resolution (`<500px` min or max dimension) Set Library TCDB uploads
    when forming `Proto_Card` and `Proto_Finish` composites.
    """
    min_d = int(min(height, width))
    max_d = int(max(height, width))
    if min_d >= 500 and max_d >= 500:
        return 1.0
    if max_d < 500:
        return round(float(np.clip(((max_d / 500.0) ** 2) * 0.45, 0.08, 0.45)), 4)
    return round(float(np.clip(0.45 + 0.45 * (min_d / 500.0), 0.35, 0.88)), 4)


def trim_scanner_margins_bgr(
    bgr: np.ndarray,
    max_trim_pct: float = 0.042,
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """
    Auto-margin trimmer stripping `1%–4%` uniform black or dead-white scanner background bars
    around Set Library `_F`/`_B` TCDB uploads while preserving printed card borders.
    Returns `(trimmed_bgr, (top_px, bottom_px, left_px, right_px))`.
    """
    h, w = bgr.shape[:2]
    if h < 60 or w < 60:
        return bgr, (0, 0, 0, 0)

    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    s_ch = hsv[:, :, 1].astype(np.float32)
    v_ch = hsv[:, :, 2].astype(np.float32)

    max_y = max(2, int(round(h * max_trim_pct)))
    max_x = max(2, int(round(w * max_trim_pct)))
    mid_y1, mid_y2 = int(h * 0.15), int(h * 0.85)
    mid_x1, mid_x2 = int(w * 0.15), int(w * 0.85)

    # Interior reference brightness just inside the 5.5%..9% card border zone
    in_y_ref = float(np.median(v_ch[max(max_y + 2, int(h * 0.06)) : max(max_y + 6, int(h * 0.10)), mid_x1:mid_x2]))
    in_x_ref = float(np.median(v_ch[mid_y1:mid_y2, max(max_x + 2, int(w * 0.06)) : max(max_x + 6, int(w * 0.10))]))

    def _scan_margin(strip_v: np.ndarray, strip_s: np.ndarray, interior_v: float) -> int:
        # strip_v has shape `(max_span, length_along_edge)` ordered from outer edge inward
        n_steps = strip_v.shape[0]
        if n_steps < 2:
            return 0
        row_med_v = np.median(strip_v, axis=1)
        row_std_v = np.std(strip_v, axis=1)
        row_med_s = np.median(strip_s, axis=1)

        # Case A: Dark/black scanner lid margin (`V < 38`, low std, while interior or transition rises)
        if row_med_v[0] < 38.0 and row_std_v[0] < 16.0:
            trim = 0
            for idx in range(n_steps):
                if row_med_v[idx] < 42.0 and row_std_v[idx] < 18.0:
                    trim = idx + 1
                else:
                    break
            # Only strip if there is a real step transition into the card (avoid trimming solid black-border cards unless outer is distinctly darker/uniform)
            if trim > 0 and (
                (trim < n_steps and row_med_v[min(n_steps - 1, trim)] >= row_med_v[0] + 18.0)
                or interior_v >= row_med_v[0] + 28.0
            ):
                if trim < n_steps:
                    return trim
        # Case B: Dead-white scanner background bar (`V > 247`, `S < 10`, `std < 6`) outside a non-white card edge
        if row_med_v[0] > 247.0 and row_med_s[0] < 10.0 and row_std_v[0] < 6.0:
            trim = 0
            for idx in range(n_steps):
                if row_med_v[idx] > 246.0 and row_med_s[idx] < 12.0 and row_std_v[idx] < 7.5:
                    trim = idx + 1
                else:
                    break
            if 0 < trim < n_steps:
                next_v = float(row_med_v[trim])
                next_s = float(row_med_s[trim])
                if (247.0 - next_v) >= 16.0 or next_s >= 22.0:
                    return trim
        return 0

    t_trim = _scan_margin(v_ch[:max_y, mid_x1:mid_x2], s_ch[:max_y, mid_x1:mid_x2], in_y_ref)
    b_trim = _scan_margin(v_ch[h - max_y : h, mid_x1:mid_x2][::-1, :], s_ch[h - max_y : h, mid_x1:mid_x2][::-1, :], in_y_ref)
    l_trim = _scan_margin(v_ch[mid_y1:mid_y2, :max_x].T, s_ch[mid_y1:mid_y2, :max_x].T, in_x_ref)
    r_trim = _scan_margin(v_ch[mid_y1:mid_y2, w - max_x : w][:, ::-1].T, s_ch[mid_y1:mid_y2, w - max_x : w][:, ::-1].T, in_x_ref)

    y1 = min(t_trim, h // 10)
    y2 = max(y1 + 40, h - min(b_trim, h // 10))
    x1 = min(l_trim, w // 10)
    x2 = max(x1 + 40, w - min(r_trim, w // 10))
    if y1 == 0 and y2 == h and x1 == 0 and x2 == w:
        return bgr, (0, 0, 0, 0)
    return np.ascontiguousarray(bgr[y1:y2, x1:x2]), (y1, h - y2, x1, w - x2)


def align_reference_to_base_bgr(
    variant_bgr: np.ndarray,
    base_ref_bgr: np.ndarray,
    max_shift_pct: float = 0.06,
) -> tuple[np.ndarray, tuple[float, float], float]:
    """
    Aligns `variant_bgr` to canonical `base_ref_bgr` via sub-pixel `cv2.phaseCorrelate`
    on inner-artwork gradient magnitude so parallel TCDB uploads register cleanly.
    Returns `(aligned_bgr, (dx_px, dy_px), response)`.
    """
    vh, vw = variant_bgr.shape[:2]
    if vh < 60 or vw < 60 or base_ref_bgr is None or base_ref_bgr.size == 0:
        return variant_bgr, (0.0, 0.0), 0.0

    reg_w, reg_h = (280, 200) if vw > vh else (200, 280)
    var_rs = cv2.resize(variant_bgr, (reg_w, reg_h), interpolation=cv2.INTER_AREA)
    base_rs = cv2.resize(base_ref_bgr, (reg_w, reg_h), interpolation=cv2.INTER_AREA)

    def _edge_energy(im_bgr: np.ndarray) -> np.ndarray:
        g = cv2.cvtColor(im_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
        mag = cv2.magnitude(gx, gy)
        # Focus on inner 14%..86% artwork/frame so colored parallel outer borders don't bias shift
        mask = np.zeros_like(mag)
        my1, my2 = int(reg_h * 0.14), int(reg_h * 0.86)
        mx1, mx2 = int(reg_w * 0.14), int(reg_w * 0.86)
        mask[my1:my2, mx1:mx2] = mag[my1:my2, mx1:mx2]
        return mask

    e_var = _edge_energy(var_rs)
    e_base = _edge_energy(base_rs)
    hann = cv2.createHanningWindow((reg_w, reg_h), cv2.CV_32F)
    (dx_reg, dy_reg), resp = cv2.phaseCorrelate(e_var, e_base, hann)

    dx_pct = float(dx_reg) / float(reg_w)
    dy_pct = float(dy_reg) / float(reg_h)
    if resp < 0.06 or abs(dx_pct) > max_shift_pct or abs(dy_pct) > max_shift_pct:
        return variant_bgr, (0.0, 0.0), float(resp)

    dx_px = dx_pct * float(vw)
    dy_px = dy_pct * float(vh)
    if abs(dx_px) < 0.35 and abs(dy_px) < 0.35:
        return variant_bgr, (dx_px, dy_px), float(resp)

    mat = np.array([[1.0, 0.0, dx_px], [0.0, 1.0, dy_px]], dtype=np.float32)
    warped = cv2.warpAffine(
        variant_bgr,
        mat,
        (vw, vh),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )
    return warped, (round(dx_px, 3), round(dy_px, 3)), round(float(resp), 4)


def clean_reference_image(
    img_bgr: np.ndarray | Image.Image,
    base_ref_bgr: Optional[np.ndarray | Image.Image] = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """
    Runs Reference Cleaner:
      1. Auto-margin trimmer (1%–4% black/white scanner margins)
      2. Optional phase-correlation alignment against canonical `[Base]` `_F`
      3. Low-resolution (`<500px`) weight calculation
    """
    bgr = _coerce_bgr(img_bgr)
    orig_h, orig_w = bgr.shape[:2]
    low_res_w = compute_low_res_weight(orig_h, orig_w)
    trimmed, trim_px = trim_scanner_margins_bgr(bgr)
    shift_xy = (0.0, 0.0)
    align_resp = 0.0
    if base_ref_bgr is not None:
        base_clean, _ = trim_scanner_margins_bgr(_coerce_bgr(base_ref_bgr))
        trimmed, shift_xy, align_resp = align_reference_to_base_bgr(trimmed, base_clean)
    return trimmed, {
        "orig_size": (orig_w, orig_h),
        "clean_size": (int(trimmed.shape[1]), int(trimmed.shape[0])),
        "trimmed_px": trim_px,
        "phase_shift_px": shift_xy,
        "phase_response": align_resp,
        "low_res_weight": low_res_w,
    }


def _detect_borderless_front_visual(sm_bgr: np.ndarray) -> bool:
    """
    Auto-detects whether a front card image is full-bleed / borderless (`is_borderless_front`):
      - Checks `0.8%–3.3%` outer strips across Top, Bottom, Left, Right for artwork bleed
        (either high along-edge luminance/chromatic variance OR large cross-side color spread
        such as sky at top vs grass/turf at bottom) AND absence of a continuous inner frame line
        inside `1.8%–9.5%`.
    """
    sh, sw = sm_bgr.shape[:2]
    gray = cv2.cvtColor(sm_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    lab = cv2.cvtColor(sm_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    hsv = cv2.cvtColor(sm_bgr, cv2.COLOR_BGR2HSV).astype(np.float32)

    my1, my2 = int(sh * 0.18), int(sh * 0.82)
    mx1, mx2 = int(sw * 0.18), int(sw * 0.82)

    ox = max(2, int(round(sw * 0.008)))
    ix = max(ox + 3, int(round(sw * 0.033)))
    oy = max(2, int(round(sh * 0.008)))
    iy = max(oy + 3, int(round(sh * 0.033)))

    strips_lab = [
        lab[oy:iy, mx1:mx2].reshape(-1, 3),            # Top
        lab[sh - iy : sh - oy, mx1:mx2].reshape(-1, 3),  # Bottom
        lab[my1:my2, ox:ix].reshape(-1, 3),            # Left
        lab[my1:my2, sw - ix : sw - ox].reshape(-1, 3),  # Right
    ]
    strips_sat = [
        hsv[oy:iy, mx1:mx2, 1].reshape(-1),
        hsv[sh - iy : sh - oy, mx1:mx2, 1].reshape(-1),
        hsv[my1:my2, ox:ix, 1].reshape(-1),
        hsv[my1:my2, sw - ix : sw - ox, 1].reshape(-1),
    ]

    side_means = [np.mean(s, axis=0) for s in strips_lab if s.size >= 3]
    cross_side_spread = 0.0
    for i in range(len(side_means)):
        for j in range(i + 1, len(side_means)):
            d = float(np.linalg.norm(side_means[i] - side_means[j]))
            if d > cross_side_spread:
                cross_side_spread = d

    along_l_stds = [float(np.std(s[:, 0])) for s in strips_lab if s.size >= 3]
    along_s_stds = [float(np.std(s)) for s in strips_sat if s.size >= 3]
    med_l_std = float(np.median(along_l_stds)) if along_l_stds else 0.0
    med_s_std = float(np.median(along_s_stds)) if along_s_stds else 0.0

    # Check for continuous printed rectangular frame line inside 1.8%..9.5%
    gx_mat = np.abs(cv2.Sobel(gray[my1:my2, :], cv2.CV_32F, 1, 0, ksize=3))
    gy_mat = np.abs(cv2.Sobel(gray[:, mx1:mx2], cv2.CV_32F, 0, 1, ksize=3))
    cont_x = (gx_mat > 13.0).mean(axis=0)
    cont_y = (gy_mat > 13.0).mean(axis=1)
    grad_x = gx_mat.mean(axis=0) * (0.5 + cont_x)
    grad_y = gy_mat.mean(axis=1) * (0.5 + cont_y)

    fx1, fx2 = max(3, int(sw * 0.018)), max(8, int(sw * 0.095))
    fy1, fy2 = max(3, int(sh * 0.018)), max(8, int(sh * 0.095))
    has_lr_frame = (
        fx2 > fx1 + 2
        and float(np.max(cont_x[fx1:fx2])) >= 0.58
        and float(np.max(cont_x[::-1][fx1:fx2])) >= 0.58
        and float(np.max(grad_x[fx1:fx2])) >= 2.25 * max(1.0, float(np.median(grad_x[fx1:fx2])))
        and float(np.max(grad_x[::-1][fx1:fx2])) >= 2.25 * max(1.0, float(np.median(grad_x[::-1][fx1:fx2])))
    )
    has_tb_frame = (
        fy2 > fy1 + 2
        and float(np.max(cont_y[fy1:fy2])) >= 0.58
        and float(np.max(cont_y[::-1][fy1:fy2])) >= 0.58
        and float(np.max(grad_y[fy1:fy2])) >= 2.25 * max(1.0, float(np.median(grad_y[fy1:fy2])))
        and float(np.max(grad_y[::-1][fy1:fy2])) >= 2.25 * max(1.0, float(np.median(grad_y[::-1][fy1:fy2])))
    )
    has_full_frame = bool(has_lr_frame and has_tb_frame)

    if has_full_frame:
        return False
    if cross_side_spread >= 18.0:
        return True
    if med_l_std >= 22.0 and med_s_std >= 14.0:
        return True
    return False


def has_uniform_outer_border_frame(
    img: np.ndarray | Image.Image,
    *,
    is_rgb: bool = False,
) -> bool:
    """
    Returns True when a tight-cropped inner card has a uniform outer border frame (`0.8%–3.3%`),
    used by Stage-1 `True Photo` Borderless Gate to hard-veto `True Photo` / `True Photo Variation`
    on bordered cards.
    """
    if isinstance(img, Image.Image):
        bgr = _coerce_bgr(img)
    else:
        arr = np.asarray(img)
        if arr.size == 0:
            return False
        if is_rgb and arr.ndim == 3 and arr.shape[2] >= 3:
            bgr = cv2.cvtColor(np.asarray(arr[:, :, :3], dtype=np.uint8), cv2.COLOR_RGB2BGR)
        else:
            bgr = _coerce_bgr(arr)
    fh, fw = bgr.shape[:2]
    if fh < 32 or fw < 32:
        return False
    target_wh = (350, 250) if fw > fh else (250, 350)
    sm_bgr = cv2.resize(bgr, target_wh, interpolation=cv2.INTER_AREA)
    return not _detect_borderless_front_visual(sm_bgr)


def is_macro_snippet_reference(
    img: Any,
    *,
    base_ref_img: Any = None,
    subset_name: str = "",
    is_rgb: bool = False,
) -> tuple[bool, str]:
    """
    Detects partial macro-zoom TCDB reference uploads (e.g. `First Card 1/1` corner-only zooms
    or `Real One Relics` swatch-only crops whose aspect ratio or edge structure is not a full card)
    so they are excluded from full-card `Proto_Finish` and template similarity.
    """
    if img is None:
        return True, "empty_reference"
    if isinstance(img, (str, Path)):
        bgr = _imread_unicode_bgr(Path(img))
        if bgr is None:
            return True, "unreadable_reference"
    elif isinstance(img, Image.Image):
        bgr = _coerce_bgr(img)
    else:
        arr = np.asarray(img)
        if arr.size == 0:
            return True, "empty_reference"
        if is_rgb and arr.ndim == 3 and arr.shape[2] >= 3:
            bgr = cv2.cvtColor(np.asarray(arr[:, :, :3], dtype=np.uint8), cv2.COLOR_RGB2BGR)
        else:
            bgr = _coerce_bgr(arr)

    h0, w0 = bgr.shape[:2]
    if min(h0, w0) < 24:
        return True, f"tiny_snippet({w0}x{h0})"
    raw_aspect = float(max(h0, w0)) / float(max(1, min(h0, w0)))
    if max(h0, w0) < 96 and 1.18 <= raw_aspect <= 1.66:
        return False, "valid_small_card_tensor"

    trimmed, _ = trim_scanner_margins_bgr(bgr)
    th, tw = trimmed.shape[:2]
    if min(th, tw) < 24:
        return True, f"tiny_trimmed_snippet({tw}x{th})"

    aspect = float(max(th, tw)) / float(max(1, min(th, tw)))
    is_mini_hint = bool(_MINI_NAME_HINT_RE.search(str(subset_name or "")))
    max_allowed_aspect = 1.98 if is_mini_hint else 1.66
    if aspect < 1.18 or aspect > max_allowed_aspect:
        return True, f"non_card_aspect({aspect:.2f})"

    # Check for L-shaped / 1-2 edge corner-zoom macro crop:
    # A zoomed-in corner photo balloons the 3% physical card border to >=9% flat strip on 1-2 sides
    # while the opposite 2 edges slice directly through high-gradient photo/text/swatch interior!
    target_wh = (280, 200) if tw > th else (200, 280)
    sm = cv2.resize(trimmed, target_wh, interpolation=cv2.INTER_AREA)
    sh, sw = sm.shape[:2]
    lab = cv2.cvtColor(sm, cv2.COLOR_BGR2LAB).astype(np.float32)
    gray = cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY).astype(np.float32)

    band_t = lab[2 : max(5, int(sh * 0.11)), int(sw * 0.15) : int(sw * 0.85)]
    band_b = lab[sh - max(5, int(sh * 0.11)) : sh - 2, int(sw * 0.15) : int(sw * 0.85)]
    band_l = lab[int(sh * 0.15) : int(sh * 0.85), 2 : max(5, int(sw * 0.11))]
    band_r = lab[int(sh * 0.15) : int(sh * 0.85), sw - max(5, int(sw * 0.11)) : sw - 2]

    edge_t = gray[0:3, int(sw * 0.15) : int(sw * 0.85)]
    edge_b = gray[sh - 3 : sh, int(sw * 0.15) : int(sw * 0.85)]
    edge_l = gray[int(sh * 0.15) : int(sh * 0.85), 0:3]
    edge_r = gray[int(sh * 0.15) : int(sh * 0.85), sw - 3 : sw]

    std_bands = [
        float(np.std(band_t[:, :, 0])),
        float(np.std(band_b[:, :, 0])),
        float(np.std(band_l[:, :, 0])),
        float(np.std(band_r[:, :, 0])),
    ]
    std_edges = [
        float(np.std(edge_t)),
        float(np.std(edge_b)),
        float(np.std(edge_l)),
        float(np.std(edge_r)),
    ]
    means_lab = [
        np.mean(band_t.reshape(-1, 3), axis=0),
        np.mean(band_b.reshape(-1, 3), axis=0),
        np.mean(band_l.reshape(-1, 3), axis=0),
        np.mean(band_r.reshape(-1, 3), axis=0),
    ]
    de_tb = float(np.linalg.norm(means_lab[0] - means_lab[1]))
    de_lr = float(np.linalg.norm(means_lab[2] - means_lab[3]))

    # Top-vs-Bottom AND Left-vs-Right both show one thick dead-flat margin (<4.5 std over 11% depth)
    # and the opposite side slicing straight through high-variance interior (>20 std at pixel 0..2, dE > 36)
    tb_corner_cut = (
        (std_bands[0] < 4.5 and std_edges[1] > 20.0 and de_tb > 36.0)
        or (std_bands[1] < 4.5 and std_edges[0] > 20.0 and de_tb > 36.0)
    )
    lr_corner_cut = (
        (std_bands[2] < 4.5 and std_edges[3] > 20.0 and de_lr > 36.0)
        or (std_bands[3] < 4.5 and std_edges[2] > 20.0 and de_lr > 36.0)
    )
    if tb_corner_cut and lr_corner_cut:
        return True, "asymmetric_corner_macro_crop"

    if base_ref_img is not None:
        try:
            if isinstance(base_ref_img, (str, Path)):
                b_bgr = _imread_unicode_bgr(Path(base_ref_img))
            elif isinstance(base_ref_img, Image.Image):
                b_bgr = _coerce_bgr(base_ref_img)
            else:
                b_arr = np.asarray(base_ref_img)
                b_bgr = (
                    cv2.cvtColor(np.asarray(b_arr[:, :, :3], dtype=np.uint8), cv2.COLOR_RGB2BGR)
                    if (is_rgb and b_arr.ndim == 3 and b_arr.shape[2] >= 3)
                    else _coerce_bgr(b_arr)
                )
            if b_bgr is not None and b_bgr.size > 0:
                b_trim, _ = trim_scanner_margins_bgr(b_bgr)
                b_sm = cv2.resize(b_trim, target_wh, interpolation=cv2.INTER_AREA)
                cand_subj, _, _ = _extract_subject_and_patch_grid(sm)
                base_subj, _, _ = _extract_subject_and_patch_grid(b_sm)
                full_subj_sim = float(np.dot(cand_subj, base_subj))
                if full_subj_sim < 0.45:
                    b_gray = cv2.cvtColor(b_sm, cv2.COLOR_BGR2GRAY)
                    c_gray = cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY)
                    best_sub_ncc = -1.0
                    for sc_f in (0.30, 0.38, 0.46, 0.55):
                        tw_s = max(24, int(round(sw * sc_f)))
                        th_s = max(24, int(round(sh * sc_f)))
                        if tw_s >= sw - 8 or th_s >= sh - 8:
                            continue
                        tpl = cv2.resize(c_gray, (tw_s, th_s), interpolation=cv2.INTER_AREA)
                        if float(np.std(tpl)) < 6.0:
                            continue
                        res_tm = cv2.matchTemplate(b_gray, tpl, cv2.TM_CCOEFF_NORMED)
                        m_val = float(np.max(res_tm))
                        if m_val > best_sub_ncc:
                            best_sub_ncc = m_val
                    if best_sub_ncc >= 0.72:
                        return True, f"subpatch_macro_zoom(ncc={best_sub_ncc:.2f},fullSim={full_subj_sim:.2f})"
        except Exception:
            pass

    return False, ""


def _extract_subject_and_patch_grid(sm_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
    """
    Extracts:
      1. `subject_vec` (`160-d` L2-normalized inner `18%–82%` artwork/layout descriptor)
      2. `patch_grid_8x12` (`(12, 8, 6)` localized signature over `4%–96%` catching small stamps,
         blue autograph ink & relic windows)
      3. Optional `dino_subject_vec` (`384-d`) if `Core.neural_vision` DINOv2 ONNX is already active.
    """
    sh, sw = sm_bgr.shape[:2]
    iy1, iy2 = int(round(sh * 0.18)), int(round(sh * 0.82))
    ix1, ix2 = int(round(sw * 0.18)), int(round(sw * 0.82))
    inner = sm_bgr[iy1:iy2, ix1:ix2]
    inner_blur = cv2.GaussianBlur(inner, (3, 3), 0.7)

    gray_in = cv2.cvtColor(inner_blur, cv2.COLOR_BGR2GRAY).astype(np.float32)
    lab_in = cv2.cvtColor(inner_blur, cv2.COLOR_BGR2LAB).astype(np.float32)

    # 8x10 zero-mean unit-norm luminance ZNCC (80-d)
    lum_grid = cv2.resize(gray_in, (8, 10), interpolation=cv2.INTER_AREA).reshape(-1)
    lum_zm = lum_grid - float(np.mean(lum_grid))
    lum_norm = lum_zm / max(4.0, float(np.linalg.norm(lum_zm)))

    # 6x8 zero-mean unit-norm gradient magnitude ZNCC (48-d)
    gx = cv2.Sobel(gray_in, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_in, cv2.CV_32F, 0, 1, ksize=3)
    gmag = cv2.magnitude(gx, gy)
    grad_grid = cv2.resize(gmag, (6, 8), interpolation=cv2.INTER_AREA).reshape(-1)
    grad_zm = grad_grid - float(np.mean(grad_grid))
    grad_norm = grad_zm / max(4.0, float(np.linalg.norm(grad_zm)))

    # 4x4 Lab (a, b) spatial chromatic layout (32-d)
    ab_4x4 = cv2.resize(lab_in[:, :, 1:3] - 128.0, (4, 4), interpolation=cv2.INTER_AREA).reshape(-1) / 64.0
    ab_norm = ab_4x4 / max(0.35, float(np.linalg.norm(ab_4x4)))

    subj_raw = np.concatenate([0.68 * lum_norm, 0.62 * grad_norm, 0.39 * ab_norm]).astype(np.float32)
    subject_vec = _l2_norm(subj_raw)

    # 8x12 localized patch grid over [4%..96%] of card height/width -> shape (12, 8, 6)
    py1, py2 = max(1, int(round(sh * 0.04))), min(sh - 1, int(round(sh * 0.96)))
    px1, px2 = max(1, int(round(sw * 0.04))), min(sw - 1, int(round(sw * 0.96)))
    card_zone = sm_bgr[py1:py2, px1:px2]
    cz_rs = cv2.resize(card_zone, (160, 240), interpolation=cv2.INTER_AREA)  # exact 20x20 per cell!
    cz_lab = cv2.cvtColor(cz_rs, cv2.COLOR_BGR2LAB).astype(np.float32)
    cz_gray = cv2.cvtColor(cz_rs, cv2.COLOR_BGR2GRAY).astype(np.float32)
    cz_gx = cv2.Sobel(cz_gray, cv2.CV_32F, 1, 0, ksize=3)
    cz_gy = cv2.Sobel(cz_gray, cv2.CV_32F, 0, 1, ksize=3)
    cz_gmag = cv2.magnitude(cz_gx, cz_gy)

    # Vectorized reshape `(12, 20, 8, 20, ...)` -> `(12, 8, 400, ...)` for <0.2ms execution!
    lab_cells = cz_lab.reshape(12, 20, 8, 20, 3).transpose(0, 2, 1, 3, 4).reshape(12, 8, 400, 3)
    grad_cells = cz_gmag.reshape(12, 20, 8, 20).transpose(0, 2, 1, 3).reshape(12, 8, 400)

    mean_l_c = np.mean(lab_cells[:, :, :, 0], axis=2) / 255.0
    mean_a_c = (np.mean(lab_cells[:, :, :, 1], axis=2) - 128.0) / 128.0
    mean_b_c = (np.mean(lab_cells[:, :, :, 2], axis=2) - 128.0) / 128.0
    chroma_cells = np.sqrt((lab_cells[:, :, :, 1] - 128.0) ** 2 + (lab_cells[:, :, :, 2] - 128.0) ** 2)
    p90_chroma_c = np.percentile(chroma_cells, 90, axis=2) / 128.0
    # Blue ink tail: thin blue Sharpie strokes produce negative `(b - 128)` tail at P10!
    p10_b_c = np.percentile(lab_cells[:, :, :, 2], 10, axis=2)
    blue_ink_c = np.maximum(0.0, 128.0 - p10_b_c) / 128.0
    p85_grad_c = np.percentile(grad_cells, 85, axis=2) / 128.0

    patch_grid_8x12 = np.stack(
        [mean_l_c, mean_a_c, mean_b_c, p90_chroma_c, blue_ink_c, p85_grad_c],
        axis=-1,
    ).astype(np.float32)

    # Optional DINOv2 center/inner vector when already available locally on disk (never downloads!)
    dino_vec: Optional[np.ndarray] = None
    try:
        from Core.config import DINOV2_MODEL_FILENAME as _CFG_DINO  # type: ignore[attr-defined]
    except Exception:
        _CFG_DINO = "dinov2_vits14.onnx"
    try:
        from Core.neural_vision import NEURAL_MODELS_DIR, get_neural_embedding_engine, is_neural_embeddings_enabled

        if is_neural_embeddings_enabled() and (NEURAL_MODELS_DIR / _CFG_DINO).exists():
            eng = get_neural_embedding_engine(load_now=True)
            if eng is not None and eng.is_ready:
                inner_rgb = cv2.cvtColor(inner, cv2.COLOR_BGR2RGB)
                desc = eng.extract_descriptor(inner_rgb, include_color_foil=False, include_patch_tokens=False)
                if isinstance(desc, dict) and desc.get("vec") is not None:
                    dino_vec = _l2_norm(np.asarray(desc["vec"], dtype=np.float32))
    except Exception:
        dino_vec = None

    return subject_vec, patch_grid_8x12, dino_vec


def _extract_finish_and_border_stats(sm_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """
    Extracts `finish_vec` (`112-d` L2-normalized), `raw_finish_vec` (`112-d` linear features for
    `Variant - Base_of_Same_Card` residual cancellation), and `border_stats` on the inner-card
    `0.8%–3.3%` border ring + full-card `6%–94%` surface foil summary.
    """
    sh, sw = sm_bgr.shape[:2]
    ox = max(2, int(round(sw * 0.008)))
    ix = max(ox + 3, int(round(sw * 0.033)))
    oy = max(2, int(round(sh * 0.008)))
    iy = max(oy + 3, int(round(sh * 0.033)))

    ring_mask = np.zeros((sh, sw), dtype=bool)
    ring_mask[oy : sh - oy, ox : sw - ox] = True
    ring_mask[iy : sh - iy, ix : sw - ix] = False
    ring_u8 = ring_mask.astype(np.uint8)

    lab_u8 = cv2.cvtColor(sm_bgr, cv2.COLOR_BGR2LAB)
    hsv_u8 = cv2.cvtColor(sm_bgr, cv2.COLOR_BGR2HSV)
    gray_f = cv2.cvtColor(sm_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    lab = lab_u8.astype(np.float32)
    hsv = hsv_u8.astype(np.float32)

    l_v = lab[:, :, 0][ring_mask]
    a_v = lab[:, :, 1][ring_mask]
    b_v = lab[:, :, 2][ring_mask]
    h_v = hsv[:, :, 0][ring_mask]
    s_v = hsv[:, :, 1][ring_mask]
    v_v = hsv[:, :, 2][ring_mask]

    chroma = np.sqrt((a_v - 128.0) ** 2 + (b_v - 128.0) ** 2)
    mean_l = float(np.mean(l_v))
    mean_a = float(np.mean(a_v))
    mean_b = float(np.mean(b_v))
    med_chroma = float(np.percentile(chroma, 50))
    p85_chroma = float(np.percentile(chroma, 85))
    p95_chroma = float(np.percentile(chroma, 95))
    v_std = float(np.std(v_v))
    sat_med = float(np.percentile(s_v, 50))
    sat_p85 = float(np.percentile(s_v, 85))

    # Normalized density histograms on 0.8%–3.3% border ring (12 + 20 + 20 + 24 = 76 dims)
    n_ring = max(1.0, float(np.sum(ring_mask)))
    l_hist = (cv2.calcHist([lab_u8], [0], ring_u8, [12], [0, 256]).flatten() / n_ring).astype(np.float32)
    a_hist = (cv2.calcHist([lab_u8], [1], ring_u8, [20], [0, 256]).flatten() / n_ring).astype(np.float32)
    b_hist = (cv2.calcHist([lab_u8], [2], ring_u8, [20], [0, 256]).flatten() / n_ring).astype(np.float32)
    # Weight hue histogram by saturation mask so neutral white noise doesn't pollute hue bins
    sat_ring_u8 = ((ring_mask) & (s_v_full := (hsv[:, :, 1] >= 24.0))).astype(np.uint8)
    n_sat_ring = float(np.sum(sat_ring_u8))
    if n_sat_ring >= 10.0:
        hue_hist = (cv2.calcHist([hsv_u8], [0], sat_ring_u8, [24], [0, 180]).flatten() / n_ring).astype(np.float32)
    else:
        hue_hist = np.zeros(24, dtype=np.float32)

    # Spatial hue spread across 8 border segments (distinguishes Rainbow/Holo Foil from solid colors)
    seg_vecs: list[tuple[float, float]] = []
    seg_slices = [
        (slice(oy, iy), slice(ox, sw // 2)),
        (slice(oy, iy), slice(sw // 2, sw - ox)),
        (slice(sh - iy, sh - oy), slice(ox, sw // 2)),
        (slice(sh - iy, sh - oy), slice(sw // 2, sw - ox)),
        (slice(oy, sh // 2), slice(ox, ix)),
        (slice(sh // 2, sh - oy), slice(ox, ix)),
        (slice(oy, sh // 2), slice(sw - ix, sw - ox)),
        (slice(sh // 2, sh - oy), slice(sw - ix, sw - ox)),
    ]
    for sy_s, sx_s in seg_slices:
        sh_seg = hsv[sy_s, sx_s, 0].reshape(-1)
        ss_seg = hsv[sy_s, sx_s, 1].reshape(-1)
        valid_h = sh_seg[ss_seg >= 28.0]
        if valid_h.size >= 6:
            ang = valid_h * (2.0 * np.pi / 180.0)
            seg_vecs.append((float(np.mean(np.cos(ang))), float(np.mean(np.sin(ang)))))
    if len(seg_vecs) >= 3:
        mc = float(np.mean([x[0] for x in seg_vecs]))
        ms = float(np.mean([x[1] for x in seg_vecs]))
        resultant = float(np.hypot(mc, ms))
        spatial_hue_spread = float(np.clip(1.0 - resultant, 0.0, 1.0))
    else:
        spatial_hue_spread = 0.0

    # Entropy of saturated hue bins
    sat_h = h_v[s_v >= 28.0]
    if sat_h.size >= 12:
        hb, _ = np.histogram(sat_h, bins=18, range=(0.0, 180.0))
        hp = hb.astype(np.float32) / max(1.0, float(np.sum(hb)))
        hp = hp[hp > 0.0]
        hue_entropy = float(-np.sum(hp * np.log2(hp)) / np.log2(18.0))
    else:
        hue_entropy = 0.0

    # Specular / crackle / glitter / polka-dot texture descriptors
    specular = float(np.clip((float(np.percentile(v_v, 95)) - float(np.percentile(v_v, 50))) / 95.0, 0.0, 1.0))
    lap_abs = np.abs(cv2.Laplacian(gray_f, cv2.CV_32F, ksize=3))
    crackle = float(np.clip(float(np.percentile(lap_abs[ring_mask], 90)) / 85.0, 0.0, 1.0))
    # Glitter / Sandglitter pinpoint bright micro-peaks
    g_blur5 = cv2.GaussianBlur(gray_f, (5, 5), 1.2)
    pinpoint = (gray_f - g_blur5)[ring_mask]
    glitter = float(np.clip(float(np.mean(pinpoint > 20.0)) * 8.0, 0.0, 1.0))
    # Polka-dot / Bubbles / Diamante medium-scale Difference-of-Gaussians
    dog = np.abs(cv2.GaussianBlur(gray_f, (5, 5), 1.1) - cv2.GaussianBlur(gray_f, (13, 13), 3.0))[ring_mask]
    polka_dot = float(np.clip(float(np.percentile(dog, 90)) / 32.0, 0.0, 1.0))

    ab_norm_scalar = float(np.hypot(mean_a - 128.0, mean_b - 128.0)) / 128.0

    border_scalars_16 = np.array(
        [
            (mean_l - 128.0) / 128.0,
            (mean_a - 128.0) / 64.0,
            (mean_b - 128.0) / 64.0,
            med_chroma / 80.0,
            p85_chroma / 95.0,
            p95_chroma / 110.0,
            v_std / 80.0,
            spatial_hue_spread,
            hue_entropy,
            specular,
            crackle,
            glitter,
            polka_dot,
            sat_med / 255.0,
            sat_p85 / 255.0,
            ab_norm_scalar,
        ],
        dtype=np.float32,
    )

    # Full-card [6%..94%] surface foil/color summary (20 dims — enables borderless residual cancellation!)
    sy1, sy2 = int(round(sh * 0.06)), int(round(sh * 0.94))
    sx1, sx2 = int(round(sw * 0.06)), int(round(sw * 0.94))
    surf_lab = lab[sy1:sy2, sx1:sx2]
    surf_hsv_u8 = hsv_u8[sy1:sy2, sx1:sx2]
    surf_hsv = hsv[sy1:sy2, sx1:sx2]
    surf_lap = lap_abs[sy1:sy2, sx1:sx2]
    surf_ch = np.sqrt((surf_lab[:, :, 1] - 128.0) ** 2 + (surf_lab[:, :, 2] - 128.0) ** 2)
    n_surf = max(1.0, float(surf_lab.shape[0] * surf_lab.shape[1]))
    surf_sat_mask = (surf_hsv[:, :, 1] >= 24.0).astype(np.uint8)
    surf_hue_12 = (cv2.calcHist([surf_hsv_u8], [0], surf_sat_mask, [12], [0, 180]).flatten() / n_surf).astype(np.float32)
    surf_scalars_8 = np.array(
        [
            (float(np.mean(surf_lab[:, :, 0])) - 128.0) / 128.0,
            (float(np.mean(surf_lab[:, :, 1])) - 128.0) / 64.0,
            (float(np.mean(surf_lab[:, :, 2])) - 128.0) / 64.0,
            float(np.percentile(surf_ch, 50)) / 80.0,
            float(np.percentile(surf_ch, 85)) / 95.0,
            float(np.percentile(surf_ch, 95)) / 110.0,
            float(np.clip((float(np.percentile(surf_hsv[:, :, 2], 95)) - float(np.percentile(surf_hsv[:, :, 2], 50))) / 95.0, 0.0, 1.0)),
            float(np.clip(float(np.percentile(surf_lap, 90)) / 85.0, 0.0, 1.0)),
        ],
        dtype=np.float32,
    )

    raw_finish_vec = np.concatenate(
        [
            l_hist * 0.55,
            a_hist * 1.45,
            b_hist * 1.45,
            hue_hist * 1.35,
            border_scalars_16 * 0.90,
            surf_scalars_8 * 0.65,
            surf_hue_12 * 0.85,
        ]
    ).astype(np.float32)
    finish_vec = _l2_norm(raw_finish_vec)

    # Circular dominant hue for human-readable diagnostics
    sat_w = np.maximum(s_v, 1.0)
    ang_r = (h_v * 2.0) * (np.pi / 180.0)
    mean_ang = float(np.arctan2(np.sum(sat_w * np.sin(ang_r)), np.sum(sat_w * np.cos(ang_r))))
    if mean_ang < 0:
        mean_ang += 2.0 * np.pi
    mean_h = (mean_ang * 180.0 / np.pi) * 0.5

    dom_color = "neutral"
    if float(np.mean(v_v)) < 58.0 and sat_med < 85.0:
        dom_color = "black"
    elif sat_p85 >= 42.0 and p85_chroma >= 16.0:
        if 16.0 <= mean_h <= 38.0 and mean_b >= 142.0:
            dom_color = "yellow_gold"
        elif 8.0 <= mean_h < 16.0:
            dom_color = "orange"
        elif 85.0 <= mean_h <= 128.0:
            dom_color = "blue"
        elif 40.0 <= mean_h < 85.0:
            dom_color = "green"
        elif 128.0 < mean_h <= 155.0:
            dom_color = "purple"
        elif mean_h <= 8.0 or mean_h > 155.0:
            dom_color = "red_pink"

    border_stats = {
        "mean_l": round(mean_l, 3),
        "mean_a": round(mean_a, 3),
        "mean_b": round(mean_b, 3),
        "mean_h": round(mean_h, 2),
        "med_chroma": round(med_chroma, 3),
        "p85_chroma": round(p85_chroma, 3),
        "p95_chroma": round(p95_chroma, 3),
        "v_std": round(v_std, 3),
        "sat_med": round(sat_med, 3),
        "sat_p85": round(sat_p85, 3),
        "spatial_hue_spread": round(spatial_hue_spread, 4),
        "hue_entropy": round(hue_entropy, 4),
        "specular": round(specular, 4),
        "crackle": round(crackle, 4),
        "glitter": round(glitter, 4),
        "polka_dot": round(polka_dot, 4),
        "dominant_color": dom_color,
    }
    return finish_vec, raw_finish_vec, border_stats


def _extract_back_cardboard_stats(back_bgr: np.ndarray) -> dict[str, Any]:
    """
    Extracts Back cardboard tint & stock texture stats for Phase 3A Gate 4
    (`Golden Mirror` rich gold back vs `Vintage Stock` warm kraft/roughness vs normal `[Base]` `_B`).
    """
    sh, sw = (280, 200) if back_bgr.shape[0] >= back_bgr.shape[1] else (200, 280)
    sm = cv2.resize(back_bgr, (sw, sh), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(sm, cv2.COLOR_BGR2HSV).astype(np.float32)
    lab = cv2.cvtColor(sm, cv2.COLOR_BGR2LAB).astype(np.float32)
    gray = cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY).astype(np.float32)

    h = hsv[:, :, 0]
    s = hsv[:, :, 1]
    v = hsv[:, :, 2]
    a_c = lab[:, :, 1]
    b_c = lab[:, :, 2]

    gold_mask = (
        (h >= 13.0)
        & (h <= 35.0)
        & (s >= 50.0)
        & (v >= 95.0)
        & (b_c >= 142.0)
        & (a_c >= 118.0)
        & (a_c <= 154.0)
    )
    bdr_mask = np.ones((sh, sw), dtype=bool)
    bdr_mask[int(sh * 0.12) : int(sh * 0.88), int(sw * 0.12) : int(sw * 0.88)] = False
    gold_score = float(0.45 * np.mean(gold_mask) + 0.55 * np.mean(gold_mask[bdr_mask]))

    # Vintage Stock / Heritage kraft cardboard tint: warm tan/sepia border & paper stock
    bdr_l = float(np.median(lab[:, :, 0][bdr_mask]))
    bdr_a = float(np.median(a_c[bdr_mask]))
    bdr_b = float(np.median(b_c[bdr_mask]))
    kraft_mask = (
        (lab[:, :, 0] >= 125.0)
        & (lab[:, :, 0] <= 228.0)
        & (b_c >= 138.0)
        & (a_c >= 127.0)
        & (a_c <= 146.0)
        & (s >= 22.0)
        & (s <= 115.0)
    )
    vintage_kraft_score = float(np.mean(kraft_mask[bdr_mask]))
    hp_rough = float(np.mean(np.abs(gray - cv2.GaussianBlur(gray, (5, 5), 1.0))[bdr_mask]))

    return {
        "mean_l": round(float(np.mean(lab[:, :, 0])), 3),
        "mean_a": round(float(np.mean(a_c)), 3),
        "mean_b": round(float(np.mean(b_c)), 3),
        "border_l": round(bdr_l, 3),
        "border_a": round(bdr_a, 3),
        "border_b": round(bdr_b, 3),
        "gold_back_score": round(gold_score, 4),
        "vintage_kraft_score": round(vintage_kraft_score, 4),
        "stock_roughness": round(hp_rough, 3),
    }


def extract_card_dual_vectors(
    front_bgr: np.ndarray | Image.Image,
    back_bgr: Optional[np.ndarray | Image.Image] = None,
    *,
    clean_reference: bool = False,
    base_ref_bgr: Optional[np.ndarray | Image.Image] = None,
    holder_type: str = "auto",
    source_hint: str = "",
    strip_holder: bool = False,
    subset_name: str = "",
) -> dict[str, Any]:
    """
    Extracts zone-decomposed card vectors and border/surface statistics:
      - `subject_vec`: `160-d` float32 L2-normalized inner `18%–82%` artwork/layout descriptor
      - `patch_grid_8x12`: `(12, 8, 6)` float32 localized patch grid signature
      - `finish_vec`: `112-d` float32 L2-normalized `0.8%–3.3%` border + foil finish descriptor
      - `border_stats`: dict (`med_chroma`, `p85_chroma`, `p95_chroma`, `v_std`, `spatial_hue_spread`, etc.)
      - `is_borderless_front`: bool
      - `is_macro_snippet`: bool (True when a reference upload is a partial corner/swatch zoom)
      - `low_res_weight`: float (`1.0` for `>=500px`, down-weighted for `<500px`)
    """
    f_bgr = _coerce_bgr(front_bgr)
    if not clean_reference and (strip_holder or str(holder_type or "").lower() not in ("", "raw", "none")):
        try:
            from Core.parallel_inference import locate_inner_card_in_toploader

            f_rgb_in = cv2.cvtColor(f_bgr, cv2.COLOR_BGR2RGB)
            tl_f = locate_inner_card_in_toploader(f_rgb_in, holder_type=holder_type, source_hint=source_hint)
            if tl_f.get("holder_stripped") or tl_f.get("is_toploader"):
                f_bgr = cv2.cvtColor(tl_f["inner_crop_rgb"], cv2.COLOR_RGB2BGR)
        except Exception:
            pass

    orig_h, orig_w = f_bgr.shape[:2]
    low_res_weight = compute_low_res_weight(orig_h, orig_w)
    clean_meta: Optional[dict[str, Any]] = None
    is_macro = False
    macro_reason = ""
    if clean_reference:
        is_macro, macro_reason = is_macro_snippet_reference(
            f_bgr,
            base_ref_img=base_ref_bgr,
            subset_name=subset_name,
            is_rgb=False,
        )
        f_bgr, clean_meta = clean_reference_image(f_bgr, base_ref_bgr=base_ref_bgr if not is_macro else None)

    fh, fw = f_bgr.shape[:2]
    target_wh = (350, 250) if fw > fh else (250, 350)
    sm_bgr = cv2.resize(f_bgr, target_wh, interpolation=cv2.INTER_AREA)

    subject_vec, patch_grid_8x12, dino_vec = _extract_subject_and_patch_grid(sm_bgr)
    finish_vec, raw_finish_vec, border_stats = _extract_finish_and_border_stats(sm_bgr)
    is_borderless = _detect_borderless_front_visual(sm_bgr)

    back_stats: Optional[dict[str, Any]] = None
    if back_bgr is not None:
        b_bgr = _coerce_bgr(back_bgr)
        if not clean_reference and (strip_holder or str(holder_type or "").lower() not in ("", "raw", "none")):
            try:
                from Core.parallel_inference import locate_inner_card_in_toploader

                b_rgb_in = cv2.cvtColor(b_bgr, cv2.COLOR_BGR2RGB)
                tl_b = locate_inner_card_in_toploader(b_rgb_in, holder_type=holder_type, source_hint=source_hint)
                if tl_b.get("holder_stripped") or tl_b.get("is_toploader"):
                    b_bgr = cv2.cvtColor(tl_b["inner_crop_rgb"], cv2.COLOR_RGB2BGR)
            except Exception:
                pass
        if clean_reference:
            b_bgr, _ = trim_scanner_margins_bgr(b_bgr)
        back_stats = _extract_back_cardboard_stats(b_bgr)

    out: dict[str, Any] = {
        "subject_vec": subject_vec,
        "patch_grid_8x12": patch_grid_8x12,
        "finish_vec": finish_vec,
        "_raw_finish_vec": raw_finish_vec,
        "border_stats": border_stats,
        "is_borderless_front": bool(is_borderless),
        "has_uniform_outer_border": not bool(is_borderless),
        "is_macro_snippet": bool(is_macro),
        "macro_reason": macro_reason,
        "low_res_weight": float(low_res_weight),
        "back_stats": back_stats,
    }
    if dino_vec is not None:
        out["dino_subject_vec"] = dino_vec
    if clean_meta is not None:
        out["clean_meta"] = clean_meta
    return out


def compute_card_relative_residual(
    scan_dual: dict[str, Any],
    base_dual: dict[str, Any],
) -> np.ndarray:
    """
    Computes `Card-Relative Residual (Variant - Base_of_Same_Card)` (`112-d` float32),
    canceling card-specific artwork edge/background colors on borderless inserts
    (`Gameday Drip`, `8-Bit Ballers`, `Topps Finest`, `Stadium Club`) to isolate pure foil shifts!

    Uses 1D CDF (Earth-Mover / Wasserstein) differences on the CIELAB `L/a/b` border histograms
    (`0:52`) + circular-smoothed hue differences (`52:76`, `100:112`) + linear border/surface
    color & texture shifts (`76:100`) so uniform foil shifts align across ANY base background color!
    """
    raw_s = scan_dual.get("_raw_finish_vec")
    raw_b = base_dual.get("_raw_finish_vec")
    if raw_s is not None and raw_b is not None:
        delta = (np.asarray(raw_s, dtype=np.float32) - np.asarray(raw_b, dtype=np.float32)).copy()
        if delta.shape[0] == FINISH_DIM:
            # Convert discrete L (0:12), a (12:32), b (32:52) histogram bin diffs to Earth-Mover CDF residuals
            delta[0:12] = np.cumsum(delta[0:12]) * 0.35
            delta[12:32] = np.cumsum(delta[12:32]) * 0.30
            delta[32:52] = np.cumsum(delta[32:52]) * 0.30
            # Circularly smooth 24-bin border hue (52:76) & 12-bin surface hue (100:112)
            k_hue = np.array([0.22, 0.56, 0.22], dtype=np.float32)
            h24 = np.pad(delta[52:76], (1, 1), mode="wrap")
            delta[52:76] = np.convolve(h24, k_hue, mode="valid")
            h12 = np.pad(delta[100:112], (1, 1), mode="wrap")
            delta[100:112] = np.convolve(h12, k_hue, mode="valid")
            # Emphasize linear Lab/chroma/texture shifts on border (76:92) & full surface (92:100)
            delta[76:100] *= 1.65
    else:
        fs = np.asarray(scan_dual.get("finish_vec"), dtype=np.float32)
        fb = np.asarray(base_dual.get("finish_vec"), dtype=np.float32)
        delta = fs - fb
    # Soft noise floor (0.06) so Base-minus-Base stays tiny instead of amplifying sensor noise to unit norm
    d_norm = float(np.linalg.norm(delta))
    return (delta / max(0.06, d_norm)).astype(np.float32)


def get_prototypes_dir(base_dir: Optional[Path | str] = None, *, for_write: bool = False) -> Path:
    if base_dir is not None:
        return Path(base_dir) / "Cache" / "System" / "Prototypes"
    prod_dir = get_live_base_dir() / "Cache" / "System" / "Prototypes"
    sb_dir = resolve_sandbox_write_path(prod_dir)
    if for_write:
        return sb_dir
    if sb_dir != prod_dir and (sb_dir / "prototypes_active.json").is_file():
        return sb_dir
    return prod_dir


def _resolve_reference_library_dir(set_library_dir: Optional[Path | str] = None) -> Path:
    if set_library_dir is not None:
        p = Path(set_library_dir)
        if (p / "Reference_Library").exists():
            return p / "Reference_Library"
        return p
    sl_root = get_live_set_library_root()
    if (sl_root / "Reference_Library").exists():
        return sl_root / "Reference_Library"
    return sl_root


def _read_active_proto_pointer(cache_dir: Path) -> Optional[dict[str, Any]]:
    p = cache_dir / "prototypes_active.json"
    if not p.exists() or not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _best_effort_gc_old_proto_generations(cache_dir: Path, keep_gen: int) -> None:
    keep_prefix = f"prototypes_gen_{keep_gen:04d}"
    try:
        for p in cache_dir.iterdir():
            name = p.name
            if name in ("prototypes_active.json", "prototypes_build.lock"):
                continue
            if name.startswith("prototypes_gen_") and not name.startswith(keep_prefix):
                try:
                    p.unlink()
                except (PermissionError, OSError):
                    pass
    except Exception:
        pass


class PrototypeLibrary:
    """
    Fast in-memory / float16-backed query handle over a built `prototypes_gen_<NNNN>` generation.
    """

    def __init__(
        self,
        generation: int,
        cache_dir: Path,
        meta: dict[str, Any],
        card_subject_vecs: np.ndarray,
        card_patch_grids: np.ndarray,
        card_base_raw_finish_vecs: np.ndarray,
        finish_vecs: np.ndarray,
        finish_residual_vecs: np.ndarray,
    ) -> None:
        self.generation = int(generation)
        self.cache_dir = Path(cache_dir)
        self.meta = dict(meta)
        self.card_subject_vecs = np.nan_to_num(np.asarray(card_subject_vecs, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        self.card_patch_grids = np.nan_to_num(np.asarray(card_patch_grids, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        self.card_base_raw_finish_vecs = np.nan_to_num(np.asarray(card_base_raw_finish_vecs, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        self.finish_vecs = np.nan_to_num(np.asarray(finish_vecs, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        self.finish_residual_vecs = np.nan_to_num(np.asarray(finish_residual_vecs, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)

        self.card_records: list[dict[str, Any]] = list(meta.get("proto_cards") or [])
        self.finish_records: list[dict[str, Any]] = list(meta.get("proto_finishes") or [])
        self.family_borderless_map: dict[tuple[str, str], bool] = {}
        for fam_entry in (meta.get("family_meta") or []):
            if isinstance(fam_entry, dict):
                self.family_borderless_map[(str(fam_entry.get("set_key") or ""), str(fam_entry.get("design_family_key") or ""))] = bool(
                    fam_entry.get("is_borderless_front", False)
                )

        self._card_by_key: dict[tuple[str, str, str], int] = {}
        self._cards_by_set_cnum: dict[tuple[str, str], list[int]] = {}
        for idx, rec in enumerate(self.card_records):
            ck = (str(rec["set_key"]), str(rec["design_family_key"]), str(rec["norm_cnum"]))
            self._card_by_key[ck] = idx
            self._cards_by_set_cnum.setdefault((str(rec["set_key"]), str(rec["norm_cnum"])), []).append(idx)

        self._finishes_by_set_fam: dict[tuple[str, str], list[int]] = {}
        for idx, frec in enumerate(self.finish_records):
            fk = (str(frec["set_key"]), str(frec["design_family_key"]))
            self._finishes_by_set_fam.setdefault(fk, []).append(idx)

    def is_family_borderless(self, set_name: str, design_family_root: str = "Base") -> Optional[bool]:
        sk = canonical_set_key(set_name)
        fk = canonical_design_family_key(design_family_root)
        if (sk, fk) in self.family_borderless_map:
            return self.family_borderless_map[(sk, fk)]
        if _BORDERLESS_NAME_HINT_RE.search(f"{set_name} {design_family_root}"):
            return True
        return None

    def get_proto_card(
        self,
        set_name: str,
        design_family_root: str,
        card_number: str,
    ) -> Optional[dict[str, Any]]:
        ck = (
            canonical_set_key(set_name),
            canonical_design_family_key(design_family_root),
            norm(str(card_number or "").lstrip("#")),
        )
        idx = self._card_by_key.get(ck)
        if idx is None:
            return None
        rec = dict(self.card_records[idx])
        rec["subject_vec"] = self.card_subject_vecs[idx]
        rec["patch_grid_8x12"] = self.card_patch_grids[idx]
        if rec.get("has_base_ref"):
            rec["_raw_finish_vec"] = self.card_base_raw_finish_vecs[idx]
            rec["finish_vec"] = _l2_norm(self.card_base_raw_finish_vecs[idx])
        return rec

    def get_proto_cards_for_card_number(
        self,
        set_name: str,
        card_number: str,
    ) -> list[dict[str, Any]]:
        sk = canonical_set_key(set_name)
        ncn = norm(str(card_number or "").lstrip("#"))
        idxs = self._cards_by_set_cnum.get((sk, ncn), [])
        out: list[dict[str, Any]] = []
        for idx in idxs:
            rec = dict(self.card_records[idx])
            rec["subject_vec"] = self.card_subject_vecs[idx]
            rec["patch_grid_8x12"] = self.card_patch_grids[idx]
            if rec.get("has_base_ref"):
                rec["_raw_finish_vec"] = self.card_base_raw_finish_vecs[idx]
                rec["finish_vec"] = _l2_norm(self.card_base_raw_finish_vecs[idx])
            out.append(rec)
        return out

    def get_proto_finishes(
        self,
        set_name: str,
        design_family_root: str = "Base",
        team_name: str = "",
    ) -> list[dict[str, Any]]:
        sk = canonical_set_key(set_name)
        fk = canonical_design_family_key(design_family_root)
        idxs = self._finishes_by_set_fam.get((sk, fk), [])
        t_key = norm(team_name) if team_name else ""
        out: list[dict[str, Any]] = []
        for idx in idxs:
            frec = self.finish_records[idx]
            if bool(frec.get("is_team_conditioned")):
                # Strictly enforce team conditioning: NEVER apply another team's Team Color Border!
                if not t_key or str(frec.get("team_key") or "") != t_key:
                    continue
            rec_out = dict(frec)
            rec_out["finish_vec"] = self.finish_vecs[idx]
            rec_out["residual_vec"] = self.finish_residual_vecs[idx]
            out.append(rec_out)
        return out

    def score_phase3b_parallel_composites(
        self,
        scan_dual: dict[str, Any],
        set_name: str,
        design_family_root: str,
        card_number: str = "",
        team_name: str = "",
        allowed_subsets: Optional[list[str]] = None,
        base_dual: Optional[dict[str, Any]] = None,
        memory_path: Optional[Path | str] = None,
        scanner_memory_weight: float = 1.5,
        preloaded_scanner_memory: Optional[dict[tuple[str, str, str], dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """
        Sub-1ms vectorized Phase 3B scorer comparing `scan_dual`'s `finish_vec` and
        `Card-Relative Residual` against all `Proto_Finish` composites for `(set_name, design_family_root)`,
        blending confirmed scanner-native parallel memory at `1.5x` weight over noisy TCDB photos.
        """
        cands = self.get_proto_finishes(set_name, design_family_root=design_family_root, team_name=team_name)
        scanner_mem = (
            preloaded_scanner_memory
            if preloaded_scanner_memory is not None
            else load_scanner_parallel_memory(memory_path=memory_path)
        )
        s_key = canonical_set_key(set_name)
        fam_key = canonical_design_family_key(design_family_root)
        mem_for_family = {
            k[2]: v
            for k, v in scanner_mem.items()
            if k[0] == s_key and (k[1] == fam_key or not fam_key)
        }
        if not cands and not mem_for_family:
            return []

        if base_dual is None and card_number:
            pc = self.get_proto_card(set_name, design_family_root, card_number)
            if pc is not None and pc.get("has_base_ref"):
                base_dual = pc

        is_borderless = bool(
            scan_dual.get("is_borderless_front")
            or self.is_family_borderless(set_name, design_family_root)
        )
        scan_f_vec = _l2_norm(np.asarray(scan_dual["finish_vec"], dtype=np.float32))
        scan_res_vec = compute_card_relative_residual(scan_dual, base_dual) if base_dual is not None else None

        allowed_canons: Optional[set[str]] = None
        canon_to_display: dict[str, str] = {}
        if allowed_subsets:
            allowed_canons = set()
            for s_a in allowed_subsets:
                ck_a = canonical_subset_key(s_a, set_name)
                allowed_canons.add(ck_a)
                canon_to_display.setdefault(ck_a, s_a)

        filtered_cands: list[dict[str, Any]] = []
        seen_cand_canons: set[str] = set()
        for c in cands:
            sub_c = str(c["parallel_subset"])
            ck_c = canonical_subset_key(sub_c, set_name)
            if allowed_canons is not None and ck_c not in allowed_canons:
                # Check truncated prefix tolerance
                matched_disp = next(
                    (s_a for s_a in (allowed_subsets or []) if subset_matches_truncated_prefix(sub_c, s_a, set_name)),
                    None,
                )
                if matched_disp is None:
                    continue
                c = dict(c)
                c["matched_subset"] = matched_disp
            elif ck_c in canon_to_display:
                c = dict(c)
                c["matched_subset"] = canon_to_display[ck_c]
            else:
                c = dict(c)
                c["matched_subset"] = sub_c
            seen_cand_canons.add(canonical_subset_key(c["matched_subset"], set_name))
            filtered_cands.append(c)

        scored_by_canon: dict[str, dict[str, Any]] = {}
        if filtered_cands:
            f_mat = np.stack([c["finish_vec"] for c in filtered_cands], axis=0)
            f_sims = f_mat @ scan_f_vec

            if scan_res_vec is not None:
                r_mat = np.stack([c["residual_vec"] for c in filtered_cands], axis=0)
                r_sims = r_mat @ scan_res_vec
                has_res = np.array([bool(c.get("has_residual")) for c in filtered_cands], dtype=bool)
                # On borderless cards, Card-Relative Residual carries dominant weight (0.72) to cancel artwork bleed!
                w_res = 0.72 if is_borderless else 0.52
                combined = np.where(has_res, (1.0 - w_res) * f_sims + w_res * r_sims, f_sims)
            else:
                r_sims = np.zeros(len(filtered_cands), dtype=np.float32)
                combined = f_sims

            for i, c in enumerate(filtered_cands):
                m_sub = str(c["matched_subset"])
                mc_k = canonical_subset_key(m_sub, set_name)
                scored_by_canon[mc_k] = {
                    "subset": m_sub,
                    "parallel_subset": str(c["parallel_subset"]),
                    "design_family_root": str(c["design_family_root"]),
                    "is_team_conditioned": bool(c.get("is_team_conditioned", False)),
                    "team": str(c.get("team") or ""),
                    "score": round(float(combined[i]), 4),
                    "tcdb_score": round(float(combined[i]), 4),
                    "scanner_memory_sim": None,
                    "used_scanner_memory": False,
                    "finish_sim": round(float(f_sims[i]), 4),
                    "residual_sim": round(float(r_sims[i]), 4),
                    "sample_count": int(c.get("sample_count", 1)),
                }

        # Blend scanner-native parallel memory at `1.5x` weight over TCDB photos (or inject directly when TCDB lacks photos)
        if mem_for_family:
            w_mem = max(0.1, float(scanner_memory_weight))
            mem_base_ent = mem_for_family.get("BASE") or mem_for_family.get(canonical_subset_key(design_family_root, set_name))
            for sub_ck, mem_ent in mem_for_family.items():
                if allowed_canons is not None and sub_ck not in allowed_canons:
                    continue
                mem_fvec = _l2_norm(np.asarray(mem_ent["finish_vec"], dtype=np.float32))
                mem_f_sim = float(np.dot(scan_f_vec, mem_fvec))
                mem_comb = mem_f_sim
                if scan_res_vec is not None and mem_ent.get("raw_finish_vec") is not None:
                    ref_base_dual = (
                        {"_raw_finish_vec": mem_base_ent["raw_finish_vec"], "finish_vec": mem_base_ent["finish_vec"]}
                        if (mem_base_ent is not None and mem_base_ent.get("raw_finish_vec") is not None)
                        else base_dual
                    )
                    if ref_base_dual is not None and sub_ck not in ("BASE", canonical_subset_key(design_family_root, set_name)):
                        mem_res = compute_card_relative_residual(
                            {"_raw_finish_vec": mem_ent["raw_finish_vec"], "finish_vec": mem_fvec},
                            ref_base_dual,
                        )
                        w_res_m = 0.72 if is_borderless else 0.52
                        mem_comb = (1.0 - w_res_m) * mem_f_sim + w_res_m * float(np.dot(scan_res_vec, mem_res))

                if sub_ck in scored_by_canon:
                    prev_sc = float(scored_by_canon[sub_ck]["tcdb_score"])
                    blended = (w_mem * mem_comb + 1.0 * prev_sc) / (w_mem + 1.0)
                    scored_by_canon[sub_ck]["score"] = round(float(blended), 4)
                    scored_by_canon[sub_ck]["scanner_memory_sim"] = round(float(mem_comb), 4)
                    scored_by_canon[sub_ck]["used_scanner_memory"] = True
                else:
                    disp_sub = canon_to_display.get(sub_ck) or str(mem_ent.get("subset_parallel") or sub_ck)
                    scored_by_canon[sub_ck] = {
                        "subset": disp_sub,
                        "parallel_subset": str(mem_ent.get("subset_parallel") or disp_sub),
                        "design_family_root": str(mem_ent.get("design_family_root") or design_family_root),
                        "is_team_conditioned": False,
                        "team": "",
                        "score": round(float(mem_comb), 4),
                        "tcdb_score": None,
                        "scanner_memory_sim": round(float(mem_comb), 4),
                        "used_scanner_memory": True,
                        "finish_sim": round(float(mem_f_sim), 4),
                        "residual_sim": 0.0,
                        "sample_count": int(mem_ent.get("sample_count", 1)),
                    }

        scored = list(scored_by_canon.values())
        scored.sort(key=lambda d: -d["score"])
        return scored


def _load_prototype_library_from_disk(cache_dir: Path, active_meta: dict[str, Any]) -> Optional[PrototypeLibrary]:
    gen = int(active_meta.get("generation") or 0)
    npz_name = str(active_meta.get("npz_filename") or f"prototypes_gen_{gen:04d}.npz")
    meta_name = str(active_meta.get("meta_filename") or f"prototypes_gen_{gen:04d}_meta.json")
    npz_p = cache_dir / npz_name
    meta_p = cache_dir / meta_name
    if not (npz_p.exists() and meta_p.exists()):
        return None
    try:
        meta_data = json.loads(meta_p.read_text(encoding="utf-8-sig"))
        # Read inside context manager so Windows file handle closes immediately (`<2ms`, zero WinError 32!)
        with np.load(str(npz_p), allow_pickle=False) as z:
            c_subj = np.array(z["card_subject_vecs"], dtype=np.float32)
            c_patch = np.array(z["card_patch_grids"], dtype=np.float32)
            c_braw = np.array(z["card_base_raw_finish_vecs"], dtype=np.float32)
            f_vecs = np.array(z["finish_vecs"], dtype=np.float32)
            f_res = np.array(z["finish_residual_vecs"], dtype=np.float32)
        return PrototypeLibrary(
            generation=gen,
            cache_dir=cache_dir,
            meta=meta_data,
            card_subject_vecs=c_subj,
            card_patch_grids=c_patch,
            card_base_raw_finish_vecs=c_braw,
            finish_vecs=f_vecs,
            finish_residual_vecs=f_res,
        )
    except Exception:
        return None


def get_prototype_library(
    base_dir: Optional[Path | str] = None,
    set_library_dir: Optional[Path | str] = None,
) -> Optional[PrototypeLibrary]:
    """Returns the active `PrototypeLibrary` if built, or `None` when not yet built."""
    cache_dir = get_prototypes_dir(base_dir)
    active_meta = _read_active_proto_pointer(cache_dir)
    if not active_meta:
        return None
    gen = int(active_meta.get("generation") or 0)
    ck = (os.path.normcase(str(cache_dir.resolve())), gen)
    with _PROTO_CACHE_LOCK:
        cached = _MEM_PROTO_LIBRARIES.get(ck)
        if cached is not None:
            return cached
    lib = _load_prototype_library_from_disk(cache_dir, active_meta)
    if lib is not None:
        with _PROTO_CACHE_LOCK:
            stale = [k for k in _MEM_PROTO_LIBRARIES if k[0] == ck[0] and k != ck]
            for sk in stale:
                _MEM_PROTO_LIBRARIES.pop(sk, None)
            _MEM_PROTO_LIBRARIES[ck] = lib
    return lib


def get_prototype_cache_status(
    base_dir: Optional[Path | str] = None,
    set_library_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Returns status metrics for the Prototype Cache (`GET /api/dev/prototypes/status`).
    """
    cache_dir = get_prototypes_dir(base_dir)
    active_meta = _read_active_proto_pointer(cache_dir)
    if not active_meta:
        return {
            "ready": False,
            "generation": 0,
            "sets_indexed": 0,
            "proto_cards_count": 0,
            "proto_finishes_count": 0,
            "borderless_families_count": 0,
            "team_conditioned_finishes_count": 0,
            "cache_size_bytes": 0,
            "last_built_at": "",
            "cache_dir": str(cache_dir),
        }

    gen = int(active_meta.get("generation") or 0)
    npz_p = cache_dir / str(active_meta.get("npz_filename") or f"prototypes_gen_{gen:04d}.npz")
    meta_p = cache_dir / str(active_meta.get("meta_filename") or f"prototypes_gen_{gen:04d}_meta.json")
    ready = bool(npz_p.exists() and meta_p.exists())
    size_bytes = 0
    for p_chk in (npz_p, meta_p, cache_dir / "prototypes_active.json"):
        if p_chk.exists():
            try:
                size_bytes += int(p_chk.stat().st_size)
            except Exception:
                pass

    return {
        "ready": ready,
        "generation": gen if ready else 0,
        "sets_indexed": int(active_meta.get("sets_indexed") or 0),
        "proto_cards_count": int(active_meta.get("proto_cards_count") or 0),
        "proto_finishes_count": int(active_meta.get("proto_finishes_count") or 0),
        "borderless_families_count": int(active_meta.get("borderless_families_count") or 0),
        "team_conditioned_finishes_count": int(active_meta.get("team_conditioned_finishes_count") or 0),
        "cache_size_bytes": size_bytes,
        "last_built_at": str(active_meta.get("built_at") or ""),
        "cache_dir": str(cache_dir),
    }


def _discover_set_template_pairs(
    ref_root: Path,
    target_set_keys: Optional[set[str]] = None,
    *,
    parent_set_hint: Optional[str] = None,
) -> dict[str, list[dict[str, Any]]]:
    """
    Scans `<set_library_dir>/Reference_Library` (supporting flat or nested set/subset folders)
    and pairs `_F` and `_B` template images per card upload.
    Recovers untruncated set names from parent set folders when `[Set]` brackets are 48-char truncated.
    """
    by_set_key: dict[str, list[dict[str, Any]]] = {}
    if not ref_root.exists():
        return by_set_key

    ref_root_res = ref_root.resolve()
    hint_clean = str(parent_set_hint or "").replace("_", " ").strip()
    hint_key = canonical_set_key(hint_clean) if hint_clean else ""

    # Pair `_F` and `_B` files by `(parent_dir, stem_without_side)`
    front_files: dict[tuple[str, str], Path] = {}
    back_files: dict[tuple[str, str], Path] = {}
    parsed_meta: dict[tuple[str, str], dict[str, Any]] = {}

    for dirpath, _dirnames, filenames in os.walk(str(ref_root)):
        folder_set = hint_clean
        folder_key = hint_key
        if not folder_set:
            try:
                rel_parts = Path(dirpath).resolve().relative_to(ref_root_res).parts
                if rel_parts:
                    folder_set = rel_parts[0].replace("_", " ").strip()
                    folder_key = canonical_set_key(folder_set)
            except Exception:
                pass
        for fn in filenames:
            low = fn.lower()
            if not (low.endswith(".jpg") or low.endswith(".jpeg") or low.endswith(".png") or low.endswith(".webp")):
                continue
            parsed = parse_unified_card_filename(fn)
            if not parsed or parsed.get("side") not in ("F", "B"):
                continue
            parsed_sk = canonical_set_key(parsed["set"])
            # Promote 48-char truncated `[Set]` filename bracket to untruncated parent set folder name
            if folder_key and parsed_sk and folder_key.startswith(parsed_sk) and len(folder_key) >= len(parsed_sk):
                eff_set = folder_set
                s_k = folder_key
            else:
                eff_set = parsed["set"]
                s_k = parsed_sk
            if target_set_keys is not None and s_k not in target_set_keys:
                continue
            parsed_eff = {**parsed, "set": eff_set}
            base_id_key = (dirpath, f"{s_k}|{parsed['subset']}|{parsed['card_number']}|{parsed['id_tag']}")
            fp = Path(dirpath) / fn
            if parsed["side"] == "F":
                front_files[base_id_key] = fp
                parsed_meta[base_id_key] = parsed_eff
            else:
                back_files[base_id_key] = fp
                parsed_meta.setdefault(base_id_key, parsed_eff)

    for id_k, f_path in front_files.items():
        meta = parsed_meta[id_k]
        s_k = canonical_set_key(meta["set"])
        by_set_key.setdefault(s_k, []).append(
            {
                "set_raw": meta["set"],
                "set_key": s_k,
                "subset_raw": meta["subset"],
                "subset_bracket": meta.get("subset_bracket") or meta["subset"],
                "card_number": meta["card_number"],
                "player_raw": meta["player"],
                "cid": meta["cid"],
                "front_path": f_path,
                "back_path": back_files.get(id_k),
            }
        )
    return by_set_key


def _imread_unicode_bgr(path: Path) -> Optional[np.ndarray]:
    try:
        buf = np.fromfile(str(path), dtype=np.uint8)
        if buf.size == 0:
            return None
        return cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _build_set_prototypes(
    items: list[dict[str, Any]],
    catalog_reader: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Builds `(proto_cards, proto_finishes, family_meta)` for a single set's template uploads.
    """
    if not items:
        return [], [], []

    # Resolve full checklist metadata (exact Set name, full Subset, Design_Family_Root, Team) via CID-first lookup
    from Core.config import clean_valid_tcdb_cid

    sample_set = items[0]["set_raw"]
    known_roots = set(catalog_reader.get_design_family_roots(sample_set)) if catalog_reader is not None else set()
    cid_idx_proto: dict[str, Any] = {}
    try:
        from Core.review_api_helpers import get_set_checklist_cid_index

        cid_idx_proto = get_set_checklist_cid_index(sample_set) or {}
    except Exception:
        cid_idx_proto = {}
    row_by_cid_proto = cid_idx_proto.get("row_by_cid") or {}

    enriched: list[dict[str, Any]] = []
    for it in items:
        s_name = it["set_raw"]
        sub_full = it["subset_raw"]
        raw_br = str(it.get("subset_bracket") or sub_full)
        c_num = it["card_number"]
        plr = it["player_raw"]
        team = ""
        it_cid = clean_valid_tcdb_cid(it.get("cid") or "")

        matched_by_cid = False
        cat_fam_root = ""
        if catalog_reader is not None:
            best_p = None
            # 1. Exact TCDB<CID> lookup FIRST (even when 48-char `[Set]` truncation or card-# formatting emptied `pars`!)
            if it_cid and hasattr(catalog_reader, "get_card_by_cid"):
                try:
                    cid_hit = catalog_reader.get_card_by_cid(it_cid, s_name)
                    if not cid_hit:
                        orig_sk = canonical_set_key(s_name)
                        unscoped_hit = catalog_reader.get_card_by_cid(it_cid)
                        if unscoped_hit:
                            hit_sk = canonical_set_key(unscoped_hit.get("Set") or "")
                            if not orig_sk or hit_sk.startswith(orig_sk) or orig_sk.startswith(hit_sk):
                                cid_hit = unscoped_hit
                    if cid_hit:
                        best_p = cid_hit
                        matched_by_cid = True
                except Exception:
                    pass

            pars = catalog_reader.get_parallels_by_set_card(best_p["Set"] if best_p else s_name, best_p["Card_Number"] if best_p else c_num)
            if pars:
                s_name = pars[0]["Set"] or s_name
                if best_p is None and it_cid:
                    for p_row in pars:
                        if clean_valid_tcdb_cid(p_row.get("TCDB_CID") or "") == it_cid:
                            best_p = p_row
                            matched_by_cid = True
                            break
                # 2. Fallback to filename subset ONLY when CID did not match a row
                if best_p is None:
                    sub_canon_raw = canonical_subset_key(sub_full, s_name)
                    for p_row in pars:
                        p_cid = clean_valid_tcdb_cid(p_row.get("TCDB_CID") or "")
                        if it_cid and p_cid and p_cid != it_cid:
                            continue
                        if len(raw_br) < 40:
                            sub_ok = canonical_subset_key(p_row["Subset"], s_name) == sub_canon_raw
                        else:
                            sub_ok = subset_matches_truncated_prefix(sub_full, p_row["Subset"], s_name)
                        if sub_ok:
                            if not plr or norm(plr) in p_row["norm_player"] or p_row["norm_player"] in norm(plr):
                                best_p = p_row
                                break
                            if best_p is None:
                                best_p = p_row
                if best_p is None:
                    plr_row = next((p_r for p_r in pars if norm(plr) and norm(plr) == p_r["norm_player"]), pars[0])
                    team = plr_row.get("Team") or ""

            if best_p is not None:
                s_name = best_p.get("Set") or s_name
                c_num = best_p.get("Card_Number") or c_num
                sub_full = best_p["Subset"]
                plr = best_p["Player"] or plr
                team = best_p.get("Team") or team
                cat_fam_root = str(best_p.get("Design_Family_Root") or "").strip()

        # Supplement via direct checklist CID map even when catalog_reader is None or lacked TCDB_CID
        if not matched_by_cid and it_cid and it_cid in row_by_cid_proto:
            cid_rec = row_by_cid_proto[it_cid]
            if cid_rec.get("subset"):
                sub_full = str(cid_rec["subset"])
            if cid_rec.get("player") and not plr:
                plr = str(cid_rec["player"])

        fam_root, par_sub, is_dist = resolve_design_family_root(sub_full, known_insert_roots=known_roots or None)
        if cat_fam_root:
            fam_root = cat_fam_root
            par_sub = sub_full
            is_dist = (canonical_design_family_key(fam_root) != "BASE")
        fam_key = canonical_design_family_key(fam_root)
        is_root_card = (canonical_subset_key(par_sub, s_name) == canonical_subset_key(fam_root, s_name))

        enriched.append(
            {
                **it,
                "set_name": s_name,
                "set_key": canonical_set_key(s_name),
                "design_family_root": fam_root,
                "design_family_key": fam_key,
                "parallel_subset": par_sub,
                "subset_canon": canonical_subset_key(par_sub, s_name),
                "norm_cnum": norm(c_num),
                "player": plr,
                "team": team,
                "is_root_card": is_root_card,
                "is_distinct_variation": is_dist,
            }
        )

    # First pass: load & extract canonical root (`[Base]` or `[Insert Root]`) dual vectors per `(fam_key, norm_cnum)`
    root_bgr_by_card: dict[tuple[str, str], np.ndarray] = {}
    root_dual_by_card: dict[tuple[str, str], dict[str, Any]] = {}
    extracted_by_idx: dict[int, dict[str, Any]] = {}

    for idx, rec in enumerate(enriched):
        if not rec["is_root_card"]:
            continue
        f_bgr = _imread_unicode_bgr(rec["front_path"])
        if f_bgr is None:
            continue
        is_mac_r, _ = is_macro_snippet_reference(f_bgr, subset_name=rec["parallel_subset"], is_rgb=False)
        if is_mac_r:
            continue
        b_bgr = _imread_unicode_bgr(rec["back_path"]) if rec.get("back_path") else None
        clean_f, clean_m = clean_reference_image(f_bgr, base_ref_bgr=None)
        dual = extract_card_dual_vectors(clean_f, b_bgr, clean_reference=False, subset_name=rec["parallel_subset"])
        dual["low_res_weight"] = clean_m["low_res_weight"]
        ck = (rec["design_family_key"], rec["norm_cnum"])
        root_bgr_by_card[ck] = clean_f
        root_dual_by_card[ck] = dual
        extracted_by_idx[idx] = dual

    # Second pass: extract parallel uploads aligned via `cv2.phaseCorrelate` against their card's canonical root `_F`,
    # rejecting partial macro-zoom TCDB snippets (`First Card 1/1` corner crops, `Real One Relics` swatch crops)
    for idx, rec in enumerate(enriched):
        if idx in extracted_by_idx or rec["is_root_card"]:
            continue
        f_bgr = _imread_unicode_bgr(rec["front_path"])
        if f_bgr is None:
            continue
        b_bgr = _imread_unicode_bgr(rec["back_path"]) if rec.get("back_path") else None
        ck = (rec["design_family_key"], rec["norm_cnum"])
        base_f = root_bgr_by_card.get(ck)
        dual = extract_card_dual_vectors(
            f_bgr,
            b_bgr,
            clean_reference=True,
            base_ref_bgr=base_f,
            subset_name=rec["parallel_subset"],
        )
        if dual.get("is_macro_snippet"):
            continue
        extracted_by_idx[idx] = dual

    # Aggregate `is_borderless_front` per `(set_key, design_family_key)`
    fam_votes: dict[tuple[str, str], list[bool]] = {}
    fam_names: dict[tuple[str, str], tuple[str, str]] = {}
    for idx, rec in enumerate(enriched):
        dual = extracted_by_idx.get(idx)
        if dual is None:
            continue
        fk = (rec["set_key"], rec["design_family_key"])
        fam_names[fk] = (rec["set_name"], rec["design_family_root"])
        fam_votes.setdefault(fk, []).append(bool(dual["is_borderless_front"]))

    family_meta_list: list[dict[str, Any]] = []
    fam_borderless_bool: dict[tuple[str, str], bool] = {}
    for fk, votes in fam_votes.items():
        s_n, fam_r = fam_names[fk]
        vis_ratio = float(sum(1 for v in votes if v)) / float(max(1, len(votes)))
        name_hint = bool(_BORDERLESS_NAME_HINT_RE.search(f"{s_n} {fam_r}"))
        is_bl = bool(vis_ratio >= 0.50 or (name_hint and vis_ratio >= 0.25))
        fam_borderless_bool[fk] = is_bl
        family_meta_list.append(
            {
                "set_name": s_n,
                "set_key": fk[0],
                "design_family_root": fam_r,
                "design_family_key": fk[1],
                "is_borderless_front": is_bl,
                "sample_count": len(votes),
            }
        )

    # Aggregate `Proto_Card[(Set, Design_Family_Root, Card_Number)]`
    card_groups: dict[tuple[str, str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for idx, rec in enumerate(enriched):
        dual = extracted_by_idx.get(idx)
        if dual is None:
            continue
        gk = (rec["set_key"], rec["design_family_key"], rec["norm_cnum"])
        card_groups.setdefault(gk, []).append((rec, dual))

    proto_cards_out: list[dict[str, Any]] = []
    for gk, pairs in card_groups.items():
        weights = np.array([max(0.05, float(d["low_res_weight"])) for _, d in pairs], dtype=np.float32)
        w_sum = float(np.sum(weights))
        subj_stack = np.stack([d["subject_vec"] for _, d in pairs], axis=0)
        avg_subj = _l2_norm(np.sum(subj_stack * weights[:, None], axis=0) / w_sum)

        # For patch_grid_8x12, prefer canonical root card if present (so parallel stamps don't contaminate Base patch grid!),
        # otherwise weighted average across parallel uploads
        root_pair = next(((r, d) for r, d in pairs if r["is_root_card"]), None)
        if root_pair is not None:
            ref_rec, ref_dual = root_pair
            patch_grid = ref_dual["patch_grid_8x12"]
            base_raw_finish = ref_dual["_raw_finish_vec"]
            base_border_stats = ref_dual["border_stats"]
            base_back_stats = ref_dual["back_stats"]
            has_base_ref = True
            front_p_str = str(ref_rec["front_path"])
            back_p_str = str(ref_rec["back_path"]) if ref_rec.get("back_path") else ""
        else:
            ref_rec = pairs[0][0]
            p_stack = np.stack([d["patch_grid_8x12"] for _, d in pairs], axis=0)
            patch_grid = (np.sum(p_stack * weights[:, None, None, None], axis=0) / w_sum).astype(np.float32)
            base_raw_finish = np.zeros(FINISH_DIM, dtype=np.float32)
            base_border_stats = {}
            base_back_stats = None
            has_base_ref = False
            front_p_str = ""
            back_p_str = ""

        fk = (gk[0], gk[1])
        proto_cards_out.append(
            {
                "set_name": ref_rec["set_name"],
                "set_key": gk[0],
                "design_family_root": ref_rec["design_family_root"],
                "design_family_key": gk[1],
                "card_number": ref_rec["card_number"],
                "norm_cnum": gk[2],
                "player": ref_rec["player"],
                "team": ref_rec["team"],
                "sample_count": len(pairs),
                "is_borderless_front": bool(fam_borderless_bool.get(fk, False)),
                "has_base_ref": has_base_ref,
                "base_border_stats": base_border_stats,
                "base_back_stats": base_back_stats,
                "base_front_path": front_p_str,
                "base_back_path": back_p_str,
                "_subject_vec": avg_subj,
                "_patch_grid_8x12": patch_grid,
                "_base_raw_finish_vec": base_raw_finish,
            }
        )

    # Aggregate `Proto_Finish[(Set, Design_Family_Root, Parallel_Subset[, Team])]`
    finish_groups: dict[tuple[str, str, str, str], list[tuple[dict[str, Any], dict[str, Any], Optional[np.ndarray]]]] = {}
    for idx, rec in enumerate(enriched):
        dual = extracted_by_idx.get(idx)
        if dual is None:
            continue
        team_cond = is_team_conditioned_parallel(rec["parallel_subset"])
        team_k = norm(rec["team"]) if team_cond else ""
        if team_cond and not team_k:
            # Without a known team, keep isolated per card so two unknown-team cards never cross-contaminate!
            team_k = f"UNKNOWNTEAM_{rec['norm_cnum']}"
        ck = (rec["design_family_key"], rec["norm_cnum"])
        base_dual = root_dual_by_card.get(ck)
        res_vec = compute_card_relative_residual(dual, base_dual) if (base_dual is not None and not rec["is_root_card"]) else None
        fgk = (rec["set_key"], rec["design_family_key"], rec["subset_canon"], team_k)
        finish_groups.setdefault(fgk, []).append((rec, dual, res_vec))

    proto_finishes_out: list[dict[str, Any]] = []
    for fgk, triples in finish_groups.items():
        first_rec = triples[0][0]
        team_cond = is_team_conditioned_parallel(first_rec["parallel_subset"])
        weights = np.array([max(0.05, float(d["low_res_weight"])) for _, d, _ in triples], dtype=np.float32)
        w_sum = float(np.sum(weights))
        f_stack = np.stack([d["finish_vec"] for _, d, _ in triples], axis=0)
        avg_f = _l2_norm(np.sum(f_stack * weights[:, None], axis=0) / w_sum)

        res_items = [(w, r) for w, (_, _, r) in zip(weights, triples) if r is not None]
        if res_items:
            rw = np.array([x[0] for x in res_items], dtype=np.float32)
            r_stack = np.stack([x[1] for x in res_items], axis=0)
            avg_r_raw = np.sum(r_stack * rw[:, None], axis=0) / float(np.sum(rw))
            r_norm = float(np.linalg.norm(avg_r_raw))
            avg_r = (avg_r_raw / max(0.06, r_norm)).astype(np.float32)
            has_residual = True
        else:
            avg_r = np.zeros(FINISH_DIM, dtype=np.float32)
            has_residual = False

        proto_finishes_out.append(
            {
                "set_name": first_rec["set_name"],
                "set_key": fgk[0],
                "design_family_root": first_rec["design_family_root"],
                "design_family_key": fgk[1],
                "parallel_subset": first_rec["parallel_subset"],
                "subset_canon": fgk[2],
                "is_team_conditioned": bool(team_cond),
                "team": first_rec["team"] if team_cond else "",
                "team_key": fgk[3] if team_cond else "",
                "sample_count": len(triples),
                "has_residual": has_residual,
                "_finish_vec": avg_f,
                "_residual_vec": avg_r,
            }
        )

    return proto_cards_out, proto_finishes_out, family_meta_list


def _scan_set_folder_fingerprints(ref_root: Path) -> dict[str, dict[str, Any]]:
    """
    Fast `os.scandir`-based per-set directory fingerprinting:
      `{ set_folder: { "set_key": str, "jpg_count": int, "max_mtime_ns": int, "is_flat": bool } }`
    Supports both nested `<Reference_Library>/<Set Folder>/...` layouts and loose flat files.
    """
    fps: dict[str, dict[str, Any]] = {}
    if not ref_root.exists():
        return fps

    def _scan_dir_tree(root_dir: Path) -> tuple[int, int]:
        cnt = 0
        max_mt = 0
        stack = [str(root_dir)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for ent in it:
                        try:
                            if ent.is_dir(follow_symlinks=False):
                                stack.append(ent.path)
                            elif ent.is_file(follow_symlinks=False):
                                low = ent.name.lower()
                                if low.endswith(".jpg") or low.endswith(".jpeg") or low.endswith(".png") or low.endswith(".webp"):
                                    cnt += 1
                                    mt = int(ent.stat(follow_symlinks=False).st_mtime_ns)
                                    if mt > max_mt:
                                        max_mt = mt
                        except OSError:
                            continue
            except OSError:
                continue
        return cnt, max_mt

    flat_acc: dict[str, list[int]] = {}
    try:
        with os.scandir(str(ref_root)) as top_it:
            for ent in top_it:
                try:
                    if ent.is_dir(follow_symlinks=False):
                        cnt, max_mt = _scan_dir_tree(Path(ent.path))
                        if cnt > 0:
                            fps[ent.name] = {
                                "set_key": canonical_set_key(ent.name.replace("_", " ")),
                                "jpg_count": int(cnt),
                                "max_mtime_ns": int(max_mt),
                                "is_flat": False,
                            }
                    elif ent.is_file(follow_symlinks=False):
                        low = ent.name.lower()
                        if low.endswith(".jpg") or low.endswith(".jpeg") or low.endswith(".png") or low.endswith(".webp"):
                            parsed = parse_unified_card_filename(ent.name)
                            if parsed and parsed.get("side") in ("F", "B"):
                                sk = canonical_set_key(parsed["set"])
                                mt = int(ent.stat(follow_symlinks=False).st_mtime_ns)
                                cur_pair = flat_acc.get(sk)
                                if cur_pair is None:
                                    flat_acc[sk] = [1, mt]
                                else:
                                    cur_pair[0] += 1
                                    if mt > cur_pair[1]:
                                        cur_pair[1] = mt
                except OSError:
                    continue
    except OSError:
        return fps

    for sk, (cnt, max_mt) in flat_acc.items():
        fps[f"__flat__:{sk}"] = {
            "set_key": sk,
            "jpg_count": int(cnt),
            "max_mtime_ns": int(max_mt),
            "is_flat": True,
        }
    return fps


def _discover_set_template_pairs_in_folders(
    ref_root: Path,
    folder_names: set[str],
    target_set_keys: Optional[set[str]] = None,
) -> dict[str, list[dict[str, Any]]]:
    """
    Discovers template pairs ONLY inside the specified `folder_names` (avoiding walking unchanged sets).
    """
    has_flat = any(fn.startswith("__flat__:") for fn in folder_names)
    if has_flat:
        flat_keys = {fn.split(":", 1)[1] for fn in folder_names if fn.startswith("__flat__:")}
        eff_keys = (target_set_keys | flat_keys) if target_set_keys is not None else flat_keys
        return _discover_set_template_pairs(ref_root, target_set_keys=eff_keys)

    merged: dict[str, list[dict[str, Any]]] = {}
    for folder_name in sorted(folder_names):
        sub_root = ref_root / folder_name
        if not sub_root.is_dir():
            continue
        sub_disc = _discover_set_template_pairs(
            sub_root,
            target_set_keys=target_set_keys,
            parent_set_hint=folder_name,
        )
        for sk, items in sub_disc.items():
            merged.setdefault(sk, []).extend(items)
    return merged


def _normalize_target_set_names(
    set_names: Optional[list[str] | tuple[str, ...] | set[str]],
    current_fps: dict[str, dict[str, Any]],
) -> tuple[Optional[set[str]], list[str], list[str], list[str]]:
    """
    Normalizes `set_names` (replacing `_` with spaces, mapping accidental TCDB URLs via
    tracked-set metadata or URL slug, and diagnosing unmatched targets).
    Returns `(target_set_keys, matched_targets, unmatched_targets, url_inputs_detected)`.
    """
    if not set_names:
        return None, [], [], []

    cur_set_keys = {str(v.get("set_key") or "") for v in current_fps.values()}
    for folder_nm in current_fps.keys():
        cur_set_keys.add(canonical_set_key(str(folder_nm).replace("_", " ")))
    cur_set_keys.discard("")

    url_to_folder: dict[str, str] = {}
    url_inputs: list[str] = []
    raw_items = [str(s or "").strip() for s in set_names if str(s or "").strip()]
    if any(
        it.lower().startswith(("http://", "https://")) or "tcdb.com/" in it.lower() or "viewset.cfm" in it.lower()
        for it in raw_items
    ):
        try:
            from Core.scraper_engine import load_tracked_sets_meta

            meta = load_tracked_sets_meta(prioritize=False) or {}
            for u, info in meta.items():
                fn = str((info or {}).get("folder_name") or "").strip()
                if u and fn:
                    url_to_folder[str(u).strip().rstrip("/").lower()] = fn.replace("_", " ").strip()
        except Exception:
            pass

    target_keys: set[str] = set()
    matched_targets: list[str] = []
    unmatched_targets: list[str] = []

    for raw_s in raw_items:
        low_s = raw_s.lower()
        is_url = low_s.startswith(("http://", "https://")) or "tcdb.com/" in low_s or "viewset.cfm" in low_s
        resolved_name = ""
        if is_url:
            url_inputs.append(raw_s)
            mapped = url_to_folder.get(raw_s.rstrip("/").lower(), "")
            if mapped:
                resolved_name = mapped
            else:
                m_slug = re.search(r"/sid/\d+/([^/?#]+)", raw_s, re.IGNORECASE)
                if m_slug:
                    resolved_name = m_slug.group(1).replace("-", " ").replace("_", " ").strip()
        else:
            resolved_name = re.sub(r"\s+", " ", raw_s.replace("_", " ")).strip()

        sk = canonical_set_key(resolved_name) if resolved_name else ""
        if sk:
            target_keys.add(sk)
            if sk in cur_set_keys:
                matched_targets.append(resolved_name)
            else:
                unmatched_targets.append(raw_s)
        else:
            unmatched_targets.append(raw_s)

    if url_inputs:
        print(
            f"  ⚠️ [Prototype Hook] Normalized {len(url_inputs)} URL target(s) -> {len(matched_targets)} matched, {len(unmatched_targets)} unmatched.",
            flush=True,
        )
    elif unmatched_targets:
        print(
            f"  ⚠️ [Prototype Hook] {len(unmatched_targets)} target set(s) not found in Reference Library: {unmatched_targets[:5]}",
            flush=True,
        )

    # Defensive fallback: if caller passed TCDB URLs that couldn't be resolved, fall back to
    # fingerprint-based incremental detection so changed sets still rebuild (`rebuilt_sets > 0`).
    if url_inputs and not matched_targets:
        return None, [], unmatched_targets, url_inputs

    return (target_keys or None), matched_targets, unmatched_targets, url_inputs


def rebuild_prototype_composites(
    set_names: Optional[list[str] | tuple[str, ...] | set[str]] = None,
    incremental: bool = True,
    base_dir: Optional[Path | str] = None,
    set_library_dir: Optional[Path | str] = None,
    checklist_path: Optional[Path | str] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    """
    Builds or incrementally updates `Proto_Card` and `Proto_Finish` float16 composites
    under `<base_dir or get_live_base_dir()>/Cache/System/Prototypes/`.
    When `incremental=True` and an active generation (`>= 1`) exists on disk, compares
    per-set folder `(jpg_count, max_mtime_ns)` fingerprints and carries forward unchanged
    sets in `<1s` with zero JPEG re-decodes.
    """
    t0 = time.perf_counter()
    cache_dir = get_prototypes_dir(base_dir, for_write=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    ref_root = _resolve_reference_library_dir(set_library_dir)

    prev_cv_threads = None
    try:
        prev_cv_threads = int(cv2.getNumThreads())
        cv2.setNumThreads(2)
    except Exception:
        prev_cv_threads = None

    reused_sets_count = 0
    rebuilt_sets_count = 0
    skipped_unchanged = False
    matched_targets: list[str] = []
    unmatched_targets: list[str] = []

    try:
        with interprocess_file_lock(cache_dir / "prototypes_build.lock"):
            prev_active = _read_active_proto_pointer(cache_dir)
            prev_gen = int((prev_active or {}).get("generation") or 0)
            prev_lib = (
                get_prototype_library(base_dir=base_dir, set_library_dir=set_library_dir)
                if (incremental and prev_gen >= 1)
                else None
            )

            current_fps = _scan_set_folder_fingerprints(ref_root)
            target_set_keys, matched_targets, unmatched_targets, _ = _normalize_target_set_names(set_names, current_fps)
            saved_fps: dict[str, dict[str, Any]] = {}
            if isinstance(prev_active, dict) and isinstance(prev_active.get("set_folder_fingerprints"), dict):
                saved_fps = dict(prev_active["set_folder_fingerprints"])
            elif prev_lib is not None and isinstance(prev_lib.meta.get("set_folder_fingerprints"), dict):
                saved_fps = dict(prev_lib.meta["set_folder_fingerprints"])

            prev_set_keys: set[str] = set()
            if prev_lib is not None:
                prev_set_keys = (
                    {str(c.get("set_key") or "") for c in prev_lib.card_records}
                    | {str(f.get("set_key") or "") for f in prev_lib.finish_records}
                )
                prev_set_keys.discard("")

            # Bootstrap fingerprints from existing generation >= 1 mtime if missing so unchanged sets
            # built prior to v0.29.0-beta.2 are reused immediately instead of re-decoding all JPEGs.
            bootstrapped_fps = False
            if incremental and prev_lib is not None and prev_gen >= 1 and not saved_fps and current_fps:
                active_json_path = cache_dir / "prototypes_active.json"
                prev_cutoff_ns = 0
                try:
                    if active_json_path.is_file():
                        prev_cutoff_ns = int(active_json_path.stat().st_mtime_ns)
                except OSError:
                    prev_cutoff_ns = 0
                built_at_str = str((prev_active or {}).get("built_at") or "").strip()
                if built_at_str:
                    try:
                        built_ns = int(datetime.fromisoformat(built_at_str).timestamp() * 1_000_000_000)
                        prev_cutoff_ns = max(prev_cutoff_ns, built_ns)
                    except Exception:
                        pass
                if prev_cutoff_ns > 0:
                    for folder_nm, fp_obj in current_fps.items():
                        sk_f = str(fp_obj.get("set_key") or "")
                        if sk_f and sk_f in prev_set_keys and int(fp_obj.get("max_mtime_ns") or 0) <= prev_cutoff_ns:
                            saved_fps[folder_nm] = dict(fp_obj)
                    if saved_fps:
                        bootstrapped_fps = True

            unchanged_folders: set[str] = set()
            unchanged_set_keys: set[str] = set()
            dirty_folders: set[str] = set()
            deleted_set_keys: set[str] = set()

            if incremental and prev_lib is not None and prev_gen >= 1:
                cur_set_keys = {str(v.get("set_key") or "") for v in current_fps.values()}
                cur_set_keys.discard("")
                for folder_nm, fp_obj in current_fps.items():
                    sk_f = str(fp_obj.get("set_key") or "")
                    explicitly_targeted = target_set_keys is not None and sk_f in target_set_keys
                    old_fp = saved_fps.get(folder_nm)
                    fp_matches = (
                        isinstance(old_fp, dict)
                        and int(old_fp.get("jpg_count") or -1) == int(fp_obj.get("jpg_count") or -2)
                        and int(old_fp.get("max_mtime_ns") or -1) == int(fp_obj.get("max_mtime_ns") or -2)
                        and sk_f in prev_set_keys
                    )
                    if fp_matches and not explicitly_targeted:
                        unchanged_folders.add(folder_nm)
                        if sk_f:
                            unchanged_set_keys.add(sk_f)
                    elif target_set_keys is None or sk_f in target_set_keys:
                        dirty_folders.add(folder_nm)
                    elif sk_f in prev_set_keys:
                        # Untargeted set when caller passed explicit `set_names`
                        unchanged_folders.add(folder_nm)
                        unchanged_set_keys.add(sk_f)

                if target_set_keys is None:
                    deleted_set_keys = prev_set_keys - cur_set_keys
            else:
                dirty_folders = set(current_fps.keys())

            # Zero-work fast path: all sets unchanged and nothing deleted!
            if (
                incremental
                and prev_lib is not None
                and prev_gen >= 1
                and not dirty_folders
                and not deleted_set_keys
            ):
                skipped_unchanged = True
                reused_sets_count = len(unchanged_set_keys)
                if bootstrapped_fps and isinstance(prev_active, dict):
                    updated_active = dict(prev_active)
                    updated_active["set_folder_fingerprints"] = current_fps
                    atomic_write_text(
                        cache_dir / "prototypes_active.json",
                        json.dumps(updated_active, indent=2, sort_keys=True),
                    )
                status = get_prototype_cache_status(base_dir=base_dir, set_library_dir=set_library_dir)
                status["elapsed_s"] = round(time.perf_counter() - t0, 4)
                status["incremental"] = True
                status["skipped_unchanged"] = True
                status["reused_sets"] = reused_sets_count
                status["rebuilt_sets"] = 0
                status["matched_targets"] = matched_targets
                status["unmatched_targets"] = unmatched_targets
                status["last_built_at"] = str(status.get("last_built_at") or status.get("built_at") or "")
                return status

            cat_reader = ensure_shared_catalog(base_dir=base_dir, checklist_path=checklist_path)

            next_gen = prev_gen + 1
            for p_ex in cache_dir.glob("prototypes_gen_*_meta.json"):
                m_g = re.match(r"^prototypes_gen_(\d+)_meta\.json$", p_ex.name)
                if m_g:
                    next_gen = max(next_gen, int(m_g.group(1)) + 1)

            if incremental and prev_lib is not None and unchanged_folders:
                discovered = (
                    _discover_set_template_pairs_in_folders(ref_root, dirty_folders, target_set_keys=target_set_keys)
                    if dirty_folders
                    else {}
                )
            else:
                discovered = _discover_set_template_pairs(ref_root, target_set_keys=target_set_keys)

            kept_cards: list[dict[str, Any]] = []
            kept_finishes: list[dict[str, Any]] = []
            kept_families: list[dict[str, Any]] = []

            if prev_lib is not None and unchanged_set_keys:
                reused_sets_count = len(unchanged_set_keys)
                for idx_c, crec in enumerate(prev_lib.card_records):
                    if str(crec.get("set_key") or "") in unchanged_set_keys:
                        c_copy = dict(crec)
                        c_copy["_subject_vec"] = prev_lib.card_subject_vecs[idx_c]
                        c_copy["_patch_grid_8x12"] = prev_lib.card_patch_grids[idx_c]
                        c_copy["_base_raw_finish_vec"] = prev_lib.card_base_raw_finish_vecs[idx_c]
                        kept_cards.append(c_copy)
                for idx_f, frec in enumerate(prev_lib.finish_records):
                    if str(frec.get("set_key") or "") in unchanged_set_keys:
                        f_copy = dict(frec)
                        f_copy["_finish_vec"] = prev_lib.finish_vecs[idx_f]
                        f_copy["_residual_vec"] = prev_lib.finish_residual_vecs[idx_f]
                        kept_finishes.append(f_copy)
                for fam_m in (prev_lib.meta.get("family_meta") or []):
                    if isinstance(fam_m, dict) and str(fam_m.get("set_key") or "") in unchanged_set_keys:
                        kept_families.append(dict(fam_m))

            set_keys_sorted = sorted(discovered.keys())
            total_sets = len(set_keys_sorted)
            rebuilt_sets_count = total_sets
            for s_idx, sk in enumerate(set_keys_sorted, start=1):
                s_items = discovered[sk]
                if progress_cb is not None:
                    try:
                        progress_cb(s_idx, total_sets, s_items[0]["set_raw"] if s_items else sk)
                    except Exception:
                        pass
                p_cards, p_fins, p_fams = _build_set_prototypes(s_items, cat_reader)
                kept_cards.extend(p_cards)
                kept_finishes.extend(p_fins)
                kept_families.extend(p_fams)

            if kept_cards:
                card_subj_f16 = np.stack([c.pop("_subject_vec") for c in kept_cards], axis=0).astype(np.float16)
                card_patch_f16 = np.stack([c.pop("_patch_grid_8x12") for c in kept_cards], axis=0).astype(np.float16)
                card_braw_f16 = np.stack([c.pop("_base_raw_finish_vec") for c in kept_cards], axis=0).astype(np.float16)
            else:
                card_subj_f16 = np.zeros((0, SUBJECT_DIM), dtype=np.float16)
                card_patch_f16 = np.zeros((0, *PATCH_GRID_SHAPE), dtype=np.float16)
                card_braw_f16 = np.zeros((0, FINISH_DIM), dtype=np.float16)

            if kept_finishes:
                fin_vecs_f16 = np.stack([f.pop("_finish_vec") for f in kept_finishes], axis=0).astype(np.float16)
                fin_res_f16 = np.stack([f.pop("_residual_vec") for f in kept_finishes], axis=0).astype(np.float16)
            else:
                fin_vecs_f16 = np.zeros((0, FINISH_DIM), dtype=np.float16)
                fin_res_f16 = np.zeros((0, FINISH_DIM), dtype=np.float16)

            npz_filename = f"prototypes_gen_{next_gen:04d}.npz"
            meta_filename = f"prototypes_gen_{next_gen:04d}_meta.json"
            npz_path = cache_dir / npz_filename
            meta_path = cache_dir / meta_filename
            built_at = datetime.now().isoformat(timespec="seconds")

            distinct_sets = {str(c["set_key"]) for c in kept_cards} | {str(f["set_key"]) for f in kept_finishes}
            borderless_cnt = sum(1 for fm in kept_families if bool(fm.get("is_borderless_front")))
            team_cond_cnt = sum(1 for f in kept_finishes if bool(f.get("is_team_conditioned")))

            def _write_npz(tmp_p: Path) -> None:
                with open(tmp_p, "wb") as fh_npz:
                    np.savez_compressed(
                        fh_npz,
                        card_subject_vecs=card_subj_f16,
                        card_patch_grids=card_patch_f16,
                        card_base_raw_finish_vecs=card_braw_f16,
                        finish_vecs=fin_vecs_f16,
                        finish_residual_vecs=fin_res_f16,
                    )

            atomic_write_bytes(npz_path, _write_npz)

            full_meta = {
                "schema_version": PROTOTYPE_SCHEMA_VERSION,
                "generation": next_gen,
                "built_at": built_at,
                "set_folder_fingerprints": current_fps,
                "proto_cards": kept_cards,
                "proto_finishes": kept_finishes,
                "family_meta": kept_families,
            }
            atomic_write_text(meta_path, json.dumps(full_meta, indent=2))

            active_payload = {
                "schema_version": PROTOTYPE_SCHEMA_VERSION,
                "generation": next_gen,
                "npz_filename": npz_filename,
                "meta_filename": meta_filename,
                "built_at": built_at,
                "sets_indexed": len(distinct_sets),
                "proto_cards_count": len(kept_cards),
                "proto_finishes_count": len(kept_finishes),
                "borderless_families_count": borderless_cnt,
                "team_conditioned_finishes_count": team_cond_cnt,
                "set_folder_fingerprints": current_fps,
            }
            atomic_write_text(cache_dir / "prototypes_active.json", json.dumps(active_payload, indent=2, sort_keys=True))

            # Populate in-memory cache immediately
            lib = PrototypeLibrary(
                generation=next_gen,
                cache_dir=cache_dir,
                meta=full_meta,
                card_subject_vecs=card_subj_f16.astype(np.float32),
                card_patch_grids=card_patch_f16.astype(np.float32),
                card_base_raw_finish_vecs=card_braw_f16.astype(np.float32),
                finish_vecs=fin_vecs_f16.astype(np.float32),
                finish_residual_vecs=fin_res_f16.astype(np.float32),
            )
            ck = (os.path.normcase(str(cache_dir.resolve())), next_gen)
            with _PROTO_CACHE_LOCK:
                stale = [k for k in _MEM_PROTO_LIBRARIES if k[0] == ck[0] and k != ck]
                for sk_old in stale:
                    _MEM_PROTO_LIBRARIES.pop(sk_old, None)
                _MEM_PROTO_LIBRARIES[ck] = lib

            _best_effort_gc_old_proto_generations(cache_dir, keep_gen=next_gen)
    finally:
        if prev_cv_threads is not None and prev_cv_threads >= 0:
            try:
                cv2.setNumThreads(prev_cv_threads)
            except Exception:
                pass

    status = get_prototype_cache_status(base_dir=base_dir, set_library_dir=set_library_dir)
    status["elapsed_s"] = round(time.perf_counter() - t0, 4)
    status["incremental"] = bool(incremental)
    status["skipped_unchanged"] = bool(skipped_unchanged)
    status["reused_sets"] = int(reused_sets_count)
    status["rebuilt_sets"] = int(rebuilt_sets_count)
    status["matched_targets"] = matched_targets
    status["unmatched_targets"] = unmatched_targets
    status["last_built_at"] = str(status.get("last_built_at") or status.get("built_at") or "")
    return status


_SCANNER_MEM_STAT_TTL: dict[str, tuple[float, dict[tuple[str, str, str], dict[str, Any]]]] = {}


def clear_prototype_memory_cache() -> None:
    """Clears in-memory cached `PrototypeLibrary` handles and scanner parallel memory cache."""
    with _PROTO_CACHE_LOCK:
        _MEM_PROTO_LIBRARIES.clear()
    with _SCANNER_MEM_LOCK:
        _SCANNER_MEM_CACHE.clear()
        _SCANNER_MEM_STAT_TTL.clear()


# ==============================================================================
# STAGE 3: LIVE SCANNER-NATIVE PARALLEL PROTOTYPE MEMORY (`scanner_parallel_memory.npz`)
# ==============================================================================
def get_scanner_parallel_memory_path(
    memory_path: Optional[Path | str] = None,
    *,
    base_dir: Optional[Path | str] = None,
    for_write: bool = False,
) -> Path:
    """Returns `<get_live_base_dir()>/Cache/System/scanner_parallel_memory.npz` (honoring `TABULAS_TEST_VAULT_DIR` & sandbox)."""
    if memory_path is not None:
        return Path(memory_path)
    live_base = Path(base_dir) if base_dir is not None else get_live_base_dir()
    test_vault_env = os.environ.get("TABULAS_TEST_VAULT_DIR", "").strip()
    if test_vault_env and not _cfg._is_temp_override_path(live_base):
        return Path(test_vault_env) / "scanner_parallel_memory.npz"
    raw_p = live_base / "Cache" / "System" / "scanner_parallel_memory.npz"
    if base_dir is None:
        return prepare_sandbox_cow_write_path(raw_p, copy_if_missing=True) if for_write else resolve_sandbox_read_path(raw_p)
    return raw_p


def load_scanner_parallel_memory(
    memory_path: Optional[Path | str] = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """
    Loads persisted scanner-native parallel `Finish_Vec` memory keyed by:
      `(canonical_set_key(Set), canonical_design_family_key(Design_Family_Root), canonical_subset_key(Subset_Parallel, Set))`.
    """
    target = get_scanner_parallel_memory_path(memory_path)
    raw_key = os.path.normcase(str(target))
    now_mono = time.perf_counter()
    with _SCANNER_MEM_LOCK:
        ttl_hit = _SCANNER_MEM_STAT_TTL.get(raw_key)
        if ttl_hit is not None and (now_mono - ttl_hit[0]) < 0.35:
            return dict(ttl_hit[1])

    if not target.is_file():
        with _SCANNER_MEM_LOCK:
            _SCANNER_MEM_STAT_TTL[raw_key] = (now_mono, {})
        return {}
    try:
        resolved_s = os.path.normcase(str(target.resolve()))
        mt_ns = int(target.stat().st_mtime_ns)
    except Exception:
        return {}

    ck = (resolved_s, mt_ns)
    with _SCANNER_MEM_LOCK:
        cached = _SCANNER_MEM_CACHE.get(ck)
        if cached is not None:
            _SCANNER_MEM_STAT_TTL[raw_key] = (now_mono, cached)
            return dict(cached)

    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        with np.load(str(target), allow_pickle=False) as npz:
            keys_raw = json.loads(str(npz["keys_json"].item()))
            meta_raw = json.loads(str(npz["meta_json"].item()))
            f_vecs = np.asarray(npz["finish_vecs"], dtype=np.float32)
            raw_f_vecs = (
                np.asarray(npz["raw_finish_vecs"], dtype=np.float32)
                if "raw_finish_vecs" in npz.files
                else f_vecs.copy()
            )
            for i, k_trip in enumerate(keys_raw):
                if not isinstance(k_trip, (list, tuple)) or len(k_trip) != 3 or i >= len(f_vecs):
                    continue
                kt = (str(k_trip[0]), str(k_trip[1]), str(k_trip[2]))
                m_i = meta_raw[i] if (isinstance(meta_raw, list) and i < len(meta_raw) and isinstance(meta_raw[i], dict)) else {}
                out[kt] = {
                    **m_i,
                    "key": kt,
                    "finish_vec": _l2_norm(f_vecs[i]),
                    "raw_finish_vec": raw_f_vecs[i].copy(),
                    "sample_count": max(1, int(m_i.get("sample_count", 1) or 1)),
                }
    except Exception:
        return {}

    with _SCANNER_MEM_LOCK:
        stale = [k for k in _SCANNER_MEM_CACHE if k[0] == resolved_s and k != ck]
        for sk in stale:
            _SCANNER_MEM_CACHE.pop(sk, None)
        _SCANNER_MEM_CACHE[ck] = out
        _SCANNER_MEM_STAT_TTL[raw_key] = (now_mono, out)
    return dict(out)


def record_scanner_parallel_memory(
    img_or_path: Any,
    set_name: str,
    subset_parallel: str,
    *,
    design_family_root: str = "",
    card_number: str = "",
    holder_type: str = "auto",
    memory_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Persists a confirmed tight-cropped inner-border `Finish_Vec` signature in
    `<get_live_base_dir()>/Cache/System/scanner_parallel_memory.npz` keyed by:
      `(canonical_set_key(Set), canonical_design_family_key(Design_Family_Root), canonical_subset_key(Subset_Parallel, Set))`.
    """
    s_clean = " ".join(str(set_name or "").split()).strip()
    sub_clean = " ".join(str(subset_parallel or "").split()).strip()
    if not s_clean or not sub_clean:
        return {"ok": False, "error": "missing_set_or_subset"}

    source_hint = ""
    if isinstance(img_or_path, (str, Path)):
        p_in = Path(img_or_path)
        source_hint = str(p_in)
        bgr = _imread_unicode_bgr(p_in)
        if bgr is None:
            return {"ok": False, "error": f"image_not_found:{p_in}"}
    elif isinstance(img_or_path, Image.Image):
        bgr = _coerce_bgr(img_or_path)
    elif isinstance(img_or_path, np.ndarray):
        if img_or_path.size == 0:
            return {"ok": False, "error": "empty_image"}
        bgr = _coerce_bgr(img_or_path)
    else:
        return {"ok": False, "error": "unsupported_image_input"}

    # Tight-crop inner physical card (stripping toploader PVC rim & penny sleeve halo)
    inner_bgr = bgr
    try:
        from Core.parallel_inference import locate_inner_card_in_toploader

        rgb_in = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        tl_res = locate_inner_card_in_toploader(rgb_in, holder_type=holder_type, source_hint=source_hint)
        inner_rgb = tl_res["inner_crop_rgb"]
        if not (tl_res.get("holder_stripped") or tl_res.get("is_toploader")):
            try:
                from Core.neural_vision import strip_holder_glare_to_inner_card

                inner_rgb, _ = strip_holder_glare_to_inner_card(inner_rgb, holder_hint=holder_type)
            except Exception:
                pass
        inner_bgr = cv2.cvtColor(inner_rgb, cv2.COLOR_RGB2BGR)
    except Exception:
        inner_bgr = bgr

    eff_fam_root = str(design_family_root or "").strip()
    if not eff_fam_root:
        eff_fam_root, _, _ = resolve_design_family_root(sub_clean)
    s_key = canonical_set_key(s_clean)
    fam_key = canonical_design_family_key(eff_fam_root)
    sub_key = canonical_subset_key(sub_clean, s_clean)
    if not s_key or not sub_key:
        return {"ok": False, "error": "invalid_canonical_key"}

    dual = extract_card_dual_vectors(inner_bgr, clean_reference=False, subset_name=sub_clean)
    new_fvec = _l2_norm(np.asarray(dual["finish_vec"], dtype=np.float32))
    new_raw_fvec = np.asarray(dual["_raw_finish_vec"], dtype=np.float32)

    target_p = get_scanner_parallel_memory_path(memory_path, for_write=True)
    target_p.parent.mkdir(parents=True, exist_ok=True)
    lock_p = target_p.with_suffix(".npz.lock")
    key_tup = (s_key, fam_key, sub_key)

    with _SCANNER_MEM_LOCK, interprocess_file_lock(lock_p, timeout=15.0):
        current_map = load_scanner_parallel_memory(target_p)
        prev = current_map.get(key_tup)
        cnum_clean = str(card_number or "").strip().lstrip("#")
        now_s = datetime.now().isoformat(timespec="seconds")
        if prev is not None:
            old_n = max(1, int(prev.get("sample_count", 1) or 1))
            old_f = np.asarray(prev["finish_vec"], dtype=np.float32)
            old_rf = np.asarray(prev.get("raw_finish_vec", old_f), dtype=np.float32)
            new_n = old_n + 1
            merged_f = _l2_norm(old_f * float(old_n) + new_fvec)
            merged_rf = ((old_rf * float(old_n) + new_raw_fvec) / float(new_n)).astype(np.float32)
            prev_cnums = [str(x) for x in (prev.get("card_numbers") or []) if str(x)]
            if cnum_clean and cnum_clean not in prev_cnums:
                prev_cnums.append(cnum_clean)
            cnums_list = prev_cnums[-20:]
        else:
            new_n = 1
            merged_f = new_fvec
            merged_rf = new_raw_fvec
            cnums_list = [cnum_clean] if cnum_clean else []

        b_stats_clean = {
            str(bk): round(float(bv), 4)
            for bk, bv in (dual.get("border_stats") or {}).items()
            if isinstance(bv, (int, float, np.floating, np.integer))
        }
        current_map[key_tup] = {
            "key": key_tup,
            "set_name": s_clean,
            "set_key": s_key,
            "design_family_root": eff_fam_root,
            "design_family_key": fam_key,
            "subset_parallel": sub_clean,
            "subset_canon": sub_key,
            "sample_count": new_n,
            "card_numbers": cnums_list,
            "border_stats": b_stats_clean,
            "updated_at": now_s,
            "finish_vec": merged_f,
            "raw_finish_vec": merged_rf,
        }

        ordered_keys = sorted(current_map.keys())
        f_mat = np.stack([current_map[k]["finish_vec"] for k in ordered_keys], axis=0).astype(np.float32)
        rf_mat = np.stack([current_map[k]["raw_finish_vec"] for k in ordered_keys], axis=0).astype(np.float32)
        meta_list = [
            {
                mk: mv
                for mk, mv in current_map[k].items()
                if mk not in ("finish_vec", "raw_finish_vec", "key")
            }
            for k in ordered_keys
        ]
        tmp_p = target_p.parent / f"{target_p.stem}.tmp.{os.getpid()}.{threading.get_ident()}.npz"
        try:
            np.savez_compressed(
                str(tmp_p),
                keys_json=np.array(json.dumps([list(k) for k in ordered_keys])),
                meta_json=np.array(json.dumps(meta_list)),
                finish_vecs=f_mat,
                raw_finish_vecs=rf_mat,
            )
            os.replace(str(tmp_p), str(target_p))
        finally:
            if tmp_p.exists():
                try:
                    tmp_p.unlink()
                except Exception:
                    pass

        try:
            _SCANNER_MEM_STAT_TTL.clear()
            res_s = os.path.normcase(str(target_p.resolve()))
            mt_new = int(target_p.stat().st_mtime_ns)
            stale = [k for k in _SCANNER_MEM_CACHE if k[0] == res_s]
            for sk_old in stale:
                _SCANNER_MEM_CACHE.pop(sk_old, None)
            _SCANNER_MEM_CACHE[(res_s, mt_new)] = dict(current_map)
            _SCANNER_MEM_STAT_TTL[os.path.normcase(str(target_p))] = (time.perf_counter(), dict(current_map))
        except Exception:
            pass

    return {
        "ok": True,
        "key": key_tup,
        "set_name": s_clean,
        "design_family_root": eff_fam_root,
        "subset_parallel": sub_clean,
        "sample_count": new_n,
        "memory_path": str(target_p),
        "finish_vec": merged_f,
    }
