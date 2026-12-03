"""High-quality lossless/near-lossless micro-rotation helper for card scans.

Provides:
  - `micro_rotate_card_image(img, angle_deg, recrop=True)` for positive-CW rotation
    matching CSS `transform: rotate(+deg)` with perimeter-sampled background fill
    (zero black corner triangles) and non-clipping recrop.
  - `save_card_image_atomic(img, target_path, jpeg_quality=96)` preserving lossless
    `.png` and high-quality `.jpg` (`quality=96, subsampling=0`) via `atomic_write_bytes`.
  - `apply_grading_micro_rotation(...)` for `POST /api/grading/micro-rotate-image`
    supporting both batch and inventory cards.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
from PIL import Image

import Core.config as _cfg

MAX_MICRO_ROTATE_DEG = 15.0
RAW_ORIGINALS_DIRNAME = "_Raw_Originals"


def _norm_abs_path(p: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _try_relative_to(path: Path | str, root: Path | str) -> Optional[Path]:
    """Windows-safe, case-insensitive relative path helper. Returns None if outside `root`."""
    try:
        abs_p = os.path.abspath(str(path))
        abs_r = os.path.abspath(str(root))
        common = os.path.commonpath([os.path.normcase(abs_p), os.path.normcase(abs_r)])
        if common != os.path.normcase(abs_r):
            return None
        rel_str = os.path.relpath(abs_p, abs_r)
        if not rel_str or rel_str == "." or rel_str.startswith(".."):
            return None
        return Path(rel_str)
    except Exception:
        return None


def _atomic_copy_file_verified(src: Path, dst: Path) -> Path:
    """Cross-drive-safe atomic copy: copies `src` into a temp file in `dst.parent`,
    verifies exact byte size, and atomically replaces `dst`.
    """
    src_p = Path(src)
    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = dst_p.with_name(f".{dst_p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        shutil.copy2(str(src_p), str(tmp_p))
        src_size = src_p.stat().st_size
        tmp_size = tmp_p.stat().st_size
        if tmp_size != src_size:
            raise IOError(f"Size mismatch copying {src_p} ({src_size}B) -> {tmp_p} ({tmp_size}B)")
        os.replace(str(tmp_p), str(dst_p))
        return dst_p
    except Exception:
        try:
            if tmp_p.exists():
                tmp_p.unlink()
        except Exception:
            pass
        raise


def _prune_empty_dirs_upward(start_dir: Path, stop_at: Optional[Path] = None) -> int:
    """Removes empty directories upward from `start_dir`, stopping before `stop_at`."""
    removed = 0
    stop_norm = _norm_abs_path(stop_at) if stop_at is not None else None
    cur = Path(start_dir)
    while True:
        cur_norm = _norm_abs_path(cur)
        if stop_norm is not None and cur_norm == stop_norm:
            break
        if cur == cur.parent:
            break
        try:
            if not cur.is_dir():
                break
            if any(cur.iterdir()):
                break
            cur.rmdir()
            removed += 1
        except Exception:
            break
        cur = cur.parent
    return removed


def get_legacy_local_raw_original_path(image_path: Path | str) -> Path:
    """Returns the legacy sibling `<parent>/_Raw_Originals/<filename>` backup path."""
    p = Path(image_path)
    return p.parent / RAW_ORIGINALS_DIRNAME / p.name


def get_raw_original_path(
    image_path: Path | str,
    archive_root: Optional[Path | str] = None,
) -> Path:
    """Returns the canonical Archive `_Raw_Originals` backup path for a card image,
    mirroring paths from both `TABULAS_SET_LIBRARY_DIR` (`SetLibrary/...`) and
    `CARDS_BASE_DIR` (`Base/...`), or `_external/<parent>_<sha1_8>/` for external folders.
    """
    arc_root = Path(archive_root) if archive_root is not None else _cfg.get_raw_originals_archive_root()
    p = Path(image_path)

    rel_sl = _try_relative_to(p, _cfg.get_live_set_library_root())
    if rel_sl is not None:
        return arc_root / "SetLibrary" / rel_sl

    rel_base = _try_relative_to(p, _cfg.get_live_base_dir())
    if rel_base is not None:
        return arc_root / "Base" / rel_base

    abs_parent = str(Path(os.path.abspath(str(p))).parent).replace("\\", "/").lower()
    sha1_8 = hashlib.sha1(abs_parent.encode("utf-8")).hexdigest()[:8]
    parent_label = _cfg.sanitize_filename_part(p.parent.name or "root")
    return arc_root / "_external" / f"{parent_label}_{sha1_8}" / p.name


def resolve_existing_raw_original_path(
    image_path: Optional[Path | str],
    archive_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Resolves an existing raw original backup, checking Archive first and falling
    back to legacy sibling `<parent>/_Raw_Originals/<filename>` if present.
    """
    if image_path is None:
        return None
    s = str(image_path).strip()
    if not s:
        return None
    try:
        arc_p = get_raw_original_path(s, archive_root=archive_root)
        if arc_p.is_file():
            return arc_p
        leg_p = get_legacy_local_raw_original_path(s)
        if leg_p.is_file():
            return leg_p
    except Exception:
        return None
    return None


def has_raw_original_backup(image_path: Optional[Path | str]) -> bool:
    """Returns True if an untouched raw-original backup exists for `image_path`."""
    return resolve_existing_raw_original_path(image_path) is not None


def ensure_raw_original_backup(
    image_path: Path | str,
    force_overwrite: bool = False,
) -> Path:
    """Stores the untouched full-frame scan into `TABULAS_ARCHIVE_DIR/_Raw_Originals/...`.
    When `force_overwrite=False`, never overwrites an existing Archive backup and prefers
    an existing legacy local `_Raw_Originals` file over the working image.
    When `force_overwrite=True`, overwrites the Archive copy and removes any stale legacy local copy.
    """
    src = Path(image_path)
    arc_p = get_raw_original_path(src)
    leg_p = get_legacy_local_raw_original_path(src)

    if not force_overwrite:
        if arc_p.is_file():
            return arc_p
        copy_src = leg_p if leg_p.is_file() else src
        if copy_src.is_file():
            _atomic_copy_file_verified(copy_src, arc_p)
        return arc_p

    if src.is_file():
        _atomic_copy_file_verified(src, arc_p)
    if leg_p.is_file() and _norm_abs_path(leg_p) != _norm_abs_path(arc_p):
        try:
            leg_p.unlink()
            _prune_empty_dirs_upward(leg_p.parent, stop_at=src.parent)
        except Exception:
            pass
    return arc_p


def revert_card_image_to_original(image_path: Path | str) -> dict:
    """Atomically restores a working card image from `_Raw_Originals` (Archive or legacy)
    while keeping the raw backup intact for future reverts.
    """
    dst = Path(image_path)
    raw_p = resolve_existing_raw_original_path(dst)
    if raw_p is None or not raw_p.is_file():
        expected_p = get_raw_original_path(dst)
        return {
            "success": False,
            "reverted": False,
            "error": f"No raw original backup found at {expected_p}",
            "path": str(dst),
            "raw_path": str(expected_p),
            "has_raw_original": False,
        }
    _atomic_copy_file_verified(raw_p, dst)
    w, h = 0, 0
    try:
        with Image.open(dst) as im:
            w, h = int(im.width), int(im.height)
    except Exception:
        pass
    return {
        "success": True,
        "reverted": True,
        "path": str(dst),
        "raw_path": str(raw_p),
        "has_raw_original": True,
        "width": w,
        "height": h,
    }


def relocate_raw_original_backup(
    old_image_path: Path | str,
    new_image_path: Path | str,
    remove_source: bool = True,
) -> Optional[Path]:
    """Moves or copies a card's raw original backup from `old_image_path` to `new_image_path`
    under `TABULAS_ARCHIVE_DIR/_Raw_Originals/`, verifying size before removing the source
    and pruning empty `_Raw_Originals` directories.
    """
    src_raw = resolve_existing_raw_original_path(old_image_path)
    if src_raw is None or not src_raw.is_file():
        return None
    dst_raw = get_raw_original_path(new_image_path)
    if _norm_abs_path(src_raw) == _norm_abs_path(dst_raw):
        return dst_raw

    _atomic_copy_file_verified(src_raw, dst_raw)
    if remove_source:
        try:
            if dst_raw.is_file() and dst_raw.stat().st_size == src_raw.stat().st_size:
                src_raw.unlink()
                arc_root = _cfg.get_raw_originals_archive_root()
                if _try_relative_to(src_raw, arc_root) is not None:
                    _prune_empty_dirs_upward(src_raw.parent, stop_at=arc_root)
                elif src_raw.parent.name == RAW_ORIGINALS_DIRNAME:
                    _prune_empty_dirs_upward(src_raw.parent, stop_at=Path(old_image_path).parent)
                # Also clean up duplicate legacy local backup if src_raw came from Archive
                leg_old = get_legacy_local_raw_original_path(old_image_path)
                if leg_old.is_file() and _norm_abs_path(leg_old) != _norm_abs_path(dst_raw):
                    if leg_old.stat().st_size == dst_raw.stat().st_size:
                        leg_old.unlink()
                        _prune_empty_dirs_upward(leg_old.parent, stop_at=Path(old_image_path).parent)
        except Exception:
            pass
    return dst_raw


def prune_empty_raw_originals_for_dir(working_dir: Path | str) -> int:
    """Prunes empty mirrored `_Raw_Originals` folders in Archive (and any empty local
    `<working_dir>/_Raw_Originals`) after batch commit or rename.
    """
    removed = 0
    try:
        wd = Path(working_dir)
        arc_root = _cfg.get_raw_originals_archive_root()
        mirrored_dir = get_raw_original_path(wd / "__placeholder__").parent
        if _try_relative_to(mirrored_dir, arc_root) is not None:
            removed += _prune_empty_dirs_upward(mirrored_dir, stop_at=arc_root)
        leg_dir = wd / RAW_ORIGINALS_DIRNAME
        if leg_dir.is_dir():
            removed += _prune_empty_dirs_upward(leg_dir, stop_at=wd)
    except Exception:
        pass
    return removed


def _format_bytes_mb(num_bytes: int) -> float:
    return round(float(max(0, num_bytes)) / (1024.0 * 1024.0), 3)


def migrate_legacy_raw_originals_to_archive(
    search_roots: Optional[list[Path | str]] = None,
    archive_root: Optional[Path | str] = None,
    dry_run: bool = True,
) -> dict:
    """Scans `TABULAS_SET_LIBRARY_DIR` and `CARDS_BASE_DIR` (or `search_roots`) for legacy
    `<parent>/_Raw_Originals/<filename>` directories and safely migrates all files into
    `TABULAS_ARCHIVE_DIR/_Raw_Originals` with size verification, deduplication, and
    conflict protection.
    """
    arc_root = Path(archive_root) if archive_root is not None else _cfg.get_raw_originals_archive_root()
    arc_norm = _norm_abs_path(arc_root)

    if search_roots is None:
        raw_candidates: list[Path] = [_cfg.get_live_set_library_root(), _cfg.get_live_base_dir()]
    else:
        raw_candidates = [Path(r) for r in search_roots if r is not None and str(r).strip()]

    # Filter existing directories outside archive_root and deduplicate nested/identical roots
    unique_candidates: list[Path] = []
    seen_root_norms: set[str] = set()
    for cand in raw_candidates:
        if not cand.exists() or not cand.is_dir():
            continue
        cn = _norm_abs_path(cand)
        if cn in seen_root_norms:
            continue
        if cn == arc_norm or _try_relative_to(cand, arc_root) is not None:
            continue
        seen_root_norms.add(cn)
        unique_candidates.append(cand)

    unique_candidates.sort(key=lambda p: len(os.path.abspath(str(p))))
    deduped_roots: list[Path] = []
    for cand in unique_candidates:
        if any(_try_relative_to(cand, existing) is not None for existing in deduped_roots):
            continue
        deduped_roots.append(cand)

    roots_scanned = [str(r) for r in deduped_roots]
    folders_found = 0
    files_to_move = 0
    files_already_in_archive = 0
    files_moved = 0
    files_deduplicated = 0
    files_skipped_conflict = 0
    folders_removed = 0
    total_bytes = 0
    bytes_freed = 0
    sample_mappings: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_raw_dirs: set[str] = set()
    seen_files: set[str] = set()

    skip_dir_names = {".git", ".venv", "node_modules", "__pycache__"}

    for root in deduped_roots:
        for cur_root, dirnames, _ in os.walk(str(root), topdown=True):
            cur_path = Path(cur_root)
            # Prune archive_root and VCS/env dirs from traversal
            kept_dirs: list[str] = []
            raw_dirs_here: list[Path] = []
            for dname in dirnames:
                d_path = cur_path / dname
                d_norm = _norm_abs_path(d_path)
                if d_norm == arc_norm or _try_relative_to(d_path, arc_root) is not None:
                    continue
                if dname in skip_dir_names:
                    continue
                if dname == RAW_ORIGINALS_DIRNAME:
                    raw_dirs_here.append(d_path)
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for raw_dir in raw_dirs_here:
                raw_dir_norm = _norm_abs_path(raw_dir)
                if raw_dir_norm in seen_raw_dirs:
                    continue
                seen_raw_dirs.add(raw_dir_norm)
                folders_found += 1

                try:
                    entries = sorted(raw_dir.iterdir(), key=lambda x: x.name.lower())
                except Exception as exc:
                    errors.append(f"Failed listing {raw_dir}: {exc}")
                    continue

                for src_file in entries:
                    if not src_file.is_file():
                        continue
                    src_norm = _norm_abs_path(src_file)
                    if src_norm in seen_files:
                        continue
                    seen_files.add(src_norm)

                    working_img = raw_dir.parent / src_file.name
                    target = get_raw_original_path(working_img, archive_root=arc_root)
                    if _norm_abs_path(target) == src_norm:
                        continue

                    try:
                        src_size = int(src_file.stat().st_size)
                    except Exception as exc:
                        errors.append(f"Stat failed for {src_file}: {exc}")
                        continue

                    target_exists = target.is_file()
                    target_size = int(target.stat().st_size) if target_exists else -1

                    if dry_run:
                        if not target_exists:
                            files_to_move += 1
                            total_bytes += src_size
                            status = "move"
                        elif target_size == src_size:
                            files_already_in_archive += 1
                            total_bytes += src_size
                            status = "deduplicate"
                        else:
                            files_skipped_conflict += 1
                            status = "conflict"
                        if len(sample_mappings) < 25:
                            sample_mappings.append({
                                "source": str(src_file),
                                "target": str(target),
                                "bytes": src_size,
                                "status": status,
                            })
                    else:
                        try:
                            if not target_exists:
                                _atomic_copy_file_verified(src_file, target)
                                if not target.is_file() or target.stat().st_size != src_size:
                                    raise IOError(f"Post-copy verification failed for {target}")
                                src_file.unlink()
                                files_moved += 1
                                bytes_freed += src_size
                            elif target_size == src_size:
                                src_file.unlink()
                                files_deduplicated += 1
                                bytes_freed += src_size
                            else:
                                files_skipped_conflict += 1
                        except Exception as exc:
                            errors.append(f"Migration failed for {src_file} -> {target}: {exc}")

                if not dry_run:
                    try:
                        if raw_dir.is_dir() and not any(raw_dir.iterdir()):
                            raw_dir.rmdir()
                            folders_removed += 1
                    except Exception as exc:
                        errors.append(f"Failed removing empty folder {raw_dir}: {exc}")

    if dry_run:
        return {
            "success": len(errors) == 0,
            "dry_run": True,
            "roots_scanned": roots_scanned,
            "folders_found": folders_found,
            "files_to_move": files_to_move,
            "files_already_in_archive": files_already_in_archive,
            "files_skipped_conflict": files_skipped_conflict,
            "total_bytes": total_bytes,
            "total_mb": _format_bytes_mb(total_bytes),
            "archive_root": str(arc_root),
            "sample_mappings": sample_mappings,
            "errors": errors,
        }

    return {
        "success": len(errors) == 0,
        "dry_run": False,
        "roots_scanned": roots_scanned,
        "folders_found": folders_found,
        "files_moved": files_moved,
        "files_deduplicated": files_deduplicated,
        "files_skipped_conflict": files_skipped_conflict,
        "folders_removed": folders_removed,
        "bytes_freed": bytes_freed,
        "mb_freed": _format_bytes_mb(bytes_freed),
        "archive_root": str(arc_root),
        "errors": errors,
    }


_LOGGER = logging.getLogger(__name__)


def _validate_uniform_crop_box(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    iw: int,
    ih: int,
    size_class: str,
) -> tuple[bool, str]:
    """Validates candidate card box bounds and aspect ratio sanity for uniform cropping."""
    cw = x2 - x1
    ch = y2 - y1
    min_dim = max(16, int(round(min(iw, ih) * 0.12)))
    if cw < min_dim or ch < min_dim:
        return False, f"box_too_small({cw}x{ch} < {min_dim}px)"
    area_frac = (cw * ch) / float(max(1, iw * ih))
    if area_frac < 0.03:
        return False, f"box_area_too_small({area_frac:.4f})"
    short_side = float(min(cw, ch))
    long_side = float(max(cw, ch))
    ar = short_side / max(1.0, long_side)
    # Valid orientation-normalized aspect ratio ranges (short / long) per card format
    if size_class == "mini":
        lo_ar, hi_ar = 0.36, 0.80
    elif size_class == "oversized":
        lo_ar, hi_ar = 0.48, 0.92
    elif size_class == "standard":
        lo_ar, hi_ar = 0.48, 0.90
    else:
        lo_ar, hi_ar = 0.36, 0.92
    if not (lo_ar <= ar <= hi_ar):
        return False, f"box_aspect_out_of_range({ar:.3f} not in [{lo_ar:.2f},{hi_ar:.2f}] for {size_class})"
    return True, "ok"


def apply_uniform_card_crop(
    img: Image.Image,
    card_size: str = "standard",
    outer_card_rect: Optional[list[float]] = None,
    margin_ratio: float = 0.055,
) -> tuple[Image.Image, dict]:
    """Crops a card scan uniformly per card size (`Standard 2.5"x3.5"`, `Mini 1.5"x2.625"`,
    `Oversized 5"x7"`, orientation-aware) to the physical card box plus a clean breathable
    margin (`margin_ratio=0.055`, i.e. 5.5%) on all 4 sides without clipping corners/edges.
    """
    from Core.card_geometry import detect_card_size_class

    rgb_img = img.convert("RGB") if img.mode != "RGB" else img.copy()
    iw, ih = max(1, int(rgb_img.width)), max(1, int(rgb_img.height))
    arr = np.asarray(rgb_img, dtype=np.uint8)
    bg_rgb, _ = _sample_perimeter_background_rgb(arr)

    req_size = str(card_size or "standard").strip().lower()
    if req_size not in ("standard", "mini", "oversized", "auto"):
        req_size = "standard"

    fallback_used = False
    fallback_reason = ""
    box_source = "outer_card_rect"
    x1 = y1 = 0
    x2, y2 = iw, ih
    box_valid = False

    clean_outer = _clean_norm_rect(outer_card_rect)
    if clean_outer is not None:
        ox, oy, ow, oh = clean_outer
        cand_x1 = max(0, min(iw - 1, int(round(ox * iw))))
        cand_y1 = max(0, min(ih - 1, int(round(oy * ih))))
        cand_x2 = max(cand_x1 + 1, min(iw, int(round((ox + ow) * iw))))
        cand_y2 = max(cand_y1 + 1, min(ih, int(round((oy + oh) * ih))))
        ok_box, reason_box = _validate_uniform_crop_box(cand_x1, cand_y1, cand_x2, cand_y2, iw, ih, req_size)
        if ok_box:
            x1, y1, x2, y2 = cand_x1, cand_y1, cand_x2, cand_y2
            box_valid = True
        else:
            fallback_used = True
            fallback_reason = f"invalid_outer_card_rect:{reason_box}"
            _LOGGER.warning(
                "apply_uniform_card_crop: rejecting outer_card_rect=%s (%s); falling back to live box detection",
                outer_card_rect,
                reason_box,
            )
    elif outer_card_rect is not None:
        fallback_used = True
        fallback_reason = "malformed_outer_card_rect"
        _LOGGER.warning(
            "apply_uniform_card_crop: malformed outer_card_rect=%r; falling back to live box detection",
            outer_card_rect,
        )

    if not box_valid:
        box_source = "detect_physical_card_box"
        try:
            from Core.vision_grader import detect_physical_card_box

            exp_fmt = req_size if req_size in ("standard", "mini", "oversized") else None
            bx1, by1, bx2, by2 = detect_physical_card_box(rgb_img, expected_format=exp_fmt)
            cand_x1 = max(0, min(iw - 1, int(bx1)))
            cand_y1 = max(0, min(ih - 1, int(by1)))
            cand_x2 = max(cand_x1 + 1, min(iw, int(bx2)))
            cand_y2 = max(cand_y1 + 1, min(ih, int(by2)))
            ok_det, reason_det = _validate_uniform_crop_box(cand_x1, cand_y1, cand_x2, cand_y2, iw, ih, req_size)
            if ok_det:
                x1, y1, x2, y2 = cand_x1, cand_y1, cand_x2, cand_y2
                box_valid = True
            else:
                fallback_used = True
                fallback_reason = (f"{fallback_reason}; " if fallback_reason else "") + f"invalid_detected_box:{reason_det}"
                _LOGGER.warning(
                    "apply_uniform_card_crop: detected box %s failed sanity (%s); preserving full image bounds",
                    (cand_x1, cand_y1, cand_x2, cand_y2),
                    reason_det,
                )
        except Exception as exc:
            fallback_used = True
            fallback_reason = (f"{fallback_reason}; " if fallback_reason else "") + f"detect_error:{exc}"
            _LOGGER.warning("apply_uniform_card_crop: detect_physical_card_box failed (%s); preserving full image bounds", exc)

    if not box_valid:
        box_source = "full_image_fallback"
        x1, y1, x2, y2 = 0, 0, iw, ih

    # Final defensive clamp to image bounds
    x1 = max(0, min(iw - 1, int(x1)))
    y1 = max(0, min(ih - 1, int(y1)))
    x2 = max(x1 + 1, min(iw, int(x2)))
    y2 = max(y1 + 1, min(ih, int(y2)))

    cw = max(1, x2 - x1)
    ch = max(1, y2 - y1)
    is_landscape = cw > ch

    if req_size == "auto":
        sz_info = detect_card_size_class(rgb_img, front_box=(x1, y1, x2, y2))
        eff_size = str(sz_info.get("effective_card_size") or "standard")
    else:
        eff_size = req_size

    m = float(np.clip(float(margin_ratio), 0.0, 0.25))
    pad_x = max(2, int(round(cw * m))) if m > 0.0 else 0
    pad_y = max(2, int(round(ch * m))) if m > 0.0 else 0

    tx1 = x1 - pad_x
    tx2 = x2 + pad_x
    ty1 = y1 - pad_y
    ty2 = y2 + pad_y
    out_w = max(1, tx2 - tx1)
    out_h = max(1, ty2 - ty1)

    padded = bool(tx1 < 0 or ty1 < 0 or tx2 > iw or ty2 > ih)
    if not padded:
        out_img = rgb_img.crop((tx1, ty1, tx2, ty2))
    else:
        canvas = np.empty((out_h, out_w, 3), dtype=np.uint8)
        canvas[:, :, 0] = bg_rgb[0]
        canvas[:, :, 1] = bg_rgb[1]
        canvas[:, :, 2] = bg_rgb[2]
        sx1 = max(0, tx1)
        sy1 = max(0, ty1)
        sx2 = min(iw, tx2)
        sy2 = min(ih, ty2)
        dx1 = sx1 - tx1
        dy1 = sy1 - ty1
        dx2 = dx1 + (sx2 - sx1)
        dy2 = dy1 + (sy2 - sy1)
        if sx2 > sx1 and sy2 > sy1:
            canvas[dy1:dy2, dx1:dx2] = arr[sy1:sy2, sx1:sx2]
        out_img = Image.fromarray(canvas, mode="RGB")

    new_outer = [
        round((x1 - tx1) / float(out_w), 4),
        round((y1 - ty1) / float(out_h), 4),
        round(cw / float(out_w), 4),
        round(ch / float(out_h), 4),
    ]
    return out_img, {
        "card_size": eff_size,
        "orientation": "landscape" if is_landscape else "portrait",
        "margin_ratio": round(m, 4),
        "card_box_px": [int(x1), int(y1), int(x2), int(y2)],
        "crop_box_px": [int(tx1), int(ty1), int(tx2), int(ty2)],
        "orig_size": [int(iw), int(ih)],
        "output_size": [int(out_w), int(out_h)],
        "outer_card_rect": new_outer,
        "padded": padded,
        "source": box_source,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
    }


def extract_tight_card_crop(
    img: Image.Image,
    outer_card_rect: Optional[list[float]] = None,
    card_box_px: Optional[tuple[int, int, int, int] | list[int]] = None,
    card_size: str = "auto",
) -> Image.Image:
    """Extracts a tight edge-to-edge card crop (0% margin, strictly inside `outer_card_rect`
    or `card_box_px`) for visual embedding / DINOv2 / Tier 2 & Tier 4 matching.

    Never mutates `img` or disk files and never adds breathable display margin.
    """
    rgb_img = img.convert("RGB") if img.mode != "RGB" else img
    iw, ih = max(1, int(rgb_img.width)), max(1, int(rgb_img.height))

    clean_outer = _clean_norm_rect(outer_card_rect)
    if clean_outer is not None:
        ox, oy, ow, oh = clean_outer
        x1 = max(0, min(iw - 1, int(round(ox * iw))))
        y1 = max(0, min(ih - 1, int(round(oy * ih))))
        x2 = max(x1 + 1, min(iw, int(round((ox + ow) * iw))))
        y2 = max(y1 + 1, min(ih, int(round((oy + oh) * ih))))
        if (x2 - x1) >= 20 and (y2 - y1) >= 20:
            return rgb_img.crop((x1, y1, x2, y2))

    if isinstance(card_box_px, (tuple, list)) and len(card_box_px) == 4:
        try:
            x1 = max(0, min(iw - 1, int(round(float(card_box_px[0])))))
            y1 = max(0, min(ih - 1, int(round(float(card_box_px[1])))))
            x2 = max(x1 + 1, min(iw, int(round(float(card_box_px[2])))))
            y2 = max(y1 + 1, min(ih, int(round(float(card_box_px[3])))))
            if (x2 - x1) >= 20 and (y2 - y1) >= 20:
                return rgb_img.crop((x1, y1, x2, y2))
        except Exception:
            pass

    req_size = str(card_size or "auto").strip().lower()
    exp_fmt = req_size if req_size in ("standard", "mini", "oversized") else None
    try:
        from Core.vision_grader import detect_physical_card_box

        bx1, by1, bx2, by2 = detect_physical_card_box(rgb_img, expected_format=exp_fmt)
        x1 = max(0, min(iw - 1, int(bx1)))
        y1 = max(0, min(ih - 1, int(by1)))
        x2 = max(x1 + 1, min(iw, int(bx2)))
        y2 = max(y1 + 1, min(ih, int(by2)))
        if (x2 - x1) >= 20 and (y2 - y1) >= 20:
            return rgb_img.crop((x1, y1, x2, y2))
    except Exception:
        pass

    return rgb_img.copy()


def _sample_perimeter_background_rgb(arr: np.ndarray) -> tuple[tuple[int, int, int], float]:
    """Robustly estimates scanner-bed background RGB and dispersion from outer border strips."""
    if arr is None or arr.ndim != 3 or arr.shape[2] < 3:
        return (240, 240, 240), 0.0
    h, w = int(arr.shape[0]), int(arr.shape[1])
    if h < 4 or w < 4:
        med = np.median(arr.reshape(-1, 3), axis=0)
        return (int(round(med[0])), int(round(med[1])), int(round(med[2]))), 0.0

    t = max(2, min(16, int(round(min(h, w) * 0.015))))
    t = min(t, max(1, min(h, w) // 4))

    strips = [
        arr[:t, :, :3].reshape(-1, 3),
        arr[h - t :, :, :3].reshape(-1, 3),
    ]
    if h > 2 * t:
        strips.append(arr[t : h - t, :t, :3].reshape(-1, 3))
        strips.append(arr[t : h - t, w - t :, :3].reshape(-1, 3))

    border_px = np.concatenate(strips, axis=0)
    if border_px.size == 0:
        return (240, 240, 240), 0.0

    med = np.median(border_px, axis=0)
    bg_rgb = (
        int(np.clip(round(float(med[0])), 0, 255)),
        int(np.clip(round(float(med[1])), 0, 255)),
        int(np.clip(round(float(med[2])), 0, 255)),
    )
    diffs = np.max(np.abs(border_px.astype(np.float32) - med.astype(np.float32)), axis=1)
    mad = float(np.median(diffs)) if diffs.size > 0 else 0.0
    return bg_rgb, mad


def _detect_foreground_bbox(
    expanded: np.ndarray,
    bg_rgb: tuple[int, int, int],
    bg_mad: float,
) -> Optional[tuple[int, int, int, int]]:
    """Finds the axis-aligned bounding box of non-background pixels inside `expanded`."""
    bg_vec = np.array(bg_rgb, dtype=np.int16).reshape(1, 1, 3)
    diff = np.max(np.abs(expanded.astype(np.int16) - bg_vec), axis=2)
    thresh = max(12.0, min(32.0, bg_mad * 3.5 + 10.0))
    mask = (diff > thresh).astype(np.uint8) * 255

    kernel = np.ones((3, 3), dtype=np.uint8)
    clean_mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    ys, xs = np.nonzero(clean_mask)
    if xs.size < 64:
        return None
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)


def micro_rotate_card_image(
    img: Image.Image,
    angle_deg: float,
    recrop: bool = True,
) -> tuple[Image.Image, dict]:
    """Micro-rotates a card image by `angle_deg` in `[-15.0, +15.0]`.

    Convention:
      - Positive `angle_deg` rotates **clockwise**, matching CSS `transform: rotate(+deg)`
        so on-screen preview and saved disk output match 1:1.
      - Samples outer border strips to fill newly exposed corner triangles cleanly
        (zero black triangles).
      - Expands the working canvas during rotation so corners near the image edge are
        never clipped, then recrops cleanly back to a tight-with-margin frame when
        `recrop=True`.
    """
    req_deg = float(angle_deg)
    if not math.isfinite(req_deg):
        raise ValueError(f"angle_deg must be a finite number, got {angle_deg!r}")
    applied_deg = round(float(np.clip(req_deg, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)), 4)

    rgb_img = img.convert("RGB") if img.mode != "RGB" else img.copy()
    w, h = rgb_img.size
    arr = np.asarray(rgb_img, dtype=np.uint8)
    bg_rgb, bg_mad = _sample_perimeter_background_rgb(arr)

    if abs(applied_deg) < 1e-4:
        return rgb_img, {
            "requested_angle_deg": req_deg,
            "applied_angle_deg": 0.0,
            "rotated": False,
            "recropped": bool(recrop),
            "bg_rgb": list(bg_rgb),
            "orig_size": [int(w), int(h)],
            "expanded_size": [int(w), int(h)],
            "output_size": [int(w), int(h)],
            "crop_box": [0, 0, int(w), int(h)],
        }

    rad = math.radians(abs(applied_deg))
    cos_a = abs(math.cos(rad))
    sin_a = abs(math.sin(rad))
    exp_w = max(w, int(math.ceil(w * cos_a + h * sin_a)))
    exp_h = max(h, int(math.ceil(h * cos_a + w * sin_a)))

    # OpenCV getRotationMatrix2D uses positive angles for CCW; negate for CW (CSS parity).
    mat = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), -applied_deg, 1.0)
    mat[0, 2] += (exp_w - w) * 0.5
    mat[1, 2] += (exp_h - h) * 0.5

    expanded = cv2.warpAffine(
        arr,
        mat,
        (exp_w, exp_h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(float(bg_rgb[0]), float(bg_rgb[1]), float(bg_rgb[2])),
    )

    if not recrop:
        out_img = Image.fromarray(expanded, mode="RGB")
        return out_img, {
            "requested_angle_deg": req_deg,
            "applied_angle_deg": applied_deg,
            "rotated": True,
            "recropped": False,
            "bg_rgb": list(bg_rgb),
            "orig_size": [int(w), int(h)],
            "expanded_size": [int(exp_w), int(exp_h)],
            "output_size": [int(exp_w), int(exp_h)],
            "crop_box": [0, 0, int(exp_w), int(exp_h)],
        }

    # Start with exact original framing centered in the expanded canvas (1:1 with CSS center origin).
    cx1 = max(0, int(round((exp_w - w) * 0.5)))
    cy1 = max(0, int(round((exp_h - h) * 0.5)))
    cx2 = min(exp_w, cx1 + w)
    cy2 = min(exp_h, cy1 + h)

    fg_bbox = _detect_foreground_bbox(expanded, bg_rgb, bg_mad)
    if fg_bbox is not None:
        fx1, fy1, fx2, fy2 = fg_bbox
        fw = fx2 - fx1
        fh = fy2 - fy1
        if fw >= int(w * 0.35) and fh >= int(h * 0.35):
            pad_x = max(6, int(round(fw * 0.025)))
            pad_y = max(6, int(round(fh * 0.025)))
            req_x1 = max(0, fx1 - pad_x)
            req_y1 = max(0, fy1 - pad_y)
            req_x2 = min(exp_w, fx2 + pad_x)
            req_y2 = min(exp_h, fy2 + pad_y)
            req_w = req_x2 - req_x1
            req_h = req_y2 - req_y1

            # Expand/shift only if the card + margin would clip against the centered (W, H) frame.
            if req_x1 < cx1 or req_x2 > cx2 or req_y1 < cy1 or req_y2 > cy2:
                scale = max(1.0, req_w / float(max(1, w)), req_h / float(max(1, h)))
                target_w = min(exp_w, max(req_w, int(math.ceil(w * scale))))
                target_h = min(exp_h, max(req_h, int(math.ceil(h * scale))))
                fg_cx = 0.5 * (req_x1 + req_x2)
                fg_cy = 0.5 * (req_y1 + req_y2)
                nx1 = max(0, min(exp_w - target_w, int(round(fg_cx - target_w * 0.5))))
                ny1 = max(0, min(exp_h - target_h, int(round(fg_cy - target_h * 0.5))))
                nx2 = nx1 + target_w
                ny2 = ny1 + target_h
                # Guarantee full containment of req box
                cx1 = min(nx1, req_x1)
                cy1 = min(ny1, req_y1)
                cx2 = max(nx2, req_x2)
                cy2 = max(ny2, req_y2)

    cropped = np.ascontiguousarray(expanded[cy1:cy2, cx1:cx2])
    out_img = Image.fromarray(cropped, mode="RGB")
    return out_img, {
        "requested_angle_deg": req_deg,
        "applied_angle_deg": applied_deg,
        "rotated": True,
        "recropped": True,
        "bg_rgb": list(bg_rgb),
        "orig_size": [int(w), int(h)],
        "expanded_size": [int(exp_w), int(exp_h)],
        "output_size": [int(out_img.width), int(out_img.height)],
        "crop_box": [int(cx1), int(cy1), int(cx2), int(cy2)],
    }


def save_card_image_atomic(
    img: Image.Image,
    target_path: Path | str,
    jpeg_quality: int = 96,
) -> dict:
    """Atomically saves a card image preserving lossless PNG or high-quality JPEG (`subsampling=0`)."""
    p_obj = Path(target_path)
    is_png = p_obj.suffix.lower() == ".png"

    def _write(tmp_p: Path) -> None:
        if is_png:
            img.save(tmp_p, format="PNG", compress_level=1, optimize=False)
        else:
            img.convert("RGB").save(
                tmp_p,
                format="JPEG",
                quality=int(jpeg_quality),
                subsampling=0,
            )

    _cfg.atomic_write_bytes(p_obj, _write)
    return {
        "path": str(p_obj),
        "format": "PNG" if is_png else "JPEG",
        "width": int(img.width),
        "height": int(img.height),
    }


def _clean_norm_rect(raw_r: Any) -> Optional[list[float]]:
    if not (isinstance(raw_r, (list, tuple)) and len(raw_r) == 4):
        return None
    try:
        rx, ry, rw, rh = [float(v) for v in raw_r]
    except Exception:
        return None
    if not all(math.isfinite(v) for v in (rx, ry, rw, rh)):
        return None
    rx = float(np.clip(rx, 0.0, 0.95))
    ry = float(np.clip(ry, 0.0, 0.95))
    rw = float(np.clip(rw, 0.05, 1.0 - rx))
    rh = float(np.clip(rh, 0.05, 1.0 - ry))
    return [round(rx, 4), round(ry, 4), round(rw, 4), round(rh, 4)]


def apply_grading_micro_rotation(
    target_type: str,
    sku: str,
    batch_name: str = "",
    side: str = "Front",
    angle_deg: float = 0.0,
    outer_card_rect: Any = None,
    inner_design_rect: Any = None,
    recrop: bool = True,
    mirror_opposite_side: bool = True,
    apply_uniform_crop: bool = False,
    card_size: str = "auto",
) -> dict:
    """Physically micro-rotates a card side image on disk (backing up raw original once),
    optionally mirror-rotates the opposite side by `-angle_deg` (`mirror_opposite_side=True`),
    resets `skew_deg` to `0.0`, updates `manual_geometry` & `batch_geometry_manifest.json`,
    and re-evaluates grading.
    """
    from Core.database import save_inventory_df
    import Core.vision_grader as vg

    try:
        angle_val = float(angle_deg)
    except Exception:
        return {"success": False, "error": f"Invalid angle_deg: {angle_deg!r}"}
    if not math.isfinite(angle_val):
        return {"success": False, "error": f"Invalid non-finite angle_deg: {angle_deg!r}"}

    side_raw = str(side or "Front").strip().lower()
    side_key = "back" if side_raw == "back" else "front"
    side_label = "Back" if side_key == "back" else "Front"
    opp_key = "front" if side_key == "back" else "back"
    opp_label = "Front" if opp_key == "front" else "Back"

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p: Optional[Path] = resolved["front_path"]
    b_p: Optional[Path] = resolved["back_path"]
    target_img_path = b_p if side_key == "back" else f_p
    opp_img_path = f_p if side_key == "back" else b_p

    if target_img_path is None or not target_img_path.exists():
        return {
            "success": False,
            "error": f"{side_label} image file not found for SKU {resolved['sku']}.",
        }

    eff_f_p = f_p or b_p
    eff_b_p = b_p or f_p
    diag_path = vg.get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (eff_f_p.name if eff_f_p else "")),
    )
    existing_diag = vg.load_grading_diagnostics(diag_path)

    existing_psa_subs = ((existing_diag or {}).get("grades") or {}).get("psa", {}).get("subgrades") or {}
    grades_before = {
        "Est_PSA": str(row_d.get("Est_PSA") or ((existing_diag or {}).get("grades") or {}).get("psa", {}).get("overall", "")),
        "Est_BGS": str(row_d.get("Est_BGS") or ((existing_diag or {}).get("grades") or {}).get("bgs", {}).get("overall", "")),
        "Sub_Centering": str(row_d.get("Sub_Centering") or existing_psa_subs.get("centering", "")),
        "Sub_Corners": str(row_d.get("Sub_Corners") or existing_psa_subs.get("corners", "")),
        "Sub_Edges": str(row_d.get("Sub_Edges") or existing_psa_subs.get("edges", "")),
        "Sub_Surface": str(row_d.get("Sub_Surface") or existing_psa_subs.get("surface", "")),
    }

    outer_r = _clean_norm_rect(outer_card_rect)
    inner_r = _clean_norm_rect(inner_design_rect)

    # 1. Back up raw original once, perform high-quality micro-rotation, and persist atomically
    ensure_raw_original_backup(target_img_path)
    with Image.open(target_img_path) as src_im:
        rotated_img, rot_meta = micro_rotate_card_image(src_im, angle_val, recrop=bool(recrop))
    if apply_uniform_crop:
        rotated_img, crop_meta_primary = apply_uniform_card_crop(
            rotated_img,
            card_size=card_size,
            outer_card_rect=outer_r,
        )
        rot_meta["uniform_crop"] = crop_meta_primary
        if outer_r is None:
            outer_r = crop_meta_primary.get("outer_card_rect")
    save_card_image_atomic(rotated_img, target_img_path, jpeg_quality=96)
    image_cache_bust = int(time.time() * 1000)

    # 1b. Linked mirror rotation of opposite side by -angle_val when distinct file exists
    mirrored = False
    mirrored_side: Optional[str] = None
    mirrored_angle_deg: float = 0.0
    opp_rot_meta: Optional[dict] = None
    opp_rot_size: Optional[tuple[int, int]] = None
    has_distinct_opp = (
        opp_img_path is not None
        and opp_img_path.exists()
        and opp_img_path.resolve() != target_img_path.resolve()
    )
    if bool(mirror_opposite_side) and has_distinct_opp and abs(angle_val) >= 1e-4:
        ensure_raw_original_backup(opp_img_path)
        with Image.open(opp_img_path) as opp_im:
            opp_rotated_img, opp_rot_meta = micro_rotate_card_image(opp_im, -angle_val, recrop=bool(recrop))
        if apply_uniform_crop:
            opp_rotated_img, opp_crop_meta = apply_uniform_card_crop(
                opp_rotated_img,
                card_size=card_size,
            )
            opp_rot_meta["uniform_crop"] = opp_crop_meta
        save_card_image_atomic(opp_rotated_img, opp_img_path, jpeg_quality=96)
        opp_rot_size = (int(opp_rotated_img.width), int(opp_rotated_img.height))
        mirrored = True
        mirrored_side = opp_label
        mirrored_angle_deg = float(opp_rot_meta["applied_angle_deg"])

    front_cache_bust = image_cache_bust if (side_key == "front" or (mirrored and opp_key == "front")) else 0
    back_cache_bust = image_cache_bust if (side_key == "back" or (mirrored and opp_key == "back")) else 0

    # 2. Update overrides.manual_geometry (always setting skew_deg=0.0 since image is now level)
    ov = vg._default_grading_overrides()
    if isinstance(existing_diag, dict) and isinstance(existing_diag.get("overrides"), dict):
        ov.update(existing_diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    side_geom = dict(man_geom.get(side_key) or {})
    side_geom["skew_deg"] = 0.0

    applied_abs = abs(float(rot_meta.get("applied_angle_deg") or 0.0))

    if outer_r is not None:
        side_geom["outer_card_rect"] = outer_r
        side_geom.pop("corners", None)
    elif applied_abs >= 0.05:
        side_geom.pop("outer_card_rect", None)
        side_geom.pop("corners", None)

    if inner_r is not None:
        side_geom["inner_frame_rect"] = inner_r
    elif applied_abs >= 0.05 and outer_r is None:
        side_geom.pop("inner_frame_rect", None)

    man_geom[side_key] = side_geom

    if mirrored:
        opp_geom = dict(man_geom.get(opp_key) or {})
        opp_geom["skew_deg"] = 0.0
        if abs(mirrored_angle_deg) >= 0.05:
            opp_geom.pop("outer_card_rect", None)
            opp_geom.pop("corners", None)
            opp_geom.pop("inner_frame_rect", None)
        man_geom[opp_key] = opp_geom

    ov["manual_geometry"] = man_geom

    # 3. Prepare batch_geometry for pre-grade & update batch_geometry_manifest.json if batch target
    carried_batch_geom: Optional[dict] = None
    bm_path: Optional[Path] = None
    if resolved["target_type"] == "batch" and resolved["batch_name"]:
        bm_path = _cfg.BATCHES_DIR / resolved["batch_name"] / "batch_geometry_manifest.json"
        if bm_path.exists():
            try:
                raw_bm = json.loads(bm_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_bm, dict) and isinstance(raw_bm.get(resolved["sku"]), dict):
                    carried_batch_geom = json.loads(json.dumps(raw_bm[resolved["sku"]]))
            except Exception:
                carried_batch_geom = None
    if carried_batch_geom is None and isinstance(existing_diag, dict) and isinstance(existing_diag.get("batch_geometry"), dict):
        carried_batch_geom = json.loads(json.dumps(existing_diag["batch_geometry"]))

    if isinstance(carried_batch_geom, dict):
        side_bg = dict(carried_batch_geom.get(side_key) or {})
        side_bg["skew_deg"] = 0.0
        side_bg["residual_skew_deg"] = 0.0
        side_bg["deskew_applied"] = True
        side_bg["image_size"] = [int(rotated_img.width), int(rotated_img.height)]
        side_bg["micro_rotate_deg"] = round(
            float(side_bg.get("micro_rotate_deg") or 0.0) + float(rot_meta["applied_angle_deg"]),
            2,
        )
        if outer_r is not None:
            rw, rh = int(rotated_img.width), int(rotated_img.height)
            side_bg["outer_card_rect"] = outer_r
            side_bg["outer_card_box_px"] = [
                int(round(outer_r[0] * rw)),
                int(round(outer_r[1] * rh)),
                int(round((outer_r[0] + outer_r[2]) * rw)),
                int(round((outer_r[1] + outer_r[3]) * rh)),
            ]
            side_bg.pop("corners", None)
            side_bg.pop("corners_px", None)
        elif applied_abs >= 0.05:
            side_bg.pop("outer_card_rect", None)
            side_bg.pop("outer_card_box_px", None)
            side_bg.pop("corners", None)
            side_bg.pop("corners_px", None)
        carried_batch_geom[side_key] = side_bg

        if mirrored and opp_rot_size is not None:
            opp_bg = dict(carried_batch_geom.get(opp_key) or {})
            opp_bg["skew_deg"] = 0.0
            opp_bg["residual_skew_deg"] = 0.0
            opp_bg["deskew_applied"] = True
            opp_bg["image_size"] = [int(opp_rot_size[0]), int(opp_rot_size[1])]
            opp_bg["micro_rotate_deg"] = round(
                float(opp_bg.get("micro_rotate_deg") or 0.0) + float(mirrored_angle_deg),
                2,
            )
            if abs(mirrored_angle_deg) >= 0.05:
                opp_bg.pop("outer_card_rect", None)
                opp_bg.pop("outer_card_box_px", None)
                opp_bg.pop("corners", None)
                opp_bg.pop("corners_px", None)
            carried_batch_geom[opp_key] = opp_bg

    # 4. Reload images from disk and re-evaluate grading
    with Image.open(eff_f_p) as fim:
        f_img = fim.convert("RGB")
    with Image.open(eff_b_p) as bim:
        b_img = bim.convert("RGB")

    f_mtime = round(eff_f_p.stat().st_mtime, 3) if eff_f_p.exists() else 0.0
    b_mtime = round(eff_b_p.stat().st_mtime, 3) if eff_b_p.exists() else 0.0
    src_meta = {
        "front_file": eff_f_p.name,
        "front_mtime": f_mtime,
        "front_size": [int(f_img.width), int(f_img.height)],
        "back_file": eff_b_p.name,
        "back_mtime": b_mtime,
        "back_size": [int(b_img.width), int(b_img.height)],
    }
    card_meta = {
        "set_name": str(row_d.get("Set") or ""),
        "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
    }

    csv_grade, updated_diag = vg.estimate_card_pregrade(
        f_img,
        b_img,
        overrides=ov,
        return_diagnostics=True,
        diagnostics_path=diag_path,
        sku=resolved["sku"],
        front_file=eff_f_p.name,
        back_file=eff_b_p.name,
        source_images_meta=src_meta,
        card_meta=card_meta,
        batch_geometry=carried_batch_geom,
    )

    # 5. Persist refreshed geometry back to batch_geometry_manifest.json if present
    if bm_path is not None and bm_path.exists():
        try:
            with _cfg.interprocess_file_lock(bm_path.with_suffix(".lock")):
                raw_bm = json.loads(bm_path.read_text(encoding="utf-8-sig"))
                if not isinstance(raw_bm, dict):
                    raw_bm = {}
                sku_entry = raw_bm.get(resolved["sku"])
                if not isinstance(sku_entry, dict):
                    sku_entry = {}
                sides_to_sync: list[tuple[str, int, int, float]] = [
                    (side_key, int(rotated_img.width), int(rotated_img.height), float(rot_meta["applied_angle_deg"]))
                ]
                if mirrored and opp_rot_size is not None:
                    sides_to_sync.append((opp_key, int(opp_rot_size[0]), int(opp_rot_size[1]), float(mirrored_angle_deg)))
                for sk_s, rw, rh, delta_deg in sides_to_sync:
                    side_bg = dict(sku_entry.get(sk_s) or {})
                    new_cent = (updated_diag.get("centering") or {}).get(sk_s) or {}
                    side_bg["skew_deg"] = 0.0
                    side_bg["residual_skew_deg"] = 0.0
                    side_bg["deskew_applied"] = True
                    side_bg["image_size"] = [rw, rh]
                    side_bg["micro_rotate_deg"] = round(
                        float(side_bg.get("micro_rotate_deg") or 0.0) + delta_deg,
                        2,
                    )
                    side_bg["updated_at"] = datetime.now().isoformat(timespec="seconds")
                    if isinstance(new_cent.get("outer_card_rect"), list) and len(new_cent["outer_card_rect"]) == 4:
                        nr = [round(float(v), 4) for v in new_cent["outer_card_rect"]]
                        side_bg["outer_card_rect"] = nr
                        side_bg["outer_card_box_px"] = [
                            int(round(nr[0] * rw)),
                            int(round(nr[1] * rh)),
                            int(round((nr[0] + nr[2]) * rw)),
                            int(round((nr[1] + nr[3]) * rh)),
                        ]
                    if isinstance(new_cent.get("corners"), dict):
                        side_bg["corners"] = new_cent["corners"]
                    sku_entry[sk_s] = side_bg
                raw_bm[resolved["sku"]] = sku_entry
                _cfg.atomic_write_text(bm_path, json.dumps(raw_bm, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 6. Persist updated grades + cache-only ROI to Inventory CSV or Batch Manifest
    df = vg._apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        extra_rows = {"rows": saved_df.to_dict(orient="records")}
    else:
        man_p = resolved["manifest_path"]
        _cfg.atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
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

    has_raw_f = has_raw_original_backup(f_p)
    has_raw_b = has_raw_original_backup(b_p) if (b_p is not None and b_p != f_p) else False

    return {
        "success": True,
        "sku": resolved["sku"],
        "side": side_label,
        "angleDeg": rot_meta["applied_angle_deg"],
        "rotationMeta": rot_meta,
        "mirrored": mirrored,
        "mirroredSide": mirrored_side,
        "mirroredAngleDeg": mirrored_angle_deg,
        "imageCacheBust": image_cache_bust,
        "frontCacheBust": front_cache_bust,
        "backCacheBust": back_cache_bust,
        "has_raw_original": bool(has_raw_f or has_raw_b),
        "has_raw_original_front": has_raw_f,
        "has_raw_original_back": has_raw_b,
        "width": int(rotated_img.width),
        "height": int(rotated_img.height),
        "card": updated_card,
        "diagnostics": updated_diag,
        "gradesBefore": grades_before,
        "gradesAfter": grades_after,
        **extra_rows,
    }


def apply_grading_uniform_crop(
    target_type: str,
    sku: str,
    batch_name: str = "",
    side: str = "Both",
    card_size: str = "auto",
    outer_card_rect: Any = None,
    margin_ratio: float = 0.055,
) -> dict:
    """Applies a uniform revertible crop (5.5% default margin) to a card's Front, Back,
    or Both sides. Backs up raw originals once into sibling `_Raw_Originals/` and always
    sources re-crops from the untouched raw original when available so repeated crops
    never degrade image quality.
    """
    from Core.database import save_inventory_df
    import Core.vision_grader as vg

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p: Optional[Path] = resolved["front_path"]
    b_p: Optional[Path] = resolved["back_path"]

    side_norm = str(side or "Both").strip().lower()
    target_sides: list[tuple[str, Optional[Path]]] = []
    if side_norm == "front":
        target_sides.append(("front", f_p))
    elif side_norm == "back":
        target_sides.append(("back", b_p))
    else:
        if f_p is not None:
            target_sides.append(("front", f_p))
        if b_p is not None and (f_p is None or b_p.resolve() != f_p.resolve()):
            target_sides.append(("back", b_p))

    valid_sides = [(sk, sp) for sk, sp in target_sides if sp is not None and sp.exists()]
    if not valid_sides:
        return {"success": False, "error": f"No valid image files found to crop for SKU {resolved['sku']}."}

    eff_f_p = f_p or b_p
    eff_b_p = b_p or f_p
    diag_path = vg.get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (eff_f_p.name if eff_f_p else "")),
    )
    existing_diag = vg.load_grading_diagnostics(diag_path)
    if existing_diag is None:
        insp = vg.inspect_card_grading_diagnostics(target_type=target_type, sku=sku, batch_name=batch_name)
        existing_diag = insp.get("diagnostics") if insp.get("success") else {}

    ov = vg._default_grading_overrides()
    if isinstance(existing_diag, dict) and isinstance(existing_diag.get("overrides"), dict):
        ov.update(existing_diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    diag_mut = json.loads(json.dumps(existing_diag)) if isinstance(existing_diag, dict) else {}
    cent_mut = dict(diag_mut.get("centering") or {})

    explicit_outer = _clean_norm_rect(outer_card_rect)
    crop_metas: dict[str, dict] = {}
    cropped_sides: list[str] = []

    for sk, sp in valid_sides:
        raw_p = ensure_raw_original_backup(sp)
        src_p = resolve_existing_raw_original_path(sp) or (raw_p if raw_p.is_file() else sp)
        side_outer = explicit_outer if (len(valid_sides) == 1 or side_norm == sk) else None
        with Image.open(src_p) as src_im:
            cropped_img, c_meta = apply_uniform_card_crop(
                src_im,
                card_size=card_size,
                outer_card_rect=side_outer,
                margin_ratio=margin_ratio,
            )
        save_card_image_atomic(cropped_img, sp, jpeg_quality=96)
        crop_metas[sk] = c_meta
        cropped_sides.append(sk)

        sg = dict(man_geom.get(sk) or {})
        sg["outer_card_rect"] = list(c_meta["outer_card_rect"])
        sg["card_format"] = c_meta["card_size"]
        sg.pop("corners", None)
        sg.pop("inner_frame_rect", None)
        man_geom[sk] = sg

        # Re-detect inner box inside newly cropped frame cleanly without full defect rescan
        inner_res = vg.redetect_inner_box_from_outer(
            cropped_img,
            c_meta["outer_card_rect"],
            card_size=c_meta["card_size"],
        )
        sc = dict(cent_mut.get(sk) or {})
        ox_c, oy_c, ow_c, oh_c = inner_res["outer_card_rect"]
        sc.update({
            "outer_card_rect": list(inner_res["outer_card_rect"]),
            "inner_frame_rect": list(inner_res["inner_frame_rect"]),
            "inner_design_rect": list(inner_res["inner_design_rect"]),
            "corners": {
                "tl": [ox_c, oy_c],
                "tr": [round(ox_c + ow_c, 4), oy_c],
                "bl": [ox_c, round(oy_c + oh_c, 4)],
                "br": [round(ox_c + ow_c, 4), round(oy_c + oh_c, 4)],
            },
            "card_format": c_meta["card_size"],
            "orientation": c_meta["orientation"],
            "lr_left": inner_res["left_pct"],
            "lr_right": inner_res["right_pct"],
            "lr": inner_res["lr_text"],
            "tb_top": inner_res["top_pct"],
            "tb_bottom": inner_res["bottom_pct"],
            "tb": inner_res["tb_text"],
            "sub_centering": inner_res["centering_subgrade"],
        })
        cent_mut[sk] = sc

    ov["manual_geometry"] = man_geom
    diag_mut["centering"] = cent_mut

    # Update source_images mtime/size so cache stays coherent
    src_m = dict(diag_mut.get("source_images") or {})
    if eff_f_p is not None and eff_f_p.exists():
        with Image.open(eff_f_p) as fim:
            src_m["front_file"] = eff_f_p.name
            src_m["front_mtime"] = round(eff_f_p.stat().st_mtime, 3)
            src_m["front_size"] = [int(fim.width), int(fim.height)]
    if eff_b_p is not None and eff_b_p.exists():
        with Image.open(eff_b_p) as bim:
            src_m["back_file"] = eff_b_p.name
            src_m["back_mtime"] = round(eff_b_p.stat().st_mtime, 3)
            src_m["back_size"] = [int(bim.width), int(bim.height)]
    diag_mut["source_images"] = src_m

    csv_grade, updated_diag = vg.recompute_grades_from_diagnostics(diag_mut, overrides=ov)
    vg.save_grading_diagnostics(diag_path, updated_diag)

    df = vg._apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        extra_rows = {"rows": saved_df.to_dict(orient="records")}
    else:
        man_p = resolved["manifest_path"]
        _cfg.atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
        updated_card = df.loc[r_idx].to_dict()
        extra_rows = {"cards": df.to_dict(orient="records")}

    cache_bust = int(time.time() * 1000)
    has_raw_f = has_raw_original_backup(f_p)
    has_raw_b = has_raw_original_backup(b_p) if (b_p is not None and b_p != f_p) else False

    return {
        "success": True,
        "sku": resolved["sku"],
        "side": side,
        "croppedSides": cropped_sides,
        "cropMeta": crop_metas,
        "has_raw_original": bool(has_raw_f or has_raw_b),
        "has_raw_original_front": has_raw_f,
        "has_raw_original_back": has_raw_b,
        "imageCacheBust": cache_bust,
        "frontCacheBust": cache_bust if "front" in cropped_sides else 0,
        "backCacheBust": cache_bust if "back" in cropped_sides else 0,
        "diagnostics": updated_diag,
        "card": updated_card,
        **extra_rows,
    }


def revert_grading_card_raw_image(
    target_type: str,
    sku: str,
    batch_name: str = "",
    side: str = "Both",
) -> dict:
    """Restores a card's Front, Back, or Both working images from sibling `_Raw_Originals/`
    while keeping the raw backup intact, clears stale manual geometry for reverted side(s),
    and refreshes diagnostics + manifest/inventory rows.
    """
    from Core.database import save_inventory_df
    import Core.vision_grader as vg

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p: Optional[Path] = resolved["front_path"]
    b_p: Optional[Path] = resolved["back_path"]

    side_norm = str(side or "Both").strip().lower()
    target_sides: list[tuple[str, Optional[Path]]] = []
    if side_norm == "front":
        target_sides.append(("front", f_p))
    elif side_norm == "back":
        target_sides.append(("back", b_p))
    else:
        if f_p is not None:
            target_sides.append(("front", f_p))
        if b_p is not None and (f_p is None or b_p.resolve() != f_p.resolve()):
            target_sides.append(("back", b_p))

    reverted_sides: list[str] = []
    revert_details: dict[str, dict] = {}
    for sk, sp in target_sides:
        if sp is None:
            continue
        res_rev = revert_card_image_to_original(sp)
        if res_rev.get("success"):
            reverted_sides.append(sk)
            revert_details[sk] = res_rev

    if not reverted_sides:
        return {
            "success": False,
            "error": f"No raw original backup found to revert for SKU {resolved['sku']}.",
            "has_raw_original": False,
        }

    eff_f_p = f_p or b_p
    eff_b_p = b_p or f_p
    diag_path = vg.get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (eff_f_p.name if eff_f_p else "")),
    )
    existing_diag = vg.load_grading_diagnostics(diag_path) or {}
    ov = vg._default_grading_overrides()
    if isinstance(existing_diag.get("overrides"), dict):
        ov.update(existing_diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    for sk in reverted_sides:
        sg = dict(man_geom.get(sk) or {})
        sg.pop("outer_card_rect", None)
        sg.pop("inner_frame_rect", None)
        sg.pop("corners", None)
        sg.pop("skew_deg", None)
        if sg:
            man_geom[sk] = sg
        else:
            man_geom.pop(sk, None)
    ov["manual_geometry"] = man_geom

    diag_mut = json.loads(json.dumps(existing_diag))
    src_m = dict(diag_mut.get("source_images") or {})
    if eff_f_p is not None and eff_f_p.exists():
        with Image.open(eff_f_p) as fim:
            src_m["front_file"] = eff_f_p.name
            src_m["front_mtime"] = round(eff_f_p.stat().st_mtime, 3)
            src_m["front_size"] = [int(fim.width), int(fim.height)]
    if eff_b_p is not None and eff_b_p.exists():
        with Image.open(eff_b_p) as bim:
            src_m["back_file"] = eff_b_p.name
            src_m["back_mtime"] = round(eff_b_p.stat().st_mtime, 3)
            src_m["back_size"] = [int(bim.width), int(bim.height)]
    diag_mut["source_images"] = src_m

    csv_grade, updated_diag = vg.recompute_grades_from_diagnostics(diag_mut, overrides=ov)
    vg.save_grading_diagnostics(diag_path, updated_diag)

    df = vg._apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        extra_rows = {"rows": saved_df.to_dict(orient="records")}
    else:
        man_p = resolved["manifest_path"]
        _cfg.atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
        updated_card = df.loc[r_idx].to_dict()
        extra_rows = {"cards": df.to_dict(orient="records")}

    cache_bust = int(time.time() * 1000)
    has_raw_f = has_raw_original_backup(f_p)
    has_raw_b = has_raw_original_backup(b_p) if (b_p is not None and b_p != f_p) else False

    return {
        "success": True,
        "sku": resolved["sku"],
        "side": side,
        "revertedSides": reverted_sides,
        "revertDetails": revert_details,
        "has_raw_original": bool(has_raw_f or has_raw_b),
        "has_raw_original_front": has_raw_f,
        "has_raw_original_back": has_raw_b,
        "imageCacheBust": cache_bust,
        "frontCacheBust": cache_bust if "front" in reverted_sides else 0,
        "backCacheBust": cache_bust if "back" in reverted_sides else 0,
        "diagnostics": updated_diag,
        "card": updated_card,
        **extra_rows,
    }
