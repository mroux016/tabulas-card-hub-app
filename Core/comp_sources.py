from __future__ import annotations
# ==============================================================================
# Core/comp_sources.py - CONFIGURABLE COMP & VALUATION SOURCES REGISTRY
# ==============================================================================
import copy
import json
import re
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote_plus

import Core.config as _cfg
from Core.graded_cards import format_graded_badge, is_card_graded

__version__ = "0.25.0-beta.1"

COMP_SOURCES_FILENAME = "comp_sources.json"

DEFAULT_COMP_SOURCES: tuple[dict[str, Any], ...] = (
    {
        "id": "sportscardspro",
        "name": "SportsCardsPro",
        "base_url": "https://www.sportscardspro.com",
        "search_url_template": "https://www.sportscardspro.com/search-products?q={query}&type=prices",
        "enabled": True,
        "priority": 1,
        "supports_raw": True,
        "supports_graded": True,
        "source_type": "value",
        "notes": "Primary raw and graded price guide with completed sales tables.",
        "is_custom": False,
    },
    {
        "id": "130point",
        "name": "130point",
        "base_url": "https://130point.com",
        "search_url_template": "https://130point.com/sales/?search={query}",
        "enabled": True,
        "priority": 2,
        "supports_raw": True,
        "supports_graded": True,
        "source_type": "comp",
        "notes": "Verified best-offer and completed marketplace sales history.",
        "is_custom": False,
    },
    {
        "id": "ebay_sold",
        "name": "eBay Sold",
        "base_url": "https://www.ebay.com",
        "search_url_template": "https://www.ebay.com/sch/i.html?_nkw={query}&LH_Sold=1&LH_Complete=1",
        "enabled": True,
        "priority": 3,
        "supports_raw": True,
        "supports_graded": True,
        "source_type": "comp",
        "notes": "Completed and sold eBay listings for raw and slabbed cards.",
        "is_custom": False,
    },
    {
        "id": "psa_price_guide",
        "name": "PSA Price Guide",
        "base_url": "https://www.psacard.com/smrpriceguide",
        "search_url_template": "https://www.psacard.com/auctionprices/search?q={query}",
        "enabled": True,
        "priority": 4,
        "supports_raw": False,
        "supports_graded": True,
        "source_type": "value",
        "notes": "PSA Auction Prices Realized and SMR graded valuation guide.",
        "is_custom": False,
    },
    {
        "id": "card_ladder",
        "name": "Card Ladder",
        "base_url": "https://www.cardladder.com",
        "search_url_template": "https://app.cardladder.com/sales-history?q={query}",
        "enabled": True,
        "priority": 5,
        "supports_raw": True,
        "supports_graded": True,
        "source_type": "value",
        "notes": "Cross-platform sales history and market index.",
        "is_custom": False,
    },
    {
        "id": "pwcc_fanatics",
        "name": "PWCC / Fanatics Collect",
        "base_url": "https://www.fanaticscollect.com",
        "search_url_template": "https://www.fanaticscollect.com/marketplace?q={query}",
        "enabled": True,
        "priority": 6,
        "supports_raw": False,
        "supports_graded": True,
        "source_type": "comp",
        "notes": "Graded auction and marketplace comps via Fanatics Collect.",
        "is_custom": False,
    },
)

BUILTIN_COMP_SOURCE_IDS: frozenset[str] = frozenset(src["id"] for src in DEFAULT_COMP_SOURCES)

_VALID_SOURCE_TYPES = {"value", "comp"}


def _resolve_comp_sources_path(path: Optional[Path] = None) -> Path:
    if path is not None:
        return Path(path)
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    init_data = (Path(init_base) / "Data") if init_base is not None else None
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    if cfg_data is not None and init_data is not None and Path(cfg_data) != init_data:
        return Path(cfg_data) / COMP_SOURCES_FILENAME
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data" / COMP_SOURCES_FILENAME)


def _slugify_source_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")
    return slug or "custom_source"


def _normalize_source_record(raw: Mapping[str, Any], default_priority: int = 1) -> dict[str, Any]:
    src_id = str(raw.get("id") or "").strip().lower()
    name = str(raw.get("name") or "").strip()
    if not src_id:
        src_id = _slugify_source_id(name)
    base_url = str(raw.get("base_url") or "").strip()
    search_tpl = str(raw.get("search_url_template") or "").strip()
    source_type = str(raw.get("source_type") or "comp").strip().lower()
    if source_type not in _VALID_SOURCE_TYPES:
        source_type = "comp"

    is_builtin = src_id in BUILTIN_COMP_SOURCE_IDS
    is_custom = False if is_builtin else bool(raw.get("is_custom", True))

    try:
        priority = max(1, int(raw.get("priority", default_priority)))
    except Exception:
        priority = max(1, int(default_priority))

    return {
        "id": src_id,
        "name": name or src_id,
        "base_url": base_url,
        "search_url_template": search_tpl,
        "enabled": bool(raw.get("enabled", True)),
        "priority": priority,
        "supports_raw": bool(raw.get("supports_raw", True)),
        "supports_graded": bool(raw.get("supports_graded", True)),
        "source_type": source_type,
        "notes": str(raw.get("notes") or "").strip(),
        "is_custom": is_custom,
    }


def _default_sources_copy() -> list[dict[str, Any]]:
    return [copy.deepcopy(src) for src in DEFAULT_COMP_SOURCES]


def save_comp_sources(sources: list[dict[str, Any]], path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Atomically persists comp sources sorted by priority to `comp_sources.json`."""
    target = _resolve_comp_sources_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(sources or [], start=1):
        if not isinstance(item, Mapping):
            continue
        rec = _normalize_source_record(item, default_priority=idx)
        if rec["id"] in seen_ids:
            continue
        seen_ids.add(rec["id"])
        normalized.append(rec)

    normalized.sort(key=lambda s: (int(s.get("priority", 9999)), s["id"]))
    for idx, rec in enumerate(normalized, start=1):
        rec["priority"] = idx

    payload = json.dumps(normalized, indent=2, ensure_ascii=False)
    _cfg.atomic_write_text(target, payload, encoding="utf-8")
    return normalized


def load_comp_sources(path: Optional[Path] = None) -> list[dict[str, Any]]:
    """
    Loads comp sources from `comp_sources.json`.
    Seeds the 6 built-in sources atomically when the file does not exist.
    """
    target = _resolve_comp_sources_path(path)
    if not target.exists():
        return save_comp_sources(_default_sources_copy(), path=target)

    try:
        raw_text = target.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict) and isinstance(parsed.get("sources"), list):
            parsed = parsed["sources"]
        if not isinstance(parsed, list) or not parsed:
            return save_comp_sources(_default_sources_copy(), path=target)
        normalized = [
            _normalize_source_record(item, default_priority=idx)
            for idx, item in enumerate(parsed, start=1)
            if isinstance(item, Mapping)
        ]
        if not normalized:
            return save_comp_sources(_default_sources_copy(), path=target)
        normalized.sort(key=lambda s: (int(s.get("priority", 9999)), s["id"]))
        return normalized
    except Exception:
        return save_comp_sources(_default_sources_copy(), path=target)


def add_comp_source(source: dict[str, Any], path: Optional[Path] = None) -> dict[str, Any]:
    """Adds a new custom comp source and saves atomically."""
    if not isinstance(source, Mapping):
        raise ValueError("source must be a mapping")
    name = str(source.get("name") or "").strip()
    if not name:
        raise ValueError("Comp source 'name' is required")
    search_tpl = str(source.get("search_url_template") or "").strip()
    base_url = str(source.get("base_url") or "").strip()
    if not search_tpl and not base_url:
        raise ValueError("Comp source requires 'search_url_template' or 'base_url'")

    existing = load_comp_sources(path=path)
    existing_ids = {s["id"] for s in existing}

    raw_id = str(source.get("id") or "").strip().lower()
    src_id = raw_id or _slugify_source_id(name)
    if src_id in existing_ids:
        raise ValueError(f"Comp source id '{src_id}' already exists")

    next_priority = max((int(s.get("priority", 0)) for s in existing), default=0) + 1
    candidate = dict(source)
    candidate["id"] = src_id
    candidate["is_custom"] = True
    candidate.setdefault("priority", next_priority)
    rec = _normalize_source_record(candidate, default_priority=next_priority)
    rec["is_custom"] = True

    saved = save_comp_sources(existing + [rec], path=path)
    for item in saved:
        if item["id"] == rec["id"]:
            return item
    return rec


def update_comp_source(
    source_id: str,
    updates: dict[str, Any],
    path: Optional[Path] = None,
) -> dict[str, Any]:
    """Updates fields on an existing comp source by `source_id` and saves atomically."""
    sid = str(source_id or "").strip().lower()
    if not sid:
        raise ValueError("source_id is required")
    if not isinstance(updates, Mapping):
        raise ValueError("updates must be a mapping")

    sources = load_comp_sources(path=path)
    found_idx = -1
    for idx, src in enumerate(sources):
        if src["id"] == sid:
            found_idx = idx
            break
    if found_idx < 0:
        raise ValueError(f"Comp source '{sid}' not found")

    merged = dict(sources[found_idx])
    protected_keys = {"id", "is_custom"}
    for k, v in updates.items():
        if k in protected_keys:
            continue
        merged[k] = v

    sources[found_idx] = _normalize_source_record(merged, default_priority=merged.get("priority", found_idx + 1))
    saved = save_comp_sources(sources, path=path)
    for item in saved:
        if item["id"] == sid:
            return item
    return sources[found_idx]


def delete_comp_source(source_id: str, path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Deletes a custom comp source. Raises ValueError for built-in or unknown sources."""
    sid = str(source_id or "").strip().lower()
    if not sid:
        raise ValueError("source_id is required")
    if sid in BUILTIN_COMP_SOURCE_IDS:
        raise ValueError(f"Cannot delete built-in comp source '{sid}'")

    sources = load_comp_sources(path=path)
    target_src = next((s for s in sources if s["id"] == sid), None)
    if target_src is None:
        raise ValueError(f"Comp source '{sid}' not found")
    if not target_src.get("is_custom", False):
        raise ValueError(f"Cannot delete built-in comp source '{sid}'")

    remaining = [s for s in sources if s["id"] != sid]
    return save_comp_sources(remaining, path=path)


def reorder_comp_sources(ordered_ids: list[str], path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Reorders comp sources according to `ordered_ids` and reassigns sequential priorities."""
    sources = load_comp_sources(path=path)
    by_id = {s["id"]: s for s in sources}

    reordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in ordered_ids or []:
        sid = str(raw_id or "").strip().lower()
        if sid in by_id and sid not in seen:
            reordered.append(dict(by_id[sid]))
            seen.add(sid)

    for src in sources:
        if src["id"] not in seen:
            reordered.append(dict(src))
            seen.add(src["id"])

    for idx, src in enumerate(reordered, start=1):
        src["priority"] = idx

    return save_comp_sources(reordered, path=path)


def reset_default_comp_sources(path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Resets `comp_sources.json` back to the 6 default built-in sources."""
    return save_comp_sources(_default_sources_copy(), path=path)


def _card_field(card: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        val = card.get(key)
        if val is not None:
            s = str(val).strip()
            if s and s.lower() not in ("nan", "none", "<na>"):
                return s
    return ""


def build_source_search_url(source: Mapping[str, Any], card: Mapping[str, Any]) -> str:
    """
    Substitutes `{query}`, `{set}`, `{subset}`, `{card_number}`, `{player}`,
    `{parallel}`, and `{grade}` into `source['search_url_template']` using `quote_plus`.
    """
    template = str(source.get("search_url_template") or "").strip()
    if not template:
        return str(source.get("base_url") or "").strip()

    set_val = _card_field(card, "Set", "set")
    subset_val = _card_field(card, "Subset", "subset")
    parallel_val = _card_field(card, "Parallel", "parallel")
    card_num_val = _card_field(card, "Card Number", "Card_Number", "card_number").lstrip("#")
    player_val = _card_field(card, "Player", "player")
    print_run_val = _cfg.format_print_run(_card_field(card, "Print Run", "Print_Run", "print_run"))

    grade_val = _card_field(card, "grade", "Grade")
    if not grade_val and is_card_graded(card):
        grade_val = format_graded_badge(card)

    query_parts: list[str] = []
    if set_val:
        query_parts.append(set_val)
    if subset_val and subset_val.lower() not in ("base", "base set"):
        query_parts.append(subset_val)
    if parallel_val and parallel_val.lower() not in ("base", "base set", subset_val.lower()):
        query_parts.append(parallel_val)
    if card_num_val:
        query_parts.append(f"#{card_num_val}")
    if player_val:
        query_parts.append(player_val)
    if print_run_val:
        query_parts.append(f"/{print_run_val}")
    if grade_val:
        query_parts.append(grade_val)

    query_val = re.sub(r"\s+", " ", " ".join(query_parts)).strip()

    substitutions = {
        "{query}": quote_plus(query_val),
        "{set}": quote_plus(set_val),
        "{subset}": quote_plus(subset_val),
        "{card_number}": quote_plus(card_num_val),
        "{player}": quote_plus(player_val),
        "{parallel}": quote_plus(parallel_val),
        "{grade}": quote_plus(grade_val),
    }
    url = template
    for placeholder, encoded in substitutions.items():
        if placeholder in url:
            url = url.replace(placeholder, encoded)
    return url


def _is_valid_http_url(url: Any) -> str:
    s = str(url or "").strip()
    if s.lower().startswith(("http://", "https://")):
        return s
    return ""


def _to_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip().replace("$", "").replace(",", "")
    if not s or s.lower() in ("nan", "none", "<na>", "null"):
        return None
    try:
        num = float(s)
    except (TypeError, ValueError):
        return None
    if num != num:
        return None
    return round(num, 2)


def _normalize_source_quotes_map(raw_quotes: Any) -> dict[str, dict[str, Any]]:
    """Normalizes `provenance['source_quotes']` whether passed as a dict or list of dicts."""
    result: dict[str, dict[str, Any]] = {}
    if isinstance(raw_quotes, Mapping):
        for key, val in raw_quotes.items():
            if not isinstance(val, Mapping):
                continue
            sid = str(val.get("source_id") or val.get("id") or key or "").strip().lower()
            if sid:
                result[sid] = dict(val)
            sname = str(val.get("source_name") or val.get("name") or "").strip().lower()
            if sname and sname not in result:
                result[sname] = dict(val)
    elif isinstance(raw_quotes, list):
        for item in raw_quotes:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("source_id") or item.get("id") or "").strip().lower()
            sname = str(item.get("source_name") or item.get("name") or "").strip().lower()
            key = sid or _slugify_source_id(sname)
            if key:
                result[key] = dict(item)
            if sname and sname not in result:
                result[sname] = dict(item)
    return result


def enrich_source_links_with_quotes(
    sources: Optional[list[dict[str, Any]]],
    card: Mapping[str, Any],
    provenance: Optional[Mapping[str, Any]] = None,
    fallback_card_url: str = "",
) -> list[dict[str, Any]]:
    """
    Enriches enabled comp/value sources with inline per-source quotes and direct URLs
    from `provenance` (and `fallback_card_url` for SportsCardsPro when available).
    """
    if sources is None:
        source_list = load_comp_sources()
    else:
        source_list = [dict(s) for s in sources if isinstance(s, Mapping)]

    enabled_sources = [s for s in source_list if bool(s.get("enabled", True))]
    enabled_sources.sort(
        key=lambda s: (
            int(s.get("priority", 9999) or 9999),
            str(s.get("id") or "").strip().lower(),
        )
    )

    prov = provenance if isinstance(provenance, Mapping) else {}
    quotes_map = _normalize_source_quotes_map(prov.get("source_quotes"))
    valid_fallback_url = _is_valid_http_url(fallback_card_url)

    val_source_str = _card_field(card, "Valuation_Source", "value_source", "valuation_source").lower()
    is_scp_card_source = any(tok in val_source_str for tok in ("sportscardspro", "scp", "median comp"))

    enriched: list[dict[str, Any]] = []
    for src in enabled_sources:
        src_id = str(src.get("id") or "").strip().lower()
        src_name = str(src.get("name") or src_id).strip()
        src_type = str(src.get("source_type") or "comp").strip().lower()
        search_url = build_source_search_url(src, card)

        quote = quotes_map.get(src_id) or quotes_map.get(src_name.lower())
        direct_url = _is_valid_http_url(quote.get("direct_url")) if quote else ""
        raw_val = _to_float_or_none(quote.get("raw_value")) if quote else None
        psa_val = _to_float_or_none(quote.get("psa_value")) if quote else None
        bgs_val = _to_float_or_none(quote.get("bgs_value")) if quote else None
        fetched_at = str(quote.get("fetched_at") or "").strip() if quote else ""
        match_kind = str(quote.get("match_kind") or "").strip() if quote else ""
        try:
            comp_count = int(quote.get("comp_count") or 0) if quote else 0
        except (TypeError, ValueError):
            comp_count = 0

        if src_id == "sportscardspro":
            if not direct_url and valid_fallback_url:
                direct_url = valid_fallback_url
            if quote is None and valid_fallback_url and is_scp_card_source:
                raw_val = _to_float_or_none(card.get("Raw_Price") or card.get("raw_value"))
                psa_10 = _to_float_or_none(card.get("PSA_10_Price"))
                psa_9 = _to_float_or_none(card.get("PSA_9_Price"))
                est_psa = _to_float_or_none(card.get("Est_Graded_PSA") or card.get("psa_value"))
                psa_val = psa_10 if psa_10 is not None else (est_psa if est_psa is not None else psa_9)
                bgs_val = _to_float_or_none(
                    card.get("BGS_9_5_Price") or card.get("Est_Graded_BGS") or card.get("bgs_value")
                )

        effective_url = direct_url or search_url
        has_direct_quote = bool(
            direct_url or raw_val is not None or psa_val is not None or bgs_val is not None
        )

        enriched.append(
            {
                "id": src_id,
                "name": src_name,
                "source_type": src_type,
                "search_url": search_url,
                "direct_url": direct_url,
                "effective_url": effective_url,
                "url": effective_url,
                "has_direct_quote": has_direct_quote,
                "raw_value": raw_val,
                "psa_value": psa_val,
                "bgs_value": bgs_val,
                "fetched_at": fetched_at,
                "match_kind": match_kind,
                "comp_count": comp_count,
                "supports_raw": bool(src.get("supports_raw", True)),
                "supports_graded": bool(src.get("supports_graded", True)),
            }
        )

    return enriched
