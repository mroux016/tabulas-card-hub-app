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
MIN_FRONT_DHASH_SIM = 0.92
MAX_PATCH_8X12_L1_DIFF = 22.0
MIN_FINISH_VEC_SIM = 0.965
MAX_BORDER_LAB_CHANNEL_DIFF = 6.0
MAX_BORDER_CHROMA_MED_DIFF = 5.5
MAX_BORDER_CHROMA_P85_DIFF = 8.0
MAX_BORDER_V_STD_DIFF = 8.0
MIN_BACK_LAYOUT_SIM = 0.94
MIN_BACK_DHASH_SIM = 0.90
MAX_BACK_LAB_DIFF = 7.5
MIN_STRIP_NCC_SIM = 0.965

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
        if img_or_path.ndim == 2:
            bgr = cv2.cvtColor(img_or_path, cv2.COLOR_GRAY2BGR)
        elif img_or_path.ndim == 3 and img_or_path.shape[2] == 4:
            bgr = cv2.cvtColor(img_or_path, cv2.COLOR_BGRA2BGR)
        elif img_or_path.ndim == 3 and img_or_path.shape[2] == 3:
            bgr = img_or_path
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
        # Inner artwork region [16%:84%, 16%:84%] (avoids normal white outer borders)
        iy0, iy1 = int(round(h * 0.16)), int(round(h * 0.84))
        ix0, ix1 = int(round(w * 0.16)), int(round(w * 0.84))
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
    n1 = float(np.linalg.norm(v1))
    n2 = float(np.linalg.norm(v2))
    if n1 <= 1e-8 or n2 <= 1e-8:
        return 0.0
    return float(np.dot(v1, v2) / (n1 * n2))


def _normalized_patch_ncc(p1: Optional[np.ndarray], p2: Optional[np.ndarray]) -> float:
    if p1 is None or p2 is None or p1.shape != p2.shape or p1.size == 0:
        return 0.0
    a = p1.astype(np.float32) - float(np.mean(p1))
    b = p2.astype(np.float32) - float(np.mean(p2))
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-5 and nb <= 1e-5:
        return 1.0
    if na <= 1e-5 or nb <= 1e-5:
        return 0.0
    return float(np.dot(a.ravel(), b.ravel()) / (na * nb))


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
    v_std = float(np.std(ring_hsv[:, 2]))

    h_hist, _ = np.histogram(ring_hsv[:, 0], bins=18, range=(0.0, 180.0), density=False)
    s_hist, _ = np.histogram(ring_hsv[:, 1], bins=12, range=(0.0, 256.0), density=False)
    v_hist, _ = np.histogram(ring_hsv[:, 2], bins=12, range=(0.0, 256.0), density=False)
    finish_hist = np.concatenate([h_hist, s_hist, v_hist]).astype(np.float32)
    fh_norm = float(np.linalg.norm(finish_hist))
    if fh_norm > 1e-6:
        finish_hist = finish_hist / fh_norm

    ocr_toks = extract_ocr_stack_tokens(ocr_signals)
    has_ocr_anchor = bool(ocr_toks["card_number"] or ocr_toks["cmp_code"])
    has_visual_text_anchor = bool(sp_0["has_visual_text_anchor"] or sp_180["has_visual_text_anchor"])

    alt_180_payload = {k: v for k, v in sp_180.items() if k not in ("f_norm", "f_lab")}
    return {
        "valid": True,
        "quality": quality,
        "subj_vec": sp_0["subj_vec"],
        "proto_subj_vec": sp_0["proto_subj_vec"],
        "front_dhash": sp_0["front_dhash"],
        "patch_grid_8x12": sp_0["patch_grid_8x12"],
        "finish_vec": finish_hist,
        "proto_finish_vec": sp_0["proto_finish_vec"],
        "border_lab_med": lab_med,
        "border_chroma_med": chroma_med,
        "border_chroma_p85": chroma_p85,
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


def _check_front_spatial_alignment(sig_a: dict[str, Any], view_b: dict[str, Any]) -> tuple[bool, str]:
    subj_sim = _cosine_sim(sig_a["subj_vec"], view_b["subj_vec"])
    if subj_sim < MIN_SUBJECT_VEC_SIM:
        return False, f"subject_vec_below_0.96({subj_sim:.4f})"
    if sig_a["proto_subj_vec"] is not None and view_b.get("proto_subj_vec") is not None:
        p_subj_sim = _cosine_sim(sig_a["proto_subj_vec"], view_b["proto_subj_vec"])
        if p_subj_sim < MIN_SUBJECT_VEC_SIM:
            return False, f"proto_subject_vec_below_0.96({p_subj_sim:.4f})"
    f_dhash_sim = _dhash_similarity(sig_a["front_dhash"], view_b["front_dhash"])
    if f_dhash_sim < MIN_FRONT_DHASH_SIM:
        return False, f"front_dhash_low({f_dhash_sim:.4f})"
    patch_max_diff = float(np.max(np.abs(sig_a["patch_grid_8x12"] - view_b["patch_grid_8x12"])))
    if patch_max_diff > MAX_PATCH_8X12_L1_DIFF:
        return False, f"patch_8x12_delta_high({patch_max_diff:.2f})"
    return True, "front_matched"


def _check_back_spatial_alignment(sig_a: dict[str, Any], view_b: dict[str, Any]) -> tuple[bool, str]:
    if sig_a["back_dhash"] is None or view_b.get("back_dhash") is None:
        return True, "no_back"
    if sig_a["back_top_strip"] is not None and view_b.get("back_top_strip") is not None:
        if (
            _count_text_stroke_transitions(sig_a["back_top_strip"]) >= 8
            or _count_text_stroke_transitions(view_b["back_top_strip"]) >= 8
        ):
            if _normalized_patch_ncc(sig_a["back_top_strip"], view_b["back_top_strip"]) < MIN_STRIP_NCC_SIM:
                return False, "back_card_number_strip_mismatch"
    if sig_a["back_cmp_strip"] is not None and view_b.get("back_cmp_strip") is not None:
        if (
            _count_text_stroke_transitions(sig_a["back_cmp_strip"]) >= 8
            or _count_text_stroke_transitions(view_b["back_cmp_strip"]) >= 8
        ):
            if _normalized_patch_ncc(sig_a["back_cmp_strip"], view_b["back_cmp_strip"]) < MIN_STRIP_NCC_SIM:
                return False, "back_cmp_strip_mismatch"
    b_dhash_sim = _dhash_similarity(sig_a["back_dhash"], view_b["back_dhash"])
    if b_dhash_sim < MIN_BACK_DHASH_SIM:
        return False, f"back_dhash_mismatch({b_dhash_sim:.4f})"
    b_lay_sim = _cosine_sim(sig_a["back_layout_vec"], view_b.get("back_layout_vec"))
    if b_lay_sim < MIN_BACK_LAYOUT_SIM:
        return False, f"back_layout_mismatch({b_lay_sim:.4f})"
    b_lab_diff = float(np.max(np.abs(sig_a["back_lab_med"] - view_b["back_lab_med"])))
    if b_lab_diff > MAX_BACK_LAB_DIFF:
        return False, f"back_tint_mismatch({b_lab_diff:.2f})"
    return True, "back_matched"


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
    supporting orientation-normalized `0°/90°/180°/270°` copies (`0°` + `alt_180` polarity).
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

    # Signal (b): Orientation-invariant Inner-Border Finish_Vec color/chroma/texture match
    fin_sim = _cosine_sim(sig_a["finish_vec"], sig_b["finish_vec"])
    if fin_sim < MIN_FINISH_VEC_SIM:
        return False, f"finish_vec_mismatch({fin_sim:.4f})"
    if sig_a["proto_finish_vec"] is not None and sig_b["proto_finish_vec"] is not None:
        p_fin_sim = _cosine_sim(sig_a["proto_finish_vec"], sig_b["proto_finish_vec"])
        if p_fin_sim < 0.96:
            return False, f"proto_finish_vec_mismatch({p_fin_sim:.4f})"
    lab_diff = float(np.max(np.abs(sig_a["border_lab_med"] - sig_b["border_lab_med"])))
    if lab_diff > MAX_BORDER_LAB_CHANNEL_DIFF:
        return False, f"border_lab_diff({lab_diff:.2f})"
    if abs(sig_a["border_chroma_med"] - sig_b["border_chroma_med"]) > MAX_BORDER_CHROMA_MED_DIFF:
        return False, "border_chroma_med_diff"
    if abs(sig_a["border_chroma_p85"] - sig_b["border_chroma_p85"]) > MAX_BORDER_CHROMA_P85_DIFF:
        return False, "border_chroma_p85_diff"
    if abs(sig_a["border_v_std"] - sig_b["border_v_std"]) > MAX_BORDER_V_STD_DIFF:
        return False, "border_v_std_texture_diff"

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


def cluster_batch_copy_stacks(
    items: Sequence[dict[str, Any]],
    *,
    batch_name: str = "Batch",
) -> list[dict[str, Any]]:
    """
    Stage-0 Copy-Stacker: preserves exact input `scan_index` / contiguous `sku` physical order
    while grouping 4-signal-identical copies into Copy Stacks (`leader` + `member`s).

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
    sigs: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        f_src = it.get("front") if it.get("front") is not None else (it.get("front_img") if it.get("front_img") is not None else it.get("front_path"))
        b_src = it.get("back") if it.get("back") is not None else (it.get("back_img") if it.get("back_img") is not None else it.get("back_path"))
        sig = extract_copy_stack_signature(
            f_src,
            b_src,
            ocr_signals=it.get("ocr_signals"),
            explicit_quality_flags=it.get("quality_flags"),
            holder_type=str(it.get("holder_type") or "auto"),
            source_hint=str(it.get("source_hint") or (f_src if isinstance(f_src, (str, Path)) else "")),
        )
        sigs.append(sig)

    # Greedy leader-anchored clustering in exact physical scan order
    leader_clusters: list[dict[str, Any]] = []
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
                    "member_indices": [idx],
                }
            )
            item_cluster_idx.append(new_c_idx)
        else:
            leader_clusters[matched_c_idx]["member_indices"].append(idx)
            item_cluster_idx.append(matched_c_idx)

    # Emit stack assignments in exact physical scan order
    assignments: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        sku_s = str(it.get("sku") or it.get("preassigned_sku") or f"{idx + 1:07d}").strip()
        s_idx = int(it.get("scan_index", idx))
        cluster = leader_clusters[item_cluster_idx[idx]]
        members = cluster["member_indices"]
        seq_1based = members.index(idx) + 1
        role = "leader" if seq_1based == 1 else "member"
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
                "stack_count": len(members),
                "leader_sku": cluster["leader_sku"],
                "leader_scan_index": cluster["leader_scan_index"],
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


def consolidate_post_stage2_copy_stacks(
    batch_dir: Path | str,
    *,
    batch_name: str = "",
    min_finish_sim: float = 0.945,
    max_chroma_diff: float = 8.0,
    max_lab_diff: float = 12.0,
) -> dict[str, Any]:
    """
    Two-Pass Copy-Stacker — Pass 2 (Post-Stage-2 Stack Consolidation):
      Groups UNEDITED cards in the same batch that resolved to identical
      `(Set, Card_Number, Player, Print_Run)` AND have matching inner-border `Finish_Vec`
      into consolidated Copy Stacks (`Stack_ID`, `Stack_Role`, `Stack_Seq`, `Stack_Count`),
      preserving physical scan order and 100% of each member's unique SKU, image files, and grades.
    """
    b_dir = Path(batch_dir)
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    im_p = b_dir / "batch_items_metadata.json"
    if not b_dir.is_dir() or not man_p.is_file():
        return {"ok": False, "consolidated_stacks": 0, "merged_member_skus": [], "reason": "manifest_missing"}

    eff_batch_name = str(batch_name or b_dir.name)
    lock_p = b_dir / ".manifest_flush.lock"

    # Snapshot rows + metadata outside heavy image reads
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

    if len(snap_rows) < 2:
        return {"ok": True, "consolidated_stacks": 0, "merged_member_skus": [], "total_rows": len(snap_rows)}

    def _is_row_unedited_and_eligible(r: dict[str, str], m: dict[str, Any]) -> bool:
        if str(r.get("Manual_Override") or "").strip().lower() == "true":
            return False
        if str(r.get("Is_User_Edited") or "").strip().lower() == "true":
            return False
        if bool(m.get("user_edited")) or bool(m.get("manual_override")) or bool(m.get("kicked_out_of_stack")):
            return False
        if parse_excluded_identities(r.get("Excluded_Identities") or m.get("excluded_identities")):
            return False
        if str(r.get("Unknown_Card") or "").strip().lower() == "true":
            return False
        s_v = str(r.get("Set") or "").strip()
        if not s_v or s_v.lower() in ("unknown set", "unknown"):
            return False
        cn_v = canonical_stack_card_number(r.get("Card_Number"))
        if not cn_v or cn_v == "0":
            return False
        pl_v = norm(str(r.get("Player") or ""))
        if not pl_v or pl_v in ("UNKNOWNCARD", "UNKNOWNPLAYER", "UNKNOWN"):
            return False
        return True

    # Group candidate indices by `(canonical_set_key(Set), canonical_stack_card_number(Card_Number), norm(Player), format_print_run(Print_Run))`
    id_groups: dict[tuple[str, str, str, str], list[str]] = {}
    rows_by_sku_snap: dict[str, dict[str, str]] = {}
    for r in snap_rows:
        sk = str(r.get("SKU") or "").strip()
        if not sk:
            continue
        rows_by_sku_snap[sk] = r
        m = snap_meta.get(sk) if isinstance(snap_meta.get(sk), dict) else {}
        if not _is_row_unedited_and_eligible(r, m):
            continue
        gk = (
            canonical_set_key(str(r.get("Set") or "")),
            canonical_stack_card_number(r.get("Card_Number")),
            norm(str(r.get("Player") or "")),
            format_print_run(r.get("Print_Run") or ""),
        )
        id_groups.setdefault(gk, []).append(sk)

    candidate_groups = {gk: skus for gk, skus in id_groups.items() if len(skus) >= 2}
    if not candidate_groups:
        return {"ok": True, "consolidated_stacks": 0, "merged_member_skus": [], "total_rows": len(snap_rows)}

    # Extract inner-border Finish_Vec descriptors outside the manifest lock
    desc_by_sku: dict[str, dict[str, Any]] = {}
    for skus in candidate_groups.values():
        for sk in skus:
            if sk in desc_by_sku:
                continue
            r_s = rows_by_sku_snap[sk]
            m_s = snap_meta.get(sk) if isinstance(snap_meta.get(sk), dict) else {}
            d_ext = _extract_post_stage2_finish_descriptor(b_dir, r_s, m_s)
            if d_ext is not None:
                desc_by_sku[sk] = d_ext

    # Sub-cluster each identity group by inner-border Finish_Vec match in physical scan order
    planned_clusters: list[list[str]] = []
    for gk, skus in candidate_groups.items():
        sub_clusters: list[tuple[dict[str, Any], list[str]]] = []
        for sk in skus:
            d_cur = desc_by_sku.get(sk)
            if d_cur is None:
                continue
            placed = False
            for leader_desc, members in sub_clusters:
                f_sim = _cosine_sim(leader_desc["finish_vec"], d_cur["finish_vec"])
                c_diff = abs(leader_desc["med_chroma"] - d_cur["med_chroma"])
                l_diff = float(np.max(np.abs(leader_desc["lab_mean"] - d_cur["lab_mean"])))
                if f_sim >= min_finish_sim and c_diff <= max_chroma_diff and l_diff <= max_lab_diff:
                    members.append(sk)
                    placed = True
                    break
            if not placed:
                sub_clusters.append((d_cur, [sk]))
        for _, members in sub_clusters:
            if len(members) >= 2:
                planned_clusters.append(members)

    if not planned_clusters:
        return {"ok": True, "consolidated_stacks": 0, "merged_member_skus": [], "total_rows": len(snap_rows)}

    consolidated_count = 0
    merged_member_skus: list[str] = []

    with interprocess_file_lock(lock_p, timeout=30.0):
        raw_csv_live = man_p.read_text(encoding="utf-8-sig")
        rdr_live = csv.DictReader(io.StringIO(raw_csv_live))
        headers = list(rdr_live.fieldnames or snap_headers)
        for col_req in ("Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"):
            if col_req not in headers:
                headers.append(col_req)
        live_rows = [dict(r) for r in rdr_live]
        live_by_sku = {str(r.get("SKU") or "").strip(): r for r in live_rows if str(r.get("SKU") or "").strip()}
        live_meta: dict[str, Any] = {}
        if im_p.is_file():
            try:
                loaded_lm = json.loads(im_p.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_lm, dict):
                    live_meta = loaded_lm
            except Exception:
                live_meta = {}

        mutated = False
        for members in planned_clusters:
            # Re-verify none of the members were edited by the user while Finish_Vec was computing
            still_eligible = [
                sk
                for sk in members
                if sk in live_by_sku
                and _is_row_unedited_and_eligible(
                    live_by_sku[sk],
                    live_meta.get(sk) if isinstance(live_meta.get(sk), dict) else {},
                )
            ]
            if len(still_eligible) < 2:
                continue

            leader_sku = still_eligible[0]
            leader_row = live_by_sku[leader_sku]
            existing_sid = str(leader_row.get("Stack_ID") or "").strip()
            stack_id = existing_sid if existing_sid else make_stack_id(eff_batch_name, leader_sku)
            total_k = len(still_eligible)

            already_exact = all(
                str(live_by_sku[sk].get("Stack_ID") or "").strip() == stack_id
                and str(live_by_sku[sk].get("Stack_Role") or "").strip() == ("leader" if idx_m == 0 else "member")
                and str(live_by_sku[sk].get("Stack_Seq") or "").strip() == str(idx_m + 1)
                and str(live_by_sku[sk].get("Stack_Count") or "").strip() == str(total_k)
                for idx_m, sk in enumerate(still_eligible)
            )
            if already_exact:
                continue

            leader_sub = str(leader_row.get("Subset_Parallel") or leader_row.get("Subset") or "Base").strip() or "Base"
            for idx_m, sk in enumerate(still_eligible):
                seq_i = idx_m + 1
                role_s = "leader" if seq_i == 1 else "member"
                r_m = live_by_sku[sk]
                r_m["Stack_ID"] = stack_id
                r_m["Stack_Role"] = role_s
                r_m["Stack_Seq"] = str(seq_i)
                r_m["Stack_Count"] = str(total_k)
                if role_s == "member":
                    if "Subset_Parallel" in r_m:
                        r_m["Subset_Parallel"] = leader_sub
                    if "Subset" in r_m:
                        r_m["Subset"] = leader_sub
                    merged_member_skus.append(sk)

                m_ent = live_meta.setdefault(sk, {"sku": sk, "batch_name": eff_batch_name})
                if isinstance(m_ent, dict):
                    m_ent["stack_id"] = stack_id
                    m_ent["stack_role"] = role_s
                    m_ent["stack_seq"] = seq_i
                    m_ent["stack_count"] = total_k
                    m_ent["leader_sku"] = leader_sku

            consolidated_count += 1
            mutated = True

        if mutated:
            out_buf = io.StringIO()
            writer = csv.DictWriter(out_buf, fieldnames=headers, lineterminator="\n", extrasaction="ignore")
            writer.writeheader()
            for r_w in live_rows:
                writer.writerow({h: r_w.get(h, "") for h in headers})
            atomic_write_text(man_p, out_buf.getvalue(), encoding="utf-8-sig")
            if live_meta:
                atomic_write_text(im_p, json.dumps(live_meta, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "ok": True,
        "consolidated_stacks": consolidated_count,
        "merged_member_skus": merged_member_skus,
        "total_rows": len(snap_rows),
    }
