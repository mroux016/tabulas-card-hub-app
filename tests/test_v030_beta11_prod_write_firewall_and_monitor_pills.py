from __future__ import annotations

import os
import time
from pathlib import Path

import pandas as pd
import pytest

import Core.config as core_config
import Core.database as core_database
import Core.health_checks as health_checks
import Core.maintenance_scheduler as ms
import Core.master_logger as master_logger
import Core.secret_vault as secret_vault
import launch_tabulas_hub as hub


def _build_inventory_rows(n: int) -> pd.DataFrame:
    rows = [
        {
            "SKU": str(1000001 + i),
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": str(i + 1),
            "Player": f"Player {i + 1}",
        }
        for i in range(n)
    ]
    df = pd.DataFrame(rows)
    for col in core_database.EFFECTIVE_INVENTORY_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    return df


def test_1_pytest_prod_write_firewall_blocks_all_live_prod_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    prod_inv = Path(r"C:\Tabulas Card Hub\Data\Inventory_Management\Inventory.csv")
    prod_cache = Path(r"C:\Tabulas Card Hub\Cache\System\test_leak.json")
    prod_logs = Path(r"C:\Tabulas Card Hub\Logs")
    prod_set_lib = Path(r"D:\Tabulas Set Library\_My_Collection\leak.jpg")

    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        core_config.atomic_write_text(prod_cache, '{"leak": true}')

    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        core_config.atomic_write_bytes(prod_set_lib, lambda p: p.write_bytes(b"leak"))

    monkeypatch.setattr(core_config, "INVENTORY_FILE", prod_inv)
    monkeypatch.setattr(core_database, "INVENTORY_FILE", prod_inv)
    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        core_database.save_inventory_df(_build_inventory_rows(2))

    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        master_logger.log_ui_action("Test Leak", logs_root=prod_logs)

    monkeypatch.delenv("TABULAS_TEST_VAULT_DIR", raising=False)
    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        secret_vault.set_secret("GEMINI_API_KEY", "AIzaFakeSecretShouldBlock1234")


def test_2_catastrophic_inventory_shrink_guard_and_rolling_auto_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "Data"
    inv_dir = data_dir / "Inventory_Management"
    backups_dir = data_dir / "Backups"
    inv_dir.mkdir(parents=True, exist_ok=True)
    inv_file = inv_dir / "Inventory.csv"

    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_file)

    df_100 = _build_inventory_rows(100)
    core_database.save_inventory_df(df_100)
    assert inv_file.is_file()

    # Attempting to overwrite 100 rows with 2 rows (< 50%) MUST raise ValueError and leave disk intact
    df_2 = _build_inventory_rows(2)
    with pytest.raises(ValueError, match="Catastrophic inventory shrink blocked"):
        core_database.save_inventory_df(df_2)

    disk_after_block = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    assert len(disk_after_block) == 100

    # Explicit allow_mass_delete=True succeeds AND creates rolling Inventory_auto_*.csv snapshot
    core_database.save_inventory_df(df_2, allow_mass_delete=True)
    disk_after_allow = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    assert len(disk_after_allow) == 2

    snaps = sorted(backups_dir.glob("Inventory_auto_*.csv"))
    assert len(snaps) == 1
    snap_df = pd.read_csv(snaps[0], dtype=str, keep_default_na=False)
    assert len(snap_df) == 100

    # Rate-limiting (1800s) skips immediate second auto-backup
    core_database.save_inventory_df(df_100)
    assert len(list(backups_dir.glob("Inventory_auto_*.csv"))) == 1

    # With interval=0, rolling retention keeps at most 10 snapshots
    monkeypatch.setattr(core_database, "_INVENTORY_AUTO_BACKUP_INTERVAL_SEC", 0.0)
    for i in range(12):
        snap = core_database._maybe_create_inventory_auto_backup(inv_file, min_interval_seconds=0.0, max_backups=10)
        assert snap is not None and snap.is_file()
        # Ensure distinct mtimes for deterministic pruning order
        t_val = time.time() + i * 0.01
        os.utime(snap, (t_val, t_val))
    assert len(list(backups_dir.glob("Inventory_auto_*.csv"))) == 10


def test_3_get_live_inventory_csv_path_honors_both_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_only = tmp_path / "cfg_only" / "Inventory.csv"
    db_only = tmp_path / "db_only" / "Inventory.csv"

    # Patch ONLY Core.config.INVENTORY_FILE (as str)
    monkeypatch.setattr(core_config, "INVENTORY_FILE", str(cfg_only))
    assert core_database.get_live_inventory_csv_path() == cfg_only

    # Patch ONLY Core.database.INVENTORY_FILE (as str)
    monkeypatch.setattr(core_database, "INVENTORY_FILE", str(db_only))
    assert core_database.get_live_inventory_csv_path() == db_only


def test_4_completed_monitored_tasks_excluded_from_topbar_but_kept_in_recent_history() -> None:
    ms.clear_background_task_registry()
    try:
        with ms.begin_monitored_operation(
            "beta11_op",
            "devtools_sync_logs",
            "☁️ Sync Logs Now",
            icon="☁️",
            trigger="manual",
            detail="Syncing logs...",
        ) as op:
            op.log("Staging daily log files...")
            snap_running = hub._get_live_lanes_and_logs()
            assert any(t.get("run_id") == op.run_id for t in (snap_running.get("background_tasks") or []))
            assert any(t.get("run_id") == op.run_id for t in (snap_running.get("inline_tasks") or []))
            assert not any(t.get("run_id") == op.run_id for t in (snap_running.get("recent_background_tasks") or []))

            op.finish(status="COMPLETED", detail="Synced 2 log file(s).")

        snap_done = hub._get_live_lanes_and_logs()
        assert not any(t.get("run_id") == op.run_id for t in (snap_done.get("background_tasks") or []))
        assert not any(t.get("run_id") == op.run_id for t in (snap_done.get("inline_tasks") or []))
        recent_list = snap_done.get("recent_background_tasks") or []
        matched = [t for t in recent_list if t.get("run_id") == op.run_id]
        assert len(matched) == 1
        assert matched[0]["status"] == "COMPLETED"
        assert any("Staging daily log files" in ln for ln in (matched[0].get("logs") or []))

        live_jobs = health_checks.build_live_jobs()
        assert not any(t.get("run_id") == op.run_id for t in (live_jobs.get("background_tasks") or []))
        assert any(t.get("run_id") == op.run_id for t in (live_jobs.get("recent_background_tasks") or []))
    finally:
        ms.clear_background_task_registry()

    app_jsx = (Path(__file__).resolve().parent.parent / "App.jsx").read_text(encoding="utf-8")
    assert "TOP_BAR_ACTIVE_STATUSES" in app_jsx
    assert "isTopBarPillActive" in app_jsx
    assert "dismissTopBarPill" in app_jsx
    assert "recent_background_tasks" in app_jsx
