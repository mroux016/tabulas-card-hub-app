from __future__ import annotations

import csv
import json
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------------------
# 1. True Dev/Sandbox Mode, Hybrid Read-Only Prod Overlay & Hard Write-Guard
# ------------------------------------------------------------------------------
def test_dev_sandbox_hybrid_overlay_write_guard_and_bat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg
    import Core.health_checks as hc

    assert cfg.APP_DIR.resolve() == REPO_ROOT.resolve()
    assert cfg.get_code_env() == "dev"

    bat_path = REPO_ROOT / "Launch_Tabulas_Dev.bat"
    assert bat_path.is_file()
    bat_txt = bat_path.read_text(encoding="utf-8")
    assert "--dev-sandbox" in bat_txt
    assert "--browser" not in bat_txt

    # Simulate isolated Prod roots + Sandbox_Data inside tmp_path
    prod_base = tmp_path / "ProdBase"
    prod_lib = tmp_path / "ProdLib"
    prod_arc = tmp_path / "ProdArc"
    sb_root = prod_base / "Sandbox_Data"
    for d in (
        prod_base / "Data" / "Checklists_and_Resources" / "Set_Checklists",
        prod_base / "Data" / "Inventory_Management",
        prod_base / "Cache" / "System",
        prod_base / "Logs",
        prod_lib / "Reference_Library",
        prod_lib / "_My_Collection",
        prod_arc,
    ):
        d.mkdir(parents=True, exist_ok=True)

    prod_chk = prod_base / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    prod_chk.write_text("Set,Subset,Card Number,Player\n2026 Topps,Base,1,Judge\n", encoding="utf-8")
    prod_inv = prod_base / "Data" / "Inventory_Management" / "Inventory.csv"
    prod_inv.write_text("SKU,Set,Subset_Parallel,Card_Number,Player,Status\n100001,2026 Topps,Base,1,Judge,In Stock\n", encoding="utf-8")

    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("TABULAS_CODE_ENV", "dev")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "1")
    monkeypatch.setattr(cfg, "BASE_DIR", prod_base)
    monkeypatch.setattr(cfg, "_INITIAL_BASE_DIR", prod_base)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", prod_lib)
    monkeypatch.setattr(cfg, "_INITIAL_SET_LIBRARY_ROOT", prod_lib)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", prod_arc)
    monkeypatch.setattr(cfg, "_INITIAL_ARCHIVE_DIR", prod_arc)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", sb_root)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", prod_base / "Cache" / "System" / "app_mode.json")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", True)
    monkeypatch.setitem(cfg.LIVE_PATH_CONSTANTS, "CHECKLIST_PATH", prod_chk)
    monkeypatch.setitem(cfg.LIVE_PATH_CONSTANTS, "INVENTORY_FILE", prod_inv)
    monkeypatch.setitem(cfg.LIVE_PATH_CONSTANTS, "DAILY_LOGS_ROOT", prod_base / "Logs")
    monkeypatch.setitem(cfg.LIVE_PATH_CONSTANTS, "LOGS_ROOT_DIR", prod_base / "Logs")

    # Apply hybrid overlay redirection on a scratch dict snapshot
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", prod_chk)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", prod_inv)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", prod_base / "Logs")
    changed = cfg._apply_sandbox_path_redirection()

    # Heavy reference assets stay pointed directly at Prod (NOT copied into Sandbox_Data)
    assert cfg.CHECKLIST_PATH == prod_chk
    assert not (sb_root / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv").exists()
    # Writable paths (Inventory, Logs, etc.) redirect into Sandbox_Data
    assert "INVENTORY_FILE" in changed
    assert "DAILY_LOGS_ROOT" in changed
    assert Path(cfg.INVENTORY_FILE).is_relative_to(sb_root)
    assert Path(cfg.DAILY_LOGS_ROOT).is_relative_to(sb_root)

    # Hard write-guard blocks any write targeting Prod while allowing Sandbox_Data
    with pytest.raises(PermissionError, match="Sandbox write-guard"):
        cfg.atomic_write_text(prod_chk, "BAD")
    with pytest.raises(PermissionError, match="Sandbox write-guard"):
        cfg.atomic_write_text(prod_inv, "BAD")

    # Copy-on-write copies lightweight Inventory.csv into Sandbox_Data without modifying Prod
    cow_dst = cfg.copy_on_write_from_prod(prod_inv, cfg.INVENTORY_FILE)
    assert cow_dst.is_file()
    assert "Judge" in cow_dst.read_text(encoding="utf-8")
    assert "Judge" in prod_inv.read_text(encoding="utf-8")

    st = hc.sandbox_status()
    assert st["code_env"] == "dev"
    assert st["data_mode"] == "sandbox"
    assert st["dev_sandbox_overlay"] is True


def test_environment_handoff_and_port_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg
    import launch_tabulas_hub as hub

    prod_app = tmp_path / "App"
    dev_app = tmp_path / "App_Sandbox"
    prod_app.mkdir()
    dev_app.mkdir()
    (prod_app / "launch_tabulas_hub.py").write_text("# prod\n", encoding="utf-8")
    (dev_app / "launch_tabulas_hub.py").write_text("# dev\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "PROD_APP_DIR", prod_app)
    monkeypatch.setattr(cfg, "DEV_SANDBOX_APP_DIR", dev_app)
    monkeypatch.setattr(hub, "_RESTART_IN_PROGRESS", False)
    monkeypatch.setattr(hub, "_ACTIVE_HTTP_SERVER", None)
    monkeypatch.setattr(hub, "_ACTIVE_WEBVIEW_WINDOW", None)

    spawned: list[str] = []
    exited: list[int] = []
    code, body = hub.request_environment_handoff(
        "dev",
        confirm=True,
        port=5123,
        spawn_fn=lambda: spawned.append("spawned"),
        exit_fn=lambda: exited.append(1),
        delay_seconds=0.0,
    )
    assert code == 200
    assert body["ok"] is True
    assert body["target_env"] == "dev"
    assert body["port"] == 5123
    monkeypatch.setattr(hub, "_RESTART_IN_PROGRESS", False)

    # Port availability check on an ephemeral free port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    assert hub.wait_for_port_available("127.0.0.1", free_port, timeout_s=1.0) is True


# ------------------------------------------------------------------------------
# 2. Scraper Proxies, Pre-Release Guard & Cloudflare Rotation / stash@{0}
# ------------------------------------------------------------------------------
def test_scraper_proxy_fail_fast_prerelease_and_stash_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.proxy_manager as pm
    import Core.scraper_engine as se

    # _match_configs_for_proxies must NOT return unrelated discovered configs
    matched = pm._match_configs_for_proxies(
        ["http://127.0.0.1:19999"],
        {"http://127.0.0.1:10808": "/tmp/wp1.conf"},
    )
    assert matched == {}

    # Dead proxy pool fails fast / auto-pauses cleanly without launching SeleniumBase
    sb_calls: list[int] = []
    monkeypatch.setattr(se, "load_scraper_settings", lambda: {"scraper_proxy_pool": ["http://127.0.0.1:19999"]})
    monkeypatch.setattr(se, "ensure_proxies_ready", lambda *_a, **_kw: {"healthy_proxies": [], "results": [], "profiles": {}})
    monkeypatch.setattr(se, "SB", lambda **_kw: sb_calls.append(1))
    monkeypatch.setattr(se, "_PAUSE_CHECK_CALLBACK", None)
    monkeypatch.setattr(se, "request_auto_pause", lambda *_a, **_kw: None)
    with pytest.raises(se.CloudflareEdgeBlockPaused, match="failed to load/validate"):
        se.connect_session()
    assert sb_calls == []

    # Pre-release HTML sentinel skips cleanly without overwriting existing local CSV
    prerelease_html = "<html><body><div>The checklist for this set is not yet available.</div></body></html>"
    assert se._is_tcdb_checklist_not_available_html(prerelease_html) is True

    set_chk_dir = tmp_path / "Set_Checklists"
    set_chk_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(se, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(se, "CACHE_CHECKPOINTS_DIR", tmp_path / "Checkpoints", raising=False)
    monkeypatch.setattr(se, "REFERENCE_TEMPLATES_DIR", tmp_path / "RefLib")

    df_empty, rows_empty = se.scrape_tcdb_checklist_set(
        SimpleNamespace(),
        "https://www.tcdb.com/ViewSet.cfm/sid/999999/2026-Future-Set",
        "2026 Future Set",
        prefetched_base_html=prerelease_html,
    )
    assert df_empty.empty
    assert rows_empty == []

    # stash@{0} soft-404 & invalid 200 image payload -> bad_payload_200
    class _Sess:
        headers = {"User-Agent": "TestUA"}

        def __init__(self, resp):
            self._resp = resp

        def get(self, *_a, **_kw):
            return self._resp

    soft404_resp = SimpleNamespace(
        status_code=200,
        url="https://www.tcdb.com/DefaultError404.aspx",
        headers={"Content-Type": "text/html"},
        text="Page not found",
        content=b"<html>Page not found</html>",
    )
    assert se.safe_get(_Sess(soft404_resp), "https://www.tcdb.com/Images/Large/Baseball/1-Fr.jpg", retries=1) is None

    bad200_resp = SimpleNamespace(
        status_code=200,
        url="https://www.tcdb.com/Images/Large/Baseball/1-Fr.jpg",
        headers={"Content-Type": "text/html"},
        text="<html>Not an image</html>",
        content=b"<html>Not an image</html>",
    )
    out_st: dict[str, Any] = {}
    res_bad = se._download_single_template_side(
        _Sess(bad200_resp),
        "https://www.tcdb.com/Images/Large/Baseball/1-Fr.jpg",
        "",
        "https://www.tcdb.com/",
        tmp_path / "card_F.jpg",
        outcome_out=out_st,
        allow_revalidate=False,
    )
    assert res_bad is None
    assert out_st["outcome"] == "bad_payload_200"
    assert out_st["transient_overload"] is True

    # CloudflareImageCircuitBreaker passes rotate_profile=True & preflight_image_url on re-auth
    reauth_calls: list[dict[str, Any]] = []
    cb = se.CloudflareImageCircuitBreaker(
        cooldown_schedule=(0.01,),
        sleep_fn=lambda _s: None,
        reauth_fn=lambda **kw: reauth_calls.append(kw),
    )
    action = cb.handle_block(403, "https://www.tcdb.com/Images/Large/1-Fr.jpg", SimpleNamespace())
    assert action == "retry"
    assert len(reauth_calls) == 1
    assert reauth_calls[0]["rotate_profile"] is True
    assert reauth_calls[0]["preflight_image_url"] == "https://www.tcdb.com/Images/Large/1-Fr.jpg"


# ------------------------------------------------------------------------------
# 3. Fast Completion & Purchase Planner
# ------------------------------------------------------------------------------
def test_fast_completion_and_purchase_planner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.market_engine as me

    comps_csv = tmp_path / "Market_Comps.csv"
    comps_csv.write_text(
        "Comp_Key,Set,Subset,Card Number,Player,Print Run,Ungraded,Valuation_Source\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(me, "MARKET_COMPS_CACHE_FILE", comps_csv)
    me._invalidate_market_comps_cache()

    chk_df = pd.DataFrame([
        {"Set": "2026 Topps", "Subset": "Base", "Card Number": "1", "Player": "Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": "2026 Topps", "Subset": "Base", "Card Number": "2", "Player": "Ohtani", "Team": "LAD", "Print Run": "", "Attributes": ""},
        {"Set": "2026 Topps", "Subset": "Gold", "Card Number": "1", "Player": "Judge", "Team": "NYY", "Print Run": "/2026", "Attributes": "SN"},
    ])
    inv_df = pd.DataFrame([
        {"Set": "2026 Topps", "Subset": "Base", "Card Number": "1", "Player": "Judge", "Status": "In Stock", "Hold_Tag": "For Sale"},
    ])

    all_res = me.compute_all_set_completion_modes(chk_df, inv_df, "2026 Topps", active_mode_idx=0)
    assert len(all_res["modes"]) == 5
    assert all_res["modes"][0]["owned_count"] == 1
    assert all_res["modes"][0]["total_count"] == 2
    assert len(all_res["owned_df"]) == 1
    assert len(all_res["missing_df"]) == 1

    buy_df, summary = me.generate_cards_to_buy_list(chk_df, inv_df, "2026 Topps", max_rows=1)
    assert summary["missing_count"] == 1
    assert len(buy_df) == 1
    assert buy_df.iloc[0]["Player"] == "Ohtani"
    assert "ebay.com" in buy_df.iloc[0]["eBay_Buy_Link"]


# ------------------------------------------------------------------------------
# 4. Neural Index Flat Decode, Force-Rebuild Fix & Phase Heartbeats
# ------------------------------------------------------------------------------
def test_neural_index_force_rebuild_and_phase_heartbeats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image
    import Core.neural_vision as nv

    ref_dir = tmp_path / "Reference_Library" / "2026_Topps"
    rev_dir = tmp_path / "_My_Collection"
    ref_dir.mkdir(parents=True, exist_ok=True)
    rev_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, 4):
        Image.new("RGB", (64, 90), (20 * i, 80, 140)).save(ref_dir / f"2026_Topps_Base_#{i}_Player{i}_CID{i}_F.png")

    cache_pkl = tmp_path / "neural_embeddings_v1.pkl"
    # Pre-seed an old stale cache file to verify force_rebuild doesn't detach embs on disk merge
    import pickle
    with open(cache_pkl, "wb") as fh:
        pickle.dump({"schema": nv.NEURAL_CACHE_SCHEMA_V25, "embeddings": {"stale_key": {"vec": np.zeros(4, dtype=np.float16)}}}, fh)

    monkeypatch.setattr(nv, "REFERENCE_TEMPLATES_DIR", tmp_path / "Reference_Library")
    monkeypatch.setattr(nv, "REVIEWED_CARDS_DIR", rev_dir)
    monkeypatch.setattr(nv, "NEURAL_EMBEDDINGS_CACHE_FILE", cache_pkl)
    monkeypatch.setattr(nv, "_MEM_EMBED_CACHE", None)
    monkeypatch.setattr(nv, "_MEM_EMBED_MTIME", -1.0)
    monkeypatch.setattr(nv, "_INDEX_CHECKPOINT_INTERVAL_ITEMS", 1)

    class _FakeEng:
        active_provider = "CPUExecutionProvider"
        model_path = Path("dinov2_vits14.onnx")
        is_ready = True

        def ensure_loaded(self) -> bool:
            return True

        def extract_descriptors_batch(self, crops_rgb, **_kw):
            out = []
            for _ in crops_rgb:
                v = np.ones(8, dtype=np.float32)
                out.append({"vec": v, "border_vec": v, "corner_vec": v, "center_vec": v, "color_foil_vec": v})
            return out

    monkeypatch.setattr(nv, "get_neural_embedding_engine", lambda load_now=True: _FakeEng())
    monkeypatch.setattr(nv, "load_compute_settings", lambda: {"enable_multiregion_neural": True, "neural_batch_size": 2})

    phases: list[str] = []
    res = nv.build_or_update_neural_embedding_index(
        batch_size=2,
        force_rebuild=True,
        phase_cb=lambda ph, _c, _t, _m: phases.append(ph),
    )
    assert res["success"] is True
    assert res["newly_embedded"] == 3
    assert res["total_cached"] == 3
    assert "loading_cache" in phases
    assert "scanning" in phases
    assert "embedding" in phases
    assert "final_saving" in phases

    reloaded = nv.load_neural_embeddings_cache(force_reload=True)
    assert "stale_key" not in reloaded["embeddings"]
    assert len(reloaded["embeddings"]) == 3


# ------------------------------------------------------------------------------
# 5. HTTP 402 Circuit-Breaker (Gemini + CardSight + Single Notification)
# ------------------------------------------------------------------------------
def test_http_402_billing_circuit_breaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.ai_comp_analyst as aca
    import Core.config as cfg
    import Core.secret_vault as sv
    import Core.valuation_engine as ve
    import Core.vision_grader as vg

    vg.reset_billing_circuit()
    notif_csv = tmp_path / "Notifications_History.csv"
    monkeypatch.setattr(cfg, "NOTIFICATIONS_HISTORY_CSV", notif_csv)
    monkeypatch.setattr(cfg, "LOGS_ROOT_DIR", tmp_path / "Logs")
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", tmp_path / "Logs")
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(tmp_path / "Vault"))
    monkeypatch.setattr(sv, "get_secret", lambda _k: sv.SecretValue("test-secret-do-not-leak"))
    monkeypatch.setattr(ve, "get_quota_status", lambda **_kw: {"gemini_grounded_search": {"remaining": 100}, "cardsight": {"remaining": 100}})

    # Gemini HTTP 402 trips immediately and blocks 2nd call with zero transport invocations
    gem_calls = [0]

    def _gem_402_transport(_req):
        gem_calls[0] += 1
        return {"status_code": 402}

    with pytest.raises(vg.BillingPaymentRequiredError, match="402"):
        aca.run_ai_deep_comp({"Set": "2026 Topps", "Card_Number": "1", "Player": "Judge"}, transport=_gem_402_transport)
    assert gem_calls[0] == 1
    assert vg.is_billing_circuit_open("gemini") is True

    with pytest.raises(vg.BillingPaymentRequiredError):
        aca.run_ai_deep_comp({"Set": "2026 Topps", "Card_Number": "2", "Player": "Ohtani"}, transport=_gem_402_transport)
    assert gem_calls[0] == 1  # 2nd call never hit transport

    # Notification CSV has exactly 1 Gemini billing row
    with open(notif_csv, "r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["Category"] == "Billing"
    assert "402" in rows[0]["Title"]

    # CardSight HTTP 402 trips immediately and blocks 2nd call
    from PIL import Image
    cs_calls = [0]

    def _cs_402_transport(*_a, **_kw):
        cs_calls[0] += 1
        return {"status_code": 402, "json": {"error": "payment required"}}

    im = Image.new("RGB", (60, 80), (10, 20, 30))
    r1 = vg.identify_card_with_cardsight_fallback(im, allow_cardsight=True, transport=_cs_402_transport)
    assert r1["error"] == "billing_payment_required"
    assert cs_calls[0] == 1
    r2 = vg.identify_card_with_cardsight_fallback(im, allow_cardsight=True, transport=_cs_402_transport)
    assert r2["error"] == "billing_payment_required"
    assert cs_calls[0] == 1
    vg.reset_billing_circuit()


# ------------------------------------------------------------------------------
# 6. Quiet Health Checks & /api/multifeeds/quarantined Cache + 304 + Prewarm
# ------------------------------------------------------------------------------
def test_quiet_health_checks_and_quarantined_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.health_checks as hc

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "0")
    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")
    assert hc.network_probes_disabled() is True

    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "0")
    monkeypatch.setattr(hc.shutil, "which", lambda _n: "tailscale")
    monkeypatch.setattr(
        hc,
        "_subprocess_run",
        lambda *_a, **_kw: SimpleNamespace(stdout=json.dumps({"BackendState": "Stopped", "Self": {"Online": False, "TailscaleIPs": []}})),
    )
    ts_stopped = hc.check_tailscale()
    assert ts_stopped["status"] == "disabled"
    assert "stopped" in ts_stopped["message"].lower()

    monkeypatch.setattr(requests, "head", lambda *_a, **_kw: SimpleNamespace(status_code=403, headers={"Server": "cloudflare"}))
    tcdb_cf = hc.check_tcdb_reachability()
    assert tcdb_cf["status"] == "green"

    # Prewarm state helper + /api/multifeeds/quarantined RAM cache + 304 + invalidation
    import Core.global_scan_queue as gsq
    import launch_tabulas_hub as hub

    st_pw = hub._get_cache_prewarm_status()
    assert st_pw["ok"] is True
    assert set(st_pw["steps"].keys()) == {"inventory", "directory", "checklist"}

    mf_calls = [0]

    def _fake_list_mf(**_kw):
        mf_calls[0] += 1
        return {"ok": True, "items": [{"id": "mf1"}], "count": 1}

    monkeypatch.setattr(gsq, "list_quarantined_multifeeds", _fake_list_mf)
    hub._invalidate_quarantined_multifeeds_cache()
    d1, etag1 = hub._get_quarantined_multifeeds_cached()
    d2, etag2 = hub._get_quarantined_multifeeds_cached()
    assert mf_calls[0] == 1
    assert etag1 and etag1 == etag2
    assert d1 == d2

    # Handler returns 304 Not Modified when If-None-Match matches ETag
    class _MfH(hub._TabulasPythonApiAndReactHandler):
        def __init__(self, inm: str):
            self.path = "/api/multifeeds/quarantined"
            self.headers = {"If-None-Match": inm}
            self.status_code = None
            self.sent_headers: dict[str, str] = {}

        def send_response(self, code, message=None):
            self.status_code = code

        def send_header(self, k, v):
            self.sent_headers[k] = v

        def end_headers(self):
            pass

    h304 = _MfH(etag1)
    h304._do_get_inner()
    assert h304.status_code == 304
    assert mf_calls[0] == 1

    hub._bump_revision("batches")
    _d3, _etag3 = hub._get_quarantined_multifeeds_cached()
    assert mf_calls[0] == 2
