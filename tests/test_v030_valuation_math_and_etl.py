from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pytest

from Core.pack_odds_engine import (
    check_slabsquatch_rss_feed,
    ingest_pack_odds_file,
    load_pack_odds_store,
    parse_slabsquatch_spreadsheet,
    scan_and_ingest_slabsquatch_folder,
)
from Core.pricing_policy import (
    ACTION_BUNDLE_BASE,
    ACTION_GRADE,
    ACTION_POP_TRAP,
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
from Core.valuation_store import (
    ensure_v2_valuation_schema,
    list_slabsquatch_ingests,
)


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault_dir = tmp_path / "test_vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")


# ==============================================================================
# 1. SQLite v2 Schema Idempotency & Backward-Compatible Migration
# ==============================================================================
def test_sqlite_v2_schema_idempotency_and_v029_migration(tmp_path: Path) -> None:
    db_file = tmp_path / "v2_migration.sqlite3"
    # Seed a legacy v0.29 card_valuation_audit table with an existing row
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            CREATE TABLE card_valuation_audit (
                sku TEXT PRIMARY KEY,
                stack_key TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                audit_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO card_valuation_audit (sku, stack_key, updated_at, audit_json) VALUES (?, ?, ?, ?)",
            ("1000001", "TOPPS|BASE|1", "2026-12-01T00:00:00", json.dumps({"Raw_Price": 1.25})),
        )
        conn.commit()

    # Run ensure_v2_valuation_schema twice to verify idempotency
    for _ in range(2):
        with sqlite3.connect(str(db_file)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            ensure_v2_valuation_schema(conn)
            conn.commit()

    with sqlite3.connect(str(db_file)) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for req_tbl in (
            "player_thesaurus_clusters",
            "player_benchmark_medians",
            "ai_token_budget_ledger",
            "slab_squatch_ingest_log",
            "card_valuation_audit",
            "ebay_active_market_cache",
            "api_daily_quota_ledger",
        ):
            assert req_tbl in tables

        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(card_valuation_audit)").fetchall()
        }
        for req_col in (
            "schema_version",
            "sold_low_usd",
            "sold_median_usd",
            "sold_high_usd",
            "sold_stale_warning",
            "active_floor_usd",
            "active_median_usd",
            "active_high_usd",
            "tier_a_usd",
            "tier_b_usd",
            "tier_c_usd",
            "liquidity_tier",
            "str_pct",
            "pop_dilution_risk",
            "gyr_ratio",
            "ival_usd",
            "fallback_tier",
            "v2_payload_json",
        ):
            assert req_col in cols

        row = conn.execute(
            "SELECT sku, audit_json, schema_version FROM card_valuation_audit WHERE sku = '1000001'"
        ).fetchone()
        assert row is not None
        assert json.loads(row[1])["Raw_Price"] == 1.25
        assert row[2] == 2


# ==============================================================================
# 2. Independent 5-Factor IVal (No Sold Comps, No Sealed-Box COGS)
# ==============================================================================
def test_calibrated_5factor_ival_monotonicity_ssp_attributes_and_gem_rate() -> None:
    pol = load_pricing_policy()

    # 1. $0.25 Flagship base common
    base_vet = compute_calibrated_ival(
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card_Number": "88", "Player": "Veteran Player"},
        policy=pol,
    )
    assert base_vet["base_tier_usd"] == 0.25
    assert base_vet["effective_print_run"] == 100000
    assert base_vet["condition_multiplier"] == 1.0
    assert base_vet["ival_usd"] == 0.25

    # 2. Unnumbered SSP (~50 copies via pack_odds_info)
    ssp_nn = compute_calibrated_ival(
        {"Set": "2026 Topps Allen & Ginter", "Subset": "No-Number Mini", "Card_Number": "12", "Player": "Star"},
        pack_odds_info={"est_print_run": 50},
        policy=pol,
    )
    assert ssp_nn["print_run_type"] == "pack_odds_derived"
    assert ssp_nn["effective_print_run"] == 50
    assert ssp_nn["ival_usd"] > base_vet["ival_usd"] * 20.0

    # 3. /5 On-Card Auto Relic vs Sticker Auto Relic + 1/1 sub-linear bound
    on_card_5 = compute_calibrated_ival(
        {
            "Set": "2026 Topps Chrome",
            "Subset": "Red Refractor Auto Relic",
            "Print_Run": "5",
            "Attributes": "AU, REL, RC",
            "Auto_Type": "On_Card",
            "Relic_Tier": "Game_Used",
        },
        policy=pol,
    )
    sticker_5 = compute_calibrated_ival(
        {
            "Set": "2026 Topps Chrome",
            "Subset": "Red Refractor Auto Relic",
            "Print_Run": "5",
            "Attributes": "AU, REL, RC",
            "Auto_Type": "Sticker",
            "Relic_Tier": "Unassociated",
        },
        policy=pol,
    )
    one_of_one = compute_calibrated_ival(
        {
            "Set": "2026 Topps Chrome",
            "Subset": "Superfractor Auto Relic",
            "Print_Run": "1",
            "Attributes": "AU, REL, RC",
            "Auto_Type": "On_Card",
            "Relic_Tier": "Game_Used",
        },
        policy=pol,
    )
    assert on_card_5["ival_usd"] > sticker_5["ival_usd"]
    # Sub-linear scaling: 1/1 rarity_multiplier is capped and NOT 5x of /5
    assert one_of_one["rarity_multiplier"] > on_card_5["rarity_multiplier"]
    assert one_of_one["rarity_multiplier"] < on_card_5["rarity_multiplier"] * 2.5

    # 4. Serial chase flags (1/N, N/N, jersey match)
    chase_1 = compute_calibrated_ival(
        {
            "Set": "2026 Topps Chrome",
            "Subset": "Gold Refractor",
            "Print_Run": "50",
            "Serial_Number": "1/50",
            "Jersey_Number": "1",
        },
        policy=pol,
    )
    non_chase = compute_calibrated_ival(
        {
            "Set": "2026 Topps Chrome",
            "Subset": "Gold Refractor",
            "Print_Run": "50",
            "Serial_Number": "17/50",
            "Jersey_Number": "1",
        },
        policy=pol,
    )
    assert "first_in_run" in chase_1["serial_chase_flags"]
    assert "jersey_match" in chase_1["serial_chase_flags"]
    assert chase_1["ival_usd"] > non_chase["ival_usd"]

    # 5. Card Designation Gate: Veteran scales more conservatively than 1st Bowman
    bowman_1st = compute_calibrated_ival(
        {"Set": "2026 Bowman", "Subset": "Chrome Prospects", "Attributes": "1st Bowman"},
        player_index=3.0,
        policy=pol,
    )
    vet_idx = compute_calibrated_ival(
        {"Set": "2026 Bowman", "Subset": "Base"},
        player_index=3.0,
        policy=pol,
    )
    assert bowman_1st["effective_player_factor"] > vet_idx["effective_player_factor"]

    # 6. Gem-rate-scaled condition_multiplier (36% tough gem > 55% easy gem for PSA 10)
    psa10_tough = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Base", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"},
        gem_rate=0.36,
        policy=pol,
    )
    psa10_easy = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Base", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"},
        gem_rate=0.55,
        policy=pol,
    )
    assert psa10_tough["condition_multiplier"] > psa10_easy["condition_multiplier"]

    # BGS 9.5 in 60-80% of PSA 10; SGC 10 pre-1980 vintage parity vs modern
    bgs95 = compute_calibrated_ival(
        {"Set": "2026 Topps Chrome", "Subset": "Base", "Is_Graded": "True", "Grading_Company": "BGS", "Graded_Grade": "9.5"},
        gem_rate=0.55,
        policy=pol,
    )
    assert 0.60 * psa10_easy["condition_multiplier"] <= bgs95["condition_multiplier"] <= 0.80 * psa10_easy["condition_multiplier"]

    sgc_vintage = compute_calibrated_ival(
        {"Set": "1975 Topps", "Subset": "Base", "Is_Graded": "True", "Grading_Company": "SGC", "Graded_Grade": "10"},
        gem_rate=0.55,
        policy=pol,
    )
    sgc_modern = compute_calibrated_ival(
        {"Set": "2026 Topps", "Subset": "Base", "Is_Graded": "True", "Grading_Company": "SGC", "Graded_Grade": "10"},
        gem_rate=0.55,
        policy=pol,
    )
    assert sgc_vintage["condition_multiplier"] > sgc_modern["condition_multiplier"]


# ==============================================================================
# 3. Unified compute_valuation_math(): Dual Ranges, 0% STR Bridge, Venue & eBay Fees, GYR
# ==============================================================================
def test_compute_valuation_math_dual_ranges_stale_bridge_venue_and_ebay_fees() -> None:
    pol = load_pricing_policy()
    ref_now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)

    # Venue buyer's premium normalization
    assert normalize_venue_comp_price(122.00, venue="goldin", policy=pol) == 100.00
    assert normalize_venue_comp_price(120.00, venue="fanatics_collect", policy=pol) == 100.00

    # eBay $0.30 (<= $10.00) vs $0.40 (> $10.00) fixed order fee
    fee_under = calculate_ebay_order_fee(10.00, policy=pol)
    fee_over = calculate_ebay_order_fee(10.01, policy=pol)
    assert fee_under["fixed_fee"] == 0.30
    assert fee_over["fixed_fee"] == 0.40

    # 0% STR stale-comp bridge: $20-$50 9-month-old sales (median $35) vs $100-$125 active BINs
    card = {
        "Set": "2025 Topps Chrome",
        "Subset": "Gold Refractor",
        "Card_Number": "77",
        "Player": "Star Player",
        "Print_Run": "50",
    }
    stale_sold = [
        {"item_price": 20.00, "sale_date": "2026-03-01", "venue": "ebay"},
        {"item_price": 35.00, "sale_date": "2026-03-10", "venue": "ebay"},
        {"item_price": 50.00, "sale_date": "2026-03-15", "venue": "ebay"},
    ]
    active_bins = [
        {"item_price": 100.00, "shipping_price": 0.0},
        {"item_price": 115.00, "shipping_price": 0.0},
        {"item_price": 125.00, "shipping_price": 0.0},
    ]
    res = compute_valuation_math(
        card,
        sold_comps=stale_sold,
        active_listings=active_bins,
        pop_stats={"psa10_pop": 800, "total_pop": 1100, "gem_rate": 0.7273},
        psa10_comps=[140.00],
        reference_now=ref_now,
        policy=pol,
    )

    assert res["completed_sales_range"]["stale_warning"] is True
    assert res["completed_sales_range"]["median_usd"] == 35.00
    assert res["current_listings_range"]["lowest_bin_usd"] == 100.00
    assert res["current_listings_range"]["active_high_usd"] == 125.00
    assert res["str_pct"] == 0.0
    assert res["liquidity_tier"] == "ILLIQUID"
    assert res["stale_zero_str_bridge_applied"] is True

    tier_a = res["recommended_list_prices"]["quick_liquidation_usd"]
    tier_b = res["recommended_list_prices"]["market_clearing_bin_obo_usd"]
    tier_c = res["recommended_list_prices"]["patient_breakout_ask_usd"]
    assert 35.00 < tier_b < 100.00
    assert tier_a <= tier_b <= tier_c

    # GYR > 2.5 and gem_rate > 60% -> pop_dilution_risk == HIGH
    gyr_high = compute_gyr_and_pop_dilution(35.00, 140.00, 24.99, gem_rate=0.72, policy=pol)
    assert gyr_high["gyr_ratio"] > 2.5
    assert gyr_high["pop_dilution_risk"] == "HIGH"
    assert res["pop_dilution_risk"] == "HIGH"

    # All 14 canonical CSV columns present
    for col in (
        "Raw_Price", "Valuation_Source", "Min_Sale_Price", "Rec_Sale_Price",
        "PSA_9_Price", "BGS_9_5_Price", "PSA_10_Price",
        "Est_Graded_PSA", "Est_Graded_BGS", "EV_PSA", "EV_BGS",
        "Best_Grader", "Max_Net_Gain", "Recommended_Action",
    ):
        assert col in res["canonical_csv"]


# ==============================================================================
# 4. Grade-Balanced EV (< 7.0 Guard & Probability-Weighted 9.5 EV)
# ==============================================================================
def test_grading_ev_below_7_guard_and_dugout_vault_dynamic_fees() -> None:
    pol = load_pricing_policy()

    # $5.50 raw card with Est_PSA 6.5 MUST be blocked by < 7.0 guard (never assume PSA 10 upside)
    ev_low_grade = calculate_grading_ev_and_roi(
        5.50,
        projected_psa9=25.00,
        projected_psa10=180.00,
        est_psa=6.5,
        policy=pol,
    )
    assert ev_low_grade["grade_guard_triggered"] is True
    assert ev_low_grade["recommended_action"] == ACTION_SELL_RAW
    assert ev_low_grade["est_graded_psa"] < 10.0
    assert float(ev_low_grade["psa_prob_distribution"].get("10.0", 0.0)) == 0.0

    # Est_PSA 9.5 computes probability-weighted EV and supports DugoutVault dynamic fees
    mock_tiers_cache = {
        "PSA": [{"tier": "Value Bulk", "price": 19.99, "max_value": 500.0, "turnaround": "45 Bus. Days", "status": "open"}],
        "BGS": [{"tier": "Base (no subgrades)", "price": 24.95, "max_value": 500.0, "turnaround": "30 Bus. Days", "status": "open"}],
    }
    ev_95 = calculate_grading_ev_and_roi(
        22.00,
        projected_psa9=42.00,
        projected_psa10=145.00,
        est_psa=9.5,
        grading_tiers_cache=mock_tiers_cache,
        policy=pol,
    )
    assert ev_95["grade_guard_triggered"] is False
    assert ev_95["grading_fee_psa"] == 19.99
    assert ev_95["recommended_action"] == ACTION_GRADE
    assert ev_95["ev_psa"] > 22.00

    # Low-Gem Pop Trap remains distinct
    ev_trap = calculate_grading_ev_and_roi(
        8.00,
        projected_psa9=15.00,
        projected_psa10=55.00,
        est_psa=9.5,
        psa10_pop=1200,
        total_pop=6000,
        policy=pol,
    )
    assert ev_trap["recommended_action"] == ACTION_POP_TRAP


# ==============================================================================
# 5. Dynamic Portfolio-Balanced Floor (200 Sub-$1 Base + 15 Hits)
# ==============================================================================
def test_dynamic_portfolio_balanced_floor_cross_subsidy() -> None:
    pol = load_pricing_policy()
    strategy = {"computed_unit_cogs_and_overhead": 0.75, "per_set_unit_cogs": {"2026 Topps": 0.75}}

    records = [
        {"SKU": f"BASE_{i:03d}", "Set": "2026 Topps", "Subset": "Base", "Player": f"Player {i}", "Raw_Price": "0.25", "Status": "In Stock"}
        for i in range(1, 201)
    ] + [
        {"SKU": f"HIT_{j:02d}", "Set": "2026 Topps", "Subset": "Gold Foil", "Print_Run": "50", "Player": f"Star {j}", "Raw_Price": "35.00", "Status": "In Stock"}
        for j in range(1, 16)
    ]

    port = compute_portfolio_balanced_floors(records, pricing_policy=pol, pricing_strategy=strategy, marketplace="ebay")
    summary = port["summary"]
    assert summary["for_sale_count"] == 215
    assert summary["hit_count"] == 15
    assert summary["sub_dollar_base_count"] == 200
    assert summary["hit_surplus_pool_usd"] > 300.0
    assert summary["total_subsidy_applied_usd"] > 0.0
    assert summary["portfolio_breakeven_met"] is True
    assert summary["aggregate_projected_net_profit_usd"] > 0.0

    sample_base = port["per_sku"]["BASE_001"]
    assert sample_base["bundle_recommended"] is True
    assert sample_base["dynamic_floor_usd"] == 1.25
    assert sample_base["dynamic_floor_usd"] < sample_base["unsubsidized_breakeven_usd"]


# ==============================================================================
# 6. SlabSquatch .xlsx/.csv ETL, Watched Folder SHA-256 Dedup & RSS Hook
# ==============================================================================
def test_slabsquatch_xlsx_csv_etl_watched_folder_and_rss(tmp_path: Path) -> None:
    db_file = tmp_path / "etl_cache.sqlite3"
    store_file = tmp_path / "Set_Pack_Odds.json"
    imports_dir = tmp_path / "SlabSquatch_Imports"
    imports_dir.mkdir(parents=True, exist_ok=True)

    # 1. Create a realistic SlabSquatch .xlsx workbook in tmp_path
    xlsx_path = imports_dir / "2026_Topps_Series_1_SlabSquatch.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Print Runs"
    ws1.append(["Parallel", "Serial Cap", "Est Print Run", "Hobby", "Jumbo", "Blaster"])
    ws1.append(["Gold", "/2026", 2026, "1:12", "1:4", "1:45"])
    ws1.append(["No-Number Mini", "", 50, "1:480", "1:160", ""])
    ws1.append(["Base Foil Filigree", "", 820, "1:30", "1:10", "1:110"])
    ws2 = wb.create_sheet("Format EV")
    ws2.append(["Format", "Box Price", "Cost Per Auto", "Hit Rate", "Box EV"])
    ws2.append(["Hobby", 95.0, 95.0, "1:24", 72.5])
    ws2.append(["Jumbo", 195.0, 65.0, "1:10", 162.0])
    wb.save(xlsx_path)

    # 2. Create a companion .csv breakdown
    csv_path = imports_dir / "2026_Topps_Chrome_SlabSquatch.csv"
    csv_path.write_text(
        "Subset,Serial,Est Print Run,Hobby,Blaster,Cost Per Auto\n"
        "Refractor,,4500,1:3,1:4,\n"
        "Gold Refractor,/50,50,1:240,1:960,120.00\n",
        encoding="utf-8",
    )

    parsed_xlsx = parse_slabsquatch_spreadsheet(xlsx_path, set_name="2026 Topps Series 1")
    assert parsed_xlsx["subsets"]["no-number mini"]["est_print_run"] == 50
    assert parsed_xlsx["format_ev"]["Hobby"]["Box EV"] == 72.5

    # 3. Watched folder scan: 1st run ingests both, 2nd run skips both via SHA-256
    scan1 = scan_and_ingest_slabsquatch_folder(imports_dir=imports_dir, store_path=store_file, db_path=db_file)
    assert scan1["files_scanned"] == 2
    assert scan1["files_ingested"] == 2
    assert scan1["files_skipped_duplicate"] == 0

    scan2 = scan_and_ingest_slabsquatch_folder(imports_dir=imports_dir, store_path=store_file, db_path=db_file)
    assert scan2["files_scanned"] == 2
    assert scan2["files_ingested"] == 0
    assert scan2["files_skipped_duplicate"] == 2

    store = load_pack_odds_store(store_path=store_file)
    assert "2026 topps series 1" in store["sets"]
    assert store["sets"]["2026 topps series 1"]["format_ev"]["Jumbo"]["Cost Per Auto"] == 65.0
    csv_out = store_file.with_suffix(".csv").read_text(encoding="utf-8-sig")
    assert "Format_EV_Summary" in csv_out

    logs = list_slabsquatch_ingests(db_path=db_file)
    assert len(logs) == 2

    # 4. RSS hook: skipped in isolated mode without transport; detects new post with mock transport
    rss_iso = check_slabsquatch_rss_feed()
    assert rss_iso["skipped_isolated"] is True

    mock_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>SlabSquatch</title>
      <item>
        <title>2026 Topps Series 1 Print Runs &amp; Odds</title>
        <link>https://slabsquatch.substack.com/p/2026-topps-series-1</link>
        <pubDate>Tue, 15 Dec 2026 12:00:00 GMT</pubDate>
      </item>
      <item>
        <title>2026 Bowman Draft Print Runs</title>
        <link>https://slabsquatch.substack.com/p/2026-bowman-draft</link>
        <pubDate>Wed, 16 Dec 2026 12:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""

    rss_state = tmp_path / "rss_state.json"
    rss_res = check_slabsquatch_rss_feed(
        known_links=["https://slabsquatch.substack.com/p/2026-topps-series-1"],
        state_path=rss_state,
        transport=lambda req: {"xml": mock_xml},
    )
    assert rss_res["skipped_isolated"] is False
    assert len(rss_res["new_entries"]) == 1
    assert rss_res["new_entries"][0]["title"] == "2026 Bowman Draft Print Runs"
    assert len(rss_res["alerts"]) == 1
