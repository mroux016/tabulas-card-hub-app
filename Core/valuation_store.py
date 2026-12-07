from __future__ import annotations

# ==============================================================================
# Core/valuation_store.py - VALUATION HISTORY, OVERRIDES & VALUES/COMPS STORE
# ==============================================================================
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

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
    return _cfg.get_live_base_dir() / "Data"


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
        seen.add(key)
        deduped.append(e)

    deduped.sort(key=lambda item: _clean_str(item.get("timestamp")))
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
        if not force and entries:
            last_entry = entries[-1]
            if _snapshot_dedup_key(last_entry) == _snapshot_dedup_key(entry):
                return dict(last_entry)
        entries.append(entry)
        entries.sort(key=lambda item: _clean_str(item.get("timestamp")))
        _write_json_dict(target, store)
    return dict(entry)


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
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    overrides_norm = _normalize_overrides_payload(overrides if overrides is not None else load_valuation_overrides())
    history_norm = _normalize_history_payload(history if history is not None else load_valuation_history())

    groups: dict[str, dict[str, Any]] = {}
    for rec in inventory_records or []:
        if not isinstance(rec, Mapping):
            continue
        card_key = build_values_card_key(rec)
        copy_entry = _build_copy_entry(rec, card_key, overrides_norm, history_norm)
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
    rows, _ = _group_inventory_cards(inventory_records, overrides=overrides, history=history)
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
