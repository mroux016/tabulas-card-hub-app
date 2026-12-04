from __future__ import annotations
# ==============================================================================
# Core/comp_validator.py - STRICT COMP CANDIDATE VALIDATION & INVENTORY AUDIT
# ==============================================================================
import re
from datetime import datetime
from typing import Any, Mapping, Optional

from Core.config import canonical_subset_key, format_print_run, norm, strip_accents
from Core.graded_cards import (
    canonicalize_grading_company,
    clean_grade_string,
    is_card_graded,
)

__version__ = "0.27.0-sprint-a"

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
    r"\b1\s+of\s+1\b|\bone\s+of\s+one\b|\bout\s+of\s+\d{1,4}\b|"
    r"\b(?:out-of|numbered-to|to)-\d{1,4}\b)",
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
    "stained-glass", "stained", "glass", "unripped", "ripped", "rip-card", "double-rip",
    "bazooka", "a&g-back", "ag-back", "brooklyn-back", "black-border", "gold-border",
    "extended", "hot-box", "hotbox", "glow-in-the-dark", "xray", "x-ray", "nno",
    "no-number", "in-action", "golden-mirror", "true-photo", "vintage-stock",
    "printing-plate", "1-of-1", "black-finite", "gold-vinyl", "pulsar", "raywave",
    "foil-filigree", "wood", "metal", "chrome", "gold", "mini",
    "tin type", "tintype", "oversized", "jumbo", "box loader", "boxloader",
    "box topper", "tall boy", "silver portrait", "filigree",
    "framed", "relic", "autograph", "auto", "cloth",
    "silk", "glossy", "superfractor", "refractor",
    "x-fractor", "xfractor", "logofractor", "frozenfractor", "foilfractor", "prizm", "prism",
    "holo foil", "holofoil", "rainbow foil", "foil", "diamante", "confetti", "spring training",
    "companion", "image variation", "design variation", "img var",
    "ssp", "sp", "short print", "clear", "acetate", "canvas", "first card",
    "independence day", "mothers day", "fathers day", "memorial day", "camo",
    "wave", "shimmer", "mojo", "sonar", "speckle", "1 of 1",
    "blue", "green", "orange", "purple", "red", "pink", "aqua", "yellow", "black",
    "silver", "emerald", "sapphire", "foilboard", "sepia", "negative", "atomic", "lava",
    "cracked ice", "patch", "jersey", "memorabilia", "bat", "signed", "numbered", "golden",
    "geometric",
)

_EXCLUSIVE_FINISH_TOKENS: tuple[str, ...] = (
    "stained-glass", "stained", "glass", "unripped", "ripped", "rip-card", "double-rip",
    "bazooka", "a&g-back", "ag-back", "brooklyn-back", "black-border", "gold-border",
    "extended", "hot-box", "hotbox", "glow-in-the-dark", "xray", "x-ray", "nno",
    "no-number", "in-action", "golden-mirror", "true-photo", "vintage-stock",
    "printing-plate", "1-of-1", "black-finite", "gold-vinyl", "pulsar", "raywave",
    "foil-filigree", "wood", "metal", "chrome", "gold", "mini",
    "refractor", "x-fractor", "xfractor", "superfractor", "logofractor",
    "frozenfractor", "foilfractor", "filigree", "portrait", "oversized", "jumbo",
    "box loader", "boxloader", "box topper", "tall boy", "framed", "relic", "autograph", "auto",
    "tin type", "tintype", "cloth", "silk", "rip", "brooklyn",
    "glossy", "diamante", "confetti", "holofoil", "sonar", "wave", "shimmer", "mojo",
    "speckle", "camo", "acetate", "clear", "canvas", "silver", "blue", "green",
    "orange", "purple", "red", "pink", "aqua", "yellow", "black", "emerald", "sapphire",
    "foilboard", "sepia", "negative", "atomic", "lava", "cracked ice", "patch", "jersey",
    "memorabilia", "prism", "prizm",
)

# Strictly preserve "back" and "border" so Mini A&G Back / Brooklyn Back / Black Border / Gold Border stay distinct!
_SUBSET_STOPWORDS = frozenset({
    "base", "variation", "variations", "parallel", "card", "cards",
    "set", "the", "and", "of", "in", "insert", "rc", "rookie",
})

_VARIANT_BOILERPLATE_DROP = frozenset({
    "base", "set", "card", "cards", "parallel", "insert", "variation",
    "rc", "rookie", "the", "and", "of", "in",
})

# Brand/sport/set-edition words safe to strip when they appear in context_set
# (never includes variant finish words like chrome, sapphire, mini, gold, silver, foil, refractor, ag, back, border)
_STRIPPABLE_SET_BRAND_WORDS = frozenset({
    "topps", "bowman", "panini", "donruss", "upper", "deck", "fleer", "score", "leaf",
    "baseball", "football", "basketball", "hockey", "soccer", "racing",
    "stadium", "club", "heritage", "update", "series", "allen", "ginter",
    "archives", "archive", "gallery", "museum", "gypsy", "queen",
    "opening", "day", "big", "league", "finest", "inception", "sterling",
    "draft", "tier", "one", "triple", "threads", "cosmic", "select",
    "optic", "mosaic", "prizm", "holiday", "flagship", "chrome",
    "1", "2",
})

# Variant finish tokens that must NOT be stripped purely because they appear in context_set
# (e.g., "Chrome" in "2025 Topps Chrome" when text itself is "Chrome" vs "Refractor")
_PROTECTED_FINISH_WORDS = frozenset({
    "chrome", "sapphire", "mini", "gold", "silver", "foil", "refractor", "xfractor",
    "logofractor", "superfractor", "foilfractor", "frozenfractor", "prizm", "prism",
    "mosaic", "optic", "ag", "back", "border", "stained", "glass", "rip", "bazooka",
    "brooklyn", "wood", "metal", "cloth", "silk", "framed", "auto", "relic",
})

_COMPOUND_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bx[\-\s]?fractors?\b", re.IGNORECASE), " xfractor "),
    (re.compile(r"\b1\s*/\s*1\b|\b1[\-\s]+of[\-\s]+1\b|\bone[\-\s]+of[\-\s]+one\b", re.IGNORECASE), " 1of1 "),
    (re.compile(r"\bno[\-\s]+number\b|\bnno\b", re.IGNORECASE), " nonumber "),
    (re.compile(r"\bstained[\-\s]+glass\b", re.IGNORECASE), " stained glass "),
    (re.compile(r"\bglow[\-\s]+in[\-\s]+the[\-\s]+dark\b", re.IGNORECASE), " glow dark "),
    (re.compile(r"\bx[\-\s]?ray\b", re.IGNORECASE), " xray "),
    (re.compile(r"\bdouble[\-\s]+rip(?:\s+card)?\b", re.IGNORECASE), " double rip "),
    (re.compile(r"\brip[\-\s]+card\b", re.IGNORECASE), " rip "),
    (re.compile(r"\bbox[\-\s]?loader\b", re.IGNORECASE), " boxloader "),
    (re.compile(r"\btin[\-\s]?type\b", re.IGNORECASE), " tintype "),
    (re.compile(r"\bhot[\-\s]?box\b", re.IGNORECASE), " hotbox "),
    (re.compile(r"\bholo[\-\s]?foil\b", re.IGNORECASE), " holofoil "),
    (re.compile(r"\bsuper[\-\s]?fractors?\b", re.IGNORECASE), " superfractor "),
    (re.compile(r"\blogo[\-\s]?fractors?\b", re.IGNORECASE), " logofractor "),
    (re.compile(r"\bfoil[\-\s]?fractors?\b", re.IGNORECASE), " foilfractor "),
    (re.compile(r"\bfrozen[\-\s]?fractors?\b", re.IGNORECASE), " frozenfractor "),
    (re.compile(r"\bprinting[\-\s]+plates?\b", re.IGNORECASE), " printing plate "),
    (re.compile(r"\bfoil[\-\s]+filigree\b", re.IGNORECASE), " foil filigree "),
    (re.compile(r"\bgolden[\-\s]+mirror\b", re.IGNORECASE), " golden mirror "),
    (re.compile(r"\btrue[\-\s]+photo\b", re.IGNORECASE), " true photo "),
    (re.compile(r"\bvintage[\-\s]+stock\b", re.IGNORECASE), " vintage stock "),
    (re.compile(r"\bblack[\-\s]+finite\b", re.IGNORECASE), " black finite "),
    (re.compile(r"\bgold[\-\s]+vinyl\b", re.IGNORECASE), " gold vinyl "),
    (re.compile(r"\bin[\-\s]+action\b", re.IGNORECASE), " in action "),
)

_SINGULARIZE_MAP: dict[str, str] = {
    "refractors": "refractor",
    "foils": "foil",
    "prizms": "prizm",
    "prisms": "prism",
    "minis": "mini",
    "borders": "border",
    "bordered": "border",
    "backs": "back",
    "parallels": "parallel",
    "autographs": "auto",
    "autograph": "auto",
    "autos": "auto",
    "relics": "relic",
    "waves": "wave",
    "shimmers": "shimmer",
    "mosaics": "mosaic",
    "sparkles": "sparkle",
    "inserts": "insert",
    "variations": "variation",
    "xfractors": "xfractor",
    "plates": "plate",
    "mirrors": "mirror",
    "photos": "photo",
    "stripes": "stripe",
    "stars": "star",
    "diamonds": "diamond",
    "chromes": "chrome",
    "archives": "archive",
    "promos": "promo",
    "cards": "card",
}

_SCP_SPORT_WORDS = frozenset({
    "baseball", "basketball", "football", "hockey", "soccer", "racing", "formula", "f1",
})
_SCP_LEADING_BOILERPLATE = _SCP_SPORT_WORDS | frozenset({"non", "sport", "cards", "card"})
_SCP_FLAGSHIP_SERIES_NUMS = frozenset({"1", "2", "one", "two"})
_SCP_FLAGSHIP_BRAND_SETS: tuple[frozenset[str], ...] = (
    frozenset({"topps"}),
    frozenset({"upper", "deck"}),
    frozenset({"donruss"}),
    frozenset({"score"}),
    frozenset({"fleer"}),
)
_SCP_SET_DROP_STOPWORDS = _SCP_LEADING_BOILERPLATE | frozenset({"and", "the", "of", "set", "base"})
_SCP_SUBSET_DROP_STOPWORDS = frozenset({
    "base", "set", "card", "cards", "and", "the", "of", "in", "parallel", "variation",
})

_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})

_UNVALIDATED_SOURCE_TOKENS = (
    "uncomped", "proxy", "estimated", "estimate", "unknown", "heuristic",
    "fallback", "manual_unverified", "unverified", "none",
)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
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
            if s and s.lower() not in ("nan", "none", "<na>", "null"):
                return s
    return ""


def _first_positive_float(card: Mapping[str, Any], *keys: str) -> float:
    for key in keys:
        if key in card:
            v = _safe_float(card.get(key), 0.0)
            if v > 0.0:
                return v
    return 0.0


_MARKETPLACE_SOURCE_BRACKET_RE = re.compile(
    r"\[\s*(?:ebay|pwcc|goldin(?:\s+auctions?)?|heritage(?:\s+auctions?)?|"
    r"fanatics(?:\s+collect)?|comc|myslabs|alt|amazon|pristine(?:\s+auctions?)?|"
    r"stockx|mercari|tcgplayer|whatnot|collectable|beckett\s+marketplace)\s*\]",
    re.IGNORECASE,
)
_MARKETPLACE_BRACKET_LABELS = frozenset({
    "ebay", "pwcc", "goldin", "goldin auction", "goldin auctions",
    "heritage", "heritage auction", "heritage auctions",
    "fanatics", "fanatics collect", "comc", "myslabs", "alt",
    "amazon", "pristine", "pristine auction", "pristine auctions",
    "stockx", "mercari", "tcgplayer", "whatnot", "collectable",
    "beckett", "beckett marketplace",
})


def _strip_marketplace_source_brackets(text: str) -> str:
    return re.sub(r"\s{2,}", " ", _MARKETPLACE_SOURCE_BRACKET_RE.sub(" ", str(text or ""))).strip()


def _canon_grader(raw: str) -> str:
    up = canonicalize_grading_company(raw).upper()
    if up in ("HGA", "TAG", "BCCG", "GMA", "ISA", "KSA"):
        return up
    return up


def _contains_token_phrase(text: str, phrase: str) -> bool:
    """
    Word/hyphen-boundary-safe phrase check (never bare substring `in`).
    Matches spaces and hyphens interchangeably inside multi-word phrases.
    """
    t = strip_accents(str(text or "")).lower()
    p = strip_accents(str(phrase or "")).strip().lower()
    if not t or not p:
        return False
    parts = [re.escape(seg) for seg in re.split(r"[\s\-]+", p) if seg]
    if not parts:
        return False
    pattern = r"(?<![a-z0-9])" + r"[\s\-]+".join(parts) + r"(?![a-z0-9])"
    return bool(re.search(pattern, t))


def extract_serial_denominators(text: str) -> set[str]:
    """Extracts serial-number denominators (e.g. '25', '99', '1') while ignoring full dates."""
    s = _FULL_DATE_RE.sub(" ", str(text or "").strip().lower())
    found: set[str] = set()
    if not s:
        return found
    if re.search(r"\b1\s*/\s*1\b|\b1[\-\s]+of[\-\s]+1\b|\bone[\-\s]+of[\-\s]+one\b", s):
        found.add("1")
    for m in re.finditer(
        r"(?:#\s*/\s*|(?:\b\d{1,4}\s*/\s*)|(?<!\w)/\s*|\bout\s+of\s+|\b(?:out-of|numbered-to|to)-)(\d{1,4})\b",
        s,
    ):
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


# ==============================================================================
# UNIFIED SMART TOKEN-SET VARIANT MATCHER
# ==============================================================================
def normalize_variant_tokens(
    text: str,
    *,
    context_set: str = "",
    context_year: str = "",
    context_player: str = "",
    context_card_num: str = "",
) -> frozenset[str]:
    """
    Normalizes a subset/parallel/variant string into a canonical frozenset of tokens.
    - Strips accents, lowercases, normalizes canonical compound spellings.
    - Strips serial fraction patterns (`/50`, `12/50`, `#/25`, `out of 50`) while normalizing `1/1` -> `1of1`.
    - Strips redundant context tokens (year, set-brand words, player, card number) without
      stripping legitimate variant words (e.g. preserves `ag` in `Mini A&G Back`, `chrome` in `Chrome`).
    - Singularizes common parallel nouns and drops boilerplate (`base`, `set`, `card`, etc.).
    - Strictly preserves `back` and `border`.
    """
    s = strip_accents(str(text or "")).lower().strip()
    if not s:
        return frozenset()

    # 1. Remove brackets/quotes while keeping inner text
    s = s.replace("[", " ").replace("]", " ").replace("(", " ").replace(")", " ")

    # 2. Strip leading context_set phrase before A&G / Allen & Ginter compound normalization
    #    so "[2026 Topps Allen & Ginter Mini A&G Back]" strips "2026 topps allen & ginter"
    #    but preserves "a&g" -> "ag" in "Mini A&G Back"!
    ctx_set_clean = strip_accents(str(context_set or "")).lower().strip()
    ctx_years: set[str] = set(re.findall(r"\b(19\d\d|20\d\d)\b", ctx_set_clean))
    if context_year:
        ctx_years.update(re.findall(r"\b(19\d\d|20\d\d)\b", str(context_year)))

    if ctx_set_clean:
        # Try stripping exact set phrase or set phrase without sport word from start of s
        set_variants = [ctx_set_clean]
        no_sport = re.sub(r"\b(?:baseball|football|basketball|hockey|soccer|racing)\b", "", ctx_set_clean).strip()
        no_sport = re.sub(r"\s+", " ", no_sport)
        if no_sport and no_sport not in set_variants:
            set_variants.append(no_sport)
        for sv in sorted(set_variants, key=len, reverse=True):
            if sv and s.startswith(sv) and len(s) > len(sv):
                remainder = s[len(sv):].lstrip(" -:/|")
                if remainder:
                    s = remainder
                    break

    # 3. Normalize 1/1 -> 1of1 BEFORE stripping general serial fractions
    s = re.sub(r"\b1\s*/\s*1\b|\b1[\-\s]+of[\-\s]+1\b|\bone[\-\s]+of[\-\s]+one\b", " 1of1 ", s)
    # Strip other serial fraction patterns (/50, 12/50, #/25, out of 50, out-of-50)
    s = _FULL_DATE_RE.sub(" ", s)
    s = _SERIAL_FRACTION_RE.sub(" ", s)

    # 4. Normalize A&G / Allen & Ginter -> ag (only in variant/back context or explicit a&g)
    s = re.sub(r"\ba\s*&\s*g\b|\ba\s+and\s+g\b|\ba[\-\s]+g(?=\s*[\-\s]+back\b)", " ag ", s)
    if not ctx_set_clean or "allen" not in ctx_set_clean:
        s = re.sub(r"\ballen\s*(?:&|and)\s*ginter\b", " ag ", s)
    else:
        # If Allen & Ginter appears right before "back" (e.g. "Mini Allen & Ginter Back"), keep as "ag back"
        s = re.sub(r"\ballen\s*(?:&|and)\s*ginter(?=\s+back\b)", " ag ", s)

    # 5. Canonical compound spelling normalizations
    for pat, repl in _COMPOUND_REPLACEMENTS:
        s = pat.sub(repl, s)

    # 6. Strip context year, player, and card number tokens
    ctx_player_tokens = {
        t for t in re.findall(r"[a-z0-9]{2,}", strip_accents(str(context_player or "")).lower())
        if t not in _NAME_SUFFIXES
    }
    ctx_cnum = strip_accents(str(context_card_num or "")).strip().lstrip("#").lower()
    ctx_cnum_norm = re.sub(r"[^a-z0-9]+", "", ctx_cnum)

    # Context set words eligible for stripping (exclude protected finish words!)
    ctx_set_words = set(re.findall(r"[a-z0-9]+", ctx_set_clean))
    strippable_ctx_words = (ctx_set_words - _PROTECTED_FINISH_WORDS) | ctx_years

    # Split remaining text into alphanumeric tokens
    raw_tokens = re.findall(r"[a-z0-9]+", s)

    result: set[str] = set()
    for tok in raw_tokens:
        tok = _SINGULARIZE_MAP.get(tok, tok)
        if not tok:
            continue
        if tok in _VARIANT_BOILERPLATE_DROP:
            continue
        if tok in ctx_years:
            continue
        if ctx_player_tokens and tok in ctx_player_tokens:
            continue
        if ctx_cnum_norm and tok == ctx_cnum_norm:
            continue
        if tok in strippable_ctx_words and tok in _STRIPPABLE_SET_BRAND_WORDS:
            continue
        result.add(tok)

    return frozenset(result)


def compare_variant_tokens(
    target_subset: str,
    candidate_variant: str,
    *,
    target_print_run: str = "",
    candidate_print_run: str = "",
    context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Symmetric token-set + print-run comparison between a target subset/parallel
    and a candidate variant string (e.g. bracketed `[Variant]` or URL `rem_slug`).
    """
    ctx = dict(context or {})
    ctx_set = str(ctx.get("set") or ctx.get("set_name") or "").strip()
    ctx_year = str(ctx.get("year") or "").strip()
    ctx_player = str(ctx.get("player") or ctx.get("player_name") or "").strip()
    ctx_cnum = str(ctx.get("card_num") or ctx.get("card_number") or "").strip()

    # 1. Print-run parity extraction (explicit args + embedded serial fractions)
    target_prs: set[str] = set(extract_serial_denominators(target_subset))
    t_pr = format_print_run(target_print_run)
    if t_pr:
        target_prs.add(t_pr)

    cand_prs: set[str] = set(extract_serial_denominators(candidate_variant))
    c_pr_raw = str(candidate_print_run or "").strip()
    if c_pr_raw:
        for part in c_pr_raw.split(","):
            c_pr = format_print_run(part)
            if c_pr:
                cand_prs.add(c_pr)

    # 2. Token normalization
    target_tokens = set(
        normalize_variant_tokens(
            target_subset,
            context_set=ctx_set,
            context_year=ctx_year,
            context_player=ctx_player,
            context_card_num=ctx_cnum,
        )
    )
    candidate_tokens = set(
        normalize_variant_tokens(
            candidate_variant,
            context_set=ctx_set,
            context_year=ctx_year,
            context_player=ctx_player,
            context_card_num=ctx_cnum,
        )
    )

    # If both sides agree on print run /1, treat "1of1" as satisfied by print-run parity
    eff_target = set(target_tokens)
    eff_cand = set(candidate_tokens)
    if target_prs == {"1"} and cand_prs == {"1"}:
        eff_target.discard("1of1")
        eff_cand.discard("1of1")

    extra_tokens = eff_cand - eff_target
    missing_tokens = eff_target - eff_cand

    reasons: list[str] = []
    if target_prs != cand_prs:
        if target_prs and not cand_prs:
            reasons.append(f"print_run_missing:/{','.join(sorted(target_prs))}")
        elif cand_prs and not target_prs:
            reasons.append(f"unexpected_print_run:/{','.join(sorted(cand_prs))}")
        else:
            reasons.append(
                f"print_run_mismatch:/{','.join(sorted(target_prs))}!=/ {','.join(sorted(cand_prs))}".replace("!=/ ", "!=/")
            )

    if extra_tokens:
        reasons.append(f"extra_tokens:{','.join(sorted(extra_tokens))}")
    if missing_tokens:
        reasons.append(f"missing_tokens:{','.join(sorted(missing_tokens))}")

    is_match = len(reasons) == 0
    return {
        "is_match": is_match,
        "match_kind": "EXACT" if is_match else "MISMATCH",
        "target_tokens": target_tokens,
        "candidate_tokens": candidate_tokens,
        "extra_tokens": extra_tokens,
        "missing_tokens": missing_tokens,
        "reason": "; ".join(reasons),
    }


def is_unqualified_flagship_set(target_set: str, target_subset: str = "") -> bool:
    """
    Returns True when `target_set` is an unqualified Flagship set such as
    '2026 Topps Baseball' or '2024 Topps' (i.e. does NOT specify Series 1/2,
    Update, Chrome, Heritage, Allen & Ginter, etc.).
    """
    set_clean = strip_accents(str(target_set or "")).lower().strip()
    if not set_clean:
        return False
    set_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", set_clean))
    set_tokens = {
        _SINGULARIZE_MAP.get(t, t)
        for t in re.findall(r"[a-z0-9]+", set_clean)
        if t and t not in _SCP_SET_DROP_STOPWORDS
    }
    core_tokens = frozenset(set_tokens - set_years - {"flagship"})
    if core_tokens not in _SCP_FLAGSHIP_BRAND_SETS:
        return False
    sub_clean = strip_accents(str(target_subset or "")).lower().strip()
    sub_tokens = {
        _SINGULARIZE_MAP.get(t, t)
        for t in re.findall(r"[a-z0-9]+", sub_clean)
        if t and t not in _SCP_SUBSET_DROP_STOPWORDS
    }
    if {"series", "update"} & sub_tokens:
        return False
    return True


def compare_sportscardspro_set_slug(
    target_set: str,
    target_subset: str,
    candidate_set_slug: str,
) -> dict[str, Any]:
    """
    Strictly validates a SportsCardsPro `<set_slug>` segment (e.g.
    `baseball-cards-2026-topps-real-one-relic` vs `baseball-cards-2026-topps-series-2`)
    against the card's `target_set` and `target_subset`.

    - Strips leading sport-card boilerplate (`baseball`, `basketball`, `football`,
      `hockey`, `soccer`, `racing`, `formula`, `f1`, `non-sport`, `cards`, `card`).
    - Strips tokens matching the card's normalized `target_set` + `target_subset` + year.
    - Allows benign Flagship series qualifiers (`series`, `1`, `2`, `one`, `two`)
      ONLY when `target_set` is an unqualified Flagship set AND `series` is present
      in `candidate_set_slug` (preventing `real-one-relic` or `tier-one` from leaking).
    - Hard-rejects (`MISMATCH`) whenever `candidate_set_slug` has ANY unexplained
      extra tokens (e.g. `real-one-relic`, `relic`, `auto`, `chrome`, `heritage`,
      `holiday`, `update`, `celebracion`, `all-star`, `rookie-cup`, `silver-pack`,
      `1990`, `now`, `mini`, `insert`, `promo`, etc.) unless explicitly present in
      `target_set` or `target_subset`.
    """
    raw_slug = strip_accents(str(candidate_set_slug or "")).strip().lower()
    if not raw_slug:
        return {
            "is_match": False,
            "match_kind": "MISMATCH",
            "extra_tokens": set(),
            "missing_tokens": set(),
            "matched_subset_tokens": set(),
            "reason": "empty_set_slug",
        }

    set_clean = strip_accents(str(target_set or "")).strip().lower()
    sub_clean = strip_accents(str(target_subset or "")).strip().lower()

    raw_cand_tokens = [t for t in re.findall(r"[a-z0-9]+", raw_slug) if t]

    # Record leading sport word (before stripping boilerplate) to catch cross-sport mismatches
    cand_sport = ""
    idx_lead = 0
    while idx_lead < len(raw_cand_tokens) and raw_cand_tokens[idx_lead] in _SCP_LEADING_BOILERPLATE:
        if not cand_sport and raw_cand_tokens[idx_lead] in _SCP_SPORT_WORDS:
            cand_sport = raw_cand_tokens[idx_lead]
        idx_lead += 1
    trimmed_cand_tokens = raw_cand_tokens[idx_lead:]

    target_set_raw_tokens = [t for t in re.findall(r"[a-z0-9]+", set_clean) if t]
    target_sports = {t for t in target_set_raw_tokens if t in _SCP_SPORT_WORDS}

    reasons: list[str] = []
    if cand_sport and target_sports and cand_sport not in target_sports:
        reasons.append(f"sport_mismatch:{cand_sport}")

    # Normalize & singularize candidate tokens (dropping connector "and")
    cand_tokens_list: list[str] = []
    for tok in trimmed_cand_tokens:
        if tok == "and":
            continue
        norm_t = _SINGULARIZE_MAP.get(tok, tok)
        if norm_t:
            cand_tokens_list.append(norm_t)
    cand_token_set = set(cand_tokens_list)

    # 4-digit year parity
    target_set_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", set_clean))
    target_sub_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", sub_clean))
    cand_years = set(re.findall(r"\b(19\d\d|20\d\d)\b", raw_slug))

    if target_set_years:
        missing_yrs = target_set_years - cand_years
        if missing_yrs:
            reasons.append(f"year_mismatch:{','.join(sorted(missing_yrs))}")
        conflict_yrs = cand_years - (target_set_years | target_sub_years)
        if conflict_yrs:
            reasons.append(f"year_conflict:{','.join(sorted(conflict_yrs))}")

    # Normalize target_set and target_subset tokens
    target_set_tokens = {
        _SINGULARIZE_MAP.get(t, t)
        for t in target_set_raw_tokens
        if t and t not in _SCP_SET_DROP_STOPWORDS
    } | target_set_years

    target_sub_raw_tokens = [t for t in re.findall(r"[a-z0-9]+", sub_clean) if t]
    target_subset_tokens = {
        _SINGULARIZE_MAP.get(t, t)
        for t in target_sub_raw_tokens
        if t and t not in _SCP_SUBSET_DROP_STOPWORDS
    } | target_sub_years

    # Allow benign Flagship series qualifiers ONLY for unqualified Flagship sets
    # AND ONLY when "series" appears in candidate_set_slug alongside 1/2/one/two.
    benign_flagship_tokens: set[str] = set()
    if is_unqualified_flagship_set(set_clean, sub_clean) and "series" in cand_tokens_list:
        benign_flagship_tokens.add("series")
        for i, tok in enumerate(cand_tokens_list):
            if tok == "series" and i + 1 < len(cand_tokens_list):
                nxt = cand_tokens_list[i + 1]
                if nxt in _SCP_FLAGSHIP_SERIES_NUMS:
                    benign_flagship_tokens.add(nxt)

    allowed_tokens = target_set_tokens | target_subset_tokens | benign_flagship_tokens
    extra_tokens = cand_token_set - allowed_tokens
    matched_subset_tokens = (cand_token_set - target_set_tokens - benign_flagship_tokens) & target_subset_tokens

    # Required target_set tokens (allow omitting "topps" only when another distinct brand token is present)
    required_set_tokens = set(target_set_tokens) - {"flagship"}
    if "topps" in required_set_tokens and len(required_set_tokens - target_set_years) >= 2:
        if (required_set_tokens - {"topps"}) <= cand_token_set:
            required_set_tokens.discard("topps")
    missing_tokens = required_set_tokens - cand_token_set

    if extra_tokens:
        reasons.append(f"extra_set_slug_tokens:{','.join(sorted(extra_tokens))}")
    if missing_tokens:
        reasons.append(f"missing_set_slug_tokens:{','.join(sorted(missing_tokens))}")

    is_match = len(reasons) == 0
    return {
        "is_match": is_match,
        "match_kind": "EXACT" if is_match else "MISMATCH",
        "extra_tokens": extra_tokens,
        "missing_tokens": missing_tokens,
        "matched_subset_tokens": matched_subset_tokens,
        "reason": "; ".join(reasons),
    }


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

    t_clean = _strip_marketplace_source_brackets(strip_accents(str(candidate_title or "")).strip())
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
        if not _contains_token_phrase(set_low, matched_noise) and not _contains_token_phrase(sub_low, matched_noise):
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
    elif re.search(r"\btopps\b", t_low) and "BOWMAN" not in set_up and not _contains_token_phrase(sub_low, "topps"):
        rejection_reasons.append("unexpected_set_edition:topps")
        edition_ok = False

    unqualified_flagship = is_unqualified_flagship_set(set_clean, sub_combined)
    for kw_up, kw_words in _SET_BRAND_EDITION_GROUPS:
        in_target = kw_up in set_up
        if kw_up == "ALLEN":
            in_title = bool(re.search(r"\ballen\b|\ba\s*&\s*g\b", t_low))
        else:
            in_title = _contains_token_phrase(t_low, kw_words)
        if in_target and not in_title:
            rejection_reasons.append(f"missing_set_edition:{kw_words}")
            edition_ok = False
        elif not in_target and in_title and not _contains_token_phrase(sub_low, kw_words):
            if unqualified_flagship and kw_up in ("SERIES 1", "SERIES 2"):
                matched_tokens.append(f"edition:{kw_words}")
            else:
                rejection_reasons.append(f"unexpected_set_edition:{kw_words}")
                edition_ok = False
        elif in_target and in_title:
            matched_tokens.append(f"edition:{kw_words}")

    if edition_ok:
        score += 15.0

    # 6. Parallel / Subset / Size / Print Run parity (boundary-safe + bracket-aware)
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

    # If the listing title contains explicit [Variant] brackets, validate via compare_variant_tokens
    bracket_parts = [
        bp_s for bp_s in re.findall(r"\[([^\]]+)\]", t_clean)
        if re.sub(r"\s+", " ", bp_s.strip().lower()) not in _MARKETPLACE_BRACKET_LABELS
    ]
    if bracket_parts:
        bracket_cmp = compare_variant_tokens(
            sub_combined,
            " ".join(bracket_parts),
            target_print_run=print_run,
            candidate_print_run=",".join(sorted(title_prs)),
            context={"set": set_clean, "player": player_name, "card_num": card_number},
        )
        if not bracket_cmp["is_match"]:
            rejection_reasons.append(f"variant_bracket_mismatch:{bracket_cmp['reason']}")
            variant_ok = False

    is_base_target = (
        sub_low in ("", "base", "base set")
        and not parallel_clean
        and not print_run
    )
    if is_base_target:
        for bad_w in _NON_BASE_TOKENS:
            if _contains_token_phrase(set_low, bad_w):
                continue
            if _contains_token_phrase(t_low, bad_w):
                rejection_reasons.append(f"non_base_token:{bad_w}")
                variant_ok = False
                break
        if variant_ok:
            matched_tokens.append("variant:base")
    else:
        sub_tokens = [
            _SINGULARIZE_MAP.get(t, t)
            for t in re.findall(r"[a-z0-9]{2,}", sub_low)
            if t not in _SUBSET_STOPWORDS
        ]
        t_norm_for_sub = re.sub(r"\ba\s*&\s*g\b|\ba\s+and\s+g\b", " ag ", t_low)
        t_norm_tokens = {
            _SINGULARIZE_MAP.get(t, t) for t in re.findall(r"[a-z0-9]+", t_norm_for_sub)
        }
        for st in sub_tokens:
            if st in t_norm_tokens or _contains_token_phrase(t_norm_for_sub, st):
                matched_tokens.append(f"variant:{st}")
            else:
                rejection_reasons.append(f"subset_token_missing:{st}")
                variant_ok = False
        for excl_w in _EXCLUSIVE_FINISH_TOKENS:
            if _contains_token_phrase(sub_low, excl_w) or _contains_token_phrase(set_low, excl_w):
                continue
            if _contains_token_phrase(t_low, excl_w):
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
    if not s or s.lower() in ("nan", "none", "<na>", "null"):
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


def _build_audit_comp_keys(rec: Mapping[str, Any]) -> list[str]:
    """Builds candidate Comp_Key lookup keys matching `Core.market_engine.build_comp_key`."""
    keys: list[str] = []
    explicit_ck = _card_field(rec, "Comp_Key", "comp_key")
    if explicit_ck:
        keys.append(explicit_ck)

    set_val = _card_field(rec, "Set", "set_name", "set")
    sub_val = _card_field(rec, "Subset", "subset") or "Base"
    cnum_val = _card_field(rec, "Card Number", "Card_Number", "card_number")
    player_val = _card_field(rec, "Player", "player")
    pr_val = format_print_run(_card_field(rec, "Print Run", "Print_Run", "print_run"))

    s_k = norm(set_val)
    sub_k = canonical_subset_key(sub_val, set_val)
    cn_k = norm(cnum_val.lstrip("#"))
    p_k = norm(player_val)

    if pr_val:
        keys.append(f"{s_k}|{sub_k}|{cn_k}|{p_k}|/{pr_val}")
    keys.append(f"{s_k}|{sub_k}|{cn_k}|{p_k}")
    return keys


def audit_inventory_comp_accuracy(
    records: list[dict[str, Any]],
    *,
    stale_days: int = 45,
    now: Optional[datetime] = None,
    overrides: Optional[dict[str, Any]] = None,
    market_comps_by_key: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Audits inventory records for missing values, raw-vs-graded price inversions,
    stale comps (> `stale_days`), unvalidated valuation sources, and unallocated
    sibling copies (`SIBLING_UNALLOCATED`).

    Supports canonical `Inventory.csv` columns (`Raw_Price`, `PSA_9_Price`, `PSA_10_Price`,
    `BGS_9_5_Price`, `Est_Graded_PSA`, `Est_Graded_BGS`, `Rec_Sale_Price`, `Valuation_Source`)
    as well as legacy/Market_Comps column names (`Ungraded`, `Grade_9`, `PSA_10`, etc.).
    """
    ref_now = (now or datetime.now()).replace(tzinfo=None)
    rows = list(records or [])
    total_cards = len(rows)

    overrides_map = overrides if isinstance(overrides, Mapping) else {}
    manual_values_map = (
        overrides_map.get("manual_values")
        if isinstance(overrides_map.get("manual_values"), Mapping)
        else {}
    )
    custom_comps_map = (
        overrides_map.get("custom_comps")
        if isinstance(overrides_map.get("custom_comps"), Mapping)
        else {}
    )
    comps_map = market_comps_by_key if isinstance(market_comps_by_key, Mapping) else {}

    missing_value_count = 0
    inversion_count = 0
    stale_count = 0
    unvalidated_source_count = 0
    sibling_unallocated_count = 0
    warnings: list[dict[str, Any]] = []

    def _make_warning(
        *,
        sku: str,
        set_name: str,
        card_number: str,
        player: str,
        subset: str,
        issue_type: str,
        severity: str,
        message: str,
    ) -> dict[str, Any]:
        return {
            "sku": sku,
            "set_name": set_name,
            "set": set_name,
            "card_number": card_number,
            "player": player,
            "subset": subset,
            "issue_type": issue_type,
            "severity": severity,
            "message": message,
        }

    # Track per-row issue state and active sibling groups for SIBLING_UNALLOCATED check
    row_states: list[dict[str, Any]] = []
    sibling_groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}

    for idx, rec in enumerate(rows):
        if not isinstance(rec, Mapping):
            continue
        sku = _card_field(rec, "SKU", "sku") or f"row_{idx + 1}"
        player = _card_field(rec, "Player", "player")
        set_name = _card_field(rec, "Set", "set_name", "set")
        subset = _card_field(rec, "Subset", "subset") or "Base"
        card_number = _card_field(rec, "Card Number", "Card_Number", "card_number").lstrip("#")
        status_low = _card_field(rec, "Status", "status").lower()
        graded = is_card_graded(rec)
        grading_co = canonicalize_grading_company(_card_field(rec, "Grading_Company", "grading_company")) if graded else ""
        graded_grade = clean_grade_string(_card_field(rec, "Graded_Grade", "graded_grade"), company=grading_co) if graded else ""

        # Read real Inventory.csv columns first, with backward-compatible fallback to Market_Comps.csv columns
        raw_val = _first_positive_float(
            rec, "Raw_Price", "Ungraded", "Raw_Value", "Market_Value", "Rec_Sale_Price"
        )
        psa9_val = _first_positive_float(rec, "PSA_9_Price", "Grade_9", "PSA_9")
        psa10_val = _first_positive_float(rec, "PSA_10_Price", "PSA_10")
        est_psa_val = _first_positive_float(rec, "Est_Graded_PSA")
        bgs95_val = _first_positive_float(rec, "BGS_9_5_Price", "BGS_9_5")
        bgs10_val = _first_positive_float(rec, "BGS_10_Price", "BGS_10")
        est_bgs_val = _first_positive_float(rec, "Est_Graded_BGS")
        graded_val = _first_positive_float(rec, "Graded_Value", "Active_Value")
        active_val_field = _first_positive_float(rec, "Active_Value")

        val_src = _card_field(rec, "Valuation_Source", "Comp_Source", "Price_Source", "source")
        override_updated_at = ""

        # Merge SKU overrides (honoring newer updated_at if both manual_values and custom_comps exist)
        manual_ov = manual_values_map.get(sku) if isinstance(manual_values_map.get(sku), Mapping) else None
        custom_ov = custom_comps_map.get(sku) if isinstance(custom_comps_map.get(sku), Mapping) else None

        use_custom = False
        use_manual = False
        if custom_ov and manual_ov:
            if str(custom_ov.get("updated_at") or "") >= str(manual_ov.get("updated_at") or ""):
                use_custom = True
            else:
                use_manual = True
        elif custom_ov:
            use_custom = True
        elif manual_ov:
            use_manual = True

        override_effective_val = 0.0
        if use_custom and custom_ov:
            override_effective_val = _safe_float(custom_ov.get("effective_value"), 0.0)
            val_src = _card_field(custom_ov, "source") or "Comp: Custom Comp"
            override_updated_at = _card_field(custom_ov, "updated_at")
        elif use_manual and manual_ov:
            manual_amt = _safe_float(manual_ov.get("amount"), 0.0)
            override_effective_val = manual_amt
            val_src = _card_field(manual_ov, "source") or "Manual Entry"
            override_updated_at = _card_field(manual_ov, "updated_at")
            ctx = _card_field(manual_ov, "grade_context").lower()
            if ctx == "raw" or not ctx:
                raw_val = manual_amt
            elif "psa" in ctx:
                psa10_val = manual_amt
            elif "bgs" in ctx:
                bgs95_val = manual_amt

        if graded:
            effective_val = max(
                override_effective_val,
                graded_val,
                psa10_val,
                psa9_val,
                est_psa_val,
                bgs95_val,
                bgs10_val,
                est_bgs_val,
                _safe_float(rec.get("Market_Value"), 0.0),
                _safe_float(rec.get("Rec_Sale_Price"), 0.0),
            )
        else:
            effective_val = max(override_effective_val, raw_val, active_val_field)

        card_has_issue = False

        # 1. Missing value check
        if effective_val <= 0.0:
            missing_value_count += 1
            card_has_issue = True
            warnings.append(
                _make_warning(
                    sku=sku,
                    set_name=set_name,
                    card_number=card_number,
                    player=player,
                    subset=subset,
                    issue_type="missing_value",
                    severity="error",
                    message=f"Missing {'graded' if graded else 'raw'} market valuation.",
                )
            )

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
            warnings.append(
                _make_warning(
                    sku=sku,
                    set_name=set_name,
                    card_number=card_number,
                    player=player,
                    subset=subset,
                    issue_type="raw_graded_inversion",
                    severity="error",
                    message="; ".join(inversion_pairs),
                )
            )

        # 3. Stale comp check (direct record field -> override updated_at -> market_comps_by_key lookup)
        updated_raw = _card_field(
            rec, "Last_Updated", "Comp_Updated_At", "Valuation_Updated_At", "Price_Updated", "refreshed_at"
        )
        if not updated_raw and override_updated_at:
            updated_raw = override_updated_at
        if not updated_raw and comps_map:
            for cand_ck in _build_audit_comp_keys(rec):
                comp_entry = comps_map.get(cand_ck)
                if isinstance(comp_entry, Mapping):
                    updated_raw = _card_field(
                        comp_entry, "Last_Updated", "Comp_Updated_At", "updated_at", "refreshed_at"
                    )
                    if updated_raw:
                        break
        updated_dt = _parse_timestamp(updated_raw)
        if updated_dt is not None and (ref_now - updated_dt).days > int(stale_days):
            age_days = (ref_now - updated_dt).days
            stale_count += 1
            card_has_issue = True
            warnings.append(
                _make_warning(
                    sku=sku,
                    set_name=set_name,
                    card_number=card_number,
                    player=player,
                    subset=subset,
                    issue_type="stale_comp",
                    severity="warning",
                    message=f"Comp data is {age_days} days old (threshold {stale_days}d).",
                )
            )

        # 4. Unvalidated source check
        src_low = val_src.lower()
        if effective_val > 0.0 and (
            not src_low or any(tok in src_low for tok in _UNVALIDATED_SOURCE_TOKENS)
        ):
            unvalidated_source_count += 1
            card_has_issue = True
            warnings.append(
                _make_warning(
                    sku=sku,
                    set_name=set_name,
                    card_number=card_number,
                    player=player,
                    subset=subset,
                    issue_type="unvalidated_source",
                    severity="warning",
                    message=f"Valuation source '{val_src or 'blank'}' is unvalidated.",
                )
            )

        state = {
            "sku": sku,
            "set_name": set_name,
            "card_number": card_number,
            "player": player,
            "subset": subset,
            "effective_val": effective_val,
            "src_low": src_low,
            "card_has_issue": card_has_issue,
        }
        row_states.append(state)

        # Collect active (non-Sold) records for sibling unallocated detection
        if status_low != "sold" and (set_name or player or card_number):
            sib_key = (
                norm(set_name),
                canonical_subset_key(subset, set_name),
                norm(card_number),
                norm(player),
                "1" if graded else "0",
                grading_co.lower(),
                graded_grade.lower(),
            )
            sibling_groups.setdefault(sib_key, []).append(state)

    # 5. SIBLING_UNALLOCATED check across active non-Sold copies
    for grp in sibling_groups.values():
        if len(grp) < 2:
            continue
        valued = [st for st in grp if st["effective_val"] > 0.0]
        unallocated = [
            st for st in grp
            if st["effective_val"] <= 0.0
            or (st["effective_val"] <= 0.0 and st["src_low"] in ("", "uncomped"))
        ]
        if valued and unallocated:
            for st in unallocated:
                sibling_unallocated_count += 1
                st["card_has_issue"] = True
                warnings.append(
                    _make_warning(
                        sku=st["sku"],
                        set_name=st["set_name"],
                        card_number=st["card_number"],
                        player=st["player"],
                        subset=st["subset"],
                        issue_type="SIBLING_UNALLOCATED",
                        severity="warning",
                        message=(
                            f"Unallocated sibling copy: {len(valued)} of {len(grp)} active copies "
                            f"are valued while {len(unallocated)} copy/copies have $0."
                        ),
                    )
                )

    validated_count = sum(1 for st in row_states if not st["card_has_issue"])
    health_score = 100.0 if total_cards == 0 else round(100.0 * validated_count / total_cards, 1)
    return {
        "total_cards": total_cards,
        "validated_count": validated_count,
        "missing_value_count": missing_value_count,
        "inversion_count": inversion_count,
        "stale_count": stale_count,
        "unvalidated_source_count": unvalidated_source_count,
        "sibling_unallocated_count": sibling_unallocated_count,
        "health_score": health_score,
        "warnings": warnings,
    }
