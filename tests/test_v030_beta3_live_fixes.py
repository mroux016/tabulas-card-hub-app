from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import Core.config as cfg
import Core.master_logger as master_logger
import Core.secret_vault as sv
import Core.valuation_ai_pipeline as valuation_ai_pipeline
import Core.valuation_engine as valuation_engine
import launch_tabulas_hub as hub


def _setup_isolated_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path / "hub_base"))
    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", tmp_path / "hub_base" / "Logs", raising=False)
    monkeypatch.setattr(cfg, "BASE_DIR", tmp_path / "hub_base", raising=False)
    return vault_dir


def test_gemini_interactions_list_usage_outputs_fallback_and_scrubbed_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_isolated_vault(tmp_path, monkeypatch)
    fake_secret = "AIzaSyTestFakeSecretKey9876543210"
    sv.set_secret("GEMINI_API_KEY", fake_secret)
    db_path = tmp_path / "val_ai.sqlite3"

    def _mock_list_usage_transport(req: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "int_beta3_list_usage_1",
            "usage": {
                "input_tokens_by_modality": [{"modality": "TEXT", "tokens": 4200}, {"modality": "IMAGE", "tokens": 800}],
                "cached_tokens_by_modality": [{"modality": "TEXT", "tokens": 4100}],
                "output_tokens_by_modality": [{"modality": "TEXT", "tokens": 220}],
                "total_thought_tokens": ["110", "40"],
                "grounding_tool_count": [{"type": "google_search", "count": 2}, {"type": "google_search", "count": 1}],
            },
            "outputs": [
                {"type": "thought", "text": "Internal reasoning should be ignored."},
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "disambiguation_confidence": "HIGH",
                                    "card_role": "Rookie_RC",
                                    "auto_type": "None",
                                    "relic_tier": "None",
                                    "disambiguated_subset": "Pink Refractor",
                                    "disambiguated_print_run": [],
                                    "stale_warning": True,
                                    "sell_through_rate_pct": 0.0,
                                    "pop_dilution_risk": "LOW",
                                    "sold_low_usd": 0.0,
                                    "sold_median_usd": 3.50,
                                    "sold_high_usd": 0.0,
                                    "active_floor_usd": 0.0,
                                    "active_median_usd": 0.0,
                                    "active_high_usd": 0.0,
                                    "quick_liquidation_usd": 3.50,
                                    "market_clearing_bin_obo_usd": 4.13,
                                    "patient_breakout_ask_usd": 5.16,
                                    "needs_neon_review": False,
                                    "accepted_comp_urls": [],
                                    "rejected_comp_reasons": [],
                                    "comp_audit_notes": "Parsed cleanly from outputs[] with list-valued usage.",
                                }
                            ),
                        }
                    ],
                },
            ],
        }

    card = {
        "SKU": "SKU-AI-LIST-1",
        "Set": "2026 Topps Chrome Baseball",
        "Subset": "Pink Refractor",
        "Card_Number": "101",
        "Player": "Dylan Crews",
        "Attributes": "RC",
    }
    res = valuation_ai_pipeline.run_valuation_ai_pipeline(
        card,
        model_id="gemini-4-hydrogen",
        thinking_level="high",
        bypass_gate=True,
        transport=_mock_list_usage_transport,
        db_path=db_path,
    )
    assert res["ok"] is True
    assert res["usage"]["input_tokens"] == 5000
    assert res["usage"]["cached_tokens"] == 4100
    assert res["usage"]["output_tokens"] == 220
    assert res["usage"]["thought_tokens"] == 150
    assert res["usage"]["grounding_queries"] == 3
    assert res["ai_output"]["comp_audit_notes"] == "Parsed cleanly from outputs[] with list-valued usage."

    # Verify HTTP POST /api/valuation/ai-deep-comp also handles list-valued usage & logs scrubbed traceback on failure
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path, raising=False)
    monkeypatch.setattr(hub, "_DEFAULT_AI_COMP_TRANSPORT", _mock_list_usage_transport, raising=False)
    monkeypatch.setattr(hub, "_resolve_card_by_sku_across_hub", lambda sku, batch_name="": (card, "inventory", ""), raising=False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/valuation/ai-deep-comp",
            data=json.dumps({"sku": "SKU-AI-LIST-1", "model_id": "gemini-4-hydrogen", "persist": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        assert body["input_tokens"] == 5000
        assert body["cached_tokens"] == 4100

        # Force an unexpected exception containing the fake secret and verify master.log gets scrubbed traceback
        def _boom_transport(_req: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError(f"Simulated crash leaking key={fake_secret}")

        monkeypatch.setattr(hub, "_DEFAULT_AI_COMP_TRANSPORT", _boom_transport, raising=False)
        req_err = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/valuation/ai-deep-comp",
            data=json.dumps({"sku": "SKU-AI-LIST-1", "model_id": "gemini-4-hydrogen", "persist": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_err, timeout=15)
        assert exc_info.value.code == 400
        err_body = json.loads(exc_info.value.read().decode("utf-8"))
        assert fake_secret not in err_body["error"]

        log_path = master_logger.get_master_log_path()
        assert log_path.is_file()
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        assert "VALUATION_AI" in log_text
        assert "Simulated crash" in log_text
        assert fake_secret not in log_text
    finally:
        server.shutdown()
        server.server_close()


def test_zero_comp_parallel_uses_calibrated_ival_and_precedence_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_isolated_vault(tmp_path, monkeypatch)
    db_path = tmp_path / "ival_precedence.sqlite3"

    parallel_card = {
        "SKU": "SKU-IVAL-PINK-1",
        "Set": "2026 Topps Chrome Baseball",
        "Subset": "Pink Refractor",
        "Card_Number": "88",
        "Player": "Dylan Crews",
        "Attributes": "RC",
    }

    # Zero sold comps, no CardSightAI, no Thesaurus -> must use calibrated 5-factor IVal (~$3.16), NOT $0.75
    res = valuation_engine.price_single_card(
        parallel_card,
        force_refresh=True,
        enable_thesaurus=False,
        transport=lambda _req: [],
        db_path=db_path,
    )
    assert res["fallback_tier"] == "internal_ival"
    assert res["Valuation_Source"] == "≈ Est. (IVal v2)"
    assert res["Comp_Source"] == "≈ Est. (IVal v2)"
    assert res["ival_usd"] > 1.50
    assert res["Market_Value"] == pytest.approx(res["ival_usd"], abs=0.01)
    assert res["Raw_Price"] == pytest.approx(res["ival_usd"], abs=0.01)
    assert res["Rec_Sale_Price"] == pytest.approx(res["tier_b_usd"], abs=0.01)
    assert res["Suggested_List_Price"] == pytest.approx(res["tier_b_usd"], abs=0.01)

    # Precedence 1: CardSightAI bulk anchor overrides IVal
    res_cs = valuation_engine.price_single_card(
        parallel_card,
        force_refresh=True,
        enable_thesaurus=False,
        bulk_cardsight_entry={"raw_price": 9.50, "psa9_price": 18.00, "psa10_price": 45.00},
        transport=lambda _req: [],
        db_path=db_path,
    )
    assert res_cs["fallback_tier"] == "CardSightAI_Bulk"
    assert res_cs["Market_Value"] == pytest.approx(9.50, abs=0.01)
    assert res_cs["Raw_Price"] == pytest.approx(9.50, abs=0.01)

    # Precedence 2: Accepted sold comps override both IVal and CardSightAI
    def _sold_transport(req: dict[str, Any]) -> Any:
        if req["source"] == "130point":
            return [
                {"title": "2026 Topps Chrome Baseball #88 Dylan Crews Pink Refractor RC", "item_price": 12.00, "sale_date": "2026-12-01"},
                {"title": "2026 Topps Chrome #88 Dylan Crews Pink Refractor RC", "item_price": 14.00, "sale_date": "2026-12-05"},
            ]
        return []

    res_sold = valuation_engine.price_single_card(
        parallel_card,
        force_refresh=True,
        enable_thesaurus=False,
        transport=_sold_transport,
        db_path=db_path,
    )
    assert res_sold["Comp_Count"] == 2
    assert res_sold["fallback_tier"] == "exact"
    assert res_sold["Market_Value"] >= 12.00


def test_130point_omits_negatives_while_ebay_browse_retains_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_isolated_vault(tmp_path, monkeypatch)
    sv.set_secret("EBAY_CLIENT_ID", "ebay_cid_test_b3")
    sv.set_secret("EBAY_CLIENT_SECRET", "ebay_csec_test_b3")

    card = {
        "Set": "2026 Topps Chrome Baseball",
        "Subset": "Pink Refractor",
        "Card_Number": "88",
        "Player": "Dylan Crews",
    }
    captured: list[dict[str, Any]] = []

    def _capture_transport(req: dict[str, Any]) -> Any:
        captured.append(dict(req))
        return []

    valuation_engine.fetch_tier1_sold_listings(card, transport=_capture_transport)
    valuation_engine.fetch_tier2_ebay_browse_floor(card, transport=_capture_transport)

    req_130 = next(r for r in captured if r["source"] == "130point")
    req_browse = next(r for r in captured if r["source"] == "ebay_browse")

    assert '-"' not in req_130["query"]
    assert '-"' not in req_130["data"]["query"]
    assert '-"draft picks"' in req_browse["query"]
    assert '-"collegiate"' in req_browse["query"]


def test_prewarm_status_no_store_and_reaches_done_100(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_isolated_vault(tmp_path, monkeypatch)
    monkeypatch.setattr(hub, "_get_cached_inventory_records", lambda: [{"SKU": "1000001"}], raising=False)

    def _boom_dir() -> list[dict[str, Any]]:
        raise RuntimeError("Simulated directory load error")

    monkeypatch.setattr(hub, "_get_cached_directory_records", _boom_dir, raising=False)
    monkeypatch.setattr(hub, "_get_cached_checklist_df", lambda _s="": [{"Card_Number": "1"}], raising=False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        hub._start_background_cache_prewarm()
        deadline = time.time() + 5.0
        last_data: dict[str, Any] = {}
        last_cc = ""
        while time.time() < deadline:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system/prewarm-status", timeout=5) as resp:
                last_cc = str(resp.headers.get("Cache-Control") or "")
                last_data = json.loads(resp.read().decode("utf-8"))
            if last_data.get("done") is True and last_data.get("percent") == 100:
                break
            time.sleep(0.05)

        assert "no-store" in last_cc.lower()
        assert last_data["done"] is True
        assert last_data["percent"] == 100
        assert last_data["status"] == "ready"
        assert last_data["steps"]["directory"]["status"] == "error"
        assert all(s.get("status") != "running" for s in last_data["steps"].values())

        # Verify /api/status also reflects completed cache_prewarm (never stuck at 35%)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=10) as st_resp:
            st_data = json.loads(st_resp.read().decode("utf-8"))
        assert st_data["cache_prewarm"]["done"] is True
        assert st_data["cache_prewarm"]["percent"] == 100
    finally:
        server.shutdown()
        server.server_close()
