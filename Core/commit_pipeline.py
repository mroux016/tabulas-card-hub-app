from __future__ import annotations
# ==============================================================================
# Core/commit_pipeline.py - TWO-PHASE NON-BLOCKING BATCH COMMIT ENGINE
# ==============================================================================
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd

import Core.config as _cfg
import Core.database as _db


def _resolve_runtime_paths() -> dict[str, Path]:
    """
    Resolves canonical 3-drive paths dynamically at call time so both production
    env overrides and pytest monkeypatches on `Core.config` / `Core.database` apply cleanly.
    """
    cfg_base = Path(_cfg.get_live_base_dir())
    cfg_set_lib = Path(_cfg.get_live_set_library_root())
    cfg_archive = Path(_cfg.get_live_archive_dir())

    init_b = getattr(_cfg, "_INITIAL_BASE_DIR", Path("__none__"))
    init_sl = getattr(_cfg, "_INITIAL_SET_LIBRARY_ROOT", Path("__none__"))

    db_batches = Path(getattr(_db, "BATCHES_DIR", _cfg.get_live_batches_dir()))
    batches_dir = (
        db_batches
        if db_batches not in (init_sl / "Unprocessed_Cards" / "Batches", init_b / "Inventory" / "Batches")
        else _cfg.get_live_batches_dir()
    )

    db_rev = Path(getattr(_db, "REVIEWED_CARDS_DIR", _cfg.get_live_reviewed_cards_dir()))
    reviewed_dir = (
        db_rev
        if db_rev not in (init_sl / "_My_Collection", init_b / "_Cards")
        else _cfg.get_live_reviewed_cards_dir()
    )

    db_in = Path(getattr(_db, "INPUT_PATH", _cfg.get_live_input_path()))
    input_path = (
        db_in
        if db_in not in (init_sl / "Unprocessed_Cards" / "Incoming_Scans", init_b / "Incoming_Scans")
        else _cfg.get_live_input_path()
    )

    db_fb = Path(getattr(_db, "FALLBACK_SCAN_PATH", _cfg.get_live_fallback_scan_path()))
    fallback_scan_path = (
        db_fb
        if db_fb != (init_b / "Raw_Scans")
        else _cfg.get_live_fallback_scan_path()
    )

    inventory_file = _db.get_live_inventory_csv_path() if hasattr(_db, "get_live_inventory_csv_path") else _cfg.get_live_inventory_file()

    archive_scan_path = Path(getattr(_db, "ARCHIVE_SCAN_PATH", getattr(_cfg, "ARCHIVE_SCAN_PATH", cfg_archive / "Raw_Scans")))
    processed_archive_dir = Path(getattr(_db, "PROCESSED_ARCHIVE_DIR", getattr(_cfg, "PROCESSED_ARCHIVE_DIR", cfg_archive / "Committed_Batches")))
    if cfg_archive != _cfg._INITIAL_ARCHIVE_DIR:
        if archive_scan_path == _cfg._INITIAL_ARCHIVE_DIR / "Raw_Scans":
            archive_scan_path = cfg_archive / "Raw_Scans"
        if processed_archive_dir == _cfg._INITIAL_ARCHIVE_DIR / "Committed_Batches":
            processed_archive_dir = cfg_archive / "Committed_Batches"

    cache_dir = Path(getattr(_db, "CACHE_DIR", getattr(_cfg, "CACHE_DIR", cfg_base / "Cache")))
    if cfg_base != _cfg._INITIAL_BASE_DIR and cache_dir == _cfg._INITIAL_BASE_DIR / "Cache":
        cache_dir = cfg_base / "Cache"
    cache_dir = _cfg.resolve_sandbox_write_path(cache_dir)
    cache_system_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", cache_dir / "System"))
    if cache_dir != _cfg._INITIAL_BASE_DIR / "Cache" and cache_system_dir == _cfg._INITIAL_BASE_DIR / "Cache" / "System":
        cache_system_dir = cache_dir / "System"
    cache_system_dir = _cfg.resolve_sandbox_write_path(cache_system_dir)

    logs_dir = Path(getattr(_db, "LOGS_DIR", getattr(_cfg, "LOGS_DIR", cache_system_dir)))
    if cfg_base != _cfg._INITIAL_BASE_DIR and logs_dir == _cfg._INITIAL_BASE_DIR / "Cache" / "System":
        logs_dir = cache_system_dir

    return {
        "base_dir": cfg_base,
        "set_lib_dir": cfg_set_lib,
        "archive_dir": cfg_archive,
        "batches_dir": batches_dir,
        "reviewed_dir": reviewed_dir,
        "input_path": input_path,
        "fallback_scan_path": fallback_scan_path,
        "archive_scan_path": archive_scan_path,
        "processed_archive_dir": processed_archive_dir,
        "inventory_file": inventory_file,
        "cache_dir": cache_dir,
        "cache_system_dir": cache_system_dir,
        "logs_dir": logs_dir,
    }


def _is_pid_alive(pid: int) -> bool:
    try:
        pid_i = int(pid or 0)
        if pid_i <= 0:
            return False
        return bool(_cfg._is_lock_holder_pid_alive(pid_i))
    except Exception:
        return False


def _read_lock_file_meta(lock_path: Path) -> tuple[int, float, bool]:
    """Extracts `(pid, mtime, queue_managed)` from a JSON or plain-text `.lock` file."""
    try:
        mtime = float(lock_path.stat().st_mtime)
    except Exception:
        mtime = 0.0
    try:
        raw = lock_path.read_text(encoding="utf-8-sig", errors="ignore").strip()
    except Exception:
        return 0, mtime, False
    if not raw:
        return 0, mtime, False
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                pid_val = int(obj.get("pid") or obj.get("worker_pid") or 0)
                q_managed = bool(obj.get("queue_managed", False))
                return pid_val, mtime, q_managed
        except Exception:
            pass
    m_pid = re.match(r"^\s*(\d+)", raw)
    if m_pid:
        try:
            return int(m_pid.group(1)), mtime, False
        except Exception:
            pass
    return 0, mtime, False


def _read_lock_file_pid(lock_path: Path) -> tuple[int, float]:
    """Extracts `(pid, mtime)` from a JSON or plain-text `.lock` file."""
    pid_val, mtime, _ = _read_lock_file_meta(lock_path)
    return pid_val, mtime


def _lane_state_references_batch(state: dict, batch_name: str, batch_dir: Path) -> bool:
    bn_low = str(batch_name or "").strip().lower()
    if not bn_low:
        return False
    bdir_low = str(batch_dir).replace("\\", "/").lower()

    payload = state.get("payload") if isinstance(state.get("payload"), dict) else {}
    exact_candidates: list[str] = []
    for src in (state, payload):
        for k in ("batch_name", "sub_label", "folder_name", "source_batch"):
            v = str(src.get(k) or "").strip().lower()
            if v:
                exact_candidates.append(v)
        b_list = src.get("batch_names")
        if isinstance(b_list, list):
            for item in b_list:
                iv = str(item or "").strip().lower()
                if iv:
                    exact_candidates.append(iv)
        for pk in ("batch_dir", "source_folder", "out_dir"):
            pv = str(src.get(pk) or "").strip().replace("\\", "/").lower()
            if pv:
                if pv == bdir_low or pv.endswith("/" + bn_low):
                    return True
                exact_candidates.append(Path(pv).name.lower())

    if bn_low in exact_candidates:
        return True

    tok_pat = re.compile(rf"(?:^|[\s:/\\\[\(\"'•|]){re.escape(bn_low)}(?:$|[\s:/\\\]\)\"'•|])")
    for k in ("active_set_name", "title", "current_item"):
        tv = str(state.get(k) or "").strip().lower()
        if tv and tok_pat.search(tv):
            return True
    return False


def check_active_scan_locks(
    batch_names: list[str],
    batches_dir: Optional[Path] = None,
    state_dirs: Optional[list[Path]] = None,
) -> dict[str, str]:
    """
    Checks BOTH `<batch_dir>/.batch_processing.lock` (plus `.batch_worker.lock.json`)
    AND active lane state JSONs (`slot_1..slot_8` in `LOGS_DIR` / `CACHE_SYSTEM_DIR`)
    for any active (`RUNNING` / `PAUSED`) `scan_ingest` worker referencing `batch_names`.
    Returns `{batch_name: reason}` for every locked batch.
    """
    paths = _resolve_runtime_paths()
    eff_batches_dir = Path(batches_dir) if batches_dir is not None else paths["batches_dir"]
    cand_state_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for d in (state_dirs or [paths["logs_dir"], paths["cache_system_dir"], paths["base_dir"] / "Cache" / "System", paths["base_dir"] / "Logs"]):
        if d is None:
            continue
        dp = Path(d)
        try:
            dr = dp.resolve()
        except Exception:
            dr = dp
        if dr not in seen_dirs and dp.exists() and dp.is_dir():
            seen_dirs.add(dr)
            cand_state_dirs.append(dp)

    locked: dict[str, str] = {}
    now_ep = time.time()

    get_locked_scan_batches_fn = None
    try:
        from Core.global_scan_queue import get_locked_scan_batches as _get_locked_scan_batches

        get_locked_scan_batches_fn = _get_locked_scan_batches
    except Exception:
        get_locked_scan_batches_fn = None

    def _query_queue_locks(names: list[str]) -> dict[str, str]:
        if get_locked_scan_batches_fn is None or not names:
            return {}
        try:
            res = get_locked_scan_batches_fn(list(names))
            if isinstance(res, dict):
                return {str(k): str(v or "Active global scan queue lock") for k, v in res.items() if k}
            if isinstance(res, (list, tuple, set)):
                return {str(k): "Active global scan queue lock" for k in res if k}
        except Exception:
            pass
        return {}

    # 0. Global SQLite Scan Queue locks (authoritative when present)
    for q_bn, q_reason in _query_queue_locks(list(batch_names)).items():
        if q_bn in batch_names and q_bn not in locked:
            locked[q_bn] = q_reason

    # 1. Per-batch lockfiles (.batch_processing.lock and .batch_worker.lock.json)
    for bn in batch_names:
        if bn in locked:
            continue
        bdir = eff_batches_dir / bn
        for lock_name in (".batch_processing.lock", ".batch_worker.lock.json"):
            lp = bdir / lock_name
            if not lp.is_file():
                continue
            pid_val, mtime_val, is_queue_managed = _read_lock_file_meta(lp)
            if is_queue_managed and get_locked_scan_batches_fn is not None:
                q_single = _query_queue_locks([bn])
                if bn in q_single:
                    locked[bn] = q_single[bn]
                    break
                # Queue already marked batch READY_FOR_REVIEW / unlocked
                continue
            if pid_val > 0 and _is_pid_alive(pid_val):
                locked[bn] = f"Active scan_ingest lockfile {lock_name} held by live PID {pid_val}"
                break
            if pid_val == 0 and mtime_val > 0 and (now_ep - mtime_val) < 300.0:
                locked[bn] = f"Active scan_ingest lockfile {lock_name} (recent)"
                break

    # 2. Active slot_1..slot_8 state JSONs
    slot_files: list[Path] = []
    for sd in cand_state_dirs:
        for slot_idx in range(1, 9):
            for pat in (f"job_state_slot_{slot_idx}.json", f"slot_{slot_idx}.json"):
                fp = sd / pat
                if fp.is_file():
                    slot_files.append(fp)
            try:
                for p_fp in sd.glob(f"job_state_slot_{slot_idx}__p*.json"):
                    if p_fp.is_file():
                        slot_files.append(p_fp)
            except Exception:
                pass

    for sf in slot_files:
        try:
            raw_txt = sf.read_text(encoding="utf-8-sig", errors="ignore").strip()
            if not raw_txt:
                continue
            st = json.loads(raw_txt)
        except Exception:
            continue
        if not isinstance(st, dict):
            continue

        status_up = str(st.get("status") or "").strip().upper()
        job_type = str(st.get("job_type") or "").strip().lower()
        if status_up not in ("RUNNING", "PAUSED") or job_type != "scan_ingest":
            continue

        pid_val = int(st.get("pid") or 0)
        if pid_val > 0 and not _is_pid_alive(pid_val):
            s_ep = float(st.get("start_epoch") or 0.0)
            upd_ep = float(st.get("updated_epoch") or s_ep)
            if (now_ep - max(s_ep, upd_ep)) >= 20.0:
                continue

        payload_dict = st.get("payload") if isinstance(st.get("payload"), dict) else {}
        slot_queue_managed = bool(st.get("queue_managed", False) or payload_dict.get("queue_managed", False))

        for bn in batch_names:
            if bn in locked:
                continue
            if _lane_state_references_batch(st, bn, eff_batches_dir / bn):
                if slot_queue_managed and get_locked_scan_batches_fn is not None:
                    q_single = _query_queue_locks([bn])
                    if bn in q_single:
                        locked[bn] = q_single[bn]
                    continue
                locked[bn] = f"Active scan_ingest worker in {sf.name} (status={status_up}, pid={pid_val})"

    return locked


def _load_json_dict(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _load_committed_skus(batch_dir: Path) -> set[str]:
    cp = Path(batch_dir) / ".committed_skus.json"
    if not cp.is_file():
        return set()
    try:
        raw = json.loads(cp.read_text(encoding="utf-8-sig"))
        if isinstance(raw, list):
            return {str(x).strip() for x in raw if str(x or "").strip()}
        if isinstance(raw, dict):
            items = raw.get("skus") or raw.get("committed_skus") or []
            if isinstance(items, list):
                return {str(x).strip() for x in items if str(x or "").strip()}
    except Exception:
        pass
    return set()


def _save_committed_skus(batch_dir: Path, skus: set[str]) -> None:
    cp = Path(batch_dir) / ".committed_skus.json"
    payload = {
        "skus": sorted(s for s in skus if s),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _cfg.atomic_write_text(cp, json.dumps(payload, indent=2), encoding="utf-8")


def _extract_image_ext(path_or_name: str, default: str = ".jpg") -> str:
    ext = Path(str(path_or_name or "").strip()).suffix.lower()
    if ext in (".png", ".jpg", ".jpeg"):
        return ext
    return default


def _is_path_under_dir(child: Path, parent: Path) -> bool:
    try:
        return Path(child).resolve().is_relative_to(Path(parent).resolve())
    except Exception:
        return False


def _materialize_card_image(
    src_path: Optional[Path],
    dst_path: Path,
    *,
    rotation_cw: int = 0,
    move_file: bool = True,
    preserve_source_for_archive: bool = False,
) -> bool:
    """
    Materializes a card image into `_My_Collection/<Set>/`:
      - Applies 90/180/270° CW rotation cleanly if `rotation_cw` is non-zero.
      - Uses fast `os.replace` on the same filesystem whenever moving directly (`move_file=True`
        and not preserving raw source for Phase 2 archival).
      - Preserves source intact (`shutil.copy2` or rotated save) when `move_file=False`
        or `preserve_source_for_archive=True`.
    """
    if src_path is None:
        return False
    src_p = Path(src_path)
    if not src_p.is_file():
        return False

    dst_p = Path(dst_path)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    rot_norm = int(rotation_cw or 0) % 360

    try:
        if src_p.resolve() == dst_p.resolve() and rot_norm == 0:
            if os.name == "nt" and src_p.name != dst_p.name and src_p.parent.resolve() == dst_p.parent.resolve():
                return _cfg.case_safe_rename_path(src_p, dst_p)
            return True
    except Exception:
        pass

    needs_pil_reencode = (rot_norm in (90, 180, 270)) or (
        src_p.suffix.lower() != dst_p.suffix.lower()
        and (src_p.suffix.lower() == ".webp" or dst_p.suffix.lower() in (".png", ".jpg", ".jpeg"))
    )
    if needs_pil_reencode:
        from PIL import Image, ImageOps

        transpose_map = {
            90: Image.Transpose.ROTATE_270,
            180: Image.Transpose.ROTATE_180,
            270: Image.Transpose.ROTATE_90,
        }
        with Image.open(src_p) as raw_im:
            im = ImageOps.exif_transpose(raw_im)
            rotated = im.transpose(transpose_map[rot_norm]) if rot_norm in transpose_map else im.copy()
            if dst_p.suffix.lower() in (".jpg", ".jpeg") and rotated.mode != "RGB":
                rotated = rotated.convert("RGB")
            fmt = "PNG" if dst_p.suffix.lower() == ".png" else "JPEG"
            save_kw = {"quality": 95} if fmt == "JPEG" else {}
            _cfg.atomic_write_bytes(dst_p, lambda tmp_p: rotated.save(tmp_p, format=fmt, **save_kw))
        if move_file and not preserve_source_for_archive:
            try:
                src_p.unlink(missing_ok=True)
            except Exception:
                pass
        return True

    if move_file and not preserve_source_for_archive:
        ok_mv, _, _ = _cfg.fast_atomic_move_dir_or_file(
            src_p,
            dst_p,
            merge_if_exists=False,
            collision_safe_rename=False,
            retries=3,
        )
        return bool(ok_mv)

    # Non-destructive copy (preserving raw original in Incoming_Scans for Phase 2 archive or move_images=False)
    try:
        tmp_dst = dst_p.with_name(f"{dst_p.name}.{os.getpid()}.tmp")
        shutil.copy2(str(src_p), str(tmp_dst))
        os.replace(str(tmp_dst), str(dst_p))
        return True
    except Exception:
        try:
            shutil.copy2(str(src_p), str(dst_p))
            return True
        except Exception:
            return False


def _resolve_batch_card_sources(
    batch_dir: Path,
    row: dict,
    meta_entry: dict,
    input_path: Path,
    fallback_scan_path: Path,
) -> dict[str, Any]:
    """
    Resolves source paths, rotations, and preservation flags for Front, Back, and Corners
    across Stage-1 Fast ID batches, Guided Review deferred renames/swaps, and legacy batches.
    """
    old_f = str(row.get("Front_File") or "").strip()
    old_b = str(row.get("Back_File") or "").strip()
    old_c = str(row.get("Corners_File") or "").strip()

    disk_f = (batch_dir / old_f) if old_f and (batch_dir / old_f).is_file() else None
    disk_b = (batch_dir / old_b) if old_b and (batch_dir / old_b).is_file() else None
    disk_c = (batch_dir / old_c) if old_c and (batch_dir / old_c).is_file() else None

    raw_f_str = str(meta_entry.get("raw_front_path") or "").strip()
    raw_b_str = str(meta_entry.get("raw_back_path") or "").strip()
    raw_f = Path(raw_f_str) if raw_f_str and Path(raw_f_str).is_file() else None
    raw_b = Path(raw_b_str) if raw_b_str and Path(raw_b_str).is_file() else None

    live_arc_dirs: list[Path] = [_cfg.get_live_archive_dir()]
    try:
        for leg_a in _cfg.get_legacy_archive_fallback_dirs():
            if leg_a not in live_arc_dirs:
                live_arc_dirs.append(Path(leg_a))
    except Exception:
        pass

    def _find_archived_raw_scan(raw_s: str) -> Optional[Path]:
        if not raw_s:
            return None
        rp = Path(raw_s)
        r_name = rp.name
        if not r_name:
            return None
        batch_hints: list[str] = []
        for bh in (
            rp.parent.name,
            str(meta_entry.get("original_batch") or ""),
            str(meta_entry.get("batch_name") or ""),
            str(row.get("Original_Batch") or ""),
            str(row.get("Source_Batch") or ""),
            batch_dir.name,
        ):
            bh_c = bh.strip()
            if bh_c:
                for v_bh in (bh_c, bh_c.replace("_", " "), bh_c.replace(" ", "_"), _cfg.sanitize_filename_part(bh_c)):
                    if v_bh and v_bh not in batch_hints:
                        batch_hints.append(v_bh)
        for arc_root in live_arc_dirs:
            rs_root = arc_root / "Raw_Scans"
            if not rs_root.is_dir():
                continue
            for bh in batch_hints:
                cand_a = rs_root / bh / r_name
                if cand_a.is_file():
                    return cand_a
        return None

    if disk_f is None and raw_f is None and raw_f_str:
        raw_f = _find_archived_raw_scan(raw_f_str)
    if disk_b is None and raw_b is None and raw_b_str:
        raw_b = _find_archived_raw_scan(raw_b_str)

    is_stage1 = bool(meta_entry.get("fast_id_only", False)) or (disk_f is None and raw_f is not None)
    pending_rename = bool(meta_entry.get("pending_rename", False))
    is_swapped = bool(meta_entry.get("is_fb_swapped", False))

    if raw_f is not None and (disk_f is None or _is_path_under_dir(raw_f, batch_dir) or is_stage1):
        src_f = raw_f
    elif disk_f is not None and disk_b is not None and raw_f is None and pending_rename and is_swapped:
        # Fallback if a legacy batch flagged swap without writing raw_front_path
        src_f = disk_b
    else:
        src_f = disk_f or raw_f

    if raw_b is not None and (disk_b is None or _is_path_under_dir(raw_b, batch_dir) or is_stage1):
        src_b = raw_b
    elif disk_f is not None and disk_b is not None and raw_b is None and pending_rename and is_swapped:
        src_b = disk_f
    else:
        src_b = disk_b or raw_b

    # Last-resort fallback for Stage-1 preview-only parked cards whose raw scans are unavailable:
    # materialize from `_previews/<sku>_F.webp` / `_B.webp` (already upright-rotated during Stage 1 -> rot=0)
    used_preview_f = False
    used_preview_b = False
    sku_hint = str(row.get("SKU") or meta_entry.get("sku") or "").strip()
    if src_f is None:
        pf_rel = str(meta_entry.get("preview_f_path") or (f"_previews/{sku_hint}_F.webp" if sku_hint else "")).strip()
        if pf_rel:
            pf_cand = Path(pf_rel) if Path(pf_rel).is_absolute() else (batch_dir / pf_rel)
            if pf_cand.is_file():
                src_f = pf_cand
                used_preview_f = True
    if src_b is None:
        pb_rel = str(meta_entry.get("preview_b_path") or (f"_previews/{sku_hint}_B.webp" if sku_hint else "")).strip()
        if pb_rel:
            pb_cand = Path(pb_rel) if Path(pb_rel).is_absolute() else (batch_dir / pb_rel)
            if pb_cand.is_file():
                src_b = pb_cand
                used_preview_b = True

    def _should_preserve_raw(src_p: Optional[Path], legacy_fn: str) -> bool:
        if src_p is None:
            return False
        for arc_root in live_arc_dirs:
            if _is_path_under_dir(src_p, arc_root):
                return True
        if _is_path_under_dir(src_p, batch_dir / "_previews"):
            return True
        if _is_path_under_dir(src_p, batch_dir):
            return False
        # Check if a _Raw_Originals backup already exists for this card
        has_raw_bak = False
        try:
            from Core.image_deskew import resolve_existing_raw_original_path
            if legacy_fn and resolve_existing_raw_original_path(batch_dir / legacy_fn) is not None:
                has_raw_bak = True
            elif resolve_existing_raw_original_path(src_p) is not None:
                has_raw_bak = True
        except Exception:
            pass
        if has_raw_bak:
            return False
        # Preserve raw files in Incoming_Scans / Raw_Scans so Phase 2 can archive them cleanly
        return _is_path_under_dir(src_p, input_path) or _is_path_under_dir(src_p, fallback_scan_path)

    rot_f = 0 if used_preview_f else (int(meta_entry.get("front_rotation_cw") or 0) % 360)
    rot_b = 0 if used_preview_b else (int(meta_entry.get("back_rotation_cw") or 0) % 360)

    def_f = str(meta_entry.get("deferred_front_file") or "").strip()
    def_b = str(meta_entry.get("deferred_back_file") or "").strip()

    f_ext = _extract_image_ext(str((None if used_preview_f else src_f) or def_f or old_f), default=".jpg")
    b_ext = _extract_image_ext(str((None if used_preview_b else src_b) or def_b or old_b or f_ext), default=f_ext)

    return {
        "src_f": src_f,
        "src_b": src_b,
        "src_c": disk_c,
        "old_f": old_f,
        "old_b": old_b,
        "old_c": old_c,
        "f_ext": f_ext,
        "b_ext": b_ext,
        "rot_f": rot_f,
        "rot_b": rot_b,
        "preserve_f": _should_preserve_raw(src_f, old_f),
        "preserve_b": _should_preserve_raw(src_b, old_b),
    }


def run_phase2_from_manifest(
    manifest_path: Path | str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Phase 2 Background Worker:
      1. Archives raw scanner folders and committed batch folders to `ARCHIVE_DIR`.
      2. Records confirmed Front scans into `Scanner_Prototypes`.
      3. Refreshes/invalidates visual caches (`invalidate_all_visual_caches`).
    """
    mp = Path(manifest_path)
    if not mp.is_file():
        return {"success": False, "error": f"Phase 2 manifest not found: {mp}"}

    try:
        manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {"success": False, "error": f"Could not parse Phase 2 manifest: {exc}"}

    manifest["status"] = "running"
    manifest["stage"] = "Archiving committed batches & prototypes"
    try:
        _cfg.atomic_write_text(mp, json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass

    paths = _resolve_runtime_paths()
    env_paths = manifest.get("env_paths") if isinstance(manifest.get("env_paths"), dict) else {}
    eff_archive_scan_path = _cfg.resolve_sandbox_write_path(Path(env_paths.get("ARCHIVE_SCAN_PATH") or paths["archive_scan_path"]))
    eff_processed_archive_dir = _cfg.resolve_sandbox_write_path(Path(env_paths.get("PROCESSED_ARCHIVE_DIR") or paths["processed_archive_dir"]))
    eff_cache_dir = _cfg.resolve_sandbox_write_path(Path(env_paths.get("CACHE_DIR") or paths["cache_dir"]))

    move_images = bool(manifest.get("move_images", True))
    batches_info = manifest.get("batches") or []
    committed_sets = [str(s).strip() for s in (manifest.get("committed_sets") or []) if str(s or "").strip()]

    archived_scans_any = False
    archived_batches_all = True if move_images else False
    archive_warnings: list[str] = []
    archive_paths_map: dict[str, dict] = {}
    all_proto_items: list[dict] = []
    merged_geom: dict[str, dict] = {}

    for b_spec in batches_info:
        if not isinstance(b_spec, dict):
            continue
        b_name = str(b_spec.get("batch_name") or "").strip()
        b_dir = Path(str(b_spec.get("batch_dir") or ""))
        b_arc_paths: dict[str, Any] = {"batch": None, "scans": []}
        b_archived_scans = False
        b_archived_batch = False

        for p_item in b_spec.get("proto_items") or []:
            if isinstance(p_item, dict):
                all_proto_items.append(p_item)
        if isinstance(b_spec.get("geom_manifest"), dict):
            merged_geom.update(b_spec["geom_manifest"])

        if move_images and b_name and not bool(b_spec.get("skip_archive", False)):
            man_p = b_dir / "Batch_Inventory_Manifest.csv"
            batch_df = pd.DataFrame()
            if man_p.is_file():
                try:
                    batch_df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                except Exception:
                    batch_df = pd.DataFrame()

            for raw_dir_str in b_spec.get("source_scan_dirs") or []:
                raw_scan_dir = Path(str(raw_dir_str))
                if not raw_scan_dir.exists():
                    continue
                ready_ok, ready_warn = _db._check_source_scan_dir_ready_for_archive(raw_scan_dir, b_dir, batch_df)
                if not ready_ok:
                    archive_warnings.append(f"{b_name}: {ready_warn}")
                    if log_cb:
                        log_cb(f"  ⚠️ {ready_warn}")
                    continue
                ok_s, dst_s, warn_s = _db._archive_directory_atomic(
                    raw_scan_dir, eff_archive_scan_path / raw_scan_dir.name
                )
                if dst_s is not None:
                    b_arc_paths["scans"].append(str(dst_s))
                if ok_s:
                    b_archived_scans = True
                    archived_scans_any = True
                elif warn_s:
                    archive_warnings.append(f"{b_name}: {warn_s}")
                    if log_cb:
                        log_cb(f"  ⚠️ Archive warning (raw scans): {warn_s}")

            try:
                from Core.image_deskew import prune_empty_raw_originals_for_dir
                prune_empty_raw_originals_for_dir(b_dir)
            except Exception:
                pass

            if b_dir.exists():
                ok_b, dst_b, warn_b = _db._archive_directory_atomic(
                    b_dir, eff_processed_archive_dir / b_name
                )
                if dst_b is not None:
                    b_arc_paths["batch"] = str(dst_b)
                if ok_b:
                    b_archived_batch = True
                elif warn_b:
                    archived_batches_all = False
                    archive_warnings.append(f"{b_name}: {warn_b}")
                    if log_cb:
                        log_cb(f"  ⚠️ Archive warning (batch folder): {warn_b}")
            else:
                archived_batches_all = False

        archive_paths_map[b_name] = {
            **b_arc_paths,
            "archived_scans": b_archived_scans,
            "archived_batch": b_archived_batch,
        }

    # Record Scanner_Prototypes
    prototypes_recorded = 0
    if all_proto_items:
        try:
            prototypes_recorded = _db._record_committed_cards_to_prototype_bank(
                all_proto_items,
                geom_manifest=merged_geom,
                storage_dir=eff_cache_dir / "Scanner_Prototypes",
                log_cb=log_cb,
            )
        except Exception as proto_err:
            if log_cb:
                log_cb(f"  [!] Warning: Phase 2 prototype recording skipped: {proto_err}")

    # Refresh visual caches & reference-image cache generation
    visual_refreshed = False
    try:
        from Core.vision_grader import invalidate_all_visual_caches

        invalidate_all_visual_caches(
            reason="batch_commit",
            changed_sets=committed_sets or None,
            purge_disk_caches=True,
        )
        visual_refreshed = True
    except Exception as vis_err:
        if log_cb:
            log_cb(f"  [!] Warning: Phase 2 visual cache refresh skipped: {vis_err}")
    try:
        from Core.review_api_helpers import bump_reference_cache_generation

        bump_reference_cache_generation(
            changed_sets=committed_sets or None,
            reason="batch_commit",
        )
    except Exception:
        pass

    archive_warning_str = "; ".join(w for w in archive_warnings if w)
    archived_ok = bool(move_images and archived_batches_all and not archive_warning_str)

    # Update Commit Journal (commit_history.json) with Phase 2 archive paths & recorded prototypes
    try:
        from Core.undo_commit import update_commit_journal_phase2

        inv_file_env = env_paths.get("INVENTORY_FILE")
        eff_journal_path = (
            (Path(str(inv_file_env)).parent / "commit_history.json")
            if inv_file_env
            else (paths["inventory_file"].parent / "commit_history.json")
        )
        for b_spec in batches_info:
            if not isinstance(b_spec, dict):
                continue
            b_name = str(b_spec.get("batch_name") or "").strip()
            b_cid = str(b_spec.get("commit_id") or "").strip() or None
            if not b_name and not b_cid:
                continue
            b_arc = archive_paths_map.get(b_name) or {}
            b_geom = b_spec.get("geom_manifest") if isinstance(b_spec.get("geom_manifest"), dict) else {}
            b_protos: list[dict[str, str]] = []
            for p_it in b_spec.get("proto_items") or []:
                if not isinstance(p_it, dict):
                    continue
                s_n = _db.normalize_set_name(p_it.get("set_name") or "")
                sub_n = str(p_it.get("subset_name") or "").strip()
                if not s_n or s_n.lower() == "unknown set" or not sub_n:
                    continue
                g_ent = b_geom.get(str(p_it.get("orig_sku") or "")) or b_geom.get(str(p_it.get("sku") or ""))
                b_protos.append({
                    "set_name": s_n,
                    "subset_name": sub_n,
                    "scanner_source": _db._derive_scanner_source_from_geom(g_ent),
                })
            update_commit_journal_phase2(
                commit_id=b_cid,
                source_batch=b_name or None,
                raw_archive_paths=[str(x) for x in (b_arc.get("scans") or []) if str(x or "").strip()],
                batch_archive_path=str(b_arc.get("batch") or "") or None,
                scanner_prototypes=b_protos if prototypes_recorded > 0 else None,
                prototypes_recorded=prototypes_recorded,
                archived=archived_ok,
                journal_path=eff_journal_path,
            )
    except Exception:
        pass

    # Deferred Sales Strategy recalculation (when deferred from Phase 1)
    sales_strategy_recalculated = False
    if bool(manifest.get("recalculate_sales_strategy", False)):
        try:
            manifest["stage"] = "Recalculating sales strategy"
            _cfg.atomic_write_text(mp, json.dumps(manifest, indent=2, default=str), encoding="utf-8")
        except Exception:
            pass
        try:
            from Core.sales_engine import recalculate_sales_strategy_from_cache

            ss_res = recalculate_sales_strategy_from_cache(
                save_inventory=True,
                trigger_source="auto_on_commit_phase2",
                include_lots=False,
            )
            sales_strategy_recalculated = bool(ss_res and ss_res.get("success"))
        except Exception as strat_err:
            if log_cb:
                log_cb(f"  [!] Warning: Phase 2 Sales Strategy recalculation skipped: {strat_err}")

    try:
        manifest["status"] = "completed"
        manifest["stage"] = "Completed"
        manifest["completed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        manifest["archived"] = archived_ok
        manifest["prototypes_recorded"] = prototypes_recorded
        manifest["visual_refreshed"] = visual_refreshed
        manifest["sales_strategy_recalculated"] = sales_strategy_recalculated
        _cfg.atomic_write_text(mp, json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass

    return {
        "success": True,
        "archived": archived_ok,
        "archived_scans": archived_scans_any,
        "archived_batch": archived_batches_all,
        "archive_paths": archive_paths_map,
        "archive_warning": archive_warning_str,
        "prototypes_recorded": prototypes_recorded,
        "visual_refreshed": visual_refreshed,
        "sales_strategy_recalculated": sales_strategy_recalculated,
    }


def _spawn_phase2_worker(manifest_path: Path, paths: dict[str, Path]) -> int:
    """Spawns a detached Phase 2 background worker with BELOW_NORMAL_PRIORITY_CLASS on Windows."""
    repo_root = Path(__file__).resolve().parent.parent
    cmd = [sys.executable, "-m", "Core.commit_pipeline", "--phase2-manifest", str(manifest_path)]
    popen_kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        below_normal = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        popen_kwargs["creationflags"] = below_normal | no_win
    else:
        popen_kwargs["start_new_session"] = True

    env = os.environ.copy()
    env["CARDS_BASE_DIR"] = str(paths["base_dir"])
    env["TABULAS_SET_LIBRARY_DIR"] = str(paths["set_lib_dir"])
    env["TABULAS_ARCHIVE_DIR"] = str(paths["archive_dir"])
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    popen_kwargs["env"] = env

    proc = subprocess.Popen(cmd, **popen_kwargs)
    pid = int(getattr(proc, "pid", 0) or 0)
    if pid > 0:
        try:
            from Core.memory_manager import register_child_pid

            register_child_pid(pid)
        except Exception:
            pass
    return pid


def _classify_manifest_rows_for_commit(
    bdf: pd.DataFrame,
    items_meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Splits a batch manifest DataFrame into:
      - `unknown_indices`: Unknown_Card / empty or 'Unknown Set' / 'Unknown Player' rows (HARD-BLOCKED from Inventory.csv)
      - `unconfirmed_indices`: non-unknown rows flagged `Needs_Review == True`
      - `ready_indices`: non-unknown rows with `Needs_Review != True`
    """
    from Core.review_api_helpers import is_unknown_or_unmatched_card_row

    meta_map = items_meta if isinstance(items_meta, dict) else {}
    unknown_idx: list[Any] = []
    unconfirmed_idx: list[Any] = []
    ready_idx: list[Any] = []

    for r_i, r_ser in bdf.iterrows():
        r_d = r_ser.to_dict()
        sk = str(r_d.get("SKU") or "").strip()
        m_e = meta_map.get(sk) or meta_map.get(sk.upper())
        if is_unknown_or_unmatched_card_row(r_d, m_e):
            unknown_idx.append(r_i)
        elif str(r_d.get("Needs_Review") or "").strip().lower() == "true":
            unconfirmed_idx.append(r_i)
        else:
            ready_idx.append(r_i)

    return {
        "unknown_indices": unknown_idx,
        "unconfirmed_indices": unconfirmed_idx,
        "ready_indices": ready_idx,
        "unknown_count": len(unknown_idx),
        "unconfirmed_count": len(unconfirmed_idx),
        "holdout_count": len(unknown_idx) + len(unconfirmed_idx),
        "ready_count": len(ready_idx),
    }


def _cleanup_committed_parked_files(bdir: Path, committed_skus: set[str]) -> None:
    """Remove preview `.webp` and leftover sidecar files for SKUs committed out of `_Parked_Unknowns`."""
    if not committed_skus:
        return
    sk_ups = {str(s).strip().upper() for s in committed_skus if str(s or "").strip()}
    if not sk_ups:
        return
    for scan_d in (bdir, bdir / "_previews", bdir / "_raw_originals"):
        if not scan_d.is_dir():
            continue
        for fp in list(scan_d.iterdir()):
            if not fp.is_file():
                continue
            fn_up = fp.name.upper()
            for sku_u in sk_ups:
                if f"_[{sku_u}]_" in fn_up or fn_up.startswith(f"{sku_u}_") or f"_{sku_u}_" in fn_up:
                    try:
                        fp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    break


def commit_batches(
    batch_names: list[str] | tuple[str, ...] | str,
    move_images: bool = True,
    wait_phase2: bool = False,
    recalculate_sales_strategy: bool = True,
    auto_park_holdouts: bool = False,
    commit_ready_only: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, int, dict], None]] = None,
) -> dict:
    """
    Two-Phase Batch Commit Engine:
      Phase 1 (Fast Foreground):
        - Hard-guards against active `scan_ingest` locks across all selected batches.
        - Enforces idempotent duplicate-SKU protection via `.committed_skus.json` + `Inventory.csv`.
        - Materializes Stage-1 raw files, deferred Guided Review renames, F/B swaps, and CW rotations.
        - Moves images to `_My_Collection/<Set>/` via fast `os.replace` whenever possible.
        - Appends all newly committed rows (`Print Label = 'Yes'` raw, `'No'` graded) and runs
          `sync_inventory_copy_numbers_and_files` + Sales Strategy recalculation EXACTLY ONCE.
        - Stamps `<batch_dir>/_COMMITTED.lock` immediately.
      Phase 2 (Detached Background Worker unless `wait_phase2=True`):
        - Archives raw scan folders and committed batch folders to `ARCHIVE_DIR`.
        - Records `Scanner_Prototypes`.
        - Invalidates/refreshes visual pipeline caches.
    """
    _cfg.ensure_directories()
    paths = _resolve_runtime_paths()

    if isinstance(batch_names, str):
        requested_names = [batch_names.strip()] if batch_names.strip() else []
    else:
        requested_names = [str(n).strip() for n in (batch_names or []) if str(n or "").strip()]
    # Preserve order while deduplicating batch names
    requested_names = list(dict.fromkeys(requested_names))

    if not requested_names:
        return {
            "success": False,
            "error": "No batch name(s) provided to commit.",
            "locked_batches": [],
        }

    # --- PHASE 1 STEP 1: Active scan_ingest Worker Lock Hard Guard ---
    lock_details = check_active_scan_locks(
        requested_names,
        batches_dir=paths["batches_dir"],
        state_dirs=[
            paths["logs_dir"],
            paths["cache_system_dir"],
            paths["base_dir"] / "Cache" / "System",
            paths["base_dir"] / "Logs",
        ],
    )
    if lock_details:
        locked_list = [bn for bn in requested_names if bn in lock_details]
        return {
            "success": False,
            "error": (
                f"Cannot commit while active scan_ingest worker holds batch(es): "
                f"{', '.join(locked_list)}"
            ),
            "locked_batches": locked_list,
            "lock_details": lock_details,
        }

    # Validate batch manifests exist
    valid_batches: list[tuple[str, Path, pd.DataFrame]] = []
    missing_batches: list[str] = []
    for bn in requested_names:
        bdir = paths["batches_dir"] / bn
        man_p = bdir / "Batch_Inventory_Manifest.csv"
        if not bdir.is_dir() or not man_p.is_file():
            missing_batches.append(bn)
            continue
        try:
            bdf = pd.read_csv(man_p, dtype=str, keep_default_na=False)
        except Exception as exc:
            return {
                "success": False,
                "error": f"Failed reading manifest for '{bn}': {exc}",
                "locked_batches": [],
            }
        if not bdf.empty:
            valid_batches.append((bn, bdir, bdf))

    if not valid_batches:
        err_msg = (
            f"No valid non-empty batch manifests found for: {', '.join(requested_names)}"
            if missing_batches or requested_names
            else "No valid batches found."
        )
        return {
            "success": False,
            "error": err_msg,
            "locked_batches": [],
            "missing_batches": missing_batches,
        }

    # --- PHASE 1 STEP 1B: Hard Unknown-Set Guard, Auto-Park Holdouts & Partial `_Parked_Unknowns` ---
    from Core.review_api_helpers import (
        PARKED_UNKNOWNS_BATCH_NAME,
        park_batch_cards,
        read_manifest_csv_rows,
        save_batch_items_metadata,
        write_manifest_csv_rows,
    )

    total_parked_cards = 0
    parked_skus_out: list[str] = []
    remaining_parked_cnt = 0

    # Pre-check normal batches for hard-blocked Unknown Set rows when neither auto_park_holdouts nor commit_ready_only is set
    if not auto_park_holdouts and not commit_ready_only:
        tot_unknown_norm = 0
        tot_unconf_norm = 0
        tot_ready_norm = 0
        for bn_chk, bdir_chk, bdf_chk in valid_batches:
            if bn_chk == PARKED_UNKNOWNS_BATCH_NAME:
                continue
            cls_chk = _classify_manifest_rows_for_commit(bdf_chk, _load_json_dict(bdir_chk / "batch_items_metadata.json"))
            tot_unknown_norm += int(cls_chk["unknown_count"])
            tot_unconf_norm += int(cls_chk["unconfirmed_count"])
            tot_ready_norm += int(cls_chk["ready_count"])
        if tot_unknown_norm > 0:
            tot_hold_norm = tot_unknown_norm + tot_unconf_norm
            return {
                "success": False,
                "error_code": "contains_unknown_cards",
                "has_holdouts": True,
                "unknown_count": tot_unknown_norm,
                "unconfirmed_count": tot_unconf_norm,
                "holdout_count": tot_hold_norm,
                "ready_count": tot_ready_norm,
                "error": (
                    f"Cannot commit {tot_unknown_norm} Unknown Set/Card row(s) into Inventory. "
                    f"Use 'Commit Ready & Park Holdouts' to park them safely in {PARKED_UNKNOWNS_BATCH_NAME} first."
                ),
                "locked_batches": [],
            }

    # Prepare effective batch slices: (bn, bdir, bdf_to_commit, is_parked_partial, remaining_parked_df)
    effective_batches: list[tuple[str, Path, pd.DataFrame, bool, Optional[pd.DataFrame]]] = []
    for bn, bdir, bdf in valid_batches:
        if bn == PARKED_UNKNOWNS_BATCH_NAME:
            cls_p = _classify_manifest_rows_for_commit(bdf, _load_json_dict(bdir / "batch_items_metadata.json"))
            ready_idx_p = cls_p["ready_indices"]
            if not ready_idx_p:
                remaining_parked_cnt = len(bdf)
                if len(valid_batches) == 1:
                    return {
                        "success": False,
                        "error_code": "no_ready_parked_cards",
                        "remaining_parked": remaining_parked_cnt,
                        "error": (
                            f"No confirmed, identified cards in {PARKED_UNKNOWNS_BATCH_NAME} are ready to commit yet "
                            f"({remaining_parked_cnt} still unknown or flagged for review)."
                        ),
                        "locked_batches": [],
                    }
                continue
            ready_df_p = bdf.loc[ready_idx_p].copy()
            rem_idx_p = cls_p["unknown_indices"] + cls_p["unconfirmed_indices"]
            rem_df_p = bdf.loc[rem_idx_p].copy() if rem_idx_p else pd.DataFrame(columns=bdf.columns)
            remaining_parked_cnt = len(rem_df_p)
            effective_batches.append((bn, bdir, ready_df_p, True, rem_df_p))
            continue

        if auto_park_holdouts or commit_ready_only:
            cls_n = _classify_manifest_rows_for_commit(bdf, _load_json_dict(bdir / "batch_items_metadata.json"))
            if cls_n["holdout_count"] > 0:
                p_st, p_res = park_batch_cards(
                    paths["batches_dir"],
                    bn,
                    park_all_unknowns=True,
                    park_all_unconfirmed=True,
                    note="Auto-parked during batch commit",
                )
                if p_st != 200 or not p_res.get("success"):
                    return {
                        "success": False,
                        "error": p_res.get("error") or f"Failed auto-parking holdout cards from '{bn}'.",
                        "locked_batches": p_res.get("locked_batches") or [],
                    }
                total_parked_cards += int(p_res.get("parked_count") or 0)
                parked_skus_out.extend(list(p_res.get("parked_skus") or []))
                remaining_parked_cnt = int(p_res.get("parked_total_count") or remaining_parked_cnt)
                man_p_reload = bdir / "Batch_Inventory_Manifest.csv"
                if not bdir.is_dir() or not man_p_reload.is_file():
                    continue
                try:
                    bdf = pd.read_csv(man_p_reload, dtype=str, keep_default_na=False)
                except Exception:
                    continue
                if bdf.empty:
                    continue

        effective_batches.append((bn, bdir, bdf, False, None))

    if not effective_batches:
        if total_parked_cards > 0:
            return {
                "success": True,
                "batch_names": [],
                "committed_batches": 0,
                "committed_cards": 0,
                "parked_cards": total_parked_cards,
                "parked_skus": parked_skus_out,
                "remaining_parked": remaining_parked_cnt,
                "skipped_duplicate_skus": 0,
                "moved_images": 0,
                "skus": [],
                "commit_ids": [],
                "locked_batches": [],
                "phase2_detached": False,
                "phase2_pid": 0,
                "phase2_manifest": "",
                "archived": False,
                "archived_scans": False,
                "archived_batch": False,
                "archive_paths": {},
                "archive_warning": "",
                "prototypes_recorded": 0,
                "sales_strategy_recalculated": False,
                "sales_strategy_summary": {},
            }
        return {
            "success": False,
            "error": "No committable ready cards remained after filtering holdouts.",
            "locked_batches": [],
            "parked_cards": total_parked_cards,
            "remaining_parked": remaining_parked_cnt,
        }

    # Snapshot existing Inventory SKUs & Source_Batch map for idempotency & collision avoidance
    prev_inv_df = _db.load_inventory_df()
    existing_skus: set[str] = set()
    inv_source_by_sku: dict[str, str] = {}
    max_sku_num = int(_cfg.SKU_START) - 1
    if not prev_inv_df.empty and "SKU" in prev_inv_df.columns:
        skus_col = prev_inv_df["SKU"].astype(str).tolist()
        sb_col = prev_inv_df["Source_Batch"].astype(str).tolist() if "Source_Batch" in prev_inv_df.columns else [""] * len(skus_col)
        for raw_sk, raw_sb in zip(skus_col, sb_col):
            s_v = raw_sk.strip()
            if not s_v:
                continue
            existing_skus.add(s_v)
            inv_source_by_sku[s_v] = raw_sb.strip()
            if s_v.isdigit():
                max_sku_num = max(max_sku_num, int(s_v))

    today_str = datetime.now().strftime("%Y-%m-%d")
    total_est = sum(len(bdf) for _, _, bdf, _, _ in effective_batches)
    global_pos = 0

    all_new_rows: list[dict] = []
    committed_sets_all: list[str] = []
    seen_sets_low: set[str] = set()
    moved_images_tot = 0
    skipped_duplicate_skus = 0
    committed_batch_names: list[str] = []
    batch_commit_records: list[dict[str, Any]] = []
    rollback_ops: list[tuple[str, Path, Optional[Path]]] = []
    rollback_created_dirs: list[Path] = []
    max_committed_sku_int = max_sku_num

    def _rollback_phase1_materialized_files() -> None:
        for op_kind, dst_r, orig_src_r in reversed(rollback_ops):
            try:
                if op_kind == "move" and orig_src_r is not None:
                    if dst_r.is_file() and not orig_src_r.exists():
                        orig_src_r.parent.mkdir(parents=True, exist_ok=True)
                        _cfg.fast_atomic_move_dir_or_file(dst_r, orig_src_r, merge_if_exists=False, collision_safe_rename=False)
                elif op_kind == "copy":
                    if dst_r.is_file():
                        dst_r.unlink(missing_ok=True)
            except Exception:
                pass
        for cr_d in reversed(rollback_created_dirs):
            try:
                if cr_d.is_dir() and not any(cr_d.iterdir()):
                    cr_d.rmdir()
            except Exception:
                pass

    try:
        for bn, bdir, bdf, is_parked_partial, rem_parked_df in effective_batches:
            items_meta = _load_json_dict(bdir / "batch_items_metadata.json")
            geom_manifest = _db._load_batch_geometry_manifest(bdir)
            ingest_report = _db._load_batch_ingest_report(bdir)
            already_committed_in_batch = _load_committed_skus(bdir)
            seen_in_this_batch: set[str] = set()

            batch_new_rows: list[dict] = []
            batch_proto_candidates: list[dict] = []
            batch_final_skus: set[str] = set(already_committed_in_batch)

            if log_cb:
                mode_tag = " [partial parked commit]" if is_parked_partial else ""
                log_cb(f"📂 Phase 1 committing batch '{bn}'{mode_tag} ({len(bdf):,} row(s), move_images={move_images})...")

            for _, r_ser in bdf.iterrows():
                global_pos += 1
                r = r_ser.to_dict()
                orig_sku_s = str(r.get("SKU") or "").strip()
                eff_source_batch = (
                    str(r.get("Original_Batch") or "").strip() or bn
                    if is_parked_partial
                    else bn
                )

                # Idempotent duplicate-SKU protection
                if orig_sku_s:
                    if orig_sku_s in already_committed_in_batch or orig_sku_s in seen_in_this_batch:
                        skipped_duplicate_skus += 1
                        continue
                    if orig_sku_s in existing_skus and inv_source_by_sku.get(orig_sku_s, "") in (bn, eff_source_batch):
                        batch_final_skus.add(orig_sku_s)
                        skipped_duplicate_skus += 1
                        continue
                    seen_in_this_batch.add(orig_sku_s)

                sku_s = orig_sku_s
                if not sku_s or sku_s in existing_skus:
                    while True:
                        cand_num = _db.reserve_next_sku_int(1)
                        cand_s = f"{cand_num:07d}"
                        if cand_s not in existing_skus:
                            sku_s = cand_s
                            break
                if sku_s.isdigit():
                    max_committed_sku_int = max(max_committed_sku_int, int(sku_s))
                existing_skus.add(sku_s)
                batch_final_skus.add(sku_s)
                if orig_sku_s:
                    batch_final_skus.add(orig_sku_s)

                set_n = _db.normalize_set_name(r.get("Set")) or "Unknown Set"
                sub_n = str(r.get("Subset_Parallel") or r.get("Subset") or "Base").strip() or "Base"
                cnum_n = str(r.get("Card_Number") or r.get("Card Number") or "0").strip().lstrip("#") or "0"
                plr_n = str(r.get("Player") or "Unknown Player").strip() or "Unknown Player"
                tm_n = str(r.get("Team") or "").strip()
                pr_n = (
                    ""
                    if _cfg.canonical_subset_key(sub_n, set_n) == "BASE"
                    else _cfg.format_print_run(r.get("Print_Run") or r.get("Print Run") or "")
                )

                if set_n and set_n.lower() not in seen_sets_low:
                    seen_sets_low.add(set_n.lower())
                    committed_sets_all.append(set_n)

                meta_entry = dict(geom_manifest.get(orig_sku_s) or geom_manifest.get(sku_s) or {})
                meta_item = items_meta.get(orig_sku_s) or items_meta.get(sku_s)
                if isinstance(meta_item, dict):
                    meta_entry.update(meta_item)

                resolved_src = _resolve_batch_card_sources(
                    batch_dir=bdir,
                    row=r,
                    meta_entry=meta_entry,
                    input_path=paths["input_path"],
                    fallback_scan_path=paths["fallback_scan_path"],
                )

                canon_f, _, canon_c = _cfg.build_card_image_filenames(
                    set_n, sub_n, cnum_n, plr_n, sku_s, ext=resolved_src["f_ext"]
                )
                _, canon_b, _ = _cfg.build_card_image_filenames(
                    set_n, sub_n, cnum_n, plr_n, sku_s, ext=resolved_src["b_ext"]
                )

                dest_set_dir = paths["reviewed_dir"] / _cfg.sanitize_filename_part(set_n)
                if not dest_set_dir.exists():
                    dest_set_dir.mkdir(parents=True, exist_ok=True)
                    rollback_created_dirs.append(dest_set_dir)

                final_files = {"Front_File": "", "Back_File": "", "Corners_File": ""}
                for col_f, src_p, canon_fn, old_fn, rot_deg, preserve_src in (
                    ("Front_File", resolved_src["src_f"], canon_f, resolved_src["old_f"], resolved_src["rot_f"], resolved_src["preserve_f"]),
                    ("Back_File", resolved_src["src_b"], canon_b, resolved_src["old_b"], resolved_src["rot_b"], resolved_src["preserve_b"]),
                    ("Corners_File", resolved_src["src_c"], canon_c, resolved_src["old_c"], 0, False),
                ):
                    if src_p is not None and src_p.is_file():
                        dst_fp = dest_set_dir / canon_fn
                        dst_existed_before = dst_fp.is_file()
                        if _materialize_card_image(
                            src_p,
                            dst_fp,
                            rotation_cw=rot_deg,
                            move_file=bool(move_images),
                            preserve_source_for_archive=bool(preserve_src),
                        ):
                            moved_images_tot += 1
                            final_files[col_f] = canon_fn
                            if not src_p.exists() and int(rot_deg or 0) % 360 == 0 and src_p.suffix.lower() == dst_fp.suffix.lower():
                                rollback_ops.append(("move", dst_fp, src_p))
                            elif not dst_existed_before:
                                rollback_ops.append(("copy", dst_fp, None))
                        else:
                            final_files[col_f] = old_fn
                    elif old_fn and col_f != "Corners_File":
                        final_files[col_f] = old_fn

                    if col_f in ("Front_File", "Back_File") and old_fn:
                        _db._carry_raw_original_image(
                            bdir,
                            old_fn,
                            dest_set_dir,
                            final_files[col_f] or canon_fn,
                            move_file=bool(move_images),
                        )

                batch_proto_candidates.append({
                    "orig_sku": orig_sku_s,
                    "sku": sku_s,
                    "set_name": set_n,
                    "subset_name": sub_n,
                    "old_front_file": resolved_src["old_f"],
                    "initial_front_file": final_files["Front_File"],
                })

                print_lbl = _db.resolve_print_label_value(r)
                inv_rec = {col: "" for col in _db.EFFECTIVE_INVENTORY_COLUMNS}
                inv_rec.update({
                    "SKU": sku_s,
                    "Set": set_n,
                    "Subset": sub_n,
                    "Card Number": cnum_n,
                    "Player": plr_n,
                    "Team": tm_n,
                    "Print Run": pr_n,
                    "Attributes": str(r.get("Attributes") or "").strip(),
                    "Copy_Number": str(r.get("Copy_Number") or "1").strip(),
                    "Status": str(r.get("Status") or "In Stock").strip() or "In Stock",
                    "Hold_Tag": str(r.get("Hold_Tag") or "For Sale").strip() or "For Sale",
                    "Print Label": print_lbl,
                    "Label_Printed": "True" if print_lbl == "No" else "False",
                    "Needs_Review": str(r.get("Needs_Review") or "False").strip() or "False",
                    "Source_Batch": eff_source_batch,
                    "Date_Added": today_str,
                    "Front_File": final_files["Front_File"],
                    "Back_File": final_files["Back_File"],
                    "Corners_File": final_files["Corners_File"],
                    "Matched_Template_Front": str(r.get("Matched_Template_Front") or "").strip(),
                    "Matched_Template_Back": str(r.get("Matched_Template_Back") or "").strip(),
                    "OCR_Confidence": str(r.get("OCR_Confidence") or "").strip(),
                    "Template_Similarity": str(r.get("Template_Similarity") or "").strip(),
                    "Est_Grade": str(r.get("Est_Grade") or "").strip(),
                    "Est_PSA": str(r.get("Est_PSA") or "").strip(),
                    "Est_BGS": str(r.get("Est_BGS") or "").strip(),
                    "Centering_LR": str(r.get("Centering_LR") or "").strip(),
                    "Centering_TB": str(r.get("Centering_TB") or "").strip(),
                    "Sub_Centering": str(r.get("Sub_Centering") or "").strip(),
                    "Sub_Corners": str(r.get("Sub_Corners") or "").strip(),
                    "Sub_Edges": str(r.get("Sub_Edges") or "").strip(),
                    "Sub_Surface": str(r.get("Sub_Surface") or "").strip(),
                    "Grading_Notes": str(r.get("Grading_Notes") or "").strip(),
                    "Raw_Price": str(r.get("Raw_Price") or "").strip(),
                    "Valuation_Source": str(r.get("Valuation_Source") or "").strip() or (
                        "Uncomped" if not str(r.get("Raw_Price") or "").strip() else "Verified SCP Exact"
                    ),
                    "Min_Sale_Price": str(r.get("Min_Sale_Price") or "").strip(),
                    "Rec_Sale_Price": str(r.get("Rec_Sale_Price") or r.get("Raw_Price") or "").strip(),
                    "PSA_9_Price": str(r.get("PSA_9_Price") or "").strip(),
                    "BGS_9_5_Price": str(r.get("BGS_9_5_Price") or "").strip(),
                    "PSA_10_Price": str(r.get("PSA_10_Price") or "").strip(),
                    "Est_Graded_PSA": str(r.get("Est_Graded_PSA") or "").strip(),
                    "Est_Graded_BGS": str(r.get("Est_Graded_BGS") or "").strip(),
                    "EV_PSA": str(r.get("EV_PSA") or "").strip(),
                    "EV_BGS": str(r.get("EV_BGS") or "").strip(),
                    "Best_Grader": str(r.get("Best_Grader") or "").strip(),
                    "Max_Net_Gain": str(r.get("Max_Net_Gain") or "").strip(),
                    "Recommended_Action": str(r.get("Recommended_Action") or "").strip(),
                })
                inv_rec.update(_db.normalize_graded_fields(r))
                inv_rec["Print Label"] = _db.resolve_print_label_value(inv_rec)
                inv_rec["Label_Printed"] = "True" if inv_rec["Print Label"] == "No" else "False"
                if inv_rec["Is_Graded"] == "True":
                    inv_rec["Corners_File"] = ""

                batch_new_rows.append(inv_rec)
                all_new_rows.append(inv_rec)

                if progress_cb is not None:
                    progress_cb(global_pos, max(1, total_est), inv_rec)

            src_scan_dirs = _db._resolve_source_scan_dirs_for_batch(
                batch_dir=bdir,
                batch_df=bdf,
                input_path=paths["input_path"],
                fallback_scan_path=paths["fallback_scan_path"],
                ingest_report=ingest_report,
            )

            committed_batch_names.append(bn)
            batch_commit_records.append({
                "batch_name": bn,
                "batch_dir": bdir,
                "is_parked_partial": is_parked_partial,
                "remaining_parked_df": rem_parked_df,
                "items_meta": items_meta,
                "geom_manifest": geom_manifest,
                "final_skus": batch_final_skus,
                "new_rows": batch_new_rows,
                "new_rows_count": len(batch_new_rows),
                "proto_candidates": batch_proto_candidates,
                "source_scan_dirs": [] if is_parked_partial else [str(p) for p in src_scan_dirs],
            })

        # --- PHASE 1 STEP 2: Single Atomic Append + Single Copy_Number Sync ---
        synced_df = prev_inv_df
        if all_new_rows:
            inv_lock = paths["inventory_file"].with_suffix(".csv.lock")
            with _cfg.interprocess_file_lock(inv_lock):
                latest_inv_df = _db.load_inventory_df()
                latest_skus = (
                    set(latest_inv_df["SKU"].astype(str).str.strip().tolist())
                    if not latest_inv_df.empty and "SKU" in latest_inv_df.columns
                    else set()
                )
                deduped_new_rows = [nr for nr in all_new_rows if str(nr.get("SKU") or "").strip() not in latest_skus]
                skipped_duplicate_skus += len(all_new_rows) - len(deduped_new_rows)
                all_new_rows = deduped_new_rows

                if all_new_rows:
                    target_cols = list(_db.EFFECTIVE_INVENTORY_COLUMNS)
                    if not latest_inv_df.empty:
                        for ex_c in latest_inv_df.columns:
                            if ex_c not in target_cols:
                                target_cols.append(ex_c)
                    new_df = pd.DataFrame(all_new_rows, columns=target_cols).fillna("")
                    combined_df = (
                        new_df
                        if latest_inv_df.empty
                        else pd.concat([latest_inv_df, new_df], ignore_index=True).fillna("")
                    )
                    combined_df = _db.assign_missing_skus(combined_df)
                    new_sku_set = {
                        str(nr.get("SKU") or "").strip()
                        for nr in all_new_rows
                        if str(nr.get("SKU") or "").strip()
                    }
                    synced_df, _ = _db.sync_inventory_copy_numbers_and_files(
                        combined_df,
                        previous_inv_df=latest_inv_df,
                        scoped_skus=new_sku_set,
                    )
                    _db.save_inventory_df(synced_df)

        # Keep persisted `.sku_counter.json` high-water mark strictly >= max committed SKU
        if max_committed_sku_int >= int(_cfg.SKU_START):
            try:
                counter_f = _db._get_sku_counter_file()
                counter_f.parent.mkdir(parents=True, exist_ok=True)
                with _cfg.interprocess_file_lock(counter_f.with_suffix(".json.lock"), timeout=10.0):
                    cur_hw = _db._read_persisted_sku_high_water()
                    if max_committed_sku_int > cur_hw:
                        _cfg.atomic_write_text(
                            counter_f,
                            json.dumps(
                                {
                                    "last_reserved_sku": int(max_committed_sku_int),
                                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    "pid": os.getpid(),
                                },
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
            except Exception:
                pass
    except BaseException:
        _rollback_phase1_materialized_files()
        raise

    # Persist `.committed_skus.json`, clear `pending_rename`, and stamp `_COMMITTED.lock` immediately
    # (For `_Parked_Unknowns` partial commit: rewrite manifest with remaining parked rows & NEVER stamp `_COMMITTED.lock`,
    #  or cleanly remove `_Parked_Unknowns` once 0 cards remain!)
    for rec in batch_commit_records:
        bdir = rec["batch_dir"]
        is_parked_rec = bool(rec.get("is_parked_partial", False))
        if is_parked_rec:
            rem_df_rec = rec.get("remaining_parked_df")
            committed_skus_rec = {
                str(nr.get("SKU") or "").strip()
                for nr in (rec.get("new_rows") or [])
                if str(nr.get("SKU") or "").strip()
            }
            _cleanup_committed_parked_files(bdir, committed_skus_rec)
            if isinstance(rem_df_rec, pd.DataFrame) and not rem_df_rec.empty:
                remaining_parked_cnt = len(rem_df_rec)
                rem_skus_up = {
                    str(s).strip().upper()
                    for s in rem_df_rec["SKU"].astype(str).tolist()
                    if str(s or "").strip()
                }
                man_p_parked = bdir / "Batch_Inventory_Manifest.csv"
                orig_fields_p, _ = read_manifest_csv_rows(man_p_parked) if man_p_parked.is_file() else (list(rem_df_rec.columns), [])
                out_fields_p = list(orig_fields_p) or list(rem_df_rec.columns)
                for col_p in rem_df_rec.columns:
                    if col_p not in out_fields_p:
                        out_fields_p.append(col_p)
                write_manifest_csv_rows(man_p_parked, out_fields_p, rem_df_rec.to_dict(orient="records"))

                rem_meta_p = {
                    k: v
                    for k, v in (rec.get("items_meta") or {}).items()
                    if str(k).strip().upper() in rem_skus_up
                }
                save_batch_items_metadata(bdir, rem_meta_p)

                gm_p = bdir / "batch_geometry_manifest.json"
                if gm_p.is_file() and isinstance(rec.get("geom_manifest"), dict):
                    rem_gm = {
                        k: v
                        for k, v in rec["geom_manifest"].items()
                        if str(k).strip().upper() in rem_skus_up
                    }
                    try:
                        _cfg.atomic_write_text(gm_p, json.dumps(rem_gm, indent=2), encoding="utf-8")
                    except Exception:
                        pass

                try:
                    from Core.copy_stacker import recompute_batch_copy_stacks

                    recompute_batch_copy_stacks(
                        PARKED_UNKNOWNS_BATCH_NAME,
                        respect_detached=True,
                        batch_dir=bdir,
                    )
                except Exception:
                    pass
            else:
                remaining_parked_cnt = 0
                try:
                    shutil.rmtree(bdir, ignore_errors=True)
                except Exception:
                    pass
            continue

        try:
            _save_committed_skus(bdir, rec["final_skus"])
        except Exception:
            pass
        if rec["items_meta"]:
            try:
                updated_meta = False
                for m_v in rec["items_meta"].values():
                    if isinstance(m_v, dict) and m_v.get("pending_rename"):
                        m_v["pending_rename"] = False
                        updated_meta = True
                if updated_meta:
                    _cfg.atomic_write_text(
                        bdir / "batch_items_metadata.json",
                        json.dumps(rec["items_meta"], indent=2),
                        encoding="utf-8",
                    )
            except Exception:
                pass
        try:
            (bdir / "_COMMITTED.lock").write_text(
                f"Committed {rec['new_rows_count']} cards to Inventory.csv on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    # Single end-of-commit Sales Strategy recalculation (only synchronous when wait_phase2=True;
    # otherwise deferred to detached Phase 2 worker so HTTP commit returns immediately).
    sales_strategy_res = None
    defer_sales_strategy_to_phase2 = bool(recalculate_sales_strategy and all_new_rows and not wait_phase2)
    if recalculate_sales_strategy and all_new_rows and wait_phase2:
        try:
            from Core.sales_engine import recalculate_sales_strategy_from_cache

            sales_strategy_res = recalculate_sales_strategy_from_cache(
                save_inventory=True,
                trigger_source="auto_on_commit",
                include_lots=False,
            )
        except Exception as strat_err:
            if log_cb:
                log_cb(f"  [!] Warning: Auto Sales Strategy recalculation skipped: {strat_err}")

    # Post-Commit Stage-3 Pre-Grade Trigger (strictly committed `_My_Collection` SKUs only;
    # wakes `slot_polish_1` + `slot_polish_2` ONLY when 0 Stage-0/1/2 scan items are pending/claimed)
    stage3_grading_res: dict[str, Any] = {
        "ok": True,
        "enqueued": 0,
        "matched_skus": [],
        "workers_started": 0,
        "dormant": False,
        "slots": [],
    }
    if all_new_rows:
        committed_skus_for_s3 = [
            str(r.get("SKU") or "").strip()
            for r in all_new_rows
            if str(r.get("SKU") or "").strip()
        ]
        if committed_skus_for_s3:
            try:
                from Core.global_scan_queue import enqueue_committed_skus_for_stage3

                stage3_grading_res = enqueue_committed_skus_for_stage3(
                    skus=committed_skus_for_s3,
                    batch_name="Committed_Inventory",
                    db_path=paths["cache_system_dir"] / "global_scan_queue.sqlite3",
                    inv_rows=all_new_rows,
                )
                if log_cb and int(stage3_grading_res.get("enqueued") or 0) > 0:
                    mode_s3 = (
                        "dormant (scan queue active)"
                        if stage3_grading_res.get("dormant")
                        else f"started ({stage3_grading_res.get('workers_started', 0)} worker(s))"
                    )
                    log_cb(
                        f"📐 Post-Commit Pre-Grade queued {stage3_grading_res['enqueued']} committed SKU(s) -> {mode_s3}."
                    )
            except Exception as s3_err:
                if log_cb:
                    log_cb(f"  [!] Warning: Post-Commit Stage-2 pre-grade trigger skipped: {s3_err}")

    # Build Phase 2 manifest (archive + prototypes + visual cache invalidation)
    committed_sku_set_final = {str(r.get("SKU") or "").strip() for r in all_new_rows if str(r.get("SKU") or "").strip()}
    synced_by_sku: dict[str, dict] = {}
    for nr in all_new_rows:
        s_key = str(nr.get("SKU") or "").strip()
        if s_key and s_key in committed_sku_set_final:
            synced_by_sku[s_key] = {
                "set_name": _db.normalize_set_name(nr.get("Set")),
                "subset_name": str(nr.get("Subset") or "").strip(),
                "front_file": str(nr.get("Front_File") or "").strip(),
                "back_file": str(nr.get("Back_File") or "").strip(),
                "corners_file": str(nr.get("Corners_File") or "").strip(),
            }

    paths["cache_system_dir"].mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    p2_manifest_path = paths["cache_system_dir"] / f"commit_phase2_{ts_tag}_{os.getpid()}.json"
    commit_ids_out: list[str] = []

    phase2_batches: list[dict] = []
    for rec in batch_commit_records:
        bdir = rec["batch_dir"]
        bn = rec["batch_name"]
        proto_items: list[dict] = []
        for cand in rec["proto_candidates"]:
            s_info = synced_by_sku.get(cand["sku"], {})
            final_set = s_info.get("set_name") or cand["set_name"]
            final_sub = s_info.get("subset_name") or cand["subset_name"]
            synced_front_fn = s_info.get("front_file") or ""
            init_front_fn = cand["initial_front_file"]
            old_front_fn = cand["old_front_file"]

            cand_paths: list[str] = []
            if synced_front_fn:
                cand_paths.append(str(paths["reviewed_dir"] / _cfg.sanitize_filename_part(final_set) / synced_front_fn))
            if init_front_fn:
                cand_paths.append(str(paths["reviewed_dir"] / _cfg.sanitize_filename_part(cand["set_name"]) / init_front_fn))
            if old_front_fn:
                cand_paths.append(str(bdir / old_front_fn))
                cand_paths.append(str(paths["processed_archive_dir"] / bn / old_front_fn))

            proto_items.append({
                "orig_sku": cand["orig_sku"],
                "sku": cand["sku"],
                "set_name": final_set,
                "subset_name": final_sub,
                "front_paths": cand_paths,
            })

        # Record Phase 1 commit journal entry (guarded so journal errors never block commit)
        rec_commit_id = ""
        rec_rows = [
            nr for nr in (rec.get("new_rows") or [])
            if str(nr.get("SKU") or "").strip() in committed_sku_set_final
        ]
        if rec_rows:
            try:
                from Core.undo_commit import record_commit_journal_entry

                rec_skus: list[str] = []
                rec_sets: list[str] = []
                rec_moved_files: list[dict[str, str]] = []
                for nr in rec_rows:
                    sk_v = str(nr.get("SKU") or "").strip()
                    if not sk_v:
                        continue
                    rec_skus.append(sk_v)
                    s_info = synced_by_sku.get(sk_v, {})
                    fin_set = s_info.get("set_name") or _db.normalize_set_name(nr.get("Set") or "")
                    if fin_set and fin_set not in rec_sets:
                        rec_sets.append(fin_set)
                    rec_moved_files.append({
                        "sku": sk_v,
                        "set_name": fin_set,
                        "front_file": s_info.get("front_file") or str(nr.get("Front_File") or "").strip(),
                        "back_file": s_info.get("back_file") or str(nr.get("Back_File") or "").strip(),
                        "corners_file": s_info.get("corners_file") or str(nr.get("Corners_File") or "").strip(),
                    })
                init_protos: list[dict[str, str]] = []
                g_man = rec.get("geom_manifest") if isinstance(rec.get("geom_manifest"), dict) else {}
                for p_it in proto_items:
                    sn_p = _db.normalize_set_name(p_it.get("set_name") or "")
                    sub_p = str(p_it.get("subset_name") or "").strip()
                    if sn_p and sn_p.lower() != "unknown set" and sub_p:
                        g_ent = g_man.get(str(p_it.get("orig_sku") or "")) or g_man.get(str(p_it.get("sku") or ""))
                        init_protos.append({
                            "set_name": sn_p,
                            "subset_name": sub_p,
                            "scanner_source": _db._derive_scanner_source_from_geom(g_ent),
                        })
                j_ent = record_commit_journal_entry(
                    source_batch=bn,
                    skus=rec_skus,
                    moved_files=rec_moved_files,
                    sets=rec_sets,
                    scanner_prototypes=init_protos,
                    phase2_manifest=str(p2_manifest_path),
                    journal_path=paths["inventory_file"].parent / "commit_history.json",
                )
                rec_commit_id = str(j_ent.get("commit_id") or "")
                if rec_commit_id:
                    commit_ids_out.append(rec_commit_id)
            except Exception:
                rec_commit_id = ""

        phase2_batches.append({
            "batch_name": bn,
            "commit_id": rec_commit_id,
            "batch_dir": str(bdir),
            "skip_archive": bool(rec.get("is_parked_partial", False)),
            "source_scan_dirs": rec["source_scan_dirs"],
            "proto_items": proto_items,
            "geom_manifest": rec["geom_manifest"],
        })

    p2_payload = {
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "status": "pending",
        "move_images": bool(move_images),
        "recalculate_sales_strategy": bool(defer_sales_strategy_to_phase2),
        "committed_sets": committed_sets_all,
        "batches": phase2_batches,
        "env_paths": {
            "CARDS_BASE_DIR": str(paths["base_dir"]),
            "TABULAS_SET_LIBRARY_DIR": str(paths["set_lib_dir"]),
            "TABULAS_ARCHIVE_DIR": str(paths["archive_dir"]),
            "ARCHIVE_SCAN_PATH": str(paths["archive_scan_path"]),
            "PROCESSED_ARCHIVE_DIR": str(paths["processed_archive_dir"]),
            "REVIEWED_CARDS_DIR": str(paths["reviewed_dir"]),
            "INPUT_PATH": str(paths["input_path"]),
            "FALLBACK_SCAN_PATH": str(paths["fallback_scan_path"]),
            "CACHE_DIR": str(paths["cache_dir"]),
            "INVENTORY_FILE": str(paths["inventory_file"]),
        },
    }
    _cfg.atomic_write_text(p2_manifest_path, json.dumps(p2_payload, indent=2), encoding="utf-8")

    # --- PHASE 2: Synchronous (wait_phase2=True) or Detached Background Worker ---
    phase2_res: dict[str, Any] = {}
    phase2_pid = 0
    if wait_phase2:
        phase2_res = run_phase2_from_manifest(p2_manifest_path, log_cb=log_cb)
    else:
        try:
            phase2_pid = _spawn_phase2_worker(p2_manifest_path, paths)
        except Exception as spawn_err:
            if log_cb:
                log_cb(f"  [!] Warning: Could not spawn Phase 2 detached worker ({spawn_err}); running synchronously.")
            phase2_res = run_phase2_from_manifest(p2_manifest_path, log_cb=log_cb)

    return {
        "success": True,
        "batch_names": committed_batch_names,
        "committed_batches": len(committed_batch_names),
        "committed_cards": len(all_new_rows),
        "parked_cards": total_parked_cards,
        "parked_skus": parked_skus_out,
        "remaining_parked": remaining_parked_cnt,
        "skipped_duplicate_skus": skipped_duplicate_skus,
        "moved_images": moved_images_tot,
        "skus": [str(r.get("SKU") or "") for r in all_new_rows],
        "commit_ids": commit_ids_out,
        "stage3_grading": stage3_grading_res,
        "locked_batches": [],
        "phase2_detached": bool((not wait_phase2) and phase2_pid > 0),
        "phase2_pid": phase2_pid,
        "phase2_manifest": str(p2_manifest_path),
        "archived": bool(phase2_res.get("archived", False)) if wait_phase2 else False,
        "archived_scans": bool(phase2_res.get("archived_scans", False)) if wait_phase2 else False,
        "archived_batch": bool(phase2_res.get("archived_batch", False)) if wait_phase2 else False,
        "archive_paths": phase2_res.get("archive_paths", {}) if wait_phase2 else {},
        "archive_warning": str(phase2_res.get("archive_warning", "")) if wait_phase2 else "",
        "prototypes_recorded": int(phase2_res.get("prototypes_recorded", 0) or 0) if wait_phase2 else 0,
        "sales_strategy_recalculated": bool(sales_strategy_res and sales_strategy_res.get("success")),
        "sales_strategy_summary": (sales_strategy_res or {}).get("summary", {}),
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="Tabulas Two-Phase Commit Phase 2 Worker")
    parser.add_argument("--phase2-manifest", required=True, help="Path to commit_phase2_*.json manifest")
    args = parser.parse_args()
    res = run_phase2_from_manifest(Path(args.phase2_manifest))
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
