from __future__ import annotations

# ==============================================================================
# Core/valuation_store.py - VALUATION HISTORY, OVERRIDES & VALUES/COMPS STORE
# ==============================================================================
from contextlib import contextmanager
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, TypeVar

import Core.config as _cfg
from Core.graded_cards import (
    canonicalize_grading_company,
    clean_cert_number,
    clean_grade_string,
    format_graded_badge,
    is_card_graded,
    normalize_subgrades,
)

__version__ = "0.25.0-sprint3"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "<na>", "null"):
        return ""
    return s


def _to_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = _clean_str(val).replace("$", "").replace(",", "")
    if not s:
        return None
    try:
        num = float(s)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, 2)


def _get_field(record: Any, key: str, default: Any = "") -> Any:
    if record is None:
        return default
    if isinstance(record, Mapping):
        return record.get(key, default)
    return getattr(record, key, default)


def _get_first(record: Mapping[str, Any], keys: tuple[str, ...], default: Any = "") -> Any:
    for k in keys:
        if k in record:
            val = _clean_str(record.get(k))
            if val:
                return val
    return default


def _resolve_live_data_dir() -> Path:
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    init_data = (Path(init_base) / "Data") if init_base is not None else None
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    if cfg_data is not None and init_data is not None and Path(cfg_data) != init_data:
        return Path(cfg_data)
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data")


def _default_history_path() -> Path:
    return _resolve_live_data_dir() / "valuation_history.json"


def _default_overrides_path() -> Path:
    return _resolve_live_data_dir() / "valuation_overrides.json"


def _resolve_history_path(path: Optional[Path | str] = None) -> Path:
    return Path(path) if path is not None else _default_history_path()


def _resolve_overrides_path(path: Optional[Path | str] = None) -> Path:
    return Path(path) if path is not None else _default_overrides_path()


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


def build_values_card_key(
    set_name_or_record: str | Mapping[str, Any],
    subset: str = "",
    card_number: str = "",
    player: str = "",
    parallel: str = "",
) -> str:
    """
    Builds a canonical card-level key using `Core.config.norm` and
    `Core.config.canonical_subset_key` so copies of the same card + subset/parallel
    group together while keeping Base vs Gold Foil (or other parallels) distinct.
    """
    if isinstance(set_name_or_record, Mapping):
        rec = set_name_or_record
        set_val = _get_first(rec, ("Set", "set_name", "set"))
        sub_val = _clean_str(subset) or _get_first(rec, ("Subset", "Subset_Parallel", "subset"), "Base")
        num_val = _clean_str(card_number) or _get_first(rec, ("Card Number", "Card_Number", "card_number", "card_num"))
        player_val = _clean_str(player) or _get_first(rec, ("Player", "player"))
        par_val = _clean_str(parallel) or _get_first(rec, ("Parallel", "parallel"))
    else:
        set_val = _clean_str(set_name_or_record)
        sub_val = _clean_str(subset) or "Base"
        num_val = _clean_str(card_number)
        player_val = _clean_str(player)
        par_val = _clean_str(parallel)

    set_key = _cfg.norm(set_val)
    sub_key = _cfg.canonical_subset_key(sub_val or "Base", set_val)
    num_key = _cfg.norm(num_val.lstrip("#"))
    player_key = _cfg.norm(player_val)
    par_key = _cfg.norm(par_val)

    return f"{set_key}|{sub_key}|{num_key}|{player_key}|{par_key}"


# ==============================================================================
# HISTORICAL SNAPSHOTS API
# ==============================================================================

def _normalize_history_payload(raw: dict[str, Any]) -> dict[str, Any]:
    skus_raw = raw.get("skus") if isinstance(raw.get("skus"), dict) else {}
    skus: dict[str, list[dict[str, Any]]] = {}
    for k, entries in skus_raw.items():
        sku = _clean_str(k)
        if not sku or not isinstance(entries, list):
            continue
        cleaned_list = [dict(e) for e in entries if isinstance(e, dict)]
        cleaned_list.sort(key=lambda item: _clean_str(item.get("timestamp")))
        skus[sku] = cleaned_list

    card_keys_raw = raw.get("card_keys") if isinstance(raw.get("card_keys"), dict) else {}
    card_keys: dict[str, list[dict[str, Any]]] = {}
    for k, entries in card_keys_raw.items():
        ck = _clean_str(k)
        if not ck or not isinstance(entries, list):
            continue
        cleaned_list = [dict(e) for e in entries if isinstance(e, dict)]
        cleaned_list.sort(key=lambda item: _clean_str(item.get("timestamp")))
        card_keys[ck] = cleaned_list

    payload: dict[str, Any] = {"version": int(raw.get("version", 1) or 1), "skus": skus}
    if card_keys:
        payload["card_keys"] = card_keys
    return payload


def _parse_iso_dt_utc(ts_str: Any) -> Optional[datetime]:
    raw = _clean_str(ts_str)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _history_price_source_sig(entry: Mapping[str, Any]) -> tuple[Optional[float], Optional[float], str]:
    raw_v = _to_float_or_none(entry.get("raw_value"))
    act_v = _to_float_or_none(entry.get("active_value"))
    if act_v is None:
        act_v = raw_v
    src_s = _clean_str(entry.get("source")).lower()
    return (
        round(raw_v, 2) if raw_v is not None else None,
        round(act_v, 2) if act_v is not None else None,
        src_s,
    )


def _is_duplicate_history_within_window(
    existing: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    window_seconds: float = 60.0,
) -> bool:
    if _history_price_source_sig(existing) != _history_price_source_sig(candidate):
        return False
    dt_a = _parse_iso_dt_utc(existing.get("timestamp"))
    dt_b = _parse_iso_dt_utc(candidate.get("timestamp"))
    if dt_a is not None and dt_b is not None:
        return abs((dt_b - dt_a).total_seconds()) <= float(window_seconds)
    return _clean_str(existing.get("timestamp")) == _clean_str(candidate.get("timestamp"))


def _collect_history_entries(
    store: Mapping[str, Any],
    sku_clean: str,
    card_key_clean: str = "",
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    skus_map = store.get("skus") if isinstance(store.get("skus"), Mapping) else {}
    if sku_clean:
        for e in skus_map.get(sku_clean, []) or []:
            if isinstance(e, Mapping):
                collected.append(dict(e))

    if card_key_clean:
        card_keys_map = store.get("card_keys") if isinstance(store.get("card_keys"), Mapping) else {}
        for e in card_keys_map.get(card_key_clean, []) or []:
            if isinstance(e, Mapping):
                collected.append(dict(e))
        for sku_entries in skus_map.values():
            for e in sku_entries or []:
                if isinstance(e, Mapping) and _clean_str(e.get("card_key")) == card_key_clean:
                    collected.append(dict(e))

    collected.sort(key=lambda item: _clean_str(item.get("timestamp")))
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, Optional[float], str]] = set()
    for e in collected:
        key = (
            _clean_str(e.get("timestamp")),
            _to_float_or_none(e.get("active_value")),
            _clean_str(e.get("source")),
        )
        if key in seen:
            continue
        if any(_is_duplicate_history_within_window(prev_e, e, window_seconds=60.0) for prev_e in deduped[-5:]):
            continue
        seen.add(key)
        deduped.append(e)

    return deduped


def load_valuation_history(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads `valuation_history.json` (or custom path), returning normalized store dict."""
    target = _resolve_history_path(path)
    return _normalize_history_payload(_read_json_dict(target))


def _snapshot_dedup_key(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    ts = _clean_str(entry.get("timestamp"))
    day = ts[:10] if len(ts) >= 10 else ts
    return (
        day,
        _to_float_or_none(entry.get("raw_value")),
        _to_float_or_none(entry.get("psa_value")),
        _to_float_or_none(entry.get("bgs_value")),
        _to_float_or_none(entry.get("active_value")),
        "comp" if _clean_str(entry.get("value_kind")).lower() == "comp" else "value",
        _clean_str(entry.get("source")),
        _clean_str(entry.get("grade_label")),
        _clean_str(entry.get("note")),
    )


def record_valuation_snapshot(
    sku: str,
    snapshot: Mapping[str, Any],
    *,
    force: bool = False,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Records a timestamped valuation snapshot for `sku` in `valuation_history.json`.
    Deduplicates back-to-back identical snapshots on the same YYYY-MM-DD day unless `force=True`.
    """
    sku_clean = _clean_str(sku)
    if not sku_clean:
        raise ValueError("sku must be a non-empty string")

    raw_val = _to_float_or_none(snapshot.get("raw_value"))
    psa_val = _to_float_or_none(snapshot.get("psa_value"))
    bgs_val = _to_float_or_none(snapshot.get("bgs_value"))
    active_val = _to_float_or_none(snapshot.get("active_value"))
    if active_val is None:
        active_val = raw_val

    entry: dict[str, Any] = {
        "timestamp": _clean_str(snapshot.get("timestamp")) or _now_iso(),
        "raw_value": raw_val,
        "psa_value": psa_val,
        "bgs_value": bgs_val,
        "active_value": active_val,
        "value_kind": "comp" if _clean_str(snapshot.get("value_kind")).lower() == "comp" else "value",
        "source": _clean_str(snapshot.get("source")),
        "grade_label": _clean_str(snapshot.get("grade_label")),
        "note": _clean_str(snapshot.get("note")),
    }
    card_key = _clean_str(snapshot.get("card_key"))
    if card_key:
        entry["card_key"] = card_key

    target = _resolve_history_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_history_payload(_read_json_dict(target))
        entries = store["skus"].setdefault(sku_clean, [])
        if entries:
            for prev_entry in reversed(entries[-10:]):
                if _is_duplicate_history_within_window(prev_entry, entry, window_seconds=60.0):
                    return dict(prev_entry)
                if not force and _snapshot_dedup_key(prev_entry) == _snapshot_dedup_key(entry):
                    return dict(prev_entry)
        entries.append(entry)
        entries.sort(key=lambda item: _clean_str(item.get("timestamp")))
        _write_json_dict(target, store)
    return dict(entry)


append_valuation_history = record_valuation_snapshot


def get_valuation_history(
    sku: str,
    card_key: str = "",
    *,
    path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """
    Returns chronological oldest-to-newest valuation snapshots for `sku`.
    When `card_key` is provided, also merges card-key-level snapshots (from `card_keys`
    or matching `entry['card_key']`) deduplicated by `(timestamp, active_value, source)`.
    """
    store = load_valuation_history(path=path)
    return _collect_history_entries(store, _clean_str(sku), _clean_str(card_key))


# ==============================================================================
# MANUAL VALUES & CUSTOM COMP CARDS API
# ==============================================================================

def _normalize_overrides_payload(raw: dict[str, Any]) -> dict[str, Any]:
    manual_raw = raw.get("manual_values") if isinstance(raw.get("manual_values"), dict) else {}
    comps_raw = raw.get("custom_comps") if isinstance(raw.get("custom_comps"), dict) else {}
    return {
        "version": int(raw.get("version", 1) or 1),
        "manual_values": {
            _clean_str(k): dict(v)
            for k, v in manual_raw.items()
            if _clean_str(k) and isinstance(v, dict)
        },
        "custom_comps": {
            _clean_str(k): dict(v)
            for k, v in comps_raw.items()
            if _clean_str(k) and isinstance(v, dict)
        },
    }


def load_valuation_overrides(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads `valuation_overrides.json` (or custom path), returning normalized overrides dict."""
    target = _resolve_overrides_path(path)
    return _normalize_overrides_payload(_read_json_dict(target))


def _extract_record_base_prices(card_record: Optional[Mapping[str, Any]]) -> dict[str, Optional[float]]:
    if not isinstance(card_record, Mapping):
        return {"raw_value": None, "psa_value": None, "bgs_value": None, "grade_label": "", "card_key": ""}

    graded = is_card_graded(card_record)
    company = canonicalize_grading_company(_get_field(card_record, "Grading_Company", "")) if graded else ""
    grade = clean_grade_string(_get_field(card_record, "Graded_Grade", ""), company=company) if graded else ""

    raw_val = _to_float_or_none(card_record.get("Raw_Price") or card_record.get("raw_value"))
    psa_10 = _to_float_or_none(card_record.get("PSA_10_Price"))
    psa_9 = _to_float_or_none(card_record.get("PSA_9_Price"))
    est_psa = _to_float_or_none(card_record.get("Est_Graded_PSA") or card_record.get("psa_value"))
    if graded and company == "PSA" and grade == "9" and psa_9 is not None:
        psa_val = psa_9
    else:
        psa_val = psa_10 if psa_10 is not None else (est_psa if est_psa is not None else psa_9)

    bgs_val = _to_float_or_none(
        card_record.get("BGS_9_5_Price") or card_record.get("Est_Graded_BGS") or card_record.get("bgs_value")
    )
    grade_label = format_graded_badge(card_record) if graded else _clean_str(card_record.get("Est_Grade"))
    return {
        "raw_value": raw_val,
        "psa_value": psa_val,
        "bgs_value": bgs_val,
        "grade_label": grade_label,
        "card_key": build_values_card_key(card_record),
    }


def _collect_target_skus(primary_sku: str, propagate_skus: Optional[list[str]]) -> list[str]:
    targets: list[str] = [primary_sku]
    seen: set[str] = {primary_sku}
    for raw in propagate_skus or []:
        s = _clean_str(raw)
        if s and s not in seen:
            targets.append(s)
            seen.add(s)
    return targets


def set_manual_value(
    sku: str,
    amount: float,
    grade_context: str = "raw",
    note: str = "",
    *,
    card_record: Optional[dict[str, Any]] = None,
    overrides_path: Optional[Path | str] = None,
    history_path: Optional[Path | str] = None,
    propagate_skus: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Sets a manual valuation override for `sku` (and any `propagate_skus` atomically)
    and records valuation history snapshots.
    """
    sku_clean = _clean_str(sku)
    if not sku_clean:
        raise ValueError("sku must be a non-empty string")
    amount_val = _to_float_or_none(amount)
    if amount_val is None or amount_val < 0:
        raise ValueError("amount must be a non-negative number")

    ctx = _clean_str(grade_context).lower() or "raw"
    now_ts = _now_iso()
    target_skus = _collect_target_skus(sku_clean, propagate_skus)

    def _build_entry(target_sku: str) -> dict[str, Any]:
        return {
            "sku": target_sku,
            "amount": amount_val,
            "grade_context": ctx,
            "value_kind": "value",
            "source": "Manual Entry",
            "note": _clean_str(note),
            "updated_at": now_ts,
        }

    target = _resolve_overrides_path(overrides_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_overrides_payload(_read_json_dict(target))
        for target_sku in target_skus:
            store["manual_values"][target_sku] = _build_entry(target_sku)
        _write_json_dict(target, store)

    base = _extract_record_base_prices(card_record)
    raw_val = amount_val if ctx == "raw" else base["raw_value"]
    psa_val = amount_val if "psa" in ctx else base["psa_value"]
    bgs_val = amount_val if "bgs" in ctx else base["bgs_value"]

    for target_sku in target_skus:
        record_valuation_snapshot(
            target_sku,
            {
                "timestamp": now_ts,
                "raw_value": raw_val,
                "psa_value": psa_val,
                "bgs_value": bgs_val,
                "active_value": amount_val,
                "value_kind": "value",
                "source": "Manual Entry",
                "grade_label": base["grade_label"] or ctx.upper(),
                "note": _clean_str(note),
                "card_key": base["card_key"],
            },
            force=True,
            path=history_path,
        )

    result = _build_entry(sku_clean)
    if propagate_skus is not None:
        result["applied_skus"] = list(target_skus)
    return result


def clear_manual_value(
    sku: str,
    *,
    overrides_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Clears any manual valuation override for `sku`."""
    sku_clean = _clean_str(sku)
    if not sku_clean:
        raise ValueError("sku must be a non-empty string")
    target = _resolve_overrides_path(overrides_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_overrides_payload(_read_json_dict(target))
        removed = store["manual_values"].pop(sku_clean, None)
        _write_json_dict(target, store)
    return {"sku": sku_clean, "cleared": removed is not None, "overrides": store}


def _format_comp_card_label(comp_spec: Mapping[str, Any]) -> str:
    set_name = _clean_str(comp_spec.get("set_name"))
    subset = _clean_str(comp_spec.get("subset"))
    card_number = _clean_str(comp_spec.get("card_number"))
    player = _clean_str(comp_spec.get("player"))
    parallel = _clean_str(comp_spec.get("parallel"))
    grade = _clean_str(comp_spec.get("grade"))
    comp_sku = _clean_str(comp_spec.get("comp_sku"))

    parts: list[str] = []
    if set_name:
        parts.append(set_name)
    if subset and subset.lower() != "base":
        parts.append(subset)
    if card_number:
        parts.append(f"#{card_number.lstrip('#')}")
    if player:
        parts.append(player)
    if parallel and parallel.lower() != "base":
        parts.append(parallel)
    label = " ".join(parts).strip()
    if grade:
        label = f"{label} ({grade})".strip() if label else grade
    return label or comp_sku or "Custom Comp"


def set_custom_comp_card(
    sku: str,
    comp_spec: Mapping[str, Any],
    *,
    card_record: Optional[dict[str, Any]] = None,
    overrides_path: Optional[Path | str] = None,
    history_path: Optional[Path | str] = None,
    propagate_skus: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Binds a custom comparable card (`comp_spec`) to `sku` (and any `propagate_skus` atomically),
    computes `effective_value = round(comp_value * multiplier, 2)`, marks `value_kind="comp"`,
    `source="Comp: <Card Label>"`, and records valuation history snapshots.
    """
    sku_clean = _clean_str(sku)
    if not sku_clean:
        raise ValueError("sku must be a non-empty string")
    comp_val = _to_float_or_none(comp_spec.get("comp_value"))
    if comp_val is None or comp_val < 0:
        raise ValueError("comp_spec.comp_value must be a non-negative number")

    mult_raw = comp_spec.get("multiplier", 1.0)
    multiplier = float(1.0 if mult_raw is None or _clean_str(mult_raw) == "" else mult_raw)
    if multiplier < 0:
        raise ValueError("comp_spec.multiplier must be non-negative")

    effective_value = round(comp_val * multiplier, 2)
    label = _format_comp_card_label(comp_spec)
    source = f"Comp: {label}"
    now_ts = _now_iso()
    target_skus = _collect_target_skus(sku_clean, propagate_skus)

    def _build_entry(target_sku: str) -> dict[str, Any]:
        return {
            "sku": target_sku,
            "comp_sku": _clean_str(comp_spec.get("comp_sku")),
            "set_name": _clean_str(comp_spec.get("set_name")),
            "subset": _clean_str(comp_spec.get("subset")),
            "card_number": _clean_str(comp_spec.get("card_number")),
            "player": _clean_str(comp_spec.get("player")),
            "parallel": _clean_str(comp_spec.get("parallel")),
            "grade": _clean_str(comp_spec.get("grade")),
            "comp_value": comp_val,
            "multiplier": round(multiplier, 4),
            "effective_value": effective_value,
            "card_label": label,
            "value_kind": "comp",
            "source": source,
            "note": _clean_str(comp_spec.get("note")),
            "updated_at": now_ts,
        }

    target = _resolve_overrides_path(overrides_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_overrides_payload(_read_json_dict(target))
        for target_sku in target_skus:
            store["custom_comps"][target_sku] = _build_entry(target_sku)
        _write_json_dict(target, store)

    base = _extract_record_base_prices(card_record)
    primary_entry = _build_entry(sku_clean)
    for target_sku in target_skus:
        record_valuation_snapshot(
            target_sku,
            {
                "timestamp": now_ts,
                "raw_value": base["raw_value"],
                "psa_value": base["psa_value"],
                "bgs_value": base["bgs_value"],
                "active_value": effective_value,
                "value_kind": "comp",
                "source": source,
                "grade_label": primary_entry["grade"] or base["grade_label"],
                "note": primary_entry["note"],
                "card_key": base["card_key"],
            },
            force=True,
            path=history_path,
        )

    if propagate_skus is not None:
        primary_entry["applied_skus"] = list(target_skus)
    return primary_entry


def clear_custom_comp_card(
    sku: str,
    *,
    overrides_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Clears any custom comp card binding for `sku`."""
    sku_clean = _clean_str(sku)
    if not sku_clean:
        raise ValueError("sku must be a non-empty string")
    target = _resolve_overrides_path(overrides_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_overrides_payload(_read_json_dict(target))
        removed = store["custom_comps"].pop(sku_clean, None)
        _write_json_dict(target, store)
    return {"sku": sku_clean, "cleared": removed is not None, "overrides": store}


# ==============================================================================
# VALUES & COMPS LIST + DETAIL BUILDERS
# ==============================================================================

def _build_copy_entry(
    rec: Mapping[str, Any],
    card_key: str,
    overrides_norm: dict[str, Any],
    history_norm: dict[str, Any],
    *,
    include_history: bool = True,
) -> dict[str, Any]:
    sku = _get_first(rec, ("SKU", "sku"))
    graded = is_card_graded(rec)
    company = canonicalize_grading_company(_get_field(rec, "Grading_Company", "")) if graded else ""
    graded_grade = clean_grade_string(_get_field(rec, "Graded_Grade", ""), company=company) if graded else ""
    cert_number = clean_cert_number(_get_field(rec, "Cert_Number", "")) if graded else ""
    graded_subgrades = normalize_subgrades(_get_field(rec, "Graded_Subgrades", "")) if graded else ""

    est_grade_raw = _get_first(rec, ("Est_Grade", "est_grade"))
    est_grade = format_graded_badge(rec) if graded else est_grade_raw

    base = _extract_record_base_prices(rec)
    raw_value = base["raw_value"]
    psa_value = base["psa_value"]
    bgs_value = base["bgs_value"]

    # Base active value before overrides
    if graded:
        if company == "PSA":
            active_value = psa_value if psa_value is not None else raw_value
        elif company == "BGS":
            active_value = bgs_value if bgs_value is not None else raw_value
        else:
            active_value = (
                _to_float_or_none(rec.get("Rec_Sale_Price"))
                or psa_value
                or bgs_value
                or raw_value
            )
    else:
        active_value = raw_value if raw_value is not None else _to_float_or_none(rec.get("Rec_Sale_Price"))

    value_kind = "value"
    value_source = _get_first(rec, ("Valuation_Source", "value_source")) or "Market Valuation"

    manual_override = overrides_norm["manual_values"].get(sku) if sku else None
    custom_comp = overrides_norm["custom_comps"].get(sku) if sku else None

    use_comp = False
    use_manual = False
    if custom_comp and manual_override:
        if _clean_str(custom_comp.get("updated_at")) >= _clean_str(manual_override.get("updated_at")):
            use_comp = True
        else:
            use_manual = True
    elif custom_comp:
        use_comp = True
    elif manual_override:
        use_manual = True

    if use_comp and custom_comp:
        active_value = _to_float_or_none(custom_comp.get("effective_value"))
        value_kind = "comp"
        value_source = _clean_str(custom_comp.get("source")) or "Comp: Custom Comp"
    elif use_manual and manual_override:
        manual_amt = _to_float_or_none(manual_override.get("amount"))
        active_value = manual_amt
        value_kind = "value"
        value_source = _clean_str(manual_override.get("source")) or "Manual Entry"
        ctx = _clean_str(manual_override.get("grade_context")).lower()
        if ctx == "raw":
            raw_value = manual_amt
        elif "psa" in ctx:
            psa_value = manual_amt
        elif "bgs" in ctx:
            bgs_value = manual_amt

    front_file = _get_first(rec, ("Front_File", "front_file"))
    back_file = _get_first(rec, ("Back_File", "back_file"))
    corners_file = _get_first(rec, ("Corners_File", "corners_file"))

    if include_history:
        saved_hist = _collect_history_entries(history_norm, sku, card_key)
        if saved_hist:
            copy_history = saved_hist
        else:
            copy_history = [
                {
                    "timestamp": _get_first(rec, ("Date_Added", "date_added")) or _now_iso(),
                    "raw_value": raw_value,
                    "psa_value": psa_value,
                    "bgs_value": bgs_value,
                    "active_value": active_value,
                    "value_kind": value_kind,
                    "source": value_source,
                    "grade_label": est_grade,
                    "note": "Baseline",
                }
            ]
    else:
        copy_history = []

    return {
        "sku": sku,
        "copy_number": _get_first(rec, ("Copy_Number", "copy_number")),
        "is_graded": graded,
        "grading_company": company,
        "graded_grade": graded_grade,
        "cert_number": cert_number,
        "graded_subgrades": graded_subgrades,
        "est_grade": est_grade,
        "est_psa": _get_first(rec, ("Est_PSA", "est_psa")),
        "est_bgs": _get_first(rec, ("Est_BGS", "est_bgs")),
        "centering_lr": _get_first(rec, ("Centering_LR", "centering_lr")),
        "centering_tb": _get_first(rec, ("Centering_TB", "centering_tb")),
        "sub_centering": _get_first(rec, ("Sub_Centering", "sub_centering")),
        "sub_corners": _get_first(rec, ("Sub_Corners", "sub_corners")),
        "sub_edges": _get_first(rec, ("Sub_Edges", "sub_edges")),
        "sub_surface": _get_first(rec, ("Sub_Surface", "sub_surface")),
        "raw_value": raw_value,
        "psa_value": psa_value,
        "bgs_value": bgs_value,
        "active_value": active_value,
        "value_kind": value_kind,
        "value_source": value_source,
        "manual_override": dict(manual_override) if manual_override else None,
        "custom_comp": dict(custom_comp) if custom_comp else None,
        "has_manual_or_custom_comp": bool(manual_override or custom_comp),
        "front_file": front_file,
        "back_file": back_file,
        "corners_file": corners_file,
        "has_front_image": bool(front_file),
        "has_back_image": bool(back_file),
        "has_corners_image": bool(corners_file),
        "hold_tag": _get_first(rec, ("Hold_Tag", "hold_tag")),
        "status": _get_first(rec, ("Status", "status")),
        "notes": _get_first(rec, ("Grading_Notes", "Notes", "notes")),
        "history": copy_history,
        "_card_key": card_key,
    }


def _copy_sort_key(copy_entry: Mapping[str, Any]) -> tuple[float, int, str]:
    val = copy_entry.get("active_value")
    num = float(val) if val is not None else -1.0
    # Negative for descending sort; graded breaks ties above raw; SKU ascending
    return (-num, 0 if copy_entry.get("is_graded") else 1, _clean_str(copy_entry.get("sku")))


def _group_inventory_cards(
    inventory_records: list[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
    history: Optional[dict[str, Any]] = None,
    *,
    include_history: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    overrides_norm = _normalize_overrides_payload(overrides if overrides is not None else load_valuation_overrides())
    if include_history:
        history_norm = _normalize_history_payload(history if history is not None else load_valuation_history())
    else:
        history_norm = {"by_sku": {}, "by_card_key": {}}

    groups: dict[str, dict[str, Any]] = {}
    for rec in inventory_records or []:
        if not isinstance(rec, Mapping):
            continue
        card_key = build_values_card_key(rec)
        copy_entry = _build_copy_entry(
            rec,
            card_key,
            overrides_norm,
            history_norm,
            include_history=include_history,
        )
        if card_key not in groups:
            groups[card_key] = {
                "card_key": card_key,
                "set_name": _get_first(rec, ("Set", "set_name", "set")),
                "subset": _get_first(rec, ("Subset", "Subset_Parallel", "subset"), "Base"),
                "card_number": _get_first(rec, ("Card Number", "Card_Number", "card_number", "card_num")),
                "player": _get_first(rec, ("Player", "player")),
                "parallel": _get_first(rec, ("Parallel", "parallel")),
                "copies": [],
            }
        groups[card_key]["copies"].append(copy_entry)

    rows: list[dict[str, Any]] = []
    for card_key, grp in groups.items():
        copies_sorted = sorted(grp["copies"], key=_copy_sort_key)
        grp["copies"] = copies_sorted
        highest = copies_sorted[0]
        raw_count = sum(1 for c in copies_sorted if not c["is_graded"])
        graded_count = sum(1 for c in copies_sorted if c["is_graded"])

        active_copies = [c for c in copies_sorted if _clean_str(c.get("status")).lower() != "sold"]
        active_copy_count = len(active_copies)
        valued_active_count = sum(
            1 for c in active_copies
            if c.get("active_value") is not None and float(c["active_value"]) > 0
        )
        raw_unvalued_active_count = active_copy_count - valued_active_count
        has_unallocated_siblings = valued_active_count > 0 and raw_unvalued_active_count > 0
        unvalued_copy_count = raw_unvalued_active_count if has_unallocated_siblings else 0

        row = {
            "card_key": card_key,
            "set_name": grp["set_name"],
            "subset": grp["subset"],
            "card_number": grp["card_number"],
            "player": grp["player"],
            "parallel": grp["parallel"],
            "copy_count": len(copies_sorted),
            "active_copy_count": active_copy_count,
            "unvalued_copy_count": unvalued_copy_count,
            "has_unallocated_siblings": has_unallocated_siblings,
            "raw_copy_count": raw_count,
            "graded_copy_count": graded_count,
            "highest_sku": highest["sku"],
            "est_grade": highest["est_grade"],
            "raw_value": highest["raw_value"],
            "psa_value": highest["psa_value"],
            "bgs_value": highest["bgs_value"],
            "highest_value": highest["active_value"],
            "value_kind": highest["value_kind"],
            "value_source": highest["value_source"],
            "has_manual_or_custom_comp": any(c["has_manual_or_custom_comp"] for c in copies_sorted),
        }
        grp["summary"] = row
        rows.append(row)

    rows.sort(
        key=lambda r: (
            -(float(r["highest_value"]) if r["highest_value"] is not None else -1.0),
            r["set_name"],
            r["card_number"],
            r["player"],
            r["card_key"],
        )
    )
    return rows, groups


def build_values_comps_list(
    inventory_records: list[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
    history: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """
    Groups inventory at the card level (Set, Subset, Card #, Player, Parallel),
    counts raw vs graded copies, computes `active_copy_count`, `unvalued_copy_count`
    (non-Sold unvalued siblings when at least one active sibling is valued), and
    `has_unallocated_siblings`, applies valuation overrides, identifies the
    highest-value copy, and returns summary rows for the Values & Comps list view.
    """
    rows, _ = _group_inventory_cards(
        inventory_records,
        overrides=overrides,
        history=history,
        include_history=False,
    )
    return rows


def _normalize_comps_used(raw_comps: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_comps, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in raw_comps:
        if not isinstance(item, Mapping):
            continue
        normalized.append(
            {
                "title": _clean_str(item.get("title")),
                "price": _to_float_or_none(item.get("price")),
                "date": _clean_str(item.get("date")),
                "grade_bucket": _clean_str(item.get("grade_bucket") or item.get("bucket")),
                "url": _clean_str(item.get("url")),
                "source": _clean_str(item.get("source")),
            }
        )
    normalized.sort(key=lambda c: _clean_str(c.get("date")), reverse=True)
    return normalized


def build_values_comps_detail(
    card_key: str,
    inventory_records: list[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
    history: Optional[dict[str, Any]] = None,
    *,
    provenance: Optional[dict[str, Any]] = None,
    fallback_card_url: str = "",
    sources: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    Builds the card-level Values & Comps detail payload (`card_key`, `card_summary`,
    `copies` sorted highest-value first, `navigation` index, plus `comps_used`,
    `direct_url`, `matched_title`, `match_kind`, and enriched `source_links`).
    Accepts either a canonical `card_key` or an individual `sku`.
    """
    rows, groups = _group_inventory_cards(inventory_records, overrides=overrides, history=history)
    lookup = _clean_str(card_key)
    resolved_key = lookup if lookup in groups else ""

    if not resolved_key and lookup:
        lookup_up = lookup.upper()
        for grp_key, grp in groups.items():
            for c in grp["copies"]:
                if _clean_str(c.get("sku")).upper() == lookup_up:
                    resolved_key = grp_key
                    break
            if resolved_key:
                break

    sets = sorted({r["set_name"] for r in rows if r["set_name"]})
    ordered_keys = [r["card_key"] for r in rows]

    if not resolved_key:
        return {
            "card_key": lookup,
            "card_summary": None,
            "copies": [],
            "comps_used": [],
            "direct_url": "",
            "matched_title": "",
            "match_kind": "",
            "pinned_url": "",
            "rejected_urls": [],
            "source_links": [],
            "navigation": {
                "sets": sets,
                "cards_in_set": [],
                "parallels_for_card": [],
                "prev_card_key": None,
                "next_card_key": None,
                "card_index": -1,
                "total_cards": len(ordered_keys),
            },
        }

    grp = groups[resolved_key]
    summary = dict(grp["summary"])
    copies = [{k: v for k, v in c.items() if k != "_card_key"} for c in grp["copies"]]

    cur_set_norm = _cfg.norm(summary["set_name"])
    cur_num_norm = _cfg.norm(summary["card_number"].lstrip("#"))
    cur_player_norm = _cfg.norm(summary["player"])

    cards_in_set = [
        {
            "card_key": r["card_key"],
            "card_number": r["card_number"],
            "player": r["player"],
            "subset": r["subset"],
            "parallel": r["parallel"],
            "highest_value": r["highest_value"],
        }
        for r in rows
        if _cfg.norm(r["set_name"]) == cur_set_norm
    ]
    cards_in_set.sort(key=lambda item: (item["card_number"], item["player"], item["subset"], item["parallel"]))

    parallels_for_card = [
        {
            "card_key": r["card_key"],
            "subset": r["subset"],
            "parallel": r["parallel"],
            "highest_value": r["highest_value"],
            "copy_count": r["copy_count"],
        }
        for r in rows
        if (
            _cfg.norm(r["set_name"]) == cur_set_norm
            and _cfg.norm(r["card_number"].lstrip("#")) == cur_num_norm
            and _cfg.norm(r["player"]) == cur_player_norm
        )
    ]

    idx = ordered_keys.index(resolved_key)
    prev_key = ordered_keys[idx - 1] if idx > 0 else None
    next_key = ordered_keys[idx + 1] if idx + 1 < len(ordered_keys) else None

    prov = provenance if isinstance(provenance, Mapping) else {}
    comps_used = _normalize_comps_used(prov.get("comps_used"))
    direct_url = _clean_str(prov.get("direct_url")) or _clean_str(fallback_card_url) or ""
    matched_title = _clean_str(prov.get("matched_title")) or ""
    match_kind = _clean_str(prov.get("match_kind")) or ""
    pinned_url = _clean_str(prov.get("pinned_url")) or ""
    rejected_urls = [
        _clean_str(u) for u in (prov.get("rejected_urls") or []) if _clean_str(u)
    ]

    highest_copy = copies[0] if copies else {}
    rep_card = {
        "Set": summary.get("set_name", ""),
        "Subset": summary.get("subset", ""),
        "Card Number": summary.get("card_number", ""),
        "Player": summary.get("player", ""),
        "Parallel": summary.get("parallel", ""),
        "Raw_Price": summary.get("raw_value"),
        "PSA_10_Price": summary.get("psa_value"),
        "BGS_9_5_Price": summary.get("bgs_value"),
        "Valuation_Source": summary.get("value_source", ""),
        "Est_Grade": summary.get("est_grade", ""),
        "Is_Graded": highest_copy.get("is_graded", False),
        "Grading_Company": highest_copy.get("grading_company", ""),
        "Graded_Grade": highest_copy.get("graded_grade", ""),
    }
    from Core.comp_sources import enrich_source_links_with_quotes

    source_links = enrich_source_links_with_quotes(
        sources,
        rep_card,
        provenance=prov or None,
        fallback_card_url=fallback_card_url,
    )

    return {
        "card_key": resolved_key,
        "card_summary": summary,
        "copies": copies,
        "comps_used": comps_used,
        "direct_url": direct_url,
        "matched_title": matched_title,
        "match_kind": match_kind,
        "pinned_url": pinned_url,
        "rejected_urls": rejected_urls,
        "source_links": source_links,
        "navigation": {
            "sets": sets,
            "cards_in_set": cards_in_set,
            "parallels_for_card": parallels_for_card,
            "prev_card_key": prev_key,
            "next_card_key": next_key,
            "card_index": idx,
            "total_cards": len(ordered_keys),
        },
    }


# ==============================================================================
# ACTIVE MARKET SQLITE CACHE & DAILY API BUDGET (Cache/System/valuation_cache.sqlite3)
# ==============================================================================
DEFAULT_ACTIVE_MARKET_TTL_HOURS = 48
MIN_ACTIVE_MARKET_TTL_HOURS = 24
MAX_ACTIVE_MARKET_TTL_HOURS = 72
EBAY_BROWSE_DAILY_BUDGET = 5000


def get_valuation_cache_db_path(db_path: Optional[Path | str] = None) -> Path:
    """Resolves `Cache/System/valuation_cache.sqlite3` respecting `%TEMP%` test overrides."""
    if db_path is not None:
        return Path(db_path)
    live_base = _cfg.get_live_base_dir()
    test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    if test_vault_env and not _cfg._is_temp_override_path(live_base):
        return Path(test_vault_env) / "valuation_cache.sqlite3"
    return _cfg.resolve_sandbox_write_path(live_base / "Cache" / "System" / "valuation_cache.sqlite3")


def clamp_active_market_ttl_hours(ttl_hours: Any = None) -> int:
    """Clamps active market cache TTL into the configured 24–72h window (default 48h)."""
    raw = ttl_hours
    if raw is None or _clean_str(raw) == "":
        raw = os.environ.get("TABULAS_EBAY_CACHE_TTL_HOURS")
    if raw is None or _clean_str(raw) == "":
        return DEFAULT_ACTIVE_MARKET_TTL_HOURS
    try:
        parsed = int(round(float(raw)))
    except (TypeError, ValueError):
        return DEFAULT_ACTIVE_MARKET_TTL_HOURS
    return max(MIN_ACTIVE_MARKET_TTL_HOURS, min(MAX_ACTIVE_MARKET_TTL_HOURS, parsed))


def ensure_active_market_schema(conn: sqlite3.Connection) -> None:
    """Creates active market cache and daily quota ledger tables if missing."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ebay_active_market_cache (
            cache_key TEXT PRIMARY KEY,
            query TEXT NOT NULL,
            category_ids TEXT NOT NULL,
            ttl_hours INTEGER NOT NULL,
            fetched_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS api_daily_quota_ledger (
            provider TEXT NOT NULL,
            day_key TEXT NOT NULL,
            used_count INTEGER NOT NULL DEFAULT 0,
            daily_limit INTEGER NOT NULL DEFAULT 5000,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (provider, day_key)
        );
        """
    )


_V2_CARD_AUDIT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("schema_version", "INTEGER NOT NULL DEFAULT 2"),
    ("sold_low_usd", "REAL"),
    ("sold_median_usd", "REAL"),
    ("sold_high_usd", "REAL"),
    ("sold_stale_warning", "INTEGER NOT NULL DEFAULT 0"),
    ("active_floor_usd", "REAL"),
    ("active_median_usd", "REAL"),
    ("active_high_usd", "REAL"),
    ("tier_a_usd", "REAL"),
    ("tier_b_usd", "REAL"),
    ("tier_c_usd", "REAL"),
    ("liquidity_tier", "TEXT NOT NULL DEFAULT ''"),
    ("str_pct", "REAL"),
    ("pop_dilution_risk", "TEXT NOT NULL DEFAULT ''"),
    ("gyr_ratio", "REAL"),
    ("ival_usd", "REAL"),
    ("fallback_tier", "TEXT NOT NULL DEFAULT ''"),
    ("v2_payload_json", "TEXT NOT NULL DEFAULT '{}'"),
)


def ensure_v2_valuation_schema(conn: sqlite3.Connection) -> None:
    """
    Idempotently creates v2 Valuation Engine tables (`player_thesaurus_clusters`,
    `player_benchmark_medians`, `ai_token_budget_ledger`, `slab_squatch_ingest_log`)
    and applies additive v2 columns to `card_valuation_audit`.
    """
    ensure_active_market_schema(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS card_valuation_audit (
            sku TEXT PRIMARY KEY,
            stack_key TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            audit_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS player_thesaurus_clusters (
            player_norm       TEXT PRIMARY KEY,
            display_name      TEXT NOT NULL,
            sport             TEXT NOT NULL DEFAULT 'Baseball',
            position_group    TEXT NOT NULL,
            career_stage      TEXT NOT NULL,
            cluster_id        TEXT NOT NULL,
            hobby_tier        TEXT NOT NULL,
            liquid_anchor_usd REAL NOT NULL DEFAULT 0.0,
            peers_json        TEXT NOT NULL DEFAULT '[]',
            source            TEXT NOT NULL DEFAULT 'local_inventory',
            updated_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_thesaurus_pos_cluster
            ON player_thesaurus_clusters(sport, position_group, cluster_id);

        CREATE TABLE IF NOT EXISTS player_benchmark_medians (
            benchmark_key     TEXT PRIMARY KEY,
            player_norm       TEXT NOT NULL,
            sport             TEXT NOT NULL DEFAULT 'Baseball',
            brand_tier        TEXT NOT NULL,
            card_class        TEXT NOT NULL,
            serial_bucket     TEXT NOT NULL,
            median_usd        REAL NOT NULL,
            p25_usd           REAL,
            p75_usd           REAL,
            sample_count      INTEGER NOT NULL DEFAULT 0,
            updated_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bench_player_brand
            ON player_benchmark_medians(player_norm, brand_tier, card_class);

        CREATE TABLE IF NOT EXISTS ai_token_budget_ledger (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            day_key           TEXT NOT NULL,
            month_key         TEXT NOT NULL,
            sku               TEXT NOT NULL DEFAULT '',
            stack_key         TEXT NOT NULL DEFAULT '',
            model_id          TEXT NOT NULL,
            thinking_level    TEXT NOT NULL,
            task_kind         TEXT NOT NULL,
            input_tokens      INTEGER NOT NULL DEFAULT 0,
            cached_tokens     INTEGER NOT NULL DEFAULT 0,
            output_tokens     INTEGER NOT NULL DEFAULT 0,
            thought_tokens    INTEGER NOT NULL DEFAULT 0,
            grounding_queries INTEGER NOT NULL DEFAULT 0,
            est_cost_usd      REAL NOT NULL DEFAULT 0.0,
            escalated_from    TEXT NOT NULL DEFAULT '',
            created_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ai_ledger_day
            ON ai_token_budget_ledger(day_key, model_id);
        CREATE INDEX IF NOT EXISTS idx_ai_ledger_month
            ON ai_token_budget_ledger(month_key, model_id);

        CREATE TABLE IF NOT EXISTS slab_squatch_ingest_log (
            ingest_id         INTEGER PRIMARY KEY AUTOINCREMENT,
            source_name       TEXT NOT NULL,
            source_hash       TEXT NOT NULL UNIQUE,
            set_name          TEXT NOT NULL,
            release_year      INTEGER,
            subsets_parsed    INTEGER NOT NULL DEFAULT 0,
            anchors_derived   INTEGER NOT NULL DEFAULT 0,
            status            TEXT NOT NULL DEFAULT 'completed',
            summary_json      TEXT NOT NULL DEFAULT '{}',
            ingested_at       TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_slabsquatch_set
            ON slab_squatch_ingest_log(set_name, ingested_at);

        CREATE TABLE IF NOT EXISTS comc_rss_feeds (
            feed_id         TEXT PRIMARY KEY,
            set_name        TEXT NOT NULL,
            subset_hint     TEXT NOT NULL DEFAULT '',
            feed_url        TEXT NOT NULL,
            source_url      TEXT NOT NULL DEFAULT '',
            ttl_minutes     INTEGER NOT NULL DEFAULT 60,
            enabled         INTEGER NOT NULL DEFAULT 1,
            last_fetched_at TEXT NOT NULL DEFAULT '',
            last_item_count INTEGER NOT NULL DEFAULT 0,
            last_error      TEXT NOT NULL DEFAULT '',
            updated_at      TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS comc_checklist_floors (
            floor_key              TEXT PRIMARY KEY,
            set_norm               TEXT NOT NULL,
            set_name               TEXT NOT NULL,
            subset_norm            TEXT NOT NULL,
            subset_name            TEXT NOT NULL,
            card_number_norm       TEXT NOT NULL,
            card_number            TEXT NOT NULL,
            player_norm            TEXT NOT NULL,
            player                 TEXT NOT NULL,
            condition_bucket       TEXT NOT NULL,
            rss_price_usd          REAL NOT NULL,
            shipping_deduction_usd REAL NOT NULL,
            net_floor_usd          REAL NOT NULL,
            qty                    INTEGER NOT NULL DEFAULT 1,
            comc_url               TEXT NOT NULL DEFAULT '',
            item_class             TEXT NOT NULL DEFAULT 'standard_raw',
            first_seen_at          TEXT NOT NULL,
            last_seen_at           TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_comc_floors_lookup
            ON comc_checklist_floors(set_norm, subset_norm, card_number_norm);
        CREATE INDEX IF NOT EXISTS idx_comc_floors_set_cal
            ON comc_checklist_floors(set_norm, subset_norm, condition_bucket);

        CREATE TABLE IF NOT EXISTS comc_year_directory_cache (
            dir_key      TEXT PRIMARY KEY,
            sport        TEXT NOT NULL,
            year         TEXT NOT NULL,
            entries_json TEXT NOT NULL,
            fetched_at   TEXT NOT NULL,
            expires_at   TEXT NOT NULL
        );
        """
    )

    existing_cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(card_valuation_audit)").fetchall()
    }
    for col_name, col_def in _V2_CARD_AUDIT_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE card_valuation_audit ADD COLUMN {col_name} {col_def}")

    feed_cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(comc_rss_feeds)").fetchall()
    }
    for col_name, col_def in (
        ("discovery_status", "TEXT NOT NULL DEFAULT 'active'"),
        ("auto_discovered", "INTEGER NOT NULL DEFAULT 0"),
        ("discovery_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("next_retry_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col_name not in feed_cols:
            conn.execute(f"ALTER TABLE comc_rss_feeds ADD COLUMN {col_name} {col_def}")

    floor_cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(comc_checklist_floors)").fetchall()
    }
    for col_name, col_def in (
        ("active_ask_ladder_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("print_run_hint", "INTEGER"),
        ("card_family", "TEXT NOT NULL DEFAULT 'base'"),
        ("detail_enriched_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col_name not in floor_cols:
            conn.execute(f"ALTER TABLE comc_checklist_floors ADD COLUMN {col_name} {col_def}")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_comc_floors_matrix "
        "ON comc_checklist_floors(set_norm, card_family, condition_bucket)"
    )

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS valuation_stack_cache (
            stack_key TEXT PRIMARY KEY,
            set_name TEXT NOT NULL,
            subset_name TEXT NOT NULL,
            card_number TEXT NOT NULL,
            condition_bucket TEXT NOT NULL,
            rip_status TEXT NOT NULL,
            ttl_tier TEXT NOT NULL,
            ttl_days INTEGER NOT NULL,
            cached_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS api_quota_ledger (
            provider TEXT NOT NULL,
            month_key TEXT NOT NULL,
            used_count INTEGER NOT NULL DEFAULT 0,
            monthly_limit INTEGER NOT NULL,
            reserve_buffer INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (provider, month_key)
        );

        CREATE TABLE IF NOT EXISTS scarcity_sales_anchors (
            anchor_id TEXT PRIMARY KEY,
            player_norm TEXT NOT NULL,
            set_norm TEXT NOT NULL,
            subset_norm TEXT NOT NULL,
            print_run INTEGER NOT NULL,
            market_value REAL NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_scarcity_player ON scarcity_sales_anchors(player_norm);
        CREATE INDEX IF NOT EXISTS idx_scarcity_set ON scarcity_sales_anchors(set_norm);

        CREATE TABLE IF NOT EXISTS valuation_listing_exclusions (
            exclusion_key TEXT PRIMARY KEY,
            stack_key TEXT NOT NULL,
            bucket TEXT NOT NULL,
            listing_fingerprint TEXT NOT NULL,
            url TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            price_usd REAL,
            excluded INTEGER NOT NULL DEFAULT 1,
            reason TEXT NOT NULL DEFAULT 'user_excluded',
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_val_excl_stack
            ON valuation_listing_exclusions(stack_key, bucket);
        """
    )


_T = TypeVar("_T")
_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_VALUATION_DBS: set[str] = set()
_INITIALIZED_VALUATION_DB_SIGS: dict[str, tuple[int, int]] = {}


def reset_valuation_db_init_cache(db_path: Optional[Path | str] = None) -> None:
    """Clears process-local SQLite initialization cache (for tests or DB recreation)."""
    with _DB_INIT_LOCK:
        if db_path is None:
            _INITIALIZED_VALUATION_DBS.clear()
            _INITIALIZED_VALUATION_DB_SIGS.clear()
        else:
            key = str(Path(db_path).resolve())
            _INITIALIZED_VALUATION_DBS.discard(key)
            _INITIALIZED_VALUATION_DB_SIGS.pop(key, None)


def _is_sqlite_locked_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _run_sqlite_write_with_retry(
    fn: Callable[[], _T],
    *,
    max_attempts: int = 5,
    base_delay: float = 0.1,
    max_delay: float = 1.6,
) -> _T:
    """Retries transient SQLite lock/busy OperationalError with jittered exponential backoff."""
    attempts = max(1, int(max_attempts or 1))
    last_exc: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if not _is_sqlite_locked_error(exc) or attempt >= attempts:
                raise
            delay = min(max_delay, base_delay * (2 ** (attempt - 1))) * random.uniform(0.75, 1.25)
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("SQLite write retry exhausted without result")


def _db_init_key_and_sig(target: Path) -> tuple[str, Optional[tuple[int, int]], bool]:
    key = str(target.resolve())
    try:
        st = target.stat()
        return key, (int(st.st_dev), int(st.st_ino)), int(st.st_size) > 0
    except OSError:
        return key, None, False


@contextmanager
def _connect_valuation_cache(
    db_path: Optional[Path | str] = None,
    *,
    read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    target = get_valuation_cache_db_path(db_path)
    if read_only:
        conn = None
        if target.is_file():
            try:
                ro_uri = f"file:{target.resolve().as_posix()}?mode=ro"
                conn = sqlite3.connect(ro_uri, uri=True, timeout=3.0)
            except sqlite3.OperationalError:
                conn = None
        if conn is None:
            conn = sqlite3.connect(str(target), timeout=3.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=2000;")
            conn.execute("PRAGMA query_only=ON;")
            yield conn
        finally:
            conn.close()
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000;")
        db_key, sig, size_ok = _db_init_key_and_sig(target)
        needs_init = (
            db_key not in _INITIALIZED_VALUATION_DBS
            or not size_ok
            or _INITIALIZED_VALUATION_DB_SIGS.get(db_key) != sig
        )
        if needs_init:
            with _DB_INIT_LOCK:
                db_key, sig, size_ok = _db_init_key_and_sig(target)
                needs_init_inner = (
                    db_key not in _INITIALIZED_VALUATION_DBS
                    or not size_ok
                    or _INITIALIZED_VALUATION_DB_SIGS.get(db_key) != sig
                )
                if needs_init_inner:
                    def _init_db() -> None:
                        conn.execute("PRAGMA journal_mode=WAL;")
                        conn.execute("PRAGMA synchronous=NORMAL;")
                        ensure_v2_valuation_schema(conn)
                        conn.commit()

                    _run_sqlite_write_with_retry(_init_db)
                    _, new_sig, _ = _db_init_key_and_sig(target)
                    _INITIALIZED_VALUATION_DBS.add(db_key)
                    if new_sig is not None:
                        _INITIALIZED_VALUATION_DB_SIGS[db_key] = new_sig
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _current_day_key(now: Optional[datetime] = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def read_active_market_cache(
    cache_key: str,
    *,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
    allow_stale: bool = False,
) -> Optional[dict[str, Any]]:
    """Reads a cached active-market response from `valuation_cache.sqlite3` if unexpired."""
    key_clean = _clean_str(cache_key)
    if not key_clean:
        return None
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    target_db = get_valuation_cache_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return None
    try:
        with _connect_valuation_cache(target_db, read_only=True) as conn:
            row = conn.execute(
                "SELECT query, category_ids, ttl_hours, fetched_at, expires_at, payload_json "
                "FROM ebay_active_market_cache WHERE cache_key = ?",
                (key_clean,),
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            return None
        raise
    if not row:
        return None
    try:
        exp_dt = datetime.fromisoformat(str(row["expires_at"]))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        is_expired = ref_now >= exp_dt
        if is_expired and not allow_stale:
            return None
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            return None
        out = dict(payload)
        out.setdefault("query", str(row["query"] or ""))
        out.setdefault("category_ids", str(row["category_ids"] or "212"))
        out.setdefault("ttl_hours", int(row["ttl_hours"] or DEFAULT_ACTIVE_MARKET_TTL_HOURS))
        out["fetched_at"] = str(row["fetched_at"] or out.get("fetched_at") or "")
        out["expires_at"] = str(row["expires_at"] or "")
        out["stale"] = bool(is_expired)
        return out
    except Exception:
        return None


def write_active_market_cache(
    cache_key: str,
    payload: Mapping[str, Any],
    *,
    query: str = "",
    category_ids: str = "212",
    ttl_hours: Optional[int] = None,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Persists a normalized active-market Browse API response into `valuation_cache.sqlite3`."""
    key_clean = _clean_str(cache_key)
    if not key_clean:
        raise ValueError("cache_key must be a non-empty string")
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    ttl_h = clamp_active_market_ttl_hours(ttl_hours)
    fetched_s = ref_now.isoformat(timespec="seconds")
    expires_s = (ref_now + timedelta(hours=ttl_h)).isoformat(timespec="seconds")

    stored = dict(payload)
    stored["query"] = _clean_str(query) or _clean_str(stored.get("query"))
    stored["category_ids"] = _clean_str(category_ids) or _clean_str(stored.get("category_ids")) or "212"
    stored["ttl_hours"] = ttl_h
    stored["fetched_at"] = fetched_s
    stored["expires_at"] = expires_s

    def _write_op() -> None:
        with _connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO ebay_active_market_cache (
                    cache_key, query, category_ids, ttl_hours, fetched_at, expires_at, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    query = excluded.query,
                    category_ids = excluded.category_ids,
                    ttl_hours = excluded.ttl_hours,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at,
                    payload_json = excluded.payload_json
                """,
                (
                    key_clean,
                    stored["query"],
                    stored["category_ids"],
                    ttl_h,
                    fetched_s,
                    expires_s,
                    json.dumps(stored),
                ),
            )

    _run_sqlite_write_with_retry(_write_op)
    return stored


def get_active_market_cache_timestamps(
    *,
    db_path: Optional[Path | str] = None,
) -> dict[str, dict[str, str]]:
    """Returns `{cache_key: {"fetched_at": ..., "expires_at": ...}}` for staleness prioritization."""
    out: dict[str, dict[str, str]] = {}
    target_db = get_valuation_cache_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return out
    try:
        with _connect_valuation_cache(target_db, read_only=True) as conn:
            rows = conn.execute(
                "SELECT cache_key, fetched_at, expires_at FROM ebay_active_market_cache"
            ).fetchall()
            for r in rows:
                out[str(r["cache_key"])] = {
                    "fetched_at": str(r["fetched_at"] or ""),
                    "expires_at": str(r["expires_at"] or ""),
                }
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
            raise
    return out


def get_daily_api_usage(
    provider: str = "ebay_browse",
    *,
    day_key: Optional[str] = None,
    daily_limit: int = EBAY_BROWSE_DAILY_BUDGET,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Returns daily API call usage and remaining budget from `valuation_cache.sqlite3`."""
    prov = _clean_str(provider) or "ebay_browse"
    d_key = _clean_str(day_key) or _current_day_key()
    lim = max(int(daily_limit), 1)
    target_db = get_valuation_cache_db_path(db_path)
    row = None
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _connect_valuation_cache(target_db, read_only=True) as conn:
                row = conn.execute(
                    "SELECT used_count, daily_limit, updated_at FROM api_daily_quota_ledger WHERE provider = ? AND day_key = ?",
                    (prov, d_key),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                raise
    used = int(row["used_count"]) if row else 0
    eff_limit = int(row["daily_limit"]) if (row and int(row["daily_limit"] or 0) > 0) else lim
    remaining = max(eff_limit - used, 0)
    return {
        "provider": prov,
        "day_key": d_key,
        "used": used,
        "daily_budget": eff_limit,
        "remaining": remaining,
        "exhausted": remaining <= 0,
        "updated_at": str(row["updated_at"]) if row else None,
    }


def increment_daily_api_usage(
    provider: str = "ebay_browse",
    count: int = 1,
    *,
    day_key: Optional[str] = None,
    daily_limit: int = EBAY_BROWSE_DAILY_BUDGET,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Atomically increments daily API call usage for `provider` and returns updated status."""
    prov = _clean_str(provider) or "ebay_browse"
    d_key = _clean_str(day_key) or _current_day_key()
    lim = max(int(daily_limit), 1)
    inc = max(int(count), 0)
    now_s = _now_iso()
    def _inc_op() -> None:
        with _connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO api_daily_quota_ledger (provider, day_key, used_count, daily_limit, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider, day_key) DO UPDATE SET
                    used_count = api_daily_quota_ledger.used_count + excluded.used_count,
                    daily_limit = excluded.daily_limit,
                    updated_at = excluded.updated_at
                """,
                (prov, d_key, inc, lim, now_s),
            )

    _run_sqlite_write_with_retry(_inc_op)
    return get_daily_api_usage(prov, day_key=d_key, daily_limit=lim, db_path=db_path)


def can_spend_daily_api_budget(
    provider: str = "ebay_browse",
    count: int = 1,
    *,
    day_key: Optional[str] = None,
    daily_limit: int = EBAY_BROWSE_DAILY_BUDGET,
    db_path: Optional[Path | str] = None,
) -> tuple[bool, dict[str, Any]]:
    """Checks whether `count` calls fit within the daily API budget for `provider`."""
    status = get_daily_api_usage(provider, day_key=day_key, daily_limit=daily_limit, db_path=db_path)
    need = max(int(count), 1)
    return (status["remaining"] >= need, status)


# ==============================================================================
# SLABSQUATCH / PRINT-RUN GUIDE INGEST LOG (valuation_cache.sqlite3)
# ==============================================================================
def has_slabsquatch_source_hash(
    source_hash: str,
    *,
    db_path: Optional[Path | str] = None,
) -> bool:
    """Returns True if `source_hash` was already recorded in `slab_squatch_ingest_log`."""
    h_clean = _clean_str(source_hash).lower()
    if not h_clean:
        return False
    with _connect_valuation_cache(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM slab_squatch_ingest_log WHERE source_hash = ? LIMIT 1",
            (h_clean,),
        ).fetchone()
        return row is not None


def record_slabsquatch_ingest(
    source_name: str,
    source_hash: str,
    set_name: str,
    *,
    release_year: Optional[int] = None,
    subsets_parsed: int = 0,
    anchors_derived: int = 0,
    status: str = "completed",
    summary: Optional[Mapping[str, Any]] = None,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Idempotently records a SlabSquatch / print-run guide ingest event by `source_hash`."""
    h_clean = _clean_str(source_hash).lower()
    if not h_clean:
        raise ValueError("source_hash must be a non-empty string")
    s_name = _clean_str(source_name) or "unknown"
    set_clean = _clean_str(set_name) or "Unknown Set"
    rel_year = int(release_year) if release_year is not None else None
    now_s = _now_iso()
    summary_str = json.dumps(dict(summary or {}), ensure_ascii=False)

    def _write_sq() -> dict[str, Any]:
        with _connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO slab_squatch_ingest_log (
                    source_name, source_hash, set_name, release_year,
                    subsets_parsed, anchors_derived, status, summary_json, ingested_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_hash) DO UPDATE SET
                    source_name = excluded.source_name,
                    set_name = excluded.set_name,
                    release_year = excluded.release_year,
                    subsets_parsed = excluded.subsets_parsed,
                    anchors_derived = excluded.anchors_derived,
                    status = excluded.status,
                    summary_json = excluded.summary_json,
                    ingested_at = excluded.ingested_at
                """,
                (
                    s_name,
                    h_clean,
                    set_clean,
                    rel_year,
                    max(0, int(subsets_parsed or 0)),
                    max(0, int(anchors_derived or 0)),
                    _clean_str(status) or "completed",
                    summary_str,
                    now_s,
                ),
            )
            row = conn.execute(
                "SELECT * FROM slab_squatch_ingest_log WHERE source_hash = ?",
                (h_clean,),
            ).fetchone()
            return dict(row) if row else {
                "source_name": s_name,
                "source_hash": h_clean,
                "set_name": set_clean,
                "release_year": rel_year,
                "subsets_parsed": int(subsets_parsed or 0),
                "anchors_derived": int(anchors_derived or 0),
                "status": _clean_str(status) or "completed",
                "ingested_at": now_s,
            }

    return _run_sqlite_write_with_retry(_write_sq)


def list_slabsquatch_ingests(
    limit: int = 50,
    *,
    set_name: str = "",
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """Lists recent `slab_squatch_ingest_log` entries newest-first."""
    lim = max(1, min(500, int(limit or 50)))
    set_clean = _clean_str(set_name)
    target_db = get_valuation_cache_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return []
    try:
        with _connect_valuation_cache(target_db, read_only=True) as conn:
            if set_clean:
                rows = conn.execute(
                    "SELECT * FROM slab_squatch_ingest_log WHERE lower(set_name) = lower(?) "
                    "ORDER BY ingest_id DESC LIMIT ?",
                    (set_clean, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM slab_squatch_ingest_log ORDER BY ingest_id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                try:
                    item["summary"] = json.loads(item.get("summary_json") or "{}")
                except Exception:
                    item["summary"] = {}
                out.append(item)
            return out
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            return []
        raise


def get_v2_audit_summaries_by_skus(
    skus: Sequence[str],
    *,
    db_path: Optional[Path | str] = None,
) -> dict[str, dict[str, Any]]:
    """
    Fast, read-only bulk lookup of v2 valuation summary columns from `card_valuation_audit`
    for Inventory / Values & Comps table enrichment (never performs network/AI calls).
    """
    clean_skus = [_clean_str(s) for s in (skus or ()) if _clean_str(s)]
    if not clean_skus:
        return {}
    target_db = get_valuation_cache_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return {}

    out: dict[str, dict[str, Any]] = {}
    try:
        with _connect_valuation_cache(target_db, read_only=True) as conn:
            for i in range(0, len(clean_skus), 500):
                chunk = clean_skus[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT sku, updated_at,
                           sold_low_usd, sold_median_usd, sold_high_usd, sold_stale_warning,
                           active_floor_usd, active_median_usd, active_high_usd,
                           tier_a_usd, tier_b_usd, tier_c_usd, liquidity_tier, str_pct,
                           pop_dilution_risk, gyr_ratio, ival_usd, fallback_tier
                    FROM card_valuation_audit
                    WHERE sku IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    out[str(r["sku"])] = {
                        "sold_low_usd": r["sold_low_usd"],
                        "sold_median_usd": r["sold_median_usd"],
                        "sold_high_usd": r["sold_high_usd"],
                        "sold_stale_warning": bool(r["sold_stale_warning"]),
                        "active_floor_usd": r["active_floor_usd"],
                        "active_median_usd": r["active_median_usd"],
                        "active_high_usd": r["active_high_usd"],
                        "tier_a_usd": r["tier_a_usd"],
                        "tier_b_usd": r["tier_b_usd"],
                        "tier_c_usd": r["tier_c_usd"],
                        "liquidity_tier": str(r["liquidity_tier"] or ""),
                        "str_pct": r["str_pct"],
                        "pop_dilution_risk": str(r["pop_dilution_risk"] or ""),
                        "gyr_ratio": r["gyr_ratio"],
                        "ival_usd": r["ival_usd"],
                        "fallback_tier": str(r["fallback_tier"] or ""),
                        "audit_updated_at": str(r["updated_at"] or ""),
                    }
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
            raise
    return out


# ==============================================================================
# PERSISTENT LISTING EXCLUSIONS & V2 SOURCE / HISTORY HELPERS (v0.30.0-beta.7)
# ==============================================================================
_EBAY_ITM_RE = re.compile(r"ebay\.[^/]+/itm/(?:[^/?#]+/)?(\d{8,15})", re.IGNORECASE)
_EBAY_ITM_PATH_RE = re.compile(r"/itm/(\d{8,15})", re.IGNORECASE)


def make_listing_fingerprint(listing: Mapping[str, Any]) -> str:
    """
    Produces a deterministic fingerprint for a sold comp or active listing:
      1. Existing `listing_fingerprint` if present
      2. Normalized eBay item ID (`ebay_itm:<id>`)
      3. Normalized COMC card URL (`comc:<path>` or `comc:<path>|<sha>` for multi-ask `comc_card_page`)
      4. `fp:<sha256(source|title|price)[:24]>` fallback
    """
    if not isinstance(listing, Mapping):
        return "fp:" + hashlib.sha256(b"").hexdigest()[:24]
    existing_fp = _clean_str(listing.get("listing_fingerprint"))
    if existing_fp:
        return existing_fp

    url = _clean_str(listing.get("url") or listing.get("link") or listing.get("itemWebUrl"))
    source = _clean_str(listing.get("source") or listing.get("venue")).lower()
    title = _clean_str(listing.get("title") or listing.get("name"))
    title_norm = re.sub(r"\s+", " ", title.lower()).strip()

    raw_price = listing.get("total_price")
    if raw_price is None:
        raw_price = listing.get("item_price") if listing.get("item_price") is not None else listing.get("price")
    price_val = _to_float_or_none(raw_price)
    price_str = f"{price_val:.2f}" if price_val is not None else ""

    if url:
        m_eb = _EBAY_ITM_RE.search(url) or _EBAY_ITM_PATH_RE.search(url)
        if m_eb:
            return f"ebay_itm:{m_eb.group(1)}"
        if "comc.com" in url.lower():
            clean_u = re.sub(r"^https?://(?:www\.)?", "", url, flags=re.IGNORECASE)
            clean_u = clean_u.split("?", 1)[0].split("#", 1)[0].rstrip("/").lower()
            if source == "comc_card_page":
                ask_sig = hashlib.sha256(f"{price_str}|{title_norm}".encode("utf-8")).hexdigest()[:12]
                return f"comc:{clean_u}|{ask_sig}"
            return f"comc:{clean_u}"

    digest = hashlib.sha256(f"{source}|{title_norm}|{price_str}".encode("utf-8")).hexdigest()[:24]
    return f"fp:{digest}"


def _normalize_exclusion_bucket(bucket: str) -> str:
    b = _clean_str(bucket).lower() or "active"
    if b not in ("active", "sold"):
        raise ValueError(f"Unsupported exclusion bucket {bucket!r}; expected 'active' or 'sold'.")
    return b


def list_listing_exclusions(
    stack_key: str,
    *,
    bucket: Optional[str] = None,
    only_excluded: bool = True,
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    sk = _clean_str(stack_key)
    if not sk:
        return []
    target_db = get_valuation_cache_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return []
    clauses = ["stack_key = ?"]
    params: list[Any] = [sk]
    if bucket is not None:
        clauses.append("bucket = ?")
        params.append(_normalize_exclusion_bucket(bucket))
    if only_excluded:
        clauses.append("excluded = 1")
    where_sql = " AND ".join(clauses)
    try:
        with _connect_valuation_cache(target_db, read_only=True) as conn:
            rows = conn.execute(
                f"SELECT * FROM valuation_listing_exclusions WHERE {where_sql} ORDER BY updated_at DESC",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            return []
        raise


def get_excluded_listing_fingerprints(
    stack_key: str,
    *,
    bucket: Optional[str] = None,
    db_path: Optional[Path | str] = None,
) -> set[str]:
    rows = list_listing_exclusions(stack_key, bucket=bucket, only_excluded=True, db_path=db_path)
    return {str(r["listing_fingerprint"]) for r in rows if r.get("listing_fingerprint")}


def get_manually_included_vetoed_fingerprints(
    stack_key: str,
    *,
    bucket: Optional[str] = None,
    db_path: Optional[Path | str] = None,
) -> set[str]:
    rows = list_listing_exclusions(stack_key, bucket=bucket, only_excluded=False, db_path=db_path)
    return {
        str(r["listing_fingerprint"])
        for r in rows
        if r.get("listing_fingerprint")
        and int(r.get("excluded") or 0) == 0
        and _clean_str(r.get("reason")) == "user_included_vetoed"
    }


def set_listing_exclusion(
    stack_key: str,
    listing: Mapping[str, Any],
    *,
    bucket: str = "active",
    excluded: bool = True,
    reason: str = "user_excluded",
    from_vetoed: bool = False,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    sk = _clean_str(stack_key)
    if not sk:
        raise ValueError("stack_key must be non-empty")
    b_norm = _normalize_exclusion_bucket(bucket)
    fp = make_listing_fingerprint(listing)
    excl_key = f"{sk}|{b_norm}|{fp}"
    url = _clean_str(listing.get("url") or listing.get("link") or listing.get("itemWebUrl"))
    title = _clean_str(listing.get("title") or listing.get("name"))
    source = _clean_str(listing.get("source") or listing.get("venue"))
    raw_p = listing.get("total_price")
    if raw_p is None:
        raw_p = listing.get("item_price") if listing.get("item_price") is not None else listing.get("price")
    price_usd = _to_float_or_none(raw_p)
    excl_int = 1 if bool(excluded) else 0
    if not excl_int and from_vetoed:
        reason_s = "user_included_vetoed"
    else:
        reason_s = _clean_str(reason) or ("user_excluded" if excl_int else "user_included")
    now_s = _now_iso()

    def _write_excl() -> dict[str, Any]:
        with _connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO valuation_listing_exclusions (
                    exclusion_key, stack_key, bucket, listing_fingerprint,
                    url, title, source, price_usd, excluded, reason, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(exclusion_key) DO UPDATE SET
                    url = CASE WHEN excluded.url != '' THEN excluded.url ELSE valuation_listing_exclusions.url END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE valuation_listing_exclusions.title END,
                    source = CASE WHEN excluded.source != '' THEN excluded.source ELSE valuation_listing_exclusions.source END,
                    price_usd = COALESCE(excluded.price_usd, valuation_listing_exclusions.price_usd),
                    excluded = excluded.excluded,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (excl_key, sk, b_norm, fp, url, title, source, price_usd, excl_int, reason_s, now_s),
            )
            row = conn.execute(
                "SELECT * FROM valuation_listing_exclusions WHERE exclusion_key = ?",
                (excl_key,),
            ).fetchone()
            return dict(row) if row else {
                "exclusion_key": excl_key,
                "stack_key": sk,
                "bucket": b_norm,
                "listing_fingerprint": fp,
                "url": url,
                "title": title,
                "source": source,
                "price_usd": price_usd,
                "excluded": excl_int,
                "reason": reason_s,
                "updated_at": now_s,
            }

    return _run_sqlite_write_with_retry(_write_excl)


def build_v2_valuation_source_rows(
    card: Optional[Mapping[str, Any]],
    audit: Optional[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """
    Builds structured per-source valuation rows for all active Valuation Engine v2 sources
    (`130point / eBay Sold`, `eBay Browse Active`, `COMC RSS Floor`, `COMC Ask Ladder`,
    `COMC Cross-Ratio`, `Player Thesaurus`, `Gemini 4 AI Deep-Comp`, and `IVal v2`).
    """
    if not isinstance(audit, Mapping):
        return []
    v2 = audit.get("v2_valuation") if isinstance(audit.get("v2_valuation"), Mapping) else {}
    cs_rng = (audit.get("completed_sales_range") or v2.get("completed_sales_range") or {})
    cl_rng = (audit.get("current_listings_range") or v2.get("current_listings_range") or {})
    accepted_all = [c for c in (audit.get("accepted_comps") or []) if isinstance(c, Mapping)]
    included_sold = [c for c in accepted_all if not bool(c.get("user_excluded"))]
    active_all = [a for a in (audit.get("active_listings") or []) if isinstance(a, Mapping)]
    included_active = [a for a in active_all if not bool(a.get("user_excluded"))]
    fetched_at = _clean_str(
        audit.get("priced_at_utc")
        or audit.get("cached_at")
        or audit.get("audit_updated_at")
        or audit.get("Last_Priced_At")
    ) or _now_iso()

    rows: list[dict[str, Any]] = []

    # 1. 130point / eBay Sold (Range 1)
    if included_sold:
        sold_med = _to_float_or_none(cs_rng.get("median_usd") or audit.get("sold_median_usd") or audit.get("Raw_Price"))
        sold_low = _to_float_or_none(cs_rng.get("low_usd") or audit.get("sold_low_usd"))
        sold_high = _to_float_or_none(cs_rng.get("high_usd") or audit.get("sold_high_usd"))
        first_url = next((_clean_str(c.get("url") or c.get("link")) for c in included_sold if _clean_str(c.get("url") or c.get("link"))), "")
        range_note = f"${sold_low:.2f}–${sold_high:.2f}" if (sold_low is not None and sold_high is not None) else ""
        rows.append({
            "id": "v2_sold_comps",
            "name": "130point / eBay Sold",
            "source_type": "comp",
            "is_v2_source": True,
            "has_direct_quote": True,
            "raw_value": sold_med,
            "psa_value": _to_float_or_none(audit.get("Projected_PSA10") or audit.get("PSA_10_Price")),
            "bgs_value": _to_float_or_none(audit.get("BGS_9_5_Price")),
            "direct_url": first_url,
            "effective_url": first_url,
            "url": first_url,
            "comp_count": len(included_sold),
            "match_kind": "v2 Sold",
            "fetched_at": fetched_at,
            "note": range_note,
            "enabled": True,
        })

    # 2. eBay Browse Active (Range 2)
    ebay_active = [a for a in included_active if _clean_str(a.get("source") or "ebay_browse").lower() in ("ebay_browse", "ebay", "")]
    if ebay_active:
        totals = [
            _to_float_or_none(a.get("total_price") if a.get("total_price") is not None else a.get("item_price"))
            for a in ebay_active
        ]
        totals_clean = sorted(t for t in totals if t is not None and t > 0)
        if totals_clean:
            first_eb_url = next((_clean_str(a.get("url")) for a in ebay_active if _clean_str(a.get("url"))), "")
            med_eb = _to_float_or_none(cl_rng.get("active_median_usd"))
            rows.append({
                "id": "v2_ebay_browse",
                "name": "eBay Browse Active",
                "source_type": "comp",
                "is_v2_source": True,
                "has_direct_quote": True,
                "raw_value": totals_clean[0],
                "psa_value": None,
                "bgs_value": None,
                "direct_url": first_eb_url,
                "effective_url": first_eb_url,
                "url": first_eb_url,
                "comp_count": len(ebay_active),
                "match_kind": "v2 Active BIN",
                "fetched_at": fetched_at,
                "note": f"Floor ${totals_clean[0]:.2f}" + (f" • Med ${med_eb:.2f}" if med_eb is not None else ""),
                "enabled": True,
            })

    # 3. COMC RSS Floor
    comc_fl = audit.get("comc_floor") if isinstance(audit.get("comc_floor"), Mapping) else None
    if comc_fl and _to_float_or_none(comc_fl.get("net_floor_usd")) is not None:
        c_url = _clean_str(comc_fl.get("comc_url"))
        c_net = _to_float_or_none(comc_fl.get("net_floor_usd"))
        c_qty = int(comc_fl.get("qty") or 1)
        rows.append({
            "id": "v2_comc_rss",
            "name": "COMC RSS Floor",
            "source_type": "comp",
            "is_v2_source": True,
            "has_direct_quote": True,
            "raw_value": c_net,
            "psa_value": None,
            "bgs_value": None,
            "direct_url": c_url,
            "effective_url": c_url,
            "url": c_url,
            "comp_count": c_qty,
            "match_kind": "COMC Level-1",
            "fetched_at": fetched_at,
            "note": f"Qty {c_qty} • Net of S&H",
            "enabled": True,
        })

    # 4. COMC Ask Ladder
    comc_asks = [a for a in included_active if _clean_str(a.get("source")).lower() == "comc_card_page"]
    if comc_asks:
        ask_prices = sorted(
            p for p in (_to_float_or_none(a.get("total_price") or a.get("item_price")) for a in comc_asks)
            if p is not None and p > 0
        )
        if ask_prices:
            ask_url = next((_clean_str(a.get("url")) for a in comc_asks if _clean_str(a.get("url"))), "") or _clean_str((comc_fl or {}).get("comc_url"))
            rows.append({
                "id": "v2_comc_ask_ladder",
                "name": "COMC Ask Ladder",
                "source_type": "comp",
                "is_v2_source": True,
                "has_direct_quote": True,
                "raw_value": ask_prices[0],
                "psa_value": None,
                "bgs_value": None,
                "direct_url": ask_url,
                "effective_url": ask_url,
                "url": ask_url,
                "comp_count": len(ask_prices),
                "match_kind": "COMC Page",
                "fetched_at": fetched_at,
                "note": f"${ask_prices[0]:.2f}–${ask_prices[-1]:.2f}",
                "enabled": True,
            })

    # 5. COMC Cross-Ratio
    comc_cr = audit.get("comc_cross_ratio") if isinstance(audit.get("comc_cross_ratio"), Mapping) else None
    if comc_cr and _to_float_or_none(comc_cr.get("estimated_usd")) is not None:
        rows.append({
            "id": "v2_comc_cross_ratio",
            "name": "COMC Cross-Ratio",
            "source_type": "value",
            "is_v2_source": True,
            "has_direct_quote": True,
            "raw_value": _to_float_or_none(comc_cr.get("estimated_usd")),
            "psa_value": None,
            "bgs_value": None,
            "direct_url": "",
            "effective_url": "",
            "url": "",
            "comp_count": int(comc_cr.get("peer_count") or 0),
            "match_kind": "2D Matrix",
            "fetched_at": fetched_at,
            "note": _clean_str(comc_cr.get("method") or "comc_cross_ratio"),
            "enabled": True,
        })

    # 6. Player Thesaurus
    fb_anc = (audit.get("fallback_anchor") or audit.get("thesaurus_trace") or {})
    if isinstance(fb_anc, Mapping) and "thesaurus" in _clean_str(fb_anc.get("fallback_tier")).lower():
        th_val = _to_float_or_none(fb_anc.get("anchor_usd"))
        if th_val is not None:
            rows.append({
                "id": "v2_player_thesaurus",
                "name": "Player Thesaurus",
                "source_type": "value",
                "is_v2_source": True,
                "has_direct_quote": True,
                "raw_value": th_val,
                "psa_value": None,
                "bgs_value": None,
                "direct_url": "",
                "effective_url": "",
                "url": "",
                "comp_count": len(fb_anc.get("synthesized_comps") or []),
                "match_kind": _clean_str(fb_anc.get("fallback_tier")),
                "fetched_at": fetched_at,
                "note": "Position-locked peer anchor",
                "enabled": True,
            })

    # 7. Gemini 4 AI Deep-Comp
    ai_d = audit.get("ai_deep_comp") if isinstance(audit.get("ai_deep_comp"), Mapping) else (
        audit.get("ai_escalation") if isinstance(audit.get("ai_escalation"), Mapping) else None
    )
    if ai_d:
        ai_val = _to_float_or_none(ai_d.get("Market_Value") or ai_d.get("market_value") or ai_d.get("raw_market_usd"))
        if ai_val is not None:
            rows.append({
                "id": "v2_gemini_ai",
                "name": "Gemini 4 AI Deep-Comp",
                "source_type": "value",
                "is_v2_source": True,
                "has_direct_quote": True,
                "raw_value": ai_val,
                "psa_value": _to_float_or_none(ai_d.get("Projected_PSA10")),
                "bgs_value": None,
                "direct_url": "",
                "effective_url": "",
                "url": "",
                "comp_count": len(ai_d.get("lateral_comps") or []),
                "match_kind": _clean_str(ai_d.get("model_id") or "gemini-4"),
                "fetched_at": fetched_at,
                "note": _clean_str(ai_d.get("rationale"))[:90],
                "enabled": True,
            })

    # 8. IVal v2
    ival_val = _to_float_or_none(audit.get("ival_usd") or v2.get("ival_usd"))
    if ival_val is not None and ival_val > 0:
        ival_sub = v2.get("internal_valuation") if isinstance(v2.get("internal_valuation"), Mapping) else {}
        rows.append({
            "id": "v2_ival",
            "name": "IVal v2 (5-Factor)",
            "source_type": "value",
            "is_v2_source": True,
            "has_direct_quote": True,
            "raw_value": ival_val,
            "psa_value": None,
            "bgs_value": None,
            "direct_url": "",
            "effective_url": "",
            "url": "",
            "comp_count": 0,
            "match_kind": "Intrinsic Model",
            "fetched_at": fetched_at,
            "note": _clean_str(ival_sub.get("brand_tier") or "5-factor calibrated"),
            "enabled": True,
        })

    for r_row in rows:
        if not _clean_str(r_row.get("fetched_at")):
            r_row["fetched_at"] = fetched_at
        r_row.setdefault("priced_at_utc", r_row["fetched_at"])
    return rows


def record_v2_valuation_history_snapshot(
    sku: str,
    card: Optional[Mapping[str, Any]],
    payload: Mapping[str, Any],
    *,
    source_override: str = "",
    note: str = "",
    force: bool = False,
    history_path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """Records a deduplicated UTC valuation snapshot in `valuation_history.json` for v2 refreshes/recalcs."""
    sku_clean = _clean_str(sku)
    if not sku_clean or not isinstance(payload, Mapping):
        return None
    v2 = payload.get("v2_valuation") if isinstance(payload.get("v2_valuation"), Mapping) else {}
    rec_tiers = v2.get("recommended_list_prices") if isinstance(v2.get("recommended_list_prices"), Mapping) else {}
    raw_val = _to_float_or_none(
        payload.get("Raw_Price") or payload.get("Market_Value") or payload.get("market_value") or v2.get("fmv_usd")
    )
    active_val = _to_float_or_none(
        payload.get("Rec_Sale_Price")
        or payload.get("Suggested_List_Price")
        or payload.get("suggested_list_price")
        or payload.get("tier_b_usd")
        or rec_tiers.get("market_clearing_bin_obo_usd")
        or raw_val
    )
    psa_val = _to_float_or_none(
        payload.get("PSA_10_Price") or payload.get("Est_Graded_PSA") or payload.get("Projected_PSA10")
    )
    bgs_val = _to_float_or_none(
        payload.get("BGS_9_5_Price") or payload.get("Est_Graded_BGS")
    )
    source_s = (
        _clean_str(source_override)
        or _clean_str(payload.get("Valuation_Source") or payload.get("Comp_Source"))
        or "Valuation Engine v2"
    )
    card_key = build_values_card_key(card) if isinstance(card, Mapping) else ""
    try:
        return record_valuation_snapshot(
            sku_clean,
            {
                "timestamp": _now_iso(),
                "raw_value": raw_val,
                "psa_value": psa_val,
                "bgs_value": bgs_val,
                "active_value": active_val if active_val is not None else raw_val,
                "value_kind": "value",
                "source": source_s,
                "grade_label": _clean_str((card or {}).get("Est_Grade") if isinstance(card, Mapping) else ""),
                "note": _clean_str(note) or _clean_str(payload.get("fallback_tier") or "v2"),
                "card_key": card_key,
            },
            force=force,
            path=history_path,
        )
    except Exception:
        return None


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("true", "1", "yes", "y")


def compute_live_urgent_alerts(
    inventory_records: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    alert_settings: Optional[Mapping[str, Any]] = None,
    v2_db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Computes live Home Dashboard urgent alerts directly from current in-stock inventory
    records (NO hardcoded 250 cap freeze):
      - `GRADING_OPPORTUNITY`: ungraded in-stock card with net grading EV >= `min_grade_net_gain`
        (default 15.0) and ROI >= `min_grade_roi_pct` (default 35.0) (or explicit Grade action
        when EV meets threshold).
      - `NEEDS_REVALUE`: in-stock card flagged `Needs_Revalue == True`.
      - `PRICING_ANOMALY`: in-stock card with `sold_stale_warning` / `Pricing_Anomaly`,
        dramatic `Rec_Sale_Price` vs `Raw_Price` mismatch (>= 3x or <= 0.35x when Raw >= $5),
        or graded slab (`Is_Graded=True`) missing `Raw_Price` (`<= 0`).
    """
    cfg = alert_settings if isinstance(alert_settings, Mapping) else {}
    min_gain = _to_float_or_none(cfg.get("min_grade_net_gain"))
    if min_gain is None:
        min_gain = 15.0
    min_roi = _to_float_or_none(cfg.get("min_grade_roi_pct"))
    if min_roi is None:
        min_roi = 35.0

    rows = list(inventory_records or ())
    if not rows:
        return {
            "alerts": [],
            "summary": {
                "total": 0,
                "grading_opportunities": 0,
                "stale_or_needs_revalue": 0,
                "pricing_anomalies": 0,
            },
        }

    v2_map: dict[str, dict[str, Any]] = {}
    if v2_db_path is not None:
        try:
            skus = [_clean_str(r.get("SKU") or r.get("sku")) for r in rows if _clean_str(r.get("SKU") or r.get("sku"))]
            if skus:
                v2_map = get_v2_audit_summaries_by_skus(skus, db_path=v2_db_path)
        except Exception:
            v2_map = {}

    alerts: list[dict[str, Any]] = []
    cnt_grade = 0
    cnt_reval = 0
    cnt_anom = 0
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    for rec in rows:
        if not isinstance(rec, Mapping):
            continue
        status_low = _clean_str(rec.get("Status") or rec.get("status")).lower()
        if status_low == "sold":
            continue

        sku = _clean_str(rec.get("SKU") or rec.get("sku"))
        set_name = _clean_str(rec.get("Set") or rec.get("set_name"))
        subset = _clean_str(rec.get("Subset") or rec.get("subset") or "Base")
        card_num = _clean_str(rec.get("Card Number") or rec.get("Card_Number") or rec.get("card_number"))
        player = _clean_str(rec.get("Player") or rec.get("player"))
        card_desc = f"{set_name} #{card_num} {player} [{subset}]".strip()
        v2_s = v2_map.get(sku) or {}

        is_graded = _is_truthy_flag(rec.get("Is_Graded")) or bool(
            _clean_str(rec.get("Grading_Company")) and _clean_str(rec.get("Graded_Grade"))
        )
        raw_price = _to_float_or_none(rec.get("Raw_Price") or rec.get("raw_price")) or 0.0
        rec_sale = _to_float_or_none(rec.get("Rec_Sale_Price") or rec.get("rec_sale_price")) or 0.0
        rec_action = _clean_str(rec.get("Recommended_Action") or rec.get("recommended_action"))
        rec_action_up = rec_action.upper()
        priced_at = _clean_str(rec.get("Last_Priced_At") or v2_s.get("updated_at") or now_ts)

        net_gain = _to_float_or_none(
            rec.get("Optimal_Net_Gain")
            if rec.get("Optimal_Net_Gain") not in (None, "")
            else (
                rec.get("Max_Net_Gain")
                if rec.get("Max_Net_Gain") not in (None, "")
                else (
                    rec.get("Grading_Net_EV")
                    if rec.get("Grading_Net_EV") not in (None, "")
                    else rec.get("Best_Grade_EV")
                )
            )
        )
        roi_pct = _to_float_or_none(rec.get("Grading_ROI_Pct") or rec.get("grading_roi_pct"))
        if roi_pct is None and net_gain is not None and raw_price > 0.0:
            roi_pct = (net_gain / raw_price) * 100.0

        # 1. GRADING_OPPORTUNITY
        if (not is_graded) and net_gain is not None and net_gain >= min_gain:
            eff_roi = roi_pct if roi_pct is not None else 0.0
            if eff_roi >= min_roi or "GRADE" in rec_action_up:
                cnt_grade += 1
                alerts.append({
                    "timestamp": priced_at,
                    "alert_type": "GRADING_OPPORTUNITY",
                    "severity": "high",
                    "sku": sku,
                    "card_desc": card_desc,
                    "old_action": "RAW",
                    "new_action": rec_action or f"GRADE (+${net_gain:.2f} EV)",
                    "old_price": f"{raw_price:.2f}",
                    "new_price": f"{(raw_price + net_gain):.2f}",
                    "pct_change": f"{eff_roi:+.1f}%",
                    "net_gain": round(net_gain, 2),
                    "roi_pct": round(eff_roi, 1),
                    "reason": f"Net grading EV +${net_gain:.2f} ({eff_roi:.0f}% ROI)",
                })

        # 2. NEEDS_REVALUE
        if _is_truthy_flag(rec.get("Needs_Revalue")):
            cnt_reval += 1
            rev_reason = _clean_str(rec.get("Needs_Revalue_Reason")) or "Flagged for fresh market valuation"
            alerts.append({
                "timestamp": priced_at,
                "alert_type": "NEEDS_REVALUE",
                "severity": "warning",
                "sku": sku,
                "card_desc": card_desc,
                "old_action": rec_action or "N/A",
                "new_action": "REVALUE",
                "old_price": f"{raw_price:.2f}",
                "new_price": f"{rec_sale:.2f}" if rec_sale > 0 else f"{raw_price:.2f}",
                "pct_change": "0.0%",
                "reason": rev_reason,
            })

        # 3. PRICING_ANOMALY
        anom_reason = ""
        if _is_truthy_flag(rec.get("sold_stale_warning")) or _is_truthy_flag(v2_s.get("sold_stale_warning")):
            anom_reason = "Sold comps stale warning"
        elif _is_truthy_flag(rec.get("Pricing_Anomaly")):
            anom_reason = _clean_str(rec.get("Pricing_Anomaly_Reason")) or "Pricing anomaly flagged"
        elif is_graded and raw_price <= 0.0:
            anom_reason = "Graded slab missing baseline price"
        elif raw_price >= 5.0 and rec_sale > 0.0:
            ratio = rec_sale / raw_price
            if ratio >= 3.0 or ratio <= 0.35:
                anom_reason = f"Rec Sale (${rec_sale:.2f}) vs Raw (${raw_price:.2f}) mismatch ({ratio:.2f}x)"

        if anom_reason:
            cnt_anom += 1
            pct_diff = ((rec_sale - raw_price) / raw_price * 100.0) if (raw_price > 0 and rec_sale > 0) else 0.0
            alerts.append({
                "timestamp": priced_at,
                "alert_type": "PRICING_ANOMALY",
                "severity": "warning",
                "sku": sku,
                "card_desc": card_desc,
                "old_action": rec_action or "N/A",
                "new_action": "REVIEW PRICE",
                "old_price": f"{raw_price:.2f}",
                "new_price": f"{rec_sale:.2f}" if rec_sale > 0 else f"{raw_price:.2f}",
                "pct_change": f"{pct_diff:+.1f}%",
                "reason": anom_reason,
            })

    return {
        "alerts": alerts,
        "summary": {
            "total": len(alerts),
            "grading_opportunities": cnt_grade,
            "stale_or_needs_revalue": cnt_reval,
            "pricing_anomalies": cnt_anom,
        },
    }
