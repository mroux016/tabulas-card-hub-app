from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys

import cv2
import numpy as np
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import Core.ai_comp_analyst as ai_comp_analyst
import Core.maintenance_scheduler as maintenance_scheduler
import Core.pack_odds_engine as pack_odds_engine
import Core.player_thesaurus as player_thesaurus
import Core.proxy_manager as proxy_manager
import Core.secret_vault as secret_vault
import Core.valuation_ai_pipeline as valuation_ai_pipeline
import Core.valuation_engine as valuation_engine
import Core.valuation_store as valuation_store
import cli
from Core.pricing_policy import compute_valuation_math


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "valuation_cache.sqlite3"
    store_path = tmp_path / "Set_Pack_Odds.json"
    notif_csv = tmp_path / "Notifications_History.csv"
    overrides_json = tmp_path / "player_thesaurus_overrides.json"
    imports_dir = tmp_path / "SlabSquatch_Imports"
    imports_dir.mkdir(parents=True, exist_ok=True)
    gdrive_dir = tmp_path / "GDrive_SlabSquatch"
    gdrive_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(valuation_engine, "_PROXY_ROTATION_IDX", 0)
    pack_odds_engine.clear_pack_odds_cache()
    yield {
        "root": tmp_path,
        "vault_dir": vault_dir,
        "db_path": db_path,
        "store_path": store_path,
        "notif_csv": notif_csv,
        "overrides_json": overrides_json,
        "imports_dir": imports_dir,
        "gdrive_dir": gdrive_dir,
    }


def test_negative_search_filters_and_proxy_rotation(isolated_env, monkeypatch: pytest.MonkeyPatch):
    ag_mini = {
        "Set": "2026 Topps Allen & Ginter",
        "Subset": "Mini",
        "Card_Number": "14",
        "Player": "Shohei Ohtani",
    }
    neg_ag = valuation_engine.build_negative_keywords(ag_mini)
    for expected in ('-"no number"', '-"brooklyn"', '-"stained glass"', '-"wood"', '-"metal"', '-"glossy"', '-"/25"', '-"/50"'):
        assert expected in neg_ag

    q_ag = valuation_engine.build_comp_search_query(ag_mini)
    assert '-"no number"' in q_ag
    assert '-"brooklyn"' in q_ag

    ag_brooklyn = {
        "Set": "2026 Topps Allen & Ginter",
        "Subset": "Mini Brooklyn Back",
        "Card_Number": "14",
        "Player": "Shohei Ohtani",
        "Print_Run": "/25",
    }
    neg_bk = valuation_engine.build_negative_keywords(ag_brooklyn)
    assert '-"brooklyn"' not in neg_bk
    assert '-"/25"' not in neg_bk
    assert '-"stained glass"' in neg_bk

    prizm_card = {
        "Set": "2025 Panini Prizm Football",
        "Subset": "Silver Prizm",
        "Card_Number": "10",
        "Player": "Justin Jefferson",
    }
    neg_pr = valuation_engine.build_negative_keywords(prizm_card)
    assert '-"draft picks"' in neg_pr
    assert '-"collegiate"' in neg_pr

    secret_vault.set_secret("EBAY_CLIENT_ID", "ebay-id-test")
    secret_vault.set_secret("EBAY_CLIENT_SECRET", "ebay-sec-test")
    captured_queries: list[tuple[str, str]] = []

    def mock_transport(req: dict):
        captured_queries.append((req["source"], req.get("query", "")))
        if req["source"] == "ebay_browse":
            return {"itemSummaries": [{"title": "2025 Panini Prizm Football Justin Jefferson #10 Silver Prizm", "price": {"value": "12.00"}}]}
        return []

    valuation_engine.fetch_tier1_sold_listings(prizm_card, transport=mock_transport)
    valuation_engine.fetch_tier2_ebay_browse_floor(prizm_card, transport=mock_transport)
    q_130 = next(q for s, q in captured_queries if s == "130point")
    q_browse = next(q for s, q in captured_queries if s == "ebay_browse")
    assert '-"draft picks"' not in q_130 and '-"collegiate"' not in q_130
    assert '-"draft picks"' in q_browse and '-"collegiate"' in q_browse

    # Proxy rotation honoring health & include_direct_in_rotation
    monkeypatch.setattr(
        proxy_manager,
        "load_proxy_rotation_settings",
        lambda: {"scraper_proxy_pool": ["http://p1.local:8080", "http://p2.local:8080"], "include_direct_in_rotation": False},
    )
    monkeypatch.setattr(
        proxy_manager,
        "select_best_available_proxy",
        lambda pool, preferred_index=0, **kw: {
            "has_selection": True,
            "selected_proxy": pool[preferred_index % len(pool)],
            "selected_is_direct": False,
            "available_proxies": list(pool),
        },
    )
    p1 = valuation_engine._select_proxy_dict()
    p2 = valuation_engine._select_proxy_dict()
    assert p1 == {"http": "http://p1.local:8080", "https": "http://p1.local:8080"}
    assert p2 == {"http": "http://p2.local:8080", "https": "http://p2.local:8080"}


def test_auction_house_bp_pop_fallback_and_quota_ledgers(isolated_env):
    db_path = isolated_env["db_path"]
    card = {
        "SKU": "SKU-V2-001",
        "Set": "2024 Topps Chrome",
        "Subset": "Gold Refractor",
        "Card_Number": "50",
        "Player": "Aaron Judge",
        "Print_Run": "/50",
    }

    # Test venue parsers + buyer's premium normalization in compute_valuation_math
    fc = valuation_engine.parse_fanatics_collect_comps([{"title": "Judge /50", "price": 120.0, "sale_date": "2026-12-01"}])
    gd = valuation_engine.parse_goldin_comps([{"title": "Judge /50", "price": 122.0, "sale_date": "2026-12-01"}])
    he = valuation_engine.parse_heritage_comps([{"title": "Judge /50", "price": 120.0, "sale_date": "2026-12-01"}])
    pa = valuation_engine.parse_psa_apr_comps([{"title": "Judge /50", "price": 120.0, "sale_date": "2026-12-01"}])
    assert fc[0]["venue"] == "fanatics_collect"
    assert gd[0]["venue"] == "goldin"
    assert he[0]["venue"] == "heritage"
    assert pa[0]["venue"] == "psa_apr"
    v2_norm = compute_valuation_math(card, sold_comps=fc + gd + he + pa, reference_now=datetime(2026, 12, 16, tzinfo=timezone.utc))
    # 120 / 1.20 = 100.00 and 122 / 1.22 = 100.00 -> eBay parity 100.00
    assert v2_norm["completed_sales_range"]["median_usd"] == pytest.approx(100.0, abs=0.2)

    # Set CompSniper & CompsAPI keys (no CardSightAI key -> triggers psacard.com public pop fallback)
    secret_vault.set_secret("COMPSNIPER_API_KEY", "csniper-secret-999")
    secret_vault.set_secret("COMPSAPI_API_KEY", "capi-secret-888")

    # CompSniper must NOT fire if below $5.00 or if 90d sold comps > 0
    low_skip = valuation_engine.fetch_compsniper_3yr_history(
        card, sold_90d_count=0, ival_usd=3.50, post_fee_value=3.50, transport=lambda r: [], db_path=db_path
    )
    assert low_skip["invoked"] is False
    assert low_skip["skipped_reason"] == "below_5_usd_threshold"

    seen_calls: list[str] = []

    def mock_transport(req: dict):
        src = req["source"]
        seen_calls.append(src)
        if src == "130point":
            return []
        if src == "psa_public_pop":
            return {"psa10_pop": 12, "total_pop": 24}
        if src == "compsniper":
            assert req["headers"]["Authorization"] == "Bearer csniper-secret-999"
            return {"sales": [{"title": "2024 Topps Chrome Aaron Judge #50 Gold Refractor /50", "item_price": 110.0, "sale_date": "2025-11-01"}]}
        return {}

    res = valuation_engine.price_single_card(
        card,
        force_refresh=True,
        transport=mock_transport,
        db_path=db_path,
        reference_now=datetime(2026, 12, 16, tzinfo=timezone.utc),
    )
    assert "psa_public_pop" in seen_calls
    assert "compsniper" in seen_calls
    assert res["psa10_pop"] == 12
    assert res["total_pop"] == 24
    assert res["schema_version"] == 2

    capi_res = valuation_engine.fetch_compsapi_pop_fallback(
        card,
        transport=lambda r: {"psa10_pop": 8, "total_pop": 20, "gem_rate": 0.4},
        db_path=db_path,
    )
    assert capi_res["invoked"] is True
    assert capi_res["psa10_pop"] == 8

    q = valuation_engine.get_quota_status(db_path=db_path)
    assert q["compsniper"]["limit"] == 100
    assert q["compsniper"]["used"] == 1
    assert q["compsapi"]["limit"] == 100
    assert q["compsapi"]["used"] == 1

    # Verify all 18 v2 columns + v2_payload_json were written into card_valuation_audit
    with valuation_store._connect_valuation_cache(db_path) as conn:
        row = conn.execute("SELECT * FROM card_valuation_audit WHERE sku = ?", ("SKU-V2-001",)).fetchone()
        assert row is not None
        assert row["schema_version"] == 2
        assert row["ival_usd"] is not None
        assert row["tier_a_usd"] is not None
        assert row["tier_b_usd"] is not None
        assert row["tier_c_usd"] is not None
        assert row["v2_payload_json"] and row["v2_payload_json"] != "{}"


def test_slabsquatch_dual_folder_pending_stub_and_48h_reminder(isolated_env):
    imports_dir = isolated_env["imports_dir"]
    gdrive_dir = isolated_env["gdrive_dir"]
    store_path = isolated_env["store_path"]
    db_path = isolated_env["db_path"]
    notif_csv = isolated_env["notif_csv"]

    now_dt = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    old_ts = (now_dt - timedelta(hours=52)).isoformat(timespec="seconds")
    stub_path = imports_dir / "pending_2026_topps_chrome.json"
    stub_path.write_text(
        json.dumps(
            {
                "set_name": "2026 Topps Chrome",
                "post_title": "2026 Topps Chrome Print Runs",
                "post_url": "https://slabsquatch.substack.com/p/2026-topps-chrome",
                "received_at": old_ts,
                "has_spreadsheet": False,
            }
        ),
        encoding="utf-8",
    )

    # First scan: no spreadsheet yet -> emits exactly 1 deduplicated reminder with post_url
    scan1 = pack_odds_engine.scan_and_ingest_slabsquatch_folder(
        imports_dir=imports_dir,
        gdrive_dir=gdrive_dir,
        store_path=store_path,
        db_path=db_path,
        notifications_csv=notif_csv,
        now=now_dt,
    )
    assert len(scan1["pending_reminders"]) == 1
    assert "https://slabsquatch.substack.com/p/2026-topps-chrome" in scan1["pending_reminders"][0]["message"]

    # Second scan: must NOT spam duplicate reminder
    scan2 = pack_odds_engine.scan_and_ingest_slabsquatch_folder(
        imports_dir=imports_dir,
        gdrive_dir=gdrive_dir,
        store_path=store_path,
        db_path=db_path,
        notifications_csv=notif_csv,
        now=now_dt,
    )
    assert len(scan2["pending_reminders"]) == 0
    with notif_csv.open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1

    # Drop matching CSV in Google Drive mirror folder -> ingests & auto-resolves stub
    csv_in_gd = gdrive_dir / "2026_Topps_Chrome.csv"
    csv_in_gd.write_text(
        "Set,Subset,Format,Odds,Serial_Max,Card_Count,Est_Print_Run\n"
        "2026 Topps Chrome,Gold Refractor,Hobby,1:120,50,200,50\n",
        encoding="utf-8",
    )
    scan3 = pack_odds_engine.scan_and_ingest_slabsquatch_folder(
        imports_dir=imports_dir,
        gdrive_dir=gdrive_dir,
        store_path=store_path,
        db_path=db_path,
        notifications_csv=notif_csv,
        now=now_dt,
    )
    assert scan3["gdrive_scanned"] is True
    assert scan3["files_ingested"] == 1
    assert len(scan3["pending_resolved"]) == 1
    assert not stub_path.exists()
    assert (imports_dir / "resolved" / "pending_2026_topps_chrome.json").is_file()


def test_position_locked_player_thesaurus_and_boundaries(isolated_env):
    db_path = isolated_env["db_path"]
    ovr_path = isolated_env["overrides_json"]

    # Seed benchmark medians & peers
    player_thesaurus.upsert_player_benchmark_median(
        "CeeDee Lamb",
        sport="NFL",
        brand_tier="FLAGSHIP_CHROME",
        card_class="VETERAN_AUTO",
        serial_bucket="/10",
        median_usd=180.0,
        db_path=db_path,
    )
    player_thesaurus.upsert_player_thesaurus_cluster(
        "Ja'Marr Chase",
        sport="NFL",
        position_group="WR",
        career_stage="VETERAN",
        cluster_id="NFL_WR_VETERAN",
        liquid_anchor_usd=100.0,
        peers=[
            # Violation 1: QB vs WR
            {
                "display_name": "Joe Burrow",
                "sport": "NFL",
                "position_group": "QB",
                "career_stage": "VETERAN",
                "card_role": "VETERAN_AUTO_RELIC",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 400.0,
                "liquid_anchor_usd": 150.0,
            },
            # Violation 2: RPA vs Veteran Auto Relic
            {
                "display_name": "Malik Nabers",
                "sport": "NFL",
                "position_group": "WR",
                "career_stage": "ROOKIE",
                "card_role": "RPA",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 350.0,
                "liquid_anchor_usd": 90.0,
            },
            # Valid WR Veteran Auto Relic On-Card Game-Used Ultra-High peer
            {
                "display_name": "Justin Jefferson",
                "sport": "NFL",
                "position_group": "WR",
                "career_stage": "VETERAN",
                "card_role": "VETERAN_AUTO_RELIC",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 200.0,
                "liquid_anchor_usd": 125.0,
            },
        ],
        db_path=db_path,
    )

    # Test Tier 2 Intra-Player Ladder (/25 scaled from /10)
    ceedee_25 = {
        "Set": "2024 Panini Prizm Football",
        "Subset": "Auto",
        "Player": "CeeDee Lamb",
        "Position": "WR",
        "Print_Run": "/25",
        "Attributes": "Sticker Auto",
        "brand_tier": "FLAGSHIP_CHROME",
        "card_role": "VETERAN_AUTO",
    }
    t2 = player_thesaurus.resolve_three_tier_comp_fallback(ceedee_25, db_path=db_path, overrides_path=ovr_path)
    assert t2["fallback_tier"] == "Intra_Player_Ladder"
    assert t2["anchor_usd"] > 0

    # Test Tier 3 Cross-Player Thesaurus (ONLY when Tiers 1 & 2 empty) + boundary rejections
    chase_r = {
        "Set": "2024 National Treasures Football",
        "Subset": "Treasures Auto Relic",
        "Player": "Ja'Marr Chase",
        "Position": "WR",
        "Print_Run": "/10",
        "auto_type": "ON_CARD",
        "relic_tier": "GAME_USED",
        "career_stage": "VETERAN",
        "card_role": "VETERAN_AUTO_RELIC",
        "brand_tier": "ULTRA_HIGH",
    }
    t3 = player_thesaurus.resolve_three_tier_comp_fallback(chase_r, db_path=db_path, overrides_path=ovr_path)
    assert t3["fallback_tier"] == "Thesaurus_Cross_Player"
    assert len(t3["synthesized_comps"]) == 1
    assert t3["synthesized_comps"][0]["peer_player"] == "Justin Jefferson"
    # 200 * (100/125)^0.85 = 165.45
    assert t3["anchor_usd"] == pytest.approx(200.0 * (0.8 ** 0.85), abs=0.05)

    rej_names = {r["player"]: r["reasons"] for r in t3["rejected_peers"]}
    assert any("positional_silo_mismatch" in r for r in rej_names["Joe Burrow"])
    assert any("card_role_mismatch" in r for r in rej_names["Malik Nabers"])

    # Refresh helpers from inventory records
    ref_c = player_thesaurus.refresh_player_thesaurus_from_records([chase_r | {"Raw_Price": "165.00"}], db_path=db_path, overrides_path=ovr_path)
    ref_b = player_thesaurus.refresh_player_benchmark_medians([chase_r | {"Raw_Price": "165.00"}], db_path=db_path)
    assert ref_c["clusters_written"] >= 1
    assert ref_b["benchmarks_written"] >= 1


def test_gemini4_interactions_pipeline_security_and_post_fee_gate(isolated_env, caplog):
    db_path = isolated_env["db_path"]
    raw_secret = "AIzaSyTestSecretKeyDoNotLeak999"
    secret_vault.set_secret("GEMINI_API_KEY", raw_secret)

    # 1. Static prefix >= 4096 tokens & byte-identical
    p1 = valuation_ai_pipeline.build_static_valuation_prefix()
    p2 = valuation_ai_pipeline.build_static_valuation_prefix()
    assert p1 == p2
    assert valuation_ai_pipeline.estimate_token_count(p1) >= 4096

    # 2. Flat schema check (zero nested objects, zero numeric/array bounds)
    schema_txt = json.dumps(valuation_ai_pipeline.FLAT_VALUATION_AI_SCHEMA)
    for forbidden_kw in ('"minimum"', '"maximum"', '"minItems"', '"maxItems"'):
        assert forbidden_kw not in schema_txt
    for prop_name, prop_def in valuation_ai_pipeline.FLAT_VALUATION_AI_SCHEMA["properties"].items():
        assert prop_def["type"] != "object", f"Nested object not allowed: {prop_name}"

    # 3. Post-fee $5.00 escalation gate + <7.0 grade guard
    low_common = valuation_ai_pipeline.should_escalate_to_ai(
        ival_usd=1.25,
        raw_market_usd=1.25,
        active_floor_usd=1.25,
        grading_net_ev=-12.50,  # gross est_graded_psa might be $5.50, net EV is negative
        est_psa_grade=6.5,
        sold_comps_90d=0,
    )
    assert low_common["escalate"] is False

    high_card = valuation_ai_pipeline.should_escalate_to_ai(
        ival_usd=5.50,
        raw_market_usd=5.50,
        sold_comps_90d=1,
    )
    assert high_card["escalate"] is True

    low_conf_card = valuation_ai_pipeline.should_escalate_to_ai(
        ival_usd=2.00,
        raw_market_usd=2.00,
        sold_comps_90d=5,
        disambiguation_confidence="LOW",
    )
    assert low_conf_card["escalate"] is True
    assert low_conf_card["recommended_model"] == "gemini-4-neon"

    # 4. Multimodal image creation read via Core/safe_image_io.py
    img_dir = isolated_env["root"] / "scans"
    img_dir.mkdir(parents=True, exist_ok=True)
    front_img = img_dir / "card_F.jpg"
    back_img = img_dir / "card_B.jpg"
    blank = np.full((60, 45, 3), 180, dtype=np.uint8)
    cv2.imwrite(str(front_img), blank)
    cv2.imwrite(str(back_img), blank)

    # 5. Multi-turn Interactions loop verifying tools/system_instruction re-specified & zero arithmetic drift
    captured_reqs: list[dict] = []

    def mock_interactions_transport(req: dict):
        captured_reqs.append(req)
        assert req["url"] == "https://generativelanguage.googleapis.com/v1/interactions"
        assert req["timeout"] >= 900.0
        body = req["json"]
        for bad_k in ("temperature", "top_p", "top_k", "thinkingBudget", "cachedContents", "cached_content"):
            assert bad_k not in json.dumps(body)
        assert body["generation_config"]["max_output_tokens"] == 65536
        assert body["generation_config"]["thinking_level"] in ("medium", "high", "xhigh")

        if len(captured_reqs) == 1:
            return {
                "id": "inter_turn_1",
                "status": "requires_action",
                "usage": {"total_input_tokens": 5000, "total_cached_tokens": 4200, "total_output_tokens": 120, "total_thought_tokens": 300},
                "steps": [
                    {
                        "type": "function_call",
                        "id": "call_1",
                        "name": "compute_valuation_math",
                        "arguments": {"set_name": "2026 Topps Chrome", "player": "Aaron Judge", "print_run": "/25"},
                    }
                ],
            }
        # Deliberately pass wrong arithmetic from LLM; local compute_valuation_math must overwrite it
        ai_payload = {
            "disambiguation_confidence": "HIGH",
            "card_role": "VETERAN_BASE_PARALLEL",
            "auto_type": "NONE",
            "relic_tier": "NONE",
            "disambiguated_subset": "Orange Refractor",
            "disambiguated_print_run": 25,
            "stale_warning": False,
            "sell_through_rate_pct": 99.9,
            "pop_dilution_risk": "HIGH",
            "sold_low_usd": 999.0,
            "sold_median_usd": 999.0,
            "sold_high_usd": 999.0,
            "active_floor_usd": 888.0,
            "active_median_usd": 888.0,
            "active_high_usd": 888.0,
            "quick_liquidation_usd": 999.0,
            "market_clearing_bin_obo_usd": 999.0,
            "patient_breakout_ask_usd": 999.0,
            "needs_neon_review": False,
            "accepted_comp_urls": ["https://ebay.com/itm/1"],
            "rejected_comp_reasons": [],
            "comp_audit_notes": "Clean match",
        }
        return {
            "id": "inter_turn_2",
            "status": "completed",
            "usage": {"total_input_tokens": 5200, "total_cached_tokens": 4500, "total_output_tokens": 250, "total_thought_tokens": 400},
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": json.dumps(ai_payload)}]}],
        }

    target_card = {
        "SKU": "SKU-AI-1",
        "Set": "2026 Topps Chrome",
        "Subset": "Orange Refractor",
        "Card_Number": "50",
        "Player": "Aaron Judge",
        "Print_Run": "/25",
    }
    sold_c = [
        {"title": "2026 Topps Chrome Aaron Judge #50 Orange /25", "item_price": 80.0, "sale_date": "2026-12-01"},
        {"title": "2026 Topps Chrome Aaron Judge #50 Orange /25", "item_price": 100.0, "sale_date": "2026-12-05"},
    ]
    out = valuation_ai_pipeline.run_valuation_ai_pipeline(
        target_card,
        sold_comps=sold_c,
        front_image_path=front_img,
        back_image_path=back_img,
        transport=mock_interactions_transport,
        db_path=db_path,
        bypass_gate=True,
    )
    assert out["status"] == "completed"
    assert out["turns_executed"] == 2
    # Turn 2 must preserve previous_interaction_id + tools + system_instruction
    assert captured_reqs[1]["json"]["previous_interaction_id"] == "inter_turn_1"
    assert captured_reqs[1]["json"]["tools"] == captured_reqs[0]["json"]["tools"]
    assert captured_reqs[1]["json"]["system_instruction"] == captured_reqs[0]["json"]["system_instruction"]
    # Arithmetic drift corrected by local compute_valuation_math()
    assert out["ai_output"]["sold_median_usd"] < 200.0
    assert out["ai_output"]["market_clearing_bin_obo_usd"] != 999.0

    # Verify ai_token_budget_ledger rows & soft cap fallback
    with valuation_store._connect_valuation_cache(db_path) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM ai_token_budget_ledger").fetchone()[0]
        assert cnt == 2

    cap_fallback = valuation_ai_pipeline.run_valuation_ai_pipeline(
        target_card,
        daily_cap_usd=0.0,
        transport=mock_interactions_transport,
        db_path=db_path,
        bypass_gate=True,
    )
    assert cap_fallback["status"] == "budget_cap_fallback"
    assert cap_fallback["fallback_used"] is True

    # Zero-leakage assertion: raw secret never appears in logs or result payload
    assert raw_secret not in json.dumps(out)
    assert raw_secret not in caplog.text

    # ai_comp_analyst must not send deprecated temperature
    legacy_reqs: list[dict] = []
    ai_comp_analyst.run_ai_deep_comp(
        target_card,
        model_id="gemini-4-neon",
        transport=lambda r: (legacy_reqs.append(r) or {"market_value": 95.0, "suggested_list_price": 115.0, "confidence": "high"}),
        db_path=db_path,
    )
    assert "temperature" not in json.dumps(legacy_reqs[0]["json"])

    # HTTP 402 circuit-breaker verification (reset state afterward so no state leaks)
    import Core.vision_grader as vision_grader
    try:
        with pytest.raises(vision_grader.BillingPaymentRequiredError):
            valuation_ai_pipeline.run_valuation_ai_pipeline(
                target_card,
                transport=lambda r: {"status_code": 402},
                db_path=db_path,
                bypass_gate=True,
            )
        assert vision_grader.is_billing_circuit_open("gemini") is True
    finally:
        vision_grader._BILLING_CIRCUIT_STATE.pop("gemini", None)


def test_cli_parallel_worker_registration_and_14_canonical_csv_preservation():
    for jt, icon in (("slab_squatch_etl", "📊"), ("thesaurus_refresh", "🧬"), ("ai_disambiguate_batch", "🧠")):
        assert cli.JOB_TYPE_ICON_MAP.get(jt) == icon
        assert jt not in cli.TCDB_RATE_LIMITED_JOB_TYPES
        assert cli._is_tcdb_rate_limited_job(jt) is False

    canonical_14 = {
        "Raw_Price",
        "Valuation_Source",
        "Min_Sale_Price",
        "Rec_Sale_Price",
        "PSA_9_Price",
        "BGS_9_5_Price",
        "PSA_10_Price",
        "Est_Graded_PSA",
        "Est_Graded_BGS",
        "EV_PSA",
        "EV_BGS",
        "Best_Grader",
        "Max_Net_Gain",
        "Recommended_Action",
    }
    card_row = {"SKU": "SKU-CSV-1", "Set": "2026 Topps Chrome", "Subset": "Base", "Card_Number": "1", "Player": "Aaron Judge"}
    priced = valuation_engine.build_full_valuation_payload(card_row, fallback_market_value=5.00, comp_source_label="≈ Est. (IVal v2)")
    csv_cols, ext_meta = cli.normalize_priced_card_fields(card_row, priced)
    assert set(csv_cols.keys()) == canonical_14
    assert ext_meta["Schema_Version"] == 2
    assert ext_meta["IVal_USD"] is not None
    assert ext_meta["Tier_A_USD"] is not None
    assert ext_meta["Tier_B_USD"] is not None
    assert ext_meta["Tier_C_USD"] is not None


def test_record_card_valuation_audit_minimal_legacy_dict(isolated_env):
    db_path = isolated_env["db_path"]
    valuation_engine.record_card_valuation_audit(
        "SKU-LEGACY-1",
        {"Raw_Price": 4.25, "accepted_comps": []},
        db_path=db_path,
    )
    with valuation_store._connect_valuation_cache(db_path) as conn:
        row = conn.execute("SELECT * FROM card_valuation_audit WHERE sku = ?", ("SKU-LEGACY-1",)).fetchone()
        assert row is not None
        assert row["schema_version"] == 2
        assert row["liquidity_tier"] == ""
        assert row["pop_dilution_risk"] == ""
        assert row["fallback_tier"] == ""
        assert row["v2_payload_json"] == "{}"

