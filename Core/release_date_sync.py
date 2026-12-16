from __future__ import annotations

# ==============================================================================
# Core/release_date_sync.py - UNIFIED TCDB SET RELEASE DATE SYNC ENGINE
# ==============================================================================
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd

import Core.config as _cfg
import Core.scraper_engine as _se
from Core.tcdb_directory import (
    MODERN_ERA_CUTOFF_YEAR,
    SPORT_ERA_MIN_YEAR,
    SPORT_PLAUSIBLE_MIN_YEAR,
    VALID_ERA_MODES,
    get_sport_era_min_year,
    get_sport_plausible_min_year,
    is_on_demand_or_topps_now,
    is_plausible_sport_year,
    is_pre_modern_era,
    normalize_era_mode,
)

__version__ = _cfg.APP_RELEASE_VERSION

_MAX_LOG_LINES = 80
_STORE_LOCK = threading.RLock()
VALID_SYNC_SCOPES = ("tracked", "modern_directory", "all")
DEFAULT_MIN_YEAR = MODERN_ERA_CUTOFF_YEAR

CANONICAL_RELEASE_TYPES: tuple[str, ...] = (
    "Flagship / Retail",
    "Chrome / Hobby",
    "On-Demand / Topps NOW",
    "Factory / Box Set",
    "Box / Multi-Sport",
    "Vintage",
    "Other",
)


def infer_manufacturer(set_name: str, manufacturer: str = "") -> str:
    """Infers canonical card manufacturer/brand from set name and optional explicit manufacturer."""
    ex_clean = str(manufacturer or "").strip()
    name_clean = str(set_name or "").replace("_", " ").strip()
    norm_brand = _cfg.normalize_brand_name(name_clean, existing_mfg=ex_clean)
    if norm_brand and norm_brand != "Other":
        return norm_brand
    if ex_clean and ex_clean.lower() not in ("unknown", "none", "nan", "other", "n/a", "-"):
        return ex_clean
    return norm_brand or "Other"


def infer_release_type(set_name: str, release_type: str = "", year: int = 0) -> str:
    """
    Infers a clean canonical release type label from `set_name`, explicit `release_type`,
    and optional `year` so UI filters work accurately even when directory rows omit columns.
    """
    rt_clean = re.sub(r"\s+", " ", str(release_type or "").strip())
    rt_low = rt_clean.lower()

    if is_on_demand_or_topps_now(set_name, rt_clean):
        return "On-Demand / Topps NOW"

    for canon in CANONICAL_RELEASE_TYPES:
        if rt_low == canon.lower():
            return canon

    low = f" {str(set_name or '').replace('_', ' ').lower()} {rt_low} "
    if any(
        tok in low
        for tok in (
            " chrome ",
            " sapphire ",
            " finest ",
            " prizm ",
            " optic ",
            " select ",
            " mosaic ",
            " obsidian ",
            " immaculate ",
            " national treasures ",
            " flawless ",
            " inception ",
            " tribute ",
            " tier one ",
            " museum collection ",
            " dynasty ",
            " definitive ",
            " luminaries ",
            " transcendent ",
            " triple threads ",
            " sp authentic ",
            " the cup ",
            " hobby ",
        )
    ):
        return "Chrome / Hobby"

    if any(
        tok in low
        for tok in (
            " factory set ",
            " box set ",
            " boxed set ",
            " complete set ",
            " super box ",
            " box sets ",
        )
    ):
        return "Factory / Box Set"

    if any(
        tok in low
        for tok in (
            " multi-sport ",
            " multisport ",
            " multi sport ",
            " sportkings ",
            " goodwin champions ",
            " repack ",
            " super break ",
            " jersey fusion ",
            " pieces of the past ",
        )
    ):
        return "Box / Multi-Sport"

    if (year and 0 < int(year) < MODERN_ERA_CUTOFF_YEAR) or " vintage " in low:
        return "Vintage"

    if any(
        tok in low
        for tok in (
            " series 1 ",
            " series 2 ",
            " update ",
            " heritage ",
            " archives ",
            " opening day ",
            " big league ",
            " gypsy queen ",
            " allen & ginter ",
            " stadium club ",
            " donruss ",
            " score ",
            " hoops ",
            " o-pee-chee ",
            " mvp ",
            " flagship ",
            " major releases ",
            " retail ",
            " base ",
            " topps ",
            " bowman ",
            " upper deck ",
            " panini ",
            " fleer ",
        )
    ):
        return "Flagship / Retail"

    return "Other"


def _normalize_filter_list(values: Optional[list[str] | tuple[str, ...] | set[str]]) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        s = str(v or "").strip()
        if not s:
            continue
        low = s.lower()
        if low not in seen:
            seen.add(low)
            out.append(s)
    return out


def normalize_sync_scope(scope: Any, default: str = "tracked") -> str:
    val = str(scope or "").strip().lower()
    if val in VALID_SYNC_SCOPES:
        return val
    return default if default in VALID_SYNC_SCOPES else "tracked"


def normalize_min_year(min_year: Any, default: int = DEFAULT_MIN_YEAR) -> int:
    try:
        yr = int(str(min_year).strip())
        if 1800 <= yr <= 2100:
            return yr
    except Exception:
        pass
    return int(default)


def _extract_set_year(year_raw: str = "", set_name: str = "", folder_name: str = "") -> int:
    for raw in (year_raw, set_name, folder_name):
        s = str(raw or "").strip()
        if not s:
            continue
        m = re.search(r"(?:^|[^0-9])((?:18|19|20)\d{2})(?:[^0-9]|$)", s)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                continue
    return 0


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _get_store_path(store_path: Optional[Path] = None) -> Path:
    if store_path is not None:
        return Path(store_path)
    return Path(getattr(_cfg, "SET_RELEASE_DATES_FILE", _cfg.CACHE_CHECKLISTS_DIR / "set_release_dates.json"))


def _get_tracking_path(tracking_path: Optional[Path] = None) -> Path:
    if tracking_path is not None:
        return Path(tracking_path)
    return Path(getattr(_se, "TRACKING_FILE", _cfg.TRACKING_FILE))


def _get_directory_path(directory_path: Optional[Path] = None) -> Path:
    if directory_path is not None:
        return Path(directory_path)
    return Path(getattr(_se, "MASTER_DIRECTORY_FILE", _cfg.MASTER_DIRECTORY_CSV_FILE))


def _get_cart_path(cart_path: Optional[Path] = None) -> Path:
    if cart_path is not None:
        return Path(cart_path)
    return Path(getattr(_se, "SET_CART_FILE", _cfg.SET_CART_JSON_FILE))


def load_release_dates_store(store_path: Optional[Path] = None) -> dict[str, Any]:
    """Loads the unified set release-date metadata store (`set_release_dates.json`)."""
    p = _get_store_path(store_path)
    default_store: dict[str, Any] = {
        "version": 1,
        "updated_at": "",
        "by_sid": {},
        "by_key": {},
    }
    if not p.exists():
        return default_store
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return default_store
        by_sid = raw.get("by_sid") if isinstance(raw.get("by_sid"), dict) else {}
        by_key = raw.get("by_key") if isinstance(raw.get("by_key"), dict) else {}
        return {
            "version": int(raw.get("version") or 1),
            "updated_at": str(raw.get("updated_at") or ""),
            "by_sid": by_sid,
            "by_key": by_key,
        }
    except Exception:
        return default_store


def save_release_dates_store(store_data: dict[str, Any], store_path: Optional[Path] = None) -> Path:
    """Atomically persists `set_release_dates.json` via temp file + `os.replace()`."""
    p = _get_store_path(store_path)
    payload = {
        "version": int(store_data.get("version") or 1),
        "updated_at": _now_iso(),
        "by_sid": dict(store_data.get("by_sid") or {}),
        "by_key": dict(store_data.get("by_key") or {}),
    }
    with _STORE_LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        _cfg.atomic_write_text(p, json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return p


def lookup_cached_release_date(
    sid: str = "",
    set_name: str = "",
    tcdb_url: str = "",
    store: Optional[dict[str, Any]] = None,
    store_path: Optional[Path] = None,
) -> dict[str, str]:
    """
    Fast lookup of a set's release date metadata from the shared store by SID, URL, or canonical set key.
    Returns `{"release_date": ..., "release_date_display": ..., "release_status": ...}`.
    """
    data = store if isinstance(store, dict) else load_release_dates_store(store_path=store_path)
    by_sid = data.get("by_sid") if isinstance(data.get("by_sid"), dict) else {}
    by_key = data.get("by_key") if isinstance(data.get("by_key"), dict) else {}

    sid_clean = str(sid or "").strip() or _se.extract_tcdb_sid(str(tcdb_url or ""))
    entry = by_sid.get(sid_clean) if sid_clean else None

    if not isinstance(entry, dict) and set_name:
        ck = _cfg.canonical_set_key(_cfg.format_display_set_name(set_name))
        mapped_sid = str(by_key.get(ck) or "").strip()
        if mapped_sid and isinstance(by_sid.get(mapped_sid), dict):
            entry = by_sid[mapped_sid]
        elif ck and isinstance(by_sid.get(f"key:{ck}"), dict):
            entry = by_sid[f"key:{ck}"]

    if not isinstance(entry, dict):
        return {"release_date": "", "release_date_display": "", "release_status": ""}

    rel_iso = _se.normalize_release_date(str(entry.get("release_date") or ""))
    rel_unrel = bool(entry.get("is_unreleased")) or str(entry.get("release_status") or "").strip().lower() == "pre-release"
    rel_status = "Pre-Release" if _se.is_pre_release_set(rel_iso, is_unreleased_flag=rel_unrel) else ""
    return {
        "release_date": rel_iso,
        "release_date_display": _se.format_release_date_display(rel_iso),
        "release_status": rel_status,
    }


def collect_all_sets_for_release_date_sync(
    tracking_path: Optional[Path] = None,
    directory_path: Optional[Path] = None,
    cart_path: Optional[Path] = None,
    store_path: Optional[Path] = None,
    *,
    scope: str = "all",
    min_year: Optional[int] = None,
    max_year: Optional[int] = None,
    manufacturers: Optional[list[str]] = None,
    sports: Optional[list[str]] = None,
    release_types: Optional[list[str]] = None,
    include_on_demand: bool = False,
    era_mode: Optional[str] = None,
    stats_out: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """
    Collects the deduplicated union of sets for release-date sync according to `scope`,
    `era_mode`, and structured filters (`manufacturers`, `sports`, `release_types`,
    `min_year`, `max_year`, `include_on_demand`).

    Scopes:
      - `"tracked"`: Checklist Builder (`tracked_sets.json`) + Set Cart (`tcdb_set_cart.json`) only.
      - `"modern_directory"`: Tracked Sets + Set Cart + `TCDB_Set_Directory.csv` sets with `year >= min_year`.
      - `"all"`: Full deduplicated union across Tracked Sets, Set Cart, and all `TCDB_Set_Directory.csv` sets.

    Era Modes:
      - `"modern"` (default): Excludes sets `< max(1952, min_year)` and `< get_sport_era_min_year(sport)`.
      - `"pre_1952_vintage"`: Includes ONLY plausible vintage sets (`0 < year < 1952` and `is_plausible_sport_year(year, sport)`).
      - `"all"`: Preserves all plausible years (used when `scope="all"` and `era_mode` is omitted).
    """
    scope_clean = normalize_sync_scope(scope, default="all")
    if era_mode is None:
        resolved_era = "all" if (scope_clean == "all" and min_year is None and max_year is None) else "modern"
    else:
        resolved_era = normalize_era_mode(era_mode, default="modern")

    explicit_min_year = normalize_min_year(min_year, default=MODERN_ERA_CUTOFF_YEAR) if min_year is not None else None
    explicit_max_year = normalize_min_year(max_year, default=2100) if max_year is not None else None
    if resolved_era == "modern":
        eff_min_year = max(MODERN_ERA_CUTOFF_YEAR, explicit_min_year or MODERN_ERA_CUTOFF_YEAR)
    elif resolved_era == "pre_1952_vintage":
        eff_min_year = explicit_min_year
        if explicit_max_year is None or explicit_max_year >= MODERN_ERA_CUTOFF_YEAR:
            explicit_max_year = MODERN_ERA_CUTOFF_YEAR - 1
    else:
        eff_min_year = explicit_min_year

    mfg_filter = _normalize_filter_list(manufacturers)
    sport_filter = _normalize_filter_list(sports)
    rtype_filter = _normalize_filter_list(release_types)
    mfg_filter_low = {m.lower() for m in mfg_filter}
    sport_filter_low = {s.lower() for s in sport_filter}
    rtype_filter_low = {r.lower() for r in rtype_filter}

    store = load_release_dates_store(store_path=store_path)
    by_dedup: dict[str, dict[str, Any]] = {}

    def _register(
        *,
        source: str,
        sid: str,
        tcdb_url: str,
        set_name: str,
        folder_name: str = "",
        year_raw: str = "",
        sport_raw: str = "",
        manufacturer_raw: str = "",
        release_type_raw: str = "",
        release_date: str = "",
        release_status: str = "",
    ) -> None:
        url_clean = str(tcdb_url or "").strip()
        sid_clean = str(sid or "").strip() or _se.extract_tcdb_sid(url_clean)
        disp_name = _cfg.format_display_set_name(set_name or folder_name or (f"SID {sid_clean}" if sid_clean else ""))
        ck = _cfg.canonical_set_key(disp_name) if disp_name else ""

        if sid_clean:
            dedup_key = f"sid:{sid_clean}"
        elif ck:
            dedup_key = f"key:{ck}"
        else:
            return

        yr_val = _extract_set_year(year_raw=year_raw, set_name=disp_name, folder_name=folder_name)
        sport_val = str(sport_raw or "").strip()
        if not sport_val:
            inferred_sp, _, _ = _se._infer_sport_year_mfg(disp_name or folder_name, url_clean)
            sport_val = inferred_sp or "Baseball"
        mfg_val = infer_manufacturer(disp_name or folder_name, manufacturer_raw)
        rtype_val = infer_release_type(disp_name or folder_name, release_type_raw, year=yr_val)
        on_demand_flag = is_on_demand_or_topps_now(disp_name or folder_name, release_type_raw)

        rel_norm = _se.normalize_release_date(release_date)
        rel_stat = str(release_status or "").strip()
        if not rel_norm:
            cached = lookup_cached_release_date(sid=sid_clean, set_name=disp_name, tcdb_url=url_clean, store=store)
            if cached["release_date"]:
                rel_norm = cached["release_date"]
            if not rel_stat and cached["release_status"]:
                rel_stat = cached["release_status"]

        canonical_url = url_clean or (f"https://www.tcdb.com/ViewSet.cfm/sid/{sid_clean}" if sid_clean else "")

        existing = by_dedup.get(dedup_key)
        if existing is None:
            by_dedup[dedup_key] = {
                "dedup_key": dedup_key,
                "sid": sid_clean,
                "set_name": disp_name,
                "folder_name": str(folder_name or "").strip(),
                "year": yr_val,
                "sport": sport_val,
                "manufacturer": mfg_val,
                "release_type": rtype_val,
                "is_on_demand": bool(on_demand_flag),
                "canonical_key": ck,
                "tcdb_url": canonical_url,
                "existing_release_date": rel_norm,
                "existing_release_status": rel_stat,
                "sources": [source],
            }
        else:
            if source not in existing["sources"]:
                existing["sources"].append(source)
            if not existing["sid"] and sid_clean:
                existing["sid"] = sid_clean
            if not existing["tcdb_url"] and canonical_url:
                existing["tcdb_url"] = canonical_url
            if not existing["folder_name"] and folder_name:
                existing["folder_name"] = str(folder_name).strip()
            if not existing.get("year") and yr_val:
                existing["year"] = yr_val
            if not existing.get("sport") and sport_val:
                existing["sport"] = sport_val
            if (not existing.get("manufacturer") or existing.get("manufacturer") == "Other") and mfg_val:
                existing["manufacturer"] = mfg_val
            if (not existing.get("release_type") or existing.get("release_type") == "Other") and rtype_val:
                existing["release_type"] = rtype_val
            if on_demand_flag:
                existing["is_on_demand"] = True
            if not existing["existing_release_date"] and rel_norm:
                existing["existing_release_date"] = rel_norm
            if not existing["existing_release_status"] and rel_stat:
                existing["existing_release_status"] = rel_stat

    # 1. Checklist Builder (tracked_sets.json)
    trk_p = _get_tracking_path(tracking_path)
    if trk_p.exists():
        try:
            raw_trk = json.loads(trk_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_trk, dict):
                for u, m in raw_trk.items():
                    if isinstance(m, dict):
                        fn = str(m.get("folder_name") or "").strip()
                        title = str(m.get("checklist_set_name") or fn).strip()
                        _register(
                            source="checklist_builder",
                            sid=_se.extract_tcdb_sid(u),
                            tcdb_url=str(u),
                            set_name=title or fn,
                            folder_name=fn,
                            year_raw=str(m.get("year") or ""),
                            sport_raw=str(m.get("sport") or ""),
                            manufacturer_raw=str(m.get("manufacturer") or ""),
                            release_type_raw=str(m.get("release_type") or m.get("category") or ""),
                            release_date=str(m.get("release_date") or ""),
                            release_status=str(m.get("release_status") or ""),
                        )
                    elif isinstance(m, str):
                        _register(
                            source="checklist_builder",
                            sid=_se.extract_tcdb_sid(u),
                            tcdb_url=str(u),
                            set_name=m,
                            folder_name=m,
                        )
        except Exception:
            pass

    # 2. Staged Set Cart (tcdb_set_cart.json, optional)
    crt_p = _get_cart_path(cart_path)
    if crt_p.exists():
        try:
            raw_cart = json.loads(crt_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_cart, list):
                for item in raw_cart:
                    if isinstance(item, dict):
                        _register(
                            source="set_cart",
                            sid=str(item.get("SID") or "").strip(),
                            tcdb_url=str(item.get("TCDB_URL") or "").strip(),
                            set_name=str(item.get("Set_Name") or item.get("Folder_Name") or "").strip(),
                            folder_name=str(item.get("Folder_Name") or "").strip(),
                            year_raw=str(item.get("Year") or "").strip(),
                            sport_raw=str(item.get("Sport") or "").strip(),
                            manufacturer_raw=str(item.get("Manufacturer") or "").strip(),
                            release_type_raw=str(item.get("Release_Type") or item.get("Category") or "").strip(),
                            release_date=str(item.get("Release_Date") or "").strip(),
                            release_status=str(item.get("Release_Status") or "").strip(),
                        )
        except Exception:
            pass

    # 3. Set Browser (TCDB_Set_Directory.csv) — included for modern_directory & all scopes
    if scope_clean in ("modern_directory", "all"):
        dir_p = _get_directory_path(directory_path)
        if dir_p.exists():
            try:
                df_dir = pd.read_csv(dir_p, dtype=str, keep_default_na=False)
                for _, row in df_dir.iterrows():
                    sid_r = str(row.get("SID") or "").strip()
                    url_r = str(row.get("TCDB_URL") or "").strip()
                    name_r = str(row.get("Set_Name") or row.get("Folder_Name") or "").strip()
                    folder_r = str(row.get("Folder_Name") or "").strip()
                    year_r = str(row.get("Year") or "").strip()
                    if scope_clean == "modern_directory" and eff_min_year is not None:
                        yr_num = _extract_set_year(year_raw=year_r, set_name=name_r, folder_name=folder_r)
                        sid_check = sid_r or _se.extract_tcdb_sid(url_r)
                        already_present = (f"sid:{sid_check}" in by_dedup) if sid_check else False
                        if yr_num < eff_min_year and not already_present:
                            continue
                    _register(
                        source="set_browser",
                        sid=sid_r,
                        tcdb_url=url_r,
                        set_name=name_r,
                        folder_name=folder_r,
                        year_raw=year_r,
                        sport_raw=str(row.get("Sport") or "").strip(),
                        manufacturer_raw=str(row.get("Manufacturer") or "").strip(),
                        release_type_raw=str(row.get("Release_Type") or row.get("Category") or "").strip(),
                        release_date=str(row.get("Release_Date") or "").strip(),
                        release_status=str(row.get("Release_Status") or "").strip(),
                    )
            except Exception:
                pass

    # 4. Apply Topps NOW / On-Demand, Era, Sport-Era, and Structured Filters
    skipped_on_demand = 0
    skipped_pre_modern = 0
    skipped_sport_era = 0
    skipped_by_filters = 0

    filtered_items: list[dict[str, Any]] = []
    for item in by_dedup.values():
        yr = int(item.get("year") or 0)
        sp = str(item.get("sport") or "").strip()
        mfg = str(item.get("manufacturer") or "").strip()
        rtype = str(item.get("release_type") or "").strip()
        is_od = bool(item.get("is_on_demand"))

        # Topps NOW / On-Demand automatic exclusion unless opted in
        if not include_on_demand and is_od:
            skipped_on_demand += 1
            skipped_by_filters += 1
            continue

        # Era & Sport-Era Guardrails
        if yr > 0:
            if not is_plausible_sport_year(yr, sp):
                skipped_sport_era += 1
                skipped_by_filters += 1
                continue

            if resolved_era == "modern":
                if yr < MODERN_ERA_CUTOFF_YEAR:
                    skipped_pre_modern += 1
                    skipped_by_filters += 1
                    continue
                if yr < get_sport_era_min_year(sp):
                    skipped_sport_era += 1
                    skipped_by_filters += 1
                    continue
            elif resolved_era == "pre_1952_vintage":
                if yr >= MODERN_ERA_CUTOFF_YEAR:
                    skipped_pre_modern += 1
                    skipped_by_filters += 1
                    continue

        elif resolved_era == "pre_1952_vintage":
            skipped_pre_modern += 1
            skipped_by_filters += 1
            continue

        # Explicit min_year / max_year filters (respecting modern_directory tracked/cart priority)
        sources = item.get("sources") or []
        is_tracked_or_cart = ("checklist_builder" in sources) or ("set_cart" in sources)
        if explicit_min_year is not None and yr > 0:
            if not (scope_clean == "modern_directory" and is_tracked_or_cart) and yr < explicit_min_year:
                skipped_by_filters += 1
                continue
        if explicit_max_year is not None and yr > 0 and yr > explicit_max_year:
            skipped_by_filters += 1
            continue

        # Structured attribute filters
        if mfg_filter_low and mfg.lower() not in mfg_filter_low:
            skipped_by_filters += 1
            continue
        if sport_filter_low and sp.lower() not in sport_filter_low:
            skipped_by_filters += 1
            continue
        if rtype_filter_low and rtype.lower() not in rtype_filter_low:
            skipped_by_filters += 1
            continue

        filtered_items.append(item)

    def _sort_key(x: dict[str, Any]) -> tuple[int, int, str, str]:
        sources = x.get("sources") or []
        if "checklist_builder" in sources:
            prio = 0
        elif "set_cart" in sources:
            prio = 1
        else:
            prio = 2
        return (prio, -int(x.get("year") or 0), str(x.get("set_name") or "").lower(), str(x.get("sid") or ""))

    filtered_items.sort(key=_sort_key)

    if isinstance(stats_out, dict):
        stats_out.update(
            {
                "skipped_on_demand": skipped_on_demand,
                "skipped_pre_modern": skipped_pre_modern,
                "skipped_sport_era": skipped_sport_era,
                "skipped_by_filters": skipped_by_filters,
                "era_mode": resolved_era,
                "active_filters": {
                    "manufacturers": mfg_filter,
                    "sports": sport_filter,
                    "release_types": rtype_filter,
                    "min_year": eff_min_year,
                    "max_year": explicit_max_year,
                    "include_on_demand": bool(include_on_demand),
                    "era_mode": resolved_era,
                },
            }
        )

    return filtered_items


def get_release_date_sync_filter_options(
    tracking_path: Optional[Path] = None,
    directory_path: Optional[Path] = None,
    cart_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Returns available filter options (sports, manufacturers, release_types,
    SPORT_ERA_MIN_YEAR, era_modes) discovered across Tracked Sets, Set Cart,
    and TCDB_Set_Directory.csv.
    """
    all_items = collect_all_sets_for_release_date_sync(
        tracking_path=tracking_path,
        directory_path=directory_path,
        cart_path=cart_path,
        scope="all",
        include_on_demand=True,
        era_mode="all",
    )
    sports_set = set(SPORT_ERA_MIN_YEAR.keys())
    mfgs_set = {"Topps", "Bowman", "Panini", "Upper Deck", "Donruss", "Fleer", "Leaf"}
    rtypes_set = set(CANONICAL_RELEASE_TYPES)

    for it in all_items:
        sp = str(it.get("sport") or "").strip()
        mf = str(it.get("manufacturer") or "").strip()
        rt = str(it.get("release_type") or "").strip()
        if sp:
            sports_set.add(sp)
        if mf:
            mfgs_set.add(mf)
        if rt:
            rtypes_set.add(rt)

    return {
        "sports": sorted(sports_set),
        "manufacturers": sorted(mfgs_set),
        "release_types": [r for r in CANONICAL_RELEASE_TYPES if r in rtypes_set] + sorted(rtypes_set - set(CANONICAL_RELEASE_TYPES)),
        "sport_era_min_year": dict(SPORT_ERA_MIN_YEAR),
        "modern_era_cutoff_year": MODERN_ERA_CUTOFF_YEAR,
        "era_modes": list(VALID_ERA_MODES),
        "on_demand_default_excluded": True,
    }


def _unwrap_fetch_response(raw_resp: Any) -> tuple[int, str]:
    """Normalizes custom fetcher return values (str, (status, text), or Response-like) into `(status_code, html)`."""
    if raw_resp is None:
        return 0, ""
    if isinstance(raw_resp, str):
        return 200, raw_resp
    if isinstance(raw_resp, tuple) and len(raw_resp) >= 2:
        return int(raw_resp[0]), str(raw_resp[1] or "")
    status_code = int(getattr(raw_resp, "status_code", 200))
    if hasattr(raw_resp, "content") and isinstance(getattr(raw_resp, "content"), (bytes, bytearray)):
        return status_code, _se.decode_html_response(raw_resp)
    return status_code, str(getattr(raw_resp, "text", "") or "")


def fetch_viewset_release_date(
    sid: str,
    tcdb_url: str = "",
    *,
    session: Any = None,
    fetcher: Optional[Callable[[str], Any]] = None,
    timeout: int = 25,
    max_429_retries: int = 3,
    backoff_base_sec: float = 2.0,
) -> dict[str, Any]:
    """
    Fetches `https://www.tcdb.com/ViewSet.cfm/sid/{sid}` and parses the TCDB `Release Date:` field.
    Uses Tabulas `safe_get` / stealth session by default, or an injectable `fetcher` for offline tests.
    Handles 429 exponential backoff and graceful timeouts.
    """
    sid_clean = str(sid or "").strip() or _se.extract_tcdb_sid(tcdb_url)
    if not sid_clean:
        return {
            "status": "not_found",
            "release_date": "",
            "release_date_display": "",
            "is_unreleased": False,
            "release_status": "",
            "error": "Missing TCDB SID",
        }

    target_url = f"https://www.tcdb.com/ViewSet.cfm/sid/{sid_clean}"

    html = ""
    if fetcher is not None:
        attempt = 0
        while True:
            try:
                raw_resp = fetcher(target_url)
                code, text = _unwrap_fetch_response(raw_resp)
            except TimeoutError as exc:
                return {
                    "status": "error",
                    "release_date": "",
                    "release_date_display": "",
                    "is_unreleased": False,
                    "release_status": "",
                    "error": f"Timeout: {exc}",
                }
            except Exception as exc:
                return {
                    "status": "error",
                    "release_date": "",
                    "release_date_display": "",
                    "is_unreleased": False,
                    "release_status": "",
                    "error": str(exc),
                }

            if code == 429 and attempt < max_429_retries:
                attempt += 1
                if backoff_base_sec > 0:
                    time.sleep(backoff_base_sec * (2 ** (attempt - 1)))
                continue
            if code == 404:
                return {
                    "status": "not_found",
                    "release_date": "",
                    "release_date_display": "",
                    "is_unreleased": False,
                    "release_status": "",
                    "error": "",
                }
            if code != 200:
                return {
                    "status": "error",
                    "release_date": "",
                    "release_date_display": "",
                    "is_unreleased": False,
                    "release_status": "",
                    "error": f"HTTP {code}",
                }
            html = text
            break
    else:
        status_out: dict[str, Any] = {}
        try:
            req_sess = session or _se.connect_session(target_domain=_se.BASE_URL, require_image_probe=False)
            resp = _se.safe_get(
                req_sess,
                target_url,
                silent_404=True,
                max_403_retries=1,
                timeout=timeout,
                status_out=status_out,
            )
        except Exception as exc:
            return {
                "status": "error",
                "release_date": "",
                "release_date_display": "",
                "is_unreleased": False,
                "release_status": "",
                "error": str(exc),
            }

        code = int(status_out.get("status_code") or (getattr(resp, "status_code", 0) if resp is not None else 0))
        if code == 404:
            return {
                "status": "not_found",
                "release_date": "",
                "release_date_display": "",
                "is_unreleased": False,
                "release_status": "",
                "error": "",
            }
        if resp is None:
            return {
                "status": "error",
                "release_date": "",
                "release_date_display": "",
                "is_unreleased": False,
                "release_status": "",
                "error": str(status_out.get("error") or f"HTTP {code or 'failed'}"),
            }
        html = _se.decode_html_response(resp)

    if not html:
        return {
            "status": "not_found",
            "release_date": "",
            "release_date_display": "",
            "is_unreleased": False,
            "release_status": "",
            "error": "",
        }

    rel_iso, is_unrel = _se.extract_release_date_from_viewset_html(html)
    rel_iso = _se.normalize_release_date(rel_iso)
    rel_disp = _se.format_release_date_display(rel_iso)
    rel_status = "Pre-Release" if _se.is_pre_release_set(rel_iso, is_unreleased_flag=is_unrel) else ""

    if not rel_iso:
        return {
            "status": "not_found",
            "release_date": "",
            "release_date_display": "",
            "is_unreleased": bool(is_unrel),
            "release_status": rel_status,
            "error": "",
        }

    return {
        "status": "found",
        "release_date": rel_iso,
        "release_date_display": rel_disp,
        "is_unreleased": bool(is_unrel),
        "release_status": rel_status,
        "error": "",
    }


def persist_synced_release_dates(
    updates_by_sid: dict[str, dict[str, Any]],
    *,
    store_data: Optional[dict[str, Any]] = None,
    store_path: Optional[Path] = None,
    tracking_path: Optional[Path] = None,
    directory_path: Optional[Path] = None,
) -> dict[str, int]:
    """
    Atomically persists release date updates into:
      1. Shared metadata store (`set_release_dates.json`)
      2. Checklist Builder (`tracked_sets.json`)
      3. Set Browser (`TCDB_Set_Directory.csv`)

    Every file write uses `atomic_write_text` (temp file + `os.replace()`).
    """
    counts = {"store_entries": 0, "tracked_updated": 0, "directory_updated": 0}
    if not updates_by_sid and store_data is None:
        return counts

    # 1. Shared metadata store
    store = store_data if isinstance(store_data, dict) else load_release_dates_store(store_path=store_path)
    by_sid = store.setdefault("by_sid", {})
    by_key = store.setdefault("by_key", {})
    for sid_k, info in updates_by_sid.items():
        if not sid_k:
            continue
        by_sid[sid_k] = dict(info)
        ck = str(info.get("canonical_key") or "").strip()
        if ck:
            by_key[ck] = sid_k
        counts["store_entries"] += 1
    save_release_dates_store(store, store_path=store_path)

    # 2. Checklist Builder (tracked_sets.json)
    trk_p = _get_tracking_path(tracking_path)
    if trk_p.exists() and updates_by_sid:
        try:
            raw_trk = json.loads(trk_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_trk, dict):
                changed_trk = False
                for u, meta in raw_trk.items():
                    if not isinstance(meta, dict):
                        continue
                    sid_u = _se.extract_tcdb_sid(u)
                    upd = updates_by_sid.get(sid_u) if sid_u else None
                    if not upd:
                        continue
                    rel_iso = _se.normalize_release_date(str(upd.get("release_date") or ""))
                    rel_disp = _se.format_release_date_display(rel_iso)
                    rel_status = str(upd.get("release_status") or "").strip()
                    if rel_iso:
                        if meta.get("release_date") != rel_iso or meta.get("release_date_display") != rel_disp or meta.get("release_status") != rel_status:
                            meta["release_date"] = rel_iso
                            meta["release_date_display"] = rel_disp
                            meta["release_status"] = rel_status
                            changed_trk = True
                            counts["tracked_updated"] += 1
                    elif rel_status and meta.get("release_status") != rel_status:
                        meta["release_status"] = rel_status
                        changed_trk = True
                        counts["tracked_updated"] += 1
                if changed_trk:
                    _cfg.atomic_write_text(trk_p, json.dumps(raw_trk, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 3. Set Browser (TCDB_Set_Directory.csv)
    dir_p = _get_directory_path(directory_path)
    if dir_p.exists() and updates_by_sid:
        try:
            df_dir = pd.read_csv(dir_p, dtype=str, keep_default_na=False)
            for col in ("Release_Date", "Release_Status"):
                if col not in df_dir.columns:
                    df_dir[col] = ""
            changed_dir = False
            for idx, row in df_dir.iterrows():
                sid_r = str(row.get("SID") or "").strip() or _se.extract_tcdb_sid(str(row.get("TCDB_URL") or ""))
                upd = updates_by_sid.get(sid_r) if sid_r else None
                if not upd:
                    continue
                rel_iso = _se.normalize_release_date(str(upd.get("release_date") or ""))
                rel_status = str(upd.get("release_status") or "").strip()
                if rel_iso:
                    if str(row.get("Release_Date") or "") != rel_iso or str(row.get("Release_Status") or "") != rel_status:
                        df_dir.at[idx, "Release_Date"] = rel_iso
                        df_dir.at[idx, "Release_Status"] = rel_status
                        changed_dir = True
                        counts["directory_updated"] += 1
                elif rel_status and str(row.get("Release_Status") or "") != rel_status:
                    df_dir.at[idx, "Release_Status"] = rel_status
                    changed_dir = True
                    counts["directory_updated"] += 1
            if changed_dir:
                if hasattr(_se, "_save_master_directory_df"):
                    _se._save_master_directory_df(df_dir, dir_file=dir_p)
                else:
                    _cfg.atomic_write_text(_cfg.resolve_sandbox_write_path(dir_p), df_dir.to_csv(index=False), encoding="utf-8-sig")
                # Invalidate scraper_engine's mtime cache so subsequent lookups see fresh dates
                if hasattr(_se, "_DIR_RELEASE_DATE_CACHE"):
                    _se._DIR_RELEASE_DATE_CACHE["mtime"] = -1.0
        except Exception:
            pass

    return counts


def sync_set_release_dates(
    *,
    force_refresh: bool = False,
    scope: str = "all",
    min_year: Optional[int] = None,
    max_year: Optional[int] = None,
    manufacturers: Optional[list[str]] = None,
    sports: Optional[list[str]] = None,
    release_types: Optional[list[str]] = None,
    include_on_demand: bool = False,
    era_mode: str = "modern",
    should_stop: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
    fetcher: Optional[Callable[[str], Any]] = None,
    session: Any = None,
    request_delay_sec: Optional[float] = None,
    backoff_base_sec: float = 2.0,
    checkpoint_every: int = 10,
    store_path: Optional[Path] = None,
    tracking_path: Optional[Path] = None,
    directory_path: Optional[Path] = None,
    cart_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Fetches, normalizes, and atomically persists TCDB release dates across both
    the Checklist Builder and the Set Browser.

    Modes:
      - `force_refresh=False` (Fill Missing Only, default): skips sets that already have a valid release date.
      - `force_refresh=True` (Force Refresh All): re-fetches all sets to pick up newly announced/corrected dates.

    Scopes:
      - `"tracked"`: Tracked Sets + Set Cart only.
      - `"modern_directory"`: Tracked Sets + Set Cart + Directory sets with `year >= min_year`.
      - `"all"`: Full deduplicated union across Tracked Sets, Set Cart, and all Directory sets.
    """
    scope_clean = normalize_sync_scope(scope, default="all")
    era_clean = normalize_era_mode(era_mode, default="modern")
    min_year_clean = normalize_min_year(min_year, default=MODERN_ERA_CUTOFF_YEAR) if min_year is not None else (
        MODERN_ERA_CUTOFF_YEAR if era_clean == "modern" else None
    )
    max_year_clean = normalize_min_year(max_year, default=2100) if max_year is not None else None
    logs: list[str] = []

    def _log(msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        logs.append(line)
        if len(logs) > _MAX_LOG_LINES:
            del logs[: len(logs) - _MAX_LOG_LINES]

    filter_stats: dict[str, Any] = {}
    sets = collect_all_sets_for_release_date_sync(
        tracking_path=tracking_path,
        directory_path=directory_path,
        cart_path=cart_path,
        store_path=store_path,
        scope=scope_clean,
        min_year=min_year,
        max_year=max_year_clean,
        manufacturers=manufacturers,
        sports=sports,
        release_types=release_types,
        include_on_demand=bool(include_on_demand),
        era_mode=era_clean,
        stats_out=filter_stats,
    )
    store = load_release_dates_store(store_path=store_path)

    state: dict[str, Any] = {
        "status": "running",
        "force_refresh": bool(force_refresh),
        "scope": scope_clean,
        "min_year": min_year_clean,
        "max_year": max_year_clean,
        "era_mode": filter_stats.get("era_mode", era_clean),
        "include_on_demand": bool(include_on_demand),
        "skipped_on_demand": int(filter_stats.get("skipped_on_demand", 0)),
        "skipped_pre_modern": int(filter_stats.get("skipped_pre_modern", 0)),
        "skipped_sport_era": int(filter_stats.get("skipped_sport_era", 0)),
        "skipped_by_filters": int(filter_stats.get("skipped_by_filters", 0)),
        "active_filters": dict(filter_stats.get("active_filters") or {}),
        "total": len(sets),
        "processed": 0,
        "updated": 0,
        "skipped": 0,
        "not_found": 0,
        "errors": 0,
        "current_set": "",
        "started_at": _now_iso(),
        "finished_at": "",
        "logs": list(logs),
    }

    def _emit() -> None:
        state["logs"] = list(logs)
        if on_progress is not None:
            try:
                on_progress(dict(state))
            except Exception:
                pass

    mode_lbl = "Force Refresh All" if force_refresh else "Fill Missing Only"
    scope_lbl = (
        "Tracked & Cart Only"
        if scope_clean == "tracked"
        else (f"Modern Directory (Year >= {min_year_clean})" if scope_clean == "modern_directory" else "All Directory Sets")
    )
    _log(f"Starting Release Date Sync ({mode_lbl} • {scope_lbl}) across {len(sets)} unique set(s).")
    _emit()

    # Polite pacing: default 0.0 when a mock fetcher is supplied, 0.25s for live sessions
    delay = 0.0 if (fetcher is not None and request_delay_sec is None) else (0.25 if request_delay_sec is None else float(request_delay_sec))

    req_session = session
    pending_updates: dict[str, dict[str, Any]] = {}
    since_flush = 0

    for item in sets:
        if should_stop is not None and should_stop():
            state["status"] = "stopped"
            _log(f"Stopped by user after {state['processed']}/{state['total']} set(s).")
            break

        sid = str(item.get("sid") or "").strip()
        set_name = str(item.get("set_name") or "").strip()
        existing_rel = _se.normalize_release_date(str(item.get("existing_release_date") or ""))
        existing_status = str(item.get("existing_release_status") or "").strip()
        state["current_set"] = set_name

        # Fill Missing Only: skip sets that already have a valid release date
        if not force_refresh and existing_rel:
            state["skipped"] += 1
            state["processed"] += 1
            # Ensure cross-store sync even for already-dated sets
            if sid:
                pending_updates[sid] = {
                    "sid": sid,
                    "set_name": set_name,
                    "canonical_key": item.get("canonical_key", ""),
                    "tcdb_url": item.get("tcdb_url", ""),
                    "release_date": existing_rel,
                    "release_date_display": _se.format_release_date_display(existing_rel),
                    "release_status": existing_status or ("Pre-Release" if _se.is_pre_release_set(existing_rel) else ""),
                    "is_unreleased": existing_status.lower() == "pre-release",
                    "status": "existing",
                    "synced_at": _now_iso(),
                }
            _emit()
            continue

        if not sid:
            state["not_found"] += 1
            state["processed"] += 1
            _log(f"Missing SID for '{set_name}' — skipped.")
            _emit()
            continue

        # Lazily create stealth session only when making live requests
        if fetcher is None and req_session is None:
            try:
                req_session = _se.connect_session(target_domain=_se.BASE_URL, require_image_probe=False)
            except Exception as exc:
                state["errors"] += 1
                state["processed"] += 1
                _log(f"Session error for '{set_name}' (SID {sid}): {exc}")
                _emit()
                continue

        res = fetch_viewset_release_date(
            sid,
            tcdb_url=str(item.get("tcdb_url") or ""),
            session=req_session,
            fetcher=fetcher,
            backoff_base_sec=backoff_base_sec,
        )

        status_res = res.get("status", "error")
        rel_iso = str(res.get("release_date") or "")
        rel_disp = str(res.get("release_date_display") or "")
        rel_status = str(res.get("release_status") or "")
        is_unrel = bool(res.get("is_unreleased"))

        if status_res == "found" and rel_iso:
            state["updated"] += 1
            pending_updates[sid] = {
                "sid": sid,
                "set_name": set_name,
                "canonical_key": item.get("canonical_key", ""),
                "tcdb_url": item.get("tcdb_url", f"https://www.tcdb.com/ViewSet.cfm/sid/{sid}"),
                "release_date": rel_iso,
                "release_date_display": rel_disp,
                "release_status": rel_status,
                "is_unreleased": is_unrel,
                "status": "found",
                "synced_at": _now_iso(),
            }
            since_flush += 1
            _log(f"Updated {set_name} (SID {sid}) -> {rel_iso} ({rel_disp})")
        elif status_res == "not_found":
            state["not_found"] += 1
            pending_updates[sid] = {
                "sid": sid,
                "set_name": set_name,
                "canonical_key": item.get("canonical_key", ""),
                "tcdb_url": item.get("tcdb_url", f"https://www.tcdb.com/ViewSet.cfm/sid/{sid}"),
                "release_date": existing_rel if not force_refresh else "",
                "release_date_display": _se.format_release_date_display(existing_rel) if not force_refresh else "",
                "release_status": rel_status,
                "is_unreleased": is_unrel,
                "status": "not_found",
                "synced_at": _now_iso(),
            }
            since_flush += 1
            _log(f"No release date on TCDB for {set_name} (SID {sid})" + (" [Pre-Release/TBA]" if is_unrel else ""))
        else:
            state["errors"] += 1
            _log(f"Error fetching {set_name} (SID {sid}): {res.get('error') or 'unknown error'}")

        state["processed"] += 1
        _emit()

        if checkpoint_every > 0 and since_flush >= checkpoint_every and pending_updates:
            persist_synced_release_dates(
                pending_updates,
                store_data=store,
                store_path=store_path,
                tracking_path=tracking_path,
                directory_path=directory_path,
            )
            pending_updates.clear()
            since_flush = 0

        if delay > 0 and state["processed"] < state["total"]:
            if should_stop is not None and should_stop():
                state["status"] = "stopped"
                _log(f"Stopped by user after {state['processed']}/{state['total']} set(s).")
                break
            time.sleep(delay)

    # Final atomic flush of all remaining updates
    if pending_updates:
        persist_synced_release_dates(
            pending_updates,
            store_data=store,
            store_path=store_path,
            tracking_path=tracking_path,
            directory_path=directory_path,
        )
        pending_updates.clear()

    if state["status"] == "running":
        state["status"] = "completed"
        _log(
            f"Completed: {state['updated']} updated, {state['skipped']} skipped, "
            f"{state['not_found']} missing, {state['errors']} errors."
        )

    state["current_set"] = ""
    state["finished_at"] = _now_iso()
    _emit()
    return state


class ReleaseDateSyncManager:
    """Thread-safe background job controller for Dev Tools → Maintenance release-date sync."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state: dict[str, Any] = {
            "status": "idle",
            "force_refresh": False,
            "scope": "tracked",
            "min_year": DEFAULT_MIN_YEAR,
            "max_year": None,
            "era_mode": "modern",
            "include_on_demand": False,
            "skipped_on_demand": 0,
            "skipped_pre_modern": 0,
            "skipped_sport_era": 0,
            "skipped_by_filters": 0,
            "active_filters": {},
            "total": 0,
            "processed": 0,
            "updated": 0,
            "skipped": 0,
            "not_found": 0,
            "errors": 0,
            "current_set": "",
            "started_at": "",
            "finished_at": "",
            "logs": [],
        }

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            snap["logs"] = list(self._state.get("logs") or [])
            snap["running"] = self.is_running()
            return snap

    def start(
        self,
        *,
        force_refresh: bool = False,
        scope: str = "tracked",
        min_year: Optional[int] = None,
        max_year: Optional[int] = None,
        manufacturers: Optional[list[str]] = None,
        sports: Optional[list[str]] = None,
        release_types: Optional[list[str]] = None,
        include_on_demand: bool = False,
        era_mode: str = "modern",
        fetcher: Optional[Callable[[str], Any]] = None,
        on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        scope_clean = normalize_sync_scope(scope, default="tracked")
        era_clean = normalize_era_mode(era_mode, default="modern")
        min_year_clean = normalize_min_year(min_year, default=MODERN_ERA_CUTOFF_YEAR) if min_year is not None else (
            MODERN_ERA_CUTOFF_YEAR if era_clean == "modern" else None
        )
        max_year_clean = normalize_min_year(max_year, default=2100) if max_year is not None else None
        mfg_filter = _normalize_filter_list(manufacturers)
        sport_filter = _normalize_filter_list(sports)
        rtype_filter = _normalize_filter_list(release_types)
        with self._lock:
            if self.is_running():
                snap = self.get_status()
                snap["already_running"] = True
                return snap

            self._stop_event.clear()
            self._state = {
                "status": "running",
                "force_refresh": bool(force_refresh),
                "scope": scope_clean,
                "min_year": min_year_clean,
                "max_year": max_year_clean,
                "era_mode": era_clean,
                "include_on_demand": bool(include_on_demand),
                "skipped_on_demand": 0,
                "skipped_pre_modern": 0,
                "skipped_sport_era": 0,
                "skipped_by_filters": 0,
                "active_filters": {
                    "manufacturers": mfg_filter,
                    "sports": sport_filter,
                    "release_types": rtype_filter,
                    "min_year": min_year_clean,
                    "max_year": max_year_clean,
                    "include_on_demand": bool(include_on_demand),
                    "era_mode": era_clean,
                },
                "total": 0,
                "processed": 0,
                "updated": 0,
                "skipped": 0,
                "not_found": 0,
                "errors": 0,
                "current_set": "",
                "started_at": _now_iso(),
                "finished_at": "",
                "logs": [f"[{datetime.now().strftime('%H:%M:%S')}] Queued Release Date Sync ({scope_clean}, {era_clean})..."],
            }

            def _on_progress(st: dict[str, Any]) -> None:
                with self._lock:
                    self._state.update(st)
                    snap = dict(self._state)
                    snap["logs"] = list(self._state.get("logs") or [])
                    snap["running"] = True
                if on_progress is not None:
                    try:
                        on_progress(snap)
                    except Exception:
                        pass

            def _worker() -> None:
                try:
                    final = sync_set_release_dates(
                        force_refresh=bool(force_refresh),
                        scope=scope_clean,
                        min_year=min_year,
                        max_year=max_year_clean,
                        manufacturers=mfg_filter or None,
                        sports=sport_filter or None,
                        release_types=rtype_filter or None,
                        include_on_demand=bool(include_on_demand),
                        era_mode=era_clean,
                        should_stop=self._stop_event.is_set,
                        on_progress=_on_progress,
                        fetcher=fetcher,
                    )
                    with self._lock:
                        self._state.update(final)
                except Exception as exc:
                    with self._lock:
                        self._state["status"] = "error"
                        self._state["finished_at"] = _now_iso()
                        self._state["current_set"] = ""
                        logs_cur = list(self._state.get("logs") or [])
                        logs_cur.append(f"[{datetime.now().strftime('%H:%M:%S')}] Fatal error: {exc}")
                        self._state["logs"] = logs_cur[-_MAX_LOG_LINES:]
                finally:
                    if on_complete is not None:
                        try:
                            on_complete(self.get_status())
                        except Exception:
                            pass

            self._thread = threading.Thread(
                target=_worker,
                name="tabulas-release-date-sync",
                daemon=True,
            )
            self._thread.start()
            return self.get_status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            if self.is_running():
                logs_cur = list(self._state.get("logs") or [])
                logs_cur.append(f"[{datetime.now().strftime('%H:%M:%S')}] Stop requested — finishing current set...")
                self._state["logs"] = logs_cur[-_MAX_LOG_LINES:]
            return self.get_status()


_SYNC_MANAGER = ReleaseDateSyncManager()


def start_release_date_sync_job(
    force_refresh: bool = False,
    scope: str = "tracked",
    min_year: Optional[int] = None,
    max_year: Optional[int] = None,
    manufacturers: Optional[list[str]] = None,
    sports: Optional[list[str]] = None,
    release_types: Optional[list[str]] = None,
    include_on_demand: bool = False,
    era_mode: str = "modern",
    fetcher: Optional[Callable[[str], Any]] = None,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
    on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    return _SYNC_MANAGER.start(
        force_refresh=force_refresh,
        scope=scope,
        min_year=min_year,
        max_year=max_year,
        manufacturers=manufacturers,
        sports=sports,
        release_types=release_types,
        include_on_demand=include_on_demand,
        era_mode=era_mode,
        fetcher=fetcher,
        on_progress=on_progress,
        on_complete=on_complete,
    )


def get_release_date_sync_status() -> dict[str, Any]:
    return _SYNC_MANAGER.get_status()


def stop_release_date_sync_job() -> dict[str, Any]:
    return _SYNC_MANAGER.stop()
