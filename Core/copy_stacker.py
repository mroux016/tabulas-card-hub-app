from __future__ import annotations

"""
Core/copy_stacker.py — Stage-0 4-Signal Copy-Stacker, Physical SKU Order Preservation &
Negative-Constraint Kick-Out / Merge Engine (`v0.28.0-beta.1`).

Key Guarantees:
  1. Physical SKU & `Stack_Seq (1..N)` Preservation:
     Contiguous SKUs and `Stack_Seq` are assigned strictly in physical scan order (`Scan_Order` / `scan_index`)
     so out-of-order `P1 -> P2 -> P3` execution NEVER scrambles box/label order.
  2. Strict 4-Signal Copy-Stacking (`Stack_ID`, `Stack_Role="leader"|"member"`, `Stack_Count`, `Stack_Seq`):
     Two cards cluster into the same Copy Stack ONLY when:
       - Both scans pass the Scan Quality Gate (zero glare hotspot, zero skew >3.5°, zero heavy blur), AND
       (a) Cropped inner-card Front perceptual + `Subject` hash/vector similarity >= 0.96 (plus 8x12 local patch gate),
       (b) Inner-Border `Finish_Vec` color/chroma/texture match (Pink/Refractor/Foil NEVER merges into Base),
       (c) Back layout hash & cardboard tint match (Golden Mirror / Vintage Stock / different backs stay separate),
       (d) Stage-1 `Card # + CMP` strip match (non-empty anchor required; Chrome `#CSMLB-1` NEVER merges into Paper `#SMLB-1`).
  3. Stack Leader Propagation & Individual Asset Retention:
     Only `Stack_Role == "leader"` executes full Stage-2 identification; confirmed identity metadata propagates
     to stack `"member"` rows while EVERY member retains its own unique SKU, its own `_F`/`_B`/`_C` files,
     and its own independent Stage-3 grade/centering.
  4. Negative-Constraint Kick-Out (`Excluded_Identities`) & Merge:
     Kicking a SKU out of a stack detaches it as a standalone leader (`Stack_Count=1`), updates the remaining
     stack (promoting the next member to `"leader"` if the former leader was kicked out), appends the former
     stack's `{"Set", "Subset_Parallel", "Card_Number", "Player"}` to `Excluded_Identities`, and masks those
     identities out of ALL candidate pools during re-identification and CardSightAI lookups.
"""

import csv
import hashlib
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

import cv2
import numpy as np
import pandas as pd
from PIL import Image

from Core.config import (
    atomic_write_text,
    canonical_set_key,
    canonical_subset_key,
    format_print_run,
    interprocess_file_lock,
    norm,
    sanitize_filename_part,
)
from Core.database import normalize_set_name

STACK_MANIFEST_COLUMNS: tuple[str, ...] = (
    "Stack_ID",
    "Stack_Role",
    "Stack_Count",
    "Stack_Seq",
    "Excluded_Identities",
    "Unknown_Card",
    "Priority_Lane",
)

STACK_PROPAGATED_IDENTITY_FIELDS: tuple[str, ...] = (
    "Set",
    "Subset_Parallel",
    "Card_Number",
    "Player",
    "Team",
    "Print_Run",
    "Attributes",
    "Valid_Checklist_Subsets",
    "Needs_Review",
    "Review_Reason",
    "Unknown_Card",
    "Matched_Template_Front",
    "Matched_Template_Back",
    "Template_Similarity",
    "Top_3_Template_Candidates",
)

# Threshold constants for 4-signal Copy-Stacking
MIN_SUBJECT_VEC_SIM = 0.96
MIN_ALIGNED_SUBJECT_VEC_SIM = 0.92
MIN_FRONT_DHASH_SIM = 0.92
MIN_ALIGNED_FRONT_DHASH_SIM = 0.85
MAX_PATCH_8X12_L1_DIFF = 22.0
MAX_ALIGNED_PATCH_8X12_L1_DIFF = 28.0
MIN_FINISH_VEC_SIM = 0.93
MIN_FINISH_VEC_SIM_NEUTRAL_CHROMA = 0.85
MAX_BORDER_LAB_CHANNEL_DIFF = 22.0
MAX_BORDER_AB_CHANNEL_DIFF = 7.0
MAX_BORDER_CHROMA_MED_DIFF = 7.5
MAX_BORDER_CHROMA_P85_DIFF = 11.5
MAX_BORDER_V_STD_DIFF = 14.0
MIN_BACK_LAYOUT_SIM = 0.94
MIN_ALIGNED_BACK_LAYOUT_SIM = 0.90
MIN_BACK_DHASH_SIM = 0.90
MIN_ALIGNED_BACK_DHASH_SIM = 0.85
MAX_BACK_LAB_DIFF = 24.0
MAX_BACK_AB_DIFF = 8.5
MIN_STRIP_NCC_SIM = 0.965
MIN_ALIGNED_STRIP_NCC_SIM = 0.88

# Unconfirmed Pass-2 / Re-Stack Finish_Vec color/luminance guard thresholds
RESTACK_MAX_DELTA_MED_CHROMA = 11.5
RESTACK_MAX_DELTA_MED_V = 24.0
RESTACK_MAX_DELTA_LAB_AB = 11.0

_STAGE0_SIG_CACHE: dict[tuple[str, int, str, int], dict[str, Any]] = {}
_FINISH_GUARD_MEM_CACHE: dict[tuple[str, int, int], dict[str, float]] = {}

_CMP_TOKEN_RE = re.compile(r"\b(?:CMP|PKG)[0-9A-Z]{3,12}\b", re.IGNORECASE)
_SERIAL_STAMP_RE = re.compile(r"(?:^|[\s#])(\d{1,4})\s*/\s*(\d{1,4})(?:\b|$)")
_CNUM_EXPLICIT_RE = re.compile(
    r"(?:^|[\s#])(?:NO\.?\s*|CARD\s*#?\s*|#)([A-Z0-9]+(?:-[A-Z0-9]+)*)\b",
    re.IGNORECASE,
)
_ALNUM_CNUM_TOKEN_RE = re.compile(r"\b([A-Z]{1,8}-[0-9A-Z]{1,6})\b", re.IGNORECASE)


# ==============================================================================
# 1. NEGATIVE EXCLUSION (`Excluded_Identities`) NORMALIZATION & MASKING
# ==============================================================================
def canonical_stack_card_number(raw_cnum: Any) -> str:
    """
    Normalizes a card number while strictly preserving alphanumeric prefixes & hyphens
    so `CSMLB-1` and `SMLB-1` NEVER collide.
    """
    s = str(raw_cnum or "").strip().lstrip("#").strip().upper()
    s = re.sub(r"\s+", "", s)
    return s


def normalize_identity_entry(entry: Optional[dict[str, Any]]) -> Optional[dict[str, str]]:
    if not isinstance(entry, dict):
        return None
    set_val = normalize_set_name(str(entry.get("Set") or entry.get("set") or "").strip())
    sub_val = str(
        entry.get("Subset_Parallel")
        or entry.get("Subset")
        or entry.get("Parallel")
        or entry.get("subset")
        or "Base"
    ).strip() or "Base"
    cnum_val = canonical_stack_card_number(
        entry.get("Card_Number")
        if entry.get("Card_Number") is not None
        else (entry.get("Card Number") if entry.get("Card Number") is not None else entry.get("card_number"))
    )
    plr_val = str(entry.get("Player") or entry.get("player") or "").strip()

    if not set_val and not cnum_val and not plr_val:
        return None
    if set_val in ("Unknown Set", "Unknown") and plr_val in ("Unknown Card", "Unknown Player", ""):
        return None
    return {
        "Set": set_val,
        "Subset_Parallel": sub_val,
        "Card_Number": cnum_val,
        "Player": plr_val,
    }


def _identity_dedup_key(entry: dict[str, str]) -> tuple[str, str, str, str]:
    set_nm = entry.get("Set", "")
    sub_nm = entry.get("Subset_Parallel", "Base")
    return (
        canonical_set_key(set_nm) or norm(set_nm),
        canonical_subset_key(sub_nm, set_nm),
        canonical_stack_card_number(entry.get("Card_Number", "")),
        norm(entry.get("Player", "")),
    )


def parse_excluded_identities(raw: Any) -> list[dict[str, str]]:
    """Parses `Excluded_Identities` from JSON string, list of dicts, or None into deduplicated dicts."""
    if not raw:
        return []
    parsed_list: list[Any] = []
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s == "[]":
            return []
        try:
            loaded = json.loads(s)
            if isinstance(loaded, list):
                parsed_list = loaded
            elif isinstance(loaded, dict):
                parsed_list = [loaded]
        except Exception:
            return []
    elif isinstance(raw, (list, tuple)):
        parsed_list = list(raw)
    elif isinstance(raw, dict):
        parsed_list = [raw]

    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in parsed_list:
        norm_it = normalize_identity_entry(item)
        if norm_it is None:
            continue
        k = _identity_dedup_key(norm_it)
        if k not in seen:
            seen.add(k)
            out.append(norm_it)
    return out


def serialize_excluded_identities(items: Optional[Sequence[dict[str, Any]]]) -> str:
    clean = parse_excluded_identities(list(items or []))
    if not clean:
        return "[]"
    return json.dumps(clean, ensure_ascii=False, separators=(",", ":"))


def append_excluded_identity(
    existing_raw: Any,
    new_identity: Optional[dict[str, Any]],
) -> list[dict[str, str]]:
    cur = parse_excluded_identities(existing_raw)
    norm_new = normalize_identity_entry(new_identity)
    if norm_new is None:
        return cur
    existing_keys = {_identity_dedup_key(x) for x in cur}
    if _identity_dedup_key(norm_new) not in existing_keys:
        cur.append(norm_new)
    return cur


def identity_matches_exclusion(
    candidate: dict[str, Any],
    excluded_identities: Optional[Sequence[dict[str, Any]]],
) -> bool:
    """
    Returns True if `candidate` matches any excluded identity in `excluded_identities`.
    Matches on `(Set, Subset_Parallel, Card_Number)` and `Player` (when both specify a player).
    """
    excl_list = parse_excluded_identities(excluded_identities)
    if not excl_list:
        return False
    cand_norm = normalize_identity_entry(candidate)
    if cand_norm is None:
        return False

    c_set_k = canonical_set_key(cand_norm["Set"]) or norm(cand_norm["Set"])
    c_sub_k = canonical_subset_key(cand_norm["Subset_Parallel"], cand_norm["Set"])
    c_num_k = canonical_stack_card_number(cand_norm["Card_Number"])
    c_plr_k = norm(cand_norm["Player"])

    for ex in excl_list:
        e_set_k = canonical_set_key(ex["Set"]) or norm(ex["Set"])
        e_sub_k = canonical_subset_key(ex["Subset_Parallel"], ex["Set"])
        e_num_k = canonical_stack_card_number(ex["Card_Number"])
        e_plr_k = norm(ex["Player"])

        if e_set_k and c_set_k and e_set_k != c_set_k:
            continue
        if e_num_k and c_num_k and e_num_k != c_num_k:
            continue
        if e_sub_k and c_sub_k and e_sub_k != c_sub_k:
            continue
        if e_plr_k and c_plr_k and e_plr_k != c_plr_k:
            continue
        return True
    return False


def filter_candidates_by_excluded_identities(
    root_df: Optional[pd.DataFrame],
    parallels_map: Optional[dict] = None,
    excluded_identities: Optional[Sequence[dict[str, Any]]] = None,
) -> tuple[Optional[pd.DataFrame], Optional[dict]]:
    """
    Masks `excluded_identities` out of `root_df` and `parallels_map` so kicked-out cards
    can NEVER re-match their former stack's identity across any identification tier.
    """
    excl_list = parse_excluded_identities(excluded_identities)
    if not excl_list:
        return root_df, parallels_map

    filtered_pmap = dict(parallels_map) if isinstance(parallels_map, dict) else parallels_map
    if isinstance(filtered_pmap, dict):
        new_pmap: dict[Any, list[str]] = {}
        for pk, subs in filtered_pmap.items():
            if isinstance(pk, tuple) and len(pk) >= 2:
                pk_set = str(pk[0] or "")
                pk_cnum = canonical_stack_card_number(pk[1])
                kept_subs = [
                    s
                    for s in (subs or [])
                    if not identity_matches_exclusion(
                        {"Set": pk_set, "Subset_Parallel": s, "Card_Number": pk_cnum, "Player": ""},
                        excl_list,
                    )
                ]
                new_pmap[pk] = kept_subs
            else:
                new_pmap[pk] = list(subs or [])
        filtered_pmap = new_pmap

    if root_df is None or root_df.empty:
        return root_df, filtered_pmap

    cnum_col = "Card Number" if "Card Number" in root_df.columns else ("Card_Number" if "Card_Number" in root_df.columns else None)
    sub_col = "Subset" if "Subset" in root_df.columns else ("Subset_Parallel" if "Subset_Parallel" in root_df.columns else None)

    keep_mask: list[bool] = []
    for _, r in root_df.iterrows():
        r_set = str(r.get("Set") or "")
        r_sub = str(r.get(sub_col) if sub_col else "Base") or "Base"
        r_cnum = str(r.get(cnum_col) if cnum_col else "")
        r_plr = str(r.get("Player") or "")
        cand = {"Set": r_set, "Subset_Parallel": r_sub, "Card_Number": r_cnum, "Player": r_plr}
        if identity_matches_exclusion(cand, excl_list):
            # Keep root row ONLY if non-excluded parallels still exist in filtered_pmap AND we promote a valid subset
            if isinstance(filtered_pmap, dict):
                rem_subs = (
                    filtered_pmap.get((normalize_set_name(r_set), norm(r_cnum.lstrip("#"))))
                    or filtered_pmap.get((r_set, norm(r_cnum.lstrip("#"))))
                    or []
                )
                # Filter remaining subsets specifically for this player too
                rem_subs = [
                    s
                    for s in rem_subs
                    if not identity_matches_exclusion(
                        {"Set": r_set, "Subset_Parallel": s, "Card_Number": r_cnum, "Player": r_plr},
                        excl_list,
                    )
                ]
                if rem_subs:
                    keep_mask.append(True)
                    continue
            keep_mask.append(False)
        else:
            keep_mask.append(True)

    if all(keep_mask):
        return root_df, filtered_pmap
    out_df = root_df.loc[keep_mask].copy()
    if sub_col and isinstance(filtered_pmap, dict) and not out_df.empty:
        # If a kept root row's default Subset was excluded (e.g. Base excluded, Pink parallel still valid),
        # advance its Subset column to the first non-excluded parallel so root matching never returns Base.
        for idx_r, r in out_df.iterrows():
            r_set = str(r.get("Set") or "")
            r_sub = str(r.get(sub_col) or "Base")
            r_cnum = str(r.get(cnum_col) if cnum_col else "")
            r_plr = str(r.get("Player") or "")
            if identity_matches_exclusion(
                {"Set": r_set, "Subset_Parallel": r_sub, "Card_Number": r_cnum, "Player": r_plr},
                excl_list,
            ):
                rem_subs = (
                    filtered_pmap.get((normalize_set_name(r_set), norm(r_cnum.lstrip("#"))))
                    or filtered_pmap.get((r_set, norm(r_cnum.lstrip("#"))))
                    or []
                )
                for s_alt in rem_subs:
                    if not identity_matches_exclusion(
                        {"Set": r_set, "Subset_Parallel": s_alt, "Card_Number": r_cnum, "Player": r_plr},
                        excl_list,
                    ):
                        out_df.at[idx_r, sub_col] = s_alt
                        break
    return out_df, filtered_pmap


# ==============================================================================
# 2. IMAGE LOADING, INNER-CARD CROPPING & SCAN QUALITY ANOMALY DETECTION
# ==============================================================================
def _to_bgr_array(img_or_path: Any, max_long_side: int = 512) -> Optional[np.ndarray]:
    if img_or_path is None:
        return None
    bgr: Optional[np.ndarray] = None
    if isinstance(img_or_path, np.ndarray):
        arr = img_or_path
        if arr.size == 0:
            return None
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
            bgr = cv2.cvtColor(arr_u8, cv2.COLOR_GRAY2BGR)
        elif arr_u8.ndim == 3 and arr_u8.shape[2] in (1, 2):
            bgr = cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2BGR)
        elif arr_u8.ndim == 3 and arr_u8.shape[2] == 4:
            bgr = cv2.cvtColor(arr_u8, cv2.COLOR_BGRA2BGR)
        elif arr_u8.ndim == 3 and arr_u8.shape[2] >= 3:
            bgr = np.ascontiguousarray(arr_u8[:, :, :3], dtype=np.uint8)
    elif isinstance(img_or_path, Image.Image):
        rgb = np.asarray(img_or_path.convert("RGB"), dtype=np.uint8)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    elif isinstance(img_or_path, (str, Path)):
        p = Path(img_or_path)
        if not p.is_file() or p.suffix.lower() == ".pdf":
            return None
        try:
            buf = np.fromfile(str(p), dtype=np.uint8)
            bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        except Exception:
            bgr = None
    if bgr is None or bgr.size == 0:
        return None
    h, w = bgr.shape[:2]
    if max_long_side > 0 and max(h, w) > max_long_side:
        scale = float(max_long_side) / float(max(h, w))
        bgr = cv2.resize(
            bgr,
            (max(32, int(round(w * scale))), max(32, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    return bgr


def _detect_card_bbox_and_skew(bgr: np.ndarray) -> tuple[tuple[int, int, int, int], float]:
    """
    Finds the physical card bounding box `(x0, y0, x1, y1)` on a dark or white scanner platen
    and estimates physical skew angle in degrees (`0.0` = upright/90-aligned, `>3.5` = skewed).
    """
    h, w = bgr.shape[:2]
    if h < 32 or w < 32:
        return (0, 0, w, h), 0.0

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    hsv_bdr = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    border_pixels = np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])
    border_sat = np.concatenate([hsv_bdr[0, :, 1], hsv_bdr[-1, :, 1], hsv_bdr[:, 0, 1], hsv_bdr[:, -1, 1]])
    bg_med = float(np.median(border_pixels))
    is_neutral_scanner_platen = bool(float(np.median(border_sat)) < 26.0 and (bg_med <= 45.0 or bg_med >= 246.0))

    skew_deg = 0.0
    x0, y0, x1, y1 = 0, 0, w, h

    # Detect foreground mask ONLY against a neutral dark or pure-white scanner platen
    # (never eat an already-cropped card's colored or off-white physical border!)
    best_cnt = None
    best_area = 0.0
    img_area = float(w * h)
    if is_neutral_scanner_platen:
        diff = np.abs(gray.astype(np.float32) - bg_med)
        fg_mask = (diff > 22.0).astype(np.uint8) * 255
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)

        contours, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            area = float(cv2.contourArea(cnt))
            if area > best_area and area >= 0.18 * img_area:
                best_area = area
                best_cnt = cnt

    if best_cnt is not None and best_area < 0.97 * img_area:
        bx, by, bw, bh = cv2.boundingRect(best_cnt)
        x0, y0, x1, y1 = int(bx), int(by), int(bx + bw), int(by + bh)
        rect = cv2.minAreaRect(best_cnt)
        raw_ang = abs(float(rect[2])) % 90.0
        skew_deg = min(raw_ang, 90.0 - raw_ang)
    else:
        # Check dominant straight edge tilt via HoughLinesP when card fills frame
        edges = cv2.Canny(gray, 50, 150)
        lines = cv2.HoughLinesP(
            edges,
            1.0,
            np.pi / 180.0,
            threshold=max(24, min(w, h) // 4),
            minLineLength=max(24, min(w, h) // 3),
            maxLineGap=8,
        )
        if lines is not None and len(lines) >= 2:
            tilts: list[float] = []
            weights: list[float] = []
            for ln in lines[:, 0, :]:
                dx = float(ln[2] - ln[0])
                dy = float(ln[3] - ln[1])
                length = float(np.hypot(dx, dy))
                if length < 20.0:
                    continue
                ang = abs(float(np.degrees(np.arctan2(dy, dx)))) % 90.0
                tilt = min(ang, 90.0 - ang)
                if tilt <= 25.0:
                    tilts.append(tilt)
                    weights.append(length)
            if tilts:
                order = np.argsort(tilts)
                # Weighted median tilt
                cum_w = np.cumsum(np.asarray(weights)[order])
                med_idx = int(np.searchsorted(cum_w, 0.5 * cum_w[-1]))
                skew_deg = float(np.asarray(tilts)[order][min(med_idx, len(tilts) - 1)])

    # Trim 1.5% outer sleeve/holder edge margin ONLY when an actual platen crop occurred
    if best_cnt is not None and best_area < 0.94 * img_area:
        cw = max(1, x1 - x0)
        ch = max(1, y1 - y0)
        pad_x = int(round(cw * 0.015))
        pad_y = int(round(ch * 0.015))
        if cw - 2 * pad_x >= 24 and ch - 2 * pad_y >= 32:
            x0 += pad_x
            x1 -= pad_x
            y0 += pad_y
            y1 -= pad_y

    return (x0, y0, x1, y1), round(float(skew_deg), 3)


def detect_scan_quality_anomaly(
    front_card_bgr: np.ndarray,
    back_card_bgr: Optional[np.ndarray] = None,
    *,
    skew_deg: float = 0.0,
    explicit_flags: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Evaluates whether a scan has glare washout, significant skew (>3.5°), or severe blur
    that must keep it isolated as a standalone flagged row rather than merging into a stack.
    """
    ef = explicit_flags if isinstance(explicit_flags, dict) else {}
    reasons: list[str] = []

    if bool(ef.get("is_glared")) or bool(ef.get("glare_detected")):
        reasons.append("glare_hotspot")
    if bool(ef.get("is_skewed")) or float(ef.get("skew_deg", skew_deg) or 0.0) > 3.5:
        reasons.append(f"skew({max(skew_deg, float(ef.get('skew_deg', 0.0) or 0.0)):.1f}deg)")
    if bool(ef.get("is_blurry")):
        reasons.append("blurry_scan")

    if skew_deg > 3.5 and not any(r.startswith("skew") for r in reasons):
        reasons.append(f"skew({skew_deg:.1f}deg)")

    h, w = front_card_bgr.shape[:2]
    if h >= 32 and w >= 32:
        # Strictly interior artwork region [20%:80%, 20%:80%] (ignores PVC rims & white outer card borders)
        iy0, iy1 = int(round(h * 0.20)), int(round(h * 0.80))
        ix0, ix1 = int(round(w * 0.20)), int(round(w * 0.80))
        inner = front_card_bgr[iy0:iy1, ix0:ix1]
        if inner.size > 0:
            hsv = cv2.cvtColor(inner, cv2.COLOR_BGR2HSV)
            v_ch = hsv[:, :, 2]
            s_ch = hsv[:, :, 1]
            p25_v = float(np.percentile(v_ch, 25))
            med_v = float(np.median(v_ch))
            # Blown-out pure-white glare pixels inside a non-white card artwork interior
            blown = ((v_ch >= 248) & (s_ch <= 15)).astype(np.uint8)
            blown_ratio = float(np.mean(blown))
            if p25_v < 210.0 and med_v < 225.0 and blown_ratio >= 0.045:
                # Confirm contiguous glare blob >= 2.5% of inner artwork
                num_lbl, _, stats, _ = cv2.connectedComponentsWithStats(blown, connectivity=8)
                max_blob_ratio = 0.0
                inner_px = float(inner.shape[0] * inner.shape[1])
                for lbl_i in range(1, num_lbl):
                    max_blob_ratio = max(max_blob_ratio, float(stats[lbl_i, cv2.CC_STAT_AREA]) / inner_px)
                if max_blob_ratio >= 0.025 and "glare_hotspot" not in reasons:
                    reasons.append(f"glare_hotspot({max_blob_ratio * 100:.1f}%)")

            # Severe blur check (only when image has real contrast/edges that were blurred)
            norm_gray = cv2.cvtColor(cv2.resize(inner, (192, 256), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
            g_std = float(np.std(norm_gray))
            lap_var = float(cv2.Laplacian(norm_gray, cv2.CV_64F).var())
            if g_std >= 12.0 and lap_var < 12.0 and "blurry_scan" not in reasons:
                reasons.append(f"blurry_scan(lap={lap_var:.1f})")

    return {
        "is_anomaly": len(reasons) > 0,
        "reasons": reasons,
        "reason": "; ".join(reasons),
        "skew_deg": skew_deg,
    }


# ==============================================================================
# 3. 4-SIGNAL SIGNATURE EXTRACTION & PAIRWISE COMPATIBILITY
# ==============================================================================
def _compute_dhash64(gray_img: np.ndarray) -> np.ndarray:
    small = cv2.resize(gray_img, (9, 8), interpolation=cv2.INTER_AREA)
    return (small[:, 1:] > small[:, :-1]).astype(np.uint8).reshape(-1)


def _dhash_similarity(h1: np.ndarray, h2: np.ndarray) -> float:
    if h1.shape != h2.shape or h1.size == 0:
        return 0.0
    diff_bits = int(np.count_nonzero(h1 != h2))
    return 1.0 - (float(diff_bits) / float(h1.size))


def _cosine_sim(v1: Optional[np.ndarray], v2: Optional[np.ndarray]) -> float:
    if v1 is None or v2 is None or v1.size == 0 or v2.size == 0 or v1.shape != v2.shape:
        return 0.0
    a = np.nan_to_num(np.asarray(v1, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    b = np.nan_to_num(np.asarray(v2, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    n1 = float(np.linalg.norm(a))
    n2 = float(np.linalg.norm(b))
    if n1 <= 1e-8 or n2 <= 1e-8:
        return 0.0
    return float(np.clip(np.dot(a, b) / (n1 * n2), -1.0, 1.0))


def _normalized_patch_ncc(p1: Optional[np.ndarray], p2: Optional[np.ndarray]) -> float:
    if p1 is None or p2 is None or p1.shape != p2.shape or p1.size == 0:
        return 0.0
    p1_f = np.nan_to_num(np.asarray(p1, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    p2_f = np.nan_to_num(np.asarray(p2, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    a = p1_f - float(np.mean(p1_f))
    b = p2_f - float(np.mean(p2_f))
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-5 and nb <= 1e-5:
        return 1.0
    if na <= 1e-5 or nb <= 1e-5:
        return 0.0
    return float(np.clip(np.dot(a.ravel(), b.ravel()) / (na * nb), -1.0, 1.0))


def _count_text_stroke_transitions(strip_gray: np.ndarray) -> int:
    """
    Counts horizontal high-frequency ink transitions across a Card-# or CMP strip.
    Solid bars/borders have <= 4 transitions; real printed text / `putText` glyphs have >= 10.
    """
    if strip_gray is None or strip_gray.size == 0:
        return 0
    gx = np.abs(np.diff(strip_gray.astype(np.int16), axis=1))
    col_active = (np.max(gx, axis=0) >= 28).astype(np.int8)
    transitions = int(np.count_nonzero(np.diff(col_active) != 0))
    return transitions


def extract_ocr_stack_tokens(ocr_signals: Optional[dict[str, Any]]) -> dict[str, str]:
    """Extracts canonical `(card_number, cmp_code, print_run)` from Stage-1 OCR dict or text."""
    if not isinstance(ocr_signals, dict) or not ocr_signals:
        return {"card_number": "", "cmp_code": "", "print_run": ""}

    cnum = canonical_stack_card_number(
        ocr_signals.get("card_number")
        or ocr_signals.get("Card_Number")
        or ocr_signals.get("pre_card_number")
        or ""
    )
    cmp_code = str(ocr_signals.get("cmp_code") or ocr_signals.get("detected_cmp_code") or "").strip().upper()
    pr_val = format_print_run(ocr_signals.get("print_run") or ocr_signals.get("Print_Run") or "")

    raw_blobs: list[str] = []
    for k in ("raw_text", "text", "OCR_Signals", "top_center_text", "cmp_text"):
        v = ocr_signals.get(k)
        if isinstance(v, str) and v.strip():
            raw_blobs.append(v)
    for lk in ("full_lines", "back_single_pass_lines", "lines", "ocr_lines", "header_norm", "corner_zoom"):
        lv = ocr_signals.get(lk)
        if isinstance(lv, (list, tuple)):
            raw_blobs.extend(str(x) for x in lv if str(x or "").strip())

    joined = "\n".join(raw_blobs)
    if joined:
        if not cmp_code:
            m_cmp = _CMP_TOKEN_RE.search(joined)
            if m_cmp:
                cmp_code = m_cmp.group(0).upper()
        if not pr_val:
            m_ser = _SERIAL_STAMP_RE.search(joined)
            if m_ser:
                denom = int(m_ser.group(2))
                if 1 <= denom <= 2030 and denom not in (1990, 1991, 2020, 2021, 2022, 2023, 2024):
                    pr_val = format_print_run(str(denom))
        if not cnum:
            m_alnum = _ALNUM_CNUM_TOKEN_RE.search(joined)
            if m_alnum:
                tok = m_alnum.group(1).upper()
                if not tok.startswith(("CMP", "PKG")):
                    cnum = canonical_stack_card_number(tok)
            if not cnum:
                m_cn = _CNUM_EXPLICIT_RE.search(joined)
                if m_cn:
                    cnum = canonical_stack_card_number(m_cn.group(1))

    return {"card_number": cnum, "cmp_code": cmp_code, "print_run": pr_val}


def _tight_crop_and_portrait_normalize_bgr(
    bgr: np.ndarray,
    *,
    holder_type: str = "auto",
    source_hint: str = "",
) -> tuple[np.ndarray, float]:
    """
    Stage-0 Inner-Card Cropper & Portrait Orientation Normalizer:
      1. Strips `TL_*` toploader PVC rims (portrait & landscape, up to 18%+ pocket depth)
         and `PS_*` penny-sleeve halos via `locate_inner_card_in_toploader`.
      2. Falls back to `_detect_card_bbox_and_skew` on raw scans.
      3. Rotates landscape (`w > h`) cards `90° CW` into canonical portrait (`h >= w`) aspect
         before perceptual/vector hashing (paired with `180°`-symmetric matching in
         `are_signatures_stack_compatible` so `0°/90°/180°/270°` copies stack deterministically!).
    """
    card_bgr = bgr
    skew_deg = 0.0
    stripped = False
    try:
        from Core.parallel_inference import locate_inner_card_in_toploader

        rgb_from_bgr = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        tl_bgr = locate_inner_card_in_toploader(rgb_from_bgr, holder_type=holder_type, source_hint=source_hint)
        tl_raw = locate_inner_card_in_toploader(bgr, holder_type=holder_type, source_hint=source_hint)
        best_tl = tl_raw if float(tl_raw.get("pvc_blue_fraction", 0.0)) > float(tl_bgr.get("pvc_blue_fraction", 0.0)) + 0.05 else tl_bgr
        if best_tl.get("holder_stripped") or best_tl.get("is_toploader"):
            bx1, by1, bx2, by2 = best_tl["box_px"]
            cand_tl = bgr[max(0, by1) : min(bgr.shape[0], by2), max(0, bx1) : min(bgr.shape[1], bx2)]
            if cand_tl.size > 0:
                card_bgr = cand_tl
                stripped = True
    except Exception:
        stripped = False

    if not stripped:
        (x0, y0, x1, y1), skew_deg = _detect_card_bbox_and_skew(bgr)
        cand = bgr[y0:y1, x0:x1]
        if cand.size > 0:
            card_bgr = cand

    if card_bgr.shape[1] > card_bgr.shape[0]:
        card_bgr = cv2.rotate(card_bgr, cv2.ROTATE_90_CLOCKWISE)

    return np.ascontiguousarray(card_bgr), float(skew_deg)


def _extract_orientation_spatial_features(
    f_card_portrait: np.ndarray,
    b_card_portrait: Optional[np.ndarray],
) -> dict[str, Any]:
    """Extracts orientation-dependent spatial features for `0°` or `180°` portrait alignment."""
    f_norm = cv2.resize(f_card_portrait, (240, 336), interpolation=cv2.INTER_AREA)
    f_gray = cv2.cvtColor(f_norm, cv2.COLOR_BGR2GRAY)
    f_lab = cv2.cvtColor(f_norm, cv2.COLOR_BGR2LAB).astype(np.float32)

    sy0, sy1 = int(round(336 * 0.14)), int(round(336 * 0.86))
    sx0, sx1 = int(round(240 * 0.14)), int(round(240 * 0.86))
    subj_bgr = f_norm[sy0:sy1, sx0:sx1]
    subj_small = cv2.resize(subj_bgr, (24, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    subj_centered = subj_small - np.mean(subj_small, axis=(0, 1), keepdims=True)
    subj_vec_local = np.concatenate([subj_centered.ravel(), (subj_small / 255.0).ravel() * 35.0]).astype(np.float32)
    n_sv = float(np.linalg.norm(subj_vec_local))
    if n_sv > 1e-6:
        subj_vec_local = subj_vec_local / n_sv

    front_dhash = _compute_dhash64(cv2.cvtColor(subj_bgr, cv2.COLOR_BGR2GRAY))
    patch_grid_8x12 = cv2.resize(f_lab, (8, 12), interpolation=cv2.INTER_AREA)

    proto_subj_vec: Optional[np.ndarray] = None
    proto_finish_vec: Optional[np.ndarray] = None
    try:
        from Core.prototype_composites import extract_card_dual_vectors as _extract_dual_vecs

        dual = _extract_dual_vecs(f_card_portrait, b_card_portrait)
        if isinstance(dual, dict):
            sv_raw = dual.get("subject_vec")
            fv_raw = dual.get("finish_vec")
            if sv_raw is not None:
                proto_subj_vec = np.asarray(sv_raw, dtype=np.float32).ravel()
            if fv_raw is not None:
                proto_finish_vec = np.asarray(fv_raw, dtype=np.float32).ravel()
    except Exception:
        pass

    back_dhash: Optional[np.ndarray] = None
    back_layout_vec: Optional[np.ndarray] = None
    back_lab_med: Optional[np.ndarray] = None
    back_top_strip: Optional[np.ndarray] = None
    back_cmp_strip: Optional[np.ndarray] = None
    b_norm: Optional[np.ndarray] = None
    has_visual_text_anchor = False

    if b_card_portrait is not None and b_card_portrait.size > 0:
        b_norm = cv2.resize(b_card_portrait, (240, 336), interpolation=cv2.INTER_AREA)
        b_gray = cv2.cvtColor(b_norm, cv2.COLOR_BGR2GRAY)
        b_lab = cv2.cvtColor(b_norm, cv2.COLOR_BGR2LAB).astype(np.float32)
        back_dhash = _compute_dhash64(b_gray)
        b_small = cv2.resize(b_gray, (16, 24), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
        b_small_norm = float(np.linalg.norm(b_small))
        back_layout_vec = (b_small / b_small_norm) if b_small_norm > 1e-6 else b_small
        back_lab_med = np.median(b_lab[24:312, 20:220].reshape(-1, 3), axis=0)

        back_top_strip = b_gray[int(336 * 0.02) : int(336 * 0.20), int(240 * 0.05) : int(240 * 0.95)]
        back_cmp_strip = b_gray[int(336 * 0.83) : int(336 * 0.98), int(240 * 0.05) : int(240 * 0.95)]
        top_strokes = _count_text_stroke_transitions(back_top_strip)
        cmp_strokes = _count_text_stroke_transitions(back_cmp_strip)
        has_visual_text_anchor = (top_strokes >= 10) or (cmp_strokes >= 10)

    front_top_strip = f_gray[int(336 * 0.02) : int(336 * 0.18), int(240 * 0.08) : int(240 * 0.92)]
    if not has_visual_text_anchor and _count_text_stroke_transitions(front_top_strip) >= 12:
        has_visual_text_anchor = True

    return {
        "f_norm": f_norm,
        "b_norm": b_norm,
        "f_lab": f_lab,
        "subj_vec": subj_vec_local,
        "proto_subj_vec": proto_subj_vec,
        "proto_finish_vec": proto_finish_vec,
        "front_dhash": front_dhash,
        "patch_grid_8x12": patch_grid_8x12,
        "back_dhash": back_dhash,
        "back_layout_vec": back_layout_vec,
        "back_lab_med": back_lab_med,
        "front_top_strip": front_top_strip,
        "back_top_strip": back_top_strip,
        "back_cmp_strip": back_cmp_strip,
        "has_visual_text_anchor": has_visual_text_anchor,
    }


def extract_copy_stack_signature(
    front_source: Any,
    back_source: Any = None,
    *,
    ocr_signals: Optional[dict[str, Any]] = None,
    explicit_quality_flags: Optional[dict[str, Any]] = None,
    holder_type: str = "auto",
    source_hint: str = "",
) -> dict[str, Any]:
    """
    Computes the 4-Signal Copy-Stacking signature for a single card scan pair
    after tight-cropping the inner physical card (`0%` PVC/sleeve rim) and normalizing
    orientation to portrait (`0°` + precomputed `alt_180` polarity):
      (a) Cropped inner-card Front perceptual dHash + `Subject` vector + `8x12` local patch grid
      (b) Inner-Border `Finish_Vec` color/chroma/texture stats (`0.8%..4.5%` physical border ring)
      (c) Back layout structural vector + dHash + back cardboard LAB tint
      (d) Stage-1 `Card # + CMP` OCR tokens + high-res Card-# & CMP pixel strip templates
    """
    if not source_hint and isinstance(front_source, (str, Path)):
        source_hint = str(front_source)
    front_bgr = _to_bgr_array(front_source, max_long_side=512)
    back_bgr = _to_bgr_array(back_source, max_long_side=512) if back_source is not None else None

    if front_bgr is None:
        return {"valid": False, "quality": {"is_anomaly": True, "reason": "missing_front_image", "reasons": ["missing_front_image"]}}

    f_card, f_skew = _tight_crop_and_portrait_normalize_bgr(
        front_bgr,
        holder_type=holder_type,
        source_hint=source_hint,
    )
    b_card: Optional[np.ndarray] = None
    b_skew = 0.0
    if back_bgr is not None:
        b_hint = str(back_source) if isinstance(back_source, (str, Path)) else source_hint
        b_card, b_skew = _tight_crop_and_portrait_normalize_bgr(
            back_bgr,
            holder_type=holder_type,
            source_hint=b_hint,
        )

    quality = detect_scan_quality_anomaly(
        f_card,
        b_card,
        skew_deg=max(f_skew, b_skew),
        explicit_flags=explicit_quality_flags,
    )

    sp_0 = _extract_orientation_spatial_features(f_card, b_card)
    f_card_180 = cv2.rotate(f_card, cv2.ROTATE_180)
    b_card_180 = cv2.rotate(b_card, cv2.ROTATE_180) if (b_card is not None and b_card.size > 0) else None
    sp_180 = _extract_orientation_spatial_features(f_card_180, b_card_180)

    f_norm = sp_0["f_norm"]
    f_lab = sp_0["f_lab"]
    f_hsv = cv2.cvtColor(f_norm, cv2.COLOR_BGR2HSV).astype(np.float32)

    # Signal (b): Inner-Border Finish_Vec (1.0%..4.8% ring inside tight-cropped physical card edge)
    H, W = 336, 240
    in_o_y, in_i_y = max(2, int(round(H * 0.010))), int(round(H * 0.048))
    in_o_x, in_i_x = max(2, int(round(W * 0.010))), int(round(W * 0.048))
    ring_mask = np.zeros((H, W), dtype=bool)
    ring_mask[in_o_y : H - in_o_y, in_o_x : W - in_o_x] = True
    ring_mask[in_i_y : H - in_i_y, in_i_x : W - in_i_x] = False

    ring_lab = f_lab[ring_mask]
    ring_hsv = f_hsv[ring_mask]
    lab_med = np.median(ring_lab, axis=0)
    chroma = np.hypot(ring_lab[:, 1] - 128.0, ring_lab[:, 2] - 128.0)
    chroma_med = float(np.median(chroma))
    chroma_p85 = float(np.percentile(chroma, 85))
    med_v = float(np.median(ring_hsv[:, 2]))
    v_std = float(np.std(ring_hsv[:, 2]))

    h_hist, _ = np.histogram(ring_hsv[:, 0], bins=18, range=(0.0, 180.0), density=False)
    s_hist, _ = np.histogram(ring_hsv[:, 1], bins=12, range=(0.0, 256.0), density=False)
    v_hist, _ = np.histogram(ring_hsv[:, 2], bins=12, range=(0.0, 256.0), density=False)
    # 3-tap smoothing prevents artificial bin-boundary cliffs from minor ±6–12 L* shimmer
    _k3 = np.array([0.25, 0.50, 0.25], dtype=np.float32)
    h_hist = np.convolve(h_hist.astype(np.float32), _k3, mode="same")
    s_hist = np.convolve(s_hist.astype(np.float32), _k3, mode="same")
    v_hist = np.convolve(v_hist.astype(np.float32), _k3, mode="same")
    finish_hist = np.concatenate([h_hist, s_hist, v_hist]).astype(np.float32)
    fh_norm = float(np.linalg.norm(finish_hist))
    if fh_norm > 1e-6:
        finish_hist = finish_hist / fh_norm

    ocr_toks = extract_ocr_stack_tokens(ocr_signals)
    has_ocr_anchor = bool(ocr_toks["card_number"] or ocr_toks["cmp_code"])
    has_visual_text_anchor = bool(sp_0["has_visual_text_anchor"] or sp_180["has_visual_text_anchor"])

    alt_180_payload = {k: v for k, v in sp_180.items() if k != "f_lab"}
    return {
        "valid": True,
        "quality": quality,
        "f_norm": f_norm,
        "b_norm": sp_0["b_norm"],
        "subj_vec": sp_0["subj_vec"],
        "proto_subj_vec": sp_0["proto_subj_vec"],
        "front_dhash": sp_0["front_dhash"],
        "patch_grid_8x12": sp_0["patch_grid_8x12"],
        "finish_vec": finish_hist,
        "proto_finish_vec": sp_0["proto_finish_vec"],
        "border_lab_med": lab_med,
        "border_chroma_med": chroma_med,
        "border_chroma_p85": chroma_p85,
        "border_med_v": med_v,
        "border_v_std": v_std,
        "back_dhash": sp_0["back_dhash"],
        "back_layout_vec": sp_0["back_layout_vec"],
        "back_lab_med": sp_0["back_lab_med"],
        "front_top_strip": sp_0["front_top_strip"],
        "back_top_strip": sp_0["back_top_strip"],
        "back_cmp_strip": sp_0["back_cmp_strip"],
        "ocr_tokens": ocr_toks,
        "has_ocr_anchor": has_ocr_anchor,
        "has_visual_text_anchor": has_visual_text_anchor,
        "alt_180": alt_180_payload,
    }


def _phase_correlate_align_bgr(
    ref_bgr: Optional[np.ndarray],
    mov_bgr: Optional[np.ndarray],
    *,
    max_dx: float = 52.0,
    max_dy: float = 56.0,
    roi_frac: float = 0.14,
) -> tuple[Optional[np.ndarray], tuple[float, float]]:
    """
    Translates `mov_bgr` onto `ref_bgr` via `cv2.phaseCorrelate` on interior artwork
    to absorb `±5–8mm` physical card slide inside PVC toploaders.
    """
    if ref_bgr is None or mov_bgr is None or ref_bgr.shape != mov_bgr.shape or ref_bgr.size == 0:
        return None, (0.0, 0.0)
    H, W = ref_bgr.shape[:2]
    rf = float(np.clip(roi_frac, 0.02, 0.25))
    y0, y1 = int(round(H * rf)), int(round(H * (1.0 - rf)))
    x0, x1 = int(round(W * rf)), int(round(W * (1.0 - rf)))
    ref_g = cv2.cvtColor(ref_bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY).astype(np.float32)
    mov_g = cv2.cvtColor(mov_bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY).astype(np.float32)
    ref_g = ref_g - float(np.mean(ref_g))
    mov_g = mov_g - float(np.mean(mov_g))
    try:
        hann = cv2.createHanningWindow((ref_g.shape[1], ref_g.shape[0]), cv2.CV_32F)
        (dx, dy), resp = cv2.phaseCorrelate(ref_g, mov_g, window=hann)
    except Exception:
        return None, (0.0, 0.0)
    min_resp = 0.12 if (abs(dx) > 28.0 or abs(dy) > 36.0) else 0.05
    if not (np.isfinite(dx) and np.isfinite(dy)) or float(resp) < min_resp:
        return None, (0.0, 0.0)
    if abs(dx) > max_dx or abs(dy) > max_dy or (abs(dx) < 0.75 and abs(dy) < 0.75):
        return None, (float(dx), float(dy))
    M = np.array([[1.0, 0.0, -float(dx)], [0.0, 1.0, -float(dy)]], dtype=np.float32)
    warped = cv2.warpAffine(mov_bgr, M, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return warped, (float(dx), float(dy))


def _aligned_strip_max_ncc(
    ref_strip: Optional[np.ndarray],
    mov_strip: Optional[np.ndarray],
    *,
    pad_x: int = 3,
    pad_y: int = 2,
) -> float:
    """Computes peak normalized cross-correlation over a tiny `±3x±2px` sub-pixel rounding window."""
    if ref_strip is None or mov_strip is None or ref_strip.shape != mov_strip.shape:
        return 0.0
    sh, sw = ref_strip.shape[:2]
    if sh < (2 * pad_y + 8) or sw < (2 * pad_x + 16):
        return _normalized_patch_ncc(ref_strip, mov_strip)
    tmpl = ref_strip[pad_y : sh - pad_y, pad_x : sw - pad_x].astype(np.float32)
    src = mov_strip.astype(np.float32)
    if float(np.std(tmpl)) <= 1e-4 and float(np.std(src)) <= 1e-4:
        return 1.0
    if float(np.std(tmpl)) <= 1e-4 or float(np.std(src)) <= 1e-4:
        return 0.0
    try:
        res = cv2.matchTemplate(src, tmpl, cv2.TM_CCOEFF_NORMED)
        return float(np.max(res))
    except Exception:
        return _normalized_patch_ncc(ref_strip, mov_strip)


def _check_front_spatial_alignment(sig_a: dict[str, Any], view_b: dict[str, Any]) -> tuple[bool, str]:
    subj_sim = _cosine_sim(sig_a["subj_vec"], view_b["subj_vec"])
    f_dhash_sim = _dhash_similarity(sig_a["front_dhash"], view_b["front_dhash"])
    patch_max_diff = float(np.max(np.abs(sig_a["patch_grid_8x12"] - view_b["patch_grid_8x12"])))
    p_subj_ok = True
    if sig_a["proto_subj_vec"] is not None and view_b.get("proto_subj_vec") is not None:
        p_subj_ok = _cosine_sim(sig_a["proto_subj_vec"], view_b["proto_subj_vec"]) >= MIN_SUBJECT_VEC_SIM

    if (
        subj_sim >= MIN_SUBJECT_VEC_SIM
        and p_subj_ok
        and f_dhash_sim >= MIN_FRONT_DHASH_SIM
        and patch_max_diff <= MAX_PATCH_8X12_L1_DIFF
    ):
        return True, "front_matched"

    # Attempt `cv2.phaseCorrelate` translation alignment for `±5–8mm` card slide inside PVC toploaders
    aligned_b, shift_xy = _phase_correlate_align_bgr(sig_a.get("f_norm"), view_b.get("f_norm"))
    if aligned_b is not None and sig_a.get("f_norm") is not None:
        ref_f = sig_a["f_norm"]
        H_f, W_f = ref_f.shape[:2]
        dx_f, dy_f = float(shift_xy[0]), float(shift_xy[1])
        # Compute aligned subject similarity strictly on the valid non-replicated overlap interior
        sy0 = max(int(round(H_f * 0.14)), int(round(max(0.0, -dy_f))) + 4)
        sy1 = min(int(round(H_f * 0.86)), H_f - int(round(max(0.0, dy_f))) - 4)
        sx0 = max(int(round(W_f * 0.14)), int(round(max(0.0, -dx_f))) + 4)
        sx1 = min(int(round(W_f * 0.86)), W_f - int(round(max(0.0, dx_f))) - 4)
        if sy1 - sy0 >= 48 and sx1 - sx0 >= 36:
            ref_ov = ref_f[sy0:sy1, sx0:sx1]
            mov_ov = aligned_b[sy0:sy1, sx0:sx1]
            r_sm = cv2.resize(ref_ov, (24, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
            m_sm = cv2.resize(mov_ov, (24, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
            r_vec = np.concatenate([(r_sm - np.mean(r_sm, axis=(0, 1), keepdims=True)).ravel(), (r_sm / 255.0).ravel() * 35.0])
            m_vec = np.concatenate([(m_sm - np.mean(m_sm, axis=(0, 1), keepdims=True)).ravel(), (m_sm / 255.0).ravel() * 35.0])
            al_subj_sim = _cosine_sim(r_vec, m_vec)
            al_dhash_sim = _dhash_similarity(
                _compute_dhash64(cv2.cvtColor(ref_ov, cv2.COLOR_BGR2GRAY)),
                _compute_dhash64(cv2.cvtColor(mov_ov, cv2.COLOR_BGR2GRAY)),
            )
            r_lab_ov = cv2.resize(cv2.cvtColor(ref_ov, cv2.COLOR_BGR2LAB).astype(np.float32), (6, 8), interpolation=cv2.INTER_AREA)
            m_lab_ov = cv2.resize(cv2.cvtColor(mov_ov, cv2.COLOR_BGR2LAB).astype(np.float32), (6, 8), interpolation=cv2.INTER_AREA)
            # Compare chromatic a*/b* strictly and allow mild L* shimmer on aligned interior patches
            al_ab_diff = float(np.max(np.abs(r_lab_ov[:, :, 1:] - m_lab_ov[:, :, 1:])))
            al_l_diff = float(np.max(np.abs(r_lab_ov[:, :, 0] - m_lab_ov[:, :, 0])))
            if (
                al_subj_sim >= MIN_ALIGNED_SUBJECT_VEC_SIM
                and al_dhash_sim >= MIN_ALIGNED_FRONT_DHASH_SIM
                and al_ab_diff <= 14.0
                and al_l_diff <= MAX_ALIGNED_PATCH_8X12_L1_DIFF
            ):
                return True, f"front_matched_aligned(dx={dx_f:.1f},dy={dy_f:.1f},sim={al_subj_sim:.4f})"
            return False, f"subject_vec_aligned_low({al_subj_sim:.4f},dhash={al_dhash_sim:.4f},ab={al_ab_diff:.1f},l={al_l_diff:.1f})"

    if subj_sim < MIN_SUBJECT_VEC_SIM:
        return False, f"subject_vec_below_0.96({subj_sim:.4f})"
    if not p_subj_ok:
        return False, "proto_subject_vec_below_0.96"
    if f_dhash_sim < MIN_FRONT_DHASH_SIM:
        return False, f"front_dhash_low({f_dhash_sim:.4f})"
    return False, f"patch_8x12_delta_high({patch_max_diff:.2f})"


def _check_back_spatial_alignment(sig_a: dict[str, Any], view_b: dict[str, Any]) -> tuple[bool, str]:
    if sig_a["back_dhash"] is None or view_b.get("back_dhash") is None:
        return True, "no_back"

    def _eval_back_metrics(
        b_top_b: Optional[np.ndarray],
        b_cmp_b: Optional[np.ndarray],
        b_dhash_b: np.ndarray,
        b_lay_b: np.ndarray,
        b_lab_b: np.ndarray,
        *,
        aligned: bool = False,
    ) -> tuple[bool, str]:
        min_strip = MIN_ALIGNED_STRIP_NCC_SIM if aligned else MIN_STRIP_NCC_SIM
        min_dhash = MIN_ALIGNED_BACK_DHASH_SIM if aligned else MIN_BACK_DHASH_SIM
        min_lay = MIN_ALIGNED_BACK_LAYOUT_SIM if aligned else MIN_BACK_LAYOUT_SIM
        if sig_a["back_top_strip"] is not None and b_top_b is not None:
            if (
                _count_text_stroke_transitions(sig_a["back_top_strip"]) >= 8
                or _count_text_stroke_transitions(b_top_b) >= 8
            ):
                if _normalized_patch_ncc(sig_a["back_top_strip"], b_top_b) < min_strip:
                    return False, "back_card_number_strip_mismatch"
        if sig_a["back_cmp_strip"] is not None and b_cmp_b is not None:
            if (
                _count_text_stroke_transitions(sig_a["back_cmp_strip"]) >= 8
                or _count_text_stroke_transitions(b_cmp_b) >= 8
            ):
                if _normalized_patch_ncc(sig_a["back_cmp_strip"], b_cmp_b) < min_strip:
                    return False, "back_cmp_strip_mismatch"
        b_dhash_sim = _dhash_similarity(sig_a["back_dhash"], b_dhash_b)
        if b_dhash_sim < min_dhash:
            return False, f"back_dhash_mismatch({b_dhash_sim:.4f})"
        b_lay_sim = _cosine_sim(sig_a["back_layout_vec"], b_lay_b)
        if b_lay_sim < min_lay:
            return False, f"back_layout_mismatch({b_lay_sim:.4f})"
        b_ab_diff = float(np.max(np.abs(sig_a["back_lab_med"][1:] - b_lab_b[1:])))
        b_l_diff = abs(float(sig_a["back_lab_med"][0] - b_lab_b[0]))
        if b_ab_diff > MAX_BACK_AB_DIFF or b_l_diff > MAX_BACK_LAB_DIFF:
            return False, f"back_tint_mismatch(ab={b_ab_diff:.2f},l={b_l_diff:.2f})"
        return True, "back_matched"

    ok_raw, rsn_raw = _eval_back_metrics(
        view_b.get("back_top_strip"),
        view_b.get("back_cmp_strip"),
        view_b["back_dhash"],
        view_b.get("back_layout_vec"),
        view_b["back_lab_med"],
        aligned=False,
    )
    if ok_raw:
        return True, rsn_raw

    # Retry after full-card `cv2.phaseCorrelate` shift alignment on `b_norm` (`roi_frac=0.04` includes header + CMP!)
    aligned_back, shift_xy = _phase_correlate_align_bgr(sig_a.get("b_norm"), view_b.get("b_norm"), roi_frac=0.04)
    if aligned_back is not None and sig_a.get("b_norm") is not None:
        ref_b = sig_a["b_norm"]
        H_b, W_b = ref_b.shape[:2]
        dx_b, dy_b = float(shift_xy[0]), float(shift_xy[1])
        ox0 = max(int(round(W_b * 0.05)), int(round(max(0.0, -dx_b))) + 3)
        ox1 = min(int(round(W_b * 0.95)), W_b - int(round(max(0.0, dx_b))) - 3)
        oy0 = max(int(round(H_b * 0.02)), int(round(max(0.0, -dy_b))) + 2)
        oy1 = min(int(round(H_b * 0.98)), H_b - int(round(max(0.0, dy_b))) - 2)

        if oy1 - oy0 >= 64 and ox1 - ox0 >= 48:
            ref_b_gray = cv2.cvtColor(ref_b, cv2.COLOR_BGR2GRAY)
            al_b_gray = cv2.cvtColor(aligned_back, cv2.COLOR_BGR2GRAY)
            ref_b_lab = cv2.cvtColor(ref_b, cv2.COLOR_BGR2LAB).astype(np.float32)
            al_b_lab = cv2.cvtColor(aligned_back, cv2.COLOR_BGR2LAB).astype(np.float32)

            top_y1 = min(oy1, max(oy0 + 18, int(round(H_b * 0.20))))
            cmp_y0 = max(oy0, min(oy1 - 18, int(round(H_b * 0.83))))
            ref_top_ov = ref_b_gray[oy0:top_y1, ox0:ox1]
            al_top_ov = al_b_gray[oy0:top_y1, ox0:ox1]
            if (
                _count_text_stroke_transitions(ref_top_ov) >= 8
                or _count_text_stroke_transitions(al_top_ov) >= 8
            ):
                if _aligned_strip_max_ncc(ref_top_ov, al_top_ov) < MIN_ALIGNED_STRIP_NCC_SIM:
                    return False, "back_card_number_strip_mismatch"

            ref_cmp_ov = ref_b_gray[cmp_y0:oy1, ox0:ox1]
            al_cmp_ov = al_b_gray[cmp_y0:oy1, ox0:ox1]
            if (
                _count_text_stroke_transitions(ref_cmp_ov) >= 8
                or _count_text_stroke_transitions(al_cmp_ov) >= 8
            ):
                if _aligned_strip_max_ncc(ref_cmp_ov, al_cmp_ov) < MIN_ALIGNED_STRIP_NCC_SIM:
                    return False, "back_cmp_strip_mismatch"

            ref_ov_g = ref_b_gray[oy0:oy1, ox0:ox1]
            al_ov_g = al_b_gray[oy0:oy1, ox0:ox1]
            b_dhash_sim = _dhash_similarity(_compute_dhash64(ref_ov_g), _compute_dhash64(al_ov_g))
            if b_dhash_sim < MIN_ALIGNED_BACK_DHASH_SIM:
                return False, f"back_dhash_mismatch({b_dhash_sim:.4f})"

            r_sm = cv2.resize(ref_ov_g, (16, 24), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
            a_sm = cv2.resize(al_ov_g, (16, 24), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
            b_lay_sim = _cosine_sim(r_sm, a_sm)
            if b_lay_sim < MIN_ALIGNED_BACK_LAYOUT_SIM:
                return False, f"back_layout_mismatch({b_lay_sim:.4f})"

            r_lab_med = np.median(ref_b_lab[oy0:oy1, ox0:ox1].reshape(-1, 3), axis=0)
            a_lab_med = np.median(al_b_lab[oy0:oy1, ox0:ox1].reshape(-1, 3), axis=0)
            b_ab_diff = float(np.max(np.abs(r_lab_med[1:] - a_lab_med[1:])))
            b_l_diff = abs(float(r_lab_med[0] - a_lab_med[0]))
            if b_ab_diff > MAX_BACK_AB_DIFF or b_l_diff > MAX_BACK_LAB_DIFF:
                return False, f"back_tint_mismatch(ab={b_ab_diff:.2f},l={b_l_diff:.2f})"
            return True, "back_matched_aligned"

    return False, rsn_raw


def _check_spatial_pair_alignment(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> tuple[bool, str]:
    """Checks Front (`0°` or `180°`) and Back (`0°` or `180°`) spatial alignment across duplex scan polarities."""
    alt_b = sig_b.get("alt_180") if isinstance(sig_b.get("alt_180"), dict) else None
    f_ok, f_rsn = _check_front_spatial_alignment(sig_a, sig_b)
    if not f_ok and alt_b is not None:
        f_ok, _ = _check_front_spatial_alignment(sig_a, alt_b)
    if not f_ok:
        return False, f_rsn

    b_ok, b_rsn = _check_back_spatial_alignment(sig_a, sig_b)
    if not b_ok and alt_b is not None:
        b_ok, _ = _check_back_spatial_alignment(sig_a, alt_b)
    if not b_ok:
        return False, b_rsn
    return True, "spatial_matched"


def are_signatures_stack_compatible(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> tuple[bool, str]:
    """
    Evaluates strict 4-Signal Copy-Stacking compatibility between leader `sig_a` and candidate `sig_b`,
    supporting orientation-normalized `0°/90°/180°/270°` copies (`0°` + `alt_180` polarity) and
    `cv2.phaseCorrelate` translation alignment (`±5mm` toploader slide).
    Returns `(compatible: bool, reason: str)`.
    """
    if not sig_a.get("valid") or not sig_b.get("valid"):
        return False, "invalid_signature"
    if sig_a["quality"]["is_anomaly"] or sig_b["quality"]["is_anomaly"]:
        return False, "scan_quality_anomaly"

    # Signal (d): Stage-1 `Card # + CMP` token match (positive anchor required!)
    tok_a = sig_a["ocr_tokens"]
    tok_b = sig_b["ocr_tokens"]
    if sig_a["has_ocr_anchor"] or sig_b["has_ocr_anchor"]:
        if tok_a["card_number"] != tok_b["card_number"]:
            return False, f"card_number_mismatch({tok_a['card_number']}!={tok_b['card_number']})"
        if tok_a["cmp_code"] and tok_b["cmp_code"] and tok_a["cmp_code"] != tok_b["cmp_code"]:
            return False, f"cmp_mismatch({tok_a['cmp_code']}!={tok_b['cmp_code']})"
        if tok_a["print_run"] != tok_b["print_run"]:
            return False, f"print_run_mismatch({tok_a['print_run']}!={tok_b['print_run']})"
    elif not (sig_a["has_visual_text_anchor"] and sig_b["has_visual_text_anchor"]):
        return False, "missing_card_num_cmp_anchor"

    if (sig_a["back_dhash"] is None) != (sig_b["back_dhash"] is None):
        return False, "single_vs_double_sided_mismatch"

    # Signal (b): Orientation-invariant Inner-Border Finish_Vec color/chroma/luminance match
    ab_diff = float(np.max(np.abs(sig_a["border_lab_med"][1:] - sig_b["border_lab_med"][1:])))
    l_diff = abs(float(sig_a["border_lab_med"][0] - sig_b["border_lab_med"][0]))
    chroma_med_diff = abs(float(sig_a["border_chroma_med"]) - float(sig_b["border_chroma_med"]))
    chroma_p85_diff = abs(float(sig_a["border_chroma_p85"]) - float(sig_b["border_chroma_p85"]))
    med_v_diff = abs(float(sig_a.get("border_med_v", 128.0)) - float(sig_b.get("border_med_v", 128.0)))
    v_std_diff = abs(float(sig_a["border_v_std"]) - float(sig_b["border_v_std"]))

    if ab_diff > MAX_BORDER_AB_CHANNEL_DIFF:
        return False, f"border_ab_chroma_diff({ab_diff:.2f})"
    if l_diff > MAX_BORDER_LAB_CHANNEL_DIFF or med_v_diff >= RESTACK_MAX_DELTA_MED_V:
        return False, f"border_lightness_diff(l={l_diff:.2f},v={med_v_diff:.2f})"
    if chroma_med_diff > MAX_BORDER_CHROMA_MED_DIFF:
        return False, f"border_chroma_med_diff({chroma_med_diff:.2f})"
    if chroma_p85_diff > MAX_BORDER_CHROMA_P85_DIFF:
        return False, f"border_chroma_p85_diff({chroma_p85_diff:.2f})"
    if v_std_diff > MAX_BORDER_V_STD_DIFF:
        return False, f"border_v_std_texture_diff({v_std_diff:.2f})"

    fin_sim = _cosine_sim(sig_a["finish_vec"], sig_b["finish_vec"])
    same_neutral_chroma = bool(ab_diff <= 4.5 and chroma_med_diff <= 4.5 and v_std_diff <= 10.0)
    min_fin = 0.72 if same_neutral_chroma else (MIN_FINISH_VEC_SIM_NEUTRAL_CHROMA if (ab_diff <= 4.5 and chroma_med_diff <= 4.5) else MIN_FINISH_VEC_SIM)
    if fin_sim < min_fin:
        return False, f"finish_vec_mismatch({fin_sim:.4f})"
    if sig_a["proto_finish_vec"] is not None and sig_b["proto_finish_vec"] is not None:
        p_fin_sim = _cosine_sim(sig_a["proto_finish_vec"], sig_b["proto_finish_vec"])
        min_pfin = 0.78 if same_neutral_chroma else (0.88 if (ab_diff <= 4.5 and chroma_med_diff <= 4.5) else 0.94)
        if p_fin_sim < min_pfin:
            return False, f"proto_finish_vec_mismatch({p_fin_sim:.4f})"

    # Signals (a), (c) & pixel strips: check Front (0°/180°) and Back (0°/180°) spatial alignment
    ok_sp, rsn_sp = _check_spatial_pair_alignment(sig_a, sig_b)
    if ok_sp:
        return True, "matched_all_4_signals"
    return False, rsn_sp


def make_stack_id(batch_name: str, leader_sku: str, suffix: str = "") -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "", sanitize_filename_part(batch_name or "batch"))[:12] or "batch"
    sku_clean = re.sub(r"[^A-Za-z0-9]+", "", str(leader_sku or "0"))
    if suffix:
        return f"stk_{slug}_{sku_clean}_{suffix}"
    return f"stk_{slug}_{sku_clean}"


def _extract_cached_stage0_sig(it: dict[str, Any]) -> dict[str, Any]:
    f_src = it.get("front") if it.get("front") is not None else (it.get("front_img") if it.get("front_img") is not None else it.get("front_path"))
    b_src = it.get("back") if it.get("back") is not None else (it.get("back_img") if it.get("back_img") is not None else it.get("back_path"))
    cache_key: Optional[tuple[str, int, str, int]] = None
    if isinstance(f_src, (str, Path)) and not it.get("ocr_signals") and not it.get("quality_flags"):
        try:
            fp = Path(f_src)
            f_mt = int(fp.stat().st_mtime_ns) if fp.is_file() else 0
            b_str = str(b_src) if isinstance(b_src, (str, Path)) else ""
            b_mt = int(Path(b_src).stat().st_mtime_ns) if (isinstance(b_src, (str, Path)) and Path(b_src).is_file()) else 0
            if f_mt > 0:
                cache_key = (str(fp.resolve()), f_mt, b_str, b_mt)
                cached = _STAGE0_SIG_CACHE.get(cache_key)
                if cached is not None:
                    return cached
        except Exception:
            cache_key = None

    sig = extract_copy_stack_signature(
        f_src,
        b_src,
        ocr_signals=it.get("ocr_signals"),
        explicit_quality_flags=it.get("quality_flags"),
        holder_type=str(it.get("holder_type") or "auto"),
        source_hint=str(it.get("source_hint") or (f_src if isinstance(f_src, (str, Path)) else "")),
    )
    if cache_key is not None and sig.get("valid"):
        if len(_STAGE0_SIG_CACHE) >= 2048:
            _STAGE0_SIG_CACHE.clear()
        _STAGE0_SIG_CACHE[cache_key] = sig
    return sig


def cluster_batch_copy_stacks(
    items: Sequence[dict[str, Any]],
    *,
    batch_name: str = "Batch",
    existing_leaders: Optional[Sequence[dict[str, Any]]] = None,
    out_updated_existing_stacks: Optional[dict[str, int]] = None,
) -> list[dict[str, Any]]:
    """
    Stage-0 Copy-Stacker: preserves exact input `scan_index` / contiguous `sku` physical order
    while grouping 4-signal-identical copies into Copy Stacks (`leader` + `member`s) across the
    ENTIRE `batch_name` (including any `existing_leaders` already staged/processed in SQLite!).

    Each input dict in `items` may contain:
      - `sku` / `preassigned_sku` (str)
      - `scan_index` (int, defaults to position 0..N-1)
      - `front` / `front_path` / `front_img`
      - `back` / `back_path` / `back_img`
      - `ocr_signals` (optional dict)
      - `quality_flags` (optional dict)
      - `excluded_identities` (optional list/str)
    Returns a list of assignment dicts in exact input order with:
      `scan_index`, `sku`, `stack_id`, `stack_role`, `stack_seq`, `stack_count`,
      `leader_sku`, `leader_scan_index`, `quality_anomaly`, `quality_reason`, `excluded_identities`.
    """
    sigs: list[dict[str, Any]] = [_extract_cached_stage0_sig(it) for it in items]

    # Seed greedy leader pool from ALL existing batch-wide Stack Leaders (not just current micro-slice!)
    leader_clusters: list[dict[str, Any]] = []
    for ex_l in (existing_leaders or ()):
        if not isinstance(ex_l, dict):
            continue
        ex_sid = str(ex_l.get("stack_id") or "").strip()
        ex_sku = str(ex_l.get("sku") or ex_l.get("preassigned_sku") or "").strip()
        if not ex_sid or not ex_sku:
            continue
        ex_excl = parse_excluded_identities(ex_l.get("excluded_identities"))
        if ex_excl:
            continue
        ex_sig = ex_l.get("sig") if isinstance(ex_l.get("sig"), dict) else _extract_cached_stage0_sig(ex_l)
        if not ex_sig.get("valid") or ex_sig["quality"]["is_anomaly"]:
            continue
        base_cnt = max(1, int(ex_l.get("stack_count") or ex_l.get("existing_count") or 1))
        leader_clusters.append(
            {
                "stack_id": ex_sid,
                "leader_sku": ex_sku,
                "leader_scan_index": int(ex_l.get("scan_index", 0) or 0),
                "leader_sig": ex_sig,
                "allow_members": True,
                "is_existing": True,
                "existing_count": base_cnt,
                "member_indices": [],
            }
        )

    item_cluster_idx: list[int] = []
    for idx, (it, sig) in enumerate(zip(items, sigs)):
        sku_s = str(it.get("sku") or it.get("preassigned_sku") or f"{idx + 1:07d}").strip()
        excl = parse_excluded_identities(it.get("excluded_identities"))
        matched_c_idx: Optional[int] = None

        if sig.get("valid") and not sig["quality"]["is_anomaly"] and not excl:
            for c_idx, cluster in enumerate(leader_clusters):
                if not cluster["allow_members"]:
                    continue
                ok, _ = are_signatures_stack_compatible(cluster["leader_sig"], sig)
                if ok:
                    matched_c_idx = c_idx
                    break

        if matched_c_idx is None:
            new_c_idx = len(leader_clusters)
            leader_clusters.append(
                {
                    "stack_id": make_stack_id(batch_name, sku_s),
                    "leader_sku": sku_s,
                    "leader_scan_index": int(it.get("scan_index", idx)),
                    "leader_sig": sig,
                    "allow_members": bool(sig.get("valid") and not sig["quality"]["is_anomaly"] and not excl),
                    "is_existing": False,
                    "existing_count": 0,
                    "member_indices": [idx],
                }
            )
            item_cluster_idx.append(new_c_idx)
        else:
            leader_clusters[matched_c_idx]["member_indices"].append(idx)
            item_cluster_idx.append(matched_c_idx)

    if isinstance(out_updated_existing_stacks, dict):
        for cluster in leader_clusters:
            if cluster.get("is_existing") and cluster["member_indices"]:
                out_updated_existing_stacks[cluster["stack_id"]] = int(cluster["existing_count"]) + len(cluster["member_indices"])

    # Emit stack assignments in exact physical scan order
    assignments: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        sku_s = str(it.get("sku") or it.get("preassigned_sku") or f"{idx + 1:07d}").strip()
        s_idx = int(it.get("scan_index", idx))
        cluster = leader_clusters[item_cluster_idx[idx]]
        members = cluster["member_indices"]
        base_existing = int(cluster.get("existing_count") or 0)
        seq_1based = base_existing + members.index(idx) + 1
        total_cnt = base_existing + len(members)
        role = "leader" if (seq_1based == 1 and not cluster.get("is_existing")) else "member"
        q_info = sigs[idx]["quality"]
        excl = parse_excluded_identities(it.get("excluded_identities"))
        assignments.append(
            {
                "scan_index": s_idx,
                "scan_order": s_idx + 1,
                "sku": sku_s,
                "stack_id": cluster["stack_id"],
                "stack_role": role,
                "stack_seq": seq_1based,
                "stack_count": total_cnt,
                "leader_sku": cluster["leader_sku"],
                "leader_scan_index": cluster["leader_scan_index"],
                "joined_existing_stack": bool(cluster.get("is_existing")),
                "quality_anomaly": bool(q_info["is_anomaly"]),
                "quality_reason": str(q_info["reason"] or ""),
                "excluded_identities": excl,
                "excluded_identities_json": serialize_excluded_identities(excl),
                "ocr_tokens": dict(sigs[idx].get("ocr_tokens") or {}),
            }
        )
    return assignments


def build_member_manifest_and_meta_from_leader(
    leader_manifest_row: dict[str, Any],
    leader_item_meta: Optional[dict[str, Any]],
    *,
    member_sku: str,
    member_scan_index: int,
    stack_id: str,
    stack_seq: int,
    stack_count: int,
    member_front_file: str,
    member_back_file: str,
    member_corners_file: str = "",
    member_preview_f_rel: str = "",
    member_preview_b_rel: str = "",
    member_raw_front_path: str = "",
    member_raw_back_path: str = "",
    member_source_key: str = "",
    member_grade_info: Optional[dict[str, str]] = None,
    member_excluded_identities: Optional[Sequence[dict[str, Any]]] = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """
    Propagates confirmed Stage-2 identity metadata from a Stack Leader to a Stack Member while
    100% preserving the member's unique SKU, `_F`/`_B`/`_C` files, and independent Stage-3 grade/centering.
    """
    m_row = {str(k): str(v if v is not None else "") for k, v in leader_manifest_row.items()}
    m_row["SKU"] = str(member_sku)
    m_row["Scan_Order"] = str(int(member_scan_index) + 1)
    m_row["Stack_ID"] = str(stack_id)
    m_row["Stack_Role"] = "member"
    m_row["Stack_Seq"] = str(int(stack_seq))
    m_row["Stack_Count"] = str(int(stack_count))
    m_row["Excluded_Identities"] = serialize_excluded_identities(member_excluded_identities)
    m_row["Front_File"] = str(member_front_file)
    m_row["Back_File"] = str(member_back_file)
    m_row["Corners_File"] = str(member_corners_file)
    if member_source_key:
        m_row["Source_PDF"] = str(member_source_key)

    # Reset or apply ONLY member's own independent Stage-3 grade/centering (NEVER copy leader's centering/grade!)
    indep_grades = member_grade_info or {}
    for g_col in (
        "Est_Grade",
        "Est_PSA",
        "Est_BGS",
        "Centering_LR",
        "Centering_TB",
        "Sub_Centering",
        "Sub_Corners",
        "Sub_Edges",
        "Sub_Surface",
    ):
        m_row[g_col] = str(indep_grades.get(g_col, "") or "")
    m_row["Grading_Notes"] = str(
        indep_grades.get("Grading_Notes")
        or ("Graded slab — raw pre-grading skipped" if m_row.get("Is_Graded") == "True" else "Stage-1 Fast ID (grading deferred)")
    )
    if not m_row.get("Est_PSA"):
        m_row["Stage2_Status"] = ""

    base_meta = dict(leader_item_meta or {})
    m_meta = {
        **base_meta,
        "sku": str(member_sku),
        "scan_index": int(member_scan_index),
        "queue_order": int(member_scan_index) + 1,
        "stack_id": str(stack_id),
        "stack_role": "member",
        "stack_seq": int(stack_seq),
        "stack_count": int(stack_count),
        "excluded_identities": parse_excluded_identities(member_excluded_identities),
        "unknown_card": str(m_row.get("Unknown_Card") or "False").strip().lower() == "true",
        "preview_f_path": str(member_preview_f_rel),
        "preview_b_path": str(member_preview_b_rel),
        "raw_front_path": str(member_raw_front_path),
        "raw_back_path": str(member_raw_back_path),
        "deferred_front_file": str(member_front_file),
        "deferred_back_file": str(member_back_file),
        "stage2_status": "",
    }
    return m_row, m_meta


def _extract_post_stage2_finish_descriptor(
    batch_dir: Path,
    row: dict[str, str],
    meta: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Extracts tight-cropped inner-border `Finish_Vec` + CIELAB/chroma stats for Pass-2 Stack Consolidation."""
    from Core.prototype_composites import extract_card_dual_vectors

    cands: list[tuple[Path, int]] = []
    for rel_k in (
        str(row.get("Front_File") or "").strip(),
        str(meta.get("deferred_front_file") or "").strip(),
        str(meta.get("preview_f_path") or "").strip(),
        f"_previews/{str(row.get('SKU') or '').strip()}_F.webp",
    ):
        if rel_k:
            p = Path(rel_k) if Path(rel_k).is_absolute() else (batch_dir / rel_k)
            if p.is_file():
                cands.append((p, 0))
    raw_fp = str(meta.get("raw_front_path") or "").strip()
    if raw_fp and Path(raw_fp).is_file():
        cands.append((Path(raw_fp), int(meta.get("front_rotation_cw", 0) or 0) % 360))

    if not cands:
        return None
    src_p, rot_cw = cands[0]
    bgr = _to_bgr_array(src_p, max_long_side=512)
    if bgr is None:
        return None
    if rot_cw == 90:
        bgr = cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
    elif rot_cw == 180:
        bgr = cv2.rotate(bgr, cv2.ROTATE_180)
    elif rot_cw == 270:
        bgr = cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)

    holder_hint = str(meta.get("holder_type") or row.get("Holder_Type") or "auto")
    tight_bgr, _ = _tight_crop_and_portrait_normalize_bgr(
        bgr,
        holder_type=holder_hint,
        source_hint=str(src_p),
    )
    dual = extract_card_dual_vectors(tight_bgr, clean_reference=False)
    f_vec = np.asarray(dual["finish_vec"], dtype=np.float32).ravel()
    fn = float(np.linalg.norm(f_vec))
    if fn > 1e-6:
        f_vec = f_vec / fn
    bst = dual.get("border_stats") or {}
    return {
        "finish_vec": f_vec,
        "med_chroma": float(bst.get("med_chroma", 0.0)),
        "p85_chroma": float(bst.get("p85_chroma", 0.0)),
        "lab_mean": np.array(
            [
                float(bst.get("mean_l", 128.0)),
                float(bst.get("mean_a", 128.0)),
                float(bst.get("mean_b", 128.0)),
            ],
            dtype=np.float32,
        ),
    }


def _extract_fast_border_finish_guard_stats(
    batch_dir: Path,
    row: dict[str, str],
    meta: dict[str, Any],
) -> Optional[dict[str, float]]:
    """
    Fast (`~1–2ms` per uncached `.webp`, `<0.01ms` cached) tight-cropped inner-border
    `Finish_Vec` color/luminance guard stats (`med_chroma`, `med_v`, `lab_a`, `lab_b`)
    for unconfirmed rows in `recompute_batch_copy_stacks`.
    """
    sku_s = str(row.get("SKU") or "").strip()
    cands: list[tuple[Path, int]] = []
    # Prefer fast `.webp` preview first so 650-card re-stacks complete in <150ms!
    for rel_k in (
        str(meta.get("preview_f_path") or "").strip(),
        f"_previews/{sku_s}_F.webp" if sku_s else "",
        str(row.get("Front_File") or "").strip(),
        str(meta.get("deferred_front_file") or "").strip(),
    ):
        if rel_k:
            p = Path(rel_k) if Path(rel_k).is_absolute() else (batch_dir / rel_k)
            if p.is_file():
                cands.append((p, 0))
    raw_fp = str(meta.get("raw_front_path") or "").strip()
    if raw_fp and Path(raw_fp).is_file():
        cands.append((Path(raw_fp), int(meta.get("front_rotation_cw", 0) or 0) % 360))

    if not cands:
        return None
    src_p, rot_cw = cands[0]
    try:
        mtime_ns = int(src_p.stat().st_mtime_ns)
    except OSError:
        mtime_ns = 0

    # 1. Check persisted metadata cache
    persisted = meta.get("stack_finish_guard")
    if (
        isinstance(persisted, dict)
        and int(persisted.get("mtime_ns") or -1) == mtime_ns
        and int(persisted.get("rot_cw") or 0) == rot_cw
        and "med_chroma" in persisted
        and "med_v" in persisted
    ):
        return {
            "mtime_ns": float(mtime_ns),
            "rot_cw": float(rot_cw),
            "med_chroma": float(persisted["med_chroma"]),
            "med_v": float(persisted["med_v"]),
            "lab_a": float(persisted.get("lab_a", 128.0)),
            "lab_b": float(persisted.get("lab_b", 128.0)),
        }

    # 2. Check process-RAM cache
    ck = (str(src_p.resolve()), mtime_ns, rot_cw)
    cached = _FINISH_GUARD_MEM_CACHE.get(ck)
    if cached is not None:
        return cached

    bgr = _to_bgr_array(src_p, max_long_side=420)
    if bgr is None:
        return None
    if rot_cw == 90:
        bgr = cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
    elif rot_cw == 180:
        bgr = cv2.rotate(bgr, cv2.ROTATE_180)
    elif rot_cw == 270:
        bgr = cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)

    holder_hint = str(meta.get("holder_type") or row.get("Holder_Type") or "auto")
    tight_bgr, _ = _tight_crop_and_portrait_normalize_bgr(
        bgr,
        holder_type=holder_hint,
        source_hint=str(src_p),
    )
    ih, iw = tight_bgr.shape[:2]
    if ih < 24 or iw < 24:
        return None

    hsv = cv2.cvtColor(tight_bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    lab = cv2.cvtColor(tight_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    rm = np.zeros((ih, iw), dtype=bool)
    oy, iy = max(2, int(round(ih * 0.012))), max(4, int(round(ih * 0.048)))
    ox, ix = max(2, int(round(iw * 0.012))), max(4, int(round(iw * 0.048)))
    rm[oy : ih - oy, ox : iw - ox] = True
    rm[iy : ih - iy, ix : iw - ix] = False
    if not np.any(rm):
        rm[:, :] = True

    ring_lab = lab[rm]
    ring_hsv = hsv[rm]
    chroma = np.hypot(ring_lab[:, 1] - 128.0, ring_lab[:, 2] - 128.0)
    stats = {
        "mtime_ns": float(mtime_ns),
        "rot_cw": float(rot_cw),
        "med_chroma": round(float(np.median(chroma)), 3),
        "med_v": round(float(np.median(ring_hsv[:, 2])), 3),
        "lab_a": round(float(np.median(ring_lab[:, 1])), 3),
        "lab_b": round(float(np.median(ring_lab[:, 2])), 3),
    }
    if len(_FINISH_GUARD_MEM_CACHE) >= 4096:
        _FINISH_GUARD_MEM_CACHE.clear()
    _FINISH_GUARD_MEM_CACHE[ck] = stats
    return stats


def _resolve_batch_dir_for_restack(
    batch_name: str,
    batches_dir: Optional[Path | str] = None,
    batch_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    if batch_dir is not None:
        p = Path(batch_dir)
        if p.is_dir():
            return p
    import Core.config as _cfg_cs

    roots: list[Path] = []
    if batches_dir is not None:
        roots.append(Path(batches_dir))
    else:
        roots.append(Path(_cfg_cs.get_live_set_library_root()) / "Unprocessed_Cards" / "Batches")
        if getattr(_cfg_cs, "BATCHES_DIR", None):
            b_cfg = Path(_cfg_cs.BATCHES_DIR)
            if b_cfg not in roots:
                roots.append(b_cfg)

    clean_bn = str(batch_name or "").strip()
    san_bn = sanitize_filename_part(clean_bn)
    for root in roots:
        if not root.is_dir():
            continue
        for cand in (clean_bn, san_bn, clean_bn.replace(" ", "_"), clean_bn.replace("_", " ")):
            if cand and (root / cand).is_dir():
                return root / cand
        if san_bn:
            try:
                for d in root.iterdir():
                    if d.is_dir() and sanitize_filename_part(d.name) == san_bn:
                        return d
            except OSError:
                pass
    return None


def _sync_restacked_rows_to_sqlite(
    batch_name: str,
    folder_name: str,
    live_by_sku: dict[str, dict[str, str]],
    live_meta: dict[str, Any],
    touched_skus: Sequence[str],
    *,
    db_path: Optional[Path | str] = None,
) -> None:
    """Syncs updated stack assignments into `scan_card_items` using WAL/NORMAL/busy_timeout=5000."""
    if not touched_skus:
        return
    try:
        import sqlite3
        from Core.global_scan_queue import resolve_queue_db_path

        eff_db = resolve_queue_db_path(Path(db_path) if db_path is not None else None)
        if not eff_db.is_file():
            return
        conn = sqlite3.connect(str(eff_db), timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_card_items'"
            ).fetchone()
            if has_tbl is None:
                return
            name_aliases = list(
                dict.fromkeys(
                    [
                        n
                        for n in (
                            batch_name,
                            folder_name,
                            sanitize_filename_part(batch_name),
                            batch_name.replace("_", " "),
                            folder_name.replace("_", " "),
                        )
                        if str(n or "").strip()
                    ]
                )
            )
            ph = ",".join("?" for _ in name_aliases)
            with conn:
                for sk in touched_skus:
                    r = live_by_sku.get(sk)
                    if r is None:
                        continue
                    im = live_meta.get(sk) if isinstance(live_meta.get(sk), dict) else {}
                    st_id = str(r.get("Stack_ID") or im.get("stack_id") or "")
                    st_role = str(r.get("Stack_Role") or im.get("stack_role") or "leader")
                    try:
                        st_seq = int(r.get("Stack_Seq") or im.get("stack_seq") or 1)
                    except Exception:
                        st_seq = 1
                    try:
                        st_cnt = int(r.get("Stack_Count") or im.get("stack_count") or 1)
                    except Exception:
                        st_cnt = 1
                    excl_json = str(r.get("Excluded_Identities") or "[]") or "[]"
                    unk_int = 1 if str(r.get("Unknown_Card") or "").strip().lower() in ("true", "1", "yes") else 0
                    conn.execute(
                        f"""
                        UPDATE scan_card_items
                        SET stack_id = ?,
                            stack_role = ?,
                            stack_seq = ?,
                            stack_count = ?,
                            excluded_identities_json = ?,
                            unknown_card = ?,
                            manifest_row_json = ?,
                            item_metadata_json = ?
                        WHERE batch_name IN ({ph}) AND UPPER(TRIM(preassigned_sku)) = ?
                        """,
                        (
                            st_id,
                            st_role,
                            st_seq,
                            st_cnt,
                            excl_json,
                            unk_int,
                            json.dumps(r, ensure_ascii=False),
                            json.dumps(im, ensure_ascii=False, default=str),
                            *name_aliases,
                            sk.strip().upper(),
                        ),
                    )
        finally:
            conn.close()
    except Exception:
        pass


def recompute_batch_copy_stacks(
    batch_name: str,
    *,
    respect_detached: bool = True,
    skip_manual_override: bool = False,
    batches_dir: Optional[Path | str] = None,
    batch_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    edited_skus_clear_detach: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """
    Fast (`<150ms` for 650 cards, zero re-OCR) batch-wide Copy-Stack recomputation engine (`v0.29.0-beta.4`):
      - Groups cards sharing canonical non-empty, non-`Unknown` `(Set, Subset_Parallel, Card_Number, Player, Print_Run)`.
      - Confirmed cards (`Manual_Override == "True"`) with identical identity merge deterministically (`0ms`).
      - Unconfirmed cards (`Manual_Override != "True"`) require inner-border `Finish_Vec` color/luminance
        compatibility (`ΔMedChroma < 11.5`, `|ΔMedV| < 24.0`, `max(|Δa*|, |Δb*|) < 11.0`) so an unreviewed
        colored parallel is NEVER swallowed into a `[Base]` stack.
      - Strictly respects `Excluded_Identities` and `kick-out` detachments (`Stack_Detached`) for unchanged
        identities when `respect_detached=True`, while clearing stale detachment on explicitly edited SKUs
        (`edited_skus_clear_detach`) whose identity changed.
      - Atomically updates `Batch_Inventory_Manifest.csv` (both uppercase `Stack_*` and any legacy lowercase
        `stack_*` columns), `batch_items_metadata.json`, and SQLite `scan_card_items`.
    """
    t0 = time.perf_counter()
    b_dir = _resolve_batch_dir_for_restack(batch_name, batches_dir=batches_dir, batch_dir=batch_dir)
    if b_dir is None:
        return {
            "ok": False,
            "batch_name": str(batch_name or ""),
            "total_cards": 0,
            "stack_groups": 0,
            "grouped_duplicates": 0,
            "consolidated_stacks": 0,
            "merged_member_skus": [],
            "reason": "batch_not_found",
        }

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    im_p = b_dir / "batch_items_metadata.json"
    if not man_p.is_file():
        return {
            "ok": False,
            "batch_name": str(batch_name or b_dir.name),
            "total_cards": 0,
            "stack_groups": 0,
            "grouped_duplicates": 0,
            "consolidated_stacks": 0,
            "merged_member_skus": [],
            "reason": "manifest_missing",
        }

    eff_batch_name = str(batch_name or b_dir.name)
    clear_detach_set = {str(s).strip() for s in (edited_skus_clear_detach or ()) if str(s or "").strip()}
    lock_p = b_dir / ".manifest_flush.lock"

    # 1. Fast snapshot read under lock
    with interprocess_file_lock(lock_p, timeout=30.0):
        raw_csv = man_p.read_text(encoding="utf-8-sig")
        rdr = csv.DictReader(io.StringIO(raw_csv))
        snap_headers = list(rdr.fieldnames or [])
        snap_rows = [dict(r) for r in rdr]
        snap_meta: dict[str, Any] = {}
        if im_p.is_file():
            try:
                loaded_m = json.loads(im_p.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_m, dict):
                    snap_meta = loaded_m
            except Exception:
                snap_meta = {}

    if not snap_rows:
        return {
            "ok": True,
            "batch_name": eff_batch_name,
            "total_cards": 0,
            "stack_groups": 0,
            "grouped_duplicates": 0,
            "consolidated_stacks": 0,
            "merged_member_skus": [],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def _row_identity_5tuple(r: dict[str, str]) -> Optional[tuple[str, str, str, str, str]]:
        if str(r.get("Unknown_Card") or "").strip().lower() in ("true", "1", "yes"):
            return None
        s_v = normalize_set_name(str(r.get("Set") or "").strip())
        if not s_v or s_v.lower() in ("unknown set", "unknown"):
            return None
        cn_v = canonical_stack_card_number(r.get("Card_Number") or r.get("Card Number"))
        if not cn_v or cn_v == "0":
            return None
        pl_raw = str(r.get("Player") or "").strip()
        pl_n = norm(pl_raw)
        if not pl_n or pl_n in ("UNKNOWNCARD", "UNKNOWNPLAYER", "UNKNOWN"):
            return None
        sub_raw = str(r.get("Subset_Parallel") or r.get("Subset") or "Base").strip() or "Base"
        return (
            canonical_set_key(s_v),
            canonical_subset_key(sub_raw, s_v),
            cn_v,
            pl_n,
            format_print_run(r.get("Print_Run") or r.get("Print Run") or ""),
        )

    def _row_identity_dict(r: dict[str, str]) -> dict[str, str]:
        return {
            "Set": normalize_set_name(str(r.get("Set") or "").strip()),
            "Subset_Parallel": str(r.get("Subset_Parallel") or r.get("Subset") or "Base").strip() or "Base",
            "Card_Number": canonical_stack_card_number(r.get("Card_Number") or r.get("Card Number")),
            "Player": str(r.get("Player") or "").strip(),
        }

    def _is_confirmed_row(r: dict[str, str], m: dict[str, Any]) -> bool:
        return bool(
            str(r.get("Manual_Override") or "").strip().lower() in ("true", "1", "yes")
            or bool(m.get("manual_override"))
        )

    def _is_row_detached_for_current_id(sku_s: str, r: dict[str, str], m: dict[str, Any]) -> bool:
        if skip_manual_override and _is_confirmed_row(r, m):
            return True
        cur_id = _row_identity_dict(r)
        excl_list = parse_excluded_identities(r.get("Excluded_Identities") or m.get("excluded_identities"))
        if excl_list and identity_matches_exclusion(cur_id, excl_list):
            return True
        if not respect_detached:
            return False
        is_det = bool(
            m.get("stack_detached")
            or m.get("kicked_out_of_stack")
            or str(r.get("Stack_Detached") or "").strip().lower() in ("true", "1", "yes")
        )
        if not is_det:
            return False
        det_from = m.get("detached_from_identity")
        if sku_s in clear_detach_set:
            if isinstance(det_from, dict) and identity_matches_exclusion(cur_id, [det_from]):
                return True
            return False
        if isinstance(det_from, dict):
            return identity_matches_exclusion(cur_id, [det_from])
        return True

    def _scan_order_key(r: dict[str, str], fallback_idx: int) -> tuple[int, int, str]:
        try:
            so = int(str(r.get("Scan_Order") or "").strip())
        except Exception:
            so = fallback_idx + 1
        sk = str(r.get("SKU") or "").strip()
        sk_num = int(sk) if sk.isdigit() else 999_999_999
        return (so, sk_num, sk)

    # Identify candidate 5-tuple groups requiring lazy border stats (ONLY unconfirmed rows in groups of >=2!)
    rows_by_sku_snap: dict[str, dict[str, str]] = {}
    snap_groups: dict[tuple[str, str, str, str, str], list[str]] = {}
    for r in snap_rows:
        sk = str(r.get("SKU") or "").strip()
        if not sk:
            continue
        rows_by_sku_snap[sk] = r
        m = snap_meta.get(sk) if isinstance(snap_meta.get(sk), dict) else {}
        if _is_row_detached_for_current_id(sk, r, m):
            continue
        gk = _row_identity_5tuple(r)
        if gk is not None:
            snap_groups.setdefault(gk, []).append(sk)

    skus_needing_guard: set[str] = set()
    for gk, skus in snap_groups.items():
        if len(skus) < 2:
            continue
        has_unconfirmed = any(
            not _is_confirmed_row(
                rows_by_sku_snap[sk],
                snap_meta.get(sk) if isinstance(snap_meta.get(sk), dict) else {},
            )
            for sk in skus
        )
        if has_unconfirmed:
            skus_needing_guard.update(skus)

    # Compute fast inner-border Finish_Vec guard stats OUTSIDE `.manifest_flush.lock`
    guard_stats_by_sku: dict[str, dict[str, float]] = {}
    for sk in skus_needing_guard:
        r_s = rows_by_sku_snap[sk]
        m_s = snap_meta.get(sk) if isinstance(snap_meta.get(sk), dict) else {}
        st_g = _extract_fast_border_finish_guard_stats(b_dir, r_s, m_s)
        if st_g is not None:
            guard_stats_by_sku[sk] = st_g

    # 2. Re-acquire lock, cluster live rows deterministically, and write atomically
    now_ts = time.time()
    touched_skus: list[str] = []
    stack_groups = 0
    grouped_duplicates = 0
    mutated_stacks = 0
    merged_member_skus: list[str] = []
    newly_merged_member_skus: list[str] = []
    total_cards = 0
    live_by_sku_out: dict[str, dict[str, str]] = {}
    live_meta_out: dict[str, Any] = {}

    with interprocess_file_lock(lock_p, timeout=30.0):
        raw_csv_live = man_p.read_text(encoding="utf-8-sig")
        rdr_live = csv.DictReader(io.StringIO(raw_csv_live))
        headers = list(rdr_live.fieldnames or snap_headers)
        for col_req in ("Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"):
            if col_req not in headers:
                headers.append(col_req)
        live_rows = [dict(r) for r in rdr_live]
        total_cards = len(live_rows)
        live_by_sku = {str(r.get("SKU") or "").strip(): r for r in live_rows if str(r.get("SKU") or "").strip()}
        live_meta: dict[str, Any] = {}
        if im_p.is_file():
            try:
                loaded_lm = json.loads(im_p.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_lm, dict):
                    live_meta = loaded_lm
            except Exception:
                live_meta = {}

        # Persist newly computed finish guard stats into metadata so future calls are <5ms
        meta_mutated = False
        for sk, st_g in guard_stats_by_sku.items():
            m_e = live_meta.get(sk)
            if isinstance(m_e, dict):
                if m_e.get("stack_finish_guard") != st_g:
                    m_e["stack_finish_guard"] = st_g
                    meta_mutated = True

        # Clear stale `stack_detached` on explicitly edited SKUs whose identity changed
        for sk in clear_detach_set:
            if sk not in live_by_sku:
                continue
            r_ed = live_by_sku[sk]
            m_ed = live_meta.setdefault(sk, {"sku": sk, "batch_name": eff_batch_name})
            if not _is_row_detached_for_current_id(sk, r_ed, m_ed):
                if m_ed.pop("stack_detached", None) is not None:
                    meta_mutated = True
                if m_ed.pop("kicked_out_of_stack", None) is not None:
                    meta_mutated = True
                if m_ed.pop("detached_from_identity", None) is not None:
                    meta_mutated = True
                if "Stack_Detached" in r_ed and str(r_ed.get("Stack_Detached") or ""):
                    r_ed["Stack_Detached"] = "False"

        ordered_skus = [
            str(r.get("SKU") or "").strip()
            for _, r in sorted(enumerate(live_rows), key=lambda pair: _scan_order_key(pair[1], pair[0]))
            if str(r.get("SKU") or "").strip()
        ]

        # Partition ordered SKUs into standalone vs identity-keyed candidate groups
        clusters: list[list[str]] = []
        id_buckets: dict[tuple[str, str, str, str, str], list[str]] = {}
        for sk in ordered_skus:
            r = live_by_sku[sk]
            m = live_meta.get(sk) if isinstance(live_meta.get(sk), dict) else {}
            if _is_row_detached_for_current_id(sk, r, m):
                clusters.append([sk])
                continue
            gk = _row_identity_5tuple(r)
            if gk is None:
                clusters.append([sk])
                continue
            id_buckets.setdefault(gk, []).append(sk)

        for gk, skus in id_buckets.items():
            if len(skus) == 1:
                clusters.append(skus)
                continue
            sub_clusters: list[list[str]] = []
            for sk in skus:
                r_c = live_by_sku[sk]
                m_c = live_meta.get(sk) if isinstance(live_meta.get(sk), dict) else {}
                c_conf = _is_confirmed_row(r_c, m_c)
                c_guard = guard_stats_by_sku.get(sk) or (m_c.get("stack_finish_guard") if isinstance(m_c.get("stack_finish_guard"), dict) else None)
                c_orig_sid = str(r_c.get("Stack_ID") or m_c.get("stack_id") or "").strip()
                placed = False
                for sc in sub_clusters:
                    l_sk = sc[0]
                    r_l = live_by_sku[l_sk]
                    m_l = live_meta.get(l_sk) if isinstance(live_meta.get(l_sk), dict) else {}
                    l_conf = _is_confirmed_row(r_l, m_l)
                    if l_conf and c_conf:
                        sc.append(sk)
                        placed = True
                        break
                    # At least one row is unconfirmed -> enforce inner-border Finish_Vec color/luminance guard!
                    l_guard = guard_stats_by_sku.get(l_sk) or (m_l.get("stack_finish_guard") if isinstance(m_l.get("stack_finish_guard"), dict) else None)
                    if l_guard is not None and c_guard is not None:
                        d_chroma = abs(float(l_guard["med_chroma"]) - float(c_guard["med_chroma"]))
                        d_v = abs(float(l_guard["med_v"]) - float(c_guard["med_v"]))
                        d_ab = max(
                            abs(float(l_guard.get("lab_a", 128.0)) - float(c_guard.get("lab_a", 128.0))),
                            abs(float(l_guard.get("lab_b", 128.0)) - float(c_guard.get("lab_b", 128.0))),
                        )
                        if (
                            d_chroma < RESTACK_MAX_DELTA_MED_CHROMA
                            and d_v < RESTACK_MAX_DELTA_MED_V
                            and d_ab < RESTACK_MAX_DELTA_LAB_AB
                        ):
                            sc.append(sk)
                            placed = True
                            break
                    elif l_guard is None and c_guard is None:
                        # No image available on disk (synthetic manifest-only test): group only if already same stack
                        l_orig_sid = str(r_l.get("Stack_ID") or m_l.get("stack_id") or "").strip()
                        if c_orig_sid and l_orig_sid and c_orig_sid == l_orig_sid:
                            sc.append(sk)
                            placed = True
                            break
                if not placed:
                    sub_clusters.append([sk])
            clusters.extend(sub_clusters)

        # Assign canonical Stack_ID, Stack_Role, Stack_Seq, Stack_Count cleanly without collisions
        used_stack_ids: set[str] = set()
        csv_mutated = False
        has_lower_cols = {c for c in ("stack_id", "stack_role", "stack_count", "stack_seq") if c in headers}

        for members in clusters:
            leader_sku = members[0]
            leader_row = live_by_sku[leader_sku]
            total_k = len(members)
            if total_k >= 2:
                stack_groups += 1
                grouped_duplicates += total_k - 1
                merged_member_skus.extend(members[1:])

            cand_sid = str(leader_row.get("Stack_ID") or "").strip()
            if not cand_sid or cand_sid in used_stack_ids or (total_k >= 2 and "_ko" in cand_sid):
                cand_sid = make_stack_id(eff_batch_name, leader_sku)
                if cand_sid in used_stack_ids:
                    cand_sid = make_stack_id(eff_batch_name, leader_sku, suffix=f"r{len(used_stack_ids) + 1}")
            used_stack_ids.add(cand_sid)

            cluster_had_change = False
            for idx_m, sk in enumerate(members):
                seq_i = idx_m + 1
                role_s = "leader" if seq_i == 1 else "member"
                r_m = live_by_sku[sk]
                m_ent = live_meta.setdefault(sk, {"sku": sk, "batch_name": eff_batch_name})

                row_changed = (
                    str(r_m.get("Stack_ID") or "").strip() != cand_sid
                    or str(r_m.get("Stack_Role") or "").strip() != role_s
                    or str(r_m.get("Stack_Seq") or "").strip() != str(seq_i)
                    or str(r_m.get("Stack_Count") or "").strip() != str(total_k)
                )
                if has_lower_cols:
                    if (
                        str(r_m.get("stack_id") or "").strip() != cand_sid
                        or str(r_m.get("stack_role") or "").strip() != role_s
                        or str(r_m.get("stack_seq") or "").strip() != str(seq_i)
                        or str(r_m.get("stack_count") or "").strip() != str(total_k)
                    ):
                        row_changed = True

                r_m["Stack_ID"] = cand_sid
                r_m["Stack_Role"] = role_s
                r_m["Stack_Seq"] = str(seq_i)
                r_m["Stack_Count"] = str(total_k)
                if "stack_id" in has_lower_cols:
                    r_m["stack_id"] = cand_sid
                if "stack_role" in has_lower_cols:
                    r_m["stack_role"] = role_s
                if "stack_seq" in has_lower_cols:
                    r_m["stack_seq"] = str(seq_i)
                if "stack_count" in has_lower_cols:
                    r_m["stack_count"] = str(total_k)

                meta_changed_here = (
                    str(m_ent.get("stack_id") or "") != cand_sid
                    or str(m_ent.get("stack_role") or "") != role_s
                    or int(m_ent.get("stack_seq") or 0) != seq_i
                    or int(m_ent.get("stack_count") or 0) != total_k
                )
                m_ent["stack_id"] = cand_sid
                m_ent["stack_role"] = role_s
                m_ent["stack_seq"] = int(seq_i)
                m_ent["stack_count"] = int(total_k)
                m_ent["leader_sku"] = leader_sku
                if row_changed or meta_changed_here:
                    m_ent["stack_updated_at"] = now_ts
                    touched_skus.append(sk)
                    csv_mutated = True
                    meta_mutated = True
                    cluster_had_change = True
                    if role_s == "member":
                        newly_merged_member_skus.append(sk)

            if cluster_had_change and total_k >= 2:
                mutated_stacks += 1

        if csv_mutated:
            out_buf = io.StringIO()
            writer = csv.DictWriter(out_buf, fieldnames=headers, lineterminator="\n", extrasaction="ignore")
            writer.writeheader()
            for r_w in live_rows:
                writer.writerow({h: r_w.get(h, "") for h in headers})
            atomic_write_text(man_p, out_buf.getvalue(), encoding="utf-8-sig")
        if meta_mutated and live_meta:
            atomic_write_text(im_p, json.dumps(live_meta, indent=2, ensure_ascii=False), encoding="utf-8")

        live_by_sku_out = live_by_sku
        live_meta_out = live_meta

    if touched_skus:
        _sync_restacked_rows_to_sqlite(
            eff_batch_name,
            b_dir.name,
            live_by_sku_out,
            live_meta_out,
            touched_skus,
            db_path=db_path,
        )

    return {
        "ok": True,
        "batch_name": eff_batch_name,
        "total_cards": total_cards,
        "stack_groups": stack_groups,
        "grouped_duplicates": grouped_duplicates,
        "mutated_stacks": mutated_stacks,
        "consolidated_stacks": mutated_stacks,
        "merged_member_skus": merged_member_skus,
        "newly_merged_member_skus": newly_merged_member_skus,
        "touched_skus": touched_skus,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def consolidate_post_stage2_copy_stacks(
    batch_dir: Path | str,
    *,
    batch_name: str = "",
    min_finish_sim: float = 0.945,
    max_chroma_diff: float = 8.0,
    max_lab_diff: float = 12.0,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Two-Pass Copy-Stacker — Pass 2 (Post-Stage-2 Stack Consolidation):
      Delegates to `recompute_batch_copy_stacks(..., respect_detached=True, skip_manual_override=True)`
      to group unedited cards sharing canonical `(Set, Subset_Parallel, Card_Number, Player, Print_Run)`
      with inner-border `Finish_Vec` color/luminance compatibility while preserving physical scan order,
      unique SKUs, assets, and grades.
    """
    b_dir = Path(batch_dir)
    if not b_dir.is_dir() or not (b_dir / "Batch_Inventory_Manifest.csv").is_file():
        return {"ok": False, "consolidated_stacks": 0, "merged_member_skus": [], "reason": "manifest_missing"}
    res = recompute_batch_copy_stacks(
        str(batch_name or b_dir.name),
        respect_detached=True,
        skip_manual_override=True,
        batch_dir=b_dir,
        db_path=db_path,
    )
    res["consolidated_stacks"] = int(res.get("mutated_stacks") or 0)
    res["merged_member_skus"] = list(res.get("newly_merged_member_skus") or [])
    res["total_rows"] = int(res.get("total_cards") or 0)
    return res


# ==============================================================================
# v0.29.0-beta.9 GUIDED REVIEW: IDENTITY KEYS, FRONT PRE-SWEEP CLUSTERING &
# POST-APPLY STACK VISUAL RE-VALIDATION
# ==============================================================================
PRE_CLUSTER_MIN_COSINE = 0.94
STACK_VERIFY_MIN_EMBED_SIM_VS_TEMPLATE = 0.80
STACK_VERIFY_MIN_EMBED_SIM_VS_PEER = 0.88
STACK_VERIFY_MAX_BORDER_NORM_DELTA = 1.0

_GUIDED_EMBED_MEM_CACHE: dict[tuple[str, int, str], np.ndarray] = {}


def stack_identity_key(row: Optional[dict[str, Any]]) -> tuple[str, str, str, str]:
    """
    Canonical `(set_key, subset_key, card_number, player_norm)` identity used to compare a card's
    identity with its Copy Stack consensus and to find an existing matching stack to merge into.
    """
    r = row if isinstance(row, dict) else {}
    set_n = normalize_set_name(str(r.get("Set") or ""))
    return (
        canonical_set_key(set_n),
        canonical_subset_key(str(r.get("Subset_Parallel") or "Base"), set_n),
        canonical_stack_card_number(r.get("Card_Number")),
        norm(str(r.get("Player") or "")),
    )


def cluster_front_embeddings(
    vectors: Sequence[Optional[np.ndarray]],
    *,
    min_cosine: float = PRE_CLUSTER_MIN_COSINE,
    id_prefix: str = "pc",
) -> tuple[list[Optional[str]], int]:
    """
    Greedy single-pass leader clustering on L2-normalized front embeddings (scan order preserved —
    clustering NEVER reorders inputs). An item joins the first existing cluster whose centroid
    cosine >= `min_cosine`; otherwise it opens a new cluster. Returns `(pre_cluster_ids, k)` where
    `k` is the number of multi-member (tentative) clusters; singletons get `None`.
    """
    n = len(vectors)
    assign: list[int] = [-1] * n
    centroids: list[np.ndarray] = []
    sums: list[np.ndarray] = []
    counts: list[int] = []
    dim: Optional[int] = None
    for i, v in enumerate(vectors):
        if v is None:
            continue
        vec = np.asarray(v, dtype=np.float32).ravel()
        if dim is None:
            dim = int(vec.shape[0])
        if vec.shape[0] != dim:
            continue
        nv = float(np.linalg.norm(vec))
        if nv <= 1e-8 or not np.isfinite(nv):
            continue
        vec = vec / nv
        best_c, best_s = -1, -2.0
        if centroids:
            sims = np.stack(centroids) @ vec
            best_c = int(np.argmax(sims))
            best_s = float(sims[best_c])
        if best_c >= 0 and best_s >= float(min_cosine):
            assign[i] = best_c
            sums[best_c] = sums[best_c] + vec
            counts[best_c] += 1
            cn = float(np.linalg.norm(sums[best_c]))
            centroids[best_c] = sums[best_c] / (cn if cn > 1e-8 else 1.0)
        else:
            assign[i] = len(centroids)
            centroids.append(vec.copy())
            sums.append(vec.copy())
            counts.append(1)

    out: list[Optional[str]] = [None] * n
    multi = [ci for ci, c in enumerate(counts) if c >= 2]
    label_map = {ci: f"{id_prefix}{k + 1:03d}" for k, ci in enumerate(multi)}
    for i, ci in enumerate(assign):
        if ci in label_map:
            out[i] = label_map[ci]
    return out, len(multi)


def _guided_front_source_path(batch_dir: Path, row: dict[str, Any], meta: dict[str, Any]) -> Optional[Path]:
    sku_s = str(row.get("SKU") or meta.get("sku") or "").strip()
    for rel_k in (
        str(meta.get("preview_f_path") or "").strip(),
        f"_previews/{sku_s}_F.webp" if sku_s else "",
        f"_previews/{sku_s}_F.jpg" if sku_s else "",
        str(row.get("Front_File") or "").strip(),
        str(meta.get("deferred_front_file") or "").strip(),
    ):
        if rel_k:
            p = Path(rel_k) if Path(rel_k).is_absolute() else (Path(batch_dir) / rel_k)
            if p.is_file():
                return p
    raw_fp = str(meta.get("raw_front_path") or "").strip()
    if raw_fp and Path(raw_fp).is_file():
        return Path(raw_fp)
    return None


def _border_norm_delta(ref_st: Optional[dict[str, float]], mem_st: Optional[dict[str, float]]) -> Optional[float]:
    """Normalized border/foil HSV+LAB delta (1.0 == at the restack guard limit)."""
    if not ref_st or not mem_st:
        return None
    try:
        d_chroma = abs(float(ref_st["med_chroma"]) - float(mem_st["med_chroma"])) / RESTACK_MAX_DELTA_MED_CHROMA
        d_v = abs(float(ref_st["med_v"]) - float(mem_st["med_v"])) / RESTACK_MAX_DELTA_MED_V
        d_ab = float(
            np.hypot(
                float(ref_st.get("lab_a", 128.0)) - float(mem_st.get("lab_a", 128.0)),
                float(ref_st.get("lab_b", 128.0)) - float(mem_st.get("lab_b", 128.0)),
            )
        ) / RESTACK_MAX_DELTA_LAB_AB
        return round(float(max(d_chroma, d_v, d_ab)), 4)
    except Exception:
        return None


def _embed_paths_cached(paths: list[Path], embed_fn: Optional[Callable] = None) -> tuple[list[Optional[np.ndarray]], str]:
    """Embeds image paths with a `(path, mtime, backend)` RAM cache; uses one backend for all inputs."""
    if embed_fn is None:
        from Core.neural_vision import embed_front_images_fast as embed_fn  # type: ignore[no-redef]
    keys: list[tuple[str, int]] = []
    for p in paths:
        try:
            keys.append((os.path.normcase(str(Path(p).resolve())), int(Path(p).stat().st_mtime_ns)))
        except OSError:
            keys.append((str(p), 0))
    for backend_try in ("dinov2", "phash"):
        hits = [_GUIDED_EMBED_MEM_CACHE.get((k[0], k[1], backend_try)) for k in keys]
        if hits and all(h is not None for h in hits):
            return list(hits), backend_try
    vecs, backend = embed_fn([str(p) for p in paths])
    if len(_GUIDED_EMBED_MEM_CACHE) > 4096:
        _GUIDED_EMBED_MEM_CACHE.clear()
    for k, v in zip(keys, vecs):
        if v is not None:
            _GUIDED_EMBED_MEM_CACHE[(k[0], k[1], str(backend))] = np.asarray(v, dtype=np.float32)
    return list(vecs), str(backend)


def verify_stack_members_against_reference(
    batch_dir: Path | str,
    members: Sequence[tuple[dict[str, Any], dict[str, Any]]],
    *,
    reference_path: Optional[Path | str] = None,
    reference_is_template: bool = True,
    embed_fn: Optional[Callable] = None,
    min_similarity: Optional[float] = None,
    max_border_delta: float = STACK_VERIFY_MAX_BORDER_NORM_DELTA,
) -> list[dict[str, Any]]:
    """
    Fast visual verification of Copy Stack members vs a new parallel reference front:
      - Front embedding cosine (DINOv2 when available, perceptual-hash fallback; RAM-cached).
      - Inner-border/foil HSV + LAB guard delta (`_extract_fast_border_finish_guard_stats`, cached).
    Returns `[{sku, similarity, border_delta, stack_discrepancy}]`; a member is flagged
    `stack_discrepancy=True` when similarity < threshold OR border delta > `max_border_delta`.
    Members without a readable front are returned with `similarity=None` and not flagged.
    Never raises (returns [] on unexpected errors).
    """
    b_dir = Path(batch_dir)
    try:
        ref_p = Path(reference_path) if reference_path else None
        if ref_p is None or not ref_p.is_file():
            return []
        thr = float(
            min_similarity
            if min_similarity is not None
            else (STACK_VERIFY_MIN_EMBED_SIM_VS_TEMPLATE if reference_is_template else STACK_VERIFY_MIN_EMBED_SIM_VS_PEER)
        )
        mem_paths: list[Optional[Path]] = [_guided_front_source_path(b_dir, r, m) for r, m in members]
        embed_list = [ref_p] + [p for p in mem_paths if p is not None]
        vecs, _backend = _embed_paths_cached(embed_list, embed_fn=embed_fn)
        ref_vec = vecs[0] if vecs else None
        ref_st = _extract_fast_border_finish_guard_stats(b_dir, {"SKU": ""}, {"preview_f_path": str(ref_p)})

        out: list[dict[str, Any]] = []
        vi = 1
        for (row, meta), mp in zip(members, mem_paths):
            sku_s = str(row.get("SKU") or meta.get("sku") or "").strip()
            if mp is None:
                out.append({"sku": sku_s, "similarity": None, "border_delta": None, "stack_discrepancy": False})
                continue
            mv = vecs[vi] if vi < len(vecs) else None
            vi += 1
            sim = _cosine_sim(ref_vec, mv) if (ref_vec is not None and mv is not None) else None
            try:
                mem_st = _extract_fast_border_finish_guard_stats(b_dir, row, meta)
            except Exception:
                mem_st = None
            bd = _border_norm_delta(ref_st, mem_st)
            flagged = bool((sim is not None and sim < thr) or (bd is not None and bd > float(max_border_delta)))
            out.append(
                {
                    "sku": sku_s,
                    "similarity": round(float(sim), 4) if sim is not None else None,
                    "border_delta": bd,
                    "stack_discrepancy": flagged,
                }
            )
        return out
    except Exception:
        return []
