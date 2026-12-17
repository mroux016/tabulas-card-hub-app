from __future__ import annotations

# ==============================================================================
# Core/pricing_policy.py - STOREFRONT DUAL PRICING, SHIPPING, BUNDLES & GRADING EV
# ==============================================================================
import copy
from datetime import datetime, timezone
import json
import math
import os
import re
import statistics
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import Core.config as _cfg
from Core.graded_cards import canonicalize_grading_company, clean_grade_string, is_card_graded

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
        "ebay_fixed_fee_under_10": 0.30,
        "ebay_fixed_fee_over_10": 0.40,
        "ebay_fixed_fee_threshold": 10.00,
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
        "use_live_grading_tiers_cache": False,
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
    "ival_model": {
        "brand_base_medians_usd": {
            "flagship_paper": 0.25,
            "chrome_optic_prizm": 0.50,
            "mid_high": 1.50,
            "ultra_high_end": 8.00,
        },
        "base_print_run_reference": 100000,
        "scarcity_alpha": 0.50,
        "max_rarity_multiplier": 180.0,
        "interaction_gamma": 0.35,
        "auto_multipliers": {
            "On_Card": 3.20,
            "Cut": 2.80,
            "Sticker": 2.00,
            "None": 1.00,
        },
        "relic_multipliers": {
            "Game_Used": 1.85,
            "Player_Worn": 1.45,
            "Event_Worn": 1.30,
            "Unassociated": 1.15,
            "None": 1.00,
        },
        "role_multipliers": {
            "1st_Bowman": 2.40,
            "Rookie_RC": 1.85,
            "Insert_CaseHit": 2.10,
            "Legend_HOF": 1.35,
            "Veteran": 1.00,
        },
        "player_index_role_dampening": {
            "1st_Bowman": 1.00,
            "Rookie_RC": 0.90,
            "Insert_CaseHit": 0.75,
            "Legend_HOF": 0.65,
            "Veteran": 0.50,
        },
        "serial_chase_bonuses": {
            "first_in_run": 1.15,
            "last_in_run": 1.12,
            "jersey_match": 1.25,
            "round_chase": 1.06,
        },
    },
    "dynamic_portfolio_floor": {
        "enabled": True,
        "hit_threshold_usd": 5.00,
        "sub_dollar_base_threshold_usd": 1.00,
        "subsidy_pool_share_pct": 0.60,
        "base_marginal_floor_collx": 0.99,
        "base_marginal_floor_ebay": 1.25,
        "min_grade_ev_guard": 7.0,
    },
    "valuation_v2": {
        "stale_comp_days": 90,
        "venue_buyers_premiums": {
            "ebay": 0.0,
            "130point": 0.0,
            "collx": 0.0,
            "goldin": 0.22,
            "fanatics_collect": 0.20,
            "fanatics": 0.20,
            "pwcc": 0.20,
            "heritage": 0.20,
            "alt": 0.06,
            "myslabs": 0.02,
        },
        "gyr_high_threshold": 2.5,
        "gyr_high_gem_rate": 0.60,
        "gyr_moderate_threshold": 1.8,
        "gyr_moderate_gem_rate": 0.45,
        "ai_escalation_min_usd": 5.00,
        "ai_daily_budget_usd": 5.00,
        "ai_monthly_budget_usd": 50.00,
        "default_ai_model": "gemini-4-hydrogen",
        "default_thinking_level": "medium",
    },
    "comc_rss": {
        "enabled": True,
        "embedded_shipping_fees": {
            "standard_raw": 0.50,
            "thick_relic_jumbo": 1.00,
            "graded_slab": 2.00,
        },
        "low_qty_ask_haircut_pct": 0.0,
        "max_cache_age_days": 30,
        "verify_ebay_min_usd": 4.00,
        "verify_ebay_thin_qty_max": 2,
        "verify_ebay_thin_min_usd": 3.00,
        "comc_ask_premium_flag_ratio": 1.50,
        "guest_html_markup_pct": 0.15,
        "guest_html_fixed_fee_usd": 0.25,
        "guest_html_high_slab_markup_pct": 0.125,
        "on_demand_page_enrich_enabled": True,
        "on_demand_page_min_usd": 4.00,
        "on_demand_page_ttl_days": 7,
        "cross_ratio_interpolation_enabled": True,
    },
    "slabsquatch_automation": {
        "watched_gdrive_dir": r"G:\My Drive\Tabulas Card Hub\SlabSquatch_Imports",
        "pending_reminder_hours": 48.0,
        "rss_enabled": True,
        "rss_feed_url": "https://slabsquatch.substack.com/feed",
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
_SERIAL_SLASH_RE = re.compile(r"(?:^|\s|#|/)(\d+)\s*/\s*(\d+)(?:\b|$)|(?:^|\s|#)/(\d{1,5})(?:\b|$)")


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
        "ai_escalation_min_usd": ("valuation_v2", "ai_escalation_min_usd"),
        "ai_daily_budget_usd": ("valuation_v2", "ai_daily_budget_usd"),
        "ai_monthly_budget_usd": ("valuation_v2", "ai_monthly_budget_usd"),
        "default_ai_model": ("valuation_v2", "default_ai_model"),
        "default_thinking_level": ("valuation_v2", "default_thinking_level"),
        "dynamic_portfolio_floor_enabled": ("dynamic_portfolio_floor", "enabled"),
        "slabsquatch_gdrive_dir": ("slabsquatch_automation", "watched_gdrive_dir"),
        "slabsquatch_pending_reminder_hours": ("slabsquatch_automation", "pending_reminder_hours"),
    }
    for flat_key, (sec, sub_key) in flat_map.items():
        if flat_key in updates and not isinstance(updates[flat_key], Mapping):
            policy.setdefault(sec, {})[sub_key] = updates[flat_key]


def validate_pricing_policy_updates(updates: Mapping[str, Any]) -> tuple[bool, Optional[str]]:
    """Validates Valuation Engine v2 policy fields before saving."""
    if not isinstance(updates, Mapping):
        return False, "Policy updates must be a JSON object."

    v2 = updates.get("valuation_v2") if isinstance(updates.get("valuation_v2"), Mapping) else {}
    dp = updates.get("dynamic_portfolio_floor") if isinstance(updates.get("dynamic_portfolio_floor"), Mapping) else {}
    bf = updates.get("bundles_and_fees") if isinstance(updates.get("bundles_and_fees"), Mapping) else {}
    sq = updates.get("slabsquatch_automation") if isinstance(updates.get("slabsquatch_automation"), Mapping) else {}

    model_val = v2.get("default_ai_model") if "default_ai_model" in v2 else updates.get("default_ai_model")
    if model_val is not None:
        m_str = str(model_val).strip()
        if m_str not in ("gemini-4-hydrogen", "gemini-4-neon"):
            return False, f"Invalid default_ai_model {m_str!r}; expected 'gemini-4-hydrogen' or 'gemini-4-neon'."

    think_val = v2.get("default_thinking_level") if "default_thinking_level" in v2 else updates.get("default_thinking_level")
    if think_val is not None:
        t_str = str(think_val).strip().lower()
        if t_str not in ("low", "medium", "high", "xhigh"):
            return False, f"Invalid default_thinking_level {t_str!r}; expected 'low', 'medium', 'high', or 'xhigh'."

    def _chk_nonneg(val: Any, label: str) -> Optional[str]:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return f"Invalid numeric value for {label}: {val!r}"
        if not math.isfinite(f) or f < 0.0:
            return f"{label} must be >= 0 (got {val!r})."
        return None

    checks = [
        (_chk_nonneg(v2.get("ai_escalation_min_usd") if "ai_escalation_min_usd" in v2 else updates.get("ai_escalation_min_usd"), "valuation_v2.ai_escalation_min_usd")),
        (_chk_nonneg(v2.get("ai_daily_budget_usd") if "ai_daily_budget_usd" in v2 else updates.get("ai_daily_budget_usd"), "valuation_v2.ai_daily_budget_usd")),
        (_chk_nonneg(v2.get("ai_monthly_budget_usd") if "ai_monthly_budget_usd" in v2 else updates.get("ai_monthly_budget_usd"), "valuation_v2.ai_monthly_budget_usd")),
        (_chk_nonneg(bf.get("ebay_fixed_fee_under_10"), "bundles_and_fees.ebay_fixed_fee_under_10")),
        (_chk_nonneg(bf.get("ebay_fixed_fee_over_10"), "bundles_and_fees.ebay_fixed_fee_over_10")),
        (_chk_nonneg(bf.get("ebay_fixed_fee_threshold"), "bundles_and_fees.ebay_fixed_fee_threshold")),
        (_chk_nonneg(sq.get("pending_reminder_hours") if "pending_reminder_hours" in sq else updates.get("slabsquatch_pending_reminder_hours"), "slabsquatch_automation.pending_reminder_hours")),
    ]
    for err in checks:
        if err:
            return False, err

    if "stale_comp_days" in v2 and v2["stale_comp_days"] is not None:
        try:
            if int(float(v2["stale_comp_days"])) < 1:
                return False, "valuation_v2.stale_comp_days must be >= 1."
        except (TypeError, ValueError):
            return False, f"Invalid valuation_v2.stale_comp_days: {v2['stale_comp_days']!r}"

    if "subsidy_pool_share_pct" in dp and dp["subsidy_pool_share_pct"] is not None:
        try:
            sp = float(dp["subsidy_pool_share_pct"])
            if not (0.0 <= sp <= 1.0):
                return False, "dynamic_portfolio_floor.subsidy_pool_share_pct must be between 0.0 and 1.0."
        except (TypeError, ValueError):
            return False, f"Invalid dynamic_portfolio_floor.subsidy_pool_share_pct: {dp['subsidy_pool_share_pct']!r}"

    if "min_grade_ev_guard" in dp and dp["min_grade_ev_guard"] is not None:
        try:
            mg = float(dp["min_grade_ev_guard"])
            if not (1.0 <= mg <= 10.0):
                return False, "dynamic_portfolio_floor.min_grade_ev_guard must be between 1.0 and 10.0."
        except (TypeError, ValueError):
            return False, f"Invalid dynamic_portfolio_floor.min_grade_ev_guard: {dp['min_grade_ev_guard']!r}"

    comc = updates.get("comc_rss") if isinstance(updates.get("comc_rss"), Mapping) else {}
    if comc:
        ship_fees = comc.get("embedded_shipping_fees") if isinstance(comc.get("embedded_shipping_fees"), Mapping) else {}
        for f_key in ("standard_raw", "thick_relic_jumbo", "graded_slab"):
            if f_key in ship_fees:
                err_f = _chk_nonneg(ship_fees.get(f_key), f"comc_rss.embedded_shipping_fees.{f_key}")
                if err_f:
                    return False, err_f
        for n_key in (
            "verify_ebay_min_usd",
            "verify_ebay_thin_qty_max",
            "verify_ebay_thin_min_usd",
            "guest_html_fixed_fee_usd",
            "on_demand_page_min_usd",
        ):
            if n_key in comc:
                err_n = _chk_nonneg(comc.get(n_key), f"comc_rss.{n_key}")
                if err_n:
                    return False, err_n
        if "max_cache_age_days" in comc and comc["max_cache_age_days"] is not None:
            try:
                if int(float(comc["max_cache_age_days"])) < 1:
                    return False, "comc_rss.max_cache_age_days must be >= 1."
            except (TypeError, ValueError):
                return False, f"Invalid comc_rss.max_cache_age_days: {comc['max_cache_age_days']!r}"
        if "on_demand_page_ttl_days" in comc and comc["on_demand_page_ttl_days"] is not None:
            try:
                if int(float(comc["on_demand_page_ttl_days"])) < 1:
                    return False, "comc_rss.on_demand_page_ttl_days must be >= 1."
            except (TypeError, ValueError):
                return False, f"Invalid comc_rss.on_demand_page_ttl_days: {comc['on_demand_page_ttl_days']!r}"
        if "comc_ask_premium_flag_ratio" in comc and comc["comc_ask_premium_flag_ratio"] is not None:
            try:
                if float(comc["comc_ask_premium_flag_ratio"]) < 1.0:
                    return False, "comc_rss.comc_ask_premium_flag_ratio must be >= 1.0."
            except (TypeError, ValueError):
                return False, f"Invalid comc_rss.comc_ask_premium_flag_ratio: {comc['comc_ask_premium_flag_ratio']!r}"
        for pct_key in ("low_qty_ask_haircut_pct", "guest_html_markup_pct", "guest_html_high_slab_markup_pct"):
            if pct_key in comc and comc[pct_key] is not None:
                try:
                    hc = float(comc[pct_key])
                    if not (0.0 <= hc <= 0.50):
                        return False, f"comc_rss.{pct_key} must be between 0.0 and 0.50."
                except (TypeError, ValueError):
                    return False, f"Invalid comc_rss.{pct_key}: {comc[pct_key]!r}"

    return True, None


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
    """Extracts integer print run (`Print_Run` / `Print Run` / `/NNNN` or `#/NNNN` in Subset or Attributes)."""
    if not isinstance(card, Mapping):
        return None
    pr_raw = _get_card_field(card, "Print_Run", "Print Run", "print_run")
    if pr_raw:
        clean_pr = pr_raw.strip().replace(",", "")
        if clean_pr.lower() not in ("0", "-", "n/a", "none", "nan", "null", "unnumbered", "#/", "/"):
            m_slash = re.search(r"(?:\d+\s*)?/\s*(\d+)", clean_pr)
            if m_slash and int(m_slash.group(1)) > 0:
                return int(m_slash.group(1))
            fmt = _cfg.format_print_run(clean_pr)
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
def calculate_ebay_order_fee(
    order_total_usd: float,
    *,
    fee_pct: Optional[float] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, float]:
    """
    Applies eBay Standard Trading Card FVF + tiered per-order fee:
      - fixed_fee = $0.30 when order_total_usd <= $10.00
      - fixed_fee = $0.40 when order_total_usd >  $10.00
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    bf_cfg = pol.get("bundles_and_fees", DEFAULT_PRICING_POLICY["bundles_and_fees"])
    total = round(max(_to_float(order_total_usd, 0.0), 0.0), 2)
    eff_pct = _to_float(fee_pct, _to_float(bf_cfg.get("ebay_fee_pct"), 0.1325))
    if eff_pct > 1.0:
        eff_pct = eff_pct / 100.0
    threshold = _to_float(bf_cfg.get("ebay_fixed_fee_threshold"), 10.00)
    fee_under = _to_float(bf_cfg.get("ebay_fixed_fee_under_10"), 0.30)
    fee_over = _to_float(bf_cfg.get("ebay_fixed_fee_over_10"), 0.40)

    if total <= 0.0:
        fixed_fee = 0.0
        variable_fee = 0.0
    else:
        fixed_fee = round(fee_under if total <= threshold else fee_over, 2)
        variable_fee = round(total * eff_pct, 2)
    return {
        "order_total_usd": total,
        "fee_pct": round(eff_pct, 6),
        "fixed_fee": fixed_fee,
        "variable_fee": variable_fee,
        "total_fee": round(variable_fee + fixed_fee, 2),
    }


def normalize_venue_comp_price(
    price_usd: float,
    venue: str = "ebay",
    *,
    policy: Optional[Mapping[str, Any]] = None,
) -> float:
    """
    Normalizes auction house / marketplace all-in prices (with buyer's premiums)
    back to eBay parity (`goldin: 22%`, `fanatics_collect: 20%`, `heritage: 20%`,
    `alt: 6%`, `myslabs: 2%`).
    """
    raw_p = max(_to_float(price_usd, 0.0), 0.0)
    if raw_p <= 0.0:
        return 0.0
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    v2_cfg = pol.get("valuation_v2", DEFAULT_PRICING_POLICY["valuation_v2"])
    bp_map = v2_cfg.get("venue_buyers_premiums", DEFAULT_PRICING_POLICY["valuation_v2"]["venue_buyers_premiums"])
    v_key = re.sub(r"[^a-z0-9]+", "_", _clean_str(venue).lower()).strip("_") or "ebay"
    bp = _to_float(bp_map.get(v_key), 0.0) if isinstance(bp_map, Mapping) else 0.0
    if bp > 1.0:
        bp = bp / 100.0
    if bp <= 0.0:
        return round(raw_p, 2)
    return round(raw_p / (1.0 + bp), 2)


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
    if plat_key == "ebay":
        ebay_fee_info = calculate_ebay_order_fee(fee_basis, fee_pct=fee_pct, policy=pol)
        platform_fee = ebay_fee_info["total_fee"] if discounted_sale_price > 0 else 0.0
    else:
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


def _resolve_dynamic_grading_fees(
    declared_value: float,
    policy: Mapping[str, Any],
    *,
    grading_tiers_cache: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Resolves PSA/BGS/SGC grading fees.
    By default honors `policy["grading"]` (`psa_fee: 24.99`, `bgs_fee: 34.95`, `sgc_fee: 15.00`)
    unless `grading_tiers_cache` is explicitly passed or `use_live_grading_tiers_cache` is True.
    """
    g_cfg = policy.get("grading", DEFAULT_PRICING_POLICY["grading"])
    policy_psa_fee = round(_to_float(g_cfg.get("psa_fee"), 24.99), 2)
    policy_bgs_fee = round(_to_float(g_cfg.get("bgs_fee"), 34.95), 2)
    policy_sgc_fee = round(_to_float(g_cfg.get("sgc_fee"), 15.00), 2)
    psa_fee = policy_psa_fee
    bgs_fee = policy_bgs_fee
    sgc_fee = policy_sgc_fee
    fee_source = "pricing_policy"
    psa_tier_label = "Policy"
    bgs_tier_label = "Policy"

    tiers_data: Optional[Mapping[str, Any]] = grading_tiers_cache
    use_live_cache = bool(g_cfg.get("use_live_grading_tiers_cache", False))
    if tiers_data is None and use_live_cache and not str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        try:
            if getattr(_cfg, "GRADING_TIERS_CACHE_FILE", None) and Path(_cfg.GRADING_TIERS_CACHE_FILE).is_file():
                from Core.market_engine import load_grading_tiers_cache
                tiers_data = load_grading_tiers_cache()
        except Exception:
            tiers_data = None

    if isinstance(tiers_data, Mapping):
        try:
            from Core.market_engine import resolve_grading_tier_fee
            if isinstance(tiers_data.get("PSA"), list) and tiers_data["PSA"]:
                psa_res = resolve_grading_tier_fee("PSA", max(declared_value, 1.0), dict(tiers_data))
                if _to_float(psa_res.get("price"), 0.0) > 0:
                    psa_fee = round(float(psa_res["price"]), 2)
                    psa_tier_label = str(psa_res.get("tier") or "Tier")
                    fee_source = "dugout_vault_tier"
            if isinstance(tiers_data.get("BGS"), list) and tiers_data["BGS"]:
                bgs_res = resolve_grading_tier_fee("BGS", max(declared_value, 1.0), dict(tiers_data))
                if _to_float(bgs_res.get("price"), 0.0) > 0:
                    bgs_fee = round(float(bgs_res["price"]), 2)
                    bgs_tier_label = str(bgs_res.get("tier") or "Tier")
                    fee_source = "dugout_vault_tier"
        except Exception:
            pass

    return {
        "psa_fee": psa_fee,
        "bgs_fee": bgs_fee,
        "sgc_fee": sgc_fee,
        "fee_source": fee_source,
        "psa_tier_label": psa_tier_label,
        "bgs_tier_label": bgs_tier_label,
        "policy_psa_fee": policy_psa_fee,
        "policy_bgs_fee": policy_bgs_fee,
    }


def compute_gyr_and_pop_dilution(
    raw_val: float,
    projected_psa10: float,
    psa_fee: float,
    *,
    gem_rate: Optional[float] = None,
    psa10_pop: Optional[int] = None,
    total_pop: Optional[int] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Computes Grading Yield Ratio (`gyr_ratio = (PSA10 - PSA_fee - Raw) / PSA_fee`)
    and `pop_dilution_risk` (`LOW` | `MODERATE` | `HIGH` | `UNKNOWN`), distinct
    from Low-Gem `Pop Trap` (`gem_rate <= 25%`).
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    v2_cfg = pol.get("valuation_v2", DEFAULT_PRICING_POLICY["valuation_v2"])
    high_gyr = _to_float(v2_cfg.get("gyr_high_threshold"), 2.5)
    high_gem = _to_float(v2_cfg.get("gyr_high_gem_rate"), 0.60)
    mod_gyr = _to_float(v2_cfg.get("gyr_moderate_threshold"), 1.8)
    mod_gem = _to_float(v2_cfg.get("gyr_moderate_gem_rate"), 0.45)

    eff_fee = max(_to_float(psa_fee, 24.99), 0.01)
    gyr_ratio = round((_to_float(projected_psa10, 0.0) - eff_fee - _to_float(raw_val, 0.0)) / eff_fee, 4)

    eff_gem: Optional[float] = None
    if gem_rate is not None:
        g_f = _to_float(gem_rate, -1.0)
        if g_f >= 0.0:
            eff_gem = g_f / 100.0 if g_f > 1.0 else g_f
    elif psa10_pop is not None and total_pop is not None and int(total_pop) > 0:
        eff_gem = max(0.0, min(1.0, float(psa10_pop) / float(total_pop)))

    if eff_gem is None:
        risk = "UNKNOWN"
    elif gyr_ratio > high_gyr and eff_gem > high_gem:
        risk = "HIGH"
    elif gyr_ratio > mod_gyr and eff_gem > mod_gem:
        risk = "MODERATE"
    else:
        risk = "LOW"

    return {
        "gyr_ratio": gyr_ratio,
        "pop_dilution_risk": risk,
        "gem_rate": round(eff_gem, 4) if eff_gem is not None else None,
        "psa10_pop": psa10_pop,
        "total_pop": total_pop,
    }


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
    grading_tiers_cache: Optional[Mapping[str, Any]] = None,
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

    dyn_fees = _resolve_dynamic_grading_fees(
        max(psa10_val, raw_val),
        pol,
        grading_tiers_cache=grading_tiers_cache,
    )
    psa_fee = dyn_fees["psa_fee"]
    bgs_fee = dyn_fees["bgs_fee"]
    sgc_fee = dyn_fees["sgc_fee"]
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

    # < 7.0 Grade Guard: never assume PSA 9/10 upside when pre-grade estimate is below 7.0
    dp_cfg = pol.get("dynamic_portfolio_floor", DEFAULT_PRICING_POLICY["dynamic_portfolio_floor"])
    min_grade_guard = _to_float(dp_cfg.get("min_grade_ev_guard"), 7.0)
    grade_guard_triggered = bool(float(resolved_psa_grade) < min_grade_guard)
    if grade_guard_triggered:
        low_dist = {float(g): float(p) for g, p in psa_dist.items() if float(g) < 9.0}
        low_sum = sum(low_dist.values())
        if low_sum > 0:
            psa_dist = {g: round(p / low_sum, 6) for g, p in low_dist.items()}
        else:
            psa_dist = {6.0: 1.0}

    # Adjust PSA 10 probability when empirical population gem rate shows a tough-gem issue
    if not grade_guard_triggered and resolved_gem_rate is not None and 10.0 in psa_dist:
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
    if float(resolved_bgs_grade) < min_grade_guard:
        bgs_low = {float(g): float(p) for g, p in bgs_dist.items() if float(g) < 9.0}
        bgs_sum = sum(bgs_low.values())
        bgs_dist = {g: round(p / bgs_sum, 6) for g, p in bgs_low.items()} if bgs_sum > 0 else {6.0: 1.0}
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
        elif grade_guard_triggered and float(resolved_bgs_grade) < min_grade_guard:
            recommended_action = ACTION_BUNDLE_BASE if raw_val <= bundle_base_max else ACTION_SELL_RAW
        elif best_net_gain >= min_net_gain and grading_roi_pct >= min_roi_pct:
            recommended_action = ACTION_GRADE
        elif raw_val <= bundle_base_max:
            recommended_action = ACTION_BUNDLE_BASE
        else:
            recommended_action = ACTION_SELL_RAW

    gyr_info = compute_gyr_and_pop_dilution(
        raw_val,
        psa10_val,
        psa_fee,
        gem_rate=resolved_gem_rate,
        psa10_pop=p10_pop_clean,
        total_pop=tot_pop_clean,
        policy=pol,
    )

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
        "grading_fee_source": dyn_fees["fee_source"],
        "grading_tier_psa": dyn_fees["psa_tier_label"],
        "grading_tier_bgs": dyn_fees["bgs_tier_label"],
        "policy_fee_psa": dyn_fees["policy_psa_fee"],
        "policy_fee_bgs": dyn_fees["policy_bgs_fee"],
        "gem_rate": round(resolved_gem_rate, 4) if resolved_gem_rate is not None else None,
        "psa10_pop": p10_pop_clean,
        "total_pop": tot_pop_clean,
        "gyr_ratio": gyr_info["gyr_ratio"],
        "pop_dilution_risk": gyr_info["pop_dilution_risk"],
        "grade_guard_triggered": grade_guard_triggered,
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


# ==============================================================================
# v2 Valuation Engine: 5-Factor IVal, Dual Ranges, STR & Portfolio Floor
# ==============================================================================
_ULTRA_HIGH_END_BRAND_RE = re.compile(
    r"\b(?:national\s+treasures|flawless|eminence|immaculate|dynasty|transcendent|definitive|five\s+star|luminaries)\b",
    re.IGNORECASE,
)
_MID_HIGH_BRAND_RE = re.compile(
    r"\b(?:finest|tier\s+one|museum\s+collection|tribute|inception|triple\s+threads|sterling|obsidian|noir|spectra|gilded|diamond\s+icons)\b",
    re.IGNORECASE,
)
_CHROME_BRAND_RE = re.compile(
    r"\b(?:chrome|optic|prizm|select|mosaic|sapphire|cosmic|logofractor|mega\s+box|bowman\s+platinum)\b",
    re.IGNORECASE,
)


def _classify_ival_brand_tier(set_name: str, subset: str = "") -> str:
    combined = f"{set_name} {subset}".strip()
    if _ULTRA_HIGH_END_BRAND_RE.search(combined):
        return "ultra_high_end"
    if _MID_HIGH_BRAND_RE.search(combined):
        return "mid_high"
    if _CHROME_BRAND_RE.search(combined):
        return "chrome_optic_prizm"
    return "flagship_paper"


def _resolve_auto_relic_role(card: Optional[Mapping[str, Any]]) -> tuple[str, str, str]:
    sub = _get_card_field(card, "Subset", "Subset_Parallel", "subset")
    attrs = _get_card_field(card, "Attributes", "attributes")
    notes = _get_card_field(card, "Grading_Notes", "Notes", "notes")
    explicit_auto = _get_card_field(card, "Auto_Type", "auto_type")
    explicit_relic = _get_card_field(card, "Relic_Tier", "relic_tier")
    explicit_role = _get_card_field(card, "Card_Role", "card_role")
    blob = f"{sub} {attrs} {notes}"

    if explicit_auto in ("On_Card", "Cut", "Sticker", "None"):
        auto_type = explicit_auto
    elif re.search(r"\b(?:cut\s+sig|cut\s+auto)\b", blob, re.I):
        auto_type = "Cut"
    elif re.search(r"\b(?:on[\s\-]?card|hard[\s\-]?signed)\b", blob, re.I):
        auto_type = "On_Card"
    elif re.search(r"\b(?:sticker\s+auto|sticker)\b", blob, re.I):
        auto_type = "Sticker"
    elif re.search(r"\b(?:auto|autograph|autographed|signed|au)\b", blob, re.I):
        # Default autographs in Chrome/Topps/Heritage without explicit sticker tag to On_Card if on-card brand, else Sticker
        set_s = _get_card_field(card, "Set", "set")
        auto_type = "On_Card" if re.search(r"\b(?:chrome|heritage|tribute|inception|dynasty|allen|ginter)\b", set_s, re.I) else "Sticker"
    else:
        auto_type = "None"

    if explicit_relic in ("Game_Used", "Player_Worn", "Event_Worn", "Unassociated", "None"):
        relic_tier = explicit_relic
    elif re.search(r"\b(?:game[\s\-]?used|game[\s\-]?worn|gu)\b", blob, re.I):
        relic_tier = "Game_Used"
    elif re.search(r"\b(?:player[\s\-]?worn)\b", blob, re.I):
        relic_tier = "Player_Worn"
    elif re.search(r"\b(?:event[\s\-]?worn)\b", blob, re.I):
        relic_tier = "Event_Worn"
    elif re.search(r"\b(?:unassociated|manufactured\s+patch|commemorative)\b", blob, re.I):
        relic_tier = "Unassociated"
    elif re.search(r"\b(?:relic|patch|memorabilia|mem|jersey|bat|swatch)\b", blob, re.I):
        relic_tier = "Game_Used"
    else:
        relic_tier = "None"

    if explicit_role in ("1st_Bowman", "Rookie_RC", "Insert_CaseHit", "Legend_HOF", "Veteran"):
        card_role = explicit_role
    elif re.search(r"\b(?:1st\s+bowman|bowman\s+1st)\b", blob, re.I):
        card_role = "1st_Bowman"
    elif re.search(r"\b(?:rc|rookie)\b", blob, re.I):
        card_role = "Rookie_RC"
    elif re.search(r"\b(?:case\s+hit|downtown|kaboom|home\s+field\s+advantage|all\s+kings|stained\s+glass|color\s+blast|hidden\s+gems|ssp)\b", blob, re.I):
        card_role = "Insert_CaseHit"
    elif re.search(r"\b(?:hof|hall\s+of\s+fame|legend|retired)\b", blob, re.I):
        card_role = "Legend_HOF"
    else:
        card_role = "Veteran"

    return auto_type, relic_tier, card_role


def _detect_serial_chase_flags(card: Optional[Mapping[str, Any]], effective_print_run: int) -> list[str]:
    if not isinstance(card, Mapping) or effective_print_run <= 1:
        return []
    flags: list[str] = []
    serial_raw = _get_card_field(card, "Serial_Number", "serial_number", "Serial", "serial")
    if not serial_raw:
        serial_raw = f"{_get_card_field(card, 'Subset', 'Subset_Parallel')} {_get_card_field(card, 'Attributes')}"
    m = re.search(r"\b(\d{1,5})\s*/\s*(\d{1,5})\b", serial_raw)
    if not m:
        return []
    num = int(m.group(1))
    denom = int(m.group(2))
    if denom <= 1 or num <= 0 or num > denom:
        return []
    if num == 1:
        flags.append("first_in_run")
    if num == denom:
        flags.append("last_in_run")
    jersey_raw = _get_card_field(card, "Jersey_Number", "jersey_number")
    if jersey_raw.isdigit() and int(jersey_raw) == num:
        flags.append("jersey_match")
    if num in (10, 25, 50, 100) and num < denom:
        flags.append("round_chase")
    return flags


def _compute_ival_condition_multiplier(
    card: Optional[Mapping[str, Any]],
    *,
    gem_rate: Optional[float] = None,
) -> float:
    if not isinstance(card, Mapping):
        return 1.0
    if not is_card_graded(card):
        est_raw = _get_card_field(card, "Est_PSA", "Est_Grade")
        if est_raw:
            g = _to_float(est_raw, 8.5)
            if g < 7.0:
                return round(max(0.45, 0.55 + 0.05 * max(g - 4.0, 0.0)), 4)
        return 1.0

    comp = canonicalize_grading_company(_get_card_field(card, "Grading_Company")) or "PSA"
    grade_str = clean_grade_string(_get_card_field(card, "Graded_Grade"), company=comp) or "9"
    subgrades = _get_card_field(card, "Graded_Subgrades")
    set_name = _get_card_field(card, "Set", "set")
    m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", set_name)
    set_year = int(m_yr.group(1)) if m_yr else 2026

    g_num = _to_float(re.sub(r"[^0-9.]", "", grade_str), 9.0)
    base_p10 = 4.80
    if gem_rate is not None:
        gr = _to_float(gem_rate, -1.0)
        if gr > 1.0:
            gr /= 100.0
        if 0.0 < gr <= 1.0:
            clamped_gr = max(0.15, min(0.85, gr))
            base_p10 = round(4.80 * ((0.55 / clamped_gr) ** 0.65), 4)

    if comp == "PSA":
        if g_num >= 10.0:
            return round(base_p10, 4)
        if g_num >= 9.0:
            return 1.75
        if g_num >= 8.0:
            return 1.05
        return round(max(0.45, 0.60 + 0.08 * max(g_num - 4.0, 0.0)), 4)

    if comp == "BGS":
        is_black_label = "black label" in f"{grade_str} {subgrades}".lower()
        if g_num >= 10.0:
            return round(base_p10 * (2.00 if is_black_label else 1.45), 4)
        if g_num >= 9.5:
            return round(base_p10 * 0.70, 4)
        if g_num >= 9.0:
            return 1.60
        return 1.00

    if comp == "CGC":
        is_pristine = "pristine" in f"{grade_str} {subgrades}".lower()
        if g_num >= 10.0:
            return round(base_p10 * (1.15 if is_pristine else 0.78), 4)
        if g_num >= 9.5:
            return round(base_p10 * 0.62, 4)
        return 1.45 if g_num >= 9.0 else 0.95

    if comp == "SGC":
        if g_num >= 10.0:
            return round(base_p10 * (0.95 if set_year < 1980 else 0.72), 4)
        if g_num >= 9.5:
            return round(base_p10 * (0.75 if set_year < 1980 else 0.58), 4)
        return 1.55 if g_num >= 9.0 else 0.95

    return 1.25 if g_num >= 9.5 else 1.0


def compute_calibrated_ival(
    card: Optional[Mapping[str, Any]],
    *,
    pack_odds_info: Optional[Mapping[str, Any]] = None,
    player_index: float = 1.0,
    base_tier_override_usd: Optional[float] = None,
    comc_calibrated: bool = False,
    gem_rate: Optional[float] = None,
    psa10_pop: Optional[int] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Independent 5-Factor Intrinsic Valuation (`IVal`) that never anchors to sold comps
    or sealed-box COGS:
      IVal = base_tier_usd * rarity_multiplier * attribute_multiplier * eff_player_factor * condition_multiplier
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    iv_cfg = pol.get("ival_model", DEFAULT_PRICING_POLICY["ival_model"])

    set_name = _get_card_field(card, "Set", "set")
    subset = _get_card_field(card, "Subset", "Subset_Parallel", "subset") or "Base"
    brand_tier = _classify_ival_brand_tier(set_name, subset)
    brand_medians = iv_cfg.get("brand_base_medians_usd", DEFAULT_PRICING_POLICY["ival_model"]["brand_base_medians_usd"])
    ovr_base = _to_float(base_tier_override_usd, 0.0) if base_tier_override_usd is not None else 0.0
    if ovr_base > 0.0:
        base_tier_usd = round(max(ovr_base, 0.05), 2)
        base_tier_source = "comc_rss_median"
    else:
        base_tier_usd = round(max(_to_float(brand_medians.get(brand_tier), 0.25), 0.05), 2)
        base_tier_source = "brand_tier_default"

    auto_type, relic_tier, card_role = _resolve_auto_relic_role(card)

    # 2. Resolve effective print run
    explicit_pr = extract_print_run_int(card)
    odds_info = dict(pack_odds_info) if isinstance(pack_odds_info, Mapping) else None
    if odds_info is None and explicit_pr is None and set_name:
        try:
            from Core.pack_odds_engine import get_subset_rarity_info
            odds_info = get_subset_rarity_info(set_name, subset)
        except Exception:
            odds_info = None

    odds_pr: Optional[int] = None
    if isinstance(odds_info, Mapping):
        raw_epr = odds_info.get("est_print_run") or odds_info.get("serial_max")
        if raw_epr is not None and _to_int(raw_epr, 0) > 0:
            odds_pr = _to_int(raw_epr, 0)

    if explicit_pr is not None and explicit_pr > 0:
        effective_print_run = int(explicit_pr)
        print_run_type = "serial_numbered"
    elif odds_pr is not None and odds_pr > 0:
        effective_print_run = int(odds_pr)
        print_run_type = "pack_odds_derived"
    else:
        intrinsic_tier, _ = classify_card_intrinsic_floor(card, policy=pol)
        if re.search(r"\b(?:superfractor|printing\s+plate|1\s*/\s*1)\b", subset, re.I):
            effective_print_run = 1
            print_run_type = "serial_numbered"
        elif card_role == "Insert_CaseHit":
            effective_print_run = 250
            print_run_type = "tier_default"
        elif auto_type != "None" or relic_tier != "None":
            effective_print_run = 200
            print_run_type = "tier_default"
        elif intrinsic_tier == "parallel":
            effective_print_run = 2500
            print_run_type = "parallel_default"
        elif intrinsic_tier == "rc_star_insert":
            effective_print_run = 5000
            print_run_type = "tier_default"
        else:
            effective_print_run = _to_int(iv_cfg.get("base_print_run_reference"), 100000)
            print_run_type = "tier_default"

    base_ref = max(_to_float(iv_cfg.get("base_print_run_reference"), 100000.0), 1.0)
    alpha = max(_to_float(iv_cfg.get("scarcity_alpha"), 0.50), 0.10)
    max_rar = max(_to_float(iv_cfg.get("max_rarity_multiplier"), 180.0), 1.0)
    raw_rar = (base_ref / float(max(effective_print_run, 1))) ** alpha
    rarity_multiplier = round(min(max_rar, max(1.0, raw_rar)), 4)

    # 3. Attribute multiplier + interaction gamma + serial chase bonuses
    auto_mults = iv_cfg.get("auto_multipliers", DEFAULT_PRICING_POLICY["ival_model"]["auto_multipliers"])
    relic_mults = iv_cfg.get("relic_multipliers", DEFAULT_PRICING_POLICY["ival_model"]["relic_multipliers"])
    role_mults = iv_cfg.get("role_multipliers", DEFAULT_PRICING_POLICY["ival_model"]["role_multipliers"])
    gamma = max(_to_float(iv_cfg.get("interaction_gamma"), 0.35), 0.0)

    attr_mult = (
        _to_float(auto_mults.get(auto_type), 1.0)
        * _to_float(relic_mults.get(relic_tier), 1.0)
        * _to_float(role_mults.get(card_role), 1.0)
    )
    if (auto_type != "None" or relic_tier != "None") and effective_print_run <= 99:
        synergy = 1.0 + gamma * math.log10(max(100.0 / float(max(effective_print_run, 1)), 1.0))
        attr_mult *= synergy

    serial_chase_flags = _detect_serial_chase_flags(card, effective_print_run)
    chase_cfg = iv_cfg.get("serial_chase_bonuses", DEFAULT_PRICING_POLICY["ival_model"]["serial_chase_bonuses"])
    for flag in serial_chase_flags:
        attr_mult *= _to_float(chase_cfg.get(flag), 1.0)
    attribute_multiplier = round(max(attr_mult, 0.50), 4)

    # 4. Player index modulated by Card Designation Gate
    p_idx = max(0.25, min(25.0, _to_float(player_index, 1.0)))
    damp_cfg = iv_cfg.get("player_index_role_dampening", DEFAULT_PRICING_POLICY["ival_model"]["player_index_role_dampening"])
    damp = _to_float(damp_cfg.get(card_role), 0.50)
    eff_player_factor = round(max(0.25, 1.0 + (p_idx - 1.0) * damp), 4)

    # 5. Condition multiplier (gem_rate aware)
    condition_multiplier = _compute_ival_condition_multiplier(card, gem_rate=gem_rate)

    ival_usd = round(
        max(base_tier_usd * rarity_multiplier * attribute_multiplier * eff_player_factor * condition_multiplier, 0.05),
        2,
    )

    return {
        "ival_usd": ival_usd,
        "base_tier_usd": base_tier_usd,
        "base_tier_source": base_tier_source,
        "comc_calibrated": bool(comc_calibrated),
        "player_index_source": "comc_rss_empirical" if comc_calibrated else "default",
        "rarity_multiplier": rarity_multiplier,
        "attribute_multiplier": attribute_multiplier,
        "player_index": round(p_idx, 4),
        "effective_player_factor": eff_player_factor,
        "condition_multiplier": condition_multiplier,
        "effective_print_run": int(effective_print_run),
        "print_run_type": print_run_type,
        "serial_chase_flags": serial_chase_flags,
        "card_role": card_role,
        "auto_type": auto_type,
        "relic_tier": relic_tier,
        "brand_tier": brand_tier,
        "psa10_pop": psa10_pop,
    }


def _parse_comp_age_days(comp: Mapping[str, Any], ref_now: datetime) -> Optional[int]:
    if comp.get("days_ago") is not None and _clean_str(comp.get("days_ago")) != "":
        d = _to_int(comp.get("days_ago"), -1)
        if d >= 0:
            return d
    raw_date = _clean_str(comp.get("sale_date") or comp.get("sold_date") or comp.get("date"))
    if not raw_date:
        return None
    cleaned = raw_date.replace("Sold ", "").replace("sold ", "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(int((ref_now - dt).total_seconds() // 86400), 0)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(cleaned[:20].strip(), fmt).replace(tzinfo=timezone.utc)
            return max(int((ref_now - dt).total_seconds() // 86400), 0)
        except Exception:
            continue
    return None


def compute_valuation_math(
    card: Optional[Mapping[str, Any]],
    *,
    sold_comps: Sequence[Mapping[str, Any]] = (),
    active_listings: Sequence[Mapping[str, Any]] = (),
    fallback_anchor: Optional[Mapping[str, Any]] = None,
    print_run_info: Optional[Mapping[str, Any]] = None,
    pop_stats: Optional[Mapping[str, Any]] = None,
    portfolio_floor_info: Optional[Mapping[str, Any]] = None,
    psa9_comps: Sequence[float] = (),
    psa10_comps: Sequence[float] = (),
    bgs95_comps: Sequence[float] = (),
    marketplace: str = "ebay",
    player_index: float = 1.0,
    base_tier_override_usd: Optional[float] = None,
    comc_calibrated: bool = False,
    grading_tiers_cache: Optional[Mapping[str, Any]] = None,
    reference_now: Optional[datetime] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Unified v2 Valuation Math Engine:
      - Independent 5-factor `IVal`
      - Separate `completed_sales_range` (venue-normalized, stale >90d aware) and `current_listings_range`
      - Sell-Through Rate (`str_pct`) & `liquidity_tier` (`HIGH` | `MODERATE` | `ILLIQUID`)
      - Explicit 3-Tier List Prices (`quick_liquidation_usd`, `market_clearing_bin_obo_usd`, `patient_breakout_ask_usd`)
        with 0% STR stale-comp bridging
      - Tiered eBay `$0.30/$0.40` order fee + Net Pocket Profit
      - Grade-probability-weighted EV (`< 7.0` guard) + GYR Pop-Dilution Risk + 14 canonical CSV columns
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    v2_cfg = pol.get("valuation_v2", DEFAULT_PRICING_POLICY["valuation_v2"])
    mp_floors = pol.get("marketplace_floors", DEFAULT_PRICING_POLICY["marketplace_floors"])
    bf_cfg = pol.get("bundles_and_fees", DEFAULT_PRICING_POLICY["bundles_and_fees"])
    am_cfg = pol.get("active_market", DEFAULT_PRICING_POLICY["active_market"])
    stale_days = max(_to_int(v2_cfg.get("stale_comp_days"), 90), 1)
    ref_now = reference_now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    p_stats = pop_stats if isinstance(pop_stats, Mapping) else {}
    gem_rate_in = p_stats.get("gem_rate")
    psa10_pop_in = p_stats.get("psa10_pop")
    total_pop_in = p_stats.get("total_pop")

    internal_val = compute_calibrated_ival(
        card,
        pack_odds_info=print_run_info,
        player_index=player_index,
        base_tier_override_usd=base_tier_override_usd,
        comc_calibrated=comc_calibrated,
        gem_rate=gem_rate_in,
        psa10_pop=psa10_pop_in,
        policy=pol,
    )
    ival_usd = float(internal_val["ival_usd"])

    # 1. Completed Sales Range (venue buyer's premium normalized)
    norm_sold: list[dict[str, Any]] = []
    for c in sold_comps or ():
        if not isinstance(c, Mapping):
            continue
        if bool(c.get("user_excluded")):
            continue
        raw_p = _to_float(c.get("item_price") if c.get("item_price") is not None else c.get("price"), -1.0)
        if raw_p <= 0.0:
            continue
        venue = _clean_str(c.get("venue") or c.get("source") or "ebay")
        norm_p = normalize_venue_comp_price(raw_p, venue=venue, policy=pol)
        if norm_p <= 0.0:
            continue
        age_d = _parse_comp_age_days(c, ref_now)
        rec_w = 2.0 if (age_d is not None and age_d <= 30) else _to_float(c.get("recency_weight"), 1.0)
        norm_sold.append({"price": norm_p, "weight": max(rec_w, 0.0001), "age_days": age_d})

    # Trim extreme MAD/IQR outliers when n >= 4
    if len(norm_sold) >= 4:
        s_prices = sorted(x["price"] for x in norm_sold)
        med = statistics.median(s_prices)
        mad = statistics.median([abs(p - med) for p in s_prices])
        q1 = compute_weighted_percentile(s_prices, 25.0)
        q3 = compute_weighted_percentile(s_prices, 75.0)
        iqr = max(q3 - q1, 0.0)
        if mad > 0:
            low_f = max(0.05, min(med - 3.5 * mad / 0.6745, q1 - 2.5 * iqr if iqr > 0 else med * 0.25))
            high_f = max(med + 3.5 * mad / 0.6745, q3 + 2.5 * iqr if iqr > 0 else med * 3.0)
            trimmed_s = [x for x in norm_sold if low_f <= x["price"] <= high_f]
            if trimmed_s:
                norm_sold = trimmed_s

    sold_prices = [x["price"] for x in norm_sold]
    sold_weights = [x["weight"] for x in norm_sold]
    sold_ages = [x["age_days"] for x in norm_sold if x["age_days"] is not None]
    sold_90d_count = sum(1 for x in norm_sold if x["age_days"] is None or x["age_days"] <= stale_days)
    median_age_days = round(float(statistics.median(sold_ages)), 1) if sold_ages else None

    if sold_prices:
        sold_low = compute_weighted_percentile(sold_prices, 25.0, weights=sold_weights)
        sold_med = compute_weighted_percentile(sold_prices, 50.0, weights=sold_weights)
        sold_high = compute_weighted_percentile(sold_prices, 75.0, weights=sold_weights)
        comp_method = "exact_sold_comps"
        stale_warning = bool(sold_90d_count == 0 or (median_age_days is not None and median_age_days > stale_days))
        lookback_days = int(max(sold_ages)) if sold_ages else stale_days
    else:
        sold_low = None
        sold_med = None
        sold_high = None
        comp_method = "fallback_anchor" if (isinstance(fallback_anchor, Mapping) and _to_float(fallback_anchor.get("anchor_usd"), 0.0) > 0) else "internal_ival"
        stale_warning = True
        lookback_days = stale_days

    completed_sales_range = {
        "comp_method": comp_method,
        "sample_size": len(sold_prices),
        "lookback_days": lookback_days,
        "sold_90d_count": sold_90d_count,
        "median_age_days": median_age_days,
        "low_usd": sold_low,
        "median_usd": sold_med,
        "high_usd": sold_high,
        "stale_warning": stale_warning,
    }

    # 2. Current Listings Range (active BIN total prices)
    raw_active_totals: list[float] = []
    for it in active_listings or ():
        if isinstance(it, Mapping):
            if bool(it.get("user_excluded")):
                continue
            tp = _to_float(it.get("total_price"), -1.0)
            if tp <= 0.0:
                ip = _to_float(it.get("item_price") if it.get("item_price") is not None else it.get("price"), -1.0)
                sp = max(_to_float(it.get("shipping_price"), 0.0), 0.0)
                tp = round(ip + sp, 2) if ip > 0.0 else -1.0
            if tp > 0.0:
                raw_active_totals.append(round(tp, 2))
        else:
            fp = _to_float(it, -1.0)
            if fp > 0.0:
                raw_active_totals.append(round(fp, 2))

    trim_bot = _to_float(am_cfg.get("trim_bottom_pct"), 0.10)
    trim_top = _to_float(am_cfg.get("trim_top_pct"), 0.15)
    act_trim = trim_active_bin_prices(raw_active_totals, trim_bottom_pct=trim_bot, trim_top_pct=trim_top)
    act_prices = act_trim.get("trimmed_prices") or []
    active_count = int(act_trim["active_count"])
    lowest_bin_usd = act_trim["active_min"]
    active_median_usd = act_trim["active_median"]
    active_high_usd = round(max(act_prices), 2) if act_prices else None

    current_listings_range = {
        "active_count": active_count,
        "lowest_bin_usd": lowest_bin_usd,
        "active_p25_usd": act_trim["active_p25"],
        "active_median_usd": active_median_usd,
        "active_high_usd": active_high_usd,
    }

    # 3. STR & Liquidity Tier
    denom_str = sold_90d_count + active_count
    str_pct: Optional[float] = round(100.0 * sold_90d_count / denom_str, 2) if denom_str > 0 else None
    if sold_90d_count >= 5 and (str_pct or 0.0) >= 40.0:
        liquidity_tier = "HIGH"
    elif sold_90d_count >= 2 or (sold_90d_count >= 1 and active_count > 0):
        liquidity_tier = "MODERATE"
    else:
        liquidity_tier = "ILLIQUID"

    # 4. Effective Floor & Anchor FMV
    intrinsic_tier, intrinsic_floor = classify_card_intrinsic_floor(card, policy=pol)
    mp_key = _clean_str(marketplace).lower() or "ebay"
    mp_floor = _to_float(mp_floors.get(mp_key), _to_float(mp_floors.get("ebay"), 1.25))
    port_floor = _to_float(portfolio_floor_info.get("dynamic_floor_usd"), 0.0) if isinstance(portfolio_floor_info, Mapping) else 0.0
    effective_floor = round(max(intrinsic_floor, port_floor) if port_floor > 0 else max(intrinsic_floor, mp_floor if not sold_prices else intrinsic_floor), 2)

    fb_usd = _to_float(fallback_anchor.get("anchor_usd"), 0.0) if isinstance(fallback_anchor, Mapping) else 0.0
    fallback_tier = (
        _clean_str(fallback_anchor.get("fallback_tier"))
        if (isinstance(fallback_anchor, Mapping) and fb_usd > 0)
        else ("exact" if sold_prices else "internal_ival")
    )
    if not fallback_tier:
        fallback_tier = "exact" if sold_prices else "internal_ival"

    if sold_med is not None and sold_med > 0:
        fmv_usd = round(max(sold_med, intrinsic_floor), 2)
    elif fb_usd > 0:
        fmv_usd = round(max(fb_usd, intrinsic_floor), 2)
    else:
        fmv_usd = round(max(ival_usd, intrinsic_floor), 2)

    # 5. Explicit 3-Tier List Prices (with 0% STR stale-comp bridge)
    markup_pct = _to_float(pol.get("negotiation_markup_pct"), 0.18)
    min_bump = _to_float(pol.get("negotiation_min_bump_usd"), 0.50)

    is_stale_zero_str_bridge = bool(
        stale_warning
        and (str_pct == 0.0)
        and active_count > 0
        and lowest_bin_usd is not None
        and lowest_bin_usd > fmv_usd * 1.30
    )

    if is_stale_zero_str_bridge and lowest_bin_usd is not None:
        sold_hi_eff = float(sold_high) if sold_high is not None else fmv_usd
        bridge_target = min(
            float(lowest_bin_usd) * 0.85,
            max(sold_hi_eff * 1.15, fmv_usd + 0.35 * (float(lowest_bin_usd) - fmv_usd)),
        )
        tier_b = round(max(fmv_usd + min_bump, min(bridge_target, float(lowest_bin_usd) - 0.05)), 2)
        tier_a = round(max(effective_floor, min(tier_b - 0.50, max(fmv_usd, sold_low or fmv_usd))), 2)
        tier_c = round(max(tier_b * 1.25, float(lowest_bin_usd) * 0.95), 2)
    else:
        raw_p35 = compute_weighted_percentile(sold_prices, 35.0, weights=sold_weights) if sold_prices else fmv_usd
        raw_p80 = compute_weighted_percentile(sold_prices, 80.0, weights=sold_weights) if sold_prices else round(fmv_usd * (1.0 + markup_pct), 2)
        undercut_cand = (float(lowest_bin_usd) - 0.05) if (active_count >= 3 and lowest_bin_usd is not None) else raw_p35
        tier_a = round(max(effective_floor, min(raw_p35, undercut_cand) if active_count >= 3 else raw_p35), 2)
        tier_b_base = max(raw_p80, round(fmv_usd * (1.0 + markup_pct), 2), round(fmv_usd + min_bump, 2), mp_floor)
        if active_count >= 3 and act_trim["active_p25"] is not None and active_median_usd is not None:
            if tier_b_base > float(act_trim["active_p25"]) * _to_float(am_cfg.get("overpriced_p25_multiplier"), 1.15):
                tier_b_base = min(tier_b_base, float(active_median_usd))
        tier_b = round(max(tier_b_base, tier_a, mp_floor), 2)
        tier_c = round(max(tier_b * 1.25, (sold_high or tier_b) * 1.18, active_median_usd or 0.0), 2)

    tier_a = round(max(tier_a, effective_floor), 2)
    tier_b = round(max(tier_b, tier_a, mp_floor), 2)
    tier_c = round(max(tier_c, tier_b), 2)

    recommended_list_prices = {
        "quick_liquidation_usd": tier_a,
        "market_clearing_bin_obo_usd": tier_b,
        "patient_breakout_ask_usd": tier_c,
    }

    # 6. Fees & Net Proceeds (Tiered eBay $0.30/$0.40 or CollX)
    ship_b = calculate_shipping_tier(tier_b, card=card, card_count=1, policy=pol)
    profit_a = calculate_bundle_and_net_profit(tier_a, card_count=1, platform=mp_key, card=card, policy=pol)
    profit_b = calculate_bundle_and_net_profit(tier_b, card_count=1, platform=mp_key, card=card, policy=pol)
    profit_c = calculate_bundle_and_net_profit(tier_c, card_count=1, platform=mp_key, card=card, policy=pol)

    ebay_fee_b = calculate_ebay_order_fee(
        tier_b + ship_b["shipping_cost_est"],
        fee_pct=_to_float(bf_cfg.get("ebay_fee_pct"), 0.1325),
        policy=pol,
    )

    fees_out = {
        "marketplace": mp_key,
        "fee_pct": ebay_fee_b["fee_pct"] if mp_key == "ebay" else _to_float(bf_cfg.get("collx_fee_pct"), 0.10),
        "fixed_order_fee": ebay_fee_b["fixed_fee"] if mp_key == "ebay" else _to_float(bf_cfg.get("fixed_order_fee"), 0.30),
        "total_platform_fee_tier_b": profit_b["platform_fee"],
        "supplies_cogs": profit_b["supplies_cost"],
        "shipping_tier": ship_b["shipping_tier"],
        "shipping_cost_est": ship_b["shipping_cost_est"],
        "net_pocket_profit_tier_a": profit_a["net_pocket_profit"],
        "net_pocket_profit_tier_b": profit_b["net_pocket_profit"],
        "net_pocket_profit_tier_c": profit_c["net_pocket_profit"],
    }

    # 7. Grade-Weighted EV + GYR Pop-Dilution
    dual_slab = compute_dual_pricing(
        sold_prices,
        comp_weights=sold_weights if sold_weights else None,
        card=card,
        marketplace=mp_key,
        fallback_market_value=fmv_usd,
        psa9_comps=psa9_comps,
        psa10_comps=psa10_comps,
        bgs95_comps=bgs95_comps,
        policy=pol,
    )
    grading = calculate_grading_ev_and_roi(
        fmv_usd,
        projected_psa9=dual_slab["projected_psa9"],
        projected_psa10=dual_slab["projected_psa10"],
        projected_bgs95=dual_slab["projected_bgs95"],
        card=card,
        psa10_pop=psa10_pop_in,
        total_pop=total_pop_in,
        gem_rate=gem_rate_in,
        grading_tiers_cache=grading_tiers_cache,
        policy=pol,
    )

    val_source = (
        f"✓ Verified Sold ({len(sold_prices)})"
        if sold_prices
        else (f"🧬 {fallback_tier}" if fallback_tier not in ("exact", "internal_ival") else "≈ Est. (IVal v2)")
    )

    canonical_csv = {
        "Raw_Price": fmv_usd,
        "Valuation_Source": val_source,
        "Min_Sale_Price": tier_a,
        "Rec_Sale_Price": tier_b,
        "PSA_9_Price": grading["PSA_9_Price"],
        "BGS_9_5_Price": grading["BGS_9_5_Price"],
        "PSA_10_Price": grading["PSA_10_Price"],
        "Est_Graded_PSA": grading["Est_Graded_PSA"],
        "Est_Graded_BGS": grading["Est_Graded_BGS"],
        "EV_PSA": grading["EV_PSA"],
        "EV_BGS": grading["EV_BGS"],
        "Best_Grader": grading["Best_Grader"],
        "Max_Net_Gain": grading["Max_Net_Gain"],
        "Recommended_Action": grading["Recommended_Action"],
    }

    return {
        "schema_version": 2,
        "ival_usd": ival_usd,
        "fmv_usd": fmv_usd,
        "internal_valuation": internal_val,
        "completed_sales_range": completed_sales_range,
        "current_listings_range": current_listings_range,
        "str_pct": str_pct,
        "liquidity_tier": liquidity_tier,
        "recommended_list_prices": recommended_list_prices,
        "stale_zero_str_bridge_applied": is_stale_zero_str_bridge,
        "effective_floor_usd": effective_floor,
        "intrinsic_tier": intrinsic_tier,
        "intrinsic_floor": intrinsic_floor,
        "fees": fees_out,
        "grading": grading,
        "gyr_ratio": grading["gyr_ratio"],
        "pop_dilution_risk": grading["pop_dilution_risk"],
        "fallback_tier": fallback_tier,
        "canonical_csv": canonical_csv,
        **canonical_csv,
    }


def compute_portfolio_balanced_floors(
    inventory_records: Sequence[Mapping[str, Any]],
    *,
    pricing_policy: Optional[Mapping[str, Any]] = None,
    pricing_strategy: Optional[Mapping[str, Any]] = None,
    marketplace: str = "ebay",
) -> dict[str, Any]:
    """
    Cross-subsidized Dynamic Portfolio-Balanced Floor:
      - Reads amortized COGS + overhead from `pricing_strategy` (`per_set_unit_cogs` / `computed_unit_cogs_and_overhead`).
      - Pools expected surplus profit from higher-value hits (`>= $5.00`, parallels, autos, serials, slabs)
        to offset amortized overhead on sub-`$1.00` raw base commons so commons clear at market/bundle floors
        (`$0.99` CollX / `$1.25` eBay / bundle min-order) instead of overpriced dead stock.
    """
    pol = pricing_policy if isinstance(pricing_policy, Mapping) else load_pricing_policy()
    dp_cfg = pol.get("dynamic_portfolio_floor", DEFAULT_PRICING_POLICY["dynamic_portfolio_floor"])
    bf_cfg = pol.get("bundles_and_fees", DEFAULT_PRICING_POLICY["bundles_and_fees"])
    supplies = bf_cfg.get("supplies_cogs", DEFAULT_PRICING_POLICY["bundles_and_fees"]["supplies_cogs"])
    mp_key = _clean_str(marketplace).lower() or "ebay"

    strat_root = pricing_strategy if isinstance(pricing_strategy, Mapping) else {}
    if isinstance(strat_root.get("pricing_strategy"), Mapping):
        strat_root = strat_root["pricing_strategy"]
    default_unit_cogs = max(_to_float(strat_root.get("computed_unit_cogs_and_overhead"), 0.25), 0.0)
    per_set_cogs = strat_root.get("per_set_unit_cogs") if isinstance(strat_root.get("per_set_unit_cogs"), Mapping) else {}

    hit_thresh = _to_float(dp_cfg.get("hit_threshold_usd"), 5.00)
    sub_dollar_thresh = _to_float(dp_cfg.get("sub_dollar_base_threshold_usd"), 1.00)
    pool_share = min(max(_to_float(dp_cfg.get("subsidy_pool_share_pct"), 0.60), 0.0), 1.0)
    base_floor_target = (
        _to_float(dp_cfg.get("base_marginal_floor_ebay"), 1.25)
        if mp_key == "ebay"
        else _to_float(dp_cfg.get("base_marginal_floor_collx"), 0.99)
    )

    fee_pct = _to_float(bf_cfg.get("ebay_fee_pct"), 0.1325) if mp_key == "ebay" else _to_float(bf_cfg.get("collx_fee_pct"), 0.10)
    if fee_pct > 1.0:
        fee_pct /= 100.0
    sleeve_toploader = _to_float(supplies.get("penny_sleeve"), 0.02) + _to_float(supplies.get("toploader"), 0.12)
    pwe_mailer = _to_float(supplies.get("pwe_envelope_and_label"), 0.12)
    single_supplies = round(sleeve_toploader + pwe_mailer, 2)

    for_sale_items: list[dict[str, Any]] = []
    for idx, rec in enumerate(inventory_records or ()):
        if not isinstance(rec, Mapping):
            continue
        status = _clean_str(rec.get("Status") or rec.get("status")).lower()
        hold_tag = _clean_str(rec.get("Hold_Tag") or rec.get("hold_tag")).lower()
        if status == "sold" or "personal collection" in hold_tag:
            continue
        sku = _get_card_field(rec, "SKU", "sku") or f"ROW_{idx}"
        set_name = _get_card_field(rec, "Set", "set")
        amort_cogs = round(max(_to_float(per_set_cogs.get(set_name), default_unit_cogs), 0.0), 2)

        ref_val = 0.0
        for vk in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price", "Suggested_List_Price"):
            cand_v = _to_float(rec.get(vk), 0.0)
            if cand_v > 0.0:
                ref_val = cand_v
                break
        if ref_val <= 0.0:
            ref_val = compute_calibrated_ival(rec, policy=pol)["ival_usd"]

        int_tier, int_floor = classify_card_intrinsic_floor(rec, policy=pol)
        is_hit = bool(
            ref_val >= hit_thresh
            or is_card_graded(rec)
            or int_tier in ("serial_numbered", "parallel")
            or _PARALLEL_HINT_RE.search(f"{_get_card_field(rec, 'Subset', 'Subset_Parallel')} {_get_card_field(rec, 'Attributes')}")
        )
        is_sub_dollar_base = bool((not is_hit) and ref_val < sub_dollar_thresh and int_tier == "base_common")

        fixed_f = _to_float(bf_cfg.get("ebay_fixed_fee_under_10"), 0.30) if mp_key == "ebay" else _to_float(bf_cfg.get("fixed_order_fee"), 0.30)
        unsub_be = round((amort_cogs + single_supplies + fixed_f) / max(1.0 - fee_pct, 0.10), 2)

        for_sale_items.append({
            "sku": sku,
            "ref_val": round(ref_val, 2),
            "amort_cogs": amort_cogs,
            "int_floor": int_floor,
            "is_hit": is_hit,
            "is_sub_dollar_base": is_sub_dollar_base,
            "unsub_be": unsub_be,
        })

    hit_surplus_pool = 0.0
    hit_count = 0
    sub_base_items: list[dict[str, Any]] = []
    other_profit = 0.0

    for item in for_sale_items:
        if item["is_hit"]:
            hit_count += 1
            sale_p = max(item["ref_val"], base_floor_target)
            prof = calculate_bundle_and_net_profit(sale_p, card_count=1, platform=mp_key, policy=pol)["net_pocket_profit"]
            net_after_cogs = round(prof - item["amort_cogs"], 2)
            if net_after_cogs > 0:
                hit_surplus_pool += net_after_cogs
            other_profit += net_after_cogs
        elif item["is_sub_dollar_base"]:
            sub_base_items.append(item)
        else:
            sale_p = max(item["ref_val"], base_floor_target)
            prof = calculate_bundle_and_net_profit(sale_p, card_count=1, platform=mp_key, policy=pol)["net_pocket_profit"]
            other_profit += round(prof - item["amort_cogs"], 2)

    hit_surplus_pool = round(hit_surplus_pool, 2)
    available_subsidy = round(hit_surplus_pool * pool_share, 2)
    remaining_subsidy = available_subsidy
    total_subsidy_applied = 0.0
    base_clearing_net = 0.0
    per_sku: dict[str, dict[str, Any]] = {}

    for item in for_sale_items:
        sku = item["sku"]
        if item["is_sub_dollar_base"]:
            needed_sub = round(max(item["unsub_be"] - base_floor_target, item["amort_cogs"]), 2)
            applied = round(min(needed_sub, remaining_subsidy), 2) if remaining_subsidy > 0 else 0.0
            remaining_subsidy = round(max(remaining_subsidy - applied, 0.0), 2)
            total_subsidy_applied = round(total_subsidy_applied + applied, 2)
            dyn_floor = round(max(item["int_floor"], base_floor_target if applied > 0 else min(item["unsub_be"], base_floor_target)), 2)
            # Base commons clear via 5-card bundle or $0.99/$1.25 market floor (shared order fixed fee + mailer)
            bundle_prof = calculate_bundle_and_net_profit(
                dyn_floor,
                card_count=5,
                platform=mp_key,
                policy=pol,
            )["net_pocket_profit"]
            per_card_bundle_net = round(bundle_prof / 5.0 - item["amort_cogs"], 2)
            base_clearing_net += per_card_bundle_net
            per_sku[sku] = {
                "dynamic_floor_usd": dyn_floor,
                "unsubsidized_breakeven_usd": item["unsub_be"],
                "subsidy_applied_usd": applied,
                "amortized_cogs_usd": item["amort_cogs"],
                "bundle_recommended": True,
                "role_bucket": "sub_dollar_base",
            }
        else:
            dyn_floor = round(max(item["int_floor"], base_floor_target if item["ref_val"] >= base_floor_target else item["int_floor"]), 2)
            per_sku[sku] = {
                "dynamic_floor_usd": dyn_floor,
                "unsubsidized_breakeven_usd": item["unsub_be"],
                "subsidy_applied_usd": 0.0,
                "amortized_cogs_usd": item["amort_cogs"],
                "bundle_recommended": False,
                "role_bucket": "hit" if item["is_hit"] else "mid_tier",
            }

    total_amortized_cogs = round(sum(it["amort_cogs"] for it in for_sale_items), 2)
    aggregate_net_profit = round(other_profit + base_clearing_net, 2)
    for_sale_count = len(for_sale_items)
    avg_profit = round(aggregate_net_profit / for_sale_count, 2) if for_sale_count > 0 else 0.0

    return {
        "per_sku": per_sku,
        "summary": {
            "marketplace": mp_key,
            "for_sale_count": for_sale_count,
            "hit_count": hit_count,
            "sub_dollar_base_count": len(sub_base_items),
            "total_amortized_cogs_usd": total_amortized_cogs,
            "hit_surplus_pool_usd": hit_surplus_pool,
            "available_subsidy_pool_usd": available_subsidy,
            "total_subsidy_applied_usd": total_subsidy_applied,
            "aggregate_projected_net_profit_usd": aggregate_net_profit,
            "projected_avg_profit_per_card_usd": avg_profit,
            "portfolio_breakeven_met": bool(aggregate_net_profit >= 0.0 and for_sale_count > 0),
        },
    }
