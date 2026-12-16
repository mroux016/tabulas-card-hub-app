from __future__ import annotations

"""
Core/global_scan_queue.py — Pre-SKU Global SQLite-WAL Micro-Slice Card Queue Engine.

Implements:
  - Dynamic `<live_base_dir>/Cache/System/global_scan_queue.sqlite3` resolution (100% isolated in `%TEMP%` tests).
  - Crash-safe SQLite WAL connections (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=10000`, `foreign_keys=ON`).
  - Phase A (`enqueue_scoped_batches`): interprocess-locked staging, active-batch deduplication, optional flatbed PDF
    auto-splitting, natural physical stack pairing, up-front `<3ms` pre-SKU multifeed quarantine (`[MULTIFEED QUARANTINED]`),
    strictly contiguous atomic stack SKU reservation across batting order, hot-appending to running queues, immediate
    `.batch_processing.lock` stamping, and automatic worker pool spawning (`cli.ensure_global_scan_queue_workers`).
  - Phase B (`claim_next_micro_slice`): `BEGIN IMMEDIATE` dead-PID / heartbeat-timeout stale recovery + atomic claiming
    of up to `slice_size` (default 8) consecutive `pending` cards from the lowest `(batting_order, batch_id)` batch so
    all workers collaborate simultaneously on large batches with zero collisions and zero tail idle lockups.
  - Phase C (`flush_batch_outputs_from_queue` & `run_queue_consumer_worker`): per-card SQLite persistence + heartbeats,
    cross-slice `shared_learned_state_json` merging, interprocess-locked `(scan_index, SKU)` manifest/metadata resorting
    preserving user review edits, and immediate per-batch `READY_FOR_REVIEW` unlock as soon as `pending + claimed == 0`.
"""

from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import inspect
import csv
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence
import uuid

import numpy as np
import pandas as pd

import Core.config as _cfg
from Core.config import (
    BATCH_MANIFEST_COLUMNS,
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
    sanitize_filename_part,
)
import Core.database as _db
from Core.multifeed_detector import (
    detect_multifeed_pair,
    quarantine_or_delete_multifeed_files,
)

__version__ = "0.27.0-beta.19"

DEFAULT_MICRO_SLICE_SIZE = 32
INCREMENTAL_MANIFEST_FLUSH_EVERY_N = 6
DEFAULT_STALE_CLAIM_TIMEOUT_SEC = 300.0
MAX_ITEM_ATTEMPTS = 3

_DB_INIT_LOCK = threading.RLock()
_INITIALIZED_DB_PATHS: set[str] = set()
_SCHEMA_MIGRATED_DB_MTIMES: dict[str, int] = {}

_STAGING_LOCK = threading.RLock()
_ACTIVE_SESSIONS_BY_DB: dict[str, OrderedDict[str, dict[str, Any]]] = defaultdict(OrderedDict)
_LAST_COMPLETED_STAGING_BY_DB: dict[str, dict[str, Any]] = {}
_STAGING_EVENTS_BY_JOB: dict[str, threading.Event] = {}
_STAGING_RESULTS_BY_JOB: dict[str, dict[str, Any]] = {}


_DB_STATE_KEY_CACHE: dict[str, str] = {}


def _db_state_key(db_path: Optional[Path | str] = None) -> str:
    eff = resolve_queue_db_path(db_path)
    raw_k = str(eff)
    hit = _DB_STATE_KEY_CACHE.get(raw_k)
    if hit is not None:
        return hit
    try:
        if not eff.exists():
            return raw_k.lower()
        out_k = str(eff.resolve()).lower()
    except Exception:
        return raw_k.lower()
    if len(_DB_STATE_KEY_CACHE) > 64:
        _DB_STATE_KEY_CACHE.clear()
    _DB_STATE_KEY_CACHE[raw_k] = out_k
    return out_k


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
    }


def _snapshot_session_progress_locked(sess: dict[str, Any]) -> dict[str, Any]:
    prog = dict(sess["progress"])
    if prog.get("is_staging"):
        start_perf = float(sess.get("start_perf") or time.perf_counter())
        prog["elapsed_ms"] = max(0, int(round((time.perf_counter() - start_perf) * 1000.0)))
    return prog


def get_staging_progress(db_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Returns a thread-safe snapshot of `staging_progress` scoped to `db_path`."""
    key = _db_state_key(db_path)
    with _STAGING_LOCK:
        active_map = _ACTIVE_SESSIONS_BY_DB.get(key)
        if active_map:
            first_sess = next(iter(active_map.values()))
            return _snapshot_session_progress_locked(first_sess)
        completed = _LAST_COMPLETED_STAGING_BY_DB.get(key)
        if completed is not None:
            return dict(completed)
    return _default_staging_progress()


def _get_pending_staging_specs_for_db(db_path: Optional[Path | str] = None) -> list[dict[str, Any]]:
    """Returns pending (not-yet-committed) batch specs across active staging sessions for `db_path`."""
    key = _db_state_key(db_path)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    with _STAGING_LOCK:
        active_map = _ACTIVE_SESSIONS_BY_DB.get(key)
        if not active_map:
            return []
        for sess in active_map.values():
            for bn, sp in (sess.get("pending_specs") or {}).items():
                if bn not in seen:
                    seen.add(bn)
                    out.append(dict(sp))
    return out


def wait_for_active_staging(
    timeout: float = 30.0,
    *,
    db_path: Optional[Path | str] = None,
    staging_job_id: Optional[str] = None,
) -> dict[str, Any]:
    """
    Deterministic synchronization helper that blocks until active background staging
    session(s) complete (or `timeout` seconds elapse).
    """
    deadline = time.perf_counter() + max(0.05, float(timeout or 30.0))
    target_job = str(staging_job_id or "").strip()
    key = _db_state_key(db_path)

    while True:
        with _STAGING_LOCK:
            if target_job:
                evt = _STAGING_EVENTS_BY_JOB.get(target_job)
                events = [evt] if (evt is not None and not evt.is_set()) else []
            else:
                active_map = _ACTIVE_SESSIONS_BY_DB.get(key) or {}
                events = [
                    sess["done_event"]
                    for sess in active_map.values()
                    if isinstance(sess.get("done_event"), threading.Event) and not sess["done_event"].is_set()
                ]
        if not events:
            break
        rem = deadline - time.perf_counter()
        if rem <= 0.0:
            break
        events[0].wait(timeout=min(rem, 0.25))

    prog = get_staging_progress(db_path)
    with _STAGING_LOCK:
        jid_lookup = target_job or str(prog.get("staging_job_id") or "")
        last_res = dict(_STAGING_RESULTS_BY_JOB.get(jid_lookup) or {})
        still_active = bool(
            (target_job and ( target_job in _STAGING_EVENTS_BY_JOB and not _STAGING_EVENTS_BY_JOB[target_job].is_set() ))
            or (not target_job and bool(_ACTIVE_SESSIONS_BY_DB.get(key)))
        )

    return {
        "ok": not still_active,
        "completed": not still_active,
        "staging_progress": prog,
        "result": last_res,
    }

_GRADED_MANIFEST_EXTRA_COLS: tuple[str, ...] = (
    "Print Label",
    "Card_Size",
    "Is_Graded",
    "Grading_Company",
    "Graded_Grade",
    "Cert_Number",
    "Graded_Subgrades",
    "Cert_Lookup_URL",
    "Slab_Verified",
    "Skip_Label",
    "Stage2_Status",
    "Stack_ID",
    "Stack_Role",
    "Stack_Count",
    "Stack_Seq",
    "Excluded_Identities",
    "Unknown_Card",
    "Priority_Lane",
)

_USER_EDITABLE_MANIFEST_FIELDS: tuple[str, ...] = (
    "Set",
    "Subset_Parallel",
    "Card_Number",
    "Player",
    "Team",
    "Print_Run",
    "Attributes",
    "Needs_Review",
    "Review_Reason",
    "Front_File",
    "Back_File",
    "Print Label",
    "Hold_Tag",
    "Raw_Price",
    "Min_Sale_Price",
    "Rec_Sale_Price",
    "Manual_Override",
    "Centering_Manual_Override",
    "Stack_ID",
    "Stack_Role",
    "Stack_Count",
    "Stack_Seq",
    "Excluded_Identities",
    "Unknown_Card",
    "Ignore_Multifeed",
)


def _get_manifest_columns() -> list[str]:
    cols = list(BATCH_MANIFEST_COLUMNS)
    if "Centering_Manual_Override" not in cols:
        cols.append("Centering_Manual_Override")
    for extra in _GRADED_MANIFEST_EXTRA_COLS:
        if extra not in cols:
            cols.append(extra)
    return cols


# ==============================================================================
# 1. LIVE DYNAMIC PATH & PID LIVENESS RESOLVERS (100% %TEMP% ISOLATED)
# ==============================================================================
def resolve_queue_db_path(db_path: Optional[Path | str] = None) -> Path:
    """
    Resolves `<live_base_dir>/Cache/System/global_scan_queue.sqlite3` dynamically at call time,
    honoring explicit `db_path`, `Core.config` monkeypatches, and `os.environ['CARDS_BASE_DIR']`.
    """
    if db_path is not None and str(db_path).strip():
        return Path(db_path)

    live_base = _cfg.get_live_base_dir()
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", live_base)
    cfg_sys = getattr(_cfg, "CACHE_SYSTEM_DIR", None)
    if cfg_sys is not None:
        p_sys = Path(cfg_sys)
        init_sys = Path(init_base) / "Cache" / "System"
        if p_sys != init_sys:
            return p_sys / "global_scan_queue.sqlite3"
    return _cfg.resolve_sandbox_write_path(Path(live_base) / "Cache" / "System" / "global_scan_queue.sqlite3")


def _resolve_live_batches_dir() -> Path:
    """Resolves active `BATCHES_DIR` dynamically across `Core.batch_processor`, `Core.config`, and env vars."""
    import Core.batch_processor as _bp

    live_sl = _cfg.get_live_set_library_root()
    init_sl = getattr(_cfg, "_INITIAL_SET_LIBRARY_ROOT", live_sl)
    init_batches = Path(init_sl) / "Unprocessed_Cards" / "Batches"

    bp_b = getattr(_bp, "BATCHES_DIR", None)
    cfg_b = getattr(_cfg, "BATCHES_DIR", None)
    if bp_b is not None and Path(bp_b) != init_batches:
        return Path(bp_b)
    if cfg_b is not None and Path(cfg_b) != init_batches:
        return Path(cfg_b)
    if Path(live_sl) != Path(init_sl):
        return Path(live_sl) / "Unprocessed_Cards" / "Batches"
    if cfg_b is not None:
        return Path(cfg_b)
    return Path(live_sl) / "Unprocessed_Cards" / "Batches"


def _resolve_live_scan_roots() -> list[Path]:
    """Resolves active `[INPUT_PATH, FALLBACK_SCAN_PATH]` dynamically at call time."""
    import Core.batch_processor as _bp

    live_sl = _cfg.get_live_set_library_root()
    init_sl = getattr(_cfg, "_INITIAL_SET_LIBRARY_ROOT", live_sl)
    live_base = _cfg.get_live_base_dir()
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", live_base)

    init_in = Path(init_sl) / "Unprocessed_Cards" / "Incoming_Scans"
    bp_in = Path(getattr(_bp, "INPUT_PATH", getattr(_cfg, "INPUT_PATH", init_in)))
    cfg_in = Path(getattr(_cfg, "INPUT_PATH", bp_in))
    if bp_in != init_in:
        eff_in = bp_in
    elif cfg_in != init_in:
        eff_in = cfg_in
    elif Path(live_sl) != Path(init_sl):
        eff_in = Path(live_sl) / "Unprocessed_Cards" / "Incoming_Scans"
    else:
        eff_in = bp_in

    init_fb = Path(init_base) / "Raw_Scans"
    bp_fb = Path(getattr(_bp, "FALLBACK_SCAN_PATH", getattr(_cfg, "FALLBACK_SCAN_PATH", init_fb)))
    cfg_fb = Path(getattr(_cfg, "FALLBACK_SCAN_PATH", bp_fb))
    if bp_fb != init_fb:
        eff_fb = bp_fb
    elif cfg_fb != init_fb:
        eff_fb = cfg_fb
    elif Path(live_base) != Path(init_base):
        eff_fb = Path(live_base) / "Raw_Scans"
    else:
        eff_fb = bp_fb

    return [eff_in, eff_fb]


def _get_queue_pause_flag_path(db_path: Optional[Path | str] = None) -> Path:
    eff_db = resolve_queue_db_path(db_path)
    return eff_db.parent / "global_scan_queue.pause.json"


def _is_sqlite_queue_control_paused(
    db_path: Optional[Path | str] = None,
    *,
    readonly_conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Checks optional/canonical `queue_control` table (`paused` column or `key='paused'`) read-only."""
    try:
        owns_conn = False
        if readonly_conn is not None:
            conn = readonly_conn
        else:
            eff_db = resolve_queue_db_path(db_path)
            if not eff_db.is_file():
                return False
            uri = f"{eff_db.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            owns_conn = True
        try:
            cols = {
                str(r[1]).strip().lower()
                for r in conn.execute("PRAGMA table_info(queue_control)").fetchall()
            }
            if not cols:
                return False
            if "paused" in cols:
                row = conn.execute(
                    "SELECT COALESCE(MAX(CASE WHEN LOWER(TRIM(CAST(paused AS TEXT))) IN ('1', 'true', 'yes') THEN 1 ELSE 0 END), 0) FROM queue_control"
                ).fetchone()
                if row is not None and int(row[0] or 0) > 0:
                    return True
            if "key" in cols and "value" in cols:
                row_kv = conn.execute(
                    "SELECT value FROM queue_control WHERE LOWER(TRIM(key)) = 'paused' LIMIT 1"
                ).fetchone()
                if row_kv is not None and str(row_kv[0] or "").strip().lower() in ("1", "true", "yes"):
                    return True
        finally:
            if owns_conn:
                conn.close()
    except Exception:
        pass
    return False


def _set_sqlite_queue_control_paused(
    db_path: Optional[Path | str] = None,
    *,
    paused: bool,
    reason: str = "",
) -> None:
    """Synchronizes `queue_control` table pause state across canonical (`id=1, paused`) and minimal schemas."""
    try:
        eff_db = resolve_queue_db_path(db_path)
        if not paused and not eff_db.is_file():
            return
        conn = _open_queue_db(eff_db, ensure_schema=True)
        try:
            _begin_immediate_with_retry(conn)
            try:
                cols = {
                    str(r["name"]).strip().lower()
                    for r in conn.execute("PRAGMA table_info(queue_control)").fetchall()
                }
                now_ts = time.time()
                p_int = 1 if paused else 0
                rsn = str(reason or "") if paused else ""
                if "paused" in cols:
                    cur = conn.execute("UPDATE queue_control SET paused = ?", (p_int,))
                    if "reason" in cols:
                        conn.execute("UPDATE queue_control SET reason = ?", (rsn,))
                    if "updated_at" in cols:
                        conn.execute("UPDATE queue_control SET updated_at = ?", (now_ts,))
                    if int(cur.rowcount or 0) == 0 and paused:
                        if {"id", "paused", "reason", "updated_at"}.issubset(cols):
                            conn.execute(
                                "INSERT OR REPLACE INTO queue_control (id, paused, reason, updated_at) VALUES (1, ?, ?, ?)",
                                (p_int, rsn, now_ts),
                            )
                        else:
                            conn.execute("INSERT INTO queue_control (paused) VALUES (?)", (p_int,))
                if "key" in cols and "value" in cols:
                    cur_kv = conn.execute(
                        "UPDATE queue_control SET value = ? WHERE LOWER(TRIM(key)) = 'paused'",
                        (str(p_int),),
                    )
                    if int(cur_kv.rowcount or 0) == 0 and paused:
                        conn.execute(
                            "INSERT INTO queue_control (key, value) VALUES ('paused', ?)",
                            (str(p_int),),
                        )
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
        finally:
            conn.close()
    except Exception:
        pass


def _is_queue_pause_flag_set(
    db_path: Optional[Path | str] = None,
    *,
    readonly_conn: Optional[sqlite3.Connection] = None,
) -> bool:
    try:
        if _get_queue_pause_flag_path(db_path).is_file():
            return True
    except Exception:
        pass
    return _is_sqlite_queue_control_paused(db_path, readonly_conn=readonly_conn)


def _write_queue_pause_flag(db_path: Optional[Path | str] = None, reason: str = "") -> Path:
    p = _get_queue_pause_flag_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(
        p,
        {
            "paused_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "paused_at_epoch": time.time(),
            "reason": str(reason or "Paused by user"),
        },
    )
    _set_sqlite_queue_control_paused(db_path, paused=True, reason=reason)
    return p


def _clear_queue_pause_flag(db_path: Optional[Path | str] = None) -> None:
    try:
        _get_queue_pause_flag_path(db_path).unlink(missing_ok=True)
    except Exception:
        pass
    if _is_sqlite_queue_control_paused(db_path):
        _set_sqlite_queue_control_paused(db_path, paused=False, reason="")


def _gsq_long_path(p: Any) -> str:
    """C9: Windows long-path-safe string for PIL opens (falls back to `str(p)`)."""
    try:
        from Core.safe_image_io import long_path

        return long_path(p)
    except Exception:
        return str(p)


def clear_queue_pause_for_lane_resume(db_path: Optional[Path | str] = None) -> bool:
    """
    v0.29.0-beta.9 pause->resume stall fix: clears ONLY the queue-level pause signal
    (`global_scan_queue.pause.json` + SQLite `queue_control.paused`) when a single
    `scan_ingest` / `stage2_polish` lane is resumed from the Live Monitor. Without this,
    a queue-level pause (`pause_scan_queue`) kept `_combined_pause_cb()` True forever after a
    per-lane Resume, so the consumer never claimed another slice. Never calls back into `cli`.
    """
    try:
        eff_db = resolve_queue_db_path(db_path)
        was_set = _is_queue_pause_flag_set(eff_db)
        if was_set:
            _clear_queue_pause_flag(eff_db)
        return bool(was_set)
    except Exception:
        return False


def clear_all_scan_queue_pause_states(db_path: Optional[Path | str] = None) -> dict[str, Any]:
    """
    Clears ALL global scan queue pause states (`global_scan_queue.pause.json`, SQLite `queue_control.paused`,
    and any paused `scan_ingest` / `stage2_polish` worker lane pause flags in `cli.py`).
    Called automatically on `Process Scoped Batches`, `Reprocess Batch`, and `Resume Queue`.
    """
    eff_db = resolve_queue_db_path(db_path)
    was_paused = _is_queue_pause_flag_set(eff_db)
    _clear_queue_pause_flag(eff_db)
    resumed_lanes: list[str] = []
    try:
        cli_mod = sys.modules.get("cli")
        default_live_db = resolve_queue_db_path(None)
        if cli_mod is not None and str(eff_db).lower() == str(default_live_db).lower():
            proc_lanes = getattr(cli_mod, "PROCESS_LANES", {}) or {}
            resume_fn = getattr(cli_mod, "resume_active_job", None)
            get_state_fn = getattr(cli_mod, "get_active_job_state", None)
            get_pause_fn = getattr(cli_mod, "get_lane_pause_file", None)
            for lk in list(proc_lanes.keys()):
                lk_s = str(lk)
                st_l = get_state_fn(lane=lk_s) if callable(get_state_fn) else {}
                jt = str((st_l or {}).get("job_type") or "").strip()
                st_u = str((st_l or {}).get("status") or "").strip().upper()
                has_pf = callable(get_pause_fn) and Path(get_pause_fn(lk_s)).exists()
                if jt in ("scan_ingest", "stage2_polish") and (has_pf or st_u == "PAUSED"):
                    if callable(resume_fn):
                        resume_fn(lane=lk_s)
                    elif has_pf:
                        Path(get_pause_fn(lk_s)).unlink(missing_ok=True)
                    resumed_lanes.append(lk_s)
                elif lk_s.startswith("slot_polish_") and has_pf:
                    if callable(resume_fn):
                        resume_fn(lane=lk_s)
                    else:
                        Path(get_pause_fn(lk_s)).unlink(missing_ok=True)
                    resumed_lanes.append(lk_s)
    except Exception:
        pass
    return {
        "was_paused": bool(was_paused or resumed_lanes),
        "resumed_lanes": resumed_lanes,
    }


def _is_worker_pid_alive(pid: int) -> bool:
    """Checks whether `pid` is a currently running OS process via `Core.config._is_lock_holder_pid_alive`."""
    try:
        pid_i = int(pid or 0)
        if pid_i <= 0:
            return False
        return bool(_cfg._is_lock_holder_pid_alive(pid_i))
    except Exception:
        return False


# ==============================================================================
# 2. CRASH-SAFE SQLITE WAL CONNECTION & SCHEMA MANAGEMENT
# ==============================================================================
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scan_batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_name TEXT UNIQUE NOT NULL,
    folder_path TEXT NOT NULL DEFAULT '',
    out_dir TEXT NOT NULL DEFAULT '',
    batting_order INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'staged',
    scope_mode TEXT NOT NULL DEFAULT 'unscoped_auto',
    scope_filters_json TEXT NOT NULL DEFAULT '[]',
    batch_config_json TEXT NOT NULL DEFAULT '{}',
    shared_learned_state_json TEXT NOT NULL DEFAULT '{}',
    total_cards INTEGER NOT NULL DEFAULT 0,
    pre_quarantined_count INTEGER NOT NULL DEFAULT 0,
    first_sku TEXT NOT NULL DEFAULT '',
    last_sku TEXT NOT NULL DEFAULT '',
    allow_cardsight INTEGER NOT NULL DEFAULT 0,
    cardsight_calls_used INTEGER NOT NULL DEFAULT 0,
    cardsight_stacks_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL DEFAULT 0.0,
    completed_at REAL
);

CREATE TABLE IF NOT EXISTS scan_card_items (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_name TEXT NOT NULL,
    batting_order INTEGER NOT NULL DEFAULT 1,
    scan_index INTEGER NOT NULL,
    preassigned_sku TEXT UNIQUE NOT NULL,
    source_key TEXT NOT NULL DEFAULT '',
    unit_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    priority_lane INTEGER NOT NULL DEFAULT 2,
    triage_score REAL NOT NULL DEFAULT 0.0,
    triage_json TEXT NOT NULL DEFAULT '{}',
    stack_id TEXT NOT NULL DEFAULT '',
    stack_role TEXT NOT NULL DEFAULT 'leader',
    stack_seq INTEGER NOT NULL DEFAULT 1,
    stack_count INTEGER NOT NULL DEFAULT 1,
    excluded_identities_json TEXT NOT NULL DEFAULT '[]',
    unknown_card INTEGER NOT NULL DEFAULT 0,
    allow_cardsight INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT,
    worker_pid INTEGER,
    claimed_at REAL,
    heartbeat_at REAL,
    completed_at REAL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    manifest_row_json TEXT,
    item_metadata_json TEXT,
    card_geometry_json TEXT,
    phase_timings_json TEXT,
    error_msg TEXT,
    UNIQUE(batch_name, scan_index),
    FOREIGN KEY(batch_name) REFERENCES scan_batches(batch_name) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_scan_batches_order_status
    ON scan_batches(status, batting_order, batch_id);

CREATE INDEX IF NOT EXISTS idx_scan_items_claim
    ON scan_card_items(status, batting_order, batch_name, scan_index);

CREATE INDEX IF NOT EXISTS idx_scan_items_batch_scan
    ON scan_card_items(batch_name, scan_index);

CREATE TABLE IF NOT EXISTS stage2_polish_queue (
    s2_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_name TEXT NOT NULL,
    sku TEXT NOT NULL,
    out_dir TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    source TEXT NOT NULL DEFAULT 'post_commit_auto',
    scope TEXT NOT NULL DEFAULT 'committed',
    batch_or_set TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 100,
    claimed_by TEXT,
    worker_id TEXT,
    worker_pid INTEGER,
    enqueued_at REAL NOT NULL DEFAULT 0.0,
    claimed_at REAL,
    completed_at REAL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    available_after REAL NOT NULL DEFAULT 0.0,
    result_json TEXT,
    error_msg TEXT,
    UNIQUE(batch_name, sku)
);

CREATE TABLE IF NOT EXISTS queue_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    paused INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0.0
);
"""


def _configure_sqlite_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")


def _ensure_v28_scan_queue_schema(conn: sqlite3.Connection) -> None:
    """
    Idempotent `ALTER TABLE` migration for v0.27 -> v0.28 priority lanes, Copy Stacks,
    CardSightAI caps, Stage-2 backoff columns, and `queue_control`.
    CRITICAL INVARIANT: ALL `ALTER TABLE ... ADD COLUMN` statements MUST execute BEFORE
    any `CREATE INDEX` referencing v0.28 columns so pre-existing v0.27 SQLite DBs never
    fail with `sqlite3.OperationalError: no such column`.
    """
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS queue_control (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                paused INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0.0
            )
            """
        )
    except sqlite3.OperationalError:
        pass

    for tbl, col_defs in (
        (
            "scan_batches",
            (
                "allow_cardsight INTEGER NOT NULL DEFAULT 0",
                "cardsight_calls_used INTEGER NOT NULL DEFAULT 0",
                "cardsight_stacks_json TEXT NOT NULL DEFAULT '[]'",
            ),
        ),
        (
            "scan_card_items",
            (
                "priority_lane INTEGER NOT NULL DEFAULT 2",
                "triage_score REAL NOT NULL DEFAULT 0.0",
                "triage_json TEXT NOT NULL DEFAULT '{}'",
                "stack_id TEXT NOT NULL DEFAULT ''",
                "stack_role TEXT NOT NULL DEFAULT 'leader'",
                "stack_seq INTEGER NOT NULL DEFAULT 1",
                "stack_count INTEGER NOT NULL DEFAULT 1",
                "excluded_identities_json TEXT NOT NULL DEFAULT '[]'",
                "unknown_card INTEGER NOT NULL DEFAULT 0",
                "allow_cardsight INTEGER NOT NULL DEFAULT 0",
            ),
        ),
        (
            "stage2_polish_queue",
            (
                "out_dir TEXT NOT NULL DEFAULT ''",
                "status TEXT NOT NULL DEFAULT 'pending'",
                "source TEXT NOT NULL DEFAULT 'post_commit_auto'",
                "scope TEXT NOT NULL DEFAULT 'committed'",
                "batch_or_set TEXT NOT NULL DEFAULT ''",
                "priority INTEGER NOT NULL DEFAULT 100",
                "claimed_by TEXT",
                "worker_id TEXT",
                "worker_pid INTEGER",
                "enqueued_at REAL NOT NULL DEFAULT 0.0",
                "claimed_at REAL",
                "completed_at REAL",
                "attempt_count INTEGER NOT NULL DEFAULT 0",
                "retry_count INTEGER NOT NULL DEFAULT 0",
                "available_after REAL NOT NULL DEFAULT 0.0",
                "result_json TEXT",
                "error_msg TEXT",
            ),
        ),
        (
            "queue_control",
            (
                "paused INTEGER NOT NULL DEFAULT 0",
                "reason TEXT NOT NULL DEFAULT ''",
                "updated_at REAL NOT NULL DEFAULT 0.0",
            ),
        ),
    ):
        tbl_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (tbl,),
        ).fetchone()
        if tbl_exists is None:
            continue
        existing_cols = {
            str(r[1]).strip().lower()
            for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
        }
        for c_def in col_defs:
            col_name = c_def.split()[0].strip().lower()
            if col_name in existing_cols:
                continue
            try:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {c_def}")
                existing_cols.add(col_name)
            except sqlite3.OperationalError:
                pass

    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_scan_items_priority_claim ON scan_card_items(status, priority_lane, batting_order, item_id)",
        "CREATE INDEX IF NOT EXISTS idx_scan_items_stack ON scan_card_items(batch_name, stack_id, stack_seq)",
        "CREATE INDEX IF NOT EXISTS idx_stage2_claim_prio ON stage2_polish_queue(status, priority)",
        "CREATE INDEX IF NOT EXISTS idx_stage2_claimed_by ON stage2_polish_queue(status, claimed_by)",
    ):
        try:
            conn.execute(idx_sql)
        except sqlite3.OperationalError:
            pass


def _open_queue_db(db_path: Optional[Path | str] = None, *, ensure_schema: bool = True) -> sqlite3.Connection:
    eff_path = resolve_queue_db_path(db_path)
    existed_before = eff_path.is_file()
    eff_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(eff_path.resolve()).lower() if existed_before else str(eff_path).lower()
    cur_mtime_ns = 0
    if existed_before:
        try:
            cur_mtime_ns = int(eff_path.stat().st_mtime_ns)
        except OSError:
            cur_mtime_ns = 0

    conn = sqlite3.connect(str(eff_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        _configure_sqlite_pragmas(conn)
        # Fast-path: cache (db_path, mtime_ns) schema-migrated state in process memory so
        # repeated opens / polls NEVER re-run `_ensure_v28_scan_queue_schema` ALTER TABLE /
        # CREATE INDEX checks when the DB file is already migrated.
        already_migrated_for_mtime = (
            existed_before
            and key in _INITIALIZED_DB_PATHS
            and cur_mtime_ns > 0
            and _SCHEMA_MIGRATED_DB_MTIMES.get(key) == cur_mtime_ns
        )
        if not ensure_schema and existed_before and key in _INITIALIZED_DB_PATHS:
            should_migrate = False
        elif already_migrated_for_mtime:
            should_migrate = False
        else:
            should_migrate = bool(ensure_schema or (existed_before and key not in _INITIALIZED_DB_PATHS))
        if should_migrate:
            with _DB_INIT_LOCK:
                key_resolved = str(eff_path.resolve()).lower() if eff_path.exists() else key
                chk = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='scan_batches'"
                ).fetchone()
                if ensure_schema and chk is None:
                    conn.executescript(_SCHEMA_SQL)
                elif ensure_schema and key_resolved not in _INITIALIZED_DB_PATHS:
                    conn.executescript(_SCHEMA_SQL)
                _ensure_v28_scan_queue_schema(conn)
                _configure_sqlite_pragmas(conn)
                if chk is not None or ensure_schema:
                    _INITIALIZED_DB_PATHS.add(key_resolved)
                    try:
                        _SCHEMA_MIGRATED_DB_MTIMES[key_resolved] = int(eff_path.stat().st_mtime_ns)
                    except OSError:
                        pass
    except Exception:
        conn.close()
        raise
    return conn


def init_queue_db(db_path: Optional[Path | str] = None) -> Path:
    """Initializes the SQLite WAL database and tables idempotently, returning the DB path."""
    eff_path = resolve_queue_db_path(db_path)
    conn = _open_queue_db(eff_path, ensure_schema=True)
    conn.close()
    return eff_path


def _begin_immediate_with_retry(conn: sqlite3.Connection, retries: int = 8) -> None:
    last_err: Optional[Exception] = None
    for attempt in range(max(1, int(retries))):
        try:
            conn.execute("BEGIN IMMEDIATE;")
            return
        except sqlite3.OperationalError as exc:
            last_err = exc
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                time.sleep(0.015 * (attempt + 1))
                continue
            raise
    if last_err is not None:
        raise last_err


# ==============================================================================
# 3. SCANCARDUNIT SERIALIZATION & BATCH LOCKFILE HELPERS
# ==============================================================================
def serialize_scan_card_unit(unit: Any) -> dict[str, Any]:
    return {
        "unit_type": str(getattr(unit, "unit_type", "png_pair") or "png_pair"),
        "front_path": str(getattr(unit, "front_path", "") or ""),
        "back_path": str(unit.back_path) if getattr(unit, "back_path", None) is not None else None,
        "source_key": str(getattr(unit, "source_key", "") or ""),
        "holder_type": str(getattr(unit, "holder_type", "penny_sleeve") or "penny_sleeve"),
        "scan_feed": str(getattr(unit, "scan_feed", "fanfold_0deg") or "fanfold_0deg"),
        "numeric_index": getattr(unit, "numeric_index", None),
        "single_sided": bool(getattr(unit, "single_sided", False)),
        "has_explicit_fb_marker": bool(getattr(unit, "has_explicit_fb_marker", False)),
        "multifeed_whitelisted": bool(getattr(unit, "multifeed_whitelisted", False)),
    }


def deserialize_scan_card_unit(data: dict[str, Any]):
    from Core.batch_processor import ScanCardUnit

    if isinstance(data, ScanCardUnit):
        return data
    d = data if isinstance(data, dict) else {}
    fp_raw = str(d.get("front_path") or "").strip()
    bp_raw = d.get("back_path")
    bp = Path(str(bp_raw)) if (bp_raw is not None and str(bp_raw).strip()) else None
    num_idx = d.get("numeric_index")
    if num_idx is not None:
        try:
            num_idx = int(num_idx)
        except Exception:
            num_idx = None
    return ScanCardUnit(
        unit_type=str(d.get("unit_type") or "png_pair"),
        front_path=Path(fp_raw),
        back_path=bp,
        source_key=str(d.get("source_key") or (Path(fp_raw).name if fp_raw else "")),
        holder_type=str(d.get("holder_type") or "penny_sleeve"),
        scan_feed=str(d.get("scan_feed") or "fanfold_0deg"),
        numeric_index=num_idx,
        single_sided=bool(d.get("single_sided", False)),
        has_explicit_fb_marker=bool(d.get("has_explicit_fb_marker", False)),
        multifeed_whitelisted=bool(d.get("multifeed_whitelisted", False)),
    )


def _stamp_queue_batch_lockfile(batch_name: str, out_dir: Path) -> None:
    """Stamps `<out_dir>/.batch_processing.lock` immediately so `isLockedByScanIngest == True`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    now_t = time.time()
    payload = {
        "pid": os.getpid(),
        "batch_name": str(batch_name or ""),
        "job_type": "scan_ingest",
        "queue_managed": True,
        "acquired_at": now_t,
        "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    atomic_write_text(out_dir / ".batch_processing.lock", json.dumps(payload, indent=2), encoding="utf-8")


def _clear_queue_batch_lockfiles(out_dir: Path) -> None:
    """Unconditionally removes `.batch_processing.lock` and `.batch_worker.lock.json` when batch finishes."""
    for fname in (".batch_processing.lock", ".batch_worker.lock.json"):
        lp = out_dir / fname
        for _ in range(4):
            try:
                if lp.exists():
                    lp.unlink(missing_ok=True)
                break
            except Exception:
                time.sleep(0.02)


def _atomic_write_json(path: Path, data: Any) -> Path:
    atomic_write_text(Path(path), json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return Path(path)


def _atomic_write_csv_df(path: Path, df: pd.DataFrame, encoding: str = "utf-8-sig") -> Path:
    target = Path(path)
    atomic_write_bytes(
        target,
        lambda tmp_p: df.to_csv(tmp_p, index=False, encoding=encoding),
    )
    return target


# ==============================================================================
# 4. PHASE A — QUEUE STAGING, PRE-SKU MULTIFEED QUARANTINE & CONTIGUOUS SKUS
# ==============================================================================
def _load_already_processed_source_keys(out_dir: Path) -> set[str]:
    """Reads `<out_dir>/Batch_Inventory_Manifest.csv` and `.processed_pdfs.json` for already-done keys."""
    done: set[str] = set()
    cp_file = out_dir / ".processed_pdfs.json"
    if cp_file.is_file():
        try:
            raw_cp = json.loads(cp_file.read_text(encoding="utf-8-sig"))
            if isinstance(raw_cp, dict):
                for k in raw_cp.keys():
                    ks = str(k or "").strip().lower()
                    if ks:
                        done.add(ks)
        except Exception:
            pass

    man_file = out_dir / "Batch_Inventory_Manifest.csv"
    if man_file.is_file():
        try:
            df = pd.read_csv(man_file, dtype=str, keep_default_na=False)
            src_col = next(
                (c for c in ("Source_PDF", "Source_File", "PDF_File", "Original_PDF") if c in df.columns),
                None,
            )
            if src_col:
                for val in df[src_col].tolist():
                    sv = str(val or "").strip()
                    if sv:
                        done.add(sv.lower())
                        if "+" not in sv:
                            done.add(Path(sv).name.lower())
        except Exception:
            pass
    return done


def _normalize_incoming_batch_spec(raw_spec: dict[str, Any], default_order: int) -> dict[str, Any]:
    b_name = str(raw_spec.get("batch_name") or raw_spec.get("batchName") or "").strip()
    try:
        b_order = int(raw_spec.get("batting_order", raw_spec.get("battingOrder", default_order)) or default_order)
    except Exception:
        b_order = default_order

    raw_mode = str(raw_spec.get("scope_mode") or raw_spec.get("scopeMode") or "").strip().lower()
    unscoped_flag = bool(raw_spec.get("unscoped_auto") or raw_spec.get("unscopedAuto"))
    raw_filters = raw_spec.get("scope_filters") if "scope_filters" in raw_spec else raw_spec.get("scopeFilters")
    locked_set = str(raw_spec.get("locked_set") or raw_spec.get("lockedSet") or "").strip()
    locked_subset = str(raw_spec.get("locked_subset") or raw_spec.get("lockedSubset") or "").strip()

    norm_filters: list[dict] = []
    if raw_mode == "unscoped_auto" or unscoped_flag:
        scope_mode = "unscoped_auto"
        norm_filters = []
    else:
        try:
            from Core.scope_filters import normalize_scope_filters

            norm_filters = normalize_scope_filters(
                scope_filters=raw_filters,
                locked_set=locked_set or None,
                locked_subset=locked_subset or None,
            )
        except Exception:
            norm_filters = list(raw_filters) if isinstance(raw_filters, list) else []
        scope_mode = "scoped" if norm_filters else "unscoped_auto"

    if "fast_id_only" in raw_spec and raw_spec["fast_id_only"] is not None:
        fast_id_only = bool(raw_spec["fast_id_only"])
    elif "fastIdOnly" in raw_spec and raw_spec["fastIdOnly"] is not None:
        fast_id_only = bool(raw_spec["fastIdOnly"])
    else:
        fast_id_only = bool(RUNTIME_CONFIG.get("batch_fast_id_only", True))

    raw_cs = str(raw_spec.get("card_size") or raw_spec.get("cardSize") or "auto").strip().lower()
    card_size = raw_cs if raw_cs in ("auto", "standard", "mini", "oversized", "graded") else "auto"

    try:
        default_raw_price = float(
            raw_spec.get("default_raw_price", raw_spec.get("defaultRawPrice", 1.0)) or 1.0
        )
    except Exception:
        default_raw_price = 1.0

    raw_uc = raw_spec.get("apply_uniform_crop", raw_spec.get("applyUniformCrop", None))
    apply_uniform_crop = (
        bool(RUNTIME_CONFIG.get("batch_apply_uniform_crop", True)) if raw_uc is None else bool(raw_uc)
    )

    parallel_heavy_mode = bool(raw_spec.get("parallel_heavy_mode", raw_spec.get("parallelHeavyMode", False)))
    auto_split_flatbed = bool(raw_spec.get("auto_split_flatbed", raw_spec.get("autoSplitFlatbed", True)))
    flatbed_flip_mode = str(raw_spec.get("flatbed_flip_mode") or "auto").strip() or "auto"
    scope_allows_cs = any(
        isinstance(sf, dict) and bool(sf.get("allow_cardsight", sf.get("allowCardsight", False)))
        for sf in norm_filters
    )
    if "allow_cardsight" in raw_spec or "allowCardsight" in raw_spec:
        allow_cardsight = bool(raw_spec.get("allow_cardsight", raw_spec.get("allowCardsight", False)))
    else:
        allow_cardsight = bool(scope_allows_cs)
    enable_cardsight_fallback = bool(
        raw_spec.get("enable_cardsight_fallback", raw_spec.get("enableCardsightFallback", allow_cardsight))
    )
    enable_copy_stacking = bool(raw_spec.get("enable_copy_stacking", raw_spec.get("enableCopyStacking", True)))
    ocr_signals_by_source = (
        dict(raw_spec["ocr_signals_by_source"])
        if isinstance(raw_spec.get("ocr_signals_by_source"), dict)
        else {}
    )
    priority_lanes_by_source = (
        dict(raw_spec["priority_lanes_by_source"])
        if isinstance(raw_spec.get("priority_lanes_by_source"), dict)
        else {}
    )
    quality_flags_by_source = (
        dict(raw_spec["quality_flags_by_source"])
        if isinstance(raw_spec.get("quality_flags_by_source"), dict)
        else {}
    )
    is_graded_batch = (card_size == "graded") or bool(raw_spec.get("is_graded_batch", False))
    enable_cert_lookup = bool(raw_spec.get("enable_cert_lookup", False))
    auto_delete_multifeeds = bool(raw_spec.get("auto_delete_multifeeds", True))
    permanent_delete_multifeeds = bool(raw_spec.get("permanent_delete_multifeeds", False))
    preset_name = str(raw_spec.get("preset_name") or raw_spec.get("presetName") or "").strip()
    folder_path_str = str(
        raw_spec.get("folder_path") or raw_spec.get("folderPath") or raw_spec.get("source_folder") or ""
    ).strip()
    try:
        est_cards = max(
            0,
            int(
                raw_spec.get(
                    "estimated_cards",
                    raw_spec.get("card_count", raw_spec.get("cardCount", 0)),
                )
                or 0
            ),
        )
    except Exception:
        est_cards = 0

    return {
        "batch_name": b_name,
        "batting_order": b_order,
        "scope_mode": scope_mode,
        "scope_filters": norm_filters,
        "preset_name": preset_name,
        "locked_set": locked_set,
        "locked_subset": locked_subset,
        "fast_id_only": fast_id_only,
        "card_size": card_size,
        "default_raw_price": default_raw_price,
        "apply_uniform_crop": apply_uniform_crop,
        "parallel_heavy_mode": parallel_heavy_mode,
        "auto_split_flatbed": auto_split_flatbed,
        "flatbed_flip_mode": flatbed_flip_mode,
        "allow_cardsight": allow_cardsight,
        "enable_cardsight_fallback": enable_cardsight_fallback,
        "enable_copy_stacking": enable_copy_stacking,
        "ocr_signals_by_source": ocr_signals_by_source,
        "priority_lanes_by_source": priority_lanes_by_source,
        "quality_flags_by_source": quality_flags_by_source,
        "is_graded_batch": is_graded_batch,
        "enable_cert_lookup": enable_cert_lookup,
        "auto_delete_multifeeds": auto_delete_multifeeds,
        "permanent_delete_multifeeds": permanent_delete_multifeeds,
        "folder_path": folder_path_str,
        "estimated_cards": est_cards,
        "preserved_manual_overrides": (
            list(raw_spec["preserved_manual_overrides"])
            if isinstance(raw_spec.get("preserved_manual_overrides"), list)
            else []
        ),
        "reuse_first_sku": str(raw_spec.get("reuse_first_sku") or "").strip(),
    }


def _bump_hub_revisions(*keys: str) -> None:
    hub_mod = sys.modules.get("launch_tabulas_hub")
    if hub_mod is None:
        return
    bump_fn = getattr(hub_mod, "_bump_revision", None)
    if not callable(bump_fn):
        return
    for k in keys:
        try:
            bump_fn(k)
        except Exception:
            pass


def _create_staging_session_context(
    normalized_specs: list[dict[str, Any]],
    *,
    eff_db_path: Path,
    register_task_monitor: bool = True,
) -> dict[str, Any]:
    from Core.master_logger import (
        _append_text_with_retry,
        _format_timestamp_ms,
        get_daily_master_log_dir,
        log_master_event,
    )

    now_dt = datetime.now()
    ymd = now_dt.strftime("%Y%m%d")
    hms = now_dt.strftime("%H%M%S")
    staging_job_id = f"stg_{ymd}_{hms}_{uuid.uuid4().hex[:6]}"

    day_dir = get_daily_master_log_dir(now=now_dt)
    log_path = day_dir / f"{ymd}_{hms}_scan_staging.log"

    total_batches = len(normalized_specs)
    estimated_cards = sum(max(0, int(s.get("estimated_cards") or 0)) for s in normalized_specs)
    db_key = _db_state_key(eff_db_path)

    pending_specs: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for s in normalized_specs:
        bn = str(s["batch_name"])
        if bn and bn not in pending_specs:
            pending_specs[bn] = {
                "batch_name": bn,
                "batting_order": int(s["batting_order"]),
                "estimated_cards": max(0, int(s.get("estimated_cards") or 0)),
            }

    init_msg = (
        f"[Stage 0/{total_batches}] Starting queue staging session {staging_job_id} "
        f"({total_batches} batch(es), ~{estimated_cards} estimated card(s))..."
    )
    done_evt = threading.Event()
    sess: dict[str, Any] = {
        "staging_job_id": staging_job_id,
        "db_key": db_key,
        "db_path": eff_db_path,
        "log_path": log_path,
        "start_perf": time.perf_counter(),
        "done_event": done_evt,
        "inline_task_id": "",
        "bg_run_id": "",
        "log_lines": [f"[{now_dt.strftime('%H:%M:%S')}] {init_msg}"],
        "pending_specs": pending_specs,
        "progress": {
            "is_staging": True,
            "staging_job_id": staging_job_id,
            "status": "staging",
            "current_batch_idx": 0,
            "total_batches": total_batches,
            "current_batch_name": normalized_specs[0]["batch_name"] if normalized_specs else "",
            "current_pair_idx": 0,
            "current_batch_pairs": 0,
            "staged_batches": 0,
            "staged_cards": 0,
            "total_estimated_cards": estimated_cards,
            "multifeeds_quarantined": 0,
            "elapsed_ms": 0,
            "log_file": str(log_path),
            "last_message": init_msg,
        },
    }

    ts_ms = _format_timestamp_ms(now_dt)
    _append_text_with_retry(log_path, f"[{ts_ms}] {init_msg}\n", fsync_file=False)
    log_master_event(
        "SCAN_STAGING",
        init_msg,
        level="INFO",
        extra={
            "staging_job_id": staging_job_id,
            "total_batches": total_batches,
            "estimated_cards": estimated_cards,
            "log_file": str(log_path),
        },
    )

    if register_task_monitor:
        task_title = f"Queue Staging & Pre-SKU Preflight ({total_batches} Batches • {estimated_cards} Cards)"
        hub_mod = sys.modules.get("launch_tabulas_hub")
        if hub_mod is not None:
            begin_fn = getattr(hub_mod, "_begin_inline_task", None)
            upd_fn = getattr(hub_mod, "_update_inline_task", None)
            if callable(begin_fn):
                try:
                    tid = begin_fn("scan_staging", task_title, icon="📦", detail=init_msg)
                    sess["inline_task_id"] = str(tid or "")
                    if callable(upd_fn) and sess["inline_task_id"]:
                        upd_fn(
                            sess["inline_task_id"],
                            staging_job_id=staging_job_id,
                            current=0,
                            total=max(1, total_batches),
                            percent=0,
                            log_file=str(log_path),
                            logs=list(sess["log_lines"]),
                        )
                except Exception:
                    pass
        try:
            from Core.maintenance_scheduler import register_background_task, update_background_task

            bg_id = register_background_task(
                task_id=staging_job_id,
                job_type="scan_staging",
                title=task_title,
                icon="📦",
                trigger="manual",
                detail=init_msg,
            )
            sess["bg_run_id"] = str(bg_id or "")
            if sess["bg_run_id"]:
                update_background_task(
                    sess["bg_run_id"],
                    staging_job_id=staging_job_id,
                    inline_task_id=sess["inline_task_id"],
                    current=0,
                    total=max(1, total_batches),
                    percent=0,
                    log_file=str(log_path),
                )
        except Exception:
            pass

    with _STAGING_LOCK:
        _ACTIVE_SESSIONS_BY_DB[db_key][staging_job_id] = sess
        _STAGING_EVENTS_BY_JOB[staging_job_id] = done_evt

    _bump_hub_revisions("lanes")
    return sess


def _emit_staging_session_log(
    sess: Optional[dict[str, Any]],
    message: str,
    *,
    level: str = "INFO",
    progress_updates: Optional[dict[str, Any]] = None,
    extra: Optional[dict[str, Any]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    bump_lanes: bool = False,
    bump_batches: bool = False,
) -> None:
    msg = str(message or "").strip()
    if log_fn is not None and msg:
        try:
            log_fn(msg)
        except Exception:
            pass
    if sess is None:
        return

    from Core.master_logger import _append_text_with_retry, _format_timestamp_ms, log_master_event

    now_dt = datetime.now()
    if msg:
        ts_ms = _format_timestamp_ms(now_dt)
        _append_text_with_retry(sess["log_path"], f"[{ts_ms}] {msg}\n", fsync_file=False)
        merged_extra = {"staging_job_id": sess["staging_job_id"]}
        if isinstance(extra, dict):
            merged_extra.update(extra)
        log_master_event("SCAN_STAGING", msg, level=level, extra=merged_extra)

    with _STAGING_LOCK:
        prog = sess["progress"]
        if isinstance(progress_updates, dict):
            prog.update(progress_updates)
        if msg:
            prog["last_message"] = msg
            fmt_short = f"[{now_dt.strftime('%H:%M:%S')}] {msg}"
            sess["log_lines"].append(fmt_short)
            if len(sess["log_lines"]) > 200:
                del sess["log_lines"][: len(sess["log_lines"]) - 200]
        prog["elapsed_ms"] = max(0, int(round((time.perf_counter() - float(sess["start_perf"])) * 1000.0)))
        cur_b = int(prog.get("staged_batches") or 0)
        tot_b = max(1, int(prog.get("total_batches") or 1))
        cur_pair = int(prog.get("current_pair_idx") or 0)
        tot_pair = int(prog.get("current_batch_pairs") or 0)
        frac = float(cur_b) + (float(cur_pair) / float(tot_pair) if tot_pair > 0 and cur_pair < tot_pair else 0.0)
        pct = max(0, min(99, int(round((frac / float(tot_b)) * 100.0))))
        detail_s = (msg or str(prog.get("last_message") or ""))[:200]
        logs_copy = list(sess["log_lines"])
        inline_tid = str(sess.get("inline_task_id") or "")
        bg_rid = str(sess.get("bg_run_id") or "")

    if inline_tid:
        hub_mod = sys.modules.get("launch_tabulas_hub")
        upd_fn = getattr(hub_mod, "_update_inline_task", None) if hub_mod is not None else None
        if callable(upd_fn):
            try:
                upd_fn(
                    inline_tid,
                    current=cur_b,
                    total=tot_b,
                    percent=pct,
                    detail=detail_s,
                    logs=logs_copy,
                )
            except Exception:
                pass

    if bg_rid:
        try:
            from Core.maintenance_scheduler import update_background_task

            update_background_task(
                bg_rid,
                current=cur_b,
                total=tot_b,
                percent=pct,
                detail=detail_s,
                log_line=msg if msg else None,
            )
        except Exception:
            pass

    if bump_lanes and bump_batches:
        _bump_hub_revisions("lanes", "batches")
    elif bump_lanes:
        _bump_hub_revisions("lanes")
    elif bump_batches:
        _bump_hub_revisions("batches")


def _finalize_staging_session_context(
    sess: dict[str, Any],
    *,
    result: Optional[dict[str, Any]] = None,
    error_exc: Optional[BaseException] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> None:
    from Core.master_logger import _append_text_with_retry, _format_timestamp_ms, log_master_event

    staging_job_id = str(sess["staging_job_id"])
    db_key = str(sess["db_key"])
    elapsed_ms = max(0, int(round((time.perf_counter() - float(sess["start_perf"])) * 1000.0)))
    now_dt = datetime.now()
    ts_ms = _format_timestamp_ms(now_dt)

    if error_exc is None:
        res_d = result or {}
        n_b = len(res_d.get("staged_batches") or [])
        n_c = int(res_d.get("total_cards_enqueued") or 0)
        n_q = int(res_d.get("pre_quarantined_multifeeds") or 0)
        sku_rng = res_d.get("sku_range") or []
        sku_txt = f"{sku_rng[0]}..{sku_rng[1]}" if len(sku_rng) == 2 and sku_rng[0] else "none"
        final_msg = (
            f"[Staging Complete] {staging_job_id}: {n_b} batch(es), {n_c} card(s) staged, "
            f"{n_q} multifeed(s) quarantined, SKUs {sku_txt} in {elapsed_ms}ms."
        )
        lvl = "INFO"
        fin_status = "completed"
        bg_status = "COMPLETED"
        err_str = ""
    else:
        err_str = str(error_exc)
        final_msg = f"[Staging Error] {staging_job_id} failed after {elapsed_ms}ms: {err_str}"
        lvl = "ERROR"
        fin_status = "failed"
        bg_status = "FAILED"

    _append_text_with_retry(sess["log_path"], f"[{ts_ms}] {final_msg}\n", fsync_file=False)
    log_master_event(
        "SCAN_STAGING",
        final_msg,
        level=lvl,
        extra={
            "staging_job_id": staging_job_id,
            "status": fin_status,
            "elapsed_ms": elapsed_ms,
        },
    )
    if log_fn is not None:
        try:
            log_fn(final_msg)
        except Exception:
            pass

    inline_tid = str(sess.get("inline_task_id") or "")
    bg_rid = str(sess.get("bg_run_id") or "")

    with _STAGING_LOCK:
        prog = sess["progress"]
        prog["is_staging"] = False
        prog["status"] = fin_status
        prog["current_pair_idx"] = int(prog.get("current_batch_pairs") or 0)
        prog["elapsed_ms"] = elapsed_ms
        prog["last_message"] = final_msg
        prog["error"] = err_str
        sess["pending_specs"].clear()
        final_prog_snap = dict(prog)
        active_map = _ACTIVE_SESSIONS_BY_DB.get(db_key)
        if active_map is not None:
            active_map.pop(staging_job_id, None)
            if not active_map:
                _ACTIVE_SESSIONS_BY_DB.pop(db_key, None)
        _LAST_COMPLETED_STAGING_BY_DB[db_key] = final_prog_snap
        if isinstance(result, dict):
            _STAGING_RESULTS_BY_JOB[staging_job_id] = dict(result)
            if len(_STAGING_RESULTS_BY_JOB) > 64:
                oldest_k = next(iter(_STAGING_RESULTS_BY_JOB.keys()))
                _STAGING_RESULTS_BY_JOB.pop(oldest_k, None)

    if inline_tid:
        hub_mod = sys.modules.get("launch_tabulas_hub")
        end_fn = getattr(hub_mod, "_end_inline_task", None) if hub_mod is not None else None
        if callable(end_fn):
            try:
                end_fn(inline_tid)
            except Exception:
                pass

    if bg_rid:
        try:
            from Core.maintenance_scheduler import finish_background_task

            finish_background_task(
                bg_rid,
                status=bg_status,
                detail=final_msg[:200],
                error_msg=err_str[:200] if err_str else "",
            )
        except Exception:
            pass

    _bump_hub_revisions("lanes", "batches")
    sess["done_event"].set()


def start_async_staging_session(
    scoped_batches: list[dict],
    *,
    db_path: Optional[Path] = None,
    auto_spawn_workers: bool = True,
    max_workers: Optional[int] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Non-blocking Phase A entrypoint for `POST /api/scan-staging/start`:
      - Immediately opens `<DAILY_LOGS_ROOT>/<YYYYMMDD>/<YYYYMMDD>_<HHMMSS>_scan_staging.log`
        and registers a live Task Monitor task (`Queue Staging & Pre-SKU Preflight`).
      - Starts streaming per-batch staging + immediate Batch #1 worker kickoff on a
        background daemon coordinator thread and returns in `<150ms`.
    """
    from Core.batch_processor import pair_scan_folder_inputs

    eff_db_path = resolve_queue_db_path(db_path)
    clear_all_scan_queue_pause_states(eff_db_path)

    normalized_specs: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    scan_roots = _resolve_live_scan_roots()
    for idx, raw_s in enumerate(scoped_batches or [], 1):
        if not isinstance(raw_s, dict):
            continue
        spec = _normalize_incoming_batch_spec(raw_s, default_order=idx)
        bn = spec["batch_name"]
        if not bn or bn in seen_names:
            continue
        seen_names.add(bn)
        if int(spec.get("estimated_cards") or 0) <= 0:
            cand_p: Optional[Path] = Path(spec["folder_path"]) if spec["folder_path"] else None
            if cand_p is None or not cand_p.is_dir():
                cand_p = next((r / bn for r in scan_roots if (r / bn).is_dir()), None)
            if cand_p is not None and cand_p.is_dir():
                try:
                    u_est, _ = pair_scan_folder_inputs(cand_p)
                    spec["estimated_cards"] = len(u_est)
                except Exception:
                    spec["estimated_cards"] = 0
        normalized_specs.append(spec)

    normalized_specs.sort(key=lambda s: (int(s["batting_order"]), s["batch_name"].lower()))

    sess = _create_staging_session_context(
        normalized_specs,
        eff_db_path=eff_db_path,
        register_task_monitor=True,
    )
    staging_job_id = str(sess["staging_job_id"])
    total_batches = len(normalized_specs)
    estimated_cards = int(sess["progress"]["total_estimated_cards"])
    log_file_str = str(sess["log_path"])

    def _bg_coordinator() -> None:
        res_out: Optional[dict[str, Any]] = None
        err_out: Optional[BaseException] = None
        try:
            res_out = enqueue_scoped_batches(
                normalized_specs,
                db_path=eff_db_path,
                auto_spawn_workers=auto_spawn_workers,
                max_workers=max_workers,
                log_cb=log_cb,
                _staging_session=sess,
            )
        except BaseException as exc:
            err_out = exc
        finally:
            _finalize_staging_session_context(
                sess,
                result=res_out,
                error_exc=err_out,
                log_fn=log_cb,
            )

    coord_thread = threading.Thread(
        target=_bg_coordinator,
        name=f"scan-staging-{staging_job_id}",
        daemon=True,
    )
    coord_thread.start()

    return {
        "ok": True,
        "status": "staging",
        "staging_job_id": staging_job_id,
        "total_batches": total_batches,
        "estimated_cards": estimated_cards,
        "enqueued_batches": total_batches,
        "enqueued_cards": estimated_cards,
        "log_file": log_file_str,
    }


def enqueue_scoped_batches(
    scoped_batches: list[dict],
    *,
    db_path: Optional[Path] = None,
    auto_spawn_workers: bool = True,
    max_workers: Optional[int] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    _staging_session: Optional[dict[str, Any]] = None,
) -> dict:
    """
    Phase A — Streams ordered `scoped_batches` (`1..N`) sequentially into SQLite WAL under an interprocess lock:
      1. Deduplicates batches already `'staged'` or `'running'` with active `'pending'`/`'claimed'` items.
      2. Resolves incoming folders, optionally splits multi-card flatbed PDFs, and pairs in stack order.
      3. Runs `<3ms` pre-SKU `detect_multifeed_pair` UP FRONT (emitting intermediate progress every 50 pairs)
         and quarantines multifeeds to `<BATCHES_DIR>/_Quarantine_Multifeeds/<batch_name>/` BEFORE reserving SKUs.
      4. Reserves ONLY that batch's `len(valid_units)` contiguous SKUs, immediately commits `scan_batches` +
         `scan_card_items` into SQLite WAL (`BEGIN IMMEDIATE ... COMMIT`), and stamps `.batch_processing.lock`.
      5. Immediately spawns queue workers (`cli.ensure_global_scan_queue_workers`) right after Batch #1 commits
         so `slot_1..slot_3` start processing within `<1s` while Batches `#2..#N` continue staging contiguously!
    """
    from Core.batch_processor import (
        _build_holder_counts_and_badges,
        detect_folder_prefix_holder_mismatch,
        discover_incoming_scan_batches,
        pair_scan_folder_inputs,
    )

    ensure_directories()
    eff_db_path = init_queue_db(db_path)
    clear_all_scan_queue_pause_states(eff_db_path)
    eff_batches_dir = _resolve_live_batches_dir()
    eff_batches_dir.mkdir(parents=True, exist_ok=True)
    staging_lock_path = eff_db_path.with_suffix(".staging.lock")
    log_fn = log_cb or (lambda _m: None)

    normalized_specs: list[dict[str, Any]] = []
    for idx, raw_s in enumerate(scoped_batches or [], 1):
        if not isinstance(raw_s, dict):
            continue
        spec = _normalize_incoming_batch_spec(raw_s, default_order=idx)
        if spec["batch_name"]:
            normalized_specs.append(spec)

    normalized_specs.sort(key=lambda s: (int(s["batting_order"]), s["batch_name"].lower()))

    owns_session = _staging_session is None
    sess = (
        _create_staging_session_context(
            normalized_specs,
            eff_db_path=eff_db_path,
            register_task_monitor=False,
        )
        if owns_session
        else _staging_session
    )
    assert sess is not None

    def _mark_batch_no_longer_pending(b_nm: str) -> None:
        with _STAGING_LOCK:
            sess["pending_specs"].pop(b_nm, None)

    total_batches_n = len(normalized_specs)
    workers_started = 0
    active_workers_cnt = 0
    max_worker_cap_seen = 0
    worker_lanes: list[str] = []
    worker_pids: list[int] = []

    def _maybe_spawn_workers(*, force_check: bool = False) -> None:
        nonlocal workers_started, active_workers_cnt, max_worker_cap_seen
        if not auto_spawn_workers:
            return
        if not force_check and max_worker_cap_seen > 0 and active_workers_cnt >= max_worker_cap_seen:
            return
        try:
            import cli as _cli_mod

            ensure_fn = getattr(_cli_mod, "ensure_global_scan_queue_workers", None)
            if callable(ensure_fn):
                spawn_res = ensure_fn(
                    max_workers=max_workers,
                    db_path=eff_db_path,
                )
                started_now = int(spawn_res.get("workers_started") or 0)
                workers_started += started_now
                active_workers_cnt = int(spawn_res.get("active_workers") or active_workers_cnt)
                max_worker_cap_seen = max(max_worker_cap_seen, int(spawn_res.get("max_scan_workers") or 0))
                for ln in (spawn_res.get("lanes") or []):
                    ln_s = str(ln or "").strip()
                    if ln_s and ln_s not in worker_lanes:
                        worker_lanes.append(ln_s)
                for pv in (spawn_res.get("pids") or []):
                    pv_i = int(pv or 0)
                    if pv_i > 0 and pv_i not in worker_pids:
                        worker_pids.append(pv_i)
                if started_now > 0:
                    _bump_hub_revisions("lanes")
        except Exception as spawn_exc:
            log_fn(f"⚠️ [Queue Worker Spawn] Could not auto-spawn background workers: {spawn_exc}")

    res_payload: Optional[dict[str, Any]] = None
    caught_exc: Optional[BaseException] = None
    preflight_pool: Optional[ThreadPoolExecutor] = None
    prev_cv2_threads: Optional[int] = None

    def _get_preflight_pool() -> ThreadPoolExecutor:
        nonlocal preflight_pool, prev_cv2_threads
        if preflight_pool is None:
            try:
                import cv2 as _cv2_p

                prev_cv2_threads = int(_cv2_p.getNumThreads())
                if prev_cv2_threads > 1:
                    _cv2_p.setNumThreads(1)
            except Exception:
                prev_cv2_threads = None
            pool_workers = min(8, max(2, int(os.cpu_count() or 4)))
            preflight_pool = ThreadPoolExecutor(max_workers=pool_workers, thread_name_prefix="mf-preflight")
        return preflight_pool

    try:
        with interprocess_file_lock(staging_lock_path, timeout=120.0):
            requested_sanitized = {
                sanitize_filename_part(s["batch_name"])
                for s in normalized_specs
                if s.get("batch_name")
            }
            conn = _open_queue_db(eff_db_path, ensure_schema=True)
            try:
                existing_batch_rows = {
                    str(r["batch_name"]): dict(r)
                    for r in conn.execute("SELECT * FROM scan_batches").fetchall()
                }
                active_counts_by_batch: dict[str, int] = {}
                max_scan_idx_by_batch: dict[str, int] = {}
                existing_keys_by_batch: dict[str, set[str]] = defaultdict(set)
                for ir in conn.execute(
                    "SELECT batch_name, scan_index, source_key, status FROM scan_card_items"
                ).fetchall():
                    bn_i = str(ir["batch_name"])
                    st_i = str(ir["status"] or "")
                    sidx_i = int(ir["scan_index"] or 0)
                    if bn_i not in max_scan_idx_by_batch or sidx_i > max_scan_idx_by_batch[bn_i]:
                        max_scan_idx_by_batch[bn_i] = sidx_i
                    if st_i in ("pending", "claimed", "stacked_member"):
                        active_counts_by_batch[bn_i] = active_counts_by_batch.get(bn_i, 0) + 1
                    sk_i = str(ir["source_key"] or "").strip().lower()
                    if sk_i:
                        existing_keys_by_batch[bn_i].add(sk_i)

                # Purge stale non-active SQLite rows (`COMPLETED`/`CANCELLED`/`FAILED` or cleared
                # `READY_FOR_REVIEW` batches whose `Batch_Inventory_Manifest.csv` no longer exists)
                # for any batch being re-staged so `existing_keys_by_batch` NEVER silently skips it!
                stale_db_names: list[str] = []
                for bn_db, b_row_db in list(existing_batch_rows.items()):
                    bn_san = sanitize_filename_part(bn_db)
                    out_dir_db = Path(str(b_row_db.get("out_dir") or "")) if b_row_db.get("out_dir") else (eff_batches_dir / bn_san)
                    if bn_san not in requested_sanitized and out_dir_db.name not in requested_sanitized:
                        continue
                    st_db = str(b_row_db.get("status") or "").strip().upper()
                    if active_counts_by_batch.get(bn_db, 0) > 0 or st_db in ("STAGING", "STAGED", "RUNNING"):
                        continue
                    man_alive = (
                        out_dir_db.is_dir()
                        and (out_dir_db / "Batch_Inventory_Manifest.csv").is_file()
                        and not (out_dir_db / "_COMMITTED.lock").is_file()
                    )
                    if st_db in ("COMPLETED", "CANCELLED", "CANCELED", "ABORTED", "FAILED", "ERROR") or not man_alive:
                        stale_db_names.append(bn_db)

                if stale_db_names:
                    _begin_immediate_with_retry(conn)
                    try:
                        for bn_del in stale_db_names:
                            for alias_bn in _build_batch_name_aliases(bn_del):
                                try:
                                    conn.execute("DELETE FROM stage2_polish_queue WHERE batch_name = ?", (alias_bn,))
                                except sqlite3.OperationalError:
                                    pass
                            conn.execute("DELETE FROM scan_card_items WHERE batch_name = ?", (bn_del,))
                            conn.execute("DELETE FROM scan_batches WHERE batch_name = ?", (bn_del,))
                        conn.execute("COMMIT;")
                        for bn_del in stale_db_names:
                            existing_batch_rows.pop(bn_del, None)
                            existing_keys_by_batch.pop(bn_del, None)
                            max_scan_idx_by_batch.pop(bn_del, None)
                            active_counts_by_batch.pop(bn_del, None)
                    except Exception:
                        try:
                            conn.execute("ROLLBACK;")
                        except Exception:
                            pass

                was_running_before = any(cnt > 0 for cnt in active_counts_by_batch.values())
                max_active_batting_order = max(
                    (
                        int(b_row.get("batting_order") or 0)
                        for bn_k, b_row in existing_batch_rows.items()
                        if active_counts_by_batch.get(bn_k, 0) > 0
                        or str(b_row.get("status") or "") in ("staged", "running")
                    ),
                    default=0,
                )
            finally:
                conn.close()

            discovered_by_name: Optional[dict[str, Path]] = None
            discovered_by_sanitized: Optional[dict[str, Path]] = None

            def _resolve_folder_for_batch(b_name: str, explicit_fp: str) -> Optional[Path]:
                nonlocal discovered_by_name, discovered_by_sanitized
                if explicit_fp:
                    p = Path(explicit_fp)
                    if p.exists() and p.is_dir():
                        return p
                if discovered_by_name is None:
                    disc = discover_incoming_scan_batches(scan_roots=_resolve_live_scan_roots())
                    discovered_by_name = {d.batch_name: d.folder_path for d in disc}
                    discovered_by_sanitized = {sanitize_filename_part(d.batch_name): d.folder_path for d in disc}
                if b_name in discovered_by_name:
                    return discovered_by_name[b_name]
                b_san = sanitize_filename_part(b_name)
                if discovered_by_sanitized and b_san in discovered_by_sanitized:
                    return discovered_by_sanitized[b_san]
                for root_cand in _resolve_live_scan_roots():
                    cand_sub = root_cand / b_name
                    if cand_sub.exists() and cand_sub.is_dir():
                        return cand_sub
                    if root_cand.is_dir():
                        for sub_d in root_cand.iterdir():
                            if sub_d.is_dir() and sanitize_filename_part(sub_d.name) == b_san:
                                return sub_d
                return None

            seen_in_call: set[str] = set()
            skipped_batches: list[dict[str, Any]] = []
            staged_summaries: list[dict[str, Any]] = []
            total_pre_quarantined = 0
            total_new_cards = 0
            global_first_sku = ""
            global_last_sku = ""
            launched_first_batch_workers = False

            order_shift = 0
            if was_running_before and normalized_specs:
                min_incoming_order = min(int(s["batting_order"]) for s in normalized_specs)
                if min_incoming_order <= max_active_batting_order:
                    order_shift = max_active_batting_order - min_incoming_order + 1

            for stage_idx, spec in enumerate(normalized_specs, start=1):
                batch_t0 = time.perf_counter()
                b_name = spec["batch_name"]
                with _STAGING_LOCK:
                    sess["progress"].update(
                        {
                            "current_batch_idx": stage_idx,
                            "total_batches": total_batches_n,
                            "current_batch_name": b_name,
                            "current_pair_idx": 0,
                            "current_batch_pairs": max(0, int(spec.get("estimated_cards") or 0)),
                        }
                    )

                if b_name in seen_in_call:
                    _mark_batch_no_longer_pending(b_name)
                    skipped_batches.append({"batch_name": b_name, "reason": "duplicate_in_request"})
                    continue
                seen_in_call.add(b_name)

                existing_b = existing_batch_rows.get(b_name)
                if (
                    existing_b is not None
                    and str(existing_b.get("status") or "") in ("staged", "running")
                    and active_counts_by_batch.get(b_name, 0) > 0
                ):
                    _mark_batch_no_longer_pending(b_name)
                    skipped_batches.append({"batch_name": b_name, "reason": "already_active_in_queue"})
                    _emit_staging_session_log(
                        sess,
                        f"⏭️ [Stage {stage_idx}/{total_batches_n}] Skipping '{b_name}' — already active in global scan queue.",
                        log_fn=log_fn,
                    )
                    continue

                src_folder = _resolve_folder_for_batch(b_name, spec["folder_path"])
                if src_folder is None or not src_folder.exists() or not src_folder.is_dir():
                    _mark_batch_no_longer_pending(b_name)
                    skipped_batches.append({"batch_name": b_name, "reason": "incoming_folder_not_found"})
                    _emit_staging_session_log(
                        sess,
                        f"⚠️ [Stage {stage_idx}/{total_batches_n}] Incoming folder not found for '{b_name}' — skipping.",
                        level="WARN",
                        log_fn=log_fn,
                    )
                    continue

                out_dir = eff_batches_dir / sanitize_filename_part(b_name)
                out_dir.mkdir(parents=True, exist_ok=True)

                units, orphans = pair_scan_folder_inputs(src_folder, log_cb=log_fn)
                pdfs_present = [u.front_path for u in units if u.unit_type == "pdf"]
                if spec["auto_split_flatbed"] and pdfs_present:
                    try:
                        import Core.vision_grader as _vg

                        _, split_created = _vg.expand_flatbed_pdfs_in_batch_folder(
                            src_folder,
                            pdf_files=pdfs_present,
                            flip_mode=spec["flatbed_flip_mode"],
                            log_cb=log_fn,
                        )
                        if split_created > 0:
                            log_fn(
                                f"  ✂️ [{b_name}] Auto-split flatbed PDFs into {split_created} individual 2-page card PDF(s)."
                            )
                            units, orphans = pair_scan_folder_inputs(src_folder, log_cb=log_fn)
                    except Exception as split_exc:
                        log_fn(f"  ⚠️ [{b_name}] Flatbed auto-split fallback note: {split_exc}")

                all_units_snapshot = list(units)
                holder_counts, holder_badges = _build_holder_counts_and_badges(all_units_snapshot)
                holder_mismatch_warning = (
                    detect_folder_prefix_holder_mismatch(src_folder.name, all_units_snapshot)
                    or detect_folder_prefix_holder_mismatch(b_name, all_units_snapshot)
                    or ""
                )

                already_done_keys = _load_already_processed_source_keys(out_dir) | existing_keys_by_batch.get(
                    b_name, set()
                )
                unprocessed_units = [
                    u
                    for u in units
                    if u.source_key.lower() not in already_done_keys
                    and u.front_path.name.lower() not in already_done_keys
                ]

                p_count = len(unprocessed_units)
                with _STAGING_LOCK:
                    sess["progress"]["current_batch_pairs"] = p_count
                    sess["progress"]["current_pair_idx"] = 0

                if not unprocessed_units:
                    _mark_batch_no_longer_pending(b_name)
                    skipped_batches.append({"batch_name": b_name, "reason": "no_unprocessed_card_units"})
                    _emit_staging_session_log(
                        sess,
                        f"⏭️ [Stage {stage_idx}/{total_batches_n}] {b_name}: 0 unprocessed pairs — skipped.",
                        log_fn=log_fn,
                    )
                    continue

                valid_units: list[Any] = []
                batch_quarantined_events: list[dict[str, Any]] = []
                check_multifeeds = (
                    bool(spec["auto_delete_multifeeds"])
                    and not bool(spec["is_graded_batch"])
                    and spec["card_size"] != "graded"
                )

                def _eval_unit_multifeed(unit_item: Any) -> dict[str, Any]:
                    if not check_multifeeds or unit_item.unit_type == "pdf":
                        return {"is_multifeed": False}
                    try:
                        res_m = detect_multifeed_pair(
                            unit_item.front_path,
                            None if unit_item.single_sided else unit_item.back_path,
                            batch_holder_hint=unit_item.holder_type,
                        )
                        return res_m if isinstance(res_m, dict) else {"is_multifeed": False}
                    except Exception:
                        return {"is_multifeed": False}

                chunk_step = 50
                for chunk_start in range(0, p_count, chunk_step):
                    chunk_units = unprocessed_units[chunk_start : chunk_start + chunk_step]
                    if check_multifeeds and len(chunk_units) >= 2:
                        chunk_mf_results = list(_get_preflight_pool().map(_eval_unit_multifeed, chunk_units))
                    else:
                        chunk_mf_results = [_eval_unit_multifeed(u_it) for u_it in chunk_units]

                    for rel_idx, (u, mf_res) in enumerate(zip(chunk_units, chunk_mf_results), start=1):
                        pair_idx = chunk_start + rel_idx
                        if bool(mf_res.get("is_multifeed")):
                            raw_paths = [u.front_path] + (
                                [u.back_path] if u.back_path is not None and u.back_path != u.front_path else []
                            )
                            sig_str = ", ".join(mf_res.get("signals") or [])
                            rsn_str = str(mf_res.get("reason") or sig_str or "multifeed_detected")
                            q_res = quarantine_or_delete_multifeed_files(
                                raw_paths,
                                b_name,
                                permanent_delete=bool(spec["permanent_delete_multifeeds"]),
                                quarantine_root=eff_batches_dir / "_Quarantine_Multifeeds",
                                reason=rsn_str,
                                signals=mf_res.get("signals") or [],
                                confidence=float(mf_res.get("confidence", 0.0) or 0.0),
                                source_key=str(u.source_key),
                            )
                            total_pre_quarantined += 1
                            f_names = [p.name for p in raw_paths if p is not None]
                            q_msg = (
                                f"🗑️ [MULTIFEED QUARANTINED] [{b_name}] {', '.join(f_names)} — "
                                f"{rsn_str} (signals=[{sig_str}], conf={float(mf_res.get('confidence', 0.0) or 0.0):.2f}; "
                                f"ZERO SKU consumed)"
                            )
                            _emit_staging_session_log(
                                sess,
                                q_msg,
                                level="WARN",
                                progress_updates={
                                    "current_pair_idx": pair_idx,
                                    "multifeeds_quarantined": total_pre_quarantined,
                                },
                                extra={
                                    "batch_name": b_name,
                                    "files": f_names,
                                    "signals": mf_res.get("signals", []),
                                },
                                log_fn=log_fn,
                            )
                            try:
                                from Core.master_logger import log_master_event

                                log_master_event(
                                    "MULTIFEED",
                                    q_msg,
                                    level="WARN",
                                    extra={
                                        "batch_name": b_name,
                                        "phase": "pre_sku_staging",
                                        "files": f_names,
                                        "signals": mf_res.get("signals", []),
                                        "reason": rsn_str,
                                        "quarantined_files": q_res.get("quarantined_files", []),
                                    },
                                )
                            except Exception:
                                pass
                            batch_quarantined_events.append(
                                {
                                    "source_key": u.source_key,
                                    "files": f_names,
                                    "signals": mf_res.get("signals", []),
                                    "confidence": mf_res.get("confidence", 0.0),
                                    "reason": rsn_str,
                                    "quarantined_files": q_res.get("quarantined_files", []),
                                    "permanent_delete": bool(spec["permanent_delete_multifeeds"]),
                                    "phase": "pre_sku",
                                }
                            )
                        else:
                            valid_units.append(u)

                        if pair_idx % 50 == 0 and pair_idx < p_count:
                            mid_msg = (
                                f"[Stage {stage_idx}/{total_batches_n}] {b_name}: "
                                f"{pair_idx}/{p_count} pairs preflighted..."
                            )
                            _emit_staging_session_log(
                                sess,
                                mid_msg,
                                progress_updates={
                                    "current_pair_idx": pair_idx,
                                    "current_batch_pairs": p_count,
                                    "multifeeds_quarantined": total_pre_quarantined,
                                },
                                log_fn=log_fn,
                                bump_lanes=True,
                            )

                eff_order = int(spec["batting_order"]) + order_shift
                start_scan_idx = (max_scan_idx_by_batch[b_name] + 1) if b_name in max_scan_idx_by_batch else 0
                batch_ms = max(0, int(round((time.perf_counter() - batch_t0) * 1000.0)))

                if not valid_units and batch_quarantined_events:
                    rep_now = {
                        "schema_version": 1,
                        "status": "READY_FOR_REVIEW",
                        "is_locked_by_scan_ingest": False,
                        "batch_name": b_name,
                        "queue_order": eff_order,
                        "source_folder": str(src_folder),
                        "output_folder": str(out_dir),
                        "generated_at": datetime.now().isoformat(timespec="seconds"),
                        "total_units": len(all_units_snapshot),
                        "processed_count": 0,
                        "pre_quarantined_count": len(batch_quarantined_events),
                        "multifeeds_deleted": len(batch_quarantined_events),
                        "multifeeds": batch_quarantined_events,
                        "holder_counts": holder_counts,
                        "holder_badges": holder_badges,
                        "holder_mismatch_warning": holder_mismatch_warning,
                        "orphan_count": len(orphans),
                        "orphans": [{"file": o.path.name, "path": str(o.path), "reason": o.reason} for o in orphans],
                        "errors": [],
                    }
                    _atomic_write_json(out_dir / "ingest_report.json", rep_now)
                    _atomic_write_json(out_dir / "batch_ingest_report.json", rep_now)
                    _mark_batch_no_longer_pending(b_name)
                    skipped_batches.append({"batch_name": b_name, "reason": "all_units_quarantined_as_multifeeds"})
                    _emit_staging_session_log(
                        sess,
                        (
                            f"[Stage {stage_idx}/{total_batches_n}] {b_name}: {p_count} pairs scanned, "
                            f"{len(batch_quarantined_events)} multifeeds, 0 valid cards (no SKUs reserved) in {batch_ms}ms"
                        ),
                        progress_updates={
                            "current_pair_idx": p_count,
                            "multifeeds_quarantined": total_pre_quarantined,
                        },
                        log_fn=log_fn,
                        bump_lanes=True,
                        bump_batches=True,
                    )
                    continue

                # Reserve ONLY this batch's contiguous SKUs (or reuse cancelled uncommitted block when exact count matches)
                prev_row = existing_b
                n_cards = len(valid_units)
                reuse_first_s = str(spec.get("reuse_first_sku") or "").strip()
                if reuse_first_s.isdigit() and int(reuse_first_s) > 0 and prev_row is None:
                    b_first_int = int(reuse_first_s)
                else:
                    b_first_int = _db.reserve_next_sku_int(n_cards)
                b_first_sku = f"{b_first_int:07d}"
                b_last_sku = f"{b_first_int + n_cards - 1:07d}"
                if not global_first_sku:
                    global_first_sku = b_first_sku
                global_last_sku = b_last_sku

                unit_counts = {
                    "png_pair": sum(1 for u in valid_units if u.unit_type == "png_pair"),
                    "jpg_pair": sum(1 for u in valid_units if u.unit_type == "jpg_pair"),
                    "pdf": sum(1 for u in valid_units if u.unit_type == "pdf"),
                }
                orphans_json_list = [
                    {"file": o.path.name, "path": str(o.path), "reason": o.reason} for o in orphans
                ]
                prev_row = existing_b
                allow_cs_bool = bool(spec.get("allow_cardsight", False))
                preserved_ov_list = list(spec.get("preserved_manual_overrides") or [])
                batch_cfg_obj = {
                    "preset_name": spec["preset_name"],
                    "locked_set": spec["locked_set"],
                    "locked_subset": spec["locked_subset"],
                    "fast_id_only": spec["fast_id_only"],
                    "card_size": spec["card_size"],
                    "default_raw_price": spec["default_raw_price"],
                    "apply_uniform_crop": spec["apply_uniform_crop"],
                    "parallel_heavy_mode": spec["parallel_heavy_mode"],
                    "auto_split_flatbed": spec["auto_split_flatbed"],
                    "flatbed_flip_mode": spec["flatbed_flip_mode"],
                    "allow_cardsight": allow_cs_bool,
                    "enable_cardsight_fallback": spec["enable_cardsight_fallback"],
                    "enable_copy_stacking": bool(spec.get("enable_copy_stacking", True)),
                    "is_graded_batch": spec["is_graded_batch"],
                    "enable_cert_lookup": spec["enable_cert_lookup"],
                    "auto_delete_multifeeds": spec["auto_delete_multifeeds"],
                    "permanent_delete_multifeeds": spec["permanent_delete_multifeeds"],
                    "holder_counts": holder_counts,
                    "holder_badges": holder_badges,
                    "holder_mismatch_warning": holder_mismatch_warning,
                    "unit_counts": unit_counts,
                    "orphans": orphans_json_list,
                    "preserved_manual_overrides": preserved_ov_list,
                    "pre_quarantined_events": (
                        list(
                            (
                                json.loads(prev_row["batch_config_json"] or "{}").get("pre_quarantined_events")
                                or []
                            )
                            if prev_row
                            else []
                        )
                        + batch_quarantined_events
                    ),
                }

                # Stage-0 Copy-Stacking & Stage-1 Priority Triage (exact physical scan_index / SKU order preserved!)
                from Core.copy_stacker import cluster_batch_copy_stacks, make_stack_id

                ocr_by_src = spec.get("ocr_signals_by_source") or {}
                lanes_by_src = spec.get("priority_lanes_by_source") or {}
                qflags_by_src = dict(spec.get("quality_flags_by_source") or {})
                if preserved_ov_list:
                    ov_orders = {
                        int(ov.get("scan_order") or 0)
                        for ov in preserved_ov_list
                        if isinstance(ov, dict) and int(ov.get("scan_order") or 0) > 0
                    }
                    ov_sources = {
                        str(ov.get("source_key") or "").strip().lower()
                        for ov in preserved_ov_list
                        if isinstance(ov, dict) and str(ov.get("source_key") or "").strip()
                    }
                    for u_idx, u_v in enumerate(valid_units):
                        u_sk = str(getattr(u_v, "source_key", "") or "").strip().lower()
                        if (u_idx + 1) in ov_orders or (u_sk and u_sk in ov_sources):
                            qflags_by_src[str(getattr(u_v, "source_key", "") or f"idx_{u_idx}")] = {
                                "keep_standalone": True,
                                "severe_glare": True,
                            }

                def _lookup_src_dict(d_map: dict, unit_obj: Any, sku_val: str) -> Any:
                    if not isinstance(d_map, dict) or not d_map:
                        return None
                    sk_s = str(getattr(unit_obj, "source_key", "") or "")
                    fn_s = Path(getattr(unit_obj, "front_path", "")).name if getattr(unit_obj, "front_path", None) else ""
                    for cand_k in (sk_s, fn_s, sku_val):
                        if cand_k and cand_k in d_map:
                            return d_map[cand_k]
                    return None

                updated_existing_stacks: dict[str, int] = {}
                done_existing_stack_ids: set[str] = set()
                if bool(spec.get("enable_copy_stacking", True)) and n_cards > 0:
                    existing_batch_leaders: list[dict[str, Any]] = []
                    if prev_row is not None:
                        try:
                            conn_ex = _open_queue_db(eff_db_path, ensure_schema=True)
                            try:
                                ex_rows = conn_ex.execute(
                                    """
                                    SELECT scan_index, preassigned_sku, stack_id, stack_count, status,
                                           unit_json, excluded_identities_json
                                    FROM scan_card_items
                                    WHERE batch_name = ? AND stack_role = 'leader'
                                      AND status NOT IN ('quarantined_multifeed', 'error', 'deleted_by_user')
                                    ORDER BY scan_index ASC, item_id ASC
                                    """,
                                    (b_name,),
                                ).fetchall()
                                for ex_r in ex_rows:
                                    ex_u = json.loads(ex_r["unit_json"] or "{}")
                                    if str(ex_r["status"] or "") == "done":
                                        done_existing_stack_ids.add(str(ex_r["stack_id"] or ""))
                                    existing_batch_leaders.append(
                                        {
                                            "scan_index": int(ex_r["scan_index"] or 0),
                                            "sku": str(ex_r["preassigned_sku"] or ""),
                                            "stack_id": str(ex_r["stack_id"] or ""),
                                            "stack_count": int(ex_r["stack_count"] or 1),
                                            "front_path": ex_u.get("front_path"),
                                            "back_path": None if ex_u.get("single_sided") else ex_u.get("back_path"),
                                            "excluded_identities": ex_r["excluded_identities_json"],
                                        }
                                    )
                            finally:
                                conn_ex.close()
                        except Exception:
                            existing_batch_leaders = []

                    stack_inputs = []
                    for local_idx, unit in enumerate(valid_units):
                        s_idx = start_scan_idx + local_idx
                        sku_s = f"{b_first_int + local_idx:07d}"
                        stack_inputs.append(
                            {
                                "scan_index": s_idx,
                                "sku": sku_s,
                                "front_path": unit.front_path,
                                "back_path": None if unit.single_sided else unit.back_path,
                                "ocr_signals": _lookup_src_dict(ocr_by_src, unit, sku_s),
                                "quality_flags": _lookup_src_dict(qflags_by_src, unit, sku_s),
                            }
                        )
                    stack_assignments = cluster_batch_copy_stacks(
                        stack_inputs,
                        batch_name=b_name,
                        existing_leaders=existing_batch_leaders or None,
                        out_updated_existing_stacks=updated_existing_stacks,
                    )
                else:
                    stack_assignments = [
                        {
                            "scan_index": start_scan_idx + local_idx,
                            "sku": f"{b_first_int + local_idx:07d}",
                            "stack_id": make_stack_id(b_name, f"{b_first_int + local_idx:07d}"),
                            "stack_role": "leader",
                            "stack_seq": 1,
                            "stack_count": 1,
                            "excluded_identities_json": "[]",
                            "ocr_tokens": {},
                        }
                        for local_idx in range(n_cards)
                    ]

                # Compute Stage-1 Priority Lane (1 | 2 | 3) for Stack Leaders and propagate to Stack Members
                leader_triage_by_stack: dict[str, tuple[int, float, str]] = {}
                scope_sets_list = [
                    str(sf.get("set") or "").strip()
                    for sf in (spec.get("scope_filters") or [])
                    if isinstance(sf, dict) and str(sf.get("set") or "").strip()
                ]
                if spec.get("locked_set") and str(spec["locked_set"]).strip() not in scope_sets_list:
                    scope_sets_list.append(str(spec["locked_set"]).strip())

                for local_idx, (unit, st_asgn) in enumerate(zip(valid_units, stack_assignments)):
                    if st_asgn["stack_role"] != "leader":
                        continue
                    sku_s = st_asgn["sku"]
                    explicit_lane = _lookup_src_dict(lanes_by_src, unit, sku_s)
                    raw_ocr_sig = _lookup_src_dict(ocr_by_src, unit, sku_s)
                    if explicit_lane in (1, 2, 3, "1", "2", "3"):
                        p_lane = int(explicit_lane)
                        t_score = 200.0 if p_lane == 1 else (150.0 if p_lane == 2 else 50.0)
                        t_json = json.dumps({"priority_lane": p_lane, "triage_score": t_score, "reason": "explicit_spec"})
                    elif isinstance(raw_ocr_sig, dict) and raw_ocr_sig:
                        t_info = score_stage1_triage_signals(
                            raw_ocr_sig,
                            set_scope=scope_sets_list or None,
                        )
                        p_lane = int(t_info.get("priority_lane") or 2)
                        t_score = float(t_info.get("triage_score") or 0.0)
                        t_json = json.dumps(t_info, ensure_ascii=False, default=str)
                    else:
                        p_lane = 2
                        t_score = 0.0
                        t_json = "{}"
                    leader_triage_by_stack[st_asgn["stack_id"]] = (p_lane, t_score, t_json)

                now_ts = time.time()
                conn_b = _open_queue_db(eff_db_path, ensure_schema=True)
                try:
                    _begin_immediate_with_retry(conn_b)
                    try:
                        if prev_row is not None:
                            prev_total = int(prev_row.get("total_cards") or 0)
                            prev_q = int(prev_row.get("pre_quarantined_count") or 0)
                            keep_first = str(prev_row.get("first_sku") or b_first_sku)
                            conn_b.execute(
                                """
                                UPDATE scan_batches
                                SET folder_path = ?,
                                    out_dir = ?,
                                    batting_order = ?,
                                    status = 'staged',
                                    scope_mode = ?,
                                    scope_filters_json = ?,
                                    batch_config_json = ?,
                                    total_cards = ?,
                                    pre_quarantined_count = ?,
                                    first_sku = ?,
                                    last_sku = ?,
                                    allow_cardsight = ?,
                                    updated_at = ?,
                                    completed_at = NULL
                                WHERE batch_name = ?
                                """,
                                (
                                    str(src_folder),
                                    str(out_dir),
                                    eff_order,
                                    spec["scope_mode"],
                                    json.dumps(spec["scope_filters"], ensure_ascii=False),
                                    json.dumps(batch_cfg_obj, ensure_ascii=False),
                                    prev_total + n_cards,
                                    prev_q + len(batch_quarantined_events),
                                    keep_first,
                                    b_last_sku,
                                    1 if allow_cs_bool else 0,
                                    now_ts,
                                    b_name,
                                ),
                            )
                        else:
                            conn_b.execute(
                                """
                                INSERT INTO scan_batches (
                                    batch_name, folder_path, out_dir, batting_order, status,
                                    scope_mode, scope_filters_json, batch_config_json,
                                    shared_learned_state_json, total_cards, pre_quarantined_count,
                                    first_sku, last_sku, allow_cardsight, cardsight_calls_used,
                                    cardsight_stacks_json, created_at, updated_at, completed_at
                                ) VALUES (?, ?, ?, ?, 'staged', ?, ?, ?, '{}', ?, ?, ?, ?, ?, 0, '[]', ?, ?, NULL)
                                """,
                                (
                                    b_name,
                                    str(src_folder),
                                    str(out_dir),
                                    eff_order,
                                    spec["scope_mode"],
                                    json.dumps(spec["scope_filters"], ensure_ascii=False),
                                    json.dumps(batch_cfg_obj, ensure_ascii=False),
                                    n_cards,
                                    len(batch_quarantined_events),
                                    b_first_sku,
                                    b_last_sku,
                                    1 if allow_cs_bool else 0,
                                    now_ts,
                                    now_ts,
                                ),
                            )

                        item_rows_to_insert = []
                        for local_idx, (unit, st_asgn) in enumerate(zip(valid_units, stack_assignments)):
                            s_idx = start_scan_idx + local_idx
                            sku_s = f"{b_first_int + local_idx:07d}"
                            sid = str(st_asgn["stack_id"])
                            srole = str(st_asgn["stack_role"])
                            sseq = int(st_asgn["stack_seq"])
                            scnt = int(st_asgn["stack_count"])
                            p_lane, t_score, t_json = leader_triage_by_stack.get(sid, (2, 0.0, "{}"))
                            joined_done_leader = bool(st_asgn.get("joined_existing_stack")) and (sid in done_existing_stack_ids)
                            init_status = "pending" if (srole == "leader" or joined_done_leader) else "stacked_member"
                            item_rows_to_insert.append(
                                (
                                    b_name,
                                    eff_order,
                                    s_idx,
                                    sku_s,
                                    str(unit.source_key),
                                    json.dumps(serialize_scan_card_unit(unit), ensure_ascii=False),
                                    init_status,
                                    p_lane,
                                    t_score,
                                    t_json,
                                    sid,
                                    srole,
                                    sseq,
                                    scnt,
                                    str(st_asgn.get("excluded_identities_json") or "[]"),
                                    1 if allow_cs_bool else 0,
                                )
                            )

                        if updated_existing_stacks:
                            for upd_sid, upd_cnt in updated_existing_stacks.items():
                                conn_b.execute(
                                    "UPDATE scan_card_items SET stack_count = ? WHERE batch_name = ? AND stack_id = ?",
                                    (int(upd_cnt), b_name, str(upd_sid)),
                                )

                        conn_b.executemany(
                            """
                            INSERT INTO scan_card_items (
                                batch_name, batting_order, scan_index, preassigned_sku,
                                source_key, unit_json, status, priority_lane, triage_score,
                                triage_json, stack_id, stack_role, stack_seq, stack_count,
                                excluded_identities_json, allow_cardsight, attempt_count
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                            """,
                            item_rows_to_insert,
                        )
                        _stamp_queue_batch_lockfile(b_name, out_dir)
                        conn_b.execute("COMMIT;")
                    except Exception:
                        try:
                            conn_b.execute("ROLLBACK;")
                        except Exception:
                            pass
                        raise
                finally:
                    conn_b.close()

                _mark_batch_no_longer_pending(b_name)
                total_new_cards += n_cards
                staged_summaries.append(
                    {
                        "batch_name": b_name,
                        "batting_order": eff_order,
                        "scope_mode": spec["scope_mode"],
                        "cards_enqueued": n_cards,
                        "pre_quarantined_count": len(batch_quarantined_events),
                        "first_sku": b_first_sku,
                        "last_sku": b_last_sku,
                        "out_dir": str(out_dir),
                        "folder_path": str(src_folder),
                    }
                )

                batch_ms = max(0, int(round((time.perf_counter() - batch_t0) * 1000.0)))
                stage_msg = (
                    f"[Stage {stage_idx}/{total_batches_n}] {b_name}: {p_count} pairs scanned, "
                    f"{len(batch_quarantined_events)} multifeeds, SKUs {b_first_sku}..{b_last_sku} reserved in {batch_ms}ms"
                )
                _emit_staging_session_log(
                    sess,
                    stage_msg,
                    progress_updates={
                        "current_batch_idx": stage_idx,
                        "current_batch_name": b_name,
                        "current_pair_idx": p_count,
                        "current_batch_pairs": p_count,
                        "staged_batches": len(staged_summaries),
                        "staged_cards": total_new_cards,
                        "multifeeds_quarantined": total_pre_quarantined,
                    },
                    extra={
                        "batch_name": b_name,
                        "stage_idx": stage_idx,
                        "total_batches": total_batches_n,
                        "pairs_scanned": p_count,
                        "multifeeds": len(batch_quarantined_events),
                        "first_sku": b_first_sku,
                        "last_sku": b_last_sku,
                        "elapsed_ms": batch_ms,
                    },
                    log_fn=log_fn,
                    bump_lanes=True,
                    bump_batches=True,
                )

                # Immediate Worker Launch After Batch #1 (and scale-up as pending cards grow)
                if not launched_first_batch_workers:
                    launched_first_batch_workers = True
                    _maybe_spawn_workers(force_check=True)
                else:
                    _maybe_spawn_workers(force_check=False)

        # Final scale-up check once all N batches are committed
        if total_new_cards > 0:
            _maybe_spawn_workers(force_check=True)

        final_summary = get_active_queue_summary(db_path=eff_db_path)
        if active_workers_cnt <= 0:
            active_workers_cnt = int(final_summary.get("active_workers") or 0)

        res_payload = {
            "ok": True,
            "success": True,
            "staging_job_id": str(sess["staging_job_id"]),
            "log_file": str(sess["log_path"]),
            "appended_to_running": bool(was_running_before and total_new_cards > 0),
            "staged_batches": staged_summaries,
            "skipped_batches": skipped_batches,
            "total_cards_enqueued": int(total_new_cards),
            "pre_quarantined_multifeeds": int(total_pre_quarantined),
            "sku_range": [global_first_sku, global_last_sku] if total_new_cards > 0 else [],
            "workers_started": int(workers_started),
            "active_workers": int(active_workers_cnt),
            "worker_lanes": worker_lanes,
            "pids": worker_pids,
            "active_queue_summary": final_summary,
        }
        return res_payload
    except BaseException as exc:
        caught_exc = exc
        raise
    finally:
        if preflight_pool is not None:
            try:
                preflight_pool.shutdown(wait=True)
            except Exception:
                pass
            if prev_cv2_threads is not None and prev_cv2_threads > 1:
                try:
                    import cv2 as _cv2_p

                    _cv2_p.setNumThreads(prev_cv2_threads)
                except Exception:
                    pass
        if owns_session:
            _finalize_staging_session_context(
                sess,
                result=res_payload,
                error_exc=caught_exc,
                log_fn=log_fn,
            )


# ==============================================================================
# 5. PHASE B — 3-LANE PRIORITY TRIAGE, CARDSIGHT CAPS & ATOMIC SLICE CLAIMING
# ==============================================================================
MAX_CARDSIGHT_CALLS_PER_BATCH = 25


def score_stage1_triage_signals(
    ocr_signals: Optional[dict[str, Any]],
    *,
    set_scope: Optional[Sequence[str]] = None,
    excluded_identities: Optional[Sequence[dict[str, Any]]] = None,
    base_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Scores Stage-1 back OCR + Top-Center ROI + CMP + serial against `Core.catalog_mmap`
    (with a deterministic local fallback if `catalog_mmap` is not yet built/available),
    assigning `priority_lane` (`1` = High-Conf fast lock/exclusion, `2` = Mid-Conf `<185` /
    shared Card # / Mandatory Variation check, `3` = Low-Conf `<120` / 0 checklist hits).
    """
    sigs = dict(ocr_signals or {})
    try:
        from Core.catalog_mmap import ensure_shared_catalog

        reader = ensure_shared_catalog(base_dir=base_dir)
        res = reader.score_stage1_triage(
            sigs,
            set_scope=list(set_scope) if set_scope else None,
            excluded_identities=list(excluded_identities) if excluded_identities else None,
        )
        if isinstance(res, dict) and res.get("priority_lane") in (1, 2, 3):
            return res
    except Exception:
        pass

    # Deterministic fallback triage scorer
    from Core.copy_stacker import extract_ocr_stack_tokens

    toks = extract_ocr_stack_tokens(sigs)
    raw_conf = sigs.get("ocr_confidence", sigs.get("OCR_Confidence", sigs.get("triage_score", None)))
    has_cmp = bool(toks.get("cmp_code"))
    has_cnum = bool(toks.get("card_number"))
    shared_fams = int(sigs.get("shared_card_number_families") or 1)
    mandatory_var = bool(sigs.get("mandatory_variation_check", False))
    cand_cnt = sigs.get("candidate_count")

    if raw_conf is not None:
        score = float(raw_conf)
    elif has_cmp and has_cnum:
        score = 205.0
    elif has_cnum and (sigs.get("player") or sigs.get("player_tokens")):
        score = 190.0 if shared_fams <= 1 else 160.0
    elif has_cnum:
        score = 145.0
    else:
        score = 40.0

    if cand_cnt is not None and int(cand_cnt) <= 0:
        lane = 3
        reason = "zero_checklist_hits"
    elif score < 120.0:
        lane = 3
        reason = "low_conf_below_120"
    elif score < 185.0 or shared_fams > 1 or mandatory_var:
        lane = 2
        reason = (
            "mandatory_variation_check"
            if mandatory_var
            else ("shared_card_number_families" if shared_fams > 1 else "mid_conf_below_185")
        )
    else:
        lane = 1
        reason = "high_conf_fast_lock"

    return {
        "priority_lane": lane,
        "triage_score": round(score, 2),
        "candidate_count": int(cand_cnt) if cand_cnt is not None else (1 if has_cnum or has_cmp else 0),
        "shared_card_number_families": shared_fams,
        "has_cmp_anchor": has_cmp,
        "top_candidates": [],
        "reason": reason,
    }


def update_scan_item_triage(
    item_id: int,
    priority_lane: int,
    *,
    triage_score: float = 0.0,
    triage_info: Optional[dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> None:
    """Updates `priority_lane` (`1 | 2 | 3`) on a staged item (and any `stacked_member`s sharing its `stack_id`)."""
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return
    lane_clamped = max(1, min(3, int(priority_lane)))
    t_json = json.dumps(triage_info or {"priority_lane": lane_clamped, "triage_score": triage_score}, ensure_ascii=False, default=str)
    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _begin_immediate_with_retry(conn)
        try:
            row = conn.execute(
                "SELECT batch_name, stack_id FROM scan_card_items WHERE item_id = ?",
                (int(item_id),),
            ).fetchone()
            conn.execute(
                "UPDATE scan_card_items SET priority_lane = ?, triage_score = ?, triage_json = ? WHERE item_id = ?",
                (lane_clamped, float(triage_score), t_json, int(item_id)),
            )
            if row is not None and str(row["stack_id"] or "").strip():
                conn.execute(
                    "UPDATE scan_card_items SET priority_lane = ? WHERE batch_name = ? AND stack_id = ? AND status = 'stacked_member'",
                    (lane_clamped, str(row["batch_name"]), str(row["stack_id"])),
                )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()


def has_pending_higher_priority_lane(
    than_lane: int,
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """Fast `<0.5ms` check returning True if any `pending` item exists with `priority_lane < than_lane` (e.g. `P1` arriving during `P2`/`P3`)."""
    if int(than_lane) <= 1:
        return False
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return False
    conn = _open_readonly_queue_db(eff_db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM scan_card_items WHERE status = 'pending' AND priority_lane < ? LIMIT 1",
            (int(than_lane),),
        ).fetchone()
        return row is not None
    except Exception:
        return False
    finally:
        conn.close()


def try_reserve_batch_cardsight_call(
    batch_name: str,
    stack_id: str = "",
    *,
    max_per_batch: int = MAX_CARDSIGHT_CALLS_PER_BATCH,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Atomically enforces `allow_cardsight` batch enablement + max `25` calls/batch + max `1` call/Copy Stack.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return {"allowed": False, "reason": "missing_queue_db", "calls_used": 0}
    sid_clean = str(stack_id or "").strip()
    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _begin_immediate_with_retry(conn)
        try:
            b_row = conn.execute(
                "SELECT allow_cardsight, cardsight_calls_used, cardsight_stacks_json, batch_config_json FROM scan_batches WHERE batch_name = ?",
                (str(batch_name),),
            ).fetchone()
            if b_row is None:
                conn.execute("COMMIT;")
                return {"allowed": False, "reason": "unknown_batch", "calls_used": 0}
            b_cfg = json.loads(b_row["batch_config_json"] or "{}")
            allow_flag = bool(int(b_row["allow_cardsight"] or 0)) or bool(b_cfg.get("allow_cardsight", False))
            used = int(b_row["cardsight_calls_used"] or 0)
            stacks_called = json.loads(b_row["cardsight_stacks_json"] or "[]")
            if not isinstance(stacks_called, list):
                stacks_called = []

            if not allow_flag:
                conn.execute("COMMIT;")
                return {"allowed": False, "reason": "allow_cardsight_disabled", "calls_used": used}
            if sid_clean and sid_clean in stacks_called:
                conn.execute("COMMIT;")
                return {"allowed": False, "reason": "stack_cap_exceeded", "calls_used": used}
            if used >= int(max_per_batch):
                conn.execute("COMMIT;")
                return {"allowed": False, "reason": "batch_cap_exceeded", "calls_used": used}

            new_used = used + 1
            if sid_clean:
                stacks_called.append(sid_clean)
            conn.execute(
                "UPDATE scan_batches SET cardsight_calls_used = ?, cardsight_stacks_json = ? WHERE batch_name = ?",
                (new_used, json.dumps(stacks_called, ensure_ascii=False), str(batch_name)),
            )
            conn.execute("COMMIT;")
            return {"allowed": True, "reason": "reserved", "calls_used": new_used, "max_per_batch": int(max_per_batch)}
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()


def claim_next_micro_slice(
    worker_id: str,
    worker_pid: int,
    slice_size: int = DEFAULT_MICRO_SLICE_SIZE,
    stale_timeout_sec: float = DEFAULT_STALE_CLAIM_TIMEOUT_SEC,
    db_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """
    Phase B — Atomically recovers stale/dead-PID claims and claims up to `slice_size` (default 8)
    consecutive `pending` cards from the lowest `(batting_order, batch_id)` batch inside `BEGIN IMMEDIATE`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.exists():
        return None

    if slice_size is not None and int(slice_size) < 0:
        eff_slice_size = 100000
    else:
        eff_slice_size = max(1, int(slice_size or DEFAULT_MICRO_SLICE_SIZE))
    eff_timeout = max(1.0, float(stale_timeout_sec or DEFAULT_STALE_CLAIM_TIMEOUT_SEC))
    w_id = str(worker_id or "worker")
    w_pid = int(worker_pid or os.getpid())

    batches_needing_finalize_check: set[str] = set()
    claimed_payload: Optional[dict[str, Any]] = None

    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _begin_immediate_with_retry(conn)
        try:
            now_ts = time.time()
            # 1. Stale-claim recovery (dead worker PID or heartbeat timeout exceeded)
            claimed_rows = conn.execute(
                """
                SELECT item_id, batch_name, worker_pid, claimed_at, heartbeat_at, attempt_count
                FROM scan_card_items
                WHERE status = 'claimed'
                """
            ).fetchall()

            pid_alive_cache: dict[int, bool] = {}
            for cr in claimed_rows:
                c_pid = int(cr["worker_pid"] or 0)
                if c_pid > 0:
                    if c_pid not in pid_alive_cache:
                        pid_alive_cache[c_pid] = _is_worker_pid_alive(c_pid)
                    pid_dead = not pid_alive_cache[c_pid]
                else:
                    pid_dead = True

                last_hb = float(cr["heartbeat_at"] or cr["claimed_at"] or 0.0)
                hb_stale = (last_hb <= 0.0) or ((now_ts - last_hb) > eff_timeout)

                if pid_dead or hb_stale:
                    next_att = int(cr["attempt_count"] or 0) + 1
                    item_id_c = int(cr["item_id"])
                    b_name_c = str(cr["batch_name"])
                    if next_att >= MAX_ITEM_ATTEMPTS:
                        rsn = (
                            f"Worker PID {c_pid} exited unexpectedly (attempt {next_att}/{MAX_ITEM_ATTEMPTS})"
                            if pid_dead
                            else f"Claim heartbeat timed out >{eff_timeout:.0f}s (attempt {next_att}/{MAX_ITEM_ATTEMPTS})"
                        )
                        conn.execute(
                            """
                            UPDATE scan_card_items
                            SET status = 'error',
                                attempt_count = ?,
                                worker_id = NULL,
                                worker_pid = NULL,
                                completed_at = ?,
                                error_msg = ?
                            WHERE item_id = ?
                            """,
                            (next_att, now_ts, rsn, item_id_c),
                        )
                        batches_needing_finalize_check.add(b_name_c)
                    else:
                        conn.execute(
                            """
                            UPDATE scan_card_items
                            SET status = 'pending',
                                attempt_count = ?,
                                worker_id = NULL,
                                worker_pid = NULL,
                                claimed_at = NULL,
                                heartbeat_at = NULL
                            WHERE item_id = ?
                            """,
                            (next_att, item_id_c),
                        )

            # 2. Pick highest-priority pending item strictly ordered by `priority_lane ASC, batting_order ASC, item_id ASC`
            top_item = conn.execute(
                """
                SELECT batch_name, priority_lane, batting_order, item_id
                FROM scan_card_items
                WHERE status = 'pending'
                ORDER BY priority_lane ASC, batting_order ASC, item_id ASC
                LIMIT 1
                """
            ).fetchone()

            batch_row = None
            top_lane = 2
            if top_item is not None:
                top_lane = int(top_item["priority_lane"] or 2)
                batch_row = conn.execute(
                    "SELECT * FROM scan_batches WHERE batch_name = ?",
                    (str(top_item["batch_name"]),),
                ).fetchone()

            if batch_row is not None:
                target_bn = str(batch_row["batch_name"])
                pending_slice = conn.execute(
                    """
                    SELECT *
                    FROM scan_card_items
                    WHERE batch_name = ? AND status = 'pending' AND priority_lane = ?
                    ORDER BY priority_lane ASC, batting_order ASC, item_id ASC
                    LIMIT ?
                    """,
                    (target_bn, top_lane, eff_slice_size),
                ).fetchall()

                if pending_slice:
                    claimed_ids = [int(r["item_id"]) for r in pending_slice]
                    placeholders = ",".join("?" for _ in claimed_ids)
                    conn.execute(
                        f"""
                        UPDATE scan_card_items
                        SET status = 'claimed',
                            worker_id = ?,
                            worker_pid = ?,
                            claimed_at = ?,
                            heartbeat_at = ?
                        WHERE item_id IN ({placeholders})
                        """,
                        [w_id, w_pid, now_ts, now_ts, *claimed_ids],
                    )
                    conn.execute(
                        """
                        UPDATE scan_batches
                        SET status = 'running',
                            updated_at = ?
                        WHERE batch_name = ?
                        """,
                        (now_ts, target_bn),
                    )

                    b_cfg_loaded = json.loads(batch_row["batch_config_json"] or "{}")
                    b_allow_cs = bool(int(batch_row["allow_cardsight"] or 0)) or bool(b_cfg_loaded.get("allow_cardsight", False))

                    items_out: list[dict[str, Any]] = []
                    for r in pending_slice:
                        u_dict = json.loads(r["unit_json"] or "{}")
                        excl_list = json.loads(r["excluded_identities_json"] or "[]") if r["excluded_identities_json"] else []
                        items_out.append(
                            {
                                "item_id": int(r["item_id"]),
                                "batch_name": target_bn,
                                "batting_order": int(r["batting_order"]),
                                "scan_index": int(r["scan_index"]),
                                "preassigned_sku": str(r["preassigned_sku"]),
                                "source_key": str(r["source_key"]),
                                "unit_dict": u_dict,
                                "unit": deserialize_scan_card_unit(u_dict),
                                "attempt_count": int(r["attempt_count"] or 0),
                                "priority_lane": int(r["priority_lane"] or 2),
                                "triage_score": float(r["triage_score"] or 0.0),
                                "stack_id": str(r["stack_id"] or ""),
                                "stack_role": str(r["stack_role"] or "leader"),
                                "stack_seq": int(r["stack_seq"] or 1),
                                "stack_count": int(r["stack_count"] or 1),
                                "excluded_identities": excl_list if isinstance(excl_list, list) else [],
                                "allow_cardsight": bool(int(r["allow_cardsight"] or 0)) or b_allow_cs,
                                "multifeed_whitelisted": bool(u_dict.get("multifeed_whitelisted", False)),
                            }
                        )

                    claimed_payload = {
                        "batch_id": int(batch_row["batch_id"]),
                        "batch_name": target_bn,
                        "folder_path": str(batch_row["folder_path"]),
                        "out_dir": str(batch_row["out_dir"]),
                        "batting_order": int(batch_row["batting_order"]),
                        "priority_lane": top_lane,
                        "allow_cardsight": b_allow_cs,
                        "scope_mode": str(batch_row["scope_mode"]),
                        "scope_filters": json.loads(batch_row["scope_filters_json"] or "[]"),
                        "batch_config": b_cfg_loaded,
                        "shared_learned_state": json.loads(batch_row["shared_learned_state_json"] or "{}"),
                        "total_cards": int(batch_row["total_cards"] or 0),
                        "first_sku": str(batch_row["first_sku"] or ""),
                        "last_sku": str(batch_row["last_sku"] or ""),
                        "worker_id": w_id,
                        "worker_pid": w_pid,
                        "claimed_at": now_ts,
                        "items": items_out,
                    }

            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()

    # If stale-claim recovery transitioned a batch's last remaining card to 'error', finalize/unlock it cleanly
    for bn_fin in batches_needing_finalize_check:
        try:
            flush_batch_outputs_from_queue(bn_fin, db_path=eff_db_path, finalize_if_complete=True)
        except Exception:
            pass

    return claimed_payload


def heartbeat_claimed_items(
    item_ids: Sequence[int],
    *,
    worker_pid: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> None:
    ids = [int(x) for x in (item_ids or ()) if x is not None]
    if not ids:
        return
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.exists():
        return
    now_ts = time.time()
    placeholders = ",".join("?" for _ in ids)
    conn = _open_queue_db(eff_db_path, ensure_schema=False)
    try:
        _begin_immediate_with_retry(conn)
        try:
            if worker_pid is not None:
                conn.execute(
                    f"UPDATE scan_card_items SET heartbeat_at = ? WHERE status = 'claimed' AND worker_pid = ? AND item_id IN ({placeholders})",
                    [now_ts, int(worker_pid), *ids],
                )
            else:
                conn.execute(
                    f"UPDATE scan_card_items SET heartbeat_at = ? WHERE status = 'claimed' AND item_id IN ({placeholders})",
                    [now_ts, *ids],
                )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
    finally:
        conn.close()


def _materialize_stacked_member_assets(
    out_dir: Path,
    member_sku: str,
    member_unit: Any,
    *,
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    fast_id_only: bool = True,
    front_rot_cw: int = 0,
    back_rot_cw: int = 0,
) -> dict[str, Any]:
    """
    Materializes a Stack Member's OWN `_previews/<member_sku>_F.webp` / `_B.webp` (when `fast_id_only=True`)
    or working `<stem>_<member_sku>_F/.jpg` / `_B` + independent Stage-3 grade (when `fast_id_only=False`),
    guaranteeing every Stack Member owns its unique files and independent centering/grade.
    """
    from PIL import Image

    out_ext = ".png" if getattr(member_unit, "unit_type", "png_pair") == "png_pair" else ".jpg"
    clean_cnum = str(card_number or "0").strip().lstrip("#") or "0"
    f_fname, b_fname, c_fname = build_card_image_filenames(
        set_name or "Unknown Set",
        subset_name or "Base",
        clean_cnum,
        player_name or "Unknown Player",
        member_sku,
        ext=out_ext,
    )
    raw_f = member_unit.front_path.as_posix() if getattr(member_unit, "front_path", None) else ""
    raw_b = member_unit.back_path.as_posix() if getattr(member_unit, "back_path", None) else ""

    preview_f_rel = ""
    preview_b_rel = ""
    grade_info: dict[str, str] = {}
    eff_c_fname = ""

    f_path_obj = getattr(member_unit, "front_path", None)
    b_path_obj = getattr(member_unit, "back_path", None)
    if f_path_obj is not None and Path(f_path_obj).is_file() and Path(f_path_obj).suffix.lower() != ".pdf":
        try:
            with Image.open(_gsq_long_path(f_path_obj)) as im_f:
                f_pil = im_f.convert("RGB")
            if b_path_obj is not None and Path(b_path_obj).is_file():
                with Image.open(_gsq_long_path(b_path_obj)) as im_b:
                    b_pil = im_b.convert("RGB")
            else:
                b_pil = f_pil

            for deg, side_flag in ((int(front_rot_cw) % 360, "F"), (int(back_rot_cw) % 360, "B")):
                if deg in (90, 180, 270):
                    im_t = f_pil if side_flag == "F" else b_pil
                    if deg == 90:
                        im_t = im_t.transpose(Image.Transpose.ROTATE_270)
                    elif deg == 180:
                        im_t = im_t.transpose(Image.Transpose.ROTATE_180)
                    elif deg == 270:
                        im_t = im_t.transpose(Image.Transpose.ROTATE_90)
                    if side_flag == "F":
                        f_pil = im_t
                    else:
                        b_pil = im_t

            if fast_id_only:
                out_dir.mkdir(parents=True, exist_ok=True)
                try:
                    from Core.fast_ingest_prep import save_fast_stage1_previews

                    preview_f_rel, preview_b_rel = save_fast_stage1_previews(
                        out_dir,
                        member_sku,
                        f_pil,
                        b_pil,
                    )
                except Exception:
                    prev_dir = out_dir / "_previews"
                    prev_dir.mkdir(parents=True, exist_ok=True)
                    pf_p = prev_dir / f"{member_sku}_F.webp"
                    pb_p = prev_dir / f"{member_sku}_B.webp"
                    f_pil.save(pf_p, format="WEBP", quality=82)
                    b_pil.save(pb_p, format="WEBP", quality=82)
                    preview_f_rel = f"_previews/{pf_p.name}"
                    preview_b_rel = f"_previews/{pb_p.name}"
            else:
                import Core.vision_grader as vg
                from Core.batch_processor import STAGE2_GRADE_FIELDS, _atomic_save_pil_image, _call_with_supported_kwargs

                out_dir.mkdir(parents=True, exist_ok=True)
                fmt_s = "PNG" if out_ext == ".png" else "JPEG"
                _atomic_save_pil_image(f_pil, out_dir / f_fname, fmt=fmt_s)
                _atomic_save_pil_image(b_pil, out_dir / b_fname, fmt=fmt_s)
                preview_f_rel = f_fname
                preview_b_rel = b_fname
                try:
                    c_im = vg.build_corners_inspection_sheet(f_pil, b_pil)
                    _atomic_save_pil_image(c_im, out_dir / c_fname, fmt="JPEG", quality=92)
                    eff_c_fname = c_fname
                except Exception:
                    eff_c_fname = ""
                try:
                    g_res = _call_with_supported_kwargs(
                        vg.estimate_card_pregrade,
                        f_pil,
                        b_pil,
                        sku=member_sku,
                        card_meta={"set_name": set_name, "subset": subset_name, "card_size": "auto"},
                    )
                    if isinstance(g_res, tuple):
                        g_res = g_res[0]
                    if isinstance(g_res, dict):
                        grade_info = {k: str(v) for k, v in g_res.items() if k in STAGE2_GRADE_FIELDS}
                        grade_info["Grading_Notes"] = str(g_res.get("Grading_Notes") or "Full-DPI Pre-Grade")
                except Exception:
                    grade_info = {}
        except Exception:
            pass

    return {
        "front_file": f_fname,
        "back_file": b_fname,
        "corners_file": eff_c_fname,
        "preview_f_rel": preview_f_rel,
        "preview_b_rel": preview_b_rel,
        "raw_front_path": raw_f,
        "raw_back_path": raw_b,
        "grade_info": grade_info,
    }


def record_card_item_result(
    item_id: int,
    *,
    status: str,
    manifest_row: Optional[dict[str, Any]] = None,
    item_metadata: Optional[dict[str, Any]] = None,
    card_geometry: Optional[dict[str, Any]] = None,
    phase_timings: Optional[dict[str, Any]] = None,
    error_msg: str = "",
    heartbeat_sibling_ids: Optional[Sequence[int]] = None,
    db_path: Optional[Path] = None,
    auto_enqueue_stage2: bool = False,
    start_stage2_workers: bool = True,
) -> None:
    """Persists a completed/quarantined/errored card item into SQLite WAL, propagates Stack Leader identity to `stacked_member`s, and refreshes sibling heartbeats."""
    if status not in ("done", "quarantined_multifeed", "error"):
        raise ValueError(f"Unsupported terminal item status: {status}")

    eff_db_path = resolve_queue_db_path(db_path)
    now_ts = time.time()
    sib_ids = [int(x) for x in (heartbeat_sibling_ids or ()) if x is not None and int(x) != int(item_id)]

    # Pre-fetch stack & batch metadata for this item outside lock so member preview I/O never holds SQLite write lock
    leader_stack_members: list[dict[str, Any]] = []
    batch_out_dir_str = ""
    item_stack_id = ""
    item_stack_role = "leader"
    item_stack_seq = 1
    item_stack_cnt = 1
    item_lane = 2
    item_excl_json = "[]"

    conn_pre = _open_queue_db(eff_db_path, ensure_schema=True)
    item_missing_cancelled = False
    try:
        it_pre = conn_pre.execute("SELECT * FROM scan_card_items WHERE item_id = ?", (int(item_id),)).fetchone()
        if it_pre is None:
            item_missing_cancelled = True
        else:
            b_nm_pre = str(it_pre["batch_name"])
            batch_out_dir_str = _resolve_batch_out_dir(conn_pre, b_nm_pre)
            item_stack_id = str(it_pre["stack_id"] or "")
            item_stack_role = str(it_pre["stack_role"] or "leader")
            item_stack_seq = int(it_pre["stack_seq"] or 1)
            item_stack_cnt = int(it_pre["stack_count"] or 1)
            item_lane = int(it_pre["priority_lane"] or 2)
            item_excl_json = str(it_pre["excluded_identities_json"] or "[]")
            if item_stack_role == "leader" and item_stack_id and status == "done":
                leader_stack_members = [
                    dict(mr)
                    for mr in conn_pre.execute(
                        """
                        SELECT * FROM scan_card_items
                        WHERE batch_name = ? AND stack_id = ? AND status = 'stacked_member'
                        ORDER BY stack_seq ASC, scan_index ASC, item_id ASC
                        """,
                        (b_nm_pre, item_stack_id),
                    ).fetchall()
                ]
    finally:
        conn_pre.close()

    if item_missing_cancelled:
        return

    # Stamp stack & triage metadata onto leader manifest_row / item_metadata if missing
    if isinstance(manifest_row, dict):
        manifest_row = dict(manifest_row)
        if item_stack_id and not str(manifest_row.get("Stack_ID") or "").strip():
            manifest_row["Stack_ID"] = item_stack_id
        if not str(manifest_row.get("Stack_Role") or "").strip():
            manifest_row["Stack_Role"] = item_stack_role
        if not str(manifest_row.get("Stack_Seq") or "").strip():
            manifest_row["Stack_Seq"] = str(item_stack_seq)
        if not str(manifest_row.get("Stack_Count") or "").strip():
            manifest_row["Stack_Count"] = str(item_stack_cnt)
        if not str(manifest_row.get("Excluded_Identities") or "").strip():
            manifest_row["Excluded_Identities"] = item_excl_json
        if not str(manifest_row.get("Priority_Lane") or "").strip():
            manifest_row["Priority_Lane"] = str(item_lane)
        if not str(manifest_row.get("Unknown_Card") or "").strip():
            is_unk = (
                str(manifest_row.get("Set") or "").strip() == "Unknown Set"
                and str(manifest_row.get("Player") or "").strip() in ("Unknown Card", "Unknown Player", "")
            )
            manifest_row["Unknown_Card"] = "True" if is_unk else "False"

    if isinstance(item_metadata, dict):
        item_metadata = dict(item_metadata)
        item_metadata.setdefault("stack_id", item_stack_id)
        item_metadata.setdefault("stack_role", item_stack_role)
        item_metadata.setdefault("stack_seq", item_stack_seq)
        item_metadata.setdefault("stack_count", item_stack_cnt)
        item_metadata.setdefault("priority_lane", item_lane)

    # Prepare stack member payloads outside SQLite transaction
    prepared_member_updates: list[tuple[int, str, str, str, int]] = []
    member_skus_for_s2: list[str] = []
    if status == "done" and isinstance(manifest_row, dict) and leader_stack_members:
        from Core.copy_stacker import build_member_manifest_and_meta_from_leader, parse_excluded_identities

        out_dir_p = Path(batch_out_dir_str) if batch_out_dir_str else (_resolve_live_batches_dir() / sanitize_filename_part(str(manifest_row.get("Source_Batch") or "Batch")))
        fast_id_flag = bool((item_metadata or {}).get("fast_id_only", True))
        f_rot = int((item_metadata or {}).get("front_rotation_cw", 0) or 0)
        b_rot = int((item_metadata or {}).get("back_rotation_cw", 0) or 0)

        for mr in leader_stack_members:
            m_id = int(mr["item_id"])
            m_sku = str(mr["preassigned_sku"])
            m_sidx = int(mr["scan_index"])
            m_seq = int(mr["stack_seq"] or 2)
            m_unit = deserialize_scan_card_unit(json.loads(mr["unit_json"] or "{}"))
            m_excl = parse_excluded_identities(mr.get("excluded_identities_json"))

            assets = _materialize_stacked_member_assets(
                out_dir_p,
                m_sku,
                m_unit,
                set_name=str(manifest_row.get("Set") or ""),
                subset_name=str(manifest_row.get("Subset_Parallel") or "Base"),
                card_number=str(manifest_row.get("Card_Number") or "0"),
                player_name=str(manifest_row.get("Player") or "Unknown Player"),
                fast_id_only=fast_id_flag,
                front_rot_cw=f_rot,
                back_rot_cw=b_rot,
            )
            m_man, m_meta = build_member_manifest_and_meta_from_leader(
                manifest_row,
                item_metadata,
                member_sku=m_sku,
                member_scan_index=m_sidx,
                stack_id=item_stack_id,
                stack_seq=m_seq,
                stack_count=item_stack_cnt,
                member_front_file=assets["front_file"],
                member_back_file=assets["back_file"],
                member_corners_file=assets["corners_file"],
                member_preview_f_rel=assets["preview_f_rel"],
                member_preview_b_rel=assets["preview_b_rel"],
                member_raw_front_path=assets["raw_front_path"],
                member_raw_back_path=assets["raw_back_path"],
                member_source_key=str(mr.get("source_key") or ""),
                member_grade_info=assets["grade_info"],
                member_excluded_identities=m_excl,
            )
            m_geom = {"schema_version": 1, "sku": m_sku, "batch_name": str(mr["batch_name"]), **m_meta}
            m_unk = 1 if str(m_man.get("Unknown_Card") or "False").strip().lower() == "true" else 0
            if auto_enqueue_stage2 and _is_definitive_manifest_row(m_man):
                m_man["Stage2_Status"] = "queued"
                m_meta["stage2_status"] = "queued"
                member_skus_for_s2.append(m_sku)
            prepared_member_updates.append(
                (
                    m_id,
                    json.dumps(m_man, ensure_ascii=False),
                    json.dumps(m_meta, ensure_ascii=False, default=str),
                    json.dumps(m_geom, ensure_ascii=False, default=str),
                    m_unk,
                )
            )

    man_json = json.dumps(manifest_row, ensure_ascii=False) if isinstance(manifest_row, dict) else None
    meta_json = json.dumps(item_metadata, ensure_ascii=False, default=str) if isinstance(item_metadata, dict) else None
    geom_json = json.dumps(card_geometry, ensure_ascii=False, default=str) if isinstance(card_geometry, dict) else None
    pt_dict = phase_timings
    if pt_dict is None and isinstance(item_metadata, dict) and isinstance(item_metadata.get("phase_timings"), dict):
        pt_dict = item_metadata["phase_timings"]
    pt_json = json.dumps(pt_dict, ensure_ascii=False) if isinstance(pt_dict, dict) else None

    auto_s2 = bool(status == "done" and auto_enqueue_stage2 and _is_definitive_manifest_row(manifest_row))
    if auto_s2 and isinstance(manifest_row, dict):
        manifest_row = dict(manifest_row)
        manifest_row["Stage2_Status"] = "queued"
        man_json = json.dumps(manifest_row, ensure_ascii=False)
        if isinstance(item_metadata, dict):
            item_metadata = dict(item_metadata)
            item_metadata["stage2_status"] = "queued"
            meta_json = json.dumps(item_metadata, ensure_ascii=False, default=str)
    s2_enqueued = 0
    unk_leader_int = (
        1
        if isinstance(manifest_row, dict) and str(manifest_row.get("Unknown_Card") or "False").strip().lower() == "true"
        else 0
    )

    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        if auto_s2 or member_skus_for_s2:
            _ensure_stage2_schema(conn)
        _begin_immediate_with_retry(conn)
        try:
            it_row = conn.execute(
                "SELECT batch_name, preassigned_sku, stack_id, stack_role FROM scan_card_items WHERE item_id = ?",
                (int(item_id),),
            ).fetchone()
            if (auto_s2 or member_skus_for_s2) and it_row is not None:
                skus_to_s2 = ([str(it_row["preassigned_sku"])] if auto_s2 else []) + member_skus_for_s2
                if skus_to_s2:
                    s2_enqueued = _stage2_insert_rows(
                        conn,
                        str(it_row["batch_name"]),
                        skus_to_s2,
                        out_dir=_resolve_batch_out_dir(conn, str(it_row["batch_name"])),
                        source="stage1_definitive",
                    )
            conn.execute(
                """
                UPDATE scan_card_items
                SET status = ?,
                    heartbeat_at = ?,
                    completed_at = ?,
                    unknown_card = ?,
                    manifest_row_json = ?,
                    item_metadata_json = ?,
                    card_geometry_json = ?,
                    phase_timings_json = ?,
                    error_msg = ?
                WHERE item_id = ?
                """,
                (
                    status,
                    now_ts,
                    now_ts,
                    unk_leader_int,
                    man_json,
                    meta_json,
                    geom_json,
                    pt_json,
                    str(error_msg or ""),
                    int(item_id),
                ),
            )

            # Persist propagated stack members
            for m_id, m_man_j, m_meta_j, m_geom_j, m_unk_i in prepared_member_updates:
                conn.execute(
                    """
                    UPDATE scan_card_items
                    SET status = 'done',
                        heartbeat_at = ?,
                        completed_at = ?,
                        unknown_card = ?,
                        manifest_row_json = ?,
                        item_metadata_json = ?,
                        card_geometry_json = ?,
                        phase_timings_json = ?
                    WHERE item_id = ? AND status = 'stacked_member'
                    """,
                    (now_ts, now_ts, m_unk_i, m_man_j, m_meta_j, m_geom_j, pt_json, int(m_id)),
                )

            # If a stack leader quarantined or errored, promote the next `stacked_member` to `leader` (`status='pending'`)!
            if status in ("quarantined_multifeed", "error") and it_row is not None:
                st_id_err = str(it_row["stack_id"] or "")
                if str(it_row["stack_role"] or "") == "leader" and st_id_err:
                    rem_members = conn.execute(
                        """
                        SELECT item_id FROM scan_card_items
                        WHERE batch_name = ? AND stack_id = ? AND status = 'stacked_member'
                        ORDER BY stack_seq ASC, scan_index ASC, item_id ASC
                        """,
                        (str(it_row["batch_name"]), st_id_err),
                    ).fetchall()
                    if rem_members:
                        new_cnt = len(rem_members)
                        for r_pos, rm_row in enumerate(rem_members, start=1):
                            conn.execute(
                                """
                                UPDATE scan_card_items
                                SET status = ?,
                                    stack_role = ?,
                                    stack_seq = ?,
                                    stack_count = ?
                                WHERE item_id = ?
                                """,
                                (
                                    "pending" if r_pos == 1 else "stacked_member",
                                    "leader" if r_pos == 1 else "member",
                                    r_pos,
                                    new_cnt,
                                    int(rm_row["item_id"]),
                                ),
                            )

            if sib_ids:
                ph = ",".join("?" for _ in sib_ids)
                conn.execute(
                    f"UPDATE scan_card_items SET heartbeat_at = ? WHERE status = 'claimed' AND item_id IN ({ph})",
                    [now_ts, *sib_ids],
                )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()
    if s2_enqueued and start_stage2_workers:
        try:
            ensure_stage2_polish_workers(db_path=eff_db_path)
        except Exception:
            pass


def release_unprocessed_claimed_items(
    item_ids: Sequence[int],
    *,
    db_path: Optional[Path] = None,
) -> None:
    """Releases untouched items in a cooperatively stopped slice back to `status='pending'` immediately."""
    ids = [int(x) for x in (item_ids or ()) if x is not None]
    if not ids:
        return
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.exists():
        return
    ph = ",".join("?" for _ in ids)
    conn = _open_queue_db(eff_db_path, ensure_schema=False)
    try:
        _begin_immediate_with_retry(conn)
        try:
            conn.execute(
                f"""
                UPDATE scan_card_items
                SET status = 'pending',
                    worker_id = NULL,
                    worker_pid = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL
                WHERE status = 'claimed' AND item_id IN ({ph})
                """,
                ids,
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
    finally:
        conn.close()


# ==============================================================================
# 6. SHARED BATCH LEARNED STATE MERGING (ORIENTATION + CMP + BATCH_CONFIRMED)
# ==============================================================================
def merge_batch_shared_learned_state(
    batch_name: str,
    delta: dict[str, Any],
    *,
    out_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Atomically merges a worker slice's learned orientation counts, `Batch_Confirmed`
    duplicate templates, and harvested CMP codes into `scan_batches.shared_learned_state_json`
    AND `<out_dir>/.batch_shared_state.json`.
    """
    if not isinstance(delta, dict) or not delta:
        return {}

    eff_db_path = resolve_queue_db_path(db_path)
    merged: dict[str, Any] = {}
    resolved_out_dir = Path(out_dir) if out_dir is not None else None

    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _begin_immediate_with_retry(conn)
        try:
            row = conn.execute(
                "SELECT shared_learned_state_json, out_dir FROM scan_batches WHERE batch_name = ?",
                (batch_name,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT;")
                return {}
            if resolved_out_dir is None and row["out_dir"]:
                resolved_out_dir = Path(str(row["out_dir"]))
            cur = json.loads(row["shared_learned_state_json"] or "{}")
            if not isinstance(cur, dict):
                cur = {}

            # 1. Orientation CW counts by aspect ('portrait' / 'landscape')
            for map_key, delta_key in (
                ("back_cw_counts_by_orient", "back_cw_counts_by_orient_delta"),
                ("front_cw_counts_by_orient", "front_cw_counts_by_orient_delta"),
            ):
                cur_map = cur.get(map_key) if isinstance(cur.get(map_key), dict) else {}
                d_map = delta.get(delta_key) if isinstance(delta.get(delta_key), dict) else {}
                for orient_k in ("portrait", "landscape"):
                    o_cur = cur_map.get(orient_k) if isinstance(cur_map.get(orient_k), dict) else {}
                    o_del = d_map.get(orient_k) if isinstance(d_map.get(orient_k), dict) else {}
                    for deg_k, cnt_v in o_del.items():
                        ds = str(int(deg_k) % 360)
                        o_cur[ds] = int(o_cur.get(ds, 0) or 0) + int(cnt_v or 0)
                    if o_cur:
                        cur_map[orient_k] = o_cur
                cur[map_key] = cur_map

            if delta.get("last_back_angle") is not None:
                cur["last_back_angle"] = int(delta["last_back_angle"]) % 360

            # 2. Confirmed cards (`Batch_Confirmed` duplicate cache + 5-card soft set/subset priors)
            cur_conf = cur.get("confirmed_cards") if isinstance(cur.get("confirmed_cards"), dict) else {}
            d_conf = delta.get("confirmed_cards_delta") if isinstance(delta.get("confirmed_cards_delta"), dict) else {}
            for ck, cv in d_conf.items():
                if not isinstance(cv, dict):
                    continue
                if ck in cur_conf and isinstance(cur_conf[ck], dict):
                    cur_conf[ck]["confirmed_count"] = int(cur_conf[ck].get("confirmed_count", 1) or 1) + int(
                        cv.get("confirmed_count", 1) or 1
                    )
                    for opt_k in ("front_vec", "back_vec", "preview_f_path", "preview_b_path", "front_rel", "back_rel"):
                        if not cur_conf[ck].get(opt_k) and cv.get(opt_k):
                            cur_conf[ck][opt_k] = cv[opt_k]
                elif len(cur_conf) < 600:
                    cur_conf[ck] = dict(cv)
            cur["confirmed_cards"] = cur_conf

            # 3. Harvested CMP codes
            cur_cmp = cur.get("harvested_cmp_codes") if isinstance(cur.get("harvested_cmp_codes"), dict) else {}
            d_cmp = delta.get("harvested_cmp_codes_delta") if isinstance(delta.get("harvested_cmp_codes_delta"), dict) else {}
            for cmp_k, cmp_v in d_cmp.items():
                if not isinstance(cmp_v, dict):
                    continue
                if cmp_k in cur_cmp and isinstance(cur_cmp[cmp_k], dict):
                    cur_cmp[cmp_k]["count"] = int(cur_cmp[cmp_k].get("count", 1) or 1) + int(cmp_v.get("count", 1) or 1)
                else:
                    cur_cmp[cmp_k] = dict(cmp_v)
            cur["harvested_cmp_codes"] = cur_cmp

            merged = cur
            conn.execute(
                "UPDATE scan_batches SET shared_learned_state_json = ?, updated_at = ? WHERE batch_name = ?",
                (json.dumps(merged, ensure_ascii=False), time.time(), batch_name),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()

    if resolved_out_dir is not None and merged:
        try:
            resolved_out_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(resolved_out_dir / ".batch_shared_state.json", merged)
        except Exception:
            pass
    return merged


# ==============================================================================
# 7. PHASE C — SORTED MANIFEST FLUSH & IMMEDIATE `READY_FOR_REVIEW` UNLOCK
# ==============================================================================
def _sku_sort_tuple(sku_str: str) -> tuple[int, int, str]:
    s = str(sku_str or "").strip()
    if s.isdigit():
        return (0, int(s), s)
    return (1, 0, s)


def flush_batch_outputs_from_queue(
    batch_name: str,
    *,
    db_path: Optional[Path] = None,
    finalize_if_complete: bool = True,
) -> dict[str, Any]:
    """
    Phase C — Thread/Process-Safe Batch Resorting, Manifest Flush & Immediate `READY_FOR_REVIEW` Unlock.
    Under `interprocess_file_lock(out_dir / '.manifest_flush.lock')`:
      1. Reads all `scan_card_items` for `batch_name` from SQLite and merges `status='done'` rows
         with any pre-existing disk rows & concurrent user review edits.
      2. Resorts strictly by `(scan_index, SKU)` and assigns exact stack `Scan_Order` & `queue_order`
         plus deterministic stack-ordered `Copy_Number`.
      3. Atomically writes `Batch_Inventory_Manifest.csv`, `batch_items_metadata.json`,
         `batch_geometry_manifest.json`, and `.processed_pdfs.json`.
      4. When `pending + claimed == 0`, immediately writes `ingest_report.json` & `batch_ingest_report.json`
         (`status='READY_FOR_REVIEW'`, `is_locked_by_scan_ingest=False`), marks `scan_batches.status='READY_FOR_REVIEW'`,
         and deletes `.batch_processing.lock` + `.batch_worker.lock.json`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.exists():
        return {"ok": False, "batch_name": batch_name, "status": "missing_db"}

    conn = _open_queue_db(eff_db_path, ensure_schema=False)
    try:
        b_row = conn.execute("SELECT * FROM scan_batches WHERE batch_name = ?", (batch_name,)).fetchone()
        if b_row is None:
            return {"ok": False, "batch_name": batch_name, "status": "unknown_batch"}
        b_dict = dict(b_row)
    finally:
        conn.close()

    out_dir = Path(str(b_dict["out_dir"])) if b_dict.get("out_dir") else (
        _resolve_live_batches_dir() / sanitize_filename_part(batch_name)
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    flush_lock = out_dir / ".manifest_flush.lock"
    manifest_cols = _get_manifest_columns()
    # Pre-compute Inventory copy counts once outside `.manifest_flush.lock` (O(1) dict lookup inside lock)
    try:
        inv_copy_counts = _db.get_existing_copy_counts_batch()
    except Exception:
        inv_copy_counts = {}

    with interprocess_file_lock(flush_lock, timeout=30.0):
        conn = _open_queue_db(eff_db_path, ensure_schema=False)
        try:
            b_row_fresh = conn.execute("SELECT * FROM scan_batches WHERE batch_name = ?", (batch_name,)).fetchone()
            if b_row_fresh is None:
                return {"ok": False, "batch_name": batch_name, "status": "unknown_batch"}
            b_dict = dict(b_row_fresh)
            item_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM scan_card_items WHERE batch_name = ? ORDER BY scan_index ASC, item_id ASC",
                    (batch_name,),
                ).fetchall()
            ]
        finally:
            conn.close()

        pending_cnt = sum(1 for r in item_rows if r["status"] in ("pending", "stacked_member"))
        claimed_cnt = sum(1 for r in item_rows if r["status"] == "claimed")
        done_rows = [r for r in item_rows if r["status"] == "done"]
        deleted_skus_upper: set[str] = {
            str(r.get("preassigned_sku") or "").strip().upper()
            for r in item_rows
            if r["status"] == "deleted_by_user" and str(r.get("preassigned_sku") or "").strip()
        }
        tombstone_path = out_dir / ".deleted_skus.json"
        if tombstone_path.is_file():
            try:
                raw_ts = json.loads(tombstone_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_ts, list):
                    deleted_skus_upper.update(str(s).strip().upper() for s in raw_ts if str(s or "").strip())
            except Exception:
                pass
        mid_quarantined_rows = [r for r in item_rows if r["status"] == "quarantined_multifeed"]
        error_rows = [r for r in item_rows if r["status"] == "error"]

        man_path = out_dir / "Batch_Inventory_Manifest.csv"
        items_meta_path = out_dir / "batch_items_metadata.json"
        geom_manifest_path = out_dir / "batch_geometry_manifest.json"
        checkpoint_path = out_dir / ".processed_pdfs.json"

        # Load current disk manifest & metadata so pre-existing rows + concurrent user edits are preserved
        disk_rows_by_sku: dict[str, dict[str, str]] = {}
        disk_order_by_sku: dict[str, int] = {}
        if man_path.is_file():
            try:
                disk_df = pd.read_csv(man_path, dtype=str, keep_default_na=False)
                for d_idx, (_, dr) in enumerate(disk_df.iterrows()):
                    d_sku = str(dr.get("SKU") or "").strip()
                    if not d_sku:
                        continue
                    d_rec = {
                        col: (_db.normalize_set_name(dr.get(col, "")) if col == "Set" else str(dr.get(col, "")))
                        for col in manifest_cols
                    }
                    disk_rows_by_sku[d_sku] = d_rec
                    try:
                        so_v = int(str(dr.get("Scan_Order") or "").strip()) - 1
                    except Exception:
                        so_v = d_idx
                    disk_order_by_sku[d_sku] = max(0, so_v)
            except Exception:
                pass

        disk_items_meta: dict[str, dict[str, Any]] = {}
        if items_meta_path.is_file():
            try:
                raw_im = json.loads(items_meta_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_im, dict):
                    disk_items_meta = {str(k): v for k, v in raw_im.items() if isinstance(v, dict)}
            except Exception:
                pass

        disk_geom_meta: dict[str, dict[str, Any]] = {}
        if geom_manifest_path.is_file():
            try:
                raw_gm = json.loads(geom_manifest_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_gm, dict):
                    disk_geom_meta = {str(k): v for k, v in raw_gm.items() if isinstance(v, dict)}
            except Exception:
                pass

        processed_unit_map: dict[str, str] = {}
        if checkpoint_path.is_file():
            try:
                raw_cp = json.loads(checkpoint_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_cp, dict):
                    processed_unit_map = {str(k).lower(): str(v) for k, v in raw_cp.items()}
            except Exception:
                pass

        queue_skus: set[str] = {str(r["preassigned_sku"]).strip() for r in item_rows if str(r.get("preassigned_sku") or "").strip()}
        sortable_entries: list[tuple[tuple[int, tuple[int, int, str]], dict[str, str], Optional[dict[str, Any]], Optional[dict[str, Any]]]] = []

        # 1. Include any pre-existing disk rows from prior runs not managed by current `scan_card_items`
        for d_sku, d_rec in disk_rows_by_sku.items():
            if d_sku in queue_skus or d_sku.upper() in deleted_skus_upper:
                continue
            s_idx_prior = disk_order_by_sku.get(d_sku, 0)
            sortable_entries.append(
                (
                    (s_idx_prior, _sku_sort_tuple(d_sku)),
                    dict(d_rec),
                    disk_items_meta.get(d_sku),
                    disk_geom_meta.get(d_sku),
                )
            )

        # 2. Include all `status='done'` SQLite rows, preserving concurrent user review edits on disk
        #    and strictly skipping tombstoned / user-deleted SKUs.
        man_exists_on_disk = man_path.is_file()
        for ir in done_rows:
            sku_s = str(ir["preassigned_sku"]).strip()
            if sku_s.upper() in deleted_skus_upper:
                continue
            s_idx = int(ir["scan_index"])
            src_key = str(ir["source_key"] or "").strip()
            if (
                man_exists_on_disk
                and src_key
                and processed_unit_map.get(src_key.lower()) == sku_s
                and sku_s not in disk_rows_by_sku
            ):
                # Already flushed previously and subsequently deleted from disk manifest by user
                continue
            if src_key:
                processed_unit_map[src_key.lower()] = sku_s

            db_rec_raw = json.loads(ir["manifest_row_json"] or "{}") if ir.get("manifest_row_json") else {}
            rec = {
                col: (_db.normalize_set_name(db_rec_raw.get(col, "")) if col == "Set" else str(db_rec_raw.get(col, "")))
                for col in manifest_cols
            }
            rec["SKU"] = sku_s
            if not rec.get("Source_Batch"):
                rec["Source_Batch"] = batch_name
            if not rec.get("Source_PDF") and src_key:
                rec["Source_PDF"] = src_key

            disk_r = disk_rows_by_sku.get(sku_s)
            disk_im_entry = disk_items_meta.get(sku_s)
            is_disk_manual = bool(
                (disk_r is not None and str(disk_r.get("Manual_Override") or "").strip().lower() in ("true", "1", "yes"))
                or (isinstance(disk_im_entry, dict) and bool(disk_im_entry.get("manual_override")))
            )
            is_explicit_pr_clear = bool(isinstance(disk_im_entry, dict) and disk_im_entry.get("explicit_print_run_cleared"))
            has_user_confirmed_sig = bool(
                disk_r is not None and "UserConfirmed" in str(disk_r.get("OCR_Signals") or "")
            )
            db_im = json.loads(ir["item_metadata_json"] or "{}") if ir.get("item_metadata_json") else {}
            db_gm = json.loads(ir["card_geometry_json"] or "{}") if ir.get("card_geometry_json") else {}
            if ir.get("phase_timings_json") and isinstance(db_im, dict) and "phase_timings" not in db_im:
                try:
                    db_im["phase_timings"] = json.loads(ir["phase_timings_json"])
                except Exception:
                    pass

            # Authoritative SQLite stack columns on `scan_card_items`
            if ir.get("stack_id"):
                rec["Stack_ID"] = str(ir["stack_id"])
            if ir.get("stack_role"):
                rec["Stack_Role"] = str(ir["stack_role"])
            if ir.get("stack_seq") is not None:
                rec["Stack_Seq"] = str(int(ir["stack_seq"] or 1))
            if ir.get("stack_count") is not None:
                rec["Stack_Count"] = str(int(ir["stack_count"] or 1))

            _stack_fields_set = {"Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"}
            disk_st_ts = float((disk_im_entry or {}).get("stack_updated_at") or 0.0) if isinstance(disk_im_entry, dict) else 0.0
            db_st_ts = float((db_im or {}).get("stack_updated_at") or 0.0) if isinstance(db_im, dict) else 0.0
            disk_stack_authoritative = bool(
                isinstance(disk_im_entry, dict)
                and (disk_st_ts > db_st_ts or bool(disk_im_entry.get("stack_detached")))
            )

            if disk_r is not None:
                for u_fld in _USER_EDITABLE_MANIFEST_FIELDS:
                    d_val = _db.normalize_set_name(disk_r.get(u_fld, "")) if u_fld == "Set" else str(disk_r.get(u_fld, ""))
                    db_val = _db.normalize_set_name(rec.get(u_fld, "")) if u_fld == "Set" else str(rec.get(u_fld, ""))
                    if d_val != db_val:
                        if u_fld in _stack_fields_set:
                            # Never let stale disk `"1"` / `"leader"` clobber updated SQLite stack assignments!
                            if disk_stack_authoritative and d_val != "":
                                rec[u_fld] = d_val
                        elif is_disk_manual or has_user_confirmed_sig or (u_fld == "Print_Run" and is_explicit_pr_clear) or d_val != "":
                            rec[u_fld] = d_val
                if has_user_confirmed_sig and "UserConfirmed" not in str(rec.get("OCR_Signals") or ""):
                    rec["OCR_Signals"] = str(disk_r.get("OCR_Signals") or "")
                # Preserve completed Stage-2 pre-grading columns on disk if Stage-1 flushed concurrently
                if str(disk_r.get("Stage2_Status") or "").strip() == "done" or (
                    str(disk_r.get("Est_PSA") or "").strip() and not str(rec.get("Est_PSA") or "").strip()
                ):
                    for s2_fld in (
                        "Est_Grade",
                        "Est_PSA",
                        "Est_BGS",
                        "Centering_LR",
                        "Centering_TB",
                        "Sub_Centering",
                        "Sub_Corners",
                        "Sub_Edges",
                        "Sub_Surface",
                        "Corners_File",
                        "Grading_Notes",
                        "Stage2_Status",
                    ):
                        d_s2 = str(disk_r.get(s2_fld, "") or "")
                        if d_s2:
                            rec[s2_fld] = d_s2

            if isinstance(disk_im_entry, dict):
                if (
                    is_disk_manual
                    or is_explicit_pr_clear
                    or disk_stack_authoritative
                    or disk_im_entry.get("fb_swap_reason") == "guided_review_swap"
                    or (
                        disk_im_entry.get("deferred_front_file")
                        and disk_im_entry.get("deferred_front_file") != db_im.get("deferred_front_file")
                    )
                ):
                    merged_im = dict(db_im)
                    merged_im.update(disk_im_entry)
                    if "phase_timings" in db_im and "phase_timings" not in disk_im_entry:
                        merged_im["phase_timings"] = db_im["phase_timings"]
                    db_im = merged_im
                    if isinstance(db_gm, dict):
                        db_gm.update(merged_im)

            sortable_entries.append(((s_idx, _sku_sort_tuple(sku_s)), rec, db_im, db_gm))

        for qr in mid_quarantined_rows:
            sk_q = str(qr.get("source_key") or "").strip().lower()
            if sk_q:
                processed_unit_map[sk_q] = "MULTIFEED_DELETED"

        # Strictly sort by `(scan_index, SKU)`!
        sortable_entries.sort(key=lambda entry: entry[0])

        # Prepare preserved manual overrides map (`keep_manual_overrides == True` on reprocess-from-scratch)
        b_cfg_flush = json.loads(b_dict.get("batch_config_json") or "{}")
        preserved_ov_raw = list(b_cfg_flush.get("preserved_manual_overrides") or [])
        ov_by_order: dict[int, dict[str, Any]] = {}
        ov_by_source: dict[str, dict[str, Any]] = {}
        ov_by_sku: dict[str, dict[str, Any]] = {}
        for ov_ent in preserved_ov_raw:
            if not isinstance(ov_ent, dict):
                continue
            so_k = int(ov_ent.get("scan_order") or 0)
            if so_k > 0:
                ov_by_order[so_k] = ov_ent
            sk_k = str(ov_ent.get("source_key") or "").strip().lower()
            if sk_k:
                ov_by_source[sk_k] = ov_ent
            sku_k = str(ov_ent.get("sku") or "").strip()
            if sku_k:
                ov_by_sku[sku_k] = ov_ent

        # Recompute deterministic stack-ordered `Scan_Order`, `queue_order`, and `Copy_Number`
        copy_tracker: dict[str, int] = {}
        sorted_manifest_rows: list[dict[str, str]] = []
        merged_items_meta: dict[str, dict[str, Any]] = dict(disk_items_meta)
        merged_geom_meta: dict[str, dict[str, Any]] = dict(disk_geom_meta)

        for seq_pos, ((s_idx, _), rec, im_dict, gm_dict) in enumerate(sortable_entries, 1):
            sku_s = str(rec.get("SKU") or "").strip()
            rec["Scan_Order"] = str(seq_pos)

            # Re-apply preserved manual overrides if this row wasn't already newly edited on disk
            already_disk_edited = sku_s in disk_rows_by_sku and str(disk_rows_by_sku[sku_s].get("Manual_Override") or "").strip().lower() in ("true", "1", "yes")
            src_pdf_key = str(rec.get("Source_PDF") or "").strip().lower()
            matched_ov = None
            if not already_disk_edited and preserved_ov_raw:
                matched_ov = (
                    ov_by_order.get(seq_pos)
                    or ov_by_order.get(int(s_idx) + 1)
                    or (ov_by_source.get(src_pdf_key) if src_pdf_key else None)
                    or ov_by_sku.get(sku_s)
                )
            if isinstance(matched_ov, dict):
                ov_row = matched_ov.get("row") if isinstance(matched_ov.get("row"), dict) else {}
                ov_meta = matched_ov.get("meta") if isinstance(matched_ov.get("meta"), dict) else {}
                for k_ov in (
                    "Set",
                    "Subset_Parallel",
                    "Card_Number",
                    "Player",
                    "Team",
                    "Print_Run",
                    "Attributes",
                    "Needs_Review",
                    "Review_Reason",
                    "Unknown_Card",
                    "Manual_Override",
                    "Centering_Manual_Override",
                ):
                    if k_ov in ov_row:
                        rec[k_ov] = str(ov_row[k_ov] or "")
                rec["Manual_Override"] = "True"
                if str(ov_row.get("Centering_Manual_Override") or "").strip().lower() in ("true", "1", "yes"):
                    rec["Centering_Manual_Override"] = "True"
                    for c_ov_col in (
                        "Centering_LR",
                        "Centering_TB",
                        "Sub_Centering",
                        "Est_PSA",
                        "Est_BGS",
                        "Est_Grade",
                    ):
                        if ov_row.get(c_ov_col):
                            rec[c_ov_col] = str(ov_row[c_ov_col])
                if isinstance(im_dict, dict):
                    im_dict = dict(im_dict)
                else:
                    im_dict = {}
                im_dict["manual_override"] = True
                if "explicit_print_run_cleared" in ov_meta:
                    im_dict["explicit_print_run_cleared"] = bool(ov_meta["explicit_print_run_cleared"])
                if str(rec.get("Centering_Manual_Override") or "").lower() == "true":
                    im_dict["centering_manual_override"] = True
                # Rebuild filenames with this row's `sku_s` so working files stay cleanly tied to `sku_s`
                try:
                    from Core.review_api_helpers import _sync_member_filenames_preserving_own_assets

                    _sync_member_filenames_preserving_own_assets(
                        out_dir,
                        rec,
                        im_dict,
                        set_name=str(rec.get("Set") or ""),
                        subset_name=str(rec.get("Subset_Parallel") or "Base"),
                        card_number=str(rec.get("Card_Number") or "0"),
                        player_name=str(rec.get("Player") or "Unknown Player"),
                    )
                except Exception:
                    pass
                # Restore saved diagnostics JSON onto the new diagnostics path if captured
                ov_diag = matched_ov.get("diagnostics")
                if isinstance(ov_diag, dict) and sku_s:
                    try:
                        from Core.review_api_helpers import _compute_live_diagnostics_path, _save_diag_fast

                        dp_new = _compute_live_diagnostics_path(
                            sku=sku_s,
                            target_type="batch",
                            batch_name=batch_name,
                            front_file=str(rec.get("Front_File") or ""),
                        )
                        ov_diag_cp = dict(ov_diag)
                        ov_diag_cp["sku"] = sku_s
                        _save_diag_fast(dp_new, ov_diag_cp)
                    except Exception:
                        pass

            rec["Set"] = _db.normalize_set_name(rec.get("Set", ""))

            set_nm = rec.get("Set", "")
            sub_nm = rec.get("Subset_Parallel", "Base") or "Base"
            cnum_clean = str(rec.get("Card_Number", "")).strip().lstrip("#")
            plr_nm = rec.get("Player", "")
            if set_nm and plr_nm:
                stem = build_card_image_stem(set_nm, sub_nm, cnum_clean, plr_nm)
                if stem not in copy_tracker:
                    inv_key = (
                        _db.norm(set_nm),
                        _db.canonical_subset_key(sub_nm, set_nm),
                        _db.norm(cnum_clean),
                        _db.norm(plr_nm),
                    )
                    copy_tracker[stem] = int(inv_copy_counts.get(inv_key, 0) or 0)
                copy_tracker[stem] += 1
                rec["Copy_Number"] = str(copy_tracker[stem])
            elif not str(rec.get("Copy_Number") or "").strip():
                rec["Copy_Number"] = "1"

            sorted_manifest_rows.append(rec)

            if isinstance(im_dict, dict) and sku_s:
                im_clean = dict(im_dict)
                im_clean["sku"] = sku_s
                im_clean["batch_name"] = batch_name
                im_clean["scan_index"] = int(s_idx)
                im_clean["queue_order"] = int(seq_pos)
                if rec.get("Stack_ID"):
                    im_clean["stack_id"] = str(rec["Stack_ID"])
                if rec.get("Stack_Role"):
                    im_clean["stack_role"] = str(rec["Stack_Role"])
                try:
                    im_clean["stack_seq"] = int(rec.get("Stack_Seq") or im_clean.get("stack_seq") or 1)
                except Exception:
                    im_clean["stack_seq"] = 1
                try:
                    im_clean["stack_count"] = int(rec.get("Stack_Count") or im_clean.get("stack_count") or 1)
                except Exception:
                    im_clean["stack_count"] = 1
                merged_items_meta[sku_s] = im_clean
                if isinstance(gm_dict, dict):
                    gm_clean = dict(gm_dict)
                    gm_clean["sku"] = sku_s
                    gm_clean["batch_name"] = batch_name
                    gm_clean["scan_index"] = int(s_idx)
                    gm_clean["queue_order"] = int(seq_pos)
                    merged_geom_meta[sku_s] = gm_clean

        if sorted_manifest_rows or (finalize_if_complete and (pending_cnt + claimed_cnt == 0)):
            out_df = pd.DataFrame(sorted_manifest_rows, columns=manifest_cols)
            if "Set" in out_df.columns and not out_df.empty:
                out_df["Set"] = out_df["Set"].map(_db.normalize_set_name)
            _atomic_write_csv_df(man_path, out_df, encoding="utf-8-sig")

        if processed_unit_map:
            _atomic_write_json(checkpoint_path, processed_unit_map)
        if merged_items_meta:
            _atomic_write_json(items_meta_path, merged_items_meta)
        if merged_geom_meta:
            _atomic_write_json(geom_manifest_path, merged_geom_meta)

        batch_status_out = str(b_dict.get("status") or "running")
        unlocked_now = False

        if finalize_if_complete and (pending_cnt + claimed_cnt == 0):
            # Re-check active count before writing final READY_FOR_REVIEW report & unlocking SQLite status LAST
            conn_chk = _open_queue_db(eff_db_path, ensure_schema=False)
            try:
                rem_pre = int(
                    conn_chk.execute(
                        "SELECT COUNT(*) FROM scan_card_items WHERE batch_name = ? AND status IN ('pending', 'claimed', 'stacked_member')",
                        (batch_name,),
                    ).fetchone()[0]
                    or 0
                )
            finally:
                conn_chk.close()

            if rem_pre == 0:
                b_cfg = json.loads(b_dict.get("batch_config_json") or "{}")
                pre_q_events = list(b_cfg.get("pre_quarantined_events") or [])
                mid_q_events = [
                    {
                        "source_key": r.get("source_key", ""),
                        "preassigned_sku": r.get("preassigned_sku", ""),
                        "reason": r.get("error_msg", "post_ocr_multifeed"),
                        "phase": "post_ocr",
                    }
                    for r in mid_quarantined_rows
                ]
                err_events = [
                    {
                        "source_key": r.get("source_key", ""),
                        "preassigned_sku": r.get("preassigned_sku", ""),
                        "error": r.get("error_msg", "card_processing_error"),
                    }
                    for r in error_rows
                ]
                total_q_cnt = int(b_dict.get("pre_quarantined_count") or 0) + len(mid_quarantined_rows)
                report_payload = {
                    "schema_version": 1,
                    "status": "READY_FOR_REVIEW",
                    "is_locked_by_scan_ingest": False,
                    "batch_name": batch_name,
                    "queue_order": int(b_dict.get("batting_order") or 1),
                    "batting_order": int(b_dict.get("batting_order") or 1),
                    "source_folder": str(b_dict.get("folder_path") or ""),
                    "output_folder": str(out_dir),
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "total_units": int(b_dict.get("total_cards") or len(item_rows)),
                    "processed_count": len(sorted_manifest_rows),
                    "done_cards": len(done_rows),
                    "pre_quarantined_count": int(b_dict.get("pre_quarantined_count") or 0),
                    "multifeeds_deleted": total_q_cnt,
                    "multifeeds": pre_q_events + mid_q_events,
                    "first_sku": str(b_dict.get("first_sku") or ""),
                    "last_sku": str(b_dict.get("last_sku") or ""),
                    "unit_counts": b_cfg.get("unit_counts") or {"png_pair": 0, "jpg_pair": 0, "pdf": 0},
                    "holder_counts": b_cfg.get("holder_counts") or {},
                    "holder_badges": b_cfg.get("holder_badges") or [],
                    "holder_mismatch_warning": str(b_cfg.get("holder_mismatch_warning") or ""),
                    "orphan_count": len(b_cfg.get("orphans") or []),
                    "orphans": b_cfg.get("orphans") or [],
                    "errors": err_events,
                }
                # 1. Write `ingest_report.json` & `batch_ingest_report.json` FIRST
                _atomic_write_json(out_dir / "ingest_report.json", report_payload)
                _atomic_write_json(out_dir / "batch_ingest_report.json", report_payload)

                # 2. Clear `.batch_processing.lock` & `.batch_worker.lock.json` SECOND
                _clear_queue_batch_lockfiles(out_dir)

                # 3. Transition `scan_batches.status = 'READY_FOR_REVIEW'` LAST inside BEGIN IMMEDIATE
                conn_fin = _open_queue_db(eff_db_path, ensure_schema=False)
                try:
                    _begin_immediate_with_retry(conn_fin)
                    try:
                        rem_active = int(
                            conn_fin.execute(
                                "SELECT COUNT(*) FROM scan_card_items WHERE batch_name = ? AND status IN ('pending', 'claimed', 'stacked_member')",
                                (batch_name,),
                            ).fetchone()[0]
                            or 0
                        )
                        if rem_active == 0:
                            fin_ts = time.time()
                            conn_fin.execute(
                                """
                                UPDATE scan_batches
                                SET status = 'READY_FOR_REVIEW',
                                    updated_at = ?,
                                    completed_at = COALESCE(completed_at, ?)
                                WHERE batch_name = ?
                                """,
                                (fin_ts, fin_ts, batch_name),
                            )
                            batch_status_out = "READY_FOR_REVIEW"
                            unlocked_now = True
                        else:
                            # Hot-append added items during flush -> re-stamp lockfile
                            _stamp_queue_batch_lockfile(batch_name, out_dir)
                        conn_fin.execute("COMMIT;")
                    except Exception:
                        try:
                            conn_fin.execute("ROLLBACK;")
                        except Exception:
                            pass
                        raise
                finally:
                    conn_fin.close()

        flush_result = {
            "ok": True,
            "batch_name": batch_name,
            "out_dir": str(out_dir),
            "status": batch_status_out,
            "is_locked_by_scan_ingest": not unlocked_now and (pending_cnt + claimed_cnt > 0),
            "rows_written": len(sorted_manifest_rows),
            "pending_cards": pending_cnt,
            "claimed_cards": claimed_cnt,
            "done_cards": len(done_rows),
            "quarantined_cards": int(b_dict.get("pre_quarantined_count") or 0) + len(mid_quarantined_rows),
            "error_cards": len(error_rows),
        }

    # Batch-wide Copy-Stack consolidation outside `.manifest_flush.lock` once Stage-1 drains
    if unlocked_now and len(sorted_manifest_rows) >= 2:
        try:
            from Core.copy_stacker import recompute_batch_copy_stacks

            restack_res = recompute_batch_copy_stacks(
                batch_name,
                respect_detached=True,
                skip_manual_override=True,
                batch_dir=out_dir,
                db_path=eff_db_path,
            )
            flush_result["stack_consolidation"] = restack_res
        except Exception:
            pass

    return flush_result


_LANE_PEEK_CACHE_LOCK = threading.RLock()
_LANE_PEEK_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}


_RO_URI_CACHE: dict[str, str] = {}


def _open_readonly_queue_db(eff_path: Path) -> sqlite3.Connection:
    conn: Optional[sqlite3.Connection] = None
    cand: Optional[sqlite3.Connection] = None
    try:
        p_key = str(eff_path)
        uri_str = _RO_URI_CACHE.get(p_key)
        if uri_str is None:
            uri_str = Path(os.path.abspath(str(eff_path))).as_uri() + "?mode=ro"
            if len(_RO_URI_CACHE) > 32:
                _RO_URI_CACHE.clear()
            _RO_URI_CACHE[p_key] = uri_str
        cand = sqlite3.connect(uri_str, uri=True, timeout=5.0, isolation_level=None)
        cand.execute("PRAGMA busy_timeout=5000;")
        cand.execute("PRAGMA query_only=ON;")
        conn = cand
    except Exception:
        if cand is not None:
            try:
                cand.close()
            except Exception:
                pass
        conn = sqlite3.connect(str(eff_path), timeout=5.0, isolation_level=None)
        _configure_sqlite_pragmas(conn)
        conn.execute("PRAGMA query_only=ON;")
    conn.row_factory = sqlite3.Row
    return conn


_LOGS_DIR_RESOLVE_CACHE: dict[tuple[str, str], Path] = {}


def _resolve_live_cli_logs_dir(eff_db_path: Path, cli_mod: Any) -> Optional[Path]:
    """
    Resolves `LOGS_DIR` for `job_state_<slot>.json` peeks without leaking host `C:\\Tabulas Card Hub\\Logs\\Logs`
    into `%TEMP%` sandbox/pytest runs when `cli.LOGS_DIR` was not monkeypatched.
    """
    raw_logs = Path(getattr(cli_mod, "LOGS_DIR", eff_db_path.parent))
    cache_k = (str(eff_db_path), str(raw_logs))
    hit = _LOGS_DIR_RESOLVE_CACHE.get(cache_k)
    if hit is not None:
        return hit
    eff_logs = raw_logs
    try:
        if _cfg._is_temp_override_path(eff_db_path) and not _cfg._is_temp_override_path(raw_logs):
            live_sys = _cfg.get_live_base_dir() / "Cache" / "System"
            eff_logs = live_sys if live_sys.exists() else eff_db_path.parent
    except Exception:
        eff_logs = raw_logs
    if len(_LOGS_DIR_RESOLVE_CACHE) > 32:
        _LOGS_DIR_RESOLVE_CACHE.clear()
    _LOGS_DIR_RESOLVE_CACHE[cache_k] = eff_logs
    return eff_logs


def _list_lane_state_files(logs_dir: Optional[Path]) -> set[str]:
    """Single `os.scandir` listing of `job_state_*.json` (replaces ~20 per-lane `stat()` probes)."""
    if logs_dir is None:
        return set()
    try:
        with os.scandir(logs_dir) as it:
            return {e.name for e in it if e.name.startswith("job_state_") and e.name.endswith(".json")}
    except OSError:
        return set()


def _peek_lane_state_fast(logs_dir: Path, lane_key: str) -> Optional[dict[str, Any]]:
    st_path = logs_dir / f"job_state_{lane_key}.json"
    try:
        st_stat = st_path.stat()
    except OSError:
        return None
    cache_k = str(st_path)
    sig = (int(st_stat.st_mtime_ns), int(st_stat.st_size))
    with _LANE_PEEK_CACHE_LOCK:
        cached = _LANE_PEEK_CACHE.get(cache_k)
        if cached is not None and (cached[0], cached[1]) == sig:
            return cached[2]
    try:
        data = json.loads(st_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            with _LANE_PEEK_CACHE_LOCK:
                if len(_LANE_PEEK_CACHE) > 64:
                    _LANE_PEEK_CACHE.clear()
                _LANE_PEEK_CACHE[cache_k] = (sig[0], sig[1], data)
            return data
    except Exception:
        pass
    return None


def _empty_stage1_worker_telemetry() -> dict[str, Any]:
    return {
        "slot": "slot_1",
        "worker_id": "",
        "lane": "",
        "title": "⚡ Stage-1 GPU ID Worker",
        "pid": 0,
        "status": "idle",
        "active_batch": "",
        "current_sku": "",
        "cards_done": 0,
        "cards_per_min": 0.0,
        "avg_sec_per_card": 0.0,
        "elapsed_sec": 0.0,
        "eta_sec": None,
        "log_file": "",
    }


def _empty_stage2_workers_telemetry() -> list[dict[str, Any]]:
    return [
        {
            "slot": slot,
            "worker_id": slot,
            "lane": slot,
            "worker_index": idx,
            "title": f"📐 Stage-2 CPU Pre-Grade Worker #{idx}",
            "pid": 0,
            "status": "idle",
            "active_batch": "",
            "batch_name": "",
            "batch": "",
            "current_sku": "",
            "subtitle": "",
            "claimed_at": 0.0,
            "cards_done": 0,
            "cards_per_min": 0.0,
            "avg_sec_per_card": 0.0,
            "elapsed_sec": 0.0,
            "eta_sec": None,
            "log_file": "",
        }
        for idx, slot in enumerate(STAGE2_POLISH_SLOTS, start=1)
    ]


def _query_live_worker_telemetry(
    conn: sqlite3.Connection,
    eff_db_path: Path,
    *,
    tot_done: int,
    tot_remaining_s1: int,
    sum_s1_total_s: float,
    first_s1_ts: float,
    last_s1_ts: float,
    tot_s2_pending: int,
    tot_s2_active: int,
    tot_s2_done: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], float, float, Optional[float]]:
    now_ts = time.time()
    s1_tel = _empty_stage1_worker_telemetry()

    # 1. Stage-1 throughput & active claimed card
    avg_s1 = 0.0
    if tot_done > 0 and sum_s1_total_s > 0.0005:
        avg_s1 = sum_s1_total_s / float(tot_done)
    elif tot_done > 0 and first_s1_ts > 0.0 and last_s1_ts >= first_s1_ts:
        span_s1 = max(0.001, last_s1_ts - first_s1_ts)
        avg_s1 = span_s1 / float(tot_done)

    cpm_s1 = round(60.0 / avg_s1, 2) if avg_s1 > 0.0 else 0.0
    eta_s1: Optional[float] = (
        0.0
        if tot_remaining_s1 <= 0
        else (round(tot_remaining_s1 * avg_s1, 1) if avg_s1 > 0.0 else None)
    )

    cur_s1 = None
    if tot_remaining_s1 > 0:
        try:
            cur_s1 = conn.execute(
                """
                SELECT batch_name, preassigned_sku, worker_id, worker_pid, claimed_at
                FROM scan_card_items
                WHERE status = 'claimed'
                ORDER BY batting_order ASC, scan_index ASC
                LIMIT 1
                """
            ).fetchone()
        except Exception:
            cur_s1 = None

    if cur_s1 is not None:
        wid_s1 = str(cur_s1["worker_id"] or "slot_1")
        s1_tel.update(
            {
                "slot": wid_s1.split(":", 1)[0],
                "worker_id": wid_s1,
                "lane": wid_s1.split(":", 1)[0],
                "pid": int(cur_s1["worker_pid"] or 0),
                "status": "running",
                "active_batch": str(cur_s1["batch_name"] or ""),
                "current_sku": str(cur_s1["preassigned_sku"] or ""),
                "elapsed_sec": round(max(0.0, now_ts - float(first_s1_ts or cur_s1["claimed_at"] or now_ts)), 1),
            }
        )
    elif first_s1_ts > 0.0:
        end_ref = last_s1_ts if (tot_remaining_s1 <= 0 and last_s1_ts >= first_s1_ts) else now_ts
        s1_tel["elapsed_sec"] = round(max(0.0, end_ref - first_s1_ts), 1)
        s1_tel["status"] = "running" if tot_remaining_s1 > 0 else "idle"

    s1_tel["cards_done"] = int(tot_done)
    s1_tel["avg_sec_per_card"] = round(avg_s1, 3) if avg_s1 > 0.0 else 0.0
    s1_tel["cards_per_min"] = cpm_s1
    s1_tel["eta_sec"] = eta_s1

    # 2. Stage-2 workers & throughput
    s2_workers = _empty_stage2_workers_telemetry()
    s2_by_slot: dict[str, dict[str, Any]] = {w["slot"]: w for w in s2_workers}

    avg_s2_all = 0.0
    chk_s2 = None
    if tot_s2_active > 0 or tot_s2_done > 0:
        try:
            chk_s2 = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='stage2_polish_queue'"
            ).fetchone()
        except Exception:
            chk_s2 = None

    if chk_s2 is not None:
        try:
            s2_cols = {
                str(r[1]).strip().lower()
                for r in conn.execute("PRAGMA table_info(stage2_polish_queue)").fetchall()
            }
            has_claimed_by = "claimed_by" in s2_cols
            has_batch_or_set = "batch_or_set" in s2_cols
            has_worker_id = "worker_id" in s2_cols
            has_worker_pid = "worker_pid" in s2_cols
            has_claimed_at = "claimed_at" in s2_cols
            has_completed_at = "completed_at" in s2_cols
            has_enqueued_at = "enqueued_at" in s2_cols

            owner_expr = (
                "COALESCE(NULLIF(TRIM(claimed_by), ''), TRIM(worker_id))"
                if (has_claimed_by and has_worker_id)
                else ("TRIM(claimed_by)" if has_claimed_by else ("TRIM(worker_id)" if has_worker_id else "''"))
            )
            bos_sel = "batch_or_set" if has_batch_or_set else "'' AS batch_or_set"
            pid_sel = "worker_pid" if has_worker_pid else "0 AS worker_pid"
            cat_sel = "claimed_at" if has_claimed_at else "0.0 AS claimed_at"
            wid_sel = f"{owner_expr} AS lane_owner"

            claimed_skus_by_lane: dict[str, str] = {}
            if tot_s2_active > 0:
                for slot_p in STAGE2_POLISH_SLOTS:
                    r_c = conn.execute(
                        f"""
                        SELECT rowid AS _pk_id, {wid_sel}, {pid_sel}, batch_name, {bos_sel}, sku, {cat_sel}
                        FROM stage2_polish_queue
                        WHERE status = 'claimed'
                          AND (
                            {owner_expr} = ?
                            OR {owner_expr} LIKE ?
                          )
                        ORDER BY {cat_sel.split(' AS ')[0]} DESC, rowid DESC
                        LIMIT 1
                        """,
                        (slot_p, f"{slot_p}:%"),
                    ).fetchone()
                    if r_c is None:
                        continue
                    pid_c = int(r_c["worker_pid"] or 0)
                    if pid_c > 0 and not _is_worker_pid_alive(pid_c):
                        continue
                    w_ent = s2_by_slot[slot_p]
                    sku_val = str(r_c["sku"] or "").strip()
                    bn_val = str(r_c["batch_name"] or r_c["batch_or_set"] or "").strip()
                    w_ent["worker_id"] = slot_p
                    w_ent["lane"] = slot_p
                    w_ent["slot"] = slot_p
                    w_ent["pid"] = pid_c
                    w_ent["status"] = "running"
                    w_ent["active_batch"] = bn_val
                    w_ent["batch_name"] = bn_val
                    w_ent["batch"] = bn_val
                    w_ent["current_sku"] = sku_val
                    w_ent["subtitle"] = f"Grading SKU {sku_val}" if sku_val else ""
                    w_ent["claimed_at"] = float(r_c["claimed_at"] or 0.0)
                    if r_c["claimed_at"]:
                        w_ent["elapsed_sec"] = round(max(0.0, now_ts - float(r_c["claimed_at"])), 1)
                    if sku_val:
                        claimed_skus_by_lane[slot_p] = sku_val

            if tot_s2_done > 0 and has_completed_at and has_claimed_at and has_enqueued_at:
                stats_s2 = conn.execute(
                    f"""
                    SELECT
                        {owner_expr} AS lane_owner,
                        MAX({pid_sel.split(' AS ')[0]}) AS last_pid,
                        COUNT(*) AS done_cnt,
                        MIN(COALESCE(claimed_at, enqueued_at)) AS min_ts,
                        MAX(completed_at) AS max_ts,
                        AVG(
                            CASE
                                WHEN completed_at IS NOT NULL AND claimed_at IS NOT NULL AND completed_at >= claimed_at
                                THEN (completed_at - claimed_at)
                                ELSE NULL
                            END
                        ) AS avg_dur
                    FROM stage2_polish_queue
                    WHERE status = 'done'
                    GROUP BY COALESCE(NULLIF({owner_expr}, ''), 'slot_polish_1')
                    """
                ).fetchall()
                dur_weighted_sum = 0.0
                dur_cnt_sum = 0
                for st_r in stats_s2:
                    wid_st = str(st_r["lane_owner"] or "")
                    slot_st = wid_st.split(":", 1)[0].strip() if wid_st else ""
                    if slot_st not in s2_by_slot:
                        continue
                    w_ent = s2_by_slot[slot_st]
                    d_cnt = int(st_r["done_cnt"] or 0)
                    w_ent["cards_done"] = int(w_ent.get("cards_done", 0)) + d_cnt
                    if not w_ent["pid"] and st_r["last_pid"]:
                        w_ent["pid"] = int(st_r["last_pid"] or 0)
                    a_dur = float(st_r["avg_dur"] or 0.0)
                    if a_dur <= 0.0 and d_cnt > 0 and st_r["min_ts"] and st_r["max_ts"] and float(st_r["max_ts"]) > float(st_r["min_ts"]):
                        a_dur = (float(st_r["max_ts"]) - float(st_r["min_ts"])) / float(d_cnt)
                    if a_dur > 0.0:
                        w_ent["avg_sec_per_card"] = round(a_dur, 3)
                        w_ent["cards_per_min"] = round(60.0 / a_dur, 2)
                        dur_weighted_sum += a_dur * d_cnt
                        dur_cnt_sum += d_cnt
                if dur_cnt_sum > 0:
                    avg_s2_all = dur_weighted_sum / float(dur_cnt_sum)
        except Exception:
            claimed_skus_by_lane = {}
    else:
        claimed_skus_by_lane = {}

    # 3. Fast (<0.1ms) mtime-cached peek at `job_state_<slot>.json` when viewing live DB (zero Win32 overhead)
    try:
        cli_mod = sys.modules.get("cli")
        default_live_db = resolve_queue_db_path(None)
        if cli_mod is not None and str(eff_db_path).lower() == str(default_live_db).lower():
            logs_dir_p = _resolve_live_cli_logs_dir(eff_db_path, cli_mod)
            proc_lanes = getattr(cli_mod, "PROCESS_LANES", {}) or {}
            present_state_files = _list_lane_state_files(logs_dir_p)
            if present_state_files:
                for lk in proc_lanes.keys():
                    if str(lk).startswith("slot_polish_"):
                        continue
                    if f"job_state_{lk}.json" not in present_state_files:
                        continue
                    st_l = _peek_lane_state_fast(logs_dir_p, str(lk))
                    if st_l and st_l.get("status") in ("RUNNING", "PAUSED") and str(st_l.get("job_type") or "") == "scan_ingest":
                        s1_tel["lane"] = str(lk)
                        s1_tel["slot"] = str(lk)
                        if not s1_tel["worker_id"]:
                            s1_tel["worker_id"] = str(lk)
                        if int(st_l.get("pid") or 0) > 0:
                            s1_tel["pid"] = int(st_l["pid"])
                        s1_tel["status"] = "paused" if st_l.get("status") == "PAUSED" else "running"
                        s1_tel["elapsed_sec"] = round(float(st_l.get("active_elapsed_seconds") or s1_tel["elapsed_sec"] or 0.0), 1)
                        s1_tel["log_file"] = str(st_l.get("run_log_file") or st_l.get("log_file") or "")
                        ef_l = st_l.get("extra_fields") if isinstance(st_l.get("extra_fields"), dict) else {}
                        if not s1_tel["active_batch"] and ef_l.get("batch_name"):
                            s1_tel["active_batch"] = str(ef_l["batch_name"])
                        break

                for slot_p in STAGE2_POLISH_SLOTS:
                    if f"job_state_{slot_p}.json" not in present_state_files:
                        continue
                    st_p = _peek_lane_state_fast(logs_dir_p, slot_p)
                    w_ent = s2_by_slot.get(slot_p)
                    if st_p is None or w_ent is None:
                        continue
                    if st_p.get("status") in ("RUNNING", "PAUSED") and str(st_p.get("job_type") or "") == "stage2_polish":
                        if int(st_p.get("pid") or 0) > 0:
                            w_ent["pid"] = int(st_p["pid"])
                        w_ent["status"] = "paused" if st_p.get("status") == "PAUSED" else "running"
                        w_ent["elapsed_sec"] = round(float(st_p.get("active_elapsed_seconds") or w_ent["elapsed_sec"] or 0.0), 1)
                        w_ent["log_file"] = str(st_p.get("run_log_file") or st_p.get("log_file") or "")
                        ef_p = st_p.get("extra_fields") if isinstance(st_p.get("extra_fields"), dict) else {}
                        st_bn = str(st_p.get("batch_name") or st_p.get("batch") or ef_p.get("batch_name") or "").strip()
                        st_sku = str(st_p.get("current_sku") or ef_p.get("current_sku") or "").strip()
                        st_cpm = st_p.get("cards_per_min") or ef_p.get("cards_per_min")
                        other_claimed_skus = {v for k_o, v in claimed_skus_by_lane.items() if k_o != slot_p and v}
                        if not w_ent["active_batch"] and st_bn:
                            w_ent["active_batch"] = st_bn
                            w_ent["batch_name"] = st_bn
                            w_ent["batch"] = st_bn
                        if not w_ent["current_sku"] and st_sku and st_sku not in other_claimed_skus:
                            w_ent["current_sku"] = st_sku
                            w_ent["subtitle"] = f"Grading SKU {st_sku}"
                        if not w_ent["cards_per_min"] and st_cpm:
                            w_ent["cards_per_min"] = float(st_cpm)
    except Exception:
        pass

    active_s2_cnt = max(1, sum(1 for w in s2_workers if w["status"] == "running"))
    s2_rem = tot_s2_pending + tot_s2_active
    s2_cpm_total = round(sum(float(w.get("cards_per_min") or 0.0) for w in s2_workers if w["status"] == "running"), 2)
    if s2_cpm_total <= 0.0 and avg_s2_all > 0.0:
        s2_cpm_total = round((60.0 / avg_s2_all) * min(MAX_STAGE2_POLISH_WORKERS, active_s2_cnt), 2)
    s2_eta: Optional[float] = (
        0.0
        if s2_rem <= 0
        else (round((s2_rem / s2_cpm_total) * 60.0, 1) if s2_cpm_total > 0.0 else None)
    )
    for w in s2_workers:
        w["eta_sec"] = s2_eta if w["status"] == "running" else (0.0 if s2_rem <= 0 else None)

    return s1_tel, s2_workers, avg_s1, s2_cpm_total, s2_eta


# ==============================================================================
# 8. FAST (<2ms) QUEUE SUMMARY, LIVE PID CROSS-CHECK & RESUME/PAUSE/RESET
# ==============================================================================
def _inspect_and_release_dead_claims(
    eff_db_path: Path,
    *,
    readonly_conn: Optional[sqlite3.Connection] = None,
) -> dict[str, Any]:
    """
    Cross-checks claimed rows in `scan_card_items` and `stage2_polish_queue` against
    actual live OS PIDs and Hub Task Monitor job states. Releases any dead-PID `'claimed'`
    rows back to `'pending'` immediately so post-restart queues never appear stuck.
    """
    live_s1_wids: set[str] = set()
    live_s2_wids: set[str] = set()
    dead_s1_ids: list[int] = []
    dead_s2_ids: list[int] = []
    pid_alive_cache: dict[int, bool] = {}

    def _pid_alive(pid_val: Any) -> bool:
        try:
            p_i = int(pid_val or 0)
        except Exception:
            return False
        if p_i <= 0:
            return False
        if p_i not in pid_alive_cache:
            pid_alive_cache[p_i] = _is_worker_pid_alive(p_i)
        return pid_alive_cache[p_i]

    owns_conn_ro = readonly_conn is None
    conn_ro = readonly_conn if readonly_conn is not None else _open_readonly_queue_db(eff_db_path)
    try:
        try:
            s1_claimed = conn_ro.execute(
                "SELECT item_id, worker_id, worker_pid FROM scan_card_items WHERE status = 'claimed'"
            ).fetchall()
            for r in s1_claimed:
                if _pid_alive(r["worker_pid"]):
                    wid = str(r["worker_id"] or "").strip() or "slot_1"
                    live_s1_wids.add(wid)
                else:
                    dead_s1_ids.append(int(r["item_id"]))
        except Exception:
            pass

        try:
            s2_cols_live = {
                str(r[1]).strip().lower()
                for r in conn_ro.execute("PRAGMA table_info(stage2_polish_queue)").fetchall()
            }
            if s2_cols_live:
                owner_sel = (
                    "COALESCE(NULLIF(TRIM(claimed_by), ''), TRIM(worker_id)) AS owner_wid"
                    if ("claimed_by" in s2_cols_live and "worker_id" in s2_cols_live)
                    else ("TRIM(claimed_by) AS owner_wid" if "claimed_by" in s2_cols_live else ("TRIM(worker_id) AS owner_wid" if "worker_id" in s2_cols_live else "'' AS owner_wid"))
                )
                pid_sel_live = "worker_pid" if "worker_pid" in s2_cols_live else "0 AS worker_pid"
                s2_claimed = conn_ro.execute(
                    f"SELECT rowid AS _pk_id, {owner_sel}, {pid_sel_live} FROM stage2_polish_queue WHERE status = 'claimed'"
                ).fetchall()
                for r in s2_claimed:
                    if _pid_alive(r["worker_pid"]):
                        wid = str(r["owner_wid"] or "").strip() or "slot_polish_1"
                        live_s2_wids.add(wid.split(":", 1)[0])
                    else:
                        dead_s2_ids.append(int(r["_pk_id"]))
        except Exception:
            pass
    finally:
        if owns_conn_ro:
            conn_ro.close()

    released_s1 = 0
    released_s2 = 0
    if dead_s1_ids or dead_s2_ids:
        try:
            conn_rw = _open_queue_db(eff_db_path, ensure_schema=False)
            try:
                _begin_immediate_with_retry(conn_rw)
                if dead_s1_ids:
                    ph1 = ",".join("?" for _ in dead_s1_ids)
                    cur1 = conn_rw.execute(
                        f"""
                        UPDATE scan_card_items
                        SET status = 'pending',
                            worker_id = NULL,
                            worker_pid = NULL,
                            claimed_at = NULL,
                            heartbeat_at = NULL
                        WHERE status = 'claimed' AND item_id IN ({ph1})
                        """,
                        dead_s1_ids,
                    )
                    released_s1 = int(cur1.rowcount or 0)
                if dead_s2_ids:
                    ph2 = ",".join("?" for _ in dead_s2_ids)
                    s2_cols_rw = {
                        str(r[1]).strip().lower()
                        for r in conn_rw.execute("PRAGMA table_info(stage2_polish_queue)").fetchall()
                    }
                    set_parts = ["status = 'pending'"]
                    if "claimed_by" in s2_cols_rw:
                        set_parts.append("claimed_by = NULL")
                    if "worker_id" in s2_cols_rw:
                        set_parts.append("worker_id = NULL")
                    if "worker_pid" in s2_cols_rw:
                        set_parts.append("worker_pid = NULL")
                    if "claimed_at" in s2_cols_rw:
                        set_parts.append("claimed_at = NULL")
                    cur2 = conn_rw.execute(
                        f"""
                        UPDATE stage2_polish_queue
                        SET {', '.join(set_parts)}
                        WHERE status = 'claimed' AND rowid IN ({ph2})
                        """,
                        dead_s2_ids,
                    )
                    released_s2 = int(cur2.rowcount or 0)
                conn_rw.execute("COMMIT;")
            except Exception:
                try:
                    conn_rw.execute("ROLLBACK;")
                except Exception:
                    pass
            finally:
                conn_rw.close()
        except Exception:
            pass

    # Cross-check Hub Task Monitor lanes (`slot_1..8` / `slot_id` and `slot_polish_*`) when viewing live DB
    tm_s1_running: set[str] = set()
    tm_s2_running: set[str] = set()
    tm_paused = False
    try:
        cli_mod = sys.modules.get("cli")
        default_live_db = resolve_queue_db_path(None)
        if cli_mod is not None and str(eff_db_path).lower() == str(default_live_db).lower():
            logs_dir_p = _resolve_live_cli_logs_dir(eff_db_path, cli_mod)
            proc_lanes = getattr(cli_mod, "PROCESS_LANES", {}) or {}
            get_pause_fn = getattr(cli_mod, "get_lane_pause_file", None)
            present_state_files = _list_lane_state_files(logs_dir_p)
            if present_state_files:
                for lk in proc_lanes.keys():
                    lk_s = str(lk)
                    if f"job_state_{lk_s}.json" not in present_state_files:
                        continue
                    st_l = _peek_lane_state_fast(logs_dir_p, lk_s)
                    if not st_l:
                        continue
                    st_status = str(st_l.get("status") or "").strip().upper()
                    jt = str(st_l.get("job_type") or "").strip()
                    pid_l = int(st_l.get("pid") or 0)
                    is_paused_l = st_status == "PAUSED" or (callable(get_pause_fn) and Path(get_pause_fn(lk_s)).exists())
                    if jt == "scan_ingest":
                        if is_paused_l and _pid_alive(pid_l):
                            tm_paused = True
                        elif st_status == "RUNNING" and _pid_alive(pid_l):
                            tm_s1_running.add(lk_s)
                    elif jt == "stage2_polish":
                        if is_paused_l and _pid_alive(pid_l):
                            tm_paused = True
                        elif st_status == "RUNNING" and _pid_alive(pid_l):
                            tm_s2_running.add(lk_s)
    except Exception:
        pass

    # Also check in-process Stage-2 threads
    db_key = _db_state_key(eff_db_path)
    with _STAGE2_LOCK:
        inproc_s2 = {
            s
            for s in STAGE2_POLISH_SLOTS
            if (_STAGE2_THREADS.get((db_key, s)) is not None and _STAGE2_THREADS[(db_key, s)].is_alive())
        }

    pause_flag_set = _is_queue_pause_flag_set(eff_db_path, readonly_conn=readonly_conn) or tm_paused
    if pause_flag_set:
        live_s1_count = 0
        live_s2_count = 0
    else:
        live_s1_count = len(live_s1_wids | tm_s1_running)
        live_s2_count = len(live_s2_wids | tm_s2_running | inproc_s2)

    return {
        "live_s1_workers": live_s1_count,
        "live_s2_workers": live_s2_count,
        "live_s1_worker_ids": sorted(live_s1_wids | tm_s1_running) if not pause_flag_set else [],
        "pause_flag_set": pause_flag_set,
        "released_s1": released_s1,
        "released_s2": released_s2,
    }


def get_active_queue_summary(db_path: Optional[Path] = None) -> dict[str, Any]:
    """
    Fast (`<2ms`) read-only summary of global scan queue progress across all staged/running/completed batches,
    augmented with live `staging_progress`, per-worker Stage-1/Stage-2 telemetry, and per-batch T1/T2/Flagged/Multifeed
    quality breakdowns. Never creates directories or DB files if the queue DB has not been initialized yet.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    staging_prog = get_staging_progress(eff_db_path)
    is_staging_now = bool(staging_prog.get("is_staging", False))
    pending_staging_specs = _get_pending_staging_specs_for_db(eff_db_path) if is_staging_now else []

    def _build_empty_or_staging_only() -> dict[str, Any]:
        synth_batches: list[dict[str, Any]] = []
        if is_staging_now and pending_staging_specs:
            for sp in sorted(
                pending_staging_specs,
                key=lambda x: (int(x.get("batting_order") or 1), str(x.get("batch_name") or "").lower()),
            ):
                synth_batches.append(
                    {
                        "batch_name": str(sp["batch_name"]),
                        "batting_order": int(sp.get("batting_order") or 1),
                        "status": "staging",
                        "total_cards": int(sp.get("estimated_cards") or 0),
                        "completed_cards": 0,
                        "done_cards": 0,
                        "quarantined_cards": 0,
                        "multifeeds_quarantined": 0,
                        "error_cards": 0,
                        "pending_cards": 0,
                        "claimed_cards": 0,
                        "t1_locked": 0,
                        "t2_visual": 0,
                        "flagged_review": 0,
                        "stage1_done": 0,
                        "stage2_done": 0,
                        "stage2_completed": 0,
                        "stage2_total": 0,
                        "stage2_failed": 0,
                        "stage2_pending": 0,
                        "stage2_active": 0,
                        "started_at": None,
                        "elapsed_sec": 0.0,
                        "eta_sec": None,
                        "active_workers": 0,
                        "worker_ids": [],
                        "is_locked_by_scan_ingest": True,
                        "first_sku": "",
                        "last_sku": "",
                    }
                )
        return {
            "is_running": bool(is_staging_now),
            "is_staging": bool(is_staging_now),
            "queue_state": "staging" if is_staging_now else "idle",
            "can_resume": False,
            "is_paused": bool(_is_queue_pause_flag_set(eff_db_path)),
            "remaining_cards": 0,
            "stage2_remaining": 0,
            "stage2_unqueued_confirmed": 0,
            "staging_progress": staging_prog,
            "total_cards": 0,
            "completed_cards": 0,
            "done_cards": 0,
            "quarantined_cards": 0,
            "multifeeds_quarantined": 0,
            "error_cards": 0,
            "pending_cards": 0,
            "claimed_cards": 0,
            "t1_locked": 0,
            "t2_visual": 0,
            "flagged_review": 0,
            "active_workers": 0,
            "worker_ids": [],
            "stage1_worker": _empty_stage1_worker_telemetry(),
            "stage2_workers": _empty_stage2_workers_telemetry(),
            "stage2_queued": 0,
            "stage2_in_progress": 0,
            "stage2_completed": 0,
            "stage2_total": 0,
            "stage2_failed": 0,
            "stage2_active_workers": 0,
            "stage2_cards_per_min": 0.0,
            "stage2_eta_sec": None,
            "max_id_workers": MAX_CONCURRENT_ID_WORKERS,
            "max_stage2_workers": MAX_STAGE2_POLISH_WORKERS,
            "per_batch_progress": synth_batches,
        }

    if not eff_db_path.is_file():
        return _build_empty_or_staging_only()

    try:
        conn = _open_readonly_queue_db(eff_db_path)
    except Exception:
        return _build_empty_or_staging_only()

    now_ts = time.time()
    try:
        try:
            liveness_info = _inspect_and_release_dead_claims(eff_db_path, readonly_conn=conn)
        except Exception:
            liveness_info = {
                "live_s1_workers": 0,
                "live_s2_workers": 0,
                "live_s1_worker_ids": [],
                "pause_flag_set": _is_queue_pause_flag_set(eff_db_path, readonly_conn=conn),
                "released_s1": 0,
                "released_s2": 0,
            }
        rows = conn.execute(
            """
            WITH item_raw AS (
                SELECT
                    batch_name,
                    status,
                    worker_id,
                    preassigned_sku,
                    claimed_at,
                    completed_at,
                    CASE WHEN status = 'done' AND json_valid(manifest_row_json) THEN manifest_row_json ELSE NULL END AS m_json,
                    CASE WHEN status = 'done' AND json_valid(phase_timings_json) THEN phase_timings_json ELSE NULL END AS t_json
                FROM scan_card_items
            ),
            item_parsed AS (
                SELECT
                    batch_name,
                    status,
                    worker_id,
                    preassigned_sku,
                    m_json,
                    claimed_at,
                    completed_at,
                    CASE WHEN m_json IS NOT NULL THEN LOWER(TRIM(COALESCE(json_extract(m_json, '$.Needs_Review'), ''))) ELSE '' END AS rev_low,
                    CASE WHEN m_json IS NOT NULL THEN COALESCE(json_extract(m_json, '$.OCR_Signals'), '') ELSE '' END AS sig_txt,
                    CASE WHEN t_json IS NOT NULL THEN COALESCE(CAST(json_extract(t_json, '$.total_s') AS REAL), 0.0) ELSE 0.0 END AS card_s
                FROM item_raw
            )
            SELECT
                b.batch_id,
                b.batch_name,
                b.batting_order,
                b.status,
                b.total_cards,
                b.pre_quarantined_count,
                b.first_sku,
                b.last_sku,
                b.created_at,
                b.updated_at,
                b.completed_at,
                COALESCE(SUM(CASE WHEN i.status IN ('pending', 'stacked_member') THEN 1 ELSE 0 END), 0) AS pending_cards,
                COALESCE(SUM(CASE WHEN i.status = 'claimed' THEN 1 ELSE 0 END), 0) AS claimed_cards,
                COALESCE(SUM(CASE WHEN i.status = 'done' THEN 1 ELSE 0 END), 0) AS done_cards,
                COALESCE(SUM(CASE WHEN i.status = 'quarantined_multifeed' THEN 1 ELSE 0 END), 0) AS mid_quarantined_cards,
                COALESCE(SUM(CASE WHEN i.status = 'error' THEN 1 ELSE 0 END), 0) AS error_cards,
                COALESCE(SUM(CASE WHEN i.status = 'done' AND i.rev_low IN ('true', '1', 'yes') THEN 1 ELSE 0 END), 0) AS flagged_review,
                COALESCE(SUM(CASE
                    WHEN i.status = 'done'
                     AND i.rev_low NOT IN ('true', '1', 'yes')
                     AND (i.sig_txt LIKE '%T2_%' OR i.sig_txt LIKE '%T4_%' OR i.sig_txt LIKE '%Visual%')
                    THEN 1 ELSE 0 END), 0) AS t2_visual,
                COALESCE(SUM(CASE
                    WHEN i.status = 'done'
                     AND i.rev_low NOT IN ('true', '1', 'yes')
                     AND i.sig_txt NOT LIKE '%T2_%'
                     AND i.sig_txt NOT LIKE '%T4_%'
                     AND i.sig_txt NOT LIKE '%Visual%'
                    THEN 1 ELSE 0 END), 0) AS t1_locked,
                MIN(COALESCE(i.claimed_at, i.completed_at)) AS first_item_ts,
                MAX(i.completed_at) AS last_item_done_ts,
                COALESCE(SUM(i.card_s), 0.0) AS sum_card_total_s,
                GROUP_CONCAT(DISTINCT CASE WHEN i.status = 'claimed' THEN i.worker_id ELSE NULL END) AS claimed_workers,
                GROUP_CONCAT(
                    CASE
                        WHEN i.status = 'done'
                         AND i.m_json IS NOT NULL
                         AND i.rev_low NOT IN ('true', '1', 'yes')
                         AND LOWER(TRIM(COALESCE(json_extract(i.m_json, '$.Is_Graded'), 'false'))) != 'true'
                         AND TRIM(COALESCE(json_extract(i.m_json, '$.Est_PSA'), '')) = ''
                         AND LOWER(TRIM(COALESCE(json_extract(i.m_json, '$.Stage2_Status'), ''))) != 'done'
                        THEN COALESCE(NULLIF(TRIM(i.preassigned_sku), ''), TRIM(COALESCE(json_extract(i.m_json, '$.SKU'), '')))
                        ELSE NULL
                    END
                ) AS unq_cand_skus
            FROM scan_batches b
            LEFT JOIN item_parsed i ON i.batch_name = b.batch_name
            GROUP BY b.batch_id
            ORDER BY b.batting_order ASC, b.batch_id ASC
            """
        ).fetchall()
        s2_map = _query_stage2_progress(conn)

        s2_by_alias: dict[str, dict[str, int]] = {}
        for raw_s2_bn, s2_vals in s2_map.items():
            a_key = _normalize_batch_alias_key(raw_s2_bn) or str(raw_s2_bn)
            agg = s2_by_alias.setdefault(
                a_key,
                {
                    "stage2_total": 0,
                    "stage2_completed": 0,
                    "stage2_failed": 0,
                    "stage2_pending": 0,
                    "stage2_active": 0,
                },
            )
            for k_s2 in ("stage2_total", "stage2_completed", "stage2_failed", "stage2_pending", "stage2_active"):
                agg[k_s2] += int(s2_vals.get(k_s2) or 0)

        s2_unqueued_by_alias: dict[str, int] = {}
        if any(r["unq_cand_skus"] for r in rows):
            try:
                s2_queued_pairs: set[tuple[str, str]] = set()
                try:
                    for s2_r in conn.execute("SELECT batch_name, sku FROM stage2_polish_queue").fetchall():
                        s2_al = _normalize_batch_alias_key(s2_r["batch_name"])
                        s2_sk = str(s2_r["sku"] or "").strip()
                        if s2_al and s2_sk:
                            s2_queued_pairs.add((s2_al, s2_sk))
                except Exception:
                    pass
                for r in rows:
                    raw_cands = str(r["unq_cand_skus"] or "").strip()
                    if not raw_cands:
                        continue
                    u_key = _normalize_batch_alias_key(r["batch_name"])
                    if not u_key:
                        continue
                    for u_sku in raw_cands.split(","):
                        sk_clean = u_sku.strip()
                        if sk_clean and (not s2_queued_pairs or (u_key, sk_clean) not in s2_queued_pairs):
                            s2_unqueued_by_alias[u_key] = s2_unqueued_by_alias.get(u_key, 0) + 1
            except Exception:
                s2_unqueued_by_alias = {}

        active_rows_pre = []
        for r in rows:
            p_pre = int(r["pending_cards"] or 0) + int(r["claimed_cards"] or 0)
            r_alias = _normalize_batch_alias_key(r["batch_name"])
            s2_pre = s2_by_alias.get(r_alias) or {}
            s2_rem_pre = int(s2_pre.get("stage2_pending") or 0) + int(s2_pre.get("stage2_active") or 0)
            s2_unq_pre = int(s2_unqueued_by_alias.get(r_alias) or 0) if r_alias else 0
            st_pre = str(r["status"] or "staged").strip().upper()
            is_hist_done = (
                st_pre in ("READY_FOR_REVIEW", "COMPLETED", "DONE", "CANCELLED", "CLEARED")
                and p_pre == 0
                and s2_rem_pre == 0
                and s2_unq_pre == 0
            )
            if not is_hist_done:
                active_rows_pre.append(r)

        tot_done_pre = sum(int(r["done_cards"] or 0) for r in active_rows_pre)
        tot_rem_pre = sum(int(r["pending_cards"] or 0) + int(r["claimed_cards"] or 0) for r in active_rows_pre)
        sum_s1_s = sum(float(r["sum_card_total_s"] or 0.0) for r in (active_rows_pre or rows))
        src_ts_rows = active_rows_pre if active_rows_pre else rows
        first_ts_cands = [float(r["first_item_ts"]) for r in src_ts_rows if r["first_item_ts"] is not None and float(r["first_item_ts"]) > 0.0]
        last_ts_cands = [float(r["last_item_done_ts"]) for r in src_ts_rows if r["last_item_done_ts"] is not None and float(r["last_item_done_ts"]) > 0.0]
        first_s1_ts = min(first_ts_cands) if first_ts_cands else 0.0
        last_s1_ts = max(last_ts_cands) if last_ts_cands else 0.0

        tot_s2_pending_pre = sum(int(v.get("stage2_pending") or 0) for v in s2_by_alias.values())
        tot_s2_active_pre = sum(int(v.get("stage2_active") or 0) for v in s2_by_alias.values())
        tot_s2_done_pre = sum(int(v.get("stage2_completed") or 0) for v in s2_by_alias.values())

        s1_worker_tel, s2_workers_tel, avg_s1_sec, s2_cpm, s2_eta = _query_live_worker_telemetry(
            conn,
            eff_db_path,
            tot_done=tot_done_pre,
            tot_remaining_s1=tot_rem_pre,
            sum_s1_total_s=sum_s1_s,
            first_s1_ts=first_s1_ts,
            last_s1_ts=last_s1_ts,
            tot_s2_pending=tot_s2_pending_pre,
            tot_s2_active=tot_s2_active_pre,
            tot_s2_done=tot_s2_done_pre,
        )
    except Exception:
        return _build_empty_or_staging_only()
    finally:
        conn.close()

    if not rows and not s2_by_alias:
        return _build_empty_or_staging_only()

    per_batch: list[dict[str, Any]] = []
    seen_db_batches: set[str] = set()
    all_worker_ids_set: set[str] = set()
    tot_cards = 0
    tot_completed = 0
    tot_done = 0
    tot_quarantined = 0
    tot_error = 0
    tot_pending = 0
    tot_claimed = 0
    tot_t1 = 0
    tot_t2 = 0
    tot_flagged = 0

    for r in rows:
        p_cnt = int(r["pending_cards"] or 0)
        c_cnt = int(r["claimed_cards"] or 0)
        d_cnt = int(r["done_cards"] or 0)
        mq_cnt = int(r["mid_quarantined_cards"] or 0)
        e_cnt = int(r["error_cards"] or 0)
        pre_q = int(r["pre_quarantined_count"] or 0)
        t1_cnt = int(r["t1_locked"] or 0)
        t2_cnt = int(r["t2_visual"] or 0)
        flg_cnt = int(r["flagged_review"] or 0)

        item_sum = p_cnt + c_cnt + d_cnt + mq_cnt + e_cnt
        b_total = item_sum if item_sum > 0 else int(r["total_cards"] or 0)
        b_comp = d_cnt + mq_cnt + e_cnt
        b_quar = pre_q + mq_cnt

        w_raw = str(r["claimed_workers"] or "")
        b_workers = sorted({w.strip() for w in w_raw.split(",") if w.strip()})
        all_worker_ids_set.update(b_workers)

        raw_st = str(r["status"] or "staged")
        is_locked = bool(raw_st != "READY_FOR_REVIEW")
        eff_st = raw_st
        bn_str = str(r["batch_name"])
        seen_db_batches.add(bn_str)

        first_it_ep = float(r["first_item_ts"] or 0.0)
        last_it_ep = float(r["last_item_done_ts"] or 0.0)
        created_ep = float(r["created_at"] or 0.0)
        completed_ep = float(r["completed_at"] or 0.0)

        started_ep: Optional[float] = None
        if first_it_ep > 0.0:
            started_ep = round(first_it_ep, 3)
        elif eff_st in ("running", "READY_FOR_REVIEW") and created_ep > 0.0:
            started_ep = round(created_ep, 3)

        if started_ep is not None:
            if eff_st == "READY_FOR_REVIEW":
                end_b = completed_ep if completed_ep >= started_ep else (last_it_ep if last_it_ep >= started_ep else float(r["updated_at"] or started_ep))
                b_elapsed = round(max(0.0, end_b - started_ep), 1)
            else:
                b_elapsed = round(max(0.0, now_ts - started_ep), 1)
        else:
            b_elapsed = 0.0

        rem_b = p_cnt + c_cnt
        if rem_b <= 0:
            b_eta: Optional[float] = 0.0
        elif avg_s1_sec > 0.0:
            b_eta = round(rem_b * avg_s1_sec, 1)
        else:
            b_eta = None

        per_batch.append(
            {
                "batch_name": bn_str,
                "batting_order": int(r["batting_order"] or 1),
                "status": eff_st,
                "total_cards": b_total,
                "completed_cards": b_comp,
                "done_cards": d_cnt,
                "stage1_done": d_cnt,
                "quarantined_cards": b_quar,
                "multifeeds_quarantined": b_quar,
                "error_cards": e_cnt,
                "pending_cards": p_cnt,
                "claimed_cards": c_cnt,
                "t1_locked": t1_cnt,
                "t2_visual": t2_cnt,
                "flagged_review": flg_cnt,
                "started_at": started_ep,
                "elapsed_sec": b_elapsed,
                "eta_sec": b_eta,
                "active_workers": len(b_workers),
                "worker_ids": b_workers,
                "is_locked_by_scan_ingest": is_locked,
                "first_sku": str(r["first_sku"] or ""),
                "last_sku": str(r["last_sku"] or ""),
            }
        )

    if is_staging_now and pending_staging_specs:
        max_db_order = max((int(b.get("batting_order") or 0) for b in per_batch), default=0)
        added_synth = False
        seen_alias_keys = {_normalize_batch_alias_key(bn_s) for bn_s in seen_db_batches}
        for sp in pending_staging_specs:
            sp_bn = str(sp["batch_name"])
            if sp_bn in seen_db_batches or _normalize_batch_alias_key(sp_bn) in seen_alias_keys:
                continue
            sp_ord = int(sp.get("batting_order") or (max_db_order + 1))
            per_batch.append(
                {
                    "batch_name": sp_bn,
                    "batting_order": sp_ord,
                    "status": "staging",
                    "total_cards": int(sp.get("estimated_cards") or 0),
                    "completed_cards": 0,
                    "done_cards": 0,
                    "stage1_done": 0,
                    "quarantined_cards": 0,
                    "multifeeds_quarantined": 0,
                    "error_cards": 0,
                    "pending_cards": 0,
                    "claimed_cards": 0,
                    "t1_locked": 0,
                    "t2_visual": 0,
                    "flagged_review": 0,
                    "started_at": None,
                    "elapsed_sec": 0.0,
                    "eta_sec": None,
                    "active_workers": 0,
                    "worker_ids": [],
                    "is_locked_by_scan_ingest": True,
                    "first_sku": "",
                    "last_sku": "",
                }
            )
            added_synth = True
        if added_synth:
            per_batch.sort(key=lambda b: (int(b["batting_order"]), b["batch_name"].lower()))

    tot_s2_done = 0
    tot_s2_total = 0
    tot_s2_failed = 0
    tot_s2_pending = 0
    tot_s2_active = 0
    s2_unqueued_confirmed = 0
    consumed_s2_aliases: set[str] = set()
    for b in per_batch:
        b_bn = str(b.get("batch_name") or "")
        b_alias = _normalize_batch_alias_key(b_bn)
        if b_alias and b_alias not in consumed_s2_aliases and b_alias in s2_by_alias:
            s2 = s2_by_alias[b_alias]
            consumed_s2_aliases.add(b_alias)
        else:
            s2 = s2_map.get(b_bn) if not b_alias else {}
            s2 = s2 or {}
        b["stage2_completed"] = int(s2.get("stage2_completed") or 0)
        b["stage2_done"] = b["stage2_completed"]
        b["stage2_total"] = int(s2.get("stage2_total") or 0)
        b["stage2_failed"] = int(s2.get("stage2_failed") or 0)
        b["stage2_pending"] = int(s2.get("stage2_pending") or 0)
        b["stage2_active"] = int(s2.get("stage2_active") or 0)

        b_rem_s1 = int(b.get("pending_cards") or 0) + int(b.get("claimed_cards") or 0)
        b_rem_s2 = b["stage2_pending"] + b["stage2_active"]
        b_unq_s2 = int(s2_unqueued_by_alias.get(b_alias) or 0) if b_alias else 0
        b_st_up = str(b.get("status") or "").strip().upper()
        is_active_batch = bool(
            b_rem_s1 > 0
            or b_rem_s2 > 0
            or b_unq_s2 > 0
            or b_st_up not in ("READY_FOR_REVIEW", "COMPLETED", "DONE", "CANCELLED", "CLEARED")
        )
        b["is_active"] = is_active_batch
        if is_active_batch:
            tot_cards += int(b.get("total_cards") or 0)
            tot_completed += int(b.get("completed_cards") or 0)
            tot_done += int(b.get("done_cards") or 0)
            tot_quarantined += int(b.get("quarantined_cards") or 0)
            tot_error += int(b.get("error_cards") or 0)
            tot_pending += int(b.get("pending_cards") or 0)
            tot_claimed += int(b.get("claimed_cards") or 0)
            tot_t1 += int(b.get("t1_locked") or 0)
            tot_t2 += int(b.get("t2_visual") or 0)
            tot_flagged += int(b.get("flagged_review") or 0)
            tot_s2_done += b["stage2_completed"]
            tot_s2_total += b["stage2_total"]
            tot_s2_failed += b["stage2_failed"]
            tot_s2_pending += b["stage2_pending"]
            tot_s2_active += b["stage2_active"]
            s2_unqueued_confirmed += b_unq_s2

    # Also include any active pending/claimed orphan stage2 rows whose batch_name is not in scan_batches
    for orphan_alias, orphan_s2 in s2_by_alias.items():
        if orphan_alias in consumed_s2_aliases:
            continue
        o_rem = int(orphan_s2.get("stage2_pending") or 0) + int(orphan_s2.get("stage2_active") or 0)
        if o_rem > 0:
            tot_s2_done += int(orphan_s2.get("stage2_completed") or 0)
            tot_s2_total += int(orphan_s2.get("stage2_total") or 0)
            tot_s2_failed += int(orphan_s2.get("stage2_failed") or 0)
            tot_s2_pending += int(orphan_s2.get("stage2_pending") or 0)
            tot_s2_active += int(orphan_s2.get("stage2_active") or 0)

    live_s1_workers = int(liveness_info.get("live_s1_workers") or 0)
    live_s2_workers = int(liveness_info.get("live_s2_workers") or 0)
    pause_flag_set = bool(liveness_info.get("pause_flag_set"))
    total_live_workers = live_s1_workers + live_s2_workers

    remaining_cards = max(0, tot_cards - tot_completed)
    stage2_remaining = int(tot_s2_pending + tot_s2_active + s2_unqueued_confirmed)
    any_batch_not_ready = any(b["status"] != "READY_FOR_REVIEW" for b in per_batch)

    if is_staging_now:
        queue_state = "staging"
        can_resume = False
    elif (remaining_cards > 0 or stage2_remaining > 0) and (total_live_workers == 0 or pause_flag_set):
        queue_state = "paused_or_interrupted"
        can_resume = True
    elif remaining_cards > 0 or stage2_remaining > 0 or any_batch_not_ready:
        queue_state = "running"
        can_resume = False
    else:
        queue_state = "completed" if tot_cards > 0 else "idle"
        can_resume = False

    if queue_state == "paused_or_interrupted" or pause_flag_set:
        eff_active_workers = 0
        eff_s2_active_workers = 0
        worker_ids_sorted = []
        is_running = False
        if s1_worker_tel.get("status") == "running":
            s1_worker_tel["status"] = "paused" if pause_flag_set else "idle"
        for w in s2_workers_tel:
            if w.get("status") == "running":
                w["status"] = "paused" if pause_flag_set else "idle"
    else:
        eff_active_workers = live_s1_workers
        eff_s2_active_workers = live_s2_workers
        worker_ids_sorted = sorted(set(liveness_info.get("live_s1_worker_ids") or []) | all_worker_ids_set)
        is_running = bool(is_staging_now or total_live_workers > 0 or (remaining_cards > 0 and not can_resume))

    return {
        "stage1_worker": s1_worker_tel,
        "stage2_workers": s2_workers_tel,
        "stage2_queued": int(tot_s2_pending),
        "stage2_in_progress": int(tot_s2_active),
        "stage2_completed": int(tot_s2_done),
        "stage2_total": int(tot_s2_total),
        "stage2_failed": int(tot_s2_failed),
        "stage2_active_workers": int(eff_s2_active_workers),
        "stage2_unqueued_confirmed": int(s2_unqueued_confirmed),
        "stage2_remaining": int(stage2_remaining),
        "stage2_cards_per_min": float(s2_cpm),
        "stage2_eta_sec": s2_eta,
        "max_id_workers": MAX_CONCURRENT_ID_WORKERS,
        "max_stage2_workers": MAX_STAGE2_POLISH_WORKERS,
        "is_running": bool(is_running),
        "is_staging": bool(is_staging_now),
        "is_paused": bool(pause_flag_set),
        "queue_state": queue_state,
        "can_resume": bool(can_resume),
        "remaining_cards": int(remaining_cards),
        "staging_progress": staging_prog,
        "total_cards": int(tot_cards),
        "completed_cards": int(tot_completed),
        "done_cards": int(tot_done),
        "quarantined_cards": int(tot_quarantined),
        "multifeeds_quarantined": int(tot_quarantined),
        "error_cards": int(tot_error),
        "pending_cards": int(tot_pending),
        "claimed_cards": int(tot_claimed),
        "t1_locked": int(tot_t1),
        "t2_visual": int(tot_t2),
        "flagged_review": int(tot_flagged),
        "active_workers": int(eff_active_workers),
        "worker_ids": worker_ids_sorted,
        "per_batch_progress": per_batch,
    }


get_queue_summary = get_active_queue_summary
get_scan_queue_summary = get_active_queue_summary


def get_locked_scan_batches(
    batch_names: Optional[list[str]] = None,
    db_path: Optional[Path] = None,
) -> dict[str, str]:
    """
    Returns `{batch_name: lock_reason}` for every batch that still has `pending` or `claimed`
    cards in the global scan queue or is currently in an active staging session
    (used by `Core/commit_pipeline.py::check_active_scan_locks`).
    Immediately excludes any batch whose `pending + claimed == 0` (`READY_FOR_REVIEW`).
    """
    eff_db_path = resolve_queue_db_path(db_path)
    staging_prog = get_staging_progress(eff_db_path)
    pending_staging_specs = (
        _get_pending_staging_specs_for_db(eff_db_path) if bool(staging_prog.get("is_staging")) else []
    )

    rows = []
    if eff_db_path.is_file():
        try:
            conn = _open_queue_db(eff_db_path, ensure_schema=False)
            try:
                rows = conn.execute(
                    """
                    SELECT
                        b.batch_name,
                        b.out_dir,
                        b.status,
                        COALESCE(SUM(CASE WHEN i.status IN ('pending', 'stacked_member') THEN 1 ELSE 0 END), 0) AS pending_cards,
                        COALESCE(SUM(CASE WHEN i.status = 'claimed' THEN 1 ELSE 0 END), 0) AS claimed_cards
                    FROM scan_batches b
                    LEFT JOIN scan_card_items i ON i.batch_name = b.batch_name
                    WHERE b.status IN ('staged', 'running')
                    GROUP BY b.batch_id
                    """
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            rows = []

    if not rows and not pending_staging_specs:
        return {}

    active_by_key: dict[str, tuple[str, str]] = {}
    out_all: dict[str, str] = {}

    for sp in pending_staging_specs:
        b_name = str(sp["batch_name"])
        out_name = sanitize_filename_part(b_name)
        reason = f"Active in global scan staging session ({staging_prog.get('staging_job_id') or 'staging'})"
        active_by_key[b_name.lower()] = (b_name, reason)
        active_by_key[out_name.lower()] = (out_name, reason)
        out_all[b_name] = reason
        if out_name and out_name != b_name:
            out_all[out_name] = reason

    for r in rows:
        p_cnt = int(r["pending_cards"] or 0)
        c_cnt = int(r["claimed_cards"] or 0)
        b_name = str(r["batch_name"])
        out_name = Path(str(r["out_dir"])).name if r["out_dir"] else sanitize_filename_part(b_name)
        reason = f"Active in global scan queue (status={r['status']}, {c_cnt} claimed, {p_cnt} pending)"
        active_by_key[b_name.lower()] = (b_name, reason)
        active_by_key[out_name.lower()] = (out_name, reason)
        out_all[b_name] = reason
        if out_name and out_name != b_name:
            out_all[out_name] = reason

    if batch_names is None:
        return out_all

    locked: dict[str, str] = {}
    for req_bn in batch_names:
        s_req = str(req_bn or "").strip()
        if not s_req:
            continue
        hit = active_by_key.get(s_req.lower()) or active_by_key.get(sanitize_filename_part(s_req).lower())
        if hit is not None:
            locked[s_req] = hit[1]
    return locked


# ==============================================================================
# 9. QUEUE CONSUMER WORKER LOOP (INJECTABLE `card_processor_fn` + REAL PIPELINE)
# ==============================================================================
def _invoke_injectable_card_processor(
    card_processor_fn: Callable,
    item_ctx: dict[str, Any],
    slice_info: dict[str, Any],
) -> Any:
    """Flexibly invokes test/custom `card_processor_fn` regardless of positional vs keyword signature."""
    avail_kwargs = {
        **item_ctx,
        "item": item_ctx,
        "slice_info": slice_info,
        "batch_ctx": slice_info,
    }
    try:
        sig = inspect.signature(card_processor_fn)
        params = list(sig.parameters.values())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_params = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]

        if not params:
            return card_processor_fn()
        if has_var_pos and not pos_params:
            return card_processor_fn(item_ctx, slice_info)

        # If all required positional params match named keys in `avail_kwargs` (e.g. `preassigned_sku`, `scan_index`, `unit`)
        if pos_params and all(
            p.name in avail_kwargs and p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD
            for p in pos_params
        ) and pos_params[0].name not in ("item", "card_item", "row", "ctx", "x"):
            call_kw = {p.name: avail_kwargs[p.name] for p in pos_params}
            for p in params:
                if p.kind == inspect.Parameter.KEYWORD_ONLY and p.name in avail_kwargs:
                    call_kw[p.name] = avail_kwargs[p.name]
            if has_var_kw:
                for k, v in avail_kwargs.items():
                    call_kw.setdefault(k, v)
            return card_processor_fn(**call_kw)

        # Standard 1-arg `(item)` or 2-arg `(item, slice_info)` test callback shapes
        pos_args: list[Any] = []
        if len(pos_params) >= 1:
            pos_args.append(item_ctx)
        if len(pos_params) >= 2:
            second_nm = pos_params[1].name
            if second_nm in avail_kwargs and second_nm not in ("slice_info", "batch_ctx", "ctx", "batch"):
                pos_args.append(avail_kwargs[second_nm])
            else:
                pos_args.append(slice_info)
        for extra_p in pos_params[2:]:
            if extra_p.name in avail_kwargs:
                pos_args.append(avail_kwargs[extra_p.name])

        kw_only_args = {
            p.name: avail_kwargs[p.name]
            for p in params
            if p.kind == inspect.Parameter.KEYWORD_ONLY and p.name in avail_kwargs
        }
        return card_processor_fn(*pos_args, **kw_only_args)
    except TypeError:
        return card_processor_fn(item_ctx)


def _normalize_injected_processor_result(
    raw_res: Any,
    item_ctx: dict[str, Any],
    slice_info: dict[str, Any],
) -> dict[str, Any]:
    """Normalizes the return value of `card_processor_fn` into canonical SQLite item result dicts."""
    sku_s = str(item_ctx["preassigned_sku"])
    b_name = str(item_ctx["batch_name"])
    s_idx = int(item_ctx["scan_index"])
    src_key = str(item_ctx["source_key"])
    unit = item_ctx["unit"]

    if isinstance(raw_res, dict):
        st = str(raw_res.get("status") or "").strip().lower()
        if st == "quarantined_multifeed" or bool(raw_res.get("is_multifeed")):
            return {
                "status": "quarantined_multifeed",
                "reason": str(raw_res.get("reason") or "post_ocr_multifeed"),
                "learned_state_delta": raw_res.get("learned_state_delta") or {},
            }
        if st == "error":
            return {
                "status": "error",
                "error_msg": str(raw_res.get("error") or raw_res.get("error_msg") or "card_processor_error"),
                "learned_state_delta": {},
            }

    manifest_cols = _get_manifest_columns()
    raw_man = (
        raw_res.get("manifest_row")
        if isinstance(raw_res, dict) and isinstance(raw_res.get("manifest_row"), dict)
        else (raw_res if isinstance(raw_res, dict) else {})
    )
    set_nm = _db.normalize_set_name(raw_man.get("Set") or "2025 Topps Baseball")
    sub_nm = str(raw_man.get("Subset_Parallel") or raw_man.get("Subset") or "Base").strip() or "Base"
    cnum_clean = str(raw_man.get("Card_Number") or raw_man.get("Card Number") or str(s_idx + 1)).strip().lstrip("#")
    plr_nm = str(raw_man.get("Player") or f"Card {s_idx + 1}").strip() or f"Card {s_idx + 1}"
    tm_nm = str(raw_man.get("Team") or "").strip()

    out_ext = ".png" if getattr(unit, "unit_type", "png_pair") == "png_pair" else ".jpg"
    def_f, def_b, _ = build_card_image_filenames(set_nm, sub_nm, cnum_clean, plr_nm, sku_s, ext=out_ext)

    base_row: dict[str, str] = {col: "" for col in manifest_cols}
    base_row.update(
        {
            "Scan_Order": str(s_idx + 1),
            "SKU": sku_s,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Review_Reason": "",
            "Set": set_nm,
            "Subset_Parallel": sub_nm,
            "Card_Number": f"#{cnum_clean}",
            "Player": plr_nm,
            "Team": tm_nm,
            "Copy_Number": "1",
            "Grading_Notes": "Stage-1 Fast ID (grading deferred)",
            "Valuation_Source": "Uncomped",
            "Best_Grader": "RAW",
            "Recommended_Action": "LIST RAW",
            "Template_Similarity": "0.950",
            "OCR_Confidence": "210",
            "OCR_Signals": "Exact",
            "Front_File": def_f,
            "Back_File": def_b,
            "Corners_File": "",
            "Source_Batch": b_name,
            "Source_PDF": src_key,
            "Date_Added": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "Label_Printed": "False",
            "Print Label": "Yes",
            "Card_Size": "standard",
            "Is_Graded": "False",
            "Slab_Verified": "False",
            "Skip_Label": "False",
        }
    )
    for k, v in raw_man.items():
        if k in base_row and v is not None and str(v) != "":
            base_row[k] = _db.normalize_set_name(v) if k == "Set" else str(v)
    base_row["SKU"] = sku_s
    base_row["Source_Batch"] = b_name
    base_row["Stack_ID"] = str(base_row.get("Stack_ID") or item_ctx.get("stack_id") or "")
    base_row["Stack_Role"] = str(base_row.get("Stack_Role") or item_ctx.get("stack_role") or "leader")
    base_row["Stack_Seq"] = str(base_row.get("Stack_Seq") or item_ctx.get("stack_seq") or 1)
    base_row["Stack_Count"] = str(base_row.get("Stack_Count") or item_ctx.get("stack_count") or 1)
    base_row["Excluded_Identities"] = str(
        base_row.get("Excluded_Identities")
        or json.dumps(item_ctx.get("excluded_identities") or [], ensure_ascii=False)
    )
    base_row["Priority_Lane"] = str(base_row.get("Priority_Lane") or item_ctx.get("priority_lane") or 2)
    is_unk_inj = (
        str(raw_man.get("Unknown_Card") or "").strip().lower() in ("true", "1", "yes")
        or (base_row["Set"] == "Unknown Set" and base_row["Player"] in ("Unknown Card", "Unknown Player", ""))
    )
    base_row["Unknown_Card"] = "True" if is_unk_inj else "False"
    if not str(base_row.get("Card_Number") or "").startswith("#"):
        base_row["Card_Number"] = f"#{str(base_row.get('Card_Number') or cnum_clean).lstrip('#')}"

    raw_pt = (
        raw_res.get("phase_timings")
        if isinstance(raw_res, dict) and isinstance(raw_res.get("phase_timings"), dict)
        else {"load_s": 0.001, "id_total_s": 0.001, "total_s": 0.002}
    )
    raw_im = (
        dict(raw_res["item_metadata"])
        if isinstance(raw_res, dict) and isinstance(raw_res.get("item_metadata"), dict)
        else {}
    )
    raw_im.setdefault("sku", sku_s)
    raw_im.setdefault("batch_name", b_name)
    raw_im.setdefault("scan_index", s_idx)
    raw_im.setdefault("queue_order", s_idx + 1)
    raw_im.setdefault("created_at", datetime.now().isoformat(timespec="seconds"))
    raw_im.setdefault("fast_id_only", True)
    raw_im.setdefault("raw_front_path", unit.front_path.as_posix() if getattr(unit, "front_path", None) else "")
    raw_im.setdefault("raw_back_path", unit.back_path.as_posix() if getattr(unit, "back_path", None) else "")
    raw_im.setdefault("deferred_front_file", base_row["Front_File"])
    raw_im.setdefault("deferred_back_file", base_row["Back_File"])
    raw_im.setdefault("pending_rename", True)
    raw_im.setdefault("phase_timings", raw_pt)

    raw_gm = (
        dict(raw_res["card_geometry"])
        if isinstance(raw_res, dict) and isinstance(raw_res.get("card_geometry"), dict)
        else {"schema_version": 1, "sku": sku_s, "batch_name": b_name, "holder_type": getattr(unit, "holder_type", "penny_sleeve")}
    )
    raw_gm.update(raw_im)

    return {
        "status": "done",
        "manifest_row": base_row,
        "item_metadata": raw_im,
        "card_geometry": raw_gm,
        "phase_timings": raw_pt,
        "learned_state_delta": (raw_res.get("learned_state_delta") if isinstance(raw_res, dict) else None) or {},
    }


def _wait_if_paused(
    worker_id: str,
    pause_check_cb: Optional[Callable],
    stop_check_cb: Optional[Callable[[], bool]],
    log_fn: Callable[[str], None],
) -> bool:
    """Honors both blocking `pause_check_cb() -> None` and boolean `pause_check_cb() -> bool` callbacks."""
    if pause_check_cb is None:
        return bool(stop_check_cb is not None and stop_check_cb())
    res = pause_check_cb()
    if res is True:
        log_fn(f"⏸️ [{worker_id}] Queue consumer paused — waiting for Resume or Stop...")
        while pause_check_cb() is True:
            if stop_check_cb is not None and stop_check_cb():
                return True
            time.sleep(0.15)
        if stop_check_cb is not None and stop_check_cb():
            return True
        log_fn(f"▶️ [{worker_id}] Queue consumer resumed.")
    return bool(stop_check_cb is not None and stop_check_cb())


def run_queue_consumer_worker(
    worker_id: str,
    *,
    db_path: Optional[Path] = None,
    slice_size: int = DEFAULT_MICRO_SLICE_SIZE,
    card_processor_fn: Optional[Callable] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable] = None,
    stop_check_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], Any]] = None,
) -> dict[str, Any]:
    """
    Continuously claims 8-card micro-slices from SQLite WAL (`claim_next_micro_slice`),
    processes them using either injectable `card_processor_fn` (for deterministic `<2s` tests)
    or `Core.batch_processor.process_scan_micro_slice` (production OCR + Vision ID),
    flushes sorted manifests, and immediately unlocks batches as `READY_FOR_REVIEW` upon completion.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    my_pid = os.getpid()
    log_fn = log_cb or (lambda _m: None)

    slices_claimed = 0
    cards_processed = 0
    cards_done = 0
    cards_quarantined = 0
    cards_errored = 0
    claimed_item_ids: list[int] = []
    claimed_skus: list[str] = []
    batches_touched: set[str] = set()
    batches_completed: set[str] = set()
    stopped_early = False

    # Per-worker lazy checklist & template index cache (loaded at most once per worker process!)
    real_pipeline_resources: dict[str, Any] = {"loaded": False}
    worker_batch_memories: dict[str, dict] = defaultdict(dict)
    worker_catalog_scope_cache: dict[tuple[str, str], tuple[dict, dict, dict]] = {}

    def _ensure_real_pipeline_resources() -> None:
        if real_pipeline_resources["loaded"]:
            return
        from Core.vision_grader import index_set_templates_and_reviewed_cards

        chk_path = Path(getattr(_cfg, "CHECKLIST_PATH", _cfg.get_live_base_dir() / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"))
        ref_dir = Path(getattr(_cfg, "REFERENCE_TEMPLATES_DIR", _cfg.get_live_set_library_root() / "Reference_Library"))
        rev_dir = Path(getattr(_cfg, "REVIEWED_CARDS_DIR", _cfg.get_live_set_library_root() / "_My_Collection"))

        log_fn(f"📚 [{worker_id}] Loading Master Checklist & lazy Reference Library index...")
        root_df, parallels_map, ordinary_roots, print_run_map = _db.load_master_checklist(chk_path)
        try:
            sig_idx = inspect.signature(index_set_templates_and_reviewed_cards)
            if "lazy_vectors" in sig_idx.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_idx.parameters.values()
            ):
                tc, rc, rp = index_set_templates_and_reviewed_cards(
                    ref_dir, rev_dir, lazy_vectors=True, log_cb=log_fn
                )
            else:
                tc, rc, rp = index_set_templates_and_reviewed_cards(ref_dir, rev_dir)
        except Exception:
            tc, rc, rp = {}, {}, {}

        real_pipeline_resources.update(
            {
                "loaded": True,
                "root_df": root_df,
                "parallels_map": parallels_map,
                "ordinary_roots": ordinary_roots,
                "print_run_map": print_run_map,
                "template_catalog": tc,
                "reviewed_by_card": rc,
                "reviewed_parallels": rp,
            }
        )

    def _combined_pause_cb() -> bool:
        if pause_check_cb is not None:
            r_p = pause_check_cb()
            if r_p is True:
                return True
        return _is_queue_pause_flag_set(eff_db_path)

    while True:
        if _wait_if_paused(worker_id, _combined_pause_cb, stop_check_cb, log_fn):
            stopped_early = True
            break

        slice_info = claim_next_micro_slice(
            worker_id=worker_id,
            worker_pid=my_pid,
            slice_size=slice_size,
            db_path=eff_db_path,
        )
        if slice_info is None:
            break

        slices_claimed += 1
        b_name = str(slice_info["batch_name"])
        out_dir = Path(str(slice_info["out_dir"]))
        folder_path = Path(str(slice_info["folder_path"]))
        slice_items = list(slice_info["items"])
        batches_touched.add(b_name)

        if progress_cb is not None:
            try:
                progress_cb(
                    {
                        "event": "slice_claimed",
                        "worker_id": worker_id,
                        "batch_name": b_name,
                        "slice_size": len(slice_items),
                        "first_scan_index": slice_items[0]["scan_index"] if slice_items else 0,
                        "last_scan_index": slice_items[-1]["scan_index"] if slice_items else 0,
                    }
                )
            except Exception:
                pass

        cur_slice_lane = int(slice_info.get("priority_lane") or 2)
        if card_processor_fn is not None:
            remaining_ids = [int(it["item_id"]) for it in slice_items]
            slice_deltas: list[dict[str, Any]] = []
            pending_s2_inj: list[str] = []
            preempted_by_higher_lane = False
            for pos, it in enumerate(slice_items):
                if _wait_if_paused(worker_id, _combined_pause_cb, stop_check_cb, log_fn):
                    release_unprocessed_claimed_items(remaining_ids[pos:], db_path=eff_db_path)
                    stopped_early = True
                    break
                if pos > 0 and cur_slice_lane > 1 and has_pending_higher_priority_lane(cur_slice_lane, db_path=eff_db_path):
                    release_unprocessed_claimed_items(remaining_ids[pos:], db_path=eff_db_path)
                    preempted_by_higher_lane = True
                    break

                it_id = int(it["item_id"])
                claimed_item_ids.append(it_id)
                claimed_skus.append(str(it["preassigned_sku"]))
                sib_ids = remaining_ids[pos + 1 :]

                item_ctx = {
                    **it,
                    "sku": str(it["preassigned_sku"]),
                    "worker_id": worker_id,
                    "worker_pid": my_pid,
                    "out_dir": out_dir,
                    "folder_path": folder_path,
                    "scope_mode": slice_info["scope_mode"],
                    "scope_filters": slice_info["scope_filters"],
                    "batch_config": slice_info["batch_config"],
                }
                try:
                    raw_res = _invoke_injectable_card_processor(card_processor_fn, item_ctx, slice_info)
                    norm_res = _normalize_injected_processor_result(raw_res, item_ctx, slice_info)
                except Exception as card_exc:
                    norm_res = {"status": "error", "error_msg": str(card_exc), "learned_state_delta": {}}

                st_res = norm_res["status"]
                if st_res == "quarantined_multifeed":
                    u_obj = it["unit"]
                    raw_paths = [u_obj.front_path] + (
                        [u_obj.back_path]
                        if getattr(u_obj, "back_path", None) is not None and u_obj.back_path != u_obj.front_path
                        else []
                    )
                    quarantine_or_delete_multifeed_files(
                        raw_paths,
                        b_name,
                        permanent_delete=bool((slice_info["batch_config"] or {}).get("permanent_delete_multifeeds", False)),
                        quarantine_root=out_dir.parent / "_Quarantine_Multifeeds",
                        reason=str(norm_res.get("reason") or "post_ocr_multifeed"),
                        signals=list(norm_res.get("signals") or ["post_ocr_multifeed"]),
                        confidence=float(norm_res.get("confidence", 0.85) or 0.85),
                        source_key=str(it["source_key"]),
                    )
                    log_fn(
                        f"🗑️ [MULTIFEED QUARANTINED] [{b_name}] {it['source_key']} — {norm_res.get('reason', 'multifeed')}"
                    )
                    record_card_item_result(
                        it_id,
                        status="quarantined_multifeed",
                        error_msg=str(norm_res.get("reason") or "post_ocr_multifeed"),
                        heartbeat_sibling_ids=sib_ids,
                        db_path=eff_db_path,
                    )
                    cards_quarantined += 1
                elif st_res == "error":
                    record_card_item_result(
                        it_id,
                        status="error",
                        error_msg=str(norm_res.get("error_msg") or "card_error"),
                        heartbeat_sibling_ids=sib_ids,
                        db_path=eff_db_path,
                    )
                    cards_errored += 1
                else:
                    record_card_item_result(
                        it_id,
                        status="done",
                        manifest_row=norm_res["manifest_row"],
                        item_metadata=norm_res["item_metadata"],
                        card_geometry=norm_res["card_geometry"],
                        phase_timings=norm_res["phase_timings"],
                        heartbeat_sibling_ids=sib_ids,
                        db_path=eff_db_path,
                        auto_enqueue_stage2=False,
                    )
                    cards_done += 1

                cards_processed += 1
                if norm_res.get("learned_state_delta"):
                    slice_deltas.append(norm_res["learned_state_delta"])

                if progress_cb is not None:
                    try:
                        progress_cb(
                            {
                                "event": "card_completed",
                                "worker_id": worker_id,
                                "batch_name": b_name,
                                "scan_index": it["scan_index"],
                                "sku": it["preassigned_sku"],
                                "status": st_res,
                                "manifest_row": norm_res.get("manifest_row"),
                            }
                        )
                    except Exception:
                        pass

            for d_item in slice_deltas:
                merge_batch_shared_learned_state(b_name, d_item, out_dir=out_dir, db_path=eff_db_path)

            flush_res = flush_batch_outputs_from_queue(
                b_name,
                db_path=eff_db_path,
                finalize_if_complete=not stopped_early,
            )
            if flush_res.get("status") == "READY_FOR_REVIEW":
                batches_completed.add(b_name)
        else:
            # Full production `Core.batch_processor.process_scan_micro_slice` execution
            from Core.batch_processor import process_scan_micro_slice

            _ensure_real_pipeline_resources()
            b_cfg = slice_info["batch_config"] or {}
            b_scope_rules = slice_info["scope_filters"] or []
            if "enable_cardsight_fallback" in b_cfg:
                RUNTIME_CONFIG["enable_cardsight_fallback"] = bool(b_cfg.get("enable_cardsight_fallback", True))

            tc = real_pipeline_resources["template_catalog"]
            rc = real_pipeline_resources["reviewed_by_card"]
            rp = real_pipeline_resources["reviewed_parallels"]
            if b_scope_rules:
                try:
                    from Core.scope_filters import compute_scope_hash

                    s_hash = compute_scope_hash(
                        scope_filters=b_scope_rules,
                        locked_set=str(b_cfg.get("locked_set") or "") or None,
                        locked_subset=str(b_cfg.get("locked_subset") or "") or None,
                    )
                except Exception:
                    s_hash = json.dumps(b_scope_rules, sort_keys=True, default=str)
                cat_key = (b_name, s_hash)
                cached_cats = worker_catalog_scope_cache.get(cat_key)
                if cached_cats is not None:
                    tc, rc, rp = cached_cats
                else:
                    try:
                        import cli as _cli_mod

                        tc, rc, rp = _cli_mod._filter_indexed_catalogs_by_scope(tc, rc, rp, b_scope_rules)
                    except Exception:
                        pass
                    worker_catalog_scope_cache[cat_key] = (tc, rc, rp)

            is_graded_b = bool(b_cfg.get("is_graded_batch", False)) or str(b_cfg.get("card_size") or "") == "graded"
            cert_extractor_cb = None
            cert_lookup_cb = None
            if is_graded_b or bool(b_cfg.get("enable_cert_lookup", False)):
                try:
                    from Core.graded_cards import (
                        extract_slab_cert_from_image,
                        load_graded_settings,
                        lookup_graded_cert,
                    )

                    cert_extractor_cb = extract_slab_cert_from_image
                    psa_tok = str((load_graded_settings(mask_token=False) or {}).get("psa_api_token") or "").strip()

                    def _cert_lk(company: str, cert_num: str, _tok=psa_tok):
                        return lookup_graded_cert(company, cert_num, api_token=_tok)

                    cert_lookup_cb = _cert_lk
                except Exception:
                    pass

            all_slice_ids = [int(it["item_id"]) for it in slice_items]
            completed_in_slice_ids: set[int] = set()
            cards_in_slice_counter = 0
            pending_s2_real: list[str] = []

            def _on_real_item_result(ev: dict[str, Any]) -> None:
                nonlocal cards_processed, cards_done, cards_quarantined, cards_errored, cards_in_slice_counter
                it_id = int(ev["item_id"])
                completed_in_slice_ids.add(it_id)
                claimed_item_ids.append(it_id)
                claimed_skus.append(str(ev["preassigned_sku"]))
                sib_ids = [sid for sid in all_slice_ids if sid not in completed_in_slice_ids]
                st_ev = str(ev["status"])
                if st_ev == "quarantined_multifeed":
                    record_card_item_result(
                        it_id,
                        status="quarantined_multifeed",
                        error_msg=str(ev.get("reason") or "post_ocr_multifeed"),
                        heartbeat_sibling_ids=sib_ids,
                        db_path=eff_db_path,
                    )
                    cards_quarantined += 1
                elif st_ev == "error":
                    record_card_item_result(
                        it_id,
                        status="error",
                        error_msg=str(ev.get("error_msg") or "card_error"),
                        heartbeat_sibling_ids=sib_ids,
                        db_path=eff_db_path,
                    )
                    cards_errored += 1
                else:
                    record_card_item_result(
                        it_id,
                        status="done",
                        manifest_row=ev.get("manifest_row"),
                        item_metadata=ev.get("item_metadata"),
                        card_geometry=ev.get("card_geometry"),
                        phase_timings=ev.get("phase_timings"),
                        heartbeat_sibling_ids=sib_ids,
                        db_path=eff_db_path,
                        auto_enqueue_stage2=False,
                    )
                    cards_done += 1

                cards_processed += 1
                cards_in_slice_counter += 1
                if cards_in_slice_counter % INCREMENTAL_MANIFEST_FLUSH_EVERY_N == 0:
                    flush_batch_outputs_from_queue(b_name, db_path=eff_db_path, finalize_if_complete=False)

                if progress_cb is not None:
                    try:
                        progress_cb(
                            {
                                "event": "card_completed",
                                "worker_id": worker_id,
                                "batch_name": b_name,
                                "scan_index": ev.get("scan_index", 0),
                                "sku": ev.get("preassigned_sku", ""),
                                "status": st_ev,
                                "manifest_row": ev.get("manifest_row"),
                            }
                        )
                    except Exception:
                        pass

            def _on_real_card_stage(ev: dict[str, Any]) -> None:
                if progress_cb is not None:
                    try:
                        progress_cb(
                            {
                                "event": str(ev.get("event") or "card_started"),
                                "worker_id": worker_id,
                                "batch_name": b_name,
                                "card_index": int(ev.get("card_index") or 0),
                                "total_cards": int(ev.get("total_cards") or len(slice_items)),
                                "scan_index": int(ev.get("scan_index") or 0),
                                "sku": str(ev.get("sku") or ""),
                                "stage": str(ev.get("stage") or "identifying"),
                            }
                        )
                    except Exception:
                        pass

            def _slice_pause_bool() -> bool:
                return _combined_pause_cb()

            def _slice_should_stop_or_preempt() -> bool:
                if stop_check_cb is not None and stop_check_cb():
                    return True
                if cards_in_slice_counter > 0 and cur_slice_lane > 1:
                    if has_pending_higher_priority_lane(cur_slice_lane, db_path=eff_db_path):
                        return True
                return False

            slice_res = process_scan_micro_slice(
                batch_name=b_name,
                source_folder=folder_path,
                out_dir=out_dir,
                slice_items=slice_items,
                root_df=real_pipeline_resources["root_df"],
                parallels_map=real_pipeline_resources["parallels_map"],
                ordinary_roots=real_pipeline_resources["ordinary_roots"],
                print_run_map=real_pipeline_resources["print_run_map"],
                template_catalog=tc,
                reviewed_by_card=rc,
                reviewed_parallels=rp,
                shared_learned_state=slice_info["shared_learned_state"],
                worker_batch_memory=worker_batch_memories[b_name],
                locked_set=str(b_cfg.get("locked_set") or "") or None,
                locked_subset=str(b_cfg.get("locked_subset") or "") or None,
                scope_filters=b_scope_rules or None,
                fast_id_only=bool(b_cfg.get("fast_id_only", True)),
                card_size=str(b_cfg.get("card_size") or "auto"),
                apply_uniform_crop=b_cfg.get("apply_uniform_crop", True),
                is_graded_batch=is_graded_b,
                cert_extractor_fn=cert_extractor_cb,
                cert_lookup_fn=cert_lookup_cb,
                enable_cert_lookup=bool(is_graded_b and cert_lookup_cb is not None),
                auto_delete_multifeeds=bool(b_cfg.get("auto_delete_multifeeds", True)),
                permanent_delete_multifeeds=bool(b_cfg.get("permanent_delete_multifeeds", False)),
                parallel_heavy_mode=bool(b_cfg.get("parallel_heavy_mode", False)),
                default_raw_price=float(b_cfg.get("default_raw_price", 1.0) or 1.0),
                allow_cardsight=bool(slice_info.get("allow_cardsight", b_cfg.get("allow_cardsight", False))),
                queue_db_path=eff_db_path,
                skip_pre_ocr_multifeed_check=True,
                on_item_result_cb=_on_real_item_result,
                on_card_stage_cb=_on_real_card_stage,
                log_cb=log_fn,
                should_stop_cb=_slice_should_stop_or_preempt,
                pause_check_cb=_slice_pause_bool,
            )

            unproc_ids = [sid for sid in all_slice_ids if sid not in completed_in_slice_ids]
            if unproc_ids:
                release_unprocessed_claimed_items(unproc_ids, db_path=eff_db_path)

            if slice_res.get("learned_state_delta"):
                merge_batch_shared_learned_state(
                    b_name,
                    slice_res["learned_state_delta"],
                    out_dir=out_dir,
                    db_path=eff_db_path,
                )

            if stop_check_cb is not None and stop_check_cb():
                stopped_early = True

            flush_res = flush_batch_outputs_from_queue(
                b_name,
                db_path=eff_db_path,
                finalize_if_complete=not stopped_early,
            )
            if flush_res.get("status") == "READY_FOR_REVIEW":
                batches_completed.add(b_name)

        if progress_cb is not None:
            try:
                progress_cb(
                    {
                        "event": "slice_released",
                        "worker_id": worker_id,
                        "batch_name": b_name,
                        "batch_completed": b_name in batches_completed,
                    }
                )
            except Exception:
                pass

        if stopped_early:
            break

    # Flush deferred neural & border caches once on worker exit (instead of every 32-card slice)
    try:
        from Core.neural_vision import flush_neural_embeddings_if_dirty

        flush_neural_embeddings_if_dirty()
    except Exception:
        pass
    try:
        import Core.vision_grader as _vg_exit

        _vg_exit._flush_border_sig_cache(force=True)
    except Exception:
        pass

    # Ensure CPU Stage-2 polish workers (`slot_polish_1..2`) are running for any remaining Stage-2 cards.
    # Dedicated `cli.py` Stage-2 subprocesses survive independently of `slot_id`; only in-process test
    # polish threads (`_STAGE2_POLISH_FN is not None`) need to be joined before this function returns.
    if not stopped_early:
        try:
            ensure_stage2_polish_workers(db_path=eff_db_path)
            db_key_end = _db_state_key(eff_db_path)
            with _STAGE2_LOCK:
                has_inproc_threads = any(
                    k == db_key_end and t.is_alive() for (k, _s), t in _STAGE2_THREADS.items()
                )
            if has_inproc_threads:
                wait_for_stage2_polish_idle(
                    db_path=eff_db_path,
                    timeout=float(RUNTIME_CONFIG.get("stage2_drain_timeout_sec", 1800) or 1800),
                )
        except Exception:
            pass

    return {
        "ok": True,
        "worker_id": worker_id,
        "worker_pid": my_pid,
        "slices_claimed": slices_claimed,
        "cards_processed": cards_processed,
        "cards_done": cards_done,
        "cards_quarantined": cards_quarantined,
        "cards_errored": cards_errored,
        "batches_touched": sorted(batches_touched),
        "batches_completed": sorted(batches_completed),
        "claimed_item_ids": claimed_item_ids,
        "claimed_skus": claimed_skus,
        "stopped_early": stopped_early,
    }


# ==============================================================================
# STAGE-1 ID CAP + STAGE-2 CPU POLISH / PRE-GRADE QUEUE (`stage2_polish_queue`)
# ==============================================================================
MAX_CONCURRENT_ID_WORKERS = 1
STAGE1_ID_SLOT = "slot_id"
MAX_STAGE2_POLISH_WORKERS = 2
STAGE2_POLISH_SLOTS: tuple[str, ...] = tuple(f"slot_polish_{i}" for i in range(1, MAX_STAGE2_POLISH_WORKERS + 1))
STAGE2_STALE_CLAIM_TIMEOUT_SEC = 600.0
STAGE2_IDLE_EXIT_SEC = 1.5

_STAGE2_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS stage2_polish_queue (
    s2_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_name TEXT NOT NULL,
    sku TEXT NOT NULL,
    out_dir TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    source TEXT NOT NULL DEFAULT 'post_commit_auto',
    scope TEXT NOT NULL DEFAULT 'committed',
    batch_or_set TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 100,
    claimed_by TEXT,
    worker_id TEXT,
    worker_pid INTEGER,
    enqueued_at REAL NOT NULL DEFAULT 0.0,
    claimed_at REAL,
    completed_at REAL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    available_after REAL NOT NULL DEFAULT 0.0,
    result_json TEXT,
    error_msg TEXT,
    UNIQUE(batch_name, sku)
);
CREATE INDEX IF NOT EXISTS idx_stage2_status ON stage2_polish_queue(status, s2_id);
CREATE INDEX IF NOT EXISTS idx_stage2_batch ON stage2_polish_queue(batch_name, status);
"""

_STAGE2_LOCK = threading.RLock()
_STAGE2_THREADS: dict[tuple[str, str], threading.Thread] = {}
_STAGE2_POLISH_FN: Optional[Callable[..., dict]] = None


def set_stage2_polish_fn(fn: Optional[Callable[..., dict]]) -> None:
    """Injects a Stage-2 polish callable `(out_dir, sku, item_metadata=, manifest_row=) -> dict` (tests)."""
    global _STAGE2_POLISH_FN
    _STAGE2_POLISH_FN = fn


_STAGE2_SCHEMA_MIGRATED_MTIMES: dict[str, int] = {}

_STAGE2_REQUIRED_COLS: tuple[str, ...] = (
    "out_dir TEXT NOT NULL DEFAULT ''",
    "status TEXT NOT NULL DEFAULT 'pending'",
    "source TEXT NOT NULL DEFAULT 'post_commit_auto'",
    "scope TEXT NOT NULL DEFAULT 'committed'",
    "batch_or_set TEXT NOT NULL DEFAULT ''",
    "priority INTEGER NOT NULL DEFAULT 100",
    "claimed_by TEXT",
    "worker_id TEXT",
    "worker_pid INTEGER",
    "enqueued_at REAL NOT NULL DEFAULT 0.0",
    "claimed_at REAL",
    "completed_at REAL",
    "attempt_count INTEGER NOT NULL DEFAULT 0",
    "retry_count INTEGER NOT NULL DEFAULT 0",
    "available_after REAL NOT NULL DEFAULT 0.0",
    "result_json TEXT",
    "error_msg TEXT",
)


def _canonical_stage2_lane_id(lane_or_worker_id: Any) -> str:
    raw = str(lane_or_worker_id or "").strip()
    if not raw:
        return "slot_polish_1"
    base = raw.split(":", 1)[0].split("__p", 1)[0].strip()
    return base or "slot_polish_1"


def _resolve_stage2_scope_and_key(
    batch_name: str,
    *,
    scope: Optional[str] = None,
    batch_or_set: Optional[str] = None,
    source: str = "",
    out_dir: str = "",
) -> tuple[str, str]:
    bn_s = str(batch_name or "").strip()
    src_l = str(source or "").strip().lower()
    scope_l = str(scope or "").strip().lower()
    od_s = str(out_dir or "").strip()
    is_committed_dir = False
    if od_s:
        try:
            is_committed_dir = (Path(od_s) / "_COMMITTED.lock").is_file()
        except Exception:
            is_committed_dir = False

    if (
        scope_l == "committed"
        or src_l in ("post_commit_auto", "inventory_backfill", "committed_inventory")
        or bn_s in ("Committed_Inventory", "_My_Collection")
        or is_committed_dir
    ):
        eff_scope = "committed"
        eff_key = str(batch_or_set or "_My_Collection").strip() or "_My_Collection"
    else:
        eff_scope = "uncommitted_batch"
        eff_key = _normalize_batch_alias_key(batch_or_set or bn_s) or bn_s
    return eff_scope, eff_key


def _ensure_stage2_schema(conn: sqlite3.Connection, db_path: Optional[Path] = None) -> None:
    """
    Ensures `stage2_polish_queue` exists and has all v0.29-beta.6 columns/indexes WITHOUT
    running `conn.executescript()` or DDL statements on every claim call.
    """
    cache_key = ""
    cur_mtime = 0
    if db_path is not None:
        try:
            cache_key = str(db_path.resolve()).lower()
            if db_path.exists():
                cur_mtime = int(db_path.stat().st_mtime_ns)
        except OSError:
            cache_key = str(db_path).lower()
            cur_mtime = 0
        if cache_key and cur_mtime > 0 and _STAGE2_SCHEMA_MIGRATED_MTIMES.get(cache_key) == cur_mtime:
            return

    tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='stage2_polish_queue'"
    ).fetchone()
    if tbl is None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stage2_polish_queue (
                s2_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_name TEXT NOT NULL,
                sku TEXT NOT NULL,
                out_dir TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                source TEXT NOT NULL DEFAULT 'post_commit_auto',
                scope TEXT NOT NULL DEFAULT 'committed',
                batch_or_set TEXT NOT NULL DEFAULT '',
                priority INTEGER NOT NULL DEFAULT 100,
                claimed_by TEXT,
                worker_id TEXT,
                worker_pid INTEGER,
                enqueued_at REAL NOT NULL DEFAULT 0.0,
                claimed_at REAL,
                completed_at REAL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0,
                available_after REAL NOT NULL DEFAULT 0.0,
                result_json TEXT,
                error_msg TEXT,
                UNIQUE(batch_name, sku)
            )
            """
        )

    existing_cols = {
        str(r[1]).strip().lower()
        for r in conn.execute("PRAGMA table_info(stage2_polish_queue)").fetchall()
    }
    for col_def in _STAGE2_REQUIRED_COLS:
        col_name = col_def.split()[0].strip().lower()
        if col_name in existing_cols:
            continue
        try:
            conn.execute(f"ALTER TABLE stage2_polish_queue ADD COLUMN {col_def}")
            existing_cols.add(col_name)
        except sqlite3.OperationalError:
            pass

    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_stage2_batch ON stage2_polish_queue(batch_name, status)",
        "CREATE INDEX IF NOT EXISTS idx_stage2_claim_prio ON stage2_polish_queue(status, priority)",
        "CREATE INDEX IF NOT EXISTS idx_stage2_claimed_by ON stage2_polish_queue(status, claimed_by)",
    ):
        try:
            conn.execute(idx_sql)
        except sqlite3.OperationalError:
            pass

    if "s2_id" in existing_cols:
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stage2_status ON stage2_polish_queue(status, s2_id)")
        except sqlite3.OperationalError:
            pass

    if cache_key and db_path is not None:
        try:
            _STAGE2_SCHEMA_MIGRATED_MTIMES[cache_key] = int(db_path.stat().st_mtime_ns)
        except OSError:
            pass


def _is_definitive_manifest_row(manifest_row: Optional[dict]) -> bool:
    if not isinstance(manifest_row, dict):
        return False
    if str(manifest_row.get("Needs_Review", "")).strip().lower() in ("true", "1", "yes"):
        return False
    if str(manifest_row.get("Is_Graded", "False")).strip().lower() == "true":
        return False
    return str(manifest_row.get("Est_PSA") or "").strip().upper() in ("", "-", "N/A", "NONE")


def _stage2_insert_rows(
    conn: sqlite3.Connection,
    batch_name: str,
    skus: Sequence[str],
    *,
    out_dir: str = "",
    source: str = "",
    scope: Optional[str] = None,
    batch_or_set: Optional[str] = None,
    priority: int = 100,
    force_requeue: bool = False,
) -> int:
    now_ts = time.time()
    n = 0
    bn_s = str(batch_name or "").strip()
    od_s = str(out_dir or "").strip()
    src_s = str(source or "post_commit_auto").strip()
    eff_scope, eff_key = _resolve_stage2_scope_and_key(
        bn_s,
        scope=scope,
        batch_or_set=batch_or_set,
        source=src_s,
        out_dir=od_s,
    )
    prio_i = int(priority if priority is not None else 100)

    seen_skus: set[str] = set()
    for sku in skus:
        sku_s = str(sku or "").strip()
        if not sku_s:
            continue
        sku_up = sku_s.upper()
        if sku_up in seen_skus:
            continue
        seen_skus.add(sku_up)

        existing_rows = conn.execute(
            """
            SELECT rowid AS _pk_id, status, worker_pid, scope, batch_or_set, batch_name
            FROM stage2_polish_queue
            WHERE (scope = ? AND batch_or_set = ? AND UPPER(TRIM(sku)) = ?)
               OR UPPER(TRIM(sku)) = ?
            ORDER BY
              CASE status WHEN 'claimed' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END ASC,
              rowid ASC
            """,
            (eff_scope, eff_key, sku_up, sku_up),
        ).fetchall()

        if existing_rows:
            # 1. Never duplicate or clobber a SKU actively claimed by a live worker
            live_claimed = [
                r
                for r in existing_rows
                if str(r["status"] or "") == "claimed" and _is_worker_pid_alive(int(r["worker_pid"] or 0))
            ]
            if live_claimed:
                # Purge any stray duplicate pending rows for the same SKU so it cannot be double-claimed
                dup_pending_ids = [
                    int(r["_pk_id"])
                    for r in existing_rows
                    if str(r["status"] or "") == "pending"
                ]
                if dup_pending_ids:
                    ph_dp = ",".join("?" for _ in dup_pending_ids)
                    conn.execute(f"DELETE FROM stage2_polish_queue WHERE rowid IN ({ph_dp})", dup_pending_ids)
                continue

            # 2. Deduplicate already-pending rows for the same (scope, batch_or_set, sku) / SKU
            pending_rows = [r for r in existing_rows if str(r["status"] or "") == "pending"]
            if pending_rows:
                keep_pk = int(pending_rows[0]["_pk_id"])
                extra_pks = [int(r["_pk_id"]) for r in pending_rows[1:]]
                if extra_pks:
                    ph_ep = ",".join("?" for _ in extra_pks)
                    conn.execute(f"DELETE FROM stage2_polish_queue WHERE rowid IN ({ph_ep})", extra_pks)
                cur_u = conn.execute(
                    """
                    UPDATE stage2_polish_queue
                    SET scope = ?,
                        batch_or_set = ?,
                        priority = MIN(COALESCE(priority, 100), ?),
                        out_dir = CASE WHEN ? != '' THEN ? ELSE out_dir END,
                        source = CASE WHEN ? != '' THEN ? ELSE source END
                    WHERE rowid = ? AND status = 'pending'
                    """,
                    (eff_scope, eff_key, prio_i, od_s, od_s, src_s, src_s, keep_pk),
                )
                if force_requeue:
                    n += int(cur_u.rowcount or 0)
                continue

            # 3. Existing row(s) are done/failed/dead-claimed: reuse primary row in-place if eligible
            prim = existing_rows[0]
            prim_pk = int(prim["_pk_id"])
            prim_st = str(prim["status"] or "")
            if force_requeue or prim_st in ("failed", "claimed"):
                extra_ids = [int(r["_pk_id"]) for r in existing_rows[1:]]
                if extra_ids:
                    ph_ex = ",".join("?" for _ in extra_ids)
                    conn.execute(f"DELETE FROM stage2_polish_queue WHERE rowid IN ({ph_ex})", extra_ids)
                cur_r = conn.execute(
                    """
                    UPDATE stage2_polish_queue
                    SET batch_name = ?,
                        scope = ?,
                        batch_or_set = ?,
                        priority = ?,
                        status = 'pending',
                        source = ?,
                        enqueued_at = ?,
                        out_dir = CASE WHEN ? != '' THEN ? ELSE out_dir END,
                        claimed_by = NULL,
                        worker_id = NULL,
                        worker_pid = NULL,
                        claimed_at = NULL,
                        completed_at = NULL,
                        retry_count = 0,
                        available_after = 0.0,
                        error_msg = NULL
                    WHERE rowid = ?
                    """,
                    (bn_s, eff_scope, eff_key, prio_i, src_s, now_ts, od_s, od_s, prim_pk),
                )
                n += int(cur_r.rowcount or 0)
            continue

        # 4. Fresh insert (1 row per unique SKU)
        cur = conn.execute(
            """
            INSERT INTO stage2_polish_queue (
                batch_name, sku, out_dir, status, source, scope, batch_or_set, priority,
                enqueued_at, retry_count, available_after
            )
            VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, 0, 0.0)
            """,
            (bn_s, sku_s, od_s, src_s, eff_scope, eff_key, prio_i, now_ts),
        )
        n += int(cur.rowcount or 0)
    return n


def _resolve_batch_out_dir(conn: sqlite3.Connection, batch_name: str) -> str:
    try:
        r = conn.execute("SELECT out_dir FROM scan_batches WHERE batch_name = ?", (batch_name,)).fetchone()
        if r is not None and str(r["out_dir"] or "").strip():
            return str(r["out_dir"])
    except Exception:
        pass
    return str(_resolve_live_batches_dir() / sanitize_filename_part(batch_name))


def enqueue_stage2_polish(
    batch_name: str,
    skus: Sequence[str],
    *,
    source: str = "post_commit_auto",
    scope: Optional[str] = None,
    batch_or_set: Optional[str] = None,
    priority: int = 100,
    db_path: Optional[Path] = None,
    out_dir: Optional[Path | str] = None,
    start_workers: bool = True,
    force_requeue: bool = False,
    force_uncommitted: bool = False,
) -> dict[str, Any]:
    """
    Enqueues SKUs into `stage2_polish_queue` (strictly deduplicated on `(scope, batch_or_set, sku)`).
    Uncommitted `Batches/<batch>` rows are REFUSED unless `force_uncommitted=True` (explicit manual override).
    """
    eff_db_path = resolve_queue_db_path(db_path)
    clean = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
    if not batch_name or not clean:
        return {"ok": True, "batch_name": batch_name, "enqueued": 0, "workers_started": 0}
    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _ensure_stage2_schema(conn, eff_db_path)
        resolved_out_dir = str(out_dir) if out_dir is not None else _resolve_batch_out_dir(conn, batch_name)
        eff_scope, eff_key = _resolve_stage2_scope_and_key(
            batch_name,
            scope=scope,
            batch_or_set=batch_or_set,
            source=source,
            out_dir=resolved_out_dir,
        )
        if eff_scope == "uncommitted_batch" and not force_uncommitted:
            return {
                "ok": True,
                "batch_name": batch_name,
                "scope": eff_scope,
                "batch_or_set": eff_key,
                "enqueued": 0,
                "workers_started": 0,
                "skipped_uncommitted": True,
            }
        _begin_immediate_with_retry(conn)
        try:
            n = _stage2_insert_rows(
                conn,
                batch_name,
                clean,
                out_dir=resolved_out_dir,
                source=source,
                scope=eff_scope,
                batch_or_set=eff_key,
                priority=priority,
                force_requeue=force_requeue,
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()
    try:
        if str(resolved_out_dir).strip():
            od_p = Path(resolved_out_dir)
            if od_p.is_dir() and (od_p / "Batch_Inventory_Manifest.csv").is_file():
                with interprocess_file_lock(od_p / ".manifest_flush.lock", timeout=30.0):
                    _write_batch_stage2_metadata(batch_name, od_p, eff_db_path)
    except Exception:
        pass
    started = 0
    if start_workers:
        started = int(ensure_stage2_polish_workers(db_path=eff_db_path).get("workers_started") or 0)
    return {
        "ok": True,
        "batch_name": batch_name,
        "scope": eff_scope,
        "batch_or_set": eff_key,
        "enqueued": n,
        "workers_started": started,
    }


def enqueue_confirmed_skus_for_stage2(
    batch_name: str,
    skus: Sequence[str],
    *,
    db_path: Optional[Path] = None,
    force_uncommitted: bool = False,
) -> dict[str, Any]:
    """
    Legacy hook for Guided Review confirmations. In v0.29.0-beta.6+, uncommitted batches are NOT
    auto-enqueued prior to Commit unless `force_uncommitted=True` is explicitly requested.
    """
    res = enqueue_stage2_polish(
        batch_name,
        skus,
        source="user_confirmed",
        db_path=db_path,
        start_workers=bool(force_uncommitted),
        force_uncommitted=bool(force_uncommitted),
    )
    if res.get("enqueued"):
        try:
            _bump_hub_revisions("batches", "lanes")
        except Exception:
            pass
    return res


def claim_next_stage2_polish_item(
    lane_id: str,
    *,
    db_path: Optional[Path] = None,
    stale_timeout_sec: float = STAGE2_STALE_CLAIM_TIMEOUT_SEC,
) -> Optional[dict[str, Any]]:
    """
    Strictly exclusive atomic single-row claim for `stage2_polish_queue` (`slot_polish_1` vs `slot_polish_2`):
      1. Enters `_begin_immediate_with_retry(conn)` write lock.
      2. Recovers stale/dead-PID `'claimed'` rows back to `'pending'`.
      3. Selects 1 `status = 'pending'` row (`ORDER BY priority ASC, id ASC LIMIT 1`) whose SKU is not
         currently `'claimed'` by any other worker.
      4. Immediately runs `UPDATE stage2_polish_queue SET status = 'claimed', claimed_by = ?, worker_id = ?,
         worker_pid = ?, claimed_at = ? WHERE rowid = ? AND status = 'pending'`, verifies `cursor.rowcount == 1`,
         and executes explicit `conn.execute("COMMIT;")`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return None
    claimed_by = _canonical_stage2_lane_id(lane_id)
    my_pid = os.getpid()
    now_ts = time.time()

    conn = _open_queue_db(eff_db_path, ensure_schema=False)
    try:
        _ensure_stage2_schema(conn, eff_db_path)
        _begin_immediate_with_retry(conn)
        try:
            # 1. Recover stale claims from dead worker PIDs first
            for st in conn.execute(
                "SELECT rowid AS _pk_id, worker_pid, claimed_at FROM stage2_polish_queue WHERE status = 'claimed'"
            ).fetchall():
                pid_i = int(st["worker_pid"] or 0)
                dead = (pid_i <= 0) or (not _is_worker_pid_alive(pid_i))
                c_at = float(st["claimed_at"] or 0.0)
                stale = (c_at > 0.0) and ((now_ts - c_at) > float(stale_timeout_sec))
                if dead or stale:
                    conn.execute(
                        """
                        UPDATE stage2_polish_queue
                        SET status = 'pending',
                            claimed_by = NULL,
                            worker_id = NULL,
                            worker_pid = NULL,
                            claimed_at = NULL
                        WHERE rowid = ? AND status = 'claimed'
                        """,
                        (int(st["_pk_id"]),),
                    )

            # 2. Atomically select 1 pending row (ORDER BY priority ASC, id ASC LIMIT 1)
            cand = conn.execute(
                """
                SELECT s2.rowid AS _pk_id, s2.*
                FROM stage2_polish_queue s2
                WHERE s2.status = 'pending'
                  AND (s2.available_after IS NULL OR s2.available_after <= ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM stage2_polish_queue c2
                      WHERE c2.status = 'claimed'
                        AND UPPER(TRIM(c2.sku)) = UPPER(TRIM(s2.sku))
                  )
                ORDER BY COALESCE(s2.priority, 100) ASC, s2.rowid ASC
                LIMIT 1
                """,
                (now_ts,),
            ).fetchone()
            if cand is None:
                conn.execute("COMMIT;")
                return None

            row_pk = int(cand["_pk_id"])
            cur = conn.execute(
                """
                UPDATE stage2_polish_queue
                SET status = 'claimed',
                    claimed_by = ?,
                    worker_id = ?,
                    worker_pid = ?,
                    claimed_at = ?,
                    attempt_count = COALESCE(attempt_count, 0) + 1
                WHERE rowid = ? AND status = 'pending'
                """,
                (claimed_by, claimed_by, my_pid, now_ts, row_pk),
            )
            if int(cur.rowcount or 0) != 1:
                conn.execute("ROLLBACK;")
                return None
            conn.execute("COMMIT;")
            item_out = dict(cand)
            item_out.pop("_pk_id", None)
            item_out["id"] = row_pk
            item_out["s2_id"] = row_pk
            item_out["status"] = "claimed"
            item_out["claimed_by"] = claimed_by
            item_out["worker_id"] = claimed_by
            item_out["worker_pid"] = my_pid
            item_out["claimed_at"] = now_ts
            return item_out
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()


def claim_next_stage2_items(
    worker_id: str,
    *,
    limit: int = 1,
    db_path: Optional[Path] = None,
    stale_timeout_sec: float = STAGE2_STALE_CLAIM_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    claimed: list[dict[str, Any]] = []
    for _ in range(max(1, int(limit))):
        item = claim_next_stage2_polish_item(
            worker_id,
            db_path=db_path,
            stale_timeout_sec=stale_timeout_sec,
        )
        if item is None:
            break
        claimed.append(item)
    return claimed


def _merge_stage2_into_batch_outputs(
    batch_name: str,
    sku: str,
    out_dir: Path,
    *,
    status: str,
    grade_fields: dict[str, str],
    corners_file: str,
    db_path: Path,
    stage2_progress_payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Updates SQLite `scan_card_items` OUTSIDE `.manifest_flush.lock`, then acquires `<out_dir>/.manifest_flush.lock`
    ONLY for the final `<5ms` in-place CSV/JSON field patch via `patch_stage2_manifest_for_sku`.
    User-editable identity/review/pricing fields (`_USER_EDITABLE_MANIFEST_FIELDS`) are NEVER overwritten.
    """
    from Core.batch_processor import patch_stage2_manifest_for_sku

    safe_fields = {k: str(v) for k, v in (grade_fields or {}).items() if k not in _USER_EDITABLE_MANIFEST_FIELDS}
    if corners_file:
        safe_fields["Corners_File"] = str(corners_file)
    safe_fields["Stage2_Status"] = str(status)

    # 1. Update SQLite WAL row OUTSIDE `.manifest_flush.lock` so Stage-1 flush lock is never held during DB I/O
    if db_path.is_file():
        conn = _open_queue_db(db_path, ensure_schema=False)
        try:
            _begin_immediate_with_retry(conn)
            try:
                r = conn.execute(
                    "SELECT item_id, manifest_row_json, item_metadata_json FROM scan_card_items WHERE batch_name=? AND preassigned_sku=?",
                    (batch_name, sku),
                ).fetchone()
                if r is not None:
                    man = json.loads(r["manifest_row_json"] or "{}") if r["manifest_row_json"] else {}
                    im = json.loads(r["item_metadata_json"] or "{}") if r["item_metadata_json"] else {}
                    if isinstance(man, dict):
                        for fk, fv in safe_fields.items():
                            if fk not in _USER_EDITABLE_MANIFEST_FIELDS:
                                man[fk] = fv
                    if isinstance(im, dict):
                        im["stage2_status"] = str(status)
                        if "Est_PSA" in safe_fields:
                            im["est_psa"] = safe_fields["Est_PSA"]
                        if "Est_BGS" in safe_fields:
                            im["est_bgs"] = safe_fields["Est_BGS"]
                    conn.execute(
                        "UPDATE scan_card_items SET manifest_row_json=?, item_metadata_json=? WHERE item_id=?",
                        (json.dumps(man, ensure_ascii=False), json.dumps(im, ensure_ascii=False), int(r["item_id"])),
                    )
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
        finally:
            conn.close()

    # 2. Single <5ms `.manifest_flush.lock` acquisition for in-place CSV + JSON patch
    return patch_stage2_manifest_for_sku(
        out_dir,
        sku,
        status=status,
        grade_fields=safe_fields,
        corners_file=corners_file,
        stage2_progress=stage2_progress_payload,
    )


def get_stage2_progress(batch_name: Optional[str] = None, *, db_path: Optional[Path] = None) -> dict[str, dict[str, int]]:
    """Returns `{batch_name: {stage2_total, stage2_completed, stage2_failed, stage2_pending, stage2_active}}`."""
    eff_db_path = resolve_queue_db_path(db_path)
    out: dict[str, dict[str, int]] = {}
    if not eff_db_path.is_file():
        return out
    try:
        conn = _open_queue_db(eff_db_path, ensure_schema=False)
    except Exception:
        return out
    try:
        return _query_stage2_progress(conn, batch_name)
    finally:
        conn.close()


def _query_stage2_progress(conn: sqlite3.Connection, batch_name: Optional[str] = None) -> dict[str, dict[str, int]]:
    """Stage-2 per-batch counts on an already-open connection (no extra connect -> keeps summary <5ms)."""
    out: dict[str, dict[str, int]] = {}
    try:
        q = """
            SELECT batch_name,
                   COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN status='done' THEN 1 ELSE 0 END), 0) AS done,
                   COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed,
                   COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END), 0) AS pending,
                   COALESCE(SUM(CASE WHEN status='claimed' THEN 1 ELSE 0 END), 0) AS active
            FROM stage2_polish_queue {where} GROUP BY batch_name
        """
        if batch_name:
            rows = conn.execute(q.format(where="WHERE batch_name = ?"), (batch_name,)).fetchall()
        else:
            rows = conn.execute(q.format(where="")).fetchall()
        for r in rows:
            out[str(r["batch_name"])] = {
                "stage2_total": int(r["total"] or 0),
                "stage2_completed": int(r["done"] or 0),
                "stage2_failed": int(r["failed"] or 0),
                "stage2_pending": int(r["pending"] or 0),
                "stage2_active": int(r["active"] or 0),
            }
    except Exception:
        return out
    return out


def _write_batch_stage2_metadata(batch_name: str, out_dir: Path, db_path: Path) -> None:
    """Per-batch metadata: `<out_dir>/batch_stage2_progress.json` + merge into `batch_ingest_report.json`."""
    prog = get_stage2_progress(batch_name, db_path=db_path).get(batch_name) or {
        "stage2_total": 0, "stage2_completed": 0, "stage2_failed": 0, "stage2_pending": 0, "stage2_active": 0,
    }
    payload = {"batch_name": batch_name, **prog, "updated_at": datetime.now().isoformat(timespec="seconds")}
    try:
        _atomic_write_json(out_dir / "batch_stage2_progress.json", payload)
    except Exception:
        pass
    for rep_name in ("batch_ingest_report.json", "ingest_report.json"):
        rep_p = out_dir / rep_name
        if not rep_p.is_file():
            continue
        try:
            rep = json.loads(rep_p.read_text(encoding="utf-8-sig"))
            if isinstance(rep, dict):
                rep["stage2_completed"] = prog["stage2_completed"]
                rep["stage2_total"] = prog["stage2_total"]
                _atomic_write_json(rep_p, rep)
        except Exception:
            pass


def _complete_stage2_item(
    s2_id: int,
    *,
    ok: bool,
    result: dict,
    error_msg: str,
    db_path: Path,
    status: Optional[str] = None,
) -> None:
    eff_status = str(status or ("done" if ok else "failed"))
    conn = _open_queue_db(db_path, ensure_schema=False)
    try:
        _begin_immediate_with_retry(conn)
        try:
            conn.execute(
                "UPDATE stage2_polish_queue SET status=?, completed_at=?, result_json=?, error_msg=? WHERE rowid=?",
                (
                    eff_status,
                    time.time(),
                    json.dumps(result or {}, ensure_ascii=False, default=str),
                    str(error_msg or ""),
                    int(s2_id),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()


def tombstone_deleted_skus(
    batch_name: str,
    skus: Iterable[str],
    *,
    db_path: Optional[Path] = None,
    out_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Marks deleted SKUs as `status='deleted_by_user'` in `scan_card_items`, removes/cancels
    them from `stage2_polish_queue`, and records them in `.deleted_skus.json` under
    `.manifest_flush.lock` so subsequent `flush_batch_outputs_from_queue` or Stage-2 polish
    workers never resurrect deleted cards.
    """
    b_name = str(batch_name or "").strip()
    clean_skus = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
    if not b_name or not clean_skus:
        return {"ok": True, "tombstoned": 0, "stage2_cancelled": 0}

    eff_db_path = resolve_queue_db_path(db_path)
    target_out_dir = Path(out_dir) if out_dir is not None else (_resolve_live_batches_dir() / sanitize_filename_part(b_name))
    target_out_dir.mkdir(parents=True, exist_ok=True)
    flush_lock = target_out_dir / ".manifest_flush.lock"
    sku_uppers = sorted({s.upper() for s in clean_skus})

    tombstoned_cnt = 0
    s2_cancelled = 0
    with interprocess_file_lock(flush_lock, timeout=30.0):
        # 1. Persist durable per-batch tombstone set
        ts_path = target_out_dir / ".deleted_skus.json"
        existing_ts: list[str] = []
        if ts_path.is_file():
            try:
                raw_ts = json.loads(ts_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_ts, list):
                    existing_ts = [str(x).strip().upper() for x in raw_ts if str(x or "").strip()]
            except Exception:
                existing_ts = []
        merged_ts = sorted(set(existing_ts) | set(sku_uppers))
        _cfg.atomic_write_text(ts_path, json.dumps(merged_ts, indent=2), encoding="utf-8")

        # 2. Mark SQLite scan_card_items + remove from stage2_polish_queue
        if eff_db_path.exists():
            conn = _open_queue_db(eff_db_path, ensure_schema=False)
            try:
                ph = ",".join("?" for _ in sku_uppers)
                _begin_immediate_with_retry(conn)
                try:
                    cur1 = conn.execute(
                        f"UPDATE scan_card_items SET status = 'deleted_by_user' "
                        f"WHERE batch_name = ? AND UPPER(TRIM(preassigned_sku)) IN ({ph})",
                        [b_name, *sku_uppers],
                    )
                    tombstoned_cnt = int(cur1.rowcount or 0)
                    has_s2 = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stage2_polish_queue'"
                    ).fetchone()
                    if has_s2 is not None:
                        cur2 = conn.execute(
                            f"DELETE FROM stage2_polish_queue "
                            f"WHERE batch_name = ? AND UPPER(TRIM(sku)) IN ({ph})",
                            [b_name, *sku_uppers],
                        )
                        s2_cancelled = int(cur2.rowcount or 0)
                    conn.execute("COMMIT;")
                except Exception:
                    try:
                        conn.execute("ROLLBACK;")
                    except Exception:
                        pass
                    raise
            finally:
                conn.close()

    return {
        "ok": True,
        "batch_name": b_name,
        "tombstoned": tombstoned_cnt,
        "stage2_cancelled": s2_cancelled,
        "skus": sku_uppers,
    }


def _requeue_stage2_item_with_backoff(
    s2_id: int,
    *,
    error_msg: str,
    db_path: Path,
    delay_sec: float = 3.0,
    max_retries: int = 5,
) -> dict[str, Any]:
    """Requeues a retryable Stage-2 item (`status='pending'`, `retry_count + 1`, `available_after = now + 3s`) up to `max_retries`."""
    conn = _open_queue_db(db_path, ensure_schema=False)
    try:
        _ensure_stage2_schema(conn, db_path)
        _begin_immediate_with_retry(conn)
        try:
            row = conn.execute(
                "SELECT retry_count FROM stage2_polish_queue WHERE rowid = ?",
                (int(s2_id),),
            ).fetchone()
            cur_retries = int((row["retry_count"] if row is not None else 0) or 0)
            now_ts = time.time()
            if cur_retries < int(max_retries):
                next_retries = cur_retries + 1
                conn.execute(
                    """
                    UPDATE stage2_polish_queue
                    SET status = 'pending',
                        claimed_by = NULL,
                        worker_id = NULL,
                        worker_pid = NULL,
                        claimed_at = NULL,
                        retry_count = ?,
                        available_after = ?,
                        error_msg = ?
                    WHERE rowid = ?
                    """,
                    (next_retries, now_ts + float(delay_sec), str(error_msg or ""), int(s2_id)),
                )
                res_out = {"requeued": True, "retry_count": next_retries}
            else:
                conn.execute(
                    """
                    UPDATE stage2_polish_queue
                    SET status = 'failed',
                        completed_at = ?,
                        error_msg = ?
                    WHERE rowid = ?
                    """,
                    (now_ts, f"max_retries_exceeded ({max_retries}): {error_msg}", int(s2_id)),
                )
                res_out = {"requeued": False, "retry_count": cur_retries}
            conn.execute("COMMIT;")
            return res_out
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()


def process_stage2_item(item: dict[str, Any], *, db_path: Optional[Path] = None, log_cb: Optional[Callable[[str], None]] = None) -> dict:
    """
    Runs CPU-only polish for one claimed `stage2_polish_queue` row 100% OUTSIDE `.manifest_flush.lock`,
    then acquires `.manifest_flush.lock` ONCE for the final <5ms in-place CSV/JSON field patch.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    item_pk = int(item.get("id") or item.get("s2_id") or 0)
    b_name = str(item.get("batch_name") or "")
    sku_s = str(item.get("sku") or "")
    out_dir = Path(str(item.get("out_dir") or "")) if item.get("out_dir") else (
        _resolve_live_batches_dir() / sanitize_filename_part(b_name)
    )
    # Skip tombstoned / user-deleted SKUs immediately
    is_deleted = False
    ts_path = out_dir / ".deleted_skus.json"
    if ts_path.is_file():
        try:
            raw_ts = json.loads(ts_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_ts, list) and sku_s.strip().upper() in {str(x).strip().upper() for x in raw_ts}:
                is_deleted = True
        except Exception:
            pass
    if not is_deleted and eff_db_path.exists():
        conn_chk = _open_queue_db(eff_db_path, ensure_schema=False)
        try:
            del_row = conn_chk.execute(
                "SELECT 1 FROM scan_card_items WHERE batch_name = ? AND UPPER(TRIM(preassigned_sku)) = ? AND status = 'deleted_by_user' LIMIT 1",
                (b_name, sku_s.strip().upper()),
            ).fetchone()
            if del_row is not None:
                is_deleted = True
        finally:
            conn_chk.close()
    if is_deleted:
        _complete_stage2_item(item_pk, ok=True, result={"skipped": True, "reason": "deleted_by_user"}, error_msg="", db_path=eff_db_path)
        return {"ok": True, "skipped": True, "reason": "deleted_by_user", "batch_name": b_name, "sku": sku_s}
    polish_fn = _STAGE2_POLISH_FN
    if polish_fn is None:
        from Core.batch_processor import run_stage2_polish_for_sku as polish_fn  # type: ignore[no-redef]
    res: dict = {}
    err = ""
    t_item_0 = time.perf_counter()
    try:
        # Execute 100% of full-DPI image reads, perspective/crop, centering/grading math & _C.jpg save OUTSIDE lock!
        res = dict(polish_fn(out_dir, sku_s, log_cb=log_cb) or {})
        ok = bool(res.get("ok", True))
        err = str(res.get("error") or "")
    except Exception as exc:
        ok = False
        err = f"{type(exc).__name__}: {exc}"

    elapsed_s = round(max(0.001, time.perf_counter() - t_item_0), 4)
    res["elapsed_s"] = elapsed_s

    if not ok and (res.get("retryable") or res.get("reason") == "manifest_not_flushed_yet"):
        rq = _requeue_stage2_item_with_backoff(
            item_pk,
            error_msg=err or str(res.get("reason") or "manifest_not_flushed_yet"),
            db_path=eff_db_path,
            delay_sec=3.0,
            max_retries=5,
        )
        if log_cb:
            log_cb(f"  ⏳ [Stage-2] Requeued {sku_s} (unflushed manifest, retry {rq.get('retry_count')}/5)")
        return {
            "ok": False,
            "requeued": bool(rq.get("requeued")),
            "retry_count": int(rq.get("retry_count") or 0),
            "sku": sku_s,
            "batch_name": b_name,
            "error": err,
            "elapsed_s": elapsed_s,
            "lock_hold_ms": 0.0,
        }

    patch_info: dict[str, Any] = {}
    if not res.get("committed_inventory"):
        try:
            patch_info = _merge_stage2_into_batch_outputs(
                b_name,
                sku_s,
                out_dir,
                status="done" if ok else "failed",
                grade_fields=dict(res.get("grade_fields") or {}) if ok else {},
                corners_file=str(res.get("corners_file") or "") if ok else "",
                db_path=eff_db_path,
                stage2_progress_payload=None,
            )
        except Exception as w_exc:
            if log_cb:
                log_cb(f"  ⚠️ [Stage-2] Write-back failed for {sku_s}: {w_exc}")
            rq = _requeue_stage2_item_with_backoff(
                item_pk,
                error_msg=f"write_back_failed: {w_exc}",
                db_path=eff_db_path,
                delay_sec=3.0,
                max_retries=5,
            )
            return {
                "ok": False,
                "requeued": bool(rq.get("requeued")),
                "retry_count": int(rq.get("retry_count") or 0),
                "sku": sku_s,
                "batch_name": b_name,
                "error": f"write_back_failed: {w_exc}",
                "elapsed_s": elapsed_s,
                "lock_hold_ms": 0.0,
            }

    # Mark SQLite stage2_polish_queue row completed ONLY AFTER write-back succeeds!
    is_perm_missing = (not ok) and (
        bool(res.get("permanent"))
        or str(res.get("reason") or "") in ("missing_committed_front_image", "missing_front_image")
    )
    _complete_stage2_item(
        item_pk,
        ok=ok,
        result=res,
        error_msg=err,
        db_path=eff_db_path,
        status="skipped_missing_image" if is_perm_missing else None,
    )
    if not res.get("committed_inventory") and out_dir.is_dir():
        try:
            with interprocess_file_lock(out_dir / ".manifest_flush.lock", timeout=10.0):
                _write_batch_stage2_metadata(b_name, out_dir, eff_db_path)
        except Exception:
            pass
    if res.get("committed_inventory"):
        try:
            _bump_hub_revisions("inventory", "batches")
        except Exception:
            pass

    return {
        "ok": ok,
        "permanent": bool(is_perm_missing),
        "reason": str(res.get("reason") or ""),
        "skipped": res.get("skipped"),
        "sku": sku_s,
        "batch_name": b_name,
        "error": err,
        "grade_fields": dict(res.get("grade_fields") or {}) if ok else {},
        "corners_file": str(res.get("corners_file") or "") if ok else "",
        "elapsed_s": elapsed_s,
        "lock_hold_ms": float(patch_info.get("lock_hold_ms") or 0.0),
    }


def has_active_scan_queue_work(db_path: Optional[Path | str] = None) -> bool:
    """
    Returns True if ANY Stage-0/1/2 scan item is `pending`, `claimed`, or `stacked_member`
    (or an async Stage-0 staging session is currently active) across `global_scan_queue`.
    Stage-3 CPU Pre-Grade workers (`slot_polish_1..2`) remain strictly dormant while True
    unless explicitly overridden with `force=True`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    try:
        if bool(get_staging_progress(eff_db_path).get("is_staging", False)):
            return True
    except Exception:
        pass
    if not eff_db_path.is_file():
        return False
    try:
        conn = _open_readonly_queue_db(eff_db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM scan_card_items WHERE status IN ('pending', 'claimed', 'stacked_member') LIMIT 1"
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except Exception:
        return False


def _has_active_stage1_items(db_path: Path) -> bool:
    return has_active_scan_queue_work(db_path)


def run_stage2_polish_worker(
    worker_id: str,
    *,
    db_path: Optional[Path] = None,
    idle_exit_sec: float = STAGE2_IDLE_EXIT_SEC,
    keep_warm_while_stage1_active: bool = False,
    force: bool = False,
    stop_event: Optional[threading.Event] = None,
    stop_check_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], Any]] = None,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Stage-3 CPU Pre-Grade loop (`slot_polish_1..2`): remains strictly dormant while ANY
    Stage-0/1/2 scan item is `pending`/`claimed` across `global_scan_queue` unless `force=True`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    lane_id = _canonical_stage2_lane_id(worker_id)
    log_fn = log_cb or (lambda _m: None)
    processed = 0
    succeeded = 0
    skipped_missing = 0
    failed = 0
    stopped_early = False
    dormant_yield = False
    idle_since: Optional[float] = None

    while True:
        if stop_event is not None and stop_event.is_set():
            stopped_early = True
            break
        if _wait_if_paused(lane_id, pause_check_cb, stop_check_cb, log_fn):
            stopped_early = True
            break
        if not force and has_active_scan_queue_work(eff_db_path):
            dormant_yield = True
            break

        try:
            it = claim_next_stage2_polish_item(lane_id, db_path=eff_db_path)
        except Exception:
            it = None

        if it is None:
            if idle_since is None:
                idle_since = time.time()
            if (time.time() - idle_since) >= float(idle_exit_sec):
                break
            time.sleep(0.2)
            continue

        idle_since = None
        if progress_cb is not None:
            try:
                progress_cb(
                    {
                        "event": "item_claimed",
                        "worker_id": lane_id,
                        "claimed_by": lane_id,
                        "batch_name": str(it.get("batch_name") or ""),
                        "sku": str(it.get("sku") or ""),
                    }
                )
            except Exception:
                pass
        r = process_stage2_item(it, db_path=eff_db_path, log_cb=log_cb)
        processed += 1
        if r.get("ok"):
            if r.get("skipped"):
                skipped_missing += 1
            else:
                succeeded += 1
        elif str(r.get("reason") or "") in ("missing_committed_front_image", "missing_front_image") or r.get("permanent"):
            skipped_missing += 1
        else:
            failed += 1
        if progress_cb is not None:
            try:
                progress_cb(
                    {
                        "event": "item_completed",
                        "worker_id": lane_id,
                        "claimed_by": lane_id,
                        "batch_name": str(r.get("batch_name") or ""),
                        "sku": str(r.get("sku") or ""),
                        "ok": bool(r.get("ok")),
                        "grade_fields": r.get("grade_fields") or {},
                        "elapsed_s": r.get("elapsed_s", 0.0),
                        "lock_hold_ms": r.get("lock_hold_ms", 0.0),
                    }
                )
            except Exception:
                pass
    try:
        _bump_hub_revisions("batches")
    except Exception:
        pass
    return {
        "ok": True,
        "worker_id": worker_id,
        "processed": processed,
        "succeeded": succeeded,
        "skipped": skipped_missing,
        "failed": failed,
        "stopped_early": stopped_early,
        "dormant": dormant_yield,
    }


def ensure_stage2_polish_workers(
    *,
    db_path: Optional[Path] = None,
    max_workers: Optional[int] = None,
    force_in_process: bool = False,
    force: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Ensures up to `MAX_STAGE2_POLISH_WORKERS` (2) dedicated CPU-only `BELOW_NORMAL_PRIORITY_CLASS`
    `cli.py` worker subprocesses (`slot_polish_1`, `slot_polish_2`) are running ONLY when
    `has_active_scan_queue_work(db_path)` is False (or `force=True` manual override).
    """
    eff_db_path = resolve_queue_db_path(db_path)
    cap = max(1, min(MAX_STAGE2_POLISH_WORKERS, int(max_workers or MAX_STAGE2_POLISH_WORKERS)))
    s2_prog_map = get_stage2_progress(db_path=eff_db_path)
    pending = sum(int(v.get("stage2_pending") or 0) for v in s2_prog_map.values())

    if not force and has_active_scan_queue_work(eff_db_path):
        return {
            "ok": True,
            "workers_started": 0,
            "active_workers": 0,
            "slots": [],
            "pending": pending,
            "dormant": True,
            "dormant_reason": "active_scan_queue_work",
        }

    use_in_proc = (
        bool(force_in_process)
        or (_STAGE2_POLISH_FN is not None)
        or (os.environ.get("TABULAS_STAGE2_IN_PROCESS", "").strip().lower() in ("1", "true", "yes"))
    )

    if not use_in_proc:
        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
        allow_subproc_in_pytest = os.environ.get("TABULAS_ALLOW_SUBPROCESS_IN_PYTEST", "").strip().lower() in ("1", "true", "yes")
        try:
            import cli as _cli_mod

            spawn_fn = getattr(_cli_mod, "ensure_stage2_polish_subprocess_workers", None)
            spawn_is_mocked = callable(spawn_fn) and getattr(spawn_fn, "__module__", "") != "cli"
            if callable(spawn_fn) and (not in_pytest or allow_subproc_in_pytest or spawn_is_mocked):
                return spawn_fn(db_path=eff_db_path, max_workers=cap, pending_hint=pending, force=force)
        except Exception:
            pass
        if in_pytest:
            return {
                "ok": True,
                "workers_started": 0,
                "active_workers": 0,
                "slots": [],
                "pending": pending,
                "dormant": False,
                "skipped_subprocess_in_pytest": True,
            }

    db_key = _db_state_key(eff_db_path)
    started = 0
    with _STAGE2_LOCK:
        alive = [
            s
            for s in STAGE2_POLISH_SLOTS[:cap]
            if (_STAGE2_THREADS.get((db_key, s)) or None) is not None and _STAGE2_THREADS[(db_key, s)].is_alive()
        ]
        want = min(cap, max(len(alive), pending))
        for slot in STAGE2_POLISH_SLOTS[:cap]:
            if len(alive) + started >= want:
                break
            th = _STAGE2_THREADS.get((db_key, slot))
            if th is not None and th.is_alive():
                continue
            th = threading.Thread(
                target=run_stage2_polish_worker,
                name=f"tabulas-{slot}",
                kwargs={
                    "worker_id": slot,
                    "db_path": eff_db_path,
                    "force": bool(force),
                    "log_cb": log_cb,
                },
                daemon=True,
            )
            _STAGE2_THREADS[(db_key, slot)] = th
            th.start()
            started += 1
        active = [
            s
            for s in STAGE2_POLISH_SLOTS
            if (_STAGE2_THREADS.get((db_key, s)) is not None and _STAGE2_THREADS[(db_key, s)].is_alive())
        ]
    return {
        "ok": True,
        "workers_started": started,
        "active_workers": len(active),
        "slots": active,
        "pending": pending,
        "dormant": False,
    }


def _committed_row_has_front_image_on_disk(
    row: Mapping[str, Any],
    reviewed_root: Path,
) -> bool:
    """Checks whether a committed `Inventory.csv` row has an actual `_F` image on disk."""
    try:
        from Core.batch_processor import has_committed_front_image

        return bool(has_committed_front_image(row, reviewed_root))
    except Exception:
        sku_s = str(row.get("SKU") or "").strip()
        if not sku_s:
            return False
        set_name = _db.normalize_set_name(row.get("Set") or "")
        set_dir = reviewed_root / sanitize_filename_part(set_name) if set_name else reviewed_root
        search_dirs = [d for d in (set_dir, reviewed_root) if d.is_dir()]
        f_hint = str(row.get("Front_File") or "").strip()
        if f_hint:
            fn = Path(f_hint).name
            for d in search_dirs:
                if (d / fn).is_file():
                    return True
        exts = (".png", ".jpg", ".jpeg", ".webp")
        for d in search_dirs:
            for pat in (f"{sku_s}_*_F.*", f"{sku_s}_F.*", f"*_[{sku_s}]_F.*", f"*{sku_s}*_F.*"):
                for cand in d.glob(pat):
                    if cand.is_file() and cand.suffix.lower() in exts:
                        return True
        return False


def classify_committed_stage2_eligibility(
    row: Mapping[str, Any],
    reviewed_root: Optional[Path] = None,
    *,
    require_front_image: bool = True,
) -> str:
    """
    Classifies a committed `Inventory.csv` row for Stage-2 pre-grading:
      - `"graded_slab"`: `Is_Graded == True`
      - `"already_done"`: `Est_PSA`, `Centering_LR/TB`, and `_C.jpg` are all present
      - `"missing_front_image"`: needs pre-grade, but no `_F` image exists on disk
      - `"eligible"`: needs pre-grade and has a gradable `_F` image on disk
    """
    if str(row.get("Is_Graded") or "False").strip().lower() == "true":
        return "graded_slab"
    needs_grade = False
    est_psa = str(row.get("Est_PSA") or "").strip().upper()
    if est_psa in ("", "-", "N/A", "NONE", "UNGRADED"):
        needs_grade = True
    if not needs_grade:
        c_lr = str(row.get("Centering_LR") or "").strip().upper()
        c_tb = str(row.get("Centering_TB") or "").strip().upper()
        if c_lr in ("", "-", "N/A", "NONE") or c_tb in ("", "-", "N/A", "NONE"):
            needs_grade = True
    if not needs_grade:
        c_file = str(row.get("Corners_File") or "").strip()
        if not c_file:
            needs_grade = True
        elif reviewed_root is not None:
            try:
                set_name = _db.normalize_set_name(row.get("Set") or "")
                c_exists = (
                    (bool(set_name) and (reviewed_root / sanitize_filename_part(set_name) / c_file).is_file())
                    or (reviewed_root / c_file).is_file()
                )
                if not c_exists:
                    needs_grade = True
            except Exception:
                needs_grade = False
    if not needs_grade:
        return "already_done"
    if require_front_image and reviewed_root is not None and not _committed_row_has_front_image_on_disk(row, reviewed_root):
        return "missing_front_image"
    return "eligible"


def _committed_row_needs_stage2_pregrade(
    row: Mapping[str, Any],
    reviewed_root: Optional[Path] = None,
    *,
    require_front_image: bool = True,
) -> bool:
    """
    Returns True if a committed `_My_Collection` / `Inventory.csv` raw card needs Stage-2 CPU pre-grading
    AND has a gradable `_F` image on disk (when `reviewed_root` is provided and `require_front_image=True`).
    """
    return classify_committed_stage2_eligibility(
        row, reviewed_root, require_front_image=require_front_image
    ) == "eligible"


def enqueue_committed_skus_for_stage3(
    skus: Optional[Sequence[str]] = None,
    *,
    batch_name: str = "Committed_Inventory",
    db_path: Optional[Path] = None,
    force: bool = False,
    inv_rows: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    Post-Commit Stage-3 Pre-Grade Trigger:
      - Enqueues committed `_My_Collection` raw SKUs lacking `Est_PSA`, centering, or `_C.jpg`
        into `stage2_polish_queue` (`scope='committed'`, `batch_or_set='_My_Collection'`).
      - Starts `slot_polish_1..2` immediately ONLY if `has_active_scan_queue_work(db_path)` is False
        (or `force=True`); otherwise leaves them queued to wake automatically as soon as the scan queue drains!
    """
    eff_db_path = resolve_queue_db_path(db_path)
    target_skus: list[str] = []
    req_set = {str(s).strip() for s in (skus or []) if str(s or "").strip()}
    reviewed_root = Path(getattr(_db, "REVIEWED_CARDS_DIR", _cfg.get_live_set_library_root() / "_My_Collection"))

    if isinstance(inv_rows, list) and inv_rows:
        for row in inv_rows:
            if not isinstance(row, dict):
                continue
            sku_s = str(row.get("SKU") or "").strip()
            if not sku_s:
                continue
            if req_set and sku_s not in req_set:
                continue
            if not _committed_row_needs_stage2_pregrade(row, reviewed_root):
                continue
            target_skus.append(sku_s)
    else:
        try:
            inv_df = _db.load_inventory_df()
        except Exception:
            inv_df = None

        if inv_df is not None and not inv_df.empty and "SKU" in inv_df.columns:
            for _, row in inv_df.iterrows():
                sku_s = str(row.get("SKU") or "").strip()
                if not sku_s:
                    continue
                if req_set and sku_s not in req_set:
                    continue
                if not _committed_row_needs_stage2_pregrade(row, reviewed_root):
                    continue
                target_skus.append(sku_s)
        elif req_set:
            target_skus = sorted(req_set)

    enq_cnt = 0
    if target_skus:
        eq = enqueue_stage2_polish(
            batch_name or "Committed_Inventory",
            target_skus,
            source="post_commit_auto",
            scope="committed",
            batch_or_set="_My_Collection",
            priority=50,
            db_path=eff_db_path,
            out_dir="",
            start_workers=False,
            force_requeue=False,
        )
        enq_cnt = int(eq.get("enqueued") or 0)

    w_res = ensure_stage2_polish_workers(db_path=eff_db_path, force=force)
    return {
        "ok": True,
        "enqueued": enq_cnt,
        "matched_skus": target_skus,
        "workers_started": int(w_res.get("workers_started") or 0),
        "dormant": bool(w_res.get("dormant", False)),
        "slots": list(w_res.get("slots") or []),
    }


def enqueue_batch_for_manual_pregrade(
    batch_name: str,
    skus: Optional[Sequence[str]] = None,
    *,
    out_dir: Optional[Path | str] = None,
    db_path: Optional[Path] = None,
    only_unfinished: bool = False,
    force_uncommitted: bool = True,
    force_workers: bool = False,
) -> dict[str, Any]:
    """
    Explicit manual override (`📐 Re-Grade Batch` / `Grade Unfinished Cards` with `force_uncommitted=True`):
    enqueues non-graded cards from an uncommitted `Batches/<batch_name>` folder into `stage2_polish_queue`
    and wakes `slot_polish_1..2` (respecting active Stage-1 scan dormancy unless `force_workers=True`).
    """
    eff_db_path = resolve_queue_db_path(db_path)
    bn_s = str(batch_name or "").strip()
    if not bn_s or not force_uncommitted:
        return {"ok": True, "batch_name": bn_s, "enqueued": 0, "matched_skus": [], "workers_started": 0, "dormant": False, "slots": []}

    live_batches = _resolve_live_batches_dir()
    if out_dir is not None and str(out_dir).strip():
        b_dir = Path(out_dir)
    else:
        cand_exact = live_batches / bn_s
        cand_san = live_batches / sanitize_filename_part(bn_s)
        b_dir = cand_exact if cand_exact.is_dir() else cand_san

    req_set = {str(s).strip() for s in (skus or []) if str(s or "").strip()}
    tombstones: set[str] = set()
    ts_p = b_dir / ".deleted_skus.json"
    if ts_p.is_file():
        try:
            raw_ts = json.loads(ts_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_ts, list):
                tombstones = {str(x).strip().upper() for x in raw_ts if str(x or "").strip()}
        except Exception:
            pass

    target_skus: list[str] = []
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if man_p.is_file():
        try:
            with man_p.open("r", encoding="utf-8-sig", newline="") as mf:
                for drow in csv.DictReader(mf):
                    sku_d = str(drow.get("SKU") or "").strip()
                    if not sku_d or sku_d.upper() in tombstones:
                        continue
                    if req_set and sku_d not in req_set:
                        continue
                    if str(drow.get("Is_Graded") or "False").strip().lower() == "true":
                        continue
                    if only_unfinished:
                        est_p = str(drow.get("Est_PSA") or "").strip().upper()
                        c_lr = str(drow.get("Centering_LR") or "").strip().upper()
                        c_tb = str(drow.get("Centering_TB") or "").strip().upper()
                        c_f = str(drow.get("Corners_File") or "").strip()
                        has_c = bool(c_f) and (b_dir / c_f).is_file()
                        if est_p not in ("", "-", "N/A", "NONE", "UNGRADED") and c_lr not in ("", "-", "N/A", "NONE") and c_tb not in ("", "-", "N/A", "NONE") and has_c:
                            continue
                    target_skus.append(sku_d)
        except Exception:
            target_skus = sorted(req_set)
    elif req_set:
        target_skus = sorted(req_set)

    enq_cnt = 0
    if target_skus:
        eq = enqueue_stage2_polish(
            bn_s,
            target_skus,
            source="manual_regrade_batch",
            scope="uncommitted_batch",
            batch_or_set=_normalize_batch_alias_key(bn_s) or bn_s,
            priority=10,
            db_path=eff_db_path,
            out_dir=b_dir,
            start_workers=False,
            force_requeue=True,
            force_uncommitted=True,
        )
        enq_cnt = int(eq.get("enqueued") or 0)

    w_res = ensure_stage2_polish_workers(db_path=eff_db_path, force=force_workers) if target_skus else {"workers_started": 0, "dormant": False, "slots": []}
    return {
        "ok": True,
        "batch_name": bn_s,
        "enqueued": enq_cnt,
        "matched_skus": target_skus,
        "workers_started": int(w_res.get("workers_started") or 0),
        "dormant": bool(w_res.get("dormant", False)),
        "slots": list(w_res.get("slots") or []),
    }


def wait_for_stage2_polish_idle(*, db_path: Optional[Path] = None, timeout: float = 60.0) -> bool:
    """Blocks until all Stage-2 items (`pending + claimed == 0`) and any in-process polish threads complete."""
    eff_db_path = resolve_queue_db_path(db_path)
    db_key = _db_state_key(eff_db_path)
    deadline = time.time() + max(0.1, float(timeout))
    while time.time() < deadline:
        with _STAGE2_LOCK:
            ths = [t for (k, _s), t in _STAGE2_THREADS.items() if k == db_key and t.is_alive()]
        if ths:
            ths[0].join(timeout=min(0.25, max(0.01, deadline - time.time())))
            continue
        prog_all = get_stage2_progress(db_path=eff_db_path)
        rem = sum(int(v.get("stage2_pending") or 0) + int(v.get("stage2_active") or 0) for v in prog_all.values())
        if rem <= 0:
            return True
        time.sleep(min(0.15, max(0.01, deadline - time.time())))
    return False


def reconcile_missing_stage2_items(
    *,
    db_path: Optional[Path] = None,
    release_orphaned_claimed: bool = True,
    include_uncommitted: bool = False,
) -> dict[str, Any]:
    """
    Recovers any orphaned `'claimed'` rows in `scan_card_items` and `stage2_polish_queue`
    whose `worker_pid` is genuinely dead (or stale past `STAGE2_STALE_CLAIM_TIMEOUT_SEC`) back
    to `'pending'` WITHOUT ever releasing rows owned by a live worker PID, and NEVER auto-enqueues
    uncommitted `Batches/<batch>` manifests unless `include_uncommitted=True`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return {"ok": True, "released_stage1": 0, "released_stage2": 0, "reconciled_stage2": 0}

    released_s1 = 0
    released_s2 = 0
    reconciled_s2 = 0
    now_ts = time.time()

    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _ensure_stage2_schema(conn, eff_db_path)
        _begin_immediate_with_retry(conn)
        try:
            # 1. Recover orphaned claimed Stage-1 items (only dead PIDs)
            s1_claimed = conn.execute(
                "SELECT item_id, worker_pid FROM scan_card_items WHERE status = 'claimed'"
            ).fetchall()
            s1_to_release: list[int] = []
            for r in s1_claimed:
                pid_v = int(r["worker_pid"] or 0)
                if pid_v <= 0 or not _is_worker_pid_alive(pid_v):
                    s1_to_release.append(int(r["item_id"]))
            if s1_to_release:
                ph1 = ",".join("?" for _ in s1_to_release)
                cur1 = conn.execute(
                    f"""
                    UPDATE scan_card_items
                    SET status = 'pending',
                        worker_id = NULL,
                        worker_pid = NULL,
                        claimed_at = NULL,
                        heartbeat_at = NULL
                    WHERE status = 'claimed' AND item_id IN ({ph1})
                    """,
                    s1_to_release,
                )
                released_s1 = int(cur1.rowcount or 0)

            # 2. Recover orphaned claimed Stage-2 items (NEVER release a live worker_pid's active claim!)
            s2_claimed = conn.execute(
                "SELECT rowid AS _pk_id, worker_pid, claimed_at FROM stage2_polish_queue WHERE status = 'claimed'"
            ).fetchall()
            s2_to_release: list[int] = []
            for r in s2_claimed:
                pid_v = int(r["worker_pid"] or 0)
                c_at = float(r["claimed_at"] or 0.0)
                dead = (pid_v <= 0) or (not _is_worker_pid_alive(pid_v))
                stale = (c_at > 0.0) and ((now_ts - c_at) > float(STAGE2_STALE_CLAIM_TIMEOUT_SEC))
                if dead or stale:
                    s2_to_release.append(int(r["_pk_id"]))
            if s2_to_release:
                ph2 = ",".join("?" for _ in s2_to_release)
                cur2 = conn.execute(
                    f"""
                    UPDATE stage2_polish_queue
                    SET status = 'pending',
                        claimed_by = NULL,
                        worker_id = NULL,
                        worker_pid = NULL,
                        claimed_at = NULL
                    WHERE status = 'claimed' AND rowid IN ({ph2})
                    """,
                    s2_to_release,
                )
                released_s2 = int(cur2.rowcount or 0)

            # 3. Only backfill uncommitted batches if explicitly requested (`include_uncommitted=True`)
            if include_uncommitted:
                existing_s2_map: dict[tuple[str, str], str] = {
                    (str(r["batch_name"]), str(r["sku"])): str(r["status"] or "")
                    for r in conn.execute("SELECT batch_name, sku, status FROM stage2_polish_queue").fetchall()
                }
                deleted_s1_keys: set[tuple[str, str]] = {
                    (str(r["batch_name"]), str(r["preassigned_sku"]).strip().upper())
                    for r in conn.execute(
                        "SELECT batch_name, preassigned_sku FROM scan_card_items WHERE status = 'deleted_by_user'"
                    ).fetchall()
                    if str(r["preassigned_sku"] or "").strip()
                }
                done_rows = conn.execute(
                    """
                    SELECT batch_name, preassigned_sku, manifest_row_json
                    FROM scan_card_items
                    WHERE status = 'done'
                    ORDER BY batting_order ASC, scan_index ASC
                    """
                ).fetchall()

                missing_by_batch: dict[str, list[str]] = {}
                requeue_keys: list[tuple[str, str]] = []
                for dr in done_rows:
                    bn = str(dr["batch_name"] or "").strip()
                    if not bn:
                        continue
                    raw_json = str(dr["manifest_row_json"] or "").strip()
                    if not raw_json:
                        continue
                    try:
                        mrow = json.loads(raw_json)
                    except Exception:
                        continue
                    if not isinstance(mrow, dict):
                        continue
                    if not _is_definitive_manifest_row(mrow):
                        continue
                    if str(mrow.get("Stage2_Status") or "").strip().lower() == "done":
                        continue
                    sku_s = str(dr["preassigned_sku"] or mrow.get("SKU") or "").strip()
                    if not sku_s or (bn, sku_s.upper()) in deleted_s1_keys:
                        continue
                    if (bn, sku_s) in existing_s2_map:
                        continue
                    existing_s2_map[(bn, sku_s)] = "pending"
                    missing_by_batch.setdefault(bn, []).append(sku_s)

                try:
                    live_batches_dir = _resolve_live_batches_dir()
                    if live_batches_dir.is_dir():
                        for b_dir in sorted(live_batches_dir.iterdir()):
                            if not b_dir.is_dir() or (b_dir / "_COMMITTED.lock").is_file():
                                continue
                            man_p = b_dir / "Batch_Inventory_Manifest.csv"
                            if not man_p.is_file():
                                continue
                            bn_disk = b_dir.name
                            tombstones: set[str] = set()
                            ts_p = b_dir / ".deleted_skus.json"
                            if ts_p.is_file():
                                try:
                                    raw_ts = json.loads(ts_p.read_text(encoding="utf-8-sig"))
                                    if isinstance(raw_ts, list):
                                        tombstones = {str(x).strip().upper() for x in raw_ts if str(x or "").strip()}
                                except Exception:
                                    pass
                            try:
                                with man_p.open("r", encoding="utf-8-sig", newline="") as mf:
                                    for drow in csv.DictReader(mf):
                                        sku_d = str(drow.get("SKU") or "").strip()
                                        if not sku_d:
                                            continue
                                        if sku_d.upper() in tombstones or (bn_disk, sku_d.upper()) in deleted_s1_keys:
                                            continue
                                        if not _is_definitive_manifest_row(drow):
                                            continue
                                        cur_st = existing_s2_map.get((bn_disk, sku_d))
                                        if cur_st in ("done", "failed"):
                                            requeue_keys.append((bn_disk, sku_d))
                                            existing_s2_map[(bn_disk, sku_d)] = "pending"
                                        elif cur_st is None:
                                            existing_s2_map[(bn_disk, sku_d)] = "pending"
                                            missing_by_batch.setdefault(bn_disk, []).append(sku_d)
                            except Exception:
                                pass
                except Exception:
                    pass

                for bn_rq, sku_rq in requeue_keys:
                    cur_rq = conn.execute(
                        """
                        UPDATE stage2_polish_queue
                        SET status = 'pending',
                            claimed_by = NULL,
                            worker_id = NULL,
                            worker_pid = NULL,
                            claimed_at = NULL,
                            completed_at = NULL,
                            retry_count = 0,
                            available_after = 0.0,
                            error_msg = NULL
                        WHERE batch_name = ? AND sku = ? AND status IN ('done', 'failed')
                        """,
                        (bn_rq, sku_rq),
                    )
                    reconciled_s2 += int(cur_rq.rowcount or 0)

                for bn, skus_list in missing_by_batch.items():
                    b_out = _resolve_batch_out_dir(conn, bn)
                    reconciled_s2 += _stage2_insert_rows(
                        conn,
                        bn,
                        skus_list,
                        out_dir=b_out,
                        source="stage2_reconcile",
                        force_requeue=False,
                    )

            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()

    _bump_hub_revisions("lanes", "scan_staging")
    return {
        "ok": True,
        "released_stage1": released_s1,
        "released_stage2": released_s2,
        "reconciled_stage2": reconciled_s2,
    }


def resume_scan_queue(
    *,
    db_path: Optional[Path] = None,
    auto_spawn_workers: bool = True,
) -> dict[str, Any]:
    """
    Clears any queue/lane pause flags, recovers orphaned `'claimed'` rows back to `'pending'`
    without re-staging or changing pre-assigned SKUs, reconciles missing Stage-2 rows for
    confirmed cards, and spawns `slot_id` (if Stage-1 `pending > 0`) + `slot_polish_1..2`
    (if Stage-2 `queued > 0`) registered in Task Monitor.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    clear_all_scan_queue_pause_states(eff_db_path)

    reconcile_res = reconcile_missing_stage2_items(db_path=eff_db_path, release_orphaned_claimed=True)
    summary_before = get_active_queue_summary(db_path=eff_db_path)

    s1_spawn: dict[str, Any] = {"ok": True, "workers_started": 0}
    s2_spawn: dict[str, Any] = {"ok": True, "workers_started": 0}

    if auto_spawn_workers:
        if int(summary_before.get("pending_cards") or 0) > 0:
            try:
                import cli as _cli_mod

                ensure_s1_fn = getattr(_cli_mod, "ensure_global_scan_queue_workers", None)
                if callable(ensure_s1_fn):
                    s1_spawn = ensure_s1_fn(db_path=eff_db_path)
            except Exception as exc:
                s1_spawn = {"ok": False, "error": str(exc), "workers_started": 0}

        if int(summary_before.get("stage2_queued") or 0) > 0:
            try:
                s2_spawn = ensure_stage2_polish_workers(db_path=eff_db_path)
            except Exception as exc:
                s2_spawn = {"ok": False, "error": str(exc), "workers_started": 0}

    summary_after = get_active_queue_summary(db_path=eff_db_path)
    _bump_hub_revisions("lanes", "scan_staging")
    return {
        "ok": True,
        "success": True,
        "reconcile_result": reconcile_res,
        "stage1_spawn": s1_spawn,
        "stage2_spawn": s2_spawn,
        "active_queue_summary": summary_after,
    }


def pause_scan_queue(
    *,
    db_path: Optional[Path] = None,
    reason: str = "Paused by user — click Resume Queue to continue",
) -> dict[str, Any]:
    """Sets the clean queue pause signal for active `slot_id` / `slot_polish_*` workers."""
    eff_db_path = resolve_queue_db_path(db_path)
    _write_queue_pause_flag(eff_db_path, reason=reason)
    paused_lanes: list[str] = []

    try:
        cli_mod = sys.modules.get("cli")
        default_live_db = resolve_queue_db_path(None)
        if cli_mod is not None and str(eff_db_path).lower() == str(default_live_db).lower():
            pause_fn = getattr(cli_mod, "pause_active_job", None)
            get_s1_fn = getattr(cli_mod, "_get_running_scan_slots", None)
            get_s2_fn = getattr(cli_mod, "_get_running_stage2_polish_slots", None)
            slots_to_pause: list[str] = []
            if callable(get_s1_fn):
                slots_to_pause.extend(list(get_s1_fn() or []))
            if callable(get_s2_fn):
                slots_to_pause.extend(list(get_s2_fn() or []))
            for sk in dict.fromkeys(slots_to_pause):
                if callable(pause_fn) and pause_fn(lane=sk, reason=reason):
                    paused_lanes.append(sk)
    except Exception:
        pass

    _bump_hub_revisions("lanes", "scan_staging")
    return {
        "ok": True,
        "success": True,
        "paused_lanes": paused_lanes,
        "active_queue_summary": get_active_queue_summary(db_path=eff_db_path),
    }


def reset_scan_queue(*, db_path: Optional[Path] = None) -> dict[str, Any]:
    """
    Stops active queue workers and clears ONLY `global_scan_queue.sqlite3` +
    `.batch_processing.lock` on 0-completed batches while 100% preserving
    `Data/batch_scope_assignments.json`.
    """
    eff_db_path = resolve_queue_db_path(db_path)
    stopped_lanes: list[str] = []

    try:
        cli_mod = sys.modules.get("cli")
        default_live_db = resolve_queue_db_path(None)
        if cli_mod is not None and str(eff_db_path).lower() == str(default_live_db).lower():
            stop_fn = getattr(cli_mod, "stop_active_job", None)
            get_s1_fn = getattr(cli_mod, "_get_running_scan_slots", None)
            get_s2_fn = getattr(cli_mod, "_get_running_stage2_polish_slots", None)
            slots_to_stop: list[str] = []
            if callable(get_s1_fn):
                slots_to_stop.extend(list(get_s1_fn() or []))
            if callable(get_s2_fn):
                slots_to_stop.extend(list(get_s2_fn() or []))
            for sk in dict.fromkeys(slots_to_stop):
                if callable(stop_fn):
                    stop_fn(lane=sk, wait_timeout=3.0)
                    stopped_lanes.append(sk)
    except Exception:
        pass

    _clear_queue_pause_flag(eff_db_path)

    cleared_locks: list[str] = []
    if eff_db_path.is_file():
        try:
            conn = _open_readonly_queue_db(eff_db_path)
            try:
                rows = conn.execute(
                    """
                    SELECT b.batch_name, b.out_dir,
                           COALESCE(SUM(CASE WHEN i.status = 'done' THEN 1 ELSE 0 END), 0) AS done_cnt
                    FROM scan_batches b
                    LEFT JOIN scan_card_items i ON i.batch_name = b.batch_name
                    GROUP BY b.batch_id
                    """
                ).fetchall()
                for r in rows:
                    out_dir_s = str(r["out_dir"] or "").strip()
                    if int(r["done_cnt"] or 0) == 0 and out_dir_s:
                        _clear_queue_batch_lockfiles(Path(out_dir_s))
                        cleared_locks.append(str(r["batch_name"]))
            finally:
                conn.close()
        except Exception:
            pass

    for suffix in ("", "-wal", "-shm"):
        p_del = Path(str(eff_db_path) + suffix)
        try:
            p_del.unlink(missing_ok=True)
        except Exception:
            pass

    _bump_hub_revisions("lanes", "scan_staging")
    return {
        "ok": True,
        "success": True,
        "stopped_lanes": stopped_lanes,
        "cleared_locks": cleared_locks,
        "preserved_assignments": True,
        "active_queue_summary": get_active_queue_summary(db_path=eff_db_path),
    }


def _normalize_batch_alias_key(name: Any) -> str:
    """Normalizes spaced vs. underscored batch names to a single lowercase comparison key."""
    s = str(name or "").strip()
    if not s:
        return ""
    san = sanitize_filename_part(s)
    base = san if (san and san != "Unknown") else s
    return re.sub(r"[\s_]+", "_", base).strip("_").lower()


def _build_batch_name_aliases(batch_name: str) -> list[str]:
    """Returns deduplicated spaced, underscored, and sanitized aliases for `batch_name`."""
    bn = str(batch_name or "").strip()
    if not bn:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)

    _add(bn)
    bn_san = sanitize_filename_part(bn)
    if bn_san and bn_san != "Unknown":
        _add(bn_san)
    _add(re.sub(r"\s+", "_", bn))
    _add(bn.replace(" ", "_"))
    _add(bn.replace("_-_", " - ").replace("_", " "))
    _add(re.sub(r"\s+", " ", bn.replace("_", " ")))
    return out


def _batch_names_match_alias(cand_bn: Any, target_bn: Any) -> bool:
    c = str(cand_bn or "").strip()
    t = str(target_bn or "").strip()
    if not c or not t:
        return False
    if c.lower() == t.lower():
        return True
    ck = _normalize_batch_alias_key(c)
    tk = _normalize_batch_alias_key(t)
    return bool(ck and tk and ck == tk)


def _match_batch_names_in_queue_db(conn: sqlite3.Connection, batch_name: str) -> list[sqlite3.Row]:
    """Matches `scan_batches` rows by exact `batch_name` OR space/underscore-normalized `sanitize_filename_part`."""
    bn = str(batch_name or "").strip()
    if not bn:
        return []
    matched: list[sqlite3.Row] = []
    for r in conn.execute("SELECT * FROM scan_batches").fetchall():
        r_bn = str(r["batch_name"] or "").strip()
        r_out = str(r["out_dir"] or "").strip()
        r_out_name = Path(r_out).name if r_out else ""
        if _batch_names_match_alias(r_bn, bn) or (r_out_name and _batch_names_match_alias(r_out_name, bn)):
            matched.append(r)
    # Sort exact match first if multiple
    matched.sort(key=lambda r: (0 if str(r["batch_name"] or "").strip() == bn else 1, int(r["batch_id"] or 0)))
    return matched


def clear_stale_completed_batch_for_redrop(
    batch_name: str,
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """
    Clears a historical completed/cancelled/cleared SQLite batch record when a folder with
    the same name (or space/underscore alias) is physically present in `Incoming_Scans` and NOT
    actively staging, running, or mid-claim. Uses explicit `COMMIT;` on `isolation_level=None`.
    Returns True if one or more stale rows were cleared.
    """
    bn = str(batch_name or "").strip()
    if not bn:
        return False
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.exists():
        return False
    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _begin_immediate_with_retry(conn)
        try:
            matched_rows = _match_batch_names_in_queue_db(conn, bn)
            if not matched_rows:
                conn.execute("ROLLBACK;")
                return False
            deletable_names: list[str] = []
            for b_row in matched_rows:
                r_bn = str(b_row["batch_name"] or "").strip()
                st = str(b_row["status"] or "").strip()
                if st in ("staging", "staged", "running"):
                    continue
                active_cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM scan_card_items WHERE batch_name = ? AND status IN ('pending', 'claimed', 'stacked_member')",
                    (r_bn,),
                ).fetchone()
                if active_cnt_row is not None and int(active_cnt_row["cnt"] or 0) > 0:
                    continue
                deletable_names.append(r_bn)
            if not deletable_names:
                conn.execute("ROLLBACK;")
                return False
            for r_bn in deletable_names:
                for alias_bn in _build_batch_name_aliases(r_bn):
                    try:
                        conn.execute("DELETE FROM stage2_polish_queue WHERE batch_name = ?", (alias_bn,))
                    except sqlite3.OperationalError:
                        pass
                conn.execute("DELETE FROM scan_card_items WHERE batch_name = ?", (r_bn,))
                conn.execute("DELETE FROM scan_batches WHERE batch_name = ?", (r_bn,))
            conn.execute("COMMIT;")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            return False
    finally:
        conn.close()


def cancel_and_remove_batch_from_queue(
    batch_name: str,
    *,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Safely cancels and deletes ALL pending, claimed, stacked_member, and completed SQLite
    rows for `batch_name` (including space vs. underscore aliases such as `Toploaders - ...`
    vs `Toploaders_-_...`) across `stage2_polish_queue`, `scan_card_items`, and `scan_batches`.
    Returns prior batch config & SKU block metadata so `reprocess-from-scratch` can preserve
    scope rules and SKU blocks cleanly without SQLITE_BUSY or WinError 32.
    """
    bn = str(batch_name or "").strip()
    bn_san = sanitize_filename_part(bn) if bn else ""
    out_info: dict[str, Any] = {
        "ok": True,
        "batch_name": bn,
        "canonical_batch_name": bn,
        "removed_items": 0,
        "removed_stage2": 0,
        "removed_batch": False,
        "prior_batch": None,
    }
    if not bn:
        return out_info

    def _matches_target(cand_bn: str) -> bool:
        return _batch_names_match_alias(cand_bn, bn)

    with _STAGING_LOCK:
        for active_map in _ACTIVE_SESSIONS_BY_DB.values():
            if not isinstance(active_map, dict):
                continue
            for sess in active_map.values():
                if not isinstance(sess, dict):
                    continue
                pend = sess.get("pending_specs")
                if isinstance(pend, OrderedDict) or isinstance(pend, dict):
                    for k_p in list(pend.keys()):
                        if _matches_target(k_p):
                            pend.pop(k_p, None)
                elif isinstance(pend, list):
                    sess["pending_specs"] = [
                        sp for sp in pend if not _matches_target(str(sp.get("batch_name") or ""))
                    ]

    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return out_info

    conn = _open_queue_db(eff_db_path, ensure_schema=True)
    try:
        _begin_immediate_with_retry(conn)
        try:
            matched_rows = _match_batch_names_in_queue_db(conn, bn)
            target_names = list(
                dict.fromkeys(
                    [
                        *_build_batch_name_aliases(bn),
                        *(str(r["batch_name"]) for r in matched_rows if r["batch_name"]),
                    ]
                )
            )
            if matched_rows:
                b_dict = dict(matched_rows[0])
                out_info["canonical_batch_name"] = str(b_dict.get("batch_name") or bn)
                try:
                    b_dict["scope_filters"] = json.loads(b_dict.get("scope_filters_json") or "[]")
                except Exception:
                    b_dict["scope_filters"] = []
                try:
                    b_dict["batch_config"] = json.loads(b_dict.get("batch_config_json") or "{}")
                except Exception:
                    b_dict["batch_config"] = {}
                out_info["prior_batch"] = b_dict

            # Also include any orphaned item/stage2 batch_names matching sanitized name
            for tbl_chk in ("scan_card_items", "stage2_polish_queue"):
                try:
                    for dr in conn.execute(f"SELECT DISTINCT batch_name FROM {tbl_chk}").fetchall():
                        db_bn = str(dr[0] or "").strip()
                        if _matches_target(db_bn) and db_bn not in target_names:
                            target_names.append(db_bn)
                except sqlite3.OperationalError:
                    pass

            for t_bn in target_names:
                try:
                    cur_s2 = conn.execute("DELETE FROM stage2_polish_queue WHERE batch_name = ?", (t_bn,))
                    out_info["removed_stage2"] += int(cur_s2.rowcount or 0)
                except sqlite3.OperationalError:
                    pass

                cur_it = conn.execute("DELETE FROM scan_card_items WHERE batch_name = ?", (t_bn,))
                out_info["removed_items"] += int(cur_it.rowcount or 0)

                cur_b = conn.execute("DELETE FROM scan_batches WHERE batch_name = ?", (t_bn,))
                if int(cur_b.rowcount or 0) > 0:
                    out_info["removed_batch"] = True

            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
    finally:
        conn.close()

    _bump_hub_revisions("batches", "lanes")
    return out_info


# ==============================================================================
# v0.27.0-beta.25 — USER EDIT QUEUE SYNC & MULTIFEED QUARANTINE REVIEW / RESTORE
# ==============================================================================
def sync_user_card_edits_to_queue(
    batch_name: str,
    updated_rows_by_sku: dict[str, dict[str, Any]],
    items_meta_by_sku: Optional[dict[str, dict[str, Any]]] = None,
    *,
    db_path: Optional[Path] = None,
) -> int:
    """
    Syncs user Guided Review / Batch Table edits (`Print_Run == ""`, `Subset_Parallel`,
    `Manual_Override = "True"`, `Needs_Review`, etc.) directly into SQLite `scan_card_items`
    so subsequent `flush_batch_outputs_from_queue` calls never overwrite user-edited fields.
    """
    b_name = str(batch_name or "").strip()
    if not b_name or not updated_rows_by_sku:
        return 0
    eff_db_path = resolve_queue_db_path(db_path)
    if not eff_db_path.is_file():
        return 0

    meta_by_sku = items_meta_by_sku or {}
    updated_cnt = 0
    conn = _open_queue_db(eff_db_path, ensure_schema=False)
    try:
        _begin_immediate_with_retry(conn)
        try:
            for sku_s, row_dict in updated_rows_by_sku.items():
                sku_clean = str(sku_s or "").strip()
                if not sku_clean or not isinstance(row_dict, dict):
                    continue
                q_row = conn.execute(
                    "SELECT item_id, manifest_row_json, item_metadata_json FROM scan_card_items WHERE batch_name = ? AND UPPER(TRIM(preassigned_sku)) = ? LIMIT 1",
                    (b_name, sku_clean.upper()),
                ).fetchone()
                if q_row is None:
                    continue
                man = json.loads(q_row["manifest_row_json"] or "{}") if q_row["manifest_row_json"] else {}
                im = json.loads(q_row["item_metadata_json"] or "{}") if q_row["item_metadata_json"] else {}
                if isinstance(man, dict):
                    for k_u in _USER_EDITABLE_MANIFEST_FIELDS:
                        if k_u in row_dict:
                            man[k_u] = str(row_dict[k_u] if row_dict[k_u] is not None else "")
                    if "OCR_Signals" in row_dict:
                        man["OCR_Signals"] = str(row_dict["OCR_Signals"] or "")
                m_up = meta_by_sku.get(sku_clean)
                if isinstance(im, dict) and isinstance(m_up, dict):
                    for mk in (
                        "manual_override",
                        "explicit_print_run_cleared",
                        "deferred_front_file",
                        "deferred_back_file",
                        "pending_rename",
                        "is_fb_swapped",
                        "fb_swap_reason",
                        "front_rotation_cw",
                        "back_rotation_cw",
                        "preview_f_path",
                        "preview_b_path",
                    ):
                        if mk in m_up:
                            im[mk] = m_up[mk]
                conn.execute(
                    "UPDATE scan_card_items SET manifest_row_json = ?, item_metadata_json = ? WHERE item_id = ?",
                    (json.dumps(man, ensure_ascii=False), json.dumps(im, ensure_ascii=False), int(q_row["item_id"])),
                )
                updated_cnt += 1
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
    finally:
        conn.close()
    return updated_cnt


def _resolve_live_input_dir(input_dir: Optional[Path] = None) -> Path:
    if input_dir is not None:
        return Path(input_dir)
    live_sl = _cfg.get_live_set_library_root()
    cfg_in = getattr(_cfg, "INPUT_PATH", None)
    init_sl = getattr(_cfg, "_INITIAL_SET_LIBRARY_ROOT", None)
    if cfg_in is not None:
        p_in = Path(cfg_in)
        if init_sl is not None and p_in == Path(init_sl) / "Unprocessed_Cards" / "Incoming_Scans" and live_sl != Path(init_sl):
            return live_sl / "Unprocessed_Cards" / "Incoming_Scans"
        return p_in
    return live_sl / "Unprocessed_Cards" / "Incoming_Scans"


def _resolve_live_archive_dir(archive_dir: Optional[Path] = None) -> Path:
    if archive_dir is not None:
        return Path(archive_dir)
    fn_arc = getattr(_cfg, "get_live_archive_root", None)
    if callable(fn_arc):
        return Path(fn_arc())
    env_arc = os.environ.get("TABULAS_ARCHIVE_DIR")
    if env_arc:
        return Path(env_arc)
    return Path(getattr(_cfg, "ARCHIVE_DIR", _cfg.get_live_base_dir() / "Archive"))


def _get_quarantine_roots(batches_dir: Path) -> list[Path]:
    roots: list[Path] = []
    for sub in ("_Quarantine_Multifeeds", "Quarantined_Multifeeds"):
        cand = batches_dir / sub
        roots.append(cand)
    return roots


def _build_quarantine_item_urls(item_id: str, has_back: bool) -> tuple[str, str]:
    from urllib.parse import quote as _q_url

    q_id = _q_url(item_id, safe="")
    f_url = f"/api/multifeeds/image?id={q_id}&side=F"
    b_url = f"/api/multifeeds/image?id={q_id}&side=B" if has_back else ""
    return f_url, b_url


def _collect_quarantine_records_internal(
    *,
    batches_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """
    Collects all currently quarantined multifeed pairs on disk (`_Quarantine_Multifeeds/<batch>/`),
    enriched with metadata from `_quarantine_manifest.json`, `scan_batches` (`pre_quarantined_events`),
    `scan_card_items` (`status='quarantined_multifeed'`), and `<batch>/ingest_report.json`.
    """
    from Core.batch_processor import pair_scan_folder_inputs

    eff_batches = Path(batches_dir) if batches_dir is not None else _resolve_live_batches_dir()
    eff_db = resolve_queue_db_path(db_path)

    # 1. Gather DB metadata hints indexed by `(safe_batch_lower, filename_lower)`
    db_meta_by_file: dict[tuple[str, str], dict[str, Any]] = {}
    batch_display_names: dict[str, str] = {}
    if eff_db.is_file():
        try:
            conn = _open_queue_db(eff_db, ensure_schema=False)
            try:
                has_b = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_batches'").fetchone()
                if has_b is not None:
                    for br in conn.execute("SELECT batch_name, batch_config_json, updated_at FROM scan_batches").fetchall():
                        bn_s = str(br["batch_name"] or "").strip()
                        safe_seg = sanitize_filename_part(bn_s).lower()
                        batch_display_names.setdefault(safe_seg, bn_s)
                        try:
                            bcfg = json.loads(br["batch_config_json"] or "{}")
                        except Exception:
                            bcfg = {}
                        ts_iso = datetime.fromtimestamp(float(br["updated_at"] or time.time())).isoformat(timespec="seconds")
                        for ev in (bcfg.get("pre_quarantined_events") or []):
                            if not isinstance(ev, dict):
                                continue
                            q_files = [Path(str(p)).name for p in (ev.get("quarantined_files") or ev.get("files") or []) if str(p or "").strip()]
                            meta_ev = {
                                "batch_name": bn_s,
                                "reason": str(ev.get("reason") or "multifeed_detected"),
                                "signals": [str(s) for s in (ev.get("signals") or []) if str(s or "").strip()],
                                "confidence": float(ev.get("confidence", 0.0) or 0.0),
                                "quarantined_at": str(ev.get("quarantined_at") or ts_iso),
                                "paired_files": q_files,
                            }
                            for qf in q_files:
                                db_meta_by_file[(safe_seg, qf.lower())] = meta_ev

                has_i = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_card_items'").fetchone()
                if has_i is not None:
                    for ir in conn.execute(
                        "SELECT item_id, batch_name, preassigned_sku, source_key, unit_json, error_msg, completed_at FROM scan_card_items WHERE status = 'quarantined_multifeed'"
                    ).fetchall():
                        bn_i = str(ir["batch_name"] or "").strip()
                        safe_i = sanitize_filename_part(bn_i).lower()
                        batch_display_names.setdefault(safe_i, bn_i)
                        ts_i = datetime.fromtimestamp(float(ir["completed_at"] or time.time())).isoformat(timespec="seconds")
                        u_files: list[str] = []
                        try:
                            uj = json.loads(ir["unit_json"] or "{}")
                            if uj.get("front_path"):
                                u_files.append(Path(str(uj["front_path"])).name)
                            if uj.get("back_path"):
                                u_files.append(Path(str(uj["back_path"])).name)
                        except Exception:
                            pass
                        if not u_files and ir["source_key"]:
                            u_files.append(Path(str(ir["source_key"])).name)
                        meta_ir = {
                            "batch_name": bn_i,
                            "reason": str(ir["error_msg"] or "post_ocr_multifeed"),
                            "signals": ["post_ocr_multifeed"],
                            "confidence": 0.88,
                            "quarantined_at": ts_i,
                            "paired_files": u_files,
                            "item_id": int(ir["item_id"]),
                            "preassigned_sku": str(ir["preassigned_sku"] or ""),
                        }
                        for uf in u_files:
                            db_meta_by_file.setdefault((safe_i, uf.lower()), meta_ir)
            finally:
                conn.close()
        except Exception:
            pass

    # 2. Also inspect `<batches_dir>/<batch>/ingest_report.json` if present
    if eff_batches.is_dir():
        for child_d in eff_batches.iterdir():
            if not child_d.is_dir() or child_d.name.startswith("_") or child_d.name == "Quarantined_Multifeeds":
                continue
            rep_p = child_d / "ingest_report.json"
            if not rep_p.is_file():
                continue
            try:
                rep_d = json.loads(rep_p.read_text(encoding="utf-8-sig"))
                bn_r = str(rep_d.get("batch_name") or child_d.name)
                safe_r = child_d.name.lower()
                batch_display_names.setdefault(safe_r, bn_r)
                ts_r = str(rep_d.get("generated_at") or "")
                for ev in (rep_d.get("multifeeds") or []):
                    if not isinstance(ev, dict):
                        continue
                    q_files = [Path(str(p)).name for p in (ev.get("quarantined_files") or ev.get("files") or []) if str(p or "").strip()]
                    meta_r = {
                        "batch_name": bn_r,
                        "reason": str(ev.get("reason") or "multifeed_detected"),
                        "signals": [str(s) for s in (ev.get("signals") or []) if str(s or "").strip()],
                        "confidence": float(ev.get("confidence", 0.0) or 0.0),
                        "quarantined_at": str(ev.get("quarantined_at") or ts_r),
                        "paired_files": q_files,
                    }
                    for qf in q_files:
                        db_meta_by_file.setdefault((safe_r, qf.lower()), meta_r)
            except Exception:
                continue

    records_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for q_root in _get_quarantine_roots(eff_batches):
        if not q_root.is_dir():
            continue
        for b_dir in sorted(q_root.iterdir(), key=lambda p: p.name.lower()):
            if not b_dir.is_dir():
                continue
            safe_seg = b_dir.name
            safe_low = safe_seg.lower()
            claimed_files_low: set[str] = set()

            # 2a. Explicit sidecar `.{batch}_quarantine_manifest.json` (or legacy `_quarantine_manifest.json`) entries whose file(s) still exist on disk
            sidecar_man_p = b_dir.parent / f".{b_dir.name}_quarantine_manifest.json"
            q_man_p = sidecar_man_p if sidecar_man_p.is_file() else (b_dir / "_quarantine_manifest.json")
            if q_man_p.is_file():
                try:
                    raw_qm = json.loads(q_man_p.read_text(encoding="utf-8-sig"))
                except Exception:
                    raw_qm = []
                if isinstance(raw_qm, list):
                    for entry in raw_qm:
                        if not isinstance(entry, dict):
                            continue
                        f_fn = Path(str(entry.get("front_file") or "")).name
                        b_fn = Path(str(entry.get("back_file") or "")).name
                        f_path = (b_dir / f_fn) if f_fn else None
                        b_path = (b_dir / b_fn) if b_fn else None
                        if f_path is None or not f_path.is_file():
                            continue
                        has_b_file = b_path is not None and b_path.is_file()
                        if not has_b_file:
                            b_fn = ""
                            b_path = None
                        item_id = str(entry.get("id") or f"{safe_seg}::{f_fn}")
                        if item_id in seen_ids:
                            continue
                        seen_ids.add(item_id)
                        claimed_files_low.add(f_fn.lower())
                        if b_fn:
                            claimed_files_low.add(b_fn.lower())

                        db_hint = db_meta_by_file.get((safe_low, f_fn.lower()), {})
                        b_disp = str(entry.get("batch_name") or db_hint.get("batch_name") or batch_display_names.get(safe_low) or safe_seg)
                        sigs = [str(s) for s in (entry.get("signals") or db_hint.get("signals") or []) if str(s or "").strip()]
                        rsn = str(entry.get("reason") or db_hint.get("reason") or (", ".join(sigs) if sigs else "multifeed_detected"))
                        conf = round(float(entry.get("confidence") if entry.get("confidence") is not None else (db_hint.get("confidence") or 0.0)), 4)
                        q_at = str(entry.get("quarantined_at") or db_hint.get("quarantined_at") or datetime.fromtimestamp(f_path.stat().st_mtime).isoformat(timespec="seconds"))
                        f_url, b_url = _build_quarantine_item_urls(item_id, bool(b_fn))
                        records_out.append(
                            {
                                "id": item_id,
                                "batch_name": b_disp,
                                "safe_batch_dir": safe_seg,
                                "quarantine_dir": b_dir,
                                "front_file": f_fn,
                                "back_file": b_fn,
                                "front_path": f_path,
                                "back_path": b_path,
                                "front_url": f_url,
                                "back_url": b_url,
                                "reason": rsn,
                                "signals": sigs,
                                "confidence": conf,
                                "quarantined_at": q_at,
                                "db_item_id": db_hint.get("item_id"),
                            }
                        )

            # 2b. Discover any remaining image/PDF scan pairs on disk inside `b_dir` (legacy / test-seeded)
            img_exts = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".pdf"}
            leftover_files = [
                p for p in sorted(b_dir.iterdir(), key=lambda x: x.name.lower())
                if p.is_file() and p.suffix.lower() in img_exts and p.name.lower() not in claimed_files_low
            ]
            if leftover_files:
                try:
                    paired_units, orphan_units = pair_scan_folder_inputs(b_dir)
                except Exception:
                    paired_units, orphan_units = [], []

                for u in paired_units:
                    f_fn = u.front_path.name
                    b_fn = u.back_path.name if (u.back_path is not None and u.back_path != u.front_path and u.back_path.is_file()) else ""
                    if f_fn.lower() in claimed_files_low:
                        continue
                    claimed_files_low.add(f_fn.lower())
                    if b_fn:
                        claimed_files_low.add(b_fn.lower())
                    item_id = f"{safe_seg}::{f_fn}"
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    db_hint = db_meta_by_file.get((safe_low, f_fn.lower())) or (db_meta_by_file.get((safe_low, b_fn.lower())) if b_fn else None) or {}
                    b_disp = str(db_hint.get("batch_name") or batch_display_names.get(safe_low) or safe_seg)
                    sigs = [str(s) for s in (db_hint.get("signals") or []) if str(s or "").strip()]
                    rsn = str(db_hint.get("reason") or (", ".join(sigs) if sigs else "multifeed_detected"))
                    conf = round(float(db_hint.get("confidence") or 0.85), 4)
                    q_at = str(db_hint.get("quarantined_at") or datetime.fromtimestamp(u.front_path.stat().st_mtime).isoformat(timespec="seconds"))
                    f_url, b_url = _build_quarantine_item_urls(item_id, bool(b_fn or u.unit_type == "pdf"))
                    records_out.append(
                        {
                            "id": item_id,
                            "batch_name": b_disp,
                            "safe_batch_dir": safe_seg,
                            "quarantine_dir": b_dir,
                            "front_file": f_fn,
                            "back_file": b_fn,
                            "front_path": u.front_path,
                            "back_path": u.back_path if b_fn else (u.front_path if u.unit_type == "pdf" else None),
                            "front_url": f_url,
                            "back_url": b_url,
                            "reason": rsn,
                            "signals": sigs,
                            "confidence": conf,
                            "quarantined_at": q_at,
                            "db_item_id": db_hint.get("item_id"),
                        }
                    )

                for orph in orphan_units:
                    f_fn = orph.path.name
                    if f_fn.lower() in claimed_files_low:
                        continue
                    claimed_files_low.add(f_fn.lower())
                    item_id = f"{safe_seg}::{f_fn}"
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    db_hint = db_meta_by_file.get((safe_low, f_fn.lower()), {})
                    b_disp = str(db_hint.get("batch_name") or batch_display_names.get(safe_low) or safe_seg)
                    sigs = [str(s) for s in (db_hint.get("signals") or []) if str(s or "").strip()]
                    rsn = str(db_hint.get("reason") or "multifeed_detected")
                    conf = round(float(db_hint.get("confidence") or 0.85), 4)
                    q_at = str(db_hint.get("quarantined_at") or datetime.fromtimestamp(orph.path.stat().st_mtime).isoformat(timespec="seconds"))
                    f_url, _ = _build_quarantine_item_urls(item_id, False)
                    records_out.append(
                        {
                            "id": item_id,
                            "batch_name": b_disp,
                            "safe_batch_dir": safe_seg,
                            "quarantine_dir": b_dir,
                            "front_file": f_fn,
                            "back_file": "",
                            "front_path": orph.path,
                            "back_path": None,
                            "front_url": f_url,
                            "back_url": "",
                            "reason": rsn,
                            "signals": sigs,
                            "confidence": conf,
                            "quarantined_at": q_at,
                            "db_item_id": db_hint.get("item_id"),
                        }
                    )

    return records_out


def list_quarantined_multifeeds(
    *,
    batches_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Returns `{ "ok": True, "items": [...] }` matching Shared API Contract #1."""
    internal_recs = _collect_quarantine_records_internal(batches_dir=batches_dir, db_path=db_path)
    items = [
        {
            "id": r["id"],
            "batch_name": r["batch_name"],
            "front_file": r["front_file"],
            "back_file": r["back_file"],
            "front_url": r["front_url"],
            "back_url": r["back_url"],
            "reason": r["reason"],
            "signals": list(r["signals"]),
            "confidence": float(r["confidence"]),
            "quarantined_at": r["quarantined_at"],
        }
        for r in internal_recs
    ]
    return {"ok": True, "items": items}


def resolve_quarantined_multifeed_image(
    item_id: str = "",
    *,
    side: str = "F",
    batch_name: str = "",
    filename: str = "",
    batches_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Safely resolves a quarantined multifeed front/back image path with strict path-traversal
    containment under `_Quarantine_Multifeeds` / `Quarantined_Multifeeds`.
    """
    eff_batches = (Path(batches_dir) if batches_dir is not None else _resolve_live_batches_dir()).resolve()
    allowed_q_roots = [r.resolve() for r in _get_quarantine_roots(eff_batches)]

    def _check_safe(cand_p: Path) -> Optional[Path]:
        try:
            rp = cand_p.resolve()
        except (OSError, ValueError):
            return None
        for qr in allowed_q_roots:
            try:
                if rp.is_relative_to(qr) and rp.is_file():
                    return rp
            except (OSError, ValueError):
                continue
        return None

    # Reject any explicit traversal tokens immediately
    for raw_arg in (item_id, batch_name, filename):
        s_arg = str(raw_arg or "")
        if ".." in s_arg or "\x00" in s_arg:
            return {"status": 403, "error": "Forbidden quarantine path."}

    side_u = str(side or "F").strip().upper()
    if side_u not in ("F", "B"):
        side_u = "F"

    if item_id:
        recs = _collect_quarantine_records_internal(batches_dir=eff_batches, db_path=db_path)
        hit = next((r for r in recs if r["id"] == item_id), None)
        if hit is None:
            return {"status": 404, "error": f"Quarantined item not found: {item_id}"}
        target_p = hit["back_path"] if side_u == "B" else hit["front_path"]
        if target_p is None:
            return {"status": 404, "error": f"Side {side_u} not available for {item_id}"}
        safe_p = _check_safe(Path(target_p))
        if safe_p is None:
            return {"status": 403, "error": "Quarantine file outside allowed directory."}
        is_pdf = safe_p.suffix.lower() == ".pdf"
        return {
            "status": 200,
            "path": safe_p,
            "root_dir": safe_p.parent,
            "is_pdf": is_pdf,
            "pdf_page": 1 if (is_pdf and side_u == "B") else 0,
        }

    if batch_name and filename:
        if "/" in filename or "\\" in filename or "/" in batch_name or "\\" in batch_name:
            return {"status": 403, "error": "Forbidden path separator."}
        safe_seg = sanitize_filename_part(batch_name)
        for qr in allowed_q_roots:
            for seg in (batch_name, safe_seg):
                cand = qr / seg / filename
                safe_p = _check_safe(cand)
                if safe_p is not None:
                    return {
                        "status": 200,
                        "path": safe_p,
                        "root_dir": safe_p.parent,
                        "is_pdf": safe_p.suffix.lower() == ".pdf",
                        "pdf_page": 0,
                    }
        return {"status": 404, "error": "Quarantined image not found."}

    return {"status": 400, "error": "Missing id or (batch, file) parameters."}


def _prune_quarantine_metadata_and_db(
    removed_recs: list[dict[str, Any]],
    *,
    new_db_item_status: str,
    eff_batches: Path,
    eff_db: Path,
) -> None:
    """Removes restored/deleted entries from `_quarantine_manifest.json`, `ingest_report.json`, and SQLite."""
    by_qdir: dict[Path, set[str]] = defaultdict(set)
    by_batch_files: dict[str, set[str]] = defaultdict(set)
    db_item_ids: list[int] = []

    for r in removed_recs:
        by_qdir[r["quarantine_dir"]].add(r["id"])
        bn = r["batch_name"]
        if r["front_file"]:
            by_batch_files[bn].add(r["front_file"].lower())
        if r["back_file"]:
            by_batch_files[bn].add(r["back_file"].lower())
        if r.get("db_item_id") is not None:
            db_item_ids.append(int(r["db_item_id"]))

    for q_dir, id_set in by_qdir.items():
        for man_p in (q_dir.parent / f".{q_dir.name}_quarantine_manifest.json", q_dir / "_quarantine_manifest.json"):
            if man_p.is_file():
                try:
                    raw_m = json.loads(man_p.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_m, list):
                        kept = [x for x in raw_m if isinstance(x, dict) and str(x.get("id") or "") not in id_set]
                        if kept:
                            _cfg.atomic_write_text(man_p, json.dumps(kept, indent=2, ensure_ascii=False), encoding="utf-8")
                        else:
                            man_p.unlink(missing_ok=True)
                except Exception:
                    pass
        try:
            if q_dir.is_dir() and not any(q_dir.iterdir()):
                q_dir.rmdir()
                (q_dir.parent / f".{q_dir.name}_quarantine_manifest.json").unlink(missing_ok=True)
        except Exception:
            pass

    # Clean `ingest_report.json` / `batch_ingest_report.json`
    for bn, fset in by_batch_files.items():
        b_out = eff_batches / sanitize_filename_part(bn)
        for rep_nm in ("ingest_report.json", "batch_ingest_report.json"):
            rp = b_out / rep_nm
            if not rp.is_file():
                continue
            try:
                rep_obj = json.loads(rp.read_text(encoding="utf-8-sig"))
                if isinstance(rep_obj, dict) and isinstance(rep_obj.get("multifeeds"), list):
                    kept_mf = []
                    for ev in rep_obj["multifeeds"]:
                        ev_files = {
                            Path(str(p)).name.lower()
                            for p in ((ev.get("quarantined_files") or []) + (ev.get("files") or []))
                            if str(p or "").strip()
                        }
                        if not (ev_files & fset):
                            kept_mf.append(ev)
                    rep_obj["multifeeds"] = kept_mf
                    rep_obj["pre_quarantined_count"] = len(kept_mf)
                    _atomic_write_json(rp, rep_obj)
            except Exception:
                pass

    if eff_db.is_file():
        conn = _open_queue_db(eff_db, ensure_schema=False)
        try:
            _begin_immediate_with_retry(conn)
            try:
                for bn, fset in by_batch_files.items():
                    br = conn.execute(
                        "SELECT batch_config_json, pre_quarantined_count FROM scan_batches WHERE batch_name = ?",
                        (bn,),
                    ).fetchone()
                    if br is not None:
                        try:
                            bcfg = json.loads(br["batch_config_json"] or "{}")
                        except Exception:
                            bcfg = {}
                        old_evs = list(bcfg.get("pre_quarantined_events") or [])
                        new_evs = []
                        removed_n = 0
                        for ev in old_evs:
                            ev_files = {
                                Path(str(p)).name.lower()
                                for p in ((ev.get("quarantined_files") or []) + (ev.get("files") or []))
                                if str(p or "").strip()
                            }
                            if ev_files & fset:
                                removed_n += 1
                            else:
                                new_evs.append(ev)
                        bcfg["pre_quarantined_events"] = new_evs
                        new_pq = max(0, int(br["pre_quarantined_count"] or 0) - max(removed_n, 1))
                        conn.execute(
                            "UPDATE scan_batches SET batch_config_json = ?, pre_quarantined_count = ? WHERE batch_name = ?",
                            (json.dumps(bcfg, ensure_ascii=False), new_pq if new_evs else 0, bn),
                        )
                if db_item_ids and new_db_item_status:
                    ph = ",".join("?" for _ in db_item_ids)
                    conn.execute(
                        f"UPDATE scan_card_items SET status = ? WHERE item_id IN ({ph})",
                        [new_db_item_status, *db_item_ids],
                    )
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
        finally:
            conn.close()


def _is_batch_already_committed(
    batch_name: str,
    eff_batches: Path,
    eff_db: Path,
    inventory_path: Optional[Path] = None,
) -> bool:
    """Determines whether `batch_name` was already committed (requiring `<batch_name>_Restored`)."""
    safe_b = sanitize_filename_part(batch_name)
    out_dir = eff_batches / safe_b
    if (out_dir / "_COMMITTED.lock").is_file():
        return True
    if out_dir.is_dir():
        return False

    # `out_dir` does not exist under `Batches/` — check `Inventory.csv` (v0.24 + legacy fallback) for committed history
    if inventory_path is not None:
        inv_cands = [Path(inventory_path)]
    else:
        live_inv = _cfg.get_live_inventory_file() if hasattr(_cfg, "get_live_inventory_file") else (_cfg.get_live_base_dir() / "Data" / "Inventory_Management" / "Inventory.csv")
        inv_cands = [live_inv, _cfg.get_live_base_dir() / "Data" / "Inventory.csv"]
    for inv_p in inv_cands:
        if inv_p.is_file():
            try:
                with open(inv_p, "r", encoding="utf-8-sig", newline="") as fh:
                    rdr = csv.DictReader(fh)
                    for r in rdr:
                        sb = str(r.get("Source_Batch") or r.get("Batch") or "").strip()
                        if sb.lower() == batch_name.lower() or sanitize_filename_part(sb).lower() == safe_b.lower():
                            return True
            except Exception:
                pass

    # If SQLite has a `completed` scan_batches row whose `out_dir` was removed after commit, treat as committed
    if eff_db.is_file():
        try:
            conn = _open_queue_db(eff_db, ensure_schema=False)
            try:
                row = conn.execute("SELECT status FROM scan_batches WHERE batch_name = ?", (batch_name,)).fetchone()
                if row is not None and str(row["status"] or "") == "completed":
                    return True
            finally:
                conn.close()
        except Exception:
            pass
    return False


def restore_quarantined_multifeeds(
    ids: Sequence[str],
    *,
    batches_dir: Optional[Path] = None,
    input_dir: Optional[Path] = None,
    inventory_path: Optional[Path] = None,
    db_path: Optional[Path] = None,
    start_workers: bool = False,
) -> dict[str, Any]:
    """
    Restores false-positive quarantined scan pair(s):
      - If original batch is uncommitted: moves files back into `Incoming_Scans/<batch_name>`,
        whitelists them against re-quarantine, reserves next SKUs, and queues `pending` items
        in `scan_card_items` for Stage-1 ID.
      - If original batch was already committed: restores files into
        `Incoming_Scans/<batch_name>_Restored` with `.multifeed_whitelist.json`.
    Returns `{ "ok": True, "restored_count": int, "target_batches": list[str] }`.
    """
    from Core.batch_processor import ScanCardUnit, detect_holder_type, _extract_trailing_int
    from Core.multifeed_detector import add_files_to_multifeed_whitelist, add_multifeed_allowlist_entries

    req_ids = [str(x).strip() for x in (ids or []) if str(x or "").strip()]
    if not req_ids:
        return {"ok": True, "succeeded": 0, "failed": 0, "errors": [], "restored_count": 0, "target_batches": [], "reserved_skus": []}

    eff_batches = Path(batches_dir) if batches_dir is not None else _resolve_live_batches_dir()
    eff_input = _resolve_live_input_dir(input_dir)
    eff_db = resolve_queue_db_path(db_path)

    all_recs = _collect_quarantine_records_internal(batches_dir=eff_batches, db_path=eff_db)
    rec_by_id = {r["id"]: r for r in all_recs}

    restored_recs: list[dict[str, Any]] = []
    target_batches: list[str] = []
    reserved_skus: list[str] = []
    errors_out: list[str] = []
    failed_count = 0

    def _move_collision_safe(src_p: Path, dst_dir: Path) -> Path:
        dst_dir.mkdir(parents=True, exist_ok=True)
        # Strip trailing `_1` quarantine collision suffix if original name is free
        dst_p = dst_dir / src_p.name
        if dst_p.exists():
            idx = 1
            while True:
                cand = dst_dir / f"{src_p.stem}_restored{idx}{src_p.suffix}"
                if not cand.exists():
                    dst_p = cand
                    break
                idx += 1
        shutil.move(str(src_p), str(dst_p))
        return dst_p

    for req_id in req_ids:
        rec = rec_by_id.get(req_id)
        if rec is None:
            failed_count += 1
            errors_out.append(f"Quarantined item '{req_id}' not found.")
            continue
        f_src: Optional[Path] = rec.get("front_path")
        b_src: Optional[Path] = rec.get("back_path")
        if f_src is None or not f_src.is_file():
            continue

        orig_batch = str(rec["batch_name"] or rec["safe_batch_dir"]).strip()
        is_committed = _is_batch_already_committed(orig_batch, eff_batches, eff_db, inventory_path=inventory_path)

        if is_committed:
            restored_batch_name = f"{orig_batch}_Restored"
            dst_folder = eff_input / sanitize_filename_part(restored_batch_name)
            moved_f = _move_collision_safe(f_src, dst_folder)
            moved_names = [moved_f.name]
            if b_src is not None and b_src != f_src and b_src.is_file():
                moved_b = _move_collision_safe(b_src, dst_folder)
                moved_names.append(moved_b.name)
            add_files_to_multifeed_whitelist(dst_folder, moved_names)
            add_multifeed_allowlist_entries(
                [
                    {
                        "batch_name": restored_batch_name,
                        "front_path": moved_f,
                        "back_path": moved_b if (b_src is not None and b_src != f_src and b_src.is_file()) else None,
                        "source_key": moved_f.name,
                    }
                    for moved_b in ([moved_f] if False else [dst_folder / moved_names[1] if len(moved_names) > 1 else None])
                ],
                reason="user_restored_committed",
            )
            restored_recs.append(rec)
            if restored_batch_name not in target_batches:
                target_batches.append(restored_batch_name)
            continue

        # Uncommitted target batch: restore into batch's source folder & enqueue Stage-1 ID item with reserved SKU
        safe_b = sanitize_filename_part(orig_batch)
        out_dir = eff_batches / safe_b
        out_dir.mkdir(parents=True, exist_ok=True)

        src_folder = eff_input / safe_b
        if eff_db.is_file():
            try:
                conn_chk = _open_queue_db(eff_db, ensure_schema=False)
                try:
                    b_row = conn_chk.execute("SELECT folder_path FROM scan_batches WHERE batch_name = ?", (orig_batch,)).fetchone()
                    if b_row is not None and str(b_row["folder_path"] or "").strip():
                        src_folder = Path(str(b_row["folder_path"]))
                finally:
                    conn_chk.close()
            except Exception:
                pass

        moved_f = _move_collision_safe(f_src, src_folder)
        moved_b: Optional[Path] = None
        moved_names = [moved_f.name]
        if b_src is not None and b_src != f_src and b_src.is_file():
            moved_b = _move_collision_safe(b_src, src_folder)
            moved_names.append(moved_b.name)
        add_files_to_multifeed_whitelist(src_folder, moved_names)

        # Clear any `MULTIFEED_DELETED` checkpoint entry in `<out_dir>/.processed_pdfs.json`
        cp_file = out_dir / ".processed_pdfs.json"
        if cp_file.is_file():
            try:
                cp_map = json.loads(cp_file.read_text(encoding="utf-8-sig"))
                if isinstance(cp_map, dict):
                    dirty_cp = False
                    for k_cp in list(cp_map.keys()):
                        if k_cp.lower() in {n.lower() for n in moved_names} or cp_map.get(k_cp) == "MULTIFEED_DELETED":
                            if k_cp.lower() in {n.lower() for n in moved_names}:
                                del cp_map[k_cp]
                                dirty_cp = True
                    if dirty_cp:
                        _atomic_write_json(cp_file, cp_map)
            except Exception:
                pass

        # Build `ScanCardUnit`, reserve next SKU, and insert/re-activate `pending` row in SQLite `scan_card_items`
        u_type = "pdf" if moved_f.suffix.lower() == ".pdf" else ("png_pair" if moved_f.suffix.lower() == ".png" else "jpg_pair")
        h_type = detect_holder_type(moved_f, parent_folder=src_folder)
        unit_obj = ScanCardUnit(
            unit_type=u_type,
            front_path=moved_f,
            back_path=moved_b,
            source_key=moved_f.name,
            holder_type=h_type,
            scan_feed="flatbed" if h_type == "flatbed" else ("auto_pdf" if u_type == "pdf" else "fanfold_0deg"),
            numeric_index=_extract_trailing_int(moved_f.stem),
            single_sided=(moved_b is None and u_type != "pdf"),
            multifeed_whitelisted=True,
        )
        unit_payload = serialize_scan_card_unit(unit_obj)
        unit_payload["multifeed_whitelisted"] = True

        # Reuse existing preassigned_sku from the quarantined DB row when valid & unclaimed
        # (never decrementing the global SKU counter if higher SKUs were already issued).
        reused_sku = ""
        db_item_id = rec.get("db_item_id")
        if db_item_id is not None and eff_db.is_file():
            try:
                conn_sku_chk = _open_queue_db(eff_db, ensure_schema=False)
                try:
                    row_sku = conn_sku_chk.execute(
                        "SELECT preassigned_sku FROM scan_card_items WHERE item_id = ?",
                        (int(db_item_id),),
                    ).fetchone()
                    cand_sku = str(row_sku["preassigned_sku"] or "").strip() if row_sku is not None else ""
                    if cand_sku:
                        other_holder = conn_sku_chk.execute(
                            "SELECT item_id FROM scan_card_items WHERE preassigned_sku = ? AND item_id != ? AND status != 'quarantined_multifeed' LIMIT 1",
                            (cand_sku, int(db_item_id)),
                        ).fetchone()
                        if other_holder is None:
                            reused_sku = cand_sku
                finally:
                    conn_sku_chk.close()
            except Exception:
                reused_sku = ""
        if reused_sku and inventory_path is not None and Path(inventory_path).is_file():
            try:
                inv_df_chk = _db.load_inventory_df()
                if not inv_df_chk.empty and "SKU" in inv_df_chk.columns:
                    if reused_sku in set(inv_df_chk["SKU"].astype(str).str.strip().tolist()):
                        reused_sku = ""
            except Exception:
                pass

        if reused_sku:
            new_sku = reused_sku
        else:
            sku_int = _db.reserve_next_sku_int(1)
            new_sku = f"{sku_int:07d}"
        reserved_skus.append(new_sku)

        add_multifeed_allowlist_entries(
            [
                {
                    "batch_name": orig_batch,
                    "front_path": moved_f,
                    "back_path": moved_b,
                    "source_key": moved_f.name,
                    "sku": new_sku,
                }
            ],
            reason="user_restored",
        )

        init_queue_db(eff_db)
        conn_q = _open_queue_db(eff_db, ensure_schema=True)
        try:
            _begin_immediate_with_retry(conn_q)
            try:
                now_ts = time.time()
                b_existing = conn_q.execute(
                    "SELECT batting_order, total_cards, first_sku, last_sku FROM scan_batches WHERE batch_name = ?",
                    (orig_batch,),
                ).fetchone()
                max_idx_row = conn_q.execute(
                    "SELECT COALESCE(MAX(scan_index), -1) AS mx FROM scan_card_items WHERE batch_name = ?",
                    (orig_batch,),
                ).fetchone()
                next_scan_idx = int((max_idx_row["mx"] if max_idx_row is not None else -1) + 1)

                if b_existing is not None:
                    b_order = int(b_existing["batting_order"] or 1)
                    prev_tot = int(b_existing["total_cards"] or 0)
                    first_s = str(b_existing["first_sku"] or new_sku)
                    conn_q.execute(
                        """
                        UPDATE scan_batches
                        SET folder_path = ?, out_dir = ?, status = 'staged',
                            total_cards = ?, first_sku = ?, last_sku = ?,
                            updated_at = ?, completed_at = NULL
                        WHERE batch_name = ?
                        """,
                        (str(src_folder), str(out_dir), prev_tot + 1, first_s, new_sku, now_ts, orig_batch),
                    )
                else:
                    max_ord_row = conn_q.execute("SELECT COALESCE(MAX(batting_order), 0) AS mo FROM scan_batches").fetchone()
                    b_order = int((max_ord_row["mo"] if max_ord_row is not None else 0) + 1)
                    conn_q.execute(
                        """
                        INSERT INTO scan_batches (
                            batch_name, folder_path, out_dir, batting_order, status,
                            scope_mode, scope_filters_json, batch_config_json,
                            shared_learned_state_json, total_cards, pre_quarantined_count,
                            first_sku, last_sku, created_at, updated_at, completed_at
                        ) VALUES (?, ?, ?, ?, 'staged', 'all', '[]', '{}', '{}', 1, 0, ?, ?, ?, ?, NULL)
                        """,
                        (orig_batch, str(src_folder), str(out_dir), b_order, new_sku, new_sku, now_ts, now_ts),
                    )

                if rec.get("db_item_id") is not None:
                    conn_q.execute(
                        """
                        UPDATE scan_card_items
                        SET preassigned_sku = ?, source_key = ?, unit_json = ?,
                            status = 'pending', worker_id = NULL, worker_pid = NULL,
                            error_msg = NULL, attempt_count = 0
                        WHERE item_id = ?
                        """,
                        (new_sku, moved_f.name, json.dumps(unit_payload, ensure_ascii=False), int(rec["db_item_id"])),
                    )
                else:
                    conn_q.execute(
                        """
                        INSERT INTO scan_card_items (
                            batch_name, batting_order, scan_index, preassigned_sku,
                            source_key, unit_json, status, attempt_count
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0)
                        """,
                        (orig_batch, b_order, next_scan_idx, new_sku, moved_f.name, json.dumps(unit_payload, ensure_ascii=False)),
                    )
                _stamp_queue_batch_lockfile(orig_batch, out_dir)
                conn_q.execute("COMMIT;")
            except Exception:
                try:
                    conn_q.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
        finally:
            conn_q.close()

        restored_recs.append(rec)
        if orig_batch not in target_batches:
            target_batches.append(orig_batch)

    if restored_recs:
        _prune_quarantine_metadata_and_db(
            restored_recs,
            new_db_item_status="",  # already updated to 'pending' above when uncommitted
            eff_batches=eff_batches,
            eff_db=eff_db,
        )
        if start_workers and reserved_skus:
            try:
                import sys as _sys_mod

                cli_m = _sys_mod.modules.get("cli")
                if cli_m is None:
                    import cli as cli_m  # type: ignore
                spawn_w = (
                    getattr(cli_m, "ensure_global_scan_queue_workers", None)
                    or getattr(cli_m, "ensure_scan_queue_workers", None)
                ) if cli_m else None
                if callable(spawn_w):
                    spawn_w(db_path=eff_db)
            except Exception:
                pass

    return {
        "ok": failed_count == 0,
        "succeeded": len(restored_recs),
        "failed": failed_count,
        "errors": errors_out,
        "restored_count": len(restored_recs),
        "target_batches": target_batches,
        "reserved_skus": reserved_skus,
    }


def delete_quarantined_multifeeds(
    ids: Sequence[str],
    *,
    batches_dir: Optional[Path] = None,
    archive_dir: Optional[Path] = None,
    permanent: bool = False,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Archives/deletes confirmed double-feeds from `_Quarantine_Multifeeds` and cleans metadata.
    Returns `{ "ok": True, "deleted_count": int }`.
    """
    req_ids = [str(x).strip() for x in (ids or []) if str(x or "").strip()]
    if not req_ids:
        return {"ok": True, "succeeded": 0, "failed": 0, "errors": [], "deleted_count": 0}

    eff_batches = Path(batches_dir) if batches_dir is not None else _resolve_live_batches_dir()
    eff_archive = _resolve_live_archive_dir(archive_dir)
    eff_db = resolve_queue_db_path(db_path)

    all_recs = _collect_quarantine_records_internal(batches_dir=eff_batches, db_path=eff_db)
    rec_by_id = {r["id"]: r for r in all_recs}

    deleted_recs: list[dict[str, Any]] = []
    errors_out: list[str] = []
    failed_count = 0
    for req_id in req_ids:
        rec = rec_by_id.get(req_id)
        if rec is None:
            failed_count += 1
            errors_out.append(f"Quarantined item '{req_id}' not found.")
            continue
        paths_to_remove = [p for p in (rec.get("front_path"), rec.get("back_path")) if p is not None and Path(p).is_file()]
        seen_p: set[str] = set()
        dedup_paths: list[Path] = []
        for p_obj in paths_to_remove:
            rk = str(Path(p_obj).resolve()).lower()
            if rk not in seen_p:
                seen_p.add(rk)
                dedup_paths.append(Path(p_obj))

        if not dedup_paths:
            continue

        arc_dest_dir = eff_archive / "Confirmed_Multifeeds" / rec["safe_batch_dir"]
        for p_del in dedup_paths:
            try:
                p_del.chmod(0o666)
            except Exception:
                pass
            if not permanent:
                try:
                    arc_dest_dir.mkdir(parents=True, exist_ok=True)
                    dst_a = arc_dest_dir / p_del.name
                    if dst_a.exists():
                        dst_a = arc_dest_dir / f"{p_del.stem}_{int(time.time())}{p_del.suffix}"
                    shutil.move(str(p_del), str(dst_a))
                    continue
                except Exception:
                    pass
            try:
                p_del.unlink(missing_ok=True)
            except Exception:
                pass

        deleted_recs.append(rec)

    if deleted_recs:
        _prune_quarantine_metadata_and_db(
            deleted_recs,
            new_db_item_status="deleted_multifeed",
            eff_batches=eff_batches,
            eff_db=eff_db,
        )

    return {
        "ok": failed_count == 0,
        "succeeded": len(deleted_recs),
        "failed": failed_count,
        "errors": errors_out,
        "deleted_count": len(deleted_recs),
    }


__all__ = [
    "DEFAULT_MICRO_SLICE_SIZE",
    "DEFAULT_STALE_CLAIM_TIMEOUT_SEC",
    "MAX_CONCURRENT_ID_WORKERS",
    "MAX_ITEM_ATTEMPTS",
    "MAX_STAGE2_POLISH_WORKERS",
    "STAGE1_ID_SLOT",
    "STAGE2_POLISH_SLOTS",
    "claim_next_stage2_items",
    "claim_next_stage2_polish_item",
    "delete_quarantined_multifeeds",
    "enqueue_batch_for_manual_pregrade",
    "enqueue_committed_skus_for_stage3",
    "enqueue_confirmed_skus_for_stage2",
    "enqueue_stage2_polish",
    "ensure_stage2_polish_workers",
    "get_stage2_progress",
    "list_quarantined_multifeeds",
    "process_stage2_item",
    "resolve_quarantined_multifeed_image",
    "restore_quarantined_multifeeds",
    "run_stage2_polish_worker",
    "set_stage2_polish_fn",
    "sync_user_card_edits_to_queue",
    "wait_for_stage2_polish_idle",
    "claim_next_micro_slice",
    "clear_stale_completed_batch_for_redrop",
    "deserialize_scan_card_unit",
    "enqueue_scoped_batches",
    "flush_batch_outputs_from_queue",
    "get_active_queue_summary",
    "get_queue_summary",
    "get_scan_queue_summary",
    "get_locked_scan_batches",
    "get_staging_progress",
    "heartbeat_claimed_items",
    "init_queue_db",
    "merge_batch_shared_learned_state",
    "pause_scan_queue",
    "reconcile_missing_stage2_items",
    "record_card_item_result",
    "release_unprocessed_claimed_items",
    "reset_scan_queue",
    "resolve_queue_db_path",
    "resume_scan_queue",
    "tombstone_deleted_skus",
    "run_queue_consumer_worker",
    "serialize_scan_card_unit",
    "start_async_staging_session",
    "wait_for_active_staging",
]
