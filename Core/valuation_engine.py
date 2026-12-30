from __future__ import annotations

# ==============================================================================
# Core/valuation_engine.py - CLEAN-SLATE VALUATION ENGINE, COMP GATE & QUOTA GOVERNOR
# ==============================================================================
import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import html
import json
import math
import os
import re
import sqlite3
import statistics
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote_plus

import requests
try:
    from curl_cffi import requests as _curl_requests
except Exception:
    _curl_requests = None  # type: ignore[assignment]

_ORIG_REQUESTS_POST = requests.post
_ORIG_REQUESTS_GET = requests.get

import Core.config as _cfg
from Core.graded_cards import canonicalize_grading_company, clean_grade_string, is_card_graded
import Core.market_engine as _market_engine
from Core.pricing_policy import (
    ACTIVE_BLEND_POLICY_VERSION,
    DEFAULT_PRICING_POLICY,
    calculate_bundle_and_net_profit,
    calculate_grading_ev_and_roi,
    calculate_shipping_tier,
    classify_card_intrinsic_floor,
    compute_active_vs_sold_blend,
    compute_calibrated_ival,
    compute_dual_pricing,
    compute_valuation_math,
    extract_print_run_int,
    load_pricing_policy,
    trim_active_bin_prices,
)
import Core.secret_vault as _vault
import Core.valuation_store as _valuation_store
from Core.valuation_store import (
    _DB_INIT_LOCK,
    _INITIALIZED_VALUATION_DBS,
    _INITIALIZED_VALUATION_DB_SIGS,
    _db_init_key_and_sig,
    _run_sqlite_write_with_retry,
    reset_valuation_db_init_cache,
)

__version__ = "0.30.0-beta.3"

# SportsCardsPro is permanently retired from automated batch/inventory pricing in v0.29+
SPORTSCARDSPRO_RETIRED: bool = True

TTL_TIER_HOT = "3d_hot"
TTL_TIER_ACTIVE = "7d_active"
TTL_TIER_STABLE = "30d_stable"

DEFAULT_QUOTA_CONFIGS: dict[str, dict[str, int]] = {
    "cardsight": {"monthly_limit": 750, "reserve_buffer": 100},
    "gemini_grounded_search": {"monthly_limit": 5000, "reserve_buffer": 0},
    "compsniper": {"monthly_limit": 100, "reserve_buffer": 0},
    "compsapi": {"monthly_limit": 100, "reserve_buffer": 0},
}

_DB_INIT_LOCK = threading.RLock()
_CARDSIGHT_RATE_LOCK = threading.Lock()
_LAST_CARDSIGHT_CALL_TS: float = 0.0
_PROXY_ROTATION_LOCK = threading.Lock()
_PROXY_ROTATION_IDX: int = 0
_EBAY_OAUTH_CACHE: dict[str, Any] = _market_engine._EBAY_OAUTH_CACHE

# Multi-word parallel/variation/modifier phrases checked longest-first in Bidirectional Comp Gate
_MULTIWORD_MODIFIERS: tuple[str, ...] = (
    "pink holo foil",
    "pink diamante",
    "silver diamante",
    "gold diamante",
    "rainbow foil",
    "gold foil",
    "silver foil",
    "holo foil",
    "blue foil",
    "green foil",
    "orange foil",
    "red foil",
    "purple foil",
    "black foil",
    "aqua foil",
    "golden mirror",
    "dugout peeks",
    "true photo",
    "vintage stock",
    "independence day",
    "mother's day",
    "mothers day",
    "father's day",
    "fathers day",
    "memorial day",
    "black border",
    "gold border",
    "silver portrait",
    "brooklyn back",
    "a&g back",
    "ag back",
    "no number",
    "mini framed",
    "double rip",
    "triple rip",
    "boxloader rip",
    "rip cards",
    "rip card",
    "printing plate",
    "prism refractor",
    "mojo refractor",
    "wave refractor",
    "raywave refractor",
    "x-fractor",
    "xfractor",
    "cracked ice",
    "red ink",
    "blue ink",
    "green ink",
    "gold ink",
    "first card",
)

_SINGLEWORD_MODIFIERS: tuple[str, ...] = (
    "superfractor",
    "refractor",
    "diamante",
    "prizm",
    "prism",
    "foil",
    "holo",
    "mojo",
    "wave",
    "raywave",
    "shimmer",
    "speckle",
    "sparkle",
    "sepia",
    "negative",
    "camo",
    "canvas",
    "acetate",
    "wood",
    "metal",
    "silk",
    "glossy",
    "companion",
    "oversized",
    "boxloader",
    "holiday",
    "mini",
    "chrome",
    "autograph",
    "auto",
    "signed",
    "relic",
    "patch",
    "memorabilia",
    "pink",
    "gold",
    "blue",
    "green",
    "orange",
    "purple",
    "red",
    "black",
    "aqua",
    "teal",
    "magenta",
    "yellow",
)

_TEAM_COLOR_FALSE_POSITIVES: tuple[str, ...] = (
    "red sox",
    "white sox",
    "blue jays",
    "cincinnati reds",
    "st. louis cardinals",
    "oakland athletics",
    "black knights",
    "green bay",
    "orangesox",
    "gold cup",
    "rookie cup",
    "gold glove",
    "silver slugger",
    "all-star rookie",
    "green monster",
)

_GENERIC_SUBSET_STOPWORDS = {
    "base",
    "set",
    "card",
    "cards",
    "parallel",
    "insert",
    "variation",
    "var",
    "sp",
    "ssp",
    "topps",
    "bowman",
    "baseball",
    "football",
    "basketball",
    "hockey",
    "allen",
    "ginter",
    "series",
    "update",
    "the",
    "and",
    "of",
    "in",
}

_RIP_SUBSET_RE = re.compile(
    r"\b(?:rip\s+card|rip\s+cards|double\s+rip|triple\s+rip|boxloader\s+rip|mini\s+rip)\b",
    re.IGNORECASE,
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat(timespec="seconds")


def _current_month_key(now: Optional[datetime] = None) -> str:
    return (now or _now_utc()).strftime("%Y-%m")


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


def _get_field(card: Optional[Mapping[str, Any]], *keys: str, default: str = "") -> str:
    if not isinstance(card, Mapping):
        return default
    for k in keys:
        if k in card:
            v = _clean_str(card.get(k))
            if v:
                return v
    return default


def normalize_card_input(card: Mapping[str, Any]) -> dict[str, Any]:
    """Normalizes Inventory.csv and Batch_Inventory_Manifest.csv column aliases into a unified dict."""
    sku = _get_field(card, "SKU", "sku")
    set_name = _get_field(card, "Set", "set")
    subset = _get_field(card, "Subset", "Subset_Parallel", "subset") or "Base"
    card_number = _get_field(card, "Card Number", "Card_Number", "card_number")
    player = _get_field(card, "Player", "player")
    team = _get_field(card, "Team", "team")
    print_run = _get_field(card, "Print Run", "Print_Run", "print_run")
    attributes = _get_field(card, "Attributes", "attributes")
    status = _get_field(card, "Status", "status") or "In Stock"
    est_grade = _get_field(card, "Est_Grade", "est_grade")
    est_psa = _get_field(card, "Est_PSA", "est_psa") or est_grade
    est_bgs = _get_field(card, "Est_BGS", "est_bgs") or est_grade
    raw_price_in = _get_field(card, "Raw_Price", "Market_Value", "Est_Value")
    rec_price_in = _get_field(card, "Rec_Sale_Price", "Suggested_List_Price")
    val_source_in = _get_field(card, "Valuation_Source", "Comp_Source")
    is_rip, rip_status = detect_rip_card_info(card)

    out = dict(card)
    out.update(
        {
            "SKU": sku,
            "Set": set_name,
            "Subset": subset,
            "Subset_Parallel": subset,
            "Card Number": card_number,
            "Card_Number": card_number,
            "Player": player,
            "Team": team,
            "Print Run": print_run,
            "Print_Run": print_run,
            "Attributes": attributes,
            "Status": status,
            "Est_Grade": est_grade,
            "Est_PSA": est_psa,
            "Est_BGS": est_bgs,
            "Is_Rip_Card": is_rip,
            "Rip_Status": rip_status,
        }
    )
    if raw_price_in:
        out.setdefault("Raw_Price", raw_price_in)
        out.setdefault("Market_Value", raw_price_in)
        out.setdefault("Est_Value", raw_price_in)
    if rec_price_in:
        out.setdefault("Rec_Sale_Price", rec_price_in)
        out.setdefault("Suggested_List_Price", rec_price_in)
    if val_source_in:
        out.setdefault("Valuation_Source", val_source_in)
        out.setdefault("Comp_Source", val_source_in)
    return out


# ==============================================================================
# SQLite Cache & Quota Ledger (`PRAGMA busy_timeout=15000; PRAGMA journal_mode=WAL;`)
# ==============================================================================
def get_valuation_db_path(db_path: Optional[Path | str] = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    live_base = _cfg.get_live_base_dir()
    test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    if test_vault_env and not _cfg._is_temp_override_path(live_base):
        return Path(test_vault_env) / "valuation_cache.sqlite3"
    return _cfg.resolve_sandbox_write_path(live_base / "Cache" / "System" / "valuation_cache.sqlite3")


@contextmanager
def _connect_sqlite(
    db_path: Optional[Path | str] = None,
    *,
    read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    if read_only:
        target = get_valuation_db_path(db_path)
        conn = sqlite3.connect(str(target), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA query_only=ON;")
            yield conn
        finally:
            conn.close()
        return

    target = _cfg.assert_sandbox_write_allowed(get_valuation_db_path(db_path))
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
                        _ensure_schema(conn)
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


def _ensure_schema(conn: sqlite3.Connection) -> None:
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

        CREATE TABLE IF NOT EXISTS card_valuation_audit (
            sku TEXT PRIMARY KEY,
            stack_key TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            audit_json TEXT NOT NULL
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
        """
    )
    _valuation_store.ensure_v2_valuation_schema(conn)


# ==============================================================================
# Rip Card Gate & Dynamic 3-Tier Cache TTL
# ==============================================================================
def detect_rip_card_info(card: Mapping[str, Any]) -> tuple[bool, str]:
    """
    Detects whether `card` belongs to a Rip Card subset (`Rip Card`, `Double Rip`, `Boxloader Rip`)
    and resolves `Rip_Status` (`"Unripped"` default vs `"Ripped"`).
    Returns `(is_rip_card, rip_status)`.
    """
    if not isinstance(card, Mapping):
        return (False, "")
    explicit_status = _get_field(card, "Rip_Status", "rip_status")
    subset = _get_field(card, "Subset", "Subset_Parallel", "subset")
    attrs = _get_field(card, "Attributes", "attributes")
    notes = _get_field(card, "Grading_Notes", "Notes", "notes")

    is_rip = bool(_RIP_SUBSET_RE.search(f"{subset} {attrs}"))
    if explicit_status.lower() in ("unripped", "ripped"):
        is_rip = True

    if not is_rip:
        return (False, "")

    if explicit_status.lower() == "ripped":
        return (True, "Ripped")
    if explicit_status.lower() == "unripped":
        return (True, "Unripped")

    combined_notes = f"{subset} {attrs} {notes}"
    cleaned = re.sub(r"\b(?:un-?ripped|not\s+ripped)\b", " ", combined_notes, flags=re.IGNORECASE)
    if re.search(r"\b(?:ripped|already\s+ripped|opened|torn)\b", cleaned, re.IGNORECASE):
        return (True, "Ripped")
    return (True, "Unripped")


def _extract_set_year(set_name: str) -> Optional[int]:
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(set_name or ""))
    return int(m.group(1)) if m else None


def classify_cache_ttl_tier(
    card: Mapping[str, Any],
    market_value: float = 0.0,
    policy: Optional[Mapping[str, Any]] = None,
) -> tuple[str, int]:
    """
    Assigns one of the 3 dynamic cache TTL tiers `(tier_id, ttl_days)`:
    - `("3d_hot", 3)`: Current-year (`2026`) Rookies / 1st Bowman, Serial Numbered, Autographs,
      Relics/Memorabilia, Rip Cards, OR cards currently marked `Status == "Listed"`.
    - `("7d_active", 7)`: Cards with `Market_Value >= $5.00`, Parallels, and Graded Slabs.
    - `("30d_stable", 30)`: Unlisted `[Base]` commons and standard inserts `< $5.00`.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    ttl_cfg = pol.get("cache_ttl", {})
    hot_days = max(int(_to_float(ttl_cfg.get("hot_days"), 3.0) or 3), 1)
    active_days = max(int(_to_float(ttl_cfg.get("active_days"), 7.0) or 7), 1)
    stable_days = max(int(_to_float(ttl_cfg.get("stable_days"), 30.0) or 30), 1)
    active_val_thresh = _to_float(ttl_cfg.get("active_value_threshold"), 5.00)
    current_year = int(_to_float(ttl_cfg.get("current_release_year"), 2026.0) or 2026)

    set_name = _get_field(card, "Set", "set")
    subset = _get_field(card, "Subset", "Subset_Parallel", "subset")
    attrs = _get_field(card, "Attributes", "attributes")
    status = _get_field(card, "Status", "status").lower()
    sub_attr = f"{subset} {attrs}"

    is_rip, _ = detect_rip_card_info(card)
    pr_int = extract_print_run_int(card)
    set_year = _extract_set_year(set_name)

    is_listed = status in ("listed", "active", "listed on collx", "listed on ebay")
    is_numbered = (pr_int is not None and pr_int > 0) or bool(re.search(r"\bSN\b", attrs))
    is_auto = bool(re.search(r"\b(?:auto|autograph|autographed|au|signed)\b", sub_attr, re.IGNORECASE))
    is_relic = bool(re.search(r"\b(?:relic|patch|memorabilia|mem|rel|swatch|jersey)\b", sub_attr, re.IGNORECASE))
    is_rc_or_1st = bool(re.search(r"\b(?:rc|rookie|1st\s+bowman|bowman\s+1st)\b", sub_attr, re.IGNORECASE))

    if (
        is_listed
        or is_rip
        or is_numbered
        or is_auto
        or is_relic
        or (set_year == current_year and is_rc_or_1st)
    ):
        return (TTL_TIER_HOT, hot_days)

    val = max(_to_float(market_value, 0.0), _to_float(_get_field(card, "Market_Value", "Raw_Price", "Est_Value"), 0.0))
    intrinsic_tier, _ = classify_card_intrinsic_floor(card, policy=pol)
    if is_card_graded(card) or val >= active_val_thresh or intrinsic_tier == "parallel":
        return (TTL_TIER_ACTIVE, active_days)

    return (TTL_TIER_STABLE, stable_days)


def build_condition_bucket(card: Mapping[str, Any]) -> str:
    if is_card_graded(card):
        comp = canonicalize_grading_company(_get_field(card, "Grading_Company")) or "OTHER"
        grade = clean_grade_string(_get_field(card, "Graded_Grade"), company=comp) or "AUTH"
        return f"GRADED:{comp}:{grade}"
    est_raw = _get_field(card, "Est_Grade", "Est_PSA")
    if est_raw:
        g = _to_float(est_raw, 8.5)
        if g < 6.0:
            return "RAW_VG_EX"
    return "RAW_NM_MT"


def build_stack_cache_key(card: Mapping[str, Any]) -> str:
    """
    Normalized stack key `(Set, Subset_Parallel, Card_Number, Condition_Bucket, Rip_Status[, PR])`
    so 10 copies of the same card in a batch share 1 valuation lookup while numbered vs unnumbered
    copies never collide.
    """
    set_norm = _cfg.norm(_get_field(card, "Set", "set"))
    sub_raw = _get_field(card, "Subset", "Subset_Parallel", "subset").strip("[] ") or "Base"
    sub_norm = _cfg.norm(sub_raw) or "BASE"
    num_norm = re.sub(r"[^A-Z0-9-]", "", _get_field(card, "Card Number", "Card_Number", "card_number").upper())
    cond_bucket = build_condition_bucket(card)
    is_rip, rip_status = detect_rip_card_info(card)
    rip_norm = rip_status.upper() if is_rip else "NA"
    pr_int = extract_print_run_int(card)
    base_key = f"{set_norm}|{sub_norm}|{num_norm}|{cond_bucket}|{rip_norm}"
    return f"{base_key}|PR{pr_int}" if (pr_int is not None and pr_int > 0) else base_key


# ==============================================================================
# Strict Bidirectional Comp Gate (Item-Price Only + MAD Trimming + 2x Recency)
# ==============================================================================
def _title_case_modifier(phrase: str) -> str:
    special = {
        "x-fractor": "X-Fractor",
        "xfractor": "X-Fractor",
        "a&g back": "A&G Back",
        "ag back": "A&G Back",
        "1/1": "1/1",
    }
    low = phrase.lower()
    if low in special:
        return special[low]
    return " ".join(w.capitalize() for w in low.split())


def _extract_serial_denom_from_title(title: str) -> Optional[int]:
    # Check explicit 1/1 first (avoiding calendar dates like 1/1/2026)
    if re.search(r"(?:^|\s|#|\[|\()1\s*/\s*1(?:\b|\]|\))(?!/\d)", title):
        return 1
    # Match `#05/10`, `5/10`, `/399` not followed by `/YYYY`
    for m in re.finditer(r"(?:^|\s|#|\[|\()(?:(\d{1,4})\s*/\s*(\d{1,4})|/(\d{1,4}))(?:\b|\]|\))(?!/\d)", title):
        num_s, den_s, slash_only = m.group(1), m.group(2), m.group(3)
        if slash_only:
            d = int(slash_only)
            if 1 <= d <= 9999 and d not in (2024, 2025, 2026, 2027):
                return d
        elif num_s and den_s:
            n, d = int(num_s), int(den_s)
            # Filter out year ranges like 2025/26 or fractional sizes like 1/2
            if n >= 1900 or (n == 1 and d in (2, 4) and "1/1" not in m.group(0)):
                continue
            if 1 <= n <= d <= 9999:
                return d
    return None


def _extract_modifiers_in_text(text: str, *, ignore_names: Sequence[str] = ()) -> list[str]:
    work = f" {text.lower()} "
    for fp in _TEAM_COLOR_FALSE_POSITIVES:
        work = work.replace(fp, " ")
    for name in ignore_names:
        clean_n = _clean_str(name).lower()
        if len(clean_n) >= 3:
            work = re.sub(rf"\b{re.escape(clean_n)}\b", " ", work)

    found: list[str] = []
    consumed = work
    for phrase in _MULTIWORD_MODIFIERS:
        pat = rf"\b{re.escape(phrase)}\b"
        if re.search(pat, consumed):
            found.append(phrase)
            consumed = re.sub(pat, " ", consumed)

    for word in _SINGLEWORD_MODIFIERS:
        if word == "mini" and re.search(r"\bno\s+mini\b", work):
            continue
        pat = rf"\b{re.escape(word)}\b"
        if re.search(pat, consumed):
            found.append(word)
            consumed = re.sub(pat, " ", consumed)
    return found


def _modifier_covered_by_target(mod: str, target_text_low: str) -> bool:
    mod_low = mod.lower()
    if mod_low in target_text_low:
        return True
    synonyms = (
        {"auto", "autograph", "signed"},
        {"prizm", "prism"},
        {"x-fractor", "xfractor"},
        {"a&g back", "ag back"},
        {"mother's day", "mothers day"},
        {"father's day", "fathers day"},
        {"relic", "patch", "memorabilia"},
        {"rip card", "rip cards", "double rip", "triple rip", "boxloader rip"},
    )
    for group in synonyms:
        if mod_low in group and any(g in target_text_low for g in group):
            return True
    # Note: composite modifiers like "pink diamante" are NOT covered by "pink holo foil"!
    if " " in mod_low:
        return all(tok in target_text_low for tok in mod_low.split())
    return False


def _parse_sale_days_ago(sale_date_str: str, reference_now: Optional[datetime] = None) -> Optional[int]:
    raw = _clean_str(sale_date_str)
    if not raw:
        return None
    now = reference_now or _now_utc()
    cleaned = raw.replace("Sold ", "").replace("sold ", "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(int((now - dt).total_seconds() // 86400), 0)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(cleaned[:20].strip(), fmt).replace(tzinfo=timezone.utc)
            return max(int((now - dt).total_seconds() // 86400), 0)
        except Exception:
            continue
    return None


def evaluate_comp_candidate(
    card: Mapping[str, Any],
    listing: Mapping[str, Any],
    *,
    reference_now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Strict Bidirectional Comp Gate (Item-Price Only):
    Validates a candidate sold/active listing against `card` and returns exact veto reason when rejected.
    """
    norm_card = normalize_card_input(card)
    title = _clean_str(listing.get("title") or listing.get("name"))
    raw_ip = listing.get("item_price") if listing.get("item_price") is not None else listing.get("price")
    raw_sp = listing.get("shipping_price") if listing.get("shipping_price") is not None else listing.get("shipping")
    item_price = _to_float(raw_ip, -1.0)
    shipping_price = max(_to_float(raw_sp, 0.0), 0.0)
    sale_date = _clean_str(listing.get("sale_date") or listing.get("sold_date") or listing.get("date"))
    url = _clean_str(listing.get("url") or listing.get("link"))
    source_val = _clean_str(listing.get("source") or listing.get("venue"))
    venue_val = _clean_str(listing.get("venue") or source_val)
    try:
        qty_val = max(1, int(float(listing.get("qty") or 1)))
    except Exception:
        qty_val = 1

    days_ago = _parse_sale_days_ago(sale_date, reference_now=reference_now)
    recency_weight = 2.0 if (days_ago is not None and days_ago <= 30) else 1.0

    def _reject(reason: str) -> dict[str, Any]:
        return {
            "accepted": False,
            "veto_reason": reason,
            "title": title,
            "item_price": round(max(item_price, 0.0), 2),
            "shipping_price": round(shipping_price, 2),
            "total_price": round(max(item_price, 0.0) + shipping_price, 2),
            "sale_date": sale_date,
            "days_ago": days_ago,
            "recency_weight": recency_weight,
            "url": url,
            "source": source_val,
            "venue": venue_val,
            "qty": qty_val,
        }

    if not title:
        return _reject("Vetoed: Empty Title")
    if item_price <= 0.0:
        return _reject("Vetoed: Invalid Price")

    # 1. Junk / Multi-card / Lot / Break / Digital / Reprint Veto
    if re.search(r"\b(?:you\s+pick|u\s+pick|pick\s+your|pick\s+a\s+card|choose\s+your)\b", title, re.I):
        return _reject("Vetoed: Pick Your Card")
    if re.search(r"\b(?:complete\s+your\s+set|finish\s+your\s+set|build\s+your\s+set)\b", title, re.I):
        return _reject("Vetoed: Complete Your Set")
    subset_low_chk = norm_card["Subset"].lower()
    if "break" in subset_low_chk:
        lot_pat = r"\b(?:lot|lots|bundle|team\s+set|starter\s+set|player\s+break|box\s+break|case\s+break|set\s+break)\b"
    else:
        lot_pat = r"\b(?:lot|lots|bundle|team\s+set|starter\s+set|player\s+break|box\s+break|case\s+break|set\s+break|break)\b"
    if re.search(lot_pat, title, re.I):
        return _reject("Vetoed: Lot / Break")
    if re.search(r"\b(?:digital|bunt|nft)\b", title, re.I):
        return _reject("Vetoed: Digital / Bunt")
    cnum_low_chk = norm_card["Card_Number"].lower()
    if re.search(r"\b(?:reprint|custom|novelty)\b", title, re.I):
        return _reject("Vetoed: Reprint / Custom")
    if "rp" not in cnum_low_chk and re.search(r"(?<![#-])\brp\b(?!\s*[-#]?\d)", title, re.I):
        return _reject("Vetoed: Reprint / Custom")
    if re.search(r"\b(?:hobby\s+box|blaster\s+box|jumbo\s+box|mega\s+box|hanger\s+box|sealed\s+box|sealed\s+case|factory\s+set|\bcase\b|\bbox\b)\b", title, re.I):
        if not re.search(r"\bboxloader\b", title, re.I):
            return _reject("Vetoed: Box / Case")

    # 2. Raw vs Graded Slab Gate
    card_graded = is_card_graded(norm_card)
    slab_match = re.search(
        r"\b(PSA|BGS|BECKETT|SGC|CGC|CSG)\s*(?:GEM\s*(?:MT|MINT)\s*|MINT\s*|PRISTINE\s*)?(10|9\.5|9|8\.5|8|7\.5|7|6|5|4|3|2|1|AUTH(?:ENTIC)?)\b",
        title,
        re.I,
    )
    if not card_graded:
        if slab_match or re.search(r"\b(?:psa\s+graded|bgs\s+graded|sgc\s+graded|slabbed)\b", title, re.I):
            return _reject("Vetoed: Graded Slab on Raw")
        # Shipping-gouge veto on <$15 raw singles
        if item_price < 15.00 and shipping_price > 6.50 and shipping_price > (2.0 * item_price):
            return _reject("Vetoed: Shipping Gouge")
    else:
        target_comp = canonicalize_grading_company(_get_field(norm_card, "Grading_Company")).upper()
        target_grade = clean_grade_string(_get_field(norm_card, "Graded_Grade"), company=target_comp)
        if not slab_match:
            return _reject("Vetoed: Raw on Graded Slab")
        found_comp = canonicalize_grading_company(slab_match.group(1)).upper()
        found_grade = clean_grade_string(slab_match.group(2), company=found_comp)
        if (target_comp and found_comp != target_comp) or (target_grade and found_grade != target_grade):
            return _reject(f"Vetoed: Slab Mismatch ({found_comp} {found_grade})")

    # 3. Rip Card Gate (Unripped vs Ripped)
    is_rip, rip_status = detect_rip_card_info(norm_card)
    if is_rip:
        has_unripped = bool(re.search(r"\b(?:un-?ripped|not\s+ripped|unopened|factory\s+sealed)\b", title, re.I))
        scrubbed_rip = re.sub(r"\b(?:un-?ripped|not\s+ripped)\b", " ", title, flags=re.I)
        has_ripped = bool(re.search(r"\b(?:ripped|already\s+ripped|opened|torn|empty|no\s+mini)\b", scrubbed_rip, re.I))
        if rip_status == "Unripped" and has_ripped:
            return _reject("Vetoed: Ripped")
        if rip_status == "Ripped":
            if has_unripped or not has_ripped:
                return _reject("Vetoed: Unripped")

    # 4. Year & Player Verification
    target_year = _extract_set_year(norm_card["Set"])
    title_years = [int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", title)]
    if target_year and title_years and target_year not in title_years:
        return _reject(f"Vetoed: Wrong Year ({title_years[0]})")

    player = norm_card["Player"]
    player_tokens = [
        t for t in re.findall(r"[A-Za-z]{3,}", _cfg.strip_accents(player).lower())
        if t not in ("jr", "sr", "iii", "ii", "iv", "the")
    ]
    if player_tokens:
        title_norm_ascii = _cfg.strip_accents(title).lower()
        if not any(tok in title_norm_ascii for tok in player_tokens):
            return _reject("Vetoed: Wrong Player")

    # 5. Card Number Lock (e.g., #CDVA-CCA vetoes base #59)
    target_num = norm_card["Card_Number"].lstrip("#").strip()
    dedup_subset = deduplicate_subset_prefix(norm_card["Set"], norm_card["Subset"])
    if target_num:
        target_num_clean = re.sub(r"[^A-Z0-9]", "", target_num.upper())
        # Strip standalone serial fractions (`#5/10`, `05/10`) without eating hyphenated card numbers (`#RIP-15 /99`)
        title_no_serial = re.sub(r"(?<![A-Za-z0-9-])#?\d{1,4}/\d{1,4}\b", " ", title)
        raw_hash_tokens = re.findall(r"#\s*([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)", title_no_serial)
        if re.search(r"\d", target_num_clean):
            hash_tokens = [ht for ht in raw_hash_tokens if re.search(r"\d", ht)]
        else:
            hash_tokens = raw_hash_tokens
        if hash_tokens:
            matched_hash = any(
                re.sub(r"[^A-Z0-9]", "", ht.upper()).lstrip("0") == target_num_clean.lstrip("0")
                or re.sub(r"[^A-Z0-9]", "", ht.upper()) == target_num_clean
                for ht in hash_tokens
            )
            if not matched_hash:
                return _reject(f"Vetoed: Wrong Card #{hash_tokens[0]}")
        elif "-" in target_num or re.search(r"[A-Za-z]", target_num):
            # Alphanumeric insert/autograph card number (like CDVA-CCA): require either card code or subset words
            title_alnum = re.sub(r"[^A-Z0-9]", "", title.upper())
            sub_words = [
                w for w in re.findall(r"[a-z]{4,}", dedup_subset.lower())
                if w not in _GENERIC_SUBSET_STOPWORDS and w not in ("autograph", "autographs")
            ]
            has_code = target_num_clean in title_alnum
            has_sub = bool(sub_words) and all(w in title.lower() for w in sub_words[:2])
            if not has_code and not has_sub:
                return _reject(f"Vetoed: Missing Card #{target_num}")

    # 6. Bidirectional Serial & Parallel / Subset Lock
    subset = norm_card["Subset"].strip("[] ")
    attrs = norm_card["Attributes"]
    set_low = norm_card["Set"].lower()
    target_descriptor = f"{subset} {attrs}".lower()
    is_base = subset.lower() in ("", "base", "base set") and not re.search(
        r"\b(?:auto|autograph|relic|patch|memorabilia|sn)\b", attrs, re.I
    ) and extract_print_run_int(norm_card) is None

    team_words = re.findall(r"[A-Za-z]{3,}", str(norm_card["Team"] or "").lower())
    ignore_names = player_tokens + ([norm_card["Team"]] if norm_card["Team"] else []) + team_words
    raw_listing_mods = _extract_modifiers_in_text(title, ignore_names=ignore_names)
    # Exclude product-line words that belong to the Set name itself (e.g. "Chrome" in "2026 Topps Chrome")
    listing_mods = [
        m for m in raw_listing_mods
        if not (m in ("chrome", "holiday", "finest", "prizm") and re.search(rf"\b{re.escape(m)}\b", set_low))
    ]
    listing_pr = _extract_serial_denom_from_title(title)
    target_pr = extract_print_run_int(norm_card)

    # Specific Red Ink + 1/1 combined check for crisp audit reasons
    if "red ink" in listing_mods and "red ink" not in target_descriptor:
        if listing_pr == 1:
            return _reject("Vetoed: Red Ink 1/1")
        return _reject("Vetoed: Red Ink")

    if is_base:
        if listing_mods:
            return _reject(f"Vetoed: Parallel on Base ({_title_case_modifier(listing_mods[0])})")
        if listing_pr is not None:
            return _reject(f"Vetoed: Serial /{listing_pr} on Base")
    else:
        # Reject conflicting parallel/color/finish modifiers not present on target card
        for mod in listing_mods:
            if not _modifier_covered_by_target(mod, target_descriptor):
                return _reject(f"Vetoed: {_title_case_modifier(mod)}")

        # Reject conflicting serial print runs (e.g., 1/1 on /10, or /399 on unnumbered Pink Holo Foil)
        if target_pr is not None:
            if listing_pr is not None and listing_pr != target_pr:
                if listing_pr == 1:
                    return _reject("Vetoed: 1/1 Mismatch")
                return _reject(f"Vetoed: Serial /{listing_pr}")
        else:
            if listing_pr is not None:
                return _reject(f"Vetoed: Serial /{listing_pr}")

        # Ensure listing actually mentions the target parallel/subset (veto plain Base listings!)
        target_mods = _extract_modifiers_in_text(f"{subset} {attrs}")
        if target_mods:
            # Require primary distinguishing modifiers (e.g. "pink" and ("holo" or "foil"))
            matched_any = [tm for tm in target_mods if _modifier_covered_by_target(tm, title.lower())]
            required_colors = [
                c for c in ("pink", "gold", "blue", "green", "orange", "purple", "red", "black", "aqua", "teal", "sepia", "negative", "camo", "diamante", "golden mirror", "dugout peeks", "mini")
                if c in " ".join(target_mods)
            ]
            for rc in required_colors:
                if rc not in title.lower():
                    return _reject(f"Vetoed: Missing Parallel ({subset})")
            if not matched_any:
                return _reject(f"Vetoed: Missing Parallel ({subset})")
        else:
            # Named insert without standard parallel keyword (e.g. "Rookie Design Variation")
            sub_tokens = [
                w for w in re.findall(r"[a-z0-9]{3,}", dedup_subset.lower())
                if w not in _GENERIC_SUBSET_STOPWORDS
            ]
            if sub_tokens and not any(w in title.lower() for w in sub_tokens):
                if not (target_num and target_num.lower() in title.lower() and "-" in target_num):
                    return _reject(f"Vetoed: Missing Subset ({subset})")

    return {
        "accepted": True,
        "veto_reason": None,
        "title": title,
        "item_price": round(item_price, 2),
        "shipping_price": round(shipping_price, 2),
        "total_price": round(item_price + shipping_price, 2),
        "sale_date": sale_date,
        "days_ago": days_ago,
        "recency_weight": recency_weight,
        "url": url,
        "source": source_val,
        "venue": venue_val,
        "qty": qty_val,
    }


def filter_and_trim_comps(
    card: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    reference_now: Optional[datetime] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Runs `evaluate_comp_candidate` across `candidates` and applies MAD/IQR price-outlier trimming
    when `n >= 4` accepted comps exist. Returns `(accepted_comps, vetoed_comps)`.
    """
    prelim_accepted: list[dict[str, Any]] = []
    vetoed: list[dict[str, Any]] = []

    for cand in candidates:
        if not isinstance(cand, Mapping):
            continue
        evaluated = evaluate_comp_candidate(card, cand, reference_now=reference_now)
        if evaluated["accepted"]:
            prelim_accepted.append(evaluated)
        else:
            vetoed.append(evaluated)

    if len(prelim_accepted) < 4:
        return (prelim_accepted, vetoed)

    prices = sorted(c["item_price"] for c in prelim_accepted)
    med = statistics.median(prices)
    abs_devs = [abs(p - med) for p in prices]
    mad = statistics.median(abs_devs)

    n = len(prices)
    q1 = prices[max(int(0.25 * (n - 1)), 0)]
    q3 = prices[min(int(math.ceil(0.75 * (n - 1))), n - 1)]
    iqr = max(q3 - q1, 0.0)

    if mad > 0.0:
        low_fence = max(0.05, min(med - (3.5 * mad / 0.6745), q1 - 2.5 * iqr if iqr > 0 else med * 0.25))
        high_fence = max(med + (3.5 * mad / 0.6745), q3 + 2.5 * iqr if iqr > 0 else med * 3.0)
    elif iqr > 0.0:
        low_fence = max(0.05, q1 - 2.5 * iqr)
        high_fence = q3 + 2.5 * iqr
    else:
        low_fence = max(0.05, med * 0.25)
        high_fence = max(med * 3.0, med + 2.00)

    trimmed_accepted: list[dict[str, Any]] = []
    for comp in prelim_accepted:
        p = comp["item_price"]
        if p < low_fence or p > high_fence:
            outlier = dict(comp)
            outlier["accepted"] = False
            outlier["veto_reason"] = "Vetoed: MAD Price Outlier"
            vetoed.append(outlier)
        else:
            trimmed_accepted.append(comp)

    # Safety: never trim away everything if distribution was bimodal
    if not trimmed_accepted:
        return (prelim_accepted, [v for v in vetoed if v.get("veto_reason") != "Vetoed: MAD Price Outlier"])
    return (trimmed_accepted, vetoed)


# ==============================================================================
# Quota Governor (CardSightAI 750/mo + 100 Buffer & Gemini 5,000/mo)
# ==============================================================================
def get_quota_status(
    db_path: Optional[Path | str] = None,
    *,
    month_key: Optional[str] = None,
) -> dict[str, Any]:
    """Returns monthly API quota usage and reserve buffer status from `valuation_cache.sqlite3`."""
    m_key = month_key or _current_month_key()
    out: dict[str, Any] = {"month_key": m_key}

    target_db = get_valuation_db_path(db_path)
    rows_by_prov: dict[str, Any] = {}
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _connect_sqlite(target_db, read_only=True) as conn:
                for provider in DEFAULT_QUOTA_CONFIGS:
                    row = conn.execute(
                        "SELECT used_count, monthly_limit, reserve_buffer, updated_at FROM api_quota_ledger WHERE provider = ? AND month_key = ?",
                        (provider, m_key),
                    ).fetchone()
                    if row is not None:
                        rows_by_prov[provider] = dict(row)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                raise

    for provider, defaults in DEFAULT_QUOTA_CONFIGS.items():
        row = rows_by_prov.get(provider)
        used = int(row["used_count"]) if row else 0
        limit = int(row["monthly_limit"]) if row else int(defaults["monthly_limit"])
        reserve = int(row["reserve_buffer"]) if row else int(defaults["reserve_buffer"])
        remaining = max(limit - used, 0)
        out[provider] = {
            "provider": provider,
            "month_key": m_key,
            "used": used,
            "limit": limit,
            "remaining": remaining,
            "reserve_buffer": reserve,
            "in_reserve": remaining <= reserve,
            "exhausted": remaining <= 0,
            "pct_used": round((used / max(limit, 1)) * 100.0, 2),
            "updated_at": row["updated_at"] if row else None,
        }
    return out


def increment_quota_usage(
    provider: str,
    count: int = 1,
    *,
    monthly_limit: Optional[int] = None,
    reserve_buffer: Optional[int] = None,
    db_path: Optional[Path | str] = None,
    month_key: Optional[str] = None,
) -> dict[str, Any]:
    """Atomically increments monthly API call usage for `provider`."""
    m_key = month_key or _current_month_key()
    defaults = DEFAULT_QUOTA_CONFIGS.get(provider, {"monthly_limit": 1000, "reserve_buffer": 0})
    lim = int(monthly_limit if monthly_limit is not None else defaults["monthly_limit"])
    buf = int(reserve_buffer if reserve_buffer is not None else defaults["reserve_buffer"])
    inc = max(int(count), 0)
    now_s = _now_iso()

    def _inc_quota() -> None:
        with _connect_sqlite(db_path) as conn:
            conn.execute(
                """
                INSERT INTO api_quota_ledger (provider, month_key, used_count, monthly_limit, reserve_buffer, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, month_key) DO UPDATE SET
                    used_count = api_quota_ledger.used_count + excluded.used_count,
                    monthly_limit = COALESCE(?, api_quota_ledger.monthly_limit),
                    reserve_buffer = COALESCE(?, api_quota_ledger.reserve_buffer),
                    updated_at = excluded.updated_at
                """,
                (provider, m_key, inc, lim, buf, now_s, monthly_limit, reserve_buffer),
            )

    _run_sqlite_write_with_retry(_inc_quota)
    return get_quota_status(db_path=db_path, month_key=m_key)[provider]


def record_cardsight_call(
    count: int = 1,
    *,
    db_path: Optional[Path | str] = None,
    month_key: Optional[str] = None,
) -> dict[str, Any]:
    """Atomically increments monthly CardSightAI call usage (`cardsight` provider) and returns updated quota status."""
    return increment_quota_usage(
        "cardsight",
        count,
        db_path=db_path,
        month_key=month_key,
    )


def can_spend_cardsight_quota(
    card: Optional[Mapping[str, Any]] = None,
    *,
    is_bulk: bool = False,
    explicit_high_value: bool = False,
    db_path: Optional[Path | str] = None,
    month_key: Optional[str] = None,
) -> tuple[bool, str]:
    """
    Strategic CardSightAI `750/mo` Quota Governor:
    - Never burns single calls on common `[Base]` cards.
    - When `remaining <= reserve_buffer` (`100`), reserves strictly for explicit high-value or `pricing.bulk` calls.
    """
    q = get_quota_status(db_path=db_path, month_key=month_key)["cardsight"]
    if q["remaining"] <= 0:
        return (False, "CardSightAI monthly quota exhausted (0 remaining).")

    if not is_bulk and not explicit_high_value and isinstance(card, Mapping):
        tier, _ = classify_card_intrinsic_floor(card)
        if tier == "base_common":
            return (False, "Common base card blocked from burning single-card CardSightAI quota.")

    if q["in_reserve"] and not (is_bulk or explicit_high_value):
        return (
            False,
            f"CardSightAI quota in reserve buffer ({q['remaining']} <= {q['reserve_buffer']}); reserved for bulk/high-value calls.",
        )

    return (True, "allowed")


# ==============================================================================
# Source Waterfall Adapters (130point/eBay Sold, eBay Browse OAuth2, CardSightAI, Tier 4 Model)
# ==============================================================================
_AG_MINI_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ("a&g back", '-"a&g back"'),
    ("no number", '-"no number"'),
    ("brooklyn", '-"brooklyn"'),
    ("stained glass", '-"stained glass"'),
    ("wood", '-"wood"'),
    ("metal", '-"metal"'),
    ("glossy", '-"glossy"'),
    ("/25", '-"/25"'),
    ("/50", '-"/50"'),
)


_TRAILING_SPORT_RE = re.compile(
    r"\s+(?:Racing|Baseball|Basketball|Football|Hockey|Soccer)\b\.?$",
    re.IGNORECASE,
)


def _strip_trailing_sport(set_name: str) -> str:
    cleaned = _TRAILING_SPORT_RE.sub("", _clean_str(set_name)).strip()
    return cleaned or _clean_str(set_name)


def deduplicate_subset_prefix(set_name: str, subset_name: str) -> str:
    """
    Delegates to `Core.config.strip_redundant_set_prefix` so valuation queries,
    checklist scraping, and bulk cleanup share one deterministic prefix sanitizer.
    """
    return _cfg.strip_redundant_set_prefix(set_name, subset_name)


def build_cross_check_links(card: Mapping[str, Any]) -> list[dict[str, str]]:
    """Builds deterministic pre-filled search URLs for external comp cross-checking."""
    norm_card = normalize_card_input(card)
    parts: list[str] = []
    if norm_card["Set"]:
        parts.append(_strip_trailing_sport(norm_card["Set"]))
    if norm_card["Player"]:
        parts.append(norm_card["Player"])
    if norm_card["Card_Number"]:
        parts.append(f"#{norm_card['Card_Number'].lstrip('#')}")
    dedup_sub = deduplicate_subset_prefix(norm_card["Set"], norm_card["Subset"])
    if dedup_sub and dedup_sub.lower() not in ("base", "base set"):
        parts.append(dedup_sub)
    pr = extract_print_run_int(norm_card)
    if pr:
        parts.append("1/1" if pr == 1 else f"/{pr}")
    concise_q = " ".join(p for p in parts if p).strip()
    q_enc = quote_plus(concise_q)

    ebay_excl = [
        '-"you pick"',
        '-"complete your set"',
        '-"finish your set"',
        '-"pick your"',
        '-"pick a card"',
        '-"lot"',
        '-"bundle"',
    ]
    def _flag_on(v: Any) -> bool:
        if isinstance(v, bool):
            return v
        return str(v or "").strip().lower() in ("true", "1", "yes", "y")

    is_base_card = (
        (not dedup_sub or dedup_sub.lower() in ("base", "base set"))
        and not _flag_on(norm_card.get("Is_Auto"))
        and not _flag_on(norm_card.get("Is_Relic"))
        and not pr
        and not is_card_graded(norm_card)
    )
    if is_base_card:
        ebay_excl.extend(
            [
                '-"parallel"',
                '-"refractor"',
                '-"foil"',
                '-"auto"',
                '-"autograph"',
                '-"relic"',
                '-"/25"',
                '-"/50"',
                '-"/99"',
                '-"/10"',
                '-"/5"',
                '-"1/1"',
                '-"PSA"',
                '-"BGS"',
                '-"SGC"',
                '-"CGC"',
            ]
        )
    ebay_q = " ".join([concise_q, *ebay_excl]).strip()
    ebay_q_enc = quote_plus(ebay_q)
    return [
        {
            "id": "130point",
            "label": "130point",
            "url": "https://130point.com/sales/",
            "query": concise_q,
            "cross_check_query": concise_q,
        },
        {
            "id": "ebay_sold",
            "label": "eBay Sold",
            "url": f"https://www.ebay.com/sch/i.html?_nkw={ebay_q_enc}&_sacat=212&LH_Sold=1&LH_Complete=1&rt=nc&_sop=13",
            "query": ebay_q,
        },
        {
            "id": "ebay_active",
            "label": "eBay Active",
            "url": f"https://www.ebay.com/sch/i.html?_nkw={ebay_q_enc}&_sacat=212&LH_BIN=1&rt=nc&_sop=15",
            "query": ebay_q,
        },
        {"id": "comc", "label": "COMC", "url": f"https://www.comc.com/Cards,sr,i100,={q_enc}", "query": concise_q},
        {"id": "card_ladder", "label": "Card Ladder", "url": f"https://www.cardladder.com/sales-history?q={q_enc}", "query": concise_q},
        {"id": "sportscardspro", "label": "SportsCardsPro", "url": f"https://www.sportscardspro.com/search-products?q={q_enc}&type=prices", "query": concise_q},
    ]


def invalidate_stack_cache_key(stack_key: str, *, db_path: Optional[Path | str] = None) -> bool:
    """Deletes stale stack & active-market cache entries for `stack_key` using WAL retry safety."""
    sk = _clean_str(stack_key)
    if not sk:
        return False
    target_db = get_valuation_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return False
    removed = False

    def _delete_rows() -> None:
        nonlocal removed
        with _connect_sqlite(target_db) as conn:
            cur1 = conn.execute("DELETE FROM valuation_stack_cache WHERE stack_key = ?", (sk,))
            cur2 = conn.execute("DELETE FROM ebay_active_market_cache WHERE cache_key = ?", (f"ebay_browse|{sk}",))
            removed = bool((cur1.rowcount or 0) + (cur2.rowcount or 0))

    try:
        _run_sqlite_write_with_retry(_delete_rows)
    except Exception:
        return False
    return removed


def build_negative_keywords(
    card: Mapping[str, Any],
    checklist_subsets: Optional[Sequence[str]] = None,
    *,
    for_ebay_browse: bool = False,
) -> list[str]:
    """
    Builds automatic negative search filter tokens (`-"..."`) to block SSP/college
    contamination in both sold and eBay Browse active queries without excluding
    attributes that belong to the target card itself.
    """
    norm_card = normalize_card_input(card)
    set_low = norm_card["Set"].lower()
    sub_low = norm_card["Subset"].lower()
    attr_low = norm_card["Attributes"].lower()
    pr_low = norm_card["Print_Run"].lower()
    target_blob = f" {set_low} {sub_low} {attr_low} {pr_low} "

    negatives: list[str] = []
    seen: set[str] = set()

    def _add_neg(token: str) -> None:
        tok = str(token or "").strip()
        if tok and tok.lower() not in seen:
            seen.add(tok.lower())
            negatives.append(tok)

    # 1. Allen & Ginter Minis: exclude SSP mini variants unless target matches them
    if ("allen" in set_low and "ginter" in set_low) or "a&g" in set_low:
        if "mini" in target_blob:
            target_norm = re.sub(r"[-_]+", " ", target_blob)
            for key_phrase, flag_tok in _AG_MINI_EXCLUSIONS:
                if key_phrase not in target_norm:
                    _add_neg(flag_tok)

    # 2. Flagship Prizm / Chrome / Optic / Select / Bowman: block Draft Picks & Collegiate
    is_flagship_chrome = any(
        kw in set_low for kw in ("prizm", "chrome", "optic", "select", "bowman", "mosaic", "finest")
    )
    if is_flagship_chrome:
        if "draft picks" not in set_low and "draft" not in set_low:
            _add_neg('-"draft picks"')
        if "collegiate" not in set_low and "college" not in set_low:
            _add_neg('-"collegiate"')

    # 3. Rip card mutual exclusion
    if norm_card["Is_Rip_Card"]:
        if norm_card["Rip_Status"] == "Unripped":
            _add_neg('-"ripped"')
        elif norm_card["Rip_Status"] == "Ripped":
            _add_neg('-"unripped"')

    # 4. Checklist sibling SSP exclusions when checklist_subsets is provided
    for raw_sub in checklist_subsets or ():
        s_clean = _clean_str(raw_sub)
        s_low = s_clean.lower()
        if not s_low or s_low in target_blob:
            continue
        if any(ssp in s_low for ssp in ("no number", "brooklyn", "stained glass", "wood", "metal", "glossy", "superfractor", "printing plate", "red ink", "golden mirror")):
            _add_neg(f'-"{s_clean}"')

    if for_ebay_browse:
        for junk_tok in ('-"you pick"', '-"complete your set"', '-"pick your"'):
            _add_neg(junk_tok)

    return negatives


def build_comp_search_query(
    card: Mapping[str, Any],
    *,
    include_negatives: bool = True,
    checklist_subsets: Optional[Sequence[str]] = None,
    for_ebay_browse: bool = False,
) -> str:
    norm_card = normalize_card_input(card)
    parts: list[str] = []
    if norm_card["Set"]:
        parts.append(_strip_trailing_sport(norm_card["Set"]))
    if norm_card["Player"]:
        parts.append(norm_card["Player"])
    if norm_card["Card_Number"]:
        parts.append(f"#{norm_card['Card_Number'].lstrip('#')}")
    subset = deduplicate_subset_prefix(norm_card["Set"], norm_card["Subset"])
    if subset and subset.lower() not in ("base", "base set"):
        parts.append(subset)
    pr = extract_print_run_int(norm_card)
    if pr:
        parts.append("1/1" if pr == 1 else f"/{pr}")
    if norm_card["Is_Rip_Card"] and norm_card["Rip_Status"]:
        parts.append(norm_card["Rip_Status"])
    if is_card_graded(norm_card):
        comp = canonicalize_grading_company(_get_field(norm_card, "Grading_Company"))
        grade = clean_grade_string(_get_field(norm_card, "Graded_Grade"), company=comp)
        if comp and grade:
            parts.append(f"{comp} {grade}")
    if include_negatives:
        parts.extend(
            build_negative_keywords(
                norm_card,
                checklist_subsets=checklist_subsets,
                for_ebay_browse=for_ebay_browse,
            )
        )
    return " ".join(parts).strip()


def _relax_set_and_subset_tokens(norm_card: Mapping[str, Any]) -> dict[str, Any]:
    """Normalizes TCDB set/subset/card# strings for progressive query relaxation."""
    raw_set = _clean_str(norm_card.get("Set"))
    cleaned_set = _strip_trailing_sport(raw_set)
    cleaned_set = re.sub(r"\s*&\s*", " ", cleaned_set)
    cleaned_set = re.sub(r"\s+", " ", cleaned_set).strip()

    f1_set = cleaned_set
    if re.search(r"\bFormula\s+1\b", cleaned_set, re.IGNORECASE):
        f1_set = re.sub(r"\bFormula\s+1\b", "F1", cleaned_set, flags=re.IGNORECASE)
    elif re.search(r"\bF1\b", cleaned_set, re.IGNORECASE):
        f1_set = re.sub(r"\bF1\b", "Formula 1", cleaned_set, flags=re.IGNORECASE)

    raw_num = _clean_str(norm_card.get("Card_Number") or norm_card.get("Card Number")).lstrip("#").strip()
    raw_sub = deduplicate_subset_prefix(raw_set, _clean_str(norm_card.get("Subset") or norm_card.get("Subset_Parallel")))
    is_base = not raw_sub or raw_sub.lower() in ("base", "base set")
    clean_sub = "" if is_base else re.sub(r"\s+", " ", re.sub(r"\s*&\s*", " ", raw_sub)).strip()

    compact_sub = ""
    if clean_sub:
        sub_words = clean_sub.split()
        if len(sub_words) >= 3:
            kept = [
                w
                for w in sub_words
                if w.lower() not in ("refractor", "parallel", "foil", "prizm", "prism", "flag", "edition", "insert")
            ]
            compact_sub = " ".join(kept[:2]) if kept else " ".join(sub_words[:2])
        else:
            compact_sub = clean_sub

    return {
        "cleaned_set": cleaned_set or raw_set,
        "f1_set": f1_set or cleaned_set or raw_set,
        "bare_num": raw_num,
        "clean_sub": clean_sub,
        "compact_sub": compact_sub,
    }


def build_relaxed_comp_search_queries(
    card: Mapping[str, Any],
    *,
    include_negatives: bool = True,
    checklist_subsets: Optional[Sequence[str]] = None,
    for_ebay_browse: bool = False,
) -> list[str]:
    """
    Generates up to 3 progressively relaxed search queries when the strict Stage-0 query
    returns `raw=0` or `accepted=0` (e.g., TCDB trailing sport suffixes, `#` prefixes,
    `&` punctuation, `Formula 1` <-> `F1`, or long multi-word subset titles).
    Downstream `filter_and_trim_comps()` still strictly vets every returned candidate.
    """
    norm_card = normalize_card_input(card)
    strict_q = build_comp_search_query(
        norm_card,
        include_negatives=include_negatives,
        checklist_subsets=checklist_subsets,
        for_ebay_browse=for_ebay_browse,
    )
    toks = _relax_set_and_subset_tokens(norm_card)
    player = _clean_str(norm_card.get("Player"))
    pr = extract_print_run_int(norm_card)
    pr_tok = ("1/1" if pr == 1 else f"/{pr}") if pr else ""

    grade_tok = ""
    if is_card_graded(norm_card):
        comp = canonicalize_grading_company(_get_field(norm_card, "Grading_Company"))
        grade = clean_grade_string(_get_field(norm_card, "Graded_Grade"), company=comp)
        if comp and grade:
            grade_tok = f"{comp} {grade}"

    neg_all = (
        build_negative_keywords(
            norm_card,
            checklist_subsets=checklist_subsets,
            for_ebay_browse=for_ebay_browse,
        )
        if include_negatives
        else []
    )
    core_negs = [n for n in neg_all if n in ("-lot", "-reprint", "-digital", "-break", "-box", "-pack")]

    def _join(parts_in: list[str]) -> str:
        return " ".join(p for p in parts_in if p).strip()

    stage1 = _join([toks["cleaned_set"], player, toks["bare_num"], toks["clean_sub"], pr_tok, grade_tok, *neg_all])
    stage2_set = toks["f1_set"] if toks["f1_set"] != toks["cleaned_set"] else toks["cleaned_set"]
    stage2 = _join([stage2_set, player, toks["bare_num"], toks["compact_sub"], pr_tok, grade_tok, *core_negs])
    stage3 = _join([toks["f1_set"], player, toks["bare_num"], pr_tok, grade_tok, *core_negs])

    out: list[str] = []
    seen = {strict_q}
    for cand in (stage1, stage2, stage3):
        if cand and cand not in seen:
            seen.add(cand)
            out.append(cand)
        if len(out) >= 3:
            break
    return out


def _parse_sold_html_snippets(raw_html: str) -> list[dict[str, Any]]:
    """Extracts listing title, pure item price, shipping price, sale date, and URL from 130point / eBay sold HTML."""
    if not raw_html:
        return []
    listings: list[dict[str, Any]] = []
    # 1. Try 130point table rows (`<tr ...>...</tr>`) or eBay `s-item` blocks
    blocks = re.findall(
        r"(<li[^>]*class=[\"'][^\"']*s-item[^\"']*[\"'][\s\S]*?</li>|<tr[^>]*>[\s\S]*?</tr>)",
        raw_html,
        flags=re.IGNORECASE,
    )
    for blk in blocks:
        t_m = re.search(
            r"(?:class=[\"'][^\"']*s-item__title[^\"']*[\"'][^>]*>|<a[^>]*href=[\"']https?://(?:www\.)?ebay\.com/itm/[^\"']+[\"'][^>]*>)([\s\S]*?)</(?:div|span|h3|a)>",
            blk,
            re.I,
        )
        if not t_m:
            continue
        title = re.sub(r"<[^>]+>", " ", html.unescape(t_m.group(1)))
        title = re.sub(r"\s+", " ", title).replace("Shop on eBay", "").strip()
        if not title or title.lower() == "shop on ebay":
            continue

        # Prefer accepted best offer price if 130point annotates it, else sold item price
        bo_m = re.search(r"(?:Best\s+Offer\s+Accepted|Accepted\s+Offer|Sale\s+Price)[^$0-9]{0,30}\$\s*([0-9,]+(?:\.[0-9]{2})?)", blk, re.I)
        pr_m = bo_m or re.search(r"\$\s*([0-9,]+(?:\.[0-9]{2})?)", blk)
        if not pr_m:
            continue
        item_price = _to_float(pr_m.group(1), 0.0)
        if item_price <= 0.0:
            continue

        ship_m = re.search(r"\+\s*\$\s*([0-9,]+(?:\.[0-9]{2})?)\s*(?:shipping|delivery|postage)", blk, re.I)
        ship_price = _to_float(ship_m.group(1), 0.0) if ship_m else 0.0

        url_m = re.search(r"href=[\"'](https?://(?:www\.)?ebay\.com/itm/[^\"'?]+)", blk, re.I)
        date_m = re.search(r"(?:Sold|Date)[:\s]*([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4}|\d{4}-\d{2}-\d{2})", blk, re.I)

        listings.append(
            {
                "title": title,
                "item_price": item_price,
                "shipping_price": ship_price,
                "sale_date": date_m.group(1) if date_m else "",
                "url": url_m.group(1) if url_m else "",
            }
        )
    return listings


def _select_proxy_dict() -> Optional[dict[str, str]]:
    global _PROXY_ROTATION_IDX
    try:
        from Core.proxy_manager import (
            is_direct_proxy,
            load_proxy_rotation_settings,
            normalize_proxy_url,
            select_best_available_proxy,
        )

        settings = load_proxy_rotation_settings()
        pool = settings.get("scraper_proxy_pool") or []
        include_direct = bool(settings.get("include_direct_in_rotation", True))
        with _PROXY_ROTATION_LOCK:
            pref_idx = _PROXY_ROTATION_IDX
            _PROXY_ROTATION_IDX += 1
        chosen = select_best_available_proxy(
            pool,
            preferred_index=pref_idx,
            require_images=False,
            include_direct=include_direct,
        )
        if isinstance(chosen, Mapping):
            if not chosen.get("has_selection") or bool(chosen.get("selected_is_direct")):
                return None
            chosen_url = str(chosen.get("selected_proxy") or "").strip()
        elif isinstance(chosen, str):
            chosen_url = chosen.strip()
        else:
            return None
        if not chosen_url or is_direct_proxy(chosen_url):
            return None
        norm_url = normalize_proxy_url(chosen_url)
        if norm_url:
            return {"http": norm_url, "https": norm_url}
    except Exception:
        try:
            from Core.proxy_manager import is_direct_proxy, normalize_proxy_url

            settings = _cfg.load_scraper_settings()
            pool = settings.get("scraper_proxy_pool") or []
            if pool:
                first = str(pool[0]).strip()
                if first and not is_direct_proxy(first):
                    norm_first = normalize_proxy_url(first)
                    if norm_first:
                        return {"http": norm_first, "https": norm_first}
                    if first.startswith(("http://", "https://", "socks")):
                        return {"http": first, "https": first}
        except Exception:
            pass
    return None


def _is_isolated_no_network_mode(transport: Optional[Callable[..., Any]]) -> bool:
    """Blocks live external HTTP requests when running inside an isolated test vault without a mock transport or monkeypatched requests."""
    if transport is not None:
        return False
    if not str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        return False
    return (requests.get is _ORIG_REQUESTS_GET) and (requests.post is _ORIG_REQUESTS_POST)


def _log_valuation_event(
    message: str,
    *,
    level: str = "INFO",
    extra: Optional[Mapping[str, Any]] = None,
) -> None:
    """Logs scrubbed Tier 1/2/3 valuation diagnostics to `master.log` without touching live logs during isolated tests."""
    try:
        from Core.master_logger import log_master_event

        safe_msg = _vault.scrub_secrets_from_text(str(message))
        logs_root: Optional[Path] = None
        test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
        if test_vault_env and not _cfg._is_temp_override_path(_cfg.get_live_base_dir()):
            logs_root = Path(test_vault_env) / "logs"
        log_master_event(
            "VALUATION",
            safe_msg,
            level=level,
            extra=dict(extra) if extra else None,
            source="valuation_engine",
            logs_root=logs_root,
        )
    except Exception:
        pass


_TIER1_CIRCUIT_LOCK = threading.Lock()
_TIER1_CIRCUIT_THRESHOLD = 3
_TIER1_CIRCUIT_COOLDOWN_S = 600.0
_TIER1_CIRCUIT_STATE: dict[str, dict[str, Any]] = {
    "130point": {"consecutive_blocks": 0, "cooldown_until": 0.0, "last_reason": ""},
    "ebay_sold": {"consecutive_blocks": 0, "cooldown_until": 0.0, "last_reason": ""},
}


def reset_tier1_circuit_breakers() -> None:
    """Resets Tier-1 per-batch 403 circuit breakers (intended for tests and post-CF-clearance)."""
    with _TIER1_CIRCUIT_LOCK:
        for src_k in ("130point", "ebay_sold"):
            _TIER1_CIRCUIT_STATE[src_k] = {
                "consecutive_blocks": 0,
                "cooldown_until": 0.0,
                "last_reason": "",
            }


def get_tier1_circuit_status() -> dict[str, dict[str, Any]]:
    now_ep = time.time()
    out: dict[str, dict[str, Any]] = {}
    with _TIER1_CIRCUIT_LOCK:
        for src_k, st in _TIER1_CIRCUIT_STATE.items():
            cd_until = float(st.get("cooldown_until") or 0.0)
            out[src_k] = {
                "consecutive_blocks": int(st.get("consecutive_blocks") or 0),
                "cooldown_active": cd_until > now_ep,
                "cooldown_remaining_s": max(0, int(round(cd_until - now_ep))) if cd_until > now_ep else 0,
                "last_reason": str(st.get("last_reason") or ""),
            }
    return out


def _record_tier1_block(source_key: str, reason: str) -> bool:
    """Records a consecutive block; returns True if the 10-minute cooldown just opened."""
    with _TIER1_CIRCUIT_LOCK:
        st = _TIER1_CIRCUIT_STATE.setdefault(
            source_key, {"consecutive_blocks": 0, "cooldown_until": 0.0, "last_reason": ""}
        )
        st["consecutive_blocks"] = int(st.get("consecutive_blocks") or 0) + 1
        st["last_reason"] = str(reason or "")
        if st["consecutive_blocks"] >= _TIER1_CIRCUIT_THRESHOLD:
            st["cooldown_until"] = time.time() + _TIER1_CIRCUIT_COOLDOWN_S
            return True
    return False


def _record_tier1_success(source_key: str) -> None:
    with _TIER1_CIRCUIT_LOCK:
        _TIER1_CIRCUIT_STATE[source_key] = {
            "consecutive_blocks": 0,
            "cooldown_until": 0.0,
            "last_reason": "",
        }


def _is_tier1_in_cooldown(source_key: str) -> tuple[bool, str]:
    now_ep = time.time()
    with _TIER1_CIRCUIT_LOCK:
        st = _TIER1_CIRCUIT_STATE.get(source_key) or {}
        if float(st.get("cooldown_until") or 0.0) > now_ep:
            return True, str(st.get("last_reason") or f"{source_key} cooldown")
    return False, ""


def get_130point_cf_cookie_path(cookie_path: Optional[Path | str] = None) -> Path:
    from Core.cf_clearance_manager import get_cf_cookie_path

    return get_cf_cookie_path("130point.com", cookie_path=cookie_path)


def load_130point_cf_cookies(cookie_path: Optional[Path | str] = None) -> dict[str, Any]:
    from Core.cf_clearance_manager import load_cf_cookies

    res = load_cf_cookies("130point.com", cookie_path=cookie_path)
    return {
        "cookies": dict(res.get("cookies") or {}),
        "user_agent": str(res.get("user_agent") or ""),
        "saved_at_utc": str(res.get("saved_at_utc") or ""),
        "has_cf_clearance": bool(res.get("has_cf_clearance")),
    }


def save_130point_cf_cookies(
    cookies: Mapping[str, Any],
    user_agent: str = "",
    *,
    cookie_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    from Core.cf_clearance_manager import save_cf_cookies

    res = save_cf_cookies("130point.com", cookies, user_agent, cookie_path=cookie_path)
    if res.get("has_cf_clearance"):
        _record_tier1_success("130point")
    return res


def launch_130point_cf_clearance_browser(
    *,
    timeout_seconds: int = 120,
    cookie_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Opens 130point.com/sales/ in SeleniumBase UC mode so the user can clear Cloudflare once,
    then persists `cf_clearance` + `User-Agent` to `Cache/System/cf_cookies_130point.json`.
    """
    try:
        from seleniumbase import SB
        from Core.scraper_engine import build_stealth_browser_chromium_args
    except Exception as exc:
        return {"ok": False, "error": f"Stealth browser unavailable: {exc}"}

    chrome_args = build_stealth_browser_chromium_args()
    profile_dir = Path(_cfg.CACHE_SYSTEM_DIR) / "sb_profile_130point"
    profile_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(15, int(timeout_seconds))
    try:
        with SB(uc=True, headless=False, user_data_dir=str(profile_dir), chromium_arg=chrome_args) as sb:
            sb.open("https://130point.com/sales/")
            captured: dict[str, str] = {}
            ua_val = ""
            while time.monotonic() < deadline:
                try:
                    raw_cookies = sb.driver.get_cookies() or []
                    c_map = {str(c.get("name")): str(c.get("value")) for c in raw_cookies if c.get("name")}
                    if c_map.get("cf_clearance"):
                        captured = c_map
                        try:
                            ua_val = str(sb.driver.execute_script("return navigator.userAgent;") or "")
                        except Exception:
                            ua_val = ""
                        break
                except Exception:
                    pass
                time.sleep(1.0)
            if not captured.get("cf_clearance"):
                return {"ok": False, "error": "Timed out waiting for 130point cf_clearance cookie."}
            res_save = save_130point_cf_cookies(captured, ua_val, cookie_path=cookie_path)
            return {"ok": True, **res_save}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _is_cf_challenge_response(resp: Any, status_code: int) -> bool:
    if status_code not in (403, 503):
        return False
    hdrs = getattr(resp, "headers", None) or {}
    try:
        cf_mit = str(hdrs.get("cf-mitigated") or hdrs.get("CF-Mitigated") or "").strip().lower()
        if "challenge" in cf_mit:
            return True
    except Exception:
        pass
    txt = str(getattr(resp, "text", "") or "")[:4000].lower()
    if any(tok in txt for tok in ("just a moment", "attention required", "challenge-platform", "cf-browser-verification")):
        return True
    return status_code == 403


def _is_ebay_bot_challenge_response(resp: Any, status_code: int) -> bool:
    if status_code in (403, 429):
        return True
    txt = str(getattr(resp, "text", "") or "")[:4000].lower()
    return any(tok in txt for tok in ("pardon our interruption", "splash page", "security measure", "verify yourself"))


def fetch_tier1_sold_listings(
    card: Mapping[str, Any],
    *,
    transport: Optional[Callable[..., Any]] = None,
    allow_relaxation: bool = True,
    provenance_sink: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """
    Tier 1: 130point / eBay Sold completed listings fetcher with `curl_cffi` browser TLS
    impersonation, Direct-first routing (proxy fallback on 403), saved 130point `cf_clearance`
    cookie reuse, 3-strike per-batch 403 circuit breakers, and structured `provenance_sink`.
    """
    if _is_isolated_no_network_mode(transport):
        return []

    norm_card = normalize_card_input(card)
    query_130 = build_comp_search_query(norm_card, include_negatives=False)
    query_ebay = build_comp_search_query(norm_card, include_negatives=True)
    relaxed_130 = build_relaxed_comp_search_queries(norm_card, include_negatives=False) if allow_relaxation else []
    relaxed_ebay = build_relaxed_comp_search_queries(norm_card, include_negatives=True) if allow_relaxation else []
    now_iso = _now_iso()

    def _parse_transport_resp(resp: Any, default_src: str = "130point") -> list[dict[str, Any]]:
        raw_items: list[dict[str, Any]] = []
        if isinstance(resp, list):
            raw_items = [dict(x) for x in resp if isinstance(x, Mapping)]
        elif isinstance(resp, Mapping):
            for k in ("listings", "sales", "items", "results"):
                if isinstance(resp.get(k), list):
                    raw_items = [dict(x) for x in resp[k] if isinstance(x, Mapping)]
                    break
            else:
                if isinstance(resp.get("html"), str):
                    raw_items = _parse_sold_html_snippets(resp["html"])
        for it in raw_items:
            if not _clean_str(it.get("source")):
                it["source"] = default_src
        return raw_items

    def _record_prov(site: str, status_s: Any, queries: list[str], raw_c: int, acc_c: int, vet_c: int, url_s: str, extra: Optional[dict[str, Any]] = None) -> None:
        if provenance_sink is None:
            return
        entry = {
            "site": site,
            "status": str(status_s),
            "queries_used": list(queries),
            "raw_count": int(raw_c),
            "accepted_count": int(acc_c),
            "vetoed_count": int(vet_c),
            "url": url_s,
            "fetched_at": now_iso,
        }
        if extra:
            entry.update(extra)
        provenance_sink.append(entry)

    def _dedup_append(acc_list: list[dict[str, Any]], seen_keys: set[str], items: Sequence[Mapping[str, Any]]) -> None:
        for it in items:
            d_it = dict(it)
            k_it = f"{_clean_str(d_it.get('url'))}|{_clean_str(d_it.get('title')).lower()}|{d_it.get('item_price')}"
            if k_it not in seen_keys:
                seen_keys.add(k_it)
                acc_list.append(d_it)

    if transport is not None:
        t130_queries: list[str] = []
        t130_cands: list[dict[str, Any]] = []
        t130_seen: set[str] = set()
        t130_acc_cnt = 0
        t130_vet_cnt = 0
        for stage_idx, q_try in enumerate([query_130, *relaxed_130]):
            t130_queries.append(q_try)
            req = {
                "source": "130point",
                "method": "POST",
                "url": "https://back.130point.com/sales/",
                "query": q_try,
                "relax_stage": stage_idx,
                "card": norm_card,
                "data": {"query": q_try, "type": "2", "subcat": "-1"},
            }
            parsed = _parse_transport_resp(transport(req), default_src="130point")
            if parsed:
                _dedup_append(t130_cands, t130_seen, parsed)
                s_acc, s_vet = filter_and_trim_comps(norm_card, parsed)
                t130_acc_cnt += len(s_acc)
                t130_vet_cnt += len(s_vet)
                if s_acc:
                    _record_prov("130point", "200", t130_queries, len(t130_cands), t130_acc_cnt, t130_vet_cnt, "https://130point.com/sales/")
                    return t130_cands
        _record_prov("130point", "200" if t130_cands else "0_hits", t130_queries, len(t130_cands), t130_acc_cnt, t130_vet_cnt, "https://130point.com/sales/")
        return t130_cands

    use_monkeypatched_requests = (requests.post is not _ORIG_REQUESTS_POST) or (requests.get is not _ORIG_REQUESTS_GET)
    cf_130_info = load_130point_cf_cookies()
    cf_130_cookies = cf_130_info.get("cookies") or {}
    eff_ua = cf_130_info.get("user_agent") or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    base_headers = {
        "User-Agent": eff_ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
    }

    def _open_session(proxy_dict: Optional[dict[str, str]], cookies_map: Optional[dict[str, str]] = None):
        if not use_monkeypatched_requests and _curl_requests is not None:
            sess = _curl_requests.Session(impersonate="chrome")
            if proxy_dict:
                sess.proxies = proxy_dict
            if cookies_map:
                try:
                    sess.cookies.update(cookies_map)
                except Exception:
                    pass
            return sess, True
        sess_r = requests.Session()
        if proxy_dict:
            sess_r.proxies.update(proxy_dict)
        if cookies_map:
            try:
                sess_r.cookies.update(cookies_map)
            except Exception:
                pass
        return sess_r, False

    def _do_post_130(sess_obj: Any, is_curl: bool, q_try: str, proxy_dict: Optional[dict[str, str]]):
        post_hdrs = {
            **base_headers,
            "Origin": "https://130point.com",
            "Referer": "https://130point.com/sales/",
            "X-Requested-With": "XMLHttpRequest",
        }
        if use_monkeypatched_requests:
            return requests.post(
                "https://back.130point.com/sales/",
                data={"query": q_try, "type": "2", "subcat": "-1"},
                headers=post_hdrs,
                cookies=cf_130_cookies or None,
                proxies=proxy_dict,
                timeout=10.0,
            )
        kw = {"data": {"query": q_try, "type": "2", "subcat": "-1"}, "headers": post_hdrs, "timeout": 12.0}
        if not is_curl and proxy_dict:
            kw["proxies"] = proxy_dict
        return sess_obj.post("https://back.130point.com/sales/", **kw)

    def _do_get_ebay(sess_obj: Any, is_curl: bool, url_s: str, proxy_dict: Optional[dict[str, str]]):
        get_hdrs = {
            **base_headers,
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Upgrade-Insecure-Requests": "1",
        }
        if use_monkeypatched_requests:
            return requests.get(url_s, headers=get_hdrs, proxies=proxy_dict, timeout=10.0)
        kw = {"headers": get_hdrs, "timeout": 12.0}
        if not is_curl and proxy_dict:
            kw["proxies"] = proxy_dict
        return sess_obj.get(url_s, **kw)

    def _pick_primary_tier1_proxies() -> Optional[dict[str, str]]:
        if use_monkeypatched_requests:
            return _select_proxy_dict()
        try:
            from Core.proxy_manager import load_proxy_rotation_settings

            if not bool(load_proxy_rotation_settings().get("include_direct_in_rotation", True)):
                return _select_proxy_dict()
        except Exception:
            pass
        return None

    # 130point loop (Direct residential IP first, curl_cffi TLS + saved cf_clearance cookies, proxy fallback on 403)
    all_130_cands: list[dict[str, Any]] = []
    seen_130: set[str] = set()
    queries_130_used: list[str] = []
    fallback_notes_130: list[str] = []
    last_130_status: Any = 0
    acc_130_cnt = 0
    vet_130_cnt = 0
    cd_130, cd_130_reason = _is_tier1_in_cooldown("130point")
    from Core.cf_clearance_manager import is_domain_skipped as _cf_is_skipped, request_cf_clearance as _cf_request
    if _cf_is_skipped("130point.com"):
        _record_prov(
            "130point",
            "skipped_session (Cloudflare skipped)",
            [query_130],
            0,
            0,
            0,
            "https://130point.com/sales/",
            {"skipped_session": True},
        )
    elif cd_130:
        _record_prov(
            "130point",
            f"{cd_130_reason} [10m cooldown]",
            [query_130],
            0,
            0,
            0,
            "https://130point.com/sales/",
            {"skipped_cooldown": True},
        )
    else:
        primary_proxies = _pick_primary_tier1_proxies()
        sess_130, is_curl_130 = _open_session(primary_proxies, cf_130_cookies)
        transport_130 = "curl_cffi" if is_curl_130 else "requests"
        route_130 = "proxy" if primary_proxies else "direct"
        warmed_130 = False
        cf_prompted_130 = False
        try:
            for stage_idx, q_try in enumerate([query_130, *relaxed_130]):
                queries_130_used.append(q_try)
                try:
                    r = _do_post_130(sess_130, is_curl_130, q_try, primary_proxies)
                    last_130_status = getattr(r, "status_code", 0)
                    if last_130_status == 403 and not use_monkeypatched_requests:
                        if not warmed_130:
                            warmed_130 = True
                            fallback_notes_130.append("cookie_warmup")
                            try:
                                sess_130.get("https://130point.com/sales/", headers=base_headers, timeout=8.0)
                            except Exception:
                                pass
                            r = _do_post_130(sess_130, is_curl_130, q_try, primary_proxies)
                            last_130_status = getattr(r, "status_code", 0)
                        if last_130_status == 403:
                            alt_proxies = _select_proxy_dict()
                            if alt_proxies:
                                route_130 = "proxy_fallback"
                                fallback_notes_130.append("proxy_fallback")
                                alt_sess, alt_curl = _open_session(alt_proxies, cf_130_cookies)
                                try:
                                    r = _do_post_130(alt_sess, alt_curl, q_try, alt_proxies)
                                    last_130_status = getattr(r, "status_code", 0)
                                finally:
                                    try:
                                        alt_sess.close()
                                    except Exception:
                                        pass

                    is_cf_blk = _is_cf_challenge_response(r, last_130_status)
                    if is_cf_blk and not cf_prompted_130:
                        cf_prompted_130 = True
                        cf_res = _cf_request(
                            "130point.com",
                            lane="valuation",
                            reason="130point Cloudflare challenge — complete verification to resume sold comps",
                            target_url="https://130point.com/sales/",
                            existing_saved_at_utc=str(cf_130_info.get("saved_at_utc") or ""),
                        )
                        if cf_res.get("cleared") and isinstance(cf_res.get("cookies"), dict):
                            cf_130_cookies = dict(cf_res["cookies"])
                            if cf_res.get("user_agent"):
                                eff_ua = str(cf_res["user_agent"])
                                base_headers["User-Agent"] = eff_ua
                            try:
                                sess_130.cookies.update(cf_130_cookies)
                            except Exception:
                                pass
                            fallback_notes_130.append("cf_clearance_retry")
                            r = _do_post_130(sess_130, is_curl_130, q_try, primary_proxies)
                            last_130_status = getattr(r, "status_code", 0)
                            is_cf_blk = _is_cf_challenge_response(r, last_130_status)
                        elif cf_res.get("skipped"):
                            status_disp_130 = "403 (Cloudflare skipped for session)"
                            last_130_status = status_disp_130
                            break

                    if is_cf_blk:
                        status_disp_130: Any = "403 (Cloudflare challenge — click Clear 130point CF)"
                        _record_tier1_block("130point", status_disp_130)
                        last_130_status = status_disp_130
                    elif last_130_status == 200:
                        _record_tier1_success("130point")

                    parsed = _parse_sold_html_snippets(r.text) if (last_130_status == 200 and getattr(r, "text", "")) else []
                    for it in parsed:
                        it.setdefault("source", "130point")
                    s_acc, s_vet = filter_and_trim_comps(norm_card, parsed) if parsed else ([], [])
                    acc_130_cnt += len(s_acc)
                    vet_130_cnt += len(s_vet)
                    _dedup_append(all_130_cands, seen_130, parsed)
                    _log_valuation_event(
                        f"Tier1 130point POST transport={transport_130} route={route_130} cf_cookie={bool(cf_130_cookies.get('cf_clearance'))} "
                        f"status={last_130_status} raw_candidates={len(parsed)} accepted={len(s_acc)} vetoed={len(s_vet)} relax_stage={stage_idx} query={q_try!r}",
                        level="INFO" if last_130_status == 200 else "WARN",
                    )
                    if s_acc:
                        _record_prov(
                            "130point",
                            last_130_status,
                            queries_130_used,
                            len(all_130_cands),
                            acc_130_cnt,
                            vet_130_cnt,
                            "https://130point.com/sales/",
                            {
                                "transport": transport_130,
                                "route": route_130,
                                **({"fallback_attempts": fallback_notes_130} if fallback_notes_130 else {}),
                            },
                        )
                        return all_130_cands
                    if last_130_status != 200:
                        break
                except Exception as exc:
                    last_130_status = f"error:{type(exc).__name__}"
                    _log_valuation_event(
                        f"Tier1 130point POST transport={transport_130} route={route_130} error={type(exc).__name__}: {exc} relax_stage={stage_idx} query={q_try!r}",
                        level="WARN",
                    )
                    break
        finally:
            try:
                sess_130.close()
            except Exception:
                pass

        _record_prov(
            "130point",
            last_130_status,
            queries_130_used,
            len(all_130_cands),
            acc_130_cnt,
            vet_130_cnt,
            "https://130point.com/sales/",
            {
                "transport": transport_130,
                "route": route_130,
                **({"fallback_attempts": fallback_notes_130} if fallback_notes_130 else {}),
            },
        )

    # eBay Sold loop (Direct residential IP first, curl_cffi TLS, proxy fallback on 403, 3-strike circuit breaker)
    all_ebay_cands: list[dict[str, Any]] = []
    seen_ebay: set[str] = set()
    queries_ebay_used: list[str] = []
    fallback_notes_ebay: list[str] = []
    last_ebay_status: Any = 0
    acc_ebay_cnt = 0
    vet_ebay_cnt = 0
    cd_eb, cd_eb_reason = _is_tier1_in_cooldown("ebay_sold")
    if cd_eb:
        _record_prov(
            "eBay Sold",
            f"{cd_eb_reason} [10m cooldown]",
            [query_ebay],
            0,
            0,
            0,
            f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(query_ebay)}&_sacat=212&LH_Sold=1&LH_Complete=1&rt=nc&_sop=13",
            {"skipped_cooldown": True},
        )
        return all_130_cands

    primary_eb_proxies = _pick_primary_tier1_proxies()
    sess_eb, is_curl_eb = _open_session(primary_eb_proxies)
    transport_eb = "curl_cffi" if is_curl_eb else "requests"
    route_eb = "proxy" if primary_eb_proxies else "direct"
    try:
        for stage_idx, q_try in enumerate([query_ebay, *relaxed_ebay]):
            queries_ebay_used.append(q_try)
            ebay_url = f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(q_try)}&_sacat=212&LH_Sold=1&LH_Complete=1&rt=nc&_sop=13&_ipg=60"
            try:
                r2 = _do_get_ebay(sess_eb, is_curl_eb, ebay_url, primary_eb_proxies)
                last_ebay_status = getattr(r2, "status_code", 0)
                if last_ebay_status == 403 and not use_monkeypatched_requests:
                    alt_proxies = _select_proxy_dict()
                    if alt_proxies:
                        route_eb = "proxy_fallback"
                        fallback_notes_ebay.append("proxy_fallback")
                        alt_sess, alt_curl = _open_session(alt_proxies)
                        try:
                            r2 = _do_get_ebay(alt_sess, alt_curl, ebay_url, alt_proxies)
                            last_ebay_status = getattr(r2, "status_code", 0)
                        finally:
                            try:
                                alt_sess.close()
                            except Exception:
                                pass

                is_eb_bot = _is_ebay_bot_challenge_response(r2, last_ebay_status)
                if is_eb_bot:
                    status_disp_eb: Any = "403 (eBay bot challenge)"
                    _record_tier1_block("ebay_sold", status_disp_eb)
                    last_ebay_status = status_disp_eb
                    parsed_ebay = []
                else:
                    if last_ebay_status == 200:
                        _record_tier1_success("ebay_sold")
                    parsed_ebay = _parse_sold_html_snippets(r2.text) if (last_ebay_status == 200 and getattr(r2, "text", "")) else []

                for it in parsed_ebay:
                    it.setdefault("source", "ebay_sold")
                s_acc, s_vet = filter_and_trim_comps(norm_card, parsed_ebay) if parsed_ebay else ([], [])
                acc_ebay_cnt += len(s_acc)
                vet_ebay_cnt += len(s_vet)
                _dedup_append(all_ebay_cands, seen_ebay, parsed_ebay)
                _log_valuation_event(
                    f"Tier1 eBay Sold GET transport={transport_eb} route={route_eb} status={last_ebay_status} "
                    f"raw_candidates={len(parsed_ebay)} accepted={len(s_acc)} vetoed={len(s_vet)} relax_stage={stage_idx} query={q_try!r}",
                    level="INFO" if last_ebay_status == 200 else "WARN",
                )
                if s_acc:
                    _record_prov(
                        "eBay Sold",
                        last_ebay_status,
                        queries_ebay_used,
                        len(all_ebay_cands),
                        acc_ebay_cnt,
                        vet_ebay_cnt,
                        ebay_url,
                        {
                            "transport": transport_eb,
                            "route": route_eb,
                            **({"fallback_attempts": fallback_notes_ebay} if fallback_notes_ebay else {}),
                        },
                    )
                    return all_ebay_cands
                if last_ebay_status != 200:
                    break
            except Exception as exc:
                last_ebay_status = f"error:{type(exc).__name__}"
                _log_valuation_event(
                    f"Tier1 eBay Sold GET transport={transport_eb} route={route_eb} error={type(exc).__name__}: {exc} relax_stage={stage_idx} query={q_try!r}",
                    level="WARN",
                )
                break
    finally:
        try:
            sess_eb.close()
        except Exception:
            pass

    _record_prov(
        "eBay Sold",
        last_ebay_status,
        queries_ebay_used,
        len(all_ebay_cands),
        acc_ebay_cnt,
        vet_ebay_cnt,
        f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(query_ebay)}&_sacat=212&LH_Sold=1&LH_Complete=1&rt=nc&_sop=13&_ipg=60",
        {
            "transport": transport_eb,
            "route": route_eb,
            **({"fallback_attempts": fallback_notes_ebay} if fallback_notes_ebay else {}),
        },
    )
    return all_130_cands + all_ebay_cands


def fetch_tier2_ebay_browse_floor(
    card: Mapping[str, Any],
    *,
    transport: Optional[Callable[..., Any]] = None,
    checklist_subsets: Optional[Sequence[str]] = None,
    allow_relaxation: bool = True,
    provenance_sink: Optional[list[dict[str, Any]]] = None,
    is_background: bool = False,
    safety_reserve: Optional[int] = None,
) -> dict[str, Any]:
    """
    Tier 2: Official eBay Browse API (`OAuth2 client_credentials`) active BIN floor,
    supply count, accepted active listings (`active_listings`), AND preserved `vetoed_listings`
    with progressive query relaxation whenever `accepted == 0`.
    """
    cid = _vault.get_secret("EBAY_CLIENT_ID")
    csec = _vault.get_secret("EBAY_CLIENT_SECRET")
    if not cid or not csec:
        return {"configured": False, "active_bin_floor": None, "active_bin_count": 0, "active_listings": [], "vetoed_listings": []}
    if _is_isolated_no_network_mode(transport):
        return {"configured": True, "active_bin_floor": None, "active_bin_count": 0, "active_listings": [], "vetoed_listings": []}

    strict_query = build_comp_search_query(
        card,
        include_negatives=True,
        checklist_subsets=checklist_subsets,
        for_ebay_browse=True,
    )
    norm_card = normalize_card_input(card)
    now_iso = _now_iso()

    if transport is None:
        blk, blk_reason, _ = _market_engine.is_ebay_browse_quota_blocked(
            is_background=is_background,
            reserve=safety_reserve,
        )
        if blk:
            _log_valuation_event(f"Tier2 eBay Browse skipped: {blk_reason}", level="WARN")
            if provenance_sink is not None:
                provenance_sink.append({
                    "site": "eBay Browse Active",
                    "status": blk_reason,
                    "http_status": 429,
                    "error_detail": blk_reason,
                    "quota_exhausted": True,
                    "queries_used": [strict_query],
                    "raw_count": 0,
                    "accepted_count": 0,
                    "vetoed_count": 0,
                    "url": f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(strict_query)}&_sacat=212&LH_BIN=1&rt=nc&_sop=15",
                    "fetched_at": now_iso,
                })
            return {
                "configured": True,
                "active_bin_floor": None,
                "active_bin_count": 0,
                "active_listings": [],
                "vetoed_listings": [],
                "quota_exhausted": True,
                "error_detail": blk_reason,
            }

    queries_to_try = [strict_query]
    if allow_relaxation:
        queries_to_try.extend(
            build_relaxed_comp_search_queries(
                card,
                include_negatives=True,
                checklist_subsets=checklist_subsets,
                for_ebay_browse=True,
            )
        )

    http_status: Any = 200
    status_disp: str = "200"
    error_detail: Optional[str] = None
    auth_error = False
    quota_exhausted = False
    accepted: list[dict[str, Any]] = []
    all_vetoed: list[dict[str, Any]] = []
    seen_vetoed: set[str] = set()
    queries_used: list[str] = []
    total_raw = 0
    used_query = strict_query
    used_stage = 0

    def _normalize_transport_items(resp: Any) -> tuple[list[dict[str, Any]], Any]:
        st_code = 200
        items = []
        if isinstance(resp, Mapping):
            if resp.get("status_code") is not None:
                st_code = resp.get("status_code")
            items = resp.get("itemSummaries") or resp.get("items") or resp.get("listings") or []
        elif isinstance(resp, list):
            items = resp
        cands: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, Mapping):
                continue
            p_val = it.get("item_price")
            if p_val is None and isinstance(it.get("price"), Mapping):
                p_val = it["price"].get("value")
            elif p_val is None:
                p_val = it.get("price")
            ship_val = _market_engine.extract_ebay_item_shipping_cost(it)
            cands.append(
                {
                    "title": it.get("title", ""),
                    "item_price": p_val,
                    "shipping_price": ship_val,
                    "url": it.get("itemWebUrl") or it.get("url") or "",
                    "source": _clean_str(it.get("source")) or "ebay_browse",
                    "qty": int(it.get("qty") or 1),
                    "fetched_at": now_iso,
                }
            )
        return cands, st_code

    for stage_idx, q_try in enumerate(queries_to_try):
        used_query = q_try
        used_stage = stage_idx
        queries_used.append(q_try)
        stage_cands: list[dict[str, Any]] = []
        if transport is not None:
            resp = transport(
                {
                    "source": "ebay_browse",
                    "method": "GET",
                    "url": _market_engine.EBAY_BROWSE_SEARCH_URL,
                    "query": q_try,
                    "relax_stage": stage_idx,
                    "card": norm_card,
                }
            )
            stage_cands, http_status = _normalize_transport_items(resp)
            status_disp = str(http_status)
            if str(http_status) == "429":
                quota_exhausted = True
                q_429 = _market_engine.record_ebay_browse_429()
                error_detail = q_429["reason"]
                status_disp = error_detail
                break
            if str(http_status) == "401":
                auth_error = True
                error_detail = "401 (OAuth/API Key Invalid — check Settings -> API Keys)"
                status_disp = error_detail
                break
        else:
            br = _market_engine.search_ebay_browse_active(
                q_try,
                limit=50,
                sort="price",
                is_background=is_background,
                safety_reserve=safety_reserve,
            )
            http_status = br.get("status_code") if br.get("status_code") is not None else (200 if br.get("ok") else 0)
            error_detail = br.get("error_detail") or br.get("error")
            auth_error = bool(br.get("auth_error") or http_status == 401)
            quota_exhausted = bool(br.get("quota_exhausted") or http_status == 429)
            status_disp = str(error_detail or http_status) if not br.get("ok") else "200"
            if not br.get("ok"):
                _log_valuation_event(
                    f"Tier2 eBay Browse status={status_disp} raw=0 accepted=0 vetoed=0 relax_stage={stage_idx} error={error_detail or 'failed'}",
                    level="WARN",
                )
                break
            stage_cands = [
                {
                    "title": it.get("title", ""),
                    "item_price": it.get("item_price"),
                    "shipping_price": it.get("shipping_price", 0.0),
                    "url": it.get("url", ""),
                    "source": _clean_str(it.get("source")) or "ebay_browse",
                    "qty": int(it.get("qty") or 1),
                    "fetched_at": now_iso,
                }
                for it in (br.get("items") or [])
            ]
            # If price-sorted top 50 returned raw>0 but 0 accepted, try relevance sort once on Stage 0
            if stage_cands:
                s_acc_chk, _ = filter_and_trim_comps(card, stage_cands)
                if not s_acc_chk and stage_idx == 0:
                    br_rel = _market_engine.search_ebay_browse_active(
                        q_try,
                        limit=50,
                        sort="",
                        is_background=is_background,
                        safety_reserve=safety_reserve,
                    )
                    if br_rel.get("ok") and br_rel.get("items"):
                        stage_cands.extend(
                            {
                                "title": it.get("title", ""),
                                "item_price": it.get("item_price"),
                                "shipping_price": it.get("shipping_price", 0.0),
                                "url": it.get("url", ""),
                                "source": _clean_str(it.get("source")) or "ebay_browse",
                                "qty": int(it.get("qty") or 1),
                                "fetched_at": now_iso,
                            }
                            for it in (br_rel.get("items") or [])
                        )

        total_raw += len(stage_cands)
        if stage_cands:
            stage_acc, stage_vet = filter_and_trim_comps(card, stage_cands)
            for v in stage_vet:
                v_copy = dict(v)
                v_copy["bucket"] = "active"
                v_copy["fetched_at"] = now_iso
                v_copy["listing_fingerprint"] = _valuation_store.make_listing_fingerprint(v_copy)
                if v_copy["listing_fingerprint"] not in seen_vetoed:
                    seen_vetoed.add(v_copy["listing_fingerprint"])
                    all_vetoed.append(v_copy)
            if stage_acc:
                accepted = stage_acc
                break

    _log_valuation_event(
        f"Tier2 eBay Browse status={status_disp} raw={total_raw} accepted={len(accepted)} vetoed={len(all_vetoed)} relax_stage={used_stage} query={used_query!r}",
        level="INFO" if (accepted or (total_raw == 0 and not error_detail)) else "WARN",
    )
    if provenance_sink is not None:
        prov_entry: dict[str, Any] = {
            "site": "eBay Browse Active",
            "status": status_disp,
            "http_status": http_status,
            "queries_used": queries_used,
            "raw_count": int(total_raw),
            "accepted_count": int(len(accepted)),
            "vetoed_count": int(len(all_vetoed)),
            "url": f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(strict_query)}&_sacat=212&LH_BIN=1&rt=nc&_sop=15",
            "fetched_at": now_iso,
        }
        if error_detail:
            prov_entry["error_detail"] = error_detail
        if auth_error:
            prov_entry["auth_error"] = True
        if quota_exhausted:
            prov_entry["quota_exhausted"] = True
        provenance_sink.append(prov_entry)

    if not accepted:
        return {
            "configured": True,
            "active_bin_floor": None,
            "active_bin_count": 0,
            "active_listings": [],
            "vetoed_listings": all_vetoed,
            "http_status": http_status,
            "error_detail": error_detail,
            "auth_error": auth_error,
            "quota_exhausted": quota_exhausted,
        }
    active_listings = [
        {
            **c,
            "source": _clean_str(c.get("source")) or "ebay_browse",
            "fetched_at": now_iso,
            "total_price": round(float(c["item_price"]) + float(c.get("shipping_price") or 0.0), 2),
        }
        for c in accepted
    ]
    floor_val = round(min(it["total_price"] for it in active_listings), 2)
    return {
        "configured": True,
        "active_bin_floor": floor_val,
        "active_bin_count": len(active_listings),
        "active_listings": active_listings,
        "vetoed_listings": all_vetoed,
        "http_status": http_status,
        "error_detail": None,
        "auth_error": False,
        "quota_exhausted": False,
    }


def _normalize_auction_venue_items(
    raw_payload: Any,
    *,
    venue: str,
    buyers_premium_included: bool = True,
) -> list[dict[str, Any]]:
    """Normalizes JSON/list/HTML auction house sold payloads into canonical comp dicts tagged with `venue`."""
    items: list[Mapping[str, Any]] = []
    if isinstance(raw_payload, list):
        items = [x for x in raw_payload if isinstance(x, Mapping)]
    elif isinstance(raw_payload, Mapping):
        for k in ("lots", "sales", "results", "items", "listings", "data"):
            if isinstance(raw_payload.get(k), list):
                items = [x for x in raw_payload[k] if isinstance(x, Mapping)]
                break
        if not items and isinstance(raw_payload.get("html"), str):
            for row in _parse_sold_html_snippets(raw_payload["html"]):
                row["venue"] = venue
                row["source"] = venue
                row["buyers_premium_included"] = buyers_premium_included
                items.append(row)
    elif isinstance(raw_payload, str):
        for row in _parse_sold_html_snippets(raw_payload):
            row["venue"] = venue
            row["source"] = venue
            row["buyers_premium_included"] = buyers_premium_included
            items.append(row)

    out: list[dict[str, Any]] = []
    for it in items:
        raw_p = it.get("item_price")
        if raw_p is None:
            raw_p = it.get("price") or it.get("realized_price") or it.get("hammer_with_bp") or it.get("sold_price")
        price_f = _to_float(raw_p, 0.0)
        if price_f <= 0.0:
            continue
        out.append(
            {
                "title": _clean_str(it.get("title") or it.get("lot_title") or it.get("name")),
                "item_price": round(price_f, 2),
                "shipping_price": round(max(_to_float(it.get("shipping_price"), 0.0), 0.0), 2),
                "sale_date": _clean_str(it.get("sale_date") or it.get("sold_date") or it.get("date") or it.get("end_date")),
                "url": _clean_str(it.get("url") or it.get("lot_url") or it.get("link")),
                "venue": _clean_str(it.get("venue")) or venue,
                "source": _clean_str(it.get("source")) or venue,
                "buyers_premium_included": bool(it.get("buyers_premium_included", buyers_premium_included)),
            }
        )
    return out


def parse_fanatics_collect_comps(raw_payload: Any) -> list[dict[str, Any]]:
    return _normalize_auction_venue_items(raw_payload, venue="fanatics_collect", buyers_premium_included=True)


def parse_goldin_comps(raw_payload: Any) -> list[dict[str, Any]]:
    return _normalize_auction_venue_items(raw_payload, venue="goldin", buyers_premium_included=True)


def parse_heritage_comps(raw_payload: Any) -> list[dict[str, Any]]:
    return _normalize_auction_venue_items(raw_payload, venue="heritage", buyers_premium_included=True)


def parse_psa_apr_comps(raw_payload: Any) -> list[dict[str, Any]]:
    return _normalize_auction_venue_items(raw_payload, venue="psa_apr", buyers_premium_included=True)


_AUCTION_VENUE_ENDPOINTS: dict[str, tuple[str, Callable[[Any], list[dict[str, Any]]]]] = {
    "fanatics_collect": ("https://www.fanaticscollect.com/api/search/sold", parse_fanatics_collect_comps),
    "goldin": ("https://goldin.co/api/lots/sold", parse_goldin_comps),
    "heritage": ("https://sports.ha.com/c/search/sold.json", parse_heritage_comps),
    "psa_apr": ("https://www.psacard.com/auctionprices/search", parse_psa_apr_comps),
}


def fetch_auction_house_comps(
    card: Mapping[str, Any],
    *,
    venues: Sequence[str] = ("fanatics_collect", "goldin", "heritage", "psa_apr"),
    transport: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """
    Fetches normalized sold comps from Fanatics Collect, Goldin, Heritage, and PSA APR
    tagged with `venue` so `compute_valuation_math()` normalizes buyer's premiums (20%–22%)
    to eBay parity.
    """
    if _is_isolated_no_network_mode(transport):
        return []

    norm_card = normalize_card_input(card)
    query = build_comp_search_query(norm_card, include_negatives=False)
    all_comps: list[dict[str, Any]] = []
    proxies = None if transport is not None else _select_proxy_dict()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; TabulasCardHub/0.30)", "Accept": "application/json,text/html"}

    for v in venues:
        v_key = _clean_str(v).lower()
        ep_info = _AUCTION_VENUE_ENDPOINTS.get(v_key)
        if not ep_info:
            continue
        url, parser = ep_info
        req = {
            "source": v_key,
            "venue": v_key,
            "method": "GET",
            "url": url,
            "query": query,
            "card": norm_card,
        }
        try:
            if transport is not None:
                resp = transport(req)
            else:
                r = requests.get(url, params={"q": query}, headers=headers, proxies=proxies, timeout=10.0)
                if r.status_code != 200:
                    continue
                ctype = str(r.headers.get("Content-Type") or "").lower()
                resp = r.json() if "json" in ctype else r.text
            all_comps.extend(parser(resp))
        except Exception:
            continue

    return all_comps


def fetch_psa_public_pop(
    card: Mapping[str, Any],
    *,
    transport: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """
    Zero-fee `psacard.com` public population report fallback when CardSightAI is unconfigured.
    """
    if _is_isolated_no_network_mode(transport):
        return {"source": "psa_public_pop", "configured": False, "psa10_pop": None, "total_pop": None, "gem_rate": None}

    norm_card = normalize_card_input(card)
    query = build_comp_search_query(norm_card, include_negatives=False)
    url = "https://www.psacard.com/pop/search"
    req = {"source": "psa_public_pop", "method": "GET", "url": url, "query": query, "card": norm_card}

    resp: Any = {}
    try:
        if transport is not None:
            resp = transport(req)
        else:
            r = requests.get(
                url,
                params={"q": query},
                headers={"User-Agent": "Mozilla/5.0 (compatible; TabulasCardHub/0.30)"},
                proxies=_select_proxy_dict(),
                timeout=10.0,
            )
            if r.status_code == 200:
                ctype = str(r.headers.get("Content-Type") or "").lower()
                resp = r.json() if "json" in ctype else {"html": r.text}
    except Exception:
        resp = {}

    p10_i: Optional[int] = None
    tot_i: Optional[int] = None
    if isinstance(resp, Mapping):
        raw_p10 = next((resp.get(k) for k in ("psa10_pop", "psa_10", "gem_pop", "grade_10") if resp.get(k) is not None), None)
        raw_tot = next((resp.get(k) for k in ("total_pop", "total_graded", "total") if resp.get(k) is not None), None)
        if raw_p10 is not None and _to_float(raw_p10, -1.0) >= 0:
            p10_i = int(_to_float(raw_p10, 0.0))
        if raw_tot is not None and _to_float(raw_tot, -1.0) >= 0:
            tot_i = int(_to_float(raw_tot, 0.0))
        if p10_i is None and isinstance(resp.get("html"), str):
            m10 = re.search(r"PSA\s*10[^0-9]{0,20}([0-9,]+)", resp["html"], re.I)
            mtot = re.search(r"Total[^0-9]{0,20}([0-9,]+)", resp["html"], re.I)
            if m10:
                p10_i = int(m10.group(1).replace(",", ""))
            if mtot:
                tot_i = int(mtot.group(1).replace(",", ""))

    gem_r = round(p10_i / tot_i, 4) if (p10_i is not None and tot_i and tot_i > 0) else None
    return {
        "source": "psa_public_pop",
        "configured": True,
        "psa10_pop": p10_i,
        "total_pop": tot_i,
        "gem_rate": gem_r,
    }


def fetch_compsniper_3yr_history(
    card: Mapping[str, Any],
    *,
    sold_90d_count: int = 0,
    ival_usd: float = 0.0,
    post_fee_value: float = 0.0,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    DPAPI-vault-gated CompSniper 3-year sold history fallback (`100/mo` in `api_quota_ledger`).
    Invoked ONLY when `sold_90d_count == 0` AND `max(ival_usd, post_fee_value) >= 5.00`.
    """
    eff_val = max(_to_float(ival_usd, 0.0), _to_float(post_fee_value, 0.0))
    if int(sold_90d_count or 0) > 0:
        return {"source": "compsniper", "invoked": False, "skipped_reason": "sold_90d_present", "comps": []}
    if eff_val < 5.00:
        return {"source": "compsniper", "invoked": False, "skipped_reason": "below_5_usd_threshold", "comps": []}

    sec = _vault.get_secret("COMPSNIPER_API_KEY")
    if not sec:
        return {"source": "compsniper", "invoked": False, "configured": False, "skipped_reason": "not_configured", "comps": []}

    q_status = get_quota_status(db_path=db_path).get("compsniper", {})
    if int(q_status.get("remaining") or 0) <= 0:
        return {"source": "compsniper", "invoked": False, "configured": True, "skipped_reason": "quota_exhausted", "comps": []}

    if _is_isolated_no_network_mode(transport):
        return {"source": "compsniper", "invoked": False, "configured": True, "skipped_reason": "isolated_no_network", "comps": []}

    norm_card = normalize_card_input(card)
    query = build_comp_search_query(norm_card, include_negatives=False)
    headers = {"Authorization": f"Bearer {sec.reveal()}", "Accept": "application/json"}
    req = {
        "source": "compsniper",
        "method": "GET",
        "url": "https://api.compsniper.com/v1/sales/history",
        "headers": headers,
        "query": query,
        "lookback_days": 1095,
        "card": norm_card,
    }

    resp: Any = {}
    if transport is not None:
        resp = transport(req)
    else:
        try:
            r = requests.get(
                req["url"],
                headers=headers,
                params={"q": query, "days": 1095},
                timeout=12.0,
            )
            resp = r.json() if r.status_code == 200 else {}
        except Exception:
            resp = {}

    increment_quota_usage("compsniper", 1, db_path=db_path)
    comps = _normalize_auction_venue_items(resp, venue="compsniper", buyers_premium_included=False)
    return {
        "source": "compsniper",
        "invoked": True,
        "configured": True,
        "comps": comps,
    }


def fetch_compsapi_pop_fallback(
    card: Mapping[str, Any],
    *,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    DPAPI-vault-gated CompsAPI pop/gem-rate fallback (`100/mo` in `api_quota_ledger`).
    """
    sec = _vault.get_secret("COMPSAPI_API_KEY")
    if not sec:
        return {"source": "compsapi", "invoked": False, "configured": False, "psa10_pop": None, "total_pop": None, "gem_rate": None}

    q_status = get_quota_status(db_path=db_path).get("compsapi", {})
    if int(q_status.get("remaining") or 0) <= 0:
        return {"source": "compsapi", "invoked": False, "configured": True, "skipped_reason": "quota_exhausted", "psa10_pop": None, "total_pop": None, "gem_rate": None}

    if _is_isolated_no_network_mode(transport):
        return {"source": "compsapi", "invoked": False, "configured": True, "psa10_pop": None, "total_pop": None, "gem_rate": None}

    norm_card = normalize_card_input(card)
    query = build_comp_search_query(norm_card, include_negatives=False)
    headers = {"Authorization": f"Bearer {sec.reveal()}", "Accept": "application/json"}
    req = {
        "source": "compsapi",
        "method": "GET",
        "url": "https://api.compsapi.com/v1/population",
        "headers": headers,
        "query": query,
        "card": norm_card,
    }

    resp: Any = {}
    if transport is not None:
        resp = transport(req)
    else:
        try:
            r = requests.get(req["url"], headers=headers, params={"q": query}, timeout=12.0)
            resp = r.json() if r.status_code == 200 else {}
        except Exception:
            resp = {}

    increment_quota_usage("compsapi", 1, db_path=db_path)
    p10_i: Optional[int] = None
    tot_i: Optional[int] = None
    gem_r: Optional[float] = None
    if isinstance(resp, Mapping):
        raw_p10 = next((resp.get(k) for k in ("psa10_pop", "psa_10", "gem_pop") if resp.get(k) is not None), None)
        raw_tot = next((resp.get(k) for k in ("total_pop", "total_graded", "total") if resp.get(k) is not None), None)
        if raw_p10 is not None and _to_float(raw_p10, -1.0) >= 0:
            p10_i = int(_to_float(raw_p10, 0.0))
        if raw_tot is not None and _to_float(raw_tot, -1.0) >= 0:
            tot_i = int(_to_float(raw_tot, 0.0))
        if resp.get("gem_rate") is not None:
            gem_r = round(_to_float(resp.get("gem_rate"), 0.0), 4)
        elif p10_i is not None and tot_i and tot_i > 0:
            gem_r = round(p10_i / tot_i, 4)

    return {
        "source": "compsapi",
        "invoked": True,
        "configured": True,
        "psa10_pop": p10_i,
        "total_pop": tot_i,
        "gem_rate": gem_r,
    }


def _throttle_cardsight_live() -> None:
    """Enforces CardSightAI 4 req/sec rate limit on live HTTP calls."""
    global _LAST_CARDSIGHT_CALL_TS
    with _CARDSIGHT_RATE_LOCK:
        now = time.monotonic()
        elapsed = now - _LAST_CARDSIGHT_CALL_TS
        if elapsed < 0.25:
            time.sleep(0.25 - elapsed)
        _LAST_CARDSIGHT_CALL_TS = time.monotonic()


def fetch_cardsight_population(
    card: Mapping[str, Any],
    *,
    transport: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """
    Fetches PSA/BGS population counts via CardSightAI `population.card` (0 monthly quota cost!).
    """
    cs_key = _vault.get_secret("CARDSIGHT_API_KEY")
    if not cs_key or _is_isolated_no_network_mode(transport):
        return {"psa10_pop": None, "total_pop": None, "gem_rate": None}

    norm_card = normalize_card_input(card)
    req = {
        "source": "cardsight_pop",
        "endpoint": "population.card",
        "method": "GET",
        "url": "https://api.cardsight.ai/v1/population/card",
        "headers": {"Authorization": f"Bearer {cs_key.reveal()}"},
        "card": norm_card,
    }
    if transport is not None:
        resp = transport(req)
    else:
        _throttle_cardsight_live()
        try:
            r = requests.get(
                req["url"],
                headers=req["headers"],
                params={
                    "set": norm_card["Set"],
                    "subset": norm_card["Subset"],
                    "card_number": norm_card["Card_Number"],
                    "player": norm_card["Player"],
                },
                timeout=10.0,
            )
            resp = r.json() if r.status_code == 200 else {}
        except Exception:
            resp = {}

    if not isinstance(resp, Mapping):
        return {"psa10_pop": None, "total_pop": None, "gem_rate": None}
    psa10 = next((resp.get(k) for k in ("psa10_pop", "psa_10", "gem_pop") if resp.get(k) is not None), None)
    total = next((resp.get(k) for k in ("total_pop", "total_graded", "total") if resp.get(k) is not None), None)
    p10_f = _to_float(psa10, -1.0)
    tot_f = _to_float(total, -1.0)
    p10_i = int(p10_f) if p10_f >= 0 else None
    tot_i = int(tot_f) if tot_f >= 0 else None
    gem_r = round(p10_i / tot_i, 4) if (p10_i is not None and tot_i and tot_i > 0) else None
    return {"psa10_pop": p10_i, "total_pop": tot_i, "gem_rate": gem_r}


def fetch_cardsight_bulk_pricing(
    cards: Sequence[Mapping[str, Any]],
    *,
    explicit_high_value: bool = False,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
) -> dict[str, dict[str, Any]]:
    """
    Executes CardSightAI `pricing.bulk` in chunks of up to `100` pre-mapped cards per API call,
    consuming just 1 quota unit per 100-card batch when permitted by the Quota Governor.
    Returns `{stack_key: {"raw_price": float, "psa9_price": float, "psa10_price": float}}`.
    """
    cs_key = _vault.get_secret("CARDSIGHT_API_KEY")
    if not cs_key or not cards or _is_isolated_no_network_mode(transport):
        return {}

    deduped_by_stack: dict[str, dict[str, Any]] = {}
    for c in cards:
        sk = build_stack_cache_key(c)
        if sk not in deduped_by_stack:
            deduped_by_stack[sk] = normalize_card_input(c)

    items = list(deduped_by_stack.items())
    results: dict[str, dict[str, Any]] = {}

    for offset in range(0, len(items), 100):
        allowed, _ = can_spend_cardsight_quota(
            is_bulk=True,
            explicit_high_value=explicit_high_value,
            db_path=db_path,
        )
        if not allowed:
            break
        chunk = items[offset : offset + 100]
        payload_cards = [
            {
                "stack_key": sk,
                "set": nc["Set"],
                "subset": nc["Subset"],
                "card_number": nc["Card_Number"],
                "player": nc["Player"],
                "print_run": nc["Print_Run"],
            }
            for sk, nc in chunk
        ]
        req = {
            "source": "cardsight_bulk",
            "endpoint": "pricing.bulk",
            "method": "POST",
            "url": "https://api.cardsight.ai/v1/pricing/bulk",
            "headers": {"Authorization": f"Bearer {cs_key.reveal()}", "Content-Type": "application/json"},
            "cards": payload_cards,
        }
        if transport is not None:
            resp = transport(req)
        else:
            _throttle_cardsight_live()
            try:
                r = requests.post(req["url"], headers=req["headers"], json={"cards": payload_cards}, timeout=15.0)
                resp = r.json() if r.status_code == 200 else {}
            except Exception:
                resp = {}

        increment_quota_usage("cardsight", 1, db_path=db_path)

        prices_map = resp.get("prices") if isinstance(resp, Mapping) else None
        if isinstance(prices_map, Mapping):
            for sk, entry in prices_map.items():
                if isinstance(entry, Mapping):
                    results[str(sk)] = dict(entry)
                elif isinstance(entry, (int, float)):
                    results[str(sk)] = {"raw_price": float(entry)}
        elif isinstance(resp, Mapping) and isinstance(resp.get("results"), list):
            for entry in resp["results"]:
                if isinstance(entry, Mapping) and entry.get("stack_key"):
                    results[str(entry["stack_key"])] = dict(entry)
    return results


# ==============================================================================
# Tier 4: Empirical Scarcity Estimator (`≈ Est. (Model)`)
# ==============================================================================
def record_scarcity_anchor(
    card: Mapping[str, Any],
    market_value: float,
    *,
    db_path: Optional[Path | str] = None,
) -> None:
    """Stores verified numbered/parallel sales as empirical anchors for Tier 4 scarcity interpolation."""
    pr = extract_print_run_int(card)
    if pr is None or pr <= 0 or market_value <= 0:
        return
    player_norm = _cfg.norm(_get_field(card, "Player", "player"))
    set_norm = _cfg.norm(_get_field(card, "Set", "set"))
    subset_norm = _cfg.norm(_get_field(card, "Subset", "Subset_Parallel", "subset"))
    if not player_norm:
        return
    anchor_id = f"{player_norm}|{set_norm}|{subset_norm}|{pr}"
    def _write_anchor() -> None:
        with _connect_sqlite(db_path) as conn:
            conn.execute(
                """
                INSERT INTO scarcity_sales_anchors (anchor_id, player_norm, set_norm, subset_norm, print_run, market_value, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(anchor_id) DO UPDATE SET
                    market_value = excluded.market_value,
                    updated_at = excluded.updated_at
                """,
                (anchor_id, player_norm, set_norm, subset_norm, int(pr), round(float(market_value), 2), _now_iso()),
            )

    _run_sqlite_write_with_retry(_write_anchor)


def estimate_scarcity_model_value(
    card: Mapping[str, Any],
    *,
    player_anchors: Optional[Sequence[tuple[int, float]]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Tier 4 Empirical Scarcity Estimator when exact comps == 0:
    (a) Log-print-run regression (`ln P = a - b * ln(PrintRun)`) when >= 2 numbered anchors exist for the player.
    (b) Conservative hobby print-run scarcity curve + Auto/Relic/RC multipliers + intrinsic floors.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    norm_card = normalize_card_input(card)
    intrinsic_tier, intrinsic_floor = classify_card_intrinsic_floor(norm_card, policy=pol)
    target_pr = extract_print_run_int(norm_card)

    anchors: list[tuple[int, float]] = []
    if player_anchors:
        anchors.extend((int(pr), float(val)) for pr, val in player_anchors if int(pr) > 0 and float(val) > 0)
    elif target_pr is not None and norm_card["Player"]:
        p_norm = _cfg.norm(norm_card["Player"])
        target_db = get_valuation_db_path(db_path)
        if p_norm and target_db.is_file() and target_db.stat().st_size > 0:
            try:
                with _connect_sqlite(target_db, read_only=True) as conn:
                    rows = conn.execute(
                        "SELECT print_run, market_value FROM scarcity_sales_anchors WHERE player_norm = ? AND print_run > 0",
                        (p_norm,),
                    ).fetchall()
                    anchors.extend((int(r["print_run"]), float(r["market_value"])) for r in rows)
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                    raise

    # (a) Log-linear print-run interpolation when >= 2 distinct print-run anchors exist
    distinct_prs = {pr for pr, _ in anchors}
    if target_pr is not None and target_pr > 0 and len(distinct_prs) >= 2:
        xs = [math.log(float(pr)) for pr, _ in anchors]
        ys = [math.log(max(float(val), 0.10)) for _, val in anchors]
        x_mean = sum(xs) / len(xs)
        y_mean = sum(ys) / len(ys)
        denom = sum((x - x_mean) ** 2 for x in xs)
        if denom > 1e-9:
            raw_slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denom
            # Scarcity elasticity: lower print run => higher price (`raw_slope < 0`, `b = -raw_slope`)
            b = min(max(-raw_slope, 0.25), 1.35)
            a = y_mean + b * x_mean
            est_val = math.exp(a - b * math.log(float(target_pr)))
            est_val = round(max(est_val, intrinsic_floor), 2)
            return {
                "estimated_market_value": est_val,
                "method": "log_print_run_interpolation",
                "confidence": "interpolated_scarcity",
                "anchor_count": len(anchors),
            }

    # (b) Empirical print-run scarcity curve + attribute multipliers
    sub_attr = f"{norm_card['Subset']} {norm_card['Attributes']}"
    is_auto = bool(re.search(r"\b(?:auto|autograph|signed|au)\b", sub_attr, re.I))
    is_relic = bool(re.search(r"\b(?:relic|patch|memorabilia|mem)\b", sub_attr, re.I))
    is_rc = bool(re.search(r"\b(?:rc|rookie|1st\s+bowman)\b", sub_attr, re.I))
    is_rip = bool(norm_card["Is_Rip_Card"])

    if target_pr is not None and target_pr > 0:
        # Realistic hobby curve: /999 -> ~$1.60, /99 -> ~$5.50, /25 -> ~$13.50, /10 -> ~$24.50, /5 -> ~$40, 1/1 -> ~$115+
        base_curve = 1.50 + 115.0 * (float(target_pr) ** -0.68)
        mult = 1.0
        if is_auto:
            mult *= 2.35
        if is_relic:
            mult *= 1.45
        if is_rc:
            mult *= 1.40
        if is_rip:
            mult *= 2.20 if norm_card["Rip_Status"] == "Unripped" else 0.75
        est_val = round(max(base_curve * mult, intrinsic_floor), 2)
        return {
            "estimated_market_value": est_val,
            "method": "print_run_scarcity_curve",
            "confidence": "model_estimate",
            "anchor_count": len(anchors),
        }

    # Unnumbered fallback using intrinsic hobby tier + attribute multipliers
    est_unnum = intrinsic_floor
    if is_rip:
        est_unnum = max(est_unnum, 28.00 if norm_card["Rip_Status"] == "Unripped" else 6.00)
    elif is_auto:
        est_unnum = max(est_unnum, 8.00)
    elif is_relic:
        est_unnum = max(est_unnum, 3.50)
    elif intrinsic_tier == "parallel" and is_rc:
        est_unnum = max(est_unnum, 1.50)

    return {
        "estimated_market_value": round(est_unnum, 2),
        "method": "intrinsic_scarcity_floor",
        "confidence": "model_estimate",
        "anchor_count": 0,
    }


def _annotate_listings_with_exclusions(
    listings: Sequence[Mapping[str, Any]],
    excluded_fps: set[str],
    *,
    default_source: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """
    Normalizes clickable `url`, `source`, `item_price`, `shipping_price`, `total_price`, `qty`,
    `listing_fingerprint`, and `user_excluded` on every Range 1/2 listing row.
    Returns `(all_annotated, included_only, excluded_count)`.
    """
    all_rows: list[dict[str, Any]] = []
    included: list[dict[str, Any]] = []
    excluded_cnt = 0
    for raw in listings or ():
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        url = _clean_str(item.get("url") or item.get("link") or item.get("itemWebUrl"))
        src = _clean_str(item.get("source") or item.get("venue") or default_source)
        ip = _to_float(item.get("item_price") if item.get("item_price") is not None else item.get("price"), 0.0)
        sp = max(_to_float(item.get("shipping_price"), 0.0), 0.0)
        tp = _to_float(item.get("total_price"), 0.0)
        if tp <= 0.0 and ip > 0.0:
            tp = round(ip + sp, 2)
        try:
            qty = max(1, int(float(item.get("qty") or 1)))
        except Exception:
            qty = 1
        item["url"] = url
        if src:
            item["source"] = src
        item["item_price"] = round(ip, 2)
        item["shipping_price"] = round(sp, 2)
        item["total_price"] = round(tp, 2)
        item["qty"] = qty
        fp = _valuation_store.make_listing_fingerprint(item)
        item["listing_fingerprint"] = fp
        is_excl = fp in excluded_fps
        item["user_excluded"] = bool(is_excl)
        all_rows.append(item)
        if is_excl:
            excluded_cnt += 1
        else:
            included.append(item)
    return all_rows, included, excluded_cnt


# ==============================================================================
# Core Single-Card & Stack-Deduplicated Batch Pricing Engine
# ==============================================================================
def build_full_valuation_payload(
    card: Mapping[str, Any],
    *,
    accepted_comps: Sequence[Mapping[str, Any]] = (),
    vetoed_comps: Sequence[Mapping[str, Any]] = (),
    fallback_market_value: Optional[float] = None,
    comp_source_label: str = "≈ Est. (Model)",
    comp_confidence: str = "model_estimate",
    active_bin_floor: Optional[float] = None,
    active_bin_count: int = 0,
    psa9_comps: Sequence[float] = (),
    psa10_comps: Sequence[float] = (),
    psa10_pop: Optional[int] = None,
    total_pop: Optional[int] = None,
    gem_rate: Optional[float] = None,
    cache_hit: bool = False,
    cached_at: Optional[str] = None,
    expires_at: Optional[str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    extra_fields: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Assembles BOTH canonical CSV columns AND v0.29 semantic keys for a priced card."""
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    norm_card = normalize_card_input(card)

    effective_sold = [c for c in (accepted_comps or ()) if isinstance(c, Mapping) and not bool(c.get("user_excluded"))]
    comp_prices = [float(c["item_price"]) for c in effective_sold if _to_float(c.get("item_price"), 0.0) > 0]
    comp_weights = [float(c.get("recency_weight", 1.0)) for c in effective_sold if _to_float(c.get("item_price"), 0.0) > 0]

    v2_math: Optional[dict[str, Any]] = None
    if isinstance(extra_fields, Mapping) and isinstance(extra_fields.get("v2_valuation"), Mapping):
        v2_math = dict(extra_fields["v2_valuation"])
    else:
        fb_anchor_arg = extra_fields.get("fallback_anchor") if isinstance(extra_fields, Mapping) else None
        if fb_anchor_arg is None and fallback_market_value is not None and not effective_sold:
            fb_anchor_arg = {"anchor_usd": float(fallback_market_value), "fallback_tier": "Explicit_Fallback"}
        act_list_raw = extra_fields.get("active_listings") if isinstance(extra_fields, Mapping) else ()
        act_list_arg = [
            a for a in (act_list_raw or ())
            if not (isinstance(a, Mapping) and bool(a.get("user_excluded")))
        ]
        if not act_list_arg and active_bin_floor is not None and active_bin_floor > 0:
            act_list_arg = [{"total_price": float(active_bin_floor)}]
        v2_math = compute_valuation_math(
            norm_card,
            sold_comps=effective_sold,
            active_listings=act_list_arg or (),
            fallback_anchor=fb_anchor_arg,
            pop_stats={"psa10_pop": psa10_pop, "total_pop": total_pop, "gem_rate": gem_rate},
            psa9_comps=psa9_comps,
            psa10_comps=psa10_comps,
            policy=pol,
        )

    cs_rng = (v2_math.get("completed_sales_range") or {}) if isinstance(v2_math, Mapping) else {}
    cl_rng = (v2_math.get("current_listings_range") or {}) if isinstance(v2_math, Mapping) else {}
    rec_tiers = (v2_math.get("recommended_list_prices") or {}) if isinstance(v2_math, Mapping) else {}

    if comp_prices:
        dual = compute_dual_pricing(
            comp_prices,
            comp_weights=comp_weights if comp_weights else None,
            card=norm_card,
            fallback_market_value=fallback_market_value,
            psa9_comps=psa9_comps,
            psa10_comps=psa10_comps,
            policy=pol,
        )
        market_val = dual["market_value"]
        list_val = dual["suggested_list_price"]
        min_sale_val = dual["min_sale_price"]
    else:
        v2_fmv = _to_float(v2_math.get("fmv_usd"), 0.0)
        v2_tier_b = _to_float(rec_tiers.get("market_clearing_bin_obo_usd"), 0.0)
        v2_tier_a = _to_float(rec_tiers.get("quick_liquidation_usd"), 0.0)
        dual = compute_dual_pricing(
            (),
            card=norm_card,
            fallback_market_value=v2_fmv if v2_fmv > 0 else fallback_market_value,
            psa9_comps=psa9_comps,
            psa10_comps=psa10_comps,
            policy=pol,
        )
        market_val = round(v2_fmv, 2) if v2_fmv > 0 else dual["market_value"]
        list_val = round(v2_tier_b, 2) if v2_tier_b > 0 else dual["suggested_list_price"]
        min_sale_val = round(v2_tier_a, 2) if v2_tier_a > 0 else dual["min_sale_price"]
        if v2_math.get("fallback_tier") == "internal_ival" and comp_source_label in ("", "≈ Est. (Model)"):
            comp_source_label = "≈ Est. (IVal v2)"

    ship = calculate_shipping_tier(list_val, card=norm_card, card_count=1, policy=pol)
    profit = calculate_bundle_and_net_profit(list_val, card_count=1, card=norm_card, policy=pol)
    grading = calculate_grading_ev_and_roi(
        market_val,
        projected_psa9=dual["projected_psa9"],
        projected_psa10=dual["projected_psa10"],
        projected_bgs95=dual["projected_bgs95"],
        card=norm_card,
        psa10_pop=psa10_pop,
        total_pop=total_pop,
        gem_rate=gem_rate,
        policy=pol,
    )
    ttl_tier, ttl_days = classify_cache_ttl_tier(norm_card, market_value=market_val, policy=pol)
    now_s = cached_at or _now_iso()
    exp_s = expires_at or (_now_utc() + timedelta(days=ttl_days)).isoformat(timespec="seconds")

    out: dict[str, Any] = {
        "schema_version": 2,
        "SKU": norm_card["SKU"],
        "stack_key": build_stack_cache_key(norm_card),
        # Canonical Inventory.csv & Batch_Inventory_Manifest.csv columns
        "Raw_Price": market_val,
        "Rec_Sale_Price": list_val,
        "Min_Sale_Price": min_sale_val,
        "Valuation_Source": comp_source_label,
        "PSA_9_Price": grading["PSA_9_Price"],
        "BGS_9_5_Price": grading["BGS_9_5_Price"],
        "PSA_10_Price": grading["PSA_10_Price"],
        "Est_Graded_PSA": grading["Est_Graded_PSA"],
        "Est_Graded_BGS": grading["Est_Graded_BGS"],
        "EV_PSA": grading["EV_PSA"],
        "EV_BGS": grading["EV_BGS"],
        "Best_Grader": grading["Best_Grader"],
        "Max_Net_Gain": grading["Max_Net_Gain"],
        "Recommended_Action": grading["Recommended_Action"],
        # v0.29 Semantic Keys
        "Market_Value": market_val,
        "Est_Value": market_val,
        "Suggested_List_Price": list_val,
        "Comp_Source": comp_source_label,
        "Projected_PSA9": grading["Projected_PSA9"],
        "Projected_PSA10": grading["Projected_PSA10"],
        "Shipping_Tier": ship["shipping_tier"],
        "Shipping_Cost_Est": ship["shipping_cost_est"],
        "Rip_Status": norm_card["Rip_Status"],
        "Is_Rip_Card": norm_card["Is_Rip_Card"],
        "Net_Pocket_Profit": profit["net_pocket_profit"],
        "Grading_Net_EV": grading["Grading_Net_EV"],
        "Grading_Net_Gain": grading["Grading_Net_Gain"],
        "Grading_ROI_Pct": grading["Grading_ROI_Pct"],
        "Cache_TTL_Tier": ttl_tier,
        "Comp_Count": len(effective_sold),
        "Comp_Confidence": comp_confidence,
        # v0.30 v2 Valuation Metrics
        "ival_usd": v2_math.get("ival_usd"),
        "sold_low_usd": cs_rng.get("low_usd"),
        "sold_median_usd": cs_rng.get("median_usd"),
        "sold_high_usd": cs_rng.get("high_usd"),
        "sold_stale_warning": int(bool(cs_rng.get("stale_warning", True))),
        "active_floor_usd": cl_rng.get("lowest_bin_usd"),
        "active_median_usd": cl_rng.get("active_median_usd"),
        "active_high_usd": cl_rng.get("active_high_usd"),
        "tier_a_usd": rec_tiers.get("quick_liquidation_usd"),
        "tier_b_usd": rec_tiers.get("market_clearing_bin_obo_usd"),
        "tier_c_usd": rec_tiers.get("patient_breakout_ask_usd"),
        "liquidity_tier": v2_math.get("liquidity_tier"),
        "str_pct": v2_math.get("str_pct"),
        "pop_dilution_risk": v2_math.get("pop_dilution_risk") or grading.get("pop_dilution_risk"),
        "gyr_ratio": v2_math.get("gyr_ratio") or grading.get("gyr_ratio"),
        "fallback_tier": v2_math.get("fallback_tier"),
        "v2_valuation": v2_math,
        # Extended Audit & Drawer Details
        "collx_list_price": dual["collx_list_price"],
        "ebay_list_price": dual["ebay_list_price"],
        "intrinsic_tier": dual["intrinsic_tier"],
        "intrinsic_floor": dual["intrinsic_floor"],
        "p55_raw": dual["p55_raw"],
        "p80_raw": dual["p80_raw"],
        "shipping_badge": ship["short_badge"],
        "bundle_profit_breakdown": profit,
        "grading_breakdown": grading,
        "psa10_pop": grading["psa10_pop"],
        "total_pop": grading["total_pop"],
        "gem_rate": grading["gem_rate"],
        "active_bin_floor": active_bin_floor,
        "active_bin_count": active_bin_count,
        "accepted_comps": [dict(c) for c in accepted_comps],
        "vetoed_comps": [dict(c) for c in vetoed_comps],
        "user_excluded_sold_count": sum(1 for c in accepted_comps if isinstance(c, Mapping) and c.get("user_excluded")),
        "user_excluded_active_count": sum(
            1 for a in ((extra_fields or {}).get("active_listings") or ())
            if isinstance(a, Mapping) and a.get("user_excluded")
        ),
        "cache_ttl_days": ttl_days,
        "cache_ttl_seconds": ttl_days * 86400,
        "cache_hit": cache_hit,
        "cached_at": now_s,
        "priced_at_utc": now_s,
        "expires_at": exp_s,
        "cross_check_links": build_cross_check_links(norm_card),
        "card_summary": {
            "SKU": norm_card["SKU"],
            "Set": norm_card["Set"],
            "Subset": norm_card["Subset"],
            "Card_Number": norm_card["Card_Number"],
            "Player": norm_card["Player"],
            "Print_Run": norm_card["Print_Run"],
            "Attributes": norm_card["Attributes"],
            "Status": norm_card["Status"],
            "Rip_Status": norm_card["Rip_Status"],
            "Is_Rip_Card": norm_card["Is_Rip_Card"],
        },
    }
    if extra_fields:
        out.update(dict(extra_fields))
    return out


def record_card_valuation_audit(
    sku: str,
    audit_dict: Mapping[str, Any],
    *,
    db_path: Optional[Path | str] = None,
) -> None:
    clean_sku = _clean_str(sku)
    if not clean_sku:
        return
    stack_key = _clean_str(audit_dict.get("stack_key")) or "MANUAL"
    v2_sub = audit_dict.get("v2_valuation") if isinstance(audit_dict.get("v2_valuation"), Mapping) else {}
    cs_rng = v2_sub.get("completed_sales_range") if isinstance(v2_sub.get("completed_sales_range"), Mapping) else {}
    cl_rng = v2_sub.get("current_listings_range") if isinstance(v2_sub.get("current_listings_range"), Mapping) else {}
    rec_t = v2_sub.get("recommended_list_prices") if isinstance(v2_sub.get("recommended_list_prices"), Mapping) else {}

    schema_ver = int(audit_dict.get("schema_version") or v2_sub.get("schema_version") or 2)
    sold_low = audit_dict.get("sold_low_usd") if audit_dict.get("sold_low_usd") is not None else cs_rng.get("low_usd")
    sold_med = audit_dict.get("sold_median_usd") if audit_dict.get("sold_median_usd") is not None else cs_rng.get("median_usd")
    sold_high = audit_dict.get("sold_high_usd") if audit_dict.get("sold_high_usd") is not None else cs_rng.get("high_usd")
    stale_warn = int(bool(audit_dict.get("sold_stale_warning") if audit_dict.get("sold_stale_warning") is not None else cs_rng.get("stale_warning", 0)))
    act_floor = audit_dict.get("active_floor_usd") if audit_dict.get("active_floor_usd") is not None else cl_rng.get("lowest_bin_usd")
    act_med = audit_dict.get("active_median_usd") if audit_dict.get("active_median_usd") is not None else cl_rng.get("active_median_usd")
    act_high = audit_dict.get("active_high_usd") if audit_dict.get("active_high_usd") is not None else cl_rng.get("active_high_usd")
    tier_a = audit_dict.get("tier_a_usd") if audit_dict.get("tier_a_usd") is not None else rec_t.get("quick_liquidation_usd")
    tier_b = audit_dict.get("tier_b_usd") if audit_dict.get("tier_b_usd") is not None else rec_t.get("market_clearing_bin_obo_usd")
    tier_c = audit_dict.get("tier_c_usd") if audit_dict.get("tier_c_usd") is not None else rec_t.get("patient_breakout_ask_usd")
    liq_tier = _clean_str(audit_dict.get("liquidity_tier") or v2_sub.get("liquidity_tier"))
    str_pct = audit_dict.get("str_pct") if audit_dict.get("str_pct") is not None else v2_sub.get("str_pct")
    pop_dil = _clean_str(audit_dict.get("pop_dilution_risk") or v2_sub.get("pop_dilution_risk"))
    gyr_rat = audit_dict.get("gyr_ratio") if audit_dict.get("gyr_ratio") is not None else v2_sub.get("gyr_ratio")
    ival_u = audit_dict.get("ival_usd") if audit_dict.get("ival_usd") is not None else v2_sub.get("ival_usd")
    fb_tier = _clean_str(audit_dict.get("fallback_tier") or v2_sub.get("fallback_tier"))
    v2_json = json.dumps(dict(v2_sub)) if v2_sub else "{}"

    audit_json_str = json.dumps(dict(audit_dict))
    now_s = _now_iso()

    def _write_audit() -> None:
        with _connect_sqlite(db_path) as conn:
            conn.execute(
                """
                INSERT INTO card_valuation_audit (
                    sku, stack_key, updated_at, audit_json,
                    schema_version, sold_low_usd, sold_median_usd, sold_high_usd, sold_stale_warning,
                    active_floor_usd, active_median_usd, active_high_usd,
                    tier_a_usd, tier_b_usd, tier_c_usd, liquidity_tier, str_pct,
                    pop_dilution_risk, gyr_ratio, ival_usd, fallback_tier, v2_payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku) DO UPDATE SET
                    stack_key = excluded.stack_key,
                    updated_at = excluded.updated_at,
                    audit_json = excluded.audit_json,
                    schema_version = excluded.schema_version,
                    sold_low_usd = excluded.sold_low_usd,
                    sold_median_usd = excluded.sold_median_usd,
                    sold_high_usd = excluded.sold_high_usd,
                    sold_stale_warning = excluded.sold_stale_warning,
                    active_floor_usd = excluded.active_floor_usd,
                    active_median_usd = excluded.active_median_usd,
                    active_high_usd = excluded.active_high_usd,
                    tier_a_usd = excluded.tier_a_usd,
                    tier_b_usd = excluded.tier_b_usd,
                    tier_c_usd = excluded.tier_c_usd,
                    liquidity_tier = excluded.liquidity_tier,
                    str_pct = excluded.str_pct,
                    pop_dilution_risk = excluded.pop_dilution_risk,
                    gyr_ratio = excluded.gyr_ratio,
                    ival_usd = excluded.ival_usd,
                    fallback_tier = excluded.fallback_tier,
                    v2_payload_json = excluded.v2_payload_json
                """,
                (
                    clean_sku, stack_key, now_s, audit_json_str,
                    schema_ver, sold_low, sold_med, sold_high, stale_warn,
                    act_floor, act_med, act_high,
                    tier_a, tier_b, tier_c, liq_tier, str_pct,
                    pop_dil, gyr_rat, ival_u, fb_tier, v2_json,
                ),
            )

    _run_sqlite_write_with_retry(_write_audit)


def _adapt_cached_payload_for_card(
    cached_payload: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Re-applies card-specific `SKU` and `Est_PSA` EV onto a stack-cached market valuation."""
    norm_card = normalize_card_input(card)
    is_internal_ival = str(cached_payload.get("fallback_tier") or "") == "internal_ival"
    fb_val = None if is_internal_ival else _to_float(cached_payload.get("Market_Value"), 0.20)
    extra: dict[str, Any] = {}
    if isinstance(cached_payload.get("v2_valuation"), Mapping):
        extra["v2_valuation"] = dict(cached_payload["v2_valuation"])
    if isinstance(cached_payload.get("active_listings"), list):
        extra["active_listings"] = list(cached_payload["active_listings"])
    for c_key in (
        "comc_floor",
        "comc_calibration",
        "audit_flags",
        "audit_notes",
        "comc_fast_path_used",
        "search_provenance",
        "cross_check_links",
        "priced_at_utc",
    ):
        if c_key in cached_payload and cached_payload.get(c_key) is not None:
            extra[c_key] = cached_payload[c_key]
    out = build_full_valuation_payload(
        norm_card,
        accepted_comps=cached_payload.get("accepted_comps") or [],
        vetoed_comps=cached_payload.get("vetoed_comps") or [],
        fallback_market_value=fb_val,
        comp_source_label=_clean_str(cached_payload.get("Comp_Source")) or ("≈ Est. (IVal v2)" if is_internal_ival else "≈ Est. (Model)"),
        comp_confidence=_clean_str(cached_payload.get("Comp_Confidence")) or "cached",
        active_bin_floor=cached_payload.get("active_bin_floor"),
        active_bin_count=int(cached_payload.get("active_bin_count") or 0),
        psa9_comps=[_to_float(cached_payload.get("Projected_PSA9"), 0.0)] if cached_payload.get("Projected_PSA9") else (),
        psa10_comps=[_to_float(cached_payload.get("Projected_PSA10"), 0.0)] if cached_payload.get("Projected_PSA10") else (),
        psa10_pop=cached_payload.get("psa10_pop"),
        total_pop=cached_payload.get("total_pop"),
        gem_rate=cached_payload.get("gem_rate"),
        cache_hit=True,
        cached_at=_clean_str(cached_payload.get("cached_at")),
        expires_at=_clean_str(cached_payload.get("expires_at")),
        policy=policy,
        extra_fields=extra or None,
    )
    return out


def _read_fresh_stack_cache(
    stack_key: str,
    *,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    ref_now = now or _now_utc()
    target_db = get_valuation_db_path(db_path)
    if not target_db.is_file() or target_db.stat().st_size == 0:
        return None
    try:
        with _connect_sqlite(target_db, read_only=True) as conn:
            row = conn.execute(
                "SELECT expires_at, payload_json FROM valuation_stack_cache WHERE stack_key = ?",
                (stack_key,),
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
        if ref_now >= exp_dt:
            return None
        return json.loads(row["payload_json"])
    except Exception:
        return None


def _write_stack_cache(
    card: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    db_path: Optional[Path | str] = None,
) -> None:
    norm_card = normalize_card_input(card)
    stack_key = _clean_str(payload.get("stack_key")) or build_stack_cache_key(norm_card)
    ttl_tier = _clean_str(payload.get("Cache_TTL_Tier")) or TTL_TIER_STABLE
    ttl_days = int(payload.get("cache_ttl_days") or 30)
    cached_at = _clean_str(payload.get("cached_at")) or _now_iso()
    expires_at = _clean_str(payload.get("expires_at")) or (_now_utc() + timedelta(days=ttl_days)).isoformat(timespec="seconds")
    cond_bucket = build_condition_bucket(norm_card)
    rip_st = norm_card["Rip_Status"] or "NA"
    payload_str = json.dumps(dict(payload))

    def _write_stack() -> None:
        with _connect_sqlite(db_path) as conn:
            conn.execute(
                """
                INSERT INTO valuation_stack_cache (
                    stack_key, set_name, subset_name, card_number, condition_bucket, rip_status,
                    ttl_tier, ttl_days, cached_at, expires_at, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stack_key) DO UPDATE SET
                    ttl_tier = excluded.ttl_tier,
                    ttl_days = excluded.ttl_days,
                    cached_at = excluded.cached_at,
                    expires_at = excluded.expires_at,
                    payload_json = excluded.payload_json
                """,
                (
                    stack_key,
                    norm_card["Set"],
                    norm_card["Subset"],
                    norm_card["Card_Number"],
                    cond_bucket,
                    rip_st,
                    ttl_tier,
                    ttl_days,
                    cached_at,
                    expires_at,
                    payload_str,
                ),
            )

    _run_sqlite_write_with_retry(_write_stack)


def price_single_card(
    card: Mapping[str, Any],
    *,
    force_refresh: bool = False,
    offline_only: bool = False,
    explicit_high_value: bool = False,
    bulk_cardsight_entry: Optional[Mapping[str, Any]] = None,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    reference_now: Optional[datetime] = None,
    enable_auction_houses: bool = False,
    enable_thesaurus: bool = True,
    enable_ai_escalation: bool = False,
    ai_model_id: str = "gemini-4-hydrogen",
    checklist_subsets: Optional[Sequence[str]] = None,
    overrides_path: Optional[Path | str] = None,
    comc_fast_path: bool = False,
    allow_on_demand_comc_enrich: bool = True,
    is_background: bool = False,
) -> dict[str, Any]:
    """
    Unified v2 Valuation Pass:
    Cache check -> Pack Odds SSP print-run enrichment -> Range 1 (130point/eBay Sold + optional Auction Houses) ->
    Range 2 (eBay Browse Active Listings) -> Pop/Gem Waterfall (CardSightAI 0-quota -> psacard.com -> CompsAPI) ->
    CompSniper 3yr fallback (if 90d==0 & >= $5.00) -> 3-Tier Player Thesaurus fallback ->
    `compute_valuation_math()` (5-factor IVal, STR, Tiers A/B/C, GYR) -> Optional Gemini 4 Escalation.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    norm_card = normalize_card_input(card)
    stack_key = build_stack_cache_key(norm_card)

    if not force_refresh:
        cached = _read_fresh_stack_cache(stack_key, db_path=db_path, now=reference_now)
        if cached is not None:
            adapted = _adapt_cached_payload_for_card(cached, norm_card, policy=pol)
            excl_act = _valuation_store.get_excluded_listing_fingerprints(stack_key, bucket="active", db_path=db_path)
            excl_sold = _valuation_store.get_excluded_listing_fingerprints(stack_key, bucket="sold", db_path=db_path)
            if excl_act or excl_sold:
                adapted = _recalculate_payload_with_exclusions(
                    norm_card,
                    adapted,
                    db_path=db_path,
                    policy=pol,
                    reference_now=reference_now,
                )
            else:
                ann_sold, _, _ = _annotate_listings_with_exclusions(adapted.get("accepted_comps") or (), set())
                ann_act, _, _ = _annotate_listings_with_exclusions(adapted.get("active_listings") or (), set(), default_source="ebay_browse")
                adapted["accepted_comps"] = ann_sold
                adapted["active_listings"] = ann_act
                adapted["v2_source_rows"] = _valuation_store.build_v2_valuation_source_rows(norm_card, adapted)
            if norm_card["SKU"]:
                record_card_valuation_audit(norm_card["SKU"], adapted, db_path=db_path)
            return adapted

    pack_odds_info: Optional[dict[str, Any]] = None
    if norm_card["Set"] and not extract_print_run_int(norm_card):
        try:
            from Core.pack_odds_engine import get_subset_rarity_info

            pack_odds_info = get_subset_rarity_info(norm_card["Set"], norm_card["Subset"] or "Base")
        except Exception:
            pack_odds_info = None

    accepted_comps: list[dict[str, Any]] = []
    vetoed_comps: list[dict[str, Any]] = []
    active_bin_floor: Optional[float] = None
    active_bin_count: int = 0
    active_listings: list[dict[str, Any]] = []
    psa10_pop: Optional[int] = None
    total_pop: Optional[int] = None
    gem_rate: Optional[float] = None
    psa9_comps: list[float] = []
    psa10_comps: list[float] = []
    fallback_val: Optional[float] = None
    fallback_anchor_info: Optional[dict[str, Any]] = None
    source_label = "≈ Est. (Model)"
    confidence = "model_estimate"

    # Level-1 COMC RSS Instant Lookup & Empirical Set Calibration (<1ms SQLite, 0 API quota)
    comc_cfg = pol.get("comc_rss") if isinstance(pol.get("comc_rss"), Mapping) else {}
    comc_enabled = bool(comc_cfg.get("enabled", True))
    comc_floor: Optional[dict[str, Any]] = None
    comc_cal: dict[str, Any] = {"active": False, "sample_count": 0}
    comc_base_tier_usd: Optional[float] = None
    player_index_val = 1.0
    comc_calibrated_flag = False
    comc_fast_path_used = False
    comc_ask_ladder: list[dict[str, Any]] = []
    comc_cross_ratio_res: Optional[dict[str, Any]] = None
    audit_flags: list[str] = []
    audit_notes: list[str] = []
    sites_queried: list[dict[str, Any]] = []
    tier2_vetoed: list[dict[str, Any]] = []
    now_run_iso = _now_iso()

    if comc_enabled:
        try:
            from Core.comc_rss_engine import (
                _norm_card_num,
                _norm_player,
                compute_comc_set_calibration,
                lookup_comc_card_floor,
            )

            comc_floor = lookup_comc_card_floor(
                norm_card,
                db_path=db_path,
                policy=pol,
                now=reference_now,
            )
            if norm_card["Set"]:
                comc_cal = compute_comc_set_calibration(
                    norm_card["Set"],
                    subset="Base",
                    db_path=db_path,
                    max_age_days=int(_to_float(comc_cfg.get("max_cache_age_days"), 30) or 30),
                    now=reference_now,
                )
                if comc_cal.get("active") and _to_float(comc_cal.get("set_median_net_usd"), 0.0) > 0:
                    comc_base_tier_usd = float(comc_cal["set_median_net_usd"])
                    cn_key = _norm_card_num(norm_card.get("Card_Number", ""))
                    pn_key = _norm_player(norm_card.get("Player", ""))
                    by_num = comc_cal.get("player_index_by_card_num") or {}
                    by_pl = comc_cal.get("player_index_by_player_norm") or {}
                    if cn_key and cn_key in by_num:
                        player_index_val = float(by_num[cn_key])
                        comc_calibrated_flag = True
                    elif pn_key and pn_key in by_pl:
                        player_index_val = float(by_pl[pn_key])
                        comc_calibrated_flag = True
        except Exception:
            comc_floor = None

    pre_ival_info = compute_calibrated_ival(
        norm_card,
        pack_odds_info=pack_odds_info,
        player_index=player_index_val,
        base_tier_override_usd=comc_base_tier_usd,
        comc_calibrated=comc_calibrated_flag,
        policy=pol,
    )
    pre_ival_usd = float(pre_ival_info.get("ival_usd") or 0.0)

    if comc_floor is not None and comc_fast_path and not offline_only:
        verify_ebay_min = _to_float(comc_cfg.get("verify_ebay_min_usd"), 4.00)
        thin_qty_max = int(_to_float(comc_cfg.get("verify_ebay_thin_qty_max"), 2))
        thin_min_usd = _to_float(comc_cfg.get("verify_ebay_thin_min_usd"), 3.00)
        c_net = float(comc_floor.get("net_floor_usd") or 0.0)
        c_qty = int(comc_floor.get("qty") or 1)
        needs_l2_verify = (
            c_net >= verify_ebay_min
            or (c_qty <= thin_qty_max and c_net >= thin_min_usd)
            or pre_ival_usd >= 5.00
        )
        if not needs_l2_verify and c_qty >= 3:
            comc_fast_path_used = True

    if (
        not offline_only
        and allow_on_demand_comc_enrich
        and comc_enabled
        and comc_floor is not None
        and bool(comc_cfg.get("on_demand_page_enrich_enabled", True))
    ):
        c_url = str(comc_floor.get("comc_url") or "").strip()
        c_net_f = float(comc_floor.get("net_floor_usd") or 0.0)
        enrich_min = _to_float(comc_cfg.get("on_demand_page_min_usd"), 4.00)
        if c_url and (c_net_f >= enrich_min or force_refresh):
            try:
                from Core.comc_rss_engine import enrich_comc_card_page

                enr_res = enrich_comc_card_page(
                    norm_card,
                    comc_url=c_url,
                    transport=transport,
                    db_path=db_path,
                    policy=pol,
                    force=force_refresh,
                    now=reference_now,
                )
                if isinstance(enr_res, Mapping) and enr_res.get("ok") and isinstance(enr_res.get("active_asks"), list) and enr_res["active_asks"]:
                    comc_ask_ladder = list(enr_res["active_asks"])
            except Exception:
                pass
        if not comc_ask_ladder and isinstance(comc_floor.get("active_ask_ladder"), list):
            comc_ask_ladder = list(comc_floor["active_ask_ladder"])

    if not offline_only and not comc_fast_path_used:
        # Tier 1: 130point / eBay Sold (+ optional Auction Houses) + Strict Bidirectional Comp Gate
        raw_candidates = fetch_tier1_sold_listings(norm_card, transport=transport, provenance_sink=sites_queried)
        if enable_auction_houses:
            raw_candidates.extend(fetch_auction_house_comps(norm_card, transport=transport))
        accepted_comps, vetoed_comps = filter_and_trim_comps(norm_card, raw_candidates, reference_now=reference_now)
        for c in accepted_comps:
            c.setdefault("fetched_at", now_run_iso)
        for v in vetoed_comps:
            v.setdefault("bucket", "sold")
            v.setdefault("fetched_at", now_run_iso)
            v.setdefault("listing_fingerprint", _valuation_store.make_listing_fingerprint(v))
        _log_valuation_event(
            f"Tier1 Comp Gate raw={len(raw_candidates)} accepted={len(accepted_comps)} vetoed={len(vetoed_comps)} sku={norm_card['SKU'] or stack_key}",
            level="WARN" if (raw_candidates and not accepted_comps) else "INFO",
        )

        # Tier 2: eBay Browse Active Listings & Floor
        browse_info = fetch_tier2_ebay_browse_floor(
            norm_card,
            transport=transport,
            checklist_subsets=checklist_subsets,
            provenance_sink=sites_queried,
            is_background=is_background,
        )
        active_bin_floor = browse_info.get("active_bin_floor")
        active_bin_count = int(browse_info.get("active_bin_count") or 0)
        active_listings = list(browse_info.get("active_listings") or [])
        tier2_vetoed = list(browse_info.get("vetoed_listings") or [])

        # Tier 3a: Pop/Gem Waterfall (CardSightAI 0-quota first -> psacard.com public -> CompsAPI fallback)
        intrinsic_tier, _ = classify_card_intrinsic_floor(norm_card, policy=pol)
        if intrinsic_tier != "base_common" or accepted_comps or explicit_high_value:
            if _vault.get_secret("CARDSIGHT_API_KEY"):
                pop_info = fetch_cardsight_population(norm_card, transport=transport)
                psa10_pop = pop_info.get("psa10_pop")
                total_pop = pop_info.get("total_pop")
                gem_rate = pop_info.get("gem_rate")
            if total_pop is None:
                psa_pub = fetch_psa_public_pop(norm_card, transport=transport)
                if psa_pub.get("total_pop") is not None:
                    psa10_pop = psa_pub.get("psa10_pop")
                    total_pop = psa_pub.get("total_pop")
                    gem_rate = psa_pub.get("gem_rate")
            if total_pop is None and _vault.get_secret("COMPSAPI_API_KEY"):
                capi_pop = fetch_compsapi_pop_fallback(norm_card, transport=transport, db_path=db_path)
                if capi_pop.get("total_pop") is not None:
                    psa10_pop = capi_pop.get("psa10_pop")
                    total_pop = capi_pop.get("total_pop")
                    gem_rate = capi_pop.get("gem_rate")

        # CompSniper 3yr fallback ONLY when 90d sold comps == 0 and IVal/floor >= $5.00
        if not accepted_comps:
            pre_v2 = compute_valuation_math(
                norm_card,
                sold_comps=(),
                active_listings=active_listings,
                print_run_info=pack_odds_info,
                pop_stats={"psa10_pop": psa10_pop, "total_pop": total_pop, "gem_rate": gem_rate},
                policy=pol,
                reference_now=reference_now,
            )
            csniper = fetch_compsniper_3yr_history(
                norm_card,
                sold_90d_count=0,
                ival_usd=float(pre_v2.get("ival_usd") or 0.0),
                post_fee_value=float(pre_v2.get("fmv_usd") or 0.0),
                transport=transport,
                db_path=db_path,
            )
            if csniper.get("comps"):
                cs_acc, cs_vet = filter_and_trim_comps(norm_card, csniper["comps"], reference_now=reference_now)
                accepted_comps.extend(cs_acc)
                vetoed_comps.extend(cs_vet)

        # Tier 3b: Bulk or High-Value CardSightAI pricing fallback when sold comps == 0
        if accepted_comps:
            n_c = len(accepted_comps)
            source_label = f"✓ Verified Sold ({n_c})"
            confidence = "high" if n_c >= 4 else ("medium" if n_c >= 2 else "low_sample")
        elif bulk_cardsight_entry and _to_float(bulk_cardsight_entry.get("raw_price"), 0.0) > 0:
            fallback_val = _to_float(bulk_cardsight_entry.get("raw_price"), 0.0)
            fallback_anchor_info = {"anchor_usd": fallback_val, "fallback_tier": "CardSightAI_Bulk"}
            if _to_float(bulk_cardsight_entry.get("psa9_price"), 0.0) > 0:
                psa9_comps = [_to_float(bulk_cardsight_entry.get("psa9_price"), 0.0)]
            if _to_float(bulk_cardsight_entry.get("psa10_price"), 0.0) > 0:
                psa10_comps = [_to_float(bulk_cardsight_entry.get("psa10_price"), 0.0)]
            source_label = "CardSightAI Bulk"
            confidence = "catalog_index"
        elif _vault.get_secret("CARDSIGHT_API_KEY") and not _is_isolated_no_network_mode(transport):
            allowed, _ = can_spend_cardsight_quota(
                norm_card,
                is_bulk=False,
                explicit_high_value=explicit_high_value,
                db_path=db_path,
            )
            if allowed:
                cs_sec = _vault.get_secret("CARDSIGHT_API_KEY")
                cs_hdrs = {"Authorization": f"Bearer {cs_sec.reveal()}"} if cs_sec else {}
                req_single = {
                    "source": "cardsight_single",
                    "endpoint": "pricing.card",
                    "method": "GET",
                    "url": "https://api.cardsight.ai/v1/pricing/card",
                    "headers": cs_hdrs,
                    "card": norm_card,
                }
                if transport is not None:
                    resp = transport(req_single)
                else:
                    _throttle_cardsight_live()
                    try:
                        r_cs = requests.get(
                            req_single["url"],
                            headers=cs_hdrs,
                            params={
                                "set": norm_card["Set"],
                                "subset": norm_card["Subset"],
                                "card_number": norm_card["Card_Number"],
                                "player": norm_card["Player"],
                                "print_run": norm_card["Print_Run"],
                            },
                            timeout=10.0,
                        )
                        resp = r_cs.json() if r_cs.status_code == 200 else {}
                    except Exception:
                        resp = {}
                if isinstance(resp, Mapping) and _to_float(resp.get("raw_price"), 0.0) > 0:
                    increment_quota_usage("cardsight", 1, db_path=db_path)
                    fallback_val = _to_float(resp.get("raw_price"), 0.0)
                    fallback_anchor_info = {"anchor_usd": fallback_val, "fallback_tier": "CardSightAI"}
                    if _to_float(resp.get("psa9_price"), 0.0) > 0:
                        psa9_comps = [_to_float(resp.get("psa9_price"), 0.0)]
                    if _to_float(resp.get("psa10_price"), 0.0) > 0:
                        psa10_comps = [_to_float(resp.get("psa10_price"), 0.0)]
                    source_label = "CardSightAI Verified"
                    confidence = "catalog_index"

    # Inject COMC Level-1 Active Floor (or full On-Demand Ask Ladder) into Range 2
    if comc_floor is not None:
        if comc_ask_ladder:
            for idx_ask, ask_it in enumerate(comc_ask_ladder, start=1):
                net_a = _to_float(ask_it.get("net_floor_usd"), 0.0)
                if net_a <= 0.0:
                    continue
                active_listings.append({
                    "title": f"{comc_floor.get('set_name', '')} {comc_floor.get('subset_name', '')} #{comc_floor.get('card_number', '')} {comc_floor.get('player', '')} (COMC Ask #{idx_ask})".strip(),
                    "item_price": net_a,
                    "shipping_price": 0.0,
                    "total_price": net_a,
                    "raw_html_price_usd": _to_float(ask_it.get("raw_html_price_usd"), net_a),
                    "qty": 1,
                    "url": str(ask_it.get("url") or comc_floor.get("comc_url") or ""),
                    "source": "comc_card_page",
                })
        else:
            comc_active_entry = {
                "title": f"{comc_floor.get('set_name', '')} {comc_floor.get('subset_name', '')} #{comc_floor.get('card_number', '')} {comc_floor.get('player', '')} (COMC Floor Qty {comc_floor.get('qty', 1)})".strip(),
                "item_price": float(comc_floor["net_floor_usd"]),
                "shipping_price": 0.0,
                "total_price": float(comc_floor["net_floor_usd"]),
                "rss_price_usd": float(comc_floor["rss_price_usd"]),
                "shipping_deduction_usd": float(comc_floor["shipping_deduction_usd"]),
                "qty": int(comc_floor.get("qty") or 1),
                "url": str(comc_floor.get("comc_url") or ""),
                "source": "comc_rss",
            }
            active_listings.append(comc_active_entry)
        all_act_totals = [
            _to_float(it.get("total_price"), 0.0)
            for it in active_listings
            if _to_float(it.get("total_price"), 0.0) > 0.0
        ]
        if all_act_totals:
            active_bin_floor = round(min(all_act_totals), 2)
            active_bin_count = len(all_act_totals)

    # Tier 3c: Position-Locked 3-Tier Player Thesaurus fallback when exact sold comps == 0
    if not accepted_comps and fallback_val is None and enable_thesaurus:
        try:
            from Core.player_thesaurus import resolve_three_tier_comp_fallback

            th_res = resolve_three_tier_comp_fallback(
                norm_card,
                sold_comps=(),
                reference_now=reference_now,
                db_path=db_path,
                overrides_path=overrides_path,
                policy=pol,
            )
            if th_res.get("anchor_usd") and _to_float(th_res["anchor_usd"], 0.0) > 0:
                fallback_val = _to_float(th_res["anchor_usd"], 0.0)
                fallback_anchor_info = th_res
                source_label = f"🧬 {th_res['fallback_tier']}"
                confidence = str(th_res.get("confidence") or "thesaurus_low")
        except Exception:
            pass

    # Level-1 COMC Floor fallback when sold comps, CardSightAI & Thesaurus have no anchor
    if not accepted_comps and fallback_val is None and comc_floor is not None:
        fallback_val = float(comc_floor["net_floor_usd"])
        fallback_anchor_info = {"anchor_usd": fallback_val, "fallback_tier": "COMC_RSS_Floor"}
        source_label = f"🏷️ COMC Floor (Qty {int(comc_floor.get('qty') or 1)})"
        confidence = "comc_level1_floor"

    # 2D Cross-Player / Cross-Parallel Matrix Interpolation (or 1D intra-player curve)
    if (
        not accepted_comps
        and fallback_val is None
        and comc_floor is None
        and comc_enabled
        and bool(comc_cfg.get("cross_ratio_interpolation_enabled", True))
    ):
        try:
            from Core.comc_rss_engine import estimate_comc_cross_ratio_value

            cr_est = estimate_comc_cross_ratio_value(
                norm_card,
                db_path=db_path,
                max_age_days=int(_to_float(comc_cfg.get("max_cache_age_days"), 30) or 30),
                policy=pol,
                now=reference_now,
            )
            if isinstance(cr_est, Mapping) and _to_float(cr_est.get("estimated_usd"), 0.0) > 0.0:
                comc_cross_ratio_res = dict(cr_est)
                fallback_val = float(cr_est["estimated_usd"])
                fallback_anchor_info = {
                    "anchor_usd": fallback_val,
                    "fallback_tier": "COMC_Cross_Ratio",
                    **comc_cross_ratio_res,
                }
                if cr_est.get("method") == "comc_cross_ratio":
                    source_label = f"🧮 COMC Cross-Ratio ({int(cr_est.get('peer_count') or 0)} peers)"
                else:
                    source_label = "📈 COMC 1D Curve"
                confidence = str(cr_est.get("confidence") or "comc_matrix_low")
        except Exception:
            pass

    # Merge Tier 1 + Tier 2 vetoed comps and apply persistent manual include/exclude overrides
    all_vetoed_comps: list[dict[str, Any]] = []
    seen_vetoed_fps: set[str] = set()
    for v_item in [*vetoed_comps, *tier2_vetoed]:
        if not isinstance(v_item, Mapping):
            continue
        vd = dict(v_item)
        vd.setdefault("fetched_at", now_run_iso)
        vd.setdefault("bucket", "active" if str(vd.get("source") or "").lower() in ("ebay_browse", "comc_rss", "comc_card_page") else "sold")
        fp_v = _clean_str(vd.get("listing_fingerprint")) or _valuation_store.make_listing_fingerprint(vd)
        vd["listing_fingerprint"] = fp_v
        if fp_v not in seen_vetoed_fps:
            seen_vetoed_fps.add(fp_v)
            all_vetoed_comps.append(vd)
    vetoed_comps = all_vetoed_comps

    incl_vetoed_sold_fps = _valuation_store.get_manually_included_vetoed_fingerprints(stack_key, bucket="sold", db_path=db_path)
    incl_vetoed_act_fps = _valuation_store.get_manually_included_vetoed_fingerprints(stack_key, bucket="active", db_path=db_path)
    if incl_vetoed_sold_fps or incl_vetoed_act_fps:
        existing_acc_fps = {_valuation_store.make_listing_fingerprint(c) for c in accepted_comps if isinstance(c, Mapping)}
        existing_act_fps = {_valuation_store.make_listing_fingerprint(a) for a in active_listings if isinstance(a, Mapping)}
        for vd in vetoed_comps:
            fp_v = vd.get("listing_fingerprint") or _valuation_store.make_listing_fingerprint(vd)
            b_v = str(vd.get("bucket") or "sold").lower()
            if b_v == "sold" and fp_v in incl_vetoed_sold_fps:
                vd["user_included_override"] = True
                if fp_v not in existing_acc_fps:
                    promoted = dict(vd)
                    promoted["accepted"] = True
                    promoted["user_overridden_veto"] = True
                    accepted_comps.append(promoted)
                    existing_acc_fps.add(fp_v)
            elif b_v == "active" and fp_v in incl_vetoed_act_fps:
                vd["user_included_override"] = True
                if fp_v not in existing_act_fps:
                    promoted = dict(vd)
                    promoted["accepted"] = True
                    promoted["user_overridden_veto"] = True
                    active_listings.append(promoted)
                    existing_act_fps.add(fp_v)

    # Apply persistent per-listing user exclusions (Range 1 sold & Range 2 active)
    excl_sold_fps = _valuation_store.get_excluded_listing_fingerprints(stack_key, bucket="sold", db_path=db_path)
    excl_active_fps = _valuation_store.get_excluded_listing_fingerprints(stack_key, bucket="active", db_path=db_path)
    accepted_comps, included_sold_comps, excl_sold_cnt = _annotate_listings_with_exclusions(
        accepted_comps, excl_sold_fps
    )
    active_listings, included_active_listings, excl_active_cnt = _annotate_listings_with_exclusions(
        active_listings, excl_active_fps, default_source="ebay_browse"
    )
    inc_act_totals = [
        _to_float(it.get("total_price"), 0.0)
        for it in included_active_listings
        if _to_float(it.get("total_price"), 0.0) > 0.0
    ]
    if inc_act_totals:
        active_bin_floor = round(min(inc_act_totals), 2)
        active_bin_count = len(inc_act_totals)
    else:
        active_bin_floor = None
        active_bin_count = 0

    if not included_sold_comps and accepted_comps:
        # All sold comps were excluded by user: fall back cleanly to COMC/Thesaurus/IVal v2
        if fallback_val is None and comc_floor is not None:
            fallback_val = float(comc_floor["net_floor_usd"])
            fallback_anchor_info = {"anchor_usd": fallback_val, "fallback_tier": "COMC_RSS_Floor"}
            source_label = f"🏷️ COMC Floor (Qty {int(comc_floor.get('qty') or 1)})"
            confidence = "comc_level1_floor"
        elif fallback_val is None:
            source_label = "≈ Est. (IVal v2)"
            confidence = "ival_model"

    # Tier 4: Calibrated 5-factor IVal v2 when exact comps == 0 and no CardSightAI/Thesaurus/COMC anchor
    # (Do NOT overwrite calibrated IVal with legacy static intrinsic floor $0.75)
    if not included_sold_comps and fallback_val is None:
        source_label = "≈ Est. (IVal v2)"
        confidence = "ival_model"

    v2_math = compute_valuation_math(
        norm_card,
        sold_comps=included_sold_comps,
        active_listings=included_active_listings,
        fallback_anchor=fallback_anchor_info,
        print_run_info=pack_odds_info,
        pop_stats={"psa10_pop": psa10_pop, "total_pop": total_pop, "gem_rate": gem_rate},
        psa9_comps=psa9_comps,
        psa10_comps=psa10_comps,
        player_index=player_index_val,
        base_tier_override_usd=comc_base_tier_usd,
        comc_calibrated=comc_calibrated_flag,
        policy=pol,
        reference_now=reference_now,
    )

    # Flag COMC Ask Premium when COMC net floor exceeds realized sold median by >50%
    sold_med_val = _to_float((v2_math.get("completed_sales_range") or {}).get("median_usd"), 0.0)
    comc_floor_out = dict(comc_floor) if isinstance(comc_floor, Mapping) else None
    if comc_floor_out is not None and comc_ask_ladder:
        comc_floor_out["active_ask_ladder"] = list(comc_ask_ladder)
    if comc_floor_out is not None and sold_med_val > 0.0:
        ratio_thresh = max(1.0, _to_float(comc_cfg.get("comc_ask_premium_flag_ratio"), 1.50))
        net_f = float(comc_floor_out.get("net_floor_usd") or 0.0)
        if net_f > sold_med_val * ratio_thresh:
            ratio_actual = round(net_f / sold_med_val, 2)
            comc_floor_out["ask_premium_flagged"] = True
            comc_floor_out["ask_premium_ratio"] = ratio_actual
            audit_flags.append("comc_ask_premium")
            audit_notes.append(
                f"COMC Ask Premium: COMC net floor ${net_f:.2f} exceeds eBay Sold median ${sold_med_val:.2f} by {ratio_actual:.2f}x; sold comps govern FMV."
            )
        else:
            comc_floor_out["ask_premium_flagged"] = False

    # Record Level-1/3/4 provenance rows alongside Tier 1/2
    primary_query = build_comp_search_query(norm_card, include_negatives=False)
    if comc_enabled:
        sites_queried.append({
            "site": "COMC RSS",
            "status": "hit" if comc_floor is not None else "miss",
            "queries_used": [primary_query],
            "raw_count": int(comc_floor.get("qty") or 1) if comc_floor is not None else 0,
            "accepted_count": 1 if comc_floor is not None else 0,
            "vetoed_count": 0,
            "url": str((comc_floor or {}).get("comc_url") or ""),
            "fetched_at": now_run_iso,
        })
    if comc_ask_ladder:
        sites_queried.append({
            "site": "COMC Card Page",
            "status": "200",
            "queries_used": [str((comc_floor or {}).get("comc_url") or "")],
            "raw_count": len(comc_ask_ladder),
            "accepted_count": len(comc_ask_ladder),
            "vetoed_count": 0,
            "url": str((comc_floor or {}).get("comc_url") or ""),
            "fetched_at": now_run_iso,
        })
    if isinstance(fallback_anchor_info, Mapping) and "thesaurus" in str(fallback_anchor_info.get("fallback_tier") or "").lower():
        sites_queried.append({
            "site": "Player Thesaurus",
            "status": "hit",
            "queries_used": [norm_card["Player"]],
            "raw_count": len(fallback_anchor_info.get("synthesized_comps") or []),
            "accepted_count": len(fallback_anchor_info.get("synthesized_comps") or []),
            "vetoed_count": 0,
            "url": "",
            "fetched_at": now_run_iso,
        })
    sites_queried.append({
        "site": "IVal v2",
        "status": "computed",
        "queries_used": [stack_key],
        "raw_count": 1,
        "accepted_count": 1,
        "vetoed_count": 0,
        "url": "",
        "fetched_at": now_run_iso,
    })

    cross_links = build_cross_check_links(norm_card)
    cc_query = cross_links[0].get("query") if cross_links else primary_query
    ebay_auth_err = any(bool(s.get("auth_error")) for s in sites_queried if isinstance(s, Mapping))
    ebay_quota_exh = any(bool(s.get("quota_exhausted")) for s in sites_queried if isinstance(s, Mapping))
    search_provenance = {
        "priced_at_utc": now_run_iso,
        "card_query_primary": primary_query,
        "cross_check_query": cc_query,
        "sites_queried": sites_queried,
        "cross_check_links": cross_links,
    }

    extra_v2: dict[str, Any] = {
        "v2_valuation": v2_math,
        "active_listings": active_listings,
        "comc_floor": comc_floor_out,
        "comc_calibration": {
            "active": bool(comc_cal.get("active")),
            "set_median_net_usd": comc_cal.get("set_median_net_usd"),
            "sample_count": int(comc_cal.get("sample_count") or 0),
            "player_index": round(player_index_val, 4),
            "calibrated": comc_calibrated_flag,
        },
        "comc_fast_path_used": comc_fast_path_used,
        "comc_ask_ladder": comc_ask_ladder,
        "comc_cross_ratio": comc_cross_ratio_res,
        "audit_flags": audit_flags,
        "audit_notes": audit_notes,
        "search_provenance": search_provenance,
        "cross_check_links": cross_links,
        "cross_check_query": cc_query,
        "ebay_auth_error": ebay_auth_err,
        "ebay_quota_exhausted": ebay_quota_exh,
        "priced_at_utc": now_run_iso,
    }
    if fallback_anchor_info is not None:
        extra_v2["fallback_anchor"] = fallback_anchor_info

    payload = build_full_valuation_payload(
        norm_card,
        accepted_comps=accepted_comps,
        vetoed_comps=vetoed_comps,
        fallback_market_value=fallback_val,
        comp_source_label=source_label,
        comp_confidence=confidence,
        active_bin_floor=active_bin_floor,
        active_bin_count=active_bin_count,
        psa9_comps=psa9_comps,
        psa10_comps=psa10_comps,
        psa10_pop=psa10_pop,
        total_pop=total_pop,
        gem_rate=gem_rate,
        cache_hit=False,
        policy=pol,
        extra_fields=extra_v2,
    )
    payload["user_excluded_active_count"] = excl_active_cnt
    payload["user_excluded_sold_count"] = excl_sold_cnt
    payload["v2_source_rows"] = _valuation_store.build_v2_valuation_source_rows(norm_card, payload)

    # Optional Gemini 4 Neon/Hydrogen Escalation
    if enable_ai_escalation and not offline_only:
        try:
            from Core.valuation_ai_pipeline import run_valuation_ai_pipeline, should_escalate_to_ai

            esc = should_escalate_to_ai(
                ival_usd=float(v2_math.get("ival_usd") or 0.0),
                raw_market_usd=float(payload.get("Market_Value") or 0.0),
                active_floor_usd=float(active_bin_floor or 0.0),
                grading_net_ev=float(payload.get("Grading_Net_EV") or 0.0),
                sold_comps_90d=int((v2_math.get("completed_sales_range") or {}).get("sold_90d_count") or 0),
                disambiguation_confidence=str(confidence).upper() if str(confidence).upper() in ("HIGH", "MEDIUM", "LOW") else "HIGH",
            )
            if esc.get("escalate"):
                ai_res = run_valuation_ai_pipeline(
                    norm_card,
                    model_id=ai_model_id,
                    sold_comps=accepted_comps,
                    active_listings=active_listings,
                    pop_stats={"psa10_pop": psa10_pop, "total_pop": total_pop, "gem_rate": gem_rate},
                    transport=transport,
                    db_path=db_path,
                    policy=pol,
                    bypass_gate=True,
                )
                payload["ai_escalation"] = ai_res
        except Exception:
            pass

    # Record empirical scarcity anchor whenever verified sold comps priced a numbered card
    if accepted_comps and extract_print_run_int(norm_card):
        record_scarcity_anchor(norm_card, payload["Market_Value"], db_path=db_path)

    _write_stack_cache(norm_card, payload, db_path=db_path)
    if norm_card["SKU"]:
        record_card_valuation_audit(norm_card["SKU"], payload, db_path=db_path)

    return payload


def _recalculate_payload_with_exclusions(
    norm_card: Mapping[str, Any],
    base_payload: Mapping[str, Any],
    *,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    reference_now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Zero-network local recalculation of `base_payload` against current
    `valuation_listing_exclusions` for `stack_key`.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    stack_key = _clean_str(base_payload.get("stack_key")) or build_stack_cache_key(norm_card)
    excl_sold_fps = _valuation_store.get_excluded_listing_fingerprints(stack_key, bucket="sold", db_path=db_path)
    excl_active_fps = _valuation_store.get_excluded_listing_fingerprints(stack_key, bucket="active", db_path=db_path)
    incl_vetoed_sold_fps = _valuation_store.get_manually_included_vetoed_fingerprints(stack_key, bucket="sold", db_path=db_path)
    incl_vetoed_act_fps = _valuation_store.get_manually_included_vetoed_fingerprints(stack_key, bucket="active", db_path=db_path)

    raw_acc_list = [dict(c) for c in (base_payload.get("accepted_comps") or ()) if isinstance(c, Mapping)]
    raw_act_list = [dict(a) for a in (base_payload.get("active_listings") or ()) if isinstance(a, Mapping)]
    raw_vet_list = [dict(v) for v in (base_payload.get("vetoed_comps") or ()) if isinstance(v, Mapping)]

    acc_fps = {_valuation_store.make_listing_fingerprint(c) for c in raw_acc_list}
    act_fps = {_valuation_store.make_listing_fingerprint(a) for a in raw_act_list}
    for vd in raw_vet_list:
        fp_v = _clean_str(vd.get("listing_fingerprint")) or _valuation_store.make_listing_fingerprint(vd)
        vd["listing_fingerprint"] = fp_v
        b_v = str(vd.get("bucket") or "sold").lower()
        if b_v == "sold" and fp_v in incl_vetoed_sold_fps and fp_v not in excl_sold_fps:
            vd["user_included_override"] = True
            if fp_v not in acc_fps:
                promoted = dict(vd)
                promoted["accepted"] = True
                promoted["user_overridden_veto"] = True
                raw_acc_list.append(promoted)
                acc_fps.add(fp_v)
        elif b_v == "active" and fp_v in incl_vetoed_act_fps and fp_v not in excl_active_fps:
            vd["user_included_override"] = True
            if fp_v not in act_fps:
                promoted = dict(vd)
                promoted["accepted"] = True
                promoted["user_overridden_veto"] = True
                raw_act_list.append(promoted)
                act_fps.add(fp_v)
        else:
            vd["user_included_override"] = False

    ann_sold, inc_sold, excl_sold_cnt = _annotate_listings_with_exclusions(
        raw_acc_list,
        excl_sold_fps,
    )
    ann_act, inc_act, excl_act_cnt = _annotate_listings_with_exclusions(
        raw_act_list,
        excl_active_fps,
        default_source="ebay_browse",
    )

    inc_act_totals = [
        _to_float(it.get("total_price"), 0.0)
        for it in inc_act
        if _to_float(it.get("total_price"), 0.0) > 0.0
    ]
    active_bin_floor = round(min(inc_act_totals), 2) if inc_act_totals else None
    active_bin_count = len(inc_act_totals)

    comc_floor = base_payload.get("comc_floor") if isinstance(base_payload.get("comc_floor"), Mapping) else None
    comc_cal = base_payload.get("comc_calibration") if isinstance(base_payload.get("comc_calibration"), Mapping) else {}
    comc_base_tier = _to_float(comc_cal.get("set_median_net_usd"), 0.0) if comc_cal.get("active") else None
    if comc_base_tier is not None and comc_base_tier <= 0.0:
        comc_base_tier = None
    player_idx = _to_float(comc_cal.get("player_index"), 1.0) or 1.0
    comc_calibrated = bool(comc_cal.get("calibrated", False))

    fallback_anchor_info = dict(base_payload["fallback_anchor"]) if isinstance(base_payload.get("fallback_anchor"), Mapping) else None
    fallback_val = _to_float(fallback_anchor_info.get("anchor_usd"), 0.0) if fallback_anchor_info else None
    if fallback_val is not None and fallback_val <= 0.0:
        fallback_val = None

    if inc_sold:
        n_c = len(inc_sold)
        source_label = f"✓ Verified Sold ({n_c})"
        confidence = "high" if n_c >= 4 else ("medium" if n_c >= 2 else "low_sample")
    elif fallback_anchor_info is not None and fallback_val is not None:
        fb_tier = _clean_str(fallback_anchor_info.get("fallback_tier"))
        if fb_tier == "COMC_RSS_Floor":
            source_label = f"🏷️ COMC Floor (Qty {int((comc_floor or {}).get('qty') or 1)})"
            confidence = "comc_level1_floor"
        elif fb_tier == "COMC_Cross_Ratio":
            source_label = f"🧮 COMC Cross-Ratio ({int(fallback_anchor_info.get('peer_count') or 0)} peers)"
            confidence = str(fallback_anchor_info.get("confidence") or "comc_matrix_low")
        elif "thesaurus" in fb_tier.lower():
            source_label = f"🧬 {fb_tier}"
            confidence = str(fallback_anchor_info.get("confidence") or "thesaurus_low")
        else:
            source_label = _clean_str(base_payload.get("Comp_Source") or base_payload.get("Valuation_Source")) or fb_tier or "≈ Est. (Model)"
            confidence = _clean_str(base_payload.get("Comp_Confidence")) or "model_estimate"
    elif comc_floor is not None and _to_float(comc_floor.get("net_floor_usd"), 0.0) > 0.0:
        fallback_val = float(comc_floor["net_floor_usd"])
        fallback_anchor_info = {"anchor_usd": fallback_val, "fallback_tier": "COMC_RSS_Floor"}
        source_label = f"🏷️ COMC Floor (Qty {int(comc_floor.get('qty') or 1)})"
        confidence = "comc_level1_floor"
    else:
        source_label = "≈ Est. (IVal v2)"
        confidence = "ival_model"

    psa9_comps = [_to_float(base_payload.get("Projected_PSA9"), 0.0)] if _to_float(base_payload.get("Projected_PSA9"), 0.0) > 0 else ()
    psa10_comps = [_to_float(base_payload.get("Projected_PSA10"), 0.0)] if _to_float(base_payload.get("Projected_PSA10"), 0.0) > 0 else ()
    psa10_pop = base_payload.get("psa10_pop")
    total_pop = base_payload.get("total_pop")
    gem_rate = base_payload.get("gem_rate")

    v2_math = compute_valuation_math(
        norm_card,
        sold_comps=inc_sold,
        active_listings=inc_act,
        fallback_anchor=fallback_anchor_info,
        pop_stats={"psa10_pop": psa10_pop, "total_pop": total_pop, "gem_rate": gem_rate},
        psa9_comps=psa9_comps,
        psa10_comps=psa10_comps,
        player_index=player_idx,
        base_tier_override_usd=comc_base_tier,
        comc_calibrated=comc_calibrated,
        policy=pol,
        reference_now=reference_now,
    )

    extra_fields: dict[str, Any] = {
        "v2_valuation": v2_math,
        "active_listings": ann_act,
        "user_excluded_active_count": excl_act_cnt,
        "user_excluded_sold_count": excl_sold_cnt,
    }
    for carry_key in (
        "comc_floor",
        "comc_calibration",
        "comc_fast_path_used",
        "comc_ask_ladder",
        "comc_cross_ratio",
        "audit_flags",
        "audit_notes",
        "ai_deep_comp",
        "ai_escalation",
        "lateral_comps",
        "rationale",
        "disambiguation_confidence",
        "search_provenance",
        "cross_check_links",
        "priced_at_utc",
    ):
        if carry_key in base_payload and base_payload.get(carry_key) is not None:
            extra_fields[carry_key] = base_payload[carry_key]
    if fallback_anchor_info is not None:
        extra_fields["fallback_anchor"] = fallback_anchor_info

    rebuilt = build_full_valuation_payload(
        norm_card,
        accepted_comps=ann_sold,
        vetoed_comps=raw_vet_list,
        fallback_market_value=fallback_val,
        comp_source_label=source_label,
        comp_confidence=confidence,
        active_bin_floor=active_bin_floor,
        active_bin_count=active_bin_count,
        psa9_comps=psa9_comps,
        psa10_comps=psa10_comps,
        psa10_pop=psa10_pop,
        total_pop=total_pop,
        gem_rate=gem_rate,
        cache_hit=bool(base_payload.get("cache_hit", False)),
        cached_at=_clean_str(base_payload.get("cached_at")) or None,
        expires_at=_clean_str(base_payload.get("expires_at")) or None,
        policy=pol,
        extra_fields=extra_fields,
    )
    rebuilt["user_excluded_active_count"] = excl_act_cnt
    rebuilt["user_excluded_sold_count"] = excl_sold_cnt
    rebuilt["v2_source_rows"] = _valuation_store.build_v2_valuation_source_rows(norm_card, rebuilt)
    return rebuilt


def recalculate_card_valuation_from_audit(
    sku: str,
    *,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    inventory_file: Optional[Path | str] = None,
    meta_sidecar_path: Optional[Path | str] = None,
    batch_name: str = "",
    batches_dir: Optional[Path | str] = None,
    history_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Re-applies `valuation_listing_exclusions` to stored `accepted_comps` and `active_listings`
    for `sku` and re-runs deterministic `compute_valuation_math()` with ZERO network calls.
    Updates `card_valuation_audit`, `valuation_stack_cache`, `inventory_valuation_meta.json`,
    and `Inventory.csv` (preserving `manual_tier_override`, `Shipping_Tier`, `Cache_TTL_Tier`,
    and UTC `+00:00` `Last_Priced_At`).
    """
    sku_clean = _clean_str(sku)
    if not sku_clean:
        return {"ok": False, "error": "missing_sku", "message": "SKU is required."}

    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    inv_rec, audit_dict = _find_card_record_for_sku(sku_clean, db_path=db_path)

    # Also check batch manifest if batch_name was passed or inv_rec wasn't found
    batch_rec: Optional[dict[str, Any]] = None
    eff_batch = _clean_str(batch_name)
    eff_batches_dir = Path(batches_dir) if batches_dir is not None else _cfg.get_live_batches_dir()
    if eff_batch and eff_batches_dir.is_dir():
        man_p = eff_batches_dir / eff_batch / "Batch_Inventory_Manifest.csv"
        if man_p.is_file():
            try:
                import pandas as pd

                df_b = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                for _, r_b in df_b.iterrows():
                    if _clean_str(r_b.get("SKU")).upper() == sku_clean.upper():
                        batch_rec = r_b.to_dict()
                        break
            except Exception:
                pass

    card_src = batch_rec or inv_rec
    if card_src is None and audit_dict is None:
        return {"ok": False, "error": "not_found", "message": f"No card or audit found for SKU {sku_clean}"}

    norm_card = normalize_card_input(card_src or {"SKU": sku_clean})
    if audit_dict is None:
        audit_dict = price_single_card(norm_card, offline_only=True, db_path=db_path, policy=pol)

    rebuilt = _recalculate_payload_with_exclusions(
        norm_card,
        audit_dict,
        db_path=db_path,
        policy=pol,
    )

    # Preserve existing manual_tier_override / Shipping_Tier / Cache_TTL_Tier
    import cli as _cli_mod
    from Core.database import sanitize_inventory_csv_columns

    eff_meta_path = Path(meta_sidecar_path) if meta_sidecar_path is not None else _cli_mod.get_inventory_valuation_meta_path()
    existing_meta_map = _cli_mod.load_inventory_valuation_meta(eff_meta_path) if eff_meta_path.is_file() else {}
    existing_sku_meta = dict(existing_meta_map.get(sku_clean) or {})

    csv_u, ext_u = _cli_mod.normalize_priced_card_fields(norm_card, rebuilt)
    if existing_sku_meta.get("manual_tier_override") and _to_float(existing_sku_meta.get("applied_tier_price"), 0.0) > 0.0:
        kept_price = round(float(existing_sku_meta["applied_tier_price"]), 2)
        csv_u["Rec_Sale_Price"] = f"{kept_price:.2f}"
        ext_u["Suggested_List_Price"] = kept_price
        ext_u["applied_tier"] = existing_sku_meta.get("applied_tier", "")
        ext_u["applied_tier_price"] = kept_price
        ext_u["manual_tier_override"] = True
        rebuilt["Rec_Sale_Price"] = kept_price
        rebuilt["Suggested_List_Price"] = kept_price
        rebuilt["manual_tier_override"] = True
    for keep_k in ("Shipping_Tier", "Cache_TTL_Tier"):
        if _clean_str(existing_sku_meta.get(keep_k)):
            ext_u[keep_k] = existing_sku_meta[keep_k]
            if keep_k in csv_u:
                csv_u[keep_k] = str(existing_sku_meta[keep_k])
            rebuilt[keep_k] = existing_sku_meta[keep_k]

    _write_stack_cache(norm_card, rebuilt, db_path=db_path)
    record_card_valuation_audit(sku_clean, rebuilt, db_path=db_path)

    # Persist scalar columns cleanly to Inventory.csv (never nested dicts/arrays)
    eff_inv_path = Path(inventory_file) if inventory_file is not None else _cfg.get_live_inventory_file()
    updated_card = {**norm_card, **csv_u, **ext_u}
    if not eff_batch and eff_inv_path.is_file():
        import pandas as pd

        inv_lock = eff_inv_path.with_suffix(".csv.lock")
        with _cfg.interprocess_file_lock(inv_lock):
            df_i = pd.read_csv(eff_inv_path, dtype=str, keep_default_na=False)
            df_i = sanitize_inventory_csv_columns(df_i)
            changed_inv = False
            for i_r, r_i in df_i.iterrows():
                if _clean_str(r_i.get("SKU")).upper() == sku_clean.upper():
                    for ck, cv in csv_u.items():
                        if isinstance(cv, (dict, list)):
                            continue
                        if ck not in df_i.columns:
                            df_i[ck] = ""
                        df_i.at[i_r, ck] = str(cv)
                    changed_inv = True
                    updated_card = {**r_i.to_dict(), **csv_u, **ext_u}
            if changed_inv:
                _cfg.atomic_write_text(eff_inv_path, df_i.to_csv(index=False), encoding="utf-8-sig")
        _cli_mod.upsert_inventory_valuation_meta({sku_clean: ext_u}, eff_meta_path)
    elif eff_batch and eff_batches_dir.is_dir():
        b_dir = eff_batches_dir / eff_batch
        man_p = b_dir / "Batch_Inventory_Manifest.csv"
        if man_p.is_file():
            import pandas as pd

            with _cfg.interprocess_file_lock(b_dir / ".manifest_flush.lock"):
                df_b = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                changed_b = False
                for i_r, r_b in df_b.iterrows():
                    if _clean_str(r_b.get("SKU")).upper() == sku_clean.upper():
                        for ck, cv in csv_u.items():
                            if isinstance(cv, (dict, list)):
                                continue
                            if ck not in df_b.columns:
                                df_b[ck] = ""
                            df_b.at[i_r, ck] = str(cv)
                        changed_b = True
                        updated_card = {**r_b.to_dict(), **csv_u, **ext_u}
                if changed_b:
                    _cfg.atomic_write_text(man_p, df_b.to_csv(index=False), encoding="utf-8-sig")
                meta_p = b_dir / "batch_items_metadata.json"
                cur_bm: dict[str, dict[str, Any]] = {}
                if meta_p.is_file():
                    try:
                        rm = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                        if isinstance(rm, dict):
                            cur_bm = {str(k).strip(): dict(v) for k, v in rm.items() if isinstance(v, dict)}
                    except Exception:
                        cur_bm = {}
                m_entry = dict(cur_bm.get(sku_clean) or {})
                m_entry.update(ext_u)
                cur_bm[sku_clean] = m_entry
                _cfg.atomic_write_text(meta_p, json.dumps(cur_bm, indent=2, ensure_ascii=False), encoding="utf-8")

    excl_act_cnt = int(rebuilt.get("user_excluded_active_count") or 0)
    excl_sold_cnt = int(rebuilt.get("user_excluded_sold_count") or 0)
    _valuation_store.record_v2_valuation_history_snapshot(
        sku_clean,
        norm_card,
        rebuilt,
        note=f"Recalculated ({excl_act_cnt} active, {excl_sold_cnt} sold excluded)",
        force=True,
        history_path=history_path,
    )

    return {
        "ok": True,
        "success": True,
        "sku": sku_clean,
        "stack_key": rebuilt.get("stack_key") or build_stack_cache_key(norm_card),
        "excluded_count": excl_act_cnt + excl_sold_cnt,
        "user_excluded_active_count": excl_act_cnt,
        "user_excluded_sold_count": excl_sold_cnt,
        "audit": rebuilt,
        "updated_card": updated_card,
    }


def price_card_batch(
    cards: Sequence[Mapping[str, Any]],
    *,
    force_refresh: bool = False,
    offline_only: bool = False,
    use_cardsight_bulk: bool = False,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    enable_auction_houses: bool = False,
    enable_thesaurus: bool = True,
    enable_ai_escalation: bool = False,
    ai_model_id: str = "gemini-4-hydrogen",
    checklist_subsets: Optional[Sequence[str]] = None,
    overrides_path: Optional[Path | str] = None,
    comc_fast_path: bool = True,
) -> dict[str, Any]:
    """
    Stack-deduplicated batch valuation:
    Groups identical `(Set, Subset_Parallel, Card_Number, Condition_Bucket, Rip_Status)` stacks so
    10 copies of a card trigger 1 lookup, then adapts & records per-SKU audit rows.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    if not cards:
        return {
            "ok": True,
            "total_cards": 0,
            "unique_stacks": 0,
            "cache_hits": 0,
            "network_lookups": 0,
            "results": [],
            "results_by_sku": {},
            "quota_status": get_quota_status(db_path=db_path),
        }

    groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for idx, raw_card in enumerate(cards):
        nc = normalize_card_input(raw_card)
        sk = build_stack_cache_key(nc)
        groups.setdefault(sk, []).append((idx, nc))

    # Prioritize stacks with Needs_Revalue=True first
    def _stack_needs_revalue(members: list[tuple[int, dict[str, Any]]]) -> bool:
        return any(
            str(m[1].get("Needs_Revalue") or m[1].get("needs_revalue") or "").strip().lower() in ("true", "1", "yes")
            for m in members
        )

    ordered_groups = sorted(
        groups.items(),
        key=lambda kv: (0 if _stack_needs_revalue(kv[1]) else 1),
    )

    bulk_map: dict[str, dict[str, Any]] = {}
    if use_cardsight_bulk and not offline_only:
        reps = [members[0][1] for _, members in ordered_groups]
        bulk_map = fetch_cardsight_bulk_pricing(reps, transport=transport, db_path=db_path)

    ordered_results: list[Optional[dict[str, Any]]] = [None] * len(cards)
    results_by_sku: dict[str, dict[str, Any]] = {}
    cache_hits = 0
    network_lookups = 0

    total_stacks = len(ordered_groups)
    for stack_idx, (sk, members) in enumerate(ordered_groups, start=1):
        rep_idx, rep_card = members[0]
        rep_result = price_single_card(
            rep_card,
            force_refresh=force_refresh,
            offline_only=offline_only,
            bulk_cardsight_entry=bulk_map.get(sk),
            transport=transport,
            db_path=db_path,
            policy=pol,
            enable_auction_houses=enable_auction_houses,
            enable_thesaurus=enable_thesaurus,
            enable_ai_escalation=enable_ai_escalation,
            ai_model_id=ai_model_id,
            checklist_subsets=checklist_subsets,
            overrides_path=overrides_path,
            comc_fast_path=comc_fast_path,
            allow_on_demand_comc_enrich=False,
            is_background=len(ordered_groups) > 5,
        )
        if progress_cb is not None:
            try:
                prov_d = rep_result.get("search_provenance") if isinstance(rep_result.get("search_provenance"), Mapping) else {}
                sites_q = prov_d.get("sites_queried") if isinstance(prov_d.get("sites_queried"), list) else []
                sites_str = ",".join(
                    f"{s.get('site')}:{s.get('status')}" for s in sites_q if isinstance(s, Mapping)
                ) or ("cache" if rep_result.get("cache_hit") else "local")
                q_str = str(prov_d.get("card_query_primary") or f"{rep_card['Set']} #{rep_card['Card_Number']} {rep_card['Player']}").strip()
                sold_cnt = len([c for c in (rep_result.get("accepted_comps") or []) if not (isinstance(c, Mapping) and c.get("user_excluded"))])
                act_cnt = len([a for a in (rep_result.get("active_listings") or []) if not (isinstance(a, Mapping) and a.get("user_excluded"))])
                mkt_val_f = _to_float(rep_result.get("Market_Value") or rep_result.get("Raw_Price"), 0.0)
                sub_lbl = rep_card["Subset"] or "Base"
                verbose_msg = (
                    f"[{stack_idx}/{total_stacks}] {rep_card['Set']} #{rep_card['Card_Number']} "
                    f"{rep_card['Player']} [{sub_lbl}] | sites={sites_str} | query={q_str} | "
                    f"sold={sold_cnt} active={act_cnt} -> ${mkt_val_f:.2f}"
                )
                progress_cb(stack_idx, total_stacks, verbose_msg)
            except Exception:
                pass
        if rep_result.get("cache_hit"):
            cache_hits += len(members)
        else:
            network_lookups += 1
            if len(members) > 1:
                cache_hits += len(members) - 1

        ordered_results[rep_idx] = rep_result
        if rep_card["SKU"]:
            results_by_sku[rep_card["SKU"]] = rep_result

        for copy_idx, copy_card in members[1:]:
            adapted = _adapt_cached_payload_for_card(rep_result, copy_card, policy=pol)
            ordered_results[copy_idx] = adapted
            if copy_card["SKU"]:
                record_card_valuation_audit(copy_card["SKU"], adapted, db_path=db_path)
                results_by_sku[copy_card["SKU"]] = adapted

    final_list = [r for r in ordered_results if r is not None]
    return {
        "ok": True,
        "total_cards": len(cards),
        "unique_stacks": total_stacks,
        "cache_hits": cache_hits,
        "network_lookups": network_lookups,
        "results": final_list,
        "results_by_sku": results_by_sku,
        "quota_status": get_quota_status(db_path=db_path),
    }


def get_card_valuation_audit(
    sku: str,
    card_fallback: Optional[Mapping[str, Any]] = None,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Returns full Comp Audit & Grading ROI payload for `sku` (`accepted_comps`, `vetoed_comps` with
    exact `veto_reason`, `Cache_TTL_Tier`, `Shipping_Tier`, `Net_Pocket_Profit`, and `PSA 9 / PSA 10` EV).
    """
    clean_sku = _clean_str(sku)
    if clean_sku:
        target_db = get_valuation_db_path(db_path)
        if target_db.is_file() and target_db.stat().st_size > 0:
            try:
                with _connect_sqlite(target_db, read_only=True) as conn:
                    row = conn.execute(
                        "SELECT audit_json, updated_at FROM card_valuation_audit WHERE sku = ?",
                        (clean_sku,),
                    ).fetchone()
                    if row:
                        try:
                            parsed = json.loads(row["audit_json"])
                            parsed["audit_updated_at"] = row["updated_at"]
                            return parsed
                        except Exception:
                            pass
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                    raise

    if isinstance(card_fallback, Mapping):
        fb_card = dict(card_fallback)
        if clean_sku and not fb_card.get("SKU"):
            fb_card["SKU"] = clean_sku
        return price_single_card(fb_card, offline_only=True, db_path=db_path)

    return {
        "SKU": clean_sku,
        "found": False,
        "accepted_comps": [],
        "vetoed_comps": [],
        "error": f"No valuation audit found for SKU {clean_sku!r}",
    }


def apply_valuation_to_inventory_and_batches(
    results_by_sku: Mapping[str, Mapping[str, Any]],
    *,
    inventory_path: Optional[Path] = None,
    batch_manifest_path: Optional[Path] = None,
) -> dict[str, int]:
    """
    Persists canonical valuation columns (`Raw_Price`, `Rec_Sale_Price`, `Min_Sale_Price`,
    `Valuation_Source`, `PSA_9_Price`, `BGS_9_5_Price`, `PSA_10_Price`, `Est_Graded_PSA`,
    `Est_Graded_BGS`, `EV_PSA`, `EV_BGS`, `Best_Grader`, `Max_Net_Gain`, `Recommended_Action`,
    plus optional `Rip_Status` / `Shipping_Tier` when present) onto CSV files safely.
    """
    import pandas as pd

    canonical_cols = (
        "Raw_Price",
        "Valuation_Source",
        "Min_Sale_Price",
        "Rec_Sale_Price",
        "PSA_9_Price",
        "BGS_9_5_Price",
        "PSA_10_Price",
        "Est_Graded_PSA",
        "Est_Graded_BGS",
        "EV_PSA",
        "EV_BGS",
        "Best_Grader",
        "Max_Net_Gain",
        "Recommended_Action",
    )
    optional_cols = ("Rip_Status", "Shipping_Tier", "Net_Pocket_Profit", "Cache_TTL_Tier")
    updated_inv = 0
    updated_batch = 0

    def _apply_to_csv(csv_path: Path) -> int:
        if not csv_path.exists():
            return 0
        lock_path = csv_path.with_suffix(csv_path.suffix + ".lock")
        with _cfg.interprocess_file_lock(lock_path):
            df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
            if "SKU" not in df.columns or df.empty:
                return 0
            count = 0
            for col in canonical_cols:
                if col not in df.columns:
                    df[col] = ""
            for idx, row_sku in df["SKU"].items():
                s_key = str(row_sku).strip()
                res = results_by_sku.get(s_key)
                if not res:
                    continue
                for col in canonical_cols:
                    if col in res and res[col] is not None:
                        df.at[idx, col] = str(res[col])
                for ocol in optional_cols:
                    if ocol in df.columns and ocol in res and res[ocol] is not None:
                        df.at[idx, ocol] = str(res[ocol])
                count += 1
            if count > 0:
                _cfg.atomic_write_text(csv_path, df.to_csv(index=False), encoding="utf-8-sig")
            return count

    if inventory_path is not None:
        updated_inv = _apply_to_csv(Path(inventory_path))
    if batch_manifest_path is not None:
        bm_path = Path(batch_manifest_path)
        updated_batch = _apply_to_csv(bm_path)
        meta_path = bm_path.parent / "batch_items_metadata.json"
        if meta_path.exists():
            try:
                with _cfg.interprocess_file_lock(meta_path.with_suffix(".json.lock")):
                    meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                    if isinstance(meta, dict):
                        mut = False
                        items_dict = meta.get("items") if isinstance(meta.get("items"), dict) else meta
                        for s_key, res in results_by_sku.items():
                            if s_key in items_dict and isinstance(items_dict[s_key], dict):
                                for k_sem in (
                                    "Rip_Status",
                                    "Is_Rip_Card",
                                    "Shipping_Tier",
                                    "Shipping_Cost_Est",
                                    "Net_Pocket_Profit",
                                    "Grading_Net_EV",
                                    "Grading_ROI_Pct",
                                    "Cache_TTL_Tier",
                                    "Comp_Count",
                                    "Comp_Confidence",
                                ):
                                    if k_sem in res:
                                        items_dict[s_key][k_sem] = res[k_sem]
                                mut = True
                        if mut:
                            _cfg.atomic_write_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass

    return {"inventory_rows_updated": updated_inv, "batch_rows_updated": updated_batch}


# ==============================================================================
# Active-Market Pricing & Batch Refresh (v0.29.0-beta.9 Contract C7)
# ==============================================================================
def _load_active_inventory_records() -> list[dict[str, Any]]:
    import pandas as pd

    inv_path = _cfg.get_live_inventory_file()
    if not inv_path.exists():
        return []
    try:
        df = pd.read_csv(inv_path, dtype=str, keep_default_na=False)
    except Exception:
        return []
    if df.empty:
        return []
    records: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        rec = row.to_dict()
        if _clean_str(rec.get("Status")).lower() == "sold":
            continue
        records.append(rec)
    return records


def _find_inventory_record_by_sku(sku: str) -> Optional[dict[str, Any]]:
    import pandas as pd

    sku_clean = _clean_str(sku)
    if not sku_clean:
        return None
    inv_path = _cfg.get_live_inventory_file()
    if inv_path.exists():
        try:
            df = pd.read_csv(inv_path, dtype=str, keep_default_na=False)
            if not df.empty and "SKU" in df.columns:
                sku_up = sku_clean.upper()
                for _, row in df.iterrows():
                    if _clean_str(row.get("SKU")).upper() == sku_up:
                        return row.to_dict()
        except Exception:
            pass
    return None


def _find_card_record_for_sku(
    sku: str,
    *,
    db_path: Optional[Path | str] = None,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Resolves `(card_dict, audit_dict)` from Inventory.csv and/or `card_valuation_audit`."""
    sku_clean = _clean_str(sku)
    if not sku_clean:
        return None, None

    inv_rec = _find_inventory_record_by_sku(sku_clean)
    audit_dict: Optional[dict[str, Any]] = None

    target_db = get_valuation_db_path(db_path)
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _connect_sqlite(target_db, read_only=True) as conn:
                row = conn.execute(
                    "SELECT audit_json, updated_at FROM card_valuation_audit WHERE sku = ?",
                    (sku_clean,),
                ).fetchone()
                if row:
                    try:
                        parsed = json.loads(row["audit_json"])
                        if isinstance(parsed, dict):
                            parsed["audit_updated_at"] = row["updated_at"]
                            audit_dict = parsed
                    except Exception:
                        pass
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                raise

    if inv_rec is not None:
        return inv_rec, audit_dict

    if audit_dict and isinstance(audit_dict.get("card_summary"), Mapping):
        summary = dict(audit_dict["card_summary"])
        summary.setdefault("SKU", sku_clean)
        for key in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price", "Suggested_List_Price"):
            if audit_dict.get(key) is not None:
                summary[key] = audit_dict[key]
        return summary, audit_dict

    return None, audit_dict


def _extract_sold_baseline_inputs(
    norm_card: Mapping[str, Any],
    audit_dict: Optional[Mapping[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
) -> tuple[list[float], list[float], Optional[float]]:
    """Extracts `(sold_prices, sold_weights, fallback_sold_price)` for a card."""
    sold_prices: list[float] = []
    sold_weights: list[float] = []

    def _consume_comps(comps: Any) -> None:
        if not isinstance(comps, list):
            return
        for c in comps:
            if not isinstance(c, Mapping):
                continue
            p = _to_float(c.get("item_price") if c.get("item_price") is not None else c.get("price"), -1.0)
            if p > 0.0:
                sold_prices.append(round(p, 2))
                sold_weights.append(max(_to_float(c.get("recency_weight"), 1.0), 0.0001))

    if isinstance(audit_dict, Mapping):
        _consume_comps(audit_dict.get("accepted_comps"))

    if not sold_prices:
        stack_key = build_stack_cache_key(norm_card)
        target_db = get_valuation_db_path(db_path)
        if target_db.is_file() and target_db.stat().st_size > 0:
            try:
                with _connect_sqlite(target_db, read_only=True) as conn:
                    row = conn.execute(
                        "SELECT payload_json FROM valuation_stack_cache WHERE stack_key = ?",
                        (stack_key,),
                    ).fetchone()
                    if row:
                        try:
                            cached = json.loads(row["payload_json"])
                            if isinstance(cached, Mapping):
                                _consume_comps(cached.get("accepted_comps"))
                        except Exception:
                            pass
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower() and "no such column" not in str(exc).lower():
                    raise

    if not sold_prices:
        try:
            from Core.comp_provenance import load_comp_provenance
            from Core.market_engine import build_comp_key

            prov_store = load_comp_provenance()
            c_key = build_comp_key(
                norm_card.get("Set", ""),
                norm_card.get("Subset", "Base"),
                norm_card.get("Card_Number", ""),
                norm_card.get("Player", ""),
                print_run=norm_card.get("Print_Run", ""),
            )
            entry = prov_store.get(c_key)
            if isinstance(entry, Mapping):
                _consume_comps(entry.get("comps_used"))
        except Exception:
            pass

    fallback_price: Optional[float] = None
    for cand_key in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price", "Suggested_List_Price"):
        val = _to_float(norm_card.get(cand_key), 0.0)
        if val > 0.0:
            fallback_price = round(val, 2)
            break
    if fallback_price is None and isinstance(audit_dict, Mapping):
        for cand_key in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price"):
            val = _to_float(audit_dict.get(cand_key), 0.0)
            if val > 0.0:
                fallback_price = round(val, 2)
                break

    return sold_prices, sold_weights, fallback_price


def _normalize_active_items_for_card(
    norm_card: Mapping[str, Any],
    raw_items: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Filters active Browse API items through the strict comp gate and retains total BIN price."""
    accepted_items: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, Mapping):
            continue
        base_p = it.get("item_price")
        if base_p is None and isinstance(it.get("price"), Mapping):
            base_p = it["price"].get("value")
        elif base_p is None:
            base_p = it.get("price")
        ship_p = _market_engine.extract_ebay_item_shipping_cost(it)
        cand = {
            "title": it.get("title", ""),
            "item_price": base_p,
            "shipping_price": ship_p,
            "url": it.get("url") or it.get("itemWebUrl") or "",
        }
        ev = evaluate_comp_candidate(norm_card, cand)
        if ev.get("accepted"):
            total_p = round(float(ev["item_price"]) + float(ev["shipping_price"]), 2)
            accepted_items.append(
                {
                    "title": ev["title"],
                    "item_price": ev["item_price"],
                    "shipping_price": ev["shipping_price"],
                    "total_price": total_p,
                    "url": ev["url"],
                }
            )
    return accepted_items


def build_active_market_pricing(
    sku: str,
    force: bool = False,
    *,
    db_path: Optional[Path | str] = None,
    transport: Optional[Callable[..., Any]] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Builds the C7 active-market pricing blend for `sku`:
    - Checks SQLite `ebay_active_market_cache` (default 48h TTL, configurable 24–72h) unless `force=True`.
    - On cache miss, queries eBay Browse API (`category_ids=212`, `filter=buyingOptions:{FIXED_PRICE}`,
      `sort=price`, `X-EBAY-C-ENDUSERCTX: contextualLocation=country=US`), includes shipping in BIN total,
      tracks daily budget (5,000/day), trims bottom 10% / top 15% outliers, and blends against sold comps.
    """
    sku_clean = _clean_str(sku)
    if not sku_clean:
        return {"ok": False, "error": "missing_sku", "message": "sku is required"}

    card_rec, audit_dict = _find_card_record_for_sku(sku_clean, db_path=db_path)
    if card_rec is None:
        return {
            "ok": False,
            "error": "sku_not_found",
            "message": f"SKU {sku_clean!r} not found in Inventory or valuation audit",
            "sku": sku_clean,
        }

    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    am_cfg = pol.get("active_market", DEFAULT_PRICING_POLICY["active_market"])
    cat_ids = _clean_str(am_cfg.get("ebay_category_ids")) or _market_engine.EBAY_TRADING_CARDS_CATEGORY_ID
    ttl_hours = _valuation_store.clamp_active_market_ttl_hours(am_cfg.get("cache_ttl_hours"))
    daily_budget = max(int(_to_float(am_cfg.get("daily_budget"), _valuation_store.EBAY_BROWSE_DAILY_BUDGET)), 1)
    trim_bot = _to_float(am_cfg.get("trim_bottom_pct"), 0.10)
    trim_top = _to_float(am_cfg.get("trim_top_pct"), 0.15)
    policy_version = _clean_str(am_cfg.get("policy_version")) or ACTIVE_BLEND_POLICY_VERSION

    norm_card = normalize_card_input(card_rec)
    query = build_comp_search_query(norm_card)
    stack_key = build_stack_cache_key(norm_card)
    cache_key = f"ebay_browse|{stack_key}"
    sold_prices, sold_weights, fallback_sold = _extract_sold_baseline_inputs(norm_card, audit_dict, db_path=db_path)

    cached_entry: Optional[dict[str, Any]] = None
    cache_hit = False
    if not force:
        cached_entry = _valuation_store.read_active_market_cache(cache_key, db_path=db_path, now=now)
        if cached_entry is not None:
            cache_hit = True

    fetch_error: Optional[str] = None
    currency = "USD"
    fetched_at = _now_iso()
    active_stats: Optional[dict[str, Any]] = None

    if cache_hit and cached_entry is not None:
        currency = _clean_str(cached_entry.get("currency")) or "USD"
        fetched_at = _clean_str(cached_entry.get("fetched_at")) or fetched_at
        if isinstance(cached_entry.get("active_stats"), Mapping):
            active_stats = dict(cached_entry["active_stats"])
        else:
            cached_totals = [
                _to_float(it.get("total_price"), 0.0)
                for it in (cached_entry.get("items") or [])
                if isinstance(it, Mapping)
            ]
            active_stats = trim_active_bin_prices(cached_totals, trim_bottom_pct=trim_bot, trim_top_pct=trim_top)
    else:
        budget_ok, _ = _valuation_store.can_spend_daily_api_budget(
            "ebay_browse", daily_limit=daily_budget, db_path=db_path
        )
        if not budget_ok:
            fetch_error = "ebay_daily_budget_exhausted"
        elif transport is not None:
            resp = transport(
                {
                    "source": "ebay_browse",
                    "method": "GET",
                    "url": _market_engine.EBAY_BROWSE_SEARCH_URL,
                    "query": query,
                    "category_ids": cat_ids,
                    "filter": "buyingOptions:{FIXED_PRICE}",
                    "sort": "price",
                    "headers": {"X-EBAY-C-ENDUSERCTX": _market_engine.EBAY_ENDUSER_CTX_US},
                    "card": norm_card,
                }
            )
            raw_items = []
            if isinstance(resp, Mapping):
                raw_items = resp.get("itemSummaries") or resp.get("items") or resp.get("listings") or []
                currency = _clean_str(resp.get("currency")) or currency
            elif isinstance(resp, list):
                raw_items = resp
            _valuation_store.increment_daily_api_usage("ebay_browse", 1, daily_limit=daily_budget, db_path=db_path)
            accepted_active = _normalize_active_items_for_card(norm_card, raw_items)
            active_stats = trim_active_bin_prices(
                [it["total_price"] for it in accepted_active],
                trim_bottom_pct=trim_bot,
                trim_top_pct=trim_top,
            )
            saved = _valuation_store.write_active_market_cache(
                cache_key,
                {
                    "items": accepted_active,
                    "active_stats": active_stats,
                    "currency": currency,
                    "source": "ebay_browse",
                },
                query=query,
                category_ids=cat_ids,
                ttl_hours=ttl_hours,
                db_path=db_path,
                now=now,
            )
            fetched_at = saved["fetched_at"]
        else:
            tok_status = _market_engine.get_ebay_app_token_status()
            if not tok_status.get("configured"):
                fetch_error = "ebay_not_configured"
            else:
                br = _market_engine.search_ebay_browse_active(
                    query,
                    category_ids=cat_ids,
                    limit=50,
                )
                if not br.get("ok"):
                    fetch_error = _clean_str(br.get("error")) or "ebay_browse_error"
                else:
                    _valuation_store.increment_daily_api_usage(
                        "ebay_browse", 1, daily_limit=daily_budget, db_path=db_path
                    )
                    currency = _clean_str(br.get("currency")) or "USD"
                    accepted_active = _normalize_active_items_for_card(norm_card, br.get("items") or [])
                    active_stats = trim_active_bin_prices(
                        [it["total_price"] for it in accepted_active],
                        trim_bottom_pct=trim_bot,
                        trim_top_pct=trim_top,
                    )
                    saved = _valuation_store.write_active_market_cache(
                        cache_key,
                        {
                            "items": accepted_active,
                            "active_stats": active_stats,
                            "currency": currency,
                            "source": "ebay_browse",
                        },
                        query=query,
                        category_ids=cat_ids,
                        ttl_hours=ttl_hours,
                        db_path=db_path,
                        now=now,
                    )
                    fetched_at = saved["fetched_at"]

    if fetch_error is not None and active_stats is None:
        active_stats = trim_active_bin_prices(())

    blend = compute_active_vs_sold_blend(
        sold_prices,
        sold_weights=sold_weights if sold_weights else None,
        active_stats=active_stats,
        fallback_sold_price=fallback_sold,
        active_source="ebay_browse",
        apply_guardrails=(fetch_error is None),
        card=norm_card,
        policy=pol,
    )

    out: dict[str, Any] = {
        "ok": fetch_error is None,
        "sku": sku_clean,
        "query": query,
        "active": {
            "active_min": blend["active"]["active_min"],
            "active_p25": blend["active"]["active_p25"],
            "active_median": blend["active"]["active_median"],
            "active_count": blend["active"]["active_count"],
            "raw_count": blend["active"]["raw_count"],
            "trimmed_count": blend["active"]["trimmed_count"],
            "currency": currency,
            "fetched_at": fetched_at,
            "cache_hit": cache_hit,
            "source": "ebay_browse",
        },
        "pricing": {
            "sold_baseline_p75": blend["sold_baseline_p75"],
            "sold_p85": blend["sold_p85"],
            "target_price": blend["target_price"],
            "suggested_price": blend["suggested_price"],
            "flags": blend["flags"],
            "flag_labels": blend["flag_labels"],
            "provenance": {
                "sold_comps_count": blend["sold_comps_count"],
                "active_source": "ebay_browse",
                "policy_version": policy_version,
            },
        },
    }
    if fetch_error is not None:
        out["error"] = fetch_error
        out["message"] = (
            "eBay client credentials not configured in vault"
            if fetch_error == "ebay_not_configured"
            else fetch_error
        )
    return out


def _estimate_record_value_for_priority(rec: Mapping[str, Any]) -> float:
    best = 0.0
    for key in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price", "PSA_10_Price", "PSA_9_Price"):
        val = _to_float(rec.get(key), 0.0)
        if val > best:
            best = val
    return best


def _parse_iso_age_days(ts_str: str, ref_now: datetime) -> Optional[float]:
    raw = _clean_str(ts_str)
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max((ref_now - dt).total_seconds() / 86400.0, 0.0)
    except Exception:
        return None


def refresh_active_market_batch(
    skus: Optional[Sequence[str]] = None,
    limit: int = 25,
    min_value: float = 25.0,
    stale_days: int = 30,
    *,
    db_path: Optional[Path | str] = None,
    force: bool = False,
    transport: Optional[Callable[..., Any]] = None,
    policy: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Refreshes active eBay Browse supply & pricing for inventory SKUs, prioritizing
    high-value (`>= min_value`) and stale (`> stale_days`) items while respecting
    the daily 5,000 calls/day budget and SQLite cache.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    am_cfg = pol.get("active_market", DEFAULT_PRICING_POLICY["active_market"])
    daily_budget = max(int(_to_float(am_cfg.get("daily_budget"), _valuation_store.EBAY_BROWSE_DAILY_BUDGET)), 1)
    eff_limit = max(int(limit), 1)
    min_val_f = float(min_value)
    stale_days_f = float(stale_days)
    ref_now = now or _now_utc()

    target_skus: list[str] = []
    if skus is not None:
        seen_s: set[str] = set()
        for s in skus:
            sc = _clean_str(s)
            if sc and sc not in seen_s:
                seen_s.add(sc)
                target_skus.append(sc)
        target_skus = target_skus[:eff_limit]
    else:
        inv_records = _load_active_inventory_records()
        cache_ts = _valuation_store.get_active_market_cache_timestamps(db_path=db_path)
        ranked: list[tuple[tuple[int, int, int, float, float], str]] = []
        seen_s = set()
        for rec in inv_records:
            sc = _clean_str(rec.get("SKU"))
            if not sc or sc in seen_s:
                continue
            seen_s.add(sc)
            norm_c = normalize_card_input(rec)
            c_key = f"ebay_browse|{build_stack_cache_key(norm_c)}"
            val = _estimate_record_value_for_priority(rec)
            ts_info = cache_ts.get(c_key) or {}
            fetched_ts = ts_info.get("fetched_at") or _clean_str(rec.get("Last_Updated") or rec.get("Date_Added"))
            age_days = _parse_iso_age_days(fetched_ts, ref_now)
            is_stale = age_days is None or age_days > stale_days_f
            is_high = val >= min_val_f
            is_high_and_stale = int(is_high and is_stale)
            score = (
                is_high_and_stale,
                int(is_high),
                int(is_stale),
                float(age_days if age_days is not None else 999999.0),
                val,
            )
            ranked.append((score, sc))
        ranked.sort(key=lambda item: item[0], reverse=True)
        target_skus = [sc for _, sc in ranked[:eff_limit]]

    refreshed = 0
    skipped_cached = 0
    failed = 0

    for sc in target_skus:
        res = build_active_market_pricing(
            sc,
            force=force,
            db_path=db_path,
            transport=transport,
            policy=pol,
            now=ref_now,
        )
        if not res.get("ok"):
            failed += 1
        elif res.get("active", {}).get("cache_hit"):
            skipped_cached += 1
        else:
            refreshed += 1

    usage = _valuation_store.get_daily_api_usage("ebay_browse", daily_limit=daily_budget, db_path=db_path)
    return {
        "ok": True,
        "refreshed": refreshed,
        "skipped_cached": skipped_cached,
        "failed": failed,
        "calls_used_today": int(usage["used"]),
        "daily_budget": int(usage["daily_budget"]),
    }
