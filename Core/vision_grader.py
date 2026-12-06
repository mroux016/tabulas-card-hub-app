from __future__ import annotations
# ==============================================================================
# Core/vision_grader.py - 4-ANGLE HORIZONTAL-AWARE BACK OCR, FLATBED SPLITTER,
# 2-STAGE WHOLE-IMAGE (FRONT + BACK) CONFIRMATION, CARDSIGHT FALLBACK & GRADER
# ==============================================================================
import io
import os
import pickle
import re
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
import json
from concurrent.futures import ThreadPoolExecutor
from Core.card_geometry import (
    build_listing_upload_image,
    detect_card_size_class,
    pil_ccw_to_cw_deg,
    rotate_box_cw,
    rotate_image_cw,
    rotate_point_cw,
    rotate_side_geometry_cw,
)
from Core.compute_backend import (
    demote_to_cpu_on_error,
    get_accelerated_rapidocr,
    load_compute_settings,
    opencl_clahe_enhance,
    opencl_highpass_and_cross_weave,
)
from Core.neural_vision import (
    calibrate_neural_cosine_to_card_sim,
    flush_neural_embeddings_if_dirty,
    get_neural_embedding_engine,
    get_or_compute_image_descriptor,
    get_or_compute_image_embedding,
    invalidate_neural_image_cache,
    is_neural_embeddings_enabled,
    precompute_batch_image_descriptors,
    score_multiregion_parallel_pair,
    score_parallel_group_vectorized,
    search_set_neural_embeddings,
)


def _compute_hybrid_neural_sim(
    scan_crop_rgb: np.ndarray,
    classical_sim: float,
    ref_path: Optional[str] = None,
    ref_crop_rgb: Optional[np.ndarray] = None,
    scan_emb: Optional[np.ndarray] = None,
    neural_weight: float = 0.55,
    scan_desc: Optional[dict] = None,
    match_mode: str = "identity",
    allow_neural: bool = True,
) -> tuple[float, Optional[np.ndarray]]:
    """
    Blends DINOv2-small semantic/multi-region similarity (`neural_weight`) with Classical ZNCC/SSIM/LAB
    (`1 - neural_weight`) whenever DINOv2 is installed & enabled. Falls back cleanly to
    `classical_sim` with zero overhead when DINOv2 is not installed.
    """
    if not allow_neural or not is_neural_embeddings_enabled():
        return classical_sim, scan_emb
    try:
        eng = get_neural_embedding_engine(load_now=True)
        if eng is None or not eng.is_ready:
            return classical_sim, scan_emb

        q_desc = scan_desc
        if q_desc is None and scan_emb is not None:
            q_desc = {"vec": scan_emb}
        if q_desc is None:
            q_desc = eng.extract_descriptor(scan_crop_rgb, include_color_foil=(match_mode != "identity"))
        if not isinstance(q_desc, dict) or q_desc.get("vec") is None:
            return classical_sim, None
        q_emb = q_desc["vec"]

        r_desc = None
        if ref_path:
            r_desc = get_or_compute_image_descriptor(ref_path, require_multiregion=(match_mode != "identity"))
        if r_desc is None and ref_crop_rgb is not None:
            r_desc = eng.extract_descriptor(ref_crop_rgb, include_color_foil=(match_mode != "identity"))
        if not isinstance(r_desc, dict) or r_desc.get("vec") is None:
            return classical_sim, q_emb

        if match_mode != "identity" or (q_desc.get("center_vec") is not None and r_desc.get("center_vec") is not None):
            mr_res = score_multiregion_parallel_pair(q_desc, r_desc, mode=match_mode)
            n_sim = float(mr_res["score"])
        else:
            raw_cos = float(np.dot(q_emb, r_desc["vec"]))
            n_sim = calibrate_neural_cosine_to_card_sim(raw_cos)

        blended = float(neural_weight) * n_sim + (1.0 - float(neural_weight)) * float(classical_sim)
        return round(float(np.clip(blended, 0.0, 1.0)), 4), q_emb
    except Exception:
        return classical_sim, scan_emb

import cv2
try:
    import pymupdf as fitz
except ImportError:
    import fitz  # PyMuPDF
import numpy as np
import pandas as pd
import requests
from PIL import Image, ImageDraw, ImageFont

__version__ = "0.24.0-beta.43"
__last_updated__ = "2026-11-21 03:10:00"

from Core.config import (
    ARCHIVE_DIR,
    BATCH_MANIFEST_COLUMNS,
    BATCHES_DIR,
    CACHE_GRADING_DIAGNOSTICS_DIR,
    CACHE_GRADING_FEEDBACK_DIR,
    CARDSIGHT_API_KEY,
    CARDSIGHT_IDENTIFY_URL,
    CARDSIGHT_SPORT_ENDPOINTS,
    CHECKLIST_PATH,
    CMP_SUBSET_HINTS,
    FEATURE_CACHE_FILE,
    GRADING_FEEDBACK_LOG_FILE,
    LEARNED_SET_PRIORS_FILE,
    REFERENCE_TEMPLATES_DIR,
    REVIEWED_CARDS_DIR,
    RUNTIME_CONFIG,
    atomic_write_bytes,
    atomic_write_text,
    build_card_image_filenames,
    build_card_image_stem,
    canonical_set_key,
    canonical_subset_key,
    ensure_directories,
    format_print_run,
    interprocess_file_lock,
    norm,
    normalize_numeric_tcdb_cid,
    parse_unified_card_filename,
    sanitize_filename_part,
    strip_accents,
)
from Core.database import (
    apply_manifest_overrides_and_rename,
    get_existing_copy_count,
    get_next_sku_int,
    load_inventory_df,
    load_master_checklist,
    merge_inventory_updates_by_sku,
    save_inventory_df,
    update_inventory_df_atomic,
)
from Core.market_engine import (
    build_comp_key,
    compute_tier_aware_roi_and_recommendation,
    load_grading_tiers_cache,
    load_market_alert_settings,
    load_market_comps_cache,
)


# ==============================================================================
# 0. GENERAL PARSING & OCR ENGINE HELPERS
# ==============================================================================
def parse_price_val(val, default_val: Optional[float] = 1.00) -> Optional[float]:
    if val is None:
        return default_val
    s = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not s or s in (".", "-", "-."):
        return default_val
    try:
        return float(s)
    except Exception:
        return default_val


def _get_rapid_ocr_engine(log_cb: Optional[Callable[[str], None]] = None):
    """GPU-accelerated RapidOCR engine (DirectML / CUDA) with 100% automatic CPU fallback."""
    return get_accelerated_rapidocr(log_cb=log_cb)


def _run_rapidocr_lines(img_np: np.ndarray) -> list[str]:
    if img_np is None or img_np.size == 0:
        return []
    ocr_engine = _get_rapid_ocr_engine()
    if ocr_engine is None:
        return []
    for attempt in range(2):
        try:
            res, _ = ocr_engine(img_np)
            if not res:
                return []
            lines = []
            for item in res:
                if len(item) >= 2 and item[1]:
                    txt = str(item[1]).strip()
                    if txt:
                        lines.append(txt)
            return lines
        except Exception as e:
            if attempt == 0:
                demote_to_cpu_on_error(e)
                ocr_engine = _get_rapid_ocr_engine()
                if ocr_engine is None:
                    return []
            else:
                return []
    return []


def _run_rapidocr_detailed(img_np: np.ndarray, use_cls: Optional[bool] = None) -> list[dict]:
    """
    Runs GPU-accelerated RapidOCR (with automatic CPU retry on GPU/OOM errors) and returns
    bounding-box geometry + confidence for each detected text line.
    When `use_cls=False`, disables the 180-degree line angle classifier so upside-down text
    scores far lower than upright text during orientation detection.
    """
    if img_np is None or img_np.size == 0:
        return []
    ih, iw = float(img_np.shape[0]), float(img_np.shape[1])
    if ih <= 0 or iw <= 0:
        return []
    ocr_engine = _get_rapid_ocr_engine()
    if ocr_engine is None:
        return []
    for attempt in range(2):
        try:
            if use_cls is not None:
                try:
                    res, _ = ocr_engine(img_np, use_cls=use_cls)
                except TypeError:
                    res, _ = ocr_engine(img_np)
            else:
                res, _ = ocr_engine(img_np)
            if not res:
                return []
            out = []
            for item in res:
                if len(item) < 2 or not item[1]:
                    continue
                txt = str(item[1]).strip()
                if not txt:
                    continue
                box = item[0]
                conf = float(item[2]) if len(item) >= 3 and item[2] is not None else 0.85
                xs = [float(pt[0]) for pt in box] if box else [0.0, 1.0]
                ys = [float(pt[1]) for pt in box] if box else [0.0, 1.0]
                bw = max(1.0, max(xs) - min(xs))
                bh = max(1.0, max(ys) - min(ys))
                cx = (min(xs) + max(xs)) * 0.5 / iw
                cy = (min(ys) + max(ys)) * 0.5 / ih
                out.append({"text": txt, "conf": conf, "bw": bw, "bh": bh, "cx": cx, "cy": cy})
            return out
        except Exception as e:
            if attempt == 0:
                demote_to_cpu_on_error(e)
                ocr_engine = _get_rapid_ocr_engine()
                if ocr_engine is None:
                    return []
            else:
                return []
    return []


def render_pdf_page_to_pil(pdf_path: Path, page_index: int = 0, dpi: int = 600) -> Optional[Image.Image]:
    try:
        doc = fitz.open(str(pdf_path))
        if page_index >= len(doc):
            doc.close()
            return None
        page = doc.load_page(page_index)
        zoom = float(dpi) / 72.0
        mat = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        doc.close()
        return img
    except Exception:
        return None


# ==============================================================================
# 1. MULTI-CARD FLATBED PDF SPLITTER & FRONT/BACK PAIRING ENGINE
# ==============================================================================
def _detect_flatbed_card_regions(page_img: Image.Image) -> list[tuple[int, int, int, int]]:
    from Core.flatbed_splitter import detect_cards_on_page

    obbs = detect_cards_on_page(page_img)
    if len(obbs) <= 1:
        return []
    w, h = page_img.size
    boxes: list[tuple[int, int, int, int]] = []
    for ob in obbs:
        cx, cy = float(ob["cx"]), float(ob["cy"])
        bw, bh = float(ob["width"]), float(ob["height"])
        x1 = max(0, int(round(cx - bw * 0.5)))
        y1 = max(0, int(round(cy - bh * 0.5)))
        x2 = min(w, int(round(cx + bw * 0.5)))
        y2 = min(h, int(round(cy + bh * 0.5)))
        boxes.append((x1, y1, x2, y2))
    return boxes


def expand_flatbed_pdfs_in_batch_folder(
    batch_folder: Path,
    pdf_files: Optional[list[Path]] = None,
    flip_mode: str = "auto",
    log_cb: Optional[Callable[[str], None]] = None,
    stage_for_review: bool = False,
    staging_dir: Optional[Path] = None,
    profile_path: Optional[Path] = None,
) -> tuple[list[Path], int]:
    from Core.flatbed_splitter import (
        crop_oriented_box,
        detect_cards_on_page,
        load_splitter_profile,
        match_front_back_pancake,
        stage_flatbed_pdfs_for_review,
    )

    batch_folder = Path(batch_folder)
    if pdf_files is None:
        pdf_files = sorted(batch_folder.glob("*.pdf"))

    if stage_for_review:
        staged = stage_flatbed_pdfs_for_review(
            batch_folder,
            pdf_files=pdf_files,
            flip_mode=flip_mode,
            staging_dir=staging_dir,
            profile_path=profile_path,
            log_cb=log_cb,
        )
        staged_pdfs = {str(Path(s["source_pdf"]).resolve()) for s in staged if s.get("source_pdf")}
        remaining = [p for p in pdf_files if str(p.resolve()) not in staged_pdfs]
        return remaining, 0

    profile = load_splitter_profile(profile_path)
    created_count = 0
    for pdf_p in list(pdf_files):
        if "_FBCard" in pdf_p.stem:
            continue
        try:
            doc = fitz.open(str(pdf_p))
            num_pages = len(doc)
            max_pt_dim = 0.0
            if num_pages >= 2:
                max_pt_dim = max(
                    max(float(doc.load_page(i).rect.width), float(doc.load_page(i).rect.height))
                    for i in range(num_pages)
                )
            doc.close()
        except Exception:
            continue

        if num_pages < 2:
            continue
        # Fast bypass: standard single-card feeder scans (~2.5" x 3.5" = 180pt x 252pt) are never multi-card flatbed sheets
        if 0.0 < max_pt_dim < 420.0:
            continue
        if log_cb:
            log_cb(f"  ✂️ Checking large PDF '{pdf_p.name}' ({max_pt_dim / 72.0:.1f} in, {num_pages} page(s)) for multi-card flatbed layout...")

        pdf_created_count = 0
        dpi_val = int(RUNTIME_CONFIG.get("scanner_dpi", 600))
        total_sheets = num_pages // 2
        for pair_idx in range(0, num_pages - 1, 2):
            p1_img = render_pdf_page_to_pil(pdf_p, pair_idx, dpi=300)
            p2_img = render_pdf_page_to_pil(pdf_p, pair_idx + 1, dpi=300)
            if p1_img is None or p2_img is None:
                continue

            boxes_p1 = detect_cards_on_page(p1_img, profile=profile)
            boxes_p2 = detect_cards_on_page(p2_img, profile=profile)

            if num_pages == 2 and len(boxes_p1) < 2 and len(boxes_p2) < 2:
                continue
            if not boxes_p1 and not boxes_p2:
                continue
            if not boxes_p1:
                boxes_p1 = [dict(b) for b in boxes_p2]
            if not boxes_p2:
                boxes_p2 = [dict(b) for b in boxes_p1]

            paired_f, paired_b, _ = match_front_back_pancake(
                boxes_p1, boxes_p2, p1_img.size, p2_img.size, flip_mode=flip_mode, profile=profile
            )

            p1_hi = render_pdf_page_to_pil(pdf_p, pair_idx, dpi=dpi_val) or p1_img
            p2_hi = render_pdf_page_to_pil(pdf_p, pair_idx + 1, dpi=dpi_val) or p2_img
            sx_f = p1_hi.width / float(p1_img.width)
            sy_f = p1_hi.height / float(p1_img.height)
            sx_b = p2_hi.width / float(p2_img.width)
            sy_b = p2_hi.height / float(p2_img.height)

            sheet_num = pair_idx // 2 + 1
            stem_out = f"{pdf_p.stem}_s{sheet_num:02d}" if num_pages > 2 else pdf_p.stem

            back_by_pid = {int(b["pair_id"]): b for b in paired_b if "pair_id" in b}
            for idx_c, fb in enumerate(paired_f, 1):
                pid = int(fb.get("pair_id", idx_c))
                bb = back_by_pid.get(pid)
                if bb is None:
                    continue
                fb_hi = {**fb, "cx": fb["cx"] * sx_f, "cy": fb["cy"] * sy_f, "width": fb["width"] * sx_f, "height": fb["height"] * sy_f}
                bb_hi = {**bb, "cx": bb["cx"] * sx_b, "cy": bb["cy"] * sy_b, "width": bb["width"] * sx_b, "height": bb["height"] * sy_b}
                c_front = crop_oriented_box(p1_hi, fb_hi)
                c_back = crop_oriented_box(p2_hi, bb_hi)

                out_pdf = batch_folder / f"{stem_out}_FBCard{pid:02d}.pdf"
                new_doc = fitz.open()
                for side_im in (c_front, c_back):
                    buf = io.BytesIO()
                    side_im.save(buf, format="JPEG", quality=95)
                    img_bytes = buf.getvalue()
                    w_pt = side_im.width * 72.0 / float(dpi_val)
                    h_pt = side_im.height * 72.0 / float(dpi_val)
                    page = new_doc.new_page(width=w_pt, height=h_pt)
                    page.insert_image(fitz.Rect(0, 0, w_pt, h_pt), stream=img_bytes)
                new_doc.save(str(out_pdf))
                new_doc.close()
                created_count += 1
                pdf_created_count += 1

            if log_cb and num_pages > 2:
                log_cb(f"  ✂️ Split '{pdf_p.name}' sheet {sheet_num}/{total_sheets} (p{pair_idx + 1}-{pair_idx + 2}): {len(paired_f)} card(s).")

        if pdf_created_count > 0:
            arc_fb_dir = batch_folder / "Archive_Flatbed_Sheets"
            arc_fb_dir.mkdir(parents=True, exist_ok=True)
            try:
                pdf_p.replace(arc_fb_dir / pdf_p.name)
            except Exception:
                pass

    final_pdfs = sorted(batch_folder.glob("*.pdf"))
    return final_pdfs, created_count


# ==============================================================================
# 2. PHYSICAL CARD BOUNDARY DETECTOR & 8-CORNER INSPECTION SHEET BUILDER
# ==============================================================================
def _compute_holder_roi_and_masks(
    small_rgb: np.ndarray,
    holder_type: Optional[str],
) -> tuple[tuple[int, int, int, int], Optional[np.ndarray]]:
    """
    Computes holder-aware active ROI `(roi_x1, roi_y1, roi_x2, roi_y2)` and optional
    PVC rail suppression boolean mask on the downscaled RGB scan `small_rgb`:
      - Excludes contiguous pure-white (`min(R,G,B) >= 254` on `>= 92%` of pixels)
        scanner canvas padding bands along all 4 borders.
      - `semi_rigid` (landscape `sw > sh`): excludes left embossed vinyl tab (`x < 0.19 * sw`).
      - `toploader`: suppresses outer PVC rail ring (`~5%` outer border ring on all 4 sides)
        plus cool-blue PVC rail columns/rows in outer `~9.5% L / ~7.5% R / ~6% T / ~9% B`.
    """
    sh, sw = small_rgb.shape[:2]
    h_type = str(holder_type or "").strip().lower()
    if h_type not in ("semi_rigid", "toploader", "penny_sleeve") or sw < 60 or sh < 60:
        return (0, 0, sw, sh), None

    roi_x1, roi_y1, roi_x2, roi_y2 = 0, 0, sw, sh
    min_dim = 48

    # 1. Pure-white scanner canvas padding band exclusion (contiguous from borders)
    pure_white = np.min(small_rgb, axis=2) >= 254
    row_white_frac = pure_white.mean(axis=1)
    col_white_frac = pure_white.mean(axis=0)

    while roi_y1 < roi_y2 - min_dim and float(row_white_frac[roi_y1]) >= 0.92:
        roi_y1 += 1
    while roi_y2 - 1 > roi_y1 + min_dim and float(row_white_frac[roi_y2 - 1]) >= 0.92:
        roi_y2 -= 1
    while roi_x1 < roi_x2 - min_dim and float(col_white_frac[roi_x1]) >= 0.92:
        roi_x1 += 1
    while roi_x2 - 1 > roi_x1 + min_dim and float(col_white_frac[roi_x2 - 1]) >= 0.92:
        roi_x2 -= 1

    # 2. Semi-rigid (Card Saver) left embossed vinyl tab & outer clear-vinyl suppression on raw landscape scans
    if h_type == "semi_rigid":
        if sw > sh:
            sr_left = int(round(0.19 * sw))
            if roi_x2 - sr_left >= min_dim:
                roi_x1 = max(roi_x1, sr_left)
        rw_sr = max(1, roi_x2 - roi_x1)
        rh_sr = max(1, roi_y2 - roi_y1)
        lab_sr = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
        hsv_sr = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2HSV).astype(np.float32)
        l_sr = lab_sr[:, :, 0]
        a_sr = lab_sr[:, :, 1]
        b_sr = lab_sr[:, :, 2]
        l_hp_sr = np.abs(l_sr - cv2.GaussianBlur(l_sr, (5, 5), 0))
        clear_vinyl_px = (
            (l_sr >= 145.0)
            & (l_sr <= 228.0)
            & (b_sr <= 126.0)
            & (np.abs(a_sr - 128.0) <= 6.0)
            & (hsv_sr[:, :, 1] <= 46.0)
            & (l_hp_sr < 3.5)
        )
        outer_sr = np.zeros((sh, sw), dtype=bool)
        outer_sr[:, :min(roi_x2, roi_x1 + int(round(0.11 * rw_sr)))] = True
        outer_sr[:, max(roi_x1, roi_x2 - int(round(0.11 * rw_sr))):] = True
        outer_sr[:min(roi_y2, roi_y1 + int(round(0.14 * rh_sr))), :] = True
        outer_sr[max(roi_y1, roi_y2 - int(round(0.14 * rh_sr))):, :] = True

        # Perimeter-connected translucent vinyl pocket suppression:
        # Strips wide empty clear-vinyl margins around Tobacco/A&G Minis (filling 15-36%
        # of an Ultra PRO semi-rigid) without touching smooth interior card artwork.
        pocket_vinyl = np.zeros((sh, sw), dtype=bool)
        roi_vinyl = np.zeros((sh, sw), dtype=np.uint8)
        roi_vinyl[roi_y1:roi_y2, roi_x1:roi_x2] = clear_vinyl_px[roi_y1:roi_y2, roi_x1:roi_x2].astype(np.uint8)
        n_vl, v_lbls = cv2.connectedComponents(roi_vinyl, connectivity=4)
        if n_vl > 1:
            border_seed = np.zeros((sh, sw), dtype=bool)
            b_pad_x = max(4, int(round(0.06 * rw_sr)))
            b_pad_y = max(4, int(round(0.06 * rh_sr)))
            border_seed[roi_y1:min(roi_y2, roi_y1 + b_pad_y), roi_x1:roi_x2] = True
            border_seed[max(roi_y1, roi_y2 - b_pad_y):roi_y2, roi_x1:roi_x2] = True
            border_seed[roi_y1:roi_y2, roi_x1:min(roi_x2, roi_x1 + b_pad_x)] = True
            border_seed[roi_y1:roi_y2, max(roi_x1, roi_x2 - b_pad_x):roi_x2] = True
            seed_labels = set(np.unique(v_lbls[border_seed & (v_lbls > 0)]).tolist())
            if seed_labels:
                pocket_vinyl = np.isin(v_lbls, list(seed_labels))

        rail_mask_sr = np.zeros((sh, sw), dtype=bool)
        rail_mask_sr[:, :roi_x1] = True
        rail_mask_sr[:, roi_x2:] = True
        rail_mask_sr[:roi_y1, :] = True
        rail_mask_sr[roi_y2:, :] = True
        rail_mask_sr |= (outer_sr & clear_vinyl_px) | pocket_vinyl
        return (roi_x1, roi_y1, roi_x2, roi_y2), rail_mask_sr

    # 3. Toploader outer PVC rail ring & cool-blue PVC rail column/row suppression
    if h_type == "toploader":
        rw_roi = max(1, roi_x2 - roi_x1)
        rh_roi = max(1, roi_y2 - roi_y1)
        base_x1 = roi_x1
        base_y1 = roi_y1
        base_x2 = roi_x2
        base_y2 = roi_y2

        # Always suppress outer ~5% welded PVC rail border ring on all 4 sides
        pad_l = int(round(0.050 * rw_roi))
        pad_r = int(round(0.050 * rw_roi))
        pad_t = int(round(0.050 * rh_roi))
        pad_b = int(round(0.050 * rh_roi))
        if (base_x2 - pad_r) - (base_x1 + pad_l) >= min_dim:
            roi_x1 = base_x1 + pad_l
            roi_x2 = base_x2 - pad_r
        if (base_y2 - pad_b) - (base_y1 + pad_t) >= min_dim:
            roi_y1 = base_y1 + pad_t
            roi_y2 = base_y2 - pad_b

        # Detect cool-blue PVC rail columns/rows in outer ~11.5% L / ~7.2% R / ~11% T / ~9% B
        lab_tl = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
        hsv_tl = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2HSV)
        r_f = small_rgb[:, :, 0].astype(np.float32)
        b_f = small_rgb[:, :, 2].astype(np.float32)
        cool_blue_px = (
            (lab_tl[:, :, 0] < 214.0)
            & (np.abs(lab_tl[:, :, 1] - 128.0) <= 7.0)
            & (
                ((lab_tl[:, :, 2] < 126.0) & ((b_f - r_f) >= 4.0) & (hsv_tl[:, :, 1] < 85))
                | ((lab_tl[:, :, 2] < 124.5) & ((b_f - r_f) >= 2.5) & (hsv_tl[:, :, 1] < 75))
            )
        )

        max_l = min(base_x2 - min_dim, base_x1 + int(round(0.115 * rw_roi)))
        min_r = max(roi_x1 + min_dim, base_x2 - int(round(0.072 * rw_roi)))
        max_t = min(base_y2 - min_dim, base_y1 + int(round(0.110 * rh_roi)))
        min_b = max(roi_y1 + min_dim, base_y2 - int(round(0.090 * rh_roi)))

        # Trim contiguous cool-blue PVC rail columns/rows inward from the 5% base ring
        span_y0 = min(roi_y2 - 2, roi_y1 + int(round((roi_y2 - roi_y1) * 0.12)))
        span_y1 = max(span_y0 + 2, roi_y2 - int(round((roi_y2 - roi_y1) * 0.12)))
        span_x0 = min(roi_x2 - 2, roi_x1 + int(round((roi_x2 - roi_x1) * 0.12)))
        span_x1 = max(span_x0 + 2, roi_x2 - int(round((roi_x2 - roi_x1) * 0.12)))

        while roi_x1 < max_l and float(cool_blue_px[span_y0:span_y1, roi_x1].mean()) >= 0.35:
            roi_x1 += 1
        while roi_x2 - 1 > min_r and float(cool_blue_px[span_y0:span_y1, roi_x2 - 1].mean()) >= 0.35:
            roi_x2 -= 1
        while roi_y1 < max_t and float(cool_blue_px[roi_y1, span_x0:span_x1].mean()) >= 0.35:
            roi_y1 += 1
        while roi_y2 - 1 > min_b and float(cool_blue_px[roi_y2 - 1, span_x0:span_x1].mean()) >= 0.35:
            roi_y2 -= 1

        rail_mask = np.zeros((sh, sw), dtype=bool)
        rail_mask[:, :roi_x1] = True
        rail_mask[:, roi_x2:] = True
        rail_mask[:roi_y1, :] = True
        rail_mask[roi_y2:, :] = True
        # Also suppress isolated cool-blue PVC pixels inside the extended rail bands
        outer_band = np.zeros((sh, sw), dtype=bool)
        outer_band[:, :max_l] = True
        outer_band[:, min_r:] = True
        outer_band[:max_t, :] = True
        outer_band[min_b:, :] = True
        rail_mask |= (outer_band & cool_blue_px)
        return (roi_x1, roi_y1, roi_x2, roi_y2), rail_mask

    return (roi_x1, roi_y1, roi_x2, roi_y2), None


def _build_edge_detection_channels(
    bgr: np.ndarray,
    roi_bounds: Optional[tuple[int, int, int, int]] = None,
) -> dict[str, np.ndarray]:
    """
    Fast in-memory desaturated + chroma-contrast pre-pass for physical card edge detection.
    Never writes to disk and never mutates the caller's original full-color image.
    Returns Lab, corner-sampled bg_lab, CLAHE+unsharp luminance (L_enh), paper-vs-sleeve
    chroma map (C_warm), and 1D Sobel magnitude channels for both.
    """
    sh, sw = bgr.shape[:2]
    lab_u8 = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    lab_f = lab_u8.astype(np.float32)

    if roi_bounds is not None:
        rx1, ry1, rx2, ry2 = roi_bounds
        rx1 = max(0, min(sw - 16, int(rx1)))
        ry1 = max(0, min(sh - 16, int(ry1)))
        rx2 = max(rx1 + 16, min(sw, int(rx2)))
        ry2 = max(ry1 + 16, min(sh, int(ry2)))
        cs_x = max(6, int((rx2 - rx1) * 0.04))
        cs_y = max(6, int((ry2 - ry1) * 0.04))
        bg_lab_samples = np.concatenate([
            lab_f[ry1:ry1 + cs_y, rx1:rx1 + cs_x, :].reshape(-1, 3),
            lab_f[ry1:ry1 + cs_y, rx2 - cs_x:rx2, :].reshape(-1, 3),
            lab_f[ry2 - cs_y:ry2, rx1:rx1 + cs_x, :].reshape(-1, 3),
            lab_f[ry2 - cs_y:ry2, rx2 - cs_x:rx2, :].reshape(-1, 3),
        ], axis=0)
    else:
        cs_x = max(8, int(sw * 0.04))
        cs_y = max(8, int(sh * 0.04))
        bg_lab_samples = np.concatenate([
            lab_f[:cs_y, :cs_x, :].reshape(-1, 3),
            lab_f[:cs_y, -cs_x:, :].reshape(-1, 3),
            lab_f[-cs_y:, :cs_x, :].reshape(-1, 3),
            lab_f[-cs_y:, -cs_x:, :].reshape(-1, 3),
        ], axis=0)
    bg_lab = np.median(bg_lab_samples, axis=0)

    # Enhanced desaturated luminance: CLAHE + Unsharp Mask
    l_u8 = lab_u8[:, :, 0]
    l_clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(l_u8)
    blur = cv2.GaussianBlur(l_clahe, (0, 0), sigmaX=1.5)
    l_enh_u8 = cv2.addWeighted(l_clahe, 1.8, blur, -0.8, 0)
    l_enh = l_enh_u8.astype(np.float32)
    gx_enh = np.abs(cv2.Sobel(l_enh, cv2.CV_32F, 1, 0, ksize=3))
    gy_enh = np.abs(cv2.Sobel(l_enh, cv2.CV_32F, 0, 1, ksize=3))

    # Paper-vs-sleeve chroma map: Lab b* delta + subtle a* delta
    b_delta = lab_f[:, :, 2] - float(bg_lab[2])
    a_delta = np.abs(lab_f[:, :, 1] - float(bg_lab[1]))
    c_warm = (b_delta + 0.35 * a_delta).astype(np.float32)
    cgx = np.abs(cv2.Sobel(c_warm, cv2.CV_32F, 1, 0, ksize=3))
    cgy = np.abs(cv2.Sobel(c_warm, cv2.CV_32F, 0, 1, ksize=3))

    return {
        "lab": lab_f,
        "bg_lab": bg_lab,
        "L_enh": l_enh,
        "C_warm": c_warm,
        "gx_enh": gx_enh,
        "gy_enh": gy_enh,
        "cgx": cgx,
        "cgy": cgy,
    }


def _detect_light_bed_shadow_edges(
    lab: np.ndarray,
    gx: np.ndarray,
    gy: np.ndarray,
    best_comp: tuple[int, int, int, int],
    bg_lab: np.ndarray,
    l_enh: Optional[np.ndarray] = None,
    c_warm: Optional[np.ndarray] = None,
    cgx: Optional[np.ndarray] = None,
    cgy: Optional[np.ndarray] = None,
    return_hits: bool = False,
    roi_bounds: Optional[tuple[int, int, int, int]] = None,
) -> Optional[tuple[int, int, int, int]] | tuple[Optional[tuple[int, int, int, int]], dict[str, bool]]:
    """
    On light/white scanner beds (bg_lab[0] >= 150), scans inward from the outer
    margin along 7 strips per side to detect the thin dark-gray drop-shadow bevel
    (or paper-vs-sleeve chroma step on C_warm) at the physical card-stock boundary
    so white-bordered cards never collapse onto their inner printed frame.
    """
    empty_hits = {"left": False, "right": False, "top": False, "bottom": False}
    if float(bg_lab[0]) < 150.0:
        return (None, empty_hits) if return_hits else None
    sh, sw = lab.shape[:2]
    if roi_bounds is not None:
        roi_x1 = max(0, min(sw - 16, int(roi_bounds[0])))
        roi_y1 = max(0, min(sh - 16, int(roi_bounds[1])))
        roi_x2 = max(roi_x1 + 16, min(sw, int(roi_bounds[2])))
        roi_y2 = max(roi_y1 + 16, min(sh, int(roi_bounds[3])))
    else:
        roi_x1, roi_y1, roi_x2, roi_y2 = 0, 0, sw, sh
    roi_w = max(16, roi_x2 - roi_x1)
    roi_h = max(16, roi_y2 - roi_y1)
    bx1, by1, bx2, by2 = best_comp
    bw_c = max(40, bx2 - bx1)
    bh_c = max(40, by2 - by1)
    l_raw = lab[:, :, 0]
    l_ch = l_enh if l_enh is not None else l_raw

    def _find_side_shadow(side: str) -> tuple[Optional[int], bool]:
        n_strips = 7
        if side in ("left", "right"):
            span_lo = max(roi_y1 + 4, int(by1 + bh_c * 0.22))
            span_hi = min(roi_y2 - 4, int(by2 - bh_c * 0.22))
            if span_hi - span_lo < 25:
                return None, False
            step = (span_hi - span_lo) / float(n_strips)
            limit_in = min(roi_x1 + int(roi_w * 0.24), bx1 + 1) if side == "left" else max(roi_x2 - int(roi_w * 0.24), bx2 - 1)
        else:
            span_lo = max(roi_x1 + 4, int(bx1 + bw_c * 0.22))
            span_hi = min(roi_x2 - 4, int(bx2 - bw_c * 0.22))
            if span_hi - span_lo < 25:
                return None, False
            step = (span_hi - span_lo) / float(n_strips)
            limit_in = min(roi_y1 + int(roi_h * 0.24), by1 + 1) if side == "top" else max(roi_y2 - int(roi_h * 0.24), by2 - 1)

        hits: list[tuple[int, int, bool]] = []
        for s_i in range(n_strips):
            s_mid = int(round(span_lo + (s_i + 0.5) * step))
            s0 = max(0, s_mid - 2)
            s1 = min((sh if side in ("left", "right") else sw), s_mid + 3)
            if side in ("left", "right"):
                prof = np.median(l_ch[s0:s1, :], axis=0)
                prof_raw = np.median(l_raw[s0:s1, :], axis=0)
                g_prof = np.mean(gx[s0:s1, :], axis=0)
                c_prof = np.median(c_warm[s0:s1, :], axis=0) if c_warm is not None else None
                cg_prof = np.mean(cgx[s0:s1, :], axis=0) if cgx is not None else None
                dim = sw
            else:
                prof = np.median(l_ch[:, s0:s1], axis=1)
                prof_raw = np.median(l_raw[:, s0:s1], axis=1)
                g_prof = np.mean(gy[:, s0:s1], axis=1)
                c_prof = np.median(c_warm[:, s0:s1], axis=1) if c_warm is not None else None
                cg_prof = np.mean(cgy[:, s0:s1], axis=1) if cgy is not None else None
                dim = sh

            best_pos = None
            best_score = 0.0
            best_is_bevel = False
            roi_lo = roi_x1 if side in ("left", "right") else roi_y1
            roi_hi = roi_x2 if side in ("left", "right") else roi_y2
            roi_dim = max(16, roi_hi - roi_lo)
            if side in ("left", "top"):
                lo = max(2, roi_lo)
                hi = min(roi_hi - 16, limit_in)
                if hi <= lo + 4:
                    continue
                for idx in range(lo + 2, hi):
                    val = float(prof[idx])
                    is_l_min = (val <= float(prof[idx - 1]) and val <= float(prof[idx + 1]))
                    has_c_step = False
                    c_step_val = 0.0
                    if c_prof is not None and cg_prof is not None and float(cg_prof[idx]) >= 4.0:
                        c_out = float(np.median(c_prof[max(roi_lo, idx - 16):max(roi_lo + 1, idx - 2)]))
                        c_in = float(np.median(c_prof[min(dim - 1, idx + 2):min(dim, idx + 14)]))
                        c_step_val = c_in - c_out
                        has_c_step = c_step_val >= 6.5
                    if not is_l_min and not has_c_step:
                        continue
                    out_seg = prof[max(roi_lo, idx - 22):max(roi_lo + 1, idx - 2)]
                    in_seg = prof[min(dim - 1, idx + 2):min(dim, idx + 14)]
                    out_raw_seg = prof_raw[max(roi_lo, idx - 22):max(roi_lo + 1, idx - 2)]
                    in_raw_seg = prof_raw[min(dim - 1, idx + 2):min(dim, idx + 14)]
                    if out_seg.size < 2 or in_seg.size < 2:
                        continue
                    l_out = float(np.percentile(out_seg, 85))
                    l_in = float(np.median(in_seg))
                    l_out_raw = float(np.percentile(out_raw_seg, 85))
                    l_in_raw = float(np.median(in_raw_seg))
                    if l_out_raw < 170.0:
                        continue
                    dip_out = l_out - val
                    dip_in = l_in - val
                    val_raw = float(prof_raw[idx])
                    dip_out_raw = l_out_raw - val_raw
                    dip_in_raw = l_in_raw - val_raw
                    is_shadow_valley = (
                        is_l_min
                        and l_in_raw >= 170.0
                        and dip_out >= 9.5
                        and dip_in >= 9.5
                        and dip_out_raw >= 5.5
                        and dip_in_raw >= 5.5
                    )
                    is_dark_edge = is_l_min and (l_in_raw < 170.0 and dip_out >= 14.0 and float(g_prof[idx]) >= 10.0)
                    if not (is_shadow_valley or is_dark_edge or has_c_step):
                        continue
                    depth = min(dip_out, dip_in) if is_shadow_valley else (dip_out * 0.75 if is_dark_edge else c_step_val * 1.1)
                    # Prefer physical card-edge shadow over faint sleeve rim near extreme edge
                    score = depth + (4.0 if l_in_raw >= 198.0 else 0.0) - (6.0 if (idx - roi_lo) < int(roi_dim * 0.022) and depth < 12.0 else 0.0)
                    if score > best_score:
                        best_score = score
                        best_pos = idx
                        best_is_bevel = bool(is_shadow_valley or has_c_step)
                    depth_raw = min(dip_out_raw, dip_in_raw) if is_shadow_valley else 0.0
                    if is_shadow_valley and (((idx - roi_lo) >= int(roi_dim * 0.022) and depth_raw >= 12.0) or depth_raw >= 18.0):
                        break
            else:
                lo = max(roi_lo + 16, limit_in)
                hi = min(dim - 2, roi_hi)
                if hi <= lo + 4:
                    continue
                for idx in range(hi - 3, lo, -1):
                    val = float(prof[idx])
                    is_l_min = (val <= float(prof[idx - 1]) and val <= float(prof[idx + 1]))
                    has_c_step = False
                    c_step_val = 0.0
                    if c_prof is not None and cg_prof is not None and float(cg_prof[idx]) >= 4.0:
                        c_out = float(np.median(c_prof[min(roi_hi - 1, idx + 2):min(roi_hi, idx + 16)]))
                        c_in = float(np.median(c_prof[max(0, idx - 14):max(1, idx - 2)]))
                        c_step_val = c_in - c_out
                        has_c_step = c_step_val >= 6.5
                    if not is_l_min and not has_c_step:
                        continue
                    out_seg = prof[min(roi_hi - 1, idx + 2):min(roi_hi, idx + 22)]
                    in_seg = prof[max(0, idx - 14):max(1, idx - 2)]
                    out_raw_seg = prof_raw[min(roi_hi - 1, idx + 2):min(roi_hi, idx + 22)]
                    in_raw_seg = prof_raw[max(0, idx - 14):max(1, idx - 2)]
                    if out_seg.size < 2 or in_seg.size < 2:
                        continue
                    l_out = float(np.percentile(out_seg, 85))
                    l_in = float(np.median(in_seg))
                    l_out_raw = float(np.percentile(out_raw_seg, 85))
                    l_in_raw = float(np.median(in_raw_seg))
                    if l_out_raw < 170.0:
                        continue
                    dip_out = l_out - val
                    dip_in = l_in - val
                    val_raw = float(prof_raw[idx])
                    dip_out_raw = l_out_raw - val_raw
                    dip_in_raw = l_in_raw - val_raw
                    is_shadow_valley = (
                        is_l_min
                        and l_in_raw >= 170.0
                        and dip_out >= 9.5
                        and dip_in >= 9.5
                        and dip_out_raw >= 5.5
                        and dip_in_raw >= 5.5
                    )
                    is_dark_edge = is_l_min and (l_in_raw < 170.0 and dip_out >= 14.0 and float(g_prof[idx]) >= 10.0)
                    if not (is_shadow_valley or is_dark_edge or has_c_step):
                        continue
                    depth = min(dip_out, dip_in) if is_shadow_valley else (dip_out * 0.75 if is_dark_edge else c_step_val * 1.1)
                    score = depth + (4.0 if l_in_raw >= 198.0 else 0.0) - (6.0 if (roi_hi - idx) < int(roi_dim * 0.022) and depth < 12.0 else 0.0)
                    if score > best_score:
                        best_score = score
                        best_pos = idx
                        best_is_bevel = bool(is_shadow_valley or has_c_step)
                    depth_raw = min(dip_out_raw, dip_in_raw) if is_shadow_valley else 0.0
                    if is_shadow_valley and (((roi_hi - idx) >= int(roi_dim * 0.022) and depth_raw >= 12.0) or depth_raw >= 18.0):
                        break

            if best_pos is not None and best_score >= 7.0:
                hits.append((s_i, best_pos, best_is_bevel))

        if len(hits) < 3:
            return None, False
        xs_h = np.array([h[0] for h in hits], dtype=np.float32)
        ys_h = np.array([h[1] for h in hits], dtype=np.float32)
        slope, intercept = np.polyfit(xs_h, ys_h, 1)
        residuals = np.abs(ys_h - (slope * xs_h + intercept))
        inlier_mask = residuals < 4.5
        inliers = ys_h[inlier_mask]
        if inliers.size < 3:
            return None, False
        bevel_cnt = sum(1 for k, h in enumerate(hits) if inlier_mask[k] and h[2])
        return int(round(float(np.median(inliers)))), (bevel_cnt >= 3)

    nx1, bx1_bevel = _find_side_shadow("left")
    nx2, bx2_bevel = _find_side_shadow("right")
    ny1, by1_bevel = _find_side_shadow("top")
    ny2, by2_bevel = _find_side_shadow("bottom")

    shadow_hits = {
        "left": bool(nx1 is not None and (bx1_bevel or nx1 < bx1 - 3)),
        "right": bool(nx2 is not None and (bx2_bevel or nx2 > bx2 + 3)),
        "top": bool(ny1 is not None and (by1_bevel or ny1 < by1 - 3)),
        "bottom": bool(ny2 is not None and (by2_bevel or ny2 > by2 + 3)),
    }

    # Never collapse inward onto the printed frame: only expand or refine within 2px of best_comp.
    # If best_comp is already a Mini (ar <= 0.63), cap horizontal expansion to 3% of sw so we never
    # snap outward across empty sleeve onto the standard-sized penny-sleeve pocket rim.
    comp_ar = bw_c / float(max(1, bh_c))
    max_mini_pad = max(12, int(sw * 0.03)) if (0.50 <= comp_ar <= 0.63) else sw
    rx1 = nx1 if (nx1 is not None and nx1 <= bx1 + 2 and (bx1 - nx1) <= max_mini_pad) else bx1
    rx2 = nx2 if (nx2 is not None and nx2 >= bx2 - 2 and (nx2 - bx2) <= max_mini_pad) else bx2
    ry1 = ny1 if (ny1 is not None and ny1 <= by1 + 2) else by1
    ry2 = ny2 if (ny2 is not None and ny2 >= by2 - 2) else by2

    rw = max(40, rx2 - rx1)
    rh = max(40, ry2 - ry1)
    ar = rw / float(rh)
    valid_ar = (
        (0.65 <= ar <= 0.79)
        or (1.26 <= ar <= 1.54)
        or (0.51 <= ar <= 0.63)
        or (1.58 <= ar <= 1.92)
    )
    if not valid_ar:
        return (None, shadow_hits) if return_hits else None
    if (rx1, ry1, rx2, ry2) == (bx1, by1, bx2, by2):
        return (None, shadow_hits) if return_hits else None
    res_box = (rx1, ry1, rx2, ry2)
    return (res_box, shadow_hits) if return_hits else res_box


def estimate_card_skew_deg(
    img: Image.Image,
    card_box: tuple[int, int, int, int],
    holder_type: Optional[str] = None,
    weak_edge_hint: Optional[str] = None,
) -> float:
    """
    Estimates physical card rotation in degrees (clamped to [-6.0, +6.0]).
    Positive = clockwise tilt (matching SVG rotate(+deg)).
    When `weak_edge_hint` is provided (e.g., 'bottom' on 0-deg fanfold scans),
    fits skew ONLY on the 3 strong physical edges and skips interior HoughLinesP
    fallback so card artwork never corrupts physical skew.
    """
    w, h = img.size
    if w < 60 or h < 60:
        return 0.0
    h_type = str(holder_type or "").strip().lower() or None
    w_hint = str(weak_edge_hint or "").strip().lower() or None
    if w_hint not in ("top", "bottom", "left", "right"):
        w_hint = None

    scale = 800.0 / max(w, h)
    sw, sh = max(80, int(round(w * scale))), max(80, int(round(h * scale)))
    small = cv2.resize(np.array(img.convert("RGB")), (sw, sh), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB).astype(np.float32)
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY).astype(np.float32)
    l_ch = lab[:, :, 0]
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))

    if h_type in ("semi_rigid", "toploader", "penny_sleeve"):
        (rx1_b, ry1_b, rx2_b, ry2_b), _ = _compute_holder_roi_and_masks(small, h_type)
        cs_x = max(6, int((rx2_b - rx1_b) * 0.04))
        cs_y = max(6, int((ry2_b - ry1_b) * 0.04))
        bg_l = float(np.median(np.concatenate([
            l_ch[ry1_b:ry1_b + cs_y, rx1_b:rx1_b + cs_x].ravel(),
            l_ch[ry1_b:ry1_b + cs_y, rx2_b - cs_x:rx2_b].ravel(),
            l_ch[ry2_b - cs_y:ry2_b, rx1_b:rx1_b + cs_x].ravel(),
            l_ch[ry2_b - cs_y:ry2_b, rx2_b - cs_x:rx2_b].ravel(),
        ])))
    else:
        cs_x, cs_y = max(6, int(sw * 0.04)), max(6, int(sh * 0.04))
        bg_l = float(np.median(np.concatenate([
            l_ch[:cs_y, :cs_x].ravel(), l_ch[:cs_y, -cs_x:].ravel(),
            l_ch[-cs_y:, :cs_x].ravel(), l_ch[-cs_y:, -cs_x:].ravel(),
        ])))
    light_bed = bg_l >= 150.0

    # Stage 1 Fanfold Orthogonal Grid-Snap fast path: use fine-grid 17-strip RANSAC
    # sloped line fits on the 3 holder-aware physical edges (Top, Left, Right) with
    # orthogonal angle consensus so internal artwork/Chrome patterns never corrupt skew.
    if h_type in ("semi_rigid", "toploader", "penny_sleeve") and w_hint == "bottom" and light_bed:
        ch_ff = _build_edge_detection_channels(small[:, :, ::-1].copy(), roi_bounds=(rx1_b, ry1_b, rx2_b, ry2_b))
        ff_res = _detect_holder_fanfold_card_edges(
            small,
            ch_ff["lab"],
            ch_ff["gx_enh"],
            ch_ff["gy_enh"],
            ch_ff["cgx"],
            ch_ff["cgy"],
            (rx1_b, ry1_b, rx2_b, ry2_b),
            h_type,
            return_line_fit=True,
        )
        if ff_res is not None:
            _, _, _, ff_meta = ff_res
            ff_skew = float(ff_meta.get("skew_deg", 0.0) or 0.0)
            if abs(ff_skew) < 0.15:
                return 0.0
            return round(float(np.clip(ff_skew, -4.5, 4.5)), 2)

    x1 = int(round(card_box[0] * scale))
    y1 = int(round(card_box[1] * scale))
    x2 = int(round(card_box[2] * scale))
    y2 = int(round(card_box[3] * scale))
    cw = max(40, x2 - x1)
    ch = max(40, y2 - y1)

    angles: list[float] = []

    def _fit_edge_angle(side: str) -> Optional[float]:
        n_strips = 9
        pts_u: list[float] = []
        pts_v: list[float] = []
        band = 18
        if side in ("top", "bottom"):
            u0, u1 = max(4, int(x1 + cw * 0.20)), min(sw - 4, int(x2 - cw * 0.20))
            v_ref = y1 if side == "top" else y2
        else:
            u0, u1 = max(4, int(y1 + ch * 0.20)), min(sh - 4, int(y2 - ch * 0.20))
            v_ref = x1 if side == "left" else x2
        if u1 - u0 < 36:
            return None
        step = (u1 - u0) / float(n_strips)
        for i in range(n_strips):
            a = int(round(u0 + i * step))
            b = max(a + 2, int(round(u0 + (i + 1) * step)))
            u_mid = 0.5 * (a + b)
            if side in ("top", "bottom"):
                v_lo, v_hi = max(1, v_ref - band), min(sh - 2, v_ref + band)
                if v_hi <= v_lo + 3:
                    continue
                l_seg = np.median(l_ch[v_lo:v_hi, a:b], axis=1)
                g_seg = np.mean(gy[v_lo:v_hi, a:b], axis=1)
            else:
                v_lo, v_hi = max(1, v_ref - band), min(sw - 2, v_ref + band)
                if v_hi <= v_lo + 3:
                    continue
                l_seg = np.median(l_ch[a:b, v_lo:v_hi], axis=0)
                g_seg = np.mean(gx[a:b, v_lo:v_hi], axis=0)
            pos = None
            if light_bed and l_seg.size >= 5:
                # Prefer local L* minimum (drop-shadow valley) if deep enough
                min_i = int(np.argmin(l_seg))
                if 1 <= min_i < len(l_seg) - 1:
                    edge_ref = max(float(np.max(l_seg[:min_i])), float(np.max(l_seg[min_i + 1:])))
                    if edge_ref - float(l_seg[min_i]) >= 6.0:
                        pos = v_lo + min_i
            if pos is None and float(np.max(g_seg)) >= 6.0:
                pos = v_lo + int(np.argmax(g_seg))
            if pos is not None:
                pts_u.append(u_mid)
                pts_v.append(float(pos))

        if len(pts_u) < 5:
            return None
        u_arr = np.array(pts_u, dtype=np.float64)
        v_arr = np.array(pts_v, dtype=np.float64)
        # Drop 2 worst residuals iteratively
        for _ in range(min(2, len(u_arr) - 5)):
            m, c = np.polyfit(u_arr, v_arr, 1)
            res = np.abs(v_arr - (m * u_arr + c))
            worst = int(np.argmax(res))
            u_arr = np.delete(u_arr, worst)
            v_arr = np.delete(v_arr, worst)
        m, c = np.polyfit(u_arr, v_arr, 1)
        res = np.abs(v_arr - (m * u_arr + c))
        if float(np.median(res)) > 2.2:
            return None
        # Positive slope dv/du on top/bottom means clockwise (+deg); on left/right dx/dy>0 means counter-clockwise (-deg)
        deg = float(np.degrees(np.arctan(m)))
        if side in ("left", "right"):
            deg = -deg
        if abs(deg) > 6.5:
            return None
        return deg

    fit_sides = (
        tuple(s for s in ("top", "bottom", "left", "right") if s != w_hint)
        if w_hint is not None
        else ("top", "bottom", "left", "right")
    )
    for s in fit_sides:
        d = _fit_edge_angle(s)
        if d is not None:
            angles.append(d)

    # HoughLinesP corroboration if fewer than 2 clean edge fits (skipped when weak_edge_hint is set so interior artwork never corrupts physical skew)
    if len(angles) < 2 and w_hint is None:
        edges = cv2.Canny(gray.astype(np.uint8), 30, 100)
        lines = cv2.HoughLinesP(edges, 1, np.pi / 720.0, threshold=60, minLineLength=int(min(cw, ch) * 0.30), maxLineGap=12)
        if lines is not None:
            for ln in lines[:80]:
                lx1, ly1, lx2, ly2 = [float(v) for v in ln[0]]
                dx, dy = lx2 - lx1, ly2 - ly1
                if abs(dx) > abs(dy) * 4.0:
                    deg = float(np.degrees(np.arctan2(dy, dx)))
                    if deg > 90:
                        deg -= 180
                    elif deg < -90:
                        deg += 180
                    if abs(deg) <= 6.5 and (abs(ly1 - y1) <= 22 or abs(ly1 - y2) <= 22):
                        angles.append(deg)
                elif abs(dy) > abs(dx) * 4.0:
                    deg = -float(np.degrees(np.arctan2(dx, dy)))
                    if deg > 90:
                        deg -= 180
                    elif deg < -90:
                        deg += 180
                    if abs(deg) <= 6.5 and (abs(lx1 - x1) <= 22 or abs(lx1 - x2) <= 22):
                        angles.append(deg)

    if len(angles) < 2:
        return 0.0
    arr_a = np.array(angles, dtype=np.float64)
    if float(np.std(arr_a)) > 1.8:
        return 0.0
    med = float(np.median(arr_a))
    if abs(med) < 0.15:
        return 0.0
    return round(float(np.clip(med, -6.0, 6.0)), 2)


def _deskew_image_and_box(
    img: Image.Image,
    card_box: tuple[int, int, int, int],
    skew_deg: float,
    min_abs_deg: float = 0.35,
) -> tuple[Image.Image, tuple[int, int, int, int], Optional[np.ndarray]]:
    """
    Rotates a working copy around the card center by `-skew_deg` (using OpenCV positive
    CCW angle = +skew_deg) when abs(skew_deg) >= min_abs_deg, returning `(deskewed_img, box, M_inv)`.
    """
    if abs(float(skew_deg)) < float(min_abs_deg):
        return img, card_box, None
    arr = np.array(img.convert("RGB"))
    ih, iw = arr.shape[:2]
    x1, y1, x2, y2 = card_box
    cx = 0.5 * (x1 + x2)
    cy = 0.5 * (y1 + y2)
    M = cv2.getRotationMatrix2D((cx, cy), float(skew_deg), 1.0)
    M_inv = cv2.invertAffineTransform(M)
    warped = cv2.warpAffine(arr, M, (iw, ih), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return Image.fromarray(warped), card_box, M_inv


def _infer_card_format_from_box_dims(cw: int, ch: int, expected_format: Optional[str] = None) -> str:
    ef = str(expected_format or "").strip().lower()
    if ef in ("standard", "mini", "oversized", "non_standard"):
        return ef
    ar = float(max(1, cw)) / float(max(1, ch))
    if (0.64 <= ar <= 0.79) or (1.26 <= ar <= 1.54):
        return "standard"
    if (0.49 <= ar <= 0.64) or (1.56 <= ar <= 1.94):
        return "mini"
    return "non_standard"


def _polish_box_full_res(
    rgb_arr: np.ndarray,
    box: tuple[int, int, int, int],
    inferred_side: Optional[str] = None,
    inferred_snapped: bool = False,
    card_format: str = "standard",
    pad_px: int = 3,
) -> tuple[int, int, int, int]:
    """
    Refines an axis-aligned card box to <= 1 px accuracy on full-resolution scans
    (eliminating 800px downscale quantization) without jumping onto inner borders.
    """
    ih, iw = rgb_arr.shape[:2]
    if max(iw, ih) <= 820:
        return box
    x1, y1, x2, y2 = [int(v) for v in box]
    cw, ch = x2 - x1, y2 - y1
    if cw < 60 or ch < 60:
        return box

    lab_l = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2LAB)[:, :, 0].astype(np.float32)
    gray = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2GRAY).astype(np.float32)

    mid_y0 = max(0, y1 + int(ch * 0.22))
    mid_y1 = min(ih, y2 - int(ch * 0.22))
    mid_x0 = max(0, x1 + int(cw * 0.22))
    mid_x1 = min(iw, x2 - int(cw * 0.22))
    if mid_y1 - mid_y0 < 24 or mid_x1 - mid_x0 < 24:
        return box

    def _refine_1d(pos: int, side: str) -> int:
        dim = iw if side in ("left", "right") else ih
        lo = max(1, pos - pad_px - 2)
        hi = min(dim - 2, pos + pad_px + 2)
        if hi <= lo + 4:
            return pos
        if side in ("left", "right"):
            l_strip = np.median(lab_l[mid_y0:mid_y1, lo:hi + 1], axis=0)
            g_patch = gray[mid_y0:mid_y1, lo:hi + 1]
            g_strip = np.mean(np.abs(cv2.Sobel(g_patch, cv2.CV_32F, 1, 0, ksize=3)), axis=0)
        else:
            l_strip = np.median(lab_l[lo:hi + 1, mid_x0:mid_x1], axis=1)
            g_patch = gray[lo:hi + 1, mid_x0:mid_x1]
            g_strip = np.mean(np.abs(cv2.Sobel(g_patch, cv2.CV_32F, 0, 1, ksize=3)), axis=1)

        inner_lo = max(1, pos - pad_px - lo)
        inner_hi = min(len(l_strip) - 2, pos + pad_px - lo)
        if inner_hi < inner_lo:
            return pos

        # Prefer clean dark drop-shadow valley on light beds (use contiguous trough centroid for wide/flat valleys)
        sub_l = l_strip[inner_lo:inner_hi + 1]
        min_rel = int(np.argmin(sub_l))
        min_idx = inner_lo + min_rel
        l_min = float(l_strip[min_idx])
        l_left = float(np.max(l_strip[:min_idx])) if min_idx > 0 else l_min
        l_right = float(np.max(l_strip[min_idx + 1:])) if min_idx + 1 < len(l_strip) else l_min
        if (l_left - l_min) >= 6.0 and (l_right - l_min) >= 6.0:
            trough_tol = min(10.0, max(0.8, 0.10 * min(l_left - l_min, l_right - l_min)))
            plateau = np.where(sub_l <= l_min + trough_tol)[0]
            if plateau.size > 1:
                splits = np.where(np.diff(plateau) > 1)[0] + 1
                for run in np.split(plateau, splits):
                    if min_rel in run:
                        min_rel = int(round(float(np.mean(run))))
                        break
            return lo + inner_lo + min_rel

        # Otherwise snap to crisp step gradient peak
        sub_g = g_strip[inner_lo:inner_hi + 1]
        if float(np.max(sub_g)) >= 12.0:
            return lo + inner_lo + int(np.argmax(sub_g))
        return pos

    nx1 = x1 if (inferred_side == "left" and not inferred_snapped) else _refine_1d(x1, "left")
    nx2 = x2 if (inferred_side == "right" and not inferred_snapped) else _refine_1d(x2, "right")
    ny1 = y1 if (inferred_side == "top" and not inferred_snapped) else _refine_1d(y1, "top")
    ny2 = y2 if (inferred_side == "bottom" and not inferred_snapped) else _refine_1d(y2, "bottom")

    # If one edge was aspect-projected (un-snapped), recompute exact projection at full resolution
    if inferred_side in ("left", "right", "top", "bottom") and not inferred_snapped:
        is_land = (nx2 - nx1) > (ny2 - ny1)
        if card_format == "mini":
            t_ar = (2.625 / 1.5) if is_land else (1.5 / 2.625)
        elif card_format == "standard":
            t_ar = 1.400 if is_land else (2.5 / 3.5)
        else:
            t_ar = None
        if t_ar is not None:
            if inferred_side == "bottom":
                ny2 = int(np.clip(int(round(ny1 + (nx2 - nx1) / t_ar)), ny1 + 40, ih))
            elif inferred_side == "top":
                ny1 = int(np.clip(int(round(ny2 - (nx2 - nx1) / t_ar)), 0, ny2 - 40))
            elif inferred_side == "right":
                nx2 = int(np.clip(int(round(nx1 + (ny2 - ny1) * t_ar)), nx1 + 40, iw))
            elif inferred_side == "left":
                nx1 = int(np.clip(int(round(nx2 - (ny2 - ny1) * t_ar)), 0, nx2 - 40))

    nx1 = max(0, min(iw - 40, nx1))
    ny1 = max(0, min(ih - 40, ny1))
    nx2 = max(nx1 + 40, min(iw, nx2))
    ny2 = max(ny1 + 40, min(ih, ny2))
    return (nx1, ny1, nx2, ny2)


def deskew_scan_and_refine_geometry(
    img: Image.Image,
    box: tuple[int, int, int, int],
    skew_deg: Optional[float] = None,
    edge_meta: Optional[dict] = None,
    holder_type: Optional[str] = None,
    weak_edge_hint: Optional[str] = None,
    min_abs_deg: float = 0.15,
) -> tuple[Image.Image, tuple[int, int, int, int], dict]:
    """
    Stages 2 & 3 of Orthogonal Grid-Snap Alignment:
      - Stage 2 (Snap to Orthogonal Grid First): resolves the Stage 1 rigid tilt angle
        `skew_deg` (from explicit argument, `edge_meta["estimated_skew_deg"]`, or
        `estimate_card_skew_deg`), clamps safely to `[-4.5, +4.5]`, and when
        `abs(skew_deg) >= min_abs_deg` (`0.15 deg`), deskews the raw scan by `-skew_deg`
        around the card center using `cv2.warpAffine(..., flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE)` (zero black corners!).
      - Stage 3 (Grid-Aligned Re-Snap & Missing Edge Projection): re-runs locked 1D edge
        detection (`detect_physical_card_box`) on the squared-up orthogonal image so
        Top/Left/Right lock coherently to <= 1-2 px and the weak edge (Bottom) projects
        cleanly on the orthogonal pixel grid, followed by full-resolution micro-polish.

    Returns `(deskewed_img, refined_box, side_geometry_dict)`.
    """
    iw, ih = img.size
    x1, y1, x2, y2 = [int(v) for v in box]
    x1 = max(0, min(iw - 1, x1))
    y1 = max(0, min(ih - 1, y1))
    x2 = max(x1 + 1, min(iw, x2))
    y2 = max(y1 + 1, min(ih, y2))

    if skew_deg is None:
        meta_skew = edge_meta.get("estimated_skew_deg") if isinstance(edge_meta, dict) else None
        if meta_skew is not None:
            raw_skew = float(meta_skew)
        else:
            raw_skew = float(
                estimate_card_skew_deg(
                    img,
                    (x1, y1, x2, y2),
                    holder_type=holder_type,
                    weak_edge_hint=weak_edge_hint,
                )
            )
    else:
        raw_skew = float(skew_deg or 0.0)
    clamped_skew = float(np.clip(raw_skew, -4.5, 4.5))
    deskew_applied = abs(clamped_skew) >= float(min_abs_deg)

    final_edge_meta = dict(edge_meta) if isinstance(edge_meta, dict) else {}
    refined_box = (x1, y1, x2, y2)
    deskewed_img = img

    if deskew_applied:
        arr = np.array(img.convert("RGB"))
        cx = 0.5 * (x1 + x2)
        cy = 0.5 * (y1 + y2)
        M_deskew = cv2.getRotationMatrix2D((cx, cy), clamped_skew, 1.0)
        warped = cv2.warpAffine(
            arr,
            M_deskew,
            (iw, ih),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )
        deskewed_img = Image.fromarray(warped)

        # Transform the 4 box corners forward through M_deskew as fallback/sanity anchor
        orig_corners = np.array(
            [[x1, y1, 1.0], [x2, y1, 1.0], [x2, y2, 1.0], [x1, y2, 1.0]],
            dtype=np.float64,
        )
        fwd_pts = orig_corners @ M_deskew.T
        fx1 = max(0, min(iw - 40, int(round(float(np.min(fwd_pts[:, 0]))))))
        fy1 = max(0, min(ih - 40, int(round(float(np.min(fwd_pts[:, 1]))))))
        fx2 = max(fx1 + 40, min(iw, int(round(float(np.max(fwd_pts[:, 0]))))))
        fy2 = max(fy1 + 40, min(ih, int(round(float(np.max(fwd_pts[:, 1]))))))
        fwd_box = (fx1, fy1, fx2, fy2)

        # Re-detect on the straight deskewed scan with the same holder_type & weak_edge_hint
        det_box, det_meta = detect_physical_card_box(
            deskewed_img,
            return_meta=True,
            holder_type=holder_type,
            weak_edge_hint=weak_edge_hint,
        )
        orig_area = float(max(1, (x2 - x1) * (y2 - y1)))
        det_area = float(max(1, (det_box[2] - det_box[0]) * (det_box[3] - det_box[1])))
        det_cx = 0.5 * (det_box[0] + det_box[2])
        det_cy = 0.5 * (det_box[1] + det_box[3])
        area_ratio = det_area / orig_area
        center_ok = (abs(det_cx - cx) <= iw * 0.08) and (abs(det_cy - cy) <= ih * 0.08)
        if 0.65 <= area_ratio <= 1.45 and center_ok and (det_box[2] - det_box[0]) >= 40 and (det_box[3] - det_box[1]) >= 40:
            refined_box = det_box
            final_edge_meta = dict(det_meta)
        else:
            refined_box = fwd_box

        # Full-resolution micro-polish to eliminate 800px scale quantization (<= 1.5 px accuracy)
        det_fmt = str(final_edge_meta.get("card_format") or _infer_card_format_from_box_dims(refined_box[2] - refined_box[0], refined_box[3] - refined_box[1]))
        refined_box = _polish_box_full_res(
            warped,
            refined_box,
            inferred_side=final_edge_meta.get("edge_inferred_side"),
            inferred_snapped=bool(final_edge_meta.get("edge_solver_snapped", False)),
            card_format=det_fmt,
            pad_px=max(2, int(round(2.0 * max(iw, ih) / 800.0))),
        )
    else:
        # Even when skew < min_abs_deg, run gentle full-res polish on large scans so coordinates stay <= 1.5 px
        det_fmt = str(final_edge_meta.get("card_format") or _infer_card_format_from_box_dims(x2 - x1, y2 - y1))
        if max(iw, ih) > 820:
            refined_box = _polish_box_full_res(
                np.array(img.convert("RGB")),
                refined_box,
                inferred_side=final_edge_meta.get("edge_inferred_side"),
                inferred_snapped=bool(final_edge_meta.get("edge_solver_snapped", False)),
                card_format=det_fmt,
                pad_px=max(2, int(round(1.5 * max(iw, ih) / 800.0))),
            )

    rx1, ry1, rx2, ry2 = refined_box
    card_fmt = str(
        final_edge_meta.get("card_format")
        or _infer_card_format_from_box_dims(rx2 - rx1, ry2 - ry1)
    )
    ec_raw = final_edge_meta.get("edge_confidence")
    edge_conf_clean = (
        {k: round(float(v), 4) for k, v in ec_raw.items()}
        if isinstance(ec_raw, dict)
        else {"top": 0.0, "right": 0.0, "bottom": 0.0, "left": 0.0}
    )

    side_geom = {
        "outer_card_rect": [
            round(rx1 / float(max(1, iw)), 4),
            round(ry1 / float(max(1, ih)), 4),
            round((rx2 - rx1) / float(max(1, iw)), 4),
            round((ry2 - ry1) / float(max(1, ih)), 4),
        ],
        "outer_card_box_px": [int(rx1), int(ry1), int(rx2), int(ry2)],
        "image_size": [int(iw), int(ih)],
        "corners": {
            "tl": [round(rx1 / float(max(1, iw)), 4), round(ry1 / float(max(1, ih)), 4)],
            "tr": [round(rx2 / float(max(1, iw)), 4), round(ry1 / float(max(1, ih)), 4)],
            "br": [round(rx2 / float(max(1, iw)), 4), round(ry2 / float(max(1, ih)), 4)],
            "bl": [round(rx1 / float(max(1, iw)), 4), round(ry2 / float(max(1, ih)), 4)],
        },
        "corners_px": {
            "tl": [float(rx1), float(ry1)],
            "tr": [float(rx2), float(ry1)],
            "br": [float(rx2), float(ry2)],
            "bl": [float(rx1), float(ry2)],
        },
        "skew_deg": round(clamped_skew if deskew_applied else raw_skew, 2),
        "deskew_applied": bool(deskew_applied),
        "residual_skew_deg": 0.0 if deskew_applied else round(raw_skew, 2),
        "rotation_applied_deg": 0,
        "holder_type": str(holder_type or "penny_sleeve"),
        "card_format": card_fmt,
        "edge_confidence": edge_conf_clean,
        "edge_inferred_side": final_edge_meta.get("edge_inferred_side"),
        "edge_solver_used": bool(final_edge_meta.get("edge_solver_used", False)),
        "weak_edge_hint_raw": weak_edge_hint,
    }
    return deskewed_img, refined_box, side_geom


def _map_point_norm_inverse(pt_norm: list[float], iw: int, ih: int, M_inv: np.ndarray) -> list[float]:
    px = float(pt_norm[0]) * float(iw)
    py = float(pt_norm[1]) * float(ih)
    ox = float(M_inv[0, 0] * px + M_inv[0, 1] * py + M_inv[0, 2])
    oy = float(M_inv[1, 0] * px + M_inv[1, 1] * py + M_inv[1, 2])
    return [
        round(float(np.clip(ox / float(max(1, iw)), 0.0, 1.0)), 4),
        round(float(np.clip(oy / float(max(1, ih)), 0.0, 1.0)), 4),
    ]


def _map_bbox_norm_inverse(bbox_norm: list[float], iw: int, ih: int, M_inv: np.ndarray) -> list[float]:
    bx, by, bw, bh = [float(v) for v in bbox_norm]
    corners = np.array([
        [bx * iw, by * ih, 1.0],
        [(bx + bw) * iw, by * ih, 1.0],
        [bx * iw, (by + bh) * ih, 1.0],
        [(bx + bw) * iw, (by + bh) * ih, 1.0],
    ], dtype=np.float64)
    mapped = corners @ M_inv.T
    xs = mapped[:, 0] / float(max(1, iw))
    ys = mapped[:, 1] / float(max(1, ih))
    nx1 = float(np.clip(np.min(xs), 0.0, 0.998))
    ny1 = float(np.clip(np.min(ys), 0.0, 0.998))
    nx2 = float(np.clip(np.max(xs), 0.0, 1.0))
    ny2 = float(np.clip(np.max(ys), 0.0, 1.0))
    nw = min(1.0 - nx1, max(0.002, nx2 - nx1))
    nh = min(1.0 - ny1, max(0.002, ny2 - ny1))
    return [
        round(nx1, 4),
        round(ny1, 4),
        round(nw, 4),
        round(nh, 4),
    ]


def _map_point_norm_forward(pt_norm: list[float], iw: int, ih: int, M_fwd: np.ndarray) -> list[float]:
    px = float(pt_norm[0]) * float(iw)
    py = float(pt_norm[1]) * float(ih)
    fx = float(M_fwd[0, 0] * px + M_fwd[0, 1] * py + M_fwd[0, 2])
    fy = float(M_fwd[1, 0] * px + M_fwd[1, 1] * py + M_fwd[1, 2])
    return [
        float(np.clip(fx / float(max(1, iw)), 0.0, 1.0)),
        float(np.clip(fy / float(max(1, ih)), 0.0, 1.0)),
    ]


def _map_rect_norm_forward(rect_norm: list[float], iw: int, ih: int, M_fwd: np.ndarray) -> list[float]:
    rx, ry, rw, rh = [float(v) for v in rect_norm]
    corners = np.array([
        [rx * iw, ry * ih, 1.0],
        [(rx + rw) * iw, ry * ih, 1.0],
        [rx * iw, (ry + rh) * ih, 1.0],
        [(rx + rw) * iw, (ry + rh) * ih, 1.0],
    ], dtype=np.float64)
    mapped = corners @ M_fwd.T
    xs = mapped[:, 0] / float(max(1, iw))
    ys = mapped[:, 1] / float(max(1, ih))
    nx1 = float(np.clip(np.min(xs), 0.0, 0.998))
    ny1 = float(np.clip(np.min(ys), 0.0, 0.998))
    nx2 = float(np.clip(np.max(xs), 0.0, 1.0))
    ny2 = float(np.clip(np.max(ys), 0.0, 1.0))
    return [nx1, ny1, min(1.0 - nx1, max(0.002, nx2 - nx1)), min(1.0 - ny1, max(0.002, ny2 - ny1))]


def _map_corners_norm_to_rect_forward(corners_dict: dict, iw: int, ih: int, M_fwd: Optional[np.ndarray]) -> list[float]:
    pts = []
    for ck in ("tl", "tr", "bl", "br"):
        pt = corners_dict.get(ck)
        if M_fwd is not None:
            pts.append(_map_point_norm_forward(pt, iw, ih, M_fwd))
        else:
            pts.append([float(pt[0]), float(pt[1])])
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    nx1 = float(np.clip(min(xs), 0.0, 0.998))
    ny1 = float(np.clip(min(ys), 0.0, 0.998))
    nx2 = float(np.clip(max(xs), 0.0, 1.0))
    ny2 = float(np.clip(max(ys), 0.0, 1.0))
    return [nx1, ny1, min(1.0 - nx1, max(0.002, nx2 - nx1)), min(1.0 - ny1, max(0.002, ny2 - ny1))]


def _score_edge_confidence(
    side: str,
    pos: int,
    box: tuple[int, int, int, int],
    l_enh: np.ndarray,
    c_warm: np.ndarray,
    gx_enh: np.ndarray,
    gy_enh: np.ndarray,
) -> float:
    """
    Scores a candidate card boundary edge ('left', 'right', 'top', 'bottom') in [0.0, 1.0]
    by combining L_enh shadow valley depth / gradient strength, along-edge strip
    continuity, and C_warm paper-vs-sleeve chroma step strength.
    """
    sh, sw = l_enh.shape[:2]
    bx1, by1, bx2, by2 = box
    bw_c = max(40, bx2 - bx1)
    bh_c = max(40, by2 - by1)
    n_strips = 9
    if side in ("left", "right"):
        span_lo = max(4, int(by1 + bh_c * 0.20))
        span_hi = min(sh - 4, int(by2 - bh_c * 0.20))
        dim = sw
    else:
        span_lo = max(4, int(bx1 + bw_c * 0.20))
        span_hi = min(sw - 4, int(bx2 - bw_c * 0.20))
        dim = sh
    if span_hi - span_lo < 20:
        return 0.0

    step = (span_hi - span_lo) / float(n_strips)
    lum_sigs: list[float] = []
    c_scores: list[float] = []
    supported = 0

    for s_i in range(n_strips):
        s_mid = int(round(span_lo + (s_i + 0.5) * step))
        s0 = max(0, s_mid - 2)
        s1 = min((sh if side in ("left", "right") else sw), s_mid + 3)
        if side in ("left", "right"):
            l_prof = np.median(l_enh[s0:s1, :], axis=0)
            g_prof = np.mean(gx_enh[s0:s1, :], axis=0)
            c_prof = np.median(c_warm[s0:s1, :], axis=0)
        else:
            l_prof = np.median(l_enh[:, s0:s1], axis=1)
            g_prof = np.mean(gy_enh[:, s0:s1], axis=1)
            c_prof = np.median(c_warm[:, s0:s1], axis=1)

        p = int(np.clip(pos, 1, dim - 2))
        e_lo = max(0, p - 2)
        e_hi = min(dim, p + 3)
        max_g = float(np.max(g_prof[e_lo:e_hi]))
        g_score = min(1.0, max_g / 35.0)

        if side in ("left", "top"):
            out_seg = l_prof[max(0, p - 16):max(1, p - 3)]
            in_seg = l_prof[min(dim - 1, p + 3):min(dim, p + 14)]
            c_out_seg = c_prof[max(0, p - 16):max(1, p - 3)]
            c_in_seg = c_prof[min(dim - 1, p + 3):min(dim, p + 14)]
        else:
            out_seg = l_prof[min(dim - 1, p + 3):min(dim, p + 16)]
            in_seg = l_prof[max(0, p - 14):max(1, p - 3)]
            c_out_seg = c_prof[min(dim - 1, p + 3):min(dim, p + 16)]
            c_in_seg = c_prof[max(0, p - 14):max(1, p - 3)]

        if out_seg.size >= 2 and in_seg.size >= 2:
            l_out = float(np.median(out_seg))
            l_in = float(np.median(in_seg))
            l_min = float(np.min(l_prof[e_lo:e_hi]))
            valley_dip = max(0.0, min(l_out - l_min, l_in - l_min))
            step_diff = abs(l_out - l_in)
            v_score = min(1.0, max(valley_dip, 0.75 * step_diff) / 22.0)

            c_out = float(np.median(c_out_seg))
            c_in = float(np.median(c_in_seg))
            c_diff = abs(c_in - c_out)
            if c_in > c_out:
                c_diff *= 1.15
            c_score = min(1.0, c_diff / 10.0)
        else:
            v_score = 0.0
            c_score = 0.0

        lum_sig = max(g_score, v_score)
        lum_sigs.append(lum_sig)
        c_scores.append(c_score)
        if lum_sig >= 0.30 or c_score >= 0.45:
            supported += 1

    med_lum = float(np.median(lum_sigs)) if lum_sigs else 0.0
    med_c = float(np.median(c_scores)) if c_scores else 0.0
    continuity = supported / float(n_strips)
    raw_str = max(med_lum, 0.85 * med_c, 0.65 * med_lum + 0.45 * med_c)
    return round(float(np.clip(0.55 * raw_str + 0.45 * continuity, 0.0, 1.0)), 4)


def _search_micro_band_edge(
    side: str,
    expected_pos: int,
    band_px: int,
    box: tuple[int, int, int, int],
    l_enh: np.ndarray,
    c_warm: np.ndarray,
    gx_enh: np.ndarray,
    gy_enh: np.ndarray,
    cgx: np.ndarray,
    cgy: np.ndarray,
) -> Optional[int]:
    """
    Searches a tight +/- band_px micro-band around an aspect-projected edge coordinate
    on L_enh and C_warm. Returns a coherent snapped coordinate if >= 4 inlier strips
    agree, or None to lock directly to expected_pos.
    """
    sh, sw = l_enh.shape[:2]
    bx1, by1, bx2, by2 = box
    bw_c = max(40, bx2 - bx1)
    bh_c = max(40, by2 - by1)
    n_strips = 9
    if side in ("left", "right"):
        span_lo = max(4, int(by1 + bh_c * 0.20))
        span_hi = min(sh - 4, int(by2 - bh_c * 0.20))
        dim = sw
    else:
        span_lo = max(4, int(bx1 + bw_c * 0.20))
        span_hi = min(sw - 4, int(bx2 - bw_c * 0.20))
        dim = sh
    if span_hi - span_lo < 20:
        return None

    lo = max(1, expected_pos - band_px)
    hi = min(dim - 2, expected_pos + band_px)
    if hi <= lo + 1:
        return None

    step = (span_hi - span_lo) / float(n_strips)
    hits: list[tuple[int, int]] = []
    for s_i in range(n_strips):
        s_mid = int(round(span_lo + (s_i + 0.5) * step))
        s0 = max(0, s_mid - 2)
        s1 = min((sh if side in ("left", "right") else sw), s_mid + 3)
        if side in ("left", "right"):
            l_prof = np.median(l_enh[s0:s1, :], axis=0)
            g_prof = np.mean(gx_enh[s0:s1, :], axis=0)
            cg_prof = np.mean(cgx[s0:s1, :], axis=0)
        else:
            l_prof = np.median(l_enh[:, s0:s1], axis=1)
            g_prof = np.mean(gy_enh[:, s0:s1], axis=1)
            cg_prof = np.mean(cgy[:, s0:s1], axis=1)

        seg_g = g_prof[lo:hi + 1]
        seg_cg = cg_prof[lo:hi + 1]
        seg_l = l_prof[lo:hi + 1]
        # Local valley bonus where L_enh dips relative to flanking window
        l_ref = float(np.percentile(l_prof[max(0, lo - 12):min(dim, hi + 13)], 80))
        valley = np.maximum(0.0, l_ref - seg_l) * 0.6
        resp = seg_g + 2.0 * seg_cg + valley
        best_rel = int(np.argmax(resp))
        if float(resp[best_rel]) >= 12.0:
            hits.append((s_i, lo + best_rel))

    if len(hits) < 4:
        return None
    xs_h = np.array([h[0] for h in hits], dtype=np.float32)
    ys_h = np.array([h[1] for h in hits], dtype=np.float32)
    slope, intercept = np.polyfit(xs_h, ys_h, 1)
    residuals = np.abs(ys_h - (slope * xs_h + intercept))
    inliers = ys_h[residuals <= 2.5]
    if inliers.size < 4:
        return None
    return int(round(float(np.median(inliers))))


def _strip_is_translucent_holder(
    side: str,
    pos: int,
    span_lo: int,
    span_hi: int,
    l_raw: np.ndarray,
    a_raw: np.ndarray,
    b_raw: np.ndarray,
    hsv_s: np.ndarray,
    l_hp: np.ndarray,
    holder_type: str,
    g_along_map: Optional[np.ndarray] = None,
) -> bool:
    """
    Inspects the immediate interior strip (`+4..+16 px` inward of `pos`) across `[span_lo, span_hi]`
    and returns True when that interior is still translucent holder plastic/vinyl (or empty bed)
    rather than opaque cardstock or printed card artwork.

    Includes a Chrome / refractor / metallic-border specular-contrast & along-edge texture guard:
    translucent empty PVC/vinyl is optically smooth along the edge (low along-edge Sobel gradient
    energy, low per-line luminance dynamic range `p95 - p05`, and low chroma/saturation variance),
    whereas metallic Chrome / checkerboard / wave borders exhibit strong texture/specular contrast
    and immediately return False (card, NOT holder).
    """
    sh, sw = l_raw.shape[:2]
    if span_hi - span_lo < 12:
        return False
    if side == "left":
        p0, p1 = min(sw - 1, pos + 4), min(sw, pos + 16)
        if p1 <= p0:
            return False
        sl = (slice(span_lo, span_hi), slice(p0, p1))
    elif side == "right":
        p0, p1 = max(0, pos - 16), max(1, pos - 4)
        if p1 <= p0:
            return False
        sl = (slice(span_lo, span_hi), slice(p0, p1))
    elif side == "top":
        p0, p1 = min(sh - 1, pos + 4), min(sh, pos + 16)
        if p1 <= p0:
            return False
        sl = (slice(p0, p1), slice(span_lo, span_hi))
    else:
        p0, p1 = max(0, pos - 16), max(1, pos - 4)
        if p1 <= p0:
            return False
        sl = (slice(p0, p1), slice(span_lo, span_hi))

    l_patch = l_raw[sl]
    a_patch = a_raw[sl]
    b_patch = b_raw[sl]
    s_patch = hsv_s[sl]

    # Chrome / refractor / printed-border texture & specular-contrast guard.
    # Measure along-edge (horizontal for top/bottom, vertical for left/right) energy so
    # clean across-edge PVC seams/card shadows never falsely trigger, while Chrome
    # checkerboard, wave, refractor, or printed borders immediately return False.
    along_axis = 1 if side in ("top", "bottom") else 0
    if l_patch.shape[along_axis] >= 6:
        row_p95 = np.percentile(l_patch, 95, axis=along_axis)
        row_p05 = np.percentile(l_patch, 5, axis=along_axis)
        along_l_rng = float(np.median(row_p95 - row_p05))
        along_a_std = float(np.median(np.std(a_patch, axis=along_axis)))
        along_b_std = float(np.median(np.std(b_patch, axis=along_axis)))
        along_s_std = float(np.median(np.std(s_patch, axis=along_axis)))
        if g_along_map is not None:
            g_along = g_along_map[sl]
        elif side in ("top", "bottom"):
            g_along = np.abs(cv2.Sobel(l_patch, cv2.CV_32F, 1, 0, ksize=3))
        else:
            g_along = np.abs(cv2.Sobel(l_patch, cv2.CV_32F, 0, 1, ksize=3))
        along_grad_mean = float(np.mean(g_along))
        along_grad_std = float(np.std(g_along))

        if (
            (along_l_rng >= 52.0 and along_grad_mean >= 7.5)
            or along_grad_mean >= 13.5
            or (along_grad_mean >= 9.0 and along_grad_std >= 18.0)
            or max(along_a_std, along_b_std) >= 3.8
            or along_s_std >= 15.5
        ):
            return False

    med_l = float(np.median(l_patch))
    med_a = float(np.median(a_patch))
    med_b = float(np.median(b_patch))
    med_s = float(np.median(s_patch))
    mean_tex = float(np.mean(l_hp[sl]))

    if holder_type == "toploader":
        # Translucent cool-blue PVC wall: cool Lab b* < 126, mid luminance (< 214), neutral a*, low-to-moderate sat
        if 142.0 <= med_l <= 214.0 and med_b <= 125.5 and abs(med_a - 128.0) <= 6.5 and med_s <= 64.0:
            return True
        # Translucent blue-tinted clear PVC gap (e.g. uniform bright blue-gray sleeve interior with near-zero texture)
        if med_l > 214.0 and med_b <= 120.0 and med_s >= 20.0 and mean_tex < 0.45:
            return True
        return False

    if holder_type == "semi_rigid":
        # Clear semi-rigid vinyl pouch margin: cool blue-gray tint (b* <= 125.5), L* ~ 145-226, low saturation
        if 145.0 <= med_l <= 226.0 and med_b <= 125.5 and abs(med_a - 128.0) <= 5.5 and med_s <= 42.0:
            return True
        # Uniform neutral/off-white light scanner bed outside the card/vinyl (near-zero texture & low sat)
        if med_l >= 236.0 and med_b <= 129.5 and abs(med_a - 128.0) <= 4.0 and med_s <= 10.0 and mean_tex < 0.40:
            return True
        return False

    return False


def _fit_ransac_line_2d(
    hits: list[tuple[float, float]],
    side: str,
    u_center: float,
    max_res: float = 2.0,
    min_inliers: int = 6,
    max_deg: float = 5.0,
) -> Optional[dict]:
    """
    Fits a 2D line `v = slope * u + intercept` via exhaustive deterministic RANSAC
    over sampled `(u_mid, pos)` strip detections along one physical card edge.
    Converts line slope to rigid clockwise card tilt `angle_deg` (`+deg` = CW):
      - `top`/`bottom`: `angle_deg = +atan(dy/dx)`
      - `left`/`right`: `angle_deg = -atan(dx/dy)` (equivalently `angle(edge) - 90 deg`)
    """
    if len(hits) < max(3, min_inliers - 2):
        return None
    u_arr = np.array([h[0] for h in hits], dtype=np.float64)
    v_arr = np.array([h[1] for h in hits], dtype=np.float64)
    n_h = len(hits)
    u_span = float(np.max(u_arr) - np.min(u_arr))
    if u_span < 16.0:
        return None
    min_du = max(12.0, 0.15 * u_span)
    max_slope = float(np.tan(np.radians(max_deg)))

    def _run_pass(res_tol: float, req_inliers: int) -> Optional[np.ndarray]:
        best_mask: Optional[np.ndarray] = None
        best_cnt = 0
        best_err = 1e9
        for i in range(n_h):
            ui, vi = float(u_arr[i]), float(v_arr[i])
            for j in range(i + 1, n_h):
                du = float(u_arr[j]) - ui
                if abs(du) < min_du:
                    continue
                slope = (float(v_arr[j]) - vi) / du
                if abs(slope) > max_slope:
                    continue
                intercept = vi - slope * ui
                res = np.abs(v_arr - (slope * u_arr + intercept))
                mask = res <= res_tol
                cnt = int(np.sum(mask))
                if cnt >= req_inliers:
                    err = float(np.mean(res[mask]))
                    if cnt > best_cnt or (cnt == best_cnt and err < best_err):
                        best_cnt = cnt
                        best_err = err
                        best_mask = mask
        return best_mask

    inlier_mask = _run_pass(max_res, min_inliers)
    if inlier_mask is None:
        inlier_mask = _run_pass(max(3.2, max_res * 1.6), max(4, min_inliers - 2))
    if inlier_mask is None:
        return None

    u_in = u_arr[inlier_mask]
    v_in = v_arr[inlier_mask]
    inlier_span = float(np.max(u_in) - np.min(u_in))
    if u_in.size < 3 or inlier_span < 16.0:
        return None

    slope_ols, intercept_ols = np.polyfit(u_in, v_in, 1)
    if abs(float(slope_ols)) > max_slope:
        return None
    res_ols = np.abs(v_in - (slope_ols * u_in + intercept_ols))
    rmse = float(np.sqrt(np.mean(res_ols ** 2)))
    deg = float(np.degrees(np.arctan(float(slope_ols))))
    if side in ("left", "right"):
        deg = -deg
    pos_mid = float(slope_ols * float(u_center) + intercept_ols)
    weight = float((u_in.size ** 1.5) * max(1.0, inlier_span) / (0.35 + rmse))
    return {
        "slope": float(slope_ols),
        "intercept": float(intercept_ols),
        "angle_deg": deg,
        "pos_mid": pos_mid,
        "inlier_count": int(u_in.size),
        "rmse": rmse,
        "weight": weight,
    }


def _compute_orthogonal_angle_consensus(
    edge_fits: dict[str, Optional[dict]],
    max_div_deg: float = 0.45,
    clamp_deg: float = 4.5,
) -> tuple[float, bool]:
    """
    Computes the card's rigid tilt angle `skew_deg` as the weighted consensus of the
    3 sloped physical lines (`Top`, `Left - 90 deg`, `Right - 90 deg`), requiring
    orthogonal agreement and strongly down-weighting any edge whose angle diverges by
    `> max_div_deg` (`0.45 deg`) from the other two so internal artwork lines never
    corrupt skew.
    """
    valid: list[tuple[str, float, float]] = []
    for side in ("top", "left", "right"):
        fit = edge_fits.get(side)
        if isinstance(fit, dict) and fit.get("weight", 0.0) > 0.0:
            valid.append((side, float(fit["angle_deg"]), float(fit["weight"])))

    if len(valid) < 2:
        return 0.0, False

    if len(valid) == 2:
        (_, a0, w0), (_, a1, w1) = valid
        if abs(a0 - a1) <= max_div_deg:
            ang = (w0 * a0 + w1 * a1) / max(1e-9, w0 + w1)
            return round(float(np.clip(ang, -clamp_deg, clamp_deg)), 3), True
        return 0.0, False

    # 3 fitted edges: check pairwise orthogonal agreement
    angles = [v[1] for v in valid]
    weights = [v[2] for v in valid]
    pairs = [(0, 1, abs(angles[0] - angles[1])), (0, 2, abs(angles[0] - angles[2])), (1, 2, abs(angles[1] - angles[2]))]
    max_pair_diff = max(p[2] for p in pairs)
    min_pair = min(pairs, key=lambda p: p[2])

    if min_pair[2] > max_div_deg:
        # No two edges agree orthogonally within 0.45 deg -> refuse to corrupt skew
        return 0.0, False

    if max_pair_diff <= max_div_deg:
        # All 3 edges agree orthogonally
        total_w = sum(weights)
        ang = sum(w * a for w, a in zip(weights, angles)) / max(1e-9, total_w)
        return round(float(np.clip(ang, -clamp_deg, clamp_deg)), 3), True

    # Two edges agree within <= 0.45 deg; down-weight the diverging third edge
    i, j, _ = min_pair
    k = 3 - i - j
    ref_ang = (weights[i] * angles[i] + weights[j] * angles[j]) / max(1e-9, weights[i] + weights[j])
    div_k = abs(angles[k] - ref_ang)
    if div_k <= max_div_deg:
        wk_eff = weights[k]
    elif div_k <= 2.0 * max_div_deg:
        wk_eff = weights[k] * 0.05 * ((max_div_deg / div_k) ** 2)
    else:
        wk_eff = 0.0
    ang = (weights[i] * angles[i] + weights[j] * angles[j] + wk_eff * angles[k]) / max(
        1e-9, weights[i] + weights[j] + wk_eff
    )
    return round(float(np.clip(ang, -clamp_deg, clamp_deg)), 3), True


def _detect_holder_fanfold_card_edges(
    small_rgb: np.ndarray,
    lab: np.ndarray,
    gx: np.ndarray,
    gy: np.ndarray,
    cgx: np.ndarray,
    cgy: np.ndarray,
    roi_bounds: tuple[int, int, int, int],
    holder_type: str,
    return_line_fit: bool = False,
    expected_format: Optional[str] = None,
) -> Optional[tuple[int, int, int] | tuple[int, int, int, dict]]:
    """
    Stage 1 Holder-Aware 3-Edge Sloped Line-Lock Detector for landscape 0-deg fanfold scans
    (`weak_edge_hint == "bottom"` on light scanner beds):
      - Samples 17 fine evenly spaced strips along the 3 high-confidence physical edges
        (`Top`, `Left`, `Right`), rejecting outer 12% corner zones on each edge.
      - Fits 3 sloped 2D lines via RANSAC (`_fit_ransac_line_2d`) and computes the card's
        rigid tilt angle `skew_deg` via Orthogonal Angle Consensus (down-weighting any edge
        diverging > 0.45 deg from the other two).
      - `penny_sleeve`: steps inward past the faint outermost plastic sleeve rim (`L ~ 215-232`)
        to lock onto the physical card drop-shadow valley (`Top L < 140`, `Left/Right L < 205`).
      - `toploader`: starts inward of the outer PVC wall (`0.085-0.20` L/T, `0.80-0.935` R) and
        rejects translucent blue-gray PVC strips while preserving Chrome/refractor borders via
        local specular-contrast & along-edge texture gating.
      - `semi_rigid`: preserves left embossed tab exclusion (`roi_x1 >= 0.19*sw`) and pure-white
        padding stripping while rejecting clear-vinyl margins on Left, Top, and Right.

    Returns `(x1, y1, x2)` (or `(x1, y1, x2, line_fit_meta)` when `return_line_fit=True`) on
    `small_rgb` coordinates, or `None` if coherent 3-edge lock fails.
    """
    sh, sw = small_rgb.shape[:2]
    exp_fmt_ff = str(expected_format or "").strip().lower()
    roi_x1, roi_y1, roi_x2, roi_y2 = roi_bounds
    roi_w = max(40, roi_x2 - roi_x1)
    roi_h = max(40, roi_y2 - roi_y1)
    if roi_w < 80 or roi_h < 60:
        return None

    l_raw = lab[:, :, 0]
    a_raw = lab[:, :, 1]
    b_raw = lab[:, :, 2]
    hsv_s = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2HSV)[:, :, 1].astype(np.float32)
    l_hp = np.abs(l_raw - cv2.GaussianBlur(l_raw, (5, 5), 0))
    # Precompute along-edge Sobel maps once for fast Chrome/refractor texture checks
    g_along_tb = np.abs(cv2.Sobel(l_raw, cv2.CV_32F, 1, 0, ksize=3))
    g_along_lr = np.abs(cv2.Sobel(l_raw, cv2.CV_32F, 0, 1, ksize=3))

    # Coarse safe ROI spans for Pass 1 (before exact card-relative 12% corner rejection)
    init_y0 = max(roi_y1 + 4, int(round(roi_y1 + roi_h * 0.22)))
    init_y1 = min(roi_y2 - 4, int(round(roi_y2 - roi_h * 0.22)))
    init_x0 = max(roi_x1 + 4, int(round(roi_x1 + roi_w * 0.16)))
    init_x1 = min(roi_x2 - 4, int(round(roi_x2 - roi_w * 0.16)))
    if init_y1 - init_y0 < 24 or init_x1 - init_x0 < 24:
        return None

    def _build_line_fit_meta(
        fit_l: Optional[dict],
        fit_r: Optional[dict],
        fit_t: Optional[dict],
    ) -> dict:
        fits = {"top": fit_t, "left": fit_l, "right": fit_r}
        skew_deg, ortho_ok = _compute_orthogonal_angle_consensus(fits, max_div_deg=0.45, clamp_deg=4.5)
        return {
            "skew_deg": skew_deg,
            "orthogonal_agreement": ortho_ok,
            "edge_line_angles": {
                k: round(float(v["angle_deg"]), 3) for k, v in fits.items() if isinstance(v, dict)
            },
            "edge_inliers": {
                k: int(v["inlier_count"]) for k, v in fits.items() if isinstance(v, dict)
            },
            "edge_rmse": {
                k: round(float(v["rmse"]), 3) for k, v in fits.items() if isinstance(v, dict)
            },
        }

    if holder_type == "penny_sleeve":
        def _find_ps_side(
            side: str,
            s_lo: int,
            s_hi: int,
            n_strips: int = 17,
        ) -> Optional[dict]:
            ps_span_lr = 0.42 if exp_fmt_ff == "mini" else 0.18
            ps_span_tb = 0.36 if exp_fmt_ff == "mini" else 0.16
            if side in ("left", "right"):
                dim = sw
                lo = max(2, roi_x1) if side == "left" else max(roi_x1 + 40, roi_x2 - int(round(ps_span_lr * roi_w)))
                hi = min(roi_x2 - 40, roi_x1 + int(round(ps_span_lr * roi_w))) if side == "left" else min(sw - 2, roi_x2)
                max_val_thresh = 205.0
                min_dip_out = 10.0
                min_dip_in = 7.0
            else:
                dim = sh
                lo = max(2, roi_y1)
                hi = min(roi_y2 - 40, roi_y1 + int(round(ps_span_tb * roi_h)))
                max_val_thresh = 140.0
                min_dip_out = 25.0
                min_dip_in = 15.0

            if hi <= lo + 6 or s_hi - s_lo < 24:
                return None
            step = (s_hi - s_lo) / float(n_strips)
            hits: list[tuple[float, float]] = []
            for s_i in range(n_strips):
                s_mid = int(round(s_lo + (s_i + 0.5) * step))
                s0 = max(0, s_mid - 2)
                s1 = min((sh if side in ("left", "right") else sw), s_mid + 3)
                if side in ("left", "right"):
                    prof_raw = np.median(l_raw[s0:s1, :], axis=0)
                else:
                    prof_raw = np.median(l_raw[:, s0:s1], axis=1)

                found_pos: Optional[int] = None
                if side in ("left", "top"):
                    idx = lo + 2
                    while idx < hi:
                        val_raw = float(prof_raw[idx])
                        if val_raw < max_val_thresh and val_raw <= float(prof_raw[idx - 1]) and val_raw <= float(prof_raw[idx + 1]):
                            t_end = min(hi, idx + 6)
                            trough_ks = [idx]
                            best_v = val_raw
                            for k in range(idx + 1, t_end):
                                kv = float(prof_raw[k])
                                if kv >= max_val_thresh:
                                    break
                                trough_ks.append(k)
                                if kv < best_v:
                                    best_v = kv
                            min_ks = [k for k in trough_ks if float(prof_raw[k]) <= best_v + 0.8]
                            best_i = int(round(float(np.mean(min_ks)))) if min_ks else idx
                            out_seg = prof_raw[max(roi_x1 if side == "left" else roi_y1, best_i - 22):max(1, best_i - 2)]
                            in_seg = prof_raw[min(dim - 1, best_i + 2):min(dim, best_i + 16)]
                            if out_seg.size >= 2 and in_seg.size >= 2:
                                l_out_r = float(np.percentile(out_seg, 85))
                                l_in_r = float(np.percentile(in_seg, 75))
                                if (
                                    l_out_r >= (180.0 if side == "top" else 195.0)
                                    and (l_out_r - best_v) >= min_dip_out
                                    and ((l_in_r - best_v) >= min_dip_in or l_in_r < 165.0)
                                ):
                                    found_pos = best_i
                                    break
                        idx += 1
                else:
                    idx = hi - 3
                    while idx > lo:
                        val_raw = float(prof_raw[idx])
                        if val_raw < max_val_thresh and val_raw <= float(prof_raw[idx - 1]) and val_raw <= float(prof_raw[idx + 1]):
                            t_end = max(lo, idx - 6)
                            trough_ks = [idx]
                            best_v = val_raw
                            for k in range(idx - 1, t_end, -1):
                                kv = float(prof_raw[k])
                                if kv >= max_val_thresh:
                                    break
                                trough_ks.append(k)
                                if kv < best_v:
                                    best_v = kv
                            min_ks = [k for k in trough_ks if float(prof_raw[k]) <= best_v + 0.8]
                            best_i = int(round(float(np.mean(min_ks)))) if min_ks else idx
                            out_seg = prof_raw[min(roi_x2 - 1, best_i + 2):min(roi_x2, best_i + 22)]
                            in_seg = prof_raw[max(0, best_i - 16):max(1, best_i - 2)]
                            if out_seg.size >= 2 and in_seg.size >= 2:
                                l_out_r = float(np.percentile(out_seg, 85))
                                l_in_r = float(np.percentile(in_seg, 75))
                                if (
                                    l_out_r >= 195.0
                                    and (l_out_r - best_v) >= min_dip_out
                                    and ((l_in_r - best_v) >= min_dip_in or l_in_r < 165.0)
                                ):
                                    found_pos = best_i
                                    break
                        idx -= 1

                if found_pos is not None:
                    hits.append((float(s_mid), float(found_pos)))

            min_inl = max(4, int(round(n_strips * 0.35)))
            return _fit_ransac_line_2d(
                hits,
                side=side,
                u_center=0.5 * (s_lo + s_hi),
                max_res=2.0,
                min_inliers=min_inl,
                max_deg=5.0,
            )

        # Pass 1: coarse lock to establish exact card-relative 12% corner-rejection spans
        c_l = _find_ps_side("left", init_y0, init_y1, n_strips=9)
        c_r = _find_ps_side("right", init_y0, init_y1, n_strips=9)
        c_t = _find_ps_side("top", init_x0, init_x1, n_strips=9)
        if c_l is None or c_r is None or c_t is None:
            return None
        cx1_0 = int(round(c_l["pos_mid"]))
        cx2_0 = int(round(c_r["pos_mid"]))
        cy1_0 = int(round(c_t["pos_mid"]))
        cw_0 = cx2_0 - cx1_0
        ps_min_cw_frac = 0.25 if exp_fmt_ff == "mini" else 0.50
        if cw_0 < int(roi_w * ps_min_cw_frac) or cw_0 > int(roi_w * 0.98):
            return None
        ps_est_ar_0 = 1.750 if (exp_fmt_ff == "mini" or (exp_fmt_ff != "standard" and cw_0 < int(roi_w * 0.68))) else 1.400
        est_ch_0 = max(40, int(round(cw_0 / ps_est_ar_0)))

        # Pass 2 (Stage 1 Fine-Grid 17-Strip Sloped Line Fit, rejecting outer 12% corner zones)
        top_u0 = max(roi_x1 + 4, int(round(cx1_0 + 0.12 * cw_0)))
        top_u1 = min(roi_x2 - 4, int(round(cx2_0 - 0.12 * cw_0)))
        lr_u0 = max(roi_y1 + 4, int(round(cy1_0 + 0.12 * est_ch_0)))
        lr_u1 = min(roi_y2 - 4, int(round(cy1_0 + 0.88 * est_ch_0)))

        fit_l = _find_ps_side("left", lr_u0, lr_u1, n_strips=17) or c_l
        fit_r = _find_ps_side("right", lr_u0, lr_u1, n_strips=17) or c_r
        fit_t = _find_ps_side("top", top_u0, top_u1, n_strips=17) or c_t

        px1 = int(round(fit_l["pos_mid"]))
        px2 = int(round(fit_r["pos_mid"]))
        py1 = int(round(fit_t["pos_mid"]))
        cw_ps = px2 - px1
        if cw_ps < int(roi_w * ps_min_cw_frac) or cw_ps > int(roi_w * 0.98):
            return None
        if return_line_fit:
            return (px1, py1, px2, _build_line_fit_meta(fit_l, fit_r, fit_t))
        return (px1, py1, px2)

    if holder_type in ("toploader", "semi_rigid"):
        def _find_holder_margin_side(
            side: str,
            s_lo: int,
            s_hi: int,
            n_strips: int = 17,
        ) -> Optional[dict]:
            if holder_type == "toploader" and exp_fmt_ff != "mini":
                if side == "left":
                    lo = max(roi_x1, int(round(0.085 * sw)))
                    hi = min(roi_x2 - 40, int(round(0.20 * sw)))
                    dim = sw
                elif side == "right":
                    lo = max(roi_x1 + 40, int(round(0.80 * sw)))
                    hi = min(roi_x2, int(round(0.935 * sw)))
                    dim = sw
                else:
                    lo = max(roi_y1, int(round(0.085 * sh)))
                    hi = min(roi_y2 - 40, int(round(0.20 * sh)))
                    dim = sh
            else:
                if side == "left":
                    lo = max(2, roi_x1)
                    hi = min(roi_x2 - 40, roi_x1 + int(round(0.42 * roi_w)))
                    dim = sw
                elif side == "right":
                    lo = max(roi_x1 + 40, roi_x2 - int(round(0.42 * roi_w)))
                    hi = min(sw - 2, roi_x2)
                    dim = sw
                else:
                    lo = max(2, roi_y1)
                    hi = min(roi_y2 - 40, roi_y1 + int(round(0.42 * roi_h)))
                    dim = sh

            if hi <= lo + 6 or s_hi - s_lo < 24:
                return None

            g_map = g_along_lr if side in ("left", "right") else g_along_tb
            probe_step = 12 if side in ("left", "top") else -12

            def _walk_holder_transition(
                start_lo: int,
                start_hi: int,
                nb_lo: int,
                nb_hi: int,
            ) -> Optional[int]:
                seq = range(start_lo, start_hi) if side in ("left", "top") else range(start_hi, start_lo, -1)
                for idx in seq:
                    if not _strip_is_translucent_holder(
                        side, idx, nb_lo, nb_hi, l_raw, a_raw, b_raw, hsv_s, l_hp, holder_type, g_along_map=g_map
                    ):
                        idx_sust = int(np.clip(idx + probe_step, 0, dim - 1))
                        if not _strip_is_translucent_holder(
                            side, idx_sust, nb_lo, nb_hi, l_raw, a_raw, b_raw, hsv_s, l_hp, holder_type, g_along_map=g_map
                        ):
                            return idx
                return None

            # Global transition anchor across [s_lo, s_hi]
            t_global = _walk_holder_transition(lo, hi, s_lo, s_hi)
            if t_global is None:
                return None

            # Per-strip fine-grid search (handles tilted edges up to 4.5 deg cleanly!)
            step = (s_hi - s_lo) / float(n_strips)
            half_nb = min(48, max(18, (s_hi - s_lo) // 4))
            hits: list[tuple[float, float]] = []
            for s_i in range(n_strips):
                s_mid = int(round(s_lo + (s_i + 0.5) * step))
                s0 = max(0, s_mid - 2)
                s1 = min((sh if side in ("left", "right") else sw), s_mid + 3)

                nb_lo = max(s_lo, s_mid - half_nb)
                nb_hi = min(s_hi, s_mid + half_nb)
                if nb_hi - nb_lo < 24:
                    nb_lo, nb_hi = s_lo, s_hi

                # Bracket local transition around t_global so tilted edges stay locked at every strip
                if side in ("left", "top"):
                    loc_lo = max(lo, t_global - 16)
                    loc_hi = min(hi, t_global + 28)
                else:
                    loc_lo = max(lo, t_global - 28)
                    loc_hi = min(hi, t_global + 16)

                t_loc = _walk_holder_transition(loc_lo, loc_hi, nb_lo, nb_hi)
                if t_loc is None:
                    t_loc = t_global

                if side in ("left", "top"):
                    at_start = (t_loc <= lo + 1)
                    w_lo = max(lo, t_loc - 2)
                    w_hi = min(hi, t_loc + (7 if at_start else 18))
                else:
                    at_start = (t_loc >= hi - 1)
                    w_lo = max(lo, t_loc - (7 if at_start else 18))
                    w_hi = min(hi, t_loc + 2)
                if w_hi <= w_lo + 2:
                    hits.append((float(s_mid), float(t_loc)))
                    continue

                if side in ("left", "right"):
                    prof_raw = np.median(l_raw[s0:s1, :], axis=0)
                    g_prof = np.mean(gx[s0:s1, :] + 1.5 * cgx[s0:s1, :], axis=0)
                else:
                    prof_raw = np.median(l_raw[:, s0:s1], axis=1)
                    g_prof = np.mean(gy[:, s0:s1] + 1.5 * cgy[:, s0:s1], axis=1)

                seg_l = prof_raw[w_lo:w_hi + 1]
                max_v = float(np.max(seg_l))
                best_strip_pos: Optional[int] = None
                if side in ("left", "right"):
                    scan_w = range(w_lo + 1, w_hi) if side == "left" else range(w_hi - 1, w_lo, -1)
                    for cp in scan_w:
                        cv_val = float(prof_raw[cp])
                        prev_v = float(prof_raw[cp - 1])
                        next_v = float(prof_raw[cp + 1])
                        if cv_val <= prev_v and cv_val <= next_v and (max_v - cv_val) >= 14.0:
                            l_flank = float(np.max(prof_raw[max(w_lo, cp - 5):cp]))
                            r_flank = float(np.max(prof_raw[cp + 1:min(w_hi + 1, cp + 6)]))
                            if min(l_flank - cv_val, r_flank - cv_val) >= 5.0 and not _strip_is_translucent_holder(
                                side, cp, nb_lo, nb_hi, l_raw, a_raw, b_raw, hsv_s, l_hp, holder_type, g_along_map=g_map
                            ):
                                t0, t1 = max(w_lo, cp - 2), min(w_hi, cp + 2)
                                t_rel = int(np.argmin(prof_raw[t0:t1 + 1]))
                                best_strip_pos = t0 + t_rel
                                break
                if best_strip_pos is None:
                    min_rel = int(np.argmin(seg_l))
                    cand_min = w_lo + min_rel
                    if (max_v - float(seg_l[min_rel])) >= 14.0 and not _strip_is_translucent_holder(
                        side, cand_min, nb_lo, nb_hi, l_raw, a_raw, b_raw, hsv_s, l_hp, holder_type, g_along_map=g_map
                    ):
                        best_strip_pos = cand_min
                if best_strip_pos is None:
                    seg_g = g_prof[w_lo:w_hi + 1]
                    order = np.argsort(seg_g)[::-1]
                    for rel_i in order[:5]:
                        cp = w_lo + int(rel_i)
                        if float(seg_g[int(rel_i)]) >= 8.0 and not _strip_is_translucent_holder(
                            side, cp, nb_lo, nb_hi, l_raw, a_raw, b_raw, hsv_s, l_hp, holder_type, g_along_map=g_map
                        ):
                            best_strip_pos = cp
                            break
                if best_strip_pos is not None:
                    hits.append((float(s_mid), float(best_strip_pos)))

            min_inl = max(4, int(round(n_strips * 0.35)))
            fit = _fit_ransac_line_2d(
                hits,
                side=side,
                u_center=0.5 * (s_lo + s_hi),
                max_res=2.2,
                min_inliers=min_inl,
                max_deg=5.0,
            )
            if fit is not None:
                return fit
            return {
                "slope": 0.0,
                "intercept": float(t_global),
                "angle_deg": 0.0,
                "pos_mid": float(t_global),
                "inlier_count": 0,
                "rmse": 9.9,
                "weight": 0.0,
            }

        # Pass 1: coarse lock to establish exact card-relative 12% corner-rejection spans
        c_l = _find_holder_margin_side("left", init_y0, init_y1, n_strips=9)
        c_r = _find_holder_margin_side("right", init_y0, init_y1, n_strips=9)
        c_t = _find_holder_margin_side("top", init_x0, init_x1, n_strips=9)
        if c_l is None or c_r is None or c_t is None:
            return None
        cx1_0 = int(round(c_l["pos_mid"]))
        cx2_0 = int(round(c_r["pos_mid"]))
        cy1_0 = int(round(c_t["pos_mid"]))
        cw_0 = cx2_0 - cx1_0
        min_cw_frac = 0.25 if (holder_type in ("semi_rigid", "toploader") or exp_fmt_ff == "mini") else 0.45
        if cw_0 < int(roi_w * min_cw_frac) or cw_0 > roi_w:
            return None
        est_ar_0 = (
            1.750
            if (exp_fmt_ff == "mini" or (holder_type in ("semi_rigid", "toploader") and exp_fmt_ff != "standard" and cw_0 < int(roi_w * 0.68)))
            else 1.400
        )
        est_ch_0 = max(40, int(round(cw_0 / est_ar_0)))

        # Pass 2 (Stage 1 Fine-Grid 17-Strip Sloped Line Fit, rejecting outer 12% corner zones)
        top_u0 = max(roi_x1 + 4, int(round(cx1_0 + 0.12 * cw_0)))
        top_u1 = min(roi_x2 - 4, int(round(cx2_0 - 0.12 * cw_0)))
        lr_u0 = max(roi_y1 + 4, int(round(cy1_0 + 0.12 * est_ch_0)))
        lr_u1 = min(roi_y2 - 4, int(round(cy1_0 + 0.88 * est_ch_0)))

        fit_l = _find_holder_margin_side("left", lr_u0, lr_u1, n_strips=17) or c_l
        fit_r = _find_holder_margin_side("right", lr_u0, lr_u1, n_strips=17) or c_r
        fit_t = _find_holder_margin_side("top", top_u0, top_u1, n_strips=17) or c_t

        hx1 = int(round(fit_l["pos_mid"]))
        hx2 = int(round(fit_r["pos_mid"]))
        hy1 = int(round(fit_t["pos_mid"]))
        cw_h = hx2 - hx1
        if cw_h < int(roi_w * min_cw_frac) or cw_h > roi_w:
            return None
        if return_line_fit:
            return (hx1, hy1, hx2, _build_line_fit_meta(fit_l, fit_r, fit_t))
        return (hx1, hy1, hx2)

    return None


def detect_physical_card_box(
    img: Image.Image,
    return_meta: bool = False,
    card_meta: Optional[dict] = None,
    side: str = "front",
    learned_prior: Optional[dict] = None,
    expected_format: Optional[str] = None,
    holder_type: Optional[str] = None,
    weak_edge_hint: Optional[str] = None,
) -> tuple[int, int, int, int] | tuple[tuple[int, int, int, int], dict]:
    """
    Two-stage multi-format physical card-stock boundary detector (Standard 2.5"x3.5",
    Tobacco / A&G Mini 1.5"x2.625", and Non-Standard formats):
      1. Builds in-memory desaturated CLAHE+Unsharp luminance (L_enh) and paper-vs-sleeve
         chroma (C_warm) channels without altering the original full-color scan.
      2. Separates solid opaque card paper from empty scanner/sleeve margin via Lab/C_warm
         + morphological closing/opening + light-bed drop-shadow bevel detection.
      3. Scores each of the 4 edges with explicit confidence and applies the
         3-Solid-Edges -> 4th-Edge Solver (+/-2.0% micro-band search or aspect-projected
         lock) whenever 3 edges are strong and 1 is weak, or raw AR deviates > 2.5%.
      4. When `holder_type` (`semi_rigid`, `toploader`, `penny_sleeve`) and/or
         `weak_edge_hint` (`bottom`) are provided, applies holder-aware canvas/tab/PVC
         masking and 3-edge solver locking prior to rotation.
    """
    h_type = str(holder_type or "").strip().lower() or None
    w_hint = str(weak_edge_hint or "").strip().lower() or None
    if w_hint not in ("top", "bottom", "left", "right"):
        w_hint = None
    holder_aware = h_type in ("semi_rigid", "toploader", "penny_sleeve")

    active_prior = learned_prior
    if active_prior is None and isinstance(card_meta, dict):
        active_prior = lookup_learned_prior(
            str(card_meta.get("set_name") or card_meta.get("Set") or ""),
            str(card_meta.get("subset") or card_meta.get("Subset") or ""),
            side=side,
        )
    eff_fmt = str(
        expected_format
        or (active_prior.get("card_format") if isinstance(active_prior, dict) else "")
        or ""
    ).strip().lower()
    prior_used = False
    prior_key: Optional[str] = None
    prior_sample_count = 0
    prior_fields_applied: list[str] = []

    w, h = img.size
    default_meta = {
        "edge_confidence": {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0},
        "edge_inferred_side": None,
        "edge_solver_used": False,
        "edge_solver_snapped": False,
        "prior_used": False,
        "prior_key": None,
        "prior_sample_count": 0,
        "card_format": _infer_card_format_from_box_dims(w, h, eff_fmt),
    }
    if w < 60 or h < 60:
        box = (0, 0, w, h)
        return (box, default_meta) if return_meta else box

    arr = np.array(img.convert("RGB"))
    scale = 800.0 / max(w, h)
    sw, sh = max(80, int(round(w * scale))), max(80, int(round(h * scale)))
    small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA)

    roi_bounds: Optional[tuple[int, int, int, int]] = None
    rail_suppress_mask: Optional[np.ndarray] = None
    rx1_roi, ry1_roi, rx2_roi, ry2_roi = 0, 0, sw, sh
    if holder_aware:
        roi_bounds, rail_suppress_mask = _compute_holder_roi_and_masks(small, h_type)
        rx1_roi, ry1_roi, rx2_roi, ry2_roi = roi_bounds

    ch = _build_edge_detection_channels(small[:, :, ::-1].copy(), roi_bounds=roi_bounds)
    lab = ch["lab"]
    bg_lab = ch["bg_lab"]
    l_enh = ch["L_enh"]
    c_warm = ch["C_warm"]
    gx = ch["gx_enh"]
    gy = ch["gy_enh"]
    cgx = ch["cgx"]
    cgy = ch["cgy"]

    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY).astype(np.float32)

    l_abs_diff = np.abs(lab[:, :, 0] - bg_lab[0])

    # Bed-polarity-aware card-stock mask:
    # - Light scanner beds (bg_lab[0] >= 150): ignore bright neutral sleeve glare (L > bg_lab[0])
    #   and capture warm paper (c_warm > 7.5), darker printed ink/borders, or rich chroma.
    # - Dark scanner beds (bg_lab[0] < 150): capture dark stadium/full-bleed photo bottoms
    #   ((L - bg_lab[0]) > 12.0), warm paper, or chroma while ignoring cool blue-gray empty sleeve.
    if float(bg_lab[0]) >= 150.0:
        l_dark_diff = bg_lab[0] - lab[:, :, 0]
        opaque = ((c_warm > 7.5) | (l_dark_diff > 18.0) | ((hsv[:, :, 1] > 38) & (hsv[:, :, 2] > 45))).astype(np.uint8) * 255
    else:
        l_bright_diff = lab[:, :, 0] - bg_lab[0]
        opaque = ((c_warm > 7.5) | (l_bright_diff > 12.0) | (l_abs_diff > 22.0) | ((hsv[:, :, 1] > 36) & (hsv[:, :, 2] > 40))).astype(np.uint8) * 255

    translucent_pocket_stripped = False
    if holder_aware:
        if rx1_roi > 0:
            opaque[:, :rx1_roi] = 0
        if rx2_roi < sw:
            opaque[:, rx2_roi:] = 0
        if ry1_roi > 0:
            opaque[:ry1_roi, :] = 0
        if ry2_roi < sh:
            opaque[ry2_roi:, :] = 0
        if rail_suppress_mask is not None:
            if h_type in ("semi_rigid", "toploader", "penny_sleeve"):
                roi_area_px = float(max(1, (rx2_roi - rx1_roi) * (ry2_roi - ry1_roi)))
                sup_in_roi = float(np.count_nonzero(rail_suppress_mask[ry1_roi:ry2_roi, rx1_roi:rx2_roi]))
                if (sup_in_roi / roi_area_px) >= 0.22:
                    translucent_pocket_stripped = True
            opaque[rail_suppress_mask] = 0
        if (
            not translucent_pocket_stripped
            and float(bg_lab[0]) >= 150.0
            and eff_fmt != "standard"
            and h_type in ("penny_sleeve", "toploader")
        ):
            # Generalize perimeter-connected translucent sleeve/pocket stripping for Minis inside
            # penny sleeves or toploaders, guarded so Standard-proportioned cards are never degraded.
            l_hp_h = np.abs(lab[:, :, 0] - cv2.GaussianBlur(lab[:, :, 0], (5, 5), 0))
            auto_vinyl_h = (
                (lab[:, :, 0] >= 145.0)
                & (lab[:, :, 0] <= 232.0)
                & (lab[:, :, 2] <= 126.5)
                & (np.abs(lab[:, :, 1] - 128.0) <= 6.0)
                & (hsv[:, :, 1] <= 42.0)
                & (l_hp_h < 3.2)
            )
            roi_mask_h = np.zeros((sh, sw), dtype=bool)
            roi_mask_h[ry1_roi:ry2_roi, rx1_roi:rx2_roi] = True
            auto_vinyl_h &= roi_mask_h
            roi_area_h = float(max(1, (rx2_roi - rx1_roi) * (ry2_roi - ry1_roi)))
            if (float(np.count_nonzero(auto_vinyl_h)) / roi_area_h) >= 0.22:
                n_av, av_lbls = cv2.connectedComponents(auto_vinyl_h.astype(np.uint8), connectivity=4)
                if n_av > 1:
                    b_ring = np.zeros((sh, sw), dtype=bool)
                    bx_p = max(4, int(round(0.06 * max(1, rx2_roi - rx1_roi))))
                    by_p = max(4, int(round(0.06 * max(1, ry2_roi - ry1_roi))))
                    b_ring[ry1_roi : min(ry2_roi, ry1_roi + by_p), rx1_roi:rx2_roi] = True
                    b_ring[max(ry1_roi, ry2_roi - by_p) : ry2_roi, rx1_roi:rx2_roi] = True
                    b_ring[ry1_roi:ry2_roi, rx1_roi : min(rx2_roi, rx1_roi + bx_p)] = True
                    b_ring[ry1_roi:ry2_roi, max(rx1_roi, rx2_roi - bx_p) : rx2_roi] = True
                    # Also seed from translucent sleeve pixels directly bordering the outer scanner bed
                    outer_bed_mask = ((opaque == 0) & roi_mask_h).astype(np.uint8)
                    n_ob, ob_lbls = cv2.connectedComponents(outer_bed_mask, connectivity=4)
                    if n_ob > 1:
                        ob_seeds = set(np.unique(ob_lbls[b_ring & (ob_lbls > 0)]).tolist())
                        if ob_seeds:
                            ext_bed = np.isin(ob_lbls, list(ob_seeds)).astype(np.uint8)
                            ext_bed_dil = cv2.dilate(ext_bed, np.ones((5, 5), dtype=np.uint8), iterations=1) > 0
                            b_ring = b_ring | ext_bed_dil
                    seed_av = set(np.unique(av_lbls[b_ring & (av_lbls > 0)]).tolist())
                    if seed_av:
                        pocket_av = np.isin(av_lbls, list(seed_av))
                        rem_opaque = (opaque > 0) & (~pocket_av) & roi_mask_h
                        rem_frac = float(np.count_nonzero(rem_opaque)) / roi_area_h
                        pocket_frac = float(np.count_nonzero(pocket_av)) / roi_area_h
                        if pocket_frac >= 0.22 and rem_frac >= 0.10:
                            allow_strip = (eff_fmt == "mini")
                            if not allow_strip:
                                ys_r, xs_r = np.nonzero(rem_opaque)
                                if xs_r.size >= 120:
                                    rw_r = float(max(1, int(xs_r.max()) - int(xs_r.min()) + 1))
                                    rh_r = float(max(1, int(ys_r.max()) - int(ys_r.min()) + 1))
                                    ar_r = min(rw_r, rh_r) / max(rw_r, rh_r)
                                    if ar_r <= 0.635:
                                        allow_strip = True
                            if allow_strip:
                                opaque[pocket_av] = 0
                                translucent_pocket_stripped = True
    elif float(bg_lab[0]) >= 150.0:
        # Auto-detect wide translucent semi-rigid vinyl pocket surrounding a Mini card
        # (even when holder_type was not explicitly passed): strip perimeter-connected
        # optically smooth cool-translucent vinyl only when a compact opaque card core remains.
        l_hp_auto = np.abs(lab[:, :, 0] - cv2.GaussianBlur(lab[:, :, 0], (5, 5), 0))
        auto_vinyl = (
            (lab[:, :, 0] >= 145.0)
            & (lab[:, :, 0] <= 228.0)
            & (lab[:, :, 2] <= 125.5)
            & (np.abs(lab[:, :, 1] - 128.0) <= 5.5)
            & (hsv[:, :, 1] <= 42.0)
            & (l_hp_auto < 3.2)
        )
        if float(np.mean(auto_vinyl)) >= 0.22:
            n_av, av_lbls = cv2.connectedComponents(auto_vinyl.astype(np.uint8), connectivity=4)
            if n_av > 1:
                b_ring = np.zeros((sh, sw), dtype=bool)
                bx_p = max(4, int(round(0.06 * sw)))
                by_p = max(4, int(round(0.06 * sh)))
                b_ring[:by_p, :] = True
                b_ring[sh - by_p:, :] = True
                b_ring[:, :bx_p] = True
                b_ring[:, sw - bx_p:] = True
                seed_av = set(np.unique(av_lbls[b_ring & (av_lbls > 0)]).tolist())
                if seed_av:
                    pocket_av = np.isin(av_lbls, list(seed_av))
                    rem_opaque = (opaque > 0) & (~pocket_av)
                    if float(np.mean(pocket_av)) >= 0.22 and float(np.mean(rem_opaque)) >= 0.10:
                        opaque[pocket_av] = 0
                        translucent_pocket_stripped = True

    # Erase thin 1-4px sleeve rims/glare first, then bridge printed interior details
    k_open = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
    opened = cv2.morphologyEx(opaque, cv2.MORPH_OPEN, k_open, iterations=1)
    cleaned = cv2.morphologyEx(opened, cv2.MORPH_CLOSE, k_close, iterations=1)
    if holder_aware:
        if rx1_roi > 0:
            cleaned[:, :rx1_roi] = 0
        if rx2_roi < sw:
            cleaned[:, rx2_roi:] = 0
        if ry1_roi > 0:
            cleaned[:ry1_roi, :] = 0
        if ry2_roi < sh:
            cleaned[ry2_roi:, :] = 0
        if rail_suppress_mask is not None:
            cleaned[rail_suppress_mask] = 0

    n_lbl, _, stats, _ = cv2.connectedComponentsWithStats(cleaned, connectivity=8)
    best_comp = None
    best_area = 0
    total_area = float((rx2_roi - rx1_roi) * (ry2_roi - ry1_roi)) if holder_aware else float(sw * sh)
    min_comp_area_frac = 0.10 if (h_type in ("semi_rigid", "toploader", "penny_sleeve") or eff_fmt == "mini") else 0.11
    for idx in range(1, n_lbl):
        a = int(stats[idx, cv2.CC_STAT_AREA])
        if a >= min_comp_area_frac * total_area and a > best_area:
            bx = int(stats[idx, cv2.CC_STAT_LEFT])
            by = int(stats[idx, cv2.CC_STAT_TOP])
            bw = int(stats[idx, cv2.CC_STAT_WIDTH])
            bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
            if bw >= 40 and bh >= 40:
                best_area = a
                best_comp = (bx, by, bx + bw, by + bh)

    fanfold_edges: Optional[tuple[int, int, int]] = None
    fanfold_line_fit: Optional[dict] = None
    if holder_aware and w_hint == "bottom" and float(bg_lab[0]) >= 150.0:
        ff_raw = _detect_holder_fanfold_card_edges(
            small,
            lab,
            gx,
            gy,
            cgx,
            cgy,
            (rx1_roi, ry1_roi, rx2_roi, ry2_roi),
            str(h_type),
            return_line_fit=True,
            expected_format=eff_fmt or None,
        )
        if ff_raw is not None:
            cand_ff = (ff_raw[0], ff_raw[1], ff_raw[2])
            # If translucent pocket stripping already isolated a compact Mini card inside a holder,
            # do not let fanfold edges expand back out onto the outer sleeve/weld seam.
            if (
                translucent_pocket_stripped
                and h_type in ("semi_rigid", "toploader", "penny_sleeve")
                and best_comp is not None
                and (cand_ff[2] - cand_ff[0]) > int(round((best_comp[2] - best_comp[0]) * 1.28))
            ):
                fanfold_edges = None
                fanfold_line_fit = None
            else:
                fanfold_edges = cand_ff
                fanfold_line_fit = ff_raw[3] if len(ff_raw) >= 4 else None
        if fanfold_edges is not None and best_comp is None:
            fx1, fy1, fx2 = fanfold_edges
            est_ar_ff = (2.625 / 1.5) if eff_fmt == "mini" else 1.400
            fy2 = max(fy1 + 40, min(ry2_roi, int(round(fy1 + (fx2 - fx1) / est_ar_ff))))
            best_comp = (fx1, fy1, fx2, fy2)

    if best_comp is not None:
        bx1, by1, bx2, by2 = best_comp
        bw_c = max(40, bx2 - bx1)
        bh_c = max(40, by2 - by1)
        is_dark_bed = float(bg_lab[0]) < 150.0

        if fanfold_edges is not None:
            bx1, by1, bx2 = fanfold_edges
            roi_w_ff = max(40, rx2_roi - rx1_roi)
            is_sr_mini_ff = (eff_fmt == "mini")
            if not is_sr_mini_ff and not eff_fmt and h_type in ("semi_rigid", "toploader", "penny_sleeve") and (bx2 - bx1) < int(roi_w_ff * 0.72):
                # Check whether the opaque card core terminates at Mini height (~cw/1.75) inside the semi-rigid
                in_x1_ff = max(bx1, bx1 + int(round((bx2 - bx1) * 0.12)))
                in_x2_ff = min(bx2, bx2 - int(round((bx2 - bx1) * 0.12)))
                if in_x2_ff > in_x1_ff + 10:
                    row_occ_ff = (cleaned[by1:ry2_roi, in_x1_ff:in_x2_ff] > 0).mean(axis=1)
                    occ_rows_ff = np.where(row_occ_ff >= 0.25)[0]
                    if occ_rows_ff.size >= 30:
                        obs_h_ff = int(occ_rows_ff[-1]) + 1
                        obs_ar_ff = float(bx2 - bx1) / float(max(1, obs_h_ff))
                        if 1.54 <= obs_ar_ff <= 1.98:
                            is_sr_mini_ff = True
            est_ar_ff = (2.625 / 1.5) if is_sr_mini_ff else 1.400
            by2 = max(by1 + 40, min(ry2_roi, int(round(by1 + (bx2 - bx1) / est_ar_ff))))
            bw_c = max(40, bx2 - bx1)
            bh_c = max(40, by2 - by1)
            shadow_box = (bx1, by1, bx2, by2)
            shadow_found = {"left": True, "right": True, "top": True, "bottom": is_sr_mini_ff}
            mid_y1, mid_y2 = int(by1 + bh_c * 0.2), int(by2 - bh_c * 0.2)
            mid_x1, mid_x2 = int(bx1 + bw_c * 0.2), int(bx2 - bw_c * 0.2)
            prof_x = np.mean(gx[max(0, mid_y1):max(1, mid_y2), :] + 1.5 * cgx[max(0, mid_y1):max(1, mid_y2), :], axis=0)
            prof_y = np.mean(gy[:, max(0, mid_x1):max(1, mid_x2)] + 1.5 * cgy[:, max(0, mid_x1):max(1, mid_x2)], axis=1)
            x1, y1, x2, y2 = bx1, by1, bx2, by2
        else:
            # Row/column projection trim: if a mini card sits inside a large sleeve where a sliver of
            # sleeve shadow bridged across the empty half, trim columns/rows with <18% foreground occupancy
            sub_mask = (cleaned[by1:by2, bx1:bx2] > 0)
            col_fill = sub_mask.mean(axis=0)
            row_fill = sub_mask.mean(axis=1)
            valid_cols = np.where(col_fill >= 0.18)[0]
            valid_rows = np.where(row_fill >= 0.18)[0]
            if valid_cols.size >= 40:
                bx1, bx2 = bx1 + int(valid_cols[0]), bx1 + int(valid_cols[-1]) + 1
                bw_c = max(40, bx2 - bx1)
            if valid_rows.size >= 40:
                by1, by2 = by1 + int(valid_rows[0]), by1 + int(valid_rows[-1]) + 1
                bh_c = max(40, by2 - by1)

            # Dark-bed extent recovery: MORPH_OPEN(11x11) can erase thin white bio-text/graphics
            # sitting on dark photo bottoms (e.g. Stadium Club backs), truncating by2.
            # Only run when dark photo bottom truncated height (bw_c / bh_c > 0.74).
            if is_dark_bed and (bw_c / float(max(1, bh_c))) > 0.74:
                k_soft_open = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
                opaque_soft = cv2.morphologyEx(
                    cv2.morphologyEx(opaque, cv2.MORPH_OPEN, k_soft_open, iterations=1),
                    cv2.MORPH_CLOSE, k_close, iterations=1,
                )
                span_x1 = max(0, bx1 + int(bw_c * 0.10))
                span_x2 = min(sw, bx2 - int(bw_c * 0.10))
                max_y2 = min(sh, by1 + int(round(bw_c / (2.5 / 3.5))) + 12)
                if span_x2 - span_x1 >= 24:
                    last_hit = by2 - 1
                    gap = 0
                    for yy in range(by2, max_y2):
                        if (opaque_soft[yy, span_x1:span_x2] > 0).mean() >= 0.25:
                            last_hit = yy
                            gap = 0
                        else:
                            gap += 1
                            if gap > 14:
                                break
                    by2 = max(by2, last_hit + 1)
                    bh_c = max(40, by2 - by1)

            shadow_roi = roi_bounds
            if translucent_pocket_stripped:
                # Keep light-bed shadow search strictly tight around the opaque card core
                # so it never jumps across the translucent semi-rigid pocket to the outer weld seam.
                sh_pad_x = max(8, min(20, int(round(bw_c * 0.08))))
                sh_pad_y = max(8, min(20, int(round(bh_c * 0.08))))
                shadow_roi = (
                    max(rx1_roi, bx1 - sh_pad_x),
                    max(ry1_roi, by1 - sh_pad_y),
                    min(rx2_roi, bx2 + sh_pad_x),
                    min(ry2_roi, by2 + sh_pad_y),
                )
            shadow_box, shadow_found = _detect_light_bed_shadow_edges(
                lab, gx, gy, (bx1, by1, bx2, by2), bg_lab,
                l_enh=l_enh, c_warm=c_warm, cgx=cgx, cgy=cgy, return_hits=True,
                roi_bounds=shadow_roi,
            )
            if shadow_box is not None:
                bx1, by1, bx2, by2 = shadow_box
                bw_c = max(40, bx2 - bx1)
                bh_c = max(40, by2 - by1)

            mid_y1, mid_y2 = int(by1 + bh_c * 0.2), int(by2 - bh_c * 0.2)
            mid_x1, mid_x2 = int(bx1 + bw_c * 0.2), int(bx2 - bw_c * 0.2)
            prof_x = np.mean(gx[max(0, mid_y1):max(1, mid_y2), :] + 1.5 * cgx[max(0, mid_y1):max(1, mid_y2), :], axis=0)
            prof_y = np.mean(gy[:, max(0, mid_x1):max(1, mid_x2)] + 1.5 * cgy[:, max(0, mid_x1):max(1, mid_x2)], axis=1)

            pad_x = 3 if shadow_box is not None else max(4, int(sw * 0.02))
            pad_y = 3 if shadow_box is not None else max(4, int(sh * 0.02))

            def _snap_local(prof: np.ndarray, approx: int, pad: int, min_bound: int = 0, max_bound: Optional[int] = None) -> int:
                lim_hi = (len(prof) - 1) if max_bound is None else min(len(prof) - 1, max_bound)
                lo = max(min_bound, approx - pad)
                hi = min(lim_hi, approx + pad)
                if hi <= lo:
                    return int(np.clip(approx, min_bound, lim_hi))
                seg = prof[lo:hi + 1]
                if float(np.max(seg)) < 6.0:
                    return int(np.clip(approx, min_bound, lim_hi))
                return lo + int(np.argmax(seg))

            if holder_aware:
                x1 = _snap_local(prof_x, bx1, pad_x, rx1_roi, rx2_roi - 1)
                x2 = _snap_local(prof_x, bx2, pad_x, rx1_roi + 1, rx2_roi)
                y1 = _snap_local(prof_y, by1, pad_y, ry1_roi, ry2_roi - 1)
                y2 = _snap_local(prof_y, by2, pad_y, ry1_roi + 1, ry2_roi)
            else:
                x1 = _snap_local(prof_x, bx1, pad_x)
                x2 = _snap_local(prof_x, bx2, pad_x)
                y1 = _snap_local(prof_y, by1, pad_y)
                y2 = _snap_local(prof_y, by2, pad_y)

        cw_c = max(40, x2 - x1)
        ch_c = max(40, y2 - y1)
        cand_ar = cw_c / float(ch_c)

        # Multi-format prior: Standard (0.7143 / 1.400) vs. Tobacco/A&G Mini (0.5714 / 1.750)
        target_ar = None
        if eff_fmt == "mini":
            target_ar = (2.625 / 1.5) if (cw_c > ch_c) else (1.5 / 2.625)
            if isinstance(active_prior, dict):
                prior_used = True
                prior_key = active_prior.get("prior_key")
                prior_sample_count = int(active_prior.get("prior_sample_count") or active_prior.get("sample_count") or 0)
        elif eff_fmt in ("standard", "oversized"):
            target_ar = 1.400 if (cw_c > ch_c) else (2.5 / 3.5)
            if isinstance(active_prior, dict):
                prior_used = True
                prior_key = active_prior.get("prior_key")
                prior_sample_count = int(active_prior.get("prior_sample_count") or active_prior.get("sample_count") or 0)
        elif 0.62 <= cand_ar <= 0.84:
            target_ar = 2.5 / 3.5
        elif 1.22 <= cand_ar <= 1.56:
            target_ar = 1.400
        elif 0.45 <= cand_ar < 0.62:
            # Distinguish a genuine Mini (narrow card surrounded by empty sleeve/scanner bed)
            # from a Standard white-bordered card whose neutral white side borders were trimmed
            # or whose dark inner printed frame locked L_enh.
            std_w = int(round(ch_c * (2.5 / 3.5)))
            is_std_aspect_scan = (0.65 <= (sw / float(max(1, sh))) <= 0.79)
            full_height_std_scan = is_std_aspect_scan and (ch_c / float(max(1, sh)) >= 0.84)
            left_m = x1 / float(max(1, sw))
            right_m = (sw - x2) / float(max(1, sw))
            no_dual_empty_margin = (left_m < 0.12 and right_m < 0.14) or ((left_m + right_m) < 0.21)

            has_outer_std_edges = False
            if (not translucent_pocket_stripped) and std_w <= int(sw * 0.96) and (x1 > int(sw * 0.10) or (sw - x2) > int(sw * 0.10)):
                left_outer_band = prof_x[max(2, int(sw * 0.02)):max(3, x1 - int(sw * 0.03))]
                right_outer_band = prof_x[min(sw - 3, x2 + int(sw * 0.03)):min(sw - 2, int(sw * 0.98))]
                l_pk = float(np.max(left_outer_band)) if left_outer_band.size > 0 else 0.0
                r_pk = float(np.max(right_outer_band)) if right_outer_band.size > 0 else 0.0
                outer_l_patch = lab[max(0, mid_y1):max(1, mid_y2), max(2, int(sw * 0.03)):max(3, x1 - 4), 0]
                outer_b_patch = lab[max(0, mid_y1):max(1, mid_y2), max(2, int(sw * 0.03)):max(3, x1 - 4), 2]
                outer_is_white_paper = (
                    outer_l_patch.size > 0
                    and float(np.median(outer_l_patch)) >= 212.0
                    and float(np.median(outer_b_patch)) >= 126.0
                    and float(bg_lab[0]) >= 180.0
                )
                if l_pk >= 7.5 and r_pk >= 7.5 and outer_is_white_paper:
                    cand_x1 = max(2, int(sw * 0.02)) + int(np.argmax(left_outer_band))
                    cand_x2 = min(sw - 3, x2 + int(sw * 0.03)) + int(np.argmax(right_outer_band))
                    cand_std_ar = float(max(1, cand_x2 - cand_x1)) / float(max(1, ch_c))
                    if 0.63 <= cand_std_ar <= 0.84:
                        has_outer_std_edges = True

            if (full_height_std_scan and no_dual_empty_margin) or has_outer_std_edges:
                target_ar = 2.5 / 3.5
                lo_l = max(2, int(sw * 0.015))
                hi_l = max(lo_l + 1, x1 - int(sw * 0.015))
                lo_r = min(sw - 3, x2 + int(sw * 0.015))
                hi_r = min(sw - 2, int(sw * 0.985))
                if hi_l > lo_l and float(np.max(prof_x[lo_l:hi_l])) >= 7.5:
                    x1 = lo_l + int(np.argmax(prof_x[lo_l:hi_l]))
                if hi_r > lo_r and float(np.max(prof_x[lo_r:hi_r])) >= 7.5:
                    x2 = lo_r + int(np.argmax(prof_x[lo_r:hi_r]))
                cw_c = max(40, x2 - x1)
                cand_ar = cw_c / float(ch_c)
            else:
                target_ar = 1.5 / 2.625
        elif 1.58 <= cand_ar <= 1.92:
            target_ar = 2.625 / 1.5
        elif sh > sw and 0.84 < cand_ar <= 0.96:
            # Portrait scan whose top or bottom dark-bed edge collapsed inward
            exp_h_std = int(round(cw_c / (2.5 / 3.5)))
            if exp_h_std <= int(sh * 0.99):
                target_ar = 2.5 / 3.5

        edge_conf = {
            side: _score_edge_confidence(
                side,
                {"left": x1, "right": x2, "top": y1, "bottom": y2}[side],
                (x1, y1, x2, y2),
                l_enh, c_warm, gx, gy,
            )
            for side in ("left", "right", "top", "bottom")
        }

        # Holder-aware landscape/fanfold target_ar safeguard (e.g. when weak bottom collapsed upward or expanded onto sleeve)
        if w_hint is not None and not eff_fmt:
            if sw > sh and w_hint in ("top", "bottom"):
                roi_w_eff = max(40, rx2_roi - rx1_roi)
                if cw_c / float(roi_w_eff) < 0.68 and 1.56 <= cand_ar <= 1.96 and shadow_found.get(w_hint, False):
                    target_ar = 2.625 / 1.5
                else:
                    target_ar = 1.400
            elif sh >= sw and w_hint in ("top", "bottom") and target_ar is None:
                target_ar = 2.5 / 3.5

        edge_inferred_side: Optional[str] = None
        edge_solver_used = False
        edge_solver_snapped = False
        hint_solved = False

        if w_hint in ("left", "right", "top", "bottom") and target_ar is not None:
            ar_dev_hint = abs(cand_ar - target_ar) / target_ar
            hint_needs_solve = (
                edge_conf.get(w_hint, 0.0) < 0.62
                or (not shadow_found.get(w_hint, False))
                or ar_dev_hint > 0.02
            )
            if hint_needs_solve:
                if w_hint == "bottom":
                    raw_h_coord = int(round(y1 + cw_c / target_ar))
                    dim_h, lo_b, hi_b = sh, y1 + 40, ry2_roi
                elif w_hint == "top":
                    raw_h_coord = int(round(y2 - cw_c / target_ar))
                    dim_h, lo_b, hi_b = sh, ry1_roi, y2 - 40
                elif w_hint == "right":
                    raw_h_coord = int(round(x1 + ch_c * target_ar))
                    dim_h, lo_b, hi_b = sw, x1 + 40, rx2_roi
                else:
                    raw_h_coord = int(round(x2 - ch_c * target_ar))
                    dim_h, lo_b, hi_b = sw, rx1_roi, x2 - 40
                if hi_b >= lo_b:
                    exp_h_coord = int(np.clip(raw_h_coord, lo_b, hi_b))
                    band_h = max(4, int(round(dim_h * 0.02)))
                    proj_box = (
                        (exp_h_coord, y1, x2, y2) if w_hint == "left" else
                        (x1, y1, exp_h_coord, y2) if w_hint == "right" else
                        (x1, exp_h_coord, x2, y2) if w_hint == "top" else
                        (x1, y1, x2, exp_h_coord)
                    )
                    snapped_h = _search_micro_band_edge(
                        w_hint, exp_h_coord, band_h, proj_box,
                        l_enh, c_warm, gx, gy, cgx, cgy,
                    )
                    if snapped_h is not None and lo_b <= snapped_h <= hi_b:
                        snap_ok = True
                        if h_type in ("toploader", "semi_rigid") and w_hint == "bottom":
                            l_hp_b = np.abs(lab[:, :, 0] - cv2.GaussianBlur(lab[:, :, 0], (5, 5), 0))
                            if _strip_is_translucent_holder(
                                "bottom",
                                snapped_h,
                                max(rx1_roi + 4, int(x1 + cw_c * 0.22)),
                                min(rx2_roi - 4, int(x2 - cw_c * 0.22)),
                                lab[:, :, 0],
                                lab[:, :, 1],
                                lab[:, :, 2],
                                hsv[:, :, 1].astype(np.float32),
                                l_hp_b,
                                str(h_type),
                            ):
                                snap_ok = False
                        if snap_ok:
                            final_h = snapped_h
                            edge_solver_snapped = True
                        else:
                            final_h = exp_h_coord
                            edge_solver_snapped = False
                    else:
                        final_h = exp_h_coord
                        edge_solver_snapped = False
                    if w_hint == "left":
                        x1 = final_h
                    elif w_hint == "right":
                        x2 = final_h
                    elif w_hint == "top":
                        y1 = final_h
                    else:
                        y2 = final_h
                    cw_c = max(40, x2 - x1)
                    ch_c = max(40, y2 - y1)
                    cand_ar = cw_c / float(ch_c)
                    edge_inferred_side = w_hint
                    edge_solver_used = True
                    edge_conf[w_hint] = _score_edge_confidence(
                        w_hint, final_h, (x1, y1, x2, y2),
                        l_enh, c_warm, gx, gy,
                    )
                    hint_solved = True

        if target_ar is not None and not hint_solved:
            ar_dev = abs(cand_ar - target_ar) / target_ar
            sorted_edges = sorted(edge_conf.items(), key=lambda kv: kv[1])
            w_side, w_conf = sorted_edges[0]
            _, s2_conf = sorted_edges[1]
            three_solid_one_weak = (s2_conf >= 0.58 and (w_conf < 0.55 or w_conf < s2_conf - 0.18))
            solver_trigger = (three_solid_one_weak or ar_dev > 0.06) if is_dark_bed else (three_solid_one_weak or ar_dev > 0.025)

            if solver_trigger:
                def _project_coord(side: str) -> int:
                    if side == "left":
                        return int(round(x2 - ch_c * target_ar))
                    if side == "right":
                        return int(round(x1 + ch_c * target_ar))
                    if side == "top":
                        return int(round(y2 - cw_c / target_ar))
                    return int(round(y1 + cw_c / target_ar))

                def _is_valid_proj(side: str, p_val: int) -> bool:
                    lo_x = rx1_roi if holder_aware else 0
                    hi_x = rx2_roi if holder_aware else sw
                    lo_y = ry1_roi if holder_aware else 0
                    hi_y = ry2_roi if holder_aware else sh
                    if side == "left":
                        return lo_x <= p_val <= x2 - 40
                    if side == "right":
                        return x1 + 40 <= p_val <= hi_x
                    if side == "top":
                        return lo_y <= p_val <= y2 - 40
                    return y1 + 40 <= p_val <= hi_y

                def _strip_fg_frac(side: str, a_pos: int, b_pos: int) -> float:
                    lo_p, hi_p = min(a_pos, b_pos), max(a_pos, b_pos)
                    if hi_p <= lo_p + 1:
                        return 0.0
                    if side in ("left", "right"):
                        ty1 = max(0, y1 + int(ch_c * 0.15))
                        ty2 = min(sh, y2 - int(ch_c * 0.15))
                        if ty2 <= ty1 + 4:
                            return 0.0
                        op_s = opaque[ty1:ty2, lo_p:hi_p] > 0
                        lab_s = lab[ty1:ty2, lo_p:hi_p, 0]
                        cw_s = c_warm[ty1:ty2, lo_p:hi_p]
                        gx_s = gx[ty1:ty2, lo_p:hi_p]
                        gy_s = gy[ty1:ty2, lo_p:hi_p]
                    else:
                        tx1 = max(0, x1 + int(cw_c * 0.15))
                        tx2 = min(sw, x2 - int(cw_c * 0.15))
                        if tx2 <= tx1 + 4:
                            return 0.0
                        op_s = opaque[lo_p:hi_p, tx1:tx2] > 0
                        lab_s = lab[lo_p:hi_p, tx1:tx2, 0]
                        cw_s = c_warm[lo_p:hi_p, tx1:tx2]
                        gx_s = gx[lo_p:hi_p, tx1:tx2]
                        gy_s = gy[lo_p:hi_p, tx1:tx2]
                    if is_dark_bed:
                        fg_m = op_s | ((lab_s - float(bg_lab[0])) > 18.0)
                    else:
                        fg_m = op_s | ((float(bg_lab[0]) - lab_s) > 16.0) | (cw_s > 6.5) | (gx_s > 18.0) | (gy_s > 18.0)
                    return float(np.mean(fg_m))

                def _inward_strip_has_foreground(side: str, new_coord: int) -> bool:
                    if side == "left" and new_coord > x1 + 3:
                        return _strip_fg_frac("left", x1, new_coord) >= 0.35
                    if side == "right" and new_coord < x2 - 3:
                        return _strip_fg_frac("right", new_coord, x2) >= 0.35
                    if side == "top" and new_coord > y1 + 3:
                        return _strip_fg_frac("top", y1, new_coord) >= 0.35
                    if side == "bottom" and new_coord < y2 - 3:
                        return _strip_fg_frac("bottom", new_coord, y2) >= 0.35
                    return False

                chosen_side: Optional[str] = None
                if float(bg_lab[0]) >= 150.0 and ar_dev > 0.025:
                    # On light beds, if 3 outer drop-shadows were found and 1 side missed its shadow,
                    # that shadowless side likely collapsed onto inner artwork (high inner-edge gradient)
                    missing_shadows = [s for s, found in shadow_found.items() if not found]
                    if len(missing_shadows) == 1:
                        ms = missing_shadows[0]
                        p_ms = _project_coord(ms)
                        if _is_valid_proj(ms, p_ms) and (
                            (cand_ar < target_ar and ms in ("left", "right"))
                            or (cand_ar > target_ar and ms in ("top", "bottom"))
                        ):
                            chosen_side = ms

                if chosen_side is None and three_solid_one_weak:
                    p_cand = _project_coord(w_side)
                    if _is_valid_proj(w_side, p_cand):
                        chosen_side = w_side

                if chosen_side is None and ar_dev > 0.025:
                    if cand_ar < target_ar:
                        # Too narrow or too tall: check if expanding a shadowless left/right outward fits, else trim top/bottom
                        lr_cands = [s for s in ("left", "right") if not shadow_found.get(s, False)]
                        if lr_cands:
                            lr_weak = min(lr_cands, key=lambda s: edge_conf[s])
                        else:
                            lr_weak = "left" if edge_conf["left"] <= edge_conf["right"] else "right"
                        p_lr = _project_coord(lr_weak)
                        exp_w = int(round(ch_c * target_ar))
                        other_lr = "right" if lr_weak == "left" else "left"
                        if (
                            exp_w > cw_c
                            and _is_valid_proj(lr_weak, p_lr)
                            and not shadow_found.get(lr_weak, False)
                            and (
                                (shadow_found.get(other_lr, False) and (shadow_found.get("top", False) or shadow_found.get("bottom", False)))
                                or edge_conf[lr_weak] < min(edge_conf["top"], edge_conf["bottom"])
                            )
                        ):
                            chosen_side = lr_weak
                        else:
                            excess = max(1, ch_c - int(round(cw_c / target_ar)))
                            top_fill = float((cleaned[y1:min(y2, y1 + max(4, excess)), x1:x2] > 0).mean())
                            bot_fill = float((cleaned[max(y1, y2 - max(4, excess)):y2, x1:x2] > 0).mean())
                            if top_fill < bot_fill * 0.65:
                                chosen_side = "top"
                            elif bot_fill < top_fill * 0.65:
                                chosen_side = "bottom"
                            else:
                                chosen_side = "top" if edge_conf["top"] <= edge_conf["bottom"] else "bottom"
                    else:
                        # Too wide or too short: extend weak top/bottom if it fits and is weaker than L/R, else trim L/R
                        tb_weak = "top" if edge_conf["top"] <= edge_conf["bottom"] else "bottom"
                        p_tb = _project_coord(tb_weak)
                        if _is_valid_proj(tb_weak, p_tb) and edge_conf[tb_weak] < min(edge_conf["left"], edge_conf["right"]):
                            chosen_side = tb_weak
                        else:
                            chosen_side = "left" if edge_conf["left"] <= edge_conf["right"] else "right"

                if chosen_side is not None:
                    raw_exp = _project_coord(chosen_side)
                    dim = sw if chosen_side in ("left", "right") else sh
                    exp_coord = int(np.clip(raw_exp, 0, dim))
                    if _is_valid_proj(chosen_side, exp_coord):
                        band_px = max(4, int(round(dim * 0.02)))
                        snapped = _search_micro_band_edge(
                            chosen_side, exp_coord, band_px, (x1, y1, x2, y2),
                            l_enh, c_warm, gx, gy, cgx, cgy,
                        )
                        final_coord = snapped if (snapped is not None and _is_valid_proj(chosen_side, snapped)) else exp_coord
                        if _inward_strip_has_foreground(chosen_side, final_coord):
                            # Reject inward shrink across opaque cardstock; try expanding weaker orthogonal edge outward instead
                            alt_side = (
                                ("left" if edge_conf["left"] <= edge_conf["right"] else "right")
                                if chosen_side in ("top", "bottom")
                                else ("top" if edge_conf["top"] <= edge_conf["bottom"] else "bottom")
                            )
                            alt_dim = sw if alt_side in ("left", "right") else sh
                            alt_exp = int(np.clip(_project_coord(alt_side), 0, alt_dim))
                            moves_outward = (
                                (alt_side == "left" and alt_exp < x1)
                                or (alt_side == "right" and alt_exp > x2)
                                or (alt_side == "top" and alt_exp < y1)
                                or (alt_side == "bottom" and alt_exp > y2)
                            )
                            alt_fg_ok = True
                            if is_dark_bed and moves_outward:
                                a0, a1 = (
                                    (alt_exp, x1) if alt_side == "left" else
                                    (x2, alt_exp) if alt_side == "right" else
                                    (alt_exp, y1) if alt_side == "top" else
                                    (y2, alt_exp)
                                )
                                alt_fg_ok = _strip_fg_frac(alt_side, a0, a1) >= 0.20
                            if moves_outward and _is_valid_proj(alt_side, alt_exp) and alt_fg_ok:
                                chosen_side = alt_side
                                snapped = _search_micro_band_edge(
                                    chosen_side, alt_exp, max(4, int(round(alt_dim * 0.02))), (x1, y1, x2, y2),
                                    l_enh, c_warm, gx, gy, cgx, cgy,
                                )
                                final_coord = snapped if (snapped is not None and _is_valid_proj(chosen_side, snapped)) else alt_exp
                            else:
                                chosen_side = None

                        if chosen_side is not None:
                            if chosen_side == "left":
                                x1 = final_coord
                            elif chosen_side == "right":
                                x2 = final_coord
                            elif chosen_side == "top":
                                y1 = final_coord
                            else:
                                y2 = final_coord
                            edge_inferred_side = chosen_side
                            edge_solver_used = True
                            edge_solver_snapped = bool(snapped is not None and final_coord == snapped)
                            edge_conf[chosen_side] = _score_edge_confidence(
                                chosen_side, final_coord, (x1, y1, x2, y2),
                                l_enh, c_warm, gx, gy,
                            )

        if holder_aware:
            x1 = max(rx1_roi, min(rx2_roi - 40, x1))
            x2 = max(x1 + 40, min(rx2_roi, x2))
            y1 = max(ry1_roi, min(ry2_roi - 40, y1))
            y2 = max(y1 + 40, min(ry2_roi, y2))

        # Apply active learned outer_w_norm / outer_h_norm prior when detected box deviates
        # significantly from the learned set/subset geometry and at least one edge is weak.
        if (
            isinstance(active_prior, dict)
            and bool(active_prior.get("active", True))
            and active_prior.get("outer_w_norm") is not None
            and active_prior.get("outer_h_norm") is not None
        ):
            try:
                p_ow = float(active_prior["outer_w_norm"])
                p_oh = float(active_prior["outer_h_norm"])
                if 0.15 <= p_ow <= 0.99 and 0.15 <= p_oh <= 0.99:
                    det_ow = (x2 - x1) / float(max(1, sw))
                    det_oh = (y2 - y1) / float(max(1, sh))
                    dev_w = abs(det_ow - p_ow) / max(0.05, p_ow)
                    dev_h = abs(det_oh - p_oh) / max(0.05, p_oh)
                    min_ec = min(edge_conf.values()) if edge_conf else 0.0
                    if (dev_w > 0.16 or dev_h > 0.16) and min_ec < 0.68:
                        cx_p = 0.5 * (x1 + x2)
                        cy_p = 0.5 * (y1 + y2)
                        tgt_w = max(40.0, p_ow * sw)
                        tgt_h = max(40.0, p_oh * sh)
                        lo_x = rx1_roi if holder_aware else 0
                        hi_x = rx2_roi if holder_aware else sw
                        lo_y = ry1_roi if holder_aware else 0
                        hi_y = ry2_roi if holder_aware else sh
                        nx1 = int(round(max(lo_x, min(hi_x - 40, cx_p - 0.5 * tgt_w))))
                        nx2 = int(round(max(nx1 + 40, min(hi_x, cx_p + 0.5 * tgt_w))))
                        ny1 = int(round(max(lo_y, min(hi_y - 40, cy_p - 0.5 * tgt_h))))
                        ny2 = int(round(max(ny1 + 40, min(hi_y, cy_p + 0.5 * tgt_h))))
                        if dev_w > 0.16:
                            x1, x2 = nx1, nx2
                        if dev_h > 0.16:
                            y1, y2 = ny1, ny2
                        prior_used = True
                        prior_key = active_prior.get("prior_key") or prior_key
                        prior_sample_count = int(active_prior.get("prior_sample_count") or active_prior.get("sample_count") or prior_sample_count)
                        if "outer_box" not in prior_fields_applied:
                            prior_fields_applied.append("outer_box")
                    elif dev_w <= 0.16 and dev_h <= 0.16:
                        # Confirmed consistent with learned outer box prior
                        prior_used = True
                        prior_key = active_prior.get("prior_key") or prior_key
                        prior_sample_count = int(active_prior.get("prior_sample_count") or active_prior.get("sample_count") or prior_sample_count)
                        if "outer_box" not in prior_fields_applied:
                            prior_fields_applied.append("outer_box")
            except Exception:
                pass

        box = (
            max(0, int(round(x1 / scale))),
            max(0, int(round(y1 / scale))),
            min(w, int(round(x2 / scale))),
            min(h, int(round(y2 / scale))),
        )
        det_card_format = _infer_card_format_from_box_dims(box[2] - box[0], box[3] - box[1], eff_fmt)
        meta = {
            "edge_confidence": edge_conf,
            "edge_inferred_side": edge_inferred_side,
            "edge_solver_used": edge_solver_used,
            "edge_solver_snapped": edge_solver_snapped,
            "prior_used": prior_used,
            "prior_key": prior_key,
            "prior_sample_count": prior_sample_count,
            "prior_fields_applied": list(prior_fields_applied),
            "card_format": det_card_format,
            "estimated_skew_deg": (
                round(float(fanfold_line_fit.get("skew_deg", 0.0)), 2)
                if isinstance(fanfold_line_fit, dict)
                else None
            ),
            "edge_line_angles": (
                dict(fanfold_line_fit.get("edge_line_angles") or {})
                if isinstance(fanfold_line_fit, dict)
                else {}
            ),
            "orthogonal_agreement": (
                bool(fanfold_line_fit.get("orthogonal_agreement", False))
                if isinstance(fanfold_line_fit, dict)
                else False
            ),
        }
        return (box, meta) if return_meta else box

    # Fallback contour detector
    blur = cv2.GaussianBlur(gray.astype(np.uint8), (5, 5), 0)
    edges = cv2.Canny(blur, 25, 95)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    dil = cv2.dilate(edges, kernel, iterations=2)
    cnts, _ = cv2.findContours(dil, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best_box = (int(w * 0.04), int(h * 0.03), int(w * 0.96), int(h * 0.97))
    best_area = 0.0
    total_s_area = float(sw * sh)
    for c in cnts:
        x, y, cw, ch_b = cv2.boundingRect(c)
        a = float(cw * ch_b)
        if 0.25 * total_s_area <= a <= 0.98 * total_s_area and a > best_area:
            best_area = a
            best_box = (
                max(0, int(x / scale)),
                max(0, int(y / scale)),
                min(w, int((x + cw) / scale)),
                min(h, int((y + ch_b) / scale)),
            )
    return (best_box, default_meta) if return_meta else best_box


def build_corners_inspection_sheet(
    front_img: Image.Image,
    back_img: Image.Image,
    front_box: Optional[tuple[int, int, int, int]] = None,
    back_box: Optional[tuple[int, int, int, int]] = None,
    tile_size: int = 360,
) -> Image.Image:
    if front_box is None:
        front_box = detect_physical_card_box(front_img)
    if back_box is None:
        back_box = detect_physical_card_box(back_img)

    def _extract_four_corner_crops(im: Image.Image, box: tuple[int, int, int, int]) -> list[Image.Image]:
        w, h = im.size
        x1, y1, x2, y2 = box
        cw = max(100, x2 - x1)
        ch = max(100, y2 - y1)
        span = int(min(cw, ch) * 0.28)
        margin_out = int(span * 0.26)

        coords = [
            (max(0, x1 - margin_out), max(0, y1 - margin_out), min(w, x1 + span), min(h, y1 + span)),
            (max(0, x2 - span), max(0, y1 - margin_out), min(w, x2 + margin_out), min(h, y1 + span)),
            (max(0, x1 - margin_out), max(0, y2 - span), min(w, x1 + span), min(h, y2 + margin_out)),
            (max(0, x2 - span), max(0, y2 - span), min(w, x2 + margin_out), min(h, y2 + margin_out)),
        ]
        tiles = []
        for cx1, cy1, cx2, cy2 in coords:
            crop = im.crop((cx1, cy1, max(cx1 + 20, cx2), max(cy1 + 20, cy2)))
            tiles.append(crop.resize((tile_size, tile_size), Image.Resampling.LANCZOS))
        return tiles

    f_tiles = _extract_four_corner_crops(front_img, front_box)
    b_tiles = _extract_four_corner_crops(back_img, back_box)

    pad = 14
    hdr_h = 28
    canvas_w = 4 * tile_size + 5 * pad
    canvas_h = 2 * (tile_size + hdr_h) + 3 * pad
    sheet = Image.new("RGB", (canvas_w, canvas_h), (18, 22, 29))
    draw = ImageDraw.Draw(sheet)

    try:
        font = ImageFont.truetype("arial.ttf", 14)
    except Exception:
        font = ImageFont.load_default()

    f_labels = ["FRONT - TOP LEFT", "FRONT - TOP RIGHT", "FRONT - BOTTOM LEFT", "FRONT - BOTTOM RIGHT"]
    b_labels = ["BACK - TOP LEFT", "BACK - TOP RIGHT", "BACK - BOTTOM LEFT", "BACK - BOTTOM RIGHT"]

    for col_i in range(4):
        x_pos = pad + col_i * (tile_size + pad)
        y1_lbl = pad
        draw.text((x_pos + 4, y1_lbl + 4), f_labels[col_i], fill=(175, 190, 210), font=font)
        sheet.paste(f_tiles[col_i], (x_pos, y1_lbl + hdr_h))

        y2_lbl = pad * 2 + tile_size + hdr_h
        draw.text((x_pos + 4, y2_lbl + 4), b_labels[col_i], fill=(175, 190, 210), font=font)
        sheet.paste(b_tiles[col_i], (x_pos, y2_lbl + hdr_h))

    return sheet


# ==============================================================================
# 3. 4-ANGLE HORIZONTAL-AWARE BACK OCR & CARD IDENTITY MATCHER
# ==============================================================================
_FOOTER_ANCHOR_TOKENS = (
    "THETOPPSCOMPANY",
    "TOPPSCOMPANY",
    "TOPPSBASEBALL",
    "BOWMAN",
    "PANINIAMERICA",
    "UPPERDECK",
    "MAJORLEAGUEBASEBALL",
    "OFFICIALLYLICENSED",
    "PRINTEDIN",
    "MLBPA",
    "MLBP",
    "MLBPLAYERS",
    "NBAPROPERTIES",
    "NFLPA",
    "NHLPA",
    "CMP",
    "ALLRIGHTSRESERVED",
    "TRADEMARKS",
)

_HEADER_ANCHOR_TOKENS = (
    "SERIESONE",
    "SERIESTWO",
    "UPDATESERIES",
    "MAJORLEAGUEBATTING",
    "MAJORLEAGUEPITCHING",
    "BATTINGRECORD",
    "PITCHINGRECORD",
    "BORN",
    "BATS",
    "THROWS",
    "DRAFTED",
    "ACQUIRED",
    "WORLDSCHAMPIONS",
    "COMMEMORATING",
    "CERTIFIEDAUTOGRAPH",
)

_EXPECTED_CARD_OCR_TOKENS = (
    "TOPPS",
    "BOWMAN",
    "PANINI",
    "UPPERDECK",
    "MLB",
    "NBA",
    "NFL",
    "NHL",
    "BASEBALL",
    "BASKETBALL",
    "FOOTBALL",
    "HOCKEY",
    "BORN",
    "BATS",
    "THROWS",
    "SERIESONE",
    "SERIESTWO",
    "AUTOGRAPH",
    "MAJORLEAGUE",
    "OFFICIALLYLICENSED",
)


def _has_expected_card_tokens(lines: list[str]) -> bool:
    """Returns True when OCR lines contain expected card brand/league/bio/autograph or card-number tokens."""
    if not lines:
        return False
    blob = norm(" ".join(str(x or "") for x in lines))
    if any(tok in blob for tok in _EXPECTED_CARD_OCR_TOKENS):
        return True
    raw_up = " ".join(str(x or "").upper() for x in lines)
    if re.search(r"\b[A-Z0-9]{1,6}-[A-Z0-9]{1,5}\b", raw_up) or re.search(r"#\s*\d{1,4}[A-Z]?\b", raw_up):
        return True
    return False


def _score_upright_ocr_orientation(items: list[dict]) -> float:
    """
    Scores how strongly a rotated image is in its true upright reading orientation:
      - Rewards crisp horizontal text boxes (`bw > bh * 1.15`) weighted by confidence & word count.
      - Penalizes sideways vertical text boxes (`bh > bw * 1.15`) so landscape card backs
        rotate cleanly to horizontal instead of staying sideways.
      - Uses positional anchors (copyright/legal footer in bottom 35% vs top 35%,
        series/bio/stats header in top 52% vs bottom 25%) to separate 0°/180° and 90°/270° decisively!
    """
    if not items:
        return -50.0

    score = 0.0
    horiz_cnt = 0
    vert_cnt = 0
    footer_bottom_hit = False
    footer_top_hit = False
    header_top_hit = False
    header_bottom_hit = False

    for it in items:
        txt = it["text"]
        conf = float(it["conf"])
        bw = float(it["bw"])
        bh = float(it["bh"])
        cy = float(it["cy"])
        n_txt = norm(txt)
        alpha_words = len(re.findall(r"[A-Za-z]{3,}", txt))

        if bw >= bh * 1.15:
            horiz_cnt += 1
            score += conf * (3.5 + min(len(txt), 22) * 0.45 + alpha_words * 2.2)
        elif bh >= bw * 1.15 and len(txt) >= 3:
            vert_cnt += 1
            score -= conf * (6.5 + min(len(txt), 16) * 0.35)
        else:
            score += conf * 1.0

        if any(tok in n_txt for tok in _FOOTER_ANCHOR_TOKENS):
            if cy >= 0.62:
                footer_bottom_hit = True
            elif cy <= 0.38:
                footer_top_hit = True

        if any(tok in n_txt for tok in _HEADER_ANCHOR_TOKENS):
            if cy <= 0.55:
                header_top_hit = True
            elif cy >= 0.72:
                header_bottom_hit = True

    if footer_bottom_hit:
        score += 75.0
    if footer_top_hit and not footer_bottom_hit:
        score -= 60.0
    if header_top_hit:
        score += 40.0
    if header_bottom_hit and not header_top_hit:
        score -= 30.0
    if horiz_cnt >= 3 and horiz_cnt > vert_cnt * 2:
        score += 25.0

    return round(score, 2)


def _extract_top_center_cnum_roi_lines(card_img_or_arr: Image.Image | np.ndarray) -> tuple[list[str], list[str]]:
    """
    2x-upscaled Top-Center Header ROI (`x = 36%–64%, y = 2%–18%`) on upright card backs:
      - Runs standard CLAHE contrast enhancement AND dark-header inverted polarity CLAHE
        (for dark purple/black `Flagship Collection` / `Chrome` banners).
      - Returns `(combined_lines, raw_digit_candidates_1_to_200)`.
    """
    try:
        arr = np.array(card_img_or_arr.convert("RGB")) if isinstance(card_img_or_arr, Image.Image) else np.asarray(card_img_or_arr)
        if arr.ndim == 2:
            arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
        elif arr.ndim == 3 and arr.shape[2] == 4:
            arr = arr[:, :, :3]
        h, w = arr.shape[:2]
        if h < 32 or w < 32:
            return [], []

        x1 = max(0, int(round(w * 0.36)))
        x2 = min(w, max(x1 + 8, int(round(w * 0.64))))
        y1 = max(0, int(round(h * 0.02)))
        y2 = min(h, max(y1 + 8, int(round(h * 0.18))))
        roi = arr[y1:y2, x1:x2]
        if roi.size == 0:
            return [], []

        up_roi = cv2.resize(roi, (0, 0), fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
        gray = cv2.cvtColor(up_roi, cv2.COLOR_RGB2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(4, 4))

        eq_std = clahe.apply(gray)
        eq_inv = clahe.apply(255 - gray)

        pad = 10
        std_padded = cv2.copyMakeBorder(eq_std, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
        inv_padded = cv2.copyMakeBorder(eq_inv, pad, pad, pad, pad, cv2.BORDER_REPLICATE)

        lines_std = _run_rapidocr_lines(cv2.cvtColor(std_padded, cv2.COLOR_GRAY2RGB))
        lines_inv = _run_rapidocr_lines(cv2.cvtColor(inv_padded, cv2.COLOR_GRAY2RGB))
        # Also include binary Otsu on dark-header inverted polarity when faint white/foil digits exist on dark purple/black
        mean_gray = float(np.mean(gray))
        lines_otsu: list[str] = []
        if mean_gray < 125.0:
            _, bw_inv = cv2.threshold(255 - gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            # Ensure dark text on white background for OCR detector
            bw_text_dark = 255 - bw_inv
            bw_pad = cv2.copyMakeBorder(bw_text_dark, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
            lines_otsu = _run_rapidocr_lines(cv2.cvtColor(bw_pad, cv2.COLOR_GRAY2RGB))

        combined: list[str] = []
        seen_l: set[str] = set()
        for ln in list(lines_std or []) + list(lines_inv or []) + list(lines_otsu or []):
            s_ln = str(ln or "").strip()
            if s_ln and s_ln.upper() not in seen_l:
                seen_l.add(s_ln.upper())
                combined.append(s_ln)

        promoted_digits: list[str] = []
        seen_d: set[str] = set()
        for ln in combined:
            clean_u = strip_accents(ln).strip().upper()
            # Match standalone line like "45", "#45", "NO. 45", "CARD 45" or isolated 1-3 digit token (1..200)
            m_line = re.match(r"^(?:NO\.?\s*|CARD\s*)?#?\s*0*([1-9]\d?|1\d\d|200)\s*$", clean_u)
            if m_line:
                d_s = m_line.group(1)
                if d_s not in seen_d:
                    seen_d.add(d_s)
                    promoted_digits.append(d_s)
                continue
            for tok in re.split(r"\s+", clean_u):
                t_clean = tok.strip("#.,:;()[]")
                if re.match(r"^0*([1-9]\d?|1\d\d|200)$", t_clean):
                    val_i = int(t_clean)
                    if 1 <= val_i <= 200:
                        d_s = str(val_i)
                        if d_s not in seen_d:
                            seen_d.add(d_s)
                            promoted_digits.append(d_s)
        return combined, promoted_digits
    except Exception:
        return [], []


def extract_back_ocr_and_orient(
    back_img: Image.Image,
    preferred_angle: Optional[int] = None,
    force_all_angles: bool = False,
) -> tuple[Image.Image, dict]:
    """
    Fast Early-Exit 4-Angle Geometry-Aware Card Back Orientation & OCR Extractor:
    Tests `preferred_angle` first and early-exits on a decisive upright lock (`score >= 110`)
    unless `force_all_angles=True` (used by the Rotation Fixer to evaluate all 4 angles cleanly).
    """
    early_exit_thresh = float(RUNTIME_CONFIG.get("back_ocr_early_exit_score", 110.0))
    angle_order = [0, 180, 90, 270]
    if preferred_angle in (0, 90, 180, 270):
        angle_order = [int(preferred_angle)] + [a for a in angle_order if a != int(preferred_angle)]

    best_angle = angle_order[0]
    best_text_img = back_img
    best_text_lines: list[str] = []
    best_text_score = -1e9
    score_0: Optional[float] = None
    ricoh_0deg_lines: list[str] = []

    for idx_a, angle in enumerate(angle_order):
        rot_im = back_img if angle == 0 else back_img.rotate(angle, expand=True)
        w, h = rot_im.size
        scale = min(1.0, 1150.0 / max(w, h))
        small_im = rot_im.resize((max(80, int(w * scale)), max(80, int(h * scale))), Image.Resampling.BILINEAR)
        items = _run_rapidocr_detailed(np.array(small_im))
        lines = [it["text"] for it in items]
        readability_score = _score_upright_ocr_orientation(items)

        if angle == 0:
            ricoh_0deg_lines = lines
            score_0 = readability_score

        if readability_score > best_text_score:
            best_text_score = readability_score
            best_angle = angle
            best_text_img = rot_im
            best_text_lines = lines

        # Fast early-exit only on clear upright lock with expected card tokens (skipped when force_all_angles=True)
        if not force_all_angles and readability_score >= early_exit_thresh and len(lines) >= 4 and _has_expected_card_tokens(lines):
            break

    tw, th = best_text_img.size
    hdr_crop = best_text_img.crop((int(tw * 0.02), int(th * 0.02), int(tw * 0.98), int(th * 0.32)))
    hdr_np = np.array(hdr_crop)
    hdr_norm = _run_rapidocr_lines(hdr_np)
    hdr_inv = _run_rapidocr_lines(255 - hdr_np)

    tr_crop = best_text_img.crop((int(tw * 0.62), int(th * 0.02), int(tw * 0.98), int(th * 0.28)))
    tl_crop = best_text_img.crop((int(tw * 0.02), int(th * 0.02), int(tw * 0.38), int(th * 0.28)))
    tc_lines, tc_digits = _extract_top_center_cnum_roi_lines(best_text_img)
    corner_lines = _run_rapidocr_lines(np.array(tl_crop)) + _run_rapidocr_lines(np.array(tr_crop)) + tc_lines

    ftr_crop = best_text_img.crop((int(tw * 0.05), int(th * 0.76), int(tw * 0.95), int(th * 0.98)))
    ftr_lines = _run_rapidocr_lines(np.array(ftr_crop))

    # PIL `.rotate(angle)` is CCW; convert to CW degrees (`0, 90, 180, 270`)
    winning_cw = (360 - int(best_angle)) % 360

    # Return the truly upright back image (landscape when back is landscape, portrait when portrait!)
    return best_text_img, {
        "full_lines": hdr_norm + tc_lines + best_text_lines + ftr_lines,
        "back_single_pass_lines": list(best_text_lines),
        "header_norm": hdr_norm,
        "header_inv": hdr_inv,
        "corner_zoom": corner_lines,
        "top_center_cnum_lines": tc_lines,
        "top_center_cnum_digits": tc_digits,
        "ricoh_0deg": ricoh_0deg_lines,
        "back_rotation_angle": best_angle,
        "back_rotation_cw": winning_cw,
        "back_winning_pass_cw": winning_cw,
        "back_already_rotated": True,
        "back_score_0": score_0,
        "back_best_score": best_text_score,
        "back_is_landscape": bool(best_text_img.width > best_text_img.height),
    }


def normalize_card_orientation_for_id(
    img: Image.Image,
    side: str = "front",
    preferred_angle: Optional[int] = None,
    force_all_angles: bool = False,
) -> tuple[Image.Image, int, dict]:
    """
    Auto-normalizes card orientation (0° / 180° / 90° / 270°) before OCR and visual matching
    without distorting intentional landscape aspect ratios.
    """
    if str(side or "front").strip().lower() == "back":
        oriented_img, bundle = extract_back_ocr_and_orient(
            img,
            preferred_angle=preferred_angle,
            force_all_angles=force_all_angles,
        )
        return oriented_img, int(bundle.get("back_rotation_angle", 0) or 0), bundle

    early_exit_thresh = float(RUNTIME_CONFIG.get("front_ocr_early_exit_score", 70.0))

    def _eval_angle(ang: int) -> tuple[Image.Image, list[str], float, int, int]:
        rot_im = img if ang == 0 else img.rotate(ang, expand=True)
        w, h = rot_im.size
        sc = min(1.0, 950.0 / max(1, max(w, h)))
        sm = rot_im.resize((max(80, int(w * sc)), max(80, int(h * sc))), Image.Resampling.BILINEAR)
        items = _run_rapidocr_detailed(np.array(sm))
        lines = [it["text"] for it in items]
        ocr_sc = _score_upright_ocr_orientation(items)
        horiz_cnt = sum(1 for it in items if it["bw"] >= it["bh"] * 1.15 and len(it["text"]) >= 3)
        vert_cnt = sum(1 for it in items if it["bh"] >= it["bw"] * 1.15 and len(it["text"]) >= 3)
        return rot_im, lines, ocr_sc, horiz_cnt, vert_cnt

    im_0, lines_0, score_0, horiz_0, vert_0 = _eval_angle(0)
    best_angle = 0
    best_img = im_0
    best_lines = lines_0
    best_score = score_0

    need_rot_check = (
        force_all_angles
        or score_0 < early_exit_thresh
        or len(lines_0) < 2
        or not _has_expected_card_tokens(lines_0)
        or (vert_0 >= 2 and vert_0 > horiz_0)
    )
    if need_rot_check:
        cand_angles = [180, 90, 270]
        if preferred_angle in (90, 180, 270):
            cand_angles = [int(preferred_angle)] + [a for a in cand_angles if a != int(preferred_angle)]
        for idx_a, ang in enumerate(cand_angles):
            rot_im, lines_r, sc_r, _, _ = _eval_angle(ang)
            if sc_r > best_score:
                best_score = sc_r
                best_angle = ang
                best_img = rot_im
                best_lines = lines_r
            if not force_all_angles and ang == 180 and sc_r >= early_exit_thresh and len(lines_r) >= 2 and _has_expected_card_tokens(lines_r):
                break

    if best_angle != 0 and not (best_score >= score_0 + 10.0 or (score_0 <= 0.0 and best_score > 0.0)):
        best_angle = 0
        best_img = im_0
        best_lines = lines_0
        best_score = score_0

    return best_img, best_angle, {
        "lines": best_lines,
        "score_0": score_0,
        "best_score": best_score,
        "rotation_angle": best_angle,
    }


def _find_exact_front_reference_path(
    set_name: str,
    subset_name: str,
    card_number: str,
    template_catalog: dict,
    reviewed_by_card: dict,
    exclude_paths: Optional[set[str]] = None,
) -> Optional[Path]:
    """
    Locates an upright `_F.jpg` reference template for orientation alignment:
      1. Exact `(Set, Subset, Card #)` in `Reference_Library`
      2. Base `(Set, Base, Card #)` in `Reference_Library` (same layout/orientation for parallels!)
      3. Direct disk lookup via `resolve_template_reference_paths()`
      4. Other confirmed `_My_Collection` copies (strictly excluding `exclude_paths` so a card
         never compares against itself!)
    """
    if not set_name or not card_number or str(card_number) == "0":
        return None

    excl_norm: set[str] = set()
    for ep in (exclude_paths or set()):
        try:
            excl_norm.add(str(Path(ep).resolve()).lower())
        except Exception:
            excl_norm.add(str(ep).lower())

    def _is_allowed(p_obj: Path) -> bool:
        if not p_obj.exists():
            return False
        if not excl_norm:
            return True
        try:
            return str(p_obj.resolve()).lower() not in excl_norm
        except Exception:
            return str(p_obj).lower() not in excl_norm

    s_key = canonical_set_key(set_name)
    sub_canon = canonical_subset_key(subset_name or "Base", set_name)
    n_cn = norm(str(card_number).lstrip("#"))

    set_tmpls = template_catalog.get(s_key, {}) if isinstance(template_catalog, dict) else {}
    # 1. Exact subset in Reference_Library (prefix-tolerant for truncated `[Subset]` filenames)
    for t_sub, t_bkt in set_tmpls.items():
        if isinstance(t_bkt, dict) and _subset_tolerant_eq(t_sub, subset_name or "Base", set_name, sub_canon):
            c_list = (t_bkt.get("cards") or {}).get(n_cn, [])
            if c_list and c_list[0].get("front_path"):
                cand = Path(c_list[0]["front_path"])
                if _is_allowed(cand):
                    return cand

    # 2. Base card in Reference_Library (parallels share the exact same portrait/landscape orientation)
    if sub_canon != "BASE":
        for t_sub, t_bkt in set_tmpls.items():
            if isinstance(t_bkt, dict) and canonical_subset_key(t_sub, set_name) == "BASE":
                c_list = (t_bkt.get("cards") or {}).get(n_cn, [])
                if c_list and c_list[0].get("front_path"):
                    cand = Path(c_list[0]["front_path"])
                    if _is_allowed(cand):
                        return cand

    # 3. Direct disk lookup in Reference_Library (handles templates downloaded after cache build)
    try:
        tol_ref = resolve_reference_card_tolerant(
            set_name, subset_name or "Base", card_number, template_catalog=template_catalog
        )
        if tol_ref and tol_ref.get("front_path"):
            cand = Path(tol_ref["front_path"])
            if _is_allowed(cand):
                return cand
    except Exception:
        pass
    try:
        from Core.database import resolve_template_reference_paths
        disk_ref = resolve_template_reference_paths(set_name, subset_name or "Base", card_number)
        if disk_ref.get("front_abs"):
            cand = Path(disk_ref["front_abs"])
            if _is_allowed(cand):
                return cand
    except Exception:
        pass

    # 4. Other confirmed _My_Collection scans (excluding the card itself!)
    for r_item in (reviewed_by_card.get((s_key, n_cn), []) if isinstance(reviewed_by_card, dict) else []):
        if len(r_item) >= 4 and r_item[3]:
            cand = Path(r_item[3])
            if _is_allowed(cand):
                return cand
    return None


def _extract_central_artwork_22_78(
    card_img_or_arr: Image.Image | np.ndarray,
    holder_type: str = "auto",
    is_reference: bool = False,
) -> np.ndarray:
    """
    Extracts the inner `22%–78%` central artwork crop of a card (excluding outer toploader PVC
    plastic and colored parallel borders) for orientation-invariant `0°/90°/180°/270°` matching.
    """
    rgb = np.array(card_img_or_arr.convert("RGB")) if isinstance(card_img_or_arr, Image.Image) else np.asarray(card_img_or_arr)
    if rgb.ndim == 2:
        rgb = cv2.cvtColor(rgb, cv2.COLOR_GRAY2RGB)
    elif rgb.ndim == 3 and rgb.shape[2] == 4:
        rgb = rgb[:, :, :3]
    if rgb.size == 0:
        return rgb

    work = rgb
    if not is_reference:
        try:
            from Core.parallel_inference import locate_inner_card_in_toploader

            tl_res = locate_inner_card_in_toploader(work, holder_type=holder_type)
            if tl_res["is_toploader"]:
                work = tl_res["inner_crop_rgb"]
            else:
                from Core.neural_vision import strip_holder_glare_to_inner_card

                work, _ = strip_holder_glare_to_inner_card(work, holder_hint=holder_type)
        except Exception:
            pass

    h, w = work.shape[:2]
    y1 = max(0, int(round(h * 0.22)))
    y2 = min(h, max(y1 + 8, int(round(h * 0.78))))
    x1 = max(0, int(round(w * 0.22)))
    x2 = min(w, max(x1 + 8, int(round(w * 0.78))))
    return np.ascontiguousarray(work[y1:y2, x1:x2])


def _compute_inner_artwork_similarity_fixed_angle(scan_art_rgb: np.ndarray, ref_art_rgb: np.ndarray) -> float:
    """
    Computes fixed-angle similarity between two `22%–78%` central artwork crops WITHOUT
    auto-rotating sideways crops (so `0°`, `90°`, `180°`, and `270°` compete fairly!).
    """
    if scan_art_rgb.size == 0 or ref_art_rgb.size == 0:
        return 0.0

    s_land = scan_art_rgb.shape[1] > scan_art_rgb.shape[0] * 1.04
    r_land = ref_art_rgb.shape[1] > ref_art_rgb.shape[0] * 1.04
    s_port = scan_art_rgb.shape[0] > scan_art_rgb.shape[1] * 1.04
    r_port = ref_art_rgb.shape[0] > ref_art_rgb.shape[1] * 1.04
    aspect_mismatch = (s_land and r_port) or (s_port and r_land)

    target_wh = (224, 160) if r_land else (160, 224)
    s_rs = cv2.resize(scan_art_rgb, target_wh, interpolation=cv2.INTER_AREA)
    r_rs = cv2.resize(ref_art_rgb, target_wh, interpolation=cv2.INTER_AREA)

    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
    s_g = clahe.apply(cv2.cvtColor(s_rs, cv2.COLOR_RGB2GRAY)).astype(np.float32)
    r_g = clahe.apply(cv2.cvtColor(r_rs, cv2.COLOR_RGB2GRAY)).astype(np.float32)

    # 1. Zero-mean normalized cross-correlation on smoothed grayscale structure
    s_sm = cv2.GaussianBlur(cv2.resize(s_g, (64, 88), interpolation=cv2.INTER_AREA), (3, 3), 0)
    r_sm = cv2.GaussianBlur(cv2.resize(r_g, (64, 88), interpolation=cv2.INTER_AREA), (3, 3), 0)
    s_zm = s_sm - float(np.mean(s_sm))
    r_zm = r_sm - float(np.mean(r_sm))
    den_z = float(np.linalg.norm(s_zm) * np.linalg.norm(r_zm))
    zncc = float(np.clip(((float(np.sum(s_zm * r_zm)) / den_z) + 1.0) * 0.5, 0.0, 1.0)) if den_z > 1e-6 else 0.5

    # 2. Signed gradient field alignment (strongly separates 0° vs 180° & 90° vs 270°!)
    s_gx = cv2.Sobel(s_sm, cv2.CV_32F, 1, 0, ksize=3).flatten()
    s_gy = cv2.Sobel(s_sm, cv2.CV_32F, 0, 1, ksize=3).flatten()
    r_gx = cv2.Sobel(r_sm, cv2.CV_32F, 1, 0, ksize=3).flatten()
    r_gy = cv2.Sobel(r_sm, cv2.CV_32F, 0, 1, ksize=3).flatten()
    s_gvec = np.concatenate([s_gx, s_gy])
    r_gvec = np.concatenate([r_gx, r_gy])
    den_g = float(np.linalg.norm(s_gvec) * np.linalg.norm(r_gvec))
    grad_sim = float(np.clip(((float(np.dot(s_gvec, r_gvec)) / den_g) + 1.0) * 0.5, 0.0, 1.0)) if den_g > 1e-6 else 0.5

    # 3. Spatial CIELAB grid correlation
    s_lab = cv2.resize(cv2.cvtColor(s_rs, cv2.COLOR_RGB2LAB), (24, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    r_lab = cv2.resize(cv2.cvtColor(r_rs, cv2.COLOR_RGB2LAB), (24, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    wts = np.array([0.65, 1.25, 1.25], dtype=np.float32)
    s_lv = (s_lab * wts).flatten()
    r_lv = (r_lab * wts).flatten()
    s_lv -= float(np.mean(s_lv))
    r_lv -= float(np.mean(r_lv))
    den_l = float(np.linalg.norm(s_lv) * np.linalg.norm(r_lv))
    lab_sim = float(np.clip(((float(np.dot(s_lv, r_lv)) / den_l) + 1.0) * 0.5, 0.0, 1.0)) if den_l > 1e-6 else 0.5

    raw = 0.42 * zncc + 0.33 * grad_sim + 0.25 * lab_sim
    if aspect_mismatch:
        raw -= 0.18
    return round(float(np.clip(raw, 0.0, 1.0)), 4)


def align_front_orientation_by_inner_artwork(
    front_img: Image.Image | np.ndarray,
    ref_rgb_or_path: Image.Image | np.ndarray | Path | str,
    *,
    front_box_px: Optional[tuple[int, int, int, int]] = None,
    holder_type: str = "auto",
    min_margin_over_0: float = 0.05,
) -> dict[str, Any]:
    """
    Inner-Artwork Orientation Alignment (`0°/90°/180°/270°` CW):
    Compares the inner `22%–78%` central artwork crop (excluding toploader plastic and colored
    parallel borders) across `0°/90°/180°/270°` CW against the upright Set Library `_F` reference.
    Whenever `180°` (or `90°`/`270°`) beats `0°` by `>= 0.05` (even when full-card `sim < 0.76`),
    rotates `_F` upright!
    """
    if isinstance(front_img, Image.Image):
        f_pil = front_img
    else:
        f_pil = Image.fromarray(_coerce_id_crop_rgb(front_img))

    if isinstance(ref_rgb_or_path, (str, Path)):
        p_ref = Path(ref_rgb_or_path)
        if not p_ref.is_file():
            return {"best_cw": 0, "should_rotate": False, "scores_cw": {0: 0.0}, "margin_over_0": 0.0, "oriented_img": f_pil, "reason": "NoRef"}
        with Image.open(p_ref) as im_r:
            ref_rgb = np.array(im_r.convert("RGB"))
    elif isinstance(ref_rgb_or_path, Image.Image):
        ref_rgb = np.array(ref_rgb_or_path.convert("RGB"))
    else:
        ref_rgb = _coerce_id_crop_rgb(ref_rgb_or_path)

    fw, fh = f_pil.size
    if (
        isinstance(front_box_px, (tuple, list))
        and len(front_box_px) == 4
        and (int(front_box_px[2]) - int(front_box_px[0])) >= 40
        and (int(front_box_px[3]) - int(front_box_px[1])) >= 40
    ):
        bx1 = max(0, min(fw - 40, int(front_box_px[0])))
        by1 = max(0, min(fh - 40, int(front_box_px[1])))
        bx2 = max(bx1 + 40, min(fw, int(front_box_px[2])))
        by2 = max(by1 + 40, min(fh, int(front_box_px[3])))
        card_crop_pil = f_pil.crop((bx1, by1, bx2, by2))
    else:
        card_crop_pil = f_pil

    # Isolate inner card once before rotating so asymmetric holder padding cannot shift the 22%-78% center
    base_inner_art = _extract_central_artwork_22_78(card_crop_pil, holder_type=holder_type, is_reference=False)
    ref_inner_art = _extract_central_artwork_22_78(ref_rgb, holder_type="raw", is_reference=True)

    scores_cw: dict[int, float] = {}
    for cw_ang in (0, 90, 180, 270):
        if cw_ang == 0:
            rot_art = base_inner_art
        elif cw_ang == 90:
            rot_art = cv2.rotate(base_inner_art, cv2.ROTATE_90_CLOCKWISE)
        elif cw_ang == 180:
            rot_art = cv2.rotate(base_inner_art, cv2.ROTATE_180)
        else:
            rot_art = cv2.rotate(base_inner_art, cv2.ROTATE_90_COUNTERCLOCKWISE)
        scores_cw[cw_ang] = _compute_inner_artwork_similarity_fixed_angle(rot_art, ref_inner_art)

    sc_0 = scores_cw[0]
    best_non0_cw = max((90, 180, 270), key=lambda a: scores_cw[a])
    best_non0_sc = scores_cw[best_non0_cw]
    margin = round(best_non0_sc - sc_0, 4)

    if best_non0_sc >= sc_0 + float(min_margin_over_0):
        rot_out = rotate_image_cw(f_pil, best_non0_cw)
        reason = f"InnerArtworkAligned({best_non0_cw}deg_CW,{best_non0_sc:.3f}_vs_0deg={sc_0:.3f})"
        return {
            "best_cw": best_non0_cw,
            "should_rotate": True,
            "scores_cw": scores_cw,
            "best_score": best_non0_sc,
            "score_0": sc_0,
            "margin_over_0": margin,
            "oriented_img": rot_out,
            "reason": reason,
        }

    return {
        "best_cw": 0,
        "should_rotate": False,
        "scores_cw": scores_cw,
        "best_score": sc_0,
        "score_0": sc_0,
        "margin_over_0": margin,
        "oriented_img": f_pil,
        "reason": f"InnerArtworkAligned(0deg_CW,sim={sc_0:.3f})",
    }


def orient_front_card_image(
    front_img: Image.Image,
    back_rotation_angle: int = 0,
    set_name: str = "",
    subset_name: str = "Base",
    card_number: str = "",
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    exclude_paths: Optional[set[str]] = None,
    holder_type: str = "auto",
) -> tuple[Image.Image, int, str]:
    """
    Restores automatic upright orientation for Card Fronts (both horizontal/landscape cards
    and upside-down vertical scans):
      1. If an upright reference front image exists in `Reference_Library` (or another confirmed
         `_My_Collection` scan, excluding `exclude_paths`), aligns the `22%–78%` central artwork
         across `0°/90°/180°/270°` (rotating whenever `90°`/`180°`/`270°` beats `0°` by `>= 0.05`,
         even when full-card `sim < 0.76`).
      2. If no reference image exists yet, inspects Front OCR bounding-box geometry across
         0° / 90° / 270° / 180° to detect sideways horizontal cards and upside-down scans.
    Returns `(oriented_front_img, rotation_angle_applied_pil_ccw, reason)`.
    """
    # 1. Reference-Guided Inner-Artwork Orientation (`0°/90°/180°/270°`)
    ref_p = (
        _find_exact_front_reference_path(
            set_name,
            subset_name,
            card_number,
            template_catalog,
            reviewed_by_card,
            exclude_paths=exclude_paths,
        )
        if (template_catalog is not None and reviewed_by_card is not None)
        else None
    )
    if ref_p is not None and ref_p.exists():
        try:
            fb_box = detect_physical_card_box(front_img)
            art_res = align_front_orientation_by_inner_artwork(
                front_img,
                ref_p,
                front_box_px=fb_box,
                holder_type=holder_type,
                min_margin_over_0=0.05,
            )
            if art_res["should_rotate"]:
                cw_deg = int(art_res["best_cw"]) % 360
                # Convert CW rotation to PIL CCW angle (`rotate_card_image` / `front_img.rotate(ccw)`)
                pil_ccw = (360 - cw_deg) % 360
                return art_res["oriented_img"], pil_ccw, str(art_res["reason"])
            return front_img, 0, str(art_res["reason"])
        except Exception:
            pass

    # 2. Standalone OCR Geometry Fallback (When no reference template exists yet)
    try:
        fw, fh = front_img.size
        f_scale = min(1.0, 900.0 / max(fw, fh))
        small_0 = front_img.resize((max(80, int(fw * f_scale)), max(80, int(fh * f_scale))), Image.Resampling.BILINEAR)
        items_0 = _run_rapidocr_detailed(np.array(small_0))
        sc_0 = _score_upright_ocr_orientation(items_0)

        horiz_0 = sum(1 for it in items_0 if it["bw"] >= it["bh"] * 1.15 and len(it["text"]) >= 3)
        vert_0 = sum(1 for it in items_0 if it["bh"] >= it["bw"] * 1.15 and len(it["text"]) >= 3)

        # Horizontal card fed vertically (predominantly vertical text at 0°)
        if vert_0 >= 2 and vert_0 > horiz_0:
            best_ang = 0
            best_sc = sc_0
            for ang in (90, 270):
                rot_f = front_img.rotate(ang, expand=True)
                rw, rh = rot_f.size
                r_sc = min(1.0, 900.0 / max(rw, rh))
                s_rot = rot_f.resize((max(80, int(rw * r_sc)), max(80, int(rh * r_sc))), Image.Resampling.BILINEAR)
                sc_rot = _score_upright_ocr_orientation(_run_rapidocr_detailed(np.array(s_rot)))
                if sc_rot > best_sc + 18.0:
                    best_sc = sc_rot
                    best_ang = ang
            if best_ang in (90, 270):
                return front_img.rotate(best_ang, expand=True), best_ang, f"FrontOCR_Landscape({best_ang}deg)"

        # Check 180° flip when back was inverted, 0° has weak/low OCR confidence, or expected card tokens are missing
        lines_0_text = [it["text"] for it in items_0]
        if back_rotation_angle == 180 or horiz_0 == 0 or sc_0 < 45.0 or not _has_expected_card_tokens(lines_0_text):
            rot_180 = front_img.rotate(180, expand=True)
            s_180 = rot_180.resize((max(80, int(fw * f_scale)), max(80, int(fh * f_scale))), Image.Resampling.BILINEAR)
            sc_180 = _score_upright_ocr_orientation(_run_rapidocr_detailed(np.array(s_180)))
            req_gain = -5.0 if back_rotation_angle == 180 else 15.0
            if sc_180 >= sc_0 + req_gain:
                return rot_180, 180, "BackInvertedFlip(180deg)" if back_rotation_angle == 180 else "FrontOCR_Flip(180deg)"
            # If still weak after 0° and 180°, also test 90°/270°
            if sc_0 < 30.0 and sc_180 < 30.0:
                best_ang_s = 0
                best_sc_s = max(sc_0, sc_180)
                for ang in (90, 270):
                    rot_f = front_img.rotate(ang, expand=True)
                    rw, rh = rot_f.size
                    r_sc = min(1.0, 900.0 / max(rw, rh))
                    s_rot = rot_f.resize((max(80, int(rw * r_sc)), max(80, int(rh * r_sc))), Image.Resampling.BILINEAR)
                    sc_rot = _score_upright_ocr_orientation(_run_rapidocr_detailed(np.array(s_rot)))
                    if sc_rot > best_sc_s + 18.0:
                        best_sc_s = sc_rot
                        best_ang_s = ang
                if best_ang_s in (90, 270):
                    return front_img.rotate(best_ang_s, expand=True), best_ang_s, f"FrontOCR_Sideways({best_ang_s}deg)"
    except Exception:
        pass

    return front_img, 0, "Default(0deg)"


def _resolve_aspect_learned_cw(
    learned_batch_cw_deg: Optional[int | dict],
    crop_w: int,
    crop_h: int,
    *,
    is_fanfold: bool = False,
    expected_is_landscape: Optional[bool] = None,
) -> tuple[Optional[int], Optional[str]]:
    """
    Resolves batch-learned CW rotation keyed separately by `"portrait"` vs `"landscape"`
    so horizontal cards never inherit vertical learned rotations (and vice versa).
    Returns `(resolved_cw_or_none, aspect_key_used)`.
    """
    if learned_batch_cw_deg is None:
        return None, None

    if expected_is_landscape is True:
        aspect_key: Optional[str] = "landscape"
    elif expected_is_landscape is False:
        aspect_key = "portrait"
    elif not is_fanfold:
        aspect_key = "landscape" if crop_w > crop_h * 1.05 else "portrait"
    else:
        aspect_key = None

    def _rot_produces_landscape(cw_val: int) -> bool:
        if cw_val % 180 == 90:
            return crop_h > crop_w
        return crop_w > crop_h

    if isinstance(learned_batch_cw_deg, dict):
        if aspect_key is not None:
            raw_v = learned_batch_cw_deg.get(aspect_key)
            if isinstance(raw_v, dict):
                # Support nested count map `{"portrait": {90: 4}, "landscape": {180: 2}}`
                tot = sum(int(v) for v in raw_v.values() if isinstance(v, (int, float)))
                if tot >= 2:
                    top_a, top_c = max(raw_v.items(), key=lambda kv: kv[1])
                    if top_c >= 2 and (float(top_c) / float(tot)) >= 0.75:
                        raw_v = int(top_a)
                    else:
                        raw_v = None
                else:
                    raw_v = None
            if raw_v in (0, 90, 180, 270):
                cw_i = int(raw_v) % 360
                if (_rot_produces_landscape(cw_i)) == (aspect_key == "landscape"):
                    return cw_i, aspect_key
            return None, aspect_key
        # Raw fanfold back (aspect unknown before OCR): do not pre-commit if both exist; try portrait only if upright aspect is checked later
        p_val = learned_batch_cw_deg.get("portrait")
        l_val = learned_batch_cw_deg.get("landscape")
        if isinstance(p_val, dict):
            tot_p = sum(int(v) for v in p_val.values() if isinstance(v, (int, float)))
            p_val = max(p_val.items(), key=lambda kv: kv[1])[0] if tot_p >= 2 else None
        if isinstance(l_val, dict):
            tot_l = sum(int(v) for v in l_val.values() if isinstance(v, (int, float)))
            l_val = max(l_val.items(), key=lambda kv: kv[1])[0] if tot_l >= 2 else None
        if p_val in (0, 90, 180, 270) and l_val is None:
            return int(p_val) % 360, "portrait"
        if l_val in (0, 90, 180, 270) and p_val is None:
            return int(l_val) % 360, "landscape"
        return None, None

    if learned_batch_cw_deg in (0, 90, 180, 270):
        cw_i = int(learned_batch_cw_deg) % 360
        if aspect_key is not None:
            if _rot_produces_landscape(cw_i) != (aspect_key == "landscape"):
                # Reject cross-aspect inheritance (e.g. vertical 90° CW applied to a horizontal card)
                return None, aspect_key
        return cw_i, aspect_key
    return None, aspect_key


def orient_scan_back_upright(
    back_img: Image.Image,
    back_box_px: Optional[tuple[int, int, int, int]] = None,
    preferred_cw_deg: Optional[int] = None,
    force_all_angles: bool = False,
    learned_batch_cw_deg: Optional[int | dict] = None,
    learned_orientation_memory: Optional[dict] = None,
) -> tuple[Image.Image, int, str, dict]:
    """
    Deterministic clockwise upright orientation & OCR extractor for raw/deskewed card backs.
    Scores OCR strictly on the cropped physical card region (`back_box_px`) so holder margins,
    vinyl tabs, and PVC rails never pollute orientation scoring.
    When `learned_batch_cw_deg` is provided (from consistent earlier cards in the batch), tries
    that angle FIRST and fast-exits on strong upright readability (1 OCR pass instead of 4).
    Otherwise tests `0 deg CW` & `180 deg CW` first, falling back to `90/270 deg CW`.
    Returns `(upright_back_img, cw_deg_applied, orientation_reason, ocr_bundle)`.
    """
    early_exit_thresh = float(RUNTIME_CONFIG.get("back_ocr_early_exit_score", 110.0))
    bw_im, bh_im = back_img.size
    use_box = (
        isinstance(back_box_px, (tuple, list))
        and len(back_box_px) == 4
        and (int(back_box_px[2]) - int(back_box_px[0])) >= 40
        and (int(back_box_px[3]) - int(back_box_px[1])) >= 40
    )
    if use_box:
        bx1 = max(0, min(bw_im - 40, int(back_box_px[0])))
        by1 = max(0, min(bh_im - 40, int(back_box_px[1])))
        bx2 = max(bx1 + 40, min(bw_im, int(back_box_px[2])))
        by2 = max(by1 + 40, min(bh_im, int(back_box_px[3])))
        crop_base = back_img.crop((bx1, by1, bx2, by2))
        norm_box = (bx1, by1, bx2, by2)
    else:
        crop_base = back_img
        norm_box = (0, 0, bw_im, bh_im)

    learned_cw: Optional[int] = None
    learned_aspect_key: Optional[str] = None
    eff_learned_back_arg = (
        learned_batch_cw_deg
        if learned_batch_cw_deg is not None
        else (learned_orientation_memory.get("back", learned_orientation_memory) if isinstance(learned_orientation_memory, dict) else None)
    )
    if not force_all_angles and eff_learned_back_arg is not None:
        learned_cw, learned_aspect_key = _resolve_aspect_learned_cw(
            eff_learned_back_arg,
            crop_base.width,
            crop_base.height,
            is_fanfold=(bw_im > bh_im * 1.05),
        )
    if learned_cw is not None:
        opp_learned = (learned_cw + 180) % 360
        rem_angles = [a for a in (0, 180, 90, 270) if a not in (learned_cw, opp_learned)]
        angle_order = [learned_cw, opp_learned] + rem_angles
    else:
        # Always evaluate BOTH 0 deg CW and 180 deg CW explicitly (with use_cls=False when supported)
        # before fast-exiting away from 90/270 deg CW, so upside-down horizontal backs are never
        # short-circuited by an angle-agnostic 0 deg OCR score!
        vert_angles = [90, 270]
        if preferred_cw_deg == 270:
            vert_angles = [270, 90]
        angle_order = [0, 180] + vert_angles

    def _run_orient_ocr_detailed(arr_np: np.ndarray) -> list[dict]:
        try:
            return _run_rapidocr_detailed(arr_np, use_cls=False)
        except TypeError:
            return _run_rapidocr_detailed(arr_np)

    best_cw = 0
    best_crop = crop_base
    best_lines: list[str] = []
    best_score = -1e9
    score_by_cw: dict[int, float] = {}
    sideways_by_cw: dict[int, bool] = {}
    score_0: float = -50.0
    lines_0: list[str] = []
    fast_exited = False
    learned_fast_exited = False

    for cw_deg in angle_order:
        rot_crop = rotate_image_cw(crop_base, cw_deg)
        cw_r, ch_r = rot_crop.size
        sc = min(1.0, 1150.0 / float(max(1, max(cw_r, ch_r))))
        small_im = rot_crop.resize((max(80, int(cw_r * sc)), max(80, int(ch_r * sc))), Image.Resampling.BILINEAR)
        items = _run_orient_ocr_detailed(np.array(small_im))
        lines = [it["text"] for it in items]
        read_sc = _score_upright_ocr_orientation(items)
        horiz_cnt = sum(1 for it in items if it["bw"] >= it["bh"] * 1.15 and len(it["text"]) >= 3)
        vert_cnt = sum(1 for it in items if it["bh"] >= it["bw"] * 1.15 and len(it["text"]) >= 3)
        sideways_dom = (vert_cnt >= 2 and vert_cnt > horiz_cnt)

        score_by_cw[cw_deg] = read_sc
        sideways_by_cw[cw_deg] = sideways_dom

        if cw_deg == 0:
            score_0 = read_sc
            lines_0 = lines

        if read_sc > best_score:
            best_score = read_sc
            best_cw = cw_deg
            best_crop = rot_crop
            best_lines = lines

        # Fast-exit on batch-learned orientation when upright readability AND aspect match are decisively strong
        rot_is_landscape = cw_r > ch_r
        aspect_matches_learned = (
            learned_aspect_key is None
            or (learned_aspect_key == "landscape" and rot_is_landscape)
            or (learned_aspect_key == "portrait" and not rot_is_landscape)
        )
        if (
            learned_cw is not None
            and cw_deg == learned_cw
            and aspect_matches_learned
            and not sideways_dom
            and horiz_cnt >= 2
            and read_sc >= early_exit_thresh
            and len(lines) >= 4
            and _has_expected_card_tokens(lines)
        ):
            learned_fast_exited = True
            break

        # Fast-exit away from remaining angles once both learned & opposite (or 0 & 180) are scored
        if not force_all_angles and (
            (learned_cw is None and cw_deg == 180)
            or (learned_cw is not None and cw_deg == (learned_cw + 180) % 360)
        ):
            opp_cw = (best_cw + 180) % 360
            opp_sc = score_by_cw.get(opp_cw, -50.0)
            if (
                not sideways_by_cw.get(best_cw, False)
                and best_score >= early_exit_thresh
                and best_score >= opp_sc + 20.0
                and len(best_lines) >= 4
                and _has_expected_card_tokens(best_lines)
            ):
                if best_cw == 0:
                    fast_exited = True
                break

    # If standard downscaled OCR could not read dark/foil header text at any angle (`best_score <= 5.0`),
    # probe inverted CLAHE + Top-Center ROI across all 4 CW angles so rotated dark-banner backs rotate upright!
    if best_score <= 5.0:
        for cw_inv in (0, 180, 90, 270):
            rot_inv_c = rotate_image_cw(crop_base, cw_inv)
            rw_i, rh_i = rot_inv_c.size
            sc_i = min(1.0, 950.0 / float(max(1, max(rw_i, rh_i))))
            sm_i = np.array(rot_inv_c.resize((max(80, int(rw_i * sc_i)), max(80, int(rh_i * sc_i))), Image.Resampling.BILINEAR))
            inv_items = _run_orient_ocr_detailed(255 - sm_i)
            inv_sc = _score_upright_ocr_orientation(inv_items)
            _, tc_d = _extract_top_center_cnum_roi_lines(rot_inv_c)
            if tc_d:
                inv_sc += 18.0
            if inv_sc > best_score + 8.0 and inv_sc > 8.0:
                best_score = inv_sc
                best_cw = cw_inv
                best_crop = rot_inv_c
                best_lines = [it["text"] for it in inv_items]
                score_by_cw[cw_inv] = inv_sc

    # Require positive gain over 0 deg before rotating away from 0 deg (only when 0 deg was scored)
    if 0 in score_by_cw and best_cw != 0 and best_score <= score_0:
        best_cw = 0
        best_crop = crop_base
        best_lines = lines_0
        best_score = score_0

    upright_img = rotate_image_cw(back_img, best_cw)
    upright_box = rotate_box_cw(norm_box, best_cw, bw_im, bh_im)
    ux1, uy1, ux2, uy2 = upright_box
    upright_card_crop = upright_img.crop((ux1, uy1, max(ux1 + 1, ux2), max(uy1 + 1, uy2)))

    tw, th = upright_card_crop.size
    hdr_crop = upright_card_crop.crop((int(tw * 0.02), int(th * 0.02), max(int(tw * 0.02) + 1, int(tw * 0.98)), max(int(th * 0.02) + 1, int(th * 0.32))))
    hdr_np = np.array(hdr_crop)
    hdr_norm = _run_rapidocr_lines(hdr_np)
    hdr_inv = _run_rapidocr_lines(255 - hdr_np)

    tr_crop = upright_card_crop.crop((int(tw * 0.62), int(th * 0.02), max(int(tw * 0.62) + 1, int(tw * 0.98)), max(int(th * 0.02) + 1, int(th * 0.28))))
    tl_crop = upright_card_crop.crop((int(tw * 0.02), int(th * 0.02), max(int(tw * 0.02) + 1, int(tw * 0.38)), max(int(th * 0.02) + 1, int(th * 0.28))))
    tc_lines, tc_digits = _extract_top_center_cnum_roi_lines(upright_card_crop)
    corner_lines = _run_rapidocr_lines(np.array(tl_crop)) + _run_rapidocr_lines(np.array(tr_crop)) + tc_lines

    ftr_crop = upright_card_crop.crop((int(tw * 0.05), int(th * 0.76), max(int(tw * 0.05) + 1, int(tw * 0.95)), max(int(th * 0.76) + 1, int(th * 0.98))))
    ftr_lines = _run_rapidocr_lines(np.array(ftr_crop))

    if learned_fast_exited:
        reason = f"BatchLearnedBackOCR({best_cw}deg_CW,score={best_score:.1f})"
    elif fast_exited:
        reason = f"FastExit0deg(score={best_score:.1f})"
    elif best_cw == 0:
        reason = f"BackOCR_0deg(score={best_score:.1f})"
    else:
        reason = f"BackOCR_Fallback({best_cw}deg_CW,score={best_score:.1f})"

    ocr_bundle = {
        "full_lines": hdr_norm + tc_lines + best_lines + ftr_lines,
        "back_single_pass_lines": list(best_lines),
        "header_norm": hdr_norm,
        "header_inv": hdr_inv,
        "corner_zoom": corner_lines,
        "top_center_cnum_lines": tc_lines,
        "top_center_cnum_digits": tc_digits,
        "ricoh_0deg": lines_0,
        "back_rotation_angle": best_cw,
        "back_rotation_cw": best_cw,
        "back_winning_pass_cw": best_cw,
        "back_already_rotated": True,
        "back_score_0": score_0,
        "back_best_score": best_score,
        "back_is_landscape": bool(tw > th),
        "back_aspect": "landscape" if tw > th else "portrait",
        "orientation_reason": reason,
    }
    return upright_img, best_cw, reason, ocr_bundle


def orient_scan_front_upright(
    front_img: Image.Image,
    front_box_px: Optional[tuple[int, int, int, int]] = None,
    holder_type: str = "penny_sleeve",
    scan_feed: str = "fanfold_0deg",
    back_rotation_cw: int = 0,
    set_name: str = "",
    subset_name: str = "Base",
    card_number: str = "",
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    exclude_paths: Optional[set[str]] = None,
    learned_batch_cw_deg: Optional[int | dict] = None,
    back_is_landscape: Optional[bool] = None,
    learned_orientation_memory: Optional[dict] = None,
) -> tuple[Image.Image, int, str]:
    """
    Deterministic clockwise upright orientation for raw/deskewed card fronts.
    Scores OCR & template similarity strictly on the cropped physical card region (`front_box_px`)
    so holder margins/tabs never interfere:
      1. Reference-guided if `(set_name, subset_name, card_number)` resolves a `_F` template.
      2. On `fanfold_0deg` (`raw_w > raw_h` and `holder_type != "flatbed"`), scores `90 deg CW`
         (vertical card) & `180 deg CW` (horizontal card) first, then `(0, 270)` fallback,
         defaulting to `90 deg CW` for textless graphic cards.
      3. On flatbed/portrait scans, scores `(0, 180)` first then `(90, 270)` fallback.
    Returns `(upright_front_img, cw_deg_applied, orientation_reason)`.
    """
    fw_im, fh_im = front_img.size
    use_box = (
        isinstance(front_box_px, (tuple, list))
        and len(front_box_px) == 4
        and (int(front_box_px[2]) - int(front_box_px[0])) >= 40
        and (int(front_box_px[3]) - int(front_box_px[1])) >= 40
    )
    if use_box:
        fx1 = max(0, min(fw_im - 40, int(front_box_px[0])))
        fy1 = max(0, min(fh_im - 40, int(front_box_px[1])))
        fx2 = max(fx1 + 40, min(fw_im, int(front_box_px[2])))
        fy2 = max(fy1 + 40, min(fh_im, int(front_box_px[3])))
        crop_base = front_img.crop((fx1, fy1, fx2, fy2))
    else:
        crop_base = front_img

    h_type = str(holder_type or "penny_sleeve").strip().lower()
    s_feed = str(scan_feed or "").strip().lower()
    is_portrait_feed = (
        s_feed in ("legacy_portrait_pdf", "legacy_portrait")
        or (fh_im > fw_im)
    )
    is_fanfold = (
        (not is_portrait_feed)
        and h_type != "flatbed"
        and s_feed != "flatbed"
        and (s_feed in ("fanfold_0deg", "legacy_landscape_pdf") or fw_im > fh_im)
    )

    # 1. Reference-Guided Front Orientation (using exact CW rotation on holder-free card crop)
    ref_p = (
        _find_exact_front_reference_path(
            set_name,
            subset_name,
            card_number,
            template_catalog,
            reviewed_by_card,
            exclude_paths=exclude_paths,
        )
        if (set_name and card_number and template_catalog is not None and reviewed_by_card is not None)
        else None
    )
    if ref_p is not None and ref_p.exists():
        try:
            art_res = align_front_orientation_by_inner_artwork(
                front_img,
                ref_p,
                front_box_px=front_box_px,
                holder_type=h_type,
                min_margin_over_0=0.05,
            )
            best_cw = int(art_res["best_cw"]) % 360
            return rotate_image_cw(front_img, best_cw), best_cw, str(art_res["reason"])
        except Exception:
            pass

    # 2. Deterministic Cropped-Card OCR Orientation (memoized per angle so no angle is ever OCR'd twice)
    _front_eval_cache: dict[int, tuple[float, list[str], int, int]] = {}

    def _eval_front_cw(cw_ang: int) -> tuple[float, list[str], int, int]:
        cw_norm = int(cw_ang) % 360
        if cw_norm in _front_eval_cache:
            return _front_eval_cache[cw_norm]
        rot_c = rotate_image_cw(crop_base, cw_norm)
        rw, rh = rot_c.size
        sc = min(1.0, 950.0 / float(max(1, max(rw, rh))))
        sm = rot_c.resize((max(80, int(rw * sc)), max(80, int(rh * sc))), Image.Resampling.BILINEAR)
        items = _run_rapidocr_detailed(np.array(sm))
        lines = [it["text"] for it in items]
        ocr_sc = _score_upright_ocr_orientation(items)
        h_cnt = sum(1 for it in items if it["bw"] >= it["bh"] * 1.15 and len(it["text"]) >= 3)
        v_cnt = sum(1 for it in items if it["bh"] >= it["bw"] * 1.15 and len(it["text"]) >= 3)
        res_t = (ocr_sc, lines, h_cnt, v_cnt)
        _front_eval_cache[cw_norm] = res_t
        return res_t

    try:
        # Batch-learned orientation fast-path keyed strictly by portrait vs. landscape aspect
        # so horizontal cards NEVER inherit vertical learned rotations.
        eff_learned_front_arg = (
            learned_batch_cw_deg
            if learned_batch_cw_deg is not None
            else (learned_orientation_memory.get("front", learned_orientation_memory) if isinstance(learned_orientation_memory, dict) else None)
        )
        learned_f_cw, learned_f_aspect = _resolve_aspect_learned_cw(
            eff_learned_front_arg,
            crop_base.width,
            crop_base.height,
            is_fanfold=is_fanfold,
            expected_is_landscape=back_is_landscape,
        )
        if learned_f_cw is not None:
            rot_f_is_landscape = (crop_base.height > crop_base.width) if (learned_f_cw % 180 == 90) else (crop_base.width > crop_base.height)
            aspect_ok = (
                learned_f_aspect is None
                or (learned_f_aspect == "landscape" and rot_f_is_landscape)
                or (learned_f_aspect == "portrait" and not rot_f_is_landscape)
            )
            if aspect_ok:
                l_sc, l_lines, l_h, l_v = _eval_front_cw(learned_f_cw)
                l_sideways = (l_v >= 2 and l_v > l_h) or (l_v >= 1 and l_h == 0)
                if (
                    not l_sideways
                    and l_sc >= 24.0
                    and l_h >= 1
                    and (len(l_lines) >= 2 or _has_expected_card_tokens(l_lines))
                ):
                    return rotate_image_cw(front_img, learned_f_cw), learned_f_cw, f"BatchLearnedFrontOCR({learned_f_cw}deg_CW)"

        if is_fanfold:
            # Primary fanfold angles: 90 deg CW (vertical card) & 180 deg CW (horizontal card)
            sc_90, lines_90, h_90, v_90 = _eval_front_cw(90)
            sc_180, lines_180, h_180, v_180 = _eval_front_cw(180)
            primary_scores = {90: sc_90, 180: sc_180}
            best_prim_cw = 180 if (sc_180 > sc_90 + 12.0 and h_180 >= 1) else 90
            best_prim_sc = primary_scores[best_prim_cw]
            best_prim_sideways = (v_180 >= 2 and v_180 > h_180) if best_prim_cw == 180 else (v_90 >= 2 and v_90 > h_90)
            best_prim_lines = lines_180 if best_prim_cw == 180 else lines_90

            strong_prim = (
                best_prim_sc >= 45.0
                and not best_prim_sideways
                and (len(best_prim_lines) >= 2 or _has_expected_card_tokens(best_prim_lines))
            )
            if strong_prim:
                return rotate_image_cw(front_img, best_prim_cw), best_prim_cw, f"FanfoldFrontOCR({best_prim_cw}deg_CW)"

            # Fallback pair: (0, 270) CW
            sc_0, _, _, _ = _eval_front_cw(0)
            sc_270, _, _, _ = _eval_front_cw(270)
            fb_best_cw = 270 if sc_270 >= sc_0 else 0
            fb_best_sc = max(sc_0, sc_270)

            if fb_best_sc > max(sc_90, sc_180) + 15.0 and fb_best_sc >= 20.0:
                return rotate_image_cw(front_img, fb_best_cw), fb_best_cw, f"FanfoldFrontOCR_Fallback({fb_best_cw}deg_CW)"
            if max(sc_90, sc_180, sc_0, sc_270) <= 0.0:
                # Textless graphic card on 0-deg fanfold defaults to 90 deg CW (vertical upright)
                return rotate_image_cw(front_img, 90), 90, "FanfoldFrontDefault(90deg_CW)"
            chosen_cw = 180 if (sc_180 > sc_90 + 10.0) else 90
            return rotate_image_cw(front_img, chosen_cw), chosen_cw, f"FanfoldFrontOCR({chosen_cw}deg_CW)"

        # Flatbed / legacy portrait: evaluate 0 deg first, then 180 deg, then (90, 270) fallback only when sideways
        sc_0, lines_0, h_0, v_0 = _eval_front_cw(0)
        sc_180, lines_180, h_180, v_180 = _eval_front_cw(180)
        req_180 = -5.0 if back_rotation_cw == 180 else 15.0
        best_cw = 180 if (sc_180 >= sc_0 + req_180 and (sc_180 > 0.0 or back_rotation_cw == 180)) else 0
        best_sc = sc_180 if best_cw == 180 else sc_0
        sideways_0 = (v_0 >= 2 and v_0 > h_0)

        need_sideways_check = (
            sideways_0
            or (
                (sc_0 <= 5.0 and sc_180 <= 5.0)
                if s_feed in ("legacy_portrait_pdf", "legacy_portrait")
                else (sc_0 < 35.0 and sc_180 < 35.0)
            )
        )
        if need_sideways_check:
            sc_90, _, h_90, v_90 = _eval_front_cw(90)
            sc_270, _, h_270, v_270 = _eval_front_cw(270)
            side_cw = 90 if sc_90 >= sc_270 else 270
            side_sc = max(sc_90, sc_270)
            side_h = h_90 if side_cw == 90 else h_270
            min_side_sc = 45.0 if (s_feed in ("legacy_portrait_pdf", "legacy_portrait") and not sideways_0) else 0.0
            if side_sc > max(sc_0, sc_180) + 18.0 and side_sc > min_side_sc and (sideways_0 or side_h >= 1):
                return rotate_image_cw(front_img, side_cw), side_cw, f"FrontOCR_Sideways({side_cw}deg_CW)"

        if best_cw == 180:
            rsn = "BackInvertedFlip(180deg_CW)" if back_rotation_cw == 180 else "FrontOCR_Flip(180deg_CW)"
            return rotate_image_cw(front_img, 180), 180, rsn
        return front_img, 0, "FrontOCR_Default(0deg_CW)"
    except Exception:
        if is_fanfold:
            return rotate_image_cw(front_img, 90), 90, "FanfoldFrontDefault(90deg_CW)"
        return front_img, 0, "Default(0deg_CW)"


@dataclass
class PreprocessedCardPair:
    """Output of pre-rotation edge detection, sub-degree deskew, and CW upright orientation for a scanned card pair."""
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
    front_aspect: str = "portrait"
    back_aspect: str = "portrait"


def preprocess_raw_scan_pair_for_batch(
    front_img: Image.Image,
    back_img: Image.Image,
    holder_type: str = "penny_sleeve",
    scan_feed: Optional[str] = None,
    source_unit_type: str = "png_pair",
    source_files: Optional[list[str]] = None,
    sku: str = "",
    batch_name: str = "",
    active_root_df: Optional[pd.DataFrame] = None,
    clean_locked_set: str = "",
    clean_locked_subset: str = "",
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    last_back_angle: Optional[int] = None,
    learned_back_cw: Optional[int | dict] = None,
    learned_front_cw: Optional[int | dict] = None,
    learned_orientation_memory: Optional[dict] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    card_size: str = "auto",
    expected_format: Optional[str] = None,
) -> PreprocessedCardPair:
    """
    End-to-end pre-rotation geometry, deskew, and upright orientation pipeline for a raw card pair:
      1. Runs holder-aware `detect_physical_card_box` on raw Front & Back scans (masking pure-white
         canvas padding, semi-rigid left vinyl tab, toploader PVC rails, and applying 3-Edge Solver
         on weak `bottom` edge for `fanfold_0deg`).
      2. Estimates physical skew on the strong edges and deskews via `BORDER_REPLICATE`, refining
         `outer_card_rect` & `corners_px` to <= 1.5 px.
      3. Orients Back upright (0 deg CW fast-path) and Front upright (reference-guided or cropped
         OCR), transforming `batch_geometry` in exact lockstep via `rotate_side_geometry_cw`.
      4. Produces holder-free `front_id_crop_img` / `back_id_crop_img` strictly cropped to the
         upright card boxes and populates the Contract v1 `batch_geometry` schema.
    """
    h_type = str(holder_type or "penny_sleeve").strip().lower()
    if h_type not in ("penny_sleeve", "toploader", "semi_rigid", "flatbed"):
        h_type = "penny_sleeve"

    eff_scan_feed = str(scan_feed or "").strip().lower()
    is_pdf_unit = str(source_unit_type or "").strip().lower() == "pdf"
    if h_type == "flatbed" or eff_scan_feed == "flatbed":
        eff_scan_feed = "flatbed"
    elif is_pdf_unit:
        # Legacy 2-page single-card PDFs: auto-detect portrait vs landscape from extracted Front dimensions.
        # Never blindly force fanfold_0deg or weak_edge_hint="bottom" on legacy 2-page PDFs.
        if front_img.height > front_img.width:
            eff_scan_feed = "legacy_portrait_pdf"
        else:
            eff_scan_feed = "legacy_landscape_pdf"
    elif eff_scan_feed == "fanfold_0deg" and front_img.height > front_img.width:
        eff_scan_feed = "legacy_portrait"
    elif eff_scan_feed not in ("fanfold_0deg", "flatbed", "legacy_portrait", "legacy_portrait_pdf", "legacy_landscape_pdf"):
        if front_img.width > front_img.height:
            eff_scan_feed = "fanfold_0deg"
        else:
            eff_scan_feed = "legacy_portrait"

    raw_weak_hint: Optional[str] = (
        "bottom"
        if (eff_scan_feed == "fanfold_0deg" and h_type in ("penny_sleeve", "toploader", "semi_rigid"))
        else None
    )

    _cs_norm = str(card_size or "auto").strip().lower()
    _ef_norm = str(expected_format or "").strip().lower()
    if _ef_norm in ("standard", "mini", "oversized"):
        eff_expected_fmt: Optional[str] = _ef_norm
    elif _cs_norm in ("standard", "mini", "oversized"):
        eff_expected_fmt = _cs_norm
    else:
        eff_expected_fmt = None

    # 1. Pre-rotation holder-aware physical edge detection
    f_raw_box, f_raw_meta = detect_physical_card_box(
        front_img,
        return_meta=True,
        side="front",
        expected_format=eff_expected_fmt,
        holder_type=h_type,
        weak_edge_hint=raw_weak_hint,
    )
    b_raw_box, b_raw_meta = detect_physical_card_box(
        back_img,
        return_meta=True,
        side="back",
        expected_format=eff_expected_fmt,
        holder_type=h_type,
        weak_edge_hint=raw_weak_hint,
    )

    # 2. Stage 1 Orthogonal Angle Consensus -> Stage 2 Deskew-First -> Stage 3 Grid-Aligned Re-Snap
    f_skew = f_raw_meta.get("estimated_skew_deg")
    if f_skew is None:
        f_skew = estimate_card_skew_deg(front_img, f_raw_box, holder_type=h_type, weak_edge_hint=raw_weak_hint)
    b_skew = b_raw_meta.get("estimated_skew_deg")
    if b_skew is None:
        b_skew = estimate_card_skew_deg(back_img, b_raw_box, holder_type=h_type, weak_edge_hint=raw_weak_hint)

    f_deskewed_img, f_deskewed_box, f_side_geom = deskew_scan_and_refine_geometry(
        front_img,
        f_raw_box,
        f_skew,
        edge_meta=f_raw_meta,
        holder_type=h_type,
        weak_edge_hint=raw_weak_hint,
    )
    b_deskewed_img, b_deskewed_box, b_side_geom = deskew_scan_and_refine_geometry(
        back_img,
        b_raw_box,
        b_skew,
        edge_meta=b_raw_meta,
        holder_type=h_type,
        weak_edge_hint=raw_weak_hint,
    )

    # 3. Back upright orientation & OCR on holder-free card crop
    pref_back_cw = int(last_back_angle) % 360 if last_back_angle in (0, 90, 180, 270) else None
    eff_learned_back = (
        learned_back_cw
        if learned_back_cw is not None
        else (learned_orientation_memory.get("back") if isinstance(learned_orientation_memory, dict) else None)
    )
    b_upright_img, b_rot_cw, b_orient_reason, ocr_bundle = orient_scan_back_upright(
        b_deskewed_img,
        back_box_px=b_deskewed_box,
        preferred_cw_deg=pref_back_cw,
        learned_batch_cw_deg=eff_learned_back,
    )
    b_side_geom = rotate_side_geometry_cw(b_side_geom, b_rot_cw, b_deskewed_img.width, b_deskewed_img.height)
    b_side_geom["orientation_reason"] = b_orient_reason
    b_upright_box = tuple(int(v) for v in b_side_geom["outer_card_box_px"])
    b_is_landscape = bool(ocr_bundle.get("back_is_landscape", False))
    b_aspect_str = "landscape" if b_is_landscape else "portrait"

    # 4. Quick Pre-ID from Back OCR to enable reference-guided Front orientation
    pre_row = None
    pre_set = str(clean_locked_set or "").strip()
    pre_cnum = ""
    pre_sub = str(clean_locked_subset or "").strip() or "Base"
    if active_root_df is not None and not active_root_df.empty:
        try:
            pre_row, _, _ = match_card_identity(ocr_bundle, active_root_df)
            if pre_row is not None:
                pre_set = pre_set or str(pre_row["Set"]).strip()
                pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#")
                pre_sub = str(clean_locked_subset or "").strip() or (str(pre_row["Subset"]).strip() or "Base")
        except Exception:
            pre_row = None

    # 5. Front upright orientation on holder-free card crop
    eff_learned_front = (
        learned_front_cw
        if learned_front_cw is not None
        else (learned_orientation_memory.get("front") if isinstance(learned_orientation_memory, dict) else None)
    )
    # Only pass back_is_landscape hint when raw front/back share aspect (prevents horizontal backs on vertical fronts from mis-hinting if asymmetric, while protecting horizontal cards on fanfold/flatbed!)
    front_expected_landscape: Optional[bool] = None
    if eff_learned_front is not None and not isinstance(eff_learned_front, dict):
        # Single int passed: check if raw front matches portrait/landscape expectation
        raw_fc_w = max(1, int(f_deskewed_box[2]) - int(f_deskewed_box[0]))
        raw_fc_h = max(1, int(f_deskewed_box[3]) - int(f_deskewed_box[1]))
        if eff_scan_feed not in ("fanfold_0deg", "legacy_landscape_pdf"):
            front_expected_landscape = raw_fc_w > raw_fc_h * 1.05
        else:
            front_expected_landscape = b_is_landscape
    f_upright_img, f_rot_cw, f_orient_reason = orient_scan_front_upright(
        f_deskewed_img,
        front_box_px=f_deskewed_box,
        holder_type=h_type,
        scan_feed=eff_scan_feed,
        back_rotation_cw=b_rot_cw,
        set_name=pre_set,
        subset_name=pre_sub,
        card_number=pre_cnum,
        template_catalog=template_catalog,
        reviewed_by_card=reviewed_by_card,
        learned_batch_cw_deg=eff_learned_front,
        back_is_landscape=front_expected_landscape,
    )
    f_side_geom = rotate_side_geometry_cw(f_side_geom, f_rot_cw, f_deskewed_img.width, f_deskewed_img.height)
    f_side_geom["orientation_reason"] = f_orient_reason
    f_upright_box = tuple(int(v) for v in f_side_geom["outer_card_box_px"])
    f_up_w = max(1, f_upright_box[2] - f_upright_box[0])
    f_up_h = max(1, f_upright_box[3] - f_upright_box[1])
    f_aspect_str = "landscape" if f_up_w > f_up_h else "portrait"

    if isinstance(learned_orientation_memory, dict):
        b_mem = learned_orientation_memory.setdefault("back", {"portrait": {}, "landscape": {}})
        f_mem = learned_orientation_memory.setdefault("front", {"portrait": {}, "landscape": {}})
        if isinstance(b_mem.get(b_aspect_str), dict):
            b_mem[b_aspect_str][b_rot_cw] = int(b_mem[b_aspect_str].get(b_rot_cw, 0)) + 1
        if isinstance(f_mem.get(f_aspect_str), dict):
            f_mem[f_aspect_str][f_rot_cw] = int(f_mem[f_aspect_str].get(f_rot_cw, 0)) + 1

    # 6. Holder-free tight 0%-margin ID crops strictly inside upright `outer_card_rect`
    try:
        from Core.image_deskew import extract_tight_card_crop as _extract_tight_crop

        front_id_crop_img = _extract_tight_crop(
            f_upright_img,
            outer_card_rect=f_side_geom.get("outer_card_rect"),
            card_box_px=f_upright_box,
            card_size=eff_expected_fmt or "auto",
        )
        back_id_crop_img = _extract_tight_crop(
            b_upright_img,
            outer_card_rect=b_side_geom.get("outer_card_rect"),
            card_box_px=b_upright_box,
            card_size=eff_expected_fmt or "auto",
        )
    except Exception:
        fx1, fy1, fx2, fy2 = f_upright_box
        bx1, by1, bx2, by2 = b_upright_box
        front_id_crop_img = f_upright_img.crop((fx1, fy1, max(fx1 + 1, fx2), max(fy1 + 1, fy2)))
        back_id_crop_img = b_upright_img.crop((bx1, by1, max(bx1 + 1, bx2), max(by1 + 1, by2)))

    # 7. Populate Contract Section 1 batch_geometry payload
    src_files = [str(s) for s in (source_files or [])]
    f_side_geom["source_file"] = src_files[0] if len(src_files) >= 1 else ""
    b_side_geom["source_file"] = src_files[1] if len(src_files) >= 2 else (src_files[0] if len(src_files) == 1 else "")

    batch_geometry = {
        "schema_version": 1,
        "sku": str(sku or "").strip(),
        "batch_name": str(batch_name or "").strip(),
        "holder_type": h_type,
        "scan_feed": eff_scan_feed,
        "expected_format": eff_expected_fmt or "auto",
        "source_unit_type": str(source_unit_type or "png_pair"),
        "source_files": src_files,
        "front": f_side_geom,
        "back": b_side_geom,
    }

    if log_cb and (f_rot_cw != 0 or b_rot_cw != 0 or f_side_geom.get("deskew_applied") or b_side_geom.get("deskew_applied")):
        src_label = src_files[0] if src_files else (sku or "card")
        log_cb(
            f"    📐 [Preprocess {src_label}] holder={h_type} feed={eff_scan_feed} | "
            f"Front: skew={f_side_geom['skew_deg']}° rot={f_rot_cw}° CW ({f_orient_reason}) | "
            f"Back: skew={b_side_geom['skew_deg']}° rot={b_rot_cw}° CW ({b_orient_reason})"
        )

    return PreprocessedCardPair(
        front_upright_img=f_upright_img,
        back_upright_img=b_upright_img,
        front_box_px=f_upright_box,
        back_box_px=b_upright_box,
        front_id_crop_img=front_id_crop_img,
        back_id_crop_img=back_id_crop_img,
        ocr_bundle=ocr_bundle,
        batch_geometry=batch_geometry,
        pre_row=pre_row,
        pre_set=pre_set,
        pre_sub=pre_sub,
        pre_cnum=pre_cnum,
        front_rotation_cw=f_rot_cw,
        back_rotation_cw=b_rot_cw,
        front_aspect=f_aspect_str,
        back_aspect=b_aspect_str,
    )


_COMMON_PRINT_RUN_DENOMS = {
    1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20, 25, 30, 35, 40, 45, 49, 50, 55, 60, 65, 70, 75, 76, 80, 85, 90, 99,
    100, 125, 149, 150, 175, 199, 200, 225, 249, 250, 275, 299, 300, 350, 399, 400, 499, 500, 599, 600, 750, 799,
    800, 999, 1000, 1999, 2020, 2021, 2022, 2023, 2024, 2025, 2026, 2027,
}

_SERIAL_DENOM_PARALLEL_HINTS: dict[str, tuple[str, ...]] = {
    "2026": ("GOLD",),
    "2025": ("GOLD",),
    "2024": ("GOLD",),
    "999": ("PURPLE", "BLUE", "GREEN", "AQUA", "REFRACTOR"),
    "800": ("BLUE", "GREEN", "PURPLE", "FOIL"),
    "799": ("PURPLE", "GREEN", "BLUE"),
    "599": ("GREEN", "BLUE", "PURPLE"),
    "499": ("GREEN", "REFRACTOR", "FOIL"),
    "399": ("GREEN", "AQUA", "TEAL"),
    "299": ("ORANGE", "PURPLE", "AQUA", "SPECKLE"),
    "250": ("PURPLE", "AQUA", "PINK"),
    "199": ("AQUA", "BLUE", "FUCHSIA", "MAGENTA"),
    "175": ("TEAL", "AQUA", "PINK"),
    "150": ("BLUE", "BLUE FOIL", "TRUE BLUE"),
    "125": ("NEON GREEN", "AQUA", "WAVE"),
    "99": ("GREEN", "VINTAGE STOCK", "GREEN FOIL"),
    "76": ("INDEPENDENCE DAY",),
    "75": ("75 YEARS OF TOPPS", "ROSE GOLD", "BLACK", "YELLOW"),
    "50": ("GOLD", "GOLD FOIL", "MOTHER'S DAY", "MOTHERS DAY", "FATHER'S DAY", "FATHERS DAY", "PINK", "POWDER BLUE"),
    "25": ("ORANGE", "ORANGE FOIL", "MEMORIAL DAY", "CAMO", "BROOKLYN"),
    "15": ("PINK", "PURPLE", "BLACK"),
    "10": ("BLACK", "RED", "CLEAR", "ACETATE"),
    "5": ("RED", "RED FOIL"),
    "1": ("PLATINUM", "SUPERFRACTOR", "FOILFRACTOR", "FIRST CARD", "PRINTING PLATE"),
}


def _narrow_parallels_by_serial_print_run(
    set_name: str,
    card_number: str,
    valid_subsets: list[str],
    detected_serial_denom: Optional[str],
    print_run_map: Optional[dict] = None,
) -> list[str]:
    """
    When a stamped serial denominator (e.g. `2025`, `2026`, `76`, `50`, `25`, `1`) is detected,
    filters `valid_subsets` to parallels matching `Print_Run` (with Topps canonical print-run
    name fallback such as `2025`/`2026` -> `Gold` when `Print_Run` is blank in the checklist).
    """
    det_sn = format_print_run(detected_serial_denom or "")
    if not det_sn or not valid_subsets:
        return list(valid_subsets or [])

    pr_map = print_run_map or {}
    n_cnum = norm(str(card_number or "").lstrip("#"))
    raw_cnum = str(card_number or "").strip().lstrip("#")

    exact_pr_matches: list[str] = []
    for sub_c in valid_subsets:
        if canonical_subset_key(sub_c, set_name) == "BASE":
            continue
        exp_pr = (
            pr_map.get((set_name, sub_c, n_cnum))
            or pr_map.get((set_name, sub_c, raw_cnum))
            or ""
        )
        c_denom = _extract_subset_print_run_denom(sub_c, exp_pr)
        if c_denom and c_denom == det_sn:
            exact_pr_matches.append(sub_c)
    if exact_pr_matches:
        return exact_pr_matches

    hint_kws = _SERIAL_DENOM_PARALLEL_HINTS.get(det_sn, ())
    if hint_kws:
        kw_matches: list[str] = []
        for sub_c in valid_subsets:
            if canonical_subset_key(sub_c, set_name) == "BASE":
                continue
            sub_up = str(sub_c or "").strip().upper()
            # Avoid matching `Golden Mirror` when `/2025` or `/2026` `Gold` is stamped
            if det_sn in ("2024", "2025", "2026") and "GOLDEN MIRROR" in sub_up:
                continue
            if any(kw in sub_up for kw in hint_kws):
                kw_matches.append(sub_c)
        if kw_matches:
            # Prefer exact `"Gold"` for `/2025` & `/2026` if present alongside `"Gold Foil"`
            if det_sn in ("2024", "2025", "2026"):
                exact_gold = [s for s in kw_matches if s.strip().upper() in ("GOLD", "GOLD BORDER")]
                if exact_gold:
                    return exact_gold
            return kw_matches

    return [s for s in valid_subsets if canonical_subset_key(s, set_name) != "BASE"] or list(valid_subsets)


def _extract_subset_print_run_denom(subset_name: str, expected_pr: str = "") -> str:
    """Extracts numeric print-run denominator from `expected_pr` or inline subset text (e.g. 'Green Foil /399')."""
    pr_clean = format_print_run(expected_pr)
    if pr_clean:
        return pr_clean
    s_up = str(subset_name or "").upper()
    m = re.search(r"#?\s*/\s*(\d{1,4})\b", s_up)
    if m:
        return format_print_run(m.group(1))
    return ""


def _parse_serial_denominator_from_lines(lines: list[str]) -> Optional[str]:
    joined = " ".join(str(x or "") for x in (lines or []))
    if not joined:
        return None
    # Strip explicit full dates like 04/12/2026 or 11/18/99 so birthdates/stat dates are never mistaken for SNs
    cleaned = re.sub(r"\b\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{2,4}\b", " ", joined)
    for m in re.finditer(r"\b(\d{1,4})\s*/\s*(\d{1,4})\b", cleaned):
        raw_num, raw_den = m.group(1), m.group(2)
        num, den = int(raw_num), int(raw_den)
        if not (1 <= num <= den <= 2050):
            continue
        ctx_around = cleaned[max(0, m.start() - 22) : min(len(cleaned), m.end() + 22)].upper()
        # Reject dates, heights (e.g. 6/2), and batting/pitching stat lines in context
        if any(
            k in ctx_around
            for k in (
                "BORN", "DATE", "DOB", "HT", "HEIGHT", "FT", "WT", "WEIGHT",
                "BATTING", "AT THE PLATE", "H/AB", "AVG", "RBI", "HR", "SB", "BB", "SO", "IP", "ER", "W-L",
                "CLUB", "SEASON", "STEAL", "HOMER", "GAME",
            )
        ):
            continue
        # Reject heights like 5/10, 5/11, 6/0..6/9, 7/0..7/3 unless zero-padded (e.g. 006/010)
        if num in (5, 6, 7) and 0 <= den <= 11 and len(raw_num) == 1 and not raw_den.startswith("0"):
            continue
        # Reject baseball milestone ratios like 20/20, 30/30, 40/40, 50/50 unless zero-padded or 1/1
        if num == den and den in (10, 15, 20, 25, 30, 40, 50) and not raw_num.startswith("0"):
            continue
        # Reject month/day pairs (e.g. 3/11, 03/11, 5/14) regardless of zero-padding unless denominator is a known hobby print run
        if 1 <= num <= 12 and 1 <= den <= 31 and den not in (1, 5, 10, 15, 25):
            continue
        # Allow Gold year-numbered stamps (e.g. 0412/2026, 42/2025, 1845/2026) while rejecting 4/2026 month/year fragments
        if den in (2020, 2021, 2022, 2023, 2024, 2025, 2026, 2027):
            if len(raw_num) >= 3 or raw_num.startswith("0") or num >= 13:
                return str(den)
            continue
        if den in _COMMON_PRINT_RUN_DENOMS or (den >= 32 and len(raw_num) == len(raw_den) and raw_num.startswith("0")):
            return str(den)
    return None


def extract_stamped_serial_print_run(
    front_img: Image.Image,
    back_ocr_lines: list[str],
    front_ocr_lines: Optional[list[str]] = None,
    scan_front_for_stamp: bool = False,
) -> Optional[str]:
    """
    Detects foil-stamped serial numbers (e.g. 0412/2026, 017/099, 12/50, 1/1) from Back OCR,
    any already-extracted Front OCR, and (when `scan_front_for_stamp=True` on serial-numbered parallel
    candidates) targeted Front top/bottom foil-stamp zones.
    """
    back_hit = _parse_serial_denominator_from_lines(back_ocr_lines or [])
    if back_hit:
        return back_hit
    if front_ocr_lines:
        f_hit = _parse_serial_denominator_from_lines(front_ocr_lines)
        if f_hit:
            return f_hit
    if scan_front_for_stamp and front_img is not None:
        try:
            fw, fh = front_img.size
            scale = min(1.0, 1100.0 / max(fw, fh))
            f_sm = front_img.resize((max(80, int(fw * scale)), max(80, int(fh * scale))), Image.Resampling.BILINEAR)
            f_np = np.array(f_sm)
            sh, sw = f_np.shape[:2]
            stamp_lines = []
            for band in (f_np[: int(sh * 0.25), :], f_np[int(sh * 0.72) :, :]):
                if band.size == 0:
                    continue
                stamp_lines.extend(_run_rapidocr_lines(band))
                stamp_lines.extend(_run_rapidocr_lines(255 - band))
            return _parse_serial_denominator_from_lines(stamp_lines)
        except Exception:
            pass
    return None


# ==============================================================================
# AUTO-LEARNING CMP FOOTER CODE REGISTRY (`<LIVE_BASE_DIR>/Cache/Checklists/cmp_code_index.json`)
# ==============================================================================
from Core.cmp_indexer import (
    auto_harvest_cmp_from_back_path,
    extract_cmp_code_from_text as _cmp_extract_code_from_text,
    get_cmp_index_path as _get_cmp_index_path,
    load_cmp_code_index as _cmp_load_index,
    lookup_cmp_code as _cmp_lookup_code,
    record_cmp_code_observation as _cmp_record_observation,
)


def _extract_cmp_code_from_blob(full_blob: Any) -> str:
    return _cmp_extract_code_from_text(full_blob)


def _extract_cmp_code_from_ocr_bundle(ocr_bundle: Optional[dict], fallback_blob: str = "") -> str:
    if isinstance(ocr_bundle, dict):
        raw_lines = list(ocr_bundle.get("full_lines") or []) + list(ocr_bundle.get("ricoh_0deg") or [])
        # Scan bottom/footer lines in reverse order first since Topps legal/CMP strip sits at bottom
        hit_rev = _cmp_extract_code_from_text(list(reversed(raw_lines)))
        if hit_rev:
            return hit_rev
    return _cmp_extract_code_from_text(fallback_blob)


def _load_learned_cmp_map() -> dict[str, dict[str, Any]]:
    return _cmp_load_index()


def _record_learned_cmp_code(
    cmp_code: str,
    set_name: str,
    subset_name: str,
    confidence: float = 0.92,
    source: str = "confirmed_scan",
    back_tokens: Optional[list[str]] = None,
) -> None:
    _cmp_record_observation(
        cmp_code=cmp_code,
        set_name=set_name,
        subset_name=subset_name,
        confidence=confidence,
        source=source,
        back_tokens=back_tokens,
    )


def is_base_family_root(subset_name: str, set_name: str = "") -> bool:
    s = str(subset_name or "Base").strip().upper()
    return s in ("", "BASE", "BASE SET") or s.startswith("BASE ")


# ==============================================================================
# SPORT-FIRST FILTERING, RECENCY CASCADE, BATCH PRIORS & POISON-PILL SANITIZATION
# ==============================================================================
_CANON_SPORT_MAP: dict[str, str] = {
    "baseball": "Baseball",
    "basketball": "Basketball",
    "football": "Football",
    "hockey": "Hockey",
    "racing": "Racing",
    "f1": "Racing",
    "formula 1": "Racing",
    "formula1": "Racing",
    "soccer": "Soccer",
    "futbol": "Soccer",
}


def _canon_sport(sp: Optional[str]) -> Optional[str]:
    if not sp:
        return None
    s_low = str(sp).strip().lower()
    return _CANON_SPORT_MAP.get(s_low)


_SPORT_OCR_SIGNALS: dict[str, tuple[tuple[str, int], ...]] = {
    "Baseball": (
        ("MAJORLEAGUEBASEBALL", 5),
        ("TOPPSBASEBALL", 5),
        ("MLBPLAYERS", 5),
        ("MLBPA", 5),
        ("MLBP", 3),
        ("BASEBALL", 3),
        ("MLB", 4),
        ("BATTINGRECORD", 3),
        ("PITCHINGRECORD", 3),
        ("ALLSTARROOKIE", 2),
        ("YANKEES", 2), ("RED SOX", 2), ("REDSOX", 2), ("DODGERS", 2), ("CUBS", 2),
        ("BRAVES", 2), ("PHILLIES", 2), ("ASTROS", 2), ("METS", 2), ("PADRES", 2),
        ("ORIOLES", 2), ("MARINERS", 2), ("TWINS", 2), ("GUARDIANS", 2), ("BREWERS", 2),
        ("ATHLETICS", 2), ("ANGELS", 2), ("MARLINS", 2), ("NATIONALS", 2), ("REDS", 2),
        ("PIRATES", 2), ("ROCKIES", 2), ("RAYS", 2), ("ROYALS", 2), ("TIGERS", 2),
        ("WHITESOX", 2), ("BLUEJAYS", 2), ("DIAMONDBACKS", 2),
    ),
    "Basketball": (
        ("NBAPROPERTIES", 5),
        ("NATIONALBASKETBALL", 5),
        ("BASKETBALL", 4),
        ("NBPA", 5),
        ("NBAPA", 5),
        ("NBA", 4),
        ("WNBA", 4),
        ("WNBPA", 4),
        ("LAKERS", 2), ("CELTICS", 2), ("WARRIORS", 2), ("KNICKS", 2), ("BULLS", 2),
        ("SPURS", 2), ("MAVERICKS", 2), ("BUCKS", 2), ("NUGGETS", 2), ("SUNS", 2),
        ("SIXERS", 2), ("76ERS", 2), ("TIMBERWOLVES", 2), ("CAVALIERS", 2), ("THUNDER", 2),
        ("CLIPPERS", 2), ("BLAZERS", 2), ("PISTONS", 2), ("PACERS", 2), ("HORNETS", 2),
        ("MAGIC", 2), ("HAWKS", 2), ("WIZARDS", 2), ("GRIZZLIES", 2), ("PELICANS", 2),
        ("RAPTORS", 2), ("HEAT", 2), ("JAZZ", 2), ("NETS", 2), ("ROCKETS", 2),
    ),
    "Football": (
        ("NFLPLAYERS", 5),
        ("NFLPROPERTIES", 5),
        ("NFLPA", 5),
        ("FOOTBALL", 4),
        ("NFL", 4),
        ("TOUCHDOWNS", 2),
        ("QUARTERBACK", 2),
        ("CHIEFS", 2), ("EAGLES", 2), ("COWBOYS", 2), ("PACKERS", 2), ("49ERS", 2),
        ("RAVENS", 2), ("BILLS", 2), ("BENGALS", 2), ("LIONS", 2), ("STEELERS", 2),
        ("SEAHAWKS", 2), ("PATRIOTS", 2), ("DOLPHINS", 2), ("VIKINGS", 2), ("BRONCOS", 2),
    ),
    "Hockey": (
        ("NHLPA", 5),
        ("NATIONALHOCKEYLEAGUE", 5),
        ("HOCKEY", 4),
        ("NHL", 4),
        ("POWERPLAY", 2),
        ("STANLEYCUP", 3),
        ("BRUINS", 2), ("MAPLELEAFS", 2), ("CANADIENS", 2), ("OILERS", 2), ("BLACKHAWKS", 2),
        ("REDWINGS", 2), ("PENGUINS", 2), ("FLYERS", 2), ("AVALANCHE", 2), ("LIGHTNING", 2),
    ),
    "Racing": (
        ("FORMULAONEWORLDCHAMPIONSHIP", 6),
        ("FORMULA1", 5),
        ("FORMULAONE", 5),
        ("FIA", 5),
        ("F1", 4),
        ("GRANDPRIX", 3),
        ("SCUDERIAFERRARI", 3),
        ("REDBULLRACING", 3),
        ("MCLAREN", 2),
        ("MERCEDESAMG", 3),
        ("ASTONMARTIN", 2),
        ("NASCAR", 4),
        ("INDYCAR", 4),
    ),
    "Soccer": (
        ("UEFA", 5),
        ("MLSPA", 5),
        ("MAJORLEAGUESOCCER", 5),
        ("MLS", 4),
        ("FIFA", 5),
        ("CHAMPIONSLEAGUE", 4),
        ("PREMIERLEAGUE", 4),
        ("BUNDESLIGA", 4),
        ("LALIGA", 4),
        ("SOCCER", 3),
    ),
}


def _score_sport_from_ocr_detailed(text_or_lines: Any) -> tuple[Optional[str], float, dict[str, int]]:
    if isinstance(text_or_lines, dict):
        lines_seq = list(text_or_lines.get("full_lines") or []) + list(text_or_lines.get("ricoh_0deg") or [])
        raw = " ".join(str(x or "") for x in lines_seq)
    elif isinstance(text_or_lines, (list, tuple)):
        raw = " ".join(str(x or "") for x in text_or_lines)
    else:
        raw = str(text_or_lines or "")
    blob = norm(raw)
    if not blob:
        return None, 0.0, {}
    raw_up = f" {raw.upper()} "
    scores: dict[str, int] = {}
    for sport, tokens in _SPORT_OCR_SIGNALS.items():
        sc = 0
        for tok, wt in tokens:
            if len(tok) <= 3:
                if re.search(rf"(?<![A-Z0-9]){re.escape(tok)}(?![A-Z0-9])", raw_up):
                    sc += wt
            else:
                if tok in blob:
                    sc += wt
        scores[sport] = sc
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    if ranked and ranked[0][1] >= 3 and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
        margin = ranked[0][1] - (ranked[1][1] if len(ranked) > 1 else 0)
        conf = float(np.clip(0.55 + 0.08 * min(5, margin), 0.55, 0.96))
        return ranked[0][0], round(conf, 4), scores
    return None, 0.0, scores


def _detect_sport_from_ocr(text_or_lines: Any) -> Optional[str]:
    """Detects explicit sport/league signal from OCR text/lines when unambiguous."""
    sp, _, _ = _score_sport_from_ocr_detailed(text_or_lines)
    return sp


def _infer_set_sport(set_name: str) -> Optional[str]:
    s_up = str(set_name or "").upper()
    if any(k in s_up for k in ("FORMULA 1", "FORMULA1", "FIA", "NASCAR", "INDYCAR")) or re.search(r"\bF1\b", s_up):
        return "Racing"
    if any(k in s_up for k in ("UEFA", "FIFA", "MLS", "SOCCER", "PREMIER LEAGUE", "BUNDESLIGA", "LA LIGA", "CHAMPIONS LEAGUE", "MERLIN")):
        return "Soccer"
    if any(k in s_up for k in ("BASKETBALL", "NBA", "WNBA", "HOOPS")):
        return "Basketball"
    if any(k in s_up for k in ("FOOTBALL", "NFL")):
        return "Football"
    if any(k in s_up for k in ("HOCKEY", "NHL", "UPPER DECK SERIES", "STANLEY CUP")):
        return "Hockey"
    if any(
        k in s_up
        for k in (
            "BASEBALL",
            "MLB",
            "BOWMAN",
            "HERITAGE",
            "ALLEN & GINTER",
            "ALLEN AND GINTER",
            "STADIUM CLUB",
            "GYPSY QUEEN",
            "TOPPS CHROME UPDATE",
            "FINEST BASEBALL",
            "TOPPS NOW",
            "DYNAMIC DUALS",
            "ARCHIVES",
        )
    ):
        return "Baseball"
    return None


def detect_card_sport(
    ocr_lines_or_bundle: Any,
    scan_front_desc: Optional[dict | np.ndarray] = None,
    sport_centroids: Optional[dict[str, np.ndarray]] = None,
) -> tuple[str, float, str]:
    """
    Combines Back-OCR legal-line sport detection (`MLBPA`, `NBA`, `NFLPA`, `NHLPA`, `FIA`, `UEFA`/`MLS`/`FIFA`)
    with DINOv2 front-descriptor sport prototype prediction (`predict_sport_from_descriptor`).
    Returns `(detected_sport, confidence, source)`.
    """
    ocr_sp, ocr_conf, _ = _score_sport_from_ocr_detailed(ocr_lines_or_bundle)
    neural_sp = ""
    neural_conf = 0.0
    if scan_front_desc is not None:
        try:
            from Core.neural_vision import predict_sport_from_descriptor

            pred = predict_sport_from_descriptor(
                scan_front_desc, min_confidence=0.55, sport_centroids=sport_centroids
            )
            neural_sp = str(pred.get("sport") or "").strip()
            neural_conf = float(pred.get("confidence", 0.0) or 0.0)
        except Exception:
            neural_sp = ""
            neural_conf = 0.0

    if ocr_sp and neural_sp:
        if _canon_sport(ocr_sp) == _canon_sport(neural_sp):
            return _canon_sport(ocr_sp) or ocr_sp, round(min(0.99, max(ocr_conf, neural_conf) + 0.08), 4), "OCR+DINOv2"
        # Legal-line OCR keywords (`MLBPA`, `NBPA`, `NFLPA`, `FIA`, `UEFA`) outrank visual centroid ties
        if ocr_conf >= 0.70:
            return _canon_sport(ocr_sp) or ocr_sp, ocr_conf, "BackOCR"
        if neural_conf > ocr_conf + 0.15:
            return _canon_sport(neural_sp) or neural_sp, neural_conf, "DINOv2"
        return _canon_sport(ocr_sp) or ocr_sp, ocr_conf, "BackOCR"

    if ocr_sp:
        return _canon_sport(ocr_sp) or ocr_sp, ocr_conf, "BackOCR"
    if neural_sp and neural_conf >= 0.58:
        return _canon_sport(neural_sp) or neural_sp, neural_conf, "DINOv2"
    return "", 0.0, ""


def filter_checklist_by_sport(df: pd.DataFrame, detected_sport: Optional[str]) -> pd.DataFrame:
    """Filters `df` to rows whose Set sport matches `detected_sport` (or has ambiguous/multi-sport Set title)."""
    canon_det = _canon_sport(detected_sport)
    if df is None or df.empty or not canon_det or "Set" not in df.columns:
        return df
    try:
        from Core.scope_filters import lookup_cached_unscoped_index

        u_idx = lookup_cached_unscoped_index(df)
        if u_idx is not None and u_idx.get("unscoped_root_checklist_df") is df:
            sp_cache = u_idx.setdefault("_sport_df_cache", {})
            if canon_det in sp_cache:
                return sp_cache[canon_det]
            sp_idxs = u_idx.get("by_sport_indices", {}).get(canon_det)
            if sp_idxs is not None and 0 < len(sp_idxs) < len(df):
                sub_sp = df.iloc[sp_idxs]
                try:
                    sub_sp.attrs["_sanitized_clean"] = True
                except Exception:
                    pass
                sp_cache[canon_det] = sub_sp
                return sub_sp
            sp_cache[canon_det] = df
            return df
    except Exception:
        pass
    unique_sets = df["Set"].unique()
    allowed_sets = {
        s for s in unique_sets if (_infer_set_sport(str(s)) in (None, canon_det))
    }
    if not allowed_sets or len(allowed_sets) == len(unique_sets):
        return df
    sub_df = df[df["Set"].isin(allowed_sets)]
    return sub_df if not sub_df.empty else df


_LEADING_SET_YEAR_RE = re.compile(r"^\s*((?:19|20)\d{2})\b")


def extract_set_year(set_name: str) -> Optional[int]:
    """Extracts leading 4-digit release year from a Set title (e.g. `'2026 Topps Baseball'` -> `2026`)."""
    m = _LEADING_SET_YEAR_RE.match(str(set_name or ""))
    return int(m.group(1)) if m else None


def partition_checklist_by_recency_tiers(df: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    """
    Partitions checklist candidates into Newest-First Recency Cascade tiers:
      1. `"2026"` (year >= 2026)
      2. `"2025"` (year == 2025)
      3. `"2024_2020"` (2020 <= year <= 2024)
      4. `"all"` (full catalog fallback, emitted when earlier tiers did not already cover 100% of rows
         or when undated/pre-2020 sets exist).
    """
    if df is None or df.empty or "Set" not in df.columns:
        return [("all", df)]

    try:
        from Core.scope_filters import lookup_cached_unscoped_index

        u_idx = lookup_cached_unscoped_index(df)
        if u_idx is not None and u_idx.get("unscoped_root_checklist_df") is df:
            return list(u_idx["recency_tiers"])
    except Exception:
        pass

    unique_sets = df["Set"].unique()
    set_years = {s: extract_set_year(str(s)) for s in unique_sets}

    sets_2026 = {s for s, y in set_years.items() if y is not None and y >= 2026}
    sets_2025 = {s for s, y in set_years.items() if y == 2025}
    sets_24_20 = {s for s, y in set_years.items() if y is not None and 2020 <= y <= 2024}

    tiers: list[tuple[str, pd.DataFrame]] = []
    covered_sets: set[Any] = set()

    if sets_2026:
        tiers.append(("2026", df[df["Set"].isin(sets_2026)]))
        covered_sets.update(sets_2026)
    if sets_2025:
        tiers.append(("2025", df[df["Set"].isin(sets_2025)]))
        covered_sets.update(sets_2025)
    if sets_24_20:
        tiers.append(("2024_2020", df[df["Set"].isin(sets_24_20)]))
        covered_sets.update(sets_24_20)

    # Always include full-catalog fallback when multiple tiers exist or uncovered/vintage sets remain
    if not tiers or len(covered_sets) < len(unique_sets) or len(tiers) > 1:
        tiers.append(("all", df))

    return tiers


def compute_batch_set_subset_priors(
    batch_visual_memory: Optional[dict],
    min_confirmed: int = 5,
) -> dict[str, Any]:
    """
    Computes soft Batch Set & Subset priors once `min_confirmed` (default 5+) confirmed cards
    in `batch_visual_memory` share the same `Set` (and/or `(Set, Subset)`).
    """
    out: dict[str, Any] = {
        "dominant_set_key": "",
        "dominant_set_name": "",
        "dominant_set_count": 0,
        "dominant_subset_canon": "",
        "dominant_subset_name": "",
        "dominant_subset_count": 0,
        "set_counts": {},
        "subset_counts": {},
    }
    if not isinstance(batch_visual_memory, dict) or not batch_visual_memory:
        return out

    set_counts: dict[str, int] = defaultdict(int)
    set_names: dict[str, str] = {}
    sub_counts: dict[tuple[str, str], int] = defaultdict(int)
    sub_names: dict[tuple[str, str], str] = {}

    for mem_k, mem_v in batch_visual_memory.items():
        if not isinstance(mem_k, tuple) or len(mem_k) != 3 or not isinstance(mem_v, dict):
            continue
        sk, sub_c, _ = mem_k
        if not sk:
            continue
        cnt = max(1, int(mem_v.get("confirmed_count", 1) or 1))
        set_counts[sk] += cnt
        if mem_v.get("set_name") and sk not in set_names:
            set_names[sk] = str(mem_v["set_name"])
        if sub_c:
            sub_counts[(sk, sub_c)] += cnt
            if mem_v.get("subset") and (sk, sub_c) not in sub_names:
                sub_names[(sk, sub_c)] = str(mem_v["subset"])

    out["set_counts"] = dict(set_counts)
    out["subset_counts"] = {f"{k[0]}::{k[1]}": v for k, v in sub_counts.items()}

    if set_counts:
        top_sk, top_s_cnt = max(set_counts.items(), key=lambda kv: kv[1])
        if top_s_cnt >= int(min_confirmed):
            out["dominant_set_key"] = top_sk
            out["dominant_set_name"] = set_names.get(top_sk, "")
            out["dominant_set_count"] = top_s_cnt

    if sub_counts:
        (top_sub_sk, top_sub_c), top_sub_cnt = max(sub_counts.items(), key=lambda kv: kv[1])
        if top_sub_cnt >= int(min_confirmed):
            out["dominant_subset_canon"] = top_sub_c
            out["dominant_subset_name"] = sub_names.get((top_sub_sk, top_sub_c), "")
            out["dominant_subset_count"] = top_sub_cnt
            if not out["dominant_set_key"]:
                out["dominant_set_key"] = top_sub_sk

    return out


_PLACEHOLDER_PLAYER_NORMS = {
    "",
    "TBD",
    "TBA",
    "UNKNOWN",
    "UNKNOWNPLAYER",
    "NA",
    "NONE",
    "NULL",
    "NAN",
    "SUBJECTTBD",
    "PLAYERTBD",
    "TOBEDETERMINED",
    "TOBEANNOUNCED",
    "VOID",
    "NOCARD",
}
_MULTI_PLAYER_SPLIT_RE = re.compile(r"\s*(?:/|&|\band\b)\s*", re.IGNORECASE)


def _split_player_entities(raw_player: str, raw_attrs: str = "") -> list[str]:
    """Splits single or multi-player strings (`'/'`, `'&'`, `'and'`, plus `[...]` attributes) into clean entities."""
    s = str(raw_player or "").strip()
    parts = [p.strip() for p in _MULTI_PLAYER_SPLIT_RE.split(s) if p.strip()] if s else []
    if raw_attrs and "[" in raw_attrs:
        m_br = re.search(r"\[([^\]]+)\]", str(raw_attrs))
        if m_br:
            for sp in _MULTI_PLAYER_SPLIT_RE.split(m_br.group(1)):
                sp_c = sp.strip()
                if sp_c and sp_c not in parts:
                    parts.append(sp_c)
    return parts


def is_quarantined_placeholder_player(player_val: Any) -> bool:
    """
    Returns True for blank or placeholder `Player` / `Player_Name` poison-pill rows
    (`""`, `"TBD"`, `"TBA"`, `"Unknown"`, `"N/A"`, `"TBD / TBD"`, etc., such as unannounced
    `2026 Topps Dynamic Duals` or blank `2025 Topps Now` rows).
    """
    raw = str(player_val or "").strip()
    if not raw or raw in ("-", "--", "?", "N/A", "n/a"):
        return True
    n_whole = norm(raw)
    if n_whole in _PLACEHOLDER_PLAYER_NORMS:
        return True
    parts = [norm(p) for p in _MULTI_PLAYER_SPLIT_RE.split(raw) if p.strip()]
    if not parts:
        return True
    return all(p in _PLACEHOLDER_PLAYER_NORMS for p in parts)


def sanitize_checklist_df(df: pd.DataFrame) -> pd.DataFrame:
    """Quarantines/removes rows with blank or placeholder `Player` / `Player_Name` values (O(1) on cached root DFs)."""
    if df is None or df.empty:
        return df
    if getattr(df, "attrs", {}).get("_sanitized_clean"):
        return df
    if len(df) >= 500:
        try:
            from Core.scope_filters import get_or_build_unscoped_checklist_index

            u_idx = get_or_build_unscoped_checklist_index(df)
            return u_idx["unscoped_root_checklist_df"]
        except Exception:
            pass
    p_col = "Player" if "Player" in df.columns else ("Player_Name" if "Player_Name" in df.columns else None)
    if p_col is None:
        return df
    valid_mask = ~df[p_col].map(is_quarantined_placeholder_player)
    if bool(valid_mask.all()):
        try:
            df.attrs["_sanitized_clean"] = True
        except Exception:
            pass
        return df
    cleaned = df[valid_mask].copy()
    try:
        cleaned.attrs["_sanitized_clean"] = True
    except Exception:
        pass
    return cleaned


def _parse_row_attr_tags(row: Any) -> set[str]:
    raw_tags = row.get("attr_tags")
    tags: set[str] = set()
    if isinstance(raw_tags, (list, tuple, set, frozenset)) and raw_tags:
        tags.update(str(t).strip().upper() for t in raw_tags if str(t).strip())
    attr_str = str(row.get("Attributes", "") or "").strip()
    if attr_str:
        clean_a = re.sub(r"\[[^\]]*\]", "", attr_str)
        for tok in re.split(r"[,;|]+", clean_a):
            tc = tok.strip().upper()
            if tc:
                tags.add(tc)
    return tags


def _compute_buyback_tc_mgr_cl_penalty(
    row: Any,
    full_blob: str,
    header_blob: str,
) -> tuple[int, str]:
    """
    Down-weights `Buyback` and `TC, MGR, CL` rows unless `"buyback"` / `"rediscovered"`
    or the specific vintage year explicitly appears in OCR.
    """
    sub_str = str(row.get("Subset", "") or "")
    set_str = str(row.get("Set", "") or "")
    attr_str = str(row.get("Attributes", "") or "")
    sub_up = sub_str.upper()
    attr_up = attr_str.upper()
    tags = _parse_row_attr_tags(row)

    is_buyback = (
        "BUYBACK" in sub_up
        or "BUYBACK" in attr_up
        or "REDISCOVERED" in sub_up
        or "ORIGINAL TOPPS" in sub_up
        or ({"TC", "MGR", "CL"}.issubset(tags))
    )
    has_tc_mgr_cl_combo = len(tags & {"TC", "MGR", "CL"}) >= 2 or ("MGR" in tags) or ("CL" in tags)

    if not is_buyback and not has_tc_mgr_cl_combo:
        return 0, ""

    # Check if OCR explicitly mentions buyback / rediscovered or a specific vintage year from the row
    if "BUYBACK" in full_blob or "REDISCOVERED" in full_blob:
        return 0, ""

    set_yr = extract_set_year(set_str)
    vintage_years = [
        m.group(1)
        for m in re.finditer(r"\b(19[5-9]\d|20[01]\d)\b", f"{sub_str} {attr_str}")
        if (set_yr is None or int(m.group(1)) != set_yr)
    ]
    if vintage_years and any(vy in full_blob for vy in vintage_years):
        return 0, ""

    if is_buyback:
        return -60, "BuybackDownweight"

    # TC / MGR / CL row without explicit Manager / Checklist header text
    if "MGR" in tags and "MANAGER" in header_blob:
        return 0, ""
    if "CL" in tags and "CHECKLIST" in header_blob:
        return 0, ""
    return -45, "TC_MGR_CL_Downweight"


def _ocr_has_autograph_signal(full_blob: str) -> bool:
    b = norm(str(full_blob or ""))
    return any(
        tok in b
        for tok in (
            "AUTOGRAPH",
            "AUTOGRAPHCARD",
            "TOPPSCERTIFIEDAUTOGRAPH",
            "TOPPSCERTIFIEDAUTOGRAPHISSUE",
            "CERTIFIEDAUTOGRAPH",
            "AUTHENTICAUTOGRAPH",
        )
    )


def _is_autograph_subset(subset_name: str, card_attributes: str = "") -> bool:
    u = f" {str(subset_name or '').upper()} "
    if any(k in u for k in ("AUTOGRAPH", "AUTO ", "AUTOS", "SIGNATURE", "SIGNED", " INK")):
        return True
    attrs_up = f" {str(card_attributes or '').upper()} "
    return bool(re.search(r"\bAU\b", attrs_up))


def _dynamic_filter_candidate_sets(
    full_blob: str,
    root_df: pd.DataFrame,
    detected_sport: Optional[str] = None,
    detected_cmp_code: Optional[str] = None,
) -> tuple[pd.DataFrame, Optional[str], Optional[str]]:
    if root_df is None or root_df.empty:
        return root_df, None, None

    cand = sanitize_checklist_df(root_df)
    if cand.empty:
        return cand, None, None

    cmp_code = str(detected_cmp_code or "").strip().upper() or _extract_cmp_code_from_blob(full_blob)
    cmp_set = None
    cmp_subset = None
    if cmp_code:
        cmp_hit = _cmp_lookup_code(cmp_code)
        if isinstance(cmp_hit, dict) and cmp_hit.get("set"):
            cmp_set = str(cmp_hit["set"]).strip()
            cmp_subset = str(cmp_hit.get("subset") or "").strip() or None
    if not cmp_set:
        for hint_code, (s_name, sub_name) in CMP_SUBSET_HINTS.items():
            if hint_code in full_blob:
                cmp_set = s_name
                cmp_subset = sub_name
                break

    if cmp_set:
        cmp_sk = canonical_set_key(cmp_set)
        sub_df = cand[cand["Set"].map(canonical_set_key) == cmp_sk]
        if not sub_df.empty:
            return sub_df, str(sub_df["Set"].iloc[0]), cmp_subset

    if detected_sport:
        cand = filter_checklist_by_sport(cand, detected_sport)

    if "ALLENGINTER" in full_blob or "ALLENANDGINTER" in full_blob:
        ag_df = cand[cand["Set"].str.contains("Allen", case=False, na=False)]
        if not ag_df.empty:
            cand = ag_df
    elif "STADIUMCLUB" in full_blob:
        sc_df = cand[cand["Set"].str.contains("Stadium Club", case=False, na=False)]
        if not sc_df.empty:
            cand = sc_df
    elif "BOWMAN" in full_blob:
        bw_df = cand[cand["Set"].str.contains("Bowman", case=False, na=False)]
        if not bw_df.empty:
            cand = bw_df
    elif "FORMULA1" in full_blob or "FORMULAONE" in full_blob:
        f1_df = cand[cand["Set"].str.contains("Formula 1|F1", case=False, na=False)]
        if not f1_df.empty:
            cand = f1_df
    else:
        non_ag = cand[~cand["Set"].str.contains("Allen", case=False, na=False)]
        if not non_ag.empty and ("SERIESONE" in full_blob or "SERIESTWO" in full_blob):
            cand = non_ag

    return cand, cmp_set, cmp_subset


def _score_normalized_single_player_fuzzy(
    raw_player: str,
    pname_norm: str,
    header_blob: str,
    full_blob: str,
    has_strong_cnum_signal: bool,
    cnum_matched: bool,
    is_leaders_card: bool,
) -> tuple[int, str]:
    """
    Scores a single-player candidate with token-length normalization so short surname/token
    fragments cannot outscore full exact player matches.
    """
    if len(pname_norm) >= 4 and pname_norm in header_blob:
        return 72, f"HeaderPlayer({raw_player})"
    if len(pname_norm) >= 5 and pname_norm in full_blob:
        if (has_strong_cnum_signal and not cnum_matched) or is_leaders_card:
            return 15, f"BioMention({raw_player})"
        return 42, f"BodyPlayer({raw_player})"

    # Token-level normalized overlap fallback (e.g. OCR slightly garbled first name, intact surname >= 5 chars)
    toks = [norm(t) for t in re.split(r"\s+", strip_accents(raw_player).strip()) if len(norm(t)) >= 3]
    if len(toks) >= 2:
        total_chars = max(1, sum(len(t) for t in toks))
        hdr_chars = sum(len(t) for t in toks if len(t) >= 4 and t in header_blob)
        body_chars = sum(len(t) for t in toks if len(t) >= 5 and t in full_blob)
        if hdr_chars >= 5:
            cov = float(hdr_chars) / float(total_chars)
            pts = int(round(56.0 * cov))
            if pts >= 22:
                return pts, f"FuzzyHdrPlayer({raw_player}:{cov:.2f})"
        elif body_chars >= 6 and cnum_matched:
            cov = float(body_chars) / float(total_chars)
            pts = int(round(34.0 * cov))
            if pts >= 14:
                return pts, f"FuzzyBodyPlayer({raw_player}:{cov:.2f})"
    return 0, ""


def _score_candidates(
    cand_df: Any,
    cnum_candidates: set[str],
    series_badge_cnums: set[str],
    header_corner_cnums: set[str],
    header_blob: str,
    full_blob: str,
    cmp_hint_subset: Optional[str],
    is_series_one: bool,
    is_series_two: bool,
    is_leaders_card: bool = False,
    detected_sport: Optional[str] = None,
    batch_dominant_set_key: str = "",
):
    best_row = None
    best_score = -1
    best_reasons = []

    has_strong_cnum_signal = bool(series_badge_cnums or header_corner_cnums)
    has_asr_ocr = "ALLSTARROOKIE" in full_blob or "ALLSTARROOKIES" in full_blob
    has_fs_ocr = "FUTURESTARS" in full_blob or "FUTURESTAR" in full_blob
    has_auto_ocr = _ocr_has_autograph_signal(full_blob)
    canon_det_sport = _canon_sport(detected_sport) if detected_sport else _canon_sport(_detect_sport_from_ocr(full_blob))

    if isinstance(cand_df, list):
        row_iter = cand_df
    else:
        row_iter = (r for _, r in cand_df.iterrows())

    for row in row_iter:
        raw_player_str = str(row.get("Player", row.get("Player_Name", "")) or "").strip()
        if "_pos" not in row and is_quarantined_placeholder_player(raw_player_str):
            continue

        set_sport = row.get("_set_sport") if "_set_sport" in row else _infer_set_sport(str(row.get("Set", "")))
        if canon_det_sport and set_sport and set_sport != canon_det_sport:
            continue

        score = 0
        reasons = []
        cnum = str(row.get("norm_cnum") or norm(row.get("Card Number", "")))
        pname = str(row.get("norm_player") or norm(raw_player_str))
        tname = str(row.get("norm_team") or norm(row.get("Team", "")))
        row_tags = _parse_row_attr_tags(row)
        is_ll_tag = "LL" in row_tags or "LEADERS" in pname
        is_cpc_tag = "CPC" in row_tags
        is_tc_tag = "TC" in row_tags or (bool(tname) and pname == tname) or pname.startswith("CHECKLISTTEAMCARD")

        raw_entities = _split_player_entities(raw_player_str, str(row.get("Attributes", "") or ""))
        is_multi = bool(
            len(raw_entities) >= 2
            or row.get("is_multi_player", False)
            or ("/" in raw_player_str)
            or ("&" in raw_player_str)
        )

        if not cnum or cnum == "0":
            continue

        cnum_matched = False
        if cnum in cnum_candidates:
            cnum_matched = True
            if "-" in str(row["Card Number"]):
                score += 80
                reasons.append(f"Insert#({row['Card Number']})")
            else:
                score += 58
                reasons.append(f"Card#({row['Card Number']})")
            if cnum in series_badge_cnums:
                score += 48
                reasons.append(f"SeriesBadge#({row['Card Number']})")
            elif cnum in header_corner_cnums:
                score += 24
                reasons.append(f"HeaderCorner#({row['Card Number']})")

        if is_multi and not is_ll_tag and not is_cpc_tag:
            # Multi-player normalization: normalize score strictly by candidate player count AND
            # matched character coverage so "Player A / Player B" or "Player A & Player B"
            # NEVER beats an exact single-player "Player A" card on partial token overlap!
            entity_norms = [norm(e) for e in raw_entities if norm(e) and norm(e) not in _PLACEHOLDER_PLAYER_NORMS]
            if not entity_norms:
                entity_norms = [pt for pt in (row.get("norm_player_parts") or ()) if pt]
            k_players = max(2, len(entity_norms))
            total_cand_chars = max(1, sum(len(pt) for pt in entity_norms))

            hdr_hit_parts = [pt for pt in entity_norms if len(pt) >= 4 and pt in header_blob]
            full_hit_parts = [pt for pt in entity_norms if len(pt) >= 5 and (pt in header_blob or pt in full_blob)]
            matched_n = len(full_hit_parts)
            matched_chars = sum(len(pt) for pt in full_hit_parts)

            if matched_n == k_players:
                score += 95
                reasons.append(f"AllFeaturedPlayers({k_players})")
            elif matched_n > 0:
                count_ratio = float(matched_n) / float(k_players)
                char_ratio = float(matched_chars) / float(total_cand_chars)
                norm_ratio = 0.60 * count_ratio + 0.40 * char_ratio
                base_pts = 72.0 if len(hdr_hit_parts) == matched_n else 48.0
                unmatched_pen = 16 * (k_players - matched_n)
                multi_pts = max(6, int(round(base_pts * norm_ratio)) - unmatched_pen)
                score += multi_pts
                reasons.append(f"NormPartialMulti({matched_n}/{k_players})")
            elif cnum_matched:
                score -= 24
                reasons.append("NoMultiPlayerPenalty")

        elif is_ll_tag or is_cpc_tag:
            p_parts = [norm(e) for e in raw_entities if norm(e)] or list(row.get("norm_player_parts") or ())
            p_lasts = list(row.get("norm_player_lasts") or ())
            if 2 <= len(p_parts) <= 6:
                full_matches = sum(1 for pt in p_parts if len(pt) >= 5 and pt in full_blob)
                hdr_matches = sum(1 for lt in p_lasts if len(lt) >= 4 and lt in header_blob)
                if full_matches == len(p_parts):
                    score += 95
                    reasons.append(f"AllFeaturedPlayers({len(p_parts)})")
                elif full_matches >= 2:
                    score += int(round(78.0 * (float(full_matches) / float(len(p_parts)))))
                    reasons.append(f"MultiPlayers({full_matches}/{len(p_parts)})")
                elif hdr_matches >= 2:
                    score += 70
                    reasons.append(f"MultiHeader({hdr_matches})")
                if is_leaders_card and is_ll_tag and (full_matches >= 2 or hdr_matches >= 2):
                    score += 45
                    reasons.append("LL_TagPlayersLock")

            if is_ll_tag:
                stat_core = re.sub(r"^(19|20)\d{2}(AL|NL|MLB)?|^(AMERICAN|NATIONAL)LEAGUE", "", pname)
                if pname in header_blob or pname in full_blob:
                    score += 90
                    reasons.append(f"LeadersTitle({raw_player_str})")
                elif len(stat_core) >= 6 and (stat_core in header_blob or stat_core in full_blob):
                    score += 70
                    reasons.append(f"LeadersStat({raw_player_str})")
                if is_leaders_card and cnum_matched:
                    score += 38
                    reasons.append("LL_Card#Match")
            elif is_cpc_tag:
                if len(pname) >= 4 and (pname in header_blob or pname in full_blob):
                    score += 85
                    reasons.append(f"ComboTitle({raw_player_str})")

        elif not is_tc_tag and not is_multi:
            p_pts, p_rsn = _score_normalized_single_player_fuzzy(
                raw_player_str,
                pname,
                header_blob,
                full_blob,
                has_strong_cnum_signal=has_strong_cnum_signal,
                cnum_matched=cnum_matched,
                is_leaders_card=is_leaders_card,
            )
            if p_pts > 0:
                score += p_pts
                reasons.append(p_rsn)
            elif cnum_matched:
                # Penalize stray card-number / stat-line hits that have zero player name evidence
                score -= 20
                reasons.append("NoPlayerPenalty")

            if is_leaders_card and cnum not in series_badge_cnums:
                score -= 60
                reasons.append("LeadersSinglePenalty")
        elif is_tc_tag:
            if "CHECKLIST" in header_blob or "TEAMCARD" in header_blob:
                if pname in header_blob or (len(tname) >= 5 and tname in header_blob):
                    score += 65
                    reasons.append(f"TeamHeader({row['Team']})")
            elif pname in header_blob or (len(tname) >= 5 and tname in header_blob):
                score += 42
                reasons.append(f"TeamHeaderSoft({row['Team']})")
            elif cnum_matched and len(tname) >= 5 and tname in full_blob:
                score += 22
                reasons.append(f"TeamCard({row['Team']})")

        # Poison-pill down-weighting for TC/MGR/CL & Buyback rows without explicit OCR signal
        bb_pen, bb_rsn = _compute_buyback_tc_mgr_cl_penalty(row, full_blob, header_blob)
        if bb_pen != 0:
            score += bb_pen
            reasons.append(bb_rsn)

        if has_asr_ocr and "ASR" in row_tags:
            score += 22
            reasons.append("Tag(ASR)")
        if has_fs_ocr and "FS" in row_tags:
            score += 22
            reasons.append("Tag(FS)")

        if len(tname) >= 5 and (tname in header_blob or tname in full_blob):
            score += 15
            reasons.append("Team")

        if cmp_hint_subset and canonical_subset_key(str(row["Subset"]), str(row["Set"])) == canonical_subset_key(cmp_hint_subset, str(row["Set"])):
            score += 18
            reasons.append(f"CMP({cmp_hint_subset})")

        # Soft Batch Set Prior (5+ confirmed cards in batch sharing the same Set)
        if batch_dominant_set_key and canonical_set_key(str(row.get("Set", ""))) == batch_dominant_set_key:
            score += 12
            reasons.append("BatchSetPrior")

        # Copyright year alignment check when explicit © 20XX appears in OCR
        set_yr_row = extract_set_year(str(row.get("Set", "")))
        if set_yr_row is not None and str(set_yr_row) in full_blob:
            score += 6

        sub_up_sc = str(row["Subset"] or "Base").strip().upper()
        cnum_raw_sc = str(row["Card Number"] or "").strip()
        is_base_root_sc = is_base_family_root(row["Subset"], row["Set"])

        if is_base_root_sc and cnum_raw_sc.isdigit():
            score += 10
            num_val = int(cnum_raw_sc)
            if is_series_one and 1 <= num_val <= 350:
                score += 10
            elif is_series_two and 351 <= num_val <= 700:
                score += 10

        # Prevent OCR alone from picking Golden Mirror / Mandatory Visual-Confirm Variations / Relics over Base without visual proof
        if (
            "GOLDEN MIRROR" in sub_up_sc
            or _is_mandatory_visual_confirm_variation(row["Subset"])
            or ("VARIATION" in sub_up_sc and "-" not in cnum_raw_sc)
        ):
            if has_auto_ocr and _is_autograph_subset(row["Subset"], card_attributes=str(row.get("Attributes", ""))):
                score += 45
                reasons.append("AutoOCRBoost")
            elif _is_relic_or_auto_subset(row["Subset"]) and _back_ocr_has_relic_or_auto_text(full_blob):
                score += 20
            elif "-" not in cnum_raw_sc:
                score -= 36
        elif has_auto_ocr and _is_autograph_subset(row["Subset"], card_attributes=str(row.get("Attributes", ""))):
            score += 45
            reasons.append("AutoOCRBoost")
        elif has_auto_ocr and is_base_root_sc:
            score -= 20
            reasons.append("AutoOpposesBase")
        elif _is_relic_or_auto_subset(row["Subset"]) and "-" not in cnum_raw_sc:
            if not _back_ocr_has_relic_or_auto_text(full_blob) and not has_auto_ocr:
                score -= 40

        if score > best_score:
            best_score = score
            best_row = row
            best_reasons = reasons

    return best_row, best_score, best_reasons


def _extract_cnum_tokens_from_line(raw_line: str) -> tuple[set[str], set[str]]:
    cnums: set[str] = set()
    badge_cnums: set[str] = set()
    clean = strip_accents(str(raw_line or "")).strip().upper()
    if not clean:
        return cnums, badge_cnums

    n_full = norm(clean)
    if 1 <= len(n_full) <= 8:
        cnums.add(n_full)

    for m_ser in re.finditer(
        r"(?:^|\b)#?([A-Z]{0,4}-?\d{1,4}[A-Z]?)\s*(?:SERIES\s*ONE|SERIES\s*TWO|UPDATE\s*SERIES)",
        clean,
    ):
        tok = norm(m_ser.group(1))
        if tok:
            cnums.add(tok)
            badge_cnums.add(tok)

    for m_ins in re.finditer(r"\b([A-Z0-9]{1,6}-[A-Z0-9]{1,5})\b", clean):
        raw_ins = m_ins.group(1)
        tok = norm(raw_ins)
        if not tok or re.match(r"^(19|20)\d{2}-", raw_ins):
            continue
        left_p, right_p = raw_ins.split("-", 1)
        if any(ch.isdigit() for ch in raw_ins) or (len(left_p) <= 3 and len(right_p) <= 3):
            cnums.add(tok)
            badge_cnums.add(tok)

    tokens = [t.strip("#.,:;()[]") for t in clean.split() if t.strip("#.,:;()[]")]
    for pos_i, tok in enumerate(tokens):
        if pos_i not in (0, len(tokens) - 1) and len(tokens) > 2:
            continue
        if re.match(r"^\d{1,4}[A-Z]?$", tok):
            if re.match(r"^(19[5-9]\d|20[0-2]\d)$", tok):
                continue
            cnums.add(norm(tok))

    return cnums, badge_cnums


_SPLIT_INSERT_PREFIX_RE = re.compile(r"^#?([A-Z0-9]{1,6})\s*[-\u2010-\u2015]$")
_SPLIT_INSERT_SUFFIX_RE = re.compile(r"^#?(\d{1,3}[A-Z]?)$")


def stitch_split_insert_card_numbers(lines: list, max_gap: int = 3) -> list[str]:
    """
    Stitches 2-line hyphenated insert card numbers split by back OCR, e.g. `"T91-"` + `"17"` ->
    `"T91-17"`, `"91B2-"` + `"15"` -> `"91B2-15"`. The prefix must be the last token of a line,
    contain at least one letter (so `1991-` years / stat ranges never stitch), and the suffix must
    be the first token of one of the next `max_gap` lines. Returns raw hyphenated strings in order.
    """
    out: list[str] = []
    seen: set[str] = set()
    clean_lines = [strip_accents(str(l or "")).strip().upper() for l in (lines or [])]
    for i, cur in enumerate(clean_lines):
        if not cur:
            continue
        toks = cur.split()
        last_tok = toks[-1] if toks else ""
        # Allow `T91 -` (hyphen detached as its own token)
        if last_tok in ("-", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015") and len(toks) >= 2:
            last_tok = toks[-2] + "-"
        m_pre = _SPLIT_INSERT_PREFIX_RE.match(last_tok)
        if not m_pre:
            continue
        pre = m_pre.group(1)
        if not any(ch.isalpha() for ch in pre) or re.match(r"^(19|20)\d{2}$", pre):
            continue
        for j in range(i + 1, min(len(clean_lines), i + 1 + max(1, int(max_gap)))):
            nxt = clean_lines[j]
            if not nxt:
                continue
            first_tok = nxt.split()[0].strip(".,:;()[]")
            m_suf = _SPLIT_INSERT_SUFFIX_RE.match(first_tok)
            if m_suf:
                stitched = f"{pre}-{m_suf.group(1)}"
                if stitched not in seen:
                    seen.add(stitched)
                    out.append(stitched)
                break
    return out


def _apply_stitched_insert_cnums(
    all_lines: list,
    cnum_candidates: set,
    series_badge_cnums: Optional[set] = None,
    header_corner_cnums: Optional[set] = None,
) -> list[str]:
    """Adds stitched insert numbers with badge/header priority and demotes their bare stat-table suffix ints."""
    stitched = stitch_split_insert_card_numbers(all_lines)
    for raw_s in stitched:
        tok = norm(raw_s)
        if not tok:
            continue
        cnum_candidates.add(tok)
        if series_badge_cnums is not None:
            series_badge_cnums.add(tok)
        if header_corner_cnums is not None:
            header_corner_cnums.add(tok)
        bare_suffix = norm(raw_s.split("-", 1)[1])
        for bucket in (cnum_candidates, series_badge_cnums, header_corner_cnums):
            if bucket is not None and bare_suffix and bare_suffix != tok:
                bucket.discard(bare_suffix)
    return stitched


def _has_hyphenated_card_number_in_ocr(all_lines: list[Any], stitched_list: Optional[list[str]] = None) -> bool:
    if stitched_list:
        return True
    for raw_ln in all_lines or []:
        clean = strip_accents(str(raw_ln or "")).strip().upper()
        for m_ins in re.finditer(r"\b([A-Z0-9]{1,6}-[A-Z0-9]{1,5})\b", clean):
            raw_ins = m_ins.group(1)
            if re.match(r"^(19|20)\d{2}-", raw_ins):
                continue
            # Ignore height/record tokens like 6-2 when no letters are present unless prefix is known insert code
            if any(ch.isalpha() for ch in raw_ins) and any(ch.isdigit() for ch in raw_ins):
                return True
    return False


def _promote_top_center_standalone_cnums(
    ocr_bundle: dict,
    all_lines: list[Any],
    stitched_all: list[str],
    cnum_candidates: set[str],
    series_badge_cnums: Optional[set[str]] = None,
    header_corner_cnums: Optional[set[str]] = None,
) -> list[str]:
    """
    Promotes standalone 1–3 digit card numbers (`1`–`200`) extracted from the 2x-upscaled
    Top-Center Header ROI (`x = 36%–64%, y = 2%–18%`) as valid `card_number` candidates
    (instead of demoting them as stat-table integers) whenever no hyphenated card number is present.
    """
    if _has_hyphenated_card_number_in_ocr(all_lines, stitched_list=stitched_all):
        return []

    tc_digits_raw = list(ocr_bundle.get("top_center_cnum_digits") or [])
    tc_lines = list(ocr_bundle.get("top_center_cnum_lines") or [])
    promoted: list[str] = []
    seen: set[str] = set()

    for d_tok in tc_digits_raw:
        s_d = str(d_tok or "").strip().lstrip("#0")
        if s_d.isdigit() and 1 <= int(s_d) <= 200 and s_d not in seen:
            seen.add(s_d)
            promoted.append(s_d)

    for ln in tc_lines:
        clean_u = strip_accents(str(ln or "")).strip().upper()
        m_ln = re.match(r"^(?:NO\.?\s*|CARD\s*)?#?\s*0*([1-9]\d?|1\d\d|200)\s*$", clean_u)
        if m_ln:
            s_d = m_ln.group(1)
            if s_d not in seen:
                seen.add(s_d)
                promoted.append(s_d)
            continue
        for tok in re.split(r"\s+", clean_u):
            t_c = tok.strip("#.,:;()[]")
            if re.match(r"^0*([1-9]\d?|1\d\d|200)$", t_c):
                val_i = int(t_c)
                if 1 <= val_i <= 200:
                    s_d = str(val_i)
                    if s_d not in seen:
                        seen.add(s_d)
                        promoted.append(s_d)

    for p_num in promoted:
        n_tok = norm(p_num)
        if n_tok:
            cnum_candidates.add(n_tok)
            if header_corner_cnums is not None:
                header_corner_cnums.add(n_tok)
            if series_badge_cnums is not None:
                series_badge_cnums.add(n_tok)
    return promoted


def match_card_identity(
    ocr_bundle: dict,
    root_df: pd.DataFrame,
    detected_sport_override: Optional[str] = None,
    detected_cmp_override: Optional[str] = None,
    batch_dominant_set_key: str = "",
):
    if root_df is None or root_df.empty:
        return None, -1, ""
    sanitized_root = sanitize_checklist_df(root_df)
    if sanitized_root.empty:
        return None, -1, ""

    full_lines = ocr_bundle.get("full_lines", [])
    top_norm = ocr_bundle.get("header_norm", [])
    top_inv = ocr_bundle.get("header_inv", [])
    corner_zoom = ocr_bundle.get("corner_zoom", [])
    top_center_lines = ocr_bundle.get("top_center_cnum_lines", [])
    ricoh_lines = ocr_bundle.get("ricoh_0deg", [])

    header_lines = top_center_lines + top_norm[:10] + top_inv[:10] + corner_zoom + full_lines[:10] + ricoh_lines[:8]
    cnum_candidates = set()
    series_badge_cnums = set()
    header_corner_cnums = set()

    for src_idx, src in enumerate([top_center_lines, corner_zoom, top_norm[:10], top_inv[:10], full_lines[:12], ricoh_lines[:8]]):
        is_hdr_or_corner = src_idx in (0, 1, 2, 3)
        for i, line in enumerate(src):
            n_line = norm(line)
            if n_line:
                cnum_candidates.add(n_line)
            line_cnums, line_badges = _extract_cnum_tokens_from_line(line)
            cnum_candidates.update(line_cnums)
            series_badge_cnums.update(line_badges)
            if is_hdr_or_corner:
                header_corner_cnums.update(line_cnums)

            if i < len(src) - 1:
                next_line = src[i + 1]
                n_next = norm(next_line)
                combined_pair = n_line + n_next
                cnum_candidates.add(combined_pair)
                raw_cur_s = str(line or "").strip()
                raw_nxt_s = str(next_line or "").strip()
                if (raw_cur_s.endswith("-") or raw_nxt_s.startswith("-")) and n_line and n_next and len(combined_pair) <= 10:
                    series_badge_cnums.add(combined_pair)
                    header_corner_cnums.add(combined_pair)
                if any(s_tag in n_next for s_tag in ("SERIESONE", "SERIESTWO", "UPDATESERIES")):
                    if n_line and len(n_line) <= 6:
                        series_badge_cnums.add(n_line)
                        cnum_candidates.add(n_line)
                    for tc in line_cnums:
                        series_badge_cnums.add(tc)
                if any(s_tag in n_line for s_tag in ("SERIESONE", "SERIESTWO", "UPDATESERIES")):
                    next_cnums, _ = _extract_cnum_tokens_from_line(next_line)
                    for tc in next_cnums:
                        series_badge_cnums.add(tc)
                        cnum_candidates.add(tc)

            m_inline_ser = re.search(r"^([A-Z0-9\-]{1,6})(?:SERIESONE|SERIESTWO|UPDATESERIES)", n_line)
            if m_inline_ser:
                cnum_candidates.add(m_inline_ser.group(1))
                series_badge_cnums.add(m_inline_ser.group(1))

    # Split 2-line insert numbers (`T91-` / `17`) take priority over stat-table integers
    stitched_all: list[str] = []
    for _st_src in (top_center_lines, corner_zoom, top_norm, top_inv, full_lines, ricoh_lines):
        stitched_all.extend(_apply_stitched_insert_cnums(list(_st_src or []), cnum_candidates, series_badge_cnums, header_corner_cnums))

    # Promote standalone 1-3 digit card numbers (`1`..`200`) from Top-Center Header ROI when no hyphenated card # exists
    _promote_top_center_standalone_cnums(
        ocr_bundle,
        list(top_center_lines) + list(corner_zoom) + list(top_norm) + list(top_inv) + list(full_lines),
        stitched_all,
        cnum_candidates,
        series_badge_cnums=series_badge_cnums,
        header_corner_cnums=header_corner_cnums,
    )

    header_blob = norm(" ".join(header_lines))
    full_blob = norm(" ".join(full_lines + ricoh_lines))
    detected_sport = _canon_sport(detected_sport_override) or _detect_sport_from_ocr(full_lines + ricoh_lines)
    detected_cmp = detected_cmp_override or _extract_cmp_code_from_ocr_bundle(ocr_bundle, full_blob)

    is_series_one = "SERIESONE" in full_blob
    is_series_two = "SERIESTWO" in full_blob or "ERIESTWO" in full_blob
    is_leaders_card = (
        "LEAGUELEADERS" in full_blob
        or "LEADERS" in header_blob
        or any(
            k in full_blob
            for k in (
                "RUNSBATTEDINLEADERS",
                "HOMERUNLEADERS",
                "BATTINGAVERAGELEADERS",
                "EARNEDRUNAVERAGELEADERS",
                "STRIKEOUTLEADERS",
                "WINSLEADERS",
                "STOLENBASELEADERS",
                "SAVESLEADERS",
                "HITSLEADERS",
            )
        )
    )

    # Fast O(1) Dict-Index Narrowing for large/unscoped checklists (>= 400 rows; <2ms instead of ~8s iterrows)
    if len(sanitized_root) >= 400:
        try:
            from Core.scope_filters import get_or_build_unscoped_checklist_index

            u_idx = get_or_build_unscoped_checklist_index(sanitized_root, cmp_code_map=CMP_SUBSET_HINTS)
            u_root_df = u_idx["unscoped_root_checklist_df"]
            rows_recs = u_idx["rows_records"]
            by_cnum = u_idx["by_exact_card_num"]
            by_ptok = u_idx["by_player_token"]
            by_cmp = u_idx["by_cmp_code"]
            by_set_k = u_idx["by_set_key"]

            # 1. Resolve CMP code via O(1) index
            cmp_code_eff = str(detected_cmp or "").strip().upper() or _extract_cmp_code_from_blob(full_blob)
            cmp_entry = by_cmp.get(cmp_code_eff) if cmp_code_eff else None
            if cmp_entry is None and cmp_code_eff:
                cmp_hit_l = _cmp_lookup_code(cmp_code_eff)
                if isinstance(cmp_hit_l, dict) and cmp_hit_l.get("set"):
                    c_sk_l = canonical_set_key(str(cmp_hit_l["set"]).strip())
                    if c_sk_l in by_set_k:
                        cmp_entry = {
                            "set": str(cmp_hit_l["set"]).strip(),
                            "set_key": c_sk_l,
                            "subset": str(cmp_hit_l.get("subset") or "").strip(),
                            "row_indices": by_set_k[c_sk_l],
                        }
                        by_cmp[cmp_code_eff] = cmp_entry
            if cmp_entry is None:
                for h_code, (h_set, h_sub) in CMP_SUBSET_HINTS.items():
                    if h_code in full_blob:
                        h_sk = canonical_set_key(h_set)
                        if h_sk in by_set_k:
                            cmp_entry = {
                                "set": h_set,
                                "set_key": h_sk,
                                "subset": h_sub,
                                "row_indices": by_set_k[h_sk],
                            }
                        break

            cmp_hint_sub_fast = (cmp_entry.get("subset") or None) if cmp_entry else None

            # 2. Gather candidate row indices via O(1) card-number & player-token indexes
            hit_positions: set[int] = set()
            for cn_tok in cnum_candidates:
                if cn_tok:
                    for pos_i in by_cnum.get(cn_tok, ()):
                        hit_positions.add(pos_i)

            raw_ocr_up = strip_accents(" ".join(header_lines + full_lines + ricoh_lines)).upper()
            ocr_words = set(re.findall(r"[A-Z0-9]{3,}", raw_ocr_up))
            for w_tok in list(ocr_words):
                for pos_i in by_ptok.get(w_tok, ()):
                    hit_positions.add(pos_i)
                if 7 <= len(w_tok) <= 32 and w_tok.isalpha():
                    for sw_i in range(0, len(w_tok) - 4):
                        for pos_i in by_ptok.get(w_tok[sw_i : sw_i + 5], ()):
                            hit_positions.add(pos_i)

            if cmp_entry is not None:
                cmp_pos_set = set(cmp_entry["row_indices"])
                narrow_cmp = [rows_recs[i] for i in sorted(hit_positions & cmp_pos_set)]
                if not narrow_cmp:
                    narrow_cmp = [rows_recs[i] for i in cmp_entry["row_indices"]]
                b_rec, b_sc, b_rsn = _score_candidates(
                    narrow_cmp,
                    cnum_candidates,
                    series_badge_cnums,
                    header_corner_cnums,
                    header_blob,
                    full_blob,
                    cmp_hint_sub_fast,
                    is_series_one,
                    is_series_two,
                    is_leaders_card=is_leaders_card,
                    detected_sport=detected_sport,
                    batch_dominant_set_key=batch_dominant_set_key,
                )
                if b_rec is not None and b_sc >= 60:
                    return u_root_df.iloc[int(b_rec["_pos"])], b_sc, "+".join(b_rsn)

            cand_recs_all = [rows_recs[i] for i in sorted(hit_positions)]
            if not cand_recs_all:
                return None, -1, ""

            # Apply brand-keyword narrow filter (`Allen & Ginter`, `Stadium Club`, `Bowman`, `Formula 1`)
            brand_kw = ""
            exclude_ag = False
            if "ALLENGINTER" in full_blob or "ALLENANDGINTER" in full_blob:
                brand_kw = "ALLEN"
            elif "STADIUMCLUB" in full_blob:
                brand_kw = "STADIUM CLUB"
            elif "BOWMAN" in full_blob:
                brand_kw = "BOWMAN"
            elif "FORMULA1" in full_blob or "FORMULAONE" in full_blob:
                brand_kw = "F1"
            elif "SERIESONE" in full_blob or "SERIESTWO" in full_blob:
                exclude_ag = True

            def _filter_brand(recs_in: list[dict]) -> list[dict]:
                if brand_kw == "F1":
                    out_b = [r for r in recs_in if ("FORMULA 1" in r["Set"].upper() or "F1" in r["Set"].upper())]
                    return out_b if out_b else recs_in
                if brand_kw:
                    out_b = [r for r in recs_in if brand_kw in r["Set"].upper()]
                    return out_b if out_b else recs_in
                if exclude_ag:
                    out_b = [r for r in recs_in if "ALLEN" not in r["Set"].upper()]
                    return out_b if out_b else recs_in
                return recs_in

            primary_recs = _filter_brand(cand_recs_all)
            b_rec, b_sc, b_rsn = _score_candidates(
                primary_recs,
                cnum_candidates,
                series_badge_cnums,
                header_corner_cnums,
                header_blob,
                full_blob,
                cmp_hint_sub_fast,
                is_series_one,
                is_series_two,
                is_leaders_card=is_leaders_card,
                detected_sport=detected_sport,
                batch_dominant_set_key=batch_dominant_set_key,
            )
            if b_sc < 60 and len(primary_recs) < len(cand_recs_all):
                fb_rec, fb_sc, fb_rsn = _score_candidates(
                    cand_recs_all,
                    cnum_candidates,
                    series_badge_cnums,
                    header_corner_cnums,
                    header_blob,
                    full_blob,
                    cmp_hint_sub_fast,
                    is_series_one,
                    is_series_two,
                    is_leaders_card=is_leaders_card,
                    detected_sport=detected_sport,
                    batch_dominant_set_key=batch_dominant_set_key,
                )
                if fb_sc > b_sc:
                    b_rec, b_sc, b_rsn = fb_rec, fb_sc, fb_rsn
            if b_sc < 60 and detected_sport:
                fb_all_rec, fb_all_sc, fb_all_rsn = _score_candidates(
                    cand_recs_all,
                    cnum_candidates,
                    series_badge_cnums,
                    header_corner_cnums,
                    header_blob,
                    full_blob,
                    cmp_hint_sub_fast,
                    is_series_one,
                    is_series_two,
                    is_leaders_card=is_leaders_card,
                    detected_sport=None,
                    batch_dominant_set_key=batch_dominant_set_key,
                )
                if fb_all_sc > b_sc:
                    b_rec, b_sc, b_rsn = fb_all_rec, fb_all_sc, fb_all_rsn
            if b_rec is None:
                return None, -1, ""
            return u_root_df.iloc[int(b_rec["_pos"])], b_sc, "+".join(b_rsn)
        except Exception:
            pass

    cand_df, _, cmp_hint_subset = _dynamic_filter_candidate_sets(
        full_blob,
        sanitized_root,
        detected_sport=detected_sport,
        detected_cmp_code=detected_cmp,
    )

    best_row, best_score, best_reasons = _score_candidates(
        cand_df,
        cnum_candidates,
        series_badge_cnums,
        header_corner_cnums,
        header_blob,
        full_blob,
        cmp_hint_subset,
        is_series_one,
        is_series_two,
        is_leaders_card=is_leaders_card,
        detected_sport=detected_sport,
        batch_dominant_set_key=batch_dominant_set_key,
    )

    if best_score < 60 and len(cand_df) < len(sanitized_root):
        # Low-confidence fallback: first retry across all sets of the same sport, then all sports if still < 60
        fb_pool = filter_checklist_by_sport(sanitized_root, detected_sport) if detected_sport else sanitized_root
        fb_row, fb_score, fb_reasons = _score_candidates(
            fb_pool,
            cnum_candidates,
            series_badge_cnums,
            header_corner_cnums,
            header_blob,
            full_blob,
            cmp_hint_subset,
            is_series_one,
            is_series_two,
            is_leaders_card=is_leaders_card,
            detected_sport=detected_sport,
            batch_dominant_set_key=batch_dominant_set_key,
        )
        if fb_score > best_score:
            best_row, best_score, best_reasons = fb_row, fb_score, fb_reasons

        if best_score < 60 and detected_sport and len(fb_pool) < len(sanitized_root):
            fb_all_row, fb_all_score, fb_all_reasons = _score_candidates(
                sanitized_root,
                cnum_candidates,
                series_badge_cnums,
                header_corner_cnums,
                header_blob,
                full_blob,
                cmp_hint_subset,
                is_series_one,
                is_series_two,
                is_leaders_card=is_leaders_card,
                detected_sport=None,
                batch_dominant_set_key=batch_dominant_set_key,
            )
            if fb_all_score > best_score:
                best_row, best_score, best_reasons = fb_all_row, fb_all_score, fb_all_reasons

    return best_row, best_score, "+".join(best_reasons)


def get_top_card_identity_candidates(
    ocr_bundle: dict,
    root_df: pd.DataFrame,
    top_k: int = 3,
) -> list[tuple[pd.Series, int, str]]:
    """Step 1 OCR Narrowing: Returns up to `top_k` candidate `(checklist_row, ocr_score, ocr_reasons)` matches."""
    sanitized_root = sanitize_checklist_df(root_df)
    primary_row, primary_score, primary_reasons = match_card_identity(ocr_bundle, sanitized_root)
    if primary_row is None or sanitized_root is None or sanitized_root.empty:
        return []

    results: list[tuple[pd.Series, int, str]] = [(primary_row, primary_score, primary_reasons)]
    if top_k <= 1:
        return results

    full_lines = ocr_bundle.get("full_lines", [])
    top_norm = ocr_bundle.get("header_norm", [])
    top_inv = ocr_bundle.get("header_inv", [])
    corner_zoom = ocr_bundle.get("corner_zoom", [])
    top_center_lines = ocr_bundle.get("top_center_cnum_lines", [])
    ricoh_lines = ocr_bundle.get("ricoh_0deg", [])

    header_lines = top_center_lines + top_norm[:10] + top_inv[:10] + corner_zoom + full_lines[:10] + ricoh_lines[:8]
    cnum_candidates: set[str] = set()
    for src in (top_center_lines, corner_zoom, top_norm[:10], top_inv[:10], full_lines[:12], ricoh_lines[:8]):
        for line in src:
            line_cnums, _ = _extract_cnum_tokens_from_line(line)
            cnum_candidates.update(line_cnums)
    stitched_top: list[str] = []
    for _st_src in (top_center_lines, corner_zoom, top_norm, top_inv, full_lines, ricoh_lines):
        stitched_top.extend(_apply_stitched_insert_cnums(list(_st_src or []), cnum_candidates))
    _promote_top_center_standalone_cnums(
        ocr_bundle,
        list(top_center_lines) + list(corner_zoom) + list(top_norm) + list(top_inv) + list(full_lines),
        stitched_top,
        cnum_candidates,
    )

    full_blob = norm(" ".join(full_lines + ricoh_lines))
    header_blob = norm(" ".join(header_lines))
    detected_sport_top = _detect_sport_from_ocr(full_lines + ricoh_lines)
    detected_cmp_top = _extract_cmp_code_from_ocr_bundle(ocr_bundle, full_blob)
    cand_df, _, _ = _dynamic_filter_candidate_sets(
        full_blob, sanitized_root, detected_sport=detected_sport_top, detected_cmp_code=detected_cmp_top
    )

    seen_keys = {(primary_row["Set"], primary_row["norm_cnum"], primary_row["norm_player"])}
    extra_scored: list[tuple[int, pd.Series, str]] = []

    for _, row in cand_df.iterrows():
        if is_quarantined_placeholder_player(row.get("Player", "")):
            continue
        set_sp_top = _infer_set_sport(str(row.get("Set", "")))
        if detected_sport_top and set_sp_top and set_sp_top != detected_sport_top:
            continue
        k = (row["Set"], row["norm_cnum"], row["norm_player"])
        if k in seen_keys:
            continue
        sc = 0
        rsn = []
        if row["norm_cnum"] in cnum_candidates:
            sc += 55
            rsn.append(f"AltCard#({row['Card Number']})")
        if len(row["norm_player"]) >= 4 and row["norm_player"] in header_blob:
            sc += 65
            rsn.append(f"AltHeaderPlayer({row['Player']})")
        elif len(row["norm_player"]) >= 5 and row["norm_player"] in full_blob:
            sc += 35
            rsn.append(f"AltBodyPlayer({row['Player']})")
        if sc >= 55:
            seen_keys.add(k)
            extra_scored.append((sc, row, "+".join(rsn)))

    extra_scored.sort(key=lambda x: x[0], reverse=True)
    for sc, row, rsn in extra_scored[: max(0, top_k - 1)]:
        results.append((row, sc, rsn))

    return results


# ==============================================================================
# 4. DUAL-SIDE (FRONT + BACK) WHOLE-IMAGE INDEX & 2-STAGE CONFIRMATION MATCHER
# ==============================================================================
_BACK_DIFFERENTIATED_KEYWORDS = (
    "AGBACK",
    "BROOKLYNBACK",
    "NONUMBER",
    "FLIPSTOCK",
    "REDINK",
    "BLUEINK",
    "GREENINK",
    "BLANKBACK",
)

_GOLDEN_MIRROR_KEYWORDS = ("GOLDEN MIRROR", "GOLDENMIRROR")
_MANDATORY_VISUAL_CONFIRM_VARIATION_KEYWORDS = (
    "GOLDEN MIRROR",
    "GOLDENMIRROR",
    "DUGOUT PEEKS",
    "DUGOUT PEEK",
    "SUPER BOX COMPANION",
    "SUPERBOX COMPANION",
    "COMPANION CARDS",
    "COMPANION CARD",
    "FUNKO",
    "OVERSIZED",
    "AUTOGRAPH",
    "RELIC",
)
_VARIATION_OR_ERROR_KEYWORDS = (
    "IMAGE VARIATION", "PHOTO VARIATION", "DESIGN VARIATION", "ACTION VARIATION",
    "VARIATION", "SHORT PRINT", "SUPER SHORT PRINT", "SSP", "ERROR", "UER", "COR",
    "DUGOUT PEEKS", "DUGOUT PEEK", "SUPER BOX COMPANION", "COMPANION CARDS", "COMPANION CARD",
    "FUNKO", "OVERSIZED",
)
_RELIC_OR_AUTO_KEYWORDS = (
    "RELIC", "MATERIAL", "JERSEY", "PATCH", "SWATCH", "BAT ", "MEMORABILIA",
    "AUTOGRAPH", "AUTO ", "AUTOS", "SIGNATURE", "SIGNED", " INK", "CUT SIG", "BOOKLET",
)
_RELIC_AUTO_BACK_OCR_TOKENS = (
    "GAMEUSED", "MEMORABILIA", "PLAYERWORN", "AUTHENTICRELIC", "RELIC",
    "AUTOGRAPH", "WITNESSED", "CONGRATULATIONS", "CERTIFIEDAUTOGRAPH", "SIGNING",
)


def _is_golden_mirror_subset(subset_name: str) -> bool:
    u = str(subset_name or "").upper()
    return any(k in u for k in _GOLDEN_MIRROR_KEYWORDS)


def _is_mandatory_visual_confirm_variation(subset_name: str, card_attributes: str = "") -> bool:
    """
    Returns True for high-risk variations/subsets that MUST NEVER bypass Guided Review
    without exact on-disk reference visual confirmation (`sim >= 0.84`) or unique serial lock:
    `Golden Mirror`, `Dugout Peeks`, `Super Box Companion`, `Companion Cards`, `Funko`,
    `Oversized`, `Autograph`, and `Relic`.
    """
    u = f" {str(subset_name or '').upper()} "
    if any(k in u for k in _MANDATORY_VISUAL_CONFIRM_VARIATION_KEYWORDS):
        return True
    if _is_relic_or_auto_subset(subset_name) or _is_autograph_subset(subset_name, card_attributes=card_attributes):
        return True
    return False


def _is_variation_or_error_subset(subset_name: str) -> bool:
    u = f" {str(subset_name or '').upper()} "
    if _is_golden_mirror_subset(u):
        return True
    return any(k in u for k in _VARIATION_OR_ERROR_KEYWORDS) or bool(re.search(r"\b(SP|SSP|VAR|ERR|UER|COR)\b", u))


def _is_relic_or_auto_subset(subset_name: str) -> bool:
    u = f" {str(subset_name or '').upper()} "
    return any(k in u for k in _RELIC_OR_AUTO_KEYWORDS)


def _back_ocr_has_relic_or_auto_text(full_blob_norm: str) -> bool:
    b = str(full_blob_norm or "").upper()
    return any(tok in b for tok in _RELIC_AUTO_BACK_OCR_TOKENS)


def _get_dynamic_front_back_weights(subset_name: str, set_name: str = "", card_attributes: str = "") -> tuple[float, float]:
    """
    Returns `(front_weight, back_weight)` tailored to the card type:
      - Back-differentiated cards (Golden Mirror, A&G Back, Brooklyn Back, Flip Stock, No Number,
        League Leaders `LL`, Combo Cards `CPC`, Relic/Auto certs): `0.40 Front / 0.60 Back`.
      - Image / Photo / Error / Walk This Way Variations: `0.94 Front / 0.06 Back`.
      - Standard Foil / Color Parallels (Gold, Rainbow Foil, Holo, Diamante, etc.): `0.88 Front / 0.12 Back`.
      - Standard Base cards: `0.78 Front / 0.22 Back`.
    """
    sub_canon = canonical_subset_key(subset_name or "Base", set_name)
    attrs_up = f" {str(card_attributes or '').upper()} "
    if (
        _is_golden_mirror_subset(subset_name)
        or any(bk in sub_canon for bk in _BACK_DIFFERENTIATED_KEYWORDS)
        or _is_relic_or_auto_subset(subset_name)
        or bool(re.search(r"\b(LL|CPC)\b", attrs_up))
    ):
        return 0.40, 0.60
    if _is_variation_or_error_subset(subset_name):
        return 0.94, 0.06
    if sub_canon != "BASE":
        return 0.88, 0.12
    return 0.78, 0.22


def _compute_rarity_and_sn_prior_adjustment(
    subset_name: str,
    set_name: str,
    expected_print_run: str,
    detected_serial_denom: Optional[str],
    is_base: bool,
    is_ordinary_root: bool,
    parallel_heavy_mode: bool = False,
) -> tuple[float, str]:
    """
    Applies a realistic hobby rarity/odds + serial-number prior:
      - Base is most likely (`+0.065`, or `+0.020` in parallel-heavy mode).
      - Matching stamped serial denominator (`#/N`) grants a strong `+0.12` boost.
      - Contradicting stamped serial denominator applies `-0.25`.
      - Serial-numbered parallels with NO detected serial stamp incur tiered rarity penalties
        (`/2026`..`/499`: -0.025, `/299`..`/50`: -0.045, `/25`..`/2`: -0.070, `1/1`: -0.100).
    """
    cfg_base_prior = float(RUNTIME_CONFIG.get("base_prior_bonus", 0.065))
    cfg_ord_prior = float(RUNTIME_CONFIG.get("insert_ordinary_prior_bonus", 0.045))
    base_prior = min(0.020, cfg_base_prior * 0.35) if parallel_heavy_mode else cfg_base_prior
    ord_prior = min(0.015, cfg_ord_prior * 0.35) if parallel_heavy_mode else cfg_ord_prior

    pr_clean = _extract_subset_print_run_denom(subset_name, expected_print_run)
    det_sn = format_print_run(detected_serial_denom or "")
    sub_up = str(subset_name or "").upper()

    if is_base:
        if det_sn:
            # A genuine stamped serial number on the card strongly opposes plain unnumbered Base
            return -0.25, f"SN_OpposesBase(#/{det_sn})"
        return base_prior, ""

    if pr_clean:
        if det_sn:
            if det_sn == pr_clean:
                return float(RUNTIME_CONFIG.get("sn_exact_match_bonus", 0.25)), f"SN_Match(#/{det_sn})"
            return float(RUNTIME_CONFIG.get("sn_mismatch_penalty", -0.25)), f"SN_Mismatch(got#{det_sn}!=#{pr_clean})"
        pr_int = int(pr_clean) if pr_clean.isdigit() else 999
        if pr_int <= 1:
            return -0.100, "NoSN_1of1"
        if pr_int <= 25:
            return -0.070, f"NoSN_#{pr_int}"
        if pr_int <= 299:
            return -0.045, f"NoSN_#{pr_int}"
        return -0.025, f"NoSN_#{pr_int}"

    if any(k in sub_up for k in ("1/1", "SUPERFRACTOR", "PLATINUM", "PRINTING PLATE", "GOLDEN MIRROR")):
        return -0.085, "UltraRarePrior"
    if is_ordinary_root:
        return ord_prior, ""
    return 0.0, ""


def _check_front_ocr_for_named_variation(
    front_img: Image.Image,
    front_box: tuple[int, int, int, int],
    subset_name: str,
) -> tuple[bool, str]:
    """
    Named-Variation Front-OCR Gate:
    Currently enforces that any `"Walk This Way"` variation must actually show `"WALK THIS WAY"`
    (or `"WALKTHISWAY"`) in Front OCR. Returns `(passed, reason_tag)`.
    """
    sub_up = str(subset_name or "").upper()
    if "WALK THIS WAY" not in sub_up and "WALKTHISWAY" not in norm(sub_up):
        return True, ""
    try:
        fx1, fy1, fx2, fy2 = front_box
        f_crop = front_img.crop((fx1, fy1, max(fx1 + 40, fx2), max(fy1 + 40, fy2)))
        fw, fh = f_crop.size
        f_scale = min(1.0, 1100.0 / max(fw, fh))
        f_sm = f_crop.resize((max(80, int(fw * f_scale)), max(80, int(fh * f_scale))), Image.Resampling.BILINEAR)
        f_np = np.array(f_sm)
        lines = _run_rapidocr_lines(f_np) + _run_rapidocr_lines(255 - f_np)
        blob = norm(" ".join(lines))
        if "WALKTHISWAY" in blob or ("WALKTHIS" in blob and "WAY" in blob):
            return True, "WalkThisWay_FrontOCR_OK"
        return False, "WalkThisWay_NoFrontOCR"
    except Exception:
        return False, "WalkThisWay_NoFrontOCR"


def _measure_gold_back_score(back_crop_rgb: Optional[np.ndarray]) -> float:
    """
    Measures the metallic/rich golden-yellow color coverage on a card back (0.0 .. 1.0).
    Standard Topps backs are gray/white/blue/team-colored (~0.00 - 0.06), whereas
    Golden Mirror SSP backs are overwhelmingly rich gold (~0.28 - 0.80).
    """
    if back_crop_rgb is None or back_crop_rgb.size == 0:
        return 0.0
    try:
        small = cv2.resize(back_crop_rgb, (160, 224), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
        lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB)

        h = hsv[:, :, 0]
        s = hsv[:, :, 1]
        v = hsv[:, :, 2]
        a_ch = lab[:, :, 1]
        b_ch = lab[:, :, 2]

        gold_mask = (
            (h >= 13) & (h <= 34)
            & (s >= 52)
            & (v >= 95)
            & (b_ch >= 142)
            & (a_ch >= 118) & (a_ch <= 152)
        )
        border_mask = np.ones((224, 160), dtype=bool)
        border_mask[28:196, 20:140] = False
        full_ratio = float(np.mean(gold_mask))
        border_ratio = float(np.mean(gold_mask[border_mask]))
        return round(float(0.45 * full_ratio + 0.55 * border_ratio), 4)
    except Exception:
        return 0.0


def _is_canvas_subset(subset_name: str) -> bool:
    u = f" {str(subset_name or '').upper()} "
    return any(k in u for k in (" CANVAS", " LINEN", " CLOTH", " BURLAP"))


def _measure_canvas_weave_score(front_crop_rgb: Optional[np.ndarray]) -> float:
    """
    Measures physical woven-canvas substrate micro-texture (0.0 .. 1.0) to separate true
    Canvas-stock parallels from smooth paper/cardboard Base cards:
      1. Normalizes scale to `min_side = 600px` (~240 DPI) so canvas threads (3-6px period)
         measure identically across portrait & landscape scans.
      2. Inspects the clean right/bottom white border (explicitly avoiding 2026 Topps' printed
         left stitching bar!) where paper Base cards are dead smooth while Canvas shows weave.
      3. Inspects the smoothest 40% of interior `28x28` photo patches (blurred bokeh, uniform,
         dark shadows) for both high-pass micro-residual and 2D cross-weave (`min(|gx|, |gy|)`).
    Typical values:
      - Paper/cardboard Base card: ~0.00 - 0.18
      - True woven Canvas card   : ~0.42 - 0.92
    """
    if front_crop_rgb is None or front_crop_rgb.size == 0:
        return 0.0
    try:
        ih, iw = front_crop_rgb.shape[:2]
        if min(ih, iw) < 120:
            return 0.0

        # Scale so shorter side == 600px (consistent physical mm-per-pixel frequency scale)
        scale = 600.0 / float(min(ih, iw))
        nw, nh = max(120, int(round(iw * scale))), max(120, int(round(ih * scale)))
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
        resized = cv2.resize(front_crop_rgb, (nw, nh), interpolation=interp)
        gray = cv2.cvtColor(resized, cv2.COLOR_RGB2GRAY).astype(np.float32)

        # Win #3: GPU OpenCL UMat high-pass & dual-axis cross-weave pipeline (automatic CPU fallback)
        blur_macro, hp_abs, cross_weave = opencl_highpass_and_cross_weave(gray)

        # Zone A: Clean white border avoiding the left decorative stitch bar (use right & top-right on portrait, bottom & right on landscape)
        is_landscape = nw > nh
        if is_landscape:
            b1 = hp_abs[int(nh * 0.945) : int(nh * 0.982), int(nw * 0.16) : int(nw * 0.86)]
            b2 = hp_abs[int(nh * 0.16) : int(nh * 0.84), int(nw * 0.955) : int(nw * 0.985)]
        else:
            b1 = hp_abs[int(nh * 0.14) : int(nh * 0.86), int(nw * 0.945) : int(nw * 0.982)]
            b2 = hp_abs[int(nh * 0.015) : int(nh * 0.045), int(nw * 0.72) : int(nw * 0.95)]

        border_vals = []
        if b1.size >= 40:
            border_vals.append(float(np.median(b1)))
        if b2.size >= 40:
            border_vals.append(float(np.median(b2)))
        border_hp_mad = min(border_vals) if border_vals else 0.0

        # Zone B: Smoothest 40% of interior 28x28 photo patches (isolates bokeh/solid areas cleanly)
        macro_gx = cv2.Sobel(blur_macro, cv2.CV_32F, 1, 0, ksize=3)
        macro_gy = cv2.Sobel(blur_macro, cv2.CV_32F, 0, 1, ksize=3)
        macro_mag = cv2.magnitude(macro_gx, macro_gy)

        y_start, y_end = int(nh * 0.14), int(nh * 0.78)
        x_start, x_end = int(nw * 0.18), int(nw * 0.88)
        patch_stats = []
        step = 28
        for py in range(y_start, max(y_start + step, y_end - step), step):
            for px in range(x_start, max(x_start + step, x_end - step), step):
                m_patch = macro_mag[py : py + step, px : px + step]
                if m_patch.size < 100:
                    continue
                macro_e = float(np.mean(m_patch))
                micro_e = float(np.mean(hp_abs[py : py + step, px : px + step]))
                cw_e = float(np.mean(cross_weave[py : py + step, px : px + step]))
                patch_stats.append((macro_e, micro_e, cw_e))

        if not patch_stats:
            return 0.0

        patch_stats.sort(key=lambda t: t[0])
        smooth_k = max(4, int(len(patch_stats) * 0.40))
        smoothest = patch_stats[:smooth_k]
        smooth_micro = float(np.median([t[1] for t in smoothest]))
        smooth_cross = float(np.median([t[2] for t in smoothest]))

        # Directional balance on the clean white border: real canvas weave has balanced X & Y threads,
        # whereas scanner streaks or printed edge lines are strongly 1-dimensional.
        if is_landscape:
            cw_b1 = cross_weave[int(nh * 0.945) : int(nh * 0.982), int(nw * 0.16) : int(nw * 0.86)]
            cw_b2 = cross_weave[int(nh * 0.16) : int(nh * 0.84), int(nw * 0.955) : int(nw * 0.985)]
        else:
            cw_b1 = cross_weave[int(nh * 0.14) : int(nh * 0.86), int(nw * 0.945) : int(nw * 0.982)]
            cw_b2 = cross_weave[int(nh * 0.015) : int(nh * 0.045), int(nw * 0.72) : int(nw * 0.95)]
        b_cw_vals = []
        if cw_b1.size >= 40:
            b_cw_vals.append(float(np.median(cw_b1)))
        if cw_b2.size >= 40:
            b_cw_vals.append(float(np.median(cw_b2)))
        border_cw_med = min(b_cw_vals) if b_cw_vals else 0.0

        s_border_hp = float(np.clip((border_hp_mad - 1.85) / 4.2, 0.0, 1.0))
        s_border_cw = float(np.clip((border_cw_med - 2.60) / 6.0, 0.0, 1.0))
        s_border = 0.50 * s_border_hp + 0.50 * s_border_cw

        s_interior = float(np.clip((smooth_micro - 2.40) / 4.8, 0.0, 1.0))
        s_cross = float(np.clip((smooth_cross - 3.60) / 6.8, 0.0, 1.0))
        interior_score = 0.45 * s_interior + 0.55 * s_cross

        # Mandatory white-border weave floor: genuine Canvas stock is woven edge-to-edge (including the white border!).
        # Smooth paper/cardboard Base cards have near-zero white-border weave and must NEVER pass on photo grain/pinstripes alone.
        if s_border < 0.28:
            return round(float(np.clip(s_border * 0.75, 0.0, 0.30)), 4)

        weave_score = float(np.sqrt(max(0.0, s_border * interior_score)))
        return round(float(np.clip(weave_score, 0.0, 1.0)), 4)
    except Exception:
        return 0.0


# ==============================================================================
# ALLEN & GINTER MINI / T206 PHYSICAL ASPECT-RATIO & A&G BACK CLASSIFIER SUITE
# ==============================================================================
_SUBSET_FORMAT_CACHE: dict[tuple[str, str], str] = {}
_BACK_EXEMPLAR_RGB_CACHE: dict[str, Optional[np.ndarray]] = {}


def _is_framed_mini_subset(subset_name: str) -> bool:
    u = f" {str(subset_name or '').upper()} "
    return "FRAMED" in u or "RIP CARD" in u or "FULL SIZE" in u or "FULL-SIZE" in u or "BOXLOADER" in u or "OVERSIZED" in u


def _is_ag_back_subset(subset_name: str) -> bool:
    u = str(subset_name or "").upper()
    c = norm(u)
    return "AGBACK" in c or "A&G BACK" in u or "A&G MAN BACK" in u or "AGMANBACK" in c


def _is_brooklyn_back_subset(subset_name: str) -> bool:
    return "BROOKLYN" in str(subset_name or "").upper()


def _is_no_number_subset(subset_name: str) -> bool:
    c = norm(subset_name)
    return "NONUMBER" in c or "NO NUMBER" in str(subset_name or "").upper()


def _is_black_border_subset(subset_name: str) -> bool:
    u = f" {str(subset_name or '').upper()} "
    return ("BLACK BORDER" in u or "MINI BLACK" in u or "BLACK MINI" in u) and "BROOKLYN" not in u


def _is_gold_border_subset(subset_name: str) -> bool:
    u = f" {str(subset_name or '').upper()} "
    return "GOLD BORDER" in u or "MINI GOLD" in u or "GOLD MINI" in u


def _is_ordinary_mini_subset(subset_name: str, set_name: str = "") -> bool:
    """Returns True for the plain unframed regular Mini subset (e.g., 'Mini', 'Base Mini', 'Mini Base')."""
    if _is_framed_mini_subset(subset_name):
        return False
    c = canonical_subset_key(subset_name or "", set_name)
    return c in ("MINI", "BASEMINI", "MINIBASE", "MINIS", "MINICARDS", "MINIEXTENDED", "EXTENDEDMINI")


def _classify_subset_physical_format(
    subset_name: str,
    set_name: str = "",
    template_catalog: Optional[dict] = None,
) -> str:
    """
    Classifies a checklist subset's true physical card size:
      - `'MINI'`     : Unframed Allen & Ginter Mini / T206 tobacco card (~1.47" x 2.625", aspect ~0.56)
      - `'STANDARD'` : Full-size trading card (~2.50" x 3.50", aspect ~0.714), including Framed Minis
    Checks explicit subset/set naming first, then inspects up to 3 `Reference_Library` JPEG headers
    (<0.1ms each, no pixel decode) so Mini-only inserts without the word 'Mini' are detected too!
    """
    sub_u = f" {str(subset_name or 'Base').upper()} "
    set_u = f" {str(set_name or '').upper()} "
    s_key = canonical_set_key(set_name)
    sub_canon = canonical_subset_key(subset_name or "Base", set_name)
    cache_k = (s_key, sub_canon)
    if cache_k in _SUBSET_FORMAT_CACHE:
        return _SUBSET_FORMAT_CACHE[cache_k]

    mini_max_asp = float(RUNTIME_CONFIG.get("mini_max_aspect_ratio", 0.635))
    fmt = "STANDARD"

    if _is_framed_mini_subset(sub_u):
        fmt = "STANDARD"
    elif "T206" in set_u or "TOPPS 206" in set_u or "T206" in sub_u or "TOBACCO" in sub_u:
        fmt = "MINI"
    elif " MINI" in sub_u or "MINI " in sub_u or sub_canon == "MINI":
        fmt = "MINI"
    elif sub_canon in ("BASE", "BASESET") or any(
        k in sub_u for k in ("CHROME", "FOIL FILIGREE", "HOT BOX", "SILVER PORTRAIT", "GLOSSY", "RELIC", "AUTOGRAPH")
    ):
        fmt = "STANDARD"
    elif template_catalog and s_key in template_catalog:
        set_tmpls = template_catalog.get(s_key, {})
        ratios = []
        for t_sub, t_bkt in set_tmpls.items():
            if not isinstance(t_bkt, dict) or canonical_subset_key(t_sub, set_name) != sub_canon:
                continue
            for c_list in (t_bkt.get("cards") or {}).values():
                if not c_list:
                    continue
                fp_s = c_list[0].get("front_path") or ""
                if fp_s and Path(fp_s).exists():
                    try:
                        with Image.open(fp_s) as im_hdr:
                            w_h, h_h = im_hdr.size
                        if min(w_h, h_h) > 40:
                            ratios.append(min(w_h, h_h) / float(max(w_h, h_h)))
                    except Exception:
                        pass
                if len(ratios) >= 3:
                    break
            if len(ratios) >= 3:
                break
        if ratios and float(np.median(ratios)) <= mini_max_asp:
            fmt = "MINI"

    _SUBSET_FORMAT_CACHE[cache_k] = fmt
    return fmt


def _is_unframed_mini_subset(subset_name: str, set_name: str = "", template_catalog: Optional[dict] = None) -> bool:
    return _classify_subset_physical_format(subset_name, set_name=set_name, template_catalog=template_catalog) == "MINI"


def _detect_card_format_geometry(
    front_img: Image.Image,
    back_img: Optional[Image.Image],
    front_box: tuple[int, int, int, int],
    back_box: Optional[tuple[int, int, int, int]] = None,
    card_size_override: str = "auto",
) -> dict:
    """
    Measures physical aspect ratio (`short_side / long_side`) from Front & Back crops + raw scans:
      - Standard trading card (2.50" x 3.50"): ~0.714 (typically 0.675 .. 0.755)
      - Allen & Ginter Mini / T206 (1.47" x 2.625"): ~0.560 (typically 0.515 .. 0.625)
    Completely DPI-independent and orientation-invariant (works for portrait & landscape scans).
    When `card_size_override` is explicitly `"mini"`, `"standard"`, or `"oversized"`, it
    synchronizes `is_mini` and `is_standard` so locked Minis are never penalized as Standard.
    """
    def _aspect_for_side(im: Optional[Image.Image], box: Optional[tuple[int, int, int, int]]) -> Optional[float]:
        if im is None:
            return None
        iw, ih = im.size
        raw_asp = min(iw, ih) / float(max(1, max(iw, ih)))
        if box is not None:
            bw = max(1, int(box[2]) - int(box[0]))
            bh = max(1, int(box[3]) - int(box[1]))
            box_area_frac = (bw * bh) / float(max(1, iw * ih))
            if box_area_frac >= 0.22:
                box_asp = min(bw, bh) / float(max(bw, bh))
                if raw_asp <= 0.635 and box_asp > raw_asp + 0.04:
                    return raw_asp
                return box_asp
        return raw_asp

    f_asp = _aspect_for_side(front_img, front_box)
    b_asp = _aspect_for_side(back_img, back_box)

    if f_asp is not None and b_asp is not None:
        if abs(f_asp - b_asp) <= 0.06:
            card_asp = 0.5 * (f_asp + b_asp)
        else:
            card_asp = min(f_asp, b_asp) if min(f_asp, b_asp) <= 0.62 else 0.5 * (f_asp + b_asp)
    else:
        card_asp = f_asp if f_asp is not None else (b_asp if b_asp is not None else 0.714)

    override_clean = str(card_size_override or "auto").strip().lower()
    mini_max = float(RUNTIME_CONFIG.get("mini_max_aspect_ratio", 0.635))
    std_min = float(RUNTIME_CONFIG.get("standard_min_aspect_ratio", 0.665))
    if override_clean == "mini":
        is_mini = True
        is_standard = False
        fmt_lbl = f"Mini(Locked):{card_asp:.2f}"
    elif override_clean == "standard":
        is_mini = False
        is_standard = True
        fmt_lbl = f"Std(Locked):{card_asp:.2f}"
    elif override_clean == "oversized":
        is_mini = False
        is_standard = False
        fmt_lbl = f"Oversized(Locked):{card_asp:.2f}"
    else:
        is_mini = bool(card_asp <= mini_max)
        is_standard = bool(card_asp >= std_min)
        fmt_lbl = f"Mini:{card_asp:.2f}" if is_mini else (f"Std:{card_asp:.2f}" if is_standard else f"Mid:{card_asp:.2f}")

    return {
        "front_aspect": round(float(f_asp or card_asp), 4),
        "back_aspect": round(float(b_asp or card_asp), 4),
        "card_aspect": round(float(card_asp), 4),
        "is_mini": is_mini,
        "is_standard": is_standard,
        "card_size_override": override_clean if override_clean in ("mini", "standard", "oversized") else "auto",
        "format_label": fmt_lbl,
    }


def _measure_black_border_score(front_crop_rgb: Optional[np.ndarray]) -> float:
    """Measures solid black outer-border coverage (0.0 .. 1.0) to identify Mini Black Border cards."""
    if front_crop_rgb is None or front_crop_rgb.size == 0:
        return 0.0
    try:
        small = cv2.resize(front_crop_rgb, (160, 256), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
        mask_b = np.zeros((256, 160), dtype=bool)
        mask_b[4:252, 4:156] = True
        mask_b[22:234, 18:142] = False
        v_ch = hsv[:, :, 2][mask_b]
        s_ch = hsv[:, :, 1][mask_b]
        dark_mask = (v_ch <= 62) & (s_ch <= 115)
        return round(float(np.mean(dark_mask)), 4)
    except Exception:
        return 0.0


def _measure_gold_border_front_score(front_crop_rgb: Optional[np.ndarray]) -> float:
    """Measures metallic gold/amber outer-border coverage on the Front (separates Mini Gold Border from cream Mini)."""
    if front_crop_rgb is None or front_crop_rgb.size == 0:
        return 0.0
    try:
        small = cv2.resize(front_crop_rgb, (160, 256), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
        lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB)
        mask_b = np.zeros((256, 160), dtype=bool)
        mask_b[4:252, 4:156] = True
        mask_b[22:234, 18:142] = False
        h = hsv[:, :, 0][mask_b]
        s = hsv[:, :, 1][mask_b]
        v = hsv[:, :, 2][mask_b]
        b_ch = lab[:, :, 2][mask_b]
        gold_mask = (h >= 12) & (h <= 34) & (s >= 65) & (v >= 85) & (b_ch >= 145)
        return round(float(np.mean(gold_mask)), 4)
    except Exception:
        return 0.0


def _analyze_ag_back_ocr_signals(back_ocr_lines: list[str], card_number: str = "") -> dict:
    """
    Inspects Back OCR text to distinguish Allen & Ginter back variants:
      - Standard Mini / Full-Size Back: player bio/stats lines ('BATS', 'THROWS', 'BORN', 'MAJOR LEAGUE')
      - Mini A&G Back: vintage ornate A&G ad ('WORLDS CHAMPIONS', 'RICHMOND', 'ORIGINAL PICTURE', etc.)
      - Mini Brooklyn Back: 'BROOKLYN', '237 36TH' ad + '/25'
      - Mini No Number: A&G back design with card number absent from back OCR
    """
    raw_blob = " ".join(str(x or "") for x in (back_ocr_lines or []))
    n_blob = norm(raw_blob)

    brooklyn_hits = sum(
        1 for tok in ("BROOKLYN", "23736TH", "36THST", "BROOKLYNNY", "THEBROOKLYN")
        if tok in n_blob
    )
    ag_ad_hits = sum(
        1 for tok in (
            "WORLDSCHAMPIONS", "WORLDCHAMPIONS", "RICHMONDVA", "RICHMONDVIRGINIA",
            "ORIGINALPICTURE", "CIGARETTES", "THISCARDISONEOF", "ALLENANDGINTER",
            "ALLENGINTERS", "GINTERS", "CHEROOTS", "SMOKINGTOBACCO", "FACTORYNO",
            "THEFAMOUS", "COLLECTALL",
        )
        if tok in n_blob
    )
    bio_stat_hits = sum(
        1 for tok in (
            "BATS", "THROWS", "BORN", "DRAFTED", "ACQUIRED", "MAJORLEAGUEBATTING",
            "MAJORLEAGUEPITCHING", "BATTINGRECORD", "PITCHINGRECORD", "HEIGHT", "WEIGHT",
            "CAREERTOTALS", "MLBTOTALS", "SEASONSTATS", "HOMERUNS", "RUNSBATTEDIN",
        )
        if tok in n_blob
    )

    cn_clean = norm(str(card_number or "").lstrip("#"))
    cn_on_back = bool(cn_clean and cn_clean != "0" and re.search(rf"(?<![A-Z0-9]){re.escape(cn_clean)}(?![A-Z0-9])", raw_blob.upper()))

    return {
        "has_brooklyn_text": brooklyn_hits >= 1,
        "has_ag_ad_text": (ag_ad_hits >= 1 and bio_stat_hits == 0) or (ag_ad_hits >= 2),
        "has_standard_bio_stats": bio_stat_hits >= 1,
        "ag_ad_hits": ag_ad_hits,
        "bio_stat_hits": bio_stat_hits,
        "card_number_on_back": cn_on_back,
    }


def _load_cached_back_exemplar_rgb(img_path_str: str) -> Optional[np.ndarray]:
    p_s = str(img_path_str or "").strip()
    if not p_s:
        return None
    if p_s in _BACK_EXEMPLAR_RGB_CACHE:
        return _BACK_EXEMPLAR_RGB_CACHE[p_s]
    p_obj = Path(p_s)
    if not p_obj.exists():
        _BACK_EXEMPLAR_RGB_CACHE[p_s] = None
        return None
    try:
        with Image.open(p_obj) as im:
            rgb = np.array(im.convert("RGB"))
        ih, iw = rgb.shape[:2]
        asp = min(ih, iw) / float(max(1, max(ih, iw)))
        is_land = iw > ih
        wh = ((356, 200) if is_land else (200, 356)) if asp <= 0.635 else ((356, 256) if is_land else (256, 356))
        resized = cv2.resize(rgb, wh, interpolation=cv2.INTER_AREA)
        if len(_BACK_EXEMPLAR_RGB_CACHE) > 800:
            _BACK_EXEMPLAR_RGB_CACHE.clear()
        _BACK_EXEMPLAR_RGB_CACHE[p_s] = resized
        return resized
    except Exception:
        _BACK_EXEMPLAR_RGB_CACHE[p_s] = None
        return None


def _compute_subset_group_back_similarity(
    scan_back_crop: Optional[np.ndarray],
    back_paths: list[str],
    max_samples: int = 8,
) -> Optional[float]:
    """
    Compares the scanned card's Back against up to `max_samples` exemplar `_B.jpg` files
    for a subset (crucial for Allen & Ginter where every `Mini A&G Back` or `Mini Brooklyn Back`
    shares the identical back design across the entire set!).
    """
    if scan_back_crop is None or scan_back_crop.size == 0 or not back_paths:
        return None
    sims = []
    for bp in back_paths[:max_samples]:
        ref_arr = _load_cached_back_exemplar_rgb(bp)
        if ref_arr is not None:
            sims.append(_compute_single_side_whole_image_similarity(scan_back_crop, ref_arr))
    if not sims:
        return None
    sims.sort(reverse=True)
    top_k = sims[: min(3, len(sims))]
    return round(float(np.mean(top_k)), 4)


def _extract_front_nameplate_ocr_lines(front_img: Image.Image, front_box: tuple[int, int, int, int]) -> list[str]:
    """Fast targeted Front nameplate OCR (bottom 30% + top 22% bands) to rescue A&G Back Mini identities."""
    try:
        fx1, fy1, fx2, fy2 = front_box
        f_crop = front_img.crop((fx1, fy1, max(fx1 + 40, fx2), max(fy1 + 40, fy2)))
        fw, fh = f_crop.size
        f_scale = min(1.0, 1100.0 / max(fw, fh))
        f_sm = f_crop.resize((max(80, int(fw * f_scale)), max(80, int(fh * f_scale))), Image.Resampling.BILINEAR)
        f_np = np.array(f_sm)
        sh = f_np.shape[0]
        lines = []
        for band in (f_np[int(sh * 0.68) :, :], f_np[: int(sh * 0.24), :]):
            if band.size == 0:
                continue
            lines.extend(_run_rapidocr_lines(band))
            lines.extend(_run_rapidocr_lines(255 - band))
        return lines
    except Exception:
        return []

_LEGACY_TMPL_FILENAME_RE = re.compile(
    r"^(?P<set>.+?)___(?P<subset>.+?)__(?P<cid>[A-Za-z0-9\-]+?)(?P<qual>[RS])?_(?P<side>Front|Back|F|B)\.jpe?g$",
    re.IGNORECASE,
)


def _crop_inner_card_for_id(
    img: Image.Image | np.ndarray,
    card_box: Optional[tuple[int, int, int, int]] = None,
    canonical_size: Optional[tuple[int, int]] = None,
) -> np.ndarray:
    """
    Fast, purely in-memory physical-card cropper for visual matching and border-color analysis.
    Strips dark scanner-mat / toploader margins around the card using hybrid 4-corner/3-edge
    perspective warp (when enabled) with bounding-box fallback, without ever modifying disk files.
    """
    if isinstance(img, Image.Image):
        arr = np.array(img.convert("RGB"))
    else:
        arr = np.asarray(img)
        if arr.ndim == 2:
            arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
        elif arr.ndim == 3 and arr.shape[2] == 4:
            arr = arr[:, :, :3]

    if arr.size == 0 or arr.ndim != 3:
        return arr

    h0, w0 = arr.shape[:2]
    if card_box is not None:
        x1, y1, x2, y2 = [int(v) for v in card_box]
        x1 = max(0, min(w0 - 1, x1))
        y1 = max(0, min(h0 - 1, y1))
        x2 = max(x1 + 1, min(w0, x2))
        y2 = max(y1 + 1, min(h0, y2))
        if (x2 - x1) >= 40 and (y2 - y1) >= 40:
            arr = arr[y1:y2, x1:x2]

    h, w = arr.shape[:2]
    if h < 48 or w < 48:
        if canonical_size is not None and arr.size > 0:
            return cv2.resize(arr, (int(canonical_size[0]), int(canonical_size[1])), interpolation=cv2.INTER_AREA)
        return arr

    scale = min(1.0, 400.0 / float(max(w, h)))
    sw = max(32, int(round(w * scale)))
    sh = max(32, int(round(h * scale)))
    small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA) if scale < 1.0 else arr
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)

    strip_x = max(2, int(round(sw * 0.03)))
    strip_y = max(2, int(round(sh * 0.03)))
    perim_mask = np.zeros((sh, sw), dtype=bool)
    perim_mask[:strip_y, :] = True
    perim_mask[-strip_y:, :] = True
    perim_mask[:, :strip_x] = True
    perim_mask[:, -strip_x:] = True

    bg_gray_med = float(np.median(gray[perim_mask]))
    bg_s_med = float(np.median(hsv[:, :, 1][perim_mask]))
    bg_v_med = float(np.median(hsv[:, :, 2][perim_mask]))

    # Perimeter is already bright/colored (no achromatic dark scanner mat to strip):
    # If `card_box` wasn't passed and outer perimeter is uniform pure-white scanner bed
    # (e.g. 5.5% uniform display crop), trim uniform outer white strips up to 10% per side.
    if (bg_v_med >= 78.0 and bg_gray_med >= 72.0) or (bg_v_med >= 68.0 and bg_s_med >= 42.0):
        if card_box is None and bg_gray_med >= 232.0 and bg_s_med <= 18.0:
            perim_std = float(np.std(gray[perim_mask]))
            if perim_std <= 12.0:
                non_white = (gray < (bg_gray_med - 14.0)) | (hsv[:, :, 1] > 28)
                col_occ_w = non_white.mean(axis=0)
                row_occ_w = non_white.mean(axis=1)
                vc_w = np.where(col_occ_w >= 0.25)[0]
                vr_w = np.where(row_occ_w >= 0.25)[0]
                if vc_w.size >= 10 and vr_w.size >= 10:
                    lx = int(vc_w[0])
                    rx = int(vc_w[-1]) + 1
                    ty = int(vr_w[0])
                    by = int(vr_w[-1]) + 1
                    max_trim_x = int(round(sw * 0.10))
                    max_trim_y = int(round(sh * 0.10))
                    if (
                        0 < lx <= max_trim_x
                        and 0 < (sw - rx) <= max_trim_x
                        and 0 < ty <= max_trim_y
                        and 0 < (sh - by) <= max_trim_y
                    ):
                        ox1 = max(0, int(round(lx / scale)))
                        oy1 = max(0, int(round(ty / scale)))
                        ox2 = min(w, int(round(rx / scale)))
                        oy2 = min(h, int(round(by / scale)))
                        if (ox2 - ox1) >= 48 and (oy2 - oy1) >= 48:
                            arr = arr[oy1:oy2, ox1:ox2]
        if canonical_size is not None:
            return cv2.resize(arr, (int(canonical_size[0]), int(canonical_size[1])), interpolation=cv2.INTER_AREA)
        return arr

    if bool(RUNTIME_CONFIG.get("enable_hybrid_card_warp", True)):
        try:
            from Core.card_geometry import detect_card_quad_hybrid, warp_card_to_canonical

            quad = detect_card_quad_hybrid(arr)
            if quad.method in ("hybrid_4edge", "hybrid_3edge_snap", "obb_onnx"):
                pts = quad.corners
                qx = pts[:, 0]
                qy = pts[:, 1]
                q_area = abs(0.5 * float(np.sum(qx * np.roll(qy, -1) - np.roll(qx, -1) * qy)))
                q_ratio = q_area / max(1.0, float(w * h))
                if 0.25 <= q_ratio <= 0.985:
                    return warp_card_to_canonical(arr, quad, out_size=canonical_size)
        except Exception:
            pass

    fg_thresh = max(45.0, bg_gray_med + 22.0)
    fg = ((gray.astype(np.float32) > fg_thresh) | (hsv[:, :, 1] > 40)).astype(np.uint8) * 255
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    k_open = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, k_close, iterations=1)
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, k_open, iterations=1)

    fg_bool = fg > 0
    col_occ = fg_bool.mean(axis=0)
    row_occ = fg_bool.mean(axis=1)
    valid_cols = np.where(col_occ >= 0.35)[0]
    valid_rows = np.where(row_occ >= 0.35)[0]
    if valid_cols.size < 10 or valid_rows.size < 10:
        return arr

    ix1_s = int(valid_cols[0])
    ix2_s = int(valid_cols[-1]) + 1
    iy1_s = int(valid_rows[0])
    iy2_s = int(valid_rows[-1]) + 1

    w_ratio = (ix2_s - ix1_s) / float(sw)
    h_ratio = (iy2_s - iy1_s) / float(sh)
    area_ratio = w_ratio * h_ratio
    trimmed_any = (ix1_s >= max(2, int(sw * 0.02))) or ((sw - ix2_s) >= max(2, int(sw * 0.02))) or (iy1_s >= max(2, int(sh * 0.02))) or ((sh - iy2_s) >= max(2, int(sh * 0.02)))

    if not trimmed_any or w_ratio < 0.45 or h_ratio < 0.45 or area_ratio < 0.25:
        return arr

    ox1 = max(0, int(round(ix1_s / scale)))
    oy1 = max(0, int(round(iy1_s / scale)))
    ox2 = min(w, int(round(ix2_s / scale)))
    oy2 = min(h, int(round(iy2_s / scale)))
    if (ox2 - ox1) < 32 or (oy2 - oy1) < 32:
        return arr
    return arr[oy1:oy2, ox1:ox2]


def _coerce_id_crop_rgb(img: Image.Image | np.ndarray) -> np.ndarray:
    """Coerces an already-cropped PIL Image or ndarray into a contiguous RGB uint8 array without re-cropping."""
    if isinstance(img, Image.Image):
        return np.ascontiguousarray(img.convert("RGB"), dtype=np.uint8)
    arr = np.asarray(img)
    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        arr_f = arr.astype(np.float32)
        if arr_f.size > 0 and float(arr_f.max()) <= 1.0:
            arr_f = arr_f * 255.0
        arr = np.clip(np.round(arr_f), 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr, dtype=np.uint8)


def _extract_border_ring_color_stats(
    img: Image.Image | np.ndarray,
    card_box: Optional[tuple[int, int, int, int]] = None,
    already_cropped: bool = False,
    holder_type: str = "auto",
) -> dict:
    """
    Isolates the inner physical card first (stripping clear plastic toploader / penny-sleeve margins)
    and samples the outer 3%-9% physical card border ring in HSV & CIELAB space, plus LAB/HSV
    histograms, metallic foil specular variance, refractor rainbow dispersion, and crackle/diamante texture.
    """
    raw_crop_rgb = _coerce_id_crop_rgb(img) if already_cropped else _crop_inner_card_for_id(img, card_box=card_box)
    if raw_crop_rgb is None or raw_crop_rgb.size == 0:
        return {
            "mean_h": 0.0, "mean_s": 0.0, "p75_s": 0.0, "mean_v": 0.0,
            "mean_l": 225.0, "mean_a": 128.0, "mean_b": 128.0,
            "mean_chroma": 0.0, "lab_vec": np.array([225.0, 128.0, 128.0], dtype=np.float32),
            "lab_hist_vec": np.zeros(76, dtype=np.float32),
            "foil_specular": 0.0, "holo_dispersion": 0.0, "crackle_texture": 0.0,
            "holder_stripped": False,
            "dominant_color": "neutral",
        }

    used_tl_locator = False
    try:
        from Core.parallel_inference import locate_inner_card_in_toploader

        tl_loc = locate_inner_card_in_toploader(raw_crop_rgb, holder_type=holder_type)
        if tl_loc["is_toploader"]:
            crop_rgb = tl_loc["inner_crop_rgb"]
            holder_stripped = True
            used_tl_locator = True
        else:
            from Core.neural_vision import strip_holder_glare_to_inner_card

            crop_rgb, holder_stripped = strip_holder_glare_to_inner_card(raw_crop_rgb, holder_hint=holder_type)
    except Exception:
        crop_rgb, holder_stripped = raw_crop_rgb, False

    h_c, w_c = crop_rgb.shape[:2]
    target_wh = (280, 200) if w_c > h_c else (200, 280)
    sm = cv2.resize(crop_rgb, target_wh, interpolation=cv2.INTER_AREA)
    sh, sw = sm.shape[:2]

    # Sample strictly at 0.8%–3.3% inside located inner card edge on TL scans (3%–8% on standard crops)
    if used_tl_locator:
        o_y = max(2, int(round(sh * 0.008)))
        o_x = max(2, int(round(sw * 0.008)))
        i_y = max(o_y + 3, int(round(sh * 0.033)))
        i_x = max(o_x + 3, int(round(sw * 0.033)))
    else:
        o_y = max(2, int(round(sh * 0.03)))
        o_x = max(2, int(round(sw * 0.03)))
        i_y = max(o_y + 2, int(round(sh * 0.09)))
        i_x = max(o_x + 2, int(round(sw * 0.09)))

    ring_mask = np.zeros((sh, sw), dtype=bool)
    ring_mask[o_y : sh - o_y, o_x : sw - o_x] = True
    ring_mask[i_y : sh - i_y, i_x : sw - i_x] = False
    ring_u8 = ring_mask.astype(np.uint8)

    hsv_u8 = cv2.cvtColor(sm, cv2.COLOR_RGB2HSV)
    lab_u8 = cv2.cvtColor(sm, cv2.COLOR_RGB2LAB)
    gray_f = cv2.cvtColor(sm, cv2.COLOR_RGB2GRAY).astype(np.float32)
    hsv = hsv_u8.astype(np.float32)
    lab = lab_u8.astype(np.float32)

    h_vals = hsv[:, :, 0][ring_mask]
    s_vals = hsv[:, :, 1][ring_mask]
    v_vals = hsv[:, :, 2][ring_mask]
    l_vals = lab[:, :, 0][ring_mask]
    a_vals = lab[:, :, 1][ring_mask]
    b_vals = lab[:, :, 2][ring_mask]

    mean_s = float(np.mean(s_vals))
    p75_s = float(np.percentile(s_vals, 75))
    mean_v = float(np.mean(v_vals))
    mean_l = float(np.mean(l_vals))
    mean_a = float(np.mean(a_vals))
    mean_b = float(np.mean(b_vals))
    chroma_vals = np.sqrt((a_vals - 128.0) ** 2 + (b_vals - 128.0) ** 2)
    mean_chroma = float(np.mean(chroma_vals))

    # Normalized LAB + HSV border-ring histogram for direct Set Library parallel ref comparison
    l_h = cv2.calcHist([lab_u8], [0], ring_u8, [12], [0, 256]).flatten()
    a_h = cv2.calcHist([lab_u8], [1], ring_u8, [20], [0, 256]).flatten()
    b_h = cv2.calcHist([lab_u8], [2], ring_u8, [20], [0, 256]).flatten()
    hue_h = cv2.calcHist([hsv_u8], [0], ring_u8, [24], [0, 180]).flatten()
    hist_cat = np.concatenate([l_h * 0.55, a_h * 1.35, b_h * 1.35, hue_h * 1.25]).astype(np.float32)
    hn = float(np.linalg.norm(hist_cat))
    lab_hist_vec = (hist_cat / hn) if hn > 1e-6 else hist_cat

    # Metallic foil specular variance, refractor rainbow hue dispersion, & crackle/diamante texture
    foil_specular = float(np.clip((float(np.percentile(v_vals, 95)) - float(np.percentile(v_vals, 50))) / 95.0, 0.0, 1.0))
    hue_bins, _ = np.histogram(h_vals[s_vals >= 28.0], bins=18, range=(0.0, 180.0))
    hue_tot = float(np.sum(hue_bins))
    if hue_tot >= 12.0:
        hp = hue_bins.astype(np.float32) / hue_tot
        hp = hp[hp > 0.0]
        holo_dispersion = float(-np.sum(hp * np.log2(hp)) / np.log2(18.0))
    else:
        holo_dispersion = 0.0
    lap_ring = np.abs(cv2.Laplacian(gray_f, cv2.CV_32F, ksize=3))[ring_mask]
    crackle_texture = float(np.clip(float(np.percentile(lap_ring, 90)) / 85.0, 0.0, 1.0)) if lap_ring.size else 0.0

    # Circular-safe hue mean weighted by saturation so low-sat pixels don't skew hue
    sat_w = np.maximum(s_vals, 1.0)
    angles_rad = (h_vals * 2.0) * (np.pi / 180.0)
    mean_ang = float(np.arctan2(np.sum(sat_w * np.sin(angles_rad)), np.sum(sat_w * np.cos(angles_rad))))
    if mean_ang < 0:
        mean_ang += 2.0 * np.pi
    mean_h = (mean_ang * 180.0 / np.pi) * 0.5

    dom_color = "neutral"
    if mean_v < 58.0 and mean_s < 85.0:
        dom_color = "black"
    elif mean_s >= 42.0 and mean_chroma >= 18.0:
        if 17.0 <= mean_h <= 38.0 and mean_b >= 145.0:
            dom_color = "yellow_gold"
        elif 8.0 <= mean_h < 17.0:
            dom_color = "orange"
        elif 85.0 <= mean_h <= 128.0:
            dom_color = "blue"
        elif 40.0 <= mean_h < 85.0:
            dom_color = "green"
        elif 128.0 < mean_h <= 155.0:
            dom_color = "purple"
        elif mean_h <= 8.0 or mean_h > 155.0:
            dom_color = "red_pink"

    return {
        "mean_h": round(mean_h, 2),
        "mean_s": round(mean_s, 2),
        "p75_s": round(p75_s, 2),
        "mean_v": round(mean_v, 2),
        "mean_l": round(mean_l, 2),
        "mean_a": round(mean_a, 2),
        "mean_b": round(mean_b, 2),
        "mean_chroma": round(mean_chroma, 2),
        "lab_vec": np.array([mean_l, mean_a, mean_b], dtype=np.float32),
        "lab_hist_vec": lab_hist_vec,
        "foil_specular": round(foil_specular, 4),
        "holo_dispersion": round(holo_dispersion, 4),
        "crackle_texture": round(crackle_texture, 4),
        "holder_stripped": bool(holder_stripped),
        "dominant_color": dom_color,
    }


_BORDER_COLOR_KEYWORDS: dict[str, tuple[str, ...]] = {
    "yellow_gold": ("YELLOW", "GOLD", "CANARY", "AMBER", "CHAMPAGNE", "SPARKLE"),
    "blue": ("BLUE", "AQUA", "CYAN", "SAPPHIRE", "SKY", "ROYAL", "NAVY", "TEAL", "ICE", "POWDER"),
    "red_pink": ("RED", "PINK", "ROSE", "MAGENTA", "CRIMSON", "RUBY", "CORAL", "FUCHSIA"),
    "green": ("GREEN", "EMERALD", "LIME", "KELLY", "MINT", "FOREST"),
    "orange": ("ORANGE", "TANGERINE", "COPPER", "BRONZE"),
    "purple": ("PURPLE", "VIOLET", "LAVENDER", "PLUM", "AMETHYST"),
    "black": ("BLACK", "ONYX", "CHARCOAL", "NEGATIVE"),
}


def score_border_ring_parallel(
    scan_front: Image.Image | np.ndarray,
    subset_name: str,
    base_ref: Optional[Image.Image | np.ndarray] = None,
    candidate_ref: Optional[Image.Image | np.ndarray] = None,
    card_box: Optional[tuple[int, int, int, int]] = None,
    scan_already_cropped: bool = False,
    refs_already_cropped: bool = False,
    is_insert_family: bool = False,
    is_canonical_insert_root: bool = False,
) -> dict:
    """
    Compares the outer 5%-14% perimeter ring of the inner-cropped front card against
    Base (or canonical Insert root, or neutral paper baseline) and an optional candidate reference.
    """
    scan_st = _extract_border_ring_color_stats(scan_front, card_box=card_box, already_cropped=scan_already_cropped)
    has_explicit_base_ref = base_ref is not None
    if base_ref is not None:
        base_st = _extract_border_ring_color_stats(base_ref, already_cropped=refs_already_cropped)
    else:
        base_st = {
            "mean_h": 0.0, "mean_s": 12.0, "p75_s": 18.0, "mean_v": 230.0,
            "mean_l": 225.0, "mean_a": 128.0, "mean_b": 128.0,
            "mean_chroma": 6.0, "lab_vec": np.array([225.0, 128.0, 128.0], dtype=np.float32),
            "dominant_color": "neutral",
        }

    delta_e_vs_base = float(np.linalg.norm(scan_st["lab_vec"] - base_st["lab_vec"]))
    chroma_delta = float(scan_st["mean_chroma"] - base_st["mean_chroma"])
    # On non-Base Insert families without an explicit insert-root reference, full-bleed insert graphics
    # naturally carry color at the perimeter — do NOT mistake normal insert art for a colored border!
    if is_insert_family and not has_explicit_base_ref:
        is_colored_border = False
    else:
        is_colored_border = bool(scan_st["mean_s"] >= 42.0 and scan_st["mean_chroma"] >= 18.0 and delta_e_vs_base >= 16.0)

    ring_sim: Optional[float] = None
    hist_sim: Optional[float] = None
    if candidate_ref is not None:
        cand_st = _extract_border_ring_color_stats(candidate_ref, already_cropped=refs_already_cropped)
        de_cand = float(np.linalg.norm(scan_st["lab_vec"] - cand_st["lab_vec"]))
        sat_diff = abs(scan_st["mean_s"] - cand_st["mean_s"]) / 255.0
        de_sim = float(np.clip(1.0 - (de_cand / 95.0) - 0.25 * sat_diff, 0.0, 1.0))
        q_hv = scan_st.get("lab_hist_vec")
        r_hv = cand_st.get("lab_hist_vec")
        if isinstance(q_hv, np.ndarray) and isinstance(r_hv, np.ndarray) and q_hv.shape == r_hv.shape and q_hv.size > 0:
            hist_sim = float(np.clip(float(np.dot(q_hv, r_hv)), 0.0, 1.0))
            ring_sim = float(np.clip(0.55 * de_sim + 0.45 * hist_sim, 0.0, 1.0))
        else:
            ring_sim = de_sim

    sub_up = str(subset_name or "Base").strip().upper()
    is_base = sub_up in ("", "BASE", "BASE SET") or sub_up.startswith("BASE ")
    dom_col = scan_st["dominant_color"]

    matched_color_kw = False
    contradict_color_kw = False
    for col_key, kws in _BORDER_COLOR_KEYWORDS.items():
        if any(kw in sub_up for kw in kws):
            if dom_col == col_key:
                matched_color_kw = True
            elif (is_colored_border or (is_insert_family and scan_st["mean_s"] >= 35.0)) and dom_col not in ("neutral", col_key):
                contradict_color_kw = True

    score_delta = 0.0
    reason = ""
    if is_base or is_canonical_insert_root:
        if is_colored_border and (is_canonical_insert_root or base_st["dominant_color"] == "neutral"):
            score_delta = -min(0.14, 0.06 + (delta_e_vs_base - 16.0) * 0.002)
            reason = f"BdrRingOpposeBase({dom_col},dE={delta_e_vs_base:.1f})"
    else:
        if matched_color_kw and is_colored_border:
            score_delta += 0.13
            reason = f"BdrRingMatch({dom_col})"
        elif contradict_color_kw:
            score_delta -= 0.11
            reason = f"BdrRingMismatch(got={dom_col})"
        elif is_insert_family and not is_colored_border and any(kw in sub_up for kws in _BORDER_COLOR_KEYWORDS.values() for kw in kws):
            # Colored insert-parallel candidate lacking border delta over canonical insert
            score_delta -= 0.05
            reason = "InsertNoBorderDelta"

        if ring_sim is not None:
            if ring_sim >= 0.80 and (is_colored_border or (is_insert_family and delta_e_vs_base >= 12.0 and ring_sim >= 0.88)):
                score_delta += 0.04
                reason = f"{reason}+RefRing({ring_sim:.2f})".strip("+")
            elif ring_sim < 0.50:
                score_delta -= 0.08
                reason = f"{reason}+RefRingLow({ring_sim:.2f})".strip("+")

    return {
        "score_delta": round(float(score_delta), 4),
        "is_colored_border": is_colored_border,
        "dominant_color": dom_col,
        "delta_e_vs_base": round(delta_e_vs_base, 2),
        "chroma_delta": round(chroma_delta, 2),
        "ring_sim": round(ring_sim, 4) if ring_sim is not None else None,
        "reason": reason,
    }


def _compute_visual_feature_vector(
    img: Image.Image,
    card_box: Optional[tuple[int, int, int, int]] = None,
    pre_cropped_rgb: Optional[Image.Image | np.ndarray] = None,
) -> np.ndarray:
    crop_rgb = (
        _coerce_id_crop_rgb(pre_cropped_rgb)
        if pre_cropped_rgb is not None
        else _crop_inner_card_for_id(img, card_box=card_box)
    )
    small_rgb = cv2.resize(crop_rgb, (128, 176), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2HSV)
    lab = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2LAB).astype(np.float32) / 255.0
    gray = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2GRAY)

    mask_border = np.ones((176, 128), dtype=np.uint8)
    mask_border[24:152, 18:110] = 0

    hist_border_h = cv2.calcHist([hsv], [0], mask_border, [24], [0, 180]).flatten()
    hist_border_s = cv2.calcHist([hsv], [1], mask_border, [16], [0, 256]).flatten()
    hist_border_v = cv2.calcHist([hsv], [2], mask_border, [16], [0, 256]).flatten()
    border_vec = np.concatenate([hist_border_h * 1.4, hist_border_s * 1.2, hist_border_v * 1.0]).astype(np.float32)
    b_norm = float(np.linalg.norm(border_vec))
    if b_norm > 1e-6:
        border_vec /= b_norm

    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
    eq_gray = clahe.apply(gray)
    struct_thumb = cv2.resize(eq_gray, (24, 34), interpolation=cv2.INTER_AREA).astype(np.float32).flatten() / 255.0
    struct_thumb -= float(np.mean(struct_thumb))
    s_norm = float(np.linalg.norm(struct_thumb))
    if s_norm > 1e-6:
        struct_thumb /= s_norm

    sobel_x = cv2.Sobel(eq_gray, cv2.CV_32F, 1, 0, ksize=3)
    sobel_y = cv2.Sobel(eq_gray, cv2.CV_32F, 0, 1, ksize=3)
    edge_mag = cv2.magnitude(sobel_x, sobel_y)
    edge_thumb = cv2.resize(edge_mag, (24, 34), interpolation=cv2.INTER_AREA).flatten()
    e_norm = float(np.linalg.norm(edge_thumb))
    if e_norm > 1e-6:
        edge_thumb /= e_norm

    interior_lab = lab[18:158, 14:114, :]
    lab_grid = cv2.resize(interior_lab, (12, 16), interpolation=cv2.INTER_AREA).flatten()
    l_norm = float(np.linalg.norm(lab_grid))
    if l_norm > 1e-6:
        lab_grid /= l_norm

    vec = np.concatenate([
        border_vec * 0.90,
        struct_thumb * 1.35,
        edge_thumb * 1.15,
        lab_grid * 1.25,
    ]).astype(np.float32)

    norm_val = float(np.linalg.norm(vec))
    return vec / norm_val if norm_val > 1e-6 else vec


def _compute_single_side_whole_image_similarity(
    scan_crop_rgb: np.ndarray,
    tmpl_rgb: np.ndarray,
) -> float:
    s_is_land = scan_crop_rgb.shape[1] > scan_crop_rgb.shape[0]
    t_is_land = tmpl_rgb.shape[1] > tmpl_rgb.shape[0]
    # If a TCDB reference template was uploaded sideways relative to our upright scan, test both 90° rotations
    if s_is_land != t_is_land:
        best_rot = 0.0
        for rot_code in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE):
            t_rot = cv2.rotate(tmpl_rgb, rot_code)
            sc_r = _compute_single_side_whole_image_similarity(scan_crop_rgb, t_rot)
            if sc_r > best_rot:
                best_rot = sc_r
        return best_rot

    s_asp = min(scan_crop_rgb.shape[0], scan_crop_rgb.shape[1]) / float(max(1, max(scan_crop_rgb.shape[0], scan_crop_rgb.shape[1])))
    t_asp = min(tmpl_rgb.shape[0], tmpl_rgb.shape[1]) / float(max(1, max(tmpl_rgb.shape[0], tmpl_rgb.shape[1])))
    mini_max_asp = float(RUNTIME_CONFIG.get("mini_max_aspect_ratio", 0.635))
    both_mini = (s_asp <= mini_max_asp and t_asp <= mini_max_asp + 0.03)
    if both_mini:
        target_wh = (356, 200) if s_is_land else (200, 356)
    else:
        target_wh = (356, 256) if s_is_land else (256, 356)
    s_256 = cv2.resize(scan_crop_rgb, target_wh, interpolation=cv2.INTER_AREA)
    t_256 = cv2.resize(tmpl_rgb, target_wh, interpolation=cv2.INTER_AREA)

    s_g64 = cv2.GaussianBlur(cv2.cvtColor(s_256, cv2.COLOR_RGB2GRAY), (3, 3), 0)
    t_g64 = cv2.GaussianBlur(cv2.cvtColor(t_256, cv2.COLOR_RGB2GRAY), (3, 3), 0)
    s_f = cv2.resize(s_g64, (64, 88), interpolation=cv2.INTER_AREA).astype(np.float32)
    t_f = cv2.resize(t_g64, (64, 88), interpolation=cv2.INTER_AREA).astype(np.float32)
    s_f -= float(np.mean(s_f))
    t_f -= float(np.mean(t_f))
    denom_zncc = float(np.linalg.norm(s_f) * np.linalg.norm(t_f))
    zncc_raw = float(np.sum(s_f * t_f) / denom_zncc) if denom_zncc > 1e-6 else 0.0
    zncc_sim = float(np.clip((zncc_raw + 1.0) * 0.5, 0.0, 1.0))

    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
    s_eq = clahe.apply(cv2.resize(cv2.cvtColor(s_256, cv2.COLOR_RGB2GRAY), (128, 176), interpolation=cv2.INTER_AREA)).astype(np.float32)
    t_eq = clahe.apply(cv2.resize(cv2.cvtColor(t_256, cv2.COLOR_RGB2GRAY), (128, 176), interpolation=cv2.INTER_AREA)).astype(np.float32)

    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    mu1 = cv2.GaussianBlur(s_eq, (7, 7), 1.5)
    mu2 = cv2.GaussianBlur(t_eq, (7, 7), 1.5)
    mu1_sq = mu1 * mu1
    mu2_sq = mu2 * mu2
    mu1_mu2 = mu1 * mu2
    sigma1_sq = cv2.GaussianBlur(s_eq * s_eq, (7, 7), 1.5) - mu1_sq
    sigma2_sq = cv2.GaussianBlur(t_eq * t_eq, (7, 7), 1.5) - mu2_sq
    sigma12 = cv2.GaussianBlur(s_eq * t_eq, (7, 7), 1.5) - mu1_mu2
    ssim_map = ((2.0 * mu1_mu2 + c1) * (2.0 * sigma12 + c2)) / ((mu1_sq + mu2_sq + c1) * (sigma1_sq + sigma2_sq + c2))
    ssim_sim = float(np.clip((float(np.mean(ssim_map)) + 1.0) * 0.5, 0.0, 1.0))

    s_lab = cv2.resize(cv2.cvtColor(s_256, cv2.COLOR_RGB2LAB), (32, 44), interpolation=cv2.INTER_AREA).astype(np.float32)
    t_lab = cv2.resize(cv2.cvtColor(t_256, cv2.COLOR_RGB2LAB), (32, 44), interpolation=cv2.INTER_AREA).astype(np.float32)
    weights = np.array([0.45, 1.35, 1.35], dtype=np.float32)
    s_w = (s_lab * weights).flatten()
    t_w = (t_lab * weights).flatten()
    s_w -= float(np.mean(s_w))
    t_w -= float(np.mean(t_w))
    denom_lab = float(np.linalg.norm(s_w) * np.linalg.norm(t_w))
    lab_raw = float(np.sum(s_w * t_w) / denom_lab) if denom_lab > 1e-6 else 0.0
    lab_sim = float(np.clip((lab_raw + 1.0) * 0.5, 0.0, 1.0))

    blended = 0.40 * zncc_sim + 0.35 * ssim_sim + 0.25 * lab_sim
    return round(float(np.clip(blended, 0.0, 1.0)), 4)


_LAZY_BORDER_SIG_CACHE: dict[str, Optional[np.ndarray]] = {}
_BORDER_SIG_CACHE_FILE = FEATURE_CACHE_FILE.parent / "parallel_border_sigs_v24.pkl"
_BORDER_SIG_DISK_LOADED = False
_BORDER_SIG_DIRTY_CNT = 0


def _ensure_border_sig_cache_loaded():
    global _BORDER_SIG_DISK_LOADED
    if _BORDER_SIG_DISK_LOADED:
        return
    _BORDER_SIG_DISK_LOADED = True
    if _BORDER_SIG_CACHE_FILE.exists():
        try:
            with open(_BORDER_SIG_CACHE_FILE, "rb") as f:
                loaded = pickle.load(f)
            if isinstance(loaded, dict):
                _LAZY_BORDER_SIG_CACHE.update(loaded)
        except Exception:
            pass


def _flush_border_sig_cache(force: bool = False):
    global _BORDER_SIG_DIRTY_CNT
    if not force and _BORDER_SIG_DIRTY_CNT < 25:
        return
    _BORDER_SIG_DIRTY_CNT = 0
    try:
        trimmed = dict(list(_LAZY_BORDER_SIG_CACHE.items())[-4000:])
        def _dump_border_sig(tmp_p: Path):
            with open(tmp_p, "wb") as f:
                pickle.dump(trimmed, f, protocol=pickle.HIGHEST_PROTOCOL)
        atomic_write_bytes(_BORDER_SIG_CACHE_FILE, _dump_border_sig)
    except Exception:
        pass


def _compute_border_foil_signature(crop_rgb: np.ndarray) -> np.ndarray:
    """
    Extracts an L2-normalized outer-border color & foil-finish texture signature
    designed to distinguish similar parallels (e.g., Purple Holo Foil vs. Purple Rainbow Foil
    vs. Purple Diamante vs. Base) even when comparing across different players in the same parallel.
    """
    small_rgb = cv2.resize(crop_rgb, (160, 224), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2HSV)
    lab = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2LAB)
    gray = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2GRAY)

    # Outer 12% perimeter border band (where foil color & pattern dominate)
    mask_border = np.ones((224, 160), dtype=np.uint8)
    mask_border[26:198, 20:140] = 0

    h_hist = cv2.calcHist([hsv], [0], mask_border, [36], [0, 180]).flatten().astype(np.float32)
    s_hist = cv2.calcHist([hsv], [1], mask_border, [20], [0, 256]).flatten().astype(np.float32)
    v_hist = cv2.calcHist([hsv], [2], mask_border, [16], [0, 256]).flatten().astype(np.float32)
    a_hist = cv2.calcHist([lab], [1], mask_border, [20], [0, 256]).flatten().astype(np.float32)
    b_hist = cv2.calcHist([lab], [2], mask_border, [20], [0, 256]).flatten().astype(np.float32)

    for arr in (h_hist, s_hist, v_hist, a_hist, b_hist):
        n_v = float(np.linalg.norm(arr))
        if n_v > 1e-6:
            arr /= n_v

    # High-frequency foil-sparkle / holo texture features on the border band
    sx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    sy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad_mag = cv2.magnitude(sx, sy)
    lap_abs = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
    border_bool = mask_border.astype(bool)

    grad_vals = np.clip(grad_mag[border_bool], 0.0, 255.0)
    lap_vals = np.clip(lap_abs[border_bool], 0.0, 255.0)
    g_hist, _ = np.histogram(grad_vals, bins=16, range=(0.0, 255.0))
    l_hist, _ = np.histogram(lap_vals, bins=12, range=(0.0, 255.0))
    tex_vec = np.concatenate([g_hist.astype(np.float32), l_hist.astype(np.float32)])
    t_norm = float(np.linalg.norm(tex_vec))
    if t_norm > 1e-6:
        tex_vec /= t_norm

    # Saturation-vs-luminance energy summary (distinguishes matte paper vs rainbow vs holo foil)
    s_border = hsv[:, :, 1][border_bool].astype(np.float32) / 255.0
    v_border = hsv[:, :, 2][border_bool].astype(np.float32) / 255.0
    stats_vec = np.array([
        float(np.mean(s_border)),
        float(np.std(s_border)),
        float(np.percentile(s_border, 90)),
        float(np.mean(v_border)),
        float(np.std(v_border)),
        float(np.mean(grad_vals) / 255.0),
        float(np.std(grad_vals) / 255.0),
        float(np.mean(lap_vals) / 255.0),
    ], dtype=np.float32)
    st_norm = float(np.linalg.norm(stats_vec))
    if st_norm > 1e-6:
        stats_vec /= st_norm

    sig = np.concatenate([
        h_hist * 1.45,
        s_hist * 1.25,
        v_hist * 0.85,
        a_hist * 1.35,
        b_hist * 1.35,
        tex_vec * 1.30,
        stats_vec * 1.10,
    ]).astype(np.float32)
    total_norm = float(np.linalg.norm(sig))
    return sig / total_norm if total_norm > 1e-6 else sig


def _get_lazy_border_foil_signature(img_path_str: str) -> Optional[np.ndarray]:
    global _BORDER_SIG_DIRTY_CNT
    _ensure_border_sig_cache_loaded()
    p_str = str(img_path_str or "").strip()
    if not p_str:
        return None
    if p_str in _LAZY_BORDER_SIG_CACHE:
        return _LAZY_BORDER_SIG_CACHE[p_str]
    p_obj = Path(p_str)
    if not p_obj.exists():
        return None
    try:
        with Image.open(p_obj) as im:
            sig = _compute_border_foil_signature(np.array(im.convert("RGB")))
        _LAZY_BORDER_SIG_CACHE[p_str] = sig
        _BORDER_SIG_DIRTY_CNT += 1
        _flush_border_sig_cache(force=False)
        return sig
    except Exception:
        return None


def invalidate_image_caches(img_path: Path | str) -> None:
    """Invalidates in-memory lazy visual vector, border-sig, and neural embedding caches for `img_path`."""
    p_raw = str(img_path or "").strip()
    if not p_raw:
        return
    candidates = {p_raw, p_raw.lower()}
    try:
        p_obj = Path(p_raw)
        candidates.add(str(p_obj))
        candidates.add(str(p_obj).lower())
        p_res = str(p_obj.resolve())
        candidates.add(p_res)
        candidates.add(p_res.lower())
    except Exception:
        pass
    for cache_dict in (_LAZY_VEC_CACHE, _LAZY_BORDER_SIG_CACHE):
        for k in list(cache_dict.keys()):
            if k in candidates or k.lower() in candidates:
                cache_dict.pop(k, None)
    try:
        invalidate_neural_image_cache(p_raw)
    except Exception:
        pass


def invalidate_all_visual_caches(
    reason: str = "",
    changed_sets: Optional[list[str]] = None,
    purge_disk_caches: bool = True,
) -> dict:
    """
    Invalidates all in-memory (and optionally disk) visual matching & template caches
    after TCDB reference image downloads or batch commits:
      - `_MEM_TEMPLATE_CACHE`
      - `_LAZY_VEC_CACHE`
      - `_LAZY_BORDER_SIG_CACHE` (and `_BORDER_SIG_DISK_LOADED`)
      - `_SET_PEER_PATHS_CACHE`, `_CAND_REF_RGB_CACHE`, `_SHARED_ZS_INFERENCER` via `clear_zeroshot_caches()`
      - Disk caches: `FEATURE_CACHE_FILE` and `_BORDER_SIG_CACHE_FILE` (pruned by `changed_sets` or removed)
      - Delegates to `Core.neural_vision.invalidate_neural_caches(...)` safely.
    """
    global _MEM_TEMPLATE_CACHE, _BORDER_SIG_DISK_LOADED, _BORDER_SIG_DIRTY_CNT

    norm_sets = [str(s or "").strip() for s in (changed_sets or []) if str(s or "").strip()]
    canon_set_keys = {canonical_set_key(s) for s in norm_sets if s}
    lower_set_tokens = {s.lower() for s in norm_sets if s}

    cleared_memory: list[str] = []
    purged_disk: list[str] = []

    if _MEM_TEMPLATE_CACHE is not None:
        _MEM_TEMPLATE_CACHE = None
        cleared_memory.append("_MEM_TEMPLATE_CACHE")
    else:
        cleared_memory.append("_MEM_TEMPLATE_CACHE")

    _LAZY_VEC_CACHE.clear()
    cleared_memory.append("_LAZY_VEC_CACHE")

    _LAZY_BORDER_SIG_CACHE.clear()
    _BORDER_SIG_DISK_LOADED = False
    _BORDER_SIG_DIRTY_CNT = 0
    cleared_memory.append("_LAZY_BORDER_SIG_CACHE")

    try:
        _SUBSET_FORMAT_CACHE.clear()
        cleared_memory.append("_SUBSET_FORMAT_CACHE")
    except Exception:
        pass

    try:
        clear_zeroshot_caches()
        cleared_memory.extend([
            "_SET_PEER_PATHS_CACHE",
            "_CAND_REF_RGB_CACHE",
            "_SHARED_ZS_INFERENCER",
            "_SHARED_PATCH_EXTRACTORS",
        ])
    except Exception:
        pass

    if purge_disk_caches:
        # 1. FEATURE_CACHE_FILE (prune changed sets or unlink)
        try:
            if FEATURE_CACHE_FILE.exists():
                if not canon_set_keys:
                    FEATURE_CACHE_FILE.unlink(missing_ok=True)
                    purged_disk.append(FEATURE_CACHE_FILE.name)
                else:
                    pruned_ok = False
                    try:
                        with open(FEATURE_CACHE_FILE, "rb") as f:
                            cached = pickle.load(f)
                        if isinstance(cached, dict) and cached.get("schema") == "v24_lazy" and isinstance(cached.get("data"), tuple) and len(cached["data"]) == 3:
                            tc, rbc, rp = cached["data"]
                            if isinstance(tc, dict):
                                for ck in list(tc.keys()):
                                    if ck in canon_set_keys or str(ck).lower() in lower_set_tokens:
                                        tc.pop(ck, None)
                            if isinstance(rbc, dict):
                                for rk in list(rbc.keys()):
                                    if isinstance(rk, tuple) and rk and (rk[0] in canon_set_keys or str(rk[0]).lower() in lower_set_tokens):
                                        rbc.pop(rk, None)
                            if isinstance(rp, dict):
                                for pk in list(rp.keys()):
                                    if pk in canon_set_keys or str(pk).lower() in lower_set_tokens:
                                        rp.pop(pk, None)
                            def _dump_pruned_feat(tmp_p: Path):
                                with open(tmp_p, "wb") as wf:
                                    pickle.dump({"schema": "v24_lazy", "data": (tc, rbc, rp)}, wf, protocol=pickle.HIGHEST_PROTOCOL)
                            atomic_write_bytes(FEATURE_CACHE_FILE, _dump_pruned_feat)
                            pruned_ok = True
                    except Exception:
                        pruned_ok = False
                    if not pruned_ok:
                        FEATURE_CACHE_FILE.unlink(missing_ok=True)
                    purged_disk.append(FEATURE_CACHE_FILE.name)
        except Exception:
            pass

        # 2. _BORDER_SIG_CACHE_FILE (prune changed sets or unlink)
        try:
            if _BORDER_SIG_CACHE_FILE.exists():
                if not lower_set_tokens:
                    _BORDER_SIG_CACHE_FILE.unlink(missing_ok=True)
                    purged_disk.append(_BORDER_SIG_CACHE_FILE.name)
                else:
                    pruned_bs = False
                    try:
                        with open(_BORDER_SIG_CACHE_FILE, "rb") as f:
                            bs_data = pickle.load(f)
                        if isinstance(bs_data, dict):
                            for bk in list(bs_data.keys()):
                                bkl = str(bk).lower()
                                if any(tok in bkl for tok in lower_set_tokens):
                                    bs_data.pop(bk, None)
                            def _dump_pruned_bs(tmp_p: Path):
                                with open(tmp_p, "wb") as wf:
                                    pickle.dump(bs_data, wf, protocol=pickle.HIGHEST_PROTOCOL)
                            atomic_write_bytes(_BORDER_SIG_CACHE_FILE, _dump_pruned_bs)
                            pruned_bs = True
                    except Exception:
                        pruned_bs = False
                    if not pruned_bs:
                        _BORDER_SIG_CACHE_FILE.unlink(missing_ok=True)
                    purged_disk.append(_BORDER_SIG_CACHE_FILE.name)
        except Exception:
            pass

    neural_res: Any = None
    try:
        import Core.neural_vision as _nv

        inv_fn = getattr(_nv, "invalidate_neural_caches", None)
        if callable(inv_fn):
            neural_res = inv_fn(
                reason=str(reason or ""),
                changed_sets=norm_sets if norm_sets else None,
                purge_disk_cache=False,
            )
    except Exception as exc:
        neural_res = {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "reason": str(reason or ""),
        "changed_sets": norm_sets,
        "cleared_memory": cleared_memory,
        "purged_disk": purged_disk,
        "neural": neural_res,
    }


def _extract_enhanced_back_and_front_ocr(
    front_img: Image.Image,
    back_oriented: Image.Image,
    front_box: tuple[int, int, int, int],
    back_box: tuple[int, int, int, int],
    base_ocr_bundle: dict,
) -> dict:
    """
    Tier 3 Enhanced Re-Read + Front OCR:
      1. Runs CLAHE contrast-boosted & sharpened high-res OCR on the card back's top corners,
         top header, and full back to rescue clipped/faint card digits (e.g., '121' misread as '21').
      2. Runs Front OCR across the cropped card front + zoomed bottom & top nameplate bands
         (normal & inverted) to extract the player name and team directly off the front!
    """
    extra_back_hdr: list[str] = []
    extra_back_corners: list[str] = []
    extra_back_full: list[str] = []
    extra_tc_lines: list[str] = []
    extra_tc_digits: list[str] = []
    front_lines: list[str] = []
    winning_back_cw = 0

    try:
        bx1, by1, bx2, by2 = back_box
        b_crop_0 = back_oriented.crop((bx1, by1, max(bx1 + 40, bx2), max(by1 + 40, by2)))

        # If 0° back OCR was weak/empty, test 90°/180°/270° CW so a rotated back's winning pass rotates `_B` upright!
        base_b_sc = float(base_ocr_bundle.get("back_best_score") if base_ocr_bundle.get("back_best_score") is not None else 50.0)
        b_crop = b_crop_0
        if base_b_sc < 35.0 or len(base_ocr_bundle.get("back_single_pass_lines") or []) < 2:
            best_ang_sc = -1e9
            best_ang_crop = b_crop_0
            for cw_try in (0, 180, 90, 270):
                c_try = rotate_image_cw(b_crop_0, cw_try)
                tw_t, th_t = c_try.size
                sc_t = min(1.0, 1150.0 / float(max(1, max(tw_t, th_t))))
                sm_t = np.array(c_try.resize((max(80, int(tw_t * sc_t)), max(80, int(th_t * sc_t))), Image.Resampling.BILINEAR))
                try:
                    items_t = _run_rapidocr_detailed(sm_t, use_cls=False)
                except TypeError:
                    items_t = _run_rapidocr_detailed(sm_t)
                r_sc_t = _score_upright_ocr_orientation(items_t)
                if cw_try == 0:
                    sc_at_0 = r_sc_t
                if r_sc_t > best_ang_sc:
                    best_ang_sc = r_sc_t
                    winning_back_cw = cw_try
                    best_ang_crop = c_try
            if winning_back_cw != 0 and best_ang_sc >= sc_at_0 + 10.0:
                b_crop = best_ang_crop
            else:
                winning_back_cw = 0

        bw, bh = b_crop.size
        b_scale = min(1.0, 1600.0 / max(bw, bh))
        b_hi = b_crop.resize((max(100, int(bw * b_scale)), max(100, int(bh * b_scale))), Image.Resampling.LANCZOS)
        b_np = np.array(b_hi)
        b_eq, b_eq_rgb = opencl_clahe_enhance(b_np)
        eh, ew = b_eq.shape[:2]

        # Re-read enhanced full back + sharpened header + Top-Center 2x ROI
        extra_back_full.extend(_run_rapidocr_lines(b_eq_rgb))
        hdr_band = b_eq_rgb[: int(eh * 0.28), :]
        extra_back_hdr.extend(_run_rapidocr_lines(hdr_band))
        extra_back_hdr.extend(_run_rapidocr_lines(255 - hdr_band))
        extra_tc_lines, extra_tc_digits = _extract_top_center_cnum_roi_lines(b_hi)
        extra_back_corners.extend(extra_tc_lines)

        # High-contrast zoomed top-left & top-right corner crops (normal, inverted, Otsu thresholded)
        for c_patch in (b_eq[: int(eh * 0.24), : int(ew * 0.42)], b_eq[: int(eh * 0.24), int(ew * 0.58) :]):
            if c_patch.size == 0:
                continue
            up_c = cv2.resize(c_patch, (0, 0), fx=1.6, fy=1.6, interpolation=cv2.INTER_CUBIC)
            up_rgb = cv2.cvtColor(up_c, cv2.COLOR_GRAY2RGB)
            extra_back_corners.extend(_run_rapidocr_lines(up_rgb))
            extra_back_corners.extend(_run_rapidocr_lines(255 - up_rgb))
            _, otsu_c = cv2.threshold(up_c, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            extra_back_corners.extend(_run_rapidocr_lines(cv2.cvtColor(otsu_c, cv2.COLOR_GRAY2RGB)))
    except Exception:
        pass

    try:
        fx1, fy1, fx2, fy2 = front_box
        f_crop = front_img.crop((fx1, fy1, max(fx1 + 40, fx2), max(fy1 + 40, fy2)))
        fw, fh = f_crop.size
        f_scale = min(1.0, 1250.0 / max(fw, fh))
        f_mid = f_crop.resize((max(100, int(fw * f_scale)), max(100, int(fh * f_scale))), Image.Resampling.LANCZOS)
        f_np = np.array(f_mid)
        front_lines.extend(_run_rapidocr_lines(f_np))

        # Zoomed bottom & top nameplate bands (normal + inverted for dark/colored nameplates)
        mh, mw = f_np.shape[:2]
        for band in (f_np[int(mh * 0.68) :, :], f_np[: int(mh * 0.26), :]):
            if band.size == 0:
                continue
            front_lines.extend(_run_rapidocr_lines(band))
            front_lines.extend(_run_rapidocr_lines(255 - band))
    except Exception:
        pass

    return {
        "full_lines": list(base_ocr_bundle.get("full_lines", [])) + extra_back_full + extra_back_hdr + extra_back_corners + front_lines,
        "back_single_pass_lines": list(base_ocr_bundle.get("back_single_pass_lines") or extra_back_full or []),
        "header_norm": list(base_ocr_bundle.get("header_norm", [])) + extra_back_hdr + front_lines,
        "header_inv": list(base_ocr_bundle.get("header_inv", [])),
        "corner_zoom": list(base_ocr_bundle.get("corner_zoom", [])) + extra_back_corners,
        "top_center_cnum_lines": list(base_ocr_bundle.get("top_center_cnum_lines", [])) + extra_tc_lines,
        "top_center_cnum_digits": list(base_ocr_bundle.get("top_center_cnum_digits", [])) + extra_tc_digits,
        "ricoh_0deg": list(base_ocr_bundle.get("ricoh_0deg", [])),
        "enhanced_back_winning_cw": winning_back_cw,
    }


def _verify_candidate_whole_image(
    scan_front_crop: np.ndarray,
    scan_back_crop: Optional[np.ndarray],
    set_name: str,
    subset_name: str,
    card_number: str,
    template_catalog: dict,
    reviewed_by_card: dict,
    batch_visual_memory: Optional[dict] = None,
    scan_front_desc: Optional[dict] = None,
    scan_back_desc: Optional[dict] = None,
) -> dict:
    """
    Tier 2 Direct Whole-Image Confirmation:
    Compares the scanned card's Front + Back directly against reference image(s) of
    `(set_name, subset_name, card_number)` from `Reference_Library`, `_My_Collection`,
    and high-confidence cards already identified earlier in the current batch.
    """
    s_key = canonical_set_key(set_name)
    sub_canon = canonical_subset_key(subset_name or "Base", set_name)
    n_cnum = norm(str(card_number or "").lstrip("#"))
    is_back_diff = any(bk in sub_canon for bk in _BACK_DIFFERENTIATED_KEYWORDS)

    best = {
        "has_ref": False,
        "sim": 0.0,
        "front_sim": 0.0,
        "back_sim": None,
        "front_rel": "",
        "back_rel": "",
        "source": "None",
    }

    # 1. Check in-batch already high-confidence identified cards first (instant memory hit!)
    if batch_visual_memory:
        mem_rec = batch_visual_memory.get((s_key, sub_canon, n_cnum))
        if isinstance(mem_rec, dict) and mem_rec.get("front_rgb") is not None:
            f_sim_cls = _compute_single_side_whole_image_similarity(scan_front_crop, mem_rec["front_rgb"])
            mem_f_desc = mem_rec.get("front_desc")
            if isinstance(scan_front_desc, dict) and isinstance(mem_f_desc, dict) and scan_front_desc.get("vec") is not None and mem_f_desc.get("vec") is not None:
                mr_f = score_multiregion_parallel_pair(scan_front_desc, mem_f_desc, mode="identity")
                f_sim = round(float(np.clip(0.55 * float(mr_f["score"]) + 0.45 * f_sim_cls, 0.0, 1.0)), 4)
            else:
                f_sim = f_sim_cls

            b_sim = None
            if scan_back_crop is not None and mem_rec.get("back_rgb") is not None:
                b_sim_cls = _compute_single_side_whole_image_similarity(scan_back_crop, mem_rec["back_rgb"])
                mem_b_desc = mem_rec.get("back_desc")
                if isinstance(scan_back_desc, dict) and isinstance(mem_b_desc, dict) and scan_back_desc.get("vec") is not None and mem_b_desc.get("vec") is not None:
                    mr_b = score_multiregion_parallel_pair(scan_back_desc, mem_b_desc, mode="identity")
                    b_sim = round(float(np.clip(0.50 * float(mr_b["score"]) + 0.50 * b_sim_cls, 0.0, 1.0)), 4)
                else:
                    b_sim = b_sim_cls

            comb = ((0.45 * f_sim + 0.55 * b_sim) if is_back_diff else (0.65 * f_sim + 0.35 * b_sim)) if b_sim is not None else f_sim
            best = {
                "has_ref": True,
                "sim": round(comb, 4),
                "front_sim": f_sim,
                "back_sim": b_sim,
                "front_rel": mem_rec.get("front_rel", ""),
                "back_rel": mem_rec.get("back_rel", ""),
                "front_abs": mem_rec.get("front_abs", ""),
                "back_abs": mem_rec.get("back_abs", ""),
                "source": "Batch_Confirmed",
                "origin_source": mem_rec.get("origin_source", "Batch_Confirmed"),
            }
            vis_fast_thresh = float(RUNTIME_CONFIG.get("visual_confirm_threshold", 0.75))
            if best["sim"] >= vis_fast_thresh:
                return best

    # 2. Gather exact card reference images — PRIORITIZE _My_Collection (same scanner/lighting!) before Reference_Library
    candidate_pairs: list[tuple[str, str, str]] = []
    for r_item in reviewed_by_card.get((s_key, n_cnum), []):
        if _subset_tolerant_eq(r_item[0], subset_name or "Base", set_name, sub_canon) and len(r_item) >= 4 and r_item[3]:
            candidate_pairs.append((r_item[3], r_item[4] if len(r_item) >= 5 else "", "Reviewed_Collection"))

    set_tmpls = template_catalog.get(s_key, {})
    for t_sub, t_bkt in set_tmpls.items():
        if not isinstance(t_bkt, dict):
            continue
        if _subset_tolerant_eq(t_sub, subset_name or "Base", set_name, sub_canon):
            for c_rec in t_bkt.get("cards", {}).get(n_cnum, [])[:3]:
                if c_rec.get("front_path"):
                    candidate_pairs.append((c_rec.get("front_path", ""), c_rec.get("back_path", ""), "Reference_Library"))

    # Truncated `[Subset]` / `TCDB<cid>` / root-ref fallback in the `(Set, Card_Number)` bucket
    if not candidate_pairs and set_name and n_cnum:
        tol_ref = resolve_reference_card_tolerant(
            set_name, subset_name or "Base", card_number, template_catalog=template_catalog
        )
        if tol_ref and tol_ref.get("front_path"):
            candidate_pairs.append(
                (tol_ref["front_path"], tol_ref.get("back_path", ""), f"Reference_Library_{tol_ref.get('match', 'Tolerant')}")
            )

    # Guarantee 100% parity with Guided Batch Review: if lazy index missed a newly downloaded image, resolve directly on disk
    if not candidate_pairs and set_name and n_cnum:
        try:
            from Core.database import resolve_template_reference_paths
            disk_ref = resolve_template_reference_paths(set_name, subset_name or "Base", card_number)
            if disk_ref.get("front_abs") and Path(disk_ref["front_abs"]).exists():
                fp_disk = str(disk_ref["front_abs"])
                bp_disk = str(disk_ref.get("back_abs") or "")
                candidate_pairs.append((fp_disk, bp_disk, "Disk_RefFallback"))
                # Promote Disk_RefFallback into in-memory template_catalog so subsequent lookups hit RAM immediately
                if isinstance(template_catalog, dict):
                    sub_bkt_mem = template_catalog.setdefault(s_key, {}).setdefault(
                        subset_name or "Base",
                        {"front_vecs": [], "back_vecs": [], "cards": {}},
                    )
                    cards_mem = sub_bkt_mem.setdefault("cards", {})
                    if not cards_mem.get(n_cnum):
                        cards_mem[n_cnum] = [{"front_path": fp_disk, "back_path": bp_disk, "front_vec": None, "back_vec": None}]
        except Exception:
            pass

    q_front_neural_emb = scan_front_desc.get("vec") if isinstance(scan_front_desc, dict) else None
    q_back_neural_emb = scan_back_desc.get("vec") if isinstance(scan_back_desc, dict) else None
    if candidate_pairs and is_neural_embeddings_enabled():
        batch_paths = [p for fp_s, bp_s, _ in candidate_pairs[:4] for p in (fp_s, bp_s) if p]
        if batch_paths:
            precompute_batch_image_descriptors(batch_paths, require_multiregion=False)

    for fp_s, bp_s, src_lbl in candidate_pairs[:4]:
        if not fp_s or not Path(fp_s).exists():
            continue
        try:
            with Image.open(fp_s) as tf_im:
                tf_arr = np.array(tf_im.convert("RGB"))
            f_sim_cls = _compute_single_side_whole_image_similarity(scan_front_crop, tf_arr)
            f_sim, q_front_neural_emb = _compute_hybrid_neural_sim(
                scan_front_crop, f_sim_cls, ref_path=fp_s, ref_crop_rgb=tf_arr, scan_emb=q_front_neural_emb, neural_weight=0.55, scan_desc=scan_front_desc, match_mode="identity"
            )
            b_sim = None
            if scan_back_crop is not None and bp_s and Path(bp_s).exists():
                with Image.open(bp_s) as tb_im:
                    tb_arr = np.array(tb_im.convert("RGB"))
                b_sim_cls = _compute_single_side_whole_image_similarity(scan_back_crop, tb_arr)
                b_sim, q_back_neural_emb = _compute_hybrid_neural_sim(
                    scan_back_crop, b_sim_cls, ref_path=bp_s, ref_crop_rgb=tb_arr, scan_emb=q_back_neural_emb, neural_weight=0.50, scan_desc=scan_back_desc, match_mode="identity"
                )
            comb = ((0.45 * f_sim + 0.55 * b_sim) if is_back_diff else (0.65 * f_sim + 0.35 * b_sim)) if b_sim is not None else f_sim
            if not best["has_ref"] or comb > best["sim"]:
                best = {
                    "has_ref": True,
                    "sim": round(comb, 4),
                    "front_sim": f_sim,
                    "back_sim": b_sim,
                    "front_rel": _format_rel_template_ref(Path(fp_s), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR),
                    "back_rel": _format_rel_template_ref(Path(bp_s), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR) if bp_s else "",
                    "front_abs": fp_s,
                    "back_abs": bp_s,
                    "source": f"{src_lbl}+DINOv2" if q_front_neural_emb is not None else src_lbl,
                    "origin_source": src_lbl,
                }
        except Exception:
            continue

    return best


def _search_set_visually(
    front_img: Image.Image,
    front_box: tuple[int, int, int, int],
    back_img: Optional[Image.Image],
    back_box: Optional[tuple[int, int, int, int]],
    set_name: str,
    preferred_subset: str,
    active_root_df: pd.DataFrame,
    parallels_map: dict,
    template_catalog: dict,
    reviewed_by_card: dict,
    batch_visual_memory: Optional[dict] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    scan_front_desc: Optional[dict] = None,
    front_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    back_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    detected_sport: Optional[str] = None,
    allowed_recency_years: Optional[set[int]] = None,
    scope_filters: Any = None,
) -> Optional[dict]:
    """
    Tier 4 Full-Set Visual Search (constrained strictly to `detected_sport`,
    `allowed_recency_years` recency tier, and `scope_filters` when provided):
    Searches the scanned card visually across:
      1. High-confidence cards already identified in the current batch (instant memory lookup).
      2. `_My_Collection` reviewed cards for the candidate set(s).
      3. `Reference_Library` images for the candidate set(s) (prioritizing `preferred_subset` / `Base` first).
      4. `DINOv2` neural embeddings index.
    Shortlists Top 6 by Stage-1 vector dot-product, then verifies via Stage-2 Whole-Image Comparison.
    """
    if active_root_df is None or active_root_df.empty:
        return None

    clean_df = sanitize_checklist_df(active_root_df)
    if clean_df.empty:
        return None

    canon_det_sport = _canon_sport(detected_sport)
    norm_scope: list[dict] = []
    _is_set_allowed_fn = None
    _is_sub_allowed_fn = None
    if scope_filters:
        try:
            from Core.scope_filters import (
                is_set_allowed_by_scope as _is_set_allowed_fn,
                is_set_subset_allowed_by_scope as _is_sub_allowed_fn,
                normalize_scope_filters as _norm_sf_fn,
            )
            norm_scope = _norm_sf_fn(scope_filters)
        except Exception:
            norm_scope = []

    def _set_passes_constraints(s_cand: str) -> bool:
        if not s_cand:
            return False
        if canon_det_sport:
            sp_c = _infer_set_sport(s_cand)
            if sp_c and sp_c != canon_det_sport:
                return False
        if allowed_recency_years is not None:
            yr_c = extract_set_year(s_cand)
            if yr_c not in allowed_recency_years:
                return False
        if norm_scope and _is_set_allowed_fn is not None and not _is_set_allowed_fn(s_cand, norm_scope):
            return False
        return True

    def _sub_passes_scope(s_cand: str, sub_cand: str) -> bool:
        if norm_scope and _is_sub_allowed_fn is not None:
            return _is_sub_allowed_fn(s_cand, sub_cand or "Base", norm_scope)
        return True

    # Determine allowed search sets (preferring `set_name` if valid, plus constrained sets in `clean_df`)
    _t4_u_idx = None
    try:
        from Core.scope_filters import lookup_cached_unscoped_index

        _t4_u_idx = lookup_cached_unscoped_index(clean_df)
    except Exception:
        _t4_u_idx = None

    if _t4_u_idx is not None and _t4_u_idx.get("unscoped_root_checklist_df") is clean_df:
        seen_raw_sets: list[str] = []
        for sk_u, idxs_u in _t4_u_idx.get("by_set_key", {}).items():
            if idxs_u:
                s_cand_u = str(_t4_u_idx["rows_records"][idxs_u[0]].get("Set") or "").strip()
                if _set_passes_constraints(s_cand_u):
                    seen_raw_sets.append(s_cand_u)
        df_unique_sets = seen_raw_sets
    else:
        df_unique_sets = [str(s).strip() for s in clean_df["Set"].unique() if _set_passes_constraints(str(s).strip())]
    if not df_unique_sets:
        return None
    candidate_sets: list[str] = []
    if set_name and _set_passes_constraints(set_name) and any(canonical_set_key(s) == canonical_set_key(set_name) for s in df_unique_sets):
        candidate_sets.append(set_name)
    for ds in df_unique_sets:
        if all(canonical_set_key(ds) != canonical_set_key(existing) for existing in candidate_sets):
            candidate_sets.append(ds)
        if len(candidate_sets) >= 8:
            break

    set_key_to_name = {canonical_set_key(s): s for s in candidate_sets}
    allowed_set_keys = set(set_key_to_name.keys())

    if front_id_crop_img is not None:
        scan_front_crop = _coerce_id_crop_rgb(front_id_crop_img)
    else:
        fx1, fy1, fx2, fy2 = front_box
        scan_front_crop = _crop_inner_card_for_id(front_img, card_box=(fx1, fy1, max(fx1 + 20, fx2), max(fy1 + 20, fy2)))
    q_front_vec = _compute_visual_feature_vector(front_img, front_box, pre_cropped_rgb=scan_front_crop)

    scan_back_crop = None
    q_back_vec = None
    if back_id_crop_img is not None:
        scan_back_crop = _coerce_id_crop_rgb(back_id_crop_img)
        q_back_vec = _compute_visual_feature_vector(back_img if back_img is not None else front_img, back_box, pre_cropped_rgb=scan_back_crop)
    elif back_img is not None:
        if back_box is not None:
            bx1, by1, bx2, by2 = back_box
            scan_back_crop = _crop_inner_card_for_id(back_img, card_box=(bx1, by1, max(bx1 + 20, bx2), max(by1 + 20, by2)))
        else:
            scan_back_crop = _crop_inner_card_for_id(back_img)
        q_back_vec = _compute_visual_feature_vector(back_img, back_box, pre_cropped_rgb=scan_back_crop)

    stage1_hits: list[tuple[float, dict]] = []

    # 1. Instant scan against already-ID'd high-confidence cards from this same batch
    if batch_visual_memory:
        for mem_k, m_rec in batch_visual_memory.items():
            if not isinstance(mem_k, tuple) or len(mem_k) != 3 or not isinstance(m_rec, dict):
                continue
            m_sk, _m_sub_c, m_cn = mem_k
            if m_sk not in allowed_set_keys:
                continue
            m_set_name = set_key_to_name[m_sk]
            m_sub_str = str(m_rec.get("subset", preferred_subset or "Base"))
            if not _sub_passes_scope(m_set_name, m_sub_str):
                continue
            fv = m_rec.get("front_vec")
            bv = m_rec.get("back_vec")
            if fv is None:
                continue
            f_s1 = float(np.dot(q_front_vec, fv))
            s1 = (0.65 * f_s1 + 0.35 * float(np.dot(q_back_vec, bv))) if (q_back_vec is not None and bv is not None) else f_s1
            stage1_hits.append((s1, {
                "set_key": m_sk,
                "set_name": m_set_name,
                "n_cnum": m_cn,
                "subset": m_sub_str,
                "front_rgb": m_rec.get("front_rgb"),
                "back_rgb": m_rec.get("back_rgb"),
                "front_path": "",
                "back_path": "",
                "front_rel": m_rec.get("front_rel", ""),
                "back_rel": m_rec.get("back_rel", ""),
                "source": "Batch_Visual",
            }))

    # 2. Scan _My_Collection cards for allowed sets
    for rev_k, r_list in reviewed_by_card.items():
        if not isinstance(rev_k, tuple) or len(rev_k) != 2:
            continue
        r_sk, r_cn = rev_k
        if r_sk not in allowed_set_keys or not r_list:
            continue
        r_set_name = set_key_to_name[r_sk]
        pref_sub_canon = canonical_subset_key(preferred_subset or "Base", r_set_name)
        allowed_r_list = [x for x in r_list if _sub_passes_scope(r_set_name, str(x[0]))]
        if not allowed_r_list:
            continue
        picked = next((x for x in allowed_r_list if canonical_subset_key(x[0], r_set_name) == pref_sub_canon), allowed_r_list[0])
        r_sub, r_fv, r_bv, r_fp, r_bp = picked[0], picked[1], (picked[2] if len(picked) >= 3 else None), (picked[3] if len(picked) >= 4 else ""), (picked[4] if len(picked) >= 5 else "")
        if r_fv is None and r_fp:
            r_fv = _get_lazy_visual_feature_vector(r_fp)
        if r_fv is None:
            continue
        f_s1 = float(np.dot(q_front_vec, r_fv))
        if q_back_vec is not None and r_bv is None and r_bp:
            r_bv = _get_lazy_visual_feature_vector(r_bp)
        s1 = (0.65 * f_s1 + 0.35 * float(np.dot(q_back_vec, r_bv))) if (q_back_vec is not None and r_bv is not None) else f_s1
        stage1_hits.append((s1, {
            "set_key": r_sk,
            "set_name": r_set_name,
            "n_cnum": r_cn,
            "subset": r_sub,
            "front_path": r_fp,
            "back_path": r_bp,
            "source": "Collection_Visual",
        }))

    # 3. Scan Reference_Library cards across allowed sets
    ref_evaluated = 0
    for cand_s_name in candidate_sets:
        cand_sk = canonical_set_key(cand_s_name)
        pref_sub_canon = canonical_subset_key(preferred_subset or "Base", cand_s_name)
        set_tmpls = template_catalog.get(cand_sk, {})
        target_sub_buckets = []
        for t_sub, t_bkt in set_tmpls.items():
            if not isinstance(t_bkt, dict) or not _sub_passes_scope(cand_s_name, t_sub):
                continue
            t_canon = canonical_subset_key(t_sub, cand_s_name)
            if (
                t_canon == pref_sub_canon
                or t_canon == "BASE"
                or (preferred_subset and _subset_tolerant_eq(t_sub, preferred_subset, cand_s_name, pref_sub_canon))
            ):
                target_sub_buckets.insert(0, (t_sub, t_bkt))
            elif not preferred_subset or norm_scope:
                target_sub_buckets.append((t_sub, t_bkt))

        seen_ref_cnums: set[str] = set()
        for t_sub, t_bkt in target_sub_buckets:
            for n_cn, c_list in (t_bkt.get("cards") or {}).items():
                if not n_cn or n_cn == "_GENERIC" or n_cn in seen_ref_cnums or not c_list:
                    continue
                c_rec = c_list[0]
                fp_s = str(c_rec.get("front_path") or "")
                bp_s = str(c_rec.get("back_path") or "")
                if not fp_s:
                    continue
                fv = c_rec.get("front_vec")
                if fv is None:
                    fv = _get_lazy_visual_feature_vector(fp_s)
                    c_rec["front_vec"] = fv
                if fv is None:
                    continue
                seen_ref_cnums.add(n_cn)
                ref_evaluated += 1
                f_s1 = float(np.dot(q_front_vec, fv))
                bv = c_rec.get("back_vec")
                if q_back_vec is not None and bv is None and bp_s and f_s1 >= 0.68:
                    bv = _get_lazy_visual_feature_vector(bp_s)
                    c_rec["back_vec"] = bv
                s1 = (0.65 * f_s1 + 0.35 * float(np.dot(q_back_vec, bv))) if (q_back_vec is not None and bv is not None) else f_s1
                stage1_hits.append((s1, {
                    "set_key": cand_sk,
                    "set_name": cand_s_name,
                    "n_cnum": n_cn,
                    "subset": t_sub,
                    "front_path": fp_s,
                    "back_path": bp_s,
                    "source": "RefLibrary_Visual",
                }))
                if ref_evaluated >= 1200:
                    break
            if ref_evaluated >= 1200:
                break
        if ref_evaluated >= 1200:
            break

    # 4. Instant (<2ms) Full-Set DINOv2 Semantic Vector Search across allowed sets
    q_t4_neural_desc = scan_front_desc
    q_t4_neural_emb = q_t4_neural_desc.get("vec") if isinstance(q_t4_neural_desc, dict) else None
    if is_neural_embeddings_enabled():
        try:
            eng_n = get_neural_embedding_engine(load_now=True)
            if eng_n is not None and eng_n.is_ready:
                if q_t4_neural_desc is None:
                    q_t4_neural_desc = eng_n.extract_descriptor(scan_front_crop, include_color_foil=False)
                    q_t4_neural_emb = q_t4_neural_desc.get("vec") if isinstance(q_t4_neural_desc, dict) else None
                if q_t4_neural_emb is not None:
                    for cand_s_name in candidate_sets:
                        cand_sk = canonical_set_key(cand_s_name)
                        try:
                            n_hits = search_set_neural_embeddings(
                                q_t4_neural_emb, set_name=cand_s_name, side="F", top_k=10, scope_filters=norm_scope or None
                            )
                        except TypeError:
                            n_hits = search_set_neural_embeddings(q_t4_neural_emb, set_name=cand_s_name, side="F", top_k=10)
                        for n_cos, n_meta in n_hits:
                            sub_n_meta = str(n_meta.get("subset") or preferred_subset or "Base")
                            if not _sub_passes_scope(cand_s_name, sub_n_meta):
                                continue
                            fp_n = str(n_meta.get("path") or "")
                            bp_n = fp_n[:-6] + "_B.jpg" if fp_n.upper().endswith("_F.JPG") and Path(fp_n[:-6] + "_B.jpg").exists() else ""
                            stage1_hits.append((float(n_cos) + 0.08, {
                                "set_key": cand_sk,
                                "set_name": cand_s_name,
                                "n_cnum": str(n_meta.get("n_cnum") or ""),
                                "subset": sub_n_meta,
                                "front_path": fp_n,
                                "back_path": bp_n,
                                "source": f"DINOv2_{n_meta.get('source', 'Index')}",
                            }))
        except Exception:
            pass

    if not stage1_hits:
        return None

    stage1_hits.sort(key=lambda x: x[0], reverse=True)
    # Deduplicate by (set_key, card_number) and run Stage-2 Direct Whole-Image Comparison on Top 6
    top_unique: list[dict] = []
    seen_s2: set[tuple[str, str]] = set()
    for _, item in stage1_hits:
        dedup_k = (str(item.get("set_key") or ""), str(item["n_cnum"]))
        if dedup_k in seen_s2:
            continue
        seen_s2.add(dedup_k)
        top_unique.append(item)
        if len(top_unique) >= 6:
            break

    if top_unique and is_neural_embeddings_enabled():
        t4_ref_paths = [str(it.get("front_path") or "") for it in top_unique if it.get("front_path")]
        if t4_ref_paths:
            precompute_batch_image_descriptors(t4_ref_paths, require_multiregion=False)

    stage2_scored: list[tuple[float, dict]] = []
    for item in top_unique:
        try:
            tf_arr = item.get("front_rgb")
            if tf_arr is None and item.get("front_path") and Path(item["front_path"]).exists():
                with Image.open(item["front_path"]) as tf_im:
                    tf_arr = np.array(tf_im.convert("RGB"))
            if tf_arr is None:
                continue
            f_sim_cls = _compute_single_side_whole_image_similarity(scan_front_crop, tf_arr)
            f_sim, q_t4_neural_emb = _compute_hybrid_neural_sim(
                scan_front_crop, f_sim_cls, ref_path=item.get("front_path"), ref_crop_rgb=tf_arr, scan_emb=q_t4_neural_emb, neural_weight=0.58, scan_desc=q_t4_neural_desc, match_mode="identity"
            )
            b_sim = None
            tb_arr = item.get("back_rgb")
            if scan_back_crop is not None:
                if tb_arr is None and item.get("back_path") and Path(item["back_path"]).exists():
                    with Image.open(item["back_path"]) as tb_im:
                        tb_arr = np.array(tb_im.convert("RGB"))
                if tb_arr is not None:
                    b_sim = _compute_single_side_whole_image_similarity(scan_back_crop, tb_arr)
            comb = (0.65 * f_sim + 0.35 * b_sim) if b_sim is not None else f_sim
            item["sim"] = round(comb, 4)
            item["front_sim"] = f_sim
            item["back_sim"] = b_sim
            stage2_scored.append((comb, item))
        except Exception:
            continue

    if not stage2_scored:
        return None

    stage2_scored.sort(key=lambda x: x[0], reverse=True)
    win_sim, win_item = stage2_scored[0]
    runner_sim = stage2_scored[1][0] if len(stage2_scored) > 1 else (win_sim - 0.15)
    margin = win_sim - runner_sim

    min_vis = float(RUNTIME_CONFIG.get("full_set_visual_match_threshold", 0.82))
    min_marg = float(RUNTIME_CONFIG.get("full_set_visual_margin", 0.020))
    if win_sim < min_vis or (margin < min_marg and win_sim < 0.88):
        return None

    # Resolve winning card number back to checklist row within the winning set (O(1) on indexed checklist)
    win_sk = str(win_item.get("set_key") or "")
    matched = None
    if _t4_u_idx is not None and _t4_u_idx.get("unscoped_root_checklist_df") is clean_df:
        cnum_idxs = _t4_u_idx.get("by_exact_card_num", {}).get(win_item["n_cnum"], [])
        recs_u = _t4_u_idx["rows_records"]
        for ci_u in cnum_idxs:
            if recs_u[ci_u].get("_set_key") == win_sk:
                matched = clean_df.iloc[ci_u]
                break
        if matched is None and cnum_idxs:
            matched = clean_df.iloc[cnum_idxs[0]]
    if matched is None:
        hits_df = clean_df[
            (clean_df["norm_cnum"] == win_item["n_cnum"])
            & (clean_df["Set"].map(canonical_set_key) == win_sk)
        ]
        if hits_df.empty:
            hits_df = clean_df[clean_df["norm_cnum"] == win_item["n_cnum"]]
        if hits_df.empty:
            return None
        matched = hits_df.iloc[0]
    s_final = str(matched["Set"]).strip()
    cn_final = str(matched["Card Number"]).strip().lstrip("#")
    plr_final = str(matched["Player"]).strip()
    tm_final = str(matched["Team"]).strip()
    attr_final = str(matched.get("Attributes", "")).strip()
    par_key = (s_final, matched["norm_cnum"], matched["norm_player"])
    valid_subs = list(parallels_map.get(par_key) or [str(matched["Subset"])])
    if norm_scope and _is_sub_allowed_fn is not None:
        scoped_vs = [vs for vs in valid_subs if _is_sub_allowed_fn(s_final, vs, norm_scope, attributes=attr_final)]
        if scoped_vs:
            valid_subs = scoped_vs

    fp_rel = win_item.get("front_rel") or (
        _format_rel_template_ref(Path(win_item["front_path"]), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
        if win_item.get("front_path")
        else ""
    )
    bp_rel = win_item.get("back_rel") or (
        _format_rel_template_ref(Path(win_item["back_path"]), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
        if win_item.get("back_path")
        else ""
    )
    if log_cb:
        log_cb(
            f"    🔎 [Tier 4 Full-Set Visual Recovery] Matched #{cn_final} {plr_final} "
            f"(sim={win_sim:.3f}, margin=+{margin:.3f}, src={win_item['source']})"
        )
    return {
        "Set": s_final,
        "Card_Number": cn_final,
        "Player": plr_final,
        "Team": tm_final,
        "Attributes": attr_final,
        "Subset": win_item.get("subset") or valid_subs[0],
        "valid_subsets": valid_subs,
        "sim": round(win_sim, 4),
        "front_rel": fp_rel,
        "back_rel": bp_rel,
        "source": win_item["source"],
    }


def _load_canonical_rgb_for_zs(img_path: str, out_size: tuple[int, int] = (560, 784)) -> Optional[np.ndarray]:
    """Load a card image from disk and resize in memory to canonical 5:7 RGB without mutating disk files."""
    if not img_path or not Path(img_path).exists():
        return None
    try:
        with Image.open(img_path) as im_ref:
            arr = np.ascontiguousarray(im_ref.convert("RGB"), dtype=np.uint8)
        if arr.size == 0:
            return None
        if (arr.shape[1], arr.shape[0]) != out_size:
            arr = cv2.resize(arr, out_size, interpolation=cv2.INTER_AREA)
        return arr
    except Exception:
        return None


SCANNER_PROTOTYPES_DIR: Optional[Path] = None
_LAZY_PROTO_BANK_CACHE: dict[str, tuple[int, int, Any]] = {}


def _get_lazy_scanner_prototype_bank(storage_dir: Optional[Path | str] = None) -> Optional[Any]:
    """
    Lazily loads `LocalScannerPrototypeBank` when `prototypes_vectors.npz` and
    `prototypes_meta.json` exist on disk, returning `None` cleanly when absent.
    Caches by `(resolved_dir, vec_mtime_ns, meta_mtime_ns)` so disk updates refresh automatically.
    """
    try:
        if storage_dir is not None:
            target_dir = Path(storage_dir)
        elif SCANNER_PROTOTYPES_DIR is not None:
            target_dir = Path(SCANNER_PROTOTYPES_DIR)
        elif os.environ.get("CARDS_BASE_DIR"):
            target_dir = Path(os.environ["CARDS_BASE_DIR"]) / "Cache" / "Scanner_Prototypes"
        else:
            from Core.config import CACHE_DIR
            target_dir = Path(CACHE_DIR) / "Scanner_Prototypes"

        vec_p = target_dir / "prototypes_vectors.npz"
        meta_p = target_dir / "prototypes_meta.json"
        if not vec_p.is_file() or not meta_p.is_file():
            return None

        cache_key = str(target_dir.resolve())
        vec_mtime = int(vec_p.stat().st_mtime_ns)
        meta_mtime = int(meta_p.stat().st_mtime_ns)
        cached = _LAZY_PROTO_BANK_CACHE.get(cache_key)
        if cached is not None and cached[0] == vec_mtime and cached[1] == meta_mtime:
            bank = cached[2]
            return bank if len(bank) > 0 else None

        from Core.color_calibration import LocalScannerPrototypeBank

        bank = LocalScannerPrototypeBank(storage_dir=target_dir)
        _LAZY_PROTO_BANK_CACHE[cache_key] = (vec_mtime, meta_mtime, bank)
        return bank if len(bank) > 0 else None
    except Exception:
        return None


_SHARED_ZS_LOCK = threading.Lock()
_SHARED_PATCH_EXTRACTORS: dict[bool, Any] = {}
_SHARED_ZS_INFERENCER: dict[bool, Any] = {}
_SET_PEER_PATHS_CACHE: OrderedDict[tuple[str, int], list[tuple[str, dict[str, str]]]] = OrderedDict()
_CAND_REF_RGB_CACHE: OrderedDict[str, Optional[np.ndarray]] = OrderedDict()
_CAND_REF_RGB_CACHE_LOCK = threading.Lock()


def clear_zeroshot_caches() -> None:
    """Clears in-memory shared ZeroShotParallelInferencer, peer-path, and candidate RGB caches."""
    with _SHARED_ZS_LOCK:
        for inf in _SHARED_ZS_INFERENCER.values():
            try:
                inf.clear_ref_cache()
            except Exception:
                pass
        _SHARED_ZS_INFERENCER.clear()
        _SHARED_PATCH_EXTRACTORS.clear()
        _SET_PEER_PATHS_CACHE.clear()
    with _CAND_REF_RGB_CACHE_LOCK:
        _CAND_REF_RGB_CACHE.clear()


def get_shared_zeroshot_inferencer(
    use_neural: Optional[bool] = None,
    prototype_bank: Optional[Any] = None,
) -> Optional[Any]:
    """Returns a process-wide cached `ZeroShotParallelInferencer` sharing a single loaded
    `PatchEmbeddingExtractor` ONNX session and persistent 4,096-entry `_ref_cache` across
    the entire batch run.
    """
    try:
        from Core.parallel_inference import PatchEmbeddingExtractor, ZeroShotParallelInferencer
    except Exception:
        return None

    want_neural = bool(is_neural_embeddings_enabled()) if use_neural is None else bool(use_neural)
    with _SHARED_ZS_LOCK:
        inf = _SHARED_ZS_INFERENCER.get(want_neural)
        if inf is None:
            ext = _SHARED_PATCH_EXTRACTORS.get(want_neural)
            if ext is None:
                try:
                    ext = PatchEmbeddingExtractor(
                        prefer_gpu=want_neural,
                        auto_discover_model=want_neural,
                    )
                except Exception:
                    ext = PatchEmbeddingExtractor(prefer_gpu=False, auto_discover_model=False)
                _SHARED_PATCH_EXTRACTORS[want_neural] = ext
            inf = ZeroShotParallelInferencer(
                extractor=ext,
                prototype_bank=prototype_bank,
                ref_cache_max_size=4096,
            )
            _SHARED_ZS_INFERENCER[want_neural] = inf
        else:
            inf.prototype_bank = prototype_bank
        return inf


def _get_cached_cand_ref_rgb(img_path: str, out_size: tuple[int, int] = (200, 280)) -> Optional[np.ndarray]:
    """Bounded LRU cache for small candidate reference RGB thumbnails used in border-ring scoring."""
    p_str = str(img_path or "").strip()
    if not p_str:
        return None
    with _CAND_REF_RGB_CACHE_LOCK:
        if p_str in _CAND_REF_RGB_CACHE:
            _CAND_REF_RGB_CACHE.move_to_end(p_str)
            return _CAND_REF_RGB_CACHE[p_str]
    arr: Optional[np.ndarray] = None
    p_obj = Path(p_str)
    if p_obj.exists():
        try:
            with Image.open(p_obj) as im_c:
                rgb_a = np.asarray(im_c.convert("RGB"), dtype=np.uint8)
            if rgb_a.size > 0:
                if (rgb_a.shape[1], rgb_a.shape[0]) != out_size:
                    rgb_a = cv2.resize(rgb_a, out_size, interpolation=cv2.INTER_AREA)
                arr = np.ascontiguousarray(rgb_a, dtype=np.uint8)
        except Exception:
            arr = None
    with _CAND_REF_RGB_CACHE_LOCK:
        _CAND_REF_RGB_CACHE[p_str] = arr
        _CAND_REF_RGB_CACHE.move_to_end(p_str)
        while len(_CAND_REF_RGB_CACHE) > 256:
            _CAND_REF_RGB_CACHE.popitem(last=False)
    return arr


def _run_zeroshot_parallel_tournament(
    scan_front_cal: np.ndarray,
    set_name: str,
    card_number: str,
    candidates_to_check: list[str],
    set_tmpls: dict,
    exact_card_revs: list,
    set_rev_pars: dict,
    max_peers: int = 6,
    prototype_bank: Optional[Any] = None,
    scanner_source: Optional[str] = None,
    canonical_insert_root: Optional[str] = None,
) -> dict[str, Any]:
    """
    Runs Card ID v2 `ZeroShotParallelInferencer` across `candidates_to_check` when at least
    one candidate lacks direct Player A reference imagery, returning `{sub_canon: ParallelCandidateScore}`.
    Reuses the process-wide cached `ZeroShotParallelInferencer` + `PatchEmbeddingExtractor`
    and passes file paths so repeated cards from the same set hit `_ref_cache` with zero
    disk I/O and zero redundant ONNX forward passes.
    """
    inferencer = get_shared_zeroshot_inferencer(prototype_bank=prototype_bank)
    if inferencer is None:
        return {}

    n_cnum = norm(card_number)
    canon_size = (560, 784)
    query_canon = cv2.resize(scan_front_cal, canon_size, interpolation=cv2.INTER_AREA)
    canon_ins_key = canonical_subset_key(canonical_insert_root, set_name) if canonical_insert_root else ""

    player_refs_map: dict[str, list[Any]] = {}
    exact_canons: set[str] = set()
    for t_sub, t_bkt in (set_tmpls or {}).items():
        if not isinstance(t_bkt, dict):
            continue
        c_list = (t_bkt.get("cards") or {}).get(n_cnum, [])
        for c_rec in c_list[:1]:
            fp = str(c_rec.get("front_path") or "").strip()
            if fp and Path(fp).exists():
                player_refs_map.setdefault(t_sub, []).append(fp)
                exact_canons.add(canonical_subset_key(t_sub, set_name))

    for r_item in exact_card_revs or []:
        if len(r_item) >= 4 and r_item[3]:
            fp_r = str(r_item[3]).strip()
            if fp_r and Path(fp_r).exists():
                r_sub = str(r_item[0] or "Base")
                player_refs_map.setdefault(r_sub, []).append(fp_r)
                exact_canons.add(canonical_subset_key(r_sub, set_name))

    if not player_refs_map:
        return {}

    has_missing_direct = any(
        canonical_subset_key(c, set_name) not in exact_canons for c in (candidates_to_check or [])
    )
    if not has_missing_direct:
        return {}

    # Cache set-level ranked peer paths so parallel-heavy Chrome sets don't re-scan 80x300 cards per scan
    eff_max_peers = max(1, min(int(max_peers), 6))
    cand_canon_set = {canonical_subset_key(c, set_name): c for c in (candidates_to_check or [])}
    set_cache_key = (canonical_set_key(set_name), id(set_tmpls), canon_ins_key)
    with _SHARED_ZS_LOCK:
        cached_set_peers = _SET_PEER_PATHS_CACHE.get(set_cache_key)
        if cached_set_peers is not None:
            _SET_PEER_PATHS_CACHE.move_to_end(set_cache_key)

    if cached_set_peers is None:
        all_peer_paths: dict[str, dict[str, str]] = {}
        for t_sub, t_bkt in (set_tmpls or {}).items():
            if not isinstance(t_bkt, dict):
                continue
            sub_canon = canonical_subset_key(t_sub, set_name)
            for k_cn, c_list in (t_bkt.get("cards") or {}).items():
                if k_cn == "_GENERIC" or not c_list:
                    continue
                fp = str(c_list[0].get("front_path") or "").strip()
                if fp:
                    all_peer_paths.setdefault(str(k_cn), {})[sub_canon] = fp
        anchor_k = canon_ins_key or "BASE"
        ranked_all = sorted(
            all_peer_paths.items(),
            key=lambda kv: (int(anchor_k in kv[1] and len(kv[1]) >= 2), len(kv[1])),
            reverse=True,
        )[:24]
        with _SHARED_ZS_LOCK:
            _SET_PEER_PATHS_CACHE[set_cache_key] = ranked_all
            _SET_PEER_PATHS_CACHE.move_to_end(set_cache_key)
            while len(_SET_PEER_PATHS_CACHE) > 64:
                _SET_PEER_PATHS_CACHE.popitem(last=False)
        cached_set_peers = ranked_all

    peer_refs_map: dict[str, dict[str, Any]] = {}
    for p_id, sub_canon_fp_map in cached_set_peers:
        if p_id == n_cnum:
            continue
        loaded_sub_map: dict[str, Any] = {}
        for sc_k, fp in sub_canon_fp_map.items():
            if sc_k == "BASE":
                sub_lbl = "Base"
            elif canon_ins_key and sc_k == canon_ins_key and canonical_insert_root:
                sub_lbl = canonical_insert_root
            elif sc_k in cand_canon_set:
                sub_lbl = cand_canon_set[sc_k]
            else:
                continue
            if len(loaded_sub_map) >= 12 and sub_lbl not in ("Base", canonical_insert_root):
                continue
            if Path(fp).exists():
                loaded_sub_map[sub_lbl] = fp
        if loaded_sub_map:
            peer_refs_map[f"peer_{p_id}"] = loaded_sub_map
            if len(peer_refs_map) >= eff_max_peers:
                break

    # Supplement with unpaired reviewed_parallels if peer_refs_map is sparse
    if len(peer_refs_map) < eff_max_peers:
        unpaired_idx = 0
        for p_sub, p_list in (set_rev_pars or {}).items():
            sub_canon = canonical_subset_key(p_sub, set_name)
            if sub_canon not in cand_canon_set:
                continue
            sub_lbl = cand_canon_set[sub_canon]
            for p_it in (p_list or [])[:2]:
                fp_p = str(p_it.get("front_path", "") if isinstance(p_it, dict) else "").strip()
                if fp_p and Path(fp_p).exists():
                    unpaired_idx += 1
                    peer_refs_map[f"rev_{unpaired_idx}"] = {sub_lbl: fp_p}
                    if len(peer_refs_map) >= eff_max_peers:
                        break
            if len(peer_refs_map) >= eff_max_peers:
                break

    ranked = inferencer.infer(
        query_rgb=query_canon,
        candidate_parallels=list(candidates_to_check),
        player_refs=player_refs_map,
        peer_refs=peer_refs_map,
        set_name=set_name,
        card_number=card_number,
        scanner_source=scanner_source,
        canonical_insert_root=canonical_insert_root,
    )
    return {canonical_subset_key(r.subset_name, set_name): r for r in ranked}


def verify_and_correct_parallel_match(
    front_img: Image.Image,
    front_box: tuple[int, int, int, int],
    back_img: Optional[Image.Image],
    back_box: Optional[tuple[int, int, int, int]],
    set_name: str,
    card_number: str,
    current_subset: str,
    valid_subsets: list[str],
    ordinary_roots: set[str],
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    parallel_heavy_mode: bool = False,
    back_ocr_blob: str = "",
    print_run_map: Optional[dict] = None,
    detected_serial_denom: Optional[str] = None,
    card_attributes: str = "",
    cmp_hint_subset: str = "",
    scan_front_desc: Optional[dict] = None,
    front_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    back_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    prototype_bank: Optional[Any] = None,
    scanner_source: Optional[str] = None,
    card_size_override: str = "auto",
    batch_dominant_subset_canon: str = "",
    allow_neural: bool = True,
    parallel_heavy_stack: Optional[bool] = None,
    holder_type: str = "auto",
    source_hint: str = "",
) -> dict:
    """
    Mandatory Visual Validation & Self-Correction Tournament for Parallels, Golden Mirrors,
    Image/Error Variations, Relics, and Insert Families:
      1. 1-to-1 Exact Card Validation whenever exact `(Set, Subset, Card #)` reference image exists.
      2. Group Similarity across available cards in the parallel (up to 40 evenly distributed cards)
         when the exact card image isn't available (and as finish consistency support).
      3. Mandatory Golden Mirror Back Validation: checks gold-back colorimetric score AND back
         whole-image match against Golden Mirror backs vs. Base backs. Non-gold backs disqualify GM!
      4. Mandatory Image/Error Variation Gate: requires exact 1-to-1 visual match clearly beating Base.
      5. Mandatory Relic/Auto Gate: prevents plain numeric Base cards from falsely flipping to Relics.
      6. Restored Base Prior Advantage & Strong Canonical Base-Insert Prior (`>= 0.06` margin +
         explicit color/foil evidence required to override canonical insert roots).
    """
    if front_id_crop_img is not None:
        scan_front_crop = _coerce_id_crop_rgb(front_id_crop_img)
    else:
        fx1, fy1, fx2, fy2 = front_box
        scan_front_crop = _crop_inner_card_for_id(front_img, card_box=(fx1, fy1, max(fx1 + 20, fx2), max(fy1 + 20, fy2)))

    scan_back_crop = None
    gold_back_score = 0.0
    if back_id_crop_img is not None:
        scan_back_crop = _coerce_id_crop_rgb(back_id_crop_img)
        gold_back_score = _measure_gold_back_score(scan_back_crop)
    elif back_img is not None:
        if back_box is not None:
            bx1, by1, bx2, by2 = back_box
            scan_back_crop = _crop_inner_card_for_id(back_img, card_box=(bx1, by1, max(bx1 + 20, bx2), max(by1 + 20, by2)))
        else:
            scan_back_crop = _crop_inner_card_for_id(back_img)
        gold_back_score = _measure_gold_back_score(scan_back_crop)

    eff_parallel_heavy = bool(parallel_heavy_mode or parallel_heavy_stack)
    s_key = canonical_set_key(set_name)
    n_cnum = norm(card_number)
    set_tmpls = template_catalog.get(s_key, {})
    # Disable batch-group parallel contagion from `reviewed_parallels` unless `parallel_heavy_stack == True`
    set_rev_pars = reviewed_parallels.get(s_key, {}) if eff_parallel_heavy else {}
    exact_card_revs = reviewed_by_card.get((s_key, n_cnum), [])

    cfg_base_prior = float(RUNTIME_CONFIG.get("base_prior_bonus", 0.065))
    cfg_ord_prior = float(RUNTIME_CONFIG.get("insert_ordinary_prior_bonus", 0.045))
    cfg_ins_canon_prior = float(RUNTIME_CONFIG.get("canonical_insert_prior_bonus", 0.075))
    ins_override_margin = float(RUNTIME_CONFIG.get("canonical_insert_override_margin", 0.06))
    base_prior = min(0.020, cfg_base_prior * 0.35) if eff_parallel_heavy else cfg_base_prior
    ord_prior = min(0.015, cfg_ord_prior * 0.35) if eff_parallel_heavy else cfg_ord_prior
    sample_limit = max(12, int(RUNTIME_CONFIG.get("parallel_group_sample_limit", 40)))
    gm_min_gold = float(RUNTIME_CONFIG.get("golden_mirror_min_gold_score", 0.22))
    gm_min_back_sim = float(RUNTIME_CONFIG.get("golden_mirror_min_back_sim", 0.74))
    canvas_min_weave = float(RUNTIME_CONFIG.get("canvas_min_weave_score", 0.48))
    canvas_strong_weave = float(RUNTIME_CONFIG.get("canvas_strong_weave_score", 0.68))
    var_margin = float(RUNTIME_CONFIG.get("variation_override_margin", 0.045))
    min_par_conf = float(RUNTIME_CONFIG.get("parallel_min_confidence", 0.75))
    min_grp_conf = float(RUNTIME_CONFIG.get("parallel_group_min_confidence", 0.78))
    fmt_mismatch_pen = float(RUNTIME_CONFIG.get("mini_format_mismatch_penalty", -0.35))
    mini_base_prior = float(RUNTIME_CONFIG.get("mini_base_prior_bonus", 0.055))
    ag_back_wt = float(RUNTIME_CONFIG.get("ag_back_visual_weight", 0.78))
    batch_sub_bonus = float(RUNTIME_CONFIG.get("batch_subset_prior_bonus", 0.025))

    card_geom = _detect_card_format_geometry(
        front_img, back_img, front_box, back_box, card_size_override=card_size_override
    )
    ag_ocr = _analyze_ag_back_ocr_signals([back_ocr_blob], card_number=card_number)

    has_base_valid = any(canonical_subset_key(s, set_name) == "BASE" for s in (valid_subsets or []))
    candidates_to_check = list(dict.fromkeys((["Base"] if has_base_valid else []) + [current_subset] + list(valid_subsets or [])))

    is_insert_family = not has_base_valid
    canonical_insert_root: Optional[str] = None
    canonical_insert_canon = ""
    if is_insert_family:
        for vs_cand in (valid_subsets or []):
            if vs_cand in (ordinary_roots or set()):
                canonical_insert_root = vs_cand
                break
        if canonical_insert_root is None:
            try:
                from Core.parallel_inference import detect_canonical_insert_root

                canonical_insert_root = detect_canonical_insert_root(candidates_to_check)
            except Exception:
                canonical_insert_root = None
        if canonical_insert_root:
            canonical_insert_canon = canonical_subset_key(canonical_insert_root, set_name)
            if canonical_insert_root not in candidates_to_check:
                candidates_to_check = [canonical_insert_root] + candidates_to_check

    has_canvas_in_cands = any(_is_canvas_subset(sc) for sc in candidates_to_check)
    canvas_weave_score = _measure_canvas_weave_score(scan_front_crop) if has_canvas_in_cands else 0.0
    has_black_in_cands = any(_is_black_border_subset(sc) for sc in candidates_to_check)
    black_border_score = _measure_black_border_score(scan_front_crop) if has_black_in_cands else 0.0
    has_gold_border_cands = any(_is_gold_border_subset(sc) for sc in candidates_to_check)
    gold_border_front_score = _measure_gold_border_front_score(scan_front_crop) if has_gold_border_cands else 0.0
    has_ag_back_tournament = any(
        _is_ag_back_subset(sc) or _is_brooklyn_back_subset(sc) or _is_no_number_subset(sc)
        for sc in candidates_to_check
    )

    scored: list[dict] = []
    rejected_notes: list[str] = []

    pr_map = print_run_map or {}
    walk_this_way_checked: Optional[tuple[bool, str]] = None

    # Locate Player A's exact Base (or Canonical Insert Root) reference for interior-anchored CIELAB
    # calibration and border-ring delta reference
    player_base_rgb: Optional[np.ndarray] = None
    base_ref_rgb: Optional[np.ndarray] = None
    anchor_ref_canon = "BASE" if has_base_valid else canonical_insert_canon
    raw_cnum_k = str(card_number or "").strip().lstrip("#")
    if anchor_ref_canon:
        for t_sub_b, t_bkt_b in set_tmpls.items():
            if isinstance(t_bkt_b, dict) and canonical_subset_key(t_sub_b, set_name) == anchor_ref_canon:
                b_cards_map = t_bkt_b.get("cards") or {}
                c_b_exact = b_cards_map.get(n_cnum) or b_cards_map.get(raw_cnum_k) or []
                for c_b in c_b_exact[:2]:
                    fp_b = c_b.get("front_path") or ""
                    if fp_b and Path(fp_b).exists():
                        try:
                            with Image.open(fp_b) as im_b_ref:
                                player_base_rgb = np.array(im_b_ref.convert("RGB"))
                            break
                        except Exception:
                            pass
                if player_base_rgb is not None:
                    break
        if player_base_rgb is None:
            for r_item_b in exact_card_revs:
                if canonical_subset_key(r_item_b[0], set_name) == anchor_ref_canon and len(r_item_b) >= 4 and r_item_b[3]:
                    if Path(r_item_b[3]).exists():
                        try:
                            with Image.open(r_item_b[3]) as im_b_ref:
                                player_base_rgb = np.array(im_b_ref.convert("RGB"))
                            break
                        except Exception:
                            pass
        base_ref_rgb = player_base_rgb
        if base_ref_rgb is None:
            for t_sub_b, t_bkt_b in set_tmpls.items():
                if isinstance(t_bkt_b, dict) and canonical_subset_key(t_sub_b, set_name) == anchor_ref_canon:
                    b_cards_map = t_bkt_b.get("cards") or {}
                    c_b_gen = list(b_cards_map.get("_GENERIC") or [])
                    if not c_b_gen:
                        for _other_list in b_cards_map.values():
                            if _other_list:
                                c_b_gen.append(_other_list[0])
                                break
                    for c_b in c_b_gen[:2]:
                        fp_b = c_b.get("front_path") or ""
                        if fp_b and Path(fp_b).exists():
                            try:
                                with Image.open(fp_b) as im_b_ref:
                                    base_ref_rgb = np.array(im_b_ref.convert("RGB"))
                                break
                            except Exception:
                                pass
                    if base_ref_rgb is not None:
                        break

    # Aspect-Constrained Inner-Card Locator + Base-Delta Hard-Lock Gate against Set Library `[Base]` `_F`
    from Core.parallel_inference import (
        evaluate_base_delta_gate,
        format_clean_top3_candidates,
        locate_inner_card_in_toploader,
        sanitize_parallel_candidates,
    )

    tl_front_loc = locate_inner_card_in_toploader(scan_front_crop, holder_type=holder_type, source_hint=source_hint)
    if tl_front_loc["is_toploader"]:
        scan_front_crop = tl_front_loc["inner_crop_rgb"]

    has_back_auto_relic = _back_ocr_has_relic_or_auto_text(back_ocr_blob) or _ocr_has_autograph_signal(back_ocr_blob)
    if has_base_valid and player_base_rgb is not None and not has_ag_back_tournament:
        base_delta_res = evaluate_base_delta_gate(
            scan_front_crop,
            player_base_rgb,
            holder_type="raw" if tl_front_loc["is_toploader"] else holder_type,
            source_hint=source_hint,
            stamped_serial=detected_serial_denom,
            has_back_auto_or_relic_ocr=has_back_auto_relic,
        )
        if base_delta_res.get("lock_base"):
            base_sub_name = next((s for s in candidates_to_check if canonical_subset_key(s, set_name) == "BASE"), "Base")
            base_whole_sim = _compute_single_side_whole_image_similarity(scan_front_crop, player_base_rgb)
            b_front_rel = ""
            for t_sub_b, t_bkt_b in set_tmpls.items():
                if isinstance(t_bkt_b, dict) and canonical_subset_key(t_sub_b, set_name) == "BASE":
                    c_b_exact = (t_bkt_b.get("cards") or {}).get(n_cnum) or (t_bkt_b.get("cards") or {}).get(raw_cnum_k) or []
                    if c_b_exact and c_b_exact[0].get("front_path"):
                        b_front_rel = _format_rel_template_ref(Path(c_b_exact[0]["front_path"]), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
                        break
            clean_top3 = format_clean_top3_candidates([(base_sub_name, base_whole_sim)], valid_subsets=valid_subsets, set_name=set_name)
            return {
                "subset": base_sub_name,
                "score": round(float(base_whole_sim), 4),
                "exact_parallel_ref_sim": round(float(base_whole_sim), 4),
                "verified_parallel_lock": True,
                "self_corrected": (canonical_subset_key(current_subset, set_name) != "BASE"),
                "is_ambiguous": False,
                "top3_str": clean_top3,
                "Parallel_Candidates": base_sub_name,
                "parallel_candidates": [base_sub_name],
                "Identification_Signals": base_delta_res["reason"],
                "front_rel": b_front_rel,
                "back_rel": "",
                "note": base_delta_res["reason"],
            }

    # Interior-anchored CIELAB calibration (fixes scanner exposure/white balance without washing out borders)
    scan_front_cal = scan_front_crop
    if player_base_rgb is not None and bool(RUNTIME_CONFIG.get("enable_lab_interior_calibration", True)):
        try:
            from Core.color_calibration import calibrate_scan_to_reference

            scan_front_cal = calibrate_scan_to_reference(
                scan_front_crop, player_base_rgb, interior_margin=0.15
            )
        except Exception:
            scan_front_cal = scan_front_crop

    # Compute border foil signature and optional neural descriptor on the calibrated tight crop
    q_border_sig = _compute_border_foil_signature(scan_front_cal)
    q_par_desc = scan_front_desc if allow_neural else None
    if allow_neural and q_par_desc is None and is_neural_embeddings_enabled():
        try:
            eng_par = get_neural_embedding_engine(load_now=True)
            if eng_par is not None and eng_par.is_ready:
                q_par_desc = eng_par.extract_descriptor(scan_front_cal, include_color_foil=True)
        except Exception:
            q_par_desc = None
    elif allow_neural and isinstance(q_par_desc, dict) and q_par_desc.get("color_foil_vec") is None and is_neural_embeddings_enabled():
        try:
            from Core.neural_vision import extract_color_foil_descriptor
            q_par_desc = dict(q_par_desc)
            q_par_desc["color_foil_vec"] = extract_color_foil_descriptor(scan_front_cal)
        except Exception:
            pass

    active_proto_bank = prototype_bank if prototype_bank is not None else _get_lazy_scanner_prototype_bank()

    # Zero-shot parallel inference when at least one candidate lacks direct Player A reference imagery
    zs_by_canon: dict[str, Any] = {}
    if bool(RUNTIME_CONFIG.get("enable_zeroshot_parallel_inference", True)):
        try:
            zs_by_canon = _run_zeroshot_parallel_tournament(
                scan_front_cal=scan_front_cal,
                set_name=set_name,
                card_number=card_number,
                candidates_to_check=candidates_to_check,
                set_tmpls=set_tmpls,
                exact_card_revs=exact_card_revs,
                set_rev_pars=set_rev_pars,
                prototype_bank=active_proto_bank,
                scanner_source=scanner_source,
                canonical_insert_root=canonical_insert_root,
            )
        except Exception:
            zs_by_canon = {}

    # For parallel-heavy sets (>18 candidates), shortlist to top 15 by ZeroShot score while
    # ALWAYS preserving Base, canonical_insert_root, current_subset, and any serial-number-matched subsets.
    eff_sample_limit = min(sample_limit, 12) if len(candidates_to_check) > 20 else sample_limit
    if len(candidates_to_check) > 18:
        cur_canon_keep = canonical_subset_key(current_subset, set_name)
        det_sn_keep = format_print_run(detected_serial_denom or "")
        pinned_cands: list[str] = []
        rankable_cands: list[tuple[float, str]] = []
        for sc_c in candidates_to_check:
            sc_canon = canonical_subset_key(sc_c, set_name)
            exp_pr_c = (
                pr_map.get((set_name, sc_c, n_cnum))
                or pr_map.get((set_name, sc_c, str(card_number).lstrip("#")))
                or ""
            )
            c_pr_d = _extract_subset_print_run_denom(sc_c, exp_pr_c)
            is_sn_hit = bool(det_sn_keep and c_pr_d and det_sn_keep == c_pr_d)
            if (
                sc_canon == "BASE"
                or (canonical_insert_canon and sc_canon == canonical_insert_canon)
                or sc_canon == cur_canon_keep
                or is_sn_hit
            ):
                pinned_cands.append(sc_c)
            else:
                zs_sc_obj = zs_by_canon.get(sc_canon)
                zs_sc_val = float(zs_sc_obj.total_score) if zs_sc_obj is not None else 0.0
                rankable_cands.append((zs_sc_val, sc_c))
        rankable_cands.sort(key=lambda kv: kv[0], reverse=True)
        candidates_to_check = pinned_cands + [c for _, c in rankable_cands[:15]]

    for sub_cand in candidates_to_check:
        sub_canon = canonical_subset_key(sub_cand, set_name)
        sub_fmt = _classify_subset_physical_format(sub_cand, set_name=set_name, template_catalog=template_catalog)
        is_mini_sub = (sub_fmt == "MINI")
        is_ord_mini = _is_ordinary_mini_subset(sub_cand, set_name)
        is_base = (sub_canon == "BASE")
        is_canon_ins_root = bool(is_insert_family and canonical_insert_canon and sub_canon == canonical_insert_canon)
        is_gm = _is_golden_mirror_subset(sub_cand)
        is_canvas = _is_canvas_subset(sub_cand)
        is_var = _is_variation_or_error_subset(sub_cand)
        is_relic = _is_relic_or_auto_subset(sub_cand)
        is_ag_bk = _is_ag_back_subset(sub_cand)
        is_bklyn_bk = _is_brooklyn_back_subset(sub_cand)
        is_nonum_bk = _is_no_number_subset(sub_cand)
        is_black_bdr = _is_black_border_subset(sub_cand)
        is_gold_bdr = _is_gold_border_subset(sub_cand)
        is_back_diff = is_gm or is_ag_bk or is_bklyn_bk or is_nonum_bk or any(bk in sub_canon for bk in _BACK_DIFFERENTIATED_KEYWORDS)
        fw_wt, bw_wt = _get_dynamic_front_back_weights(sub_cand, set_name=set_name, card_attributes=card_attributes)

        # Hard physical format filter: skip impossible format mismatches early when valid same-format candidates exist
        if card_geom["is_mini"] and not is_mini_sub:
            rejected_notes.append(f"FmtReject({sub_cand}:NotMini)")
            continue
        if card_geom["is_standard"] and is_mini_sub:
            rejected_notes.append(f"FmtReject({sub_cand}:NotStd)")
            continue
        expected_pr = (
            pr_map.get((set_name, sub_cand, n_cnum))
            or pr_map.get((set_name, sub_cand, str(card_number).lstrip("#")))
            or ""
        )
        cand_pr_denom = _extract_subset_print_run_denom(sub_cand, expected_pr)
        det_sn_clean = format_print_run(detected_serial_denom or "")
        sn_matches_cand = bool(det_sn_clean and cand_pr_denom and det_sn_clean == cand_pr_denom)

        # Mandatory Front-OCR gate for "Walk This Way" variation
        if "WALK THIS WAY" in str(sub_cand).upper() or "WALKTHISWAY" in sub_canon:
            if walk_this_way_checked is None:
                walk_this_way_checked = _check_front_ocr_for_named_variation(front_img, front_box, sub_cand)
            if not walk_this_way_checked[0]:
                rejected_notes.append(walk_this_way_checked[1])
                continue

        exact_pairs: list[tuple[str, str]] = []
        exemplar_front_paths: list[str] = []
        exemplar_back_paths: list[str] = []

        for t_sub, t_bkt in set_tmpls.items():
            if not isinstance(t_bkt, dict):
                continue
            if canonical_subset_key(t_sub, set_name) == sub_canon:
                cards_map = t_bkt.get("cards") or {}
                exact_c_list = cards_map.get(n_cnum) or cards_map.get(raw_cnum_k) or []
                for c_rec in exact_c_list[:2]:
                    if c_rec.get("front_path"):
                        exact_pairs.append((c_rec.get("front_path", ""), c_rec.get("back_path", "")))
                other_recs = [
                    c_list[0] for k_cn, c_list in cards_map.items()
                    if k_cn not in (n_cnum, raw_cnum_k, "_GENERIC") and c_list and c_list[0].get("front_path")
                ]
                if len(other_recs) > eff_sample_limit:
                    step = max(1, len(other_recs) // eff_sample_limit)
                    other_recs = other_recs[::step][:eff_sample_limit]
                for rec_e in other_recs:
                    fp_e = rec_e.get("front_path") or ""
                    bp_e = rec_e.get("back_path") or ""
                    if fp_e:
                        exemplar_front_paths.append(fp_e)
                    if bp_e:
                        exemplar_back_paths.append(bp_e)

        for r_item in exact_card_revs:
            if canonical_subset_key(r_item[0], set_name) == sub_canon and len(r_item) >= 4 and r_item[3]:
                exact_pairs.append((r_item[3], r_item[4] if len(r_item) >= 5 else ""))

        if len(exemplar_front_paths) < eff_sample_limit:
            for p_sub, p_list in set_rev_pars.items():
                if canonical_subset_key(p_sub, set_name) == sub_canon:
                    for p_it in p_list:
                        fp_p = p_it.get("front_path", "") if isinstance(p_it, dict) else ""
                        bp_p = p_it.get("back_path", "") if isinstance(p_it, dict) else ""
                        if fp_p and fp_p not in exemplar_front_paths:
                            exemplar_front_paths.append(fp_p)
                        if bp_p and bp_p not in exemplar_back_paths:
                            exemplar_back_paths.append(bp_p)
                        if len(exemplar_front_paths) >= eff_sample_limit:
                            break

        zs_cand = zs_by_canon.get(sub_canon)
        has_zs_evidence = (
            zs_cand is not None
            and not is_var
            and not is_relic
            and not is_gm
            and not is_back_diff
            and (
                zs_cand.style_delta_sim is not None
                or zs_cand.prototype_sim is not None
                or (zs_cand.color_sim is not None and zs_cand.finish_sim is not None)
            )
        )
        best_exact_border = None

        if not exact_pairs and not exemplar_front_paths:
            if has_zs_evidence and not (sn_matches_cand and zs_cand.style_delta_sim is None and zs_cand.breakdown.get("color_ref_count", 0) == 0):
                front_combined = float(zs_cand.total_score)
                detail = (
                    f"ZS:{zs_cand.total_score:.2f}"
                    f"(C={zs_cand.color_sim if zs_cand.color_sim is not None else 0.0:.2f},"
                    f"F={zs_cand.finish_sim if zs_cand.finish_sim is not None else 0.0:.2f})"
                )
                src_kind = "ZeroShotFactorized"
                group_back_sim = None
                best_exact_whole = None
                best_exact_front = None
                best_exact_back = None
                best_fp, best_bp = "", ""
            elif sn_matches_cand:
                # Allow a serial-matched parallel into scoring even without reference imagery
                prior_bonus_sn, sn_note_sn = _compute_rarity_and_sn_prior_adjustment(
                    subset_name=sub_cand,
                    set_name=set_name,
                    expected_print_run=cand_pr_denom,
                    detected_serial_denom=detected_serial_denom,
                    is_base=is_base,
                    is_ordinary_root=(sub_cand in ordinary_roots or is_canon_ins_root),
                    parallel_heavy_mode=parallel_heavy_mode,
                )
                bdr_sn = score_border_ring_parallel(
                    scan_front_cal,
                    subset_name=sub_cand,
                    base_ref=base_ref_rgb,
                    scan_already_cropped=True,
                    refs_already_cropped=True,
                    is_insert_family=is_insert_family,
                    is_canonical_insert_root=is_canon_ins_root,
                )
                raw_sn = 0.78
                adj_sn = raw_sn + prior_bonus_sn + float(bdr_sn["score_delta"])
                detail_sn = f"SN_Only(#/{det_sn_clean})"
                if bdr_sn["reason"]:
                    detail_sn = f"{detail_sn}|{bdr_sn['reason']}"
                scored.append({
                    "subset": sub_cand,
                    "sub_canon": sub_canon,
                    "is_base": is_base,
                    "is_canon_ins_root": is_canon_ins_root,
                    "is_ord_mini": is_ord_mini,
                    "is_mini_sub": is_mini_sub,
                    "is_gm": is_gm,
                    "is_canvas": is_canvas,
                    "is_black_bdr": is_black_bdr,
                    "is_gold_bdr": is_gold_bdr,
                    "is_var": is_var,
                    "is_relic": is_relic,
                    "cand_pr_denom": cand_pr_denom,
                    "sn_matches_cand": True,
                    "has_exact": False,
                    "exact_whole": None,
                    "exact_front": None,
                    "exact_border": None,
                    "back_sim": None,
                    "bdr_score_delta": float(bdr_sn["score_delta"]),
                    "zs_explicit_ev": True,
                    "raw_score": round(raw_sn, 4),
                    "adj_score": round(adj_sn, 4),
                    "detail": detail_sn,
                    "src_kind": "SerialNumber",
                    "front_rel": "",
                    "back_rel": "",
                })
                continue
            elif is_canon_ins_root:
                # Preserve unindexed Canonical Base-Insert Root in tournament so strong insert prior
                # anchors against unindexed/exemplar-only Pink Foil / Green Foil / Koi Fish parallels!
                front_combined = 0.76
                detail = "CanonInsertAnchor"
                src_kind = "CanonInsertPrior"
                group_back_sim = None
                best_exact_whole = None
                best_exact_front = None
                best_exact_back = None
                best_fp, best_bp = "", ""
            else:
                continue

        if not exact_pairs and not exemplar_front_paths:
            pass
        else:
            if allow_neural and q_par_desc is not None and is_neural_embeddings_enabled():
                par_batch_paths = [fp_s for fp_s, _ in exact_pairs[:2] if fp_s] + [
                    ex_fp for ex_fp in exemplar_front_paths[:eff_sample_limit] if ex_fp
                ]
                if par_batch_paths:
                    precompute_batch_image_descriptors(par_batch_paths, require_multiregion=True)

            par_match_mode = "variation" if is_var else ("back_diff" if is_back_diff else "parallel")
            best_exact_whole = None
            best_exact_front = None
            best_exact_back = None
            best_exact_border = None
            best_fp, best_bp = "", ""
            for fp_s, bp_s in exact_pairs[:2]:
                if not fp_s or not Path(fp_s).exists():
                    continue
                try:
                    with Image.open(fp_s) as tf_im:
                        tf_arr = np.array(tf_im.convert("RGB"))
                    f_sim_raw = _compute_single_side_whole_image_similarity(scan_front_cal, tf_arr)
                    # Blend DINOv2 multi-region similarity strongly for Image/Photo Variations (60%) & parallel checks (38%)
                    n_wt_par = 0.60 if is_var else (0.38 if not is_back_diff else 0.22)
                    f_sim, _ = _compute_hybrid_neural_sim(
                        scan_front_cal,
                        f_sim_raw,
                        ref_path=fp_s,
                        ref_crop_rgb=tf_arr,
                        neural_weight=n_wt_par,
                        scan_desc=q_par_desc,
                        match_mode=par_match_mode,
                        allow_neural=allow_neural,
                    )
                    b_sim = None
                    if scan_back_crop is not None and bp_s and Path(bp_s).exists():
                        with Image.open(bp_s) as tb_im:
                            tb_arr = np.array(tb_im.convert("RGB"))
                        b_sim = _compute_single_side_whole_image_similarity(scan_back_crop, tb_arr)
                    whole_s = (fw_wt * f_sim + bw_wt * b_sim) if b_sim is not None else f_sim
                    ref_bsig = _get_lazy_border_foil_signature(fp_s)
                    b_foil_s = float(np.dot(q_border_sig, ref_bsig)) if ref_bsig is not None else whole_s
                    if best_exact_whole is None or whole_s > best_exact_whole:
                        best_exact_whole = whole_s
                        best_exact_front = f_sim
                        best_exact_back = b_sim
                        best_exact_border = b_foil_s
                        best_fp, best_bp = fp_s, bp_s
                except Exception:
                    continue

            ex_scores = []
            parallel_consistency = None
            # Disable `Grp:` batch-group parallel contagion unless `parallel_heavy_stack == True` (or back-differentiated / Base)
            allow_group_scoring = bool(eff_parallel_heavy or is_base or is_canon_ins_root or is_back_diff)
            if allow_group_scoring:
                if allow_neural and q_par_desc is not None and exemplar_front_paths and is_neural_embeddings_enabled():
                    parallel_consistency = score_parallel_group_vectorized(
                        q_par_desc, exemplar_front_paths[:eff_sample_limit], top_k=5
                    )
                if parallel_consistency is None:
                    for ex_fp in exemplar_front_paths[:eff_sample_limit]:
                        ex_sig = _get_lazy_border_foil_signature(ex_fp)
                        if ex_sig is not None:
                            ex_scores.append(float(np.dot(q_border_sig, ex_sig)))
                    ex_scores.sort(reverse=True)
                    top_k_grp = ex_scores[: min(5, len(ex_scores))]
                    parallel_consistency = float(np.mean(top_k_grp)) if top_k_grp else None
            ex_count_n = len(ex_scores) if ex_scores else len(exemplar_front_paths[:eff_sample_limit])

            # Compute group back similarity across ALL back-differentiated AND competing Mini/Base subsets!
            group_back_sim = best_exact_back
            need_group_back = is_back_diff or (has_ag_back_tournament and (is_mini_sub or is_base))
            if need_group_back and group_back_sim is None and scan_back_crop is not None and exemplar_back_paths:
                group_back_sim = _compute_subset_group_back_similarity(scan_back_crop, exemplar_back_paths, max_samples=8)

            if not best_fp and exemplar_front_paths:
                best_fp = exemplar_front_paths[0]
            if not best_bp and exemplar_back_paths:
                best_bp = exemplar_back_paths[0]

            if best_exact_whole is not None:
                if parallel_consistency is not None and eff_parallel_heavy:
                    front_combined = 0.54 * best_exact_whole + 0.28 * float(best_exact_border or best_exact_whole) + 0.18 * parallel_consistency
                    detail = f"1v1:{best_exact_whole:.2f};Foil:{best_exact_border:.2f};Grp:{parallel_consistency:.2f}(n={ex_count_n})"
                else:
                    front_combined = 0.64 * best_exact_whole + 0.36 * float(best_exact_border or best_exact_whole)
                    detail = f"1v1:{best_exact_whole:.2f};Foil:{best_exact_border:.2f}"
                if zs_cand is not None and not is_base and not is_canon_ins_root and not is_var and not is_relic and not is_gm and not is_back_diff:
                    front_combined = 0.62 * front_combined + 0.38 * float(zs_cand.total_score)
                    detail = f"{detail};ZS:{zs_cand.total_score:.2f}"
                src_kind = "Exact1v1"
            elif parallel_consistency is not None and eff_parallel_heavy:
                if has_zs_evidence and not is_canon_ins_root:
                    front_combined = 0.72 * float(zs_cand.total_score) + 0.28 * parallel_consistency
                    detail = f"ParGrp:{parallel_consistency:.2f}(n={ex_count_n});ZS:{zs_cand.total_score:.2f}"
                    src_kind = "ZeroShot+Group"
                else:
                    front_combined = parallel_consistency
                    detail = f"ParGrp:{parallel_consistency:.2f}(n={ex_count_n})"
                    src_kind = "ParallelGroup"
            elif has_zs_evidence:
                front_combined = float(zs_cand.total_score)
                detail = f"ZS:{zs_cand.total_score:.2f}"
                src_kind = "ZeroShotFactorized"
            elif group_back_sim is not None:
                front_combined = group_back_sim
                detail = f"BackOnly:{group_back_sim:.2f}"
                src_kind = "BackExemplars"
            else:
                continue

        # Integrate Back Visual Similarity directly into raw_score for A&G Back / Brooklyn / Mini Back tournaments!
        if has_ag_back_tournament and group_back_sim is not None and (is_back_diff or is_ord_mini or (card_geom["is_mini"] and is_mini_sub and not is_black_bdr and not is_gold_bdr)):
            raw_score = (1.0 - ag_back_wt) * front_combined + ag_back_wt * group_back_sim
            detail = f"BackVis:{group_back_sim:.2f}|{detail}"
            src_kind = "Back+Front"
        elif is_back_diff and group_back_sim is not None and best_exact_back is None:
            raw_score = 0.40 * front_combined + 0.60 * group_back_sim
            detail = f"BackGrp:{group_back_sim:.2f}|{detail}"
        else:
            raw_score = front_combined

        # Base / Canonical Insert / Ordinary Mini / Rarity / Serial Number priors
        if card_geom["is_mini"] and is_ord_mini:
            prior_bonus = mini_base_prior
            sn_note = f"MiniBasePrior({card_geom['format_label']})"
        else:
            prior_bonus, sn_note = _compute_rarity_and_sn_prior_adjustment(
                subset_name=sub_cand,
                set_name=set_name,
                expected_print_run=expected_pr,
                detected_serial_denom=detected_serial_denom,
                is_base=is_base,
                is_ordinary_root=(sub_cand in ordinary_roots or is_canon_ins_root),
                parallel_heavy_mode=eff_parallel_heavy,
            )
            if is_canon_ins_root:
                target_ins_prior = min(0.035, cfg_ins_canon_prior * 0.5) if eff_parallel_heavy else cfg_ins_canon_prior
                if prior_bonus < target_ins_prior:
                    prior_bonus = target_ins_prior
                sn_note = f"{sn_note}+CanonInsertPrior" if sn_note else "CanonInsertPrior"

        # Soft Batch Subset Prior ONLY for Base/canonical-insert-root OR when `parallel_heavy_stack == True`
        if (
            batch_dominant_subset_canon
            and sub_canon == batch_dominant_subset_canon
            and (eff_parallel_heavy or is_base or is_canon_ins_root)
        ):
            prior_bonus += batch_sub_bonus
            detail = f"{detail};BatchSubPrior"

        # Back OCR & Front Border physical corroboration for Allen & Ginter Minis
        if is_bklyn_bk:
            if ag_ocr["has_brooklyn_text"]:
                prior_bonus += 0.12
                detail = f"{detail}|BklynOCR"
            elif not (detected_serial_denom and str(detected_serial_denom) == "25"):
                prior_bonus -= 0.08
        elif is_nonum_bk:
            if ag_ocr["card_number_on_back"]:
                prior_bonus -= 0.14
                detail = f"{detail}|HasBackNum"
            elif ag_ocr["has_ag_ad_text"]:
                prior_bonus += 0.05
        elif is_ag_bk:
            if ag_ocr["has_ag_ad_text"]:
                prior_bonus += 0.07
                detail = f"{detail}|AGBackOCR"
            elif ag_ocr["has_standard_bio_stats"] and not ag_ocr["has_ag_ad_text"]:
                prior_bonus -= 0.09
                detail = f"{detail}|BioOnBack"
        elif is_ord_mini and has_ag_back_tournament:
            if ag_ocr["has_standard_bio_stats"]:
                prior_bonus += 0.05
                detail = f"{detail}|StdBioOCR"
            elif ag_ocr["has_ag_ad_text"] and not ag_ocr["has_standard_bio_stats"]:
                prior_bonus -= 0.08
                detail = f"{detail}|AGAdDetected"

        if is_black_bdr:
            if black_border_score >= 0.45:
                prior_bonus += 0.10
            detail = f"{detail}|BlkBdr:{black_border_score:.2f}"
        if is_gold_bdr:
            if gold_border_front_score >= 0.40:
                prior_bonus += 0.08
            detail = f"{detail}|GldBdr:{gold_border_front_score:.2f}"

        if is_canvas and canvas_weave_score >= canvas_strong_weave:
            prior_bonus += 0.03
            detail = f"{detail}|Weave:{canvas_weave_score:.2f}"
        elif is_canvas:
            detail = f"{detail}|Weave:{canvas_weave_score:.2f}"

        if cmp_hint_subset and canonical_subset_key(cmp_hint_subset, set_name) == sub_canon:
            prior_bonus += float(RUNTIME_CONFIG.get("cmp_match_bonus", 0.035))

        cand_ref_rgb: Optional[np.ndarray] = None
        if best_fp and not is_base and not is_canon_ins_root:
            cand_ref_rgb = _get_cached_cand_ref_rgb(best_fp)
        bdr_ring_res = score_border_ring_parallel(
            scan_front_cal,
            subset_name=sub_cand,
            base_ref=base_ref_rgb,
            candidate_ref=cand_ref_rgb,
            scan_already_cropped=True,
            refs_already_cropped=True,
            is_insert_family=is_insert_family,
            is_canonical_insert_root=is_canon_ins_root,
        )
        if bdr_ring_res["score_delta"] != 0.0:
            prior_bonus += float(bdr_ring_res["score_delta"])
        if bdr_ring_res["reason"]:
            detail = f"{detail}|{bdr_ring_res['reason']}"

        if _ocr_has_autograph_signal(back_ocr_blob) and _is_autograph_subset(sub_cand, card_attributes=card_attributes):
            prior_bonus += 0.12
            detail = f"{detail}|AutoOCRBoost"

        if sn_note:
            detail = f"{detail}|{sn_note}"

        zs_explicit_ev = bool(
            zs_cand is not None and zs_cand.breakdown.get("insert_explicit_color_foil_evidence", 0.0) >= 0.5
        )
        scored.append({
            "subset": sub_cand,
            "sub_canon": sub_canon,
            "is_base": is_base,
            "is_canon_ins_root": is_canon_ins_root,
            "is_ord_mini": is_ord_mini,
            "is_mini_sub": is_mini_sub,
            "is_gm": is_gm,
            "is_canvas": is_canvas,
            "is_black_bdr": is_black_bdr,
            "is_gold_bdr": is_gold_bdr,
            "is_var": is_var,
            "is_relic": is_relic,
            "cand_pr_denom": cand_pr_denom,
            "sn_matches_cand": sn_matches_cand,
            "has_exact": best_exact_whole is not None,
            "exact_whole": best_exact_whole,
            "exact_front": best_exact_front,
            "exact_border": best_exact_border,
            "back_sim": group_back_sim,
            "bdr_score_delta": float(bdr_ring_res["score_delta"]),
            "zs_explicit_ev": zs_explicit_ev,
            "raw_score": round(float(raw_score), 4),
            "adj_score": round(float(raw_score + prior_bonus), 4),
            "detail": detail,
            "src_kind": src_kind,
            "front_rel": _format_rel_template_ref(Path(best_fp), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR) if best_fp else "",
            "back_rel": _format_rel_template_ref(Path(best_bp), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR) if best_bp else "",
        })

    if not scored:
        fb_sub_no_ref = "Base" if has_base_valid else (canonical_insert_root or current_subset)
        clean_cands_nr, _ = sanitize_parallel_candidates([fb_sub_no_ref], valid_subsets=valid_subsets, set_name=set_name)
        return {
            "subset": fb_sub_no_ref,
            "score": 0.0,
            "exact_parallel_ref_sim": None,
            "verified_parallel_lock": False,
            "self_corrected": False,
            "is_ambiguous": True,
            "top3_str": format_clean_top3_candidates([(c, 0.0) for c in clean_cands_nr], valid_subsets=valid_subsets, set_name=set_name),
            "Parallel_Candidates": " | ".join(clean_cands_nr),
            "parallel_candidates": clean_cands_nr,
            "Identification_Signals": "NoParallelRefs",
            "front_rel": "",
            "back_rel": "",
            "note": "NoParallelRefs",
        }

    base_entry = next((x for x in scored if x["is_base"]), None)
    canon_ins_entry = next((x for x in scored if x.get("is_canon_ins_root")), None)
    anchor_entry = base_entry if base_entry is not None else canon_ins_entry
    base_raw = anchor_entry["raw_score"] if anchor_entry else 0.0
    base_back_sim = anchor_entry["back_sim"] if (anchor_entry and anchor_entry["back_sim"] is not None) else 0.0

    det_sn_val = format_print_run(detected_serial_denom or "")
    has_numbered_in_scored = any(
        bool(x.get("cand_pr_denom"))
        for x in scored
        if not x["is_base"] and not x.get("is_canon_ins_root")
    )

    validated: list[dict] = []
    for item in scored:
        if item["is_base"]:
            if det_sn_val and has_numbered_in_scored:
                rejected_notes.append(f"SN_BaseDisqualified(#/{det_sn_val})")
                continue
            validated.append(item)
            continue

        if item.get("is_canon_ins_root"):
            if det_sn_val and has_numbered_in_scored and not item.get("cand_pr_denom"):
                rejected_notes.append(f"SN_InsertRootDisqualified(#/{det_sn_val})")
                continue
            validated.append(item)
            continue

        # Strong Base-Insert Prior Gate: non-canonical insert parallels (Pink Foil, Green Foil, Koi Fish, etc.)
        # must clear BOTH `>= ins_override_margin` (0.06) score margin AND explicit color/foil evidence!
        if is_insert_family and canon_ins_entry is not None and not item.get("sn_matches_cand"):
            raw_margin_vs_ins = float(item["raw_score"] - canon_ins_entry["raw_score"])
            exact_bdr_delta = (
                float(item["exact_border"] - canon_ins_entry["exact_border"])
                if (item.get("exact_border") is not None and canon_ins_entry.get("exact_border") is not None)
                else 0.0
            )
            has_explicit_ins_ev = bool(
                item.get("bdr_score_delta", 0.0) >= 0.025
                or item.get("zs_explicit_ev", False)
                or exact_bdr_delta >= ins_override_margin
                or (item.get("is_black_bdr") and black_border_score >= 0.45)
                or (item.get("is_gold_bdr") and gold_border_front_score >= 0.40)
                or (item.get("is_canvas") and canvas_weave_score >= canvas_strong_weave)
            )
            if raw_margin_vs_ins < ins_override_margin or not has_explicit_ins_ev:
                rejected_notes.append(
                    f"InsertPriorGate({item['subset']}:dRaw={raw_margin_vs_ins:+.3f},ev={int(has_explicit_ins_ev)})"
                )
                continue

        if item["is_gm"]:
            gm_back_ok = False
            if item["back_sim"] is not None:
                if (item["back_sim"] >= gm_min_back_sim and gold_back_score >= 0.15 and item["back_sim"] >= base_back_sim + 0.025) or (
                    gold_back_score >= 0.30 and item["back_sim"] >= base_back_sim
                ):
                    gm_back_ok = True
            else:
                if gold_back_score >= max(0.28, gm_min_gold) and item["has_exact"] and item["raw_score"] >= base_raw + 0.04:
                    gm_back_ok = True
            if not gm_back_ok:
                rejected_notes.append(f"GM_BackRejected(gold={gold_back_score:.2f},bSim={item['back_sim'] or 0:.2f})")
                continue

        elif item.get("is_canvas"):
            if canvas_weave_score < canvas_min_weave:
                rejected_notes.append(f"Canvas_SmoothPaperRejected(weave={canvas_weave_score:.2f})")
                continue

        elif item.get("is_black_bdr"):
            if black_border_score < 0.28:
                rejected_notes.append(f"BlackBorder_Rejected(blk={black_border_score:.2f})")
                continue

        elif item.get("is_gold_bdr"):
            if gold_border_front_score < 0.22:
                rejected_notes.append(f"GoldBorder_Rejected(gld={gold_border_front_score:.2f})")
                continue

        elif item["is_var"]:
            if not item["has_exact"] or item["raw_score"] < 0.78 or (anchor_entry is not None and item["raw_score"] < base_raw + var_margin):
                rejected_notes.append(f"VarRejected({item['subset']}:{item['raw_score']:.2f})")
                continue

        elif item["is_relic"]:
            is_plain_num = str(card_number or "").strip().lstrip("#").isdigit()
            has_ocr_cert = _back_ocr_has_relic_or_auto_text(back_ocr_blob) or _ocr_has_autograph_signal(back_ocr_blob)
            if is_plain_num and not has_ocr_cert:
                if not item["has_exact"] or item["raw_score"] < 0.85 or (anchor_entry is not None and item["raw_score"] < base_raw + 0.07):
                    rejected_notes.append(f"RelicRejected({item['subset']}:NoBackCert)")
                    continue

        else:
            req_conf = 0.45 if item.get("sn_matches_cand") else (min_par_conf if item["has_exact"] else min_grp_conf)
            if item["raw_score"] < req_conf:
                rejected_notes.append(f"ParLowConf({item['subset']}:{item['raw_score']:.2f})")
                continue

        validated.append(item)

    if not validated:
        if base_entry is not None:
            validated = [base_entry]
        elif canon_ins_entry is not None:
            validated = [canon_ins_entry]
        else:
            fallback_sub = "Base" if has_base_valid else (canonical_insert_root or current_subset)
            clean_fb_cands, _ = sanitize_parallel_candidates([fallback_sub], valid_subsets=valid_subsets, set_name=set_name)
            rej_sig_str = "Rej:" + ",".join(rejected_notes[:3]) if rejected_notes else "ParallelRejected->Root"
            return {
                "subset": fallback_sub,
                "score": 0.0,
                "exact_parallel_ref_sim": None,
                "verified_parallel_lock": False,
                "self_corrected": (canonical_subset_key(current_subset, set_name) != canonical_subset_key(fallback_sub, set_name)),
                "is_ambiguous": True,
                "top3_str": format_clean_top3_candidates([(c, 0.0) for c in clean_fb_cands], valid_subsets=valid_subsets, set_name=set_name),
                "Parallel_Candidates": " | ".join(clean_fb_cands),
                "parallel_candidates": clean_fb_cands,
                "Identification_Signals": rej_sig_str,
                "front_rel": "",
                "back_rel": "",
                "note": "+".join(rejected_notes[:2]) or "ParallelRejected->Root",
            }

    validated.sort(key=lambda x: x["adj_score"], reverse=True)
    winner = validated[0]
    runner = validated[1] if len(validated) > 1 else None
    margin = (winner["adj_score"] - runner["adj_score"]) if runner else 0.15

    cur_in_val = next((x for x in validated if x["sub_canon"] == canonical_subset_key(current_subset, set_name)), None)
    sc_margin = float(RUNTIME_CONFIG.get("parallel_self_correct_margin", 0.025))

    self_corrected = False
    if cur_in_val is None:
        chosen = winner
        self_corrected = (winner["sub_canon"] != canonical_subset_key(current_subset, set_name))
    elif winner["sub_canon"] != cur_in_val["sub_canon"] and (winner["adj_score"] - cur_in_val["adj_score"]) >= sc_margin:
        chosen = winner
        self_corrected = True
    else:
        chosen = cur_in_val

    is_anchor_winner = bool(chosen["is_base"] or chosen.get("is_canon_ins_root"))
    is_ambiguous = (
        (chosen["raw_score"] < min_par_conf and chosen.get("src_kind") != "CanonInsertPrior")
        or (not is_anchor_winner and runner is not None and margin < 0.020)
    )
    out_score = 0.0 if chosen.get("src_kind") == "CanonInsertPrior" else float(chosen["raw_score"])

    # Clean `top3_str` & `Parallel_Candidates`: ONLY valid checklist Subset names, zero telemetry leakage!
    scored_pairs_clean = [
        (str(x["subset"]), 0.0 if x.get("src_kind") == "CanonInsertPrior" else float(x["raw_score"]))
        for x in validated[:4]
    ]
    top3_str = format_clean_top3_candidates(scored_pairs_clean, valid_subsets=valid_subsets, set_name=set_name, max_items=3)
    clean_par_list, _ = sanitize_parallel_candidates([p[0] for p in scored_pairs_clean[:3]], valid_subsets=valid_subsets, set_name=set_name)

    diag_parts = [f"{x['subset']}[{str(x['detail']).replace('|', ';')}]" for x in validated[:3]]
    if rejected_notes:
        diag_parts.append(f"Rej:{','.join(rejected_notes[:3])}")
    diag_signals_str = "+".join(diag_parts)

    if self_corrected:
        note = f"ParallelSelfCorrected({current_subset}->{chosen['subset']})"
    elif rejected_notes:
        note = f"Validated({chosen['subset']}:{chosen['raw_score']:.2f})+" + "+".join(rejected_notes[:2])
    else:
        note = f"VisualVerified({chosen['src_kind']}:{chosen['raw_score']:.2f})"
    if diag_signals_str:
        note = f"{note}+{diag_signals_str}"

    exact_ref_sim: Optional[float] = None
    if chosen.get("has_exact") and chosen.get("exact_whole") is not None:
        exact_ref_sim = round(
            max(float(chosen["exact_whole"]), float(chosen.get("exact_front") or 0.0)),
            4,
        )
    sn_matching_count = sum(1 for x in scored if x.get("sn_matches_cand"))
    unique_sn_lock = bool(chosen.get("sn_matches_cand") and sn_matching_count == 1)
    verified_parallel_lock = bool(
        is_anchor_winner
        or (exact_ref_sim is not None and exact_ref_sim >= 0.84)
        or (unique_sn_lock and not _is_mandatory_visual_confirm_variation(chosen["subset"], card_attributes))
    )

    return {
        "subset": chosen["subset"],
        "score": out_score,
        "exact_parallel_ref_sim": exact_ref_sim,
        "verified_parallel_lock": verified_parallel_lock,
        "self_corrected": self_corrected,
        "is_ambiguous": is_ambiguous,
        "top3_str": top3_str,
        "Parallel_Candidates": " | ".join(clean_par_list),
        "parallel_candidates": clean_par_list,
        "Identification_Signals": note,
        "front_rel": chosen["front_rel"],
        "back_rel": chosen["back_rel"],
        "note": note,
    }


# ==============================================================================
# v0.28.0 PHASE 3A (4-GATE BASE EXCLUSION), PHASE 3B (COMPOSITE PARALLEL MATCHER),
#         NEGATIVE EXCLUSION MASKING & UNKNOWN CARD ABSTINENCE
# ==============================================================================
_DUAL_VEC_REF_CACHE_LOCK = threading.RLock()
_DUAL_VEC_REF_CACHE: OrderedDict[tuple[str, int], dict[str, Any]] = OrderedDict()

_ADVANCED_STATS_BACK_RE = re.compile(
    r"(?:ADVANCED\s*STATS|\bWOBA\b|\bWRC\+?\b|\bBABIP\b|\bXFIP\b|\bHARDHIT\b|\bBARREL\s*%)",
    re.IGNORECASE,
)


def _get_cached_ref_dual_vectors(
    front_path: str | Path,
    back_path: Optional[str | Path] = None,
    base_ref_front_bgr: Optional[np.ndarray] = None,
) -> Optional[dict[str, Any]]:
    """Loads & caches `extract_card_dual_vectors` for a Set Library reference card (`<0.2ms` hit)."""
    from Core.prototype_composites import extract_card_dual_vectors

    fp = Path(front_path)
    if not fp.exists():
        return None
    bp = Path(back_path) if (back_path and str(back_path).strip()) else None
    if bp is not None and not bp.exists():
        bp = None
    mtime_sig = int(fp.stat().st_mtime_ns) ^ (int(bp.stat().st_mtime_ns) if bp is not None else 0)
    ck = (os.path.normcase(str(fp.resolve())), mtime_sig)
    with _DUAL_VEC_REF_CACHE_LOCK:
        cached = _DUAL_VEC_REF_CACHE.get(ck)
        if cached is not None:
            _DUAL_VEC_REF_CACHE.move_to_end(ck)
            return cached

    try:
        f_rgb = _get_cached_cand_ref_rgb(str(fp))
        if f_rgb is None:
            with Image.open(fp) as fim:
                f_rgb = np.asarray(fim.convert("RGB"), dtype=np.uint8)
        f_bgr = cv2.cvtColor(f_rgb, cv2.COLOR_RGB2BGR)
        b_bgr = None
        if bp is not None:
            b_rgb = _get_cached_cand_ref_rgb(str(bp))
            if b_rgb is None:
                with Image.open(bp) as bim:
                    b_rgb = np.asarray(bim.convert("RGB"), dtype=np.uint8)
            b_bgr = cv2.cvtColor(b_rgb, cv2.COLOR_RGB2BGR)
        dual = extract_card_dual_vectors(
            f_bgr,
            b_bgr,
            clean_reference=True,
            base_ref_bgr=base_ref_front_bgr,
        )
        with _DUAL_VEC_REF_CACHE_LOCK:
            _DUAL_VEC_REF_CACHE[ck] = dual
            while len(_DUAL_VEC_REF_CACHE) > 512:
                _DUAL_VEC_REF_CACHE.popitem(last=False)
        return dual
    except Exception:
        return None


def evaluate_phase3a_base_exclusion(
    scan_front_crop_rgb: np.ndarray,
    base_ref_front_rgb: Optional[np.ndarray] = None,
    *,
    scan_back_crop_rgb: Optional[np.ndarray] = None,
    base_ref_back_rgb: Optional[np.ndarray] = None,
    scan_dual: Optional[dict[str, Any]] = None,
    base_dual: Optional[dict[str, Any]] = None,
    set_name: str = "",
    design_family_root: str = "Base",
    card_number: str = "",
    stamped_serial: Optional[str] = None,
    back_ocr_blob: str = "",
    back_ocr_lines: Optional[list[str]] = None,
    proto_library: Any = None,
) -> dict[str, Any]:
    """
    Phase 3A — 4-Gate Base Exclusion Engine:
    Instant-locks `[Base]` (or canonical insert root) ONLY when ALL 4 gates pass:
      1. `photo_gate`: `Subject_Vec` match (`>= 0.82`) beating all variation `Proto_Card` families.
      2. `border_delta_gate`: Outer `0.8%–3.3%` Border-Delta (`delta_med_chroma < 8.5`,
         `delta_p85_chroma < 13.0`, `delta_v_std < 14.0`).
      3. `patch_8x12_gate`: `8x12` Local Patch Max-Delta Gate (catches small `Spring Training` /
         `1st Edition` foil stamps, blue on-card autograph ink, and relic windows!).
      4. `back_gate`: Zero `/NNNN` serial stamp, normal back cardboard tint vs `Golden Mirror` /
         `Vintage Stock`, and normal stat headers vs `Advanced Stats`.
    """
    from Core.catalog_mmap import canonical_design_family_key
    from Core.prototype_composites import extract_card_dual_vectors, get_prototype_library

    if scan_dual is None:
        s_f_bgr = cv2.cvtColor(np.asarray(scan_front_crop_rgb, dtype=np.uint8), cv2.COLOR_RGB2BGR)
        s_b_bgr = (
            cv2.cvtColor(np.asarray(scan_back_crop_rgb, dtype=np.uint8), cv2.COLOR_RGB2BGR)
            if scan_back_crop_rgb is not None
            else None
        )
        scan_dual = extract_card_dual_vectors(s_f_bgr, s_b_bgr, clean_reference=False)

    lib = proto_library if proto_library is not None else get_prototype_library()

    if base_dual is None and base_ref_front_rgb is not None:
        b_f_bgr = cv2.cvtColor(np.asarray(base_ref_front_rgb, dtype=np.uint8), cv2.COLOR_RGB2BGR)
        b_b_bgr = (
            cv2.cvtColor(np.asarray(base_ref_back_rgb, dtype=np.uint8), cv2.COLOR_RGB2BGR)
            if base_ref_back_rgb is not None
            else None
        )
        base_dual = extract_card_dual_vectors(b_f_bgr, b_b_bgr, clean_reference=True)
    elif base_dual is None and lib is not None and set_name and card_number:
        pc_hit = lib.get_proto_card(set_name, design_family_root, card_number)
        if pc_hit is not None and pc_hit.get("has_base_ref"):
            base_dual = {
                "subject_vec": pc_hit["subject_vec"],
                "patch_grid_8x12": pc_hit["patch_grid_8x12"],
                "finish_vec": pc_hit["finish_vec"],
                "_raw_finish_vec": pc_hit["_raw_finish_vec"],
                "border_stats": pc_hit.get("base_border_stats") or {},
                "back_stats": pc_hit.get("base_back_stats"),
            }

    if base_dual is None:
        return {
            "lock_base": False,
            "photo_gate_passed": False,
            "gates_passed": {
                "photo_gate": False,
                "border_delta_gate": False,
                "patch_8x12_gate": False,
                "back_gate": False,
            },
            "tripped_gates": ["missing_base_ref"],
            "subject_sim": 0.0,
            "scan_dual": scan_dual,
            "base_dual": None,
            "reason": "Phase3A_NoBaseRef",
        }

    # Gate 1: Subject_Vec photo match (>= 0.82) beating all rival variation Proto_Card families
    subject_sim = float(np.dot(scan_dual["subject_vec"], base_dual["subject_vec"]))
    beats_rival_families = True
    best_rival_family = ""
    best_rival_sim = 0.0
    if lib is not None and set_name and card_number:
        target_fk = canonical_design_family_key(design_family_root)
        for pc_cand in lib.get_proto_cards_for_card_number(set_name, card_number):
            if str(pc_cand.get("design_family_key") or "") == target_fk:
                continue
            r_sim = float(np.dot(scan_dual["subject_vec"], pc_cand["subject_vec"]))
            if r_sim > best_rival_sim:
                best_rival_sim = r_sim
                best_rival_family = str(pc_cand.get("design_family_root") or "")
        if best_rival_sim >= subject_sim - 0.01:
            beats_rival_families = False

    gate1_photo = bool(subject_sim >= 0.82 and beats_rival_families)

    # Gate 2: Outer Border-Delta match (`delta_med_chroma < 8.5`, `delta_p85_chroma < 13`, `delta_v_std < 14`)
    sb_st = scan_dual.get("border_stats") or {}
    bb_st = base_dual.get("border_stats") or {}
    delta_med_chroma = abs(float(sb_st.get("med_chroma", 0.0)) - float(bb_st.get("med_chroma", 0.0)))
    delta_p85_chroma = abs(float(sb_st.get("p85_chroma", 0.0)) - float(bb_st.get("p85_chroma", 0.0)))
    delta_v_std = abs(float(sb_st.get("v_std", 0.0)) - float(bb_st.get("v_std", 0.0)))
    delta_ab_dist = float(
        np.hypot(
            float(sb_st.get("mean_a", 128.0)) - float(bb_st.get("mean_a", 128.0)),
            float(sb_st.get("mean_b", 128.0)) - float(bb_st.get("mean_b", 128.0)),
        )
    )
    delta_crackle = abs(float(sb_st.get("crackle", 0.0)) - float(bb_st.get("crackle", 0.0)))
    delta_glitter = abs(float(sb_st.get("glitter", 0.0)) - float(bb_st.get("glitter", 0.0)))

    gate2_border = bool(
        delta_med_chroma < 8.5
        and delta_p85_chroma < 13.0
        and delta_v_std < 14.0
        and delta_ab_dist < 10.5
        and delta_crackle < 0.22
        and delta_glitter < 0.22
    )

    # Gate 3: 8x12 Local Patch Max-Delta Gate (stamps, blue Sharpie autograph ink, relic cutouts)
    s_pg = np.asarray(scan_dual["patch_grid_8x12"], dtype=np.float32)
    b_pg = np.asarray(base_dual["patch_grid_8x12"], dtype=np.float32)
    d_pg = s_pg - b_pg
    # Remove uniform whole-card scanner white-balance / exposure offset via median across the 96 patches
    c_dl = d_pg[:, :, 0] - float(np.median(d_pg[:, :, 0]))
    c_da = d_pg[:, :, 1] - float(np.median(d_pg[:, :, 1]))
    c_db = d_pg[:, :, 2] - float(np.median(d_pg[:, :, 2]))
    c_dch = np.maximum(0.0, d_pg[:, :, 3] - float(np.median(d_pg[:, :, 3])))
    c_dblue = np.maximum(0.0, d_pg[:, :, 4] - float(np.median(d_pg[:, :, 4])))
    c_dgrad = np.maximum(0.0, d_pg[:, :, 5] - float(np.median(d_pg[:, :, 5])))

    max_color_jump = float(np.max(np.hypot(c_da, c_db)))
    max_chroma_spike = float(np.max(c_dch))
    max_blue_ink_spike = float(np.max(c_dblue))
    max_luma_window = float(np.max(np.abs(c_dl)))
    max_grad_spike = float(np.max(c_dgrad))

    patch_ratios = {
        "blue_auto_ink": max_blue_ink_spike / 0.10,
        "foil_or_color_stamp": max(max_color_jump / 0.13, max_chroma_spike / 0.13),
        "relic_or_luma_window": max_luma_window / 0.18,
        "emboss_or_stroke_stamp": max_grad_spike / 0.18,
    }
    patch_anomaly_reason = max(patch_ratios, key=patch_ratios.get)
    max_patch_delta = float(patch_ratios[patch_anomaly_reason])
    gate3_patch = bool(max_patch_delta < 1.0)
    if gate3_patch:
        patch_anomaly_reason = ""

    # Gate 4: Back Gate (serial `/NNNN`, Golden Mirror / Vintage Stock back tint, Advanced Stats headers)
    back_reasons: list[str] = []
    eff_sn = format_print_run(stamped_serial or "")
    joined_back = " ".join(list(back_ocr_lines or [])) + " " + str(back_ocr_blob or "")
    if not eff_sn and joined_back.strip():
        m_sn_b = re.search(r"(?:\b\d{1,4}\s*/\s*(\d{1,4})\b|#\s*/\s*(\d{1,4})\b)", joined_back)
        if m_sn_b:
            eff_sn = format_print_run(m_sn_b.group(1) or m_sn_b.group(2))
    if eff_sn:
        back_reasons.append(f"serial_stamp(/{eff_sn})")

    if _ADVANCED_STATS_BACK_RE.search(joined_back):
        back_reasons.append("advanced_stats_headers")

    if _back_ocr_has_relic_or_auto_text(norm(joined_back)) or _ocr_has_autograph_signal(norm(joined_back)):
        back_reasons.append("auto_or_relic_back_text")

    s_back_st = scan_dual.get("back_stats")
    b_back_st = base_dual.get("back_stats")
    if isinstance(s_back_st, dict):
        if float(s_back_st.get("gold_back_score", 0.0)) >= 0.16:
            back_reasons.append("golden_mirror_back_tint")
        vk_scan = float(s_back_st.get("vintage_kraft_score", 0.0))
        if isinstance(b_back_st, dict):
            vk_base = float(b_back_st.get("vintage_kraft_score", 0.0))
            db_bdr = abs(float(s_back_st.get("border_b", 128.0)) - float(b_back_st.get("border_b", 128.0)))
            d_rough = abs(float(s_back_st.get("stock_roughness", 0.0)) - float(b_back_st.get("stock_roughness", 0.0)))
            if (vk_scan - vk_base) >= 0.20 or db_bdr >= 14.0 or d_rough >= 9.5:
                back_reasons.append("vintage_or_flip_stock_tint")
        elif vk_scan >= 0.35:
            back_reasons.append("vintage_stock_tint")

    gate4_back = len(back_reasons) == 0

    gates_passed = {
        "photo_gate": gate1_photo,
        "border_delta_gate": gate2_border,
        "patch_8x12_gate": gate3_patch,
        "back_gate": gate4_back,
    }
    tripped_gates = [k for k, ok in gates_passed.items() if not ok]
    lock_base = len(tripped_gates) == 0

    if lock_base:
        reason = f"Phase3A_4GateLock(Subj={subject_sim:.2f},dCh={delta_med_chroma:.1f},Patch={max_patch_delta:.2f})"
    else:
        reason = f"Phase3A_Tripped({','.join(tripped_gates)})"

    return {
        "lock_base": lock_base,
        "photo_gate_passed": gate1_photo,
        "gates_passed": gates_passed,
        "tripped_gates": tripped_gates,
        "subject_sim": round(subject_sim, 4),
        "best_rival_family": best_rival_family,
        "best_rival_sim": round(best_rival_sim, 4),
        "delta_med_chroma": round(delta_med_chroma, 3),
        "delta_p85_chroma": round(delta_p85_chroma, 3),
        "delta_v_std": round(delta_v_std, 3),
        "max_patch_delta": round(max_patch_delta, 4),
        "patch_anomaly_reason": patch_anomaly_reason,
        "back_anomaly_reason": ",".join(back_reasons),
        "detected_serial": eff_sn,
        "scan_dual": scan_dual,
        "base_dual": base_dual,
        "reason": reason,
    }


def run_phase3b_composite_parallel_matcher(
    scan_dual: dict[str, Any],
    *,
    set_name: str,
    design_family_root: str = "Base",
    card_number: str = "",
    team_name: str = "",
    valid_subsets: Optional[list[str]] = None,
    stamped_print_run: Optional[str] = None,
    print_run_map: Optional[dict] = None,
    disk_parallel_refs: Optional[list[dict[str, Any]]] = None,
    base_dual: Optional[dict[str, Any]] = None,
    phase3a_result: Optional[dict[str, Any]] = None,
    proto_library: Any = None,
) -> dict[str, Any]:
    """
    Phase 3B — Sub-1ms Composite Parallel Matcher:
    When Photo Gate passes and any 3A exclusion gate trips, scores `scan_dual`'s `Finish_Vec`
    and `Card-Relative Residual` against:
      1. Pre-extracted Set Library parallel refs for `(Set, Design_Family_Root, Card_Number)`, AND
      2. Set-wide `Proto_Finish[(Set, Design_Family_Root, Parallel_Subset)]` composites
         (honoring `Team` on `is_team_conditioned` `Team Color Border` / `Color Match` parallels),
    narrowed by `stamped_print_run` when present.
    """
    from Core.catalog_mmap import canonical_design_family_key, resolve_design_family_root
    from Core.prototype_composites import compute_card_relative_residual, get_prototype_library

    # Warm disk reference dual vectors BEFORE starting the pure vector-scoring timer
    ref_duals: list[tuple[dict[str, Any], dict[str, Any]]] = []
    target_fk = canonical_design_family_key(design_family_root)
    for d_ref in (disk_parallel_refs or []):
        fp = str(d_ref.get("front_path") or "")
        if not fp:
            continue
        sub_r = str(d_ref.get("mapped_subset") or d_ref.get("subset") or "Base")
        fam_r, _, _ = resolve_design_family_root(sub_r)
        if canonical_design_family_key(fam_r) != target_fk and canonical_subset_key(sub_r, set_name) != "GOLDENMIRROR":
            continue
        r_dual = _get_cached_ref_dual_vectors(fp, d_ref.get("back_path"))
        if r_dual is not None:
            ref_duals.append((d_ref, r_dual))

    lib = proto_library if proto_library is not None else get_prototype_library()

    t0 = time.perf_counter()
    subs_pool = list(valid_subsets or [])
    eff_sn = format_print_run(stamped_print_run or ((phase3a_result or {}).get("detected_serial") or ""))
    if eff_sn and subs_pool:
        subs_pool = _narrow_parallels_by_serial_print_run(
            set_name, card_number, subs_pool, eff_sn, print_run_map=print_run_map
        )

    # Exclude Base / canonical insert root if a hard Phase 3A gate tripped
    fam_canon = canonical_subset_key(design_family_root, set_name)
    non_root_pool = [
        s for s in subs_pool if canonical_subset_key(s, set_name) not in ("BASE", fam_canon)
    ]
    scoring_pool = non_root_pool if non_root_pool else subs_pool
    allowed_canons = {canonical_subset_key(s, set_name) for s in scoring_pool} if scoring_pool else None

    is_borderless = bool(
        scan_dual.get("is_borderless_front")
        or (lib is not None and lib.is_family_borderless(set_name, design_family_root))
    )
    w_res = 0.72 if is_borderless else 0.52

    scan_f = np.asarray(scan_dual["finish_vec"], dtype=np.float32)
    scan_res = compute_card_relative_residual(scan_dual, base_dual) if base_dual is not None else None

    merged_scores: dict[str, dict[str, Any]] = {}

    # 1. Vectorized score against downloaded card-level parallel refs
    if ref_duals:
        valid_pairs = []
        for d_ref, r_dual in ref_duals:
            m_sub = str(d_ref.get("mapped_subset") or d_ref.get("subset") or "Base")
            mc = canonical_subset_key(m_sub, set_name)
            if mc in ("BASE", fam_canon) and non_root_pool:
                continue
            if allowed_canons is not None and mc not in allowed_canons:
                continue
            valid_pairs.append((m_sub, mc, d_ref, r_dual))
        if valid_pairs:
            f_mat = np.stack([p[3]["finish_vec"] for p in valid_pairs], axis=0)
            f_sims = f_mat @ scan_f
            if scan_res is not None and base_dual is not None:
                r_mat = np.stack([compute_card_relative_residual(p[3], base_dual) for p in valid_pairs], axis=0)
                r_sims = r_mat @ scan_res
                comb_sims = (1.0 - w_res) * f_sims + w_res * r_sims
            else:
                comb_sims = f_sims
            for idx_p, (m_sub, mc, d_ref, _) in enumerate(valid_pairs):
                sc_v = float(comb_sims[idx_p])
                prev = merged_scores.get(mc)
                if prev is None or sc_v > prev["score"]:
                    merged_scores[mc] = {
                        "subset": m_sub,
                        "sub_canon": mc,
                        "score": sc_v,
                        "source": "direct_ref",
                        "front_path": str(d_ref.get("front_path") or ""),
                        "back_path": str(d_ref.get("back_path") or ""),
                    }

    # 2. Vectorized score against set-wide `Proto_Finish` composites
    used_proto = False
    if lib is not None:
        proto_hits = lib.score_phase3b_parallel_composites(
            scan_dual,
            set_name=set_name,
            design_family_root=design_family_root,
            card_number=card_number,
            team_name=team_name,
            allowed_subsets=scoring_pool if scoring_pool else None,
            base_dual=base_dual,
        )
        for ph in proto_hits:
            mc = canonical_subset_key(ph["subset"], set_name)
            if mc in ("BASE", fam_canon) and non_root_pool:
                continue
            used_proto = True
            prev = merged_scores.get(mc)
            if prev is None:
                merged_scores[mc] = {
                    "subset": ph["subset"],
                    "sub_canon": mc,
                    "score": float(ph["score"]),
                    "source": "proto_finish",
                    "front_path": "",
                    "back_path": "",
                }
            else:
                merged_scores[mc]["score"] = 0.58 * prev["score"] + 0.42 * float(ph["score"])
                merged_scores[mc]["source"] = "direct+proto_finish"

    # 3. Semantic Phase 3A anomaly boosts (Advanced Stats, Vintage Stock, Golden Mirror, Stamp, Auto)
    if isinstance(phase3a_result, dict) and scoring_pool:
        back_rsn = str(phase3a_result.get("back_anomaly_reason") or "")
        patch_rsn = str(phase3a_result.get("patch_anomaly_reason") or "")
        for s_cand in scoring_pool:
            su = s_cand.upper()
            mc = canonical_subset_key(s_cand, set_name)
            bonus = 0.0
            if "advanced_stats_headers" in back_rsn and "ADVANCED STATS" in su:
                bonus += 0.35
            if "vintage_or_flip_stock_tint" in back_rsn or "vintage_stock_tint" in back_rsn:
                if "VINTAGE STOCK" in su or "FLIP STOCK" in su:
                    bonus += 0.30
            if "golden_mirror_back_tint" in back_rsn and "GOLDEN MIRROR" in su:
                bonus += 0.35
            if patch_rsn == "blue_auto_ink" and ("AUTO" in su or "SIGNATURE" in su):
                bonus += 0.30
            if patch_rsn in ("foil_or_color_stamp", "emboss_or_stroke_stamp") and (
                "SPRING TRAINING" in su or "1ST EDITION" in su or "FIRST CARD" in su or "HOLIDAY" in su
            ):
                bonus += 0.22
            if bonus > 0.0:
                entry = merged_scores.setdefault(
                    mc,
                    {"subset": s_cand, "sub_canon": mc, "score": 0.62, "source": "gate_signal", "front_path": "", "back_path": ""},
                )
                entry["score"] = min(0.99, float(entry["score"]) + bonus)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ranked = sorted(merged_scores.values(), key=lambda x: -float(x["score"]))
    if not ranked:
        return {
            "winner_subset": "",
            "score": 0.0,
            "margin": 0.0,
            "elapsed_ms": round(elapsed_ms, 4),
            "candidates": [],
            "used_proto_finish": used_proto,
            "used_direct_ref": bool(ref_duals),
            "front_path": "",
            "back_path": "",
            "reason": "Phase3B_NoCandidates",
        }

    top = ranked[0]
    runner = ranked[1] if len(ranked) > 1 else None
    margin = (float(top["score"]) - float(runner["score"])) if runner is not None else 0.15
    return {
        "winner_subset": str(top["subset"]),
        "score": round(float(top["score"]), 4),
        "margin": round(float(margin), 4),
        "elapsed_ms": round(elapsed_ms, 4),
        "candidates": ranked[:5],
        "used_proto_finish": used_proto,
        "used_direct_ref": bool(ref_duals),
        "front_path": str(top.get("front_path") or ""),
        "back_path": str(top.get("back_path") or ""),
        "reason": f"Phase3B_Composite({top['subset']}:{top['score']:.2f}[{top['source']}])",
    }


def evaluate_unknown_abstinence(
    id_result: Optional[dict[str, Any]] = None,
    *,
    ocr_score: Optional[float] = None,
    best_subject_sim: Optional[float] = None,
    has_exact_cmp_anchor: Optional[bool] = None,
    tier_tag: str = "",
    raw_ocr_tokens: Optional[list[str] | str] = None,
    ocr_threshold: float = 165.0,
    subject_sim_threshold: float = 0.74,
) -> dict[str, Any]:
    """
    Unknown Set / Card Abstinence Gate:
    When a card finishes all tiers (`P3`) with `OCR < 165` (and no exact `CMP` anchor)
    AND best visual `Subject_Vec` match `< 0.74` (and not rescued by `T5_CardSightAI`),
    abstains cleanly instead of forcing a low-confidence guess:
      - `Set = "Unknown Set"`
      - `Subset = "Unknown"`, `Subset_Parallel = "Unknown"`
      - `Player = "Unknown Card"`
      - `Unknown_Card = True`, `Needs_Review = True`
      - Preserves raw OCR tokens in `OCR_Signals`.
    """
    out = dict(id_result) if isinstance(id_result, dict) else {}
    eff_ocr = float(ocr_score if ocr_score is not None else (out.get("OCR_Confidence") or 0.0))
    eff_subj = float(
        best_subject_sim
        if best_subject_sim is not None
        else max(
            float(out.get("best_subject_sim") or 0.0),
            float(out.get("id_vis_sim") or 0.0),
            float(out.get("Template_Similarity") or 0.0),
        )
    )
    eff_cmp = bool(
        has_exact_cmp_anchor
        if has_exact_cmp_anchor is not None
        else (out.get("has_exact_cmp_anchor") or False)
    )
    eff_tier = str(tier_tag or out.get("Tier_Tag") or "")

    raw_tok_str = ""
    if isinstance(raw_ocr_tokens, (list, tuple)):
        clean_toks = [str(t).strip() for t in raw_ocr_tokens if str(t).strip()]
        if clean_toks:
            raw_tok_str = " / ".join(clean_toks[:8])[:160]
    elif isinstance(raw_ocr_tokens, str) and raw_ocr_tokens.strip():
        raw_tok_str = raw_ocr_tokens.strip()[:160]

    should_abstain = bool(
        eff_tier != "T5_CardSightAI"
        and eff_ocr < float(ocr_threshold)
        and (not eff_cmp)
        and eff_subj < float(subject_sim_threshold)
    )

    if not should_abstain:
        out["Unknown_Card"] = False
        out["abstained"] = False
        if "Subset" in out and "Subset_Parallel" not in out:
            out["Subset_Parallel"] = out["Subset"]
        return out

    prev_sig = str(out.get("OCR_Signals") or out.get("Identification_Signals") or "").strip()
    abstain_tag = f"UnknownAbstain(OCR={eff_ocr:.0f}<{ocr_threshold:.0f},Subj={eff_subj:.2f}<{subject_sim_threshold:.2f})"
    sig_parts = [p for p in (prev_sig, f"RawOCR[{raw_tok_str}]" if raw_tok_str and "RawOCR[" not in prev_sig else "", abstain_tag) if p]
    merged_sig = "+".join(sig_parts)

    prev_rev = [r for r in str(out.get("Review_Reason") or "").split(",") if r.strip()]
    if "unknown_card_abstained" not in prev_rev:
        prev_rev.insert(0, "unknown_card_abstained")

    out.update(
        {
            "Set": "Unknown Set",
            "Subset": "Unknown",
            "Subset_Parallel": "Unknown",
            "Card_Number": "",
            "Player": "Unknown Card",
            "Team": "",
            "Attributes": "",
            "valid_subsets": ["Unknown"],
            "Unknown_Card": True,
            "abstained": True,
            "Needs_Review": True,
            "Review_Reason": ",".join(dict.fromkeys(prev_rev)),
            "OCR_Confidence": int(round(eff_ocr)),
            "OCR_Signals": merged_sig,
            "Identification_Signals": merged_sig,
            "Tier_Tag": "P3_Unknown_Abstinence",
            "Top_3_Template_Candidates": "",
            "Parallel_Candidates": "",
            "parallel_candidates": [],
        }
    )
    return out


def _apply_excluded_identities_to_pools(
    root_df: Optional[pd.DataFrame],
    parallels_map: Optional[dict],
    excluded_identities: Any,
    ocr_blob: str = "",
) -> tuple[pd.DataFrame, dict]:
    """
    Masks `excluded_identities` out of `root_df` and `parallels_map` so kicked-out cards
    never re-match their former Copy Stack identity across Tiers 1–5.
    """
    from Core.catalog_mmap import is_identity_excluded, normalize_excluded_identities

    norm_excls = normalize_excluded_identities(excluded_identities)
    if not norm_excls or root_df is None or root_df.empty:
        return (root_df if root_df is not None else pd.DataFrame()), dict(parallels_map or {})

    new_par_map: dict = {}
    for pk, subs in (parallels_map or {}).items():
        if isinstance(pk, tuple) and len(pk) == 3:
            s_p, cn_p, plr_p = str(pk[0]), str(pk[1]), str(pk[2])
            kept_s = [
                s_item
                for s_item in (subs or [])
                if not is_identity_excluded(
                    {"Set": s_p, "Subset_Parallel": s_item, "Card_Number": cn_p, "Player": plr_p},
                    norm_excls,
                    match_subset=True,
                )
            ]
            if kept_s:
                new_par_map[pk] = kept_s
        else:
            new_par_map[pk] = list(subs or [])

    keep_indices: list[Any] = []
    subset_replacements: dict[Any, str] = {}
    up_blob = norm(ocr_blob or "")

    for idx_r, row_r in root_df.iterrows():
        s_r = str(row_r.get("Set", "")).strip()
        sub_r = str(row_r.get("Subset", "Base")).strip()
        cn_r = str(row_r.get("Card Number", "")).strip().lstrip("#")
        plr_r = str(row_r.get("Player", "")).strip()
        cand_d = {"Set": s_r, "Subset_Parallel": sub_r, "Card_Number": cn_r, "Player": plr_r}

        if is_identity_excluded(cand_d, norm_excls, match_subset=True):
            pk_norm = (s_r, row_r.get("norm_cnum") or norm(cn_r), row_r.get("norm_player") or norm(plr_r))
            rem = new_par_map.get(pk_norm) or new_par_map.get((s_r, cn_r, plr_r)) or []
            if not rem:
                continue
            # Only keep remaining parallel of same player if OCR positively contains a player token (>=3 chars)
            plr_toks = [t for t in re.findall(r"[A-Z]{3,}", strip_accents(plr_r).upper()) if t not in ("THE", "JR", "SR")]
            if not up_blob or not any(t in up_blob for t in plr_toks):
                continue
            subset_replacements[idx_r] = str(rem[0])
        elif is_identity_excluded(cand_d, norm_excls, match_subset=False):
            plr_toks = [t for t in re.findall(r"[A-Z]{3,}", strip_accents(plr_r).upper()) if t not in ("THE", "JR", "SR")]
            if not up_blob or not any(t in up_blob for t in plr_toks):
                continue

        keep_indices.append(idx_r)

    filtered_df = root_df.loc[keep_indices].copy()
    for r_i, new_sub in subset_replacements.items():
        filtered_df.at[r_i, "Subset"] = new_sub
    return filtered_df, new_par_map


def _resolve_effective_allow_cardsight(
    allow_cardsight: Optional[bool],
    scope_filters: Any,
    source_hint: str,
    batch_visual_memory: Optional[dict],
) -> bool:
    if allow_cardsight is not None:
        return bool(allow_cardsight)
    if isinstance(scope_filters, dict) and "allow_cardsight" in scope_filters:
        return bool(scope_filters.get("allow_cardsight"))
    if isinstance(scope_filters, (list, tuple)):
        for r_item in scope_filters:
            if isinstance(r_item, dict) and "allow_cardsight" in r_item:
                return bool(r_item.get("allow_cardsight"))
    if scope_filters is not None or bool(source_hint) or batch_visual_memory is not None:
        return bool(RUNTIME_CONFIG.get("allow_cardsight", False))
    return bool(RUNTIME_CONFIG.get("enable_cardsight_fallback", True))


def identify_and_verify_card_pipeline(
    front_img: Image.Image,
    back_oriented: Image.Image,
    front_box: tuple[int, int, int, int],
    back_box: tuple[int, int, int, int],
    ocr_bundle: dict,
    active_root_df: pd.DataFrame,
    parallels_map: dict,
    ordinary_roots: set,
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    clean_locked_set: str = "",
    clean_locked_subset: str = "",
    parallel_heavy_mode: bool = False,
    stamped_pr: Optional[str] = None,
    batch_visual_memory: Optional[dict] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    print_run_map: Optional[dict] = None,
    precomputed_front_desc: Optional[dict] = None,
    precomputed_back_desc: Optional[dict] = None,
    front_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    back_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    card_size_override: str = "auto",
    scope_filters: Any = None,
    full_root_df: Optional[pd.DataFrame] = None,
    allow_scope_escape_hatch: bool = True,
    sport_centroids: Optional[dict[str, np.ndarray]] = None,
    full_parallels_map: Optional[dict] = None,
    parallel_heavy_stack: Optional[bool] = None,
    holder_type: str = "auto",
    source_hint: str = "",
    excluded_identities: Any = None,
    allow_cardsight: Optional[bool] = None,
) -> dict:
    """
    Unified 5-Tier Card Identification & 3-Step Parallel Verification Pipeline:
      - Multi-Set `scope_filters` compilation + `outside_scope_filter` Escape Hatch.
      - Newest-First Recency Cascade (`2026` -> `2025` -> `2024..2020` -> `all`) when unscoped or escaping.
      - Sport-First Filtering (Back-OCR legal lines + DINOv2 sport centroids).
      - Topps CMP (`CMP\\d{6,9}`) lookup & auto-harvesting on confirmed matches.
      - Strict `id_vis_sim` vs `parallel_conf` separation (never overwriting DINOv2 identity with `0.72`).
      - Soft Batch Set/Subset Prior (`5+` confirmed cards) & `Batch_Confirmed` descriptor caching.
    """
    t_id_start = time.perf_counter()
    phase_timings: dict[str, float] = {
        "t1_t2": 0.0,
        "t3_ocr": 0.0,
        "t4_vis": 0.0,
        "t5_cs": 0.0,
        "parallel": 0.0,
        "total": 0.0,
        "t1_t2_s": 0.0,
        "t3_ocr_s": 0.0,
        "t4_vis_s": 0.0,
        "t5_cs_s": 0.0,
        "parallel_s": 0.0,
        "id_total_s": 0.0,
        "total_s": 0.0,
    }
    top_tier_thresh = int(RUNTIME_CONFIG.get("ocr_top_tier_threshold", 185))
    vis_confirm_thresh = float(RUNTIME_CONFIG.get("visual_confirm_threshold", 0.75))
    t1_low_vis_flag = float(RUNTIME_CONFIG.get("t1_base_low_vis_flag_threshold", 0.75))

    if front_id_crop_img is not None:
        scan_front_crop = _coerce_id_crop_rgb(front_id_crop_img)
    else:
        try:
            from Core.image_deskew import extract_tight_card_crop as _extract_tight_id_crop

            scan_front_crop = _coerce_id_crop_rgb(
                _extract_tight_id_crop(front_img, card_box_px=front_box)
            )
        except Exception:
            fx1, fy1, fx2, fy2 = front_box
            scan_front_crop = _crop_inner_card_for_id(front_img, card_box=(fx1, fy1, max(fx1 + 20, fx2), max(fy1 + 20, fy2)))

    if back_id_crop_img is not None:
        scan_back_crop = _coerce_id_crop_rgb(back_id_crop_img)
    else:
        try:
            from Core.image_deskew import extract_tight_card_crop as _extract_tight_id_crop

            scan_back_crop = _coerce_id_crop_rgb(
                _extract_tight_id_crop(back_oriented, card_box_px=back_box)
            )
        except Exception:
            bx1, by1, bx2, by2 = back_box
            scan_back_crop = _crop_inner_card_for_id(back_oriented, card_box=(bx1, by1, max(bx1 + 20, bx2), max(by1 + 20, by2)))

    scan_front_desc = precomputed_front_desc
    scan_back_desc = precomputed_back_desc
    if scan_front_desc is None and is_neural_embeddings_enabled():
        try:
            eng_id = get_neural_embedding_engine(load_now=True)
            if eng_id is not None and eng_id.is_ready:
                want_pt = bool(load_compute_settings().get("enable_defect_ai", True))
                scan_front_desc = eng_id.extract_descriptor(
                    scan_front_crop, include_color_foil=True, include_patch_tokens=want_pt
                )
        except Exception:
            scan_front_desc = None

    card_geom = _detect_card_format_geometry(
        front_img, back_oriented, front_box, back_box, card_size_override=card_size_override
    )
    ag_back_ocr = _analyze_ag_back_ocr_signals(ocr_bundle.get("full_lines", []))

    # Sanitize poison-pill placeholder rows & attach O(1) unscoped index up front
    _active_u_idx = None
    if active_root_df is not None and len(active_root_df) >= 500:
        try:
            from Core.scope_filters import get_or_build_unscoped_checklist_index

            _active_u_idx = get_or_build_unscoped_checklist_index(
                active_root_df,
                parallels_map=parallels_map,
                print_run_map=print_run_map,
                ordinary_roots=ordinary_roots,
                cmp_code_map=CMP_SUBSET_HINTS,
            )
            clean_active_df = _active_u_idx["unscoped_root_checklist_df"]
            if not parallels_map and _active_u_idx.get("parallels_map"):
                parallels_map = _active_u_idx["parallels_map"]
            if not print_run_map and _active_u_idx.get("print_run_map"):
                print_run_map = _active_u_idx["print_run_map"]
            if not ordinary_roots and _active_u_idx.get("ordinary_roots"):
                ordinary_roots = _active_u_idx["ordinary_roots"]
        except Exception:
            clean_active_df = sanitize_checklist_df(active_root_df)
    else:
        clean_active_df = sanitize_checklist_df(active_root_df)

    if full_root_df is not None and not full_root_df.empty and full_root_df is not active_root_df:
        clean_full_df = sanitize_checklist_df(full_root_df)
    else:
        clean_full_df = clean_active_df
    base_parallels_map = full_parallels_map if full_parallels_map is not None else parallels_map

    # Detect Sport & Topps CMP code up front
    if sport_centroids is None and scan_front_desc is not None and is_neural_embeddings_enabled():
        try:
            from Core.neural_vision import get_cached_sport_prototype_centroids

            sport_centroids = get_cached_sport_prototype_centroids(
                set_sport_resolver=_infer_set_sport, min_vectors_per_sport=1
            )
        except Exception:
            sport_centroids = None

    detected_sport, detected_sport_conf, detected_sport_src = detect_card_sport(
        ocr_bundle, scan_front_desc=scan_front_desc, sport_centroids=sport_centroids
    )
    back_ocr_blob = norm(" ".join(ocr_bundle.get("full_lines", []) + ocr_bundle.get("ricoh_0deg", [])))
    detected_cmp_code = _extract_cmp_code_from_ocr_bundle(ocr_bundle, back_ocr_blob)
    learned_cmp_map = _load_learned_cmp_map() if detected_cmp_code else {}
    learned_cmp_entry = learned_cmp_map.get(detected_cmp_code, {}) if detected_cmp_code else {}

    eff_parallel_heavy = bool(parallel_heavy_mode or parallel_heavy_stack)
    # Soft Batch Set/Subset Prior once 5+ confirmed cards share a set/subset
    # (Disable non-Base parallel contagion unless `parallel_heavy_stack == True`!)
    batch_priors = compute_batch_set_subset_priors(batch_visual_memory, min_confirmed=5)
    batch_dom_set_key = str(batch_priors.get("dominant_set_key") or "")
    raw_dom_sub_canon = str(batch_priors.get("dominant_subset_canon") or "")
    batch_dom_sub_canon = raw_dom_sub_canon if (eff_parallel_heavy or raw_dom_sub_canon == "BASE") else ""

    # Compile Multi-Set Scoped Filter if provided
    from Core.scope_filters import compile_scoped_checklist, normalize_scope_filters

    explicit_scope_rules = normalize_scope_filters(scope_filters) if scope_filters else []
    has_explicit_scope = bool(explicit_scope_rules)
    if has_explicit_scope:
        scope_src_df = clean_full_df if (full_root_df is not None and not clean_full_df.empty) else clean_active_df
        work_root_df, scope_meta = compile_scoped_checklist(
            scope_src_df,
            scope_filters=explicit_scope_rules,
            locked_set=clean_locked_set,
            locked_subset=clean_locked_subset,
            parallels_map=base_parallels_map,
            print_run_map=print_run_map,
        )
        work_parallels_map = scope_meta.get("scoped_parallels_map") or parallels_map
    else:
        work_root_df = clean_active_df
        work_parallels_map = parallels_map

    # Mask `excluded_identities` across ALL candidate pools (Tiers 1..5)
    if excluded_identities:
        _all_ocr_tok_blob = " ".join(
            list(ocr_bundle.get("full_lines") or [])
            + list(ocr_bundle.get("ricoh_0deg") or [])
            + list(ocr_bundle.get("header_norm") or [])
        )
        work_root_df, work_parallels_map = _apply_excluded_identities_to_pools(
            work_root_df, work_parallels_map, excluded_identities, ocr_blob=_all_ocr_tok_blob
        )
        clean_full_df, base_parallels_map = _apply_excluded_identities_to_pools(
            clean_full_df, base_parallels_map, excluded_identities, ocr_blob=_all_ocr_tok_blob
        )

    # Cache `_verify_candidate_whole_image` per (set_key, sub_canon, norm_cnum) so Recency Cascade & Tiers 1..5
    # never duplicate image loads or mock verification calls.
    _verify_cache: dict[tuple[str, str, str], dict] = {}
    _back_ocr_angle = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
    _back_winning_cw = int(
        ocr_bundle.get("back_winning_pass_cw")
        if ocr_bundle.get("back_winning_pass_cw") is not None
        else (
            ocr_bundle.get("back_rotation_cw")
            if ocr_bundle.get("back_rotation_cw") is not None
            else ((360 - _back_ocr_angle) % 360 if _back_ocr_angle in (90, 180, 270) else 0)
        )
    ) % 360
    _back_already_rotated = bool(ocr_bundle.get("back_already_rotated", False))
    _auto_flip_front_180 = False
    _auto_flip_back_180 = False
    _auto_rotate_front_cw = 0
    _auto_rotate_back_cw = 0

    def _apply_front_cw_rotation(cw_deg: int) -> None:
        nonlocal front_img, front_box, scan_front_crop, scan_front_desc, _auto_flip_front_180, _auto_rotate_front_cw, _front_180_probe
        cw_norm = int(cw_deg) % 360
        if cw_norm == 0:
            return
        old_fw, old_fh = front_img.size
        front_img = rotate_image_cw(front_img, cw_norm)
        front_box = rotate_box_cw(front_box, cw_norm, old_fw, old_fh)
        if cw_norm == 90:
            scan_front_crop = cv2.rotate(scan_front_crop, cv2.ROTATE_90_CLOCKWISE)
        elif cw_norm == 180:
            scan_front_crop = cv2.rotate(scan_front_crop, cv2.ROTATE_180)
        elif cw_norm == 270:
            scan_front_crop = cv2.rotate(scan_front_crop, cv2.ROTATE_90_COUNTERCLOCKWISE)
        if is_neural_embeddings_enabled():
            try:
                eng_id = get_neural_embedding_engine(load_now=True)
                if eng_id is not None and eng_id.is_ready:
                    want_pt = bool(load_compute_settings().get("enable_defect_ai", True))
                    scan_front_desc = eng_id.extract_descriptor(
                        scan_front_crop, include_color_foil=True, include_patch_tokens=want_pt
                    )
            except Exception:
                scan_front_desc = None
        else:
            scan_front_desc = None
        _auto_rotate_front_cw = (_auto_rotate_front_cw + cw_norm) % 360
        _auto_flip_front_180 = (_auto_rotate_front_cw == 180)
        _front_180_probe = None
        _verify_cache.clear()

    def _apply_back_cw_rotation(cw_deg: int) -> None:
        nonlocal back_oriented, back_box, scan_back_crop, scan_back_desc, _auto_flip_back_180, _auto_rotate_back_cw, _back_180_probe
        cw_norm = int(cw_deg) % 360
        if cw_norm == 0 or scan_back_crop is None:
            return
        old_bw, old_bh = back_oriented.size
        back_oriented = rotate_image_cw(back_oriented, cw_norm)
        back_box = rotate_box_cw(back_box, cw_norm, old_bw, old_bh)
        if cw_norm == 90:
            scan_back_crop = cv2.rotate(scan_back_crop, cv2.ROTATE_90_CLOCKWISE)
        elif cw_norm == 180:
            scan_back_crop = cv2.rotate(scan_back_crop, cv2.ROTATE_180)
        elif cw_norm == 270:
            scan_back_crop = cv2.rotate(scan_back_crop, cv2.ROTATE_90_COUNTERCLOCKWISE)
        scan_back_desc = None
        _auto_rotate_back_cw = (_auto_rotate_back_cw + cw_norm) % 360
        _auto_flip_back_180 = (_auto_rotate_back_cw == 180)
        _back_180_probe = None
        _verify_cache.clear()

    # Rotate `_B` upright immediately if Back OCR's winning pass came from 90°/180°/270° and caller passed unrotated `_B`!
    if _back_winning_cw in (90, 180, 270) and not _back_already_rotated:
        _apply_back_cw_rotation(_back_winning_cw)
    _front_180_probe: Optional[tuple[np.ndarray, Optional[dict]]] = None
    _back_180_probe: Optional[tuple[Optional[np.ndarray], Optional[dict]]] = None

    def _get_180_front_probe() -> tuple[np.ndarray, Optional[dict]]:
        nonlocal _front_180_probe
        if _front_180_probe is not None:
            return _front_180_probe
        f180_crop = cv2.rotate(scan_front_crop, cv2.ROTATE_180)
        f180_desc: Optional[dict] = None
        if scan_front_desc is not None and is_neural_embeddings_enabled():
            try:
                eng_id = get_neural_embedding_engine(load_now=True)
                if eng_id is not None and eng_id.is_ready:
                    f180_desc = eng_id.extract_descriptor(
                        f180_crop, include_color_foil=True, include_patch_tokens=False
                    )
            except Exception:
                f180_desc = None
        _front_180_probe = (f180_crop, f180_desc)
        return _front_180_probe

    def _get_180_back_probe() -> tuple[Optional[np.ndarray], Optional[dict]]:
        nonlocal _back_180_probe
        if _back_180_probe is not None:
            return _back_180_probe
        if scan_back_crop is None:
            _back_180_probe = (None, None)
            return _back_180_probe
        b180_crop = cv2.rotate(scan_back_crop, cv2.ROTATE_180)
        b180_desc: Optional[dict] = None
        if scan_back_desc is not None and is_neural_embeddings_enabled():
            try:
                eng_id = get_neural_embedding_engine(load_now=True)
                if eng_id is not None and eng_id.is_ready:
                    b180_desc = eng_id.extract_descriptor(
                        b180_crop, include_color_foil=True, include_patch_tokens=False
                    )
            except Exception:
                b180_desc = None
        _back_180_probe = (b180_crop, b180_desc)
        return _back_180_probe

    def _apply_front_180_flip() -> None:
        if _auto_rotate_front_cw == 180:
            return
        _apply_front_cw_rotation(180)

    def _apply_back_180_flip() -> None:
        if _auto_rotate_back_cw == 180:
            return
        _apply_back_cw_rotation(180)

    def _cached_verify(s_n: str, sub_chk: str, cn_s: str, *, allow_180_flip: bool = False) -> dict:
        if not s_n or not cn_s or cn_s == "0":
            return {"has_ref": False, "sim": 0.0}
        vk = (canonical_set_key(s_n), canonical_subset_key(sub_chk, s_n), norm(cn_s))
        if vk not in _verify_cache:
            ver0 = _verify_candidate_whole_image(
                scan_front_crop,
                scan_back_crop,
                s_n,
                sub_chk,
                cn_s,
                template_catalog,
                reviewed_by_card,
                batch_visual_memory=batch_visual_memory,
                scan_front_desc=scan_front_desc,
                scan_back_desc=scan_back_desc,
            )
            _verify_cache[vk] = ver0
        ver = _verify_cache[vk]

        # Inner-Artwork `0°/90°/180°/270°` Orientation Check During Tier-2 Verification (even when full-card sim < 0.76!)
        if allow_180_flip and ver.get("has_ref") and _auto_rotate_front_cw == 0:
            ref_f_p = _find_exact_front_reference_path(s_n, sub_chk, cn_s, template_catalog, reviewed_by_card)
            if ref_f_p is not None and ref_f_p.is_file():
                try:
                    art_align = align_front_orientation_by_inner_artwork(
                        front_img,
                        ref_f_p,
                        front_box_px=front_box,
                        holder_type=holder_type,
                        min_margin_over_0=0.05,
                    )
                    if art_align["should_rotate"]:
                        win_cw = int(art_align["best_cw"]) % 360
                        _apply_front_cw_rotation(win_cw)
                        ver_rot = _verify_candidate_whole_image(
                            scan_front_crop,
                            scan_back_crop,
                            s_n,
                            sub_chk,
                            cn_s,
                            template_catalog,
                            reviewed_by_card,
                            batch_visual_memory=batch_visual_memory,
                            scan_front_desc=scan_front_desc,
                            scan_back_desc=scan_back_desc,
                        )
                        ver_rot = dict(ver_rot)
                        if win_cw == 180:
                            ver_rot["flipped_180"] = True
                        ver_rot["rotated_cw"] = win_cw
                        _verify_cache[vk] = ver_rot
                        if log_cb:
                            log_cb(
                                f"    ↻ [Inner-Artwork Orient {win_cw}° CW] #{cn_s} ({sub_chk}) "
                                f"art 0°={art_align['score_0']:.3f} -> {win_cw}°={art_align['best_score']:.3f}"
                            )
                        return ver_rot
                except Exception:
                    pass
            sim_0 = float(ver.get("sim", 0.0))
            if sim_0 < vis_confirm_thresh or (_back_ocr_angle == 180 and not _back_already_rotated):
                f180_crop, f180_desc = _get_180_front_probe()
                b_probe_crop, b_probe_desc = (
                    _get_180_back_probe() if (_back_ocr_angle == 180 and not _back_already_rotated) else (scan_back_crop, scan_back_desc)
                )
                ver180 = _verify_candidate_whole_image(
                    f180_crop,
                    b_probe_crop,
                    s_n,
                    sub_chk,
                    cn_s,
                    template_catalog,
                    reviewed_by_card,
                    batch_visual_memory=batch_visual_memory,
                    scan_front_desc=f180_desc,
                    scan_back_desc=b_probe_desc,
                )
                sim_180 = float(ver180.get("sim", 0.0)) if ver180.get("has_ref") else 0.0
                if ver180.get("has_ref") and sim_180 >= sim_0 + 0.05:
                    _apply_front_180_flip()
                    if (
                        _back_ocr_angle == 180
                        and not _back_already_rotated
                        and ver180.get("back_sim") is not None
                        and ver.get("back_sim") is not None
                        and float(ver180["back_sim"]) >= float(ver["back_sim"]) + 0.05
                    ):
                        _apply_back_180_flip()
                    ver180 = dict(ver180)
                    ver180["flipped_180"] = True
                    _verify_cache[vk] = ver180
                    if log_cb:
                        log_cb(
                            f"    ↻ [Tier-2 Auto-Flip 180°] #{cn_s} ({sub_chk}) "
                            f"sim 0°={sim_0:.3f} -> 180°={sim_180:.3f}"
                        )
                    return ver180
                # Even if front was already upright, check if back alone needs 180° flip when back_ocr_angle == 180
                if (
                    _back_ocr_angle == 180
                    and not _auto_flip_back_180
                    and ver.get("back_sim") is not None
                    and float(ver["back_sim"]) < vis_confirm_thresh
                    and b180_crop is not None
                ):
                    ver_b180 = _verify_candidate_whole_image(
                        scan_front_crop,
                        b180_crop,
                        s_n,
                        sub_chk,
                        cn_s,
                        template_catalog,
                        reviewed_by_card,
                        batch_visual_memory=batch_visual_memory,
                        scan_front_desc=scan_front_desc,
                        scan_back_desc=b180_desc,
                    )
                    if (
                        ver_b180.get("has_ref")
                        and ver_b180.get("back_sim") is not None
                        and float(ver_b180["back_sim"]) >= max(0.76, float(ver["back_sim"]) + 0.08)
                    ):
                        _apply_back_180_flip()
                        _verify_cache[vk] = ver_b180
                        return ver_b180
        return ver

    def _unpack_row_from(row_obj, par_map_use: dict, locked_set_use: str):
        if row_obj is None:
            default_s = (
                locked_set_use
                or (explicit_scope_rules[0]["set"] if explicit_scope_rules else "")
                or "2026 Topps Baseball"
            )
            return default_s, "0", "Unknown Player", "", "", ["Base"]
        s_n = locked_set_use or str(row_obj["Set"]).strip()
        cn_s = str(row_obj["Card Number"]).strip().lstrip("#")
        p_n = str(row_obj["Player"]).strip()
        t_n = str(row_obj["Team"]).strip()
        a_s = str(row_obj.get("Attributes", "")).strip()
        pk = (s_n, row_obj["norm_cnum"], row_obj["norm_player"])
        v_subs = list(par_map_use.get(pk) or par_map_use.get((s_n, cn_s, p_n)) or [str(row_obj["Subset"])])
        return s_n, cn_s, p_n, t_n, a_s, v_subs

    def _pick_identity_verify_subset(s_n: str, v_subs: list[str], locked_sub_use: str) -> str:
        if card_geom["is_mini"] and not locked_sub_use:
            mini_def = next((s for s in v_subs if _is_ordinary_mini_subset(s, s_n)), None) or next(
                (s for s in v_subs if _is_unframed_mini_subset(s, s_n, template_catalog)), None
            )
            return mini_def or (v_subs[0] if v_subs else "Base")
        if locked_sub_use:
            return locked_sub_use
        base_opt = next((s for s in (v_subs or []) if canonical_subset_key(s, s_n) == "BASE"), None)
        if base_opt:
            return base_opt
        ord_opt = next((s for s in (v_subs or []) if s in (ordinary_roots or set())), None)
        return ord_opt or (v_subs[0] if v_subs else "Base")

    def _match_pool_with_cascade(
        bundle_in: dict,
        pool_df: pd.DataFrame,
        par_map_use: dict,
        use_recency_cascade: bool,
        locked_set_use: str,
        locked_sub_use: str,
    ) -> tuple[Any, int, str, Optional[set[int]]]:
        if pool_df is None or pool_df.empty:
            return None, 0, "", None

        def _slice_pool_by_set_key(df_in: pd.DataFrame, target_sk: str) -> pd.DataFrame:
            if df_in is None or df_in.empty or not target_sk:
                return pd.DataFrame()
            try:
                from Core.scope_filters import lookup_cached_unscoped_index

                p_idx = lookup_cached_unscoped_index(df_in)
                if p_idx is not None and p_idx.get("unscoped_root_checklist_df") is df_in:
                    sk_idxs = p_idx.get("by_set_key", {}).get(target_sk)
                    return df_in.iloc[sk_idxs] if sk_idxs else df_in.iloc[0:0]
            except Exception:
                pass
            return df_in[df_in["Set"].astype(str).map(canonical_set_key) == target_sk]

        # 1. CMP Code Set Fast-Lock when CMP is already indexed
        if detected_cmp_code and learned_cmp_entry:
            cmp_set_k = canonical_set_key(str(learned_cmp_entry.get("set") or ""))
            cmp_conf_v = float(learned_cmp_entry.get("confidence", 0.0) or 0.0)
            if cmp_set_k and cmp_conf_v >= 0.65:
                cmp_df = _slice_pool_by_set_key(pool_df, cmp_set_k)
                if not cmp_df.empty:
                    c_row, c_sc, c_rsn = match_card_identity(bundle_in, cmp_df)
                    if c_row is not None and c_sc >= 120:
                        boosted_sc = int(c_sc + 20)
                        c_yr = extract_set_year(str(c_row["Set"]))
                        return c_row, boosted_sc, f"{c_rsn}+CMP_SetLock({detected_cmp_code})".strip("+"), ({c_yr} if c_yr else None)

        # 2. Sport-First Candidate Pool (with automatic fallback to full pool on low confidence)
        candidate_pools: list[tuple[str, pd.DataFrame]] = []
        if detected_sport and detected_sport_conf >= 0.55:
            sp_df = filter_checklist_by_sport(pool_df, detected_sport)
            if not sp_df.empty and len(sp_df) < len(pool_df):
                candidate_pools.append((f"Sport({detected_sport})", sp_df))
        candidate_pools.append(("", pool_df))

        best_overall: tuple[Any, int, str, Optional[set[int]]] = (None, 0, "", None)

        for sp_tag, cur_pool_df in candidate_pools:
            if use_recency_cascade:
                rec_tiers = partition_checklist_by_recency_tiers(cur_pool_df)
            else:
                rec_tiers = [("scoped", cur_pool_df)]

            if len(rec_tiers) <= 1:
                only_lbl, only_df = rec_tiers[0] if rec_tiers else ("all", cur_pool_df)
                m_row, m_sc, m_rsn = match_card_identity(bundle_in, only_df)
                if m_row is not None and batch_dom_set_key and m_sc < top_tier_thresh:
                    if canonical_set_key(str(m_row["Set"])) != batch_dom_set_key:
                        dom_df = _slice_pool_by_set_key(only_df, batch_dom_set_key)
                        if not dom_df.empty:
                            d_row, d_sc, d_rsn = match_card_identity(bundle_in, dom_df)
                            if d_row is not None and d_sc >= 95 and (d_sc + 12) > m_sc:
                                m_row, m_sc, m_rsn = d_row, min(top_tier_thresh - 1, int(d_sc + 10)), f"{d_rsn}+BatchSetPrior".strip("+")
                    elif m_sc >= 95:
                        m_sc = min(top_tier_thresh - 1, int(m_sc + 8))
                        m_rsn = f"{m_rsn}+BatchSetPrior".strip("+")
                if sp_tag and m_row is not None:
                    m_rsn = f"{m_rsn}+{sp_tag}".strip("+")
                tier_years = (
                    {2026} if only_lbl == "2026"
                    else ({2025} if only_lbl == "2025" else (set(range(2020, 2025)) if only_lbl == "2024_2020" else None))
                )
                if m_row is not None and m_sc > best_overall[1]:
                    best_overall = (m_row, m_sc, m_rsn, tier_years)
                if m_row is not None and m_sc >= 165:
                    return best_overall
                continue

            # Multi-tier Newest-First Recency Cascade (`2026` -> `2025` -> `2024_2020` -> `all`)
            for t_lbl, t_df in rec_tiers:
                t_row, t_sc, t_rsn = match_card_identity(bundle_in, t_df)
                if t_row is None:
                    continue
                if batch_dom_set_key and t_sc < top_tier_thresh:
                    if canonical_set_key(str(t_row["Set"])) != batch_dom_set_key:
                        dom_df = _slice_pool_by_set_key(t_df, batch_dom_set_key)
                        if not dom_df.empty:
                            d_row, d_sc, d_rsn = match_card_identity(bundle_in, dom_df)
                            if d_row is not None and d_sc >= 95 and (d_sc + 12) > t_sc:
                                t_row, t_sc, t_rsn = d_row, min(top_tier_thresh - 1, int(d_sc + 10)), f"{d_rsn}+BatchSetPrior".strip("+")
                    elif t_sc >= 95:
                        t_sc = min(top_tier_thresh - 1, int(t_sc + 8))
                        t_rsn = f"{t_rsn}+BatchSetPrior".strip("+")

                tag_parts = [t_rsn]
                if sp_tag:
                    tag_parts.append(sp_tag)
                if t_lbl != "all":
                    tag_parts.append(f"Recency({t_lbl})")
                full_rsn = "+".join(p for p in tag_parts if p)
                t_years = (
                    {2026} if t_lbl == "2026"
                    else ({2025} if t_lbl == "2025" else (set(range(2020, 2025)) if t_lbl == "2024_2020" else None))
                )
                if t_sc > best_overall[1]:
                    best_overall = (t_row, t_sc, full_rsn, t_years)

                # Stop cascade immediately as soon as a recency tier achieves confident OCR/visual confirmation!
                s_cand, cn_cand, _, _, _, v_subs_cand = _unpack_row_from(t_row, par_map_use, locked_set_use)
                sub_chk_cand = _pick_identity_verify_subset(s_cand, v_subs_cand, locked_sub_use)
                ver_cand = _cached_verify(s_cand, sub_chk_cand, cn_cand)
                if t_sc >= top_tier_thresh and (not ver_cand.get("has_ref") or float(ver_cand.get("sim", 0.0)) >= vis_confirm_thresh):
                    return t_row, t_sc, full_rsn, t_years
                if t_sc >= 95 and ver_cand.get("has_ref") and float(ver_cand.get("sim", 0.0)) >= vis_confirm_thresh:
                    return t_row, t_sc, full_rsn, t_years

            if best_overall[0] is not None and best_overall[1] >= 165:
                return best_overall

        return best_overall

    # Augment Mini / A&G Back nameplate OCR once if needed
    working_ocr_bundle = ocr_bundle
    use_initial_recency = (not has_explicit_scope) and (not bool(clean_locked_set))
    matched_row, ocr_score, ocr_reasons, active_recency_years = _match_pool_with_cascade(
        working_ocr_bundle,
        work_root_df,
        work_parallels_map,
        use_recency_cascade=use_initial_recency,
        locked_set_use=clean_locked_set,
        locked_sub_use=clean_locked_subset,
    )

    if (card_geom["is_mini"] or ag_back_ocr["has_ag_ad_text"] or ag_back_ocr["has_brooklyn_text"]) and (
        matched_row is None or ocr_score < top_tier_thresh
    ):
        front_np_lines = _extract_front_nameplate_ocr_lines(front_img, front_box)
        if front_np_lines:
            aug_bundle = {
                "full_lines": list(working_ocr_bundle.get("full_lines", [])) + front_np_lines,
                "header_norm": list(working_ocr_bundle.get("header_norm", [])) + front_np_lines,
                "header_inv": list(working_ocr_bundle.get("header_inv", [])),
                "corner_zoom": list(working_ocr_bundle.get("corner_zoom", [])),
                "ricoh_0deg": list(working_ocr_bundle.get("ricoh_0deg", [])),
            }
            f_row, f_score, f_reasons, f_years = _match_pool_with_cascade(
                aug_bundle,
                work_root_df,
                work_parallels_map,
                use_recency_cascade=use_initial_recency,
                locked_set_use=clean_locked_set,
                locked_sub_use=clean_locked_subset,
            )
            if f_row is not None and f_score > ocr_score:
                matched_row, ocr_score, ocr_reasons, active_recency_years = (
                    f_row,
                    f_score,
                    f"{f_reasons}+MiniFrontOCR".strip("+"),
                    f_years,
                )
                working_ocr_bundle = aug_bundle

    enh_bundle_cached: Optional[dict] = None
    tier3_ran: bool = False

    def _try_same_number_and_player_visual_rescue(
        s_n: str,
        tested_sub: str,
        cn_s: str,
        p_n: str,
        v_subs: list[str],
        cand_df: pd.DataFrame,
        par_map_use: dict,
        locked_set_use: str,
    ) -> Optional[dict]:
        """
        Scores DINOv2 (0° and 180°) against:
          (a) all non-Base subsets/variations sharing exact (Set, Card_Number)
          (b) all inserts/subsets for the detected Player within active scope (<=20 rows)
        If any candidate hits sim >= 0.80, returns its rescue payload to lock & skip Tier-3.
        """
        if cand_df is None or cand_df.empty:
            return None
        tested_key = (canonical_set_key(s_n), canonical_subset_key(tested_sub or "Base", s_n), norm(cn_s))
        seen_keys: set[tuple[str, str, str]] = {tested_key}
        rescue_cands: list[tuple[str, str, str, Any]] = []

        s_key = canonical_set_key(s_n)
        n_cn = norm(cn_s)

        # (a) Non-Base subsets/variations sharing (Set, Card_Number)
        if s_n and n_cn and n_cn != "0":
            for sub_v in v_subs or []:
                ck = (s_key, canonical_subset_key(sub_v, s_n), n_cn)
                if ck not in seen_keys:
                    seen_keys.add(ck)
                    rescue_cands.append((s_n, str(sub_v), cn_s, None))
            set_tmpls = template_catalog.get(s_key, {}) if isinstance(template_catalog, dict) else {}
            for t_sub, t_bkt in set_tmpls.items():
                if not isinstance(t_bkt, dict):
                    continue
                if n_cn in (t_bkt.get("cards") or {}):
                    ck = (s_key, canonical_subset_key(t_sub, s_n), n_cn)
                    if ck not in seen_keys:
                        seen_keys.add(ck)
                        rescue_cands.append((s_n, str(t_sub), cn_s, None))
            # Also query disk-tolerant Set Library index for all parallel/subset refs on disk
            try:
                for disk_v in collect_reference_variants_for_card(
                    s_n, cn_s, template_catalog=template_catalog, reviewed_by_card=reviewed_by_card
                ):
                    dv_sub = str(disk_v.get("subset") or "Base").strip()
                    for vs_opt in (v_subs or []):
                        if _subset_tolerant_eq(dv_sub, vs_opt, s_n):
                            dv_sub = vs_opt
                            break
                    ck_d = (s_key, canonical_subset_key(dv_sub, s_n), n_cn)
                    if ck_d not in seen_keys:
                        seen_keys.add(ck_d)
                        rescue_cands.append((s_n, dv_sub, cn_s, None))
            except Exception:
                pass
            try:
                from Core.scope_filters import lookup_cached_unscoped_index

                r_u_idx = lookup_cached_unscoped_index(cand_df)
                if r_u_idx is not None and r_u_idx.get("unscoped_root_checklist_df") is cand_df:
                    for c_pos in r_u_idx.get("by_exact_card_num", {}).get(n_cn, ()):
                        r_rec = r_u_idx["rows_records"][c_pos]
                        if r_rec.get("_set_key") == s_key:
                            r_obj = cand_df.iloc[c_pos]
                            r_set, r_cn, _, _, _, r_subs = _unpack_row_from(r_obj, par_map_use, locked_set_use)
                            for r_sub in (r_subs or ["Base"]):
                                ck = (canonical_set_key(r_set), canonical_subset_key(r_sub, r_set), norm(r_cn))
                                if ck not in seen_keys:
                                    seen_keys.add(ck)
                                    rescue_cands.append((r_set, str(r_sub), r_cn, r_obj))
                else:
                    same_num_df = cand_df[
                        (cand_df["norm_cnum"] == n_cn)
                        & (cand_df["Set"].astype(str).map(canonical_set_key) == s_key)
                    ]
                    for _, r_obj in same_num_df.iterrows():
                        r_set, r_cn, _, _, _, r_subs = _unpack_row_from(r_obj, par_map_use, locked_set_use)
                        for r_sub in (r_subs or ["Base"]):
                            ck = (canonical_set_key(r_set), canonical_subset_key(r_sub, r_set), norm(r_cn))
                            if ck not in seen_keys:
                                seen_keys.add(ck)
                                rescue_cands.append((r_set, str(r_sub), r_cn, r_obj))
            except Exception:
                pass

        # (b) All inserts/subsets for the detected Player within active scope (capped at 20; O(1) on indexed DF)
        n_plr = norm(p_n)
        if n_plr and p_n != "Unknown Player" and len(n_plr) >= 3:
            try:
                from Core.scope_filters import lookup_cached_unscoped_index

                p_u_idx = lookup_cached_unscoped_index(cand_df)
                if p_u_idx is not None and p_u_idx.get("unscoped_root_checklist_df") is cand_df:
                    p_positions = p_u_idx.get("by_player_token", {}).get(n_plr, ())
                    matched_p = 0
                    for p_pos in p_positions:
                        if p_u_idx["rows_records"][p_pos].get("norm_player") != n_plr:
                            continue
                        r_obj = cand_df.iloc[p_pos]
                        r_set, r_cn, _, _, _, r_subs = _unpack_row_from(r_obj, par_map_use, locked_set_use)
                        for r_sub in (r_subs or ["Base"])[:3]:
                            ck = (canonical_set_key(r_set), canonical_subset_key(r_sub, r_set), norm(r_cn))
                            if ck not in seen_keys:
                                seen_keys.add(ck)
                                rescue_cands.append((r_set, str(r_sub), r_cn, r_obj))
                        matched_p += 1
                        if matched_p >= 20:
                            break
                else:
                    plr_col = "norm_player" if "norm_player" in cand_df.columns else "Player"
                    plr_df = cand_df[cand_df[plr_col].astype(str).map(norm) == n_plr] if plr_col == "Player" else cand_df[cand_df[plr_col] == n_plr]
                    for _, r_obj in plr_df.head(20).iterrows():
                        r_set, r_cn, _, _, _, r_subs = _unpack_row_from(r_obj, par_map_use, locked_set_use)
                        for r_sub in (r_subs or ["Base"])[:3]:
                            ck = (canonical_set_key(r_set), canonical_subset_key(r_sub, r_set), norm(r_cn))
                            if ck not in seen_keys:
                                seen_keys.add(ck)
                                rescue_cands.append((r_set, str(r_sub), r_cn, r_obj))
            except Exception:
                pass

        if not rescue_cands:
            return None

        best_hit: Optional[dict] = None
        for c_set, c_sub, c_cn, c_row in rescue_cands[:24]:
            ver0 = _verify_candidate_whole_image(
                scan_front_crop,
                scan_back_crop,
                c_set,
                c_sub,
                c_cn,
                template_catalog,
                reviewed_by_card,
                batch_visual_memory=batch_visual_memory,
                scan_front_desc=scan_front_desc,
                scan_back_desc=scan_back_desc,
            )
            sim0 = float(ver0.get("sim", 0.0)) if ver0.get("has_ref") else 0.0
            cand_best_sim = sim0
            cand_best_ver = ver0
            cand_won_180 = False

            if sim0 < 0.80 and not _auto_flip_front_180:
                f180_crop, f180_desc = _get_180_front_probe()
                ver180 = _verify_candidate_whole_image(
                    f180_crop,
                    scan_back_crop,
                    c_set,
                    c_sub,
                    c_cn,
                    template_catalog,
                    reviewed_by_card,
                    batch_visual_memory=batch_visual_memory,
                    scan_front_desc=f180_desc,
                    scan_back_desc=scan_back_desc,
                )
                sim180 = float(ver180.get("sim", 0.0)) if ver180.get("has_ref") else 0.0
                if ver180.get("has_ref") and sim180 > cand_best_sim:
                    cand_best_sim = sim180
                    cand_best_ver = ver180
                    cand_won_180 = True

            is_same_cnum_rescue = (canonical_set_key(c_set) == s_key and norm(c_cn) == n_cn)
            if is_same_cnum_rescue and cand_best_sim > 0.0 and canonical_subset_key(c_sub, c_set) != "BASE":
                try:
                    fp_resc = str(cand_best_ver.get("front_abs") or "")
                    if not fp_resc:
                        r_tol_c = resolve_reference_card_tolerant(c_set, c_sub, c_cn, template_catalog=template_catalog)
                        fp_resc = str((r_tol_c or {}).get("front_path") or "")
                    if fp_resc and Path(fp_resc).exists():
                        ref_arr_c = _get_cached_cand_ref_rgb(fp_resc)
                        if ref_arr_c is not None:
                            bdr_r = score_border_ring_parallel(
                                scan_front_crop,
                                subset_name=c_sub,
                                candidate_ref=ref_arr_c,
                                scan_already_cropped=True,
                                refs_already_cropped=True,
                            )
                            if bdr_r.get("ring_sim") is not None:
                                cand_best_sim = round(0.58 * cand_best_sim + 0.42 * float(bdr_r["ring_sim"]), 4)
                            cand_best_sim = round(cand_best_sim + 0.35 * float(bdr_r.get("score_delta", 0.0)), 4)
                except Exception:
                    pass
            req_rescue_sim = max(0.75, float(vis_confirm_thresh)) if is_same_cnum_rescue else 0.80
            if cand_best_sim >= req_rescue_sim and (best_hit is None or cand_best_sim > best_hit["sim"]):
                best_hit = {
                    "sim": cand_best_sim,
                    "ver": cand_best_ver,
                    "won_180": cand_won_180,
                    "set": c_set,
                    "subset": c_sub,
                    "cnum": c_cn,
                    "row": c_row,
                }
        return best_hit

    def _run_tier1_to_tier4(
        init_row: Any,
        init_score: int,
        init_reasons: str,
        init_years: Optional[set[int]],
        cand_df: pd.DataFrame,
        par_map_use: dict,
        use_recency: bool,
        scope_rules_use: Optional[list[dict]],
        locked_set_use: str,
        locked_sub_use: str,
    ) -> dict:
        nonlocal enh_bundle_cached, tier3_ran
        s_n, cn_s, p_n, t_n, a_s, v_subs = _unpack_row_from(init_row, par_map_use, locked_set_use)
        cur_row = init_row
        cur_score = int(init_score)
        cur_reasons = str(init_reasons or "")
        t_tag = "T1_OCR_Lock"
        f_rev = False
        r_reasons: list[str] = []
        id_sim = 0.0
        m_front = ""
        m_back = ""
        orig_src = ""
        orig_back_abs = ""
        rescued_subset = ""
        base_tested_sim = 0.0
        t3_conf = False
        t4_conf = False
        t3_locked_same = False

        t_12_0 = time.perf_counter()
        if cur_row is not None and cur_score >= top_tier_thresh:
            t_tag = "T1_OCR_Lock"
            cur_reasons = f"{cur_reasons}+T1_OCR_Lock".strip("+")
            t1_sub_chk = _pick_identity_verify_subset(s_n, v_subs, locked_sub_use)
            if cn_s != "0":
                t1_ver = _cached_verify(s_n, t1_sub_chk, cn_s, allow_180_flip=True)
                if t1_ver.get("has_ref"):
                    id_sim = float(t1_ver["sim"])
                    base_tested_sim = id_sim
                    m_front = t1_ver.get("front_rel", "")
                    m_back = t1_ver.get("back_rel", "")
                    orig_src = str(t1_ver.get("origin_source") or t1_ver.get("source") or "")
                    orig_back_abs = str(t1_ver.get("back_abs") or "")
                # If [Base] visual similarity is depressed on a strong T1 OCR hit, probe same-card parallel refs
                if not locked_sub_use and (not t1_ver.get("has_ref") or id_sim < t1_low_vis_flag):
                    t1_rescue = _try_same_number_and_player_visual_rescue(
                        s_n=s_n,
                        tested_sub=t1_sub_chk,
                        cn_s=cn_s,
                        p_n=p_n,
                        v_subs=v_subs,
                        cand_df=cand_df,
                        par_map_use=par_map_use,
                        locked_set_use=locked_set_use,
                    )
                    if t1_rescue is not None and float(t1_rescue["sim"]) >= max(vis_confirm_thresh, id_sim + 0.03):
                        if t1_rescue.get("won_180"):
                            _apply_front_180_flip()
                        if t1_rescue.get("row") is not None:
                            cur_row = t1_rescue["row"]
                            s_n, cn_s, p_n, t_n, a_s, v_subs = _unpack_row_from(cur_row, par_map_use, locked_set_use)
                        r_sub_t1 = str(t1_rescue.get("subset") or "").strip()
                        if r_sub_t1 and r_sub_t1 not in v_subs:
                            v_subs = [r_sub_t1] + list(v_subs)
                        if r_sub_t1 and canonical_subset_key(r_sub_t1, s_n) != "BASE":
                            rescued_subset = r_sub_t1
                        r_ver_t1 = t1_rescue["ver"]
                        id_sim = float(t1_rescue["sim"])
                        m_front = r_ver_t1.get("front_rel", "") or m_front
                        m_back = r_ver_t1.get("back_rel", "") or m_back
                        orig_src = str(r_ver_t1.get("origin_source") or r_ver_t1.get("source") or "Tier1_ParallelRescue")
                        orig_back_abs = str(r_ver_t1.get("back_abs") or "")
                        cur_reasons = f"{cur_reasons}+T1_ParallelRescue({r_sub_t1}:{id_sim:.2f})".strip("+")
            dt_12 = time.perf_counter() - t_12_0
            phase_timings["t1_t2"] = round(phase_timings["t1_t2"] + dt_12, 3)
            phase_timings["t1_t2_s"] = round(phase_timings["t1_t2_s"] + dt_12, 6)
        else:
            t2_sub_chk = _pick_identity_verify_subset(s_n, v_subs, locked_sub_use)
            t2_ver = _cached_verify(s_n, t2_sub_chk, cn_s, allow_180_flip=True) if (cur_row is not None and cn_s != "0") else {"has_ref": False, "sim": 0.0}
            dt_12 = time.perf_counter() - t_12_0
            phase_timings["t1_t2"] = round(phase_timings["t1_t2"] + dt_12, 3)
            phase_timings["t1_t2_s"] = round(phase_timings["t1_t2_s"] + dt_12, 6)

            if t2_ver.get("has_ref"):
                id_sim = float(t2_ver.get("sim", 0.0))
                base_tested_sim = id_sim
                m_front = t2_ver.get("front_rel", "") or m_front
                m_back = t2_ver.get("back_rel", "") or m_back
                orig_src = str(t2_ver.get("origin_source") or t2_ver.get("source") or "")
                orig_back_abs = str(t2_ver.get("back_abs") or "")

            if t2_ver.get("has_ref") and float(t2_ver.get("sim", 0.0)) >= vis_confirm_thresh:
                t_tag = f"T2_VisualConfirmed({t2_ver['sim']:.2f})"
                cur_reasons = f"{cur_reasons}+{t_tag}".strip("+")
                if log_cb:
                    log_cb(f"    🔵 [Tier 2 Visual Confirm] #{cn_s} {p_n} (OCR {cur_score} -> Vis {id_sim:.3f} via {t2_ver.get('source','')})")
            else:
                rescue_hit = None
                if float(t2_ver.get("sim", 0.0)) < vis_confirm_thresh:
                    rescue_hit = _try_same_number_and_player_visual_rescue(
                        s_n=s_n,
                        tested_sub=t2_sub_chk,
                        cn_s=cn_s,
                        p_n=p_n,
                        v_subs=v_subs,
                        cand_df=cand_df,
                        par_map_use=par_map_use,
                        locked_set_use=locked_set_use,
                    )
                if rescue_hit is not None:
                    if rescue_hit.get("won_180"):
                        _apply_front_180_flip()
                    if rescue_hit.get("row") is not None:
                        cur_row = rescue_hit["row"]
                        s_n, cn_s, p_n, t_n, a_s, v_subs = _unpack_row_from(cur_row, par_map_use, locked_set_use)
                    else:
                        s_n = rescue_hit["set"]
                        cn_s = rescue_hit["cnum"]
                    r_sub = str(rescue_hit.get("subset") or "").strip()
                    if r_sub and r_sub not in v_subs:
                        v_subs = [r_sub] + list(v_subs)
                    if r_sub and canonical_subset_key(r_sub, s_n) != "BASE":
                        rescued_subset = r_sub
                    r_ver = rescue_hit["ver"]
                    id_sim = float(rescue_hit["sim"])
                    m_front = r_ver.get("front_rel", "") or m_front
                    m_back = r_ver.get("back_rel", "") or m_back
                    orig_src = str(r_ver.get("origin_source") or r_ver.get("source") or "Tier2_VisualRescue")
                    orig_back_abs = str(r_ver.get("back_abs") or "")
                    t_tag = f"T2_VisualRescue({id_sim:.2f})"
                    cur_reasons = f"{cur_reasons}+{t_tag}".strip("+")
                    if log_cb:
                        log_cb(f"    🔵 [Tier 2 Visual Rescue] #{cn_s} {p_n} [{r_sub}] (Vis {id_sim:.3f})")
                else:
                    if not tier3_ran:
                        tier3_ran = True
                        if log_cb:
                            log_cb(
                                f"    🟠 [Tier 3 Re-Read + Front OCR] OCR {cur_score} failed Tier 2 visual check "
                                f"(sim={t2_ver.get('sim', 0.0):.3f}) on #{cn_s} {p_n} — running enhanced back + front OCR..."
                            )
                        t_3_0 = time.perf_counter()
                        if enh_bundle_cached is None:
                            enh_bundle_cached = _extract_enhanced_back_and_front_ocr(
                                front_img, back_oriented, front_box, back_box, working_ocr_bundle
                            )
                            enh_win_cw = int(enh_bundle_cached.get("enhanced_back_winning_cw") or 0) % 360
                            if enh_win_cw in (90, 180, 270) and _auto_rotate_back_cw == 0:
                                _apply_back_cw_rotation(enh_win_cw)
                    else:
                        t_3_0 = time.perf_counter()
                    f_rev = True
                    r_reasons.append("low_vis_sim" if t2_ver.get("has_ref") else "tier3_reread")
                    t3_row, t3_score, t3_reasons, t3_years = _match_pool_with_cascade(
                        enh_bundle_cached,
                        cand_df,
                        par_map_use,
                        use_recency_cascade=use_recency,
                        locked_set_use=locked_set_use,
                        locked_sub_use=locked_sub_use,
                    )
                    if t3_years:
                        init_years = t3_years

                    if t3_row is not None:
                        t3_set, t3_cn, t3_plr, t3_tm, t3_attr, t3_subs = _unpack_row_from(t3_row, par_map_use, locked_set_use)
                        t3_sub_chk = _pick_identity_verify_subset(t3_set, t3_subs, locked_sub_use)
                        t3_ver = _cached_verify(t3_set, t3_sub_chk, t3_cn, allow_180_flip=True)
                        if (t3_ver.get("has_ref") and float(t3_ver.get("sim", 0.0)) >= vis_confirm_thresh) or (
                            t3_score >= top_tier_thresh and (not t3_ver.get("has_ref") or float(t3_ver.get("sim", 0.0)) >= vis_confirm_thresh)
                        ):
                            s_n, cn_s, p_n, t_n, a_s, v_subs = t3_set, t3_cn, t3_plr, t3_tm, t3_attr, t3_subs
                            cur_row = t3_row
                            cur_score = max(cur_score, t3_score)
                            if t3_ver.get("has_ref"):
                                id_sim = float(t3_ver.get("sim", 0.0))
                                m_front = t3_ver.get("front_rel", "") or m_front
                                m_back = t3_ver.get("back_rel", "") or m_back
                                orig_src = str(t3_ver.get("origin_source") or t3_ver.get("source") or "")
                                orig_back_abs = str(t3_ver.get("back_abs") or "")
                            t_tag = f"T3_ReRead+FrontOCR({id_sim:.2f})" if id_sim > 0 else "T3_ReRead+FrontOCR"
                            cur_reasons = f"{t3_reasons}+{t_tag}".strip("+")
                            t3_conf = True
                            if log_cb:
                                log_cb(f"    ✅ [Tier 3 Recovered] #{cn_s} {p_n} (OCR {cur_score}, Vis {id_sim:.3f}) [Flagged for Review]")
                        elif t3_score > cur_score + 15:
                            s_n, cn_s, p_n, t_n, a_s, v_subs = t3_set, t3_cn, t3_plr, t3_tm, t3_attr, t3_subs
                            cur_row = t3_row
                            cur_score = t3_score
                            if t3_ver.get("has_ref"):
                                id_sim = float(t3_ver.get("sim", 0.0))
                                m_front = t3_ver.get("front_rel", "") or m_front
                                m_back = t3_ver.get("back_rel", "") or m_back
                                orig_src = str(t3_ver.get("origin_source") or t3_ver.get("source") or "")
                                orig_back_abs = str(t3_ver.get("back_abs") or "")
                            t_tag = f"T3_Attempt({id_sim:.2f})" if id_sim > 0 else "T3_Attempt"
                            cur_reasons = f"{t3_reasons}+T3_Attempt".strip("+")
                        else:
                            if t3_ver.get("has_ref") and id_sim <= 0.0 and t3_cn == cn_s:
                                id_sim = float(t3_ver.get("sim", 0.0))
                                m_front = t3_ver.get("front_rel", "") or m_front
                                m_back = t3_ver.get("back_rel", "") or m_back
                                orig_src = str(t3_ver.get("origin_source") or t3_ver.get("source") or "")
                                orig_back_abs = str(t3_ver.get("back_abs") or "")
                            t_tag = f"T3_Unconfirmed({id_sim:.2f})" if id_sim > 0 else "T3_Unconfirmed"

                        # Cap 1,200-image Tier-4 visual sweep when initial OCR & Tier-3 lock the exact same card
                        # with reasonable visual similarity (>=0.62), while STILL allowing Tier 5 CardSight fallback!
                        if (
                            not t3_conf
                            and cur_row is not None
                            and cn_s != "0"
                            and canonical_set_key(t3_set) == canonical_set_key(s_n)
                            and norm(t3_cn) == norm(cn_s)
                            and max(cur_score, t3_score) >= 165
                            and id_sim >= 0.62
                        ):
                            t3_locked_same = True
                            cur_reasons = f"{cur_reasons}+T3_OCRLockedSkipT4".strip("+")
                    else:
                        t_tag = "T3_Unconfirmed"

                    dt_3 = time.perf_counter() - t_3_0
                    phase_timings["t3_ocr"] = round(phase_timings["t3_ocr"] + dt_3, 3)
                    phase_timings["t3_ocr_s"] = round(phase_timings["t3_ocr_s"] + dt_3, 6)

                    # TIER 4: Constrained Full-Set / Catalog Visual Search (sport + recency tier + scope_filters)
                    if not t3_conf and not t3_locked_same and cand_df is not None and not cand_df.empty:
                        t_4_0 = time.perf_counter()
                        t4_res = None
                        if use_recency:
                            t4_year_tiers: list[Optional[set[int]]] = [
                                {2026},
                                {2025},
                                set(range(2020, 2025)),
                                None,
                            ]
                            if init_years:
                                t4_year_tiers = [init_years] + [yt for yt in t4_year_tiers if yt != init_years]
                        else:
                            t4_year_tiers = [None]

                        for yt_filter in t4_year_tiers:
                            t4_res = _search_set_visually(
                                front_img=front_img,
                                front_box=front_box,
                                back_img=back_oriented,
                                back_box=back_box,
                                set_name=s_n,
                                preferred_subset=locked_sub_use or "Base",
                                active_root_df=cand_df,
                                parallels_map=par_map_use,
                                template_catalog=template_catalog,
                                reviewed_by_card=reviewed_by_card,
                                batch_visual_memory=batch_visual_memory,
                                log_cb=log_cb,
                                scan_front_desc=scan_front_desc,
                                front_id_crop_img=scan_front_crop,
                                back_id_crop_img=scan_back_crop,
                                detected_sport=detected_sport if detected_sport_conf >= 0.55 else "",
                                allowed_recency_years=yt_filter,
                                scope_filters=scope_rules_use,
                            )
                            if t4_res is not None or not use_recency:
                                break

                        dt_4 = time.perf_counter() - t_4_0
                        phase_timings["t4_vis"] = round(phase_timings["t4_vis"] + dt_4, 3)
                        phase_timings["t4_vis_s"] = round(phase_timings["t4_vis_s"] + dt_4, 6)
                        if t4_res is not None:
                            s_n = t4_res["Set"]
                            cn_s = t4_res["Card_Number"]
                            p_n = t4_res["Player"]
                            t_n = t4_res["Team"]
                            a_s = t4_res["Attributes"]
                            v_subs = t4_res["valid_subsets"]
                            t4_sub_hit = str(t4_res.get("Subset") or "").strip()
                            if t4_sub_hit and canonical_subset_key(t4_sub_hit, s_n) != "BASE":
                                rescued_subset = t4_sub_hit
                                if t4_sub_hit not in v_subs:
                                    v_subs = [t4_sub_hit] + list(v_subs)
                            id_sim = float(t4_res["sim"])
                            m_front = t4_res.get("front_rel", "")
                            m_back = t4_res.get("back_rel", "")
                            orig_src = str(t4_res.get("source") or "Tier4_Visual")
                            t_tag = f"T4_SetVisual({id_sim:.2f})"
                            cur_reasons = f"{cur_reasons}+{t_tag}".strip("+")
                            t4_conf = True
                            # Remove earlier candidate's low_vis_sim if Tier 4 visually confirmed a new card >= 0.75
                            if id_sim >= vis_confirm_thresh and "low_vis_sim" in r_reasons:
                                r_reasons = [r for r in r_reasons if r != "low_vis_sim"]
                                if "tier4_visual" not in r_reasons:
                                    r_reasons.append("tier4_visual")

        is_confident = bool(
            cur_row is not None
            and cn_s != "0"
            and p_n != "Unknown Player"
            and (
                (t_tag == "T1_OCR_Lock" and not (0.0 < id_sim < t1_low_vis_flag))
                or str(t_tag).startswith("T2_Visual")
                or t3_conf
                or t4_conf
            )
        )
        return {
            "matched_row": cur_row,
            "set_name": s_n,
            "cnum_str": cn_s,
            "player_name": p_n,
            "team_name": t_n,
            "attr_str": a_s,
            "valid_subsets": v_subs,
            "rescued_subset": rescued_subset,
            "base_tested_sim": base_tested_sim,
            "ocr_score": cur_score,
            "ocr_reasons": cur_reasons,
            "tier_tag": t_tag,
            "force_needs_review": f_rev,
            "review_reasons": r_reasons,
            "id_vis_sim": id_sim,
            "matched_tmpl_front": m_front,
            "matched_tmpl_back": m_back,
            "origin_source": orig_src,
            "origin_back_abs": orig_back_abs,
            "t3_confirmed": t3_conf,
            "t4_confirmed": t4_conf,
            "is_confident": is_confident,
        }

    pass1 = _run_tier1_to_tier4(
        init_row=matched_row,
        init_score=ocr_score,
        init_reasons=ocr_reasons,
        init_years=active_recency_years,
        cand_df=work_root_df,
        par_map_use=work_parallels_map,
        use_recency=use_initial_recency,
        scope_rules_use=explicit_scope_rules if has_explicit_scope else None,
        locked_set_use=clean_locked_set,
        locked_sub_use=clean_locked_subset,
    )

    outside_scope_filter = False
    active_pass = pass1

    # HARD-LOCKED Explicit Set Scope: Tier 1-4 + DINOv2 + player-name fallback stay inside the scoped
    # set(s). Escape to `outside_scope_filter` ONLY on an exact foreign CMP code OR
    # (OCR >= 225 AND id_vis_sim >= 0.90) — see `Core.scope_filters.should_allow_outside_scope_escape`.
    from Core.scope_filters import is_set_allowed_by_scope as _scope_set_ok_fn
    from Core.scope_filters import should_allow_outside_scope_escape as _scope_escape_gate_fn

    cmp_foreign_exact = False
    try:
        _cmp_set = str((learned_cmp_entry or {}).get("set") or "").strip()
        if has_explicit_scope and detected_cmp_code and _cmp_set:
            cmp_foreign_exact = not _scope_set_ok_fn(_cmp_set, explicit_scope_rules)
    except Exception:
        cmp_foreign_exact = False

    if has_explicit_scope and not pass1["is_confident"]:
        esc_pass = None
        if allow_scope_escape_hatch and clean_full_df is not None and not clean_full_df.empty:
            esc_row, esc_score, esc_reasons, esc_years = _match_pool_with_cascade(
                working_ocr_bundle,
                clean_full_df,
                base_parallels_map,
                use_recency_cascade=True,
                locked_set_use="",
                locked_sub_use="",
            )
            esc_pass = _run_tier1_to_tier4(
                init_row=esc_row,
                init_score=esc_score,
                init_reasons=f"{esc_reasons}+ScopeEscapeHatch".strip("+"),
                init_years=esc_years,
                cand_df=clean_full_df,
                par_map_use=base_parallels_map,
                use_recency=True,
                scope_rules_use=None,
                locked_set_use="",
                locked_sub_use="",
            )
        gate_src = esc_pass if esc_pass is not None else pass1
        if _scope_escape_gate_fn(
            True,
            foreign_cmp_exact=cmp_foreign_exact,
            ocr_score=gate_src.get("ocr_score", 0),
            id_vis_sim=gate_src.get("id_vis_sim", 0.0),
        ):
            outside_scope_filter = True
            if esc_pass is not None and (
                esc_pass["is_confident"] or esc_pass["ocr_score"] > pass1["ocr_score"] or pass1["cnum_str"] == "0"
            ):
                active_pass = esc_pass
                work_parallels_map = base_parallels_map
        else:
            # Stay hard-locked inside scope; flag for review instead of escaping on weak evidence.
            pass1 = dict(pass1)
            pass1["force_needs_review"] = True
            pass1["review_reasons"] = list(pass1.get("review_reasons") or []) + ["scope_locked_low_confidence"]
            active_pass = pass1

    set_name = active_pass["set_name"]
    cnum_str = active_pass["cnum_str"]
    player_name = active_pass["player_name"]
    team_name = active_pass["team_name"]
    attr_str = active_pass["attr_str"]
    valid_subsets = list(active_pass["valid_subsets"] or ["Base"])
    ocr_score = int(active_pass["ocr_score"])
    ocr_reasons = active_pass["ocr_reasons"]
    tier_tag = active_pass["tier_tag"]
    force_needs_review = bool(active_pass["force_needs_review"])
    review_reasons = list(active_pass["review_reasons"])
    confirmed_vis_sim = float(active_pass["id_vis_sim"])
    matched_tmpl_front = active_pass["matched_tmpl_front"]
    matched_tmpl_back = active_pass["matched_tmpl_back"]
    origin_source = active_pass["origin_source"]
    origin_back_abs = active_pass["origin_back_abs"]
    t3_confirmed = bool(active_pass["t3_confirmed"])
    t4_confirmed = bool(active_pass["t4_confirmed"])
    rescued_subset = str(active_pass.get("rescued_subset") or "").strip()
    base_tested_sim_val = float(active_pass.get("base_tested_sim", 0.0) or 0.0)
    top3_str = ""
    is_ambig = False
    t5_skip_reason = "confirmed_prior_tier"

    if outside_scope_filter:
        force_needs_review = True
        if "outside_scope_filter" not in review_reasons:
            review_reasons.insert(0, "outside_scope_filter")

    # TIER 5: Still Unconfirmed -> CardSightAI Fallback (gated by `allow_cardsight` during batch identification)
    is_prior_confirmed = (
        tier_tag == "T1_OCR_Lock"
        or str(tier_tag).startswith("T2_Visual")
        or t3_confirmed
        or t4_confirmed
    )
    eff_allow_cardsight = _resolve_effective_allow_cardsight(
        allow_cardsight=allow_cardsight,
        scope_filters=scope_filters,
        source_hint=source_hint,
        batch_visual_memory=batch_visual_memory,
    )
    if not is_prior_confirmed:
        t5_skip_box: dict[str, str] = {}
        t_t5_start = time.perf_counter()
        t5_df_pool = clean_full_df if (outside_scope_filter and allow_scope_escape_hatch) else work_root_df
        t5_par_pool = base_parallels_map if (outside_scope_filter and allow_scope_escape_hatch) else work_parallels_map
        if eff_allow_cardsight:
            cs_res = identify_card_with_cardsight_fallback(
                front_img=front_img,
                front_box=front_box,
                root_df=t5_df_pool,
                parallels_map=t5_par_pool,
                locked_set="" if outside_scope_filter else clean_locked_set,
                skip_reason_out=t5_skip_box,
                excluded_identities=excluded_identities,
            )
            t5_skip_reason = str(t5_skip_box.get("reason") or "")
        else:
            cs_res = None
            t5_skip_reason = "allow_cardsight_disabled"
        dt_t5 = time.perf_counter() - t_t5_start
        phase_timings["t5_cs"] = round(dt_t5, 6)
        phase_timings["t5_cs_s"] = round(dt_t5, 6)
        if cs_res is not None:
            set_name = cs_res["Set"]
            cnum_str = cs_res["Card_Number"]
            player_name = cs_res["Player"]
            team_name = cs_res["Team"]
            attr_str = cs_res["Attributes"]
            valid_subsets = cs_res["valid_subsets"]
            tier_tag = "T5_CardSightAI"
            ocr_reasons = f"{ocr_reasons}+T5_CardSightAI".strip("+")
            if cnum_str != "0":
                t5_ver = _cached_verify(
                    set_name,
                    clean_locked_subset or (valid_subsets[0] if valid_subsets else "Base"),
                    cnum_str,
                )
                if t5_ver.get("has_ref"):
                    confirmed_vis_sim = float(t5_ver.get("sim", 0.0))
                    matched_tmpl_front = t5_ver.get("front_rel", "") or matched_tmpl_front
                    matched_tmpl_back = t5_ver.get("back_rel", "") or matched_tmpl_back
                    origin_source = str(t5_ver.get("origin_source") or t5_ver.get("source") or origin_source)
                    origin_back_abs = str(t5_ver.get("back_abs") or origin_back_abs)
        else:
            tier_tag = "T5_Unconfirmed"
            is_ambig = True
            if "unconfirmed" not in review_reasons:
                review_reasons.append("unconfirmed")
            if t5_skip_reason:
                ocr_reasons = f"{ocr_reasons}+T5Skip({t5_skip_reason})".strip("+")

    cmp_hint_sub = (
        str(learned_cmp_entry.get("subset") or "")
        if (learned_cmp_entry and canonical_set_key(str(learned_cmp_entry.get("set") or "")) == canonical_set_key(set_name))
        else ""
    )

    # ------------------------------------------------------------------
    # SUBSET / PARALLEL MATCHING & MANDATORY VISUAL VALIDATION TOURNAMENT
    # (Strictly separating `id_vis_sim` from `parallel_conf`!)
    # ------------------------------------------------------------------
    t_par_start = time.perf_counter()
    parallel_conf: Optional[float] = None
    eff_locked_sub = "" if outside_scope_filter else clean_locked_subset
    is_locked_base = bool(eff_locked_sub and canonical_subset_key(eff_locked_sub, set_name) == "BASE")

    if is_locked_base:
        chosen_sub = eff_locked_sub
        top3_str = (
            f"{eff_locked_sub}({confirmed_vis_sim:.3f} [{tier_tag}])"
            if confirmed_vis_sim > 0
            else f"{eff_locked_sub}(Locked - NoRef)"
        )
        if not matched_tmpl_front:
            s_tmpls_lk = template_catalog.get(canonical_set_key(set_name), {})
            n_cn_lk = norm(cnum_str)
            for t_sub_k, t_bkt in s_tmpls_lk.items():
                if isinstance(t_bkt, dict) and canonical_subset_key(t_sub_k, set_name) == "BASE":
                    c_hits = t_bkt.get("cards", {}).get(n_cn_lk) or t_bkt.get("cards", {}).get("_GENERIC") or []
                    if c_hits:
                        fp_lk = c_hits[0].get("front_path") or ""
                        bp_lk = c_hits[0].get("back_path") or ""
                        if fp_lk:
                            matched_tmpl_front = _format_rel_template_ref(Path(fp_lk), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
                        if bp_lk:
                            matched_tmpl_back = _format_rel_template_ref(Path(bp_lk), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
                            if not origin_back_abs:
                                origin_back_abs = str(bp_lk)
                        break
    else:
        mf_src_lbl = "Prior"
        if eff_locked_sub:
            chosen_sub = eff_locked_sub
            top3_str = f"{eff_locked_sub}(PreSelected)"
        elif rescued_subset and canonical_subset_key(rescued_subset, set_name) != "BASE":
            # Preserve visual-rescue subset/parallel hit (`[Chrome Refractor]`, `[Pink]`, `[Crackle]`, etc.)
            chosen_sub = rescued_subset
            if rescued_subset not in valid_subsets:
                valid_subsets = [rescued_subset] + list(valid_subsets)
            parallel_conf = round(float(confirmed_vis_sim), 4) if confirmed_vis_sim > 0 else None
            top3_str = f"{rescued_subset}({confirmed_vis_sim:.3f} [VisualRescue])"
            mf_src_lbl = "VisualRescue"
        else:
            (
                chosen_sub,
                mf_raw_sim,
                top3_str,
                is_ambig_m,
                _,
                _,
                mf_src_lbl,
                mf_rel,
                mb_rel,
            ) = match_front_to_templates(
                front_img=front_img,
                front_box=front_box,
                set_name=set_name,
                card_number=cnum_str,
                valid_subsets=valid_subsets,
                ordinary_roots=ordinary_roots,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                reviewed_parallels=reviewed_parallels,
                parallel_heavy_mode=parallel_heavy_mode,
                cmp_hint_subset=cmp_hint_sub or None,
                stamped_print_run=stamped_pr,
                back_img=back_oriented,
                back_box=back_box,
                front_id_crop_img=scan_front_crop,
                back_id_crop_img=scan_back_crop,
                card_size_override=card_size_override,
                batch_dominant_subset_canon=batch_dom_sub_canon,
            )
            # Never record the 0.72 `Prior` fallback as measured similarity!
            if mf_src_lbl not in ("Prior", "DefaultBase") and mf_raw_sim > 0:
                parallel_conf = round(float(mf_raw_sim), 4)
            if is_ambig_m:
                is_ambig = True
            if mf_rel:
                matched_tmpl_front = mf_rel
            if mb_rel:
                matched_tmpl_back = mb_rel

        # Hydrate any Set Library parallel reference images on disk for `(Set, Card_Number)` into `valid_subsets`
        disk_parallel_refs = collect_reference_variants_for_card(
            set_name, cnum_str, template_catalog=template_catalog, reviewed_by_card=reviewed_by_card
        ) if (set_name and cnum_str and cnum_str != "0") else []
        if disk_parallel_refs and not has_explicit_scope:
            existing_canons = {canonical_subset_key(vs_e, set_name) for vs_e in valid_subsets}
            for dv_r in disk_parallel_refs:
                dv_sub_r = str(dv_r.get("subset") or "").strip()
                if dv_sub_r and canonical_subset_key(dv_sub_r, set_name) not in existing_canons:
                    if not any(_subset_tolerant_eq(dv_sub_r, vs_e, set_name) for vs_e in valid_subsets):
                        valid_subsets.append(dv_sub_r)
                        existing_canons.add(canonical_subset_key(dv_sub_r, set_name))

        has_base_in_valid = any(canonical_subset_key(s, set_name) == "BASE" for s in (valid_subsets or []))
        is_insert_family_card = not has_base_in_valid
        canon_ins_root_card: Optional[str] = None
        if is_insert_family_card:
            canon_ins_root_card = next((s for s in valid_subsets if s in (ordinary_roots or set())), None)
            if canon_ins_root_card is None:
                try:
                    from Core.parallel_inference import detect_canonical_insert_root

                    canon_ins_root_card = detect_canonical_insert_root(valid_subsets)
                except Exception:
                    canon_ins_root_card = None

        is_non_root_card = (
            canonical_subset_key(chosen_sub, set_name) != "BASE"
            and not (
                canon_ins_root_card
                and canonical_subset_key(chosen_sub, set_name) == canonical_subset_key(canon_ins_root_card, set_name)
            )
        )
        has_mini_or_ag_subs = any(
            _is_unframed_mini_subset(s, set_name, template_catalog) or _is_ag_back_subset(s) or _is_brooklyn_back_subset(s)
            for s in (valid_subsets or [])
        )
        bdr_probe = (
            score_border_ring_parallel(
                scan_front_crop,
                subset_name=canon_ins_root_card or "Base",
                scan_already_cropped=True,
                is_insert_family=is_insert_family_card,
                is_canonical_insert_root=is_insert_family_card,
            )
            if len(valid_subsets) > 1
            else {"is_colored_border": False}
        )

        # Check ALL Back & Front OCR tokens for stamped serial numbers BEFORE deciding parallel tournament
        all_front_ocr_lines = (
            list(working_ocr_bundle.get("header_norm") or [])
            + list(working_ocr_bundle.get("header_inv") or [])
            + list(working_ocr_bundle.get("corner_zoom") or [])
        )
        all_back_ocr_lines = (
            list(working_ocr_bundle.get("full_lines") or [])
            + list(working_ocr_bundle.get("ricoh_0deg") or [])
        )
        pre_sn_denom = stamped_pr or extract_stamped_serial_print_run(
            front_img,
            all_back_ocr_lines,
            front_ocr_lines=all_front_ocr_lines,
            scan_front_for_stamp=False,
        )
        has_numbered_valid_sub = any(
            bool(
                _extract_subset_print_run_denom(
                    s_chk,
                    (print_run_map or {}).get((set_name, s_chk, norm(cnum_str)))
                    or (print_run_map or {}).get((set_name, s_chk, cnum_str))
                    or "",
                )
            )
            for s_chk in (valid_subsets or [])
        ) or any(s_chk.strip().upper() == "GOLD" for s_chk in (valid_subsets or []))

        has_parallel_variants = (len(valid_subsets) > 1) or (len(disk_parallel_refs) > 1)
        is_tier2_matched = str(tier_tag).startswith("T2_") or t3_confirmed or t4_confirmed

        # NEVER skip parallel detection whenever `(Set, Card_Number)` has parallel variants AND
        # (`OCR >= 150` OR Tier-2 matched)—even in Stage-1 Fast ID and even when `vis_sim < 0.75`!
        should_run_par_verify = (
            len(valid_subsets) >= 1
            and not bool(eff_locked_sub)
            and (
                (has_parallel_variants and (ocr_score >= 150 or is_tier2_matched))
                or is_non_root_card
                or bool(rescued_subset)
                or bool(bdr_probe.get("is_colored_border") and has_parallel_variants)
                or bool(pre_sn_denom)
                or (card_geom["is_mini"] and has_mini_or_ag_subs)
                or (has_mini_or_ag_subs and (ag_back_ocr["has_ag_ad_text"] or ag_back_ocr["has_brooklyn_text"]))
            )
        )

        effective_stamped_pr = pre_sn_denom
        if (
            should_run_par_verify
            and not effective_stamped_pr
            and has_numbered_valid_sub
            and (
                bdr_probe.get("is_colored_border")
                or (0.0 < confirmed_vis_sim < t1_low_vis_flag)
                or parallel_heavy_mode
            )
        ):
            effective_stamped_pr = extract_stamped_serial_print_run(
                front_img, all_back_ocr_lines, front_ocr_lines=all_front_ocr_lines, scan_front_for_stamp=True
            )

        par_res = None
        if should_run_par_verify:
            par_res = detect_parallel_variant(
                front_img=front_img,
                front_box=front_box,
                back_img=back_oriented,
                back_box=back_box,
                set_name=set_name,
                card_number=cnum_str,
                current_subset=chosen_sub,
                valid_subsets=valid_subsets,
                ordinary_roots=ordinary_roots,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                reviewed_parallels=reviewed_parallels,
                parallel_heavy_mode=eff_parallel_heavy,
                parallel_heavy_stack=eff_parallel_heavy,
                back_ocr_blob=back_ocr_blob,
                front_ocr_lines=all_front_ocr_lines,
                back_ocr_lines=all_back_ocr_lines,
                print_run_map=print_run_map,
                detected_serial_denom=effective_stamped_pr,
                card_attributes=attr_str,
                cmp_hint_subset=cmp_hint_sub,
                scan_front_desc=scan_front_desc,
                front_id_crop_img=scan_front_crop,
                back_id_crop_img=scan_back_crop,
                holder_type=holder_type,
                source_hint=source_hint,
                card_size_override=card_size_override,
                batch_dominant_subset_canon=batch_dom_sub_canon,
                rescued_subset=rescued_subset,
                rescued_sim=confirmed_vis_sim if rescued_subset else 0.0,
                base_vis_sim=base_tested_sim_val if base_tested_sim_val > 0 else confirmed_vis_sim,
                vis_confirm_thresh=vis_confirm_thresh,
                disk_parallel_refs=disk_parallel_refs,
                team_name=team_name,
                excluded_identities=excluded_identities,
            )

            # Escape Hatch for stray excluded-Base cards inside a parallel-only set scope
            full_card_subs = list(
                base_parallels_map.get((set_name, norm(cnum_str), norm(player_name)))
                or base_parallels_map.get((set_name, cnum_str, player_name))
                or []
            )
            if (
                has_explicit_scope
                and not outside_scope_filter
                and _scope_escape_gate_fn(
                    True,
                    foreign_cmp_exact=cmp_foreign_exact,
                    ocr_score=ocr_score,
                    id_vis_sim=confirmed_vis_sim,
                )
                and len(full_card_subs) > len(valid_subsets)
                and any(canonical_subset_key(fs, set_name) == "BASE" for fs in full_card_subs)
                and not has_base_in_valid
                and not bdr_probe.get("is_colored_border")
                and not effective_stamped_pr
                and (par_res["score"] <= 0.0 or par_res["is_ambiguous"])
            ):
                outside_scope_filter = True
                force_needs_review = True
                if "outside_scope_filter" not in review_reasons:
                    review_reasons.insert(0, "outside_scope_filter")
                if allow_scope_escape_hatch:
                    valid_subsets = full_card_subs
                    par_res = detect_parallel_variant(
                        front_img=front_img,
                        front_box=front_box,
                        back_img=back_oriented,
                        back_box=back_box,
                        set_name=set_name,
                        card_number=cnum_str,
                        current_subset="Base",
                        valid_subsets=valid_subsets,
                        ordinary_roots=ordinary_roots,
                        template_catalog=template_catalog,
                        reviewed_by_card=reviewed_by_card,
                        reviewed_parallels=reviewed_parallels,
                        parallel_heavy_mode=parallel_heavy_mode,
                        back_ocr_blob=back_ocr_blob,
                        front_ocr_lines=all_front_ocr_lines,
                        back_ocr_lines=all_back_ocr_lines,
                        print_run_map=print_run_map,
                        detected_serial_denom=effective_stamped_pr,
                        card_attributes=attr_str,
                        cmp_hint_subset=cmp_hint_sub,
                        scan_front_desc=scan_front_desc,
                        front_id_crop_img=scan_front_crop,
                        back_id_crop_img=scan_back_crop,
                        card_size_override=card_size_override,
                        batch_dominant_subset_canon=batch_dom_sub_canon,
                        vis_confirm_thresh=vis_confirm_thresh,
                    )

            chosen_sub = par_res["subset"]
            if par_res["score"] > 0:
                parallel_conf = round(float(par_res["score"]), 4)
            if float(par_res.get("lifted_vis_sim") or 0.0) > confirmed_vis_sim:
                confirmed_vis_sim = float(par_res["lifted_vis_sim"])
            if par_res.get("clear_low_vis_sim"):
                review_reasons = [r for r in review_reasons if r not in ("low_vis_sim", "tier3_reread")]
                if not review_reasons and not outside_scope_filter:
                    force_needs_review = False
            top3_str = par_res["top3_str"]
            if par_res["front_rel"]:
                matched_tmpl_front = par_res["front_rel"]
            if par_res["back_rel"]:
                matched_tmpl_back = par_res["back_rel"]
            ocr_reasons = f"{ocr_reasons}+{par_res['note']}".strip("+")
            is_chosen_root = (
                canonical_subset_key(chosen_sub, set_name) == "BASE"
                or (
                    canon_ins_root_card is not None
                    and canonical_subset_key(chosen_sub, set_name) == canonical_subset_key(canon_ins_root_card, set_name)
                )
            )
            if par_res["is_ambiguous"] and not is_chosen_root:
                is_ambig = True
                force_needs_review = True
                review_reasons.append("parallel_ambiguous")
            elif not par_res["is_ambiguous"] and not outside_scope_filter and (
                is_chosen_root or par_res.get("clear_low_vis_sim") or bool(rescued_subset)
            ):
                if not review_reasons:
                    force_needs_review = False
                is_ambig = False
        else:
            is_confirmed_tier = (tier_tag == "T1_OCR_Lock") or str(tier_tag).startswith("T2_Visual")
            is_chosen_root = (
                canonical_subset_key(chosen_sub, set_name) == "BASE"
                or (
                    canon_ins_root_card is not None
                    and canonical_subset_key(chosen_sub, set_name) == canonical_subset_key(canon_ins_root_card, set_name)
                )
            )
            if is_confirmed_tier and is_chosen_root and not force_needs_review:
                is_ambig = False

    dt_par = time.perf_counter() - t_par_start
    phase_timings["parallel"] = round(dt_par, 3)
    phase_timings["parallel_s"] = round(dt_par, 6)

    # STRICT SEPARATION OF `id_vis_sim` vs `parallel_conf`:
    # `Template_Similarity` ALWAYS equals `id_vis_sim` whenever `id_vis_sim > 0`, and NEVER gets overwritten by 0.72!
    id_vis_sim = round(float(confirmed_vis_sim), 4) if confirmed_vis_sim > 0.0 else 0.0
    if id_vis_sim > 0.0:
        tmpl_sim = id_vis_sim
    elif parallel_conf is not None and parallel_conf > 0.0:
        tmpl_sim = parallel_conf
    else:
        tmpl_sim = 0.0

    # Post-ID Inner-Artwork Orientation Guard (`0°/90°/180°/270°`, >= +0.05 margin even when sim < 0.76)
    if _auto_rotate_front_cw == 0 and set_name and cnum_str and cnum_str != "0":
        post_ref_p = _find_exact_front_reference_path(set_name, chosen_sub, cnum_str, template_catalog, reviewed_by_card)
        if post_ref_p is not None and post_ref_p.is_file():
            try:
                post_art = align_front_orientation_by_inner_artwork(
                    front_img,
                    post_ref_p,
                    front_box_px=front_box,
                    holder_type=holder_type,
                    min_margin_over_0=0.05,
                )
                if post_art["should_rotate"]:
                    _apply_front_cw_rotation(int(post_art["best_cw"]) % 360)
                    ocr_reasons = f"{ocr_reasons}+{post_art['reason']}".strip("+")
            except Exception:
                pass

    is_confirmed_tier_final = (tier_tag == "T1_OCR_Lock") or str(tier_tag).startswith("T2_Visual")
    is_final_base_or_ord = (
        canonical_subset_key(chosen_sub, set_name) == "BASE"
        or (
            chosen_sub in (ordinary_roots or set())
            and not _is_mandatory_visual_confirm_variation(chosen_sub, attr_str)
        )
    )
    # Mandatory Review Gate on Unverified Parallels & Mandatory Visual-Confirm Variations:
    # A non-Base parallel (or mandatory variation) may ONLY bypass Guided Review when verified against
    # an on-disk TCDB reference image of *that exact parallel* at `sim >= 0.84` OR uniquely locked
    # by a single `Print_Run` serial stamp!
    par_verified_exact_or_sn = False
    if not is_final_base_or_ord:
        if isinstance(par_res, dict) and bool(par_res.get("verified_parallel_lock")):
            par_verified_exact_or_sn = True
        elif eff_locked_sub and canonical_subset_key(chosen_sub, set_name) == canonical_subset_key(eff_locked_sub, set_name):
            par_verified_exact_or_sn = True
        elif rescued_subset and canonical_subset_key(chosen_sub, set_name) == canonical_subset_key(rescued_subset, set_name) and id_vis_sim >= 0.84:
            par_verified_exact_or_sn = True

    is_confirmed_parallel_hit = bool(
        not is_final_base_or_ord
        and par_verified_exact_or_sn
        and not is_ambig
        and not outside_scope_filter
        and id_vis_sim >= vis_confirm_thresh
    )
    if tier_tag == "T1_OCR_Lock":
        if 0.0 < id_vis_sim < t1_low_vis_flag:
            force_needs_review = True
            if "low_vis_sim" not in review_reasons:
                review_reasons.append("low_vis_sim")
            if "T1_LowVisWarn" not in ocr_reasons:
                ocr_reasons = f"{ocr_reasons}+T1_LowVisWarn({id_vis_sim:.2f})"
        elif (is_final_base_or_ord or is_confirmed_parallel_hit) and not is_ambig and not outside_scope_filter:
            force_needs_review = False
    elif is_confirmed_tier_final and (is_final_base_or_ord or is_confirmed_parallel_hit) and not is_ambig and not outside_scope_filter:
        if id_vis_sim >= vis_confirm_thresh:
            force_needs_review = False

    if not is_final_base_or_ord and not par_verified_exact_or_sn:
        force_needs_review = True
        if "parallel_verify_required" not in review_reasons:
            review_reasons.append("parallel_verify_required")

    # Never leave a stale `low_vis_sim` flag if final `id_vis_sim` >= confirm threshold
    if id_vis_sim >= min(t1_low_vis_flag, vis_confirm_thresh) and "low_vis_sim" in review_reasons:
        review_reasons = [r for r in review_reasons if r != "low_vis_sim"]

    if is_ambig and "parallel_ambiguous" not in review_reasons and "unconfirmed" not in review_reasons:
        review_reasons.append("parallel_ambiguous")
    if cnum_str == "0" or player_name == "Unknown Player":
        review_reasons.append("missing_identity")

    # Final sanitize of `top3_str` / `Parallel_Candidates` so zero telemetry ever leaks out of pipeline!
    from Core.parallel_inference import format_clean_top3_candidates as _fmt_clean_t3, sanitize_parallel_candidates as _san_par_cands

    clean_par_cands, moved_diag_tokens = _san_par_cands(top3_str, valid_subsets=valid_subsets, set_name=set_name)
    if not clean_par_cands and chosen_sub:
        clean_par_cands, _ = _san_par_cands([chosen_sub], valid_subsets=valid_subsets, set_name=set_name)
    if moved_diag_tokens:
        for dt_m in moved_diag_tokens:
            if dt_m and dt_m not in ocr_reasons:
                ocr_reasons = f"{ocr_reasons}+{dt_m}".strip("+")
    # Rebuild clean `top3_str` keeping scores when available, strictly over valid checklist subsets
    parsed_sc_map: dict[str, float] = {}
    for seg_t in str(top3_str or "").replace("||", "|").split("|"):
        m_t = re.match(r"^\s*([^\(\[]+?)\s*\(\s*([0-9]*\.?[0-9]+)", seg_t.strip())
        if m_t:
            c_ok, _ = _san_par_cands([m_t.group(1).strip()], valid_subsets=valid_subsets, set_name=set_name)
            if c_ok:
                parsed_sc_map.setdefault(c_ok[0], float(m_t.group(2)))
    top3_str = _fmt_clean_t3(
        [(sub_n, parsed_sc_map.get(sub_n, float(tmpl_sim or 0.0))) for sub_n in clean_par_cands],
        valid_subsets=valid_subsets,
        set_name=set_name,
        max_items=3,
    )
    parallel_candidates_str = " | ".join(clean_par_cands)

    needs_review = bool(
        force_needs_review
        or outside_scope_filter
        or is_ambig
        or cnum_str == "0"
        or player_name == "Unknown Player"
    )
    if needs_review and not review_reasons:
        review_reasons.append("needs_verification")
    review_reason_str = ",".join(dict.fromkeys(review_reasons)) if needs_review else ""

    dt_total = time.perf_counter() - t_id_start
    phase_timings["total"] = round(dt_total, 3)
    phase_timings["id_total_s"] = round(dt_total, 6)
    phase_timings["total_s"] = round(dt_total, 6)

    # Annotate physical card format (Mini vs Std) in OCR_Signals
    fmt_tag = f"Fmt({card_geom['format_label']})"
    if fmt_tag not in ocr_reasons:
        ocr_reasons = f"{ocr_reasons}+{fmt_tag}".strip("+")

    # Auto-harvest CMP code mapping from confirmed scans AND local Reference_Library / Scanner_Prototypes backs!
    if not needs_review and set_name and chosen_sub:
        if detected_cmp_code:
            _record_learned_cmp_code(
                detected_cmp_code,
                set_name,
                chosen_sub,
                confidence=0.92,
                source="confirmed_scan",
            )
        elif origin_back_abs:
            try:
                from Core.cmp_indexer import auto_harvest_cmp_from_back_path

                harvested_cmp = auto_harvest_cmp_from_back_path(
                    origin_back_abs,
                    set_name=set_name,
                    subset_name=chosen_sub,
                    ocr_fn=_run_rapidocr_lines,
                    source="reference_back_auto",
                )
                if harvested_cmp:
                    detected_cmp_code = harvested_cmp
            except Exception:
                pass

    # Store high-confidence ID'd cards in `batch_visual_memory` (`Batch_Confirmed`), including DINOv2
    # descriptors and set/subset counts regardless of whether first match came from Disk_RefFallback,
    # Reference_Library, or Reviewed_Collection!
    if batch_visual_memory is not None and not needs_review and cnum_str != "0" and player_name != "Unknown Player":
        mem_key = (canonical_set_key(set_name), canonical_subset_key(chosen_sub, set_name), norm(cnum_str))
        existing_mem = batch_visual_memory.get(mem_key)
        if isinstance(existing_mem, dict):
            existing_mem["confirmed_count"] = int(existing_mem.get("confirmed_count", 1) or 1) + 1
            if existing_mem.get("front_desc") is None and isinstance(scan_front_desc, dict):
                existing_mem["front_desc"] = scan_front_desc
            if existing_mem.get("back_desc") is None and isinstance(scan_back_desc, dict):
                existing_mem["back_desc"] = scan_back_desc
        else:
            batch_visual_memory[mem_key] = {
                "set_name": set_name,
                "subset": chosen_sub,
                "confirmed_count": 1,
                "origin_source": origin_source or tier_tag,
                "front_vec": _compute_visual_feature_vector(front_img, front_box, pre_cropped_rgb=scan_front_crop),
                "back_vec": _compute_visual_feature_vector(back_oriented, back_box, pre_cropped_rgb=scan_back_crop),
                "front_rgb": cv2.resize(scan_front_crop, (256, 356), interpolation=cv2.INTER_AREA),
                "back_rgb": cv2.resize(scan_back_crop, (256, 356), interpolation=cv2.INTER_AREA),
                "front_desc": scan_front_desc if isinstance(scan_front_desc, dict) else None,
                "back_desc": scan_back_desc if isinstance(scan_back_desc, dict) else None,
                "front_rel": matched_tmpl_front,
                "back_rel": matched_tmpl_back,
            }

    # Compute best Subject_Vec similarity when prototype library is available & apply P3 Unknown Abstinence Gate
    best_subj_sim = float(id_vis_sim)
    try:
        from Core.prototype_composites import extract_card_dual_vectors as _ext_dual_id, get_prototype_library as _get_plib_id

        _plib_id = _get_plib_id()
        if _plib_id is not None and set_name and cnum_str and cnum_str != "0":
            _pc_cands = _plib_id.get_proto_cards_for_card_number(set_name, cnum_str)
            if _pc_cands:
                _s_dual = _ext_dual_id(cv2.cvtColor(scan_front_crop, cv2.COLOR_RGB2BGR), clean_reference=False)
                for _pc_c in _pc_cands:
                    _cs = float(np.dot(_s_dual["subject_vec"], _pc_c["subject_vec"]))
                    if _cs > best_subj_sim:
                        best_subj_sim = _cs
    except Exception:
        pass

    final_payload = {
        "Set": set_name,
        "Card_Number": cnum_str,
        "Player": player_name,
        "Team": team_name,
        "Attributes": attr_str,
        "Subset": chosen_sub,
        "Subset_Parallel": chosen_sub,
        "Unknown_Card": False,
        "best_subject_sim": round(best_subj_sim, 4),
        "has_exact_cmp_anchor": bool(detected_cmp_code and learned_cmp_entry),
        "valid_subsets": valid_subsets,
        "OCR_Confidence": ocr_score,
        "OCR_Signals": ocr_reasons,
        "Identification_Signals": ocr_reasons,
        "Template_Similarity": tmpl_sim,
        "id_vis_sim": id_vis_sim,
        "parallel_conf": parallel_conf,
        "outside_scope_filter": outside_scope_filter,
        "detected_sport": detected_sport,
        "detected_cmp_code": detected_cmp_code,
        "t5_skip_reason": t5_skip_reason,
        "Top_3_Template_Candidates": top3_str,
        "Parallel_Candidates": parallel_candidates_str,
        "parallel_candidates": clean_par_cands,
        "Matched_Template_Front": matched_tmpl_front,
        "Matched_Template_Back": matched_tmpl_back,
        "Needs_Review": needs_review,
        "Review_Reason": review_reason_str,
        "Tier_Tag": tier_tag,
        "Phase_Timings": phase_timings,
        "front_patch_tokens": scan_front_desc.get("patch_tokens") if isinstance(scan_front_desc, dict) else None,
        "auto_flip_front_180": _auto_flip_front_180,
        "auto_flip_back_180": _auto_flip_back_180,
        "auto_rotate_front_cw": _auto_rotate_front_cw,
        "auto_rotate_back_cw": _auto_rotate_back_cw,
    }

    if not is_prior_confirmed and tier_tag != "T5_CardSightAI":
        raw_toks_all = (
            list(ocr_bundle.get("full_lines") or [])
            + list(ocr_bundle.get("header_norm") or [])
            + list(ocr_bundle.get("ricoh_0deg") or [])
        )
        final_payload = evaluate_unknown_abstinence(
            final_payload,
            raw_ocr_tokens=raw_toks_all,
        )
    return final_payload


def _format_rel_template_ref(img_path: Optional[Path], templates_dir: Path, reviewed_dir: Path) -> str:
    if img_path is None:
        return ""
    p = Path(img_path)
    try:
        rel_t = p.relative_to(templates_dir)
        return rel_t.as_posix()
    except Exception:
        pass
    try:
        rel_r = p.relative_to(reviewed_dir)
        return f"_cards/{rel_r.as_posix()}"
    except Exception:
        return str(p)


# ==============================================================================
# TRUNCATED `[Subset]` + `TCDB<cid>` TOLERANT SET LIBRARY REFERENCE INDEX
# Disk filenames cap the sanitized `[Subset]` at 42 chars (e.g.
# `[1991_Topps_Baseball_35th_Anniversary_(Seri]`), while Master_Checklist.csv carries the full
# `1991 Topps Baseball 35th Anniversary (Series One)`. Every `_F`/`_B` reference is indexed by BOTH
# exact `TCDB<cid>` and `(canonical_set_key, norm(card_number))` so Tier-2 verification and the
# DINOv2 scoped gallery never return `sim=0.000` / `Vis N/A` for `#T91-17`, `#91B2-9`, ...
# ==============================================================================
_REF_TOL_LOCK = threading.RLock()
_REF_TCDB_INDEX: dict[str, dict] = {}
_REF_SETCARD_INDEX: dict[tuple[str, str], list[dict]] = defaultdict(list)
_REF_SCANNED_DIRS: dict[str, int] = {}
_REF_SET_DIRS_CACHE: dict[str, tuple[int, dict[str, list[Path]]]] = {}


def _subset_tolerant_eq(cand_sub: Any, target_sub: Any, set_name: str = "", target_canon: Optional[str] = None) -> bool:
    """Exact canonical subset equality OR truncated-filename prefix match (`Core.scope_filters`)."""
    t_canon = target_canon or canonical_subset_key(target_sub or "Base", set_name)
    if canonical_subset_key(cand_sub or "Base", set_name) == t_canon:
        return True
    try:
        from Core.scope_filters import subset_matches_truncated_prefix

        return bool(subset_matches_truncated_prefix(cand_sub, target_sub, set_name))
    except Exception:
        return False


def register_reference_card_record(
    s_key: str,
    sub_raw: str,
    n_cnum: str,
    cid: str = "",
    front_path: str = "",
    back_path: str = "",
) -> None:
    """Registers one Set Library reference card in the TCDB-cid + (set, card #) tolerant indexes."""
    if not front_path and not back_path:
        return
    cid_s = str(cid or "").strip()
    if cid_s.upper().startswith("TCDB"):
        cid_s = cid_s[4:]
    rec = {
        "s_key": str(s_key or ""),
        "subset": str(sub_raw or "Base"),
        "n_cnum": str(n_cnum or ""),
        "cid": cid_s,
        "front_path": str(front_path or ""),
        "back_path": str(back_path or ""),
    }
    with _REF_TOL_LOCK:
        if cid_s:
            merged = dict(_REF_TCDB_INDEX.get(cid_s) or {})
            merged.update({k: v for k, v in rec.items() if v})
            _REF_TCDB_INDEX[cid_s] = merged
        if rec["s_key"] and rec["n_cnum"]:
            bucket = _REF_SETCARD_INDEX[(rec["s_key"], rec["n_cnum"])]
            for ex in bucket:
                same_cid = bool(cid_s) and ex.get("cid") == cid_s
                same_path = bool(rec["front_path"]) and ex.get("front_path") == rec["front_path"]
                if same_cid or same_path:
                    ex.update({k: v for k, v in rec.items() if v})
                    return
            bucket.append(rec)


def clear_reference_tolerant_index() -> None:
    with _REF_TOL_LOCK:
        _REF_TCDB_INDEX.clear()
        _REF_SETCARD_INDEX.clear()
        _REF_SCANNED_DIRS.clear()


def _scan_reference_dir_into_tolerant_index(set_dir: Path) -> None:
    """mtime_ns-cached filename-only scan of one Reference_Library set folder + 1-level [Subset] subfolders (0 image decodes)."""
    try:
        mt = int(set_dir.stat().st_mtime_ns)
        sub_dirs_to_scan: list[tuple[Optional[str], Path]] = [(None, set_dir)]
        for child_p in set_dir.iterdir():
            if child_p.is_dir() and not child_p.name.startswith("."):
                sub_lbl = child_p.name.strip().strip("[]").replace("_", " ").strip()
                sub_dirs_to_scan.append((sub_lbl or None, child_p))
                try:
                    mt ^= int(child_p.stat().st_mtime_ns)
                except Exception:
                    pass
    except Exception:
        return
    key = str(set_dir).lower()
    with _REF_TOL_LOCK:
        if _REF_SCANNED_DIRS.get(key) == mt:
            return
    pairs: dict[tuple[str, str, str, str], dict] = {}
    default_s_key = canonical_set_key(set_dir.name.replace("_", " "))
    try:
        for folder_subset, scan_d in sub_dirs_to_scan:
            for img_p in scan_d.iterdir():
                if not img_p.is_file() or img_p.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                    continue
                parsed = parse_unified_card_filename(img_p.name)
                if parsed and parsed.get("side") in ("F", "B"):
                    s_key_p = canonical_set_key(parsed["set"] or set_dir.name.replace("_", " "))
                    sub_p = str(parsed.get("subset") or "").strip()
                    if (not sub_p or sub_p.upper() == "BASE") and folder_subset:
                        sub_p = folder_subset
                    sub_p = sub_p or "Base"
                    pk = (s_key_p, sub_p, norm(parsed["card_number"]), str(parsed.get("id_tag") or folder_subset or ""))
                    ent = pairs.setdefault(pk, {"cid": parsed.get("cid") or ""})
                    ent["front_path" if parsed["side"] == "F" else "back_path"] = str(img_p)
                elif folder_subset:
                    # Also support simple `#<num>_F.jpg` / `<num>_F.jpg` or semi-bracketed filenames inside `<Set>/<Subset>/`
                    m_cnum_dir = re.search(r"#([A-Za-z0-9\-]+)", img_p.stem)
                    m_side_dir = re.search(r"[_\-\s]([FBfb])$", img_p.stem)
                    if m_cnum_dir and m_side_dir:
                        n_c_fb = norm(m_cnum_dir.group(1))
                        side_fb = m_side_dir.group(1).upper()
                        if n_c_fb:
                            pk = (default_s_key, folder_subset, n_c_fb, folder_subset)
                            ent = pairs.setdefault(pk, {"cid": ""})
                            ent["front_path" if side_fb == "F" else "back_path"] = str(img_p)
                    else:
                        m_fb = re.search(r"(?:^|[_\-\s#])#?([A-Za-z0-9\-]+)[_\-\s]+([FBfb])$", img_p.stem)
                        if m_fb:
                            n_c_fb = norm(m_fb.group(1))
                            side_fb = m_fb.group(2).upper()
                            if n_c_fb:
                                pk = (default_s_key, folder_subset, n_c_fb, folder_subset)
                                ent = pairs.setdefault(pk, {"cid": ""})
                                ent["front_path" if side_fb == "F" else "back_path"] = str(img_p)
                else:
                    # Support legacy/semi-bracketed filenames in `<Set>/` such as
                    # `2025_Topps_Chrome_[Chrome_Refractor]_#720_Player_F.jpg` or `2026_Topps_Base_#42_Player_F.jpg`
                    m_side_l = re.search(r"[_\-\s]([FBfb])$", img_p.stem)
                    m_cnum_l = re.search(r"_#([A-Za-z0-9\-]+)(?:_|$)", img_p.stem)
                    if m_side_l and m_cnum_l:
                        side_l = m_side_l.group(1).upper()
                        n_c_l = norm(m_cnum_l.group(1))
                        prefix_before_cnum = img_p.stem[: m_cnum_l.start()]
                        m_br_sub = re.search(r"\[([^\]]+)\]\s*$", prefix_before_cnum)
                        if m_br_sub:
                            sub_l = m_br_sub.group(1).replace("_", " ").strip() or "Base"
                        elif prefix_before_cnum.upper().endswith("_BASE") or prefix_before_cnum.upper() == "BASE":
                            sub_l = "Base"
                        else:
                            sub_l = "Base"
                        if n_c_l:
                            pk = (default_s_key, sub_l, n_c_l, sub_l)
                            ent = pairs.setdefault(pk, {"cid": ""})
                            ent["front_path" if side_l == "F" else "back_path"] = str(img_p)
    except Exception:
        return
    for (s_k, sub_r, n_c, _idt), ent in pairs.items():
        register_reference_card_record(
            s_k, sub_r, n_c, ent.get("cid", ""), ent.get("front_path", ""), ent.get("back_path", "")
        )
    with _REF_TOL_LOCK:
        _REF_SCANNED_DIRS[key] = mt


def collect_reference_variants_for_card(
    set_name: str,
    card_number: str,
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    templates_dir: Optional[Path] = None,
    allow_disk_scan: bool = True,
) -> list[dict]:
    """
    Collects ALL reference images matching `(Set, Card_Number)` across all `[Subset]` parallel
    folders/filenames on disk, `template_catalog`, and `reviewed_by_card`.
    """
    s_key = canonical_set_key(set_name)
    n_cnum = norm(str(card_number or "").lstrip("#"))
    raw_cnum = str(card_number or "").strip().lstrip("#")
    if not s_key or not n_cnum or n_cnum == "0":
        return []

    if allow_disk_scan:
        for sd in _iter_reference_set_dirs(set_name, templates_dir):
            _scan_reference_dir_into_tolerant_index(sd)

    out: list[dict] = []
    seen_fp: set[str] = set()

    def _add_ref(sub_s: str, fp_s: str, bp_s: str = "", cid_s: str = "") -> None:
        fp_clean = str(fp_s or "").strip()
        if not fp_clean or fp_clean in seen_fp:
            return
        seen_fp.add(fp_clean)
        out.append({
            "subset": str(sub_s or "Base").strip() or "Base",
            "front_path": fp_clean,
            "back_path": str(bp_s or "").strip(),
            "cid": str(cid_s or ""),
        })

    with _REF_TOL_LOCK:
        disk_items = [dict(x) for x in _REF_SETCARD_INDEX.get((s_key, n_cnum), [])]
    for it in disk_items:
        _add_ref(it.get("subset") or "Base", it.get("front_path") or "", it.get("back_path") or "", it.get("cid") or "")

    if isinstance(template_catalog, dict):
        for t_sub, t_bkt in (template_catalog.get(s_key) or {}).items():
            if not isinstance(t_bkt, dict):
                continue
            cards_m = t_bkt.get("cards") or {}
            for c_rec in (cards_m.get(n_cnum) or cards_m.get(raw_cnum) or []):
                if isinstance(c_rec, dict) and c_rec.get("front_path"):
                    _add_ref(t_sub, c_rec.get("front_path") or "", c_rec.get("back_path") or "", c_rec.get("cid") or "")

    if isinstance(reviewed_by_card, dict):
        for r_item in (reviewed_by_card.get((s_key, n_cnum)) or []):
            if isinstance(r_item, (list, tuple)) and len(r_item) >= 4 and r_item[3]:
                _add_ref(str(r_item[0] or "Base"), str(r_item[3]), str(r_item[4]) if len(r_item) >= 5 else "")

    return out


def detect_parallel_variant(
    front_img: Image.Image,
    front_box: Optional[tuple[int, int, int, int]] = None,
    back_img: Optional[Image.Image] = None,
    back_box: Optional[tuple[int, int, int, int]] = None,
    *,
    set_name: str,
    card_number: str,
    current_subset: str = "Base",
    valid_subsets: Optional[list[str]] = None,
    ordinary_roots: Optional[set[str]] = None,
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    reviewed_parallels: Optional[dict] = None,
    parallel_heavy_mode: bool = False,
    back_ocr_blob: str = "",
    front_ocr_lines: Optional[list[str]] = None,
    back_ocr_lines: Optional[list[str]] = None,
    print_run_map: Optional[dict] = None,
    detected_serial_denom: Optional[str] = None,
    card_attributes: str = "",
    cmp_hint_subset: str = "",
    scan_front_desc: Optional[dict] = None,
    front_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    back_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    holder_type: str = "auto",
    card_size_override: str = "auto",
    batch_dominant_subset_canon: str = "",
    rescued_subset: str = "",
    rescued_sim: float = 0.0,
    base_vis_sim: float = 0.0,
    vis_confirm_thresh: float = 0.75,
    templates_dir: Optional[Path] = None,
    disk_parallel_refs: Optional[list[dict]] = None,
    scan_front_for_stamp: bool = False,
    allow_neural: bool = True,
    parallel_heavy_stack: Optional[bool] = None,
    source_hint: str = "",
    team_name: str = "",
    excluded_identities: Any = None,
) -> dict:
    """
    Upgraded Stage-1 & Toploader-aware parallel variant detector:
      1. Inner Card-Edge Isolation First: strips clear plastic toploader (`TL`) / penny-sleeve (`PS`)
         glare margins to isolate the physical card quad and its outer 3%-9% border ring.
      2. Serial-Number Print-Run Narrowing: checks front/back OCR tokens for stamped serials
         (`2026|2025|999|800|799|...|1`) and narrows candidates to matching `Print_Run` parallels.
      3. Direct Set Library Parallel Image Comparison: scores inner-border LAB/HSV histogram + DINOv2/whole
         similarity directly against ALL available `[Subset]` parallel reference images on disk; if a
         parallel ref beats `[Base]` by `>= 0.03` (and lifts `vis_sim >= vis_confirm_thresh`), selects
         that parallel and marks `clear_low_vis_sim=True`.
      4. Preserves non-Base visual-rescue hits (`[Chrome Refractor]`, `[Pink]`, `[Crackle]`, etc.) so
         they are NEVER overwritten back to `[Base]` when inconclusive.
    """
    template_catalog = template_catalog if isinstance(template_catalog, dict) else {}
    reviewed_by_card = reviewed_by_card if isinstance(reviewed_by_card, dict) else {}
    reviewed_parallels = reviewed_parallels if isinstance(reviewed_parallels, dict) else {}
    ordinary_roots = set(ordinary_roots) if ordinary_roots else {"Base"}
    valid_subs_list = list(valid_subsets or [current_subset or "Base"])
    if excluded_identities:
        from Core.catalog_mmap import is_identity_excluded

        filtered_valid = [
            s_v
            for s_v in valid_subs_list
            if not is_identity_excluded(
                {"Set": set_name, "Subset_Parallel": s_v, "Card_Number": card_number},
                excluded_identities,
                match_subset=True,
            )
        ]
        if filtered_valid:
            valid_subs_list = filtered_valid

    if front_box is None:
        front_box = (0, 0, front_img.width, front_img.height)
    if back_box is None and back_img is not None:
        back_box = (0, 0, back_img.width, back_img.height)

    raw_front_crop = (
        _coerce_id_crop_rgb(front_id_crop_img)
        if front_id_crop_img is not None
        else _crop_inner_card_for_id(front_img, card_box=front_box)
    )
    raw_back_crop = None
    if back_id_crop_img is not None:
        raw_back_crop = _coerce_id_crop_rgb(back_id_crop_img)
    elif back_img is not None:
        raw_back_crop = _crop_inner_card_for_id(back_img, card_box=back_box)

    eff_parallel_heavy = bool(parallel_heavy_mode or parallel_heavy_stack)
    # 1. Aspect-Constrained Inner Card-Edge Isolation First (strip outer PVC toploader / penny-sleeve margin)
    from Core.neural_vision import strip_holder_glare_to_inner_card
    from Core.parallel_inference import (
        evaluate_base_delta_gate,
        format_clean_top3_candidates,
        locate_inner_card_in_toploader,
        sanitize_parallel_candidates,
    )

    tl_loc_front = locate_inner_card_in_toploader(raw_front_crop, holder_type=holder_type, source_hint=source_hint)
    if tl_loc_front["is_toploader"]:
        inner_front_crop = tl_loc_front["inner_crop_rgb"]
        f_holder_stripped = True
    else:
        inner_front_crop, f_holder_stripped = strip_holder_glare_to_inner_card(raw_front_crop, holder_hint=holder_type)
    inner_back_crop = raw_back_crop
    if raw_back_crop is not None:
        tl_loc_back = locate_inner_card_in_toploader(raw_back_crop, holder_type=holder_type, source_hint=source_hint)
        if tl_loc_back["is_toploader"]:
            inner_back_crop = tl_loc_back["inner_crop_rgb"]
        else:
            inner_back_crop, _ = strip_holder_glare_to_inner_card(raw_back_crop, holder_hint=holder_type)

    # Recompute neural descriptor on holder-stripped inner crop if a clear plastic margin was stripped!
    eff_front_desc = scan_front_desc if allow_neural else None
    if allow_neural and f_holder_stripped and is_neural_embeddings_enabled():
        try:
            eng_p = get_neural_embedding_engine(load_now=True)
            if eng_p is not None and eng_p.is_ready:
                eff_front_desc = eng_p.extract_descriptor(inner_front_crop, include_color_foil=True, include_patch_tokens=False)
        except Exception:
            pass

    # 2. Serial-Number Print-Run Narrowing
    eff_sn = format_print_run(detected_serial_denom or "")
    if not eff_sn and (back_ocr_lines or front_ocr_lines or scan_front_for_stamp):
        eff_sn = format_print_run(
            extract_stamped_serial_print_run(
                front_img,
                list(back_ocr_lines or []),
                front_ocr_lines=list(front_ocr_lines or []),
                scan_front_for_stamp=scan_front_for_stamp,
            )
            or ""
        )

    narrowed_subs = valid_subs_list
    if eff_sn:
        narrowed_subs = _narrow_parallels_by_serial_print_run(
            set_name, card_number, valid_subs_list, eff_sn, print_run_map=print_run_map
        )
        if len(narrowed_subs) == 1:
            only_sn_sub = narrowed_subs[0]
            sn_rel_f, sn_rel_b = "", ""
            sn_hit_ref = resolve_reference_card_tolerant(
                set_name, only_sn_sub, card_number, template_catalog=template_catalog, templates_dir=templates_dir
            )
            if isinstance(sn_hit_ref, dict) and sn_hit_ref.get("match") in ("Exact", "SubsetPrefix"):
                if sn_hit_ref.get("front_path"):
                    sn_rel_f = _format_rel_template_ref(Path(sn_hit_ref["front_path"]), templates_dir or REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
                if sn_hit_ref.get("back_path"):
                    sn_rel_b = _format_rel_template_ref(Path(sn_hit_ref["back_path"]), templates_dir or REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR)
            clean_sn_cands, _ = sanitize_parallel_candidates([only_sn_sub], valid_subsets=valid_subs_list, set_name=set_name)
            sn_verified = not _is_mandatory_visual_confirm_variation(only_sn_sub, card_attributes)
            return {
                "subset": only_sn_sub,
                "score": 0.92,
                "exact_parallel_ref_sim": None,
                "verified_parallel_lock": sn_verified,
                "lifted_vis_sim": max(float(base_vis_sim or 0.0), 0.86),
                "clear_low_vis_sim": sn_verified,
                "detected_serial_denom": eff_sn,
                "self_corrected": (canonical_subset_key(only_sn_sub, set_name) != canonical_subset_key(current_subset, set_name)),
                "is_ambiguous": False,
                "top3_str": format_clean_top3_candidates([(only_sn_sub, 0.92)], valid_subsets=valid_subs_list, set_name=set_name),
                "Parallel_Candidates": " | ".join(clean_sn_cands),
                "parallel_candidates": clean_sn_cands,
                "Identification_Signals": f"SerialPrintRunLock({only_sn_sub}:#/{eff_sn})",
                "front_rel": sn_rel_f,
                "back_rel": sn_rel_b,
                "note": f"SerialPrintRunLock({only_sn_sub}:#/{eff_sn})",
            }

    # 3. Direct Set Library Parallel Image Comparison across ALL reference variants on disk
    all_disk_refs = (
        list(disk_parallel_refs)
        if disk_parallel_refs is not None
        else collect_reference_variants_for_card(
            set_name,
            card_number,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            templates_dir=templates_dir,
            allow_disk_scan=True,
        )
    )

    # Ensure disk parallel refs are hydrated into a local `template_catalog` view so `verify_and_correct_parallel_match` sees them too
    s_key = canonical_set_key(set_name)
    n_cnum = norm(str(card_number or "").lstrip("#"))
    merged_cat = template_catalog
    if all_disk_refs:
        merged_cat = dict(template_catalog)
        set_bkt_copy = dict(merged_cat.get(s_key) or {})
        for d_ref in all_disk_refs:
            raw_d_sub = str(d_ref.get("subset") or "Base").strip()
            mapped_sub = raw_d_sub
            for vs_cand in narrowed_subs:
                if _subset_tolerant_eq(raw_d_sub, vs_cand, set_name):
                    mapped_sub = vs_cand
                    break
            d_ref["mapped_subset"] = mapped_sub
            if not eff_sn and all(canonical_subset_key(mapped_sub, set_name) != canonical_subset_key(x, set_name) for x in narrowed_subs):
                narrowed_subs.append(mapped_sub)
            sub_bkt = dict(set_bkt_copy.get(mapped_sub) or {"front_vecs": [], "back_vecs": [], "cards": {}})
            cards_copy = dict(sub_bkt.get("cards") or {})
            cur_c_list = list(cards_copy.get(n_cnum) or [])
            fp_d = str(d_ref.get("front_path") or "")
            if fp_d and not any(x.get("front_path") == fp_d for x in cur_c_list if isinstance(x, dict)):
                cur_c_list.append({"front_path": fp_d, "back_path": str(d_ref.get("back_path") or ""), "cid": str(d_ref.get("cid") or "")})
                cards_copy[n_cnum] = cur_c_list
                sub_bkt["cards"] = cards_copy
                set_bkt_copy[mapped_sub] = sub_bkt
        merged_cat[s_key] = set_bkt_copy

    # Calibrate holder-stripped inner crop against Base / family-root interior & run Phase 3A (4-Gate Base Exclusion) + Phase 3B (Composite Parallel Matcher)
    from Core.catalog_mmap import resolve_design_family_root
    from Core.prototype_composites import get_prototype_library

    fam_root_det, _, _ = resolve_design_family_root(current_subset or (narrowed_subs[0] if narrowed_subs else "Base"))
    fam_canon_det = canonical_subset_key(fam_root_det, set_name)
    proto_lib_det = get_prototype_library()

    cal_inner_front = inner_front_crop
    phase3a_res: Optional[dict[str, Any]] = None
    has_ag_back_cands = any(
        _is_ag_back_subset(s_c) or _is_brooklyn_back_subset(s_c) or _is_no_number_subset(s_c)
        for s_c in narrowed_subs
    )
    has_root_in_narrowed = any(
        canonical_subset_key(s_c, set_name) in ("BASE", fam_canon_det) for s_c in narrowed_subs
    )
    base_disk_hit = next(
        (
            r
            for r in (all_disk_refs or [])
            if canonical_subset_key(r.get("mapped_subset") or r.get("subset") or "Base", set_name) in ("BASE", fam_canon_det)
            and r.get("front_path")
            and Path(str(r["front_path"])).exists()
        ),
        None,
    )

    b_inner_cal = None
    b_back_rgb_cal = None
    if base_disk_hit is not None:
        try:
            b_rgb_cal = _get_cached_cand_ref_rgb(str(base_disk_hit["front_path"]))
            if b_rgb_cal is not None:
                b_inner_cal, _ = strip_holder_glare_to_inner_card(b_rgb_raw := b_rgb_cal)
            if base_disk_hit.get("back_path") and Path(str(base_disk_hit["back_path"])).exists():
                b_back_raw = _get_cached_cand_ref_rgb(str(base_disk_hit["back_path"]))
                if b_back_raw is not None:
                    b_back_rgb_cal, _ = strip_holder_glare_to_inner_card(b_back_raw)
        except Exception:
            b_inner_cal = None

    if b_inner_cal is not None or (proto_lib_det is not None and proto_lib_det.get_proto_card(set_name, fam_root_det, card_number) is not None):
        phase3a_res = evaluate_phase3a_base_exclusion(
            inner_front_crop,
            b_inner_cal,
            scan_back_crop_rgb=inner_back_crop,
            base_ref_back_rgb=b_back_rgb_cal,
            set_name=set_name,
            design_family_root=fam_root_det,
            card_number=card_number,
            stamped_serial=eff_sn,
            back_ocr_blob=back_ocr_blob,
            back_ocr_lines=list(back_ocr_lines or []),
            proto_library=proto_lib_det,
        )
        if (
            phase3a_res.get("lock_base")
            and has_root_in_narrowed
            and not eff_sn
            and not has_ag_back_cands
            and not rescued_subset
        ):
            base_sub_out = next(
                (s_c for s_c in narrowed_subs if canonical_subset_key(s_c, set_name) in ("BASE", fam_canon_det)),
                fam_root_det or "Base",
            )
            b_whole_s = (
                _compute_single_side_whole_image_similarity(inner_front_crop, b_inner_cal)
                if b_inner_cal is not None
                else float(phase3a_res.get("subject_sim") or 0.86)
            )
            t_dir_b = templates_dir or REFERENCE_TEMPLATES_DIR
            f_rel_b = (
                _format_rel_template_ref(Path(str(base_disk_hit["front_path"])), t_dir_b, REVIEWED_CARDS_DIR)
                if base_disk_hit and base_disk_hit.get("front_path")
                else ""
            )
            b_rel_b = (
                _format_rel_template_ref(Path(str(base_disk_hit["back_path"])), t_dir_b, REVIEWED_CARDS_DIR)
                if base_disk_hit and base_disk_hit.get("back_path")
                else ""
            )
            return {
                "subset": base_sub_out,
                "score": round(float(b_whole_s), 4),
                "exact_parallel_ref_sim": round(float(b_whole_s), 4),
                "verified_parallel_lock": True,
                "lifted_vis_sim": round(max(float(base_vis_sim or 0.0), float(b_whole_s)), 4),
                "clear_low_vis_sim": b_whole_s >= min(0.75, float(vis_confirm_thresh)),
                "detected_serial_denom": None,
                "self_corrected": (canonical_subset_key(current_subset, set_name) != canonical_subset_key(base_sub_out, set_name)),
                "is_ambiguous": False,
                "top3_str": format_clean_top3_candidates([(base_sub_out, b_whole_s)], valid_subsets=valid_subs_list, set_name=set_name),
                "Parallel_Candidates": base_sub_out,
                "parallel_candidates": [base_sub_out],
                "Identification_Signals": phase3a_res["reason"],
                "front_rel": f_rel_b,
                "back_rel": b_rel_b,
                "note": phase3a_res["reason"],
            }

        # Phase 3B: Photo Gate passed & >=1 exclusion gate tripped -> sub-1ms Composite Parallel Matcher!
        if phase3a_res.get("photo_gate_passed") and not phase3a_res.get("lock_base") and len(narrowed_subs) > 1:
            p3b = run_phase3b_composite_parallel_matcher(
                phase3a_res["scan_dual"],
                set_name=set_name,
                design_family_root=fam_root_det,
                card_number=card_number,
                team_name=team_name,
                valid_subsets=narrowed_subs,
                stamped_print_run=eff_sn,
                print_run_map=print_run_map,
                disk_parallel_refs=all_disk_refs,
                base_dual=phase3a_res.get("base_dual"),
                phase3a_result=phase3a_res,
                proto_library=proto_lib_det,
            )
            if p3b["winner_subset"] and p3b["score"] >= 0.72 and p3b["margin"] >= 0.025 and p3b["used_proto_finish"]:
                win_3b = p3b["winner_subset"]
                t_dir_3b = templates_dir or REFERENCE_TEMPLATES_DIR
                f_rel_3b = _format_rel_template_ref(Path(p3b["front_path"]), t_dir_3b, REVIEWED_CARDS_DIR) if p3b["front_path"] else ""
                b_rel_3b = _format_rel_template_ref(Path(p3b["back_path"]), t_dir_3b, REVIEWED_CARDS_DIR) if p3b["back_path"] else ""
                top3_3b = format_clean_top3_candidates(
                    [(str(c["subset"]), float(c["score"])) for c in p3b["candidates"][:3]],
                    valid_subsets=narrowed_subs,
                    set_name=set_name,
                )
                clean_3b_cands, _ = sanitize_parallel_candidates(
                    [str(c["subset"]) for c in p3b["candidates"][:3]],
                    valid_subsets=narrowed_subs,
                    set_name=set_name,
                )
                note_3b = f"{phase3a_res['reason']}+{p3b['reason']}"
                exact_3b = bool(p3b["used_direct_ref"] and p3b["score"] >= 0.84)
                return {
                    "subset": win_3b,
                    "score": round(float(p3b["score"]), 4),
                    "exact_parallel_ref_sim": round(float(p3b["score"]), 4) if p3b["used_direct_ref"] else None,
                    "verified_parallel_lock": exact_3b,
                    "lifted_vis_sim": round(max(float(base_vis_sim or 0.0), float(phase3a_res.get("subject_sim") or 0.0)), 4),
                    "clear_low_vis_sim": exact_3b,
                    "detected_serial_denom": eff_sn or None,
                    "self_corrected": (canonical_subset_key(win_3b, set_name) != canonical_subset_key(current_subset, set_name)),
                    "is_ambiguous": False,
                    "top3_str": top3_3b,
                    "Parallel_Candidates": " | ".join(clean_3b_cands),
                    "parallel_candidates": clean_3b_cands,
                    "Identification_Signals": note_3b,
                    "front_rel": f_rel_3b,
                    "back_rel": b_rel_3b,
                    "note": note_3b,
                }

        if b_inner_cal is not None and bool(RUNTIME_CONFIG.get("enable_lab_interior_calibration", True)):
            try:
                from Core.color_calibration import calibrate_scan_to_reference

                cal_inner_front = calibrate_scan_to_reference(inner_front_crop, b_inner_cal, interior_margin=0.15)
            except Exception:
                cal_inner_front = inner_front_crop

    scan_bdr_st = _extract_border_ring_color_stats(cal_inner_front, already_cropped=True, holder_type=holder_type)
    gold_back_sc = _measure_gold_back_score(inner_back_crop) if inner_back_crop is not None else 0.0

    direct_ref_scores: list[dict] = []
    allowed_canons = {canonical_subset_key(s_n_c, set_name) for s_n_c in narrowed_subs}
    if all_disk_refs:
        ref_paths_for_dino = [str(r["front_path"]) for r in all_disk_refs if r.get("front_path") and Path(str(r["front_path"])).exists()]
        if allow_neural and eff_front_desc is not None and ref_paths_for_dino and is_neural_embeddings_enabled():
            try:
                precompute_batch_image_descriptors(ref_paths_for_dino, require_multiregion=True, auto_persist=False)
            except Exception:
                pass

        for d_ref in all_disk_refs:
            fp_d = str(d_ref.get("front_path") or "")
            if not fp_d or not Path(fp_d).exists():
                continue
            m_sub = str(d_ref.get("mapped_subset") or d_ref.get("subset") or "Base")
            m_canon = canonical_subset_key(m_sub, set_name)
            if eff_sn and m_canon not in allowed_canons:
                continue
            if _is_golden_mirror_subset(m_sub) and inner_back_crop is not None and gold_back_sc < 0.18:
                continue
            try:
                ref_rgb_raw = _get_cached_cand_ref_rgb(fp_d)
                if ref_rgb_raw is None:
                    with Image.open(fp_d) as im_r:
                        ref_rgb_raw = np.array(im_r.convert("RGB"))
                ref_inner, _ = strip_holder_glare_to_inner_card(ref_rgb_raw)
                ref_bdr_st = _extract_border_ring_color_stats(ref_inner, already_cropped=True)

                whole_raw = _compute_single_side_whole_image_similarity(inner_front_crop, ref_inner)
                whole_sim, _ = _compute_hybrid_neural_sim(
                    inner_front_crop,
                    whole_raw,
                    ref_path=fp_d,
                    ref_crop_rgb=ref_inner,
                    neural_weight=0.45,
                    scan_desc=eff_front_desc,
                    match_mode="parallel",
                    allow_neural=allow_neural,
                )

                de_r = float(np.linalg.norm(scan_bdr_st["lab_vec"] - ref_bdr_st["lab_vec"]))
                sat_d = abs(scan_bdr_st["mean_s"] - ref_bdr_st["mean_s"]) / 255.0
                de_sim = float(np.clip(1.0 - (de_r / 95.0) - 0.25 * sat_d, 0.0, 1.0))
                hist_cos = float(np.clip(float(np.dot(scan_bdr_st["lab_hist_vec"], ref_bdr_st["lab_hist_vec"])), 0.0, 1.0))
                bdr_lab_sim = 0.50 * de_sim + 0.50 * hist_cos

                combined_direct = round(0.52 * float(whole_sim) + 0.48 * float(bdr_lab_sim), 4)
                direct_ref_scores.append({
                    "subset": m_sub,
                    "sub_canon": m_canon,
                    "is_base": (m_canon == "BASE"),
                    "combined": combined_direct,
                    "whole_sim": round(float(whole_sim), 4),
                    "bdr_sim": round(float(bdr_lab_sim), 4),
                    "front_path": fp_d,
                    "back_path": str(d_ref.get("back_path") or ""),
                })
            except Exception:
                continue

    if direct_ref_scores:
        direct_ref_scores.sort(key=lambda x: x["combined"], reverse=True)
        top_dir = direct_ref_scores[0]
        base_dir = next((x for x in direct_ref_scores if x["is_base"]), None)
        base_comp_score = float(base_dir["combined"]) if base_dir is not None else float(base_vis_sim or 0.0)
        lifted_v = max(float(top_dir["combined"]), float(top_dir["whole_sim"]))
        runner_dir = direct_ref_scores[1] if len(direct_ref_scores) > 1 else None
        dir_margin = (top_dir["combined"] - runner_dir["combined"]) if runner_dir is not None else 0.10

        if (
            not top_dir["is_base"]
            and (top_dir["combined"] - base_comp_score) >= 0.03
            and lifted_v >= min(0.75, float(vis_confirm_thresh))
            and dir_margin >= 0.015
        ):
            t_dir = templates_dir or REFERENCE_TEMPLATES_DIR
            f_rel_d = _format_rel_template_ref(Path(top_dir["front_path"]), t_dir, REVIEWED_CARDS_DIR)
            b_rel_d = (
                _format_rel_template_ref(Path(top_dir["back_path"]), t_dir, REVIEWED_CARDS_DIR)
                if top_dir["back_path"]
                else ""
            )
            top3_d = format_clean_top3_candidates(
                [(str(x["subset"]), float(x["combined"])) for x in direct_ref_scores[:3]],
                valid_subsets=narrowed_subs,
                set_name=set_name,
            )
            clean_dir_cands, _ = sanitize_parallel_candidates(
                [str(x["subset"]) for x in direct_ref_scores[:3]],
                valid_subsets=narrowed_subs,
                set_name=set_name,
            )
            dir_diag = ";".join(
                f"{x['subset']}[Bdr:{x['bdr_sim']:.2f},Vis:{x['whole_sim']:.2f}]"
                for x in direct_ref_scores[:3]
            )
            exact_verified = bool(lifted_v >= 0.84)
            note_dir = f"DirectParallelRef({top_dir['subset']}:{top_dir['combined']:.2f}>Base:{base_comp_score:.2f})+{dir_diag}"
            return {
                "subset": top_dir["subset"],
                "score": round(float(top_dir["combined"]), 4),
                "exact_parallel_ref_sim": round(float(lifted_v), 4),
                "verified_parallel_lock": exact_verified,
                "lifted_vis_sim": round(lifted_v, 4),
                "clear_low_vis_sim": exact_verified,
                "detected_serial_denom": eff_sn or None,
                "self_corrected": (top_dir["sub_canon"] != canonical_subset_key(current_subset, set_name)),
                "is_ambiguous": False,
                "top3_str": top3_d,
                "Parallel_Candidates": " | ".join(clean_dir_cands),
                "parallel_candidates": clean_dir_cands,
                "Identification_Signals": note_dir,
                "front_rel": f_rel_d,
                "back_rel": b_rel_d,
                "note": note_dir,
            }

    # 4. Run full Parallel Visual Validation Tournament on the holder-stripped inner crops
    par_out = verify_and_correct_parallel_match(
        front_img=front_img,
        front_box=front_box,
        back_img=back_img,
        back_box=back_box,
        set_name=set_name,
        card_number=card_number,
        current_subset=rescued_subset if (rescued_subset and canonical_subset_key(rescued_subset, set_name) != "BASE") else current_subset,
        valid_subsets=narrowed_subs,
        ordinary_roots=ordinary_roots,
        template_catalog=merged_cat,
        reviewed_by_card=reviewed_by_card,
        reviewed_parallels=reviewed_parallels,
        parallel_heavy_mode=eff_parallel_heavy,
        parallel_heavy_stack=eff_parallel_heavy,
        back_ocr_blob=back_ocr_blob,
        print_run_map=print_run_map,
        detected_serial_denom=eff_sn or None,
        card_attributes=card_attributes,
        cmp_hint_subset=cmp_hint_subset,
        scan_front_desc=eff_front_desc,
        front_id_crop_img=inner_front_crop,
        back_id_crop_img=inner_back_crop,
        card_size_override=card_size_override,
        batch_dominant_subset_canon=batch_dominant_subset_canon if eff_parallel_heavy else "",
        allow_neural=allow_neural,
        holder_type="raw" if tl_loc_front["is_toploader"] else holder_type,
        source_hint=source_hint,
    )

    out_res = dict(par_out)
    out_res.setdefault("detected_serial_denom", eff_sn or None)
    out_res.setdefault("lifted_vis_sim", 0.0)
    out_res.setdefault("clear_low_vis_sim", False)

    # 5. Preserve non-Base Visual-Rescue hit (`[Chrome Refractor]`, `[Pink]`, `[Crackle]`, etc.):
    # NEVER overwrite it back to `[Base]` when `verify_and_correct_parallel_match` is inconclusive or falls back to Base!
    if rescued_subset and canonical_subset_key(rescued_subset, set_name) != "BASE" and not eff_sn:
        chosen_canon_out = canonical_subset_key(out_res.get("subset") or "Base", set_name)
        if chosen_canon_out == "BASE" or bool(out_res.get("is_ambiguous")):
            res_ref = resolve_reference_card_tolerant(
                set_name, rescued_subset, card_number, template_catalog=merged_cat, templates_dir=templates_dir
            )
            rf_rel = out_res.get("front_rel") or ""
            rb_rel = out_res.get("back_rel") or ""
            if isinstance(res_ref, dict) and res_ref.get("match") in ("Exact", "SubsetPrefix"):
                t_dir = templates_dir or REFERENCE_TEMPLATES_DIR
                if res_ref.get("front_path"):
                    rf_rel = _format_rel_template_ref(Path(res_ref["front_path"]), t_dir, REVIEWED_CARDS_DIR)
                if res_ref.get("back_path"):
                    rb_rel = _format_rel_template_ref(Path(res_ref["back_path"]), t_dir, REVIEWED_CARDS_DIR)
            out_res["subset"] = rescued_subset
            out_res["score"] = round(max(float(rescued_sim or 0.0), float(out_res.get("score") or 0.0)), 4)
            out_res["exact_parallel_ref_sim"] = round(float(rescued_sim or 0.0), 4) if float(rescued_sim or 0.0) > 0 else None
            out_res["verified_parallel_lock"] = bool(float(rescued_sim or 0.0) >= 0.84)
            out_res["lifted_vis_sim"] = round(max(float(rescued_sim or 0.0), float(base_vis_sim or 0.0)), 4)
            out_res["clear_low_vis_sim"] = bool(float(rescued_sim or 0.0) >= 0.84)
            out_res["is_ambiguous"] = False
            out_res["front_rel"] = rf_rel
            out_res["back_rel"] = rb_rel
            out_res["top3_str"] = format_clean_top3_candidates(
                [(rescued_subset, float(out_res["score"]))],
                valid_subsets=valid_subs_list + [rescued_subset],
                set_name=set_name,
            )
            out_res["Parallel_Candidates"] = rescued_subset
            out_res["parallel_candidates"] = [rescued_subset]
            out_res["note"] = f"PreservedVisualRescue({rescued_subset}:{out_res['score']:.2f})"
            out_res["Identification_Signals"] = out_res["note"]
            return out_res

    if (
        canonical_subset_key(out_res.get("subset") or "Base", set_name) != "BASE"
        and not out_res.get("is_ambiguous")
        and bool(out_res.get("verified_parallel_lock"))
        and float(out_res.get("score") or 0.0) >= max(min(0.75, float(vis_confirm_thresh)), float(base_vis_sim or 0.0) + 0.03)
    ):
        out_res["lifted_vis_sim"] = round(float(out_res["score"]), 4)
        out_res["clear_low_vis_sim"] = True

    return out_res


def _iter_reference_set_dirs(set_name: str, templates_dir: Optional[Path] = None) -> list[Path]:
    root = Path(templates_dir) if templates_dir else Path(REFERENCE_TEMPLATES_DIR)
    s_key = canonical_set_key(set_name)
    if not s_key:
        return []
    try:
        if not root.exists():
            return []
        root_key = str(root.resolve()).lower()
        root_mt = int(root.stat().st_mtime_ns)
        with _REF_TOL_LOCK:
            cached_entry = _REF_SET_DIRS_CACHE.get(root_key)
        if cached_entry is not None and cached_entry[0] == root_mt:
            return list(cached_entry[1].get(s_key) or [])
        by_skey: dict[str, list[Path]] = defaultdict(list)
        for d in root.iterdir():
            if d.is_dir():
                dk = canonical_set_key(d.name.replace("_", " "))
                if dk:
                    by_skey[dk].append(d)
        with _REF_TOL_LOCK:
            _REF_SET_DIRS_CACHE[root_key] = (root_mt, dict(by_skey))
        return list(by_skey.get(s_key) or [])
    except Exception:
        return []


def resolve_reference_card_tolerant(
    set_name: str,
    subset_name: str = "Base",
    card_number: str = "",
    tcdb_id: str = "",
    template_catalog: Optional[dict] = None,
    templates_dir: Optional[Path] = None,
    allow_disk_scan: bool = True,
) -> Optional[dict]:
    """
    Resolves a Set Library `_F`/`_B` reference pair with:
      1. exact `TCDB<cid>`;
      2. exact canonical `[Subset]` in the `(Set, Card_Number)` bucket;
      3. prefix-tolerant truncated `[Subset]` (longest disk prefix wins);
      4. base/root ref in the bucket (Base, or a disk subset that is a root prefix of the target);
      5. any ref in that bucket (same set + same card number).
    Returns `{front_path, back_path, subset, cid, match}` or None.
    """
    cid_s = normalize_numeric_tcdb_cid(tcdb_id) if str(tcdb_id or "").strip() else ""
    if cid_s == "0":
        cid_s = ""

    def _tcdb_hit() -> Optional[dict]:
        if not cid_s:
            return None
        with _REF_TOL_LOCK:
            hit = dict(_REF_TCDB_INDEX.get(cid_s) or {})
        if hit.get("front_path") or hit.get("back_path"):
            hit["match"] = "TCDB"
            return hit
        return None

    hit0 = _tcdb_hit()
    if hit0:
        return hit0

    s_key = canonical_set_key(set_name)
    n_cnum = norm(str(card_number or "").lstrip("#"))

    def _collect() -> list[dict]:
        if not s_key or not n_cnum or n_cnum == "0":
            return []
        with _REF_TOL_LOCK:
            items = [dict(x) for x in _REF_SETCARD_INDEX.get((s_key, n_cnum), [])]
        if isinstance(template_catalog, dict):
            for t_sub, t_bkt in (template_catalog.get(s_key) or {}).items():
                if not isinstance(t_bkt, dict):
                    continue
                for c_rec in ((t_bkt.get("cards") or {}).get(n_cnum) or []):
                    if not isinstance(c_rec, dict):
                        continue
                    fp = str(c_rec.get("front_path") or "")
                    if fp and not any(i.get("front_path") == fp for i in items):
                        items.append({
                            "subset": t_sub,
                            "cid": str(c_rec.get("cid") or ""),
                            "front_path": fp,
                            "back_path": str(c_rec.get("back_path") or ""),
                        })
        return items

    items = _collect()
    if allow_disk_scan and (not items or cid_s):
        for sd in _iter_reference_set_dirs(set_name, templates_dir):
            _scan_reference_dir_into_tolerant_index(sd)
        hit1 = _tcdb_hit()
        if hit1:
            return hit1
        items = _collect()
    if not items:
        return None

    tgt_sub = subset_name or "Base"
    t_canon = canonical_subset_key(tgt_sub, set_name)
    exact = [i for i in items if canonical_subset_key(i.get("subset") or "Base", set_name) == t_canon]
    if exact:
        return {**exact[0], "match": "Exact"}
    pref = [i for i in items if _subset_tolerant_eq(i.get("subset"), tgt_sub, set_name, t_canon)]
    if pref:
        pref.sort(key=lambda i: len(canonical_subset_key(i.get("subset") or "", set_name)), reverse=True)
        return {**pref[0], "match": "SubsetPrefix"}
    roots = []
    for i in items:
        ck = canonical_subset_key(i.get("subset") or "Base", set_name)
        if ck == "BASE" or (len(ck) >= 6 and t_canon.startswith(ck)):
            roots.append(i)
    if roots:
        return {**roots[0], "match": "BaseRoot"}
    return {**items[0], "match": "SetCardBucket"}


_MEM_TEMPLATE_CACHE = None
_LAZY_VEC_CACHE: OrderedDict[str, Optional[np.ndarray]] = OrderedDict()
_LAZY_VEC_CACHE_MAX_SIZE = 12000


def _get_lazy_visual_feature_vector(img_path_str: str) -> Optional[np.ndarray]:
    """Lazily computes & caches an image's whole-card visual feature vector on first comparison."""
    p_str = str(img_path_str or "").strip()
    if not p_str:
        return None
    if p_str in _LAZY_VEC_CACHE:
        _LAZY_VEC_CACHE.move_to_end(p_str)
        return _LAZY_VEC_CACHE[p_str]
    p_obj = Path(p_str)
    if not p_obj.exists():
        _LAZY_VEC_CACHE[p_str] = None
        return None
    try:
        with Image.open(p_obj) as im:
            vec = _compute_visual_feature_vector(im.convert("RGB"))
        _LAZY_VEC_CACHE[p_str] = vec
        _LAZY_VEC_CACHE.move_to_end(p_str)
        while len(_LAZY_VEC_CACHE) > _LAZY_VEC_CACHE_MAX_SIZE:
            _LAZY_VEC_CACHE.popitem(last=False)
        return vec
    except Exception:
        _LAZY_VEC_CACHE[p_str] = None
        return None


def index_set_templates_and_reviewed_cards(
    templates_dir: Path = REFERENCE_TEMPLATES_DIR,
    reviewed_dir: Path = REVIEWED_CARDS_DIR,
    force_rebuild: bool = False,
    locked_set: Optional[str] = None,
    lazy_vectors: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
    scope_filters: Any = None,
) -> tuple[dict, dict, dict]:
    """
    Ultra-fast Reference Library & Collection Template Indexer:
      - With `lazy_vectors=True` (default), indexes ONLY filenames/paths (0 Image.open() calls at startup),
        completing across 50,000+ images in < 0.5 seconds! Visual vectors are computed lazily on demand
        inside `match_front_to_templates()` ONLY for the narrowed candidate card's valid subsets.
      - When `locked_set` or `scope_filters` is specified, scopes directory scanning and subset indexing
        strictly to the allowed sets/subsets/parallels (`is_set_subset_allowed_by_scope`).
    """
    global _MEM_TEMPLATE_CACHE
    ensure_directories()
    locked_key = canonical_set_key(locked_set) if locked_set else ""
    norm_scope_rules: list[dict] = []
    if scope_filters:
        try:
            from Core.scope_filters import (
                is_set_allowed_by_scope,
                is_set_subset_allowed_by_scope,
                normalize_scope_filters,
            )

            norm_scope_rules = normalize_scope_filters(scope_filters, locked_set=locked_set)
        except Exception:
            norm_scope_rules = []

    is_scoped_query = bool(locked_key or norm_scope_rules)

    if not is_scoped_query and not force_rebuild and _MEM_TEMPLATE_CACHE is not None:
        return _MEM_TEMPLATE_CACHE

    if not is_scoped_query and not force_rebuild and FEATURE_CACHE_FILE.exists():
        try:
            with open(FEATURE_CACHE_FILE, "rb") as f:
                cached = pickle.load(f)
            if isinstance(cached, dict) and cached.get("schema") == "v24_lazy" and isinstance(cached.get("data"), tuple):
                _MEM_TEMPLATE_CACHE = cached["data"]
                return _MEM_TEMPLATE_CACHE
            if isinstance(cached, tuple) and len(cached) == 3:
                _MEM_TEMPLATE_CACHE = cached
                return _MEM_TEMPLATE_CACHE
        except Exception:
            pass

    t0 = time.time()
    template_catalog: dict[str, dict[str, dict]] = defaultdict(dict)
    reviewed_by_card: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    reviewed_parallels: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    indexed_tmpl_files = 0
    indexed_rev_files = 0

    if Path(templates_dir).exists():
        set_dirs = [
            d for d in Path(templates_dir).iterdir()
            if d.is_dir() and d.name.lower() not in ("logs", "reports", ".verified_backups", "_my_collection", "unprocessed_cards", "reference_library")
        ]
        if norm_scope_rules:
            set_dirs = [
                d
                for d in set_dirs
                if is_set_allowed_by_scope(
                    d.name.replace("_", " "), norm_scope_rules, canonical_set_fn=canonical_set_key
                )
            ]
        elif locked_key:
            set_dirs = [d for d in set_dirs if canonical_set_key(d.name.replace("_", " ")) == locked_key]

        tot_sdirs = len(set_dirs)
        for sd_idx, set_sub in enumerate(set_dirs, 1):
            pair_buckets: dict[tuple[str, str, str], dict] = defaultdict(dict)
            for img_p in set_sub.glob("*.jpg"):
                parsed = parse_unified_card_filename(img_p.name)
                if parsed is not None:
                    s_name = parsed["set"]
                    sub_raw = parsed["subset"]
                    cnum_raw = parsed["card_number"]
                    id_tag = parsed["id_tag"]
                    side_c = parsed["side"]
                else:
                    m_leg = _LEGACY_TMPL_FILENAME_RE.match(img_p.name)
                    if not m_leg:
                        continue
                    s_name = m_leg.group("set").replace("_", " ").strip()
                    sub_raw = m_leg.group("subset").replace("_", " ").strip() or "Base"
                    cnum_raw = ""
                    id_tag = m_leg.group("cid")
                    side_c = "B" if m_leg.group("side").upper().startswith("B") else "F"

                eff_set_name = s_name or set_sub.name.replace("_", " ")
                if norm_scope_rules and not is_set_subset_allowed_by_scope(
                    eff_set_name,
                    sub_raw,
                    norm_scope_rules,
                    canonical_set_fn=canonical_set_key,
                    canonical_subset_fn=canonical_subset_key,
                ):
                    continue
                indexed_tmpl_files += 1

                s_key = canonical_set_key(eff_set_name)
                n_cnum = norm(cnum_raw)
                b_key = (s_key, sub_raw, f"{n_cnum}_{id_tag}")
                pair_buckets[b_key]["s_key"] = s_key
                pair_buckets[b_key]["sub_raw"] = sub_raw
                pair_buckets[b_key]["n_cnum"] = n_cnum
                pair_buckets[b_key]["cid"] = normalize_numeric_tcdb_cid(id_tag) if str(id_tag or "").upper().startswith("TCDB") else ""
                if side_c == "F":
                    pair_buckets[b_key]["front_path"] = img_p
                elif side_c == "B":
                    pair_buckets[b_key]["back_path"] = img_p

            for _, b_info in pair_buckets.items():
                f_path = b_info.get("front_path")
                b_path = b_info.get("back_path")
                if f_path is None and b_path is None:
                    continue
                s_key = b_info["s_key"]
                sub_raw = b_info["sub_raw"]
                n_cnum = b_info["n_cnum"]

                f_vec = None
                b_vec = None
                if not lazy_vectors:
                    try:
                        if f_path is not None and f_path.exists():
                            with Image.open(f_path) as im_f:
                                f_vec = _compute_visual_feature_vector(im_f.convert("RGB"))
                        if b_path is not None and b_path.exists():
                            with Image.open(b_path) as im_b:
                                b_vec = _compute_visual_feature_vector(im_b.convert("RGB"))
                    except Exception:
                        continue

                sub_bucket = template_catalog[s_key].setdefault(
                    sub_raw,
                    {"front_vecs": [], "back_vecs": [], "cards": defaultdict(list)},
                )
                if f_vec is not None and len(sub_bucket["front_vecs"]) < 16:
                    sub_bucket["front_vecs"].append(f_vec)
                if b_vec is not None and len(sub_bucket["back_vecs"]) < 16:
                    sub_bucket["back_vecs"].append(b_vec)

                card_rec = {
                    "front_path": str(f_path) if f_path else "",
                    "back_path": str(b_path) if b_path else "",
                    "front_vec": f_vec,
                    "back_vec": b_vec,
                    "cid": str(b_info.get("cid") or ""),
                }
                register_reference_card_record(
                    s_key, sub_raw, n_cnum, card_rec["cid"], card_rec["front_path"], card_rec["back_path"]
                )
                if n_cnum:
                    sub_bucket["cards"][n_cnum].append(card_rec)
                if len(sub_bucket["cards"]["_GENERIC"]) < 6 and f_path is not None:
                    sub_bucket["cards"]["_GENERIC"].append(card_rec)
            if log_cb and (tot_sdirs <= 20 or sd_idx % 5 == 0 or sd_idx == tot_sdirs):
                log_cb(f"  [{sd_idx}/{tot_sdirs}] Indexed '{set_sub.name}' ({len(pair_buckets):,} card image pairs)")

    if Path(reviewed_dir).exists():
        rev_dirs = [d for d in Path(reviewed_dir).iterdir() if d.is_dir()]
        if norm_scope_rules:
            rev_dirs = [
                d
                for d in rev_dirs
                if is_set_allowed_by_scope(
                    d.name.replace("_", " "), norm_scope_rules, canonical_set_fn=canonical_set_key
                )
            ]
        elif locked_key:
            rev_dirs = [d for d in rev_dirs if canonical_set_key(d.name.replace("_", " ")) == locked_key]

        rev_buckets: dict[tuple[str, str, str, str], dict] = defaultdict(dict)
        for r_dir in rev_dirs:
            for img_p in r_dir.iterdir():
                if not img_p.is_file() or img_p.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                    continue
                parsed = parse_unified_card_filename(img_p.name)
                if not parsed or parsed["side"] not in ("F", "B"):
                    continue
                if norm_scope_rules and not is_set_subset_allowed_by_scope(
                    parsed["set"],
                    parsed["subset"],
                    norm_scope_rules,
                    canonical_set_fn=canonical_set_key,
                    canonical_subset_fn=canonical_subset_key,
                ):
                    continue
                indexed_rev_files += 1
                s_key = canonical_set_key(parsed["set"])
                sub_clean = parsed["subset"]
                n_cnum = norm(parsed["card_number"])
                id_tag = parsed["id_tag"]
                rk = (s_key, sub_clean, n_cnum, id_tag)
                rev_buckets[rk]["s_key"] = s_key
                rev_buckets[rk]["sub_clean"] = sub_clean
                rev_buckets[rk]["n_cnum"] = n_cnum
                if parsed["side"] == "F":
                    rev_buckets[rk]["front_path"] = img_p
                else:
                    rev_buckets[rk]["back_path"] = img_p

        for _, r_info in rev_buckets.items():
            f_path = r_info.get("front_path")
            if f_path is None:
                continue
            b_path = r_info.get("back_path")
            s_key = r_info["s_key"]
            sub_clean = r_info["sub_clean"]
            n_cnum = r_info["n_cnum"]

            f_vec = None
            b_vec = None
            if not lazy_vectors:
                try:
                    with Image.open(f_path) as im_f:
                        f_vec = _compute_visual_feature_vector(im_f.convert("RGB"))
                    if b_path is not None and b_path.exists():
                        with Image.open(b_path) as im_b:
                            b_vec = _compute_visual_feature_vector(im_b.convert("RGB"))
                except Exception:
                    continue

            reviewed_by_card[(s_key, n_cnum)].append((
                sub_clean,
                f_vec,
                b_vec,
                str(f_path),
                str(b_path) if b_path else "",
            ))
            if len(reviewed_parallels[s_key][sub_clean]) < 8:
                reviewed_parallels[s_key][sub_clean].append({
                    "front_vec": f_vec,
                    "back_vec": b_vec,
                    "front_path": str(f_path),
                    "back_path": str(b_path) if b_path else "",
                })

    clean_tmpl_cat = {}
    for sk, subs_dict in template_catalog.items():
        clean_tmpl_cat[sk] = {}
        for sub_k, b_val in subs_dict.items():
            clean_tmpl_cat[sk][sub_k] = {
                "front_vecs": b_val["front_vecs"],
                "back_vecs": b_val["back_vecs"],
                "cards": dict(b_val["cards"]),
            }

    out_tuple = (
        clean_tmpl_cat,
        dict(reviewed_by_card),
        {k: dict(v) for k, v in reviewed_parallels.items()},
    )
    if log_cb:
        log_cb(
            f"  🗂️ Indexed {indexed_tmpl_files:,} Reference Library + {indexed_rev_files:,} Collection image paths "
            f"in {time.time() - t0:.2f}s (lazy on-demand vectors)."
        )

    if not is_scoped_query:
        _MEM_TEMPLATE_CACHE = out_tuple
        try:
            def _dump_feat_cache(tmp_p: Path):
                with open(tmp_p, "wb") as f:
                    pickle.dump({"schema": "v24_lazy", "data": out_tuple}, f, protocol=pickle.HIGHEST_PROTOCOL)
            atomic_write_bytes(FEATURE_CACHE_FILE, _dump_feat_cache)
        except Exception:
            pass

    return out_tuple


def match_front_to_templates(
    front_img: Image.Image,
    front_box: tuple[int, int, int, int],
    set_name: str,
    card_number: str,
    valid_subsets: list[str],
    ordinary_roots: set[str],
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    parallel_heavy_mode: bool = False,
    cmp_hint_subset: Optional[str] = None,
    stamped_print_run: Optional[str] = None,
    back_img: Optional[Image.Image] = None,
    back_box: Optional[tuple[int, int, int, int]] = None,
    front_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    back_id_crop_img: Optional[Image.Image | np.ndarray] = None,
    card_size_override: str = "auto",
    batch_dominant_subset_canon: str = "",
) -> tuple[str, float, str, bool, float, float, str, str, str]:
    if not valid_subsets:
        return "Base", 0.90, "Base(0.900)", False, 0.90, 0.20, "DefaultBase", "", ""

    if cmp_hint_subset and cmp_hint_subset in valid_subsets and not parallel_heavy_mode:
        return cmp_hint_subset, 0.92, f"{cmp_hint_subset}(0.920)", False, 0.92, 0.15, "CMP_Hint", "", ""

    if front_id_crop_img is not None:
        scan_front_crop = _coerce_id_crop_rgb(front_id_crop_img)
    else:
        fx1, fy1, fx2, fy2 = front_box
        scan_front_crop = _crop_inner_card_for_id(front_img, card_box=(fx1, fy1, max(fx1 + 20, fx2), max(fy1 + 20, fy2)))
    q_front_vec = _compute_visual_feature_vector(front_img, front_box, pre_cropped_rgb=scan_front_crop)

    scan_back_crop = None
    q_back_vec = None
    if back_id_crop_img is not None:
        scan_back_crop = _coerce_id_crop_rgb(back_id_crop_img)
        q_back_vec = _compute_visual_feature_vector(back_img if back_img is not None else front_img, back_box, pre_cropped_rgb=scan_back_crop)
    elif back_img is not None:
        if back_box is not None:
            bx1, by1, bx2, by2 = back_box
            scan_back_crop = _crop_inner_card_for_id(back_img, card_box=(bx1, by1, max(bx1 + 20, bx2), max(by1 + 20, by2)))
        else:
            scan_back_crop = _crop_inner_card_for_id(back_img)
        q_back_vec = _compute_visual_feature_vector(back_img, back_box, pre_cropped_rgb=scan_back_crop)

    s_key = canonical_set_key(set_name)
    n_cnum = norm(card_number)

    set_tmpls = template_catalog.get(s_key, {})
    set_rev_pars = reviewed_parallels.get(s_key, {})
    exact_card_revs = reviewed_by_card.get((s_key, n_cnum), [])

    cfg_base_prior = float(RUNTIME_CONFIG.get("base_prior_bonus", 0.065))
    cfg_ord_prior = float(RUNTIME_CONFIG.get("insert_ordinary_prior_bonus", 0.045))
    cfg_ins_canon_prior = float(RUNTIME_CONFIG.get("canonical_insert_prior_bonus", 0.075))
    ins_override_margin = float(RUNTIME_CONFIG.get("canonical_insert_override_margin", 0.06))
    batch_sub_bonus = float(RUNTIME_CONFIG.get("batch_subset_prior_bonus", 0.025))
    base_prior = min(0.020, cfg_base_prior * 0.35) if parallel_heavy_mode else cfg_base_prior
    ord_prior = min(0.015, cfg_ord_prior * 0.35) if parallel_heavy_mode else cfg_ord_prior
    ins_canon_prior = min(0.035, cfg_ins_canon_prior * 0.5) if parallel_heavy_mode else cfg_ins_canon_prior

    has_base_valid = any(canonical_subset_key(s, set_name) == "BASE" for s in valid_subsets)
    is_insert_family = not has_base_valid
    canonical_insert_root: Optional[str] = None
    canonical_insert_canon = ""
    if is_insert_family:
        for vs_c in valid_subsets:
            if vs_c in (ordinary_roots or set()):
                canonical_insert_root = vs_c
                break
        if canonical_insert_root is None:
            try:
                from Core.parallel_inference import detect_canonical_insert_root

                canonical_insert_root = detect_canonical_insert_root(valid_subsets)
            except Exception:
                canonical_insert_root = None
        if canonical_insert_root:
            canonical_insert_canon = canonical_subset_key(canonical_insert_root, set_name)

    base_ref_s1: Optional[np.ndarray] = None
    anchor_s1_canon = "BASE" if has_base_valid else canonical_insert_canon
    if anchor_s1_canon:
        for t_sub_b, t_bkt_b in set_tmpls.items():
            if isinstance(t_bkt_b, dict) and canonical_subset_key(t_sub_b, set_name) == anchor_s1_canon:
                c_b_hits = (t_bkt_b.get("cards") or {}).get(n_cnum) or (t_bkt_b.get("cards") or {}).get("_GENERIC") or []
                for c_b in c_b_hits[:1]:
                    fp_b = str(c_b.get("front_path") or "").strip()
                    if fp_b:
                        base_ref_s1 = _get_cached_cand_ref_rgb(fp_b)
                        if base_ref_s1 is not None:
                            break
                if base_ref_s1 is not None:
                    break

    stage1_candidates: list[dict] = []
    for sub_cand in valid_subsets:
        sub_canon = canonical_subset_key(sub_cand, set_name)
        is_back_diff = any(bk in sub_canon for bk in _BACK_DIFFERENTIATED_KEYWORDS)
        exact_pairs: list[dict] = []
        subset_exemplars: list[dict] = []
        src_lbl = "Prior"

        for t_sub, t_bucket in set_tmpls.items():
            if not isinstance(t_bucket, dict):
                continue
            if canonical_subset_key(t_sub, set_name) == sub_canon:
                c_list = t_bucket.get("cards", {}).get(n_cnum, [])
                if c_list:
                    exact_pairs.extend(c_list)
                    src_lbl = "Set_Library_Exact"
                for g_rec in t_bucket.get("cards", {}).get("_GENERIC", []):
                    subset_exemplars.append(g_rec)
                    if src_lbl == "Prior":
                        src_lbl = "Subset_Exemplar"
                for fv in t_bucket.get("front_vecs", []):
                    subset_exemplars.append({"front_vec": fv, "back_vec": None, "front_path": "", "back_path": ""})
                    if src_lbl == "Prior":
                        src_lbl = "Subset_Exemplar"

        for r_item in exact_card_revs:
            r_sub = r_item[0]
            if canonical_subset_key(r_sub, set_name) == sub_canon:
                r_fvec = r_item[1]
                r_bvec = r_item[2] if len(r_item) >= 3 else None
                r_fp = r_item[3] if len(r_item) >= 4 else ""
                r_bp = r_item[4] if len(r_item) >= 5 else ""
                exact_pairs.append({
                    "front_vec": r_fvec,
                    "back_vec": r_bvec,
                    "front_path": r_fp,
                    "back_path": r_bp,
                })
                if src_lbl == "Prior":
                    src_lbl = "_Cards_Exact"

        if not exact_pairs and not subset_exemplars:
            for p_sub, p_list in set_rev_pars.items():
                if canonical_subset_key(p_sub, set_name) == sub_canon:
                    for p_item in p_list:
                        if isinstance(p_item, dict):
                            subset_exemplars.append(p_item)
                        else:
                            subset_exemplars.append({"front_vec": p_item, "back_vec": None, "front_path": "", "back_path": ""})
                    if src_lbl == "Prior":
                        src_lbl = "Subset_Exemplar"

        pool_to_score = exact_pairs if exact_pairs else subset_exemplars[:8]
        best_s1 = 0.72
        best_pair_rec = pool_to_score[0] if pool_to_score else {"front_path": "", "back_path": ""}

        for cand_rec in pool_to_score:
            fv = cand_rec.get("front_vec")
            if fv is None and cand_rec.get("front_path"):
                fv = _get_lazy_visual_feature_vector(cand_rec["front_path"])
            bv = cand_rec.get("back_vec")
            if bv is None and q_back_vec is not None and cand_rec.get("back_path"):
                bv = _get_lazy_visual_feature_vector(cand_rec["back_path"])
            f_sim = float(np.dot(q_front_vec, fv)) if fv is not None else 0.72
            if q_back_vec is not None and bv is not None:
                b_sim = float(np.dot(q_back_vec, bv))
                comb = (0.45 * f_sim + 0.55 * b_sim) if is_back_diff else (0.65 * f_sim + 0.35 * b_sim)
            else:
                comb = f_sim
            if comb > best_s1:
                best_s1 = comb
                best_pair_rec = cand_rec

        stage1_candidates.append({
            "sub_cand": sub_cand,
            "sub_canon": sub_canon,
            "is_back_diff": is_back_diff,
            "has_exact_image": bool(exact_pairs),
            "stage1_sim": best_s1,
            "pair_rec": best_pair_rec,
            "src_lbl": src_lbl,
        })

    stage1_candidates.sort(key=lambda x: (1 if x["has_exact_image"] else 0, x["stage1_sim"]), reverse=True)

    card_geom_s1 = _detect_card_format_geometry(
        front_img, back_img, front_box, back_box, card_size_override=card_size_override
    )
    fmt_mismatch_pen = float(RUNTIME_CONFIG.get("mini_format_mismatch_penalty", -0.35))
    mini_base_prior = float(RUNTIME_CONFIG.get("mini_base_prior_bonus", 0.055))
    ag_back_wt = float(RUNTIME_CONFIG.get("ag_back_visual_weight", 0.78))

    _s1_back_crop = None
    if back_img is not None:
        if back_box is not None:
            _bx1, _by1, _bx2, _by2 = back_box
            _s1_back_crop = np.array(back_img.crop((_bx1, _by1, max(_bx1 + 20, _bx2), max(_by1 + 20, _by2))))
        else:
            _s1_back_crop = np.array(back_img)

    has_canvas_cand = any(_is_canvas_subset(it["sub_cand"]) for it in stage1_candidates)
    canvas_weave_s1 = _measure_canvas_weave_score(scan_front_crop) if has_canvas_cand else 0.0
    canvas_min_weave_s1 = float(RUNTIME_CONFIG.get("canvas_min_weave_score", 0.48))
    has_ag_or_mini_back_cand = any(
        _is_ag_back_subset(it["sub_cand"]) or _is_brooklyn_back_subset(it["sub_cand"]) or _is_no_number_subset(it["sub_cand"])
        for it in stage1_candidates
    )

    final_scored: list[dict] = []
    for rank_i, item in enumerate(stage1_candidates):
        sub_fmt_s1 = _classify_subset_physical_format(item["sub_cand"], set_name=set_name, template_catalog=template_catalog)
        is_mini_sub_s1 = (sub_fmt_s1 == "MINI")
        sub_cand = item["sub_cand"]
        sub_canon = item["sub_canon"]
        is_canon_ins_s1 = bool(is_insert_family and canonical_insert_canon and sub_canon == canonical_insert_canon)
        pair_rec = item["pair_rec"]
        fp_str = str(pair_rec.get("front_path") or "")
        bp_str = str(pair_rec.get("back_path") or "")

        front_whole_sim = item["stage1_sim"]
        back_whole_sim = None
        used_stage2 = False
        t_f_arr = None

        is_base_cand = (sub_canon == "BASE")
        must_eval_s2 = (
            is_base_cand
            or is_canon_ins_s1
            or item["has_exact_image"]
            or rank_i < 8
            or (card_geom_s1["is_mini"] and is_mini_sub_s1)
            or (has_ag_or_mini_back_cand and (item.get("is_back_diff") or _is_ordinary_mini_subset(sub_cand, set_name)))
        )
        if must_eval_s2 and fp_str and Path(fp_str).exists():
            try:
                with Image.open(fp_str) as t_fim:
                    t_f_arr = np.array(t_fim.convert("RGB"))
                front_whole_sim = _compute_single_side_whole_image_similarity(scan_front_crop, t_f_arr)
                used_stage2 = True
            except Exception:
                pass

        if used_stage2 and scan_back_crop is not None and bp_str and Path(bp_str).exists():
            try:
                with Image.open(bp_str) as t_bim:
                    t_b_arr = np.array(t_bim.convert("RGB"))
                back_whole_sim = _compute_single_side_whole_image_similarity(scan_back_crop, t_b_arr)
            except Exception:
                back_whole_sim = None

        if back_whole_sim is not None:
            raw_sim = (
                0.45 * front_whole_sim + 0.55 * back_whole_sim
                if item["is_back_diff"]
                else 0.65 * front_whole_sim + 0.35 * back_whole_sim
            )
            score_detail = f"F:{front_whole_sim:.2f}|B:{back_whole_sim:.2f}"
        else:
            raw_sim = front_whole_sim
            score_detail = f"F:{front_whole_sim:.2f}"

        if has_ag_or_mini_back_cand and _s1_back_crop is not None and (item.get("is_back_diff") or (card_geom_s1["is_mini"] and is_mini_sub_s1)):
            _s1_set_tmpls = template_catalog.get(canonical_set_key(set_name), {})
            _s1_ex_bps = []
            for _ts_k, _tb_k in _s1_set_tmpls.items():
                if isinstance(_tb_k, dict) and canonical_subset_key(_ts_k, set_name) == sub_canon:
                    for _cl in (_tb_k.get("cards") or {}).values():
                        if _cl and _cl[0].get("back_path"):
                            _s1_ex_bps.append(_cl[0]["back_path"])
                        if len(_s1_ex_bps) >= 6:
                            break
            _s1_b_sim = _compute_subset_group_back_similarity(_s1_back_crop, _s1_ex_bps, max_samples=6)
            if _s1_b_sim is not None:
                raw_sim = (1.0 - ag_back_wt) * raw_sim + ag_back_wt * _s1_b_sim

        bonus = 0.0
        if card_geom_s1["is_mini"]:
            if not is_mini_sub_s1:
                bonus += fmt_mismatch_pen
            elif _is_ordinary_mini_subset(sub_cand, set_name):
                bonus += mini_base_prior
        elif card_geom_s1["is_standard"]:
            if is_mini_sub_s1:
                bonus += fmt_mismatch_pen
            elif sub_cand.upper() in ("BASE", "BASE SET"):
                bonus += base_prior
            elif is_canon_ins_s1:
                bonus += ins_canon_prior
            elif sub_cand in ordinary_roots:
                bonus += ord_prior
        else:
            if sub_cand.upper() in ("BASE", "BASE SET"):
                bonus = base_prior
            elif is_canon_ins_s1:
                bonus = ins_canon_prior
            elif sub_cand in ordinary_roots:
                bonus = ord_prior

        if (
            batch_dominant_subset_canon
            and sub_canon == batch_dominant_subset_canon
            and (parallel_heavy_mode or sub_canon == "BASE" or is_canon_ins_s1)
        ):
            bonus += batch_sub_bonus

        if _is_canvas_subset(sub_cand) and canvas_weave_s1 < canvas_min_weave_s1:
            bonus -= 0.28

        bdr_s1 = score_border_ring_parallel(
            scan_front_crop,
            subset_name=sub_cand,
            base_ref=base_ref_s1,
            candidate_ref=t_f_arr if (used_stage2 and t_f_arr is not None and not is_base_cand and not is_canon_ins_s1) else None,
            scan_already_cropped=True,
            refs_already_cropped=True,
            is_insert_family=is_insert_family,
            is_canonical_insert_root=is_canon_ins_s1,
        )
        if bdr_s1["score_delta"] != 0.0:
            bonus += float(bdr_s1["score_delta"])

        adj_score = raw_sim + bonus
        final_scored.append({
            "adj_score": adj_score,
            "raw_sim": raw_sim,
            "sub_cand": sub_cand,
            "sub_canon": sub_canon,
            "is_canon_ins_root": is_canon_ins_s1,
            "bdr_score_delta": float(bdr_s1["score_delta"]),
            "src_lbl": f"{item['src_lbl']}_2Stage" if used_stage2 else item["src_lbl"],
            "score_detail": score_detail,
            "front_rel": _format_rel_template_ref(Path(fp_str), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR) if fp_str else "",
            "back_rel": _format_rel_template_ref(Path(bp_str), REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR) if bp_str else "",
        })

    # Strong Base-Insert Prior Gate in Stage-1 template matcher: non-canonical insert parallels
    # cannot overtake the canonical insert root unless they clear >= 0.06 raw margin + explicit border/foil evidence
    if is_insert_family and not stamped_print_run:
        canon_s1_item = next((x for x in final_scored if x.get("is_canon_ins_root")), None)
        if canon_s1_item is not None:
            for item_s1 in final_scored:
                if item_s1.get("is_canon_ins_root"):
                    continue
                d_raw_s1 = float(item_s1["raw_sim"] - canon_s1_item["raw_sim"])
                has_ev_s1 = bool(item_s1.get("bdr_score_delta", 0.0) >= 0.025)
                if d_raw_s1 < ins_override_margin or not has_ev_s1:
                    item_s1["adj_score"] = min(item_s1["adj_score"], canon_s1_item["adj_score"] - 0.065)

    final_scored.sort(key=lambda x: x["adj_score"], reverse=True)
    winner = final_scored[0]
    runner_adj = final_scored[1]["adj_score"] if len(final_scored) > 1 else (winner["adj_score"] - 0.15)
    margin = winner["adj_score"] - runner_adj

    from Core.parallel_inference import format_clean_top3_candidates as _fmt_s1_top3

    top3_str = _fmt_s1_top3(
        [(str(x["sub_cand"]), float(x["adj_score"])) for x in final_scored[:3]],
        valid_subsets=valid_subsets,
        set_name=set_name,
        max_items=3,
    )
    min_conf = float(RUNTIME_CONFIG.get("min_template_confidence", 0.72))
    min_marg = float(RUNTIME_CONFIG.get("min_margin_over_runner_up", 0.015))
    is_ambiguous = (winner["raw_sim"] < min_conf) or (margin < min_marg and len(final_scored) > 1)

    return (
        winner["sub_cand"],
        round(winner["raw_sim"], 4),
        top3_str,
        is_ambiguous,
        round(winner["raw_sim"], 4),
        round(margin, 4),
        winner["src_lbl"],
        winner["front_rel"],
        winner["back_rel"],
    )


def identify_card_with_cardsight_fallback(
    front_img: Image.Image,
    front_box: tuple[int, int, int, int],
    root_df: pd.DataFrame,
    parallels_map: dict,
    locked_set: str = "",
    skip_reason_out: Optional[dict] = None,
    excluded_identities: Any = None,
) -> Optional[dict]:
    eff_api_key = str(
        RUNTIME_CONFIG.get("cardsight_api_key")
        or os.environ.get("CARDSIGHT_API_KEY")
        or CARDSIGHT_API_KEY
        or ""
    ).strip()
    if not bool(RUNTIME_CONFIG.get("enable_cardsight_fallback", True)):
        if isinstance(skip_reason_out, dict):
            skip_reason_out["reason"] = "disabled_in_config"
        return None
    if not eff_api_key:
        if isinstance(skip_reason_out, dict):
            skip_reason_out["reason"] = "missing_api_key"
        return None
    if root_df is None or root_df.empty:
        if isinstance(skip_reason_out, dict):
            skip_reason_out["reason"] = "empty_checklist"
        return None

    try:
        fx1, fy1, fx2, fy2 = front_box
        crop = front_img.crop((fx1, fy1, max(fx1 + 40, fx2), max(fy1 + 40, fy2)))
        crop.thumbnail((900, 1250), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=88)
        buf.seek(0)

        endpoint = CARDSIGHT_IDENTIFY_URL
        s_low = str(locked_set or "").lower()
        for sp_key, sp_url in CARDSIGHT_SPORT_ENDPOINTS.items():
            if sp_key in s_low:
                endpoint = sp_url
                break

        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {eff_api_key}"},
            files={"image": ("card_front.jpg", buf, "image/jpeg")},
            timeout=15,
        )
        if resp.status_code != 200:
            if isinstance(skip_reason_out, dict):
                skip_reason_out["reason"] = f"http_{resp.status_code}"
            return None

        payload = resp.json() if resp.content else {}
        detections = payload.get("detections") or payload.get("cards") or ([payload] if isinstance(payload, dict) else [])
        if not detections:
            if isinstance(skip_reason_out, dict):
                skip_reason_out["reason"] = "no_detections"
            return None

        top_det = detections[0] if isinstance(detections[0], dict) else {}
        card_obj = top_det.get("card") if isinstance(top_det.get("card"), dict) else top_det

        det_cnum = str(card_obj.get("cardNumber") or card_obj.get("number") or "").strip().lstrip("#")
        det_plr = strip_accents(str(card_obj.get("playerName") or card_obj.get("name") or "")).strip()
        det_sub = strip_accents(str(card_obj.get("parallelName") or card_obj.get("insertName") or "Base")).strip() or "Base"

        if not det_cnum and not det_plr:
            if isinstance(skip_reason_out, dict):
                skip_reason_out["reason"] = "empty_card_fields"
            return None

        cand_df = sanitize_checklist_df(root_df)
        eff_par_map = parallels_map
        if excluded_identities:
            cand_df, eff_par_map = _apply_excluded_identities_to_pools(
                cand_df, eff_par_map, excluded_identities, ocr_blob=det_plr
            )
        if locked_set:
            cand_df = cand_df[cand_df["Set"] == locked_set]
        if det_cnum:
            cnum_hits = cand_df[cand_df["norm_cnum"] == norm(det_cnum)]
            if not cnum_hits.empty:
                cand_df = cnum_hits
        if det_plr:
            n_p = norm(det_plr)
            plr_hits = cand_df[cand_df["norm_player"].apply(lambda x: bool(x) and (n_p in x or x in n_p))]
            if not plr_hits.empty:
                cand_df = plr_hits

        if cand_df.empty:
            if isinstance(skip_reason_out, dict):
                skip_reason_out["reason"] = "no_checklist_match"
            return None

        # Prefer exact normalized single-player match over slash/ampersand multi-player strings
        if det_plr and len(cand_df) > 1:
            n_p_tok = norm(det_plr)
            cand_df = cand_df.assign(
                _cs_plr_rank=cand_df["Player"].apply(
                    lambda p_raw: (
                        2.0 if norm(str(p_raw)) == n_p_tok
                        else 1.0 / max(1, len(_split_player_entities(str(p_raw))))
                    )
                )
            ).sort_values("_cs_plr_rank", ascending=False)

        matched = cand_df.iloc[0]
        s_final = locked_set or str(matched["Set"]).strip()
        cn_final = str(matched["Card Number"]).strip().lstrip("#")
        plr_final = str(matched["Player"]).strip()
        tm_final = str(matched["Team"]).strip()
        attr_final = str(matched.get("Attributes", "")).strip()

        par_key = (s_final, matched["norm_cnum"], matched["norm_player"])
        valid_subs = list(eff_par_map.get(par_key) or [str(matched["Subset"])])
        if excluded_identities:
            from Core.catalog_mmap import is_identity_excluded

            valid_subs = [
                vs
                for vs in valid_subs
                if not is_identity_excluded(
                    {"Set": s_final, "Subset_Parallel": vs, "Card_Number": cn_final, "Player": plr_final},
                    excluded_identities,
                    match_subset=True,
                )
            ] or [str(matched["Subset"])]
        chosen_sub = next((vs for vs in valid_subs if canonical_subset_key(vs, s_final) == canonical_subset_key(det_sub, s_final)), valid_subs[0])

        if isinstance(skip_reason_out, dict):
            skip_reason_out["reason"] = ""
        return {
            "Set": s_final,
            "Card_Number": cn_final,
            "Player": plr_final,
            "Team": tm_final,
            "Attributes": attr_final,
            "Subset": chosen_sub,
            "valid_subsets": valid_subs,
        }
    except Exception:
        if isinstance(skip_reason_out, dict):
            skip_reason_out["reason"] = "request_error"
        return None


# ==============================================================================
# 5. FULL 1.0 - 10.0 PHYSICAL PSA & BGS PRE-GRADE ESTIMATOR & DIAGNOSTIC SIDECAR
# ==============================================================================
_GRADING_DIAG_SCHEMA_VERSION = 1


def _round_half_grade(val: float, lo: float = 1.0, hi: float = 10.0) -> float:
    return round(float(np.clip(round(float(val) * 2.0) / 2.0, lo, hi)), 1)


def _measure_side_centering(
    img: Image.Image,
    card_box: tuple[int, int, int, int],
    sleeve_inset_pct: float = 0.0,
    has_holder_margin: bool = False,
    manual_outer_rect: Optional[list[float]] = None,
    manual_inner_rect: Optional[list[float]] = None,
    manual_corners: Optional[dict] = None,
    skew_deg: float = 0.0,
    manual_card_format: Optional[str] = None,
    inv_matrix: Optional[np.ndarray] = None,
    edge_meta: Optional[dict] = None,
    card_meta: Optional[dict] = None,
    side: str = "front",
    learned_prior: Optional[dict] = None,
) -> dict:
    """
    Measures outer card boundary & inner design frame centering on a single side,
    returning normalized `[0..1]` geometry, corners, orientation, and L/R + T/B percentages.
    """
    iw, ih = img.size
    iw = max(40, int(iw))
    ih = max(40, int(ih))
    fwd_matrix = cv2.invertAffineTransform(inv_matrix) if inv_matrix is not None else None

    has_valid_manual_corners = (
        isinstance(manual_corners, dict)
        and all(
            isinstance(manual_corners.get(ck), (list, tuple)) and len(manual_corners.get(ck)) == 2
            for ck in ("tl", "tr", "bl", "br")
        )
    )
    has_manual_outer = bool(
        has_valid_manual_corners
        or (isinstance(manual_outer_rect, list) and len(manual_outer_rect) == 4)
    )
    has_manual_inner = bool(isinstance(manual_inner_rect, list) and len(manual_inner_rect) == 4)
    has_manual_fmt = bool(manual_card_format in ("standard", "mini", "oversized", "non_standard"))
    has_any_manual = has_manual_outer or has_manual_inner or has_manual_fmt

    active_prior: Optional[dict] = None
    if not has_any_manual:
        active_prior = learned_prior
        if active_prior is None and isinstance(card_meta, dict):
            active_prior = lookup_learned_prior(
                str(card_meta.get("set_name") or card_meta.get("Set") or ""),
                str(card_meta.get("subset") or card_meta.get("Subset") or ""),
                side=side,
            )
    inner_prior_applied = False
    fmt_prior_applied = False
    if has_valid_manual_corners:
        ox, oy, ow, oh = _map_corners_norm_to_rect_forward(manual_corners, iw, ih, fwd_matrix)
        x1 = max(0, min(iw - 40, int(round(ox * iw))))
        y1 = max(0, min(ih - 40, int(round(oy * ih))))
        x2 = max(x1 + 40, min(iw, int(round((ox + ow) * iw))))
        y2 = max(y1 + 40, min(ih, int(round((oy + oh) * ih))))
    elif isinstance(manual_outer_rect, list) and len(manual_outer_rect) == 4:
        rect_o = (
            _map_rect_norm_forward(manual_outer_rect, iw, ih, fwd_matrix)
            if fwd_matrix is not None
            else [float(v) for v in manual_outer_rect]
        )
        ox, oy, ow, oh = rect_o
        x1 = max(0, min(iw - 40, int(round(ox * iw))))
        y1 = max(0, min(ih - 40, int(round(oy * ih))))
        x2 = max(x1 + 40, min(iw, int(round((ox + ow) * iw))))
        y2 = max(y1 + 40, min(ih, int(round((oy + oh) * ih))))
    else:
        x1, y1, x2, y2 = [int(v) for v in card_box]
        x1 = max(0, min(iw - 40, x1))
        y1 = max(0, min(ih - 40, y1))
        x2 = max(x1 + 40, min(iw, x2))
        y2 = max(y1 + 40, min(ih, y2))

        inset_f = max(0.0, min(0.12, float(sleeve_inset_pct or 0.0)))
        if inset_f > 0.0:
            cw_raw = x2 - x1
            ch_raw = y2 - y1
            dx = int(round(cw_raw * inset_f))
            dy = int(round(ch_raw * inset_f))
            if cw_raw - 2 * dx >= 40 and ch_raw - 2 * dy >= 40:
                x1 += dx
                x2 -= dx
                y1 += dy
                y2 -= dy

    cw = max(40, x2 - x1)
    ch = max(40, y2 - y1)

    if isinstance(manual_inner_rect, list) and len(manual_inner_rect) == 4:
        rect_i = (
            _map_rect_norm_forward(manual_inner_rect, iw, ih, fwd_matrix)
            if fwd_matrix is not None
            else [float(v) for v in manual_inner_rect]
        )
        ix, iy, inw, inh = rect_i
        in_x1 = max(x1 + 2, min(x2 - 12, int(round(ix * iw))))
        in_y1 = max(y1 + 2, min(y2 - 12, int(round(iy * ih))))
        in_x2 = max(in_x1 + 10, min(x2 - 2, int(round((ix + inw) * iw))))
        in_y2 = max(in_y1 + 10, min(y2 - 2, int(round((iy + inh) * ih))))
        l_idx = max(1, in_x1 - x1)
        r_idx = max(1, x2 - in_x2)
        t_idx = max(1, in_y1 - y1)
        b_idx = max(1, y2 - in_y2)
        borderless_det = False
    else:
        card_crop = img.crop((x1, y1, x2, y2))
        arr = np.array(card_crop)
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)

        mid_y1, mid_y2 = int(ch * 0.20), int(ch * 0.80)
        mid_x1, mid_x2 = int(cw * 0.20), int(cw * 0.80)

        gx_mat = np.abs(cv2.Sobel(gray[mid_y1:mid_y2, :], cv2.CV_32F, 1, 0, ksize=3))
        gy_mat = np.abs(cv2.Sobel(gray[:, mid_x1:mid_x2], cv2.CV_32F, 0, 1, ksize=3))

        # Weight 1D gradient profiles by along-edge line continuity so printed border lines
        # outrank localized text/player edges
        cont_x = (gx_mat > 12.0).mean(axis=0)
        cont_y = (gy_mat > 12.0).mean(axis=1)
        grad_x = gx_mat.mean(axis=0) * (0.5 + cont_x)
        grad_y = gy_mat.mean(axis=1) * (0.5 + cont_y)

        # Check outer 1.2%..3.2% border strips for full-bleed / borderless artwork:
        # True full-bleed photography has BOTH high luminance variance (std > 25),
        # high chromatic/color diversity (HSV saturation std > 18 or Lab a/b std > 6.5, rejecting
        # neutral white/gray/silver patterned borders like 2026 Topps Base filigree),
        # AND lacks a strong continuous printed frame line inside the 1.8%..9.0% border band.
        hsv_crop = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)
        sat_crop = hsv_crop[:, :, 1].astype(np.float32)

        b_in1_x, b_in2_x = max(2, int(cw * 0.012)), max(6, int(cw * 0.032))
        b_in1_y, b_in2_y = max(2, int(ch * 0.012)), max(6, int(ch * 0.032))
        l_strip_std = float(np.std(gray[mid_y1:mid_y2, b_in1_x:b_in2_x])) if b_in2_x > b_in1_x else 0.0
        r_strip_std = float(np.std(gray[mid_y1:mid_y2, max(0, cw - b_in2_x):max(1, cw - b_in1_x)])) if b_in2_x > b_in1_x else 0.0
        t_strip_std = float(np.std(gray[b_in1_y:b_in2_y, mid_x1:mid_x2])) if b_in2_y > b_in1_y else 0.0
        b_strip_std = float(np.std(gray[max(0, ch - b_in2_y):max(1, ch - b_in1_y), mid_x1:mid_x2])) if b_in2_y > b_in1_y else 0.0

        l_sat_std = float(np.std(sat_crop[mid_y1:mid_y2, b_in1_x:b_in2_x])) if b_in2_x > b_in1_x else 0.0
        r_sat_std = float(np.std(sat_crop[mid_y1:mid_y2, max(0, cw - b_in2_x):max(1, cw - b_in1_x)])) if b_in2_x > b_in1_x else 0.0
        t_sat_std = float(np.std(sat_crop[b_in1_y:b_in2_y, mid_x1:mid_x2])) if b_in2_y > b_in1_y else 0.0
        b_sat_std = float(np.std(sat_crop[max(0, ch - b_in2_y):max(1, ch - b_in1_y), mid_x1:mid_x2])) if b_in2_y > b_in1_y else 0.0

        # Check if a continuous printed inner frame line Peak exists inside 1.8%..9.0%
        # (a sharp isolated peak in grad_x / grad_y > 2.2x the median gradient of that band,
        #  distinguishing a distinct printed frame line from dense photographic texture)
        f_lo_x, f_hi_x = max(4, int(cw * 0.018)), max(8, int(cw * 0.095))
        f_lo_y, f_hi_y = max(4, int(ch * 0.018)), max(8, int(ch * 0.095))
        if f_hi_x > f_lo_x + 2:
            gx_l_band = grad_x[f_lo_x:f_hi_x]
            gx_r_band = grad_x[::-1][f_lo_x:f_hi_x]
            has_lr_frame_line = (
                float(np.max(cont_x[f_lo_x:f_hi_x])) >= 0.55
                and float(np.max(cont_x[::-1][f_lo_x:f_hi_x])) >= 0.55
                and float(np.max(gx_l_band)) >= 2.2 * max(1.0, float(np.median(gx_l_band)))
                and float(np.max(gx_r_band)) >= 2.2 * max(1.0, float(np.median(gx_r_band)))
            )
        else:
            has_lr_frame_line = False
        if f_hi_y > f_lo_y + 2:
            gy_t_band = grad_y[f_lo_y:f_hi_y]
            gy_b_band = grad_y[::-1][f_lo_y:f_hi_y]
            has_tb_frame_line = (
                float(np.max(cont_y[f_lo_y:f_hi_y])) >= 0.55
                and float(np.max(cont_y[::-1][f_lo_y:f_hi_y])) >= 0.55
                and float(np.max(gy_t_band)) >= 2.2 * max(1.0, float(np.median(gy_t_band)))
                and float(np.max(gy_b_band)) >= 2.2 * max(1.0, float(np.median(gy_b_band)))
            )
        else:
            has_tb_frame_line = False

        lr_borderless = (
            l_strip_std > 26.0
            and r_strip_std > 26.0
            and l_sat_std > 18.0
            and r_sat_std > 18.0
            and not has_lr_frame_line
        )
        tb_borderless = (
            t_strip_std > 26.0
            and b_strip_std > 26.0
            and t_sat_std > 18.0
            and b_sat_std > 18.0
            and not has_tb_frame_line
        )
        borderless_det = bool(lr_borderless and tb_borderless)

        left_span = max(8, int(cw * 0.16))
        top_span = max(8, int(ch * 0.16))
        min_in_x = max(6, int(cw * 0.018))
        min_in_y = max(6, int(ch * 0.018))

        def _outermost_frame_edge(prof_seg: np.ndarray, min_in: int, default_val: int) -> int:
            if prof_seg.size <= 2:
                return default_val
            pk = float(np.max(prof_seg))
            if pk < 7.5:
                return default_val
            thr = max(9.5, pk * 0.36)
            for idx_p in range(len(prof_seg)):
                if prof_seg[idx_p] >= thr:
                    win_hi = min(len(prof_seg), idx_p + 5)
                    return min_in + idx_p + int(np.argmax(prof_seg[idx_p:win_hi]))
            return min_in + int(np.argmax(prof_seg))

        def _pair_consistent(d1: int, d2: int, prof1: np.ndarray, prof2: np.ndarray, min_in: int, span_dim: int, is_full_bleed: bool) -> Tuple[int, int]:
            sym_def = max(6, int(span_dim * 0.042))
            if is_full_bleed:
                return sym_def, sym_def
            lo_b = int(span_dim * 0.018)
            hi_b = int(span_dim * 0.088)
            # If one side found a normal border (1.8%..8.8%) and the opposite side jumped >1.7x deeper into an inner table/photo
            if lo_b <= d1 <= hi_b and d2 > d1 * 1.70:
                w_lo = max(0, int(d1 * 0.55) - min_in)
                w_hi = min(len(prof2), int(d1 * 1.55) - min_in)
                if w_hi > w_lo + 1:
                    sub = prof2[w_lo:w_hi]
                    if float(np.max(sub)) >= 6.0:
                        d2 = min_in + w_lo + int(np.argmax(sub))
                    else:
                        d2 = d1
                else:
                    d2 = d1
            elif lo_b <= d2 <= hi_b and d1 > d2 * 1.70:
                w_lo = max(0, int(d2 * 0.55) - min_in)
                w_hi = min(len(prof1), int(d2 * 1.55) - min_in)
                if w_hi > w_lo + 1:
                    sub = prof1[w_lo:w_hi]
                    if float(np.max(sub)) >= 6.0:
                        d1 = min_in + w_lo + int(np.argmax(sub))
                    else:
                        d1 = d2
                else:
                    d1 = d2
            elif d1 > hi_b and d2 > hi_b and max(d1, d2) > min(d1, d2) * 1.65:
                return sym_def, sym_def
            return d1, d2

        seg_l = grad_x[min_in_x:left_span]
        seg_r = grad_x[::-1][min_in_x:left_span]
        seg_t = grad_y[min_in_y:top_span]
        seg_b = grad_y[::-1][min_in_y:top_span]

        l_raw = _outermost_frame_edge(seg_l, min_in_x, int(cw * 0.045))
        r_raw = _outermost_frame_edge(seg_r, min_in_x, int(cw * 0.045))
        t_raw = _outermost_frame_edge(seg_t, min_in_y, int(ch * 0.045))
        b_raw = _outermost_frame_edge(seg_b, min_in_y, int(ch * 0.045))

        l_idx, r_idx = _pair_consistent(l_raw, r_raw, seg_l, seg_r, min_in_x, cw, lr_borderless)
        t_idx, b_idx = _pair_consistent(t_raw, b_raw, seg_t, seg_b, min_in_y, ch, tb_borderless)

        cal_cent_prior: Optional[dict] = None
        manual_cent_override_flag = bool(
            isinstance(card_meta, dict)
            and str(card_meta.get("Centering_Manual_Override") or "").strip().lower() == "true"
        )
        if side == "front" and not has_any_manual and not manual_cent_override_flag and isinstance(card_meta, dict):
            try:
                from Core.centering_calibration import (
                    get_calibrated_centering_prior,
                    snap_inner_insets_with_prior_on_crop,
                )

                _cm_set = str(card_meta.get("set_name") or card_meta.get("Set") or "").strip()
                _cm_sub = str(
                    card_meta.get("design_family")
                    or card_meta.get("subset")
                    or card_meta.get("Subset")
                    or card_meta.get("Subset_Parallel")
                    or "Base"
                ).strip()
                _cm_ori = "landscape" if cw > ch else "portrait"
                cal_cent_prior = get_calibrated_centering_prior(_cm_set, _cm_sub, _cm_ori)
                if isinstance(cal_cent_prior, dict):
                    l_idx, r_idx, t_idx, b_idx = snap_inner_insets_with_prior_on_crop(
                        arr, cal_cent_prior, tolerance_pct=0.025
                    )
                    borderless_det = False
                    inner_prior_applied = True
                    active_prior = cal_cent_prior
            except Exception:
                cal_cent_prior = None

        if (
            cal_cent_prior is None
            and isinstance(active_prior, dict)
            and isinstance(active_prior.get("inner_insets_norm"), list)
            and len(active_prior["inner_insets_norm"]) == 4
        ):
            p_l, p_r, p_t, p_b = [float(v) for v in active_prior["inner_insets_norm"]]

            def _apply_prior_inset(
                raw_idx: int,
                seg: np.ndarray,
                grad_axis: np.ndarray,
                min_in: int,
                dim: int,
                prior_frac: float,
                has_frame_line: bool,
                is_bl: bool,
            ) -> int:
                nonlocal inner_prior_applied
                seg_pk = float(np.max(seg)) if seg.size > 0 else 0.0
                is_ambiguous = (
                    seg_pk < 12.0
                    or is_bl
                    or (not has_frame_line)
                    or abs((raw_idx / float(max(1, dim))) - prior_frac) > 0.04
                )
                if not is_ambiguous:
                    return raw_idx
                band_lo = max(min_in, int(round((prior_frac - 0.025) * dim)))
                band_hi = min(max(band_lo + 1, int(dim * 0.25)), int(round((prior_frac + 0.025) * dim)))
                if band_hi > band_lo and band_hi <= len(grad_axis):
                    band_seg = grad_axis[band_lo:band_hi + 1]
                    if band_seg.size > 0 and float(np.max(band_seg)) >= 6.0:
                        inner_prior_applied = True
                        return band_lo + int(np.argmax(band_seg))
                inner_prior_applied = True
                return max(min_in, min(int(dim * 0.25), int(round(prior_frac * dim))))

            l_idx = _apply_prior_inset(l_idx, seg_l, grad_x, min_in_x, cw, p_l, has_lr_frame_line, lr_borderless)
            r_idx = _apply_prior_inset(r_idx, seg_r, grad_x[::-1], min_in_x, cw, p_r, has_lr_frame_line, lr_borderless)
            t_idx = _apply_prior_inset(t_idx, seg_t, grad_y, min_in_y, ch, p_t, has_tb_frame_line, tb_borderless)
            b_idx = _apply_prior_inset(b_idx, seg_b, grad_y[::-1], min_in_y, ch, p_b, has_tb_frame_line, tb_borderless)

        in_x1 = x1 + l_idx
        in_y1 = y1 + t_idx
        in_x2 = max(in_x1 + 10, x2 - r_idx)
        in_y2 = max(in_y1 + 10, y2 - b_idx)

    outer_rect = [
        round(x1 / float(iw), 4),
        round(y1 / float(ih), 4),
        round((x2 - x1) / float(iw), 4),
        round((y2 - y1) / float(ih), 4),
    ]
    inner_rect = [
        round(in_x1 / float(iw), 4),
        round(in_y1 / float(ih), 4),
        round((in_x2 - in_x1) / float(iw), 4),
        round((in_y2 - in_y1) / float(ih), 4),
    ]
    if not has_any_manual and "cal_cent_prior" in locals() and isinstance(cal_cent_prior, dict):
        try:
            from Core.centering_calibration import constrain_inner_box_with_prior

            inner_rect = list(constrain_inner_box_with_prior(outer_rect, inner_rect, cal_cent_prior, tolerance_pct=0.025))
        except Exception:
            pass
    # Single canonical centering calculation from the saved normalized outer & inner rects
    # so toolbar liveCentStats, diagnostics["centering"][side], notes_by_category, and CSV never diverge.
    canon_ratios = _compute_centering_from_norm_rects(outer_rect, inner_rect, iw=iw, ih=ih)
    lr_l = int(canon_ratios["lr_left"])
    lr_r = int(canon_ratios["lr_right"])
    tb_t = int(canon_ratios["tb_top"])
    tb_b = int(canon_ratios["tb_bottom"])
    sub_centering = float(canon_ratios["sub_centering"])
    ox, oy, ow, oh = outer_rect
    default_corners = {
        "tl": [ox, oy],
        "tr": [round(ox + ow, 4), oy],
        "bl": [ox, round(oy + oh, 4)],
        "br": [round(ox + ow, 4), round(oy + oh, 4)],
    }
    corner_prior_applied = False
    if (
        not isinstance(manual_corners, dict)
        and isinstance(active_prior, dict)
        and isinstance(active_prior.get("corner_insets_norm"), dict)
        and ow > 0.05
        and oh > 0.05
    ):
        c_ins = active_prior["corner_insets_norm"]
        if all(isinstance(c_ins.get(ck), (list, tuple)) and len(c_ins[ck]) == 2 for ck in ("tl", "tr", "bl", "br")):
            try:
                tl_dx, tl_dy = float(c_ins["tl"][0]), float(c_ins["tl"][1])
                tr_dx, tr_dy = float(c_ins["tr"][0]), float(c_ins["tr"][1])
                bl_dx, bl_dy = float(c_ins["bl"][0]), float(c_ins["bl"][1])
                br_dx, br_dy = float(c_ins["br"][0]), float(c_ins["br"][1])
                default_corners = {
                    "tl": [round(float(np.clip(ox + tl_dx * ow, 0.0, 1.0)), 4), round(float(np.clip(oy + tl_dy * oh, 0.0, 1.0)), 4)],
                    "tr": [round(float(np.clip((ox + ow) - tr_dx * ow, 0.0, 1.0)), 4), round(float(np.clip(oy + tr_dy * oh, 0.0, 1.0)), 4)],
                    "bl": [round(float(np.clip(ox + bl_dx * ow, 0.0, 1.0)), 4), round(float(np.clip((oy + oh) - bl_dy * oh, 0.0, 1.0)), 4)],
                    "br": [round(float(np.clip((ox + ow) - br_dx * ow, 0.0, 1.0)), 4), round(float(np.clip((oy + oh) - br_dy * oh, 0.0, 1.0)), 4)],
                }
                corner_prior_applied = True
            except Exception:
                corner_prior_applied = False
    if inv_matrix is not None and not isinstance(manual_corners, dict):
        for ck in ("tl", "tr", "bl", "br"):
            default_corners[ck] = _map_point_norm_inverse(default_corners[ck], iw, ih, inv_matrix)
    if isinstance(manual_corners, dict):
        for ck in ("tl", "tr", "bl", "br"):
            pt = manual_corners.get(ck)
            if isinstance(pt, (list, tuple)) and len(pt) == 2:
                default_corners[ck] = [round(float(np.clip(float(pt[0]), 0.0, 1.0)), 4), round(float(np.clip(float(pt[1]), 0.0, 1.0)), 4)]

    sleeve_det = bool(has_holder_margin or x1 >= 8 or y1 >= 8 or (iw - x2) >= 8 or (ih - y2) >= 8)

    card_ar = cw / float(max(1, ch))
    if manual_card_format in ("standard", "mini", "oversized", "non_standard"):
        card_fmt = manual_card_format
    elif isinstance(active_prior, dict) and active_prior.get("card_format") in ("standard", "mini", "oversized", "non_standard"):
        card_fmt = str(active_prior["card_format"])
        fmt_prior_applied = True
    elif (0.64 <= card_ar <= 0.79) or (1.26 <= card_ar <= 1.54):
        card_fmt = "standard"
    elif (0.49 <= card_ar <= 0.64) or (1.56 <= card_ar <= 1.94):
        card_fmt = "mini"
    else:
        card_fmt = "non_standard"

    em = edge_meta if isinstance(edge_meta, dict) else {}
    side_fields_applied: list[str] = []
    if not has_any_manual:
        if inner_prior_applied:
            side_fields_applied.append("inner_insets_norm")
        if em.get("prior_used") or ("outer_box" in (em.get("prior_fields_applied") or [])):
            side_fields_applied.append("outer_box")
        if corner_prior_applied:
            side_fields_applied.append("corner_insets")
        if fmt_prior_applied:
            side_fields_applied.append("card_format")
    prior_used = bool((not has_any_manual) and (len(side_fields_applied) > 0))
    prior_key = (
        (active_prior.get("prior_key") if isinstance(active_prior, dict) else em.get("prior_key"))
        if prior_used
        else None
    )
    prior_bucket = (
        (active_prior.get("bucket") if isinstance(active_prior, dict) else None)
        or prior_key
        or ""
    ) if prior_used else ""
    prior_sample_count = (
        int(
            (active_prior.get("prior_sample_count") or active_prior.get("sample_count") or 0)
            if isinstance(active_prior, dict)
            else (em.get("prior_sample_count") or 0)
        )
        if prior_used
        else 0
    )
    return {
        "outer_card_rect": outer_rect,
        "inner_frame_rect": inner_rect,
        "inner_design_rect": list(inner_rect),
        "corners": default_corners,
        "orientation": "landscape" if cw > ch else "portrait",
        "card_format": card_fmt,
        "skew_deg": round(float(np.clip(float(skew_deg or 0.0), -6.0, 6.0)), 2),
        **canon_ratios,
        "borderless_detected": borderless_det,
        "sleeve_detected": sleeve_det,
        "edge_confidence": em.get("edge_confidence"),
        "edge_inferred_side": em.get("edge_inferred_side"),
        "prior_used": prior_used,
        "prior_key": prior_key,
        "prior_sample_count": prior_sample_count,
        "prior_fields_applied": side_fields_applied,
        "learned_prior_applied": {
            "active": prior_used,
            "bucket": str(prior_bucket),
            "sample_count": prior_sample_count,
            "fields_applied": list(side_fields_applied),
        },
    }


def _compute_centering_from_norm_rects(
    outer_rect: list[float],
    inner_rect: list[float],
    iw: int = 1000,
    ih: int = 1400,
) -> dict:
    """
    Single canonical centering calculator from normalized `[x, y, w, h]` outer & inner rects.
    Matches UI `liveCentStats` (`max(0.001, ...)` in normalized [0, 1] coordinates) so
    canvas toolbar, right-side CENTERING panel, `notes_by_category.centering`, and CSV
    subgrades never diverge.
    """
    ox, oy, ow, oh = [float(v) for v in outer_rect]
    ix, iy, inw, inh = [float(v) for v in inner_rect]

    l_norm = max(0.001, ix - ox)
    r_norm = max(0.001, (ox + ow) - (ix + inw))
    t_norm = max(0.001, iy - oy)
    b_norm = max(0.001, (oy + oh) - (iy + inh))

    lr_l = int(np.clip(int(round((l_norm / (l_norm + r_norm)) * 100.0)), 32, 68))
    lr_r = 100 - lr_l
    tb_t = int(np.clip(int(round((t_norm / (t_norm + b_norm)) * 100.0)), 32, 68))
    tb_b = 100 - tb_t

    worst_axis = max(lr_l, lr_r, tb_t, tb_b)
    if worst_axis <= 53:
        sub_centering = 10.0
    elif worst_axis <= 55:
        sub_centering = 9.5
    elif worst_axis <= 60:
        sub_centering = 9.0
    elif worst_axis <= 65:
        sub_centering = 8.5
    elif worst_axis <= 70:
        sub_centering = 8.0
    elif worst_axis <= 75:
        sub_centering = 7.0
    else:
        sub_centering = 6.0

    return {
        "lr_ratio": [lr_l, lr_r],
        "tb_ratio": [tb_t, tb_b],
        "lr_text": f"{lr_l}/{lr_r}",
        "tb_text": f"{tb_t}/{tb_b}",
        "lr": f"{lr_l}/{lr_r}",
        "tb": f"{tb_t}/{tb_b}",
        "left_pct": lr_l,
        "right_pct": lr_r,
        "top_pct": tb_t,
        "bottom_pct": tb_b,
        "lr_left": lr_l,
        "lr_right": lr_r,
        "tb_top": tb_t,
        "tb_bottom": tb_b,
        "centering_subgrade": sub_centering,
        "sub_centering": sub_centering,
    }


def _centering_subgrade_from_ratios(lr_l: int, lr_r: int, tb_t: int, tb_b: int) -> float:
    worst_axis = max(int(lr_l), int(lr_r), int(tb_t), int(tb_b))
    if worst_axis <= 53:
        return 10.0
    if worst_axis <= 55:
        return 9.5
    if worst_axis <= 60:
        return 9.0
    if worst_axis <= 65:
        return 8.5
    if worst_axis <= 70:
        return 8.0
    if worst_axis <= 75:
        return 7.0
    return 6.0


def _sync_side_centering_fields(side_cent: Optional[dict], iw: int = 1000, ih: int = 1400) -> dict:
    """
    Canonicalizes and synchronizes all centering fields (`lr_left`, `lr_right`, `lr`,
    `lr_text`, `lr_ratio`, `left_pct`, `right_pct`, `tb_top`, `tb_bottom`, `tb`,
    `tb_text`, `tb_ratio`, `top_pct`, `bottom_pct`, `sub_centering`, `centering_subgrade`)
    inside a single `diagnostics["centering"][side]` dict from `outer_card_rect` &
    `inner_frame_rect` whenever both are present.
    """
    sc = dict(side_cent) if isinstance(side_cent, dict) else {}
    outer_r = sc.get("outer_card_rect")
    inner_r = sc.get("inner_frame_rect") if isinstance(sc.get("inner_frame_rect"), (list, tuple)) else sc.get("inner_design_rect")
    if (
        isinstance(outer_r, (list, tuple)) and len(outer_r) == 4
        and isinstance(inner_r, (list, tuple)) and len(inner_r) == 4
    ):
        clean_outer = [round(float(v), 4) for v in outer_r]
        clean_inner = [round(float(v), 4) for v in inner_r]
        sc["outer_card_rect"] = clean_outer
        sc["inner_frame_rect"] = clean_inner
        sc["inner_design_rect"] = list(clean_inner)
        sc.update(_compute_centering_from_norm_rects(clean_outer, clean_inner, iw=iw, ih=ih))
        return sc

    lr_l = int(np.clip(int(sc.get("lr_left", sc.get("left_pct", 50))), 32, 68))
    lr_r = 100 - lr_l
    tb_t = int(np.clip(int(sc.get("tb_top", sc.get("top_pct", 50))), 32, 68))
    tb_b = 100 - tb_t
    sub_c = _centering_subgrade_from_ratios(lr_l, lr_r, tb_t, tb_b)
    sc.update({
        "lr_ratio": [lr_l, lr_r],
        "tb_ratio": [tb_t, tb_b],
        "lr_text": f"{lr_l}/{lr_r}",
        "tb_text": f"{tb_t}/{tb_b}",
        "lr": f"{lr_l}/{lr_r}",
        "tb": f"{tb_t}/{tb_b}",
        "left_pct": lr_l,
        "right_pct": lr_r,
        "top_pct": tb_t,
        "bottom_pct": tb_b,
        "lr_left": lr_l,
        "lr_right": lr_r,
        "tb_top": tb_t,
        "tb_bottom": tb_b,
        "centering_subgrade": sub_c,
        "sub_centering": sub_c,
    })
    return sc


def redetect_inner_box_from_outer(
    img: Image.Image,
    outer_card_rect: list[float],
    card_size: str = "standard",
) -> dict:
    """
    Analyzes strictly inside the user-provided normalized `outer_card_rect` (`[ox, oy, ow, oh]`)
    to locate `inner_design_rect` (also aliased as `inner_frame_rect`) and computes live
    centering ratios WITHOUT altering `outer_card_rect`.
    """
    if not (isinstance(outer_card_rect, (list, tuple)) and len(outer_card_rect) == 4):
        raise ValueError("outer_card_rect must be a 4-element normalized [ox, oy, ow, oh] list.")

    rgb_im = img.convert("RGB") if img.mode != "RGB" else img
    iw, ih = max(40, int(rgb_im.width)), max(40, int(rgb_im.height))

    ox = float(np.clip(float(outer_card_rect[0]), 0.0, 0.95))
    oy = float(np.clip(float(outer_card_rect[1]), 0.0, 0.95))
    ow = float(np.clip(float(outer_card_rect[2]), 0.05, 1.0 - ox))
    oh = float(np.clip(float(outer_card_rect[3]), 0.05, 1.0 - oy))
    clean_outer = [round(ox, 4), round(oy, 4), round(ow, 4), round(oh, 4)]

    x1 = max(0, min(iw - 40, int(round(ox * iw))))
    y1 = max(0, min(ih - 40, int(round(oy * ih))))
    x2 = max(x1 + 40, min(iw, int(round((ox + ow) * iw))))
    y2 = max(y1 + 40, min(ih, int(round((oy + oh) * ih))))

    sz_clean = str(card_size or "standard").strip().lower()
    fmt_hint = sz_clean if sz_clean in ("standard", "mini", "oversized", "non_standard") else None

    cent = _measure_side_centering(
        rgb_im,
        (x1, y1, x2, y2),
        manual_outer_rect=clean_outer,
        manual_inner_rect=None,
        manual_card_format=fmt_hint,
    )

    raw_inner = cent.get("inner_frame_rect") or [
        round(ox + ow * 0.05, 4),
        round(oy + oh * 0.05, 4),
        round(ow * 0.90, 4),
        round(oh * 0.90, 4),
    ]
    # Guarantee strict containment inside clean_outer without altering clean_outer
    ix = float(np.clip(float(raw_inner[0]), clean_outer[0] + 0.002, clean_outer[0] + clean_outer[2] - 0.02))
    iy = float(np.clip(float(raw_inner[1]), clean_outer[1] + 0.002, clean_outer[1] + clean_outer[3] - 0.02))
    inw = float(np.clip(float(raw_inner[2]), 0.015, (clean_outer[0] + clean_outer[2]) - ix - 0.002))
    inh = float(np.clip(float(raw_inner[3]), 0.015, (clean_outer[1] + clean_outer[3]) - iy - 0.002))
    clean_inner = [round(ix, 4), round(iy, 4), round(inw, 4), round(inh, 4)]

    ratios = _compute_centering_from_norm_rects(clean_outer, clean_inner, iw=iw, ih=ih)
    return {
        "outer_card_rect": list(clean_outer),
        "inner_design_rect": list(clean_inner),
        "inner_frame_rect": list(clean_inner),
        **ratios,
        "borderless_detected": bool(cent.get("borderless_detected", False)),
        "card_format": cent.get("card_format", fmt_hint or "standard"),
        "orientation": cent.get("orientation", "landscape" if (x2 - x1) > (y2 - y1) else "portrait"),
    }


def get_grading_diagnostics_path(
    sku: str = "",
    target_type: str = "inventory",
    batch_name: str = "",
    front_file: str = "",
) -> Path:
    """
    Returns the canonical JSON sidecar path under `Cache/Grading_Diagnostics/`.
    For uncommitted batches (`target_type == 'batch'`), namespaces by batch + front stem
    when SKU is blank or when batch context is provided to prevent cross-batch collisions.
    """
    CACHE_GRADING_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
    sku_clean = sanitize_filename_part(str(sku or "").strip())
    if str(target_type).lower() == "batch":
        b_clean = sanitize_filename_part(str(batch_name or "batch").strip())
        stem_clean = sanitize_filename_part(Path(str(front_file or "")).stem) if front_file else ""
        key_part = sku_clean or stem_clean or "card"
        if not sku_clean or stem_clean:
            fname = f"batch_{b_clean}_{stem_clean or key_part}.json"
        else:
            fname = f"batch_{b_clean}_{key_part}.json"
        return CACHE_GRADING_DIAGNOSTICS_DIR / fname
    return CACHE_GRADING_DIAGNOSTICS_DIR / f"{sku_clean or 'unknown_sku'}.json"


def load_grading_diagnostics(diag_path: Path) -> Optional[dict]:
    if not diag_path or not diag_path.exists():
        return None
    try:
        data = json.loads(diag_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_grading_diagnostics(diag_path: Path, data: dict) -> Path:
    CACHE_GRADING_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(diag_path, json.dumps(data, indent=2, ensure_ascii=False))
    return diag_path


def _default_side_transform_state() -> dict:
    return {
        "coarse_rot_deg": 0,
        "straighten_deg": 0.0,
        "crop_mode": "none",
        "manual_crop_box_norm": None,
        "expand_manual_border": True,
    }


def _default_transform_state() -> dict:
    return {
        "front": _default_side_transform_state(),
        "back": _default_side_transform_state(),
    }


def _normalize_coarse_rot_deg(val: Any) -> int:
    try:
        deg = int(round(float(val or 0))) % 360
    except Exception:
        return 0
    best = min((0, 90, 180, 270), key=lambda cand: min(abs(deg - cand), 360 - abs(deg - cand)))
    return int(best) % 360


def _normalize_side_transform_state(raw: Any) -> dict:
    st = _default_side_transform_state()
    if not isinstance(raw, dict):
        return st
    if "coarse_rot_deg" in raw and raw.get("coarse_rot_deg") is not None:
        st["coarse_rot_deg"] = _normalize_coarse_rot_deg(raw.get("coarse_rot_deg"))
    if "straighten_deg" in raw and raw.get("straighten_deg") is not None:
        try:
            st["straighten_deg"] = round(float(np.clip(float(raw.get("straighten_deg") or 0.0), -15.0, 15.0)), 2)
        except Exception:
            st["straighten_deg"] = 0.0
    cm = str(raw.get("crop_mode") or "none").strip().lower()
    st["crop_mode"] = cm if cm in ("none", "auto", "manual") else "none"
    mcb = raw.get("manual_crop_box_norm")
    if isinstance(mcb, (list, tuple)) and len(mcb) == 4:
        try:
            x1, y1, x2, y2 = [round(float(v), 4) for v in mcb]
            if x2 > x1 + 0.01 and y2 > y1 + 0.01:
                st["manual_crop_box_norm"] = [x1, y1, x2, y2]
        except Exception:
            st["manual_crop_box_norm"] = None
    if "expand_manual_border" in raw:
        st["expand_manual_border"] = bool(raw.get("expand_manual_border", True))
    return st


def _normalize_transform_state(raw: Any) -> dict:
    ts = raw if isinstance(raw, dict) else {}
    return {
        "front": _normalize_side_transform_state(ts.get("front")),
        "back": _normalize_side_transform_state(ts.get("back")),
    }


def _default_grading_overrides() -> dict:
    return {
        "dismissed_defect_ids": [],
        "manual_defects": [],
        "sleeve_inset_pct": 0.0,
        "light_border_mode": False,
        "subgrade_overrides": {},
        "manual_geometry": {},
    }


def recompute_grades_from_diagnostics(
    diag: dict,
    overrides: Optional[dict] = None,
) -> tuple[dict, dict]:
    """
    Deterministically recomputes all 4 subgrades, PSA/BGS estimates, structured
    `notes_by_category`, and CSV `Grading_Notes` from a diagnostic sidecar + overrides.
    """
    out_diag = json.loads(json.dumps(diag))
    ov = _default_grading_overrides()
    if isinstance(diag.get("overrides"), dict):
        ov.update(diag["overrides"])
    if isinstance(overrides, dict):
        ov.update(overrides)
    ov["dismissed_defect_ids"] = [str(x).strip() for x in (ov.get("dismissed_defect_ids") or []) if str(x).strip()]
    ov["manual_defects"] = [m for m in (ov.get("manual_defects") or []) if isinstance(m, dict)]
    ov["sleeve_inset_pct"] = round(float(ov.get("sleeve_inset_pct") or 0.0), 4)
    ov["light_border_mode"] = bool(ov.get("light_border_mode", False))
    ov["subgrade_overrides"] = dict(ov.get("subgrade_overrides") or {})
    ov["manual_geometry"] = dict(ov.get("manual_geometry") or {})
    out_diag["overrides"] = ov
    out_diag["transform_state"] = _normalize_transform_state(out_diag.get("transform_state"))

    dismissed_set = set(ov["dismissed_defect_ids"])
    raw_defects = list(out_diag.get("raw_confirmed_defects") or out_diag.get("confirmed_defects") or [])
    active_defects = [d for d in raw_defects if str(d.get("id") or "") not in dismissed_set]
    for md in ov["manual_defects"]:
        if str(md.get("id") or "") not in dismissed_set:
            active_defects.append(md)
    out_diag["confirmed_defects"] = active_defects

    src_imgs = out_diag.get("source_images") if isinstance(out_diag.get("source_images"), dict) else {}
    f_sz = src_imgs.get("front_size") if isinstance(src_imgs.get("front_size"), (list, tuple)) and len(src_imgs.get("front_size")) == 2 else (1000, 1400)
    b_sz = src_imgs.get("back_size") if isinstance(src_imgs.get("back_size"), (list, tuple)) and len(src_imgs.get("back_size")) == 2 else (1000, 1400)

    centering = out_diag.get("centering") or {}
    f_cent = _sync_side_centering_fields(centering.get("front"), iw=int(f_sz[0]), ih=int(f_sz[1]))
    b_cent = _sync_side_centering_fields(centering.get("back"), iw=int(b_sz[0]), ih=int(b_sz[1]))
    out_diag["centering"] = {"front": f_cent, "back": b_cent}

    lr_l = int(f_cent.get("lr_left", 50))
    lr_r = int(f_cent.get("lr_right", 50))
    tb_t = int(f_cent.get("tb_top", 50))
    tb_b = int(f_cent.get("tb_bottom", 50))
    sub_centering = float(f_cent.get("sub_centering", 10.0))
    # Back centering guardrail: PSA/BGS allow ~75/25 on the back for Gem Mint/Mint
    b_worst = max(int(b_cent.get("lr_left", 50)), int(b_cent.get("lr_right", 50)), int(b_cent.get("tb_top", 50)), int(b_cent.get("tb_bottom", 50)))
    if b_worst > 80 and sub_centering > 8.5:
        sub_centering = 8.5
    elif b_worst > 75 and sub_centering > 9.0:
        sub_centering = 9.0

    surf_pen = sum(float(d.get("penalty", d.get("severity", 0.5))) for d in active_defects if str(d.get("category") or d.get("target") or "surface") == "surface")
    corn_pen = sum(float(d.get("penalty", d.get("severity", 0.5))) for d in active_defects if str(d.get("category") or d.get("target") or "") == "corners")
    edge_pen = sum(float(d.get("penalty", d.get("severity", 0.5))) for d in active_defects if str(d.get("category") or d.get("target") or "") == "edges")

    fallback_subs = out_diag.get("_fallback_subgrades") or {}
    if out_diag.get("_used_fallback_heuristics"):
        sub_corners = float(fallback_subs.get("corners", 9.5))
        sub_edges = float(fallback_subs.get("edges", 9.5))
        sub_surface = float(fallback_subs.get("surface", 9.5))
        if active_defects:
            sub_corners = min(sub_corners, _round_half_grade(9.5 - min(4.0, corn_pen), 5.0, 10.0))
            sub_edges = min(sub_edges, _round_half_grade(9.5 - min(4.0, edge_pen), 5.0, 10.0))
            sub_surface = min(sub_surface, _round_half_grade(9.5 - min(4.0, surf_pen), 5.0, 10.0))
    else:
        sub_corners = _round_half_grade(9.5 - min(4.0, corn_pen), 5.0, 10.0)
        sub_edges = _round_half_grade(9.5 - min(4.0, edge_pen), 5.0, 10.0)
        sub_surface = _round_half_grade(9.5 - min(4.0, surf_pen), 5.0, 10.0)

    sub_ov = ov["subgrade_overrides"]
    if "centering" in sub_ov and sub_ov["centering"] is not None:
        sub_centering = _round_half_grade(float(sub_ov["centering"]), 1.0, 10.0)
    if "corners" in sub_ov and sub_ov["corners"] is not None:
        sub_corners = _round_half_grade(float(sub_ov["corners"]), 1.0, 10.0)
    if "edges" in sub_ov and sub_ov["edges"] is not None:
        sub_edges = _round_half_grade(float(sub_ov["edges"]), 1.0, 10.0)
    if "surface" in sub_ov and sub_ov["surface"] is not None:
        sub_surface = _round_half_grade(float(sub_ov["surface"]), 1.0, 10.0)

    subs = sorted([sub_centering, sub_corners, sub_edges, sub_surface])
    min_sub = subs[0]
    avg_sub = float(np.mean(subs))
    raw_bgs = min(avg_sub, min_sub + 1.0)
    est_bgs = _round_half_grade(raw_bgs, 1.0, 10.0)

    if est_bgs >= 9.5 and sub_centering >= 9.5 and min_sub >= 9.0:
        est_psa = 10.0
    elif est_bgs >= 9.0:
        est_psa = 9.0
    else:
        est_psa = est_bgs

    overridden_cats = {k for k, v in sub_ov.items() if v is not None}
    ceiling_defects = [
        d for d in active_defects
        if str(d.get("category") or d.get("target") or "") not in overridden_cats
    ]
    num_defects = len(ceiling_defects)
    total_penalty = float(sum(float(d.get("penalty", d.get("severity", 0.5))) for d in ceiling_defects))
    has_heavy_structural = any(str(d.get("type") or "") in ("corner_crease", "edge_tear") for d in ceiling_defects)

    if num_defects >= 1:
        est_psa = min(est_psa, 9.0)
        est_bgs = min(est_bgs, 9.5)
    if num_defects >= 3 or total_penalty >= 1.5:
        est_psa = min(est_psa, 8.0)
        est_bgs = min(est_bgs, 8.5)
    if has_heavy_structural or total_penalty >= 2.5:
        est_psa = min(est_psa, 7.0)
        est_bgs = min(est_bgs, 7.5)

    def _tier_for_grade(val: float) -> str:
        if val >= 10.0:
            return "Gem Mint"
        if val >= 9.0:
            return "Mint"
        if val >= 8.0:
            return "NM-MT"
        if val >= 7.0:
            return "NM"
        return "EX-MT"

    psa_tier_lbl = _tier_for_grade(est_psa)
    bgs_tier_lbl = _tier_for_grade(est_bgs)
    tier_lbl = psa_tier_lbl
    sub_map = {
        "centering": sub_centering,
        "corners": sub_corners,
        "edges": sub_edges,
        "surface": sub_surface,
    }
    out_diag["grades"] = {
        "psa": {"overall": est_psa, "tier": psa_tier_lbl, "subgrades": dict(sub_map)},
        "bgs": {"overall": est_bgs, "tier": bgs_tier_lbl, "subgrades": dict(sub_map)},
    }

    # Build structured 4-box notes + concise CSV Grading_Notes
    f_lr_str = f_cent.get("lr", f"{lr_l}/{lr_r}")
    f_tb_str = f_cent.get("tb", f"{tb_t}/{tb_b}")
    b_lr_str = b_cent.get("lr", "50/50")
    b_tb_str = b_cent.get("tb", "50/50")
    cent_note = f"Front {f_lr_str} L/R, {f_tb_str} T/B | Back {b_lr_str} L/R, {b_tb_str} T/B"
    if f_cent.get("sleeve_detected"):
        cent_note += " (sleeve/holder margin detected)"
    borderless_mode_note = str(f_cent.get("centering_mode_note") or "").strip()
    if f_cent.get("borderless_dual_anchor") and not borderless_mode_note:
        borderless_mode_note = "Centering: Anchor+Back (Borderless)"
    if borderless_mode_note:
        cent_note += f" | {borderless_mode_note}"

    def _cat_note(cat: str, empty_msg: str) -> str:
        items = [d for d in active_defects if str(d.get("category") or d.get("target") or "") == cat]
        if not items:
            return empty_msg
        return "; ".join(f"{d.get('label', d.get('type', 'defect'))} (-{float(d.get('penalty', d.get('severity', 0.5))):.1f})" for d in items[:4])

    advisories: list[str] = []
    art_warn = str(out_diag.get("_artifact_warning") or "").strip()
    if art_warn:
        advisories.append(art_warn)
    if dismissed_set:
        advisories.append(f"{len(dismissed_set)} false-positive item(s) dismissed by user")
    if ov["sleeve_inset_pct"] > 0:
        advisories.append(f"Centering inset +{ov['sleeve_inset_pct']*100:.1f}% past sleeve rim")
    if ov["light_border_mode"]:
        advisories.append("Light-border whitening guard active")

    out_diag["notes_by_category"] = {
        "centering": cent_note,
        "corners": _cat_note("corners", "Sharp corners — no whitening or softness detected"),
        "edges": _cat_note("edges", "Clean edges — no chipping or wear detected"),
        "surface": _cat_note("surface", "Clean surface — no scratches, print lines, or dimples detected"),
        "advisories": advisories,
    }

    notes_list = [f"{tier_lbl} tier"]
    if borderless_mode_note:
        notes_list.append(borderless_mode_note)
    if abs(lr_l - 50) >= 6:
        shift_dir = "left (wider right border)" if lr_l < 50 else "right (wider left border)"
        notes_list.append(f"Centering: Front L/R shifted {shift_dir} ({lr_l}/{lr_r})")
    if abs(tb_t - 50) >= 6:
        shift_tb = "up (wider bottom border)" if tb_t < 50 else "down (wider top border)"
        notes_list.append(f"Centering: Front T/B shifted {shift_tb} ({tb_t}/{tb_b})")
    for d in active_defects[:6]:
        tgt = str(d.get("category") or d.get("target") or "surface").capitalize()
        notes_list.append(f"{tgt}: {d.get('label', d.get('type', 'defect'))} (-{float(d.get('penalty', d.get('severity', 0.5))):.1f})")
    if art_warn:
        notes_list.append(art_warn)
    if len(notes_list) == 1:
        notes_list.append(f"Sharp corners & clean surface ({lr_l}/{lr_r} L/R, {tb_t}/{tb_b} T/B)")

    csv_grade = {
        "Centering_LR": f"{lr_l}/{lr_r}",
        "Centering_TB": f"{tb_t}/{tb_b}",
        "Sub_Centering": f"{sub_centering:.1f}",
        "Sub_Corners": f"{sub_corners:.1f}",
        "Sub_Edges": f"{sub_edges:.1f}",
        "Sub_Surface": f"{sub_surface:.1f}",
        "Est_Grade": f"{est_bgs:.1f}",
        "Est_PSA": f"{est_psa:.1f}",
        "Est_BGS": f"{est_bgs:.1f}",
        "Grading_Notes": " | ".join(notes_list),
    }
    out_diag["updated_at"] = datetime.now().isoformat(timespec="seconds")
    return csv_grade, out_diag


def _save_card_image_preserving_format(
    img: Image.Image,
    target_path: Path | str,
    jpeg_quality: int = 94,
) -> None:
    """
    Atomically saves a card image preserving lossless PNG format for `.png` files
    and high-quality JPEG for `.jpg`/`.jpeg` files.
    """
    p_obj = Path(target_path)
    p_obj.parent.mkdir(parents=True, exist_ok=True)
    is_png = p_obj.suffix.lower() == ".png"
    tmp_p = p_obj.with_name(f".{p_obj.name}.{os.getpid()}.tmp")
    try:
        if is_png:
            img.save(tmp_p, format="PNG", compress_level=1, optimize=False)
        else:
            img.save(tmp_p, format="JPEG", quality=jpeg_quality)
        os.replace(str(tmp_p), str(p_obj))
    except Exception:
        if tmp_p.exists():
            try:
                tmp_p.unlink()
            except Exception:
                pass
        raise


# Stage-2 CPU-only polish/pre-grade threads (`slot_polish_1..2`) mark themselves via this TLS flag so
# `estimate_card_pregrade` never opens a DirectML/ONNX GPU session (keeps the RX 9070 XT free for DINOv2).
_STAGE2_CPU_TLS = threading.local()


def is_stage2_cpu_only_thread() -> bool:
    return bool(getattr(_STAGE2_CPU_TLS, "cpu_only", False))


class stage2_cpu_only_context:
    """Context manager forcing CPU-only grading (no ONNX anomaly / GPU slot claims) on the current thread."""

    def __enter__(self):
        self._prev = is_stage2_cpu_only_thread()
        _STAGE2_CPU_TLS.cpu_only = True
        return self

    def __exit__(self, *_exc):
        _STAGE2_CPU_TLS.cpu_only = self._prev
        return False


def _derive_corners_filename(front_name: str) -> str:
    """Derives the companion `_C.jpg` filename from a `_F.jpg`, `_F.jpeg`, or `_F.png` filename."""
    s = str(front_name or "").strip()
    m = re.match(r"^(.*)_F\.(jpg|jpeg|png)$", s, flags=re.IGNORECASE)
    if m:
        return f"{m.group(1)}_C.jpg"
    p = Path(s)
    return f"{p.stem}_C.jpg" if p.stem else "corners_C.jpg"


def _load_batch_geometry_for_sku(batch_dir: Path | str, sku: str) -> Optional[dict]:
    """Loads per-SKU `batch_geometry` from `<batch_dir>/batch_geometry_manifest.json` if present."""
    sku_s = str(sku or "").strip()
    if not sku_s:
        return None
    man_p = Path(batch_dir) / "batch_geometry_manifest.json"
    if not man_p.exists():
        return None
    try:
        data = json.loads(man_p.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            entry = data.get(sku_s)
            if isinstance(entry, dict):
                return entry
    except Exception:
        pass
    return None


def estimate_card_pregrade(
    front_img: Image.Image,
    back_img: Image.Image,
    front_box: Optional[tuple[int, int, int, int]] = None,
    back_box: Optional[tuple[int, int, int, int]] = None,
    front_patch_tokens: Optional[np.ndarray] = None,
    back_patch_tokens: Optional[np.ndarray] = None,
    overrides: Optional[dict] = None,
    return_diagnostics: bool = False,
    diagnostics_path: Optional[Path] = None,
    sku: str = "",
    front_file: str = "",
    back_file: str = "",
    source_images_meta: Optional[dict] = None,
    card_meta: Optional[dict] = None,
    batch_geometry: Optional[dict] = None,
) -> dict | tuple[dict, dict]:
    ov = _default_grading_overrides()
    if isinstance(overrides, dict):
        ov.update(overrides)
    sleeve_inset = float(ov.get("sleeve_inset_pct") or 0.0)
    man_geom = ov.get("manual_geometry") if isinstance(ov.get("manual_geometry"), dict) else {}
    fg = man_geom.get("front") if isinstance(man_geom.get("front"), dict) else {}
    bg = man_geom.get("back") if isinstance(man_geom.get("back"), dict) else {}

    front_has_manual = bool(fg.get("outer_card_rect") or fg.get("inner_frame_rect") or fg.get("corners") or fg.get("card_format"))
    back_has_manual = bool(bg.get("outer_card_rect") or bg.get("inner_frame_rect") or bg.get("corners") or bg.get("card_format"))
    front_has_manual_outer = bool(fg.get("outer_card_rect") or fg.get("corners"))
    back_has_manual_outer = bool(bg.get("outer_card_rect") or bg.get("corners"))
    front_prior: Optional[dict] = None
    back_prior: Optional[dict] = None
    if isinstance(card_meta, dict):
        _sn = str(card_meta.get("set_name") or card_meta.get("Set") or "").strip()
        _sb = str(card_meta.get("subset") or card_meta.get("Subset") or "").strip()
        if not front_has_manual:
            front_prior = lookup_learned_prior(_sn, _sb, side="front")
        if not back_has_manual:
            back_prior = lookup_learned_prior(_sn, _sb, side="back")

    # Apply learned holder/defect exclusion priors (only when not explicitly overridden on this card)
    holder_defect_exclusions_applied = False
    _active_flag_priors = [
        p for p in (front_prior, back_prior)
        if isinstance(p, dict) and bool(p.get("active"))
    ]
    for _fp in _active_flag_priors:
        if sleeve_inset <= 0.0 and _fp.get("sleeve_inset_pct") is not None:
            try:
                _p_ins = float(_fp["sleeve_inset_pct"])
                if _p_ins > 0.0:
                    sleeve_inset = round(float(np.clip(_p_ins, 0.0, 0.12)), 4)
                    ov["sleeve_inset_pct"] = sleeve_inset
                    holder_defect_exclusions_applied = True
            except Exception:
                pass
        if (not bool(ov.get("light_border_mode"))) and bool(_fp.get("light_border_mode")):
            ov["light_border_mode"] = True
            holder_defect_exclusions_applied = True
        if bool(_fp.get("holder_edge_false_positive")) or bool(_fp.get("ignored_defect_regions")):
            holder_defect_exclusions_applied = True

    def _box_from_norm(rect_norm, im: Image.Image) -> Optional[tuple[int, int, int, int]]:
        if not (isinstance(rect_norm, list) and len(rect_norm) == 4):
            return None
        iw, ih = im.size
        ox, oy, ow, oh = [float(v) for v in rect_norm]
        x1 = max(0, min(iw - 40, int(round(ox * iw))))
        y1 = max(0, min(ih - 40, int(round(oy * ih))))
        x2 = max(x1 + 40, min(iw, int(round((ox + ow) * iw))))
        y2 = max(y1 + 40, min(ih, int(round((oy + oh) * ih))))
        return (x1, y1, x2, y2)

    def _resolve_batch_side_box(side_dict: Any, im: Image.Image) -> tuple[Optional[tuple[int, int, int, int]], Optional[dict]]:
        if not isinstance(side_dict, dict):
            return None, None
        iw, ih = im.size
        img_sz = side_dict.get("image_size")
        if isinstance(img_sz, (list, tuple)) and len(img_sz) == 2:
            try:
                if abs(int(img_sz[0]) - iw) > 2 or abs(int(img_sz[1]) - ih) > 2:
                    return None, None
            except Exception:
                return None, None
        box_px = side_dict.get("outer_card_box_px")
        resolved_box: Optional[tuple[int, int, int, int]] = None
        if isinstance(box_px, (list, tuple)) and len(box_px) == 4:
            try:
                bx1, by1, bx2, by2 = [int(round(float(v))) for v in box_px]
                bx1 = max(0, min(iw - 40, bx1))
                by1 = max(0, min(ih - 40, by1))
                bx2 = max(bx1 + 40, min(iw, bx2))
                by2 = max(by1 + 40, min(ih, by2))
                if (bx2 - bx1) >= 40 and (by2 - by1) >= 40:
                    resolved_box = (bx1, by1, bx2, by2)
            except Exception:
                resolved_box = None
        if resolved_box is None:
            resolved_box = _box_from_norm(side_dict.get("outer_card_rect"), im)
        if resolved_box is None:
            return None, None
        em = {
            "edge_confidence": side_dict.get("edge_confidence"),
            "edge_inferred_side": side_dict.get("edge_inferred_side"),
            "edge_solver_used": bool(side_dict.get("edge_solver_used", False)),
            "card_format": side_dict.get("card_format"),
        }
        return resolved_box, em

    bg_front_dict = batch_geometry.get("front") if isinstance(batch_geometry, dict) and isinstance(batch_geometry.get("front"), dict) else None
    bg_back_dict = batch_geometry.get("back") if isinstance(batch_geometry, dict) and isinstance(batch_geometry.get("back"), dict) else None
    bg_front_box, bg_front_em = _resolve_batch_side_box(bg_front_dict, front_img)
    bg_back_box, bg_back_em = _resolve_batch_side_box(bg_back_dict, back_img)

    front_edge_meta: Optional[dict] = None
    back_edge_meta: Optional[dict] = None

    # Precedence per side: overrides.manual_geometry > batch_geometry > live detect_physical_card_box
    if front_has_manual_outer:
        front_geom_source = "manual_override"
        if front_box is None:
            man_f_box = _box_from_norm(fg.get("outer_card_rect"), front_img)
            if man_f_box is not None:
                front_box = man_f_box
            elif isinstance(fg.get("corners"), dict):
                xs_c = [float(fg["corners"][k][0]) for k in ("tl", "tr", "bl", "br") if k in fg["corners"]]
                ys_c = [float(fg["corners"][k][1]) for k in ("tl", "tr", "bl", "br") if k in fg["corners"]]
                if len(xs_c) == 4 and len(ys_c) == 4:
                    front_box = _box_from_norm([min(xs_c), min(ys_c), max(xs_c) - min(xs_c), max(ys_c) - min(ys_c)], front_img)
            if front_box is None:
                front_box, front_edge_meta = detect_physical_card_box(
                    front_img, return_meta=True, card_meta=card_meta, side="front", learned_prior=front_prior
                )
    elif bg_front_box is not None:
        front_geom_source = "batch_geometry"
        if front_box is None:
            front_box = bg_front_box
        front_edge_meta = bg_front_em
    else:
        front_geom_source = "live_detection"
        if front_box is None:
            front_box, front_edge_meta = detect_physical_card_box(
                front_img, return_meta=True, card_meta=card_meta, side="front", learned_prior=front_prior
            )

    if back_has_manual_outer:
        back_geom_source = "manual_override"
        if back_box is None:
            man_b_box = _box_from_norm(bg.get("outer_card_rect"), back_img)
            if man_b_box is not None:
                back_box = man_b_box
            elif isinstance(bg.get("corners"), dict):
                xs_c = [float(bg["corners"][k][0]) for k in ("tl", "tr", "bl", "br") if k in bg["corners"]]
                ys_c = [float(bg["corners"][k][1]) for k in ("tl", "tr", "bl", "br") if k in bg["corners"]]
                if len(xs_c) == 4 and len(ys_c) == 4:
                    back_box = _box_from_norm([min(xs_c), min(ys_c), max(xs_c) - min(xs_c), max(ys_c) - min(ys_c)], back_img)
            if back_box is None:
                back_box, back_edge_meta = detect_physical_card_box(
                    back_img, return_meta=True, card_meta=card_meta, side="back", learned_prior=back_prior
                )
    elif bg_back_box is not None:
        back_geom_source = "batch_geometry"
        if back_box is None:
            back_box = bg_back_box
        back_edge_meta = bg_back_em
    else:
        back_geom_source = "live_detection"
        if back_box is None:
            back_box, back_edge_meta = detect_physical_card_box(
                back_img, return_meta=True, card_meta=card_meta, side="back", learned_prior=back_prior
            )

    # Skew resolution: NEVER double-deskew when batch_geometry already applied deskew!
    front_manual_skew = fg.get("skew_deg") is not None
    if front_manual_skew:
        front_skew = round(float(np.clip(float(fg.get("skew_deg")), -6.0, 6.0)), 2)
    elif front_geom_source == "batch_geometry" and isinstance(bg_front_dict, dict) and bool(bg_front_dict.get("deskew_applied")):
        front_skew = round(float(np.clip(float(bg_front_dict.get("residual_skew_deg") or 0.0), -6.0, 6.0)), 2)
    else:
        front_skew = estimate_card_skew_deg(front_img, front_box)

    back_manual_skew = bg.get("skew_deg") is not None
    if back_manual_skew:
        back_skew = round(float(np.clip(float(bg.get("skew_deg")), -6.0, 6.0)), 2)
    elif back_geom_source == "batch_geometry" and isinstance(bg_back_dict, dict) and bool(bg_back_dict.get("deskew_applied")):
        back_skew = round(float(np.clip(float(bg_back_dict.get("residual_skew_deg") or 0.0), -6.0, 6.0)), 2)
    else:
        back_skew = estimate_card_skew_deg(back_img, back_box)

    front_work_img, front_work_box, front_M_inv = _deskew_image_and_box(
        front_img, front_box, front_skew, min_abs_deg=0.05 if front_manual_skew else 0.35
    )
    back_work_img, back_work_box, back_M_inv = _deskew_image_and_box(
        back_img, back_box, back_skew, min_abs_deg=0.05 if back_manual_skew else 0.35
    )

    win4_res = None
    try:
        if bool(load_compute_settings().get("enable_defect_ai", True)):
            from Core.surface_defect_engine import inspect_card_surface_through_sleeve
            win4_res = inspect_card_surface_through_sleeve(
                front_img=front_work_img,
                back_img=back_work_img,
                front_box=front_work_box,
                back_box=back_work_box,
                front_patch_tokens=front_patch_tokens,
                back_patch_tokens=back_patch_tokens,
                enable_onnx_anomaly=not is_stage2_cpu_only_thread(),
                claim_slot=not is_stage2_cpu_only_thread(),
                overrides=ov,
                front_inferred_edge=(front_edge_meta or {}).get("edge_inferred_side"),
                back_inferred_edge=(back_edge_meta or {}).get("edge_inferred_side"),
            )
    except Exception:
        win4_res = None

    has_margin_f = bool(win4_res.get("has_holder_margin_front")) if isinstance(win4_res, dict) else False
    has_margin_b = bool(win4_res.get("has_holder_margin_back")) if isinstance(win4_res, dict) else False

    f_cent = _measure_side_centering(
        front_work_img,
        front_work_box,
        sleeve_inset_pct=sleeve_inset,
        has_holder_margin=has_margin_f,
        manual_outer_rect=fg.get("outer_card_rect"),
        manual_inner_rect=fg.get("inner_frame_rect"),
        manual_corners=fg.get("corners"),
        skew_deg=front_skew,
        manual_card_format=fg.get("card_format"),
        inv_matrix=front_M_inv,
        edge_meta=front_edge_meta,
        card_meta=card_meta,
        side="front",
        learned_prior=front_prior,
    )
    b_cent = _measure_side_centering(
        back_work_img,
        back_work_box,
        sleeve_inset_pct=sleeve_inset,
        has_holder_margin=has_margin_b,
        manual_outer_rect=bg.get("outer_card_rect"),
        manual_inner_rect=bg.get("inner_frame_rect"),
        manual_corners=bg.get("corners"),
        skew_deg=back_skew,
        manual_card_format=bg.get("card_format"),
        inv_matrix=back_M_inv,
        edge_meta=back_edge_meta,
        card_meta=card_meta,
        side="back",
        learned_prior=back_prior,
    )
    f_cent["geometry_source"] = front_geom_source
    b_cent["geometry_source"] = back_geom_source

    # v0.28.0 Borderless Dual-Anchor Registration (`Stadium Club`, `Topps Finest`, `Chrome Cosmic`, etc.)
    _cm_man_ov = bool(
        ov.get("centering_manual_override")
        or (
            isinstance(card_meta, dict)
            and str(card_meta.get("Centering_Manual_Override") or "").strip().lower() == "true"
        )
    )
    if not front_has_manual and not _cm_man_ov:
        try:
            from Core.centering_calibration import (
                BORDERLESS_CENTERING_NOTE,
                compute_borderless_dual_anchor_centering,
                get_calibrated_centering_prior,
            )
            from Core.prototype_composites import get_prototype_library

            _cm_s = str((card_meta or {}).get("set_name") or (card_meta or {}).get("Set") or "").strip()
            _cm_sub = str(
                (card_meta or {}).get("subset")
                or (card_meta or {}).get("Subset")
                or (card_meta or {}).get("Subset_Parallel")
                or "Base"
            ).strip()
            _cm_cn = str((card_meta or {}).get("card_number") or (card_meta or {}).get("Card_Number") or "").strip().lstrip("#")
            _ori_f = str(f_cent.get("orientation") or "portrait")
            _cal_p_chk = get_calibrated_centering_prior(_cm_s, _cm_sub, _ori_f) if _cm_s else None

            _plib_g = get_prototype_library() if _cm_s else None
            _fam_bl = _plib_g.is_family_borderless(_cm_s, _cm_sub) if _plib_g is not None else None

            _explicit_bl = (card_meta or {}).get("is_borderless_front") if isinstance(card_meta, dict) else None
            if _explicit_bl is not None:
                _is_bl_front = bool(_explicit_bl)
            elif _fam_bl is not None:
                _is_bl_front = bool(_fam_bl) and (_cal_p_chk is None)
            else:
                _is_bl_front = bool(f_cent.get("borderless_detected")) and (_cal_p_chk is None)

            if _is_bl_front:
                _fx1, _fy1, _fx2, _fy2 = [int(v) for v in front_work_box]
                _bx1, _by1, _bx2, _by2 = [int(v) for v in back_work_box]
                _f_crop_rgb = np.asarray(front_work_img.crop((_fx1, _fy1, max(_fx1 + 40, _fx2), max(_fy1 + 40, _fy2))), dtype=np.uint8)
                _b_crop_rgb = np.asarray(back_work_img.crop((_bx1, _by1, max(_bx1 + 40, _bx2), max(_by1 + 40, _by2))), dtype=np.uint8)
                _f_crop_bgr = cv2.cvtColor(_f_crop_rgb, cv2.COLOR_RGB2BGR)
                _b_crop_bgr = cv2.cvtColor(_b_crop_rgb, cv2.COLOR_RGB2BGR)

                _base_ref_bgr = None
                _ref_f_p_str = str((card_meta or {}).get("base_ref_front_path") or "").strip() if isinstance(card_meta, dict) else ""
                if not _ref_f_p_str and _plib_g is not None and _cm_s and _cm_cn:
                    _pc_bl = _plib_g.get_proto_card(_cm_s, _cm_sub, _cm_cn) or _plib_g.get_proto_card(_cm_s, "Base", _cm_cn)
                    if isinstance(_pc_bl, dict) and _pc_bl.get("base_front_path"):
                        _ref_f_p_str = str(_pc_bl["base_front_path"])
                if not _ref_f_p_str and _cm_s and _cm_cn:
                    _tol_hit = resolve_reference_card_tolerant(_cm_s, "Base", _cm_cn)
                    if isinstance(_tol_hit, dict) and _tol_hit.get("front_path"):
                        _ref_f_p_str = str(_tol_hit["front_path"])
                if _ref_f_p_str and Path(_ref_f_p_str).exists():
                    with Image.open(_ref_f_p_str) as _rim_bl:
                        _base_ref_bgr = cv2.cvtColor(np.asarray(_rim_bl.convert("RGB"), dtype=np.uint8), cv2.COLOR_RGB2BGR)

                _da_res = compute_borderless_dual_anchor_centering(
                    _f_crop_bgr,
                    _b_crop_bgr,
                    base_ref_front_bgr=_base_ref_bgr,
                    back_centering_result=b_cent,
                )
                _ox, _oy, _ow, _oh = f_cent["outer_card_rect"]
                _ins_d = _da_res["inner_insets_pct"]
                _vl, _vr, _vt, _vb = float(_ins_d["left"]), float(_ins_d["right"]), float(_ins_d["top"]), float(_ins_d["bottom"])
                _virt_inner = [
                    round(_ox + _vl * _ow, 4),
                    round(_oy + _vt * _oh, 4),
                    round(max(0.05, _ow * (1.0 - _vl - _vr)), 4),
                    round(max(0.05, _oh * (1.0 - _vt - _vb)), 4),
                ]
                f_cent["inner_frame_rect"] = _virt_inner
                f_cent["inner_design_rect"] = list(_virt_inner)
                f_cent.update(
                    _compute_centering_from_norm_rects(
                        f_cent["outer_card_rect"],
                        _virt_inner,
                        iw=int(front_work_img.width),
                        ih=int(front_work_img.height),
                    )
                )
                f_cent["borderless_detected"] = True
                f_cent["borderless_dual_anchor"] = True
                f_cent["centering_mode_note"] = BORDERLESS_CENTERING_NOTE
        except Exception:
            pass

    used_fallback = False
    fallback_subs: dict = {}
    if isinstance(win4_res, dict):
        raw_confirmed = list(win4_res.get("raw_confirmed_defects") or win4_res.get("confirmed_defects") or [])
        superficial_artifacts = list(win4_res.get("superficial_artifacts") or [])
        if front_M_inv is not None or back_M_inv is not None:
            from Core.surface_defect_engine import _stable_defect_id

            fw, fh = front_img.size
            bw_im, bh_im = back_img.size
            for d_list in (raw_confirmed, superficial_artifacts):
                used_canon_ids: set[str] = set()
                for d_item in d_list:
                    bb_n = d_item.get("bbox_norm")
                    if not (isinstance(bb_n, list) and len(bb_n) == 4):
                        continue
                    side_s = str(d_item.get("side") or "Front").strip()
                    is_back = side_s.lower() == "back"
                    m_inv = back_M_inv if is_back else front_M_inv
                    if m_inv is not None:
                        iw_s, ih_s = (bw_im, bh_im) if is_back else (fw, fh)
                        d_item["bbox_norm"] = _map_bbox_norm_inverse(bb_n, iw_s, ih_s, m_inv)
                    d_item["id"] = _stable_defect_id(
                        side_s,
                        str(d_item.get("type") or "defect"),
                        d_item["bbox_norm"],
                        used_canon_ids,
                    )
        artifact_warning = str(win4_res.get("artifact_warning") or "").strip()
    else:
        used_fallback = True
        fx1, fy1, fx2, fy2 = front_box
        card_crop = front_img.crop((fx1, fy1, max(fx1 + 40, fx2), max(fy1 + 40, fy2)))
        cw, ch = card_crop.size
        gray = cv2.cvtColor(np.array(card_crop), cv2.COLOR_RGB2GRAY)
        c_span = max(16, int(min(cw, ch) * 0.08))
        c_patches = [
            gray[:c_span, :c_span],
            gray[:c_span, cw - c_span:],
            gray[ch - c_span:, :c_span],
            gray[ch - c_span:, cw - c_span:],
        ]
        corner_scores = []
        for patch in c_patches:
            lap_var = float(cv2.Laplacian(patch, cv2.CV_64F).var())
            corner_scores.append(9.5 if lap_var >= 110 else (9.0 if lap_var >= 55 else 8.5))
        sub_c_fb = round(float(min(corner_scores)), 1)

        edge_strip = max(8, int(min(cw, ch) * 0.025))
        edge_zones = [
            gray[:edge_strip, c_span:cw - c_span],
            gray[ch - edge_strip:, c_span:cw - c_span],
            gray[c_span:ch - c_span, :edge_strip],
            gray[c_span:ch - c_span, cw - edge_strip:],
        ]
        sub_e_fb = 9.5
        for e_patch in edge_zones:
            if e_patch.size == 0:
                continue
            std_e = float(np.std(e_patch))
            if std_e > 48.0 and sub_e_fb > 8.5:
                sub_e_fb = 8.5
            elif std_e > 34.0 and sub_e_fb > 9.0:
                sub_e_fb = 9.0

        center_patch = gray[int(ch * 0.18):int(ch * 0.82), int(cw * 0.18):int(cw * 0.82)]
        lap_surf = float(cv2.Laplacian(center_patch, cv2.CV_64F).var()) if center_patch.size else 100.0
        sub_s_fb = 9.5 if lap_surf >= 45.0 else 9.0
        fallback_subs = {"corners": sub_c_fb, "edges": sub_e_fb, "surface": sub_s_fb}
        raw_confirmed = []
        superficial_artifacts = []
        artifact_warning = ""

    # Filter recurring false-positive defects using active learned holder/defect exclusion priors
    if raw_confirmed and _active_flag_priors:
        def _bbox_overlaps_prior_region(bb_a: Any, bb_b: Any) -> bool:
            if not (isinstance(bb_a, (list, tuple)) and len(bb_a) == 4 and isinstance(bb_b, (list, tuple)) and len(bb_b) == 4):
                return False
            try:
                ax, ay, aw, ah = [float(v) for v in bb_a]
                bx, by, bw, bh = [float(v) for v in bb_b]
                ix1, iy1 = max(ax, bx), max(ay, by)
                ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
                inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
                union = max(1e-6, aw * ah + bw * bh - inter)
                if (inter / union) >= 0.25:
                    return True
                acx, acy = ax + 0.5 * aw, ay + 0.5 * ah
                bcx, bcy = bx + 0.5 * bw, by + 0.5 * bh
                return math.hypot(acx - bcx, acy - bcy) <= 0.12
            except Exception:
                return False

        filtered_raw: list[dict] = []
        for d_item in raw_confirmed:
            if str(d_item.get("source") or "") == "user_flagged":
                filtered_raw.append(d_item)
                continue
            d_side_l = "back" if str(d_item.get("side") or "Front").strip().lower() == "back" else "front"
            side_p = back_prior if d_side_l == "back" else front_prior
            if not isinstance(side_p, dict):
                side_p = front_prior or back_prior
            drop_it = False
            if isinstance(side_p, dict):
                if bool(side_p.get("holder_edge_false_positive")) and str(d_item.get("category") or "").lower() in ("edges", "corners"):
                    if float(d_item.get("confidence", 0.5) or 0.5) < 0.85:
                        drop_it = True
                if not drop_it:
                    for reg in (side_p.get("ignored_defect_regions") or []):
                        if isinstance(reg, dict) and _bbox_overlaps_prior_region(d_item.get("bbox_norm"), reg.get("bbox_norm")):
                            drop_it = True
                            break
            if not drop_it:
                filtered_raw.append(d_item)
        raw_confirmed = filtered_raw

    # Build top-level & per-side `learned_prior_applied` metadata for Deep Dive badge
    if holder_defect_exclusions_applied:
        for _side_cent, _side_pr in ((f_cent, front_prior), (b_cent, back_prior)):
            if isinstance(_side_pr, dict) and (
                bool(_side_pr.get("holder_edge_false_positive"))
                or bool(_side_pr.get("light_border_mode"))
                or (_side_pr.get("sleeve_inset_pct") is not None and float(_side_pr.get("sleeve_inset_pct") or 0.0) > 0.0)
                or bool(_side_pr.get("ignored_defect_regions"))
            ):
                _lpa = dict(_side_cent.get("learned_prior_applied") or {})
                _flds = list(_lpa.get("fields_applied") or [])
                if "holder_defect_exclusions" not in _flds:
                    _flds.append("holder_defect_exclusions")
                _lpa["active"] = True
                _lpa["bucket"] = str(_lpa.get("bucket") or _side_pr.get("bucket") or _side_pr.get("prior_key") or "")
                _lpa["sample_count"] = max(
                    int(_lpa.get("sample_count") or 0),
                    int(_side_pr.get("prior_sample_count") or _side_pr.get("sample_count") or 0),
                )
                _lpa["fields_applied"] = _flds
                _side_cent["learned_prior_applied"] = _lpa
                _side_cent["prior_used"] = True

    _combined_fields: list[str] = []
    for _sc in (f_cent, b_cent):
        for _fld in ((_sc.get("learned_prior_applied") or {}).get("fields_applied") or []):
            if _fld not in _combined_fields:
                _combined_fields.append(_fld)
    if holder_defect_exclusions_applied and "holder_defect_exclusions" not in _combined_fields:
        _combined_fields.append("holder_defect_exclusions")

    _primary_lpa = (
        f_cent.get("learned_prior_applied")
        if (f_cent.get("learned_prior_applied") or {}).get("active")
        else (
            b_cent.get("learned_prior_applied")
            if (b_cent.get("learned_prior_applied") or {}).get("active")
            else None
        )
    )
    _fallback_active_pr = front_prior if (isinstance(front_prior, dict) and front_prior.get("active")) else (
        back_prior if (isinstance(back_prior, dict) and back_prior.get("active")) else None
    )
    learned_prior_applied_top = {
        "active": bool((_primary_lpa and _primary_lpa.get("active")) or (holder_defect_exclusions_applied and _fallback_active_pr is not None)),
        "bucket": str(
            (_primary_lpa.get("bucket") if isinstance(_primary_lpa, dict) else "")
            or (_fallback_active_pr.get("bucket") if isinstance(_fallback_active_pr, dict) else "")
            or (_fallback_active_pr.get("prior_key") if isinstance(_fallback_active_pr, dict) else "")
            or ""
        ),
        "sample_count": int(
            (_primary_lpa.get("sample_count") if isinstance(_primary_lpa, dict) else 0)
            or (_fallback_active_pr.get("prior_sample_count") if isinstance(_fallback_active_pr, dict) else 0)
            or (_fallback_active_pr.get("sample_count") if isinstance(_fallback_active_pr, dict) else 0)
            or 0
        ),
        "fields_applied": _combined_fields,
    }

    diag = {
        "schema_version": _GRADING_DIAG_SCHEMA_VERSION,
        "sku": str(sku or "").strip(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "source_images": source_images_meta or {
            "front_file": front_file,
            "front_size": [int(front_img.width), int(front_img.height)],
            "back_file": back_file,
            "back_size": [int(back_img.width), int(back_img.height)],
        },
        "centering": {
            "front": f_cent,
            "back": b_cent,
        },
        "learned_prior_applied": learned_prior_applied_top,
        "raw_confirmed_defects": raw_confirmed,
        "confirmed_defects": raw_confirmed,
        "superficial_artifacts": superficial_artifacts,
        "_artifact_warning": artifact_warning,
        "_used_fallback_heuristics": used_fallback,
        "_fallback_subgrades": fallback_subs,
        "overrides": ov,
        "batch_geometry": batch_geometry if isinstance(batch_geometry, dict) else None,
    }

    csv_grade, diag = recompute_grades_from_diagnostics(diag, overrides=ov)

    if diagnostics_path is not None:
        save_grading_diagnostics(diagnostics_path, diag)

    if return_diagnostics:
        return csv_grade, diag
    return csv_grade


def resolve_card_row_and_images(
    target_type: str,
    sku: str,
    batch_name: str = "",
) -> dict:
    """
    Resolves a card's DataFrame, row index, row dict, and Front/Back image paths
    for either `inventory` or `batch` targets.
    """
    t_type = str(target_type or "inventory").strip().lower()
    sku_s = str(sku or "").strip()
    if t_type == "inventory":
        df = load_inventory_df()
        if df.empty or "SKU" not in df.columns:
            return {"success": False, "error": "Inventory is empty."}
        df["SKU"] = df["SKU"].astype(str).str.strip()
        hits = df.index[df["SKU"] == sku_s].tolist()
        if not hits:
            return {"success": False, "error": f"SKU {sku_s} not found in Inventory."}
        r_idx = hits[0]
        row_d = df.loc[r_idx].to_dict()
        f_p, b_p, c_p = _locate_inventory_card_images(row_d, sku_s)
        return {
            "success": True,
            "target_type": "inventory",
            "sku": sku_s,
            "batch_name": "",
            "df": df,
            "r_idx": r_idx,
            "row": row_d,
            "front_path": f_p,
            "back_path": b_p,
            "corners_path": c_p,
            "manifest_path": None,
        }

    b_name = str(batch_name or "").strip()
    batch_dir = BATCHES_DIR / b_name
    man_p = batch_dir / "Batch_Inventory_Manifest.csv"
    if not b_name or not man_p.exists():
        return {"success": False, "error": f"Batch manifest not found: {b_name}"}
    df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
    df["SKU"] = df["SKU"].astype(str).str.strip()
    hits = df.index[df["SKU"] == sku_s].tolist()
    if not hits:
        return {"success": False, "error": f"SKU {sku_s} not found in batch '{b_name}'."}
    r_idx = hits[0]
    row_d = df.loc[r_idx].to_dict()
    f_name = str(row_d.get("Front_File") or "").strip()
    b_name_file = str(row_d.get("Back_File") or "").strip()
    c_name_file = str(row_d.get("Corners_File") or "").strip()
    f_p = (batch_dir / f_name) if (f_name and (batch_dir / f_name).exists()) else None
    b_p = (batch_dir / b_name_file) if (b_name_file and (batch_dir / b_name_file).exists()) else None
    c_p = (batch_dir / c_name_file) if (c_name_file and (batch_dir / c_name_file).exists()) else None
    return {
        "success": True,
        "target_type": "batch",
        "sku": sku_s,
        "batch_name": b_name,
        "df": df,
        "r_idx": r_idx,
        "row": row_d,
        "front_path": f_p,
        "back_path": b_p,
        "corners_path": c_p,
        "manifest_path": man_p,
    }


def _apply_csv_grade_and_cache_roi(
    df: pd.DataFrame,
    r_idx: int,
    csv_grade: dict,
    is_inventory: bool,
) -> pd.DataFrame:
    """Updates grade fields on `df.loc[r_idx]` and runs cache-only ROI preserving `Valuation_Source` & blank `Raw_Price`."""
    saved_val_src = str(df.at[r_idx, "Valuation_Source"]) if "Valuation_Source" in df.columns else ""
    saved_raw = str(df.at[r_idx, "Raw_Price"]) if "Raw_Price" in df.columns else ""
    saved_rec = str(df.at[r_idx, "Rec_Sale_Price"]) if "Rec_Sale_Price" in df.columns else ""

    for gk, gv in csv_grade.items():
        if gk in df.columns:
            df.at[r_idx, gk] = gv

    sub_roi = recalculate_dataframe_multi_grader_roi(df.loc[[r_idx]].copy())
    for col_c in sub_roi.columns:
        if col_c in df.columns:
            df.at[r_idx, col_c] = sub_roi.iloc[0][col_c]

    if saved_val_src:
        if "Valuation_Source" in df.columns:
            df.at[r_idx, "Valuation_Source"] = saved_val_src
    if saved_raw == "":
        if "Raw_Price" in df.columns:
            df.at[r_idx, "Raw_Price"] = ""
    elif is_inventory and saved_raw:
        df.at[r_idx, "Raw_Price"] = saved_raw
    if is_inventory and saved_rec:
        df.at[r_idx, "Rec_Sale_Price"] = saved_rec
    return df


def _load_card_sidecar_overrides(
    target_type: str,
    sku: str,
    batch_name: str = "",
) -> tuple[Optional[dict], Optional[Path]]:
    """Loads existing per-card grading overrides and diagnostics path if SKU is present."""
    sku_s = str(sku or "").strip()
    if not sku_s:
        return None, None
    diag_path = get_grading_diagnostics_path(target_type, sku_s, batch_name=batch_name)
    diag = load_grading_diagnostics(diag_path)
    ov = diag.get("overrides") if isinstance(diag, dict) else None
    return (ov if isinstance(ov, dict) else None), diag_path


def inspect_card_grading_diagnostics(
    target_type: str,
    sku: str,
    batch_name: str = "",
    force_recompute: bool = False,
    reset_overrides: bool = False,
) -> dict:
    """
    Loads cached grading diagnostics for a card, or computes & atomically caches them on demand.
    Preserves existing per-card `overrides` on `force_recompute=True` unless `reset_overrides=True`.
    """
    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    f_p: Optional[Path] = resolved["front_path"]
    b_p: Optional[Path] = resolved["back_path"]
    if f_p is None and b_p is None:
        return {"success": False, "error": f"No card scan images found for SKU {sku}."}
    if f_p is None:
        f_p = b_p
    if b_p is None:
        b_p = f_p

    row_d = resolved["row"]
    diag_path = get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or f_p.name),
    )

    f_mtime = round(f_p.stat().st_mtime, 3) if f_p.exists() else 0.0
    b_mtime = round(b_p.stat().st_mtime, 3) if b_p.exists() else 0.0

    from Core.image_deskew import has_raw_original_backup
    raw_front = has_raw_original_backup(resolved["front_path"])
    raw_back = has_raw_original_backup(resolved["back_path"]) if (resolved["back_path"] is not None and resolved["back_path"] != resolved["front_path"]) else False
    raw_any = bool(raw_front or raw_back)

    existing_diag = load_grading_diagnostics(diag_path)
    if (
        existing_diag is not None
        and not force_recompute
        and not reset_overrides
        and int(existing_diag.get("schema_version") or 0) == _GRADING_DIAG_SCHEMA_VERSION
    ):
        src_m = existing_diag.get("source_images") or {}
        if float(src_m.get("front_mtime", -1)) == f_mtime and float(src_m.get("back_mtime", -1)) == b_mtime:
            existing_diag["transform_state"] = _normalize_transform_state(existing_diag.get("transform_state"))
            return {
                "success": True,
                "sku": resolved["sku"],
                "diagnostics": existing_diag,
                "card": row_d,
                "cached": True,
                "has_raw_original": raw_any,
                "has_raw_original_front": raw_front,
                "has_raw_original_back": raw_back,
            }

    carried_transform_state = (
        _normalize_transform_state(existing_diag.get("transform_state"))
        if isinstance(existing_diag, dict)
        else _default_transform_state()
    )

    carried_overrides = _default_grading_overrides()
    if not reset_overrides and isinstance(existing_diag, dict) and isinstance(existing_diag.get("overrides"), dict):
        carried_overrides.update(existing_diag["overrides"])

    carried_batch_geom: Optional[dict] = None
    if not force_recompute:
        if isinstance(existing_diag, dict) and isinstance(existing_diag.get("batch_geometry"), dict):
            carried_batch_geom = existing_diag["batch_geometry"]
        elif resolved["target_type"] == "batch" and resolved["batch_name"]:
            carried_batch_geom = _load_batch_geometry_for_sku(
                BATCHES_DIR / resolved["batch_name"],
                resolved["sku"],
            )

    with Image.open(f_p) as fim:
        f_img = fim.convert("RGB")
    with Image.open(b_p) as bim:
        b_img = bim.convert("RGB")

    src_meta = {
        "front_file": f_p.name,
        "front_mtime": f_mtime,
        "front_size": [int(f_img.width), int(f_img.height)],
        "back_file": b_p.name,
        "back_mtime": b_mtime,
        "back_size": [int(b_img.width), int(b_img.height)],
    }
    csv_grade, diag = estimate_card_pregrade(
        f_img,
        b_img,
        overrides=carried_overrides,
        return_diagnostics=True,
        diagnostics_path=diag_path,
        sku=resolved["sku"],
        front_file=f_p.name,
        back_file=b_p.name,
        source_images_meta=src_meta,
        card_meta={
            "set_name": str(row_d.get("Set") or ""),
            "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
        },
        batch_geometry=carried_batch_geom,
    )
    if not reset_overrides and carried_transform_state != _default_transform_state():
        diag["transform_state"] = carried_transform_state
        save_grading_diagnostics(diag_path, diag)

    if reset_overrides:
        df = resolved["df"]
        r_idx = resolved["r_idx"]
        is_inv = resolved["target_type"] == "inventory"
        df = _apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
        if is_inv:
            saved_df = save_inventory_df(df)
            row_d = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        else:
            man_p = resolved["manifest_path"]
            atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
            row_d = df.loc[r_idx].to_dict()

    return {
        "success": True,
        "sku": resolved["sku"],
        "diagnostics": diag,
        "card": row_d,
        "cached": False,
        "has_raw_original": raw_any,
        "has_raw_original_front": raw_front,
        "has_raw_original_back": raw_back,
    }


def flag_grading_error_and_reevaluate(
    target_type: str,
    sku: str,
    batch_name: str = "",
    payload: Optional[dict] = None,
    *,
    session_id: Optional[str] = None,
) -> dict:
    """
    Logs a user-flagged grading error to `Cache/Grading_Feedback/grading_feedback_log.jsonl`,
    persists per-card overrides, immediately re-evaluates grades + cache-only ROI, and
    returns the updated card & diagnostics to the UI.
    """
    p = payload if isinstance(payload, dict) else {}
    eff_session_id = str(session_id or p.get("session_id") or p.get("sessionId") or "").strip() or None
    err_type = str(p.get("errorType") or "false_positive_artifact").strip()
    side_sel = str(p.get("side") or "Front").strip()
    target_item_id = str(p.get("targetItemId") or "").strip()
    notes_txt = str(p.get("notes") or "").strip()
    reprocess = bool(p.get("reprocess", False))

    if err_type == "reset_overrides" or bool(p.get("resetOverrides", False)):
        res_reset = inspect_card_grading_diagnostics(
            target_type=target_type,
            sku=sku,
            batch_name=batch_name,
            force_recompute=True,
            reset_overrides=True,
        )
        if not res_reset.get("success"):
            return res_reset
        return {
            **res_reset,
            "feedbackLogged": False,
            "resetOverrides": True,
            "reprocessed": True,
        }

    insp = inspect_card_grading_diagnostics(target_type=target_type, sku=sku, batch_name=batch_name)
    if not insp.get("success"):
        return insp

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p = resolved["front_path"] or resolved["back_path"]
    b_p = resolved["back_path"] or resolved["front_path"]
    diag_path = get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (f_p.name if f_p else "")),
    )
    if eff_session_id:
        from Core.image_deskew import ensure_deep_dive_session_snapshot
        ensure_deep_dive_session_snapshot(
            eff_session_id,
            resolved["sku"],
            resolved["front_path"],
            resolved["back_path"],
            corner_path=resolved.get("corners_path"),
            diag_path=diag_path,
        )

    diag = insp["diagnostics"]
    ov = _default_grading_overrides()
    if isinstance(diag.get("overrides"), dict):
        ov.update(diag["overrides"])

    grades_before = {
        "Est_PSA": str(row_d.get("Est_PSA") or (diag.get("grades") or {}).get("psa", {}).get("overall", "")),
        "Est_BGS": str(row_d.get("Est_BGS") or (diag.get("grades") or {}).get("bgs", {}).get("overall", "")),
        "Sub_Centering": str(row_d.get("Sub_Centering") or ""),
        "Sub_Corners": str(row_d.get("Sub_Corners") or ""),
        "Sub_Edges": str(row_d.get("Sub_Edges") or ""),
        "Sub_Surface": str(row_d.get("Sub_Surface") or ""),
    }

    orig_detection = None
    if target_item_id:
        for cand in (diag.get("confirmed_defects") or []) + (diag.get("superficial_artifacts") or []):
            if str(cand.get("id") or "") == target_item_id:
                orig_detection = cand
                break

    if err_type in ("false_positive_artifact", "scanner_streak", "not_a_defect_artwork"):
        dismissed = list(ov.get("dismissed_defect_ids") or [])
        if target_item_id and target_item_id not in dismissed:
            dismissed.append(target_item_id)
        elif not target_item_id:
            for d in (diag.get("confirmed_defects") or []):
                if side_sel in ("Both", str(d.get("side") or "")) and str(d.get("id") or "") not in dismissed:
                    if err_type == "scanner_streak":
                        if str(d.get("type") or "") in ("print_line", "surface_scratch") or str(d.get("category") or "") == "surface":
                            dismissed.append(str(d.get("id")))
                    elif str(d.get("category") or "") == "surface":
                        dismissed.append(str(d.get("id")))
        ov["dismissed_defect_ids"] = dismissed
    elif err_type == "holder_edge_false_positive":
        dismissed = list(ov.get("dismissed_defect_ids") or [])
        if target_item_id and target_item_id not in dismissed:
            dismissed.append(target_item_id)
        elif not target_item_id:
            for d in (diag.get("confirmed_defects") or []):
                if str(d.get("category") or "") in ("edges", "corners") and side_sel in ("Both", str(d.get("side") or "")):
                    if str(d.get("id") or "") not in dismissed:
                        dismissed.append(str(d.get("id")))
        ov["dismissed_defect_ids"] = dismissed
    elif err_type == "false_light_border":
        ov["light_border_mode"] = True
        dismissed = list(ov.get("dismissed_defect_ids") or [])
        if target_item_id and target_item_id not in dismissed:
            dismissed.append(target_item_id)
        for d in (diag.get("confirmed_defects") or []):
            if str(d.get("category") or "") in ("corners", "edges") and side_sel in ("Both", str(d.get("side") or "")):
                if str(d.get("id") or "") not in dismissed:
                    dismissed.append(str(d.get("id")))
        ov["dismissed_defect_ids"] = dismissed
    elif err_type == "centering_sleeve_rim":
        req_inset = p.get("sleeveInsetPct")
        if req_inset is not None:
            ov["sleeve_inset_pct"] = round(float(np.clip(float(req_inset), 0.0, 0.12)), 4)
        else:
            ov["sleeve_inset_pct"] = round(min(0.10, float(ov.get("sleeve_inset_pct") or 0.0) + 0.025), 4)
    elif err_type == "missed_real_defect":
        md_in = p.get("manualDefect") if isinstance(p.get("manualDefect"), dict) else {}
        cat = str(md_in.get("category") or "surface").lower()
        if cat not in ("corners", "edges", "surface"):
            cat = "surface"
        dtype = str(md_in.get("type") or ("corner_whitening" if cat == "corners" else ("edge_chipping" if cat == "edges" else "surface_scratch")))
        sev = float(md_in.get("severity") or 0.5)
        zone = str(md_in.get("zone") or "mid-center")
        m_side = "Front" if side_sel not in ("Front", "Back") else side_sel
        bbox_n = p.get("bboxNorm") if isinstance(p.get("bboxNorm"), list) and len(p.get("bboxNorm")) == 4 else [0.35, 0.35, 0.30, 0.30]
        m_id = f"{m_side.lower()}-manual-{dtype}-{int(time.time() * 1000) % 100000}"
        style = "arrow" if cat == "edges" else ("circle" if (cat == "corners" or dtype in ("dimple_dent", "print_spot_fisheye")) else "box")
        manual_list = list(ov.get("manual_defects") or [])
        manual_list.append({
            "id": m_id,
            "side": m_side,
            "category": cat,
            "target": cat,
            "type": dtype,
            "severity": sev,
            "penalty": sev,
            "confidence": 1.0,
            "bbox_norm": [round(float(v), 4) for v in bbox_n],
            "marker_style": style,
            "zone": zone,
            "label": f"{m_side} {dtype.replace('_', ' ')} ({zone}, user flagged)",
            "source": "user_flagged",
        })
        ov["manual_defects"] = manual_list
    elif err_type == "subgrade_calibration":
        sub_ov = dict(ov.get("subgrade_overrides") or {})
        tgt_sub = str(p.get("targetSubgrade") or "").strip().lower()
        corr_val = p.get("correctedScore")
        if tgt_sub in ("centering", "corners", "edges", "surface") and corr_val is not None:
            sub_ov[tgt_sub] = _round_half_grade(float(corr_val), 1.0, 10.0)
        ov["subgrade_overrides"] = sub_ov

    if reprocess and f_p is not None and b_p is not None:
        with Image.open(f_p) as fim:
            f_img = fim.convert("RGB")
        with Image.open(b_p) as bim:
            b_img = bim.convert("RGB")
        csv_grade, updated_diag = estimate_card_pregrade(
            f_img,
            b_img,
            overrides=ov,
            return_diagnostics=True,
            diagnostics_path=diag_path,
            sku=resolved["sku"],
            front_file=f_p.name,
            back_file=b_p.name,
            source_images_meta=diag.get("source_images"),
            card_meta={
                "set_name": str(row_d.get("Set") or ""),
                "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
            },
        )
        did_reprocess = True
    else:
        csv_grade, updated_diag = recompute_grades_from_diagnostics(diag, overrides=ov)
        save_grading_diagnostics(diag_path, updated_diag)
        did_reprocess = False

    df = _apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        extra_rows = {"rows": saved_df.to_dict(orient="records")}
    else:
        man_p = resolved["manifest_path"]
        atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
        updated_card = df.loc[r_idx].to_dict()
        extra_rows = {"cards": df.to_dict(orient="records")}

    grades_after = {
        "Est_PSA": str(updated_card.get("Est_PSA") or ""),
        "Est_BGS": str(updated_card.get("Est_BGS") or ""),
        "Sub_Centering": str(updated_card.get("Sub_Centering") or ""),
        "Sub_Corners": str(updated_card.get("Sub_Corners") or ""),
        "Sub_Edges": str(updated_card.get("Sub_Edges") or ""),
        "Sub_Surface": str(updated_card.get("Sub_Surface") or ""),
    }

    feedback_record = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "target_type": resolved["target_type"],
        "batch_name": resolved["batch_name"],
        "sku": resolved["sku"],
        "card_metadata": {
            "Set": str(row_d.get("Set") or ""),
            "Subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
            "Card_Number": str(row_d.get("Card Number") or row_d.get("Card_Number") or ""),
            "Player": str(row_d.get("Player") or ""),
        },
        "front_image_path": str(f_p or ""),
        "back_image_path": str(b_p or ""),
        "error_type": err_type,
        "side": side_sel,
        "target_item_id": target_item_id,
        "bbox_norm": p.get("bboxNorm") or (orig_detection.get("bbox_norm") if isinstance(orig_detection, dict) else None),
        "original_detection": orig_detection,
        "user_correction": {
            "manual_defect": p.get("manualDefect"),
            "target_subgrade": p.get("targetSubgrade"),
            "corrected_score": p.get("correctedScore"),
            "sleeve_inset_pct": ov.get("sleeve_inset_pct"),
            "light_border_mode": ov.get("light_border_mode"),
            "notes": notes_txt,
        },
        "grades_before": grades_before,
        "grades_after": grades_after,
    }
    CACHE_GRADING_FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(GRADING_FEEDBACK_LOG_FILE.with_suffix(".lock")):
        with open(GRADING_FEEDBACK_LOG_FILE, "a", encoding="utf-8") as fb_f:
            fb_f.write(json.dumps(feedback_record, ensure_ascii=False) + "\n")
    try:
        rebuild_learned_set_priors()
    except Exception:
        pass

    return {
        "success": True,
        "sku": resolved["sku"],
        "card": updated_card,
        "diagnostics": updated_diag,
        "gradesBefore": grades_before,
        "gradesAfter": grades_after,
        "feedbackLogged": True,
        "reprocessed": did_reprocess,
        **extra_rows,
    }

_LEARNED_PRIORS_CACHE: dict = {"path": None, "sig": None, "data": None}


def _norm_prior_token(val: str) -> str:
    return re.sub(r"\s+", " ", str(val or "").strip().lower())


def _cluster_ignored_defect_regions(
    raw_regions: list[dict],
    min_count: int = 3,
) -> list[dict]:
    """Clusters recurring dismissed defect bboxes and returns regions with >= `min_count` explicit flags."""
    clusters: list[dict] = []
    for item in raw_regions:
        bb = item.get("bbox_norm")
        if not (isinstance(bb, (list, tuple)) and len(bb) == 4):
            continue
        try:
            ax, ay, aw, ah = [float(v) for v in bb]
            if aw <= 0.001 or ah <= 0.001:
                continue
        except Exception:
            continue
        et = str(item.get("error_type") or "false_positive_artifact")
        acx, acy = ax + 0.5 * aw, ay + 0.5 * ah
        matched_cluster = None
        for cl in clusters:
            bx, by, bw, bh = cl["bbox_norm"]
            ix1, iy1 = max(ax, bx), max(ay, by)
            ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
            union = max(1e-6, aw * ah + bw * bh - inter)
            bcx, bcy = bx + 0.5 * bw, by + 0.5 * bh
            if (inter / union) >= 0.25 or math.hypot(acx - bcx, acy - bcy) <= 0.12:
                matched_cluster = cl
                break
        if matched_cluster is not None:
            matched_cluster["boxes"].append([ax, ay, aw, ah])
            matched_cluster["error_types"].add(et)
            bs = matched_cluster["boxes"]
            matched_cluster["bbox_norm"] = [
                round(float(np.median([b[i] for b in bs])), 4) for i in range(4)
            ]
        else:
            clusters.append({
                "boxes": [[ax, ay, aw, ah]],
                "bbox_norm": [round(ax, 4), round(ay, 4), round(aw, 4), round(ah, 4)],
                "error_types": {et},
            })

    active_regions: list[dict] = []
    for cl in clusters:
        cnt = len(cl["boxes"])
        if cnt >= min_count:
            active_regions.append({
                "bbox_norm": cl["bbox_norm"],
                "count": cnt,
                "error_types": sorted(cl["error_types"]),
            })
    return active_regions


def rebuild_learned_set_priors(
    feedback_log_path: Optional[Path] = None,
    priors_path: Optional[Path] = None,
) -> dict:
    """
    Compiles `Cache/Grading_Feedback/grading_feedback_log.jsonl` into
    `Cache/Grading_Feedback/learned_set_priors.json` across a 3-tier hierarchy:
      1. `(set_name, subset, side)` (active when `geometry_sample_count >= 3` or `flag_sample_count >= 3`)
      2. `(set_name, side)` (active when `geometry_sample_count >= 5` or `flag_sample_count >= 3`)
      3. `(card_format, side)` (fallback when `geometry_sample_count >= 5` or `flag_sample_count >= 3`)

    STRICT INVARIANT: Only explicit user edits (`update_card_grading_geometry` and
    `flag_grading_error_and_reevaluate`) are written to the feedback log and aggregated here.
    Untouched cards are never assumed perfect and never used for training.

    Corner inset normalization format (`corner_insets_norm`):
      Each corner (`tl`, `tr`, `bl`, `br`) stores `[dx_frac, dy_frac]` representing the
      inward offset from the corresponding outer card box corner, normalized by `(outer_w, outer_h)`:
        - `tl`: `[(tl_x - ox) / ow, (tl_y - oy) / oh]`
        - `tr`: `[((ox + ow) - tr_x) / ow, (tr_y - oy) / oh]`
        - `bl`: `[(bl_x - ox) / ow, ((oy + oh) - bl_y) / oh]`
        - `br`: `[((ox + ow) - br_x) / ow, ((oy + oh) - br_y) / oh]`
    """
    log_p = Path(feedback_log_path) if feedback_log_path is not None else GRADING_FEEDBACK_LOG_FILE
    out_p = Path(priors_path) if priors_path is not None else LEARNED_SET_PRIORS_FILE

    _FLAG_ERROR_TYPES = {
        "holder_edge_false_positive",
        "false_light_border",
        "centering_sleeve_rim",
        "false_positive_artifact",
        "scanner_streak",
        "not_a_defect_artwork",
        "missed_real_defect",
        "subgrade_calibration",
    }

    buckets_sss: dict[str, dict] = {}
    buckets_ss: dict[str, dict] = {}
    buckets_fs: dict[str, dict] = {}

    def _get_bkt(store: dict[str, dict], key: str, set_disp: str, sub_disp: str, side_disp: str) -> dict:
        if key not in store:
            store[key] = {
                "set_name": set_disp,
                "subset": sub_disp,
                "side": side_disp,
                "geom_samples": [],
                "flag_samples": [],
            }
        else:
            if set_disp and not store[key]["set_name"]:
                store[key]["set_name"] = set_disp
            if sub_disp and not store[key]["subset"]:
                store[key]["subset"] = sub_disp
        return store[key]

    explicit_geometry_edits = 0
    explicit_defect_flags = 0
    assisted_edge_snap_edits = 0
    snap_buckets: dict[str, dict] = {}

    if log_p.exists():
        try:
            raw_lines = log_p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            raw_lines = []
        for line in raw_lines:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue

            err_type = str(rec.get("error_type") or "").strip()
            if err_type == "assisted_edge_snap_confirmed":
                assisted_edge_snap_edits += 1
                meta = rec.get("card_metadata") if isinstance(rec.get("card_metadata"), dict) else {}
                set_raw = str(rec.get("set_name") or meta.get("Set") or rec.get("Set") or "").strip()
                sub_raw = str(rec.get("subset") or meta.get("Subset") or rec.get("Subset") or "").strip()
                holder_raw = str(rec.get("holder_type") or meta.get("Holder_Type") or "raw").strip() or "raw"
                side_raw = str(rec.get("side") or "Front").strip().lower()
                side_n = "back" if side_raw == "back" else "front"
                set_n = _norm_prior_token(set_raw)
                sub_n = _norm_prior_token(sub_raw)
                holder_n = _norm_prior_token(holder_raw) or "raw"
                snap_key = f"{set_n}|{sub_n}|{holder_n}|{side_n}"
                if snap_key not in snap_buckets:
                    snap_buckets[snap_key] = {
                        "set_name": set_raw,
                        "subset": sub_raw,
                        "holder_type": holder_raw,
                        "side": side_n,
                        "samples": [],
                    }
                tel = rec.get("edge_telemetry") if isinstance(rec.get("edge_telemetry"), dict) else {}
                outer_r_snap = rec.get("outer_card_rect") if (isinstance(rec.get("outer_card_rect"), list) and len(rec.get("outer_card_rect")) == 4) else None
                snap_buckets[snap_key]["samples"].append({
                    "gradient_polarity": str(tel.get("gradient_polarity") or "").strip(),
                    "mean_edge_strength": tel.get("mean_edge_strength"),
                    "border_luma_delta": tel.get("border_luma_delta"),
                    "card_aspect_ratio": tel.get("card_aspect_ratio"),
                    "outer_w_norm": float(outer_r_snap[2]) if outer_r_snap else None,
                    "outer_h_norm": float(outer_r_snap[3]) if outer_r_snap else None,
                    "card_format": str(rec.get("card_format") or "").strip().lower(),
                })
                continue

            uc = rec.get("user_correction") if isinstance(rec.get("user_correction"), dict) else {}
            rg = rec.get("resolved_geometry") if isinstance(rec.get("resolved_geometry"), dict) else {}

            has_geom = (
                err_type == "manual_geometry_update"
                or isinstance(uc.get("outer_card_rect"), list)
                or isinstance(rg.get("outer_card_rect"), list)
                or isinstance(uc.get("corners"), dict)
                or isinstance(rg.get("corners"), dict)
                or bool(uc.get("card_format"))
                or bool(rg.get("card_format"))
            )
            is_flag = (not has_geom) and (
                err_type in _FLAG_ERROR_TYPES
                or bool(uc.get("light_border_mode"))
                or (uc.get("sleeve_inset_pct") is not None and float(uc.get("sleeve_inset_pct") or 0.0) > 0.0)
            )
            if not has_geom and not is_flag:
                continue

            meta = rec.get("card_metadata") if isinstance(rec.get("card_metadata"), dict) else {}
            set_raw = str(meta.get("Set") or rec.get("set_name") or rec.get("Set") or "").strip()
            sub_raw = str(meta.get("Subset") or rec.get("subset") or rec.get("Subset") or "").strip()
            set_n = _norm_prior_token(set_raw)
            sub_n = _norm_prior_token(sub_raw)
            side_raw = str(rec.get("side") or "").strip().lower()
            target_sides = ["front", "back"] if side_raw == "both" else (["back"] if side_raw == "back" else ["front"])

            if has_geom:
                explicit_geometry_edits += 1
                outer_r = (
                    uc.get("outer_card_rect")
                    if (isinstance(uc.get("outer_card_rect"), list) and len(uc.get("outer_card_rect")) == 4)
                    else (
                        rg.get("outer_card_rect")
                        if (isinstance(rg.get("outer_card_rect"), list) and len(rg.get("outer_card_rect")) == 4)
                        else None
                    )
                )
                inner_r = (
                    uc.get("inner_frame_rect")
                    if (isinstance(uc.get("inner_frame_rect"), list) and len(uc.get("inner_frame_rect")) == 4)
                    else (
                        rg.get("inner_frame_rect")
                        if (isinstance(rg.get("inner_frame_rect"), list) and len(rg.get("inner_frame_rect")) == 4)
                        else None
                    )
                )
                corners_d = (
                    uc.get("corners")
                    if (isinstance(uc.get("corners"), dict) and len(uc.get("corners")) == 4)
                    else (
                        rg.get("corners")
                        if (isinstance(rg.get("corners"), dict) and len(rg.get("corners")) == 4)
                        else None
                    )
                )
                fmt_raw = str(uc.get("card_format") or rg.get("card_format") or "").strip().lower()
                fmt = fmt_raw if fmt_raw in ("standard", "mini", "oversized", "non_standard") else ""
                img_sz = rec.get("image_size") if (isinstance(rec.get("image_size"), list) and len(rec.get("image_size")) == 2) else None

                # Derive outer_r from corners if outer_r omitted
                if outer_r is None and isinstance(corners_d, dict):
                    try:
                        xs_c = [float(corners_d[k][0]) for k in ("tl", "tr", "bl", "br")]
                        ys_c = [float(corners_d[k][1]) for k in ("tl", "tr", "bl", "br")]
                        ow_d = max(xs_c) - min(xs_c)
                        oh_d = max(ys_c) - min(ys_c)
                        if ow_d > 0.05 and oh_d > 0.05:
                            outer_r = [min(xs_c), min(ys_c), ow_d, oh_d]
                    except Exception:
                        outer_r = None

                outer_w_norm = None
                outer_h_norm = None
                if outer_r is not None:
                    try:
                        ow = float(outer_r[2])
                        oh = float(outer_r[3])
                        if ow > 0.05 and oh > 0.05:
                            outer_w_norm = ow
                            outer_h_norm = oh
                    except Exception:
                        outer_w_norm = None
                        outer_h_norm = None

                outer_ar = None
                try:
                    if rg.get("outer_ar") is not None and float(rg.get("outer_ar")) > 0.1:
                        outer_ar = float(rg.get("outer_ar"))
                except Exception:
                    outer_ar = None
                if outer_ar is None and outer_w_norm is not None and outer_h_norm is not None:
                    if img_sz is not None:
                        try:
                            iw_s, ih_s = float(img_sz[0]), float(img_sz[1])
                            if iw_s > 0 and ih_s > 0:
                                outer_ar = (outer_w_norm * iw_s) / (outer_h_norm * ih_s)
                        except Exception:
                            outer_ar = None
                    if outer_ar is None:
                        if fmt == "mini":
                            outer_ar = 1.5 / 2.625
                        elif fmt == "standard":
                            outer_ar = 2.5 / 3.5
                        else:
                            outer_ar = outer_w_norm / outer_h_norm
                elif outer_ar is None and fmt:
                    if fmt == "mini":
                        outer_ar = 1.5 / 2.625
                    elif fmt == "standard":
                        outer_ar = 2.5 / 3.5

                insets = None
                if outer_r is not None and inner_r is not None and outer_w_norm is not None and outer_h_norm is not None:
                    try:
                        ox, oy, ow, oh = [float(v) for v in outer_r]
                        ix, iy, iw_n, ih_n = [float(v) for v in inner_r]
                        insets = [
                            float(np.clip((ix - ox) / ow, 0.0, 0.45)),
                            float(np.clip(((ox + ow) - (ix + iw_n)) / ow, 0.0, 0.45)),
                            float(np.clip((iy - oy) / oh, 0.0, 0.45)),
                            float(np.clip(((oy + oh) - (iy + ih_n)) / oh, 0.0, 0.45)),
                        ]
                    except Exception:
                        insets = None

                corner_insets = None
                if isinstance(corners_d, dict) and outer_r is not None and outer_w_norm is not None and outer_h_norm is not None:
                    try:
                        ox, oy, ow, oh = [float(v) for v in outer_r]
                        tl_x, tl_y = float(corners_d["tl"][0]), float(corners_d["tl"][1])
                        tr_x, tr_y = float(corners_d["tr"][0]), float(corners_d["tr"][1])
                        bl_x, bl_y = float(corners_d["bl"][0]), float(corners_d["bl"][1])
                        br_x, br_y = float(corners_d["br"][0]), float(corners_d["br"][1])
                        corner_insets = {
                            "tl": [float(np.clip((tl_x - ox) / ow, -0.15, 0.25)), float(np.clip((tl_y - oy) / oh, -0.15, 0.25))],
                            "tr": [float(np.clip(((ox + ow) - tr_x) / ow, -0.15, 0.25)), float(np.clip((tr_y - oy) / oh, -0.15, 0.25))],
                            "bl": [float(np.clip((bl_x - ox) / ow, -0.15, 0.25)), float(np.clip(((oy + oh) - bl_y) / oh, -0.15, 0.25))],
                            "br": [float(np.clip(((ox + ow) - br_x) / ow, -0.15, 0.25)), float(np.clip(((oy + oh) - br_y) / oh, -0.15, 0.25))],
                        }
                    except Exception:
                        corner_insets = None

                sample = {
                    "outer_ar": outer_ar,
                    "outer_w_norm": outer_w_norm,
                    "outer_h_norm": outer_h_norm,
                    "inner_insets_norm": insets,
                    "corner_insets_norm": corner_insets,
                    "card_format": fmt,
                }
                for side_n in target_sides:
                    if set_n and sub_n:
                        _get_bkt(buckets_sss, f"{set_n}|{sub_n}|{side_n}", set_raw, sub_raw, side_n)["geom_samples"].append(sample)
                    if set_n:
                        _get_bkt(buckets_ss, f"{set_n}|{side_n}", set_raw, "", side_n)["geom_samples"].append(sample)
                    if fmt:
                        _get_bkt(buckets_fs, f"{fmt}|{side_n}", fmt, "", side_n)["geom_samples"].append(sample)
            elif is_flag:
                explicit_defect_flags += 1
                s_ins_val = None
                try:
                    if uc.get("sleeve_inset_pct") is not None and float(uc.get("sleeve_inset_pct") or 0.0) > 0.0:
                        s_ins_val = float(np.clip(float(uc["sleeve_inset_pct"]), 0.0, 0.12))
                except Exception:
                    s_ins_val = None
                flag_sample = {
                    "error_type": err_type,
                    "holder_edge_false_positive": (err_type == "holder_edge_false_positive"),
                    "light_border_mode": (err_type == "false_light_border" or bool(uc.get("light_border_mode"))),
                    "sleeve_inset_pct": s_ins_val,
                    "bbox_norm": rec.get("bbox_norm") if (isinstance(rec.get("bbox_norm"), list) and len(rec.get("bbox_norm")) == 4) else None,
                }
                for side_n in target_sides:
                    if set_n and sub_n:
                        _get_bkt(buckets_sss, f"{set_n}|{sub_n}|{side_n}", set_raw, sub_raw, side_n)["flag_samples"].append(flag_sample)
                    if set_n:
                        _get_bkt(buckets_ss, f"{set_n}|{side_n}", set_raw, "", side_n)["flag_samples"].append(flag_sample)

    def _aggregate_bucket(bkt: dict, tier_name: str, min_geom_samples: int, min_flag_samples: int = 3) -> dict:
        g_samples = bkt["geom_samples"]
        f_samples = bkt["flag_samples"]

        ar_vals = [s["outer_ar"] for s in g_samples if s.get("outer_ar") is not None]
        w_vals = [s["outer_w_norm"] for s in g_samples if s.get("outer_w_norm") is not None]
        h_vals = [s["outer_h_norm"] for s in g_samples if s.get("outer_h_norm") is not None]
        inset_vals = [s["inner_insets_norm"] for s in g_samples if s.get("inner_insets_norm") is not None]
        corner_vals = [s["corner_insets_norm"] for s in g_samples if isinstance(s.get("corner_insets_norm"), dict)]
        fmt_vals = [s["card_format"] for s in g_samples if s.get("card_format")]

        maj_fmt = None
        if fmt_vals:
            counts: dict[str, int] = {}
            for fv in fmt_vals:
                counts[fv] = counts.get(fv, 0) + 1
            best_c = max(counts.values())
            for fv in reversed(fmt_vals):
                if counts[fv] == best_c:
                    maj_fmt = fv
                    break

        agg_corners = None
        if corner_vals:
            agg_corners = {
                ck: [
                    round(float(np.median([cv[ck][0] for cv in corner_vals])), 4),
                    round(float(np.median([cv[ck][1] for cv in corner_vals])), 4),
                ]
                for ck in ("tl", "tr", "bl", "br")
            }

        he_fp_cnt = sum(1 for fs in f_samples if fs.get("holder_edge_false_positive"))
        lb_cnt = sum(1 for fs in f_samples if fs.get("light_border_mode"))
        si_vals = [fs["sleeve_inset_pct"] for fs in f_samples if fs.get("sleeve_inset_pct") is not None]
        dismissed_regs = [
            {"bbox_norm": fs["bbox_norm"], "error_type": fs["error_type"]}
            for fs in f_samples
            if fs.get("bbox_norm") is not None
            and fs.get("error_type") in ("false_positive_artifact", "scanner_streak", "not_a_defect_artwork", "holder_edge_false_positive")
        ]
        active_ignored_regions = _cluster_ignored_defect_regions(dismissed_regs, min_count=min_flag_samples)

        he_fp_active = bool(he_fp_cnt >= min_flag_samples)
        lb_active = bool(lb_cnt >= min_flag_samples)
        si_active = round(float(np.median(si_vals)), 4) if len(si_vals) >= min_flag_samples else None

        geom_cnt = len(g_samples)
        flag_cnt = len(f_samples)
        tot_cnt = geom_cnt + flag_cnt
        geom_active = bool(geom_cnt >= min_geom_samples)
        flags_active = bool(he_fp_active or lb_active or (si_active is not None) or len(active_ignored_regions) > 0)

        return {
            "tier": tier_name,
            "set_name": bkt["set_name"],
            "subset": bkt["subset"],
            "side": bkt["side"],
            "geometry_sample_count": geom_cnt,
            "flag_sample_count": flag_cnt,
            "sample_count": tot_cnt,
            "geometry_active": geom_active,
            "flags_active": flags_active,
            "active": bool(geom_active or flags_active),
            "outer_ar": round(float(np.median(ar_vals)), 4) if ar_vals else None,
            "outer_w_norm": round(float(np.median(w_vals)), 4) if w_vals else None,
            "outer_h_norm": round(float(np.median(h_vals)), 4) if h_vals else None,
            "inner_insets_norm": (
                [round(float(np.median([iv[i] for iv in inset_vals])), 4) for i in range(4)]
                if inset_vals
                else None
            ),
            "corner_insets_norm": agg_corners,
            "card_format": maj_fmt,
            "holder_edge_false_positive": he_fp_active,
            "holder_edge_false_positive_count": he_fp_cnt,
            "light_border_mode": lb_active,
            "light_border_mode_count": lb_cnt,
            "sleeve_inset_pct": si_active,
            "sleeve_inset_count": len(si_vals),
            "ignored_defect_regions": active_ignored_regions,
        }

    def _aggregate_snap_bucket(sbkt: dict) -> dict:
        samps = sbkt.get("samples") or []
        pols = [s["gradient_polarity"] for s in samps if s.get("gradient_polarity")]
        maj_pol = None
        if pols:
            p_counts: dict[str, int] = {}
            for pv in pols:
                p_counts[pv] = p_counts.get(pv, 0) + 1
            maj_pol = max(p_counts.items(), key=lambda kv: kv[1])[0]
        strengths = [float(s["mean_edge_strength"]) for s in samps if s.get("mean_edge_strength") is not None]
        lumas = [float(s["border_luma_delta"]) for s in samps if s.get("border_luma_delta") is not None]
        ars = [float(s["card_aspect_ratio"]) for s in samps if s.get("card_aspect_ratio") is not None]
        ws = [float(s["outer_w_norm"]) for s in samps if s.get("outer_w_norm") is not None]
        hs = [float(s["outer_h_norm"]) for s in samps if s.get("outer_h_norm") is not None]
        fmts = [s["card_format"] for s in samps if s.get("card_format")]
        maj_fmt = fmts[-1] if fmts else None
        cnt = len(samps)
        return {
            "set_name": sbkt["set_name"],
            "subset": sbkt["subset"],
            "holder_type": sbkt["holder_type"],
            "side": sbkt["side"],
            "card_format": maj_fmt,
            "sample_count": cnt,
            "active": bool(cnt >= 3),
            "gradient_polarity": maj_pol,
            "mean_edge_strength": round(float(np.median(strengths)), 4) if strengths else None,
            "border_luma_delta": round(float(np.median(lumas)), 4) if lumas else None,
            "card_aspect_ratio": round(float(np.median(ars)), 4) if ars else None,
            "outer_w_norm": round(float(np.median(ws)), 4) if ws else None,
            "outer_h_norm": round(float(np.median(hs)), 4) if hs else None,
        }

    assisted_edge_snap_priors = {
        k: _aggregate_snap_bucket(v) for k, v in snap_buckets.items()
    }

    now_iso = datetime.now().isoformat(timespec="seconds")
    payload = {
        "schema_version": 2,
        "updated_at": now_iso,
        "last_rebuilt_at": now_iso,
        "explicit_geometry_edits": explicit_geometry_edits,
        "explicit_defect_flags": explicit_defect_flags,
        "assisted_edge_snap_edits": assisted_edge_snap_edits,
        "total_explicit_edits": explicit_geometry_edits + explicit_defect_flags + assisted_edge_snap_edits,
        "tiers": {
            "set_subset_side": {
                k: _aggregate_bucket(v, "set_subset_side", 3, 3) for k, v in buckets_sss.items()
            },
            "set_side": {
                k: _aggregate_bucket(v, "set_side", 5, 3) for k, v in buckets_ss.items()
            },
            "format_side": {
                k: _aggregate_bucket(v, "format_side", 5, 3) for k, v in buckets_fs.items()
            },
        },
        "assisted_edge_snap_priors": assisted_edge_snap_priors,
    }

    out_p.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(out_p.with_suffix(".lock")):
        atomic_write_text(out_p, json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    try:
        resolved_out = str(out_p.resolve())
        if _LEARNED_PRIORS_CACHE.get("path") == resolved_out:
            _LEARNED_PRIORS_CACHE["sig"] = None
    except Exception:
        _LEARNED_PRIORS_CACHE["sig"] = None

    return payload


def lookup_learned_prior(
    set_name: str = "",
    subset: str = "",
    side: str = "front",
    priors_path: Optional[Path] = None,
    card_format_hint: str = "",
) -> Optional[dict]:
    """
    Looks up an active learned geometry & defect-exclusion prior using mtime-based caching.
    Follows the 3-tier hierarchy:
      1. `(set_name, subset, side)` (`geometry_sample_count >= 3` or `flags_active`)
      2. `(set_name, side)` (`geometry_sample_count >= 5` or `flags_active`)
      3. `(card_format, side)` (`geometry_sample_count >= 5` or `flags_active`)
    """
    p = Path(priors_path) if priors_path is not None else LEARNED_SET_PRIORS_FILE
    if not p.exists():
        return None
    try:
        st = p.stat()
        p_res = str(p.resolve())
        sig = (p_res, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size))
        if _LEARNED_PRIORS_CACHE.get("path") == p_res and _LEARNED_PRIORS_CACHE.get("sig") == sig:
            data = _LEARNED_PRIORS_CACHE.get("data")
        else:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            _LEARNED_PRIORS_CACHE["path"] = p_res
            _LEARNED_PRIORS_CACHE["sig"] = sig
            _LEARNED_PRIORS_CACHE["data"] = data
    except Exception:
        return None

    tiers = data.get("tiers") if isinstance(data, dict) else None
    if not isinstance(tiers, dict):
        return None

    set_n = _norm_prior_token(set_name)
    sub_n = _norm_prior_token(subset)
    side_n = "back" if str(side or "").strip().lower() == "back" else "front"
    fmt_n = _norm_prior_token(card_format_hint)

    candidates: list[tuple[str, str, int]] = []
    if set_n and sub_n:
        candidates.append(("set_subset_side", f"{set_n}|{sub_n}|{side_n}", 3))
    if set_n:
        candidates.append(("set_side", f"{set_n}|{side_n}", 5))
    if fmt_n in ("standard", "mini", "oversized", "non_standard"):
        candidates.append(("format_side", f"{fmt_n}|{side_n}", 5))

    for tier_name, b_key, min_cnt in candidates:
        tier_map = tiers.get(tier_name)
        if not isinstance(tier_map, dict):
            continue
        entry = tier_map.get(b_key)
        if not isinstance(entry, dict):
            continue
        cnt = int(entry.get("sample_count") or 0)
        g_cnt = int(entry.get("geometry_sample_count", cnt) or 0)
        f_active = bool(entry.get("flags_active", False))
        g_active = bool(entry.get("geometry_active", g_cnt >= min_cnt))
        if bool(entry.get("active")) and (g_active or f_active or cnt >= min_cnt):
            res = dict(entry)
            res["prior_key"] = f"{tier_name}:{b_key}"
            res["prior_sample_count"] = cnt
            disp_set = str(entry.get("set_name") or set_name or b_key.split("|")[0]).strip()
            disp_sub = str(entry.get("subset") or subset or "").strip()
            if tier_name == "set_subset_side" and disp_sub:
                res["bucket"] = f"{disp_set} | {disp_sub} | {side_n}"
            else:
                res["bucket"] = f"{disp_set} | {side_n}"
            return res

    return None


def get_grading_learning_summary(
    feedback_log_path: Optional[Path] = None,
    priors_path: Optional[Path] = None,
) -> dict:
    """
    Returns an explicit-only grading learning summary for the UI & diagnostics:
      - Confirms untouched cards are NEVER assumed perfect or used for training.
      - Reports explicit geometry edits, explicit defect flags, active learned sets
        (>= 3 samples), and pending sets (1–2 samples).
    """
    log_p = Path(feedback_log_path) if feedback_log_path is not None else GRADING_FEEDBACK_LOG_FILE
    out_p = Path(priors_path) if priors_path is not None else LEARNED_SET_PRIORS_FILE

    data: Optional[dict] = None
    if out_p.exists():
        try:
            loaded = json.loads(out_p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("tiers"), dict):
                data = loaded
        except Exception:
            data = None

    if data is None and log_p.exists():
        try:
            data = rebuild_learned_set_priors(feedback_log_path=log_p, priors_path=out_p)
        except Exception:
            data = None

    explicit_geom = int((data or {}).get("explicit_geometry_edits") or 0)
    explicit_flags = int((data or {}).get("explicit_defect_flags") or 0)
    last_rebuilt_at = (data or {}).get("last_rebuilt_at") or (data or {}).get("updated_at") or None

    # Fallback count from log if priors file was v1 schema without top-level counts
    if data is not None and "explicit_geometry_edits" not in data and log_p.exists():
        try:
            for line in log_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s:
                    continue
                rec = json.loads(s)
                if not isinstance(rec, dict):
                    continue
                et = str(rec.get("error_type") or "").strip()
                if et == "manual_geometry_update":
                    explicit_geom += 1
                elif et:
                    explicit_flags += 1
        except Exception:
            pass

    active_sets: list[dict] = []
    pending_sets: list[dict] = []

    tiers = (data or {}).get("tiers") if isinstance((data or {}).get("tiers"), dict) else {}
    for tier_name in ("set_subset_side", "set_side", "format_side"):
        tier_map = tiers.get(tier_name)
        if not isinstance(tier_map, dict):
            continue
        for b_key, entry in tier_map.items():
            if not isinstance(entry, dict):
                continue
            parts = str(b_key).split("|")
            disp_set = str(entry.get("set_name") or (parts[0] if parts else "")).strip()
            disp_sub = str(entry.get("subset") or (parts[1] if len(parts) >= 3 else "")).strip()
            disp_side = str(entry.get("side") or (parts[-1] if parts else "front")).strip().lower()
            bucket_label = (
                f"{disp_set} | {disp_sub} | {disp_side}"
                if (tier_name == "set_subset_side" and disp_sub)
                else f"{disp_set} | {disp_side}"
            )
            g_cnt = int(entry.get("geometry_sample_count", entry.get("sample_count", 0)) or 0)
            f_cnt = int(entry.get("flag_sample_count", 0) or 0)
            tot_cnt = int(entry.get("sample_count", g_cnt + f_cnt) or 0)
            if tot_cnt <= 0:
                continue

            priors_active: list[str] = []
            if entry.get("inner_insets_norm") is not None:
                priors_active.append("Inner Centering")
            if entry.get("outer_w_norm") is not None and entry.get("outer_h_norm") is not None:
                priors_active.append("Outer Box")
            if entry.get("corner_insets_norm") is not None:
                priors_active.append("Corner Insets")
            if (
                bool(entry.get("holder_edge_false_positive"))
                or bool(entry.get("light_border_mode"))
                or (entry.get("sleeve_inset_pct") is not None)
                or bool(entry.get("ignored_defect_regions"))
            ):
                priors_active.append("Holder/Defect Exclusions")

            row_summary = {
                "bucket": bucket_label,
                "tier": tier_name,
                "set_name": disp_set,
                "subset": disp_sub,
                "side": disp_side,
                "sample_count": tot_cnt,
                "geometry_samples": g_cnt,
                "flag_samples": f_cnt,
                "priors_active": priors_active,
                "holder_edge_false_positive": bool(entry.get("holder_edge_false_positive", False)),
                "light_border_mode": bool(entry.get("light_border_mode", False)),
                "sleeve_inset_pct": (
                    float(entry["sleeve_inset_pct"])
                    if entry.get("sleeve_inset_pct") is not None
                    else None
                ),
            }
            if bool(entry.get("active")):
                active_sets.append(row_summary)
            else:
                pending_sets.append(row_summary)

    active_sets.sort(key=lambda r: (-int(r["sample_count"]), r["tier"], r["bucket"]))
    pending_sets.sort(key=lambda r: (-int(r["sample_count"]), r["tier"], r["bucket"]))

    snap_priors_map = (data or {}).get("assisted_edge_snap_priors") if isinstance((data or {}).get("assisted_edge_snap_priors"), dict) else {}
    assisted_edge_snap_priors_list: list[dict] = []
    for skey, s_entry in snap_priors_map.items():
        if not isinstance(s_entry, dict):
            continue
        s_cnt = int(s_entry.get("sample_count") or 0)
        if s_cnt <= 0:
            continue
        s_set = str(s_entry.get("set_name") or "").strip()
        s_sub = str(s_entry.get("subset") or "").strip()
        s_holder = str(s_entry.get("holder_type") or "raw").strip()
        s_side = str(s_entry.get("side") or "front").strip().lower()
        assisted_edge_snap_priors_list.append({
            "key": skey,
            "bucket": " | ".join([p_x for p_x in (s_set, s_sub, s_holder, s_side) if p_x]),
            "set_name": s_set,
            "subset": s_sub,
            "holder_type": s_holder,
            "side": s_side,
            "card_format": s_entry.get("card_format"),
            "sample_count": s_cnt,
            "active": bool(s_entry.get("active", s_cnt >= 3)),
            "gradient_polarity": s_entry.get("gradient_polarity"),
            "mean_edge_strength": s_entry.get("mean_edge_strength"),
            "border_luma_delta": s_entry.get("border_luma_delta"),
            "card_aspect_ratio": s_entry.get("card_aspect_ratio"),
            "outer_w_norm": s_entry.get("outer_w_norm"),
            "outer_h_norm": s_entry.get("outer_h_norm"),
        })
    assisted_edge_snap_priors_list.sort(key=lambda r: (-int(r["sample_count"]), r["bucket"]))
    assisted_snap_edits = int((data or {}).get("assisted_edge_snap_edits") or sum(r["sample_count"] for r in assisted_edge_snap_priors_list))

    return {
        "ok": True,
        "untouched_cards_ignored": True,
        "policy": "Untouched cards are never assumed perfect or used for training — only explicit centering, corner, and defect-flag edits teach the model.",
        "explicit_geometry_edits": explicit_geom,
        "explicit_defect_flags": explicit_flags,
        "assisted_edge_snap_edits": assisted_snap_edits,
        "total_explicit_edits": explicit_geom + explicit_flags + assisted_snap_edits,
        "active_set_count": len(active_sets),
        "pending_set_count": len(pending_sets),
        "last_rebuilt_at": last_rebuilt_at,
        "active_sets": active_sets,
        "pending_sets": pending_sets,
        "assisted_edge_snap_prior_count": len(assisted_edge_snap_priors_list),
        "assisted_edge_snap_priors": assisted_edge_snap_priors_list,
    }


def update_card_grading_geometry(
    target_type: str,
    sku: str,
    batch_name: str = "",
    payload: Optional[dict] = None,
    *,
    session_id: Optional[str] = None,
) -> dict:
    """
    Persists manual per-side `outer_card_rect`, `inner_frame_rect`, and/or 4 `corners`
    points (`tl`, `tr`, `bl`, `br`) into `overrides.manual_geometry`, logs the correction
    to `grading_feedback_log.jsonl`, and immediately re-evaluates centering, corners/edges,
    PSA/BGS estimates, and cache-only ROI.
    """
    p = payload if isinstance(payload, dict) else {}
    eff_session_id = str(session_id or p.get("session_id") or p.get("sessionId") or "").strip() or None
    side_raw = str(p.get("side") or "Front").strip().lower()
    side_key = "back" if side_raw == "back" else "front"
    reprocess = bool(p.get("reprocess", False))

    insp = inspect_card_grading_diagnostics(target_type=target_type, sku=sku, batch_name=batch_name)
    if not insp.get("success"):
        return insp

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p = resolved["front_path"] or resolved["back_path"]
    b_p = resolved["back_path"] or resolved["front_path"]
    diag_path = get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (f_p.name if f_p else "")),
    )
    if eff_session_id:
        from Core.image_deskew import ensure_deep_dive_session_snapshot
        ensure_deep_dive_session_snapshot(
            eff_session_id,
            resolved["sku"],
            resolved["front_path"],
            resolved["back_path"],
            corner_path=resolved.get("corners_path"),
            diag_path=diag_path,
        )

    diag = insp["diagnostics"]
    ov = _default_grading_overrides()
    if isinstance(diag.get("overrides"), dict):
        ov.update(diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    side_geom = dict(man_geom.get(side_key) or {})

    grades_before = {
        "Est_PSA": str(row_d.get("Est_PSA") or (diag.get("grades") or {}).get("psa", {}).get("overall", "")),
        "Est_BGS": str(row_d.get("Est_BGS") or (diag.get("grades") or {}).get("bgs", {}).get("overall", "")),
        "Sub_Centering": str(row_d.get("Sub_Centering") or ""),
        "Sub_Corners": str(row_d.get("Sub_Corners") or ""),
        "Sub_Edges": str(row_d.get("Sub_Edges") or ""),
        "Sub_Surface": str(row_d.get("Sub_Surface") or ""),
    }

    def _clean_rect(raw_r):
        if not (isinstance(raw_r, (list, tuple)) and len(raw_r) == 4):
            return None
        rx, ry, rw, rh = [float(v) for v in raw_r]
        rx = float(np.clip(rx, 0.0, 0.95))
        ry = float(np.clip(ry, 0.0, 0.95))
        rw = float(np.clip(rw, 0.05, 1.0 - rx))
        rh = float(np.clip(rh, 0.05, 1.0 - ry))
        return [round(rx, 4), round(ry, 4), round(rw, 4), round(rh, 4)]

    outer_r = _clean_rect(p.get("outer_card_rect"))
    raw_inner_in = p.get("inner_frame_rect") if p.get("inner_frame_rect") is not None else p.get("inner_design_rect")
    inner_r = _clean_rect(raw_inner_in)
    raw_corners = p.get("corners")

    if isinstance(raw_corners, dict):
        clean_c = {}
        for ck in ("tl", "tr", "bl", "br"):
            pt = raw_corners.get(ck)
            if isinstance(pt, (list, tuple)) and len(pt) == 2:
                clean_c[ck] = [
                    round(float(np.clip(float(pt[0]), 0.0, 1.0)), 4),
                    round(float(np.clip(float(pt[1]), 0.0, 1.0)), 4),
                ]
        if len(clean_c) == 4:
            side_geom["corners"] = clean_c
            if outer_r is None:
                xs = [clean_c[k][0] for k in ("tl", "tr", "bl", "br")]
                ys = [clean_c[k][1] for k in ("tl", "tr", "bl", "br")]
                outer_r = _clean_rect([min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)])

    if outer_r is not None:
        side_geom["outer_card_rect"] = outer_r
    if inner_r is not None:
        side_geom["inner_frame_rect"] = inner_r
    elif str(p.get("source") or "").strip().lower() == "centering_gauge":
        side_geom.pop("inner_frame_rect", None)

    if "skew_deg" in p and p.get("skew_deg") is not None:
        try:
            skew_val = round(float(np.clip(float(p.get("skew_deg")), -6.0, 6.0)), 2)
            side_geom["skew_deg"] = skew_val
        except Exception:
            pass

    if "card_format" in p and p.get("card_format") is not None:
        fmt_val = str(p.get("card_format") or "").strip().lower()
        if fmt_val in ("standard", "mini", "oversized", "non_standard"):
            side_geom["card_format"] = fmt_val
        elif fmt_val == "auto":
            side_geom.pop("card_format", None)

    man_geom[side_key] = side_geom
    ov["manual_geometry"] = man_geom
    ov["centering_manual_override"] = True

    card_meta = {
        "set_name": str(row_d.get("Set") or ""),
        "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
        "Centering_Manual_Override": "True",
    }

    if reprocess:
        with Image.open(f_p) as fim:
            f_img = fim.convert("RGB")
        with Image.open(b_p) as bim:
            b_img = bim.convert("RGB")
        csv_grade, updated_diag = estimate_card_pregrade(
            f_img,
            b_img,
            overrides=ov,
            return_diagnostics=True,
            diagnostics_path=diag_path,
            sku=resolved["sku"],
            front_file=f_p.name,
            back_file=b_p.name,
            source_images_meta=diag.get("source_images"),
            card_meta=card_meta,
            batch_geometry=diag.get("batch_geometry") if isinstance(diag.get("batch_geometry"), dict) else None,
        )
        side_w, side_h = (int(b_img.width), int(b_img.height)) if side_key == "back" else (int(f_img.width), int(f_img.height))
        did_reprocess = True
    else:
        # Lightweight save: persist manual_geometry & update diagnostics["centering"][side_key]
        # + live centering ratios WITHOUT triggering full estimate_card_pregrade image rescan.
        side_p = b_p if side_key == "back" else f_p
        src_imgs = diag.get("source_images") if isinstance(diag.get("source_images"), dict) else {}
        sz_key = "back_size" if side_key == "back" else "front_size"
        if isinstance(src_imgs.get(sz_key), (list, tuple)) and len(src_imgs[sz_key]) == 2:
            side_w, side_h = int(src_imgs[sz_key][0]), int(src_imgs[sz_key][1])
        else:
            with Image.open(side_p) as sim_sz:
                side_w, side_h = int(sim_sz.width), int(sim_sz.height)

        diag_mut = json.loads(json.dumps(diag))
        cent_all = dict(diag_mut.get("centering") or {})
        sc = dict(cent_all.get(side_key) or {})

        eff_outer = side_geom.get("outer_card_rect") or sc.get("outer_card_rect") or [0.05, 0.05, 0.90, 0.90]
        sc["outer_card_rect"] = [round(float(v), 4) for v in eff_outer]
        if isinstance(side_geom.get("corners"), dict) and len(side_geom["corners"]) == 4:
            sc["corners"] = dict(side_geom["corners"])
        elif outer_r is not None:
            ox_c, oy_c, ow_c, oh_c = sc["outer_card_rect"]
            sc["corners"] = {
                "tl": [ox_c, oy_c],
                "tr": [round(ox_c + ow_c, 4), oy_c],
                "bl": [ox_c, round(oy_c + oh_c, 4)],
                "br": [round(ox_c + ow_c, 4), round(oy_c + oh_c, 4)],
            }
        if "skew_deg" in side_geom:
            sc["skew_deg"] = side_geom["skew_deg"]
        if "card_format" in side_geom:
            sc["card_format"] = side_geom["card_format"]
        elif "card_format" in p and str(p.get("card_format") or "").strip().lower() == "auto":
            sc["card_format"] = _infer_card_format_from_box_dims(
                int(round(sc["outer_card_rect"][2] * side_w)),
                int(round(sc["outer_card_rect"][3] * side_h)),
            )

        if side_geom.get("inner_frame_rect") is not None:
            sc["inner_frame_rect"] = [round(float(v), 4) for v in side_geom["inner_frame_rect"]]
            sc["inner_design_rect"] = list(sc["inner_frame_rect"])
            ratios = _compute_centering_from_norm_rects(sc["outer_card_rect"], sc["inner_frame_rect"], iw=side_w, ih=side_h)
            sc.update(ratios)
        elif isinstance(sc.get("inner_frame_rect"), list) and len(sc["inner_frame_rect"]) == 4:
            # Clamp existing inner rect inside updated outer rect and recompute live ratios
            ox_c, oy_c, ow_c, oh_c = sc["outer_card_rect"]
            ix_old, iy_old, iw_old, ih_old = [float(v) for v in sc["inner_frame_rect"]]
            ix_n = float(np.clip(ix_old, ox_c + 0.002, ox_c + ow_c - 0.02))
            iy_n = float(np.clip(iy_old, oy_c + 0.002, oy_c + oh_c - 0.02))
            iw_n = float(np.clip(iw_old, 0.015, (ox_c + ow_c) - ix_n - 0.002))
            ih_n = float(np.clip(ih_old, 0.015, (oy_c + oh_c) - iy_n - 0.002))
            sc["inner_frame_rect"] = [round(ix_n, 4), round(iy_n, 4), round(iw_n, 4), round(ih_n, 4)]
            sc["inner_design_rect"] = list(sc["inner_frame_rect"])
            ratios = _compute_centering_from_norm_rects(sc["outer_card_rect"], sc["inner_frame_rect"], iw=side_w, ih=side_h)
            sc.update(ratios)

        sc["geometry_source"] = "manual_override"
        cent_all[side_key] = sc
        diag_mut["centering"] = cent_all

        csv_grade, updated_diag = recompute_grades_from_diagnostics(diag_mut, overrides=ov)
        save_grading_diagnostics(diag_path, updated_diag)
        did_reprocess = False

    df = _apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if "Centering_Manual_Override" not in df.columns:
        df["Centering_Manual_Override"] = ""
    df.at[r_idx, "Centering_Manual_Override"] = "True"
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        extra_rows = {"rows": saved_df.to_dict(orient="records")}
    else:
        man_p = resolved["manifest_path"]
        atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
        updated_card = df.loc[r_idx].to_dict()
        extra_rows = {"cards": df.to_dict(orient="records")}

    grades_after = {
        "Est_PSA": str(updated_card.get("Est_PSA") or ""),
        "Est_BGS": str(updated_card.get("Est_BGS") or ""),
        "Sub_Centering": str(updated_card.get("Sub_Centering") or ""),
        "Sub_Corners": str(updated_card.get("Sub_Corners") or ""),
        "Sub_Edges": str(updated_card.get("Sub_Edges") or ""),
        "Sub_Surface": str(updated_card.get("Sub_Surface") or ""),
    }

    side_cent = (updated_diag.get("centering") or {}).get(side_key) or {}
    resolved_outer = side_cent.get("outer_card_rect")
    resolved_ar = None
    if isinstance(resolved_outer, list) and len(resolved_outer) == 4:
        try:
            ow_px = float(resolved_outer[2]) * float(side_w)
            oh_px = float(resolved_outer[3]) * float(side_h)
            if ow_px > 0.0 and oh_px > 0.0:
                resolved_ar = round(ow_px / oh_px, 4)
        except Exception:
            resolved_ar = None

    feedback_record = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "target_type": resolved["target_type"],
        "batch_name": resolved["batch_name"],
        "sku": resolved["sku"],
        "card_metadata": {
            "Set": str(row_d.get("Set") or ""),
            "Subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
            "Card_Number": str(row_d.get("Card Number") or row_d.get("Card_Number") or ""),
            "Player": str(row_d.get("Player") or ""),
        },
        "image_size": [int(side_w), int(side_h)],
        "error_type": "manual_geometry_update",
        "side": "Back" if side_key == "back" else "Front",
        "user_correction": side_geom,
        "resolved_geometry": {
            "outer_card_rect": resolved_outer,
            "inner_frame_rect": side_cent.get("inner_frame_rect"),
            "corners": side_cent.get("corners"),
            "card_format": side_cent.get("card_format"),
            "outer_ar": resolved_ar,
        },
        "grades_before": grades_before,
        "grades_after": grades_after,
    }
    CACHE_GRADING_FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(GRADING_FEEDBACK_LOG_FILE.with_suffix(".lock")):
        with open(GRADING_FEEDBACK_LOG_FILE, "a", encoding="utf-8") as fb_f:
            fb_f.write(json.dumps(feedback_record, ensure_ascii=False) + "\n")
    try:
        rebuild_learned_set_priors()
    except Exception:
        pass

    # Persist v0.28.0 Centering Calibration Prior (`Cache/System/centering_priors.json`)
    if side_key == "front" and isinstance(resolved_outer, list) and len(resolved_outer) == 4:
        resolved_inner = side_cent.get("inner_frame_rect")
        if isinstance(resolved_inner, list) and len(resolved_inner) == 4 and str(row_d.get("Set") or "").strip():
            try:
                from Core.centering_calibration import (
                    infer_frame_edge_polarity,
                    record_manual_centering_calibration,
                )

                _pol_cal = "any"
                if f_p is not None and Path(f_p).exists():
                    with Image.open(f_p) as _cal_im:
                        _pol_cal = infer_frame_edge_polarity(_cal_im.convert("RGB"), resolved_outer, resolved_inner)
                _ori_cal = str(side_cent.get("orientation") or ("landscape" if side_w > side_h else "portrait"))
                _holder_cal = str(p.get("holder_type") or ("sleeve" if side_cent.get("sleeve_detected") else "raw"))
                record_manual_centering_calibration(
                    set_name=str(row_d.get("Set") or ""),
                    design_family=str(row_d.get("Subset") or row_d.get("Subset_Parallel") or "Base"),
                    orientation=_ori_cal,
                    holder_type=_holder_cal,
                    outer_box=resolved_outer,
                    inner_box=resolved_inner,
                    edge_polarity=_pol_cal,
                )
            except Exception:
                pass

    return {
        "success": True,
        "sku": resolved["sku"],
        "card": updated_card,
        "diagnostics": updated_diag,
        "gradesBefore": grades_before,
        "gradesAfter": grades_after,
        "feedbackLogged": True,
        "reprocessed": did_reprocess,
        **extra_rows,
    }

def auto_place_inner_box_for_card(
    target_type: str,
    sku: str,
    batch_name: str = "",
    side: str = "Front",
    outer_card_rect: Any = None,
    card_size: str = "auto",
    save: bool = True,
    *,
    session_id: Optional[str] = None,
) -> dict:
    """
    Auto-detects `inner_design_rect` (aliased as `inner_frame_rect`) strictly inside the
    provided or saved `outer_card_rect` for a single card side, updates `overrides.manual_geometry`
    and `diagnostics["centering"][side_key]` WITHOUT triggering full `estimate_card_pregrade(...)`
    or wiping confirmed defects, and optionally persists diagnostics & manifest/inventory centering.
    """
    eff_session_id = str(session_id or "").strip() or None
    side_raw = str(side or "Front").strip().lower()
    side_key = "back" if side_raw == "back" else "front"
    side_label = "Back" if side_key == "back" else "Front"

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p: Optional[Path] = resolved["front_path"] or resolved["back_path"]
    b_p: Optional[Path] = resolved["back_path"] or resolved["front_path"]
    side_p = b_p if side_key == "back" else f_p
    if side_p is None or not side_p.exists():
        return {"success": False, "error": f"{side_label} image not found for SKU {resolved['sku']}."}

    diag_path = get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (f_p.name if f_p else "")),
    )
    if eff_session_id:
        from Core.image_deskew import ensure_deep_dive_session_snapshot
        ensure_deep_dive_session_snapshot(
            eff_session_id,
            resolved["sku"],
            resolved["front_path"],
            resolved["back_path"],
            corner_path=resolved.get("corners_path"),
            diag_path=diag_path,
        )
    diag = load_grading_diagnostics(diag_path)
    if diag is None:
        insp = inspect_card_grading_diagnostics(target_type=target_type, sku=sku, batch_name=batch_name)
        if not insp.get("success"):
            return insp
        diag = insp["diagnostics"]

    ov = _default_grading_overrides()
    if isinstance(diag.get("overrides"), dict):
        ov.update(diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    side_geom = dict(man_geom.get(side_key) or {})
    cent_all = dict(diag.get("centering") or {})
    existing_sc = dict(cent_all.get(side_key) or {})

    # Resolve outer_card_rect: explicit arg > manual_geometry > diagnostics centering > full frame
    cand_outer = (
        outer_card_rect
        if (isinstance(outer_card_rect, (list, tuple)) and len(outer_card_rect) == 4)
        else (
            side_geom.get("outer_card_rect")
            if (isinstance(side_geom.get("outer_card_rect"), (list, tuple)) and len(side_geom["outer_card_rect"]) == 4)
            else (
                existing_sc.get("outer_card_rect")
                if (isinstance(existing_sc.get("outer_card_rect"), (list, tuple)) and len(existing_sc["outer_card_rect"]) == 4)
                else [0.05, 0.05, 0.90, 0.90]
            )
        )
    )

    sz_clean = str(card_size or "auto").strip().lower()
    if sz_clean == "auto":
        sz_clean = str(side_geom.get("card_format") or existing_sc.get("card_format") or "standard").strip().lower()
    if sz_clean not in ("standard", "mini", "oversized", "non_standard"):
        sz_clean = "standard"

    with Image.open(side_p) as sim:
        side_img = sim.convert("RGB")
        inner_res = redetect_inner_box_from_outer(side_img, list(cand_outer), card_size=sz_clean)

    clean_outer = inner_res["outer_card_rect"]
    clean_inner = inner_res["inner_design_rect"]

    side_geom["outer_card_rect"] = list(clean_outer)
    side_geom["inner_frame_rect"] = list(clean_inner)
    if str(card_size or "auto").strip().lower() in ("standard", "mini", "oversized"):
        side_geom["card_format"] = str(card_size).strip().lower()
    man_geom[side_key] = side_geom
    ov["manual_geometry"] = man_geom

    diag_mut = json.loads(json.dumps(diag))
    cent_mut = dict(diag_mut.get("centering") or {})
    sc_mut = dict(cent_mut.get(side_key) or {})
    sc_mut.update({
        "outer_card_rect": list(clean_outer),
        "inner_frame_rect": list(clean_inner),
        "inner_design_rect": list(clean_inner),
        "lr_left": inner_res["left_pct"],
        "lr_right": inner_res["right_pct"],
        "lr": inner_res["lr_text"],
        "lr_ratio": inner_res["lr_ratio"],
        "lr_text": inner_res["lr_text"],
        "tb_top": inner_res["top_pct"],
        "tb_bottom": inner_res["bottom_pct"],
        "tb": inner_res["tb_text"],
        "tb_ratio": inner_res["tb_ratio"],
        "tb_text": inner_res["tb_text"],
        "sub_centering": inner_res["centering_subgrade"],
        "centering_subgrade": inner_res["centering_subgrade"],
        "borderless_detected": inner_res["borderless_detected"],
        "card_format": inner_res["card_format"],
        "orientation": inner_res["orientation"],
        "geometry_source": "manual_override",
    })
    if not isinstance(sc_mut.get("corners"), dict):
        ox_c, oy_c, ow_c, oh_c = clean_outer
        sc_mut["corners"] = {
            "tl": [ox_c, oy_c],
            "tr": [round(ox_c + ow_c, 4), oy_c],
            "bl": [ox_c, round(oy_c + oh_c, 4)],
            "br": [round(ox_c + ow_c, 4), round(oy_c + oh_c, 4)],
        }
    cent_mut[side_key] = sc_mut
    diag_mut["centering"] = cent_mut

    csv_grade, updated_diag = recompute_grades_from_diagnostics(diag_mut, overrides=ov)

    extra_rows: dict[str, Any] = {}
    if save:
        save_grading_diagnostics(diag_path, updated_diag)
        df = _apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
        if is_inv:
            saved_df = save_inventory_df(df)
            updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
            extra_rows = {"rows": saved_df.to_dict(orient="records")}
        else:
            man_p = resolved["manifest_path"]
            atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
            updated_card = df.loc[r_idx].to_dict()
            extra_rows = {"cards": df.to_dict(orient="records")}
    else:
        updated_card = dict(row_d)
        updated_card.update(csv_grade)

    return {
        "success": True,
        "sku": resolved["sku"],
        "side": side_label,
        "outer_card_rect": list(clean_outer),
        "inner_design_rect": list(clean_inner),
        "inner_frame_rect": list(clean_inner),
        "centering": updated_diag["centering"][side_key],
        "diagnostics": updated_diag,
        "card": updated_card,
        "reprocessed": False,
        **extra_rows,
    }


def _clean_xywh_rect(raw_r: Any) -> Optional[list[float]]:
    if not (isinstance(raw_r, (list, tuple)) and len(raw_r) == 4):
        return None
    try:
        rx, ry, rw, rh = [float(v) for v in raw_r]
    except Exception:
        return None
    rx = float(np.clip(rx, 0.0, 0.95))
    ry = float(np.clip(ry, 0.0, 0.95))
    rw = float(np.clip(rw, 0.05, 1.0 - rx))
    rh = float(np.clip(rh, 0.05, 1.0 - ry))
    return [round(rx, 4), round(ry, 4), round(rw, 4), round(rh, 4)]


def _clean_corners_dict(raw_corners: Any) -> Optional[dict[str, list[float]]]:
    if not isinstance(raw_corners, dict):
        return None
    clean_c: dict[str, list[float]] = {}
    for ck in ("tl", "tr", "bl", "br"):
        pt = raw_corners.get(ck)
        if not (isinstance(pt, (list, tuple)) and len(pt) == 2):
            return None
        try:
            clean_c[ck] = [
                round(float(np.clip(float(pt[0]), 0.0, 1.0)), 4),
                round(float(np.clip(float(pt[1]), 0.0, 1.0)), 4),
            ]
        except Exception:
            return None
    return clean_c


def _save_updated_card_row(resolved: dict, csv_grade: dict) -> tuple[dict, dict]:
    df = resolved["df"]
    r_idx = resolved["r_idx"]
    is_inv = resolved["target_type"] == "inventory"
    df = _apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        return updated_card, {"rows": saved_df.to_dict(orient="records")}
    man_p = resolved["manifest_path"]
    atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
    updated_card = df.loc[r_idx].to_dict()
    return updated_card, {"cards": df.to_dict(orient="records")}


def _rebuild_corners_sheet_safe(
    f_p: Optional[Path],
    b_p: Optional[Path],
    c_p: Optional[Path],
    f_outer_xywh: Optional[list[float]],
    b_outer_xywh: Optional[list[float]],
) -> Optional[Path]:
    if c_p is None or f_p is None or b_p is None or not f_p.exists() or not b_p.exists():
        return None
    try:
        with Image.open(f_p) as fim:
            f_im = fim.convert("RGB")
        with Image.open(b_p) as bim:
            b_im = bim.convert("RGB")
        f_box = _box_from_norm(f_outer_xywh, f_im) or detect_physical_card_box(f_im)
        b_box = _box_from_norm(b_outer_xywh, b_im) or detect_physical_card_box(b_im)
        c_im = build_corners_inspection_sheet(f_im, b_im, front_box=f_box, back_box=b_box)
        tmp_c = c_p.with_suffix(".tmp.jpg")
        c_im.save(tmp_c, format="JPEG", quality=92)
        os.replace(str(tmp_c), str(c_p))
        invalidate_image_caches(c_p)
        return c_p
    except Exception:
        return None


def run_assisted_edge_snap_for_sku(
    sku: str,
    side: str,
    rough_outer_rect_norm: Any,
    *,
    straighten_deg: float = 0.0,
    band_ratio: float = 0.028,
    card_format: Optional[str] = None,
    target_type: str = "inventory",
    batch_name: str = "",
    rect_format: str = "auto",
) -> dict:
    """
    Read-only Assisted Edge Snap wrapper for a SKU/side.
    NEVER mutates any image, diagnostics, or CSV on disk.
    Accepts `[x1, y1, x2, y2]` (`*_norm`) or `[x, y, w, h]` when `rect_format="xywh"`.
    """
    from Core.image_deskew import assisted_snap_card_edges, rect_xywh_to_xyxy

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    side_raw = str(side or "Front").strip().lower()
    side_key = "back" if side_raw == "back" else "front"
    side_label = "Back" if side_key == "back" else "Front"

    side_p = (resolved["back_path"] or resolved["front_path"]) if side_key == "back" else (resolved["front_path"] or resolved["back_path"])
    if side_p is None or not side_p.exists():
        return {"success": False, "error": f"{side_label} image not found for SKU {resolved['sku']}."}

    if not (isinstance(rough_outer_rect_norm, (list, tuple)) and len(rough_outer_rect_norm) == 4):
        return {"success": False, "error": "rough_outer_rect_norm must be a 4-element rect."}

    if str(rect_format or "auto").strip().lower() == "xywh":
        rough_xyxy = rect_xywh_to_xyxy(list(rough_outer_rect_norm))
    else:
        rough_xyxy = [float(v) for v in rough_outer_rect_norm]

    if not rough_xyxy:
        return {"success": False, "error": "Invalid rough_outer_rect_norm."}

    snap_res = assisted_snap_card_edges(
        side_p,
        rough_xyxy,
        straighten_deg=float(straighten_deg or 0.0),
        band_ratio=float(band_ratio or 0.028),
        card_format=card_format,
    )
    return {
        **snap_res,
        "success": True,
        "sku": resolved["sku"],
        "side": side_label,
    }


def apply_deep_dive_unified_save(
    sku: str,
    payload: Optional[dict] = None,
    *,
    session_id: Optional[str] = None,
) -> dict:
    """
    Unified atomic Deep-Dive save pipeline:
      1. Lazily captures pre-session baseline snapshot if `session_id` is active.
      2. Merges `transform_state` (`coarse_rot_deg` independent per side; `straighten_deg`
         optionally mirrored `-straighten_deg`; `crop_mode` / `manual_crop_box_norm`
         optionally mirrored horizontally) and renders non-destructive transforms.
      3. Saves active-side geometry (`outer_card_rect` / `outer_card_rect_norm`,
         `corners` / `corners_norm`, `inner_frame_rect` / `inner_frame_rect_norm`, `card_format`).
      4. Optionally mirrors outer rect + 4 corners horizontally onto the opposite side
         WITHOUT ever copying Front's inner artwork box onto Back (or vice versa), and
         optionally re-detects opposite-side inner box inside the mirrored outer rect.
      5. Rebuilds corner crops, recomputes canonical centering/grades, saves diagnostics + CSV,
         logs explicit `assisted_edge_snap_confirmed` / `manual_geometry_update` feedback, and
         returns cache-busted payload.
    """
    from Core.image_deskew import (
        ensure_deep_dive_session_snapshot,
        has_deep_dive_session_snapshot,
        has_raw_original_backup,
        mirror_geometry_across_card,
        rect_xywh_to_xyxy,
        rect_xyxy_to_xywh,
        render_non_destructive_card_transform,
    )

    p = payload if isinstance(payload, dict) else {}
    target_type = str(p.get("target_type") or p.get("targetType") or "inventory").strip().lower()
    batch_name = str(p.get("batch_name") or p.get("batchName") or "").strip()
    side_raw = str(p.get("side") or "Front").strip().lower()
    side_key = "back" if side_raw == "back" else "front"
    opp_key = "front" if side_key == "back" else "back"
    side_label = "Back" if side_key == "back" else "Front"
    eff_session_id = str(session_id or p.get("session_id") or p.get("sessionId") or "").strip() or None

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    row_d = resolved["row"]
    f_raw_p: Optional[Path] = resolved["front_path"]
    b_raw_p: Optional[Path] = resolved["back_path"]
    c_p: Optional[Path] = resolved.get("corners_path")
    f_p = f_raw_p or b_raw_p
    b_p = b_raw_p or f_raw_p
    if f_p is None or not f_p.exists():
        return {"success": False, "error": f"No card scan images found for SKU {resolved['sku']}."}

    opp_exists = bool(
        f_raw_p is not None
        and b_raw_p is not None
        and f_raw_p.exists()
        and b_raw_p.exists()
        and f_raw_p.resolve() != b_raw_p.resolve()
    )

    diag_path = get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or f_p.name),
    )

    # Step 1: Lazy pre-session baseline snapshot BEFORE any mutation
    if eff_session_id:
        ensure_deep_dive_session_snapshot(
            eff_session_id,
            resolved["sku"],
            f_raw_p,
            b_raw_p,
            corner_path=c_p,
            diag_path=diag_path,
        )

    diag = load_grading_diagnostics(diag_path)
    if diag is None:
        insp = inspect_card_grading_diagnostics(
            target_type=resolved["target_type"],
            sku=resolved["sku"],
            batch_name=resolved["batch_name"],
        )
        if not insp.get("success"):
            return insp
        diag = insp["diagnostics"]

    diag_mut = json.loads(json.dumps(diag))
    ov = _default_grading_overrides()
    if isinstance(diag_mut.get("overrides"), dict):
        ov.update(diag_mut["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    cent_all = dict(diag_mut.get("centering") or {})
    ts_all = _normalize_transform_state(diag_mut.get("transform_state"))
    prev_ts = json.loads(json.dumps(ts_all))

    # Step 2: Merge transform_state
    ts_in = p.get("transform_state") if isinstance(p.get("transform_state"), dict) else {}
    ts_side_in = ts_in.get(side_key) if isinstance(ts_in.get(side_key), dict) else {}
    ts_opp_in = ts_in.get(opp_key) if isinstance(ts_in.get(opp_key), dict) else {}

    coarse_by_side = p.get("coarse_rot_by_side") if isinstance(p.get("coarse_rot_by_side"), dict) else {}
    if "coarse_rot_deg" in p and p.get("coarse_rot_deg") is not None:
        ts_all[side_key]["coarse_rot_deg"] = _normalize_coarse_rot_deg(p.get("coarse_rot_deg"))
    elif "coarse_rot_deg" in ts_side_in and ts_side_in.get("coarse_rot_deg") is not None:
        ts_all[side_key]["coarse_rot_deg"] = _normalize_coarse_rot_deg(ts_side_in.get("coarse_rot_deg"))
    for s_k in ("front", "back"):
        if s_k in coarse_by_side and coarse_by_side[s_k] is not None:
            ts_all[s_k]["coarse_rot_deg"] = _normalize_coarse_rot_deg(coarse_by_side[s_k])
    if "coarse_rot_deg" in ts_opp_in and ts_opp_in.get("coarse_rot_deg") is not None and opp_key not in coarse_by_side:
        ts_all[opp_key]["coarse_rot_deg"] = _normalize_coarse_rot_deg(ts_opp_in.get("coarse_rot_deg"))

    mirror_straighten = bool(p.get("mirror_straighten", True))
    mirror_outer_corners = bool(p.get("mirror_outer_corners", True))
    mirror_crop = bool(p.get("mirror_crop", mirror_outer_corners or mirror_straighten))

    straighten_provided = ("straighten_deg" in p and p.get("straighten_deg") is not None) or (
        "straighten_deg" in ts_side_in and ts_side_in.get("straighten_deg") is not None
    )
    if "straighten_deg" in p and p.get("straighten_deg") is not None:
        ts_all[side_key]["straighten_deg"] = round(float(np.clip(float(p.get("straighten_deg")), -15.0, 15.0)), 2)
    elif "straighten_deg" in ts_side_in and ts_side_in.get("straighten_deg") is not None:
        ts_all[side_key]["straighten_deg"] = round(float(np.clip(float(ts_side_in.get("straighten_deg")), -15.0, 15.0)), 2)

    if opp_exists and mirror_straighten and straighten_provided:
        ts_all[opp_key]["straighten_deg"] = round(-float(ts_all[side_key]["straighten_deg"]), 2)
    elif opp_exists and "straighten_deg" in ts_opp_in and ts_opp_in.get("straighten_deg") is not None:
        ts_all[opp_key]["straighten_deg"] = round(float(np.clip(float(ts_opp_in.get("straighten_deg")), -15.0, 15.0)), 2)

    crop_provided = (
        ("crop_mode" in p and p.get("crop_mode") is not None)
        or ("crop_mode" in ts_side_in and ts_side_in.get("crop_mode") is not None)
        or ("manual_crop_box_norm" in p and p.get("manual_crop_box_norm") is not None)
        or ("manual_crop_box_norm" in ts_side_in and ts_side_in.get("manual_crop_box_norm") is not None)
    )
    raw_cm = p.get("crop_mode") if "crop_mode" in p else ts_side_in.get("crop_mode")
    if raw_cm is not None:
        cm_clean = str(raw_cm).strip().lower()
        if cm_clean in ("none", "auto", "manual"):
            ts_all[side_key]["crop_mode"] = cm_clean
            if cm_clean == "none":
                ts_all[side_key]["manual_crop_box_norm"] = None
    if "expand_manual_border" in p:
        ts_all[side_key]["expand_manual_border"] = bool(p.get("expand_manual_border", True))
    elif "expand_manual_border" in ts_side_in:
        ts_all[side_key]["expand_manual_border"] = bool(ts_side_in.get("expand_manual_border", True))

    raw_mcb = p.get("manual_crop_box_norm") if "manual_crop_box_norm" in p else ts_side_in.get("manual_crop_box_norm")
    if isinstance(raw_mcb, (list, tuple)) and len(raw_mcb) == 4:
        mcb_clean = [round(float(v), 4) for v in raw_mcb]
        if mcb_clean[2] > mcb_clean[0] + 0.01 and mcb_clean[3] > mcb_clean[1] + 0.01:
            ts_all[side_key]["manual_crop_box_norm"] = mcb_clean
            if raw_cm is None:
                ts_all[side_key]["crop_mode"] = "manual"

    if opp_exists and mirror_crop and crop_provided:
        if ts_all[side_key]["crop_mode"] != "none" or prev_ts[side_key]["crop_mode"] != "none":
            ts_all[opp_key]["crop_mode"] = ts_all[side_key]["crop_mode"]
            ts_all[opp_key]["expand_manual_border"] = ts_all[side_key]["expand_manual_border"]
            if ts_all[side_key]["crop_mode"] == "manual" and ts_all[side_key]["manual_crop_box_norm"]:
                mir_crop = mirror_geometry_across_card(ts_all[side_key]["manual_crop_box_norm"])
                ts_all[opp_key]["manual_crop_box_norm"] = mir_crop["outer_card_rect_norm"]
            elif ts_all[side_key]["crop_mode"] == "none":
                ts_all[opp_key]["manual_crop_box_norm"] = None

    # Resolve incoming active-side geometry inputs
    raw_outer_norm = p.get("outer_card_rect_norm")
    raw_outer_xywh = p.get("outer_card_rect")
    outer_r = _clean_xywh_rect(rect_xyxy_to_xywh(raw_outer_norm)) if raw_outer_norm is not None else _clean_xywh_rect(raw_outer_xywh)

    raw_corners_in = p.get("corners_norm") if p.get("corners_norm") is not None else p.get("corners")
    clean_corners = _clean_corners_dict(raw_corners_in)
    if outer_r is None and clean_corners is not None:
        xs_c = [clean_corners[k][0] for k in ("tl", "tr", "bl", "br")]
        ys_c = [clean_corners[k][1] for k in ("tl", "tr", "bl", "br")]
        outer_r = _clean_xywh_rect([min(xs_c), min(ys_c), max(xs_c) - min(xs_c), max(ys_c) - min(ys_c)])

    raw_inner_norm = p.get("inner_frame_rect_norm")
    raw_inner_xywh = p.get("inner_frame_rect") if p.get("inner_frame_rect") is not None else p.get("inner_design_rect")
    inner_r = _clean_xywh_rect(rect_xyxy_to_xywh(raw_inner_norm)) if raw_inner_norm is not None else _clean_xywh_rect(raw_inner_xywh)

    fmt_raw = p.get("card_format") if p.get("card_format") is not None else p.get("card_size")
    fmt_clean = str(fmt_raw or "").strip().lower() if fmt_raw is not None else None
    card_size_hint = fmt_clean if fmt_clean in ("standard", "mini", "oversized", "non_standard") else "auto"

    # Determine which sides need image re-rendering
    force_render = bool(p.get("force_render", False))
    touched_paths: list[str] = []
    applied_sides: list[str] = []
    render_results: dict[str, dict] = {}
    sides_to_check = [side_key, opp_key] if opp_exists else [side_key]

    for s_k in sides_to_check:
        s_path = b_p if s_k == "back" else f_p
        s_changed = (ts_all[s_k] != prev_ts[s_k])
        if not s_changed and not force_render:
            continue
        sc_existing = cent_all.get(s_k) or {}
        if s_k == side_key and outer_r is not None:
            render_outer_norm = rect_xywh_to_xyxy(outer_r)
        elif s_k == opp_key and mirror_outer_corners and outer_r is not None:
            render_outer_norm = mirror_geometry_across_card(rect_xywh_to_xyxy(outer_r))["outer_card_rect_norm"]
        elif isinstance(sc_existing.get("outer_card_rect"), list) and len(sc_existing["outer_card_rect"]) == 4:
            render_outer_norm = rect_xywh_to_xyxy(sc_existing["outer_card_rect"])
        else:
            render_outer_norm = None

        r_res = render_non_destructive_card_transform(
            s_path,
            coarse_rot_deg=ts_all[s_k]["coarse_rot_deg"],
            straighten_deg=ts_all[s_k]["straighten_deg"],
            crop_mode=ts_all[s_k]["crop_mode"],
            manual_crop_box_norm=ts_all[s_k]["manual_crop_box_norm"],
            outer_card_rect_norm=render_outer_norm,
            card_size=card_size_hint,
            expand_manual_border=ts_all[s_k]["expand_manual_border"],
            save_to_path=s_path,
        )
        render_results[s_k] = r_res
        invalidate_image_caches(s_path)
        if str(s_path) not in touched_paths:
            touched_paths.append(str(s_path))
        if s_k not in applied_sides:
            applied_sides.append(s_k)

    # Step 3: Update active side geometry
    side_p = b_p if side_key == "back" else f_p
    with Image.open(side_p) as sim_sz:
        side_w, side_h = int(sim_sz.width), int(sim_sz.height)

    side_geom = dict(man_geom.get(side_key) or {})
    sc = dict(cent_all.get(side_key) or {})

    # If a crop was newly rendered on active side and caller did not pass post-crop coords,
    # adopt the post-crop outer_card_rect from render_non_destructive_card_transform.
    active_r_res = render_results.get(side_key)
    if (
        active_r_res
        and ts_all[side_key]["crop_mode"] in ("auto", "manual")
        and not bool(p.get("coords_post_crop", False))
        and isinstance(active_r_res.get("outer_card_rect"), list)
    ):
        outer_r = _clean_xywh_rect(active_r_res["outer_card_rect"])
        clean_corners = None

    if clean_corners is not None:
        side_geom["corners"] = clean_corners
    if outer_r is not None:
        side_geom["outer_card_rect"] = outer_r
    if inner_r is not None:
        side_geom["inner_frame_rect"] = inner_r
    if fmt_clean in ("standard", "mini", "oversized", "non_standard"):
        side_geom["card_format"] = fmt_clean
    elif fmt_clean == "auto":
        side_geom.pop("card_format", None)

    eff_outer = side_geom.get("outer_card_rect") or sc.get("outer_card_rect") or [0.05, 0.05, 0.90, 0.90]
    eff_outer = _clean_xywh_rect(eff_outer) or [0.05, 0.05, 0.90, 0.90]
    sc["outer_card_rect"] = eff_outer

    if clean_corners is not None:
        sc["corners"] = clean_corners
    elif outer_r is not None or not isinstance(sc.get("corners"), dict) or len(sc.get("corners") or {}) != 4:
        ox_c, oy_c, ow_c, oh_c = eff_outer
        sc["corners"] = {
            "tl": [ox_c, oy_c],
            "tr": [round(ox_c + ow_c, 4), oy_c],
            "bl": [ox_c, round(oy_c + oh_c, 4)],
            "br": [round(ox_c + ow_c, 4), round(oy_c + oh_c, 4)],
        }
        if outer_r is not None:
            side_geom["corners"] = dict(sc["corners"])

    if "card_format" in side_geom:
        sc["card_format"] = side_geom["card_format"]
    elif fmt_clean == "auto" or not sc.get("card_format"):
        sc["card_format"] = _infer_card_format_from_box_dims(
            int(round(eff_outer[2] * side_w)),
            int(round(eff_outer[3] * side_h)),
        )

    if inner_r is not None:
        sc["inner_frame_rect"] = inner_r
        sc["inner_design_rect"] = list(inner_r)
    elif bool(p.get("redetect_active_inner", False)) or (
        active_r_res and ts_all[side_key]["crop_mode"] in ("auto", "manual") and not bool(p.get("coords_post_crop", False))
    ):
        with Image.open(side_p) as s_im_rd:
            rd_act = redetect_inner_box_from_outer(s_im_rd.convert("RGB"), eff_outer, card_size=sc.get("card_format") or "standard")
        sc["inner_frame_rect"] = list(rd_act["inner_frame_rect"])
        sc["inner_design_rect"] = list(rd_act["inner_design_rect"])
        side_geom.pop("inner_frame_rect", None)
    elif isinstance(sc.get("inner_frame_rect"), list) and len(sc["inner_frame_rect"]) == 4:
        ox_c, oy_c, ow_c, oh_c = eff_outer
        ix_old, iy_old, iw_old, ih_old = [float(v) for v in sc["inner_frame_rect"]]
        ix_n = float(np.clip(ix_old, ox_c + 0.002, ox_c + ow_c - 0.02))
        iy_n = float(np.clip(iy_old, oy_c + 0.002, oy_c + oh_c - 0.02))
        iw_n = float(np.clip(iw_old, 0.015, (ox_c + ow_c) - ix_n - 0.002))
        ih_n = float(np.clip(ih_old, 0.015, (oy_c + oh_c) - iy_n - 0.002))
        sc["inner_frame_rect"] = [round(ix_n, 4), round(iy_n, 4), round(iw_n, 4), round(ih_n, 4)]
        sc["inner_design_rect"] = list(sc["inner_frame_rect"])

    sc["skew_deg"] = ts_all[side_key]["straighten_deg"]
    sc["geometry_source"] = "manual_override"
    sc = _sync_side_centering_fields(sc, iw=side_w, ih=side_h)
    cent_all[side_key] = sc
    man_geom[side_key] = side_geom
    if side_key not in applied_sides:
        applied_sides.append(side_key)

    # Step 4: Mirror outer rect + 4 corners onto opposite side (NEVER copy inner box!)
    if opp_exists and mirror_outer_corners:
        opp_p = b_p if opp_key == "back" else f_p
        with Image.open(opp_p) as opp_im_sz:
            opp_w, opp_h = int(opp_im_sz.width), int(opp_im_sz.height)
            opp_rgb = opp_im_sz.convert("RGB") if bool(p.get("redetect_opposite_inner", True)) else None

        mir_res = mirror_geometry_across_card(
            rect_xywh_to_xyxy(eff_outer),
            sc.get("corners"),
        )
        opp_outer = _clean_xywh_rect(mir_res["outer_card_rect"]) or list(eff_outer)
        opp_corners = _clean_corners_dict(mir_res["corners_norm"]) or mir_res["corners_norm"]

        opp_geom = dict(man_geom.get(opp_key) or {})
        opp_sc = dict(cent_all.get(opp_key) or {})
        opp_geom["outer_card_rect"] = list(opp_outer)
        opp_geom["corners"] = dict(opp_corners)
        opp_sc["outer_card_rect"] = list(opp_outer)
        opp_sc["corners"] = dict(opp_corners)
        opp_sc["skew_deg"] = ts_all[opp_key]["straighten_deg"]
        if not opp_sc.get("card_format"):
            opp_sc["card_format"] = sc.get("card_format") or _infer_card_format_from_box_dims(
                int(round(opp_outer[2] * opp_w)),
                int(round(opp_outer[3] * opp_h)),
            )

        # NEVER copy active side's inner artwork box onto opposite side!
        if opp_rgb is not None and bool(p.get("redetect_opposite_inner", True)):
            opp_rd = redetect_inner_box_from_outer(
                opp_rgb,
                opp_outer,
                card_size=opp_sc.get("card_format") or "standard",
            )
            opp_sc["inner_frame_rect"] = list(opp_rd["inner_frame_rect"])
            opp_sc["inner_design_rect"] = list(opp_rd["inner_design_rect"])
            opp_geom.pop("inner_frame_rect", None)
        elif isinstance(opp_sc.get("inner_frame_rect"), list) and len(opp_sc["inner_frame_rect"]) == 4:
            ox_o, oy_o, ow_o, oh_o = opp_outer
            ix_o, iy_o, iw_o, ih_o = [float(v) for v in opp_sc["inner_frame_rect"]]
            ix_n = float(np.clip(ix_o, ox_o + 0.002, ox_o + ow_o - 0.02))
            iy_n = float(np.clip(iy_o, oy_o + 0.002, oy_o + oh_o - 0.02))
            iw_n = float(np.clip(iw_o, 0.015, (ox_o + ow_o) - ix_n - 0.002))
            ih_n = float(np.clip(ih_o, 0.015, (oy_o + oh_o) - iy_n - 0.002))
            opp_sc["inner_frame_rect"] = [round(ix_n, 4), round(iy_n, 4), round(iw_n, 4), round(ih_n, 4)]
            opp_sc["inner_design_rect"] = list(opp_sc["inner_frame_rect"])

        opp_sc["geometry_source"] = "mirrored_override"
        opp_sc = _sync_side_centering_fields(opp_sc, iw=opp_w, ih=opp_h)
        cent_all[opp_key] = opp_sc
        man_geom[opp_key] = opp_geom
        if opp_key not in applied_sides:
            applied_sides.append(opp_key)

    # Step 5: Atomic recompute, corner crops, save diagnostics + CSV, learning feedback
    ov["manual_geometry"] = man_geom
    diag_mut["centering"] = cent_all
    diag_mut["transform_state"] = ts_all

    with Image.open(f_p) as fim_fin:
        fw_fin, fh_fin = int(fim_fin.width), int(fim_fin.height)
    with Image.open(b_p) as bim_fin:
        bw_fin, bh_fin = int(bim_fin.width), int(bim_fin.height)
    diag_mut["source_images"] = {
        "front_file": f_p.name,
        "front_mtime": round(f_p.stat().st_mtime, 3) if f_p.exists() else 0.0,
        "front_size": [fw_fin, fh_fin],
        "back_file": b_p.name,
        "back_mtime": round(b_p.stat().st_mtime, 3) if b_p.exists() else 0.0,
        "back_size": [bw_fin, bh_fin],
    }

    rebuilt_c = _rebuild_corners_sheet_safe(
        f_p,
        b_p,
        c_p,
        (cent_all.get("front") or {}).get("outer_card_rect"),
        (cent_all.get("back") or {}).get("outer_card_rect"),
    )
    if rebuilt_c is not None and str(rebuilt_c) not in touched_paths:
        touched_paths.append(str(rebuilt_c))

    csv_grade, updated_diag = recompute_grades_from_diagnostics(diag_mut, overrides=ov)
    save_grading_diagnostics(diag_path, updated_diag)
    if str(diag_path) not in touched_paths:
        touched_paths.append(str(diag_path))

    updated_card, extra_rows = _save_updated_card_row(resolved, csv_grade)

    # Explicit learning loop: Assisted Edge Snap confirmed + manual geometry update
    used_assisted_snap = bool(p.get("used_assisted_snap", False))
    if used_assisted_snap:
        snap_rec = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "error_type": "assisted_edge_snap_confirmed",
            "target_type": resolved["target_type"],
            "batch_name": resolved["batch_name"],
            "sku": resolved["sku"],
            "set_name": str(row_d.get("Set") or ""),
            "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
            "holder_type": str(p.get("holder_type") or row_d.get("Holder_Type") or "raw"),
            "side": side_label,
            "card_format": (updated_diag["centering"][side_key]).get("card_format") or "standard",
            "outer_card_rect": (updated_diag["centering"][side_key]).get("outer_card_rect"),
            "edge_telemetry": p.get("edge_telemetry") if isinstance(p.get("edge_telemetry"), dict) else {},
            "edge_confidence": p.get("edge_confidence") if isinstance(p.get("edge_confidence"), dict) else {},
            "card_metadata": {
                "Set": str(row_d.get("Set") or ""),
                "Subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
                "Holder_Type": str(p.get("holder_type") or row_d.get("Holder_Type") or "raw"),
            },
        }
        CACHE_GRADING_FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
        with interprocess_file_lock(GRADING_FEEDBACK_LOG_FILE.with_suffix(".lock")):
            with open(GRADING_FEEDBACK_LOG_FILE, "a", encoding="utf-8") as fb_f:
                fb_f.write(json.dumps(snap_rec, ensure_ascii=False) + "\n")
        try:
            rebuild_learned_set_priors()
        except Exception:
            pass

    raw_front = has_raw_original_backup(f_raw_p) if f_raw_p is not None else False
    raw_back = has_raw_original_backup(b_raw_p) if opp_exists else False
    bust = int(time.time() * 1000)

    return {
        "success": True,
        "sku": resolved["sku"],
        "side": side_label,
        "diagnostics": updated_diag,
        "card": updated_card,
        **extra_rows,
        "transform_state": updated_diag["transform_state"],
        "has_session_snapshot": has_deep_dive_session_snapshot(eff_session_id, resolved["sku"]) if eff_session_id else False,
        "has_raw_original": bool(raw_front or raw_back),
        "has_raw_original_front": raw_front,
        "has_raw_original_back": raw_back,
        "imageCacheBust": bust,
        "frontCacheBust": bust,
        "backCacheBust": bust,
        "applied_sides": applied_sides,
        "touched_paths": touched_paths,
    }


def revert_deep_dive_session_for_sku(
    sku: str,
    session_id: str,
    *,
    target_type: str = "inventory",
    batch_name: str = "",
) -> dict:
    """
    Restores the pre-session snapshot (`Front`, `Back`, `Corners`, and diagnostics sidecar)
    for `(session_id, sku)`, refreshes CSV grade columns to match restored diagnostics,
    and invalidates image caches.
    """
    from Core.image_deskew import has_raw_original_backup, restore_deep_dive_session_snapshot

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    restored = restore_deep_dive_session_snapshot(session_id, resolved["sku"])
    if not restored.get("success"):
        return restored

    f_raw_p: Optional[Path] = resolved["front_path"]
    b_raw_p: Optional[Path] = resolved["back_path"]
    c_p: Optional[Path] = resolved.get("corners_path")
    f_p = f_raw_p or b_raw_p
    b_p = b_raw_p or f_raw_p
    for p_item in (f_p, b_p, c_p):
        if p_item is not None and p_item.exists():
            invalidate_image_caches(p_item)

    row_d = resolved["row"]
    diag_path = get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (f_p.name if f_p else "")),
    )

    restored_diag = load_grading_diagnostics(diag_path)
    if restored_diag is None:
        insp = inspect_card_grading_diagnostics(
            target_type=resolved["target_type"],
            sku=resolved["sku"],
            batch_name=resolved["batch_name"],
            force_recompute=True,
        )
        if not insp.get("success"):
            return insp
        restored_diag = insp["diagnostics"]

    csv_grade, updated_diag = recompute_grades_from_diagnostics(restored_diag)
    save_grading_diagnostics(diag_path, updated_diag)
    updated_card, extra_rows = _save_updated_card_row(resolved, csv_grade)

    opp_exists = bool(
        f_raw_p is not None
        and b_raw_p is not None
        and f_raw_p.exists()
        and b_raw_p.exists()
        and f_raw_p.resolve() != b_raw_p.resolve()
    )
    raw_front = has_raw_original_backup(f_raw_p) if f_raw_p is not None else False
    raw_back = has_raw_original_backup(b_raw_p) if opp_exists else False
    bust = int(time.time() * 1000)

    restored_files = list(restored.get("restored_files") or [])
    touched_paths = list(dict.fromkeys([str(x) for x in restored_files] + [str(diag_path)]))

    return {
        "success": True,
        "sku": resolved["sku"],
        "diagnostics": updated_diag,
        "card": updated_card,
        **extra_rows,
        "has_session_snapshot": False,
        "has_raw_original": bool(raw_front or raw_back),
        "has_raw_original_front": raw_front,
        "has_raw_original_back": raw_back,
        "imageCacheBust": bust,
        "frontCacheBust": bust,
        "backCacheBust": bust,
        "restored_files": restored_files,
        "touched_paths": touched_paths,
    }


def run_cardsight_api_benchmark(test_image_path: Optional[Path] = None):
    if not CARDSIGHT_API_KEY:
        print("[!] CARDSIGHT_API_KEY environment variable is not set.")
        return
    target = test_image_path or (ARCHIVE_DIR / "tray_scan_test.jpg")
    if not target.exists():
        print(f"[!] Test image not found at {target}")
        return
    try:
        with open(target, "rb") as f:
            resp = requests.post(
                CARDSIGHT_IDENTIFY_URL,
                headers={"Authorization": f"Bearer {CARDSIGHT_API_KEY}"},
                files={"image": f},
                timeout=20,
            )
        print(f"CardSightAI HTTP {resp.status_code}: {resp.text[:500]}")
    except Exception as e:
        print(f"CardSightAI benchmark error: {e}")


# ==============================================================================
# 7. BATCH INGESTION, BATCH RE-IDENTIFICATION & MULTI-GRADER ROI RECALCULATOR
# ==============================================================================
def recalculate_dataframe_multi_grader_roi(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df

    from Core.market_engine import _load_pricing_strategy_settings, _lookup_comp_row

    out = df.copy()
    if "Valuation_Source" not in out.columns:
        out["Valuation_Source"] = ""
    tiers_data = load_grading_tiers_cache()
    comps_df = load_market_comps_cache()
    comps_by_key = {str(r["Comp_Key"]): r.to_dict() for _, r in comps_df.iterrows() if r.get("Comp_Key")}
    settings = load_market_alert_settings()
    pricing_cfg = _load_pricing_strategy_settings()

    cnum_col = "Card Number" if "Card Number" in out.columns else "Card_Number"
    sub_col = "Subset" if "Subset" in out.columns else "Subset_Parallel"
    pr_col = "Print Run" if "Print Run" in out.columns else "Print_Run"

    for idx, row in out.iterrows():
        r_dict = row.to_dict()
        comp_rec = _lookup_comp_row(
            comps_by_key,
            r_dict.get("Set", ""),
            r_dict.get(sub_col, "Base"),
            r_dict.get(cnum_col, ""),
            r_dict.get("Player", ""),
            print_run=r_dict.get(pr_col, ""),
        )
        roi_res = compute_tier_aware_roi_and_recommendation(
            r_dict,
            comp_row=comp_rec,
            tiers_data=tiers_data,
            min_grade_net_gain=float(settings.get("min_grade_net_gain", 15.0)),
            min_grade_roi_pct=float(settings.get("min_grade_roi_pct", 35.0)),
            pricing_cfg=pricing_cfg,
        )
        for k, v in roi_res.items():
            out.at[idx, k] = v

    return out


def process_single_batch(
    batch_name: str,
    source_folder: Path,
    pdf_files: list[Path],
    root_df: pd.DataFrame,
    parallels_map: dict,
    ordinary_roots: set,
    print_run_map: dict,
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    parallel_heavy_mode: bool = False,
    default_raw_price: float = 1.00,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    auto_split_flatbed: bool = True,
    flatbed_flip_mode: str = "auto",
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    card_size: str = "auto",
) -> tuple[Path, pd.DataFrame]:
    try:
        from Core.batch_processor import process_scan_batch as _process_scan_batch
    except Exception:
        _process_scan_batch = None
    if _process_scan_batch is not None:
        import inspect
        _psb_kwargs: dict[str, Any] = dict(
            batch_name=batch_name,
            source_folder=source_folder,
            pdf_files=pdf_files,
            root_df=root_df,
            parallels_map=parallels_map,
            ordinary_roots=ordinary_roots,
            print_run_map=print_run_map,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            reviewed_parallels=reviewed_parallels,
            parallel_heavy_mode=parallel_heavy_mode,
            default_raw_price=default_raw_price,
            locked_set=locked_set,
            locked_subset=locked_subset,
            auto_split_flatbed=auto_split_flatbed,
            flatbed_flip_mode=flatbed_flip_mode,
            progress_callback=progress_callback,
            log_cb=log_cb,
        )
        if "card_size" in inspect.signature(_process_scan_batch).parameters:
            _psb_kwargs["card_size"] = card_size
        return _process_scan_batch(**_psb_kwargs)

    ensure_directories()
    if auto_split_flatbed:
        pdf_files, split_created = expand_flatbed_pdfs_in_batch_folder(
            source_folder, pdf_files=pdf_files, flip_mode=flatbed_flip_mode, log_cb=log_cb
        )
        if split_created > 0 and log_cb:
            log_cb(f"  ✂️ Split multi-card flatbed PDFs into {split_created} individual 2-page card PDF(s).")

    out_dir = BATCHES_DIR / sanitize_filename_part(batch_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    clean_locked_set = str(locked_set or "").strip()
    if clean_locked_set and ("MIXED" in clean_locked_set.upper() or "AUTO-DETECT" in clean_locked_set.upper()):
        clean_locked_set = ""

    clean_locked_subset = str(locked_subset or "").strip()
    if clean_locked_subset and ("AUTO-DETECT" in clean_locked_subset.upper() or "MIXED" in clean_locked_subset.upper()):
        clean_locked_subset = ""

    active_root_df = (
        root_df[root_df["Set"] == clean_locked_set]
        if (clean_locked_set and not root_df.empty and not root_df[root_df["Set"] == clean_locked_set].empty)
        else root_df
    )

    next_sku_i = get_next_sku_int()
    copy_tracker: dict[str, int] = defaultdict(int)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    dpi_val = int(RUNTIME_CONFIG.get("scanner_dpi", 600))
    from Core.market_engine import _load_pricing_strategy_settings
    tiers_data_batch = load_grading_tiers_cache()
    pricing_cfg_batch = _load_pricing_strategy_settings()

    records: list[dict] = []
    batch_visual_memory: dict = {}
    last_written_by_sku: dict[str, dict] = {}
    last_back_angle: Optional[int] = None
    processed_pdf_map: dict[str, str] = {}
    checkpoint_file = out_dir / ".processed_pdfs.json"
    existing_man_path = out_dir / "Batch_Inventory_Manifest.csv"
    original_total_pdfs = len(pdf_files)
    already_done_cnt = 0

    # ==========================================================================
    # MANIFEST RESUME & COMPLETED-BATCH SKIP CHECK
    # Reads existing Batch_Inventory_Manifest.csv + .processed_pdfs.json, skips
    # already-completed batches 100% untouched, and resumes partial batches
    # right where they left off while preserving all existing SKUs & edits!
    # ==========================================================================
    if existing_man_path.exists():
        try:
            existing_df = pd.read_csv(existing_man_path, dtype=str, keep_default_na=False)
            if not existing_df.empty:
                existing_recs = [
                    {col: str(r.get(col, "")) for col in BATCH_MANIFEST_COLUMNS}
                    for _, r in existing_df.iterrows()
                    if str(r.get("SKU", "")).strip()
                ]
                # 1. Load companion .processed_pdfs.json if present
                if checkpoint_file.exists():
                    try:
                        raw_cp = json.loads(checkpoint_file.read_text(encoding="utf-8-sig"))
                        if isinstance(raw_cp, dict):
                            for k_p, v_s in raw_cp.items():
                                processed_pdf_map[str(k_p).strip().lower()] = str(v_s).strip()
                    except Exception:
                        pass

                # 2. Also harvest any Source_PDF / Source_File names recorded in the manifest CSV
                src_pdf_col = next(
                    (c for c in ("Source_PDF", "Source_File", "PDF_File", "Original_PDF") if c in existing_df.columns),
                    None,
                )
                if src_pdf_col:
                    for _, r_e in existing_df.iterrows():
                        sp_n = str(r_e.get(src_pdf_col) or "").strip()
                        sk_n = str(r_e.get("SKU") or "").strip()
                        if sp_n:
                            processed_pdf_map[Path(sp_n).name.lower()] = sk_n

                # 3. Determine which PDFs remain to be processed
                if processed_pdf_map:
                    remaining_pdfs = [p for p in pdf_files if p.name.lower() not in processed_pdf_map]
                else:
                    # Legacy manifest without .processed_pdfs.json or Source_PDF column:
                    # sorted pdf_files were processed in exact sequential order!
                    if len(existing_recs) >= len(pdf_files):
                        remaining_pdfs = []
                        for p_done, rec_done in zip(pdf_files, existing_recs):
                            processed_pdf_map[p_done.name.lower()] = str(rec_done.get("SKU", ""))
                    else:
                        remaining_pdfs = list(pdf_files[len(existing_recs) :])
                        for p_done, rec_done in zip(pdf_files[: len(existing_recs)], existing_recs):
                            processed_pdf_map[p_done.name.lower()] = str(rec_done.get("SKU", ""))

                if len(existing_recs) > 0 and len(remaining_pdfs) == 0:
                    # Batch is 100% completed — write .processed_pdfs.json for instant future skips and return untouched!
                    try:
                        checkpoint_file.write_text(json.dumps(processed_pdf_map, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                    if log_cb:
                        log_cb(
                            f"⏭️ [SKIP COMPLETE BATCH] '{batch_name}': All {original_total_pdfs:,} PDF(s) are already processed "
                            f"in Batch_Inventory_Manifest.csv ({len(existing_recs):,} cards). Keeping existing SKUs & edits untouched."
                        )
                    return out_dir, existing_df

                if len(existing_recs) > 0 and len(remaining_pdfs) < len(pdf_files):
                    records = list(existing_recs)
                    already_done_cnt = len(existing_recs)
                    max_existing_sku = 0
                    for rec_e in existing_recs:
                        sk_e = str(rec_e.get("SKU", "")).strip()
                        if sk_e:
                            last_written_by_sku[sk_e] = dict(rec_e)
                            if sk_e.isdigit():
                                max_existing_sku = max(max_existing_sku, int(sk_e))
                        stem_e = build_card_image_stem(
                            rec_e.get("Set", ""),
                            rec_e.get("Subset_Parallel", "Base"),
                            str(rec_e.get("Card_Number", "")).lstrip("#"),
                            rec_e.get("Player", ""),
                        )
                        if stem_e not in copy_tracker:
                            copy_tracker[stem_e] = get_existing_copy_count(
                                rec_e.get("Set", ""),
                                rec_e.get("Subset_Parallel", "Base"),
                                str(rec_e.get("Card_Number", "")).lstrip("#"),
                                rec_e.get("Player", ""),
                            )
                        copy_tracker[stem_e] += 1

                    if max_existing_sku >= next_sku_i:
                        next_sku_i = max_existing_sku + 1
                    pdf_files = remaining_pdfs
                    if log_cb:
                        log_cb(
                            f"♻️ [RESUME BATCH] '{batch_name}': Preserved {already_done_cnt:,} already-processed card(s) "
                            f"from manifest — resuming {len(pdf_files):,} remaining PDF(s) (next SKU {next_sku_i:07d})!"
                        )
        except Exception as resume_err:
            if log_cb:
                log_cb(f"  ⚠️ Manifest resume check note on '{batch_name}': {resume_err}")

    total_pdfs = len(pdf_files)

    def _flush_batch_manifest_preserving_user_edits(force_final: bool = False):
        """
        Atomically flushes `Batch_Inventory_Manifest.csv` AND `.processed_pdfs.json` while
        preserving ANY edits made concurrently in Guided Batch Review (prevents live edit reversions!).
        """
        man_path = out_dir / "Batch_Inventory_Manifest.csv"
        if man_path.exists() and last_written_by_sku:
            try:
                disk_df = pd.read_csv(man_path, dtype=str, keep_default_na=False)
                disk_by_sku = {str(r["SKU"]).strip(): r.to_dict() for _, r in disk_df.iterrows() if str(r.get("SKU", "")).strip()}
                for r_i, mem_rec in enumerate(records):
                    sku_k = str(mem_rec.get("SKU", "")).strip()
                    prev_w = last_written_by_sku.get(sku_k)
                    disk_r = disk_by_sku.get(sku_k)
                    if prev_w is not None and disk_r is not None:
                        changed_externally = any(
                            str(disk_r.get(fld, "")).strip() != str(prev_w.get(fld, "")).strip()
                            for fld in ("Set", "Subset_Parallel", "Card_Number", "Player", "Team", "Print_Run", "Needs_Review", "Front_File", "Back_File")
                        )
                        if changed_externally:
                            records[r_i] = {col: str(disk_r.get(col, "")) for col in BATCH_MANIFEST_COLUMNS}
            except Exception:
                pass

        try:
            live_df = pd.DataFrame(records, columns=BATCH_MANIFEST_COLUMNS)
            tmp_man = out_dir / "Batch_Inventory_Manifest.csv.tmp"
            live_df.to_csv(tmp_man, index=False, encoding="utf-8-sig")
            os.replace(str(tmp_man), str(man_path))
            for r_obj in records:
                sku_k = str(r_obj.get("SKU", "")).strip()
                if sku_k:
                    last_written_by_sku[sku_k] = dict(r_obj)
            if processed_pdf_map:
                tmp_cp = checkpoint_file.with_suffix(".json.tmp")
                tmp_cp.write_text(json.dumps(processed_pdf_map, indent=2), encoding="utf-8")
                os.replace(str(tmp_cp), str(checkpoint_file))
        except Exception:
            if force_final:
                pd.DataFrame(records, columns=BATCH_MANIFEST_COLUMNS).to_csv(man_path, index=False, encoding="utf-8-sig")

    io_pool = ThreadPoolExecutor(max_workers=2)
    pending_save_futures = []

    try:
      for idx, pdf_p in enumerate(pdf_files, 1):
        front_img = render_pdf_page_to_pil(pdf_p, 0, dpi=dpi_val)
        back_img = render_pdf_page_to_pil(pdf_p, 1, dpi=dpi_val) or front_img
        if front_img is None:
            continue

        back_oriented, ocr_bundle = extract_back_ocr_and_orient(back_img, preferred_angle=last_back_angle)
        back_rot_ang = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
        last_back_angle = back_rot_ang

        # Quick initial OCR guess to guide reference-aware horizontal/upside-down front rotation BEFORE visual confirmation!
        pre_row, _, _ = match_card_identity(ocr_bundle, active_root_df)
        pre_set = clean_locked_set or (str(pre_row["Set"]).strip() if pre_row is not None else "")
        pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#") if pre_row is not None else ""
        pre_sub = clean_locked_subset or (str(pre_row["Subset"]).strip() if pre_row is not None else "Base")

        front_img, front_rot_ang, front_rot_rsn = orient_front_card_image(
            front_img=front_img,
            back_rotation_angle=back_rot_ang,
            set_name=pre_set,
            subset_name=pre_sub,
            card_number=pre_cnum,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
        )
        if log_cb and (back_rot_ang != 0 or front_rot_ang != 0):
            rot_bits = []
            if front_rot_ang != 0:
                rot_bits.append(f"Front ↻{front_rot_ang}° ({front_rot_rsn})")
            if back_rot_ang != 0:
                rot_bits.append(f"Back ↻{back_rot_ang}° ({'Landscape' if back_oriented.width > back_oriented.height else 'Portrait'})")
            log_cb(f"    ↻ [Auto-Orient {pdf_p.name}] {' | '.join(rot_bits)}")

        _exp_fmt_b = str(card_size or "auto").strip().lower()
        _exp_fmt_arg = _exp_fmt_b if _exp_fmt_b in ("standard", "mini", "oversized") else None
        front_box = detect_physical_card_box(front_img, expected_format=_exp_fmt_arg)
        back_box = detect_physical_card_box(back_oriented, expected_format=_exp_fmt_arg)

        id_res = identify_and_verify_card_pipeline(
            front_img=front_img,
            back_oriented=back_oriented,
            front_box=front_box,
            back_box=back_box,
            ocr_bundle=ocr_bundle,
            active_root_df=active_root_df,
            parallels_map=parallels_map,
            ordinary_roots=ordinary_roots,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            reviewed_parallels=reviewed_parallels,
            clean_locked_set=clean_locked_set,
            clean_locked_subset=clean_locked_subset,
            parallel_heavy_mode=parallel_heavy_mode,
            stamped_pr=None,
            batch_visual_memory=batch_visual_memory,
            log_cb=log_cb,
            print_run_map=print_run_map,
        )

        # If Tier 3/4/5 resolved a different card than pre_row, verify front orientation against the final card's reference!
        if id_res["Card_Number"] != pre_cnum and id_res["Card_Number"] != "0":
            front_img_2, front_rot_2, front_rsn_2 = orient_front_card_image(
                front_img=front_img,
                back_rotation_angle=0,
                set_name=id_res["Set"],
                subset_name=id_res["Subset"],
                card_number=id_res["Card_Number"],
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
            )
            if front_rot_2 != 0:
                front_img = front_img_2
                front_box = detect_physical_card_box(front_img)
                if log_cb:
                    log_cb(f"    ↻ [Post-ID Front Orient] Rotated #{id_res['Card_Number']} {id_res['Player']} ↻{front_rot_2}° ({front_rsn_2})")

        set_name = id_res["Set"]
        cnum_str = id_res["Card_Number"]
        player_name = id_res["Player"]
        team_name = id_res["Team"]
        attr_str = id_res["Attributes"]
        chosen_sub = id_res["Subset"]
        valid_subsets = id_res["valid_subsets"]
        ocr_score = id_res["OCR_Confidence"]
        ocr_reasons = id_res["OCR_Signals"]
        tmpl_sim = id_res["Template_Similarity"]
        top3_str = id_res["Top_3_Template_Candidates"]
        matched_tmpl_front = id_res["Matched_Template_Front"]
        matched_tmpl_back = id_res["Matched_Template_Back"]
        needs_rev = id_res["Needs_Review"]

        # Never assign a Print_Run to Base or any unnumbered subset; use checklist print run only for numbered parallels
        checklist_pr_val = (
            print_run_map.get((set_name, chosen_sub, norm(cnum_str)))
            or print_run_map.get((set_name, chosen_sub, cnum_str))
            or ""
        )
        pr_val = "" if (canonical_subset_key(chosen_sub, set_name) == "BASE" or not checklist_pr_val) else checklist_pr_val

        sku_str = f"{next_sku_i:07d}"
        next_sku_i += 1

        stem = build_card_image_stem(set_name, chosen_sub, cnum_str, player_name)
        if stem not in copy_tracker:
            copy_tracker[stem] = get_existing_copy_count(set_name, chosen_sub, cnum_str, player_name)
        copy_tracker[stem] += 1
        copy_num = copy_tracker[stem]

        f_fname, b_fname, c_fname = build_card_image_filenames(
            set_name, chosen_sub, cnum_str, player_name, sku_str
        )

        grade_info = estimate_card_pregrade(
            front_img,
            back_oriented,
            front_box=front_box,
            back_box=back_box,
            front_patch_tokens=id_res.get("front_patch_tokens"),
            card_meta={"set_name": set_name, "subset": chosen_sub},
        )

        # Pipeline JPEG encoding & 8-Corner sheet saving in background threads so disk I/O overlaps with the next PDF's OCR
        def _save_card_images_bg(f_im, b_im, fb, bb, fp, bp, cp):
            try:
                f_im.save(fp, format="JPEG", quality=94)
                b_im.save(bp, format="JPEG", quality=94)
                c_im = build_corners_inspection_sheet(f_im, b_im, front_box=fb, back_box=bb)
                c_im.save(cp, format="JPEG", quality=92)
            except Exception:
                pass

        pending_save_futures.append(
            io_pool.submit(_save_card_images_bg, front_img, back_oriented, front_box, back_box, out_dir / f_fname, out_dir / b_fname, out_dir / c_fname)
        )
        if len(pending_save_futures) > 6:
            try:
                pending_save_futures.pop(0).result(timeout=30)
            except Exception:
                pass

        base_rec = {
            "Scan_Order": str(idx),
            "SKU": sku_str,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "True" if needs_rev else "False",
            "Set": set_name,
            "Subset_Parallel": chosen_sub,
            "Card_Number": f"#{cnum_str}",
            "Player": player_name,
            "Team": team_name,
            "Print_Run": format_print_run(pr_val),
            "Attributes": attr_str,
            "Copy_Number": str(copy_num),
            **grade_info,
            "Raw_Price": "",
            "Valuation_Source": "Uncomped",
            "Min_Sale_Price": "",
            "Rec_Sale_Price": "",
            "PSA_9_Price": "",
            "BGS_9_5_Price": "",
            "PSA_10_Price": "",
            "Est_Graded_PSA": "",
            "Est_Graded_BGS": "",
            "EV_PSA": "",
            "EV_BGS": "",
            "Best_Grader": "RAW",
            "Max_Net_Gain": "",
            "Recommended_Action": "LIST RAW",
            "Template_Similarity": f"{tmpl_sim:.3f}",
            "Top_3_Template_Candidates": top3_str,
            "Valid_Checklist_Subsets": " | ".join(valid_subsets[:20]),
            "OCR_Confidence": str(ocr_score),
            "OCR_Signals": ocr_reasons,
            "Front_File": f_fname,
            "Back_File": b_fname,
            "Corners_File": c_fname,
            "Matched_Template_Front": matched_tmpl_front,
            "Matched_Template_Back": matched_tmpl_back,
            "Source_Batch": batch_name,
            "Source_PDF": pdf_p.name,
            "Date_Added": now_str,
            "Label_Printed": "False",
            "Manual_Override": "",
        }
        roi_info = compute_tier_aware_roi_and_recommendation(
            base_rec,
            tiers_data=tiers_data_batch,
            pricing_cfg=pricing_cfg_batch,
        )
        base_rec.update(roi_info)
        records.append(base_rec)
        processed_pdf_map[pdf_p.name.lower()] = sku_str

        # Stream cards live to Uncommitted Batches on every card (<=600 PDFs) or every 2 cards (>600 PDFs)
        if total_pdfs <= 600 or idx % 2 == 0 or idx == total_pdfs:
            for fut in pending_save_futures:
                try:
                    fut.result(timeout=30)
                except Exception:
                    pass
            pending_save_futures.clear()
            _flush_batch_manifest_preserving_user_edits(force_final=False)

        if progress_callback is not None:
            progress_callback(already_done_cnt + idx, max(original_total_pdfs, already_done_cnt + total_pdfs), base_rec)
    finally:
      for fut in pending_save_futures:
          try:
              fut.result(timeout=30)
          except Exception:
              pass
      io_pool.shutdown(wait=True)
      _flush_border_sig_cache(force=True)
      flush_neural_embeddings_if_dirty()

    _flush_batch_manifest_preserving_user_edits(force_final=True)
    manifest_df = pd.DataFrame(records, columns=BATCH_MANIFEST_COLUMNS)
    return out_dir, manifest_df


def reidentify_batch_cards(
    batch_dir: Path,
    target_mode: str = "flagged_and_suspect",
    selected_skus: Optional[list[str]] = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    card_size: str = "auto",
) -> tuple[pd.DataFrame, int, int]:
    batch_dir = Path(batch_dir)
    manifest_path = batch_dir / "Batch_Inventory_Manifest.csv"
    if not manifest_path.exists():
        if log_cb:
            log_cb(f"⚠️ Manifest not found in {batch_dir}")
        return pd.DataFrame(), 0, 0

    df = pd.read_csv(manifest_path, dtype=str, keep_default_na=False)
    if df.empty:
        if log_cb:
            log_cb(f"⚠️ Batch '{batch_dir.name}' has 0 cards.")
        return df, 0, 0

    if log_cb:
        log_cb(f"🧠 Re-Identify Batch '{batch_dir.name}' ({len(df):,} cards total | mode={target_mode})...")
        log_cb("📚 Loading checklist & lazy-indexing Reference Library + Collection images...")

    root_df, parallels_map, ordinary_roots, print_run_map = load_master_checklist(CHECKLIST_PATH, force_reload=False)
    template_catalog, reviewed_by_card, reviewed_parallels = index_set_templates_and_reviewed_cards(
        REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR, lazy_vectors=True, log_cb=log_cb
    )

    clean_locked_set = str(locked_set or "").strip()
    if clean_locked_set and ("MIXED" in clean_locked_set.upper() or "AUTO-DETECT" in clean_locked_set.upper()):
        clean_locked_set = ""

    clean_locked_subset = str(locked_subset or "").strip()
    if clean_locked_subset and ("AUTO-DETECT" in clean_locked_subset.upper() or "MIXED" in clean_locked_subset.upper()):
        clean_locked_subset = ""

    active_root_df = (
        root_df[root_df["Set"] == clean_locked_set]
        if (clean_locked_set and not root_df.empty and not root_df[root_df["Set"] == clean_locked_set].empty)
        else root_df
    )

    top_tier_thresh = int(RUNTIME_CONFIG.get("ocr_top_tier_threshold", 185))
    sel_set = set(selected_skus or [])
    rows_to_check = []
    batch_visual_memory: dict = {}

    for r_idx, row in df.iterrows():
        sku_s = str(row.get("SKU", "")).strip()
        ocr_conf = int(parse_price_val(row.get("OCR_Confidence", "0"), 0) or 0)
        needs_rev_r = str(row.get("Needs_Review", "")).lower() == "true"

        if target_mode == "selected_skus":
            if sku_s in sel_set:
                rows_to_check.append(r_idx)
        elif target_mode == "all":
            rows_to_check.append(r_idx)
        else:
            ocr_sig = str(row.get("OCR_Signals", ""))
            plr_s = str(row.get("Player", ""))
            is_body_only = ("BodyPlayer" in ocr_sig and "Card#" not in ocr_sig and "Insert#" not in ocr_sig)
            is_placeholder = "CHECKLIST TEAM CARD" in plr_s.upper() or plr_s == "Unknown Player"
            if needs_rev_r or ocr_conf < top_tier_thresh or is_body_only or is_placeholder:
                rows_to_check.append(r_idx)
            else:
                # Seed batch_visual_memory from already top-tier (>=190) cards in this batch for instant Tier 2/4 confirmation!
                fp_m = batch_dir / str(row.get("Front_File", "")).strip()
                bp_m = batch_dir / str(row.get("Back_File", "")).strip()
                if fp_m.exists():
                    s_m = str(row.get("Set", "")).strip()
                    sub_m = str(row.get("Subset_Parallel", "Base")).strip() or "Base"
                    cn_m = str(row.get("Card_Number", "")).strip().lstrip("#")
                    mk = (canonical_set_key(s_m), canonical_subset_key(sub_m, s_m), norm(cn_m))
                    if mk not in batch_visual_memory and len(batch_visual_memory) < 400:
                        try:
                            with Image.open(fp_m) as fim_m:
                                frgb = fim_m.convert("RGB")
                                fb_m = detect_physical_card_box(frgb)
                                fcrop_m = np.array(frgb.crop((fb_m[0], fb_m[1], max(fb_m[0] + 20, fb_m[2]), max(fb_m[1] + 20, fb_m[3]))))
                                fvec_m = _compute_visual_feature_vector(frgb, fb_m)
                            bvec_m, bcrop_m = None, None
                            if bp_m.exists():
                                with Image.open(bp_m) as bim_m:
                                    brgb = bim_m.convert("RGB")
                                    bb_m = detect_physical_card_box(brgb)
                                    bcrop_m = cv2.resize(np.array(brgb.crop((bb_m[0], bb_m[1], max(bb_m[0] + 20, bb_m[2]), max(bb_m[1] + 20, bb_m[3])))), (256, 356), interpolation=cv2.INTER_AREA)
                                    bvec_m = _compute_visual_feature_vector(brgb, bb_m)
                            batch_visual_memory[mk] = {
                                "subset": sub_m,
                                "front_vec": fvec_m,
                                "back_vec": bvec_m,
                                "front_rgb": cv2.resize(fcrop_m, (256, 356), interpolation=cv2.INTER_AREA),
                                "back_rgb": bcrop_m,
                                "front_rel": str(row.get("Matched_Template_Front", "")),
                                "back_rel": str(row.get("Matched_Template_Back", "")),
                            }
                        except Exception:
                            pass

    total_targets = max(1, len(rows_to_check))
    changed_count = 0
    if log_cb:
        log_cb(
            f"🔎 Selected {len(rows_to_check):,} card(s) to re-identify (seeded {len(batch_visual_memory):,} high-confidence visual templates from this batch)."
        )

    # Load batch_geometry_manifest.json when present so re-identification extracts tight
    # 0%-margin card crops strictly inside `outer_card_rect` (never feeding 5.5% display margin into DINOv2).
    reid_geom_map: dict[str, dict] = {}
    reid_gm_path = batch_dir / "batch_geometry_manifest.json"
    if reid_gm_path.exists():
        try:
            raw_gm = json.loads(reid_gm_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_gm, dict):
                reid_geom_map = raw_gm
        except Exception:
            reid_geom_map = {}

    pre_front_descs: dict[str, dict] = {}
    if rows_to_check and is_neural_embeddings_enabled() and not reid_geom_map:
        reid_front_paths = [
            batch_dir / str(df.loc[ri].get("Front_File", "")).strip()
            for ri in rows_to_check
            if str(df.loc[ri].get("Front_File", "")).strip()
        ]
        if reid_front_paths:
            pre_front_descs = precompute_batch_image_descriptors(reid_front_paths, require_multiregion=True, auto_persist=False)

    for pos_i, r_idx in enumerate(rows_to_check, 1):
        row = df.loc[r_idx]
        f_path = batch_dir / str(row.get("Front_File", "")).strip()
        b_path = batch_dir / str(row.get("Back_File", "")).strip()
        if not b_path.exists() or not f_path.exists():
            continue

        try:
            with Image.open(f_path) as _fim_reid:
                f_raw_dpi = _fim_reid.info.get("dpi")
                f_img = _fim_reid.convert("RGB")
            with Image.open(b_path) as _bim_reid:
                b_img = _bim_reid.convert("RGB")
            b_oriented, ocr_bundle = extract_back_ocr_and_orient(b_img, force_all_angles=True)
            back_rot_ang = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
            b_sc0 = ocr_bundle.get("back_score_0")
            b_best = float(ocr_bundle.get("back_best_score", 0.0) or 0.0)
            if back_rot_ang != 0 and b_sc0 is not None and (b_best < float(b_sc0) + 8.0):
                b_oriented = b_img
                back_rot_ang = 0

            row_set_hint = clean_locked_set
            row_root_df = (
                active_root_df[active_root_df["Set"] == row_set_hint]
                if (row_set_hint and not active_root_df[active_root_df["Set"] == row_set_hint].empty)
                else active_root_df
            )

            invalidate_image_caches(f_path)
            invalidate_image_caches(b_path)
            pre_row, _, _ = match_card_identity(ocr_bundle, row_root_df)
            pre_set = row_set_hint or (str(pre_row["Set"]).strip() if pre_row is not None else "")
            pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#") if pre_row is not None else ""
            pre_sub = clean_locked_subset or (str(pre_row["Subset"]).strip() if pre_row is not None else "Base")

            f_img, front_rot_ang, _ = orient_front_card_image(
                front_img=f_img,
                back_rotation_angle=back_rot_ang,
                set_name=pre_set,
                subset_name=pre_sub,
                card_number=pre_cnum,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                exclude_paths={str(f_path.resolve())},
            )

            _reid_fmt = str(card_size or "auto").strip().lower()
            _reid_fmt_arg = _reid_fmt if _reid_fmt in ("standard", "mini", "oversized") else None
            f_box = detect_physical_card_box(f_img, expected_format=_reid_fmt_arg)
            b_box = detect_physical_card_box(b_oriented, expected_format=_reid_fmt_arg)

            # Detect physical card size class (respecting embedded DPI & explicit card_size lock)
            reid_eff_size = _reid_fmt if _reid_fmt in ("standard", "mini", "oversized") else "auto"
            reid_size_conf = 1.0 if reid_eff_size in ("standard", "mini", "oversized") else 0.0
            reid_explicit_size = reid_eff_size in ("standard", "mini", "oversized")
            try:
                from Core.card_geometry import detect_card_size_class as _detect_card_size_reid

                sz_reid = _detect_card_size_reid(
                    f_img,
                    back_img=b_oriented,
                    front_box=f_box,
                    back_box=b_box,
                    dpi=float(RUNTIME_CONFIG.get("scanner_dpi", 600)),
                    card_size_hint=_reid_fmt if _reid_fmt in ("standard", "mini", "oversized", "auto") else "auto",
                    image_dpi=f_raw_dpi,
                )
                reid_eff_size = str(sz_reid.get("effective_card_size") or reid_eff_size or "standard")
                reid_size_conf = float(sz_reid.get("size_confidence") or 0.0)
            except Exception:
                pass

            # Filter checklist rows & parallel candidates by physical card size (preserving set_name context)
            unit_row_root_df = row_root_df
            unit_parallels_map = parallels_map
            try:
                from Core.parallel_inference import filter_candidates_by_card_size as _filter_cands_reid

                if reid_eff_size in ("mini", "standard", "oversized") and (reid_explicit_size or reid_size_conf >= 0.75):
                    unit_row_root_df = _filter_cands_reid(
                        row_root_df,
                        effective_card_size=reid_eff_size,
                        size_confidence=reid_size_conf,
                        explicit_override=reid_explicit_size,
                        set_name=row_set_hint or pre_set,
                    )
                    if isinstance(parallels_map, dict) and parallels_map:
                        filtered_pmap = {}
                        for pm_k, pm_subs in parallels_map.items():
                            pm_set = str(pm_k[0]) if (isinstance(pm_k, tuple) and len(pm_k) >= 1) else (row_set_hint or pre_set)
                            filtered_pmap[pm_k] = _filter_cands_reid(
                                pm_subs,
                                effective_card_size=reid_eff_size,
                                size_confidence=reid_size_conf,
                                explicit_override=reid_explicit_size,
                                set_name=pm_set,
                            )
                        unit_parallels_map = filtered_pmap
            except Exception:
                unit_row_root_df = row_root_df
                unit_parallels_map = parallels_map

            sku_reid_k = str(row.get("SKU") or "").strip()
            sku_geom = reid_geom_map.get(sku_reid_k) if isinstance(reid_geom_map, dict) else None
            f_outer_rect = (
                (sku_geom.get("front") or {}).get("outer_card_rect")
                if (isinstance(sku_geom, dict) and front_rot_ang == 0)
                else None
            )
            b_outer_rect = (
                (sku_geom.get("back") or {}).get("outer_card_rect")
                if (isinstance(sku_geom, dict) and back_rot_ang == 0)
                else None
            )
            try:
                from Core.image_deskew import extract_tight_card_crop as _extract_tight_reid

                f_id_crop = _extract_tight_reid(f_img, outer_card_rect=f_outer_rect, card_box_px=f_box, card_size=reid_eff_size)
                b_id_crop = _extract_tight_reid(b_oriented, outer_card_rect=b_outer_rect, card_box_px=b_box, card_size=reid_eff_size)
            except Exception:
                f_id_crop = None
                b_id_crop = None

            f_desc_pre = pre_front_descs.get(str(f_path.resolve()).lower()) if pre_front_descs and front_rot_ang == 0 else None
            id_res = identify_and_verify_card_pipeline(
                front_img=f_img,
                back_oriented=b_oriented,
                front_box=f_box,
                back_box=b_box,
                ocr_bundle=ocr_bundle,
                active_root_df=unit_row_root_df,
                parallels_map=unit_parallels_map,
                ordinary_roots=ordinary_roots,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                reviewed_parallels=reviewed_parallels,
                clean_locked_set=row_set_hint,
                clean_locked_subset=clean_locked_subset,
                stamped_pr=None,
                batch_visual_memory=batch_visual_memory,
                log_cb=log_cb,
                print_run_map=print_run_map,
                precomputed_front_desc=f_desc_pre,
                front_id_crop_img=f_id_crop,
                back_id_crop_img=b_id_crop,
                card_size_override=reid_eff_size if (reid_explicit_size or reid_size_conf >= 0.75) else "auto",
                excluded_identities=row.get("Excluded_Identities") or row.get("excluded_identities_json") or None,
            )

            new_set = id_res["Set"]
            new_cnum = id_res["Card_Number"]
            new_plr = id_res["Player"]
            new_tm = id_res["Team"]
            new_attr = id_res["Attributes"]
            chosen_sub = id_res["Subset"]

            # Mini Back disambiguation during Re-ID (matches batch ingest behavior)
            if reid_eff_size == "mini" and not clean_locked_subset:
                try:
                    from Core.parallel_inference import disambiguate_mini_back_variation as _disambig_mini_reid

                    pk_reid = (new_set, norm(new_cnum), norm(new_plr))
                    cand_mini_subs = list(
                        unit_parallels_map.get(pk_reid)
                        or unit_parallels_map.get((new_set, new_cnum, new_plr))
                        or []
                    )
                    if len(cand_mini_subs) > 1:
                        mb_res = _disambig_mini_reid(
                            back_img=b_id_crop if b_id_crop is not None else b_oriented,
                            candidate_subsets=cand_mini_subs,
                            template_catalog=template_catalog,
                            set_name=new_set,
                            card_number=new_cnum,
                            reviewed_by_card=reviewed_by_card,
                        )
                        mb_sub = str(mb_res.get("recommended_subset") or mb_res.get("best_subset") or "").strip()
                        mb_conf = float(mb_res.get("confidence") or 0.0)
                        mb_method = str(mb_res.get("method") or "none")
                        if mb_sub and mb_conf >= 0.45 and mb_method in ("back_template", "border_color_heuristic"):
                            chosen_sub = mb_sub
                            id_res["Subset"] = mb_sub
                            if mb_conf > float(id_res.get("Template_Similarity") or 0.0):
                                id_res["Template_Similarity"] = mb_conf
                            if mb_method == "back_template" and mb_conf >= 0.65:
                                id_res["Needs_Review"] = False
                            scores_mb = mb_res.get("scores") or {}
                            if isinstance(scores_mb, dict) and scores_mb:
                                top3_mb = sorted(scores_mb.items(), key=lambda kv: float(kv[1]), reverse=True)[:3]
                                id_res["Top_3_Template_Candidates"] = " | ".join(f"{k}({float(v):.3f})" for k, v in top3_mb)
                except Exception:
                    pass

            old_cnum = str(row.get("Card_Number", "")).strip().lstrip("#")
            old_plr = str(row.get("Player", "")).strip()

            if new_cnum != pre_cnum and new_cnum != "0":
                f_img_2, front_rot_2, _ = orient_front_card_image(
                    front_img=f_img,
                    back_rotation_angle=0,
                    set_name=new_set,
                    subset_name=chosen_sub,
                    card_number=new_cnum,
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                    exclude_paths={str(f_path.resolve())},
                )
                if front_rot_2 != 0:
                    f_img = f_img_2
                    front_rot_ang = (front_rot_ang + front_rot_2) % 360
                    f_box = detect_physical_card_box(f_img)

            # Save corrected rotations & regenerate 8-corner sheet + regrade whenever orientation changed
            if front_rot_ang != 0:
                try:
                    from Core.image_deskew import ensure_raw_original_backup as _ensure_raw_reid
                    _ensure_raw_reid(f_path)
                except Exception:
                    pass
                _save_card_image_preserving_format(f_img, f_path, jpeg_quality=94)
            if back_rot_ang != 0:
                try:
                    from Core.image_deskew import ensure_raw_original_backup as _ensure_raw_reid
                    _ensure_raw_reid(b_path)
                except Exception:
                    pass
                _save_card_image_preserving_format(b_oriented, b_path, jpeg_quality=94)
            if front_rot_ang != 0 or back_rot_ang != 0:
                c_fname_r = str(row.get("Corners_File", "")).strip() or _derive_corners_filename(f_path.name)
                c_im_r = build_corners_inspection_sheet(f_img, b_oriented, front_box=f_box, back_box=b_box)
                c_im_r.save(batch_dir / c_fname_r, format="JPEG", quality=92)
                ov_r, diag_r = _load_card_sidecar_overrides("batch", str(row.get("SKU") or "").strip(), batch_name=batch_dir.name)
                g_upd_r = estimate_card_pregrade(
                    f_img, b_oriented, front_box=f_box, back_box=b_box,
                    overrides=ov_r, diagnostics_path=diag_r,
                )
                for gk, gv in g_upd_r.items():
                    df.at[r_idx, gk] = gv
                if log_cb:
                    log_cb(f"    ↻ [Auto-Rotated SKU {row.get('SKU','')}] Front ↻{front_rot_ang}° | Back ↻{back_rot_ang}° -> Updated Corners & Grade")

            chk_pr_reid = (
                print_run_map.get((new_set, chosen_sub, norm(new_cnum)))
                or print_run_map.get((new_set, chosen_sub, new_cnum))
                or ""
            )
            pr_val = "" if (canonical_subset_key(chosen_sub, new_set) == "BASE" or not chk_pr_reid) else chk_pr_reid

            if new_cnum != old_cnum or new_plr != old_plr:
                changed_count += 1

            df.at[r_idx, "Set"] = new_set
            df.at[r_idx, "Card_Number"] = f"#{new_cnum}"
            df.at[r_idx, "Player"] = new_plr
            df.at[r_idx, "Team"] = new_tm
            df.at[r_idx, "Subset_Parallel"] = chosen_sub
            df.at[r_idx, "Print_Run"] = format_print_run(pr_val)
            df.at[r_idx, "Attributes"] = new_attr
            df.at[r_idx, "OCR_Confidence"] = str(id_res["OCR_Confidence"])
            df.at[r_idx, "OCR_Signals"] = id_res["OCR_Signals"]
            df.at[r_idx, "Template_Similarity"] = f"{id_res['Template_Similarity']:.3f}"
            df.at[r_idx, "Top_3_Template_Candidates"] = id_res["Top_3_Template_Candidates"]
            df.at[r_idx, "Matched_Template_Front"] = id_res["Matched_Template_Front"]
            df.at[r_idx, "Matched_Template_Back"] = id_res["Matched_Template_Back"]
            df.at[r_idx, "Needs_Review"] = "True" if id_res["Needs_Review"] else "False"
        except Exception:
            pass

        if progress_callback is not None:
            progress_callback(pos_i, total_targets, df.loc[r_idx].to_dict())

    flush_neural_embeddings_if_dirty()
    df, _, renamed_cnt = apply_manifest_overrides_and_rename(batch_dir, df_override=df)
    return df, changed_count, renamed_cnt


def regrade_batch_cards(
    batch_dir: Path,
    regenerate_corner_sheets: bool = True,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[pd.DataFrame, int]:
    batch_dir = Path(batch_dir)
    manifest_path = batch_dir / "Batch_Inventory_Manifest.csv"
    if not manifest_path.exists():
        if log_cb:
            log_cb(f"⚠️ Batch manifest not found: {manifest_path}")
        return pd.DataFrame(), 0

    df = pd.read_csv(manifest_path, dtype=str, keep_default_na=False)
    total_rows = max(1, len(df))
    regraded_count = 0
    if log_cb:
        log_cb(f"🔄 Starting Batch Pre-Grading on '{batch_dir.name}' ({len(df):,} cards | corner_sheets={regenerate_corner_sheets})...")

    for pos_i, (idx, row) in enumerate(df.iterrows(), 1):
        f_p = batch_dir / str(row.get("Front_File", "")).strip()
        b_p = batch_dir / str(row.get("Back_File", "")).strip()
        c_fname = str(row.get("Corners_File", "")).strip() or (_derive_corners_filename(f_p.name) if f_p.name else "")
        c_p = (batch_dir / c_fname) if c_fname else None
        if f_p.exists():
            try:
                f_im = Image.open(f_p).convert("RGB")
                b_im = Image.open(b_p).convert("RGB") if b_p.exists() else f_im
                sku_row = str(row.get("SKU") or "").strip()
                bg_row = _load_batch_geometry_for_sku(batch_dir, sku_row)
                f_box = None
                b_box = None
                if isinstance(bg_row, dict):
                    fb_raw = (bg_row.get("front") or {}).get("outer_card_box_px")
                    bb_raw = (bg_row.get("back") or {}).get("outer_card_box_px")
                    fsz = (bg_row.get("front") or {}).get("image_size")
                    bsz = (bg_row.get("back") or {}).get("image_size")
                    if isinstance(fb_raw, (list, tuple)) and len(fb_raw) == 4 and (not fsz or (abs(int(fsz[0]) - f_im.width) <= 2 and abs(int(fsz[1]) - f_im.height) <= 2)):
                        f_box = tuple(int(v) for v in fb_raw)
                    if isinstance(bb_raw, (list, tuple)) and len(bb_raw) == 4 and (not bsz or (abs(int(bsz[0]) - b_im.width) <= 2 and abs(int(bsz[1]) - b_im.height) <= 2)):
                        b_box = tuple(int(v) for v in bb_raw)
                if f_box is None:
                    f_box = detect_physical_card_box(f_im)
                if b_box is None:
                    b_box = detect_physical_card_box(b_im)
                ov_b, diag_b = _load_card_sidecar_overrides("batch", sku_row, batch_name=batch_dir.name)
                g_res = estimate_card_pregrade(
                    f_im, b_im, front_box=f_box, back_box=b_box,
                    overrides=ov_b, diagnostics_path=diag_b,
                    batch_geometry=bg_row,
                )
                for k, v in g_res.items():
                    df.at[idx, k] = v
                if regenerate_corner_sheets and c_p is not None and c_p.name:
                    c_im = build_corners_inspection_sheet(f_im, b_im, front_box=f_box, back_box=b_box)
                    c_im.save(c_p, format="JPEG", quality=92)
                regraded_count += 1
            except Exception:
                pass
        if progress_callback is not None:
            progress_callback(pos_i, total_rows, df.loc[idx].to_dict())

    df = recalculate_dataframe_multi_grader_roi(df)
    with interprocess_file_lock(manifest_path.with_suffix(".csv.lock")):
        atomic_write_bytes(
            manifest_path,
            lambda tmp_p: df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )
    return df, regraded_count


def regrade_inventory_cards(
    inv_df: Optional[pd.DataFrame] = None,
    regenerate_corner_sheets: bool = True,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[pd.DataFrame, int]:
    if inv_df is None:
        inv_df = load_inventory_df()
    if inv_df.empty:
        if log_cb:
            log_cb("⚠️ Master Inventory is empty — nothing to re-grade.")
        return inv_df, 0

    out = inv_df.copy()
    total = len(out)
    regraded_count = 0
    if log_cb:
        log_cb(f"🔄 Starting Full Inventory Pre-Grading across {total:,} card(s)...")

    for pos_i, (idx, row) in enumerate(out.iterrows(), 1):
        s_folder = REVIEWED_CARDS_DIR / sanitize_filename_part(str(row.get("Set", "")))
        f_fn = str(row.get("Front_File", "")).strip()
        b_fn = str(row.get("Back_File", "")).strip()
        c_fn = str(row.get("Corners_File", "")).strip()
        f_p = s_folder / f_fn if f_fn else None
        b_p = s_folder / b_fn if b_fn else None
        c_p = s_folder / c_fn if c_fn else None

        if f_p and f_p.exists():
            try:
                f_im = Image.open(f_p).convert("RGB")
                b_im = Image.open(b_p).convert("RGB") if (b_p and b_p.exists()) else f_im
                f_box = detect_physical_card_box(f_im)
                b_box = detect_physical_card_box(b_im)
                ov_i, diag_i = _load_card_sidecar_overrides("inventory", str(row.get("SKU") or "").strip())
                g_res = estimate_card_pregrade(
                    f_im, b_im, front_box=f_box, back_box=b_box,
                    overrides=ov_i, diagnostics_path=diag_i,
                )
                for k, v in g_res.items():
                    out.at[idx, k] = v
                if regenerate_corner_sheets and c_p:
                    c_im = build_corners_inspection_sheet(f_im, b_im, front_box=f_box, back_box=b_box)
                    c_im.save(c_p, format="JPEG", quality=92)
                regraded_count += 1
            except Exception:
                pass

        if progress_callback is not None:
            progress_callback(pos_i, total, out.loc[idx].to_dict())

    out = recalculate_dataframe_multi_grader_roi(out)
    out = merge_inventory_updates_by_sku(out, baseline_df=inv_df)
    return out, regraded_count



def rotate_card_image_file(img_path: Path | str, degrees: int | float | str = 90) -> dict:
    """
    Atomically rotates a card image file on disk clockwise by +90, 180, or 270 (normalizing -90 -> 270),
    and invalidates all cached visual/neural features for that image path.
    """
    p_obj = Path(img_path)
    if not p_obj.exists():
        raise FileNotFoundError(f"Image not found: {p_obj}")
    try:
        deg_f = float(degrees)
    except Exception as exc:
        raise ValueError(f"Invalid rotation angle: {degrees}") from exc
    if abs(deg_f - round(deg_f)) > 1e-6:
        raise ValueError(f"Rotation angle must be an integer multiple of 90: {degrees}")
    norm_deg = int(round(deg_f)) % 360
    if norm_deg not in (0, 90, 180, 270):
        raise ValueError(f"Unsupported rotation angle {degrees}; expected 90, 180, -90, or 270.")

    with Image.open(p_obj) as im:
        rgb_im = im.convert("RGB")
        if norm_deg == 90:
            rot_im = rgb_im.transpose(Image.Transpose.ROTATE_270)
        elif norm_deg == 180:
            rot_im = rgb_im.transpose(Image.Transpose.ROTATE_180)
        elif norm_deg == 270:
            rot_im = rgb_im.transpose(Image.Transpose.ROTATE_90)
        else:
            rot_im = rgb_im
        out_w, out_h = rot_im.size

    if norm_deg != 0:
        _save_card_image_preserving_format(rot_im, p_obj, jpeg_quality=94)
    invalidate_image_caches(p_obj)
    return {
        "success": True,
        "fileName": p_obj.name,
        "rotatedDegrees": norm_deg,
        "width": out_w,
        "height": out_h,
    }


def learn_orientation_from_manual_rotate(
    set_name: str,
    subset_name: str,
    card_number: str,
    *,
    batch_dir: Optional[Path | str] = None,
    side: str = "F",
    degrees: int = 0,
    total_cw: Optional[int] = None,
) -> dict:
    """
    Persists/updates the upright orientation prototype for `(Set, Subset, Card_Number)`
    and batch orientation hint whenever a user manually rotates a card in Guided Review or Deep-Dive.
    """
    norm_deg = int(degrees or 0) % 360
    eff_cw = int(total_cw) % 360 if total_cw is not None else norm_deg
    side_u = "B" if str(side or "").strip().upper().startswith("B") else "F"
    s_key = canonical_set_key(set_name or "")
    sub_key = canonical_subset_key(subset_name or "Base", set_name or "")
    c_key = norm(str(card_number or "").lstrip("#"))
    card_key = f"{s_key}|{sub_key}|{c_key}" if (s_key and c_key) else ""

    if batch_dir is not None:
        try:
            b_p = Path(batch_dir)
            if b_p.is_dir():
                hint_p = b_p / "batch_learned_orientation.json"
                data = {}
                if hint_p.is_file():
                    try:
                        raw = json.loads(hint_p.read_text(encoding="utf-8-sig"))
                        if isinstance(raw, dict):
                            data = raw
                    except Exception:
                        data = {}
                hints = data.setdefault("batch_hint", {})
                hints["front_cw" if side_u == "F" else "back_cw"] = eff_cw
                hints["updated_at"] = datetime.now().isoformat(timespec="seconds")
                if card_key:
                    cards_map = data.setdefault("cards", {})
                    c_entry = cards_map.setdefault(card_key, {})
                    c_entry["front_cw" if side_u == "F" else "back_cw"] = eff_cw
                    c_entry["set"] = str(set_name or "")
                    c_entry["subset"] = str(subset_name or "Base")
                    c_entry["card_number"] = str(card_number or "")
                tmp_p = hint_p.with_suffix(".json.tmp")
                tmp_p.write_text(json.dumps(data, indent=2), encoding="utf-8")
                os.replace(str(tmp_p), str(hint_p))
        except Exception:
            pass

    if card_key:
        try:
            cache_dir = Path(os.environ.get("CARDS_CACHE_DIR") or CACHE_DIR)
            cache_dir.mkdir(parents=True, exist_ok=True)
            global_hint_p = cache_dir / "learned_orientations.json"
            g_data = {}
            if global_hint_p.is_file():
                try:
                    raw_g = json.loads(global_hint_p.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_g, dict):
                        g_data = raw_g
                except Exception:
                    g_data = {}
            g_entry = g_data.setdefault(card_key, {})
            g_entry["front_cw" if side_u == "F" else "back_cw"] = eff_cw
            g_entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
            tmp_g = global_hint_p.with_suffix(".json.tmp")
            tmp_g.write_text(json.dumps(g_data, indent=2), encoding="utf-8")
            os.replace(str(tmp_g), str(global_hint_p))
        except Exception:
            pass

    return {"ok": True, "card_key": card_key, "side": side_u, "cw": eff_cw}


def reprocess_single_batch_card(
    batch_dir: Path,
    sku: str,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    regrade_too: bool = True,
) -> dict:
    """
    Re-runs OCR, 5-Tier Visual Confirmation, Parallel Self-Correction, and optional Pre-Grading
    on a single physical card SKU inside an uncommitted batch (for Guided Review's Reprocess button).
    Always clears/ignores stale prior Set guesses unless `locked_set` is explicitly pinned.
    """
    batch_dir = Path(batch_dir)
    man_path = batch_dir / "Batch_Inventory_Manifest.csv"
    if not man_path.exists():
        return {"success": False, "error": f"Batch manifest not found: {man_path}"}

    df = pd.read_csv(man_path, dtype=str, keep_default_na=False)
    sku_s = str(sku or "").strip()
    hits = df.index[df["SKU"].astype(str).str.strip() == sku_s].tolist()
    if not hits:
        return {"success": False, "error": f"SKU {sku_s} not found in batch {batch_dir.name}"}

    r_idx = hits[0]
    row = df.loc[r_idx]
    f_path = batch_dir / str(row.get("Front_File", "")).strip()
    b_path = batch_dir / str(row.get("Back_File", "")).strip()
    if not f_path.exists() or not b_path.exists():
        return {"success": False, "error": f"Card images missing on disk for SKU {sku_s}"}

    from Core.config import SET_CHECKLISTS_DIR
    explicit_locked_set = str(locked_set or "").strip()
    if explicit_locked_set and ("MIXED" in explicit_locked_set.upper() or "AUTO-DETECT" in explicit_locked_set.upper()):
        explicit_locked_set = ""
    explicit_locked_subset = str(locked_subset or "").strip()
    if explicit_locked_subset and ("AUTO-DETECT" in explicit_locked_subset.upper() or "MIXED" in explicit_locked_subset.upper()):
        explicit_locked_subset = ""

    chk_p = CHECKLIST_PATH
    if explicit_locked_set:
        cand_s = SET_CHECKLISTS_DIR / f"{sanitize_filename_part(explicit_locked_set)}.csv"
        if cand_s.exists():
            chk_p = cand_s

    root_df, parallels_map, ordinary_roots, print_run_map = load_master_checklist(chk_p, force_reload=False)
    template_catalog, reviewed_by_card, reviewed_parallels = index_set_templates_and_reviewed_cards(
        REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR, locked_set=explicit_locked_set or None, lazy_vectors=True
    )

    # Invalidate any stale in-memory visual/neural caches before reading freshly rotated images from disk
    invalidate_image_caches(f_path)
    invalidate_image_caches(b_path)

    with Image.open(f_path) as fim:
        f_img = fim.convert("RGB")
    with Image.open(b_path) as bim:
        b_img = bim.convert("RGB")

    b_oriented, ocr_bundle = extract_back_ocr_and_orient(b_img, force_all_angles=True)
    back_rot_ang = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
    b_sc0 = ocr_bundle.get("back_score_0")
    b_best = float(ocr_bundle.get("back_best_score", 0.0) or 0.0)
    if back_rot_ang != 0 and b_sc0 is not None and (b_best < float(b_sc0) + 8.0):
        b_oriented = b_img
        back_rot_ang = 0

    active_root = (
        root_df[root_df["Set"] == explicit_locked_set]
        if (explicit_locked_set and not root_df[root_df["Set"] == explicit_locked_set].empty)
        else root_df
    )
    pre_row, _, _ = match_card_identity(ocr_bundle, active_root)
    pre_set = explicit_locked_set or (str(pre_row["Set"]).strip() if pre_row is not None else "")
    pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#") if pre_row is not None else ""
    pre_sub = explicit_locked_subset or (str(pre_row["Subset"]).strip() if pre_row is not None else "Base")

    f_img, front_rot_ang, _ = orient_front_card_image(
        front_img=f_img,
        back_rotation_angle=back_rot_ang,
        set_name=pre_set,
        subset_name=pre_sub,
        card_number=pre_cnum,
        template_catalog=template_catalog,
        reviewed_by_card=reviewed_by_card,
        exclude_paths={str(f_path.resolve())},
    )

    f_box = detect_physical_card_box(f_img)
    b_box = detect_physical_card_box(b_oriented)

    id_res = identify_and_verify_card_pipeline(
        front_img=f_img,
        back_oriented=b_oriented,
        front_box=f_box,
        back_box=b_box,
        ocr_bundle=ocr_bundle,
        active_root_df=active_root,
        parallels_map=parallels_map,
        ordinary_roots=ordinary_roots,
        template_catalog=template_catalog,
        reviewed_by_card=reviewed_by_card,
        reviewed_parallels=reviewed_parallels,
        clean_locked_set=explicit_locked_set,
        clean_locked_subset=explicit_locked_subset,
        stamped_pr=None,
        print_run_map=print_run_map,
        excluded_identities=row.get("Excluded_Identities") or row.get("excluded_identities_json") or None,
    )

    new_set = id_res["Set"]
    new_cnum = id_res["Card_Number"]
    new_plr = id_res["Player"]
    chosen_sub = id_res["Subset"]

    if new_cnum != pre_cnum and new_cnum != "0":
        f_img_2, front_rot_2, _ = orient_front_card_image(
            front_img=f_img,
            back_rotation_angle=0,
            set_name=new_set,
            subset_name=chosen_sub,
            card_number=new_cnum,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            exclude_paths={str(f_path.resolve())},
        )
        if front_rot_2 != 0:
            f_img = f_img_2
            front_rot_ang = (front_rot_ang + front_rot_2) % 360
            f_box = detect_physical_card_box(f_img)

    # Persist corrected upright Front & Back images whenever rotation was needed
    if front_rot_ang != 0:
        _save_card_image_preserving_format(f_img, f_path, jpeg_quality=94)
    if back_rot_ang != 0:
        _save_card_image_preserving_format(b_oriented, b_path, jpeg_quality=94)

    chk_pr_single = (
        print_run_map.get((new_set, chosen_sub, norm(new_cnum)))
        or print_run_map.get((new_set, chosen_sub, new_cnum))
        or ""
    )
    pr_val = "" if (canonical_subset_key(chosen_sub, new_set) == "BASE" or not chk_pr_single) else chk_pr_single

    df.at[r_idx, "Set"] = new_set
    df.at[r_idx, "Card_Number"] = f"#{new_cnum}"
    df.at[r_idx, "Player"] = new_plr
    df.at[r_idx, "Team"] = id_res["Team"]
    df.at[r_idx, "Subset_Parallel"] = chosen_sub
    df.at[r_idx, "Print_Run"] = format_print_run(pr_val)
    df.at[r_idx, "Attributes"] = id_res["Attributes"]
    df.at[r_idx, "OCR_Confidence"] = str(id_res["OCR_Confidence"])
    df.at[r_idx, "OCR_Signals"] = id_res["OCR_Signals"]
    df.at[r_idx, "Template_Similarity"] = f"{id_res['Template_Similarity']:.3f}"
    df.at[r_idx, "Top_3_Template_Candidates"] = id_res["Top_3_Template_Candidates"]
    df.at[r_idx, "Matched_Template_Front"] = id_res["Matched_Template_Front"]
    df.at[r_idx, "Matched_Template_Back"] = id_res["Matched_Template_Back"]
    df.at[r_idx, "Needs_Review"] = "True" if id_res["Needs_Review"] else "False"

    if regrade_too or front_rot_ang != 0 or back_rot_ang != 0:
        c_fname_s = str(row.get("Corners_File", "")).strip() or _derive_corners_filename(f_path.name)
        try:
            c_im_s = build_corners_inspection_sheet(f_img, b_oriented, front_box=f_box, back_box=b_box)
            c_im_s.save(batch_dir / c_fname_s, format="JPEG", quality=92)
        except Exception:
            pass
        ov_sb, diag_sb = _load_card_sidecar_overrides("batch", sku_s, batch_name=batch_dir.name)
        g_res = estimate_card_pregrade(
            f_img,
            b_oriented,
            front_box=f_box,
            back_box=b_box,
            front_patch_tokens=id_res.get("front_patch_tokens"),
            overrides=ov_sb,
            diagnostics_path=diag_sb,
        )
        for gk, gv in g_res.items():
            df.at[r_idx, gk] = gv

    res_df, _, ren_cnt = apply_manifest_overrides_and_rename(
        batch_dir, df_override=df, target_skus={sku_s}, master_df_override=root_df
    )
    updated_row = res_df[res_df["SKU"].astype(str).str.strip() == sku_s].iloc[0].to_dict()
    _flush_border_sig_cache(force=True)
    return {
        "success": True,
        "sku": sku_s,
        "renamedCount": ren_cnt,
        "card": updated_row,
        "cards": res_df.to_dict(orient="records"),
    }



def reprocess_batch_cards_list(
    batch_dir: Path,
    skus: list[str],
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    regrade_too: bool = True,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Parallel-worker entrypoint to reprocess 1 or more specific SKUs inside an uncommitted batch
    with live `[i/total]` progress telemetry and incremental manifest saves.
    """
    batch_dir = Path(batch_dir)
    clean_skus = [str(s).strip() for s in (skus or []) if str(s).strip()]
    if not clean_skus:
        return {"success": False, "error": "No SKUs supplied for batch reprocessing."}

    total = len(clean_skus)
    processed = 0
    last_card: dict = {}
    if log_cb:
        log_cb(f"🔄 Reprocessing {total} card(s) in batch '{batch_dir.name}' (regrade={regrade_too})...")

    for idx_i, sku_s in enumerate(clean_skus, 1):
        res = reprocess_single_batch_card(
            batch_dir=batch_dir,
            sku=sku_s,
            locked_set=locked_set,
            locked_subset=locked_subset,
            regrade_too=regrade_too,
        )
        if res.get("success") and isinstance(res.get("card"), dict):
            processed += 1
            last_card = res["card"]
            if progress_callback is not None:
                progress_callback(idx_i, total, last_card)
        elif log_cb:
            log_cb(f"  [{idx_i}/{total}] ⚠️ Failed reprocessing SKU {sku_s}: {res.get('error', 'Unknown error')}")

    return {
        "success": processed > 0,
        "processedCount": processed,
        "skus": clean_skus,
        "lastCard": last_card,
    }


def _locate_inventory_card_images(row: dict, sku_str: str) -> tuple[Optional[Path], Optional[Path], Optional[Path]]:
    """Finds a committed Inventory SKU's Front, Back, and Corners images inside `_My_Collection`."""
    set_folder = REVIEWED_CARDS_DIR / sanitize_filename_part(str(row.get("Set") or "").strip())
    f_name = str(row.get("Front_File") or "").strip()
    b_name = str(row.get("Back_File") or "").strip()
    c_name = str(row.get("Corners_File") or "").strip()

    f_p = (set_folder / f_name) if f_name else None
    b_p = (set_folder / b_name) if b_name else None
    c_p = (set_folder / c_name) if c_name else None

    if f_p is not None and not f_p.exists():
        f_p = None
    if b_p is not None and not b_p.exists():
        b_p = None
    if c_p is not None and not c_p.exists():
        c_p = None

    # Fallback lookup by exact 7-digit SKU suffix anywhere under _My_Collection
    # Matches both unified `_[{sku}]_{F|B|C}.{jpg|jpeg|png}` and legacy `_{sku}_{F|B|C}.{jpg|jpeg|png}`
    if (f_p is None or b_p is None) and sku_str and REVIEWED_CARDS_DIR.exists():
        sku_up = sku_str.upper()
        f_suffixes = tuple(f"{tag}_F.{ext}" for tag in (f"_[{sku_up}]", f"_{sku_up}") for ext in ("PNG", "JPG", "JPEG"))
        b_suffixes = tuple(f"{tag}_B.{ext}" for tag in (f"_[{sku_up}]", f"_{sku_up}") for ext in ("PNG", "JPG", "JPEG"))
        c_suffixes = tuple(f"{tag}_C.{ext}" for tag in (f"_[{sku_up}]", f"_{sku_up}") for ext in ("JPG", "JPEG", "PNG"))
        for cand in REVIEWED_CARDS_DIR.rglob("*"):
            if not cand.is_file() or cand.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                continue
            n_up = cand.name.upper()
            if f"_[{sku_up}]_" not in n_up and f"_{sku_up}_" not in n_up:
                continue
            if f_p is None and n_up.endswith(f_suffixes):
                f_p = cand
            elif b_p is None and n_up.endswith(b_suffixes):
                b_p = cand
            elif c_p is None and n_up.endswith(c_suffixes):
                c_p = cand
            if f_p is not None and b_p is not None and c_p is not None:
                break
    return f_p, b_p, c_p


def reprocess_inventory_skus(
    skus: list[str],
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    regrade_too: bool = True,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Re-scans physical `_My_Collection` Front & Back images for 1 or more Master Inventory SKUs:
      1. Runs 4-angle orientation, 5-Tier OCR + Visual Confirmation, Parallel Self-Correction,
         and optional Pre-Grading + 8-Corner sheet regeneration.
      2. Updates `Inventory.csv` (marking `Label_Printed = False` if any label-visible identity
         field changed), recalculates multi-grader ROI, and renames `_My_Collection` files cleanly.
    """
    from Core.config import SET_CHECKLISTS_DIR
    from Core.database import load_inventory_df, save_inventory_df, sync_inventory_copy_numbers_and_files

    clean_skus = [str(s).strip() for s in (skus or []) if str(s).strip()]
    if not clean_skus:
        return {"success": False, "error": "No SKUs specified for inventory reprocessing."}

    inv_df = load_inventory_df()
    if inv_df.empty:
        return {"success": False, "error": "Master Inventory.csv is empty."}

    prev_df = inv_df.copy()
    inv_df["SKU"] = inv_df["SKU"].astype(str).str.strip()
    target_indices = []
    for s_val in clean_skus:
        hits = inv_df.index[inv_df["SKU"] == s_val].tolist()
        if hits:
            target_indices.append((s_val, hits[0]))

    if not target_indices:
        return {"success": False, "error": f"None of the requested SKU(s) were found in Inventory.csv."}

    explicit_locked_set = str(locked_set or "").strip()
    if explicit_locked_set and ("MIXED" in explicit_locked_set.upper() or "AUTO-DETECT" in explicit_locked_set.upper()):
        explicit_locked_set = ""
    explicit_locked_subset = str(locked_subset or "").strip()
    if explicit_locked_subset and ("AUTO-DETECT" in explicit_locked_subset.upper() or "MIXED" in explicit_locked_subset.upper()):
        explicit_locked_subset = ""

    single_set_hint = explicit_locked_set
    chk_path = CHECKLIST_PATH
    if single_set_hint:
        cand_s = SET_CHECKLISTS_DIR / f"{sanitize_filename_part(single_set_hint)}.csv"
        if cand_s.exists():
            chk_path = cand_s

    if log_cb:
        log_cb(
            f"🔄 Reprocessing {len(target_indices)} Master Inventory SKU(s) "
            f"(checklist={chk_path.name}, regrade={regrade_too})..."
        )

    root_df, parallels_map, ordinary_roots, print_run_map = load_master_checklist(chk_path, force_reload=False)
    template_catalog, reviewed_by_card, reviewed_parallels = index_set_templates_and_reviewed_cards(
        REFERENCE_TEMPLATES_DIR,
        REVIEWED_CARDS_DIR,
        locked_set=single_set_hint or None,
        lazy_vectors=True,
        log_cb=log_cb,
    )

    total_targets = len(target_indices)
    processed_indices: list[int] = []

    for sku_s_p, r_idx_p in target_indices:
        fp_c, bp_c, _ = _locate_inventory_card_images(inv_df.loc[r_idx_p].to_dict(), sku_s_p)
        if fp_c is not None:
            invalidate_image_caches(fp_c)
        if bp_c is not None:
            invalidate_image_caches(bp_c)

    pre_inv_descs: dict[str, dict] = {}
    if target_indices and is_neural_embeddings_enabled():
        inv_front_paths = []
        for sku_s_p, r_idx_p in target_indices:
            fp_p, _, _ = _locate_inventory_card_images(inv_df.loc[r_idx_p].to_dict(), sku_s_p)
            if fp_p is not None and fp_p.exists():
                inv_front_paths.append(fp_p)
        if inv_front_paths:
            pre_inv_descs = precompute_batch_image_descriptors(inv_front_paths, require_multiregion=True, auto_persist=False)

    for pos_i, (sku_s, r_idx) in enumerate(target_indices, 1):
        row_d = inv_df.loc[r_idx].to_dict()
        f_p, b_p, c_p = _locate_inventory_card_images(row_d, sku_s)
        if f_p is None or not f_p.exists():
            if log_cb:
                log_cb(f"  [{pos_i}/{total_targets}] ⚠️ Front image missing on disk for SKU {sku_s}; skipping.")
            continue

        try:
            with Image.open(f_p) as fim:
                f_img = fim.convert("RGB")
            if b_p is not None and b_p.exists():
                with Image.open(b_p) as bim:
                    b_img = bim.convert("RGB")
            else:
                b_img = f_img

            b_oriented, ocr_bundle = extract_back_ocr_and_orient(b_img, force_all_angles=True)
            back_rot_ang = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
            b_sc0 = ocr_bundle.get("back_score_0")
            b_best = float(ocr_bundle.get("back_best_score", 0.0) or 0.0)
            if back_rot_ang != 0 and b_sc0 is not None and (b_best < float(b_sc0) + 8.0):
                b_oriented = b_img
                back_rot_ang = 0

            row_set_hint = explicit_locked_set
            active_root = (
                root_df[root_df["Set"] == row_set_hint]
                if (row_set_hint and not root_df[root_df["Set"] == row_set_hint].empty)
                else root_df
            )

            pre_row, _, _ = match_card_identity(ocr_bundle, active_root)
            pre_set = row_set_hint or (str(pre_row["Set"]).strip() if pre_row is not None else "")
            pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#") if pre_row is not None else ""
            pre_sub = explicit_locked_subset or (str(pre_row["Subset"]).strip() if pre_row is not None else "Base")

            f_img_oriented, front_rot_ang, front_rot_rsn = orient_front_card_image(
                front_img=f_img,
                back_rotation_angle=back_rot_ang,
                set_name=pre_set,
                subset_name=pre_sub,
                card_number=pre_cnum,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                exclude_paths={str(f_p.resolve())},
            )
            if front_rot_ang != 0:
                f_img = f_img_oriented
                try:
                    _save_card_image_preserving_format(f_img, f_p, jpeg_quality=94)
                except Exception:
                    pass
            if back_rot_ang != 0 and b_p is not None and b_p.exists():
                try:
                    _save_card_image_preserving_format(b_oriented, b_p, jpeg_quality=94)
                except Exception:
                    pass
            if log_cb and (front_rot_ang != 0 or back_rot_ang != 0):
                log_cb(f"    ↻ [Auto-Orient SKU {sku_s}] Front ↻{front_rot_ang}° ({front_rot_rsn}) | Back ↻{back_rot_ang}°")

            f_box = detect_physical_card_box(f_img)
            b_box = detect_physical_card_box(b_oriented)

            f_desc_inv = pre_inv_descs.get(str(f_p.resolve()).lower()) if pre_inv_descs and front_rot_ang == 0 else None
            id_res = identify_and_verify_card_pipeline(
                front_img=f_img,
                back_oriented=b_oriented,
                front_box=f_box,
                back_box=b_box,
                ocr_bundle=ocr_bundle,
                active_root_df=active_root,
                parallels_map=parallels_map,
                ordinary_roots=ordinary_roots,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                reviewed_parallels=reviewed_parallels,
                clean_locked_set=row_set_hint,
                clean_locked_subset=str(locked_subset or "").strip(),
                stamped_pr=None,
                log_cb=log_cb,
                print_run_map=print_run_map,
                precomputed_front_desc=f_desc_inv,
            )

            new_set = id_res["Set"]
            new_cnum = str(id_res["Card_Number"]).strip().lstrip("#")
            new_plr = id_res["Player"]
            new_tm = id_res["Team"]
            chosen_sub = id_res["Subset"]
            chk_pr = (
                print_run_map.get((new_set, chosen_sub, norm(new_cnum)))
                or print_run_map.get((new_set, chosen_sub, new_cnum))
                or ""
            )
            new_pr = "" if (canonical_subset_key(chosen_sub, new_set) == "BASE" or not chk_pr) else format_print_run(chk_pr)

            label_changed = (
                new_set != str(row_d.get("Set") or "").strip()
                or chosen_sub != str(row_d.get("Subset") or "").strip()
                or new_cnum != str(row_d.get("Card Number") or "").strip().lstrip("#")
                or new_plr != str(row_d.get("Player") or "").strip()
                or new_tm != str(row_d.get("Team") or "").strip()
                or new_pr != str(row_d.get("Print Run") or "").strip()
            )

            inv_df.at[r_idx, "Set"] = new_set
            inv_df.at[r_idx, "Subset"] = chosen_sub
            inv_df.at[r_idx, "Card Number"] = new_cnum
            inv_df.at[r_idx, "Player"] = new_plr
            inv_df.at[r_idx, "Team"] = new_tm
            inv_df.at[r_idx, "Print Run"] = new_pr
            inv_df.at[r_idx, "Attributes"] = id_res["Attributes"]
            inv_df.at[r_idx, "OCR_Confidence"] = str(id_res["OCR_Confidence"])
            inv_df.at[r_idx, "OCR_Signals"] = id_res["OCR_Signals"]
            inv_df.at[r_idx, "Template_Similarity"] = f"{id_res['Template_Similarity']:.3f}"
            inv_df.at[r_idx, "Top_3_Template_Candidates"] = id_res["Top_3_Template_Candidates"]
            inv_df.at[r_idx, "Matched_Template_Front"] = id_res["Matched_Template_Front"]
            inv_df.at[r_idx, "Matched_Template_Back"] = id_res["Matched_Template_Back"]
            inv_df.at[r_idx, "Needs_Review"] = "True" if id_res["Needs_Review"] else "False"
            if label_changed:
                inv_df.at[r_idx, "Label_Printed"] = "False"

            if new_cnum != pre_cnum and new_cnum != "0":
                f_img_2, front_rot_2, front_rsn_2 = orient_front_card_image(
                    front_img=f_img,
                    back_rotation_angle=0,
                    set_name=new_set,
                    subset_name=chosen_sub,
                    card_number=new_cnum,
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                    exclude_paths={str(f_p.resolve())},
                )
                if front_rot_2 != 0:
                    f_img = f_img_2
                    front_rot_ang = (front_rot_ang + front_rot_2) % 360
                    try:
                        _save_card_image_preserving_format(f_img, f_p, jpeg_quality=94)
                    except Exception:
                        pass
                    f_box = detect_physical_card_box(f_img)
                    if log_cb:
                        log_cb(f"    ↻ [Post-ID Orient SKU {sku_s}] Front ↻{front_rot_2}° ({front_rsn_2})")

            if regrade_too or front_rot_ang != 0 or back_rot_ang != 0:
                ov_si, diag_si = _load_card_sidecar_overrides("inventory", sku_s)
                g_res = estimate_card_pregrade(
                    f_img,
                    b_oriented,
                    front_box=f_box,
                    back_box=b_box,
                    front_patch_tokens=id_res.get("front_patch_tokens"),
                    overrides=ov_si,
                    diagnostics_path=diag_si,
                )
                for gk, gv in g_res.items():
                    if gk in inv_df.columns:
                        inv_df.at[r_idx, gk] = gv
                target_c_p = c_p
                if target_c_p is None and f_p.name.upper().endswith(("_F.JPG", "_F.JPEG", "_F.PNG")):
                    target_c_p = f_p.with_name(_derive_corners_filename(f_p.name))
                if target_c_p is not None and target_c_p.parent.exists():
                    try:
                        c_im = build_corners_inspection_sheet(f_img, b_oriented, front_box=f_box, back_box=b_box)
                        c_im.save(target_c_p, format="JPEG", quality=92)
                    except Exception:
                        pass

            processed_indices.append(r_idx)
            if progress_callback is not None:
                progress_callback(pos_i, total_targets, inv_df.loc[r_idx].to_dict())
        except Exception as e:
            if log_cb:
                log_cb(f"  [{pos_i}/{total_targets}] ❌ Error reprocessing SKU {sku_s}: {e}")

    renamed_cnt = 0
    if processed_indices:
        sub_roi = recalculate_dataframe_multi_grader_roi(inv_df.loc[processed_indices].copy())
        for col_c in sub_roi.columns:
            if col_c not in inv_df.columns:
                inv_df[col_c] = ""
            inv_df.loc[processed_indices, col_c] = sub_roi[col_c]

        upd_slice = inv_df.loc[processed_indices].copy()
        base_by_sku = {}
        if not prev_df.empty and "SKU" in prev_df.columns:
            for _, b_r in prev_df.iterrows():
                b_s = str(b_r.get("SKU") or "").strip()
                if b_s:
                    base_by_sku[b_s] = b_r.to_dict()

        def _merge_reprocessed_and_sync(fresh_df: pd.DataFrame) -> pd.DataFrame:
            nonlocal renamed_cnt
            if fresh_df.empty or "SKU" not in fresh_df.columns:
                return fresh_df
            prev_fresh_df = fresh_df.copy()
            fresh_df = fresh_df.copy()
            fresh_df["SKU"] = fresh_df["SKU"].astype(str).str.strip()
            sku_idx_map = {str(s).strip(): i for i, s in zip(fresh_df.index, fresh_df["SKU"]) if str(s).strip()}
            for _, u_row in upd_slice.iterrows():
                u_sku = str(u_row.get("SKU") or "").strip()
                t_idx = sku_idx_map.get(u_sku)
                if t_idx is None:
                    continue
                b_rec = base_by_sku.get(u_sku)
                for col_u in upd_slice.columns:
                    if col_u == "SKU":
                        continue
                    new_v = u_row.get(col_u)
                    if b_rec is not None and str(new_v) == str(b_rec.get(col_u, "")):
                        continue
                    if col_u not in fresh_df.columns:
                        fresh_df[col_u] = ""
                    fresh_df.at[t_idx, col_u] = new_v
            synced_df, renamed_cnt = sync_inventory_copy_numbers_and_files(fresh_df, previous_inv_df=prev_fresh_df)
            return synced_df

        inv_df = update_inventory_df_atomic(_merge_reprocessed_and_sync)

    _flush_border_sig_cache(force=True)
    flush_neural_embeddings_if_dirty()
    if log_cb:
        log_cb(f"✅ Reprocessed {len(processed_indices)}/{total_targets} Inventory SKU(s) ({renamed_cnt} _My_Collection file set(s) renamed).")
    return {
        "success": len(processed_indices) > 0,
        "processedCount": len(processed_indices),
        "renamedCount": renamed_cnt,
        "skus": clean_skus,
    }



def fix_card_rotations_and_regrade(
    scope: str = "all",
    set_filter: Optional[str] = None,
    dry_run: bool = False,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Standalone Card Rotation Fixer (DevTools Utility — ZERO Re-Identification):
      - Inspects existing card scans across Master Inventory (`_My_Collection`), Uncommitted Batches,
        or both (`scope in ('all', 'inventory', 'batches')`).
      - Keeps every card's existing identity (`Set`, `Subset`, `Card Number`, `Player`, `Team`,
        `Print Run`, `SKU`, manual prices) 100% untouched.
      - Checks both Back (4-angle OCR geometry) and Front (Reference-guided + Front-OCR geometry,
        excluding the card's own file from references).
      - ONLY on impacted cards where Front or Back actually rotated:
          1. Saves the corrected upright `_F.jpg` and/or `_B.jpg` in-place.
          2. Regenerates the 8-Corner Inspection Sheet (`_C.jpg`).
          3. Re-runs `estimate_card_pregrade()` and recalculates multi-grader ROI (preserving manual prices).
    """
    from Core.config import BATCHES_DIR
    from Core.database import load_inventory_df, save_inventory_df

    clean_scope = str(scope or "all").strip().lower()
    clean_set_filter = str(set_filter or "").strip()
    if clean_set_filter in ("All Sets", "ALL"):
        clean_set_filter = ""

    if log_cb:
        log_cb(
            f"↻ Starting Card Rotation Fixer (scope={clean_scope}, set={clean_set_filter or 'All Sets'}, "
            f"dry_run={dry_run}) — Identity fields will NOT be modified."
        )

    template_catalog, reviewed_by_card, _ = index_set_templates_and_reviewed_cards(
        REFERENCE_TEMPLATES_DIR,
        REVIEWED_CARDS_DIR,
        locked_set=clean_set_filter or None,
        lazy_vectors=True,
        log_cb=log_cb,
    )

    # Collect work units first so overall progress bar & ETA are exact
    inv_df = pd.DataFrame()
    inv_work: list[int] = []
    if clean_scope in ("all", "inventory"):
        inv_df = load_inventory_df()
        if not inv_df.empty:
            for r_idx, row in inv_df.iterrows():
                if clean_set_filter and str(row.get("Set") or "").strip() != clean_set_filter:
                    continue
                inv_work.append(r_idx)

    batch_jobs: list[tuple[Path, Path, pd.DataFrame, list[int]]] = []
    if clean_scope in ("all", "batches") and BATCHES_DIR.exists():
        for b_dir in sorted(BATCHES_DIR.iterdir()):
            if not b_dir.is_dir() or b_dir.name.lower() == "archive" or (b_dir / "_COMMITTED.lock").exists():
                continue
            man_p = b_dir / "Batch_Inventory_Manifest.csv"
            if not man_p.exists():
                continue
            try:
                bdf = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                if bdf.empty:
                    continue
                b_rows = [
                    ri for ri, rr in bdf.iterrows()
                    if not clean_set_filter or str(rr.get("Set") or "").strip() == clean_set_filter
                ]
                if b_rows:
                    batch_jobs.append((b_dir, man_p, bdf, b_rows))
            except Exception:
                continue

    total_to_check = len(inv_work) + sum(len(x[3]) for x in batch_jobs)
    if total_to_check == 0:
        msg = "No cards found matching the selected Rotation Fixer scope/set filter."
        if log_cb:
            log_cb(f"⚠️ {msg}")
        return {"checked": 0, "impacted": 0, "fronts_rotated": 0, "backs_rotated": 0, "message": msg}

    if log_cb:
        log_cb(
            f"🔎 Checking orientation across {total_to_check:,} card(s) "
            f"({len(inv_work):,} Inventory + {total_to_check - len(inv_work):,} Uncommitted Batch)..."
        )

    checked = 0
    impacted = 0
    fronts_rot_cnt = 0
    backs_rot_cnt = 0

    def _check_and_fix_pair(
        sku_s: str,
        set_n: str,
        sub_n: str,
        cnum_n: str,
        plr_n: str,
        old_psa: str,
        old_bgs: str,
        f_p: Optional[Path],
        b_p: Optional[Path],
        c_p: Optional[Path],
        target_type_str: str = "inventory",
        batch_name_str: str = "",
    ) -> Optional[dict]:
        nonlocal fronts_rot_cnt, backs_rot_cnt
        if f_p is None or not f_p.exists():
            return None

        with Image.open(f_p) as fim:
            f_img = fim.convert("RGB")
        has_back_file = b_p is not None and b_p.exists()
        if has_back_file:
            with Image.open(b_p) as bim:
                b_img = bim.convert("RGB")
        else:
            b_img = f_img

        # 1. Back 4-angle orientation check (strictly require decisive win over 0° before rotating)
        back_rot_ang = 0
        b_oriented = b_img
        if has_back_file:
            b_cand, ocr_b = extract_back_ocr_and_orient(b_img, preferred_angle=0, force_all_angles=True)
            cand_ang = int(ocr_b.get("back_rotation_angle", 0) or 0)
            sc0 = ocr_b.get("back_score_0")
            sc_best = float(ocr_b.get("back_best_score", 0.0) or 0.0)
            orig_land = b_img.width > b_img.height * 1.10
            cand_land = b_cand.width > b_cand.height * 1.10
            req_margin = 6.0 if (cand_land != orig_land) else 12.0
            if cand_ang != 0 and (sc0 is None or sc_best >= float(sc0) + req_margin):
                b_oriented = b_cand
                back_rot_ang = cand_ang

        # 2. Front orientation check using the card's existing known identity (excluding itself!)
        f_oriented, front_rot_ang, front_rsn = orient_front_card_image(
            front_img=f_img,
            back_rotation_angle=back_rot_ang,
            set_name=set_n,
            subset_name=sub_n,
            card_number=cnum_n,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            exclude_paths={str(f_p.resolve())},
        )

        if front_rot_ang == 0 and back_rot_ang == 0:
            return None

        if front_rot_ang != 0:
            fronts_rot_cnt += 1
        if back_rot_ang != 0:
            backs_rot_cnt += 1

        if dry_run:
            if log_cb:
                log_cb(
                    f"  [DRY-RUN] SKU {sku_s} — {set_n} #{cnum_n} {plr_n}: "
                    f"Front ↻{front_rot_ang}° ({front_rsn}) | Back ↻{back_rot_ang}°"
                )
            return {"dry_run": True}

        if front_rot_ang != 0:
            _save_card_image_preserving_format(f_oriented, f_p, jpeg_quality=94)
        if back_rot_ang != 0 and has_back_file:
            _save_card_image_preserving_format(b_oriented, b_p, jpeg_quality=94)

        f_box = detect_physical_card_box(f_oriented)
        b_box = detect_physical_card_box(b_oriented)

        target_c_p = c_p
        if target_c_p is None and f_p.name.upper().endswith(("_F.JPG", "_F.JPEG", "_F.PNG")):
            target_c_p = f_p.with_name(_derive_corners_filename(f_p.name))
        if target_c_p is not None and target_c_p.parent.exists():
            try:
                c_im = build_corners_inspection_sheet(f_oriented, b_oriented, front_box=f_box, back_box=b_box)
                c_im.save(target_c_p, format="JPEG", quality=92)
            except Exception:
                pass

        ov_rot, diag_rot = _load_card_sidecar_overrides(target_type_str, sku_s, batch_name=batch_name_str)
        grade_upd = estimate_card_pregrade(
            f_oriented, b_oriented, front_box=f_box, back_box=b_box,
            overrides=ov_rot, diagnostics_path=diag_rot,
            card_meta={"set_name": set_n, "subset": sub_n},
        )
        if log_cb:
            log_cb(
                f"  ↻ [FIXED] SKU {sku_s} — {set_n} #{cnum_n} {plr_n} [{sub_n}] | "
                f"Front ↻{front_rot_ang}° ({front_rsn}) | Back ↻{back_rot_ang}° | "
                f"New 8-Corners + Grade: PSA {old_psa or '?'}->{grade_upd.get('Est_PSA','?')} / "
                f"BGS {old_bgs or '?'}->{grade_upd.get('Est_BGS','?')}"
            )
        return grade_upd

    # Phase 1: Master Inventory (_My_Collection)
    orig_inv_snapshot = inv_df.copy() if (inv_work and not inv_df.empty) else pd.DataFrame()
    inv_impacted_indices: list[int] = []
    inv_grade_updates: dict[int, dict] = {}
    if inv_work and not inv_df.empty:
        for r_idx in inv_work:
            checked += 1
            row = inv_df.loc[r_idx].to_dict()
            sku_s = str(row.get("SKU") or "").strip()
            set_n = str(row.get("Set") or "").strip()
            sub_n = str(row.get("Subset") or "Base").strip() or "Base"
            cnum_n = str(row.get("Card Number") or "").strip().lstrip("#")
            plr_n = str(row.get("Player") or "").strip()
            f_p, b_p, c_p = _locate_inventory_card_images(row, sku_s)
            try:
                g_upd = _check_and_fix_pair(
                    sku_s, set_n, sub_n, cnum_n, plr_n,
                    str(row.get("Est_PSA") or ""), str(row.get("Est_BGS") or ""),
                    f_p, b_p, c_p,
                    target_type_str="inventory",
                )
                if g_upd is not None:
                    impacted += 1
                    if not dry_run:
                        inv_grade_updates[r_idx] = g_upd
                        inv_impacted_indices.append(r_idx)
            except Exception as e:
                if log_cb:
                    log_cb(f"  ⚠️ Error checking Inventory SKU {sku_s}: {e}")

            if progress_callback is not None and (checked % 5 == 0 or checked == total_to_check or r_idx in inv_impacted_indices[-1:]):
                progress_callback(checked, total_to_check, {
                    "SKU": sku_s, "Set": set_n, "Player": plr_n,
                    "impacted": impacted, "scope_label": "Master Inventory",
                })

        if inv_impacted_indices and not dry_run:
            for ri in inv_impacted_indices:
                _apply_csv_grade_and_cache_roi(inv_df, ri, inv_grade_updates[ri], is_inventory=True)
            inv_df = merge_inventory_updates_by_sku(
                inv_df.loc[inv_impacted_indices].copy(),
                baseline_df=orig_inv_snapshot,
            )

    # Phase 2: Uncommitted Batches
    for b_dir, man_p, bdf, b_rows in batch_jobs:
        b_impacted: list[int] = []
        for r_idx in b_rows:
            checked += 1
            row = bdf.loc[r_idx].to_dict()
            sku_s = str(row.get("SKU") or "").strip()
            set_n = str(row.get("Set") or "").strip()
            sub_n = str(row.get("Subset_Parallel") or "Base").strip() or "Base"
            cnum_n = str(row.get("Card_Number") or "").strip().lstrip("#")
            plr_n = str(row.get("Player") or "").strip()
            f_fn = str(row.get("Front_File") or "").strip()
            b_fn = str(row.get("Back_File") or "").strip()
            c_fn = str(row.get("Corners_File") or "").strip()
            f_p = (b_dir / f_fn) if f_fn else None
            b_p = (b_dir / b_fn) if b_fn else None
            c_p = (b_dir / c_fn) if c_fn else None
            try:
                g_upd = _check_and_fix_pair(
                    sku_s, set_n, sub_n, cnum_n, plr_n,
                    str(row.get("Est_PSA") or ""), str(row.get("Est_BGS") or ""),
                    f_p, b_p, c_p,
                    target_type_str="batch",
                    batch_name_str=b_dir.name,
                )
                if g_upd is not None:
                    impacted += 1
                    if not dry_run:
                        for gk, gv in g_upd.items():
                            if gk in bdf.columns:
                                bdf.at[r_idx, gk] = gv
                        b_impacted.append(r_idx)
            except Exception as e:
                if log_cb:
                    log_cb(f"  ⚠️ Error checking Batch '{b_dir.name}' SKU {sku_s}: {e}")

            if progress_callback is not None and (checked % 5 == 0 or checked == total_to_check or r_idx in b_impacted[-1:]):
                progress_callback(checked, total_to_check, {
                    "SKU": sku_s, "Set": set_n, "Player": plr_n,
                    "impacted": impacted, "scope_label": f"Batch: {b_dir.name}",
                })

        if b_impacted and not dry_run:
            sub_roi = recalculate_dataframe_multi_grader_roi(bdf.loc[b_impacted].copy())
            for col_c in sub_roi.columns:
                if col_c not in bdf.columns:
                    bdf[col_c] = ""
                bdf.loc[b_impacted, col_c] = sub_roi[col_c]
            tmp_m = man_p.with_suffix(".csv.tmp")
            bdf.to_csv(tmp_m, index=False, encoding="utf-8-sig")
            os.replace(str(tmp_m), str(man_p))

    summary = (
        f"Rotation Fixer Complete: Checked {checked:,} card(s) | "
        f"Fixed {impacted:,} impacted card(s) (Fronts rotated: {fronts_rot_cnt:,}, Backs rotated: {backs_rot_cnt:,}) | "
        f"Regenerated {impacted:,} 8-corner sheet(s) & re-graded (Zero identities modified)."
    )
    if log_cb:
        log_cb(f"✅ {summary}")
    return {
        "checked": checked,
        "impacted": impacted,
        "fronts_rotated": fronts_rot_cnt,
        "backs_rotated": backs_rot_cnt,
        "message": summary,
    }



def _decode_base64_payload(b64_str: str) -> bytes:
    import base64
    raw = str(b64_str or "").strip()
    if "," in raw and raw[:64].lower().startswith("data:"):
        raw = raw.split(",", 1)[1]
    return base64.b64decode(raw)


def _decode_uploaded_image_bytes(
    raw_bytes: bytes,
    filename: str = "",
    page_index: int = 0,
) -> Optional[Image.Image]:
    """
    Decodes uploaded image bytes (JPG, PNG, WEBP, BMP, TIFF) or renders a specific page
    of an uploaded PDF at scanner DPI into an upright EXIF-corrected RGB PIL Image.
    """
    from PIL import ImageOps

    if not raw_bytes:
        return None
    is_pdf = str(filename or "").strip().lower().endswith(".pdf") or raw_bytes[:5] == b"%PDF-"
    if is_pdf:
        doc = None
        try:
            doc = fitz.open(stream=raw_bytes, filetype="pdf")
            if len(doc) <= page_index:
                return None
            page = doc.load_page(page_index)
            dpi_val = int(RUNTIME_CONFIG.get("pdf_render_dpi", 600))
            max_pt = max(float(page.rect.width), float(page.rect.height))
            if max_pt > 450.0:
                dpi_val = min(dpi_val, 300)
            mat = fitz.Matrix(dpi_val / 72.0, dpi_val / 72.0)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            return Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        finally:
            if doc is not None:
                doc.close()

    with Image.open(io.BytesIO(raw_bytes)) as im:
        im_fixed = ImageOps.exif_transpose(im)
        return im_fixed.convert("RGB")


def replace_card_images_from_bytes(
    target_type: str,
    sku: str,
    batch_name: str = "",
    front_b64: str = "",
    front_filename: str = "",
    back_b64: str = "",
    back_filename: str = "",
    pdf_b64: str = "",
    pdf_filename: str = "",
    auto_orient: bool = True,
    regrade_too: bool = True,
) -> dict:
    """
    Replaces the Front and/or Back scan image of an existing card in either:
      - `target_type == "inventory"` (`D:\\Tabulas Set Library\\_My_Collection\\<Set>\\` + `Inventory.csv`)
      - `target_type == "batch"` (`D:\\Tabulas Set Library\\Unprocessed_Cards\\Batches\\<batch_name>\\` + `Batch_Inventory_Manifest.csv`)
    Accepts individual image files (JPG/PNG/WEBP/BMP/TIFF/1-page PDF) OR a single 2-page PDF
    (Page 1 = Front, Page 2 = Back). Preserves existing card identity & manual prices, optionally
    auto-orients the replacement scans, rebuilds the 8-Corner Sheet (`_C.jpg`), and refreshes Pre-Grades.
    """
    from Core.config import BATCHES_DIR
    from Core.database import load_inventory_df, save_inventory_df

    sku_s = str(sku or "").strip()
    if not sku_s:
        return {"success": False, "error": "SKU is required."}

    new_front_img: Optional[Image.Image] = None
    new_back_img: Optional[Image.Image] = None

    try:
        if pdf_b64:
            pdf_raw = _decode_base64_payload(pdf_b64)
            new_front_img = _decode_uploaded_image_bytes(pdf_raw, pdf_filename or "scan.pdf", page_index=0)
            new_back_img = _decode_uploaded_image_bytes(pdf_raw, pdf_filename or "scan.pdf", page_index=1)
        else:
            if front_b64:
                new_front_img = _decode_uploaded_image_bytes(_decode_base64_payload(front_b64), front_filename, page_index=0)
            if back_b64:
                new_back_img = _decode_uploaded_image_bytes(_decode_base64_payload(back_b64), back_filename, page_index=0)
    except Exception as e:
        return {"success": False, "error": f"Could not decode uploaded file: {e}"}

    if new_front_img is None and new_back_img is None:
        return {"success": False, "error": "Please select at least one valid Front image, Back image, or 2-page PDF."}

    is_inventory = str(target_type or "").strip().lower() == "inventory"

    if is_inventory:
        df = load_inventory_df()
        if df.empty:
            return {"success": False, "error": "Master Inventory.csv is empty."}
        df["SKU"] = df["SKU"].astype(str).str.strip()
        hits = df.index[df["SKU"] == sku_s].tolist()
        if not hits:
            return {"success": False, "error": f"SKU {sku_s} not found in Master Inventory."}
        r_idx = hits[0]
        row_d = df.loc[r_idx].to_dict()
        set_n = str(row_d.get("Set") or "").strip() or "Unknown Set"
        sub_n = str(row_d.get("Subset") or "Base").strip() or "Base"
        cnum_n = str(row_d.get("Card Number") or "0").strip().lstrip("#")
        plr_n = str(row_d.get("Player") or "Unknown Player").strip()

        f_p, b_p, c_p = _locate_inventory_card_images(row_d, sku_s)
        set_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(set_n)
        set_dir.mkdir(parents=True, exist_ok=True)
        canon_f, canon_b, canon_c = build_card_image_filenames(set_n, sub_n, cnum_n, plr_n, sku_s)
        f_p = f_p or (set_dir / (str(row_d.get("Front_File") or "").strip() or canon_f))
        b_p = b_p or (set_dir / (str(row_d.get("Back_File") or "").strip() or canon_b))
        c_p = c_p or (set_dir / (str(row_d.get("Corners_File") or "").strip() or canon_c))
        target_dir = f_p.parent
        target_dir.mkdir(parents=True, exist_ok=True)
    else:
        b_name = str(batch_name or "").strip()
        batch_dir = BATCHES_DIR / b_name
        man_p = batch_dir / "Batch_Inventory_Manifest.csv"
        if not b_name or not man_p.exists():
            return {"success": False, "error": f"Batch manifest not found: {b_name}"}
        df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
        df["SKU"] = df["SKU"].astype(str).str.strip()
        hits = df.index[df["SKU"] == sku_s].tolist()
        if not hits:
            return {"success": False, "error": f"SKU {sku_s} not found in batch '{b_name}'."}
        r_idx = hits[0]
        row_d = df.loc[r_idx].to_dict()
        set_n = str(row_d.get("Set") or "").strip() or "Unknown Set"
        sub_n = str(row_d.get("Subset_Parallel") or "Base").strip() or "Base"
        cnum_n = str(row_d.get("Card_Number") or "0").strip().lstrip("#")
        plr_n = str(row_d.get("Player") or "Unknown Player").strip()

        canon_f, canon_b, canon_c = build_card_image_filenames(set_n, sub_n, cnum_n, plr_n, sku_s)
        f_p = batch_dir / (str(row_d.get("Front_File") or "").strip() or canon_f)
        b_p = batch_dir / (str(row_d.get("Back_File") or "").strip() or canon_b)
        c_p = batch_dir / (str(row_d.get("Corners_File") or "").strip() or canon_c)
        target_dir = batch_dir

    old_psa = str(row_d.get("Est_PSA") or "")
    old_bgs = str(row_d.get("Est_BGS") or "")
    front_rot_ang = 0
    back_rot_ang = 0

    # Auto-orient newly uploaded image(s) if enabled
    if auto_orient:
        if new_back_img is not None:
            b_cand, ocr_b = extract_back_ocr_and_orient(new_back_img, preferred_angle=0, force_all_angles=True)
            cand_ang = int(ocr_b.get("back_rotation_angle", 0) or 0)
            sc0 = ocr_b.get("back_score_0")
            sc_best = float(ocr_b.get("back_best_score", 0.0) or 0.0)
            orig_land = new_back_img.width > new_back_img.height * 1.10
            cand_land = b_cand.width > b_cand.height * 1.10
            req_margin = 6.0 if (cand_land != orig_land) else 12.0
            if cand_ang != 0 and (sc0 is None or sc_best >= float(sc0) + req_margin):
                new_back_img = b_cand
                back_rot_ang = cand_ang

        if new_front_img is not None:
            template_catalog, reviewed_by_card, _ = index_set_templates_and_reviewed_cards(
                REFERENCE_TEMPLATES_DIR,
                REVIEWED_CARDS_DIR,
                locked_set=set_n or None,
                lazy_vectors=True,
            )
            excl = {str(f_p.resolve())} if f_p.exists() else set()
            new_front_img, front_rot_ang, _ = orient_front_card_image(
                front_img=new_front_img,
                back_rotation_angle=back_rot_ang,
                set_name=set_n,
                subset_name=sub_n,
                card_number=cnum_n,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                exclude_paths=excl,
            )

    # Persist replacement image(s) in-place (preserving lossless PNG when target is .png)
    replaced_sides: list[str] = []
    if new_front_img is not None:
        _save_card_image_preserving_format(new_front_img, f_p, jpeg_quality=94)
        df.at[r_idx, "Front_File"] = f_p.name
        replaced_sides.append("Front")
    if new_back_img is not None:
        _save_card_image_preserving_format(new_back_img, b_p, jpeg_quality=94)
        df.at[r_idx, "Back_File"] = b_p.name
        replaced_sides.append("Back")

    # Resolve final Front & Back PIL images (using existing disk scan for any unreplaced side)
    final_f = new_front_img
    if final_f is None and f_p.exists():
        with Image.open(f_p) as fim:
            final_f = fim.convert("RGB")
    final_b = new_back_img
    if final_b is None and b_p.exists():
        with Image.open(b_p) as bim:
            final_b = bim.convert("RGB")
    if final_f is None:
        final_f = final_b
    if final_b is None:
        final_b = final_f

    # Rebuild 8-Corner Inspection Sheet & Re-Grade (preserving identity & manual prices)
    if regrade_too and final_f is not None and final_b is not None:
        f_box = detect_physical_card_box(final_f)
        b_box = detect_physical_card_box(final_b)
        try:
            c_im = build_corners_inspection_sheet(final_f, final_b, front_box=f_box, back_box=b_box)
            c_im.save(c_p, format="JPEG", quality=92)
            df.at[r_idx, "Corners_File"] = c_p.name
        except Exception:
            pass

        ov_rep, diag_rep = _load_card_sidecar_overrides(
            "inventory" if is_inventory else "batch",
            sku,
            batch_name=batch_name,
        )
        g_res = estimate_card_pregrade(
            final_f, final_b, front_box=f_box, back_box=b_box,
            overrides=ov_rep, diagnostics_path=diag_rep,
            card_meta={
                "set_name": str(df.at[r_idx, "Set"] if "Set" in df.columns else ""),
                "subset": str(df.at[r_idx, "Subset"] if "Subset" in df.columns else ""),
            },
        )
        _apply_csv_grade_and_cache_roi(df, r_idx, g_res, is_inventory=is_inventory)

    if is_inventory:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == sku_s].iloc[0].to_dict()
        return {
            "success": True,
            "sku": sku_s,
            "replacedSides": replaced_sides,
            "frontRotated": front_rot_ang,
            "backRotated": back_rot_ang,
            "oldPSA": old_psa,
            "newPSA": str(updated_card.get("Est_PSA") or ""),
            "oldBGS": old_bgs,
            "newBGS": str(updated_card.get("Est_BGS") or ""),
            "card": updated_card,
            "rows": saved_df.to_dict(orient="records"),
        }
    else:
        tmp_m = man_p.with_suffix(".csv.tmp")
        df.to_csv(tmp_m, index=False, encoding="utf-8-sig")
        os.replace(str(tmp_m), str(man_p))
        updated_card = df.loc[r_idx].to_dict()
        return {
            "success": True,
            "sku": sku_s,
            "replacedSides": replaced_sides,
            "frontRotated": front_rot_ang,
            "backRotated": back_rot_ang,
            "oldPSA": old_psa,
            "newPSA": str(updated_card.get("Est_PSA") or ""),
            "oldBGS": old_bgs,
            "newBGS": str(updated_card.get("Est_BGS") or ""),
            "card": updated_card,
            "cards": df.to_dict(orient="records"),
        }
