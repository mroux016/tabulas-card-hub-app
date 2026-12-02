from __future__ import annotations

from datetime import datetime
import json
import math

import pandas as pd

from Core.inventory_analytics import build_inventory_value_analytics


def test_excludes_inactive_statuses_from_totals_and_sets():
    records = [
        {
            "SKU": "SKU-ACT-1",
            "Status": "In Stock",
            "Set": "2024 Topps Chrome",
            "Raw_Price": "20.00",
            "Rec_Sale_Price": "25.00",
        },
        {
            "SKU": "SKU-SOLD-1",
            "Status": "Sold",
            "Set": "2024 Topps Chrome",
            "Raw_Price": "500.00",
            "Rec_Sale_Price": "600.00",
            "EV_PSA": "900.00",
        },
        {
            "SKU": "SKU-ARCH-1",
            "Status": "Archived",
            "Set": "Archived Only Set",
            "Raw_Price": "120.00",
        },
        {
            "SKU": "SKU-DISP-1",
            "Status": "disposed ",
            "Set": "2024 Topps Chrome",
            "Raw_Price": "80.00",
        },
    ]

    result = build_inventory_value_analytics(records)
    summary = result["summary"]

    assert summary["total_active_cards"] == 1
    assert summary["excluded_inactive_count"] == 3
    assert summary["current_total_worth"] == 20.0
    assert summary["selling_price_portfolio_worth"] == 25.0
    assert summary["optimal_graded_worth"] == 20.0
    assert summary["grading_margin_uplift_usd"] == 0.0
    assert [s["set_name"] for s in result["set_valuation_breakdown"]] == ["2024 Topps Chrome"]
    assert result["set_valuation_breakdown"][0]["card_count"] == 1


def test_overrides_and_dataframe_input_integration():
    df = pd.DataFrame(
        [
            {
                "SKU": "SKU-MAN-1",
                "Status": "In Stock",
                "Set": "Set A",
                "Raw_Price": "10.00",
                "Est_PSA": "10",
            },
            {
                "SKU": "SKU-COMP-1",
                "Status": "PC / Hold",
                "Set": "Set A",
                "Raw_Price": "15.00",
                "Est_PSA": "9.0",
            },
        ]
    )
    overrides = {
        "manual_values": {
            "SKU-MAN-1": {"amount": 45.0, "source": "Manual Entry", "updated_at": "2026-12-01T10:00:00Z"},
            "SKU-COMP-1": {"amount": 20.0, "source": "Manual Entry", "updated_at": "2026-12-01T08:00:00Z"},
        },
        "custom_comps": {
            "SKU-COMP-1": {
                "comp_value": 50.0,
                "multiplier": 1.1,
                "source": "Comp: eBay Sold",
                "updated_at": "2026-12-01T12:00:00Z",
            }
        },
    }

    result = build_inventory_value_analytics(df, overrides=overrides)
    summary = result["summary"]

    assert summary["total_active_cards"] == 2
    assert summary["valued_cards"] == 2
    assert summary["current_raw_worth"] == 100.0  # 45.0 + 55.0
    assert summary["current_total_worth"] == 100.0
    assert summary["selling_price_portfolio_worth"] == 100.0


def test_raw_graded_selling_price_and_delta_math():
    records = [
        # Raw card with explicit Rec_Sale_Price
        {
            "SKU": "SKU-RAW-1",
            "Status": "In Stock",
            "Set": "2023 Prizm",
            "Raw_Price": "40.00",
            "Rec_Sale_Price": "55.00",
        },
        # Raw card without Rec_Sale_Price -> falls back to current-state worth (30.00)
        {
            "SKU": "SKU-RAW-2",
            "Status": "In Stock",
            "Set": "2023 Prizm",
            "Raw_Price": "30.00",
            "Rec_Sale_Price": "",
        },
        # Graded PSA 10 slab with explicit Rec_Sale_Price
        {
            "SKU": "SKU-SLAB-1",
            "Status": "In Stock",
            "Set": "2023 Prizm",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "Raw_Price": "25.00",
            "PSA_10_Price": "150.00",
            "Rec_Sale_Price": "165.00",
        },
    ]

    result = build_inventory_value_analytics(records)
    summary = result["summary"]

    assert summary["raw_card_count"] == 2
    assert summary["graded_card_count"] == 1
    assert summary["current_raw_worth"] == 70.0
    assert summary["current_graded_worth"] == 150.0
    assert summary["current_total_worth"] == 220.0
    assert summary["cards_with_selling_price"] == 2
    assert summary["explicit_selling_price_total"] == 220.0  # 55 + 165
    assert summary["selling_price_portfolio_worth"] == 250.0  # 55 + 30 + 165
    assert summary["selling_price_worth"] == 250.0
    assert summary["selling_vs_current_delta"] == 30.0


def test_optimal_graded_worth_and_positive_uplift_math():
    records = [
        # Positive net EV raw card (EV_PSA is already net of grading fee)
        {
            "SKU": "SKU-POS-EV",
            "Status": "In Stock",
            "Set": "Set EV",
            "Raw_Price": "20.00",
            "EV_PSA": "65.00",
            "EV_BGS": "50.00",
            "Est_PSA": "9.5",
        },
        # Raw card with EV_* absent, falling back to Est_Graded_PSA - grading_fee_default (25.0)
        # Gross 100 - 25 = 75 net vs 30 raw => +45 uplift
        {
            "SKU": "SKU-EST-FALLBACK",
            "Status": "In Stock",
            "Set": "Set EV",
            "Raw_Price": "30.00",
            "Est_Graded_PSA": "100.00",
            "Est_PSA": "10",
        },
        # Negative-EV raw card (EV_PSA < Raw_Price) -> 0.0 uplift, does not drag down totals
        {
            "SKU": "SKU-NEG-EV",
            "Status": "In Stock",
            "Set": "Set EV",
            "Raw_Price": "40.00",
            "EV_PSA": "12.00",
            "EV_BGS": "-5.00",
            "Est_PSA": "8.0",
        },
        # Already graded slab -> never double-counted as raw uplift candidate
        {
            "SKU": "SKU-ALREADY-SLAB",
            "Status": "In Stock",
            "Set": "Set EV",
            "Is_Graded": "Yes",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "PSA_10_Price": "200.00",
            "EV_PSA": "300.00",
        },
    ]

    result = build_inventory_value_analytics(records, grading_fee_default=25.0)
    summary = result["summary"]

    # Current worth: 20 + 30 + 40 + 200 = 290
    assert summary["current_total_worth"] == 290.0
    # Uplift: (65 - 20 = 45) + (100 - 25 - 30 = 45) + 0 + 0 = 90
    assert summary["grading_uplift_candidates_count"] == 2
    assert summary["grading_margin_uplift_usd"] == 90.0
    assert summary["optimal_graded_worth"] == 380.0
    assert summary["grading_margin_uplift_pct"] == round((90.0 / 290.0) * 100.0, 1)


def test_set_breakdown_sorting_and_reconciliation():
    records = [
        {"SKU": "S1", "Status": "In Stock", "Set": "Alpha Set", "Raw_Price": "10.00"},
        {"SKU": "S2", "Status": "In Stock", "Set": "Beta Set", "Raw_Price": "50.00", "EV_PSA": "80.00"},
        {"SKU": "S3", "Status": "In Stock", "Set": "Gamma Set", "Raw_Price": "25.00"},
        {"SKU": "S4", "Status": "In Stock", "Set": "Alpha Set", "Raw_Price": "20.00", "Rec_Sale_Price": "30.00"},
    ]

    result = build_inventory_value_analytics(records)
    sets = result["set_valuation_breakdown"]
    summary = result["summary"]

    # Beta (50) > Alpha (30) > Gamma (25)
    assert [s["set_name"] for s in sets] == ["Beta Set", "Alpha Set", "Gamma Set"]
    assert round(sum(s["current_worth"] for s in sets), 2) == summary["current_total_worth"]
    assert round(sum(s["selling_price_worth"] for s in sets), 2) == summary["selling_price_portfolio_worth"]
    assert round(sum(s["optimal_graded_worth"] for s in sets), 2) == summary["optimal_graded_worth"]
    assert round(sum(s["grading_margin_uplift"] for s in sets), 2) == summary["grading_margin_uplift_usd"]
    assert sum(s["card_count"] for s in sets) == summary["total_active_cards"]


def test_value_history_series_parsing_sorting_and_live_point():
    today = datetime.now().strftime("%Y-%m-%d")
    records = [{"SKU": "H1", "Status": "In Stock", "Set": "Set H", "Raw_Price": "75.00", "EV_PSA": "110.00"}]
    history_rows = [
        {
            "Date": "2026-11-28",
            "Total_Cards": "3",
            "Total_Raw_Value": "60.00",
            "Total_Rec_Sale_Value": "70.00",
            "Total_Optimal_EV": "90.00",
        },
        {
            "Date": "2026-11-20",
            "Total_Cards": "2",
            "Total_Raw_Value": "40.00",
            "Total_Rec_Sale_Value": "45.00",
            "Total_Optimal_EV": "55.00",
        },
        # Stale entry for today that should be updated by live snapshot
        {
            "Date": today,
            "Total_Cards": "1",
            "Total_Raw_Value": "1.00",
            "Total_Rec_Sale_Value": "1.00",
            "Total_Optimal_EV": "1.00",
        },
    ]

    result = build_inventory_value_analytics(records, history_rows=history_rows)
    series = result["value_history_series"]

    assert [pt["date"] for pt in series] == sorted(pt["date"] for pt in series)
    assert len(series) == 3
    assert series[0]["date"] == "2026-11-20"
    assert series[-1]["date"] == today
    assert series[-1]["label"] == "Today"
    assert series[-1]["current_worth"] == 75.0
    assert series[-1]["optimal_graded_worth"] == 110.0
    assert series[-1]["card_count"] == 1

    # Empty history still yields the live Today point
    empty_hist_result = build_inventory_value_analytics(records, history_rows=[])
    assert len(empty_hist_result["value_history_series"]) == 1
    assert empty_hist_result["value_history_series"][0]["date"] == today
    assert empty_hist_result["value_history_series"][0]["label"] == "Today"


def test_grade_value_distribution_all_five_buckets_and_json_serializable():
    records = [
        {
            "SKU": "B-SLAB",
            "Status": "In Stock",
            "Set": "S",
            "Is_Graded": "True",
            "Grading_Company": "BGS",
            "Graded_Grade": "9.5",
            "BGS_9_5_Price": "120.00",
        },
        {"SKU": "B-10", "Status": "In Stock", "Set": "S", "Raw_Price": "50.00", "Est_PSA": "9.5", "EV_PSA": "95.00"},
        {"SKU": "B-9", "Status": "In Stock", "Set": "S", "Raw_Price": "30.00", "Est_PSA": "9.0"},
        {"SKU": "B-8", "Status": "In Stock", "Set": "S", "Raw_Price": "15.00", "Est_PSA": "8.0"},
        {"SKU": "B-MISS", "Status": "In Stock", "Set": "S", "Raw_Price": "10.00"},
        {"SKU": "B-UNVAL", "Status": "In Stock", "Set": "S", "Raw_Price": ""},
    ]

    result = build_inventory_value_analytics(records)
    buckets = {b["bucket"]: b for b in result["grade_value_distribution"]}

    assert list(buckets.keys()) == [
        "Graded Slabs",
        "Raw PSA 10 Est.",
        "Raw PSA 9 Est.",
        "Raw PSA 8 & Under",
        "Unvalued",
    ]
    assert buckets["Graded Slabs"]["count"] == 1
    assert buckets["Graded Slabs"]["current_worth"] == 120.0
    assert buckets["Raw PSA 10 Est."]["count"] == 1
    assert buckets["Raw PSA 10 Est."]["grading_margin_uplift"] == 45.0
    assert buckets["Raw PSA 9 Est."]["count"] == 1
    assert buckets["Raw PSA 9 Est."]["current_worth"] == 30.0
    assert buckets["Raw PSA 8 & Under"]["count"] == 2
    assert buckets["Raw PSA 8 & Under"]["current_worth"] == 25.0
    assert buckets["Unvalued"]["count"] == 1
    assert buckets["Unvalued"]["current_worth"] == 0.0

    # Verify strict JSON serializability (no NaN, inf, or numpy types)
    serialized = json.dumps(result, allow_nan=False)
    decoded = json.loads(serialized)
    assert math.isfinite(decoded["summary"]["current_total_worth"])
