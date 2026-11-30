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

__version__ = _cfg.APP_RELEASE_VERSION

_MAX_LOG_LINES = 80
_STORE_LOCK = threading.RLock()
VALID_SYNC_SCOPES = ("tracked", "modern_directory", "all")
DEFAULT_MIN_YEAR = 2024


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
    min_year: int = DEFAULT_MIN_YEAR,
) -> list[dict[str, Any]]:
    """
    Collects the deduplicated union of sets for release-date sync according to `scope`:
      - `"tracked"`: Checklist Builder (`tracked_sets.json`) + Set Cart (`tcdb_set_cart.json`) only.
      - `"modern_directory"`: Tracked Sets + Set Cart + `TCDB_Set_Directory.csv` sets with `year >= min_year`.
      - `"all"`: Full deduplicated union across Tracked Sets, Set Cart, and all `TCDB_Set_Directory.csv` sets.

    Deduplicates primarily by TCDB `sid` (falling back to canonical set key when no SID exists)
    so each set is fetched at most once. Always prioritizes Tracked Sets and Set Cart first,
    then sorts newest year first (descending year, then alphabetical).
    """
    scope_clean = normalize_sync_scope(scope, default="all")
    min_year_clean = normalize_min_year(min_year)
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
                    if scope_clean == "modern_directory":
                        yr_num = _extract_set_year(year_raw=year_r, set_name=name_r, folder_name=folder_r)
                        sid_check = sid_r or _se.extract_tcdb_sid(url_r)
                        already_present = (f"sid:{sid_check}" in by_dedup) if sid_check else False
                        if yr_num < min_year_clean and not already_present:
                            continue
                    _register(
                        source="set_browser",
                        sid=sid_r,
                        tcdb_url=url_r,
                        set_name=name_r,
                        folder_name=folder_r,
                        year_raw=year_r,
                        release_date=str(row.get("Release_Date") or "").strip(),
                        release_status=str(row.get("Release_Status") or "").strip(),
                    )
            except Exception:
                pass

    items = list(by_dedup.values())

    def _sort_key(x: dict[str, Any]) -> tuple[int, int, str, str]:
        sources = x.get("sources") or []
        if "checklist_builder" in sources:
            prio = 0
        elif "set_cart" in sources:
            prio = 1
        else:
            prio = 2
        return (prio, -int(x.get("year") or 0), str(x.get("set_name") or "").lower(), str(x.get("sid") or ""))

    items.sort(key=_sort_key)
    return items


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
                _cfg.atomic_write_text(dir_p, df_dir.to_csv(index=False), encoding="utf-8-sig")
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
    min_year: int = DEFAULT_MIN_YEAR,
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
    min_year_clean = normalize_min_year(min_year)
    logs: list[str] = []

    def _log(msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        logs.append(line)
        if len(logs) > _MAX_LOG_LINES:
            del logs[: len(logs) - _MAX_LOG_LINES]

    sets = collect_all_sets_for_release_date_sync(
        tracking_path=tracking_path,
        directory_path=directory_path,
        cart_path=cart_path,
        store_path=store_path,
        scope=scope_clean,
        min_year=min_year_clean,
    )
    store = load_release_dates_store(store_path=store_path)

    state: dict[str, Any] = {
        "status": "running",
        "force_refresh": bool(force_refresh),
        "scope": scope_clean,
        "min_year": min_year_clean,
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
        min_year: int = DEFAULT_MIN_YEAR,
        fetcher: Optional[Callable[[str], Any]] = None,
        on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        scope_clean = normalize_sync_scope(scope, default="tracked")
        min_year_clean = normalize_min_year(min_year)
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
                "total": 0,
                "processed": 0,
                "updated": 0,
                "skipped": 0,
                "not_found": 0,
                "errors": 0,
                "current_set": "",
                "started_at": _now_iso(),
                "finished_at": "",
                "logs": [f"[{datetime.now().strftime('%H:%M:%S')}] Queued Release Date Sync ({scope_clean})..."],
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
                        min_year=min_year_clean,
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
    min_year: int = DEFAULT_MIN_YEAR,
    fetcher: Optional[Callable[[str], Any]] = None,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
    on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    return _SYNC_MANAGER.start(
        force_refresh=force_refresh,
        scope=scope,
        min_year=min_year,
        fetcher=fetcher,
        on_progress=on_progress,
        on_complete=on_complete,
    )


def get_release_date_sync_status() -> dict[str, Any]:
    return _SYNC_MANAGER.get_status()


def stop_release_date_sync_job() -> dict[str, Any]:
    return _SYNC_MANAGER.stop()
