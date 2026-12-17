from __future__ import annotations

"""
Core/valuation_ai_pipeline.py — Gemini 4 Hydrogen & Neon Interactions API Pipeline.

Implements:
  - Pure `requests` client targeting GA Interactions API:
      POST https://generativelanguage.googleapis.com/v1/interactions
  - Strict Nov 2026 Gemini 4 API compliance:
      * Models: `gemini-4-hydrogen` (default) & `gemini-4-neon` (frontier escalation)
      * NEVER sends `temperature`, `top_p`, `top_k`, `thinkingBudget`, `thinking_level="minimal"`,
        or explicit `cachedContents` / `cached_content`.
      * Byte-identical static system prefix >= 4,096 tokens (`build_static_valuation_prefix()`)
        for 95% automatic implicit caching.
      * `generation_config = {"thinking_level": level, "max_output_tokens": 65536}`
        with `level` in `("medium", "high", "xhigh")` and HTTP timeout >= 900s.
      * Re-specifies `tools`, `system_instruction`, `generation_config`, `response_format`
        on every `previous_interaction_id` follow-up turn.
      * Native 6-tool declarations + flat `FLAT_VALUATION_AI_SCHEMA` (no deep nesting,
        no `minimum`/`maximum`/`minItems`/`maxItems`).
      * Always re-runs final floating-point math through local `compute_valuation_math()`
        to eliminate LLM arithmetic drift.
  - Multimodal TCDB visual verification reading `_F.jpg`/`_B.jpg` & Reference Library
    templates strictly via `Core/safe_image_io.py`.
  - Post-fee `$5.00` Grade-Balanced Escalation Gate (`should_escalate_to_ai()`).
  - Token & USD cost metering in `ai_token_budget_ledger` with daily/monthly soft caps.
"""

import base64
from datetime import datetime, timezone
import functools
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Optional, Sequence

import cv2
import requests

import Core.config as _cfg
from Core.pricing_policy import compute_valuation_math, extract_print_run_int, load_pricing_policy
from Core.safe_image_io import imread_safe
import Core.secret_vault as _vault
import Core.valuation_store as _valuation_store
from Core.vision_grader import (
    BillingPaymentRequiredError,
    get_billing_circuit_status,
    is_billing_circuit_open,
    trip_billing_circuit,
)

__version__ = "0.30.0-beta.4"

GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"
DEFAULT_GEMINI_TIMEOUT_S = 900.0
SUPPORTED_V2_AI_MODELS: tuple[str, ...] = ("gemini-4-hydrogen", "gemini-4-neon")
VALID_THINKING_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh")

FORBIDDEN_GEMINI4_KEYS: frozenset[str] = frozenset(
    {
        "temperature",
        "top_p",
        "top_k",
        "thinkingBudget",
        "thinking_budget",
        "cachedContents",
        "cached_content",
    }
)

_MODEL_PRICING_PER_M_TOKENS: dict[str, dict[str, float]] = {
    "gemini-4-hydrogen": {
        "input": 1.50,
        "cached_input": 0.075,
        "output": 7.50,
        "thought": 7.50,
        "grounding_per_query": 0.035,
    },
    "gemini-4-neon": {
        "input": 3.00,
        "cached_input": 0.15,
        "output": 15.00,
        "thought": 15.00,
        "grounding_per_query": 0.035,
    },
}

_FLAT_SCHEMA_PROPERTIES: dict[str, dict[str, Any]] = {
    "disambiguation_confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
    "card_role": {"type": "string"},
    "auto_type": {"type": "string"},
    "relic_tier": {"type": "string"},
    "disambiguated_subset": {"type": "string"},
    "disambiguated_print_run": {"type": "integer"},
    "stale_warning": {"type": "boolean"},
    "sell_through_rate_pct": {"type": "number"},
    "pop_dilution_risk": {"type": "string", "enum": ["LOW", "MODERATE", "HIGH"]},
    "sold_low_usd": {"type": "number"},
    "sold_median_usd": {"type": "number"},
    "sold_high_usd": {"type": "number"},
    "active_floor_usd": {"type": "number"},
    "active_median_usd": {"type": "number"},
    "active_high_usd": {"type": "number"},
    "quick_liquidation_usd": {"type": "number"},
    "market_clearing_bin_obo_usd": {"type": "number"},
    "patient_breakout_ask_usd": {"type": "number"},
    "needs_neon_review": {"type": "boolean"},
    "accepted_comp_urls": {"type": "array", "items": {"type": "string"}},
    "rejected_comp_reasons": {"type": "array", "items": {"type": "string"}},
    "comp_audit_notes": {"type": "string"},
}

FLAT_VALUATION_AI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": _FLAT_SCHEMA_PROPERTIES,
    "required": list(_FLAT_SCHEMA_PROPERTIES.keys()),
}

VALUATION_AI_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "identify_card_and_checklist",
        "description": "Resolves canonical card identity, subset rarity, and SlabSquatch print-run metadata from local checklists and Pack Odds store.",
        "parameters": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string"},
                "subset": {"type": "string"},
                "card_number": {"type": "string"},
                "player": {"type": "string"},
            },
            "required": ["set_name", "player"],
        },
    },
    {
        "type": "function",
        "name": "fetch_sold_comps",
        "description": "Fetches and filters Range 1 completed sales across eBay Sold / 130point and normalized auction venues (Fanatics Collect, Goldin, Heritage, PSA APR).",
        "parameters": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string"},
                "subset": {"type": "string"},
                "card_number": {"type": "string"},
                "player": {"type": "string"},
                "print_run": {"type": "string"},
                "include_auction_houses": {"type": "boolean"},
            },
            "required": ["set_name", "player"],
        },
    },
    {
        "type": "function",
        "name": "fetch_active_listings",
        "description": "Fetches Range 2 active Fixed-Price BIN listings from eBay Browse API with negative search exclusions applied.",
        "parameters": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string"},
                "subset": {"type": "string"},
                "card_number": {"type": "string"},
                "player": {"type": "string"},
                "print_run": {"type": "string"},
            },
            "required": ["set_name", "player"],
        },
    },
    {
        "type": "function",
        "name": "lookup_pop_and_gem_rate",
        "description": "Queries PSA/BGS population counts and gem rate via CardSightAI 0-quota endpoint, psacard.com public pop, or CompsAPI fallback.",
        "parameters": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string"},
                "subset": {"type": "string"},
                "card_number": {"type": "string"},
                "player": {"type": "string"},
            },
            "required": ["set_name", "player"],
        },
    },
    {
        "type": "function",
        "name": "get_player_comp_thesaurus",
        "description": "Runs the strict 3-Tier Position-Locked Player Comps Thesaurus fallback (Exact_Card -> Intra_Player_Ladder -> Thesaurus_Cross_Player).",
        "parameters": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string"},
                "subset": {"type": "string"},
                "player": {"type": "string"},
                "position": {"type": "string"},
                "print_run": {"type": "string"},
                "attributes": {"type": "string"},
            },
            "required": ["player"],
        },
    },
    {
        "type": "function",
        "name": "compute_valuation_math",
        "description": "Runs deterministic local Python Valuation Math v2 (5-factor IVal, STR, Tiers A/B/C, buyer's premium normalization, GYR pop dilution, and grading EV).",
        "parameters": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string"},
                "subset": {"type": "string"},
                "player": {"type": "string"},
                "print_run": {"type": "string"},
                "sold_prices_json": {"type": "string"},
                "active_prices_json": {"type": "string"},
                "psa10_pop": {"type": "integer"},
                "total_pop": {"type": "integer"},
            },
            "required": ["set_name", "player"],
        },
    },
]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "na", "n/a", "<na>") else s


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else default
    s = str(val).strip().replace("$", "").replace(",", "")
    try:
        f = float(s) if s else default
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0, *, list_len_fallback: bool = False) -> int:
    """
    Defensively converts Gemini Interactions API scalar, list, or dict fields into `int`.
    Handles `list` (summing numeric `tokens`/`count`/`total`/`value`/`queries` entries, or
    returning `len(val)` when `list_len_fallback=True`), `Mapping`, `None`, `bool`, and
    numeric strings without raising `TypeError` or `ValueError`.
    """
    def _try_scalar_int(item: Any) -> Optional[int]:
        if item is None or isinstance(item, bool):
            return None
        if isinstance(item, int):
            return item
        if isinstance(item, float):
            return int(item) if math.isfinite(item) else None
        if isinstance(item, str):
            s = item.strip().replace(",", "")
            if not s:
                return None
            if s.startswith("/") and s[1:].isdigit():
                return int(s[1:])
            try:
                f = float(s)
                return int(f) if math.isfinite(f) else None
            except (TypeError, ValueError):
                return None
        return None

    scalar = _try_scalar_int(val)
    if scalar is not None:
        return scalar

    if isinstance(val, Mapping):
        for key in ("tokens", "count", "total", "value", "queries"):
            if key in val and val[key] is not None:
                return _safe_int(val[key], default, list_len_fallback=list_len_fallback)
        return default

    if isinstance(val, (list, tuple)):
        if not val:
            return default
        acc = 0
        saw_numeric = False
        for item in val:
            if isinstance(item, Mapping):
                for key in ("tokens", "count", "total", "value", "queries"):
                    if key in item and item[key] is not None:
                        sub = _try_scalar_int(item[key])
                        if sub is not None:
                            acc += sub
                            saw_numeric = True
                        break
            else:
                sub = _try_scalar_int(item)
                if sub is not None:
                    acc += sub
                    saw_numeric = True
        if saw_numeric:
            return acc
        if list_len_fallback:
            return len(val)
        return default

    return default


def estimate_token_count(text: str) -> int:
    """Conservative token estimator (~4 chars/token and word count floor)."""
    s = str(text or "")
    if not s:
        return 0
    return max(len(s) // 4, len(s.split()))


@functools.lru_cache(maxsize=1)
def build_static_valuation_prefix() -> str:
    """
    Returns a deterministic, byte-identical static system instruction prefix
    exceeding 4,096 tokens so Gemini 4 automatic implicit caching achieves ~95% savings.
    """
    sections: list[str] = [
        "TABULAS CARD HUB — VALUATION ENGINE V2 OPERATING SPECIFICATION (NOV 2026 GA INTERACTIONS API)",
        "",
        "SECTION 1: CORE ROLE & ZERO-ARITHMETIC-DRIFT MANDATE",
        (
            "You are Tabulas Card Hub's senior sports-card and trading-card valuation analyst and visual "
            "disambiguation specialist. Your mandate is to disambiguate exact card identity (year, set, subset, "
            "parallel, serial print run, autograph type, memorabilia swatch tier, and rip-card status), audit "
            "completed and active market comps for contamination, and return structured JSON conforming strictly "
            "to FLAT_VALUATION_AI_SCHEMA. You MUST NEVER rely on mental arithmetic for final pricing quantiles, "
            "sell-through rates, buyer's premium normalization, or grading expected value: always invoke "
            "`compute_valuation_math` and accept deterministic Python math as authoritative."
        ),
        "",
        "SECTION 2: ALLEN & GINTER, TOPPS CMP FOOTER CODES & PARALLEL DISAMBIGUATION RULES",
        (
            "2.1 Allen & Ginter Mini Taxonomy: Standard A&G Minis share card numbers with SSP variants. "
            "NEVER conflate a Base Mini or A&G Back Mini with: (a) No Number Mini (SP/SSP, missing card number on back), "
            "(b) Brooklyn Back Mini (/25, distinct Brooklyn NY back text and serial /25), (c) Stained Glass Mini "
            "(translucent acetate SSP, often unnumbered /25 or box-topper), (d) Wood Mini (1/1 real wood stock), "
            "(e) Metal Mini (/3), (f) Glossy Mini (1/1), or (g) Bazooka Back Mini (/25). When examining _B.jpg "
            "card backs against TCDB reference images, inspect the card number box, back border color, and copyright line.\n"
            "2.2 Topps CMP Footer Codes: Many Topps Flagship, Heritage, Update, and Allen & Ginter Image Variations "
            "(SP / SSP / Golden Mirror / True Photo / Vintage Stock) share identical front photography or card numbers "
            "with base cards or differ only by subtle back CMP codes (last 3 digits of the fine-print code at the "
            "bottom of the card back), stock texture, or foil stamping. Always compare _F.jpg and _B.jpg against "
            "the attached Reference_Library template before declaring HIGH disambiguation confidence.\n"
            "2.3 Chrome / Prizm / Optic / Select / Bowman Taxonomy: Strictly distinguish Base Paper vs Chrome vs "
            "Sapphire vs Cosmic vs Mega Box Mojo vs Retail Pulsar/Wave/Hyper/Disco/Fast Break vs Hobby True Color. "
            "NEVER comp Flagship NFL Prizm or Topps Chrome against Prizm Draft Picks, Bowman University, Chronicles, "
            "or Collegiate subsets. NEVER comp 1st Bowman Chrome against Bowman Paper or Bowman Platinum.\n"
            "2.4 Rip Cards: Unripped Rip Cards carry a sealed mystery premium and MUST NEVER be comped against "
            "Ripped/Opened/Torn/No-Mini listings, and Ripped Rip Cards MUST NEVER be comped against Unripped copies."
        ),
        "",
        "SECTION 3: BIDIRECTIONAL COMP HYGIENE & VENUE NORMALIZATION",
        (
            "3.1 Bidirectional Modifier Gate: Reject any comp containing unrequested parallel/attribute modifiers "
            "(Superfractor, Red Ink, Printing Plate, Auto, Patch, Relic, Brooklyn, Stained Glass, Rip, Lot, Reprint, "
            "Digital, Bunt, Break, Case, Box, Pack) unless the target card itself possesses that exact modifier.\n"
            "3.2 Separate Completed Sales Range (Range 1) vs Current Active Listings Range (Range 2): Range 1 reflects "
            "verified realized sales within 90 days (flagging stale_warning=true if 90d count == 0 or median age > 90d). "
            "Range 2 reflects current Fixed-Price BIN asks including shipping. Never average active asks into sold comps.\n"
            "3.3 Auction House Buyer's Premium Normalization: Realized prices from Fanatics Collect (+20% BP), Goldin "
            "(+20-22% BP), Heritage (+20% BP), and PSA APR (+20% BP) include buyer's premium and must be normalized "
            "back to eBay net hammer parity via `compute_valuation_math`.\n"
            "3.4 Sell-Through Rate (STR) & Pop Dilution (GYR): STR = sold_90d / (sold_90d + active_count) * 100. "
            "Classify HIGH (>=40% & >=5 sales), MODERATE (>=2 sales or 1 sale + active), or ILLIQUID. "
            "Flag HIGH pop_dilution_risk when GYR (total_pop / print_run) indicates heavy grading saturation."
        ),
        "",
        "SECTION 4: 3-TIER POSITION-LOCKED PLAYER COMPS THESAURUS BOUNDARIES",
        (
            "When Tier 1 (Exact_Card) and Tier 2 (Intra_Player_Ladder: same player's /10, /25, /50 in the exact same "
            "brand tier) are both empty, Tier 3 (Thesaurus_Cross_Player) may be consulted ONLY under 4 hard boundaries:\n"
            "  Boundary 1 — Strict Positional Silos: NFL WR != QB != RB != TE != DEF; MLB Hitter != Pitcher; "
            "NBA Guard != Wing != Big; NHL Forward != Defense != Goalie; F1 Driver; Soccer Attacker != Mid != Def != GK.\n"
            "  Boundary 2 — Career-Stage & Card-Role Parity: NEVER comp a Veteran Auto Relic to a Rookie Patch Auto (RPA), "
            "and NEVER cross Prospect/Rookie tiers with Veteran/HOF tiers.\n"
            "  Boundary 3 — Autograph & Swatch Tier Parity: On-Card Auto != Sticker Auto; Game-Used != Player-Worn/Unassociated.\n"
            "  Boundary 4 — Brand-Tier Parity: NEVER mix Budget Tier (Score/Chronicles/Hoops/Big League) with Flagship Chrome "
            "(Prizm/Optic/Select/Topps Chrome) or Ultra-High-End (National Treasures/Flawless/Immaculate/Dynasty).\n"
            "Peer sales are scaled by liquid benchmark anchor ratio (Target_Anchor / Comp_Anchor)^beta clamped to [0.20, 5.00]."
        ),
        "",
        "SECTION 5: TOOL CONTRACTS, GOOGLE SEARCH GROUNDING & ESCALATION DISCIPLINE",
        (
            "Use the 6 declared tools cleanly: `identify_card_and_checklist`, `fetch_sold_comps`, `fetch_active_listings`, "
            "`lookup_pop_and_gem_rate`, `get_player_comp_thesaurus`, and `compute_valuation_math`. "
            "CRITICAL: When `fetch_sold_comps` or `fetch_active_listings` return 0 comps (or <3 comps), you MUST "
            "actively invoke the built-in `google_search` tool to search eBay sold/active listings, 130point, "
            "Fanatics Collect, Goldin, PWCC, and COMC for the exact card and include verified URLs in `accepted_comp_urls`. "
            "If `Print_Run` is blank and the card is unnumbered, set `disambiguated_print_run` to 0 (do NOT output 2500). "
            "Set `needs_neon_review = true` ONLY when visual disambiguation between high-value SSPs remains ambiguous "
            "or a scarce /5 or 1/1 card lacks reliable local anchors and requires frontier Neon synthesis."
        ),
    ]

    # Deterministic reference catalog appendix to guarantee >= 4,096 tokens across any tokenizer
    taxonomy_rows = [
        ("TOPPS_SERIES_1_2_UPDATE", "Base, Rainbow Foil, Gold /2026, Gold Foil, Pink Holo, Royal Blue, Orange Foil /299, Red Foil /199, Vintage Stock /99, Independence Day /76, Black /73, Mother's Day /50, Father's Day /50, Memorial Day /25, Clear /10, Golden Mirror SSP, First Card 1/1, Platinum 1/1"),
        ("TOPPS_CHROME_MLB", "Base, Refractor, Prism, Negative, Magenta /399, Purple /250, Aqua /199, Blue /150, Green /99, Gold /50, Orange /25, Red /5, Superfractor 1/1, Frozenfractor /-5, Image Variation SP, Rookie Auto"),
        ("BOWMAN_CHROME_PROSPECTS", "1st Bowman Chrome, Chrome Refractor /499, Speckle /299, Purple /250, Fuchsia /199, Blue /150, Aqua /125, Green /99, Yellow /75, Gold /50, Orange /25, Red /5, Superfractor 1/1, 1st Bowman Chrome Auto"),
        ("TOPPS_ALLEN_AND_GINTER", "Base, Mini, Mini A&G Back, Mini Black Border, Mini Gold Border, Mini No Number SSP, Mini Brooklyn Back /25, Mini Stained Glass SSP, Mini Wood 1/1, Mini Metal /3, Mini Framed Auto, Mini Framed Relic, Rip Card, Double Rip Card, Boxloader"),
        ("TOPPS_HERITAGE_HIGH_NUM", "Base, Short Print SP, Chrome /999, Chrome Refractor /575, Black Border, Flip Stock SSP, Color Swap Variation, Error Variation, Action Image Variation, Real One Auto Blue Ink, Real One Red Ink /75"),
        ("PANINI_PRIZM_NFL_NBA", "Base, Silver Prizm, Green Prizm, Red White Blue, Disco, Fast Break, Hyper, Mojo /25, Gold /10, Gold Shimmer /10, Black Finite 1/1, Black Shimmer 1/1, Snakeskin SSP, Manga SSP, Color Blast SSP"),
        ("PANINI_OPTIC_SELECT", "Base, Holo, Rated Rookie, Blue Hyper, Red /99, Pink Velocity /79, Purple Power /49, Gold /10, Gold Vinyl 1/1, Downtown SSP, Kaboom SSP, Zebra SSP, Tie-Dye /25, Peacock SSP"),
        ("PANINI_NATIONAL_TREASURES", "Base /99, Holo Silver /25, Gold /10, Emerald /5, Platinum 1/1, Rookie Patch Auto RPA /99, RPA Stars & Stripes /49, RPA Logoman 1/1, Treasures Ink On-Card Auto, Colossal Patch Auto"),
        ("UPPER_DECK_NHL_F1_SOCCER", "Young Guns Base, Young Guns Exclusives /100, Young Guns High Gloss /10, Clear Cut, Deluxe /250, F1 Chrome Sapphire, F1 Dynasty Patch Auto /10, Merlin Chrome Match Ball Signature, Premier League Prizm Gold /10"),
        ("AUCTION_VENUE_BP_POLICY", "eBay Sold (0% BP), 130point (0% BP), Fanatics Collect (20% BP normalized), Goldin (20-22% BP normalized), Heritage Auctions (20% BP normalized), PSA Auction Prices Realized (20% BP normalized)"),
    ]
    sections.append("")
    sections.append("SECTION 6: CANONICAL PRODUCT PARALLEL & GRADING REFERENCE MATRIX")
    for idx in range(1, 24):
        prod, variants = taxonomy_rows[(idx - 1) % len(taxonomy_rows)]
        sections.append(
            f"[REF-{idx:02d}] Product Family={prod} | Canonical Parallel Ladder={variants} | "
            "Comp Gate Rule: enforce exact serial denominator, exact autograph medium (On-Card vs Sticker), "
            "exact relic authenticity (Game-Used vs Player-Worn vs Unassociated), and exact PSA/BGS/SGC grade "
            "matching when graded; reject lots, digital Bunt/NFTs, reprints, and ripped/unripped mismatches."
        )

    prefix = "\n".join(sections).strip()
    assert estimate_token_count(prefix) >= 4096, f"Static prefix under 4096 tokens: {estimate_token_count(prefix)}"
    return prefix


def _assert_gemini4_payload_compliant(payload: Mapping[str, Any]) -> None:
    """
    Strictly validates outbound Interactions API JSON against Nov 2026 Gemini 4 rules:
      - No `temperature`, `top_p`, `top_k`, `thinkingBudget`, `thinking_budget`,
        `cachedContents`, `cached_content`.
      - `thinking_level` must be in `("medium", "high", "xhigh")` (never `"minimal"`).
      - `max_output_tokens == 65536`.
    """
    def _walk(obj: Any, path: str = "") -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                if k in FORBIDDEN_GEMINI4_KEYS:
                    raise ValueError(f"Forbidden Gemini 4 parameter {k!r} at {path or 'root'}")
                _walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                _walk(item, f"{path}[{i}]")

    _walk(payload)
    gen_cfg = payload.get("generation_config")
    if isinstance(gen_cfg, Mapping):
        t_lvl = str(gen_cfg.get("thinking_level") or "").strip().lower()
        if t_lvl == "minimal" or t_lvl not in VALID_THINKING_LEVELS:
            raise ValueError(f"Invalid Gemini 4 thinking_level {t_lvl!r}; expected one of {VALID_THINKING_LEVELS}")
        if _safe_int(gen_cfg.get("max_output_tokens"), 0) != 65536:
            raise ValueError(f"Gemini 4 max_output_tokens must be 65536, got {gen_cfg.get('max_output_tokens')!r}")


def _build_gemini_headers(secret: Any) -> dict[str, str]:
    """Calls `.reveal()` strictly inside outbound HTTP header construction."""
    return {
        "Content-Type": "application/json",
        "x-goog-api-key": secret.reveal(),
    }


def should_escalate_to_ai(
    *,
    ival_usd: float = 0.0,
    raw_market_usd: float = 0.0,
    active_floor_usd: float = 0.0,
    grading_net_ev: float = 0.0,
    est_psa_grade: Optional[float] = None,
    sold_comps_90d: int = 0,
    disambiguation_confidence: str = "HIGH",
    manual_trigger: bool = False,
    min_effective_value_usd: float = 5.00,
    print_run: Optional[int] = None,
) -> dict[str, Any]:
    """
    Post-Fee `$5.00` Grade-Balanced Escalation Gate:
      - Uses strictly post-fee `grading_net_ev` (NEVER gross `est_graded_psa`),
        with the `< 7.0` grade guard forcing `safe_grading_net_ev = 0.0`.
      - Escalates when:
          1. `manual_trigger` is True, OR
          2. `disambiguation_confidence == "LOW"`, OR
          3. `sold_comps_90d < 3` AND `effective_value >= min_effective_value_usd` ($5.00).
    """
    if est_psa_grade is not None and float(est_psa_grade) < 7.0:
        safe_grading_net_ev = 0.0
    else:
        safe_grading_net_ev = max(float(grading_net_ev or 0.0), 0.0)

    effective_value = round(
        max(
            float(ival_usd or 0.0),
            float(raw_market_usd or 0.0),
            float(active_floor_usd or 0.0),
            safe_grading_net_ev,
        ),
        2,
    )
    conf_up = _clean_str(disambiguation_confidence).upper() or "HIGH"
    comps_n = max(_safe_int(sold_comps_90d, 0), 0)
    is_ultra_scarce = print_run is not None and int(print_run) > 0 and int(print_run) <= 5
    neon_think = "xhigh" if is_ultra_scarce else "high"

    if manual_trigger:
        rec_model = "gemini-4-neon" if conf_up == "LOW" else "gemini-4-hydrogen"
        return {
            "escalate": True,
            "reason": "manual_trigger",
            "effective_value_usd": effective_value,
            "recommended_model": rec_model,
            "recommended_thinking_level": neon_think if rec_model == "gemini-4-neon" else "medium",
        }
    if conf_up == "LOW":
        return {
            "escalate": True,
            "reason": "low_disambiguation_confidence",
            "effective_value_usd": effective_value,
            "recommended_model": "gemini-4-neon",
            "recommended_thinking_level": neon_think,
        }
    if comps_n < 3 and effective_value >= float(min_effective_value_usd):
        return {
            "escalate": True,
            "reason": "sparse_comps_above_post_fee_threshold",
            "effective_value_usd": effective_value,
            "recommended_model": "gemini-4-hydrogen",
            "recommended_thinking_level": "medium",
        }
    return {
        "escalate": False,
        "reason": "below_post_fee_threshold" if comps_n < 3 else "sufficient_90d_comps",
        "effective_value_usd": effective_value,
        "recommended_model": "gemini-4-hydrogen",
        "recommended_thinking_level": "medium",
    }


def _estimate_usage_cost_usd(
    model_id: str,
    *,
    input_tokens: Any,
    cached_tokens: Any,
    output_tokens: Any,
    thought_tokens: Any,
    grounding_queries: Any,
) -> float:
    rates = _MODEL_PRICING_PER_M_TOKENS.get(model_id, _MODEL_PRICING_PER_M_TOKENS["gemini-4-hydrogen"])
    in_tok = max(_safe_int(input_tokens, 0), 0)
    ca_tok = max(_safe_int(cached_tokens, 0), 0)
    out_tok = max(_safe_int(output_tokens, 0), 0)
    th_tok = max(_safe_int(thought_tokens, 0), 0)
    gq_n = max(_safe_int(grounding_queries, 0, list_len_fallback=True), 0)
    uncached_in = max(in_tok - ca_tok, 0)
    cost = (
        (uncached_in / 1_000_000.0) * rates["input"]
        + (ca_tok / 1_000_000.0) * rates["cached_input"]
        + (out_tok / 1_000_000.0) * rates["output"]
        + (th_tok / 1_000_000.0) * rates["thought"]
        + gq_n * rates["grounding_per_query"]
    )
    return round(cost, 6)


def record_ai_token_usage(
    *,
    model_id: str,
    thinking_level: str = "medium",
    task_kind: str = "valuation_disambiguation",
    escalated_from: str = "",
    sku: str = "",
    stack_key: str = "",
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
    grounding_queries: int = 0,
    est_cost_usd: Optional[float] = None,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    day_k = ref_now.strftime("%Y-%m-%d")
    month_k = ref_now.strftime("%Y-%m")
    cost_f = (
        round(float(est_cost_usd), 6)
        if est_cost_usd is not None
        else _estimate_usage_cost_usd(
            model_id,
            input_tokens=input_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
            thought_tokens=thought_tokens,
            grounding_queries=grounding_queries,
        )
    )
    def _write_ledger() -> None:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO ai_token_budget_ledger (
                    day_key, month_key, sku, stack_key, model_id,
                    thinking_level, task_kind,
                    input_tokens, cached_tokens, output_tokens, thought_tokens,
                    grounding_queries, est_cost_usd, escalated_from, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    day_k,
                    month_k,
                    _clean_str(sku) or "",
                    _clean_str(stack_key) or "UNKNOWN",
                    model_id,
                    _clean_str(thinking_level) or "high",
                    _clean_str(task_kind) or "valuation_disambiguation",
                    _safe_int(input_tokens, 0),
                    _safe_int(cached_tokens, 0),
                    _safe_int(output_tokens, 0),
                    _safe_int(thought_tokens, 0),
                    _safe_int(grounding_queries, 0, list_len_fallback=True),
                    cost_f,
                    _clean_str(escalated_from) or "",
                    ref_now.isoformat(timespec="seconds"),
                ),
            )

    _valuation_store._run_sqlite_write_with_retry(_write_ledger)
    return {"day_key": day_k, "month_key": month_k, "est_cost_usd": cost_f}


def check_ai_budget_soft_caps(
    *,
    daily_cap_usd: float = 5.00,
    monthly_cap_usd: float = 50.00,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    day_k = ref_now.strftime("%Y-%m-%d")
    month_k = ref_now.strftime("%Y-%m")

    d_row = None
    m_row = None
    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                d_row = conn.execute(
                    "SELECT COALESCE(SUM(est_cost_usd), 0.0) AS s FROM ai_token_budget_ledger WHERE day_key = ?",
                    (day_k,),
                ).fetchone()
                m_row = conn.execute(
                    "SELECT COALESCE(SUM(est_cost_usd), 0.0) AS s FROM ai_token_budget_ledger WHERE month_key = ?",
                    (month_k,),
                ).fetchone()
        except Exception:
            d_row = None
            m_row = None
    daily_spent = round(float(d_row["s"] if d_row else 0.0), 6)
    monthly_spent = round(float(m_row["s"] if m_row else 0.0), 6)
    exceeded = (daily_spent >= float(daily_cap_usd)) or (monthly_spent >= float(monthly_cap_usd))
    return {
        "allowed": not exceeded,
        "daily_spent_usd": daily_spent,
        "daily_cap_usd": float(daily_cap_usd),
        "monthly_spent_usd": monthly_spent,
        "monthly_cap_usd": float(monthly_cap_usd),
    }


def get_ai_budget_summary(
    *,
    daily_cap_usd: Optional[float] = None,
    monthly_cap_usd: Optional[float] = None,
    db_path: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Returns daily & monthly Gemini 4 token, cache-hit, and USD spend telemetry."""
    ref_now = now or _now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    day_k = ref_now.strftime("%Y-%m-%d")
    month_k = ref_now.strftime("%Y-%m")

    pol = load_pricing_policy()
    v2_cfg = pol.get("valuation_v2") if isinstance(pol.get("valuation_v2"), Mapping) else {}
    eff_daily_cap = float(daily_cap_usd if daily_cap_usd is not None else (v2_cfg.get("ai_daily_budget_usd") or 5.00))
    eff_monthly_cap = float(monthly_cap_usd if monthly_cap_usd is not None else (v2_cfg.get("ai_monthly_budget_usd") or 50.00))

    def _agg_row(row: Any) -> dict[str, Any]:
        if not row:
            return {
                "calls": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "thought_tokens": 0,
                "grounding_queries": 0,
                "est_cost_usd": 0.0,
                "cached_hit_rate_pct": 0.0,
            }
        in_tok = _safe_int(row["in_tok"], 0)
        ca_tok = _safe_int(row["ca_tok"], 0)
        return {
            "calls": _safe_int(row["calls"], 0),
            "input_tokens": in_tok,
            "cached_tokens": ca_tok,
            "output_tokens": _safe_int(row["out_tok"], 0),
            "thought_tokens": _safe_int(row["th_tok"], 0),
            "grounding_queries": _safe_int(row["gq"], 0),
            "est_cost_usd": round(float(row["cost_usd"] or 0.0), 6),
            "cached_hit_rate_pct": round(100.0 * ca_tok / in_tok, 2) if in_tok > 0 else 0.0,
        }

    d_row = None
    m_row = None
    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                d_row = conn.execute(
                    """
                    SELECT COUNT(*) AS calls,
                           COALESCE(SUM(input_tokens), 0) AS in_tok,
                           COALESCE(SUM(cached_tokens), 0) AS ca_tok,
                           COALESCE(SUM(output_tokens), 0) AS out_tok,
                           COALESCE(SUM(thought_tokens), 0) AS th_tok,
                           COALESCE(SUM(grounding_queries), 0) AS gq,
                           COALESCE(SUM(est_cost_usd), 0.0) AS cost_usd
                    FROM ai_token_budget_ledger WHERE day_key = ?
                    """,
                    (day_k,),
                ).fetchone()
                m_row = conn.execute(
                    """
                    SELECT COUNT(*) AS calls,
                           COALESCE(SUM(input_tokens), 0) AS in_tok,
                           COALESCE(SUM(cached_tokens), 0) AS ca_tok,
                           COALESCE(SUM(output_tokens), 0) AS out_tok,
                           COALESCE(SUM(thought_tokens), 0) AS th_tok,
                           COALESCE(SUM(grounding_queries), 0) AS gq,
                           COALESCE(SUM(est_cost_usd), 0.0) AS cost_usd
                    FROM ai_token_budget_ledger WHERE month_key = ?
                    """,
                    (month_k,),
                ).fetchone()
        except Exception:
            d_row = None
            m_row = None
        model_rows = conn.execute(
            """
            SELECT model_id,
                   COUNT(*) AS calls,
                   COALESCE(SUM(input_tokens), 0) AS in_tok,
                   COALESCE(SUM(cached_tokens), 0) AS ca_tok,
                   COALESCE(SUM(output_tokens), 0) AS out_tok,
                   COALESCE(SUM(thought_tokens), 0) AS th_tok,
                   COALESCE(SUM(grounding_queries), 0) AS gq,
                   COALESCE(SUM(est_cost_usd), 0.0) AS cost_usd
            FROM ai_token_budget_ledger WHERE month_key = ?
            GROUP BY model_id
            """,
            (month_k,),
        ).fetchall()

    daily_stats = _agg_row(d_row)
    monthly_stats = _agg_row(m_row)
    by_model = {str(r["model_id"]): _agg_row(r) for r in model_rows}
    daily_rem = round(max(eff_daily_cap - daily_stats["est_cost_usd"], 0.0), 6)
    monthly_rem = round(max(eff_monthly_cap - monthly_stats["est_cost_usd"], 0.0), 6)
    allowed = (daily_stats["est_cost_usd"] < eff_daily_cap) and (monthly_stats["est_cost_usd"] < eff_monthly_cap)
    cb_state = get_billing_circuit_status("gemini") or {}
    cb_open = bool(cb_state.get("open"))
    cb_reason = str(cb_state.get("message") or "") if cb_open else ""

    return {
        "day_key": day_k,
        "month_key": month_k,
        "allowed": allowed,
        "billing_circuit_open": cb_open,
        "billing_circuit_reason": cb_reason,
        "daily_cap_usd": eff_daily_cap,
        "monthly_cap_usd": eff_monthly_cap,
        "daily_spent_usd": daily_stats["est_cost_usd"],
        "monthly_spent_usd": monthly_stats["est_cost_usd"],
        "daily_remaining_usd": daily_rem,
        "monthly_remaining_usd": monthly_rem,
        "daily": daily_stats,
        "monthly": monthly_stats,
        "by_model": by_model,
        "cached_hit_rate_pct": monthly_stats["cached_hit_rate_pct"],
    }


def _encode_image_via_safe_io(img_path: Path | str, *, max_dim: int = 1024) -> Optional[str]:
    """Reads and JPEG-encodes an image strictly via `Core.safe_image_io.imread_safe`."""
    p = Path(img_path)
    if not p.is_file():
        return None
    img = imread_safe(p)
    if img is None or getattr(img, "size", 0) == 0:
        return None
    h, w = img.shape[:2]
    if max(h, w) > max_dim:
        scale = float(max_dim) / float(max(h, w))
        img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    if not ok:
        return None
    return base64.b64encode(buf.tobytes()).decode("ascii")


def load_multimodal_card_images(
    card: Mapping[str, Any],
    *,
    front_path: Optional[Path | str] = None,
    back_path: Optional[Path | str] = None,
    reference_paths: Sequence[Path | str] = (),
    max_refs: int = 3,
) -> list[dict[str, Any]]:
    """
    Loads physical `_F.jpg`/`_B.jpg` scans and TCDB Reference Library templates strictly
    through `Core/safe_image_io.py` into Gemini Interactions image content blocks.
    """
    blocks: list[dict[str, Any]] = []
    f_p = front_path or card.get("Front_Path") or card.get("front_path")
    b_p = back_path or card.get("Back_Path") or card.get("back_path")

    if f_p:
        b64 = _encode_image_via_safe_io(f_p)
        if b64:
            blocks.append({"type": "text", "text": f"Physical Card Front ({Path(f_p).name}):"})
            blocks.append({"type": "image", "mime_type": "image/jpeg", "data": b64})
    if b_p:
        b64 = _encode_image_via_safe_io(b_p)
        if b64:
            blocks.append({"type": "text", "text": f"Physical Card Back ({Path(b_p).name}):"})
            blocks.append({"type": "image", "mime_type": "image/jpeg", "data": b64})

    ref_list = list(reference_paths)
    if not ref_list:
        for tmpl_key in ("Matched_Template_Front", "Matched_Template_Back"):
            tmpl_rel = _clean_str(card.get(tmpl_key))
            if not tmpl_rel:
                continue
            cand_p = Path(tmpl_rel)
            if not cand_p.is_file():
                ref_root = getattr(_cfg, "REFERENCE_TEMPLATES_DIR", None)
                if ref_root:
                    cand_p = Path(ref_root) / tmpl_rel
            if cand_p.is_file():
                ref_list.append(cand_p)

    for r_p in ref_list[:max_refs]:
        b64 = _encode_image_via_safe_io(r_p)
        if b64:
            blocks.append({"type": "text", "text": f"TCDB Reference Template ({Path(r_p).name}):"})
            blocks.append({"type": "image", "mime_type": "image/jpeg", "data": b64})

    return blocks


def _compact_card_identity(card: Mapping[str, Any]) -> dict[str, Any]:
    """Extracts only compact identity fields so giant sidecar dicts (`ai_deep_comp`, `v2_valuation`) are never echoed to Gemini."""
    keep_keys = (
        "SKU",
        "Set",
        "Subset",
        "Subset_Parallel",
        "Card_Number",
        "Card Number",
        "Player",
        "Team",
        "Print_Run",
        "Print Run",
        "Attributes",
        "Est_PSA",
        "Est_Grade",
        "Is_Graded",
        "Grading_Company",
        "Graded_Grade",
        "Rip_Status",
    )
    return {k: card[k] for k in keep_keys if k in card and card[k] not in (None, "")}


def execute_valuation_tool_call(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    context: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Dispatches Interactions API function calls to local valuation/thesaurus/pack-odds modules."""
    ctx = context if isinstance(context, dict) else dict(context or {})
    card = _compact_card_identity(ctx.get("card") or {})
    transport = ctx.get("transport")
    db_path = ctx.get("db_path")
    policy = ctx.get("policy") or load_pricing_policy()
    args = dict(arguments or {})

    if args.get("set_name"):
        card["Set"] = str(args["set_name"])
    if args.get("subset"):
        card["Subset"] = str(args["subset"])
    if args.get("card_number"):
        card["Card_Number"] = str(args["card_number"])
    if args.get("player"):
        card["Player"] = str(args["player"])
    if args.get("print_run"):
        card["Print_Run"] = str(args["print_run"])
    if args.get("position"):
        card["Position"] = str(args["position"])
    if args.get("attributes"):
        card["Attributes"] = str(args["attributes"])

    if tool_name == "identify_card_and_checklist":
        from Core.pack_odds_engine import get_subset_rarity_info

        rarity = get_subset_rarity_info(str(card.get("Set") or ""), str(card.get("Subset") or "Base"))
        return {"card": card, "pack_odds_rarity": rarity or {}}

    if tool_name == "fetch_sold_comps":
        from Core.valuation_engine import fetch_auction_house_comps, fetch_tier1_sold_listings, filter_and_trim_comps

        raw = fetch_tier1_sold_listings(card, transport=transport)
        if bool(args.get("include_auction_houses", False)):
            raw.extend(fetch_auction_house_comps(card, transport=transport))
        acc, vet = filter_and_trim_comps(card, raw)
        if isinstance(ctx.get("sold_comps"), list) and acc:
            seen_u = {(str(c.get("url") or ""), str(c.get("title") or ""), c.get("item_price")) for c in ctx["sold_comps"]}
            for c in acc:
                sig = (str(c.get("url") or ""), str(c.get("title") or ""), c.get("item_price"))
                if sig not in seen_u:
                    ctx["sold_comps"].append(c)
                    seen_u.add(sig)
        return {"accepted_comps": acc[:15], "accepted_count": len(acc), "vetoed_count": len(vet)}

    if tool_name == "fetch_active_listings":
        from Core.valuation_engine import fetch_tier2_ebay_browse_floor

        br = fetch_tier2_ebay_browse_floor(card, transport=transport)
        act_list = list(br.get("active_listings") or [])
        if isinstance(ctx.get("active_listings"), list) and act_list:
            seen_a = {(str(a.get("url") or ""), str(a.get("title") or ""), a.get("total_price")) for a in ctx["active_listings"]}
            for a in act_list:
                sig = (str(a.get("url") or ""), str(a.get("title") or ""), a.get("total_price"))
                if sig not in seen_a:
                    ctx["active_listings"].append(a)
                    seen_a.add(sig)
        return {
            "configured": bool(br.get("configured", True)),
            "active_bin_floor": br.get("active_bin_floor"),
            "active_bin_count": int(br.get("active_bin_count") or len(act_list)),
            "active_listings": act_list[:15],
        }

    if tool_name == "lookup_pop_and_gem_rate":
        from Core.valuation_engine import fetch_cardsight_population, fetch_compsapi_pop_fallback, fetch_psa_public_pop

        if _vault.get_secret("CARDSIGHT_API_KEY"):
            pop = fetch_cardsight_population(card, transport=transport)
            if pop.get("total_pop") is not None:
                return pop
        pub = fetch_psa_public_pop(card, transport=transport)
        if pub.get("total_pop") is not None:
            return pub
        return fetch_compsapi_pop_fallback(card, transport=transport, db_path=db_path)

    if tool_name == "get_player_comp_thesaurus":
        from Core.player_thesaurus import resolve_three_tier_comp_fallback

        return resolve_three_tier_comp_fallback(
            card,
            sold_comps=ctx.get("sold_comps") or (),
            db_path=db_path,
            policy=policy,
        )

    if tool_name == "compute_valuation_math":
        sold_list = list(ctx.get("sold_comps") or ())
        if args.get("sold_prices_json"):
            try:
                raw_sp = json.loads(str(args["sold_prices_json"]))
                if isinstance(raw_sp, list):
                    sold_list = [{"item_price": _to_float(p, 0.0)} for p in raw_sp if _to_float(p, 0.0) > 0]
            except Exception:
                pass
        act_list = list(ctx.get("active_listings") or ())
        if args.get("active_prices_json"):
            try:
                raw_ap = json.loads(str(args["active_prices_json"]))
                if isinstance(raw_ap, list):
                    act_list = [{"total_price": _to_float(p, 0.0)} for p in raw_ap if _to_float(p, 0.0) > 0]
            except Exception:
                pass
        pop_stats = dict(ctx.get("pop_stats") or {})
        if args.get("psa10_pop") is not None:
            pop_stats["psa10_pop"] = _safe_int(args["psa10_pop"], 0)
        if args.get("total_pop") is not None:
            pop_stats["total_pop"] = _safe_int(args["total_pop"], 0)
        return compute_valuation_math(
            card,
            sold_comps=sold_list,
            active_listings=act_list,
            pop_stats=pop_stats,
            policy=policy,
        )

    return {"error": f"Unknown tool: {tool_name}"}


def _extract_interaction_steps(resp: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    tool_calls: list[dict[str, Any]] = []
    text_parts: list[str] = []

    def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
        if isinstance(raw_args, Mapping):
            return dict(raw_args)
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except Exception:
                pass
        return {}

    def _consume_entries(entries: Any) -> None:
        if not isinstance(entries, list):
            return
        for st in entries:
            if not isinstance(st, Mapping):
                continue
            st_type = str(st.get("type") or "").strip().lower()
            if st_type in ("thought", "reasoning", "google_search_call", "google_search_result", "function_result"):
                continue
            if st_type in ("function_call", "tool_call"):
                tool_calls.append(
                    {
                        "id": str(st.get("id") or st.get("call_id") or ""),
                        "name": str(st.get("name") or ""),
                        "arguments": _parse_tool_args(st.get("arguments")),
                    }
                )
            elif st_type in ("model_output", "message", "output"):
                content = st.get("content") if st.get("content") is not None else st.get("parts")
                if isinstance(content, str) and content.strip():
                    text_parts.append(content)
                elif isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, Mapping):
                            continue
                        blk_type = str(blk.get("type") or "").strip().lower()
                        if blk_type in ("thought", "reasoning"):
                            continue
                        if blk_type in ("function_call", "tool_call"):
                            tool_calls.append(
                                {
                                    "id": str(blk.get("id") or blk.get("call_id") or ""),
                                    "name": str(blk.get("name") or ""),
                                    "arguments": _parse_tool_args(blk.get("arguments")),
                                }
                            )
                        elif blk.get("text"):
                            text_parts.append(str(blk["text"]))
                elif st.get("text"):
                    text_parts.append(str(st["text"]))
            elif st.get("text"):
                text_parts.append(str(st["text"]))

    if isinstance(resp.get("steps"), list):
        _consume_entries(resp.get("steps"))
    if isinstance(resp.get("outputs"), list) and not tool_calls and not text_parts:
        _consume_entries(resp.get("outputs"))

    if not text_parts and isinstance(resp.get("output_text"), str):
        text_parts.append(resp["output_text"])

    if not text_parts and not tool_calls and isinstance(resp.get("candidates"), list) and resp["candidates"]:
        cand0 = resp["candidates"][0] if isinstance(resp["candidates"][0], Mapping) else {}
        parts = ((cand0.get("content") or {}).get("parts") or []) if isinstance(cand0.get("content"), Mapping) else []
        for p in parts:
            if isinstance(p, Mapping) and p.get("text") and not p.get("thought"):
                text_parts.append(str(p["text"]))

    return tool_calls, "\n".join(text_parts).strip()


def _extract_step_telemetry(resp: Mapping[str, Any]) -> dict[str, Any]:
    """Counts built-in `google_search_call` queries and custom `function_call` names from Interactions steps."""
    gs_queries = 0
    fn_names: list[str] = []

    def _scan(entries: Any) -> None:
        nonlocal gs_queries
        if not isinstance(entries, list):
            return
        for st in entries:
            if not isinstance(st, Mapping):
                continue
            st_type = str(st.get("type") or "").strip().lower()
            if st_type == "google_search_call":
                args = st.get("arguments")
                if isinstance(args, Mapping) and isinstance(args.get("queries"), list) and args["queries"]:
                    gs_queries += len(args["queries"])
                else:
                    gs_queries += 1
            elif st_type in ("function_call", "tool_call"):
                nm = str(st.get("name") or "").strip()
                if nm:
                    fn_names.append(nm)

    _scan(resp.get("steps"))
    if gs_queries == 0 and not fn_names:
        _scan(resp.get("outputs"))
    return {"google_search_queries": gs_queries, "function_names": fn_names}


def _extract_usage_counts(resp: Mapping[str, Any]) -> dict[str, int]:
    u = resp.get("usage") if isinstance(resp.get("usage"), Mapping) else {}
    step_tel = _extract_step_telemetry(resp)
    usage_gq = max(_safe_int(u.get("grounding_tool_count") or u.get("grounding_queries") or u.get("web_search_queries"), 0, list_len_fallback=True), 0)
    return {
        "input_tokens": max(_safe_int(u.get("total_input_tokens") or u.get("input_tokens") or u.get("input_tokens_by_modality"), 0), 0),
        "cached_tokens": max(_safe_int(u.get("total_cached_tokens") or u.get("cached_tokens") or u.get("cached_tokens_by_modality"), 0), 0),
        "output_tokens": max(_safe_int(u.get("total_output_tokens") or u.get("output_tokens") or u.get("output_tokens_by_modality"), 0), 0),
        "thought_tokens": max(_safe_int(u.get("total_thought_tokens") or u.get("thought_tokens"), 0), 0),
        "grounding_queries": max(usage_gq, int(step_tel.get("google_search_queries") or 0)),
    }


def _reconcile_ai_json_with_local_math(
    ai_json: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    sold_comps: Sequence[Mapping[str, Any]] = (),
    active_listings: Sequence[Mapping[str, Any]] = (),
    pop_stats: Optional[Mapping[str, Any]] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Runs deterministic local `compute_valuation_math()` on the disambiguated card
    attributes so the LLM never introduces floating-point arithmetic drift.
    """
    merged_card = dict(card)
    if ai_json.get("disambiguated_subset"):
        merged_card["Subset"] = str(ai_json["disambiguated_subset"])
    existing_pr = extract_print_run_int(merged_card)
    pr_n = _safe_int(ai_json.get("disambiguated_print_run"), 0)
    if pr_n > 0 and (existing_pr is not None or (pr_n <= 2050 and pr_n not in (2024, 2025, 2026))):
        pr_str = "1/1" if pr_n == 1 else f"/{pr_n}"
        merged_card["Print_Run"] = pr_str
        merged_card["Print Run"] = pr_str

    fb_anchor = None
    if not sold_comps:
        ai_med = _to_float(ai_json.get("sold_median_usd") or ai_json.get("market_value"), 0.0)
        if ai_med > 0:
            fb_anchor = {"anchor_usd": ai_med, "fallback_tier": "ai_deep_comp"}

    math_out = compute_valuation_math(
        merged_card,
        sold_comps=sold_comps,
        active_listings=active_listings,
        fallback_anchor=fb_anchor,
        pop_stats=pop_stats,
        policy=policy,
    )
    cs = math_out["completed_sales_range"]
    cl = math_out["current_listings_range"]
    rec = math_out["recommended_list_prices"]

    reconciled = dict(ai_json)
    reconciled["stale_warning"] = bool(cs["stale_warning"])
    reconciled["sell_through_rate_pct"] = float(math_out["str_pct"] or 0.0)
    reconciled["pop_dilution_risk"] = str(math_out["pop_dilution_risk"])
    if cs["low_usd"] is not None:
        reconciled["sold_low_usd"] = float(cs["low_usd"])
    if cs["median_usd"] is not None:
        reconciled["sold_median_usd"] = float(cs["median_usd"])
    if cs["high_usd"] is not None:
        reconciled["sold_high_usd"] = float(cs["high_usd"])
    if cl["lowest_bin_usd"] is not None:
        reconciled["active_floor_usd"] = float(cl["lowest_bin_usd"])
    if cl["active_median_usd"] is not None:
        reconciled["active_median_usd"] = float(cl["active_median_usd"])
    if cl["active_high_usd"] is not None:
        reconciled["active_high_usd"] = float(cl["active_high_usd"])
    reconciled["quick_liquidation_usd"] = float(rec["quick_liquidation_usd"])
    reconciled["market_clearing_bin_obo_usd"] = float(rec["market_clearing_bin_obo_usd"])
    reconciled["patient_breakout_ask_usd"] = float(rec["patient_breakout_ask_usd"])
    return reconciled, math_out


def run_valuation_ai_pipeline(
    card: Mapping[str, Any],
    *,
    model_id: str = "gemini-4-hydrogen",
    thinking_level: Optional[str] = None,
    sold_comps: Sequence[Mapping[str, Any]] = (),
    active_listings: Sequence[Mapping[str, Any]] = (),
    pop_stats: Optional[Mapping[str, Any]] = None,
    front_image_path: Optional[Path | str] = None,
    back_image_path: Optional[Path | str] = None,
    reference_image_paths: Sequence[Path | str] = (),
    include_google_search: bool = True,
    daily_cap_usd: float = 5.00,
    monthly_cap_usd: float = 50.00,
    max_tool_turns: int = 6,
    timeout_s: float = DEFAULT_GEMINI_TIMEOUT_S,
    bypass_gate: bool = False,
    manual_trigger: bool = False,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Executes the Gemini 4 Hydrogen / Neon Interactions API pipeline with:
      - Post-fee `$5.00` Grade-Balanced Escalation Gate
      - Soft daily/monthly USD budget caps with graceful local fallback
      - HTTP 402 billing circuit breaker
      - Byte-identical >=4,096-token static prefix
      - Native 6-tool loop preserving interaction-scoped `tools` & `system_instruction`
      - Local `compute_valuation_math()` reconciliation (zero LLM arithmetic drift)
    """
    chosen_model = _clean_str(model_id) or "gemini-4-hydrogen"
    if chosen_model not in SUPPORTED_V2_AI_MODELS:
        raise ValueError(f"Unsupported Gemini 4 model {chosen_model!r}; expected {SUPPORTED_V2_AI_MODELS}")
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    v2_cfg = pol.get("valuation_v2") if isinstance(pol.get("valuation_v2"), Mapping) else {}
    raw_t = _clean_str(thinking_level).lower()
    if raw_t:
        t_level = raw_t
    elif chosen_model == "gemini-4-neon":
        pr_int = extract_print_run_int(card)
        t_level = "xhigh" if (pr_int is not None and 0 < pr_int <= 5) else "high"
    else:
        t_level = _clean_str(v2_cfg.get("default_thinking_level")).lower() or "medium"
    if t_level == "minimal" or t_level not in VALID_THINKING_LEVELS:
        raise ValueError(f"Invalid Gemini 4 thinking_level {t_level!r}; expected {VALID_THINKING_LEVELS}")

    eff_timeout = max(float(timeout_s or DEFAULT_GEMINI_TIMEOUT_S), DEFAULT_GEMINI_TIMEOUT_S)
    local_math = compute_valuation_math(
        card,
        sold_comps=sold_comps,
        active_listings=active_listings,
        pop_stats=pop_stats,
        policy=pol,
    )

    if not bypass_gate:
        est_grade_raw = card.get("Est_PSA") or card.get("Est_Grade")
        est_grade_f = _to_float(est_grade_raw, 0.0) if est_grade_raw not in (None, "") else None
        gate = should_escalate_to_ai(
            ival_usd=float(local_math.get("ival_usd") or 0.0),
            raw_market_usd=float(local_math.get("fmv_usd") or 0.0),
            active_floor_usd=float((local_math.get("current_listings_range") or {}).get("lowest_bin_usd") or 0.0),
            grading_net_ev=float((local_math.get("grading") or {}).get("Grading_Net_EV") or 0.0),
            est_psa_grade=est_grade_f,
            sold_comps_90d=_safe_int((local_math.get("completed_sales_range") or {}).get("sold_90d_count"), 0),
            disambiguation_confidence=str(card.get("disambiguation_confidence") or "HIGH"),
            manual_trigger=manual_trigger,
        )
        if not gate["escalate"]:
            return {
                "ok": True,
                "status": "skipped_gate",
                "fallback_used": True,
                "gate": gate,
                "local_math": local_math,
                "model_id": chosen_model,
            }

    budget_chk = check_ai_budget_soft_caps(
        daily_cap_usd=daily_cap_usd,
        monthly_cap_usd=monthly_cap_usd,
        db_path=db_path,
    )
    if not budget_chk["allowed"]:
        return {
            "ok": True,
            "status": "budget_cap_fallback",
            "fallback_used": True,
            "budget": budget_chk,
            "local_math": local_math,
            "model_id": chosen_model,
        }

    if is_billing_circuit_open("gemini"):
        raise BillingPaymentRequiredError(
            "Gemini API HTTP 402 circuit-breaker is open for this session. Check Google AI Studio / Cloud billing."
        )

    gemini_secret = _vault.get_secret("GEMINI_API_KEY")
    if not gemini_secret:
        raise RuntimeError("GEMINI_API_KEY is not configured in the Private API Vault.")

    if transport is None and _clean_str(os.environ.get("TABULAS_TEST_VAULT_DIR")):
        raise RuntimeError("Refusing live Gemini Interactions HTTP call while TABULAS_TEST_VAULT_DIR is set without mock transport.")

    static_prefix = build_static_valuation_prefix()
    tools_list: list[dict[str, Any]] = list(VALUATION_AI_TOOL_DECLARATIONS)
    if include_google_search:
        tools_list.append({"type": "google_search"})

    generation_config = {
        "thinking_level": t_level,
        "max_output_tokens": 65536,
    }
    response_format = {
        "type": "text",
        "mime_type": "application/json",
        "schema": FLAT_VALUATION_AI_SCHEMA,
    }

    pr_display = card.get("Print_Run") or card.get("Print Run") or ""
    prompt_txt = (
        f"Analyze and valuate this trading card:\n"
        f"Set: {card.get('Set', '')}\n"
        f"Subset: {card.get('Subset') or card.get('Subset_Parallel') or 'Base'}\n"
        f"Card_Number: #{str(card.get('Card_Number') or card.get('Card Number') or '').lstrip('#')}\n"
        f"Player: {card.get('Player', '')}\n"
        f"Print_Run: {pr_display}\n"
        f"Attributes: {card.get('Attributes', '')}\n"
        f"Local IVal Baseline: ${local_math['ival_usd']:.2f} | Sold 90d Count: "
        f"{local_math['completed_sales_range']['sold_90d_count']}\n"
        "If `Print_Run` is blank and the card is unnumbered, set `disambiguated_print_run` to 0 (do NOT invent 2500). "
        "Use tools as needed, invoke `google_search` when local sold/active comps are empty (<3), "
        "always call `compute_valuation_math` for final math, "
        "and output strict JSON matching FLAT_VALUATION_AI_SCHEMA."
    )
    image_blocks = load_multimodal_card_images(
        card,
        front_path=front_image_path,
        back_path=back_image_path,
        reference_paths=reference_image_paths,
    )
    initial_input: Any = [{"type": "text", "text": prompt_txt}, *image_blocks] if image_blocks else prompt_txt

    headers = _build_gemini_headers(gemini_secret)
    tool_ctx = {
        "card": _compact_card_identity(card),
        "sold_comps": list(sold_comps),
        "active_listings": list(active_listings),
        "pop_stats": dict(pop_stats or {}),
        "transport": transport,
        "db_path": db_path,
        "policy": pol,
    }

    prev_id: Optional[str] = None
    next_input: Any = initial_input
    total_usage = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "thought_tokens": 0, "grounding_queries": 0}
    turns_executed = 0
    tool_calls_executed: list[str] = []
    raw_text_out = ""

    for _turn in range(max(1, _safe_int(max_tool_turns, 6))):
        turns_executed += 1
        req_body: dict[str, Any] = {
            "model": chosen_model,
            "system_instruction": static_prefix,
            "input": next_input,
            "tools": tools_list,
            "generation_config": generation_config,
            "response_format": response_format,
        }
        if prev_id:
            req_body["previous_interaction_id"] = prev_id

        _assert_gemini4_payload_compliant(req_body)

        if transport is not None:
            resp = transport(
                {
                    "source": "gemini_interactions",
                    "model_id": chosen_model,
                    "method": "POST",
                    "url": GEMINI_INTERACTIONS_URL,
                    "headers": headers,
                    "json": req_body,
                    "timeout": eff_timeout,
                }
            )
            t_code = _safe_int(resp.get("status_code"), 200) if isinstance(resp, Mapping) and resp.get("status_code") is not None else 200
            if t_code == 402:
                msg_402 = "Gemini API HTTP 402 Payment Required — session circuit-breaker tripped."
                trip_billing_circuit("gemini", msg_402)
                raise BillingPaymentRequiredError(msg_402)
        else:
            try:
                r = requests.post(GEMINI_INTERACTIONS_URL, headers=headers, json=req_body, timeout=eff_timeout)
            except Exception as exc:
                safe_msg = _vault.scrub_secrets_from_text(f"{type(exc).__name__}: {exc}")
                raise RuntimeError(f"Gemini Interactions request failed: {safe_msg}") from None
            if r.status_code == 402:
                msg_402 = "Gemini API HTTP 402 Payment Required — session circuit-breaker tripped."
                trip_billing_circuit("gemini", msg_402)
                raise BillingPaymentRequiredError(msg_402)
            if r.status_code != 200:
                safe_body = _vault.scrub_secrets_from_text(r.text[:300])
                raise RuntimeError(f"Gemini Interactions API returned HTTP {r.status_code}: {safe_body}")
            resp = r.json()

        if not isinstance(resp, Mapping):
            raise ValueError("Gemini Interactions API returned non-mapping response.")

        u_turn = _extract_usage_counts(resp)
        for k in total_usage:
            total_usage[k] += u_turn[k]
        record_ai_token_usage(
            model_id=chosen_model,
            thinking_level=t_level,
            task_kind="valuation_disambiguation",
            sku=str(card.get("SKU") or ""),
            stack_key=str(card.get("stack_key") or ""),
            db_path=db_path,
            **u_turn,
        )

        prev_id = _clean_str(resp.get("id")) or prev_id
        tool_calls, raw_text_out = _extract_interaction_steps(resp)
        if not tool_calls:
            break

        tool_results: list[dict[str, Any]] = []
        for fc in tool_calls:
            tool_calls_executed.append(str(fc.get("name") or ""))
            res_obj = execute_valuation_tool_call(fc["name"], fc.get("arguments") or {}, context=tool_ctx)
            tool_results.append(
                {
                    "type": "function_result",
                    "call_id": fc["id"],
                    "name": fc["name"],
                    "result": json.dumps(res_obj),
                }
            )
        next_input = tool_results

    parsed_ai: dict[str, Any] = {}
    if raw_text_out:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text_out.strip(), flags=re.I)
        parsed_ai = json.loads(cleaned)
        if not isinstance(parsed_ai, dict):
            parsed_ai = {}

    reconciled_ai, final_math = _reconcile_ai_json_with_local_math(
        parsed_ai,
        card,
        sold_comps=tool_ctx["sold_comps"],
        active_listings=tool_ctx["active_listings"],
        pop_stats=pop_stats,
        policy=pol,
    )

    est_cost_usd = _estimate_usage_cost_usd(chosen_model, **total_usage)
    cached_hit_rate_pct = (
        round(100.0 * total_usage["cached_tokens"] / total_usage["input_tokens"], 2)
        if total_usage["input_tokens"] > 0
        else 0.0
    )

    try:
        from Core.master_logger import log_master_event

        logs_root_ai: Optional[Path] = None
        tv_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
        if tv_env and not _cfg._is_temp_override_path(_cfg.get_live_base_dir()):
            logs_root_ai = Path(tv_env) / "logs"
        log_master_event(
            "VALUATION_AI",
            (
                f"AI Deep-Comp SKU={card.get('SKU') or '?'} model={chosen_model} thinking={t_level} "
                f"turns={turns_executed} tools={tool_calls_executed} grounding_queries={total_usage['grounding_queries']} "
                f"in={total_usage['input_tokens']} cached={total_usage['cached_tokens']} "
                f"out={total_usage['output_tokens']} thought={total_usage['thought_tokens']} cost=${est_cost_usd:.4f}"
            ),
            level="INFO",
            source="valuation_ai_pipeline",
            logs_root=logs_root_ai,
        )
    except Exception:
        pass

    return {
        "ok": True,
        "status": "completed",
        "fallback_used": False,
        "model_id": chosen_model,
        "thinking_level": t_level,
        "interaction_id": prev_id or "",
        "turns_executed": turns_executed,
        "tool_calls_executed": tool_calls_executed,
        "grounding_queries": total_usage["grounding_queries"],
        "usage": total_usage,
        "est_cost_usd": est_cost_usd,
        "cached_hit_rate_pct": cached_hit_rate_pct,
        "ai_output": reconciled_ai,
        "local_math": final_math,
    }


__all__ = [
    "DEFAULT_GEMINI_TIMEOUT_S",
    "FLAT_VALUATION_AI_SCHEMA",
    "FORBIDDEN_GEMINI4_KEYS",
    "GEMINI_INTERACTIONS_URL",
    "SUPPORTED_V2_AI_MODELS",
    "VALUATION_AI_TOOL_DECLARATIONS",
    "VALID_THINKING_LEVELS",
    "_safe_int",
    "build_static_valuation_prefix",
    "check_ai_budget_soft_caps",
    "estimate_token_count",
    "execute_valuation_tool_call",
    "get_ai_budget_summary",
    "load_multimodal_card_images",
    "record_ai_token_usage",
    "run_valuation_ai_pipeline",
    "should_escalate_to_ai",
]
