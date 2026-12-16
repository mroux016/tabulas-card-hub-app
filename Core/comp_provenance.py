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


def normalize_comp_url(url: Any) -> str:
    """Normalizes a comp URL by stripping whitespace, query params, fragments, and trailing slash."""
    s = _clean_str(url)
    if not s:
        return ""
    s = s.split("#", 1)[0].split("?", 1)[0].strip().rstrip("/")
    return s


def canonical_comp_url_key(url: Any) -> str:
    """
    Returns a canonical lowercased comparison key for a SportsCardsPro URL or
    `<set_slug>/<card_slug>` path so full URLs, http/https, www/non-www,
    trailing slashes, query strings, and bare slug paths all match identically.
    """
    s = normalize_comp_url(url).lower()
    if not s:
        return ""
    if "/game/" in s:
        tail = s.split("/game/", 1)[-1].strip("/")
        parts = [p for p in tail.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
        return tail
    if s.startswith("https://"):
        s = s[len("https://"):]
    elif s.startswith("http://"):
        s = s[len("http://"):]
    if s.startswith("www."):
        s = s[4:]
    return s.strip("/")


def _normalize_rejected_urls(raw_urls: Any) -> list[str]:
    if not isinstance(raw_urls, (list, tuple, set)):
        return []
    out: list[str] = []
    seen_keys: set[str] = set()
    for item in raw_urls:
        clean_u = normalize_comp_url(item)
        canon_k = canonical_comp_url_key(clean_u)
        if not clean_u or not canon_k or canon_k in seen_keys:
            continue
        seen_keys.add(canon_k)
        out.append(clean_u)
    return out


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
    if num != num or num == float("inf") or num == float("-inf"):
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
    """Resolves `comp_provenance.json` under live `DATA_DIR` (or custom path)."""
    if path is not None:
        return Path(path)
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    init_data = (Path(init_base) / "Data") if init_base is not None else None
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    if cfg_data is not None and init_data is not None and Path(cfg_data) != init_data:
        return Path(cfg_data) / "comp_provenance.json"
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data" / "comp_provenance.json")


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
        rejected_clean = _normalize_rejected_urls(entry.get("rejected_urls"))
        pinned_clean = normalize_comp_url(entry.get("pinned_url"))
        by_comp_key[norm_ck] = {
            "comp_key": norm_ck,
            "card_key": card_key,
            "updated_at": _clean_str(entry.get("updated_at")) or _now_iso(),
            "matched_title": _clean_str(entry.get("matched_title")),
            "direct_url": _clean_str(entry.get("direct_url")),
            "match_kind": _clean_str(entry.get("match_kind")),
            "comps_used": comps_clean,
            "source_quotes": quotes_clean,
            "rejected_urls": rejected_clean,
            "pinned_url": pinned_clean,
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
    rejected_urls: Optional[list[str]] = None,
    pinned_url: Optional[str] = None,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Atomically upserts provenance (individual sold comps + per-source quotes) for `comp_key`.
    Merges `source_quotes` with any previously stored quotes for other sources while
    replacing quotes for the updated source_id(s), and preserves `rejected_urls` & `pinned_url`.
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
        resolved_rejected = (
            _normalize_rejected_urls(rejected_urls)
            if rejected_urls is not None
            else _normalize_rejected_urls(existing.get("rejected_urls"))
        )
        resolved_pinned = (
            normalize_comp_url(pinned_url)
            if pinned_url is not None
            else normalize_comp_url(existing.get("pinned_url"))
        )

        entry: dict[str, Any] = {
            "comp_key": norm_ck,
            "card_key": resolved_card_key,
            "updated_at": _now_iso(),
            "matched_title": resolved_title,
            "direct_url": resolved_url,
            "match_kind": resolved_kind,
            "comps_used": new_comps,
            "source_quotes": merged_quotes,
            "rejected_urls": resolved_rejected,
            "pinned_url": resolved_pinned,
        }

        store["by_comp_key"][norm_ck] = entry
        if resolved_card_key:
            store["card_key_index"][resolved_card_key] = norm_ck

        _write_json_dict(target, store)
    return {
        **entry,
        "comps_used": [dict(c) for c in entry["comps_used"]],
        "source_quotes": {k: dict(v) for k, v in entry["source_quotes"].items()},
        "rejected_urls": list(entry["rejected_urls"]),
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
        "rejected_urls": list(entry.get("rejected_urls") or []),
        "pinned_url": normalize_comp_url(entry.get("pinned_url")),
    }


def _ensure_entry(store: dict[str, Any], norm_ck: str, card_key: str = "") -> dict[str, Any]:
    existing = store["by_comp_key"].get(norm_ck)
    if existing is None:
        existing = {
            "comp_key": norm_ck,
            "card_key": _clean_str(card_key),
            "updated_at": _now_iso(),
            "matched_title": "",
            "direct_url": "",
            "match_kind": "",
            "comps_used": [],
            "source_quotes": {},
            "rejected_urls": [],
            "pinned_url": "",
        }
        store["by_comp_key"][norm_ck] = existing
    elif card_key and not _clean_str(existing.get("card_key")):
        existing["card_key"] = _clean_str(card_key)
    if existing.get("card_key"):
        store["card_key_index"][existing["card_key"]] = norm_ck
    return existing


def add_rejected_comp_url(
    comp_key: str,
    url: str,
    *,
    card_key: str = "",
    path: Optional[Path | str] = None,
) -> list[str]:
    """Atomically appends `url` (deduplicated by canonical slug/path key) to `rejected_urls`."""
    norm_ck = _clean_str(comp_key)
    if not norm_ck:
        raise ValueError("comp_key must be a non-empty string")
    clean_u = normalize_comp_url(url)
    if not clean_u:
        return get_rejected_comp_urls(norm_ck, card_key=card_key, path=path)

    target = resolve_comp_provenance_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        entry = _ensure_entry(store, norm_ck, card_key=card_key)
        merged = _normalize_rejected_urls(list(entry.get("rejected_urls") or []) + [clean_u])
        entry["rejected_urls"] = merged
        entry["updated_at"] = _now_iso()
        _write_json_dict(target, store)
    return list(merged)


def get_rejected_comp_urls(
    comp_key: str = "",
    *,
    card_key: str = "",
    data: Optional[dict[str, Any]] = None,
    path: Optional[Path | str] = None,
) -> list[str]:
    """Returns the persisted `rejected_urls` list for `comp_key` (with `card_key` fallback)."""
    entry = get_card_provenance(comp_key, card_key=card_key, data=data, path=path)
    if not entry:
        return []
    return list(entry.get("rejected_urls") or [])


def clear_rejected_comp_urls(
    comp_key: str,
    *,
    path: Optional[Path | str] = None,
) -> bool:
    """Clears all `rejected_urls` for `comp_key`."""
    norm_ck = _clean_str(comp_key)
    if not norm_ck:
        return False
    target = resolve_comp_provenance_path(path)
    if not target.exists():
        return False
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        entry = store["by_comp_key"].get(norm_ck)
        if not entry or not entry.get("rejected_urls"):
            return False
        entry["rejected_urls"] = []
        entry["updated_at"] = _now_iso()
        _write_json_dict(target, store)
    return True


def set_pinned_comp_url(
    comp_key: str,
    url: str,
    *,
    card_key: str = "",
    path: Optional[Path | str] = None,
) -> str:
    """Atomically persists `pinned_url` for `comp_key` and removes it from `rejected_urls` if present."""
    norm_ck = _clean_str(comp_key)
    if not norm_ck:
        raise ValueError("comp_key must be a non-empty string")
    clean_u = normalize_comp_url(url)
    if not clean_u:
        raise ValueError("url must be a non-empty string")
    pin_key = canonical_comp_url_key(clean_u)

    target = resolve_comp_provenance_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        entry = _ensure_entry(store, norm_ck, card_key=card_key)
        entry["pinned_url"] = clean_u
        entry["rejected_urls"] = [
            u for u in (entry.get("rejected_urls") or [])
            if canonical_comp_url_key(u) != pin_key
        ]
        entry["updated_at"] = _now_iso()
        _write_json_dict(target, store)
    return clean_u


def get_pinned_comp_url(
    comp_key: str = "",
    *,
    card_key: str = "",
    data: Optional[dict[str, Any]] = None,
    path: Optional[Path | str] = None,
) -> str:
    """Returns the persisted `pinned_url` for `comp_key` (or empty string if unpinned)."""
    entry = get_card_provenance(comp_key, card_key=card_key, data=data, path=path)
    if not entry:
        return ""
    return normalize_comp_url(entry.get("pinned_url"))


def clear_pinned_comp_url(
    comp_key: str,
    *,
    path: Optional[Path | str] = None,
) -> bool:
    """Clears `pinned_url` for `comp_key`."""
    norm_ck = _clean_str(comp_key)
    if not norm_ck:
        return False
    target = resolve_comp_provenance_path(path)
    if not target.exists():
        return False
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        entry = store["by_comp_key"].get(norm_ck)
        if not entry or not entry.get("pinned_url"):
            return False
        entry["pinned_url"] = ""
        entry["updated_at"] = _now_iso()
        _write_json_dict(target, store)
    return True


def clear_card_active_provenance(
    comp_key: str,
    *,
    clear_pin: bool = True,
    add_rejected_url: str = "",
    card_key: str = "",
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Clears active quote/comps/match fields (`matched_title`, `direct_url`, `match_kind`,
    `comps_used`, `source_quotes`) for `comp_key`. Optionally clears `pinned_url` and/or
    appends `add_rejected_url` to `rejected_urls`. Preserves the entry if `pinned_url` or
    `rejected_urls` remain non-empty; otherwise removes the entry cleanly.
    """
    norm_ck = _clean_str(comp_key)
    if not norm_ck:
        return {"cleared": False, "rejected_urls": [], "pinned_url": ""}
    rej_u = normalize_comp_url(add_rejected_url)
    target = resolve_comp_provenance_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_store(_read_json_dict(target))
        entry = store["by_comp_key"].get(norm_ck)
        if entry is None and not rej_u:
            return {"cleared": False, "rejected_urls": [], "pinned_url": ""}
        if entry is None:
            entry = _ensure_entry(store, norm_ck, card_key=card_key)
        elif card_key and not _clean_str(entry.get("card_key")):
            entry["card_key"] = _clean_str(card_key)
            store["card_key_index"][entry["card_key"]] = norm_ck

        entry["matched_title"] = ""
        entry["direct_url"] = ""
        entry["match_kind"] = ""
        entry["comps_used"] = []
        entry["source_quotes"] = {}
        if clear_pin:
            entry["pinned_url"] = ""
        if rej_u:
            entry["rejected_urls"] = _normalize_rejected_urls(list(entry.get("rejected_urls") or []) + [rej_u])
        entry["updated_at"] = _now_iso()

        rem_rejected = list(entry.get("rejected_urls") or [])
        rem_pin = normalize_comp_url(entry.get("pinned_url"))
        if not rem_rejected and not rem_pin:
            store["by_comp_key"].pop(norm_ck, None)
            store["card_key_index"] = {
                ck_card: mapped_ck
                for ck_card, mapped_ck in store["card_key_index"].items()
                if mapped_ck in store["by_comp_key"]
            }
        _write_json_dict(target, store)
    return {"cleared": True, "rejected_urls": rem_rejected, "pinned_url": rem_pin}


def prune_comp_provenance(
    valid_comp_keys: set[str] | list[str],
    *,
    path: Optional[Path | str] = None,
) -> int:
    """
    Removes provenance entries whose `comp_key` is not in `valid_comp_keys`, while
    preserving any entry that has `pinned_url` or `rejected_urls` set so user pins
    and match-rejection blocklists are never wiped by a purge.
    Returns the number of fully removed entries.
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
        dirty = False
        for ck in old_keys:
            if ck not in valid_set:
                entry = store["by_comp_key"].get(ck) or {}
                has_pin = bool(normalize_comp_url(entry.get("pinned_url")))
                has_rejected = bool(entry.get("rejected_urls"))
                if has_pin:
                    continue
                if has_rejected:
                    if (
                        entry.get("matched_title")
                        or entry.get("direct_url")
                        or entry.get("match_kind")
                        or entry.get("comps_used")
                        or entry.get("source_quotes")
                    ):
                        entry["matched_title"] = ""
                        entry["direct_url"] = ""
                        entry["match_kind"] = ""
                        entry["comps_used"] = []
                        entry["source_quotes"] = {}
                        entry["updated_at"] = _now_iso()
                        dirty = True
                    continue
                store["by_comp_key"].pop(ck, None)
                removed += 1
                dirty = True

        if dirty:
            store["card_key_index"] = {
                ck_card: mapped_ck
                for ck_card, mapped_ck in store["card_key_index"].items()
                if mapped_ck in store["by_comp_key"]
            }
            _write_json_dict(target, store)
    return removed
