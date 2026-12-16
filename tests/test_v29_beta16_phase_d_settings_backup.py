from __future__ import annotations

import json
from pathlib import Path
import threading
from http.server import ThreadingHTTPServer
import urllib.error
import urllib.request

import pytest

import Core.config as cfg
import Core.compute_backend as cb
import Core.market_engine as me
import Core.settings_backup as sb
import launch_tabulas_hub as hub
import updater


@pytest.fixture()
def isolated_backup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    data = base / "Data"
    settings_dir = data / "Settings"
    backup_dir = data / "Backups" / "Settings"
    cache_sys = base / "Cache" / "System"
    sales_cache = base / "Cache" / "Sales_and_Market"
    vault_dir = tmp_path / "Vault"
    for p in (settings_dir, backup_dir, cache_sys, sales_cache, vault_dir):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(tmp_path / "SetLib"))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(tmp_path / "Archive"))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setattr(cfg, "BASE_DIR", base)
    monkeypatch.setattr(cfg, "DATA_DIR", data)
    monkeypatch.setattr(cfg, "SETTINGS_DIR", settings_dir)
    monkeypatch.setattr(cfg, "SETTINGS_BACKUP_DIR", backup_dir)
    monkeypatch.setattr(cfg, "UI_PREFS_FILE", settings_dir / "ui_preferences.json")
    monkeypatch.setattr(cfg, "CACHE_DIR", base / "Cache")
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cfg, "COMPUTE_SETTINGS_FILE", cache_sys / "compute_settings.json")
    monkeypatch.setattr(cfg, "SCRAPER_SETTINGS_FILE", cache_sys / "scraper_settings.json")
    monkeypatch.setattr(cfg, "MAINTENANCE_SCHEDULE_FILE", data / "maintenance_schedule.json")
    monkeypatch.setattr(cfg, "UPDATER_CONFIG_FILE", data / "updater_config.json")
    monkeypatch.setattr(cfg, "EXPENSES_PRICING_CONFIG_FILE", sales_cache / "pricing_strategy.json")
    monkeypatch.setattr(cfg, "MARKET_SETTINGS_FILE", sales_cache / "market_alert_settings.json")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", cache_sys / "compute_settings.json")
    monkeypatch.setattr(cb, "ensure_directories", lambda: None)
    monkeypatch.setattr(me, "MARKET_SETTINGS_FILE", sales_cache / "market_alert_settings.json")
    monkeypatch.setattr(me, "EXPENSES_PRICING_CONFIG_FILE", sales_cache / "pricing_strategy.json")
    monkeypatch.setattr(me, "ensure_directories", lambda: None)
    monkeypatch.setattr(updater, "UPDATER_CONFIG_FILE", data / "updater_config.json")

    return {"base": base, "data": data, "settings_dir": settings_dir, "backup_dir": backup_dir, "cache_sys": cache_sys}


def test_rolling_retention_capped_at_20_and_atomic_latest(isolated_backup_env):
    bdir: Path = isolated_backup_env["backup_dir"]
    for _ in range(23):
        res = sb.create_snapshot(reason="retention_test", backup_dir=bdir)
        assert res["created"] is True

    listing = sb.list_snapshots(backup_dir=bdir)
    assert listing["count"] == 20
    assert (bdir / sb.LATEST_FILENAME).is_file()
    ts_files = [p for p in bdir.iterdir() if sb.SNAPSHOT_FILE_RE.match(p.name)]
    assert len(ts_files) == 20


def test_strict_secret_exclusion_and_secret_preservation_on_restore(isolated_backup_env):
    # Seed secrets into updater_config, market_alert_settings, scraper_settings, and ui_prefs
    updater.save_updater_config({
        "repo": "mroux016/Tabulas",
        "channel": "beta",
        "auto_check": True,
        "github_token": "ghp_SUPERSECRET_TOKEN_VALUE_123456",
    })
    me.save_market_alert_settings({
        "min_grade_net_gain": 20.0,
        "smtp_app_password": "smtp-secret-password-999",
        "webhook_url": "https://discord.com/api/webhooks/12345/secret_webhook",
    })
    import Core.proxy_manager as pm
    pm.save_proxy_rotation_settings({
        "scraper_proxy_pool": ["http://myuser:mysecretpass@127.0.0.1:8881"],
        "include_direct_in_rotation": False,
    })
    sb.save_ui_preferences({
        "skin": "emerald_glass",
        "text_size": "lg",
        "mobileBearerToken": "tch_mob_should_never_be_saved_12345",
    })

    snap_res = sb.create_snapshot(reason="secret_audit")
    snap_txt = Path(snap_res["path"]).read_text(encoding="utf-8")
    exported_txt = json.dumps(sb.export_snapshot("current"))

    for forbidden in (
        "ghp_SUPERSECRET_TOKEN_VALUE_123456",
        "smtp-secret-password-999",
        "secret_webhook",
        "mysecretpass",
        "tch_mob_should_never_be_saved_12345",
        "github_token",
        "smtp_app_password",
        "webhook_url",
        "mobileBearerToken",
    ):
        assert forbidden not in snap_txt, f"Secret leaked into snapshot: {forbidden}"
        assert forbidden not in exported_txt, f"Secret leaked into export: {forbidden}"

    snap_obj = json.loads(snap_txt)
    assert snap_obj["sections"]["scraper"]["scraper_proxy_pool"] == ["http://127.0.0.1:8881"]
    assert snap_obj["sections"]["scraper"]["include_direct_in_rotation"] is False

    # Mutate non-secret setting, restore snapshot, and confirm secrets on disk were NOT wiped
    me.save_market_alert_settings({"min_grade_net_gain": 50.0})
    rest = sb.restore_snapshot(snap_res["snapshot_id"])
    assert rest["success"] is True

    u_after = updater.load_updater_config()
    assert u_after["github_token"] == "ghp_SUPERSECRET_TOKEN_VALUE_123456"
    ma_after = me.load_market_alert_settings()
    assert ma_after["smtp_app_password"] == "smtp-secret-password-999"
    assert ma_after["webhook_url"] == "https://discord.com/api/webhooks/12345/secret_webhook"
    assert ma_after["min_grade_net_gain"] == 20.0


def test_startup_idempotency_and_gdrive_mirror(isolated_backup_env, tmp_path: Path):
    bdir: Path = isolated_backup_env["backup_dir"]
    r1 = sb.create_snapshot_if_changed(reason="startup", backup_dir=bdir)
    assert r1["created"] is True

    r2 = sb.create_snapshot_if_changed(reason="startup", backup_dir=bdir)
    assert r2["created"] is False
    assert r2["reason"] == "unchanged"

    # Optional Google Drive mirror into mock Drive folder inside tmp_path
    mock_drive = tmp_path / "MockGDrive" / "Tabulas Card Hub" / "Settings Backups"
    mock_drive.parent.mkdir(parents=True, exist_ok=True)
    sb.save_backup_prefs({"sync_to_gdrive": True, "gdrive_backup_dir": str(mock_drive)}, backup_dir=bdir)
    r3 = sb.create_snapshot(reason="manual_gdrive", backup_dir=bdir)
    assert r3["gdrive_synced"] is True
    assert (mock_drive / sb.LATEST_FILENAME).is_file()
    assert (mock_drive / r3["filename"]).is_file()


def test_compute_toggle_persistence_and_restore_integrity(isolated_backup_env):
    """Guardrail #2: manual GPU/OpenCL choices must persist and restore without silent reset to False."""
    saved_on = cb.save_compute_settings({
        "compute_mode": "auto",
        "enable_ocr_gpu": True,
        "enable_opencl_cv": True,
    })
    assert saved_on["enable_ocr_gpu"] is True
    assert saved_on["enable_opencl_cv"] is True
    assert saved_on["ocr_compute_mode"] == "manual_gpu"

    reloaded_on = cb.load_compute_settings(probe_vram=False)
    assert reloaded_on["enable_ocr_gpu"] is True
    assert reloaded_on["enable_opencl_cv"] is True
    assert reloaded_on["ocr_compute_mode"] == "manual_gpu"

    snap_on = sb.create_snapshot(reason="gpu_enabled")

    # Turn both OFF
    saved_off = cb.save_compute_settings({
        "enable_ocr_gpu": False,
        "enable_opencl_cv": False,
    })
    assert saved_off["enable_ocr_gpu"] is False
    assert saved_off["enable_opencl_cv"] is False
    assert saved_off["ocr_compute_mode"] == "cpu"

    # Diff must show both changed
    cur = sb.collect_current_settings()
    tgt = sb.load_snapshot(snap_on["snapshot_id"])["sections"]
    diff_rows = sb.diff_settings(cur, tgt)
    diff_paths = {d["path"] for d in diff_rows}
    assert "compute.enable_ocr_gpu" in diff_paths
    assert "compute.enable_opencl_cv" in diff_paths

    # Restore snapshot and verify both return to True + manual_gpu, with a pre_restore safety backup
    rest = sb.restore_snapshot(snap_on["snapshot_id"])
    assert rest["success"] is True
    assert rest["pre_restore_snapshot"]["reason"] == "pre_restore"
    reloaded_restored = cb.load_compute_settings(probe_vram=False)
    assert reloaded_restored["enable_ocr_gpu"] is True
    assert reloaded_restored["enable_opencl_cv"] is True
    assert reloaded_restored["ocr_compute_mode"] == "manual_gpu"

    # Even importing an older/hand-edited payload with enable_ocr_gpu=True and omitted ocr_compute_mode
    cb.save_compute_settings({"enable_ocr_gpu": False, "enable_opencl_cv": False})
    imported = {
        "schema_version": 1,
        "sections": {
            "compute": {
                "compute_mode": "auto",
                "enable_ocr_gpu": True,
                "enable_opencl_cv": False,
            }
        },
    }
    imp_res = sb.import_snapshot(imported, apply=True)
    assert imp_res["applied"] is True
    assert cb.load_compute_settings(probe_vram=False)["enable_ocr_gpu"] is True


def test_http_settings_backup_routes_and_import_validation(isolated_backup_env):
    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        def _req(method: str, path: str, body=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as he:
                return he.code, json.loads(he.read().decode("utf-8"))

        st, created = _req("POST", "/api/settings/backups/create", {"reason": "http_test"})
        assert st == 200 and created["success"] is True
        sid = created["snapshot"]["snapshot_id"]

        st, listed = _req("GET", "/api/settings/backups")
        assert st == 200 and listed["success"] is True and listed["count"] >= 1

        st, ui_p = _req("POST", "/api/settings/ui-prefs", {"skin": "arctic_slate", "text_size": "sm"})
        assert st == 200 and ui_p["prefs"]["skin"] == "arctic_slate"

        st, diff_res = _req("POST", "/api/settings/backups/diff", {"snapshot_id": sid})
        assert st == 200 and diff_res["success"] is True
        assert any(d["path"] == "ui_preferences.skin" for d in diff_res["diff"])

        st, exported = _req("GET", "/api/settings/backups/export?id=current")
        assert st == 200 and "sections" in exported

        st, bad_imp = _req("POST", "/api/settings/backups/import", {"snapshot": {"invalid": True}, "apply": False})
        assert st == 400 and bad_imp["success"] is False

        st, rest_res = _req("POST", "/api/settings/backups/restore", {"snapshot_id": sid})
        assert st == 200 and rest_res["success"] is True
    finally:
        server.shutdown()
        server.server_close()
