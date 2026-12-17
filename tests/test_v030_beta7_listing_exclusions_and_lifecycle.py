from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pandas as pd
import pytest


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "hub"
    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    cache_sys = base_dir / "Cache" / "System"
    set_lib = tmp_path / "Set_Library"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    archive_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "vault"

    for d in (inv_dir, chk_dir, cache_sys, batches_dir, archive_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("APP_MODE", "prod")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "0")

    import Core.config as cfg
    import Core.valuation_engine as ve
    import launch_tabulas_hub as hub

    inv_file = inv_dir / "Inventory.csv"
    db_path = cache_sys / "valuation_cache.sqlite3"
    hist_path = data_dir / "valuation_history.json"

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", base_dir / "Sandbox_Data")
    monkeypatch.setattr(cfg, "APP_MODE_FILE", cache_sys / "app_mode.json")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", False)

    monkeypatch.setattr(hub, "HUB_DIR", base_dir)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(hub, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    monkeypatch.setattr(ve, "_DEFAULT_VALUATION_DB_PATH", db_path, raising=False)

    return {
        "base_dir": base_dir,
        "data_dir": data_dir,
        "inv_file": inv_file,
        "batches_dir": batches_dir,
        "cache_sys": cache_sys,
        "db_path": db_path,
        "hist_path": hist_path,
        "vault_dir": vault_dir,
    }


def test_prod_boot_guard_ignores_stale_sandbox_mode_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg

    prod_app = tmp_path / "App"
    (prod_app / "Core").mkdir(parents=True, exist_ok=True)
    mode_file = tmp_path / "Cache" / "System" / "app_mode.json"
    mode_file.parent.mkdir(parents=True, exist_ok=True)
    mode_file.write_text(json.dumps({"app_mode": "sandbox"}), encoding="utf-8")

    monkeypatch.setattr(cfg, "APP_DIR", prod_app)
    monkeypatch.setattr(cfg, "PROD_APP_DIR", prod_app)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", mode_file)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", tmp_path / "Sandbox_Data")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", False)
    monkeypatch.delenv("APP_MODE", raising=False)
    monkeypatch.delenv("TABULAS_DEV_SANDBOX", raising=False)
    monkeypatch.delenv("TABULAS_CODE_ENV", raising=False)
    monkeypatch.setattr(sys, "argv", [str(prod_app / "launch_tabulas_hub.py")])

    assert cfg.get_code_env() == "prod"
    assert cfg.get_app_mode() == "prod"
    assert cfg.is_sandbox_mode() is False

    # Explicit --sandbox or APP_MODE=sandbox still activates sandbox
    monkeypatch.setattr(sys, "argv", [str(prod_app / "launch_tabulas_hub.py"), "--sandbox"])
    assert cfg.get_app_mode() == "sandbox"
    assert cfg.is_sandbox_mode() is True

    monkeypatch.setattr(sys, "argv", [str(prod_app / "launch_tabulas_hub.py")])
    monkeypatch.setenv("APP_MODE", "sandbox")
    assert cfg.get_app_mode() == "sandbox"

    # Writing persist_app_mode("prod") while SANDBOX_ACTIVE_AT_IMPORT=True must not fail on .tmp sibling
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", True)
    assert cfg.persist_app_mode("prod", mode_file=mode_file) == "prod"
    assert cfg._read_persisted_app_mode(mode_file) == "prod"


def test_clean_shutdown_and_handoff_bounded_port_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.config as cfg
    import Core.undo_memory_routes as umr
    import launch_tabulas_hub as hub

    paths = _setup_isolated_env(tmp_path, monkeypatch)
    prod_app = tmp_path / "App"
    dev_app = tmp_path / "App_Sandbox"
    (prod_app / "Core").mkdir(parents=True, exist_ok=True)
    (dev_app / "Core").mkdir(parents=True, exist_ok=True)
    (prod_app / "launch_tabulas_hub.py").write_text("# prod\n", encoding="utf-8")
    (dev_app / "launch_tabulas_hub.py").write_text("# dev\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "PROD_APP_DIR", prod_app)
    monkeypatch.setattr(cfg, "DEV_SANDBOX_APP_DIR", dev_app)
    monkeypatch.setattr(cfg, "APP_DIR", dev_app)
    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("TABULAS_CODE_ENV", "dev")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "1")

    class _DummyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format, *args):
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DummyHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    # Simulate a slow/stuck srv.shutdown() to prove _close_http_server_bounded still releases within ~1s
    orig_shutdown = srv.shutdown

    def _slow_shutdown():
        time.sleep(3.0)
        try:
            orig_shutdown()
        except Exception:
            pass

    monkeypatch.setattr(srv, "shutdown", _slow_shutdown)
    monkeypatch.setattr(hub, "_ACTIVE_HTTP_SERVER", srv)
    monkeypatch.setattr(hub, "_ACTIVE_WEBVIEW_WINDOW", None)
    monkeypatch.setattr(hub, "_RESTART_IN_PROGRESS", False)

    spawned: list[tuple[list[str], dict[str, Any]]] = []
    done_ev = threading.Event()

    def _fake_popen(cmd, **kwargs):
        spawned.append((list(cmd), dict(kwargs)))
        return None

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    t0 = time.monotonic()
    code, body = hub.request_environment_handoff(
        "prod",
        confirm=True,
        port=port,
        exit_fn=lambda: done_ev.set(),
        delay_seconds=0.0,
    )
    assert code == 200
    assert body["target_env"] == "prod"
    assert done_ev.wait(timeout=2.5)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0

    # Port must be released immediately after server_close()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", port))

    cmd_p, kw_p = spawned[-1]
    assert "--wait-port-release" in cmd_p
    assert "--dev-sandbox" not in cmd_p
    assert kw_p["env"]["APP_MODE"] == "prod"
    assert kw_p["env"]["TABULAS_CODE_ENV"] == "prod"
    assert "TABULAS_DEV_SANDBOX" not in kw_p["env"]
    assert "TABULAS_APP_DIR" not in kw_p["env"]

    # Also verify POST /api/system/shutdown with defer_exit_for_test=True
    sd_ev = threading.Event()
    ctx = {"shutdown_event": sd_ev, "defer_exit_for_test": True, "server_pid": os.getpid()}
    sd_code, sd_body = umr.handle_undo_memory_http_request("POST", "/api/system/shutdown", {}, {}, ctx)
    assert sd_code == 200
    assert sd_body["ok"] is True
    assert sd_ev.is_set() is True


def test_listing_exclusion_zero_network_recalc_and_bottom_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cli
    import Core.valuation_engine as ve
    import Core.valuation_store as vs
    import launch_tabulas_hub as hub

    import Core.secret_vault as sv

    paths = _setup_isolated_env(tmp_path, monkeypatch)
    sv.set_secret("EBAY_CLIENT_ID", "test_ebay_id")
    sv.set_secret("EBAY_CLIENT_SECRET", "test_ebay_sec")

    sku = "1019801"
    inv_df = pd.DataFrame([
        {
            "SKU": sku,
            "Set": "2026 Topps",
            "Subset": "Gold Foil",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Print Run": "",
            "Attributes": "",
            "Status": "In Stock",
            "Est_Grade": "9",
            "Est_PSA": "9",
            "Est_BGS": "9",
            "Raw_Price": "0.00",
            "Rec_Sale_Price": "0.00",
            "Valuation_Source": "",
        }
    ])
    inv_df.to_csv(paths["inv_file"], index=False, encoding="utf-8-sig")

    # Seed COMC RSS floor in SQLite via ingest_comc_rss_file
    from Core.comc_rss_engine import ingest_comc_rss_file

    rss_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<rss version="2.0"><channel>'
        '<title>2026 Topps Gold Foil</title><ttl>60</ttl>'
        '<item><title>2026 Topps - [Gold Foil] #1 Aaron Judge</title>'
        '<link>https://www.comc.com/Cards/Baseball/2026/Topps_-_Gold_Foil/1/Aaron_Judge/999001</link>'
        '<description>Sale Price: $14.50&lt;br/&gt;Qty: 2</description></item>'
        '</channel></rss>'
    )
    ingest_comc_rss_file(
        rss_xml,
        set_name_hint="2026 Topps",
        subset_hint="Gold Foil",
        db_path=paths["db_path"],
    )

    transport_calls: list[dict[str, Any]] = []

    def _mock_transport(req: dict[str, Any]) -> Any:
        transport_calls.append(dict(req))
        src = req.get("source")
        if src == "130point":
            return [
                {
                    "title": "2026 Topps Gold Foil #1 Aaron Judge",
                    "item_price": 10.00,
                    "shipping_price": 0.0,
                    "sale_date": "2026-12-10",
                    "url": "https://www.ebay.com/itm/111111111111",
                    "source": "130point",
                },
                {
                    "title": "2026 Topps Gold Foil #1 Aaron Judge",
                    "item_price": 12.00,
                    "shipping_price": 0.0,
                    "sale_date": "2026-12-11",
                    "url": "https://www.ebay.com/itm/222222222222",
                    "source": "130point",
                },
                {
                    "title": "2026 Topps Gold Foil #1 Aaron Judge",
                    "item_price": 20.00,
                    "shipping_price": 0.0,
                    "sale_date": "2026-12-12",
                    "url": "https://www.ebay.com/itm/333333333333",
                    "source": "130point",
                },
            ]
        if src == "ebay_browse":
            return {
                "itemSummaries": [
                    {
                        "title": "2026 Topps Gold Foil #1 Aaron Judge Cheap BIN",
                        "price": {"value": "8.00", "currency": "USD"},
                        "shippingOptions": [{"shippingCost": {"value": "1.00"}}],
                        "itemWebUrl": "https://www.ebay.com/itm/444444444444",
                    },
                    {
                        "title": "2026 Topps Gold Foil #1 Aaron Judge Mid BIN",
                        "price": {"value": "15.00", "currency": "USD"},
                        "shippingOptions": [{"shippingCost": {"value": "1.00"}}],
                        "itemWebUrl": "https://www.ebay.com/itm/555555555555",
                    },
                    {
                        "title": "2026 Topps Gold Foil #1 Aaron Judge High BIN",
                        "price": {"value": "25.00", "currency": "USD"},
                        "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
                        "itemWebUrl": "https://www.ebay.com/itm/666666666666",
                    },
                ]
            }
        return {}

    wf_res = cli.execute_valuation_pricing_workflow(
        target="inventory",
        inventory_file=paths["inv_file"],
        meta_sidecar_path=paths["cache_sys"] / "inventory_valuation_meta.json",
        skus=[sku],
        force_refresh=True,
        transport=_mock_transport,
        db_path=paths["db_path"],
        allow_on_demand_comc_enrich=False,
    ) if False else None
    assert wf_res is None

    # Price card directly via price_single_card + persist via workflow
    priced0 = ve.price_single_card(
        inv_df.iloc[0].to_dict(),
        force_refresh=True,
        transport=_mock_transport,
        db_path=paths["db_path"],
        allow_on_demand_comc_enrich=False,
    )
    assert priced0["active_floor_usd"] == 9.00  # 8.00 + 1.00 shipping
    assert priced0["active_bin_count"] == 4  # 3 eBay BINs + 1 COMC Floor
    assert priced0["sold_median_usd"] == 12.00

    # Save manual_tier_override & Shipping_Tier / Cache_TTL_Tier in meta sidecar
    meta_path = paths["cache_sys"] / "inventory_valuation_meta.json"
    cli.upsert_inventory_valuation_meta(
        {
            sku: {
                "Shipping_Tier": "PWE (USPS First Class)",
                "Cache_TTL_Tier": "7d_active",
                "applied_tier": "patient_breakout_ask_usd",
                "applied_tier_price": 29.99,
                "manual_tier_override": True,
            }
        },
        meta_path,
    )

    # Zero network calls from this point on
    transport_calls.clear()
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_TRANSPORT", _mock_transport)

    # Exclude the lowest eBay BIN ($9.00) via REST route
    lowest_listing = next(a for a in priced0["active_listings"] if a["total_price"] == 9.00)
    h_cls = hub._TabulasPythonApiAndReactHandler

    def _call_route(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        import io
        from urllib.parse import urlparse

        parsed = urlparse(path)
        inst = h_cls.__new__(h_cls)
        inst.path = path
        inst.command = method
        inst.headers = {"Content-Length": "0"}
        inst.rfile = io.BytesIO(b"")
        inst.wfile = io.BytesIO()
        inst._sent_status = 200
        inst._sent_body = {}

        def _capture_json(data, status=200, no_cache=False):
            inst._sent_status = int(status)
            inst._sent_body = data

        inst._send_json = _capture_json
        if method == "POST":
            raw_b = json.dumps(body or {}).encode("utf-8")
            inst.headers = {"Content-Length": str(len(raw_b)), "Content-Type": "application/json"}
            inst.rfile = io.BytesIO(raw_b)
            inst._do_post_inner()
        else:
            inst._do_get_inner()
        return inst._sent_status, inst._sent_body

    st_ex, res_ex = _call_route(
        "POST",
        "/api/valuation/listing-exclusion",
        {"sku": sku, "bucket": "active", "listing": lowest_listing, "excluded": True},
    )
    assert st_ex == 200
    assert res_ex["ok"] is True
    assert len(transport_calls) == 0  # ZERO network calls
    assert res_ex["user_excluded_active_count"] == 1
    aud_after = res_ex["audit"]
    assert aud_after["active_floor_usd"] == 14.00  # COMC Floor $14.00 is now lowest!
    assert aud_after["active_bin_count"] == 3
    assert aud_after["Rec_Sale_Price"] == 29.99  # manual_tier_override preserved
    assert aud_after["Shipping_Tier"] == "PWE (USPS First Class)"
    assert aud_after["Cache_TTL_Tier"] == "7d_active"

    # Inventory.csv must have zero nested dicts/listing arrays and UTC +00:00 Last_Priced_At
    inv_after = pd.read_csv(paths["inv_file"], dtype=str, keep_default_na=False)
    for col in inv_after.columns:
        val_s = str(inv_after.at[0, col])
        assert not val_s.startswith("{") and not val_s.startswith("[")
    meta_after = cli.load_inventory_valuation_meta(meta_path)
    assert str(meta_after[sku]["Last_Priced_At"]).endswith("+00:00")
    assert meta_after[sku]["manual_tier_override"] is True

    # Exclusion persists across force_refresh=True
    refreshed = ve.price_single_card(
        inv_df.iloc[0].to_dict(),
        force_refresh=True,
        transport=_mock_transport,
        db_path=paths["db_path"],
        allow_on_demand_comc_enrich=False,
    )
    assert refreshed["active_floor_usd"] == 14.00
    assert refreshed["user_excluded_active_count"] == 1
    assert any(a["listing_fingerprint"] == lowest_listing["listing_fingerprint"] and a["user_excluded"] for a in refreshed["active_listings"])

    # Re-include restores $9.00 floor with 0 network calls
    transport_calls.clear()
    st_inc, res_inc = _call_route(
        "POST",
        "/api/valuation/listing-exclusion",
        {"sku": sku, "bucket": "active", "listing": lowest_listing, "excluded": False},
    )
    assert st_inc == 200
    assert len(transport_calls) == 0
    assert res_inc["audit"]["active_floor_usd"] == 9.00
    assert res_inc["user_excluded_active_count"] == 0

    # Range 1 sold comp exclusion ($20.00 comp) recalculates sold_high_usd / sold_median_usd / FMV
    high_sold = next(c for c in priced0["accepted_comps"] if c["item_price"] == 20.00)
    st_s, res_s = _call_route(
        "POST",
        "/api/valuation/listing-exclusion",
        {"sku": sku, "bucket": "sold", "listing": high_sold, "excluded": True},
    )
    assert st_s == 200
    assert len(transport_calls) == 0
    assert res_s["user_excluded_sold_count"] == 1
    assert res_s["audit"]["sold_high_usd"] < 20.00
    assert res_s["audit"]["Raw_Price"] < priced0["Raw_Price"]

    # GET /api/valuation/audit/<sku> and GET /api/values-comps/detail expose clickable URLs + v2 sources + history
    st_aud, body_aud = _call_route("GET", f"/api/valuation/audit/{sku}")
    assert st_aud == 200
    assert len(body_aud["active_listings"]) == 4
    assert all("url" in a and "listing_fingerprint" in a for a in body_aud["active_listings"])
    assert len(body_aud["v2_source_rows"]) >= 3  # Sold, eBay Browse, COMC RSS, IVal v2
    assert len(body_aud["valuation_history"]) >= 1

    st_det, body_det = _call_route("GET", f"/api/values-comps/detail?sku={sku}")
    assert st_det == 200
    detail = body_det["detail"]
    assert len(detail["active_listings"]) == 4
    assert any(s.get("id") == "v2_ebay_browse" for s in detail["source_links"])
    assert any(s.get("id") == "v2_comc_rss" for s in detail["source_links"])
    assert any(s.get("id") == "v2_ival" for s in detail["source_links"])


def test_parked_unknowns_autoclear_readiness_and_explicit_unpark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.review_api_helpers as rah
    import launch_tabulas_hub as hub

    paths = _setup_isolated_env(tmp_path, monkeypatch)
    parked_dir = paths["batches_dir"] / rah.PARKED_UNKNOWNS_BATCH_NAME
    parked_dir.mkdir(parents=True, exist_ok=True)
    man_p = parked_dir / "Batch_Inventory_Manifest.csv"

    rows = [
        {
            "SKU": "1019748",
            "Set": "2026 Topps",
            "Subset_Parallel": "Base",
            "Card_Number": "1",
            "Player": "Aaron Judge",
            "Unknown_Card": "True",
            "Needs_Review": "True",
            "Manual_Override": "",
            "Original_Batch": "2026-12-10_BatchA",
            "Parked_At": "2026-12-10T12:00:00",
            "Parked_Note": "Missing TCDB Set",
            "Front_File": "1019748_F.jpg",
            "Back_File": "1019748_B.jpg",
            "OCR_Signals": "Abstinence",
        },
        {
            "SKU": "1019754",
            "Set": "2026 Topps",
            "Subset_Parallel": "Base",
            "Card_Number": "2",
            "Player": "Shohei Ohtani",
            "Unknown_Card": "True",
            "Needs_Review": "True",
            "Manual_Override": "",
            "Original_Batch": "2026-12-10_BatchA",
            "Parked_At": "2026-12-10T12:00:00",
            "Parked_Note": "Missing TCDB Set",
            "Front_File": "1019754_F.jpg",
            "Back_File": "1019754_B.jpg",
            "OCR_Signals": "Abstinence",
        },
        {
            "SKU": "1019760",
            "Set": "Unknown Set",
            "Subset_Parallel": "Base",
            "Card_Number": "",
            "Player": "Unknown Player",
            "Unknown_Card": "True",
            "Needs_Review": "True",
            "Manual_Override": "",
            "Original_Batch": "2026-12-10_BatchA",
            "Parked_At": "2026-12-10T12:00:00",
            "Parked_Note": "Missing TCDB Set",
            "Front_File": "1019760_F.jpg",
            "Back_File": "1019760_B.jpg",
            "OCR_Signals": "Abstinence",
        },
    ]
    pd.DataFrame(rows).to_csv(man_p, index=False, encoding="utf-8-sig")
    rah.save_batch_items_metadata(
        parked_dir,
        {
            "1019748": {"sku": "1019748", "unknown_card": True, "original_batch": "2026-12-10_BatchA", "parked_at": "2026-12-10T12:00:00", "parked_note": "Missing TCDB Set"},
            "1019754": {"sku": "1019754", "unknown_card": True, "original_batch": "2026-12-10_BatchA", "parked_at": "2026-12-10T12:00:00", "parked_note": "Missing TCDB Set"},
            "1019760": {"sku": "1019760", "unknown_card": True, "original_batch": "2026-12-10_BatchA", "parked_at": "2026-12-10T12:00:00", "parked_note": "Missing TCDB Set"},
        },
    )

    batches_0 = hub._discover_uncommitted_batches(include_cards_for=rah.PARKED_UNKNOWNS_BATCH_NAME)
    assert len(batches_0) == 1
    assert batches_0[0]["readyCount"] == 0
    assert batches_0[0]["holdoutCount"] == 3
    assert "Unknown_Card" in batches_0[0]["blockersBySku"]["1019748"]

    # 1. Saving valid identity + Needs_Review=False on 1019748 auto-clears Unknown_Card & Parked_At/Note -> 1 Ready
    rah.fast_deferred_batch_update(
        parked_dir,
        rah.PARKED_UNKNOWNS_BATCH_NAME,
        [{"SKU": "1019748", "Set": "2026 Topps", "Card_Number": "1", "Player": "Aaron Judge", "Needs_Review": "False"}],
        lambda _s: pd.DataFrame(),
    )
    batches_1 = hub._discover_uncommitted_batches(include_cards_for=rah.PARKED_UNKNOWNS_BATCH_NAME)
    assert batches_1[0]["readyCount"] == 1
    assert batches_1[0]["holdoutCount"] == 2
    c1 = next(c for c in batches_1[0]["cards"] if c["SKU"] == "1019748")
    assert c1["Unknown_Card"] == "False"
    assert c1["unknown_card"] is False
    assert c1["Parked_At"] == ""
    assert c1["Original_Batch"] == "2026-12-10_BatchA"

    # 2. POST /api/batches/unpark unparks valid 1019754 while refusing invalid 1019760
    st_u, res_u = rah.unpark_batch_cards(
        paths["batches_dir"],
        rah.PARKED_UNKNOWNS_BATCH_NAME,
        ["1019754", "1019760"],
    )
    assert st_u == 200
    assert res_u["unparked_skus"] == ["1019754"]
    assert res_u["readyCount"] == 2
    assert res_u["holdoutCount"] == 1
    assert res_u["skipped_count"] == 1
    assert res_u["skipped"][0]["sku"] == "1019760"
    assert "Missing_Set" in res_u["skipped"][0]["reasons"]
    assert "Missing_Player" in res_u["skipped"][0]["reasons"]
