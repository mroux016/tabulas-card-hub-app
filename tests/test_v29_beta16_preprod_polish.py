from __future__ import annotations

import ast
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import Core.cmp_indexer as cmp_indexer
import Core.compute_backend as compute_backend
import Core.config as cfg
import Core.log_digest as log_digest
import Core.proxy_manager as proxy_manager
import Core.review_api_helpers as review_api_helpers
import Core.secret_vault as secret_vault
import Core.settings_backup as settings_backup
import updater


@pytest.fixture
def isolated_sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    sb_root = base / "Sandbox_Data"
    vault_dir = tmp_path / "Vault"
    for d in (
        base / "Data" / "Settings",
        base / "Cache" / "System",
        base / "Cache" / "Checklists",
        sb_root / "Data" / "Settings",
        sb_root / "Data" / "Backups" / "Settings",
        sb_root / "Cache" / "System",
        sb_root / "Cache" / "Checklists",
        sb_root / "Logs",
        vault_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("TABULAS_CODE_ENV", "dev")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "1")
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.delenv("TABULAS_GITHUB_TOKEN", raising=False)

    monkeypatch.setattr(cfg, "BASE_DIR", base)
    monkeypatch.setattr(cfg, "DATA_DIR", base / "Data")
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", sb_root)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", base / "Cache" / "System")
    monkeypatch.setattr(cfg, "SCRAPER_SETTINGS_FILE", base / "Cache" / "System" / "scraper_settings.json")
    monkeypatch.setattr(cfg, "UPDATER_CONFIG_FILE", base / "Data" / "updater_config.json")
    monkeypatch.setattr(cfg, "SETTINGS_DIR", base / "Data" / "Settings")
    monkeypatch.setattr(cfg, "SETTINGS_BACKUP_DIR", base / "Data" / "Backups" / "Settings")
    monkeypatch.setattr(cfg, "UI_PREFS_FILE", base / "Data" / "Settings" / "ui_preferences.json")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", True)

    monkeypatch.setattr(updater, "BASE_DIR", base)
    monkeypatch.setattr(updater, "UPDATER_CONFIG_FILE", base / "Data" / "updater_config.json")

    return {"base": base, "sb_root": sb_root, "vault_dir": vault_dir}


def test_sandbox_read_through_proxies_and_updater_without_mutating_prod(isolated_sandbox_env):
    base = isolated_sandbox_env["base"]
    sb_root = isolated_sandbox_env["sb_root"]

    prod_scraper = base / "Cache" / "System" / "scraper_settings.json"
    prod_scraper_payload = {
        "scraper_proxy_pool": ["http://127.0.0.1:8881", "http://127.0.0.1:8882"],
        "include_direct_in_rotation": False,
    }
    prod_scraper.write_text(json.dumps(prod_scraper_payload, indent=2), encoding="utf-8")

    prod_updater = base / "Data" / "updater_config.json"
    prod_updater_payload = {
        "github_owner": "tabulas-org",
        "github_repo": "tabulas-hub",
        "channel": "beta",
        "auto_check": True,
        "github_token": "",
    }
    prod_updater.write_text(json.dumps(prod_updater_payload, indent=2), encoding="utf-8")
    secret_vault.set_secret("GITHUB_TOKEN", "ghp_test_sandbox_vault_token_123456")

    # 1. Missing Sandbox overrides -> read through to Prod + Vault
    sc = proxy_manager.load_proxy_rotation_settings()
    assert sc["scraper_proxy_pool"] == ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]
    assert sc["include_direct_in_rotation"] is False

    uc = updater.load_updater_config()
    assert uc["github_owner"] == "tabulas-org"
    assert uc["github_repo"] == "tabulas-hub"
    assert uc["repo"] == "tabulas-org/tabulas-hub"
    assert uc["token_source"] == "vault"
    assert uc["github_token"] == "ghp_test_sandbox_vault_token_123456"

    # 2. Empty Sandbox overrides -> still read through to Prod
    sb_scraper = sb_root / "Cache" / "System" / "scraper_settings.json"
    sb_scraper.write_text(json.dumps({"scraper_proxy_pool": []}), encoding="utf-8")
    sb_updater = sb_root / "Data" / "updater_config.json"
    sb_updater.write_text(json.dumps({"github_owner": "", "github_repo": "", "repo": ""}), encoding="utf-8")

    assert cfg.load_scraper_settings()["scraper_proxy_pool"] == ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]
    uc2 = updater.load_updater_config()
    assert uc2["repo"] == "tabulas-org/tabulas-hub"
    assert uc2["github_token"] == "ghp_test_sandbox_vault_token_123456"

    # 3. collect_current_settings captures non-secret repo & proxy pool without leaking token
    collected = settings_backup.collect_current_settings(backup_dir=sb_root / "Data" / "Backups" / "Settings")
    assert collected["updater"]["repo"] == "tabulas-org/tabulas-hub"
    assert collected["scraper"]["scraper_proxy_pool"] == ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]
    assert "ghp_test_sandbox_vault_token_123456" not in json.dumps(collected)

    # 4. Explicit saves in Sandbox write ONLY to Sandbox_Data and leave Prod untouched
    proxy_manager.save_proxy_rotation_settings({"scraper_proxy_pool": ["http://127.0.0.1:9999"]})
    updater.save_updater_config({"repo": "sandbox-owner/sandbox-repo", "channel": "stable"})

    assert json.loads(prod_scraper.read_text(encoding="utf-8")) == prod_scraper_payload
    assert json.loads(prod_updater.read_text(encoding="utf-8")) == prod_updater_payload
    assert json.loads(sb_scraper.read_text(encoding="utf-8"))["scraper_proxy_pool"] == ["http://127.0.0.1:9999"]
    assert json.loads(sb_updater.read_text(encoding="utf-8"))["github_owner"] == "sandbox-owner"


def test_sandbox_gdrive_isolation_for_digests_and_settings_backups(isolated_sandbox_env, tmp_path: Path):
    sb_root = isolated_sandbox_env["sb_root"]
    drive_root = tmp_path / "MockGDrive" / "My Drive" / "Tabulas Card Hub"
    digest_drive_prod = drive_root / "Log Digests"
    backup_drive_prod = drive_root / "Settings Backups"
    digest_drive_prod.mkdir(parents=True, exist_ok=True)
    backup_drive_prod.mkdir(parents=True, exist_ok=True)

    # Seed Prod sentinel files on Drive that Sandbox MUST NEVER overwrite
    (digest_drive_prod / "LATEST_7_DAYS_SUMMARY.md").write_text("PROD_SUMMARY_DO_NOT_OVERWRITE\n", encoding="utf-8")
    (backup_drive_prod / "settings_backup_latest.json").write_text('{"prod": true}', encoding="utf-8")

    # 1. Digest Drive sync routes to ...\Log Digests\Sandbox
    logs_root = sb_root / "Logs"
    day_dir = logs_root / "2026-12-16"
    day_dir.mkdir(parents=True, exist_ok=True)
    (day_dir / "20261216_master.log").write_text(
        "[2026-12-16 10:00:00.000] [PID:1:MainThread] [INFO] [STARTUP] Ready\n",
        encoding="utf-8",
    )
    res_dig = log_digest.run_daily_log_digest(
        target_date="2026-12-16",
        logs_root=logs_root,
        sync_to_gdrive=True,
        gdrive_sync_dir=str(digest_drive_prod),
    )
    assert res_dig["gdrive"]["synced"] is True
    assert Path(res_dig["gdrive"]["sync_dir"]) == digest_drive_prod / "Sandbox"
    assert (digest_drive_prod / "Sandbox" / "20261216_tabulas_digest.txt").is_file()
    assert (digest_drive_prod / "Sandbox" / "LATEST_7_DAYS_SUMMARY.md").is_file()
    assert (digest_drive_prod / "LATEST_7_DAYS_SUMMARY.md").read_text(encoding="utf-8") == "PROD_SUMMARY_DO_NOT_OVERWRITE\n"
    # Never double-nest Sandbox\Sandbox
    assert log_digest.resolve_effective_gdrive_sync_dir(str(digest_drive_prod / "Sandbox")) == str(digest_drive_prod / "Sandbox")

    # 2. Settings Backup Drive mirror routes to ...\Settings Backups\Sandbox
    bdir = sb_root / "Data" / "Backups" / "Settings"
    settings_backup.save_backup_prefs(
        {"sync_to_gdrive": True, "gdrive_backup_dir": str(backup_drive_prod)},
        backup_dir=bdir,
    )
    snap_res = settings_backup.create_snapshot(reason="manual", backup_dir=bdir)
    assert snap_res["gdrive_synced"] is True
    assert (backup_drive_prod / "Sandbox" / "settings_backup_latest.json").is_file()
    assert (backup_drive_prod / "settings_backup_latest.json").read_text(encoding="utf-8") == '{"prod": true}'
    assert settings_backup.resolve_effective_gdrive_backup_dir(str(backup_drive_prod / "Sandbox")) == str(backup_drive_prod / "Sandbox")


def test_ui_prefs_snapshot_debounce_and_hardware_probe_wait(isolated_sandbox_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sb_root = isolated_sandbox_env["sb_root"]
    bdir = sb_root / "Data" / "Backups" / "Settings"
    drive_dir = tmp_path / "DriveBackups"
    settings_backup.save_backup_prefs({"sync_to_gdrive": True, "gdrive_backup_dir": str(drive_dir)}, backup_dir=bdir)

    t0 = datetime(2026, 12, 16, 12, 0, 0)
    settings_backup.save_ui_preferences({"skin": "screenshot_signature_3d", "text_size": "auto"})
    r1 = settings_backup.create_snapshot_if_changed(reason="ui_prefs_saved", backup_dir=bdir, now=t0)
    assert r1["created"] is True

    # Rapid UI clicks within 10 minutes update latest atomically without creating new timestamped files
    for idx, sz in enumerate(("xs", "s", "m", "l", "xl"), start=1):
        settings_backup.save_ui_preferences({"text_size": sz})
        r_deb = settings_backup.create_snapshot_if_changed(
            reason="ui_prefs_saved",
            backup_dir=bdir,
            now=t0 + timedelta(seconds=idx * 20),
        )
        assert r_deb["created"] is False
        assert r_deb["debounced"] is True
        assert r_deb["latest_updated"] is True

    ts_files = [p for p in bdir.iterdir() if settings_backup.SNAPSHOT_FILE_RE.match(p.name)]
    assert len(ts_files) == 1
    latest_loaded = settings_backup.load_snapshot("latest", backup_dir=bdir)
    assert latest_loaded["sections"]["ui_preferences"]["text_size"] == "xl"
    drive_latest = json.loads((drive_dir / "Sandbox" / "settings_backup_latest.json").read_text(encoding="utf-8"))
    assert drive_latest["sections"]["ui_preferences"]["text_size"] == "xl"

    # After 10 minutes, a new timestamped snapshot is created
    settings_backup.save_ui_preferences({"text_size": "s"})
    r_after = settings_backup.create_snapshot_if_changed(
        reason="ui_prefs_saved",
        backup_dir=bdir,
        now=t0 + timedelta(minutes=11),
    )
    assert r_after["created"] is True
    ts_files_after = [p for p in bdir.iterdir() if settings_backup.SNAPSHOT_FILE_RE.match(p.name)]
    assert len(ts_files_after) == 2

    # Hardware probe wait helper waits for an in-flight probe event
    ev = threading.Event()
    monkeypatch.setattr(compute_backend, "_CACHED_HW_PROBE", None)
    monkeypatch.setattr(compute_backend, "_HW_PROBE_INFLIGHT", True)
    monkeypatch.setattr(compute_backend, "_HW_PROBE_DONE_EVENT", ev)

    def _finish_probe():
        time.sleep(0.05)
        compute_backend._CACHED_HW_PROBE = {"ok": True}
        ev.set()

    threading.Thread(target=_finish_probe, daemon=True).start()
    assert compute_backend.wait_for_hardware_probe(timeout=2.0) is True


def test_digest_repairs_mojibake_and_preserves_boolean_cf_clearance(tmp_path: Path):
    garbled_wrench = "🛠️".encode("utf-8").decode("latin-1")
    garbled_check = "✅".encode("utf-8").decode("cp1252")
    raw_log = tmp_path / "20261216_master.log"
    out_txt = tmp_path / "20261216_tabulas_digest.txt"
    raw_log.write_text(
        "\n".join([
            f"[2026-12-16 10:00:00.000] [PID:1:MainThread] [INFO] [WORKER:slot_8] {garbled_wrench} Running Maintenance {garbled_check}",
            "[2026-12-16 10:00:01.000] [PID:1:MainThread] [INFO] [SCRAPER] [PREFLIGHT OK] /Images/Large/ returned HTTP 200 (120ms, cf_clearance=True)",
            "[2026-12-16 10:00:02.000] [PID:1:MainThread] [WARN] [SCRAPER] TCDB page ready in 1.2s (cf_clearance=False)",
            "[2026-12-16 10:00:03.000] [PID:1:MainThread] [WARN] [SCRAPER] Cookie header cf_clearance=secret_cf_token_abc123; __cf_bm=bm_secret_999",
        ]) + "\n",
        encoding="utf-8",
    )
    log_digest.distill_log_file(raw_log, out_txt)
    txt = out_txt.read_text(encoding="utf-8")
    assert "🛠️ Running Maintenance ✅" in txt
    assert garbled_wrench not in txt
    assert garbled_check not in txt
    assert "cf_clearance=True" in txt
    assert "cf_clearance=False" in txt
    assert "secret_cf_token_abc123" not in txt
    assert "bm_secret_999" not in txt
    assert "cf_clearance=[REDACTED]" in txt


def test_cmp_indexer_sandbox_write_guard_and_ast_regressions_and_fast_cid(isolated_sandbox_env):
    base = isolated_sandbox_env["base"]
    sb_root = isolated_sandbox_env["sb_root"]
    prod_cmp = base / "Cache" / "Checklists" / "cmp_code_index.json"
    prod_cmp.write_text(json.dumps({"CMP010101": {"set": "2025 Topps", "subset": "Base", "confidence": 0.9, "count": 1}}), encoding="utf-8")

    # Even if passed prod_cmp explicitly, record_cmp_code_observation must route to Sandbox_Data
    rec = cmp_indexer.record_cmp_code_observation(
        "CMP099888",
        "2026 Topps",
        "Base",
        index_path=prod_cmp,
    )
    assert rec is not None
    sb_cmp = sb_root / "Cache" / "Checklists" / "cmp_code_index.json"
    assert sb_cmp.is_file()
    assert "CMP099888" in json.loads(sb_cmp.read_text(encoding="utf-8"))
    assert "CMP099888" not in json.loads(prod_cmp.read_text(encoding="utf-8"))

    # Regression check: Core/database.py (_cfg) and updater.py (_cfg_u) have module-level bindings
    repo_root = Path(__file__).resolve().parent.parent
    for fname, alias in (("Core/database.py", "_cfg"), ("updater.py", "_cfg_u")):
        src = (repo_root / fname).read_text(encoding="utf-8-sig")
        tree = ast.parse(src, filename=fname)
        aliases = {
            al.asname or al.name
            for node in tree.body
            if isinstance(node, ast.Import)
            for al in node.names
        }
        assert alias in aliases, f"{alias} missing at module top level of {fname}"

    # Fast batch CID lookup with allow_master_csv_scan=False must not open Master_Checklist.csv
    chk_file = base / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    chk_file.parent.mkdir(parents=True, exist_ok=True)
    chk_file.write_text("Set,Subset,Card Number,Player,TCDB_CID\n", encoding="utf-8")
    empty_sdir = base / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    empty_sdir.mkdir(parents=True, exist_ok=True)
    res_cid = review_api_helpers.get_set_checklist_cid_index(
        "2026 Topps",
        checklist_path=chk_file,
        set_checklists_dir=empty_sdir,
        allow_master_csv_scan=False,
    )
    assert res_cid["empty"] is True
