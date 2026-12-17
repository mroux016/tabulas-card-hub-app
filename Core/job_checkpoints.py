from __future__ import annotations
# ==============================================================================
# Core/job_checkpoints.py - UNIVERSAL PAUSE / STOP CHECKPOINT STORE
# ==============================================================================
# Atomic checkpoint persistence under `LOGS_DIR / "checkpoints"` so any paused
# or stopped background process can be resumed with one click from the Live
# Task Monitor, skipping already-completed items cleanly.
# ==============================================================================

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

import Core.config as _cfg

__version__ = "0.25.0-beta.1"

VALID_CHECKPOINT_REASONS: frozenset[str] = frozenset({"paused", "stopped", "cloudflare_paused"})
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_checkpoint_id(checkpoint_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(checkpoint_id or "").strip()).strip("._-")
    return cleaned or f"cp_{int(time.time() * 1000)}"


def make_checkpoint_id(
    job_type: str,
    lane: str = "",
    batch_name: str = "",
    unique_suffix: Optional[str] = None,
) -> str:
    """Build a readable, filesystem-safe checkpoint identifier."""
    parts = [
        _SAFE_ID_RE.sub("_", str(job_type or "job").strip()).strip("_") or "job",
    ]
    if batch_name:
        bn = _SAFE_ID_RE.sub("_", str(batch_name).strip()).strip("_")[:36]
        if bn:
            parts.append(bn)
    elif lane:
        ln = _SAFE_ID_RE.sub("_", str(lane).strip()).strip("_")[:20]
        if ln:
            parts.append(ln)
    suffix = unique_suffix if unique_suffix is not None else datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:20]
    parts.append(str(suffix))
    return sanitize_checkpoint_id("_".join(parts))


def get_checkpoints_dir(logs_dir: Optional[Path | str] = None) -> Path:
    base = Path(logs_dir) if logs_dir is not None else Path(_cfg.LOGS_DIR)
    return base / "checkpoints"


def get_checkpoint_path(checkpoint_id: str, logs_dir: Optional[Path | str] = None) -> Path:
    cid = sanitize_checkpoint_id(checkpoint_id)
    return get_checkpoints_dir(logs_dir=logs_dir) / f"checkpoint_{cid}.json"


def _normalize_completed_keys(keys: Optional[Iterable[Any]]) -> list[str]:
    if not keys:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in keys:
        s = str(raw or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _normalize_reason(reason: str) -> str:
    r = str(reason or "").strip().lower()
    if r in VALID_CHECKPOINT_REASONS:
        return r
    if "cloudflare" in r or "cf" in r:
        return "cloudflare_paused"
    if "stop" in r or "cancel" in r or "abort" in r:
        return "stopped"
    return "paused"


def _sanitize_payload(payload: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in payload.items():
        if str(k).startswith("_"):
            continue
        try:
            json.dumps(v)
            clean[str(k)] = v
        except Exception:
            clean[str(k)] = str(v)
    return clean


def save_job_checkpoint(
    checkpoint_id: str,
    *,
    lane: str,
    job_type: str,
    label: str,
    payload: Optional[dict[str, Any]] = None,
    progress: Optional[dict[str, Any]] = None,
    completed_keys: Optional[Iterable[Any]] = None,
    batch_name: str = "",
    reason: str = "paused",
    started_epoch: Optional[float] = None,
    paused_at_epoch: Optional[float] = None,
    total_paused_seconds: float = 0.0,
    active_elapsed_seconds: Optional[float] = None,
    logs_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Atomically write `checkpoint_<checkpoint_id>.json` under `LOGS_DIR / 'checkpoints'`."""
    cid = sanitize_checkpoint_id(checkpoint_id)
    cp_dir = get_checkpoints_dir(logs_dir=logs_dir)
    cp_dir.mkdir(parents=True, exist_ok=True)
    cp_path = cp_dir / f"checkpoint_{cid}.json"

    prog_in = progress if isinstance(progress, dict) else {}
    done_i = max(0, int(prog_in.get("done", 0) or 0))
    total_i = max(0, int(prog_in.get("total", 0) or 0))
    cur_item = str(prog_in.get("current_item") or "").strip()[:240]

    now_ep = time.time()
    norm_reason = _normalize_reason(reason)
    start_ep_val = round(float(started_epoch), 3) if started_epoch is not None and float(started_epoch) > 0 else None
    tot_paused_val = round(max(0.0, float(total_paused_seconds or 0.0)), 3)
    if paused_at_epoch is not None and float(paused_at_epoch) > 0:
        paused_ep_val: Optional[float] = round(float(paused_at_epoch), 3)
    elif norm_reason in ("paused", "cloudflare_paused"):
        paused_ep_val = round(now_ep, 3)
    else:
        paused_ep_val = None
    if active_elapsed_seconds is not None:
        active_el_val = round(max(0.0, float(active_elapsed_seconds)), 1)
    elif start_ep_val is not None:
        ref_ep = paused_ep_val if paused_ep_val is not None else now_ep
        active_el_val = round(max(0.0, (ref_ep - start_ep_val) - tot_paused_val), 1)
    else:
        active_el_val = 0.0

    record: dict[str, Any] = {
        "checkpoint_id": cid,
        "lane": str(lane or "").strip(),
        "job_type": str(job_type or "task").strip(),
        "label": str(label or job_type or "Background Job").strip(),
        "payload": _sanitize_payload(payload),
        "progress": {
            "done": done_i,
            "total": total_i,
            "current_item": cur_item,
        },
        "completed_keys": _normalize_completed_keys(completed_keys),
        "batch_name": str(batch_name or "").strip(),
        "reason": norm_reason,
        "status": "resumable",
        "started_epoch": start_ep_val,
        "paused_at_epoch": paused_ep_val,
        "total_paused_seconds": tot_paused_val,
        "active_elapsed_seconds": active_el_val,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "saved_epoch": round(now_ep, 3),
    }

    _cfg.atomic_write_text(
        cp_path,
        json.dumps(record, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return record


def load_job_checkpoint(
    checkpoint_id: str,
    *,
    logs_dir: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """Load a checkpoint dict by ID, or return None if missing/corrupt."""
    cp_path = get_checkpoint_path(checkpoint_id, logs_dir=logs_dir)
    if not cp_path.exists() or not cp_path.is_file():
        return None
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return None
        data.setdefault("checkpoint_id", sanitize_checkpoint_id(checkpoint_id))
        data.setdefault("completed_keys", [])
        data.setdefault("payload", {})
        data.setdefault("progress", {"done": 0, "total": 0, "current_item": ""})
        data.setdefault("batch_name", "")
        data.setdefault("reason", "paused")
        data.setdefault("started_epoch", None)
        data.setdefault("paused_at_epoch", None)
        data.setdefault("total_paused_seconds", 0.0)
        data.setdefault("active_elapsed_seconds", 0.0)
        return data
    except Exception:
        return None


def list_resumable_checkpoints(
    *,
    logs_dir: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """Return all active resumable checkpoints (`status == 'resumable'`), newest first."""
    cp_dir = get_checkpoints_dir(logs_dir=logs_dir)
    if not cp_dir.exists() or not cp_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in cp_dir.glob("checkpoint_*.json"):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            status_norm = str(data.get("status") or "resumable").strip().lower()
            if status_norm != "resumable":
                continue
            if not data.get("checkpoint_id"):
                stem = p.stem
                data["checkpoint_id"] = stem[len("checkpoint_"):] if stem.startswith("checkpoint_") else stem
            data.setdefault("completed_keys", [])
            data.setdefault("payload", {})
            data.setdefault("progress", {"done": 0, "total": 0, "current_item": ""})
            data.setdefault("batch_name", "")
            data.setdefault("reason", "paused")
            data.setdefault("started_epoch", None)
            data.setdefault("paused_at_epoch", None)
            data.setdefault("total_paused_seconds", 0.0)
            data.setdefault("active_elapsed_seconds", 0.0)
            data.setdefault("saved_at", "")
            data.setdefault("saved_epoch", p.stat().st_mtime)
            out.append(data)
        except Exception:
            continue
    out.sort(key=lambda r: (float(r.get("saved_epoch") or 0.0), str(r.get("saved_at") or "")), reverse=True)
    return out


def mark_checkpoint_resumed(
    checkpoint_id: str,
    *,
    logs_dir: Optional[Path | str] = None,
) -> bool:
    """
    Atomically mark a checkpoint as `"resumed"` with `"resumed_at"` timestamp so it is
    immediately excluded from `list_resumable_checkpoints()` while keeping `completed_keys`
    and `payload` on disk for the resumed worker until `mark_checkpoint_completed()` runs.
    """
    if not str(checkpoint_id or "").strip():
        return False
    cp_path = get_checkpoint_path(checkpoint_id, logs_dir=logs_dir)
    if not cp_path.exists() or not cp_path.is_file():
        return False
    existing = load_job_checkpoint(checkpoint_id, logs_dir=logs_dir)
    if existing is None:
        return False
    existing["status"] = "resumed"
    existing["resumed_at"] = datetime.now().isoformat(timespec="seconds")
    existing["resumed_epoch"] = round(time.time(), 3)
    _cfg.atomic_write_text(cp_path, json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    return True


def mark_checkpoint_completed(
    checkpoint_id: str,
    *,
    delete_file: bool = True,
    logs_dir: Optional[Path | str] = None,
) -> bool:
    """
    Mark a checkpoint completed and remove it from active resumable checkpoints
    (deletes the file by default so completed jobs clear cleanly).
    """
    if not str(checkpoint_id or "").strip():
        return False
    cp_path = get_checkpoint_path(checkpoint_id, logs_dir=logs_dir)
    if not cp_path.exists():
        return False
    if delete_file:
        try:
            cp_path.unlink(missing_ok=True)
            return True
        except Exception:
            return False
    existing = load_job_checkpoint(checkpoint_id, logs_dir=logs_dir) or {"checkpoint_id": sanitize_checkpoint_id(checkpoint_id)}
    existing["status"] = "completed"
    existing["completed_at"] = datetime.now().isoformat(timespec="seconds")
    _cfg.atomic_write_text(cp_path, json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    return True


def delete_job_checkpoint(
    checkpoint_id: str,
    *,
    logs_dir: Optional[Path | str] = None,
) -> bool:
    """Delete a checkpoint file from disk. Returns True if removed."""
    if not str(checkpoint_id or "").strip():
        return False
    cp_path = get_checkpoint_path(checkpoint_id, logs_dir=logs_dir)
    if not cp_path.exists():
        return False
    try:
        cp_path.unlink(missing_ok=True)
        return True
    except Exception:
        return False


# ==============================================================================
# v0.29.0-beta.9 (contract C4) — ATOMIC HELPERS + UNIFIED LIVE JOB SCHEMA
# ==============================================================================
import threading as _threading
from datetime import datetime as _dt


def atomic_write_text(path: Path | str, text: str, encoding: str = "utf-8") -> Path:
    """Atomic text write (unique `.tmp` sibling + `os.replace`, Windows retry/backoff)."""
    target = Path(path)
    _cfg.atomic_write_text(target, str(text), encoding=encoding)
    return target


def atomic_write_json(path: Path | str, data: Any, *, indent: int = 2) -> Path:
    """Atomic JSON write so pollers never observe a torn/0-byte state file."""
    from Core.config import assert_sandbox_write_allowed

    safe_p = assert_sandbox_write_allowed(path)
    return atomic_write_text(safe_p, json.dumps(data, indent=indent, ensure_ascii=False, default=str))


_STATUS_MAP = {
    "STARTING": "running",
    "RUNNING": "running",
    "PAUSED": "paused",
    "QUEUED": "queued",
    "COMPLETED": "completed",
    "FAILED": "failed",
    "INTERRUPTED": "failed",
    "STOPPED": "failed",
}
LIVE_JOB_STATUSES = ("running", "paused", "queued", "completed", "failed")


def _epoch_to_iso(ep: Any) -> Optional[str]:
    try:
        f = float(ep or 0.0)
        if f <= 0:
            return None
        return _dt.fromtimestamp(f).isoformat(timespec="seconds")
    except Exception:
        return None


def make_live_job_id(lane: str, task_type: str, start_epoch: Any) -> str:
    """Stable `<lane>:<task_type>:<int start_epoch>` id (unchanged across pause/resume of the same run)."""
    try:
        ep_i = int(float(start_epoch or 0.0))
    except Exception:
        ep_i = 0
    return f"{str(lane or 'slot_1').strip()}:{str(task_type or 'task').strip()}:{ep_i}"


def parse_live_job_id(job_id: str) -> dict[str, str]:
    parts = str(job_id or "").split(":")
    if len(parts) >= 3:
        return {"lane": parts[0], "task_type": ":".join(parts[1:-1]), "suffix": parts[-1]}
    if len(parts) == 2:
        return {"lane": parts[0], "task_type": parts[1], "suffix": ""}
    return {"lane": parts[0] if parts and parts[0] else "", "task_type": "", "suffix": ""}


def _safe_int(val: Any) -> int:
    try:
        return int(float(val or 0))
    except Exception:
        return 0


def _tail_lines(recent_logs: Any, limit: int = 50) -> list[str]:
    if recent_logs is None:
        return []
    if isinstance(recent_logs, str):
        lines = [ln for ln in recent_logs.splitlines() if ln.strip()]
    else:
        lines = [str(ln) for ln in list(recent_logs) if str(ln).strip()]
    return lines[-max(0, int(limit)):]


def build_unified_job(
    state: Optional[dict[str, Any]],
    *,
    lane: str = "",
    recent_logs: Any = None,
    log_limit: int = 50,
) -> dict[str, Any]:
    """Normalizes a `job_state_<slot>.json` dict into the single C4 job object schema."""
    st = dict(state or {})
    lane_s = str(lane or st.get("lane") or "slot_1").strip()
    task_type = str(st.get("job_type") or st.get("task_type") or "task").strip() or "task"
    raw_status = str(st.get("status") or "IDLE").strip().upper()
    status = _STATUS_MAP.get(raw_status, "completed" if raw_status == "IDLE" else "failed")
    try:
        total = max(0, int(st.get("total") or 0))
    except Exception:
        total = 0
    try:
        completed = max(0, int(st.get("current") if st.get("current") is not None else st.get("completed") or 0))
    except Exception:
        completed = 0
    if total and completed > total:
        completed = total
    if status == "completed" and raw_status == "COMPLETED" and total:
        completed = total
    try:
        pct_raw = st.get("percent")
        percent = float(pct_raw) if pct_raw is not None else (100.0 * completed / total if total else 0.0)
    except Exception:
        percent = 100.0 * completed / total if total else 0.0
    if total and (st.get("percent") is None):
        percent = 100.0 * completed / total
    percent = round(max(0.0, min(100.0, percent)), 1)
    stage = str(st.get("current_item") or st.get("sub_label") or st.get("stage") or "").strip()
    start_ep = st.get("start_epoch")
    job_id = str(st.get("job_id") or "").strip() or make_live_job_id(lane_s, task_type, start_ep)
    return {
        "job_id": job_id,
        "task_type": task_type,
        "title": str(st.get("title") or st.get("process_name") or task_type).strip(),
        "lane": lane_s,
        "stage": stage[:240],
        "completed": completed,
        "total": total,
        "percent": percent,
        "status": status,
        "raw_status": raw_status,
        "started_at": _epoch_to_iso(start_ep),
        "updated_at": _epoch_to_iso(st.get("updated_epoch")) or (str(st.get("updated_at") or "") or None),
        "pid": _safe_int(st.get("pid")),
        "pause_reason": str(st.get("pause_reason") or ""),
        "elapsed_seconds": st.get("active_elapsed_seconds", st.get("elapsed_seconds")),
        "eta_seconds": st.get("eta_seconds"),
        "recent_logs": _tail_lines(recent_logs, limit=log_limit),
    }


def build_queued_job(q_item: dict[str, Any], *, lane: str = "") -> dict[str, Any]:
    """Normalizes a lane queue entry (`job_queue_<lane>.json`) into a `queued` C4 job object."""
    qi = dict(q_item or {})
    lane_s = str(lane or qi.get("lane") or "slot_1").strip()
    task_type = str(qi.get("job_type") or "task").strip() or "task"
    qid = str(qi.get("queue_id") or "").strip() or "0"
    return {
        "job_id": f"{lane_s}:{task_type}:{qid}",
        "task_type": task_type,
        "title": str(qi.get("title") or task_type),
        "lane": lane_s,
        "stage": f"Queued at {qi.get('queued_at') or ''}".strip(),
        "completed": 0,
        "total": 0,
        "percent": 0.0,
        "status": "queued",
        "raw_status": "QUEUED",
        "started_at": None,
        "updated_at": None,
        "pid": 0,
        "pause_reason": "",
        "elapsed_seconds": None,
        "eta_seconds": None,
        "recent_logs": [],
    }


class JobProgressTracker:
    """
    Per-process high-water mark so `completed`/`total` never move backwards for the same
    `job_id` while it is running/paused (e.g. a resumed worker re-emitting `current=0`).
    """

    def __init__(self, max_entries: int = 256) -> None:
        self._lock = _threading.Lock()
        self._marks: dict[str, tuple[int, int]] = {}
        self._max = max(16, int(max_entries))

    def apply(self, job: dict[str, Any]) -> dict[str, Any]:
        jid = str(job.get("job_id") or "")
        if not jid:
            return job
        with self._lock:
            prev = self._marks.get(jid)
            c_new = int(job.get("completed") or 0)
            t_new = int(job.get("total") or 0)
            if prev is not None and job.get("status") in ("running", "paused", "completed"):
                c_prev, t_prev = prev
                if t_new <= 1 < t_prev:
                    t_new = t_prev
                if t_new == t_prev:
                    c_new = max(c_new, c_prev)
                job["completed"] = min(c_new, t_new) if t_new else c_new
                job["total"] = t_new
                if t_new:
                    job["percent"] = round(max(float(job.get("percent") or 0.0), 100.0 * job["completed"] / t_new), 1)
                    job["percent"] = min(100.0, job["percent"])
            self._marks[jid] = (int(job.get("completed") or 0), int(job.get("total") or 0))
            if len(self._marks) > self._max:
                for k in list(self._marks.keys())[: len(self._marks) - self._max]:
                    self._marks.pop(k, None)
        return job

    def reset(self) -> None:
        with self._lock:
            self._marks.clear()


def sort_live_jobs(jobs: list[dict[str, Any]], *, max_terminal: int = 10) -> list[dict[str, Any]]:
    """running/paused/queued first (in that order), then <= `max_terminal` most recent completed/failed."""
    order = {"running": 0, "paused": 1, "queued": 2}
    active = [j for j in jobs if j.get("status") in order]
    active.sort(key=lambda j: (order.get(j.get("status"), 9), str(j.get("lane") or "")))
    terminal = [j for j in jobs if j.get("status") not in order]
    terminal.sort(key=lambda j: str(j.get("updated_at") or ""), reverse=True)
    return active + terminal[: max(0, int(max_terminal))]


def clear_stale_paused_flags(
    state_paths: Iterable[Path | str],
    *,
    lane: str,
    pause_flag_active: bool,
    now_epoch: Optional[float] = None,
) -> list[str]:
    """
    Flips `status: PAUSED` -> `RUNNING` in the given state JSONs for `lane` when no pause flag is
    active any more (stale after Resume, e.g. a heartbeat rewrote PAUSED after the flag was removed).
    Paused time is folded into `total_paused_seconds`; `current`/`total` are left untouched.
    """
    if pause_flag_active:
        return []
    lane_s = str(lane or "").strip()
    now_ep = float(now_epoch if now_epoch is not None else time.time())
    cleared: list[str] = []
    for raw_p in state_paths:
        p = Path(raw_p)
        try:
            if not p.is_file():
                continue
            data = json.loads(p.read_text(encoding="utf-8-sig") or "{}")
            if not isinstance(data, dict) or str(data.get("status") or "").upper() != "PAUSED":
                continue
            d_lane = str(data.get("lane") or "").strip()
            if lane_s and d_lane and d_lane != lane_s:
                continue
            p_ep = data.get("paused_at_epoch")
            tot_p = max(0.0, float(data.get("total_paused_seconds") or 0.0))
            if p_ep is not None and float(p_ep or 0.0) > 0.0:
                tot_p += max(0.0, now_ep - float(p_ep))
            data["status"] = "RUNNING"
            data["paused_at_epoch"] = None
            data["pause_reason"] = ""
            data["total_paused_seconds"] = round(tot_p, 3)
            data["updated_epoch"] = now_ep
            data["updated_at"] = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
            atomic_write_json(p, data)
            cleared.append(str(p))
        except Exception:
            continue
    return cleared
