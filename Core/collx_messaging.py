from __future__ import annotations

# ==============================================================================
# Core/collx_messaging.py - COLLX BUYER MESSAGING, TEMPLATES & ANTI-SPAM QUEUE
# ==============================================================================
import json
import re
import uuid
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import Core.config as _cfg

__version__ = "0.26.0-sprint5"

STATE_VERSION = 1

PLACEHOLDER_TOKENS: list[str] = [
    "{buyer_name}",
    "{card_title}",
    "{set_name}",
    "{player}",
    "{list_price}",
    "{offer_price}",
    "{bundle_discount}",
    "{tracking_number}",
]

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "sandbox_mode": True,
    "require_manual_approval": True,
    "daily_send_cap": 25,
    "min_delay_seconds": 45,
    "dedupe_window_hours": 72,
    "quiet_hours_start": "21:00",
    "quiet_hours_end": "09:00",
}

_DEFAULT_TEMPLATE_SPECS: list[dict[str, str]] = [
    {
        "id": "new_offer_followup",
        "name": "New Offer Follow-Up",
        "category": "offers",
        "description": "Friendly follow-up on an active CollX offer or counteroffer.",
        "body": (
            "Hi {buyer_name}, thanks for your interest in {card_title} ({set_name})! "
            "I saw your offer of {offer_price} against the {list_price} listing. "
            "Let me know if you'd like to lock this in or bundle other {player} cards."
        ),
    },
    {
        "id": "bundle_deal_pitch",
        "name": "Bundle Deal Pitch",
        "category": "bundles",
        "description": "Pitch a multi-card bundle discount to save on shipping.",
        "body": (
            "Hey {buyer_name}! Since you're looking at {card_title}, I can offer "
            "{bundle_discount} off if you bundle 2+ cards from {set_name} or {player} "
            "to combine shipping. Happy to put a lot together for you!"
        ),
    },
    {
        "id": "price_drop_alert",
        "name": "Price Drop Alert",
        "category": "pricing",
        "description": "Notify an interested buyer when a card's price is reduced.",
        "body": (
            "Hi {buyer_name}, quick heads-up that I just lowered {card_title} ({set_name}) "
            "to {offer_price} (down from {list_price}). Wanted to give you first dibs before it moves!"
        ),
    },
    {
        "id": "liked_card_outreach",
        "name": "Liked Card Outreach",
        "category": "outreach",
        "description": "Low-pressure check-in for a buyer who liked or saved a listing.",
        "body": (
            "Hey {buyer_name}, thanks for liking {card_title}! "
            "It's currently listed at {list_price} and ships fast in a penny sleeve & top loader. "
            "Feel free to send an offer if you're building {set_name} or collecting {player}."
        ),
    },
    {
        "id": "post_sale_thank_you",
        "name": "Post-Sale Thank You",
        "category": "post_sale",
        "description": "Order confirmation and tracking follow-up after a CollX sale.",
        "body": (
            "Thank you for your order, {buyer_name}! Your {card_title} ({set_name}) is packed "
            "securely and on the way. Tracking: {tracking_number}. Appreciate your business!"
        ),
    },
]

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ACTIVE_OUTBOX_STATUSES = {"pending_approval", "approved", "sent", "simulated_sent"}


class CooldownBlockedError(ValueError):
    """Raised when buyer outreach is blocked by the dedupe cooldown window."""

    def __init__(self, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = dict(details or {})


# ==============================================================================
# INTERNAL HELPERS & PERSISTENCE
# ==============================================================================

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(ts: Optional[str]) -> datetime:
    if not ts:
        return datetime.now(timezone.utc)
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "<na>", "null"):
        return ""
    return s


def _normalize_handle(handle: str) -> str:
    return _clean_str(handle).lstrip("@").lower()


def _default_state_path() -> Path:
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    init_data = (Path(init_base) / "Data") if init_base is not None else None
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    if cfg_data is not None and init_data is not None and Path(cfg_data) != init_data:
        return Path(cfg_data) / "collx_messaging.json"
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data" / "collx_messaging.json")


def _resolve_state_path(path: Optional[Path | str] = None) -> Path:
    return Path(path) if path is not None else _default_state_path()


def _read_json_dict(target_path: Path) -> dict[str, Any]:
    if not target_path.exists():
        return {}
    try:
        raw = target_path.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_dict(target_path: Path, data: dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    _cfg.atomic_write_text(target_path, json.dumps(data, indent=2, ensure_ascii=False))


def _build_default_templates(now_str: Optional[str] = None) -> list[dict[str, Any]]:
    ts = now_str or _now_iso()
    return [
        {
            "id": spec["id"],
            "name": spec["name"],
            "category": spec["category"],
            "body": spec["body"],
            "description": spec["description"],
            "is_default": True,
            "updated_at": ts,
        }
        for spec in _DEFAULT_TEMPLATE_SPECS
    ]


def _normalize_settings(raw_settings: Any) -> dict[str, Any]:
    merged = dict(DEFAULT_SETTINGS)
    if isinstance(raw_settings, Mapping):
        for key in DEFAULT_SETTINGS:
            if key in raw_settings and raw_settings[key] is not None:
                merged[key] = raw_settings[key]
    merged["enabled"] = bool(merged["enabled"])
    merged["sandbox_mode"] = bool(merged["sandbox_mode"])
    merged["require_manual_approval"] = bool(merged["require_manual_approval"])
    try:
        merged["daily_send_cap"] = max(1, int(merged["daily_send_cap"]))
    except (TypeError, ValueError):
        merged["daily_send_cap"] = DEFAULT_SETTINGS["daily_send_cap"]
    try:
        merged["min_delay_seconds"] = max(0, int(merged["min_delay_seconds"]))
    except (TypeError, ValueError):
        merged["min_delay_seconds"] = DEFAULT_SETTINGS["min_delay_seconds"]
    try:
        merged["dedupe_window_hours"] = max(0.0, float(merged["dedupe_window_hours"]))
        if merged["dedupe_window_hours"].is_integer():
            merged["dedupe_window_hours"] = int(merged["dedupe_window_hours"])
    except (TypeError, ValueError):
        merged["dedupe_window_hours"] = DEFAULT_SETTINGS["dedupe_window_hours"]

    start = _clean_str(merged.get("quiet_hours_start"))
    end = _clean_str(merged.get("quiet_hours_end"))
    merged["quiet_hours_start"] = start if _HHMM_RE.match(start) else DEFAULT_SETTINGS["quiet_hours_start"]
    merged["quiet_hours_end"] = end if _HHMM_RE.match(end) else DEFAULT_SETTINGS["quiet_hours_end"]
    return merged


def _normalize_store(raw: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Normalizes raw JSON dict into canonical store; returns (store, needs_seed_write)."""
    needs_write = not raw
    now_str = _now_iso()

    settings = _normalize_settings(raw.get("settings"))

    raw_templates = raw.get("templates")
    if isinstance(raw_templates, list):
        templates = [dict(t) for t in raw_templates if isinstance(t, Mapping) and _clean_str(t.get("id"))]
    else:
        templates = _build_default_templates(now_str)
        needs_write = True

    raw_outbox = raw.get("outbox")
    outbox = [dict(m) for m in raw_outbox if isinstance(m, Mapping)] if isinstance(raw_outbox, list) else []

    raw_log = raw.get("activity_log")
    activity_log = [dict(a) for a in raw_log if isinstance(a, Mapping)] if isinstance(raw_log, list) else []

    store: dict[str, Any] = {
        "version": int(raw.get("version", STATE_VERSION) or STATE_VERSION),
        "settings": settings,
        "templates": templates,
        "outbox": outbox,
        "activity_log": activity_log[-250:],
    }
    return store, needs_write


def _append_activity(
    store: dict[str, Any],
    action: str,
    *,
    msg_id: str = "",
    buyer_handle: str = "",
    status: str = "",
    detail: str = "",
    timestamp: Optional[str] = None,
) -> None:
    log = store.setdefault("activity_log", [])
    log.append(
        {
            "timestamp": timestamp or _now_iso(),
            "action": action,
            "msg_id": msg_id,
            "buyer_handle": buyer_handle,
            "status": status,
            "detail": detail,
        }
    )
    if len(log) > 250:
        del log[:-250]


def _compute_summary(store: Mapping[str, Any], now_dt: Optional[datetime] = None) -> dict[str, int]:
    outbox = store.get("outbox") or []
    settings = store.get("settings") or DEFAULT_SETTINGS
    ref_dt = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today_str = ref_dt.date().isoformat()

    counts = {
        "pending_approval": 0,
        "approved": 0,
        "sent": 0,
        "simulated_sent": 0,
        "rejected": 0,
    }
    sent_today = 0
    for msg in outbox:
        st = _clean_str(msg.get("status"))
        if st in counts:
            counts[st] += 1
        if st in ("sent", "simulated_sent"):
            sent_at = _clean_str(msg.get("sent_at"))
            if sent_at[:10] == today_str:
                sent_today += 1

    daily_cap = int(settings.get("daily_send_cap", DEFAULT_SETTINGS["daily_send_cap"]))
    return {
        "total_outbox": len(outbox),
        "pending_approval_count": counts["pending_approval"],
        "approved_count": counts["approved"],
        "sent_count": counts["sent"],
        "simulated_sent_count": counts["simulated_sent"],
        "rejected_count": counts["rejected"],
        "sent_today_count": sent_today,
        "daily_remaining": max(0, daily_cap - sent_today),
        "template_count": len(store.get("templates") or []),
    }


def _load_or_seed_locked(target: Path) -> dict[str, Any]:
    raw = _read_json_dict(target)
    store, needs_write = _normalize_store(raw)
    if needs_write:
        _write_json_dict(target, store)
    return store


# ==============================================================================
# TEMPLATE RENDERING & CRUD
# ==============================================================================

def render_collx_template(
    template_body: str,
    context: Mapping[str, Any] | None = None,
) -> str:
    """
    Safely renders `{placeholder}` tokens in `template_body` using `context`.
    Missing/unknown tokens fall back to an empty string and literal/malformed
    braces never raise `KeyError` or `ValueError`.
    """
    if not template_body:
        return ""
    ctx: dict[str, str] = {}
    if context:
        for k, v in context.items():
            key = _clean_str(k)
            if key:
                ctx[key] = "" if v is None else str(v)

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        return ctx.get(token, "")

    return _PLACEHOLDER_RE.sub(_replace, str(template_body))


def save_template(
    template_data: Mapping[str, Any],
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Creates or updates a message template in `collx_messaging.json`."""
    if not isinstance(template_data, Mapping):
        raise ValueError("template_data must be a mapping")

    name = _clean_str(template_data.get("name"))
    body = str(template_data.get("body") or "").strip()
    if not name:
        raise ValueError("Template name is required")
    if not body:
        raise ValueError("Template body is required")

    raw_id = _clean_str(template_data.get("id"))
    if not raw_id:
        raw_id = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")
    if not raw_id:
        raise ValueError("Template id is required")

    now_str = _now_iso()
    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        templates: list[dict[str, Any]] = store["templates"]
        existing_idx = next((i for i, t in enumerate(templates) if t.get("id") == raw_id), None)

        is_default = bool(template_data.get("is_default", False))
        if existing_idx is not None and "is_default" not in template_data:
            is_default = bool(templates[existing_idx].get("is_default", False))

        entry: dict[str, Any] = {
            "id": raw_id,
            "name": name,
            "category": _clean_str(template_data.get("category")) or "custom",
            "body": body,
            "description": _clean_str(template_data.get("description")),
            "is_default": is_default,
            "updated_at": now_str,
        }
        if existing_idx is not None:
            templates[existing_idx] = entry
        else:
            templates.append(entry)

        _append_activity(store, "save_template", detail=f"Saved template {raw_id}", timestamp=now_str)
        _write_json_dict(target, store)
    return dict(entry)


def delete_template(
    template_id: str,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Deletes a template by `template_id` from `collx_messaging.json`."""
    tid = _clean_str(template_id)
    if not tid:
        raise ValueError("template_id is required")

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        before = len(store["templates"])
        store["templates"] = [t for t in store["templates"] if t.get("id") != tid]
        deleted = len(store["templates"]) < before
        if deleted:
            _append_activity(store, "delete_template", detail=f"Deleted template {tid}")
            _write_json_dict(target, store)
    return {
        "deleted": deleted,
        "template_id": tid,
        "template_count": len(store["templates"]),
    }


def reset_default_templates(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Restores all 5 built-in default templates while preserving custom templates."""
    now_str = _now_iso()
    defaults = _build_default_templates(now_str)
    default_ids = {t["id"] for t in defaults}

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        custom_templates = [t for t in store["templates"] if t.get("id") not in default_ids]
        store["templates"] = defaults + custom_templates
        _append_activity(store, "reset_default_templates", detail="Reset default templates", timestamp=now_str)
        _write_json_dict(target, store)
    return {
        "templates": [dict(t) for t in store["templates"]],
        "reset_count": len(defaults),
        "template_count": len(store["templates"]),
    }


# ==============================================================================
# SETTINGS & QUIET HOURS GUARDRAILS
# ==============================================================================

def _parse_hhmm(hhmm: str) -> time:
    m = _HHMM_RE.match(_clean_str(hhmm))
    if not m:
        raise ValueError(f"Invalid HH:MM time string: {hhmm!r}")
    return time(hour=int(m.group(1)), minute=int(m.group(2)))


def is_within_quiet_hours(
    now_dt: datetime | time | str | None,
    quiet_start: str,
    quiet_end: str,
) -> bool:
    """
    Returns True if `now_dt` falls inside `[quiet_start, quiet_end)`.
    Handles both overnight windows (e.g. `21:00` -> `09:00`) and same-day
    windows (e.g. `12:00` -> `14:00`).
    """
    start_t = _parse_hhmm(quiet_start)
    end_t = _parse_hhmm(quiet_end)

    if now_dt is None:
        current_t = datetime.now(timezone.utc).time()
    elif isinstance(now_dt, datetime):
        current_t = now_dt.time()
    elif isinstance(now_dt, time):
        current_t = now_dt
    elif isinstance(now_dt, str):
        if _HHMM_RE.match(now_dt.strip()):
            current_t = _parse_hhmm(now_dt)
        else:
            current_t = _parse_iso(now_dt).time()
    else:
        raise ValueError(f"Unsupported now_dt type: {type(now_dt).__name__}")

    now_m = current_t.hour * 60 + current_t.minute
    start_m = start_t.hour * 60 + start_t.minute
    end_m = end_t.hour * 60 + end_t.minute

    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def update_collx_settings(
    patch: Mapping[str, Any],
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Validates and applies a partial update to CollX messaging settings."""
    if not isinstance(patch, Mapping):
        raise ValueError("patch must be a mapping")

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        current = dict(store["settings"])

        for key in ("enabled", "sandbox_mode", "require_manual_approval"):
            if key in patch and patch[key] is not None:
                current[key] = bool(patch[key])

        if "daily_send_cap" in patch and patch["daily_send_cap"] is not None:
            try:
                cap = int(patch["daily_send_cap"])
            except (TypeError, ValueError) as exc:
                raise ValueError("daily_send_cap must be an integer >= 1") from exc
            if cap < 1:
                raise ValueError("daily_send_cap must be >= 1")
            current["daily_send_cap"] = cap

        if "min_delay_seconds" in patch and patch["min_delay_seconds"] is not None:
            try:
                delay = int(patch["min_delay_seconds"])
            except (TypeError, ValueError) as exc:
                raise ValueError("min_delay_seconds must be an integer >= 0") from exc
            if delay < 0:
                raise ValueError("min_delay_seconds must be >= 0")
            current["min_delay_seconds"] = delay

        if "dedupe_window_hours" in patch and patch["dedupe_window_hours"] is not None:
            try:
                dedupe = float(patch["dedupe_window_hours"])
            except (TypeError, ValueError) as exc:
                raise ValueError("dedupe_window_hours must be a number >= 0") from exc
            if dedupe < 0:
                raise ValueError("dedupe_window_hours must be >= 0")
            current["dedupe_window_hours"] = int(dedupe) if dedupe.is_integer() else dedupe

        if "quiet_hours_start" in patch and patch["quiet_hours_start"] is not None:
            start_str = _clean_str(patch["quiet_hours_start"])
            _parse_hhmm(start_str)
            current["quiet_hours_start"] = start_str

        if "quiet_hours_end" in patch and patch["quiet_hours_end"] is not None:
            end_str = _clean_str(patch["quiet_hours_end"])
            _parse_hhmm(end_str)
            current["quiet_hours_end"] = end_str

        store["settings"] = _normalize_settings(current)
        _append_activity(store, "update_settings", detail="Updated messaging guardrails")
        _write_json_dict(target, store)
    return dict(store["settings"])


# ==============================================================================
# STATE LOAD & APPROVAL OUTBOX WORKFLOW
# ==============================================================================

def load_collx_messaging_state(
    path: Optional[Path | str] = None,
    *,
    now_iso: Optional[str] = None,
) -> dict[str, Any]:
    """
    Loads `collx_messaging.json` (seeding defaults on first access) and returns
    the full state plus computed `summary` counts.
    """
    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
    ref_dt = _parse_iso(now_iso) if now_iso else None
    result = dict(store)
    result["summary"] = _compute_summary(store, now_dt=ref_dt)
    return result


def enqueue_collx_message(
    buyer_handle: str,
    template_id: str = "",
    context: Mapping[str, Any] | None = None,
    sku: str = "",
    custom_body: str | None = None,
    force: bool = False,
    now_iso: str | None = None,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Renders and queues a CollX buyer message into the approval outbox.
    Enforces buyer cooldown (`dedupe_window_hours`) unless `force=True`.
    """
    cleaned_handle = _clean_str(buyer_handle)
    norm_handle = _normalize_handle(cleaned_handle)
    if not norm_handle:
        raise ValueError("buyer_handle must be a non-empty string")

    now_dt = _parse_iso(now_iso)
    now_str = now_dt.isoformat(timespec="seconds")
    tid = _clean_str(template_id)
    custom = str(custom_body).strip() if custom_body is not None else ""
    if not tid and not custom:
        raise ValueError("Either template_id or custom_body is required")

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        settings = store["settings"]
        dedupe_hours = float(settings.get("dedupe_window_hours", 72))

        was_in_cooldown = False
        if dedupe_hours > 0:
            for existing in reversed(store["outbox"]):
                if _clean_str(existing.get("status")) not in _ACTIVE_OUTBOX_STATUSES:
                    continue
                if _normalize_handle(existing.get("buyer_handle", "")) != norm_handle:
                    continue
                ref_ts = _clean_str(existing.get("sent_at")) or _clean_str(existing.get("created_at"))
                if not ref_ts:
                    continue
                elapsed_hours = (now_dt - _parse_iso(ref_ts)).total_seconds() / 3600.0
                if 0 <= elapsed_hours < dedupe_hours:
                    was_in_cooldown = True
                    if not force:
                        remaining = round(dedupe_hours - elapsed_hours, 2)
                        raise CooldownBlockedError(
                            f"Buyer @{norm_handle} is in {dedupe_hours:g}h cooldown ({remaining}h remaining).",
                            details={
                                "buyer_handle": cleaned_handle,
                                "normalized_handle": norm_handle,
                                "dedupe_window_hours": dedupe_hours,
                                "last_message_id": existing.get("id", ""),
                                "last_timestamp": ref_ts,
                                "hours_elapsed": round(elapsed_hours, 2),
                                "hours_remaining": remaining,
                            },
                        )
                    break

        template_name = "Custom Message"
        raw_body = custom
        if not raw_body:
            tpl = next((t for t in store["templates"] if t.get("id") == tid), None)
            if tpl is None:
                raise ValueError(f"Unknown template_id: {tid}")
            template_name = _clean_str(tpl.get("name")) or tid
            raw_body = str(tpl.get("body") or "")

        ctx_dict = dict(context or {})
        if "buyer_name" not in ctx_dict or not _clean_str(ctx_dict.get("buyer_name")):
            ctx_dict.setdefault("buyer_name", cleaned_handle.lstrip("@"))
        rendered_body = render_collx_template(raw_body, ctx_dict)

        status = "pending_approval" if settings.get("require_manual_approval", True) else "approved"
        msg_id = f"collx_{uuid.uuid4().hex[:12]}"
        entry: dict[str, Any] = {
            "id": msg_id,
            "buyer_handle": cleaned_handle,
            "template_id": tid,
            "template_name": template_name,
            "sku": _clean_str(sku),
            "context": ctx_dict,
            "rendered_body": rendered_body,
            "status": status,
            "created_at": now_str,
            "updated_at": now_str,
            "sent_at": "",
            "note": "",
            "cooldown_override": bool(force and was_in_cooldown),
        }
        store["outbox"].append(entry)
        _append_activity(
            store,
            "enqueue",
            msg_id=msg_id,
            buyer_handle=cleaned_handle,
            status=status,
            detail=f"Queued via {template_name}",
            timestamp=now_str,
        )
        _write_json_dict(target, store)
    return dict(entry)


def approve_collx_messages(
    msg_ids: list[str],
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Approves pending outbox messages for dispatch/export."""
    id_set = {_clean_str(mid) for mid in (msg_ids or []) if _clean_str(mid)}
    now_str = _now_iso()
    approved_ids: list[str] = []
    skipped_ids: list[str] = []

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        for msg in store["outbox"]:
            mid = _clean_str(msg.get("id"))
            if mid not in id_set:
                continue
            if msg.get("status") in ("pending_approval", "rejected"):
                msg["status"] = "approved"
                msg["updated_at"] = now_str
                approved_ids.append(mid)
                _append_activity(
                    store,
                    "approve",
                    msg_id=mid,
                    buyer_handle=_clean_str(msg.get("buyer_handle")),
                    status="approved",
                    timestamp=now_str,
                )
            else:
                skipped_ids.append(mid)
        if approved_ids:
            _write_json_dict(target, store)
    return {
        "approved_ids": approved_ids,
        "approved_count": len(approved_ids),
        "skipped_ids": skipped_ids,
    }


def reject_collx_messages(
    msg_ids: list[str],
    note: str = "",
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Rejects queued outbox messages (excludes them from dispatch and cooldown)."""
    id_set = {_clean_str(mid) for mid in (msg_ids or []) if _clean_str(mid)}
    now_str = _now_iso()
    clean_note = _clean_str(note)
    rejected_ids: list[str] = []
    skipped_ids: list[str] = []

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        for msg in store["outbox"]:
            mid = _clean_str(msg.get("id"))
            if mid not in id_set:
                continue
            if msg.get("status") not in ("sent", "simulated_sent"):
                msg["status"] = "rejected"
                msg["updated_at"] = now_str
                if clean_note:
                    msg["note"] = clean_note
                rejected_ids.append(mid)
                _append_activity(
                    store,
                    "reject",
                    msg_id=mid,
                    buyer_handle=_clean_str(msg.get("buyer_handle")),
                    status="rejected",
                    detail=clean_note,
                    timestamp=now_str,
                )
            else:
                skipped_ids.append(mid)
        if rejected_ids:
            _write_json_dict(target, store)
    return {
        "rejected_ids": rejected_ids,
        "rejected_count": len(rejected_ids),
        "skipped_ids": skipped_ids,
    }


def mark_collx_message_sent(
    msg_id: str,
    note: str = "",
    now_iso: str | None = None,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Marks a message as manually sent (e.g. after copy-pasting in CollX)."""
    mid = _clean_str(msg_id)
    if not mid:
        raise ValueError("msg_id is required")
    now_str = _parse_iso(now_iso).isoformat(timespec="seconds")
    clean_note = _clean_str(note)

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        found = next((m for m in store["outbox"] if m.get("id") == mid), None)
        if found is None:
            raise ValueError(f"Unknown msg_id: {mid}")
        found["status"] = "sent"
        found["sent_at"] = now_str
        found["updated_at"] = now_str
        if clean_note:
            found["note"] = clean_note
        _append_activity(
            store,
            "mark_sent",
            msg_id=mid,
            buyer_handle=_clean_str(found.get("buyer_handle")),
            status="sent",
            detail=clean_note,
            timestamp=now_str,
        )
        _write_json_dict(target, store)
    return dict(found)


def delete_collx_messages(
    msg_ids: list[str],
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Deletes messages by ID from the outbox."""
    id_set = {_clean_str(mid) for mid in (msg_ids or []) if _clean_str(mid)}
    deleted_ids: list[str] = []

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        kept: list[dict[str, Any]] = []
        for msg in store["outbox"]:
            mid = _clean_str(msg.get("id"))
            if mid in id_set:
                deleted_ids.append(mid)
            else:
                kept.append(msg)
        if deleted_ids:
            store["outbox"] = kept
            _append_activity(
                store,
                "delete_messages",
                detail=f"Deleted {len(deleted_ids)} message(s)",
            )
            _write_json_dict(target, store)
    return {
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
    }


def simulate_collx_dispatch(
    now_iso: str | None = None,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Dry-run dispatch of `approved` messages enforcing quiet hours and `daily_send_cap`.
    Marks dispatched items as `simulated_sent` without making any network calls.
    """
    now_dt = _parse_iso(now_iso)
    now_str = now_dt.isoformat(timespec="seconds")
    today_str = now_dt.date().isoformat()

    target = _resolve_state_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _load_or_seed_locked(target)
        settings = store["settings"]
        daily_cap = int(settings.get("daily_send_cap", DEFAULT_SETTINGS["daily_send_cap"]))
        min_delay = int(settings.get("min_delay_seconds", DEFAULT_SETTINGS["min_delay_seconds"]))
        in_quiet = is_within_quiet_hours(
            now_dt,
            settings.get("quiet_hours_start", DEFAULT_SETTINGS["quiet_hours_start"]),
            settings.get("quiet_hours_end", DEFAULT_SETTINGS["quiet_hours_end"]),
        )

        sent_today = sum(
            1
            for m in store["outbox"]
            if m.get("status") in ("sent", "simulated_sent")
            and _clean_str(m.get("sent_at"))[:10] == today_str
        )
        approved_msgs = [m for m in store["outbox"] if m.get("status") == "approved"]
        unapproved_count = sum(1 for m in store["outbox"] if m.get("status") == "pending_approval")

        dispatched: list[dict[str, Any]] = []
        skipped_cap = 0
        skipped_quiet_hours = 0

        if in_quiet:
            skipped_quiet_hours = len(approved_msgs)
            if approved_msgs:
                _append_activity(
                    store,
                    "simulate_dispatch_blocked_quiet_hours",
                    detail=f"Blocked {skipped_quiet_hours} message(s) during quiet hours",
                    timestamp=now_str,
                )
                _write_json_dict(target, store)
        else:
            remaining_cap = max(0, daily_cap - sent_today)
            to_send = approved_msgs[:remaining_cap]
            skipped_cap = max(0, len(approved_msgs) - len(to_send))

            for msg in to_send:
                msg["status"] = "simulated_sent"
                msg["sent_at"] = now_str
                msg["updated_at"] = now_str
                dispatched.append(dict(msg))
                _append_activity(
                    store,
                    "simulate_dispatch",
                    msg_id=_clean_str(msg.get("id")),
                    buyer_handle=_clean_str(msg.get("buyer_handle")),
                    status="simulated_sent",
                    detail="Dry-run dispatch",
                    timestamp=now_str,
                )
            if dispatched or skipped_cap:
                _write_json_dict(target, store)

    return {
        "dispatched": dispatched,
        "dispatched_count": len(dispatched),
        "skipped_cap": skipped_cap,
        "skipped_quiet_hours": skipped_quiet_hours,
        "skipped_unapproved": unapproved_count,
        "in_quiet_hours": in_quiet,
        "daily_cap": daily_cap,
        "sent_today": sent_today + len(dispatched),
        "min_delay_seconds": min_delay,
    }


def export_collx_companion_batch(
    msg_ids: list[str] | None = None,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Exports `approved` outbox messages (optionally filtered by `msg_ids`)
    into a structured companion runner / manual copy-paste JSON batch.
    """
    state = load_collx_messaging_state(path=path)
    settings = state["settings"]
    id_filter = {_clean_str(mid) for mid in msg_ids if _clean_str(mid)} if msg_ids is not None else None

    exported: list[dict[str, Any]] = []
    min_delay = int(settings.get("min_delay_seconds", DEFAULT_SETTINGS["min_delay_seconds"]))
    for msg in state["outbox"]:
        if msg.get("status") != "approved":
            continue
        mid = _clean_str(msg.get("id"))
        if id_filter is not None and mid not in id_filter:
            continue
        exported.append(
            {
                "id": mid,
                "buyer_handle": _clean_str(msg.get("buyer_handle")),
                "sku": _clean_str(msg.get("sku")),
                "template_id": _clean_str(msg.get("template_id")),
                "body": str(msg.get("rendered_body") or ""),
                "min_delay_after_sec": min_delay,
            }
        )

    return {
        "schema_version": "1.0",
        "generated_at": _now_iso(),
        "platform": "collx",
        "sandbox_mode": bool(settings.get("sandbox_mode", True)),
        "guardrails": {
            "min_delay_seconds": min_delay,
            "daily_send_cap": int(settings.get("daily_send_cap", DEFAULT_SETTINGS["daily_send_cap"])),
            "dedupe_window_hours": settings.get("dedupe_window_hours", DEFAULT_SETTINGS["dedupe_window_hours"]),
            "quiet_hours_start": settings.get("quiet_hours_start", DEFAULT_SETTINGS["quiet_hours_start"]),
            "quiet_hours_end": settings.get("quiet_hours_end", DEFAULT_SETTINGS["quiet_hours_end"]),
        },
        "count": len(exported),
        "messages": exported,
    }
