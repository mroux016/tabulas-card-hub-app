from __future__ import annotations

"""
Core/tcdb_directory.py — Pure helpers for TCDB Master Set Directory ↔ Tracked Sets
canonical SID matching, sport-suffix-tolerant name normalization, duplicate-SID
blocking on staging/saving, and one-click deduplication of tracked sets.

Designed to be lightweight, zero-side-effect (aside from explicit atomic CSV/JSON
persistence helpers), and directly callable from `launch_tabulas_hub.py` and
`Core/scraper_engine.py`.
"""

import csv
import json
import math
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Union

# Trailing sport suffixes that frequently appear in Tracked Sets folder/set names
# (e.g. "2025 Topps Allen & Ginter Baseball") but are omitted in TCDB Directory
# Set_Name values (e.g. "2025 Topps Allen & Ginter"). Ordered longest-first so
# multi-word sport labels strip cleanly before single-word labels.
TRAILING_SPORT_SUFFIXES: tuple[str, ...] = (
    "mixed martial arts",
    "pro wrestling",
    "auto racing",
    "misc sports",
    "multi sport",
    "non sport",
    "multisport",
    "nonsport",
    "basketball",
    "wrestling",
    "volleyball",
    "baseball",
    "football",
    "softball",
    "lacrosse",
    "cricket",
    "bowling",
    "boxing",
    "gaming",
    "hockey",
    "racing",
    "soccer",
    "tennis",
    "rugby",
    "golf",
    "mma",
)

_TRAILING_SPORT_RE = re.compile(
    r"(?:\s+)(" + "|".join(re.escape(s) for s in TRAILING_SPORT_SUFFIXES) + r")$",
    re.IGNORECASE,
)

_SID_URL_PATH_RE = re.compile(r"/sid/0*(\d+)", re.IGNORECASE)
_SID_URL_QUERY_RE = re.compile(r"(?:[?&]|^)sid\s*[=:/]\s*0*(\d+)\b", re.IGNORECASE)
_PURE_INT_OR_FLOAT_RE = re.compile(r"^\s*0*(\d+)(?:\.0+)?\s*$")
_YEAR_IN_TEXT_RE = re.compile(r"\b((?:18|19|20)\d{2}(?:-\d{2})?)\b")

_EMPTY_SCRAPE_TOKENS = {"", "never", "none", "null", "nan", "n/a", "na", "-"}
_TRUTHY_TOKENS = {"1", "true", "yes", "y", "on"}

_SID_KEYS = ("SID", "sid", "TCDB_SID", "tcdb_sid")
_URL_KEYS = ("TCDB_URL", "tcdb_url", "URL", "url")
_SPORT_KEYS = ("Sport", "sport")
_YEAR_KEYS = ("Year", "year")
_NAME_KEYS = (
    "Set_Name",
    "set_name",
    "Display_Name",
    "display_name",
    "checklist_set_name",
    "Checklist_Set_Name",
    "Folder_Name",
    "folder_name",
)
_SCRAPED_KEYS = ("Last_Scraped", "last_scraped")
_UPGRADED_KEYS = ("Last_Upgraded", "last_upgraded")
_RELEASE_DATE_KEYS = ("Release_Date", "release_date")
_RELEASE_STATUS_KEYS = ("Release_Status", "release_status")


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _first_nonempty(row: dict, keys: tuple[str, ...]) -> str:
    if not isinstance(row, dict):
        return ""
    for k in keys:
        v = row.get(k)
        if v is None:
            continue
        if isinstance(v, float) and math.isnan(v):
            continue
        s = str(v).strip()
        if s and s.lower() not in ("nan", "none", "null"):
            return s
    return ""


def _parse_sid_digits(digits: str) -> str:
    if not digits:
        return ""
    try:
        val = int(digits)
        return str(val) if val > 0 else ""
    except (TypeError, ValueError):
        return ""


def canonical_tcdb_sid(sid: Any = None, url: Any = None) -> str:
    """
    Normalizes a TCDB Set ID (SID) to a canonical positive numeric string stripped
    of whitespace, leading zeros, and float `.0` suffixes (e.g. `"00563439"` ->
    `"563439"`, `563439.0` -> `"563439"`).

    When `sid` is blank or non-numeric, extracts the SID from `url` (supporting
    both path-style `/ViewSet.cfm/sid/563439/...`, `/Checklist.cfm/sid/563439`,
    and query-style `?sid=563439` / `&sid=563439`). Returns `""` if no valid
    positive numeric SID can be extracted.
    """
    if sid is not None and not isinstance(sid, bool):
        if isinstance(sid, int):
            if sid > 0:
                return str(sid)
        elif isinstance(sid, float):
            if math.isfinite(sid) and sid > 0 and sid.is_integer():
                return str(int(sid))
        else:
            s_raw = str(sid).strip()
            if s_raw and s_raw.lower() not in ("nan", "none", "null"):
                m_num = _PURE_INT_OR_FLOAT_RE.match(s_raw)
                if m_num:
                    parsed = _parse_sid_digits(m_num.group(1))
                    if parsed:
                        return parsed
                m_path = _SID_URL_PATH_RE.search(s_raw)
                if m_path:
                    parsed = _parse_sid_digits(m_path.group(1))
                    if parsed:
                        return parsed
                m_q = _SID_URL_QUERY_RE.search(s_raw)
                if m_q:
                    parsed = _parse_sid_digits(m_q.group(1))
                    if parsed:
                        return parsed

    if url is not None and not isinstance(url, bool):
        u_raw = str(url).strip()
        if u_raw and u_raw.lower() not in ("nan", "none", "null"):
            m_path = _SID_URL_PATH_RE.search(u_raw)
            if m_path:
                parsed = _parse_sid_digits(m_path.group(1))
                if parsed:
                    return parsed
            m_q = _SID_URL_QUERY_RE.search(u_raw)
            if m_q:
                parsed = _parse_sid_digits(m_q.group(1))
                if parsed:
                    return parsed

    return ""


def extract_row_sid(row: dict, url_key: str = "") -> str:
    """Extracts canonical TCDB SID from a row dict, falling back to URL fields."""
    if not isinstance(row, dict):
        return canonical_tcdb_sid(url=url_key)
    raw_sid: Any = None
    for k in _SID_KEYS:
        v = row.get(k)
        if v is not None and str(v).strip() != "":
            raw_sid = v
            break
    raw_url = _first_nonempty(row, _URL_KEYS) or str(url_key or "").strip()
    return canonical_tcdb_sid(sid=raw_sid, url=raw_url)


def normalize_directory_set_name(name: str, strip_sport: bool = True) -> str:
    """
    Normalizes a set name for resilient Directory ↔ Tracked matching:
      - Strips Unicode accents, converts underscores to spaces, lowercases.
      - Normalizes common hobby conjunctions/abbreviations (`Allen & Ginter`,
        `Allen and Ginter`, `Allen Ginter`, `Topps A&G` -> `allen and ginter`;
        `&` / `+` -> `and`; `Series One`/`Two` -> `series 1`/`2`).
      - Removes punctuation and collapses whitespace.
      - When `strip_sport=True`, strips trailing sport suffixes (e.g. `Baseball`,
        `Basketball`, `Football`, `Hockey`, `Soccer`, `Racing`, `Wrestling`,
        `Golf`, `Tennis`, `MMA`, `Non-Sport`, `Multi-Sport`, `Boxing`, `Cricket`,
        `Gaming`) so `"2025 Topps Allen & Ginter"` matches
        `"2025 Topps Allen & Ginter Baseball"`.
    """
    if name is None:
        return ""
    s = _strip_accents(str(name)).replace("_", " ").strip().lower()
    if not s:
        return ""

    # Normalize hobby conjunctions / shorthand before punctuation removal
    s = re.sub(r"\btopps\s+a\s*&\s*g\b", "topps allen and ginter", s)
    s = re.sub(
        r"\ballen(?:'s|’s)?\s*(?:&|and|\+)?\s*ginter(?:'s|’s)?\b",
        "allen and ginter",
        s,
    )
    s = re.sub(r"[’'`]", "", s)
    s = re.sub(r"\s*[&+]\s*", " and ", s)
    s = re.sub(r"\bseries\s+one\b", "series 1", s)
    s = re.sub(r"\bseries\s+two\b", "series 2", s)

    # Replace remaining punctuation with spaces and collapse whitespace
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    # Collapse duplicated leading year (e.g. "2025 2025 topps ..." -> "2025 topps ...")
    s = re.sub(r"^((?:18|19|20)\d{2})\s+\1\b", r"\1", s)

    if strip_sport and s:
        while True:
            m = _TRAILING_SPORT_RE.search(s)
            if not m:
                break
            candidate = s[: m.start()].strip()
            # Keep at least one alphabetic word so bare "Baseball" or "1989 Baseball"
            # is never stripped down to empty / bare year.
            if candidate and re.search(r"[a-z]", candidate):
                s = candidate
            else:
                break

    return re.sub(r"\s+", " ", s).strip()


def _parse_timestamp_sortable(raw_val: Any) -> tuple[int, str]:
    """
    Returns `(has_timestamp, sortable_iso)` so newer timestamps compare strictly
    greater than older timestamps across ISO and US date formats, while blank /
    `"NEVER"` values sort lowest at `(0, "")`.
    """
    if raw_val is None:
        return (0, "")
    s = str(raw_val).strip()
    if not s or s.lower() in _EMPTY_SCRAPE_TOKENS:
        return (0, "")

    # Strip trailing timezone marker like Z
    s_clean = re.sub(r"Z$", "", s).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    ):
        try:
            dt = datetime.strptime(s_clean[:19], fmt)
            return (1, dt.strftime("%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue

    # ISO-like prefix fallback (e.g. with fractional seconds or offset)
    m_iso = re.match(
        r"^(\d{4})-(\d{2})-(\d{2})(?:[T\s](\d{2}):(\d{2})(?::(\d{2}))?)?",
        s_clean,
    )
    if m_iso:
        yr, mo, dy = m_iso.group(1), m_iso.group(2), m_iso.group(3)
        hh = m_iso.group(4) or "00"
        mm = m_iso.group(5) or "00"
        ss = m_iso.group(6) or "00"
        return (1, f"{yr}-{mo}-{dy} {hh}:{mm}:{ss}")

    # Non-empty unrecognized non-NEVER string still beats NEVER
    return (1, s_clean)


def _row_is_downloaded(row: dict) -> bool:
    if not isinstance(row, dict):
        return False
    for flag_k in ("is_downloaded", "Is_Downloaded", "downloaded", "Downloaded", "has_checklist", "Has_Checklist"):
        v = row.get(flag_k)
        if isinstance(v, bool):
            if v:
                return True
        elif v is not None and str(v).strip().lower() in _TRUTHY_TOKENS:
            return True
    last_scraped = _first_nonempty(row, _SCRAPED_KEYS)
    return bool(last_scraped and last_scraped.lower() not in _EMPTY_SCRAPE_TOKENS)


def _iter_normalized_rows(rows_or_mapping: Any) -> list[dict]:
    """
    Normalizes either a `list[dict]` / iterable of dicts OR a `dict[url, meta]`
    (as stored in `tracked_sets.json`) into a list of shallow-copied row dicts.
    """
    if rows_or_mapping is None:
        return []
    out: list[dict] = []
    if isinstance(rows_or_mapping, dict):
        for url_k, meta in rows_or_mapping.items():
            u = str(url_k or "").strip()
            if isinstance(meta, dict):
                item = dict(meta)
                if u and not _first_nonempty(item, _URL_KEYS):
                    item["TCDB_URL"] = u
                out.append(item)
            elif isinstance(meta, str):
                out.append({"TCDB_URL": u, "Folder_Name": meta.strip()})
        return out

    if isinstance(rows_or_mapping, Iterable) and not isinstance(rows_or_mapping, (str, bytes)):
        for row in rows_or_mapping:
            if isinstance(row, dict):
                out.append(dict(row))
    return out


def _extract_row_names(row: dict) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for k in _NAME_KEYS:
        v = row.get(k)
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in ("nan", "none", "null") and s not in seen:
            seen.add(s)
            names.append(s)
    return names


def _extract_row_sport(row: dict, sport_key: str = "Sport") -> str:
    if sport_key and row.get(sport_key):
        s = str(row.get(sport_key) or "").strip()
        if s and s.lower() not in ("nan", "none", "null"):
            return s.lower()
    return _first_nonempty(row, _SPORT_KEYS).lower()


def _extract_row_year(row: dict, norm_name: str = "") -> str:
    yr = _first_nonempty(row, _YEAR_KEYS)
    if yr:
        m = _YEAR_IN_TEXT_RE.search(yr)
        if m:
            return m.group(1)
        return yr
    if norm_name:
        m = _YEAR_IN_TEXT_RE.search(norm_name)
        if m:
            return m.group(1)
    return ""


def _tracked_row_rank(row: dict, prefer_latest_scraped: bool = True) -> tuple:
    """
    Scoring tuple used to pick the winning row when deduplicating or resolving
    collisions:
      1. Most recently scraped (when `prefer_latest_scraped=True`)
      2. Most recently upgraded
      3. Presence of a valid canonical SID
      4. Metadata completeness (count of populated fields)
      5. URL specificity (length of TCDB_URL)
    """
    has_scraped, scraped_iso = _parse_timestamp_sortable(_first_nonempty(row, _SCRAPED_KEYS))
    has_upgraded, upgraded_iso = _parse_timestamp_sortable(_first_nonempty(row, _UPGRADED_KEYS))
    has_sid = 1 if extract_row_sid(row) else 0
    url_s = _first_nonempty(row, _URL_KEYS)
    has_amp_url = 1 if "allen-&-ginter" in url_s.lower() else 0

    completeness = 0
    for group in (_URL_KEYS, _SID_KEYS, _SPORT_KEYS, _YEAR_KEYS, _RELEASE_DATE_KEYS, ("Manufacturer", "manufacturer"), _NAME_KEYS):
        if _first_nonempty(row, group):
            completeness += 1

    if prefer_latest_scraped:
        return (has_scraped, scraped_iso, has_upgraded, upgraded_iso, has_sid, completeness, has_amp_url, len(url_s))
    return (has_sid, completeness, has_scraped, scraped_iso, has_upgraded, upgraded_iso, has_amp_url, len(url_s))


def build_tracked_lookup(
    tracked_rows: Any,
    *,
    sport_key: str = "Sport",
) -> dict[str, Any]:
    """
    Builds a fast, multi-index lookup dictionary from tracked (or downloaded/cart)
    set rows. Accepts either a `list[dict]` (API/CSV rows) or a `dict[url, meta]`
    (as stored in `tracked_sets.json`).

    Indexes by:
      - `by_sid`: canonical TCDB SID -> winning row dict
      - `by_url`: lowercased stripped URL -> winning row dict
      - `by_sport_name`: `(sport_lower, normalized_name_no_sport)` -> winning row dict
      - `by_name`: `normalized_name_no_sport` -> winning row dict (fallback only when
        sport is absent on either side)
    """
    rows = _iter_normalized_rows(tracked_rows)
    by_sid: dict[str, dict] = {}
    by_url: dict[str, dict] = {}
    by_sport_name: dict[tuple[str, str], dict] = {}
    by_name: dict[str, dict] = {}

    def _put_best(target: dict, key: Any, row: dict) -> None:
        if key not in target or _tracked_row_rank(row) > _tracked_row_rank(target[key]):
            target[key] = row

    for row in rows:
        sid = extract_row_sid(row)
        url_low = _first_nonempty(row, _URL_KEYS).lower().rstrip("/")
        sport_low = _extract_row_sport(row, sport_key=sport_key)

        if sid:
            _put_best(by_sid, sid, row)
        if url_low:
            _put_best(by_url, url_low, row)

        for raw_name in _extract_row_names(row):
            norm_nm = normalize_directory_set_name(raw_name, strip_sport=True)
            if not norm_nm:
                continue
            _put_best(by_sport_name, (sport_low, norm_nm), row)
            _put_best(by_name, norm_nm, row)

    return {
        "by_sid": by_sid,
        "by_url": by_url,
        "by_sport_name": by_sport_name,
        "by_name": by_name,
        "count": len(rows),
    }


def _match_against_lookup(
    entry_sid: str,
    entry_url_low: str,
    entry_sport_low: str,
    entry_norm_names: list[str],
    lookup: Optional[dict[str, Any]],
) -> tuple[Optional[dict], str]:
    """
    Matches a directory entry against a lookup built by `build_tracked_lookup`.
    Priority order:
      1. Canonical TCDB SID (`"sid"`)
      2. Exact URL (`"url"`)
      3. Normalized set name with trailing sport stripped (`"name"`), sport-aware
         so different sports (e.g. Football vs Basketball) never falsely collide.
    """
    if not lookup:
        return None, ""

    by_sid = lookup.get("by_sid") or {}
    if entry_sid and entry_sid in by_sid:
        return by_sid[entry_sid], "sid"

    by_url = lookup.get("by_url") or {}
    if entry_url_low and entry_url_low in by_url:
        return by_url[entry_url_low], "url"

    by_sport_name = lookup.get("by_sport_name") or {}
    by_name = lookup.get("by_name") or {}
    for norm_nm in entry_norm_names:
        if entry_sport_low:
            if (entry_sport_low, norm_nm) in by_sport_name:
                return by_sport_name[(entry_sport_low, norm_nm)], "name"
            if ("", norm_nm) in by_sport_name:
                return by_sport_name[("", norm_nm)], "name"
        else:
            if norm_nm in by_name:
                return by_name[norm_nm], "name"

    return None, ""


def match_directory_entry_status(
    entry: dict,
    tracked_lookup: Optional[dict[str, Any]],
    downloaded_lookup: Optional[dict[str, Any]] = None,
    cart_lookup: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Resolves a Master Set Directory row's status against Tracked, Downloaded, and
    optional Staged Cart lookups.

    Matching order:
      1. Canonical TCDB SID first (from `SID` column or extracted from `TCDB_URL`).
      2. Exact URL match.
      3. Normalized set name fallback (whitespace collapse + trailing sport-suffix
         stripping, sport-aware) when SID is absent or unmatched.

    Status priority:
      `"Downloaded"` > `"Tracked"` > `"In Cart"` > `"Pre-Release"` > `"Available"`.

    A tracked row whose `Last_Scraped` / `last_scraped` is populated (not blank or
    `"NEVER"`) or whose `is_downloaded` flag is truthy is classified as `"Downloaded"`
    (with both `is_tracked=True` and `is_downloaded=True`).
    """
    entry_dict = entry if isinstance(entry, dict) else {}
    entry_sid = extract_row_sid(entry_dict)
    entry_url_low = _first_nonempty(entry_dict, _URL_KEYS).lower().rstrip("/")
    entry_sport_low = _extract_row_sport(entry_dict)
    entry_norm_names: list[str] = []
    seen_nm: set[str] = set()
    for raw_nm in _extract_row_names(entry_dict):
        nm = normalize_directory_set_name(raw_nm, strip_sport=True)
        if nm and nm not in seen_nm:
            seen_nm.add(nm)
            entry_norm_names.append(nm)

    matched_tracked, tracked_by = _match_against_lookup(
        entry_sid, entry_url_low, entry_sport_low, entry_norm_names, tracked_lookup
    )
    matched_downloaded, downloaded_by = _match_against_lookup(
        entry_sid, entry_url_low, entry_sport_low, entry_norm_names, downloaded_lookup
    )
    matched_cart, cart_by = _match_against_lookup(
        entry_sid, entry_url_low, entry_sport_low, entry_norm_names, cart_lookup
    )

    is_tracked = matched_tracked is not None
    is_downloaded = (matched_downloaded is not None) or (is_tracked and _row_is_downloaded(matched_tracked))
    is_in_cart = matched_cart is not None
    is_pre_release = _first_nonempty(entry_dict, _RELEASE_STATUS_KEYS).lower() == "pre-release"

    if is_downloaded:
        status = "Downloaded"
    elif is_tracked:
        status = "Tracked"
    elif is_in_cart:
        status = "In Cart"
    elif is_pre_release:
        status = "Pre-Release"
    else:
        status = "Available"

    # Report highest-priority match mechanism
    matched_by = ""
    for cand in (downloaded_by, tracked_by, cart_by):
        if cand == "sid":
            matched_by = "sid"
            break
    if not matched_by:
        matched_by = tracked_by or downloaded_by or cart_by or ""

    return {
        "status": status,
        "is_tracked": is_tracked,
        "is_downloaded": is_downloaded,
        "is_in_cart": is_in_cart,
        "is_pre_release": is_pre_release,
        "matched_by": matched_by,
        "canonical_sid": entry_sid,
        "matched_tracked": matched_tracked,
    }


def enrich_directory_rows_with_status(
    directory_rows: list[dict],
    tracked_rows: Any,
    downloaded_rows: Any = None,
    cart_rows: Any = None,
) -> list[dict]:
    """
    Batch-enriches Master Set Directory rows with canonical `SID`, `Status`,
    `Is_Tracked`, `Is_Downloaded`, `Is_In_Cart`, and `Matched_By` fields.
    """
    tracked_lookup = build_tracked_lookup(tracked_rows)
    downloaded_lookup = build_tracked_lookup(downloaded_rows) if downloaded_rows is not None else None
    cart_lookup = build_tracked_lookup(cart_rows) if cart_rows is not None else None

    enriched: list[dict] = []
    for row in directory_rows or []:
        if not isinstance(row, dict):
            continue
        r = dict(row)
        res = match_directory_entry_status(
            r,
            tracked_lookup=tracked_lookup,
            downloaded_lookup=downloaded_lookup,
            cart_lookup=cart_lookup,
        )
        if res["canonical_sid"]:
            r["SID"] = res["canonical_sid"]
        r["Status"] = res["status"]
        r["Is_Tracked"] = res["is_tracked"]
        r["Is_Downloaded"] = res["is_downloaded"]
        r["Is_In_Cart"] = res["is_in_cart"]
        r["Matched_By"] = res["matched_by"]
        enriched.append(r)
    return enriched


def _fallback_name_year_key(row: dict) -> Optional[tuple[str, str, str]]:
    """
    Builds `(sport_lower, year_str, normalized_name_no_sport)` fallback identity key
    for rows missing a TCDB SID.
    """
    names = _extract_row_names(row)
    if not names:
        return None
    norm_nm = normalize_directory_set_name(names[0], strip_sport=True)
    if not norm_nm:
        return None
    sport_low = _extract_row_sport(row)
    year_s = _extract_row_year(row, norm_name=norm_nm)
    return (sport_low, year_s, norm_nm)


def filter_new_tracked_sets(
    existing_rows: Any,
    incoming_rows: Any,
) -> tuple[list[dict], list[dict], str]:
    """
    Filters `incoming_rows` before staging or saving into Tracked Sets, blocking
    any entry whose canonical TCDB SID already exists in `existing_rows` OR
    duplicates an earlier row in `incoming_rows`.

    When an incoming row has no SID, falls back to exact URL and
    `(sport, year, normalized_name_no_sport)` duplicate detection.

    Returns:
      `(accepted_rows, skipped_duplicates, summary_message)`
    """
    existing_list = _iter_normalized_rows(existing_rows)
    incoming_list = _iter_normalized_rows(incoming_rows)

    seen_sids: set[str] = set()
    seen_urls: set[str] = set()
    seen_fallback_keys: set[tuple[str, str, str]] = set()

    for row in existing_list:
        sid = extract_row_sid(row)
        if sid:
            seen_sids.add(sid)
        u_low = _first_nonempty(row, _URL_KEYS).lower().rstrip("/")
        if u_low:
            seen_urls.add(u_low)
        fk = _fallback_name_year_key(row)
        if fk:
            seen_fallback_keys.add(fk)

    accepted_rows: list[dict] = []
    skipped_duplicates: list[dict] = []
    skipped_sids: list[str] = []

    for row in incoming_list:
        sid = extract_row_sid(row)
        u_low = _first_nonempty(row, _URL_KEYS).lower().rstrip("/")
        fk = _fallback_name_year_key(row)

        skip_reason = ""
        if sid and sid in seen_sids:
            skip_reason = f"duplicate SID {sid}"
            if sid not in skipped_sids:
                skipped_sids.append(sid)
        elif not sid and u_low and u_low in seen_urls:
            skip_reason = "duplicate URL"
        elif not sid and fk and fk in seen_fallback_keys:
            skip_reason = "duplicate set name"

        if skip_reason:
            skipped_copy = dict(row)
            skipped_copy["_skip_reason"] = skip_reason
            if sid:
                skipped_copy["_canonical_sid"] = sid
            skipped_duplicates.append(skipped_copy)
            continue

        accepted_rows.append(dict(row))
        if sid:
            seen_sids.add(sid)
        if u_low:
            seen_urls.add(u_low)
        if fk:
            seen_fallback_keys.add(fk)

    acc_n = len(accepted_rows)
    skip_n = len(skipped_duplicates)
    if acc_n == 0 and skip_n == 0:
        summary_message = "No sets to add."
    elif skip_n == 0:
        summary_message = f"Added {acc_n} new set(s) to Tracked Sets."
    else:
        sid_detail = ""
        if skipped_sids:
            preview = ", ".join(skipped_sids[:5])
            suffix = f" (+{len(skipped_sids) - 5} more)" if len(skipped_sids) > 5 else ""
            sid_detail = f" (SID{'s' if len(skipped_sids) > 1 else ''}: {preview}{suffix})"
        if acc_n == 0:
            summary_message = (
                f"Skipped {skip_n} duplicate set(s) already in Tracked Sets{sid_detail}."
            )
        else:
            summary_message = (
                f"Added {acc_n} new set(s); skipped {skip_n} duplicate set(s) already in Tracked Sets{sid_detail}."
            )

    return accepted_rows, skipped_duplicates, summary_message


def _merge_missing_metadata(winner: dict, losers: list[dict]) -> dict:
    """Backfills blank metadata fields on `winner` from `losers` without overwriting populated fields."""
    merged = dict(winner)
    for loser in losers:
        for k, v in loser.items():
            if k.startswith("_"):
                continue
            cur = merged.get(k)
            cur_s = "" if cur is None else str(cur).strip()
            val_s = "" if v is None else str(v).strip()
            if not val_s or val_s.lower() in _EMPTY_SCRAPE_TOKENS:
                continue
            if not cur_s or cur_s.lower() in _EMPTY_SCRAPE_TOKENS:
                merged[k] = v
    # Ensure canonical SID is populated if present on winner or losers
    win_sid = extract_row_sid(merged)
    if win_sid and ("SID" in merged or "sid" in merged):
        if "SID" in merged:
            merged["SID"] = win_sid
        if "sid" in merged:
            merged["sid"] = win_sid
    return merged


def deduplicate_tracked_sets(
    rows: Any,
    *,
    prefer_latest_scraped: bool = True,
) -> tuple[list[dict], list[dict], dict[str, Any]]:
    """
    Deduplicates tracked-set rows by canonical TCDB SID first, falling back to
    `(sport, year, normalized_name_no_sport)` when a row is missing a SID.

    Two rows with DIFFERENT valid canonical SIDs are kept distinct.
    A SID-less row matching a SID-bearing row's `(sport, year, normalized_name)` is
    merged into that group so orphaned duplicates are cleaned up.

    Within each duplicate group, retains the **most recently scraped** entry (or
    richest/most-complete metadata entry if timestamps tie) and backfills any blank
    metadata fields on the winner from discarded duplicates.

    Returns:
      `(deduped_rows, removed_rows, stats)`
    """
    input_rows = _iter_normalized_rows(rows)
    before_count = len(input_rows)
    if before_count == 0:
        return [], [], {
            "before_count": 0,
            "after_count": 0,
            "removed_count": 0,
            "duplicate_groups": 0,
            "removed_by_sid": 0,
            "removed_by_name": 0,
            "removed_descriptions": [],
        }

    # Phase 1: group rows that have a valid canonical SID
    sid_groups: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    sid_less_entries: list[tuple[int, dict]] = []

    for idx, row in enumerate(input_rows):
        sid = extract_row_sid(row)
        if sid:
            sid_groups[sid].append((idx, row))
        else:
            sid_less_entries.append((idx, row))

    removed_rows: list[dict] = []
    removed_descriptions: list[str] = []
    removed_by_sid = 0
    removed_by_name = 0
    duplicate_groups = 0

    # Resolve SID groups and track their fallback keys so SID-less duplicates can merge in
    sid_winners: list[tuple[int, dict, str]] = []  # (first_idx, merged_row, sid)
    fallback_to_sid_winner_idx: dict[tuple[str, str, str], int] = {}

    for sid, group in sid_groups.items():
        if len(group) > 1:
            duplicate_groups += 1
        ranked = sorted(
            group,
            key=lambda pair: (_tracked_row_rank(pair[1], prefer_latest_scraped=prefer_latest_scraped), -pair[0]),
            reverse=True,
        )
        win_idx, win_row = ranked[0]
        losers = [r for _, r in ranked[1:]]
        merged_win = _merge_missing_metadata(win_row, losers) if losers else dict(win_row)
        first_idx = min(i for i, _ in group)

        for _, dup_r in ranked[1:]:
            removed_rows.append(dict(dup_r))
            removed_by_sid += 1
            lbl = _first_nonempty(dup_r, _NAME_KEYS) or _first_nonempty(dup_r, _URL_KEYS) or sid
            removed_descriptions.append(f"{lbl} (duplicate SID {sid})")

        winner_pos = len(sid_winners)
        sid_winners.append((first_idx, merged_win, sid))
        fk = _fallback_name_year_key(merged_win)
        if fk and fk not in fallback_to_sid_winner_idx:
            fallback_to_sid_winner_idx[fk] = winner_pos

    # Phase 2: resolve SID-less entries against SID-bearing winners and each other
    sid_less_groups: dict[tuple[str, str, str], list[tuple[int, dict]]] = defaultdict(list)
    ungrouped_sid_less: list[tuple[int, dict]] = []
    merged_into_sid_winner: dict[int, list[dict]] = defaultdict(list)

    for idx, row in sid_less_entries:
        fk = _fallback_name_year_key(row)
        if fk and fk in fallback_to_sid_winner_idx:
            w_pos = fallback_to_sid_winner_idx[fk]
            merged_into_sid_winner[w_pos].append(row)
        elif fk:
            sid_less_groups[fk].append((idx, row))
        else:
            ungrouped_sid_less.append((idx, row))

    # Apply any SID-less entries that matched a SID-bearing group
    final_indexed: list[tuple[int, dict]] = []
    for w_pos, (first_idx, win_row, sid) in enumerate(sid_winners):
        extras = merged_into_sid_winner.get(w_pos)
        if extras:
            if len(sid_groups[sid]) == 1:
                duplicate_groups += 1
            candidates = [win_row] + extras
            candidates.sort(
                key=lambda r: _tracked_row_rank(r, prefer_latest_scraped=prefer_latest_scraped),
                reverse=True,
            )
            best_row = _merge_missing_metadata(candidates[0], candidates[1:])
            for dup_r in candidates[1:]:
                removed_rows.append(dict(dup_r))
                removed_by_name += 1
                lbl = _first_nonempty(dup_r, _NAME_KEYS) or _first_nonempty(dup_r, _URL_KEYS) or "unnamed"
                removed_descriptions.append(f"{lbl} (duplicate set name matching SID {sid})")
            final_indexed.append((first_idx, best_row))
        else:
            final_indexed.append((first_idx, win_row))

    # Resolve SID-less-only groups
    for fk, group in sid_less_groups.items():
        if len(group) > 1:
            duplicate_groups += 1
        ranked = sorted(
            group,
            key=lambda pair: (_tracked_row_rank(pair[1], prefer_latest_scraped=prefer_latest_scraped), -pair[0]),
            reverse=True,
        )
        _, win_row = ranked[0]
        losers = [r for _, r in ranked[1:]]
        merged_win = _merge_missing_metadata(win_row, losers) if losers else dict(win_row)
        first_idx = min(i for i, _ in group)
        for _, dup_r in ranked[1:]:
            removed_rows.append(dict(dup_r))
            removed_by_name += 1
            lbl = _first_nonempty(dup_r, _NAME_KEYS) or _first_nonempty(dup_r, _URL_KEYS) or fk[2]
            removed_descriptions.append(f"{lbl} (duplicate set name)")
        final_indexed.append((first_idx, merged_win))

    final_indexed.extend(ungrouped_sid_less)
    final_indexed.sort(key=lambda pair: pair[0])
    deduped_rows = [r for _, r in final_indexed]

    stats = {
        "before_count": before_count,
        "after_count": len(deduped_rows),
        "removed_count": len(removed_rows),
        "duplicate_groups": duplicate_groups,
        "removed_by_sid": removed_by_sid,
        "removed_by_name": removed_by_name,
        "removed_descriptions": removed_descriptions,
    }
    return deduped_rows, removed_rows, stats


def _atomic_write_text_local(target_path: Path, text: str, encoding: str = "utf-8") -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _trigger_directory_visual_cache_refresh(
    reason: str = "tcdb_directory_sync",
    changed_sets: Optional[list[str]] = None,
) -> None:
    """Safely invalidates visual pipeline caches after tracked-set directory syncs."""
    clean_sets: list[str] = []
    seen_s: set[str] = set()
    for s in (changed_sets or []):
        sv = str(s or "").strip()
        if sv and sv.lower() not in seen_s:
            seen_s.add(sv.lower())
            clean_sets.append(sv)
    try:
        from Core.vision_grader import invalidate_all_visual_caches

        invalidate_all_visual_caches(
            reason=reason,
            changed_sets=clean_sets or None,
            purge_disk_caches=True,
        )
    except Exception:
        pass


def deduplicate_tracked_sets_csv(
    csv_path: Union[str, Path],
    *,
    prefer_latest_scraped: bool = True,
) -> dict[str, Any]:
    """
    Atomically deduplicates a Tracked Sets CSV file by canonical TCDB SID (falling
    back to normalized name+year when SID is absent), preserving CSV column order
    and keeping the most recently scraped entry for each duplicate group.
    """
    path = Path(csv_path)
    if not path.exists():
        return {
            "before_count": 0,
            "after_count": 0,
            "removed_count": 0,
            "duplicate_groups": 0,
            "removed_by_sid": 0,
            "removed_by_name": 0,
            "removed_descriptions": [],
            "deduped_rows": [],
            "removed_rows": [],
            "modified": False,
        }

    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]

    deduped_rows, removed_rows, stats = deduplicate_tracked_sets(
        rows, prefer_latest_scraped=prefer_latest_scraped
    )

    modified = stats["removed_count"] > 0
    if modified and fieldnames:
        from io import StringIO

        buf = StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(deduped_rows)
        _atomic_write_text_local(path, buf.getvalue(), encoding="utf-8-sig")
        changed_names = [
            _first_nonempty(r, _NAME_KEYS)
            for r in (removed_rows or deduped_rows)
            if isinstance(r, dict) and _first_nonempty(r, _NAME_KEYS)
        ]
        _trigger_directory_visual_cache_refresh(
            reason="tcdb_directory_sync",
            changed_sets=changed_names or None,
        )

    return {
        **stats,
        "deduped_rows": deduped_rows,
        "removed_rows": removed_rows,
        "modified": modified,
    }


def deduplicate_tracked_sets_json(
    json_path: Union[str, Path],
    *,
    prefer_latest_scraped: bool = True,
) -> dict[str, Any]:
    """
    Atomically deduplicates a Tracked Sets JSON registry (either `{url: meta}` dict
    format as used by `tracked_sets.json`, or a `list[dict]`) by canonical TCDB SID
    (falling back to normalized name+year when SID is absent), keeping the most
    recently scraped entry.
    """
    path = Path(json_path)
    if not path.exists():
        return {
            "before_count": 0,
            "after_count": 0,
            "removed_count": 0,
            "duplicate_groups": 0,
            "removed_by_sid": 0,
            "removed_by_name": 0,
            "removed_descriptions": [],
            "deduped_rows": [],
            "removed_rows": [],
            "modified": False,
        }

    with open(path, "r", encoding="utf-8-sig") as f:
        raw_loaded = json.load(f)

    is_dict_format = isinstance(raw_loaded, dict)
    deduped_rows, removed_rows, stats = deduplicate_tracked_sets(
        raw_loaded, prefer_latest_scraped=prefer_latest_scraped
    )

    modified = stats["removed_count"] > 0
    if modified:
        try:
            if path.exists() and path.stat().st_size > 0:
                bak_path = path.with_name(f"{path.stem}.bak{path.suffix}")
                _atomic_write_text_local(bak_path, path.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
        if is_dict_format:
            out_dict: dict[str, dict] = {}
            for row in deduped_rows:
                u = _first_nonempty(row, _URL_KEYS)
                meta = {k: v for k, v in row.items() if k != "TCDB_URL"}
                if u:
                    out_dict[u] = meta
            _atomic_write_text_local(path, json.dumps(out_dict, indent=2), encoding="utf-8")
        else:
            _atomic_write_text_local(path, json.dumps(deduped_rows, indent=2), encoding="utf-8")
        changed_names = [
            _first_nonempty(r, _NAME_KEYS)
            for r in (removed_rows or deduped_rows)
            if isinstance(r, dict) and _first_nonempty(r, _NAME_KEYS)
        ]
        _trigger_directory_visual_cache_refresh(
            reason="tcdb_directory_sync",
            changed_sets=changed_names or None,
        )

    return {
        **stats,
        "deduped_rows": deduped_rows,
        "removed_rows": removed_rows,
        "modified": modified,
    }


# ==============================================================================
# Era Guardrails, Sport-Era Min Years & On-Demand / Topps NOW Pure Filters
# ==============================================================================
MODERN_ERA_CUTOFF_YEAR = 1952

SPORT_ERA_MIN_YEAR: dict[str, int] = {
    "Baseball": 1952,
    "Football": 1933,
    "Basketball": 1948,
    "Hockey": 1910,
    "Soccer": 1950,
    "Racing": 1950,
    "Formula 1": 1950,
    "F1": 1950,
    "NASCAR": 1950,
    "Wrestling": 1954,
    "Golf": 1926,
    "Tennis": 1926,
    "Boxing": 1910,
    "MMA": 2006,
    "UFC": 2006,
    "Multi-Sport": 1933,
    "Gaming": 1993,
    "TCG": 1993,
    "Pokemon": 1996,
    "Magic": 1993,
    "Yu-Gi-Oh": 1999,
    "Marvel": 1966,
    "Star Wars": 1977,
    "Disney": 1930,
    "Entertainment": 1952,
    "Non-Sport": 1952,
    "MLS": 1996,
    "WNBA": 1997,
}

# Absolute earliest plausible card year per sport (used even in pre_1952_vintage mode
# so impossible combinations like 1886 Racing/F1 are always rejected).
SPORT_PLAUSIBLE_MIN_YEAR: dict[str, int] = {
    **SPORT_ERA_MIN_YEAR,
    "Baseball": 1886,
    "Non-Sport": 1880,
}

_SPORT_ALIAS_MAP: dict[str, str] = {
    "baseball": "Baseball",
    "football": "Football",
    "basketball": "Basketball",
    "hockey": "Hockey",
    "soccer": "Soccer",
    "racing": "Racing",
    "auto racing": "Racing",
    "formula 1": "Formula 1",
    "formula1": "Formula 1",
    "f1": "F1",
    "nascar": "NASCAR",
    "wrestling": "Wrestling",
    "pro wrestling": "Wrestling",
    "golf": "Golf",
    "tennis": "Tennis",
    "boxing": "Boxing",
    "mma": "MMA",
    "mixed martial arts": "MMA",
    "ufc": "UFC",
    "multi-sport": "Multi-Sport",
    "multi sport": "Multi-Sport",
    "multisport": "Multi-Sport",
    "misc sports": "Multi-Sport",
    "gaming": "Gaming",
    "tcg": "TCG",
    "pokemon": "Pokemon",
    "pokémon": "Pokemon",
    "magic": "Magic",
    "magic: the gathering": "Magic",
    "mtg": "Magic",
    "yu-gi-oh": "Yu-Gi-Oh",
    "yugioh": "Yu-Gi-Oh",
    "yu-gi-oh!": "Yu-Gi-Oh",
    "marvel": "Marvel",
    "star wars": "Star Wars",
    "disney": "Disney",
    "entertainment": "Entertainment",
    "non-sport": "Non-Sport",
    "non sport": "Non-Sport",
    "nonsport": "Non-Sport",
    "mls": "MLS",
    "wnba": "WNBA",
}

VALID_ERA_MODES = ("modern", "pre_1952_vintage", "all")

_ON_DEMAND_RELEASE_TYPE_TOKENS = {
    "on-demand",
    "on_demand",
    "on demand",
    "on-demand / topps now",
    "on_demand_topps_now",
    "topps_now",
    "topps now",
    "topps-now",
    "instant",
    "panini instant",
    "print-to-order",
    "print_to_order",
    "print to order",
}

_ON_DEMAND_SET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\btopps\s+now\b", re.IGNORECASE),
    re.compile(r"\btopps\s+on[- ]?demand\b", re.IGNORECASE),
    re.compile(r"\bon[- ]?demand\b", re.IGNORECASE),
    re.compile(r"\bproject\s*(?:2020|70|100)\b", re.IGNORECASE),
    re.compile(r"\b(?:topps\s+)?living\s+set\b", re.IGNORECASE),
    re.compile(r"\b(?:topps\s+)?throwback\s+thursday\b", re.IGNORECASE),
    re.compile(r"\btopps\s+total\b.*\b(?:online|on[- ]?demand)\b", re.IGNORECASE),
    re.compile(r"\bpanini\s+instant\b", re.IGNORECASE),
    re.compile(r"\b(?:leaf\s+)?print[- ]?to[- ]?order\b", re.IGNORECASE),
    re.compile(r"\b(?:upper\s+deck\s+|ud\s+)?e[- ]?pack\s+instant\b", re.IGNORECASE),
    re.compile(r"\bgame\s+dated\s+moments\b", re.IGNORECASE),
)


def is_on_demand_or_topps_now(
    set_name: str,
    release_type: str = "",
    *,
    extra_patterns: Optional[Iterable[str]] = None,
) -> bool:
    """
    Pure, configurable filter matching Topps NOW, On-Demand, Project 2020/70/100,
    Living Set, Throwback Thursday, Panini Instant, Leaf Print-to-Order,
    Upper Deck e-Pack Instant / Game Dated Moments, and explicit on-demand release types.
    """
    rt_clean = re.sub(r"\s+", " ", str(release_type or "").strip().lower())
    if rt_clean in _ON_DEMAND_RELEASE_TYPE_TOKENS or (
        "on-demand" in rt_clean or "on_demand" in rt_clean or "topps now" in rt_clean or "topps_now" in rt_clean
    ):
        return True

    name_clean = str(set_name or "").replace("_", " ").strip()
    if not name_clean:
        return False
    for pat in _ON_DEMAND_SET_PATTERNS:
        if pat.search(name_clean):
            return True
    if extra_patterns:
        for raw_pat in extra_patterns:
            p = str(raw_pat or "").strip()
            if p and re.search(p, name_clean, re.IGNORECASE):
                return True
    return False


def normalize_era_mode(era_mode: Any, *, vintage_pre_1952: bool = False, default: str = "modern") -> str:
    """Normalizes era_mode to 'modern', 'pre_1952_vintage', or 'all'."""
    if vintage_pre_1952:
        return "pre_1952_vintage"
    val = str(era_mode or "").strip().lower()
    if val in ("pre_1952_vintage", "pre1952", "pre-1952", "vintage", "vintage_pre_1952", "pre_1952"):
        return "pre_1952_vintage"
    if val in ("modern", "modern_era"):
        return "modern"
    if val == "all":
        return "all"
    return default if default in VALID_ERA_MODES else "modern"


def _canonical_sport_label(sport: str) -> str:
    s = _strip_accents(str(sport or "")).strip()
    if not s:
        return ""
    low = re.sub(r"\s+", " ", s.lower())
    if low in _SPORT_ALIAS_MAP:
        return _SPORT_ALIAS_MAP[low]
    for k in SPORT_ERA_MIN_YEAR:
        if k.lower() == low:
            return k
    return s


def get_sport_era_min_year(sport: str) -> int:
    """Returns the modern/era minimum year floor for the given sport/category."""
    canon = _canonical_sport_label(sport)
    if canon in SPORT_ERA_MIN_YEAR:
        return int(SPORT_ERA_MIN_YEAR[canon])
    return MODERN_ERA_CUTOFF_YEAR


def get_sport_plausible_min_year(sport: str) -> int:
    """Returns the absolute earliest plausible card year for the given sport/category."""
    canon = _canonical_sport_label(sport)
    if canon in SPORT_PLAUSIBLE_MIN_YEAR:
        return int(SPORT_PLAUSIBLE_MIN_YEAR[canon])
    return get_sport_era_min_year(sport)


def is_plausible_sport_year(year: int, sport: str) -> bool:
    """
    Returns True if `year` is physically/historically plausible for `sport`.
    Rejects impossible years like Racing/F1 in 1886 or 1940 even in vintage mode.
    """
    try:
        yr = int(year)
    except Exception:
        return False
    max_yr = datetime.now().year + 3
    if yr < 1880 or yr > max_yr:
        return False
    return yr >= get_sport_plausible_min_year(sport)


def is_pre_modern_era(year: int, sport: str = "") -> bool:
    """Returns True when `year > 0` and `(year < MODERN_ERA_CUTOFF_YEAR or year < get_sport_era_min_year(sport))`."""
    try:
        yr = int(year)
    except Exception:
        return False
    if yr <= 0:
        return False
    return yr < MODERN_ERA_CUTOFF_YEAR or yr < get_sport_era_min_year(sport)


def build_directory_crawl_years(
    sport: str,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    *,
    era_mode: str = "modern",
    vintage_pre_1952: bool = False,
) -> list[int]:
    """
    Builds the ordered (newest-first) list of valid crawl years for `(sport, era_mode)`
    while strictly enforcing `SPORT_ERA_MIN_YEAR`, `is_plausible_sport_year`, and
    `MODERN_ERA_CUTOFF_YEAR` (1952).
    """
    mode = normalize_era_mode(era_mode, vintage_pre_1952=vintage_pre_1952, default="modern")
    now_yr = datetime.now().year
    eff_end = int(end_year) if end_year is not None else now_yr

    if mode == "pre_1952_vintage":
        plausible_floor = get_sport_plausible_min_year(sport)
        eff_start = max(int(start_year) if start_year is not None else plausible_floor, plausible_floor)
        eff_end = min(eff_end, MODERN_ERA_CUTOFF_YEAR - 1)
    elif mode == "modern":
        sport_floor = max(MODERN_ERA_CUTOFF_YEAR, get_sport_era_min_year(sport))
        eff_start = max(int(start_year) if start_year is not None else sport_floor, sport_floor)
    else:
        plausible_floor = get_sport_plausible_min_year(sport)
        eff_start = max(int(start_year) if start_year is not None else plausible_floor, plausible_floor)

    if eff_start > eff_end:
        return []
    return [yr for yr in range(eff_end, eff_start - 1, -1) if is_plausible_sport_year(yr, sport)]


# ==============================================================================
# Era Guardrails, Sport-Era Min Years & On-Demand / Topps NOW Pure Filters
# ==============================================================================
MODERN_ERA_CUTOFF_YEAR = 1952

SPORT_ERA_MIN_YEAR: dict[str, int] = {
    "Baseball": 1952,
    "Football": 1933,
    "Basketball": 1948,
    "Hockey": 1910,
    "Soccer": 1950,
    "Racing": 1950,
    "Formula 1": 1950,
    "F1": 1950,
    "NASCAR": 1950,
    "Wrestling": 1954,
    "Golf": 1926,
    "Tennis": 1926,
    "Boxing": 1910,
    "MMA": 2006,
    "UFC": 2006,
    "Multi-Sport": 1933,
    "Gaming": 1993,
    "TCG": 1993,
    "Pokemon": 1996,
    "Magic": 1993,
    "Yu-Gi-Oh": 1999,
    "Marvel": 1966,
    "Star Wars": 1977,
    "Disney": 1930,
    "Entertainment": 1952,
    "Non-Sport": 1952,
    "MLS": 1996,
    "WNBA": 1997,
}

# Absolute earliest plausible card year per sport (used even in pre_1952_vintage mode
# so impossible combinations like 1886 Racing/F1 are always rejected).
SPORT_PLAUSIBLE_MIN_YEAR: dict[str, int] = {
    **SPORT_ERA_MIN_YEAR,
    "Baseball": 1886,
    "Non-Sport": 1880,
}

_SPORT_ALIAS_MAP: dict[str, str] = {
    "baseball": "Baseball",
    "football": "Football",
    "basketball": "Basketball",
    "hockey": "Hockey",
    "soccer": "Soccer",
    "racing": "Racing",
    "auto racing": "Racing",
    "formula 1": "Formula 1",
    "formula1": "Formula 1",
    "f1": "F1",
    "nascar": "NASCAR",
    "wrestling": "Wrestling",
    "pro wrestling": "Wrestling",
    "golf": "Golf",
    "tennis": "Tennis",
    "boxing": "Boxing",
    "mma": "MMA",
    "mixed martial arts": "MMA",
    "ufc": "UFC",
    "multi-sport": "Multi-Sport",
    "multi sport": "Multi-Sport",
    "multisport": "Multi-Sport",
    "misc sports": "Multi-Sport",
    "gaming": "Gaming",
    "tcg": "TCG",
    "pokemon": "Pokemon",
    "pokémon": "Pokemon",
    "magic": "Magic",
    "magic: the gathering": "Magic",
    "mtg": "Magic",
    "yu-gi-oh": "Yu-Gi-Oh",
    "yugioh": "Yu-Gi-Oh",
    "yu-gi-oh!": "Yu-Gi-Oh",
    "marvel": "Marvel",
    "star wars": "Star Wars",
    "disney": "Disney",
    "entertainment": "Entertainment",
    "non-sport": "Non-Sport",
    "non sport": "Non-Sport",
    "nonsport": "Non-Sport",
    "mls": "MLS",
    "wnba": "WNBA",
}

VALID_ERA_MODES = ("modern", "pre_1952_vintage", "all")

_ON_DEMAND_RELEASE_TYPE_TOKENS = {
    "on-demand",
    "on_demand",
    "on demand",
    "on-demand / topps now",
    "on_demand_topps_now",
    "topps_now",
    "topps now",
    "topps-now",
    "instant",
    "panini instant",
    "print-to-order",
    "print_to_order",
    "print to order",
}

_ON_DEMAND_SET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\btopps\s+now\b", re.IGNORECASE),
    re.compile(r"\btopps\s+on[- ]?demand\b", re.IGNORECASE),
    re.compile(r"\bon[- ]?demand\b", re.IGNORECASE),
    re.compile(r"\bproject\s*(?:2020|70|100)\b", re.IGNORECASE),
    re.compile(r"\b(?:topps\s+)?living\s+set\b", re.IGNORECASE),
    re.compile(r"\b(?:topps\s+)?throwback\s+thursday\b", re.IGNORECASE),
    re.compile(r"\btopps\s+total\b.*\b(?:online|on[- ]?demand)\b", re.IGNORECASE),
    re.compile(r"\bpanini\s+instant\b", re.IGNORECASE),
    re.compile(r"\b(?:leaf\s+)?print[- ]?to[- ]?order\b", re.IGNORECASE),
    re.compile(r"\b(?:upper\s+deck\s+|ud\s+)?e[- ]?pack\s+instant\b", re.IGNORECASE),
    re.compile(r"\bgame\s+dated\s+moments\b", re.IGNORECASE),
)


def is_on_demand_or_topps_now(
    set_name: str,
    release_type: str = "",
    *,
    extra_patterns: Optional[Iterable[str]] = None,
) -> bool:
    """
    Pure, configurable filter matching Topps NOW, On-Demand, Project 2020/70/100,
    Living Set, Throwback Thursday, Panini Instant, Leaf Print-to-Order,
    Upper Deck e-Pack Instant / Game Dated Moments, and explicit on-demand release types.
    """
    rt_clean = re.sub(r"\s+", " ", str(release_type or "").strip().lower())
    if rt_clean in _ON_DEMAND_RELEASE_TYPE_TOKENS or (
        "on-demand" in rt_clean or "on_demand" in rt_clean or "topps now" in rt_clean or "topps_now" in rt_clean
    ):
        return True

    name_clean = str(set_name or "").replace("_", " ").strip()
    if not name_clean:
        return False
    for pat in _ON_DEMAND_SET_PATTERNS:
        if pat.search(name_clean):
            return True
    if extra_patterns:
        for raw_pat in extra_patterns:
            p = str(raw_pat or "").strip()
            if p and re.search(p, name_clean, re.IGNORECASE):
                return True
    return False


def normalize_era_mode(era_mode: Any, *, vintage_pre_1952: bool = False, default: str = "modern") -> str:
    """Normalizes era_mode to 'modern', 'pre_1952_vintage', or 'all'."""
    if vintage_pre_1952:
        return "pre_1952_vintage"
    val = str(era_mode or "").strip().lower()
    if val in ("pre_1952_vintage", "pre1952", "pre-1952", "vintage", "vintage_pre_1952", "pre_1952"):
        return "pre_1952_vintage"
    if val in ("modern", "modern_era"):
        return "modern"
    if val == "all":
        return "all"
    return default if default in VALID_ERA_MODES else "modern"


def _canonical_sport_label(sport: str) -> str:
    s = _strip_accents(str(sport or "")).strip()
    if not s:
        return ""
    low = re.sub(r"\s+", " ", s.lower())
    if low in _SPORT_ALIAS_MAP:
        return _SPORT_ALIAS_MAP[low]
    for k in SPORT_ERA_MIN_YEAR:
        if k.lower() == low:
            return k
    return s


def get_sport_era_min_year(sport: str) -> int:
    """Returns the modern/era minimum year floor for the given sport/category."""
    canon = _canonical_sport_label(sport)
    if canon in SPORT_ERA_MIN_YEAR:
        return int(SPORT_ERA_MIN_YEAR[canon])
    return MODERN_ERA_CUTOFF_YEAR


def get_sport_plausible_min_year(sport: str) -> int:
    """Returns the absolute earliest plausible card year for the given sport/category."""
    canon = _canonical_sport_label(sport)
    if canon in SPORT_PLAUSIBLE_MIN_YEAR:
        return int(SPORT_PLAUSIBLE_MIN_YEAR[canon])
    return get_sport_era_min_year(sport)


def is_plausible_sport_year(year: int, sport: str) -> bool:
    """
    Returns True if `year` is physically/historically plausible for `sport`.
    Rejects impossible years like Racing/F1 in 1886 or 1940 even in vintage mode.
    """
    try:
        yr = int(year)
    except Exception:
        return False
    max_yr = datetime.now().year + 3
    if yr < 1880 or yr > max_yr:
        return False
    return yr >= get_sport_plausible_min_year(sport)


def is_pre_modern_era(year: int, sport: str = "") -> bool:
    """Returns True when `year > 0` and `(year < MODERN_ERA_CUTOFF_YEAR or year < get_sport_era_min_year(sport))`."""
    try:
        yr = int(year)
    except Exception:
        return False
    if yr <= 0:
        return False
    return yr < MODERN_ERA_CUTOFF_YEAR or yr < get_sport_era_min_year(sport)


def build_directory_crawl_years(
    sport: str,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    *,
    era_mode: str = "modern",
    vintage_pre_1952: bool = False,
) -> list[int]:
    """
    Builds the ordered (newest-first) list of valid crawl years for `(sport, era_mode)`
    while strictly enforcing `SPORT_ERA_MIN_YEAR`, `is_plausible_sport_year`, and
    `MODERN_ERA_CUTOFF_YEAR` (1952).
    """
    mode = normalize_era_mode(era_mode, vintage_pre_1952=vintage_pre_1952, default="modern")
    now_yr = datetime.now().year
    eff_end = int(end_year) if end_year is not None else now_yr

    if mode == "pre_1952_vintage":
        plausible_floor = get_sport_plausible_min_year(sport)
        eff_start = max(int(start_year) if start_year is not None else plausible_floor, plausible_floor)
        eff_end = min(eff_end, MODERN_ERA_CUTOFF_YEAR - 1)
    elif mode == "modern":
        sport_floor = max(MODERN_ERA_CUTOFF_YEAR, get_sport_era_min_year(sport))
        eff_start = max(int(start_year) if start_year is not None else sport_floor, sport_floor)
    else:
        plausible_floor = get_sport_plausible_min_year(sport)
        eff_start = max(int(start_year) if start_year is not None else plausible_floor, plausible_floor)

    if eff_start > eff_end:
        return []
    return [yr for yr in range(eff_end, eff_start - 1, -1) if is_plausible_sport_year(yr, sport)]
