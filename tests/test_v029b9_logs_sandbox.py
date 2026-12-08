from __future__ import annotations

import io
import json
import os
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def isolated_logs_sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base_dir = tmp_path / "hub"
    lib_dir = tmp_path / "lib"
    arc_dir = tmp_path / "arc"
    vault_dir = tmp_path / "vault"
    for d in (base_dir, lib_dir, arc_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "1")
    monkeypatch.delenv("APP_MODE", raising=False)

    import Core.config as cfg
    import Core.health_checks as hc
    import cli
    import updater

    logs_root = base_dir / "Logs"
    legacy_root = logs_root / "Logs"
    cache_sys = base_dir / "Cache" / "System"
    sb_dir = base_dir / "Sandbox_Data"
    mode_file = cache_sys / "app_mode.json"
    for d in (logs_root, cache_sys):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", lib_dir)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", lib_dir / "Reference_Library")
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", lib_dir / "_My_Collection")
    monkeypatch.setattr(cfg, "UNPROCESSED_CARDS_DIR", lib_dir / "Unprocessed_Cards")
    monkeypatch.setattr(cfg, "BATCHES_DIR", lib_dir / "Unprocessed_Cards" / "Batches")
    monkeypatch.setattr(cfg, "LOGS_ROOT_DIR", logs_root)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(cfg, "LEGACY_DAILY_LOGS_ROOTS", [legacy_root])
    monkeypatch.setattr(cfg, "REPORTS_DIR", logs_root / "Reports")
    monkeypatch.setattr(cfg, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", arc_dir)
    monkeypatch.setattr(cfg, "ARCHIVE_LOGS_DIR", arc_dir / "Logs")
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", sb_dir)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", mode_file)
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", False)

    monkeypatch.setattr(cli, "BASE_DIR", base_dir)
    monkeypatch.setattr(cli, "SET_LIBRARY_ROOT", lib_dir)
    monkeypatch.setattr(cli, "REFERENCE_TEMPLATES_DIR", lib_dir / "Reference_Library")
    monkeypatch.setattr(cli, "REVIEWED_CARDS_DIR", lib_dir / "_My_Collection")
    monkeypatch.setattr(cli, "UNPROCESSED_CARDS_DIR", lib_dir / "Unprocessed_Cards")
    monkeypatch.setattr(cli, "BATCHES_DIR", lib_dir / "Unprocessed_Cards" / "Batches")
    monkeypatch.setattr(cli, "REPORTS_DIR", logs_root / "Reports")
    monkeypatch.setattr(cli, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cli, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(cli, "ARCHIVE_DIR", arc_dir)
    monkeypatch.setattr(cli, "ARCHIVE_LOGS_DIR", arc_dir / "Logs")
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", cache_sys / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", cache_sys / "active_job.log")
    monkeypatch.setattr(cli, "UNIFIED_SCHEDULES_FILE", cache_sys / "unified_schedules_registry.json")

    monkeypatch.setattr(updater, "BASE_DIR", base_dir)
    monkeypatch.setattr(updater, "UPDATES_DIR", base_dir / "Updates", raising=False)
    monkeypatch.setattr(updater, "ARCHIVE_DIR", arc_dir, raising=False)

    hc.reset_caches()
    yield tmp_path
    hc.reset_caches()


def test_unified_iso_daily_log_dir_and_writers(tmp_path: Path) -> None:
    import Core.config as cfg
    from Core.master_logger import get_daily_log_dir, log_master_event
    import updater

    dt = datetime(2026, 12, 7, 14, 30, 0)
    d_dir = get_daily_log_dir(dt=dt)
    assert d_dir == tmp_path / "hub" / "Logs" / "2026-12-07"
    assert d_dir.is_dir()

    log_master_event("TEST_EVT", "hello iso logs")
    today_iso = datetime.now().strftime("%Y-%m-%d")
    today_ymd = datetime.now().strftime("%Y%m%d")
    ml_file = cfg.DAILY_LOGS_ROOT / today_iso / f"{today_ymd}_master.log"
    assert ml_file.is_file()
    assert "hello iso logs" in ml_file.read_text(encoding="utf-8")
    assert not (tmp_path / "hub" / "Logs" / "Logs").exists()

    updater._log_updater_event("updater iso check")
    upd_log = cfg.DAILY_LOGS_ROOT / today_iso / f"{today_ymd}_updater.log"
    assert upd_log.is_file()
    assert "updater iso check" in upd_log.read_text(encoding="utf-8")


def test_logs_list_and_download_include_legacy_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg
    import launch_tabulas_hub as hub

    monkeypatch.setattr(hub, "DAILY_LOGS_ROOT", cfg.DAILY_LOGS_ROOT)

    iso_file = cfg.DAILY_LOGS_ROOT / "2026-12-07" / "20261207_master.log"
    iso_file.parent.mkdir(parents=True, exist_ok=True)
    iso_file.write_text("iso log line\n", encoding="utf-8")

    leg_file = cfg.LEGACY_DAILY_LOGS_ROOTS[0] / "20261101" / "20261101_master.log"
    leg_file.parent.mkdir(parents=True, exist_ok=True)
    leg_file.write_text("legacy log line\n", encoding="utf-8")

    class _H(hub._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses: list[tuple[int, Any]] = []
            self.bytes_out: list[tuple[int, bytes]] = []
            self.headers: dict[str, str] = {}
            self.wfile = io.BytesIO()
            self._last_http_status = 200

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

        def send_response(self, code, message=None):
            self._last_http_status = code

        def send_header(self, k, v):
            pass

        def end_headers(self):
            pass

    h = _H()
    h.path = "/api/logs/list"
    h._do_get_inner()
    status, payload = h.responses[0]
    assert status == 200
    by_name = {f["name"]: f for f in payload["files"]}
    assert by_name["20261207_master.log"]["legacy"] is False
    assert by_name["20261101_master.log"]["legacy"] is True
    assert by_name["20261101_master.log"]["relPath"] == "20261101/20261101_master.log"

    # Download legacy file via relPath
    h2 = _H()
    h2.path = "/api/logs/download?file=20261101/20261101_master.log"
    h2._do_get_inner()
    assert h2._last_http_status == 200
    assert b"legacy log line" in h2.wfile.getvalue()

    # Path traversal rejected
    h3 = _H()
    h3.path = "/api/logs/download?file=../../secret.txt"
    h3._do_get_inner()
    assert h3._last_http_status == 403


def test_startup_maintenance_prunes_iso_and_legacy_folders() -> None:
    import Core.config as cfg
    import cli

    old_dt = datetime.now() - timedelta(days=45)
    recent_dt = datetime.now() - timedelta(days=2)

    old_iso = cfg.DAILY_LOGS_ROOT / old_dt.strftime("%Y-%m-%d")
    old_leg = cfg.LEGACY_DAILY_LOGS_ROOTS[0] / old_dt.strftime("%Y%m%d")
    new_iso = cfg.DAILY_LOGS_ROOT / recent_dt.strftime("%Y-%m-%d")
    reports_dir = cfg.DAILY_LOGS_ROOT / "Reports"

    for d in (old_iso, old_leg, new_iso, reports_dir):
        d.mkdir(parents=True, exist_ok=True)
        (d / "sample.log").write_text("ok\n", encoding="utf-8")

    res = cli.run_startup_maintenance(keep_logs_days=30)
    assert res["archived_log_dirs"] == 2
    assert not old_iso.exists()
    assert not old_leg.exists()
    assert new_iso.exists()
    assert reports_dir.exists()


def test_sandbox_toggle_409_guard_seeding_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg
    import Core.health_checks as hc
    import cli
    import launch_tabulas_hub as hub

    # Map live_path constants for isolated seeding
    live_chk = cfg.BASE_DIR / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    live_inv = cfg.BASE_DIR / "Data" / "Inventory_Management" / "Inventory.csv"
    monkeypatch.setattr(cfg, "_INITIAL_BASE_DIR", cfg.BASE_DIR)
    monkeypatch.setitem(cfg.LIVE_PATH_CONSTANTS, "CHECKLIST_PATH", live_chk)
    monkeypatch.setitem(cfg.LIVE_PATH_CONSTANTS, "INVENTORY_FILE", live_inv)

    st0 = hc.sandbox_status()
    assert st0["ok"] is True
    assert st0["app_mode"] == "prod"
    assert st0["sandbox_active"] is False
    assert st0["seeded"] is False

    # Running prod job -> 409 without confirm
    sf = cli.get_lane_state_file("slot_1")
    sf.write_text(json.dumps({"lane": "slot_1", "status": "RUNNING", "pid": os.getpid(), "updated_epoch": 9999999999.0}), encoding="utf-8")
    code_409, body_409 = hc.sandbox_toggle({"enabled": True, "confirm": False}, cli_mod=cli)
    assert code_409 == 409
    assert body_409["error"] == "prod_job_running"
    assert body_409["requires_confirm"] is True

    # Confirm=true -> 200, persists app_mode.json & seeds lightweight sample data
    code_200, body_200 = hc.sandbox_toggle({"enabled": True, "confirm": True}, cli_mod=cli)
    assert code_200 == 200
    assert body_200["ok"] is True
    assert body_200["app_mode"] == "sandbox"
    assert body_200["seeded"] is True
    assert body_200["restart_required"] is True
    assert cfg.is_sandbox_mode() is True
    assert cfg.marketplace_writes_mocked() is True
    assert (cfg.SANDBOX_DATA_DIR / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv").is_file()
    assert (cfg.SANDBOX_DATA_DIR / "Data" / "Inventory_Management" / "Inventory.csv").is_file()

    # Mock marketplace write logs under Sandbox_Data/Logs/mock_marketplace_writes.jsonl
    mock_log = cfg.log_mock_marketplace_write("ebay_publish", {"sku": "9000001", "price": 9.99})
    assert mock_log.is_file()
    rec = json.loads(mock_log.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert rec["action"] == "ebay_publish"
    assert rec["payload"]["sku"] == "9000001"

    # /api/status exposes app_mode + sandbox_active
    assert hub._current_app_mode_safe() == "prod"
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", True)
    assert hub._current_app_mode_safe() == "sandbox"
    assert hub._sandbox_active_safe() is True


def test_clean_launch_helpers_table_and_startup_log(tmp_path: Path) -> None:
    import launch_tabulas_hub as hub

    table = hub.format_preflight_table(
        [("Master Checklist CSV", "OK", str(tmp_path / ("x" * 90) / "Master_Checklist.csv"))],
        title="TABULAS CARD HUB PRE-FLIGHT CHECK",
        width=84,
    )
    assert all(len(ln) <= 84 for ln in table)

    s_log = tmp_path / "hub" / "Logs" / "startup.log"
    old_showwarning = warnings.showwarning
    try:
        hub.setup_startup_logging(s_log)
        warnings.warn("synthetic startup deprecation", DeprecationWarning)
    finally:
        warnings.showwarning = old_showwarning
    assert s_log.is_file()
    assert "synthetic startup deprecation" in s_log.read_text(encoding="utf-8")
