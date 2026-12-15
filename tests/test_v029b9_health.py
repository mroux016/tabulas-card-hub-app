from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests


@pytest.fixture(autouse=True)
def isolated_health_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
    monkeypatch.setenv("APP_MODE", "prod")

    def _forbid_http(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Live external HTTP calls forbidden in tests")

    monkeypatch.setattr(requests, "get", _forbid_http)
    monkeypatch.setattr(requests, "post", _forbid_http)
    monkeypatch.setattr(requests, "head", _forbid_http)
    monkeypatch.setattr(requests.Session, "request", _forbid_http)

    import Core.config as cfg
    import Core.health_checks as hc
    import cli

    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    cache_sys = base_dir / "Cache" / "System"
    cache_chk = base_dir / "Cache" / "Checklists"
    cache_lib = base_dir / "Cache" / "Library"
    models_dir = cache_lib / "Models"
    ref_dir = lib_dir / "Reference_Library"
    dl_dir = tmp_path / "downloaded_files"
    logs_root = base_dir / "Logs"

    for d in (
        inv_dir,
        chk_dir,
        chk_dir / "Set_Checklists",
        data_dir / "Sales_Hub",
        data_dir / "Collection",
        data_dir / "Bookkeeping",
        cache_sys / "Catalog",
        cache_sys / "Prototypes",
        cache_chk,
        models_dir,
        ref_dir,
        dl_dir,
        logs_root,
    ):
        d.mkdir(parents=True, exist_ok=True)

    ck_path = chk_dir / "Master_Checklist.csv"
    ck_path.write_text("Set,Subset_Parallel,Card_Number,Player\n2024 Set,Base,1,Player A\n", encoding="utf-8")
    inv_path = inv_dir / "Inventory.csv"
    inv_path.write_text("SKU,Set,Card_Number,Player\n100001,2024 Set,1,Player A\n", encoding="utf-8")
    (models_dir / "dinov2_vits14.onnx").write_bytes(b"onnx-dinov2")
    (models_dir / "yolo26n_card_obb.onnx").write_bytes(b"onnx-yolo")
    (cache_sys / "Catalog" / "catalog_active.json").write_text('{"generation": 3}', encoding="utf-8")
    (cache_sys / "Prototypes" / "prototypes_active.json").write_text('{"generation": 2}', encoding="utf-8")

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", lib_dir)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_path)
    monkeypatch.setattr(cfg, "CHECKLIST_DIR", chk_dir)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", ck_path)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", chk_dir / "Set_Checklists")
    monkeypatch.setattr(cfg, "SALES_HUB_DIR", data_dir / "Sales_Hub")
    monkeypatch.setattr(cfg, "COLLECTION_DIR", data_dir / "Collection")
    monkeypatch.setattr(cfg, "BOOKKEEPING_DIR", data_dir / "Bookkeeping")
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "CACHE_CHECKLISTS_DIR", cache_chk)
    monkeypatch.setattr(cfg, "CACHE_LIBRARY_DIR", cache_lib)
    monkeypatch.setattr(cfg, "NEURAL_MODELS_DIR", models_dir)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(cfg, "DOWNLOADED_FILES_DIR", dl_dir)
    monkeypatch.setattr(cfg, "LOGS_ROOT_DIR", logs_root)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(cfg, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cfg, "PROXY_DIR", base_dir / "Proxy", raising=False)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", base_dir / "Sandbox_Data")
    monkeypatch.setattr(cfg, "APP_MODE_FILE", cache_sys / "app_mode.json")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", False)

    monkeypatch.setattr(cli, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cli, "DAILY_LOGS_ROOT", logs_root)

    hc.reset_caches()
    yield tmp_path
    hc.reset_caches()


def test_health_full_all_categories_and_locked_ids() -> None:
    import Core.health_checks as hc

    rep = hc.run_full_health(force=True)
    assert rep["ok"] is True
    assert rep["app_mode"] == "prod"
    assert rep["categories"] == ["apis_vault", "storage_data", "models_indexes", "network_system"]
    assert rep["overall"] in ("green", "yellow", "red")

    expected_by_cat = {
        "apis_vault": {"ebay_oauth", "cardsight_api", "comp_provider", "collx", "card_dealer_pro"},
        "storage_data": {"master_checklist", "inventory_csv", "reference_library", "disk_space", "data_dirs"},
        "models_indexes": {"model_dinov2", "model_yolo_obb", "catalog_index", "prototype_index"},
        "network_system": {"wireproxy", "tcdb_reachability", "tailscale", "memory_ram_vram", "stale_temp_files", "job_slots"},
    }
    seen_by_cat: dict[str, set[str]] = {c: set() for c in expected_by_cat}
    for chk in rep["checks"]:
        assert {"id", "category", "name", "status", "latency_ms", "message", "fixable", "fix_label", "last_checked"} <= set(chk.keys())
        assert chk["status"] in ("green", "yellow", "red", "disabled")
        seen_by_cat[chk["category"]].add(chk["id"])
    assert seen_by_cat == expected_by_cat

    by_id = {c["id"]: c for c in rep["checks"]}
    assert by_id["collx"]["status"] == "disabled"
    assert by_id["card_dealer_pro"]["status"] == "disabled"
    assert by_id["tcdb_reachability"]["status"] == "disabled"

    # 30s cache returns cached generated_at unless force=True
    rep2 = hc.run_full_health(force=False)
    assert rep2["generated_at"] == rep["generated_at"]


def test_summarize_overall_status_logic() -> None:
    import Core.health_checks as hc

    overall, summary = hc.summarize([{"status": "green"}, {"status": "disabled"}, {"status": "disabled"}])
    assert overall == "green"
    assert summary == {"green": 1, "yellow": 0, "red": 0, "disabled": 2}

    overall, _ = hc.summarize([{"status": "green"}, {"status": "yellow"}, {"status": "disabled"}])
    assert overall == "yellow"

    overall, _ = hc.summarize([{"status": "yellow"}, {"status": "red"}, {"status": "disabled"}])
    assert overall == "red"


def test_tcdb_cloudflare_yellow_and_tailscale_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.health_checks as hc

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "0")
    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "0")
    monkeypatch.setattr(requests, "head", lambda *_a, **_kw: SimpleNamespace(status_code=403, headers={"Server": "cloudflare"}))
    res_cf = hc.check_tcdb_reachability()
    assert res_cf["status"] == "green"
    assert "Cloudflare" in res_cf["message"]

    monkeypatch.setattr(requests, "head", lambda *_a, **_kw: SimpleNamespace(status_code=429, headers={"Server": "cloudflare"}))
    res_429 = hc.check_tcdb_reachability()
    assert res_429["status"] == "yellow"
    assert "429" in res_429["message"]

    monkeypatch.setattr(requests, "head", lambda *_a, **_kw: SimpleNamespace(status_code=200, headers={}))
    assert hc.check_tcdb_reachability()["status"] == "green"

    monkeypatch.setattr(hc.shutil, "which", lambda _n: "tailscale")
    monkeypatch.setattr(
        hc,
        "_subprocess_run",
        lambda *_a, **_kw: SimpleNamespace(
            stdout=json.dumps({"BackendState": "Running", "Self": {"Online": True, "TailscaleIPs": ["100.88.12.34", "fd7a::1"]}})
        ),
    )
    ts = hc.check_tailscale()
    assert ts["status"] == "green"
    assert "100.88.12.34" in ts["message"]


def test_fix_unknown_and_not_fixable() -> None:
    import Core.health_checks as hc

    st_unk, body_unk = hc.run_fix("not_a_real_check", {})
    assert st_unk == 404
    assert body_unk["ok"] is False and body_unk["error"] == "unknown_check"

    st_nf, body_nf = hc.run_fix("master_checklist", {})
    assert st_nf == 409
    assert body_nf["ok"] is False and body_nf["error"] == "not_fixable"


def test_fix_data_dirs_and_master_log_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg
    import Core.health_checks as hc

    missing_dir = tmp_path / "hub" / "Data" / "Missing_Bookkeeping"
    monkeypatch.setattr(cfg, "BOOKKEEPING_DIR", missing_dir)
    assert hc.check_data_dirs()["status"] == "yellow"

    st, res = hc.run_fix("data_dirs", {})
    assert st == 200 and res["ok"] is True
    assert missing_dir.is_dir()
    assert res["check"]["status"] == "green"

    today_dir = cfg.LOGS_ROOT_DIR / datetime.now().strftime("%Y-%m-%d")
    master_log = today_dir / f"{datetime.now().strftime('%Y%m%d')}_master.log"
    assert master_log.is_file()
    txt = master_log.read_text(encoding="utf-8")
    assert "HEALTH_FIX" in txt and "data_dirs" in txt


def test_fix_stale_temp_files_and_lock(tmp_path: Path) -> None:
    import Core.config as cfg
    import Core.health_checks as hc

    old_tmp_sys = cfg.CACHE_SYSTEM_DIR / "orphan.tmp"
    old_tmp_chk = cfg.CACHE_CHECKLISTS_DIR / "chk.tmp"
    fresh_tmp = cfg.CACHE_SYSTEM_DIR / "fresh.tmp"
    alive_tmp = cfg.CACHE_SYSTEM_DIR / f"active.{os.getpid()}.123.tmp"
    lock_file = cfg.DOWNLOADED_FILES_DIR / "pyautogui.lock"

    for p in (old_tmp_sys, old_tmp_chk, fresh_tmp, alive_tmp, lock_file):
        p.write_text("x", encoding="utf-8")

    old_ep = time.time() - 900.0
    for p in (old_tmp_sys, old_tmp_chk, alive_tmp, lock_file):
        os.utime(p, (old_ep, old_ep))

    assert hc.check_stale_temp_files()["status"] == "yellow"
    st, res = hc.run_fix("stale_temp_files", {})
    assert st == 200 and res["ok"] is True
    assert not old_tmp_sys.exists()
    assert not old_tmp_chk.exists()
    assert not lock_file.exists()
    assert fresh_tmp.exists()
    assert alive_tmp.exists()
    assert res["check"]["status"] == "green"


def test_fix_job_slots_stuck_vs_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.health_checks as hc
    import cli

    dead_pid = 999999123
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid) == os.getpid())

    stuck_sf = cli.get_lane_state_file("slot_3")
    stuck_sf.write_text(
        json.dumps({"lane": "slot_3", "status": "RUNNING", "pid": dead_pid, "job_type": "scan_ingest", "updated_epoch": time.time() - 120.0}),
        encoding="utf-8",
    )
    cli.get_lane_pause_file("slot_3").write_text('{"paused": true}', encoding="utf-8")

    live_sf = cli.get_lane_state_file("slot_1")
    live_sf.write_text(
        json.dumps({"lane": "slot_1", "status": "RUNNING", "pid": os.getpid(), "job_type": "tcdb_scrape", "updated_epoch": time.time() - 120.0}),
        encoding="utf-8",
    )

    chk = hc.check_job_slots()
    assert chk["status"] == "yellow"
    assert [s["slot"] for s in chk["stuck_slots"]] == ["slot_3"]

    st, res = hc.run_fix("job_slots", {"slot": "slot_3"})
    assert st == 200 and res["ok"] is True
    assert res["result"]["reset"] == ["slot_3"]
    assert not cli.get_lane_pause_file("slot_3").exists()
    assert json.loads(stuck_sf.read_text(encoding="utf-8"))["status"] == "INTERRUPTED"
    assert json.loads(live_sf.read_text(encoding="utf-8"))["status"] == "RUNNING"


def test_http_dispatch_health_and_market_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types
    import Core.health_checks as hc
    import launch_tabulas_hub as hub

    assert "/api/review/guided" in hub.DEV_AND_UNDO_ROUTE_PREFIXES

    st, body = hc.handle_ops_http_request("GET", "/api/health/full", {"force": ["1"]}, {})
    assert st == 200 and body["ok"] is True

    # Guarded C7 501 when valuation hook missing
    import Core
    fake_ve_empty = types.ModuleType("Core.valuation_engine")
    monkeypatch.setitem(sys.modules, "Core.valuation_engine", fake_ve_empty)
    monkeypatch.setattr(Core, "valuation_engine", fake_ve_empty, raising=False)
    st_501, body_501 = hc.handle_ops_http_request("GET", "/api/market/active-supply", {"sku": ["SKU1"]}, {})
    assert st_501 == 501 and body_501["error"] == "market_hook_unavailable"

    st_ref_501, body_ref_501 = hc.handle_ops_http_request("POST", "/api/market/active-supply/refresh", {}, {"limit": 5})
    assert st_ref_501 == 501 and body_ref_501["error"] == "market_hook_unavailable"

    # Guarded C7 200 when Worker 3 hooks present
    fake_ve = types.ModuleType("Core.valuation_engine")
    fake_ve.build_active_market_pricing = lambda sku, force=False: {"sku": sku, "query": "test", "active": {"active_count": 3}, "pricing": {"suggested_price": 5.0}}
    fake_ve.refresh_active_market_batch = lambda **kw: {"refreshed": 2, "skipped_cached": 1, "failed": 0, "calls_used_today": 2, "daily_budget": 100}
    monkeypatch.setitem(sys.modules, "Core.valuation_engine", fake_ve)
    monkeypatch.setattr(Core, "valuation_engine", fake_ve, raising=False)

    st_200, body_200 = hc.handle_ops_http_request("GET", "/api/market/active-supply", {"sku": ["SKU1"], "force": ["1"]}, {})
    assert st_200 == 200 and body_200["ok"] is True and body_200["sku"] == "SKU1"

    st_r200, body_r200 = hc.handle_ops_http_request("POST", "/api/market/active-supply/refresh", {}, {"limit": 10})
    assert st_r200 == 200 and body_r200["ok"] is True and body_r200["refreshed"] == 2
