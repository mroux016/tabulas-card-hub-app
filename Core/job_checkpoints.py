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
