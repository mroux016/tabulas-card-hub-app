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
from Core.card_geometry import (
    assisted_snap_card_edges,
    mirror_geometry_across_card,
)

MAX_MICRO_ROTATE_DEG = 15.0
RAW_ORIGINALS_DIRNAME = "_Raw_Originals"
SESSION_UNDO_DIRNAME = "Session_Undo"
CACHE_SESSION_SNAPSHOTS_DIR: Optional[Path] = None


def rect_xywh_to_xyxy(rect: Any) -> Optional[list[float]]:
    """Converts normalized `[x, y, w, h]` to `[x1, y1, x2, y2]` clamped to `[0, 1]` at 4dp."""
    if not (isinstance(rect, (list, tuple)) and len(rect) == 4):
        return None
    try:
        rx, ry, rw, rh = [float(v) for v in rect]
    except Exception:
        return None
    if not all(math.isfinite(v) for v in (rx, ry, rw, rh)):
        return None
    if rw <= 0.0 or rh <= 0.0:
        return None
    x1 = float(np.clip(rx, 0.0, 1.0))
    y1 = float(np.clip(ry, 0.0, 1.0))
    x2 = float(np.clip(rx + rw, 0.0, 1.0))
    y2 = float(np.clip(ry + rh, 0.0, 1.0))
    if x2 <= x1 or y2 <= y1:
        return None
    return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]


def rect_xyxy_to_xywh(rect: Any) -> Optional[list[float]]:
    """Converts normalized `[x1, y1, x2, y2]` to `[x, y, w, h]` clamped to `[0, 1]` at 4dp."""
    if not (isinstance(rect, (list, tuple)) and len(rect) == 4):
        return None
    try:
        x1, y1, x2, y2 = [float(v) for v in rect]
    except Exception:
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    x1 = float(np.clip(x1, 0.0, 1.0))
    y1 = float(np.clip(y1, 0.0, 1.0))
    x2 = float(np.clip(x2, 0.0, 1.0))
    y2 = float(np.clip(y2, 0.0, 1.0))
    if x2 <= x1 or y2 <= y1:
        return None
    return [round(x1, 4), round(y1, 4), round(x2 - x1, 4), round(y2 - y1, 4)]


# Backward-compatible alias for callers using short name
rect_xyxy_to_wh = rect_xyxy_to_xywh


def _clean_norm_rect_xyxy(raw_r: Any, *, allow_outside: bool = False) -> Optional[list[float]]:
    """Validates `[x1, y1, x2, y2]` normalized rect. When `allow_outside=True`, allows
    controlled expansion outside `[0, 1]` (clamped to `[-0.35, 1.35]`) for edge-expanded manual crops.
    """
    if not (isinstance(raw_r, (list, tuple)) and len(raw_r) == 4):
        return None
    try:
        x1, y1, x2, y2 = [float(v) for v in raw_r]
    except Exception:
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    lo, hi = (-0.35, 1.35) if allow_outside else (0.0, 1.0)
    x1 = float(np.clip(x1, lo, hi))
    y1 = float(np.clip(y1, lo, hi))
    x2 = float(np.clip(x2, lo, hi))
    y2 = float(np.clip(y2, lo, hi))
    if (x2 - x1) < 0.02 or (y2 - y1) < 0.02:
        return None
    return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]


def _normalize_coarse_rot_deg(raw_deg: Any) -> int:
    try:
        val = float(raw_deg or 0)
        if not math.isfinite(val):
            return 0
    except Exception:
        return 0
    snapped = (int(round(val / 90.0)) * 90) % 360
    return snapped if snapped in (0, 90, 180, 270) else 0


# ==============================================================================
# DEEP-DIVE SESSION UNDO SNAPSHOT STORE (NEVER MUTATES _Raw_Originals)
# ==============================================================================
def _get_session_undo_root() -> Path:
    if CACHE_SESSION_SNAPSHOTS_DIR is not None:
        return Path(CACHE_SESSION_SNAPSHOTS_DIR)
    live_base = _cfg.get_live_base_dir()
    if _norm_abs_path(live_base) != _norm_abs_path(_cfg.BASE_DIR):
        cand = live_base / "Cache" / SESSION_UNDO_DIRNAME
    else:
        cand = Path(_cfg.CACHE_DIR) / SESSION_UNDO_DIRNAME
    return _cfg.resolve_sandbox_write_path(cand)


def _get_session_snapshot_dir(session_id: str, sku: str) -> Path:
    safe_sid = _cfg.sanitize_filename_part(str(session_id or "").strip()) or "default_session"
    safe_sku = _cfg.sanitize_filename_part(str(sku or "").strip()) or "unknown_sku"
    return _get_session_undo_root() / safe_sid / safe_sku


def has_deep_dive_session_snapshot(session_id: str, sku: str) -> bool:
    """Returns True if an active Deep-Dive session undo snapshot exists for `(session_id, sku)`."""
    if not str(session_id or "").strip() or not str(sku or "").strip():
        return False
    snap_dir = _get_session_snapshot_dir(session_id, sku)
    return (snap_dir / "manifest.json").is_file()


def ensure_deep_dive_session_snapshot(
    session_id: str,
    sku: str,
    front_path: Optional[Path | str],
    back_path: Optional[Path | str],
    corner_path: Optional[Path | str] = None,
    diag_path: Optional[Path | str] = None,
) -> dict:
    """Idempotently captures a byte-for-byte pre-edit session snapshot for `(session_id, sku)`
    under `CACHE_DIR/Session_Undo/<safe_session_id>/<safe_sku>/`. Never touches `_Raw_Originals`.
    """
    if not str(session_id or "").strip() or not str(sku or "").strip():
        return {
            "success": False,
            "created": False,
            "existed": False,
            "snapshot_dir": "",
            "has_session_snapshot": False,
            "error": "session_id and sku are required",
        }

    snap_dir = _get_session_snapshot_dir(session_id, sku)
    manifest_p = snap_dir / "manifest.json"
    if manifest_p.is_file():
        return {
            "success": True,
            "created": False,
            "existed": True,
            "snapshot_dir": str(snap_dir),
            "has_session_snapshot": True,
        }

    snap_dir.mkdir(parents=True, exist_ok=True)
    slots: list[tuple[str, Optional[Path | str]]] = [
        ("front", front_path),
        ("back", back_path),
        ("corner", corner_path),
        ("diag", diag_path),
    ]
    files_meta: dict[str, dict[str, Any]] = {}
    seen_targets: dict[str, str] = {}

    for slot_key, raw_p in slots:
        if raw_p is None or not str(raw_p).strip():
            files_meta[slot_key] = {"original_path": None, "existed": False, "snapshot_file": None}
            continue
        src_p = Path(raw_p)
        norm_src = _norm_abs_path(src_p)
        if not src_p.is_file():
            files_meta[slot_key] = {"original_path": str(src_p), "existed": False, "snapshot_file": None}
            continue
        if norm_src in seen_targets:
            files_meta[slot_key] = {
                "original_path": str(src_p),
                "existed": True,
                "snapshot_file": seen_targets[norm_src],
                "size_bytes": int(src_p.stat().st_size),
            }
            continue
        ext = src_p.suffix or ".bin"
        snap_fname = f"{slot_key}{ext}"
        snap_dst = snap_dir / snap_fname
        _atomic_copy_file_verified(src_p, snap_dst)
        seen_targets[norm_src] = snap_fname
        files_meta[slot_key] = {
            "original_path": str(src_p),
            "existed": True,
            "snapshot_file": snap_fname,
            "size_bytes": int(src_p.stat().st_size),
        }

    manifest = {
        "session_id": str(session_id),
        "sku": str(sku),
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "created_at_epoch": time.time(),
        "files": files_meta,
    }
    _cfg.atomic_write_text(manifest_p, json.dumps(manifest, indent=2), encoding="utf-8")
    return {
        "success": True,
        "created": True,
        "existed": False,
        "snapshot_dir": str(snap_dir),
        "has_session_snapshot": True,
    }


def restore_deep_dive_session_snapshot(session_id: str, sku: str) -> dict:
    """Atomically restores all snapshotted files for `(session_id, sku)` byte-for-byte,
    then removes the snapshot directory so `has_deep_dive_session_snapshot` is False afterward.
    """
    if not str(session_id or "").strip() or not str(sku or "").strip():
        return {
            "success": False,
            "error": "session_id and sku are required",
            "restored_files": [],
            "front_path": None,
            "back_path": None,
            "corner_path": None,
            "diag_path": None,
            "has_session_snapshot": False,
        }

    snap_dir = _get_session_snapshot_dir(session_id, sku)
    manifest_p = snap_dir / "manifest.json"
    if not manifest_p.is_file():
        return {
            "success": False,
            "error": f"No session snapshot found for session={session_id}, sku={sku}",
            "restored_files": [],
            "front_path": None,
            "back_path": None,
            "corner_path": None,
            "diag_path": None,
            "has_session_snapshot": False,
        }

    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    files_meta = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}

    restored_files: list[str] = []
    restored_norms: set[str] = set()
    slot_paths: dict[str, Optional[str]] = {
        "front": None,
        "back": None,
        "corner": None,
        "diag": None,
    }

    for slot_key in ("front", "back", "corner", "diag"):
        entry = files_meta.get(slot_key)
        if not isinstance(entry, dict):
            continue
        orig_str = entry.get("original_path")
        slot_paths[slot_key] = str(orig_str) if orig_str else None
        if not orig_str or not entry.get("existed"):
            continue
        snap_fname = entry.get("snapshot_file")
        if not snap_fname:
            continue
        snap_src = snap_dir / snap_fname
        orig_dst = Path(orig_str)
        norm_dst = _norm_abs_path(orig_dst)
        if snap_src.is_file() and norm_dst not in restored_norms:
            _atomic_copy_file_verified(snap_src, orig_dst)
            restored_norms.add(norm_dst)
            restored_files.append(str(orig_dst))

    try:
        shutil.rmtree(str(snap_dir), ignore_errors=True)
        _prune_empty_dirs_upward(snap_dir.parent, stop_at=_get_session_undo_root())
    except Exception:
        pass

    return {
        "success": True,
        "restored_files": restored_files,
        "front_path": slot_paths["front"],
        "back_path": slot_paths["back"],
        "corner_path": slot_paths["corner"],
        "diag_path": slot_paths["diag"],
        "has_session_snapshot": has_deep_dive_session_snapshot(session_id, sku),
    }


def prune_stale_session_snapshots(max_age_hours: float = 24.0) -> int:
    """Removes session undo snapshot directories older than `max_age_hours` and returns count removed."""
    root = _get_session_undo_root()
    if not root.is_dir():
        return 0
    cutoff = time.time() - max(0.0, float(max_age_hours)) * 3600.0
    pruned = 0
    for session_dir in list(root.iterdir()):
        if not session_dir.is_dir():
            continue
        for sku_dir in list(session_dir.iterdir()):
            if not sku_dir.is_dir():
                continue
            man_p = sku_dir / "manifest.json"
            created_epoch: Optional[float] = None
            if man_p.is_file():
                try:
                    data = json.loads(man_p.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("created_at_epoch") is not None:
                        created_epoch = float(data["created_at_epoch"])
                except Exception:
                    created_epoch = None
                if created_epoch is None:
                    try:
                        created_epoch = float(man_p.stat().st_mtime)
                    except Exception:
                        created_epoch = None
            else:
                try:
                    created_epoch = float(sku_dir.stat().st_mtime)
                except Exception:
                    created_epoch = None

            if created_epoch is not None and created_epoch <= cutoff:
                try:
                    shutil.rmtree(str(sku_dir), ignore_errors=True)
                    pruned += 1
                except Exception:
                    pass
        try:
            _prune_empty_dirs_upward(session_dir, stop_at=root)
        except Exception:
            pass
    return pruned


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
    new_outer_xyxy = rect_xywh_to_xyxy(new_outer) or [0.0, 0.0, 1.0, 1.0]
    return out_img, {
        "card_size": eff_size,
        "orientation": "landscape" if is_landscape else "portrait",
        "margin_ratio": round(m, 4),
        "card_box_px": [int(x1), int(y1), int(x2), int(y2)],
        "crop_box_px": [int(tx1), int(ty1), int(tx2), int(ty2)],
        "orig_size": [int(iw), int(ih)],
        "output_size": [int(out_w), int(out_h)],
        "outer_card_rect": new_outer,
        "outer_card_rect_norm": new_outer_xyxy,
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
    pad_edge_rotations: bool = True,
) -> tuple[Image.Image, dict]:
    """Micro-rotates a card image by `angle_deg` in `[-15.0, +15.0]`.

    Convention:
      - Positive `angle_deg` rotates **clockwise**, matching CSS `transform: rotate(+deg)`
        so on-screen preview and saved disk output match 1:1.
      - Samples outer border strips to fill newly exposed corner triangles cleanly
        (zero black triangles).
      - Expands the working canvas during rotation so corners near the image edge are
        never clipped, then recrops cleanly back to a tight-with-margin frame when
        `recrop=True` and `pad_edge_rotations=True`.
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
            "padded": False,
            "bg_rgb": list(bg_rgb),
            "orig_size": [int(w), int(h)],
            "expanded_size": [int(w), int(h)],
            "output_size": [int(w), int(h)],
            "crop_box": [0, 0, int(w), int(h)],
        }

    rad = math.radians(abs(applied_deg))
    cos_a = abs(math.cos(rad))
    sin_a = abs(math.sin(rad))
    exp_w = max(w, int(math.ceil(w * cos_a + h * sin_a))) if pad_edge_rotations else w
    exp_h = max(h, int(math.ceil(h * cos_a + w * sin_a))) if pad_edge_rotations else h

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

    if (not recrop) or (not pad_edge_rotations):
        out_img = Image.fromarray(expanded, mode="RGB")
        return out_img, {
            "requested_angle_deg": req_deg,
            "applied_angle_deg": applied_deg,
            "rotated": True,
            "recropped": False,
            "padded": bool(exp_w > w or exp_h > h),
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
    padded_for_edge = False

    fg_bbox = _detect_foreground_bbox(expanded, bg_rgb, bg_mad)
    if fg_bbox is not None:
        fx1, fy1, fx2, fy2 = fg_bbox
        fw = fx2 - fx1
        fh = fy2 - fy1
        if fw >= int(w * 0.15) and fh >= int(h * 0.15):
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
                padded_for_edge = True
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
        "padded": bool(padded_for_edge or out_img.width > w or out_img.height > h),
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


def render_non_destructive_card_transform(
    image_path: Path | str | Image.Image,
    *,
    coarse_rot_deg: int = 0,
    straighten_deg: float = 0.0,
    crop_mode: str = "none",
    manual_crop_box_norm: Optional[list[float]] = None,
    outer_card_rect_norm: Optional[list[float]] = None,
    margin_ratio: float = 0.055,
    pad_edge_rotations: bool = True,
    card_size: str = "auto",
    expand_manual_border: bool = True,
    save_to_path: Optional[Path | str] = None,
    use_raw_original: bool = False,
) -> dict:
    """Non-destructive unified transform renderer.

    When `use_raw_original=False` (default), operates strictly on the working `image_path`
    so previously cropped/oriented inventory cards NEVER silently pull an uncropped/unrotated
    landscape scan from `_Raw_Originals`. Only consults `resolve_existing_raw_original_path`
    when `use_raw_original=True` is explicitly passed.

    Composes deterministically in strict order:
      1. `coarse_rot_deg` (`0 | 90 | 180 | 270` CW lossless quarter-turn)
      2. `straighten_deg` (fine CW rotation with edge-safe scanner-bed padding)
      3. `crop_mode` (`"none"` | `"auto"` | `"manual"`)

    Strict 1:1 pixel aspect-ratio invariant: NEVER non-uniformly scales or stretches
    pixels (only lossless quarter-turns, rigid rotations, integer crops, and uniform-RGB
    scanner-bed padding).
    """
    from Core.card_geometry import detect_card_size_class

    source_path_str = ""
    if isinstance(image_path, Image.Image):
        base_img = image_path.convert("RGB")
    else:
        img_p = Path(image_path)
        raw_p = resolve_existing_raw_original_path(img_p) if bool(use_raw_original) else None
        src_p = raw_p if (raw_p is not None and raw_p.is_file()) else img_p
        source_path_str = str(src_p)
        with Image.open(src_p) as im_fh:
            base_img = im_fh.convert("RGB")
            base_img.load()

    orig_w, orig_h = int(base_img.width), int(base_img.height)

    # 1. Coarse lossless 90-deg CW quarter-turn (matches Tabulas rotation convention)
    norm_coarse = _normalize_coarse_rot_deg(coarse_rot_deg)
    if norm_coarse == 90:
        working_img = base_img.transpose(Image.Transpose.ROTATE_270)
    elif norm_coarse == 180:
        working_img = base_img.transpose(Image.Transpose.ROTATE_180)
    elif norm_coarse == 270:
        working_img = base_img.transpose(Image.Transpose.ROTATE_90)
    else:
        working_img = base_img.copy()

    # 2. Fine straighten rotation with edge-safe scanner-bed padding
    try:
        s_req = float(straighten_deg or 0.0)
    except Exception:
        s_req = 0.0
    if not math.isfinite(s_req):
        s_req = 0.0
    applied_straighten = round(float(np.clip(s_req, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)), 4)

    padded = False
    if abs(applied_straighten) >= 1e-4:
        working_img, rot_meta = micro_rotate_card_image(
            working_img,
            applied_straighten,
            recrop=True,
            pad_edge_rotations=bool(pad_edge_rotations),
        )
        padded = bool(padded or rot_meta.get("padded", False))

    rot_w, rot_h = max(1, int(working_img.width)), max(1, int(working_img.height))

    # 3. Aspect-preserving crop stage
    mode = str(crop_mode or "none").strip().lower()
    if mode not in ("none", "auto", "manual"):
        mode = "none"

    req_size = str(card_size or "auto").strip().lower()
    if req_size not in ("standard", "mini", "oversized", "auto"):
        req_size = "auto"

    clean_outer_in = _clean_norm_rect_xyxy(outer_card_rect_norm, allow_outside=False)
    eff_card_size = req_size if req_size != "auto" else "standard"
    crop_box_px = [0, 0, rot_w, rot_h]

    if mode == "auto":
        outer_xywh_in = rect_xyxy_to_xywh(clean_outer_in) if clean_outer_in is not None else None
        out_img, c_meta = apply_uniform_card_crop(
            working_img,
            card_size=req_size,
            outer_card_rect=outer_xywh_in,
            margin_ratio=float(margin_ratio),
        )
        crop_box_px = list(c_meta["crop_box_px"])
        out_outer_xywh = list(c_meta["outer_card_rect"])
        out_outer_xyxy = rect_xywh_to_xyxy(out_outer_xywh) or [0.0, 0.0, 1.0, 1.0]
        eff_card_size = str(c_meta.get("card_size") or eff_card_size)
        padded = bool(padded or c_meta.get("padded", False))
    elif mode == "manual":
        clean_man = _clean_norm_rect_xyxy(manual_crop_box_norm, allow_outside=bool(expand_manual_border))
        if clean_man is None:
            out_img = working_img
            crop_box_px = [0, 0, rot_w, rot_h]
            out_outer_xyxy = clean_outer_in or [0.0, 0.0, 1.0, 1.0]
            out_outer_xywh = rect_xyxy_to_xywh(out_outer_xyxy) or [0.0, 0.0, 1.0, 1.0]
        else:
            mx1, my1, mx2, my2 = clean_man
            tx1 = int(round(mx1 * rot_w))
            ty1 = int(round(my1 * rot_h))
            tx2 = int(round(mx2 * rot_w))
            ty2 = int(round(my2 * rot_h))
            if not expand_manual_border:
                tx1 = max(0, min(rot_w - 1, tx1))
                ty1 = max(0, min(rot_h - 1, ty1))
                tx2 = max(tx1 + 1, min(rot_w, tx2))
                ty2 = max(ty1 + 1, min(rot_h, ty2))
            if (tx2 - tx1) < 16 or (ty2 - ty1) < 16:
                tx1, ty1, tx2, ty2 = 0, 0, rot_w, rot_h

            out_w_m = max(1, tx2 - tx1)
            out_h_m = max(1, ty2 - ty1)
            needs_pad = bool(tx1 < 0 or ty1 < 0 or tx2 > rot_w or ty2 > rot_h)
            if not needs_pad:
                out_img = working_img.crop((tx1, ty1, tx2, ty2))
            else:
                arr_w = np.asarray(working_img, dtype=np.uint8)
                bg_rgb, _ = _sample_perimeter_background_rgb(arr_w)
                canvas = np.empty((out_h_m, out_w_m, 3), dtype=np.uint8)
                canvas[:, :, 0] = bg_rgb[0]
                canvas[:, :, 1] = bg_rgb[1]
                canvas[:, :, 2] = bg_rgb[2]
                sx1 = max(0, tx1)
                sy1 = max(0, ty1)
                sx2 = min(rot_w, tx2)
                sy2 = min(rot_h, ty2)
                dx1 = sx1 - tx1
                dy1 = sy1 - ty1
                dx2 = dx1 + (sx2 - sx1)
                dy2 = dy1 + (sy2 - sy1)
                if sx2 > sx1 and sy2 > sy1:
                    canvas[dy1:dy2, dx1:dx2] = arr_w[sy1:sy2, sx1:sx2]
                out_img = Image.fromarray(canvas, mode="RGB")
                padded = True

            crop_box_px = [int(tx1), int(ty1), int(tx2), int(ty2)]
            if clean_outer_in is not None:
                ox1_px = clean_outer_in[0] * rot_w
                oy1_px = clean_outer_in[1] * rot_h
                ox2_px = clean_outer_in[2] * rot_w
                oy2_px = clean_outer_in[3] * rot_h
                nx1 = float(np.clip((ox1_px - tx1) / float(out_w_m), 0.0, 1.0))
                ny1 = float(np.clip((oy1_px - ty1) / float(out_h_m), 0.0, 1.0))
                nx2 = float(np.clip((ox2_px - tx1) / float(out_w_m), 0.0, 1.0))
                ny2 = float(np.clip((oy2_px - ty1) / float(out_h_m), 0.0, 1.0))
                if nx2 > nx1 + 0.02 and ny2 > ny1 + 0.02:
                    out_outer_xyxy = [round(nx1, 4), round(ny1, 4), round(nx2, 4), round(ny2, 4)]
                else:
                    out_outer_xyxy = [0.0, 0.0, 1.0, 1.0]
            else:
                out_outer_xyxy = [0.0, 0.0, 1.0, 1.0]
            out_outer_xywh = rect_xyxy_to_xywh(out_outer_xyxy) or [0.0, 0.0, 1.0, 1.0]
            if req_size == "auto":
                sz_info = detect_card_size_class(out_img, front_box=(0, 0, out_img.width, out_img.height))
                eff_card_size = str(sz_info.get("effective_card_size") or "standard")
    else:
        # crop_mode == "none"
        out_img = working_img
        crop_box_px = [0, 0, rot_w, rot_h]
        out_outer_xyxy = clean_outer_in or [0.0, 0.0, 1.0, 1.0]
        out_outer_xywh = rect_xyxy_to_xywh(out_outer_xyxy) or [0.0, 0.0, 1.0, 1.0]
        if req_size == "auto":
            box_sz = (
                int(round(out_outer_xyxy[0] * rot_w)),
                int(round(out_outer_xyxy[1] * rot_h)),
                int(round(out_outer_xyxy[2] * rot_w)),
                int(round(out_outer_xyxy[3] * rot_h)),
            )
            sz_info = detect_card_size_class(out_img, front_box=box_sz)
            eff_card_size = str(sz_info.get("effective_card_size") or "standard")

    if save_to_path is not None:
        save_p = Path(save_to_path)
        if not isinstance(image_path, Image.Image) and _norm_abs_path(save_p) == _norm_abs_path(image_path):
            ensure_raw_original_backup(save_p)
        save_card_image_atomic(out_img, save_p, jpeg_quality=96)

    out_w, out_h = max(1, int(out_img.width)), max(1, int(out_img.height))
    orientation = "landscape" if out_w > out_h else "portrait"
    aspect_ratio = round(float(out_w) / float(out_h), 4)

    return {
        "success": True,
        "image": out_img,
        "source_path": source_path_str,
        "coarse_rot_deg": int(norm_coarse),
        "straighten_deg": float(applied_straighten),
        "crop_mode": mode,
        "orig_size": [orig_w, orig_h],
        "post_rot_size": [rot_w, rot_h],
        "output_size": [out_w, out_h],
        "outer_card_rect_norm": out_outer_xyxy,
        "outer_card_rect": out_outer_xywh,
        "crop_box_px": [int(v) for v in crop_box_px],
        "card_size": str(eff_card_size),
        "orientation": orientation,
        "padded": bool(padded),
        "aspect_ratio": aspect_ratio,
    }


def _extract_side_transform_state(
    side_geom: Optional[dict],
    side_bg: Optional[dict] = None,
) -> dict[str, Any]:
    """Reads persisted non-destructive transform_state for a side with backward-compatible fallback."""
    ts_raw = (side_geom or {}).get("transform_state")
    if not isinstance(ts_raw, dict):
        ts_raw = (side_bg or {}).get("transform_state")
    ts = dict(ts_raw) if isinstance(ts_raw, dict) else {}

    coarse = _normalize_coarse_rot_deg(
        ts.get("coarse_rot_deg")
        if ts.get("coarse_rot_deg") is not None
        else (side_bg or {}).get("rotation_applied_deg", 0)
    )
    try:
        straighten = float(
            ts.get("straighten_deg")
            if ts.get("straighten_deg") is not None
            else (side_bg or {}).get("micro_rotate_deg", 0.0)
        )
        if not math.isfinite(straighten):
            straighten = 0.0
    except Exception:
        straighten = 0.0

    crop_mode = str(ts.get("crop_mode") or "none").strip().lower()
    if crop_mode not in ("none", "auto", "manual"):
        crop_mode = "none"

    manual_box = _clean_norm_rect_xyxy(ts.get("manual_crop_box_norm"), allow_outside=True)
    return {
        "coarse_rot_deg": int(coarse),
        "straighten_deg": round(float(np.clip(straighten, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)), 4),
        "crop_mode": crop_mode,
        "manual_crop_box_norm": manual_box,
        "crop_box_px": ts.get("crop_box_px") if isinstance(ts.get("crop_box_px"), list) else None,
        "post_rot_size": ts.get("post_rot_size") if isinstance(ts.get("post_rot_size"), list) else None,
        "source_space": str(ts.get("source_space") or "").strip().lower() or None,
        "raw_orig_size": ts.get("raw_orig_size") if isinstance(ts.get("raw_orig_size"), list) else None,
    }


def should_use_raw_original_for_transform_state(
    working_path: Path,
    ts: Optional[dict[str, Any]],
) -> bool:
    """Returns True ONLY when a tracked transform session explicitly recorded
    `source_space == "raw_original"` matching `_Raw_Originals` dimensions and
    compatible post-`coarse_rot_deg` orientation with `working_path`.
    """
    if not isinstance(ts, dict):
        return False
    if str(ts.get("source_space") or "").strip().lower() != "raw_original":
        return False
    raw_p = resolve_existing_raw_original_path(working_path)
    if raw_p is None or not raw_p.is_file():
        return False
    try:
        with Image.open(raw_p) as rim:
            rw, rh = int(rim.width), int(rim.height)
    except Exception:
        return False

    rec_sz = ts.get("raw_orig_size")
    if isinstance(rec_sz, (list, tuple)) and len(rec_sz) == 2:
        try:
            if abs(rw - int(rec_sz[0])) > 1 or abs(rh - int(rec_sz[1])) > 1:
                return False
        except Exception:
            return False

    if working_path.is_file():
        try:
            with Image.open(working_path) as wim:
                ww, wh = int(wim.width), int(wim.height)
        except Exception:
            return False
        coarse_deg = _normalize_coarse_rot_deg(ts.get("coarse_rot_deg", 0))
        exp_w, exp_h = (rh, rw) if coarse_deg in (90, 270) else (rw, rh)
        raw_post_is_land = exp_w > exp_h * 1.05
        raw_post_is_port = exp_h > exp_w * 1.05
        work_is_land = ww > wh * 1.05
        work_is_port = wh > ww * 1.05
        if (raw_post_is_land and work_is_port) or (raw_post_is_port and work_is_land):
            return False
    return True


def _resolve_render_source_and_coarse_rot(
    working_path: Path,
    ts: dict[str, Any],
) -> tuple[Path | Image.Image, int, float]:
    """Guards against legacy raw-vs-working orientation mismatch (e.g., landscape `_Raw_Originals`
    vs portrait working image rotated externally without recording `coarse_rot_deg`).
    Returns `(source_for_render, effective_coarse_rot_deg, effective_straighten_deg)`.
    """
    raw_p = resolve_existing_raw_original_path(working_path)
    coarse_deg = _normalize_coarse_rot_deg(ts.get("coarse_rot_deg", 0))
    straighten_deg = float(ts.get("straighten_deg", 0.0))

    if raw_p is None or not raw_p.is_file() or not working_path.is_file():
        return working_path, coarse_deg, straighten_deg

    try:
        with Image.open(raw_p) as rim:
            rw, rh = int(rim.width), int(rim.height)
        with Image.open(working_path) as wim:
            ww, wh = int(wim.width), int(wim.height)
    except Exception:
        return working_path, coarse_deg, straighten_deg

    # After applying coarse_deg to raw, expected orientation is:
    exp_w, exp_h = (rh, rw) if coarse_deg in (90, 270) else (rw, rh)
    raw_post_is_land = exp_w > exp_h * 1.05
    raw_post_is_port = exp_h > exp_w * 1.05
    work_is_land = ww > wh * 1.05
    work_is_port = wh > ww * 1.05

    # If orientations conflict (legacy external 90-deg rotate without transform_state),
    # operate cleanly on the current working image so we never flip the user's card sideways.
    if (raw_post_is_land and work_is_port) or (raw_post_is_port and work_is_land):
        with Image.open(working_path) as wim:
            work_im = wim.convert("RGB")
            work_im.load()
        return work_im, 0, 0.0

    return working_path, coarse_deg, straighten_deg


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
    session_id: Optional[str] = None,
) -> dict:
    """Physically micro-rotates a card side image on disk (backing up raw original once),
    optionally mirror-rotates the opposite side by `-angle_deg` (`mirror_opposite_side=True`),
    composes non-destructively with persisted `transform_state` (`coarse_rot_deg`,
    `straighten_deg`, `crop_mode`, `manual_crop_box_norm`), resets `skew_deg` to `0.0`,
    updates `manual_geometry` & `batch_geometry_manifest.json`, and re-evaluates grading.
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

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name, include_df=True)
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
    if session_id:
        ensure_deep_dive_session_snapshot(
            session_id=session_id,
            sku=resolved["sku"],
            front_path=f_p,
            back_path=b_p,
            diag_path=diag_path,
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

    # Load existing overrides & transform_state before rendering so Straighten composes cleanly
    ov = vg._default_grading_overrides()
    if isinstance(existing_diag, dict) and isinstance(existing_diag.get("overrides"), dict):
        ov.update(existing_diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    existing_bg_all = existing_diag.get("batch_geometry") if isinstance(existing_diag, dict) and isinstance(existing_diag.get("batch_geometry"), dict) else {}

    prev_ts_primary = _extract_side_transform_state(man_geom.get(side_key), existing_bg_all.get(side_key))
    prev_ts_opp = _extract_side_transform_state(man_geom.get(opp_key), existing_bg_all.get(opp_key))

    # 1. Back up raw original once, compose non-destructively, and persist atomically
    had_raw_before_p = resolve_existing_raw_original_path(target_img_path) is not None
    use_raw_p = (not had_raw_before_p) or should_use_raw_original_for_transform_state(target_img_path, prev_ts_primary)
    ensure_raw_original_backup(target_img_path)
    if use_raw_p:
        src_primary, eff_coarse_p, eff_prev_straighten_p = _resolve_render_source_and_coarse_rot(
            target_img_path,
            prev_ts_primary,
        )
        new_straighten_p = round(
            float(np.clip(eff_prev_straighten_p + angle_val, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)),
            4,
        )
        applied_delta_p = round(new_straighten_p - eff_prev_straighten_p, 4)
        render_use_raw_p = not isinstance(src_primary, Image.Image)
        render_coarse_p = eff_coarse_p
        render_straighten_p = new_straighten_p
        src_space_p = "raw_original" if render_use_raw_p else "working_image"
    else:
        src_primary = target_img_path
        eff_coarse_p = int(prev_ts_primary["coarse_rot_deg"])
        eff_prev_straighten_p = float(prev_ts_primary["straighten_deg"])
        new_straighten_p = round(
            float(np.clip(eff_prev_straighten_p + angle_val, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)),
            4,
        )
        applied_delta_p = round(new_straighten_p - eff_prev_straighten_p, 4)
        render_use_raw_p = False
        render_coarse_p = 0
        render_straighten_p = applied_delta_p
        src_space_p = "working_image"

    eff_crop_mode_p = "auto" if apply_uniform_crop else prev_ts_primary["crop_mode"]
    outer_xyxy_p = rect_xywh_to_xyxy(outer_r) if (outer_r is not None and eff_crop_mode_p == "auto" and prev_ts_primary["crop_mode"] == "none") else None

    if recrop:
        render_p = render_non_destructive_card_transform(
            src_primary,
            coarse_rot_deg=render_coarse_p,
            straighten_deg=render_straighten_p,
            crop_mode=eff_crop_mode_p,
            manual_crop_box_norm=prev_ts_primary.get("manual_crop_box_norm") if eff_crop_mode_p == "manual" else None,
            outer_card_rect_norm=outer_xyxy_p,
            pad_edge_rotations=True,
            card_size=card_size,
            use_raw_original=render_use_raw_p,
        )
        rotated_img = render_p["image"]
        rot_meta = {
            "requested_angle_deg": angle_val,
            "applied_angle_deg": applied_delta_p,
            "cumulative_straighten_deg": new_straighten_p,
            "coarse_rot_deg": int(eff_coarse_p),
            "crop_mode": render_p["crop_mode"],
            "rotated": bool(abs(applied_delta_p) >= 1e-4),
            "recropped": True,
            "orig_size": render_p["orig_size"],
            "output_size": render_p["output_size"],
            "crop_box": render_p["crop_box_px"],
        }
        if eff_crop_mode_p == "auto":
            rot_meta["uniform_crop"] = {
                "card_size": render_p["card_size"],
                "orientation": render_p["orientation"],
                "outer_card_rect": render_p["outer_card_rect"],
                "outer_card_rect_norm": render_p["outer_card_rect_norm"],
                "crop_box_px": render_p["crop_box_px"],
                "output_size": render_p["output_size"],
                "padded": render_p["padded"],
            }
            if outer_r is None:
                outer_r = list(render_p["outer_card_rect"])
        new_ts_primary = {
            "coarse_rot_deg": int(eff_coarse_p),
            "straighten_deg": float(new_straighten_p),
            "crop_mode": str(render_p["crop_mode"]),
            "manual_crop_box_norm": prev_ts_primary.get("manual_crop_box_norm") if eff_crop_mode_p == "manual" else None,
            "crop_box_px": list(render_p["crop_box_px"]),
            "post_rot_size": list(render_p["post_rot_size"]),
            "source_space": src_space_p,
            "raw_orig_size": list(render_p["orig_size"]) if src_space_p == "raw_original" else prev_ts_primary.get("raw_orig_size"),
        }
    else:
        with Image.open(target_img_path) as src_im:
            rotated_img, rot_meta = micro_rotate_card_image(src_im, angle_val, recrop=False)
        if apply_uniform_crop:
            rotated_img, crop_meta_primary = apply_uniform_card_crop(
                rotated_img,
                card_size=card_size,
                outer_card_rect=outer_r,
            )
            rot_meta["uniform_crop"] = crop_meta_primary
            if outer_r is None:
                outer_r = crop_meta_primary.get("outer_card_rect")
        new_ts_primary = {
            "coarse_rot_deg": int(eff_coarse_p),
            "straighten_deg": float(new_straighten_p),
            "crop_mode": eff_crop_mode_p,
            "manual_crop_box_norm": prev_ts_primary.get("manual_crop_box_norm") if eff_crop_mode_p == "manual" else None,
            "crop_box_px": [0, 0, int(rotated_img.width), int(rotated_img.height)],
            "post_rot_size": [int(rotated_img.width), int(rotated_img.height)],
            "source_space": "working_image",
        }

    save_card_image_atomic(rotated_img, target_img_path, jpeg_quality=96)
    image_cache_bust = int(time.time() * 1000)

    # 1b. Linked mirror rotation of opposite side by -angle_val when distinct file exists
    mirrored = False
    mirrored_side: Optional[str] = None
    mirrored_angle_deg: float = 0.0
    opp_rot_meta: Optional[dict] = None
    opp_rot_size: Optional[tuple[int, int]] = None
    new_ts_opp: Optional[dict[str, Any]] = None
    has_distinct_opp = (
        opp_img_path is not None
        and opp_img_path.exists()
        and opp_img_path.resolve() != target_img_path.resolve()
    )
    if bool(mirror_opposite_side) and has_distinct_opp and abs(angle_val) >= 1e-4:
        had_raw_before_o = resolve_existing_raw_original_path(opp_img_path) is not None
        use_raw_o = (not had_raw_before_o) or should_use_raw_original_for_transform_state(opp_img_path, prev_ts_opp)
        ensure_raw_original_backup(opp_img_path)
        if use_raw_o:
            src_opp, eff_coarse_o, eff_prev_straighten_o = _resolve_render_source_and_coarse_rot(
                opp_img_path,
                prev_ts_opp,
            )
            new_straighten_o = round(
                float(np.clip(eff_prev_straighten_o - angle_val, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)),
                4,
            )
            applied_delta_o = round(new_straighten_o - eff_prev_straighten_o, 4)
            render_use_raw_o = not isinstance(src_opp, Image.Image)
            render_coarse_o = eff_coarse_o
            render_straighten_o = new_straighten_o
            src_space_o = "raw_original" if render_use_raw_o else "working_image"
        else:
            src_opp = opp_img_path
            eff_coarse_o = int(prev_ts_opp["coarse_rot_deg"])
            eff_prev_straighten_o = float(prev_ts_opp["straighten_deg"])
            new_straighten_o = round(
                float(np.clip(eff_prev_straighten_o - angle_val, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)),
                4,
            )
            applied_delta_o = round(new_straighten_o - eff_prev_straighten_o, 4)
            render_use_raw_o = False
            render_coarse_o = 0
            render_straighten_o = applied_delta_o
            src_space_o = "working_image"

        eff_crop_mode_o = "auto" if apply_uniform_crop else prev_ts_opp["crop_mode"]
        if recrop:
            render_o = render_non_destructive_card_transform(
                src_opp,
                coarse_rot_deg=render_coarse_o,
                straighten_deg=render_straighten_o,
                crop_mode=eff_crop_mode_o,
                manual_crop_box_norm=prev_ts_opp.get("manual_crop_box_norm") if eff_crop_mode_o == "manual" else None,
                pad_edge_rotations=True,
                card_size=card_size,
                use_raw_original=render_use_raw_o,
            )
            opp_rotated_img = render_o["image"]
            opp_rot_meta = {
                "requested_angle_deg": -angle_val,
                "applied_angle_deg": applied_delta_o,
                "cumulative_straighten_deg": new_straighten_o,
                "coarse_rot_deg": int(eff_coarse_o),
                "crop_mode": render_o["crop_mode"],
                "rotated": bool(abs(applied_delta_o) >= 1e-4),
                "recropped": True,
                "orig_size": render_o["orig_size"],
                "output_size": render_o["output_size"],
            }
            new_ts_opp = {
                "coarse_rot_deg": int(eff_coarse_o),
                "straighten_deg": float(new_straighten_o),
                "crop_mode": str(render_o["crop_mode"]),
                "manual_crop_box_norm": prev_ts_opp.get("manual_crop_box_norm") if eff_crop_mode_o == "manual" else None,
                "crop_box_px": list(render_o["crop_box_px"]),
                "post_rot_size": list(render_o["post_rot_size"]),
                "source_space": src_space_o,
                "raw_orig_size": list(render_o["orig_size"]) if src_space_o == "raw_original" else prev_ts_opp.get("raw_orig_size"),
            }
        else:
            with Image.open(opp_img_path) as opp_im:
                opp_rotated_img, opp_rot_meta = micro_rotate_card_image(opp_im, -angle_val, recrop=False)
            if apply_uniform_crop:
                opp_rotated_img, opp_crop_meta = apply_uniform_card_crop(
                    opp_rotated_img,
                    card_size=card_size,
                )
                opp_rot_meta["uniform_crop"] = opp_crop_meta
            new_ts_opp = {
                "coarse_rot_deg": int(eff_coarse_o),
                "straighten_deg": float(new_straighten_o),
                "crop_mode": eff_crop_mode_o,
                "manual_crop_box_norm": prev_ts_opp.get("manual_crop_box_norm") if eff_crop_mode_o == "manual" else None,
                "crop_box_px": [0, 0, int(opp_rotated_img.width), int(opp_rotated_img.height)],
                "post_rot_size": [int(opp_rotated_img.width), int(opp_rotated_img.height)],
                "source_space": "working_image",
            }
        save_card_image_atomic(opp_rotated_img, opp_img_path, jpeg_quality=96)
        opp_rot_size = (int(opp_rotated_img.width), int(opp_rotated_img.height))
        mirrored = True
        mirrored_side = opp_label
        mirrored_angle_deg = float(opp_rot_meta["applied_angle_deg"])

    front_cache_bust = image_cache_bust if (side_key == "front" or (mirrored and opp_key == "front")) else 0
    back_cache_bust = image_cache_bust if (side_key == "back" or (mirrored and opp_key == "back")) else 0

    # 2. Update overrides.manual_geometry (always setting skew_deg=0.0 since image is now level)
    side_geom = dict(man_geom.get(side_key) or {})
    side_geom["skew_deg"] = 0.0
    side_geom["transform_state"] = new_ts_primary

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
        if new_ts_opp is not None:
            opp_geom["transform_state"] = new_ts_opp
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
    session_id: Optional[str] = None,
) -> dict:
    """Applies a uniform revertible crop (5.5% default margin) to a card's Front, Back,
    or Both sides. Backs up raw originals once into `_Raw_Originals/` and composes
    non-destructively via `render_non_destructive_card_transform` so prior `coarse_rot_deg`
    and `straighten_deg` edits are strictly preserved with zero aspect distortion.
    """
    from Core.database import save_inventory_df
    import Core.vision_grader as vg

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name, include_df=True)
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
    if session_id:
        ensure_deep_dive_session_snapshot(
            session_id=session_id,
            sku=resolved["sku"],
            front_path=f_p,
            back_path=b_p,
            diag_path=diag_path,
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
    existing_bg_all = diag_mut.get("batch_geometry") if isinstance(diag_mut.get("batch_geometry"), dict) else {}

    explicit_outer = _clean_norm_rect(outer_card_rect)
    crop_metas: dict[str, dict] = {}
    cropped_sides: list[str] = []

    for sk, sp in valid_sides:
        had_raw_before_c = resolve_existing_raw_original_path(sp) is not None
        prev_ts = _extract_side_transform_state(man_geom.get(sk), existing_bg_all.get(sk))
        use_raw_c = (not had_raw_before_c) or should_use_raw_original_for_transform_state(sp, prev_ts)
        ensure_raw_original_backup(sp)
        if use_raw_c:
            src_for_render, eff_coarse, eff_straighten = _resolve_render_source_and_coarse_rot(sp, prev_ts)
            render_use_raw_c = not isinstance(src_for_render, Image.Image)
            render_coarse_c = eff_coarse
            render_straighten_c = eff_straighten
            src_space_c = "raw_original" if render_use_raw_c else "working_image"
        else:
            src_for_render = sp
            eff_coarse = int(prev_ts["coarse_rot_deg"])
            eff_straighten = float(prev_ts["straighten_deg"])
            render_use_raw_c = False
            render_coarse_c = 0
            render_straighten_c = 0.0
            src_space_c = "working_image"

        # Project explicit_outer (measured on current working image) safely into post-rotation raw space
        side_outer_xyxy: Optional[list[float]] = None
        if explicit_outer is not None and (len(valid_sides) == 1 or side_norm == sk):
            try:
                with Image.open(sp) as wim:
                    ww, wh = max(1, int(wim.width)), max(1, int(wim.height))
                if not render_use_raw_c or prev_ts["crop_mode"] == "none" or isinstance(src_for_render, Image.Image):
                    side_outer_xyxy = rect_xywh_to_xyxy(explicit_outer)
                elif (
                    isinstance(prev_ts.get("crop_box_px"), list)
                    and len(prev_ts["crop_box_px"]) == 4
                    and isinstance(prev_ts.get("post_rot_size"), list)
                    and len(prev_ts["post_rot_size"]) == 2
                ):
                    cbx1, cby1, cbx2, cby2 = [float(v) for v in prev_ts["crop_box_px"]]
                    prw, prh = max(1.0, float(prev_ts["post_rot_size"][0])), max(1.0, float(prev_ts["post_rot_size"][1]))
                    cw_prev = max(1.0, cbx2 - cbx1)
                    ch_prev = max(1.0, cby2 - cby1)
                    ox, oy, ow, oh = explicit_outer
                    rx1 = (cbx1 + ox * cw_prev) / prw
                    ry1 = (cby1 + oy * ch_prev) / prh
                    rx2 = (cbx1 + (ox + ow) * cw_prev) / prw
                    ry2 = (cby1 + (oy + oh) * ch_prev) / prh
                    side_outer_xyxy = _clean_norm_rect_xyxy([rx1, ry1, rx2, ry2], allow_outside=False)
                else:
                    # Unknown prior crop mapping; let fresh detection run on post-rotation frame
                    side_outer_xyxy = None
            except Exception:
                side_outer_xyxy = None

        render_res = render_non_destructive_card_transform(
            src_for_render,
            coarse_rot_deg=render_coarse_c,
            straighten_deg=render_straighten_c,
            crop_mode="auto",
            outer_card_rect_norm=side_outer_xyxy,
            margin_ratio=margin_ratio,
            pad_edge_rotations=True,
            card_size=card_size,
            use_raw_original=render_use_raw_c,
        )
        cropped_img = render_res["image"]
        c_meta = {
            "card_size": render_res["card_size"],
            "orientation": render_res["orientation"],
            "margin_ratio": round(float(margin_ratio), 4),
            "crop_box_px": list(render_res["crop_box_px"]),
            "orig_size": list(render_res["orig_size"]),
            "output_size": list(render_res["output_size"]),
            "outer_card_rect": list(render_res["outer_card_rect"]),
            "outer_card_rect_norm": list(render_res["outer_card_rect_norm"]),
            "padded": bool(render_res["padded"]),
            "coarse_rot_deg": int(eff_coarse),
            "straighten_deg": float(eff_straighten),
            "aspect_ratio": float(render_res["aspect_ratio"]),
        }
        save_card_image_atomic(cropped_img, sp, jpeg_quality=96)
        crop_metas[sk] = c_meta
        cropped_sides.append(sk)

        sg = dict(man_geom.get(sk) or {})
        sg["outer_card_rect"] = list(c_meta["outer_card_rect"])
        sg["card_format"] = c_meta["card_size"]
        sg["transform_state"] = {
            "coarse_rot_deg": int(eff_coarse),
            "straighten_deg": float(eff_straighten),
            "crop_mode": "auto",
            "manual_crop_box_norm": None,
            "crop_box_px": list(render_res["crop_box_px"]),
            "post_rot_size": list(render_res["post_rot_size"]),
            "source_space": src_space_c,
            "raw_orig_size": list(render_res["orig_size"]) if src_space_c == "raw_original" else prev_ts.get("raw_orig_size"),
        }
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
    session_id: Optional[str] = None,
) -> dict:
    """Restores a card's Front, Back, or Both working images from sibling `_Raw_Originals/`
    while keeping the raw backup intact, clears stale manual geometry & transform_state for
    reverted side(s), and refreshes diagnostics + manifest/inventory rows.
    """
    from Core.database import save_inventory_df
    import Core.vision_grader as vg

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name, include_df=True)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p: Optional[Path] = resolved["front_path"]
    b_p: Optional[Path] = resolved["back_path"]

    eff_f_p = f_p or b_p
    eff_b_p = b_p or f_p
    diag_path = vg.get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (eff_f_p.name if eff_f_p else "")),
    )
    if session_id:
        ensure_deep_dive_session_snapshot(
            session_id=session_id,
            sku=resolved["sku"],
            front_path=f_p,
            back_path=b_p,
            diag_path=diag_path,
        )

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
        sg.pop("transform_state", None)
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
