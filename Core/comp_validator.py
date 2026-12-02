from __future__ import annotations
# ==============================================================================
# Core/comp_validator.py - STRICT COMP CANDIDATE VALIDATION & INVENTORY AUDIT
# ==============================================================================
import re
from datetime import datetime
from typing import Any, Mapping, Optional

from Core.config import format_print_run, strip_accents
from Core.graded_cards import (
    canonicalize_grading_company,
    clean_grade_string,
    is_card_graded,
)

__version__ = "0.25.0-beta.1"

_NOISE_LOT_RE = re.compile(
    r"(?:\b(?:lot|lots|bundle|complete\s+set|team\s+set|set\s+of|pick\s+your|you\s+pick|u-?pick|"
    r"complete\s+your\s+set|break|breaks|case\s+break|box\s+break|random\s+team|pyt|"
    r"sealed\s+(?:box|pack|case)|empty\s+(?:box|pack|tin|case)|"
    r"(?:hobby|blaster|mega|retail|value|wax|booster|hanger|cello|rack|fat)\s+(?:box|pack|packs|case)|"
    r"repack|mystery|digital|bunt|topps\s+bunt|nft|reprint|repro|reproduction|proxy|custom|aceo|fan\s+art)\b|"
    r"\b\d+\s*x\b|\bx\s*\d+\b|\(\s*\d+\s*(?:cards?)?\s*\)|\b\d+\s+cards?\b)",
    re.IGNORECASE,
)

_SLAB_TITLE_RE = re.compile(
    r"(?:\b(?:psa|bgs|beckett|sgc|cgc|csg|bvg|hga|tag|bccg|gma|isa|ksa)\b|"
    r"\bgem\s*mt\b|\bgem\s*mint\s*10\b|\bmint\s*9(?:\.5)?\b|\bnm-?mt\s*8(?:\.5)?\b|"
    r"\bpristine\s*10\b|\bslab(?:bed)?\b|\bgraded\b|\bpop\s+\d+\b)",
    re.IGNORECASE,
)

_GRADER_GRADE_PAIR_RE = re.compile(
    r"\b(psa|bgs|beckett|sgc|cgc|csg|bvg|hga|tag|bccg)\b"
    r"[\s\-:#]*"
    r"(?:(?:gem\s*mt|gem\s*mint|pristine|black\s*label|mint|nm-?mt\+?|nm\+?|ex-?mt\+?|ex\+?|vg-?ex\+?|vg\+?|good\+?|fair|poor|authentic)\s*)?"
    r"(?<![\d.])(\d{1,2}(?:\.\d)?)(?![\d.])",
    re.IGNORECASE,
)

_FULL_DATE_RE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_SERIAL_FRACTION_RE = re.compile(
    r"(?:\b\d{1,4}\s*/\s*\d{1,4}\b|#\s*/\s*\d{1,4}\b|(?<!\w)/\s*\d{1,4}\b|"
    r"\b1\s+of\s+1\b|\bone\s+of\s+one\b|\bout\s+of\s+\d{1,4}\b)",
    re.IGNORECASE,
)

_SET_BRAND_EDITION_GROUPS: tuple[tuple[str, str], ...] = (
    ("ALLEN", "allen"),
    ("CHROME", "chrome"),
    ("SAPPHIRE", "sapphire"),
    ("HERITAGE", "heritage"),
    ("UPDATE", "update"),
    ("SERIES 1", "series 1"),
    ("SERIES 2", "series 2"),
    ("BOWMAN", "bowman"),
    ("FINEST", "finest"),
    ("STADIUM CLUB", "stadium club"),
    ("HOLIDAY", "holiday"),
    ("PRIZM", "prizm"),
    ("OPTIC", "optic"),
    ("SELECT", "select"),
    ("MOSAIC", "mosaic"),
    ("DONRUSS", "donruss"),
    ("COSMIC", "cosmic"),
    ("LOGOFRACTOR", "logofractor"),
    ("ARCHIVE", "archive"),
    ("INCEPTION", "inception"),
    ("STERLING", "sterling"),
    ("DRAFT", "draft"),
    ("MEGA", "mega"),
    ("OPENING DAY", "opening day"),
    ("BIG LEAGUE", "big league"),
    ("GYPSY QUEEN", "gypsy queen"),
    ("GALLERY", "gallery"),
    ("MUSEUM", "museum"),
    ("TIER ONE", "tier one"),
    ("TRIPLE THREADS", "triple threads"),
    ("PANINI", "panini"),
    ("LEAF", "leaf"),
    ("UPPER DECK", "upper deck"),
    ("FLEER", "fleer"),
    ("SCORE", "score"),
)

_NON_BASE_TOKENS: tuple[str, ...] = (
    "tin type", "tintype", "mini", "oversized", "jumbo", "box loader", "boxloader",
    "box topper", "tall boy", "silver portrait", "foil filigree", "filigree",
    "framed", "relic", "autograph", "auto", "chrome", "black border", "gold border",
    "no number", "brooklyn back", "ag back", "a&g back", "wood", "metal", "cloth",
    "silk", "rip card", "glossy", "superfractor", "printing plate", "refractor",
    "x-fractor", "xfractor", "logofractor", "frozenfractor", "foilfractor", "prizm", "prism",
    "holo foil", "holofoil", "rainbow foil", "foil", "diamante", "confetti", "spring training",
    "companion", "golden mirror", "true photo", "image variation", "design variation", "img var",
    "ssp", "sp", "short print", "clear", "acetate", "canvas", "first card", "vintage stock",
    "independence day", "mothers day", "fathers day", "memorial day", "camo", "black finite",
    "gold vinyl", "wave", "shimmer", "mojo", "sonar", "speckle", "pulsar", "raywave", "1 of 1",
    "blue", "green", "orange", "purple", "red", "pink", "aqua", "yellow", "gold", "black",
    "silver", "emerald", "sapphire", "foilboard", "sepia", "negative", "atomic", "lava",
    "cracked ice", "patch", "jersey", "memorabilia", "bat", "signed", "numbered", "golden",
    "geometric",
)

_EXCLUSIVE_FINISH_TOKENS: tuple[str, ...] = (
    "chrome", "refractor", "x-fractor", "xfractor", "superfractor", "logofractor",
    "frozenfractor", "foilfractor", "filigree", "portrait", "mini", "oversized", "jumbo",
    "box loader", "boxloader", "box topper", "tall boy", "framed", "relic", "autograph", "auto",
    "tin type", "tintype", "wood", "metal", "cloth", "silk", "rip", "brooklyn", "no number",
    "glossy", "diamante", "confetti", "holofoil", "sonar", "wave", "shimmer", "mojo",
    "speckle", "camo", "acetate", "clear", "canvas", "silver", "gold", "blue", "green",
    "orange", "purple", "red", "pink", "aqua", "yellow", "black", "emerald", "sapphire",
    "foilboard", "sepia", "negative", "atomic", "lava", "cracked ice", "patch", "jersey",
    "memorabilia", "prism", "prizm",
)

_SUBSET_STOPWORDS = frozenset({
    "base", "variation", "variations", "parallel", "card", "cards",
    "set", "the", "and", "back", "border", "bordered", "insert",
})

_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})

_UNVALIDATED_SOURCE_TOKENS = (
    "uncomped", "proxy", "estimated", "estimate", "unknown", "heuristic",
    "fallback", "manual_unverified", "unverified", "none",
)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not s or s in (".", "-", "-."):
        return default
    try:
        return float(s)
    except Exception:
        return default


def _card_field(card: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        val = card.get(key)
        if val is not None:
            s = str(val).strip()
            if s and s.lower() not in ("nan", "none", "<na>"):
                return s
    return ""


def _canon_grader(raw: str) -> str:
    up = canonicalize_grading_company(raw).upper()
    if up in ("HGA", "TAG", "BCCG", "GMA", "ISA", "KSA"):
        return up
    return up


def extract_serial_denominators(text: str) -> set[str]:
    """Extracts serial-number denominators (e.g. '25', '99', '1') while ignoring full dates."""
    s = _FULL_DATE_RE.sub(" ", str(text or "").strip().lower())
    found: set[str] = set()
    if not s:
        return found
    if re.search(r"\b1\s*/\s*1\b|\b1\s+of\s+1\b|\bone\s+of\s+one\b", s):
        found.add("1")
    for m in re.finditer(r"(?:#\s*/\s*|(?:\b\d{1,4}\s*/\s*)|(?<!\w)/\s*|\bout\s+of\s+)(\d{1,4})\b", s):
        denom = m.group(1).lstrip("0")
        if denom:
            found.add(denom)
    return found


def extract_grader_grade_pairs(text: str) -> list[tuple[str, str]]:
    """Extracts exact adjacent `(CANON_GRADER, CLEAN_GRADE)` pairs from a listing title."""
    pairs: list[tuple[str, str]] = []
    s = strip_accents(str(text or "")).strip()
    if not s:
        return pairs
    for m in _GRADER_GRADE_PAIR_RE.finditer(s):
        g_comp = _canon_grader(m.group(1))
        g_num = clean_grade_string(m.group(2), company=g_comp)
        if g_comp and g_num:
            pair = (g_comp, g_num)
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def _strip_serials_and_grades(text: str) -> str:
    s = _FULL_DATE_RE.sub(" ", str(text or ""))
    s = _SERIAL_FRACTION_RE.sub(" ", s)
    s = _GRADER_GRADE_PAIR_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def validate_comp_candidate(
    card: dict[str, Any],
    candidate_title: str,
    candidate_meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Validates a candidate comp listing title against a target card's exact identity.

    Returns:
      {
        "is_valid": bool,
        "match_score": float,
        "value_kind": "raw" | "graded",
        "rejection_reasons": list[str],
        "matched_tokens": list[str],
      }
    """
    meta = dict(candidate_meta or {})
    target_mode_raw = str(meta.get("target_mode") or "").strip().lower()
    if target_mode_raw in ("raw", "ungraded"):
        target_is_graded = False
    elif target_mode_raw == "graded":
        target_is_graded = True
    else:
        target_is_graded = is_card_graded(card)

    value_kind = "graded" if target_is_graded else "raw"
    rejection_reasons: list[str] = []
    matched_tokens: list[str] = []
    score = 0.0

    t_clean = strip_accents(str(candidate_title or "")).strip()
    if not t_clean:
        return {
            "is_valid": False,
            "match_score": 0.0,
            "value_kind": value_kind,
            "rejection_reasons": ["empty_title"],
            "matched_tokens": [],
        }
    t_low = t_clean.lower()

    set_clean = strip_accents(_card_field(card, "Set", "set")).strip()
    set_low = set_clean.lower()
    set_up = set_clean.upper()

    subset_clean = strip_accents(_card_field(card, "Subset", "subset") or "Base").strip()
    parallel_clean = strip_accents(_card_field(card, "Parallel", "parallel")).strip()
    card_size_clean = strip_accents(_card_field(card, "Card_Size", "card_size", "Size", "size")).strip().lower()

    combined_sub_parts = [subset_clean]
    if parallel_clean and parallel_clean.lower() not in subset_clean.lower():
        combined_sub_parts.append(parallel_clean)
    if card_size_clean and card_size_clean not in ("standard", "regular", "") and card_size_clean not in subset_clean.lower():
        combined_sub_parts.append(card_size_clean)
    sub_combined = " ".join(p for p in combined_sub_parts if p).strip()
    sub_low = sub_combined.lower().replace("a&g", "ag").replace("a and g", "ag")

    card_number = _card_field(card, "Card Number", "Card_Number", "card_number")
    player_name = _card_field(card, "Player", "player")
    print_run = format_print_run(_card_field(card, "Print Run", "Print_Run", "print_run"))

    # 1. Multi-card lots, breaks, digital/bunt, empty boxes/packs, reprints, proxies/customs
    m_lot = _NOISE_LOT_RE.search(t_low)
    if m_lot:
        matched_noise = m_lot.group(0).strip().lower()
        if matched_noise not in set_low and matched_noise not in sub_low:
            rejection_reasons.append(f"lot_or_non_single:{matched_noise}")

    # 2. 4-digit Year parity
    target_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", set_clean))
    allowed_years = target_years | set(re.findall(r"\b(19\d\d|20\d\d)\b", sub_combined))
    title_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", t_clean))
    if target_years:
        missing_yrs = target_years - title_years
        conflicting_yrs = title_years - allowed_years
        if missing_yrs:
            rejection_reasons.append(f"year_mismatch:{','.join(sorted(missing_yrs))}")
        elif conflicting_yrs:
            rejection_reasons.append(f"year_conflict:{','.join(sorted(conflicting_yrs))}")
        else:
            score += 15.0
            for yr in sorted(target_years):
                matched_tokens.append(f"year:{yr}")
    else:
        score += 15.0

    # 3. Player surname + first name/initial parity
    p_tokens = [
        t for t in re.findall(r"[a-z0-9]{2,}", strip_accents(player_name).lower())
        if t not in _NAME_SUFFIXES
    ]
    if p_tokens:
        last_tok = p_tokens[-1]
        has_last = bool(re.search(rf"\b{re.escape(last_tok)}\b", t_low))
        if not has_last:
            rejection_reasons.append(f"player_surname_mismatch:{last_tok}")
        else:
            matched_tokens.append(f"player:{last_tok}")
            if len(p_tokens) >= 2:
                first_tok = p_tokens[0]
                has_first = bool(
                    re.search(rf"\b{re.escape(first_tok)}\b", t_low)
                    or re.search(rf"\b{re.escape(first_tok[0])}\.?\s+{re.escape(last_tok)}\b", t_low)
                )
                if not has_first:
                    rejection_reasons.append(f"player_first_mismatch:{first_tok}")
                else:
                    matched_tokens.append(f"player:{first_tok}")
                    score += 25.0
            else:
                score += 25.0
    else:
        score += 25.0

    # 4. Exact Card Number boundary match (serial fractions & grader scores stripped first)
    cn_clean = strip_accents(card_number).strip().lstrip("#").lower()
    if cn_clean:
        scrubbed_for_cn = _strip_serials_and_grades(t_low)
        if re.search(rf"(?<![a-z0-9.])#?{re.escape(cn_clean)}(?![a-z0-9.])", scrubbed_for_cn):
            matched_tokens.append(f"card_number:{cn_clean}")
            score += 25.0
        else:
            rejection_reasons.append(f"card_number_mismatch:{cn_clean}")
    else:
        score += 25.0

    # 5. Set brand / edition tokens
    edition_ok = True
    if "TOPPS" in set_up:
        if re.search(r"\btopps\b", t_low):
            matched_tokens.append("brand:topps")
        else:
            rejection_reasons.append("missing_set_edition:topps")
            edition_ok = False
    elif re.search(r"\btopps\b", t_low) and "BOWMAN" not in set_up and "topps" not in sub_low:
        rejection_reasons.append("unexpected_set_edition:topps")
        edition_ok = False

    for kw_up, kw_words in _SET_BRAND_EDITION_GROUPS:
        in_target = kw_up in set_up
        if kw_up == "ALLEN":
            in_title = bool(re.search(r"\ballen\b|\ba\s*&\s*g\b", t_low))
        else:
            in_title = bool(re.search(rf"\b{re.escape(kw_words)}\b", t_low))
        if in_target and not in_title:
            rejection_reasons.append(f"missing_set_edition:{kw_words}")
            edition_ok = False
        elif not in_target and in_title and kw_words not in sub_low:
            rejection_reasons.append(f"unexpected_set_edition:{kw_words}")
            edition_ok = False
        elif in_target and in_title:
            matched_tokens.append(f"edition:{kw_words}")

    if edition_ok:
        score += 15.0

    # 6. Parallel / Subset / Size / Print Run parity
    variant_ok = True
    title_prs = extract_serial_denominators(t_clean)
    if print_run:
        if print_run in title_prs:
            matched_tokens.append(f"print_run:/{print_run}")
        else:
            rejection_reasons.append(f"print_run_mismatch:/{print_run}")
            variant_ok = False
    else:
        if title_prs:
            rejection_reasons.append(f"unexpected_print_run:/{','.join(sorted(title_prs))}")
            variant_ok = False

    is_base_target = (
        sub_low in ("", "base", "base set")
        and not parallel_clean
        and not print_run
    )
    set_words = set(re.findall(r"[a-z0-9]{2,}", set_low))
    if is_base_target:
        for bad_w in _NON_BASE_TOKENS:
            if bad_w in set_words or bad_w in set_low:
                continue
            if re.search(rf"\b{re.escape(bad_w)}\b", t_low):
                rejection_reasons.append(f"non_base_token:{bad_w}")
                variant_ok = False
                break
        if variant_ok:
            matched_tokens.append("variant:base")
    else:
        sub_tokens = [
            t for t in re.findall(r"[a-z0-9]{2,}", sub_low)
            if t not in _SUBSET_STOPWORDS
        ]
        for st in sub_tokens:
            if re.search(rf"\b{re.escape(st)}\b", t_low):
                matched_tokens.append(f"variant:{st}")
            else:
                rejection_reasons.append(f"subset_token_missing:{st}")
                variant_ok = False
        for excl_w in _EXCLUSIVE_FINISH_TOKENS:
            if excl_w in sub_low or excl_w in set_low:
                continue
            if re.search(rf"\b{re.escape(excl_w)}\b", t_low):
                rejection_reasons.append(f"conflicting_finish:{excl_w}")
                variant_ok = False
                break

    if variant_ok:
        score += 10.0

    # 7. Raw vs. Graded & exact Grade parity
    has_slab = bool(_SLAB_TITLE_RE.search(t_low))
    grader_pairs = extract_grader_grade_pairs(t_clean)
    grade_ok = True
    if not target_is_graded:
        if has_slab or grader_pairs:
            rejection_reasons.append("graded_slab_on_raw_target")
            grade_ok = False
        else:
            matched_tokens.append("mode:raw")
    else:
        exp_grader = _canon_grader(
            meta.get("expected_grader") or _card_field(card, "Grading_Company", "grading_company")
        )
        exp_grade = clean_grade_string(
            meta.get("expected_grade") or _card_field(card, "Graded_Grade", "graded_grade"),
            company=exp_grader,
        )
        if not has_slab and not grader_pairs:
            rejection_reasons.append("missing_graded_slab")
            grade_ok = False
        elif exp_grader and exp_grade:
            if (exp_grader, exp_grade) in grader_pairs:
                matched_tokens.append(f"grade:{exp_grader} {exp_grade}")
            else:
                has_same_grader = any(g == exp_grader for g, _ in grader_pairs) or bool(
                    re.search(rf"\b{re.escape(exp_grader.lower())}\b", t_low)
                )
                if not has_same_grader:
                    rejection_reasons.append(f"grader_mismatch:{exp_grader}")
                else:
                    rejection_reasons.append(f"grade_mismatch:{exp_grader} {exp_grade}")
                grade_ok = False
        elif exp_grader:
            has_same_grader = any(g == exp_grader for g, _ in grader_pairs) or bool(
                re.search(rf"\b{re.escape(exp_grader.lower())}\b", t_low)
            )
            if not has_same_grader:
                rejection_reasons.append(f"grader_mismatch:{exp_grader}")
                grade_ok = False
            else:
                matched_tokens.append(f"grader:{exp_grader}")
        else:
            matched_tokens.append("mode:graded")

    if grade_ok:
        score += 10.0

    is_valid = len(rejection_reasons) == 0
    if not is_valid:
        score = max(0.0, min(49.0, score - 25.0 * len(rejection_reasons)))

    return {
        "is_valid": is_valid,
        "match_score": round(score, 1),
        "value_kind": value_kind,
        "rejection_reasons": rejection_reasons,
        "matched_tokens": matched_tokens,
    }


def _parse_timestamp(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s or s.lower() in ("nan", "none", "<na>"):
        return None
    for fmt in (
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def audit_inventory_comp_accuracy(
    records: list[dict[str, Any]],
    *,
    stale_days: int = 45,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Audits inventory records for missing values, raw-vs-graded price inversions,
    stale comps (> `stale_days`), and unvalidated valuation sources.
    """
    ref_now = (now or datetime.now()).replace(tzinfo=None)
    rows = list(records or [])
    total_cards = len(rows)

    validated_count = 0
    missing_value_count = 0
    inversion_count = 0
    stale_count = 0
    unvalidated_source_count = 0
    warnings: list[dict[str, Any]] = []

    for idx, rec in enumerate(rows):
        if not isinstance(rec, Mapping):
            continue
        sku = _card_field(rec, "SKU", "sku") or f"row_{idx + 1}"
        player = _card_field(rec, "Player", "player")
        set_name = _card_field(rec, "Set", "set")
        graded = is_card_graded(rec)

        raw_val = _safe_float(
            rec.get("Ungraded") if "Ungraded" in rec else (
                rec.get("Raw_Value") if "Raw_Value" in rec else rec.get("Market_Value")
            ),
            0.0,
        )
        psa9_val = _safe_float(rec.get("Grade_9") if "Grade_9" in rec else rec.get("PSA_9"), 0.0)
        psa10_val = _safe_float(rec.get("PSA_10"), 0.0)
        bgs95_val = _safe_float(rec.get("BGS_9_5"), 0.0)
        bgs10_val = _safe_float(rec.get("BGS_10"), 0.0)
        graded_val = _safe_float(
            rec.get("Graded_Value") if "Graded_Value" in rec else rec.get("Active_Value"),
            0.0,
        )

        card_has_issue = False

        # 1. Missing value check
        if graded:
            effective_val = max(graded_val, psa10_val, psa9_val, bgs95_val, bgs10_val, _safe_float(rec.get("Market_Value"), 0.0))
        else:
            effective_val = max(raw_val, _safe_float(rec.get("Active_Value"), 0.0))

        if effective_val <= 0.0:
            missing_value_count += 1
            card_has_issue = True
            warnings.append({
                "sku": sku,
                "player": player,
                "set": set_name,
                "issue_type": "missing_value",
                "message": f"Missing {'graded' if graded else 'raw'} market valuation.",
            })

        # 2. Raw-vs-graded inversion check
        inversion_pairs: list[str] = []
        if raw_val > 0.0:
            if psa10_val > 0.0 and raw_val > psa10_val:
                inversion_pairs.append(f"Raw (${raw_val:.2f}) > PSA 10 (${psa10_val:.2f})")
            if psa9_val > 0.0 and raw_val > psa9_val:
                inversion_pairs.append(f"Raw (${raw_val:.2f}) > PSA 9 (${psa9_val:.2f})")
            if bgs95_val > 0.0 and raw_val > bgs95_val:
                inversion_pairs.append(f"Raw (${raw_val:.2f}) > BGS 9.5 (${bgs95_val:.2f})")
            if bgs10_val > 0.0 and raw_val > bgs10_val:
                inversion_pairs.append(f"Raw (${raw_val:.2f}) > BGS 10 (${bgs10_val:.2f})")

        if inversion_pairs:
            inversion_count += 1
            card_has_issue = True
            warnings.append({
                "sku": sku,
                "player": player,
                "set": set_name,
                "issue_type": "raw_graded_inversion",
                "message": "; ".join(inversion_pairs),
            })

        # 3. Stale comp check
        updated_raw = _card_field(
            rec, "Last_Updated", "Comp_Updated_At", "Valuation_Updated_At", "Price_Updated", "refreshed_at"
        )
        updated_dt = _parse_timestamp(updated_raw)
        if updated_dt is not None and (ref_now - updated_dt).days > int(stale_days):
            age_days = (ref_now - updated_dt).days
            stale_count += 1
            card_has_issue = True
            warnings.append({
                "sku": sku,
                "player": player,
                "set": set_name,
                "issue_type": "stale_comp",
                "message": f"Comp data is {age_days} days old (threshold {stale_days}d).",
            })

        # 4. Unvalidated source check
        val_src = _card_field(rec, "Valuation_Source", "Comp_Source", "Price_Source", "source")
        src_low = val_src.lower()
        if effective_val > 0.0 and (
            not src_low or any(tok in src_low for tok in _UNVALIDATED_SOURCE_TOKENS)
        ):
            unvalidated_source_count += 1
            card_has_issue = True
            warnings.append({
                "sku": sku,
                "player": player,
                "set": set_name,
                "issue_type": "unvalidated_source",
                "message": f"Valuation source '{val_src or 'blank'}' is unvalidated.",
            })

        if not card_has_issue:
            validated_count += 1

    health_score = 100.0 if total_cards == 0 else round(100.0 * validated_count / total_cards, 1)
    return {
        "total_cards": total_cards,
        "validated_count": validated_count,
        "missing_value_count": missing_value_count,
        "inversion_count": inversion_count,
        "stale_count": stale_count,
        "unvalidated_source_count": unvalidated_source_count,
        "health_score": health_score,
        "warnings": warnings,
    }
