from __future__ import annotations

# ==============================================================================
# Core/inventory_analytics.py - INVENTORY VALUE & GRADING UPLIFT ANALYTICS
# ==============================================================================
from collections import defaultdict
from datetime import datetime
import math
import re
from typing import Any, Mapping, Optional

from Core.bookkeeping_assets import (
    INACTIVE_INVENTORY_STATUSES,
    _clean_str,
    _get_first,
    _normalize_overrides,
    _pos_float,
    _records_to_list,
    _to_float_or_none,
    resolve_current_state_card_value,
)

__version__ = "0.25.0-sprint5"

_GRADE_BUCKET_ORDER: tuple[str, ...] = (
    "Graded Slabs",
    "Raw PSA 10 Est.",
    "Raw PSA 9 Est.",
    "Raw PSA 8 & Under",
    "Unvalued",
)

_EST_GRADE_FIELDS: tuple[str, ...] = (
    "Est_PSA",
    "Est_Grade",
    "Est_BGS",
    "Estimated_Grade",
    "Pre_Grade",
)


def _safe_round(value: float, digits: int = 2) -> float:
    """Rounds a finite float to native Python float, returning 0.0 for non-finite values."""
    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return 0.0
    return round(float(value), digits)


def _safe_nonneg_int(value: Any) -> int:
    """Parses a non-negative integer safely for JSON serialization."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    num = _to_float_or_none(value)
    if num is None or not math.isfinite(num):
        return 0
    return max(0, int(round(num)))


def _parse_estimated_grade(record: Mapping[str, Any]) -> Optional[float]:
    """Extracts a numeric estimated grade (1.0-10.0) from a raw card record, if present."""
    for field in _EST_GRADE_FIELDS:
        raw_val = _clean_str(record.get(field))
        if not raw_val:
            continue
        direct = _to_float_or_none(raw_val)
        if direct is not None and 0.0 < direct <= 10.0:
            return float(direct)
        match = re.search(r"(\d+(?:\.\d+)?)", raw_val)
        if match:
            try:
                parsed = float(match.group(1))
            except ValueError:
                continue
            if 0.0 < parsed <= 10.0:
                return parsed
    return None


def _compute_raw_grading_uplift(
    record: Mapping[str, Any],
    current_val: float,
    grading_fee_default: float,
) -> tuple[float, float]:
    """
    Computes `(card_optimal_graded_worth, net_grading_uplift)` for an active raw card.

    Semantics verified against `Core/market_engine.py`:
    - `EV_PSA` and `EV_BGS` are ALREADY net of the grading tier fee
      (`net_ev = gross_ev - tier["price"]`).
    - `Est_Graded_PSA` and `Est_Graded_BGS` are GROSS expected graded values
      before grading fees, so `grading_fee_default` is subtracted when falling
      back to `Est_Graded_*`.
    - Negative-EV raw cards contribute `0.0` uplift and retain `current_val` as
      their optimal worth so they never drag down portfolio totals.
    """
    fee = max(0.0, float(grading_fee_default))

    ev_psa = _to_float_or_none(record.get("EV_PSA"))
    ev_bgs = _to_float_or_none(record.get("EV_BGS"))
    positive_net_evs = [v for v in (ev_psa, ev_bgs) if v is not None and v > 0.0]

    best_net_ev: Optional[float] = None
    if positive_net_evs:
        best_net_ev = max(positive_net_evs)
    else:
        # If EV_PSA/EV_BGS are explicitly negative, keep net EV below current_val (uplift 0.0).
        explicit_neg_evs = [v for v in (ev_psa, ev_bgs) if v is not None and v < 0.0]
        if explicit_neg_evs:
            best_net_ev = max(explicit_neg_evs)
        else:
            est_psa = _pos_float(record.get("Est_Graded_PSA") or record.get("psa_value"))
            est_bgs = _pos_float(record.get("Est_Graded_BGS") or record.get("bgs_value"))
            gross_candidates = [v for v in (est_psa, est_bgs) if v is not None]
            if gross_candidates:
                best_net_ev = max(gross_candidates) - fee

    if best_net_ev is None:
        return _safe_round(current_val, 2), 0.0

    uplift = max(0.0, best_net_ev - current_val)
    optimal_worth = current_val + uplift
    return _safe_round(optimal_worth, 2), _safe_round(uplift, 2)


def _classify_grade_bucket(is_graded: bool, is_valued: bool, record: Mapping[str, Any]) -> str:
    """Assigns an active card to one of the 5 ordered grade distribution buckets."""
    if not is_valued:
        return "Unvalued"
    if is_graded:
        return "Graded Slabs"
    est_grade = _parse_estimated_grade(record)
    if est_grade is None:
        return "Raw PSA 8 & Under"
    if est_grade >= 9.5:
        return "Raw PSA 10 Est."
    if est_grade >= 8.5:
        return "Raw PSA 9 Est."
    return "Raw PSA 8 & Under"


def _normalize_history_series(
    history_rows: Optional[Any],
    live_snapshot: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Normalizes `Collection_Value_History.csv`-style rows into a chronological list
    and appends/updates today's live snapshot point.
    """
    by_date: dict[str, dict[str, Any]] = {}
    for row in _records_to_list(history_rows):
        date_str = _get_first(row, ("Date", "date"))
        if not date_str:
            continue
        current_worth = _to_float_or_none(
            row.get("Total_Raw_Value") if "Total_Raw_Value" in row else row.get("current_worth")
        )
        selling_worth = _to_float_or_none(
            row.get("Total_Rec_Sale_Value")
            if "Total_Rec_Sale_Value" in row
            else row.get("selling_price_worth")
        )
        optimal_worth = _to_float_or_none(
            row.get("Total_Optimal_EV")
            if "Total_Optimal_EV" in row
            else row.get("optimal_graded_worth")
        )
        card_count = _safe_nonneg_int(
            row.get("Total_Cards") if "Total_Cards" in row else row.get("card_count")
        )

        cw = _safe_round(current_worth if current_worth is not None else 0.0, 2)
        sw = _safe_round(selling_worth if selling_worth is not None else cw, 2)
        ow = _safe_round(optimal_worth if optimal_worth is not None else cw, 2)

        by_date[date_str] = {
            "date": date_str,
            "current_worth": cw,
            "selling_price_worth": sw,
            "optimal_graded_worth": ow,
            "card_count": int(card_count),
        }

    today_date = str(live_snapshot["date"])
    by_date[today_date] = dict(live_snapshot)

    return [by_date[d] for d in sorted(by_date.keys())]


def build_inventory_value_analytics(
    inventory_records: Optional[Any],
    overrides: Optional[Mapping[str, Any]] = None,
    history_rows: Optional[Any] = None,
    grading_fee_default: float = 25.0,
) -> dict[str, Any]:
    """
    Computes active-inventory portfolio valuation, per-set breakdown, chronological
    value history series, and 5-bucket grade value distribution.

    Inactive rows (`Status` in `INACTIVE_INVENTORY_STATUSES`) are excluded so sold,
    shipped, archived, or disposed cards never inflate active portfolio worth.
    """
    fee_default = _safe_round(max(0.0, float(grading_fee_default)), 2)
    overrides_norm = _normalize_overrides(overrides)
    records = _records_to_list(inventory_records)

    total_active_cards = 0
    excluded_inactive_count = 0
    valued_cards = 0
    unvalued_cards = 0
    raw_card_count = 0
    graded_card_count = 0

    current_raw_worth = 0.0
    current_graded_worth = 0.0
    explicit_selling_price_total = 0.0
    cards_with_selling_price = 0
    selling_price_portfolio_worth = 0.0
    optimal_graded_worth = 0.0
    grading_uplift_candidates_count = 0
    grading_margin_uplift_usd = 0.0

    set_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "card_count": 0,
            "raw_count": 0,
            "graded_count": 0,
            "valued_count": 0,
            "current_worth": 0.0,
            "selling_price_worth": 0.0,
            "optimal_graded_worth": 0.0,
            "grading_margin_uplift": 0.0,
            "uplift_candidates": 0,
        }
    )

    grade_buckets: dict[str, dict[str, Any]] = {
        name: {
            "bucket": name,
            "count": 0,
            "current_worth": 0.0,
            "optimal_graded_worth": 0.0,
            "grading_margin_uplift": 0.0,
        }
        for name in _GRADE_BUCKET_ORDER
    }

    for rec in records:
        status_norm = _clean_str(rec.get("Status")).lower()
        if status_norm in INACTIVE_INVENTORY_STATUSES:
            excluded_inactive_count += 1
            continue

        total_active_cards += 1
        resolved = resolve_current_state_card_value(rec, overrides=overrides_norm)
        val = _safe_round(float(resolved.get("value") or 0.0), 2)
        is_valued = bool(resolved.get("valued")) and val > 0.0
        is_graded = str(resolved.get("state") or "raw") == "graded"

        if is_valued:
            valued_cards += 1
        else:
            unvalued_cards += 1

        if is_graded:
            graded_card_count += 1
            current_graded_worth += val
            card_optimal = val
            card_uplift = 0.0
        else:
            raw_card_count += 1
            current_raw_worth += val
            card_optimal, card_uplift = _compute_raw_grading_uplift(
                rec, current_val=val, grading_fee_default=fee_default
            )
            if card_uplift > 0.0:
                grading_uplift_candidates_count += 1
                grading_margin_uplift_usd += card_uplift

        optimal_graded_worth += card_optimal

        rec_sale_price = _pos_float(rec.get("Rec_Sale_Price"))
        if rec_sale_price is not None:
            explicit_selling_price_total += rec_sale_price
            cards_with_selling_price += 1
            card_selling_worth = rec_sale_price
        else:
            card_selling_worth = val
        selling_price_portfolio_worth += card_selling_worth

        set_name = _get_first(rec, ("Set", "set", "Set_Name")) or "Unknown Set"
        sb = set_buckets[set_name]
        sb["card_count"] += 1
        if is_graded:
            sb["graded_count"] += 1
        else:
            sb["raw_count"] += 1
        if is_valued:
            sb["valued_count"] += 1
        sb["current_worth"] += val
        sb["selling_price_worth"] += card_selling_worth
        sb["optimal_graded_worth"] += card_optimal
        sb["grading_margin_uplift"] += card_uplift
        if not is_graded and card_uplift > 0.0:
            sb["uplift_candidates"] += 1

        bucket_name = _classify_grade_bucket(is_graded=is_graded, is_valued=is_valued, record=rec)
        gb = grade_buckets[bucket_name]
        gb["count"] += 1
        gb["current_worth"] += val
        gb["optimal_graded_worth"] += card_optimal
        gb["grading_margin_uplift"] += card_uplift

    current_raw_worth_r = _safe_round(current_raw_worth, 2)
    current_graded_worth_r = _safe_round(current_graded_worth, 2)
    current_total_worth_r = _safe_round(current_raw_worth_r + current_graded_worth_r, 2)
    explicit_selling_r = _safe_round(explicit_selling_price_total, 2)
    selling_portfolio_r = _safe_round(selling_price_portfolio_worth, 2)
    selling_delta_r = _safe_round(selling_portfolio_r - current_total_worth_r, 2)
    optimal_graded_r = _safe_round(optimal_graded_worth, 2)
    uplift_usd_r = _safe_round(grading_margin_uplift_usd, 2)
    uplift_pct_r = (
        _safe_round((uplift_usd_r / current_total_worth_r) * 100.0, 1)
        if current_total_worth_r > 0.0
        else 0.0
    )

    summary = {
        "total_active_cards": int(total_active_cards),
        "excluded_inactive_count": int(excluded_inactive_count),
        "valued_cards": int(valued_cards),
        "unvalued_cards": int(unvalued_cards),
        "raw_card_count": int(raw_card_count),
        "graded_card_count": int(graded_card_count),
        "current_raw_worth": current_raw_worth_r,
        "current_graded_worth": current_graded_worth_r,
        "current_total_worth": current_total_worth_r,
        "explicit_selling_price_total": explicit_selling_r,
        "cards_with_selling_price": int(cards_with_selling_price),
        "selling_price_portfolio_worth": selling_portfolio_r,
        "selling_price_worth": selling_portfolio_r,
        "selling_vs_current_delta": selling_delta_r,
        "optimal_graded_worth": optimal_graded_r,
        "grading_uplift_candidates_count": int(grading_uplift_candidates_count),
        "grading_margin_uplift_usd": uplift_usd_r,
        "grading_margin_uplift_pct": uplift_pct_r,
        "grading_fee_default": fee_default,
    }

    set_valuation_breakdown = [
        {
            "set_name": set_name,
            "card_count": int(data["card_count"]),
            "raw_count": int(data["raw_count"]),
            "graded_count": int(data["graded_count"]),
            "valued_count": int(data["valued_count"]),
            "current_worth": _safe_round(data["current_worth"], 2),
            "selling_price_worth": _safe_round(data["selling_price_worth"], 2),
            "optimal_graded_worth": _safe_round(data["optimal_graded_worth"], 2),
            "grading_margin_uplift": _safe_round(data["grading_margin_uplift"], 2),
            "uplift_candidates": int(data["uplift_candidates"]),
        }
        for set_name, data in set_buckets.items()
    ]
    set_valuation_breakdown.sort(
        key=lambda row: (-row["current_worth"], -row["card_count"], row["set_name"])
    )

    today_iso = datetime.now().strftime("%Y-%m-%d")
    live_snapshot = {
        "date": today_iso,
        "label": "Today",
        "current_worth": current_total_worth_r,
        "selling_price_worth": selling_portfolio_r,
        "optimal_graded_worth": optimal_graded_r,
        "card_count": int(total_active_cards),
    }
    value_history_series = _normalize_history_series(history_rows, live_snapshot)

    grade_value_distribution = [
        {
            "bucket": bucket_name,
            "count": int(grade_buckets[bucket_name]["count"]),
            "current_worth": _safe_round(grade_buckets[bucket_name]["current_worth"], 2),
            "optimal_graded_worth": _safe_round(
                grade_buckets[bucket_name]["optimal_graded_worth"], 2
            ),
            "grading_margin_uplift": _safe_round(
                grade_buckets[bucket_name]["grading_margin_uplift"], 2
            ),
        }
        for bucket_name in _GRADE_BUCKET_ORDER
    ]

    return {
        "summary": summary,
        "set_valuation_breakdown": set_valuation_breakdown,
        "value_history_series": value_history_series,
        "grade_value_distribution": grade_value_distribution,
    }
