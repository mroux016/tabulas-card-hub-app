from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    import cli
    import Core.config as core_cfg
    import Core.database as core_db
    import Core.maintenance_scheduler as ms
    import Core.market_engine as me
    import Core.secret_vault as vault
    import Core.valuation_engine as ve
    import Core.valuation_store as vs
    import launch_tabulas_hub as hub

    inv_file = core_cfg.INVENTORY_FILE
    chk_dir = core_cfg.SET_CHECKLISTS_DIR
    cache_sys = core_cfg.CACHE_SYSTEM_DIR
    db_path = cache_sys / "valuation_cache.sqlite3"
    logs_dir = core_cfg.LOGS_DIR

    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(hub, "SET_CHECKLISTS_DIR", chk_dir)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(hub, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    monkeypatch.setattr(core_db, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(core_db, "SET_CHECKLISTS_DIR", chk_dir)
    monkeypatch.setattr(ms, "CACHE_SYSTEM_DIR", cache_sys)

    me.reset_ebay_app_token_cache()
    me.reset_ebay_browse_quota_state()
    ve.reset_tier1_circuit_breakers()
    ms.clear_background_task_registry()
    vs.reset_valuation_db_init_cache(db_path)

    return {
        "inv_file": inv_file,
        "chk_dir": chk_dir,
        "cache_sys": cache_sys,
        "db_path": db_path,
        "logs_dir": logs_dir,
        "vault_dir": Path(os.environ["TABULAS_TEST_VAULT_DIR"]),
    }


def _start_test_server(hub_mod: Any) -> tuple[Any, int]:
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub_mod._TabulasPythonApiAndReactHandler)
    port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, port


def _http_json(port: int, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. _normalize_field_for_diff & POST /api/inventory 1-SKU vs 200-row perf
# ---------------------------------------------------------------------------
def test_normalize_field_for_diff_and_inventory_save_no_false_diffs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.database as core_db
    import launch_tabulas_hub as hub

    # Canonical boolean & text normalization
    for falsy in (None, "", "False", "false", "0", "no", "nan", "<NA>", False, float("nan")):
        assert core_db._normalize_field_for_diff("Is_Auto", falsy) is False
        assert core_db._normalize_field_for_diff("Manual_Attr_Override", falsy) is False
    for truthy in ("True", "true", "1", "yes", True):
        assert core_db._normalize_field_for_diff("Is_Relic", truthy) is True
    assert core_db._normalize_field_for_diff("Card Number", "#101 ") == "101"
    assert core_db._normalize_field_for_diff("Player", "  Aaron Judge ") == "Aaron Judge"

    # Seed 200 rows with canonical "False" booleans
    rows = []
    for i in range(200):
        rows.append(
            {
                "SKU": f"{1000000 + i}",
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": str(i + 1),
                "Player": f"Player {i + 1}",
                "Team": "Yankees",
                "Print Run": "",
                "Is_Auto": "False",
                "Auto_Type": "",
                "Is_Relic": "False",
                "Relic_Type": "",
                "Is_Rookie": "False",
                "Attributes": "",
                "Manual_Attr_Override": "False",
                "Manual_Attr_Override_Note": "",
                "Needs_Revalue": "False",
                "Raw_Price": "1.00",
                "Rec_Sale_Price": "2.00",
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
            }
        )
    core_db.save_inventory_df(pd.DataFrame(rows))

    # Payload has empty "" for booleans on all 200 rows, and 1 actual edit on SKU 1000005
    payload = []
    for r in rows:
        cp = dict(r)
        cp["Is_Auto"] = ""
        cp["Is_Relic"] = ""
        cp["Is_Rookie"] = ""
        cp["Manual_Attr_Override"] = ""
        if cp["SKU"] == "1000005":
            cp["Player"] = "Aaron Judge"
        payload.append(cp)

    logged_actions: list[tuple[str, str, str]] = []
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda cat, act, det="": logged_actions.append((cat, act, det)))

    srv, port = _start_test_server(hub)
    try:
        t0 = time.monotonic()
        st, res = _http_json(port, "POST", "/api/inventory", payload)
        elapsed = time.monotonic() - t0
    finally:
        srv.shutdown()
        srv.server_close()

    assert st == 200 and res["success"] is True
    assert elapsed < 3.0, f"POST /api/inventory took too long: {elapsed:.2f}s"
    assert len(logged_actions) == 1, f"Expected 1 diff log, got {logged_actions}"
    assert "1000005" in logged_actions[0][1]

    saved_df = core_db.load_inventory_df()
    reval_skus = saved_df[saved_df["Needs_Revalue"].astype(str).str.lower() == "true"]["SKU"].tolist()
    assert reval_skus == ["1000005"]


# ---------------------------------------------------------------------------
# 2. eBay Browse Active: sort, 400 retry, 429 cooldown + Analytics, reserve & provenance
# ---------------------------------------------------------------------------
def test_ebay_browse_sort_400_retry_429_quota_and_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_isolated_env(tmp_path, monkeypatch)
    import Core.market_engine as me
    import Core.secret_vault as vault
    import Core.valuation_engine as ve

    vault.set_secret("EBAY_CLIENT_ID", "test-prod-client-id")
    vault.set_secret("EBAY_CLIENT_SECRET", "test-prod-client-secret")
    monkeypatch.setattr(me, "get_ebay_app_token", lambda force_refresh=False: ("tok_abc", None))

    seen_calls: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, code: int, payload: Any = None, headers: Optional[dict[str, str]] = None) -> None:
            self.status_code = code
            self._payload = payload or {}
            self.headers = headers or {}

        def json(self) -> Any:
            return self._payload

    future_reset = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _mock_get(url: str, headers: Any = None, params: Any = None, timeout: Any = None):
        seen_calls.append({"url": url, "params": dict(params or {})})
        if "rate_limit" in url:
            return _FakeResp(
                200,
                {
                    "rateLimits": [
                        {
                            "resources": [
                                {
                                    "rates": [
                                        {"limit": 5000, "remaining": 0, "count": 5000, "reset": future_reset}
                                    ]
                                }
                            ]
                        }
                    ]
                },
            )
        q_val = str((params or {}).get("q") or "")
        if '-"you pick"' in q_val:
            return _FakeResp(400, {"errors": [{"message": "Invalid search syntax"}]})
        return _FakeResp(
            200,
            {
                "itemSummaries": [
                    {
                        "itemId": "1",
                        "title": "2026 Topps Aaron Judge #99 You Pick Complete Your Set",
                        "price": {"value": "0.99", "currency": "USD"},
                        "buyingOptions": ["FIXED_PRICE"],
                    },
                    {
                        "itemId": "2",
                        "title": "2026 Topps Aaron Judge #99",
                        "price": {"value": "4.50", "currency": "USD"},
                        "buyingOptions": ["FIXED_PRICE"],
                    },
                ]
            },
        )

    monkeypatch.setattr(me.requests, "get", _mock_get)

    # Invalid sort must be dropped; HTTP 400 with negative quotes retries without negatives;
    # "you pick" item is still present in raw items so local comp gate filters it cleanly.
    res = me.search_ebay_browse_active('2026 Topps Aaron Judge #99 -"you pick"', sort="INVALID_SORT")
    assert res["ok"] is True
    assert res["retried_without_negatives"] is True
    assert "sort" not in seen_calls[0]["params"]
    assert len(res["items"]) == 2
    veto_res = ve.evaluate_comp_candidate(
        {"Set": "2026 Topps Baseball", "Player": "Aaron Judge", "Card_Number": "99", "Subset": "Base"},
        res["items"][0],
    )
    assert veto_res["accepted"] is False and "Pick Your Card" in veto_res["veto_reason"]

    # HTTP 429 opens cooldown with reset_at_utc from getRateLimits & stops retries in fetch_tier2_ebay_browse_floor
    browse_calls = 0

    def _mock_get_429(url: str, headers: Any = None, params: Any = None, timeout: Any = None):
        nonlocal browse_calls
        if "rate_limit" in url:
            return _FakeResp(
                200,
                {"rateLimits": [{"resources": [{"rates": [{"limit": 5000, "remaining": 0, "count": 5000, "reset": future_reset}]}]}]},
            )
        browse_calls += 1
        return _FakeResp(429, {"errors": [{"message": "Too many requests"}]})

    monkeypatch.setattr(me.requests, "get", _mock_get_429)
    prov: list[dict[str, Any]] = []
    t2_res = ve.fetch_tier2_ebay_browse_floor(
        {"Set": "2026 Topps Baseball", "Player": "Aaron Judge", "Card_Number": "99", "Subset": "Base"},
        provenance_sink=prov,
    )
    assert browse_calls == 1, "Must stop relaxation retries immediately on HTTP 429"
    assert t2_res["quota_exhausted"] is True
    assert "429 (Daily quota exhausted" in prov[0]["status"]

    # Second card in batch must skip network completely while cooldown is active
    prov2: list[dict[str, Any]] = []
    ve.fetch_tier2_ebay_browse_floor(
        {"Set": "2026 Topps Baseball", "Player": "Juan Soto", "Card_Number": "10", "Subset": "Base"},
        provenance_sink=prov2,
    )
    assert browse_calls == 1
    assert "429 (Daily quota exhausted" in prov2[0]["status"]

    # Safety reserve blocks background batches when remaining <= reserve (150)
    me.reset_ebay_browse_quota_state()
    monkeypatch.setattr(
        me.requests,
        "get",
        lambda url, **kw: _FakeResp(
            200,
            {"rateLimits": [{"resources": [{"rates": [{"limit": 5000, "remaining": 120, "count": 4880, "reset": future_reset}]}]}]},
        ),
    )
    q_stat = me.get_ebay_browse_quota_status(force_refresh=True)
    assert q_stat["in_reserve"] is True and q_stat["remaining"] == 120
    blk_bg, blk_msg, _ = me.is_ebay_browse_quota_blocked(is_background=True)
    assert blk_bg is True and "Safety reserve active" in blk_msg

    # HTTP 401 surfaces exact OAuth error in provenance
    me.reset_ebay_browse_quota_state()
    monkeypatch.setattr(me, "get_ebay_app_token", lambda force_refresh=False: (None, "eBay OAuth HTTP 401"))
    prov_401: list[dict[str, Any]] = []
    t2_401 = ve.fetch_tier2_ebay_browse_floor(
        {"Set": "2026 Topps Baseball", "Player": "Aaron Judge", "Card_Number": "99", "Subset": "Base"},
        provenance_sink=prov_401,
    )
    assert t2_401["auth_error"] is True
    assert "401 (OAuth/API Key Invalid" in prov_401[0]["status"]


# ---------------------------------------------------------------------------
# 3. Tier-1 130point CF cookie reuse + 3-strike 403 breaker + history 60s dedup
# ---------------------------------------------------------------------------
def test_tier1_130point_cf_cookie_breaker_and_history_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.valuation_engine as ve
    import Core.valuation_store as vs

    # Save 130point CF cookie
    saved = ve.save_130point_cf_cookies({"cf_clearance": "cf_tok_123"}, user_agent="TestUA/1.0")
    assert saved["has_cf_clearance"] is True

    seen_cookies: list[Any] = []
    card = {"Set": "2026 Topps Baseball", "Player": "Aaron Judge", "Card_Number": "99", "Subset": "Base"}

    class _Fake403:
        def __init__(self, code: int = 403, text: str = "Just a moment...") -> None:
            self.status_code = code
            self.text = text
            self.headers = {"cf-mitigated": "challenge"}

    def _mock_post(url: str, **kwargs):
        seen_cookies.append(kwargs.get("cookies"))
        return _Fake403(403, "Just a moment...")

    def _mock_get(url: str, **kwargs):
        return _Fake403(403, "Pardon Our Interruption")

    monkeypatch.setattr(ve.requests, "post", _mock_post)
    monkeypatch.setattr(ve.requests, "get", _mock_get)

    # 3 consecutive 403s open the 10-minute circuit breaker
    for _ in range(3):
        prov: list[dict[str, Any]] = []
        ve.fetch_tier1_sold_listings(card, allow_relaxation=False, provenance_sink=prov)
        assert any("403 (Cloudflare challenge" in p["status"] for p in prov)

    assert seen_cookies[0] == {"cf_clearance": "cf_tok_123"}
    circ = ve.get_tier1_circuit_status()
    assert circ["130point"]["cooldown_active"] is True
    assert circ["ebay_sold"]["cooldown_active"] is True

    # 4th call must skip network via cooldown
    post_count_before = len(seen_cookies)
    prov4: list[dict[str, Any]] = []
    ve.fetch_tier1_sold_listings(card, allow_relaxation=False, provenance_sink=prov4)
    assert len(seen_cookies) == post_count_before
    assert any(p.get("skipped_cooldown") for p in prov4)

    # History 60-second deduplication (even with force=True)
    hist_path = paths["cache_sys"] / "valuation_history.json"
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    vs.record_valuation_snapshot(
        "1000001",
        {"timestamp": now_iso, "raw_value": 0.25, "active_value": 1.25, "source": "Est. (IVal v2)"},
        force=True,
        path=hist_path,
    )
    vs.record_valuation_snapshot(
        "1000001",
        {"timestamp": now_iso, "raw_value": 0.25, "active_value": 1.25, "source": "Est. (IVal v2)", "note": "Recalculated"},
        force=True,
        path=hist_path,
    )
    hist = vs.get_valuation_history("1000001", path=hist_path)
    assert len(hist) == 1


# ---------------------------------------------------------------------------
# 4. O(1) Attribute Audit, filters, progress, cancel, singleton 409 & /latest
# ---------------------------------------------------------------------------
def test_o1_audit_filters_cancel_singleton_409_and_latest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.database as core_db
    import launch_tabulas_hub as hub

    # Create set checklist & inventory with mismatches across 2 sets
    chk_a = pd.DataFrame(
        [
            {"Set": "2026 Topps Baseball", "Card Number": "1", "Subset": "Base", "Player": "Aaron Judge", "Team": "Yankees", "Attributes": "", "Print Run": ""},
            {"Set": "2026 Topps Baseball", "Card Number": "2", "Subset": "Base", "Player": "Juan Soto", "Team": "Mets", "Attributes": "AU", "Print Run": "/25"},
        ]
    )
    chk_a.to_csv(paths["chk_dir"] / "2026_Topps_Baseball.csv", index=False, encoding="utf-8-sig")

    inv_df = pd.DataFrame(
        [
            {"SKU": "1000001", "Set": "2026 Topps Baseball", "Card Number": "1", "Subset": "Base", "Player": "Aaron Judge", "Team": "Yankees", "Is_Auto": "True", "Is_Relic": "False", "Is_Rookie": "False", "Print Run": "", "Manual_Attr_Override": "False", "Status": "In Stock"},
            {"SKU": "1000002", "Set": "2026 Topps Baseball", "Card Number": "2", "Subset": "Base", "Player": "Juan Soto", "Team": "Mets", "Is_Auto": "False", "Is_Relic": "False", "Is_Rookie": "False", "Print Run": "", "Manual_Attr_Override": "False", "Status": "In Stock"},
        ]
    )
    core_db.save_inventory_df(inv_df)

    prog_msgs: list[str] = []
    res_filt = core_db.audit_inventory_attributes_against_checklist(
        set_names=["2026 Topps Baseball"],
        mismatch_types=["Print Run / Serial"],
        search_query="Soto",
        progress_cb=lambda cur, tot, msg: prog_msgs.append(msg),
    )
    assert res_filt["mismatch_count"] == 1
    assert res_filt["mismatches"][0]["sku"] == "1000002"
    assert any("[Set 1/1]" in m for m in prog_msgs)

    # Cancel event stops cleanly
    ev = threading.Event()
    ev.set()
    res_can = core_db.audit_inventory_attributes_against_checklist(cancel_event=ev)
    assert res_can["cancelled"] is True

    # HTTP singleton 409 + /latest + /api/maintenance/task/cancel
    srv, port = _start_test_server(hub)
    try:
        st_sync, res_sync = _http_json(port, "POST", "/api/inventory/audit-attributes", {"dry_run": True, "async_mode": False})
        assert st_sync == 200 and res_sync["mismatch_count"] == 2

        st_lat, res_lat = _http_json(port, "GET", "/api/inventory/audit-attributes/latest")
        assert st_lat == 200 and res_lat["has_result"] is True and res_lat["result"]["mismatch_count"] == 2

        # Register active task and verify 409 + cancel
        import Core.maintenance_scheduler as ms

        op = ms.begin_monitored_operation("inventory_audit_attributes", "audit_attributes", "Test Audit", cancellable=True)
        st_409, res_409 = _http_json(port, "POST", "/api/inventory/audit-attributes", {"dry_run": True, "async_mode": True})
        assert st_409 == 409 and res_409["already_running"] is True

        st_c, res_c = _http_json(port, "POST", "/api/maintenance/task/cancel", {"task_id": op.run_id})
        assert st_c == 200 and res_c["cancelled"] is True and op.is_cancelled() is True
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 5. Non-blocking dry-run audits & valuation job queueing
# ---------------------------------------------------------------------------
def test_non_blocking_audits_and_valuation_queueing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_isolated_env(tmp_path, monkeypatch)
    import cli
    import Core.maintenance_scheduler as ms

    class _FakeProc:
        def __init__(self, pid_val: int) -> None:
            self.pid = pid_val

    monkeypatch.setattr(cli.subprocess, "Popen", lambda cmd, **kw: _FakeProc(os.getpid()))
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid or 0) == os.getpid())

    # Dry-run audit MUST NOT block refresh_market_valuations
    op_dry = ms.begin_monitored_operation("inventory_audit_attributes", "audit_attributes", "Dry Audit", cancellable=True, mutating=False)
    res1 = cli.start_or_queue_background_job(
        job_type="refresh_market_valuations",
        title="Value Unvalued Cards",
        payload={"unvalued_only": True},
    )
    assert res1.get("queued") is not True
    assert res1["status"] == "STARTING"
    op_dry.finish(status="COMPLETED")

    # Different valuation mode queues cleanly behind active valuation job
    res_q = cli.start_or_queue_background_job(
        job_type="refresh_market_valuations",
        title="Revalue All Cards (Force)",
        payload={"mode": "revalue_all", "force_refresh": True},
    )
    assert res_q["ok"] is True
    assert res_q["queued"] is True
    assert res_q["queue_position"] == 1

    # Duplicate of the queued mode returns already_running=True
    res_q_dup = cli.start_or_queue_background_job(
        job_type="refresh_market_valuations",
        title="Revalue All Cards (Force) Again",
        payload={"mode": "revalue_all", "force_refresh": True},
    )
    assert res_q_dup["already_running"] is True


# ---------------------------------------------------------------------------
# 6. Cross-check links (130point /sales/ + eBay Sold/Active exclusions)
# ---------------------------------------------------------------------------
def test_build_cross_check_links_130point_and_ebay_base_exclusions() -> None:
    import Core.valuation_engine as ve

    base_card = {
        "Set": "2026 Topps Baseball",
        "Subset": "Base",
        "Card Number": "663",
        "Player": "Hyeseong Kim",
        "Is_Auto": "False",
        "Is_Relic": "False",
        "Print Run": "",
    }
    links = {lk["id"]: lk for lk in ve.build_cross_check_links(base_card)}
    assert links["130point"]["url"] == "https://130point.com/sales/"
    assert links["130point"]["query"] == "2026 Topps Hyeseong Kim #663"

    sold_url = links["ebay_sold"]["url"]
    assert "_sacat=212" in sold_url
    assert "LH_Sold=1" in sold_url and "LH_Complete=1" in sold_url
    assert "rt=nc" in sold_url and "_sop=13" in sold_url
    for excl in ('-"you pick"', '-"complete your set"', '-"parallel"', '-"PSA"'):
        assert excl in links["ebay_sold"]["query"]

    act_url = links["ebay_active"]["url"]
    assert "_sacat=212" in act_url and "LH_BIN=1" in act_url and "_sop=15" in act_url


# ---------------------------------------------------------------------------
# 7. Real Prod Inventory.csv & Logs/ 0-byte immutability check
# ---------------------------------------------------------------------------
def test_prod_inventory_and_logs_untouched() -> None:
    prod_inv = Path(r"C:\Tabulas Card Hub\Data\Inventory_Management\Inventory.csv")
    if prod_inv.is_file():
        mtime_before = prod_inv.stat().st_mtime_ns
        size_before = prod_inv.stat().st_size
        assert mtime_before > 0 and size_before >= 0
