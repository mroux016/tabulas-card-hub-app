from __future__ import annotations

"""
Core/comc_rss_engine.py — COMC RSS Level-1 Checklist Pricing, Auto-Discovery,
2D Cross-Ratio Matrix & Surgical On-Demand Card-Page Engine.

Consumes public COMC `/SearchFeed` XML and public card HTML politely (respecting
`<ttl>` >= 60 min cooldowns, 24h year-directory cache, >= 2.5s delay between live
RSS/discovery requests, and >= 3.0s delay for on-demand card pages), backs out 2026
COMC Simplified Shipping Mode embedded fees (`$0.50` raw / `$1.00` thick-relic-jumbo /
`$2.00` graded slab) on RSS items and `15% + $0.25` (`12.5%` on >= $200 slabs) guest
markup on unauthenticated HTML card pages, separates `RAW_NM_MT`, `RAW_EX_NM`, and
`GRADED` condition buckets, and stores incremental checklist floor caches in SQLite
(`Cache/System/valuation_cache.sqlite3`, WAL mode).

Never writes volatile COMC prices into `Master_Checklist.csv` and never requires
or stores COMC user login credentials.
"""

import csv
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
import requests

try:
    from curl_cffi import requests as _curl_requests
except Exception:
    _curl_requests = None

import Core.config as _cfg
from Core.graded_cards import canonicalize_grading_company, clean_grade_string, is_card_graded
from Core.pricing_policy import DEFAULT_PRICING_POLICY, compute_weighted_percentile, load_pricing_policy
import Core.valuation_store as _valuation_store

__version__ = "0.30.0-beta.5"

DEFAULT_COMC_TTL_MINUTES = 60
DEFAULT_COMC_DELAY_SECONDS = 2.5
DEFAULT_COMC_DETAIL_DELAY_SECONDS = 3.0
DEFAULT_COMC_DETAIL_TTL_DAYS = 7
DEFAULT_COMC_DIR_TTL_HOURS = 24
DEFAULT_COMC_MAX_AGE_DAYS = 30

_COMC_DETAIL_RATE_LOCK = threading.Lock()
_LAST_COMC_DETAIL_TS: float = 0.0

_COMC_SPORT_IDS: dict[str, str] = {
    "baseball": "1",
    "basketball": "2",
    "football": "3",
    "racing": "4",
    "golf": "5",
    "tennis": "6",
    "hockey": "7",
    "wrestling": "8",
    "mma": "9",
    "boxing": "10",
    "non-sports": "11",
    "nonsports": "11",
    "marvel": "11",
    "gaming": "12",
    "multisport": "13",
    "multi-sport": "13",
    "soccer": "-2",
}

_COMC_SPORT_PATH_MAP: dict[str, str] = {
    "baseball": "Baseball",
    "mlb": "Baseball",
    "basketball": "Basketball",
    "nba": "Basketball",
    "wnba": "Basketball",
    "football": "Football",
    "nfl": "Football",
    "hockey": "Hockey",
    "nhl": "Hockey",
    "racing": "Racing",
    "f1": "Racing",
    "formula 1": "Racing",
    "nascar": "Racing",
    "indycar": "Racing",
    "soccer": "Soccer",
    "mls": "Soccer",
    "uefa": "Soccer",
    "fifa": "Soccer",
    "premier league": "Soccer",
    "marvel": "Marvel",
    "non-sports": "Non-Sports",
    "nonsports": "Non-Sports",
    "golf": "Golf",
    "tennis": "Tennis",
    "wrestling": "Wrestling",
    "mma": "MMA",
    "ufc": "MMA",
    "gaming": "Gaming",
    "pokemon": "Gaming",
    "magic": "Gaming",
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


def make_comc_pending_feed_id(set_name: str) -> str:
    """Deterministic `feed_id` for a tracked set awaiting checklist or COMC listing."""
    sn = _norm_set(set_name) or _clean_str(set_name).lower()
    return f"comc_pending_{hashlib.sha256(sn.encode('utf-8')).hexdigest()[:14]}"


def _is_isolated_no_network_mode(transport: Optional[Callable[..., Any]]) -> bool:
    """Blocks live external HTTP requests when running inside an isolated test vault without mock transport."""
    return transport is None and bool(str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip())


def _is_cloudflare_challenge(text: str, status_code: int = 200) -> bool:
    """Detects Cloudflare interstitial/challenge pages when real COMC content is absent."""
    body = str(text or "")
    low = body.lower()
    if "<item>" in low or "cardinfo" in low or "/cards/" in low:
        return False
    if "attention required! | cloudflare" in low or "cf-browser-verification" in low:
        return True
    if "__cf$cv$params" in low and ("just a moment" in low or "enable javascript" in low or int(status_code or 200) in (403, 503)):
        return True
    if int(status_code or 200) in (403, 503) and ("cloudflare" in low or "just a moment" in low):
        return True
    return False


def _throttle_comc_detail_live(min_delay: float = DEFAULT_COMC_DETAIL_DELAY_SECONDS) -> None:
    """Enforces >= 3.0s delay between live on-demand COMC card-page requests."""
    global _LAST_COMC_DETAIL_TS
    delay = max(DEFAULT_COMC_DETAIL_DELAY_SECONDS, float(min_delay or DEFAULT_COMC_DETAIL_DELAY_SECONDS))
    with _COMC_DETAIL_RATE_LOCK:
        now_t = time.monotonic()
        elapsed = now_t - _LAST_COMC_DETAIL_TS
        if _LAST_COMC_DETAIL_TS > 0.0 and elapsed < delay:
            time.sleep(delay - elapsed)
        _LAST_COMC_DETAIL_TS = time.monotonic()


def _comc_http_get(
    url: str,
    *,
    transport: Optional[Callable[..., Any]] = None,
    timeout: float = 15.0,
    source: str = "comc_rss",
    accept: Optional[str] = None,
    extra_meta: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Shared COMC HTTP GET helper:
      - Enforces `_is_isolated_no_network_mode(transport)` so pytest never hits live COMC.
      - Uses injectable `transport(req)` when provided.
      - Uses `curl_cffi.requests.Session(impersonate="chrome")` for live requests
        (falling back to `requests.get` only if `curl_cffi` is absent).
      - Detects Cloudflare challenge blocks cleanly.
    """
    if _is_isolated_no_network_mode(transport):
        return {
            "ok": False,
            "status_code": 0,
            "text": "",
            "cloudflare_blocked": False,
            "isolated_blocked": True,
            "error": "isolated_no_network",
        }

    req: dict[str, Any] = {
        "source": source,
        "method": "GET",
        "url": url,
    }
    if extra_meta:
        req.update(dict(extra_meta))

    try:
        if transport is not None:
            resp = transport(req)
            if isinstance(resp, Mapping):
                st = int(resp.get("status_code") or 200)
                txt = str(resp.get("text") or resp.get("xml") or resp.get("html") or resp.get("body") or "")
            else:
                st = 200
                txt = str(resp or "")
        else:
            headers = {
                "Accept": accept or "application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.5",
                "Accept-Language": "en-US,en;q=0.9",
            }
            if _curl_requests is not None:
                with _curl_requests.Session(impersonate="chrome") as sess:
                    r = sess.get(url, headers=headers, timeout=timeout)
                    st = int(getattr(r, "status_code", 0) or 0)
                    txt = str(getattr(r, "text", "") or "")
            else:
                headers["User-Agent"] = "TabulasCardHub/0.30 (Polite Reader; +https://github.com/mroux016/Tabulas)"
                r = requests.get(url, headers=headers, timeout=timeout)
                st = int(getattr(r, "status_code", 0) or 0)
                txt = str(getattr(r, "text", "") or "")

        cf_blocked = _is_cloudflare_challenge(txt, status_code=st)
        if cf_blocked:
            return {
                "ok": False,
                "status_code": st,
                "text": txt,
                "cloudflare_blocked": True,
                "isolated_blocked": False,
                "error": "cloudflare_blocked",
            }
        if st >= 400:
            return {
                "ok": False,
                "status_code": st,
                "text": txt,
                "cloudflare_blocked": False,
                "isolated_blocked": False,
                "error": f"HTTP {st}",
            }
        return {
            "ok": True,
            "status_code": st,
            "text": txt,
            "cloudflare_blocked": False,
            "isolated_blocked": False,
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "status_code": 0,
            "text": "",
            "cloudflare_blocked": False,
            "isolated_blocked": False,
            "error": str(exc),
        }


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
# URL Normalizer (`/SearchFeed`, `/SearchFeed.rss`, `Search.aspx`, `/Cards/...`)
# ==============================================================================
def normalize_comc_rss_url(raw_url: str) -> str:
    """
    Normalizes a COMC RSS URL (`/SearchFeed`, legacy `/SearchFeed.rss`),
    `Search.aspx?...` browse URL, or `/Cards/{Sport}/{Year}/{Set_Slug}` URL
    into a canonical `https://www.comc.com/SearchFeed?...&PageSize=100` URL.
    Supports `ParentSetPath`-only feeds without requiring `SportID`.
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

    if path_low in ("/searchfeed", "/searchfeed.rss", "/search.aspx"):
        if "sort" not in seen_keys:
            params.append(("Sort", "r"))
            seen_keys.add("sort")
        params.append(("PageSize", "100"))
        return urlunsplit(("https", "www.comc.com", "/SearchFeed", urlencode(params), ""))

    if path_low.startswith("/cards/"):
        segs = [unquote_plus(seg).strip() for seg in path.split("/") if seg.strip()]
        # Typical: ["Cards", "Racing", "2026", "Topps_Chrome_Formula_1"] or ["Cards", "Racing", "2026", "Topps_Chrome_Formula_1_-_Base"]
        sport_seg = segs[1] if len(segs) >= 2 else ""
        year_seg = segs[2] if len(segs) >= 3 and re.fullmatch(r"(19\d{2}|20\d{2})(?:-\d{2,4})?", segs[2]) else ""
        if year_seg and "year" not in seen_keys:
            params.append(("Year", year_seg))
            seen_keys.add("year")
        if len(segs) >= 4:
            set_seg = segs[3]
            if "_-_" in set_seg:
                parent_part, _ = set_seg.split("_-_", 1)
                if parent_part and "parentsetpath" not in seen_keys:
                    psp = "/".join(p for p in (sport_seg, year_seg, parent_part) if p)
                    params.append(("ParentSetPath", psp or parent_part))
                    seen_keys.add("parentsetpath")
                if "setpath" not in seen_keys:
                    params.append(("SetPath", set_seg))
                    seen_keys.add("setpath")
            else:
                if "parentsetpath" not in seen_keys:
                    psp = "/".join(p for p in (sport_seg, year_seg, set_seg) if p)
                    params.append(("ParentSetPath", psp or set_seg))
                    seen_keys.add("parentsetpath")
        if "sort" not in seen_keys:
            params.append(("Sort", "r"))
            seen_keys.add("sort")
        params.append(("PageSize", "100"))
        return urlunsplit(("https", "www.comc.com", "/SearchFeed", urlencode(params), ""))

    raise ValueError(f"Unrecognized COMC Search/Cards URL path: {path!r}")


def _infer_set_name_from_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        qmap = dict(parse_qsl(parts.query))
        yr = _clean_str(qmap.get("Year"))
        sp = _clean_str(qmap.get("SetPath") or qmap.get("ParentSetPath"))
        if sp:
            if "/" in sp:
                sp = sp.rsplit("/", 1)[-1]
            if "_-_" in sp:
                sp = sp.split("_-_", 1)[0]
            sp_clean = unquote_plus(sp).replace("__", " & ").replace("_", " ").strip()
            sp_clean = re.sub(r"\s+", " ", sp_clean)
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
    price_mode: str = "rss_simplified",
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Normalizes a COMC asking price to seller-net floor:
      - `price_mode="rss_simplified"` (default for `/SearchFeed` XML): subtracts flat
        2026 Simplified Shipping Mode fee (`$0.50` raw / `$1.00` thick-relic-jumbo / `$2.00` slab).
      - `price_mode="guest_html"` (unauthenticated COMC card HTML): reverses COMC's
        `15% + $0.25` guest markup (`(price - 0.25) / 1.15`), or `12.5% + $0.25` on
        `>= $200` graded slabs.
    """
    cfg = _get_comc_policy(policy)
    fees = cfg.get("embedded_shipping_fees") or {}
    cls_key = item_class if item_class in ("standard_raw", "thick_relic_jumbo", "graded_slab") else "standard_raw"
    default_fees = {"standard_raw": 0.50, "thick_relic_jumbo": 1.00, "graded_slab": 2.00}
    min_floors = {"standard_raw": 0.05, "thick_relic_jumbo": 0.10, "graded_slab": 0.50}

    min_floor = min_floors[cls_key]
    rss_p = round(max(_to_float(rss_price_usd, 0.0), 0.0), 2)
    mode_clean = _clean_str(price_mode).lower() or "rss_simplified"

    if mode_clean == "guest_html":
        fixed_fee = max(_to_float(cfg.get("guest_html_fixed_fee_usd"), 0.25), 0.0)
        if cls_key == "graded_slab" and rss_p >= 200.0:
            markup_pct = _to_float(cfg.get("guest_html_high_slab_markup_pct"), 0.125)
        else:
            markup_pct = _to_float(cfg.get("guest_html_markup_pct"), 0.15)
        if markup_pct > 1.0:
            markup_pct /= 100.0
        markup_pct = max(0.0, min(0.50, markup_pct))
        net_floor = round(max((rss_p - fixed_fee) / (1.0 + markup_pct), min_floor), 2)
        deduction = round(max(rss_p - net_floor, 0.0), 2)
    else:
        deduction = round(max(_to_float(fees.get(cls_key), default_fees[cls_key]), 0.0), 2)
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
        "price_mode": mode_clean,
    }


_AUTO_FAMILY_RE = re.compile(r"\b(?:auto|autograph|autographs|autographed|signed|signature|signatures)\b", re.IGNORECASE)
_RELIC_FAMILY_RE = re.compile(r"\b(?:relic|relics|patch|patches|memorabilia|mem|jersey|bat\s+relic|swatch|glove|helmet)\b", re.IGNORECASE)
_PARALLEL_FAMILY_RE = re.compile(
    r"\b(?:refractor|prizm|prism|foil|holo|diamante|pink|gold|blue|green|orange|purple|red|black|aqua|teal|wave|mojo|"
    r"shimmer|speckle|x-fractor|sepia|negative|camo|ice|atomic|superfractor|printing\s+plate|canary|platinum|magenta|"
    r"emerald|sapphire|ruby|amber|silver|raywave|lava|sonic|checkered|checkerboard)\b",
    re.IGNORECASE,
)
_PRINT_RUN_SLASH_RE = re.compile(r"(?:^|[\s\[\(])(?:\d+\s*/\s*(\d{1,5})|/(\d{1,5}))(?:\b|[\]\)]|$)")


def _classify_card_family(
    set_name: str,
    subset_name: str,
    title: str = "",
    attributes: str = "",
) -> str:
    """
    Strictly isolates card families (`'auto'`, `'relic'`, `'insert'`, `'base'`)
    so 2D cross-ratio interpolation never bridges an Auto or Relic to a non-Auto Base parallel.
    """
    blob = f"{subset_name} {title} {attributes}".strip()
    if _AUTO_FAMILY_RE.search(blob):
        return "auto"
    if _RELIC_FAMILY_RE.search(blob):
        return "relic"
    sub_clean = _clean_str(subset_name).strip("[] ").lower()
    if not sub_clean or sub_clean in ("base", "base set"):
        return "base"
    if _PARALLEL_FAMILY_RE.search(sub_clean) or _PRINT_RUN_SLASH_RE.search(sub_clean):
        return "base"
    return "insert"


def _extract_print_run_hint(
    subset_name: str,
    title: str = "",
    explicit_pr: Any = None,
    set_name: str = "",
) -> Optional[int]:
    """Extracts integer print run from explicit field, `/N` regex, or Set_Pack_Odds.json."""
    if explicit_pr is not None and not isinstance(explicit_pr, bool):
        pr_str = _clean_str(explicit_pr).lstrip("/")
        if pr_str.isdigit() and int(pr_str) > 0:
            return int(pr_str)
    for txt in (subset_name, title):
        m = _PRINT_RUN_SLASH_RE.search(_clean_str(txt))
        if m:
            denom = m.group(1) or m.group(2)
            if denom and denom.isdigit():
                val = int(denom)
                if 1 <= val <= 99999 and val not in (2024, 2025, 2026, 2027):
                    return val
    if set_name and subset_name:
        try:
            from Core.pack_odds_engine import get_subset_rarity_info

            po = get_subset_rarity_info(set_name, subset_name)
            if isinstance(po, Mapping):
                est_pr = _to_int(po.get("print_run") or po.get("estimated_print_run"), 0)
                if est_pr > 0:
                    return est_pr
        except Exception:
            pass
    return None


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
        pricing = compute_comc_net_floor(rss_price, item_class, qty=qty, price_mode="rss_simplified", policy=policy)
        floor_key = make_comc_floor_key(set_name, subset_name, card_num, cond_bucket)
        card_family = _classify_card_family(set_name, subset_name, title_raw)
        pr_hint = _extract_print_run_hint(subset_name, title_raw, set_name=set_name)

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
            "card_family": card_family,
            "print_run_hint": pr_hint,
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
    if not target.is_file() or target.stat().st_size == 0:
        return []
    try:
        with _valuation_store._connect_valuation_cache(target, read_only=True) as conn:
            rows = conn.execute(
                "SELECT * FROM comc_rss_feeds ORDER BY set_name ASC, subset_hint ASC, feed_id ASC"
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            return []
        raise
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(int(d.get("enabled") or 0))
        d["auto_discovered"] = bool(int(d.get("auto_discovered") or 0))
        d["discovery_attempts"] = int(d.get("discovery_attempts") or 0)
        d["discovery_status"] = _clean_str(d.get("discovery_status")) or "active"
        d["next_retry_at"] = _clean_str(d.get("next_retry_at"))
        out.append(d)
    return out


def add_or_update_comc_rss_feed(
    raw_url: str,
    *,
    set_name: str = "",
    subset_hint: str = "",
    ttl_minutes: int = DEFAULT_COMC_TTL_MINUTES,
    enabled: bool = True,
    discovery_status: str = "active",
    auto_discovered: bool = False,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    feed_url = normalize_comc_rss_url(raw_url)
    feed_id = make_comc_feed_id(feed_url)
    eff_set = _clean_str(set_name) or _infer_set_name_from_url(feed_url)
    eff_sub = _clean_str(subset_hint)
    eff_ttl = max(DEFAULT_COMC_TTL_MINUTES, _to_int(ttl_minutes, DEFAULT_COMC_TTL_MINUTES))
    eff_status = _clean_str(discovery_status) or "active"
    now_s = _now_iso(now)

    def _write_feed() -> dict[str, Any]:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO comc_rss_feeds (
                    feed_id, set_name, subset_hint, feed_url, source_url,
                    ttl_minutes, enabled, last_fetched_at, last_item_count, last_error,
                    discovery_status, auto_discovered, discovery_attempts, next_retry_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, '', 0, '', ?, ?, 0, '', ?)
                ON CONFLICT(feed_id) DO UPDATE SET
                    set_name = excluded.set_name,
                    subset_hint = excluded.subset_hint,
                    feed_url = excluded.feed_url,
                    source_url = excluded.source_url,
                    ttl_minutes = excluded.ttl_minutes,
                    enabled = excluded.enabled,
                    discovery_status = excluded.discovery_status,
                    auto_discovered = CASE WHEN comc_rss_feeds.auto_discovered = 1 THEN 1 ELSE excluded.auto_discovered END,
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
                    eff_status,
                    1 if auto_discovered else 0,
                    now_s,
                ),
            )
            row = conn.execute("SELECT * FROM comc_rss_feeds WHERE feed_id = ?", (feed_id,)).fetchone()
            out = dict(row) if row else {"feed_id": feed_id, "set_name": eff_set, "feed_url": feed_url}
            out["enabled"] = bool(int(out.get("enabled", 1)))
            out["auto_discovered"] = bool(int(out.get("auto_discovered", 0)))
            out["discovery_attempts"] = int(out.get("discovery_attempts") or 0)
            out["discovery_status"] = _clean_str(out.get("discovery_status")) or "active"
            out["next_retry_at"] = _clean_str(out.get("next_retry_at"))
            return out

    return _valuation_store._run_sqlite_write_with_retry(_write_feed)


def delete_comc_rss_feed(feed_id: str, *, db_path: Optional[Path | str] = None) -> bool:
    fid = _clean_str(feed_id)
    if not fid:
        return False
    target = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target.is_file():
        return False

    def _del_feed() -> bool:
        with _valuation_store._connect_valuation_cache(target) as conn:
            cur = conn.execute("DELETE FROM comc_rss_feeds WHERE feed_id = ?", (fid,))
            return cur.rowcount > 0

    return _valuation_store._run_sqlite_write_with_retry(_del_feed)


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
        pr_raw = it.get("print_run_hint")
        pr_val = int(pr_raw) if (pr_raw is not None and _to_int(pr_raw, 0) > 0) else None
        ladder_raw = it.get("active_ask_ladder_json")
        if ladder_raw is None and isinstance(it.get("active_ask_ladder"), list):
            ladder_json = json.dumps(it.get("active_ask_ladder"))
        elif isinstance(ladder_raw, str) and ladder_raw.strip():
            ladder_json = ladder_raw.strip()
        else:
            ladder_json = "[]"
        card_fam = _clean_str(it.get("card_family")) or _classify_card_family(
            _clean_str(it.get("set_name")),
            _clean_str(it.get("subset_name")) or "Base",
        )
        detail_ts = _clean_str(it.get("detail_enriched_at"))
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
                ladder_json,
                pr_val,
                card_fam,
                detail_ts,
                now_s,
                now_s,
            )
        )
    if not rows_to_write:
        return {"upserted": 0}

    def _upsert_floors() -> None:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.executemany(
                """
                INSERT INTO comc_checklist_floors (
                    floor_key, set_norm, set_name, subset_norm, subset_name,
                    card_number_norm, card_number, player_norm, player,
                    condition_bucket, rss_price_usd, shipping_deduction_usd,
                    net_floor_usd, qty, comc_url, item_class,
                    active_ask_ladder_json, print_run_hint, card_family, detail_enriched_at,
                    first_seen_at, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    active_ask_ladder_json = CASE WHEN excluded.active_ask_ladder_json != '[]' THEN excluded.active_ask_ladder_json ELSE comc_checklist_floors.active_ask_ladder_json END,
                    print_run_hint = COALESCE(excluded.print_run_hint, comc_checklist_floors.print_run_hint),
                    card_family = excluded.card_family,
                    detail_enriched_at = CASE WHEN excluded.detail_enriched_at != '' THEN excluded.detail_enriched_at ELSE comc_checklist_floors.detail_enriched_at END,
                    last_seen_at = excluded.last_seen_at
                """,
                rows_to_write,
            )

    _valuation_store._run_sqlite_write_with_retry(_upsert_floors)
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

    if not feed_url:
        return {
            "ok": True,
            "feed_id": feed_id,
            "set_name": set_name,
            "skipped": True,
            "reason": _clean_str(feed_row.get("discovery_status")) or "awaiting_comc_listing",
            "upserted": 0,
        }

    http_res = _comc_http_get(
        feed_url,
        transport=transport,
        timeout=15.0,
        source="comc_rss",
        accept="application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
        extra_meta={"feed_id": feed_id, "set_name": set_name},
    )
    if http_res.get("isolated_blocked"):
        return {
            "ok": False,
            "feed_id": feed_id,
            "set_name": set_name,
            "skipped": True,
            "reason": "isolated_no_network",
            "upserted": 0,
        }

    xml_text = str(http_res.get("text") or "")
    err_msg = str(http_res.get("error") or "") if not http_res.get("ok") else ""

    now_s = _now_iso(ref_now)
    if err_msg:
        def _mark_feed_err() -> None:
            with _valuation_store._connect_valuation_cache(db_path) as conn:
                conn.execute(
                    "UPDATE comc_rss_feeds SET last_error = ?, updated_at = ? WHERE feed_id = ?",
                    (err_msg[:300], now_s, feed_id),
                )

        _valuation_store._run_sqlite_write_with_retry(_mark_feed_err)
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

    def _mark_feed_ok() -> None:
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

    _valuation_store._run_sqlite_write_with_retry(_mark_feed_ok)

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


def format_comc_sync_summary_message(sync_res: Mapping[str, Any]) -> str:
    """Formats a clear user-facing COMC sync summary distinguishing TTL-skipped fresh feeds from failures."""
    synced = int(sync_res.get("feeds_synced") or 0)
    total = int(sync_res.get("feeds_total") or 0)
    skipped = int(sync_res.get("feeds_skipped") or 0)
    failed = int(sync_res.get("feeds_failed") or 0)
    upserted = int(sync_res.get("total_upserted") or 0)
    notes: list[str] = []
    if skipped > 0:
        notes.append(f"{skipped} fresh/TTL skipped")
    if failed > 0:
        notes.append(f"{failed} failed")
    note_str = f" ({', '.join(notes)})" if notes else ""
    return f"Synced {synced}/{total} feed(s){note_str}, upserted {upserted} floor(s)."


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
        if (
            (f["feed_id"] in want_ids if want_ids else bool(f.get("enabled", True)))
            and bool(_clean_str(f.get("feed_url")))
            and (_clean_str(f.get("discovery_status")) or "active") == "active"
        )
    ]

    eff_delay = 0.0 if transport is not None else max(DEFAULT_COMC_DELAY_SECONDS, float(delay_seconds or DEFAULT_COMC_DELAY_SECONDS))
    results: list[dict[str, Any]] = []
    synced_count = 0
    skipped_count = 0
    ttl_skipped_count = 0
    failed_count = 0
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
            if res.get("reason") == "ttl_cooldown_active":
                ttl_skipped_count += 1
        elif res.get("ok"):
            synced_count += 1
            total_upserted += int(res.get("upserted") or 0)
            if transport is None:
                did_live_http = True
        else:
            failed_count += 1
            if transport is None and res.get("reason") != "isolated_no_network":
                did_live_http = True

    out = {
        "ok": True,
        "feeds_total": total_n,
        "feeds_synced": synced_count,
        "feeds_skipped": skipped_count,
        "feeds_ttl_skipped": ttl_skipped_count,
        "feeds_failed": failed_count,
        "total_upserted": total_upserted,
        "results": results,
    }
    out["message"] = format_comc_sync_summary_message(out)
    return out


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

    rows: list[Any] = []
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM comc_checklist_floors
                    WHERE set_norm = ? AND subset_norm = ? AND card_number_norm = ?
                    """,
                    (set_n, sub_n, num_n),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                raise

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
    try:
        ladder = json.loads(chosen.get("active_ask_ladder_json") or "[]")
        chosen["active_ask_ladder"] = ladder if isinstance(ladder, list) else []
    except Exception:
        chosen["active_ask_ladder"] = []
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
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return empty_res

    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    try:
        with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
            rows = conn.execute(
                """
                SELECT card_number_norm, player_norm, net_floor_usd, last_seen_at
                FROM comc_checklist_floors
                WHERE set_norm = ? AND subset_norm = ? AND condition_bucket = 'RAW_NM_MT'
                """,
                (set_n, sub_n),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            return empty_res
        raise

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
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return {"sets": [], "total_cards_cached": 0}

    set_n_filter = _norm_set(set_name) if _clean_str(set_name) else ""
    try:
        with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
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
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            return {"sets": [], "total_cards_cached": 0}
        raise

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


# ==============================================================================
# Auto-Discovery & Pre-Release Guard (24h Directory Cache + ParentSetPath)
# ==============================================================================
def get_local_checklist_row_count(set_name: str) -> int:
    """
    Checks `Set_Checklists/<sanitized_set>.csv` (and `Master_Checklist.csv` fallback)
    for `rows > 0`. Returns 0 when the set has no checklist rows yet (pre-release).
    """
    s_clean = _clean_str(set_name)
    if not s_clean:
        return 0
    s_norm = _norm_set(s_clean)

    # 1. Check per-set checklist CSVs across read dirs
    try:
        san = _cfg.sanitize_filename_part(s_clean)
        cand_dirs = _cfg.get_set_checklists_read_dirs() if hasattr(_cfg, "get_set_checklists_read_dirs") else [_cfg.SET_CHECKLISTS_DIR]
        for d_raw in cand_dirs:
            d = Path(d_raw)
            if not d.is_dir():
                continue
            direct_p = d / f"{san}.csv"
            matched_file: Optional[Path] = direct_p if direct_p.is_file() else None
            if matched_file is None:
                for p in d.glob("*.csv"):
                    if _norm_set(p.stem.replace("_", " ")) == s_norm:
                        matched_file = p
                        break
            if matched_file is not None and matched_file.is_file():
                try:
                    with open(matched_file, "r", encoding="utf-8-sig", newline="") as fh:
                        reader = csv.reader(fh)
                        header = next(reader, None)
                        if header:
                            cnt = sum(1 for row in reader if any(str(c).strip() for c in row))
                            if cnt > 0:
                                return cnt
                except Exception:
                    pass
    except Exception:
        pass

    # 2. Fallback to Master_Checklist.csv (plus Prod fallback in Sandbox mode)
    try:
        master_cands: list[Path] = []
        raw_master = getattr(_cfg, "CHECKLIST_PATH", "")
        if raw_master:
            master_p = Path(raw_master)
            master_cands.append(master_p)
            if getattr(_cfg, "is_sandbox_write_redirect_active", lambda: False)():
                prod_master = _cfg.get_prod_fallback_path(master_p, const_name="CHECKLIST_PATH")
                if prod_master is not None and prod_master not in master_cands:
                    master_cands.append(prod_master)
        for master_p in master_cands:
            if not master_p.is_file():
                continue
            with open(master_p, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                cnt = 0
                for row in reader:
                    if _norm_set(row.get("Set") or "") == s_norm:
                        cnt += 1
                if cnt > 0:
                    return cnt
    except Exception:
        pass

    return 0


def _infer_comc_sport_and_year(
    set_name: str,
    sport_hint: str = "",
    year_hint: str = "",
) -> tuple[str, str]:
    s_clean = _clean_str(set_name)
    s_low = s_clean.lower()

    # Year: prefer split year like 2025-26, then 4-digit year
    yr = _clean_str(year_hint)
    if not yr:
        m_split = re.search(r"\b((?:19|20)\d{2}-\d{2,4})\b", s_clean)
        if m_split:
            yr = m_split.group(1)
        else:
            m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", s_clean)
            yr = m_yr.group(1) if m_yr else str(datetime.now(timezone.utc).year)

    sp_raw = _clean_str(sport_hint).lower()
    if sp_raw in _COMC_SPORT_PATH_MAP:
        return _COMC_SPORT_PATH_MAP[sp_raw], yr

    for kw, comc_sp in (
        ("formula 1", "Racing"),
        ("f1", "Racing"),
        ("nascar", "Racing"),
        ("indycar", "Racing"),
        ("racing", "Racing"),
        ("baseball", "Baseball"),
        ("bowman", "Baseball"),
        ("basketball", "Basketball"),
        ("wnba", "Basketball"),
        ("nba", "Basketball"),
        ("football", "Football"),
        ("nfl", "Football"),
        ("hockey", "Hockey"),
        ("nhl", "Hockey"),
        ("soccer", "Soccer"),
        ("uefa", "Soccer"),
        ("fifa", "Soccer"),
        ("premier league", "Soccer"),
        ("mls", "Soccer"),
        ("marvel", "Marvel"),
        ("non-sports", "Non-Sports"),
        ("golf", "Golf"),
        ("tennis", "Tennis"),
        ("wrestling", "Wrestling"),
        ("wwe", "Wrestling"),
        ("ufc", "MMA"),
        ("mma", "MMA"),
        ("pokemon", "Gaming"),
        ("magic", "Gaming"),
    ):
        if re.search(rf"\b{re.escape(kw)}\b", s_low):
            return comc_sp, yr

    return "Baseball", yr


def build_deterministic_comc_parent_set_path(sport: str, year: str, set_name: str) -> str:
    """
    Deterministic COMC `ParentSetPath` fallback:
      e.g. `("Racing", "2026", "2026 Topps Chrome Formula 1")` -> `"Racing/2026/Topps_Chrome_Formula_1"`
      `&` -> `__`, spaces -> `_`, strips leading year and trailing sport word (`Baseball`, `Racing`, etc.).
    """
    sp_path = _COMC_SPORT_PATH_MAP.get(_clean_str(sport).lower(), _clean_str(sport) or "Baseball")
    yr = _clean_str(year)
    name = _clean_str(set_name)
    if yr and name.startswith(yr):
        name = name[len(yr):].strip()
    # Strip trailing sport word if present (e.g. "2026 Topps Baseball" -> "Topps")
    name = re.sub(
        r"\s+(?:Baseball|Basketball|Football|Hockey|Racing|Soccer|Non-Sports|Golf|Tennis|Wrestling|MMA|Gaming)$",
        "",
        name,
        flags=re.IGNORECASE,
    ).strip()
    name = re.sub(r"\s*&\s*", " __AMP__ ", name)
    name = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")
    name = re.sub(r"_+", "_", name)
    name = name.replace("_AMP_", "__")
    name = re.sub(r"_{3,}", "__", name)
    return f"{sp_path}/{yr}/{name}" if (yr and name) else name


def _parse_comc_directory_html(html_text: str, sport: str, year: str) -> list[dict[str, str]]:
    """Extracts unique product-level `/Cards/{Sport}/{Year}/{Set_Slug}` entries from COMC directory HTML."""
    if not html_text:
        return []
    sp_path = _COMC_SPORT_PATH_MAP.get(_clean_str(sport).lower(), _clean_str(sport))
    entries_by_slug: dict[str, dict[str, str]] = {}
    soup = BeautifulSoup(html_text, "html.parser")
    pat = re.compile(rf"^/Cards/{re.escape(sp_path)}/{re.escape(year)}/([^/?#]+)", re.IGNORECASE)
    for a_tag in soup.find_all("a", href=True):
        href = _clean_str(a_tag.get("href"))
        m = pat.match(href)
        if not m:
            continue
        raw_slug = unquote_plus(m.group(1)).strip()
        if "_-_" in raw_slug:
            raw_slug = raw_slug.split("_-_", 1)[0]
        if not raw_slug or raw_slug in entries_by_slug:
            continue
        label = _clean_str(a_tag.get_text(" ", strip=True)) or raw_slug.replace("__", " & ").replace("_", " ")
        entries_by_slug[raw_slug] = {
            "slug": raw_slug,
            "parent_set_path": f"{sp_path}/{year}/{raw_slug}",
            "title": label,
            "url": f"https://www.comc.com/Cards/{sp_path}/{year}/{raw_slug}",
        }
    return list(entries_by_slug.values())


def fetch_comc_year_directory(
    sport: str,
    year: str,
    *,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Fetches and 24h-caches `https://www.comc.com/Cards/{Sport}/{Year}` in SQLite
    `comc_year_directory_cache`.
    """
    sp_path = _COMC_SPORT_PATH_MAP.get(_clean_str(sport).lower(), _clean_str(sport) or "Baseball")
    yr = _clean_str(year)
    dir_key = f"{sp_path.lower()}|{yr}"
    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    if not force:
        target_db = _valuation_store.get_valuation_cache_db_path(db_path)
        if target_db.is_file() and target_db.stat().st_size > 0:
            try:
                with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                    row = conn.execute(
                        "SELECT entries_json, expires_at FROM comc_year_directory_cache WHERE dir_key = ?",
                        (dir_key,),
                    ).fetchone()
                    if row:
                        try:
                            exp_dt = datetime.fromisoformat(str(row["expires_at"]))
                            if exp_dt.tzinfo is None:
                                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                            if ref_now < exp_dt:
                                entries = json.loads(row["entries_json"])
                                if isinstance(entries, list):
                                    return {
                                        "ok": True,
                                        "cache_hit": True,
                                        "http_calls": 0,
                                        "dir_key": dir_key,
                                        "entries": entries,
                                    }
                        except Exception:
                            pass
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                    raise

    dir_url = f"https://www.comc.com/Cards/{sp_path}/{yr}"
    http_res = _comc_http_get(
        dir_url,
        transport=transport,
        timeout=15.0,
        source="comc_directory",
        accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        extra_meta={"sport": sp_path, "year": yr},
    )
    if http_res.get("isolated_blocked"):
        return {
            "ok": False,
            "cache_hit": False,
            "http_calls": 0,
            "dir_key": dir_key,
            "entries": [],
            "reason": "isolated_no_network",
        }
    if not http_res.get("ok"):
        return {
            "ok": False,
            "cache_hit": False,
            "http_calls": 1,
            "dir_key": dir_key,
            "entries": [],
            "cloudflare_blocked": bool(http_res.get("cloudflare_blocked")),
            "error": str(http_res.get("error") or ""),
        }

    entries = _parse_comc_directory_html(str(http_res.get("text") or ""), sp_path, yr)
    fetched_s = _now_iso(ref_now)
    expires_s = _now_iso(ref_now + timedelta(hours=DEFAULT_COMC_DIR_TTL_HOURS))
    def _write_dir_cache() -> None:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO comc_year_directory_cache (dir_key, sport, year, entries_json, fetched_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(dir_key) DO UPDATE SET
                    entries_json = excluded.entries_json,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at
                """,
                (dir_key, sp_path, yr, json.dumps(entries), fetched_s, expires_s),
            )

    _valuation_store._run_sqlite_write_with_retry(_write_dir_cache)
    return {
        "ok": True,
        "cache_hit": False,
        "http_calls": 1,
        "dir_key": dir_key,
        "entries": entries,
    }


def _match_set_to_directory_entries(set_name: str, year: str, entries: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Matches `set_name` against directory entries via token overlap + `SequenceMatcher >= 0.78`."""
    if not entries:
        return None
    clean_target = _clean_str(set_name)
    if year and clean_target.startswith(year):
        clean_target_noyr = clean_target[len(year):].strip()
    else:
        clean_target_noyr = clean_target
    target_norm = _norm_set(clean_target_noyr)
    target_toks = {t for t in target_norm.split() if len(t) >= 2}
    brand_tok = target_norm.split()[0] if target_norm.split() else ""

    best_score = 0.0
    best_path: Optional[str] = None
    for ent in entries:
        if not isinstance(ent, Mapping):
            continue
        psp = _clean_str(ent.get("parent_set_path"))
        slug = _clean_str(ent.get("slug")).replace("__", " & ").replace("_", " ")
        title = _clean_str(ent.get("title")) or slug
        cand_clean = title
        if year and cand_clean.startswith(year):
            cand_clean = cand_clean[len(year):].strip()
        cand_norm = _norm_set(cand_clean)
        if not cand_norm:
            continue
        if brand_tok and brand_tok not in cand_norm.split():
            continue
        seq_ratio = SequenceMatcher(None, target_norm, cand_norm).ratio()
        cand_toks = {t for t in cand_norm.split() if len(t) >= 2}
        jaccard = len(target_toks & cand_toks) / max(1, len(target_toks | cand_toks))
        score = 0.65 * seq_ratio + 0.35 * jaccard
        if seq_ratio >= 0.78 or (jaccard >= 0.75 and seq_ratio >= 0.70):
            if score > best_score:
                best_score = score
                best_path = psp
    return best_path


def _upsert_pending_comc_feed(
    set_name: str,
    *,
    status: str,
    attempts: int,
    next_retry_at: str,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    feed_id = make_comc_pending_feed_id(set_name)
    now_s = _now_iso(now)
    with _valuation_store._connect_valuation_cache(db_path) as conn:
        conn.execute(
            """
            INSERT INTO comc_rss_feeds (
                feed_id, set_name, subset_hint, feed_url, source_url,
                ttl_minutes, enabled, last_fetched_at, last_item_count, last_error,
                discovery_status, auto_discovered, discovery_attempts, next_retry_at, updated_at
            )
            VALUES (?, ?, '', '', '', 60, 0, '', 0, '', ?, 1, ?, ?, ?)
            ON CONFLICT(feed_id) DO UPDATE SET
                set_name = excluded.set_name,
                enabled = 0,
                last_error = '',
                discovery_status = excluded.discovery_status,
                auto_discovered = 1,
                discovery_attempts = excluded.discovery_attempts,
                next_retry_at = excluded.next_retry_at,
                updated_at = excluded.updated_at
            """,
            (feed_id, _clean_str(set_name), status, int(attempts), next_retry_at, now_s),
        )
        row = conn.execute("SELECT * FROM comc_rss_feeds WHERE feed_id = ?", (feed_id,)).fetchone()
        out = dict(row) if row else {"feed_id": feed_id, "set_name": set_name, "discovery_status": status}
        out["enabled"] = False
        out["auto_discovered"] = True
        out["discovery_attempts"] = int(out.get("discovery_attempts") or attempts)
        return out


def discover_comc_feed_for_set(
    set_name: str,
    *,
    sport: str = "",
    year: str = "",
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Auto-discovers a product-level COMC `/SearchFeed?Year=...&ParentSetPath=...` feed
    for `set_name`:
      1. Pre-Release Guard: if local checklist has 0 rows, sets `awaiting_checklist`
         with 0 HTTP calls and 0 errors.
      2. Queries 24h-cached `/{Sport}/{Year}` directory (with deterministic fallback).
      3. Verifies `/SearchFeed` returns HTTP 200 and >= 1 parsed `<item>`.
      4. If not listed yet on COMC, sets `awaiting_comc_listing` (`+3d` / `+14d` retry,
         or `manual_review` after 10 attempts) with 0 error alerts.
    """
    s_clean = _clean_str(set_name)
    if not s_clean:
        return {"ok": True, "set_name": "", "status": "skipped", "http_calls": 0}

    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    # 1. Pre-Release Guard: never hit COMC if local checklist has 0 rows
    chk_rows = get_local_checklist_row_count(s_clean)
    if chk_rows <= 0:
        pending = _upsert_pending_comc_feed(
            s_clean,
            status="awaiting_checklist",
            attempts=0,
            next_retry_at="",
            db_path=db_path,
            now=ref_now,
        )
        return {
            "ok": True,
            "set_name": s_clean,
            "status": "awaiting_checklist",
            "checklist_rows": 0,
            "http_calls": 0,
            "feed": pending,
        }

    # Check existing feed state
    s_norm = _norm_set(s_clean)
    existing_feeds = list_comc_rss_feeds(db_path=db_path)
    for ef in existing_feeds:
        if _norm_set(ef.get("set_name") or "") == s_norm:
            st_e = _clean_str(ef.get("discovery_status")) or "active"
            if st_e == "active" and _clean_str(ef.get("feed_url")):
                return {
                    "ok": True,
                    "set_name": s_clean,
                    "status": "active",
                    "already_active": True,
                    "checklist_rows": chk_rows,
                    "http_calls": 0,
                    "feed": ef,
                }
            if not force:
                if st_e == "manual_review":
                    return {
                        "ok": True,
                        "set_name": s_clean,
                        "status": "manual_review",
                        "skipped": True,
                        "checklist_rows": chk_rows,
                        "http_calls": 0,
                        "feed": ef,
                    }
                retry_s = _clean_str(ef.get("next_retry_at"))
                if retry_s:
                    try:
                        retry_dt = datetime.fromisoformat(retry_s)
                        if retry_dt.tzinfo is None:
                            retry_dt = retry_dt.replace(tzinfo=timezone.utc)
                        if ref_now < retry_dt:
                            return {
                                "ok": True,
                                "set_name": s_clean,
                                "status": st_e,
                                "skipped": True,
                                "reason": "retry_cooldown_active",
                                "next_retry_at": retry_s,
                                "checklist_rows": chk_rows,
                                "http_calls": 0,
                                "feed": ef,
                            }
                    except Exception:
                        pass

    if _is_isolated_no_network_mode(transport):
        return {
            "ok": False,
            "set_name": s_clean,
            "status": "isolated_no_network",
            "skipped": True,
            "http_calls": 0,
        }

    sp_path, yr = _infer_comc_sport_and_year(s_clean, sport_hint=sport, year_hint=year)
    http_calls = 0

    dir_res = fetch_comc_year_directory(
        sp_path,
        yr,
        transport=transport,
        db_path=db_path,
        force=False,
        now=ref_now,
    )
    http_calls += int(dir_res.get("http_calls") or 0)
    matched_psp = _match_set_to_directory_entries(s_clean, yr, dir_res.get("entries") or [])
    det_psp = build_deterministic_comc_parent_set_path(sp_path, yr, s_clean)

    candidates: list[str] = []
    for c in (matched_psp, det_psp):
        if c and c not in candidates:
            candidates.append(c)

    found_feed_url = ""
    found_parsed: Optional[dict[str, Any]] = None
    for cand_psp in candidates:
        probe_url = urlunsplit((
            "https",
            "www.comc.com",
            "/SearchFeed",
            urlencode([("Year", yr), ("ParentSetPath", cand_psp), ("PageSize", "100"), ("Sort", "r")]),
            "",
        ))
        http_res = _comc_http_get(
            probe_url,
            transport=transport,
            timeout=15.0,
            source="comc_rss_discover",
            accept="application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
            extra_meta={"set_name": s_clean, "parent_set_path": cand_psp},
        )
        http_calls += 1
        if http_res.get("ok") and str(http_res.get("text") or "").strip():
            try:
                parsed = parse_comc_rss_xml(
                    str(http_res["text"]),
                    set_name_hint=s_clean,
                    policy=policy,
                )
                if parsed.get("parsed_count", 0) >= 1:
                    found_feed_url = probe_url
                    found_parsed = parsed
                    break
            except Exception:
                continue

    if found_feed_url and found_parsed is not None:
        # Remove any pending placeholder row for this set
        pend_id = make_comc_pending_feed_id(s_clean)
        delete_comc_rss_feed(pend_id, db_path=db_path)

        feed_rec = add_or_update_comc_rss_feed(
            found_feed_url,
            set_name=s_clean,
            ttl_minutes=found_parsed.get("ttl_minutes", DEFAULT_COMC_TTL_MINUTES),
            enabled=True,
            discovery_status="active",
            auto_discovered=True,
            db_path=db_path,
            now=ref_now,
        )
        up_res = upsert_comc_checklist_floors(found_parsed["items"], db_path=db_path, now=ref_now)
        now_s = _now_iso(ref_now)
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                UPDATE comc_rss_feeds
                SET last_fetched_at = ?, last_item_count = ?, last_error = '', updated_at = ?
                WHERE feed_id = ?
                """,
                (now_s, found_parsed["parsed_count"], now_s, feed_rec["feed_id"]),
            )
        feed_rec["last_fetched_at"] = now_s
        feed_rec["last_item_count"] = found_parsed["parsed_count"]
        return {
            "ok": True,
            "set_name": s_clean,
            "status": "active",
            "checklist_rows": chk_rows,
            "http_calls": http_calls,
            "parsed_count": found_parsed["parsed_count"],
            "upserted": up_res["upserted"],
            "feed": feed_rec,
        }

    # Checklist exists (> 0 rows), but COMC has 0 items / not listed yet
    prev_attempts = 0
    pend_id = make_comc_pending_feed_id(s_clean)
    for ef in existing_feeds:
        if ef.get("feed_id") == pend_id:
            prev_attempts = int(ef.get("discovery_attempts") or 0)
            break
    new_attempts = prev_attempts + 1
    if new_attempts >= 10:
        next_status = "manual_review"
        next_retry_s = ""
    else:
        next_status = "awaiting_comc_listing"
        yr_num = _to_int(yr[:4], ref_now.year)
        retry_days = 3 if yr_num >= ref_now.year else 14
        next_retry_s = _now_iso(ref_now + timedelta(days=retry_days))

    pending_rec = _upsert_pending_comc_feed(
        s_clean,
        status=next_status,
        attempts=new_attempts,
        next_retry_at=next_retry_s,
        db_path=db_path,
        now=ref_now,
    )
    return {
        "ok": True,
        "set_name": s_clean,
        "status": next_status,
        "checklist_rows": chk_rows,
        "http_calls": http_calls,
        "discovery_attempts": new_attempts,
        "next_retry_at": next_retry_s,
        "feed": pending_rec,
    }


def _load_tracked_set_candidates() -> list[dict[str, str]]:
    """Loads tracked sets cleanly from `Core.scraper_engine` (handling dict or list formats)."""
    candidates: list[dict[str, str]] = []
    seen_norm: set[str] = set()
    try:
        import Core.scraper_engine as _se

        meta = _se.load_tracked_sets_meta(prioritize=False)
        if isinstance(meta, Mapping):
            for _u, m in meta.items():
                if not isinstance(m, Mapping):
                    continue
                sn = _clean_str(m.get("checklist_set_name") or _clean_str(m.get("folder_name")).replace("_", " "))
                if not sn or _norm_set(sn) in seen_norm:
                    continue
                seen_norm.add(_norm_set(sn))
                candidates.append({
                    "set_name": sn,
                    "sport": _clean_str(m.get("sport")),
                    "year": _clean_str(m.get("year")),
                })
    except Exception:
        pass

    if not candidates:
        try:
            tf_cands: list[Path] = []
            raw_tf = getattr(_cfg, "TRACKING_FILE", "")
            if raw_tf:
                tf = Path(raw_tf)
                tf_cands.append(tf)
                if getattr(_cfg, "is_sandbox_write_redirect_active", lambda: False)():
                    prod_tf = _cfg.get_prod_fallback_path(tf, const_name="TRACKING_FILE")
                    if prod_tf is not None and prod_tf not in tf_cands:
                        tf_cands.append(prod_tf)
            for tf in tf_cands:
                if not tf.is_file():
                    continue
                raw = json.loads(tf.read_text(encoding="utf-8-sig"))
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, Mapping):
                            sn = _clean_str(item.get("checklist_set_name") or item.get("Folder_Name") or item.get("folder_name") or "").replace("_", " ")
                            sp_v = _clean_str(item.get("Sport") or item.get("sport"))
                            yr_v = _clean_str(item.get("Year") or item.get("year"))
                        else:
                            sn = _clean_str(item)
                            sp_v = ""
                            yr_v = ""
                        if sn and _norm_set(sn) not in seen_norm:
                            seen_norm.add(_norm_set(sn))
                            candidates.append({"set_name": sn, "sport": sp_v, "year": yr_v})
                elif isinstance(raw, Mapping):
                    for _u, val in raw.items():
                        if isinstance(val, Mapping):
                            sn = _clean_str(val.get("checklist_set_name") or _clean_str(val.get("folder_name") or val.get("Folder_Name")).replace("_", " "))
                            sp_v = _clean_str(val.get("sport") or val.get("Sport"))
                            yr_v = _clean_str(val.get("year") or val.get("Year"))
                        else:
                            sn = _clean_str(val).replace("_", " ")
                            sp_v = ""
                            yr_v = ""
                        if sn and _norm_set(sn) not in seen_norm:
                            seen_norm.add(_norm_set(sn))
                            candidates.append({"set_name": sn, "sport": sp_v, "year": yr_v})
                if candidates:
                    break
        except Exception:
            pass
    return candidates


def discover_comc_feeds_for_tracked_sets(
    *,
    set_names: Optional[Sequence[str]] = None,
    force: bool = False,
    delay_seconds: float = DEFAULT_COMC_DELAY_SECONDS,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    """
    Runs COMC feed auto-discovery for tracked sets (or explicit `set_names`) politely
    with `>= 2.5s` delay between live HTTP requests (`0s` with mocked `transport` or
    when `http_calls == 0`).
    """
    if set_names:
        targets = [{"set_name": _clean_str(s), "sport": "", "year": ""} for s in set_names if _clean_str(s)]
    else:
        targets = _load_tracked_set_candidates()

    eff_delay = 0.0 if transport is not None else max(DEFAULT_COMC_DELAY_SECONDS, float(delay_seconds or DEFAULT_COMC_DELAY_SECONDS))
    results: list[dict[str, Any]] = []
    counts = {
        "active": 0,
        "awaiting_checklist": 0,
        "awaiting_comc_listing": 0,
        "manual_review": 0,
        "skipped": 0,
    }
    error_count = 0
    did_live_http = False
    total_n = len(targets)

    for idx, item in enumerate(targets, start=1):
        sn = item["set_name"]
        if progress_cb is not None:
            try:
                progress_cb(idx, total_n, sn)
            except Exception:
                pass
        if did_live_http and eff_delay > 0.0:
            time.sleep(eff_delay)

        res = discover_comc_feed_for_set(
            sn,
            sport=item.get("sport", ""),
            year=item.get("year", ""),
            transport=transport,
            db_path=db_path,
            policy=policy,
            force=force,
            now=now,
        )
        results.append(res)
        if res.get("ok") is False or bool(res.get("error")):
            error_count += 1
        st = str(res.get("status") or "skipped")
        if st in counts:
            counts[st] += 1
        else:
            counts["skipped"] += 1
        if transport is None and int(res.get("http_calls") or 0) > 0:
            did_live_http = True

    return {
        "ok": True,
        "tracked_sets_scanned": total_n,
        "total_sets": total_n,
        "active": counts["active"],
        "discovered_active": counts["active"],
        "awaiting_checklist": counts["awaiting_checklist"],
        "awaiting_comc": counts["awaiting_comc_listing"],
        "awaiting_comc_listing": counts["awaiting_comc_listing"],
        "manual_review": counts["manual_review"],
        "errors": error_count,
        "results": results,
    }


# ==============================================================================
# 2D Cross-Player / Cross-Parallel Matrix Interpolation & 1D Elasticity
# ==============================================================================
def estimate_comc_cross_ratio_value(
    card: Mapping[str, Any],
    *,
    db_path: Optional[Path | str] = None,
    max_age_days: int = DEFAULT_COMC_MAX_AGE_DAYS,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """
    2D Cross-Player / Cross-Parallel Matrix Interpolation (Tier A) with
    1D Intra-Player Print-Run Elasticity Fallback (Tier B).

    Strictly isolates comparisons within the same `set_norm`, `card_family`
    (`base` | `auto` | `relic` | `insert`), and `condition_bucket`.
    """
    if not isinstance(card, Mapping):
        return None
    cfg = _get_comc_policy(policy)
    if not bool(cfg.get("enabled", True)) or not bool(cfg.get("cross_ratio_interpolation_enabled", True)):
        return None

    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if not target_db.is_file():
        return None

    set_val = _clean_str(card.get("Set") or card.get("set"))
    sub_val = _clean_str(card.get("Subset") or card.get("Subset_Parallel") or card.get("subset") or "Base")
    num_val = _clean_str(card.get("Card Number") or card.get("Card_Number") or card.get("card_number"))
    player_val = _clean_str(card.get("Player") or card.get("player"))
    attrs_val = _clean_str(card.get("Attributes") or card.get("attributes"))
    if not set_val or not (player_val or num_val):
        return None

    set_n = _norm_set(set_val)
    target_sub_n = _norm_subset(sub_val, set_val)
    target_num_n = _norm_card_num(num_val)
    target_pl_n = _norm_player(player_val)
    target_family = _classify_card_family(set_val, sub_val, attributes=attrs_val)
    target_cond = "GRADED" if is_card_graded(card) else "RAW_NM_MT"
    target_pr = _extract_print_run_hint(
        sub_val,
        explicit_pr=card.get("Print_Run") or card.get("Print Run") or card.get("print_run"),
        set_name=set_val,
    )

    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    eff_max_age = max(1, int(max_age_days or DEFAULT_COMC_MAX_AGE_DAYS))

    try:
        with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
            rows = conn.execute(
                """
                SELECT subset_norm, subset_name, card_number_norm, player_norm, player,
                       condition_bucket, net_floor_usd, qty, print_run_hint, card_family, last_seen_at
                FROM comc_checklist_floors
                WHERE set_norm = ? AND card_family = ? AND condition_bucket = ?
                """,
                (set_n, target_family, target_cond),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
            rows = []
        else:
            raise

    fresh: list[dict[str, Any]] = []
    for r in rows:
        age_d = _age_days_from_iso(str(r["last_seen_at"] or ""), ref_now)
        if age_d is not None and age_d > float(eff_max_age):
            continue
        net_v = float(r["net_floor_usd"] or 0.0)
        if net_v <= 0.0:
            continue
        sub_r_name = str(r["subset_name"] or "Base")
        pr_h = r["print_run_hint"]
        pr_int = int(pr_h) if pr_h is not None and int(pr_h) > 0 else _extract_print_run_hint(sub_r_name, set_name=set_val)
        fresh.append({
            "subset_norm": str(r["subset_norm"] or "BASE"),
            "subset_name": sub_r_name,
            "card_number_norm": str(r["card_number_norm"] or ""),
            "player_norm": str(r["player_norm"] or ""),
            "player": str(r["player"] or ""),
            "net_floor_usd": net_v,
            "qty": max(1, int(r["qty"] or 1)),
            "print_run": pr_int,
        })

    if not fresh:
        return None

    def _is_target_player(row: Mapping[str, Any]) -> bool:
        if target_pl_n and row["player_norm"]:
            if row["player_norm"] == target_pl_n or _player_tokens_match(player_val, row["player"]):
                return True
        if target_num_n and row["card_number_norm"] == target_num_n and not target_pl_n:
            return True
        return False

    # Build Player A's known subsets {subset_norm: row} and Peer players {peer_key: {subset_norm: row}}
    player_a_map: dict[str, dict[str, Any]] = {}
    peers_map: dict[str, dict[str, dict[str, Any]]] = {}
    for row in fresh:
        sn_k = row["subset_norm"]
        if _is_target_player(row):
            prev_a = player_a_map.get(sn_k)
            if prev_a is None or row["net_floor_usd"] < prev_a["net_floor_usd"]:
                player_a_map[sn_k] = row
        else:
            p_key = row["player_norm"] or row["card_number_norm"]
            if not p_key:
                continue
            p_dict = peers_map.setdefault(p_key, {})
            prev_p = p_dict.get(sn_k)
            if prev_p is None or row["net_floor_usd"] < prev_p["net_floor_usd"]:
                p_dict[sn_k] = row

    # Tier A: 2D Cross-Player Matrix Ratio
    estimates: list[float] = []
    weights: list[float] = []
    peer_names_used: set[str] = set()
    shared_subsets_used: set[str] = set()
    sample_peers: list[dict[str, Any]] = []

    for peer_key, peer_subs in peers_map.items():
        if target_sub_n not in peer_subs:
            continue
        p_bt = peer_subs[target_sub_n]["net_floor_usd"]
        qty_bt = peer_subs[target_sub_n]["qty"]
        peer_label = peer_subs[target_sub_n]["player"] or peer_key

        for s_norm, a_row in player_a_map.items():
            if s_norm == target_sub_n or s_norm not in peer_subs:
                continue
            p_as = a_row["net_floor_usd"]
            p_bs = peer_subs[s_norm]["net_floor_usd"]
            if p_as <= 0.0 or p_bs <= 0.0:
                continue

            implied = p_as * (p_bt / p_bs)

            # Rarity-proximity weight
            s_pr = a_row.get("print_run") or peer_subs[s_norm].get("print_run")
            if target_pr and s_pr and target_pr > 0 and s_pr > 0:
                w_rarity = 1.0 / (1.0 + abs(math.log(float(s_pr) / float(target_pr))))
            elif s_norm == "BASE":
                w_rarity = 0.25 if p_bs < 1.25 else 0.45
            else:
                w_rarity = 0.65

            # Price-tier proximity weight
            w_tier = 1.0 / (1.0 + abs(math.log(max(p_as, 0.05) / max(p_bs, 0.05))))

            # Supply confidence weight
            qty_min = min(a_row["qty"], peer_subs[s_norm]["qty"], qty_bt)
            w_supply = 1.15 if qty_min >= 2 else 1.0

            w_total = max(0.01, w_rarity * w_tier * w_supply)
            estimates.append(implied)
            weights.append(w_total)
            peer_names_used.add(peer_label)
            shared_subsets_used.add(a_row["subset_name"])
            sample_peers.append({
                "peer_player": peer_label,
                "shared_subset": a_row["subset_name"],
                "peer_target_usd": round(p_bt, 2),
                "peer_shared_usd": round(p_bs, 2),
                "player_shared_usd": round(p_as, 2),
                "implied_usd": round(implied, 2),
                "weight": round(w_total, 4),
            })

    if estimates:
        est_med = compute_weighted_percentile(estimates, 50.0, weights=weights)
        low_p25 = compute_weighted_percentile(estimates, 25.0, weights=weights)
        high_p75 = compute_weighted_percentile(estimates, 75.0, weights=weights)
        n_peers = len(peer_names_used)
        n_pairs = len(estimates)
        conf = "comc_matrix_high" if n_peers >= 3 else ("comc_matrix_med" if n_peers >= 2 else "comc_matrix_low")
        sample_peers.sort(key=lambda x: -x["weight"])
        return {
            "estimated_usd": round(max(est_med, 0.05), 2),
            "low_usd": round(max(low_p25, 0.05), 2),
            "high_usd": round(max(high_p75, est_med), 2),
            "method": "comc_cross_ratio",
            "card_family": target_family,
            "peer_count": n_peers,
            "pair_count": n_pairs,
            "shared_subsets": sorted(shared_subsets_used),
            "sample_peers": sample_peers[:6],
            "confidence": conf,
        }

    # Tier B: 1D Intra-Player Print-Run Elasticity Fallback
    if target_pr and target_pr > 0:
        pts: list[tuple[int, float, str]] = []
        seen_prs: set[int] = set()
        for s_norm, a_row in player_a_map.items():
            pr_v = a_row.get("print_run")
            if pr_v and pr_v > 0 and pr_v != target_pr and pr_v not in seen_prs and a_row["net_floor_usd"] > 0:
                seen_prs.add(pr_v)
                pts.append((int(pr_v), float(a_row["net_floor_usd"]), a_row["subset_name"]))
        if len(pts) >= 2:
            xs = [math.log(float(pr)) for pr, _, _ in pts]
            ys = [math.log(float(p)) for _, p, _ in pts]
            x_bar = sum(xs) / len(xs)
            y_bar = sum(ys) / len(ys)
            denom = sum((x - x_bar) ** 2 for x in xs)
            if denom > 1e-9:
                slope = sum((x - x_bar) * (y - y_bar) for x, y in zip(xs, ys)) / denom
                b = max(0.30, min(1.15, -slope))
            else:
                b = 0.65
            a_int = y_bar + b * x_bar
            est_1d = math.exp(a_int - b * math.log(float(target_pr)))
            est_1d = round(max(est_1d, 0.05), 2)
            return {
                "estimated_usd": est_1d,
                "low_usd": round(max(est_1d * 0.80, 0.05), 2),
                "high_usd": round(est_1d * 1.25, 2),
                "method": "comc_intra_player_curve",
                "card_family": target_family,
                "elasticity_b": round(b, 4),
                "peer_count": 0,
                "pair_count": len(pts),
                "shared_subsets": [sub_lbl for _, _, sub_lbl in pts],
                "sample_peers": [],
                "confidence": "comc_1d_curve",
            }

    return None


# ==============================================================================
# Surgical On-Demand COMC Card-Page Parser & Enricher
# ==============================================================================
def _parse_money_usd(txt: str) -> Optional[float]:
    m = _FALLBACK_PRICE_RE.search(_clean_str(txt))
    if not m:
        return None
    val = _to_float(m.group(1), -1.0)
    return round(val, 2) if val > 0.0 else None


def parse_comc_card_page_html(
    html_text: str,
    *,
    card_url: str = "",
    set_name_hint: str = "",
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Parses a public COMC card detail page:
      - Auto-detects Cloudflare challenge pages (`cloudflare_blocked: True`).
      - Auto-detects guest HTML (`Sign In / Sign Up` or `Join COMC` -> `price_mode="guest_html"`,
        backing out `15% + $0.25` or `12.5%` on `>= $200` slabs).
      - Extracts full Active Ask Ladder (`.cardinfo.detailsview .listprice a`).
      - Extracts full `Parallels & Grades` sidebar (`<table class="parallels">`)
        including sibling parallel print runs, sold-out flags, and nested `<tr class="grade">` slabs.
    """
    raw_html = str(html_text or "")
    if _is_cloudflare_challenge(raw_html):
        return {
            "ok": False,
            "cloudflare_blocked": True,
            "price_mode": "guest_html",
            "active_asks": [],
            "parallels": [],
            "grades": [],
        }

    low_html = raw_html.lower()
    is_guest = ("sign in / sign up" in low_html) or ("join comc" in low_html)
    price_mode = "guest_html" if is_guest else "rss_simplified"

    soup = BeautifulSoup(raw_html, "html.parser")
    h1_el = soup.find("h1")
    page_title = _clean_str(h1_el.get_text(" ", strip=True)) if h1_el else ""
    set_name, subset_name, card_num, player = _parse_comc_title(
        page_title,
        set_name_hint=set_name_hint,
    )
    cond_bucket = detect_comc_condition_bucket(page_title, card_url)
    item_class = classify_comc_item_class(set_name, subset_name, page_title, card_url, cond_bucket)

    # 1. Active Ask Ladder (`.cardinfo.detailsview .listprice a`)
    ask_links = soup.select(".cardinfo.detailsview .listprice a")
    if not ask_links:
        ask_links = soup.select(".listprice a")
    active_asks: list[dict[str, Any]] = []
    for idx_a, a_el in enumerate(ask_links, start=1):
        raw_p = _parse_money_usd(a_el.get_text(" ", strip=True))
        if raw_p is None or raw_p <= 0.0:
            continue
        pricing = compute_comc_net_floor(raw_p, item_class, qty=1, price_mode=price_mode, policy=policy)
        href = _clean_str(a_el.get("href"))
        full_href = f"https://www.comc.com{href}" if href.startswith("/") else (href or card_url)
        active_asks.append({
            "rank": idx_a,
            "raw_html_price_usd": pricing["rss_price_usd"],
            "net_floor_usd": pricing["net_floor_usd"],
            "price_mode": price_mode,
            "item_class": item_class,
            "url": full_href,
        })
    active_asks.sort(key=lambda x: x["net_floor_usd"])

    # 2. Parallels & Grades Sidebar (`<table class="parallels">`)
    parallels: list[dict[str, Any]] = []
    grades: list[dict[str, Any]] = []
    par_table = soup.find("table", class_=re.compile(r"\bparallels\b", re.IGNORECASE))
    current_parallel_name = subset_name or "Base"
    current_parallel_pr: Optional[int] = _extract_print_run_hint(current_parallel_name, page_title, set_name=set_name_hint)

    if par_table is not None:
        for tr in par_table.find_all("tr"):
            tr_classes = [c.lower() for c in (tr.get("class") or [])]
            is_grade_row = "grade" in tr_classes
            row_text = _clean_str(tr.get_text(" ", strip=True))
            a_el = tr.find("a", href=True)
            href = _clean_str(a_el.get("href")) if a_el else ""
            full_href = f"https://www.comc.com{href}" if href.startswith("/") else href
            link_text = _clean_str(a_el.get_text(" ", strip=True)) if a_el else row_text

            if is_grade_row:
                raw_gp = _parse_money_usd(row_text)
                if raw_gp is None or raw_gp <= 0.0:
                    continue
                g_pricing = compute_comc_net_floor(raw_gp, "graded_slab", qty=1, price_mode=price_mode, policy=policy)
                qty_m = re.search(r"\((\d+)\)", row_text)
                qty_v = max(1, int(qty_m.group(1))) if qty_m else 1
                grade_lbl = re.sub(r"\$\s*[0-9,]+(?:\.[0-9]{1,2})?", "", link_text)
                grade_lbl = re.sub(r"\(\d+\)", "", grade_lbl).strip(" -–—")
                grades.append({
                    "subset_name": current_parallel_name,
                    "print_run": current_parallel_pr,
                    "grade_label": grade_lbl or "Graded",
                    "raw_html_price_usd": g_pricing["rss_price_usd"],
                    "net_floor_usd": g_pricing["net_floor_usd"],
                    "qty": qty_v,
                    "comc_url": full_href,
                    "condition_bucket": "GRADED",
                    "item_class": "graded_slab",
                })
                continue

            # Parallel row
            tds = tr.find_all("td")
            name_cell = _clean_str(tds[0].get_text(" ", strip=True)) if tds else link_text
            price_cell = _clean_str(tds[-1].get_text(" ", strip=True)) if len(tds) >= 2 else row_text
            p_name_clean = re.sub(r"\(\d+\)", "", re.sub(r"/\d{1,5}", "", name_cell)).strip() or "Base"
            p_name_clean = re.sub(r"\s+", " ", p_name_clean).strip()
            pr_val = _extract_print_run_hint(name_cell, row_text)
            current_parallel_name = p_name_clean
            current_parallel_pr = pr_val

            sold_out = ("sold out" in row_text.lower()) or ("none available" in row_text.lower())
            raw_pp = _parse_money_usd(price_cell)
            p_cls = classify_comc_item_class(set_name_hint or set_name, p_name_clean, p_name_clean, full_href, "RAW_NM_MT")
            net_p: Optional[float] = None
            if raw_pp is not None and raw_pp > 0.0 and not sold_out:
                net_p = compute_comc_net_floor(raw_pp, p_cls, qty=1, price_mode=price_mode, policy=policy)["net_floor_usd"]
            qty_m = re.search(r"\((\d+)\)", row_text)
            qty_v = max(1, int(qty_m.group(1))) if qty_m else 1
            parallels.append({
                "subset_name": p_name_clean,
                "print_run": pr_val,
                "sold_out": sold_out or (net_p is None),
                "raw_html_price_usd": raw_pp,
                "net_floor_usd": net_p,
                "qty": qty_v,
                "comc_url": full_href,
                "item_class": p_cls,
                "card_family": _classify_card_family(set_name_hint or set_name, p_name_clean),
            })

    return {
        "ok": True,
        "cloudflare_blocked": False,
        "price_mode": price_mode,
        "page_title": page_title,
        "set_name": set_name,
        "subset_name": subset_name,
        "card_number": card_num,
        "player": player,
        "active_asks": active_asks,
        "parallels": parallels,
        "grades": grades,
    }


def enrich_comc_card_page(
    card: Mapping[str, Any],
    *,
    comc_url: str = "",
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Surgical On-Demand COMC Card-Page Enricher (7-day TTL, >= 3.0s live delay).
    Never called in bulk batch mode (`allow_on_demand_comc_enrich=False`).
    Upserts `active_ask_ladder_json` + opportunistic sibling parallels/grades into SQLite.
    """
    if not isinstance(card, Mapping):
        return {"ok": False, "skipped": True, "reason": "invalid_card"}

    cfg = _get_comc_policy(policy)
    if not bool(cfg.get("on_demand_page_enrich_enabled", True)):
        return {"ok": False, "skipped": True, "reason": "disabled"}

    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    set_val = _clean_str(card.get("Set") or card.get("set"))
    sub_val = _clean_str(card.get("Subset") or card.get("Subset_Parallel") or card.get("subset") or "Base")
    num_val = _clean_str(card.get("Card Number") or card.get("Card_Number") or card.get("card_number"))
    player_val = _clean_str(card.get("Player") or card.get("player"))
    cond_bucket = "GRADED" if is_card_graded(card) else "RAW_NM_MT"
    floor_key = make_comc_floor_key(set_val, sub_val, num_val, cond_bucket) if (set_val and num_val) else ""

    ttl_days = max(1, _to_int(cfg.get("on_demand_page_ttl_days"), DEFAULT_COMC_DETAIL_TTL_DAYS))
    target_url = _clean_str(comc_url)

    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if floor_key and target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                row = conn.execute(
                    "SELECT comc_url, active_ask_ladder_json, detail_enriched_at FROM comc_checklist_floors WHERE floor_key = ?",
                    (floor_key,),
                ).fetchone()
                if row:
                    if not target_url:
                        target_url = _clean_str(row["comc_url"])
                    if not force and _clean_str(row["detail_enriched_at"]):
                        age_d = _age_days_from_iso(str(row["detail_enriched_at"]), ref_now)
                        if age_d is not None and age_d < float(ttl_days):
                            try:
                                cached_ladder = json.loads(row["active_ask_ladder_json"] or "[]")
                            except Exception:
                                cached_ladder = []
                            if isinstance(cached_ladder, list) and cached_ladder:
                                return {
                                    "ok": True,
                                    "cache_hit": True,
                                    "http_calls": 0,
                                    "active_asks": cached_ladder,
                                    "parallels": [],
                                    "grades": [],
                                    "siblings_upserted": 0,
                                }
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                raise

    if not target_url:
        return {"ok": False, "skipped": True, "reason": "no_comc_url"}

    if _is_isolated_no_network_mode(transport):
        return {"ok": False, "skipped": True, "reason": "isolated_no_network", "http_calls": 0}

    if transport is None:
        _throttle_comc_detail_live(DEFAULT_COMC_DETAIL_DELAY_SECONDS)

    http_res = _comc_http_get(
        target_url,
        transport=transport,
        timeout=15.0,
        source="comc_card_page",
        accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        extra_meta={"set_name": set_val, "subset": sub_val, "card_number": num_val, "player": player_val},
    )
    if not http_res.get("ok"):
        return {
            "ok": False,
            "http_calls": 1,
            "cloudflare_blocked": bool(http_res.get("cloudflare_blocked")),
            "error": str(http_res.get("error") or ""),
            "active_asks": [],
        }

    html_body = str(http_res.get("text") or "")
    if "<" not in html_body:
        return {"ok": False, "skipped": True, "reason": "non_html_response", "http_calls": 1, "active_asks": []}

    parsed = parse_comc_card_page_html(
        html_body,
        card_url=target_url,
        set_name_hint=set_val,
        policy=policy,
    )
    if parsed.get("cloudflare_blocked"):
        return {"ok": False, "cloudflare_blocked": True, "http_calls": 1, "active_asks": []}

    now_s = _now_iso(ref_now)
    asks = parsed.get("active_asks") or []
    if floor_key and asks:
        def _upd_detail() -> None:
            with _valuation_store._connect_valuation_cache(db_path) as conn:
                conn.execute(
                    """
                    UPDATE comc_checklist_floors
                    SET active_ask_ladder_json = ?, detail_enriched_at = ?, last_seen_at = ?
                    WHERE floor_key = ?
                    """,
                    (json.dumps(asks), now_s, now_s, floor_key),
                )

        _valuation_store._run_sqlite_write_with_retry(_upd_detail)

    # Opportunistically upsert in-stock sibling parallels & graded slab floors
    eff_set = set_val or _clean_str(parsed.get("set_name"))
    eff_num = num_val or _clean_str(parsed.get("card_number"))
    eff_player = player_val or _clean_str(parsed.get("player"))
    sibling_items: list[dict[str, Any]] = []
    if eff_set and eff_num:
        for par in parsed.get("parallels") or ():
            if par.get("sold_out") or not par.get("net_floor_usd"):
                continue
            p_sub = _clean_str(par.get("subset_name")) or "Base"
            fk = make_comc_floor_key(eff_set, p_sub, eff_num, "RAW_NM_MT")
            p_raw = float(par.get("raw_html_price_usd") or par["net_floor_usd"])
            p_net = float(par["net_floor_usd"])
            sibling_items.append({
                "floor_key": fk,
                "set_norm": _norm_set(eff_set),
                "set_name": eff_set,
                "subset_norm": _norm_subset(p_sub, eff_set),
                "subset_name": p_sub,
                "card_number_norm": _norm_card_num(eff_num),
                "card_number": eff_num,
                "player_norm": _norm_player(eff_player),
                "player": eff_player,
                "condition_bucket": "RAW_NM_MT",
                "rss_price_usd": p_raw,
                "shipping_deduction_usd": round(max(p_raw - p_net, 0.0), 2),
                "net_floor_usd": p_net,
                "qty": int(par.get("qty") or 1),
                "comc_url": _clean_str(par.get("comc_url")),
                "item_class": _clean_str(par.get("item_class")) or "standard_raw",
                "print_run_hint": par.get("print_run"),
                "card_family": _clean_str(par.get("card_family")) or _classify_card_family(eff_set, p_sub),
            })

        for gr in parsed.get("grades") or ():
            if not gr.get("net_floor_usd"):
                continue
            g_sub = _clean_str(gr.get("subset_name")) or sub_val or "Base"
            fk = make_comc_floor_key(eff_set, g_sub, eff_num, "GRADED")
            g_raw = float(gr.get("raw_html_price_usd") or gr["net_floor_usd"])
            g_net = float(gr["net_floor_usd"])
            sibling_items.append({
                "floor_key": fk,
                "set_norm": _norm_set(eff_set),
                "set_name": eff_set,
                "subset_norm": _norm_subset(g_sub, eff_set),
                "subset_name": g_sub,
                "card_number_norm": _norm_card_num(eff_num),
                "card_number": eff_num,
                "player_norm": _norm_player(eff_player),
                "player": eff_player,
                "condition_bucket": "GRADED",
                "rss_price_usd": g_raw,
                "shipping_deduction_usd": round(max(g_raw - g_net, 0.0), 2),
                "net_floor_usd": g_net,
                "qty": int(gr.get("qty") or 1),
                "comc_url": _clean_str(gr.get("comc_url")),
                "item_class": "graded_slab",
                "print_run_hint": gr.get("print_run"),
                "card_family": _classify_card_family(eff_set, g_sub),
            })

    up_sibs = upsert_comc_checklist_floors(sibling_items, db_path=db_path, now=ref_now) if sibling_items else {"upserted": 0}
    return {
        "ok": True,
        "cache_hit": False,
        "http_calls": 1,
        "price_mode": parsed.get("price_mode", "guest_html"),
        "active_asks": asks,
        "parallels": parsed.get("parallels") or [],
        "grades": parsed.get("grades") or [],
        "siblings_upserted": up_sibs["upserted"],
    }


__all__ = [
    "DEFAULT_COMC_DELAY_SECONDS",
    "DEFAULT_COMC_DETAIL_DELAY_SECONDS",
    "DEFAULT_COMC_DETAIL_TTL_DAYS",
    "DEFAULT_COMC_DIR_TTL_HOURS",
    "DEFAULT_COMC_MAX_AGE_DAYS",
    "DEFAULT_COMC_TTL_MINUTES",
    "add_or_update_comc_rss_feed",
    "build_deterministic_comc_parent_set_path",
    "classify_comc_item_class",
    "compute_comc_net_floor",
    "compute_comc_set_calibration",
    "delete_comc_rss_feed",
    "detect_comc_condition_bucket",
    "discover_comc_feed_for_set",
    "discover_comc_feeds_for_tracked_sets",
    "enrich_comc_card_page",
    "estimate_comc_cross_ratio_value",
    "fetch_comc_year_directory",
    "get_comc_set_floors_summary",
    "get_local_checklist_row_count",
    "ingest_comc_rss_file",
    "list_comc_rss_feeds",
    "lookup_comc_card_floor",
    "make_comc_feed_id",
    "make_comc_floor_key",
    "make_comc_pending_feed_id",
    "normalize_comc_rss_url",
    "parse_comc_card_page_html",
    "parse_comc_rss_xml",
    "replace_comc_rss_feeds_registry",
    "sync_all_comc_rss_feeds",
    "sync_comc_rss_feed",
    "upsert_comc_checklist_floors",
]
