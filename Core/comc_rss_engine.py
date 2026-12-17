from __future__ import annotations

"""
Core/comc_rss_engine.py — COMC RSS Level-1 Checklist Pricing Engine.

Consumes public COMC `SearchFeed.rss` XML politely (respecting `<ttl>` >= 60 min
cooldowns and >= 2.5s delay between live HTTP requests), backs out 2026 COMC
Simplified Shipping Mode embedded fees (`$0.50` raw / `$1.00` thick-relic-jumbo /
`$2.00` graded slab), separates `RAW_NM_MT`, `RAW_EX_NM`, and `GRADED` condition
buckets, and stores incremental checklist floor caches in SQLite
(`Cache/System/valuation_cache.sqlite3`, WAL mode) for <1ms lookup and empirical
`Base_tier` / `Play_idx` `IVal` calibration.

Never writes volatile COMC prices into `Master_Checklist.csv` and never requires
or stores COMC user login credentials.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import html
import math
import os
from pathlib import Path
import re
import statistics
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

import requests

import Core.config as _cfg
from Core.graded_cards import is_card_graded
from Core.pricing_policy import DEFAULT_PRICING_POLICY, load_pricing_policy
import Core.valuation_store as _valuation_store

__version__ = "0.30.0-beta.4"

DEFAULT_COMC_TTL_MINUTES = 60
DEFAULT_COMC_DELAY_SECONDS = 2.5
DEFAULT_COMC_MAX_AGE_DAYS = 30

_COMC_SPORT_IDS: dict[str, str] = {
    "baseball": "1",
    "basketball": "2",
    "football": "3",
    "hockey": "4",
    "golf": "5",
    "racing": "6",
    "non-sports": "7",
    "nonsports": "7",
    "wrestling": "8",
    "soccer": "9",
    "multisport": "10",
    "multi-sport": "10",
    "mma": "11",
    "tennis": "12",
    "gaming": "13",
}

_THICK_RELIC_RE = re.compile(
    r"\b(?:relic|relics|patch|memorabilia|mem|jersey|bat\s+relic|swatch|booklet|framed|jumbo|oversized|boxloader|rip\s+card|thick)\b",
    re.IGNORECASE,
)
_GRADED_LINK_RE = re.compile(r"/graded/", re.IGNORECASE)
_GRADED_TITLE_RE = re.compile(
    r"(?:\[\s*(?:PSA|BGS|SGC|CGC|CSG|BVG)\b|\b(?:PSA|BGS|SGC|CGC|CSG|BVG)\s*(?:GEM\s*(?:MT|MINT)\s*|MINT\s*|PRISTINE\s*)?(?:10|9\.5|9|8\.5|8|7\.5|7|6|5|4|3|2|1|AUTH(?:ENTIC)?)\b)",
    re.IGNORECASE,
)
_EX_NM_LINK_RE = re.compile(r"/ungraded/comc/(?:ex-nm|vg|gd|good|fair|poor)\b", re.IGNORECASE)
_EX_NM_TITLE_RE = re.compile(
    r"\[\s*(?:EX\s*(?:to|-)\s*NM|VG(?:\s*(?:to|-)\s*EX)?|GD|Good|Fair|Poor)[^\]]*\]",
    re.IGNORECASE,
)
_TRAILING_ATTR_SEGMENT_RE = re.compile(
    r"^(?:RC|SP|SSP|AU|AUTO|AUTOGRAPH|MEM|RELIC|SN|SN\d+|/\d+|\d+/\d+|VAR|VARIATION)$",
    re.IGNORECASE,
)
_SALE_PRICE_RE = re.compile(r"Sale\s+Price:\s*\$\s*([0-9,]+(?:\.[0-9]{1,2})?)", re.IGNORECASE)
_FALLBACK_PRICE_RE = re.compile(r"\$\s*([0-9,]+(?:\.[0-9]{1,2})?)")
_QTY_RE = re.compile(r"Qty:\s*([0-9,]+)", re.IGNORECASE)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso(now: Optional[datetime] = None) -> str:
    dt = now or _now_utc()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat(timespec="seconds")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "<na>") else s


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    s = _clean_str(val).replace("$", "").replace(",", "")
    if not s:
        return default
    try:
        num = float(s)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    s = _clean_str(val).replace(",", "")
    if not s:
        return default
    try:
        num = float(s)
        return default if (math.isnan(num) or math.isinf(num)) else int(num)
    except (TypeError, ValueError):
        return default


def _norm_set(set_name: str) -> str:
    return _cfg.norm(_clean_str(set_name))


def _norm_subset(subset_name: str, set_name: str = "") -> str:
    clean = _clean_str(subset_name).strip("[] ").strip()
    if not clean or clean.lower() in ("base", "base set"):
        return "BASE"
    return _cfg.canonical_subset_key(clean, _clean_str(set_name)) or "BASE"


def _norm_card_num(card_num: str) -> str:
    clean = _clean_str(card_num).lstrip("#").strip()
    alnum = re.sub(r"[^A-Z0-9-]", "", clean.upper())
    if alnum.isdigit():
        return str(int(alnum))
    return alnum


def _norm_player(player: str) -> str:
    return _cfg.norm(_clean_str(player))


def make_comc_floor_key(
    set_name: str,
    subset_name: str,
    card_number: str,
    condition_bucket: str,
) -> str:
    """Builds canonical primary key `{set_norm}|{subset_norm}|{card_num_norm}|{condition_bucket}`."""
    s_n = _norm_set(set_name)
    sub_n = _norm_subset(subset_name, set_name)
    num_n = _norm_card_num(card_number)
    cond = _clean_str(condition_bucket).upper() or "RAW_NM_MT"
    return f"{s_n}|{sub_n}|{num_n}|{cond}"


def make_comc_feed_id(feed_url: str) -> str:
    """Deterministic `feed_id` from normalized COMC RSS URL."""
    clean = _clean_str(feed_url)
    return f"comc_{hashlib.sha256(clean.encode('utf-8')).hexdigest()[:16]}"


def _is_isolated_no_network_mode(transport: Optional[Callable[..., Any]]) -> bool:
    """Blocks live external HTTP requests when running inside an isolated test vault without mock transport."""
    return transport is None and bool(str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip())


def _get_comc_policy(policy: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    raw = pol.get("comc_rss") if isinstance(pol.get("comc_rss"), Mapping) else {}
    defaults = DEFAULT_PRICING_POLICY.get("comc_rss", {})
    out = dict(defaults)
    out.update(dict(raw))
    fees = dict(defaults.get("embedded_shipping_fees", {}))
    if isinstance(raw.get("embedded_shipping_fees"), Mapping):
        fees.update(dict(raw["embedded_shipping_fees"]))
    out["embedded_shipping_fees"] = fees
    return out


# ==============================================================================
# URL Normalizer (`SearchFeed.rss`, `Search.aspx`, `/Cards/...`)
# ==============================================================================
def normalize_comc_rss_url(raw_url: str) -> str:
    """
    Normalizes a COMC RSS URL, `Search.aspx?...` browse URL, or `/Cards/...` set URL
    into a canonical `https://www.comc.com/SearchFeed.rss?...&PageSize=100` URL.
    """
    s = _clean_str(raw_url)
    if not s:
        raise ValueError("COMC feed URL cannot be empty.")
    if not re.match(r"^https?://", s, re.IGNORECASE):
        if s.lower().startswith(("www.comc.com", "comc.com")):
            s = f"https://{s}"
        else:
            raise ValueError(f"Unsupported COMC URL: {raw_url!r}")

    parts = urlsplit(s)
    host = (parts.netloc or "").lower()
    if not (host == "comc.com" or host.endswith(".comc.com")):
        raise ValueError(f"URL host must be comc.com (got {host!r}).")

    path = parts.path or ""
    path_low = path.lower().rstrip("/")

    # Parse existing query params preserving order while removing PageSize so we enforce 100
    params: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        kl = k.lower()
        if kl == "pagesize":
            continue
        params.append((k, v))
        seen_keys.add(kl)

    if path_low in ("/searchfeed.rss", "/search.aspx"):
        params.append(("PageSize", "100"))
        return urlunsplit(("https", "www.comc.com", "/SearchFeed.rss", urlencode(params), ""))

    if path_low.startswith("/cards/"):
        segs = [unquote_plus(seg).strip() for seg in path.split("/") if seg.strip()]
        # Typical: ["Cards", "Racing", "2026", "Topps_Chrome_Formula_1_-_Base"]
        if len(segs) >= 2 and "sportid" not in seen_keys:
            sport_id = _COMC_SPORT_IDS.get(segs[1].lower())
            if sport_id:
                params.append(("SportID", sport_id))
                seen_keys.add("sportid")
        if len(segs) >= 3 and re.fullmatch(r"(19\d{2}|20\d{2})", segs[2]) and "year" not in seen_keys:
            params.append(("Year", segs[2]))
            seen_keys.add("year")
        if len(segs) >= 4 and "setpath" not in seen_keys:
            set_seg = segs[3]
            if "_-_" in set_seg and "parentsetpath" not in seen_keys:
                parent_part, _ = set_seg.split("_-_", 1)
                if parent_part:
                    params.append(("ParentSetPath", parent_part))
                    seen_keys.add("parentsetpath")
            params.append(("SetPath", set_seg))
            seen_keys.add("setpath")
        if "sort" not in seen_keys:
            params.append(("Sort", "r"))
            seen_keys.add("sort")
        params.append(("PageSize", "100"))
        return urlunsplit(("https", "www.comc.com", "/SearchFeed.rss", urlencode(params), ""))

    raise ValueError(f"Unrecognized COMC Search/Cards URL path: {path!r}")


def _infer_set_name_from_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        qmap = dict(parse_qsl(parts.query))
        yr = _clean_str(qmap.get("Year"))
        sp = _clean_str(qmap.get("SetPath") or qmap.get("ParentSetPath"))
        if sp:
            if "_-_" in sp:
                sp = sp.split("_-_", 1)[0]
            sp_clean = unquote_plus(sp).replace("_", " ").strip()
            if yr and yr not in sp_clean:
                return f"{yr} {sp_clean}".strip()
            return sp_clean
    except Exception:
        pass
    return "COMC Tracked Set"


# ==============================================================================
# Condition Detection, Item Classification & 2026 Shipping Back-Out
# ==============================================================================
def detect_comc_condition_bucket(title: str, link: str = "") -> str:
    """
    Classifies a COMC listing into `GRADED`, `RAW_EX_NM`, or `RAW_NM_MT` so
    EX-NM / VG copies never overwrite clean NM-MT floor prices.
    """
    t = _clean_str(title)
    lnk = _clean_str(link)
    if _GRADED_LINK_RE.search(lnk) or _GRADED_TITLE_RE.search(t):
        return "GRADED"
    if _EX_NM_LINK_RE.search(lnk) or _EX_NM_TITLE_RE.search(t):
        return "RAW_EX_NM"
    return "RAW_NM_MT"


def classify_comc_item_class(
    set_name: str,
    subset_name: str,
    title: str,
    link: str = "",
    condition_bucket: str = "RAW_NM_MT",
) -> str:
    """Classifies item as `graded_slab`, `thick_relic_jumbo`, or `standard_raw`."""
    if condition_bucket == "GRADED":
        return "graded_slab"
    blob = f"{set_name} {subset_name} {title} {link}"
    if _THICK_RELIC_RE.search(blob):
        return "thick_relic_jumbo"
    return "standard_raw"


def compute_comc_net_floor(
    rss_price_usd: float,
    item_class: str,
    *,
    qty: int = 1,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Subtracts COMC's 2026 Simplified Shipping Mode embedded fee from `rss_price_usd`:
      - `standard_raw`: `$0.50` (min floor `$0.05`)
      - `thick_relic_jumbo`: `$1.00` (min floor `$0.10`)
      - `graded_slab`: `$2.00` (min floor `$0.50`)
    """
    cfg = _get_comc_policy(policy)
    fees = cfg.get("embedded_shipping_fees") or {}
    cls_key = item_class if item_class in ("standard_raw", "thick_relic_jumbo", "graded_slab") else "standard_raw"
    default_fees = {"standard_raw": 0.50, "thick_relic_jumbo": 1.00, "graded_slab": 2.00}
    min_floors = {"standard_raw": 0.05, "thick_relic_jumbo": 0.10, "graded_slab": 0.50}

    deduction = round(max(_to_float(fees.get(cls_key), default_fees[cls_key]), 0.0), 2)
    min_floor = min_floors[cls_key]
    rss_p = round(max(_to_float(rss_price_usd, 0.0), 0.0), 2)
    net_floor = round(max(rss_p - deduction, min_floor), 2)

    haircut_pct = _to_float(cfg.get("low_qty_ask_haircut_pct"), 0.0)
    if haircut_pct > 1.0:
        haircut_pct /= 100.0
    haircut_pct = max(0.0, min(0.50, haircut_pct))

    if int(qty or 1) == 1 and haircut_pct > 0.0:
        adj_floor = round(max(net_floor * (1.0 - haircut_pct), min_floor), 2)
    else:
        adj_floor = net_floor

    return {
        "rss_price_usd": rss_p,
        "shipping_deduction_usd": deduction,
        "net_floor_usd": net_floor,
        "adjusted_net_floor_usd": adj_floor,
        "item_class": cls_key,
    }


# ==============================================================================
# COMC RSS XML Parser
# ==============================================================================
def _clean_player_segment(right_side: str) -> str:
    txt = _clean_str(right_side)
    # Strip leading separators after #CardNum
    txt = re.sub(r"^\s*[-–—]+\s*", "", txt).strip()
    # Strip trailing bracketed tags like [EX to NM], [PSA 10], [RC]
    txt = re.sub(r"(?:\s*\[[^\]]*\])+\s*$", "", txt).strip()
    if not txt:
        return ""
    if " - " in txt:
        parts = [p.strip() for p in txt.split(" - ") if p.strip()]
        while len(parts) > 1 and _TRAILING_ATTR_SEGMENT_RE.match(parts[-1]):
            parts.pop()
        if parts:
            return parts[-1]
    return txt


def _parse_comc_title(
    raw_title: str,
    *,
    set_name_hint: str = "",
    subset_hint: str = "",
) -> tuple[str, str, str, str]:
    """
    Parses COMC `<title>` into `(set_name, subset_name, card_number, player)`.
    Strips condition brackets after condition detection and strips COMC sub-category
    prefixes like `F1 Drivers - Max Verstappen` -> `Max Verstappen`.
    """
    title_clean = re.sub(r"\s+", " ", html.unescape(_clean_str(raw_title))).strip()
    # Remove trailing condition/grade brackets for card/player parsing
    title_no_cond = re.sub(r"\s*\[(?:EX\s*(?:to|-)\s*NM|VG[^\]]*|GD|Good|Fair|Poor|PSA[^\]]*|BGS[^\]]*|SGC[^\]]*|CGC[^\]]*|CSG[^\]]*)\]\s*$", "", title_clean, flags=re.I).strip()

    m_num = re.search(r"\s+#([A-Za-z0-9][A-Za-z0-9\-/]*)\b(.*)$", title_no_cond)
    if not m_num:
        set_s = _clean_str(set_name_hint) or title_no_cond
        sub_s = _clean_str(subset_hint).strip("[] ") or "Base"
        if sub_s.lower() in ("base", "base set"):
            sub_s = "Base"
        return (set_s, sub_s, "", "")

    card_num = _clean_str(m_num.group(1)).lstrip("#")
    left_side = title_no_cond[: m_num.start()].strip()
    right_side = m_num.group(2).strip()

    if " - " in left_side:
        set_part, sub_part = left_side.split(" - ", 1)
        set_name = set_part.strip() or _clean_str(set_name_hint)
        sub_clean = sub_part.strip().strip("[] ").strip()
    else:
        set_name = left_side or _clean_str(set_name_hint)
        sub_clean = _clean_str(subset_hint).strip("[] ").strip()

    if not sub_clean or sub_clean.lower() in ("base", "base set"):
        subset_name = "Base"
    else:
        subset_name = sub_clean

    player = _clean_player_segment(right_side)
    return (set_name, subset_name, card_num, player)


def _extract_price_and_qty(description_raw: str) -> tuple[Optional[float], int]:
    desc_unesc = html.unescape(_clean_str(description_raw))
    desc_plain = re.sub(r"<[^>]+>", " ", desc_unesc)
    desc_plain = re.sub(r"\s+", " ", desc_plain).strip()

    m_price = _SALE_PRICE_RE.search(desc_plain) or _FALLBACK_PRICE_RE.search(desc_plain)
    price_val: Optional[float] = None
    if m_price:
        p = _to_float(m_price.group(1), -1.0)
        if p > 0.0:
            price_val = round(p, 2)

    m_qty = _QTY_RE.search(desc_plain)
    qty_val = max(1, _to_int(m_qty.group(1), 1)) if m_qty else 1
    return price_val, qty_val


def parse_comc_rss_xml(
    xml_text: str,
    *,
    set_name_hint: str = "",
    subset_hint: str = "",
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Parses COMC `SearchFeed.rss` XML into normalized, shipping-backed-out floor records
    keyed by `floor_key`.
    """
    raw_xml = _clean_str(xml_text)
    if not raw_xml:
        raise ValueError("Empty COMC RSS XML payload.")

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid COMC RSS XML: {exc}") from exc

    channel = root.find("channel")
    if channel is None:
        channel = root

    channel_title = _clean_str(channel.findtext("title"))
    ttl_raw = _to_int(channel.findtext("ttl"), DEFAULT_COMC_TTL_MINUTES)
    ttl_minutes = max(DEFAULT_COMC_TTL_MINUTES, ttl_raw if ttl_raw > 0 else DEFAULT_COMC_TTL_MINUTES)

    deduped: dict[str, dict[str, Any]] = {}
    skipped_count = 0

    for item_el in channel.findall("item"):
        title_raw = _clean_str(item_el.findtext("title"))
        link_raw = _clean_str(item_el.findtext("link") or item_el.findtext("guid"))
        desc_raw = _clean_str(item_el.findtext("description"))

        rss_price, qty = _extract_price_and_qty(desc_raw)
        if rss_price is None or rss_price <= 0.0 or not title_raw:
            skipped_count += 1
            continue

        cond_bucket = detect_comc_condition_bucket(title_raw, link_raw)
        set_name, subset_name, card_num, player = _parse_comc_title(
            title_raw,
            set_name_hint=set_name_hint,
            subset_hint=subset_hint,
        )
        if not set_name or not card_num:
            skipped_count += 1
            continue

        item_class = classify_comc_item_class(set_name, subset_name, title_raw, link_raw, cond_bucket)
        pricing = compute_comc_net_floor(rss_price, item_class, qty=qty, policy=policy)
        floor_key = make_comc_floor_key(set_name, subset_name, card_num, cond_bucket)

        entry: dict[str, Any] = {
            "floor_key": floor_key,
            "set_norm": _norm_set(set_name),
            "set_name": set_name,
            "subset_norm": _norm_subset(subset_name, set_name),
            "subset_name": subset_name,
            "card_number_norm": _norm_card_num(card_num),
            "card_number": card_num,
            "player_norm": _norm_player(player),
            "player": player,
            "condition_bucket": cond_bucket,
            "rss_price_usd": pricing["rss_price_usd"],
            "shipping_deduction_usd": pricing["shipping_deduction_usd"],
            "net_floor_usd": pricing["net_floor_usd"],
            "adjusted_net_floor_usd": pricing["adjusted_net_floor_usd"],
            "qty": qty,
            "comc_url": link_raw,
            "item_class": item_class,
        }

        prev = deduped.get(floor_key)
        if prev is None:
            deduped[floor_key] = entry
        else:
            # Keep lowest net floor price; retain higher qty signal
            if entry["net_floor_usd"] < prev["net_floor_usd"]:
                entry["qty"] = max(entry["qty"], prev["qty"])
                deduped[floor_key] = entry
            else:
                prev["qty"] = max(prev["qty"], entry["qty"])

    items = list(deduped.values())
    return {
        "channel_title": channel_title,
        "ttl_minutes": ttl_minutes,
        "items": items,
        "parsed_count": len(items),
        "skipped_count": skipped_count,
    }


# ==============================================================================
# SQLite Feed Registry & Incremental Floor Persistence
# ==============================================================================
def list_comc_rss_feeds(*, db_path: Optional[Path | str] = None) -> list[dict[str, Any]]:
    target = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target.is_file():
        return []
    with _valuation_store._connect_valuation_cache(target) as conn:
        rows = conn.execute(
            "SELECT * FROM comc_rss_feeds ORDER BY set_name ASC, subset_hint ASC, feed_id ASC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(int(d.get("enabled") or 0))
            out.append(d)
        return out


def add_or_update_comc_rss_feed(
    raw_url: str,
    *,
    set_name: str = "",
    subset_hint: str = "",
    ttl_minutes: int = DEFAULT_COMC_TTL_MINUTES,
    enabled: bool = True,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    feed_url = normalize_comc_rss_url(raw_url)
    feed_id = make_comc_feed_id(feed_url)
    eff_set = _clean_str(set_name) or _infer_set_name_from_url(feed_url)
    eff_sub = _clean_str(subset_hint)
    eff_ttl = max(DEFAULT_COMC_TTL_MINUTES, _to_int(ttl_minutes, DEFAULT_COMC_TTL_MINUTES))
    now_s = _now_iso(now)

    with _valuation_store._connect_valuation_cache(db_path) as conn:
        conn.execute(
            """
            INSERT INTO comc_rss_feeds (
                feed_id, set_name, subset_hint, feed_url, source_url,
                ttl_minutes, enabled, last_fetched_at, last_item_count, last_error, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, '', 0, '', ?)
            ON CONFLICT(feed_id) DO UPDATE SET
                set_name = excluded.set_name,
                subset_hint = excluded.subset_hint,
                feed_url = excluded.feed_url,
                source_url = excluded.source_url,
                ttl_minutes = excluded.ttl_minutes,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                feed_id,
                eff_set,
                eff_sub,
                feed_url,
                _clean_str(raw_url),
                eff_ttl,
                1 if enabled else 0,
                now_s,
            ),
        )
        row = conn.execute("SELECT * FROM comc_rss_feeds WHERE feed_id = ?", (feed_id,)).fetchone()
        out = dict(row) if row else {"feed_id": feed_id, "set_name": eff_set, "feed_url": feed_url}
        out["enabled"] = bool(int(out.get("enabled", 1)))
        return out


def delete_comc_rss_feed(feed_id: str, *, db_path: Optional[Path | str] = None) -> bool:
    fid = _clean_str(feed_id)
    if not fid:
        return False
    target = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target.is_file():
        return False
    with _valuation_store._connect_valuation_cache(target) as conn:
        cur = conn.execute("DELETE FROM comc_rss_feeds WHERE feed_id = ?", (fid,))
        return cur.rowcount > 0


def replace_comc_rss_feeds_registry(
    feeds_list: Sequence[Mapping[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """Replaces the feed registry from a non-secret `settings_backup.py` snapshot."""
    with _valuation_store._connect_valuation_cache(db_path) as conn:
        conn.execute("DELETE FROM comc_rss_feeds")
    restored: list[dict[str, Any]] = []
    for item in feeds_list or ():
        if not isinstance(item, Mapping):
            continue
        raw_u = _clean_str(item.get("feed_url") or item.get("source_url"))
        if not raw_u:
            continue
        try:
            rec = add_or_update_comc_rss_feed(
                raw_u,
                set_name=_clean_str(item.get("set_name")),
                subset_hint=_clean_str(item.get("subset_hint")),
                ttl_minutes=_to_int(item.get("ttl_minutes"), DEFAULT_COMC_TTL_MINUTES),
                enabled=bool(item.get("enabled", True)),
                db_path=db_path,
            )
            restored.append(rec)
        except Exception:
            continue
    return restored


def upsert_comc_checklist_floors(
    items: Sequence[Mapping[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Incrementally upserts parsed COMC floor items by `floor_key`.
    Never deletes older rows from `comc_checklist_floors` so rolling `Sort=r`
    syncs progressively populate the full set checklist.
    """
    if not items:
        return {"upserted": 0}
    now_s = _now_iso(now)
    rows_to_write: list[tuple[Any, ...]] = []
    for it in items:
        if not isinstance(it, Mapping):
            continue
        fk = _clean_str(it.get("floor_key"))
        if not fk:
            continue
        rows_to_write.append(
            (
                fk,
                _clean_str(it.get("set_norm")) or _norm_set(it.get("set_name", "")),
                _clean_str(it.get("set_name")),
                _clean_str(it.get("subset_norm")) or _norm_subset(it.get("subset_name", ""), it.get("set_name", "")),
                _clean_str(it.get("subset_name")) or "Base",
                _clean_str(it.get("card_number_norm")) or _norm_card_num(it.get("card_number", "")),
                _clean_str(it.get("card_number")),
                _clean_str(it.get("player_norm")) or _norm_player(it.get("player", "")),
                _clean_str(it.get("player")),
                _clean_str(it.get("condition_bucket")) or "RAW_NM_MT",
                round(_to_float(it.get("rss_price_usd"), 0.0), 2),
                round(_to_float(it.get("shipping_deduction_usd"), 0.50), 2),
                round(_to_float(it.get("net_floor_usd"), 0.05), 2),
                max(1, _to_int(it.get("qty"), 1)),
                _clean_str(it.get("comc_url")),
                _clean_str(it.get("item_class")) or "standard_raw",
                now_s,
                now_s,
            )
        )
    if not rows_to_write:
        return {"upserted": 0}

    with _valuation_store._connect_valuation_cache(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO comc_checklist_floors (
                floor_key, set_norm, set_name, subset_norm, subset_name,
                card_number_norm, card_number, player_norm, player,
                condition_bucket, rss_price_usd, shipping_deduction_usd,
                net_floor_usd, qty, comc_url, item_class, first_seen_at, last_seen_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(floor_key) DO UPDATE SET
                set_name = excluded.set_name,
                subset_name = excluded.subset_name,
                card_number = excluded.card_number,
                player_norm = CASE WHEN excluded.player_norm != '' THEN excluded.player_norm ELSE comc_checklist_floors.player_norm END,
                player = CASE WHEN excluded.player != '' THEN excluded.player ELSE comc_checklist_floors.player END,
                rss_price_usd = excluded.rss_price_usd,
                shipping_deduction_usd = excluded.shipping_deduction_usd,
                net_floor_usd = excluded.net_floor_usd,
                qty = excluded.qty,
                comc_url = CASE WHEN excluded.comc_url != '' THEN excluded.comc_url ELSE comc_checklist_floors.comc_url END,
                item_class = excluded.item_class,
                last_seen_at = excluded.last_seen_at
            """,
            rows_to_write,
        )
    return {"upserted": len(rows_to_write), "updated_at": now_s}


def ingest_comc_rss_file(
    file_path_or_bytes: Path | str | bytes,
    *,
    filename: str = "",
    set_name_hint: str = "",
    subset_hint: str = "",
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Parses and incrementally upserts a local `.rss` / `.xml` file or raw XML bytes."""
    if isinstance(file_path_or_bytes, bytes):
        xml_text = file_path_or_bytes.decode("utf-8-sig", errors="replace")
        src_name = filename or "uploaded_feed.rss"
    elif isinstance(file_path_or_bytes, Path) or (
        isinstance(file_path_or_bytes, str)
        and "<rss" not in file_path_or_bytes
        and "<channel" not in file_path_or_bytes
        and Path(file_path_or_bytes).is_file()
    ):
        p = Path(file_path_or_bytes)
        xml_text = p.read_text(encoding="utf-8-sig", errors="replace")
        src_name = filename or p.name
    else:
        xml_text = str(file_path_or_bytes)
        src_name = filename or "inline_feed.rss"

    parsed = parse_comc_rss_xml(
        xml_text,
        set_name_hint=set_name_hint,
        subset_hint=subset_hint,
        policy=policy,
    )
    up_res = upsert_comc_checklist_floors(parsed["items"], db_path=db_path, now=now)
    return {
        "ok": True,
        "source": src_name,
        "channel_title": parsed["channel_title"],
        "ttl_minutes": parsed["ttl_minutes"],
        "parsed_count": parsed["parsed_count"],
        "skipped_count": parsed["skipped_count"],
        "upserted": up_res["upserted"],
    }


def sync_comc_rss_feed(
    feed_id_or_row: str | Mapping[str, Any],
    *,
    force: bool = False,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Fetches and incrementally upserts a registered COMC RSS feed.
    Respects `ttl_minutes` (>= 60 min) cooldown unless `force=True`, and blocks
    live HTTP calls in isolated test mode when `transport is None`.
    """
    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    if isinstance(feed_id_or_row, Mapping):
        feed_row = dict(feed_id_or_row)
    else:
        fid = _clean_str(feed_id_or_row)
        feed_row = next((f for f in list_comc_rss_feeds(db_path=db_path) if f["feed_id"] == fid), {})
        if not feed_row:
            return {"ok": False, "feed_id": fid, "skipped": True, "reason": "feed_not_found"}

    feed_id = _clean_str(feed_row.get("feed_id"))
    feed_url = _clean_str(feed_row.get("feed_url"))
    set_name = _clean_str(feed_row.get("set_name"))
    subset_hint = _clean_str(feed_row.get("subset_hint"))
    ttl_min = max(DEFAULT_COMC_TTL_MINUTES, _to_int(feed_row.get("ttl_minutes"), DEFAULT_COMC_TTL_MINUTES))
    last_fetched = _clean_str(feed_row.get("last_fetched_at"))

    if not force and last_fetched:
        try:
            lf_dt = datetime.fromisoformat(last_fetched)
            if lf_dt.tzinfo is None:
                lf_dt = lf_dt.replace(tzinfo=timezone.utc)
            if (ref_now - lf_dt) < timedelta(minutes=ttl_min):
                return {
                    "ok": True,
                    "feed_id": feed_id,
                    "set_name": set_name,
                    "skipped": True,
                    "reason": "ttl_cooldown_active",
                    "ttl_minutes": ttl_min,
                    "upserted": 0,
                }
        except Exception:
            pass

    if _is_isolated_no_network_mode(transport):
        return {
            "ok": False,
            "feed_id": feed_id,
            "set_name": set_name,
            "skipped": True,
            "reason": "isolated_no_network",
            "upserted": 0,
        }

    req = {
        "source": "comc_rss",
        "method": "GET",
        "url": feed_url,
        "feed_id": feed_id,
        "set_name": set_name,
    }
    xml_text = ""
    err_msg = ""
    try:
        if transport is not None:
            resp = transport(req)
            if isinstance(resp, Mapping):
                if resp.get("status_code") and int(resp["status_code"]) >= 400:
                    raise RuntimeError(f"HTTP {resp['status_code']}")
                xml_text = str(resp.get("text") or resp.get("xml") or resp.get("body") or "")
            else:
                xml_text = str(resp or "")
        else:
            r = requests.get(
                feed_url,
                headers={
                    "User-Agent": "TabulasCardHub/0.30 (Polite RSS Reader; +https://github.com/mroux016/Tabulas)",
                    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
                },
                timeout=15.0,
            )
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            xml_text = r.text
    except Exception as exc:
        err_msg = str(exc)

    now_s = _now_iso(ref_now)
    if err_msg:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                "UPDATE comc_rss_feeds SET last_error = ?, updated_at = ? WHERE feed_id = ?",
                (err_msg[:300], now_s, feed_id),
            )
        return {
            "ok": False,
            "feed_id": feed_id,
            "set_name": set_name,
            "skipped": False,
            "error": err_msg,
            "upserted": 0,
        }

    parsed = parse_comc_rss_xml(
        xml_text,
        set_name_hint=set_name,
        subset_hint=subset_hint,
        policy=policy,
    )
    up_res = upsert_comc_checklist_floors(parsed["items"], db_path=db_path, now=ref_now)
    eff_ttl = max(DEFAULT_COMC_TTL_MINUTES, _to_int(parsed.get("ttl_minutes"), ttl_min))

    with _valuation_store._connect_valuation_cache(db_path) as conn:
        conn.execute(
            """
            UPDATE comc_rss_feeds
            SET ttl_minutes = ?,
                last_fetched_at = ?,
                last_item_count = ?,
                last_error = '',
                updated_at = ?
            WHERE feed_id = ?
            """,
            (eff_ttl, now_s, parsed["parsed_count"], now_s, feed_id),
        )

    return {
        "ok": True,
        "feed_id": feed_id,
        "set_name": set_name,
        "skipped": False,
        "ttl_minutes": eff_ttl,
        "parsed_count": parsed["parsed_count"],
        "skipped_count": parsed["skipped_count"],
        "upserted": up_res["upserted"],
    }


def sync_all_comc_rss_feeds(
    *,
    feed_ids: Optional[Sequence[str]] = None,
    force: bool = False,
    delay_seconds: float = DEFAULT_COMC_DELAY_SECONDS,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    """
    Syncs all enabled (or selected) COMC RSS feeds politely with `>= 2.5s` delay
    between live HTTP requests (`0s` when mocked `transport` is passed).
    """
    feeds = list_comc_rss_feeds(db_path=db_path)
    want_ids = {_clean_str(x) for x in (feed_ids or ()) if _clean_str(x)}
    targets = [
        f for f in feeds
        if (f["feed_id"] in want_ids if want_ids else bool(f.get("enabled", True)))
    ]

    eff_delay = 0.0 if transport is not None else max(DEFAULT_COMC_DELAY_SECONDS, float(delay_seconds or DEFAULT_COMC_DELAY_SECONDS))
    results: list[dict[str, Any]] = []
    synced_count = 0
    skipped_count = 0
    total_upserted = 0
    did_live_http = False

    total_n = len(targets)
    for idx, f_row in enumerate(targets, start=1):
        if progress_cb is not None:
            try:
                progress_cb(idx, total_n, f_row.get("set_name") or f_row.get("feed_id") or "COMC RSS")
            except Exception:
                pass

        if did_live_http and eff_delay > 0.0:
            time.sleep(eff_delay)

        res = sync_comc_rss_feed(
            f_row,
            force=force,
            transport=transport,
            db_path=db_path,
            policy=policy,
            now=now,
        )
        results.append(res)
        if res.get("skipped"):
            skipped_count += 1
        elif res.get("ok"):
            synced_count += 1
            total_upserted += int(res.get("upserted") or 0)
            if transport is None:
                did_live_http = True
        else:
            if transport is None and res.get("reason") != "isolated_no_network":
                did_live_http = True

    return {
        "ok": True,
        "feeds_total": total_n,
        "feeds_synced": synced_count,
        "feeds_skipped": skipped_count,
        "total_upserted": total_upserted,
        "results": results,
    }


# ==============================================================================
# Fast (<1ms) SQLite Lookup & Empirical Set Calibration Helpers
# ==============================================================================
def _player_tokens_match(target_player: str, cached_player: str) -> bool:
    t_clean = _clean_str(target_player)
    c_clean = _clean_str(cached_player)
    if not t_clean or not c_clean:
        return True
    t_toks = {
        tok for tok in re.findall(r"[a-z]{3,}", _cfg.strip_accents(t_clean).lower())
        if tok not in ("jr", "sr", "iii", "ii", "iv", "the")
    }
    c_toks = {
        tok for tok in re.findall(r"[a-z]{3,}", _cfg.strip_accents(c_clean).lower())
        if tok not in ("jr", "sr", "iii", "ii", "iv", "the")
    }
    if not t_toks or not c_toks:
        return True
    return bool(t_toks & c_toks)


def _age_days_from_iso(iso_ts: str, ref_now: datetime) -> Optional[float]:
    s = _clean_str(iso_ts)
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max((ref_now - dt).total_seconds() / 86400.0, 0.0)
    except Exception:
        return None


def lookup_comc_card_floor(
    card: Mapping[str, Any],
    *,
    db_path: Optional[Path | str] = None,
    max_age_days: Optional[int] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """
    <1ms SQLite lookup for a card's Level-1 COMC floor in `comc_checklist_floors`.
    Matches `(set_norm, subset_norm, card_number_norm, condition_bucket)`:
      - Graded card -> `GRADED`
      - Raw `Est_PSA`/`Est_Grade < 7.0` -> `RAW_EX_NM` (falls back to `RAW_NM_MT` if EX-NM absent)
      - Clean raw card -> `RAW_NM_MT` ONLY (never falls back to `RAW_EX_NM`)
    """
    if not isinstance(card, Mapping):
        return None
    cfg = _get_comc_policy(policy)
    if not bool(cfg.get("enabled", True)):
        return None

    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target_db.is_file():
        return None

    set_val = _clean_str(card.get("Set") or card.get("set"))
    sub_val = _clean_str(card.get("Subset") or card.get("Subset_Parallel") or card.get("subset") or "Base")
    num_val = _clean_str(card.get("Card Number") or card.get("Card_Number") or card.get("card_number"))
    player_val = _clean_str(card.get("Player") or card.get("player"))
    if not set_val or not num_val:
        return None

    set_n = _norm_set(set_val)
    sub_n = _norm_subset(sub_val, set_val)
    num_n = _norm_card_num(num_val)
    if not set_n or not num_n:
        return None

    if is_card_graded(card):
        desired_buckets = ("GRADED",)
    else:
        est_raw = _clean_str(card.get("Est_PSA") or card.get("Est_Grade") or card.get("est_psa") or card.get("est_grade"))
        est_num = _to_float(est_raw, 8.5) if est_raw else 8.5
        if est_num < 7.0:
            desired_buckets = ("RAW_EX_NM", "RAW_NM_MT")
        else:
            desired_buckets = ("RAW_NM_MT",)

    eff_max_age = max(1, _to_int(max_age_days if max_age_days is not None else cfg.get("max_cache_age_days"), DEFAULT_COMC_MAX_AGE_DAYS))
    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    with _valuation_store._connect_valuation_cache(target_db) as conn:
        rows = conn.execute(
            """
            SELECT * FROM comc_checklist_floors
            WHERE set_norm = ? AND subset_norm = ? AND card_number_norm = ?
            """,
            (set_n, sub_n, num_n),
        ).fetchall()

    if not rows:
        return None

    by_bucket: dict[str, dict[str, Any]] = {str(r["condition_bucket"]): dict(r) for r in rows}
    chosen: Optional[dict[str, Any]] = None
    cond_fallback = False
    for idx_b, b_name in enumerate(desired_buckets):
        cand = by_bucket.get(b_name)
        if cand is not None:
            chosen = cand
            cond_fallback = idx_b > 0
            break

    if chosen is None:
        return None
    if not _player_tokens_match(player_val, str(chosen.get("player") or "")):
        return None

    age_d = _age_days_from_iso(str(chosen.get("last_seen_at") or ""), ref_now)
    if age_d is not None and age_d > float(eff_max_age):
        return None

    pricing = compute_comc_net_floor(
        float(chosen["rss_price_usd"]),
        str(chosen.get("item_class") or "standard_raw"),
        qty=int(chosen.get("qty") or 1),
        policy=policy,
    )
    chosen["adjusted_net_floor_usd"] = pricing["adjusted_net_floor_usd"]
    chosen["condition_fallback"] = cond_fallback
    chosen["age_days"] = round(age_d, 2) if age_d is not None else 0.0
    chosen["source"] = "comc_rss"
    return chosen


def compute_comc_set_calibration(
    set_name: str,
    subset: str = "Base",
    *,
    db_path: Optional[Path | str] = None,
    max_age_days: int = DEFAULT_COMC_MAX_AGE_DAYS,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Derives empirical `Base_tier` (`set_median_net_usd`) and `Play_idx` (`[0.40, 8.00]`)
    from cached `RAW_NM_MT` COMC floors for `(set_name, subset)`.
    Active ONLY when `sample_count >= 10`.
    """
    empty_res = {
        "active": False,
        "set_name": _clean_str(set_name),
        "subset": _clean_str(subset) or "Base",
        "set_median_net_usd": None,
        "sample_count": 0,
        "player_index_by_card_num": {},
        "player_index_by_player_norm": {},
    }
    set_n = _norm_set(set_name)
    sub_n = _norm_subset(subset, set_name)
    if not set_n:
        return empty_res

    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target_db.is_file():
        return empty_res

    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    with _valuation_store._connect_valuation_cache(target_db) as conn:
        rows = conn.execute(
            """
            SELECT card_number_norm, player_norm, net_floor_usd, last_seen_at
            FROM comc_checklist_floors
            WHERE set_norm = ? AND subset_norm = ? AND condition_bucket = 'RAW_NM_MT'
            """,
            (set_n, sub_n),
        ).fetchall()

    fresh_rows: list[dict[str, Any]] = []
    for r in rows:
        age_d = _age_days_from_iso(str(r["last_seen_at"] or ""), ref_now)
        if age_d is not None and age_d > float(max(1, int(max_age_days))):
            continue
        net_v = float(r["net_floor_usd"] or 0.0)
        if net_v > 0.0:
            fresh_rows.append(
                {
                    "card_number_norm": str(r["card_number_norm"] or ""),
                    "player_norm": str(r["player_norm"] or ""),
                    "net_floor_usd": net_v,
                }
            )

    sample_count = len(fresh_rows)
    if sample_count < 10:
        empty_res["sample_count"] = sample_count
        return empty_res

    med = round(max(float(statistics.median([r["net_floor_usd"] for r in fresh_rows])), 0.05), 4)
    by_num: dict[str, float] = {}
    by_player: dict[str, float] = {}
    for r in fresh_rows:
        p_idx = round(max(0.40, min(8.00, r["net_floor_usd"] / med)), 4)
        cn = r["card_number_norm"]
        pn = r["player_norm"]
        if cn:
            by_num[cn] = p_idx
        if pn:
            by_player[pn] = max(by_player.get(pn, 0.0), p_idx)

    return {
        "active": True,
        "set_name": _clean_str(set_name),
        "subset": _clean_str(subset) or "Base",
        "set_median_net_usd": round(med, 2),
        "sample_count": sample_count,
        "player_index_by_card_num": by_num,
        "player_index_by_player_norm": by_player,
    }


def get_comc_set_floors_summary(
    set_name: str = "",
    *,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Returns per-set cached COMC card coverage, condition counts, total floor sum, and Base median."""
    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target_db.is_file():
        return {"sets": [], "total_cards_cached": 0}

    set_n_filter = _norm_set(set_name) if _clean_str(set_name) else ""
    with _valuation_store._connect_valuation_cache(target_db) as conn:
        if set_n_filter:
            rows = conn.execute(
                """
                SELECT set_norm, set_name, subset_norm, condition_bucket, net_floor_usd, last_seen_at
                FROM comc_checklist_floors
                WHERE set_norm = ?
                """,
                (set_n_filter,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT set_norm, set_name, subset_norm, condition_bucket, net_floor_usd, last_seen_at
                FROM comc_checklist_floors
                """
            ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        sn = str(r["set_norm"] or "")
        grp = grouped.setdefault(
            sn,
            {
                "set_norm": sn,
                "set_name": str(r["set_name"] or ""),
                "card_count": 0,
                "raw_nm_mt_count": 0,
                "raw_ex_nm_count": 0,
                "graded_count": 0,
                "total_floor_usd": 0.0,
                "base_prices": [],
                "latest_seen_at": "",
            },
        )
        grp["card_count"] += 1
        cb = str(r["condition_bucket"] or "")
        if cb == "RAW_NM_MT":
            grp["raw_nm_mt_count"] += 1
        elif cb == "RAW_EX_NM":
            grp["raw_ex_nm_count"] += 1
        elif cb == "GRADED":
            grp["graded_count"] += 1
        net_v = float(r["net_floor_usd"] or 0.0)
        grp["total_floor_usd"] += net_v
        if str(r["subset_norm"] or "") == "BASE" and cb == "RAW_NM_MT" and net_v > 0:
            grp["base_prices"].append(net_v)
        ls = str(r["last_seen_at"] or "")
        if ls > grp["latest_seen_at"]:
            grp["latest_seen_at"] = ls

    sets_out: list[dict[str, Any]] = []
    for grp in grouped.values():
        bp = grp.pop("base_prices")
        grp["base_median_net_usd"] = round(float(statistics.median(bp)), 2) if bp else None
        grp["total_floor_usd"] = round(grp["total_floor_usd"], 2)
        sets_out.append(grp)
    sets_out.sort(key=lambda x: (-x["card_count"], x["set_name"]))

    return {
        "sets": sets_out,
        "total_cards_cached": sum(s["card_count"] for s in sets_out),
    }


__all__ = [
    "DEFAULT_COMC_DELAY_SECONDS",
    "DEFAULT_COMC_MAX_AGE_DAYS",
    "DEFAULT_COMC_TTL_MINUTES",
    "add_or_update_comc_rss_feed",
    "classify_comc_item_class",
    "compute_comc_net_floor",
    "compute_comc_set_calibration",
    "delete_comc_rss_feed",
    "detect_comc_condition_bucket",
    "get_comc_set_floors_summary",
    "ingest_comc_rss_file",
    "list_comc_rss_feeds",
    "lookup_comc_card_floor",
    "make_comc_feed_id",
    "make_comc_floor_key",
    "normalize_comc_rss_url",
    "parse_comc_rss_xml",
    "replace_comc_rss_feeds_registry",
    "sync_all_comc_rss_feeds",
    "sync_comc_rss_feed",
    "upsert_comc_checklist_floors",
]
