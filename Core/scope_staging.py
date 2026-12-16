from __future__ import annotations

"""
Core/scope_staging.py — Persistent Batch Scope Staging Store, Fast `<5ms` State Engine,
& Sample Scan Image Preview Server.

Shared Contracts:
  - Persists assignments atomically to `<LIVE_BASE_DIR>/Data/batch_scope_assignments.json`
    under `Core.config.interprocess_file_lock` + `Core.config.atomic_write_text`.
  - Normalizes `scope_filters` via `Core.scope_filters.normalize_scope_filters` and supports
    explicit `scope_mode="unscoped_auto"` (or `unscoped_auto=True`) -> `scope_filters=[]`.
  - Shares fast directory-signature cached incoming-scan discovery with `launch_tabulas_hub.py`
    and queries `Core.global_scan_queue.get_active_queue_summary()` (with graceful fallback)
    so `GET /api/scan-staging/state` completes in `<5ms` on warm hits with deterministic ETag.
  - Exposes handlers for:
      * `GET  /api/scan-staging/state`
      * `GET  /api/scan-staging/sample-image?batch=<name>&side=F|B`
      * `POST /api/scan-staging/assign`
      * `POST /api/scan-staging/unassign`
      * `POST /api/scan-staging/reorder`
      * `POST /api/scan-staging/start`
"""

from collections import OrderedDict
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Optional
from urllib.parse import quote as _url_quote

from PIL import Image, ImageOps

import Core.config as _cfg
from Core.config import (
    atomic_write_text,
    get_live_base_dir,
    get_live_set_library_root,
    interprocess_file_lock,
)
from Core.scope_filters import normalize_scope_filters

__version__ = "0.26.0"

_INIT_BASE = Path(getattr(_cfg, "_INITIAL_BASE_DIR", _cfg.BASE_DIR))
_INIT_SET_LIB = Path(getattr(_cfg, "_INITIAL_SET_LIBRARY_ROOT", _cfg.SET_LIBRARY_ROOT))
_INIT_UNPROCESSED = Path(getattr(_cfg, "UNPROCESSED_CARDS_DIR", _INIT_BASE))
_IS_V24_LAYOUT = bool(getattr(_cfg, "IS_REORGANIZED_V24", False)) or (_INIT_UNPROCESSED != _INIT_BASE)

_CFG_ORIG_DATA_DIR = _INIT_BASE / "Data"
_CFG_ORIG_INPUT_PATH = (
    (_INIT_SET_LIB / "Unprocessed_Cards" / "Incoming_Scans")
    if _IS_V24_LAYOUT
    else (_INIT_BASE / "Incoming_Scans")
)
_CFG_ORIG_FALLBACK_SCAN_PATH = _INIT_BASE / "Raw_Scans"
_CFG_ORIG_BATCHES_DIR = (
    (_INIT_SET_LIB / "Unprocessed_Cards" / "Batches")
    if _IS_V24_LAYOUT
    else (_INIT_BASE / "Inventory" / "Batches")
)

_VALID_CARD_SIZES = frozenset({"auto", "standard", "mini", "oversized", "graded"})
_EXCLUDED_INCOMING_SUBDIRS = frozenset({"archive", "archive_flatbed_sheets"})

_ASSIGNMENTS_CACHE_LOCK = threading.RLock()
_ASSIGNMENTS_CACHE: dict[str, Any] = {
    "path": "",
    "mtime_ns": -1,
    "size": -1,
    "data": {},
}

_INCOMING_CACHE_LOCK = threading.RLock()
_INCOMING_CACHE: dict[str, Any] = {
    "roots_key": (),
    "dir_sig": (),
    "ts": 0.0,
    "items": [],
}

_SAMPLE_IMG_CACHE_LOCK = threading.Lock()
_SAMPLE_IMG_CACHE: OrderedDict[tuple[str, int, int, str, bool], tuple[bytes, str, str]] = OrderedDict()
_SAMPLE_IMG_CACHE_MAX = 256
_SAMPLE_MAX_EDGE_PX = 480

# Sentinel attached to `launch_tabulas_hub._discover_incoming_scans` so we can detect
# when a unit test monkeypatches `hub._discover_incoming_scans`.
_HUB_DISCOVER_WRAPPER_ATTR = "_is_scope_staging_incoming_wrapper"


# ==============================================================================
# 1. DYNAMIC PATH RESOLUTION (100% %TEMP% ISOLATION SAFE)
# ==============================================================================
def get_assignments_path() -> Path:
    """
    Resolves `<LIVE_BASE_DIR>/Data/batch_scope_assignments.json` dynamically at call time.
    Honors `CARDS_BASE_DIR` env var as well as `Core.config.BASE_DIR` / `Core.config.DATA_DIR`
    monkeypatches.
    """
    if Path(_cfg.DATA_DIR) != _CFG_ORIG_DATA_DIR:
        return Path(_cfg.DATA_DIR) / "batch_scope_assignments.json"
    return _cfg.resolve_sandbox_write_path(get_live_base_dir() / "Data" / "batch_scope_assignments.json")


def _get_live_batches_dir() -> Path:
    if Path(_cfg.BATCHES_DIR) != _CFG_ORIG_BATCHES_DIR:
        return Path(_cfg.BATCHES_DIR)
    hub_mod = sys.modules.get("launch_tabulas_hub")
    if hub_mod is not None:
        hub_batches = getattr(hub_mod, "BATCHES_DIR", None)
        if hub_batches is not None and Path(hub_batches) != _CFG_ORIG_BATCHES_DIR:
            return Path(hub_batches)
    live_sl = get_live_set_library_root()
    if live_sl != _INIT_SET_LIB:
        return live_sl / "Unprocessed_Cards" / "Batches"
    live_base = get_live_base_dir()
    if live_base != _INIT_BASE:
        cand_unp = live_sl / "Unprocessed_Cards" / "Batches"
        if cand_unp.exists():
            return cand_unp
        return live_base / "Inventory" / "Batches"
    return Path(_cfg.BATCHES_DIR)


def _get_live_scan_roots(scan_roots: Optional[list[Path]] = None) -> list[Path]:
    if scan_roots is not None:
        out: list[Path] = []
        for r in scan_roots:
            p = Path(r)
            if p not in out:
                out.append(p)
        return out

    changed_roots: list[Path] = []
    # Check monkeypatches on Core.config, launch_tabulas_hub, or Core.batch_processor
    for mod_obj in (
        _cfg,
        sys.modules.get("launch_tabulas_hub"),
        sys.modules.get("Core.batch_processor"),
    ):
        if mod_obj is None:
            continue
        in_p = getattr(mod_obj, "INPUT_PATH", None)
        fb_p = getattr(mod_obj, "FALLBACK_SCAN_PATH", None)
        if in_p is not None and Path(in_p) != _CFG_ORIG_INPUT_PATH:
            p_obj = Path(in_p)
            if p_obj not in changed_roots:
                changed_roots.append(p_obj)
        if fb_p is not None and Path(fb_p) != _CFG_ORIG_FALLBACK_SCAN_PATH:
            p_obj = Path(fb_p)
            if p_obj not in changed_roots:
                changed_roots.append(p_obj)
    if changed_roots:
        return changed_roots

    live_sl = get_live_set_library_root()
    live_base = get_live_base_dir()
    if live_sl != _INIT_SET_LIB or live_base != _INIT_BASE:
        roots: list[Path] = []
        in_live = live_sl / "Unprocessed_Cards" / "Incoming_Scans"
        fb_live = live_base / "Raw_Scans"
        roots.append(in_live)
        if fb_live != in_live:
            roots.append(fb_live)
        return roots

    roots = [Path(_cfg.INPUT_PATH)]
    fb_def = Path(_cfg.FALLBACK_SCAN_PATH)
    if fb_def not in roots:
        roots.append(fb_def)
    return roots


def clear_scope_staging_caches() -> None:
    """Clears all in-memory caches (assignments, incoming scans, sample thumbnails)."""
    with _ASSIGNMENTS_CACHE_LOCK:
        _ASSIGNMENTS_CACHE.update({"path": "", "mtime_ns": -1, "size": -1, "data": {}})
    with _INCOMING_CACHE_LOCK:
        _INCOMING_CACHE.update({"roots_key": (), "dir_sig": (), "ts": 0.0, "items": []})
    with _SAMPLE_IMG_CACHE_LOCK:
        _SAMPLE_IMG_CACHE.clear()


# ==============================================================================
# 2. NORMALIZATION & PERSISTENT STORE (`Data/batch_scope_assignments.json`)
# ==============================================================================
def _coerce_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _coerce_float(val: Any, default: float = 1.0) -> float:
    if val is None or val == "":
        return default
    try:
        v = float(val)
        return v if v >= 0.0 else default
    except Exception:
        return default


def _coerce_card_size(val: Any, default: str = "auto") -> str:
    s = str(val or default).strip().lower()
    return s if s in _VALID_CARD_SIZES else default


def _dedupe_scope_filter_sets(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicates scope filter rules case-insensitively and normalizes set casing."""
    if not rules:
        return []
    try:
        from Core.checklist_cleaner import build_canonical_set_name_lookup, normalize_set_name_casing

        canon_lkp = build_canonical_set_name_lookup()
    except Exception:
        normalize_set_name_casing = None
        canon_lkp = {"unknown set": "Unknown Set"}

    cleaned_rules: list[dict[str, Any]] = []
    for r in rules:
        if not isinstance(r, dict):
            continue
        r_copy = dict(r)
        raw_set = str(r_copy.get("set") or "").strip()
        if raw_set:
            if normalize_set_name_casing is not None:
                r_copy["set"] = normalize_set_name_casing(raw_set, canonical_lookup=canon_lkp)
            elif raw_set.casefold() == "unknown set":
                r_copy["set"] = "Unknown Set"
        cleaned_rules.append(r_copy)
    return normalize_scope_filters(cleaned_rules)


def _normalize_assignment_record(
    batch_name: str,
    raw: dict[str, Any],
    *,
    default_order: int = 1,
) -> dict[str, Any]:
    raw_mode = str(raw.get("scope_mode") or raw.get("scopeMode") or "").strip().lower()
    unscoped_flag = _coerce_bool(
        raw.get("unscoped_auto") if "unscoped_auto" in raw else raw.get("unscopedAuto"),
        False,
    )
    raw_filters = (
        raw.get("scope_filters")
        if "scope_filters" in raw
        else raw.get("scopeFilters")
    )
    if unscoped_flag or raw_mode == "unscoped_auto":
        eff_mode = "unscoped_auto"
        eff_filters: list[dict[str, Any]] = []
    else:
        eff_filters = _dedupe_scope_filter_sets(
            normalize_scope_filters(
                raw_filters,
                locked_set=raw.get("locked_set") or raw.get("lockedSet"),
                locked_subset=raw.get("locked_subset") or raw.get("lockedSubset"),
            )
        )
        eff_mode = "scoped" if eff_filters else "unscoped_auto"

    try:
        b_order = int(raw.get("batting_order") if "batting_order" in raw else raw.get("battingOrder", default_order))
    except Exception:
        b_order = default_order
    if b_order < 1:
        b_order = default_order

    assigned_at = str(raw.get("assigned_at") or raw.get("assignedAt") or "").strip()
    if not assigned_at:
        assigned_at = datetime.now().isoformat(timespec="seconds")

    return {
        "batch_name": str(batch_name).strip(),
        "assigned_at": assigned_at,
        "batting_order": b_order,
        "scope_mode": eff_mode,
        "scope_filters": eff_filters,
        "preset_name": str(raw.get("preset_name") if "preset_name" in raw else raw.get("presetName") or "").strip(),
        "fast_id_only": _coerce_bool(
            raw.get("fast_id_only") if "fast_id_only" in raw else raw.get("fastIdOnly"),
            True,
        ),
        "card_size": _coerce_card_size(
            raw.get("card_size") if "card_size" in raw else raw.get("cardSize"),
            "auto",
        ),
        "default_raw_price": _coerce_float(
            raw.get("default_raw_price") if "default_raw_price" in raw else raw.get("defaultRawPrice"),
            1.0,
        ),
        "apply_uniform_crop": _coerce_bool(
            raw.get("apply_uniform_crop") if "apply_uniform_crop" in raw else raw.get("applyUniformCrop"),
            True,
        ),
        "parallel_heavy_mode": _coerce_bool(
            raw.get("parallel_heavy_mode") if "parallel_heavy_mode" in raw else raw.get("parallelHeavyMode"),
            False,
        ),
        "auto_split_flatbed": _coerce_bool(
            raw.get("auto_split_flatbed") if "auto_split_flatbed" in raw else raw.get("autoSplitFlatbed"),
            True,
        ),
        "enable_cardsight_fallback": _coerce_bool(
            raw.get("enable_cardsight_fallback") if "enable_cardsight_fallback" in raw else raw.get("enableCardsightFallback"),
            True,
        ),
    }


def _renormalize_batting_orders(assignments: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    ordered_keys = sorted(
        assignments.keys(),
        key=lambda bn: (
            int(assignments[bn].get("batting_order") or 999999),
            bn.lower(),
            bn,
        ),
    )
    out: dict[str, dict[str, Any]] = {}
    for idx, bn in enumerate(ordered_keys, start=1):
        rec = dict(assignments[bn])
        rec["batch_name"] = bn
        rec["batting_order"] = idx
        out[bn] = rec
    return out


def _copy_assignments_map(src: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        k: {
            **v,
            "scope_filters": [dict(r) for r in (v.get("scope_filters") or [])],
        }
        for k, v in src.items()
    }


def load_scope_assignments() -> dict[str, dict[str, Any]]:
    """
    Loads `Data/batch_scope_assignments.json` with a fast `(path, mtime_ns, size)` RAM cache.
    """
    path = get_assignments_path()
    path_str = str(path)
    try:
        st = path.stat()
        mtime_ns = int(st.st_mtime_ns)
        size = int(st.st_size)
    except OSError:
        with _ASSIGNMENTS_CACHE_LOCK:
            if (
                _ASSIGNMENTS_CACHE["path"] == path_str
                and _ASSIGNMENTS_CACHE["mtime_ns"] == 0
                and _ASSIGNMENTS_CACHE["size"] == -1
            ):
                return {}
            _ASSIGNMENTS_CACHE.update({"path": path_str, "mtime_ns": 0, "size": -1, "data": {}})
        return {}

    with _ASSIGNMENTS_CACHE_LOCK:
        if (
            _ASSIGNMENTS_CACHE["path"] == path_str
            and _ASSIGNMENTS_CACHE["mtime_ns"] == mtime_ns
            and _ASSIGNMENTS_CACHE["size"] == size
        ):
            return _copy_assignments_map(_ASSIGNMENTS_CACHE["data"])

    parsed: dict[str, dict[str, Any]] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            raw_map = raw.get("assignments") if ("assignments" in raw and isinstance(raw.get("assignments"), dict) and len(raw) <= 2) else raw
            for idx, (k, v) in enumerate(raw_map.items(), start=1):
                bn = str(k or "").strip()
                if not bn or not isinstance(v, dict):
                    continue
                parsed[bn] = _normalize_assignment_record(bn, v, default_order=idx)
            parsed = _renormalize_batting_orders(parsed)
    except Exception:
        parsed = {}

    with _ASSIGNMENTS_CACHE_LOCK:
        _ASSIGNMENTS_CACHE.update(
            {
                "path": path_str,
                "mtime_ns": mtime_ns,
                "size": size,
                "data": _copy_assignments_map(parsed),
            }
        )
    return parsed


def save_scope_assignments(assignments: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """
    Persists `Data/batch_scope_assignments.json` atomically under `interprocess_file_lock`
    and refreshes the in-memory `(mtime_ns, size)` cache.
    """
    path = get_assignments_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized: dict[str, dict[str, Any]] = {}
    for idx, (k, v) in enumerate(assignments.items(), start=1):
        bn = str(k or "").strip()
        if not bn or not isinstance(v, dict):
            continue
        normalized[bn] = _normalize_assignment_record(bn, v, default_order=idx)
    normalized = _renormalize_batting_orders(normalized)

    lock_path = path.with_suffix(path.suffix + ".lock")
    payload_str = json.dumps(normalized, indent=2, ensure_ascii=False)
    with interprocess_file_lock(lock_path, timeout=15.0):
        atomic_write_text(path, payload_str, encoding="utf-8")

    try:
        st = path.stat()
        mtime_ns = int(st.st_mtime_ns)
        size = int(st.st_size)
    except OSError:
        mtime_ns = -1
        size = -1

    with _ASSIGNMENTS_CACHE_LOCK:
        _ASSIGNMENTS_CACHE.update(
            {
                "path": str(path),
                "mtime_ns": mtime_ns,
                "size": size,
                "data": _copy_assignments_map(normalized),
            }
        )
    return normalized


# ==============================================================================
# 3. FAST INCOMING SCAN DISCOVERY CACHE & QUEUE SUMMARY FALLBACK
# ==============================================================================
def _compute_scan_roots_dir_sig(roots: list[Path]) -> tuple[Any, ...]:
    sig_parts: list[Any] = []
    for root in roots:
        r_str = str(root)
        try:
            st_r = root.stat()
        except OSError:
            sig_parts.append((r_str, "missing"))
            continue
        sub_sigs: list[tuple[str, int]] = []
        try:
            with os.scandir(root) as it:
                for ent in it:
                    name = ent.name
                    if name.startswith(".") or name.lower() in _EXCLUDED_INCOMING_SUBDIRS:
                        continue
                    try:
                        if ent.is_dir():
                            sub_sigs.append((name, int(ent.stat().st_mtime_ns)))
                    except OSError:
                        continue
        except OSError:
            pass
        sub_sigs.sort()
        sig_parts.append((r_str, int(st_r.st_mtime_ns), tuple(sub_sigs)))
    return tuple(sig_parts)


def _natural_sort_key(text: str) -> list[Any]:
    import re
    parts = re.split(r"(\d+)", str(text or "").lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _scan_incoming_batches_uncached(roots: list[Path]) -> list[dict[str, Any]]:
    from Core.batch_processor import _make_discovered_batch, pair_scan_folder_inputs

    discovered_items: list[dict[str, Any]] = []
    seen_dirs: set[Path] = set()

    for root_dir in roots:
        if not root_dir.exists() or not root_dir.is_dir():
            continue
        if not _cfg.is_incoming_batch_visible(root_dir.name):
            continue
        try:
            root_resolved = root_dir.resolve()
        except Exception:
            root_resolved = root_dir

        if root_resolved not in seen_dirs:
            root_units, root_orphans = pair_scan_folder_inputs(root_dir)
            if root_units or root_orphans:
                seen_dirs.add(root_resolved)
                b_name = f"Scans_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                b_obj = _make_discovered_batch(b_name, root_dir, root_units, root_orphans)
                discovered_items.append(_discovered_obj_to_api_dict(b_obj))

        try:
            subdirs = sorted(root_dir.iterdir(), key=lambda p: _natural_sort_key(p.name))
        except OSError:
            subdirs = []

        for sub in subdirs:
            if not sub.is_dir():
                continue
            if sub.name.lower() in _EXCLUDED_INCOMING_SUBDIRS or sub.name.startswith("."):
                continue
            if not _cfg.is_incoming_batch_visible(sub.name):
                continue
            try:
                sub_resolved = sub.resolve()
            except Exception:
                sub_resolved = sub
            if sub_resolved in seen_dirs:
                continue
            sub_units, sub_orphans = pair_scan_folder_inputs(sub)
            if sub_units or sub_orphans:
                seen_dirs.add(sub_resolved)
                b_obj = _make_discovered_batch(sub.name, sub, sub_units, sub_orphans)
                discovered_items.append(_discovered_obj_to_api_dict(b_obj))

    return discovered_items


def _discovered_obj_to_api_dict(b: Any) -> dict[str, Any]:
    total_cards = int(b.total_card_units)
    samples = list(b.sample_files or [])
    return {
        "batchName": b.batch_name,
        "folderPath": str(b.folder_path),
        "pdfCount": total_cards,
        "samplePdfs": samples[:5],
        "cardCount": total_cards,
        "pngPairCount": int(b.png_pair_count),
        "jpgPairCount": int(b.jpg_pair_count),
        "pdfOnlyCount": int(b.pdf_unit_count),
        "orphanCount": len(b.orphan_files),
        "orphanFiles": [
            {"fileName": o.path.name, "reason": o.reason}
            for o in (b.orphan_files or [])
        ],
        "holderCounts": dict(b.holder_counts or {}),
        "holderBadges": list(b.holder_badges or []),
        "sampleFiles": samples,
    }


def discover_incoming_scans_cached(
    force_refresh: bool = False,
    scan_roots: Optional[list[Path]] = None,
) -> list[dict[str, Any]]:
    """
    Shared fast incoming-scans discovery with directory-mtime signature validation.
    Warm hits take `<0.4ms`; `force_refresh=True` bypasses the cache immediately.
    """
    # Honor unit tests that monkeypatch `launch_tabulas_hub._discover_incoming_scans`
    if scan_roots is None:
        hub_mod = sys.modules.get("launch_tabulas_hub")
        hub_fn = getattr(hub_mod, "_discover_incoming_scans", None) if hub_mod is not None else None
        if hub_fn is not None and not getattr(hub_fn, _HUB_DISCOVER_WRAPPER_ATTR, False):
            try:
                res_hub = hub_fn(force_refresh=force_refresh)
                if isinstance(res_hub, list):
                    return [
                        dict(x)
                        for x in res_hub
                        if isinstance(x, dict)
                        and _cfg.is_incoming_batch_visible(str(x.get("batchName") or ""))
                    ]
            except Exception:
                pass

    roots = _get_live_scan_roots(scan_roots)
    mode_key = (bool(_cfg.is_debug_mode()), bool(_cfg.is_sandbox_mode()))
    roots_key = (tuple(str(r) for r in roots), mode_key)
    dir_sig = _compute_scan_roots_dir_sig(roots)
    now_t = time.monotonic()

    if not force_refresh:
        with _INCOMING_CACHE_LOCK:
            if (
                _INCOMING_CACHE["roots_key"] == roots_key
                and _INCOMING_CACHE["dir_sig"] == dir_sig
                and (now_t - float(_INCOMING_CACHE["ts"])) < 5.0
            ):
                return [dict(item) for item in _INCOMING_CACHE["items"]]

    items = _scan_incoming_batches_uncached(roots)
    with _INCOMING_CACHE_LOCK:
        _INCOMING_CACHE.update(
            {
                "roots_key": roots_key,
                "dir_sig": dir_sig,
                "ts": time.monotonic(),
                "items": [dict(item) for item in items],
            }
        )
    return items


def _default_staging_progress() -> dict[str, Any]:
    return {
        "is_staging": False,
        "staging_job_id": "",
        "status": "idle",
        "current_batch_idx": 0,
        "total_batches": 0,
        "current_batch_name": "",
        "current_pair_idx": 0,
        "current_batch_pairs": 0,
        "staged_batches": 0,
        "staged_cards": 0,
        "total_estimated_cards": 0,
        "multifeeds_quarantined": 0,
        "elapsed_ms": 0,
        "log_file": "",
        "last_message": "",
        "error": "",
    }


def _normalize_staging_progress(raw: Any) -> dict[str, Any]:
    base = _default_staging_progress()
    if not isinstance(raw, dict):
        return base
    is_stg = bool(raw.get("is_staging", False))
    base.update(
        {
            "is_staging": is_stg,
            "staging_job_id": str(raw.get("staging_job_id") or ""),
            "status": str(raw.get("status") or ("staging" if is_stg else "idle")),
            "current_batch_idx": int(raw.get("current_batch_idx") or 0),
            "total_batches": int(raw.get("total_batches") or 0),
            "current_batch_name": str(raw.get("current_batch_name") or ""),
            "current_pair_idx": int(raw.get("current_pair_idx") or 0),
            "current_batch_pairs": int(raw.get("current_batch_pairs") or 0),
            "staged_batches": int(raw.get("staged_batches") or 0),
            "staged_cards": int(raw.get("staged_cards") or 0),
            "total_estimated_cards": int(raw.get("total_estimated_cards") or 0),
            "multifeeds_quarantined": int(raw.get("multifeeds_quarantined") or 0),
            "elapsed_ms": int(raw.get("elapsed_ms") or 0),
            "log_file": str(raw.get("log_file") or ""),
            "last_message": str(raw.get("last_message") or ""),
            "error": str(raw.get("error") or ""),
        }
    )
    return base


def _default_queue_summary() -> dict[str, Any]:
    return {
        "is_running": False,
        "is_staging": False,
        "is_paused": False,
        "queue_state": "idle",
        "can_resume": False,
        "remaining_cards": 0,
        "stage2_remaining": 0,
        "stage2_unqueued_confirmed": 0,
        "staging_progress": _default_staging_progress(),
        "total_cards": 0,
        "completed_cards": 0,
        "done_cards": 0,
        "quarantined_cards": 0,
        "pending_cards": 0,
        "claimed_cards": 0,
        "active_workers": 0,
        "worker_ids": [],
        "per_batch_progress": [],
    }


def _resolve_global_scan_queue_module() -> Any:
    mod = sys.modules.get("Core.global_scan_queue")
    if mod is not None:
        return mod
    import importlib

    return importlib.import_module("Core.global_scan_queue")


def _safe_get_active_queue_summary() -> dict[str, Any]:
    try:
        _gsq_mod = _resolve_global_scan_queue_module()
        get_sum_fn = getattr(_gsq_mod, "get_active_queue_summary", None)
        raw = get_sum_fn() if callable(get_sum_fn) else None
        if isinstance(raw, dict):
            out = _default_queue_summary()
            out.update(raw)
            out["staging_progress"] = _normalize_staging_progress(raw.get("staging_progress"))
            if out["staging_progress"]["is_staging"]:
                out["is_staging"] = True
                out["is_running"] = True
            else:
                out["is_staging"] = bool(raw.get("is_staging", False))
            if not isinstance(out.get("per_batch_progress"), list):
                out["per_batch_progress"] = []
            if not isinstance(out.get("worker_ids"), list):
                out["worker_ids"] = []
            return out
    except Exception:
        pass
    return _default_queue_summary()


# ==============================================================================
# 4. STAGING STATE PARTITIONING, COMPLETED PRUNING & ETAG REVISION
# ==============================================================================
def _build_dual_case_batch_item(inc: dict[str, Any]) -> dict[str, Any]:
    b_name = str(inc.get("batchName") or inc.get("batch_name") or "").strip()
    folder_path = str(inc.get("folderPath") or inc.get("folder_path") or "")
    card_count = int(inc.get("cardCount") if "cardCount" in inc else inc.get("card_count", 0) or 0)
    png_cnt = int(inc.get("pngPairCount") if "pngPairCount" in inc else inc.get("png_pair_count", 0) or 0)
    jpg_cnt = int(inc.get("jpgPairCount") if "jpgPairCount" in inc else inc.get("jpg_pair_count", 0) or 0)
    pdf_cnt = int(inc.get("pdfOnlyCount") if "pdfOnlyCount" in inc else inc.get("pdf_unit_count", 0) or 0)
    orphan_cnt = int(inc.get("orphanCount") if "orphanCount" in inc else inc.get("orphan_count", 0) or 0)
    orphan_files = list(inc.get("orphanFiles") if "orphanFiles" in inc else inc.get("orphan_files") or [])
    holder_counts = dict(inc.get("holderCounts") if "holderCounts" in inc else inc.get("holder_counts") or {})
    holder_badges = list(inc.get("holderBadges") if "holderBadges" in inc else inc.get("holder_badges") or [])
    sample_files = list(inc.get("sampleFiles") if "sampleFiles" in inc else inc.get("sample_files") or [])
    sample_url = f"/api/scan-staging/sample-image?batch={_url_quote(b_name, safe='')}&side=F"

    return {
        # snake_case
        "batch_name": b_name,
        "folder_path": folder_path,
        "card_count": card_count,
        "png_pair_count": png_cnt,
        "jpg_pair_count": jpg_cnt,
        "pdf_unit_count": pdf_cnt,
        "orphan_count": orphan_cnt,
        "orphan_files": orphan_files,
        "holder_counts": holder_counts,
        "holder_badges": holder_badges,
        "sample_files": sample_files,
        "sample_image_url": sample_url,
        # camelCase
        "batchName": b_name,
        "folderPath": folder_path,
        "cardCount": card_count,
        "pngPairCount": png_cnt,
        "jpgPairCount": jpg_cnt,
        "pdfOnlyCount": pdf_cnt,
        "pdfCount": card_count,
        "orphanCount": orphan_cnt,
        "orphanFiles": orphan_files,
        "holderCounts": holder_counts,
        "holderBadges": holder_badges,
        "sampleFiles": sample_files,
        "samplePdfs": sample_files[:5],
        "sampleImageUrl": sample_url,
    }


def _resolve_batch_dir_for_name(batches_dir: Path, batch_name: str) -> Path:
    """Resolves `Batches/<batch_name>` supporting both exact names and `sanitize_filename_part` underscores."""
    exact = batches_dir / batch_name
    if exact.is_dir():
        return exact
    san = _cfg.sanitize_filename_part(batch_name)
    if san and san != batch_name:
        cand = batches_dir / san
        if cand.is_dir():
            return cand
    if san and batches_dir.is_dir():
        try:
            for d in batches_dir.iterdir():
                if d.is_dir() and _cfg.sanitize_filename_part(d.name) == san:
                    return d
        except OSError:
            pass
    return batches_dir / (san or batch_name)


def _is_batch_already_completed_on_disk(
    batch_name: str,
    card_count: int,
    batches_dir: Path,
    progress_entry: Optional[dict[str, Any]],
) -> bool:
    """
    Returns True ONLY when a batch has an active uncommitted output folder in `Batches/`
    that is `READY_FOR_REVIEW` and accounts for all `card_count` incoming pairs in `.processed_pdfs.json`
    (or `card_count <= 0` when raw scans were archived).
    Never returns True if `Batches/<batch>` was cleared/deleted or if new scans were redropped after commit!
    """
    b_dir = _resolve_batch_dir_for_name(batches_dir, batch_name)
    if not b_dir.is_dir():
        return False
    if (b_dir / "_COMMITTED.lock").is_file():
        return card_count <= 0

    is_ready_status = False
    if progress_entry is not None:
        st_q = str(progress_entry.get("status") or "").strip()
        pend = int(progress_entry.get("pending_cards") or 0)
        clm = int(progress_entry.get("claimed_cards") or 0)
        tot = int(progress_entry.get("total_cards") or 0)
        if st_q == "READY_FOR_REVIEW" and pend == 0 and clm == 0 and tot > 0:
            if (b_dir / "Batch_Inventory_Manifest.csv").is_file() or (b_dir / "ingest_report.json").is_file():
                is_ready_status = True

    if not is_ready_status:
        for rep_name in ("ingest_report.json", "batch_ingest_report.json"):
            rep_p = b_dir / rep_name
            if not rep_p.is_file():
                continue
            try:
                rep = json.loads(rep_p.read_text(encoding="utf-8-sig"))
                if isinstance(rep, dict) and str(rep.get("status") or "") == "READY_FOR_REVIEW":
                    is_ready_status = True
                    break
            except Exception:
                continue

    if not is_ready_status:
        return False
    if card_count <= 0:
        return True

    # Check if all incoming pairs are already accounted for in `.processed_pdfs.json`
    proc_p = b_dir / ".processed_pdfs.json"
    if proc_p.is_file():
        try:
            proc_map = json.loads(proc_p.read_text(encoding="utf-8-sig"))
            if isinstance(proc_map, dict) and len(proc_map) >= card_count:
                return True
        except Exception:
            pass
    return False


def _default_queue_progress(card_count: int = 0) -> dict[str, Any]:
    return {
        "status": "unstarted",
        "total_cards": int(card_count),
        "completed_cards": 0,
        "done_cards": 0,
        "quarantined_cards": 0,
        "pending_cards": 0,
        "claimed_cards": 0,
        "active_workers": 0,
        "is_locked_by_scan_ingest": False,
        "first_sku": "",
        "last_sku": "",
    }


def _normalize_queue_progress(raw: Optional[dict[str, Any]], fallback_cards: int = 0) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _default_queue_progress(fallback_cards)
    return {
        "status": str(raw.get("status") or "staged"),
        "total_cards": int(raw.get("total_cards") or fallback_cards or 0),
        "completed_cards": int(raw.get("completed_cards") or 0),
        "done_cards": int(raw.get("done_cards") or 0),
        "quarantined_cards": int(raw.get("quarantined_cards") or 0),
        "pending_cards": int(raw.get("pending_cards") or 0),
        "claimed_cards": int(raw.get("claimed_cards") or 0),
        "active_workers": int(raw.get("active_workers") or 0),
        "is_locked_by_scan_ingest": bool(raw.get("is_locked_by_scan_ingest", False)),
        "first_sku": str(raw.get("first_sku") or ""),
        "last_sku": str(raw.get("last_sku") or ""),
    }


def _compute_staging_revision(
    unassigned_batches: list[dict[str, Any]],
    scoped_batches: list[dict[str, Any]],
    queue_summary: dict[str, Any],
    scan_roots_sig: Optional[tuple[Any, ...]] = None,
) -> str:
    sig_payload = {
        "r": scan_roots_sig if scan_roots_sig is not None else _compute_scan_roots_dir_sig(_get_live_scan_roots()),
        "u": [
            (
                b["batch_name"],
                b["card_count"],
                b["orphan_count"],
                b["holder_badges"],
            )
            for b in unassigned_batches
        ],
        "s": [
            (
                b["batch_name"],
                b["batting_order"],
                b["scope_mode"],
                b["scope_filters"],
                b["preset_name"],
                b["fast_id_only"],
                b["card_size"],
                b["default_raw_price"],
                b["apply_uniform_crop"],
                b["parallel_heavy_mode"],
                b["auto_split_flatbed"],
                b["enable_cardsight_fallback"],
                b["card_count"],
                b["queue_progress"],
            )
            for b in scoped_batches
        ],
        "q": {
            "is_running": bool(queue_summary.get("is_running", False)),
            "is_staging": bool(queue_summary.get("is_staging", False)),
            "staging_progress": queue_summary.get("staging_progress", {}),
            "total_cards": int(queue_summary.get("total_cards", 0) or 0),
            "completed_cards": int(queue_summary.get("completed_cards", 0) or 0),
            "active_workers": int(queue_summary.get("active_workers", 0) or 0),
            "per_batch_progress": queue_summary.get("per_batch_progress", []),
        },
    }
    raw_bytes = json.dumps(sig_payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return f"ss-{hashlib.sha1(raw_bytes).hexdigest()[:16]}"


def get_scan_staging_state(*, force_refresh: bool = False) -> dict[str, Any]:
    """
    Computes the partitioned 3-section staging state (`unassigned_batches`, `scoped_batches`,
    `active_queue_summary`, `revision`) in `<5ms` on warm cache hits.
    """
    incoming_list = discover_incoming_scans_cached(force_refresh=force_refresh)
    assignments = load_scope_assignments()
    queue_summary = _safe_get_active_queue_summary()
    batches_dir = _get_live_batches_dir()

    progress_by_batch: dict[str, dict[str, Any]] = {}
    progress_by_sanitized: dict[str, dict[str, Any]] = {}
    for p_entry in queue_summary.get("per_batch_progress") or []:
        if isinstance(p_entry, dict):
            bn = str(p_entry.get("batch_name") or "").strip()
            if bn:
                progress_by_batch[bn] = p_entry
                progress_by_sanitized.setdefault(_cfg.sanitize_filename_part(bn), p_entry)

    def _lookup_progress(b_nm: str) -> Optional[dict[str, Any]]:
        return progress_by_batch.get(b_nm) or progress_by_sanitized.get(_cfg.sanitize_filename_part(b_nm))

    queue_is_running = bool(queue_summary.get("is_running", False))
    incoming_by_name: dict[str, dict[str, Any]] = {}
    for inc in incoming_list:
        bn = str(inc.get("batchName") or inc.get("batch_name") or "").strip()
        if bn:
            incoming_by_name[bn] = inc

    # If a folder with raw scan files is physically sitting in Incoming_Scans, is NOT already
    # an active READY_FOR_REVIEW uncommitted batch on disk (e.g. it was cleared, cancelled, or
    # redropped after commit), and its historical SQLite row is NOT actively staging/running/mid-claim,
    # purge the stale SQLite row so the live folder is never hidden or skipped!
    cleared_stale_any = False
    gsq_mod = _resolve_global_scan_queue_module()
    clear_stale_fn = getattr(gsq_mod, "clear_stale_completed_batch_for_redrop", None) if gsq_mod is not None else None
    for bn, inc_entry in incoming_by_name.items():
        inc_cards = int(inc_entry.get("cardCount") or 0)
        if inc_cards <= 0:
            continue
        p_ent = _lookup_progress(bn)
        if p_ent is None:
            continue
        p_status = str(p_ent.get("status") or "").strip()
        is_active_p = (
            p_status in ("staging", "staged", "running")
            or int(p_ent.get("pending_cards") or 0) > 0
            or int(p_ent.get("claimed_cards") or 0) > 0
        )
        if not is_active_p and callable(clear_stale_fn):
            if not _is_batch_already_completed_on_disk(bn, inc_cards, batches_dir, p_ent):
                try:
                    if clear_stale_fn(bn):
                        progress_by_batch.pop(bn, None)
                        progress_by_sanitized.pop(_cfg.sanitize_filename_part(bn), None)
                        cleared_stale_any = True
                except Exception:
                    pass
    if cleared_stale_any:
        queue_summary = _safe_get_active_queue_summary()
        queue_is_running = bool(queue_summary.get("is_running", False))
        progress_by_batch = {}
        progress_by_sanitized = {}
        for p_entry in queue_summary.get("per_batch_progress") or []:
            if isinstance(p_entry, dict):
                bn_p = str(p_entry.get("batch_name") or "").strip()
                if bn_p:
                    progress_by_batch[bn_p] = p_entry
                    progress_by_sanitized.setdefault(_cfg.sanitize_filename_part(bn_p), p_entry)

    # Auto-prune stale completed assignments so ghosts don't linger across reloads
    pruned_keys: list[str] = []
    for bn in list(assignments.keys()):
        p_ent = _lookup_progress(bn)
        p_status = str((p_ent or {}).get("status") or "").strip()
        is_active_in_queue = (
            p_ent is not None
            and (
                p_status in ("staging", "staged", "running")
                or int(p_ent.get("pending_cards") or 0) > 0
                or int(p_ent.get("claimed_cards") or 0) > 0
                or int(p_ent.get("stage2_pending") or 0) > 0
                or int(p_ent.get("stage2_active") or 0) > 0
            )
        )
        if is_active_in_queue:
            continue

        inc_entry = incoming_by_name.get(bn)
        if inc_entry is None:
            # No longer in Incoming_Scans: keep visible ONLY while a queue run is actively in progress
            # and this batch just finished READY_FOR_REVIEW; prune once idle or unqueued.
            if not (queue_is_running and p_status == "READY_FOR_REVIEW"):
                pruned_keys.append(bn)
        else:
            inc_cards = int(inc_entry.get("cardCount") or 0)
            is_done_disk = _is_batch_already_completed_on_disk(bn, inc_cards, batches_dir, p_ent)
            if is_done_disk and not queue_is_running:
                pruned_keys.append(bn)

    if pruned_keys:
        for pk in pruned_keys:
            assignments.pop(pk, None)
        assignments = save_scope_assignments(assignments)

    # Partition unassigned incoming batches
    assigned_sanitized = {_cfg.sanitize_filename_part(k) for k in assignments.keys()}
    unassigned_batches: list[dict[str, Any]] = []
    for inc in incoming_list:
        bn = str(inc.get("batchName") or inc.get("batch_name") or "").strip()
        if not bn or bn in assignments or _cfg.sanitize_filename_part(bn) in assigned_sanitized:
            continue
        p_ent = _lookup_progress(bn)
        if p_ent is not None and (
            str(p_ent.get("status") or "") in ("staging", "staged", "running")
            or int(p_ent.get("pending_cards") or 0) > 0
            or int(p_ent.get("claimed_cards") or 0) > 0
        ):
            continue
        inc_cards = int(inc.get("cardCount") or 0)
        if _is_batch_already_completed_on_disk(bn, inc_cards, batches_dir, p_ent):
            continue
        unassigned_batches.append(_build_dual_case_batch_item(inc))

    # Partition scoped & ready batches sorted by (batting_order ASC, batch_name ASC)
    scoped_batches: list[dict[str, Any]] = []
    ordered_scoped_names = sorted(
        assignments.keys(),
        key=lambda bn: (
            int(assignments[bn].get("batting_order") or 999999),
            bn.lower(),
            bn,
        ),
    )
    for norm_order, bn in enumerate(ordered_scoped_names, start=1):
        rec = assignments[bn]
        inc = incoming_by_name.get(bn)
        p_ent = _lookup_progress(bn)
        if inc is not None:
            base_item = _build_dual_case_batch_item(inc)
        else:
            q_cards = int((p_ent or {}).get("total_cards") or 0)
            base_item = _build_dual_case_batch_item(
                {
                    "batchName": bn,
                    "folderPath": "",
                    "cardCount": q_cards,
                    "pngPairCount": 0,
                    "jpgPairCount": 0,
                    "pdfOnlyCount": 0,
                    "orphanCount": 0,
                    "orphanFiles": [],
                    "holderCounts": {},
                    "holderBadges": [],
                    "sampleFiles": [],
                }
            )
        base_item.update(
            {
                "assigned_at": rec["assigned_at"],
                "batting_order": norm_order,
                "scope_mode": rec["scope_mode"],
                "scope_filters": [dict(r) for r in (rec.get("scope_filters") or [])],
                "preset_name": rec["preset_name"],
                "fast_id_only": bool(rec["fast_id_only"]),
                "card_size": rec["card_size"],
                "default_raw_price": float(rec["default_raw_price"]),
                "apply_uniform_crop": bool(rec["apply_uniform_crop"]),
                "parallel_heavy_mode": bool(rec["parallel_heavy_mode"]),
                "auto_split_flatbed": bool(rec["auto_split_flatbed"]),
                "enable_cardsight_fallback": bool(rec["enable_cardsight_fallback"]),
                "queue_progress": _normalize_queue_progress(p_ent, fallback_cards=base_item["card_count"]),
            }
        )
        scoped_batches.append(base_item)

    revision = _compute_staging_revision(unassigned_batches, scoped_batches, queue_summary)
    return {
        "ok": True,
        "success": True,
        "revision": revision,
        "unassigned_batches": unassigned_batches,
        "scoped_batches": scoped_batches,
        "active_queue_summary": queue_summary,
    }


# ==============================================================================
# 5. SAMPLE IMAGE THUMBNAIL ENGINE (`GET /api/scan-staging/sample-image`)
# ==============================================================================
def _resolve_incoming_batch_folder(batch_name: str) -> Optional[Path]:
    bn = str(batch_name or "").strip()
    if not bn or "/" in bn or "\\" in bn or ".." in bn:
        return None
    for inc in discover_incoming_scans_cached(force_refresh=False):
        if str(inc.get("batchName") or "").strip() == bn:
            fp_str = str(inc.get("folderPath") or "").strip()
            if not fp_str:
                continue
            cand = Path(fp_str)
            try:
                cand_res = cand.resolve()
                for root in _get_live_scan_roots():
                    try:
                        if cand_res.is_relative_to(root.resolve()) and cand_res.is_dir():
                            return cand_res
                    except (OSError, ValueError):
                        continue
            except (OSError, ValueError):
                continue
    return None


def get_sample_image_response(
    batch_name: str,
    side: str = "F",
    *,
    full: bool = False,
) -> dict[str, Any]:
    """
    Safely resolves the first paired card image (Front or Back) for an incoming scan batch,
    returning a cached ~480px JPEG thumbnail (or full image if `full=True`) with ETag.
    """
    bn = str(batch_name or "").strip()
    if not bn or "/" in bn or "\\" in bn or ".." in bn:
        return {"status": 404, "error": "Invalid or unknown incoming batch."}

    folder = _resolve_incoming_batch_folder(bn)
    if folder is None:
        return {"status": 404, "error": f"Incoming batch not found: {bn}"}

    side_norm = "B" if str(side or "F").strip().upper() in ("B", "BACK", "2") else "F"

    from Core.batch_processor import pair_scan_folder_inputs

    units, _ = pair_scan_folder_inputs(folder)
    if not units:
        return {"status": 404, "error": f"No paired scan units found in batch: {bn}"}

    unit = units[0]
    if unit.unit_type == "pdf":
        target_path = Path(unit.front_path)
    elif side_norm == "B" and unit.back_path is not None and Path(unit.back_path).is_file():
        target_path = Path(unit.back_path)
    else:
        target_path = Path(unit.front_path)

    try:
        resolved_target = target_path.resolve()
        if not resolved_target.is_relative_to(folder.resolve()) or not resolved_target.is_file():
            return {"status": 404, "error": f"Sample file missing for batch: {bn}"}
        st = resolved_target.stat()
    except (OSError, ValueError):
        return {"status": 404, "error": f"Sample file inaccessible for batch: {bn}"}

    cache_key = (str(resolved_target), int(st.st_mtime_ns), int(st.st_size), side_norm, bool(full))
    with _SAMPLE_IMG_CACHE_LOCK:
        cached = _SAMPLE_IMG_CACHE.get(cache_key)
        if cached is not None:
            _SAMPLE_IMG_CACHE.move_to_end(cache_key)
            img_bytes, mime, etag = cached
            return {"status": 200, "bytes": img_bytes, "mime": mime, "etag": etag}

    img_bytes: bytes
    mime = "image/jpeg"
    try:
        if unit.unit_type == "pdf":
            from Core.vision_grader import render_pdf_page_to_pil

            page_idx = 1 if side_norm == "B" else 0
            dpi = 200 if full else 160
            pil_img = render_pdf_page_to_pil(resolved_target, page_index=page_idx, dpi=dpi)
            if pil_img is None and page_idx == 1:
                pil_img = render_pdf_page_to_pil(resolved_target, page_index=0, dpi=dpi)
            if pil_img is None:
                return {"status": 404, "error": f"Could not rasterize PDF sample for batch: {bn}"}
            rgb = pil_img.convert("RGB")
            if not full:
                rgb.thumbnail((_SAMPLE_MAX_EDGE_PX, _SAMPLE_MAX_EDGE_PX), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85, optimize=True)
            img_bytes = buf.getvalue()
        elif full:
            suf = resolved_target.suffix.lower()
            if suf == ".png":
                mime = "image/png"
            elif suf in (".jpg", ".jpeg"):
                mime = "image/jpeg"
            elif suf == ".webp":
                mime = "image/webp"
            else:
                mime = "application/octet-stream"
            img_bytes = resolved_target.read_bytes()
        else:
            with Image.open(resolved_target) as im:
                fixed = ImageOps.exif_transpose(im)
                rgb = fixed.convert("RGB")
                rgb.thumbnail((_SAMPLE_MAX_EDGE_PX, _SAMPLE_MAX_EDGE_PX), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=85, optimize=True)
                img_bytes = buf.getvalue()
    except Exception as exc:
        return {"status": 500, "error": f"Failed to render sample image: {exc}"}

    etag_raw = f"{resolved_target}|{st.st_mtime_ns}|{st.st_size}|{side_norm}|{int(bool(full))}".encode("utf-8")
    etag = f"si-{hashlib.sha1(etag_raw).hexdigest()[:16]}"

    with _SAMPLE_IMG_CACHE_LOCK:
        _SAMPLE_IMG_CACHE[cache_key] = (img_bytes, mime, etag)
        _SAMPLE_IMG_CACHE.move_to_end(cache_key)
        while len(_SAMPLE_IMG_CACHE) > _SAMPLE_IMG_CACHE_MAX:
            _SAMPLE_IMG_CACHE.popitem(last=False)

    return {"status": 200, "bytes": img_bytes, "mime": mime, "etag": etag}


# ==============================================================================
# 6. MUTATION OPERATIONS (`assign`, `unassign`, `reorder`, `start`)
# ==============================================================================
def _extract_batch_names_list(payload: dict[str, Any]) -> list[str]:
    raw_names = (
        payload.get("batch_names")
        if "batch_names" in payload
        else payload.get("batchNames")
    )
    out: list[str] = []
    if isinstance(raw_names, (list, tuple)):
        for x in raw_names:
            s = str(x or "").strip()
            if s and s not in out:
                out.append(s)
    single = str(
        payload.get("batch_name")
        or payload.get("batchName")
        or payload.get("batch")
        or ""
    ).strip()
    if single and single not in out:
        out.append(single)
    return out


def assign_batch_scopes(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        return 400, {"ok": False, "success": False, "error": "JSON object payload required."}

    batch_names = _extract_batch_names_list(payload)
    if not batch_names:
        return 400, {"ok": False, "success": False, "error": "Select at least one batch (`batch_names`)."}

    raw_mode = str(payload.get("scope_mode") or payload.get("scopeMode") or "").strip().lower()
    unscoped_auto = _coerce_bool(
        payload.get("unscoped_auto") if "unscoped_auto" in payload else payload.get("unscopedAuto"),
        False,
    )
    raw_filters = (
        payload.get("scope_filters")
        if "scope_filters" in payload
        else (payload.get("scopeFilters") if "scopeFilters" in payload else payload.get("filters"))
    )

    if unscoped_auto or raw_mode == "unscoped_auto":
        eff_mode = "unscoped_auto"
        eff_filters: list[dict[str, Any]] = []
    else:
        eff_filters = _dedupe_scope_filter_sets(
            normalize_scope_filters(
                raw_filters,
                locked_set=payload.get("locked_set") or payload.get("lockedSet"),
                locked_subset=payload.get("locked_subset") or payload.get("lockedSubset"),
            )
        )
        if not eff_filters:
            return 400, {
                "ok": False,
                "success": False,
                "error": "Select at least one set in Scope Builder or use Auto / All Sets (`unscoped_auto=true`).",
            }
        eff_mode = "scoped"

    incoming_names = {
        str(b.get("batchName") or "").strip()
        for b in discover_incoming_scans_cached(force_refresh=False)
    }

    lock_path = get_assignments_path().with_suffix(".json.lock")
    with interprocess_file_lock(lock_path, timeout=15.0):
        assignments = load_scope_assignments()
        unknown = [bn for bn in batch_names if bn not in incoming_names and bn not in assignments]
        if unknown:
            return 404, {
                "ok": False,
                "success": False,
                "error": f"Unknown incoming batch(es): {', '.join(unknown)}",
            }

        max_order = max((int(v.get("batting_order") or 0) for v in assignments.values()), default=0)
        now_iso = datetime.now().isoformat(timespec="seconds")

        for bn in batch_names:
            existing = assignments.get(bn)
            if existing is not None:
                order = int(existing.get("batting_order") or 0)
                if order < 1:
                    max_order += 1
                    order = max_order
                merged = dict(existing)
            else:
                max_order += 1
                order = max_order
                merged = {}

            merged.update(
                {
                    "batch_name": bn,
                    "assigned_at": now_iso,
                    "batting_order": order,
                    "scope_mode": eff_mode,
                    "scope_filters": eff_filters,
                }
            )
            for snake_k, camel_k in (
                ("preset_name", "presetName"),
                ("fast_id_only", "fastIdOnly"),
                ("card_size", "cardSize"),
                ("default_raw_price", "defaultRawPrice"),
                ("apply_uniform_crop", "applyUniformCrop"),
                ("parallel_heavy_mode", "parallelHeavyMode"),
                ("auto_split_flatbed", "autoSplitFlatbed"),
                ("enable_cardsight_fallback", "enableCardsightFallback"),
            ):
                if snake_k in payload:
                    merged[snake_k] = payload[snake_k]
                elif camel_k in payload:
                    merged[snake_k] = payload[camel_k]

            assignments[bn] = _normalize_assignment_record(bn, merged, default_order=order)

        save_scope_assignments(assignments)

    return 200, get_scan_staging_state(force_refresh=False)


def unassign_batch_scopes(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        return 400, {"ok": False, "success": False, "error": "JSON object payload required."}

    unassign_all = _coerce_bool(payload.get("all"), False)
    force = _coerce_bool(payload.get("force"), False)
    batch_names = _extract_batch_names_list(payload)

    if not unassign_all and not batch_names:
        return 400, {"ok": False, "success": False, "error": "Specify `batch_names`, `batch_name`, or `all=true`."}

    queue_summary = _safe_get_active_queue_summary()
    active_map: dict[str, dict[str, Any]] = {}
    for p_ent in queue_summary.get("per_batch_progress") or []:
        if isinstance(p_ent, dict):
            bn = str(p_ent.get("batch_name") or "").strip()
            if bn:
                active_map[bn] = p_ent

    lock_path = get_assignments_path().with_suffix(".json.lock")
    with interprocess_file_lock(lock_path, timeout=15.0):
        assignments = load_scope_assignments()
        targets = list(assignments.keys()) if unassign_all else [bn for bn in batch_names if bn in assignments]

        if not force:
            locked_running: list[str] = []
            for bn in targets:
                p_ent = active_map.get(bn)
                if p_ent is None:
                    continue
                st_q = str(p_ent.get("status") or "").strip()
                pend = int(p_ent.get("pending_cards") or 0)
                clm = int(p_ent.get("claimed_cards") or 0)
                if st_q in ("staging", "staged", "running") or pend > 0 or clm > 0:
                    locked_running.append(bn)
            if locked_running:
                return 409, {
                    "ok": False,
                    "success": False,
                    "error": f"Cannot unassign active queued/running batch(es): {', '.join(locked_running)}",
                    "locked_batches": locked_running,
                }

        for bn in targets:
            assignments.pop(bn, None)

        save_scope_assignments(assignments)

    return 200, get_scan_staging_state(force_refresh=False)


def reorder_scoped_batches(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        return 400, {"ok": False, "success": False, "error": "JSON object payload required."}

    ordered_list = (
        payload.get("ordered_batch_names")
        if "ordered_batch_names" in payload
        else (payload.get("orderedBatchNames") if "orderedBatchNames" in payload else payload.get("batch_names"))
    )

    lock_path = get_assignments_path().with_suffix(".json.lock")
    with interprocess_file_lock(lock_path, timeout=15.0):
        assignments = load_scope_assignments()
        current_order = sorted(
            assignments.keys(),
            key=lambda bn: (int(assignments[bn].get("batting_order") or 999999), bn.lower(), bn),
        )
        if not current_order:
            return 200, get_scan_staging_state(force_refresh=False)

        new_order: list[str]
        if isinstance(ordered_list, (list, tuple)) and ordered_list:
            seen: set[str] = set()
            new_order = []
            for item in ordered_list:
                bn = str(item or "").strip()
                if bn in assignments and bn not in seen:
                    seen.add(bn)
                    new_order.append(bn)
            for bn in current_order:
                if bn not in seen:
                    seen.add(bn)
                    new_order.append(bn)
        else:
            target_bn = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            if not target_bn or target_bn not in assignments:
                return 404, {
                    "ok": False,
                    "success": False,
                    "error": f"Scoped batch not found for reorder: {target_bn or '(empty)'}",
                }
            idx = current_order.index(target_bn)
            new_order = list(current_order)

            if "new_index" in payload or "newIndex" in payload:
                raw_idx = payload.get("new_index") if "new_index" in payload else payload.get("newIndex")
                try:
                    dest_idx = max(0, min(len(new_order) - 1, int(raw_idx)))
                except Exception:
                    return 400, {"ok": False, "success": False, "error": "Invalid `new_index`."}
                item = new_order.pop(idx)
                new_order.insert(dest_idx, item)
            else:
                direction = str(payload.get("direction") or "").strip().lower()
                if direction == "up":
                    if idx > 0:
                        new_order[idx - 1], new_order[idx] = new_order[idx], new_order[idx - 1]
                elif direction == "down":
                    if idx < len(new_order) - 1:
                        new_order[idx + 1], new_order[idx] = new_order[idx], new_order[idx + 1]
                elif direction == "top":
                    item = new_order.pop(idx)
                    new_order.insert(0, item)
                elif direction == "bottom":
                    item = new_order.pop(idx)
                    new_order.append(item)
                else:
                    return 400, {
                        "ok": False,
                        "success": False,
                        "error": "Provide `ordered_batch_names` or `direction` ('up'|'down'|'top'|'bottom') / `new_index`.",
                    }

        for pos, bn in enumerate(new_order, start=1):
            assignments[bn]["batting_order"] = pos
        save_scope_assignments(assignments)

    return 200, get_scan_staging_state(force_refresh=False)


def start_scoped_batches(payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
    body = payload if isinstance(payload, dict) else {}
    db_path = Path(body["db_path"]) if body.get("db_path") else None
    auto_spawn = _coerce_bool(body.get("auto_spawn_workers"), True)

    try:
        _gsq_mod = _resolve_global_scan_queue_module()
    except ImportError as exc:
        return 501, {"ok": False, "success": False, "error": f"global_scan_queue module unavailable: {exc}"}

    # Auto-unpause UP FRONT whenever Process Scoped Batches / Start Queue is invoked!
    clear_pause_fn = getattr(_gsq_mod, "clear_all_scan_queue_pause_states", None)
    was_paused_before = False
    if callable(clear_pause_fn):
        try:
            pause_res = clear_pause_fn(db_path)
            was_paused_before = bool((pause_res or {}).get("was_paused"))
        except Exception:
            pass

    state = get_scan_staging_state(force_refresh=False)
    scoped = list(state.get("scoped_batches") or [])
    unassigned = list(state.get("unassigned_batches") or [])
    requested_names = _extract_batch_names_list(body)
    auto_assign_flag = _coerce_bool(
        body.get("auto_assign_unassigned")
        if "auto_assign_unassigned" in body
        else body.get("_allow_auto_stage_unassigned"),
        False,
    )

    # Auto-stage requested (or unassigned when auto_assign_flag=True) incoming folders if not yet scoped
    scoped_san_map = {_cfg.sanitize_filename_part(b["batch_name"]): b["batch_name"] for b in scoped}
    unassigned_by_san = {_cfg.sanitize_filename_part(u["batch_name"]): u["batch_name"] for u in unassigned}
    to_auto_assign: list[str] = []
    if requested_names:
        for rn in requested_names:
            rn_san = _cfg.sanitize_filename_part(rn)
            if rn not in {b["batch_name"] for b in scoped} and rn_san not in scoped_san_map:
                if rn_san in unassigned_by_san:
                    to_auto_assign.append(unassigned_by_san[rn_san])
    elif not scoped and unassigned and auto_assign_flag:
        to_auto_assign = [u["batch_name"] for u in unassigned]

    if to_auto_assign:
        raw_rules = body.get("scope_filters") if isinstance(body.get("scope_filters"), list) else []
        use_unscoped = len(raw_rules) == 0 or bool(body.get("unscoped_auto"))
        asg_code, asg_state = assign_batch_scopes(
            {
                "batch_names": to_auto_assign,
                "scope_mode": "unscoped_auto" if use_unscoped else "scoped",
                "unscoped_auto": use_unscoped,
                "scope_filters": [] if use_unscoped else raw_rules,
                "preset_name": str(body.get("preset_name") or ""),
                "fast_id_only": body.get("fast_id_only", True),
                "card_size": body.get("card_size", "auto"),
                "default_raw_price": body.get("default_raw_price", 1.0),
                "apply_uniform_crop": body.get("apply_uniform_crop", True),
                "parallel_heavy_mode": body.get("parallel_heavy_mode", False),
                "auto_split_flatbed": body.get("auto_split_flatbed", True),
                "enable_cardsight_fallback": body.get("enable_cardsight_fallback", True),
            }
        )
        if asg_code == 200 and isinstance(asg_state, dict):
            state = asg_state
            scoped = list(state.get("scoped_batches") or [])

    if not scoped:
        # Even if `scoped` is empty on disk assignments, if SQLite already has paused/pending items, resume & spawn workers!
        cur_q_chk = state.get("active_queue_summary") or {}
        if int(cur_q_chk.get("pending_cards") or 0) > 0 or int(cur_q_chk.get("remaining_cards") or 0) > 0 or was_paused_before:
            resume_fn = getattr(_gsq_mod, "resume_scan_queue", None)
            if callable(resume_fn):
                res_r = resume_fn(db_path=db_path, auto_spawn_workers=auto_spawn)
                updated_st = get_scan_staging_state(force_refresh=False)
                return 200, {
                    "ok": True,
                    "success": True,
                    "status": "resumed",
                    "resume_result": res_r,
                    **updated_st,
                }
        return 400, {
            "ok": False,
            "success": False,
            "error": "No scoped batches ready to process. Assign scope to one or more batches first.",
        }

    if requested_names:
        req_set = set(requested_names)
        req_san_set = {_cfg.sanitize_filename_part(x) for x in requested_names}
        selected = [
            b
            for b in scoped
            if b["batch_name"] in req_set or _cfg.sanitize_filename_part(b["batch_name"]) in req_san_set
        ]
        if not selected:
            return 404, {
                "ok": False,
                "success": False,
                "error": f"None of the requested batch(es) are currently scoped: {', '.join(requested_names)}",
            }
    else:
        batches_dir_chk = _get_live_batches_dir()
        selected = []
        for b in scoped:
            b_st = str((b.get("queue_progress") or {}).get("status") or "unstarted")
            if b_st in ("staging", "staged", "running"):
                continue
            if b_st == "READY_FOR_REVIEW":
                b_out_chk = _resolve_batch_dir_for_name(batches_dir_chk, b["batch_name"])
                if (b_out_chk / "Batch_Inventory_Manifest.csv").is_file() or (b_out_chk / "ingest_report.json").is_file():
                    continue
            selected.append(b)
        if not selected:
            cur_q = state.get("active_queue_summary") or {}
            cur_sp = cur_q.get("staging_progress") or {}
            # If batches are already staged in SQLite (`pending_cards > 0`) and workers were paused/stopped, spawn workers now!
            resume_fn = getattr(_gsq_mod, "resume_scan_queue", None)
            if callable(resume_fn) and (
                was_paused_before
                or int(cur_q.get("pending_cards") or 0) > 0
                or int(cur_q.get("remaining_cards") or 0) > 0
                or bool(cur_q.get("can_resume"))
            ):
                res_r = resume_fn(db_path=db_path, auto_spawn_workers=auto_spawn)
                state = get_scan_staging_state(force_refresh=False)
                cur_q = state.get("active_queue_summary") or {}
                cur_sp = cur_q.get("staging_progress") or {}
            return 200, {
                "ok": True,
                "success": True,
                "status": "staging" if bool(cur_q.get("is_staging")) else "already_running",
                "staging_job_id": str(cur_sp.get("staging_job_id") or ""),
                "total_batches": 0,
                "estimated_cards": 0,
                "log_file": str(cur_sp.get("log_file") or ""),
                "enqueue_result": {
                    "ok": True,
                    "already_running": True,
                    "staged_batches": [],
                    "total_cards_staged": 0,
                },
                **state,
            }

    # Build ordered specs preserving exact batting_order
    selected.sort(key=lambda b: (int(b.get("batting_order") or 999999), b["batch_name"].lower()))
    ordered_specs: list[dict[str, Any]] = []
    total_estimated_cards = 0
    for b in selected:
        b_cards = max(0, int(b.get("card_count") or 0))
        total_estimated_cards += b_cards
        fast_id = _coerce_bool(
            body.get("fast_id_only") if "fast_id_only" in body else body.get("fastIdOnly"),
            bool(b.get("fast_id_only", True)),
        )
        card_size = _coerce_card_size(
            body.get("card_size") if "card_size" in body else body.get("cardSize"),
            str(b.get("card_size") or "auto"),
        )
        raw_price = _coerce_float(
            body.get("default_raw_price") if "default_raw_price" in body else body.get("defaultRawPrice"),
            float(b.get("default_raw_price", 1.0)),
        )
        uniform_crop = _coerce_bool(
            body.get("apply_uniform_crop") if "apply_uniform_crop" in body else body.get("applyUniformCrop"),
            bool(b.get("apply_uniform_crop", True)),
        )
        parallel_heavy = _coerce_bool(
            body.get("parallel_heavy_mode") if "parallel_heavy_mode" in body else body.get("parallelHeavyMode"),
            bool(b.get("parallel_heavy_mode", False)),
        )
        auto_split = _coerce_bool(
            body.get("auto_split_flatbed") if "auto_split_flatbed" in body else body.get("autoSplitFlatbed"),
            bool(b.get("auto_split_flatbed", True)),
        )
        cardsight_fb = _coerce_bool(
            body.get("enable_cardsight_fallback") if "enable_cardsight_fallback" in body else body.get("enableCardsightFallback"),
            bool(b.get("enable_cardsight_fallback", True)),
        )
        ordered_specs.append(
            {
                "batch_name": b["batch_name"],
                "folder_path": b["folder_path"],
                "batting_order": int(b["batting_order"]),
                "estimated_cards": b_cards,
                "scope_mode": b["scope_mode"],
                "scope_filters": [dict(r) for r in (b.get("scope_filters") or [])],
                "preset_name": str(b.get("preset_name") or ""),
                "fast_id_only": fast_id,
                "card_size": card_size,
                "default_raw_price": raw_price,
                "apply_uniform_crop": uniform_crop,
                "parallel_heavy_mode": parallel_heavy,
                "auto_split_flatbed": auto_split,
                "enable_cardsight_fallback": cardsight_fb,
            }
        )

    sync_mode = bool(body.get("sync") is True)
    async_fn = getattr(_gsq_mod, "start_async_staging_session", None)
    sync_fn = getattr(_gsq_mod, "enqueue_scoped_batches", None)
    used_async = False

    def _invoke_stage_fn(fn_target):
        if db_path is not None:
            return fn_target(ordered_specs, db_path=db_path, auto_spawn_workers=auto_spawn)
        return fn_target(ordered_specs, auto_spawn_workers=auto_spawn)

    try:
        if not sync_mode and callable(async_fn):
            used_async = True
            enqueue_res = _invoke_stage_fn(async_fn)
        elif callable(sync_fn):
            enqueue_res = _invoke_stage_fn(sync_fn)
        else:
            return 501, {"ok": False, "success": False, "error": "global_scan_queue staging entrypoints unavailable"}
    except Exception as exc:
        return 500, {"ok": False, "success": False, "error": f"Failed to enqueue scoped batches: {exc}"}

    try:
        from Core.master_logger import log_worker_event

        log_worker_event(
            "scan_staging_start",
            job_type="scan_ingest",
            details={
                "batches": [s["batch_name"] for s in ordered_specs],
                "batting_orders": [s["batting_order"] for s in ordered_specs],
                "async": used_async,
                "hot_appended": bool((state.get("active_queue_summary") or {}).get("is_running")),
                "enqueue_result": enqueue_res if isinstance(enqueue_res, dict) else {},
            },
        )
    except Exception:
        pass

    updated_state = get_scan_staging_state(force_refresh=False)
    resp_out: dict[str, Any] = {
        "ok": True,
        "success": True,
        "enqueue_result": enqueue_res,
        **updated_state,
    }
    if used_async and isinstance(enqueue_res, dict):
        resp_out.update(
            {
                "status": str(enqueue_res.get("status") or "staging"),
                "staging_job_id": str(enqueue_res.get("staging_job_id") or ""),
                "total_batches": int(enqueue_res.get("total_batches") or len(ordered_specs)),
                "estimated_cards": int(enqueue_res.get("estimated_cards") or total_estimated_cards),
                "log_file": str(enqueue_res.get("log_file") or ""),
            }
        )
    elif isinstance(enqueue_res, dict):
        resp_out.update(
            {
                "status": str(enqueue_res.get("status") or "staged"),
                "staging_job_id": str(enqueue_res.get("staging_job_id") or ""),
                "total_batches": len(ordered_specs),
                "estimated_cards": total_estimated_cards,
                "log_file": str(enqueue_res.get("log_file") or ""),
            }
        )
    return 200, resp_out


def resume_scoped_queue(payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
    body = payload if isinstance(payload, dict) else {}
    auto_spawn = _coerce_bool(body.get("auto_spawn_workers"), True)
    try:
        _gsq_mod = _resolve_global_scan_queue_module()
        resume_fn = getattr(_gsq_mod, "resume_scan_queue", None)
        if not callable(resume_fn):
            return 501, {"ok": False, "success": False, "error": "resume_scan_queue unavailable"}
        res = resume_fn(auto_spawn_workers=auto_spawn)
    except Exception as exc:
        return 500, {"ok": False, "success": False, "error": f"Failed to resume scan queue: {exc}"}

    updated_state = get_scan_staging_state(force_refresh=False)
    return 200, {
        "ok": True,
        "success": True,
        "resume_result": res,
        **updated_state,
    }


def pause_scoped_queue(payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
    body = payload if isinstance(payload, dict) else {}
    reason = str(body.get("reason") or "Paused by user — click Resume Queue to continue").strip()
    try:
        _gsq_mod = _resolve_global_scan_queue_module()
        pause_fn = getattr(_gsq_mod, "pause_scan_queue", None)
        if not callable(pause_fn):
            return 501, {"ok": False, "success": False, "error": "pause_scan_queue unavailable"}
        res = pause_fn(reason=reason)
    except Exception as exc:
        return 500, {"ok": False, "success": False, "error": f"Failed to pause scan queue: {exc}"}

    updated_state = get_scan_staging_state(force_refresh=False)
    return 200, {
        "ok": True,
        "success": True,
        "pause_result": res,
        **updated_state,
    }


def reset_scoped_queue(payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
    _ = payload
    try:
        _gsq_mod = _resolve_global_scan_queue_module()
        reset_fn = getattr(_gsq_mod, "reset_scan_queue", None)
        if not callable(reset_fn):
            return 501, {"ok": False, "success": False, "error": "reset_scan_queue unavailable"}
        res = reset_fn()
    except Exception as exc:
        return 500, {"ok": False, "success": False, "error": f"Failed to reset scan queue: {exc}"}

    clear_scope_staging_caches()
    updated_state = get_scan_staging_state(force_refresh=True)
    return 200, {
        "ok": True,
        "success": True,
        "reset_result": res,
        **updated_state,
    }


def _resolve_live_archive_raw_scans_dir() -> Path:
    init_arc = Path(getattr(_cfg, "_INITIAL_ARCHIVE_DIR", _cfg.ARCHIVE_DIR))
    orig_arc_scans = init_arc / "Raw_Scans"
    for mod_obj in (
        _cfg,
        sys.modules.get("Core.database"),
        sys.modules.get("launch_tabulas_hub"),
    ):
        if mod_obj is None:
            continue
        asp = getattr(mod_obj, "ARCHIVE_SCAN_PATH", None)
        if asp is not None and Path(asp) != orig_arc_scans:
            return Path(asp)
    return _cfg.get_live_archive_dir() / "Raw_Scans"


def _rmtree_force(target_dir: Path) -> None:
    import shutil
    import stat

    if not target_dir.exists():
        return

    def _on_err(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    try:
        shutil.rmtree(str(target_dir), onexc=_on_err)
    except TypeError:
        shutil.rmtree(str(target_dir), onerror=lambda f, p, e: _on_err(f, p, e))
    except Exception:
        pass


def _replace_or_sync_dir(src_dir: Path, dst_dir: Path) -> None:
    import shutil

    _rmtree_force(dst_dir)
    try:
        os.replace(str(src_dir), str(dst_dir))
        return
    except OSError:
        dst_dir.mkdir(parents=True, exist_ok=True)
        for item in src_dir.iterdir():
            if item.is_file():
                shutil.copy2(str(item), str(dst_dir / item.name))
        _rmtree_force(src_dir)


def reprocess_batch_from_scratch(payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
    """
    `POST /api/batches/reprocess-from-scratch`:
      - Safely cancels/removes pending/claimed/completed SQLite rows for `batch_name`.
      - Locates original raw scans in `Archive/Raw_Scans/<batch_name>` (or existing `Incoming_Scans/<batch_name>`,
        falling back to `_F`/`_B` scans in `Batches/<batch_name>`), staging them cleanly into
        `INPUT_PATH / <batch_name>` BEFORE resetting `Batches/<batch_name>` so zero cards are ever lost!
      - Preserves `batch_scope_assignments.json` scope rule for `batch_name`.
      - When `keep_manual_overrides == True`, snapshots rows from prior `Batch_Inventory_Manifest.csv`
        where `Manual_Override == "True"` (or `Centering_Manual_Override == "True"`) and re-applies
        them onto the reprocessed manifest rows.
      - Immediately launches async staging + phased triage (or sync when `sync=True`).
    """
    import shutil
    from Core.batch_processor import pair_scan_folder_inputs
    from Core.review_api_helpers import (
        _MANIFEST_MEM_CACHE,
        _MANIFEST_MEM_CACHE_LOCK,
        _ITEMS_META_MEM_CACHE,
        _compute_live_diagnostics_path,
        _find_preview_file,
        _load_diag_fast,
        _parse_bool_flag,
        load_batch_items_metadata,
        read_manifest_csv_rows,
    )

    body = payload if isinstance(payload, dict) else {}
    batch_name = str(
        body.get("batch_name")
        or body.get("batchName")
        or body.get("batch")
        or ""
    ).strip()
    if not batch_name or "/" in batch_name or "\\" in batch_name or ".." in batch_name:
        return 400, {"ok": False, "success": False, "error": "Valid `batch_name` is required."}

    keep_manual = _coerce_bool(
        body.get("keep_manual_overrides")
        if "keep_manual_overrides" in body
        else body.get("keepManualOverrides"),
        False,
    )
    sync_mode = bool(body.get("sync") is True)
    auto_spawn = _coerce_bool(body.get("auto_spawn_workers"), True)
    db_path = Path(body["db_path"]) if body.get("db_path") else None

    batches_dir = _get_live_batches_dir()
    sanitized_name = _cfg.sanitize_filename_part(batch_name)
    b_dir = _resolve_batch_dir_for_name(batches_dir, batch_name)
    if (b_dir / "_COMMITTED.lock").is_file():
        return 409, {
            "ok": False,
            "success": False,
            "error": f"Cannot reprocess already-committed batch '{batch_name}'.",
        }

    # Dedicated in-place reprocess for persistent `_Parked_Unknowns` holding batch:
    # preserves every card's exact non-contiguous 7-digit SKU, Original_Batch, Parked_At,
    # Parked_Note, and Holder_Type directly from `_Parked_Unknowns`'s `_F`/`_B` files without
    # requiring `Archive/Raw_Scans/_Parked_Unknowns` or contiguous SKU reallocation!
    if batch_name == "_Parked_Unknowns" or b_dir.name == "_Parked_Unknowns":
        parked_man_p = b_dir / "Batch_Inventory_Manifest.csv"
        if not b_dir.is_dir() or not parked_man_p.is_file():
            return 404, {
                "ok": False,
                "success": False,
                "error": f"No manifest found for holding batch '{batch_name}'.",
            }
        try:
            from Core.review_api_helpers import (
                is_unknown_or_unmatched_card_row,
                save_batch_items_metadata,
                write_manifest_csv_rows,
            )

            p_fields, p_rows = read_manifest_csv_rows(parked_man_p)
            if not p_rows:
                return 200, {
                    "ok": True,
                    "success": True,
                    "batch_name": "_Parked_Unknowns",
                    "restored_pairs": 0,
                    "changed_cards": 0,
                    "keep_manual_overrides": keep_manual,
                    "in_place_parked_reprocess": True,
                }
            p_meta_pre = load_batch_items_metadata(b_dir)
            provenance_by_sku: dict[str, dict[str, str]] = {}
            manual_rows_by_sku: dict[str, dict[str, str]] = {}
            manual_meta_by_sku: dict[str, dict[str, Any]] = {}
            non_manual_skus: list[str] = []
            for pr in p_rows:
                sk_p = str(pr.get("SKU") or "").strip()
                if not sk_p:
                    continue
                m_pre = dict(p_meta_pre.get(sk_p) or {})
                provenance_by_sku[sk_p] = {
                    "Original_Batch": str(pr.get("Original_Batch") or m_pre.get("original_batch") or "").strip(),
                    "Parked_At": str(pr.get("Parked_At") or m_pre.get("parked_at") or "").strip(),
                    "Parked_Note": str(pr.get("Parked_Note") or m_pre.get("parked_note") or "").strip(),
                    "Holder_Type": str(pr.get("Holder_Type") or m_pre.get("holder_type") or "").strip(),
                }
                is_man_card = _parse_bool_flag(pr.get("Manual_Override")) or bool(m_pre.get("manual_override"))
                if keep_manual and is_man_card:
                    manual_rows_by_sku[sk_p] = dict(pr)
                    manual_meta_by_sku[sk_p] = dict(m_pre)
                else:
                    non_manual_skus.append(sk_p)
                    if not keep_manual:
                        if "Manual_Override" in pr:
                            pr["Manual_Override"] = "False"
                        if "Centering_Manual_Override" in pr:
                            pr["Centering_Manual_Override"] = "False"
                        if "Excluded_Identities" in pr:
                            pr["Excluded_Identities"] = ""
                        if sk_p in p_meta_pre and isinstance(p_meta_pre[sk_p], dict):
                            p_meta_pre[sk_p]["manual_override"] = False
                            p_meta_pre[sk_p]["centering_manual_override"] = False
            if not keep_manual:
                write_manifest_csv_rows(parked_man_p, p_fields, p_rows)
                save_batch_items_metadata(b_dir, p_meta_pre)

            # Force fresh catalog check so newly downloaded TCDB checklists/templates match immediately
            try:
                from Core.catalog_mmap import ensure_shared_catalog

                ensure_shared_catalog(force_rebuild=False)
            except Exception:
                pass

            from Core.vision_grader import reidentify_batch_cards

            if keep_manual and manual_rows_by_sku:
                if non_manual_skus:
                    df_out, changed_cnt, _ = reidentify_batch_cards(
                        b_dir,
                        target_mode="selected",
                        selected_skus=non_manual_skus,
                    )
                else:
                    changed_cnt = 0
            else:
                df_out, changed_cnt, _ = reidentify_batch_cards(
                    b_dir,
                    target_mode="flagged_and_suspect" if keep_manual else "all",
                )

            # Re-verify provenance & preserved manual overrides survived intact and sync batch_items_metadata.json
            f_after, r_after = read_manifest_csv_rows(parked_man_p)
            for col_req in ("Original_Batch", "Parked_At", "Parked_Note", "Holder_Type"):
                if col_req not in f_after:
                    f_after.append(col_req)
            p_meta = load_batch_items_metadata(b_dir)
            for idx_a, row_a in enumerate(r_after):
                sk_a = str(row_a.get("SKU") or "").strip()
                if keep_manual and sk_a in manual_rows_by_sku:
                    saved_mr = manual_rows_by_sku[sk_a]
                    for k_mr, v_mr in saved_mr.items():
                        if k_mr not in f_after:
                            f_after.append(k_mr)
                        row_a[k_mr] = v_mr
                    if sk_a in manual_meta_by_sku:
                        p_meta[sk_a] = dict(manual_meta_by_sku[sk_a])
                prov = provenance_by_sku.get(sk_a) or {}
                for pk_col, pv_val in prov.items():
                    if pv_val and not str(row_a.get(pk_col) or "").strip():
                        row_a[pk_col] = pv_val
                m_a = dict(p_meta.get(sk_a) or {})
                m_a["unknown_card"] = is_unknown_or_unmatched_card_row(row_a, None)
                if prov.get("Original_Batch"):
                    m_a["original_batch"] = prov["Original_Batch"]
                if prov.get("Parked_At"):
                    m_a["parked_at"] = prov["Parked_At"]
                if prov.get("Parked_Note"):
                    m_a["parked_note"] = prov["Parked_Note"]
                if prov.get("Holder_Type"):
                    m_a["holder_type"] = prov["Holder_Type"]
                p_meta[sk_a] = m_a
            write_manifest_csv_rows(parked_man_p, f_after, r_after)
            save_batch_items_metadata(b_dir, p_meta)

            try:
                from Core.copy_stacker import recompute_batch_copy_stacks

                recompute_batch_copy_stacks(
                    "_Parked_Unknowns",
                    respect_detached=keep_manual,
                    batch_dir=b_dir,
                    db_path=db_path,
                )
            except Exception:
                pass

            with _MANIFEST_MEM_CACHE_LOCK:
                _MANIFEST_MEM_CACHE.clear()
                _ITEMS_META_MEM_CACHE.clear()

            return 200, {
                "ok": True,
                "success": True,
                "batch_name": "_Parked_Unknowns",
                "restored_pairs": len(r_after),
                "changed_cards": int(changed_cnt or 0),
                "preserved_manual_overrides": len(manual_rows_by_sku) if keep_manual else 0,
                "keep_manual_overrides": keep_manual,
                "in_place_parked_reprocess": True,
            }
        except Exception as exc_park_rp:
            return 500, {
                "ok": False,
                "success": False,
                "error": f"Failed reprocessing '{batch_name}': {exc_park_rp}",
            }

    scan_roots = _get_live_scan_roots()
    incoming_root = scan_roots[0]
    incoming_root.mkdir(parents=True, exist_ok=True)

    def _find_matching_subdir(parent_dir: Path, target_nm: str) -> Optional[Path]:
        if not parent_dir.is_dir():
            return None
        exact_p = parent_dir / target_nm
        if exact_p.is_dir():
            return exact_p
        t_san = _cfg.sanitize_filename_part(target_nm)
        if t_san:
            san_p = parent_dir / t_san
            if san_p.is_dir():
                return san_p
            try:
                for sub_d in sorted(parent_dir.iterdir(), key=lambda p: _natural_sort_key(p.name)):
                    if sub_d.is_dir() and _cfg.sanitize_filename_part(sub_d.name) == t_san:
                        return sub_d
            except OSError:
                pass
        return None

    # Resolve archive Raw_Scans across primary + legacy fallback archive roots (matching spaces or underscores)
    arc_roots = [_resolve_live_archive_raw_scans_dir()]
    try:
        for fb_arc in _cfg.get_legacy_archive_fallback_dirs():
            fb_rs = Path(fb_arc) / "Raw_Scans"
            if fb_rs not in arc_roots:
                arc_roots.append(fb_rs)
    except Exception:
        pass
    arc_raw_dir: Optional[Path] = None
    for ar in arc_roots:
        m_arc = _find_matching_subdir(ar, batch_name)
        if m_arc is not None:
            arc_raw_dir = m_arc
            break

    existing_inc_dir: Optional[Path] = None
    for sr in scan_roots:
        m_inc = _find_matching_subdir(sr, batch_name)
        if m_inc is not None:
            existing_inc_dir = m_inc
            break

    quar_root = batches_dir / "_Quarantine_Multifeeds"
    existing_quar_dir = _find_matching_subdir(quar_root, batch_name)

    # 1. Snapshot scope assignment BEFORE touching SQLite or disk folders (matching exact or space/underscore alias)
    existing_assignments = load_scope_assignments()
    matched_asg_key = ""
    if batch_name in existing_assignments:
        matched_asg_key = batch_name
    elif sanitized_name:
        for k_asg in existing_assignments.keys():
            if _cfg.sanitize_filename_part(k_asg) == sanitized_name:
                matched_asg_key = k_asg
                break
    saved_assignment = dict(existing_assignments[matched_asg_key]) if matched_asg_key else None

    # 2. Snapshot prior manifest manual overrides & SKU block BEFORE resetting `Batches/<batch_name>`
    preserved_overrides: list[dict[str, Any]] = []
    prior_first_sku = ""
    prior_card_count = 0
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    prior_rows: list[dict[str, str]] = []
    prior_meta: dict[str, dict[str, Any]] = {}
    if man_p.is_file():
        try:
            _, prior_rows = read_manifest_csv_rows(man_p)
            prior_meta = load_batch_items_metadata(b_dir)
            prior_card_count = len(prior_rows)
            if prior_rows:
                try:
                    from Core.multifeed_detector import add_multifeed_allowlist_entries

                    ign_entries = [
                        {
                            "batch_name": canonical_batch_name,
                            "front_file": str(r.get("Front_File") or ""),
                            "back_file": str(r.get("Back_File") or ""),
                            "source_key": str(r.get("Source_PDF") or ""),
                            "sku": str(r.get("SKU") or ""),
                        }
                        for r in prior_rows
                        if _parse_bool_flag(r.get("Ignore_Multifeed"))
                    ]
                    if ign_entries:
                        add_multifeed_allowlist_entries(ign_entries, reason="ignore_multifeed_reprocess")
                except Exception:
                    pass
                s0 = str(prior_rows[0].get("SKU") or "").strip()
                if s0.isdigit():
                    prior_first_sku = s0
            if keep_manual:
                for idx_r, r in enumerate(prior_rows):
                    sku_s = str(r.get("SKU") or "").strip()
                    m_r = prior_meta.get(sku_s) or {}
                    is_man = _parse_bool_flag(r.get("Manual_Override")) or bool(m_r.get("manual_override"))
                    is_cent_man = _parse_bool_flag(r.get("Centering_Manual_Override")) or bool(m_r.get("centering_manual_override"))
                    if not (is_man or is_cent_man):
                        continue
                    try:
                        so_int = int(str(r.get("Scan_Order") or "").strip())
                    except Exception:
                        so_int = idx_r + 1
                    diag_snap = None
                    if sku_s:
                        dp_old = _compute_live_diagnostics_path(
                            sku=sku_s,
                            target_type="batch",
                            batch_name=b_dir.name,
                            front_file=str(r.get("Front_File") or ""),
                        )
                        diag_snap = _load_diag_fast(dp_old)
                    preserved_overrides.append(
                        {
                            "scan_order": so_int,
                            "source_key": str(r.get("Source_PDF") or ""),
                            "sku": sku_s,
                            "row": dict(r),
                            "meta": dict(m_r),
                            "diagnostics": diag_snap,
                        }
                    )
        except Exception:
            pass

    # 3. Auto-unpause & cancel/remove pending/claimed/completed SQLite rows (matching exact + space/underscore alias)
    _gsq_mod = _resolve_global_scan_queue_module()
    clear_pause_fn = getattr(_gsq_mod, "clear_all_scan_queue_pause_states", None)
    if callable(clear_pause_fn):
        try:
            clear_pause_fn(db_path)
        except Exception:
            pass

    cancel_fn = getattr(_gsq_mod, "cancel_and_remove_batch_from_queue", None)
    prior_batch_db: Optional[dict[str, Any]] = None
    db_canonical_name = ""
    if callable(cancel_fn):
        cancel_info = cancel_fn(batch_name, db_path=db_path)
        if isinstance(cancel_info, dict):
            prior_batch_db = cancel_info.get("prior_batch")
            db_canonical_name = str(cancel_info.get("canonical_batch_name") or "").strip()
            if not prior_first_sku and isinstance(prior_batch_db, dict):
                pf_db = str(prior_batch_db.get("first_sku") or "").strip()
                if pf_db.isdigit():
                    prior_first_sku = pf_db
                    prior_card_count = prior_card_count or int(prior_batch_db.get("total_cards") or 0)

    # Determine canonical batch name (preserving original spaces in Incoming_Scans / Raw_Scans / assignments)
    canonical_batch_name = (
        (existing_inc_dir.name if existing_inc_dir is not None else "")
        or (arc_raw_dir.name if arc_raw_dir is not None else "")
        or matched_asg_key
        or db_canonical_name
        or batch_name
    )
    if callable(cancel_fn):
        seen_cancel_aliases = {batch_name}
        for alias_cand in (
            canonical_batch_name,
            b_dir.name,
            sanitized_name,
            batch_name.replace(" ", "_"),
            batch_name.replace("_", " "),
            canonical_batch_name.replace(" ", "_"),
            canonical_batch_name.replace("_", " "),
        ):
            ac = str(alias_cand or "").strip()
            if ac and ac not in seen_cancel_aliases:
                seen_cancel_aliases.add(ac)
                try:
                    cancel_fn(ac, db_path=db_path)
                except Exception:
                    pass
    dst_incoming = existing_inc_dir if (existing_inc_dir is not None and existing_inc_dir.parent == incoming_root) else (incoming_root / canonical_batch_name)

    if saved_assignment is None:
        if isinstance(prior_batch_db, dict):
            b_cfg_prev = prior_batch_db.get("batch_config") or {}
            saved_assignment = _normalize_assignment_record(
                canonical_batch_name,
                {
                    "batting_order": int(prior_batch_db.get("batting_order") or (len(existing_assignments) + 1)),
                    "scope_mode": str(prior_batch_db.get("scope_mode") or "unscoped_auto"),
                    "scope_filters": list(prior_batch_db.get("scope_filters") or []),
                    "preset_name": str(b_cfg_prev.get("preset_name") or ""),
                    "fast_id_only": bool(b_cfg_prev.get("fast_id_only", True)),
                    "card_size": str(b_cfg_prev.get("card_size") or "auto"),
                    "default_raw_price": float(b_cfg_prev.get("default_raw_price", 1.0)),
                    "apply_uniform_crop": bool(b_cfg_prev.get("apply_uniform_crop", True)),
                    "parallel_heavy_mode": bool(b_cfg_prev.get("parallel_heavy_mode", False)),
                    "auto_split_flatbed": bool(b_cfg_prev.get("auto_split_flatbed", True)),
                    "enable_cardsight_fallback": bool(b_cfg_prev.get("enable_cardsight_fallback", False)),
                },
                default_order=len(existing_assignments) + 1,
            )
        else:
            saved_assignment = _normalize_assignment_record(
                canonical_batch_name,
                {"scope_mode": "unscoped_auto", "scope_filters": []},
                default_order=len(existing_assignments) + 1,
            )

    # 4. Stage raw scans cleanly into `dst_incoming` BEFORE resetting `Batches/<batch_name>`!
    restored_pairs = 0
    restore_source = ""
    restorable_exts = {".png", ".jpg", ".jpeg", ".pdf", ".tif", ".tiff", ".bmp", ".webp"}
    stage_tmp_dir = incoming_root / f".reprocess_stage_{os.getpid()}_{int(time.time() * 1000)}"

    try:
        # Priority A: `Archive/Raw_Scans/<canonical_or_batch_name>`
        if arc_raw_dir is not None and arc_raw_dir.is_dir():
            arc_files = [
                f for f in sorted(arc_raw_dir.iterdir(), key=lambda p: _natural_sort_key(p.name))
                if f.is_file() and f.suffix.lower() in restorable_exts
            ]
            if arc_files:
                stage_tmp_dir.mkdir(parents=True, exist_ok=True)
                for af in arc_files:
                    shutil.copy2(str(af), str(stage_tmp_dir / af.name))
                arc_units, _ = pair_scan_folder_inputs(stage_tmp_dir)
                if arc_units:
                    _replace_or_sync_dir(stage_tmp_dir, dst_incoming)
                    restored_pairs = len(arc_units)
                    restore_source = "archive_raw_scans"
                else:
                    _rmtree_force(stage_tmp_dir)

        # Priority B: Existing raw scans already present in `Incoming_Scans/<canonical_or_batch_name>`
        #             (also restoring any prior `_Quarantine_Multifeeds/<batch>` files back into `dst_incoming`)
        if restored_pairs <= 0 and existing_inc_dir is not None and existing_inc_dir.is_dir():
            if existing_inc_dir != dst_incoming:
                dst_incoming.mkdir(parents=True, exist_ok=True)
                for inf in sorted(existing_inc_dir.iterdir(), key=lambda p: _natural_sort_key(p.name)):
                    if inf.is_file() and inf.suffix.lower() in restorable_exts:
                        shutil.copy2(str(inf), str(dst_incoming / inf.name))
            if existing_quar_dir is not None and existing_quar_dir.is_dir():
                for qf in sorted(existing_quar_dir.iterdir(), key=lambda p: _natural_sort_key(p.name)):
                    if qf.is_file() and qf.suffix.lower() in restorable_exts:
                        dst_qf = dst_incoming / qf.name
                        if not dst_qf.exists():
                            shutil.copy2(str(qf), str(dst_qf))
            inc_units, _ = pair_scan_folder_inputs(dst_incoming)
            if inc_units:
                restored_pairs = len(inc_units)
                restore_source = "incoming_scans"

        # Priority C: Fallback to current `_F`/`_B` scans in `Batches/<batch_name>`
        if restored_pairs <= 0 and b_dir.is_dir():
            stage_tmp_dir.mkdir(parents=True, exist_ok=True)
            staged_any = 0
            if prior_rows:
                ordered_rows = sorted(
                    enumerate(prior_rows),
                    key=lambda pair: (
                        int(str(pair[1].get("Scan_Order") or (pair[0] + 1)).strip() or (pair[0] + 1)),
                        pair[0],
                    ),
                )
                for out_idx, (_, pr) in enumerate(ordered_rows, start=1):
                    sku_p = str(pr.get("SKU") or "").strip()
                    m_p = prior_meta.get(sku_p) or {}
                    f_fn = str(pr.get("Front_File") or "").strip()
                    b_fn = str(pr.get("Back_File") or "").strip()

                    f_src: Optional[Path] = None
                    b_src: Optional[Path] = None
                    if f_fn and (b_dir / f_fn).is_file():
                        f_src = b_dir / f_fn
                    elif m_p.get("raw_front_path") and Path(str(m_p["raw_front_path"])).is_file():
                        f_src = Path(str(m_p["raw_front_path"]))
                    elif sku_p:
                        f_src = _find_preview_file(b_dir, sku_p, "F", m_p)

                    if b_fn and (b_dir / b_fn).is_file():
                        b_src = b_dir / b_fn
                    elif m_p.get("raw_back_path") and Path(str(m_p["raw_back_path"])).is_file():
                        b_src = Path(str(m_p["raw_back_path"]))
                    elif sku_p:
                        b_src = _find_preview_file(b_dir, sku_p, "B", m_p)

                    if f_src is None or not f_src.is_file():
                        continue
                    f_ext = f_src.suffix.lower() if f_src.suffix.lower() in (".png", ".jpg", ".jpeg") else ".png"
                    if f_src.suffix.lower() == ".webp":
                        with Image.open(f_src) as im_f:
                            im_f.convert("RGB").save(stage_tmp_dir / f"Scan_{out_idx:04d}_F.png", format="PNG")
                    else:
                        shutil.copy2(str(f_src), str(stage_tmp_dir / f"Scan_{out_idx:04d}_F{f_ext}"))

                    if b_src is not None and b_src.is_file():
                        b_ext = b_src.suffix.lower() if b_src.suffix.lower() in (".png", ".jpg", ".jpeg") else ".png"
                        if b_src.suffix.lower() == ".webp":
                            with Image.open(b_src) as im_b:
                                im_b.convert("RGB").save(stage_tmp_dir / f"Scan_{out_idx:04d}_B.png", format="PNG")
                        else:
                            shutil.copy2(str(b_src), str(stage_tmp_dir / f"Scan_{out_idx:04d}_B{b_ext}"))
                    staged_any += 1

            if staged_any == 0:
                # Direct file fallback if manifest was absent/corrupt in `b_dir`
                for bf in sorted(b_dir.iterdir(), key=lambda p: _natural_sort_key(p.name)):
                    if not bf.is_file() or bf.suffix.lower() not in restorable_exts:
                        continue
                    if bf.stem.upper().endswith("_C"):
                        continue
                    shutil.copy2(str(bf), str(stage_tmp_dir / bf.name))

            fb_units, _ = pair_scan_folder_inputs(stage_tmp_dir)
            if fb_units:
                _replace_or_sync_dir(stage_tmp_dir, dst_incoming)
                restored_pairs = len(fb_units)
                restore_source = "batch_working_scans"
            else:
                _rmtree_force(stage_tmp_dir)
    finally:
        if stage_tmp_dir.exists():
            _rmtree_force(stage_tmp_dir)

    if restored_pairs <= 0:
        return 404, {
            "ok": False,
            "success": False,
            "error": f"No raw or working scans found to reprocess batch '{batch_name}'. Existing batch left untouched.",
        }

    # 5. Now that `dst_incoming` is verified non-empty on disk, safely reset `Batches/<batch_name>` & prior quarantine!
    if b_dir.exists():
        _rmtree_force(b_dir)
    if existing_quar_dir is not None and existing_quar_dir.exists():
        _rmtree_force(existing_quar_dir)
    with _MANIFEST_MEM_CACHE_LOCK:
        _MANIFEST_MEM_CACHE.pop(str(man_p), None)
        _ITEMS_META_MEM_CACHE.pop(str(b_dir / "batch_items_metadata.json"), None)

    # 6. Persist preserved `batch_scope_assignments.json` rule for `canonical_batch_name` (deduping space/underscore aliases)
    lock_path = get_assignments_path().with_suffix(".json.lock")
    with interprocess_file_lock(lock_path, timeout=15.0):
        cur_asg = load_scope_assignments()
        for k_old in list(cur_asg.keys()):
            if k_old != canonical_batch_name and _cfg.sanitize_filename_part(k_old) == sanitized_name:
                old_v = cur_asg.pop(k_old)
                if canonical_batch_name not in cur_asg:
                    saved_assignment = dict(old_v)
        if canonical_batch_name not in cur_asg:
            cur_asg[canonical_batch_name] = dict(saved_assignment)
        else:
            saved_assignment = dict(cur_asg[canonical_batch_name])
        cur_asg = save_scope_assignments(cur_asg)
        saved_assignment = dict(cur_asg[canonical_batch_name])

    clear_scope_staging_caches()

    # 7. Launch async staging + phased triage immediately
    spec_item: dict[str, Any] = {
        "batch_name": canonical_batch_name,
        "folder_path": str(dst_incoming),
        "batting_order": int(saved_assignment.get("batting_order") or 1),
        "estimated_cards": int(restored_pairs),
        "scope_mode": str(saved_assignment.get("scope_mode") or "unscoped_auto"),
        "scope_filters": [dict(r) for r in (saved_assignment.get("scope_filters") or [])],
        "preset_name": str(saved_assignment.get("preset_name") or ""),
        "fast_id_only": bool(saved_assignment.get("fast_id_only", True)),
        "card_size": str(saved_assignment.get("card_size") or "auto"),
        "default_raw_price": float(saved_assignment.get("default_raw_price", 1.0)),
        "apply_uniform_crop": bool(saved_assignment.get("apply_uniform_crop", True)),
        "parallel_heavy_mode": bool(saved_assignment.get("parallel_heavy_mode", False)),
        "auto_split_flatbed": bool(saved_assignment.get("auto_split_flatbed", True)),
        "enable_cardsight_fallback": bool(saved_assignment.get("enable_cardsight_fallback", True)),
        "preserved_manual_overrides": preserved_overrides if keep_manual else [],
        "reuse_first_sku": prior_first_sku if (prior_first_sku and prior_card_count == restored_pairs) else "",
    }

    async_fn = getattr(_gsq_mod, "start_async_staging_session", None)
    sync_fn = getattr(_gsq_mod, "enqueue_scoped_batches", None)
    try:
        if not sync_mode and callable(async_fn):
            enqueue_res = async_fn([spec_item], db_path=db_path, auto_spawn_workers=auto_spawn)
        elif callable(sync_fn):
            enqueue_res = sync_fn([spec_item], db_path=db_path, auto_spawn_workers=auto_spawn)
        else:
            return 501, {"ok": False, "success": False, "error": "global_scan_queue staging entrypoints unavailable"}
    except Exception as exc:
        return 500, {"ok": False, "success": False, "error": f"Failed to start reprocess staging: {exc}"}

    staging_job_id = str((enqueue_res or {}).get("staging_job_id") or "")
    return 200, {
        "ok": True,
        "success": True,
        "batch_name": batch_name,
        "canonical_batch_name": canonical_batch_name,
        "restored_pairs": int(restored_pairs),
        "preserved_manual_overrides": len(preserved_overrides) if keep_manual else 0,
        "staging_job_id": staging_job_id,
        "keep_manual_overrides": bool(keep_manual),
        "restore_source": restore_source,
        "enqueue_result": enqueue_res,
    }


__all__ = [
    "assign_batch_scopes",
    "clear_scope_staging_caches",
    "discover_incoming_scans_cached",
    "get_assignments_path",
    "get_sample_image_response",
    "get_scan_staging_state",
    "load_scope_assignments",
    "pause_scoped_queue",
    "reorder_scoped_batches",
    "reprocess_batch_from_scratch",
    "reset_scoped_queue",
    "resume_scoped_queue",
    "save_scope_assignments",
    "start_scoped_batches",
    "unassign_batch_scopes",
]
