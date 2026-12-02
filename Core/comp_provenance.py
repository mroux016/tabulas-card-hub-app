from __future__ import annotations

# ==============================================================================
# Core/comp_provenance.py - ATOMIC COMP PROVENANCE & SOURCE QUOTES STORE
# ==============================================================================
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import Core.config as _cfg

__version__ = "0.27.0-sprint-a"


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
    if num != num:  # NaN check
        return None
    return round(num, 2)


def _to_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        try:
            return int(float(str(val).strip()))
        except Exception:
            return default


def resolve_comp_provenance_path(path: Optional[Path | str] = None) -> Path:
    """Resolves `comp_provenance.json` under `Core.config.DATA_DIR` (or custom path)."""
    if path is not None:
        return Path(path)
    return Path(_cfg.DATA_DIR) / "comp_provenance.json"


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


def _normalize_comp_item(item: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    if not isinstance(item, Mapping):
        return None
    price = _to_float_or_none(item.get("price"))
    if price is None or price <= 0.0:
        return None
    return {
        "title": _clean_str(item.get("title")),
        "price": price,
        "date": _clean_str(item.get("date")),
        "grade_bucket": _clean_str(item.get("grade_bucket") or item.get("bucket")) or "Raw",
        "url": _clean_str(item.get("url")),
        "source": _clean_str(item.get("source")) or "SportsCardsPro",
    }


def _normalize_source_quote(source_id_hint: str, raw_quote: Mapping[str, Any]) -> Optional[tuple[str, dict[str, Any]]]:
    if not isinstance(raw_quote, Mapping):
        return None
    sid = _clean_str(raw_quote.get("source_id") or source_id_hint).lower()
    if not sid:
        return None
    return sid, {
        "source_id": sid,
        "source_name": _clean_str(raw_quote.get("source_name") or raw_quote.get("name")) or sid,
        "raw_value": _to_float_or_none(raw_quote.get("raw_value")),
        "psa_value": _to_float_or_none(raw_quote.get("psa_value")),
        "bgs_value": _to_float_or_none(raw_quote.get("bgs_value")),
        "direct_url": _clean_str(raw_quote.get("direct_url") or raw_quote.get("url")),
        "fetched_at": _clean_str(raw_quote.get("fetched_at") or raw_quote.get("updated_at")) or _now_iso(),
        "match_kind": _clean_str(raw_quote.get("match_kind")),
        "comp_count": max(0, _to_int(raw_quote.get("comp_count"), 0)),
    }


def _normalize_source_quotes(
    source_quotes: dict[str, Any] | list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if isinstance(source_quotes, Mapping):
        for k, v in source_quotes.items():
            norm = _normalize_source_quote(_clean_str(k), v)
            if norm is not None:
                out[norm[0]] = norm[1]
    elif isinstance(source_quotes, list):
        for item in source_quotes:
            if not isinstance(item, Mapping):
                continue
            sid_hint = _clean_str(item.get("source_id") or item.get("id"))
            norm = _normalize_source_quote(sid_hint, item)
            if norm is not None:
                out[norm[0]] = norm[1]
    return out


def _normalize_store(raw: dict[str, Any]) -> dict[str, Any]:
    by_ck_raw = raw.get("by_comp_key") if isinstance(raw.get("by_comp_key"), dict) else {}
    ck_idx_raw = raw.get("card_key_index") if isinstance(raw.get("card_key_index"), dict) else {}

    by_comp_key: dict[str, dict[str, Any]] = {}
    card_key_index: dict[str, str] = {}

    for ck, entry in by_ck_raw.items():
        norm_ck = _clean_str(ck)
        if not norm_ck or not isinstance(entry, dict):
            continue
        comps_clean = [
            c for c in (_normalize_comp_item(x) for x in (entry.get("comps_used") or []))
            if c is not None
        ]
        quotes_clean = _normalize_source_quotes(entry.get("source_quotes"))
        card_key = _clean_str(entry.get("card_key"))
        by_comp_key[norm_ck] = {
            "comp_key": norm_ck,
            "card_key": card_key,
            "updated_at": _clean_str(entry.get("updated_at")) or _now_iso(),
            "matched_title": _clean_str(entry.get("matched_title")),
            "direct_url": _clean_str(entry.get("direct_url")),
            "match_kind": _clean_str(entry.get("match_kind")),
            "comps_used": comps_clean,
            "source_quotes": quotes_clean,
        }
        if card_key:
            card_key_index[card_key] = norm_ck

    for ck_card, target_ck in ck_idx_raw.items():
        norm_card = _clean_str(ck_card)
        norm_target = _clean_str(target_ck)
        if norm_card and norm_target and norm_target in by_comp_key:
            card_key_index[norm_card] = norm_target

    return {
        "version": int(raw.get("version", 1) or 1),
        "by_comp_key": by_comp_key,
        "card_key_index": card_key_index,
    }


def load_comp_provenance(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads `comp_provenance.json` (or custom path), returning the normalized store dict."""
    target = resolve_comp_provenance_path(path)
    return _normalize_store(_read_json_dict(target))


def save_comp_provenance(
    data: dict[str, Any],
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Atomically saves normalized `comp_provenance.json` under an interprocess lock."""
    target = resolve_comp_provenance_path(path)
    normalized = _normalize_store(data if isinstance(data, dict) else {})
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        _write_json_dict(target, normalized)
    return normalized


def upsert_card_provenance(
    comp_key: str,
    source_quotes: dict[str, Any] | list[dict[str, Any]],
    comps_used: list[dict[str, Any]],
    *,
    card_key: str = "",
    matched_title: str = "",
    direct_url: str = "",
    match_kind: str = "",
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Atomically upserts provenance (individual sold comps + per-source quotes) for `comp_key`.
    Merges `source_quotes` with any previously stored quotes for other sources while
    replacing quotes for the updated source_id(s).
    """
    norm_ck = _clean_str(comp_key)
    if not norm_ck:
        raise ValueError("comp_key must be a non-empty string")

    norm_card_key = _clean_str(card_key)
    new_quotes = _normalize_source_quotes(source_quotes)
    new_comps = [
        c for c in (_normalize_comp_item(x) for x in (comps_used or []))
        if c is not None
    ]

    target = resolve_comp_provenance_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        existing = store["by_comp_key"].get(norm_ck) or {}

        merged_quotes = dict(existing.get("source_quotes") or {})
        merged_quotes.update(new_quotes)

        resolved_card_key = norm_card_key or _clean_str(existing.get("card_key"))
        resolved_title = _clean_str(matched_title) or _clean_str(existing.get("matched_title"))
        resolved_url = _clean_str(direct_url) or _clean_str(existing.get("direct_url"))
        resolved_kind = _clean_str(match_kind) or _clean_str(existing.get("match_kind"))

        entry: dict[str, Any] = {
            "comp_key": norm_ck,
            "card_key": resolved_card_key,
            "updated_at": _now_iso(),
            "matched_title": resolved_title,
            "direct_url": resolved_url,
            "match_kind": resolved_kind,
            "comps_used": new_comps,
            "source_quotes": merged_quotes,
        }

        store["by_comp_key"][norm_ck] = entry
        if resolved_card_key:
            store["card_key_index"][resolved_card_key] = norm_ck

        _write_json_dict(target, store)
    return {
        **entry,
        "comps_used": [dict(c) for c in entry["comps_used"]],
        "source_quotes": {k: dict(v) for k, v in entry["source_quotes"].items()},
    }


def get_card_provenance(
    comp_key: str = "",
    *,
    card_key: str = "",
    data: Optional[dict[str, Any]] = None,
    path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """
    Retrieves stored provenance for `comp_key`, falling back to `card_key` lookup
    via `card_key_index` when `comp_key` misses.
    """
    store = _normalize_store(data) if isinstance(data, dict) else load_comp_provenance(path=path)
    by_ck = store["by_comp_key"]
    ck_idx = store["card_key_index"]

    norm_ck = _clean_str(comp_key)
    entry = by_ck.get(norm_ck) if norm_ck else None

    if entry is None:
        norm_card = _clean_str(card_key)
        if norm_card:
            mapped_ck = ck_idx.get(norm_card)
            if mapped_ck:
                entry = by_ck.get(mapped_ck)
            if entry is None:
                for cand in by_ck.values():
                    if _clean_str(cand.get("card_key")) == norm_card:
                        entry = cand
                        break

    if entry is None:
        return None
    return {
        **entry,
        "comps_used": [dict(c) for c in entry.get("comps_used") or []],
        "source_quotes": {k: dict(v) for k, v in (entry.get("source_quotes") or {}).items()},
    }


def prune_comp_provenance(
    valid_comp_keys: set[str] | list[str],
    *,
    path: Optional[Path | str] = None,
) -> int:
    """
    Removes provenance entries whose `comp_key` is not in `valid_comp_keys`.
    Returns the number of removed entries.
    """
    valid_set = {_clean_str(k) for k in (valid_comp_keys or []) if _clean_str(k)}
    target = resolve_comp_provenance_path(path)
    if not target.exists():
        return 0

    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        old_keys = list(store["by_comp_key"].keys())
        removed = 0
        for ck in old_keys:
            if ck not in valid_set:
                store["by_comp_key"].pop(ck, None)
                removed += 1

        if removed > 0:
            store["card_key_index"] = {
                ck_card: mapped_ck
                for ck_card, mapped_ck in store["card_key_index"].items()
                if mapped_ck in store["by_comp_key"]
            }
            _write_json_dict(target, store)
    return removed
