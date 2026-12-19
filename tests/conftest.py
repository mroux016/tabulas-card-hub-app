from __future__ import annotations

import functools
import os
import sys
from pathlib import Path
from typing import Any

import pytest

# Ensure Core.config is imported first so _IMMUTABLE_PROD_ROOTS freezes real Prod paths
# BEFORE any fixture redirects BASE_DIR / DATA_DIR / INVENTORY_FILE into tmp_path.
import Core.config as _core_config


def _wrap_write_guard_fn(fn: Any, path_extractor: Any, operation: str) -> Any:
    if getattr(fn, "_tabulas_prod_firewall_wrapped", False):
        return fn

    @functools.wraps(fn)
    def _guarded(*args: Any, **kwargs: Any) -> Any:
        target = path_extractor(*args, **kwargs)
        if target is not None:
            _core_config.assert_pytest_prod_write_blocked(target, operation=operation)
        return fn(*args, **kwargs)

    setattr(_guarded, "_tabulas_prod_firewall_wrapped", True)
    return _guarded


@pytest.fixture(autouse=True)
def _global_pytest_prod_write_firewall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Global autouse pytest prod-write firewall:
    1. Redirects CARDS_BASE_DIR, TABULAS_TEST_VAULT_DIR, TABULAS_SET_LIBRARY_DIR,
       and TABULAS_ARCHIVE_DIR into `tmp_path` by default (even under APP_MODE=prod).
    2. Redirects module-level path constants on Core.config and any already-imported
       downstream modules into `tmp_path`, while updating `_INITIAL_*` baselines so
       per-test monkeypatches continue to win cleanly.
    3. Wraps `atomic_write_text`, `atomic_write_bytes`, `save_inventory_df`,
       `set_secret`/`delete_secret`, and `log_ui_action` so ANY write targeting real
       Prod paths raises `RuntimeError("PYTEST PROD WRITE BLOCKED: ...")`.
    """
    iso = tmp_path / "_pytest_iso"
    base = iso / "Hub"
    set_lib = iso / "Set_Library"
    arc_dir = iso / "Archive"
    vault_dir = iso / "Vault"
    sb_dir = iso / "Sandbox_Data"

    for sub in (
        base / "Data" / "Inventory_Management",
        base / "Data" / "Checklists_and_Resources" / "Set_Checklists",
        base / "Data" / "Settings",
        base / "Data" / "Backups" / "Settings",
        base / "Data" / "Sales_Hub",
        base / "Data" / "Collection",
        base / "Data" / "Bookkeeping",
        base / "Cache" / "System",
        base / "Cache" / "Checklists" / "Checkpoints",
        base / "Cache" / "Library",
        base / "Cache" / "Sales_and_Market",
        base / "Cache" / "Inventory",
        base / "Cache" / "Grading_Diagnostics",
        base / "Cache" / "Grading_Feedback",
        base / "Cache" / "Ref_Thumbs",
        base / "Logs",
        base / "Updates",
        set_lib / "_My_Collection",
        set_lib / "Unprocessed_Cards" / "Batches",
        set_lib / "Unprocessed_Cards" / "Incoming_Scans",
        set_lib / "Reference_Library",
        arc_dir,
        vault_dir,
        sb_dir,
    ):
        sub.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_ROOT", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")

    inv_file = base / "Data" / "Inventory_Management" / "Inventory.csv"
    chk_path = base / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    set_chk_dir = base / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    val_db = base / "Cache" / "System" / "valuation_cache.sqlite3"
    cache_sys = base / "Cache" / "System"
    logs_root = base / "Logs"

    path_overrides: dict[str, Any] = {
        "BASE_DIR": base,
        "HUB_DIR": str(base),
        "DATA_DIR": base / "Data",
        "SETTINGS_DIR": base / "Data" / "Settings",
        "SETTINGS_BACKUP_DIR": base / "Data" / "Backups" / "Settings",
        "UI_PREFS_FILE": base / "Data" / "Settings" / "ui_preferences.json",
        "MAINTENANCE_SCHEDULE_FILE": base / "Data" / "maintenance_schedule.json",
        "UPDATER_CONFIG_FILE": base / "Data" / "updater_config.json",
        "INVENTORY_DIR": base / "Data" / "Inventory_Management",
        "INVENTORY_FILE": inv_file,
        "CHECKLIST_DIR": base / "Data" / "Checklists_and_Resources",
        "CHECKLIST_PATH": chk_path,
        "SET_CHECKLISTS_DIR": set_chk_dir,
        "MASTER_DIRECTORY_CSV_FILE": base / "Data" / "Checklists_and_Resources" / "TCDB_Set_Directory.csv",
        "CACHE_DIR": base / "Cache",
        "CACHE_SYSTEM_DIR": cache_sys,
        "CACHE_CHECKLISTS_DIR": base / "Cache" / "Checklists",
        "CACHE_CHECKPOINTS_DIR": base / "Cache" / "Checklists" / "Checkpoints",
        "CACHE_SALES_MARKET_DIR": base / "Cache" / "Sales_and_Market",
        "CACHE_INVENTORY_DIR": base / "Cache" / "Inventory",
        "CACHE_LIBRARY_DIR": base / "Cache" / "Library",
        "CACHE_GRADING_DIAGNOSTICS_DIR": base / "Cache" / "Grading_Diagnostics",
        "CACHE_GRADING_FEEDBACK_DIR": base / "Cache" / "Grading_Feedback",
        "GRADING_FEEDBACK_LOG_FILE": base / "Cache" / "Grading_Feedback" / "grading_feedback_log.jsonl",
        "LEARNED_SET_PRIORS_FILE": base / "Cache" / "Grading_Feedback" / "learned_set_priors.json",
        "SCRAPER_SETTINGS_FILE": cache_sys / "scraper_settings.json",
        "COMPUTE_SETTINGS_FILE": cache_sys / "compute_settings.json",
        "SCHEDULES_FILE": cache_sys / "schedules.json",
        "COMP_SOURCES_FILE": base / "Data" / "comp_sources.json",
        "CHECKLIST_CLEANUP_RULES_FILE": base / "Data" / "Settings" / "checklist_cleanup_rules.json",
        "VALUATION_HISTORY_FILE": base / "Data" / "Checklists_and_Resources" / "valuation_history.json",
        "LOGS_DIR": cache_sys,
        "LOGS_ROOT_DIR": logs_root,
        "DAILY_LOGS_ROOT": logs_root,
        "REPORTS_DIR": logs_root / "Reports",
        "NOTIFICATIONS_HISTORY_CSV": logs_root / "Notifications_History.csv",
        "SET_LIBRARY_ROOT": set_lib,
        "REVIEWED_CARDS_DIR": set_lib / "_My_Collection",
        "BATCHES_DIR": set_lib / "Unprocessed_Cards" / "Batches",
        "INPUT_PATH": set_lib / "Unprocessed_Cards" / "Incoming_Scans",
        "REFERENCE_TEMPLATES_DIR": set_lib / "Reference_Library",
        "ARCHIVE_DIR": arc_dir,
        "SANDBOX_DATA_DIR": sb_dir,
        "APP_MODE_FILE": cache_sys / "app_mode.json",
        "EXPENSES_PRICING_CONFIG_FILE": base / "Cache" / "Sales_and_Market" / "pricing_strategy.json",
        "MARKET_SETTINGS_FILE": base / "Cache" / "Sales_and_Market" / "market_alert_settings.json",
        "SOLD_CARDS_CSV": base / "Data" / "Sales_Hub" / "Sold_Cards.csv",
        "LISTING_DRAFTS_FILE": base / "Data" / "Sales_Hub" / "Listing_Drafts.csv",
        "MARKET_COMPS_CACHE_FILE": base / "Data" / "Sales_Hub" / "Market_Comps.csv",
        "EXPENSES_CSV_FILE": base / "Data" / "Bookkeeping" / "Expenses.csv",
        "COLLECTION_HISTORY_FILE": base / "Data" / "Collection" / "Collection_Value_History.csv",
        "CORE_SQLITE_DB_PATH": base / "Data" / "tabulas_core.sqlite3",
        "CATALOG_SQLITE_DB_PATH": base / "Data" / "catalog.sqlite3",
        "INVENTORY_SQLITE_DB_PATH": base / "Data" / "inventory.sqlite3",
        "REF_THUMBS_CACHE_DIR": base / "Cache" / "Ref_Thumbs",
        "TRACKING_FILE": base / "Cache" / "Checklists" / "tracked_sets.json",
        "SET_CART_JSON_FILE": base / "Cache" / "Checklists" / "tcdb_set_cart.json",
        "_DEFAULT_VALUATION_DB_PATH": val_db,
        "DEFAULT_VALUATION_DB_PATH": val_db,
    }

    # Update _INITIAL_* baselines on Core.config (NEVER _IMMUTABLE_PROD_ROOTS) so test overrides win.
    monkeypatch.setattr(_core_config, "_INITIAL_BASE_DIR", base, raising=False)
    monkeypatch.setattr(_core_config, "_INITIAL_SET_LIBRARY_ROOT", set_lib, raising=False)
    monkeypatch.setattr(_core_config, "_INITIAL_ARCHIVE_DIR", arc_dir, raising=False)
    monkeypatch.setattr(_core_config, "_INITIAL_INVENTORY_FILE", inv_file, raising=False)
    for attr, val in path_overrides.items():
        if hasattr(_core_config, attr):
            monkeypatch.setattr(_core_config, attr, val, raising=False)

    # Apply same overrides to all already-imported Tabulas modules without force-importing heavy ones.
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or mod_name == "Core.config":
            continue
        if not (mod_name.startswith("Core.") or mod_name in ("cli", "launch_tabulas_hub", "updater")):
            continue
        for attr, val in path_overrides.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    db_mod = sys.modules.get("Core.database")
    if db_mod is not None:
        monkeypatch.setattr(db_mod, "_INITIAL_INVENTORY_FILE", inv_file, raising=False)
        monkeypatch.setattr(db_mod, "_INITIAL_ACTIVE_JOB_STATE_FILE", cache_sys / "job_state_ingest_inventory.json", raising=False)
        monkeypatch.setattr(db_mod, "_INITIAL_ACTIVE_JOB_LOG_FILE", cache_sys / "job_log_ingest_inventory.log", raising=False)
        monkeypatch.setattr(db_mod, "_INITIAL_LEGACY_JOB_LOG_FILE", cache_sys / "active_job_terminal.log", raising=False)
        monkeypatch.setattr(db_mod, "ACTIVE_JOB_STATE_FILE", cache_sys / "job_state_ingest_inventory.json", raising=False)
        monkeypatch.setattr(db_mod, "ACTIVE_JOB_LOG_FILE", cache_sys / "job_log_ingest_inventory.log", raising=False)
        monkeypatch.setattr(db_mod, "LEGACY_JOB_LOG_FILE", cache_sys / "active_job_terminal.log", raising=False)

    # Wrap Core.config atomic writers
    monkeypatch.setattr(
        _core_config,
        "atomic_write_bytes",
        _wrap_write_guard_fn(
            _core_config.atomic_write_bytes,
            lambda target_path, *_a, **_kw: target_path,
            "atomic_write_bytes",
        ),
    )
    monkeypatch.setattr(
        _core_config,
        "atomic_write_text",
        _wrap_write_guard_fn(
            _core_config.atomic_write_text,
            lambda target_path, *_a, **_kw: target_path,
            "atomic_write_text",
        ),
    )

    if db_mod is not None:
        monkeypatch.setattr(
            db_mod,
            "atomic_write_bytes",
            _core_config.atomic_write_bytes,
            raising=False,
        )
        monkeypatch.setattr(
            db_mod,
            "atomic_write_text",
            _core_config.atomic_write_text,
            raising=False,
        )
        monkeypatch.setattr(
            db_mod,
            "save_inventory_df",
            _wrap_write_guard_fn(
                db_mod.save_inventory_df,
                lambda *_a, **_kw: db_mod.get_live_inventory_csv_path(),
                "save_inventory_df",
            ),
        )

    sv_mod = sys.modules.get("Core.secret_vault")
    if sv_mod is not None:
        for fn_name in ("set_secret", "save_secret", "delete_secret"):
            orig_fn = getattr(sv_mod, fn_name, None)
            if callable(orig_fn):
                def _vault_guard(*_a: Any, _orig: Any = orig_fn, _nm: str = fn_name, **_kw: Any) -> Any:
                    backend = sv_mod.get_active_vault_backend()
                    if getattr(backend, "backend_name", "") != "isolated_test_vault":
                        raise RuntimeError(f"PYTEST PROD WRITE BLOCKED: {_nm} attempted without TABULAS_TEST_VAULT_DIR")
                    return _orig(*_a, **_kw)
                monkeypatch.setattr(sv_mod, fn_name, _vault_guard, raising=False)

    ml_mod = sys.modules.get("Core.master_logger")
    if ml_mod is not None and hasattr(ml_mod, "log_ui_action"):
        monkeypatch.setattr(
            ml_mod,
            "log_ui_action",
            _wrap_write_guard_fn(
                ml_mod.log_ui_action,
                lambda *_a, **kw: ml_mod.get_master_log_path(logs_root=kw.get("logs_root")),
                "log_ui_action",
            ),
        )

    hub_mod = sys.modules.get("launch_tabulas_hub")
    if hub_mod is not None and hasattr(hub_mod, "_write_ui_action_sync"):
        monkeypatch.setattr(
            hub_mod,
            "_write_ui_action_sync",
            _wrap_write_guard_fn(
                hub_mod._write_ui_action_sync,
                lambda ui_log, *_a, **_kw: ui_log,
                "log_ui_action",
            ),
        )

    for _mod_name, _fn_name in (
        ("Core.inventory_db", "reset_inventory_db_for_tests"),
        ("Core.catalog_db", "reset_catalog_db_for_tests"),
        ("Core.sqlite_store", "reset_sqlite_store_for_tests"),
    ):
        _m_rst = sys.modules.get(_mod_name)
        if _m_rst is not None and hasattr(_m_rst, _fn_name):
            getattr(_m_rst, _fn_name)()

    yield iso

    for _mod_name, _fn_name in (
        ("Core.inventory_db", "reset_inventory_db_for_tests"),
        ("Core.catalog_db", "reset_catalog_db_for_tests"),
        ("Core.sqlite_store", "reset_sqlite_store_for_tests"),
    ):
        _m_rst = sys.modules.get(_mod_name)
        if _m_rst is not None and hasattr(_m_rst, _fn_name):
            getattr(_m_rst, _fn_name)()
