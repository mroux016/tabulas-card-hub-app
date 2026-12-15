from __future__ import annotations
# ==============================================================================
# Core/fast_ingest_prep.py - STAGE-1 FAST ID IN-RAM COARSE CROP, DOWNSCALED OCR,
# LEGACY NON-_F/_B AUTO-SWAP HEURISTIC & LIGHTWEIGHT WEBP PREVIEW GENERATOR
# ==============================================================================
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any, Callable, Optional

import cv2
import numpy as np
from PIL import Image

from Core.config import atomic_write_bytes, norm
from Core.database import normalize_set_name

__version__ = "0.28.0-stage1"
__last_updated__ = "2026-12-03"

OCR_MAX_LONG_EDGE = 1024
DINO_MAX_LONG_EDGE = 518
PREVIEW_MAX_LONG_EDGE = 800

_CMP_OCR_FUZZY_RE = re.compile(r"\bCMP[\s\-:]*([0-9OIlS]{5,10})\b", re.IGNORECASE)
_STAT_ROW_NUM_RE = re.compile(r"(?:^|\s)(?:\.\d{3}|\d{1,4}(?:\.\d{1,2})?)(?=\s|$)")

_BACK_LEGAL_KEYWORDS = (
    "MLBPA",
    "MLBPLAYERS",
    "NBPA",
    "NBAPROPERTIES",
    "NFLPA",
    "NHLPA",
    "OFFICIALLYLICENSED",
    "THETOPPSCOMPANY",
    "TOPPSCOMPANY",
    "PANINIAMERICA",
    "UPPERDECK",
    "ALLRIGHTSRESERVED",
    "COPYRIGHT",
    "TRADEMARK",
    "PRINTEDIN",
    "DISTRIBUTEDBY",
    "WWWTOPPSCOM",
    "FIAFORMULAONE",
)

_BACK_STAT_BIO_KEYWORDS = (
    "BATTINGRECORD",
    "PITCHINGRECORD",
    "MAJORLEAGUE",
    "MINORLEAGUE",
    "CAREERTOTALS",
    "MLBATTING",
    "MLPITCHING",
    "DRAFTED",
    "ACQUIRED",
    "BORN",
    "BATS",
    "THROWS",
    "HEIGHT",
    "WEIGHT",
    "TOUCHDOWNS",
    "RUSHINGYARDS",
    "PASSINGYARDS",
    "REBOUNDS",
    "ASSISTS",
    "FIELDGOAL",
)


@dataclass
class FastIngestPrepResult:
    """In-RAM Stage-1 Fast ID preprocessing output on downscaled working copies."""
    front_upright_img: Image.Image
    back_upright_img: Image.Image
    front_box_px: tuple[int, int, int, int]
    back_box_px: tuple[int, int, int, int]
    front_id_crop_img: Image.Image
    back_id_crop_img: Image.Image
    ocr_bundle: dict
    batch_geometry: dict
    pre_row: Any = None
    pre_set: str = ""
    pre_sub: str = "Base"
    pre_cnum: str = ""
    front_rotation_cw: int = 0
    back_rotation_cw: int = 0
    front_aspect_key: str = "portrait"
    back_aspect_key: str = "portrait"
    sub_timings: dict[str, float] = field(default_factory=dict)
    multifeed_check: dict[str, Any] = field(default_factory=dict)


def downscale_pil_max_edge(img: Image.Image, max_edge: int) -> tuple[Image.Image, float]:
    """
    Downscales `img` in RAM so `max(width, height) <= max_edge` using fast `cv2.INTER_AREA`.
    Returns `(downscaled_rgb_pil, scale_factor)` without mutating disk files.
    """
    rgb = img.convert("RGB") if img.mode != "RGB" else img
    w, h = rgb.size
    longest = max(w, h)
    if longest <= int(max_edge) or longest <= 0:
        return rgb.copy(), 1.0
    scale = float(max_edge) / float(longest)
    nw = max(16, int(round(w * scale)))
    nh = max(16, int(round(h * scale)))
    arr = np.asarray(rgb, dtype=np.uint8)
    resized = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)
    return Image.fromarray(resized, mode="RGB"), scale


def detect_aspect_key(width: int, height: int) -> str:
    """Classifies `(width, height)` into `'landscape'` or `'portrait'`."""
    return "landscape" if float(width) > float(height) * 1.05 else "portrait"


def _rotate_pil_cw(img: Image.Image, cw_deg: int) -> Image.Image:
    deg = int(cw_deg) % 360
    if deg == 90:
        return img.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return img.transpose(Image.Transpose.ROTATE_90)
    return img


def _rotate_box_cw(
    box: tuple[int, int, int, int],
    cw_deg: int,
    old_w: int,
    old_h: int,
) -> tuple[int, int, int, int]:
    deg = int(cw_deg) % 360
    x1, y1, x2, y2 = [int(v) for v in box]
    if deg == 0:
        return (x1, y1, x2, y2)
    if deg == 90:
        return (old_h - y2, x1, old_h - y1, x2)
    if deg == 180:
        return (old_w - x2, old_h - y2, old_w - x1, old_h - y1)
    if deg == 270:
        return (y1, old_w - x2, y2, old_w - x1)
    return (x1, y1, x2, y2)


def fast_coarse_card_box(
    img: Image.Image,
    holder_type: str = "penny_sleeve",
    scan_feed: str = "fanfold_0deg",
) -> tuple[tuple[int, int, int, int], dict]:
    """
    Fast (<3ms) coarse physical-card bounding box detector on a ~512px in-RAM thumbnail.
    Skips full-600-DPI sub-degree deskew and pixel polishing while stripping scanner bed
    margins, semi-rigid pull tabs, and toploader outer rails for accurate OCR & DINOv2 ID.
    """
    w, h = img.size
    if w < 48 or h < 48:
        rect = [0.0, 0.0, 1.0, 1.0]
        return (0, 0, max(1, w), max(1, h)), {"outer_card_rect": rect, "card_format": "standard"}

    thumb_im, sc = downscale_pil_max_edge(img, 512)
    arr = np.asarray(thumb_im, dtype=np.uint8)
    sh, sw = arr.shape[:2]

    h_type = str(holder_type or "penny_sleeve").strip().lower()
    s_feed = str(scan_feed or "").strip().lower()

    rx1, ry1, rx2, ry2 = 0, 0, sw, sh
    # Exclude semi-rigid left vinyl pull tab on landscape 0-deg fanfold scans
    if h_type == "semi_rigid" and s_feed == "fanfold_0deg" and sw > sh:
        rx1 = int(round(sw * 0.185))
    elif h_type == "toploader":
        pad_x = max(2, int(round(sw * 0.045)))
        pad_y = max(2, int(round(sh * 0.045)))
        rx1, ry1, rx2, ry2 = pad_x, pad_y, max(pad_x + 20, sw - pad_x), max(pad_y + 20, sh - pad_y)

    sub = arr[ry1:ry2, rx1:rx2]
    sub_h, sub_w = sub.shape[:2]
    if sub_h < 32 or sub_w < 32:
        rect = [0.0, 0.0, 1.0, 1.0]
        return (0, 0, w, h), {"outer_card_rect": rect, "card_format": "standard"}

    gray = cv2.cvtColor(sub, cv2.COLOR_RGB2GRAY).astype(np.float32)
    hsv = cv2.cvtColor(sub, cv2.COLOR_RGB2HSV).astype(np.float32)
    lab = cv2.cvtColor(sub, cv2.COLOR_RGB2LAB).astype(np.float32)

    px = max(2, int(round(sub_w * 0.035)))
    py = max(2, int(round(sub_h * 0.035)))
    perim = np.zeros((sub_h, sub_w), dtype=bool)
    perim[:py, :] = True
    perim[-py:, :] = True
    perim[:, :px] = True
    perim[:, -px:] = True

    bg_l = float(np.median(lab[:, :, 0][perim]))
    bg_a = float(np.median(lab[:, :, 1][perim]))
    bg_b = float(np.median(lab[:, :, 2][perim]))
    bg_s = float(np.median(hsv[:, :, 1][perim]))

    lab_dist = np.sqrt(
        0.55 * (lab[:, :, 0] - bg_l) ** 2
        + 1.35 * (lab[:, :, 1] - bg_a) ** 2
        + 1.35 * (lab[:, :, 2] - bg_b) ** 2
    )
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    grad = gx + gy

    if bg_l < 85.0 and bg_s < 45.0:
        # Dark scanner mat
        fg = (lab[:, :, 0] > bg_l + 18.0) | (hsv[:, :, 1] > 38.0) | (lab_dist > 18.0)
    elif bg_l >= 232.0 and bg_s <= 22.0:
        # Pure-white / bright scanner bed
        fg = (lab[:, :, 0] < bg_l - 10.0) | (hsv[:, :, 1] > 24.0) | (lab_dist > 11.0) | (grad > 22.0)
    else:
        fg = (lab_dist > 13.5) | (np.abs(hsv[:, :, 1] - bg_s) > 26.0) | (grad > 26.0)

    fg_u8 = (fg.astype(np.uint8)) * 255
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    k_open = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    fg_u8 = cv2.morphologyEx(fg_u8, cv2.MORPH_CLOSE, k_close, iterations=1)
    fg_u8 = cv2.morphologyEx(fg_u8, cv2.MORPH_OPEN, k_open, iterations=1)

    fg_bool = fg_u8 > 0
    col_occ = fg_bool.mean(axis=0)
    row_occ = fg_bool.mean(axis=1)
    v_cols = np.where(col_occ >= 0.22)[0]
    v_rows = np.where(row_occ >= 0.22)[0]

    if v_cols.size >= 12 and v_rows.size >= 12:
        cx1 = rx1 + int(v_cols[0])
        cx2 = rx1 + int(v_cols[-1]) + 1
        cy1 = ry1 + int(v_rows[0])
        cy2 = ry1 + int(v_rows[-1]) + 1
        cw_s = cx2 - cx1
        ch_s = cy2 - cy1
        area_frac = float(cw_s * ch_s) / float(max(1, sw * sh))
        if cw_s < int(sw * 0.32) or ch_s < int(sh * 0.32) or area_frac < 0.16:
            cx1, cy1, cx2, cy2 = rx1, ry1, rx2, ry2
    else:
        cx1, cy1, cx2, cy2 = rx1, ry1, rx2, ry2

    inv_sc = 1.0 / float(sc) if sc > 0 else 1.0
    ox1 = max(0, min(w - 2, int(round(cx1 * inv_sc))))
    oy1 = max(0, min(h - 2, int(round(cy1 * inv_sc))))
    ox2 = max(ox1 + 2, min(w, int(round(cx2 * inv_sc))))
    oy2 = max(oy1 + 2, min(h, int(round(cy2 * inv_sc))))

    cw_full = max(1, ox2 - ox1)
    ch_full = max(1, oy2 - oy1)
    short_d, long_d = (cw_full, ch_full) if cw_full <= ch_full else (ch_full, cw_full)
    ar_sl = float(short_d) / float(max(1, long_d))
    if 0.49 <= ar_sl <= 0.635:
        card_fmt = "mini"
    elif 0.64 <= ar_sl <= 0.80:
        card_fmt = "standard"
    else:
        card_fmt = "standard"

    outer_rect = [
        round(ox1 / float(max(1, w)), 4),
        round(oy1 / float(max(1, h)), 4),
        round(cw_full / float(max(1, w)), 4),
        round(ch_full / float(max(1, h)), 4),
    ]
    return (ox1, oy1, ox2, oy2), {"outer_card_rect": outer_rect, "card_format": card_fmt}


def _extract_normalized_cmp_codes(raw_text: str) -> list[str]:
    """Extracts `CMP\\d{5,9}` codes, normalizing common OCR confusions (`O->0`, `I/l->1`, `S->5`)."""
    out: list[str] = []
    trans = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "S": "5", "s": "5"})
    for m in _CMP_OCR_FUZZY_RE.finditer(str(raw_text or "")):
        digits = m.group(1).translate(trans)
        if digits.isdigit() and 5 <= len(digits) <= 9:
            code = f"CMP{digits}"
            if code not in out:
                out.append(code)
    return out


def _visual_back_table_and_legal_features(rgb_1024: np.ndarray) -> dict[str, float]:
    """
    Computes fast rotation-aware visual layout features distinguishing dense card-back
    stat tables + bottom legal text strips from full-bleed / framed card-front photos.
    """
    h0, w0 = rgb_1024.shape[:2]
    iy1, iy2 = int(h0 * 0.07), max(int(h0 * 0.07) + 16, int(h0 * 0.93))
    ix1, ix2 = int(w0 * 0.07), max(int(w0 * 0.07) + 16, int(w0 * 0.93))
    core = rgb_1024[iy1:iy2, ix1:ix2]
    if core.size == 0:
        return {"visual_score": 0.0, "row_bands": 0.0, "ruled_lines": 0.0, "neutral_paper_frac": 0.0}

    scale = min(1.0, 520.0 / float(max(core.shape[0], core.shape[1])))
    if scale < 1.0:
        core = cv2.resize(
            core,
            (max(32, int(round(core.shape[1] * scale))), max(32, int(round(core.shape[0] * scale)))),
            interpolation=cv2.INTER_AREA,
        )

    hsv = cv2.cvtColor(core, cv2.COLOR_RGB2HSV)
    neutral_paper_frac = float(np.mean((hsv[:, :, 1] < 44) & (hsv[:, :, 2] > 152)))
    high_sat_frac = float(np.mean((hsv[:, :, 1] > 72) & (hsv[:, :, 2] > 55)))

    def _eval_axis(arr_rgb: np.ndarray) -> tuple[int, int, float]:
        gray = cv2.cvtColor(arr_rgb, cv2.COLOR_RGB2GRAY)
        ah, aw = gray.shape[:2]
        # High-frequency glyph stroke energy (vertical character strokes inside horizontal text lines)
        gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
        gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
        glyph_bin = ((gx > 30.0) & (gx > gy * 0.80)).astype(np.uint8)
        row_density = glyph_bin.mean(axis=1)
        # Count distinct horizontal text rows (contiguous runs of glyph density separated by line spacing)
        active = row_density >= 0.06
        bands = 0
        in_band = False
        band_len = 0
        for val in active:
            if val:
                in_band = True
                band_len += 1
            else:
                if in_band and 2 <= band_len <= max(24, int(ah * 0.08)):
                    bands += 1
                in_band = False
                band_len = 0
        if in_band and 2 <= band_len <= max(24, int(ah * 0.08)):
            bands += 1

        # Count crisp horizontal stat-table divider rules
        horiz_edge = ((gy > 26.0) & (gx < 20.0)).mean(axis=1)
        ruled = int(np.count_nonzero(horiz_edge >= 0.45))

        # Fine legal strip energy in top/bottom 16%
        top_leg = float(np.mean(glyph_bin[: max(4, int(ah * 0.16)), :]))
        bot_leg = float(np.mean(glyph_bin[min(ah - 4, int(ah * 0.84)) :, :]))
        legal_density = max(top_leg, bot_leg)
        return bands, ruled, legal_density

    b0, r0, leg0 = _eval_axis(core)
    b90, r90, leg90 = _eval_axis(np.rot90(core))
    if (b90 + min(6, r90)) > (b0 + min(6, r0)):
        row_bands, ruled_lines, leg_dens = b90, r90, leg90
    else:
        row_bands, ruled_lines, leg_dens = b0, r0, leg0

    vis_sc = 0.0
    if row_bands >= 6:
        vis_sc += min(28.0, 10.0 + (row_bands - 5) * 3.0)
    elif row_bands >= 4:
        vis_sc += 7.0
    if ruled_lines >= 2:
        vis_sc += min(18.0, ruled_lines * 3.0)
    if neutral_paper_frac >= 0.45 and (row_bands >= 4 or ruled_lines >= 4):
        vis_sc += 10.0
    if leg_dens >= 0.10 and row_bands >= 4:
        vis_sc += 6.0
    if high_sat_frac >= 0.42 and row_bands <= 3:
        vis_sc -= 10.0

    return {
        "visual_score": round(vis_sc, 2),
        "row_bands": float(row_bands),
        "ruled_lines": float(ruled_lines),
        "neutral_paper_frac": round(neutral_paper_frac, 3),
    }


def score_card_back_likelihood(img: Image.Image, run_ocr: bool = True) -> dict[str, Any]:
    """
    Scores how strongly `img` resembles a card BACK (dense stat-table rows + bio +
    copyright / `©` / `CMP\\d{6,9}` / `MLBPA` / `Topps` legal strip) vs. a card FRONT
    on an in-RAM ~1024px working copy.
    """
    work_im, _ = downscale_pil_max_edge(img, OCR_MAX_LONG_EDGE)
    box, _ = fast_coarse_card_box(work_im)
    x1, y1, x2, y2 = box
    cropped = work_im.crop((x1, y1, max(x1 + 16, x2), max(y1 + 16, y2)))
    arr = np.asarray(cropped, dtype=np.uint8)

    vis = _visual_back_table_and_legal_features(arr)
    score = float(vis["visual_score"])
    signals: list[str] = []
    if vis["row_bands"] >= 5:
        signals.append(f"vis_rows:{int(vis['row_bands'])}")
    if vis["ruled_lines"] >= 2:
        signals.append(f"vis_rules:{int(vis['ruled_lines'])}")

    ocr_lines: list[str] = []
    if run_ocr:
        try:
            import Core.vision_grader as vg

            items = vg._run_rapidocr_detailed(arr)
            h_cnt = sum(1 for it in items if float(it.get("bw", 0)) >= float(it.get("bh", 0)) * 1.15 and len(str(it.get("text", ""))) >= 3)
            v_cnt = sum(1 for it in items if float(it.get("bh", 0)) >= float(it.get("bw", 0)) * 1.15 and len(str(it.get("text", ""))) >= 3)
            ocr_lines = [str(it.get("text") or "").strip() for it in items if str(it.get("text") or "").strip()]
            # If sideways fanfold scan (vertical text boxes dominate or sparse read on landscape), probe 90 CW too
            if (v_cnt >= 2 and v_cnt > h_cnt) or (len(ocr_lines) <= 2 and arr.shape[1] > arr.shape[0]):
                rot90 = np.ascontiguousarray(np.rot90(arr, k=3))
                items_90 = vg._run_rapidocr_detailed(rot90)
                lines_90 = [str(it.get("text") or "").strip() for it in items_90 if str(it.get("text") or "").strip()]
                if len(lines_90) > len(ocr_lines):
                    ocr_lines = lines_90
        except Exception:
            ocr_lines = []

    if ocr_lines:
        raw_joined = " ".join(ocr_lines)
        blob = norm(raw_joined)

        cmp_hits = _extract_normalized_cmp_codes(raw_joined)
        if cmp_hits:
            score += 48.0
            signals.append(f"cmp:{cmp_hits[0]}")

        if "©" in raw_joined or "(C)" in raw_joined.upper():
            score += 18.0
            signals.append("copyright_sym")

        legal_hits = [kw for kw in _BACK_LEGAL_KEYWORDS if kw in blob]
        if legal_hits:
            score += min(36.0, 18.0 + 8.0 * (len(legal_hits) - 1))
            signals.append(f"legal:{legal_hits[0]}")

        stat_hits = [kw for kw in _BACK_STAT_BIO_KEYWORDS if kw in blob]
        if stat_hits:
            score += min(34.0, 14.0 + 7.0 * (len(stat_hits) - 1))
            signals.append(f"stats_hdr:{stat_hits[0]}")

        stat_num_rows = 0
        for ln in ocr_lines:
            nums = _STAT_ROW_NUM_RE.findall(ln)
            if len(nums) >= 4:
                stat_num_rows += 1
        if stat_num_rows >= 1:
            score += min(32.0, 14.0 * stat_num_rows)
            signals.append(f"stat_rows:{stat_num_rows}")

        if len(ocr_lines) >= 10:
            score += 20.0
            signals.append(f"lines:{len(ocr_lines)}")
        elif len(ocr_lines) >= 6:
            score += 12.0
            signals.append(f"lines:{len(ocr_lines)}")

    return {
        "back_score": round(score, 2),
        "signals": signals,
        "ocr_line_count": len(ocr_lines),
        "visual": vis,
    }


def detect_and_swap_legacy_front_back(
    front_im: Image.Image,
    back_im: Image.Image,
    run_ocr: bool = True,
) -> dict[str, Any]:
    """
    Evaluates a legacy non-`_F`/`_B` paired scan unit (`odd` = assigned front, `even` = assigned back)
    on ~1024px copies before card identification. When the assigned "front" strongly scores as a card
    back (dense text/stat-table rows + copyright/CMP/MLBPA/Topps bottom legal strip) and the assigned
    "back" strongly scores as a card front, auto-swaps Front and Back roles!
    """
    if front_im is None or back_im is None:
        return {
            "swapped": False,
            "is_fb_swapped": False,
            "fb_swap_reason": "",
            "front_im": front_im,
            "back_im": back_im,
            "front_as_back_score": 0.0,
            "back_as_back_score": 0.0,
            "front_signals": [],
            "back_signals": [],
        }

    f_eval = score_card_back_likelihood(front_im, run_ocr=run_ocr)
    b_eval = score_card_back_likelihood(back_im, run_ocr=run_ocr)
    f_sc = float(f_eval["back_score"])
    b_sc = float(b_eval["back_score"])

    should_swap = bool(
        f_sc >= 26.0
        and b_sc <= 20.0
        and (f_sc - b_sc) >= 16.0
    )

    return {
        "swapped": should_swap,
        "is_fb_swapped": should_swap,
        "fb_swap_reason": "legacy_back_front_heuristic" if should_swap else "",
        "front_im": back_im if should_swap else front_im,
        "back_im": front_im if should_swap else back_im,
        "front_as_back_score": f_sc,
        "back_as_back_score": b_sc,
        "front_signals": f_eval["signals"],
        "back_signals": b_eval["signals"],
    }


def _build_scaled_side_geometry(
    raw_size: tuple[int, int],
    work_size: tuple[int, int],
    work_box_upright: tuple[int, int, int, int],
    work_upright_size: tuple[int, int],
    rotation_cw: int,
    holder_type: str,
    source_file: str,
    orientation_reason: str,
    card_format: str,
    weak_edge_hint_raw: Optional[str] = None,
) -> dict[str, Any]:
    raw_w, raw_h = max(1, int(raw_size[0])), max(1, int(raw_size[1]))
    rot_deg = int(rotation_cw) % 360
    full_up_w, full_up_h = (raw_h, raw_w) if rot_deg in (90, 270) else (raw_w, raw_h)

    wu_w, wu_h = max(1, int(work_upright_size[0])), max(1, int(work_upright_size[1]))
    wx1, wy1, wx2, wy2 = [int(v) for v in work_box_upright]
    ox = max(0.0, min(0.99, wx1 / float(wu_w)))
    oy = max(0.0, min(0.99, wy1 / float(wu_h)))
    ow = max(0.01, min(1.0 - ox, (wx2 - wx1) / float(wu_w)))
    oh = max(0.01, min(1.0 - oy, (wy2 - wy1) / float(wu_h)))
    outer_rect = [round(ox, 4), round(oy, 4), round(ow, 4), round(oh, 4)]

    fx1 = max(0, min(full_up_w - 1, int(round(ox * full_up_w))))
    fy1 = max(0, min(full_up_h - 1, int(round(oy * full_up_h))))
    fx2 = max(fx1 + 1, min(full_up_w, int(round((ox + ow) * full_up_w))))
    fy2 = max(fy1 + 1, min(full_up_h, int(round((oy + oh) * full_up_h))))

    return {
        "outer_card_rect": outer_rect,
        "outer_card_box_px": [fx1, fy1, fx2, fy2],
        "working_image_size": [wu_w, wu_h],
        "working_box_px": [wx1, wy1, wx2, wy2],
        "image_size": [full_up_w, full_up_h],
        "corners": {
            "tl": [outer_rect[0], outer_rect[1]],
            "tr": [round(outer_rect[0] + outer_rect[2], 4), outer_rect[1]],
            "br": [round(outer_rect[0] + outer_rect[2], 4), round(outer_rect[1] + outer_rect[3], 4)],
            "bl": [outer_rect[0], round(outer_rect[1] + outer_rect[3], 4)],
        },
        "corners_px": {
            "tl": [float(fx1), float(fy1)],
            "tr": [float(fx2), float(fy1)],
            "br": [float(fx2), float(fy2)],
            "bl": [float(fx1), float(fy2)],
        },
        "skew_deg": 0.0,
        "deskew_applied": False,
        "residual_skew_deg": 0.0,
        "rotation_applied_deg": rot_deg,
        "orientation_reason": str(orientation_reason or ""),
        "holder_type": str(holder_type or "penny_sleeve"),
        "card_format": str(card_format or "standard"),
        "edge_confidence": {"top": 0.75, "right": 0.75, "bottom": 0.75, "left": 0.75},
        "edge_inferred_side": None,
        "edge_solver_used": False,
        "weak_edge_hint_raw": weak_edge_hint_raw,
        "source_file": str(source_file or ""),
        "fast_id_coarse": True,
    }


def fast_prepare_card_pair_for_id(
    front_raw: Image.Image,
    back_raw: Image.Image,
    *,
    holder_type: str = "penny_sleeve",
    scan_feed: str = "fanfold_0deg",
    source_unit_type: str = "png_pair",
    source_files: Optional[list[str]] = None,
    sku: str = "",
    batch_name: str = "",
    active_root_df: Any = None,
    clean_locked_set: str = "",
    clean_locked_subset: str = "",
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    last_back_angle: Optional[int] = None,
    learned_back_cw: Optional[int] = None,
    learned_front_cw: Optional[int] = None,
    learned_back_cw_by_orient: Optional[dict[str, Optional[int]]] = None,
    learned_front_cw_by_orient: Optional[dict[str, Optional[int]]] = None,
    card_size: str = "auto",
    expected_format: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    ocr_max_edge: int = OCR_MAX_LONG_EDGE,
    dino_max_edge: int = DINO_MAX_LONG_EDGE,
    ignore_multifeed: bool = False,
) -> FastIngestPrepResult:
    """
    Stage-1 Fast ID preprocessor:
      1. Downscales Front & Back in RAM to `~1024px` long edge and computes fast coarse card boxes.
      2. Runs Back orientation & OCR on the `~1024px` copy using portrait/landscape-aware learned CW angles.
      3. Runs quick pre-ID + Front upright orientation on the `~1024px` copy.
      4. Produces tight 0%-margin `~518px` `front_id_crop_img` / `back_id_crop_img` for DINOv2 & template ID.
      5. Records exact sub-step timings (`coarse_crop_s`, `back_ocr_orient_s`, `front_orient_s`).
    """
    import Core.vision_grader as vg

    t0 = time.perf_counter()
    f_work, _ = downscale_pil_max_edge(front_raw, ocr_max_edge)
    b_work, _ = downscale_pil_max_edge(back_raw, ocr_max_edge)

    f_box_w, f_meta_w = fast_coarse_card_box(f_work, holder_type=holder_type, scan_feed=scan_feed)
    b_box_w, b_meta_w = fast_coarse_card_box(b_work, holder_type=holder_type, scan_feed=scan_feed)
    t_coarse_end = time.perf_counter()

    b_raw_aspect = detect_aspect_key(max(1, b_box_w[2] - b_box_w[0]), max(1, b_box_w[3] - b_box_w[1]))
    learned_b_cw = (
        learned_back_cw_by_orient.get(b_raw_aspect)
        if isinstance(learned_back_cw_by_orient, dict)
        else learned_back_cw
    )
    pref_b_cw = int(last_back_angle) % 360 if last_back_angle in (0, 90, 180, 270) else None

    b_up_work, b_rot_cw, b_reason, ocr_bundle = vg.orient_scan_back_upright(
        b_work,
        back_box_px=b_box_w,
        preferred_cw_deg=pref_b_cw,
        learned_batch_cw_deg=learned_b_cw,
    )
    b_up_box = _rotate_box_cw(b_box_w, b_rot_cw, b_work.width, b_work.height)
    t_back_end = time.perf_counter()

    pre_row = None
    pre_set = str(clean_locked_set or "").strip()
    pre_cnum = ""
    pre_sub = str(clean_locked_subset or "").strip() or "Base"
    if active_root_df is not None and not getattr(active_root_df, "empty", True):
        try:
            pre_row, _, _ = vg.match_card_identity(ocr_bundle, active_root_df)
            if pre_row is not None:
                pre_set = pre_set or normalize_set_name(pre_row["Set"])
                pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#")
                pre_sub = str(clean_locked_subset or "").strip() or (str(pre_row["Subset"]).strip() or "Base")
        except Exception:
            pre_row = None

    f_raw_aspect = detect_aspect_key(max(1, f_box_w[2] - f_box_w[0]), max(1, f_box_w[3] - f_box_w[1]))
    learned_f_cw = (
        learned_front_cw_by_orient.get(f_raw_aspect)
        if isinstance(learned_front_cw_by_orient, dict)
        else learned_front_cw
    )

    f_up_work, f_rot_cw, f_reason = vg.orient_scan_front_upright(
        f_work,
        front_box_px=f_box_w,
        holder_type=holder_type,
        scan_feed=scan_feed,
        back_rotation_cw=b_rot_cw,
        set_name=pre_set,
        subset_name=pre_sub,
        card_number=pre_cnum,
        template_catalog=template_catalog,
        reviewed_by_card=reviewed_by_card,
        learned_batch_cw_deg=learned_f_cw,
    )
    f_up_box = _rotate_box_cw(f_box_w, f_rot_cw, f_work.width, f_work.height)

    fx1, fy1, fx2, fy2 = f_up_box
    bx1, by1, bx2, by2 = b_up_box
    f_crop_raw = f_up_work.crop((
        max(0, min(f_up_work.width - 2, fx1)),
        max(0, min(f_up_work.height - 2, fy1)),
        max(fx1 + 2, min(f_up_work.width, fx2)),
        max(fy1 + 2, min(f_up_work.height, fy2)),
    ))
    b_crop_raw = b_up_work.crop((
        max(0, min(b_up_work.width - 2, bx1)),
        max(0, min(b_up_work.height - 2, by1)),
        max(bx1 + 2, min(b_up_work.width, bx2)),
        max(by1 + 2, min(b_up_work.height, by2)),
    ))
    f_id_crop, _ = downscale_pil_max_edge(f_crop_raw, dino_max_edge)
    b_id_crop, _ = downscale_pil_max_edge(b_crop_raw, dino_max_edge)
    t_front_end = time.perf_counter()

    src_files = [str(s) for s in (source_files or [])]
    weak_hint = "bottom" if (scan_feed == "fanfold_0deg" and holder_type in ("penny_sleeve", "toploader", "semi_rigid")) else None
    f_side_geom = _build_scaled_side_geometry(
        raw_size=front_raw.size,
        work_size=f_work.size,
        work_box_upright=f_up_box,
        work_upright_size=f_up_work.size,
        rotation_cw=f_rot_cw,
        holder_type=holder_type,
        source_file=src_files[0] if len(src_files) >= 1 else "",
        orientation_reason=f_reason,
        card_format=f_meta_w.get("card_format", "standard"),
        weak_edge_hint_raw=weak_hint,
    )
    b_side_geom = _build_scaled_side_geometry(
        raw_size=back_raw.size,
        work_size=b_work.size,
        work_box_upright=b_up_box,
        work_upright_size=b_up_work.size,
        rotation_cw=b_rot_cw,
        holder_type=holder_type,
        source_file=src_files[1] if len(src_files) >= 2 else (src_files[0] if len(src_files) == 1 else ""),
        orientation_reason=b_reason,
        card_format=b_meta_w.get("card_format", "standard"),
        weak_edge_hint_raw=weak_hint,
    )

    batch_geometry = {
        "schema_version": 1,
        "sku": str(sku or "").strip(),
        "batch_name": str(batch_name or "").strip(),
        "holder_type": str(holder_type or "penny_sleeve"),
        "scan_feed": str(scan_feed or "fanfold_0deg"),
        "expected_format": str(card_size or "auto"),
        "source_unit_type": str(source_unit_type or "png_pair"),
        "source_files": src_files,
        "fast_id_only": True,
        "front": f_side_geom,
        "back": b_side_geom,
    }

    multifeed_res: dict[str, Any] = {}
    try:
        from Core.multifeed_detector import detect_multifeed_pair

        ocr_blob_str: Optional[str] = None
        if isinstance(ocr_bundle, dict):
            # Pick ONLY single-pass back OCR lines (never multi-crop `full_lines`) so zoom crops never double-count!
            for k_lines in ("back_single_pass_lines", "lines", "ocr_lines"):
                v_lines = ocr_bundle.get(k_lines)
                if isinstance(v_lines, (list, tuple)):
                    cleaned_lines = [str(x).strip() for x in v_lines if str(x or "").strip()]
                    if cleaned_lines:
                        ocr_blob_str = "\n".join(cleaned_lines)
                        break
            if not ocr_blob_str:
                for k_txt in ("raw_text", "text"):
                    v_txt = ocr_bundle.get(k_txt)
                    if isinstance(v_txt, str) and v_txt.strip():
                        ocr_blob_str = v_txt.strip()
                        break
        multifeed_res = detect_multifeed_pair(
            f_up_work,
            b_up_work,
            batch_holder_hint=holder_type,
            back_ocr_text=ocr_blob_str,
            source_paths=source_files,
            batch_name=batch_name,
            sku=sku,
            ignore_multifeed=ignore_multifeed,
        )
        batch_geometry["multifeed_check"] = multifeed_res
    except Exception:
        multifeed_res = {}

    return FastIngestPrepResult(
        front_upright_img=f_up_work,
        back_upright_img=b_up_work,
        front_box_px=f_up_box,
        back_box_px=b_up_box,
        front_id_crop_img=f_id_crop,
        back_id_crop_img=b_id_crop,
        ocr_bundle=ocr_bundle,
        batch_geometry=batch_geometry,
        pre_row=pre_row,
        pre_set=pre_set,
        pre_sub=pre_sub,
        pre_cnum=pre_cnum,
        front_rotation_cw=int(f_rot_cw) % 360,
        back_rotation_cw=int(b_rot_cw) % 360,
        front_aspect_key=f_raw_aspect,
        back_aspect_key=b_raw_aspect,
        sub_timings={
            "coarse_crop_s": round(t_coarse_end - t0, 4),
            "back_ocr_orient_s": round(t_back_end - t_coarse_end, 4),
            "front_orient_s": round(t_front_end - t_back_end, 4),
        },
        multifeed_check=multifeed_res,
    )


def _crop_with_breathable_margin(
    img: Image.Image,
    box_px: Optional[tuple[int, int, int, int]],
    margin_ratio: float = 0.045,
) -> Image.Image:
    if box_px is None or len(box_px) != 4:
        return img
    w, h = img.size
    x1, y1, x2, y2 = [int(v) for v in box_px]
    cw = max(1, x2 - x1)
    ch = max(1, y2 - y1)
    if cw < 24 or ch < 24:
        return img
    px = int(round(cw * margin_ratio))
    py = int(round(ch * margin_ratio))
    cx1 = max(0, x1 - px)
    cy1 = max(0, y1 - py)
    cx2 = min(w, x2 + px)
    cy2 = min(h, y2 + py)
    if cx2 <= cx1 + 16 or cy2 <= cy1 + 16:
        return img
    return img.crop((cx1, cy1, cx2, cy2))


def _save_preview_atomic(img: Image.Image, previews_dir: Path, stem_name: str, max_long_edge: int = PREVIEW_MAX_LONG_EDGE) -> str:
    """Saves an ~800px long-edge WebP preview (or `.jpg` fallback if WebP is unavailable) and returns relative POSIX path."""
    previews_dir.mkdir(parents=True, exist_ok=True)
    scaled, _ = downscale_pil_max_edge(img, max_long_edge)
    webp_target = previews_dir / f"{stem_name}.webp"
    try:
        atomic_write_bytes(
            webp_target,
            lambda tmp_p: scaled.save(tmp_p, format="WEBP", quality=82, method=0),
        )
        return f"_previews/{webp_target.name}"
    except Exception:
        jpg_target = previews_dir / f"{stem_name}.jpg"
        atomic_write_bytes(
            jpg_target,
            lambda tmp_p: scaled.save(tmp_p, format="JPEG", quality=85),
        )
        return f"_previews/{jpg_target.name}"


def save_fast_stage1_previews(
    batch_out_dir: Path,
    sku_str: str,
    front_upright_img: Image.Image,
    back_upright_img: Image.Image,
    *,
    front_box_px: Optional[tuple[int, int, int, int]] = None,
    back_box_px: Optional[tuple[int, int, int, int]] = None,
    apply_breathable_crop: bool = True,
    max_long_edge: int = PREVIEW_MAX_LONG_EDGE,
) -> tuple[str, str]:
    """
    Writes lightweight cached `~800px` long-edge WebP previews to
    `<batch_out_dir>/_previews/<sku>_F.webp` & `<sku>_B.webp` (with `.jpg` fallback).
    Returns `(preview_f_rel_path, preview_b_rel_path)`.
    """
    previews_dir = Path(batch_out_dir) / "_previews"
    f_src = _crop_with_breathable_margin(front_upright_img, front_box_px) if apply_breathable_crop else front_upright_img
    b_src = _crop_with_breathable_margin(back_upright_img, back_box_px) if apply_breathable_crop else back_upright_img
    rel_f = _save_preview_atomic(f_src, previews_dir, f"{sku_str}_F", max_long_edge=max_long_edge)
    rel_b = _save_preview_atomic(b_src, previews_dir, f"{sku_str}_B", max_long_edge=max_long_edge)
    return rel_f, rel_b
