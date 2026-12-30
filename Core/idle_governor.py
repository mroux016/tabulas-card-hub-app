"""
True Idle-Only Resource Governor & OS Process Priority Helper (`Core/idle_governor.py`).

Enforces strict idle discipline so background heavy tasks (visual index sync, DINOv2
embedding updates, prototype composite rebuilds, maintenance sweeps) NEVER starve
foreground UI responsiveness:
  1. 15-minute (900s) startup cooldown (`now - app_started_at >= cooldown_seconds`)
  2. 15-minute (900s) inactivity cooldown (`now - last_user_activity_at >= cooldown_seconds`)
  3. Zero foreground jobs running (`not foreground_busy`)
  4. Immediate yield on any interactive user activity ping or foreground job start
  5. Short resumable micro-chunks with persisted cursors
  6. Explicit manual override (`run-now`) for queued idle micro-tasks
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import Core.config as _cfg

DEFAULT_IDLE_COOLDOWN_SECONDS = 900

_LOCK = threading.RLock()
_APP_STARTED_AT = time.time()
_LAST_USER_ACTIVITY_AT = _APP_STARTED_AT
_LAST_ACTIVITY_SOURCE = "startup"
_LAST_ACTIVITY_ROUTE = "startup"
_FOREGROUND_JOBS: dict[str, str] = {}
_FOREGROUND_BUSY_OVERRIDE: Optional[bool] = None
_ACTIVE_MICRO_TASK: Optional[dict[str, Any]] = None
_ACTIVE_MICRO_MANUAL_OVERRIDE = False
_YIELD_EVENT = threading.Event()
_TASK_SEQ = 0


def _cache_system_dir() -> Path:
    d = Path(_cfg.CACHE_SYSTEM_DIR)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def _state_file_path() -> Path:
    return _cache_system_dir() / "idle_governor_state.json"


def _cursor_file_path() -> Path:
    return _cache_system_dir() / "idle_micro_cursors.json"


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return dict(default)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    try:
        target = _cfg.resolve_sandbox_write_path(path) if hasattr(_cfg, "resolve_sandbox_write_path") else path
        target.parent.mkdir(parents=True, exist_ok=True)
        _cfg.atomic_write_text(target, json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _load_state_unlocked() -> dict[str, Any]:
    st = _read_json(
        _state_file_path(),
        {
            "app_started_at": _APP_STARTED_AT,
            "last_user_activity_at": _LAST_USER_ACTIVITY_AT,
            "cooldown_seconds": DEFAULT_IDLE_COOLDOWN_SECONDS,
            "queue": [],
            "foreground_jobs": {},
            "active_micro_task": None,
        },
    )
    if not isinstance(st.get("queue"), list):
        st["queue"] = []
    if not isinstance(st.get("foreground_jobs"), dict):
        st["foreground_jobs"] = {}
    return st


def _save_state_unlocked(st: dict[str, Any]) -> None:
    _write_json(_state_file_path(), st)


def _is_polling_route(route: str) -> bool:
    clean_r = str(route or "").split("?", 1)[0].strip()
    if not clean_r:
        return False
    if clean_r in (
        "/api/idle-governor/status",
        "/api/cf/status",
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
    ):
        return True
    if any(
        clean_r.startswith(p)
        for p in (
            "/static/",
            "/api/logs/",
            "/api/maintenance/reconcile-downloads/status",
            "/api/maintenance/release-dates/status",
        )
    ):
        return True
    try:
        from Core.maintenance_scheduler import is_polling_route as _ms_is_polling

        return bool(_ms_is_polling(clean_r))
    except Exception:
        return False


def _format_duration_compact(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    mins, rem = divmod(sec, 60)
    if mins >= 60:
        hrs, mins_rem = divmod(mins, 60)
        return f"{hrs}h {mins_rem}m"
    if mins > 0:
        return f"{mins}m {rem}s"
    return f"{rem}s"


def get_subprocess_priority_flags(tier: str = "foreground") -> int:
    """
    Returns Windows subprocess `creationflags`:
      - `"foreground"` -> `CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS`
      - `"idle"` -> `CREATE_NO_WINDOW | IDLE_PRIORITY_CLASS`
    Returns `0` on non-Windows platforms.
    """
    if not sys.platform.startswith("win"):
        return 0
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    if str(tier or "foreground").strip().lower() == "idle":
        flags |= int(getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x00000040))
    else:
        flags |= int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000))
    return flags


def record_activity(
    source: str = "http",
    route: str = "",
    *,
    now_epoch: Optional[float] = None,
) -> bool:
    """
    Records interactive user activity (ignoring background polling routes).
    Immediately sets yield signal if an automatic idle micro-task is running.
    """
    global _LAST_USER_ACTIVITY_AT, _LAST_ACTIVITY_SOURCE, _LAST_ACTIVITY_ROUTE
    src = str(source or "http").strip().lower()
    rt = str(route or "").strip()
    if src == "http" and rt and _is_polling_route(rt):
        return False

    ts = float(now_epoch) if now_epoch is not None else time.time()
    with _LOCK:
        _LAST_USER_ACTIVITY_AT = max(_LAST_USER_ACTIVITY_AT, ts) if now_epoch is None else ts
        _LAST_ACTIVITY_SOURCE = src or "ui"
        _LAST_ACTIVITY_ROUTE = rt
        st = _load_state_unlocked()
        st["last_user_activity_at"] = _LAST_USER_ACTIVITY_AT
        st["last_activity_source"] = _LAST_ACTIVITY_SOURCE
        st["last_activity_route"] = _LAST_ACTIVITY_ROUTE
        _save_state_unlocked(st)
        if _ACTIVE_MICRO_TASK is not None and not _ACTIVE_MICRO_MANUAL_OVERRIDE:
            _YIELD_EVENT.set()
    return True


def notify_foreground_job_start(job_id: str, job_type: str = "") -> None:
    jid = str(job_id or job_type or "fg_job").strip()
    with _LOCK:
        _FOREGROUND_JOBS[jid] = str(job_type or jid)
        st = _load_state_unlocked()
        fg = st.get("foreground_jobs") or {}
        fg[jid] = str(job_type or jid)
        st["foreground_jobs"] = fg
        _save_state_unlocked(st)
        if _ACTIVE_MICRO_TASK is not None and not _ACTIVE_MICRO_MANUAL_OVERRIDE:
            _YIELD_EVENT.set()


def notify_foreground_job_finish(job_id: str, job_type: str = "") -> None:
    jid = str(job_id or job_type or "").strip()
    with _LOCK:
        if jid:
            _FOREGROUND_JOBS.pop(jid, None)
        st = _load_state_unlocked()
        fg = st.get("foreground_jobs") or {}
        if jid:
            fg.pop(jid, None)
        st["foreground_jobs"] = fg
        _save_state_unlocked(st)


def set_foreground_busy(busy: Optional[bool]) -> None:
    """Explicit foreground busy flag helper (used by tests or host overrides)."""
    global _FOREGROUND_BUSY_OVERRIDE
    with _LOCK:
        _FOREGROUND_BUSY_OVERRIDE = busy
        if busy and _ACTIVE_MICRO_TASK is not None and not _ACTIVE_MICRO_MANUAL_OVERRIDE:
            _YIELD_EVENT.set()


def _resolve_foreground_busy_unlocked(explicit: Optional[bool] = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    if _FOREGROUND_BUSY_OVERRIDE is not None:
        return bool(_FOREGROUND_BUSY_OVERRIDE)
    if _FOREGROUND_JOBS:
        return True
    try:
        st = _load_state_unlocked()
        if st.get("foreground_jobs"):
            return True
    except Exception:
        pass
    return False


def can_start_idle_task(
    now_epoch: Optional[float] = None,
    *,
    foreground_busy: Optional[bool] = None,
    manual_override: bool = False,
) -> tuple[bool, str]:
    """
    Requires ALL THREE unless `manual_override=True`:
      1. `now - app_started_at >= cooldown_seconds`
      2. `now - last_user_activity_at >= cooldown_seconds`
      3. `not foreground_busy`
    """
    if manual_override:
        return True, "manual_override"
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    with _LOCK:
        cd = float(DEFAULT_IDLE_COOLDOWN_SECONDS)
        startup_rem = max(0.0, cd - (now_ts - _APP_STARTED_AT))
        activity_rem = max(0.0, cd - (now_ts - _LAST_USER_ACTIVITY_AT))
        fg_busy = _resolve_foreground_busy_unlocked(foreground_busy)
    if fg_busy:
        return False, "foreground_busy"
    if startup_rem > 0.0:
        return False, f"startup_cooldown ({int(round(startup_rem))}s remaining)"
    if activity_rem > 0.0:
        return False, f"user_active ({int(round(activity_rem))}s remaining)"
    return True, "idle_ready"


def should_yield(
    task_started_at: Optional[float] = None,
    now_epoch: Optional[float] = None,
    *,
    manual_override: bool = False,
    foreground_busy: Optional[bool] = None,
) -> tuple[bool, str]:
    if manual_override:
        return False, ""
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    with _LOCK:
        if _YIELD_EVENT.is_set():
            return True, "activity_yield"
        if _resolve_foreground_busy_unlocked(foreground_busy):
            return True, "foreground_busy"
        if task_started_at is not None and _LAST_USER_ACTIVITY_AT >= float(task_started_at):
            return True, "user_activity"
        cd = float(DEFAULT_IDLE_COOLDOWN_SECONDS)
        if (now_ts - _LAST_USER_ACTIVITY_AT) < cd:
            return True, "user_active_cooldown"
    return False, ""


def enqueue_micro_task(
    task_type: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    task_id: str = "",
    dedupe_key: str = "",
) -> dict[str, Any]:
    """Enqueues a resumable idle micro-task without running it inline."""
    global _TASK_SEQ
    ttype = str(task_type or "").strip()
    if not ttype:
        return {"ok": False, "error": "task_type is required"}
    pl = dict(payload) if isinstance(payload, dict) else {}
    now_ts = time.time()
    with _LOCK:
        st = _load_state_unlocked()
        queue: list[dict[str, Any]] = st.get("queue") or []
        d_key = str(dedupe_key or "").strip()
        if ttype == "visual_index_sync" and isinstance(pl.get("sets"), list):
            # Merge set lists into an existing pending visual_index_sync item cleanly
            new_sets = [str(s).strip() for s in pl.get("sets") if str(s or "").strip()]
            for item in queue:
                if item.get("task_type") == "visual_index_sync":
                    existing_pl = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                    merged_sets: list[str] = []
                    seen_s: set[str] = set()
                    for s in list(existing_pl.get("sets") or []) + new_sets:
                        sv = str(s or "").strip()
                        if sv and sv.lower() not in seen_s:
                            seen_s.add(sv.lower())
                            merged_sets.append(sv)
                    existing_pl["sets"] = merged_sets
                    existing_pl["newly_downloaded"] = int(existing_pl.get("newly_downloaded") or 0) + int(pl.get("newly_downloaded") or 0)
                    item["payload"] = existing_pl
                    item["updated_at"] = now_ts
                    st["queue"] = queue
                    _save_state_unlocked(st)
                    return {"ok": True, "merged": True, "task": dict(item)}
        if d_key:
            for item in queue:
                if str(item.get("dedupe_key") or "") == d_key:
                    item["payload"] = pl
                    item["updated_at"] = now_ts
                    st["queue"] = queue
                    _save_state_unlocked(st)
                    return {"ok": True, "merged": True, "task": dict(item)}
        _TASK_SEQ += 1
        tid = str(task_id or f"{ttype}_{int(now_ts * 1000)}_{_TASK_SEQ}").strip()
        entry = {
            "task_id": tid,
            "task_type": ttype,
            "payload": pl,
            "dedupe_key": d_key,
            "enqueued_at": now_ts,
            "updated_at": now_ts,
            "attempts": 0,
        }
        queue.append(entry)
        st["queue"] = queue
        _save_state_unlocked(st)
        return {"ok": True, "merged": False, "task": dict(entry)}


def get_pending_micro_tasks() -> list[dict[str, Any]]:
    with _LOCK:
        st = _load_state_unlocked()
        return [dict(x) for x in (st.get("queue") or []) if isinstance(x, dict)]


def load_cursor(task_key: str) -> dict[str, Any]:
    key = str(task_key or "").strip()
    if not key:
        return {}
    with _LOCK:
        data = _read_json(_cursor_file_path(), {})
        val = data.get(key)
        return dict(val) if isinstance(val, dict) else {}


def save_cursor(task_key: str, cursor_data: dict[str, Any]) -> None:
    key = str(task_key or "").strip()
    if not key:
        return
    with _LOCK:
        data = _read_json(_cursor_file_path(), {})
        data[key] = {**dict(cursor_data or {}), "saved_at": time.time()}
        _write_json(_cursor_file_path(), data)


def clear_cursor(task_key: str) -> None:
    key = str(task_key or "").strip()
    if not key:
        return
    with _LOCK:
        data = _read_json(_cursor_file_path(), {})
        if key in data:
            data.pop(key, None)
            _write_json(_cursor_file_path(), data)


def _default_micro_task_handler(task: dict[str, Any], cursor: dict[str, Any], *, max_items: int) -> dict[str, Any]:
    """Built-in safe resumable handler for queued `visual_index_sync` micro-tasks."""
    ttype = str(task.get("task_type") or "")
    pl = task.get("payload") if isinstance(task.get("payload"), dict) else {}
    if ttype == "visual_index_sync":
        sets = [str(s).strip() for s in (pl.get("sets") or []) if str(s or "").strip()]
        idx = int(cursor.get("offset") or 0)
        if not sets or idx >= len(sets):
            return {"done": True, "processed": 0, "cursor": {}}
        chunk = sets[idx : idx + max(1, min(int(max_items), 2))]
        try:
            import cli as _cli_mod

            if hasattr(_cli_mod, "run_incremental_visual_db_sync"):
                _cli_mod.run_incremental_visual_db_sync(set_names=chunk, reason="idle_micro_task")
        except Exception:
            pass
        new_off = idx + len(chunk)
        return {
            "done": new_off >= len(sets),
            "processed": len(chunk),
            "cursor": {"offset": new_off, "total": len(sets)},
        }
    return {"done": True, "processed": 0, "cursor": {}}


def run_next_micro_chunk(
    handler: Optional[Callable[..., dict[str, Any]]] = None,
    *,
    task_id: str = "",
    max_items: int = 20,
    max_seconds: float = 8.0,
    manual_override: bool = False,
    now_epoch: Optional[float] = None,
    foreground_busy: Optional[bool] = None,
) -> dict[str, Any]:
    """
    Runs a single short, resumable chunk of the next (or targeted `task_id`) queued
    idle micro-task, saving cursor state and yielding promptly on activity/foreground work.
    """
    global _ACTIVE_MICRO_TASK, _ACTIVE_MICRO_MANUAL_OVERRIDE

    can_run, gate_reason = can_start_idle_task(
        now_epoch=now_epoch,
        foreground_busy=foreground_busy,
        manual_override=manual_override,
    )
    if not can_run:
        return {"ok": True, "ran": False, "yielded": False, "reason": gate_reason, "done": False}

    with _LOCK:
        st = _load_state_unlocked()
        queue: list[dict[str, Any]] = st.get("queue") or []
        if not queue:
            return {"ok": True, "ran": False, "yielded": False, "reason": "queue_empty", "done": True}
        pick_idx = 0
        if task_id:
            found = next((i for i, x in enumerate(queue) if str(x.get("task_id") or "") == str(task_id)), -1)
            if found < 0:
                return {"ok": False, "ran": False, "yielded": False, "reason": "task_not_found", "done": False}
            pick_idx = found
        task = dict(queue[pick_idx])
        tid = str(task.get("task_id") or "")
        task["attempts"] = int(task.get("attempts") or 0) + 1
        queue[pick_idx] = task
        st["queue"] = queue
        _ACTIVE_MICRO_TASK = {
            "task_id": tid,
            "task_type": str(task.get("task_type") or ""),
            "started_at": time.time(),
            "manual_override": bool(manual_override),
        }
        _ACTIVE_MICRO_MANUAL_OVERRIDE = bool(manual_override)
        st["active_micro_task"] = dict(_ACTIVE_MICRO_TASK)
        _YIELD_EVENT.clear()
        _save_state_unlocked(st)

    started_wall = time.time()
    started_mono = time.monotonic()
    cursor_key = tid or str(task.get("task_type") or "default")
    cur_cursor = load_cursor(cursor_key)
    fn = handler or _default_micro_task_handler
    yielded = False
    yield_reason = ""
    done = False
    processed = 0
    slice_err: Optional[str] = None

    try:
        while (time.monotonic() - started_mono) < max(0.2, float(max_seconds)):
            yld, y_rsn = should_yield(
                task_started_at=started_wall,
                now_epoch=now_epoch,
                manual_override=manual_override,
                foreground_busy=foreground_busy,
            )
            if yld:
                yielded = True
                yield_reason = y_rsn
                break
            rem_items = max(1, int(max_items) - processed)
            try:
                res = fn(task, dict(cur_cursor), max_items=rem_items)
            except TypeError:
                res = fn(task, dict(cur_cursor))
            if not isinstance(res, dict):
                res = {"done": True, "processed": 1}
            processed += int(res.get("processed") or 0)
            if isinstance(res.get("cursor"), dict):
                cur_cursor = dict(res["cursor"])
                save_cursor(cursor_key, cur_cursor)
            if bool(res.get("done", False)):
                done = True
                break
            if processed >= int(max_items):
                break
            if bool(res.get("yielded", False)):
                yielded = True
                yield_reason = str(res.get("reason") or "handler_yield")
                break
    except Exception as exc:
        slice_err = f"{type(exc).__name__}: {exc}"
    finally:
        with _LOCK:
            _ACTIVE_MICRO_TASK = None
            _ACTIVE_MICRO_MANUAL_OVERRIDE = False
            _YIELD_EVENT.clear()
            st_f = _load_state_unlocked()
            st_f["active_micro_task"] = None
            if done:
                st_f["queue"] = [x for x in (st_f.get("queue") or []) if str(x.get("task_id") or "") != tid]
            _save_state_unlocked(st_f)
        if done:
            clear_cursor(cursor_key)

    return {
        "ok": slice_err is None,
        "ran": True,
        "task_id": tid,
        "processed": processed,
        "done": done,
        "yielded": yielded,
        "reason": yield_reason or ("completed" if done else "slice_limit"),
        "cursor": cur_cursor,
        "error": slice_err,
    }


def get_status(
    now_epoch: Optional[float] = None,
    *,
    foreground_busy: Optional[bool] = None,
) -> dict[str, Any]:
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    cd = float(DEFAULT_IDLE_COOLDOWN_SECONDS)
    with _LOCK:
        app_start = float(_APP_STARTED_AT)
        last_act = float(_LAST_USER_ACTIVITY_AT)
        fg_busy = _resolve_foreground_busy_unlocked(foreground_busy)
        active_mt = dict(_ACTIVE_MICRO_TASK) if _ACTIVE_MICRO_TASK is not None else None
        st = _load_state_unlocked()
        pending = [dict(x) for x in (st.get("queue") or []) if isinstance(x, dict)]
        if active_mt is None and isinstance(st.get("active_micro_task"), dict):
            active_mt = dict(st["active_micro_task"])

    startup_rem = max(0.0, cd - (now_ts - app_start))
    activity_rem = max(0.0, cd - (now_ts - last_act))
    idle_in_s = max(startup_rem, activity_rem)
    can_run = (idle_in_s <= 0.0) and (not fg_busy)

    if active_mt is not None:
        state = "idle_running"
        state_label = "Idle — Running Micro-Task"
    elif fg_busy:
        state = "yielded_to_foreground"
        state_label = "Yielded to Foreground"
    elif startup_rem > 0.0 and startup_rem >= activity_rem:
        state = "startup_cooldown"
        state_label = f"Startup Cooldown ({_format_duration_compact(startup_rem)} left)"
    elif activity_rem > 0.0:
        state = "user_active"
        state_label = f"User Active (Idle in {_format_duration_compact(activity_rem)})"
    else:
        state = "idle_ready"
        state_label = "Idle — Ready"

    return {
        "ok": True,
        "success": True,
        "state": state,
        "state_label": state_label,
        "app_started_at": round(app_start, 3),
        "last_user_activity_at": round(last_act, 3),
        "cooldown_seconds": int(DEFAULT_IDLE_COOLDOWN_SECONDS),
        "startup_remaining_s": round(startup_rem, 1),
        "activity_remaining_s": round(activity_rem, 1),
        "idle_in_s": round(idle_in_s, 1),
        "can_run_idle": bool(can_run),
        "foreground_busy": bool(fg_busy),
        "active_micro_task": active_mt,
        "pending_micro_tasks": pending,
        "manual_override_available": True,
    }


def request_manual_run_now(
    task_id: str = "",
    *,
    handler: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Triggers explicit manual override of a queued idle micro-task even during cooldown."""
    pending = get_pending_micro_tasks()
    chosen_id = str(task_id or "").strip()
    if not chosen_id and pending:
        chosen_id = str(pending[0].get("task_id") or "")
    if not pending:
        return {
            "ok": True,
            "success": True,
            "started": False,
            "task_id": chosen_id,
            "status": get_status(),
        }
    if chosen_id and not any(str(x.get("task_id") or "") == chosen_id for x in pending):
        return {
            "ok": True,
            "success": True,
            "started": False,
            "task_id": chosen_id,
            "status": get_status(),
        }

    def _bg_run() -> None:
        try:
            run_next_micro_chunk(handler=handler, task_id=chosen_id, manual_override=True)
        except Exception:
            pass

    if handler is not None:
        # Synchronous when tests provide an explicit handler so outcome is immediately observable
        _bg_run()
    else:
        t = threading.Thread(target=_bg_run, name=f"idle-manual-{chosen_id or 'next'}", daemon=True)
        t.start()

    return {
        "ok": True,
        "success": True,
        "started": True,
        "task_id": chosen_id,
        "status": get_status(),
    }


def reset_idle_governor_for_tests(
    *,
    app_started_at: Optional[float] = None,
    last_user_activity_at: Optional[float] = None,
) -> None:
    global _APP_STARTED_AT, _LAST_USER_ACTIVITY_AT, _LAST_ACTIVITY_SOURCE, _LAST_ACTIVITY_ROUTE
    global _FOREGROUND_BUSY_OVERRIDE, _ACTIVE_MICRO_TASK, _ACTIVE_MICRO_MANUAL_OVERRIDE, _TASK_SEQ
    now_ts = time.time()
    with _LOCK:
        _APP_STARTED_AT = float(app_started_at) if app_started_at is not None else now_ts
        _LAST_USER_ACTIVITY_AT = float(last_user_activity_at) if last_user_activity_at is not None else _APP_STARTED_AT
        _LAST_ACTIVITY_SOURCE = "startup"
        _LAST_ACTIVITY_ROUTE = "startup"
        _FOREGROUND_JOBS.clear()
        _FOREGROUND_BUSY_OVERRIDE = None
        _ACTIVE_MICRO_TASK = None
        _ACTIVE_MICRO_MANUAL_OVERRIDE = False
        _YIELD_EVENT.clear()
        _TASK_SEQ = 0
        for p in (_state_file_path(), _cursor_file_path()):
            try:
                if p.is_file():
                    p.unlink()
            except Exception:
                pass
