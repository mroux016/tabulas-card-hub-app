from __future__ import annotations

# ==============================================================================
# Core/pricing_policy.py - STOREFRONT DUAL PRICING, SHIPPING, BUNDLES & GRADING EV
# ==============================================================================
import copy
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import Core.config as _cfg
from Core.graded_cards import canonicalize_grading_company, is_card_graded

__version__ = "0.29.0-beta.1"

ACTION_GRADE = "💎 Grade"
ACTION_SELL_RAW = "💵 Sell Raw"
ACTION_BUNDLE_BASE = "📦 Bundle Base"
ACTION_POP_TRAP = "⚠️ Pop Trap"

SHIPPING_TIER_PWE = "PWE (USPS First Class)"
SHIPPING_TIER_GROUND = "USPS Ground Advantage"

DEFAULT_PRICING_POLICY: dict[str, Any] = {
    "version": "0.29.0-beta.1",
    "market_percentile": 55.0,
    "list_percentile": 80.0,
    "negotiation_markup_pct": 0.18,
    "negotiation_min_bump_usd": 0.50,
    "intrinsic_floors": {
        "base_common": 0.20,
        "rc_star_insert": 0.50,
        "parallel": 0.75,
        "serial_numbered": 1.50,
    },
    "marketplace_floors": {
        "collx": 0.99,
        "ebay": 1.25,
        "default": 0.99,
    },
    "cache_ttl": {
        "hot_days": 3,
        "active_days": 7,
        "stable_days": 30,
        "active_value_threshold": 5.00,
        "current_release_year": 2026,
    },
    "shipping": {
        "pwe_max_value": 50.00,
        "pwe_max_weight_oz": 3.0,
        "pwe_min_rate": 0.78,
        "pwe_max_rate": 3.83,
        "pwe_rates_oz": {
            "1": 0.78,
            "2": 1.03,
            "3": 1.28,
        },
        "pwe_non_machinable_surcharge": 0.46,
        "pwe_multi_toploader_surcharge": 1.25,
        "ground_advantage_min_rate": 5.90,
        "ground_advantage_max_rate": 12.00,
    },
    "bundles_and_fees": {
        "min_order_total": 2.00,
        "min_cards_under_dollar": 2,
        "bundle_tiers": [
            {"min_cards": 3, "discount_pct": 10.0},
            {"min_cards": 5, "discount_pct": 15.0},
            {"min_cards": 10, "discount_pct": 25.0},
        ],
        "collx_fee_pct": 0.10,
        "ebay_fee_pct": 0.1325,
        "fixed_order_fee": 0.30,
        "supplies_cogs": {
            "penny_sleeve": 0.02,
            "toploader": 0.12,
            "pwe_envelope_and_label": 0.12,
            "bubble_mailer_and_label": 0.45,
        },
    },
    "grading": {
        "psa_fee": 24.99,
        "bgs_fee": 34.95,
        "sgc_fee": 15.00,
        "selling_fee_pct": 0.0,
        "min_grade_roi_pct": 25.0,
        "min_grade_net_gain": 12.00,
        "pop_trap_max_gem_rate": 0.25,
        "pop_trap_high_psa10_pop": 500,
        "bundle_base_max_market_value": 0.75,
    },
    "active_market": {
        "policy_version": "active_blend_v1",
        "ebay_category_ids": "212",
        "cache_ttl_hours": 48,
        "daily_budget": 5000,
        "trim_bottom_pct": 0.10,
        "trim_top_pct": 0.15,
        "overpriced_p25_multiplier": 1.15,
        "sub10_undercut_usd": 0.05,
        "scarcity_single_comp_multiplier": 1.18,
    },
}

_PARALLEL_HINT_RE = re.compile(
    r"\b(?:refractor|prizm|prism|foil|holo|diamante|pink|gold|golden\s+mirror|blue|green|orange|"
    r"purple|red|black|aqua|teal|wave|mojo|shimmer|speckle|x-fractor|sepia|negative|camo|ice|"
    r"cracked\s+ice|atomic|superfractor|printing\s+plate|canvas|wood|metal|acetate|clear|"
    r"true\s+photo|mini\s+variation|a&g\s+back|black\s+border|gold\s+border|chrome|auto|autograph|"
    r"relic|patch|memorabilia|rip\s+card|double\s+rip|ssp|short\s+print)\b",
    re.IGNORECASE,
)
_RC_STAR_HINT_RE = re.compile(
    r"\b(?:rc|rookie|1st\s+bowman|bowman\s+1st|prospect|hof|all-star|mvp|insert)\b",
    re.IGNORECASE,
)
_THICK_RELIC_RE = re.compile(
    r"\b(?:relic|patch|memorabilia|mem|jersey|bat\s+relic|swatch|booklet|framed|rip\s+card|double\s+rip)\b",
    re.IGNORECASE,
)
_SERIAL_SLASH_RE = re.compile(r"(?:^|\s|/)(\d+)\s*/\s*(\d+)(?:\b|$)|(?:^|\s)/(\d{1,5})(?:\b|$)")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "<na>") else s


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    s = _clean_str(val).replace("$", "").replace(",", "").replace("%", "")
    if not s:
        return default
    try:
        num = float(s)
        if math.isnan(num) or math.isinf(num):
            return default
        return num
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    s = _clean_str(val).replace(",", "")
    if not s:
        return default
    try:
        num = float(s)
        if math.isnan(num) or math.isinf(num):
            return default
        return int(num)
    except (TypeError, ValueError):
        return default


def _get_card_field(card: Optional[Mapping[str, Any]], *keys: str, default: str = "") -> str:
    if not isinstance(card, Mapping):
        return default
    for k in keys:
        if k in card:
            v = _clean_str(card.get(k))
            if v:
                return v
    return default


def _default_policy_path() -> Path:
    live_base = _cfg.get_live_base_dir()
    test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    if test_vault_env and not _cfg._is_temp_override_path(live_base):
        return Path(test_vault_env) / "pricing_policy.json"
    return _cfg.resolve_sandbox_write_path(live_base / "Data" / "Settings" / "pricing_policy.json")


def _deep_merge_dict(base: dict[str, Any], updates: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in updates.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _apply_flat_policy_aliases(policy: dict[str, Any], updates: Mapping[str, Any]) -> None:
    """Supports flat UI/API convenience keys alongside structured nested sections."""
    flat_map = {
        "base_common_floor": ("intrinsic_floors", "base_common"),
        "rc_star_insert_floor": ("intrinsic_floors", "rc_star_insert"),
        "parallel_floor": ("intrinsic_floors", "parallel"),
        "serial_numbered_floor": ("intrinsic_floors", "serial_numbered"),
        "collx_floor": ("marketplace_floors", "collx"),
        "ebay_floor": ("marketplace_floors", "ebay"),
        "hot_days": ("cache_ttl", "hot_days"),
        "active_days": ("cache_ttl", "active_days"),
        "stable_days": ("cache_ttl", "stable_days"),
        "pwe_max_value": ("shipping", "pwe_max_value"),
        "pwe_max_weight_oz": ("shipping", "pwe_max_weight_oz"),
        "min_order_total": ("bundles_and_fees", "min_order_total"),
        "min_cards_under_dollar": ("bundles_and_fees", "min_cards_under_dollar"),
        "psa_fee": ("grading", "psa_fee"),
        "bgs_fee": ("grading", "bgs_fee"),
        "sgc_fee": ("grading", "sgc_fee"),
    }
    for flat_key, (sec, sub_key) in flat_map.items():
        if flat_key in updates and not isinstance(updates[flat_key], Mapping):
            policy.setdefault(sec, {})[sub_key] = updates[flat_key]


def load_pricing_policy(path: Optional[Path] = None) -> dict[str, Any]:
    """Loads persisted Storefront Pricing Policy JSON merged onto `DEFAULT_PRICING_POLICY`."""
    target = Path(path) if path is not None else _default_policy_path()
    policy = copy.deepcopy(DEFAULT_PRICING_POLICY)
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                policy = _deep_merge_dict(policy, raw)
                _apply_flat_policy_aliases(policy, raw)
        except Exception:
            pass
    return policy


def save_pricing_policy(updates: Mapping[str, Any], path: Optional[Path] = None) -> dict[str, Any]:
    """Merges `updates` into the active Storefront Pricing Policy and persists atomically."""
    target = Path(path) if path is not None else _default_policy_path()
    current = load_pricing_policy(path=target)
    if isinstance(updates, Mapping):
        merged = _deep_merge_dict(current, updates)
        _apply_flat_policy_aliases(merged, updates)
    else:
        merged = current
    target.parent.mkdir(parents=True, exist_ok=True)
    _cfg.atomic_write_text(target, json.dumps(merged, indent=2))
    return merged


# ==============================================================================
# Intrinsic Card-Type Floors & Weighted Percentile Math
# ==============================================================================
def extract_print_run_int(card: Optional[Mapping[str, Any]]) -> Optional[int]:
    """Extracts integer print run (`Print_Run` / `Print Run` / `/NNNN` in Subset or Attributes)."""
    if not isinstance(card, Mapping):
        return None
    pr_raw = _get_card_field(card, "Print_Run", "Print Run", "print_run")
    if pr_raw:
        fmt = _cfg.format_print_run(pr_raw)
        if fmt.isdigit() and int(fmt) > 0:
            return int(fmt)
    combined = " ".join(
        filter(
            None,
            (
                _get_card_field(card, "Subset", "Subset_Parallel", "subset"),
                _get_card_field(card, "Attributes", "attributes"),
            ),
        )
    )
    if re.search(r"(?:^|\b)1\s*/\s*1(?:\b|$)", combined):
        return 1
    m = _SERIAL_SLASH_RE.search(combined)
    if m:
        denom = m.group(2) or m.group(3)
        if denom and denom.isdigit() and int(denom) > 0:
            return int(denom)
    return None


def classify_card_intrinsic_floor(
    card: Optional[Mapping[str, Any]],
    policy: Optional[Mapping[str, Any]] = None,
) -> tuple[str, float]:
    """
    Returns `(tier_key, floor_usd)` using the 4 intrinsic hobby floors:
    - `serial_numbered`: `$1.50`
    - `parallel`: `$0.75`
    - `rc_star_insert`: `$0.50`
    - `base_common`: `$0.20`
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    floors = pol.get("intrinsic_floors", DEFAULT_PRICING_POLICY["intrinsic_floors"])

    pr = extract_print_run_int(card)
    if pr is not None and pr > 0:
        return ("serial_numbered", round(_to_float(floors.get("serial_numbered"), 1.50), 2))

    subset = _get_card_field(card, "Subset", "Subset_Parallel", "subset")
    attrs = _get_card_field(card, "Attributes", "attributes")
    subset_clean = subset.strip("[] ").lower()
    is_base_subset = subset_clean in ("", "base", "base set")

    if _PARALLEL_HINT_RE.search(f"{subset} {attrs}"):
        return ("parallel", round(_to_float(floors.get("parallel"), 0.75), 2))

    if not is_base_subset or _RC_STAR_HINT_RE.search(f"{subset} {attrs}"):
        return ("rc_star_insert", round(_to_float(floors.get("rc_star_insert"), 0.50), 2))

    return ("base_common", round(_to_float(floors.get("base_common"), 0.20), 2))


def compute_weighted_percentile(
    values: Sequence[float],
    pct: float,
    weights: Optional[Sequence[float]] = None,
) -> float:
    """
    Computes linear-interpolated weighted percentile (`pct` in `0..100`) over positive numeric prices.
    """
    if not values:
        return 0.0
    raw_weights = list(weights) if weights is not None and len(weights) == len(values) else [1.0] * len(values)
    pairs: list[tuple[float, float]] = []
    for v, w in zip(values, raw_weights):
        fv = _to_float(v, -1.0)
        fw = max(_to_float(w, 1.0), 0.0001)
        if fv >= 0.0:
            pairs.append((fv, fw))
    if not pairs:
        return 0.0
    pairs.sort(key=lambda x: x[0])
    if len(pairs) == 1:
        return round(pairs[0][0], 2)

    q = min(max(float(pct) / 100.0, 0.0), 1.0)
    total_w = sum(w for _, w in pairs)
    # Midpoint cumulative weight centers (matches standard sample quantile interpolation when weights=1)
    centers: list[float] = []
    cum = 0.0
    for _, w in pairs:
        centers.append(cum + 0.5 * w)
        cum += w
    # Map q in [0, 1] across [centers[0], centers[-1]] so q=0 -> min and q=1 -> max
    span = centers[-1] - centers[0]
    if span <= 0:
        return round(pairs[0][0], 2)
    target = centers[0] + q * span

    if target <= centers[0]:
        return round(pairs[0][0], 2)
    if target >= centers[-1]:
        return round(pairs[-1][0], 2)

    for idx in range(1, len(pairs)):
        c_prev, c_curr = centers[idx - 1], centers[idx]
        if target <= c_curr:
            v_prev, v_curr = pairs[idx - 1][0], pairs[idx][0]
            if c_curr <= c_prev:
                return round(v_curr, 2)
            frac = (target - c_prev) / (c_curr - c_prev)
            return round(v_prev + frac * (v_curr - v_prev), 2)

    return round(pairs[-1][0], 2)


def compute_dual_pricing(
    comp_prices: Sequence[float] = (),
    *,
    comp_weights: Optional[Sequence[float]] = None,
    card: Optional[Mapping[str, Any]] = None,
    marketplace: str = "collx",
    fallback_market_value: Optional[float] = None,
    psa9_comps: Sequence[float] = (),
    psa10_comps: Sequence[float] = (),
    bgs95_comps: Sequence[float] = (),
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Computes Dual Storefront Pricing:
    - `Market_Value` (`Raw_Price`): 55th percentile of verified comps bounded by intrinsic hobby floors.
    - `Suggested_List_Price` (`Rec_Sale_Price`): 80th percentile enforcing negotiation room (`>= +18%` AND `>= +$0.50`)
      and Marketplace Listing Floors (`$0.99` CollX, `$1.25` eBay).
    - `Projected_PSA9` (`PSA_9_Price`), `Projected_PSA10` (`PSA_10_Price`), `BGS_9_5_Price`: 80th percentile of
      slab comps when present, or multiplier projection from `Market_Value`.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    market_pct = _to_float(pol.get("market_percentile"), 55.0)
    list_pct = _to_float(pol.get("list_percentile"), 80.0)
    markup_pct = _to_float(pol.get("negotiation_markup_pct"), 0.18)
    min_bump = _to_float(pol.get("negotiation_min_bump_usd"), 0.50)

    mp_floors = pol.get("marketplace_floors", DEFAULT_PRICING_POLICY["marketplace_floors"])
    collx_floor = _to_float(mp_floors.get("collx"), 0.99)
    ebay_floor = _to_float(mp_floors.get("ebay"), 1.25)
    mp_key = _clean_str(marketplace).lower() or "collx"
    active_mp_floor = ebay_floor if mp_key == "ebay" else _to_float(mp_floors.get(mp_key), collx_floor)

    intrinsic_tier, intrinsic_floor = classify_card_intrinsic_floor(card, policy=pol)

    clean_comps = [_to_float(x, -1.0) for x in comp_prices if _to_float(x, -1.0) > 0.0]
    if clean_comps:
        p55_raw = compute_weighted_percentile(comp_prices, market_pct, weights=comp_weights)
        p80_raw = compute_weighted_percentile(comp_prices, list_pct, weights=comp_weights)
        market_value = round(max(p55_raw, intrinsic_floor), 2)
        base_ask = max(p80_raw, market_value)
    else:
        fb = _to_float(fallback_market_value, 0.0) if fallback_market_value is not None else 0.0
        market_value = round(max(fb, intrinsic_floor), 2)
        p55_raw = market_value
        p80_raw = round(market_value * (1.0 + markup_pct), 2)
        base_ask = p80_raw

    negotiated_target = max(
        base_ask,
        round(market_value * (1.0 + markup_pct), 2),
        round(market_value + min_bump, 2),
    )
    collx_list_price = round(max(negotiated_target, collx_floor), 2)
    ebay_list_price = round(max(negotiated_target, ebay_floor), 2)
    suggested_list_price = round(max(negotiated_target, active_mp_floor), 2)
    min_sale_price = round(max(market_value, intrinsic_floor), 2)

    psa_mults = _cfg.DEFAULT_GRADE_MULTIPLIERS.get("PSA", {})
    bgs_mults = _cfg.DEFAULT_GRADE_MULTIPLIERS.get("BGS", {})

    if psa9_comps:
        projected_psa9 = round(max(compute_weighted_percentile(psa9_comps, list_pct), market_value), 2)
    else:
        projected_psa9 = round(max(market_value * float(psa_mults.get(9.0, 1.85)), market_value + 1.50), 2)

    if psa10_comps:
        projected_psa10 = round(max(compute_weighted_percentile(psa10_comps, list_pct), projected_psa9), 2)
    else:
        projected_psa10 = round(max(market_value * float(psa_mults.get(10.0, 4.80)), projected_psa9 + 3.00), 2)

    if bgs95_comps:
        projected_bgs95 = round(max(compute_weighted_percentile(bgs95_comps, list_pct), projected_psa9), 2)
    else:
        projected_bgs95 = round(max(market_value * float(bgs_mults.get(9.5, 3.60)), projected_psa9 + 1.50), 2)

    return {
        "market_value": market_value,
        "suggested_list_price": suggested_list_price,
        "min_sale_price": min_sale_price,
        "collx_list_price": collx_list_price,
        "ebay_list_price": ebay_list_price,
        "intrinsic_tier": intrinsic_tier,
        "intrinsic_floor": intrinsic_floor,
        "p55_raw": round(p55_raw, 2),
        "p80_raw": round(p80_raw, 2),
        "projected_psa9": projected_psa9,
        "projected_psa10": projected_psa10,
        "projected_bgs95": projected_bgs95,
        # Canonical CSV / v0.29 keys
        "Market_Value": market_value,
        "Est_Value": market_value,
        "Raw_Price": market_value,
        "Suggested_List_Price": suggested_list_price,
        "Rec_Sale_Price": suggested_list_price,
        "Min_Sale_Price": min_sale_price,
        "Projected_PSA9": projected_psa9,
        "PSA_9_Price": projected_psa9,
        "Projected_PSA10": projected_psa10,
        "PSA_10_Price": projected_psa10,
        "BGS_9_5_Price": projected_bgs95,
    }


# ==============================================================================
# CollX / eBay Shipping Calculator (PWE vs USPS Ground Advantage)
# ==============================================================================
def calculate_shipping_tier(
    item_value: float = 0.0,
    *,
    card: Optional[Mapping[str, Any]] = None,
    card_count: int = 1,
    weight_oz: Optional[float] = None,
    holder_type: Optional[str] = None,
    is_graded: Optional[bool] = None,
    is_thick_relic: Optional[bool] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Selects `PWE (USPS First Class)` (`$0.78–$3.83`) vs `USPS Ground Advantage` (`$5.90–$12.00`):
    - `< $50.00` AND `< 3.0 oz` raw standard singles -> `PWE (USPS First Class)`
    - `>= $50.00` OR `>= 3.0 oz` OR Graded Slab / Thick Relic / One-Touch -> `USPS Ground Advantage`
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    ship_cfg = pol.get("shipping", DEFAULT_PRICING_POLICY["shipping"])

    pwe_max_val = _to_float(ship_cfg.get("pwe_max_value"), 50.00)
    pwe_max_oz = _to_float(ship_cfg.get("pwe_max_weight_oz"), 3.0)
    pwe_min_rate = _to_float(ship_cfg.get("pwe_min_rate"), 0.78)
    pwe_max_rate = _to_float(ship_cfg.get("pwe_max_rate"), 3.83)
    ga_min_rate = _to_float(ship_cfg.get("ground_advantage_min_rate"), 5.90)
    ga_max_rate = _to_float(ship_cfg.get("ground_advantage_max_rate"), 12.00)

    count = max(_to_int(card_count, 1), 1)
    val = max(_to_float(item_value, 0.0), 0.0)
    holder = _clean_str(holder_type).lower() or "semi_rigid"

    graded_flag = bool(is_graded) if is_graded is not None else is_card_graded(card)
    if is_thick_relic is not None:
        thick_flag = bool(is_thick_relic)
    elif isinstance(card, Mapping):
        sub_attr = f"{_get_card_field(card, 'Subset', 'Subset_Parallel')} {_get_card_field(card, 'Attributes')}"
        # Standard unripped rip cards are thicker multi-layer stock; relics/patches/booklets are thick
        thick_flag = bool(re.search(r"\b(?:relic|patch|memorabilia|mem|jersey|swatch|booklet|framed)\b", sub_attr, re.I))
    else:
        thick_flag = False
    one_touch_flag = holder in ("one_touch", "onetouch", "magnetic")

    if weight_oz is not None:
        est_oz = max(_to_float(weight_oz, 0.9), 0.1)
    elif graded_flag:
        est_oz = round(3.5 * count, 2)
    elif one_touch_flag:
        est_oz = round(3.2 * count, 2)
    elif thick_flag:
        est_oz = round(2.2 * count, 2)
    else:
        # Envelope (~0.35oz) + per-card + sleeve/holder (~0.55oz each)
        est_oz = round(0.35 + 0.58 * count, 2)

    reasons: list[str] = []
    if val >= pwe_max_val:
        reasons.append(f"Value ${val:.2f} >= ${pwe_max_val:.2f}")
    if est_oz >= pwe_max_oz:
        reasons.append(f"Weight {est_oz:.2f} oz >= {pwe_max_oz:.1f} oz")
    if graded_flag:
        reasons.append("Graded Slab")
    if thick_flag:
        reasons.append("Thick Relic/Memorabilia")
    if one_touch_flag:
        reasons.append("Magnetic One-Touch")

    requires_ground = bool(reasons)

    if not requires_ground:
        rates_oz = ship_cfg.get("pwe_rates_oz", DEFAULT_PRICING_POLICY["shipping"]["pwe_rates_oz"])
        oz_ceil = min(max(int(math.ceil(est_oz)), 1), 3)
        base_pwe = _to_float(rates_oz.get(str(oz_ceil)), 0.78 + 0.25 * (oz_ceil - 1))
        surcharge = 0.0
        if holder in ("rigid_toploader", "rigid", "multi_toploader"):
            surcharge += _to_float(ship_cfg.get("pwe_non_machinable_surcharge"), 0.46)
        if count >= 3:
            surcharge += _to_float(ship_cfg.get("pwe_multi_toploader_surcharge"), 1.25)
        cost = round(min(max(base_pwe + surcharge, pwe_min_rate), pwe_max_rate), 2)
        return {
            "shipping_tier": SHIPPING_TIER_PWE,
            "short_badge": "✉️ PWE",
            "shipping_cost_est": cost,
            "weight_oz": est_oz,
            "card_count": count,
            "requires_ground_advantage": False,
            "reason": f"Eligible for PWE ({est_oz:.2f} oz, ${val:.2f})",
            "Shipping_Tier": SHIPPING_TIER_PWE,
            "Shipping_Cost_Est": cost,
        }

    # Step USPS Ground Advantage cost by weight & value insurance tier within [$5.90, $12.00]
    cost_ga = ga_min_rate
    if est_oz > 8.0:
        cost_ga += 1.35
    elif est_oz > 4.0:
        cost_ga += 0.65
    if val >= 500.0:
        cost_ga = ga_max_rate
    elif val >= 250.0:
        cost_ga = max(cost_ga, 8.95)
    elif val >= 100.0:
        cost_ga = max(cost_ga, 6.95)
    cost_ga = round(min(max(cost_ga, ga_min_rate), ga_max_rate), 2)

    return {
        "shipping_tier": SHIPPING_TIER_GROUND,
        "short_badge": "📦 Ground",
        "shipping_cost_est": cost_ga,
        "weight_oz": est_oz,
        "card_count": count,
        "requires_ground_advantage": True,
        "reason": "; ".join(reasons),
        "Shipping_Tier": SHIPPING_TIER_GROUND,
        "Shipping_Cost_Est": cost_ga,
    }


# ==============================================================================
# Minimum Order, Multi-Card Bundle Tiers & Net Pocket Profit Calculator
# ==============================================================================
def calculate_bundle_and_net_profit(
    list_price: float,
    *,
    card_count: int = 1,
    is_total_price: bool = False,
    platform: str = "collx",
    buyer_pays_shipping: bool = True,
    shipping_charged: Optional[float] = None,
    apply_max_bundle_discount: bool = False,
    card: Optional[Mapping[str, Any]] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Calculates tiered multi-card bundle discounts (`3+: 10%`, `5+: 15%`, `10+: 25%`),
    minimum order enforcement (`$2.00` / `2+` cards on sub-`$1` commons), and `Net_Pocket_Profit`
    after platform fees, fixed order fees, shipping, and supplies COGS.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    bf_cfg = pol.get("bundles_and_fees", DEFAULT_PRICING_POLICY["bundles_and_fees"])
    supplies = bf_cfg.get("supplies_cogs", DEFAULT_PRICING_POLICY["bundles_and_fees"]["supplies_cogs"])

    count = max(_to_int(card_count, 1), 1)
    raw_price = max(_to_float(list_price, 0.0), 0.0)
    gross_subtotal = round(raw_price if is_total_price else (raw_price * count), 2)
    unit_price = round(gross_subtotal / count, 2)

    raw_tiers = bf_cfg.get("bundle_tiers", DEFAULT_PRICING_POLICY["bundles_and_fees"]["bundle_tiers"])
    sorted_tiers = sorted(
        [
            {"min_cards": _to_int(t.get("min_cards"), 0), "discount_pct": _to_float(t.get("discount_pct"), 0.0)}
            for t in (raw_tiers if isinstance(raw_tiers, list) else [])
            if isinstance(t, Mapping)
        ],
        key=lambda t: t["min_cards"],
    )

    discount_pct = 0.0
    if apply_max_bundle_discount and sorted_tiers:
        discount_pct = max(t["discount_pct"] for t in sorted_tiers)
    else:
        for tier in sorted_tiers:
            if count >= tier["min_cards"] and tier["min_cards"] > 0:
                discount_pct = tier["discount_pct"]

    discount_amount = round(gross_subtotal * (discount_pct / 100.0), 2)
    discounted_sale_price = round(max(gross_subtotal - discount_amount, 0.0), 2)

    min_order_total = _to_float(bf_cfg.get("min_order_total"), 2.00)
    min_cards_sub_dollar = max(_to_int(bf_cfg.get("min_cards_under_dollar"), 2), 1)
    requires_bundle_min_order = bool(
        discounted_sale_price < min_order_total
        or (unit_price < 1.00 and count < min_cards_sub_dollar)
    )

    ship_info = calculate_shipping_tier(
        discounted_sale_price,
        card=card,
        card_count=count,
        policy=pol,
    )
    est_ship_cost = ship_info["shipping_cost_est"]
    ship_collected = round(
        _to_float(shipping_charged, est_ship_cost if buyer_pays_shipping else 0.0),
        2,
    )

    plat_key = _clean_str(platform).lower() or "collx"
    fee_pct = (
        _to_float(bf_cfg.get("ebay_fee_pct"), 0.1325)
        if plat_key == "ebay"
        else _to_float(bf_cfg.get("collx_fee_pct"), 0.10)
    )
    if fee_pct > 1.0:
        fee_pct = fee_pct / 100.0
    fixed_fee = _to_float(bf_cfg.get("fixed_order_fee"), 0.30)

    fee_basis = discounted_sale_price + (ship_collected if plat_key == "ebay" else 0.0)
    platform_fee = round(fee_basis * fee_pct + (fixed_fee if discounted_sale_price > 0 else 0.0), 2)

    sleeve_cost = _to_float(supplies.get("penny_sleeve"), 0.02)
    holder_cost = _to_float(supplies.get("toploader"), 0.12)
    mailer_cost = (
        _to_float(supplies.get("bubble_mailer_and_label"), 0.45)
        if ship_info["requires_ground_advantage"]
        else _to_float(supplies.get("pwe_envelope_and_label"), 0.12)
    )
    supplies_cost = round(count * (sleeve_cost + holder_cost) + mailer_cost, 2)

    net_shipping_delta = round(ship_collected - est_ship_cost, 2) if not buyer_pays_shipping or shipping_charged is not None else 0.0
    if not buyer_pays_shipping and shipping_charged is None:
        net_shipping_delta = -est_ship_cost

    net_pocket_profit = round(
        discounted_sale_price + net_shipping_delta - platform_fee - supplies_cost,
        2,
    )

    return {
        "unit_price": unit_price,
        "card_count": count,
        "gross_subtotal": gross_subtotal,
        "discount_pct": discount_pct,
        "discount_amount": discount_amount,
        "discounted_sale_price": discounted_sale_price,
        "platform": plat_key,
        "platform_fee": platform_fee,
        "supplies_cost": supplies_cost,
        "shipping_tier": ship_info["shipping_tier"],
        "shipping_cost_est": est_ship_cost,
        "buyer_pays_shipping": buyer_pays_shipping,
        "requires_bundle_min_order": requires_bundle_min_order,
        "min_order_total": min_order_total,
        "min_cards_under_dollar": min_cards_sub_dollar,
        "net_pocket_profit": net_pocket_profit,
        "Net_Pocket_Profit": net_pocket_profit,
        "Shipping_Tier": ship_info["shipping_tier"],
        "Shipping_Cost_Est": est_ship_cost,
    }


# ==============================================================================
# Upgraded Grading EV, Gem-Rate Pop-Trap Detection & ROI Engine
# ==============================================================================
def _snap_prob_grade_key(raw_grade: float, matrix: Mapping[float, Mapping[float, float]]) -> float:
    clamped = min(max(float(raw_grade), 1.0), 10.0)
    snapped = round(clamped * 2.0) / 2.0
    if snapped in matrix:
        return snapped
    return min(matrix.keys(), key=lambda k: abs(float(k) - clamped))


def calculate_grading_ev_and_roi(
    market_value: float,
    *,
    projected_psa9: Optional[float] = None,
    projected_psa10: Optional[float] = None,
    projected_bgs95: Optional[float] = None,
    card: Optional[Mapping[str, Any]] = None,
    est_psa: Optional[float] = None,
    est_bgs: Optional[float] = None,
    psa10_pop: Optional[int] = None,
    total_pop: Optional[int] = None,
    gem_rate: Optional[float] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Combines `Market_Value (Raw)`, `Projected_PSA9`, `Projected_PSA10`, Stage-3 `Est_PSA`/`Est_Grade`
    probabilities (`PSA_PROB_MATRIX` / `BGS_PROB_MATRIX`), PSA/BGS/SGC fees, and CardSightAI Gem Rate
    (`PSA10_pop / Total_pop`) to compute `Grading_Net_EV`, `Grading_Net_Gain`, `Grading_ROI_Pct`,
    and `Recommended_Action` (`💎 Grade`, `💵 Sell Raw`, `📦 Bundle Base`, `⚠️ Pop Trap`).
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    g_cfg = pol.get("grading", DEFAULT_PRICING_POLICY["grading"])

    raw_val = round(max(_to_float(market_value, 0.20), 0.0), 2)
    psa_mults = _cfg.DEFAULT_GRADE_MULTIPLIERS.get("PSA", {})
    bgs_mults = _cfg.DEFAULT_GRADE_MULTIPLIERS.get("BGS", {})

    psa9_val = round(
        _to_float(projected_psa9, max(raw_val * float(psa_mults.get(9.0, 1.85)), raw_val + 1.50)),
        2,
    )
    psa10_val = round(
        _to_float(projected_psa10, max(raw_val * float(psa_mults.get(10.0, 4.80)), psa9_val + 3.00)),
        2,
    )
    bgs95_val = round(
        _to_float(projected_bgs95, max(raw_val * float(bgs_mults.get(9.5, 3.60)), psa9_val + 1.50)),
        2,
    )

    psa_fee = _to_float(g_cfg.get("psa_fee"), 24.99)
    bgs_fee = _to_float(g_cfg.get("bgs_fee"), 34.95)
    sgc_fee = _to_float(g_cfg.get("sgc_fee"), 15.00)
    selling_fee_pct = _to_float(g_cfg.get("selling_fee_pct"), 0.0)
    if selling_fee_pct > 1.0:
        selling_fee_pct /= 100.0

    min_roi_pct = _to_float(g_cfg.get("min_grade_roi_pct"), 25.0)
    min_net_gain = _to_float(g_cfg.get("min_grade_net_gain"), 12.00)
    pop_trap_max_gem = _to_float(g_cfg.get("pop_trap_max_gem_rate"), 0.25)
    pop_trap_high_pop = _to_int(g_cfg.get("pop_trap_high_psa10_pop"), 500)
    bundle_base_max = _to_float(g_cfg.get("bundle_base_max_market_value"), 0.75)

    # Resolve Stage-3 pre-grade estimates
    resolved_psa_grade: Optional[float] = None
    if est_psa is not None and _clean_str(est_psa) != "":
        resolved_psa_grade = _to_float(est_psa, 9.0)
    elif isinstance(card, Mapping):
        raw_est_p = _get_card_field(card, "Est_PSA", "Est_Grade")
        resolved_psa_grade = _to_float(raw_est_p, 9.0) if raw_est_p else 9.0
    if resolved_psa_grade is None:
        resolved_psa_grade = 9.0

    resolved_bgs_grade: Optional[float] = None
    if est_bgs is not None and _clean_str(est_bgs) != "":
        resolved_bgs_grade = _to_float(est_bgs, float(resolved_psa_grade))
    elif isinstance(card, Mapping):
        raw_est_b = _get_card_field(card, "Est_BGS", "Est_Grade")
        resolved_bgs_grade = _to_float(raw_est_b, float(resolved_psa_grade)) if raw_est_b else float(resolved_psa_grade)
    if resolved_bgs_grade is None:
        resolved_bgs_grade = float(resolved_psa_grade)

    p10_pop_clean: Optional[int] = None
    if psa10_pop is not None and _clean_str(psa10_pop) != "":
        p10_v = _to_int(psa10_pop, -1)
        if p10_v >= 0:
            p10_pop_clean = p10_v

    tot_pop_clean: Optional[int] = None
    if total_pop is not None and _clean_str(total_pop) != "":
        tot_v = _to_int(total_pop, -1)
        if tot_v >= 0:
            tot_pop_clean = tot_v

    # Resolve Gem Rate (0..1)
    resolved_gem_rate: Optional[float] = None
    if gem_rate is not None and _clean_str(gem_rate) != "":
        gr = _to_float(gem_rate, -1.0)
        if gr >= 0.0:
            resolved_gem_rate = gr / 100.0 if gr > 1.0 else gr
    elif p10_pop_clean is not None and tot_pop_clean is not None and tot_pop_clean > 0:
        resolved_gem_rate = max(0.0, min(1.0, float(p10_pop_clean) / float(tot_pop_clean)))

    psa_key = _snap_prob_grade_key(float(resolved_psa_grade), _cfg.PSA_PROB_MATRIX)
    psa_dist = dict(_cfg.PSA_PROB_MATRIX[psa_key])

    # Adjust PSA 10 probability when empirical population gem rate shows a tough-gem issue
    if resolved_gem_rate is not None and 10.0 in psa_dist:
        base_p10 = psa_dist[10.0]
        blended_p10 = round(min(base_p10, 0.55 * base_p10 + 0.45 * resolved_gem_rate) if resolved_gem_rate < base_p10 else (0.75 * base_p10 + 0.25 * resolved_gem_rate), 4)
        delta = base_p10 - blended_p10
        psa_dist[10.0] = max(0.0, min(1.0, blended_p10))
        psa_dist[9.0] = max(0.0, psa_dist.get(9.0, 0.0) + delta)

    def _psa_grade_value(g: float) -> float:
        if g >= 10.0:
            return psa10_val
        if g == 9.0:
            return psa9_val
        return round(raw_val * float(psa_mults.get(g, 0.85)), 2)

    def _bgs_grade_value(g: float) -> float:
        if g >= 10.0:
            return round(max(psa10_val * 1.25, raw_val * float(bgs_mults.get(10.0, 6.50))), 2)
        if g == 9.5:
            return bgs95_val
        if g == 9.0:
            return round(min(psa9_val, max(raw_val * float(bgs_mults.get(9.0, 1.70)), raw_val)), 2)
        return round(raw_val * float(bgs_mults.get(g, 0.80)), 2)

    est_graded_psa = round(sum(prob * _psa_grade_value(g) for g, prob in psa_dist.items()), 2)
    bgs_key = _snap_prob_grade_key(float(resolved_bgs_grade), _cfg.BGS_PROB_MATRIX)
    bgs_dist = dict(_cfg.BGS_PROB_MATRIX[bgs_key])
    est_graded_bgs = round(sum(prob * _bgs_grade_value(g) for g, prob in bgs_dist.items()), 2)

    ev_psa = round(est_graded_psa * (1.0 - selling_fee_pct) - psa_fee, 2)
    ev_bgs = round(est_graded_bgs * (1.0 - selling_fee_pct) - bgs_fee, 2)
    ev_sgc = round((est_graded_psa * 0.86) * (1.0 - selling_fee_pct) - sgc_fee, 2)

    psa_net_gain = round(ev_psa - raw_val, 2)
    bgs_net_gain = round(ev_bgs - raw_val, 2)

    if bgs_net_gain > psa_net_gain:
        best_grader = "BGS"
        best_net_ev = ev_bgs
        best_net_gain = bgs_net_gain
        best_fee = bgs_fee
    else:
        best_grader = "PSA"
        best_net_ev = ev_psa
        best_net_gain = psa_net_gain
        best_fee = psa_fee

    cost_basis = max(raw_val + best_fee, 0.01)
    grading_roi_pct = round((best_net_gain / cost_basis) * 100.0, 2)

    already_graded = is_card_graded(card)
    if already_graded:
        comp_name = canonicalize_grading_company(_get_card_field(card, "Grading_Company")) or "PSA"
        best_grader = comp_name
        best_net_ev = raw_val
        best_net_gain = 0.0
        grading_roi_pct = 0.0
        recommended_action = ACTION_SELL_RAW
    else:
        # Detect Pop Trap: enticing PSA 10 ceiling or decent raw value, yet high PSA 10 pop / low gem rate
        # causes PSA 9 downside to wipe out expected net gain.
        high_pop_flag = p10_pop_clean is not None and p10_pop_clean >= pop_trap_high_pop
        low_gem_flag = resolved_gem_rate is not None and resolved_gem_rate <= pop_trap_max_gem
        psa9_loses_money = (psa9_val - psa_fee - raw_val) < 0.0
        has_grading_illusion = (psa10_val - psa_fee - raw_val) > 5.0 or raw_val >= 3.00

        is_pop_trap = bool(
            (high_pop_flag or low_gem_flag)
            and psa9_loses_money
            and has_grading_illusion
            and best_net_gain < min_net_gain
        )

        if is_pop_trap:
            recommended_action = ACTION_POP_TRAP
        elif best_net_gain >= min_net_gain and grading_roi_pct >= min_roi_pct:
            recommended_action = ACTION_GRADE
        elif raw_val <= bundle_base_max:
            recommended_action = ACTION_BUNDLE_BASE
        else:
            recommended_action = ACTION_SELL_RAW

    return {
        "market_value": raw_val,
        "projected_psa9": psa9_val,
        "projected_psa10": psa10_val,
        "projected_bgs95": bgs95_val,
        "est_psa_input": float(resolved_psa_grade),
        "est_bgs_input": float(resolved_bgs_grade),
        "est_graded_psa": est_graded_psa,
        "est_graded_bgs": est_graded_bgs,
        "ev_psa": ev_psa,
        "ev_bgs": ev_bgs,
        "ev_sgc": ev_sgc,
        "psa_net_gain": psa_net_gain,
        "bgs_net_gain": bgs_net_gain,
        "grading_fee_psa": psa_fee,
        "grading_fee_bgs": bgs_fee,
        "grading_fee_sgc": sgc_fee,
        "gem_rate": round(resolved_gem_rate, 4) if resolved_gem_rate is not None else None,
        "psa10_pop": p10_pop_clean,
        "total_pop": tot_pop_clean,
        "psa_prob_distribution": {str(k): round(v, 4) for k, v in psa_dist.items()},
        "best_grader": best_grader,
        "grading_net_ev": best_net_ev,
        "grading_net_gain": best_net_gain,
        "grading_roi_pct": grading_roi_pct,
        "recommended_action": recommended_action,
        # Canonical CSV / v0.29 keys
        "PSA_9_Price": psa9_val,
        "PSA_10_Price": psa10_val,
        "BGS_9_5_Price": bgs95_val,
        "Projected_PSA9": psa9_val,
        "Projected_PSA10": psa10_val,
        "Est_Graded_PSA": est_graded_psa,
        "Est_Graded_BGS": est_graded_bgs,
        "EV_PSA": ev_psa,
        "EV_BGS": ev_bgs,
        "Best_Grader": best_grader,
        "Max_Net_Gain": best_net_gain,
        "Grading_Net_EV": best_net_ev,
        "Grading_Net_Gain": best_net_gain,
        "Grading_ROI_Pct": grading_roi_pct,
        "Recommended_Action": recommended_action,
    }


# ==============================================================================
# Active-vs-Sold Market Blend & Live BIN Outlier Trimming (v0.29.0-beta.9 C7)
# ==============================================================================
ACTIVE_BLEND_POLICY_VERSION = "active_blend_v1"
FLAG_OVERPRICED_VS_LIVE_SUPPLY = "overpriced_vs_live_supply"
FLAG_LABEL_OVERPRICED_VS_LIVE_SUPPLY = "Overpriced vs. Live Supply"
FLAG_LOW_SUPPLY_PRICE_MAKER = "low_supply_price_maker"
FLAG_LABEL_LOW_SUPPLY_PRICE_MAKER = "Low Supply / Price Maker"


def trim_active_bin_prices(
    prices: Sequence[float],
    *,
    trim_bottom_pct: float = 0.10,
    trim_top_pct: float = 0.15,
) -> dict[str, Any]:
    """
    Trims outlier active BIN total prices (dropping bottom 10% and top 15% when enough items exist)
    and returns `active_min`, `active_p25`, `active_median`, `active_count`, `raw_count`, `trimmed_count`.
    """
    clean = sorted(round(_to_float(p, -1.0), 2) for p in (prices or ()) if _to_float(p, -1.0) > 0.0)
    raw_count = len(clean)
    if raw_count == 0:
        return {
            "active_min": None,
            "active_p25": None,
            "active_median": None,
            "active_count": 0,
            "raw_count": 0,
            "trimmed_count": 0,
            "trimmed_prices": [],
        }

    bottom_pct = min(max(float(trim_bottom_pct), 0.0), 0.40)
    top_pct = min(max(float(trim_top_pct), 0.0), 0.40)

    if raw_count >= 4:
        drop_low = int(math.floor(raw_count * bottom_pct))
        drop_high = int(math.ceil(raw_count * top_pct))
        min_keep = min(3, raw_count)
        while raw_count - drop_low - drop_high < min_keep and (drop_low > 0 or drop_high > 0):
            if drop_high > 0:
                drop_high -= 1
            elif drop_low > 0:
                drop_low -= 1
        end_idx = raw_count - drop_high if drop_high > 0 else raw_count
        trimmed = clean[drop_low:end_idx]
    else:
        trimmed = list(clean)

    trimmed_count = len(trimmed)
    return {
        "active_min": round(trimmed[0], 2),
        "active_p25": compute_weighted_percentile(trimmed, 25.0),
        "active_median": compute_weighted_percentile(trimmed, 50.0),
        "active_count": trimmed_count,
        "raw_count": raw_count,
        "trimmed_count": trimmed_count,
        "trimmed_prices": trimmed,
    }


def compute_active_vs_sold_blend(
    sold_prices: Sequence[float] = (),
    active_prices: Sequence[float] = (),
    *,
    sold_weights: Optional[Sequence[float]] = None,
    active_stats: Optional[Mapping[str, Any]] = None,
    fallback_sold_price: Optional[float] = None,
    active_source: str = "ebay_browse",
    apply_guardrails: bool = True,
    card: Optional[Mapping[str, Any]] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Blends clean sold comps (`sold_baseline_p75`, `sold_p85`) with trimmed active BIN supply:
    - Overpriced Guardrail: when `active_count >= 3` and `target_price > active_p25 * 1.15`,
      flags `overpriced_vs_live_supply` and caps `suggested_price` at `active_median`
      (or `round(max(0.01, active_min - 0.05), 2)` when `active_median < 10.0`).
    - Scarcity Premium: when `active_count == 0`, flags `low_supply_price_maker` and holds at
      `sold_p85` (or +18% over last sold if only 1 sold comp exists).
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    am_cfg = pol.get("active_market", DEFAULT_PRICING_POLICY["active_market"])
    trim_bot = _to_float(am_cfg.get("trim_bottom_pct"), 0.10)
    trim_top = _to_float(am_cfg.get("trim_top_pct"), 0.15)
    p25_mult = _to_float(am_cfg.get("overpriced_p25_multiplier"), 1.15)
    undercut = _to_float(am_cfg.get("sub10_undercut_usd"), 0.05)
    single_scarcity_mult = _to_float(am_cfg.get("scarcity_single_comp_multiplier"), 1.18)
    policy_version = _clean_str(am_cfg.get("policy_version")) or ACTIVE_BLEND_POLICY_VERSION

    if isinstance(active_stats, Mapping):
        act = {
            "active_min": active_stats.get("active_min"),
            "active_p25": active_stats.get("active_p25"),
            "active_median": active_stats.get("active_median"),
            "active_count": int(active_stats.get("active_count") or 0),
            "raw_count": int(active_stats.get("raw_count") or 0),
            "trimmed_count": int(active_stats.get("trimmed_count") or 0),
        }
    else:
        act = trim_active_bin_prices(active_prices, trim_bottom_pct=trim_bot, trim_top_pct=trim_top)

    clean_sold: list[float] = []
    clean_weights: list[float] = []
    raw_weights = (
        list(sold_weights)
        if sold_weights is not None and len(sold_weights) == len(sold_prices)
        else [1.0] * len(sold_prices)
    )
    for p, w in zip(sold_prices or (), raw_weights):
        fp = _to_float(p, -1.0)
        if fp > 0.0:
            clean_sold.append(round(fp, 2))
            clean_weights.append(max(_to_float(w, 1.0), 0.0001))

    sold_comps_count = len(clean_sold)
    if clean_sold:
        sold_baseline_p75: Optional[float] = compute_weighted_percentile(clean_sold, 75.0, weights=clean_weights)
        sold_p85: Optional[float] = compute_weighted_percentile(clean_sold, 85.0, weights=clean_weights)
        target_price: Optional[float] = sold_baseline_p75
    else:
        fb = _to_float(fallback_sold_price, 0.0) if fallback_sold_price is not None else 0.0
        if fb > 0.0:
            sold_baseline_p75 = round(fb, 2)
            sold_p85 = round(fb * 1.15, 2)
            target_price = sold_baseline_p75
        else:
            _, intrinsic_floor = classify_card_intrinsic_floor(card, policy=pol)
            sold_baseline_p75 = None
            sold_p85 = None
            target_price = act["active_median"] if (act["active_count"] > 0 and act["active_median"] is not None) else intrinsic_floor

    suggested_price = target_price
    flags: list[str] = []
    flag_labels: list[str] = []

    if apply_guardrails:
        active_count = int(act["active_count"])
        active_p25 = act["active_p25"]
        active_median = act["active_median"]
        active_min = act["active_min"]

        if (
            active_count >= 3
            and active_p25 is not None
            and active_median is not None
            and active_min is not None
            and target_price is not None
            and target_price > (float(active_p25) * p25_mult)
        ):
            flags.append(FLAG_OVERPRICED_VS_LIVE_SUPPLY)
            flag_labels.append(FLAG_LABEL_OVERPRICED_VS_LIVE_SUPPLY)
            if float(active_median) < 10.0:
                suggested_price = round(max(0.01, float(active_min) - undercut), 2)
            else:
                suggested_price = round(min(float(target_price), float(active_median)), 2)
        elif active_count == 0:
            flags.append(FLAG_LOW_SUPPLY_PRICE_MAKER)
            flag_labels.append(FLAG_LABEL_LOW_SUPPLY_PRICE_MAKER)
            if sold_comps_count == 1 and clean_sold:
                suggested_price = round(clean_sold[0] * single_scarcity_mult, 2)
            elif sold_p85 is not None:
                suggested_price = round(float(sold_p85), 2)
            elif target_price is not None:
                suggested_price = round(float(target_price) * single_scarcity_mult, 2)

    return {
        "active": {
            "active_min": act["active_min"],
            "active_p25": act["active_p25"],
            "active_median": act["active_median"],
            "active_count": act["active_count"],
            "raw_count": act["raw_count"],
            "trimmed_count": act["trimmed_count"],
        },
        "sold_baseline_p75": sold_baseline_p75,
        "sold_p85": sold_p85,
        "target_price": round(float(target_price), 2) if target_price is not None else None,
        "suggested_price": round(float(suggested_price), 2) if suggested_price is not None else None,
        "flags": flags,
        "flag_labels": flag_labels,
        "sold_comps_count": sold_comps_count,
        "provenance": {
            "sold_comps_count": sold_comps_count,
            "active_source": active_source,
            "policy_version": policy_version,
        },
    }
