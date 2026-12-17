from __future__ import annotations

# ==============================================================================
# Core/ai_comp_analyst.py - GEMINI GROUNDED SEARCH DEEP-COMP ANALYST (1-OF-1 / /10 / SSP)
# ==============================================================================
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import requests

from Core.pricing_policy import load_pricing_policy
import Core.secret_vault as _vault
from Core.vision_grader import (
    BillingPaymentRequiredError,
    is_billing_circuit_open,
    trip_billing_circuit,
)
from Core.valuation_engine import (
    _write_stack_cache,
    build_full_valuation_payload,
    extract_print_run_int,
    get_quota_status,
    increment_quota_usage,
    normalize_card_input,
    record_card_valuation_audit,
)

__version__ = "0.30.0-beta.1"

SUPPORTED_AI_COMP_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)


def build_ai_deep_comp_prompt(card_dict: Mapping[str, Any]) -> str:
    """
    Constructs the expert sports-card lateral-comp grounding prompt for scarce cards
    (e.g., `/5`, `/10`, `1/1`, SSP variations, framed autos, and unripped Rip Cards).
    """
    nc = normalize_card_input(card_dict)
    pr_int = extract_print_run_int(nc)
    pr_label = f"/{pr_int}" if (pr_int and pr_int > 1) else ("1/1" if pr_int == 1 else (nc["Print_Run"] or "Unnumbered / SSP"))
    rip_clause = (
        f"Rip Status: {nc['Rip_Status']} (STRICTLY exclude {'ripped/opened/torn/no-mini' if nc['Rip_Status'] == 'Unripped' else 'unripped/sealed'} listings)."
        if nc["Is_Rip_Card"]
        else "Not a Rip Card."
    )

    return (
        "You are an expert sports card valuation analyst performing a grounded market comp analysis.\n"
        f"Target Card:\n"
        f"- Set: {nc['Set']}\n"
        f"- Subset / Parallel: {nc['Subset']}\n"
        f"- Card Number: #{nc['Card_Number']}\n"
        f"- Player: {nc['Player']}\n"
        f"- Print Run / Serial: {pr_label}\n"
        f"- Attributes: {nc['Attributes'] or 'None'}\n"
        f"- {rip_clause}\n\n"
        "Search Google / eBay sold / 130point / auction archives across THREE strict tiers:\n"
        "1. DIRECT COMPS: Exact card & print-run sold listings. Strictly EXCLUDE 1/1 Red Ink mismatches (unless target is Red Ink 1/1), "
        "wrong card numbers, lots, digital/Bunt cards, reprints, and ripped/unripped mismatches. Use pure sold item price (exclude shipping).\n"
        "2. SAME-SET LATERAL COMPS: Same-year, same-subset/parallel sales of comparable hobby-tier players "
        "(for example, other 2026 Allen & Ginter Carte de Visite Autograph /10 star players).\n"
        "3. PRIOR-YEAR PLAYER COMPS: Prior-year (2025 / 2024) equivalent /10 or /25 autographs or parallels of the exact same player.\n\n"
        "Return ONLY valid JSON with this exact schema (no markdown commentary outside JSON):\n"
        "{\n"
        '  "market_value": <number, fair 55th-percentile raw market value in USD>,\n'
        '  "suggested_list_price": <number, 80th-percentile asking price with ~18-25% offer room in USD>,\n'
        '  "projected_psa9": <number or null>,\n'
        '  "projected_psa10": <number or null>,\n'
        '  "confidence": "high" | "medium" | "low",\n'
        '  "direct_comps": [{"title": "...", "price": 0.0, "sale_date": "YYYY-MM-DD", "source": "...", "url": "..."}],\n'
        '  "lateral_comps": [{"title": "...", "price": 0.0, "sale_date": "YYYY-MM-DD", "relationship": "...", "url": "..."}],\n'
        '  "rationale": "Concise 2-4 sentence valuation synthesis explaining direct vs lateral anchors."\n'
        "}"
    )


def _safe_positive_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        f = float(val)
        return f if (math.isfinite(f) and f >= 0.0) else default
    s = str(val).strip().replace("$", "").replace(",", "")
    if not s or s.lower() in ("nan", "none", "null", "n/a", "na", "unknown", "<na>"):
        return default
    try:
        f = float(s)
        return f if (math.isfinite(f) and f >= 0.0) else default
    except (TypeError, ValueError):
        return default


def _extract_json_dict(raw_text: str) -> dict[str, Any]:
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        raise ValueError("AI Deep-Comp returned an empty response body.")
    m = _CODE_FENCE_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback: locate outermost `{ ... }` JSON object
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(cleaned[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Unable to parse structured JSON from AI Deep-Comp response.")


def _parse_gemini_envelope(resp: Any) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Extracts structured JSON + grounding citation URLs from Gemini `generateContent` response."""
    grounding_sources: list[dict[str, str]] = []
    if isinstance(resp, str):
        return (_extract_json_dict(resp), grounding_sources)
    if not isinstance(resp, Mapping):
        raise ValueError(f"Unexpected Gemini response type: {type(resp).__name__}")

    # Direct pre-parsed dict shortcut for tests if `market_value` is at top level
    if "market_value" in resp and "candidates" not in resp and "steps" not in resp:
        return (dict(resp), grounding_sources)

    if isinstance(resp.get("steps"), list):
        step_texts: list[str] = []
        for st in resp["steps"]:
            if isinstance(st, Mapping) and str(st.get("type") or "").lower() == "model_output":
                for blk in (st.get("content") or []):
                    if isinstance(blk, Mapping) and blk.get("text"):
                        step_texts.append(str(blk["text"]))
        if step_texts:
            return (_extract_json_dict("\n".join(step_texts)), grounding_sources)

    candidates = resp.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("Gemini generateContent response contained no candidates.")

    first = candidates[0] if isinstance(candidates[0], Mapping) else {}
    gm = first.get("groundingMetadata") if isinstance(first.get("groundingMetadata"), Mapping) else {}
    chunks = gm.get("groundingChunks") if isinstance(gm.get("groundingChunks"), list) else []
    for ch in chunks:
        if isinstance(ch, Mapping) and isinstance(ch.get("web"), Mapping):
            uri = str(ch["web"].get("uri") or "").strip()
            title = str(ch["web"].get("title") or "").strip()
            if uri:
                grounding_sources.append({"title": title or uri, "url": uri})

    content = first.get("content") if isinstance(first.get("content"), Mapping) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    text_segments = [str(p.get("text") or "") for p in parts if isinstance(p, Mapping) and p.get("text")]
    combined_text = "\n".join(text_segments).strip()
    return (_extract_json_dict(combined_text), grounding_sources)


def run_v2_ai_deep_comp(
    card_dict: Mapping[str, Any],
    model_id: str = "gemini-4-hydrogen",
    *,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    bypass_gate: bool = True,
) -> dict[str, Any]:
    """Delegates directly to the Gemini 4 Interactions API v2 pipeline."""
    from Core.valuation_ai_pipeline import run_valuation_ai_pipeline

    return run_valuation_ai_pipeline(
        card_dict,
        model_id=model_id,
        bypass_gate=bypass_gate,
        transport=transport,
        db_path=db_path,
        policy=policy,
    )


def run_ai_deep_comp(
    card_dict: Mapping[str, Any],
    model_id: str = "gemini-4-hydrogen",
    *,
    transport: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
    use_v2_pipeline: bool = False,
) -> dict[str, Any]:
    """
    Executes an on-demand Gemini Grounded Search (`tools=[{"google_search": {}}]`) deep-comp
    for scarce/uncomped cards, meters against the `5,000/mo` free tier in `valuation_cache.sqlite3`,
    and computes full Storefront Dual Pricing, Shipping Tier, Net Profit & Grading EV.
    """
    if use_v2_pipeline:
        return run_v2_ai_deep_comp(
            card_dict,
            model_id=model_id,
            transport=transport,
            db_path=db_path,
            policy=policy,
        )
    chosen_model = str(model_id or "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    if chosen_model not in SUPPORTED_AI_COMP_MODELS:
        raise ValueError(
            f"Unsupported AI Deep-Comp model {chosen_model!r}. Supported: {', '.join(SUPPORTED_AI_COMP_MODELS)}"
        )

    gemini_secret = _vault.get_secret("GEMINI_API_KEY")
    if not gemini_secret:
        raise RuntimeError("GEMINI_API_KEY is not configured in the Private API Vault.")

    if is_billing_circuit_open("gemini"):
        raise BillingPaymentRequiredError(
            "Gemini API HTTP 402 circuit-breaker is open for this session. Check Google AI Studio / Cloud billing."
        )

    quota_before = get_quota_status(db_path=db_path)["gemini_grounded_search"]
    if quota_before["remaining"] <= 0:
        raise RuntimeError("Gemini Grounded Search monthly quota (5,000/mo) is exhausted.")

    if transport is None and str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        raise RuntimeError("Refusing live Gemini HTTP call while TABULAS_TEST_VAULT_DIR is set without mock transport.")

    norm_card = normalize_card_input(card_dict)
    prompt = build_ai_deep_comp_prompt(norm_card)
    endpoint_url = f"https://generativelanguage.googleapis.com/v1beta/models/{chosen_model}:generateContent"
    request_body = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "You are Tabulas Card Hub's precision sports-card valuation analyst. "
                        "Always ground estimates in real sold listings via Google Search and respond strictly in JSON."
                    )
                }
            ]
        },
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"thinking_level": "high", "max_output_tokens": 65536},
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": gemini_secret.reveal(),
    }

    if transport is not None:
        raw_resp = transport(
            {
                "source": "gemini_grounded_search",
                "model_id": chosen_model,
                "method": "POST",
                "url": endpoint_url,
                "headers": headers,
                "json": request_body,
                "card": norm_card,
            }
        )
        t_code = None
        if isinstance(raw_resp, Mapping) and raw_resp.get("status_code") is not None:
            t_code = int(raw_resp.get("status_code") or 0)
        elif hasattr(raw_resp, "status_code"):
            t_code = int(getattr(raw_resp, "status_code") or 0)
        if t_code == 402:
            msg_402 = "Gemini API HTTP 402 Payment Required — session circuit-breaker tripped. Check Google AI Studio / Cloud billing."
            trip_billing_circuit("gemini", msg_402)
            raise BillingPaymentRequiredError(msg_402)
    else:
        http_resp = requests.post(endpoint_url, headers=headers, json=request_body, timeout=35.0)
        if http_resp.status_code == 402:
            msg_402 = "Gemini API HTTP 402 Payment Required — session circuit-breaker tripped. Check Google AI Studio / Cloud billing."
            trip_billing_circuit("gemini", msg_402)
            raise BillingPaymentRequiredError(msg_402)
        if http_resp.status_code != 200:
            raise RuntimeError(f"Gemini API returned HTTP {http_resp.status_code}")
        raw_resp = http_resp.json()

    increment_quota_usage("gemini_grounded_search", 1, db_path=db_path)

    parsed, grounding_sources = _parse_gemini_envelope(raw_resp)

    raw_mv = _safe_positive_float(parsed.get("market_value"), 0.0)
    raw_ask = _safe_positive_float(parsed.get("suggested_list_price"), 0.0)
    confidence = str(parsed.get("confidence") or "medium").strip().lower()
    rationale = str(parsed.get("rationale") or "").strip()

    direct_raw = parsed.get("direct_comps") if isinstance(parsed.get("direct_comps"), list) else []
    lateral_raw = parsed.get("lateral_comps") if isinstance(parsed.get("lateral_comps"), list) else []

    direct_comps: list[dict[str, Any]] = []
    for dc in direct_raw:
        if isinstance(dc, Mapping):
            raw_dc_p = dc.get("item_price") if dc.get("item_price") is not None else dc.get("price")
            p = _safe_positive_float(raw_dc_p, 0.0)
            if p > 0:
                direct_comps.append(
                    {
                        "accepted": True,
                        "veto_reason": None,
                        "title": str(dc.get("title") or "Direct Sold Comp"),
                        "item_price": round(p, 2),
                        "price": round(p, 2),
                        "shipping_price": 0.0,
                        "sale_date": str(dc.get("sale_date") or ""),
                        "source": str(dc.get("source") or "Grounded Search"),
                        "url": str(dc.get("url") or ""),
                        "recency_weight": 2.0,
                    }
                )

    lateral_comps: list[dict[str, Any]] = []
    for lc in lateral_raw:
        if isinstance(lc, Mapping):
            raw_lc_p = lc.get("item_price") if lc.get("item_price") is not None else lc.get("price")
            p = _safe_positive_float(raw_lc_p, 0.0)
            lateral_comps.append(
                {
                    "title": str(lc.get("title") or "Lateral Comp"),
                    "price": round(p, 2),
                    "item_price": round(p, 2),
                    "sale_date": str(lc.get("sale_date") or ""),
                    "relationship": str(lc.get("relationship") or "Comparable Tier / Prior Year"),
                    "url": str(lc.get("url") or ""),
                }
            )

    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    p9_f = _safe_positive_float(parsed.get("projected_psa9"), 0.0)
    p10_f = _safe_positive_float(parsed.get("projected_psa10"), 0.0)
    psa9_hint = [p9_f] if p9_f > 0 else ()
    psa10_hint = [p10_f] if p10_f > 0 else ()

    source_badge = f"🧠 AI Grounded Comp ({chosen_model})"
    full = build_full_valuation_payload(
        norm_card,
        accepted_comps=direct_comps,
        vetoed_comps=(),
        fallback_market_value=raw_mv if raw_mv > 0 else None,
        comp_source_label=source_badge,
        comp_confidence=confidence,
        psa9_comps=psa9_hint,
        psa10_comps=psa10_hint,
        cache_hit=False,
        policy=pol,
        extra_fields={
            "market_value": 0.0,  # overwritten below after policy floor sync
            "comp_tier": "ai_grounded_comp",
            "model_id": chosen_model,
            "confidence": confidence,
            "direct_comps": direct_comps,
            "lateral_comps": lateral_comps,
            "rationale": rationale,
            "grounding_sources": grounding_sources,
        },
    )

    # Honor explicit AI suggested_list_price when it exceeds the policy floor/negotiation minimum
    final_mv = full["Market_Value"]
    if raw_mv > final_mv and not direct_comps:
        final_mv = round(raw_mv, 2)
        full["Market_Value"] = final_mv
        full["Est_Value"] = final_mv
        full["Raw_Price"] = final_mv

    final_ask = max(full["Suggested_List_Price"], round(raw_ask, 2))
    full["Suggested_List_Price"] = final_ask
    full["Rec_Sale_Price"] = final_ask
    full["market_value"] = final_mv
    full["suggested_list_price"] = final_ask
    full["Comp_Count"] = len(direct_comps) + len(lateral_comps)
    full["quota_status"] = get_quota_status(db_path=db_path)

    _write_stack_cache(norm_card, full, db_path=db_path)
    if norm_card["SKU"]:
        record_card_valuation_audit(norm_card["SKU"], full, db_path=db_path)

    return full
