from __future__ import annotations

# ==============================================================================
# Core/bookkeeping_assets.py - CURRENT-STATE INVENTORY ASSETS & BALANCE SHEET
# ==============================================================================
from collections import defaultdict
import math
from typing import Any, Iterable, Mapping, Optional

from Core.graded_cards import (
    canonicalize_grading_company,
    clean_grade_string,
    format_graded_badge,
    is_card_graded,
)
from Core.valuation_store import load_valuation_overrides  # noqa: F401  (re-exported for callers)

__version__ = "0.25.0-sprint4"

INACTIVE_INVENTORY_STATUSES: frozenset[str] = frozenset(
    {
        "sold",
        "shipped",
        "archived",
        "disposed",
        "deleted",
        "returned",
        "lost",
        "canceled",
        "cancelled",
    }
)

_CARD_COST_FIELDS: tuple[str, ...] = (
    "Cost_Basis",
    "cost_basis",
    "Acquisition_Cost",
    "acquisition_cost",
    "Purchase_Price",
    "purchase_price",
    "Unit_Cost",
    "unit_cost",
)

_COGS_CATEGORY_KEYWORDS: tuple[str, ...] = (
    "box",
    "pack",
    "case",
    "cogs",
    "single",
    "acquisition",
    "inventory",
)


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "<na>", "null"):
        return ""
    return s


def _to_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = _clean_str(val).replace("$", "").replace(",", "")
    if not s:
        return None
    try:
        num = float(s)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, 2)


def _pos_float(val: Any) -> Optional[float]:
    num = _to_float_or_none(val)
    if num is None or num <= 0:
        return None
    return num


def _get_field(record: Any, key: str, default: Any = "") -> Any:
    if record is None:
        return default
    if isinstance(record, Mapping):
        return record.get(key, default)
    return getattr(record, key, default)


def _get_first(record: Mapping[str, Any], keys: tuple[str, ...], default: str = "") -> str:
    for k in keys:
        if k in record:
            val = _clean_str(record.get(k))
            if val:
                return val
    return default


def _normalize_overrides(overrides: Optional[Mapping[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    if not isinstance(overrides, Mapping):
        return {"manual_values": {}, "custom_comps": {}}
    manual_raw = overrides.get("manual_values") if isinstance(overrides.get("manual_values"), Mapping) else {}
    comps_raw = overrides.get("custom_comps") if isinstance(overrides.get("custom_comps"), Mapping) else {}
    return {
        "manual_values": {
            _clean_str(k): dict(v)
            for k, v in manual_raw.items()
            if _clean_str(k) and isinstance(v, Mapping)
        },
        "custom_comps": {
            _clean_str(k): dict(v)
            for k, v in comps_raw.items()
            if _clean_str(k) and isinstance(v, Mapping)
        },
    }


def _records_to_list(records: Optional[Any]) -> list[Mapping[str, Any]]:
    if records is None:
        return []
    if hasattr(records, "to_dict") and callable(records.to_dict):
        try:
            converted = records.to_dict(orient="records")
            if isinstance(converted, list):
                return [r for r in converted if isinstance(r, Mapping)]
        except Exception:
            pass
    if isinstance(records, Iterable) and not isinstance(records, (str, bytes, Mapping)):
        return [r for r in records if isinstance(r, Mapping)]
    return []


def _is_inventory_cogs_category(category: str) -> bool:
    cat_l = _clean_str(category).lower()
    if not cat_l:
        return False
    return any(kw in cat_l for kw in _COGS_CATEGORY_KEYWORDS)


def _extract_card_acquisition_cost(record: Mapping[str, Any]) -> float:
    for col in _CARD_COST_FIELDS:
        if col in record:
            val = _pos_float(record.get(col))
            if val is not None:
                return val
    return 0.0


def resolve_current_state_card_value(
    record: Mapping[str, Any],
    overrides: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Resolves a single card's active current-state valuation:
      1. Manual value override or custom comp override (via `overrides`) takes top priority.
         If both exist for the SKU, the more recently updated override wins.
      2. Otherwise, if `is_card_graded(record)` is True, uses the actual slab-matched value
         (PSA grade-matched value for PSA slabs, BGS value for BGS slabs, falling back to
         active/graded value; never falling back to an unrelated raw value).
      3. Otherwise (Raw card), uses the current Raw market value (never inflating an ungraded
         card to a PSA 10 or other graded value).

    Returns:
        {
            "value": float,
            "state": "raw" | "graded",
            "valued": bool,
            "source": str,
            "grading_company": str,
            "grade_label": str,
        }
    """
    if not isinstance(record, Mapping):
        return {
            "value": 0.0,
            "state": "raw",
            "valued": False,
            "source": "Unvalued",
            "grading_company": "",
            "grade_label": "",
        }

    graded = is_card_graded(record)
    state = "graded" if graded else "raw"
    grading_company = canonicalize_grading_company(_get_field(record, "Grading_Company", "")) if graded else ""
    grade_str = clean_grade_string(_get_field(record, "Graded_Grade", ""), company=grading_company) if graded else ""
    grade_label = format_graded_badge(record) if graded else ""

    sku = _get_first(record, ("SKU", "sku"))
    overrides_norm = _normalize_overrides(overrides)
    manual_override = overrides_norm["manual_values"].get(sku) if sku else None
    custom_comp = overrides_norm["custom_comps"].get(sku) if sku else None

    use_comp = False
    use_manual = False
    if custom_comp and manual_override:
        if _clean_str(custom_comp.get("updated_at")) >= _clean_str(manual_override.get("updated_at")):
            use_comp = True
        else:
            use_manual = True
    elif custom_comp:
        use_comp = True
    elif manual_override:
        use_manual = True

    if use_comp and custom_comp:
        eff_val = _pos_float(custom_comp.get("effective_value"))
        if eff_val is None:
            comp_v = _to_float_or_none(custom_comp.get("comp_value"))
            mult_v = _to_float_or_none(custom_comp.get("multiplier"))
            if comp_v is not None and comp_v > 0:
                eff_val = _pos_float(round(comp_v * (mult_v if mult_v is not None else 1.0), 2))
        if eff_val is not None:
            return {
                "value": eff_val,
                "state": state,
                "valued": True,
                "source": _clean_str(custom_comp.get("source")) or "Comp: Custom Comp",
                "grading_company": grading_company,
                "grade_label": grade_label,
            }

    if use_manual and manual_override:
        manual_amt = _pos_float(manual_override.get("amount"))
        if manual_amt is not None:
            return {
                "value": manual_amt,
                "state": state,
                "valued": True,
                "source": _clean_str(manual_override.get("source")) or "Manual Entry",
                "grading_company": grading_company,
                "grade_label": grade_label,
            }

    if graded:
        psa_10 = _pos_float(record.get("PSA_10_Price"))
        psa_9 = _pos_float(record.get("PSA_9_Price"))
        est_psa = _pos_float(record.get("Est_Graded_PSA") or record.get("psa_value"))
        bgs_9_5 = _pos_float(record.get("BGS_9_5_Price"))
        est_bgs = _pos_float(record.get("Est_Graded_BGS") or record.get("bgs_value"))
        active_graded = _pos_float(
            record.get("Graded_Value")
            or record.get("Slab_Value")
            or record.get("active_value")
            or record.get("Estimated_Value")
        )

        comp_up = grading_company.upper()
        chosen_val: Optional[float] = None
        chosen_src = "Unvalued"

        if comp_up == "PSA":
            if grade_str == "10" and psa_10 is not None:
                chosen_val, chosen_src = psa_10, "PSA 10 Market"
            elif grade_str == "9" and psa_9 is not None:
                chosen_val, chosen_src = psa_9, "PSA 9 Market"
            elif est_psa is not None:
                chosen_val, chosen_src = est_psa, "PSA Graded Market"
            elif active_graded is not None:
                chosen_val, chosen_src = active_graded, "Graded Active Value"
            elif not grade_str and psa_10 is not None:
                chosen_val, chosen_src = psa_10, "PSA 10 Market"
            elif not grade_str and psa_9 is not None:
                chosen_val, chosen_src = psa_9, "PSA 9 Market"
        elif comp_up == "BGS":
            if grade_str in ("9.5", "10") and bgs_9_5 is not None:
                chosen_val, chosen_src = bgs_9_5, "BGS 9.5 Market"
            elif est_bgs is not None:
                chosen_val, chosen_src = est_bgs, "BGS Graded Market"
            elif active_graded is not None:
                chosen_val, chosen_src = active_graded, "Graded Active Value"
            elif not grade_str and bgs_9_5 is not None:
                chosen_val, chosen_src = bgs_9_5, "BGS 9.5 Market"
        else:
            if active_graded is not None:
                chosen_val, chosen_src = active_graded, "Graded Active Value"
            elif est_psa is not None:
                chosen_val, chosen_src = est_psa, "Graded Market"
            elif est_bgs is not None:
                chosen_val, chosen_src = est_bgs, "Graded Market"
            elif psa_10 is not None:
                chosen_val, chosen_src = psa_10, "Graded Market"
            elif bgs_9_5 is not None:
                chosen_val, chosen_src = bgs_9_5, "Graded Market"
            elif psa_9 is not None:
                chosen_val, chosen_src = psa_9, "Graded Market"

        if chosen_val is not None:
            return {
                "value": chosen_val,
                "state": "graded",
                "valued": True,
                "source": chosen_src,
                "grading_company": grading_company,
                "grade_label": grade_label,
            }
        return {
            "value": 0.0,
            "state": "graded",
            "valued": False,
            "source": "Unvalued",
            "grading_company": grading_company,
            "grade_label": grade_label,
        }

    # Raw card: strictly current Raw market value (never graded prices)
    raw_val = _pos_float(record.get("Raw_Price"))
    if raw_val is None:
        raw_val = _pos_float(record.get("raw_value"))

    if raw_val is not None:
        raw_source = _get_first(record, ("Valuation_Source", "value_source")) or "Raw Market"
        return {
            "value": raw_val,
            "state": "raw",
            "valued": True,
            "source": raw_source,
            "grading_company": "",
            "grade_label": "",
        }

    return {
        "value": 0.0,
        "state": "raw",
        "valued": False,
        "source": "Unvalued",
        "grading_company": "",
        "grade_label": "",
    }


def compute_inventory_asset_statement(
    inventory_records: Any,
    overrides: Optional[Mapping[str, Any]] = None,
    expenses_records: Optional[Any] = None,
    sold_records: Optional[Any] = None,
) -> dict[str, Any]:
    """
    Computes the Current-State Inventory Assets statement and integrated Balance Sheet summary.

    - Strictly filters to on-hand / active inventory (excluding Sold / Shipped / Archived /
      Disposed statuses and cross-checking `sold_records` SKUs to prevent double-counting).
    - Separates Raw vs. Graded counts and market values using current-state valuation only.
    - Tracks unvalued cards explicitly and builds a sorted per-set asset breakdown.
    - Integrates realized revenue, expenses, and net cash with on-hand inventory assets to
      produce a clear Balance Sheet summary (Market-Value Basis vs. Cost Basis).
    """
    inv_list = _records_to_list(inventory_records)
    exp_list = _records_to_list(expenses_records)
    sold_list = _records_to_list(sold_records)

    # `overrides=None` means "no overrides" (callers load them explicitly, keeping this pure).
    overrides_norm = _normalize_overrides(overrides)

    sold_skus: set[str] = set()
    for s_rec in sold_list:
        sku_s = _get_first(s_rec, ("SKU", "sku")).upper()
        if sku_s:
            sold_skus.add(sku_s)

    raw_card_count = 0
    raw_valued_count = 0
    raw_market_value = 0.0

    graded_card_count = 0
    graded_valued_count = 0
    graded_market_value = 0.0

    excluded_inactive_count = 0
    card_level_cost_basis = 0.0

    set_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "set_name": "",
            "raw_count": 0,
            "raw_value": 0.0,
            "graded_count": 0,
            "graded_value": 0.0,
            "total_count": 0,
            "total_value": 0.0,
            "unvalued_count": 0,
        }
    )

    for rec in inv_list:
        status_norm = _get_first(rec, ("Status", "status")).lower()
        sku_up = _get_first(rec, ("SKU", "sku")).upper()

        if status_norm in INACTIVE_INVENTORY_STATUSES or (sku_up and sku_up in sold_skus):
            excluded_inactive_count += 1
            continue

        resolved = resolve_current_state_card_value(rec, overrides=overrides_norm)
        val = float(resolved["value"])
        is_valued = bool(resolved["valued"])
        is_graded_state = resolved["state"] == "graded"

        set_name = _get_first(rec, ("Set", "set_name", "set")) or "Unknown Set"
        bucket = set_buckets[set_name]
        bucket["set_name"] = set_name
        bucket["total_count"] += 1

        if is_graded_state:
            graded_card_count += 1
            bucket["graded_count"] += 1
            if is_valued:
                graded_valued_count += 1
                graded_market_value += val
                bucket["graded_value"] += val
                bucket["total_value"] += val
            else:
                bucket["unvalued_count"] += 1
        else:
            raw_card_count += 1
            bucket["raw_count"] += 1
            if is_valued:
                raw_valued_count += 1
                raw_market_value += val
                bucket["raw_value"] += val
                bucket["total_value"] += val
            else:
                bucket["unvalued_count"] += 1

        card_level_cost_basis += _extract_card_acquisition_cost(rec)

    raw_market_value = round(raw_market_value, 2)
    graded_market_value = round(graded_market_value, 2)
    total_active_cards = raw_card_count + graded_card_count
    total_valued_cards = raw_valued_count + graded_valued_count
    unvalued_card_count = total_active_cards - total_valued_cards
    total_inventory_market_value = round(raw_market_value + graded_market_value, 2)

    # Realized sales & expenses accounting
    realized_gross_sales = 0.0
    realized_shipping_collected = 0.0
    realized_marketplace_fees = 0.0
    realized_shipping_cost = 0.0
    realized_sold_cost_basis = 0.0
    realized_net_profit_on_sales = 0.0

    for s_rec in sold_list:
        sale_price = _to_float_or_none(s_rec.get("Sale_Price") if "Sale_Price" in s_rec else s_rec.get("sale_price")) or 0.0
        ship_col = _to_float_or_none(s_rec.get("Shipping_Collected") if "Shipping_Collected" in s_rec else s_rec.get("shipping_collected")) or 0.0
        mkt_fees = _to_float_or_none(s_rec.get("Marketplace_Fees") if "Marketplace_Fees" in s_rec else s_rec.get("marketplace_fees")) or 0.0
        ship_cost = _to_float_or_none(s_rec.get("Shipping_Cost") if "Shipping_Cost" in s_rec else s_rec.get("shipping_cost")) or 0.0
        sold_cb = _to_float_or_none(s_rec.get("Cost_Basis") if "Cost_Basis" in s_rec else s_rec.get("cost_basis")) or 0.0
        explicit_net = _to_float_or_none(s_rec.get("Net_Profit") if "Net_Profit" in s_rec else s_rec.get("net_profit"))

        realized_gross_sales += sale_price
        realized_shipping_collected += ship_col
        realized_marketplace_fees += mkt_fees
        realized_shipping_cost += ship_cost
        realized_sold_cost_basis += max(0.0, sold_cb)

        if explicit_net is not None:
            realized_net_profit_on_sales += explicit_net
        else:
            realized_net_profit_on_sales += (sale_price + ship_col - mkt_fees - ship_cost - max(0.0, sold_cb))

    realized_gross_sales = round(realized_gross_sales, 2)
    realized_shipping_collected = round(realized_shipping_collected, 2)
    realized_revenue = round(realized_gross_sales + realized_shipping_collected, 2)
    realized_marketplace_fees = round(realized_marketplace_fees, 2)
    realized_shipping_cost = round(realized_shipping_cost, 2)
    realized_selling_costs = round(realized_marketplace_fees + realized_shipping_cost, 2)
    realized_sold_cost_basis = round(realized_sold_cost_basis, 2)
    realized_net_profit_on_sales = round(realized_net_profit_on_sales, 2)

    total_logged_expenses = 0.0
    total_cogs_expenses = 0.0
    for e_rec in exp_list:
        amt = _to_float_or_none(
            e_rec.get("Cost") if "Cost" in e_rec else e_rec.get("Amount_USD")
        )
        if amt is None or amt <= 0:
            continue
        total_logged_expenses += amt
        cat = _get_first(e_rec, ("Category", "category"))
        if _is_inventory_cogs_category(cat):
            total_cogs_expenses += amt

    total_logged_expenses = round(total_logged_expenses, 2)
    total_cogs_expenses = round(total_cogs_expenses, 2)
    total_operating_expenses = round(max(0.0, total_logged_expenses - total_cogs_expenses), 2)

    # Inventory cost basis (avoid double-counting card-level basis vs COGS expenses)
    card_level_cost_basis = round(card_level_cost_basis, 2)
    remaining_expense_cogs = round(max(0.0, total_cogs_expenses - realized_sold_cost_basis), 2)

    if card_level_cost_basis > 0:
        inventory_cost_basis = card_level_cost_basis
        cost_basis_source = "card_fields"
    elif remaining_expense_cogs > 0:
        inventory_cost_basis = remaining_expense_cogs
        cost_basis_source = "expense_cogs"
    else:
        inventory_cost_basis = 0.0
        cost_basis_source = "untracked"

    unrealized_gain_loss: Optional[float] = (
        round(total_inventory_market_value - inventory_cost_basis, 2)
        if inventory_cost_basis > 0
        else None
    )

    set_breakdown: list[dict[str, Any]] = []
    for bucket in set_buckets.values():
        set_breakdown.append(
            {
                "set_name": bucket["set_name"],
                "raw_count": bucket["raw_count"],
                "raw_value": round(bucket["raw_value"], 2),
                "graded_count": bucket["graded_count"],
                "graded_value": round(bucket["graded_value"], 2),
                "total_count": bucket["total_count"],
                "total_value": round(bucket["total_value"], 2),
                "unvalued_count": bucket["unvalued_count"],
            }
        )
    set_breakdown.sort(
        key=lambda item: (-item["total_value"], -item["total_count"], item["set_name"])
    )

    realized_expenses = round(total_logged_expenses + realized_selling_costs, 2)
    realized_net_cash = round(realized_revenue - realized_expenses, 2)
    total_net_business_value = round(realized_net_cash + total_inventory_market_value, 2)
    total_net_business_value_cost_basis = round(realized_net_cash + inventory_cost_basis, 2)

    balance_sheet_summary = {
        "sold_card_count": len(sold_list),
        "realized_gross_sales": realized_gross_sales,
        "realized_shipping_collected": realized_shipping_collected,
        "realized_revenue": realized_revenue,
        "realized_selling_costs": realized_selling_costs,
        "logged_expenses": total_logged_expenses,
        "logged_cogs_expenses": total_cogs_expenses,
        "logged_operating_expenses": total_operating_expenses,
        "realized_expenses": realized_expenses,
        "realized_net_cash": realized_net_cash,
        "realized_net_profit_on_sales": realized_net_profit_on_sales,
        "total_inventory_market_value": total_inventory_market_value,
        "inventory_cost_basis": inventory_cost_basis,
        "cost_basis_source": cost_basis_source,
        "unrealized_gain_loss": unrealized_gain_loss,
        "total_net_business_value": total_net_business_value,
        "total_net_business_value_market_basis": total_net_business_value,
        "total_net_business_value_cost_basis": total_net_business_value_cost_basis,
        "valuation_basis_label": "Market-Value Basis",
    }

    return {
        "raw_card_count": raw_card_count,
        "raw_valued_count": raw_valued_count,
        "raw_market_value": raw_market_value,
        "graded_card_count": graded_card_count,
        "graded_valued_count": graded_valued_count,
        "graded_market_value": graded_market_value,
        "total_active_cards": total_active_cards,
        "total_valued_cards": total_valued_cards,
        "unvalued_card_count": unvalued_card_count,
        "excluded_inactive_count": excluded_inactive_count,
        "total_inventory_market_value": total_inventory_market_value,
        "inventory_cost_basis": inventory_cost_basis,
        "cost_basis_source": cost_basis_source,
        "unrealized_gain_loss": unrealized_gain_loss,
        "set_breakdown": set_breakdown,
        "balance_sheet_summary": balance_sheet_summary,
    }
