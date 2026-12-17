from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

import cv2
import numpy as np
import pytest
import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import Core.config as cfg
import Core.pack_odds_engine as pack_odds_engine
import Core.player_thesaurus as player_thesaurus
from Core.pricing_policy import (
    ACTION_BUNDLE_BASE,
    ACTION_GRADE,
    ACTION_SELL_RAW,
    calculate_ebay_order_fee,
    calculate_grading_ev_and_roi,
    compute_calibrated_ival,
    compute_gyr_and_pop_dilution,
    compute_portfolio_balanced_floors,
    compute_valuation_math,
    load_pricing_policy,
    normalize_venue_comp_price,
)
import Core.secret_vault as secret_vault
import Core.settings_backup as settings_backup
import Core.valuation_ai_pipeline as valuation_ai_pipeline
import Core.valuation_engine as valuation_engine
import Core.valuation_store as valuation_store
import Core.vision_grader as vision_grader


@pytest.fixture(autouse=True)
def _isolate_phase4_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    set_lib = tmp_path / "SetLib"
    arc_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    chk_dir = base / "Data" / "Checklists_and_Resources"
    settings_dir = base / "Data" / "Settings"
    backup_dir = base / "Data" / "Backups" / "Settings"
    cache_sys = base / "Cache" / "System"
    sales_cache = base / "Cache" / "Sales_and_Market"
    logs_dir = base / "Logs" / "Logs"

    for d in (
        base,
        set_lib,
        arc_dir,
        vault_dir,
        chk_dir,
        settings_dir,
        backup_dir,
        cache_sys,
        sales_cache,
        logs_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")

    def _forbid_network(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Unmocked external network request is strictly forbidden in pytest!")

    monkeypatch.setattr(requests, "get", _forbid_network)
    monkeypatch.setattr(requests, "post", _forbid_network)
    monkeypatch.setattr(requests.Session, "request", _forbid_network)

    monkeypatch.setattr(cfg, "BASE_DIR", base, raising=False)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", base, raising=False)
    monkeypatch.setattr(cfg, "DATA_DIR", base / "Data", raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_DIR", chk_dir, raising=False)
    monkeypatch.setattr(cfg, "SETTINGS_DIR", settings_dir, raising=False)
    monkeypatch.setattr(cfg, "SETTINGS_BACKUP_DIR", backup_dir, raising=False)
    monkeypatch.setattr(cfg, "CACHE_DIR", base / "Cache", raising=False)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys, raising=False)
    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir, raising=False)
    monkeypatch.setattr(cfg, "PRICING_POLICY_FILE", settings_dir / "pricing_policy.json", raising=False)
    monkeypatch.setattr(cfg, "EXPENSES_PRICING_CONFIG_FILE", sales_cache / "pricing_strategy.json", raising=False)
    monkeypatch.setattr(cfg, "COMPUTE_SETTINGS_FILE", cache_sys / "compute_settings.json", raising=False)
    monkeypatch.setattr(cfg, "SCRAPER_SETTINGS_FILE", cache_sys / "scraper_settings.json", raising=False)
    monkeypatch.setattr(cfg, "MAINTENANCE_SCHEDULE_FILE", base / "Data" / "maintenance_schedule.json", raising=False)
    monkeypatch.setattr(cfg, "UPDATER_CONFIG_FILE", base / "Data" / "updater_config.json", raising=False)
    monkeypatch.setattr(cfg, "MARKET_SETTINGS_FILE", sales_cache / "market_alert_settings.json", raising=False)
    monkeypatch.setattr(cfg, "UI_PREFS_FILE", settings_dir / "ui_preferences.json", raising=False)
    monkeypatch.setattr(cfg, "DEFAULT_VALUATION_DB_PATH", cache_sys / "valuation_cache.sqlite3", raising=False)
    monkeypatch.setattr(pack_odds_engine, "_ORIG_CHECKLIST_DIR", chk_dir, raising=False)
    monkeypatch.setattr(settings_backup, "DEFAULT_GDRIVE_SETTINGS_BACKUP_DIR", tmp_path / "DisabledGDrive", raising=False)

    pack_odds_engine.clear_pack_odds_cache()
    yield {
        "root": tmp_path,
        "base": base,
        "chk_dir": chk_dir,
        "vault_dir": vault_dir,
        "db_path": cache_sys / "valuation_cache.sqlite3",
        "store_path": chk_dir / "Set_Pack_Odds.json",
    }
    pack_odds_engine.clear_pack_odds_cache()


# ==============================================================================
# 1. 2026 Topps Allen & Ginter Aaron Judge Mini Disambiguation
# ==============================================================================
def test_benchmark_1_ag_aaron_judge_mini_disambiguation(_isolate_phase4_env, monkeypatch: pytest.MonkeyPatch) -> None:
    root: Path = _isolate_phase4_env["root"]
    store_path: Path = _isolate_phase4_env["store_path"]
    db_path: Path = _isolate_phase4_env["db_path"]

    pack_odds_engine.save_pack_odds_store(
        {
            "sets": {
                "2026 topps allen & ginter": {
                    "set_name": "2026 Topps Allen & Ginter",
                    "source": "slabsquatch_etl",
                    "subsets": {
                        "mini": {
                            "subset_name": "Mini",
                            "subset_family": "Mini",
                            "subset_tier": 1,
                            "est_print_run": 12000,
                            "serial_max": None,
                            "rarity_rank": 1,
                        },
                        "mini a&g back": {
                            "subset_name": "Mini A&G Back",
                            "subset_family": "Mini",
                            "subset_tier": 1,
                            "est_print_run": 2500,
                            "serial_max": None,
                            "rarity_rank": 2,
                        },
                        "no-number mini": {
                            "subset_name": "No-Number Mini",
                            "subset_family": "Mini",
                            "subset_tier": 2,
                            "est_print_run": 50,
                            "serial_max": None,
                            "rarity_rank": 3,
                        },
                        "brooklyn back mini": {
                            "subset_name": "Brooklyn Back Mini",
                            "subset_family": "Mini",
                            "subset_tier": 2,
                            "est_print_run": 25,
                            "serial_max": 25,
                            "rarity_rank": 4,
                        },
                    },
                }
            }
        },
        store_path=store_path,
    )

    std_mini = {"SKU": "AG-1", "Set": "2026 Topps Allen & Ginter", "Subset": "Mini", "Card_Number": "99", "Player": "Aaron Judge"}
    ag_back = {"SKU": "AG-2", "Set": "2026 Topps Allen & Ginter", "Subset": "Mini A&G Back", "Card_Number": "99", "Player": "Aaron Judge"}
    no_num = {"SKU": "AG-3", "Set": "2026 Topps Allen & Ginter", "Subset": "No-Number Mini", "Card_Number": "99", "Player": "Aaron Judge"}
    brooklyn = {"SKU": "AG-4", "Set": "2026 Topps Allen & Ginter", "Subset": "Brooklyn Back Mini", "Card_Number": "99", "Player": "Aaron Judge", "Print_Run": "/25"}

    neg_std = valuation_engine.build_negative_keywords(std_mini)
    assert '-"a&g back"' in neg_std
    assert '-"no number"' in neg_std
    assert '-"brooklyn"' in neg_std
    assert '-"/25"' in neg_std

    neg_agb = valuation_engine.build_negative_keywords(ag_back)
    assert '-"a&g back"' not in neg_agb
    assert '-"no number"' in neg_agb
    assert '-"brooklyn"' in neg_agb

    neg_nn = valuation_engine.build_negative_keywords(no_num)
    assert '-"no number"' not in neg_nn
    assert '-"a&g back"' in neg_nn
    assert '-"brooklyn"' in neg_nn

    neg_bk = valuation_engine.build_negative_keywords(brooklyn)
    assert '-"brooklyn"' not in neg_bk
    assert '-"/25"' not in neg_bk
    assert '-"no number"' in neg_bk

    pol = load_pricing_policy()
    iv_std = compute_calibrated_ival(std_mini, policy=pol)
    iv_agb = compute_calibrated_ival(ag_back, policy=pol)
    iv_nn = compute_calibrated_ival(no_num, policy=pol)
    iv_bk = compute_calibrated_ival(brooklyn, policy=pol)

    assert iv_nn["print_run_type"] == "pack_odds_derived"
    assert iv_nn["effective_print_run"] == 50
    assert iv_std["ival_usd"] < iv_agb["ival_usd"] < iv_nn["ival_usd"] < iv_bk["ival_usd"]
    assert iv_nn["ival_usd"] > iv_std["ival_usd"] * 15.0
    assert iv_bk["ival_usd"] < iv_nn["ival_usd"] * 2.0

    # Escalation on LOW confidence -> Gemini 4 Neon + multimodal images via Core/safe_image_io.py
    gate = valuation_ai_pipeline.should_escalate_to_ai(
        ival_usd=iv_nn["ival_usd"],
        raw_market_usd=iv_nn["ival_usd"],
        sold_comps_90d=5,
        disambiguation_confidence="LOW",
    )
    assert gate["escalate"] is True
    assert gate["recommended_model"] == "gemini-4-neon"

    img_dir = root / "ag_scans"
    img_dir.mkdir(parents=True, exist_ok=True)
    f_img = img_dir / "AG3_F.jpg"
    b_img = img_dir / "AG3_B.jpg"
    tpl_img = img_dir / "tcdb_ag_no_num_tpl.jpg"
    for p, val in ((f_img, 180), (b_img, 140), (tpl_img, 160)):
        cv2.imwrite(str(p), np.full((64, 48, 3), val, dtype=np.uint8))

    safe_calls: list[str] = []
    orig_imread = valuation_ai_pipeline.imread_safe

    def _spy_imread(path_arg: Any, *a: Any, **kw: Any) -> Any:
        safe_calls.append(Path(path_arg).name)
        return orig_imread(path_arg, *a, **kw)

    monkeypatch.setattr(valuation_ai_pipeline, "imread_safe", _spy_imread)
    secret_vault.set_secret("GEMINI_API_KEY", "AIzaMockNeonBenchmarkKey")

    sent_bodies: list[dict[str, Any]] = []

    def _mock_neon_transport(req: dict[str, Any]) -> dict[str, Any]:
        sent_bodies.append(req["json"])
        return {
            "id": "inter_ag_neon_1",
            "status": "completed",
            "usage": {"total_input_tokens": 5400, "total_cached_tokens": 4500, "total_output_tokens": 220, "total_thought_tokens": 350},
            "output_text": json.dumps(
                {
                    "disambiguation_confidence": "HIGH",
                    "card_role": "VETERAN_BASE_PARALLEL",
                    "auto_type": "NONE",
                    "relic_tier": "NONE",
                    "disambiguated_subset": "No-Number Mini",
                    "disambiguated_print_run": 50,
                    "stale_warning": False,
                    "sell_through_rate_pct": 0.0,
                    "pop_dilution_risk": "LOW",
                    "sold_low_usd": 0.0,
                    "sold_median_usd": iv_nn["ival_usd"],
                    "sold_high_usd": 0.0,
                    "active_floor_usd": 0.0,
                    "active_median_usd": 0.0,
                    "active_high_usd": 0.0,
                    "quick_liquidation_usd": iv_nn["ival_usd"],
                    "market_clearing_bin_obo_usd": iv_nn["ival_usd"] * 1.18,
                    "patient_breakout_ask_usd": iv_nn["ival_usd"] * 1.45,
                    "needs_neon_review": False,
                    "accepted_comp_urls": [],
                    "rejected_comp_reasons": ["Excluded Brooklyn /25 and A&G Back"],
                    "comp_audit_notes": "Verified missing card number on _B.jpg against TCDB template.",
                }
            ),
        }

    out = valuation_ai_pipeline.run_valuation_ai_pipeline(
        no_num | {"disambiguation_confidence": "LOW"},
        model_id=gate["recommended_model"],
        thinking_level="high",
        front_image_path=f_img,
        back_image_path=b_img,
        reference_image_paths=[tpl_img],
        transport=_mock_neon_transport,
        db_path=db_path,
    )
    assert out["status"] == "completed"
    assert out["model_id"] == "gemini-4-neon"
    assert safe_calls == ["AG3_F.jpg", "AG3_B.jpg", "tcdb_ag_no_num_tpl.jpg"]
    img_blocks = [b for b in sent_bodies[0]["input"] if isinstance(b, dict) and b.get("type") == "image"]
    assert len(img_blocks) == 3


# ==============================================================================
# 2. 2025 Amon-Ra St. Brown Auto Relic /5 (Zero Exact Comps)
# ==============================================================================
def test_benchmark_2_amon_ra_auto_relic_5_three_tier_fallback(tmp_path: Path) -> None:
    db_ladder = tmp_path / "ladder.sqlite3"
    db_thes = tmp_path / "thesaurus.sqlite3"
    ovr_path = tmp_path / "overrides.json"

    amon_ra = {
        "Set": "2025 Panini National Treasures Football",
        "Subset": "Treasures Auto Relic",
        "Card_Number": "14",
        "Player": "Amon-Ra St. Brown",
        "Position": "WR",
        "Print_Run": "/5",
        "auto_type": "ON_CARD",
        "relic_tier": "GAME_USED",
        "career_stage": "VETERAN",
        "card_role": "VETERAN_AUTO_RELIC",
        "brand_tier": "ULTRA_HIGH",
    }

    # Part A: Tier 2 Intra_Player_Ladder takes precedence over Tier 3 when available
    player_thesaurus.upsert_player_benchmark_median(
        "Amon-Ra St. Brown",
        sport="NFL",
        brand_tier="ULTRA_HIGH",
        card_class="VETERAN_AUTO_RELIC",
        serial_bucket="/10",
        median_usd=160.0,
        db_path=db_ladder,
    )
    player_thesaurus.upsert_player_thesaurus_cluster(
        "Amon-Ra St. Brown",
        sport="NFL",
        position_group="WR",
        career_stage="VETERAN",
        cluster_id="NFL_WR_VETERAN",
        liquid_anchor_usd=95.0,
        peers=[
            {
                "display_name": "Justin Jefferson",
                "sport": "NFL",
                "position_group": "WR",
                "career_stage": "VETERAN",
                "card_role": "VETERAN_AUTO_RELIC",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 300.0,
                "liquid_anchor_usd": 150.0,
            }
        ],
        db_path=db_ladder,
    )
    t2 = player_thesaurus.resolve_three_tier_comp_fallback(amon_ra, sold_comps=(), db_path=db_ladder, overrides_path=ovr_path)
    assert t2["fallback_tier"] == "Intra_Player_Ladder"
    assert t2["anchor_usd"] > 160.0

    # Part B: When Tiers 1 & 2 are empty -> Tier 3 Thesaurus_Cross_Player locked to Tier-1 NFL WRs
    player_thesaurus.upsert_player_thesaurus_cluster(
        "Amon-Ra St. Brown",
        sport="NFL",
        position_group="WR",
        career_stage="VETERAN",
        cluster_id="NFL_WR_VETERAN",
        liquid_anchor_usd=95.0,
        peers=[
            {
                "display_name": "Patrick Mahomes",
                "sport": "NFL",
                "position_group": "QB",
                "career_stage": "VETERAN",
                "card_role": "VETERAN_AUTO_RELIC",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 950.0,
                "liquid_anchor_usd": 350.0,
            },
            {
                "display_name": "Marvin Harrison Jr.",
                "sport": "NFL",
                "position_group": "WR",
                "career_stage": "ROOKIE",
                "card_role": "RPA",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 420.0,
                "liquid_anchor_usd": 110.0,
            },
            {
                "display_name": "Justin Jefferson",
                "sport": "NFL",
                "position_group": "WR",
                "career_stage": "VETERAN",
                "card_role": "VETERAN_AUTO_RELIC",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 300.0,
                "liquid_anchor_usd": 150.0,
            },
            {
                "display_name": "CeeDee Lamb",
                "sport": "NFL",
                "position_group": "WR",
                "career_stage": "VETERAN",
                "card_role": "VETERAN_AUTO_RELIC",
                "auto_type": "ON_CARD",
                "relic_tier": "GAME_USED",
                "brand_tier": "ULTRA_HIGH",
                "comp_sale_usd": 260.0,
                "liquid_anchor_usd": 120.0,
            },
        ],
        db_path=db_thes,
    )
    t3 = player_thesaurus.resolve_three_tier_comp_fallback(amon_ra, sold_comps=(), db_path=db_thes, overrides_path=ovr_path)
    assert t3["fallback_tier"] == "Thesaurus_Cross_Player"
    accepted_peers = {c["peer_player"] for c in t3["synthesized_comps"]}
    assert accepted_peers == {"Justin Jefferson", "CeeDee Lamb"}

    rej_map = {r["player"]: r["reasons"] for r in t3["rejected_peers"]}
    assert any("positional_silo_mismatch" in reason for reason in rej_map["Patrick Mahomes"])
    assert any("card_role_mismatch" in reason for reason in rej_map["Marvin Harrison Jr."])

    exp_jj = round(300.0 * ((95.0 / 150.0) ** 0.85), 2)
    exp_cd = round(260.0 * ((95.0 / 120.0) ** 0.85), 2)
    assert t3["anchor_usd"] == pytest.approx((exp_jj + exp_cd) / 2.0, abs=0.05)

    math_out = compute_valuation_math(amon_ra, sold_comps=(), fallback_anchor=t3)
    assert math_out["fallback_tier"] == "Thesaurus_Cross_Player"
    assert math_out["fmv_usd"] == pytest.approx(t3["anchor_usd"], abs=0.05)


# ==============================================================================
# 3. Stale Completed Sales vs. Inflated Active Supply Wall
# ==============================================================================
def test_benchmark_3_stale_sales_vs_inflated_active_supply_wall() -> None:
    ref_now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    card = {
        "Set": "2025 Topps Chrome",
        "Subset": "Gold Refractor",
        "Card_Number": "22",
        "Player": "Star Veteran",
        "Print_Run": "/50",
    }
    # 10 sales 9 months ago ($20-$50, exact median $35.00)
    stale_prices = [20.0, 24.0, 28.0, 30.0, 34.0, 36.0, 40.0, 42.0, 46.0, 50.0]
    stale_sales = [
        {"item_price": p, "sale_date": f"2026-03-{i + 1:02d}", "venue": "ebay"}
        for i, p in enumerate(stale_prices)
    ]
    # 5 inflated active BIN listings ($100-$125)
    active_wall = [
        {"item_price": p, "shipping_price": 0.0}
        for p in (100.0, 105.0, 115.0, 120.0, 125.0)
    ]

    res = compute_valuation_math(
        card,
        sold_comps=stale_sales,
        active_listings=active_wall,
        reference_now=ref_now,
    )
    cs = res["completed_sales_range"]
    cl = res["current_listings_range"]

    assert cs["stale_warning"] is True
    assert cs["sold_90d_count"] == 0
    assert cs["low_usd"] >= 20.0
    assert cs["median_usd"] == 35.00
    assert cs["high_usd"] <= 50.0
    assert cl["lowest_bin_usd"] == 100.00
    assert 115.0 <= cl["active_high_usd"] <= 125.00
    assert cl["active_median_usd"] >= 105.00
    assert res["str_pct"] == 0.0
    assert res["liquidity_tier"] == "ILLIQUID"
    assert res["stale_zero_str_bridge_applied"] is True

    tier_b = res["recommended_list_prices"]["market_clearing_bin_obo_usd"]
    assert 50.0 < tier_b < 99.0


# ==============================================================================
# 4. Grade-Balanced $5.00 Post-Fee Escalation & Pop-Dilution Guard
# ==============================================================================
def test_benchmark_4_grade_balanced_post_fee_escalation_and_pop_dilution(_isolate_phase4_env) -> None:
    db_path: Path = _isolate_phase4_env["db_path"]
    pol = load_pricing_policy()

    # Card A: $5.50 raw, Est_PSA 9.5, gem_rate=0.36, < 3 comps -> escalates & accounts for PSA 9 downside
    ev_a = calculate_grading_ev_and_roi(
        5.50,
        projected_psa9=12.00,
        projected_psa10=45.00,
        est_psa=9.5,
        gem_rate=0.36,
        policy=pol,
    )
    assert 12.00 < ev_a["est_graded_psa"] < 45.00
    assert ev_a["psa_prob_distribution"]["10.0"] < cfg.PSA_PROB_MATRIX[9.5][10.0]
    gate_a = valuation_ai_pipeline.should_escalate_to_ai(
        ival_usd=5.50,
        raw_market_usd=5.50,
        grading_net_ev=ev_a["grading_net_ev"],
        est_psa_grade=9.5,
        sold_comps_90d=2,
    )
    assert gate_a["escalate"] is True

    # Card B: $5.50 raw, Est_PSA 6.5 -> < 7.0 guard blocks grading and never assumes PSA 10 upside
    ev_b = calculate_grading_ev_and_roi(
        5.50,
        projected_psa9=25.00,
        projected_psa10=150.00,
        est_psa=6.5,
        est_bgs=6.5,
        policy=pol,
    )
    assert ev_b["grade_guard_triggered"] is True
    assert ev_b["recommended_action"] == ACTION_SELL_RAW
    assert ev_b["psa_prob_distribution"].get("10.0", 0.0) == 0.0
    assert ev_b["est_graded_psa"] < 10.0

    # Card C: $1.25 raw common, Est_PSA 9.0, gross est_graded_psa >= $5.00 but negative post-fee grading_net_ev
    ev_c = calculate_grading_ev_and_roi(
        1.25,
        projected_psa9=5.00,
        projected_psa10=12.00,
        est_psa=9.0,
        policy=pol,
    )
    assert ev_c["est_graded_psa"] >= 5.00
    assert ev_c["grading_net_ev"] < 0.0
    gate_c = valuation_ai_pipeline.should_escalate_to_ai(
        ival_usd=1.25,
        raw_market_usd=1.25,
        active_floor_usd=1.25,
        grading_net_ev=ev_c["grading_net_ev"],
        est_psa_grade=9.0,
        sold_comps_90d=0,
    )
    assert gate_c["escalate"] is False

    pipe_c = valuation_ai_pipeline.run_valuation_ai_pipeline(
        {"SKU": "COMMON-C", "Set": "2026 Topps", "Subset": "Base", "Player": "Bench Player", "Est_PSA": "9.0"},
        sold_comps=(),
        active_listings=[{"item_price": 1.25}],
        bypass_gate=False,
        db_path=db_path,
        policy=pol,
    )
    assert pipe_c["status"] == "skipped_gate"

    # Card D: Zion-style high-print slab (gyr_ratio > 2.5 and gem_rate > 0.60) -> pop_dilution_risk == HIGH
    gyr_d = compute_gyr_and_pop_dilution(
        25.00,
        130.00,
        24.99,
        psa10_pop=14000,
        total_pop=20000,
        policy=pol,
    )
    assert gyr_d["gyr_ratio"] > 2.5
    assert gyr_d["gem_rate"] == pytest.approx(0.70, abs=0.001)
    assert gyr_d["pop_dilution_risk"] == "HIGH"


# ==============================================================================
# 5. Dynamic Portfolio-Balanced Sub-$1 Base Floor
# ==============================================================================
def test_benchmark_5_dynamic_portfolio_balanced_sub_dollar_base_floor() -> None:
    pol = load_pricing_policy()
    strategy = {"computed_unit_cogs_and_overhead": 0.97, "per_set_unit_cogs": {"2026 Topps": 0.97}}

    hit_prices = [15.0, 18.0, 22.0, 25.0, 30.0, 35.0, 40.0, 45.0, 55.0, 65.0, 75.0, 85.0, 95.0, 110.0, 120.0]
    records = [
        {"SKU": f"BASE_{i:03d}", "Set": "2026 Topps", "Subset": "Base", "Player": f"Common {i}", "Raw_Price": "0.25", "Status": "In Stock"}
        for i in range(1, 201)
    ] + [
        {"SKU": f"HIT_{j:02d}", "Set": "2026 Topps", "Subset": "Gold Foil", "Print_Run": "/50", "Player": f"Star {j}", "Raw_Price": f"{p:.2f}", "Status": "In Stock"}
        for j, p in enumerate(hit_prices, 1)
    ]

    for mp, exp_floor in (("ebay", 1.25), ("collx", 0.99)):
        port = compute_portfolio_balanced_floors(records, pricing_policy=pol, pricing_strategy=strategy, marketplace=mp)
        summary = port["summary"]
        assert summary["for_sale_count"] == 215
        assert summary["sub_dollar_base_count"] == 200
        assert summary["hit_count"] == 15
        assert summary["portfolio_breakeven_met"] is True
        assert summary["aggregate_projected_net_profit_usd"] > 0.0

        b1 = port["per_sku"]["BASE_001"]
        assert b1["unsubsidized_breakeven_usd"] >= 1.49
        assert b1["bundle_recommended"] is True
        assert b1["dynamic_floor_usd"] == exp_floor
        assert b1["dynamic_floor_usd"] < 1.49

        math_b = compute_valuation_math(
            {"SKU": "BASE_001", "Set": "2026 Topps", "Subset": "Base", "Player": "Common 1"},
            portfolio_floor_info=b1,
            marketplace=mp,
            policy=pol,
        )
        assert math_b["Recommended_Action"] == ACTION_BUNDLE_BASE


# ==============================================================================
# 6. /5 & 1/1 Power-Law Bounds + Serial-Chase Premiums + Venue Normalization
# ==============================================================================
def test_benchmark_6_power_law_bounds_serial_chase_and_venue_normalization() -> None:
    pol = load_pricing_policy()

    c_50 = compute_calibrated_ival({"Set": "2026 Topps Chrome", "Subset": "Gold Refractor", "Print_Run": "/50"}, policy=pol)
    c_5 = compute_calibrated_ival({"Set": "2026 Topps Chrome", "Subset": "Red Refractor", "Print_Run": "/5"}, policy=pol)
    c_1 = compute_calibrated_ival({"Set": "2026 Topps Chrome", "Subset": "Superfractor", "Print_Run": "1/1"}, policy=pol)

    assert c_50["rarity_multiplier"] < c_5["rarity_multiplier"] < c_1["rarity_multiplier"]
    assert c_1["rarity_multiplier"] <= pol["ival_model"]["max_rarity_multiplier"]
    assert c_1["rarity_multiplier"] < c_5["rarity_multiplier"] * 2.5

    neutral = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Gold Refractor", "Print_Run": "50", "Serial_Number": "17/50", "Jersey_Number": "23"},
        policy=pol,
    )
    first_in = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Gold Refractor", "Print_Run": "50", "Serial_Number": "1/50", "Jersey_Number": "23"},
        policy=pol,
    )
    last_in = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Gold Refractor", "Print_Run": "50", "Serial_Number": "50/50", "Jersey_Number": "23"},
        policy=pol,
    )
    jersey = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Gold Refractor", "Print_Run": "50", "Serial_Number": "23/50", "Jersey_Number": "23"},
        policy=pol,
    )
    assert "first_in_run" in first_in["serial_chase_flags"]
    assert "last_in_run" in last_in["serial_chase_flags"]
    assert "jersey_match" in jersey["serial_chase_flags"]
    for chased in (first_in, last_in, jersey):
        assert neutral["ival_usd"] < chased["ival_usd"] < neutral["ival_usd"] * 1.6

    # Venue normalization (Goldin 22% BP, Fanatics Collect 20% BP -> eBay $100 parity)
    assert normalize_venue_comp_price(122.00, venue="goldin", policy=pol) == 100.00
    assert normalize_venue_comp_price(120.00, venue="fanatics_collect", policy=pol) == 100.00

    # eBay fixed order fee tiering ($0.30 <= $10.00, $0.40 > $10.00)
    assert calculate_ebay_order_fee(10.00, policy=pol)["fixed_fee"] == 0.30
    assert calculate_ebay_order_fee(10.01, policy=pol)["fixed_fee"] == 0.40


# ==============================================================================
# 7. Real-World SlabSquatch Substack Email .txt Parsing
# ==============================================================================
def test_benchmark_7_real_world_slabsquatch_substack_email_txt_parsing(_isolate_phase4_env) -> None:
    root: Path = _isolate_phase4_env["root"]
    store_path: Path = _isolate_phase4_env["store_path"]
    db_path: Path = _isolate_phase4_env["db_path"]

    email_a = root / "2026_Topps_Basketball_SlabSquatch.txt"
    email_a.write_text(
        "Subject: 2026 Topps Chrome Basketball Early Access Deep Dive\n"
        "Here are our estimated per-card print runs:\n"
        "\n"
        "Base Card Production:\n"
        "~146,810 ea\n"
        "All-Star Game SSP (10 card CL)- ~100 ea\n"
        "Raywave (Value only)- ~5,095 ea\n"
        "Hoopers (20 card CL)- 5,760 ea\n"
        "Triumvirates (30 card CL) ~1,965 ea\n"
        "Jam Packed Green Hoops (Value/Fanatics/Mega only)- ~6,040 only\n",
        encoding="utf-8",
    )

    parsed_a = pack_odds_engine.parse_slabsquatch_spreadsheet(email_a, set_name="2026 Topps Chrome Basketball")
    subs_a = parsed_a["subsets"]
    assert subs_a["base"]["est_print_run"] == 146810
    assert subs_a["base"]["subset_tier"] == 0
    assert subs_a["all-star game ssp"]["est_print_run"] == 100
    assert subs_a["raywave"]["est_print_run"] == 5095
    assert subs_a["hoopers"]["est_print_run"] == 5760
    assert subs_a["triumvirates"]["est_print_run"] == 1965
    assert subs_a["jam packed green hoops"]["est_print_run"] == 6040

    ing1 = pack_odds_engine.ingest_pack_odds_file(
        email_a,
        set_name="2026 Topps Chrome Basketball",
        store_path=store_path,
        db_path=db_path,
    )
    assert ing1["success"] is True
    assert ing1["subsets_updated"] == 6
    ing2 = pack_odds_engine.ingest_pack_odds_file(
        email_a,
        set_name="2026 Topps Chrome Basketball",
        store_path=store_path,
        db_path=db_path,
    )
    assert ing2["skipped_duplicate"] is True

    email_b = root / "2026_Topps_Series_2_SlabSquatch.txt"
    email_b.write_text("Base production: ~241,670 ea\n", encoding="utf-8")
    parsed_b = pack_odds_engine.parse_slabsquatch_spreadsheet(email_b, set_name="2026 Topps Series 2")
    assert parsed_b["subsets"]["base"]["est_print_run"] == 241670
    assert parsed_b["subsets"]["base"]["subset_tier"] == 0


# ==============================================================================
# 8. Gemini 4 GA Interactions API & DPAPI Zero-Leakage Compliance
# ==============================================================================
def test_benchmark_8_gemini4_interactions_compliance_and_dpapi_zero_leakage(_isolate_phase4_env, caplog) -> None:
    db_path: Path = _isolate_phase4_env["db_path"]

    test_secrets = {
        "GEMINI_API_KEY": "AIzaPhase4SecretGemini111",
        "CARDSIGHT_API_KEY": "csight_phase4_secret_222",
        "EBAY_CLIENT_ID": "ebay_id_phase4_secret_333",
        "EBAY_CLIENT_SECRET": "ebay_sec_phase4_secret_444",
        "COMPSNIPER_API_KEY": "csniper_phase4_secret_555",
        "COMPSAPI_API_KEY": "capi_phase4_secret_666",
    }
    for k, v in test_secrets.items():
        secret_vault.set_secret(k, v)

    assert valuation_ai_pipeline.GEMINI_INTERACTIONS_URL.endswith("/v1/interactions")
    prefix_1 = valuation_ai_pipeline.build_static_valuation_prefix()
    prefix_2 = valuation_ai_pipeline.build_static_valuation_prefix()
    assert prefix_1 == prefix_2
    assert valuation_ai_pipeline.estimate_token_count(prefix_1) >= 4096

    schema_str = json.dumps(valuation_ai_pipeline.FLAT_VALUATION_AI_SCHEMA)
    for forbidden_kw in ('"minimum"', '"maximum"', '"minItems"', '"maxItems"'):
        assert forbidden_kw not in schema_str
    for prop in valuation_ai_pipeline.FLAT_VALUATION_AI_SCHEMA["properties"].values():
        assert prop["type"] != "object"

    card = {
        "SKU": "BENCH-8",
        "Set": "2026 Topps Chrome",
        "Subset": "Gold Refractor",
        "Card_Number": "50",
        "Player": "Aaron Judge",
        "Print_Run": "/50",
    }
    seen_reqs: list[dict[str, Any]] = []

    def _mock_transport(req: dict[str, Any]) -> dict[str, Any]:
        seen_reqs.append(req)
        assert req["url"].endswith("/v1/interactions")
        assert req["timeout"] >= 900.0
        body_json = json.dumps(req["json"])
        for bad_param in ("temperature", "top_p", "top_k", "thinkingBudget", "cachedContents", "cached_content"):
            assert bad_param not in body_json
        assert req["json"]["generation_config"]["thinking_level"] in ("medium", "high", "xhigh")
        assert req["json"]["generation_config"]["max_output_tokens"] == 65536
        return {
            "id": "inter_b8_1",
            "status": "completed",
            "usage": {"total_input_tokens": 5000, "total_cached_tokens": 4200, "total_output_tokens": 180, "total_thought_tokens": 210},
            "output_text": json.dumps(
                {
                    "disambiguation_confidence": "HIGH",
                    "card_role": "VETERAN_BASE_PARALLEL",
                    "auto_type": "NONE",
                    "relic_tier": "NONE",
                    "disambiguated_subset": "Gold Refractor",
                    "disambiguated_print_run": 50,
                    "stale_warning": False,
                    "sell_through_rate_pct": 50.0,
                    "pop_dilution_risk": "LOW",
                    "sold_low_usd": 40.0,
                    "sold_median_usd": 45.0,
                    "sold_high_usd": 50.0,
                    "active_floor_usd": 55.0,
                    "active_median_usd": 60.0,
                    "active_high_usd": 65.0,
                    "quick_liquidation_usd": 42.0,
                    "market_clearing_bin_obo_usd": 53.0,
                    "patient_breakout_ask_usd": 66.0,
                    "needs_neon_review": False,
                    "accepted_comp_urls": ["https://ebay.com/itm/1"],
                    "rejected_comp_reasons": [],
                    "comp_audit_notes": "Verified",
                }
            ),
        }

    res_ok = valuation_ai_pipeline.run_valuation_ai_pipeline(
        card,
        sold_comps=[{"item_price": 45.0, "sale_date": "2026-12-10"}],
        transport=_mock_transport,
        db_path=db_path,
        bypass_gate=True,
    )
    assert res_ok["status"] == "completed"
    assert len(seen_reqs) == 1

    # Soft-cap fallback
    res_cap = valuation_ai_pipeline.run_valuation_ai_pipeline(
        card,
        daily_cap_usd=0.0,
        transport=_mock_transport,
        db_path=db_path,
        bypass_gate=True,
    )
    assert res_cap["status"] == "budget_cap_fallback"
    assert res_cap["fallback_used"] is True

    # HTTP 402 circuit breaker (with guaranteed cleanup)
    try:
        with pytest.raises(vision_grader.BillingPaymentRequiredError):
            valuation_ai_pipeline.run_valuation_ai_pipeline(
                card,
                transport=lambda _r: {"status_code": 402},
                db_path=db_path,
                bypass_gate=True,
            )
        assert vision_grader.is_billing_circuit_open("gemini") is True
    finally:
        vision_grader._BILLING_CIRCUIT_STATE.pop("gemini", None)

    # Record valuation audit + settings snapshot + secret status check
    math_v2 = compute_valuation_math(card, sold_comps=[{"item_price": 45.0, "sale_date": "2026-12-10"}])
    valuation_engine.record_card_valuation_audit("BENCH-8", math_v2, db_path=db_path)

    snap = settings_backup.create_snapshot(reason="phase4_zero_leak_check")
    snap_txt = Path(snap["path"]).read_text(encoding="utf-8")
    exported_txt = json.dumps(settings_backup.export_snapshot("current"))
    status_txt = json.dumps(secret_vault.get_secrets_status())

    with valuation_store._connect_valuation_cache(db_path) as conn:
        audit_row = conn.execute("SELECT * FROM card_valuation_audit WHERE sku = ?", ("BENCH-8",)).fetchone()
        audit_txt = json.dumps(dict(audit_row)) if audit_row else ""

    combined_surface = "\n".join(
        [
            json.dumps(res_ok),
            json.dumps(res_cap),
            audit_txt,
            status_txt,
            snap_txt,
            exported_txt,
            caplog.text,
        ]
    )
    for raw_sec in test_secrets.values():
        assert raw_sec not in combined_surface
