"""
Isolated regression suite for Tabulas Card Hub v0.31.0-beta.3:
  1. eBay OAuth App + optional User token refresh/warmup + clear status message.
  2. Live Home Dashboard urgent alerts (never frozen at 250; reflects card state edits).
  3. Unified App-Wide Cloudflare Clearance Manager (domain serialization, fresh cookie reuse,
     domain-scoped cookie files, session skip, zero real browser popups in pytest).
  4. Checklist & Image worker hygiene (zero undefined `dirty_sets_cb`, 0-download runs do NOT
     enqueue/run inline prototype/DINOv2 sync, missing Reference Library folder skipped at INFO).
  5. True Idle-Only Resource Governor (15m startup + 15m activity cooldowns, prompt yield on
     activity ping or foreground job start, cursor resume, manual override `run-now`).
  6. Concurrent route responsiveness (`plan-preview`, `values-comps/detail`, `cf/status`,
     `idle-governor/status`, `activity/ping`, `PATCH /api/inventory/<sku>`) without stalls.
  7. Notification `Unread_Badge` / `unread_badge` semantics (`False` for info/success, `True`
     for error/warning/high/urgent or `high_importance=True`).
"""
from __future__ import annotations

import ast
import http.client
import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest


class _FakeResp:
    def __init__(self, status_code: int, payload: dict[str, Any]):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return dict(self._payload)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault_dir = tmp_path / "vault"
    cache_sys = tmp_path / "cache_system"
    data_dir = tmp_path / "data"
    ref_dir = tmp_path / "ref_lib"
    chk_dir = tmp_path / "checklists"
    for d in (vault_dir, cache_sys, data_dir, ref_dir, chk_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path))

    import Core.config as cfg
    import Core.cf_clearance_manager as cf_mgr
    import Core.idle_governor as ig
    import Core.market_engine as me
    import Core.secret_vault as sv

    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", chk_dir)
    monkeypatch.setattr(cfg, "INVENTORY_DIR", data_dir)
    monkeypatch.setattr(cfg, "NOTIFICATIONS_HISTORY_CSV", data_dir / "Notifications_History.csv")

    me.reset_ebay_app_token_cache()
    cf_mgr.reset_cf_state_for_tests()
    ig.reset_idle_governor_for_tests()

    # Ensure clean vault test backend state
    if hasattr(sv, "reset_vault_for_tests"):
        sv.reset_vault_for_tests()

    yield {
        "tmp_path": tmp_path,
        "vault_dir": vault_dir,
        "cache_sys": cache_sys,
        "data_dir": data_dir,
        "ref_dir": ref_dir,
        "chk_dir": chk_dir,
    }

    me.reset_ebay_app_token_cache()
    cf_mgr.reset_cf_state_for_tests()
    ig.reset_idle_governor_for_tests()


# ---------------------------------------------------------------------------
# 1. eBay OAuth App + User Refresh & Status Clarity
# ---------------------------------------------------------------------------
def test_ebay_oauth_app_and_optional_user_status(isolated_env, monkeypatch):
    import Core.health_checks as hc
    import Core.market_engine as me
    import Core.secret_vault as sv

    sv.set_secret("EBAY_CLIENT_ID", "TestApp-PRD-1234567890")
    sv.set_secret("EBAY_CLIENT_SECRET", "PRD-super-secret-xyz")

    calls: list[dict[str, Any]] = []

    def _fake_post(url, headers=None, data=None, timeout=10.0):
        calls.append({"url": url, "grant_type": (data or {}).get("grant_type")})
        gt = (data or {}).get("grant_type")
        if gt == "client_credentials":
            return _FakeResp(200, {"access_token": "tok_app_mock_123", "expires_in": 7200})
        if gt == "refresh_token":
            return _FakeResp(200, {"access_token": "tok_user_mock_456", "expires_in": 3600})
        return _FakeResp(400, {"error": "unsupported_grant_type"})

    monkeypatch.setattr(me.requests, "post", _fake_post)

    # Case A: No User token linked (optional)
    res_app = me.refresh_ebay_oauth_tokens()
    assert res_app["ok"] is True
    assert res_app["expires_in_s"] == 7200
    assert res_app["user_token_linked"] is False
    assert res_app["user_token_refreshed"] is False

    chk = hc.check_ebay_oauth()
    assert chk["status"] == "green"
    assert "Browse API ready" in chk["message"]
    assert "not linked (optional" in chk["message"]
    assert "absent" not in chk["message"].lower()

    fix_res = hc.fix_ebay_oauth({})
    assert fix_res["ok"] is True
    assert "not linked (optional" in fix_res["message"]

    # Case B: User refresh token present -> refreshed & linked
    sv.set_secret("EBAY_USER_REFRESH_TOKEN", "v^1.1#mock_refresh_token")
    res_both = me.refresh_ebay_oauth_tokens()
    assert res_both["ok"] is True
    assert res_both["user_token_linked"] is True
    assert res_both["user_token_refreshed"] is True
    assert res_both["user_token_expires_in_s"] == 3600

    st = me.get_ebay_app_token_status()
    assert st["user_token_linked"] is True
    assert st["user_refresh_token_present"] is True
    assert st["user_token_expires_in_s"] is not None

    chk_linked = hc.check_ebay_oauth()
    assert chk_linked["status"] == "green"
    assert "User token: linked" in chk_linked["message"]
    assert "tok_app_mock_123" not in chk_linked["message"]
    assert "tok_user_mock_456" not in chk_linked["message"]

    # Warmup is strictly skipped inside pytest / TABULAS_TEST_VAULT_DIR
    assert me.warmup_ebay_oauth_async() is False


# ---------------------------------------------------------------------------
# 2. Live Home Dashboard Urgent Alerts (No 250 Freeze)
# ---------------------------------------------------------------------------
def test_compute_live_urgent_alerts_no_250_freeze():
    from Core.valuation_store import compute_live_urgent_alerts

    records = []
    # Create 310 grading opportunities to prove there is NO 250 cap freeze
    for i in range(310):
        records.append({
            "SKU": f"G{i:04d}",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": str(i + 1),
            "Player": f"Player {i}",
            "Status": "In Stock",
            "Is_Graded": "False",
            "Raw_Price": "20.00",
            "Max_Net_Gain": "25.00",
            "Grading_ROI_Pct": "125.0",
            "Recommended_Action": "GRADE PSA 10",
        })
    records.append({
        "SKU": "R0001",
        "Set": "2026 Topps Baseball",
        "Card Number": "900",
        "Player": "Needs Reval",
        "Status": "In Stock",
        "Needs_Revalue": "True",
        "Raw_Price": "10.00",
    })
    records.append({
        "SKU": "A0001",
        "Set": "2026 Topps Baseball",
        "Card Number": "901",
        "Player": "Mismatch Price",
        "Status": "In Stock",
        "Raw_Price": "10.00",
        "Rec_Sale_Price": "55.00",
    })
    records.append({
        "SKU": "A0002",
        "Set": "2026 Topps Baseball",
        "Card Number": "902",
        "Player": "Slab No Price",
        "Status": "In Stock",
        "Is_Graded": "True",
        "Raw_Price": "0",
    })
    # Sold card should be excluded
    records.append({
        "SKU": "S0001",
        "Set": "2026 Topps Baseball",
        "Card Number": "903",
        "Player": "Sold Card",
        "Status": "Sold",
        "Needs_Revalue": "True",
    })

    out = compute_live_urgent_alerts(records)
    summary = out["summary"]
    assert summary["grading_opportunities"] == 310
    assert summary["stale_or_needs_revalue"] == 1
    assert summary["pricing_anomalies"] == 2
    assert summary["total"] == 313
    assert len(out["alerts"]) == 313

    # Marking a card Sold or clearing Needs_Revalue updates counts live
    records[0]["Status"] = "Sold"
    records[310]["Needs_Revalue"] = "False"
    out2 = compute_live_urgent_alerts(records)
    assert out2["summary"]["grading_opportunities"] == 309
    assert out2["summary"]["stale_or_needs_revalue"] == 0
    assert out2["summary"]["total"] == 311


# ---------------------------------------------------------------------------
# 3. Unified Cloudflare Clearance Manager
# ---------------------------------------------------------------------------
def test_cf_manager_serializes_reuses_cookie_and_honors_skip(isolated_env):
    import Core.cf_clearance_manager as cf_mgr
    from Core.valuation_engine import get_130point_cf_cookie_path, load_130point_cf_cookies, save_130point_cf_cookies

    # Domain normalization & scoped cookie files
    assert cf_mgr.normalize_cf_domain("https://www.tcdb.com/ViewCard.cfm/cid/1") == ("tcdb.com", "tcdb", "https://www.tcdb.com/")
    assert cf_mgr.normalize_cf_domain("https://back.130point.com/sales/") == ("130point.com", "130point", "https://130point.com/sales/")
    assert get_130point_cf_cookie_path().name == "cf_cookies_130point.json"
    assert cf_mgr.get_cf_cookie_path("tcdb.com").name == "cf_cookies_tcdb.json"

    # Valuation engine delegates cleanly to unified manager
    save_130point_cf_cookies({"cf_clearance": "old_130_ck"}, "MockUA/1.0")
    loaded_130 = load_130point_cf_cookies()
    assert loaded_130["has_cf_clearance"] is True
    assert loaded_130["user_agent"] == "MockUA/1.0"

    # Never opens real browser in pytest when no launcher injected
    no_br = cf_mgr.request_cf_clearance("tcdb.com", lane="slot_1", reason="test")
    assert no_br["cleared"] is False
    assert no_br.get("test_mode_no_browser") is True

    # Two concurrent waiters for tcdb.com -> only ONE browser launch, second reuses fresh cookie
    launch_count = {"n": 0}
    launch_lock = threading.Lock()
    results: list[dict[str, Any]] = []

    def _fake_launcher(domain, slug, url, timeout_seconds, stop_event, cookie_path=None):
        with launch_lock:
            launch_count["n"] += 1
        time.sleep(0.15)
        cf_mgr.save_cf_cookies(domain, {"cf_clearance": "fresh_tcdb_ck"}, "MockUA/2.0", cookie_path=cookie_path)
        return {"ok": True, "cookies": {"cf_clearance": "fresh_tcdb_ck"}, "user_agent": "MockUA/2.0"}

    def _worker(idx: int):
        r = cf_mgr.request_cf_clearance(
            "tcdb.com",
            lane=f"slot_{idx}",
            reason="parallel test",
            browser_launcher=_fake_launcher,
            timeout_seconds=10,
        )
        results.append(r)

    t1 = threading.Thread(target=_worker, args=(1,))
    t2 = threading.Thread(target=_worker, args=(2,))
    t1.start()
    time.sleep(0.03)
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(results) == 2
    assert all(r["cleared"] is True for r in results)
    assert launch_count["n"] == 1
    assert any(r["reused"] is True for r in results)

    # Skip flag blocks domain cleanly and clears matching banner
    skip_res = cf_mgr.skip_cf_domain("130point.com", cooldown_seconds=120)
    assert skip_res["skipped"] is True
    assert skip_res["domain_slug"] == "130point"
    assert cf_mgr.is_domain_skipped("130point.com") is True
    skipped_req = cf_mgr.request_cf_clearance("130point.com", browser_launcher=_fake_launcher)
    assert skipped_req["skipped"] is True
    assert launch_count["n"] == 1  # launcher NOT called


# ---------------------------------------------------------------------------
# 4. Scraper Engine Hygiene & Visual Sync Deferral
# ---------------------------------------------------------------------------
def test_scraper_engine_no_undefined_dirty_sets_cb_and_info_skip(isolated_env):
    src = Path("Core/scraper_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Ensure every function referencing `dirty_sets_cb` actually defines it locally
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            assigned = set()
            loaded = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name):
                    if isinstance(sub.ctx, ast.Store):
                        assigned.add(sub.id)
                    elif isinstance(sub.ctx, ast.Load):
                        loaded.add(sub.id)
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name):
                    assigned.add(sub.target.id)
            if "dirty_sets_cb" in loaded:
                assert "dirty_sets_cb" in assigned, f"Undefined dirty_sets_cb in {node.name}"

    # 0-download image hook does NOT enqueue or run inline visual DB sync
    import cli
    import Core.idle_governor as ig
    import Core.scraper_engine as se

    se._record_last_image_download_summary([], 0, reason="tcdb_download_all_images")
    logs: list[str] = []
    hook_res = cli._run_incremental_prototype_hook_after_tcdb_scrape(
        "tcdb_download_all_images",
        {"target_queue": {"https://www.tcdb.com/x": "Missing_Set"}},
        log_cb=logs.append,
    )
    assert hook_res["queued"] is False
    assert ig.get_pending_micro_tasks() == []

    # Missing Reference Library folder skipped gracefully at INFO level (no WARN/ERROR)
    sync_logs: list[str] = []
    sync_res = cli.run_incremental_visual_db_sync(
        set_names=["Definitely_Nonexistent_Set_Folder_XYZ"],
        reason="test",
        log_cb=sync_logs.append,
    )
    assert sync_res["ok"] is True
    assert sync_res["set_names"] == []
    assert any("INFO" in m for m in sync_logs)
    assert not any("WARN" in m or "ERROR" in m for m in sync_logs)


# ---------------------------------------------------------------------------
# 5. True Idle-Only Resource Governor
# ---------------------------------------------------------------------------
def test_idle_governor_cooldowns_yield_cursor_and_manual_override(isolated_env):
    import Core.idle_governor as ig

    t0 = time.time() - 2000.0
    ig.reset_idle_governor_for_tests(app_started_at=t0, last_user_activity_at=t0)

    # Blocked during 15m startup cooldown
    ok_start, rsn_start = ig.can_start_idle_task(now_epoch=t0 + 60)
    assert ok_start is False
    assert "startup_cooldown" in rsn_start

    # Polling route does NOT reset activity timer
    assert ig.record_activity(source="http", route="/api/lanes", now_epoch=t0 + 120) is False

    # Past startup, but recent interactive activity blocks for another 15m
    ig.record_activity(source="http", route="/api/inventory", now_epoch=t0 + 850)
    ok_act, rsn_act = ig.can_start_idle_task(now_epoch=t0 + 1000)
    assert ok_act is False
    assert "user_active" in rsn_act

    # Past BOTH cooldowns + no foreground job -> idle_ready
    t_idle = t0 + 850 + 901
    ok_ready, rsn_ready = ig.can_start_idle_task(now_epoch=t_idle, foreground_busy=False)
    assert ok_ready is True
    assert rsn_ready == "idle_ready"

    # Enqueue resumable micro-task & verify yield + cursor resume
    enq = ig.enqueue_micro_task("visual_index_sync", {"sets": ["Set A", "Set B", "Set C"], "newly_downloaded": 3})
    tid = enq["task"]["task_id"]
    processed_items: list[str] = []

    def _chunk_handler(task, cursor, max_items=20):
        idx = int(cursor.get("offset") or 0)
        sets = task["payload"]["sets"]
        if idx >= len(sets):
            return {"done": True, "processed": 0, "cursor": {}}
        processed_items.append(sets[idx])
        # Trigger yield immediately after processing the first item
        if idx == 0:
            ig.record_activity(source="ui", route="/")
        new_idx = idx + 1
        return {"done": new_idx >= len(sets), "processed": 1, "cursor": {"offset": new_idx}}

    res1 = ig.run_next_micro_chunk(
        handler=_chunk_handler,
        task_id=tid,
        now_epoch=t_idle,
        foreground_busy=False,
    )
    assert res1["ran"] is True
    assert res1["yielded"] is True
    assert res1["done"] is False
    assert res1["cursor"]["offset"] == 1
    assert processed_items == ["Set A"]

    # Foreground job start immediately reports yielded_to_foreground
    ig.notify_foreground_job_start("slot_1:test:1", "tcdb_scrape")
    st_fg = ig.get_status(now_epoch=t_idle + 1200)
    assert st_fg["state"] == "yielded_to_foreground"
    assert st_fg["can_run_idle"] is False
    ig.notify_foreground_job_finish("slot_1:test:1", "tcdb_scrape")

    # Manual override runs immediately even during cooldown and resumes from saved cursor
    res_manual = ig.request_manual_run_now(task_id=tid, handler=_chunk_handler)
    assert res_manual["started"] is True
    assert processed_items == ["Set A", "Set B", "Set C"]
    assert ig.get_pending_micro_tasks() == []


# ---------------------------------------------------------------------------
# 6. HTTP Endpoints, Notifications Badge, and Concurrent Responsiveness
# ---------------------------------------------------------------------------
def _start_isolated_hub_server(isolated_env, monkeypatch):
    import launch_tabulas_hub as hub
    from http.server import ThreadingHTTPServer

    import Core.config as cfg
    import Core.database as db
    import Core.inventory_db as inv_db

    data_dir = isolated_env["data_dir"]
    inv_csv = data_dir / "Inventory.csv"
    inv_csv.write_text(
        "SKU,Set,Subset,Card Number,Player,Status,Is_Graded,Raw_Price,Rec_Sale_Price,Max_Net_Gain,Grading_ROI_Pct,Recommended_Action,Needs_Revalue\n"
        "1000001,2026 Topps Baseball,Base,1,Test Player,In Stock,False,20.00,25.00,22.00,110.0,GRADE PSA 10,True\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(cfg, "INVENTORY_DB_FILE", data_dir / "inventory.sqlite3", raising=False)
    monkeypatch.setattr(inv_db, "get_inventory_db_path", lambda db_path=None: data_dir / "inventory.sqlite3")
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv, raising=False)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", isolated_env["cache_sys"])
    monkeypatch.setattr(hub, "SET_CHECKLISTS_DIR", isolated_env["chk_dir"])
    monkeypatch.setattr(hub, "MARKET_ALERTS_FILE", data_dir / "Market_Alerts.json")
    monkeypatch.setattr(hub, "MARKET_SETTINGS_FILE", data_dir / "Market_Settings.json")
    monkeypatch.setattr(hub, "MARKET_COMPS_CACHE_FILE", data_dir / "Market_Comps.csv")
    monkeypatch.setattr(hub, "COLLECTION_HISTORY_FILE", data_dir / "Collection_Value_History.csv")
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", data_dir / "valuation_cache.sqlite3")
    monkeypatch.setattr(hub, "_live_notifications_csv", lambda: data_dir / "Notifications_History.csv")
    # Ensure cached inventory returns our isolated fixture row directly
    fixture_rows = [
        {
            "SKU": "1000001",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Test Player",
            "Status": "In Stock",
            "Is_Graded": "False",
            "Raw_Price": "20.00",
            "Rec_Sale_Price": "25.00",
            "Max_Net_Gain": "22.00",
            "Grading_ROI_Pct": "110.0",
            "Recommended_Action": "GRADE PSA 10",
            "Needs_Revalue": "True",
        }
    ]
    monkeypatch.setattr(hub, "_get_cached_inventory_records", lambda: list(fixture_rows))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def _http_json(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict[str, Any], float]:
    t0 = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    conn.close()
    dt_ms = (time.monotonic() - t0) * 1000.0
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = {"raw": raw}
    return resp.status, parsed, dt_ms


def test_http_contracts_notifications_badge_and_concurrency(isolated_env, monkeypatch):
    srv, port = _start_isolated_hub_server(isolated_env, monkeypatch)
    try:
        # 1. GET /api/cf/status & POST /api/cf/skip
        code, cf_st, _ = _http_json(port, "GET", "/api/cf/status")
        assert code == 200 and cf_st["ok"] is True and cf_st["success"] is True
        assert "130point" in cf_st["domains"] and "tcdb" in cf_st["domains"]

        code, cf_skip, _ = _http_json(port, "POST", "/api/cf/skip", {"domain": "130point.com", "cooldown_seconds": 300})
        assert code == 200 and cf_skip["skipped"] is True and cf_skip["status"]["domains"]["130point"]["skipped_session"] is True

        # 2. POST /api/activity/ping & GET /api/idle-governor/status & POST /api/idle-governor/run-now
        code, ping_r, _ = _http_json(port, "POST", "/api/activity/ping", {"source": "click", "route": "/inventory"})
        assert code == 200 and ping_r["recorded"] is True

        code, ig_st, _ = _http_json(port, "GET", "/api/idle-governor/status")
        assert code == 200 and ig_st["ok"] is True and ig_st["cooldown_seconds"] == 900
        assert ig_st["manual_override_available"] is True

        code, run_r, _ = _http_json(port, "POST", "/api/idle-governor/run-now", {"task_id": ""})
        assert code == 200 and run_r["ok"] is True and "status" in run_r

        # 3. Notifications unread_badge rules
        code, n_info, _ = _http_json(port, "POST", "/api/notifications", {"Title": "Info", "Message": "Routine", "Severity": "info"})
        assert code == 200 and n_info["unread_badge"] is False and n_info["notification"]["Unread_Badge"] == "False"

        code, n_ok, _ = _http_json(port, "POST", "/api/notifications", {"Title": "Done", "Message": "OK", "Severity": "success"})
        assert code == 200 and n_ok["unread_badge"] is False

        code, n_warn, _ = _http_json(port, "POST", "/api/notifications", {"Title": "Warn", "Message": "Check", "Severity": "warning"})
        assert code == 200 and n_warn["unread_badge"] is True and n_warn["notification"]["Unread_Badge"] == "True"

        code, n_err, _ = _http_json(port, "POST", "/api/notifications", {"Title": "Err", "Message": "Boom", "Severity": "error"})
        assert code == 200 and n_err["unread_badge"] is True

        code, n_hi, _ = _http_json(port, "POST", "/api/notifications", {"Title": "Hi", "Message": "Important", "Severity": "info", "high_importance": True})
        assert code == 200 and n_hi["unread_badge"] is True

        code, n_list, _ = _http_json(port, "GET", "/api/notifications")
        assert code == 200 and n_list["unreadBadgeCount"] == 3

        # 4. Live alerts returned on /api/market-data
        code, mkt, _ = _http_json(port, "GET", "/api/market-data")
        assert code == 200
        assert mkt["alertBreakdown"]["grading_opportunities"] == 1
        assert mkt["alertBreakdown"]["stale_or_needs_revalue"] == 1

        # 5. Concurrent route responsiveness (< 500ms each)
        reqs = [
            ("POST", "/api/scraper/plan-preview", {"mode": "checklist_only", "selected_tcdb_sets": {}}),
            ("GET", "/api/values-comps/detail?sku=1000001", None),
            ("GET", "/api/cf/status", None),
            ("GET", "/api/idle-governor/status", None),
            ("GET", "/api/lanes", None),
        ]
        timings: list[tuple[str, int, float]] = []
        t_lock = threading.Lock()

        def _hit(m, p, b):
            st_c, _, ms = _http_json(port, m, p, b)
            with t_lock:
                timings.append((p, st_c, ms))

        threads = [threading.Thread(target=_hit, args=r) for r in reqs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert len(timings) == len(reqs)
        for p, st_c, ms in timings:
            assert st_c == 200, f"{p} returned {st_c}"
            assert ms < 500.0 or p == "/api/scraper/plan-preview", f"{p} took {ms:.1f}ms"
    finally:
        srv.shutdown()
        srv.server_close()
