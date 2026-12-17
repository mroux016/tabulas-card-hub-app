from __future__ import annotations

import json
import os
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import pandas as pd
import pytest

import cli
import Core.comc_rss_engine as comc_rss_engine
import Core.config as cfg
import Core.database as db
import Core.pricing_policy as pricing_policy
import Core.proxy_manager as proxy_manager
import Core.review_api_helpers as review_api_helpers
import Core.scraper_engine as scraper_engine
import Core.secret_vault as secret_vault
import Core.valuation_ai_pipeline as valuation_ai_pipeline
import Core.valuation_engine as valuation_engine
import launch_tabulas_hub as hub


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    db_path = tmp_path / "valuation_cache.sqlite3"
    inv_path = tmp_path / "Inventory.csv"
    meta_path = tmp_path / "inventory_valuation_meta.json"
    chk_path = tmp_path / "Master_Checklist.csv"
    set_chk_dir = tmp_path / "Set_Checklists"
    set_chk_dir.mkdir(parents=True, exist_ok=True)
    batches_dir = tmp_path / "Batches"
    batches_dir.mkdir(parents=True, exist_ok=True)
    cache_sys_dir = tmp_path / "Cache" / "System"
    cache_sys_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_path, raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_chk_dir, raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys_dir, raising=False)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_path, raising=False)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_path, raising=False)
    monkeypatch.setattr(hub, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_sys_dir, raising=False)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path, raising=False)
    monkeypatch.setattr(cli, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(cli, "get_inventory_valuation_meta_path", lambda *_a, **_kw: meta_path, raising=False)
    return {
        "vault_dir": vault_dir,
        "db_path": db_path,
        "inv_path": inv_path,
        "meta_path": meta_path,
        "chk_path": chk_path,
        "set_chk_dir": set_chk_dir,
        "batches_dir": batches_dir,
        "cache_sys_dir": cache_sys_dir,
    }


# ------------------------------------------------------------------------------
# 1. Tier-1 Comp Proxy Dict Unwrap
# ------------------------------------------------------------------------------
def test_select_proxy_dict_unwraps_selection_dict_and_rejects_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        proxy_manager,
        "load_proxy_rotation_settings",
        lambda: {"scraper_proxy_pool": ["http://127.0.0.1:8881"], "include_direct_in_rotation": True},
    )
    monkeypatch.setattr(
        proxy_manager,
        "select_best_available_proxy",
        lambda *_a, **_kw: {
            "has_selection": True,
            "selected_proxy": "http://127.0.0.1:8881",
            "selected_is_direct": False,
            "available_proxies": ["http://127.0.0.1:8881"],
        },
    )
    p_dict = valuation_engine._select_proxy_dict()
    assert p_dict == {"http": "http://127.0.0.1:8881", "https": "http://127.0.0.1:8881"}
    assert isinstance(p_dict["http"], str)

    monkeypatch.setattr(
        proxy_manager,
        "select_best_available_proxy",
        lambda *_a, **_kw: {
            "has_selection": True,
            "selected_proxy": "",
            "selected_is_direct": True,
            "available_proxies": [""],
        },
    )
    assert valuation_engine._select_proxy_dict() is None

    monkeypatch.setattr(
        proxy_manager,
        "select_best_available_proxy",
        lambda *_a, **_kw: {
            "has_selection": False,
            "selected_proxy": "",
            "selected_is_direct": False,
            "available_proxies": [],
        },
    )
    assert valuation_engine._select_proxy_dict() is None

    # Legacy string fallback tolerance
    monkeypatch.setattr(
        proxy_manager,
        "select_best_available_proxy",
        lambda *_a, **_kw: "http://127.0.0.1:8882",
    )
    assert valuation_engine._select_proxy_dict() == {
        "http": "http://127.0.0.1:8882",
        "https": "http://127.0.0.1:8882",
    }


def test_fetch_tier1_passes_string_proxies_to_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.delenv("TABULAS_TEST_VAULT_DIR", raising=False)
    monkeypatch.setattr(valuation_engine, "_is_isolated_no_network_mode", lambda _t: False)
    monkeypatch.setattr(
        proxy_manager,
        "load_proxy_rotation_settings",
        lambda: {"scraper_proxy_pool": ["http://127.0.0.1:8881"], "include_direct_in_rotation": False},
    )
    monkeypatch.setattr(
        proxy_manager,
        "select_best_available_proxy",
        lambda *_a, **_kw: {
            "has_selection": True,
            "selected_proxy": "http://127.0.0.1:8881",
            "selected_is_direct": False,
        },
    )
    seen_proxies: list[Any] = []

    class _FakeResp:
        status_code = 200
        text = ""

    def _fake_post(_url: str, **kw: Any) -> _FakeResp:
        seen_proxies.append(kw.get("proxies"))
        return _FakeResp()

    def _fake_get(_url: str, **kw: Any) -> _FakeResp:
        seen_proxies.append(kw.get("proxies"))
        return _FakeResp()

    monkeypatch.setattr(valuation_engine.requests, "post", _fake_post)
    monkeypatch.setattr(valuation_engine.requests, "get", _fake_get)
    valuation_engine.fetch_tier1_sold_listings(
        {"Set": "2025 Topps Chrome", "Player": "Lando Norris", "Card_Number": "5"},
        allow_relaxation=False,
    )
    assert seen_proxies
    for p in seen_proxies:
        assert p == {"http": "http://127.0.0.1:8881", "https": "http://127.0.0.1:8881"}


# ------------------------------------------------------------------------------
# 2. COMC Auto-Discovery Prod Read-Through in Sandbox Mode
# ------------------------------------------------------------------------------
def test_comc_discovery_sandbox_prod_read_through_and_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    prod_base = tmp_path / "ProdHub"
    sb_root = prod_base / "Sandbox_Data"
    (prod_base / "Cache" / "Checklists").mkdir(parents=True, exist_ok=True)
    (prod_base / "Data" / "Checklists_and_Resources" / "Set_Checklists").mkdir(parents=True, exist_ok=True)
    (sb_root / "Cache" / "Checklists").mkdir(parents=True, exist_ok=True)
    (sb_root / "Data" / "Checklists_and_Resources" / "Set_Checklists").mkdir(parents=True, exist_ok=True)

    # Seed tracked_sets.json + Set_Checklists ONLY in Prod (Sandbox_Data has neither)
    prod_tf = prod_base / "Cache" / "Checklists" / "tracked_sets.json"
    prod_tf.write_text(
        json.dumps(
            {
                "https://www.tcdb.com/ViewSet.cfm/sid/11111/2026-Topps-Chrome-Formula-1-Racing": {
                    "folder_name": "2026_Topps_Chrome_Formula_1_Racing",
                    "checklist_set_name": "2026 Topps Chrome Formula 1 Racing",
                    "sport": "Racing",
                    "year": "2026",
                },
                "https://www.tcdb.com/ViewSet.cfm/sid/22222/2026-Unreleased-Set": {
                    "folder_name": "2026_Unreleased_Set",
                    "checklist_set_name": "2026 Unreleased Set",
                    "sport": "Baseball",
                    "year": "2026",
                },
            }
        ),
        encoding="utf-8",
    )
    prod_chk_csv = prod_base / "Data" / "Checklists_and_Resources" / "Set_Checklists" / "2026_Topps_Chrome_Formula_1_Racing.csv"
    prod_chk_csv.write_text(
        "Set,Subset,Card Number,Player,Team,Print Run,Attributes\n"
        "2026 Topps Chrome Formula 1 Racing,Base,1,Lando Norris,McLaren,,\n",
        encoding="utf-8",
    )

    sb_tf = sb_root / "Cache" / "Checklists" / "tracked_sets.json"
    sb_chk_dir = sb_root / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    sb_chk_master = sb_root / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    prod_chk_master = prod_base / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"

    monkeypatch.setattr(cfg, "is_sandbox_write_redirect_active", lambda: True)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", sb_chk_dir, raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", sb_chk_master, raising=False)
    monkeypatch.setattr(cfg, "TRACKING_FILE", sb_tf, raising=False)
    monkeypatch.setattr(scraper_engine, "TRACKING_FILE", sb_tf, raising=False)
    monkeypatch.setattr(scraper_engine, "ensure_directories", lambda: None)

    def _fake_prod_fallback(target_path: Path | str, *, const_name: str = "") -> Path | None:
        if const_name == "TRACKING_FILE":
            return prod_tf
        if const_name == "SET_CHECKLISTS_DIR":
            return prod_chk_csv.parent
        if const_name == "CHECKLIST_PATH":
            return prod_chk_master
        return None

    monkeypatch.setattr(cfg, "get_prod_fallback_path", _fake_prod_fallback)

    # Verify get_set_checklists_read_dirs includes Prod fallback
    r_dirs = cfg.get_set_checklists_read_dirs(sandbox_root=sb_root)
    assert prod_chk_csv.parent in r_dirs
    assert comc_rss_engine.get_local_checklist_row_count("2026 Topps Chrome Formula 1 Racing") == 1
    assert comc_rss_engine.get_local_checklist_row_count("2026 Unreleased Set") == 0

    def _mock_comc_transport(req: dict[str, Any]) -> dict[str, Any]:
        if req["source"] == "comc_directory":
            return {
                "status_code": 200,
                "text": '<a href="/Cards/Racing/2026/Topps_Chrome_Formula_1">2026 Topps Chrome Formula 1</a>',
            }
        if req["source"] == "comc_rss_discover":
            return {
                "status_code": 200,
                "text": (
                    "<rss><channel><title>COMC</title><ttl>60</ttl>"
                    "<item><title>2026 Topps Chrome Formula 1 - Base #1 - Lando Norris</title>"
                    "<link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1/1/Lando_Norris/123</link>"
                    "<description>Sale Price: $2.50 Qty: 3</description></item>"
                    "</channel></rss>"
                ),
            }
        return {"status_code": 404, "text": ""}

    monkeypatch.setattr(hub, "_DEFAULT_COMC_RSS_TRANSPORT", _mock_comc_transport, raising=False)
    res = comc_rss_engine.discover_comc_feeds_for_tracked_sets(
        transport=_mock_comc_transport,
        db_path=env["db_path"],
    )
    assert res["tracked_sets_scanned"] == 2
    assert res["active"] == 1
    assert res["awaiting_checklist"] == 1
    assert res["awaiting_comc"] == 0
    assert res["errors"] == 0
    # Prod files untouched
    assert not (prod_base / "Cache" / "System" / "valuation_cache.sqlite3").exists()
    assert env["db_path"].is_file()


# ------------------------------------------------------------------------------
# 3. Print Run Parsing (#/150) & Unnumbered Parallel Classification
# ------------------------------------------------------------------------------
def test_print_run_parsing_and_unnumbered_parallel_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_isolated_env(tmp_path, monkeypatch)

    assert cfg.format_print_run("#/150") == "150"
    assert cfg.format_print_run("/150") == "150"
    assert cfg.format_print_run("12/150") == "150"
    assert cfg.format_print_run("#12/150") == "150"
    assert cfg.format_print_run("150") == "150"
    assert cfg.format_print_run("1/1") == "1"
    assert cfg.format_print_run("#/") == ""
    assert cfg.format_print_run("") == ""

    sku_numbered = {
        "SKU": "9000038",
        "Set": "2025 Topps Chrome Formula 1 Racing",
        "Subset": "Blue Checker Flag Refractor",
        "Card Number": "5",
        "Player": "Lando Norris",
        "Print Run": "#/150",
    }
    sku_unnumbered = {
        "SKU": "9000040",
        "Set": "2025 Topps Chrome Formula 1 Racing",
        "Subset": "Blue Checker Flag Refractor",
        "Card Number": "5",
        "Player": "Lando Norris",
        "Print Run": "",
    }
    assert pricing_policy.extract_print_run_int(sku_numbered) == 150
    assert pricing_policy.extract_print_run_int(sku_unnumbered) is None

    iv_num = pricing_policy.compute_calibrated_ival(sku_numbered)
    iv_un = pricing_policy.compute_calibrated_ival(sku_unnumbered)
    assert iv_num["effective_print_run"] == 150
    assert iv_num["print_run_type"] == "serial_numbered"
    assert iv_num["ival_usd"] > 10.0  # $0.50 * sqrt(100000/150) = $12.91

    assert iv_un["effective_print_run"] == 2500
    assert iv_un["print_run_type"] == "parallel_default"
    assert iv_un["ival_usd"] == 3.16
    math_un = pricing_policy.compute_valuation_math(sku_unnumbered)
    assert math_un["intrinsic_tier"] == "parallel"

    # Stack cache key must separate numbered vs unnumbered
    assert valuation_engine.build_stack_cache_key(sku_numbered) != valuation_engine.build_stack_cache_key(sku_unnumbered)

    # AI reconciliation echoing synthetic 2500 must NOT turn unnumbered card into serial_numbered
    _, rec_math = valuation_ai_pipeline._reconcile_ai_json_with_local_math(
        {"disambiguated_print_run": 2500, "disambiguated_subset": "Black & White RayWave Refractor"},
        sku_unnumbered,
    )
    assert rec_math["internal_valuation"]["print_run_type"] == "parallel_default"
    assert rec_math["intrinsic_tier"] == "parallel"


# ------------------------------------------------------------------------------
# 4. Progressive Query Relaxation & AI Grounding / Token Hygiene
# ------------------------------------------------------------------------------
def test_progressive_query_relaxation_and_ai_grounding_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    secret_vault.set_secret("EBAY_CLIENT_ID", "test_cid")
    secret_vault.set_secret("EBAY_CLIENT_SECRET", "test_csec")
    secret_vault.set_secret("GEMINI_API_KEY", "AIzaTestKeyBeta6")

    alonso = {
        "Set": "2025 Topps Chrome Formula 1 Racing",
        "Subset": "Blue Checker Flag Refractor",
        "Card_Number": "#9",
        "Player": "Fernando Alonso",
    }
    relaxed = valuation_engine.build_relaxed_comp_search_queries(alonso, include_negatives=True)
    assert len(relaxed) >= 2
    assert "Racing" not in relaxed[0]
    assert "#9" not in relaxed[0]
    assert any("F1" in q for q in relaxed)

    seen_queries: list[str] = []

    def _browse_transport(req: dict[str, Any]) -> dict[str, Any]:
        seen_queries.append(req["query"])
        if req.get("relax_stage", 0) == 0:
            return {"status_code": 200, "itemSummaries": []}
        return {
            "status_code": 200,
            "itemSummaries": [
                {
                    "title": "2025 Topps Chrome F1 Fernando Alonso #9 Blue Checker Flag Refractor",
                    "price": {"value": "14.99"},
                    "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
                    "itemWebUrl": "https://www.ebay.com/itm/12345",
                },
                {
                    "title": "2025 Topps Chrome F1 Fernando Alonso #9 Superfractor 1/1",
                    "price": {"value": "999.00"},
                    "itemWebUrl": "https://www.ebay.com/itm/99999",
                },
            ],
        }

    br_res = valuation_engine.fetch_tier2_ebay_browse_floor(alonso, transport=_browse_transport)
    assert len(seen_queries) >= 2
    assert br_res["active_bin_count"] == 1
    assert br_res["active_bin_floor"] == 14.99

    # AI Pipeline grounding_queries counted from google_search_call steps + compact payload
    captured_ai_reqs: list[dict[str, Any]] = []

    def _ai_transport(req: dict[str, Any]) -> dict[str, Any]:
        captured_ai_reqs.append(req["json"])
        return {
            "id": "int_b6_1",
            "steps": [
                {"type": "google_search_call", "id": "gs_1", "arguments": {"queries": ["2025 Topps Chrome F1 Alonso #9"]}},
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "disambiguation_confidence": "HIGH",
                                    "card_role": "Veteran",
                                    "auto_type": "None",
                                    "relic_tier": "None",
                                    "disambiguated_subset": "Blue Checker Flag Refractor",
                                    "disambiguated_print_run": 0,
                                    "stale_warning": False,
                                    "sell_through_rate_pct": 0.0,
                                    "pop_dilution_risk": "LOW",
                                    "sold_low_usd": 10.0,
                                    "sold_median_usd": 12.0,
                                    "sold_high_usd": 14.0,
                                    "active_floor_usd": 14.99,
                                    "active_median_usd": 14.99,
                                    "active_high_usd": 14.99,
                                    "quick_liquidation_usd": 10.0,
                                    "market_clearing_bin_obo_usd": 14.0,
                                    "patient_breakout_ask_usd": 18.0,
                                    "needs_neon_review": False,
                                    "accepted_comp_urls": ["https://www.ebay.com/itm/12345"],
                                    "rejected_comp_reasons": [],
                                    "comp_audit_notes": "Grounded via google_search.",
                                }
                            ),
                        }
                    ],
                },
            ],
            "usage": {"total_input_tokens": 5200, "total_cached_tokens": 4100, "total_output_tokens": 300},
        }

    ai_res = valuation_ai_pipeline.run_valuation_ai_pipeline(
        {**alonso, "SKU": "9000040", "ai_deep_comp": {"huge": "blob" * 500}},
        bypass_gate=True,
        transport=_ai_transport,
        db_path=env["db_path"],
    )
    assert {"type": "google_search"} in captured_ai_reqs[0]["tools"]
    assert ai_res["grounding_queries"] == 1
    assert ai_res["usage"]["grounding_queries"] == 1
    # Compact card identity strips ai_deep_comp
    compact = valuation_ai_pipeline._compact_card_identity({"SKU": "1", "Set": "S", "ai_deep_comp": {"x": 1}})
    assert "ai_deep_comp" not in compact


# ------------------------------------------------------------------------------
# 5. Inventory.csv Column Hygiene & AI Deep-Comp Field Preservation
# ------------------------------------------------------------------------------
def test_inventory_csv_column_sanitization_and_ai_persist_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    secret_vault.set_secret("GEMINI_API_KEY", "AIzaTestKeyBeta6")

    # Seed polluted Inventory.csv with duplicate lowercase columns + ai_deep_comp
    polluted_df = pd.DataFrame(
        [
            {
                "SKU": "9000040",
                "Set": "2025 Topps Chrome Formula 1 Racing",
                "Subset": "Black & White RayWave Refractor",
                "Card Number": "1",
                "Player": "Lando Norris",
                "Print Run": "",
                "Raw_Price": "3.16",
                "Rec_Sale_Price": "4.66",
                "sold_stale_warning": "True",
                "Sold_Stale_Warning": "",
                "tier_a_usd": "3.16",
                "ival_usd": "3.16",
                "liquidity_tier": "ILLIQUID",
                "pop_dilution_risk": "LOW",
                "fallback_tier": "internal_ival",
                "ai_deep_comp": "{'giant': 'dict'}",
            }
        ]
    )
    db.save_inventory_df(polluted_df)
    raw_csv_text = env["inv_path"].read_text(encoding="utf-8-sig")
    assert "ai_deep_comp" not in raw_csv_text
    assert "sold_stale_warning" not in raw_csv_text
    assert "tier_a_usd" not in raw_csv_text
    assert "Sold_Stale_Warning" in raw_csv_text
    assert "Tier_A_USD" in raw_csv_text

    # Set manual Tier C override + Shipping_Tier + Cache_TTL_Tier in sidecar
    cli.upsert_inventory_valuation_meta(
        {
            "9000040": {
                "Shipping_Tier": "PWE (USPS First Class)",
                "Cache_TTL_Tier": "7d_active",
                "applied_tier": "patient_breakout_ask_usd",
                "applied_tier_price": 4.66,
                "manual_tier_override": True,
            }
        },
        env["meta_path"],
    )

    monkeypatch.setattr(
        hub,
        "_DEFAULT_AI_COMP_TRANSPORT",
        lambda _req: {
            "id": "int_b6_preserve",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "disambiguation_confidence": "HIGH",
                                    "card_role": "Veteran",
                                    "auto_type": "None",
                                    "relic_tier": "None",
                                    "disambiguated_subset": "Black & White RayWave Refractor",
                                    "disambiguated_print_run": 0,
                                    "stale_warning": True,
                                    "sell_through_rate_pct": 0.0,
                                    "pop_dilution_risk": "LOW",
                                    "sold_low_usd": 0.0,
                                    "sold_median_usd": 0.0,
                                    "sold_high_usd": 0.0,
                                    "active_floor_usd": 0.0,
                                    "active_median_usd": 0.0,
                                    "active_high_usd": 0.0,
                                    "quick_liquidation_usd": 3.16,
                                    "market_clearing_bin_obo_usd": 3.73,
                                    "patient_breakout_ask_usd": 4.66,
                                    "needs_neon_review": False,
                                    "accepted_comp_urls": [],
                                    "rejected_comp_reasons": [],
                                    "comp_audit_notes": "Preservation test.",
                                }
                            ),
                        }
                    ],
                }
            ],
            "usage": {"total_input_tokens": 5000, "total_cached_tokens": 4100, "total_output_tokens": 200},
        },
        raising=False,
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        req = Request(
            f"http://127.0.0.1:{port}/api/valuation/ai-deep-comp",
            data=json.dumps({"sku": "9000040", "model_id": "gemini-4-hydrogen", "persist": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=10.0) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        assert body["preserved_tier_override"] is True
        assert body["Rec_Sale_Price"] == "4.66"
        assert body["Shipping_Tier"] == "PWE (USPS First Class)"
        assert body["Cache_TTL_Tier"] == "7d_active"
        assert body["Last_Priced_At"].endswith("+00:00")

        # Verify Inventory.csv retained 4.66 and has no ai_deep_comp
        saved_df = pd.read_csv(env["inv_path"], dtype=str, keep_default_na=False)
        assert saved_df.loc[0, "Rec_Sale_Price"] == "4.66"
        assert "ai_deep_comp" not in saved_df.columns
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------------------
# 6. Startup Polling Contention, Post-Rename _C.jpg 404 & Grading Fee Policy
# ------------------------------------------------------------------------------
def test_live_jobs_nonblocking_corners_guard_and_grading_fee_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)

    # 6a. GET /api/jobs/live returns <100ms even while prewarm & checklist locks are held
    monkeypatch.setattr(hub, "_LIVE_JOBS_SNAPSHOT_PAIR", None, raising=False)
    monkeypatch.setattr(hub, "_ensure_lanes_snapshot_refresher_started", lambda: None, raising=False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        with hub._CACHE_PREWARM_LOCK, db._CHECKLIST_LOAD_LOCK:
            t0 = time.perf_counter()
            with urlopen(f"http://127.0.0.1:{port}/api/jobs/live", timeout=2.0) as resp:
                dt = time.perf_counter() - t0
                jobs_body = json.loads(resp.read().decode("utf-8"))
        assert dt < 0.5
        assert jobs_body["ok"] is True
        assert isinstance(jobs_body["jobs"], list)
    finally:
        server.shutdown()
        server.server_close()

    # 6b. Post-rename _C.jpg guard: never invent a non-existent Corners_File URL
    b_dir = env["batches_dir"] / "Batch_Rename_Test"
    b_dir.mkdir(parents=True, exist_ok=True)
    (b_dir / "old_F.jpg").write_bytes(b"fakef")
    (b_dir / "old_B.jpg").write_bytes(b"fakeb")
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    man_p.write_text(
        "SKU,Set,Subset_Parallel,Card_Number,Player,Team,Print_Run,Attributes,Front_File,Back_File,Corners_File,Needs_Review\n"
        "9000068,2025 Topps Chrome,Base,#10,Test Player,Team A,,,old_F.jpg,old_B.jpg,,True\n",
        encoding="utf-8-sig",
    )
    res_def = review_api_helpers.fast_deferred_batch_update(
        b_dir,
        "Batch_Rename_Test",
        [{"SKU": "9000068", "Subset_Parallel": "Holo Foil", "Needs_Review": "False"}],
        get_checklist_df_fn=lambda _s="": pd.DataFrame(),
    )
    assert res_def["success"] is True
    card_out = res_def["cards"][0]
    assert card_out["Corners_File"] == ""
    assert card_out["corners_url"] == ""
    assert card_out["has_corners_file"] is False

    # 6c. Grading fees honor pricing_policy.json by default ($24.99 / $34.95)
    ev_def = pricing_policy.calculate_grading_ev_and_roi(20.0, projected_psa9=35.0, projected_psa10=120.0)
    assert ev_def["grading_fee_psa"] == 24.99
    assert ev_def["grading_fee_bgs"] == 34.95
    assert ev_def["grading_fee_source"] == "pricing_policy"
