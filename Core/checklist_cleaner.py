from __future__ import annotations

"""
Core/checklist_cleaner.py — Dev Mode Master Checklist Poison-Pill Scanner,
Selective Cleaner with `.bak.csv` + Quarantine CSV, One-Click Restore,
and `auto_clean_on_rebuild` Post-Rebuild Hook.

Categories (`DEFAULT_CATEGORY_STATES`):
  1. `blank_or_placeholder_player` (True):
       Blank / placeholder `Player` (`""`, `TBD`, `TBA`, `Unknown`, `Unknown Player`,
       `N/A`, `-`, `?`, `None`, `nan`) while NOT a legitimate `Checklist` / `Team Card`.
  2. `gift_and_prize_redemptions` (True):
       Non-card prize/promo/code rows (`Gift Redemption`, `75 Years of Topps.*Gift`,
       `Baseball Gifts`, `Gift With Purchase`, `Topps Ripped`, `Home Run Challenge`,
       `Social Media Follow Back`, `Wrapper Redemption`, `Sweepstakes`, `Scratch-Off`,
       `Digital Code`, `Bunt Code`), STRICTLY EXCLUDING real `Autograph` / `Relic` /
       `Auto` / `Patch` / `Memorabilia` redemption checklist cards!
  3. `malformed_or_exact_duplicates` (True):
       Missing `Card Number` (blank/whitespace and NOT `NNO`/`NN`), unstripped HTML/URL
       scraper artifacts (`&amp;`, `&quot;`, `&#`, `<br`, `<div`, `<span`, `http://`,
       `https://`, `href=`), OR exact duplicate `(Set, Subset, Card Number, Player, Print Run)`
       rows (keeping the most-complete row with `TCDB_CID` / `Front_Downloaded=="Yes"`).
  4. `vintage_buyback_hijackers` (False):
       Un-numbered / generic `Buybacks` (`Topps Originals Buybacks`, `50th Anniversary Buybacks`,
       `Recollection Collection`, `Heritage Buybacks`, etc.) lacking a distinct buyback card-number
       prefix or serial print run.
  5. `team_name_in_player_anomalies` (False):
       Non-Team / non-Checklist rows where ONLY an MLB/NBA/NFL/NHL franchise name landed in `Player`.
  + `real_auto_relic_redemptions_info` (`default_enabled: False`, `informational_only: True`):
       Informational-only readout of real Autograph / Relic redemption checklist rows —
       protected from accidental removal!
"""

from collections import OrderedDict, defaultdict
from datetime import datetime
import os
import threading
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Optional, Sequence
import uuid

import pandas as pd

import Core.config as _cfg
import Core.database as _db

__version__ = "0.29.0"

DEFAULT_CATEGORY_STATES: dict[str, bool] = {
    "blank_or_placeholder_player": True,
    "gift_and_prize_redemptions": True,
    "malformed_or_exact_duplicates": True,
    "vintage_buyback_hijackers": False,
    "team_name_in_player_anomalies": False,
}

CATEGORY_DEFINITIONS: dict[str, dict[str, Any]] = {
    "blank_or_placeholder_player": {
        "default_enabled": True,
        "informational_only": False,
        "label": "Blank or Placeholder Player Rows",
        "description": (
            "Rows with blank, TBD, TBA, Unknown, N/A, '-', '?', None, or nan in Player "
            "that are NOT legitimate Checklist or Team Card rows."
        ),
    },
    "gift_and_prize_redemptions": {
        "default_enabled": True,
        "informational_only": False,
        "label": "Non-Card Gift, Promo & Code Redemptions",
        "description": (
            "Prize/promo/digital-code entries (75 Years of Topps Gift Redemptions, Home Run Challenge, "
            "Topps Ripped, Wrapper Redemptions, Sweepstakes, Digital/Bunt Codes) — strictly excluding "
            "real Autograph & Relic redemption cards."
        ),
    },
    "malformed_or_exact_duplicates": {
        "default_enabled": True,
        "informational_only": False,
        "label": "Malformed Rows & Exact Checklist Duplicates",
        "description": (
            "Rows missing Card Number (excluding NNO/NN), containing unstripped HTML/URL scraper artifacts, "
            "or exact duplicate (Set, Subset, Card Number, Player, Print Run) copies."
        ),
    },
    "vintage_buyback_hijackers": {
        "default_enabled": False,
        "informational_only": False,
        "label": "Un-Numbered Vintage Buyback Hijackers",
        "description": (
            "Generic un-numbered Buyback subsets (Topps Originals Buybacks, 50th Anniversary Buybacks, "
            "Recollection Collection, Heritage Buybacks) lacking a distinct prefix or Print Run."
        ),
    },
    "team_name_in_player_anomalies": {
        "default_enabled": False,
        "informational_only": False,
        "label": "Franchise Name in Player Column Anomalies",
        "description": (
            "Non-Team / non-Checklist rows where only an MLB, NBA, NFL, or NHL franchise name "
            "landed in Player instead of player names."
        ),
    },
    "real_auto_relic_redemptions_info": {
        "default_enabled": False,
        "informational_only": True,
        "label": "Protected Real Autograph & Relic Redemptions (Info Only)",
        "description": (
            "Legitimate Autograph, Relic, Patch, and Memorabilia redemption checklist cards — "
            "strictly protected and never removed during cleanup."
        ),
    },
}

QUARANTINE_META_COLUMNS: tuple[str, ...] = (
    "Quarantined_At",
    "Quarantine_Category",
    "Quarantine_Reason",
    "Quarantine_Batch_ID",
)

_PLACEHOLDER_PLAYER_TOKENS: frozenset[str] = frozenset(
    {
        "",
        "tbd",
        "tba",
        "unknown",
        "unknown player",
        "n/a",
        "na",
        "-",
        "--",
        "---",
        "?",
        "??",
        "???",
        "none",
        "null",
        "nan",
        "<na>",
        "player to be named",
        "subject tbd",
    }
)

_CHECKLIST_OR_TEAM_TEXT_RE = re.compile(
    r"\b(?:checklists?|team\s+cards?|team\s+checklists?|cl\s+card)\b",
    re.IGNORECASE,
)
_CHECKLIST_OR_TEAM_ATTR_RE = re.compile(r"(?<![A-Z0-9])(?:CL|TC)(?![A-Z0-9])", re.IGNORECASE)

_REAL_HIT_TEXT_RE = re.compile(
    r"\b(?:autographs?|autos?|relics?|patch(?:es)?|memorabilia|signatures?|signed|"
    r"jerseys?|swatches?|swatch|book(?:let)?s?|cut\s+signatures?)\b",
    re.IGNORECASE,
)
_REAL_HIT_ATTR_RE = re.compile(
    r"(?<![A-Z0-9])(?:AU|AUTO|AUTOS|AUTOGRAPH|MEM|REL|RELIC|PATCH|JERSEY|SWATCH|MEMORABILIA)(?![A-Z0-9])",
    re.IGNORECASE,
)
_REDEMPTION_WORD_RE = re.compile(r"\bredemptions?\b", re.IGNORECASE)

_GIFT_PRIZE_REDEMPTION_RE = re.compile(
    r"(?:"
    r"gift\s*redemptions?"
    r"|75\s*years\s+of\s+topps.*gift"
    r"|75th.*gift\s*redemptions?"
    r"|baseball\s+gifts?"
    r"|gift\s+with\s+purchase"
    r"|topps\s+ripped"
    r"|home\s+run\s+challenge"
    r"|social\s+media\s+follow[\s\-]*back"
    r"|wrapper\s+redemptions?"
    r"|sweepstakes"
    r"|scratch[\s\-]*offs?"
    r"|digital\s+codes?"
    r"|bunt\s+codes?"
    r"|prize\s+redemptions?"
    r"|instant\s+win\s+(?:card|code|prize)"
    r")",
    re.IGNORECASE,
)

_HTML_OR_URL_ARTIFACT_RE = re.compile(
    r"(?:&amp;|&quot;|&apos;|&lt;|&gt;|&nbsp;|&#\d+;|&#x[0-9a-f]+;|<\s*(?:br|div|span|p|a|td|tr)\b|https?://|href\s*=)",
    re.IGNORECASE,
)

_BUYBACK_SUBSET_RE = re.compile(
    r"(?:"
    r"topps\s+originals?\s+buybacks?"
    r"|\d+(?:th|st|nd|rd)\s+anniversary\s+buybacks?"
    r"|recollection\s+collection"
    r"|heritage\s+buybacks?"
    r"|archives?\s+buybacks?"
    r"|original\s+buybacks?"
    r"|rediscover\s+topps"
    r"|\bbuybacks?\b"
    r")",
    re.IGNORECASE,
)
_DISTINCT_BUYBACK_PREFIX_RE = re.compile(
    r"^(?:BB|BUY|ORIG|REC|HB|AB|TB)[\-\s_]*[A-Z0-9]+$",
    re.IGNORECASE,
)
_SERIAL_ATTR_CHECK_RE = re.compile(r"(?<![A-Z0-9])SN(?![A-Z0-9])|#\s*/\s*\d+|\b1\s*/\s*1\b", re.IGNORECASE)

# Canonical normalized (`Core.config.norm`) MLB / NBA / NFL / NHL franchise names
_FRANCHISE_NAMES_RAW: tuple[str, ...] = (
    # MLB (30 + historical aliases)
    "Arizona Diamondbacks", "Atlanta Braves", "Baltimore Orioles", "Boston Red Sox",
    "Chicago Cubs", "Chicago White Sox", "Cincinnati Reds", "Cleveland Guardians",
    "Cleveland Indians", "Colorado Rockies", "Detroit Tigers", "Houston Astros",
    "Kansas City Royals", "Los Angeles Angels", "Anaheim Angels", "California Angels",
    "Los Angeles Dodgers", "Brooklyn Dodgers", "Miami Marlins", "Florida Marlins",
    "Milwaukee Brewers", "Minnesota Twins", "New York Mets", "New York Yankees",
    "Oakland Athletics", "Philadelphia Phillies", "Pittsburgh Pirates", "San Diego Padres",
    "San Francisco Giants", "New York Giants", "Seattle Mariners", "St. Louis Cardinals",
    "St Louis Cardinals", "Tampa Bay Rays", "Tampa Bay Devil Rays", "Texas Rangers",
    "Toronto Blue Jays", "Washington Nationals", "Montreal Expos",
    # NBA (30 + historical aliases)
    "Atlanta Hawks", "Boston Celtics", "Brooklyn Nets", "New Jersey Nets",
    "Charlotte Hornets", "Charlotte Bobcats", "Chicago Bulls", "Cleveland Cavaliers",
    "Dallas Mavericks", "Denver Nuggets", "Detroit Pistons", "Golden State Warriors",
    "Houston Rockets", "Indiana Pacers", "Los Angeles Clippers", "LA Clippers",
    "Los Angeles Lakers", "Memphis Grizzlies", "Vancouver Grizzlies", "Miami Heat",
    "Milwaukee Bucks", "Minnesota Timberwolves", "New Orleans Pelicans", "New Orleans Hornets",
    "New York Knicks", "Oklahoma City Thunder", "Seattle SuperSonics", "Orlando Magic",
    "Philadelphia 76ers", "Phoenix Suns", "Portland Trail Blazers", "Sacramento Kings",
    "San Antonio Spurs", "Toronto Raptors", "Utah Jazz", "Washington Wizards",
    # NFL (32 + historical aliases)
    "Arizona Cardinals", "Atlanta Falcons", "Baltimore Ravens", "Buffalo Bills",
    "Carolina Panthers", "Chicago Bears", "Cincinnati Bengals", "Cleveland Browns",
    "Dallas Cowboys", "Denver Broncos", "Detroit Lions", "Green Bay Packers",
    "Houston Texans", "Indianapolis Colts", "Jacksonville Jaguars", "Kansas City Chiefs",
    "Las Vegas Raiders", "Oakland Raiders", "Los Angeles Chargers", "San Diego Chargers",
    "Los Angeles Rams", "St. Louis Rams", "Miami Dolphins", "Minnesota Vikings",
    "New England Patriots", "New Orleans Saints", "New York Jets", "Philadelphia Eagles",
    "Pittsburgh Steelers", "San Francisco 49ers", "Seattle Seahawks", "Tampa Bay Buccaneers",
    "Tennessee Titans", "Washington Commanders", "Washington Football Team", "Washington Redskins",
    # NHL (32 + historical aliases)
    "Anaheim Ducks", "Arizona Coyotes", "Boston Bruins", "Buffalo Sabres",
    "Calgary Flames", "Carolina Hurricanes", "Chicago Blackhawks", "Colorado Avalanche",
    "Columbus Blue Jackets", "Dallas Stars", "Detroit Red Wings", "Edmonton Oilers",
    "Florida Panthers", "Los Angeles Kings", "Minnesota Wild", "Montreal Canadiens",
    "Nashville Predators", "New Jersey Devils", "New York Islanders", "New York Rangers",
    "Ottawa Senators", "Philadelphia Flyers", "Pittsburgh Penguins", "San Jose Sharks",
    "Seattle Kraken", "St. Louis Blues", "Tampa Bay Lightning", "Toronto Maple Leafs",
    "Utah Hockey Club", "Vancouver Canucks", "Vegas Golden Knights", "Washington Capitals",
    "Winnipeg Jets", "Hartford Whalers", "Quebec Nordiques",
)
_FRANCHISE_NORM_SET: frozenset[str] = frozenset(_cfg.norm(x) for x in _FRANCHISE_NAMES_RAW if _cfg.norm(x))


def _resolve_live_data_dir(checklist_path: Optional[Path] = None) -> Path:
    """Resolves `DATA_DIR` dynamically at call time so `%TEMP%` test overrides work seamlessly."""
    live_base = _cfg.get_live_base_dir()
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    if cfg_data is not None:
        p_data = Path(cfg_data)
        if init_base is not None and p_data == Path(init_base) / "Data" and live_base != Path(init_base):
            return live_base / "Data"
        if checklist_path is not None:
            try:
                if not Path(checklist_path).resolve().is_relative_to(Path(live_base).resolve()):
                    # Isolated temp checklist_path passed directly in unit tests
                    cp_parent = Path(checklist_path).parent
                    if cp_parent.name in ("Checklists", "Data"):
                        return cp_parent if cp_parent.name == "Data" else (cp_parent.parent / "Data")
                    return cp_parent
            except Exception:
                pass
        return p_data
    return live_base / "Data"


def _resolve_checklist_path(checklist_path: Optional[Path | str] = None) -> Path:
    """Resolves `Master_Checklist.csv` dynamically at call time."""
    if checklist_path is not None:
        return Path(checklist_path)
    live_base = _cfg.get_live_base_dir()
    cfg_chk = Path(getattr(_cfg, "CHECKLIST_PATH", live_base / "Data" / "Master_Checklist.csv"))
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    if init_base is not None and live_base != Path(init_base):
        try:
            if cfg_chk.resolve().is_relative_to(Path(init_base).resolve()):
                rel = cfg_chk.resolve().relative_to(Path(init_base).resolve())
                cand = live_base / rel
                if cand.exists() or (live_base / "Data").exists():
                    return live_base / "Data" / "Master_Checklist.csv" if not cand.exists() else cand
                return cand
        except Exception:
            pass
    return cfg_chk


def _resolve_quarantine_path(
    quarantine_path: Optional[Path | str] = None,
    checklist_path: Optional[Path] = None,
) -> Path:
    if quarantine_path is not None:
        return Path(quarantine_path)
    chk_p = _resolve_checklist_path(checklist_path)
    return chk_p.parent / "Master_Checklist_Quarantine.csv"


def _resolve_rules_path(
    rules_path: Optional[Path | str] = None,
    checklist_path: Optional[Path] = None,
) -> Path:
    if rules_path is not None:
        return Path(rules_path)
    return _resolve_live_data_dir(checklist_path) / "checklist_cleanup_rules.json"


_SCAN_ISSUES_LOCK = threading.Lock()
_SCAN_ISSUES_CACHE: dict[str, Any] = {"key": None, "result": None}


def _normalize_rules_dict(raw: Any) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    auto_clean = src.get("auto_clean_on_rebuild", False)
    if isinstance(auto_clean, str):
        auto_clean_bool = auto_clean.strip().lower() not in ("0", "false", "no", "off")
    else:
        auto_clean_bool = bool(auto_clean)

    cats_in = src.get("categories") if isinstance(src.get("categories"), dict) else {}
    norm_cats: dict[str, bool] = {}
    for k, default_v in DEFAULT_CATEGORY_STATES.items():
        if k in cats_in:
            v = cats_in[k]
            if isinstance(v, str):
                norm_cats[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                norm_cats[k] = bool(v)
        else:
            norm_cats[k] = bool(default_v)
    return {
        "auto_clean_on_rebuild": auto_clean_bool,
        "categories": norm_cats,
    }


def load_checklist_cleanup_rules(rules_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads `Data/checklist_cleanup_rules.json` (returning safe defaults when absent)."""
    rp = _resolve_rules_path(rules_path)
    if not rp.is_file():
        return _normalize_rules_dict({})
    try:
        raw = json.loads(rp.read_text(encoding="utf-8-sig"))
        return _normalize_rules_dict(raw)
    except Exception:
        return _normalize_rules_dict({})


def save_checklist_cleanup_rules(
    rules: dict[str, Any],
    rules_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Atomically persists `Data/checklist_cleanup_rules.json` and returns normalized rules."""
    rp = _resolve_rules_path(rules_path)
    existing = load_checklist_cleanup_rules(rp)
    merged: dict[str, Any] = {
        "auto_clean_on_rebuild": existing["auto_clean_on_rebuild"],
        "categories": dict(existing["categories"]),
    }
    if isinstance(rules, dict):
        if "auto_clean_on_rebuild" in rules:
            merged["auto_clean_on_rebuild"] = rules["auto_clean_on_rebuild"]
        if isinstance(rules.get("categories"), dict):
            merged["categories"].update(rules["categories"])
        else:
            # Also support flat category boolean keys passed at top level
            for k in DEFAULT_CATEGORY_STATES:
                if k in rules:
                    merged["categories"][k] = rules[k]

    normalized = _normalize_rules_dict(merged)
    rp.parent.mkdir(parents=True, exist_ok=True)
    _cfg.atomic_write_text(rp, json.dumps(normalized, indent=2), encoding="utf-8")
    return normalized


def _is_legit_checklist_or_team_card(subset_s: str, player_s: str, attr_s: str) -> bool:
    if _CHECKLIST_OR_TEAM_ATTR_RE.search(attr_s):
        return True
    if _CHECKLIST_OR_TEAM_TEXT_RE.search(subset_s) or _CHECKLIST_OR_TEAM_TEXT_RE.search(player_s):
        return True
    return False


def _has_real_auto_or_relic_hit(subset_s: str, player_s: str, attr_s: str) -> bool:
    if _REAL_HIT_ATTR_RE.search(attr_s):
        return True
    if _REAL_HIT_TEXT_RE.search(subset_s) or _REAL_HIT_TEXT_RE.search(player_s) or _REAL_HIT_TEXT_RE.search(attr_s):
        return True
    return False


_UPPER_SET_TOKENS: frozenset[str] = frozenset(
    {
        "MLB", "NBA", "NFL", "NHL", "MLS", "WNBA", "NCAA", "UFC", "WWE", "USA", "UK",
        "A&G", "GPK", "MVP", "SP", "SSP", "F1", "UD", "OPC", "NOW", "SPX", "SPA",
        "II", "III", "IV", "VI", "VII", "VIII", "IX", "X", "XL",
    }
)
_LOWER_SET_CONNECTORS: frozenset[str] = frozenset(
    {"of", "the", "and", "in", "for", "on", "at", "by", "to", "de", "la", "vs", "a", "an"}
)


def _title_case_set_token(tok: str, *, is_edge: bool, preserve_mixed: bool) -> str:
    if not tok:
        return tok
    if tok == "&" or tok.startswith("'") or tok.isdigit():
        return tok
    up = tok.upper()
    if up in _UPPER_SET_TOKENS:
        return up
    if "-" in tok:
        parts = tok.split("-")
        return "-".join(
            _title_case_set_token(p, is_edge=(is_edge and idx == 0), preserve_mixed=preserve_mixed)
            for idx, p in enumerate(parts)
        )
    low = tok.lower()
    if not is_edge and low in _LOWER_SET_CONNECTORS:
        return low
    if preserve_mixed and any(ch.isupper() for ch in tok[1:]) and not tok.isupper():
        return tok[0].upper() + tok[1:]
    if tok[0].isalpha():
        return tok[0].upper() + tok[1:].lower()
    return tok


def normalize_set_name_casing(
    name: Any,
    *,
    canonical_lookup: Optional[dict[str, str]] = None,
    canonical_names: Optional[Sequence[str]] = None,
) -> str:
    """
    Canonicalizes set-name whitespace and casing so case variants (e.g.
    `'2026 topps baseball'` vs `'2026 Topps Baseball'`, `'Unknown set'` vs
    `'Unknown Set'`) collapse to a single consistent Title-Case / canonical display name.
    """
    clean = _db.normalize_set_name(name)
    if not clean:
        return ""
    cf = clean.casefold()
    if cf == "unknown set":
        return "Unknown Set"

    if canonical_lookup:
        hit = canonical_lookup.get(cf)
        if hit:
            return hit
    if canonical_names:
        for cand in canonical_names:
            c_clean = _db.normalize_set_name(cand)
            if c_clean and c_clean.casefold() == cf:
                return c_clean

    # Collapse spaces around '&' neatly before tokenizing
    clean = re.sub(r"\s*&\s*", " & ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    is_all_upper = clean.isupper()
    is_all_lower = clean.islower()
    preserve_mixed = not (is_all_upper or is_all_lower)

    tokens = clean.split(" ")
    last_i = len(tokens) - 1
    out_tokens = [
        _title_case_set_token(tok, is_edge=(i == 0 or i == last_i), preserve_mixed=preserve_mixed)
        for i, tok in enumerate(tokens)
    ]
    res = " ".join(out_tokens)
    res = re.sub(r"\bAllen\s*&\s*Ginter\b", "Allen & Ginter", res, flags=re.IGNORECASE)
    return res


_CANON_SET_LOOKUP_LOCK = threading.Lock()
_CANON_SET_LOOKUP_CACHE: OrderedDict[tuple[Any, ...], dict[str, str]] = OrderedDict()


def clear_canonical_set_lookup_cache() -> None:
    """Clears the mtime-cached canonical set name lookup."""
    with _CANON_SET_LOOKUP_LOCK:
        _CANON_SET_LOOKUP_CACHE.clear()


def build_canonical_set_name_lookup(
    set_checklists_dir: Optional[Path] = None,
    directory_csv: Optional[Path] = None,
) -> dict[str, str]:
    """
    Builds an mtime-cached `{casefolded_name: canonical_display_name}` lookup from
    `Set_Checklists/*.csv` and `TCDB_Set_Directory.csv`.
    """
    def _resolve_dir_csv() -> Path:
        if directory_csv is not None:
            return Path(directory_csv)
        cand_cfg = getattr(_cfg, "MASTER_DIRECTORY_CSV_FILE", None)
        if cand_cfg is not None:
            return Path(cand_cfg)
        return _cfg.get_live_base_dir() / "Data" / "Checklists_and_Resources" / "TCDB_Set_Directory.csv"

    def _resolve_chk_dir() -> Path:
        if set_checklists_dir is not None:
            return Path(set_checklists_dir)
        cand_cfg = getattr(_cfg, "SET_CHECKLISTS_DIR", None)
        if cand_cfg is not None:
            return Path(cand_cfg)
        return _cfg.get_live_base_dir() / "Data" / "Checklists_and_Resources" / "Set_Checklists"

    dir_p = _resolve_dir_csv()
    chk_d = _resolve_chk_dir()
    try:
        st_d = dir_p.stat()
        dir_sig = (os.path.normcase(str(dir_p.resolve())), int(st_d.st_mtime_ns), int(st_d.st_size))
    except OSError:
        dir_sig = (os.path.normcase(str(dir_p)), 0, 0)

    csv_files: list[str] = []
    chk_mtime_ns = 0
    try:
        if chk_d.exists() and chk_d.is_dir():
            chk_mtime_ns = int(chk_d.stat().st_mtime_ns)
            with os.scandir(chk_d) as it:
                for ent in it:
                    if ent.is_file() and ent.name.lower().endswith(".csv"):
                        csv_files.append(ent.name)
    except OSError:
        csv_files = []
    csv_files.sort()
    cache_key = (dir_sig[0], dir_sig[1], dir_sig[2], os.path.normcase(str(chk_d)), chk_mtime_ns, len(csv_files))

    with _CANON_SET_LOOKUP_LOCK:
        hit = _CANON_SET_LOOKUP_CACHE.get(cache_key)
        if hit is not None:
            _CANON_SET_LOOKUP_CACHE.move_to_end(cache_key)
            return hit

    lookup: dict[str, str] = {"unknown set": "Unknown Set"}

    if dir_p.exists() and dir_p.is_file():
        try:
            df_d = pd.read_csv(dir_p, dtype=str, keep_default_na=False, usecols=lambda c: c in ("Set_Name",))
            for raw_sn in df_d.get("Set_Name", []):
                sn = _db.normalize_set_name(raw_sn)
                if sn:
                    lookup.setdefault(sn.casefold(), sn)
        except Exception:
            pass

    for fname in csv_files:
        stem = os.path.splitext(fname)[0]
        disp = _db.normalize_set_name(stem.replace("_", " "))
        if disp:
            lookup[disp.casefold()] = disp

    with _CANON_SET_LOOKUP_LOCK:
        stale = [k for k in _CANON_SET_LOOKUP_CACHE if k[0] == cache_key[0] and k[3] == cache_key[3] and k != cache_key]
        for sk in stale:
            _CANON_SET_LOOKUP_CACHE.pop(sk, None)
        _CANON_SET_LOOKUP_CACHE[cache_key] = lookup
        _CANON_SET_LOOKUP_CACHE.move_to_end(cache_key)
        while len(_CANON_SET_LOOKUP_CACHE) > 8:
            _CANON_SET_LOOKUP_CACHE.popitem(last=False)

    return lookup


def _is_franchise_only_player(player_s: str) -> bool:
    clean = str(player_s or "").strip()
    if not clean:
        return False
    parts = [p.strip() for p in re.split(r"\s*(?:/|&|\band\b|\bvs\.?\b|,)\s*", clean, flags=re.IGNORECASE) if p.strip()]
    if not parts:
        return False
    return all(_cfg.norm(p) in _FRANCHISE_NORM_SET for p in parts)


def _evaluate_checklist_dataframe(df: pd.DataFrame) -> dict[str, list[tuple[int, str]]]:
    """
    Evaluates every row in `df` across all 5 actionable categories + 1 informational category.
    Returns `{category_key: [(positional_idx, reason_str), ...]}`.
    """
    hits: dict[str, list[tuple[int, str]]] = {k: [] for k in CATEGORY_DEFINITIONS}
    if df is None or df.empty:
        return hits

    n_rows = len(df)
    sets = df["Set"].tolist() if "Set" in df.columns else [""] * n_rows
    subs = df["Subset"].tolist() if "Subset" in df.columns else [""] * n_rows
    cnums = df["Card Number"].tolist() if "Card Number" in df.columns else [""] * n_rows
    plrs = df["Player"].tolist() if "Player" in df.columns else [""] * n_rows
    teams = df["Team"].tolist() if "Team" in df.columns else [""] * n_rows
    prs = df["Print Run"].tolist() if "Print Run" in df.columns else [""] * n_rows
    attrs = df["Attributes"].tolist() if "Attributes" in df.columns else [""] * n_rows
    cids = df["TCDB_CID"].tolist() if "TCDB_CID" in df.columns else [""] * n_rows
    f_dls = df["Front_Downloaded"].tolist() if "Front_Downloaded" in df.columns else [""] * n_rows
    b_dls = df["Back_Downloaded"].tolist() if "Back_Downloaded" in df.columns else [""] * n_rows

    malformed_flagged_pos: set[int] = set()
    dup_groups: dict[tuple[str, str, str, str, str], list[int]] = defaultdict(list)

    for pos in range(n_rows):
        s_raw = str(sets[pos] or "").strip()
        sub_raw = str(subs[pos] or "").strip()
        cn_raw = str(cnums[pos] or "").strip()
        plr_raw = str(plrs[pos] or "").strip()
        tm_raw = str(teams[pos] or "").strip()
        pr_raw = str(prs[pos] or "").strip()
        attr_raw = str(attrs[pos] or "").strip()

        is_cl_tc = _is_legit_checklist_or_team_card(sub_raw, plr_raw, attr_raw)
        is_real_hit = _has_real_auto_or_relic_hit(sub_raw, plr_raw, attr_raw)
        combined_text = f"{s_raw} | {sub_raw} | {plr_raw} | {attr_raw}"

        # Informational: Real Autograph / Relic Redemptions (NEVER removed)
        if is_real_hit and _REDEMPTION_WORD_RE.search(combined_text):
            hits["real_auto_relic_redemptions_info"].append((pos, "protected_real_auto_or_relic_redemption"))

        # 1. Blank or Placeholder Player (excluding legitimate Checklist / Team Card rows)
        plr_low = re.sub(r"\s+", " ", plr_raw).strip().lower()
        if plr_low in _PLACEHOLDER_PLAYER_TOKENS and not is_cl_tc:
            hits["blank_or_placeholder_player"].append(
                (pos, f"placeholder_or_blank_player:{plr_raw or '<blank>'}")
            )

        # 2. Gift & Prize Redemptions (STRICTLY excluding real Auto/Relic hits!)
        if not is_real_hit and _GIFT_PRIZE_REDEMPTION_RE.search(combined_text):
            m_gp = _GIFT_PRIZE_REDEMPTION_RE.search(combined_text)
            matched_tok = m_gp.group(0) if m_gp else "prize_redemption"
            hits["gift_and_prize_redemptions"].append((pos, f"non_card_redemption:{matched_tok}"))

        # 3a. Missing Card Number (excluding NNO / NN) or HTML / URL scraper artifacts
        cn_clean = cn_raw.lstrip("#").strip()
        cn_low = cn_clean.lower()
        if cn_low in ("", "nan", "none", "null", "<na>"):
            hits["malformed_or_exact_duplicates"].append((pos, "missing_card_number"))
            malformed_flagged_pos.add(pos)
        else:
            row_Check_blob = " ".join((s_raw, sub_raw, cn_raw, plr_raw, tm_raw, attr_raw))
            m_html = _HTML_OR_URL_ARTIFACT_RE.search(row_Check_blob)
            if m_html:
                hits["malformed_or_exact_duplicates"].append(
                    (pos, f"unstripped_html_or_url_artifact:{m_html.group(0)}")
                )
                malformed_flagged_pos.add(pos)

        # Build exact duplicate key `(Set, Subset, Card Number, Player, Print Run)`
        if cn_low not in ("", "nan", "none", "null", "<na>"):
            norm_s = normalize_set_name_casing(_db.normalize_set_name(s_raw)).casefold()
            norm_sub = sub_raw or "Base"
            norm_cn = cn_clean.upper()
            norm_plr = re.sub(r"\s+", " ", plr_raw).strip().lower()
            norm_pr = _cfg.format_print_run(pr_raw)
            dup_groups[(norm_s, norm_sub, norm_cn, norm_plr, norm_pr)].append(pos)

        # 4. Vintage Buyback Hijackers (un-numbered / generic buybacks lacking distinct prefix or print run)
        if not is_real_hit and (_BUYBACK_SUBSET_RE.search(sub_raw) or _BUYBACK_SUBSET_RE.search(s_raw)):
            pr_fmt = _cfg.format_print_run(pr_raw)
            has_serial = bool(pr_fmt) or bool(_SERIAL_ATTR_CHECK_RE.search(attr_raw)) or bool(_SERIAL_ATTR_CHECK_RE.search(sub_raw))
            has_buyback_prefix = bool(_DISTINCT_BUYBACK_PREFIX_RE.match(cn_clean))
            if not has_serial and not has_buyback_prefix:
                hits["vintage_buyback_hijackers"].append((pos, f"unnumbered_buyback_hijacker:{sub_raw or s_raw}"))

        # 5. Franchise Name in Player Anomalies (excluding legitimate Team / Checklist cards)
        if not is_cl_tc and _is_franchise_only_player(plr_raw):
            hits["team_name_in_player_anomalies"].append((pos, f"franchise_name_in_player:{plr_raw}"))

    # 3b. Exact duplicates: keep the single best/most-complete row (`TCDB_CID`, `Front_Downloaded=="Yes"`, earliest pos)
    for _d_key, pos_list in dup_groups.items():
        if len(pos_list) < 2:
            continue

        def _completeness_rank(p_idx: int) -> tuple[int, int, int, int, int]:
            has_cid = 0 if str(cids[p_idx] or "").strip() else 1
            has_f = 0 if str(f_dls[p_idx] or "").strip().lower() == "yes" else 1
            has_b = 0 if str(b_dls[p_idx] or "").strip().lower() == "yes" else 1
            has_meta = 0 if (str(teams[p_idx] or "").strip() or str(attrs[p_idx] or "").strip()) else 1
            return (has_cid, has_f, has_b, has_meta, p_idx)

        ordered = sorted(pos_list, key=_completeness_rank)
        for extra_pos in ordered[1:]:
            if extra_pos not in malformed_flagged_pos:
                hits["malformed_or_exact_duplicates"].append((extra_pos, "exact_duplicate_row"))
                malformed_flagged_pos.add(extra_pos)

    # Sort each category's hits in natural row order
    for cat_k in hits:
        hits[cat_k].sort(key=lambda pair: pair[0])

    return hits


def _read_checklist_df(chk_path: Path) -> pd.DataFrame:
    if not chk_path.is_file():
        return pd.DataFrame(columns=list(_cfg.CHECKLIST_COLUMNS))
    df = pd.read_csv(chk_path, dtype=str, keep_default_na=False)
    for col in _cfg.CHECKLIST_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    return df


def _read_quarantine_df(quar_path: Path) -> pd.DataFrame:
    cols = list(_cfg.CHECKLIST_COLUMNS) + list(QUARANTINE_META_COLUMNS)
    if not quar_path.is_file() or quar_path.stat().st_size == 0:
        return pd.DataFrame(columns=cols)
    try:
        df = pd.read_csv(quar_path, dtype=str, keep_default_na=False)
        for col in cols:
            if col not in df.columns:
                df[col] = ""
        return df
    except Exception:
        return pd.DataFrame(columns=cols)


def _create_checklist_backup(chk_path: Path) -> Path:
    """Writes timestamped `Master_Checklist.<YYYYMMDD_HHMMSS>.bak.csv` next to `chk_path`."""
    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak_path = chk_path.with_name(f"{chk_path.stem}.{ts_str}.bak.csv")
    if bak_path.exists():
        bak_path = chk_path.with_name(f"{chk_path.stem}.{ts_str}_{int(time.time() * 1000) % 1000:03d}.bak.csv")
    orig_bytes = chk_path.read_bytes() if chk_path.is_file() else b""
    _cfg.atomic_write_bytes(bak_path, lambda tmp_p: tmp_p.write_bytes(orig_bytes))
    return bak_path


def _refresh_all_checklist_caches() -> None:
    try:
        if hasattr(_db, "invalidate_master_checklist_cache"):
            _db.invalidate_master_checklist_cache(delete_disk_cache=True)
        else:
            _db._CACHED_CHECKLIST_TUPLE = None
            _db._CACHED_CHECKLIST_MTIME = None
    except Exception:
        pass
    try:
        from Core.scope_filters import clear_scope_filter_caches

        clear_scope_filter_caches()
    except Exception:
        pass


def _resolve_selected_categories(
    categories: Optional[Sequence[str] | dict[str, Any]],
    rules: dict[str, Any],
    *,
    allow_remove_real_redemptions: bool = False,
) -> list[str]:
    if categories is None:
        raw_selected = [k for k, enabled in (rules.get("categories") or {}).items() if bool(enabled)]
    elif isinstance(categories, dict):
        raw_selected = [str(k).strip() for k, enabled in categories.items() if bool(enabled)]
    else:
        raw_selected = [str(k).strip() for k in categories if str(k or "").strip()]

    out: list[str] = []
    for k in raw_selected:
        if k not in CATEGORY_DEFINITIONS:
            continue
        if k == "real_auto_relic_redemptions_info" and not allow_remove_real_redemptions:
            continue
        if k not in out:
            out.append(k)
    return out


def scan_checklist_issues(
    df: Optional[pd.DataFrame] = None,
    *,
    checklist_path: Optional[Path | str] = None,
    quarantine_path: Optional[Path | str] = None,
    rules_path: Optional[Path | str] = None,
    sample_limit: int = 25,
) -> dict[str, Any]:
    """
    Scans `Master_Checklist.csv` (or `df`) across all poison-pill categories without mutating disk.
    """
    chk_p = _resolve_checklist_path(checklist_path)
    quar_p = _resolve_quarantine_path(quarantine_path, chk_p)
    rules_p = _resolve_rules_path(rules_path, chk_p)
    rules = load_checklist_cleanup_rules(rules_p)
    eff_limit = max(1, int(sample_limit or 25))

    cache_key = None
    if df is None:
        try:
            chk_st = chk_p.stat() if chk_p.is_file() else None
            rul_st = rules_p.stat() if rules_p.is_file() else None
            q_st = quar_p.stat() if quar_p.is_file() else None
            cache_key = (
                str(chk_p),
                int(chk_st.st_mtime_ns) if chk_st else -1,
                int(chk_st.st_size) if chk_st else -1,
                int(rul_st.st_mtime_ns) if rul_st else -1,
                int(q_st.st_mtime_ns) if q_st else -1,
                eff_limit,
            )
        except OSError:
            cache_key = None

    if cache_key is not None:
        with _SCAN_ISSUES_LOCK:
            if _SCAN_ISSUES_CACHE.get("key") == cache_key and isinstance(_SCAN_ISSUES_CACHE.get("result"), dict):
                return dict(_SCAN_ISSUES_CACHE["result"])

    if df is not None:
        work_df = df.fillna("").astype(str).copy()
        for col in _cfg.CHECKLIST_COLUMNS:
            if col not in work_df.columns:
                work_df[col] = ""
    else:
        work_df = _read_checklist_df(chk_p)

    work_df = work_df.reset_index(drop=True)
    eval_hits = _evaluate_checklist_dataframe(work_df)
    quar_df = _read_quarantine_df(quar_p)

    categories_out: dict[str, dict[str, Any]] = {}
    actionable_positions: set[int] = set()

    for cat_key, meta in CATEGORY_DEFINITIONS.items():
        cat_hits = eval_hits.get(cat_key, [])
        if not meta["informational_only"]:
            actionable_positions.update(pos for pos, _ in cat_hits)

        samples: list[dict[str, Any]] = []
        for pos, reason in cat_hits[:eff_limit]:
            row_d = work_df.iloc[pos].to_dict()
            samples.append(
                {
                    "row_index": int(pos),
                    "Set": str(row_d.get("Set") or ""),
                    "Subset": str(row_d.get("Subset") or ""),
                    "Card Number": str(row_d.get("Card Number") or ""),
                    "Player": str(row_d.get("Player") or ""),
                    "Team": str(row_d.get("Team") or ""),
                    "Print Run": str(row_d.get("Print Run") or ""),
                    "Attributes": str(row_d.get("Attributes") or ""),
                    "TCDB_CID": str(row_d.get("TCDB_CID") or ""),
                    "reason": reason,
                }
            )

        categories_out[cat_key] = {
            "count": len(cat_hits),
            "default_enabled": bool(meta["default_enabled"]),
            "enabled": (
                False
                if meta["informational_only"]
                else bool(rules["categories"].get(cat_key, meta["default_enabled"]))
            ),
            "informational_only": bool(meta["informational_only"]),
            "label": meta["label"],
            "description": meta["description"],
            "samples": samples,
        }

    res_out = {
        "ok": True,
        "success": True,
        "checklist_path": str(chk_p),
        "total_rows": int(len(work_df)),
        "total_actionable_rows": len(actionable_positions),
        "categories": categories_out,
        "rules": rules,
        "quarantine_count": int(len(quar_df)),
        "quarantine_path": str(quar_p),
    }
    if cache_key is not None:
        with _SCAN_ISSUES_LOCK:
            _SCAN_ISSUES_CACHE["key"] = cache_key
            _SCAN_ISSUES_CACHE["result"] = res_out
    return res_out


def _append_rows_to_quarantine(
    removed_df: pd.DataFrame,
    quar_path: Path,
) -> int:
    """Appends `removed_df` rows to `Master_Checklist_Quarantine.csv` atomically and returns new total."""
    quar_cols = list(_cfg.CHECKLIST_COLUMNS) + [
        c for c in removed_df.columns if c not in _cfg.CHECKLIST_COLUMNS and c not in QUARANTINE_META_COLUMNS
    ] + list(QUARANTINE_META_COLUMNS)

    quar_lock = quar_path.with_suffix(quar_path.suffix + ".lock")
    quar_path.parent.mkdir(parents=True, exist_ok=True)
    with _cfg.interprocess_file_lock(quar_lock, timeout=30.0):
        existing_q = _read_quarantine_df(quar_path)
        if removed_df.empty:
            return int(len(existing_q))
        for col in quar_cols:
            if col not in existing_q.columns:
                existing_q[col] = ""
            if col not in removed_df.columns:
                removed_df[col] = ""
        combined_q = (
            removed_df[quar_cols].copy()
            if existing_q.empty
            else pd.concat([existing_q[quar_cols], removed_df[quar_cols]], ignore_index=True)
        )
        _cfg.atomic_write_bytes(
            quar_path,
            lambda tmp_p: combined_q.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )
        return int(len(combined_q))


def clean_checklist_issues(
    *,
    categories: Optional[Sequence[str] | dict[str, Any]] = None,
    dry_run: bool = False,
    checklist_path: Optional[Path | str] = None,
    quarantine_path: Optional[Path | str] = None,
    rules_path: Optional[Path | str] = None,
    refresh_caches: bool = True,
    allow_remove_real_redemptions: bool = False,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Cleans selected poison-pill categories from `Master_Checklist.csv`:
      - Writes timestamped `Master_Checklist.<YYYYMMDD_HHMMSS>.bak.csv` before mutating.
      - Appends removed rows (+ quarantine metadata) to `Master_Checklist_Quarantine.csv`.
      - Protects `real_auto_relic_redemptions_info` from accidental deletion.
      - Invalidates binary & RAM caches in `Core.database` and `Core.scope_filters`.
    """
    chk_p = _resolve_checklist_path(checklist_path)
    quar_p = _resolve_quarantine_path(quarantine_path, chk_p)
    rules_p = _resolve_rules_path(rules_path, chk_p)
    rules = load_checklist_cleanup_rules(rules_p)
    active_cats = _resolve_selected_categories(
        categories,
        rules,
        allow_remove_real_redemptions=allow_remove_real_redemptions,
    )

    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    if not chk_p.is_file():
        return {
            "ok": True,
            "success": True,
            "dry_run": bool(dry_run),
            "batch_id": "",
            "selected_categories": active_cats,
            "before_rows": 0,
            "after_rows": 0,
            "removed_count": 0,
            "removed_by_category": {k: 0 for k in active_cats},
            "backup_path": "",
            "checklist_path": str(chk_p),
            "quarantine_path": str(quar_p),
            "quarantine_total": int(len(_read_quarantine_df(quar_p))),
        }

    if dry_run:
        work_df = _read_checklist_df(chk_p).reset_index(drop=True)
        eval_hits = _evaluate_checklist_dataframe(work_df)
        row_to_cat_reason: dict[int, tuple[str, str]] = {}
        removed_by_cat: dict[str, int] = {k: 0 for k in active_cats}
        for cat_k in active_cats:
            for pos, reason in eval_hits.get(cat_k, []):
                if pos not in row_to_cat_reason:
                    row_to_cat_reason[pos] = (cat_k, reason)
                    removed_by_cat[cat_k] = removed_by_cat.get(cat_k, 0) + 1
        before_rows = int(len(work_df))
        removed_count = len(row_to_cat_reason)
        after_rows = before_rows - removed_count
        existing_q_total = int(len(_read_quarantine_df(quar_p)))
        _emit(
            f"[Checklist Cleanup Dry-Run] Would remove {removed_count:,}/{before_rows:,} row(s) across {active_cats}: {removed_by_cat}"
        )
        return {
            "ok": True,
            "success": True,
            "dry_run": True,
            "batch_id": "",
            "selected_categories": active_cats,
            "before_rows": before_rows,
            "after_rows": after_rows,
            "removed_count": removed_count,
            "removed_by_category": removed_by_cat,
            "backup_path": "",
            "checklist_path": str(chk_p),
            "quarantine_path": str(quar_p),
            "quarantine_total": existing_q_total,
        }

    chk_lock = chk_p.with_suffix(chk_p.suffix + ".lock")
    with _cfg.interprocess_file_lock(chk_lock, timeout=30.0):
        work_df = _read_checklist_df(chk_p).reset_index(drop=True)
        before_rows = int(len(work_df))
        eval_hits = _evaluate_checklist_dataframe(work_df)

        row_to_cat_reason = {}
        removed_by_cat = {k: 0 for k in active_cats}
        for cat_k in active_cats:
            for pos, reason in eval_hits.get(cat_k, []):
                if pos not in row_to_cat_reason:
                    row_to_cat_reason[pos] = (cat_k, reason)
                    removed_by_cat[cat_k] = removed_by_cat.get(cat_k, 0) + 1

        removed_positions = sorted(row_to_cat_reason.keys())
        removed_count = len(removed_positions)
        after_rows = before_rows - removed_count
        batch_id = f"chkclean_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        backup_path_str = ""

        if removed_count > 0:
            bak_p = _create_checklist_backup(chk_p)
            backup_path_str = str(bak_p)
            _emit(f"[Checklist Cleanup] Created backup -> {bak_p.name}")

            now_iso = datetime.now().isoformat(timespec="seconds")
            removed_df = work_df.iloc[removed_positions].copy().reset_index(drop=True)
            removed_df["Quarantined_At"] = now_iso
            removed_df["Quarantine_Category"] = [row_to_cat_reason[p][0] for p in removed_positions]
            removed_df["Quarantine_Reason"] = [row_to_cat_reason[p][1] for p in removed_positions]
            removed_df["Quarantine_Batch_ID"] = batch_id

            quarantine_total = _append_rows_to_quarantine(removed_df, quar_p)
            keep_mask = ~work_df.index.isin(set(removed_positions))
            cleaned_df = work_df.loc[keep_mask].reset_index(drop=True)
            ordered_cols = list(_cfg.CHECKLIST_COLUMNS) + [
                c for c in cleaned_df.columns if c not in _cfg.CHECKLIST_COLUMNS
            ]
            cleaned_df = cleaned_df[ordered_cols]
            _cfg.atomic_write_bytes(
                chk_p,
                lambda tmp_p: cleaned_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
            )
            _emit(
                f"[Checklist Cleanup] Removed {removed_count:,} row(s) ({before_rows:,} -> {after_rows:,}); "
                f"quarantined to {quar_p.name} (total={quarantine_total:,}). Breakdown: {removed_by_cat}"
            )
        else:
            quarantine_total = int(len(_read_quarantine_df(quar_p)))
            _emit(f"[Checklist Cleanup] 0 rows matched selected categories {active_cats}; checklist unchanged.")

    if refresh_caches and removed_count > 0:
        _refresh_all_checklist_caches()

    try:
        from Core.master_logger import log_master_event

        log_master_event(
            "DEV_TOOL",
            f"Checklist cleanup completed: removed={removed_count} ({before_rows} -> {after_rows})",
            extra={
                "removed_by_category": removed_by_cat,
                "backup_path": backup_path_str,
                "quarantine_path": str(quar_p),
            },
        )
    except Exception:
        pass

    return {
        "ok": True,
        "success": True,
        "dry_run": False,
        "batch_id": batch_id if removed_count > 0 else "",
        "selected_categories": active_cats,
        "before_rows": before_rows,
        "after_rows": after_rows,
        "removed_count": removed_count,
        "removed_by_category": removed_by_cat,
        "backup_path": backup_path_str,
        "checklist_path": str(chk_p),
        "quarantine_path": str(quar_p),
        "quarantine_total": quarantine_total,
    }


def restore_quarantined_rows(
    *,
    batch_id: Optional[str] = None,
    categories: Optional[Sequence[str]] = None,
    row_indices: Optional[Sequence[int]] = None,
    restore_all: bool = False,
    checklist_path: Optional[Path | str] = None,
    quarantine_path: Optional[Path | str] = None,
    refresh_caches: bool = True,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Moves selected (or all when `restore_all=True` or no filter specified) rows from
    `Master_Checklist_Quarantine.csv` back into `Master_Checklist.csv`, strips quarantine
    metadata columns, updates `Master_Checklist_Quarantine.csv`, and refreshes caches.
    """
    chk_p = _resolve_checklist_path(checklist_path)
    quar_p = _resolve_quarantine_path(quarantine_path, chk_p)

    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    chk_lock = chk_p.with_suffix(chk_p.suffix + ".lock")
    quar_lock = quar_p.with_suffix(quar_path_suf := (quar_p.suffix + ".lock"))
    _ = quar_path_suf
    chk_p.parent.mkdir(parents=True, exist_ok=True)
    quar_p.parent.mkdir(parents=True, exist_ok=True)

    with _cfg.interprocess_file_lock(chk_lock, timeout=30.0):
        with _cfg.interprocess_file_lock(quar_lock, timeout=30.0):
            quar_df = _read_quarantine_df(quar_p).reset_index(drop=True)
            chk_df = _read_checklist_df(chk_p).reset_index(drop=True)

            if quar_df.empty:
                return {
                    "ok": True,
                    "success": True,
                    "restored_count": 0,
                    "after_rows": int(len(chk_df)),
                    "remaining_quarantined": 0,
                    "checklist_path": str(chk_p),
                    "quarantine_path": str(quar_p),
                }

            clean_batch = str(batch_id or "").strip()
            cat_set = {str(c).strip() for c in (categories or []) if str(c or "").strip()}
            idx_set = (
                {int(i) for i in row_indices if str(i).lstrip("-").isdigit()}
                if row_indices is not None
                else None
            )

            no_filters = (not clean_batch) and (not cat_set) and (idx_set is None)
            if restore_all or no_filters:
                sel_mask = pd.Series(True, index=quar_df.index)
            else:
                sel_mask = pd.Series(True, index=quar_df.index)
                if clean_batch:
                    sel_mask = sel_mask & (quar_df["Quarantine_Batch_ID"].astype(str).str.strip() == clean_batch)
                if cat_set:
                    sel_mask = sel_mask & quar_df["Quarantine_Category"].astype(str).str.strip().isin(cat_set)
                if idx_set is not None:
                    sel_mask = sel_mask & quar_df.index.isin(idx_set)

            to_restore_q = quar_df.loc[sel_mask].copy().reset_index(drop=True)
            remaining_q = quar_df.loc[~sel_mask].copy().reset_index(drop=True)

            if to_restore_q.empty:
                return {
                    "ok": True,
                    "success": True,
                    "restored_count": 0,
                    "after_rows": int(len(chk_df)),
                    "remaining_quarantined": int(len(remaining_q)),
                    "checklist_path": str(chk_p),
                    "quarantine_path": str(quar_p),
                }

            chk_cols = list(_cfg.CHECKLIST_COLUMNS) + [
                c
                for c in chk_df.columns
                if c not in _cfg.CHECKLIST_COLUMNS and c not in QUARANTINE_META_COLUMNS
            ]
            for col in chk_cols:
                if col not in to_restore_q.columns:
                    to_restore_q[col] = ""
                if col not in chk_df.columns:
                    chk_df[col] = ""

            # Deduplicate only rows that were NOT quarantined as `exact_duplicate_row` and already
            # exist verbatim (all checklist columns identical) in `chk_df`.
            non_dup_mask = to_restore_q.get("Quarantine_Reason", pd.Series("", index=to_restore_q.index)) != "exact_duplicate_row"
            restore_clean = to_restore_q[chk_cols].copy()
            if not chk_df.empty and bool(non_dup_mask.any()):
                existing_tuples = {
                    tuple(str(v) for v in r)
                    for r in chk_df[chk_cols].itertuples(index=False, name=None)
                }
                keep_restore_rows: list[int] = []
                for r_i in range(len(restore_clean)):
                    if bool(non_dup_mask.iloc[r_i]):
                        t_val = tuple(str(restore_clean.iloc[r_i][c]) for c in chk_cols)
                        if t_val in existing_tuples:
                            continue
                    keep_restore_rows.append(r_i)
                restore_clean = restore_clean.iloc[keep_restore_rows].reset_index(drop=True)

            merged_df = (
                restore_clean
                if chk_df.empty
                else pd.concat([chk_df[chk_cols], restore_clean], ignore_index=True)
            )
            restored_count = int(len(restore_clean))

            _cfg.atomic_write_bytes(
                chk_p,
                lambda tmp_p: merged_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
            )
            _cfg.atomic_write_bytes(
                quar_p,
                lambda tmp_p: remaining_q.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
            )
            _emit(
                f"[Checklist Restore] Restored {restored_count:,} row(s) back to {chk_p.name} "
                f"(after_rows={len(merged_df):,}, remaining_quarantined={len(remaining_q):,})."
            )

    if refresh_caches and restored_count > 0:
        _refresh_all_checklist_caches()

    try:
        from Core.master_logger import log_master_event

        log_master_event(
            "DEV_TOOL",
            f"Restored {restored_count} quarantined checklist row(s) (remaining={len(remaining_q)})",
        )
    except Exception:
        pass

    return {
        "ok": True,
        "success": True,
        "restored_count": restored_count,
        "after_rows": int(len(merged_df)),
        "remaining_quarantined": int(len(remaining_q)),
        "checklist_path": str(chk_p),
        "quarantine_path": str(quar_p),
    }


def apply_auto_clean_to_dataframe(
    df: pd.DataFrame,
    *,
    rules_path: Optional[Path | str] = None,
    quarantine_path: Optional[Path | str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """
    Post-rebuild hook called when `Master_Checklist.csv` is rebuilt from `Set_Checklists`:
    checks `load_checklist_cleanup_rules(rules_path)`; when `auto_clean_on_rebuild` is truthy,
    strips enabled categories from `df`, appends removed rows to `Master_Checklist_Quarantine.csv`,
    logs counts via `log_fn`, and returns `(cleaned_df, summary)`.
    """
    if df is None or df.empty:
        return df, {
            "auto_clean_applied": False,
            "before_rows": 0,
            "after_rows": 0,
            "removed_count": 0,
            "removed_by_category": {},
        }

    rules = load_checklist_cleanup_rules(rules_path)
    if not bool(rules.get("auto_clean_on_rebuild", False)):
        return df, {
            "auto_clean_applied": False,
            "before_rows": int(len(df)),
            "after_rows": int(len(df)),
            "removed_count": 0,
            "removed_by_category": {},
        }

    active_cats = _resolve_selected_categories(None, rules, allow_remove_real_redemptions=False)
    if not active_cats:
        return df, {
            "auto_clean_applied": False,
            "before_rows": int(len(df)),
            "after_rows": int(len(df)),
            "removed_count": 0,
            "removed_by_category": {},
        }

    work_df = df.reset_index(drop=True)
    if "Set" in work_df.columns:
        canon_lkp = build_canonical_set_name_lookup()
        work_df["Set"] = work_df["Set"].map(lambda v: normalize_set_name_casing(v, canonical_lookup=canon_lkp))
    before_rows = int(len(work_df))
    eval_hits = _evaluate_checklist_dataframe(work_df)

    row_to_cat_reason: dict[int, tuple[str, str]] = {}
    removed_by_cat: dict[str, int] = {k: 0 for k in active_cats}
    for cat_k in active_cats:
        for pos, reason in eval_hits.get(cat_k, []):
            if pos not in row_to_cat_reason:
                row_to_cat_reason[pos] = (cat_k, reason)
                removed_by_cat[cat_k] = removed_by_cat.get(cat_k, 0) + 1

    removed_positions = sorted(row_to_cat_reason.keys())
    removed_count = len(removed_positions)
    if removed_count == 0:
        return df, {
            "auto_clean_applied": True,
            "before_rows": before_rows,
            "after_rows": before_rows,
            "removed_count": 0,
            "removed_by_category": removed_by_cat,
        }

    quar_p = _resolve_quarantine_path(quarantine_path)
    batch_id = f"autorebuild_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    now_iso = datetime.now().isoformat(timespec="seconds")

    removed_df = work_df.iloc[removed_positions].copy().reset_index(drop=True)
    removed_df["Quarantined_At"] = now_iso
    removed_df["Quarantine_Category"] = [row_to_cat_reason[p][0] for p in removed_positions]
    removed_df["Quarantine_Reason"] = [row_to_cat_reason[p][1] for p in removed_positions]
    removed_df["Quarantine_Batch_ID"] = batch_id
    quar_total = _append_rows_to_quarantine(removed_df, quar_p)

    cleaned_df = work_df.loc[~work_df.index.isin(set(removed_positions))].reset_index(drop=True)
    after_rows = int(len(cleaned_df))

    if callable(log_fn):
        try:
            log_fn(
                f"  🧹 [Checklist Auto-Clean] Stripped {removed_count:,} poison-pill row(s) "
                f"({before_rows:,} -> {after_rows:,}) into {quar_p.name}: {removed_by_cat}"
            )
        except Exception:
            pass

    _refresh_all_checklist_caches()

    return cleaned_df, {
        "auto_clean_applied": True,
        "batch_id": batch_id,
        "before_rows": before_rows,
        "after_rows": after_rows,
        "removed_count": removed_count,
        "removed_by_category": removed_by_cat,
        "quarantine_path": str(quar_p),
        "quarantine_total": quar_total,
    }


__all__ = [
    "CATEGORY_DEFINITIONS",
    "DEFAULT_CATEGORY_STATES",
    "QUARANTINE_META_COLUMNS",
    "apply_auto_clean_to_dataframe",
    "build_canonical_set_name_lookup",
    "clean_checklist_issues",
    "clear_canonical_set_lookup_cache",
    "load_checklist_cleanup_rules",
    "normalize_set_name_casing",
    "restore_quarantined_rows",
    "save_checklist_cleanup_rules",
    "scan_checklist_issues",
]
