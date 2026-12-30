from __future__ import annotations
# ==============================================================================
# Core/market_engine.py - PHASE 1 (#1-6): GRADING AVAILABILITY, MARKET COMPS,
# RECOMMENDATION ENGINE (<7.0 GUARD), ALERTS, 5-MODE COMPLETION & CARDS-TO-BUY
# ==============================================================================
import base64
import json
import os
import re
import smtplib
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, urljoin

import numpy as np
import pandas as pd
import requests

__version__ = "0.25.0-beta.1"
__last_updated__ = "2026-11-21 18:45:00"

try:
    from bs4 import BeautifulSoup
except ImportError:
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "beautifulsoup4", "--quiet", "--no-warn-conflicts"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
        from bs4 import BeautifulSoup
    except Exception:
        BeautifulSoup = None

from Core.config import (
    BGS_PROB_MATRIX,
    CARDHEDGER_API_KEY,
    CHECKLIST_PATH,
    COLLECTION_HISTORY_FILE,
    DEFAULT_DUGOUT_VAULT_TIERS,
    DEFAULT_GRADE_MULTIPLIERS,
    EXPENSES_PRICING_CONFIG_FILE,
    GRADING_FEES,
    GRADING_TIERS_CACHE_FILE,
    INVENTORY_FILE,
    MARKET_ALERTS_FILE,
    MARKET_COMPS_CACHE_FILE,
    MARKET_SETTINGS_FILE,
    PRICECHARTING_API_KEY,
    PSA_PROB_MATRIX,
    RUNTIME_CONFIG,
    atomic_write_bytes,
    atomic_write_text,
    canonical_subset_key,
    ensure_directories,
    format_print_run,
    norm,
    resolve_sandbox_write_path,
    strip_accents,
)
from Core.comp_provenance import (
    canonical_comp_url_key,
    get_pinned_comp_url,
    get_rejected_comp_urls,
    load_comp_provenance,
    normalize_comp_url,
    prune_comp_provenance,
    upsert_card_provenance,
)
from Core.comp_validator import (
    _contains_token_phrase,
    compare_sportscardspro_set_slug,
    compare_variant_tokens,
    is_unqualified_flagship_set,
    normalize_variant_tokens,
)
from Core.graded_cards import is_card_graded
from Core.rate_learner import get_rate_learner
import Core.secret_vault as _vault

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post


def _adaptive_http_get(endpoint: str, url: str, headers: dict, timeout: int = 12, allow_redirects: bool = True, max_rl_retries: int = 3):
    """Rate-learned HTTP GET wrapper for SportsCardsPro and Dugout Vault."""
    learner = get_rate_learner()
    for rl_i in range(1, max_rl_retries + 1):
        learner.wait_before_request(endpoint)
        t0 = time.time()
        try:
            resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=allow_redirects)
            el_ms = int((time.time() - t0) * 1000)
            if resp.status_code == 429:
                wait_s, _ = learner.record_rate_limit(endpoint, retry_after_header=resp.headers.get("Retry-After"))
                if rl_i < max_rl_retries:
                    time.sleep(wait_s)
                    continue
                return resp
            if resp.status_code == 403:
                learner.record_cf_challenge(endpoint)
                return resp
            if resp.status_code in (200, 404):
                learner.record_success(endpoint, elapsed_ms=el_ms, status_code=resp.status_code)
            return resp
        except Exception:
            return None
    return None

DUGOUT_VAULT_TRACKER_URL = "https://www.dugoutvault.app/grading-tracker"
SPORTSCARDSPRO_BASE_URL = "https://www.sportscardspro.com"

MARKET_COMPS_COLUMNS = [
    "Comp_Key",
    "Set",
    "Subset",
    "Card Number",
    "Player",
    "Print Run",
    "Ungraded",
    "Grade_7",
    "Grade_8",
    "Grade_9",
    "BGS_9_5",
    "PSA_10",
    "BGS_10",
    "Sales_Volume",
    "Valuation_Source",
    "Comp_Count",
    "Comp_Confidence",
    "Card_URL",
    "Comp_URL",
    "Source_URL",
    "Last_Updated",
]

SET_COMPLETION_MODES = (
    "1. Base Cards Only",
    "2. Inserts Only",
    "3. Combined Base + Parallels (Any Version of Base Card, Excl. Inserts)",
    "4. Combined Base + Parallel + Insert (Any Version of Every Card)",
    "5. Complete Master Checklist (All Base, Parallels & Inserts)",
)


def _safe_float(val, default: float = 0.0) -> float:
    if val is None:
        return default
    s = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not s or s in (".", "-", "-."):
        return default
    try:
        return float(s)
    except Exception:
        return default


def _abbreviate_turnaround(turnaround_raw: str) -> str:
    """Abbreviates 'business days' / 'business day' to 'Bus. Days' / 'Bus. Day'."""
    s = str(turnaround_raw or "").strip()
    s = re.sub(r"\bbusiness\s+days\b", "Bus. Days", s, flags=re.IGNORECASE)
    s = re.sub(r"\bbusiness\s+day\b", "Bus. Day", s, flags=re.IGNORECASE)
    return s


def build_comp_key(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str = "",
    print_run: str = "",
) -> str:
    """Builds a canonical lookup key for market_comps_cache.csv (print-run-aware)."""
    s_k = norm(set_name)
    sub_k = canonical_subset_key(subset_name, set_name)
    cn_k = norm(str(card_number or "").lstrip("#"))
    p_k = norm(player_name)
    pr_k = format_print_run(print_run)
    if pr_k:
        return f"{s_k}|{sub_k}|{cn_k}|{p_k}|/{pr_k}"
    return f"{s_k}|{sub_k}|{cn_k}|{p_k}"


def _lookup_comp_row(
    comps_by_key: dict[str, dict],
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str = "",
    print_run: str = "",
) -> Optional[dict]:
    """
    Looks up a comp record by print-run-aware key first, falling back to the 4-part
    legacy key ONLY when the cached row's Print Run matches `print_run`.
    """
    if not comps_by_key:
        return None
    pr_k = format_print_run(print_run)
    exact_key = build_comp_key(set_name, subset_name, card_number, player_name, print_run=pr_k)
    if exact_key in comps_by_key:
        return comps_by_key[exact_key]
    if pr_k:
        legacy_key = build_comp_key(set_name, subset_name, card_number, player_name, print_run="")
        cand = comps_by_key.get(legacy_key)
        if cand is not None and format_print_run(cand.get("Print Run", "")) == pr_k:
            return cand
    return None


def _resolve_comp_valuation_source(comp_row: Optional[dict]) -> tuple[str, bool]:
    """
    Determines `(valuation_source, is_verified)` for a cached comp row, including
    backward compatibility for legacy Market_Comps.csv rows that lack `Valuation_Source`.
    """
    if not comp_row or _safe_float(comp_row.get("Ungraded"), 0.0) <= 0.0:
        return "Uncomped", False

    raw_src = str(comp_row.get("Valuation_Source") or "").strip()
    src_low = raw_src.lower()
    if raw_src:
        if src_low in ("verified median comp", "verified scp exact", "pinned scp match"):
            return raw_src, True
        if any(tok in src_low for tok in ("uncomped", "proxy", "estimated")):
            return "Uncomped", False

    # Legacy row without Valuation_Source: verify it has a real Card_URL / Source_URL and is not a proxy/estimate
    sales_vol = str(comp_row.get("Sales_Volume") or "").strip().lower()
    if any(tok in sales_vol for tok in ("proxy", "estimated", "uncomped")):
        return "Uncomped", False

    card_u = str(comp_row.get("Card_URL") or "").strip()
    source_u = str(comp_row.get("Source_URL") or "").strip()
    comp_u = str(comp_row.get("Comp_URL") or "").strip()
    if comp_u and card_u and comp_u != card_u:
        return "Uncomped", False

    if ("http" in card_u.lower() or "/game/" in card_u.lower()) or (
        "http" in source_u.lower() or "/game/" in source_u.lower()
    ):
        return "Verified SCP Exact", True

    return "Uncomped", False


# ==============================================================================
# 1. GRADING AVAILABILITY & MAX-VALUE TIER TRACKER
# ==============================================================================
_VALID_PSA_TIER_PREFIXES = (
    ("value bulk", "Value Bulk"),
    ("value plus", "Value Plus"),
    ("value max", "Value Max"),
    ("value", "Value"),
    ("standard", "Standard"),
    ("priority", "Priority"),
    ("super express", "Super Express"),
    ("express", "Express"),
    ("premier", "Premier"),
    ("walk-through", "Walk-Through"),
    ("walkthrough", "Walk-Through"),
)

_VALID_BGS_TIER_PREFIXES = (
    ("base (no subgrades)", "Base (no subgrades)"),
    ("base (with subgrades)", "Base (with subgrades)"),
    ("standard", "Standard"),
    ("express", "Express"),
    ("priority", "Priority"),
)


def _normalize_grader_tier_name(grader: str, raw_tier: str) -> Optional[str]:
    s = re.sub(r"\s+", " ", str(raw_tier or "")).strip()
    if not s:
        return None
    low = s.lower()
    table = _VALID_PSA_TIER_PREFIXES if grader.upper() == "PSA" else _VALID_BGS_TIER_PREFIXES
    for pref_low, canon_label in table:
        if low.startswith(pref_low):
            if pref_low == "standard" and ("($" in low or "$1,500" in low or "$3,500" in low):
                return None
            return canon_label
    return None


def _sanitize_cached_grading_tiers(data: dict) -> tuple[dict, bool]:
    changed = False
    out = dict(data)
    for grader_key in ("PSA", "BGS"):
        raw_list = out.get(grader_key, [])
        cleaned_list = []
        seen_names = set()
        for item in raw_list:
            if not isinstance(item, dict):
                changed = True
                continue
            canon_t = _normalize_grader_tier_name(grader_key, item.get("tier", ""))
            if not canon_t or canon_t in seen_names:
                changed = True
                continue
            turn_abbr = _abbreviate_turnaround(item.get("turnaround", ""))
            if canon_t != item.get("tier") or turn_abbr != item.get("turnaround"):
                changed = True
            seen_names.add(canon_t)
            cleaned_list.append({
                "tier": canon_t,
                "price": float(item.get("price", 0.0)),
                "max_value": float(item.get("max_value", 999999.0)),
                "turnaround": turn_abbr,
                "status": "paused" if "pause" in str(item.get("status", "open")).lower() else "open",
            })
        if not cleaned_list:
            cleaned_list = list(DEFAULT_DUGOUT_VAULT_TIERS[grader_key])
            changed = True
        out[grader_key] = cleaned_list
    return out, changed


def load_grading_tiers_cache() -> dict:
    """Loads cached PSA and BGS grading tiers (price, max_value, Bus. Days turnaround, open/paused)."""
    ensure_directories()
    if GRADING_TIERS_CACHE_FILE.exists():
        try:
            with open(GRADING_TIERS_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "PSA" in data and "BGS" in data:
                sanitized, was_dirty = _sanitize_cached_grading_tiers(data)
                if was_dirty:
                    atomic_write_text(resolve_sandbox_write_path(GRADING_TIERS_CACHE_FILE), json.dumps(sanitized, indent=2), encoding="utf-8")
                return sanitized
        except Exception:
            pass
    default_payload = {
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "source": DUGOUT_VAULT_TRACKER_URL,
        "PSA": DEFAULT_DUGOUT_VAULT_TIERS["PSA"],
        "BGS": DEFAULT_DUGOUT_VAULT_TIERS["BGS"],
    }
    try:
        atomic_write_text(resolve_sandbox_write_path(GRADING_TIERS_CACHE_FILE), json.dumps(default_payload, indent=2), encoding="utf-8")
    except Exception:
        pass
    return default_payload


def refresh_dugout_vault_grading_tiers(include_collectors_club_bulk: bool = False) -> dict:
    """Scrapes live PSA and Beckett (BGS) grading availability & turnaround (in Bus. Days)."""
    ensure_directories()
    cached = load_grading_tiers_cache()
    if BeautifulSoup is None:
        return cached

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = _adaptive_http_get("dugoutvault", DUGOUT_VAULT_TRACKER_URL, headers=headers, timeout=15)
        if not resp or resp.status_code != 200:
            return cached
        soup = BeautifulSoup(resp.text, "html.parser")
    except Exception:
        return cached

    parsed_psa = []
    parsed_bgs = []

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        hdr_cells = [th.get_text(" ", strip=True).lower() for th in rows[0].find_all(["th", "td"])]
        if "tier" not in " ".join(hdr_cells) or "grader" in " ".join(hdr_cells):
            continue

        nearest_heading = table.find_previous(["h2", "h3"])
        heading_txt = nearest_heading.get_text(" ", strip=True).upper() if nearest_heading else ""

        target_grader = None
        target_list = None
        if heading_txt.startswith("PSA") and not parsed_psa:
            target_grader = "PSA"
            target_list = parsed_psa
        elif ("BECKETT" in heading_txt or "BGS" in heading_txt) and not parsed_bgs:
            target_grader = "BGS"
            target_list = parsed_bgs

        if target_list is None or target_grader is None:
            continue

        seen_tiers = set()
        for tr in rows[1:]:
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) < 4:
                continue
            tier_clean = _normalize_grader_tier_name(target_grader, tds[0])
            if not tier_clean or tier_clean in seen_tiers:
                continue

            price_val = _safe_float(tds[1], 0.0)
            max_val_raw = tds[2].strip()
            if "UNLIMITED" in max_val_raw.upper() or not max_val_raw:
                max_val = 999999.0
            else:
                max_val = _safe_float(max_val_raw, 999999.0)
            turnaround_str = _abbreviate_turnaround(tds[3].strip())
            status_str = tds[4].strip().lower() if len(tds) >= 5 else "open"
            status_clean = "paused" if "pause" in status_str else "open"

            if price_val > 0:
                seen_tiers.add(tier_clean)
                target_list.append({
                    "tier": tier_clean,
                    "price": price_val,
                    "max_value": max_val,
                    "turnaround": turnaround_str,
                    "status": status_clean,
                })

    if parsed_psa:
        cached["PSA"] = parsed_psa
    if parsed_bgs:
        cached["BGS"] = parsed_bgs
    cached["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    cached["source"] = DUGOUT_VAULT_TRACKER_URL

    try:
        atomic_write_text(resolve_sandbox_write_path(GRADING_TIERS_CACHE_FILE), json.dumps(cached, indent=2), encoding="utf-8")
    except Exception:
        pass

    psa_min = resolve_grading_tier_fee("PSA", 100.0, cached, include_collectors_club_bulk=include_collectors_club_bulk)
    bgs_min = resolve_grading_tier_fee("BGS", 100.0, cached, include_collectors_club_bulk=include_collectors_club_bulk)
    GRADING_FEES["PSA"] = psa_min["price"]
    GRADING_FEES["BGS"] = bgs_min["price"]
    return cached


def resolve_grading_tier_fee(
    grader: str,
    declared_value: float,
    tiers_data: Optional[dict] = None,
    include_collectors_club_bulk: bool = False,
) -> dict:
    if tiers_data is None:
        tiers_data = load_grading_tiers_cache()
    grader_tiers = tiers_data.get(grader.upper(), DEFAULT_DUGOUT_VAULT_TIERS.get(grader.upper(), []))

    open_tiers = []
    for t in grader_tiers:
        if str(t.get("status", "open")).lower() != "open":
            continue
        if not include_collectors_club_bulk and "bulk" in str(t.get("tier", "")).lower():
            continue
        open_tiers.append(t)

    if not open_tiers:
        open_tiers = list(grader_tiers)

    open_tiers.sort(key=lambda x: (float(x.get("price", 999.0)), float(x.get("max_value", 999999.0))))
    for t in open_tiers:
        if float(t.get("max_value", 999999.0)) >= float(declared_value):
            return {
                "tier": str(t.get("tier", "Standard")),
                "price": float(t.get("price", GRADING_FEES.get(grader, 39.99))),
                "max_value": float(t.get("max_value", 999999.0)),
                "turnaround": _abbreviate_turnaround(str(t.get("turnaround", ""))),
            }

    highest = open_tiers[-1] if open_tiers else {"tier": "Premier", "price": 599.0, "max_value": 10000.0, "turnaround": "7-10 Bus. Days"}
    return {
        "tier": str(highest.get("tier", "Premier")),
        "price": float(highest.get("price", 599.0)),
        "max_value": float(highest.get("max_value", 10000.0)),
        "turnaround": _abbreviate_turnaround(str(highest.get("turnaround", ""))),
    }


# ==============================================================================
# 2. CARD VALUES & GRADE-LEVEL COMPS ENGINE (SPORTSCARDSPRO / 130POINT)
# ==============================================================================
_SCP_NON_BASE_SLUG_TOKENS = (
    "stained-glass", "stained", "glass", "unripped", "ripped", "rip-card", "double-rip",
    "bazooka", "a&g-back", "ag-back", "brooklyn-back", "black-border", "gold-border",
    "extended", "hot-box", "hotbox", "glow-in-the-dark", "xray", "x-ray", "nno",
    "no-number", "in-action", "golden-mirror", "true-photo", "vintage-stock",
    "printing-plate", "1-of-1", "black-finite", "gold-vinyl", "pulsar", "raywave",
    "foil-filigree", "wood", "metal", "chrome", "gold", "mini",
    "tin-type", "tintype", "oversized", "jumbo", "box-loader", "boxloader",
    "box-topper", "tall-boy", "silver-portrait", "filigree",
    "framed", "relic", "autograph", "auto", "cloth",
    "silk", "glossy", "superfractor", "refractor",
    "x-fractor", "xfractor", "logofractor", "frozenfractor", "foilfractor", "prizm", "prism",
    "holo-foil", "holofoil", "rainbow-foil", "foil", "diamante", "confetti", "spring-training", "companion",
    "image-variation", "design-variation", "img-var", "ssp", "sp",
    "short-print", "clear", "acetate", "canvas", "first-card", "independence-day",
    "mothers-day", "fathers-day", "memorial-day", "camo",
    "wave", "shimmer", "mojo", "sonar", "speckle",
    "blue", "green", "orange", "purple", "red", "pink", "aqua", "yellow", "black",
    "silver", "emerald", "sapphire", "foilboard", "sepia", "negative", "atomic", "lava",
    "cracked-ice", "patch", "jersey", "memorabilia", "bat", "signed", "numbered", "golden",
    "geometric", "vintage", "logo",
)

_SCP_EXCLUSIVE_FINISH_TOKENS = (
    "stained-glass", "stained", "glass", "unripped", "ripped", "rip-card", "double-rip",
    "bazooka", "a&g-back", "ag-back", "brooklyn-back", "black-border", "gold-border",
    "extended", "hot-box", "hotbox", "glow-in-the-dark", "xray", "x-ray", "nno",
    "no-number", "in-action", "golden-mirror", "true-photo", "vintage-stock",
    "printing-plate", "1-of-1", "black-finite", "gold-vinyl", "pulsar", "raywave",
    "foil-filigree", "wood", "metal", "chrome", "gold", "mini",
    "refractor", "x-fractor", "xfractor", "superfractor", "logofractor",
    "frozenfractor", "foilfractor", "filigree", "portrait", "oversized", "jumbo",
    "box-loader", "boxloader", "box-topper", "tall-boy",
    "framed", "relic", "autograph", "auto", "tin-type", "tintype",
    "cloth", "silk", "rip", "brooklyn",
    "glossy", "diamante", "confetti", "holofoil", "sonar", "wave",
    "shimmer", "mojo", "speckle", "camo", "acetate", "clear", "canvas",
    "silver", "blue", "green", "orange", "purple", "red", "pink", "aqua",
    "yellow", "black", "emerald", "sapphire", "foilboard", "sepia", "negative",
    "atomic", "lava", "cracked-ice", "patch", "jersey", "memorabilia", "prism", "prizm",
)

_SET_EDITION_MUTEX_GROUPS = (
    ("ALLEN", "allen"),
    ("CHROME", "chrome"),
    ("SAPPHIRE", "sapphire"),
    ("HERITAGE", "heritage"),
    ("UPDATE", "update"),
    ("SERIES 1", "series-1"),
    ("SERIES 2", "series-2"),
    ("BOWMAN", "bowman"),
    ("FINEST", "finest"),
    ("STADIUM CLUB", "stadium-club"),
    ("HOLIDAY", "holiday"),
    ("PRIZM", "prizm"),
    ("OPTIC", "optic"),
    ("SELECT", "select"),
    ("MOSAIC", "mosaic"),
    ("DONRUSS", "donruss"),
    ("COSMIC", "cosmic"),
    ("LOGOFRACTOR", "logofractor"),
    ("ARCHIVE", "archive"),
    ("INCEPTION", "inception"),
    ("STERLING", "sterling"),
    ("DRAFT", "draft"),
    ("MEGA", "mega"),
    ("OPENING DAY", "opening-day"),
    ("BIG LEAGUE", "big-league"),
    ("GYPSY QUEEN", "gypsy-queen"),
    ("GALLERY", "gallery"),
    ("MUSEUM", "museum"),
    ("TIER ONE", "tier-one"),
    ("TRIPLE THREADS", "triple-threads"),
    ("PANINI", "panini"),
    ("LEAF", "leaf"),
    ("UPPER DECK", "upper-deck"),
    ("FLEER", "fleer"),
    ("SCORE", "score"),
)

_NOISE_LOT_RE = re.compile(
    r"(?:\b(?:lot|lots|bundle|complete\s+set|team\s+set|set\s+of|pick\s+your|you\s+pick|u-?pick|"
    r"complete\s+your\s+set|break|breaks|case\s+break|box\s+break|random\s+team|pyt|"
    r"sealed\s+(?:box|pack|case)|empty\s+(?:box|pack|tin|case)|"
    r"(?:hobby|blaster|mega|retail|value|wax|booster|hanger|cello|rack|fat)\s+(?:box|pack|packs|case)|"
    r"repack|mystery|digital|bunt|topps\s+bunt|nft|reprint|repro|reproduction|proxy|custom|aceo|fan\s+art)\b|"
    r"\b\d+\s*x\b|\bx\s*\d+\b|\(\s*\d+\s*(?:cards?)?\s*\)|\b\d+\s+cards?\b)",
    re.IGNORECASE,
)

_SLAB_TITLE_RE = re.compile(
    r"(?:\b(?:psa|bgs|beckett|sgc|cgc|csg|bvg|hga|tag|bccg|gma|isa|ksa)\b|"
    r"\bgem\s*mt\b|\bgem\s*mint\s*10\b|\bmint\s*9(?:\.5)?\b|\bnm-?mt\s*8(?:\.5)?\b|"
    r"\bpristine\s*10\b|\bslab(?:bed)?\b|\bgraded\b|\bpop\s+\d+\b)",
    re.IGNORECASE,
)

_GRADER_GRADE_PAIR_RE = re.compile(
    r"\b(psa|bgs|beckett|sgc|cgc|csg|bvg|hga|tag|bccg)\b"
    r"[\s\-:#]*"
    r"(?:(?:gem\s*mt|gem\s*mint|pristine|black\s*label|mint|nm-?mt\+?|nm\+?|ex-?mt\+?|ex\+?|vg-?ex\+?|vg\+?|good\+?|fair|poor|authentic)\s*)?"
    r"(?<![\d.])(\d{1,2}(?:\.\d)?)(?![\d.])",
    re.IGNORECASE,
)

_FULL_DATE_RE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_SERIAL_FRACTION_STRIP_RE = re.compile(
    r"(?:\b\d{1,4}\s*/\s*\d{1,4}\b|#\s*/\s*\d{1,4}\b|(?<!\w)/\s*\d{1,4}\b|"
    r"\b1\s+of\s+1\b|\bone\s+of\s+one\b|\bout\s+of\s+\d{1,4}\b)",
    re.IGNORECASE,
)

_GRADER_CANON_MAP = {
    "psa": "psa",
    "bgs": "bgs",
    "beckett": "bgs",
    "bvg": "bgs",
    "bccg": "bgs",
    "sgc": "sgc",
    "cgc": "cgc",
    "csg": "cgc",
    "hga": "hga",
    "tag": "tag",
}


def _normalize_grade_num(raw_grade: str) -> str:
    s = str(raw_grade or "").strip()
    if re.fullmatch(r"\d{1,2}\.0+", s):
        return str(int(float(s)))
    return s


def _extract_grader_grade_pairs(text: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for m in _GRADER_GRADE_PAIR_RE.finditer(str(text or "")):
        g_raw = m.group(1).lower()
        g_canon = _GRADER_CANON_MAP.get(g_raw, g_raw)
        gr_num = _normalize_grade_num(m.group(2))
        if g_canon and gr_num:
            pair = (g_canon, gr_num)
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def _extract_serial_print_runs_from_text(text: str, is_slug: bool = False) -> set[str]:
    """Extracts serial-number denominators (e.g. '50', '99', '1') from a listing title or URL slug."""
    found: set[str] = set()
    s = str(text or "").strip().lower()
    if not s:
        return found
    if is_slug:
        if "1-of-1" in s or "one-of-one" in s or "1-1" in s:
            found.add("1")
        for m in re.finditer(r"(?:out-of|numbered-to|to)-(\d{1,4})\b", s):
            found.add(m.group(1).lstrip("0") or "1")
    else:
        s = _FULL_DATE_RE.sub(" ", s)
        if re.search(r"\b1\s*/\s*1\b|\b1\s+of\s+1\b|\bone\s+of\s+one\b", s):
            found.add("1")
        for m in re.finditer(r"(?:#\s*/\s*|(?:\b\d{1,4}\s*/\s*)|(?<!\w)/\s*|\bout\s+of\s+)(\d{1,4})\b", s):
            denom = m.group(1).lstrip("0")
            if denom:
                found.add(denom)
    return found


_MARKETPLACE_SOURCE_BRACKET_RE = re.compile(
    r"\[\s*(?:ebay|pwcc|goldin(?:\s+auctions?)?|heritage(?:\s+auctions?)?|"
    r"fanatics(?:\s+collect)?|comc|myslabs|alt|amazon|pristine(?:\s+auctions?)?|"
    r"stockx|mercari|tcgplayer|whatnot|collectable|beckett\s+marketplace)\s*\]",
    re.IGNORECASE,
)
_MARKETPLACE_BRACKET_LABELS = frozenset({
    "ebay", "pwcc", "goldin", "goldin auction", "goldin auctions",
    "heritage", "heritage auction", "heritage auctions",
    "fanatics", "fanatics collect", "comc", "myslabs", "alt",
    "amazon", "pristine", "pristine auction", "pristine auctions",
    "stockx", "mercari", "tcgplayer", "whatnot", "collectable",
    "beckett", "beckett marketplace",
})


def _strip_marketplace_source_brackets(text: str) -> str:
    return re.sub(r"\s{2,}", " ", _MARKETPLACE_SOURCE_BRACKET_RE.sub(" ", str(text or ""))).strip()


def is_comp_listing_exact_match(
    title: str,
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    print_run: str = "",
    expected_raw: bool = True,
    expected_grader: str = "",
    expected_grade: str = "",
) -> tuple[bool, str]:
    """
    Validates a completed-sale listing title against the exact card identity:
      - Rejects multi-card lots, breaks, sealed/empty boxes, digital/reprint/proxy/custom listings.
      - Enforces Raw vs. Graded status (rejects slabs when pricing raw; requires adjacent matching grader+grade when pricing graded).
      - Enforces Year, Set Brand/Edition, Card Number (serial/grade-stripped), Player, Subset/Parallel, and Print Run (#/N).
    Returns `(True, "")` on exact match or `(False, reason)` on rejection.
    """
    t_clean = _strip_marketplace_source_brackets(strip_accents(str(title or "")).strip())
    if not t_clean:
        return False, "empty_title"
    t_low = t_clean.lower()
    set_clean = strip_accents(str(set_name or "")).strip()
    set_low = set_clean.lower()
    sub_clean = strip_accents(str(subset_name or "Base")).strip()
    sub_low = sub_clean.lower().replace("a&g", "ag").replace("a and g", "ag")

    # 1. Lot / non-single rejection (unless target set/subset explicitly contains the word)
    m_lot = _NOISE_LOT_RE.search(t_low)
    if m_lot:
        matched_w = m_lot.group(0).strip().lower()
        if matched_w not in set_low and matched_w not in sub_low:
            return False, "lot_or_non_single"

    # 2. Raw vs. Graded enforcement (adjacent grader+grade pairs prevent #10 or /10 matching PSA 10)
    has_slab = bool(_SLAB_TITLE_RE.search(t_low))
    grader_pairs = _extract_grader_grade_pairs(t_clean)
    if expected_raw and (has_slab or grader_pairs):
        return False, "graded_slab"
    if not expected_raw:
        if not has_slab and not grader_pairs:
            return False, "missing_graded_slab"
        if expected_grader and expected_grade:
            g_raw = str(expected_grader).strip().lower()
            g_tok = _GRADER_CANON_MAP.get(g_raw, g_raw)
            gr_num = _normalize_grade_num(str(expected_grade).strip().lower())
            if (g_tok, gr_num) not in grader_pairs:
                has_grader = any(g == g_tok for g, _ in grader_pairs) or bool(
                    re.search(rf"\b{re.escape(g_tok)}\b", t_low)
                )
                if not has_grader:
                    return False, "grader_mismatch"
                return False, "grade_mismatch"

    # 3. Year match (word-bounded + reject conflicting years not in set/subset)
    target_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", set_clean))
    allowed_years = target_years | set(re.findall(r"\b(19\d\d|20\d\d)\b", sub_clean))
    title_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", t_clean))
    if target_years:
        if target_years - title_years:
            return False, "year_mismatch"
        if title_years - allowed_years:
            return False, "year_conflict"

    # 4. Set Brand / Edition mutual exclusion
    set_up = set_clean.upper()
    if "TOPPS" in set_up and not re.search(r"\btopps\b", t_low):
        return False, "missing_set_edition:topps"
    if "TOPPS" not in set_up and "BOWMAN" not in set_up and "topps" not in sub_low and re.search(r"\btopps\b", t_low):
        return False, "unexpected_set_edition:topps"

    unqualified_flagship = is_unqualified_flagship_set(set_clean, sub_clean)
    for kw_up, kw_slug in _SET_EDITION_MUTEX_GROUPS:
        kw_words = kw_slug.replace("-", " ")
        in_target = kw_up in set_up
        if kw_up == "ALLEN":
            in_title = bool(re.search(r"\ballen\b|\ba\s*&\s*g\b", t_low))
        else:
            in_title = bool(re.search(rf"\b{re.escape(kw_words)}\b", t_low))
        if in_target and not in_title:
            return False, f"missing_set_edition:{kw_words}"
        if not in_target and in_title and kw_words not in sub_low:
            if unqualified_flagship and kw_up in ("SERIES 1", "SERIES 2"):
                continue
            return False, f"unexpected_set_edition:{kw_words}"

    # 5. Exact Card Number boundary match (strip serial fractions and grader+grade tokens first)
    cn_clean = strip_accents(str(card_number or "")).strip().lstrip("#").lower()
    if cn_clean:
        scrubbed = _FULL_DATE_RE.sub(" ", t_low)
        scrubbed = _SERIAL_FRACTION_STRIP_RE.sub(" ", scrubbed)
        scrubbed = _GRADER_GRADE_PAIR_RE.sub(" ", scrubbed)
        if not re.search(rf"(?<![a-z0-9.])#?{re.escape(cn_clean)}(?![a-z0-9.])", scrubbed):
            return False, "card_number_mismatch"

    # 6. Player match
    p_tokens = [t for t in re.findall(r"[a-z0-9]{2,}", strip_accents(str(player_name or "")).lower()) if t not in ("jr", "sr", "ii", "iii", "iv", "v")]
    if p_tokens:
        last_tok = p_tokens[-1]
        if not re.search(rf"\b{re.escape(last_tok)}\b", t_low):
            return False, "player_mismatch"
        if len(p_tokens) >= 2:
            first_tok = p_tokens[0]
            if not (re.search(rf"\b{re.escape(first_tok)}\b", t_low) or re.search(rf"\b{re.escape(first_tok[0])}\.?\s+{re.escape(last_tok)}\b", t_low)):
                return False, "player_first_mismatch"

    # 7. Print Run (#/N) match
    pr_clean = format_print_run(print_run)
    title_prs = _extract_serial_print_runs_from_text(t_clean, is_slug=False)
    if pr_clean:
        if not title_prs or pr_clean not in title_prs:
            return False, "print_run_mismatch"
    else:
        if title_prs:
            return False, "unexpected_print_run"

    # 8. Subset / Parallel match (boundary-safe + bracket-aware via Core.comp_validator)
    bracket_parts = [
        bp_s for bp_s in re.findall(r"\[([^\]]+)\]", t_clean)
        if re.sub(r"\s+", " ", bp_s.strip().lower()) not in _MARKETPLACE_BRACKET_LABELS
    ]
    if bracket_parts:
        bracket_cmp = compare_variant_tokens(
            sub_clean,
            " ".join(bracket_parts),
            target_print_run=pr_clean,
            candidate_print_run=",".join(sorted(title_prs)),
            context={"set": set_clean, "player": player_name, "card_num": card_number},
        )
        if not bracket_cmp["is_match"]:
            return False, f"variant_bracket_mismatch:{bracket_cmp['reason']}"

    if sub_low in ("", "base", "base set"):
        for bad_tok in _SCP_NON_BASE_SLUG_TOKENS:
            bad_w = bad_tok.replace("-", " ")
            if _contains_token_phrase(set_low, bad_w):
                continue
            if _contains_token_phrase(t_low, bad_w):
                return False, f"non_base_token:{bad_w}"
    else:
        sub_tokens = normalize_variant_tokens(
            sub_clean,
            context_set=set_clean,
            context_player=player_name,
            context_card_num=card_number,
        )
        t_norm_for_sub = re.sub(r"\ba\s*&\s*g\b|\ba\s+and\s+g\b", " ag ", t_low)
        t_var_tokens = normalize_variant_tokens(
            t_clean,
            context_set=set_clean,
            context_player=player_name,
            context_card_num=card_number,
        )
        if sub_tokens and not all(
            (st in t_var_tokens or _contains_token_phrase(t_norm_for_sub, st))
            for st in sub_tokens
        ):
            return False, "subset_token_missing"
        for excl_tok in _SCP_EXCLUSIVE_FINISH_TOKENS:
            excl_w = excl_tok.replace("-", " ")
            if _contains_token_phrase(sub_low, excl_w) or _contains_token_phrase(set_low, excl_w):
                continue
            if _contains_token_phrase(t_low, excl_w):
                return False, f"conflicting_finish:{excl_w}"

    return True, ""


def compute_trimmed_median_comp_price(prices: list[float]) -> dict:
    """
    Computes the outlier-trimmed median market price from matched completed sales:
      - n == 0: returns price=None, confidence="None"
      - n == 1: returns single value, confidence="Medium"
      - n == 2: if max/min > 4.0, uses conservative lower value and marks confidence="Low"
      - n >= 3: applies 1.5*IQR + 3x median ratio outlier rejection, then returns median of inliers
    """
    vals = []
    for p in prices or []:
        try:
            f = float(p)
            if np.isfinite(f) and f > 0.0:
                vals.append(f)
        except Exception:
            continue

    n = len(vals)
    if n == 0:
        return {
            "price": None,
            "sample_count": 0,
            "raw_count": 0,
            "rejected_outliers": 0,
            "min_comp": None,
            "max_comp": None,
            "confidence": "None",
        }
    if n == 1:
        v = round(vals[0], 2)
        return {
            "price": v,
            "sample_count": 1,
            "raw_count": 1,
            "rejected_outliers": 0,
            "min_comp": v,
            "max_comp": v,
            "confidence": "Medium",
        }
    if n == 2:
        lo, hi = sorted(vals)
        if hi / lo > 4.0:
            v_lo = round(lo, 2)
            return {
                "price": v_lo,
                "sample_count": 1,
                "raw_count": 2,
                "rejected_outliers": 1,
                "min_comp": v_lo,
                "max_comp": v_lo,
                "confidence": "Low",
            }
        mid = round((lo + hi) / 2.0, 2)
        return {
            "price": mid,
            "sample_count": 2,
            "raw_count": 2,
            "rejected_outliers": 0,
            "min_comp": round(lo, 2),
            "max_comp": round(hi, 2),
            "confidence": "Medium",
        }

    arr = np.array(sorted(vals), dtype=float)
    q1, q3 = np.percentile(arr, [25, 75])
    iqr = float(q3 - q1)
    raw_med = float(np.median(arr))

    if iqr > 0.0:
        lo_bound = max(raw_med / 3.0, float(q1) - 1.5 * iqr)
        hi_bound = min(raw_med * 3.0, float(q3) + 1.5 * iqr)
    else:
        lo_bound = raw_med / 3.0
        hi_bound = raw_med * 3.0

    inliers = [float(v) for v in arr if lo_bound <= float(v) <= hi_bound]
    if not inliers:
        inliers = [float(v) for v in arr]

    med = round(float(np.median(inliers)), 2)
    confidence = "High" if len(inliers) >= 3 else "Medium"
    return {
        "price": med,
        "sample_count": len(inliers),
        "raw_count": n,
        "rejected_outliers": n - len(inliers),
        "min_comp": round(float(min(inliers)), 2),
        "max_comp": round(float(max(inliers)), 2),
        "confidence": confidence,
    }


def _classify_sportscardspro_slug_match(
    source_url: str,
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    print_run: str = "",
) -> str:
    u_low = str(source_url or "").strip().lower()
    if "/game/" not in u_low:
        return "EXACT"

    parts = u_low.split("/game/", 1)[-1].split("/")
    if len(parts) < 2:
        return "MISMATCH"
    set_slug, card_slug = parts[0], parts[1].split("?")[0].split("#")[0]

    # 1. Hardened <set_slug> validation (rejects sub-product/relic/insert leaks like real-one-relic)
    set_cmp = compare_sportscardspro_set_slug(set_name, subset_name, set_slug)
    if not set_cmp["is_match"]:
        return "MISMATCH"

    cn_clean = re.sub(r"[^a-z0-9]+", "-", strip_accents(str(card_number or "")).lower().lstrip("#")).strip("-")
    if cn_clean and not (
        card_slug.endswith(f"-{cn_clean}")
        or f"-{cn_clean}-" in card_slug
        or card_slug == cn_clean
    ):
        return "MISMATCH"

    p_slug = re.sub(r"[^a-z0-9]+", "-", strip_accents(str(player_name or "")).lower()).strip("-")
    p_tokens = [t for t in p_slug.split("-") if len(t) >= 3]
    if p_tokens and not all(re.search(rf"(?:^|-){re.escape(pt)}(?:-|$)", card_slug) for pt in p_tokens[:2]):
        return "MISMATCH"

    # Print-run compatibility on slug
    pr_clean = format_print_run(print_run)
    slug_prs = _extract_serial_print_runs_from_text(card_slug, is_slug=True)
    if pr_clean:
        if slug_prs and pr_clean not in slug_prs:
            return "MISMATCH"
    else:
        if slug_prs:
            return "MISMATCH"

    rem_slug = card_slug
    for p_tok in [t for t in p_slug.split("-") if len(t) >= 2]:
        rem_slug = re.sub(rf"(?<![a-z0-9]){re.escape(p_tok)}(?![a-z0-9])", "", rem_slug)
    if cn_clean:
        rem_slug = re.sub(rf"(?<![a-z0-9]){re.escape(cn_clean)}(?![a-z0-9])", "", rem_slug)
    rem_slug = re.sub(r"-+", "-", rem_slug).strip("-")

    # Combine subset tokens already satisfied by <set_slug> (e.g. real-one-relic for Real One Relic)
    # with any remaining variant tokens from <card_slug>.
    matched_sub_toks = sorted(set_cmp.get("matched_subset_tokens") or set())
    cand_variant_parts = matched_sub_toks + ([rem_slug.replace("-", " ")] if rem_slug else [])
    cand_variant_str = " ".join(p for p in cand_variant_parts if p).strip()

    # Unified symmetric token-set + print-run comparison for ALL subsets (Base and non-Base)
    # Note: SCP slugs rarely include /N except 1-of-1, so only enforce target_print_run on the slug when slug_prs is present.
    eff_target_pr = pr_clean if slug_prs else ""
    variant_cmp = compare_variant_tokens(
        subset_name,
        cand_variant_str,
        target_print_run=eff_target_pr,
        candidate_print_run=",".join(sorted(slug_prs)),
        context={
            "set": set_name,
            "player": player_name,
            "card_num": card_number,
        },
    )
    if variant_cmp["is_match"]:
        return "EXACT"
    return "MISMATCH"


def _is_valid_sportscardspro_url_for_subset(
    source_url: str,
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    print_run: str = "",
) -> bool:
    return (
        _classify_sportscardspro_slug_match(
            source_url, set_name, subset_name, card_number, player_name, print_run=print_run
        )
        == "EXACT"
    )


def load_market_comps_cache() -> pd.DataFrame:
    ensure_directories()
    if not MARKET_COMPS_CACHE_FILE.exists():
        empty_df = pd.DataFrame(columns=MARKET_COMPS_COLUMNS)
        atomic_write_text(MARKET_COMPS_CACHE_FILE, empty_df.to_csv(index=False), encoding="utf-8-sig")
        return empty_df
    try:
        df = pd.read_csv(MARKET_COMPS_CACHE_FILE, dtype=str, keep_default_na=False)
        modified = False
        for col in MARKET_COMPS_COLUMNS:
            if col not in df.columns:
                df[col] = ""
                modified = True

        if not df.empty:
            try:
                prov_store = load_comp_provenance()
            except Exception:
                prov_store = {}
            keep_rows = []
            for _, row in df.iterrows():
                r_dict = row.to_dict()
                s_n = r_dict.get("Set", "")
                sub_n = r_dict.get("Subset", "Base")
                c_n = r_dict.get("Card Number", "")
                p_n = r_dict.get("Player", "")
                pr_n = format_print_run(r_dict.get("Print Run", ""))
                if r_dict.get("Print Run", "") != pr_n:
                    r_dict["Print Run"] = pr_n
                    modified = True

                expected_ck = build_comp_key(s_n, sub_n, c_n, p_n, print_run=pr_n)
                if not r_dict.get("Comp_Key") or (pr_n and r_dict.get("Comp_Key") != expected_ck):
                    r_dict["Comp_Key"] = expected_ck
                    modified = True

                exact_u = build_sportscardspro_url(s_n, sub_n, c_n, p_n, keep_literal_ampersand=True)

                curr_src = str(r_dict.get("Source_URL") or r_dict.get("Card_URL") or "").strip()
                if not r_dict.get("Card_URL"):
                    r_dict["Card_URL"] = exact_u
                    modified = True

                card_key_row = f"{norm(s_n)}|{canonical_subset_key(sub_n or 'Base', s_n)}|{norm(str(c_n).lstrip('#'))}|{norm(p_n)}|"
                pinned_u = get_pinned_comp_url(r_dict.get("Comp_Key", ""), card_key=card_key_row, data=prov_store) if prov_store else ""
                is_pinned_row = bool(pinned_u) and (
                    str(r_dict.get("Valuation_Source") or "").strip().lower() == "pinned scp match"
                    or canonical_comp_url_key(curr_src) == canonical_comp_url_key(pinned_u)
                )

                match_kind = "EXACT" if is_pinned_row else _classify_sportscardspro_slug_match(curr_src, s_n, sub_n, c_n, p_n, print_run=pr_n)
                if match_kind == "MISMATCH":
                    modified = True
                    continue
                elif match_kind == "PROXY_COMP":
                    # Do not allow proxy comps to masquerade as verified exact comps
                    if r_dict.get("Valuation_Source") != "Uncomped":
                        r_dict["Valuation_Source"] = "Uncomped"
                        r_dict["Ungraded"] = ""
                        r_dict["Comp_Count"] = "0"
                        r_dict["Comp_Confidence"] = "None"
                        modified = True
                else:
                    if r_dict.get("Card_URL") != curr_src and "/game/" in curr_src:
                        r_dict["Card_URL"] = curr_src
                        modified = True
                    if r_dict.get("Comp_URL") == r_dict.get("Card_URL"):
                        r_dict["Comp_URL"] = ""
                        modified = True
                    # Legacy backward compatibility: backfill Valuation_Source on verified cached rows
                    if not str(r_dict.get("Valuation_Source") or "").strip():
                        resolved_src, is_ver = _resolve_comp_valuation_source(r_dict)
                        r_dict["Valuation_Source"] = resolved_src
                        if not str(r_dict.get("Comp_Confidence") or "").strip():
                            r_dict["Comp_Confidence"] = "Medium" if is_ver else "None"
                        if not str(r_dict.get("Comp_Count") or "").strip():
                            r_dict["Comp_Count"] = "0"
                        modified = True

                keep_rows.append(r_dict)

            df = pd.DataFrame(keep_rows, columns=MARKET_COMPS_COLUMNS) if keep_rows else pd.DataFrame(columns=MARKET_COMPS_COLUMNS)
            if modified:
                atomic_write_text(MARKET_COMPS_CACHE_FILE, df.to_csv(index=False), encoding="utf-8-sig")
        elif modified:
            atomic_write_text(MARKET_COMPS_CACHE_FILE, df[MARKET_COMPS_COLUMNS].to_csv(index=False), encoding="utf-8-sig")

        return df[MARKET_COMPS_COLUMNS]
    except Exception:
        return pd.DataFrame(columns=MARKET_COMPS_COLUMNS)


load_market_comps_df = load_market_comps_cache

_COMPS_CACHE_LOCK = threading.RLock()
_COMPS_BY_KEY_CACHE: dict[str, Any] = {
    "key": None,
    "df": None,
    "by_key": None,
}


def _invalidate_market_comps_cache() -> None:
    with _COMPS_CACHE_LOCK:
        _COMPS_BY_KEY_CACHE["key"] = None
        _COMPS_BY_KEY_CACHE["df"] = None
        _COMPS_BY_KEY_CACHE["by_key"] = None


def load_market_comps_by_key_cached() -> tuple[pd.DataFrame, dict[str, dict]]:
    """
    Mtime-cached `(comps_df, comps_by_key)` loader keyed by `MARKET_COMPS_CACHE_FILE`
    and `comp_provenance` mtimes, avoiding repeated CSV parsing and `iterrows()` scans.
    """
    ensure_directories()
    try:
        comps_mt = int(MARKET_COMPS_CACHE_FILE.stat().st_mtime_ns) if MARKET_COMPS_CACHE_FILE.exists() else -1
    except OSError:
        comps_mt = -1
    try:
        from Core.comp_provenance import COMP_PROVENANCE_FILE
        prov_p = Path(COMP_PROVENANCE_FILE)
        prov_mt = int(prov_p.stat().st_mtime_ns) if prov_p.exists() else -1
    except Exception:
        prov_mt = -1
    sig = (str(MARKET_COMPS_CACHE_FILE), comps_mt, prov_mt)
    with _COMPS_CACHE_LOCK:
        if _COMPS_BY_KEY_CACHE.get("key") == sig and _COMPS_BY_KEY_CACHE.get("by_key") is not None:
            return _COMPS_BY_KEY_CACHE["df"], _COMPS_BY_KEY_CACHE["by_key"]

    df = load_market_comps_cache()
    by_key: dict[str, dict] = {}
    if df is not None and not df.empty:
        for rec in df.to_dict(orient="records"):
            ck = str(rec.get("Comp_Key") or "").strip()
            if ck:
                by_key[ck] = rec
    try:
        comps_mt_after = int(MARKET_COMPS_CACHE_FILE.stat().st_mtime_ns) if MARKET_COMPS_CACHE_FILE.exists() else -1
    except OSError:
        comps_mt_after = comps_mt
    sig_after = (str(MARKET_COMPS_CACHE_FILE), comps_mt_after, prov_mt)
    with _COMPS_CACHE_LOCK:
        _COMPS_BY_KEY_CACHE["key"] = sig_after
        _COMPS_BY_KEY_CACHE["df"] = df
        _COMPS_BY_KEY_CACHE["by_key"] = by_key
    return df, by_key


def save_market_comps_cache(df: pd.DataFrame) -> pd.DataFrame:
    ensure_directories()
    out = df.copy()
    for col in MARKET_COMPS_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    out = out.drop_duplicates(subset=["Comp_Key"], keep="last")[MARKET_COMPS_COLUMNS].reset_index(drop=True)
    atomic_write_text(MARKET_COMPS_CACHE_FILE, out.to_csv(index=False), encoding="utf-8-sig")
    _invalidate_market_comps_cache()
    return out


def build_sportscardspro_url(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    keep_literal_ampersand: bool = True,
) -> str:
    s_clean = strip_accents(str(set_name or "")).lower()
    sport_prefix = "baseball-cards"
    for sp, slug in (
        ("football", "football-cards"),
        ("basketball", "basketball-cards"),
        ("hockey", "hockey-cards"),
        ("soccer", "soccer-cards"),
        ("racing", "racing-cards"),
    ):
        if sp in s_clean:
            sport_prefix = slug
            s_clean = s_clean.replace(sp, "").strip()
            break
    s_clean = s_clean.replace("baseball", "")
    if keep_literal_ampersand:
        set_slug = re.sub(r"[^a-z0-9&]+", "-", s_clean).strip("-")
    else:
        set_slug = re.sub(r"[^a-z0-9]+", "-", s_clean.replace("&", "and")).strip("-")

    p_clean = strip_accents(str(player_name or "")).lower().replace("/", "-")
    c_clean = strip_accents(str(card_number or "")).lower().lstrip("#")
    sub_clean = strip_accents(str(subset_name or "Base")).lower()

    if sub_clean in ("", "base", "base set"):
        card_slug = re.sub(r"[^a-z0-9]+", "-", f"{p_clean}-{c_clean}").strip("-")
    else:
        card_slug = re.sub(r"[^a-z0-9]+", "-", f"{p_clean}-{sub_clean}-{c_clean}").strip("-")

    return f"{SPORTSCARDSPRO_BASE_URL}/game/{sport_prefix}-{set_slug}/{card_slug}"


def build_sportscardspro_candidate_urls(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
) -> list[str]:
    """
    Builds ordered direct SportsCardsPro candidate URLs.
    For unqualified Flagship sets (e.g. `2026 Topps Baseball`), tries the numeric
    series slug first (`series-2` for card `#351-700`, `series-1` for `#1-350`)
    before falling back to the bare flagship slug.
    """
    direct_url = build_sportscardspro_url(set_name, subset_name, card_number, player_name, keep_literal_ampersand=True)
    alt_direct_url = build_sportscardspro_url(set_name, subset_name, card_number, player_name, keep_literal_ampersand=False)

    candidates: list[str] = []
    cnum_digits = str(card_number or "").strip().lstrip("#")
    if is_unqualified_flagship_set(set_name, subset_name) and cnum_digits.isdigit():
        cnum_int = int(cnum_digits)
        yr_m = re.search(r"\b(19\d\d|20\d\d)\b", str(set_name or ""))
        set_low = strip_accents(str(set_name or "")).lower()
        if yr_m and "topps" in set_low:
            yr = yr_m.group(1)
            sport_word = "Baseball"
            for sp_k, sp_lbl in (
                ("football", "Football"),
                ("basketball", "Basketball"),
                ("hockey", "Hockey"),
                ("soccer", "Soccer"),
                ("racing", "Racing"),
            ):
                if sp_k in set_low:
                    sport_word = sp_lbl
                    break
            if 351 <= cnum_int <= 700:
                candidates.append(
                    build_sportscardspro_url(
                        f"{yr} Topps Series 2 {sport_word}",
                        subset_name,
                        card_number,
                        player_name,
                        keep_literal_ampersand=True,
                    )
                )
            elif 1 <= cnum_int <= 350:
                candidates.append(
                    build_sportscardspro_url(
                        f"{yr} Topps Series 1 {sport_word}",
                        subset_name,
                        card_number,
                        player_name,
                        keep_literal_ampersand=True,
                    )
                )

    candidates.extend([direct_url, alt_direct_url])
    return list(dict.fromkeys(u for u in candidates if u))


def validate_sportscardspro_card_url(url: str) -> str:
    """
    Validates that `url` is a direct SportsCardsPro card page URL
    (`https://www.sportscardspro.com/game/<set_slug>/<card_slug>`).
    Returns the normalized URL or raises `ValueError`.
    """
    clean = normalize_comp_url(url)
    if not clean:
        raise ValueError("SportsCardsPro card URL is required.")
    m = re.match(
        r"^https?://(?:www\.)?sportscardspro\.com/game/([^/\s?#]+)/([^/\s?#]+)$",
        clean,
        re.IGNORECASE,
    )
    if not m:
        raise ValueError(
            "URL must be a direct SportsCardsPro card page (e.g. https://www.sportscardspro.com/game/<set-slug>/<card-slug>)."
        )
    set_slug, card_slug = m.group(1), m.group(2)
    return f"{SPORTSCARDSPRO_BASE_URL}/game/{set_slug}/{card_slug}"


def _is_url_rejected(url: str, rejected_keys: set[str]) -> bool:
    if not rejected_keys or not url:
        return False
    return canonical_comp_url_key(url) in rejected_keys


def _call_scp_http_get(url: str, headers: dict, http_get: Optional[Callable] = None, timeout: int = 12, allow_redirects: bool = True):
    if callable(http_get):
        try:
            return http_get(url, headers=headers)
        except TypeError:
            return http_get(url)
    return _adaptive_http_get("sportscardspro", url, headers=headers, timeout=timeout, allow_redirects=allow_redirects)


def fetch_valuation_from_pinned_url(
    card_dict: dict,
    url: str,
    http_get: Optional[Callable] = None,
) -> dict:
    """
    Fetches and parses live prices & `comps_used` directly from a user-pinned
    SportsCardsPro card URL, bypassing search heuristics and slug rejection.
    Stamps `Valuation_Source = "Pinned SCP Match"`.
    """
    clean_url = validate_sportscardspro_card_url(url)
    set_name = str(card_dict.get("Set") or card_dict.get("set_name") or card_dict.get("set") or "").strip()
    subset_name = str(card_dict.get("Subset") or card_dict.get("subset") or "Base").strip() or "Base"
    card_number = str(card_dict.get("Card Number") or card_dict.get("Card_Number") or card_dict.get("card_number") or "").strip()
    player_name = str(card_dict.get("Player") or card_dict.get("player") or "").strip()
    pr_clean = format_print_run(card_dict.get("Print Run") or card_dict.get("Print_Run") or card_dict.get("print_run") or "")
    comp_key = build_comp_key(set_name, subset_name, card_number, player_name, print_run=pr_clean)

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }

    resp = _call_scp_http_get(clean_url, headers=headers, http_get=http_get, timeout=12)
    if not resp or getattr(resp, "status_code", 0) != 200 or not getattr(resp, "text", ""):
        status_code = getattr(resp, "status_code", "no response")
        raise ValueError(f"Could not fetch SportsCardsPro page ({status_code}) for {clean_url}")

    parsed = _parse_sportscardspro_html(
        resp.text,
        url=clean_url,
        set_name=set_name,
        subset_name=subset_name,
        card_number=card_number,
        player_name=player_name,
        print_run=pr_clean,
    )
    if not parsed:
        # Fallback parse without strict identity filtering on auction rows so user-pinned pages always parse prices
        parsed = _parse_sportscardspro_html(resp.text, url=clean_url)
    if not parsed:
        raise ValueError(f"No price table or market comps could be parsed from {clean_url}")

    raw_val = _safe_float(parsed.get("Ungraded"), 0.0)
    g7 = _safe_float(parsed.get("Grade_7"), 0.0)
    g8 = _safe_float(parsed.get("Grade_8"), 0.0)
    g9 = _safe_float(parsed.get("Grade_9"), 0.0)
    psa10 = _safe_float(parsed.get("PSA_10"), 0.0)
    bgs95 = _safe_float(parsed.get("BGS_9_5"), 0.0)
    bgs10 = _safe_float(parsed.get("BGS_10"), 0.0)

    if raw_val > 0:
        g7_def = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][7.0], raw_val + 2.00), 2)
        g8_def = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][8.0], raw_val + 4.50), 2)
        g9_def = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][9.0], raw_val * 1.45 + 7.50), 2)
        psa10_def = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][10.0], raw_val * 2.50 + 18.00), 2)
        bgs95_def = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["BGS"][9.5], psa10_def * 0.68), 2)
        bgs10_def = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["BGS"][10.0], psa10_def * 1.35), 2)
        if g7 <= 0:
            g7 = g7_def
        if g8 <= 0:
            g8 = g8_def
        if g9 <= 0:
            g9 = g9_def
        if psa10 <= 0:
            psa10 = psa10_def
        if bgs95 <= 0:
            bgs95 = round(psa10 * 0.68, 2) if parsed.get("PSA_10") else bgs95_def
        if bgs10 <= 0:
            bgs10 = round(psa10 * 1.35, 2) if parsed.get("PSA_10") else bgs10_def

    comps_used = list(parsed.get("comps_used") or [])
    matched_title = str(parsed.get("matched_title") or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    psa_quote = psa10 if psa10 > 0 else (g9 if g9 > 0 else None)
    source_quotes = {
        "sportscardspro": {
            "source_id": "sportscardspro",
            "source_name": "SportsCardsPro",
            "raw_value": round(raw_val, 2) if raw_val > 0 else None,
            "psa_value": round(psa_quote, 2) if psa_quote else None,
            "bgs_value": round(bgs95, 2) if bgs95 > 0 else None,
            "direct_url": clean_url,
            "fetched_at": now_iso,
            "match_kind": "PINNED_EXACT",
            "comp_count": len(comps_used),
        }
    }

    return {
        "Comp_Key": comp_key,
        "Set": set_name,
        "Subset": subset_name,
        "Card Number": card_number.lstrip("#"),
        "Player": player_name,
        "Print Run": pr_clean,
        "Ungraded": f"{raw_val:.2f}" if raw_val > 0 else "",
        "Grade_7": f"{g7:.2f}" if g7 > 0 else "",
        "Grade_8": f"{g8:.2f}" if g8 > 0 else "",
        "Grade_9": f"{g9:.2f}" if g9 > 0 else "",
        "BGS_9_5": f"{bgs95:.2f}" if bgs95 > 0 else "",
        "PSA_10": f"{psa10:.2f}" if psa10 > 0 else "",
        "BGS_10": f"{bgs10:.2f}" if bgs10 > 0 else "",
        "Sales_Volume": parsed.get("Sales_Volume", "pinned_scp"),
        "Valuation_Source": "Pinned SCP Match",
        "Comp_Count": str(len(comps_used)),
        "Comp_Confidence": "High" if len(comps_used) >= 3 else "Medium",
        "Card_URL": clean_url,
        "Comp_URL": "",
        "Source_URL": clean_url,
        "Last_Updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "comps_used": comps_used,
        "direct_url": clean_url,
        "pinned_url": clean_url,
        "matched_title": matched_title,
        "match_kind": "PINNED_EXACT",
        "source_quotes": source_quotes,
    }


def _parse_comp_date_sort_key(date_str: str) -> str:
    """Normalizes common sale date strings into a sortable YYYY-MM-DD key (empty if unparseable)."""
    s = str(date_str or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s[:20], fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m_iso:
        return m_iso.group(1)
    return ""


def _extract_row_date(tr, tds) -> str:
    date_td = tr.find("td", class_=re.compile(r"date", re.IGNORECASE))
    if date_td is not None:
        txt = date_td.get_text(" ", strip=True)
        if txt:
            return txt
    date_pat = re.compile(
        r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|"
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
        re.IGNORECASE,
    )
    for td_c in tds:
        txt = td_c.get_text(" ", strip=True)
        m = date_pat.search(txt)
        if m:
            return m.group(0)
    return ""


def _extract_row_url(title_td, tr) -> str:
    a_el = title_td.find("a", href=True) if title_td is not None else None
    if a_el is None:
        a_el = tr.find("a", href=True)
    if a_el is None:
        return ""
    href = str(a_el.get("href") or "").strip()
    if not href or href.startswith("#") or href.lower().startswith("javascript:"):
        return ""
    if href.startswith("http://") or href.startswith("https://"):
        return href
    return urljoin(f"{SPORTSCARDSPRO_BASE_URL}/", href)


def _extract_completed_sales_median_from_table(
    soup,
    table_id: str,
    set_name: str = "",
    subset_name: str = "Base",
    card_number: str = "",
    player_name: str = "",
    print_run: str = "",
    expected_raw: bool = True,
    expected_grader: str = "",
    expected_grade: str = "",
) -> dict:
    """Extracts and filters completed-sale rows from a SportsCardsPro auction table and computes trimmed median."""
    tbl = soup.find(id=table_id)
    if tbl is not None and getattr(tbl, "name", "") != "table":
        inner_tbl = tbl.find("table")
        if inner_tbl is not None:
            tbl = inner_tbl
    if tbl is None:
        for cand_el in soup.find_all(class_=table_id):
            if getattr(cand_el, "name", "") == "table":
                tbl = cand_el
                break
            inner_tbl = cand_el.find("table")
            if inner_tbl is not None:
                tbl = inner_tbl
                break
    if tbl is None:
        empty_stats = compute_trimmed_median_comp_price([])
        empty_stats["comps_used"] = []
        return empty_stats
    matched_prices: list[float] = []
    matched_comps: list[dict] = []
    has_identity = bool(set_name or player_name or card_number)
    grade_bucket = "Raw" if expected_raw else f"{expected_grader} {expected_grade}".strip()
    for tr in tbl.find_all("tr"):
        tds = tr.find_all("td")
        if not tds:
            continue
        title_td = tr.find("td", class_="title") or (tds[1] if len(tds) > 1 else tds[0])
        row_title = title_td.get_text(" ", strip=True)
        if not row_title:
            continue
        price_td = tr.find("td", class_=re.compile(r"numeric|price", re.IGNORECASE))
        price_val = 0.0
        if price_td is not None:
            price_val = _safe_float(price_td.get_text(" ", strip=True), 0.0)
        if price_val <= 0:
            for td_c in tds:
                m_p = re.search(r"\$([0-9,]+\.\d{2}|[0-9,]+)", td_c.get_text(" ", strip=True))
                if m_p:
                    price_val = _safe_float(m_p.group(1), 0.0)
                    if price_val > 0:
                        break
        if price_val <= 0:
            continue
        if has_identity:
            is_ok, _ = is_comp_listing_exact_match(
                row_title,
                set_name=set_name,
                subset_name=subset_name,
                card_number=card_number,
                player_name=player_name,
                print_run=print_run,
                expected_raw=expected_raw,
                expected_grader=expected_grader,
                expected_grade=expected_grade,
            )
            if not is_ok:
                continue
        rounded_price = round(float(price_val), 2)
        matched_prices.append(rounded_price)
        matched_comps.append({
            "title": row_title,
            "price": rounded_price,
            "date": _extract_row_date(tr, tds),
            "grade_bucket": grade_bucket,
            "url": _extract_row_url(title_td, tr),
            "source": "SportsCardsPro",
        })
    stats = compute_trimmed_median_comp_price(matched_prices)
    stats["comps_used"] = matched_comps
    return stats


def _parse_sportscardspro_html(
    html_text: str,
    url: str = "",
    set_name: str = "",
    subset_name: str = "Base",
    card_number: str = "",
    player_name: str = "",
    print_run: str = "",
) -> Optional[dict]:
    if BeautifulSoup is None or not html_text:
        return None
    soup = BeautifulSoup(html_text, "html.parser")
    text_blob = soup.get_text(" ", strip=True)

    prices = {}
    id_map = {
        "used_price": "Ungraded",
        "complete_price": "Grade_7",
        "new_price": "Grade_8",
        "graded_price": "Grade_9",
        "box_only_price": "BGS_9_5",
        "manual_only_price": "PSA_10",
        "bgs_10_price": "BGS_10",
    }
    for td_id, col_key in id_map.items():
        el = soup.find(id=td_id)
        if el:
            p_span = el.find(class_="price") or el
            val = _safe_float(p_span.get_text(" ", strip=True), 0.0)
            if val > 0:
                prices[col_key] = val

    if not prices:
        m_strip = re.search(
            r"Ungraded\s+Grade\s*7(?:\s*&\s*7\.5)?\s+Grade\s*8(?:\s*&\s*8\.5)?\s+Grade\s*9\s+Grade\s*9\.5\s+PSA\s*10(?:\s+BGS\s*10)?\s+"
            r"(\$[0-9.,]+|-)\s*(?:[+\-]\$[0-9.,]+\s*)?"
            r"(\$[0-9.,]+|-)\s*(?:[+\-]\$[0-9.,]+\s*)?"
            r"(\$[0-9.,]+|-)\s*(?:[+\-]\$[0-9.,]+\s*)?"
            r"(\$[0-9.,]+|-)\s*(?:[+\-]\$[0-9.,]+\s*)?"
            r"(\$[0-9.,]+|-)\s*(?:[+\-]\$[0-9.,]+\s*)?"
            r"(\$[0-9.,]+|-)",
            text_blob,
            re.IGNORECASE,
        )
        if m_strip:
            keys_order = ["Ungraded", "Grade_7", "Grade_8", "Grade_9", "BGS_9_5", "PSA_10"]
            for k, raw_g in zip(keys_order, m_strip.groups()):
                v = _safe_float(raw_g, 0.0)
                if v > 0:
                    prices[k] = v

    # Extract actual completed-sales trimmed medians when sold-listings tables are present
    raw_med_stats = _extract_completed_sales_median_from_table(
        soup,
        "completed-auctions-used",
        set_name=set_name,
        subset_name=subset_name,
        card_number=card_number,
        player_name=player_name,
        print_run=print_run,
        expected_raw=True,
    )
    g9_med_stats = _extract_completed_sales_median_from_table(
        soup,
        "completed-auctions-graded",
        set_name=set_name,
        subset_name=subset_name,
        card_number=card_number,
        player_name=player_name,
        print_run=print_run,
        expected_raw=False,
        expected_grader="PSA",
        expected_grade="9",
    )
    bgs95_med_stats = _extract_completed_sales_median_from_table(
        soup,
        "completed-auctions-box-only",
        set_name=set_name,
        subset_name=subset_name,
        card_number=card_number,
        player_name=player_name,
        print_run=print_run,
        expected_raw=False,
        expected_grader="BGS",
        expected_grade="9.5",
    )
    psa10_med_stats = _extract_completed_sales_median_from_table(
        soup,
        "completed-auctions-manual-only",
        set_name=set_name,
        subset_name=subset_name,
        card_number=card_number,
        player_name=player_name,
        print_run=print_run,
        expected_raw=False,
        expected_grader="PSA",
        expected_grade="10",
    )

    if raw_med_stats["price"] is not None:
        prices["Ungraded"] = raw_med_stats["price"]
    if g9_med_stats["price"] is not None:
        prices["Grade_9"] = g9_med_stats["price"]
    if bgs95_med_stats["price"] is not None:
        prices["BGS_9_5"] = bgs95_med_stats["price"]
    if psa10_med_stats["price"] is not None:
        prices["PSA_10"] = psa10_med_stats["price"]

    if not prices:
        return None

    vol_m = re.search(r"volume:\s*([0-9]+\s+sales?\s+per\s+\w+|rare|[0-9]+\s+sale)", text_blob, re.IGNORECASE)
    vol_str = vol_m.group(1) if vol_m else "live_scp"
    raw_v = prices.get("Ungraded", 0.0)
    psa10_v = prices.get("PSA_10", 0.0)
    bgs95_v = prices.get("BGS_9_5", 0.0)
    bgs10_v = prices.get("BGS_10", 0.0)

    if raw_med_stats["price"] is not None:
        val_source = "Verified Median Comp"
        comp_cnt = str(raw_med_stats["sample_count"])
        comp_conf = raw_med_stats["confidence"]
        match_kind = "VERIFIED_MEDIAN"
    elif raw_v > 0:
        val_source = "Verified SCP Exact"
        comp_cnt = "0"
        comp_conf = "Medium"
        match_kind = "PRICE_GUIDE"
    else:
        val_source = "Uncomped"
        comp_cnt = "0"
        comp_conf = "None"
        match_kind = "UNCOMPED"

    all_comps_used: list[dict] = []
    for st in (raw_med_stats, g9_med_stats, bgs95_med_stats, psa10_med_stats):
        all_comps_used.extend(st.get("comps_used") or [])
    all_comps_used.sort(key=lambda c: _parse_comp_date_sort_key(c.get("date", "")), reverse=True)

    h1_el = soup.find("h1")
    title_el = soup.find("title")
    matched_title = ""
    if h1_el is not None:
        matched_title = h1_el.get_text(" ", strip=True)
    elif title_el is not None:
        matched_title = title_el.get_text(" ", strip=True)

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    psa_quote_val = psa10_v if psa10_v > 0 else (prices.get("Grade_9", 0.0) or None)
    source_quotes = {
        "sportscardspro": {
            "source_id": "sportscardspro",
            "source_name": "SportsCardsPro",
            "raw_value": round(raw_v, 2) if raw_v > 0 else None,
            "psa_value": round(float(psa_quote_val), 2) if psa_quote_val else None,
            "bgs_value": round(bgs95_v, 2) if bgs95_v > 0 else None,
            "direct_url": url,
            "fetched_at": now_iso,
            "match_kind": match_kind,
            "comp_count": len(all_comps_used),
        }
    }

    return {
        "Ungraded": f"{raw_v:.2f}" if raw_v > 0 else "",
        "Grade_7": f"{prices['Grade_7']:.2f}" if prices.get("Grade_7", 0) > 0 else "",
        "Grade_8": f"{prices['Grade_8']:.2f}" if prices.get("Grade_8", 0) > 0 else "",
        "Grade_9": f"{prices['Grade_9']:.2f}" if prices.get("Grade_9", 0) > 0 else "",
        "BGS_9_5": f"{bgs95_v:.2f}" if bgs95_v > 0 else "",
        "PSA_10": f"{psa10_v:.2f}" if psa10_v > 0 else "",
        "BGS_10": f"{bgs10_v:.2f}" if bgs10_v > 0 else "",
        "Sales_Volume": vol_str,
        "Valuation_Source": val_source,
        "Comp_Count": comp_cnt,
        "Comp_Confidence": comp_conf,
        "Source_URL": url,
        "comps_used": all_comps_used,
        "direct_url": url,
        "matched_title": matched_title,
        "match_kind": match_kind,
        "source_quotes": source_quotes,
    }


def _parse_sportscardspro_search_results(
    html_text: str,
    set_name: str,
    card_number: str,
    player_name: str,
    subset_name: str,
    headers: dict,
    exact_card_url: str = "",
    print_run: str = "",
    rejected_urls: Optional[set[str]] = None,
) -> Optional[dict]:
    if BeautifulSoup is None or not html_text:
        return None
    soup = BeautifulSoup(html_text, "html.parser")
    target_cnum = str(card_number or "").strip().lstrip("#").lower()
    target_plr_tokens = [t.lower() for t in re.findall(r"[a-zA-Z]{3,}", strip_accents(str(player_name or "")))]
    target_sub = strip_accents(str(subset_name or "Base")).strip().lower()
    rejected_keys = {canonical_comp_url_key(u) for u in (rejected_urls or set()) if u}

    exact_candidates = []

    for tr in soup.find_all("tr"):
        a_game = tr.find("a", href=re.compile(r"/game/", re.IGNORECASE))
        if not a_game:
            continue
        href = str(a_game.get("href", "")).strip()
        full_game_url = href if href.startswith("http") else f"{SPORTSCARDSPRO_BASE_URL}{href if href.startswith('/') else '/' + href}"

        if _is_url_rejected(full_game_url, rejected_keys):
            continue

        # Direct <set_slug> validation before full slug classification
        if "/game/" in full_game_url.lower():
            slug_parts = full_game_url.lower().split("/game/", 1)[-1].split("/")
            if len(slug_parts) >= 2:
                set_cmp = compare_sportscardspro_set_slug(set_name, subset_name, slug_parts[0])
                if not set_cmp["is_match"]:
                    continue

        match_type = _classify_sportscardspro_slug_match(
            full_game_url, set_name, subset_name, card_number, player_name, print_run=print_run
        )
        if match_type != "EXACT":
            continue

        title_cell = tr.find("td", class_="title") or a_game
        raw_row_title = title_cell.get_text(" ", strip=True)
        row_title = strip_accents(raw_row_title).lower()

        # Validate [Variant] brackets for ALL subsets (both Base and non-Base!)
        if "[" in raw_row_title and "]" in raw_row_title:
            bracket_inside = re.findall(r"\[([^\]]+)\]", raw_row_title)
            bracket_text = " ".join(b.strip() for b in bracket_inside if b.strip())
            if bracket_text:
                row_prs = _extract_serial_print_runs_from_text(raw_row_title, is_slug=False)
                eff_target_pr = format_print_run(print_run) if row_prs else ""
                bracket_cmp = compare_variant_tokens(
                    subset_name,
                    bracket_text,
                    target_print_run=eff_target_pr,
                    candidate_print_run=",".join(sorted(row_prs)),
                    context={
                        "set": set_name,
                        "player": player_name,
                        "card_num": card_number,
                    },
                )
                if not bracket_cmp["is_match"]:
                    continue

        price_cells = tr.find_all("td", class_=re.compile(r"price", re.IGNORECASE))
        p_vals = [_safe_float(td.get_text(" ", strip=True), 0.0) for td in price_cells[:3]] if price_cells else []
        inline_prices = {
            "Ungraded": p_vals[0] if len(p_vals) > 0 and p_vals[0] > 0 else 0.0,
            "Grade_9": p_vals[1] if len(p_vals) > 1 and p_vals[1] > 0 else 0.0,
            "PSA_10": p_vals[2] if len(p_vals) > 2 and p_vals[2] > 0 else 0.0,
        }
        has_inline_price = any(v > 0 for v in inline_prices.values())

        score = 0
        if target_cnum and re.search(rf"(?:#|\b){re.escape(target_cnum)}\b", row_title):
            score += 45
        matched_plr_toks = sum(1 for pt in target_plr_tokens if pt in row_title)
        if target_plr_tokens and matched_plr_toks == 0:
            continue
        score += matched_plr_toks * 20
        if has_inline_price:
            score += 15

        exact_candidates.append({
            "url": full_game_url,
            "title": raw_row_title,
            "score": score,
            "inline_prices": inline_prices,
            "has_price": has_inline_price,
        })

    exact_candidates.sort(key=lambda x: x["score"], reverse=True)

    if exact_candidates:
        best_ex = exact_candidates[0]
        try:
            g_resp = _adaptive_http_get("sportscardspro", best_ex["url"], headers=headers, timeout=10)
            if g_resp and g_resp.status_code == 200:
                parsed_full = _parse_sportscardspro_html(
                    g_resp.text,
                    url=best_ex["url"],
                    set_name=set_name,
                    subset_name=subset_name,
                    card_number=card_number,
                    player_name=player_name,
                    print_run=print_run,
                )
                if parsed_full:
                    parsed_full["Card_URL"] = best_ex["url"]
                    parsed_full["Comp_URL"] = ""
                    parsed_full["Source_URL"] = best_ex["url"]
                    return parsed_full
        except Exception:
            pass

        if best_ex["has_price"]:
            ip = best_ex["inline_prices"]
            raw_v, g9_v, psa10_v = ip["Ungraded"], ip["Grade_9"], ip["PSA_10"]
            bgs95_est = round(psa10_v * 0.65, 2) if psa10_v > 0 else 0.0
            mk = "PRICE_GUIDE" if raw_v > 0 else "UNCOMPED"
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            return {
                "Ungraded": f"{raw_v:.2f}" if raw_v > 0 else "",
                "Grade_7": "",
                "Grade_8": "",
                "Grade_9": f"{g9_v:.2f}" if g9_v > 0 else "",
                "BGS_9_5": f"{bgs95_est:.2f}" if bgs95_est > 0 else "",
                "PSA_10": f"{psa10_v:.2f}" if psa10_v > 0 else "",
                "BGS_10": f"{psa10_v * 1.35:.2f}" if psa10_v > 0 else "",
                "Sales_Volume": "Exact Match",
                "Valuation_Source": "Verified SCP Exact" if raw_v > 0 else "Uncomped",
                "Comp_Count": "0",
                "Comp_Confidence": "Medium" if raw_v > 0 else "None",
                "Card_URL": best_ex["url"],
                "Comp_URL": "",
                "Source_URL": best_ex["url"],
                "comps_used": [],
                "direct_url": best_ex["url"],
                "matched_title": best_ex.get("title", ""),
                "match_kind": mk,
                "source_quotes": {
                    "sportscardspro": {
                        "source_id": "sportscardspro",
                        "source_name": "SportsCardsPro",
                        "raw_value": round(raw_v, 2) if raw_v > 0 else None,
                        "psa_value": round(psa10_v or g9_v, 2) if (psa10_v or g9_v) else None,
                        "bgs_value": bgs95_est if bgs95_est > 0 else None,
                        "direct_url": best_ex["url"],
                        "fetched_at": now_iso,
                        "match_kind": mk,
                        "comp_count": 0,
                    }
                },
            }

    return None


def fetch_card_market_comps(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    print_run: str = "",
    fallback_raw_price: float = 0.0,
    rejected_urls: Optional[set[str]] = None,
    pinned_url: str = "",
    ignore_pinned: bool = False,
    http_get: Optional[Callable] = None,
) -> dict:
    pr_clean = format_print_run(print_run)
    comp_key = build_comp_key(set_name, subset_name, card_number, player_name, print_run=pr_clean)
    card_key = f"{norm(set_name)}|{canonical_subset_key(subset_name or 'Base', set_name)}|{norm(str(card_number).lstrip('#'))}|{norm(player_name)}|"

    # Auto-load persisted rejected_urls and pinned_url from comp_provenance.json when omitted
    if rejected_urls is None:
        try:
            loaded_rej = get_rejected_comp_urls(comp_key, card_key=card_key)
        except Exception:
            loaded_rej = []
        rejected_keys = {canonical_comp_url_key(u) for u in loaded_rej if u}
    else:
        rejected_keys = {canonical_comp_url_key(u) for u in rejected_urls if u}

    effective_pinned = normalize_comp_url(pinned_url)
    if not effective_pinned and not ignore_pinned:
        try:
            effective_pinned = get_pinned_comp_url(comp_key, card_key=card_key)
        except Exception:
            effective_pinned = ""

    if effective_pinned and not ignore_pinned:
        try:
            pinned_res = fetch_valuation_from_pinned_url(
                {
                    "Set": set_name,
                    "Subset": subset_name,
                    "Card Number": card_number,
                    "Player": player_name,
                    "Print Run": pr_clean,
                },
                effective_pinned,
                http_get=http_get,
            )
            try:
                upsert_card_provenance(
                    comp_key,
                    pinned_res.get("source_quotes") or {},
                    pinned_res.get("comps_used") or [],
                    card_key=card_key,
                    matched_title=str(pinned_res.get("matched_title") or ""),
                    direct_url=effective_pinned,
                    match_kind="PINNED_EXACT",
                    pinned_url=effective_pinned,
                )
            except Exception:
                pass
            return pinned_res
        except Exception:
            pass

    candidate_urls = build_sportscardspro_candidate_urls(set_name, subset_name, card_number, player_name)
    direct_url = candidate_urls[0] if candidate_urls else build_sportscardspro_url(set_name, subset_name, card_number, player_name, keep_literal_ampersand=True)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }

    verified_exact_url = "" if _is_url_rejected(direct_url, rejected_keys) else direct_url
    extracted = None

    for cand_u in candidate_urls:
        if _is_url_rejected(cand_u, rejected_keys):
            continue
        try:
            resp = _call_scp_http_get(cand_u, headers=headers, http_get=http_get, timeout=10)
            if resp and resp.status_code == 200 and "Ungraded" in resp.text:
                final_u = getattr(resp, "url", "") or cand_u
                if _is_url_rejected(final_u, rejected_keys):
                    continue
                if _is_valid_sportscardspro_url_for_subset(
                    final_u, set_name, subset_name, card_number, player_name, print_run=pr_clean
                ):
                    verified_exact_url = final_u
                    extracted = _parse_sportscardspro_html(
                        resp.text,
                        url=final_u,
                        set_name=set_name,
                        subset_name=subset_name,
                        card_number=card_number,
                        player_name=player_name,
                        print_run=pr_clean,
                    )
                    if extracted:
                        extracted["Card_URL"] = verified_exact_url
                        extracted["Comp_URL"] = ""
                        extracted["Source_URL"] = verified_exact_url
                        break
        except Exception:
            continue

    if extracted is None:
        first_player = str(player_name or "").split("/")[0].strip()
        q_parts = [set_name, f"#{str(card_number).lstrip('#')}", first_player]
        if subset_name and subset_name.lower() != "base":
            q_parts.append(subset_name)
        if pr_clean:
            q_parts.append(f"/{pr_clean}")
        search_url = f"{SPORTSCARDSPRO_BASE_URL}/search-products?q={quote(' '.join(q_parts))}&type=prices"
        try:
            s_resp = _call_scp_http_get(search_url, headers=headers, http_get=http_get, timeout=12, allow_redirects=True)
            if s_resp and s_resp.status_code == 200:
                s_final_u = getattr(s_resp, "url", "") or search_url
                if "/game/" in s_final_u:
                    if not _is_url_rejected(s_final_u, rejected_keys):
                        match_kind = _classify_sportscardspro_slug_match(
                            s_final_u, set_name, subset_name, card_number, player_name, print_run=pr_clean
                        )
                        if match_kind == "EXACT":
                            verified_exact_url = s_final_u
                            extracted = _parse_sportscardspro_html(
                                s_resp.text,
                                url=s_final_u,
                                set_name=set_name,
                                subset_name=subset_name,
                                card_number=card_number,
                                player_name=player_name,
                                print_run=pr_clean,
                            )
                            if extracted:
                                extracted["Card_URL"] = verified_exact_url
                                extracted["Comp_URL"] = ""
                                extracted["Source_URL"] = verified_exact_url
                else:
                    extracted = _parse_sportscardspro_search_results(
                        s_resp.text,
                        set_name,
                        card_number,
                        player_name,
                        subset_name,
                        headers,
                        exact_card_url=verified_exact_url,
                        print_run=pr_clean,
                        rejected_urls=rejected_keys,
                    )
        except Exception:
            extracted = None

    raw_val = _safe_float((extracted or {}).get("Ungraded"), 0.0)
    final_card_url = (extracted or {}).get("Card_URL") or verified_exact_url
    final_comp_url = (extracted or {}).get("Comp_URL", "")

    if raw_val <= 0:
        return {
            "Comp_Key": comp_key,
            "Set": str(set_name).strip(),
            "Subset": str(subset_name or "Base").strip(),
            "Card Number": str(card_number).strip().lstrip("#"),
            "Player": str(player_name).strip(),
            "Print Run": pr_clean,
            "Ungraded": "",
            "Grade_7": "",
            "Grade_8": "",
            "Grade_9": "",
            "BGS_9_5": "",
            "PSA_10": "",
            "BGS_10": "",
            "Sales_Volume": "Uncomped (No exact sales found)",
            "Valuation_Source": "Uncomped",
            "Comp_Count": "0",
            "Comp_Confidence": "None",
            "Card_URL": final_card_url,
            "Comp_URL": "",
            "Source_URL": final_card_url,
            "Last_Updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "comps_used": [],
            "direct_url": final_card_url,
            "matched_title": (extracted or {}).get("matched_title", ""),
            "match_kind": "UNCOMPED",
            "source_quotes": {},
        }

    g7_default = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][7.0], raw_val + 2.00), 2)
    g8_default = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][8.0], raw_val + 4.50), 2)
    g9_default = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][9.0], raw_val * 1.45 + 7.50), 2)
    psa10_default = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][10.0], raw_val * 2.50 + 18.00), 2)
    bgs95_default = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["BGS"][9.5], psa10_default * 0.68), 2)
    bgs10_default = round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["BGS"][10.0], psa10_default * 1.35), 2)

    g7 = _safe_float((extracted or {}).get("Grade_7"), g7_default)
    g8 = _safe_float((extracted or {}).get("Grade_8"), g8_default)
    g9 = _safe_float((extracted or {}).get("Grade_9"), g9_default)
    psa10 = _safe_float((extracted or {}).get("PSA_10"), psa10_default)
    bgs95 = _safe_float((extracted or {}).get("BGS_9_5"), round(psa10 * 0.68, 2) if (extracted or {}).get("PSA_10") else bgs95_default)
    bgs10 = _safe_float((extracted or {}).get("BGS_10"), round(psa10 * 1.35, 2) if (extracted or {}).get("PSA_10") else bgs10_default)

    comps_used = list((extracted or {}).get("comps_used") or [])
    matched_title = str((extracted or {}).get("matched_title") or "").strip()
    match_kind = str((extracted or {}).get("match_kind") or ("VERIFIED_MEDIAN" if comps_used else "PRICE_GUIDE")).strip()
    source_quotes = dict((extracted or {}).get("source_quotes") or {})
    if "sportscardspro" not in source_quotes:
        source_quotes["sportscardspro"] = {
            "source_id": "sportscardspro",
            "source_name": "SportsCardsPro",
            "raw_value": round(raw_val, 2),
            "psa_value": round(psa10, 2) if psa10 > 0 else (round(g9, 2) if g9 > 0 else None),
            "bgs_value": round(bgs95, 2) if bgs95 > 0 else None,
            "direct_url": final_card_url,
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "match_kind": match_kind,
            "comp_count": len(comps_used),
        }

    # Build 5-part card_key compatible with Core.valuation_store.build_values_card_key
    card_key = f"{norm(set_name)}|{canonical_subset_key(subset_name or 'Base', set_name)}|{norm(str(card_number).lstrip('#'))}|{norm(player_name)}|"
    try:
        upsert_card_provenance(
            comp_key,
            source_quotes,
            comps_used,
            card_key=card_key,
            matched_title=matched_title,
            direct_url=final_card_url,
            match_kind=match_kind,
        )
    except Exception:
        pass

    return {
        "Comp_Key": comp_key,
        "Set": str(set_name).strip(),
        "Subset": str(subset_name or "Base").strip(),
        "Card Number": str(card_number).strip().lstrip("#"),
        "Player": str(player_name).strip(),
        "Print Run": pr_clean,
        "Ungraded": f"{raw_val:.2f}",
        "Grade_7": f"{g7:.2f}",
        "Grade_8": f"{g8:.2f}",
        "Grade_9": f"{g9:.2f}",
        "BGS_9_5": f"{bgs95:.2f}",
        "PSA_10": f"{psa10:.2f}",
        "BGS_10": f"{bgs10:.2f}",
        "Sales_Volume": (extracted or {}).get("Sales_Volume", "live_scp"),
        "Valuation_Source": (extracted or {}).get("Valuation_Source", "Verified SCP Exact"),
        "Comp_Count": (extracted or {}).get("Comp_Count", "0"),
        "Comp_Confidence": (extracted or {}).get("Comp_Confidence", "Medium"),
        "Card_URL": final_card_url,
        "Comp_URL": final_comp_url,
        "Source_URL": final_card_url,
        "Last_Updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "comps_used": comps_used,
        "direct_url": final_card_url,
        "matched_title": matched_title,
        "match_kind": match_kind,
        "source_quotes": source_quotes,
    }


def purge_mismatched_comps_and_recalculate_inventory(inv_df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    comps_df = load_market_comps_cache()
    comps_by_key = {str(r["Comp_Key"]): r.to_dict() for _, r in comps_df.iterrows() if r.get("Comp_Key")}
    try:
        prune_comp_provenance(set(comps_by_key.keys()))
    except Exception:
        pass

    if inv_df is None or inv_df.empty:
        return inv_df, 0

    out = inv_df.copy()
    if "Valuation_Source" not in out.columns:
        out["Valuation_Source"] = ""
    reset_count = 0
    tiers_data = load_grading_tiers_cache()
    settings = load_market_alert_settings()
    pricing_cfg = _load_pricing_strategy_settings()
    try:
        prov_store = load_comp_provenance()
    except Exception:
        prov_store = {}

    for row_idx, row in out.iterrows():
        r_dict = row.to_dict()
        pr_s = format_print_run(r_dict.get("Print Run", ""))
        row_ck = build_comp_key(
            r_dict.get("Set", ""),
            r_dict.get("Subset", "Base"),
            r_dict.get("Card Number", ""),
            r_dict.get("Player", ""),
            print_run=pr_s,
        )
        row_card_key = (
            f"{norm(r_dict.get('Set', ''))}|"
            f"{canonical_subset_key(r_dict.get('Subset', 'Base') or 'Base', r_dict.get('Set', ''))}|"
            f"{norm(str(r_dict.get('Card Number', '')).lstrip('#'))}|"
            f"{norm(r_dict.get('Player', ''))}|"
        )
        is_pinned = bool(get_pinned_comp_url(row_ck, card_key=row_card_key, data=prov_store)) if prov_store else False

        comp_rec = _lookup_comp_row(
            comps_by_key,
            r_dict.get("Set", ""),
            r_dict.get("Subset", "Base"),
            r_dict.get("Card Number", ""),
            r_dict.get("Player", ""),
            print_run=pr_s,
        )
        _, is_verified_comp = _resolve_comp_valuation_source(comp_rec)
        curr_raw = _safe_float(r_dict.get("Raw_Price"), 0.0)
        val_src_low = str(r_dict.get("Valuation_Source") or "").strip().lower()
        is_manual = val_src_low == "manual"
        is_pinned_val = is_pinned or (val_src_low == "pinned scp match" and curr_raw > 0.0)

        if not is_verified_comp and not is_manual and not is_pinned_val and curr_raw > 0.0:
            r_dict["Raw_Price"] = ""
            r_dict["Valuation_Source"] = "Uncomped"
            r_dict["PSA_9_Price"] = ""
            r_dict["BGS_9_5_Price"] = ""
            r_dict["PSA_10_Price"] = ""
            reset_count += 1

        if is_pinned_val and not is_verified_comp and curr_raw > 0.0:
            # Preserve pinned card's existing inventory prices even if Market_Comps row was absent
            continue

        roi_res = compute_tier_aware_roi_and_recommendation(
            r_dict,
            comp_row=comp_rec,
            tiers_data=tiers_data,
            min_grade_net_gain=float(settings.get("min_grade_net_gain", 15.0)),
            min_grade_roi_pct=float(settings.get("min_grade_roi_pct", 35.0)),
            pricing_cfg=pricing_cfg,
        )
        for k, v in roi_res.items():
            out.at[row_idx, k] = v

    record_collection_value_snapshot(out, persist_to_disk=True)
    return out, reset_count


# ==============================================================================
# 3. RECOMMENDATION ENGINE (WITH < 7.0 GRADE GUARD UNLESS SERIAL / SPECIAL CARD)
# ==============================================================================
def _load_pricing_strategy_settings() -> dict:
    defaults = {
        "market_markup_pct": 0.0,
        "make_offer_markup_pct": 25.0,
        "rookie_serial_bonus_pct": 0.0,
        "gem_mint_pregrade_bonus_pct": 0.0,
        "global_min_price_floor": 0.99,
        "target_min_net_profit_per_card": 0.50,
        "per_card_supplies_cost": 0.18,
        "per_order_packaging_cost": 0.35,
        "per_order_shipping_cost": 0.00,
        "marketplace_fee_pct": 13.25,
        "fixed_transaction_fee": 0.30,
        "computed_unit_cogs_and_overhead": 0.25,
    }
    if EXPENSES_PRICING_CONFIG_FILE.exists():
        try:
            with open(EXPENSES_PRICING_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "pricing_strategy" in data:
                defaults.update(data["pricing_strategy"])
        except Exception:
            pass
    return defaults


def is_serial_or_special_card(card_row: dict) -> bool:
    """
    Returns True if a card is serial-numbered (`Print Run` present / `#/N` / `1/1`) or
    otherwise a unique/special card (`Auto`, `Relic`, `Mem`, `SSP`, `SP`, `SuperFractor`,
    `Printing Plate`, `Golden Mirror`, `Case Hit`, `Rip Card`, `Wood`, `Metal`, `1/1`).
    """
    pr_str = format_print_run(card_row.get("Print Run") or card_row.get("Print_Run") or "")
    if pr_str:
        return True

    attrs_up = str(card_row.get("Attributes", "")).upper()
    if re.search(r"(#/\d+|1/1|\bAUTO\b|\bAU\b|\bMEM\b|\bREL\b|\bSSP\b|\bSP\b|\bHOF\b)", attrs_up):
        return True

    sub_up = str(card_row.get("Subset") or card_row.get("Subset_Parallel") or "").upper()
    special_keywords = (
        "AUTO", "RELIC", "PATCH", "JERSEY", "FRAMED", "SUPERFRACTOR",
        "FOILFRACTOR", "PRINTING PLATE", "GOLDEN MIRROR", "TRUE PHOTO",
        "SSP", "CASE HIT", "HOME FIELD ADVANTAGE", "HEAVY LUMBER",
        "RIP CARD", "WOOD", "METAL", "SILK", "CLOTH", "1/1", "BLACK FINITE",
        "GOLD VINYL", "BOOKLET", "CUT SIGNATURE",
    )
    return any(kw in sub_up for kw in special_keywords)


def compute_tier_aware_roi_and_recommendation(
    card_row: dict,
    comp_row: Optional[dict] = None,
    tiers_data: Optional[dict] = None,
    min_grade_net_gain: float = 15.0,
    min_grade_roi_pct: float = 35.0,
    pricing_cfg: Optional[dict] = None,
) -> dict:
    """
    Recommendation Engine:
      - Calculates Raw_Price, Min_Sale_Price, Rec_Sale_Price, PSA/BGS Comps, and Net EV.
      - Enforces the < 7.0 Grade Guard: NEVER recommends grading (`GRADE PSA`, `GRADE BGS`,
        or `PC SLAB`) for any card whose estimated grade (`max(Est_PSA, Est_BGS)`) is < 7.0
        UNLESS `is_serial_or_special_card(card_row)` is True AND Net Gain > $0.
    """
    if tiers_data is None:
        tiers_data = load_grading_tiers_cache()
    if pricing_cfg is None:
        pricing_cfg = _load_pricing_strategy_settings()

    comp_src, comp_verified = _resolve_comp_valuation_source(comp_row)
    existing_val_src = str(card_row.get("Valuation_Source") or "").strip()
    existing_raw = _safe_float(card_row.get("Raw_Price"), 0.0)

    if existing_val_src.lower() == "manual" and existing_raw > 0.0:
        raw_val = existing_raw
        valuation_source = "Manual"
    elif comp_verified:
        raw_val = _safe_float((comp_row or {}).get("Ungraded"), 0.0)
        valuation_source = comp_src
    else:
        raw_val = 0.0
        valuation_source = "Uncomped"

    unit_cogs = float(pricing_cfg.get("computed_unit_cogs_and_overhead", 0.25))
    set_cogs_map = pricing_cfg.get("per_set_unit_cogs", {})
    card_set_name = str(card_row.get("Set", "")).strip()
    if isinstance(set_cogs_map, dict) and card_set_name in set_cogs_map:
        unit_cogs = float(set_cogs_map[card_set_name])

    supplies_cost = (
        float(pricing_cfg.get("per_card_supplies_cost", 0.18))
        + float(pricing_cfg.get("per_order_packaging_cost", 0.35))
        + float(pricing_cfg.get("per_order_shipping_cost", 0.00))
    )
    fixed_fee = float(pricing_cfg.get("fixed_transaction_fee", 0.30))
    fee_rate = min(0.50, max(0.0, float(pricing_cfg.get("marketplace_fee_pct", 13.25)) / 100.0))
    min_profit = float(pricing_cfg.get("target_min_net_profit_per_card", 0.50))
    global_floor = float(pricing_cfg.get("global_min_price_floor", 0.99))

    break_even_price = (unit_cogs + supplies_cost + fixed_fee) / max(0.10, 1.0 - fee_rate)
    min_sale_price = max(global_floor, round(break_even_price + (min_profit / max(0.10, 1.0 - fee_rate)), 2))
    hold_tag = str(card_row.get("Hold_Tag", "For Sale")).strip() or "For Sale"

    if raw_val <= 0.0:
        is_pc = ("Personal Collection" in hold_tag) or (str(card_row.get("Status", "")) == "PC / Hold")
        uncomped_action = "PC HOLD (Uncomped)" if is_pc else f"UNCOMPED — NEEDS COMP (Min ${min_sale_price:.2f})"
        return {
            "Raw_Price": "",
            "Valuation_Source": "Uncomped",
            "Min_Sale_Price": f"{min_sale_price:.2f}",
            "Rec_Sale_Price": f"{min_sale_price:.2f}",
            "PSA_9_Price": "",
            "BGS_9_5_Price": "",
            "PSA_10_Price": "",
            "Est_Graded_PSA": "",
            "Est_Graded_BGS": "",
            "EV_PSA": "",
            "EV_BGS": "",
            "Best_Grader": "RAW",
            "Max_Net_Gain": "",
            "Recommended_Action": uncomped_action,
        }

    est_phys = float(
        np.clip(
            round(
                _safe_float(
                    card_row.get("Est_Grade") or card_row.get("Est_BGS") or card_row.get("Est_PSA"),
                    9.0,
                )
                * 2.0
            )
            / 2.0,
            1.0,
            10.0,
        )
    )
    est_psa_grade = float(
        np.clip(
            round(_safe_float(card_row.get("Est_PSA") or est_phys, 9.0) * 2.0) / 2.0,
            1.0,
            10.0,
        )
    )
    est_bgs = float(
        np.clip(
            round(_safe_float(card_row.get("Est_BGS") or est_phys, 9.0) * 2.0) / 2.0,
            1.0,
            10.0,
        )
    )
    highest_est_grade = max(est_phys, est_psa_grade, est_bgs)

    psa9_comp = _safe_float(
        (comp_row or {}).get("Grade_9") or card_row.get("PSA_9_Price"),
        round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][9.0], raw_val * 1.45 + 7.50), 2),
    )
    psa10_comp = _safe_float(
        (comp_row or {}).get("PSA_10") or card_row.get("PSA_10_Price"),
        round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][10.0], raw_val * 2.50 + 18.00), 2),
    )
    bgs95_comp = _safe_float(
        (comp_row or {}).get("BGS_9_5") or card_row.get("BGS_9_5_Price"),
        round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["BGS"][9.5], psa10_comp * 0.68), 2),
    )
    bgs10_comp = _safe_float(
        (comp_row or {}).get("BGS_10"),
        round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["BGS"][10.0], psa10_comp * 1.35), 2),
    )
    g8_comp = _safe_float(
        (comp_row or {}).get("Grade_8"),
        round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][8.0], raw_val + 4.50), 2),
    )
    g7_comp = _safe_float(
        (comp_row or {}).get("Grade_7"),
        round(max(raw_val * DEFAULT_GRADE_MULTIPLIERS["PSA"][7.0], raw_val + 2.00), 2),
    )

    def _grade_val_lookup(grader: str, g_num: float) -> float:
        if g_num >= 10.0:
            return psa10_comp if grader == "PSA" else bgs10_comp
        if g_num == 9.5:
            return bgs95_comp
        if g_num == 9.0:
            return psa9_comp
        if g_num in (8.5, 8.0):
            return g8_comp if g_num == 8.0 else round(0.5 * (g8_comp + psa9_comp), 2)
        if g_num in (7.5, 7.0):
            return g7_comp
        mult_map = DEFAULT_GRADE_MULTIPLIERS.get(grader, {})
        mult = mult_map.get(g_num, 0.70)
        return raw_val * mult

    psa_dist = PSA_PROB_MATRIX.get(est_phys, PSA_PROB_MATRIX[9.0])
    gross_ev_psa = sum(prob * _grade_val_lookup("PSA", g) for g, prob in psa_dist.items())
    direct_psa_slab_val = _grade_val_lookup("PSA", est_psa_grade)
    psa_top_val = max(gross_ev_psa, direct_psa_slab_val)
    psa_tier = resolve_grading_tier_fee("PSA", declared_value=psa_top_val, tiers_data=tiers_data)
    net_ev_psa = gross_ev_psa - psa_tier["price"]
    gain_psa = net_ev_psa - raw_val
    roi_psa = (gain_psa / max(1.0, raw_val + psa_tier["price"])) * 100.0

    bgs_dist = BGS_PROB_MATRIX.get(est_bgs, BGS_PROB_MATRIX[9.0])
    gross_ev_bgs = sum(prob * _grade_val_lookup("BGS", g) for g, prob in bgs_dist.items())
    direct_bgs_slab_val = _grade_val_lookup("BGS", est_bgs)
    bgs_top_val = max(gross_ev_bgs, direct_bgs_slab_val)
    bgs_tier = resolve_grading_tier_fee("BGS", declared_value=bgs_top_val, tiers_data=tiers_data)
    net_ev_bgs = gross_ev_bgs - bgs_tier["price"]
    gain_bgs = net_ev_bgs - raw_val
    roi_bgs = (gain_bgs / max(1.0, raw_val + bgs_tier["price"])) * 100.0

    if gain_psa >= gain_bgs:
        best_grader = "PSA"
        max_gain = gain_psa
        best_roi = roi_psa
        best_tier_lbl = f"PSA {psa_tier['tier']} (${psa_tier['price']:.0f})"
    else:
        best_grader = "BGS"
        max_gain = gain_bgs
        best_roi = roi_bgs
        best_tier_lbl = f"BGS {bgs_tier['tier']} (${bgs_tier['price']:.0f})"

    base_markup_pct = float(pricing_cfg.get("market_markup_pct", 0.0))
    offer_markup_pct = float(pricing_cfg.get("make_offer_markup_pct", 25.0))
    effective_markup_pct = max(base_markup_pct, offer_markup_pct) if "Make Me an Offer" in hold_tag else base_markup_pct

    pr_str = format_print_run(card_row.get("Print Run") or card_row.get("Print_Run") or "")
    sub_str = str(card_row.get("Subset") or card_row.get("Subset_Parallel") or "Base").strip()
    if pr_str or sub_str.upper() not in ("BASE", "BASE SET"):
        effective_markup_pct += float(pricing_cfg.get("rookie_serial_bonus_pct", 0.0))
    if max(est_psa_grade, est_bgs) >= 9.5:
        effective_markup_pct += float(pricing_cfg.get("gem_mint_pregrade_bonus_pct", 0.0))

    target_market_price = round(raw_val * (1.0 + effective_markup_pct / 100.0), 2)
    if "Make Me an Offer" in hold_tag:
        target_market_price = max(target_market_price, round(gross_ev_psa * 0.55, 2))

    rec_sale_price = max(min_sale_price, target_market_price)

    # STRICT < 7.0 GRADE GUARD:
    # Do NOT recommend grading for any card with an estimated grade < 7.0 unless it is
    # a serial-numbered card or a unique/special card (Auto, Relic, 1/1, SSP, etc.)
    is_special = is_serial_or_special_card(card_row)
    eligible_for_grading = (highest_est_grade >= 7.0) and (
        highest_est_grade >= 8.5 or is_special
    ) or (highest_est_grade < 7.0 and is_special)

    if "Personal Collection" in hold_tag or str(card_row.get("Status", "")) == "PC / Hold":
        if eligible_for_grading and max_gain >= min_grade_net_gain and (highest_est_grade >= 9.5 or is_special):
            action = f"PC SLAB {best_grader} (+${max_gain:.2f} | Est Slab ${max(gross_ev_psa, gross_ev_bgs):.2f})"
        else:
            action = f"PC HOLD (Est Slab ${max(gross_ev_psa, gross_ev_bgs):.2f})"
    elif eligible_for_grading and max_gain >= min_grade_net_gain and best_roi >= min_grade_roi_pct:
        action = f"GRADE {best_grader} (+${max_gain:.2f} Net | {best_tier_lbl})"
    elif rec_sale_price >= 2.50:
        action = f"LIST RAW (${rec_sale_price:.2f} | Min ${min_sale_price:.2f})"
    else:
        action = f"BULK / LOT (${rec_sale_price:.2f} | Min ${min_sale_price:.2f})"

    return {
        "Raw_Price": f"{raw_val:.2f}",
        "Valuation_Source": valuation_source,
        "Min_Sale_Price": f"{min_sale_price:.2f}",
        "Rec_Sale_Price": f"{rec_sale_price:.2f}",
        "PSA_9_Price": f"{psa9_comp:.2f}",
        "BGS_9_5_Price": f"{bgs95_comp:.2f}",
        "PSA_10_Price": f"{psa10_comp:.2f}",
        "Est_Graded_PSA": f"{gross_ev_psa:.2f}",
        "Est_Graded_BGS": f"{gross_ev_bgs:.2f}",
        "EV_PSA": f"{net_ev_psa:.2f}",
        "EV_BGS": f"{net_ev_bgs:.2f}",
        "Best_Grader": best_grader if (eligible_for_grading and max_gain > 0) else "RAW",
        "Max_Net_Gain": f"{max_gain:+.2f}",
        "Recommended_Action": action,
    }


# ==============================================================================
# 4. DAILY VALUATION REFRESH, COLLECTION HISTORY & MARKET ALERTS
# ==============================================================================
def load_market_alert_settings() -> dict:
    ensure_directories()
    default_s = {
        "min_grade_net_gain": 15.0,
        "min_grade_roi_pct": 35.0,
        "price_spike_pct": 25.0,
        "email_enabled": False,
        "delivery_method": "ntfy_topic",
        "ntfy_topic": "tabulas_mroux_cards",
        "webhook_url": "",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_user": "michael.j.roux@gmail.com",
        "smtp_app_password": "",
        "recipient_email": "michael.j.roux@gmail.com",
    }
    if MARKET_SETTINGS_FILE.exists():
        try:
            with open(MARKET_SETTINGS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                default_s.update(loaded)
                if not str(default_s.get("recipient_email", "")).strip():
                    default_s["recipient_email"] = "michael.j.roux@gmail.com"
                if not str(default_s.get("smtp_user", "")).strip():
                    default_s["smtp_user"] = "michael.j.roux@gmail.com"
                if not str(default_s.get("ntfy_topic", "")).strip():
                    default_s["ntfy_topic"] = "tabulas_mroux_cards"
        except Exception:
            pass
    return default_s


def save_market_alert_settings(settings: dict) -> dict:
    ensure_directories()
    curr = load_market_alert_settings()
    curr.update(settings)
    atomic_write_text(resolve_sandbox_write_path(MARKET_SETTINGS_FILE), json.dumps(curr, indent=2), encoding="utf-8")
    return curr


def load_market_alerts() -> list[dict]:
    ensure_directories()
    if not MARKET_ALERTS_FILE.exists():
        return []
    try:
        with open(MARKET_ALERTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def send_market_alert_email(alerts: list[dict], settings: Optional[dict] = None) -> tuple[bool, str]:
    if not alerts:
        return False, "No new alerts to send."
    cfg = settings or load_market_alert_settings()
    method = str(cfg.get("delivery_method", "ntfy_topic")).strip()
    recipient = str(cfg.get("recipient_email", "michael.j.roux@gmail.com")).strip()

    subject_str = f"Tabulas Market Alert: {len(alerts)} Card Recommendation / Price Update(s)"
    lines = [
        f"Tabulas detected {len(alerts)} market / grading recommendation change(s) on {datetime.now().strftime('%Y-%m-%d %H:%M')}:\n"
    ]
    for a in alerts[:40]:
        lines.append(
            f"- [{a.get('alert_type')}] SKU {a.get('sku')} ({a.get('card_desc')}): "
            f"{a.get('old_action')} -> {a.get('new_action')} | Raw: ${a.get('old_price')} -> ${a.get('new_price')}"
        )
    body_text = "\n".join(lines)

    if method == "ntfy_topic":
        topic = re.sub(r"[^a-zA-Z0-9_\-]", "_", str(cfg.get("ntfy_topic", "tabulas_mroux_cards")).strip())
        if not topic:
            topic = "tabulas_mroux_cards"
        headers = {
            "Title": subject_str,
            "Priority": "high",
            "Tags": "chart_with_upwards_trend,card_index",
        }
        try:
            resp = requests.post(
                f"https://ntfy.sh/{topic}",
                data=body_text.encode("utf-8"),
                headers=headers,
                timeout=12,
            )
            if resp.status_code == 200:
                return (
                    True,
                    f"Sent instant alert to https://ntfy.sh/{topic} (Open that link on phone/PC or subscribe in the free ntfy app — zero password required!).",
                )
            return False, f"ntfy.sh returned HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as e:
            return False, f"ntfy.sh request error: {e}"

    if method == "windows_outlook":
        if not recipient:
            return False, "Recipient email is empty."
        ps_script = (
            "$ol = New-Object -ComObject Outlook.Application; "
            "$mail = $ol.CreateItem(0); "
            f"$mail.To = '{recipient.replace(chr(39), '')}'; "
            f"$mail.Subject = '{subject_str.replace(chr(39), '')}'; "
            f"$mail.Body = {json.dumps(body_text)}; "
            "$mail.Send();"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if res.returncode == 0:
                return True, f"Sent alert email to {recipient} via local Windows Outlook!"
            return False, f"Windows Outlook error (ensure classic Outlook is signed in): {res.stderr.strip() or res.stdout.strip()}"
        except Exception as e:
            return False, f"Windows Outlook launch error: {e}"

    if method == "webhook":
        wh_url = str(cfg.get("webhook_url", "")).strip()
        if not wh_url:
            return False, "Webhook URL is empty. Paste a Discord, Slack, or Make/Zapier webhook URL first."
        try:
            payload = {
                "content": f"**{subject_str}**\n```\n{body_text[:1800]}\n```",
                "text": f"*{subject_str}*\n{body_text}",
                "subject": subject_str,
                "recipient": recipient,
                "alerts": alerts[:40],
            }
            resp = requests.post(wh_url, json=payload, timeout=12)
            if 200 <= resp.status_code < 300:
                return True, f"Delivered alert digest ({len(alerts)} alert(s)) to Webhook!"
            return False, f"Webhook returned HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as e:
            return False, f"Webhook error: {e}"

    if not cfg.get("smtp_user") or not recipient or not cfg.get("smtp_app_password"):
        return (
            False,
            "Gmail App Password is not set. Either switch Delivery Method to 'Passwordless Push/Browser (ntfy.sh)' or enable 2-Step Verification on your Google Account first.",
        )

    msg = EmailMessage()
    msg["Subject"] = subject_str
    msg["From"] = cfg["smtp_user"]
    msg["To"] = recipient
    msg.set_content(body_text)

    try:
        with smtplib.SMTP(cfg.get("smtp_host", "smtp.gmail.com"), int(cfg.get("smtp_port", 587)), timeout=15) as server:
            server.starttls()
            server.login(cfg["smtp_user"], cfg.get("smtp_app_password", ""))
            server.send_message(msg)
        return True, f"Sent email digest ({len(alerts)} alert(s)) to {recipient} via Gmail SMTP."
    except Exception as e:
        return False, f"SMTP error: {e}"


def _is_inventory_row_unvalued(row_dict: dict) -> bool:
    """Returns True if an active inventory row lacks a valid valuation or is marked Uncomped."""
    src_low = str(row_dict.get("Valuation_Source") or "").strip().lower()
    if src_low in ("", "uncomped"):
        return True
    raw_p = _safe_float(row_dict.get("Raw_Price"), 0.0)
    if is_card_graded(row_dict):
        graded_p = max(
            _safe_float(row_dict.get("PSA_10_Price"), 0.0),
            _safe_float(row_dict.get("PSA_9_Price"), 0.0),
            _safe_float(row_dict.get("BGS_9_5_Price"), 0.0),
            _safe_float(row_dict.get("Est_Graded_PSA"), 0.0),
            _safe_float(row_dict.get("Est_Graded_BGS"), 0.0),
            raw_p,
        )
        return graded_p <= 0.0
    return raw_p <= 0.0


def _parse_comp_last_updated(raw_ts: str) -> Optional[datetime]:
    s = str(raw_ts or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            continue
    return None


def refresh_inventory_market_valuations(
    inv_df: pd.DataFrame,
    fetch_live_web_comps: bool = True,
    refresh_grading_tiers: bool = True,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    unvalued_only: bool = False,
    force_refresh: bool = False,
    set_filter: str = "",
    stale_days: Optional[int] = None,
) -> tuple[pd.DataFrame, list[dict], dict]:
    ensure_directories()
    if inv_df is None or inv_df.empty:
        return inv_df, [], {}

    settings = load_market_alert_settings()
    tiers_data = (
        refresh_dugout_vault_grading_tiers()
        if refresh_grading_tiers
        else load_grading_tiers_cache()
    )
    comps_df = load_market_comps_cache()
    comps_by_key = {str(r["Comp_Key"]): r.to_dict() for _, r in comps_df.iterrows() if r.get("Comp_Key")}

    out = inv_df.copy()
    if "Hold_Tag" not in out.columns:
        out["Hold_Tag"] = "For Sale"
    if "Valuation_Source" not in out.columns:
        out["Valuation_Source"] = ""
    if "Rec_Sale_Price" not in out.columns:
        out["Rec_Sale_Price"] = out.get("Raw_Price", "")

    set_filter_norm = norm(set_filter) if str(set_filter or "").strip() else ""

    unique_cards: dict[str, dict] = {}
    for _, row in out.iterrows():
        if str(row.get("Status", "")).strip().lower() == "sold":
            continue
        r_dict = row.to_dict()
        if set_filter_norm and norm(r_dict.get("Set", "")) != set_filter_norm:
            continue
        if unvalued_only and not _is_inventory_row_unvalued(r_dict):
            continue
        c_key = build_comp_key(
            r_dict.get("Set", ""),
            r_dict.get("Subset", "Base"),
            r_dict.get("Card Number", ""),
            r_dict.get("Player", ""),
            print_run=r_dict.get("Print Run", ""),
        )
        if c_key not in unique_cards:
            unique_cards[c_key] = r_dict

    targeted_keys = set(unique_cards.keys())
    now_dt = datetime.now()
    today_prefix = now_dt.strftime("%Y-%m-%d")
    total_unique = max(1, len(unique_cards))

    for idx_u, (c_key, sample_row) in enumerate(unique_cards.items(), 1):
        existing_comp = _lookup_comp_row(
            comps_by_key,
            sample_row.get("Set", ""),
            sample_row.get("Subset", "Base"),
            sample_row.get("Card Number", ""),
            sample_row.get("Player", ""),
            print_run=sample_row.get("Print Run", ""),
        )
        already_fresh_today = bool(
            existing_comp and str(existing_comp.get("Last_Updated", "")).startswith(today_prefix)
        )
        if force_refresh:
            should_fetch = bool(fetch_live_web_comps)
        elif stale_days is not None:
            upd_dt = _parse_comp_last_updated(str((existing_comp or {}).get("Last_Updated", "")))
            is_stale = upd_dt is None or (now_dt - upd_dt).days > int(stale_days)
            should_fetch = bool(fetch_live_web_comps) and is_stale
        else:
            should_fetch = bool(fetch_live_web_comps) and not already_fresh_today

        if should_fetch:
            comp_rec = fetch_card_market_comps(
                set_name=sample_row.get("Set", ""),
                subset_name=sample_row.get("Subset", "Base"),
                card_number=sample_row.get("Card Number", ""),
                player_name=sample_row.get("Player", ""),
                print_run=sample_row.get("Print Run", ""),
                fallback_raw_price=0.0,
            )
            comps_by_key[c_key] = comp_rec
            # Persist provenance if returned (also covers mocked fetchers in tests)
            if isinstance(comp_rec, dict) and (comp_rec.get("source_quotes") or comp_rec.get("comps_used")):
                card_key = (
                    f"{norm(sample_row.get('Set', ''))}|"
                    f"{canonical_subset_key(sample_row.get('Subset', 'Base') or 'Base', sample_row.get('Set', ''))}|"
                    f"{norm(str(sample_row.get('Card Number', '')).lstrip('#'))}|"
                    f"{norm(sample_row.get('Player', ''))}|"
                )
                try:
                    upsert_card_provenance(
                        c_key,
                        comp_rec.get("source_quotes") or {},
                        comp_rec.get("comps_used") or [],
                        card_key=card_key,
                        matched_title=str(comp_rec.get("matched_title") or ""),
                        direct_url=str(comp_rec.get("direct_url") or comp_rec.get("Card_URL") or ""),
                        match_kind=str(comp_rec.get("match_kind") or ""),
                    )
                except Exception:
                    pass

        if progress_callback:
            progress_callback(
                idx_u,
                total_unique,
                f"Valued [{idx_u}/{total_unique}] {sample_row.get('Set','')} #{sample_row.get('Card Number','')} {sample_row.get('Player','')}",
            )

    if fetch_live_web_comps and comps_by_key:
        save_market_comps_cache(pd.DataFrame(list(comps_by_key.values())))

    new_alerts = []
    existing_alerts = load_market_alerts()
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    pricing_cfg = _load_pricing_strategy_settings()

    for row_idx, row in out.iterrows():
        if str(row.get("Status", "")).strip().lower() == "sold":
            continue
        r_dict = row.to_dict()
        if set_filter_norm and norm(r_dict.get("Set", "")) != set_filter_norm:
            continue
        row_ck = build_comp_key(
            r_dict.get("Set", ""),
            r_dict.get("Subset", "Base"),
            r_dict.get("Card Number", ""),
            r_dict.get("Player", ""),
            print_run=r_dict.get("Print Run", ""),
        )
        if unvalued_only and row_ck not in targeted_keys:
            continue
        comp_rec = _lookup_comp_row(
            comps_by_key,
            r_dict.get("Set", ""),
            r_dict.get("Subset", "Base"),
            r_dict.get("Card Number", ""),
            r_dict.get("Player", ""),
            print_run=r_dict.get("Print Run", ""),
        )

        old_action = str(r_dict.get("Recommended_Action", "")).strip()
        old_raw = _safe_float(r_dict.get("Raw_Price"), 0.0)

        roi_res = compute_tier_aware_roi_and_recommendation(
            r_dict,
            comp_row=comp_rec,
            tiers_data=tiers_data,
            min_grade_net_gain=float(settings.get("min_grade_net_gain", 15.0)),
            min_grade_roi_pct=float(settings.get("min_grade_roi_pct", 35.0)),
            pricing_cfg=pricing_cfg,
        )
        for k, v in roi_res.items():
            out.at[row_idx, k] = v

        new_action = roi_res["Recommended_Action"]
        new_raw = _safe_float(roi_res["Raw_Price"], 0.0)

        old_cat = old_action.split(" ")[0] if old_action else ""
        new_cat = new_action.split(" ")[0] if new_action else ""
        pct_move = ((new_raw - old_raw) / max(0.50, old_raw)) * 100.0 if old_raw > 0 else 0.0

        if (old_cat and new_cat and old_cat != new_cat) or abs(pct_move) >= float(settings.get("price_spike_pct", 25.0)):
            alert_type = "RECOMMENDATION_FLIP" if old_cat != new_cat else ("PRICE_SURGE" if pct_move > 0 else "PRICE_DROP")
            new_alerts.append({
                "timestamp": now_ts,
                "alert_type": alert_type,
                "sku": str(r_dict.get("SKU", "")),
                "card_desc": f"{r_dict.get('Set','')} #{r_dict.get('Card Number','')} {r_dict.get('Player','')} [{r_dict.get('Subset','Base')}]",
                "old_action": old_action or "N/A",
                "new_action": new_action,
                "old_price": f"{old_raw:.2f}",
                "new_price": f"{new_raw:.2f}",
                "pct_change": f"{pct_move:+.1f}%",
            })

    if new_alerts or existing_alerts:
        active_skus = {
            str(r_s).strip().upper()
            for r_s in out.loc[out["Status"].astype(str).str.strip().str.lower() != "sold", "SKU"].tolist()
            if str(r_s).strip()
        } if ("Status" in out.columns and "SKU" in out.columns) else set()
        new_skus = {str(a.get("sku") or "").strip().upper() for a in new_alerts if str(a.get("sku") or "").strip()}
        pruned_existing = [
            a for a in existing_alerts
            if isinstance(a, dict)
            and (
                not active_skus
                or str(a.get("sku") or "").strip().upper() in active_skus
            )
            and str(a.get("sku") or "").strip().upper() not in new_skus
        ]
        combined_alerts = new_alerts + pruned_existing
        if new_alerts or len(pruned_existing) != len(existing_alerts):
            try:
                atomic_write_text(resolve_sandbox_write_path(MARKET_ALERTS_FILE), json.dumps(combined_alerts, indent=2), encoding="utf-8")
            except Exception:
                pass
        if new_alerts and settings.get("email_enabled"):
            send_market_alert_email(new_alerts, settings=settings)

    summary = record_collection_value_snapshot(out, persist_to_disk=True)
    return out, new_alerts, summary


def record_collection_value_snapshot(inv_df: pd.DataFrame, persist_to_disk: bool = True) -> dict:
    ensure_directories()
    if inv_df is None or inv_df.empty:
        return {
            "Date": datetime.now().strftime("%Y-%m-%d"),
            "Total_Cards": 0,
            "Unique_Cards": 0,
            "Total_Raw_Value": 0.0,
            "Total_Rec_Sale_Value": 0.0,
            "Total_Optimal_EV": 0.0,
            "Grade_Candidates_Count": 0,
            "Verified_Comped_Cards": 0,
            "Uncomped_Cards": 0,
        }

    in_stock = inv_df[inv_df["Status"] != "Sold"].copy()
    raw_vals = pd.to_numeric(in_stock.get("Raw_Price", 0.0), errors="coerce").fillna(0.0)
    rec_vals = pd.to_numeric(in_stock.get("Rec_Sale_Price", raw_vals), errors="coerce").fillna(raw_vals)
    ev_psa = pd.to_numeric(in_stock.get("EV_PSA", 0.0), errors="coerce").fillna(0.0)
    ev_bgs = pd.to_numeric(in_stock.get("EV_BGS", 0.0), errors="coerce").fillna(0.0)

    optimal_vals = np.maximum(raw_vals, np.maximum(ev_psa, ev_bgs))
    grade_candidates = int(in_stock["Recommended_Action"].astype(str).str.startswith("GRADE").sum())
    comped_cnt = int((raw_vals > 0.0).sum())
    uncomped_cnt = int(len(in_stock) - comped_cnt)

    snap = {
        "Date": datetime.now().strftime("%Y-%m-%d"),
        "Total_Cards": int(len(in_stock)),
        "Unique_Cards": int(len(in_stock.drop_duplicates(subset=["Set", "Subset", "Card Number", "Player"]))),
        "Total_Raw_Value": round(float(raw_vals.sum()), 2),
        "Total_Rec_Sale_Value": round(float(rec_vals.sum()), 2),
        "Total_Optimal_EV": round(float(optimal_vals.sum()), 2),
        "Grade_Candidates_Count": grade_candidates,
        "Verified_Comped_Cards": comped_cnt,
        "Uncomped_Cards": uncomped_cnt,
    }

    if persist_to_disk or not COLLECTION_HISTORY_FILE.exists():
        hist_df = pd.DataFrame([snap])
        if COLLECTION_HISTORY_FILE.exists():
            try:
                old_h = pd.read_csv(COLLECTION_HISTORY_FILE, dtype=str, keep_default_na=False)
                if "Date" in old_h.columns:
                    old_h = old_h[old_h["Date"] != snap["Date"]].dropna(how="all")
                if not old_h.empty:
                    hist_df = pd.concat([old_h, hist_df.astype(str)], ignore_index=True)
            except Exception:
                pass
        try:
            atomic_write_text(resolve_sandbox_write_path(COLLECTION_HISTORY_FILE), hist_df.to_csv(index=False), encoding="utf-8-sig")
        except Exception:
            pass
    return snap


# ==============================================================================
# 5. 5-MODE SET COMPLETION & PROGRESS ENGINE (WITH PRINT-RUN FILTER)
# ==============================================================================
def _classify_checklist_rows_for_set(set_chk_df: pd.DataFrame) -> pd.DataFrame:
    df = set_chk_df.copy()
    df["clean_cnum"] = df["Card Number"].astype(str).str.strip().str.lstrip("#")
    df["clean_sub"] = df["Subset"].astype(str).str.strip().replace("", "Base")
    df["pr_num"] = pd.to_numeric(df["Print Run"].map(format_print_run), errors="coerce")

    base_cnums = set(
        df[df["clean_sub"].str.upper().isin(("BASE", "BASE SET"))]["clean_cnum"].unique()
    )
    insert_root_subs_by_cnum = {}
    non_base_df = df[~df["clean_cnum"].isin(base_cnums)]
    for cn, grp in non_base_df.groupby("clean_cnum"):
        subs = sorted(grp["clean_sub"].unique(), key=lambda s: (len(s), s))
        if subs:
            insert_root_subs_by_cnum[cn] = subs[0]

    df["is_base_root"] = df["clean_sub"].str.upper().isin(("BASE", "BASE SET"))
    df["is_base_family"] = df["clean_cnum"].isin(base_cnums)
    df["is_insert_root"] = [
        (cn not in base_cnums and sub == insert_root_subs_by_cnum.get(cn))
        for cn, sub in zip(df["clean_cnum"], df["clean_sub"])
    ]
    return df


def compute_set_completion_metrics(
    master_chk_df: pd.DataFrame,
    inv_df: pd.DataFrame,
    set_name: str,
    completion_mode: str = SET_COMPLETION_MODES[0],
    exclude_limited_print_runs: bool = False,
    min_print_run_threshold: int = 0,
    include_pc_cards: bool = True,
) -> dict:
    if master_chk_df is None or master_chk_df.empty or not set_name:
        return {
            "set_name": set_name,
            "mode": completion_mode,
            "owned_count": 0,
            "total_count": 0,
            "completion_pct": 0.0,
            "missing_df": pd.DataFrame(),
            "owned_df": pd.DataFrame(),
        }

    set_slice = master_chk_df[master_chk_df["Set"] == set_name].copy()
    if set_slice.empty:
        return {
            "set_name": set_name,
            "mode": completion_mode,
            "owned_count": 0,
            "total_count": 0,
            "completion_pct": 0.0,
            "missing_df": pd.DataFrame(),
            "owned_df": pd.DataFrame(),
        }

    tagged_chk = _classify_checklist_rows_for_set(set_slice)

    if exclude_limited_print_runs:
        if min_print_run_threshold > 0:
            tagged_chk = tagged_chk[
                tagged_chk["pr_num"].isna() | (tagged_chk["pr_num"] >= int(min_print_run_threshold))
            ]
        else:
            tagged_chk = tagged_chk[tagged_chk["pr_num"].isna()]

    inv_slice = inv_df[(inv_df["Set"] == set_name) & (inv_df["Status"] != "Sold")].copy() if not inv_df.empty else pd.DataFrame()
    if not inv_slice.empty and not include_pc_cards and "Hold_Tag" in inv_slice.columns:
        inv_slice = inv_slice[~inv_slice["Hold_Tag"].astype(str).str.contains("Personal Collection", case=False, na=False)]

    owned_cnums_all = set()
    owned_exact_pairs = set()
    if not inv_slice.empty:
        for cn_v, sub_v in zip(inv_slice["Card Number"], inv_slice["Subset"]):
            cn_clean = str(cn_v).strip().lstrip("#")
            owned_cnums_all.add(norm(cn_clean))
            owned_exact_pairs.add((norm(cn_clean), canonical_subset_key(str(sub_v), set_name)))

    mode_code = str(completion_mode)[0]
    if mode_code == "1":
        target_df = tagged_chk[tagged_chk["is_base_root"]].drop_duplicates(subset=["clean_cnum"]).copy()
        is_owned = [
            (norm(cn), canonical_subset_key("Base", set_name)) in owned_exact_pairs
            for cn in target_df["clean_cnum"]
        ]
    elif mode_code == "2":
        target_df = tagged_chk[tagged_chk["is_insert_root"]].drop_duplicates(subset=["clean_cnum", "clean_sub"]).copy()
        is_owned = [
            (norm(cn), canonical_subset_key(sub, set_name)) in owned_exact_pairs
            for cn, sub in zip(target_df["clean_cnum"], target_df["clean_sub"])
        ]
    elif mode_code == "3":
        base_family_df = tagged_chk[tagged_chk["is_base_family"]]
        owned_base_family_cnums = {
            norm(cn)
            for cn, sub in zip(base_family_df["clean_cnum"], base_family_df["clean_sub"])
            if (norm(cn), canonical_subset_key(sub, set_name)) in owned_exact_pairs
        }
        target_df = tagged_chk[tagged_chk["is_base_root"]].drop_duplicates(subset=["clean_cnum"]).copy()
        is_owned = [norm(cn) in owned_base_family_cnums for cn in target_df["clean_cnum"]]
    elif mode_code == "4":
        target_df = (
            tagged_chk[tagged_chk["is_base_root"] | tagged_chk["is_insert_root"]]
            .drop_duplicates(subset=["clean_cnum"])
            .copy()
        )
        is_owned = [norm(cn) in owned_cnums_all for cn in target_df["clean_cnum"]]
    else:
        target_df = tagged_chk.drop_duplicates(subset=["clean_cnum", "clean_sub", "Player"]).copy()
        is_owned = [
            (norm(cn), canonical_subset_key(sub, set_name)) in owned_exact_pairs
            for cn, sub in zip(target_df["clean_cnum"], target_df["clean_sub"])
        ]

    target_df["Owned"] = is_owned
    cols_keep = ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "Owned"]
    target_df = target_df[[c for c in cols_keep if c in target_df.columns]]

    owned_df = target_df[target_df["Owned"] == True].reset_index(drop=True)
    missing_df = target_df[target_df["Owned"] != True].reset_index(drop=True)

    tot = len(target_df)
    own = len(owned_df)
    pct = round((own / float(tot)) * 100.0, 2) if tot > 0 else 0.0

    return {
        "set_name": set_name,
        "mode": completion_mode,
        "owned_count": own,
        "total_count": tot,
        "missing_count": len(missing_df),
        "completion_pct": pct,
        "missing_df": missing_df,
        "owned_df": owned_df,
    }


def _filter_set_rows_df(df: pd.DataFrame, set_name: str) -> pd.DataFrame:
    if df is None or df.empty or not set_name or "Set" not in df.columns:
        return pd.DataFrame(columns=df.columns if df is not None else [])
    exact = df[df["Set"] == set_name]
    if not exact.empty:
        return exact
    target_low = str(set_name).strip().lower()
    ci = df[df["Set"].astype(str).str.strip().str.lower() == target_low]
    if not ci.empty:
        return ci
    from Core.config import canonical_set_key
    target_ck = canonical_set_key(set_name)
    return df[df["Set"].astype(str).map(canonical_set_key) == target_ck]


def compute_all_set_completion_modes(
    master_chk_df: pd.DataFrame,
    inv_df: pd.DataFrame,
    set_name: str,
    *,
    exclude_limited_print_runs: bool = False,
    min_print_run_threshold: int = 0,
    include_pc_cards: bool = True,
    active_mode_idx: int = 0,
) -> dict[str, Any]:
    """
    Single-pass 5-mode set completion engine:
      - Slices & classifies `set_slice` ONCE (instead of 5x).
      - Filters `inv_df` and builds owned sets ONCE.
      - Memoizes `canonical_subset_key(sub, set_name)` over the set's unique subsets.
      - Materializes `owned_df` / `missing_df` ONLY for `active_mode_idx`.
    """
    empty_modes = [
        {
            "modeIdx": idx_m,
            "label": m_lbl,
            "owned_count": 0,
            "total_count": 0,
            "missing_count": 0,
            "completion_pct": 0.0,
        }
        for idx_m, m_lbl in enumerate(SET_COMPLETION_MODES)
    ]
    if master_chk_df is None or master_chk_df.empty or not set_name:
        return {"modes": empty_modes, "owned_df": pd.DataFrame(), "missing_df": pd.DataFrame()}

    set_slice = _filter_set_rows_df(master_chk_df, set_name).copy()
    if set_slice.empty:
        return {"modes": empty_modes, "owned_df": pd.DataFrame(), "missing_df": pd.DataFrame()}

    tagged_chk = _classify_checklist_rows_for_set(set_slice)
    if exclude_limited_print_runs:
        if min_print_run_threshold > 0:
            tagged_chk = tagged_chk[
                tagged_chk["pr_num"].isna() | (tagged_chk["pr_num"] >= int(min_print_run_threshold))
            ]
        else:
            tagged_chk = tagged_chk[tagged_chk["pr_num"].isna()]

    canon_sub_memo: dict[str, str] = {}

    def _canon_sub(sub_v: str) -> str:
        s_key = str(sub_v)
        hit = canon_sub_memo.get(s_key)
        if hit is None:
            hit = canonical_subset_key(s_key, set_name)
            canon_sub_memo[s_key] = hit
        return hit

    inv_slice = _filter_set_rows_df(inv_df, set_name) if (inv_df is not None and not inv_df.empty) else pd.DataFrame()
    if not inv_slice.empty and "Status" in inv_slice.columns:
        inv_slice = inv_slice[inv_slice["Status"] != "Sold"]
    if not inv_slice.empty and not include_pc_cards and "Hold_Tag" in inv_slice.columns:
        inv_slice = inv_slice[~inv_slice["Hold_Tag"].astype(str).str.contains("Personal Collection", case=False, na=False)]

    owned_cnums_all: set[str] = set()
    owned_exact_pairs: set[tuple[str, str]] = set()
    if not inv_slice.empty:
        for cn_v, sub_v in zip(inv_slice["Card Number"], inv_slice["Subset"]):
            cn_norm = norm(str(cn_v).strip().lstrip("#"))
            owned_cnums_all.add(cn_norm)
            owned_exact_pairs.add((cn_norm, _canon_sub(str(sub_v))))

    base_key = _canon_sub("Base")
    # Precompute base-family owned card numbers once (used by mode 3 / idx 2)
    base_family_df = tagged_chk[tagged_chk["is_base_family"]]
    owned_base_family_cnums = {
        norm(cn)
        for cn, sub in zip(base_family_df["clean_cnum"], base_family_df["clean_sub"])
        if (norm(cn), _canon_sub(sub)) in owned_exact_pairs
    }

    cols_keep = [c for c in ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes"] if c in tagged_chk.columns]
    eff_active = max(0, min(len(SET_COMPLETION_MODES) - 1, int(active_mode_idx)))
    modes_summary: list[dict[str, Any]] = []
    active_owned_df = pd.DataFrame()
    active_missing_df = pd.DataFrame()

    for idx_m, m_lbl in enumerate(SET_COMPLETION_MODES):
        mode_code = str(m_lbl)[0]
        if mode_code == "1":
            target_df = tagged_chk[tagged_chk["is_base_root"]].drop_duplicates(subset=["clean_cnum"])
            is_owned = [(norm(cn), base_key) in owned_exact_pairs for cn in target_df["clean_cnum"]]
        elif mode_code == "2":
            target_df = tagged_chk[tagged_chk["is_insert_root"]].drop_duplicates(subset=["clean_cnum", "clean_sub"])
            is_owned = [(norm(cn), _canon_sub(sub)) in owned_exact_pairs for cn, sub in zip(target_df["clean_cnum"], target_df["clean_sub"])]
        elif mode_code == "3":
            target_df = tagged_chk[tagged_chk["is_base_root"]].drop_duplicates(subset=["clean_cnum"])
            is_owned = [norm(cn) in owned_base_family_cnums for cn in target_df["clean_cnum"]]
        elif mode_code == "4":
            target_df = tagged_chk[tagged_chk["is_base_root"] | tagged_chk["is_insert_root"]].drop_duplicates(subset=["clean_cnum"])
            is_owned = [norm(cn) in owned_cnums_all for cn in target_df["clean_cnum"]]
        else:
            target_df = tagged_chk.drop_duplicates(subset=["clean_cnum", "clean_sub", "Player"])
            is_owned = [(norm(cn), _canon_sub(sub)) in owned_exact_pairs for cn, sub in zip(target_df["clean_cnum"], target_df["clean_sub"])]

        tot = len(target_df)
        own = sum(1 for v in is_owned if v)
        pct = round((own / float(tot)) * 100.0, 2) if tot > 0 else 0.0
        modes_summary.append({
            "modeIdx": idx_m,
            "label": m_lbl,
            "owned_count": own,
            "total_count": tot,
            "missing_count": tot - own,
            "completion_pct": pct,
        })
        if idx_m == eff_active:
            act_df = target_df[cols_keep].copy()
            act_df["Owned"] = is_owned
            active_owned_df = act_df[act_df["Owned"] == True].reset_index(drop=True)
            active_missing_df = act_df[act_df["Owned"] != True].reset_index(drop=True)

    return {
        "modes": modes_summary,
        "owned_df": active_owned_df,
        "missing_df": active_missing_df,
    }


# ==============================================================================
# 6. CARDS-TO-BUY PLANNER (SET, INSERT & PLAYER/CARD RAINBOW BUILDER)
# ==============================================================================
def generate_cards_to_buy_list(
    master_chk_df: pd.DataFrame,
    inv_df: pd.DataFrame,
    set_name: str,
    target_type: str = "Set Completion",
    completion_mode: str = SET_COMPLETION_MODES[0],
    subset_filter: str = "",
    rainbow_card_number: str = "",
    exclude_limited_print_runs: bool = False,
    min_print_run_threshold: int = 0,
    max_budget_per_card: float = 0.0,
    max_rows: Optional[int] = None,
) -> tuple[pd.DataFrame, dict]:
    _, comps_by_key = load_market_comps_by_key_cached()
    chk_set_df = _filter_set_rows_df(master_chk_df, set_name)
    inv_set_df = _filter_set_rows_df(inv_df, set_name) if (inv_df is not None and not inv_df.empty) else pd.DataFrame()
    if not inv_set_df.empty and "Status" in inv_set_df.columns:
        inv_set_df = inv_set_df[inv_set_df["Status"] != "Sold"]

    canon_memo: dict[str, str] = {}

    def _canon_sub(sub_v: str) -> str:
        k = str(sub_v)
        hit = canon_memo.get(k)
        if hit is None:
            hit = canonical_subset_key(k, set_name)
            canon_memo[k] = hit
        return hit

    if target_type == "Card / Player Rainbow" and rainbow_card_number:
        cn_clean = str(rainbow_card_number).strip().lstrip("#")
        set_slice = chk_set_df[chk_set_df["Card Number"].map(norm) == norm(cn_clean)].copy()
        if exclude_limited_print_runs and not set_slice.empty:
            pr_nums = pd.to_numeric(set_slice["Print Run"].map(format_print_run), errors="coerce")
            if min_print_run_threshold > 0:
                set_slice = set_slice[pr_nums.isna() | (pr_nums >= int(min_print_run_threshold))]
            else:
                set_slice = set_slice[pr_nums.isna()]

        owned_subs = {
            _canon_sub(str(s))
            for cn, s in zip(inv_set_df.get("Card Number", []), inv_set_df.get("Subset", []))
            if norm(str(cn).lstrip("#")) == norm(cn_clean)
        }
        set_slice["Owned"] = [_canon_sub(str(s)) in owned_subs for s in set_slice["Subset"]]
        missing_df = set_slice[set_slice["Owned"] != True].copy()
        owned_count = int((set_slice["Owned"] == True).sum())
        total_count = len(set_slice)
    elif target_type == "Specific Subset / Insert" and subset_filter:
        sf_low = subset_filter.strip().lower()
        set_slice = chk_set_df[chk_set_df["Subset"].astype(str).str.lower() == sf_low].copy()
        target_canon = _canon_sub(subset_filter)
        owned_cnums = {
            norm(str(cn).lstrip("#"))
            for cn, s in zip(inv_set_df.get("Card Number", []), inv_set_df.get("Subset", []))
            if _canon_sub(str(s)) == target_canon
        }
        set_slice["Owned"] = [norm(str(cn).lstrip("#")) in owned_cnums for cn in set_slice["Card Number"]]
        missing_df = set_slice[set_slice["Owned"] != True].copy()
        owned_count = int((set_slice["Owned"] == True).sum())
        total_count = len(set_slice)
    else:
        try:
            m_idx = SET_COMPLETION_MODES.index(completion_mode)
        except ValueError:
            m_idx = 0
        comp_all = compute_all_set_completion_modes(
            chk_set_df,
            inv_set_df,
            set_name=set_name,
            exclude_limited_print_runs=exclude_limited_print_runs,
            min_print_run_threshold=min_print_run_threshold,
            active_mode_idx=m_idx,
        )
        missing_df = comp_all["missing_df"].copy()
        m_info = comp_all["modes"][m_idx]
        owned_count = int(m_info["owned_count"])
        total_count = int(m_info["total_count"])

    if missing_df.empty:
        return pd.DataFrame(), {
            "owned_count": owned_count,
            "total_count": total_count,
            "missing_count": 0,
            "estimated_total_cost": 0.0,
        }

    est_prices: list[float] = []
    sets_col = missing_df["Set"].tolist()
    subs_col = missing_df["Subset"].tolist()
    cnums_col = missing_df["Card Number"].tolist()
    plrs_col = missing_df["Player"].tolist()
    prs_col = missing_df["Print Run"].tolist() if "Print Run" in missing_df.columns else [""] * len(missing_df)

    for s_v, sub_v, cn_v, pl_v, pr_v in zip(sets_col, subs_col, cnums_col, plrs_col, prs_col):
        cached_c = (
            _lookup_comp_row(comps_by_key, s_v, sub_v, cn_v, pl_v, print_run=pr_v)
            if comps_by_key
            else None
        )
        _, is_ver = _resolve_comp_valuation_source(cached_c)
        if is_ver and cached_c and _safe_float(cached_c.get("Ungraded"), 0.0) > 0:
            p_val = _safe_float(cached_c["Ungraded"], 1.50)
        else:
            pr_s = format_print_run(pr_v)
            sub_u = str(sub_v or "Base").upper()
            if pr_s == "1":
                p_val = 150.00
            elif pr_s.isdigit() and int(pr_s) <= 10:
                p_val = 45.00
            elif pr_s.isdigit() and int(pr_s) <= 50:
                p_val = 18.00
            elif pr_s.isdigit() and int(pr_s) <= 199:
                p_val = 7.50
            elif sub_u in ("BASE", "BASE SET"):
                p_val = 1.25
            else:
                p_val = 3.00
        est_prices.append(round(p_val, 2))

    missing_df["Est_Cost_USD"] = est_prices

    if max_budget_per_card > 0:
        missing_df = missing_df[missing_df["Est_Cost_USD"] <= float(max_budget_per_card)].copy()

    missing_df = missing_df.sort_values(by=["Est_Cost_USD", "Card Number"], ascending=[True, True]).reset_index(drop=True)
    missing_count_total = len(missing_df)
    total_cost = round(float(missing_df["Est_Cost_USD"].sum()), 2)

    if max_rows is not None and int(max_rows) > 0 and len(missing_df) > int(max_rows):
        missing_df = missing_df.head(int(max_rows)).copy()

    missing_df["eBay_Buy_Link"] = [
        f"https://www.ebay.com/sch/i.html?_nkw={quote(f'{s_v} #{cn_v} {pl_v} {sub_v if sub_v != chr(66)+chr(97)+chr(115)+chr(101) else chr(39)*0}'.strip())}&_sop=15"
        for s_v, sub_v, cn_v, pl_v in zip(
            missing_df["Set"].tolist(),
            missing_df["Subset"].tolist(),
            missing_df["Card Number"].tolist(),
            missing_df["Player"].tolist(),
        )
    ]

    return missing_df, {
        "owned_count": owned_count,
        "total_count": total_count,
        "missing_count": missing_count_total,
        "estimated_total_cost": total_cost,
    }


# ==============================================================================
# 7. OFFICIAL eBAY OAUTH2 & BROWSE API CLIENT (v0.29.0-beta.9 C7)
# ==============================================================================
EBAY_OAUTH_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_BROWSE_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_SANDBOX_OAUTH_TOKEN_URL = "https://api.sandbox.ebay.com/identity/v1/oauth2/token"
EBAY_SANDBOX_BROWSE_SEARCH_URL = "https://api.sandbox.ebay.com/buy/browse/v1/item_summary/search"
EBAY_SBX_PROD_MISMATCH_MSG = (
    "Sandbox (-SBX-) keyset detected — create a Production (-PRD-) keyset on developer.ebay.com for live Prod pricing"
)
EBAY_TRADING_CARDS_CATEGORY_ID = "212"
EBAY_ENDUSER_CTX_US = "contextualLocation=country=US"

_EBAY_OAUTH_LOCK = threading.RLock()
_EBAY_OAUTH_CACHE: dict[str, Any] = {
    "token": "",
    "expires_at": 0.0,
    "refresh_at": 0.0,
    "expires_in": None,
    "fetched_at": None,
    "last_error": None,
    "oauth_url": "",
}
_EBAY_USER_OAUTH_CACHE: dict[str, Any] = {
    "token": "",
    "expires_at": 0.0,
    "expires_in": None,
    "fetched_at": None,
    "last_error": None,
    "oauth_url": "",
}


def _is_ebay_sandbox_client_id(cid: Any) -> bool:
    """Returns True if an eBay client_id contains the `-SBX-` sandbox marker (never logs or leaks the secret)."""
    if not cid:
        return False
    raw = cid.reveal() if hasattr(cid, "reveal") else str(cid or "")
    return "-SBX-" in str(raw or "").upper()


def _resolve_ebay_endpoints(cid: Any = None) -> tuple[str, str, bool, bool]:
    """
    Resolves `(oauth_url, browse_url, is_sbx_key, sbx_prod_mismatch)` for the active APP_MODE.
    - When `-SBX-` is present and `APP_MODE=sandbox`: routes to `api.sandbox.ebay.com`.
    - When `-SBX-` is present and targeting Prod eBay (`api.ebay.com`): flags `sbx_prod_mismatch=True`.
    """
    is_sbx_key = _is_ebay_sandbox_client_id(cid)
    in_sandbox_mode = False
    try:
        import Core.config as _cfg_live

        in_sandbox_mode = bool(_cfg_live.is_sandbox_mode())
    except Exception:
        in_sandbox_mode = str(os.environ.get("APP_MODE") or "").strip().lower() == "sandbox"

    if is_sbx_key and in_sandbox_mode:
        return EBAY_SANDBOX_OAUTH_TOKEN_URL, EBAY_SANDBOX_BROWSE_SEARCH_URL, True, False
    if is_sbx_key and not in_sandbox_mode:
        return EBAY_OAUTH_TOKEN_URL, EBAY_BROWSE_SEARCH_URL, True, True
    return EBAY_OAUTH_TOKEN_URL, EBAY_BROWSE_SEARCH_URL, False, False


def detect_ebay_keyset_mismatch() -> tuple[bool, Optional[str]]:
    """
    Returns `(True, EBAY_SBX_PROD_MISMATCH_MSG)` when a `-SBX-` client_id is configured
    while targeting Production eBay (`api.ebay.com`), else `(False, None)`.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    _, _, _, mismatch = _resolve_ebay_endpoints(cid)
    if mismatch:
        return True, EBAY_SBX_PROD_MISMATCH_MSG
    return False, None


def reset_ebay_app_token_cache() -> None:
    """Clears the in-memory eBay OAuth App + User token caches (used by tests)."""
    with _EBAY_OAUTH_LOCK:
        _EBAY_OAUTH_CACHE.update(
            {
                "token": "",
                "expires_at": 0.0,
                "refresh_at": 0.0,
                "expires_in": None,
                "fetched_at": None,
                "last_error": None,
                "oauth_url": "",
            }
        )
        _EBAY_USER_OAUTH_CACHE.update(
            {
                "token": "",
                "expires_at": 0.0,
                "expires_in": None,
                "fetched_at": None,
                "last_error": None,
                "oauth_url": "",
            }
        )


def _has_ebay_user_token_in_vault() -> bool:
    for key_name in ("EBAY_USER_TOKEN", "EBAY_USER_REFRESH_TOKEN"):
        try:
            if _vault.has_secret(key_name):
                return True
        except Exception:
            continue
    return False


def _has_ebay_user_refresh_token_in_vault() -> bool:
    try:
        return bool(_vault.has_secret("EBAY_USER_REFRESH_TOKEN"))
    except Exception:
        return False


def get_ebay_app_token_status() -> dict[str, Any]:
    """
    Returns cached eBay Application OAuth token status and optional User token presence.
    NEVER performs any network calls or exposes raw credentials/tokens.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    csec = _vault.get_secret("EBAY_CLIENT_SECRET")
    configured = bool(cid and csec)
    user_refresh_present = _has_ebay_user_refresh_token_in_vault()
    user_token_present = _has_ebay_user_token_in_vault()
    oauth_url, _, _, sbx_prod_mismatch = _resolve_ebay_endpoints(cid)

    if configured and sbx_prod_mismatch:
        return {
            "configured": True,
            "token_cached": False,
            "expires_in_s": None,
            "user_token_present": user_token_present,
            "user_token_linked": user_token_present,
            "user_refresh_token_present": user_refresh_present,
            "user_token_expires_in_s": None,
            "error": EBAY_SBX_PROD_MISMATCH_MSG,
        }

    with _EBAY_OAUTH_LOCK:
        now_ts = time.time()
        tok = str(_EBAY_OAUTH_CACHE.get("token") or "")
        exp_at = float(_EBAY_OAUTH_CACHE.get("expires_at") or 0.0)
        cached_url = str(_EBAY_OAUTH_CACHE.get("oauth_url") or "")
        if tok and exp_at > now_ts and (not cached_url or cached_url == oauth_url):
            token_cached = True
            expires_in_s: Optional[int] = max(0, int(round(exp_at - now_ts)))
        else:
            token_cached = False
            expires_in_s = None
        last_err = _EBAY_OAUTH_CACHE.get("last_error")

        u_tok = str(_EBAY_USER_OAUTH_CACHE.get("token") or "")
        u_exp_at = float(_EBAY_USER_OAUTH_CACHE.get("expires_at") or 0.0)
        u_cached_url = str(_EBAY_USER_OAUTH_CACHE.get("oauth_url") or "")
        if u_tok and u_exp_at > now_ts and (not u_cached_url or u_cached_url == oauth_url):
            user_token_expires_in_s: Optional[int] = max(0, int(round(u_exp_at - now_ts)))
        else:
            user_token_expires_in_s = None
        user_linked = bool(user_token_present or user_token_expires_in_s is not None)

    return {
        "configured": configured,
        "token_cached": token_cached,
        "expires_in_s": expires_in_s,
        "user_token_present": user_token_present,
        "user_token_linked": user_linked,
        "user_refresh_token_present": user_refresh_present,
        "user_token_expires_in_s": user_token_expires_in_s,
        "error": _vault.scrub_secrets_from_text(str(last_err)) if last_err else None,
    }


def refresh_ebay_app_token() -> dict[str, Any]:
    """
    Fetches a fresh eBay Application OAuth2 client-credentials token (~2h TTL)
    using `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET` from `Core/secret_vault.py`.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    csec = _vault.get_secret("EBAY_CLIENT_SECRET")
    if not cid or not csec:
        err = "eBay client credentials not configured in vault"
        with _EBAY_OAUTH_LOCK:
            _EBAY_OAUTH_CACHE["token"] = ""
            _EBAY_OAUTH_CACHE["expires_at"] = 0.0
            _EBAY_OAUTH_CACHE["refresh_at"] = 0.0
            _EBAY_OAUTH_CACHE["last_error"] = err
        return {"ok": False, "expires_in_s": None, "error": err}

    oauth_url, _, _, sbx_prod_mismatch = _resolve_ebay_endpoints(cid)
    if sbx_prod_mismatch:
        with _EBAY_OAUTH_LOCK:
            _EBAY_OAUTH_CACHE["token"] = ""
            _EBAY_OAUTH_CACHE["expires_at"] = 0.0
            _EBAY_OAUTH_CACHE["refresh_at"] = 0.0
            _EBAY_OAUTH_CACHE["last_error"] = EBAY_SBX_PROD_MISMATCH_MSG
            _EBAY_OAUTH_CACHE["oauth_url"] = ""
        return {"ok": False, "expires_in_s": None, "error": EBAY_SBX_PROD_MISMATCH_MSG}

    if str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip() and requests.post is _ORIG_REQUESTS_POST:
        err = "Live eBay OAuth disabled in isolated test mode without mocked requests"
        with _EBAY_OAUTH_LOCK:
            _EBAY_OAUTH_CACHE["last_error"] = err
        return {"ok": False, "expires_in_s": None, "error": err}

    basic_raw = f"{cid.reveal()}:{csec.reveal()}".encode("utf-8")
    basic_b64 = base64.b64encode(basic_raw).decode("ascii")
    _vault.register_secret_for_redaction(basic_b64)

    try:
        resp = requests.post(
            oauth_url,
            headers={
                "Authorization": f"Basic {basic_b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            },
            timeout=10.0,
        )
    except Exception as exc:
        safe_err = _vault.scrub_secrets_from_text(f"{type(exc).__name__}: {exc}")[:200]
        with _EBAY_OAUTH_LOCK:
            _EBAY_OAUTH_CACHE["last_error"] = safe_err
        return {"ok": False, "expires_in_s": None, "error": safe_err}

    if getattr(resp, "status_code", 0) != 200:
        code = getattr(resp, "status_code", 0)
        safe_err = f"eBay OAuth HTTP {code}"
        with _EBAY_OAUTH_LOCK:
            _EBAY_OAUTH_CACHE["token"] = ""
            _EBAY_OAUTH_CACHE["expires_at"] = 0.0
            _EBAY_OAUTH_CACHE["refresh_at"] = 0.0
            _EBAY_OAUTH_CACHE["last_error"] = safe_err
        return {"ok": False, "expires_in_s": None, "error": safe_err}

    try:
        tok_json = resp.json() if hasattr(resp, "json") else {}
    except Exception:
        tok_json = {}

    access_token = str((tok_json or {}).get("access_token") or "").strip()
    if not access_token:
        err = "eBay OAuth response missing access_token"
        with _EBAY_OAUTH_LOCK:
            _EBAY_OAUTH_CACHE["last_error"] = err
        return {"ok": False, "expires_in_s": None, "error": err}

    _vault.register_secret_for_redaction(access_token)
    try:
        expires_in = max(int((tok_json or {}).get("expires_in", 7200) or 7200), 1)
    except (TypeError, ValueError):
        expires_in = 7200

    now_ts = time.time()
    refresh_buffer = min(120, max(1, int(expires_in * 0.1))) if expires_in > 2 else 0
    refresh_at = now_ts + max(expires_in - refresh_buffer, 1)

    with _EBAY_OAUTH_LOCK:
        _EBAY_OAUTH_CACHE["token"] = access_token
        _EBAY_OAUTH_CACHE["expires_at"] = now_ts + expires_in
        _EBAY_OAUTH_CACHE["refresh_at"] = refresh_at
        _EBAY_OAUTH_CACHE["expires_in"] = expires_in
        _EBAY_OAUTH_CACHE["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _EBAY_OAUTH_CACHE["last_error"] = None
        _EBAY_OAUTH_CACHE["oauth_url"] = oauth_url

    return {"ok": True, "expires_in_s": expires_in, "error": None}


def refresh_ebay_user_token() -> dict[str, Any]:
    """
    Refreshes the optional eBay User OAuth2 token when `EBAY_USER_REFRESH_TOKEN` and
    client credentials exist in the vault. Caches in memory and scrubs all secrets.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    csec = _vault.get_secret("EBAY_CLIENT_SECRET")
    rtok = _vault.get_secret("EBAY_USER_REFRESH_TOKEN")
    user_tok_static = _vault.get_secret("EBAY_USER_TOKEN")
    if not rtok:
        return {
            "ok": False,
            "user_token_linked": bool(user_tok_static),
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": None,
        }
    if not cid or not csec:
        return {
            "ok": False,
            "user_token_linked": True,
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": "eBay client credentials not configured in vault",
        }
    oauth_url, _, _, sbx_prod_mismatch = _resolve_ebay_endpoints(cid)
    if sbx_prod_mismatch:
        return {
            "ok": False,
            "user_token_linked": True,
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": EBAY_SBX_PROD_MISMATCH_MSG,
        }
    if str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip() and requests.post is _ORIG_REQUESTS_POST:
        err = "Live eBay user OAuth disabled in isolated test mode without mocked requests"
        with _EBAY_OAUTH_LOCK:
            _EBAY_USER_OAUTH_CACHE["last_error"] = err
        return {
            "ok": False,
            "user_token_linked": True,
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": err,
        }

    basic_raw = f"{cid.reveal()}:{csec.reveal()}".encode("utf-8")
    basic_b64 = base64.b64encode(basic_raw).decode("ascii")
    _vault.register_secret_for_redaction(basic_b64)
    refresh_raw = rtok.reveal()
    _vault.register_secret_for_redaction(refresh_raw)

    try:
        resp = requests.post(
            oauth_url,
            headers={
                "Authorization": f"Basic {basic_b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_raw,
            },
            timeout=10.0,
        )
    except Exception as exc:
        safe_err = _vault.scrub_secrets_from_text(f"{type(exc).__name__}: {exc}")[:200]
        with _EBAY_OAUTH_LOCK:
            _EBAY_USER_OAUTH_CACHE["last_error"] = safe_err
        return {
            "ok": False,
            "user_token_linked": True,
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": safe_err,
        }

    if getattr(resp, "status_code", 0) != 200:
        safe_err = f"eBay User OAuth HTTP {getattr(resp, 'status_code', 0)}"
        with _EBAY_OAUTH_LOCK:
            _EBAY_USER_OAUTH_CACHE["token"] = ""
            _EBAY_USER_OAUTH_CACHE["expires_at"] = 0.0
            _EBAY_USER_OAUTH_CACHE["last_error"] = safe_err
        return {
            "ok": False,
            "user_token_linked": True,
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": safe_err,
        }

    try:
        tok_json = resp.json() if hasattr(resp, "json") else {}
    except Exception:
        tok_json = {}

    access_token = str((tok_json or {}).get("access_token") or "").strip()
    if not access_token:
        err = "eBay User OAuth response missing access_token"
        with _EBAY_OAUTH_LOCK:
            _EBAY_USER_OAUTH_CACHE["last_error"] = err
        return {
            "ok": False,
            "user_token_linked": True,
            "user_token_refreshed": False,
            "user_token_expires_in_s": None,
            "error": err,
        }

    _vault.register_secret_for_redaction(access_token)
    try:
        expires_in = max(int((tok_json or {}).get("expires_in", 7200) or 7200), 1)
    except (TypeError, ValueError):
        expires_in = 7200

    now_ts = time.time()
    with _EBAY_OAUTH_LOCK:
        _EBAY_USER_OAUTH_CACHE["token"] = access_token
        _EBAY_USER_OAUTH_CACHE["expires_at"] = now_ts + expires_in
        _EBAY_USER_OAUTH_CACHE["expires_in"] = expires_in
        _EBAY_USER_OAUTH_CACHE["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _EBAY_USER_OAUTH_CACHE["last_error"] = None
        _EBAY_USER_OAUTH_CACHE["oauth_url"] = oauth_url

    return {
        "ok": True,
        "user_token_linked": True,
        "user_token_refreshed": True,
        "user_token_expires_in_s": expires_in,
        "error": None,
    }


def refresh_ebay_oauth_tokens() -> dict[str, Any]:
    """Refreshes the eBay App token and (if configured) the optional eBay User token."""
    app_res = refresh_ebay_app_token()
    user_refresh_present = _has_ebay_user_refresh_token_in_vault()
    user_token_linked = _has_ebay_user_token_in_vault()
    user_refreshed = False
    user_err: Optional[str] = None
    user_exp: Optional[int] = None

    if user_refresh_present:
        u_res = refresh_ebay_user_token()
        user_refreshed = bool(u_res.get("user_token_refreshed"))
        user_token_linked = bool(u_res.get("user_token_linked", user_token_linked))
        user_exp = u_res.get("user_token_expires_in_s")
        user_err = _vault.scrub_secrets_from_text(str(u_res.get("error")))[:200] if u_res.get("error") else None

    return {
        "ok": bool(app_res.get("ok")),
        "expires_in_s": app_res.get("expires_in_s"),
        "user_token_linked": user_token_linked,
        "user_token_refreshed": user_refreshed,
        "user_token_expires_in_s": user_exp,
        "user_token_error": user_err,
        "error": _vault.scrub_secrets_from_text(str(app_res.get("error")))[:200] if app_res.get("error") else None,
    }


def warmup_ebay_oauth_async() -> bool:
    """
    Launches a daemon thread to warm eBay App (+ optional User) OAuth tokens on hub boot.
    Strictly skipped under `PYTEST_CURRENT_TEST`, `TABULAS_TEST_VAULT_DIR`, or missing client creds.
    """
    if str(os.environ.get("PYTEST_CURRENT_TEST") or "").strip():
        return False
    if str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        return False
    try:
        cid = _vault.get_secret("EBAY_CLIENT_ID")
        csec = _vault.get_secret("EBAY_CLIENT_SECRET")
        if not cid or not csec:
            return False
    except Exception:
        return False

    def _run_warmup() -> None:
        try:
            refresh_ebay_oauth_tokens()
        except Exception:
            pass

    threading.Thread(target=_run_warmup, name="tabulas-ebay-oauth-warmup", daemon=True).start()
    return True


def get_ebay_app_token(*, force_refresh: bool = False) -> tuple[Optional[str], Optional[str]]:
    """
    Returns a valid cached eBay Application OAuth token, auto-refreshing before expiry.
    Returns `(token, None)` on success or `(None, safe_error)` on failure.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    oauth_url, _, _, sbx_prod_mismatch = _resolve_ebay_endpoints(cid)
    if sbx_prod_mismatch:
        return None, EBAY_SBX_PROD_MISMATCH_MSG

    with _EBAY_OAUTH_LOCK:
        if not force_refresh:
            now_ts = time.time()
            tok = str(_EBAY_OAUTH_CACHE.get("token") or "")
            refresh_at = float(_EBAY_OAUTH_CACHE.get("refresh_at") or 0.0)
            cached_url = str(_EBAY_OAUTH_CACHE.get("oauth_url") or "")
            if tok and now_ts < refresh_at and (not cached_url or cached_url == oauth_url):
                return tok, None

    res = refresh_ebay_app_token()
    if res.get("ok"):
        with _EBAY_OAUTH_LOCK:
            return str(_EBAY_OAUTH_CACHE.get("token") or "") or None, None
    return None, res.get("error") or "eBay OAuth refresh failed"


def extract_ebay_item_shipping_cost(item: Mapping[str, Any]) -> float:
    """Extracts the lowest fixed shipping cost in USD from a Browse API `itemSummary` dict."""
    ship_opts = item.get("shippingOptions")
    if isinstance(ship_opts, list) and ship_opts:
        costs: list[float] = []
        for opt in ship_opts:
            if not isinstance(opt, Mapping):
                continue
            cost_type = str(opt.get("shippingCostType") or "").strip().upper()
            sc = opt.get("shippingCost")
            if isinstance(sc, Mapping):
                val = _safe_float(sc.get("value"), -1.0)
                if val >= 0.0:
                    costs.append(round(val, 2))
            elif cost_type == "FREE":
                costs.append(0.0)
        if costs:
            return round(min(costs), 2)

    direct = item.get("shipping_price") if item.get("shipping_price") is not None else item.get("shipping")
    if direct is not None:
        return round(max(_safe_float(direct, 0.0), 0.0), 2)
    return 0.0


EBAY_BROWSE_ALLOWED_SORTS: frozenset[str] = frozenset({"price", "-price", "newlyListed", "endingSoonest"})
EBAY_ANALYTICS_RATE_LIMIT_URL = "https://api.ebay.com/developer/analytics/v1_beta/rate_limit/"
EBAY_SANDBOX_ANALYTICS_RATE_LIMIT_URL = "https://api.sandbox.ebay.com/developer/analytics/v1_beta/rate_limit/"
DEFAULT_EBAY_BROWSE_DAILY_LIMIT = 5000
DEFAULT_EBAY_BROWSE_SAFETY_RESERVE = 150
_EBAY_BROWSE_QUOTA_CACHE_TTL_S = 300.0
_EBAY_BROWSE_QUOTA_LOCK = threading.Lock()
_EBAY_BROWSE_QUOTA_STATE: dict[str, Any] = {
    "count": None,
    "remaining": None,
    "limit": DEFAULT_EBAY_BROWSE_DAILY_LIMIT,
    "reset_at_utc": None,
    "cooldown_until_epoch": 0.0,
    "exhausted": False,
    "fetched_at_epoch": 0.0,
    "cached_at_utc": None,
    "source": "unfetched",
    "error": None,
}


def reset_ebay_browse_quota_state() -> None:
    """Resets in-memory eBay Browse quota & 429 cooldown state (intended for tests)."""
    with _EBAY_BROWSE_QUOTA_LOCK:
        _EBAY_BROWSE_QUOTA_STATE.update(
            {
                "count": None,
                "remaining": None,
                "limit": DEFAULT_EBAY_BROWSE_DAILY_LIMIT,
                "reset_at_utc": None,
                "cooldown_until_epoch": 0.0,
                "exhausted": False,
                "fetched_at_epoch": 0.0,
                "cached_at_utc": None,
                "source": "unfetched",
                "error": None,
            }
        )


def _get_ebay_browse_safety_reserve(explicit_reserve: Optional[int] = None) -> int:
    if explicit_reserve is not None:
        try:
            return max(0, int(explicit_reserve))
        except Exception:
            pass
    env_raw = str(os.environ.get("TABULAS_EBAY_BROWSE_RESERVE") or "").strip()
    if env_raw:
        try:
            return max(0, int(env_raw))
        except Exception:
            pass
    try:
        import Core.config as _cfg_live
        val = (_cfg_live.RUNTIME_CONFIG or {}).get("ebay_browse_safety_reserve")
        if val is not None:
            return max(0, int(val))
    except Exception:
        pass
    return DEFAULT_EBAY_BROWSE_SAFETY_RESERVE


def _format_reset_local_hhmm(reset_at_utc: Optional[str]) -> str:
    raw = str(reset_at_utc or "").strip()
    if not raw:
        return ""
    try:
        norm_s = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(norm_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime("%H:%M")
    except Exception:
        return ""


def _parse_iso_epoch(ts_str: Optional[str]) -> Optional[float]:
    raw = str(ts_str or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _parse_retry_after_seconds(retry_after: Optional[str]) -> Optional[float]:
    raw = str(retry_after or "").strip()
    if not raw:
        return None
    try:
        return max(1.0, float(raw))
    except Exception:
        pass
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(1.0, dt.timestamp() - time.time())
    except Exception:
        pass
    return None


def _strip_negative_search_clauses(query: str) -> str:
    cleaned = re.sub(r'(?:^|\s)-(?:"[^"]+"|\S+)', " ", str(query or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_ebay_http_error_detail(resp: Any, status_code: int) -> str:
    raw_msg = ""
    try:
        payload = resp.json() if hasattr(resp, "json") else {}
        if isinstance(payload, dict):
            errs = payload.get("errors")
            if isinstance(errs, list) and errs:
                e0 = errs[0] if isinstance(errs[0], dict) else {}
                raw_msg = str(e0.get("message") or e0.get("longMessage") or e0.get("errorId") or "").strip()
            if not raw_msg:
                raw_msg = str(payload.get("error_description") or payload.get("message") or payload.get("error") or "").strip()
    except Exception:
        raw_msg = ""
    if raw_msg:
        raw_msg = _vault.scrub_secrets_from_text(raw_msg)[:120]
    if status_code == 401:
        return "401 (OAuth/API Key Invalid — check Settings -> API Keys)"
    if status_code == 400:
        return f"400 (Bad Query{': ' + raw_msg if raw_msg else ''})"
    return f"{status_code} ({raw_msg})" if raw_msg else f"HTTP {status_code}"


def get_ebay_browse_quota_status(
    *,
    force_refresh: bool = False,
    reserve: Optional[int] = None,
) -> dict[str, Any]:
    """
    Returns cached eBay Browse API daily quota metrics (`count`, `remaining`, `limit`, `reset_at_utc`).
    Queries eBay Developer Analytics API (`getRateLimits?api_name=browse&api_context=buy`)
    at most once every 5 minutes unless `force_refresh=True`.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    csec = _vault.get_secret("EBAY_CLIENT_SECRET")
    configured = bool(cid and csec)
    eff_reserve = _get_ebay_browse_safety_reserve(reserve)
    now_ep = time.time()

    with _EBAY_BROWSE_QUOTA_LOCK:
        st_copy = dict(_EBAY_BROWSE_QUOTA_STATE)
        if st_copy.get("cooldown_until_epoch", 0.0) <= now_ep:
            st_copy["exhausted"] = bool(st_copy.get("remaining") == 0)

    is_fresh = (
        not force_refresh
        and st_copy.get("fetched_at_epoch", 0.0) > 0.0
        and (now_ep - float(st_copy.get("fetched_at_epoch") or 0.0)) < _EBAY_BROWSE_QUOTA_CACHE_TTL_S
    )
    can_network = configured and not (
        str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip() and requests.get is _ORIG_REQUESTS_GET
    )

    if can_network and not is_fresh:
        _, _, is_sbx, sbx_mismatch = _resolve_ebay_endpoints(cid)
        if not sbx_mismatch:
            tok, tok_err = get_ebay_app_token()
            if tok:
                analytics_url = EBAY_SANDBOX_ANALYTICS_RATE_LIMIT_URL if is_sbx else EBAY_ANALYTICS_RATE_LIMIT_URL
                try:
                    resp = requests.get(
                        analytics_url,
                        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
                        params={"api_name": "browse", "api_context": "buy"},
                        timeout=8.0,
                    )
                    if getattr(resp, "status_code", 0) == 200:
                        data = resp.json() if hasattr(resp, "json") else {}
                        rate_obj = None
                        for rl in (data or {}).get("rateLimits") or []:
                            if not isinstance(rl, dict):
                                continue
                            for res_item in rl.get("resources") or []:
                                if not isinstance(res_item, dict):
                                    continue
                                rates = res_item.get("rates") or []
                                if isinstance(rates, list) and rates:
                                    rate_obj = rates[0]
                                    break
                            if rate_obj:
                                break
                        if isinstance(rate_obj, dict):
                            lim_v = int(rate_obj.get("limit") or DEFAULT_EBAY_BROWSE_DAILY_LIMIT)
                            rem_v = rate_obj.get("remaining")
                            cnt_v = rate_obj.get("count")
                            rem_i = max(0, int(rem_v)) if rem_v is not None else None
                            cnt_i = max(0, int(cnt_v)) if cnt_v is not None else (
                                max(0, lim_v - rem_i) if rem_i is not None else None
                            )
                            reset_s = str(rate_obj.get("reset") or "").strip() or None
                            now_utc_s = datetime.now(timezone.utc).isoformat(timespec="seconds")
                            with _EBAY_BROWSE_QUOTA_LOCK:
                                _EBAY_BROWSE_QUOTA_STATE.update(
                                    {
                                        "count": cnt_i,
                                        "remaining": rem_i,
                                        "limit": lim_v,
                                        "reset_at_utc": reset_s,
                                        "exhausted": (rem_i == 0) if rem_i is not None else False,
                                        "fetched_at_epoch": time.time(),
                                        "cached_at_utc": now_utc_s,
                                        "source": "ebay_analytics_api",
                                        "error": None,
                                    }
                                )
                                st_copy = dict(_EBAY_BROWSE_QUOTA_STATE)
                    else:
                        with _EBAY_BROWSE_QUOTA_LOCK:
                            _EBAY_BROWSE_QUOTA_STATE["fetched_at_epoch"] = time.time()
                            _EBAY_BROWSE_QUOTA_STATE["error"] = f"Analytics HTTP {getattr(resp, 'status_code', 0)}"
                            st_copy = dict(_EBAY_BROWSE_QUOTA_STATE)
                except Exception as exc:
                    with _EBAY_BROWSE_QUOTA_LOCK:
                        _EBAY_BROWSE_QUOTA_STATE["fetched_at_epoch"] = time.time()
                        _EBAY_BROWSE_QUOTA_STATE["error"] = _vault.scrub_secrets_from_text(str(exc))[:120]
                        st_copy = dict(_EBAY_BROWSE_QUOTA_STATE)
            elif tok_err:
                st_copy["error"] = tok_err

    rem_out = st_copy.get("remaining")
    lim_out = int(st_copy.get("limit") or DEFAULT_EBAY_BROWSE_DAILY_LIMIT)
    cnt_out = st_copy.get("count")
    if cnt_out is None and rem_out is not None:
        cnt_out = max(0, lim_out - int(rem_out))
    reset_utc = st_copy.get("reset_at_utc")
    cooldown_active = float(st_copy.get("cooldown_until_epoch") or 0.0) > time.time()
    in_reserve = rem_out is not None and int(rem_out) <= eff_reserve
    exhausted = bool(st_copy.get("exhausted") or cooldown_active or (rem_out is not None and int(rem_out) <= 0))
    return {
        "configured": configured,
        "count": cnt_out,
        "remaining": rem_out,
        "limit": lim_out,
        "reset_at_utc": reset_utc,
        "reset_local_hhmm": _format_reset_local_hhmm(reset_utc),
        "reserve": eff_reserve,
        "in_reserve": bool(in_reserve),
        "exhausted": exhausted,
        "cooldown_active": cooldown_active,
        "cooldown_until_epoch": float(st_copy.get("cooldown_until_epoch") or 0.0),
        "cached_at_utc": st_copy.get("cached_at_utc"),
        "source": st_copy.get("source") or "unfetched",
        "error": st_copy.get("error"),
    }


def record_ebay_browse_429(
    retry_after_header: Optional[str] = None,
    *,
    token: Optional[str] = None,
) -> dict[str, Any]:
    """
    Opens a 429 quota cooldown for eBay Browse API, resolving `reset_at_utc` from
    `Retry-After` or eBay Developer Analytics `getRateLimits` (falling back to next UTC midnight).
    """
    retry_sec = _parse_retry_after_seconds(retry_after_header)
    q_info = get_ebay_browse_quota_status(force_refresh=True)
    reset_utc = q_info.get("reset_at_utc")
    cooldown_ep = _parse_iso_epoch(reset_utc)
    if cooldown_ep is None or cooldown_ep <= time.time():
        if retry_sec is not None:
            cooldown_ep = time.time() + retry_sec
            reset_utc = datetime.fromtimestamp(cooldown_ep, tz=timezone.utc).isoformat(timespec="seconds")
        else:
            now_dt = datetime.now(timezone.utc)
            next_midnight = (now_dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
            cooldown_ep = next_midnight.timestamp()
            reset_utc = next_midnight.isoformat(timespec="seconds")

    with _EBAY_BROWSE_QUOTA_LOCK:
        _EBAY_BROWSE_QUOTA_STATE.update(
            {
                "remaining": 0,
                "count": int(_EBAY_BROWSE_QUOTA_STATE.get("limit") or DEFAULT_EBAY_BROWSE_DAILY_LIMIT),
                "reset_at_utc": reset_utc,
                "cooldown_until_epoch": float(cooldown_ep),
                "exhausted": True,
                "fetched_at_epoch": time.time(),
                "cached_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )
    hhmm = _format_reset_local_hhmm(reset_utc)
    reason = f"429 (Daily quota exhausted — resets {hhmm} local)" if hhmm else "429 (Daily quota exhausted)"
    return {
        "reset_at_utc": reset_utc,
        "reset_local_hhmm": hhmm,
        "cooldown_until_epoch": float(cooldown_ep),
        "reason": reason,
    }


def is_ebay_browse_quota_blocked(
    *,
    is_background: bool = False,
    reserve: Optional[int] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Returns `(blocked, reason, quota_snapshot)` when eBay Browse is in a 429 cooldown
    or when a background batch hits the configured daily safety reserve.
    """
    eff_reserve = _get_ebay_browse_safety_reserve(reserve)
    now_ep = time.time()
    with _EBAY_BROWSE_QUOTA_LOCK:
        st = dict(_EBAY_BROWSE_QUOTA_STATE)
    cooldown_ep = float(st.get("cooldown_until_epoch") or 0.0)
    if cooldown_ep > now_ep:
        hhmm = _format_reset_local_hhmm(st.get("reset_at_utc"))
        reason = f"429 (Daily quota exhausted — resets {hhmm} local)" if hhmm else "429 (Daily quota exhausted)"
        return True, reason, st

    rem = st.get("remaining")
    if is_background and rem is not None and int(rem) <= eff_reserve:
        reason = f"429 (Safety reserve active — {int(rem)}/{eff_reserve} remaining for manual refreshes)"
        return True, reason, st
    return False, "", st


def search_ebay_browse_active(
    query: str,
    *,
    category_ids: str = EBAY_TRADING_CARDS_CATEGORY_ID,
    limit: int = 50,
    timeout: float = 10.0,
    token: Optional[str] = None,
    sort: Optional[str] = "price",
    is_background: bool = False,
    safety_reserve: Optional[int] = None,
) -> dict[str, Any]:
    """
    Queries eBay Browse API (`item_summary/search`) filtered to Fixed-Price BIN listings
    in Trading Cards (`category_ids=212` by default), sorted by a validated eBay enum
    (`price`, `-price`, `newlyListed`, `endingSoonest`), with US shipping context.
    Handles HTTP 400 negative-clause retries, 401 credential diagnostics, and 429 quota cooldowns.
    """
    q_clean = str(query or "").strip()
    cat_str = str(category_ids or EBAY_TRADING_CARDS_CATEGORY_ID).strip() or EBAY_TRADING_CARDS_CATEGORY_ID
    if not q_clean:
        return {
            "ok": False,
            "status_code": 400,
            "error": "empty_query",
            "error_detail": "400 (Empty Query)",
            "query": "",
            "category_ids": cat_str,
            "items": [],
            "currency": "USD",
        }

    if str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip() and requests.get is _ORIG_REQUESTS_GET:
        return {
            "ok": False,
            "status_code": 0,
            "error": "Live eBay Browse disabled in isolated test mode without mocked requests",
            "error_detail": "offline_test_guard",
            "query": q_clean,
            "category_ids": cat_str,
            "items": [],
            "currency": "USD",
        }

    blocked, blk_reason, blk_state = is_ebay_browse_quota_blocked(is_background=is_background, reserve=safety_reserve)
    if blocked:
        return {
            "ok": False,
            "status_code": 429,
            "error": blk_reason,
            "error_detail": blk_reason,
            "quota_exhausted": True,
            "reset_at_utc": blk_state.get("reset_at_utc"),
            "query": q_clean,
            "category_ids": cat_str,
            "items": [],
            "currency": "USD",
        }

    active_token = token
    if not active_token:
        active_token, tok_err = get_ebay_app_token()
        if not active_token:
            is_401 = "401" in str(tok_err or "")
            err_det = "401 (OAuth/API Key Invalid — check Settings -> API Keys)" if is_401 else (tok_err or "ebay_oauth_unavailable")
            return {
                "ok": False,
                "status_code": 401 if is_401 else 0,
                "auth_error": is_401,
                "error": err_det,
                "error_detail": err_det,
                "query": q_clean,
                "category_ids": cat_str,
                "items": [],
                "currency": "USD",
            }

    lim_str = str(max(1, min(int(limit), 200)))
    sort_str = str(sort or "").strip()
    valid_sort = sort_str if sort_str in EBAY_BROWSE_ALLOWED_SORTS else ""

    _, browse_url, _, _ = _resolve_ebay_endpoints(_vault.get_secret("EBAY_CLIENT_ID"))

    def _build_params(q_val: str) -> dict[str, str]:
        p = {
            "q": q_val,
            "category_ids": cat_str,
            "filter": "buyingOptions:{FIXED_PRICE}",
            "limit": lim_str,
        }
        if valid_sort:
            p["sort"] = valid_sort
        return p

    def _do_get(bearer_tok: str, q_val: str):
        return requests.get(
            browse_url,
            headers={
                "Authorization": f"Bearer {bearer_tok}",
                "X-EBAY-C-ENDUSERCTX": EBAY_ENDUSER_CTX_US,
                "Accept": "application/json",
            },
            params=_build_params(q_val),
            timeout=timeout,
        )

    used_query = q_clean
    retried_without_negatives = False
    try:
        resp = _do_get(active_token, used_query)
        if getattr(resp, "status_code", 0) == 401 and token is None:
            refreshed_tok, tok_err = get_ebay_app_token(force_refresh=True)
            if refreshed_tok:
                active_token = refreshed_tok
                resp = _do_get(refreshed_tok, used_query)
            else:
                err_det = "401 (OAuth/API Key Invalid — check Settings -> API Keys)"
                return {
                    "ok": False,
                    "status_code": 401,
                    "auth_error": True,
                    "error": tok_err or err_det,
                    "error_detail": err_det,
                    "query": used_query,
                    "category_ids": cat_str,
                    "items": [],
                    "currency": "USD",
                }
        if getattr(resp, "status_code", 0) == 400:
            stripped_q = _strip_negative_search_clauses(used_query)
            if stripped_q and stripped_q != used_query:
                retried_without_negatives = True
                used_query = stripped_q
                resp = _do_get(active_token, used_query)
    except Exception as exc:
        safe_err = _vault.scrub_secrets_from_text(f"{type(exc).__name__}: {exc}")[:200]
        return {
            "ok": False,
            "status_code": "network_err",
            "error": safe_err,
            "error_detail": f"Network Error ({safe_err[:80]})",
            "query": used_query,
            "category_ids": cat_str,
            "items": [],
            "currency": "USD",
        }

    status_code = getattr(resp, "status_code", 0)
    if status_code == 429:
        hdrs = getattr(resp, "headers", None) or {}
        retry_after = hdrs.get("Retry-After") if hasattr(hdrs, "get") else None
        q_429 = record_ebay_browse_429(retry_after, token=active_token)
        return {
            "ok": False,
            "status_code": 429,
            "quota_exhausted": True,
            "reset_at_utc": q_429.get("reset_at_utc"),
            "error": q_429["reason"],
            "error_detail": q_429["reason"],
            "query": used_query,
            "category_ids": cat_str,
            "items": [],
            "currency": "USD",
        }

    if status_code != 200:
        err_det = _extract_ebay_http_error_detail(resp, status_code)
        return {
            "ok": False,
            "status_code": status_code,
            "auth_error": status_code == 401,
            "error": err_det,
            "error_detail": err_det,
            "query": used_query,
            "category_ids": cat_str,
            "items": [],
            "currency": "USD",
        }

    with _EBAY_BROWSE_QUOTA_LOCK:
        if _EBAY_BROWSE_QUOTA_STATE.get("count") is not None:
            _EBAY_BROWSE_QUOTA_STATE["count"] = int(_EBAY_BROWSE_QUOTA_STATE["count"]) + 1
        if _EBAY_BROWSE_QUOTA_STATE.get("remaining") is not None:
            _EBAY_BROWSE_QUOTA_STATE["remaining"] = max(0, int(_EBAY_BROWSE_QUOTA_STATE["remaining"]) - 1)

    try:
        payload = resp.json() if hasattr(resp, "json") else {}
    except Exception:
        payload = {}

    raw_items = (payload or {}).get("itemSummaries") or (payload or {}).get("items") or []
    normalized_items: list[dict[str, Any]] = []
    currency = "USD"

    for it in raw_items:
        if not isinstance(it, dict):
            continue
        buying_opts = it.get("buyingOptions")
        if isinstance(buying_opts, list) and buying_opts:
            opts_upper = {str(o).strip().upper() for o in buying_opts}
            if "FIXED_PRICE" not in opts_upper:
                continue

        price_obj = it.get("price")
        if isinstance(price_obj, dict):
            item_price = _safe_float(price_obj.get("value"), -1.0)
            if price_obj.get("currency"):
                currency = str(price_obj.get("currency")).strip().upper() or currency
        else:
            raw_p = it.get("item_price") if it.get("item_price") is not None else price_obj
            item_price = _safe_float(raw_p, -1.0)

        if item_price <= 0.0:
            continue

        ship_price = extract_ebay_item_shipping_cost(it)
        total_price = round(item_price + ship_price, 2)
        normalized_items.append(
            {
                "item_id": str(it.get("itemId") or ""),
                "title": str(it.get("title") or "").strip(),
                "item_price": round(item_price, 2),
                "shipping_price": round(ship_price, 2),
                "total_price": total_price,
                "currency": currency,
                "url": str(it.get("itemWebUrl") or it.get("url") or "").strip(),
            }
        )

    return {
        "ok": True,
        "status_code": 200,
        "error": None,
        "error_detail": None,
        "retried_without_negatives": retried_without_negatives,
        "query": used_query,
        "category_ids": cat_str,
        "items": normalized_items,
        "currency": currency,
    }