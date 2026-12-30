from __future__ import annotations
# ==============================================================================
# Core/config.py - CENTRALIZED PATHS, CONSTANTS, PSA/BGS MATRICES & VERSION REGISTRY
# ==============================================================================
import contextlib
import errno
import gc
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlparse

__version__ = "0.24.0-beta.45"
__last_updated__ = "2026-11-21 15:05:00"
APP_RELEASE_VERSION = "0.24.0-beta.45"
APP_RELEASE_STAGE = "Pre-Release Beta"

_DEFAULT_HUB_DIR = r"C:\Tabulas Card Hub" if os.path.exists(r"C:\Tabulas Card Hub") else r"D:\OneDrive\Pictures\Cards"
BASE_DIR = Path(os.environ.get("CARDS_BASE_DIR", _DEFAULT_HUB_DIR))
IS_REORGANIZED_V24 = (BASE_DIR / "App").exists() or (BASE_DIR / "Data").exists() or (BASE_DIR / "Cache").exists()
_THIS_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENV_APP_DIR = str(os.environ.get("TABULAS_APP_DIR") or "").strip()
APP_DIR = (
    Path(_ENV_APP_DIR)
    if _ENV_APP_DIR
    else (
        _THIS_REPO_ROOT
        if (_THIS_REPO_ROOT / "Core").is_dir()
        else ((BASE_DIR / "App") if (BASE_DIR / "App").exists() else BASE_DIR)
    )
)
PROD_APP_DIR = (BASE_DIR / "App") if (BASE_DIR / "App").exists() else APP_DIR
DEV_SANDBOX_APP_DIR = BASE_DIR / "App_Sandbox"
CORE_DIR = APP_DIR / "Core"
TOOLS_DIR = (APP_DIR / "Tools") if (APP_DIR / "Tools").exists() else BASE_DIR
RUNTIME_DIR = (APP_DIR / "Runtime") if IS_REORGANIZED_V24 else BASE_DIR
BACKUP_SUBDIR = CORE_DIR / ".verified_backups"
FONTS_DIR = CORE_DIR / "fonts"
DOWNLOADED_FILES_DIR = CORE_DIR / "downloaded_files"
UPDATES_DIR = BASE_DIR / "Updates"
HUB_DIR = str(BASE_DIR)
PROXY_DIR = os.path.join(HUB_DIR, "Proxy")

# Canonical registry of all 9 application modules and their expected pre-release versions
EXPECTED_MODULE_REGISTRY = [
    {
        "module_key": "Core.config",
        "rel_path": "Core/config.py",
        "role": "Core Configuration, Paths & Version Registry",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.database",
        "rel_path": "Core/database.py",
        "role": "1-Card-Per-Row Inventory, 7-Digit SKU & Checklist Engine",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.label_engine",
        "rel_path": "Core/label_engine.py",
        "role": "QR / SKU Label & R037L Alignment PDF Generator",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.scraper_engine",
        "rel_path": "Core/scraper_engine.py",
        "role": "TCDB Async/Stealth Template Scraper, CID Checklist & Library Tracker",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.rate_learner",
        "rel_path": "Core/rate_learner.py",
        "role": "Cross-Script Online Adaptive Rate, Window & Tier Learner",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.compute_backend",
        "rel_path": "Core/compute_backend.py",
        "role": "GPU/CPU Compute Layer (DirectML/CUDA RapidOCR, OpenCL Filters & VRAM Guardrails)",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.neural_vision",
        "rel_path": "Core/neural_vision.py",
        "role": "ONNX Deep Visual Embeddings & Local Offline Defect AI Foundation",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.vision_grader",
        "rel_path": "Core/vision_grader.py",
        "role": "4-Angle Back OCR, Flatbed Splitter, Template Matcher & PSA/BGS Grader",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.market_engine",
        "rel_path": "Core/market_engine.py",
        "role": "Grading Availability, SportsCardsPro Comps, Recommendation Engine & Set Completion",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "Core.sales_engine",
        "rel_path": "Core/sales_engine.py",
        "role": "Card-Level Rollup, Lot Recommender, COGS & Bio Listing Writer",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "cli",
        "rel_path": "cli.py",
        "role": "7-Lane Background Worker, Queue Engine, System Maintenance & Scheduler",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "launch_tabulas_hub",
        "rel_path": "launch_tabulas_hub.py",
        "role": "Standalone Desktop Window Launcher & Local REST API Server",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "App.jsx",
        "rel_path": "App.jsx",
        "role": "Chrome-Pulse React UI, Monitor Workspace & Live Hub Frontend",
        "expected_version": APP_RELEASE_VERSION,
    },
    {
        "module_key": "updater",
        "rel_path": "updater.py",
        "role": "Atomic Update Package Applicator, 5-Recent Archiver & Rollback Engine",
        "expected_version": APP_RELEASE_VERSION,
    },
]

INPUT_PATH = BASE_DIR / "Incoming_Scans"
FALLBACK_SCAN_PATH = BASE_DIR / "Raw_Scans"

ARCHIVE_DIR = BASE_DIR / "Archive"
ARCHIVE_SCAN_PATH = ARCHIVE_DIR / "Raw_Scans"
PROCESSED_ARCHIVE_DIR = ARCHIVE_DIR / "Committed_Batches"

INVENTORY_DIR = BASE_DIR / "Inventory"
INVENTORY_FILE = INVENTORY_DIR / "Inventory.csv"
ACTIVE_BATCH_FILE = INVENTORY_DIR / "Active_Staging_Batch.csv"
BATCHES_DIR = INVENTORY_DIR / "Batches"
LABELS_OUTPUT_DIR = INVENTORY_DIR / "Labels"

# Market / Valuation / Alert / Sales Cache Files
GRADING_TIERS_CACHE_FILE = INVENTORY_DIR / "grading_tiers_cache.json"
MARKET_COMPS_CACHE_FILE = INVENTORY_DIR / "market_comps_cache.csv"
COLLECTION_HISTORY_FILE = INVENTORY_DIR / "collection_value_history.csv"
MARKET_ALERTS_FILE = INVENTORY_DIR / "market_alerts.json"
MARKET_SETTINGS_FILE = INVENTORY_DIR / "market_alert_settings.json"
CARD_LEVEL_TARGETS_FILE = INVENTORY_DIR / "card_level_targets.json"
LISTING_DRAFTS_FILE = INVENTORY_DIR / "listing_drafts.csv"
RECOMMENDED_LOTS_FILE = INVENTORY_DIR / "recommended_lots.json"
EXPENSES_CSV_FILE = INVENTORY_DIR / "Expenses.csv"
EXPENSES_PRICING_CONFIG_FILE = INVENTORY_DIR / "expenses_and_pricing_config.json"
PLAYER_BIOS_CACHE_FILE = INVENTORY_DIR / "player_bios_cache.json"
NOTIFICATIONS_HISTORY_CSV = INVENTORY_DIR / "Notifications_History.csv"
SOLD_CARDS_CSV = INVENTORY_DIR / "Sold_Cards.csv"

NOTIFICATIONS_CSV_COLUMNS = [
    "Notification_ID",
    "Timestamp",
    "Category",
    "Title",
    "Message",
    "Severity",
    "Cleared",
    "Unread_Badge",
]

SOLD_CARDS_CSV_COLUMNS = [
    "Sale_ID",
    "Sale_Date",
    "SKU",
    "Set",
    "Subset",
    "Card_Number",
    "Player",
    "Platform",
    "Sale_Price",
    "Shipping_Collected",
    "Marketplace_Fees",
    "Shipping_Cost",
    "Seller_Paid_Shipping",
    "Cost_Basis",
    "Net_Profit",
    "Notes",
]

EXPENSES_CSV_COLUMNS = [
    "ID",
    "Date",
    "Category",
    "Vendor",
    "Description",
    "Set Scope",
    "Cost",
]

CHECKLIST_DIR = BASE_DIR / "Checklists"
CHECKLIST_PATH = CHECKLIST_DIR / "Master_Checklist.csv"
CHECKLIST_BACKUP_PATH = CHECKLIST_DIR / "Master_Checklist_Backup.csv"
SET_CHECKLISTS_DIR = CHECKLIST_DIR / "Set_Checklists"

CHECKLIST_COLUMNS = [
    "Set",
    "Subset",
    "Card Number",
    "Player",
    "Team",
    "Print Run",
    "Attributes",
    "TCDB_CID",
    "Front_Downloaded",
    "Back_Downloaded",
    "TCDB_Image_Status",
]

# ==============================================================================
# 3-DRIVE ARCHITECTURE PATHS (C: Hub/Cache/Data/Logs, D: Pure Media & Archive, F: Legacy Fallback)
# ==============================================================================
_DEFAULT_ARCHIVE = r"D:\Tabulas Archive" if (os.path.exists(r"D:\Tabulas Archive") or os.path.exists("D:\\")) else str(BASE_DIR / "Archive")
LEGACY_ARCHIVE_DIR_DEFAULT = Path(r"F:\Tabulas Archive")


def _resolve_archive_dir_from_env() -> Path:
    env_arc = str(os.environ.get("TABULAS_ARCHIVE_DIR") or "").strip()
    if env_arc:
        try:
            is_legacy_f = os.path.normcase(os.path.normpath(env_arc)) == os.path.normcase(r"F:\Tabulas Archive")
        except Exception:
            is_legacy_f = env_arc.rstrip("\\/").lower() == r"f:\tabulas archive"
        force_legacy = str(os.environ.get("TABULAS_FORCE_LEGACY_ARCHIVE") or "").strip().lower() in ("1", "true", "yes", "on")
        if is_legacy_f and not force_legacy and os.path.exists(r"D:\Tabulas Archive"):
            return Path(r"D:\Tabulas Archive")
        return Path(env_arc)
    return Path(_DEFAULT_ARCHIVE)


ARCHIVE_DIR = _resolve_archive_dir_from_env()
ARCHIVE_SCAN_PATH = ARCHIVE_DIR / "Raw_Scans"
PROCESSED_ARCHIVE_DIR = ARCHIVE_DIR / "Committed_Batches"
ARCHIVE_LOGS_DIR = ARCHIVE_DIR / "Logs"
ARCHIVE_UPDATES_DIR = ARCHIVE_DIR / "Updates"
ARCHIVE_UPDATES_PACKAGES_DIR = ARCHIVE_UPDATES_DIR / "Packages"
ARCHIVE_UPDATES_SNAPSHOTS_DIR = ARCHIVE_UPDATES_DIR / "Snapshots"
ARCHIVE_CHECKLISTS_DIR = ARCHIVE_DIR / "Checklists_Snapshots"

_DEFAULT_SET_LIBRARY = r"D:\Tabulas Set Library" if (os.path.exists("D:\\") or not sys.platform.startswith("win")) else str(BASE_DIR / "Set_Templates")
_RAW_SET_LIB_ENV = Path(os.environ.get("TABULAS_SET_LIBRARY_DIR", _DEFAULT_SET_LIBRARY))
# Defensive guard: never allow a child worker to double-nest Reference_Library inside Reference_Library
SET_LIBRARY_ROOT = _RAW_SET_LIB_ENV.parent if _RAW_SET_LIB_ENV.name.lower() == "reference_library" else _RAW_SET_LIB_ENV
LEGACY_SET_TEMPLATES_DIR = BASE_DIR / "Set_Templates"

_INITIAL_BASE_DIR = BASE_DIR
_INITIAL_ARCHIVE_DIR = ARCHIVE_DIR
_INITIAL_SET_LIBRARY_ROOT = SET_LIBRARY_ROOT


_TEMP_ROOTS_CACHE: dict[tuple, tuple[str, ...]] = {}


def _get_temp_root_prefixes() -> tuple[str, ...]:
    """Resolved, normcased temp roots (cached per `TEMP`/`TMP`/`TMPDIR` env signature)."""
    env_sig = (
        tempfile.gettempdir(),
        os.environ.get("TEMP"),
        os.environ.get("TMP"),
        os.environ.get("TMPDIR"),
    )
    hit = _TEMP_ROOTS_CACHE.get(env_sig)
    if hit is not None:
        return hit
    roots: list[str] = []
    for raw_t in env_sig:
        if not raw_t:
            continue
        for cand in (os.path.abspath(raw_t),):
            try:
                roots.append(os.path.normcase(str(Path(cand).resolve())))
            except Exception:
                pass
            roots.append(os.path.normcase(cand))
    out = tuple(dict.fromkeys(r.rstrip("\\/") for r in roots if r))
    _TEMP_ROOTS_CACHE.clear()
    _TEMP_ROOTS_CACHE[env_sig] = out
    return out


def _is_temp_override_path(p: Path) -> bool:
    """Returns True when `p` points inside a temp/pytest directory (test isolation guard)."""
    roots = _get_temp_root_prefixes()

    def _under_any(p_str: str) -> bool:
        p_nc = os.path.normcase(p_str).rstrip("\\/")
        for r in roots:
            if p_nc == r or p_nc.startswith(r + os.sep) or p_nc.startswith(r + "/"):
                return True
        return False

    try:
        abs_s = os.path.abspath(str(p))
    except Exception:
        abs_s = str(p)
    if _under_any(abs_s):
        return True
    try:
        p_res = Path(p).resolve()
    except Exception:
        p_res = Path(p)
    if _under_any(str(p_res)):
        return True
    parts_low = [part.lower() for part in p_res.parts]
    return any("pytest" in part or "tabulas_sandbox" in part for part in parts_low)


try:
    _get_temp_root_prefixes()  # pre-warm once at import so hot-path isolation checks stay <0.1ms
except Exception:
    pass


def _build_immutable_prod_roots() -> tuple[Path, ...]:
    """
    Freezes canonical live Prod roots at import time for the pytest prod-write firewall.
    Never mutated by `conftest.py` or `monkeypatch` on `BASE_DIR`/`DATA_DIR`.
    """
    raw_cands: list[Path] = [
        Path(r"C:\Tabulas Card Hub\Data"),
        Path(r"C:\Tabulas Card Hub\Cache"),
        Path(r"C:\Tabulas Card Hub\Logs"),
        Path(r"C:\Tabulas Card Hub\Inventory"),
        Path(r"C:\Tabulas Card Hub\Checklists"),
        Path(r"C:\Tabulas Card Hub\Updates"),
        Path(r"D:\Tabulas Set Library"),
        Path(r"D:\Tabulas Archive"),
        Path(r"F:\Tabulas Archive"),
    ]
    for b_root in (_INITIAL_BASE_DIR,):
        if not _is_temp_override_path(b_root):
            for sub in ("Data", "Cache", "Logs", "Inventory", "Checklists", "Incoming_Scans", "Raw_Scans", "_Cards", "Updates"):
                raw_cands.append(b_root / sub)
    if not _is_temp_override_path(_INITIAL_SET_LIBRARY_ROOT):
        raw_cands.append(_INITIAL_SET_LIBRARY_ROOT)
    if not _is_temp_override_path(_INITIAL_ARCHIVE_DIR):
        raw_cands.append(_INITIAL_ARCHIVE_DIR)

    out: list[Path] = []
    seen: set[str] = set()
    for cand in raw_cands:
        try:
            abs_p = Path(os.path.abspath(str(cand)))
        except Exception:
            abs_p = Path(cand)
        for p_var in (abs_p,):
            nc = os.path.normcase(str(p_var)).rstrip("\\/")
            if nc and nc not in seen:
                seen.add(nc)
                out.append(p_var)
        try:
            res_p = abs_p.resolve()
            nc_r = os.path.normcase(str(res_p)).rstrip("\\/")
            if nc_r and nc_r not in seen:
                seen.add(nc_r)
                out.append(res_p)
        except Exception:
            pass
    return tuple(out)


_IMMUTABLE_PROD_ROOTS: tuple[Path, ...] = _build_immutable_prod_roots()


def assert_pytest_prod_write_blocked(target_path: Path | str, *, operation: str = "write") -> Path:
    """
    Hard pytest prod-write firewall: when running under pytest (`PYTEST_CURRENT_TEST` or
    `TABULAS_PYTEST_FIREWALL=1`), blocks ANY write targeting real Prod directories even if
    `APP_MODE=prod` and `TABULAS_DEV_SANDBOX=0`.
    """
    p = Path(os.path.abspath(str(target_path)))
    is_pytest = bool(
        str(os.environ.get("PYTEST_CURRENT_TEST") or "").strip()
        or str(os.environ.get("TABULAS_PYTEST_FIREWALL") or "").strip() == "1"
    )
    if not is_pytest:
        return p

    try:
        p_res = p.resolve()
    except Exception:
        p_res = p

    if _is_temp_override_path(p) or _is_temp_override_path(p_res):
        return p

    p_nc = os.path.normcase(str(p)).rstrip("\\/")
    p_res_nc = os.path.normcase(str(p_res)).rstrip("\\/")
    for prot in _IMMUTABLE_PROD_ROOTS:
        prot_nc = os.path.normcase(str(prot)).rstrip("\\/")
        if (
            p_nc == prot_nc
            or p_nc.startswith(prot_nc + os.sep)
            or p_nc.startswith(prot_nc + "/")
            or p_res_nc == prot_nc
            or p_res_nc.startswith(prot_nc + os.sep)
            or p_res_nc.startswith(prot_nc + "/")
        ):
            raise RuntimeError(f"PYTEST PROD WRITE BLOCKED: {operation} attempted on live Prod path: {p}")
    return p


def get_live_archive_dir() -> Path:
    """Returns active `TABULAS_ARCHIVE_DIR` root dynamically at call time."""
    if ARCHIVE_DIR != _INITIAL_ARCHIVE_DIR:
        return Path(ARCHIVE_DIR)
    env_arc = str(os.environ.get("TABULAS_ARCHIVE_DIR") or "").strip()
    return _resolve_archive_dir_from_env() if env_arc else Path(ARCHIVE_DIR)


def get_legacy_archive_fallback_dirs() -> list[Path]:
    """
    Returns ordered read/restore fallback archive roots (e.g., legacy `F:\\Tabulas Archive`).
    - When `TABULAS_LEGACY_ARCHIVE_DIR` is set in env, uses it deterministically (empty list for `""` or `"NONE"`).
    - When active `ARCHIVE_DIR` is overridden to a `%TEMP%` directory without `TABULAS_LEGACY_ARCHIVE_DIR`,
      returns `[]` so isolated tests never probe real `F:\\Tabulas Archive`.
    - Otherwise returns `[LEGACY_ARCHIVE_DIR_DEFAULT]` if it differs from the live archive root.
    """
    live_arc = get_live_archive_dir()
    try:
        live_norm = str(live_arc.resolve()).lower()
    except Exception:
        live_norm = os.path.abspath(str(live_arc)).lower()

    if "TABULAS_LEGACY_ARCHIVE_DIR" in os.environ:
        raw_env = str(os.environ.get("TABULAS_LEGACY_ARCHIVE_DIR") or "").strip()
        if not raw_env or raw_env.upper() == "NONE":
            return []
        out: list[Path] = []
        seen: set[str] = set()
        for chunk in raw_env.split(os.pathsep):
            s_chunk = chunk.strip()
            if not s_chunk or s_chunk.upper() == "NONE":
                continue
            cand = Path(s_chunk)
            try:
                c_norm = str(cand.resolve()).lower()
            except Exception:
                c_norm = os.path.abspath(str(cand)).lower()
            if c_norm != live_norm and c_norm not in seen:
                seen.add(c_norm)
                out.append(cand)
        return out

    # Never probe live F:\Tabulas Archive during isolated %TEMP% tests
    env_arc = str(os.environ.get("TABULAS_ARCHIVE_DIR") or "").strip()
    if _is_temp_override_path(live_arc) or (env_arc and _is_temp_override_path(Path(env_arc))):
        return []

    try:
        leg_norm = str(LEGACY_ARCHIVE_DIR_DEFAULT.resolve()).lower()
    except Exception:
        leg_norm = os.path.abspath(str(LEGACY_ARCHIVE_DIR_DEFAULT)).lower()
    if leg_norm == live_norm:
        return []
    return [LEGACY_ARCHIVE_DIR_DEFAULT]


def get_raw_originals_archive_root() -> Path:
    """Returns `<TABULAS_ARCHIVE_DIR>/_Raw_Originals` dynamically at call time."""
    return get_live_archive_dir() / "_Raw_Originals"


def get_live_set_library_root() -> Path:
    """Returns active `TABULAS_SET_LIBRARY_DIR` root dynamically at call time."""
    if SET_LIBRARY_ROOT != _INITIAL_SET_LIBRARY_ROOT:
        return Path(SET_LIBRARY_ROOT)
    env_sl = str(os.environ.get("TABULAS_SET_LIBRARY_DIR") or "").strip()
    if env_sl:
        p = Path(env_sl)
        return p.parent if p.name.lower() == "reference_library" else p
    return Path(SET_LIBRARY_ROOT)


def get_live_base_dir() -> Path:
    """Returns active `CARDS_BASE_DIR` root dynamically at call time."""
    if BASE_DIR != _INITIAL_BASE_DIR:
        return Path(BASE_DIR)
    env_b = str(os.environ.get("CARDS_BASE_DIR") or "").strip()
    return Path(env_b) if env_b else Path(BASE_DIR)


def get_live_batches_dir() -> Path:
    """Returns active `BATCHES_DIR` (`<SET_LIBRARY_ROOT>/Unprocessed_Cards/Batches`) dynamically at call time."""
    init_v24_b = _INITIAL_SET_LIBRARY_ROOT / "Unprocessed_Cards" / "Batches"
    init_leg_b = _INITIAL_BASE_DIR / "Inventory" / "Batches"
    if BATCHES_DIR not in (init_v24_b, init_leg_b):
        return Path(BATCHES_DIR)
    live_sl = get_live_set_library_root()
    if (
        IS_REORGANIZED_V24
        or live_sl != _INITIAL_SET_LIBRARY_ROOT
        or (live_sl / "Reference_Library").exists()
        or (live_sl / "Unprocessed_Cards").exists()
    ):
        return live_sl / "Unprocessed_Cards" / "Batches"
    return get_live_base_dir() / "Inventory" / "Batches"


def get_live_input_path() -> Path:
    """Returns active `INPUT_PATH` (`<SET_LIBRARY_ROOT>/Unprocessed_Cards/Incoming_Scans`) dynamically at call time."""
    init_v24_in = _INITIAL_SET_LIBRARY_ROOT / "Unprocessed_Cards" / "Incoming_Scans"
    init_leg_in = _INITIAL_BASE_DIR / "Incoming_Scans"
    if INPUT_PATH not in (init_v24_in, init_leg_in):
        return Path(INPUT_PATH)
    live_sl = get_live_set_library_root()
    if (
        IS_REORGANIZED_V24
        or live_sl != _INITIAL_SET_LIBRARY_ROOT
        or (live_sl / "Reference_Library").exists()
        or (live_sl / "Unprocessed_Cards").exists()
    ):
        return live_sl / "Unprocessed_Cards" / "Incoming_Scans"
    return get_live_base_dir() / "Incoming_Scans"


def get_live_fallback_scan_path() -> Path:
    """Returns active `FALLBACK_SCAN_PATH` (`<BASE_DIR>/Raw_Scans`) dynamically at call time."""
    init_fb = _INITIAL_BASE_DIR / "Raw_Scans"
    if FALLBACK_SCAN_PATH != init_fb:
        return Path(FALLBACK_SCAN_PATH)
    return get_live_base_dir() / "Raw_Scans"


def get_live_reviewed_cards_dir() -> Path:
    """Returns active `REVIEWED_CARDS_DIR` (`<SET_LIBRARY_ROOT>/_My_Collection`) dynamically at call time."""
    init_v24_rc = _INITIAL_SET_LIBRARY_ROOT / "_My_Collection"
    init_leg_rc = _INITIAL_BASE_DIR / "_Cards"
    if REVIEWED_CARDS_DIR not in (init_v24_rc, init_leg_rc):
        return Path(REVIEWED_CARDS_DIR)
    live_sl = get_live_set_library_root()
    if (
        IS_REORGANIZED_V24
        or live_sl != _INITIAL_SET_LIBRARY_ROOT
        or (live_sl / "Reference_Library").exists()
        or (live_sl / "_My_Collection").exists()
    ):
        return live_sl / "_My_Collection"
    return get_live_base_dir() / "_Cards"


def get_live_inventory_file() -> Path:
    """Returns active `INVENTORY_FILE` (`<BASE_DIR>/Data/Inventory_Management/Inventory.csv`) dynamically at call time."""
    cur_inv = Path(INVENTORY_FILE)
    init_inv = Path(globals().get("_INITIAL_INVENTORY_FILE") or (_INITIAL_BASE_DIR / "Data" / "Inventory_Management" / "Inventory.csv"))
    if cur_inv != init_inv:
        return cur_inv
    live_b = get_live_base_dir()
    v24_cand = live_b / "Data" / "Inventory_Management" / "Inventory.csv"
    leg_cand = live_b / "Inventory" / "Inventory.csv"
    if v24_cand.exists() or (live_b / "Data").exists() or IS_REORGANIZED_V24 or not leg_cand.exists():
        return v24_cand
    return leg_cand

# Singular unified Cache & Daily Logs structure on C:
CACHE_DIR = BASE_DIR / "Cache"
CACHE_LIBRARY_DIR = CACHE_DIR / "Library"
CACHE_CATALOGS_DIR = CACHE_LIBRARY_DIR / "Catalogs"
CACHE_CHECKLISTS_DIR = CACHE_DIR / "Checklists"
CACHE_INVENTORY_DIR = CACHE_DIR / "Inventory"
CACHE_SALES_MARKET_DIR = CACHE_DIR / "Sales_and_Market"
CACHE_SYSTEM_DIR = CACHE_DIR / "System"
CACHE_GRADING_DIAGNOSTICS_DIR = CACHE_DIR / "Grading_Diagnostics"
CACHE_GRADING_FEEDBACK_DIR = CACHE_DIR / "Grading_Feedback"
GRADING_FEEDBACK_LOG_FILE = CACHE_GRADING_FEEDBACK_DIR / "grading_feedback_log.jsonl"
LEARNED_SET_PRIORS_FILE = CACHE_GRADING_FEEDBACK_DIR / "learned_set_priors.json"

LOGS_ROOT_DIR = BASE_DIR / "Logs"
# v0.29.0-beta.9 (C5): daily log folders are flattened to `<BASE_DIR>/Logs/<YYYY-MM-DD>/`.
# Legacy `<BASE_DIR>/Logs/Logs/<YYYYMMDD>/` trees stay readable (viewers/listing only, never written).
DAILY_LOGS_ROOT = LOGS_ROOT_DIR
LEGACY_DAILY_LOGS_ROOTS = [LOGS_ROOT_DIR / "Logs"]
DAILY_LOG_DIR_FORMAT = "%Y-%m-%d"
REPORTS_DIR = LOGS_ROOT_DIR / "Reports"
DATA_DIR = BASE_DIR / "Data"
SETTINGS_DIR = DATA_DIR / "Settings"
SETTINGS_BACKUP_DIR = DATA_DIR / "Backups" / "Settings"
UI_PREFS_FILE = SETTINGS_DIR / "ui_preferences.json"
MAINTENANCE_SCHEDULE_FILE = DATA_DIR / "maintenance_schedule.json"
UPDATER_CONFIG_FILE = DATA_DIR / "updater_config.json"
CATALOG_SQLITE_DB_PATH = DATA_DIR / "catalog.sqlite3"
INVENTORY_SQLITE_DB_PATH = DATA_DIR / "inventory.sqlite3"
REF_THUMBS_CACHE_DIR = CACHE_DIR / "Ref_Thumbs"

if IS_REORGANIZED_V24 or (SET_LIBRARY_ROOT / "Reference_Library").exists():
    REVIEWED_CARDS_DIR = SET_LIBRARY_ROOT / "_My_Collection"
    UNPROCESSED_CARDS_DIR = SET_LIBRARY_ROOT / "Unprocessed_Cards"
    INPUT_PATH = UNPROCESSED_CARDS_DIR / "Incoming_Scans"
    BATCHES_DIR = UNPROCESSED_CARDS_DIR / "Batches"
    REFERENCE_TEMPLATES_DIR = SET_LIBRARY_ROOT / "Reference_Library"
else:
    REVIEWED_CARDS_DIR = BASE_DIR / "_Cards"
    UNPROCESSED_CARDS_DIR = BASE_DIR
    REFERENCE_TEMPLATES_DIR = SET_LIBRARY_ROOT

if IS_REORGANIZED_V24:
    LOGS_DIR = CACHE_SYSTEM_DIR
    SET_LIBRARY_CACHE_DIR = CACHE_LIBRARY_DIR

    INVENTORY_DIR = DATA_DIR / "Inventory_Management"
    INVENTORY_FILE = INVENTORY_DIR / "Inventory.csv"
    _INITIAL_INVENTORY_FILE: Path = Path(INVENTORY_FILE)
    LABELS_OUTPUT_DIR = INVENTORY_DIR / "Labels"

    CHECKLIST_DIR = DATA_DIR / "Checklists_and_Resources"
    CHECKLIST_PATH = CHECKLIST_DIR / "Master_Checklist.csv"
    SET_CHECKLISTS_DIR = CHECKLIST_DIR / "Set_Checklists"
    MASTER_DIRECTORY_CSV_FILE = CHECKLIST_DIR / "TCDB_Set_Directory.csv"

    SALES_HUB_DIR = DATA_DIR / "Sales_Hub"
    SOLD_CARDS_CSV = SALES_HUB_DIR / "Sold_Cards.csv"
    LISTING_DRAFTS_FILE = SALES_HUB_DIR / "Listing_Drafts.csv"
    MARKET_COMPS_CACHE_FILE = SALES_HUB_DIR / "Market_Comps.csv"

    COLLECTION_DIR = DATA_DIR / "Collection"
    COLLECTION_HISTORY_FILE = COLLECTION_DIR / "Collection_Value_History.csv"

    BOOKKEEPING_DIR = DATA_DIR / "Bookkeeping"
    EXPENSES_CSV_FILE = BOOKKEEPING_DIR / "Expenses.csv"

    NOTIFICATIONS_HISTORY_CSV = LOGS_ROOT_DIR / "Notifications_History.csv"

    CHECKLIST_BACKUP_PATH = CACHE_CHECKLISTS_DIR / "Master_Checklist_Backup.csv"
    TRACKING_FILE = CACHE_CHECKLISTS_DIR / "tracked_sets.json"
    BN_TRACKING_FILE = CACHE_CHECKLISTS_DIR / "breakninja_sets.json"
    RESUME_FILE = CACHE_CHECKLISTS_DIR / "scraper_resume_state.json"
    SET_CART_JSON_FILE = CACHE_CHECKLISTS_DIR / "tcdb_set_cart.json"
    CHECKLIST_CACHE_FILE = CACHE_CHECKLISTS_DIR / "checklist_cache_v22.pkl"

    FEATURE_CACHE_FILE = CACHE_LIBRARY_DIR / "template_feature_cache_v22.pkl"
    DEAD_BACKS_CACHE_PATH = CACHE_LIBRARY_DIR / "tcdb_dead_backs_cache.json"
    DEAD_FRONTS_CACHE_PATH = CACHE_LIBRARY_DIR / "tcdb_dead_fronts_cache.json"
    CACHE_CHECKPOINTS_DIR = CACHE_CHECKLISTS_DIR / "Checkpoints"

    ACTIVE_BATCH_FILE = CACHE_INVENTORY_DIR / "Active_Staging_Batch.csv"
    BATCH_REVIEW_SELECTION_FILE = CACHE_INVENTORY_DIR / "batch_review_selection.json"
    SPLITTER_LEARNING_PROFILE_FILE = CACHE_INVENTORY_DIR / "splitter_learning_profile.json"
    SPLITTER_STAGING_DIR = CACHE_INVENTORY_DIR / "Splitter_Review"
    SUBSET_STABILITY_CACHE_FILE = CACHE_CHECKLISTS_DIR / "subset_stability.json"
    SET_RELEASE_DATES_FILE = CACHE_CHECKLISTS_DIR / "set_release_dates.json"

    GRADING_TIERS_CACHE_FILE = CACHE_SALES_MARKET_DIR / "grading_tiers_cache.json"
    MARKET_ALERTS_FILE = CACHE_SALES_MARKET_DIR / "market_alerts.json"
    MARKET_SETTINGS_FILE = CACHE_SALES_MARKET_DIR / "market_alert_settings.json"
    CARD_LEVEL_TARGETS_FILE = CACHE_SALES_MARKET_DIR / "card_level_targets.json"
    RECOMMENDED_LOTS_FILE = CACHE_SALES_MARKET_DIR / "recommended_lots.json"
    EXPENSES_PRICING_CONFIG_FILE = CACHE_SALES_MARKET_DIR / "pricing_strategy.json"
    PLAYER_BIOS_CACHE_FILE = CACHE_SALES_MARKET_DIR / "player_bios_cache.json"
else:
    LOGS_DIR = LOGS_ROOT_DIR
    SET_LIBRARY_CACHE_DIR = SET_LIBRARY_ROOT / "logs"
    SALES_HUB_DIR = INVENTORY_DIR
    COLLECTION_DIR = INVENTORY_DIR
    BOOKKEEPING_DIR = INVENTORY_DIR
    MASTER_DIRECTORY_CSV_FILE = REFERENCE_TEMPLATES_DIR / "tcdb_master_set_directory.csv"
    SET_CART_JSON_FILE = REFERENCE_TEMPLATES_DIR / "tcdb_set_cart.json"
    TRACKING_FILE = REFERENCE_TEMPLATES_DIR / "tracked_sets.json"
    BN_TRACKING_FILE = REFERENCE_TEMPLATES_DIR / "breakninja_sets.json"
    RESUME_FILE = REFERENCE_TEMPLATES_DIR / "scraper_resume_state.json"
    FEATURE_CACHE_FILE = SET_LIBRARY_CACHE_DIR / "template_feature_cache_v22.pkl"
    CHECKLIST_CACHE_FILE = SET_LIBRARY_CACHE_DIR / "checklist_cache_v22.pkl"
    DEAD_BACKS_CACHE_PATH = SET_LIBRARY_CACHE_DIR / "tcdb_dead_backs_cache.json"
    DEAD_FRONTS_CACHE_PATH = SET_LIBRARY_CACHE_DIR / "tcdb_dead_fronts_cache.json"
    CACHE_CHECKPOINTS_DIR = SET_LIBRARY_CACHE_DIR / "Checkpoints"
    BATCH_REVIEW_SELECTION_FILE = LOGS_DIR / "batch_review_selection.json"
    SPLITTER_LEARNING_PROFILE_FILE = LOGS_DIR / "splitter_learning_profile.json"
    SPLITTER_STAGING_DIR = LOGS_DIR / "Splitter_Review"
    SUBSET_STABILITY_CACHE_FILE = SET_LIBRARY_CACHE_DIR / "subset_stability.json"
    SET_RELEASE_DATES_FILE = SET_LIBRARY_CACHE_DIR / "set_release_dates.json"


def get_daily_log_dir(date_obj: Optional[datetime] = None) -> Path:
    """Returns `C:\\Tabulas Card Hub\\Logs\\YYYY-MM-DD\\` (ISO, flattened) and ensures it exists."""
    d_path = Path(DAILY_LOGS_ROOT) / (date_obj or datetime.now()).strftime(DAILY_LOG_DIR_FORMAT)
    d_path.mkdir(parents=True, exist_ok=True)
    return d_path


_DAILY_DIR_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DAILY_DIR_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def parse_daily_log_dir_name(name: str) -> Optional[datetime]:
    """Parses a daily log folder name in ISO `YYYY-MM-DD` or legacy `YYYYMMDD` format (None if neither)."""
    s = str(name or "").strip()
    m = _DAILY_DIR_ISO_RE.match(s) or _DAILY_DIR_COMPACT_RE.match(s)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def get_all_daily_log_roots() -> list[Path]:
    """Active `DAILY_LOGS_ROOT` first, then existing read-only legacy roots (deduplicated)."""
    out: list[Path] = []
    for cand in [Path(DAILY_LOGS_ROOT), *[Path(p) for p in (LEGACY_DAILY_LOGS_ROOTS or [])]]:
        if cand not in out:
            out.append(cand)
    return out


# ==============================================================================
# APP MODE (prod | sandbox) & DEBUG MODE — v0.29.0-beta.9 (contract C3)
# ==============================================================================
SANDBOX_DATA_DIR = BASE_DIR / "Sandbox_Data"
APP_MODE_FILE = BASE_DIR / "Cache" / "System" / "app_mode.json"
_VALID_APP_MODES = ("prod", "sandbox")


def _resolve_app_mode_file(mode_file: Optional[Path] = None) -> Path:
    if mode_file is not None:
        return Path(mode_file)
    init_base = Path(_INITIAL_BASE_DIR)
    default_mf = init_base / "Cache" / "System" / "app_mode.json"
    if Path(APP_MODE_FILE) != default_mf:
        return Path(APP_MODE_FILE)
    if Path(BASE_DIR) != init_base:
        return Path(BASE_DIR) / "Cache" / "System" / "app_mode.json"
    env_b = str(os.environ.get("CARDS_BASE_DIR") or "").strip()
    if env_b:
        return Path(env_b) / "Cache" / "System" / "app_mode.json"
    return Path(APP_MODE_FILE)


def get_live_multifeed_allowlist_path() -> Path:
    """Returns `<CACHE_INVENTORY_DIR>/multifeed_ignore_allowlist.json` dynamically (sandbox-aware)."""
    inv_cache = globals().get("CACHE_INVENTORY_DIR")
    if inv_cache is not None:
        return Path(inv_cache) / "multifeed_ignore_allowlist.json"
    return get_live_base_dir() / "Cache" / "Inventory" / "multifeed_ignore_allowlist.json"


def _resolve_sandbox_data_dir(sandbox_root: Optional[Path] = None) -> Path:
    if sandbox_root is not None:
        return Path(sandbox_root)
    init_base = Path(_INITIAL_BASE_DIR)
    default_sb = init_base / "Sandbox_Data"
    if Path(SANDBOX_DATA_DIR) != default_sb:
        return Path(SANDBOX_DATA_DIR)
    if Path(BASE_DIR) != init_base:
        return Path(BASE_DIR) / "Sandbox_Data"
    env_b = str(os.environ.get("CARDS_BASE_DIR") or "").strip()
    if env_b:
        return Path(env_b) / "Sandbox_Data"
    return Path(SANDBOX_DATA_DIR)


def _read_persisted_app_mode(mode_file: Optional[Path] = None) -> str:
    mf = _resolve_app_mode_file(mode_file)
    try:
        if mf.is_file():
            data = json.loads(mf.read_text(encoding="utf-8-sig") or "{}")
            val = str((data or {}).get("app_mode") or "").strip().lower()
            if val in _VALID_APP_MODES:
                return val
    except Exception:
        pass
    return "prod"


def _is_explicit_sandbox_cli_requested() -> bool:
    """Returns True when `--sandbox` or `--dev-sandbox` was explicitly passed on the CLI."""
    argv_rest = [str(a or "").strip().lower() for a in (sys.argv[1:] if hasattr(sys, "argv") else [])]
    return any(flag in argv_rest for flag in ("--sandbox", "--dev-sandbox"))


def get_app_mode() -> str:
    """
    Resolves active app data mode (`'prod'` or `'sandbox'`):
      1. Explicit `APP_MODE` env var (`prod` / `sandbox`)
      2. Explicit `TABULAS_DEV_SANDBOX` truthy env var -> `sandbox`
      3. Explicit `--sandbox` / `--dev-sandbox` CLI flag -> `sandbox`
      4. When `get_code_env() == 'prod'` (running from Prod `App` without explicit sandbox flags),
         always return `'prod'` (never inherit a stale persisted `app_mode.json` from Sandbox).
      5. Otherwise (`App_Sandbox` dev environment), fall back to `_read_persisted_app_mode()`.
    """
    env_m = str(os.environ.get("APP_MODE") or "").strip().lower()
    if env_m in _VALID_APP_MODES:
        return env_m
    raw_dsb = str(os.environ.get("TABULAS_DEV_SANDBOX") or "").strip().lower()
    if raw_dsb in ("1", "true", "yes", "on"):
        return "sandbox"
    if _is_explicit_sandbox_cli_requested():
        return "sandbox"
    if get_code_env() == "prod":
        return "prod"
    return _read_persisted_app_mode()


def is_sandbox_mode() -> bool:
    return get_app_mode() == "sandbox"


def get_code_env() -> str:
    """Returns `'dev'` when running from `App_Sandbox` or `TABULAS_CODE_ENV=dev`, else `'prod'`."""
    env_ce = str(os.environ.get("TABULAS_CODE_ENV") or "").strip().lower()
    if env_ce in ("dev", "prod"):
        return env_ce
    try:
        app_p = Path(APP_DIR).resolve()
        prod_p = Path(PROD_APP_DIR).resolve()
        if app_p.name.lower() == "app_sandbox" or app_p != prod_p:
            return "dev"
    except Exception:
        pass
    return "prod"


def get_data_mode() -> str:
    """Returns `'sandbox'` when sandbox isolation is active or configured, else `'prod'`."""
    if bool(globals().get("SANDBOX_ACTIVE_AT_IMPORT")) or is_sandbox_mode():
        return "sandbox"
    return "prod"


def is_dev_sandbox_overlay() -> bool:
    """True when running in Hybrid Dev/Sandbox mode (read-only Prod reference assets + Sandbox_Data writes)."""
    raw = str(os.environ.get("TABULAS_DEV_SANDBOX") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return get_code_env() == "dev" and get_data_mode() == "sandbox"


def _is_subpath(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def assert_sandbox_write_allowed(target_path: Path | str) -> Path:
    """
    Hard write-guard: when the running process is in sandbox mode (`SANDBOX_ACTIVE_AT_IMPORT`,
    `APP_MODE=sandbox`, or `is_dev_sandbox_overlay()`), refuses any write targeting a live Prod
    directory unless the path is inside `SANDBOX_DATA_DIR` or `APP_MODE_FILE`.
    Also enforces the pytest prod-write firewall even when `APP_MODE=prod`.
    """
    p = assert_pytest_prod_write_blocked(target_path, operation="sandbox_write_guard")
    is_active_sb = (
        bool(globals().get("SANDBOX_ACTIVE_AT_IMPORT"))
        or str(os.environ.get("APP_MODE") or "").strip().lower() == "sandbox"
        or is_dev_sandbox_overlay()
    )
    if not is_active_sb:
        return p

    try:
        p_res = p.resolve()
    except Exception:
        p_res = p

    sb_root = _resolve_sandbox_data_dir()
    mf_path = _resolve_app_mode_file()
    for allowed in (sb_root, mf_path):
        try:
            al_res = Path(os.path.abspath(str(allowed))).resolve()
        except Exception:
            al_res = Path(os.path.abspath(str(allowed)))
        if p_res == al_res or _is_subpath(p_res, al_res):
            return p
    try:
        mf_res = Path(os.path.abspath(str(mf_path))).resolve()
    except Exception:
        mf_res = Path(os.path.abspath(str(mf_path)))
    if p_res.parent == mf_res.parent and p_res.name.startswith(mf_res.name + ".") and p_res.name.endswith(".tmp"):
        return p

    base_cands = {
        Path(os.path.abspath(str(globals().get("_INITIAL_BASE_DIR") or BASE_DIR))),
        Path(os.path.abspath(str(BASE_DIR))),
    }
    sl_cands = {
        Path(os.path.abspath(str(globals().get("_INITIAL_SET_LIBRARY_ROOT") or SET_LIBRARY_ROOT))),
        Path(os.path.abspath(str(SET_LIBRARY_ROOT))),
    }
    arc_cands = {
        Path(os.path.abspath(str(globals().get("_INITIAL_ARCHIVE_DIR") or ARCHIVE_DIR))),
        Path(os.path.abspath(str(ARCHIVE_DIR))),
    }
    protected_roots: list[Path] = []
    for b_p in base_cands:
        for sub in ("Data", "Cache", "Logs", "Inventory", "Checklists", "Incoming_Scans", "Raw_Scans", "_Cards", "Updates"):
            protected_roots.append(b_p / sub)
    for sl_p in sl_cands:
        protected_roots.append(sl_p)
    for arc_p in arc_cands:
        protected_roots.append(arc_p)

    for prot in protected_roots:
        try:
            prot_res = prot.resolve()
        except Exception:
            prot_res = prot
        if p_res == prot_res or _is_subpath(p_res, prot_res):
            raise PermissionError(f"Sandbox write-guard blocked write to Prod path: {p}")
    return p


def is_sandbox_write_redirect_active() -> bool:
    """True when the running process must redirect all writes into `Sandbox_Data`."""
    return bool(
        bool(globals().get("SANDBOX_ACTIVE_AT_IMPORT"))
        or str(os.environ.get("APP_MODE") or "").strip().lower() == "sandbox"
        or is_dev_sandbox_overlay()
    )


def resolve_sandbox_write_path(live_path: Path | str, *, sandbox_root: Optional[Path] = None) -> Path:
    """
    Maps any Prod/live writable path into `Sandbox_Data` when sandbox isolation is active.
    Handles `Cache/Library`, `Cache/Market`, and all other `Cache/*` or `Data/*` paths without
    weakening `assert_sandbox_write_allowed()`.
    """
    p = Path(live_path)
    if not is_sandbox_write_redirect_active():
        return p

    sb_root = _resolve_sandbox_data_dir(sandbox_root)
    try:
        p_res = Path(os.path.abspath(str(p))).resolve()
    except Exception:
        p_res = Path(os.path.abspath(str(p)))

    for allowed in (sb_root, _resolve_app_mode_file()):
        try:
            al_res = Path(os.path.abspath(str(allowed))).resolve()
        except Exception:
            al_res = Path(os.path.abspath(str(allowed)))
        if p_res == al_res or _is_subpath(p_res, al_res):
            return p

    sb_eq = sandbox_equivalent_path(p, sandbox_root=sb_root)
    if sb_eq is not None:
        return sb_eq

    base_cands: list[Path] = []
    for cand in (_INITIAL_BASE_DIR, BASE_DIR, get_live_base_dir()):
        c_p = Path(cand)
        if c_p not in base_cands:
            base_cands.append(c_p)
    for b_p in base_cands:
        cache_root = b_p / "Cache"
        try:
            cache_res = Path(os.path.abspath(str(cache_root))).resolve()
        except Exception:
            cache_res = Path(os.path.abspath(str(cache_root)))
        if p_res == cache_res:
            return sb_root / "Cache"
        if _is_subpath(p_res, cache_res):
            rel = p_res.relative_to(cache_res)
            return sb_root / "Cache" / rel

    return p


def resolve_sandbox_read_path(live_path: Path | str, *, sandbox_root: Optional[Path] = None) -> Path:
    """
    In sandbox mode, reads from `Sandbox_Data/...` if present, otherwise falls back read-only
    to `live_path`. Outside sandbox mode, returns `Path(live_path)`.
    """
    p = Path(live_path)
    if not is_sandbox_write_redirect_active():
        return p
    sb_p = resolve_sandbox_write_path(p, sandbox_root=sandbox_root)
    if sb_p != p and sb_p.exists():
        return sb_p
    return p


def prepare_sandbox_cow_write_path(
    live_path: Path | str,
    *,
    sandbox_root: Optional[Path] = None,
    copy_if_missing: bool = True,
) -> Path:
    """
    Resolves the sandbox write target for `live_path` and performs on-demand copy-on-write
    from `live_path` into `Sandbox_Data` when `dst` does not exist yet.
    """
    src = Path(live_path)
    dst = resolve_sandbox_write_path(src, sandbox_root=sandbox_root)
    if dst != src and copy_if_missing and not dst.exists() and src.is_file():
        copy_on_write_from_prod(src, dst)
    return dst


def copy_on_write_from_prod(live_path: Path | str, sandbox_target: Path | str) -> Path:
    """
    Copies a lightweight mutable file (e.g. `Inventory.csv` or an active batch manifest)
    from Prod into `Sandbox_Data` on-demand if `sandbox_target` does not exist yet.
    Never modifies `live_path`.
    """
    src = Path(live_path)
    dst = Path(sandbox_target)
    assert_sandbox_write_allowed(dst)
    if not dst.exists() and src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        atomic_write_bytes(dst, lambda tmp_p: tmp_p.write_bytes(data))
    return dst


def is_debug_mode() -> bool:
    """True when `TABULAS_DEBUG_MODE` is truthy (sandbox implies debug-safe visibility of `___Testing` batches)."""
    raw = str(os.environ.get("TABULAS_DEBUG_MODE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


TESTING_BATCH_MARKER = "___Testing"


def is_incoming_batch_visible(folder_name: str) -> bool:
    """
    Returns False if `___testing` (case-insensitive) is in `folder_name`,
    unless Debug Mode (`is_debug_mode()`) OR Sandbox Mode (`is_sandbox_mode()`) is active.
    Folders are never deleted or modified on disk — they are simply hidden from enumeration.
    """
    if TESTING_BATCH_MARKER.lower() not in str(folder_name or "").lower():
        return True
    return bool(is_debug_mode() or is_sandbox_mode())


def marketplace_writes_mocked() -> bool:
    """External marketplace WRITE helpers must log to `Sandbox_Data/Logs/mock_marketplace_writes.jsonl` when True."""
    return bool(globals().get("SANDBOX_ACTIVE_AT_IMPORT") or is_sandbox_mode())


def persist_app_mode(mode: str, mode_file: Optional[Path] = None) -> str:
    """Persists `{"app_mode": mode}` atomically (takes effect on next process start; path constants bind at import)."""
    m = str(mode or "prod").strip().lower()
    if m not in _VALID_APP_MODES:
        raise ValueError(f"invalid app mode: {mode}")
    mf = _resolve_app_mode_file(mode_file)
    atomic_write_text(mf, json.dumps({"app_mode": m, "updated_at": datetime.now().isoformat(timespec="seconds")}, indent=2))
    return m


def log_mock_marketplace_write(action: str, payload: Optional[dict] = None) -> Path:
    """Appends one JSON line describing a suppressed marketplace write (sandbox only). Never include secrets in payload."""
    target = _resolve_sandbox_data_dir() / "Logs" / "mock_marketplace_writes.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "action": str(action or ""), "payload": payload or {}}
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")
    return target


# GPU Compute Settings, VRAM Worker Guardrail & Neural Vision Model Foundation Paths
NEURAL_MODELS_DIR = (CACHE_LIBRARY_DIR if IS_REORGANIZED_V24 else SET_LIBRARY_CACHE_DIR) / "Models"
NEURAL_EMBEDDINGS_CACHE_FILE = (CACHE_LIBRARY_DIR if IS_REORGANIZED_V24 else SET_LIBRARY_CACHE_DIR) / "neural_embeddings_v1.pkl"
COMPUTE_SETTINGS_FILE = LOGS_DIR / "compute_settings.json"
GPU_WORKER_CLAIMS_FILE = LOGS_DIR / "gpu_worker_claims.json"
GPU_LAUNCH_STAGGER_FILE = LOGS_DIR / "gpu_last_launch.json"
SCRAPER_SETTINGS_FILE = LOGS_DIR / "scraper_settings.json"
DEFAULT_SCRAPER_SETTINGS = {"scraper_proxy_pool": []}
STABLE_MISMATCH_CONFIRM_RUNS = 2
STABLE_MISMATCH_SCRAPE_EVERY_N_RUNS = 4

# Standard TCDB Glossary & Card Attribute Definitions
TCDB_STANDARD_GLOSSARY = {
    "RC": "Rookie Card",
    "ASR": "All-Star Rookies",
    "LL": "League Leaders",
    "CPC": "Combo Player Cards",
    "TC": "Team Card",
    "FS": "Future Stars",
    "SP": "Short Print",
    "SSP": "Super Short Print",
    "VAR": "Variation",
    "Auto": "Autographed",
    "AU": "Autographed",
    "Mem": "Memorabilia / Relic",
    "MEM": "Memorabilia / Relic",
    "REL": "Relic",
    "SN": "Serial Numbered",
    "1/1": "One of One",
    "HOF": "Hall of Fame",
    "AS": "All-Star",
    "PRO": "Prospect",
    "DP": "Draft Pick",
    "FDP": "First Draft Pick",
    "ERR": "Error Card",
    "UER": "Uncorrected Error",
    "COR": "Corrected Error",
    "EXCH": "Exchange / Redemption",
}

# Virtual Environment Python Path (prefers consolidated .venv inside C:\Tabulas Card Hub)
_LOCAL_VENV_PY = BASE_DIR / ".venv" / "Scripts" / "python.exe"
_LEGACY_VENV_PY = Path(r"C:\Users\micha\tabulas_env\Scripts\python.exe")
TABULAS_VENV_PYTHON = Path(
    os.environ.get(
        "TABULAS_VENV_PYTHON",
        str(_LOCAL_VENV_PY) if _LOCAL_VENV_PY.exists() else str(_LEGACY_VENV_PY),
    )
)

SKU_START = 1000001
SKU_COUNTER_FILE = INVENTORY_FILE.parent / ".sku_counter.json"

CARD_STATUS_OPTIONS = [
    "In Stock",
    "Listed",
    "Grading",
    "Sold",
    "PC / Hold",
]

HOLD_TAG_OPTIONS = [
    "For Sale",
    "Make Me an Offer",
    "Personal Collection (PC)",
]

# Standardized Batch Manifest & Master Inventory Columns (PSA & BGS Only)
BATCH_MANIFEST_COLUMNS = [
    "Scan_Order",
    "SKU",
    "Status",
    "Hold_Tag",
    "Needs_Review",
    "Set",
    "Subset_Parallel",
    "Card_Number",
    "Player",
    "Team",
    "Print_Run",
    "Attributes",
    "Copy_Number",
    "Centering_LR",
    "Centering_TB",
    "Sub_Centering",
    "Sub_Corners",
    "Sub_Edges",
    "Sub_Surface",
    "Est_Grade",
    "Est_PSA",
    "Est_BGS",
    "Grading_Notes",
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
    "Template_Similarity",
    "Top_3_Template_Candidates",
    "Valid_Checklist_Subsets",
    "OCR_Confidence",
    "OCR_Signals",
    "Front_File",
    "Back_File",
    "Corners_File",
    "Matched_Template_Front",
    "Matched_Template_Back",
    "Source_Batch",
    "Source_PDF",
    "Date_Added",
    "Label_Printed",
    "Print Label",
    "Manual_Override",
    "Ignore_Multifeed",
]

INVENTORY_COLUMNS = [
    "SKU",
    "Status",
    "Hold_Tag",
    "Set",
    "Subset",
    "Card Number",
    "Player",
    "Team",
    "Print Run",
    "Attributes",
    "Copy_Number",
    "Centering_LR",
    "Centering_TB",
    "Sub_Centering",
    "Sub_Corners",
    "Sub_Edges",
    "Sub_Surface",
    "Est_Grade",
    "Est_PSA",
    "Est_BGS",
    "Grading_Notes",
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
    "Front_File",
    "Back_File",
    "Corners_File",
    "Matched_Template_Front",
    "Matched_Template_Back",
    "OCR_Confidence",
    "Template_Similarity",
    "Needs_Review",
    "Label_Printed",
    "Print Label",
    "Date_Added",
    "Source_Batch",
]

ATTRIBUTE_AND_REVALUE_COLUMNS = [
    "Is_Auto",
    "Auto_Type",
    "Is_Relic",
    "Relic_Type",
    "Is_Rookie",
    "Manual_Attr_Override",
    "Manual_Attr_Override_Fields",
    "Manual_Attr_Override_Note",
    "Audit_Confirmed_At",
    "Needs_Revalue",
    "Needs_Revalue_Reason",
]

# Runtime flags
RUNTIME_CONFIG = {
    "scanner_dpi": 600,
    "batch_preserve_lossless_png": True,
    "batch_apply_uniform_crop": True,
    "listing_upload_centered_crop": True,
    "listing_crop_padding_pct": {
        "semi_rigid": 0.055,
        "penny_sleeve": 0.045,
        "toploader": 0.055,
        "flatbed": 0.045,
        "default": 0.045,
    },
    "save_debug_overlays": False,
    "save_review_sheets": False,
    "enable_pregrade_estimation": True,
    "enable_cardsight_fallback": True,
    "ocr_top_tier_threshold": 185,
    "visual_confirm_threshold": 0.75,
    "full_set_visual_match_threshold": 0.80,
    "full_set_visual_margin": 0.020,
    "parallel_self_correct_margin": 0.025,
    "parallel_min_confidence": 0.75,
    "parallel_group_min_confidence": 0.78,
    "parallel_group_sample_limit": 40,
    "variation_override_margin": 0.045,
    "golden_mirror_min_gold_score": 0.22,
    "golden_mirror_min_back_sim": 0.74,
    "canvas_min_weave_score": 0.48,
    "canvas_strong_weave_score": 0.68,
    "mini_max_aspect_ratio": 0.635,
    "standard_min_aspect_ratio": 0.665,
    "mini_format_mismatch_penalty": -0.35,
    "mini_base_prior_bonus": 0.055,
    "ag_back_visual_weight": 0.78,
    "t1_base_low_vis_flag_threshold": 0.75,
    "back_ocr_early_exit_score": 110.0,
    "sn_exact_match_bonus": 0.12,
    "sn_mismatch_penalty": -0.25,
    "cmp_match_bonus": 0.035,
    "cardsight_fallback_ocr_threshold": 185,
    "default_raw_price": 1.00,
    "base_prior_bonus": 0.065,
    "insert_ordinary_prior_bonus": 0.045,
    "min_template_confidence": 0.72,
    "min_margin_over_runner_up": 0.015,
    "min_insert_parallel_raw_sim": 0.80,
    "min_insert_parallel_margin": 0.025,
}

# CardSightAI & Optional Market API Keys
CARDSIGHT_API_KEY = os.environ.get("CARDSIGHT_API_KEY", "")
PRICECHARTING_API_KEY = os.environ.get("PRICECHARTING_API_KEY", "")
CARDHEDGER_API_KEY = os.environ.get("CARDHEDGER_API_KEY", "")
CARDSIGHT_MAGIC_URL = "https://api.cardsight.ai/v1/magic"
CARDSIGHT_IDENTIFY_URL = "https://api.cardsight.ai/v1/identify/card/baseball"
CARDSIGHT_SPORT_ENDPOINTS = {
    "baseball": "https://api.cardsight.ai/v1/identify/card/baseball",
    "football": "https://api.cardsight.ai/v1/identify/card/football",
    "basketball": "https://api.cardsight.ai/v1/identify/card/basketball",
    "hockey": "https://api.cardsight.ai/v1/identify/card/hockey",
    "soccer": "https://api.cardsight.ai/v1/identify/card/soccer",
}

# Baseline Grading Fees (Updated dynamically from Dugout Vault Grading Tracker)
GRADING_FEES = {
    "PSA": 39.99,
    "BGS": 79.95,
}

DEFAULT_DUGOUT_VAULT_TIERS = {
    "PSA": [
        {"tier": "Value Bulk", "price": 24.99, "max_value": 500.0, "turnaround": "140-160 Bus. Days", "status": "paused"},
        {"tier": "Value", "price": 39.99, "max_value": 500.0, "turnaround": "90-100 Bus. Days", "status": "open"},
        {"tier": "Value Plus", "price": 49.99, "max_value": 1000.0, "turnaround": "45 Bus. Days", "status": "paused"},
        {"tier": "Standard", "price": 59.99, "max_value": 1000.0, "turnaround": "70-80 Bus. Days", "status": "open"},
        {"tier": "Value Max", "price": 64.99, "max_value": 1500.0, "turnaround": "35 Bus. Days", "status": "paused"},
        {"tier": "Priority", "price": 79.99, "max_value": 1500.0, "turnaround": "50-60 Bus. Days", "status": "open"},
        {"tier": "Express", "price": 199.00, "max_value": 2500.0, "turnaround": "20-30 Bus. Days", "status": "open"},
        {"tier": "Super Express", "price": 349.00, "max_value": 5000.0, "turnaround": "10-15 Bus. Days", "status": "open"},
        {"tier": "Premier", "price": 599.00, "max_value": 10000.0, "turnaround": "7-10 Bus. Days", "status": "open"},
    ],
    "BGS": [
        {"tier": "Base (no subgrades)", "price": 14.95, "max_value": 999999.0, "turnaround": "75+ Bus. Days", "status": "paused"},
        {"tier": "Base (with subgrades)", "price": 17.95, "max_value": 999999.0, "turnaround": "75+ Bus. Days", "status": "paused"},
        {"tier": "Standard", "price": 34.95, "max_value": 999999.0, "turnaround": "45 Bus. Days", "status": "paused"},
        {"tier": "Express", "price": 79.95, "max_value": 999999.0, "turnaround": "15 Bus. Days", "status": "open"},
        {"tier": "Priority", "price": 124.95, "max_value": 999999.0, "turnaround": "5 Bus. Days", "status": "open"},
    ],
}

DEFAULT_GRADE_MULTIPLIERS = {
    "PSA": {
        10.0: 4.80, 9.0: 1.85, 8.5: 1.35, 8.0: 1.05, 7.5: 0.88, 7.0: 0.78,
        6.5: 0.68, 6.0: 0.60, 5.5: 0.52, 5.0: 0.45, 4.5: 0.38, 4.0: 0.32,
        3.5: 0.27, 3.0: 0.22, 2.5: 0.18, 2.0: 0.15, 1.5: 0.12, 1.0: 0.10,
    },
    "BGS": {
        10.0: 6.50, 9.5: 3.60, 9.0: 1.70, 8.5: 1.25, 8.0: 0.95, 7.5: 0.82,
        7.0: 0.72, 6.5: 0.62, 6.0: 0.55, 5.5: 0.48, 5.0: 0.42, 4.5: 0.35,
        4.0: 0.30, 3.5: 0.25, 3.0: 0.20, 2.5: 0.16, 2.0: 0.13, 1.5: 0.11, 1.0: 0.09,
    },
}

PSA_PROB_MATRIX = {
    10.0: {10.0: 0.76, 9.0: 0.21, 8.5: 0.02, 8.0: 0.01},
    9.5:  {10.0: 0.42, 9.0: 0.50, 8.5: 0.05, 8.0: 0.03},
    9.0:  {10.0: 0.12, 9.0: 0.72, 8.5: 0.10, 8.0: 0.06},
    8.5:  {9.0: 0.25, 8.5: 0.48, 8.0: 0.22, 7.5: 0.05},
    8.0:  {9.0: 0.06, 8.5: 0.18, 8.0: 0.58, 7.5: 0.10, 7.0: 0.08},
    7.5:  {8.0: 0.22, 7.5: 0.46, 7.0: 0.24, 6.5: 0.08},
    7.0:  {8.0: 0.06, 7.5: 0.16, 7.0: 0.58, 6.5: 0.12, 6.0: 0.08},
    6.5:  {7.0: 0.22, 6.5: 0.46, 6.0: 0.24, 5.5: 0.08},
    6.0:  {7.0: 0.06, 6.5: 0.16, 6.0: 0.58, 5.5: 0.12, 5.0: 0.08},
    5.5:  {6.0: 0.22, 5.5: 0.46, 5.0: 0.24, 4.5: 0.08},
    5.0:  {6.0: 0.06, 5.5: 0.16, 5.0: 0.58, 4.5: 0.12, 4.0: 0.08},
    4.5:  {5.0: 0.22, 4.5: 0.46, 4.0: 0.24, 3.5: 0.08},
    4.0:  {5.0: 0.06, 4.5: 0.16, 4.0: 0.58, 3.5: 0.12, 3.0: 0.08},
    3.5:  {4.0: 0.22, 3.5: 0.46, 3.0: 0.24, 2.5: 0.08},
    3.0:  {4.0: 0.06, 3.5: 0.16, 3.0: 0.58, 2.5: 0.12, 2.0: 0.08},
    2.5:  {3.0: 0.22, 2.5: 0.46, 2.0: 0.24, 1.5: 0.08},
    2.0:  {3.0: 0.06, 2.5: 0.16, 2.0: 0.58, 1.5: 0.12, 1.0: 0.08},
    1.5:  {2.0: 0.22, 1.5: 0.52, 1.0: 0.26},
    1.0:  {1.5: 0.15, 1.0: 0.85},
}

BGS_PROB_MATRIX = {
    10.0: {10.0: 0.18, 9.5: 0.72, 9.0: 0.10},
    9.5:  {10.0: 0.04, 9.5: 0.72, 9.0: 0.20, 8.5: 0.04},
    9.0:  {9.5: 0.16, 9.0: 0.66, 8.5: 0.14, 8.0: 0.04},
    8.5:  {9.0: 0.18, 8.5: 0.62, 8.0: 0.16, 7.5: 0.04},
    8.0:  {8.5: 0.16, 8.0: 0.62, 7.5: 0.16, 7.0: 0.06},
    7.5:  {8.0: 0.16, 7.5: 0.62, 7.0: 0.16, 6.5: 0.06},
    7.0:  {7.5: 0.16, 7.0: 0.62, 6.5: 0.16, 6.0: 0.06},
    6.5:  {7.0: 0.16, 6.5: 0.62, 6.0: 0.16, 5.5: 0.06},
    6.0:  {6.5: 0.16, 6.0: 0.62, 5.5: 0.16, 5.0: 0.06},
    5.5:  {6.0: 0.16, 5.5: 0.62, 5.0: 0.16, 4.5: 0.06},
    5.0:  {5.5: 0.16, 5.0: 0.62, 4.5: 0.16, 4.0: 0.06},
    4.5:  {5.0: 0.16, 4.5: 0.62, 4.0: 0.16, 3.5: 0.06},
    4.0:  {4.5: 0.16, 4.0: 0.62, 3.5: 0.16, 3.0: 0.06},
    3.5:  {4.0: 0.16, 3.5: 0.62, 3.0: 0.16, 2.5: 0.06},
    3.0:  {3.5: 0.16, 3.0: 0.62, 2.5: 0.16, 2.0: 0.06},
    2.5:  {3.0: 0.16, 2.5: 0.62, 2.0: 0.16, 1.5: 0.06},
    2.0:  {2.5: 0.16, 2.0: 0.62, 1.5: 0.16, 1.0: 0.06},
    1.5:  {2.0: 0.18, 1.5: 0.62, 1.0: 0.20},
    1.0:  {1.5: 0.15, 1.0: 0.85},
}

LABEL_TEMPLATES = {
    "R037L": {
        "name": 'Spartan Industrial R037L (1.5" x 0.5", 100/sheet | 12mm Left Margin)',
        "page_w": 8.5,
        "page_h": 11.0,
        "cols": 5,
        "rows": 20,
        "label_w": 1.5,
        "label_h": 0.5,
        "margin_x": round(12.2 / 25.4, 6),
        "margin_x_left_mm": 12.2,
        "margin_x_right_mm": 13.2,
        "margin_y": 0.5,
        "pitch_x": 1.5,
        "pitch_y": 0.5,
    },
    "AVERY_5160": {
        "name": 'Avery 5160 / 8160 (2.625" x 1.0", 30/sheet)',
        "page_w": 8.5,
        "page_h": 11.0,
        "cols": 3,
        "rows": 10,
        "label_w": 2.625,
        "label_h": 1.0,
        "margin_x": 0.1875,
        "margin_y": 0.5,
        "pitch_x": 2.75,
        "pitch_y": 1.0,
    },
    "AVERY_5167": {
        "name": 'Avery 5167 / 8167 (1.75" x 0.5", 80/sheet)',
        "page_w": 8.5,
        "page_h": 11.0,
        "cols": 4,
        "rows": 20,
        "label_w": 1.75,
        "label_h": 0.5,
        "margin_x": 0.3,
        "margin_y": 0.5,
        "pitch_x": 2.05,
        "pitch_y": 0.5,
    },
}

CMP_SUBSET_HINTS = {
    "CMP123053": ("2026 Topps Baseball", "Base"),
    "CMP143271": ("2026 Topps Allen & Ginter Baseball", "Base"),
    "CMP143346": ("2026 Topps Allen & Ginter Baseball", "Base Mini"),
    "CMP143320": ("2026 Topps Allen & Ginter Baseball", "Base Mini Variation A&G Back"),
}

SET_ALIAS_MAP = {
    "2026TOPPSBASEBALL": "2026 Topps Baseball",
    "2026TOPPS": "2026 Topps Baseball",
    "2026TOPPSALLENGINTERBASEBALL": "2026 Topps Allen & Ginter Baseball",
    "2026TOPPSALLENANDGINTERBASEBALL": "2026 Topps Allen & Ginter Baseball",
    "2025TOPPSBASEBALL": "2025 Topps Baseball",
    "2025TOPPSALLENGINTERBASEBALL": "2025 Topps Allen & Ginter Baseball",
    "2025TOPPSALLENANDGINTERBASEBALL": "2025 Topps Allen & Ginter Baseball",
    "2026BOWMANBASEBALL": "2026 Bowman Baseball",
}

NON_BORDER_VARIANT_KEYWORDS = (
    "GOLDEN MIRROR",
    "TRUE PHOTO",
    "CLEAR",
    "ACETATE",
    "WOOD",
    "METAL",
    "CANVAS",
    "MINI",
    "RELIC",
    "AUTOGRAPH",
    "PRINTING PLATE",
    "FIRST CARD",
    "3D",
)


_NON_NFKD_FOLD_MAP = str.maketrans(
    {
        "Ø": "O",
        "ø": "o",
        "Ł": "L",
        "ł": "l",
        "Đ": "D",
        "đ": "d",
        "Ð": "D",
        "ð": "d",
        "ß": "ss",
        "Æ": "AE",
        "æ": "ae",
        "Œ": "OE",
        "œ": "oe",
        "Þ": "TH",
        "þ": "th",
        "\u0410": "A",
        "\u0430": "a",
        "\u0415": "E",
        "\u0435": "e",
        "\u041e": "O",
        "\u043e": "o",
        "\u0421": "C",
        "\u0441": "c",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)


def strip_accents(val) -> str:
    if val is None:
        return ""
    s = str(val)
    if s.isascii():
        return s
    s = s.translate(_NON_NFKD_FOLD_MAP)
    if s.isascii():
        return s
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def norm(val) -> str:
    return re.sub(r"[^A-Z0-9]", "", strip_accents(val).upper())


def format_print_run(val) -> str:
    if val is None or isinstance(val, bool):
        return ""
    s = strip_accents(str(val)).strip().replace(",", "")
    if not s or s.lower() in ("0", "-", "n/a", "none", "nan", "null", "unnumbered", "#/", "/"):
        return ""
    if s == "1/1" or s == "1":
        return "1"
    m_slash = re.search(r"(?:\d+\s*)?/\s*(\d+)", s)
    if m_slash:
        denom = int(m_slash.group(1))
        return str(denom) if denom > 0 else ""
    m_plain = re.fullmatch(r"#?\s*(\d+)", s)
    if m_plain:
        num = int(m_plain.group(1))
        return str(num) if num > 0 else ""
    if "/" not in s:
        m = re.search(r"(\d+)", s)
        if m:
            num = int(m.group(1))
            return str(num) if num > 0 else ""
    return ""


def sanitize_filename_part(val) -> str:
    s = strip_accents(str(val or "")).strip()
    s = re.sub(r"[\\/:*?\"<>|\[\]]+", "_", s)
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s or "Unknown"


def canonical_set_key(set_name: str) -> str:
    raw = norm(set_name)
    if raw in SET_ALIAS_MAP:
        return norm(SET_ALIAS_MAP[raw])
    s = strip_accents(str(set_name or "")).upper()
    s = re.sub(r"\b(SERIES\s*1|SERIES\s*2|SERIES\s*ONE|SERIES\s*TWO)\b", "", s)
    return re.sub(r"[^A-Z0-9]", "", s)


_SUBSET_SPORT_TOKENS = {
    "baseball",
    "basketball",
    "football",
    "hockey",
    "racing",
    "soccer",
    "formula 1",
    "f1",
    "wrestling",
    "mma",
    "golf",
}

_SUBSET_TRAILING_SPORT_RE = re.compile(
    r"\s+(?:Formula\s+1|F1|Baseball|Basketball|Football|Hockey|Racing|Soccer|Wrestling|MMA|Golf)\b\.?$",
    re.IGNORECASE,
)

_SUBSET_KNOWN_MANUFACTURERS = (
    "Upper Deck",
    "O-Pee-Chee",
    "Press Pass",
    "Wild Card",
    "Topps",
    "Panini",
    "Fleer",
    "Donruss",
    "Leaf",
    "Score",
    "SkyBox",
    "Playoff",
    "Pacific",
    "Pinnacle",
    "Parkhurst",
    "Fanatics",
    "Futera",
    "Tristar",
    "Onyx",
    "Classic",
    "Sage",
)


def _collapse_ws(val: str) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip()


def _build_prefix_match_regex(prefix: str) -> Optional[re.Pattern[str]]:
    clean_p = _collapse_ws(strip_accents(prefix))
    if not clean_p:
        return None
    tokens = [re.escape(tok) for tok in re.split(r"[\s\-/]+", clean_p) if tok]
    if not tokens:
        return None
    body = r"[\s\-/]+".join(tokens)
    return re.compile(rf"^{body}(?=$|[\s\-–—:/]+)", re.IGNORECASE)


def strip_redundant_set_prefix(set_name: str, subset_name: str) -> str:
    """
    Deterministically strips redundant leading set/year/brand prefixes from `subset_name`
    while protecting retro/throwback insert years and never returning empty or bare sport words.
    """
    raw_sub = _collapse_ws(str(subset_name or "").replace("_", " ").strip("[] "))
    if not raw_sub:
        return ""
    if raw_sub.lower() in ("base", "base set", "main set"):
        return "Base" if raw_sub.lower() == "main set" else raw_sub

    raw_set = _collapse_ws(str(set_name or "").replace("_", " "))
    if not raw_set:
        return raw_sub

    # Extract set's leading 4-digit year (and optional 2-digit season year, e.g. 2025-26)
    m_set_yr = re.match(r"^((?:19|20)\d{2})(?:\s*[-/]\s*(\d{2}))?\b", raw_set)
    set_y4 = m_set_yr.group(1) if m_set_yr else ""
    set_y2 = m_set_yr.group(2) or "" if m_set_yr else ""

    # Retro/throwback guard: if subset starts with a 4-digit year that differs from set_y4, never strip
    m_sub_yr = re.match(r"^((?:19|20)\d{2})\b", raw_sub)
    if m_sub_yr and set_y4 and m_sub_yr.group(1) != set_y4:
        return raw_sub

    set_no_sport = _collapse_ws(_SUBSET_TRAILING_SPORT_RE.sub("", raw_set)) or raw_set

    # Check strict base-set equality (with or without sport suffix / season separator)
    def _norm_cmp(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", strip_accents(s).lower())

    sub_no_sport = _collapse_ws(_SUBSET_TRAILING_SPORT_RE.sub("", raw_sub))
    if _norm_cmp(raw_sub) == _norm_cmp(raw_set) or (
        sub_no_sport and _norm_cmp(sub_no_sport) == _norm_cmp(set_no_sport)
    ):
        return "Base"

    candidates: list[str] = []

    def _add_cand(c: str) -> None:
        c_clean = _collapse_ws(c)
        if not c_clean:
            return
        variants = [c_clean]
        if "&" in c_clean:
            variants.append(_collapse_ws(c_clean.replace("&", "and")))
        elif " and " in c_clean.lower():
            variants.append(_collapse_ws(re.sub(r"\band\b", "&", c_clean, flags=re.IGNORECASE)))
        for v in variants:
            if v and v not in candidates:
                candidates.append(v)

    # 1. Exact set name & set name without trailing sport
    _add_cand(raw_set)
    _add_cand(set_no_sport)

    # 2. Year + manufacturer-omitted brand prefix (e.g. "2025 Topps Stadium Club" -> "2025 Stadium Club")
    if m_set_yr:
        yr_full = f"{set_y4}-{set_y2}" if set_y2 else set_y4
        after_yr = _collapse_ws(set_no_sport[m_set_yr.end() :])
        for mfg in _SUBSET_KNOWN_MANUFACTURERS:
            m_mfg = re.match(rf"^{re.escape(mfg)}\b\s+(.+)$", after_yr, re.IGNORECASE)
            if m_mfg:
                brand_rest = _collapse_ws(m_mfg.group(1))
                if brand_rest and brand_rest.lower() not in _SUBSET_SPORT_TOKENS:
                    _add_cand(f"{yr_full} {brand_rest}")
                break

    # 3. Multi-token brand prefix without year (>= 2 distinctive tokens)
    no_yr_no_sport = _collapse_ws(set_no_sport[m_set_yr.end() :] if m_set_yr else set_no_sport)
    brand_tokens = [t for t in no_yr_no_sport.split() if t.lower() not in _SUBSET_SPORT_TOKENS]
    if len(brand_tokens) >= 2:
        _add_cand(no_yr_no_sport)

    # Sort longest-first so most specific prefix matches first; perform AT MOST ONE strip
    candidates.sort(key=len, reverse=True)
    sub_ascii = strip_accents(raw_sub)

    for cand in candidates:
        pat = _build_prefix_match_regex(cand)
        if pat is None:
            continue
        m = pat.match(sub_ascii)
        if not m:
            continue
        remainder = raw_sub[m.end() :].lstrip(" \t-–—:/").strip()
        remainder = _collapse_ws(remainder)
        if not remainder or remainder.lower() in _SUBSET_SPORT_TOKENS:
            return raw_sub
        if remainder.lower() in ("base", "base set", "main set"):
            return "Base"
        return remainder

    return raw_sub


def canonical_subset_key(subset_name: str, set_name: str = "") -> str:
    raw_in = str(subset_name or "Base")
    if set_name:
        raw_in = strip_redundant_set_prefix(set_name, raw_in) or raw_in
    s = strip_accents(raw_in).upper().strip()
    s = s.replace("_", " ").replace("-", " ")
    if s in (
        "",
        "BASE",
        "BASE SET",
        "BASE ROOKIE",
        "BASE ROOKIES",
        "BASE VETERAN",
        "BASE VETERANS",
        "BASE VETERAN COMBOS",
        "BASE ROOKIE DEBUT",
    ):
        return "BASE"
    if s.startswith("BASE ") and not s.startswith("BASE PAPER"):
        s = s[5:].strip()
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"[^A-Z0-9]", "", s) or "BASE"


_TRAILING_SERIES_PAREN_RE = re.compile(
    r"(?:\s*\(\s*(?:series\s+(?:one|two|1|2)|update)\s*\))+\s*$",
    flags=re.IGNORECASE,
)


def series_stripped_subset_key(subset_name: Any, set_name: Any = "") -> str:
    """
    Strips trailing series/update parenthetical qualifiers such as
    '(Series One)', '(Series Two)', '(Series 1)', '(Series 2)', or '(Update)'
    (case-insensitive) and returns `canonical_subset_key(stripped, set_name)`.
    """
    raw = str(subset_name or "Base").strip()
    stripped = _TRAILING_SERIES_PAREN_RE.sub("", raw).strip()
    return canonical_subset_key(stripped or raw, str(set_name or ""))


def build_card_image_stem(set_name: str, subset_name: str, card_number: str, player_name: str) -> str:
    s_part = sanitize_filename_part(set_name)[:48].rstrip("_") or "Set"
    sub_part = sanitize_filename_part(subset_name or "Base")[:42].rstrip("_") or "Base"
    cn_part = sanitize_filename_part(str(card_number or "0").lstrip("#"))[:18].rstrip("_") or "0"
    p_part = sanitize_filename_part(player_name or "Unknown_Player")
    if len(p_part) > 60:
        p_part = p_part[:60].rstrip("_")
    stem = f"[{s_part}]_[{sub_part}]_[#{cn_part}]_[{p_part}]"
    if len(stem) > 145:
        avail_p = max(16, 145 - (len(stem) - len(p_part)))
        p_part = p_part[:avail_p].rstrip("_")
        stem = f"[{s_part}]_[{sub_part}]_[#{cn_part}]_[{p_part}]"
    return stem


def build_card_image_filenames(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    sku_str: str,
    ext: str = ".jpg",
) -> tuple[str, str, str]:
    stem = build_card_image_stem(set_name, subset_name, card_number, player_name)
    clean_sku = sanitize_filename_part(sku_str)
    norm_ext = str(ext or ".jpg").strip().lower()
    if not norm_ext:
        norm_ext = ".jpg"
    if not norm_ext.startswith("."):
        norm_ext = f".{norm_ext}"
    if norm_ext not in (".jpg", ".jpeg", ".png"):
        norm_ext = ".jpg"
    return (
        f"{stem}_[{clean_sku}]_F{norm_ext}",
        f"{stem}_[{clean_sku}]_B{norm_ext}",
        f"{stem}_[{clean_sku}]_C.jpg",
    )


def normalize_numeric_tcdb_cid(raw_cid: str) -> str:
    """
    Extracts the canonical numeric TCDB CID from strings like '58544801',
    'TCDB58544801', or legacy '{sid}-{cid}' like '585448-58544801'.
    """
    s = str(raw_cid or "").strip()
    s = re.sub(r"^TCDB", "", s, flags=re.IGNORECASE).strip()
    if "-" in s:
        tail = s.rsplit("-", 1)[-1].strip()
        if tail.isdigit():
            return tail
    if "_" in s:
        tail = s.rsplit("_", 1)[-1].strip()
        if tail.isdigit():
            return tail
    digits = re.sub(r"[^0-9]", "", s)
    return digits or sanitize_filename_part(s) or "0"


def clean_valid_tcdb_cid(val: Any) -> str:
    """
    Returns canonical numeric TCDB Card ID digits, or `""` when empty, non-numeric, or `"0"`.
    Unlike `normalize_numeric_tcdb_cid` (which returns `"0"` for filename formatting), this
    never returns placeholder `"0"` so CID-first lookups never collide on `[TCDB0]` files.
    """
    raw = str(val or "").strip()
    if not raw:
        return ""
    norm_c = normalize_numeric_tcdb_cid(raw)
    if not norm_c or norm_c == "0" or not norm_c.isdigit():
        return ""
    try:
        if int(norm_c) <= 0:
            return ""
    except ValueError:
        return ""
    return norm_c


_TCDB_URL_CID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[TCDB(\d+)\]", re.IGNORECASE),
    re.compile(r"(?:^|[^A-Za-z0-9])TCDB(\d+)(?:[^0-9]|$)", re.IGNORECASE),
    re.compile(r"[?&](?:cid|card_?id)=(\d+)", re.IGNORECASE),
    re.compile(r"/\d+-(\d+)(?:Fr|Bk|Front|Back|F|B)?\.(?:jpe?g|png|webp)(?:[?#].*)?$", re.IGNORECASE),
    re.compile(r"[-_](\d{5,12})(?:[-_]?(?:Fr|Bk|Front|Back|F|B))?\.(?:jpe?g|png|webp)(?:[?#].*)?$", re.IGNORECASE),
    re.compile(r"/(\d{4,12})(?:[-_]?(?:Fr|Bk|Front|Back|F|B))?\.(?:jpe?g|png|webp)(?:[?#].*)?$", re.IGNORECASE),
)


def extract_checklist_row_cid(
    row_or_cid: Any = "",
    *,
    tcdb_id: Any = "",
    card_id: Any = "",
    front_url: Any = "",
    back_url: Any = "",
) -> str:
    """
    Extracts a canonical numeric TCDB Card ID (`""` if absent or `"0"`) from a checklist row
    dict/mapping or explicit column values, checking `TCDB_CID`, `TCDB_ID`, `Card_ID`, and
    numeric card ID digits embedded inside `Front_URL` / `Back_URL`.
    """
    direct_vals: list[Any] = []
    url_vals: list[Any] = []
    if isinstance(row_or_cid, Mapping):
        for k in ("TCDB_CID", "tcdb_cid", "TCDB_ID", "tcdb_id", "Card_ID", "card_id", "CID", "cid"):
            v = row_or_cid.get(k)
            if v is not None and str(v).strip():
                direct_vals.append(v)
        for k in ("Front_URL", "front_url", "Back_URL", "back_url"):
            v = row_or_cid.get(k)
            if v is not None and str(v).strip():
                url_vals.append(v)
    else:
        for v in (row_or_cid, tcdb_id, card_id):
            if v is not None and str(v).strip():
                direct_vals.append(v)
        for v in (front_url, back_url):
            if v is not None and str(v).strip():
                url_vals.append(v)

    for v in direct_vals:
        cleaned = clean_valid_tcdb_cid(v)
        if cleaned:
            return cleaned

    for u in url_vals:
        u_s = str(u or "").strip()
        if not u_s:
            continue
        for pat in _TCDB_URL_CID_PATTERNS:
            m = pat.search(u_s)
            if m:
                cleaned = clean_valid_tcdb_cid(m.group(1))
                if cleaned:
                    return cleaned
    return ""


def format_tcdb_cid_tag(cid: str) -> str:
    """Formats a TCDB card ID as `TCDB{CID}` (e.g., '58544801' -> 'TCDB58544801')."""
    clean_cid = normalize_numeric_tcdb_cid(cid)
    return f"TCDB{clean_cid}"


def build_template_image_filename(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    cid: str,
    side: str = "F",
) -> str:
    """
    Builds the unified Set Template filename matching scanned card conventions:
      [Set]_[Subset]_[#CardNumber]_[Player]_[TCDB{CID}]_{F|B}.jpg
    """
    stem = build_card_image_stem(set_name, subset_name, card_number, player_name)
    cid_tag = format_tcdb_cid_tag(cid)
    side_up = str(side or "F").strip().upper()
    side_code = "B" if side_up.startswith("B") else "F"
    return f"{stem}_[{cid_tag}]_{side_code}.jpg"


def build_template_image_filenames(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    cid: str,
) -> tuple[str, str]:
    """Returns `(front_template_filename, back_template_filename)` using the unified `TCDB{CID}` standard."""
    return (
        build_template_image_filename(set_name, subset_name, card_number, player_name, cid, side="F"),
        build_template_image_filename(set_name, subset_name, card_number, player_name, cid, side="B"),
    )


_UNIFIED_CARD_FILENAME_RE = re.compile(
    r"^\[([^\]]+)\]_\[([^\]]+)\]_\[#?([^\]]+)\]_\[([^\]]+)\]_\[([^\]]+)\]_([FBC])\.(?:jpe?g|png|webp)$",
    re.IGNORECASE,
)
_SEMI_BRACKET_CARD_FILENAME_RE = re.compile(
    r"^\[?([^\[\]]+?)\]?_\[([^\]]+)\]_\[?#?([^\]_\[]+)\]?_\[?([^\[\]]+?)\]?_\[([^\]]+)\]_([FBC])\.(?:jpe?g|png|webp)$",
    re.IGNORECASE,
)


def parse_unified_card_filename(filename: str) -> Optional[dict]:
    """
    Parses `[Set]_[Subset]_[#CardNumber]_[Player]_[ID]_{F|B|C}.jpg` (and semi-bracketed
    variants like `Set_[Subset]_[#CardNumber]_Player_[TCDB{CID}]_{F|B}.jpg`) for both
    scanned cards (`[1000001]`) and Set Library templates (`[TCDB58544801]`).
    """
    fname = Path(filename).name
    m = _UNIFIED_CARD_FILENAME_RE.match(fname) or _SEMI_BRACKET_CARD_FILENAME_RE.match(fname)
    if not m:
        return None
    s_raw, sub_raw, cn_raw, p_raw, id_raw, side_raw = m.groups()
    is_tmpl = id_raw.upper().startswith("TCDB")
    return {
        "set": s_raw.replace("_", " ").strip(),
        "subset": sub_raw.replace("_", " ").strip() or "Base",
        "subset_bracket": sub_raw,
        "card_number": cn_raw.lstrip("#").strip(),
        "player": p_raw.replace("_", " ").strip(),
        "id_tag": id_raw,
        "is_template": is_tmpl,
        "cid": clean_valid_tcdb_cid(id_raw) if is_tmpl else "",
        "sku": "" if is_tmpl else id_raw,
        "side": side_raw.upper(),
    }


def _parse_semver_sort_tuple(ver_str: str) -> tuple:
    s = str(ver_str or "").strip().lstrip("vV")
    if not s:
        return (0, 0, 0, "", 0)
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-([a-zA-Z]+)\.?(\d+)?)?", s)
    if not m:
        return (0, 0, 0, s, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), (m.group(4) or "zzz").lower(), int(m.group(5) or 0))


def _extract_version_from_file_text(file_path: Path) -> tuple[str, str]:
    if not file_path.exists():
        return "Missing", "N/A"
    try:
        head_txt = file_path.read_text(encoding="utf-8-sig", errors="replace")[:4500]
        ver_s = ""
        for pat in (
            r'^__version__\s*=\s*["\']([^"\']+)["\']',
            r'^\s*const\s+APP_VERSION\s*=\s*["\']([^"\']+)["\']',
            r'^#\s*Release:\s*v?([0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.]+)?)',
        ):
            m_ver = re.search(pat, head_txt, re.MULTILINE)
            if m_ver:
                ver_s = m_ver.group(1).strip().lstrip("vV")
                break

        upd_s = ""
        for pat_u in (
            r'^__last_updated__\s*=\s*["\']([^"\']+)["\']',
            r'^\s*const\s+LAST_UPDATED\s*=\s*["\']([^"\']+)["\']',
        ):
            m_upd = re.search(pat_u, head_txt, re.MULTILINE)
            if m_upd:
                upd_s = m_upd.group(1).strip()
                break

        return ver_s or "Unknown", upd_s or ""
    except Exception:
        return "Read Error", "N/A"


def inspect_all_module_versions(pending_updates_map: Optional[dict[str, str]] = None) -> list[dict]:
    """
    Inspects each module's TRUE individual version (based on when that specific file was last
    updated on disk / in Updates/version_registry.json) and annotates any pending module updates
    discovered by `Check for Updates`.
    """
    import json

    reg_files: dict[str, dict] = {}
    reg_hist_ver_by_file: dict[str, tuple[str, str]] = {}
    reg_path = UPDATES_DIR / "version_registry.json"
    if reg_path.exists():
        try:
            reg_data = json.loads(reg_path.read_text(encoding="utf-8-sig"))
            if isinstance(reg_data, dict):
                if isinstance(reg_data.get("files"), dict):
                    reg_files = reg_data["files"]
                for h_item in reg_data.get("version_history") or []:
                    if not isinstance(h_item, dict):
                        continue
                    h_ver = str(h_item.get("version") or "").strip().lstrip("vV")
                    h_ts = str(h_item.get("timestamp") or h_item.get("applied_at") or "").strip()
                    for f_mod in h_item.get("files_modified") or []:
                        norm_f = str(f_mod).strip().replace("\\", "/")
                        if h_ver:
                            reg_hist_ver_by_file[norm_f] = (h_ver, h_ts)
        except Exception:
            pass

    norm_pending: dict[str, str] = {}
    if isinstance(pending_updates_map, dict):
        for k_p, v_p in pending_updates_map.items():
            norm_pending[str(k_p).strip().replace("\\", "/")] = str(v_p or "").strip().lstrip("vV")

    rows = []
    for entry in EXPECTED_MODULE_REGISTRY:
        mod_key = entry["module_key"]
        rel_path = str(entry["rel_path"]).replace("\\", "/")
        expected_ver = entry["expected_version"]
        _repo_root = Path(__file__).resolve().parent.parent
        disk_path = (
            (APP_DIR / rel_path)
            if (APP_DIR / rel_path).exists()
            else ((BASE_DIR / rel_path) if (BASE_DIR / rel_path).exists() else (_repo_root / rel_path))
        )
        backup_path = BACKUP_SUBDIR / disk_path.name

        file_ver, file_declared_ts = _extract_version_from_file_text(disk_path)
        backup_ver, _ = _extract_version_from_file_text(backup_path)

        cand_vers: list[str] = []
        if file_ver not in ("Missing", "Read Error", "Unknown", ""):
            cand_vers.append(file_ver)
        rf_meta = reg_files.get(rel_path) if isinstance(reg_files, dict) else None
        if isinstance(rf_meta, dict) and rf_meta.get("version"):
            cand_vers.append(str(rf_meta["version"]).strip().lstrip("vV"))
        if rel_path in reg_hist_ver_by_file:
            cand_vers.append(reg_hist_ver_by_file[rel_path][0])

        if cand_vers:
            actual_ver = max(cand_vers, key=_parse_semver_sort_tuple)
        else:
            actual_ver = file_ver

        if disk_path.exists():
            st_info = disk_path.stat()
            disk_mtime_str = datetime.fromtimestamp(st_info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            size_kb = f"{st_info.st_size / 1024.0:.1f} KB"
        else:
            disk_mtime_str = "File Missing"
            size_kb = "0.0 KB"

        loaded_mod = sys.modules.get(mod_key)
        if loaded_mod is not None:
            loaded_ver = str(getattr(loaded_mod, "__version__", "") or actual_ver).lstrip("vV")
            loaded_ts = str(getattr(loaded_mod, "__last_updated__", "") or file_declared_ts)
        else:
            loaded_ver = actual_ver
            loaded_ts = file_declared_ts or (reg_hist_ver_by_file.get(rel_path, ("", ""))[1])

        pending_ver = norm_pending.get(rel_path, "")
        has_pending_update = bool(
            pending_ver and _parse_semver_sort_tuple(pending_ver) > _parse_semver_sort_tuple(actual_ver)
        )

        if not disk_path.exists():
            status_str = "❌ File Missing"
        elif has_pending_update:
            status_str = "🆕 Update Available"
        else:
            status_str = "🟢 Current"

        rows.append({
            "Module": rel_path,
            "Component Role": entry["role"],
            "Loaded Version": loaded_ver,
            "Disk Version": actual_ver,
            "New Version": pending_ver if has_pending_update else "",
            "Expected": expected_ver,
            "Backup Snapshot": backup_ver if backup_path.exists() else "None",
            "Release Timestamp": loaded_ts or file_declared_ts or "—",
            "Disk Last Modified": disk_mtime_str,
            "Size": size_kb,
            "Status": status_str,
        })
    return rows


def relocate_root_downloaded_files():
    root_dl = BASE_DIR / "downloaded_files"
    if root_dl.exists() and root_dl.is_dir():
        DOWNLOADED_FILES_DIR.mkdir(parents=True, exist_ok=True)
        for item in root_dl.iterdir():
            target = DOWNLOADED_FILES_DIR / item.name
            try:
                if target.exists():
                    if target.is_dir():
                        shutil.rmtree(target, ignore_errors=True)
                    else:
                        target.unlink()
                shutil.move(str(item), str(target))
            except Exception:
                pass
        shutil.rmtree(root_dl, ignore_errors=True)


_ENSURE_DIRS_LOCK = threading.Lock()
_ENSURED_DIRS_SIGS: set[tuple[str, str, str, bool]] = set()


def ensure_directories(force: bool = False):
    global _ENSURED_DIRS_SIGS
    set_lib_key = str(globals().get("SET_LIBRARY_ROOT") or globals().get("SET_LIBRARY_DIR") or "")
    cfg_sig = (
        str(globals().get("HUB_DIR") or BASE_DIR),
        set_lib_key,
        str(ARCHIVE_DIR),
        bool(is_sandbox_write_redirect_active()),
    )
    if not force:
        with _ENSURE_DIRS_LOCK:
            if cfg_sig in _ENSURED_DIRS_SIGS:
                return

    dirs_to_create = [
        CORE_DIR,
        BACKUP_SUBDIR,
        FONTS_DIR,
        DOWNLOADED_FILES_DIR,
        UPDATES_DIR,
        LOGS_ROOT_DIR,
        DAILY_LOGS_ROOT,
        REPORTS_DIR,
        INVENTORY_DIR,
        LABELS_OUTPUT_DIR,
        CHECKLIST_DIR,
        SET_CHECKLISTS_DIR,
        SALES_HUB_DIR,
        COLLECTION_DIR,
        BOOKKEEPING_DIR,
        INPUT_PATH,
        BATCHES_DIR,
        REVIEWED_CARDS_DIR,
        REFERENCE_TEMPLATES_DIR,
        ARCHIVE_DIR,
        ARCHIVE_SCAN_PATH,
        PROCESSED_ARCHIVE_DIR,
        ARCHIVE_LOGS_DIR,
        ARCHIVE_UPDATES_PACKAGES_DIR,
        ARCHIVE_UPDATES_SNAPSHOTS_DIR,
        ARCHIVE_CHECKLISTS_DIR,
    ]
    if IS_REORGANIZED_V24:
        dirs_to_create.extend([
            CACHE_DIR,
            CACHE_LIBRARY_DIR,
            CACHE_CATALOGS_DIR,
            NEURAL_MODELS_DIR,
            CACHE_CHECKLISTS_DIR,
            CACHE_CHECKPOINTS_DIR,
            CACHE_INVENTORY_DIR,
            CACHE_SALES_MARKET_DIR,
            CACHE_SYSTEM_DIR,
            CACHE_GRADING_DIAGNOSTICS_DIR,
            CACHE_GRADING_FEEDBACK_DIR,
            RUNTIME_DIR,
        ])
    else:
        dirs_to_create.extend([
            LOGS_DIR,
            SET_LIBRARY_CACHE_DIR,
            CACHE_CHECKPOINTS_DIR,
            CACHE_GRADING_DIAGNOSTICS_DIR,
            CACHE_GRADING_FEEDBACK_DIR,
        ])

    for d in dirs_to_create:
        if is_sandbox_write_redirect_active():
            try:
                p_d = Path(os.path.abspath(str(d))).resolve()
                app_res = Path(os.path.abspath(str(APP_DIR))).resolve()
                if not (p_d == app_res or _is_subpath(p_d, app_res)):
                    assert_sandbox_write_allowed(p_d)
            except Exception:
                continue
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    if not is_sandbox_write_redirect_active():
        relocate_root_downloaded_files()
    with _ENSURE_DIRS_LOCK:
        _ENSURED_DIRS_SIGS.add(cfg_sig)


# ==============================================================================
# WINDOWS-SAFE ATOMIC FILE PERSISTENCE & STALE-SAFE CROSS-PROCESS FILE LOCKS
# ==============================================================================
_LOCAL_LOCK_REGISTRY_GUARD = threading.Lock()
_LOCAL_PATH_RLOCKS: dict[str, threading.RLock] = {}
_LOCAL_LOCK_DEPTH: dict[tuple[str, int], int] = {}


_WIN32_KERNEL32_PID_CHECKER = None


def _get_win32_kernel32_pid_checker():
    global _WIN32_KERNEL32_PID_CHECKER
    if _WIN32_KERNEL32_PID_CHECKER is not None:
        return _WIN32_KERNEL32_PID_CHECKER
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_proc = k32.OpenProcess
    open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_proc.restype = wintypes.HANDLE

    get_exit = k32.GetExitCodeProcess
    get_exit.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    get_exit.restype = wintypes.BOOL

    close_handle = k32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    _WIN32_KERNEL32_PID_CHECKER = (open_proc, get_exit, close_handle, wintypes.DWORD)
    return _WIN32_KERNEL32_PID_CHECKER


def _is_lock_holder_pid_alive(pid: int) -> bool:
    try:
        pid_i = int(pid or 0)
        if pid_i <= 0:
            return False
        if os.name == "nt":
            import ctypes

            open_proc, get_exit, close_handle, dword_t = _get_win32_kernel32_pid_checker()
            h = open_proc(0x1000, False, pid_i)
            if not h:
                return ctypes.get_last_error() == 5
            try:
                code = dword_t(0)
                if get_exit(h, ctypes.byref(code)):
                    return int(code.value) == 259
                return True
            finally:
                close_handle(h)
        os.kill(pid_i, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def atomic_write_bytes(
    target_path: Path,
    writer_fn: Callable[[Path], None],
    retries: int = 8,
):
    """
    Writes `target_path` atomically via a PID+thread-qualified `.tmp` file and `os.replace()`
    with short retry backoff for Windows transient file-lock/AV contention (`WinError 5`/`WinError 32`)
    and guaranteed `.tmp` cleanup.
    """
    assert_pytest_prod_write_blocked(target_path, operation="atomic_write_bytes")
    target = assert_sandbox_write_allowed(target_path)
    parent_s = str(target.parent)
    if parent_s and not os.path.isdir(parent_s):
        target.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    backoffs = (0.005, 0.015, 0.03, 0.05, 0.08, 0.12, 0.16, 0.22)
    try:
        writer_fn(tmp_p)
        last_err: Optional[Exception] = None
        attempts = max(1, int(retries))
        for attempt in range(attempts):
            try:
                os.replace(str(tmp_p), str(target))
                return
            except (PermissionError, OSError) as exc:
                last_err = exc
                _clear_readonly_attr(target)
                if attempt + 1 < attempts:
                    time.sleep(backoffs[min(attempt, len(backoffs) - 1)])
        if last_err is not None:
            raise last_err
    finally:
        try:
            if tmp_p.exists():
                tmp_p.unlink()
        except Exception:
            pass


def atomic_write_text(
    target_path: Path,
    text: str,
    encoding: str = "utf-8",
    retries: int = 5,
):
    """Windows-safe atomic text/JSON writer backed by `atomic_write_bytes()`."""
    atomic_write_bytes(
        target_path,
        lambda tmp_p: tmp_p.write_text(text, encoding=encoding),
        retries=retries,
    )


def _is_same_volume(src_path: Path, dst_path: Path) -> bool:
    """Returns True when `src_path` and `dst_path` reside on the same drive/filesystem."""
    try:
        if os.name == "nt":
            s_drv = os.path.splitdrive(os.path.abspath(str(src_path)))[0].lower()
            d_drv = os.path.splitdrive(os.path.abspath(str(dst_path)))[0].lower()
            if s_drv and d_drv:
                return s_drv == d_drv
        s_dev = os.stat(str(src_path)).st_dev
        d_probe = dst_path if dst_path.exists() else dst_path.parent
        while not d_probe.exists() and d_probe.parent != d_probe:
            d_probe = d_probe.parent
        return s_dev == os.stat(str(d_probe)).st_dev
    except Exception:
        return False


def _compute_collision_safe_sibling(dst_path: Path, is_file: bool = False) -> Path:
    """Computes a non-colliding sibling `<dst>_YYYYMMDD_HHMMSS[_N]` when `dst_path` exists."""
    if not dst_path.exists():
        return dst_path
    ts_suf = datetime.now().strftime("%Y%m%d_%H%M%S")
    if is_file and dst_path.suffix:
        stem = dst_path.stem
        suf = dst_path.suffix
        cand = dst_path.parent / f"{stem}_{ts_suf}{suf}"
        idx = 1
        while cand.exists():
            cand = dst_path.parent / f"{stem}_{ts_suf}_{idx}{suf}"
            idx += 1
        return cand
    cand = dst_path.parent / f"{dst_path.name}_{ts_suf}"
    idx = 1
    while cand.exists():
        cand = dst_path.parent / f"{dst_path.name}_{ts_suf}_{idx}"
        idx += 1
    return cand


def _verify_copied_tree_sizes(src_dir: Path, dst_dir: Path) -> tuple[bool, str]:
    """Verifies every file under `src_dir` exists under `dst_dir` with matching byte size."""
    try:
        for item in src_dir.rglob("*"):
            if not item.is_file():
                continue
            rel = item.relative_to(src_dir)
            dst_item = dst_dir / rel
            if not dst_item.is_file():
                return False, f"Missing archived file: {rel}"
            if dst_item.stat().st_size != item.stat().st_size:
                return False, f"Size mismatch on archived file: {rel}"
        return True, ""
    except Exception as exc:
        return False, f"Verification error: {exc}"


def _clear_readonly_attr(p: Path) -> None:
    try:
        if p.exists():
            os.chmod(str(p), stat.S_IWRITE)
    except Exception:
        pass


def case_safe_rename_path(src: Path | str, dst: Path | str) -> bool:
    """
    Renames `src` -> `dst` safely on both POSIX and Windows NTFS, including case-only
    renames (`foo.jpg` -> `Foo.jpg` or `set_a` -> `Set_A`) via a 2-step unique temp rename.
    Returns True if `dst` exists with the requested exact name after the operation.
    """
    src_p = assert_sandbox_write_allowed(src)
    dst_p = assert_sandbox_write_allowed(dst)
    if not src_p.exists():
        return False
    try:
        same_parent = src_p.parent.resolve() == dst_p.parent.resolve()
    except Exception:
        same_parent = str(src_p.parent).lower() == str(dst_p.parent).lower()

    if same_parent and src_p.name == dst_p.name:
        return True

    is_nt_case_only = (
        os.name == "nt"
        and same_parent
        and src_p.name.lower() == dst_p.name.lower()
        and src_p.name != dst_p.name
    )
    if is_nt_case_only:
        tmp_p = src_p.with_name(f"{src_p.name}.__case_{uuid.uuid4().hex[:8]}.tmp")
        os.replace(str(src_p), str(tmp_p))
        os.replace(str(tmp_p), str(dst_p))
        try:
            with os.scandir(dst_p.parent) as it:
                return any(ent.name == dst_p.name for ent in it)
        except OSError:
            return dst_p.exists()

    dst_p.parent.mkdir(parents=True, exist_ok=True)
    os.replace(str(src_p), str(dst_p))
    return dst_p.exists()


def fast_atomic_move_dir_or_file(
    src: Path | str,
    dst: Path | str,
    *,
    merge_if_exists: bool = False,
    collision_safe_rename: bool = False,
    retries: int = 3,
) -> tuple[bool, Optional[Path], str]:
    """
    Fast same-volume atomic move using `os.replace()` first (O(1) NTFS directory pointer
    rename in <5ms for 650+ card folders on `D:`), falling back to verified copy-delete
    ONLY across different volumes (`EXDEV` / `WinError 17`) or when merging existing dirs.
    Returns `(ok, final_dst_path, warning_or_error)`.
    """
    src_p = assert_sandbox_write_allowed(src)
    dst_p = assert_sandbox_write_allowed(dst)
    if not src_p.exists():
        return False, None, f"Source path does not exist: {src_p}"

    src_is_file = src_p.is_file()
    src_is_dir = src_p.is_dir()

    try:
        if src_p.resolve() == dst_p.resolve():
            if os.name == "nt" and src_p.name != dst_p.name and src_p.parent.resolve() == dst_p.parent.resolve():
                if case_safe_rename_path(src_p, dst_p):
                    return True, dst_p, ""
            elif src_p.name == dst_p.name:
                return True, dst_p, ""
    except Exception:
        pass

    try:
        dst_p.parent.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return False, None, f"Could not create destination parent for '{src_p.name}': {exc}"

    final_dst = _compute_collision_safe_sibling(dst_p, is_file=src_is_file) if collision_safe_rename else dst_p
    attempts = max(1, int(retries))

    # 1. Fast same-volume O(1) rename via os.replace FIRST
    same_vol = _is_same_volume(src_p, final_dst)
    is_nt_case_only = False
    if os.name == "nt":
        try:
            is_nt_case_only = (
                src_p.parent.resolve() == final_dst.parent.resolve()
                and src_p.name.lower() == final_dst.name.lower()
                and src_p.name != final_dst.name
            )
        except Exception:
            is_nt_case_only = False
    if is_nt_case_only:
        try:
            if case_safe_rename_path(src_p, final_dst):
                return True, final_dst, ""
        except OSError as exc:
            return False, final_dst, str(exc)

    can_direct_replace = same_vol and (
        not final_dst.exists() or (src_is_file and not final_dst.is_dir())
    )
    if can_direct_replace:
        last_err: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                os.replace(str(src_p), str(final_dst))
                if final_dst.exists() and not src_p.exists():
                    return True, final_dst, ""
            except OSError as exc:
                last_err = exc
                if getattr(exc, "errno", None) == errno.EXDEV or getattr(exc, "winerror", None) == 17:
                    break
                _clear_readonly_attr(src_p)
                if src_is_file and final_dst.is_file():
                    _clear_readonly_attr(final_dst)
                if attempt == 0:
                    gc.collect()
                if attempt + 1 < attempts:
                    time.sleep(0.1 * (attempt + 1))
        # If same-volume os.replace failed due to non-EXDEV lock and src is a dir with existing dst, fall through carefully

    # 2. Directory merge when destination already exists and merge_if_exists=True
    if src_is_dir and final_dst.exists():
        if not final_dst.is_dir():
            return False, final_dst, f"Destination exists and is not a directory: {final_dst}"
        if not merge_if_exists:
            return False, final_dst, f"Destination directory already exists: {final_dst}"

        merge_errors: list[str] = []
        try:
            for child in list(src_p.iterdir()):
                child_dst = final_dst / child.name
                ok_c, _, err_c = fast_atomic_move_dir_or_file(
                    child,
                    child_dst,
                    merge_if_exists=True,
                    collision_safe_rename=False,
                    retries=attempts,
                )
                if not ok_c and err_c:
                    merge_errors.append(err_c)
        except Exception as exc:
            merge_errors.append(str(exc))

        if merge_errors:
            return False, final_dst, "; ".join(merge_errors[:5])

        def _on_rm_err(func, p, _exc):
            try:
                os.chmod(p, stat.S_IWRITE)
                func(p)
            except Exception:
                pass

        for attempt in range(attempts):
            try:
                if not src_p.exists():
                    return True, final_dst, ""
                _clear_readonly_attr(src_p)
                shutil.rmtree(str(src_p), onexc=_on_rm_err)
                if not src_p.exists():
                    return True, final_dst, ""
            except Exception as exc:
                if attempt == 0:
                    gc.collect()
                if attempt + 1 < attempts:
                    time.sleep(0.1 * (attempt + 1))
                else:
                    return False, final_dst, f"Merged contents into '{final_dst}', but failed removing '{src_p}': {exc}"
        return True, final_dst, ""

    # 3. Cross-volume / fallback for single file
    if src_is_file:
        if final_dst.is_dir():
            return False, final_dst, f"Destination is a directory: {final_dst}"
        _clear_readonly_attr(src_p)
        if final_dst.exists():
            _clear_readonly_attr(final_dst)
        for attempt in range(attempts):
            try:
                if final_dst.exists():
                    final_dst.unlink()
                shutil.move(str(src_p), str(final_dst))
                if final_dst.is_file() and not src_p.exists():
                    return True, final_dst, ""
            except Exception:
                if attempt == 0:
                    gc.collect()
                if attempt + 1 < attempts:
                    time.sleep(0.12 * (attempt + 1))
        # Final verified copy2 + unlink fallback
        tmp_dst = final_dst.with_name(f"{final_dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            src_size = src_p.stat().st_size
            shutil.copy2(str(src_p), str(tmp_dst))
            if tmp_dst.stat().st_size != src_size:
                return False, final_dst, f"Size mismatch copying '{src_p.name}' to '{final_dst}'"
            os.replace(str(tmp_dst), str(final_dst))
        except Exception as exc:
            return False, final_dst, f"Could not move file '{src_p}' -> '{final_dst}': {exc}"
        finally:
            try:
                if tmp_dst.exists():
                    tmp_dst.unlink()
            except Exception:
                pass
        for _ in range(attempts):
            try:
                _clear_readonly_attr(src_p)
                src_p.unlink()
                return True, final_dst, ""
            except Exception:
                gc.collect()
                time.sleep(0.1)
        return (not src_p.exists()), final_dst, ("" if not src_p.exists() else f"Copied '{src_p}' to '{final_dst}', but could not delete source")

    # 4. Cross-volume / fallback for directory (verified copytree -> rmtree)
    if src_is_dir:
        try:
            if collision_safe_rename:
                final_dst = _compute_collision_safe_sibling(dst_p, is_file=False)
            shutil.copytree(str(src_p), str(final_dst), copy_function=shutil.copy2, dirs_exist_ok=False)
        except Exception as exc:
            return False, None, f"Failed copying '{src_p.name}' to '{final_dst}': {exc}"

        ok_ver, ver_err = _verify_copied_tree_sizes(src_p, final_dst)
        if not ok_ver:
            return False, final_dst, f"Archive copy verification failed for '{src_p.name}': {ver_err}"

        last_rm_err: Optional[Exception] = None

        def _on_rm_error(func, p, _exc):
            try:
                os.chmod(p, stat.S_IWRITE)
                func(p)
            except Exception:
                pass

        for attempt in range(attempts):
            try:
                _clear_readonly_attr(src_p)
                shutil.rmtree(str(src_p), onexc=_on_rm_error)
                if not src_p.exists():
                    return True, final_dst, ""
            except Exception as rm_exc:
                last_rm_err = rm_exc
                gc.collect()
                if attempt + 1 < attempts:
                    time.sleep(0.15 * (attempt + 1))

        if not src_p.exists():
            return True, final_dst, ""

        warn_msg = (
            f"Archived copy verified at '{final_dst}', but could not remove source folder '{src_p}'"
            + (f": {last_rm_err}" if last_rm_err else " (files may still be open/locked)")
        )
        return False, final_dst, warn_msg

    return False, None, f"Unsupported source path type: {src_p}"


@contextlib.contextmanager
def interprocess_file_lock(
    lock_path: Path,
    timeout: float = 20.0,
    stale_seconds: float = 30.0,
):
    """
    Re-entrant, stale-safe cross-process & multi-thread file lock using atomic `O_CREAT|O_EXCL`.
    Automatically recovers stale locks left by crashed/force-killed workers (dead PID or age > `stale_seconds`).
    """
    lp = assert_sandbox_write_allowed(lock_path)
    lp_parent_s = str(lp.parent)
    if lp_parent_s and not os.path.isdir(lp_parent_s):
        lp.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(os.path.abspath(str(lp)))
    tid = threading.get_ident()

    with _LOCAL_LOCK_REGISTRY_GUARD:
        local_rlock = _LOCAL_PATH_RLOCKS.get(key)
        if local_rlock is None:
            local_rlock = threading.RLock()
            _LOCAL_PATH_RLOCKS[key] = local_rlock

    local_rlock.acquire()
    depth_key = (key, tid)
    prev_depth = _LOCAL_LOCK_DEPTH.get(depth_key, 0)
    if prev_depth > 0:
        _LOCAL_LOCK_DEPTH[depth_key] = prev_depth + 1
        try:
            yield
        finally:
            _LOCAL_LOCK_DEPTH[depth_key] = prev_depth
            local_rlock.release()
        return

    acquired_os_lock = False
    deadline = time.time() + max(0.05, float(timeout))
    token = f"{os.getpid()}|{tid}|{time.time():.6f}"
    try:
        while True:
            try:
                fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, token.encode("utf-8"))
                finally:
                    os.close(fd)
                acquired_os_lock = True
                break
            except (FileExistsError, PermissionError):
                now_t = time.time()
                should_break = False
                try:
                    st = lp.stat()
                    raw_meta = lp.read_text(encoding="utf-8", errors="ignore").strip()
                    parts = raw_meta.split("|")
                    holder_pid = int(parts[0]) if (parts and parts[0].isdigit()) else 0
                    if holder_pid > 0:
                        if holder_pid != os.getpid() and not _is_lock_holder_pid_alive(holder_pid):
                            should_break = True
                    elif (now_t - st.st_mtime) > float(stale_seconds):
                        should_break = True
                except FileNotFoundError:
                    continue
                except Exception:
                    pass

                if should_break:
                    try:
                        lp.unlink()
                    except Exception:
                        pass
                    continue

                if now_t >= deadline:
                    raise TimeoutError(
                        f"Timed out after {float(timeout):.2f}s waiting for interprocess file lock: {lp}"
                    )
                time.sleep(0.015)

        _LOCAL_LOCK_DEPTH[depth_key] = 1
        yield
    finally:
        _LOCAL_LOCK_DEPTH.pop(depth_key, None)
        if acquired_os_lock:
            for _rel_attempt in range(25):
                try:
                    if not lp.exists():
                        break
                    cur_tok = lp.read_text(encoding="utf-8", errors="ignore").strip()
                    if cur_tok == token:
                        lp.unlink()
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    time.sleep(0.01)
                except Exception:
                    break
        local_rlock.release()


_ALLOWED_PROXY_SCHEMES = ("http", "https", "socks4", "socks5", "socks5h")


def normalize_proxy_pool(raw) -> list[str]:
    """
    Normalizes a list/tuple or newline-separated string of proxy URLs into a
    deduplicated list of valid `http://`, `https://`, or `socks*://` URLs.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        items = raw.splitlines()
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        return []

    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s or s.startswith("#"):
            continue
        if "://" not in s:
            s = f"http://{s}"
        parsed = urlparse(s)
        if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname:
            continue
        if s not in seen:
            seen.add(s)
            cleaned.append(s)
    return cleaned


def format_proxy_host_port(proxy_url: str) -> str:
    """Returns `host:port` (or `host`) from a proxy URL without exposing credentials."""
    s = str(proxy_url or "").strip()
    if not s:
        return ""
    parsed = urlparse(s if "://" in s else f"http://{s}")
    host = parsed.hostname or s
    if parsed.port:
        return f"{host}:{parsed.port}"
    return host


def load_scraper_settings(settings_file: Optional[Path] = None) -> dict:
    """Loads persisted scraper settings (`scraper_proxy_pool`) with safe defaults and Sandbox read-through."""
    sb_active = is_sandbox_write_redirect_active()
    if settings_file is not None:
        explicit_p = Path(settings_file)
        if sb_active:
            sb_p = resolve_sandbox_write_path(explicit_p)
            prod_p = explicit_p if sb_p != explicit_p else get_prod_fallback_path(explicit_p)
        else:
            sb_p = explicit_p
            prod_p = None
    else:
        base_p = Path(SCRAPER_SETTINGS_FILE)
        if sb_active:
            sb_p = resolve_sandbox_write_path(base_p)
            prod_p = get_prod_fallback_path(sb_p, const_name="SCRAPER_SETTINGS_FILE")
        else:
            sb_p = base_p
            prod_p = None

    out = dict(DEFAULT_SCRAPER_SETTINGS)
    out["scraper_proxy_pool"] = []
    sb_data: dict = {}
    if sb_p.is_file():
        try:
            raw = json.loads(sb_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                sb_data = raw
                out.update(raw)
        except Exception:
            pass
    sb_pool = normalize_proxy_pool(sb_data.get("scraper_proxy_pool"))

    if sb_active and prod_p is not None and prod_p != sb_p and prod_p.is_file():
        if (not sb_p.is_file()) or (not sb_pool):
            try:
                prod_raw = json.loads(prod_p.read_text(encoding="utf-8-sig"))
                if isinstance(prod_raw, dict):
                    if not sb_p.is_file():
                        out.update(prod_raw)
                    else:
                        prod_pool = normalize_proxy_pool(prod_raw.get("scraper_proxy_pool"))
                        if prod_pool:
                            out["scraper_proxy_pool"] = prod_pool
                        if "include_direct_in_rotation" not in sb_data and "include_direct_in_rotation" in prod_raw:
                            out["include_direct_in_rotation"] = prod_raw["include_direct_in_rotation"]
            except Exception:
                pass

    out["scraper_proxy_pool"] = normalize_proxy_pool(out.get("scraper_proxy_pool"))
    return out


def save_scraper_settings(payload: dict, settings_file: Optional[Path] = None) -> dict:
    """Normalizes and atomically persists scraper settings to JSON (routed to Sandbox_Data in sandbox mode)."""
    raw_target = Path(settings_file) if settings_file is not None else Path(SCRAPER_SETTINGS_FILE)
    target = resolve_sandbox_write_path(raw_target)
    current = load_scraper_settings(settings_file=target)
    if isinstance(payload, dict):
        if "scraper_proxy_pool" in payload:
            current["scraper_proxy_pool"] = normalize_proxy_pool(payload.get("scraper_proxy_pool"))
        if "include_direct_in_rotation" in payload:
            current["include_direct_in_rotation"] = bool(payload.get("include_direct_in_rotation"))
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, json.dumps(current, indent=2))
    return current


# ==============================================================================
# BRAND / MANUFACTURER NORMALIZATION & DISPLAY FORMATTING
# ==============================================================================
BRAND_NORMALIZATION_RULES: tuple[tuple[str, str], ...] = (
    # Priority 1: Distinct Product Lines / Sub-Brands (resolve to actual brand/line before parent company)
    (r"\b(?:Donruss\s+)?Optic\b", "Optic"),
    (r"\bPrizm\b", "Prizm"),
    (r"\bSelect\b", "Select"),
    (r"\bMosaic\b", "Mosaic"),
    (r"\bDonruss\b", "Donruss"),
    (r"\bContenders\b", "Contenders"),
    (r"\bChronicles\b", "Chronicles"),
    (r"\bNational\s+Treasures\b", "National Treasures"),
    (r"\bImmaculate\b", "Immaculate"),
    (r"\bFlawless\b", "Flawless"),
    (r"\bSpectra\b", "Spectra"),
    (r"\bObsidian\b", "Obsidian"),
    (r"\bOrigins\b", "Origins"),
    (r"\bPhoenix\b", "Phoenix"),
    (r"\bCertified\b", "Certified"),
    (r"\bAbsolute\b", "Absolute"),
    (r"\bPrestige\b", "Prestige"),
    (r"\bIllusions\b", "Illusions"),
    (r"\b(?:NBA\s+)?Hoops\b", "Hoops"),
    (r"\bBowman\b", "Bowman"),
    (r"\bFinest\b", "Finest"),
    (r"\bO-Pee-Chee\b|\bOPC\b", "O-Pee-Chee"),
    (r"\bSkyBox\b|\bMetal\s+Universe\b", "SkyBox"),
    (r"\bFleer\b", "Fleer"),
    (r"\bScore\b", "Score"),
    # Priority 2: Explicit Manufacturers / Publishers
    (r"\bTopps\b|\bBazooka\b|\bMerlin\b|\bMatch\s+Attax\b|\bTurbo\s+Attax\b", "Topps"),
    (r"\bPanini\b", "Panini"),
    (r"\bUpper\s+Deck\b|\bUD\s+(?:Choice|Reserve|Authentics|Icons|Premier|Black|Ice)\b", "Upper Deck"),
    (r"\bLeaf\b", "Leaf"),
    (r"\bWild\s+Card\b", "Wild Card"),
    (r"\bONIT\b", "ONIT Athlete"),
    (r"\bSage\b", "Sage"),
    (r"\bPress\s+Pass\b", "Press Pass"),
    (r"\bTriStar\b|\bTri-Star\b", "TriStar"),
    (r"\bOnyx\b", "Onyx"),
    (r"\bHistoric\s+Autographs\b", "Historic Autographs"),
    (r"\bJersey\s+Fusion\b", "Jersey Fusion"),
    (r"\bSuper\s+Break\b", "Super Break"),
    (r"\bKeepsake\b", "Keepsake"),
    (r"\bFutera\b", "Futera"),
    (r"\bParkside\b", "Parkside"),
    (r"\bSportkings\b", "Sportkings"),
    (r"\bPro\s+Set\b", "Pro Set"),
    (r"\bPacific\b", "Pacific"),
    (r"\bPinnacle\b", "Pinnacle"),
    (r"\bPlayoff\b", "Playoff"),
    (r"\bClassic\b", "Classic"),
    (r"\bCollector'?s\s+Edge\b", "Collector's Edge"),
    (r"\bAction\s+Packed\b", "Action Packed"),
    (r"\bParkhurst\b", "Parkhurst"),
    (r"\bIn\s+The\s+Game\b|\bITG\b", "In The Game"),
    (r"\bPresident'?s\s+Choice\b", "President's Choice"),
    (r"\bRittenhouse\b", "Rittenhouse"),
    (r"\bCryptozoic\b", "Cryptozoic"),
    (r"\bChampions\s+Deck\b", "Champions Deck"),
    (r"\bFanatics\b", "Fanatics"),
    (r"\bPieces\s+of\s+the\s+Past\b", "Pieces of the Past"),
    (r"\bChoice\s+Marketing\b|\bGrandstand\b|\bMulti-Ad\b|\bTeam\s+Best\b|\bJust\s+Minors\b", "Minor League / Regional"),
    # Priority 3: Remaining Manufacturer-Only Sub-Brands
    (
        r"\b(Playbook|Noir|Court\s+Kings|Revolution|Crown\s+Royale|Photogenic|Recon|Eminence|"
        r"One\s+and\s+One|Zenith|Rookies\s*&\s*Stars|Gold\s+Standard|Limited|Encased|Impeccable|"
        r"Plates\s*&\s*Patches|Adrenalyn|Panini\s+Instant)\b",
        "Panini",
    ),
    (
        r"\b(SP\s+Authentic|SP\s+Game\s+Used|SP\s+Signature|SPx|Artifacts|Allure|The\s+Cup|Stature|"
        r"Synergy|Black\s+Diamond|Goodwin\s+Champions|Exquisite|Credentials|Trilogy|Clear\s+Cut|"
        r"Engrained|Tim\s+Hortons)\b",
        "Upper Deck",
    ),
    (
        r"\b(Allen\s*&\s*Ginter|Stadium\s+Club|Gypsy\s+Queen|Triple\s+Threads|Museum\s+Collection|"
        r"Tier\s+One|Definitive|Dynasty|Luminaries|Transcendent|Big\s+League|Opening\s+Day|"
        r"Pro\s+Debut|Cosmic\s+Chrome|Logofractor|Eccellenza|Lights\s+Out|Resurgence|Inception|"
        r"Tribute|Pristine|Heritage|Archives|Gallery)\b",
        "Topps",
    ),
)


_COMPILED_BRAND_NORMALIZATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pat, re.IGNORECASE), brand_name) for pat, brand_name in BRAND_NORMALIZATION_RULES
)


def normalize_brand_name(set_title: str, url: str = "", existing_mfg: str = "", category: str = "") -> str:
    """
    Resolves brand/manufacturer consistently from set title & URL using config-driven
    priority rules so sub-brands (Donruss, Optic, Prizm, Select, Bowman, Finest, etc.)
    map to their actual brand line rather than being flattened into parent companies.
    """
    combined = f"{set_title} {url}".replace("_", " ").replace("-", " ")
    for pat_re, brand_name in _COMPILED_BRAND_NORMALIZATION_RULES:
        if pat_re.search(combined):
            return brand_name
    ex_clean = str(existing_mfg or "").strip()
    if ex_clean and ex_clean.lower() not in ("topps", "panini", "unknown", "none", "nan"):
        return ex_clean
    cat_low = str(category or "").lower()
    if any(k in cat_low for k in ("college", "team issue", "stadium giveaway", "sga", "promo")) or any(
        k in combined.lower() for k in ("sga", "juco", "world series", "community college")
    ):
        return "Team / School Issue"
    return "Other"


def format_display_set_name(raw_name: str) -> str:
    """Masks underscores as normal spaces for UI display without mutating stored folder/CSV keys."""
    return re.sub(r"\s+", " ", str(raw_name or "").replace("_", " ")).strip()


# ==============================================================================
# SANDBOX PATH REDIRECTION (v0.29.0-beta.9, contract C3)
# ------------------------------------------------------------------------------
# When `get_app_mode() == "sandbox"` at import time, every user-data / cache /
# collection / archive path constant defined above is re-bound under
# `<BASE_DIR>/Sandbox_Data/...` so the sandboxed process can never mutate live
# `Data\`, `_My_Collection\`, `Unprocessed_Cards\` or the archive.
# Shared read-mostly assets stay live: `Cache/Library` (models, catalogs, feature
# caches), `Reference_Library`, `Logs`, `Updates`, app code. Path constants bind
# at import, so toggling the mode requires a restart (`restart_required: true`).
# ==============================================================================
_SANDBOX_EXCLUDED_NAMES = frozenset({
    "APP_MODE_FILE",
    "SANDBOX_DATA_DIR",
    "BASE_DIR",
    "APP_DIR",
    "PROD_APP_DIR",
    "DEV_SANDBOX_APP_DIR",
    "CORE_DIR",
    "TOOLS_DIR",
    "RUNTIME_DIR",
    "BACKUP_SUBDIR",
    "FONTS_DIR",
    "DOWNLOADED_FILES_DIR",
    "UPDATES_DIR",
    "LOGS_ROOT_DIR",
    "DAILY_LOGS_ROOT",
    "REPORTS_DIR",
    "TABULAS_VENV_PYTHON",
    "LEGACY_ARCHIVE_DIR_DEFAULT",
    "LEGACY_SET_TEMPLATES_DIR",
    "SET_LIBRARY_ROOT",
    "REFERENCE_TEMPLATES_DIR",
    "CACHE_LIBRARY_DIR",
    "SET_LIBRARY_CACHE_DIR",
    "CACHE_CATALOGS_DIR",
    "NEURAL_MODELS_DIR",
    "NEURAL_EMBEDDINGS_CACHE_FILE",
    "FEATURE_CACHE_FILE",
    "DEAD_BACKS_CACHE_PATH",
    "DEAD_FRONTS_CACHE_PATH",
})

# Heavy reference assets read directly from Prod (read-only) in Hybrid Dev/Sandbox overlay mode
_DEV_SANDBOX_READONLY_PROD_NAMES = frozenset({
    "CHECKLIST_PATH",
    "SET_CHECKLISTS_DIR",
    "MASTER_DIRECTORY_CSV_FILE",
    "REFERENCE_TEMPLATES_DIR",
    "SET_LIBRARY_DIR",
})


def _build_sandbox_root_map(sandbox_root: Optional[Path] = None) -> list[tuple[Path, Path]]:
    """Ordered (live_root -> sandbox_root) prefix map; most specific roots first."""
    sb = Path(sandbox_root) if sandbox_root is not None else _resolve_sandbox_data_dir()

    def _dedup_paths(cands: tuple[Any, ...]) -> list[Path]:
        out: list[Path] = []
        for c in cands:
            if c is None:
                continue
            cp = Path(c)
            if cp not in out:
                out.append(cp)
        return out

    base_roots = _dedup_paths((_INITIAL_BASE_DIR, BASE_DIR, get_live_base_dir()))
    sl_roots = _dedup_paths((_INITIAL_SET_LIBRARY_ROOT, SET_LIBRARY_ROOT, get_live_set_library_root()))
    arc_roots = _dedup_paths((_INITIAL_ARCHIVE_DIR, ARCHIVE_DIR, get_live_archive_dir()))

    pairs: list[tuple[Path, Path]] = []
    for base in base_roots:
        pairs.extend([
            (base / "Data", sb / "Data"),
            (base / "Cache" / "Checklists", sb / "Cache" / "Checklists"),
            (base / "Cache" / "Inventory", sb / "Cache" / "Inventory"),
            (base / "Cache" / "Sales_and_Market", sb / "Cache" / "Sales_and_Market"),
            (base / "Cache" / "Market", sb / "Cache" / "Market"),
            (base / "Cache" / "System", sb / "Cache" / "System"),
            (base / "Cache" / "Grading_Diagnostics", sb / "Cache" / "Grading_Diagnostics"),
            (base / "Cache" / "Grading_Feedback", sb / "Cache" / "Grading_Feedback"),
            (base / "Cache" / "Library", sb / "Cache" / "Library"),
            (base / "Cache", sb / "Cache"),
            (base / "Updates", sb / "Updates"),
            (base / "Logs", sb / "Logs"),
            (base / "Inventory", sb / "Inventory"),
            (base / "Checklists", sb / "Checklists"),
            (base / "Incoming_Scans", sb / "Unprocessed_Cards" / "Incoming_Scans"),
            (base / "Raw_Scans", sb / "Raw_Scans"),
            (base / "_Cards", sb / "_My_Collection"),
        ])
    for sl_root in sl_roots:
        pairs.extend([
            (sl_root / "_My_Collection", sb / "_My_Collection"),
            (sl_root / "Unprocessed_Cards", sb / "Unprocessed_Cards"),
            (sl_root / "Reference_Library", sb / "Reference_Library"),
        ])
    for arc_root in arc_roots:
        pairs.append((arc_root, sb / "Archive"))
    return pairs


def sandbox_equivalent_path(live_path: Path | str, sandbox_root: Optional[Path] = None) -> Optional[Path]:
    """Maps a live path into its `Sandbox_Data` equivalent, or None when it is shared/unmapped."""
    raw_p = Path(live_path)
    try:
        p = Path(os.path.abspath(str(raw_p))).resolve()
    except Exception:
        p = Path(os.path.abspath(str(raw_p)))
    for live_root, sb_root in _build_sandbox_root_map(sandbox_root):
        try:
            lr_norm = Path(os.path.abspath(str(live_root))).resolve()
        except Exception:
            lr_norm = Path(os.path.abspath(str(live_root)))
        try:
            rel = p.relative_to(lr_norm)
        except ValueError:
            continue
        return sb_root / rel
    return None


def get_prod_fallback_path(target_path: Path | str, *, const_name: str = "") -> Optional[Path]:
    """
    When sandbox write redirection is active, returns the read-only Prod equivalent
    for `target_path` (e.g. `Sandbox_Data/Data/updater_config.json` -> `Data/updater_config.json`),
    or `None` outside sandbox mode or across temp-test isolation boundaries.
    """
    if not is_sandbox_write_redirect_active():
        return None
    p = Path(target_path)
    live_base = get_live_base_dir()
    if _is_temp_override_path(p) and not _is_temp_override_path(live_base):
        return None
    sb_root = _resolve_sandbox_data_dir()
    try:
        p_res = Path(os.path.abspath(str(p))).resolve()
    except Exception:
        p_res = Path(os.path.abspath(str(p)))
    try:
        sb_res = Path(os.path.abspath(str(sb_root))).resolve()
    except Exception:
        sb_res = Path(os.path.abspath(str(sb_root)))
    if _is_subpath(p_res, sb_res):
        rel = p_res.relative_to(sb_res)
        return live_base / rel
    if const_name and const_name in LIVE_PATH_CONSTANTS:
        try:
            if live_base.resolve() == Path(_INITIAL_BASE_DIR).resolve():
                return Path(LIVE_PATH_CONSTANTS[const_name])
        except Exception:
            if live_base == _INITIAL_BASE_DIR:
                return Path(LIVE_PATH_CONSTANTS[const_name])
    sb_mapped = resolve_sandbox_write_path(p)
    if sb_mapped != p:
        return p
    return None


def _snapshot_live_path_constants() -> dict[str, Path]:
    snap: dict[str, Path] = {}
    for k, v in list(globals().items()):
        if k.startswith("_") or not k.isupper() or not isinstance(v, Path):
            continue
        snap[k] = v
    return snap


LIVE_PATH_CONSTANTS: dict[str, Path] = _snapshot_live_path_constants()
LIVE_PROD_REVIEWED_CARDS_DIR: Optional[Path] = LIVE_PATH_CONSTANTS.get("REVIEWED_CARDS_DIR")
LIVE_PROD_INVENTORY_FILE: Optional[Path] = LIVE_PATH_CONSTANTS.get("INVENTORY_FILE")
LIVE_PROD_BATCHES_DIR: Optional[Path] = LIVE_PATH_CONSTANTS.get("BATCHES_DIR")
SANDBOX_ACTIVE_AT_IMPORT: bool = False
SANDBOX_REDIRECTED_CONSTANTS: list[str] = []


def _apply_sandbox_path_redirection() -> list[str]:
    """Re-binds module-level path constants into `Sandbox_Data` (idempotent; import-time only)."""
    changed: list[str] = []
    g = globals()
    overlay = is_dev_sandbox_overlay()
    excluded = _SANDBOX_EXCLUDED_NAMES | (_DEV_SANDBOX_READONLY_PROD_NAMES if overlay else frozenset())
    if overlay:
        excluded = excluded - frozenset({"LOGS_ROOT_DIR", "DAILY_LOGS_ROOT", "REPORTS_DIR"})
    for name, live_p in LIVE_PATH_CONSTANTS.items():
        if name in excluded:
            continue
        sb_p = sandbox_equivalent_path(live_p)
        if sb_p is not None and g.get(name) != sb_p:
            g[name] = sb_p
            changed.append(name)
    if "DAILY_LOGS_ROOT" in changed or overlay or is_sandbox_write_redirect_active():
        eff_dl = Path(g.get("DAILY_LOGS_ROOT") or DAILY_LOGS_ROOT)
        g["LEGACY_DAILY_LOGS_ROOTS"] = [eff_dl / "Logs"]
    return changed


def get_sandbox_checklist_overlay_path(sandbox_root: Optional[Path] = None) -> Path:
    """Returns `<Sandbox_Data>/Data/Checklists_and_Resources/Sandbox_Checklist_Overlay.csv`."""
    return _resolve_sandbox_data_dir(sandbox_root) / "Data" / "Checklists_and_Resources" / "Sandbox_Checklist_Overlay.csv"


def get_sandbox_directory_overlay_path(sandbox_root: Optional[Path] = None) -> Path:
    """Returns `<Sandbox_Data>/Data/Checklists_and_Resources/Sandbox_TCDB_Set_Directory_Overlay.csv`."""
    return _resolve_sandbox_data_dir(sandbox_root) / "Data" / "Checklists_and_Resources" / "Sandbox_TCDB_Set_Directory_Overlay.csv"


def get_set_checklists_read_dirs(sandbox_root: Optional[Path] = None) -> list[Path]:
    """
    Returns ordered directories to search for per-set checklist CSVs.
    In sandbox mode: `[Sandbox Set_Checklists, Prod Set_Checklists]` (deduplicated).
    """
    cur_d = Path(globals().get("SET_CHECKLISTS_DIR") or SET_CHECKLISTS_DIR)
    if not is_sandbox_write_redirect_active():
        return [cur_d]
    sb_d = resolve_sandbox_write_path(cur_d, sandbox_root=sandbox_root)
    prod_d = get_prod_fallback_path(sb_d, const_name="SET_CHECKLISTS_DIR")
    out: list[Path] = []
    for cand in (sb_d, cur_d, prod_d):
        if cand is not None and cand not in out:
            out.append(cand)
    return out


def get_reference_templates_read_dirs(sandbox_root: Optional[Path] = None) -> list[Path]:
    """
    Returns ordered directories to search for Reference_Library templates.
    In sandbox mode: `[Sandbox Reference_Library, Prod Reference_Library]` (deduplicated).
    """
    prod_d = Path(globals().get("REFERENCE_TEMPLATES_DIR") or REFERENCE_TEMPLATES_DIR)
    if not is_sandbox_write_redirect_active():
        return [prod_d]
    sb_d = resolve_sandbox_write_path(prod_d, sandbox_root=sandbox_root)
    if sb_d != prod_d:
        return [sb_d, prod_d]
    return [prod_d]


def get_sandbox_seed_targets(sandbox_root: Optional[Path] = None) -> dict[str, Path]:
    """Sandbox-side paths of the tiny seed checklist + inventory (computed from live constants)."""
    out: dict[str, Path] = {}
    for key in ("CHECKLIST_PATH", "INVENTORY_FILE"):
        live_p = LIVE_PATH_CONSTANTS.get(key)
        if live_p is None:
            continue
        sb_p = sandbox_equivalent_path(live_p, sandbox_root=sandbox_root)
        if sb_p is not None:
            out[key] = sb_p
    return out


_SANDBOX_SAMPLE_CHECKLIST_ROWS = [
    ["2024 Sandbox Sample Set", "Base", "1", "Sample Player One", "Sandbox Sluggers", "", "RC", "", "No", "No", ""],
    ["2024 Sandbox Sample Set", "Base", "2", "Sample Player Two", "Sandbox Sluggers", "", "", "", "No", "No", ""],
    ["2024 Sandbox Sample Set", "Gold", "3", "Sample Player Three", "Test Titans", "/50", "SN", "", "No", "No", ""],
]


def is_sandbox_seeded(sandbox_root: Optional[Path] = None) -> bool:
    targets = get_sandbox_seed_targets(sandbox_root=sandbox_root)
    return bool(targets) and all(p.is_file() for p in targets.values())


def seed_sandbox_data(sandbox_root: Optional[Path] = None) -> dict[str, Any]:
    """
    Seeds a tiny synthetic sample checklist + inventory under `Sandbox_Data` on first activation.
    Never copies live user data and never overwrites existing sandbox files.
    """
    import csv as _csv

    sb_root = _resolve_sandbox_data_dir(sandbox_root)
    created: list[str] = []
    targets = get_sandbox_seed_targets(sandbox_root=sb_root)
    for sub in ("Logs", "Unprocessed_Cards/Incoming_Scans", "Unprocessed_Cards/Batches", "_My_Collection"):
        (sb_root / sub).mkdir(parents=True, exist_ok=True)
    ck = targets.get("CHECKLIST_PATH")
    if ck is not None and not ck.exists():
        ck.parent.mkdir(parents=True, exist_ok=True)

        def _w_ck(tmp_p: Path) -> None:
            with open(tmp_p, "w", encoding="utf-8-sig", newline="") as fh:
                w = _csv.writer(fh)
                w.writerow(CHECKLIST_COLUMNS)
                w.writerows(_SANDBOX_SAMPLE_CHECKLIST_ROWS)

        atomic_write_bytes(ck, _w_ck)
        created.append(str(ck))
    inv = targets.get("INVENTORY_FILE")
    if inv is not None and not inv.exists():
        inv.parent.mkdir(parents=True, exist_ok=True)
        cols = list(globals().get("INVENTORY_COLUMNS") or ["SKU", "Set", "Subset_Parallel", "Card_Number", "Player"])
        sample = {c: "" for c in cols}
        for k, v in (("SKU", "9000001"), ("Set", "2024 Sandbox Sample Set"), ("Card_Number", "1"),
                     ("Player", "Sample Player One"), ("Status", "In Stock")):
            if k in sample:
                sample[k] = v

        def _w_inv(tmp_p: Path) -> None:
            with open(tmp_p, "w", encoding="utf-8-sig", newline="") as fh:
                w = _csv.DictWriter(fh, fieldnames=cols)
                w.writeheader()
                w.writerow(sample)

        atomic_write_bytes(inv, _w_inv)
        created.append(str(inv))
    return {"ok": True, "sandbox_root": str(sb_root), "created": created, "seeded": is_sandbox_seeded(sb_root)}


try:
    if get_app_mode() == "sandbox":
        SANDBOX_REDIRECTED_CONSTANTS = _apply_sandbox_path_redirection()
        SANDBOX_ACTIVE_AT_IMPORT = True
except Exception:
    SANDBOX_ACTIVE_AT_IMPORT = False
_INITIAL_INVENTORY_FILE = Path(INVENTORY_FILE)
