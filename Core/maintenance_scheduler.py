from __future__ import annotations
# ==============================================================================
# Core/maintenance_scheduler.py - LOCAL-FIRST MAINTENANCE SCHEDULER
# ==============================================================================
# Persists schedule state in `Data/maintenance_schedule.json` via
# `interprocess_file_lock` + `atomic_write_text`, evaluates due tasks,
# respects active worker slots / stop-signal flags (deferring cleanly when busy),
# and executes local maintenance jobs (neural index sync, master checklist rollup,
# learned set priors refresh, and housekeeping/hygiene).
# ==============================================================================

import csv
import json
import os
import re
import shutil
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import Core.config as _cfg
from Core.config import (
    ARCHIVE_LOGS_DIR,
    CACHE_DIR,
    CACHE_SYSTEM_DIR,
    CHECKLIST_PATH,
    DAILY_LOGS_ROOT,
    DATA_DIR,
    DOWNLOADED_FILES_DIR,
    INVENTORY_FILE,
    LEARNED_SET_PRIORS_FILE,
    LOGS_DIR,
    MAINTENANCE_SCHEDULE_FILE,
    REFERENCE_TEMPLATES_DIR,
    REPORTS_DIR,
    REVIEWED_CARDS_DIR,
    SET_CHECKLISTS_DIR,
    atomic_write_text,
    canonical_set_key,
    interprocess_file_lock,
    norm,
    sanitize_filename_part,
)

__version__ = "0.25.0-beta.6"

TASK_DEFINITIONS: dict[str, dict[str, Any]] = {
    "neural_index_sync": {
        "task_id": "neural_index_sync",
        "label": "Neural Embedding Cache & Visual Index Rebuild",
        "description": "Incremental sync of newly downloaded TCDB reference images into DINOv2 neural embedding & visual indexes.",
        "default_enabled": False,
        "default_cron_or_interval": "daily",
        "default_time_of_day": "02:30",
    },
    "master_checklist_rollup": {
        "task_id": "master_checklist_rollup",
        "label": "Master Checklist & Template Rollup",
        "description": "Rebuilds Master_Checklist.csv and syncs Front/Back download flags from Set_Checklists and Reference_Library.",
        "default_enabled": False,
        "default_cron_or_interval": "daily",
        "default_time_of_day": "03:00",
    },
    "learned_set_priors_refresh": {
        "task_id": "learned_set_priors_refresh",
        "label": "Learned Set Priors Refresh",
        "description": "Rebuilds learned_set_priors.json from grading_feedback_log.jsonl across 3-tier set/subset/format hierarchy.",
        "default_enabled": False,
        "default_cron_or_interval": "daily",
        "default_time_of_day": "03:30",
    },
    "housekeeping_hygiene": {
        "task_id": "housekeeping_hygiene",
        "label": "Housekeeping & Hygiene",
        "description": "Prunes logs > 30 days, clears stale driver_fixing.lock & orphaned temp files, and verifies CSV/JSON integrity.",
        "default_enabled": False,
        "default_cron_or_interval": "daily",
        "default_time_of_day": "04:00",
    },
    "refresh_pack_odds": {
        "task_id": "refresh_pack_odds",
        "label": "Refresh Pack Odds & Card Counts",
        "description": "Recomputes derived pack print runs, subset rarity ranks, and Set_Pack_Odds.json / Set_Pack_Odds.csv summaries.",
        "default_enabled": False,
        "default_cron_or_interval": "weekly",
        "default_time_of_day": "04:30",
    },
    "daily_log_digest": {
        "task_id": "daily_log_digest",
        "label": "Daily Log Digest & Google Drive Sync",
        "description": "Distills yesterday's completed master log into Logs/Digests/YYYYMMDD_tabulas_digest.txt and syncs to Google Drive.",
        "default_enabled": False,
        "default_cron_or_interval": "daily",
        "default_time_of_day": "00:15",
    },
    "comc_rss_sync": {
        "task_id": "comc_rss_sync",
        "label": "COMC RSS Level-1 Floor Sync",
        "description": "Politely syncs enabled COMC SearchFeed.rss feeds (>= 60 min TTL, >= 2.5s delay) into SQLite Level-1 checklist floors.",
        "default_enabled": False,
        "default_cron_or_interval": "daily",
        "default_time_of_day": "05:00",
    },
}

_VALID_INTERVALS = {"daily", "weekly", "hourly", "every_6h", "every_12h"}
_DAEMON_LOCK = threading.Lock()
_DAEMON_STARTED = False
_DAEMON_STOP_EVENT = threading.Event()

_TASK_ICONS: dict[str, str] = {
    "neural_index_sync": "🧠",
    "master_checklist_rollup": "📋",
    "learned_set_priors_refresh": "🎯",
    "housekeeping_hygiene": "🧹",
    "refresh_pack_odds": "🎲",
    "daily_log_digest": "📜",
    "comc_rss_sync": "🏷️",
}

# ==============================================================================
# SHARED THREAD-SAFE BACKGROUND TASK REGISTRY (LIVE TASK MONITOR VISIBILITY)
# ==============================================================================
_BG_TASKS_LOCK = threading.Lock()
_BG_TASKS: dict[str, dict[str, Any]] = {}
_BG_TASK_CANCEL_EVENTS: dict[str, threading.Event] = {}
_BG_TASKS_REV: int = 0
_BG_TASK_MAX_LOGS = 200
_BG_TASK_MAX_FINISHED = 100
_BG_TASK_RETENTION_SECONDS = 3600.0
_ACTIVE_BG_STATUSES: frozenset[str] = frozenset({"RUNNING", "STARTING", "QUEUED", "PAUSED"})


def get_background_tasks_revision() -> int:
    """Returns the monotonic revision counter for the background task registry."""
    with _BG_TASKS_LOCK:
        return int(_BG_TASKS_REV)


def _format_bg_log_line(line: str) -> str:
    clean = str(line or "").strip()
    if not clean:
        return ""
    if re.match(r"^\[\d{2}:\d{2}:\d{2}\]", clean):
        return clean
    ts = datetime.now().strftime("%H:%M:%S")
    return f"[{ts}] {clean}"


def _prune_finished_bg_tasks_locked(now_ep: float) -> None:
    finished_keys = [
        (float(rec.get("finished_epoch") or 0.0), rk)
        for rk, rec in _BG_TASKS.items()
        if str(rec.get("status") or "").upper() not in _ACTIVE_BG_STATUSES
    ]
    for fin_ep, rk in finished_keys:
        if fin_ep > 0 and (now_ep - fin_ep) > _BG_TASK_RETENTION_SECONDS:
            _BG_TASKS.pop(rk, None)
    remaining = sorted(
        (
            (float(rec.get("finished_epoch") or 0.0), rk)
            for rk, rec in _BG_TASKS.items()
            if str(rec.get("status") or "").upper() not in _ACTIVE_BG_STATUSES
        ),
        key=lambda x: x[0],
    )
    overflow = len(remaining) - _BG_TASK_MAX_FINISHED
    for _, rk in remaining[: max(0, overflow)]:
        _BG_TASKS.pop(rk, None)


def register_background_task(
    task_id: str,
    job_type: str,
    title: str,
    icon: str = "🛠️",
    trigger: str = "background",
    detail: str = "",
    cancellable: bool = False,
    mutating: bool = False,
) -> str:
    """
    Registers a running background/maintenance task in the thread-safe shared
    registry so the Live Task Monitor can surface it alongside worker lanes.
    Returns a unique `run_id`.
    """
    clean_tid = str(task_id or "background_task").strip() or "background_task"
    clean_title = str(title or clean_tid).strip() or clean_tid
    clean_trigger = str(trigger or "background").strip().lower()
    if clean_trigger not in ("scheduled", "manual", "background", "idle"):
        clean_trigger = "background"
    run_id = f"bg_{clean_tid}_{uuid.uuid4().hex[:8]}"
    now_ep = time.time()
    init_logs: list[str] = []
    first_line = _format_bg_log_line(detail or f"Started {clean_title} ({clean_trigger})")
    if first_line:
        init_logs.append(first_line)

    rec: dict[str, Any] = {
        "run_id": run_id,
        "task_id": clean_tid,
        "job_type": str(job_type or clean_tid),
        "title": clean_title,
        "process_name": clean_title,
        "job_icon": str(icon or "🛠️"),
        "status": "RUNNING",
        "is_background": True,
        "cancellable": bool(cancellable),
        "stoppable": bool(cancellable),
        "mutating": bool(mutating),
        "trigger": clean_trigger,
        "detail": str(detail or ""),
        "error_msg": "",
        "current": 0,
        "total": 0,
        "percent": 0,
        "start_epoch": now_ep,
        "finished_epoch": None,
        "elapsed_seconds": 0,
        "updated_at": datetime.now().isoformat(),
        "logs": init_logs,
    }
    with _BG_TASKS_LOCK:
        global _BG_TASKS_REV
        _prune_finished_bg_tasks_locked(now_ep)
        _BG_TASKS[run_id] = rec
        _BG_TASK_CANCEL_EVENTS[run_id] = threading.Event()
        _BG_TASKS_REV += 1
    return run_id


def get_background_task_cancel_event(run_id_or_task_id: str) -> Optional[threading.Event]:
    key = str(run_id_or_task_id or "").strip()
    if not key:
        return None
    with _BG_TASKS_LOCK:
        if key in _BG_TASK_CANCEL_EVENTS:
            return _BG_TASK_CANCEL_EVENTS[key]
        for rk, rec in _BG_TASKS.items():
            if rec.get("task_id") == key and str(rec.get("status") or "").upper() in _ACTIVE_BG_STATUSES:
                return _BG_TASK_CANCEL_EVENTS.get(rk)
    return None


def find_active_background_task(
    *,
    task_id: Optional[str] = None,
    job_type: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    tid_clean = str(task_id or "").strip()
    jt_clean = str(job_type or "").strip()
    with _BG_TASKS_LOCK:
        for rec in _BG_TASKS.values():
            if str(rec.get("status") or "").upper() not in _ACTIVE_BG_STATUSES:
                continue
            if tid_clean and rec.get("task_id") != tid_clean and rec.get("run_id") != tid_clean:
                continue
            if jt_clean and rec.get("job_type") != jt_clean:
                continue
            snap = dict(rec)
            snap["logs"] = list(rec.get("logs") or [])
            return snap
    return None


def has_active_mutating_background_task() -> Optional[dict[str, Any]]:
    """
    Returns an active mutating background task (e.g. `apply_fixes` or `cleanup` apply),
    or None. Read-only dry-run audits NEVER block valuation jobs.
    """
    with _BG_TASKS_LOCK:
        for rec in _BG_TASKS.values():
            if str(rec.get("status") or "").upper() not in _ACTIVE_BG_STATUSES:
                continue
            if rec.get("mutating"):
                snap = dict(rec)
                snap["logs"] = list(rec.get("logs") or [])
                return snap
    return None


def cancel_background_task(task_id_or_run_id: str) -> dict[str, Any]:
    key = str(task_id_or_run_id or "").strip()
    if not key:
        return {"ok": False, "cancelled": False, "error": "Missing task_id"}
    now_ep = time.time()
    with _BG_TASKS_LOCK:
        global _BG_TASKS_REV
        target_rk = key if key in _BG_TASKS else None
        if target_rk is None:
            for rk, rec in _BG_TASKS.items():
                if (rec.get("task_id") == key or rec.get("job_type") == key) and str(rec.get("status") or "").upper() in _ACTIVE_BG_STATUSES:
                    target_rk = rk
                    break
        if target_rk is None:
            return {"ok": False, "cancelled": False, "error": f"Active background task '{key}' not found"}
        rec = _BG_TASKS[target_rk]
        ev = _BG_TASK_CANCEL_EVENTS.get(target_rk)
        if ev is not None:
            ev.set()
        rec["status"] = "CANCELLED"
        rec["finished_epoch"] = now_ep
        rec["elapsed_seconds"] = max(0, int(now_ep - float(rec.get("start_epoch") or now_ep)))
        rec["detail"] = "⏹ Cancelled by user."
        rec["updated_at"] = datetime.now().isoformat()
        formatted = _format_bg_log_line("⏹ Cancellation requested by user.")
        if formatted:
            logs = rec.setdefault("logs", [])
            logs.append(formatted)
            if len(logs) > _BG_TASK_MAX_LOGS:
                del logs[: len(logs) - _BG_TASK_MAX_LOGS]
        _BG_TASKS_REV += 1
        return {
            "ok": True,
            "success": True,
            "cancelled": True,
            "run_id": target_rk,
            "task_id": rec.get("task_id"),
            "job_type": rec.get("job_type"),
        }


def update_background_task(run_id: str, **updates: Any) -> None:
    """
    Updates fields on an active/registered background task.
    Supports `log_line="..."` to append a timestamped line to the bounded `logs` list.
    """
    if not run_id:
        return
    log_line = updates.pop("log_line", None)
    now_ep = time.time()
    with _BG_TASKS_LOCK:
        global _BG_TASKS_REV
        rec = _BG_TASKS.get(run_id)
        if rec is None:
            return
        for k, v in updates.items():
            if k == "logs" and isinstance(v, list):
                rec["logs"] = [str(x) for x in v[-_BG_TASK_MAX_LOGS:]]
            elif k in ("run_id", "is_background"):
                continue
            else:
                rec[k] = v
        if log_line is not None:
            formatted = _format_bg_log_line(str(log_line))
            if formatted:
                logs = rec.setdefault("logs", [])
                logs.append(formatted)
                if len(logs) > _BG_TASK_MAX_LOGS:
                    del logs[: len(logs) - _BG_TASK_MAX_LOGS]
        if "percent" not in updates and ("current" in updates or "total" in updates):
            try:
                cur_v = int(rec.get("current") or 0)
                tot_v = int(rec.get("total") or 0)
                if tot_v > 0:
                    rec["percent"] = max(0, min(100, int(round(100.0 * cur_v / tot_v))))
            except Exception:
                pass
        if rec.get("status") == "RUNNING":
            rec["elapsed_seconds"] = max(0, int(now_ep - float(rec.get("start_epoch") or now_ep)))
        rec["updated_at"] = datetime.now().isoformat()
        _BG_TASKS_REV += 1


def finish_background_task(
    run_id: str,
    status: str = "COMPLETED",
    detail: str = "",
    error_msg: str = "",
) -> None:
    """Marks a registered background task as COMPLETED, FAILED, or DEFERRED."""
    if not run_id:
        return
    norm_status = str(status or "COMPLETED").strip().upper()
    if norm_status not in ("COMPLETED", "FAILED", "DEFERRED", "CANCELLED"):
        norm_status = "COMPLETED"
    now_ep = time.time()
    with _BG_TASKS_LOCK:
        global _BG_TASKS_REV
        _BG_TASK_CANCEL_EVENTS.pop(run_id, None)
        rec = _BG_TASKS.get(run_id)
        if rec is None:
            return
        rec["status"] = norm_status
        rec["finished_epoch"] = now_ep
        rec["elapsed_seconds"] = max(0, int(now_ep - float(rec.get("start_epoch") or now_ep)))
        if detail:
            rec["detail"] = str(detail)
        if error_msg:
            rec["error_msg"] = str(error_msg)
        if norm_status == "COMPLETED":
            try:
                tot_v = int(rec.get("total") or 0)
                if tot_v > 0:
                    rec["current"] = tot_v
            except Exception:
                pass
            rec["percent"] = 100
        rec["updated_at"] = datetime.now().isoformat()
        summary_line = detail or error_msg or f"Finished with status {norm_status}"
        formatted = _format_bg_log_line(f"[{norm_status}] {summary_line}")
        if formatted:
            logs = rec.setdefault("logs", [])
            logs.append(formatted)
            if len(logs) > _BG_TASK_MAX_LOGS:
                del logs[: len(logs) - _BG_TASK_MAX_LOGS]
        _prune_finished_bg_tasks_locked(now_ep)
        _BG_TASKS_REV += 1


def get_active_background_tasks(include_recent_seconds: float = 0.0) -> list[dict[str, Any]]:
    """
    Returns snapshots of all currently active (`RUNNING`, `STARTING`, `QUEUED`, `PAUSED`)
    background tasks, plus recently finished tasks completed within `include_recent_seconds` (> 0).
    """
    now_ep = time.time()
    recent_window = max(0.0, float(include_recent_seconds or 0.0))
    running_out: list[dict[str, Any]] = []
    recent_out: list[dict[str, Any]] = []
    with _BG_TASKS_LOCK:
        _prune_finished_bg_tasks_locked(now_ep)
        for rec in _BG_TASKS.values():
            st = str(rec.get("status") or "").upper()
            if st in _ACTIVE_BG_STATUSES:
                snap = dict(rec)
                snap["logs"] = list(rec.get("logs") or [])
                snap["elapsed_seconds"] = max(0, int(now_ep - float(rec.get("start_epoch") or now_ep)))
                snap["is_background"] = True
                running_out.append(snap)
            elif recent_window > 0.0:
                fin_ep = float(rec.get("finished_epoch") or 0.0)
                if fin_ep > 0.0 and (now_ep - fin_ep) <= recent_window:
                    snap = dict(rec)
                    snap["logs"] = list(rec.get("logs") or [])
                    snap["is_background"] = True
                    recent_out.append(snap)
    running_out.sort(key=lambda x: float(x.get("start_epoch") or 0.0))
    recent_out.sort(key=lambda x: float(x.get("finished_epoch") or 0.0), reverse=True)
    return running_out + recent_out


def get_recent_background_tasks(recent_seconds: float = 1800.0) -> list[dict[str, Any]]:
    """
    Returns snapshots of non-active finished background tasks (`COMPLETED`, `FAILED`,
    `DEFERRED`, etc.) completed within `recent_seconds` (default 1800s = 30 minutes),
    sorted newest-finished first for the Live Monitor drawer history.
    """
    now_ep = time.time()
    recent_window = max(0.0, float(recent_seconds or 0.0))
    if recent_window <= 0.0:
        return []
    recent_out: list[dict[str, Any]] = []
    with _BG_TASKS_LOCK:
        _prune_finished_bg_tasks_locked(now_ep)
        for rec in _BG_TASKS.values():
            st = str(rec.get("status") or "").upper()
            if st in _ACTIVE_BG_STATUSES:
                continue
            fin_ep = float(rec.get("finished_epoch") or 0.0)
            if fin_ep > 0.0 and (now_ep - fin_ep) <= recent_window:
                snap = dict(rec)
                snap["logs"] = list(rec.get("logs") or [])
                snap["is_background"] = True
                recent_out.append(snap)
    recent_out.sort(key=lambda x: float(x.get("finished_epoch") or 0.0), reverse=True)
    return recent_out


def clear_background_task_registry() -> None:
    """Clears the in-memory background task registry (intended for test isolation)."""
    with _BG_TASKS_LOCK:
        global _BG_TASKS_REV
        _BG_TASKS.clear()
        _BG_TASK_CANCEL_EVENTS.clear()
        _BG_TASKS_REV += 1


class MonitoredOperation:
    """
    Unified verbose Live Monitor + `master.log` + daily worker log context manager
    for both background and fast in-process operations.
    """

    def __init__(
        self,
        task_id: str,
        job_type: str,
        title: str,
        *,
        icon: str = "⚙️",
        trigger: str = "manual",
        detail: str = "",
        log_slug: Optional[str] = None,
        cancellable: bool = False,
        mutating: bool = False,
    ) -> None:
        self.task_id = str(task_id or "operation")
        self.job_type = str(job_type or self.task_id)
        self.title = str(title or self.task_id)
        self.trigger = str(trigger or "manual")
        self.log_slug = str(log_slug or self.job_type or self.task_id)
        self.run_id = register_background_task(
            task_id=self.task_id,
            job_type=self.job_type,
            title=self.title,
            icon=icon,
            trigger=self.trigger,
            detail=detail or f"Starting {self.title}...",
            cancellable=cancellable,
            mutating=mutating,
        )
        self.cancel_event = get_background_task_cancel_event(self.run_id) or threading.Event()
        self._finished = False
        self._emit_to_files(detail or f"Started {self.title}", level="INFO")

    def is_cancelled(self) -> bool:
        return bool(self.cancel_event.is_set())

    def _emit_to_files(self, message: str, *, level: str = "INFO") -> None:
        clean_m = str(message or "").strip()
        if not clean_m:
            return
        try:
            from Core.master_logger import log_master_event, log_worker_line

            log_worker_line(self.log_slug, clean_m, lane=self.task_id, job_type=self.job_type)
            log_master_event(
                category="monitor" if self.trigger != "idle" else "idle_maintenance",
                action=self.job_type,
                message=f"[{self.title}] {clean_m}",
                level=level,
            )
        except Exception:
            pass

    def log(
        self,
        message: str,
        *,
        current: Optional[int] = None,
        total: Optional[int] = None,
        percent: Optional[int] = None,
        detail: Optional[str] = None,
        level: str = "INFO",
    ) -> None:
        updates: dict[str, Any] = {"log_line": str(message or "")}
        if detail is not None:
            updates["detail"] = str(detail)
        elif message:
            updates["detail"] = str(message)
        if current is not None:
            updates["current"] = int(current)
        if total is not None:
            updates["total"] = int(total)
        if percent is not None:
            updates["percent"] = int(percent)
        update_background_task(self.run_id, **updates)
        self._emit_to_files(str(message or ""), level=level)

    def finish(self, status: str = "COMPLETED", detail: str = "", error_msg: str = "") -> None:
        if self._finished:
            return
        self._finished = True
        finish_background_task(self.run_id, status=status, detail=detail, error_msg=error_msg)
        self._emit_to_files(
            f"[{status}] {detail or error_msg or 'Finished'}",
            level="ERROR" if status == "FAILED" else "INFO",
        )

    def __enter__(self) -> "MonitoredOperation":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if not self._finished:
            if exc_val is not None:
                self.finish(status="FAILED", detail=str(exc_val), error_msg=str(exc_val))
            else:
                self.finish(status="COMPLETED")


def begin_monitored_operation(
    task_id: str,
    job_type: str,
    title: str,
    *,
    icon: str = "⚙️",
    trigger: str = "manual",
    detail: str = "",
    log_slug: Optional[str] = None,
    cancellable: bool = False,
    mutating: bool = False,
) -> MonitoredOperation:
    return MonitoredOperation(
        task_id,
        job_type,
        title,
        icon=icon,
        trigger=trigger,
        detail=detail,
        log_slug=log_slug,
        cancellable=cancellable,
        mutating=mutating,
    )


def _default_task_entry(task_id: str) -> dict[str, Any]:
    meta = TASK_DEFINITIONS[task_id]
    entry: dict[str, Any] = {
        "task_id": task_id,
        "label": meta["label"],
        "description": meta["description"],
        "enabled": bool(meta["default_enabled"]),
        "cron_or_interval": meta["default_cron_or_interval"],
        "time_of_day": meta["default_time_of_day"],
        "last_run": "",
        "last_status": "idle",
        "last_message": "",
        "deferred_count": 0,
    }
    if task_id == "daily_log_digest":
        from Core.log_digest import get_default_gdrive_sync_dir

        entry["sync_to_gdrive"] = True
        entry["gdrive_sync_dir"] = get_default_gdrive_sync_dir()
    return entry


IDLE_TASK_DEFINITIONS: dict[str, dict[str, Any]] = {
    "idle_visual_index_sync": {
        "task_id": "idle_visual_index_sync",
        "label": "Incremental Visual DB & Prototype Sync",
        "description": "Zero-cost incremental DINOv2 neural embedding & prototype composite sync only for sets with new/modified images.",
        "icon": "🧬",
        "default_enabled": True,
        "default_cooldown_hours": 2,
    },
    "idle_valuation_refresh": {
        "task_id": "idle_valuation_refresh",
        "label": "Non-AI Stale & Needs-Revalue Refresh",
        "description": "Refreshes Needs_Revalue=True and TTL-expired inventory valuations strictly with allow_ai=False within free/API budgets.",
        "icon": "💰",
        "default_enabled": True,
        "default_cooldown_hours": 6,
        "default_max_cards_per_run": 25,
    },
    "idle_tcdb_image_recon": {
        "task_id": "idle_tcdb_image_recon",
        "label": "TCDB Image Recon Queue Builder",
        "description": "Local-only audit of tracked Set_Checklists vs Reference_Library for missing fronts, missing backs, and low-res upgrade candidates.",
        "icon": "📥",
        "default_enabled": True,
        "default_cooldown_hours": 12,
    },
    "idle_release_calendar_and_comc": {
        "task_id": "idle_release_calendar_and_comc",
        "label": "Release Calendar & COMC RSS Floor Sync",
        "description": "Non-Cloudflare release calendar check plus COMC auto-discovery and Level-1 RSS floor sync.",
        "icon": "🏷️",
        "default_enabled": True,
        "default_cooldown_hours": 12,
    },
    "idle_attribute_and_subset_audit": {
        "task_id": "idle_attribute_and_subset_audit",
        "label": "Dry-Run Attribute & Subset Prefix Audit",
        "description": "Dry-run checklist attribute mismatch scan and redundant subset-prefix scan caching actionable badge counts.",
        "icon": "🧹",
        "default_enabled": True,
        "default_cooldown_hours": 12,
    },
    "idle_log_sync": {
        "task_id": "idle_log_sync",
        "label": "Incremental Daily Log Snapshot Sync",
        "description": "Syncs today's daily log folder to Google Drive only when log files changed since the last upload.",
        "icon": "📜",
        "default_enabled": True,
        "default_cooldown_hours": 2,
    },
}


def _default_idle_task_entry(task_id: str) -> dict[str, Any]:
    meta = IDLE_TASK_DEFINITIONS[task_id]
    entry: dict[str, Any] = {
        "task_id": task_id,
        "label": meta["label"],
        "description": meta["description"],
        "icon": meta["icon"],
        "enabled": bool(meta["default_enabled"]),
        "cooldown_hours": float(meta["default_cooldown_hours"]),
        "last_run": "",
        "last_status": "idle",
        "last_message": "",
        "last_summary": {},
    }
    if "default_max_cards_per_run" in meta:
        entry["max_cards_per_run"] = int(meta["default_max_cards_per_run"])
    return entry


def build_default_idle_maintenance_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "idle_threshold_minutes": 20,
        "max_task_duration_minutes": 45,
        "quiet_hours": {
            "enabled": False,
            "start": "02:00",
            "end": "06:00",
        },
        "tasks": {tid: _default_idle_task_entry(tid) for tid in IDLE_TASK_DEFINITIONS},
    }


def _normalize_idle_maintenance_dict(raw: Any) -> dict[str, Any]:
    base = build_default_idle_maintenance_config()
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw:
        base["enabled"] = bool(raw["enabled"])
    if "idle_threshold_minutes" in raw:
        try:
            base["idle_threshold_minutes"] = max(5, min(180, int(raw["idle_threshold_minutes"])))
        except Exception:
            pass
    if "max_task_duration_minutes" in raw:
        try:
            base["max_task_duration_minutes"] = max(5, min(240, int(raw["max_task_duration_minutes"])))
        except Exception:
            pass
    qh = raw.get("quiet_hours")
    if isinstance(qh, dict):
        base["quiet_hours"]["enabled"] = bool(qh.get("enabled", False))
        base["quiet_hours"]["start"] = _normalize_time_of_day(qh.get("start"), "02:00")
        base["quiet_hours"]["end"] = _normalize_time_of_day(qh.get("end"), "06:00")
    raw_tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
    for tid in IDLE_TASK_DEFINITIONS:
        entry = base["tasks"][tid]
        src = raw_tasks.get(tid)
        if isinstance(src, dict):
            if "enabled" in src:
                entry["enabled"] = bool(src["enabled"])
            if "cooldown_hours" in src:
                try:
                    entry["cooldown_hours"] = max(0.25, min(168.0, float(src["cooldown_hours"])))
                except Exception:
                    pass
            if "max_cards_per_run" in entry and "max_cards_per_run" in src:
                try:
                    entry["max_cards_per_run"] = max(1, min(500, int(src["max_cards_per_run"])))
                except Exception:
                    pass
            entry["last_run"] = str(src.get("last_run") or "")
            entry["last_status"] = str(src.get("last_status") or "idle")
            entry["last_message"] = str(src.get("last_message") or "")
            if isinstance(src.get("last_summary"), dict):
                entry["last_summary"] = dict(src["last_summary"])
    return base


def build_default_schedule() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": {tid: _default_task_entry(tid) for tid in TASK_DEFINITIONS},
        "idle_maintenance": build_default_idle_maintenance_config(),
    }


def _normalize_time_of_day(raw: Any, fallback: str = "03:00") -> str:
    s = str(raw or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return fallback
    hh = max(0, min(23, int(m.group(1))))
    mm = max(0, min(59, int(m.group(2))))
    return f"{hh:02d}:{mm:02d}"


def _normalize_interval(raw: Any, fallback: str = "daily") -> str:
    s = str(raw or "").strip().lower()
    if s in _VALID_INTERVALS:
        return s
    if s.startswith("interval:"):
        try:
            mins = max(5, int(s.split(":", 1)[1]))
            return f"interval:{mins}"
        except Exception:
            return fallback
    return fallback


def _normalize_schedule_dict(raw: Any) -> dict[str, Any]:
    base = build_default_schedule()
    if not isinstance(raw, dict):
        return base
    raw_tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
    for tid in TASK_DEFINITIONS:
        entry = base["tasks"][tid]
        src = raw_tasks.get(tid)
        if isinstance(src, dict):
            entry["enabled"] = bool(src.get("enabled", entry["enabled"]))
            entry["cron_or_interval"] = _normalize_interval(
                src.get("cron_or_interval"), entry["cron_or_interval"]
            )
            entry["time_of_day"] = _normalize_time_of_day(
                src.get("time_of_day"), entry["time_of_day"]
            )
            entry["last_run"] = str(src.get("last_run") or "")
            entry["last_status"] = str(src.get("last_status") or "idle")
            entry["last_message"] = str(src.get("last_message") or "")
            try:
                entry["deferred_count"] = max(0, int(src.get("deferred_count") or 0))
            except Exception:
                entry["deferred_count"] = 0
            if tid == "daily_log_digest":
                if "sync_to_gdrive" in src:
                    entry["sync_to_gdrive"] = bool(src["sync_to_gdrive"])
                if "gdrive_sync_dir" in src:
                    entry["gdrive_sync_dir"] = str(src.get("gdrive_sync_dir") or "").strip()
    base["idle_maintenance"] = _normalize_idle_maintenance_dict(raw.get("idle_maintenance"))
    if raw.get("updated_at"):
        base["updated_at"] = str(raw.get("updated_at"))
    return base


def _resolve_schedule_path(schedule_path: Optional[Path] = None) -> Path:
    return Path(schedule_path) if schedule_path is not None else MAINTENANCE_SCHEDULE_FILE


_MAINT_SCHED_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}


def load_maintenance_schedule(schedule_path: Optional[Path] = None) -> dict[str, Any]:
    """Loads `Data/maintenance_schedule.json` with lock-free mtime-cached fast path."""
    path = _resolve_schedule_path(schedule_path)
    p_key = str(path)
    if path.exists():
        try:
            mt_ns = int(path.stat().st_mtime_ns)
            hit = _MAINT_SCHED_CACHE.get(p_key)
            if hit is not None and hit[0] == mt_ns:
                return json.loads(json.dumps(hit[1]))
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            norm = _normalize_schedule_dict(data)
            _MAINT_SCHED_CACHE[p_key] = (mt_ns, norm)
            return json.loads(json.dumps(norm))
        except Exception:
            pass
    lock_path = path.with_suffix(".json.lock")
    with interprocess_file_lock(lock_path):
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                norm = _normalize_schedule_dict(data)
                try:
                    _MAINT_SCHED_CACHE[p_key] = (int(path.stat().st_mtime_ns), norm)
                except OSError:
                    pass
                return norm
            except Exception:
                pass
        default_cfg = build_default_schedule()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(default_cfg, indent=2), encoding="utf-8")
        try:
            _MAINT_SCHED_CACHE[p_key] = (int(path.stat().st_mtime_ns), default_cfg)
        except OSError:
            pass
        return default_cfg


def save_maintenance_schedule(
    cfg: dict[str, Any],
    schedule_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Atomically persists `Data/maintenance_schedule.json` under interprocess lock."""
    path = _resolve_schedule_path(schedule_path)
    lock_path = path.with_suffix(".json.lock")
    norm = _normalize_schedule_dict(cfg)
    norm["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with interprocess_file_lock(lock_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(norm, indent=2), encoding="utf-8")
    return norm


def update_maintenance_schedule(
    updates: dict[str, Any],
    schedule_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Merges UI/API task configuration updates into `maintenance_schedule.json`."""
    path = _resolve_schedule_path(schedule_path)
    lock_path = path.with_suffix(".json.lock")
    with interprocess_file_lock(lock_path):
        if path.exists():
            try:
                curr = _normalize_schedule_dict(json.loads(path.read_text(encoding="utf-8-sig")))
            except Exception:
                curr = build_default_schedule()
        else:
            curr = build_default_schedule()

        task_updates = updates.get("tasks") if isinstance(updates.get("tasks"), dict) else updates
        if isinstance(task_updates, dict):
            for tid, patch in task_updates.items():
                if tid not in curr["tasks"] or not isinstance(patch, dict):
                    continue
                t = curr["tasks"][tid]
                if "enabled" in patch:
                    t["enabled"] = bool(patch["enabled"])
                if "cron_or_interval" in patch:
                    t["cron_or_interval"] = _normalize_interval(patch["cron_or_interval"], t["cron_or_interval"])
                if "time_of_day" in patch:
                    t["time_of_day"] = _normalize_time_of_day(patch["time_of_day"], t["time_of_day"])
                if tid == "daily_log_digest":
                    if "sync_to_gdrive" in patch:
                        t["sync_to_gdrive"] = bool(patch["sync_to_gdrive"])
                    if "gdrive_sync_dir" in patch:
                        t["gdrive_sync_dir"] = str(patch.get("gdrive_sync_dir") or "").strip()

        curr["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(curr, indent=2), encoding="utf-8")
        return curr


def is_worker_pool_busy(
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
    *,
    lanes_snapshot: Optional[dict[str, Any]] = None,
) -> tuple[bool, str]:
    """
    Returns `(True, reason)` if any worker slot (`slot_1`..`slot_8` or parallel subslots)
    is currently running or a stop-signal flag is active.
    """
    if busy_checker is not None:
        return busy_checker()

    try:
        if LOGS_DIR.exists():
            for flag in LOGS_DIR.glob("stop_signal*.flag"):
                return True, f"Stop signal active ({flag.name})"
    except Exception:
        pass

    if isinstance(lanes_snapshot, dict):
        lanes_map = lanes_snapshot.get("lanes") if isinstance(lanes_snapshot.get("lanes"), dict) else lanes_snapshot
        for lane_key, st in (lanes_map or {}).items():
            if isinstance(st, dict):
                if str(st.get("status") or "").upper() == "RUNNING":
                    job_title = st.get("title") or st.get("job_type") or "Active job"
                    return True, f"{lane_key}: {job_title}"
                for pw in (st.get("parallel_workers") or []):
                    if isinstance(pw, dict) and str(pw.get("status") or "").upper() == "RUNNING":
                        job_title = pw.get("title") or pw.get("job_type") or "Active job"
                        return True, f"{pw.get('lane') or lane_key}: {job_title}"
        return False, ""

    try:
        import cli

        lanes_state = cli.get_all_lanes_state()
        for lane_key, st in (lanes_state or {}).items():
            if isinstance(st, dict) and str(st.get("status") or "").upper() == "RUNNING":
                job_title = st.get("title") or st.get("job_type") or "Active job"
                return True, f"{lane_key}: {job_title}"
    except Exception:
        pass

    return False, ""


def _parse_iso_dt(val: str) -> Optional[datetime]:
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            continue
    return None


def is_task_due(task_cfg: dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Evaluates whether an enabled maintenance task is due at `now`."""
    if not task_cfg or not bool(task_cfg.get("enabled")):
        return False

    ref_now = now or datetime.now()
    interval = _normalize_interval(task_cfg.get("cron_or_interval"), "daily")
    time_str = _normalize_time_of_day(task_cfg.get("time_of_day"), "03:00")
    hh, mm = (int(x) for x in time_str.split(":"))
    last_dt = _parse_iso_dt(task_cfg.get("last_run", ""))

    if interval == "hourly":
        return last_dt is None or (ref_now - last_dt) >= timedelta(hours=1)
    if interval == "every_6h":
        return last_dt is None or (ref_now - last_dt) >= timedelta(hours=6)
    if interval == "every_12h":
        return last_dt is None or (ref_now - last_dt) >= timedelta(hours=12)
    if interval.startswith("interval:"):
        mins = max(5, int(interval.split(":", 1)[1]))
        return last_dt is None or (ref_now - last_dt) >= timedelta(minutes=mins)
    if interval == "weekly":
        scheduled_today = ref_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if ref_now < scheduled_today:
            return False
        return last_dt is None or (ref_now - last_dt) >= timedelta(days=7)

    # Default: daily at `time_of_day`
    scheduled_today = ref_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if ref_now < scheduled_today:
        return False
    if last_dt is None:
        return True
    return last_dt < scheduled_today


def _run_housekeeping_hygiene(
    keep_logs_days: int = 30,
    daily_logs_dir: Optional[Path] = None,
    reports_dir: Optional[Path] = None,
    archive_logs_dir: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    lock_dirs: Optional[list[Path]] = None,
    json_files: Optional[list[Path]] = None,
    csv_files: Optional[list[Path]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Prunes daily logs & reports older than `keep_logs_days`, removes stale
    `driver_fixing.lock` & orphaned temp files, and checks CSV/JSON integrity.
    """
    def _emit(msg: str) -> None:
        if log_cb is not None:
            try:
                log_cb(msg)
            except Exception:
                pass

    d_logs = Path(daily_logs_dir) if daily_logs_dir is not None else DAILY_LOGS_ROOT
    r_dir = Path(reports_dir) if reports_dir is not None else REPORTS_DIR
    arc_dir = (
        Path(archive_logs_dir)
        if archive_logs_dir is not None
        else (ARCHIVE_LOGS_DIR if daily_logs_dir is None else None)
    )
    c_dir = Path(cache_dir) if cache_dir is not None else _cfg.resolve_sandbox_write_path(CACHE_DIR)
    da_dir = Path(data_dir) if data_dir is not None else DATA_DIR

    cutoff_dt = datetime.now() - timedelta(days=keep_logs_days)
    cutoff_ymd = cutoff_dt.strftime("%Y%m%d")
    cutoff_ep = cutoff_dt.timestamp()

    _emit(f"Pruning daily logs & reports older than {keep_logs_days} day(s)...")
    pruned_logs = 0
    if d_logs.exists():
        for entry in sorted(d_logs.iterdir()):
            if entry.is_dir() and re.fullmatch(r"\d{8}", entry.name) and entry.name < cutoff_ymd:
                try:
                    if arc_dir is not None:
                        dst = arc_dir / f"{entry.name[:4]}-{entry.name[4:6]}" / entry.name
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if dst.exists():
                            shutil.rmtree(dst, ignore_errors=True)
                        shutil.move(str(entry), str(dst))
                    else:
                        shutil.rmtree(entry, ignore_errors=True)
                    pruned_logs += 1
                except Exception:
                    pass

    pruned_reports = 0
    if r_dir.exists():
        for rf in list(r_dir.iterdir()):
            if rf.is_file():
                try:
                    if rf.stat().st_mtime < cutoff_ep:
                        if arc_dir is not None:
                            dst_r = arc_dir / "Reports" / rf.name
                            dst_r.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(rf), str(dst_r))
                        else:
                            rf.unlink(missing_ok=True)
                        pruned_reports += 1
                except Exception:
                    pass

    # Clear stale driver_fixing.lock files
    _emit("Cleaning stale driver locks & orphaned temp files...")
    removed_driver_locks = 0
    if lock_dirs is not None:
        stale_cutoff = time.time() - 120.0
        for ld in lock_dirs:
            lp = Path(ld) / "driver_fixing.lock"
            if lp.exists():
                try:
                    if lp.stat().st_mtime < stale_cutoff:
                        lp.unlink(missing_ok=True)
                        removed_driver_locks += 1
                except Exception:
                    pass
    else:
        try:
            from Core.scraper_engine import cleanup_stale_driver_locks

            removed_driver_locks = int(cleanup_stale_driver_locks(max_age_seconds=120) or 0)
        except Exception:
            if DOWNLOADED_FILES_DIR.exists():
                lp = DOWNLOADED_FILES_DIR / "driver_fixing.lock"
                if lp.exists() and lp.stat().st_mtime < (time.time() - 120.0):
                    lp.unlink(missing_ok=True)
                    removed_driver_locks += 1

    # Remove orphaned *.tmp files & stale bg_job_payload_*.json (> 24h)
    removed_temps = 0
    temp_cutoff = time.time() - 86400.0
    for scan_root in (c_dir, da_dir):
        if not scan_root.exists():
            continue
        for f in scan_root.rglob("*.tmp"):
            try:
                if f.is_file() and f.stat().st_mtime < temp_cutoff:
                    f.unlink(missing_ok=True)
                    removed_temps += 1
            except Exception:
                pass
    sys_cache_dir = c_dir / "System" if (c_dir / "System").exists() else c_dir
    if sys_cache_dir.exists():
        for pf in sys_cache_dir.glob("bg_job_payload_*.json"):
            try:
                if pf.is_file() and pf.stat().st_mtime < temp_cutoff:
                    pf.unlink(missing_ok=True)
                    removed_temps += 1
            except Exception:
                pass

    # Verify CSV/JSON integrity
    _emit("Verifying core JSON & CSV data file integrity...")
    integrity_errors: list[str] = []
    checked_files = 0
    target_jsons = json_files if json_files is not None else [MAINTENANCE_SCHEDULE_FILE, LEARNED_SET_PRIORS_FILE]
    for jp in target_jsons:
        jpath = Path(jp)
        if not jpath.exists():
            continue
        checked_files += 1
        try:
            json.loads(jpath.read_text(encoding="utf-8-sig"))
        except Exception as e:
            integrity_errors.append(f"{jpath.name}: {e}")

    target_csvs = csv_files if csv_files is not None else [INVENTORY_FILE, CHECKLIST_PATH]
    for cp in target_csvs:
        cpath = Path(cp)
        if not cpath.exists():
            continue
        checked_files += 1
        try:
            with open(cpath, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.reader(fh)
                header = next(reader, None)
                if not header:
                    integrity_errors.append(f"{cpath.name}: empty header")
        except Exception as e:
            integrity_errors.append(f"{cpath.name}: {e}")

    summary = (
        f"Pruned {pruned_logs} log dir(s) & {pruned_reports} report(s), "
        f"cleared {removed_driver_locks} stale driver lock(s) & {removed_temps} orphan temp(s), "
        f"verified {checked_files} data file(s)"
    )
    if integrity_errors:
        summary += f" ({len(integrity_errors)} integrity issue(s): {'; '.join(integrity_errors[:3])})"
    _emit(summary)

    return {
        "ok": len(integrity_errors) == 0,
        "pruned_logs": pruned_logs,
        "pruned_reports": pruned_reports,
        "removed_driver_locks": removed_driver_locks,
        "removed_temps": removed_temps,
        "checked_files": checked_files,
        "integrity_errors": integrity_errors,
        "message": summary,
    }


def _default_task_runner(
    task_id: str,
    log_cb: Optional[Callable[[str], None]] = None,
    *,
    task_cfg: Optional[dict[str, Any]] = None,
    manual: bool = False,
    target_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[bool, str]:
    def _emit(msg: str) -> None:
        if log_cb is not None:
            try:
                log_cb(msg)
            except Exception:
                pass

    if task_id == "neural_index_sync":
        from Core.neural_vision import build_or_update_neural_embedding_index

        _emit("Syncing incremental DINOv2 neural embeddings & visual index...")
        try:
            res = build_or_update_neural_embedding_index(force_rebuild=False, upgrade_legacy=True)
            indexed = int((res or {}).get("newly_embedded", (res or {}).get("indexed", 0)) or 0)
            skipped = int((res or {}).get("skipped_cached", 0) or 0)
            msg = f"Synced neural index (newly_embedded={indexed}, skipped_cached={skipped})."
            _emit(msg)
            return True, msg
        except RuntimeError as e:
            if "not installed" in str(e).lower():
                msg = f"Skipped neural index sync: {e}"
                _emit(msg)
                return True, msg
            raise

    if task_id == "master_checklist_rollup":
        from Core.scraper_engine import sync_set_library_download_status

        _emit("Scanning Reference Library & rolling up Master_Checklist.csv...")
        res = sync_set_library_download_status(rebuild_master_checklist=True)
        sets_cnt = int((res or {}).get("updated_sets", 0) or 0)
        msg = f"Master Checklist rollup complete ({sets_cnt} set(s) synced)."
        _emit(msg)
        return True, msg

    if task_id == "learned_set_priors_refresh":
        from Core.vision_grader import rebuild_learned_set_priors

        _emit("Rebuilding 3-tier learned_set_priors.json from grading feedback log...")
        res = rebuild_learned_set_priors()
        tiers = (res or {}).get("counts") or {}
        msg = f"Refreshed learned_set_priors.json ({tiers or 'complete'})."
        _emit(msg)
        return True, msg

    if task_id == "housekeeping_hygiene":
        res = _run_housekeeping_hygiene(log_cb=log_cb)
        return bool(res.get("ok")), str(res.get("message") or "Housekeeping complete.")

    if task_id == "refresh_pack_odds":
        from Core.pack_odds_engine import (
            DEFAULT_PENDING_REMINDER_HOURS,
            refresh_all_pack_odds,
            scan_and_ingest_slabsquatch_folder,
        )

        t_cfg = task_cfg if isinstance(task_cfg, dict) else {}
        rem_h = float(t_cfg.get("pending_reminder_hours") or DEFAULT_PENDING_REMINDER_HOURS)
        gd_dir = t_cfg.get("slabsquatch_gdrive_dir")

        etl_note = ""
        try:
            etl_res = scan_and_ingest_slabsquatch_folder(
                gdrive_dir=gd_dir,
                pending_reminder_hours=rem_h,
                now=now,
            )
            ing_n = int((etl_res or {}).get("files_ingested", 0) or 0)
            res_n = len((etl_res or {}).get("pending_resolved") or [])
            rem_n = len((etl_res or {}).get("pending_reminders") or [])
            parts: list[str] = []
            if ing_n > 0:
                parts.append(f"ingested {ing_n} file(s)")
            if res_n > 0:
                parts.append(f"resolved {res_n} pending stub(s)")
            if rem_n > 0:
                parts.append(f"emitted {rem_n} >48h reminder(s)")
            if parts:
                etl_note = f" (SlabSquatch ETL: {', '.join(parts)})"
        except Exception:
            etl_note = ""

        _emit("Refreshing Set_Pack_Odds.json & Set_Pack_Odds.csv...")
        res = refresh_all_pack_odds(fetch_online=False)
        msg = f"{str(res.get('message') or 'Refreshed pack odds & card counts.')}{etl_note}"
        _emit(msg)
        return bool(res.get("success", True)), msg

    if task_id == "daily_log_digest":
        from Core.log_digest import run_daily_log_digest

        t_cfg = task_cfg if isinstance(task_cfg, dict) else {}
        sync_drive = bool(t_cfg.get("sync_to_gdrive", True))
        drive_dir = t_cfg.get("gdrive_sync_dir")
        eff_mode = "today" if (manual and not target_date) else "yesterday"
        _emit(f"Running daily log digest (mode={eff_mode}, target_date={target_date or 'auto'})...")
        res = run_daily_log_digest(
            mode=eff_mode,
            target_date=target_date,
            sync_to_gdrive=sync_drive,
            gdrive_sync_dir=drive_dir,
            now=now,
            log_cb=_emit,
        )
        return bool(res.get("ok", True)), str(res.get("message") or "Daily log digest complete.")

    if task_id == "comc_rss_sync":
        from Core.comc_rss_engine import (
            discover_comc_feeds_for_tracked_sets,
            list_comc_rss_feeds,
            sync_all_comc_rss_feeds,
        )

        disc_note = ""
        try:
            _emit("Running COMC auto-discovery for tracked sets...")
            disc_res = discover_comc_feeds_for_tracked_sets(force=False)
            disc_note = (
                f"Discovery: {disc_res.get('discovered_active', 0)} active, "
                f"{disc_res.get('awaiting_checklist', 0)} awaiting checklist, "
                f"{disc_res.get('awaiting_comc_listing', 0)} awaiting COMC; "
            )
        except Exception:
            disc_note = ""

        feeds = [
            f for f in list_comc_rss_feeds()
            if f.get("enabled", True) and str(f.get("discovery_status") or "active") == "active" and str(f.get("feed_url") or "").strip()
        ]
        if not feeds:
            msg = f"{disc_note}Skipped COMC RSS sync: no active enabled feeds registered.".strip()
            _emit(msg)
            return True, msg
        _emit(f"Syncing {len(feeds)} active COMC RSS feed(s)...")
        res = sync_all_comc_rss_feeds(force=bool(manual))
        msg = (
            f"{disc_note}COMC RSS sync complete: synced {res.get('feeds_synced', 0)}/{res.get('feeds_total', 0)} feed(s), "
            f"upserted {res.get('total_upserted', 0)} floor(s)."
        )
        _emit(msg)
        return True, msg

    raise ValueError(f"Unknown maintenance task_id: {task_id}")


def run_startup_log_digest_catchup(
    schedule_path: Optional[Path] = None,
    logs_root: Optional[Path | str] = None,
    digests_dir: Optional[Path | str] = None,
    now: Optional[datetime] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Startup catch-up scan over the last 7 completed days for any day missing a digest,
    whose raw log grew since the last digest, or whose Drive sync was missed.
    """
    from Core.log_digest import run_daily_log_digest

    cfg = load_maintenance_schedule(schedule_path)
    t_cfg = (cfg.get("tasks") or {}).get("daily_log_digest") or {}
    return run_daily_log_digest(
        mode="catchup",
        logs_root=logs_root,
        digests_dir=digests_dir,
        sync_to_gdrive=bool(t_cfg.get("sync_to_gdrive", True)),
        gdrive_sync_dir=t_cfg.get("gdrive_sync_dir"),
        lookback_days=7,
        now=now,
        log_cb=log_cb,
    )


def run_maintenance_task(
    task_id: str,
    schedule_path: Optional[Path] = None,
    manual: bool = False,
    respect_idle_guard: bool = True,
    task_runner: Optional[Callable[[str], tuple[bool, str]]] = None,
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
    now: Optional[datetime] = None,
    target_date: Optional[str] = None,
) -> dict[str, Any]:
    """
    Executes a single maintenance task with idle-guard deferral, shared background
    task registry tracking, and atomic state persistence.
    """
    if task_id not in TASK_DEFINITIONS:
        return {"success": False, "status": "error", "message": f"Unknown task_id: {task_id}"}

    ref_now = now or datetime.now()
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    cfg = load_maintenance_schedule(schedule_path)
    t_entry = cfg["tasks"][task_id]
    meta = TASK_DEFINITIONS[task_id]
    trigger = "manual" if manual else "scheduled"
    icon = _TASK_ICONS.get(task_id, "🛠️")
    title = meta["label"]
    job_type = f"maintenance_{task_id}"

    if respect_idle_guard:
        busy, reason = is_worker_pool_busy(busy_checker=busy_checker)
        if busy:
            t_entry["last_status"] = "deferred"
            t_entry["deferred_count"] = int(t_entry.get("deferred_count") or 0) + 1
            t_entry["last_message"] = f"Deferred at {now_str} (worker busy: {reason})"
            run_id = register_background_task(
                task_id=task_id,
                job_type=job_type,
                title=title,
                icon=icon,
                trigger=trigger,
                detail=t_entry["last_message"],
            )
            finish_background_task(run_id, status="DEFERRED", detail=t_entry["last_message"])
            saved = save_maintenance_schedule(cfg, schedule_path)
            return {
                "success": False,
                "deferred": True,
                "status": "deferred",
                "task_id": task_id,
                "run_id": run_id,
                "message": t_entry["last_message"],
                "schedule": saved,
            }

    run_id = register_background_task(
        task_id=task_id,
        job_type=job_type,
        title=title,
        icon=icon,
        trigger=trigger,
        detail=f"Starting {title} ({trigger})...",
    )
    update_background_task(run_id, current=0, total=1, percent=10)

    def _stream_log(msg: str) -> None:
        update_background_task(run_id, detail=str(msg), log_line=str(msg))

    ok = False
    error_msg = ""
    finished = False
    try:
        if task_runner is not None:
            _stream_log(f"Executing {title} ({trigger})...")
            ok, msg = task_runner(task_id)
        else:
            ok, msg = _default_task_runner(
                task_id,
                log_cb=_stream_log,
                task_cfg=t_entry,
                manual=manual,
                target_date=target_date,
                now=ref_now,
            )
        t_entry["last_run"] = now_str
        t_entry["last_status"] = "ok" if ok else "error"
        t_entry["last_message"] = f"{'[Manual] ' if manual else ''}{msg}".strip()
        if ok:
            t_entry["deferred_count"] = 0
        else:
            error_msg = t_entry["last_message"]
        finish_background_task(
            run_id,
            status="COMPLETED" if ok else "FAILED",
            detail=t_entry["last_message"],
            error_msg=error_msg,
        )
        finished = True
    except Exception as exc:
        ok = False
        error_msg = str(exc)
        t_entry["last_run"] = now_str
        t_entry["last_status"] = "error"
        t_entry["last_message"] = f"{'[Manual] ' if manual else ''}Error: {exc}"
        finish_background_task(
            run_id,
            status="FAILED",
            detail=t_entry["last_message"],
            error_msg=error_msg,
        )
        finished = True
    finally:
        if not finished:
            finish_background_task(
                run_id,
                status="FAILED",
                detail=t_entry.get("last_message") or "Maintenance task interrupted",
                error_msg=error_msg or "Interrupted",
            )

    saved = save_maintenance_schedule(cfg, schedule_path)
    return {
        "success": bool(ok),
        "deferred": False,
        "status": t_entry["last_status"],
        "task_id": task_id,
        "run_id": run_id,
        "message": t_entry["last_message"],
        "schedule": saved,
    }


def tick_maintenance_scheduler(
    schedule_path: Optional[Path] = None,
    now: Optional[datetime] = None,
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
    task_runner: Optional[Callable[[str], tuple[bool, str]]] = None,
) -> list[dict[str, Any]]:
    """Checks all enabled tasks in `maintenance_schedule.json` and runs due ones when idle."""
    ref_now = now or datetime.now()
    cfg = load_maintenance_schedule(schedule_path)
    results: list[dict[str, Any]] = []
    for tid in TASK_DEFINITIONS:
        t_cfg = cfg["tasks"].get(tid, {})
        if not is_task_due(t_cfg, now=ref_now):
            continue
        res = run_maintenance_task(
            tid,
            schedule_path=schedule_path,
            manual=False,
            respect_idle_guard=True,
            task_runner=task_runner,
            busy_checker=busy_checker,
            now=ref_now,
        )
        results.append(res)
        if res.get("deferred"):
            # Worker pool is busy; remaining due tasks also defer cleanly on this tick
            continue
    return results


# Alias for callers referencing `evaluate_and_run_due_tasks`
evaluate_and_run_due_tasks = tick_maintenance_scheduler


# ==============================================================================
# IDLE-TIME MAINTENANCE ENGINE (ZERO-COST, ZERO-INTERVENTION)
# ==============================================================================
_ACTIVITY_LOCK = threading.Lock()
_LAST_USER_ACTIVITY_TS: float = time.time()
_LAST_USER_ACTIVITY_ROUTE: str = "startup"
_IDLE_ACTIVE_TASK_LOCK = threading.Lock()
_IDLE_ACTIVE_TASK: Optional[str] = None
_IDLE_RUN_LOCK = threading.Lock()

_POLLING_EXACT_ROUTES: set[str] = {
    "/api/lanes",
    "/api/jobs/live",
    "/api/health",
    "/api/health/full",
    "/api/logs",
    "/api/maintenance/idle-status",
    "/api/maintenance/schedule",
    "/api/status",
    "/api/sandbox/status",
    "/api/notifications",
    "/favicon.ico",
}
_POLLING_ROUTE_PREFIXES: tuple[str, ...] = (
    "/static/",
    "/api/logs/",
    "/api/maintenance/reconcile-downloads/status",
    "/api/maintenance/release-dates/status",
)


def is_polling_route(route: str) -> bool:
    clean_r = str(route or "").split("?", 1)[0].strip()
    if not clean_r:
        return True
    if clean_r in _POLLING_EXACT_ROUTES:
        return True
    return any(clean_r.startswith(pref) for pref in _POLLING_ROUTE_PREFIXES)


def record_user_activity(
    route: str = "",
    *,
    source: str = "http",
    now_epoch: Optional[float] = None,
) -> bool:
    """
    Updates `last_user_activity_ts` for interactive user requests while ignoring
    background polling endpoints (`/api/lanes`, `/api/jobs/live`, `/api/health`, `/api/logs`, etc.).
    Returns True if activity was recorded.
    """
    if source == "http" and route and is_polling_route(route):
        return False
    ts = float(now_epoch) if now_epoch is not None else time.time()
    with _ACTIVITY_LOCK:
        global _LAST_USER_ACTIVITY_TS, _LAST_USER_ACTIVITY_ROUTE
        _LAST_USER_ACTIVITY_TS = ts
        _LAST_USER_ACTIVITY_ROUTE = str(route or source or "interactive")
    try:
        from Core.idle_governor import record_activity as _ig_record_activity

        _ig_record_activity(source=source, route=route, now_epoch=ts)
    except Exception:
        pass
    return True


def get_last_user_activity_ts() -> float:
    with _ACTIVITY_LOCK:
        return float(_LAST_USER_ACTIVITY_TS)


def set_last_user_activity_ts(ts: float, route: str = "manual") -> None:
    with _ACTIVITY_LOCK:
        global _LAST_USER_ACTIVITY_TS, _LAST_USER_ACTIVITY_ROUTE
        _LAST_USER_ACTIVITY_TS = float(ts)
        _LAST_USER_ACTIVITY_ROUTE = str(route or "manual")


def get_idle_seconds(now_epoch: Optional[float] = None) -> float:
    now_v = float(now_epoch) if now_epoch is not None else time.time()
    return max(0.0, now_v - get_last_user_activity_ts())


def is_in_quiet_hours(quiet_cfg: Optional[dict[str, Any]], now_dt: Optional[datetime] = None) -> bool:
    if not isinstance(quiet_cfg, dict) or not bool(quiet_cfg.get("enabled", False)):
        return False
    ref_dt = now_dt or datetime.now()
    cur_mins = ref_dt.hour * 60 + ref_dt.minute
    s_h, s_m = (int(x) for x in _normalize_time_of_day(quiet_cfg.get("start"), "02:00").split(":"))
    e_h, e_m = (int(x) for x in _normalize_time_of_day(quiet_cfg.get("end"), "06:00").split(":"))
    start_m = s_h * 60 + s_m
    end_m = e_h * 60 + e_m
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_mins < end_m
    return cur_mins >= start_m or cur_mins < end_m


def is_app_idle(
    cfg: Optional[dict[str, Any]] = None,
    *,
    now_epoch: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
    schedule_path: Optional[Path] = None,
) -> tuple[bool, str, float]:
    """
    Returns `(is_idle, reason, idle_seconds)`.
    True ONLY when idle maintenance is enabled, `idle_seconds >= idle_threshold_minutes * 60`,
    not inside quiet hours, and no foreground/heavy worker slot is active.
    """
    full_cfg = cfg if isinstance(cfg, dict) else load_maintenance_schedule(schedule_path)
    idle_cfg = full_cfg.get("idle_maintenance") if isinstance(full_cfg.get("idle_maintenance"), dict) else build_default_idle_maintenance_config()
    idle_sec = get_idle_seconds(now_epoch=now_epoch)
    if not bool(idle_cfg.get("enabled", True)):
        return False, "disabled", idle_sec
    thresh_sec = max(60.0, float(idle_cfg.get("idle_threshold_minutes", 20)) * 60.0)
    if idle_sec < thresh_sec:
        return False, f"active_recently ({int(idle_sec)}s < {int(thresh_sec)}s)", idle_sec
    if is_in_quiet_hours(idle_cfg.get("quiet_hours"), now_dt=now_dt):
        return False, "quiet_hours", idle_sec
    busy, busy_reason = is_worker_pool_busy(busy_checker=busy_checker)
    if busy:
        return False, f"worker_busy: {busy_reason}", idle_sec
    try:
        from Core.idle_governor import can_start_idle_task as _ig_can_start

        gov_ok, gov_reason = _ig_can_start(now_epoch=now_epoch, foreground_busy=busy)
        if not gov_ok:
            return False, f"idle_governor: {gov_reason}", idle_sec
    except Exception:
        pass
    return True, "idle", idle_sec


def update_idle_maintenance_config(
    updates: dict[str, Any],
    schedule_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Merges `idle_maintenance` settings & per-task toggles into `maintenance_schedule.json`."""
    path = _resolve_schedule_path(schedule_path)
    lock_path = path.with_suffix(".json.lock")
    with interprocess_file_lock(lock_path):
        if path.exists():
            try:
                curr = _normalize_schedule_dict(json.loads(path.read_text(encoding="utf-8-sig")))
            except Exception:
                curr = build_default_schedule()
        else:
            curr = build_default_schedule()
        src = updates.get("idle_maintenance") if isinstance(updates.get("idle_maintenance"), dict) else updates
        merged_idle = dict(curr.get("idle_maintenance") or build_default_idle_maintenance_config())
        if isinstance(src, dict):
            if "enabled" in src:
                merged_idle["enabled"] = bool(src["enabled"])
            if "idle_threshold_minutes" in src:
                merged_idle["idle_threshold_minutes"] = src["idle_threshold_minutes"]
            if "max_task_duration_minutes" in src:
                merged_idle["max_task_duration_minutes"] = src["max_task_duration_minutes"]
            if isinstance(src.get("quiet_hours"), dict):
                merged_idle["quiet_hours"] = {
                    **(merged_idle.get("quiet_hours") or {}),
                    **src["quiet_hours"],
                }
            if isinstance(src.get("tasks"), dict):
                cur_tasks = dict(merged_idle.get("tasks") or {})
                for tid, patch in src["tasks"].items():
                    if tid in IDLE_TASK_DEFINITIONS and isinstance(patch, dict):
                        cur_tasks[tid] = {**(cur_tasks.get(tid) or _default_idle_task_entry(tid)), **patch}
                merged_idle["tasks"] = cur_tasks
        curr["idle_maintenance"] = _normalize_idle_maintenance_dict(merged_idle)
        curr["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(curr, indent=2), encoding="utf-8")
        return curr


def _idle_cache_system_dir() -> Path:
    return Path(_cfg.resolve_sandbox_write_path(CACHE_SYSTEM_DIR))


def _get_tcdb_recon_queue_path(output_path: Optional[Path | str] = None) -> Path:
    return Path(output_path) if output_path is not None else (_idle_cache_system_dir() / "tcdb_recon_queue.json")


def _get_idle_audit_summary_path(output_path: Optional[Path | str] = None) -> Path:
    return Path(output_path) if output_path is not None else (_idle_cache_system_dir() / "idle_audit_summary.json")


def run_idle_tcdb_image_recon(
    *,
    set_checklists_dir: Optional[Path | str] = None,
    reference_templates_dir: Optional[Path | str] = None,
    output_path: Optional[Path | str] = None,
    low_res_kb_threshold: float = 35.0,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """
    Zero-network, zero-Cloudflare local audit of `Set_Checklists/*.csv` vs `Reference_Library/<Set>/`
    identifying missing fronts, missing backs (where front exists), and low-res (<35KB) upgrade candidates.
    Persists `Cache/System/tcdb_recon_queue.json`.
    """
    def _emit(m: str) -> None:
        if log_cb:
            try:
                log_cb(m)
            except Exception:
                pass

    chk_dir = Path(set_checklists_dir) if set_checklists_dir is not None else Path(SET_CHECKLISTS_DIR)
    ref_dir = Path(reference_templates_dir) if reference_templates_dir is not None else Path(REFERENCE_TEMPLATES_DIR)
    out_p = _get_tcdb_recon_queue_path(output_path)

    # Map canonical_set_key -> folder path in Reference_Library
    ref_folders: dict[str, Path] = {}
    if ref_dir.is_dir():
        for ent in sorted(ref_dir.iterdir()):
            if not ent.is_dir() or ent.name.startswith(".") or ent.name.lower() in ("logs", "reports"):
                continue
            sk = canonical_set_key(ent.name.replace("_", " "))
            if sk and sk not in ref_folders:
                ref_folders[sk] = ent

    csv_files = sorted(chk_dir.glob("*.csv")) if chk_dir.is_dir() else []
    sets_summary: list[dict[str, Any]] = []
    tot_miss_f = 0
    tot_miss_b = 0
    tot_upgrades = 0
    sets_scanned = 0

    for csv_p in csv_files:
        if should_yield and should_yield():
            _emit("[IDLE] Yielding TCDB image recon due to resumed user activity.")
            break
        try:
            with open(csv_p, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                rows = list(reader)
        except Exception:
            continue
        if not rows:
            continue

        set_disp = ""
        for r in rows:
            sv = str(r.get("Set") or "").strip()
            if sv:
                set_disp = sv
                break
        if not set_disp:
            set_disp = csv_p.stem.replace("_", " ")
        sk = canonical_set_key(set_disp)
        sets_scanned += 1

        # Index disk files by (cid, side) and (cnum_norm, side)
        by_cid_side: dict[tuple[str, str], int] = {}
        by_cn_side: dict[tuple[str, str], int] = {}
        s_folder = ref_folders.get(sk)
        if s_folder is not None and s_folder.is_dir():
            try:
                with os.scandir(s_folder) as it:
                    for ent in it:
                        if not ent.is_file():
                            continue
                        ext = os.path.splitext(ent.name)[1].lower()
                        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                            continue
                        m_side = re.search(r"_([FB])\.[^.]+$", ent.name, re.IGNORECASE)
                        if not m_side:
                            continue
                        side_c = m_side.group(1).upper()
                        try:
                            b_sz = int(ent.stat().st_size)
                        except OSError:
                            b_sz = 0
                        m_cid = re.search(r"\[TCDB(\d+)\]", ent.name, re.IGNORECASE)
                        if m_cid:
                            k_cid = (m_cid.group(1), side_c)
                            by_cid_side[k_cid] = max(by_cid_side.get(k_cid, 0), b_sz)
                        m_cn = re.search(r"_\[#([^\]]+)\]", ent.name)
                        if m_cn:
                            k_cn = (norm(m_cn.group(1).lstrip("#")), side_c)
                            by_cn_side[k_cn] = max(by_cn_side.get(k_cn, 0), b_sz)
            except OSError:
                pass

        miss_f = 0
        miss_b = 0
        upgrades = 0
        thresh_bytes = int(low_res_kb_threshold * 1024)
        for r in rows:
            cid_raw = str(r.get("TCDB_CID") or r.get("CID") or "").strip()
            cid_digits = re.sub(r"[^0-9]", "", cid_raw)
            cn_norm = norm(str(r.get("Card_Number") or r.get("Card Number") or "").lstrip("#"))
            f_sz = by_cid_side.get((cid_digits, "F"), -1) if cid_digits else -1
            if f_sz < 0 and cn_norm:
                f_sz = by_cn_side.get((cn_norm, "F"), -1)
            b_sz = by_cid_side.get((cid_digits, "B"), -1) if cid_digits else -1
            if b_sz < 0 and cn_norm:
                b_sz = by_cn_side.get((cn_norm, "B"), -1)

            if f_sz < 0:
                miss_f += 1
            else:
                if f_sz < thresh_bytes:
                    upgrades += 1
                if b_sz < 0:
                    miss_b += 1
                elif b_sz < thresh_bytes:
                    upgrades += 1

        if miss_f > 0 or miss_b > 0 or upgrades > 0:
            tot_miss_f += miss_f
            tot_miss_b += miss_b
            tot_upgrades += upgrades
            sets_summary.append({
                "set_name": set_disp,
                "folder_name": s_folder.name if s_folder is not None else sanitize_filename_part(set_disp),
                "total_cards": len(rows),
                "missing_fronts": miss_f,
                "missing_backs": miss_b,
                "upgrade_candidates": upgrades,
                "total_actions": miss_f + miss_b + upgrades,
            })

    sets_summary.sort(key=lambda x: (-int(x["total_actions"]), x["set_name"].lower()))
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sets_scanned": sets_scanned,
        "sets_needing_action": len(sets_summary),
        "totals": {
            "missing_fronts": tot_miss_f,
            "missing_backs": tot_miss_b,
            "upgrade_candidates": tot_upgrades,
        },
        "sets": sets_summary,
    }
    out_p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_p, json.dumps(payload, indent=2), encoding="utf-8")
    _emit(
        f"[IDLE] TCDB Image Recon complete: scanned {sets_scanned} set(s) -> "
        f"{tot_miss_f:,} missing fronts, {tot_miss_b:,} missing backs, {tot_upgrades:,} upgrade candidates."
    )
    return payload


def run_idle_visual_index_sync(
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Incremental DINOv2 + prototype sync ONLY for sets with new/modified images since last watermark."""
    def _emit(m: str) -> None:
        if log_cb:
            try:
                log_cb(m)
            except Exception:
                pass

    wm_path = _idle_cache_system_dir() / "visual_index_watermark.json"
    prev_wm: dict[str, Any] = {}
    if wm_path.is_file():
        try:
            prev_wm = json.loads(wm_path.read_text(encoding="utf-8-sig"))
        except Exception:
            prev_wm = {}
    prev_sets = prev_wm.get("sets") if isinstance(prev_wm.get("sets"), dict) else {}

    curr_sets: dict[str, dict[str, Any]] = {}
    changed_sets: list[str] = []
    seen_sk: set[str] = set()
    for root in (REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR):
        if not root.is_dir():
            continue
        for ent in sorted(root.iterdir()):
            if not ent.is_dir() or ent.name.startswith(".") or ent.name.lower() in ("logs", "reports"):
                continue
            try:
                st = ent.stat()
                cnt = sum(1 for _ in os.scandir(ent))
                sig = f"{int(st.st_mtime_ns)}:{cnt}"
            except OSError:
                continue
            label = ent.name.replace("_", " ").strip()
            sk = canonical_set_key(label)
            key = f"{root.name}::{sk}"
            curr_sets[key] = {"sig": sig, "label": label}
            if prev_sets.get(key, {}).get("sig") != sig and sk not in seen_sk:
                seen_sk.add(sk)
                changed_sets.append(label)

    if not changed_sets:
        _emit("[IDLE] Visual Index Sync: 0 sets changed since last watermark — nothing to embed.")
        return {"ok": True, "changed_sets": [], "newly_embedded": 0, "message": "0 sets changed since last watermark."}

    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "changed_sets": changed_sets, "message": "Yielded on user activity."}

    import cli as _cli_mod

    _emit(f"[IDLE] Visual Index Sync: updating {len(changed_sets)} changed set(s)...")
    res = _cli_mod.run_incremental_visual_db_sync(set_names=changed_sets, reason="idle_visual_index_sync", log_cb=_emit)
    wm_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        wm_path,
        json.dumps({"updated_at": datetime.now().isoformat(timespec="seconds"), "sets": curr_sets}, indent=2),
        encoding="utf-8",
    )
    newly_emb = int(((res.get("neural") or {}).get("newly_embedded")) or 0)
    return {
        "ok": True,
        "changed_sets": changed_sets,
        "newly_embedded": newly_emb,
        "message": f"Incremental visual sync complete for {len(changed_sets)} set(s) (newly_embedded={newly_emb}).",
    }


def run_idle_valuation_refresh(
    *,
    max_cards_per_run: int = 25,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """
    Zero-AI (`allow_neon_escalation=False, manual_deep_ai=False`) valuation refresh prioritizing
    `Needs_Revalue=True` SKUs first, then expired TTL SKUs.
    """
    def _emit(m: str) -> None:
        if log_cb:
            try:
                log_cb(m)
            except Exception:
                pass

    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "updated": 0, "message": "Yielded before valuation refresh."}

    from Core.database import load_inventory_df
    import cli as _cli_mod

    inv_df = load_inventory_df()
    if inv_df is None or inv_df.empty:
        _emit("[IDLE] Valuation Refresh: Inventory is empty.")
        return {"ok": True, "updated": 0, "message": "Inventory empty."}

    reval_skus: list[str] = []
    ttl_skus: list[str] = []
    now_dt = datetime.now()
    for _, row in inv_df.iterrows():
        if str(row.get("Status") or "").strip().lower() == "sold":
            continue
        sku = str(row.get("SKU") or "").strip()
        if not sku:
            continue
        if str(row.get("Needs_Revalue") or "").strip().lower() in ("true", "1", "yes"):
            reval_skus.append(sku)
            continue
        last_val = _parse_iso_dt(str(row.get("Last_Valued") or row.get("Valuation_Date") or ""))
        tier = str(row.get("Rip_Status") or "").strip().lower()
        ttl_days = 3 if tier in ("hot", "prospect", "rookie") else (30 if tier in ("stable", "vintage") else 7)
        if last_val is None or (now_dt - last_val) >= timedelta(days=ttl_days):
            ttl_skus.append(sku)

    target_skus = (reval_skus + ttl_skus)[: max(1, int(max_cards_per_run or 25))]
    if not target_skus:
        _emit("[IDLE] Valuation Refresh: All active inventory valuations are fresh.")
        return {"ok": True, "updated": 0, "message": "All active inventory valuations are fresh."}

    _emit(f"[IDLE] Refreshing {len(target_skus)} valuation(s) (Needs_Revalue={len(reval_skus)}, TTL_expired={len(ttl_skus)}, allow_ai=False)...")
    res = _cli_mod.execute_valuation_pricing_workflow(
        target="inventory",
        skus=target_skus,
        force_refresh=False,
        allow_neon_escalation=False,
        manual_deep_ai=False,
        persist=True,
        log_cb=_emit,
    )
    upd_cnt = len(res.get("updated_skus") or [])
    return {
        "ok": bool(res.get("ok", True)),
        "updated": upd_cnt,
        "targeted": len(target_skus),
        "message": f"Refreshed {upd_cnt}/{len(target_skus)} non-AI valuation(s).",
    }


def run_idle_release_calendar_and_comc(
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Non-Cloudflare release calendar check + COMC auto-discovery + COMC RSS Level-1 floor sync."""
    def _emit(m: str) -> None:
        if log_cb:
            try:
                log_cb(m)
            except Exception:
                pass

    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "message": "Yielded before COMC/release sync."}

    from Core.comc_rss_engine import discover_comc_feeds_for_tracked_sets, sync_all_comc_rss_feeds

    _emit("[IDLE] Running COMC auto-discovery (zero Cloudflare calls)...")
    disc_res = discover_comc_feeds_for_tracked_sets(force=False)
    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "discovery": disc_res, "message": "Yielded after COMC discovery."}

    _emit("[IDLE] Running COMC RSS Level-1 floor sync...")
    rss_res = sync_all_comc_rss_feeds(force=False)
    msg = (
        f"COMC discovery active={disc_res.get('discovered_active', 0)}; "
        f"RSS synced={rss_res.get('feeds_synced', 0)}/{rss_res.get('feeds_total', 0)} "
        f"({rss_res.get('total_upserted', 0)} floor(s) upserted)."
    )
    _emit(f"[IDLE] {msg}")
    return {"ok": True, "discovery": disc_res, "rss": rss_res, "message": msg}


def run_idle_attribute_and_subset_audit(
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Dry-run checklist attribute audit + dry-run redundant subset prefix scan."""
    def _emit(m: str) -> None:
        if log_cb:
            try:
                log_cb(m)
            except Exception:
                pass

    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "message": "Yielded before audit."}

    from Core.database import (
        audit_inventory_attributes_against_checklist,
        cleanup_redundant_set_prefixes_in_checklists,
    )

    _emit("[IDLE] Running dry-run checklist attribute audit...")
    attr_res = audit_inventory_attributes_against_checklist(apply_fixes=False)
    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "message": "Yielded during audit."}

    _emit("[IDLE] Running dry-run redundant subset prefix scan...")
    sub_res = cleanup_redundant_set_prefixes_in_checklists(dry_run=True, log_cb=_emit)
    summary = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "attribute_mismatches": int(attr_res.get("mismatch_count", 0) or 0),
        "inventory_scanned": int(attr_res.get("scanned", 0) or 0),
        "redundant_subset_diffs": int(sub_res.get("total_diffs", 0) or 0),
        "redundant_subset_sets": int(sub_res.get("sets_affected", 0) or 0),
        "redundant_checklist_rows": int(sub_res.get("total_checklist_rows", 0) or 0),
    }
    sum_p = _get_idle_audit_summary_path()
    sum_p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(sum_p, json.dumps(summary, indent=2), encoding="utf-8")
    msg = (
        f"Dry-run audits: {summary['attribute_mismatches']} attr mismatch(es), "
        f"{summary['redundant_subset_diffs']} subset prefix diff(s) across {summary['redundant_subset_sets']} set(s)."
    )
    _emit(f"[IDLE] {msg}")
    return {"ok": True, "summary": summary, "message": msg}


def run_idle_log_sync(
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Incremental daily log snapshot sync to Google Drive when today's logs changed."""
    def _emit(m: str) -> None:
        if log_cb:
            try:
                log_cb(m)
            except Exception:
                pass

    if should_yield and should_yield():
        return {"ok": False, "yielded": True, "message": "Yielded before log sync."}

    today_ymd = datetime.now().strftime("%Y%m%d")
    today_dir = Path(DAILY_LOGS_ROOT) / today_ymd
    sig = "empty"
    if today_dir.is_dir():
        cnt = 0
        max_mt = 0
        tot_sz = 0
        for p in today_dir.iterdir():
            if p.is_file():
                try:
                    st = p.stat()
                    cnt += 1
                    max_mt = max(max_mt, int(st.st_mtime_ns))
                    tot_sz += int(st.st_size)
                except OSError:
                    pass
        sig = f"{today_ymd}:{cnt}:{max_mt}:{tot_sz}"

    wm_p = _idle_cache_system_dir() / "idle_log_sync_watermark.json"
    prev_sig = ""
    if wm_p.is_file():
        try:
            prev_sig = str(json.loads(wm_p.read_text(encoding="utf-8-sig")).get("sig") or "")
        except Exception:
            prev_sig = ""
    if sig == prev_sig:
        _emit("[IDLE] Log Sync: Daily logs unchanged since last upload.")
        return {"ok": True, "synced": False, "message": "Daily logs unchanged since last upload."}

    from Core.settings_backup import sync_daily_logs_to_gdrive

    _emit("[IDLE] Syncing daily log snapshot to Google Drive...")
    res = sync_daily_logs_to_gdrive()
    if res.get("ok"):
        wm_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            wm_p,
            json.dumps({"updated_at": datetime.now().isoformat(timespec="seconds"), "sig": sig}, indent=2),
            encoding="utf-8",
        )
    msg = str(res.get("message") or "Log snapshot sync complete.")
    _emit(f"[IDLE] {msg}")
    return {"ok": bool(res.get("ok", True)), "synced": bool(res.get("ok", False)), "message": msg}


def _default_idle_task_runner(
    task_id: str,
    *,
    task_cfg: Optional[dict[str, Any]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_yield: Optional[Callable[[], bool]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    if task_id == "idle_visual_index_sync":
        r = run_idle_visual_index_sync(log_cb=log_cb, should_yield=should_yield)
        return bool(r.get("ok", True)), str(r.get("message") or ""), r
    if task_id == "idle_valuation_refresh":
        max_c = int((task_cfg or {}).get("max_cards_per_run") or 25)
        r = run_idle_valuation_refresh(max_cards_per_run=max_c, log_cb=log_cb, should_yield=should_yield)
        return bool(r.get("ok", True)), str(r.get("message") or ""), r
    if task_id == "idle_tcdb_image_recon":
        r = run_idle_tcdb_image_recon(log_cb=log_cb, should_yield=should_yield)
        totals = r.get("totals") or {}
        msg = (
            f"Recon: {totals.get('missing_fronts', 0)} missing fronts, "
            f"{totals.get('missing_backs', 0)} missing backs, "
            f"{totals.get('upgrade_candidates', 0)} upgrade candidates."
        )
        return True, msg, r
    if task_id == "idle_release_calendar_and_comc":
        r = run_idle_release_calendar_and_comc(log_cb=log_cb, should_yield=should_yield)
        return bool(r.get("ok", True)), str(r.get("message") or ""), r
    if task_id == "idle_attribute_and_subset_audit":
        r = run_idle_attribute_and_subset_audit(log_cb=log_cb, should_yield=should_yield)
        return bool(r.get("ok", True)), str(r.get("message") or ""), r
    if task_id == "idle_log_sync":
        r = run_idle_log_sync(log_cb=log_cb, should_yield=should_yield)
        return bool(r.get("ok", True)), str(r.get("message") or ""), r
    raise ValueError(f"Unknown idle task_id: {task_id}")


def run_idle_maintenance_task(
    task_id: str,
    *,
    schedule_path: Optional[Path] = None,
    manual: bool = False,
    task_runner: Optional[Callable[[str], tuple[bool, str]]] = None,
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Executes a single idle maintenance task sequentially with `[IDLE]` Monitor logging."""
    if task_id not in IDLE_TASK_DEFINITIONS:
        return {"success": False, "ok": False, "status": "error", "message": f"Unknown idle task_id: {task_id}"}

    ref_now = now or datetime.now()
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    meta = IDLE_TASK_DEFINITIONS[task_id]
    title = f"[IDLE] {meta['label']}"
    start_activity_ts = get_last_user_activity_ts()

    def _should_yield() -> bool:
        if manual:
            return False
        if get_last_user_activity_ts() > start_activity_ts:
            return True
        busy, _ = is_worker_pool_busy(busy_checker=busy_checker)
        return bool(busy)

    with _IDLE_RUN_LOCK:
        cfg = load_maintenance_schedule(schedule_path)
        idle_cfg = cfg.setdefault("idle_maintenance", build_default_idle_maintenance_config())
        t_entry = idle_cfg.setdefault("tasks", {}).setdefault(task_id, _default_idle_task_entry(task_id))

        with _IDLE_ACTIVE_TASK_LOCK:
            global _IDLE_ACTIVE_TASK
            _IDLE_ACTIVE_TASK = task_id

        ok = False
        msg = ""
        summary_d: dict[str, Any] = {}
        try:
            with begin_monitored_operation(
                task_id,
                f"idle_{task_id}" if not task_id.startswith("idle_") else task_id,
                title,
                icon=meta.get("icon", "💤"),
                trigger="manual" if manual else "idle",
                detail=f"Starting {title}...",
                log_slug="idle_maintenance",
            ) as op:
                if task_runner is not None:
                    op.log(f"[IDLE] Running {meta['label']}...")
                    res_t = task_runner(task_id)
                    if isinstance(res_t, tuple) and len(res_t) >= 2:
                        ok, msg = bool(res_t[0]), str(res_t[1])
                        if len(res_t) >= 3 and isinstance(res_t[2], dict):
                            summary_d = res_t[2]
                    else:
                        ok, msg = True, str(res_t)
                else:
                    ok, msg, summary_d = _default_idle_task_runner(
                        task_id,
                        task_cfg=t_entry,
                        log_cb=op.log,
                        should_yield=_should_yield,
                    )
                t_entry["last_run"] = now_str
                t_entry["last_status"] = "ok" if ok else "error"
                t_entry["last_message"] = msg
                if isinstance(summary_d, dict):
                    t_entry["last_summary"] = {
                        k: v for k, v in summary_d.items() if k in ("totals", "summary", "updated", "newly_embedded", "sets_scanned", "sets_needing_action", "synced")
                    }
                op.finish(
                    status="COMPLETED" if ok else "FAILED",
                    detail=msg,
                    error_msg="" if ok else msg,
                )
        except Exception as exc:
            ok = False
            msg = f"Error: {exc}"
            t_entry["last_run"] = now_str
            t_entry["last_status"] = "error"
            t_entry["last_message"] = msg
        finally:
            with _IDLE_ACTIVE_TASK_LOCK:
                _IDLE_ACTIVE_TASK = None

        saved = save_maintenance_schedule(cfg, schedule_path)
        return {
            "ok": bool(ok),
            "success": bool(ok),
            "task_id": task_id,
            "status": t_entry["last_status"],
            "message": msg,
            "summary": summary_d,
            "schedule": saved,
        }


def tick_idle_maintenance(
    *,
    schedule_path: Optional[Path] = None,
    now_epoch: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
    task_runner: Optional[Callable[[str], tuple[bool, str]]] = None,
) -> dict[str, Any]:
    """
    Checks if the app is idle; if so, picks the next enabled idle task whose
    `cooldown_hours` has elapsed and runs at most ONE task sequentially.
    """
    ref_dt = now_dt or datetime.now()
    cfg = load_maintenance_schedule(schedule_path)
    idle_ok, idle_reason, idle_sec = is_app_idle(
        cfg,
        now_epoch=now_epoch,
        now_dt=ref_dt,
        busy_checker=busy_checker,
        schedule_path=schedule_path,
    )
    if not idle_ok:
        return {"ran": False, "reason": idle_reason, "idle_seconds": round(idle_sec, 1)}

    # Also advance one queued idle governor micro-chunk if present
    try:
        from Core.idle_governor import get_pending_micro_tasks, run_next_micro_chunk

        if get_pending_micro_tasks():
            chunk_res = run_next_micro_chunk(now_epoch=now_epoch, foreground_busy=False)
            if chunk_res.get("ran"):
                return {
                    "ran": True,
                    "task_id": str(chunk_res.get("task_id") or "micro_task"),
                    "idle_seconds": round(idle_sec, 1),
                    "result": chunk_res,
                }
    except Exception:
        pass

    idle_tasks = ((cfg.get("idle_maintenance") or {}).get("tasks")) or {}
    for tid in IDLE_TASK_DEFINITIONS:
        t_cfg = idle_tasks.get(tid) or {}
        if not bool(t_cfg.get("enabled", True)):
            continue
        cooldown_h = float(t_cfg.get("cooldown_hours") or IDLE_TASK_DEFINITIONS[tid]["default_cooldown_hours"])
        last_dt = _parse_iso_dt(str(t_cfg.get("last_run") or ""))
        if last_dt is not None and (ref_dt - last_dt) < timedelta(hours=cooldown_h):
            continue
        res = run_idle_maintenance_task(
            tid,
            schedule_path=schedule_path,
            manual=False,
            task_runner=task_runner,
            busy_checker=busy_checker,
            now=ref_dt,
        )
        return {"ran": True, "task_id": tid, "idle_seconds": round(idle_sec, 1), "result": res}

    return {"ran": False, "reason": "all_tasks_in_cooldown", "idle_seconds": round(idle_sec, 1)}


def get_idle_maintenance_status(
    *,
    schedule_path: Optional[Path] = None,
    now_epoch: Optional[float] = None,
    busy_checker: Optional[Callable[[], tuple[bool, str]]] = None,
) -> dict[str, Any]:
    """Returns full idle-maintenance configuration, live idle timer, recon queue, and audit summary."""
    cfg = load_maintenance_schedule(schedule_path)
    idle_cfg = cfg.get("idle_maintenance") or build_default_idle_maintenance_config()
    idle_ok, idle_reason, idle_sec = is_app_idle(
        cfg,
        now_epoch=now_epoch,
        busy_checker=busy_checker,
        schedule_path=schedule_path,
    )
    busy, busy_reason = is_worker_pool_busy(busy_checker=busy_checker)
    with _IDLE_ACTIVE_TASK_LOCK:
        active_task = _IDLE_ACTIVE_TASK

    recon_q: dict[str, Any] = {"generated_at": "", "sets_scanned": 0, "sets_needing_action": 0, "totals": {"missing_fronts": 0, "missing_backs": 0, "upgrade_candidates": 0}, "sets": []}
    rq_p = _get_tcdb_recon_queue_path()
    if rq_p.is_file():
        try:
            raw_rq = json.loads(rq_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_rq, dict):
                recon_q = raw_rq
        except Exception:
            pass

    audit_sum: dict[str, Any] = {}
    as_p = _get_idle_audit_summary_path()
    if as_p.is_file():
        try:
            raw_as = json.loads(as_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_as, dict):
                audit_sum = raw_as
        except Exception:
            pass

    return {
        "ok": True,
        "success": True,
        "idle_maintenance": idle_cfg,
        "idle_seconds": round(idle_sec, 1),
        "threshold_seconds": int(idle_cfg.get("idle_threshold_minutes", 20)) * 60,
        "is_idle": idle_ok,
        "idle_reason": idle_reason,
        "worker_busy": busy,
        "busy_reason": busy_reason,
        "active_idle_task": active_task,
        "tcdb_recon_queue": recon_q,
        "audit_summary": audit_sum,
    }


def start_maintenance_scheduler_daemon(
    poll_seconds: int = 60,
    shutdown_event: Optional[threading.Event] = None,
) -> bool:
    """Starts the singleton background maintenance scheduler thread."""
    global _DAEMON_STARTED
    with _DAEMON_LOCK:
        if _DAEMON_STARTED:
            return False
        _DAEMON_STARTED = True

    interval = max(10, int(poll_seconds or 60))

    def _should_stop() -> bool:
        return _DAEMON_STOP_EVENT.is_set() or (shutdown_event is not None and shutdown_event.is_set())

    def _loop():
        # Short initial delay so startup cache prewarm finishes first
        if _DAEMON_STOP_EVENT.wait(timeout=min(15, interval)) or _should_stop():
            return
        try:
            run_startup_log_digest_catchup()
        except Exception:
            pass
        while not _should_stop():
            try:
                evaluate_and_run_due_tasks()
            except Exception:
                pass
            try:
                tick_idle_maintenance()
            except Exception:
                pass
            if _DAEMON_STOP_EVENT.wait(timeout=interval) or _should_stop():
                break

    t = threading.Thread(target=_loop, name="tabulas-maintenance-scheduler", daemon=True)
    t.start()
    return True


def stop_maintenance_scheduler_daemon() -> None:
    """Signals the maintenance scheduler daemon thread to exit promptly."""
    _DAEMON_STOP_EVENT.set()


def spawn_detached_shutdown_log_sync(
    *,
    allow_in_test: bool = False,
    popen_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """
    Spawns a detached, windowless `cli.py --bg-shutdown-log-sync` helper process so
    daily log digest regeneration + Google Drive sync finishes even after the Hub exits.
    Automatically disabled in pytest, isolated test vault, and sandbox modes unless
    `allow_in_test=True`.
    """
    import subprocess
    import sys

    if not allow_in_test:
        if os.environ.get("PYTEST_CURRENT_TEST") or str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
            return {"ok": True, "spawned": False, "reason": "disabled_in_test"}
        try:
            from Core.config import is_dev_sandbox_overlay

            if is_dev_sandbox_overlay():
                return {"ok": True, "spawned": False, "reason": "disabled_in_sandbox"}
        except Exception:
            pass

    cli_py = Path(__file__).resolve().parent.parent / "cli.py"
    cmd = [sys.executable, str(cli_py), "--bg-shutdown-log-sync"]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
        new_grp = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        no_win = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        kwargs["creationflags"] = detached | new_grp | no_win
    else:
        kwargs["start_new_session"] = True

    spawner = popen_fn if popen_fn is not None else subprocess.Popen
    try:
        proc = spawner(cmd, **kwargs)
        return {
            "ok": True,
            "spawned": True,
            "cmd": cmd,
            "pid": getattr(proc, "pid", None),
            "creationflags": kwargs.get("creationflags", 0),
        }
    except Exception as exc:
        return {"ok": False, "spawned": False, "error": str(exc), "cmd": cmd}
