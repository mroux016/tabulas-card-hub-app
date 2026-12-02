from __future__ import annotations

import pytest

from Core.bookkeeping_assets import (
    compute_inventory_asset_statement,
    resolve_current_state_card_value,
)


def _raw(sku, set_name="Set A", raw=None, **kw):
    rec = {"SKU": sku, "Status": "In Stock", "Set": set_name, "Raw_Price": "" if raw is None else str(raw),
           "PSA_10_Price": "100.00", "BGS_9_5_Price": "120.00", "Est_Graded_PSA": "90.00"}
    rec.update(kw)
    return rec


def _psa(sku, grade="10", set_name="Set A", **kw):
    rec = {"SKU": sku, "Status": "In Stock", "Set": set_name, "Is_Graded": "True",
           "Grading_Company": "PSA", "Graded_Grade": grade, "Raw_Price": "5.00",
           "PSA_10_Price": "100.00", "PSA_9_Price": "40.00"}
    rec.update(kw)
    return rec


def test_raw_never_inflated_to_graded():
    r = resolve_current_state_card_value(_raw("1", raw=5))
    assert r["state"] == "raw" and r["valued"] and r["value"] == 5.0
    assert r["grading_company"] == "" and r["grade_label"] == ""


def test_raw_without_price_is_unvalued():
    r = resolve_current_state_card_value(_raw("1"))
    assert r["valued"] is False and r["value"] == 0.0 and r["state"] == "raw"


def test_graded_psa_slab_matched():
    r10 = resolve_current_state_card_value(_psa("1", "10"))
    r9 = resolve_current_state_card_value(_psa("2", "9"))
    assert (r10["value"], r10["state"], r10["grade_label"]) == (100.0, "graded", "PSA 10")
    assert r9["value"] == 40.0 and r9["grading_company"] == "PSA"


def test_graded_bgs_uses_bgs_value_not_raw():
    rec = {"SKU": "3", "Is_Graded": "True", "Grading_Company": "BGS", "Graded_Grade": "9.5",
           "Raw_Price": "5", "PSA_10_Price": "100", "BGS_9_5_Price": "70"}
    r = resolve_current_state_card_value(rec)
    assert r["value"] == 70.0 and r["grade_label"] == "BGS 9.5"


def test_graded_without_graded_value_not_raw_fallback():
    rec = {"SKU": "4", "Is_Graded": "True", "Grading_Company": "BGS", "Graded_Grade": "9", "Raw_Price": "5"}
    r = resolve_current_state_card_value(rec)
    assert r["valued"] is False and r["value"] == 0.0 and r["state"] == "graded"


def test_manual_override_beats_all():
    ov = {"manual_values": {"1": {"amount": 33.5, "source": "Manual Entry", "updated_at": "2026-01-01"}}}
    assert resolve_current_state_card_value(_psa("1"), ov)["value"] == 33.5
    r = resolve_current_state_card_value(_raw("1", raw=5), ov)
    assert r["value"] == 33.5 and r["state"] == "raw" and r["source"] == "Manual Entry"


def test_comp_override_and_recency_tiebreak():
    ov = {
        "manual_values": {"1": {"amount": 10, "updated_at": "2026-01-01"}},
        "custom_comps": {"1": {"effective_value": 25.0, "source": "Comp: X", "updated_at": "2026-02-01"}},
    }
    r = resolve_current_state_card_value(_raw("1", raw=5), ov)
    assert r["value"] == 25.0 and r["source"] == "Comp: X"
    ov["manual_values"]["1"]["updated_at"] = "2026-03-01"
    assert resolve_current_state_card_value(_raw("1", raw=5), ov)["value"] == 10.0


def test_statement_excludes_sold_and_no_double_count():
    inv = [
        _raw("1", raw=10),
        _raw("2", raw=20, Status="Sold"),
        _raw("3", raw=30, Status="Shipped"),
        _raw("4", raw=40, Status="Archived"),
        _raw("5", raw=50, Status="Disposed"),
        _raw("6", raw=60),  # in sold_records -> excluded
        _psa("7", "10"),
    ]
    sold = [{"SKU": "6", "Sale_Price": "70", "Shipping_Collected": "0", "Marketplace_Fees": "9",
             "Shipping_Cost": "1", "Cost_Basis": "20", "Net_Profit": "40"}]
    st = compute_inventory_asset_statement(inv, sold_records=sold)
    assert st["raw_card_count"] == 1 and st["raw_market_value"] == 10.0
    assert st["graded_card_count"] == 1 and st["graded_market_value"] == 100.0
    assert st["total_active_cards"] == 2 and st["total_valued_cards"] == 2
    assert st["total_inventory_market_value"] == 110.0
    assert st["excluded_inactive_count"] == 5
    assert st["balance_sheet_summary"]["realized_revenue"] == 70.0


def test_unvalued_tracking_and_set_breakdown():
    inv = [
        _raw("1", "B Set", raw=10),
        _raw("2", "B Set"),  # unvalued
        _raw("3", "A Set", raw=5),
        _psa("4", "10", "A Set"),
        _psa("5", "9", "A Set", PSA_9_Price=""),  # graded unvalued (no raw fallback)
    ]
    st = compute_inventory_asset_statement(inv)
    assert st["total_active_cards"] == 5 and st["unvalued_card_count"] == 2
    assert st["raw_valued_count"] == 2 and st["graded_valued_count"] == 1
    sb = st["set_breakdown"]
    assert [s["set_name"] for s in sb] == ["A Set", "B Set"]  # sorted by value desc
    a, b = sb
    assert a == {"set_name": "A Set", "raw_count": 1, "raw_value": 5.0, "graded_count": 2,
                 "graded_value": 100.0, "total_count": 3, "total_value": 105.0, "unvalued_count": 1}
    assert b["total_count"] == 2 and b["total_value"] == 10.0 and b["unvalued_count"] == 1
    assert sum(s["total_value"] for s in sb) == st["total_inventory_market_value"]


def test_cost_basis_from_cards_and_unrealized():
    inv = [_raw("1", raw=10, Cost_Basis="4.00"), _raw("2", raw=20, Cost_Basis="6.00")]
    st = compute_inventory_asset_statement(inv)
    assert st["inventory_cost_basis"] == 10.0
    assert st["unrealized_gain_loss"] == 20.0


def test_untracked_cost_basis_is_zero_and_gain_none():
    st = compute_inventory_asset_statement([_raw("1", raw=10)])
    assert st["inventory_cost_basis"] == 0.0 and st["unrealized_gain_loss"] is None


def test_cost_basis_from_cogs_expenses_no_double_count():
    inv = [_raw("1", raw=50)]
    exp = [
        {"Category": "Boxes / Packs / Cases (COGS)", "Cost": "100.00"},
        {"Category": "Shipping Materials (Mailers)", "Cost": "10.00"},
    ]
    sold = [{"SKU": "9", "Sale_Price": "30", "Cost_Basis": "40", "Net_Profit": "-10"}]
    st = compute_inventory_asset_statement(inv, expenses_records=exp, sold_records=sold)
    # 100 COGS spend minus 40 already realized through sold cost basis
    assert st["inventory_cost_basis"] == 60.0
    assert st["unrealized_gain_loss"] == -10.0


def test_balance_sheet_net_position():
    inv = [_raw("1", raw=100)]
    exp = [{"Category": "Other / Miscellaneous", "Cost": "20.00"}]
    sold = [{"SKU": "9", "Sale_Price": "80", "Shipping_Collected": "5", "Marketplace_Fees": "10",
             "Shipping_Cost": "5", "Cost_Basis": "0"}]
    bs = compute_inventory_asset_statement(inv, expenses_records=exp, sold_records=sold)["balance_sheet_summary"]
    assert bs["realized_revenue"] == 85.0
    assert bs["realized_selling_costs"] == 15.0
    assert bs["logged_expenses"] == 20.0
    assert bs["realized_expenses"] == 35.0
    assert bs["realized_net_cash"] == 50.0
    assert bs["total_inventory_market_value"] == 100.0
    assert bs["total_net_business_value"] == 150.0
    assert bs["valuation_basis_label"] == "Market-Value Basis"


def test_empty_inputs():
    st = compute_inventory_asset_statement([])
    assert st["total_active_cards"] == 0 and st["set_breakdown"] == []
    assert st["balance_sheet_summary"]["total_net_business_value"] == 0.0
    st2 = compute_inventory_asset_statement(None, None, None, None)
    assert st2["total_inventory_market_value"] == 0.0
