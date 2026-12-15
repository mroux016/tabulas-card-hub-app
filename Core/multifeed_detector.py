from __future__ import annotations

"""
Core/multifeed_detector.py — Sub-5ms Pre-SKU Multi-Signal Scanner Multifeed Detector
and Safe Quarantine / Deletion Helper.

Combines 3 orthogonal physical & structural signals on a fast downscaled working buffer
(~320px max dimension) so both slight (7-11% feed elongation) and heavy (~50%+ near-square)
overlaps are caught prior to SKU allocation with zero false positives on normal penny-sleeved
cards (~1.38-1.43), 3x4 toploaders (~1.30-1.35), or A&G / Tobacco minis (~1.75-1.85):

  - Signal 1 (`extreme_feed_geometry`):
      `long_edge / short_edge < 1.22` on detected card foreground / scan crop.
  - Signal 2 (`moderate_feed_elongation_with_seam` / `aspect_mismatch_with_seam` / `portrait_feed_elongation_with_seam`):
      Compressed aspect (`< 1.34` raw/penny-sleeve, `< 1.27` rigid holder / detected plastic rim),
      front-vs-back aspect mismatch (`abs(front_aspect - back_aspect) > 0.06`), or non-mini
      elongation (`> 1.50` outside mini bounds) COMBINED with a straight interior full-width
      card-edge seam (`12%..88%` of frame spanning `>= 55%` of central width with sharp directional
      gradient + adjacent uniform border strip) OR a lateral silhouette stair-step notch.
  - Signal 3 (`duplicate_back_structure`):
      Duplicate back structural markers via optional OCR text regexes AND pure-CV `<1.5ms` band/layout
      detection (two `CMP` / copyright legal blocks, two `MAJ. LEA. TOTALS` stat-table header bars
      with repeated row periodicity beneath each, or two stacked card-number + nameplate banners).
"""

from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import threading
import time
from typing import Any, Optional, Sequence
import uuid

import cv2
import numpy as np
from PIL import Image

import Core.config as _cfg

__version__ = "0.29.1"

MAX_WORK_DIM = 336

_RIGID_HOLDER_TOKENS = (
    "toploader",
    "top_loader",
    "top-loader",
    "tl",
    "magnetic",
    "one_touch",
    "onetouch",
    "semi_rigid",
    "semi-rigid",
    "card_saver",
    "cardsaver",
    "sr",
    "graded",
    "slab",
)

_CMP_CODE_RE = re.compile(r"\bCMP[\s\-:]*[0-9OIlS]{5,10}\b", re.IGNORECASE)
_COPYRIGHT_LEGAL_RE = re.compile(
    r"(?:©|\(c\)|copyright)\s*(?:\d{4}[\s,\-]*)?(?:the\s+)?(?:topps|panini|upper\s+deck|bowman|fanatics)"
    r"|officially\s+licensed(?:\s+product)?",
    re.IGNORECASE,
)
_STAT_HEADER_TEXT_RE = re.compile(
    r"(?:maj\.?\s*lea\.?\s*totals|major\s+league\s+(?:batting|pitching|totals|record)|"
    r"complete\s+major\s+league|career\s+totals)",
    re.IGNORECASE,
)
_STAT_TABLE_TITLE_RE = re.compile(
    r"(?:major\s+league\s+(?:batting|pitching|fielding)?\s*(?:record|statistics|stats)|"
    r"complete\s+major\s+league\s+(?:batting|pitching|record))",
    re.IGNORECASE,
)
_STAT_TOTALS_ROW_RE = re.compile(
    r"(?:maj\.?\s*lea\.?\s*totals|major\s+league\s+totals|career\s+(?:mlb\s+)?totals)",
    re.IGNORECASE,
)
_CARD_BANNER_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:#[A-Z]{0,4}\-?\d{1,4}[A-Z]?|(?!19\d{2}\b|20\d{2}\b)[A-Z]{1,4}\-\d{1,4}[A-Z]?)\s+"
    r"(?!ROUND\b|DRAFT\b|TOTALS\b|LEAGUE\b|BORN\b|HEIGHT\b|WEIGHT\b)[A-Z][A-Z\.\-'\s]{4,28}(?=\n|$)"
)

_MORPH_5x5 = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
_MORPH_3x3 = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))


def _resolve_batches_dir() -> Path:
    """Resolves `BATCHES_DIR` dynamically at call time so `%TEMP%` test overrides apply cleanly."""
    live_sl = _cfg.get_live_set_library_root()
    cfg_batches = getattr(_cfg, "BATCHES_DIR", None)
    init_sl = getattr(_cfg, "_INITIAL_SET_LIBRARY_ROOT", None)
    if cfg_batches is not None:
        p_cfg = Path(cfg_batches)
        if init_sl is not None and p_cfg == Path(init_sl) / "Unprocessed_Cards" / "Batches" and live_sl != Path(init_sl):
            return live_sl / "Unprocessed_Cards" / "Batches"
        return p_cfg
    return live_sl / "Unprocessed_Cards" / "Batches"


def _safe_batch_folder_segment(batch_name: str) -> str:
    raw = str(batch_name or "").strip()
    if not raw:
        return "Unknown_Batch"
    cleaned = Path(raw).name.strip().rstrip(".")
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", cleaned)
    return cleaned or "Unknown_Batch"


def _parse_image_dimensions_from_bytes(data: bytes) -> Optional[tuple[int, int]]:
    """
    Zero-allocation `<0.005ms` header parser for PNG IHDR and JPEG SOF0..SOF15 dimensions.
    Returns `(width, height)` or `None` if format requires PIL fallback.
    """
    n = len(data)
    if n < 24:
        return None

    # PNG: 8-byte signature + 4-byte length + 'IHDR' + 4-byte width + 4-byte height
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return int(w), int(h)
        return None

    # JPEG: SOI (FF D8) followed by marker segments
    if data[0] == 0xFF and data[1] == 0xD8:
        pos = 2
        while pos + 4 <= n:
            if data[pos] != 0xFF:
                pos = data.find(b"\xff", pos)
                if pos < 0:
                    break
            while pos < n and data[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = data[pos]
            pos += 1
            if marker in (0x00, 0x01) or (0xD0 <= marker <= 0xD8):
                continue
            if marker in (0xD9, 0xDA):
                break
            if pos + 2 > n:
                break
            seg_len = (data[pos] << 8) | data[pos + 1]
            if seg_len < 2:
                break
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if pos + 7 <= n:
                    h = (data[pos + 3] << 8) | data[pos + 4]
                    w = (data[pos + 5] << 8) | data[pos + 6]
                    if w > 0 and h > 0:
                        return int(w), int(h)
                break
            pos += seg_len

    return None


def _peek_image_dimensions(path: Path | str) -> Optional[tuple[int, int]]:
    """
    Lazily reads `(width, height)` from image headers (`<0.05ms`, zero pixel decode),
    using fast PNG/JPEG byte-header inspection with `PIL.Image.open(path).size` fallback,
    closing file handles immediately.
    """
    if path is None:
        return None
    try:
        p = Path(path)
        if not p.is_file():
            return None
        with open(p, "rb") as fh:
            head = fh.read(65536)
        fast_dims = _parse_image_dimensions_from_bytes(head)
        if fast_dims is not None:
            return fast_dims
        with Image.open(p) as pim:
            w, h = pim.size
        if w > 0 and h > 0:
            return int(w), int(h)
    except Exception:
        return None
    return None


def _select_reduced_imread_flag(
    orig_w: int,
    orig_h: int,
    max_dim: int = MAX_WORK_DIM,
    *,
    grayscale: bool = False,
) -> int:
    """
    Selects OpenCV reduced DCT decode flags dynamically from `longest0 = max(orig_w, orig_h)` vs `max_dim`:
      - `longest0 >= max_dim * 3.5` (e.g. >= 1176px at max_dim=336): 1/4 hardware DCT decode
      - `max_dim * 1.8 <= longest0 < max_dim * 3.5` (e.g. 605..1175px): 1/2 hardware DCT decode
      - `< max_dim * 1.8` (< 605px): standard full decode
    """
    longest0 = max(int(orig_w), int(orig_h))
    if longest0 >= float(max_dim) * 3.5:
        return cv2.IMREAD_REDUCED_GRAYSCALE_4 if grayscale else cv2.IMREAD_REDUCED_COLOR_4
    if longest0 >= float(max_dim) * 1.8:
        return cv2.IMREAD_REDUCED_GRAYSCALE_2 if grayscale else cv2.IMREAD_REDUCED_COLOR_2
    return cv2.IMREAD_GRAYSCALE if grayscale else cv2.IMREAD_COLOR


def _decode_pil_draft_stream(
    src_obj: Any,
    max_dim: int = MAX_WORK_DIM,
    *,
    grayscale: bool = False,
) -> Optional[np.ndarray]:
    """
    Unicode-safe fallback decoder using `PIL.Image.open` + `pim.draft(...)` on a `Path` or `BytesIO`
    so non-ASCII Windows paths and exotic formats also benefit from libjpeg reduced DCT decoding.
    """
    try:
        target_mode = "L" if grayscale else "RGB"
        with Image.open(src_obj) as pim:
            try:
                pim.draft(target_mode, (max_dim, max_dim))
            except Exception:
                pass
            converted = pim.convert(target_mode)
            w0, h0 = converted.size
            if w0 <= 0 or h0 <= 0:
                return None
            longest0 = max(w0, h0)
            if longest0 > max_dim:
                sc0 = float(max_dim) / float(longest0)
                converted = converted.resize(
                    (max(16, int(round(w0 * sc0))), max(16, int(round(h0 * sc0)))),
                    Image.Resampling.BILINEAR,
                )
            arr = np.asarray(converted, dtype=np.uint8)
            if grayscale:
                return np.ascontiguousarray(arr)
            return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    except Exception:
        return None


def _decode_path_pil_draft(
    p: Path,
    max_dim: int = MAX_WORK_DIM,
    *,
    grayscale: bool = False,
) -> Optional[np.ndarray]:
    return _decode_pil_draft_stream(p, max_dim=max_dim, grayscale=grayscale)


def _read_file_bytes_once(path_in: Path | str) -> Optional[bytes]:
    if path_in is None:
        return None
    try:
        with open(path_in, "rb") as fh:
            data = fh.read()
        return data if data else None
    except (OSError, TypeError, ValueError):
        return None


def _coerce_ndarray_to_u8(arr: np.ndarray) -> np.ndarray:
    if arr.dtype == np.uint8:
        return arr
    if arr.dtype == np.uint16:
        return (arr >> 8).astype(np.uint8)
    arr_f = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=255.0, neginf=0.0)
    f_max = float(arr_f.max()) if arr_f.size > 0 else 0.0
    if 0.0 < f_max <= 1.001 and np.issubdtype(arr.dtype, np.floating):
        arr_f = arr_f * 255.0
    elif f_max > 255.5 and np.issubdtype(arr.dtype, np.integer):
        arr_f = arr_f / 257.0
    return np.clip(np.round(arr_f), 0.0, 255.0).astype(np.uint8)


def _ndarray_u8_to_gray(arr_u8: np.ndarray) -> np.ndarray:
    if arr_u8.ndim == 2:
        return arr_u8
    ch = arr_u8.shape[2]
    if ch in (1, 2):
        return np.ascontiguousarray(arr_u8[:, :, 0])
    if ch == 3:
        return cv2.cvtColor(arr_u8, cv2.COLOR_BGR2GRAY)
    if ch == 4:
        return cv2.cvtColor(arr_u8, cv2.COLOR_BGRA2GRAY)
    return cv2.cvtColor(np.ascontiguousarray(arr_u8[:, :, :3]), cv2.COLOR_BGR2GRAY)


def _ndarray_u8_to_bgr(arr_u8: np.ndarray) -> np.ndarray:
    if arr_u8.ndim == 2:
        return cv2.cvtColor(arr_u8, cv2.COLOR_GRAY2BGR)
    ch = arr_u8.shape[2]
    if ch in (1, 2):
        return cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2BGR)
    if ch == 4:
        return cv2.cvtColor(arr_u8, cv2.COLOR_BGRA2BGR)
    if ch == 3:
        return arr_u8
    return np.ascontiguousarray(arr_u8[:, :, :3])


def _decode_bytes_to_work_gray(buf: bytes, max_dim: int = MAX_WORK_DIM) -> Optional[np.ndarray]:
    """
    Single-read in-memory grayscale DCT decode (`IMREAD_REDUCED_GRAYSCALE_8/4/2` via `cv2.imdecode`)
    that skips JPEG Cb/Cr chroma planes and avoids `cv2.resize` on hi-res 300+ DPI scans.
    """
    if not buf:
        return None
    dims = _parse_image_dimensions_from_bytes(buf)
    if dims is None:
        try:
            with Image.open(io.BytesIO(buf)) as pim:
                w0, h0 = pim.size
                if w0 > 0 and h0 > 0:
                    dims = (int(w0), int(h0))
        except Exception:
            dims = None
    if dims is not None:
        long_d = max(dims[0], dims[1])
        short_d = min(dims[0], dims[1])
        if long_d >= int(max_dim * 4.8) and short_d >= 1200:
            flag = cv2.IMREAD_REDUCED_GRAYSCALE_8
        else:
            flag = _select_reduced_imread_flag(dims[0], dims[1], max_dim=max_dim, grayscale=True)
    else:
        flag = cv2.IMREAD_GRAYSCALE
    arr = cv2.imdecode(np.frombuffer(buf, dtype=np.uint8), flag)
    if arr is None:
        return _decode_pil_draft_stream(io.BytesIO(buf), max_dim=max_dim, grayscale=True)
    if arr.size == 0 or arr.ndim < 2:
        return None
    arr = _ndarray_u8_to_gray(_coerce_ndarray_to_u8(arr))

    h, w = arr.shape[:2]
    longest = max(h, w)
    if longest > int(max_dim * 2.4):
        step = max(2, longest // (max_dim * 2))
        arr = np.ascontiguousarray(arr[::step, ::step])
        h, w = arr.shape[:2]
        longest = max(h, w)
    if longest > max_dim:
        scale = float(max_dim) / float(longest)
        interp = cv2.INTER_LINEAR if flag != cv2.IMREAD_GRAYSCALE else cv2.INTER_AREA
        arr = cv2.resize(
            arr,
            (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
            interpolation=interp,
        )
    return arr


def _decode_bytes_to_work_bgr(buf: bytes, max_dim: int = MAX_WORK_DIM) -> Optional[np.ndarray]:
    """Single-read in-memory 3-channel BGR DCT decode (`IMREAD_REDUCED_COLOR_4/2` via `cv2.imdecode`)."""
    if not buf:
        return None
    dims = _parse_image_dimensions_from_bytes(buf)
    if dims is None:
        try:
            with Image.open(io.BytesIO(buf)) as pim:
                w0, h0 = pim.size
                if w0 > 0 and h0 > 0:
                    dims = (int(w0), int(h0))
        except Exception:
            dims = None
    from_reduced = False
    if dims is not None:
        flag = _select_reduced_imread_flag(dims[0], dims[1], max_dim=max_dim, grayscale=False)
        from_reduced = flag != cv2.IMREAD_COLOR
    else:
        flag = cv2.IMREAD_COLOR

    arr = cv2.imdecode(np.frombuffer(buf, dtype=np.uint8), flag)
    if arr is None:
        return _decode_pil_draft_stream(io.BytesIO(buf), max_dim=max_dim, grayscale=False)
    if arr.size == 0 or arr.ndim < 2:
        return None

    h, w = arr.shape[:2]
    longest = max(h, w)
    stride_trigger = int(max_dim * 2.4) if from_reduced else int(max_dim * 1.6)
    if longest > stride_trigger:
        step = max(2, (longest + max_dim - 1) // max_dim) if not from_reduced else max(2, longest // (max_dim * 2))
        arr = np.ascontiguousarray(arr[::step, ::step])
        h, w = arr.shape[:2]
        longest = max(h, w)

    arr = _ndarray_u8_to_bgr(_coerce_ndarray_to_u8(arr))

    if longest > max_dim:
        scale = float(max_dim) / float(longest)
        arr = cv2.resize(
            arr,
            (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    return arr


def _to_fast_work_gray(img_in: Any, max_dim: int = MAX_WORK_DIM) -> Optional[np.ndarray]:
    """
    Converts `Path|str`, `PIL.Image.Image`, or `np.ndarray` into a compact `uint8`
    single-channel grayscale array with `max(h, w) <= max_dim` using `cv2.IMREAD_REDUCED_GRAYSCALE_*`.
    """
    if img_in is None:
        return None

    if isinstance(img_in, (str, Path)):
        buf = _read_file_bytes_once(img_in)
        if buf is None:
            return None
        return _decode_bytes_to_work_gray(buf, max_dim=max_dim)
    elif isinstance(img_in, Image.Image):
        w0, h0 = img_in.size
        if w0 <= 0 or h0 <= 0:
            return None
        g_pil = img_in.convert("L")
        longest0 = max(w0, h0)
        if longest0 > max_dim:
            sc0 = float(max_dim) / float(longest0)
            g_pil = g_pil.resize(
                (max(16, int(round(w0 * sc0))), max(16, int(round(h0 * sc0)))),
                Image.Resampling.BILINEAR,
            )
        return np.ascontiguousarray(np.asarray(g_pil, dtype=np.uint8))
    elif isinstance(img_in, np.ndarray):
        arr = img_in
    else:
        return None

    if arr.size == 0 or arr.ndim < 2:
        return None
    arr = _ndarray_u8_to_gray(_coerce_ndarray_to_u8(arr))

    h, w = arr.shape[:2]
    longest = max(h, w)
    if longest > int(max_dim * 2.4):
        step = max(2, longest // (max_dim * 2))
        arr = np.ascontiguousarray(arr[::step, ::step])
        h, w = arr.shape[:2]
        longest = max(h, w)
    if longest > max_dim:
        scale = float(max_dim) / float(longest)
        arr = cv2.resize(
            arr,
            (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    return arr


def _to_fast_work_bgr(img_in: Any, max_dim: int = MAX_WORK_DIM) -> Optional[np.ndarray]:
    """
    Converts `np.ndarray` (BGR/gray/BGRA), `PIL.Image.Image` (RGB/RGBA/L), or `Path|str`
    into a compact `uint8` 3-channel BGR array with `max(h, w) <= max_dim` via single-read
    in-memory `cv2.IMREAD_REDUCED_COLOR_4/2` DCT decode (or `<0.25ms` in RAM).
    """
    if img_in is None:
        return None

    if isinstance(img_in, (str, Path)):
        buf = _read_file_bytes_once(img_in)
        if buf is None:
            return None
        return _decode_bytes_to_work_bgr(buf, max_dim=max_dim)
    elif isinstance(img_in, Image.Image):
        w0, h0 = img_in.size
        if w0 <= 0 or h0 <= 0:
            return None
        longest0 = max(w0, h0)
        if longest0 > max_dim:
            sc0 = float(max_dim) / float(longest0)
            small_pil = img_in.convert("RGB").resize(
                (max(16, int(round(w0 * sc0))), max(16, int(round(h0 * sc0)))),
                Image.Resampling.NEAREST if longest0 > max_dim * 3 else Image.Resampling.BILINEAR,
            )
            rgb = np.asarray(small_pil, dtype=np.uint8)
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        rgb = np.asarray(img_in.convert("RGB"), dtype=np.uint8)
        arr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    elif isinstance(img_in, np.ndarray):
        arr = img_in
    else:
        return None

    if arr.size == 0 or arr.ndim < 2:
        return None

    h, w = arr.shape[:2]
    longest = max(h, w)
    if longest > int(max_dim * 1.6):
        step = max(2, (longest + max_dim - 1) // max_dim)
        arr = np.ascontiguousarray(arr[::step, ::step])
        h, w = arr.shape[:2]
        longest = max(h, w)

    arr = _ndarray_u8_to_bgr(_coerce_ndarray_to_u8(arr))

    if longest > max_dim:
        scale = float(max_dim) / float(longest)
        nw = max(16, int(round(w * scale)))
        nh = max(16, int(round(h * scale)))
        arr = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)

    return arr


def _find_runs_fast(mask_1d: np.ndarray, min_len: int = 2, max_len: int = 80) -> list[tuple[int, int]]:
    """Vectorized C-speed run-length finder on a 1D boolean array."""
    if mask_1d.size == 0 or not mask_1d.any():
        return []
    padded = np.empty(mask_1d.size + 2, dtype=np.bool_)
    padded[0] = False
    padded[1:-1] = mask_1d
    padded[-1] = False
    edges = np.flatnonzero(padded[1:] != padded[:-1])
    starts = edges[0::2]
    ends = edges[1::2]
    lengths = ends - starts
    valid = np.flatnonzero((lengths >= min_len) & (lengths <= max_len))
    return [(int(starts[i]), int(ends[i])) for i in valid]


def _extract_foreground_roi_gray(
    gray: np.ndarray,
) -> tuple[np.ndarray, Optional[np.ndarray], bool]:
    """
    Zero-`cvtColor` grayscale foreground ROI extractor for dark scanner platens.
    Returns `(roi_gray, fg_mask, needs_color_fallback)`.
    """
    h, w = gray.shape[:2]
    if h < 32 or w < 32:
        return gray, None, False

    px = max(2, int(round(w * 0.03)))
    py = max(2, int(round(h * 0.03)))

    iy1, iy2 = max(py + 1, h // 5), min(h - py - 1, (h * 4) // 5)
    ix1, ix2 = max(px + 1, w // 5), min(w - px - 1, (w * 4) // 5)
    core_mean = float(gray[iy1:iy2, ix1:ix2].mean())

    top_s = gray[:py, ::4]
    bot_s = gray[-py:, ::4]
    left_s = gray[::4, :px]
    right_s = gray[::4, -px:]
    p_max = max(int(top_s.max()), int(bot_s.max()), int(left_s.max()), int(right_s.max()))
    if p_max <= 58:
        p_min = min(int(top_s.min()), int(bot_s.min()), int(left_s.min()), int(right_s.min()))
        perim_med = float((p_min + p_max) * 0.5)
        perim_iqr = float(p_max - p_min)
    else:
        perim_vals = np.concatenate([top_s.ravel(), bot_s.ravel(), left_s.ravel(), right_s.ravel()])
        n_p = perim_vals.size
        q1_i = n_p // 4
        med_i = n_p // 2
        q3_i = (n_p * 3) // 4
        part = np.partition(perim_vals, (q1_i, med_i, q3_i))
        perim_med = float(part[med_i])
        perim_iqr = float(int(part[q3_i]) - int(part[q1_i]))

    if perim_med <= 58.0 and perim_iqr <= 24.0:
        if core_mean <= perim_med + 22.0:
            return gray, None, True
        thr_g = int(perim_med + 18.0)
        fg_bool = gray > thr_g
        cols = np.flatnonzero(fg_bool.mean(axis=0) >= 0.18)
        rows = np.flatnonzero(fg_bool.mean(axis=1) >= 0.18)
        if cols.size >= 16 and rows.size >= 16:
            x1, x2 = int(cols[0]), int(cols[-1]) + 1
            y1, y2 = int(rows[0]), int(rows[-1]) + 1
            if (x2 - x1) >= int(w * 0.30) and (y2 - y1) >= int(h * 0.30):
                return gray[y1:y2, x1:x2], fg_bool[y1:y2, x1:x2], False
        return gray, None, True

    if perim_med >= 248.0 and perim_iqr <= 3.0:
        return gray, None, True

    return gray, None, False


def _extract_foreground_roi(
    work_bgr: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
    """
    Extracts the foreground card/pair ROI when surrounded by a dark scanner backing mat
    (or uniform distinct outer scanner background), keeping white card borders and
    translucent 3x4 toploader plastic borders intact.
    """
    h, w = work_bgr.shape[:2]
    gray = cv2.cvtColor(work_bgr, cv2.COLOR_BGR2GRAY)
    if h < 32 or w < 32:
        return work_bgr, gray, None

    px = max(2, int(round(w * 0.03)))
    py = max(2, int(round(h * 0.03)))
    perim_vals = np.concatenate(
        [
            gray[:py, ::2].ravel(),
            gray[-py:, ::2].ravel(),
            gray[::2, :px].ravel(),
            gray[::2, -px:].ravel(),
        ]
    )
    perim_sorted = np.sort(perim_vals)
    n_p = perim_sorted.size
    perim_med = float(perim_sorted[n_p // 2])
    perim_iqr = float(int(perim_sorted[(n_p * 3) // 4]) - int(perim_sorted[n_p // 4]))

    iy1, iy2 = max(py + 1, h // 5), min(h - py - 1, (h * 4) // 5)
    ix1, ix2 = max(px + 1, w // 5), min(w - px - 1, (w * 4) // 5)
    core_mean = float(gray[iy1:iy2, ix1:ix2].mean())

    # Case 1: Dark scanner platen around brighter card / sleeve / toploader
    if perim_med <= 58.0 and perim_iqr <= 24.0 and (core_mean > perim_med + 22.0):
        thr_g = int(perim_med + 18.0)
        thr_c = int(perim_med + 26.0)
        max_ch = np.maximum(np.maximum(work_bgr[:, :, 0], work_bgr[:, :, 1]), work_bgr[:, :, 2])
        fg = (gray > thr_g) | (max_ch > thr_c)
        fg_u8 = fg.view(np.uint8) * 255
        fg_u8 = cv2.morphologyEx(fg_u8, cv2.MORPH_CLOSE, _MORPH_5x5, iterations=1)
        fg_u8 = cv2.morphologyEx(fg_u8, cv2.MORPH_OPEN, _MORPH_3x3, iterations=1)
        fg_bool = fg_u8 > 0
        cols = np.flatnonzero(fg_bool.mean(axis=0) >= 0.18)
        rows = np.flatnonzero(fg_bool.mean(axis=1) >= 0.18)
        if cols.size >= 16 and rows.size >= 16:
            x1, x2 = int(cols[0]), int(cols[-1]) + 1
            y1, y2 = int(rows[0]), int(rows[-1]) + 1
            if (x2 - x1) >= int(w * 0.30) and (y2 - y1) >= int(h * 0.30):
                return work_bgr[y1:y2, x1:x2], gray[y1:y2, x1:x2], fg_bool[y1:y2, x1:x2]

    # Case 2: Pure flat white scanner bed with genuine inset margins on all 4 sides
    if perim_med >= 248.0 and perim_iqr <= 3.0:
        diff = np.max(np.abs(work_bgr.astype(np.int16) - int(round(perim_med))), axis=2)
        fg = diff >= 12
        cols = np.flatnonzero(fg.mean(axis=0) >= 0.25)
        rows = np.flatnonzero(fg.mean(axis=1) >= 0.25)
        if cols.size >= 16 and rows.size >= 16:
            x1, x2 = int(cols[0]), int(cols[-1]) + 1
            y1, y2 = int(rows[0]), int(rows[-1]) + 1
            min_mx = max(4, int(round(w * 0.045)))
            min_my = max(4, int(round(h * 0.045)))
            if (
                x1 >= min_mx
                and (w - x2) >= min_mx
                and y1 >= min_my
                and (h - y2) >= min_my
                and (x2 - x1) >= int(w * 0.35)
                and (y2 - y1) >= int(h * 0.35)
            ):
                fg_u8 = cv2.morphologyEx(fg.view(np.uint8) * 255, cv2.MORPH_CLOSE, _MORPH_5x5, iterations=1)
                return work_bgr[y1:y2, x1:x2], gray[y1:y2, x1:x2], (fg_u8[y1:y2, x1:x2] > 0)

    return work_bgr, gray, None


def _compute_aspect_ratio(roi_gray: np.ndarray, fg_mask: Optional[np.ndarray] = None) -> float:
    """
    Computes `long_edge / short_edge` of the physical card/pair.
    When `fg_mask` reveals a modest lateral stair-step slip (`1.5%..16%` of width) between two
    overlapped cards, uses median per-scanline foreground width for `short_edge` so lateral shift
    does not artificially mask feed elongation!
    """
    h, w = roi_gray.shape[:2]
    if fg_mask is not None and h >= 32 and w >= 32:
        p_mask = np.rot90(fg_mask) if w > h else fg_mask
        notch_ok, _ = _detect_silhouette_stair_step_notch(p_mask)
        if notch_ok:
            if h >= w:
                step_r = max(1, h // 32)
                sub_m = fg_mask[::step_r]
                has_fg = sub_m.any(axis=1)
                if float(np.mean(has_fg)) >= 0.85:
                    valid_m = sub_m if bool(has_fg.all()) else sub_m[has_fg]
                    left_x = np.argmax(valid_m, axis=1)
                    right_x = w - np.argmax(valid_m[:, ::-1], axis=1)
                    med_w = float(np.median(right_x - left_x))
                    if w * 0.84 <= med_w <= w * 0.985:
                        return float(h) / max(1.0, med_w)
            else:
                step_c = max(1, w // 32)
                sub_m = fg_mask[:, ::step_c]
                has_fg = sub_m.any(axis=0)
                if float(np.mean(has_fg)) >= 0.85:
                    valid_m = sub_m if bool(has_fg.all()) else sub_m[:, has_fg]
                    top_y = np.argmax(valid_m, axis=0)
                    bot_y = h - np.argmax(valid_m[::-1, :], axis=0)
                    med_h = float(np.median(bot_y - top_y))
                    if h * 0.84 <= med_h <= h * 0.985:
                        return float(w) / max(1.0, med_h)

    long_e = float(max(w, h))
    short_e = float(max(1, min(w, h)))
    return long_e / short_e


def _orient_portrait(
    roi_bgr: Optional[np.ndarray],
    roi_gray: np.ndarray,
    fg_mask: Optional[np.ndarray],
) -> tuple[Optional[np.ndarray], np.ndarray, Optional[np.ndarray]]:
    """Normalizes `(bgr, gray, mask)` so `height >= width` for single-pass vertical projection."""
    h, w = roi_gray.shape[:2]
    if w > h:
        return (
            np.rot90(roi_bgr) if roi_bgr is not None else None,
            np.rot90(roi_gray),
            np.rot90(fg_mask) if fg_mask is not None else None,
        )
    return roi_bgr, roi_gray, fg_mask


def _detect_plastic_holder_rim(roi_bgr: np.ndarray, roi_gray: np.ndarray) -> bool:
    """
    Detects a translucent/bright thick PVC outer rim typical of 3x4 toploaders / semi-rigids:
    symmetric outer plastic rail (`1.8%..12%` inset on >=3 sides) with low texture variance
    inside the plastic rail and a clean inner card boundary step.
    """
    h, w = roi_gray.shape[:2]
    if h < 48 or w < 48:
        return False

    rx = max(2, int(round(w * 0.024)))
    ry = max(2, int(round(h * 0.018)))
    mx = max(4, int(round(w * 0.12)))
    my = max(4, int(round(h * 0.12)))

    # Exclude outermost 1-2px highlight stroke when measuring uniform PVC rail body
    ix0 = min(rx, 2)
    iy0 = min(ry, 2)
    rx2 = max(ix0 + 2, rx)
    ry2 = max(iy0 + 2, ry)

    b_ch = roi_bgr[:, :, 0].astype(np.float32)
    r_ch = roi_bgr[:, :, 2].astype(np.float32)
    g_f = roi_gray.astype(np.float32)

    strips = [
        (g_f[iy0:ry2, mx : w - mx], b_ch[iy0:ry2, mx : w - mx] - r_ch[iy0:ry2, mx : w - mx]),
        (g_f[h - ry2 : h - iy0, mx : w - mx], b_ch[h - ry2 : h - iy0, mx : w - mx] - r_ch[h - ry2 : h - iy0, mx : w - mx]),
        (g_f[my : h - my, ix0:rx2], b_ch[my : h - my, ix0:rx2] - r_ch[my : h - my, ix0:rx2]),
        (g_f[my : h - my, w - rx2 : w - ix0], b_ch[my : h - my, w - rx2 : w - ix0] - r_ch[my : h - my, w - rx2 : w - ix0]),
    ]

    uniform_plastic_sides = 0
    cool_tint_sides = 0
    for gs, br_diff in strips:
        if gs.size < 12:
            continue
        med_g = float(np.median(gs))
        std_g = float(np.std(gs))
        med_br = float(np.median(br_diff))
        if 140.0 <= med_g <= 246.0 and std_g <= 18.0:
            uniform_plastic_sides += 1
            if med_br >= 3.0:
                cool_tint_sides += 1

    if uniform_plastic_sides < 3:
        return False

    gx = np.abs(cv2.Sobel(g_f, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(g_f, cv2.CV_32F, 0, 1, ksize=3))

    x_lo, x_hi = max(2, int(w * 0.018)), max(6, int(w * 0.145))
    y_lo, y_hi = max(2, int(h * 0.016)), max(6, int(h * 0.145))

    left_step = float(np.max(gx[int(h * 0.2) : int(h * 0.8), x_lo:x_hi].mean(axis=0)))
    right_step = float(np.max(gx[int(h * 0.2) : int(h * 0.8), w - x_hi : w - x_lo].mean(axis=0)))
    top_step = float(np.max(gy[y_lo:y_hi, int(w * 0.2) : int(w * 0.8)].mean(axis=1)))
    bot_step = float(np.max(gy[h - y_hi : h - y_lo, int(w * 0.2) : int(w * 0.8)].mean(axis=1)))

    step_sides = sum(1 for s in (left_step, right_step, top_step, bot_step) if s >= 18.0)
    return bool(step_sides >= 3 and (cool_tint_sides >= 2 or step_sides == 4))


def _detect_silhouette_stair_step_notch(
    p_mask: Optional[np.ndarray],
) -> tuple[bool, float]:
    """
    Vectorized `<0.1ms` detector for a lateral stair-step notch on the left or right foreground
    silhouette against the scanner platen where one overlapped card shifts laterally relative to
    the second card.
    """
    if p_mask is None:
        return False, 0.0
    h, w = p_mask.shape[:2]
    if h < 48 or w < 48:
        return False, 0.0

    has_fg = p_mask.any(axis=1)
    if float(np.mean(has_fg)) < 0.82:
        return False, 0.0

    left_idx = np.argmax(p_mask, axis=1).astype(np.float32)
    right_idx = (w - 1 - np.argmax(p_mask[:, ::-1], axis=1)).astype(np.float32)

    # Partition [6%..94%] into 16 horizontal blocks for instant vectorized step checking
    y0 = max(3, int(round(h * 0.06)))
    y1 = min(h - 3, int(round(h * 0.94)))
    usable = y1 - y0
    n_blk = 16
    blk_len = usable // n_blk
    if blk_len < 2:
        return False, 0.0
    trim_len = blk_len * n_blk

    min_step_px = max(3.5, w * 0.022)
    best_score = 0.0

    for series in (left_idx, right_idx):
        arr_b = series[y0 : y0 + trim_len].reshape(n_blk, blk_len)
        blk_med = np.median(arr_b, axis=1)
        if float(blk_med.max() - blk_med.min()) < min_step_px:
            continue
        # Check candidate split between block k (0..k-1) and (k+1..n_blk-1) for k in 2..13
        for k in range(2, n_blk - 2):
            top_v = float(np.median(blk_med[:k]))
            bot_v = float(np.median(blk_med[k + 1 :]))
            jump = abs(top_v - bot_v)
            if jump < min_step_px:
                continue
            mad_top = float(np.median(np.abs(blk_med[:k] - top_v)))
            mad_bot = float(np.median(np.abs(blk_med[k + 1 :] - bot_v)))
            if mad_top <= 2.0 and mad_bot <= 2.0:
                sc = min(1.0, jump / max(min_step_px * 1.6, 5.5))
                if sc > best_score:
                    best_score = sc

    return (best_score >= 0.55), round(best_score, 4)


def _detect_interior_card_seam_single(
    roi_bgr: Optional[np.ndarray],
    roi_gray: np.ndarray,
    fg_mask: Optional[np.ndarray],
) -> tuple[bool, float]:
    """
    Detects a straight interior full-width card-edge seam (`15%..85%` of frame) spanning
    `>= 55%` of central card width AND extending to the outer card edge (distinguishing real
    overlapped cards from internal photo boxes, stat-table bars, and toploader rims), OR a
    lateral silhouette stair-step notch.
    """
    _, p_gray, p_mask = _orient_portrait(None, roi_gray, fg_mask)
    notch_ok, notch_sc = _detect_silhouette_stair_step_notch(p_mask)
    best_seam_sc = notch_sc if notch_ok else 0.0

    h, w = p_gray.shape[:2]
    if h < 48 or w < 48:
        return (best_seam_sc >= 0.55), round(best_seam_sc, 4)

    cx1 = max(3, int(round(w * 0.08)))
    cx2 = min(w - 3, int(round(w * 0.92)))
    if cx2 <= cx1 + 16:
        return (best_seam_sc >= 0.55), round(best_seam_sc, 4)

    y_lo = max(6, int(round(h * 0.15)))
    y_hi = min(h - 6, int(round(h * 0.85)))
    if y_hi <= y_lo:
        return (best_seam_sc >= 0.55), round(best_seam_sc, 4)

    gy = np.abs(cv2.Sobel(p_gray, cv2.CV_16S, 0, 1, ksize=3))
    g = p_gray
    gy_mid = gy[:, cx1:cx2]

    # Fast 75th percentile estimate via O(N) partition on strided sample
    sample_gy = gy_mid[::4, ::4].ravel()
    if sample_gy.size > 0:
        q3_idx = (sample_gy.size * 3) // 4
        p75 = float(np.partition(sample_gy, q3_idx)[q3_idx])
    else:
        p75 = 10.0
    grad_thr = max(26.0, p75 * 2.2)

    # Pre-filter candidate rows on `gy` + outer-margin cut BEFORE computing full-frame `gx` Sobel!
    pre_span = (gy_mid[y_lo:y_hi] >= grad_thr).mean(axis=1)
    pre_cands = np.flatnonzero(pre_span >= 0.55) + y_lo
    if pre_cands.size == 0:
        return (best_seam_sc >= 0.55), round(best_seam_sc, 4)

    mx1, mx2 = max(1, int(round(w * 0.010))), max(3, int(round(w * 0.045)))
    rx1, rx2 = min(w - 3, int(round(w * 0.955))), min(w - 1, int(round(w * 0.990)))
    gy_left = gy[:, mx1:mx2].mean(axis=1)
    gy_right = gy[:, rx1:rx2].mean(axis=1)

    edge_cands = [
        int(y)
        for y in pre_cands
        if float(gy_left[max(0, int(y) - 1) : min(h, int(y) + 2)].max()) >= 20.0
        or float(gy_right[max(0, int(y) - 1) : min(h, int(y) + 2)].max()) >= 20.0
    ]
    if not edge_cands:
        return (best_seam_sc >= 0.55), round(best_seam_sc, 4)

    gx = np.abs(cv2.Sobel(p_gray, cv2.CV_16S, 1, 0, ksize=3))
    gx_mid = gx[:, cx1:cx2]

    band_h = max(3, int(round(h * 0.028)))
    for yi in edge_cands:
        sp = float(((gy_mid[yi] >= grad_thr) & (gy_mid[yi] * 4 >= gx_mid[yi] * 5)).mean())
        if sp < 0.55:
            continue
        row_gy = float(gy_mid[yi].mean())
        if row_gy < 24.0:
            continue

        cuts_left = float(gy_left[max(0, yi - 1) : min(h, yi + 2)].max()) >= 20.0
        cuts_right = float(gy_right[max(0, yi - 1) : min(h, yi + 2)].max()) >= 20.0
        if not (cuts_left or cuts_right):
            continue

        up_y1 = max(2, yi - 2 - band_h)
        up_y2 = max(up_y1 + 2, yi - 1)
        dn_y1 = min(h - 3, yi + 2)
        dn_y2 = min(h - 1, yi + 2 + band_h)

        strip_up = g[up_y1:up_y2, cx1:cx2]
        strip_dn = g[dn_y1:dn_y2, cx1:cx2]
        if strip_up.size == 0 or strip_dn.size == 0:
            continue

        std_up = float(np.median(np.std(strip_up, axis=1)))
        std_dn = float(np.median(np.std(strip_dn, axis=1)))
        min_adj_std = min(std_up, std_dn)
        step_delta = abs(float(strip_up.mean()) - float(strip_dn.mean()))
        crease_dip = min(float(strip_up.mean()), float(strip_dn.mean())) - float(g[yi, cx1:cx2].mean())

        has_border_or_crease = (min_adj_std <= 16.0 and (step_delta >= 16.0 or crease_dip >= 11.0)) or (
            crease_dip >= 16.0 and sp >= 0.65
        )
        if not has_border_or_crease:
            continue

        if cuts_left and cuts_right:
            sc = min(1.0, 0.58 + 0.32 * sp + min(0.15, row_gy / 220.0))
            if sc > best_seam_sc:
                best_seam_sc = sc
        elif sp >= 0.68:
            sc = min(0.94, 0.50 + 0.30 * sp + min(0.14, row_gy / 240.0))
            if sc > best_seam_sc:
                best_seam_sc = sc

    return (best_seam_sc >= 0.55), round(best_seam_sc, 4)


def _detect_duplicate_back_signals(
    back_bgr: Optional[np.ndarray],
    back_gray: Optional[np.ndarray],
    back_ocr_text: Optional[str] = None,
) -> tuple[list[str], list[str]]:
    """
    Detects duplicate structural markers on `back_bgr`, returning `(txt_markers, cv_markers)`:
      - `txt_markers`: explicit OCR text regex matches (2+ CMP codes, copyright blocks, stat headers, banners).
      - `cv_markers`: pure-CV `<1ms` structural band/periodicity markers.
    """
    txt_markers: list[str] = []
    cv_markers: list[str] = []

    txt = str(back_ocr_text or "").strip()
    if txt:
        # Collapse duplicate identical OCR lines (including non-consecutive repeats from header/full/footer multi-crop zooms)
        dedup_lines: list[str] = []
        seen_exact_lines: set[str] = set()
        for raw_ln in txt.splitlines():
            s_ln = raw_ln.strip()
            if not s_ln:
                continue
            n_ln = re.sub(r"\s+", " ", s_ln).upper()
            if n_ln in seen_exact_lines:
                continue
            seen_exact_lines.add(n_ln)
            dedup_lines.append(s_ln)
        clean_txt = "\n".join(dedup_lines)

        if len(_CMP_CODE_RE.findall(clean_txt)) >= 2:
            txt_markers.append("duplicate_cmp_code")

        # Count separated copyright blocks (one card's footer often contains both `© Topps` and `Officially Licensed` on the same/adjacent line)
        copyright_line_idxs = [idx for idx, ln in enumerate(dedup_lines) if _COPYRIGHT_LEGAL_RE.search(ln)]
        copyright_blocks = 0
        last_cp_idx = -99
        for cp_i in copyright_line_idxs:
            if cp_i - last_cp_idx > 1:
                copyright_blocks += 1
            last_cp_idx = cp_i
        if copyright_blocks >= 2:
            txt_markers.append("duplicate_copyright_block")

        # Count separated stat table titles vs totals rows independently so a single card's
        # top header ("MAJOR LEAGUE BATTING RECORD") + bottom totals ("MAJ. LEA. TOTALS")
        # or a Minor+Major / Regular+Postseason two-block back never triggers a false positive.
        title_line_idxs = [idx for idx, ln in enumerate(dedup_lines) if _STAT_TABLE_TITLE_RE.search(ln)]
        totals_line_idxs = [idx for idx, ln in enumerate(dedup_lines) if _STAT_TOTALS_ROW_RE.search(ln)]

        def _count_separated(idxs: list[int], min_gap: int = 2) -> int:
            cnt = 0
            prev_i = -99
            for cur_i in idxs:
                if cur_i - prev_i >= min_gap:
                    cnt += 1
                prev_i = cur_i
            return cnt

        boundary_idxs = [
            idx
            for idx, ln in enumerate(dedup_lines)
            if _CMP_CODE_RE.search(ln) or _COPYRIGHT_LEGAL_RE.search(ln) or _CARD_BANNER_LINE_RE.search(ln)
        ]
        cross_boundary_stat = any(
            min(t_i, s_i) < b_i < max(t_i, s_i)
            for t_i in title_line_idxs
            for s_i in totals_line_idxs
            for b_i in boundary_idxs
        )
        if _count_separated(title_line_idxs) >= 2 or _count_separated(totals_line_idxs) >= 2 or cross_boundary_stat:
            txt_markers.append("duplicate_stat_table_headers")
        if len(_CARD_BANNER_LINE_RE.findall(clean_txt)) >= 2:
            txt_markers.append("duplicate_nameplate_banners")

    if back_bgr is None or back_gray is None:
        return txt_markers, cv_markers

    bgr, gray, _ = _orient_portrait(back_bgr, back_gray, None)
    h, w = gray.shape[:2]
    if h < 64 or w < 64:
        return txt_markers, cv_markers

    ix1 = max(3, int(round(w * 0.08)))
    ix2 = min(w - 3, int(round(w * 0.92)))
    iw = ix2 - ix1
    if iw < 32:
        return txt_markers, cv_markers

    core_u8 = np.ascontiguousarray(gray[:, ix1:ix2])
    core_bgr = bgr[:, ix1:ix2]
    sample_l = np.sort(core_u8[::3, ::3].ravel())
    paper_luma = float(sample_l[(sample_l.size * 3) // 4]) if sample_l.size > 0 else 0.0
    if paper_luma < 90.0:
        return txt_markers, cv_markers

    # Fast 2D channel chroma range (`max(B,G,R) - min(B,G,R)`) without axis=2 loop overhead
    b_c = core_bgr[:, :, 0]
    g_c = core_bgr[:, :, 1]
    r_c = core_bgr[:, :, 2]
    chroma = np.maximum(np.maximum(b_c, g_c), r_c) - np.minimum(np.minimum(b_c, g_c), r_c)

    gx = np.abs(cv2.Sobel(core_u8, cv2.CV_16S, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(core_u8, cv2.CV_16S, 0, 1, ksize=3))
    core_g = core_u8

    luma_hi_thr = int(paper_luma - 38.0)
    luma_sat_thr = int(paper_luma - 14.0)
    dark_or_sat = (core_u8 < luma_hi_thr) | ((chroma > 45) & (core_u8 < luma_sat_thr))
    bar_row_cov = dark_or_sat.mean(axis=1)
    bar_runs = _find_runs_fast(
        bar_row_cov >= 0.56,
        min_len=max(3, int(round(h * 0.016))),
        max_len=max(10, int(round(h * 0.14))),
    )

    glyph_bin = (gx > 28) & (gx * 4 >= gy * 3)
    glyph_row_dens = glyph_bin.mean(axis=1)
    horiz_rule_row = ((gy > 22) & (gx < 20)).mean(axis=1) >= 0.48

    stat_header_bars: list[tuple[int, int, float, int]] = []
    nameplate_bars: list[tuple[int, int, float, float, bool]] = []
    min_adj_bar_gap = max(4, int(round(h * 0.055)))

    for r_idx, (y1, y2) in enumerate(bar_runs):
        bh = y2 - y1
        if y1 < int(h * 0.02) or y2 > int(h * 0.96):
            continue
        # Exclude pure thin black overlap seams (`bh <= 4px` with near-zero internal glyph strokes)
        bar_mean_l = float(core_g[y1:y2, :].mean())
        bar_glyph = float(glyph_row_dens[y1:y2].mean())
        if bh <= 4 and bar_glyph < 0.04 and bar_mean_l < 35.0:
            continue

        # Exclude multi-bar bio paragraphs where dark bars repeat closely every ~2-5% of H
        closely_packed_prev = r_idx > 0 and (y1 - bar_runs[r_idx - 1][1]) <= min_adj_bar_gap
        closely_packed_next = (r_idx + 1 < len(bar_runs)) and (bar_runs[r_idx + 1][0] - y2) <= min_adj_bar_gap
        is_bio_bar_cluster = closely_packed_prev or closely_packed_next

        grid_y1 = min(h - 2, y2 + 1)
        grid_y2 = min(h, y2 + max(12, int(round(h * 0.22))))
        below_text_runs = _find_runs_fast(
            glyph_row_dens[grid_y1:grid_y2] >= 0.07,
            min_len=2,
            max_len=max(6, int(round(h * 0.045))),
        )
        below_rules = int(np.count_nonzero(horiz_rule_row[grid_y1:grid_y2]))

        # Exclude top single-card nameplate banners (`y1 < 13% H` with tall banner height) from stat headers
        is_top_nameplate = y1 < int(round(h * 0.13)) and bh > max(5, int(round(h * 0.045)))
        if (
            not is_bio_bar_cluster
            and not is_top_nameplate
            and ((len(below_text_runs) >= 2 and below_rules >= 1) or len(below_text_runs) >= 3 or below_rules >= 3)
        ):
            if bh <= max(8, int(round(h * 0.075))):
                stat_header_bars.append((y1, y2, bar_mean_l, len(below_text_runs) + below_rules))

        if not is_bio_bar_cluster and bh >= max(4, int(round(h * 0.032))) and bar_glyph >= 0.05:
            left_div = float(gx[y1:y2, int(iw * 0.08) : int(iw * 0.30)].mean()) >= 18.0
            right_div = float(gx[y1:y2, int(iw * 0.70) : int(iw * 0.92)].mean()) >= 18.0
            nameplate_bars.append((y1, y2, float(bh), bar_mean_l, bool(left_div or right_div)))

    if len(stat_header_bars) >= 2:
        for i in range(len(stat_header_bars)):
            for j in range(i + 1, len(stat_header_bars)):
                b1 = stat_header_bars[i]
                b2 = stat_header_bars[j]
                sep = b2[0] - b1[1]
                h1 = max(1, b1[1] - b1[0])
                h2 = max(1, b2[1] - b2[0])
                h_ratio = float(max(h1, h2)) / float(min(h1, h2))
                if sep >= int(round(h * 0.20)) and h_ratio <= 1.65 and abs(b1[2] - b2[2]) <= 32.0:
                    cv_markers.append("duplicate_stat_table_headers")
                    break
            if "duplicate_stat_table_headers" in cv_markers:
                break

    if len(nameplate_bars) >= 2:
        for i in range(len(nameplate_bars)):
            for j in range(i + 1, len(nameplate_bars)):
                n1 = nameplate_bars[i]
                n2 = nameplate_bars[j]
                sep = n2[0] - n1[1]
                h_ratio = max(n1[2], n2[2]) / max(1.0, min(n1[2], n2[2]))
                l_diff = abs(n1[3] - n2[3])
                if (
                    sep >= int(round(h * 0.22))
                    and h_ratio <= 1.38
                    and l_diff <= 24.0
                    and ((n1[4] and n2[4]) or (n1[2] >= h * 0.045 and n2[2] >= h * 0.045))
                ):
                    n1_is_stat = any(abs(s[0] - n1[0]) <= 2 for s in stat_header_bars)
                    n2_is_stat = any(abs(s[0] - n2[0]) <= 2 for s in stat_header_bars)
                    if n2_is_stat and not n1_is_stat:
                        continue
                    cv_markers.append("duplicate_nameplate_banners")
                    break
            if "duplicate_nameplate_banners" in cv_markers:
                break

    gx_hi = gx > 26
    stroke_transitions = np.count_nonzero(gx_hi[:, 1:] & ~gx_hi[:, :-1], axis=1)
    fine_line_mask = (
        (stroke_transitions >= max(10, int(iw * 0.055)))
        & (glyph_row_dens >= 0.055)
        & (bar_row_cov < 0.35)
    )
    fine_runs = _find_runs_fast(
        fine_line_mask,
        min_len=2,
        max_len=max(5, int(round(h * 0.055))),
    )
    merged_legal: list[tuple[int, int]] = []
    for r0, r1 in fine_runs:
        if merged_legal and (r0 - merged_legal[-1][1]) <= 4:
            prev0, _ = merged_legal[-1]
            if (r1 - prev0) <= max(10, int(round(h * 0.085))):
                merged_legal[-1] = (prev0, r1)
                continue
        merged_legal.append((r0, r1))

    isolated_legal_blocks: list[tuple[int, int]] = []
    gap_h = max(3, int(round(h * 0.025)))
    for ly1, ly2 in merged_legal:
        above_slice = glyph_row_dens[max(0, ly1 - gap_h - 2) : max(1, ly1 - 1)]
        below_slice = glyph_row_dens[min(h - 1, ly2 + 1) : min(h, ly2 + gap_h + 2)]
        quiet_above = float(above_slice.mean()) < 0.025 if above_slice.size > 0 else True
        quiet_below = float(below_slice.mean()) < 0.025 if below_slice.size > 0 else True
        near_stat_bar_above = any(0 <= (ly1 - sb[1]) <= int(h * 0.22) for sb in stat_header_bars)
        if quiet_above and quiet_below and not near_stat_bar_above:
            isolated_legal_blocks.append((ly1, ly2))

    if len(isolated_legal_blocks) >= 2:
        interior_leg = [b for b in isolated_legal_blocks if int(h * 0.18) <= b[0] <= int(h * 0.74)]
        bottom_leg = [b for b in isolated_legal_blocks if b[1] >= int(h * 0.72)]
        for il in interior_leg:
            for bl in bottom_leg:
                if (bl[0] - il[1]) >= int(round(h * 0.22)):
                    h_i = max(1, il[1] - il[0])
                    h_b = max(1, bl[1] - bl[0])
                    if float(max(h_i, h_b)) / float(min(h_i, h_b)) <= 1.75:
                        cv_markers.append("duplicate_copyright_block")
                        break
            if "duplicate_copyright_block" in cv_markers:
                break

    return txt_markers, cv_markers


_ALLOWLIST_LOCK = threading.Lock()
_ALLOWLIST_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "size": -1, "keys": set()}


def _compute_fast_image_hash(path_obj: Any) -> str:
    """Computes a fast `<1ms` SHA-1 fingerprint over file size + first 64KB + last 16KB."""
    if not isinstance(path_obj, (str, Path)):
        return ""
    try:
        p = Path(path_obj)
        if not p.is_file():
            return ""
        st = p.stat()
        h = hashlib.sha1()
        h.update(str(st.st_size).encode("ascii"))
        with open(p, "rb") as fh:
            h.update(fh.read(65536))
            if st.st_size > 65536:
                fh.seek(max(0, st.st_size - 16384))
                h.update(fh.read(16384))
        return h.hexdigest()[:20]
    except Exception:
        return ""


def _allowlist_keys_for_entry(
    *,
    batch_name: str = "",
    front_file: str = "",
    back_file: str = "",
    source_key: str = "",
    sku: str = "",
    front_hash: str = "",
    back_hash: str = "",
) -> set[str]:
    keys: set[str] = set()
    bn = str(batch_name or "").strip().lower()
    if bn.endswith("_restored"):
        bn_base = bn[: -len("_restored")]
    else:
        bn_base = bn
    for fn in (front_file, back_file, source_key):
        s_fn = Path(str(fn or "")).name.strip().lower()
        if not s_fn:
            continue
        keys.add(f"file:{s_fn}")
        stem = Path(s_fn).stem.lower()
        if stem:
            keys.add(f"stem:{stem}")
        if bn:
            keys.add(f"bf:{bn}::{s_fn}")
            keys.add(f"bs:{bn}::{stem}")
        if bn_base and bn_base != bn:
            keys.add(f"bf:{bn_base}::{s_fn}")
            keys.add(f"bs:{bn_base}::{stem}")
    sk = str(sku or "").strip().lower()
    if sk:
        keys.add(f"sku:{sk}")
    for hv in (front_hash, back_hash):
        hs = str(hv or "").strip().lower()
        if hs:
            keys.add(f"hash:{hs}")
    return keys


def _load_multifeed_allowlist_keys() -> set[str]:
    try:
        al_path = _cfg.get_live_multifeed_allowlist_path()
    except Exception:
        return set()
    try:
        st = al_path.stat()
        mtime_ns, size = int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        with _ALLOWLIST_LOCK:
            _ALLOWLIST_CACHE.update({"path": str(al_path), "mtime_ns": -1, "size": -1, "keys": set()})
        return set()

    with _ALLOWLIST_LOCK:
        if (
            _ALLOWLIST_CACHE["path"] == str(al_path)
            and _ALLOWLIST_CACHE["mtime_ns"] == mtime_ns
            and _ALLOWLIST_CACHE["size"] == size
        ):
            return set(_ALLOWLIST_CACHE["keys"])

    keys: set[str] = set()
    try:
        raw = json.loads(al_path.read_text(encoding="utf-8-sig"))
        entries = raw.get("entries") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        for ent in entries or []:
            if not isinstance(ent, dict):
                continue
            keys.update(
                _allowlist_keys_for_entry(
                    batch_name=str(ent.get("batch_name") or ""),
                    front_file=str(ent.get("front_file") or ""),
                    back_file=str(ent.get("back_file") or ""),
                    source_key=str(ent.get("source_key") or ""),
                    sku=str(ent.get("sku") or ""),
                    front_hash=str(ent.get("front_hash") or ""),
                    back_hash=str(ent.get("back_hash") or ""),
                )
            )
    except Exception:
        keys = set()

    with _ALLOWLIST_LOCK:
        _ALLOWLIST_CACHE.update({"path": str(al_path), "mtime_ns": mtime_ns, "size": size, "keys": keys})
    return set(keys)


def add_multifeed_allowlist_entries(
    entries: Sequence[dict[str, Any]],
    *,
    reason: str = "user_restored",
) -> int:
    """Persists restored/ignored multifeed entries into `<CARDS_BASE_DIR>/Cache/Inventory/multifeed_ignore_allowlist.json`."""
    if not entries:
        return 0
    try:
        al_path = _cfg.get_live_multifeed_allowlist_path()
    except Exception:
        return 0
    al_path.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    with _ALLOWLIST_LOCK:
        existing_entries: list[dict[str, Any]] = []
        if al_path.is_file():
            try:
                raw = json.loads(al_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
                    existing_entries = [e for e in raw["entries"] if isinstance(e, dict)]
                elif isinstance(raw, list):
                    existing_entries = [e for e in raw if isinstance(e, dict)]
            except Exception:
                existing_entries = []

        seen_sigs = {
            (
                str(e.get("batch_name") or "").strip().lower(),
                Path(str(e.get("front_file") or "")).name.lower(),
                Path(str(e.get("back_file") or "")).name.lower(),
                str(e.get("sku") or "").strip().lower(),
            )
            for e in existing_entries
        }
        now_s = datetime.now().isoformat(timespec="seconds")
        for ent in entries:
            if not isinstance(ent, dict):
                continue
            bn = str(ent.get("batch_name") or "").strip()
            f_raw = ent.get("front_path") or ent.get("front_file") or ""
            b_raw = ent.get("back_path") or ent.get("back_file") or ""
            f_name = Path(str(f_raw)).name.strip() if str(f_raw or "").strip() else ""
            b_name = Path(str(b_raw)).name.strip() if str(b_raw or "").strip() else ""
            sk = str(ent.get("sku") or "").strip()
            s_key = str(ent.get("source_key") or f_name).strip()
            if not (f_name or b_name or s_key or sk):
                continue
            f_hash = str(ent.get("front_hash") or "").strip() or _compute_fast_image_hash(f_raw)
            b_hash = str(ent.get("back_hash") or "").strip() or _compute_fast_image_hash(b_raw)
            sig = (bn.lower(), f_name.lower(), b_name.lower(), sk.lower())
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            existing_entries.append(
                {
                    "batch_name": bn,
                    "front_file": f_name,
                    "back_file": b_name,
                    "source_key": s_key,
                    "sku": sk,
                    "front_hash": f_hash,
                    "back_hash": b_hash,
                    "reason": str(ent.get("reason") or reason),
                    "added_at": now_s,
                }
            )
            added += 1

        if added > 0:
            payload = {"schema_version": 1, "entries": existing_entries}
            tmp_p = al_path.with_suffix(".json.tmp")
            tmp_p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(str(tmp_p), str(al_path))
            _ALLOWLIST_CACHE["mtime_ns"] = -1
    return added


def is_multifeed_allowlisted(
    *,
    batch_name: str = "",
    front_path: Any = None,
    back_path: Any = None,
    source_key: str = "",
    sku: str = "",
) -> bool:
    """Returns True if the card pair matches the global `multifeed_ignore_allowlist.json` or `.multifeed_whitelist.json`."""
    if _is_whitelisted_restored_pair(front_path, back_path):
        return True
    keys = _load_multifeed_allowlist_keys()
    if not keys:
        return False
    f_str = str(front_path) if isinstance(front_path, (str, Path)) else ""
    b_str = str(back_path) if isinstance(back_path, (str, Path)) else ""
    f_hash = _compute_fast_image_hash(front_path)
    b_hash = _compute_fast_image_hash(back_path)
    cand_keys = _allowlist_keys_for_entry(
        batch_name=batch_name,
        front_file=f_str,
        back_file=b_str,
        source_key=source_key,
        sku=sku,
        front_hash=f_hash,
        back_hash=b_hash,
    )
    if batch_name:
        bn = str(batch_name).strip().lower()
        bn_base = bn[: -len("_restored")] if bn.endswith("_restored") else bn
        scoped = {k for k in cand_keys if k.startswith(("bf:", "bs:", "sku:", "hash:"))}
        if scoped & keys:
            return True
        # Also allow matching bare filename/stem when no batch was recorded on older entries
        if (cand_keys & keys) and any(k.startswith(("file:", "stem:")) for k in (cand_keys & keys)):
            return True
        if bn_base != bn and ({f"bf:{bn_base}::{Path(f_str).name.lower()}"} & keys):
            return True
        return False
    return bool(cand_keys & keys)


def _is_whitelisted_restored_pair(front_obj: Any, back_obj: Any = None) -> bool:
    """Returns True if either file resides in a folder whose `.multifeed_whitelist.json` includes it."""
    for p_obj in (front_obj, back_obj):
        if not isinstance(p_obj, (str, Path)):
            continue
        p = Path(p_obj)
        wl_p = p.parent / ".multifeed_whitelist.json"
        if not wl_p.is_file():
            continue
        try:
            raw_wl = json.loads(wl_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_wl, list) and p.name.lower() in {str(x).strip().lower() for x in raw_wl if str(x or "").strip()}:
                return True
        except Exception:
            continue
    return False


def add_files_to_multifeed_whitelist(folder_dir: Path | str, filenames: Sequence[str]) -> None:
    """Persists restored false-positive scan filenames in `<folder_dir>/.multifeed_whitelist.json`."""
    d = Path(folder_dir)
    d.mkdir(parents=True, exist_ok=True)
    wl_p = d / ".multifeed_whitelist.json"
    existing: set[str] = set()
    if wl_p.is_file():
        try:
            raw = json.loads(wl_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, list):
                existing.update(str(x).strip() for x in raw if str(x or "").strip())
        except Exception:
            pass
    for fn in filenames or ():
        s = Path(str(fn or "")).name.strip()
        if s:
            existing.add(s)
    tmp_p = wl_p.with_suffix(".json.tmp")
    tmp_p.write_text(json.dumps(sorted(existing), indent=2), encoding="utf-8")
    os.replace(str(tmp_p), str(wl_p))


def detect_multifeed_pair(
    front_bgr: Any,
    back_bgr: Any = None,
    batch_holder_hint: Optional[str] = None,
    *,
    back_ocr_text: Optional[str] = None,
    back_text: Optional[str] = None,
    source_paths: Optional[Sequence[Any]] = None,
    source_key: str = "",
    batch_name: str = "",
    sku: str = "",
    ignore_multifeed: bool = False,
) -> dict[str, Any]:
    """
    Fast (`<2.5ms` CPU from hi-res JPEGs on disk) multi-signal pre-SKU multifeed detector.
    """
    t0 = time.perf_counter()

    sp_f = source_paths[0] if (source_paths and len(source_paths) > 0) else front_bgr
    sp_b = source_paths[1] if (source_paths and len(source_paths) > 1) else back_bgr
    if ignore_multifeed or is_multifeed_allowlisted(
        batch_name=batch_name,
        front_path=sp_f,
        back_path=sp_b,
        source_key=source_key,
        sku=sku,
    ):
        return {
            "is_multifeed": False,
            "confidence": 0.0,
            "signals": [],
            "front_aspect": 1.4,
            "back_aspect": 1.4,
            "aspect_diff": 0.0,
            "seam_detected": False,
            "seam_score": 0.0,
            "duplicate_back_markers": [],
            "reason": "user_restored_whitelist",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    eff_back_text_raw = back_ocr_text if back_ocr_text is not None else back_text
    eff_back_text = str(eff_back_text_raw or "").strip()
    hint_low = str(batch_holder_hint or "").strip().lower()
    f_is_path = isinstance(front_bgr, (str, Path))
    b_is_path = isinstance(back_bgr, (str, Path))
    if not hint_low:
        f_stem_up = Path(front_bgr).name.upper() if f_is_path else ""
        b_stem_up = Path(back_bgr).name.upper() if b_is_path else ""
        if f_stem_up.startswith(("TL_", "SR_")) or b_stem_up.startswith(("TL_", "SR_")):
            hint_low = "toploader"
        elif f_stem_up.startswith("PS_") or b_stem_up.startswith("PS_"):
            hint_low = "penny_sleeve"
    is_rigid_hint = any(tok in hint_low for tok in _RIGID_HOLDER_TOKENS)
    is_soft_hint = any(tok in hint_low for tok in ("penny", "sleeve", "ps", "raw", "flatbed"))
    f_buf: Optional[bytes] = None
    b_buf: Optional[bytes] = None

    # ------------------------------------------------------------------
    # Fast Single-Read Grayscale DCT Screening Path for On-Disk Scan Pairs
    # ------------------------------------------------------------------
    if (f_is_path or front_bgr is None) and (b_is_path or back_bgr is None) and not eff_back_text:
        f_buf = _read_file_bytes_once(front_bgr) if f_is_path else None
        b_buf = _read_file_bytes_once(back_bgr) if b_is_path else None
        if f_buf is None and b_buf is None:
            return {
                "is_multifeed": False,
                "confidence": 0.0,
                "signals": [],
                "front_aspect": 1.4,
                "back_aspect": 1.4,
                "aspect_diff": 0.0,
                "seam_detected": False,
                "seam_score": 0.0,
                "duplicate_back_markers": [],
                "reason": "unreadable_input",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

        fg_work = _decode_bytes_to_work_gray(f_buf, max_dim=MAX_WORK_DIM) if f_buf is not None else None
        bg_work = _decode_bytes_to_work_gray(b_buf, max_dim=MAX_WORK_DIM) if b_buf is not None else None
        if fg_work is None:
            fg_work = bg_work

        if fg_work is not None:
            fg_roi, fg_mask, f_need_color = _extract_foreground_roi_gray(fg_work)
            if bg_work is not None:
                bg_roi, bg_mask, b_need_color = _extract_foreground_roi_gray(bg_work)
            else:
                bg_roi, bg_mask, b_need_color = None, None, False

            if not (f_need_color or b_need_color):
                f_asp = _compute_aspect_ratio(fg_roi, fg_mask)
                b_asp = _compute_aspect_ratio(bg_roi, bg_mask) if bg_roi is not None else f_asp
                a_diff = abs(f_asp - b_asp)
                min_a = min(f_asp, b_asp)
                max_a = max(f_asp, b_asp)
                need_rim_check = (not is_rigid_hint) and (not is_soft_hint) and (1.26 <= min_a <= 1.36)
                comp_lim = 1.25 if is_rigid_hint else 1.34
                mini_ok = ("mini" in hint_low) or (
                    1.70 <= f_asp <= 1.92 and 1.70 <= b_asp <= 1.92 and a_diff <= 0.06
                )
                g_susp = (
                    (min_a < 1.22)
                    or (f_asp < comp_lim)
                    or (b_asp < comp_lim)
                    or (a_diff > 0.06)
                    or (max_a > 1.50 and not mini_ok)
                    or (max_a > 1.96)
                )
                if not need_rim_check and not g_susp:
                    f_seam_q, f_sc_q = _detect_interior_card_seam_single(None, fg_roi, fg_mask)
                    if f_seam_q or f_sc_q >= 0.30:
                        b_seam_q, b_sc_q = False, 0.0
                    elif bg_roi is not None:
                        b_seam_q, b_sc_q = _detect_interior_card_seam_single(None, bg_roi, bg_mask)
                    else:
                        b_seam_q, b_sc_q = False, 0.0
                    seam_q = bool(f_seam_q or b_seam_q)
                    sc_q = max(f_sc_q, b_sc_q)
                    if not seam_q and sc_q < 0.30:
                        return {
                            "is_multifeed": False,
                            "confidence": 0.0,
                            "signals": [],
                            "front_aspect": round(float(f_asp), 4),
                            "back_aspect": round(float(b_asp), 4),
                            "aspect_diff": round(float(a_diff), 4),
                            "seam_detected": False,
                            "seam_score": round(float(sc_q), 4),
                            "duplicate_back_markers": [],
                            "reason": "single_card_ok",
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                        }

    # ------------------------------------------------------------------
    # Full 3-Channel BGR Evaluation (reuses in-RAM `f_buf` / `b_buf` when read!)
    # ------------------------------------------------------------------
    if f_buf is not None:
        f_work = _decode_bytes_to_work_bgr(f_buf, max_dim=MAX_WORK_DIM)
    else:
        f_work = _to_fast_work_bgr(front_bgr, max_dim=MAX_WORK_DIM)

    if b_buf is not None:
        b_work = _decode_bytes_to_work_bgr(b_buf, max_dim=MAX_WORK_DIM)
    else:
        b_work = _to_fast_work_bgr(back_bgr, max_dim=MAX_WORK_DIM) if back_bgr is not None else None

    if f_work is None and b_work is None:
        return {
            "is_multifeed": False,
            "confidence": 0.0,
            "signals": [],
            "front_aspect": 1.4,
            "back_aspect": 1.4,
            "aspect_diff": 0.0,
            "seam_detected": False,
            "seam_score": 0.0,
            "duplicate_back_markers": [],
            "reason": "unreadable_input",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    if f_work is None:
        f_work = b_work
    assert f_work is not None

    f_roi, f_gray, f_mask = _extract_foreground_roi(f_work)
    if b_work is not None:
        b_roi, b_gray, b_mask = _extract_foreground_roi(b_work)
    else:
        b_roi, b_gray, b_mask = None, None, None

    front_aspect = _compute_aspect_ratio(f_gray, f_mask)
    back_aspect = _compute_aspect_ratio(b_gray, b_mask) if b_gray is not None else front_aspect
    aspect_diff = abs(front_aspect - back_aspect)

    signals: list[str] = []
    reasons: list[str] = []
    confidence = 0.0

    # ------------------------------------------------------------------
    # Signal 1: Extreme Feed Geometry (`long_edge / short_edge < 1.22`)
    # ------------------------------------------------------------------
    min_aspect = min(front_aspect, back_aspect)
    if min_aspect < 1.22:
        signals.append("extreme_feed_geometry")
        reasons.append(f"Extreme near-square feed overlap (aspect={min_aspect:.3f} < 1.22)")
        confidence = max(confidence, round(min(0.99, 0.88 + (1.22 - min_aspect) * 0.8), 4))

    # ------------------------------------------------------------------
    # Signal 2: Moderate Feed Elongation / Mismatch + Interior Card Seam
    # ------------------------------------------------------------------
    plastic_rim = False
    if not is_rigid_hint and not is_soft_hint and (1.26 <= min_aspect <= 1.36):
        plastic_rim = _detect_plastic_holder_rim(f_roi, f_gray) or (
            _detect_plastic_holder_rim(b_roi, b_gray) if (b_roi is not None and b_gray is not None) else False
        )

    compressed_limit = 1.25 if (is_rigid_hint or plastic_rim) else 1.34
    is_compressed = (front_aspect < compressed_limit) or (back_aspect < compressed_limit)
    is_mismatch = aspect_diff > 0.06

    is_mini_pair = (
        ("mini" in hint_low)
        or (1.70 <= front_aspect <= 1.92 and 1.70 <= back_aspect <= 1.92 and aspect_diff <= 0.06)
    )
    max_aspect = max(front_aspect, back_aspect)
    is_elongated_non_mini = (max_aspect > 1.50 and not is_mini_pair) or (max_aspect > 1.96)

    seam_evaluated = False
    seam_detected = False
    seam_score = 0.0
    geom_suspect = bool(is_compressed or is_mismatch or is_elongated_non_mini or min_aspect < 1.22)
    if geom_suspect:
        seam_evaluated = True
        f_seam, f_sc = _detect_interior_card_seam_single(f_roi, f_gray, f_mask)
        if f_seam and f_sc >= 0.72:
            b_seam, b_sc = False, 0.0
        elif b_roi is not None and b_gray is not None:
            b_seam, b_sc = _detect_interior_card_seam_single(b_roi, b_gray, b_mask)
        else:
            b_seam, b_sc = False, 0.0
        seam_detected = bool(f_seam or b_seam)
        seam_score = max(f_sc, b_sc)

    if seam_detected and (is_compressed or is_mismatch or is_elongated_non_mini):
        if is_mismatch:
            signals.append("aspect_mismatch_with_seam")
            reasons.append(
                f"Front/back aspect mismatch ({front_aspect:.3f} vs {back_aspect:.3f}, diff={aspect_diff:.3f}) + interior card seam (score={seam_score:.2f})"
            )
        elif is_compressed:
            signals.append("moderate_feed_elongation_with_seam")
            reasons.append(
                f"Compressed feed aspect ({min_aspect:.3f} < {compressed_limit:.2f}) + interior card seam (score={seam_score:.2f})"
            )
        else:
            signals.append("portrait_feed_elongation_with_seam")
            reasons.append(
                f"Elongated feed aspect ({max_aspect:.3f} > 1.50) + interior card seam (score={seam_score:.2f})"
            )
        confidence = max(confidence, round(min(0.98, 0.72 + 0.24 * seam_score), 4))

    # ------------------------------------------------------------------
    # Signal 3: Back Duplicate Structural Signals
    # ------------------------------------------------------------------
    # Short-circuit: when `not geom_suspect and not eff_back_text`, evaluate fast `<0.15ms`
    # interior card-edge seam FIRST and ONLY run `_detect_duplicate_back_signals` if
    # `seam_detected or seam_score >= 0.30` (100% mathematically equivalent, saves ~0.95ms/pair).
    txt_markers: list[str] = []
    cv_markers: list[str] = []
    if eff_back_text:
        txt_markers, cv_markers = _detect_duplicate_back_signals(
            b_roi if b_roi is not None else f_roi,
            b_gray if b_gray is not None else f_gray,
            back_ocr_text=eff_back_text,
        )
        if cv_markers and not geom_suspect and not txt_markers:
            if not seam_evaluated:
                seam_evaluated = True
                f_seam, f_sc = _detect_interior_card_seam_single(f_roi, f_gray, f_mask)
                if f_seam or f_sc >= 0.30:
                    b_seam, b_sc = False, 0.0
                elif b_roi is not None and b_gray is not None:
                    b_seam, b_sc = _detect_interior_card_seam_single(b_roi, b_gray, b_mask)
                else:
                    b_seam, b_sc = False, 0.0
                seam_detected = bool(f_seam or b_seam)
                seam_score = max(f_sc, b_sc)
            if not seam_detected and seam_score < 0.30:
                cv_markers = []
    elif b_roi is not None or f_roi is not None:
        if not geom_suspect:
            if not seam_evaluated:
                seam_evaluated = True
                f_seam, f_sc = _detect_interior_card_seam_single(f_roi, f_gray, f_mask)
                if f_seam or f_sc >= 0.30:
                    b_seam, b_sc = False, 0.0
                elif b_roi is not None and b_gray is not None:
                    b_seam, b_sc = _detect_interior_card_seam_single(b_roi, b_gray, b_mask)
                else:
                    b_seam, b_sc = False, 0.0
                seam_detected = bool(f_seam or b_seam)
                seam_score = max(f_sc, b_sc)
            if seam_detected or seam_score >= 0.30:
                _, cv_markers = _detect_duplicate_back_signals(
                    b_roi if b_roi is not None else f_roi,
                    b_gray if b_gray is not None else f_gray,
                    back_ocr_text=None,
                )
        elif b_roi is not None and (seam_detected or seam_score >= 0.30):
            _, cv_markers = _detect_duplicate_back_signals(b_roi, b_gray, back_ocr_text=None)

    # ------------------------------------------------------------------
    # Translucent Sleeve / Toploader Outer-Lip Guard (`PS_*` / `TL_*` / `SR_*`):
    # When an oversized clear penny sleeve or carrier pouch inflates the outer dark-platen
    # silhouette (`aspect < 1.22` or asymmetric glare `aspect_diff > 0.06`), verify whether
    # `locate_inner_card_in_toploader` cleanly isolates a single opaque card (`1.31..1.49`)
    # with zero interior card seam inside the stripped card body.
    # ------------------------------------------------------------------
    if (signals or cv_markers) and not txt_markers:
        try:
            from Core.parallel_inference import locate_inner_card_in_toploader

            f_hint_s = str(front_bgr) if f_is_path else hint_low
            b_hint_s = str(back_bgr) if b_is_path else hint_low
            f_rgb_w = cv2.cvtColor(f_work, cv2.COLOR_BGR2RGB)
            tl_f = locate_inner_card_in_toploader(f_rgb_w, holder_type="auto", source_hint=f_hint_s)
            tl_b = None
            if b_work is not None:
                b_rgb_w = cv2.cvtColor(b_work, cv2.COLOR_BGR2RGB)
                tl_b = locate_inner_card_in_toploader(b_rgb_w, holder_type="auto", source_hint=b_hint_s)

            def _is_genuine_translucent_outer_band(work_img: np.ndarray, tl_d: dict[str, Any]) -> bool:
                """
                True only when `locate_inner_card_in_toploader` stripped a real sleeve/toploader AND the stripped
                inner box sits on a genuine physical card edge (strong gradient along all 4 inner boundaries).
                Cropping a `~1.40` box out of a uniform opaque overlapped body yields ~0 boundary gradient.
                """
                if not bool(tl_d.get("holder_stripped") and (tl_d.get("is_penny_sleeve") or tl_d.get("is_toploader"))):
                    return False
                wh, ww = work_img.shape[:2]
                ix1, iy1, ix2, iy2 = [int(v) for v in tl_d["box_px"]]
                ix1, iy1 = max(0, ix1), max(0, iy1)
                ix2, iy2 = min(ww, ix2), min(wh, iy2)
                if ix2 - ix1 < 24 or iy2 - iy1 < 24:
                    return False
                g_f = cv2.cvtColor(work_img, cv2.COLOR_BGR2GRAY).astype(np.float32)
                gx_e = np.abs(cv2.Sobel(g_f, cv2.CV_32F, 1, 0, ksize=3))
                gy_e = np.abs(cv2.Sobel(g_f, cv2.CV_32F, 0, 1, ksize=3))
                ys_c = slice(iy1 + (iy2 - iy1) // 5, iy2 - (iy2 - iy1) // 5)
                xs_c = slice(ix1 + (ix2 - ix1) // 5, ix2 - (ix2 - ix1) // 5)
                side_vals = []
                for arr_e, sl in (
                    (gx_e, (ys_c, slice(max(0, ix1 - 2), min(ww, ix1 + 3)))),
                    (gx_e, (ys_c, slice(max(0, ix2 - 3), min(ww, ix2 + 2)))),
                    (gy_e, (slice(max(0, iy1 - 2), min(wh, iy1 + 3)), xs_c)),
                    (gy_e, (slice(max(0, iy2 - 3), min(wh, iy2 + 2)), xs_c)),
                ):
                    seg = arr_e[sl]
                    side_vals.append(float(seg.mean()) if seg.size else 0.0)
                strong_sides = sum(1 for v in side_vals if v >= 18.0)
                return bool(float(np.mean(side_vals)) >= 30.0 and strong_sides >= 3)

            f_stripped = _is_genuine_translucent_outer_band(f_work, tl_f)
            b_stripped = _is_genuine_translucent_outer_band(b_work, tl_b) if (tl_b is not None and b_work is not None) else False
            if f_stripped or b_stripped:
                fx1, fy1, fx2, fy2 = tl_f["box_px"]
                f_in_bgr = f_work[max(0, fy1) : min(f_work.shape[0], fy2), max(0, fx1) : min(f_work.shape[1], fx2)]
                f_in_gray = cv2.cvtColor(f_in_bgr, cv2.COLOR_BGR2GRAY) if f_in_bgr.size > 0 else f_gray
                f_in_asp = float(tl_f.get("aspect_ratio") or _compute_aspect_ratio(f_in_gray, None))
                if tl_b is not None and b_work is not None:
                    bx1, by1, bx2, by2 = tl_b["box_px"]
                    b_in_bgr = b_work[max(0, by1) : min(b_work.shape[0], by2), max(0, bx1) : min(b_work.shape[1], bx2)]
                    b_in_gray = cv2.cvtColor(b_in_bgr, cv2.COLOR_BGR2GRAY) if b_in_bgr.size > 0 else f_in_gray
                    b_in_asp = float(tl_b.get("aspect_ratio") or _compute_aspect_ratio(b_in_gray, None))
                else:
                    b_in_bgr = None
                    b_in_gray = None
                    b_in_asp = f_in_asp

                if 1.31 <= f_in_asp <= 1.49 and 1.31 <= b_in_asp <= 1.49 and abs(f_in_asp - b_in_asp) <= 0.06:
                    f_in_seam, f_in_sc = _detect_interior_card_seam_single(f_in_bgr, f_in_gray, None)
                    b_in_seam, b_in_sc = (
                        _detect_interior_card_seam_single(b_in_bgr, b_in_gray, None)
                        if (b_in_bgr is not None and b_in_gray is not None)
                        else (False, 0.0)
                    )
                    if not f_in_seam and not b_in_seam:
                        signals = []
                        reasons = []
                        cv_markers = []
                        confidence = 0.0
                        front_aspect = f_in_asp
                        back_aspect = b_in_asp
                        aspect_diff = abs(f_in_asp - b_in_asp)
                        seam_detected = False
                        seam_score = max(f_in_sc, b_in_sc)
        except Exception:
            pass

    dup_markers: list[str] = []
    for m_k in txt_markers + cv_markers:
        if m_k not in dup_markers:
            dup_markers.append(m_k)

    # Suppress `duplicate_stat_table_headers` when it is the ONLY marker and physical
    # card geometry + interior seam detection show a clean single card.
    if (
        dup_markers == ["duplicate_stat_table_headers"]
        and not geom_suspect
        and not seam_detected
        and seam_score < 0.30
    ):
        dup_markers = []

    if dup_markers:
        signals.append("duplicate_back_structure")
        reasons.append(f"Duplicate back structural markers ({', '.join(dup_markers)})")
        confidence = max(confidence, round(min(0.99, 0.85 + 0.06 * len(dup_markers)), 4))

    is_multifeed = bool(len(signals) > 0)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "is_multifeed": is_multifeed,
        "confidence": round(float(confidence), 4) if is_multifeed else 0.0,
        "signals": signals,
        "front_aspect": round(float(front_aspect), 4),
        "back_aspect": round(float(back_aspect), 4),
        "aspect_diff": round(float(aspect_diff), 4),
        "seam_detected": bool(seam_detected),
        "seam_score": round(float(seam_score), 4),
        "duplicate_back_markers": dup_markers,
        "reason": "; ".join(reasons) if reasons else "single_card_ok",
        "elapsed_ms": elapsed_ms,
    }


def _clear_readonly(path: Path) -> None:
    try:
        if path.exists():
            path.chmod(getattr(stat, "S_IWRITE", 0o200))
    except Exception:
        pass


def quarantine_or_delete_multifeed_files(
    raw_paths: Sequence[Path | str],
    batch_name: str,
    *,
    permanent_delete: bool = False,
    quarantine_root: Optional[Path | str] = None,
    reason: str = "",
    signals: Optional[Sequence[str]] = None,
    confidence: float = 0.0,
    source_key: str = "",
    quarantined_at: str = "",
) -> dict[str, Any]:
    """
    Moves raw multifeed scan files into `<quarantine_root or (BATCHES_DIR / "_Quarantine_Multifeeds")>/<batch_name>/`
    using collision-safe filenames, or permanently deletes them when `permanent_delete=True`.
    Also records structured metadata in `<q_dir>/_quarantine_manifest.json` for review/restore/delete.
    """
    q_base = Path(quarantine_root) if quarantine_root is not None else (_resolve_batches_dir() / "_Quarantine_Multifeeds")
    safe_b = _safe_batch_folder_segment(batch_name)
    q_dir = q_base / safe_b

    seen: set[str] = set()
    quarantined_files: list[str] = []
    deleted_files: list[str] = []
    errors: list[str] = []

    for raw_p in raw_paths or ():
        if raw_p is None or not str(raw_p).strip():
            continue
        src = Path(raw_p)
        try:
            key = str(src.resolve()).lower()
        except Exception:
            key = str(src).lower()
        if key in seen:
            continue
        seen.add(key)

        if not src.exists() or not src.is_file():
            continue

        if permanent_delete:
            try:
                _clear_readonly(src)
                src.unlink()
                deleted_files.append(str(src))
            except Exception as exc:
                errors.append(f"{src.name}: {exc}")
        else:
            try:
                q_dir.mkdir(parents=True, exist_ok=True)
                dst = q_dir / src.name
                if dst.exists():
                    idx = 1
                    while True:
                        cand = q_dir / f"{src.stem}_{idx}{src.suffix}"
                        if not cand.exists():
                            dst = cand
                            break
                        idx += 1
                    if dst.exists():
                        dst = q_dir / f"{src.stem}_{uuid.uuid4().hex[:6]}{src.suffix}"
                _clear_readonly(src)
                shutil.move(str(src), str(dst))
                quarantined_files.append(str(dst))
            except Exception as exc:
                errors.append(f"{src.name}: {exc}")

    quarantine_id = ""
    if not permanent_delete and quarantined_files:
        try:
            f_name = Path(quarantined_files[0]).name
            b_name_f = Path(quarantined_files[1]).name if len(quarantined_files) >= 2 else ""
            quarantine_id = f"{safe_b}::{f_name}"
            q_ts = str(quarantined_at or "").strip() or datetime.now().isoformat(timespec="seconds")
            sig_list = [str(s) for s in (signals or []) if str(s or "").strip()]
            man_p = q_base / f".{safe_b}_quarantine_manifest.json"
            existing_items: list[dict[str, Any]] = []
            if man_p.is_file():
                try:
                    raw_m = json.loads(man_p.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_m, list):
                        existing_items = [x for x in raw_m if isinstance(x, dict) and x.get("id") != quarantine_id]
                except Exception:
                    existing_items = []
            existing_items.append(
                {
                    "id": quarantine_id,
                    "batch_name": str(batch_name or safe_b),
                    "front_file": f_name,
                    "back_file": b_name_f,
                    "source_key": str(source_key or f_name),
                    "reason": str(reason or (", ".join(sig_list) if sig_list else "multifeed_detected")),
                    "signals": sig_list,
                    "confidence": round(float(confidence or 0.0), 4),
                    "quarantined_at": q_ts,
                }
            )
            tmp_m = man_p.with_suffix(".json.tmp")
            tmp_m.write_text(json.dumps(existing_items, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(str(tmp_m), str(man_p))
        except Exception:
            pass

    return {
        "ok": len(errors) == 0,
        "success": len(errors) == 0,
        "id": quarantine_id,
        "batch_name": str(batch_name or ""),
        "permanent_delete": bool(permanent_delete),
        "quarantine_dir": "" if permanent_delete else str(q_dir),
        "quarantined_files": deleted_files if permanent_delete else quarantined_files,
        "deleted_files": deleted_files,
        "errors": errors,
    }


__all__ = [
    "MAX_WORK_DIM",
    "_peek_image_dimensions",
    "_select_reduced_imread_flag",
    "_to_fast_work_bgr",
    "_to_fast_work_gray",
    "add_files_to_multifeed_whitelist",
    "add_multifeed_allowlist_entries",
    "detect_multifeed_pair",
    "is_multifeed_allowlisted",
    "quarantine_or_delete_multifeed_files",
]
