from __future__ import annotations

"""
Core/parallel_inference.py — Card ID v2 Zero-Shot Parallel Inference Engine.

Provides:
  - Externalized Color x Finish parallel taxonomy decomposition (`Core/parallel_taxonomy.json`)
  - Structured patch embedding extraction (`PatchEmbeddingExtractor`) supporting:
      1. Optional injected `backend_fn`
      2. Frozen DINOv2 ONNX (`DmlExecutionProvider` -> `CPUExecutionProvider`, never assuming CUDA)
      3. Fast deterministic offline lightweight patch extractor (<5 ms/card, zero downloads)
  - Zero-shot parallel ranking (`ZeroShotParallelInferencer`) fusing:
      1. `interior_sim` (player photo identity anchor)
      2. `direct_sim` (when Player A has a direct reference for candidate P)
      3. `style_delta_sim` (cross-player border patch delta `v_{A,Base} + mean_i(v_{i,P} - v_{i,Base})`)
      4. `factorized_score` (conjunction-aware Color x Finish compositional match)
      5. Optional `prototype_sim` via `LocalScannerPrototypeBank.score_subset(...)`
"""

import contextlib
import hashlib
import json
import math
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

import cv2
import numpy as np

import Core.config
from Core.compute_backend import dml_inference_guard

try:
    from PIL import Image
except Exception:  # pragma: no cover - Pillow is always installed in project env
    Image = None  # type: ignore[assignment]

__version__ = "2.0.0-phase0"

DEFAULT_TAXONOMY_PATH = Path(__file__).resolve().parent / "parallel_taxonomy.json"
DEFAULT_RARITY_PRIOR_MAX_DELTA: float = 0.10

SUBSET_TIER_BASE = 0
SUBSET_TIER_PARALLEL = 1
SUBSET_TIER_PARALLEL_1 = 2
SUBSET_TIER_INSERT = 3
SUBSET_TIER_INSERT_1 = 4
SUBSET_TIER_LABELS: dict[int, str] = {
    0: "Base",
    1: "Parallel",
    2: "Parallel 1",
    3: "Insert",
    4: "Insert 1",
}

_RARITY_GUARDRAIL_TLS = threading.local()
_PACK_ODDS_JSON_LOCK = threading.Lock()
_PACK_ODDS_JSON_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_TAXONOMY_TIER_CACHE_LOCK = threading.Lock()
_TAXONOMY_TIER_COMPILED_CACHE: dict[int, dict[str, Any]] = {}

_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)

_TAXONOMY_CACHE: dict[str, dict[str, Any]] = {}
_PHRASE_TABLE_CACHE: OrderedDict[tuple[int, str, int], tuple[list[tuple[str, str, re.Pattern[str]]], list[tuple[str, str, re.Pattern[str]]]]] = OrderedDict()
_PHRASE_TABLE_CACHE_LOCK = threading.Lock()
_SERIAL_RE = re.compile(r"(?:#\s*/\s*\d+|\b\d+\s*/\s*\d+\b|/\s*\d+\b)", re.IGNORECASE)
_NON_WORD_SPACE_RE = re.compile(r"[^\w\s'-]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

COLOR_DIM = 32
FINISH_DIM = 32
SPATIAL_DIM = 64
EMBED_DIM = COLOR_DIM + FINISH_DIM + SPATIAL_DIM  # 128

# Subspace weights for unit-norm border patch vectors (sqrt(0.62^2 + 0.62^2 + 0.48^2) ~= 1.0)
_SUBSPACE_WEIGHTS = (0.62, 0.62, 0.48)
_SUBSPACE_NORM = math.sqrt(sum(w * w for w in _SUBSPACE_WEIGHTS))


# ==============================================================================
# TAXONOMY LOADING & TWO-AXIS PARALLEL DECOMPOSITION
# ==============================================================================
@dataclass(frozen=True)
class ParallelTaxonomyMatch:
    raw_name: str
    color: str
    finish: str
    is_base: bool
    color_matched: bool = False
    finish_matched: bool = False


def load_parallel_taxonomy(taxonomy_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads and caches the external Color x Finish parallel taxonomy JSON."""
    path = Path(taxonomy_path) if taxonomy_path is not None else DEFAULT_TAXONOMY_PATH
    cache_key = str(path.resolve())
    cached = _TAXONOMY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid parallel taxonomy JSON at {path}")
    _TAXONOMY_CACHE[cache_key] = raw
    return raw


_PAR_UNICODE_FOLD_TABLE = str.maketrans(
    {
        "ø": "o",
        "Ø": "o",
        "ł": "l",
        "Ł": "l",
        "đ": "d",
        "Đ": "d",
        "ð": "d",
        "Ð": "d",
        "ß": "ss",
        "æ": "ae",
        "Æ": "ae",
        "œ": "oe",
        "Œ": "oe",
        "\u0435": "e",
        "\u0415": "e",
        "\u0430": "a",
        "\u0410": "a",
        "\u043e": "o",
        "\u041e": "o",
        "\u2018": "'",
        "\u2019": "'",
        "\u02bc": "'",
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
    }
)


def _normalize_parallel_text(text: str, strip_serials: bool = True) -> str:
    import unicodedata

    raw_s = str(text or "").translate(_PAR_UNICODE_FOLD_TABLE)
    s = "".join(c for c in unicodedata.normalize("NFKD", raw_s) if not unicodedata.combining(c)).strip().lower()
    if strip_serials:
        s = _SERIAL_RE.sub(" ", s)
    s = s.replace("_", " ")
    s = _NON_WORD_SPACE_RE.sub(" ", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return s


def _build_phrase_table(axis_map: dict[str, Any], default_key: str) -> tuple[list[tuple[str, str, re.Pattern[str]]], list[tuple[str, str, re.Pattern[str]]]]:
    """
    Returns `(non_default_rules, default_rules)` each sorted longest-phrase-first
    so specific multi-word phrases (e.g. 'rainbow foil', 'sandglitter foil',
    'rose gold') always win over shorter tokens ('foil', 'gold', 'base').
    """
    cache_key = (id(axis_map), str(default_key), len(axis_map))
    with _PHRASE_TABLE_CACHE_LOCK:
        cached = _PHRASE_TABLE_CACHE.get(cache_key)
        if cached is not None:
            _PHRASE_TABLE_CACHE.move_to_end(cache_key)
            return cached

    non_default: list[tuple[str, str, re.Pattern[str]]] = []
    default_entries: list[tuple[str, str, re.Pattern[str]]] = []

    for canonical, spec in axis_map.items():
        if isinstance(spec, dict):
            syns = list(spec.get("synonyms", []))
        elif isinstance(spec, (list, tuple)):
            syns = list(spec)
        else:
            syns = []
        canon_phrase = canonical.replace("_", " ").strip().lower()
        if canon_phrase and canon_phrase not in [str(x).strip().lower() for x in syns]:
            syns.append(canon_phrase)

        target_list = default_entries if canonical == default_key else non_default
        for syn in syns:
            phrase = _normalize_parallel_text(str(syn), strip_serials=False)
            if not phrase:
                continue
            pattern = re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)", re.IGNORECASE)
            target_list.append((phrase, canonical, pattern))

    non_default.sort(key=lambda item: (-len(item[0]), item[1], item[0]))
    default_entries.sort(key=lambda item: (-len(item[0]), item[1], item[0]))
    res = (non_default, default_entries)
    with _PHRASE_TABLE_CACHE_LOCK:
        _PHRASE_TABLE_CACHE[cache_key] = res
        _PHRASE_TABLE_CACHE.move_to_end(cache_key)
        while len(_PHRASE_TABLE_CACHE) > 64:
            _PHRASE_TABLE_CACHE.popitem(last=False)
    return res


def _match_axis(
    normalized_text: str,
    axis_map: dict[str, Any],
    default_key: str,
) -> tuple[str, bool, bool]:
    """
    Matches `normalized_text` against an axis dictionary using longest-phrase-first rules.
    Returns `(canonical_key, matched_non_default, matched_default_explicit)`.
    """
    if not normalized_text:
        return default_key, False, False

    non_default, default_entries = _build_phrase_table(axis_map, default_key)
    for _phrase, canonical, pattern in non_default:
        if pattern.search(normalized_text):
            return canonical, True, False

    for _phrase, canonical, pattern in default_entries:
        if pattern.search(normalized_text):
            return canonical, False, True

    return default_key, False, False


def decompose_parallel_name(
    subset_name: str,
    taxonomy: Optional[dict[str, Any]] = None,
) -> ParallelTaxonomyMatch:
    """
    Decomposes a trading-card parallel/subset name into `(color, finish, is_base)`
    using longest-phrase-first rules from `Core/parallel_taxonomy.json`.
    """
    tax = taxonomy if taxonomy is not None else load_parallel_taxonomy()
    default_color = str(tax.get("default_color") or "base_white")
    default_finish = str(tax.get("default_finish") or "paper_base")
    rules = tax.get("matching_rules") or {}
    strip_serials = bool(rules.get("strip_serial_numbers", True))

    raw = str(subset_name or "")
    cleaned = _normalize_parallel_text(raw, strip_serials=strip_serials)
    base_names = {
        _normalize_parallel_text(str(n), strip_serials=False)
        for n in tax.get("base_names", ["", "base", "base set", "paper base"])
    }

    colors_map = tax.get("colors") or {}
    finishes_map = tax.get("finishes") or {}

    color_key, color_non_default, color_default_hit = _match_axis(cleaned, colors_map, default_color)
    finish_key, finish_non_default, finish_default_hit = _match_axis(cleaned, finishes_map, default_finish)

    color_matched = bool(color_non_default or color_default_hit)
    finish_matched = bool(finish_non_default or finish_default_hit)

    # Check whether the card represents the base paper card vs a non-base parallel
    if not cleaned or cleaned in base_names:
        is_base = True
        color_key = default_color
        finish_key = default_finish
        color_matched = bool(color_default_hit)
        finish_matched = bool(finish_default_hit)
    elif color_non_default or finish_non_default:
        is_base = False
    else:
        # Only default axis phrases matched (or unrecognized text)
        # Treat explicit base-paper phrases as base; unknown mystery names as non-base
        is_base = bool(
            (color_key == default_color and finish_key == default_finish)
            and (
                "base" in cleaned.split()
                or "paper" in cleaned.split()
                or (finish_default_hit and not color_default_hit)
                or (finish_default_hit and color_default_hit)
            )
        )

    return ParallelTaxonomyMatch(
        raw_name=raw,
        color=color_key,
        finish=finish_key,
        is_base=is_base,
        color_matched=color_matched,
        finish_matched=finish_matched,
    )


# ==============================================================================
# CHECKLIST TAXONOMY (Subset_Family & Subset_Tier) + PACK ODDS RARITY LOG-PRIOR
# ==============================================================================
_AUTO_SUBSET_HINT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:autographs?|autos?|signatures?|signed|cut\s+sig(?:nature)?s?|"
    r"(?:red|blue|green|gold|black|silver|purple|orange|pink)\s+ink)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RELIC_SUBSET_HINT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:relics?|memorabilia|patch(?:es)?|jerseys?|swatch(?:es)?|"
    r"materials?|bats?|artifacts?|framed\s+mini\s+(?:cloth|silk)|silk\s+collection)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ULTRA_RARE_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:1\s*/\s*1|superfractor|foilfractor|frozenfractor|platinum|printing\s+plate|golden\s+mirror)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_NEUTRAL_PARALLEL_WORDS = frozenset({
    "base", "set", "card", "cards", "parallel", "parallels", "variation", "variations",
    "back", "backs", "border", "borders", "edition", "issue", "version", "stock",
    "foil", "chrome", "mini", "minis", "and", "the", "of", "in", "on", "with",
    "no", "number", "numbered", "serial", "print", "run",
})
_DEFAULT_PROTECTED_INSERT_ROOTS = frozenset({
    "black gold",
    "1993 topps black gold",
    "topps black gold",
    "topps black and gold",
    "heavy lumber",
    "gold label",
    "gold medallion",
    "golden greats",
    "silver pack",
    "1990 topps baseball silver pack",
    "1991 topps baseball silver pack",
    "green light",
    "red hot rookies",
    "blue chip",
    "blue ribbon",
    "chrome perspectives",
    "chrome titans",
    "chrome stars of the mlb",
    "stars of the mlb",
    "titans of the game",
    "chrome variation",
})
_DEFAULT_COLORED_OR_PATTERNED_MODIFIERS = (
    "superfractor", "foilfractor", "frozenfractor", "printing plate", "golden mirror",
    "true photo", "vintage stock", "independence day", "memorial day", "mothers day",
    "mother's day", "fathers day", "father's day", "first day issue", "members only",
    "photographers proof", "photographer's proof", "gold minted", "team color",
    "koi fish", "cherry blossom", "crackle", "crackleboard", "crackle foil",
    "cracked ice", "shattered ice", "ice foil", "shimmer", "wave", "raywave",
    "ray wave", "lava", "mojo", "pulsar", "cosmic", "galaxy", "nebula", "atomic",
    "negative", "x-fractor", "xfractor", "prism", "prizm", "hyper", "sparkle",
    "speckle", "stardust", "glitter", "snowflake", "holiday", "spring training",
    "meijer", "walmart", "target", "fanatics", "clear", "acetate", "wood",
    "canvas", "metal", "stained glass", "brooklyn back", "a&g back", "no number",
    "image variation", "photo variation", "design variation",
)


def _compile_taxonomy_tier_helpers(tax: dict[str, Any]) -> dict[str, Any]:
    key = id(tax)
    with _TAXONOMY_TIER_CACHE_LOCK:
        hit = _TAXONOMY_TIER_COMPILED_CACHE.get(key)
        if hit is not None:
            return hit

    tiers_cfg = tax.get("taxonomy_tiers") if isinstance(tax.get("taxonomy_tiers"), dict) else {}
    protected = {
        _normalize_parallel_text(p, strip_serials=False)
        for p in (tiers_cfg.get("protected_insert_roots") or _DEFAULT_PROTECTED_INSERT_ROOTS)
        if _normalize_parallel_text(p, strip_serials=False)
    }
    protected.update(_PROTECTED_INSERT_TITLES)

    level0_phrases = [
        _normalize_parallel_text(p, strip_serials=False)
        for p in (tiers_cfg.get("level0_parallel_phrases") or [])
        if _normalize_parallel_text(p, strip_serials=False)
    ]
    pat_mods = [
        _normalize_parallel_text(p, strip_serials=False)
        for p in (tiers_cfg.get("colored_or_patterned_modifiers") or _DEFAULT_COLORED_OR_PATTERNED_MODIFIERS)
        if _normalize_parallel_text(p, strip_serials=False)
    ]

    all_par_tokens: set[str] = set(level0_phrases) | set(pat_mods)
    for axis_name in ("colors", "finishes"):
        axis_map = tax.get(axis_name) or {}
        for canon_k, spec in axis_map.items():
            if canon_k in ("base_white", "paper_base"):
                continue
            ck_p = _normalize_parallel_text(canon_k.replace("_", " "), strip_serials=False)
            if ck_p:
                all_par_tokens.add(ck_p)
            syns = spec.get("synonyms", []) if isinstance(spec, dict) else (spec or [])
            for s in syns:
                sp = _normalize_parallel_text(str(s), strip_serials=False)
                if sp and sp not in ("base", "paper", "regular", "standard", "common"):
                    all_par_tokens.add(sp)

    # Also include explicit non-default base_white synonyms like "white", "clear", "acetate"
    bw_spec = (tax.get("colors") or {}).get("base_white") or {}
    for s in (bw_spec.get("synonyms") or []):
        sp = _normalize_parallel_text(str(s), strip_serials=False)
        if sp and sp not in ("base", "base white"):
            all_par_tokens.add(sp)

    sorted_par_phrases = sorted((p for p in all_par_tokens if p), key=len, reverse=True)
    par_phrase_re = (
        re.compile(r"(?<!\w)(?:" + "|".join(re.escape(p) for p in sorted_par_phrases) + r")(?!\w)", re.IGNORECASE)
        if sorted_par_phrases
        else None
    )
    sorted_pat_mods = sorted((p for p in set(pat_mods) if p), key=len, reverse=True)
    pat_mod_re = (
        re.compile(r"(?<!\w)(?:" + "|".join(re.escape(p) for p in sorted_pat_mods) + r")(?!\w)", re.IGNORECASE)
        if sorted_pat_mods
        else None
    )
    sorted_lvl0 = sorted((p for p in set(level0_phrases) if p), key=len, reverse=True)
    lvl0_re = (
        re.compile(r"(?<!\w)(?:" + "|".join(re.escape(p) for p in sorted_lvl0) + r")(?!\w)", re.IGNORECASE)
        if sorted_lvl0
        else None
    )

    color_phrases: set[str] = set()
    for canon_k, spec in (tax.get("colors") or {}).items():
        syns = spec.get("synonyms", []) if isinstance(spec, dict) else (spec or [])
        for s in syns:
            sp = _normalize_parallel_text(str(s), strip_serials=False)
            if sp and sp not in ("base", "base white"):
                color_phrases.add(sp)
    sorted_colors = sorted((p for p in color_phrases if p), key=len, reverse=True)
    suffix_phrases = sorted(set(sorted_par_phrases) | set(sorted_colors), key=len, reverse=True)
    trailing_par_re = (
        re.compile(
            r"^(?P<root>.+?)\s*(?:[-:]\s*|\(\s*)?(?P<qual>(?:"
            + "|".join(re.escape(p) for p in suffix_phrases)
            + r")(?:\s+(?:"
            + "|".join(re.escape(p) for p in suffix_phrases)
            + r"))*)(?:\s*#\s*/\s*\d+|\s*/\s*\d+|\s*\))?$",
            re.IGNORECASE,
        )
        if suffix_phrases
        else None
    )

    compiled = {
        "protected_insert_roots": protected,
        "par_phrase_re": par_phrase_re,
        "pat_mod_re": pat_mod_re,
        "lvl0_re": lvl0_re,
        "trailing_par_re": trailing_par_re,
        "color_phrases": color_phrases,
    }
    with _TAXONOMY_TIER_CACHE_LOCK:
        if len(_TAXONOMY_TIER_COMPILED_CACHE) > 16:
            _TAXONOMY_TIER_COMPILED_CACHE.clear()
        _TAXONOMY_TIER_COMPILED_CACHE[key] = compiled
    return compiled


def _extract_print_run_int_from_text(print_run: Any = "", subset_name: str = "") -> Optional[int]:
    for src in (print_run, subset_name):
        s = str(src or "").strip()
        if not s:
            continue
        pr_fmt = Core.config.format_print_run(s)
        if pr_fmt:
            m_d = re.search(r"(\d+)", pr_fmt)
            if m_d:
                val = int(m_d.group(1))
                if val >= 1:
                    return val
        m_inline = re.search(r"(?:#\s*/\s*(\d+)|\b\d+\s*/\s*(\d+)\b|/\s*(\d+)\b)", s)
        if m_inline:
            raw_num = next((g for g in m_inline.groups() if g), None)
            if raw_num:
                val = int(raw_num)
                if val >= 1:
                    return val
    if _ULTRA_RARE_NAME_RE.search(str(subset_name or "")):
        return 1
    return None


def _is_pure_base_parallel_name(
    eff_sub: str,
    tax: dict[str, Any],
    compiled: dict[str, Any],
) -> bool:
    cleaned = _normalize_parallel_text(eff_sub, strip_serials=True)
    if not cleaned:
        # Pure serial like "/50" or "/2026"
        return bool(_SERIAL_RE.search(str(eff_sub or "")))
    if cleaned in compiled["protected_insert_roots"]:
        return False
    for prot in compiled["protected_insert_roots"]:
        if cleaned.startswith(prot + " ") or cleaned.startswith(prot + "-"):
            return False
    if _AUTO_SUBSET_HINT_RE.search(eff_sub) or _RELIC_SUBSET_HINT_RE.search(eff_sub):
        return False
    rem = cleaned
    if compiled["par_phrase_re"] is not None:
        rem = compiled["par_phrase_re"].sub(" ", rem)
    tokens = [t for t in re.split(r"[\s\-]+", rem) if t and t not in _NEUTRAL_PARALLEL_WORDS]
    return len(tokens) == 0


def _strip_trailing_insert_parallel(
    eff_sub: str,
    tax: dict[str, Any],
    compiled: dict[str, Any],
) -> tuple[str, str]:
    """
    Splits `<Insert Root> <Parallel Qualifier>` (e.g. `Stars of the MLB Crackle Foil` ->
    `('Stars of the MLB', 'Crackle Foil')`). Returns `(eff_sub, '')` if no split applies.
    """
    raw = str(eff_sub or "").strip()
    if not raw:
        return "Base", ""
    cleaned_full = _normalize_parallel_text(raw, strip_serials=False)
    if cleaned_full in compiled["protected_insert_roots"]:
        return raw, ""

    # Explicit separator "<Insert> - <Parallel>" or "<Insert>: <Parallel>"
    for sep in (" - ", ": ", " \u2013 ", " \u2014 "):
        if sep in raw:
            left_s, right_s = raw.split(sep, 1)
            left_s, right_s = left_s.strip(), right_s.strip()
            if left_s and right_s:
                tm_r = decompose_parallel_name(right_s, taxonomy=tax)
                if (
                    tm_r.color_matched
                    or tm_r.finish_matched
                    or _SERIAL_RE.search(right_s)
                    or (compiled["pat_mod_re"] is not None and compiled["pat_mod_re"].search(_normalize_parallel_text(right_s, strip_serials=False)))
                    or _is_pure_base_parallel_name(right_s, tax, compiled)
                ):
                    return left_s, right_s

    # Trailing serial-only suffix (e.g. "Stars of the MLB /50")
    m_ser = re.match(r"^(?P<root>.+?)\s*(?:#\s*/\s*\d+|\b\d+\s*/\s*\d+|/\s*\d+)$", raw, re.IGNORECASE)
    if m_ser:
        r_part = m_ser.group("root").strip(" -:")
        if r_part and not _is_pure_base_parallel_name(r_part, tax, compiled):
            # Also recursively strip trailing color/finish inside r_part (e.g. "Stars of the MLB Red /5")
            sub_r, sub_q = _strip_trailing_insert_parallel(r_part, tax, compiled)
            if sub_q:
                return sub_r, f"{sub_q} {raw[len(r_part):].strip()}".strip()
            return r_part, raw[len(r_part):].strip()

    trailing_re = compiled.get("trailing_par_re")
    if trailing_re is not None and not _AUTO_SUBSET_HINT_RE.search(raw) and not _RELIC_SUBSET_HINT_RE.search(raw):
        m_tr = trailing_re.match(raw)
        if m_tr:
            root_part = m_tr.group("root").strip(" -:")
            qual_part = m_tr.group("qual").strip()
            root_norm = _normalize_parallel_text(root_part, strip_serials=False)
            base_names = {
                _normalize_parallel_text(str(n), strip_serials=False)
                for n in tax.get("base_names", ["", "base"])
            }
            if (
                root_part
                and qual_part
                and root_norm not in base_names
                and root_norm not in compiled["color_phrases"]
                and not _is_pure_base_parallel_name(root_part, tax, compiled)
            ):
                return root_part, raw[len(root_part):].strip(" -:")

    return raw, ""


def classify_subset_taxonomy(
    subset_name: str,
    *,
    set_name: str = "",
    parallel_name: str = "",
    print_run: Any = "",
    card_numbers: Optional[Sequence[str] | set[str]] = None,
    base_card_numbers: Optional[set[str]] = None,
    known_insert_roots: Optional[Sequence[str] | set[str]] = None,
    insert_root_cnums: Optional[Mapping[str, set[str]]] = None,
    taxonomy: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Classifies a subset/parallel into canonical `(subset_family, subset_tier)`:
      - `0` = `Base` (main-set base card)
      - `1` = `Parallel` (level-0 base parallel: Rainbow Foil, Holo Foil, Foil Filigree, Refractor, ...)
      - `2` = `Parallel 1` (colored/patterned/numbered base parallel: Aqua Rainbow Foil, Gold /2026, ...)
      - `3` = `Insert` (base level of an insert: Stars of the MLB, Titans of the Game, ...)
      - `4` = `Insert 1` (parallel of an insert: Stars of the MLB Crackle Foil, ...)
    """
    tax = taxonomy if taxonomy is not None else load_parallel_taxonomy()
    compiled = _compile_taxonomy_tier_helpers(tax)

    raw_sub = str(subset_name or "").strip() or "Base"
    raw_par = str(parallel_name or "").strip()
    if raw_par.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
        raw_par = ""

    raw_sub_canon = Core.config.canonical_subset_key(raw_sub, set_name) if raw_sub else "BASE"
    raw_tm = decompose_parallel_name(raw_sub, taxonomy=tax)

    explicit_insert_from_par = False
    if raw_par:
        if raw_sub_canon == "BASE" or raw_tm.is_base:
            eff_sub = raw_par
        else:
            eff_sub = f"{raw_sub} - {raw_par}"
            explicit_insert_from_par = True
    else:
        eff_sub = raw_sub

    eff_canon = Core.config.canonical_subset_key(eff_sub, set_name)
    eff_tm = decompose_parallel_name(eff_sub, taxonomy=tax)
    eff_norm = _normalize_parallel_text(eff_sub, strip_serials=False)
    eff_serial_pr = _extract_print_run_int_from_text(print_run, eff_sub)

    # Tier 0: Main-set Base (never Tier 0 if serial/print-run is present, e.g. '/50' or '/2026')
    if (eff_canon == "BASE" or eff_tm.is_base) and eff_serial_pr is None:
        return {
            "subset_name": "Base" if eff_canon == "BASE" else eff_sub,
            "subset_family": "Base",
            "subset_tier": SUBSET_TIER_BASE,
            "tier_label": SUBSET_TIER_LABELS[SUBSET_TIER_BASE],
        }

    # Explicit "Base - <X>" or "Base <X>"
    m_base_pref = re.match(r"^base(?:\s+set)?(?:\s*[-:]\s*|\s+)(?P<qual>.+)$", eff_sub, re.IGNORECASE)
    is_explicit_base_pref = bool(m_base_pref and m_base_pref.group("qual").strip())

    cnums_set = {Core.config.norm(str(c).lstrip("#")) for c in (card_numbers or []) if str(c).strip()}
    base_cnums = {Core.config.norm(str(c).lstrip("#")) for c in (base_card_numbers or set()) if str(c).strip()}
    overlaps_base = bool(cnums_set and base_cnums and (cnums_set & base_cnums))

    is_pure_base_par = _is_pure_base_parallel_name(eff_sub, tax, compiled)

    # Check known insert roots (card-number ownership + prefix matching)
    matched_insert_root: Optional[str] = None
    is_matched_root_exact = False
    if not is_explicit_base_pref and known_insert_roots:
        for root_cand in sorted((str(r).strip() for r in known_insert_roots if str(r).strip()), key=len, reverse=True):
            rc_low = root_cand.lower()
            eff_low = eff_sub.lower()
            if eff_low == rc_low:
                matched_insert_root = root_cand
                is_matched_root_exact = True
                break
            if (
                eff_low.startswith(rc_low + " ")
                or eff_low.startswith(rc_low + "-")
                or eff_low.startswith(rc_low + ":")
            ):
                tail = eff_sub[len(root_cand):].strip(" -:")
                if tail:
                    # Prefer card-number overlap if insert_root_cnums was provided
                    if insert_root_cnums and cnums_set and root_cand in insert_root_cnums:
                        if cnums_set & insert_root_cnums[root_cand]:
                            matched_insert_root = root_cand
                            break
                    matched_insert_root = root_cand
                    break

    if explicit_insert_from_par:
        return {
            "subset_name": eff_sub,
            "subset_family": raw_sub,
            "subset_tier": SUBSET_TIER_INSERT_1,
            "tier_label": SUBSET_TIER_LABELS[SUBSET_TIER_INSERT_1],
        }

    if matched_insert_root is not None:
        tier = SUBSET_TIER_INSERT if is_matched_root_exact else SUBSET_TIER_INSERT_1
        return {
            "subset_name": eff_sub,
            "subset_family": matched_insert_root,
            "subset_tier": tier,
            "tier_label": SUBSET_TIER_LABELS[tier],
        }

    # Check if Base parallel (explicit "Base ...", pure parallel tokens, or overlaps Base numbers)
    is_protected_insert = eff_norm in compiled["protected_insert_roots"]
    if not is_protected_insert and (is_explicit_base_pref or is_pure_base_par or (overlaps_base and not _AUTO_SUBSET_HINT_RE.search(eff_sub) and not _RELIC_SUBSET_HINT_RE.search(eff_sub))):
        # Distinguish Tier 1 (level-0 uncolored/unnumbered parallel) vs Tier 2 (colored/patterned/numbered)
        qual_text = m_base_pref.group("qual").strip() if is_explicit_base_pref else eff_sub
        qual_tm = decompose_parallel_name(qual_text, taxonomy=tax)
        qual_norm = _normalize_parallel_text(qual_text, strip_serials=False)
        has_serial = _extract_print_run_int_from_text(print_run, qual_text) is not None
        has_color = bool(qual_tm.color_matched)
        has_pat_mod = bool(compiled["pat_mod_re"] is not None and compiled["pat_mod_re"].search(qual_norm))
        tier = (
            SUBSET_TIER_PARALLEL
            if (not has_serial and not has_color and not has_pat_mod)
            else SUBSET_TIER_PARALLEL_1
        )
        return {
            "subset_name": eff_sub,
            "subset_family": "Base",
            "subset_tier": tier,
            "tier_label": SUBSET_TIER_LABELS[tier],
        }

    # Non-Base Insert vs Insert 1 via trailing parallel suffix stripping
    strip_root, strip_qual = _strip_trailing_insert_parallel(eff_sub, tax, compiled)
    if strip_qual and strip_root:
        return {
            "subset_name": eff_sub,
            "subset_family": strip_root,
            "subset_tier": SUBSET_TIER_INSERT_1,
            "tier_label": SUBSET_TIER_LABELS[SUBSET_TIER_INSERT_1],
        }

    return {
        "subset_name": eff_sub,
        "subset_family": eff_sub,
        "subset_tier": SUBSET_TIER_INSERT,
        "tier_label": SUBSET_TIER_LABELS[SUBSET_TIER_INSERT],
    }


def infer_known_insert_roots_from_subsets(
    subsets: Sequence[str],
    set_name: str = "",
    *,
    has_base_overlap: bool = False,
    taxonomy: Optional[dict[str, Any]] = None,
) -> set[str]:
    """
    Infers canonical non-Base insert root names from a collection of subset names,
    filtering out pure Base parallels and `<Insert> <Parallel>` child variants.
    """
    tax = taxonomy if taxonomy is not None else load_parallel_taxonomy()
    compiled = _compile_taxonomy_tier_helpers(tax)
    cand_roots: list[str] = []
    seen_low: set[str] = set()
    for raw_s in subsets or ():
        s = str(raw_s or "").strip()
        if not s or s.lower() in seen_low:
            continue
        seen_low.add(s.lower())
        if Core.config.canonical_subset_key(s, set_name) == "BASE" or decompose_parallel_name(s, taxonomy=tax).is_base:
            continue
        if _is_pure_base_parallel_name(s, tax, compiled):
            continue
        cand_roots.append(s)

    if has_base_overlap:
        # Exclude single-entry base-overlap subsets unless protected or having child variants
        filtered: list[str] = []
        for s in cand_roots:
            s_low = s.lower()
            has_child = any(
                o != s and (o.lower().startswith(s_low + " ") or o.lower().startswith(s_low + "-") or o.lower().startswith(s_low + ":"))
                for o in cand_roots
            )
            if has_child or _normalize_parallel_text(s, strip_serials=False) in compiled["protected_insert_roots"]:
                filtered.append(s)
        cand_roots = filtered

    final_roots: set[str] = set()
    for rc in sorted(cand_roots, key=len):
        rc_low = rc.lower()
        if any(
            rc_low.startswith(er.lower() + " ") or rc_low.startswith(er.lower() + "-") or rc_low.startswith(er.lower() + ":")
            for er in final_roots
        ):
            continue
        strip_r, strip_q = _strip_trailing_insert_parallel(rc, tax, compiled)
        if strip_q and strip_r and any(c.lower() == strip_r.lower() for c in cand_roots):
            continue
        final_roots.add(rc)
    return final_roots


def enrich_checklist_taxonomy_df(
    df: Any,
    *,
    force_recompute: bool = False,
    taxonomy: Optional[dict[str, Any]] = None,
    inplace: bool = False,
) -> Any:
    """
    Populates `Subset_Family` and `Subset_Tier` (`"0"`..`"4"`) across a checklist DataFrame
    using `Core/parallel_taxonomy.json` + per-Set card-number ownership analysis.
    Fully backward-compatible when `Subset_Family`/`Subset_Tier` are absent in existing CSVs.
    """
    if df is None or getattr(df, "empty", True):
        if df is not None:
            for col in ("Subset_Family", "Subset_Tier"):
                if col not in df.columns:
                    df[col] = ""
        return df

    tax = taxonomy if taxonomy is not None else load_parallel_taxonomy()
    compiled = _compile_taxonomy_tier_helpers(tax)
    out = df if inplace else df.copy()
    has_fam = "Subset_Family" in out.columns
    has_tier = "Subset_Tier" in out.columns
    if not has_fam:
        out["Subset_Family"] = ""
    if not has_tier:
        out["Subset_Tier"] = ""

    if not force_recompute and has_fam and has_tier:
        fam_ok = out["Subset_Family"].astype(str).str.strip().ne("").all()
        tier_ok = out["Subset_Tier"].astype(str).str.strip().isin({"0", "1", "2", "3", "4"}).all()
        if fam_ok and tier_ok:
            return out

    has_par_col = "Parallel" in out.columns
    pr_col = "Print Run" if "Print Run" in out.columns else ("Print_Run" if "Print_Run" in out.columns else None)
    cn_col = "Card Number" if "Card Number" in out.columns else ("Card_Number" if "Card_Number" in out.columns else None)
    sub_col = "Subset" if "Subset" in out.columns else ("Subset_Parallel" if "Subset_Parallel" in out.columns else None)

    sets_col = out["Set"] if "Set" in out.columns else ("",) * len(out)
    subs_col = out[sub_col] if sub_col else ("Base",) * len(out)
    pars_col = out["Parallel"] if has_par_col else ("",) * len(out)
    cns_col = out[cn_col] if cn_col else ("",) * len(out)
    prs_col = out[pr_col] if pr_col else ("",) * len(out)

    # Pass 1: Gather per-Set Base card numbers and per-Subset card numbers (memoized per unique Set/Sub/Par)
    set_clean_memo: dict[Any, str] = {}
    eff_sub_memo: dict[tuple[str, str, str], tuple[str, bool]] = {}
    set_base_cnums: dict[str, set[str]] = {}
    set_subset_cnums: dict[str, dict[str, set[str]]] = {}

    for s_v, sub_v, par_v, cn_v in zip(sets_col, subs_col, pars_col, cns_col):
        s_clean = set_clean_memo.get(s_v)
        if s_clean is None:
            s_clean = " ".join(str(s_v or "").replace("\u00a0", " ").split())
            set_clean_memo[s_v] = s_clean
        sub_s = str(sub_v or "").strip() or "Base"
        par_s = str(par_v or "").strip()
        if par_s.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
            par_s = ""
        ek = (s_clean, sub_s, par_s)
        em_hit = eff_sub_memo.get(ek)
        if em_hit is None:
            sub_canon = Core.config.canonical_subset_key(sub_s, s_clean)
            tm_s = decompose_parallel_name(sub_s, taxonomy=tax)
            if par_s:
                eff_sub = par_s if (sub_canon == "BASE" or tm_s.is_base) else f"{sub_s} - {par_s}"
                eff_canon = Core.config.canonical_subset_key(eff_sub, s_clean)
                eff_is_base = (eff_canon == "BASE") or decompose_parallel_name(eff_sub, taxonomy=tax).is_base
            else:
                eff_sub = sub_s
                eff_is_base = (sub_canon == "BASE") or tm_s.is_base
            em_hit = (eff_sub, eff_is_base)
            eff_sub_memo[ek] = em_hit
        eff_sub, eff_is_base = em_hit

        cn_n = Core.config.norm(str(cn_v or "").strip().lstrip("#"))
        if not cn_n:
            continue
        if eff_is_base:
            set_base_cnums.setdefault(s_clean, set()).add(cn_n)
        set_subset_cnums.setdefault(s_clean, {}).setdefault(eff_sub, set()).add(cn_n)

    # Pass 2: Infer per-Set known insert roots from card-number ownership + naming
    set_insert_roots: dict[str, set[str]] = {}
    for s_clean, sub_cnums_map in set_subset_cnums.items():
        base_cns = set_base_cnums.get(s_clean, set())
        cand_roots: set[str] = set()
        for sub_nm, cns in sub_cnums_map.items():
            eff_canon = Core.config.canonical_subset_key(sub_nm, s_clean)
            if eff_canon == "BASE" or decompose_parallel_name(sub_nm, taxonomy=tax).is_base:
                continue
            if _is_pure_base_parallel_name(sub_nm, tax, compiled):
                continue
            if base_cns and (cns & base_cns):
                # Overlaps Base: only treat as an insert root if protected or has a longer prefix+modifier sibling
                sub_low = sub_nm.lower()
                has_child = any(
                    other_nm != sub_nm
                    and (
                        other_nm.lower().startswith(sub_low + " ")
                        or other_nm.lower().startswith(sub_low + "-")
                        or other_nm.lower().startswith(sub_low + ":")
                    )
                    and bool(cns & other_cns)
                    for other_nm, other_cns in sub_cnums_map.items()
                )
                if not has_child and _normalize_parallel_text(sub_nm, strip_serials=False) not in compiled["protected_insert_roots"]:
                    continue
            cand_roots.add(sub_nm)

        # Keep shortest canonical roots (filter out "<root> <parallel>" children from roots)
        final_roots: set[str] = set()
        for rc in sorted(cand_roots, key=len):
            rc_low = rc.lower()
            is_child_of_earlier = any(
                (
                    rc_low.startswith(er.lower() + " ")
                    or rc_low.startswith(er.lower() + "-")
                    or rc_low.startswith(er.lower() + ":")
                )
                and bool(sub_cnums_map.get(rc, set()) & sub_cnums_map.get(er, set()))
                for er in final_roots
            )
            if not is_child_of_earlier:
                strip_r, strip_q = _strip_trailing_insert_parallel(rc, tax, compiled)
                if strip_q and strip_r and strip_r in cand_roots:
                    continue
                final_roots.add(rc)
        set_insert_roots[s_clean] = final_roots

    # Pass 3: Classify each unique (Set, Subset, Parallel, PrintRun) memoized
    memo: dict[tuple[str, str, str, str], tuple[str, str]] = {}
    out_fams: list[str] = []
    out_tiers: list[str] = []

    for s_v, sub_v, par_v, pr_v, ex_f_raw, ex_t_raw in zip(
        sets_col, subs_col, pars_col, prs_col, out["Subset_Family"], out["Subset_Tier"]
    ):
        ex_f = str(ex_f_raw or "").strip()
        ex_t = str(ex_t_raw or "").strip()
        if not force_recompute and ex_f and ex_t in {"0", "1", "2", "3", "4"}:
            out_fams.append(ex_f)
            out_tiers.append(ex_t)
            continue

        s_clean = set_clean_memo.get(s_v) or " ".join(str(s_v or "").replace("\u00a0", " ").split())
        sub_s = str(sub_v or "").strip() or "Base"
        par_s = str(par_v or "").strip()
        if par_s.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
            par_s_norm = ""
        else:
            par_s_norm = par_s
        pr_s = str(pr_v or "").strip()
        mk = (s_clean, sub_s, par_s_norm, pr_s)
        cached = memo.get(mk)
        if cached is None:
            em_hit = eff_sub_memo.get((s_clean, sub_s, par_s_norm))
            eff_sub = em_hit[0] if em_hit is not None else sub_s
            sub_cnums_map = set_subset_cnums.get(s_clean, {})
            res = classify_subset_taxonomy(
                sub_s,
                set_name=s_clean,
                parallel_name=par_s_norm,
                print_run=pr_s,
                card_numbers=sub_cnums_map.get(eff_sub),
                base_card_numbers=set_base_cnums.get(s_clean),
                known_insert_roots=set_insert_roots.get(s_clean),
                insert_root_cnums=sub_cnums_map,
                taxonomy=tax,
            )
            cached = (str(res["subset_family"]), str(int(res["subset_tier"])))
            memo[mk] = cached
        out_fams.append(cached[0])
        out_tiers.append(cached[1])

    set_base_cnums.clear()
    set_subset_cnums.clear()
    set_insert_roots.clear()
    eff_sub_memo.clear()
    set_clean_memo.clear()
    memo.clear()

    out["Subset_Family"] = out_fams
    out["Subset_Tier"] = out_tiers
    return out


def clear_parallel_inference_caches() -> None:
    """Clears in-memory pack-odds JSON and compiled taxonomy tier caches."""
    with _PACK_ODDS_JSON_LOCK:
        _PACK_ODDS_JSON_CACHE.clear()
    with _TAXONOMY_TIER_CACHE_LOCK:
        _TAXONOMY_TIER_COMPILED_CACHE.clear()


def resolve_set_pack_odds_path(pack_odds_path: Optional[Path | str] = None) -> Path:
    if pack_odds_path is not None:
        return Path(pack_odds_path)
    chk_dir = getattr(Core.config, "CHECKLIST_DIR", None)
    if chk_dir is not None:
        return Path(chk_dir) / "Set_Pack_Odds.json"
    return Path(Core.config.get_live_base_dir()) / "Data" / "Checklists_and_Resources" / "Set_Pack_Odds.json"


def load_set_pack_odds(pack_odds_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Safely loads and mtime-caches `Data/Checklists_and_Resources/Set_Pack_Odds.json`."""
    target = Core.config.resolve_sandbox_read_path(resolve_set_pack_odds_path(pack_odds_path))
    try:
        st = target.stat()
    except OSError:
        return {}
    ck = (os.path.normcase(str(target.resolve())), int(st.st_mtime_ns), int(st.st_size))
    with _PACK_ODDS_JSON_LOCK:
        hit = _PACK_ODDS_JSON_CACHE.get(ck)
        if hit is not None:
            return hit
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        data = raw if isinstance(raw, dict) else {}
    except Exception:
        data = {}
    with _PACK_ODDS_JSON_LOCK:
        stale = [k for k in _PACK_ODDS_JSON_CACHE if k[0] == ck[0] and k != ck]
        for sk in stale:
            _PACK_ODDS_JSON_CACHE.pop(sk, None)
        if len(_PACK_ODDS_JSON_CACHE) > 8:
            _PACK_ODDS_JSON_CACHE.clear()
        _PACK_ODDS_JSON_CACHE[ck] = data
    return data


def _extract_subset_entry_from_pack_odds_dict(
    pack_odds_data: Mapping[str, Any],
    set_name: str,
    subset_name: str,
) -> tuple[bool, Optional[dict[str, Any]]]:
    """Returns `(set_found, subset_entry_or_none)` across common `Set_Pack_Odds.json` layouts."""
    if not isinstance(pack_odds_data, Mapping) or not set_name:
        return False, None

    sets_container = (
        pack_odds_data.get("sets")
        if isinstance(pack_odds_data.get("sets"), Mapping)
        else pack_odds_data
    )
    if not isinstance(sets_container, Mapping):
        return False, None

    set_clean = str(set_name or "").strip()
    set_canon = Core.config.canonical_set_key(set_clean)
    set_entry: Optional[Any] = None
    for k, v in sets_container.items():
        ks = str(k or "").strip()
        if ks in ("version", "schema_version", "updated_at", "metadata"):
            continue
        if ks == set_clean or ks.lower() == set_clean.lower() or Core.config.canonical_set_key(ks) == set_canon:
            set_entry = v
            break
    if set_entry is None:
        return False, None

    sub_clean = str(subset_name or "").strip() or "Base"
    sub_canon = Core.config.canonical_subset_key(sub_clean, set_clean)

    subs_obj: Any = None
    if isinstance(set_entry, Mapping):
        if isinstance(set_entry.get("subsets"), (Mapping, list)):
            subs_obj = set_entry.get("subsets")
        elif isinstance(set_entry.get("odds"), (Mapping, list)):
            subs_obj = set_entry.get("odds")
        else:
            subs_obj = set_entry
    elif isinstance(set_entry, list):
        subs_obj = set_entry

    def _norm_entry(raw_e: Mapping[str, Any]) -> dict[str, Any]:
        pr_raw = raw_e.get("est_print_run")
        if pr_raw is None:
            pr_raw = raw_e.get("print_run")
        pr_int: Optional[int] = None
        if pr_raw is not None and str(pr_raw).strip():
            try:
                pr_int = int(float(str(pr_raw).strip().lstrip("#/")))
            except Exception:
                pr_int = _extract_print_run_int_from_text(pr_raw, sub_clean)
        rr_raw = raw_e.get("rarity_rank")
        rr_int: Optional[int] = None
        if rr_raw is not None and str(rr_raw).strip():
            try:
                rr_int = int(rr_raw)
            except Exception:
                rr_int = None
        return {
            "est_print_run": pr_int,
            "rarity_rank": rr_int,
            "odds": raw_e.get("odds"),
            "source": "pack_odds_json",
        }

    if isinstance(subs_obj, Mapping):
        for k, v in subs_obj.items():
            ks = str(k or "").strip()
            if ks == sub_clean or ks.lower() == sub_clean.lower() or Core.config.canonical_subset_key(ks, set_clean) == sub_canon:
                if isinstance(v, Mapping):
                    return True, _norm_entry(v)
    elif isinstance(subs_obj, list):
        for item in subs_obj:
            if not isinstance(item, Mapping):
                continue
            nm = str(item.get("subset_name") or item.get("subset") or item.get("name") or "").strip()
            if nm and (nm == sub_clean or nm.lower() == sub_clean.lower() or Core.config.canonical_subset_key(nm, set_clean) == sub_canon):
                return True, _norm_entry(item)

    return True, None


def get_subset_pack_odds_info(
    set_name: str,
    subset_name: str,
    *,
    pack_odds_data: Optional[Mapping[str, Any]] = None,
    pack_odds_path: Optional[Path | str] = None,
) -> tuple[bool, Optional[dict[str, Any]]]:
    """
    Returns `(has_set_pack_odds, subset_rarity_info)` using:
      1. `pack_odds_data` if explicitly supplied
      2. `Core.pack_odds_engine.get_subset_rarity_info` (lazy import) when no custom path override
      3. Direct safe read of `Set_Pack_Odds.json`
    """
    if pack_odds_data is not None:
        return _extract_subset_entry_from_pack_odds_dict(pack_odds_data, set_name, subset_name)

    if pack_odds_path is None:
        try:
            from Core.pack_odds_engine import get_subset_rarity_info as _po_get  # type: ignore[import-not-found]

            res = _po_get(set_name, subset_name)
            if isinstance(res, dict) and (res.get("est_print_run") is not None or res.get("rarity_rank") is not None or res.get("found")):
                pr_v = res.get("est_print_run")
                rr_v = res.get("rarity_rank")
                return True, {
                    "est_print_run": int(pr_v) if pr_v is not None else None,
                    "rarity_rank": int(rr_v) if rr_v is not None else None,
                    "odds": res.get("odds"),
                    "source": "pack_odds_engine",
                }
        except Exception:
            pass

    data = load_set_pack_odds(pack_odds_path=pack_odds_path)
    if not data:
        return False, None
    return _extract_subset_entry_from_pack_odds_dict(data, set_name, subset_name)


def extract_ocr_serial_from_bundle(ocr_bundle: Any) -> str:
    """
    Extracts a clean stamped serial print-run denominator (e.g. `'50'`, `'2026'`, `'1'`)
    from an `ocr_bundle` dict/list when OCR detected an `/XX` serial stamp.
    """
    if not ocr_bundle:
        return ""
    if isinstance(ocr_bundle, Mapping):
        for k in ("stamped_pr", "detected_serial_denom", "ocr_print_run", "serial_denom", "Print_Run"):
            v = ocr_bundle.get(k)
            if v is not None and str(v).strip():
                fmt = Core.config.format_print_run(v)
                if fmt:
                    return fmt
        texts: list[str] = []
        for lk in (
            "full_lines", "back_single_pass_lines", "ricoh_0deg",
            "header_norm", "header_inv", "corner_zoom", "lines", "ocr_lines",
        ):
            lv = ocr_bundle.get(lk)
            if isinstance(lv, (list, tuple)):
                texts.extend(str(x) for x in lv if x)
        for tk in ("raw_text", "text", "back_ocr_text", "front_ocr_text"):
            tv = ocr_bundle.get(tk)
            if isinstance(tv, str) and tv.strip():
                texts.append(tv)
        blob = "\n".join(texts)
    elif isinstance(ocr_bundle, (list, tuple)):
        blob = "\n".join(str(x) for x in ocr_bundle if x)
    else:
        blob = str(ocr_bundle or "")

    if not blob.strip():
        return ""
    for m in re.finditer(r"(?:#\s*/\s*(\d{1,4})\b|\b(\d{1,4})\s*/\s*(\d{1,4})\b)", blob):
        if m.group(1):
            denom = int(m.group(1))
            if 1 <= denom <= 2500 and not (1950 <= denom <= 2024):
                return Core.config.format_print_run(str(denom))
        elif m.group(2) and m.group(3):
            num = int(m.group(2))
            denom = int(m.group(3))
            if 1 <= num <= denom <= 2500 and not (1950 <= denom <= 2024):
                return Core.config.format_print_run(str(denom))
    return ""


@contextlib.contextmanager
def rarity_guardrail_context(
    *,
    parallel_heavy_stack: Optional[bool] = None,
    serial_detected: Optional[bool] = None,
    ocr_print_run: Optional[str | int] = None,
) -> Iterator[None]:
    """Thread-local guardrail context propagating `parallel_heavy_stack` and OCR `/XX` serial flags."""
    prev = getattr(_RARITY_GUARDRAIL_TLS, "state", None)
    new_state = dict(prev) if isinstance(prev, dict) else {}
    if parallel_heavy_stack is not None:
        new_state["parallel_heavy_stack"] = bool(parallel_heavy_stack)
    if serial_detected is not None:
        new_state["serial_detected"] = bool(serial_detected)
    if ocr_print_run is not None:
        new_state["ocr_print_run"] = ocr_print_run
    _RARITY_GUARDRAIL_TLS.state = new_state
    try:
        yield
    finally:
        _RARITY_GUARDRAIL_TLS.state = prev


def _get_active_rarity_guardrail_state() -> dict[str, Any]:
    st = getattr(_RARITY_GUARDRAIL_TLS, "state", None)
    return dict(st) if isinstance(st, dict) else {}


def compute_rarity_log_prior(
    subset_name: str,
    *,
    set_name: str = "",
    est_print_run: Optional[int] = None,
    rarity_rank: Optional[int] = None,
    subset_tier: Optional[int] = None,
    max_delta: float = DEFAULT_RARITY_PRIOR_MAX_DELTA,
    parallel_heavy_stack: bool = False,
    serial_detected: bool = False,
    ocr_print_run: Optional[str | int] = None,
    pack_odds_data: Optional[Mapping[str, Any]] = None,
    pack_odds_path: Optional[Path | str] = None,
) -> float:
    """
    Computes a clamped `[-max_delta, +max_delta]` (default `±0.10`) log-prior confidence nudge
    favoring common Base / Insert / level-0 parallels over rare low-numbered foils.

    Rare-Batch Guardrails: returns `0.0` whenever EITHER:
      - `parallel_heavy_stack=True` (Scope Builder `Parallel-Heavy Stack`), OR
      - `serial_detected=True` or `ocr_print_run` is non-empty (`/XX` OCR serial detected).
    """
    if parallel_heavy_stack or serial_detected or (ocr_print_run is not None and str(ocr_print_run).strip() != ""):
        return 0.0

    cap = max(0.0, float(max_delta))
    if cap <= 0.0:
        return 0.0

    eff_pr = est_print_run
    eff_rank = rarity_rank
    if (eff_pr is None and eff_rank is None) and set_name:
        _, po_info = get_subset_pack_odds_info(
            set_name,
            subset_name,
            pack_odds_data=pack_odds_data,
            pack_odds_path=pack_odds_path,
        )
        if po_info:
            eff_pr = po_info.get("est_print_run")
            eff_rank = po_info.get("rarity_rank")

    if eff_pr is None:
        eff_pr = _extract_print_run_int_from_text("", subset_name)

    if subset_tier is None:
        subset_tier = int(classify_subset_taxonomy(subset_name, set_name=set_name)["subset_tier"])

    delta = 0.0
    if eff_pr is not None and int(eff_pr) >= 1:
        pr_val = max(1, int(eff_pr))
        # Centered log10 scale around /1000: /1 -> -cap, /1000 -> 0.0, /1000000 -> +cap
        delta = ((math.log10(float(pr_val)) - 3.0) / 3.0) * cap
    elif eff_rank is not None and int(eff_rank) >= 1:
        rk = int(eff_rank)
        if rk == 1:
            delta = 0.85 * cap
        elif rk == 2:
            delta = 0.45 * cap
        elif rk == 3:
            delta = 0.20 * cap
        else:
            delta = -min(cap, 0.22 * math.log1p(rk - 3) * (cap / 0.10))
    else:
        if subset_tier == SUBSET_TIER_BASE:
            delta = 0.85 * cap
        elif subset_tier == SUBSET_TIER_INSERT:
            delta = 0.60 * cap
        elif subset_tier == SUBSET_TIER_PARALLEL:
            delta = 0.30 * cap
        elif subset_tier == SUBSET_TIER_INSERT_1:
            delta = -0.25 * cap
        else:
            delta = -0.30 * cap

    return float(max(-cap, min(cap, delta)))


# ==============================================================================
# IMAGE & LINEAR ALGEBRA UTILITIES
# ==============================================================================
def _ensure_rgb_uint8(img: Any) -> np.ndarray:
    """Converts a PIL Image or ndarray into a contiguous `(H, W, 3)` RGB `uint8` array."""
    if Image is not None and isinstance(img, Image.Image):
        arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    else:
        arr = np.asarray(img)
        if arr.size == 0:
            return np.zeros((1, 1, 3), dtype=np.uint8)
        if arr.dtype == np.uint16:
            arr = (arr >> 8).astype(np.uint8)
        elif arr.dtype != np.uint8:
            arr_f = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=255.0, neginf=0.0)
            f_max = float(arr_f.max()) if arr_f.size > 0 else 0.0
            if 0.0 < f_max <= 1.001 and np.issubdtype(arr.dtype, np.floating):
                arr_f = arr_f * 255.0
            elif f_max > 255.5 and np.issubdtype(arr.dtype, np.integer):
                arr_f = arr_f / 257.0
            arr = np.clip(np.round(arr_f), 0.0, 255.0).astype(np.uint8)
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.ndim == 3 and arr.shape[2] == 1:
            g = arr[:, :, 0]
            arr = np.stack([g, g, g], axis=-1)
        elif arr.ndim == 3 and arr.shape[2] == 2:
            g = arr[:, :, 0]
            arr = np.stack([g, g, g], axis=-1)
        elif arr.ndim == 3 and arr.shape[2] >= 4:
            arr = arr[:, :, :3]
        elif arr.ndim != 3 or arr.shape[2] != 3:
            raise ValueError(f"Expected RGB image (H, W, 3), got shape {arr.shape}")
    return np.ascontiguousarray(arr, dtype=np.uint8)


def _l2_normalize(vec: np.ndarray, eps: float = 1e-6) -> np.ndarray:
    arr = np.nan_to_num(np.asarray(vec, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    norm = float(np.linalg.norm(arr))
    if norm < eps:
        return np.zeros_like(arr, dtype=np.float32)
    return (arr / norm).astype(np.float32)


def _l2_normalize_rows(mat: np.ndarray, eps: float = 1e-6) -> np.ndarray:
    arr = np.nan_to_num(np.asarray(mat, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    norms = np.linalg.norm(arr, axis=-1, keepdims=True)
    safe = np.where(norms < eps, 1.0, norms)
    out = arr / safe
    out = np.where(norms < eps, 0.0, out)
    return out.astype(np.float32)


def _cosine_sim_1d(a: np.ndarray, b: np.ndarray) -> float:
    va = _l2_normalize(a)
    vb = _l2_normalize(b)
    if float(np.linalg.norm(va)) < 1e-6 or float(np.linalg.norm(vb)) < 1e-6:
        return 0.0
    return float(np.clip(np.dot(va, vb), -1.0, 1.0))


def _patch_grid_cosine_sim(grid_a: np.ndarray, grid_b: np.ndarray) -> float:
    """Mean per-patch cosine similarity across aligned border patch grids `(N, D)`."""
    a = np.asarray(grid_a, dtype=np.float32)
    b = np.asarray(grid_b, dtype=np.float32)
    if a.shape != b.shape or a.ndim != 2 or a.shape[0] == 0:
        return _cosine_sim_1d(a.reshape(-1), b.reshape(-1))
    a_n = _l2_normalize_rows(a)
    b_n = _l2_normalize_rows(b)
    per_patch = np.sum(a_n * b_n, axis=1)
    return float(np.clip(np.mean(per_patch), -1.0, 1.0))


def _deterministic_projection_matrix(in_dim: int, out_dim: int, seed: int = 42071) -> np.ndarray:
    """Builds a fixed deterministic semi-orthogonal projection matrix `(in_dim, out_dim)`."""
    rng = np.random.default_rng(seed + in_dim * 31 + out_dim * 7)
    mat = rng.standard_normal((in_dim, out_dim)).astype(np.float32)
    q, _ = np.linalg.qr(mat, mode="reduced")
    if q.shape == (in_dim, out_dim):
        return q.astype(np.float32)
    # Fallback when in_dim < out_dim
    norms = np.maximum(1e-6, np.linalg.norm(mat, axis=0, keepdims=True))
    return (mat / norms).astype(np.float32)


# ==============================================================================
# PATCH EMBEDDING EXTRACTOR (ONNX DINOv2 + FAST DETERMINISTIC OFFLINE FALLBACK)
# ==============================================================================
class PatchEmbeddingExtractor:
    """
    Extracts structured patch embeddings from a canonical card RGB image:
      - `interior_vec`: `float32` `(D,)` L2-normalized player-identity vector
      - `border_patch_grid`: `float32` `(N_border, D)` structured as
            `[color_subspace | finish_texture_subspace | backbone_spatial_subspace]`
      - `full_vec`: `float32` `(D,)` L2-normalized whole-card vector

    Supports:
      1. Custom injected `backend_fn(card_rgb)`
      2. Frozen DINOv2 ONNX via `DmlExecutionProvider` -> `CPUExecutionProvider`
         (never assuming CUDA)
      3. Deterministic lightweight offline fallback (<5 ms/card, zero downloads)
    """

    def __init__(
        self,
        model_path: Optional[Path | str] = None,
        backend_fn: Optional[Callable[[np.ndarray], tuple[np.ndarray, np.ndarray, np.ndarray]]] = None,
        prefer_gpu: bool = True,
        border_rings: int = 2,
        grid_hw: tuple[int, int] = (21, 15),
        auto_discover_model: bool = True,
    ) -> None:
        self.model_path: Optional[Path] = Path(model_path) if model_path is not None else None
        self.backend_fn = backend_fn
        self.prefer_gpu = bool(prefer_gpu)
        self.auto_discover_model = bool(auto_discover_model)
        self.grid_hw = (max(5, int(grid_hw[0])), max(5, int(grid_hw[1])))
        max_rings = max(1, min(self.grid_hw[0], self.grid_hw[1]) // 2 - 1)
        self.border_rings = max(1, min(int(border_rings), max_rings))

        self.cell_px = 12
        self.color_dim = COLOR_DIM
        self.finish_dim = FINISH_DIM
        self.spatial_dim = SPATIAL_DIM
        self.embed_dim = EMBED_DIM
        self.color_slice = slice(0, COLOR_DIM)
        self.finish_slice = slice(COLOR_DIM, COLOR_DIM + FINISH_DIM)
        self.spatial_slice = slice(COLOR_DIM + FINISH_DIM, EMBED_DIM)

        # Precompute border / interior patch grid masks
        gh, gw = self.grid_hw
        rr, cc = np.meshgrid(np.arange(gh), np.arange(gw), indexing="ij")
        br = self.border_rings
        self._border_mask = (rr < br) | (rr >= gh - br) | (cc < br) | (cc >= gw - br)
        self._interior_mask = ~self._border_mask
        self.n_border_patches = int(np.sum(self._border_mask))
        self.n_interior_patches = int(np.sum(self._interior_mask))

        # Precompute normalized spatial coordinates for patches
        self._r_norm = (rr.astype(np.float32) / max(1, gh - 1)) * 2.0 - 1.0
        self._c_norm = (cc.astype(np.float32) / max(1, gw - 1)) * 2.0 - 1.0
        self._dist_center = np.sqrt(self._r_norm ** 2 + self._c_norm ** 2) / math.sqrt(2.0)
        edge_d = np.minimum(
            np.minimum(rr, gh - 1 - rr) / max(1.0, gh / 2.0),
            np.minimum(cc, gw - 1 - cc) / max(1.0, gw / 2.0),
        )
        self._edge_prox = (1.0 - edge_d).astype(np.float32)

        # Runtime ONNX session state
        self._session: Any = None
        self._input_name: Optional[str] = None
        self._input_size_hw: tuple[int, int] = (224, 224)
        self._proj_cache: dict[tuple[int, int], np.ndarray] = {}
        self.backend_mode: str = "offline_fallback"
        self.provider: str = "offline_cpu"
        self.load_error: Optional[str] = None

        if self.backend_fn is not None:
            self.backend_mode = "custom_fn"
            self.provider = "custom_fn"
        elif self.model_path is not None:
            self._init_onnx_session(self.model_path)
        elif self.auto_discover_model:
            models_dir = getattr(Core.config, "NEURAL_MODELS_DIR", None)
            if models_dir is not None:
                cand = Path(models_dir) / "dinov2_vits14.onnx"
                if cand.is_file():
                    self.model_path = cand
                    self._init_onnx_session(cand)

    def _init_onnx_session(self, model_path: Path) -> None:
        """
        Loads an ONNX model preferring `DmlExecutionProvider` -> `CPUExecutionProvider`.
        Never assumes CUDA is installed; falls back cleanly to offline mode on any error.
        """
        if not model_path.is_file():
            self.backend_mode = "offline_fallback"
            self.provider = "offline_cpu"
            self.load_error = f"ONNX weights not found: {model_path}"
            return

        try:
            import onnxruntime as ort
        except Exception as exc:
            self.backend_mode = "offline_fallback"
            self.provider = "offline_cpu"
            self.load_error = f"onnxruntime unavailable: {exc}"
            return

        avail = list(ort.get_available_providers() or [])
        session = None
        active_provider = "CPUExecutionProvider"

        # Prefer DmlExecutionProvider pinned to resolved dGPU -> CPUExecutionProvider (never silently land on iGPU)
        if self.prefer_gpu and "DmlExecutionProvider" in avail:
            try:
                from Core.compute_backend import _is_small_igpu, load_compute_settings, resolve_target_gpu_device
                cfg_gpu = load_compute_settings(probe_vram=False)
                mode_s = str(cfg_gpu.get("compute_mode") or "auto").strip().lower()
                dev_id, dev_info = resolve_target_gpu_device(cfg_gpu)
                if mode_s != "cpu" and not (mode_s == "auto" and _is_small_igpu(dev_info)):
                    opts = ort.SessionOptions()
                    opts.enable_mem_pattern = False
                    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                    with dml_inference_guard("DmlExecutionProvider"):
                        session = ort.InferenceSession(
                            str(model_path),
                            sess_options=opts,
                            providers=["DmlExecutionProvider", "CPUExecutionProvider"],
                            provider_options=[{"device_id": int(dev_id)}, {}],
                        )
                    used = session.get_providers() or []
                    active_provider = used[0] if used else "DmlExecutionProvider"
            except Exception:
                session = None

        if session is None:
            try:
                session = ort.InferenceSession(
                    str(model_path),
                    providers=["CPUExecutionProvider"],
                )
                active_provider = "CPUExecutionProvider"
            except Exception as exc:
                self.backend_mode = "offline_fallback"
                self.provider = "offline_cpu"
                self.load_error = f"ONNX session init failed: {exc}"
                return

        try:
            inp = session.get_inputs()[0]
            self._input_name = inp.name
            shape = inp.shape
            if isinstance(shape, (list, tuple)) and len(shape) == 4:
                h_dim, w_dim = shape[2], shape[3]
                if isinstance(h_dim, int) and isinstance(w_dim, int) and h_dim >= 32 and w_dim >= 32:
                    self._input_size_hw = (h_dim, w_dim)
            self._session = session
            self.backend_mode = "onnx"
            self.provider = active_provider
            self.load_error = None
        except Exception as exc:
            self._session = None
            self.backend_mode = "offline_fallback"
            self.provider = "offline_cpu"
            self.load_error = f"ONNX input introspection failed: {exc}"

    def _to_cells(self, arr_2d: np.ndarray) -> np.ndarray:
        """Reshapes `(grid_h*cell_px, grid_w*cell_px)` into `(grid_h, grid_w, cell_px*cell_px)`."""
        gh, gw = self.grid_hw
        cp = self.cell_px
        return (
            arr_2d.reshape(gh, cp, gw, cp)
            .transpose(0, 2, 1, 3)
            .reshape(gh, gw, cp * cp)
        )

    def _to_quads(self, arr_2d: np.ndarray) -> np.ndarray:
        """Reshapes `(grid_h*cell_px, grid_w*cell_px)` into `(grid_h, grid_w, 4, (cell_px/2)^2)`."""
        gh, gw = self.grid_hw
        cp = self.cell_px
        half = cp // 2
        return (
            arr_2d.reshape(gh, 2, half, gw, 2, half)
            .transpose(0, 3, 1, 4, 2, 5)
            .reshape(gh, gw, 4, half * half)
        )

    def _extract_offline_grids(self, rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """
        Computes vectorized `(color_grid, finish_grid, spatial_grid, interior_vec)`
        with zero Python pixel/patch loops (~1.5-3 ms per card).
        """
        gh, gw = self.grid_hw
        cp = self.cell_px
        work_h, work_w = gh * cp, gw * cp

        interp = cv2.INTER_AREA if (rgb.shape[0] > work_h or rgb.shape[1] > work_w) else cv2.INTER_LINEAR
        work_rgb = cv2.resize(rgb, (work_w, work_h), interpolation=interp)

        # ------------------------------------------------------------------
        # 1. COLOR SUBSPACE (32-d) — smoothed lightly to ignore micro-sparkles
        # ------------------------------------------------------------------
        smooth_rgb = cv2.GaussianBlur(work_rgb, (5, 5), 1.2)
        lab_s = cv2.cvtColor(smooth_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
        hsv_s = cv2.cvtColor(smooth_rgb, cv2.COLOR_RGB2HSV).astype(np.float32)
        rgb_s_f = smooth_rgb.astype(np.float32) * (1.0 / 255.0)

        l_c = (lab_s[:, :, 0] / 255.0 - 0.5) * 2.0
        a_c = (lab_s[:, :, 1] - 128.0) / 128.0
        b_c = (lab_s[:, :, 2] - 128.0) / 128.0
        chroma_map = np.sqrt(a_c * a_c + b_c * b_c)

        h_map = hsv_s[:, :, 0]  # [0, 179]
        s_map = hsv_s[:, :, 1] / 255.0
        v_map = hsv_s[:, :, 2] / 255.0

        r_c = (rgb_s_f[:, :, 0] - 0.5) * 2.0
        g_c = (rgb_s_f[:, :, 1] - 0.5) * 2.0
        bl_c = (rgb_s_f[:, :, 2] - 0.5) * 2.0

        l_cells = self._to_cells(l_c)
        a_cells = self._to_cells(a_c)
        b_cells = self._to_cells(b_c)
        r_cells = self._to_cells(r_c)
        g_cells = self._to_cells(g_c)
        bl_cells = self._to_cells(bl_c)
        h_cells = self._to_cells(h_map)
        s_cells = self._to_cells(s_map)
        v_cells = self._to_cells(v_map)
        ch_cells = self._to_cells(chroma_map)

        # Soft 12-bin hue histogram weighted by saturation
        h_pos = (h_cells / 180.0) * 12.0
        h_bin0 = np.floor(h_pos).astype(np.int32) % 12
        h_bin1 = (h_bin0 + 1) % 12
        h_frac = (h_pos - np.floor(h_pos)).astype(np.float32)
        hue_hist = np.empty((gh, gw, 12), dtype=np.float32)
        for k in range(12):
            w_k = np.where(h_bin0 == k, 1.0 - h_frac, 0.0) + np.where(h_bin1 == k, h_frac, 0.0)
            hue_hist[:, :, k] = np.mean(s_cells * w_k, axis=-1) * 3.0

        # 3 achromatic luminance bins weighted by (1 - S)
        achrom_w = np.clip(1.0 - s_cells, 0.0, 1.0)
        achrom_dark = np.mean(achrom_w * np.clip(1.0 - 2.5 * v_cells, 0.0, 1.0), axis=-1) * 1.6
        achrom_mid = np.mean(achrom_w * np.exp(-((v_cells - 0.52) / 0.22) ** 2), axis=-1) * 1.4
        achrom_light = np.mean(achrom_w * np.clip((v_cells - 0.62) / 0.38, 0.0, 1.0), axis=-1) * 1.6

        color_feats = np.empty((gh, gw, COLOR_DIM), dtype=np.float32)
        color_feats[:, :, 0] = np.mean(l_cells, axis=-1)
        color_feats[:, :, 1] = np.mean(a_cells, axis=-1) * 2.2
        color_feats[:, :, 2] = np.mean(b_cells, axis=-1) * 2.2
        color_feats[:, :, 3] = np.median(l_cells, axis=-1)
        color_feats[:, :, 4] = np.median(a_cells, axis=-1) * 2.2
        color_feats[:, :, 5] = np.median(b_cells, axis=-1) * 2.2
        color_feats[:, :, 6] = np.mean(r_cells, axis=-1)
        color_feats[:, :, 7] = np.mean(g_cells, axis=-1)
        color_feats[:, :, 8] = np.mean(bl_cells, axis=-1)
        color_feats[:, :, 9] = np.median(r_cells, axis=-1)
        color_feats[:, :, 10] = np.median(g_cells, axis=-1)
        color_feats[:, :, 11] = np.median(bl_cells, axis=-1)
        color_feats[:, :, 12:24] = hue_hist
        color_feats[:, :, 24] = achrom_dark
        color_feats[:, :, 25] = achrom_mid
        color_feats[:, :, 26] = achrom_light
        color_feats[:, :, 27] = np.mean(s_cells, axis=-1) * 2.0 - 1.0
        color_feats[:, :, 28] = np.mean(ch_cells, axis=-1) * 2.5 - 0.5
        color_feats[:, :, 29] = np.mean(v_cells, axis=-1) * 2.0 - 1.0
        color_feats[:, :, 30] = np.percentile(s_cells, 75, axis=-1) * 2.0 - 1.0
        color_feats[:, :, 31] = np.percentile(ch_cells, 75, axis=-1) * 2.5 - 0.5

        color_norm = _l2_normalize_rows(color_feats)

        # ------------------------------------------------------------------
        # 2. FINISH / MICRO-TEXTURE SUBSPACE (32-d) — color-invariant physics
        # ------------------------------------------------------------------
        lab_raw = cv2.cvtColor(work_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
        gray = lab_raw[:, :, 0] / 255.0
        a_raw = (lab_raw[:, :, 1] - 128.0) / 128.0
        b_raw = (lab_raw[:, :, 2] - 128.0) / 128.0

        # Multi-scale Difference-of-Gaussians (fine speckle vs mid crackle vs broad foil sheen)
        g_fine = cv2.GaussianBlur(gray, (3, 3), 0.75)
        g_mid = cv2.GaussianBlur(gray, (7, 7), 1.6)
        g_broad = cv2.GaussianBlur(gray, (17, 17), 4.0)
        hp1 = gray - g_fine
        hp2 = g_fine - g_mid
        hp3 = g_mid - g_broad

        lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        g_mag = np.sqrt(gx * gx + gy * gy)

        # Pinpoint glitter / sparkle detectors via 3x3 morphological top-hat & black-hat
        ell3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, ell3)
        blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, ell3)

        # Chromatic gradient & low-frequency iridescent hue sweep (Rainbow Foil / Holofoil)
        a_sm = cv2.GaussianBlur(a_raw, (9, 9), 2.5)
        b_sm = cv2.GaussianBlur(b_raw, (9, 9), 2.5)
        ca_gx = cv2.Sobel(a_raw, cv2.CV_32F, 1, 0, ksize=3)
        ca_gy = cv2.Sobel(a_raw, cv2.CV_32F, 0, 1, ksize=3)
        cb_gx = cv2.Sobel(b_raw, cv2.CV_32F, 1, 0, ksize=3)
        cb_gy = cv2.Sobel(b_raw, cv2.CV_32F, 0, 1, ksize=3)
        chroma_grad = np.sqrt(ca_gx * ca_gx + ca_gy * ca_gy + cb_gx * cb_gx + cb_gy * cb_gy)

        cas_gx = cv2.Sobel(a_sm, cv2.CV_32F, 1, 0, ksize=3)
        cas_gy = cv2.Sobel(a_sm, cv2.CV_32F, 0, 1, ksize=3)
        cbs_gx = cv2.Sobel(b_sm, cv2.CV_32F, 1, 0, ksize=3)
        cbs_gy = cv2.Sobel(b_sm, cv2.CV_32F, 0, 1, ksize=3)
        chroma_lf_grad = np.sqrt(cas_gx * cas_gx + cas_gy * cas_gy + cbs_gx * cbs_gx + cbs_gy * cbs_gy)

        hp1_c = self._to_cells(hp1)
        hp2_c = self._to_cells(hp2)
        hp3_c = self._to_cells(hp3)
        lap_c = self._to_cells(lap)
        gx_c = self._to_cells(gx)
        gy_c = self._to_cells(gy)
        gmag_c = self._to_cells(g_mag)
        th_c = self._to_cells(tophat)
        bh_c = self._to_cells(blackhat)
        cg_c = self._to_cells(chroma_grad)
        clfg_c = self._to_cells(chroma_lf_grad)
        asm_c = self._to_cells(a_sm)
        bsm_c = self._to_cells(b_sm)

        e1 = np.sqrt(np.mean(hp1_c * hp1_c, axis=-1))
        e2 = np.sqrt(np.mean(hp2_c * hp2_c, axis=-1))
        e3 = np.sqrt(np.mean(hp3_c * hp3_c, axis=-1))
        e_tot = np.sqrt(e1 * e1 + e2 * e2 + e3 * e3) + 1e-4

        lap_m = np.mean(lap_c, axis=-1)
        th_m = np.mean(th_c, axis=-1)
        bh_m = np.mean(bh_c, axis=-1)
        cg_m = np.mean(cg_c, axis=-1)
        clfg_m = np.mean(clfg_c, axis=-1)
        asm_std = np.std(asm_c, axis=-1)
        bsm_std = np.std(bsm_c, axis=-1)

        # Smoothness indicator (high ~1.0 for flat Paper Base, ~0.0 for textured foils/glitter)
        texture_activity = 1.6 * e1 + 1.2 * e2 + 0.8 * e3 + 2.0 * clfg_m + 1.0 * (asm_std + bsm_std)
        smooth_ind = np.exp(-26.0 * texture_activity)
        tex_w = 1.0 - smooth_ind

        # Structure tensor coherence (isotropic Sandglitter -> ~0, directional Foil/Wave -> high)
        jxx = np.mean(gx_c * gx_c, axis=-1)
        jyy = np.mean(gy_c * gy_c, axis=-1)
        jxy = np.mean(gx_c * gy_c, axis=-1)
        j_trace = jxx + jyy + 1e-5
        coherence = np.sqrt(np.maximum(0.0, (jxx - jyy) ** 2 + 4.0 * jxy * jxy)) / j_trace

        # 4-bin gradient orientation histogram
        ang = np.arctan2(gy_c, gx_c) % np.pi  # [0, pi)
        ori_bin = np.floor((ang / np.pi) * 4.0).astype(np.int32) % 4
        gsum = np.sum(gmag_c, axis=-1) + 1e-5
        ori_hist = np.empty((gh, gw, 4), dtype=np.float32)
        for k in range(4):
            ori_hist[:, :, k] = (np.sum(np.where(ori_bin == k, gmag_c, 0.0), axis=-1) / gsum) * tex_w

        hp1_abs = np.abs(hp1_c)
        hp1_p95 = np.percentile(hp1_abs, 95, axis=-1)
        hp1_abs_m = np.mean(hp1_abs, axis=-1)
        hp1_peak = np.clip((hp1_p95 / (hp1_abs_m + 0.004) - 1.5) / 3.5, 0.0, 1.0) * tex_w

        irid_energy = clfg_m + 0.75 * (asm_std + bsm_std)
        irid_ratio = (irid_energy / (e1 + irid_energy + 0.008)) * tex_w
        speckle_ratio = (e1 / (e1 + irid_energy + 0.008)) * tex_w

        # Signed physics contrast channels to orthogonalize Glitter vs Foil vs Smooth Paper
        speckle_vs_irid = (speckle_ratio - irid_ratio) * 2.2
        iso_vs_aniso = (1.0 - 2.0 * coherence) * tex_w * 1.8
        fine_vs_broad = ((e1 - e3) / e_tot) * tex_w * 2.0
        tex_vs_smooth = (tex_w - smooth_ind) * 1.8

        finish_feats = np.empty((gh, gw, FINISH_DIM), dtype=np.float32)
        # Multi-scale ratios
        finish_feats[:, :, 0] = (e1 / e_tot) * tex_w * 1.8
        finish_feats[:, :, 1] = (e2 / e_tot) * tex_w * 1.4
        finish_feats[:, :, 2] = (e3 / e_tot) * tex_w * 1.6
        # Log-compressed amplitudes
        finish_feats[:, :, 3] = np.log1p(22.0 * e1)
        finish_feats[:, :, 4] = np.log1p(18.0 * e2)
        finish_feats[:, :, 5] = np.log1p(18.0 * e3)
        finish_feats[:, :, 6] = np.log1p(14.0 * lap_m)
        finish_feats[:, :, 7] = np.log1p(28.0 * th_m)
        finish_feats[:, :, 8] = np.log1p(28.0 * bh_m)
        # Sparkle / pinpoint glitter detectors
        finish_feats[:, :, 9] = np.log1p(18.0 * np.percentile(th_c, 95, axis=-1))
        finish_feats[:, :, 10] = np.log1p(18.0 * np.percentile(bh_c, 95, axis=-1))
        finish_feats[:, :, 11] = np.mean(th_c > 0.032, axis=-1) * 2.5
        finish_feats[:, :, 12] = np.mean(bh_c > 0.032, axis=-1) * 2.5
        finish_feats[:, :, 13] = hp1_peak * 1.4
        # Isotropic vs directional structure
        finish_feats[:, :, 14] = coherence * tex_w * 1.6
        finish_feats[:, :, 15] = (1.0 - coherence) * tex_w * 1.4
        finish_feats[:, :, 16:20] = ori_hist
        # Chromatic iridescence / foil sheen
        finish_feats[:, :, 20] = np.log1p(20.0 * clfg_m) * 1.6
        finish_feats[:, :, 21] = np.log1p(14.0 * cg_m)
        finish_feats[:, :, 22] = np.log1p(18.0 * asm_std) * 1.5
        finish_feats[:, :, 23] = np.log1p(18.0 * bsm_std) * 1.5
        finish_feats[:, :, 24] = irid_ratio * 2.0
        finish_feats[:, :, 25] = speckle_ratio * 2.0
        # Signed contrast channels & smooth matte Paper Base regime
        finish_feats[:, :, 26] = speckle_vs_irid
        finish_feats[:, :, 27] = iso_vs_aniso
        finish_feats[:, :, 28] = fine_vs_broad
        finish_feats[:, :, 29] = tex_vs_smooth
        finish_feats[:, :, 30] = smooth_ind * 2.2
        finish_feats[:, :, 31] = (smooth_ind * smooth_ind) * 1.8

        finish_norm = _l2_normalize_rows(finish_feats)

        # ------------------------------------------------------------------
        # 3. BACKBONE SPATIAL SUBSPACE (64-d) — 2x2 sub-block structure + stats
        # ------------------------------------------------------------------
        l_q = self._to_quads(l_c)
        a_q = self._to_quads(a_c)
        b_q = self._to_quads(b_c)
        gx_q = self._to_quads(gx)
        gy_q = self._to_quads(gy)
        gm_q = self._to_quads(g_mag)

        spatial_feats = np.empty((gh, gw, SPATIAL_DIM), dtype=np.float32)
        idx = 0
        for q_i in range(4):
            spatial_feats[:, :, idx] = np.mean(l_q[:, :, q_i, :], axis=-1)
            spatial_feats[:, :, idx + 1] = np.mean(a_q[:, :, q_i, :], axis=-1) * 1.8
            spatial_feats[:, :, idx + 2] = np.mean(b_q[:, :, q_i, :], axis=-1) * 1.8
            spatial_feats[:, :, idx + 3] = np.std(l_q[:, :, q_i, :], axis=-1) * 2.0
            spatial_feats[:, :, idx + 4] = np.std(a_q[:, :, q_i, :], axis=-1) * 2.5
            spatial_feats[:, :, idx + 5] = np.std(b_q[:, :, q_i, :], axis=-1) * 2.5
            spatial_feats[:, :, idx + 6] = np.mean(gm_q[:, :, q_i, :], axis=-1) * 2.0
            spatial_feats[:, :, idx + 7] = np.mean(gx_q[:, :, q_i, :], axis=-1) * 2.0
            spatial_feats[:, :, idx + 8] = np.mean(gy_q[:, :, q_i, :], axis=-1) * 2.0
            spatial_feats[:, :, idx + 9] = np.mean(np.abs(gx_q[:, :, q_i, :]), axis=-1) * 2.0
            spatial_feats[:, :, idx + 10] = np.mean(np.abs(gy_q[:, :, q_i, :]), axis=-1) * 2.0
            spatial_feats[:, :, idx + 11] = np.mean(np.abs(gx_q[:, :, q_i, :] + gy_q[:, :, q_i, :]), axis=-1) * 1.5
            idx += 12  # 48 dims

        spatial_feats[:, :, 48] = np.percentile(l_cells, 10, axis=-1)
        spatial_feats[:, :, 49] = np.percentile(l_cells, 25, axis=-1)
        spatial_feats[:, :, 50] = np.percentile(l_cells, 75, axis=-1)
        spatial_feats[:, :, 51] = np.percentile(l_cells, 90, axis=-1)
        spatial_feats[:, :, 52] = np.percentile(a_cells, 25, axis=-1) * 1.8
        spatial_feats[:, :, 53] = np.percentile(a_cells, 75, axis=-1) * 1.8
        spatial_feats[:, :, 54] = np.percentile(b_cells, 25, axis=-1) * 1.8
        spatial_feats[:, :, 55] = np.percentile(b_cells, 75, axis=-1) * 1.8
        spatial_feats[:, :, 56] = np.log1p(14.0 * lap_m)
        spatial_feats[:, :, 57] = np.log1p(18.0 * e1)
        spatial_feats[:, :, 58] = np.log1p(18.0 * e2)
        spatial_feats[:, :, 59] = np.log1p(18.0 * e3)
        spatial_feats[:, :, 60] = self._r_norm * 0.15
        spatial_feats[:, :, 61] = self._c_norm * 0.15
        spatial_feats[:, :, 62] = self._dist_center * 0.15
        spatial_feats[:, :, 63] = self._edge_prox * 0.15

        spatial_norm = _l2_normalize_rows(spatial_feats)

        # ------------------------------------------------------------------
        # 4. INTERIOR PLAYER-IDENTITY VECTOR (128-d = 4x2 spatial pyramid x 16)
        # ------------------------------------------------------------------
        br = self.border_rings
        int_color = color_feats[br : gh - br, br : gw - br, :6]
        int_spatial = spatial_feats[br : gh - br, br : gw - br, :10]
        int_combined = np.concatenate([int_color, int_spatial], axis=-1)  # (Hi, Wi, 16)

        row_splits = np.array_split(int_combined, 4, axis=0)
        pyramid_chunks: list[np.ndarray] = []
        for r_block in row_splits:
            for c_block in np.array_split(r_block, 2, axis=1):
                if c_block.size == 0:
                    pyramid_chunks.append(np.zeros((16,), dtype=np.float32))
                else:
                    pyramid_chunks.append(np.mean(c_block, axis=(0, 1)).astype(np.float32))
        interior_vec = _l2_normalize(np.concatenate(pyramid_chunks, axis=0))

        return color_norm, finish_norm, spatial_norm, interior_vec

    def _run_onnx_spatial_tokens(
        self,
        rgb: np.ndarray,
    ) -> Optional[tuple[np.ndarray, np.ndarray, np.ndarray]]:
        """
        Runs the loaded DINOv2 ONNX session and returns
        `(spatial_grid_norm (gh, gw, SPATIAL_DIM), onnx_interior_vec (EMBED_DIM,), onnx_cls_vec (EMBED_DIM,))`
        or `None` on any runtime error (triggering clean offline fallback).
        """
        if self._session is None or not self._input_name:
            return None
        try:
            in_h, in_w = self._input_size_hw
            resized = cv2.resize(rgb, (in_w, in_h), interpolation=cv2.INTER_AREA)
            arr = resized.astype(np.float32) * (1.0 / 255.0)
            arr = np.transpose(arr, (2, 0, 1))[None, ...]
            tensor = np.ascontiguousarray((arr - _IMAGENET_MEAN) / _IMAGENET_STD, dtype=np.float32)
            with dml_inference_guard(self.provider):
                outputs = self._session.run(None, {self._input_name: tensor})
            raw = np.asarray(outputs[0], dtype=np.float32)
        except Exception as exc:
            # Automatically demote to offline fallback on any GPU/DirectML/ONNX runtime error
            self._session = None
            self.backend_mode = "offline_fallback"
            self.provider = "offline_cpu"
            self.load_error = f"ONNX runtime fallback: {exc}"
            return None

        gh, gw = self.grid_hw

        def _get_proj(in_d: int, out_d: int) -> np.ndarray:
            key = (in_d, out_d)
            if key not in self._proj_cache:
                self._proj_cache[key] = _deterministic_projection_matrix(in_d, out_d)
            return self._proj_cache[key]

        if raw.ndim == 3 and raw.shape[1] >= 2:
            cls_tok = raw[0, 0, :]  # (C,)
            patch_toks = raw[0, 1:, :]  # (N_tok, C)
            n_tok, c_dim = patch_toks.shape
            side = int(round(math.sqrt(n_tok)))
            if side * side == n_tok and side >= 2:
                tok_grid = patch_toks.reshape(side, side, c_dim)
            else:
                tok_grid = np.broadcast_to(patch_toks.mean(axis=0, keepdims=True), (4, 4, c_dim)).copy()
            # Resize token grid to (gh, gw, c_dim) via channel-wise bilinear resize
            proj_s = _get_proj(c_dim, SPATIAL_DIM)
            tok_proj = tok_grid @ proj_s  # (side, side, SPATIAL_DIM)
            resized_grid = cv2.resize(tok_proj, (gw, gh), interpolation=cv2.INTER_LINEAR)
            spatial_grid_norm = _l2_normalize_rows(resized_grid)

            proj_e = _get_proj(c_dim, EMBED_DIM)
            cls_e = _l2_normalize(cls_tok @ proj_e)
            int_tok_mean = (tok_grid @ proj_e)
            int_grid_e = cv2.resize(int_tok_mean, (gw, gh), interpolation=cv2.INTER_LINEAR)
            int_e = _l2_normalize(np.mean(int_grid_e[self._interior_mask], axis=0))
            return spatial_grid_norm, int_e, cls_e

        # 2D pooled backbone output `(1, C)`
        vec = raw.reshape(-1)
        c_dim = int(vec.shape[0])
        proj_s = _get_proj(c_dim, SPATIAL_DIM)
        proj_e = _get_proj(c_dim, EMBED_DIM)
        sp_vec = _l2_normalize(vec @ proj_s)
        spatial_grid_norm = np.broadcast_to(sp_vec[None, None, :], (gh, gw, SPATIAL_DIM)).copy()
        full_e = _l2_normalize(vec @ proj_e)
        return spatial_grid_norm, full_e, full_e

    def extract(self, card_rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """
        Extracts `(interior_vec, border_patch_grid, full_vec)` from an RGB card image.
          - `interior_vec`: `float32` `(D,)` L2-normalized
          - `border_patch_grid`: `float32` `(N_border, D)` structured as
                `[color_subspace | finish_texture_subspace | backbone_spatial_subspace]`
          - `full_vec`: `float32` `(D,)` L2-normalized
        """
        rgb = _ensure_rgb_uint8(card_rgb)

        if self.backend_fn is not None:
            int_v, border_g, full_v = self.backend_fn(rgb)
            return (
                _l2_normalize(np.asarray(int_v, dtype=np.float32)),
                np.asarray(border_g, dtype=np.float32),
                _l2_normalize(np.asarray(full_v, dtype=np.float32)),
            )

        color_norm, finish_norm, spatial_norm, interior_vec = self._extract_offline_grids(rgb)

        onnx_cls: Optional[np.ndarray] = None
        if self._session is not None:
            onnx_out = self._run_onnx_spatial_tokens(rgb)
            if onnx_out is not None:
                onnx_spatial, onnx_interior, onnx_cls = onnx_out
                spatial_norm = _l2_normalize_rows(0.65 * onnx_spatial + 0.35 * spatial_norm)
                interior_vec = _l2_normalize(0.55 * onnx_interior + 0.45 * interior_vec)

        w_c, w_f, w_s = _SUBSPACE_WEIGHTS
        scale = 1.0 / _SUBSPACE_NORM
        border_color = color_norm[self._border_mask] * (w_c * scale)
        border_finish = finish_norm[self._border_mask] * (w_f * scale)
        border_spatial = spatial_norm[self._border_mask] * (w_s * scale)

        border_patch_grid = np.ascontiguousarray(
            np.concatenate([border_color, border_finish, border_spatial], axis=1),
            dtype=np.float32,
        )

        pooled_border = self.pool_border_embedding(border_patch_grid)
        if onnx_cls is not None:
            full_vec = _l2_normalize(0.45 * onnx_cls + 0.30 * interior_vec + 0.25 * pooled_border)
        else:
            full_vec = _l2_normalize(0.50 * interior_vec + 0.50 * pooled_border)

        return interior_vec, border_patch_grid, full_vec

    def pool_border_embedding(self, border_patch_grid: np.ndarray) -> np.ndarray:
        """Pools `(N_border, D)` border patch grid into a single L2-normalized `(D,)` vector."""
        grid = np.asarray(border_patch_grid, dtype=np.float32)
        if grid.ndim == 1:
            return _l2_normalize(grid)
        if grid.shape[0] == 0:
            return np.zeros((grid.shape[1],), dtype=np.float32)
        return _l2_normalize(np.mean(grid, axis=0))

    def extract_color_finish_vectors(
        self,
        border_patch_grid: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """
        Extracts L2-normalized `(color_vec, finish_vec)` from a structured
        `border_patch_grid` of shape `(N_border, D)`.
        """
        grid = np.asarray(border_patch_grid, dtype=np.float32)
        if grid.ndim == 1:
            grid = grid[None, :]
        dim = int(grid.shape[1]) if grid.ndim == 2 else 0
        if dim == self.embed_dim:
            c_slice = self.color_slice
            f_slice = self.finish_slice
        else:
            c_end = max(1, dim // 4)
            f_end = max(c_end + 1, dim // 2) if dim >= 2 else c_end
            c_slice = slice(0, c_end)
            f_slice = slice(c_end, min(dim, f_end))

        color_sub = grid[:, c_slice]
        finish_sub = grid[:, f_slice]
        color_vec = _l2_normalize(np.mean(color_sub, axis=0))
        finish_vec = _l2_normalize(np.mean(finish_sub, axis=0))
        return color_vec, finish_vec


# ==============================================================================
# ZERO-SHOT PARALLEL INFERENCER
# ==============================================================================
@dataclass
class ParallelCandidateScore:
    subset_name: str
    total_score: float
    interior_sim: float
    direct_sim: Optional[float]
    style_delta_sim: Optional[float]
    factorized_score: Optional[float]
    color_sim: Optional[float]
    finish_sim: Optional[float]
    prototype_sim: Optional[float]
    taxonomy: ParallelTaxonomyMatch
    breakdown: dict[str, Any] = field(default_factory=dict)


@dataclass
class _ExtractedRef:
    subset_name: str
    norm_key: str
    taxonomy: ParallelTaxonomyMatch
    interior_vec: np.ndarray
    border_grid: np.ndarray
    full_vec: np.ndarray
    color_vec: np.ndarray
    finish_vec: np.ndarray


def _norm_subset_key(name: str) -> str:
    return _normalize_parallel_text(name, strip_serials=False)


_PROTECTED_INSERT_TITLES = {
    "black gold",
    "1993 topps black gold",
    "topps black gold",
    "heavy lumber",
    "gold label",
    "gold medallion",
    "golden greats",
    "silver pack",
    "green light",
    "red hot rookies",
    "blue chip",
}

_FALSE_FOIL_CREATURE_KEYWORDS = (
    "koi fish",
    "cherry blossom",
    "pink foil",
    "green foil",
    "aqua foil",
    "magenta foil",
)


def detect_canonical_insert_root(
    candidate_parallels: list[str] | tuple[str, ...],
    taxonomy: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """
    Identifies the canonical Base-Insert root name (e.g. `"Beam Team"`, `"Stars of MLB"`,
    `"All Etch"`) when `candidate_parallels` represents a non-Base Insert family.
    Returns `None` when `"Base"` is present or when all candidates are pure parallels.
    """
    if not candidate_parallels:
        return None
    tax = taxonomy if taxonomy is not None else load_parallel_taxonomy()
    cleaned_pairs: list[tuple[str, str, ParallelTaxonomyMatch]] = []
    for raw_c in candidate_parallels:
        s_c = str(raw_c or "").strip()
        if not s_c:
            continue
        tm = decompose_parallel_name(s_c, taxonomy=tax)
        if tm.is_base:
            return None
        cleaned_pairs.append((s_c, _norm_subset_key(s_c), tm))

    if not cleaned_pairs:
        return None

    # 1. Pure non-parallel insert titles (neither color nor finish axis matched, or protected insert title)
    pure_roots = [
        raw_c
        for raw_c, nk, tm in cleaned_pairs
        if (not tm.color_matched and not tm.finish_matched and not any(k in nk for k in _FALSE_FOIL_CREATURE_KEYWORDS))
        or (nk in _PROTECTED_INSERT_TITLES)
    ]
    if pure_roots:
        # Prefer shortest canonical root (especially if prefix of sibling insert parallels)
        pure_roots.sort(key=lambda s: (len(s), s.lower()))
        return pure_roots[0]

    # 2. Prefix check: e.g. "Chrome Perspectives" vs "Chrome Perspectives Pink Foil"
    by_len = sorted(cleaned_pairs, key=lambda item: len(item[1]))
    shortest_raw, shortest_nk, _ = by_len[0]
    if shortest_nk and len(by_len) >= 2:
        prefix_hits = sum(
            1
            for _, other_nk, _ in by_len[1:]
            if other_nk.startswith(shortest_nk + " ")
        )
        if prefix_hits >= 1 and not any(k in shortest_nk for k in _FALSE_FOIL_CREATURE_KEYWORDS):
            return shortest_raw

    return None


def _fingerprint_rgb(rgb: np.ndarray) -> tuple[tuple[int, ...], bytes]:
    """Computes a fast, collision-resistant content fingerprint `(shape, blake2b_16)` for a contiguous RGB uint8 array."""
    digest = hashlib.blake2b(memoryview(rgb).cast("B"), digest_size=16).digest()
    return tuple(int(d) for d in rgb.shape), digest


class ZeroShotParallelInferencer:
    """
    Ranks candidate parallels for a scanned card even when Player A has ZERO
    reference scans of the target parallel, by combining:
      1. `interior_sim`: Player A photo identity match
      2. `direct_sim`: Direct border patch match when Player A has candidate P
      3. `style_delta_sim`: Cross-player border style delta
            `Delta_P = mean_i(v_{i,P} - v_{i,Base})`, `v_hat_{A,P} = v_{A,Base} + Delta_P`
      4. `factorized_score`: Conjunction-aware Color x Finish compositional match
            `0.35 * mean(color_sim, finish_sim) + 0.65 * sqrt(max(0, color_sim) * max(0, finish_sim))`
      5. `prototype_sim`: Optional `LocalScannerPrototypeBank.score_subset(...)`
    """

    # Fusion weights over parallel-specific evidence (renormalized over available signals)
    SIGNAL_WEIGHTS: dict[str, float] = {
        "direct_sim": 0.32,
        "style_delta_sim": 0.32,
        "factorized_score": 0.28,
        "prototype_sim": 0.22,
    }
    INTERIOR_BLEND_WEIGHT: float = 0.10
    FACTORIZED_ONLY_DISCOUNT: float = 0.80
    DEFAULT_REF_CACHE_MAX_SIZE: int = 4096
    DEFAULT_RARITY_PRIOR_MAX_DELTA: float = DEFAULT_RARITY_PRIOR_MAX_DELTA

    def __init__(
        self,
        extractor: Optional[PatchEmbeddingExtractor] = None,
        taxonomy_path: Optional[Path | str] = None,
        prototype_bank: Optional[Any] = None,
        model_path: Optional[Path | str] = None,
        prefer_gpu: bool = True,
        auto_discover_model: bool = True,
        signal_weights: Optional[dict[str, float]] = None,
        interior_blend_weight: Optional[float] = None,
        factorized_only_discount: Optional[float] = None,
        ref_cache_max_size: int = DEFAULT_REF_CACHE_MAX_SIZE,
        rarity_prior_max_delta: Optional[float] = None,
        pack_odds_path: Optional[Path | str] = None,
    ) -> None:
        self.extractor = (
            extractor
            if extractor is not None
            else PatchEmbeddingExtractor(
                model_path=model_path,
                prefer_gpu=prefer_gpu,
                auto_discover_model=auto_discover_model,
            )
        )
        self.taxonomy = load_parallel_taxonomy(taxonomy_path)
        self.prototype_bank = prototype_bank

        weights = dict(self.SIGNAL_WEIGHTS)
        if signal_weights:
            for k, v in signal_weights.items():
                weights[str(k)] = max(0.0, float(v))
        self.signal_weights: dict[str, float] = weights

        if interior_blend_weight is None:
            self.interior_blend_weight: float = float(self.INTERIOR_BLEND_WEIGHT)
        else:
            self.interior_blend_weight = max(0.0, min(1.0, float(interior_blend_weight)))

        if factorized_only_discount is None:
            self.factorized_only_discount: float = float(self.FACTORIZED_ONLY_DISCOUNT)
        else:
            self.factorized_only_discount = max(0.0, min(1.0, float(factorized_only_discount)))

        if rarity_prior_max_delta is None:
            self.rarity_prior_max_delta: float = float(
                Core.config.RUNTIME_CONFIG.get("rarity_prior_max_delta", self.DEFAULT_RARITY_PRIOR_MAX_DELTA)
                if hasattr(Core.config, "RUNTIME_CONFIG") and isinstance(Core.config.RUNTIME_CONFIG, Mapping)
                else self.DEFAULT_RARITY_PRIOR_MAX_DELTA
            )
        else:
            self.rarity_prior_max_delta = max(0.0, float(rarity_prior_max_delta))
        self.pack_odds_path: Optional[Path | str] = pack_odds_path

        self._ref_cache_max_size: int = max(0, int(ref_cache_max_size))
        self._ref_cache: OrderedDict[Any, _ExtractedRef] = OrderedDict()
        self._ref_cache_lock = threading.Lock()
        self._ref_cache_hits: int = 0
        self._ref_cache_misses: int = 0

    @property
    def backend_mode(self) -> str:
        return self.extractor.backend_mode

    @property
    def provider(self) -> str:
        return self.extractor.provider

    @property
    def ref_cache_stats(self) -> dict[str, int]:
        """Returns current bounded reference cache size, capacity, hits, and misses."""
        with self._ref_cache_lock:
            return {
                "size": len(self._ref_cache),
                "max_size": self._ref_cache_max_size,
                "hits": self._ref_cache_hits,
                "misses": self._ref_cache_misses,
            }

    def clear_ref_cache(self) -> None:
        """Clears cached reference embeddings and resets cache hit/miss counters."""
        with self._ref_cache_lock:
            self._ref_cache.clear()
            self._ref_cache_hits = 0
            self._ref_cache_misses = 0

    def _extract_ref(
        self,
        subset_name: str,
        img: Any,
        ref_key: Optional[str] = None,
    ) -> Optional[_ExtractedRef]:
        rgb: Optional[np.ndarray] = None
        cache_enabled = self._ref_cache_max_size > 0
        shape_key: Optional[tuple[int, ...]] = None
        digest: Optional[bytes] = None
        effective_ref_key = ref_key
        img_source = img

        # Support (ref_key, img_or_path) tuple or direct filesystem path (str / Path)
        if (
            effective_ref_key is None
            and isinstance(img_source, tuple)
            and len(img_source) == 2
            and isinstance(img_source[0], str)
        ):
            effective_ref_key = img_source[0]
            img_source = img_source[1]

        is_path_source = isinstance(img_source, (str, Path))
        if effective_ref_key is None and is_path_source:
            p_src = Path(img_source)
            try:
                st = p_src.stat()
                effective_ref_key = f"path:{str(p_src.resolve()).lower()}:{int(st.st_mtime_ns)}:{int(st.st_size)}"
            except Exception:
                effective_ref_key = f"path:{str(p_src).strip().lower()}"

        if cache_enabled:
            if effective_ref_key is not None:
                lookup_key: Any = ("ref_key", self.extractor.backend_mode, subset_name, str(effective_ref_key))
            else:
                rgb = _ensure_rgb_uint8(img_source)
                shape_key, digest = _fingerprint_rgb(rgb)
                lookup_key = ("img", self.extractor.backend_mode, subset_name, shape_key, digest)

            with self._ref_cache_lock:
                cached = self._ref_cache.get(lookup_key)
                if cached is not None:
                    self._ref_cache.move_to_end(lookup_key)
                    self._ref_cache_hits += 1
                    return cached

        if rgb is None:
            if is_path_source:
                loaded = _load_rgb_image_any(img_source)
                if loaded is None or loaded.size == 0:
                    return None
                try:
                    from Core.prototype_composites import is_macro_snippet_reference

                    is_mac, _ = is_macro_snippet_reference(loaded, subset_name=subset_name, is_rgb=True)
                    if is_mac:
                        return None
                except Exception:
                    pass
                if (loaded.shape[1], loaded.shape[0]) != (560, 784):
                    loaded = cv2.resize(loaded, (560, 784), interpolation=cv2.INTER_AREA)
                rgb = loaded
            elif callable(img_source):
                loaded = img_source()
                if loaded is None:
                    return None
                rgb = _ensure_rgb_uint8(loaded)
                try:
                    from Core.prototype_composites import is_macro_snippet_reference

                    is_mac, _ = is_macro_snippet_reference(rgb, subset_name=subset_name, is_rgb=True)
                    if is_mac:
                        return None
                except Exception:
                    pass
            else:
                rgb = _ensure_rgb_uint8(img_source)
                try:
                    from Core.prototype_composites import is_macro_snippet_reference

                    is_mac, _ = is_macro_snippet_reference(rgb, subset_name=subset_name, is_rgb=True)
                    if is_mac:
                        return None
                except Exception:
                    pass
        else:
            try:
                from Core.prototype_composites import is_macro_snippet_reference

                is_mac, _ = is_macro_snippet_reference(rgb, subset_name=subset_name, is_rgb=True)
                if is_mac:
                    return None
            except Exception:
                pass

        int_v, border_g, full_v = self.extractor.extract(rgb)
        color_v, finish_v = self.extractor.extract_color_finish_vectors(border_g)
        tax = decompose_parallel_name(subset_name, taxonomy=self.taxonomy)
        extracted = _ExtractedRef(
            subset_name=subset_name,
            norm_key=_norm_subset_key(subset_name),
            taxonomy=tax,
            interior_vec=int_v,
            border_grid=border_g,
            full_vec=full_v,
            color_vec=color_v,
            finish_vec=finish_v,
        )

        if cache_enabled:
            if effective_ref_key is not None:
                store_key: Any = ("ref_key", self.extractor.backend_mode, subset_name, str(effective_ref_key))
            else:
                store_key = ("img", self.extractor.backend_mode, subset_name, shape_key, digest)
            with self._ref_cache_lock:
                self._ref_cache_misses += 1
                self._ref_cache[store_key] = extracted
                self._ref_cache.move_to_end(store_key)
                while len(self._ref_cache) > self._ref_cache_max_size:
                    self._ref_cache.popitem(last=False)
        else:
            with self._ref_cache_lock:
                self._ref_cache_misses += 1

        return extracted

    @staticmethod
    def _as_image_list(val: Any) -> list[Any]:
        if val is None:
            return []
        if isinstance(val, (list, tuple)):
            return [x for x in val if x is not None]
        return [val]

    def _find_base_border_grid(
        self,
        refs_by_key: dict[str, list[_ExtractedRef]],
        root_key: Optional[str] = None,
    ) -> Optional[np.ndarray]:
        """Finds the Base (or canonical Insert root) reference border grid for a player."""
        if root_key and root_key in refs_by_key and refs_by_key[root_key]:
            grids = [r.border_grid for r in refs_by_key[root_key]]
            return np.mean(grids, axis=0).astype(np.float32)
        # Prefer exact "base" key first
        if "base" in refs_by_key and refs_by_key["base"]:
            grids = [r.border_grid for r in refs_by_key["base"]]
            return np.mean(grids, axis=0).astype(np.float32)
        base_grids: list[np.ndarray] = []
        for ref_list in refs_by_key.values():
            for ref in ref_list:
                if ref.taxonomy.is_base:
                    base_grids.append(ref.border_grid)
        if not base_grids:
            return None
        return np.mean(base_grids, axis=0).astype(np.float32)

    def _query_prototype_bank(
        self,
        set_name: str,
        subset_name: str,
        border_embedding: np.ndarray,
        card_rgb: np.ndarray,
        scanner_source: Optional[str],
    ) -> Optional[float]:
        bank = self.prototype_bank
        if bank is None or not hasattr(bank, "score_subset"):
            return None
        try:
            score = bank.score_subset(
                set_name=set_name,
                subset_name=subset_name,
                border_embedding=border_embedding,
                card_rgb=card_rgb,
                scanner_source=scanner_source,
            )
        except TypeError:
            # Graceful fallback for lightweight duck-typed mocks with narrower kwargs
            try:
                score = bank.score_subset(set_name, subset_name, border_embedding)
            except Exception:
                return None
        except Exception:
            return None

        if score is None:
            return None
        try:
            val = float(score)
        except Exception:
            return None
        if not math.isfinite(val):
            return None
        return float(np.clip(val, 0.0, 1.0))

    def infer(
        self,
        query_rgb: np.ndarray,
        candidate_parallels: list[str],
        player_refs: dict[str, np.ndarray | list[np.ndarray]],
        peer_refs: Optional[dict[str, dict[str, np.ndarray]]] = None,
        set_name: str = "",
        card_number: str = "",
        scanner_source: Optional[str] = None,
        canonical_insert_root: Optional[str] = None,
        base_insert_prior_margin: float = 0.06,
        eliminate_base_and_insert_root: bool = False,
        parallel_heavy_stack: Optional[bool] = None,
        serial_detected: Optional[bool] = None,
        ocr_print_run: Optional[str | int] = None,
        apply_rarity_prior: bool = True,
        pack_odds_data: Optional[Mapping[str, Any]] = None,
        pack_odds_path: Optional[Path | str] = None,
    ) -> list[ParallelCandidateScore]:
        """
        Scores and ranks all `candidate_parallels` descending by `total_score`
        with full transparent score breakdowns, a Strong Base-Insert Prior for non-Base inserts,
        and a clamped Set_Pack_Odds rarity log-prior (disabled on Rare-Batch Guardrails).
        """
        if not candidate_parallels:
            return []

        guardrail_ctx = _get_active_rarity_guardrail_state()
        eff_parallel_heavy_stack = bool(
            parallel_heavy_stack
            if parallel_heavy_stack is not None
            else guardrail_ctx.get("parallel_heavy_stack", False)
        )
        eff_ocr_print_run = ocr_print_run if ocr_print_run is not None else guardrail_ctx.get("ocr_print_run")
        eff_serial_detected = bool(
            (serial_detected if serial_detected is not None else guardrail_ctx.get("serial_detected", False))
            or (eff_ocr_print_run is not None and str(eff_ocr_print_run).strip() != "")
        )
        rarity_guardrail_active = bool(eff_parallel_heavy_stack or eff_serial_detected)
        eff_pack_odds_path = pack_odds_path if pack_odds_path is not None else self.pack_odds_path

        q_rgb = _ensure_rgb_uint8(query_rgb)
        q_interior, q_border, _q_full = self.extractor.extract(q_rgb)
        q_color, q_finish = self.extractor.extract_color_finish_vectors(q_border)
        q_border_pooled = self.extractor.pool_border_embedding(q_border)

        # 1. Extract all Player A references
        player_by_key: dict[str, list[_ExtractedRef]] = {}
        all_player_refs: list[_ExtractedRef] = []
        for sub_name, img_or_list in (player_refs or {}).items():
            imgs = self._as_image_list(img_or_list)
            if not imgs:
                continue
            nk = _norm_subset_key(sub_name)
            extracted_list = [r for r in (self._extract_ref(sub_name, im) for im in imgs) if r is not None]
            if extracted_list:
                player_by_key.setdefault(nk, []).extend(extracted_list)
                all_player_refs.extend(extracted_list)

        has_player_base_ref = any(r.taxonomy.is_base for r in all_player_refs)
        eff_insert_root = (
            str(canonical_insert_root).strip()
            if canonical_insert_root
            else (
                detect_canonical_insert_root(candidate_parallels, taxonomy=self.taxonomy)
                if not has_player_base_ref
                else None
            )
        )
        insert_root_nk = _norm_subset_key(eff_insert_root) if eff_insert_root else None

        player_base_grid = self._find_base_border_grid(player_by_key, root_key=insert_root_nk)

        # 2. Extract all Peer player references
        peers_extracted: dict[str, dict[str, list[_ExtractedRef]]] = {}
        all_peer_refs: list[_ExtractedRef] = []
        for peer_id, p_map in (peer_refs or {}).items():
            if not isinstance(p_map, dict):
                continue
            p_by_key: dict[str, list[_ExtractedRef]] = {}
            for sub_name, img_or_list in p_map.items():
                imgs = self._as_image_list(img_or_list)
                if not imgs:
                    continue
                nk = _norm_subset_key(sub_name)
                extracted_list = [r for r in (self._extract_ref(sub_name, im) for im in imgs) if r is not None]
                if extracted_list:
                    p_by_key.setdefault(nk, []).extend(extracted_list)
                    all_peer_refs.extend(extracted_list)
            if p_by_key:
                peers_extracted[str(peer_id)] = p_by_key

        # 3. Build color & finish reference pools across Player A + all Peers.
        #    Exclude fallback default axes on non-base references whose color or
        #    finish did not match so unrecognized inserts/relics never pollute
        #    the `base_white` or `paper_base` pools.
        default_color = str(self.taxonomy.get("default_color") or "base_white")
        default_finish = str(self.taxonomy.get("default_finish") or "paper_base")

        color_pools: dict[str, list[np.ndarray]] = {}
        finish_pools: dict[str, list[np.ndarray]] = {}
        implied_paper_refs: list[np.ndarray] = []
        for ref in all_player_refs + all_peer_refs:
            if ref.taxonomy.is_base or ref.taxonomy.color_matched:
                color_pools.setdefault(ref.taxonomy.color, []).append(ref.color_vec)
            if ref.taxonomy.is_base or ref.taxonomy.finish_matched:
                finish_pools.setdefault(ref.taxonomy.finish, []).append(ref.finish_vec)
            elif ref.taxonomy.color_matched and ref.taxonomy.color != default_color:
                implied_paper_refs.append(ref.finish_vec)

        if default_finish not in finish_pools and implied_paper_refs:
            finish_pools[default_finish] = implied_paper_refs

        color_protos: dict[str, np.ndarray] = {
            c_key: _l2_normalize(np.mean(vecs, axis=0))
            for c_key, vecs in color_pools.items()
            if vecs
        }
        finish_protos: dict[str, np.ndarray] = {
            f_key: _l2_normalize(np.mean(vecs, axis=0))
            for f_key, vecs in finish_pools.items()
            if vecs
        }

        # Baseline Player A interior similarity across all available Player A refs
        if all_player_refs:
            player_best_interior = max(_cosine_sim_1d(q_interior, r.interior_vec) for r in all_player_refs)
        else:
            player_best_interior = 0.0

        # Deduplicate candidates while preserving input order
        seen_cands: set[str] = set()
        unique_candidates: list[str] = []
        for cand in candidate_parallels:
            nk = _norm_subset_key(cand)
            if nk not in seen_cands:
                seen_cands.add(nk)
                unique_candidates.append(cand)

        results: list[ParallelCandidateScore] = []

        for cand in unique_candidates:
            cand_nk = _norm_subset_key(cand)
            cand_tax = decompose_parallel_name(cand, taxonomy=self.taxonomy)

            # (a) interior_sim against Player A
            direct_refs = player_by_key.get(cand_nk, [])
            if direct_refs:
                interior_sim = max(_cosine_sim_1d(q_interior, r.interior_vec) for r in direct_refs)
            else:
                interior_sim = player_best_interior

            # (b) direct_sim when Player A has candidate P
            direct_sim: Optional[float] = None
            if direct_refs:
                direct_sim = max(_patch_grid_cosine_sim(q_border, r.border_grid) for r in direct_refs)

            # (c) style_delta_sim: Delta_P = mean_i(v_{i,P} - v_{i,Base}), v_hat = v_{A,Base} + Delta_P
            style_delta_sim: Optional[float] = None
            style_delta_peer_count = 0
            is_insert_root_cand = bool(insert_root_nk and cand_nk == insert_root_nk)
            if not cand_tax.is_base and not is_insert_root_cand and player_base_grid is not None and peers_extracted:
                deltas: list[np.ndarray] = []
                for p_by_key in peers_extracted.values():
                    peer_p_refs = p_by_key.get(cand_nk)
                    if not peer_p_refs:
                        continue
                    peer_base_grid = self._find_base_border_grid(p_by_key, root_key=insert_root_nk)
                    if peer_base_grid is None:
                        continue
                    peer_p_grid = np.mean([r.border_grid for r in peer_p_refs], axis=0).astype(np.float32)
                    if peer_p_grid.shape == peer_base_grid.shape == player_base_grid.shape:
                        deltas.append(peer_p_grid - peer_base_grid)
                if deltas:
                    style_delta_peer_count = len(deltas)
                    delta_p = np.mean(deltas, axis=0).astype(np.float32)
                    synthesized_grid = player_base_grid + delta_p
                    style_delta_sim = _patch_grid_cosine_sim(q_border, synthesized_grid)

            # (d) color_sim, finish_sim, and conjunction-aware factorized_score
            #     - Unrecognized non-base subsets where neither axis matched keep
            #       color_sim=None, finish_sim=None, factorized_score=None.
            #     - Non-base color-only parallels with a distinct color (e.g., "Mini Black Border",
            #       "Silver Portrait") treat their implied finish as `paper_base` and score
            #       `finish_sim` against `finish_protos.get("paper_base")` normally.
            #     - Non-base finish-only parallels (e.g., "Chrome Refractor", "Filagree Foil")
            #       compute `factorized_score` cleanly from `finish_sim` without a 0.175x crush.
            implied_paper_finish = bool(
                not cand_tax.is_base
                and cand_tax.color_matched
                and not cand_tax.finish_matched
                and cand_tax.color != default_color
            )
            use_color = bool(cand_tax.is_base or cand_tax.color_matched)
            use_finish = bool(cand_tax.is_base or cand_tax.finish_matched or implied_paper_finish)
            c_proto = color_protos.get(cand_tax.color) if use_color else None
            f_proto = finish_protos.get(cand_tax.finish) if use_finish else None
            color_sim: Optional[float] = _cosine_sim_1d(q_color, c_proto) if c_proto is not None else None
            finish_sim: Optional[float] = _cosine_sim_1d(q_finish, f_proto) if f_proto is not None else None

            factorized_score: Optional[float] = None
            if color_sim is not None and finish_sim is not None:
                mean_cf = 0.5 * (color_sim + finish_sim)
                geom_cf = math.sqrt(max(0.0, color_sim) * max(0.0, finish_sim))
                factorized_score = float(0.35 * mean_cf + 0.65 * geom_cf)
            elif finish_sim is not None:
                if not cand_tax.is_base and cand_tax.finish_matched and not cand_tax.color_matched:
                    # Finish-only parallel (e.g., "Chrome Refractor", "Filagree Foil"):
                    # score directly from finish_sim without an artificial 0.85 ceiling so
                    # strong finish matches + style_delta_sim cleanly beat Base and mismatched
                    # colored foils.
                    factorized_score = float(max(0.0, finish_sim))
                else:
                    factorized_score = float(0.85 * max(0.0, finish_sim))
            elif color_sim is not None:
                if implied_paper_finish:
                    factorized_score = float(0.85 * max(0.0, color_sim))
                else:
                    # Non-base default-color without finish (e.g., "Clear /10") stays discounted
                    # so it cannot masquerade as Base on white paper scans.
                    factorized_score = float(0.35 * 0.5 * color_sim)

            # (e) Optional LocalScannerPrototypeBank integration
            prototype_sim = self._query_prototype_bank(
                set_name=set_name,
                subset_name=cand,
                border_embedding=q_border_pooled,
                card_rgb=q_rgb,
                scanner_source=scanner_source,
            )

            # (f) Weighted renormalized fusion over available parallel signals
            #     with a calibrated confidence discount for factorized-only
            #     candidates (no direct/peer-delta/prototype evidence) so naive
            #     weight renormalization to 1.0 cannot outrank strong direct_sim.
            active_signals: dict[str, float] = {}
            if direct_sim is not None:
                active_signals["direct_sim"] = direct_sim
            if style_delta_sim is not None:
                active_signals["style_delta_sim"] = style_delta_sim
            if factorized_score is not None:
                active_signals["factorized_score"] = factorized_score
            if prototype_sim is not None:
                active_signals["prototype_sim"] = prototype_sim

            has_direct_evidence = (
                direct_sim is not None
                or style_delta_sim is not None
                or prototype_sim is not None
            )
            evidence_confidence = 1.0

            active_weights: dict[str, float] = {}
            if active_signals:
                w_sum = sum(self.signal_weights.get(k, 0.0) for k in active_signals)
                if w_sum > 0.0:
                    parallel_score = 0.0
                    for k, val in active_signals.items():
                        w_norm = self.signal_weights.get(k, 0.0) / w_sum
                        active_weights[k] = round(w_norm, 4)
                        parallel_score += w_norm * val
                    if not has_direct_evidence:
                        evidence_confidence = self.factorized_only_discount
                        if parallel_score > 0.0:
                            parallel_score *= evidence_confidence
                else:
                    parallel_score = 0.0
                    evidence_confidence = 0.0
            else:
                if is_insert_root_cand:
                    # Canonical non-Base Insert root without direct border signal gets neutral baseline
                    parallel_score = 0.72
                    evidence_confidence = 0.85
                else:
                    parallel_score = 0.0
                    evidence_confidence = 0.0

            w_int = self.interior_blend_weight
            total_score = float((1.0 - w_int) * parallel_score + w_int * interior_sim)
            if is_insert_root_cand:
                # Apply canonical Base-Insert prior bonus (+0.045)
                total_score = float(min(1.0, total_score + 0.045))

            has_set_pack_odds = False
            pack_info: Optional[dict[str, Any]] = None
            rarity_prior_delta = 0.0
            if apply_rarity_prior and (set_name or pack_odds_data is not None or eff_pack_odds_path is not None):
                has_set_pack_odds, pack_info = get_subset_pack_odds_info(
                    set_name,
                    cand,
                    pack_odds_data=pack_odds_data,
                    pack_odds_path=eff_pack_odds_path,
                )
                if has_set_pack_odds:
                    rarity_prior_delta = compute_rarity_log_prior(
                        cand,
                        set_name=set_name,
                        est_print_run=pack_info.get("est_print_run") if pack_info else None,
                        rarity_rank=pack_info.get("rarity_rank") if pack_info else None,
                        max_delta=self.rarity_prior_max_delta,
                        parallel_heavy_stack=eff_parallel_heavy_stack,
                        serial_detected=eff_serial_detected,
                        ocr_print_run=eff_ocr_print_run,
                    )
                    if rarity_prior_delta != 0.0:
                        total_score = float(max(0.0, min(1.0, total_score + rarity_prior_delta)))

            breakdown = {
                "parallel_score": round(float(parallel_score), 6),
                "interior_sim": round(float(interior_sim), 6),
                "direct_sim": round(float(direct_sim), 6) if direct_sim is not None else None,
                "style_delta_sim": round(float(style_delta_sim), 6) if style_delta_sim is not None else None,
                "factorized_score": round(float(factorized_score), 6) if factorized_score is not None else None,
                "color_sim": round(float(color_sim), 6) if color_sim is not None else None,
                "finish_sim": round(float(finish_sim), 6) if finish_sim is not None else None,
                "prototype_sim": round(float(prototype_sim), 6) if prototype_sim is not None else None,
                "rarity_prior_delta": round(float(rarity_prior_delta), 6),
                "rarity_guardrail_active": bool(rarity_guardrail_active),
                "est_print_run": pack_info.get("est_print_run") if pack_info else None,
                "rarity_rank": pack_info.get("rarity_rank") if pack_info else None,
                "active_weights": active_weights,
                "evidence_confidence": round(float(evidence_confidence), 4),
                "color_ref_count": len(color_pools.get(cand_tax.color, [])) if use_color else 0,
                "finish_ref_count": len(finish_pools.get(cand_tax.finish, [])) if use_finish else 0,
                "style_delta_peer_count": style_delta_peer_count,
                "has_player_direct_ref": bool(direct_refs),
                "taxonomy": {
                    "color": cand_tax.color,
                    "finish": cand_tax.finish,
                    "is_base": cand_tax.is_base,
                    "color_matched": cand_tax.color_matched,
                    "finish_matched": cand_tax.finish_matched,
                },
                "backend": self.extractor.backend_mode,
                "provider": self.extractor.provider,
                "set_name": set_name,
                "card_number": card_number,
                "scanner_source": scanner_source,
            }

            results.append(
                ParallelCandidateScore(
                    subset_name=cand,
                    total_score=total_score,
                    interior_sim=float(interior_sim),
                    direct_sim=float(direct_sim) if direct_sim is not None else None,
                    style_delta_sim=float(style_delta_sim) if style_delta_sim is not None else None,
                    factorized_score=float(factorized_score) if factorized_score is not None else None,
                    color_sim=float(color_sim) if color_sim is not None else None,
                    finish_sim=float(finish_sim) if finish_sim is not None else None,
                    prototype_sim=float(prototype_sim) if prototype_sim is not None else None,
                    taxonomy=cand_tax,
                    breakdown=breakdown,
                )
            )

        # Strong Base-Insert Prior Gate: for non-Base Insert families (e.g. "Beam Team",
        # "Stars of MLB", "All Etch"), non-canonical parallels (Pink Foil, Green Foil, Koi Fish, etc.)
        # must clear `>= base_insert_prior_margin` (0.06) AND carry explicit color/foil evidence
        # (direct_sim, style_delta_sim, or prototype_sim) over the canonical insert root — UNLESS
        # Stage 2 (`eliminate_base_and_insert_root=True`) already proved the physical border is non-Base!
        if eliminate_base_and_insert_root and len(results) > 1:
            non_root_res = [
                r
                for r in results
                if not r.taxonomy.is_base and (not insert_root_nk or _norm_subset_key(r.subset_name) != insert_root_nk)
            ]
            if non_root_res:
                results = non_root_res
        elif insert_root_nk and len(results) > 1:
            root_entry = next(
                (r for r in results if _norm_subset_key(r.subset_name) == insert_root_nk),
                None,
            )
            if root_entry is not None:
                req_margin = max(0.0, float(base_insert_prior_margin))
                root_unboosted = float(root_entry.total_score - 0.045)
                root_direct = root_entry.direct_sim
                root_proto = root_entry.prototype_sim
                root_anchor_ev = (
                    root_direct
                    if root_direct is not None
                    else (root_proto if root_proto is not None else root_unboosted)
                )
                root_entry.breakdown["is_canonical_insert_root"] = True

                for cand_entry in results:
                    if cand_entry is root_entry:
                        continue
                    has_explicit_evidence = False
                    if cand_entry.direct_sim is not None and cand_entry.direct_sim >= root_anchor_ev + req_margin:
                        has_explicit_evidence = True
                    elif (
                        cand_entry.style_delta_sim is not None
                        and cand_entry.style_delta_sim >= root_anchor_ev + req_margin
                        and (cand_entry.color_sim is None or cand_entry.color_sim >= 0.52)
                    ):
                        has_explicit_evidence = True
                    elif (
                        cand_entry.prototype_sim is not None
                        and cand_entry.prototype_sim >= max(0.80, root_anchor_ev + req_margin)
                    ):
                        has_explicit_evidence = True

                    clears_score_margin = (cand_entry.total_score - root_unboosted) >= req_margin
                    if not (has_explicit_evidence and clears_score_margin):
                        if cand_entry.total_score >= root_entry.total_score - 0.010:
                            cand_entry.total_score = round(float(root_entry.total_score - 0.015), 6)
                            cand_entry.breakdown["blocked_by_base_insert_prior"] = True
                            root_entry.breakdown["base_insert_prior_applied"] = True

        results.sort(key=lambda r: r.total_score, reverse=True)
        return results


# ==============================================================================
# CARD SIZE-FAMILY CLASSIFICATION, FILTERING & MINI BACK DISAMBIGUATION
# ==============================================================================
_FRAMED_STANDARD_RE = re.compile(
    r"(?<!\w)(?:framed\s+mini|framed\s+silk|framed\s+cloth|rip\s+cards?|full[\s\-]+size)(?!\w)",
    re.IGNORECASE,
)
_OVERSIZED_RE = re.compile(
    r"(?<!\w)(?:oversized|5\s*\"?\s*x\s*7\s*\"?|box\s*loader|boxloader|box\s*topper|boxtopper|jumbo)(?!\w)",
    re.IGNORECASE,
)
_UNFRAMED_MINI_RE = re.compile(
    r"(?<!\w)(?:minis?|a\s*&\s*g\s+back|brooklyn\s+back|no\s+number|chrome\s+mini|tobacco|t206|topps\s+206)(?!\w)",
    re.IGNORECASE,
)


def classify_subset_size_family(subset_name: str, set_name: str = "") -> str:
    """
    Classifies a trading-card subset (with optional set context) into its physical
    card size family: ``"mini"``, ``"oversized"``, or ``"standard"``.

    Rules:
      - Framed Minis (``framed mini``, ``framed silk``, ``framed cloth``, ``rip card``,
        ``full-size``) -> ``"standard"`` (physical 2.5" x 3.5" frame).
      - Oversized (``oversized``, ``5x7``, ``5"x7"``, ``5 x 7``, ``boxloader``,
        ``box topper``, ``boxtopper``, ``jumbo``) -> ``"oversized"``.
      - Unframed Minis (``mini``, ``a&g back``, ``brooklyn back``, ``no number``,
        ``chrome mini``, ``tobacco``, ``t206``, ``topps 206``) -> ``"mini"``.
      - Default -> ``"standard"``.
    """
    sub = str(subset_name or "").strip().lower()
    st = str(set_name or "").strip().lower()
    combined = f"{sub} {st}".strip()
    if not combined:
        return "standard"

    # 1. Framed minis, rip cards, and explicit full-size cards are physically standard size
    if _FRAMED_STANDARD_RE.search(sub) or _FRAMED_STANDARD_RE.search(combined):
        return "standard"
    if "framed" in sub and any(tok in sub for tok in ("mini", "silk", "cloth")):
        return "standard"

    # 2. Oversized / 5x7 / boxloaders / jumbo
    if _OVERSIZED_RE.search(sub) or _OVERSIZED_RE.search(combined):
        return "oversized"

    # 3. Unframed Minis & tobacco-size cards
    if _UNFRAMED_MINI_RE.search(sub) or _UNFRAMED_MINI_RE.search(combined):
        return "mini"

    return "standard"


def filter_candidates_by_card_size(
    candidates: Any,
    effective_card_size: str,
    size_confidence: float = 0.0,
    explicit_override: bool = False,
    subset_col: str = "Subset",
    set_col: str = "Set",
    set_name: str = "",
) -> Any:
    """
    Filters candidate checklist rows / dicts / subset names by physical card size family.

    - Explicit override (``explicit_override=True``) always applies filtering.
    - In automatic mode (``explicit_override=False``), filtering applies only when
      ``size_confidence >= 0.75``.
    - ``"mini"``: restricts strictly to Mini-family subsets when any exist.
    - ``"standard"``: excludes Mini-only and Oversized-only subsets when standard
      candidates exist.
    - ``"oversized"``: restricts to Oversized subsets when any exist.
    - Optional ``set_name`` provides set context for plain subset strings or dicts
      lacking ``set_col`` (e.g. ``2024 Topps 206`` -> ``["Base", "Piedmont Back"]``).
    """
    eff = str(effective_card_size or "auto").strip().lower()
    if eff not in ("mini", "standard", "oversized"):
        return candidates
    if not explicit_override and float(size_confidence or 0.0) < 0.75:
        return candidates
    fallback_set = str(set_name or "").strip()

    # 1. pandas DataFrame support
    if hasattr(candidates, "iterrows") and hasattr(candidates, "columns"):
        if len(candidates) == 0:
            return candidates
        cols = set(candidates.columns)
        active_sub_col = subset_col if subset_col in cols else ("Subset_Parallel" if "Subset_Parallel" in cols else None)
        if active_sub_col is None:
            return candidates
        has_set_col = set_col in cols

        sub_series = candidates[active_sub_col].astype(str)
        if has_set_col:
            set_series = candidates[set_col].astype(str)
            sub_list = sub_series.tolist()
            set_list = set_series.tolist()
            fam_memo: dict[tuple[str, str], bool] = {}
            mask = []
            for sv, stv in zip(sub_list, set_list):
                eff_st = stv.strip() or fallback_set
                mk = (sv, eff_st)
                hit = fam_memo.get(mk)
                if hit is None:
                    hit = classify_subset_size_family(sv, eff_st) == eff
                    fam_memo[mk] = hit
                mask.append(hit)
        else:
            fam_memo_s: dict[str, bool] = {}
            mask = []
            for sv in sub_series.tolist():
                hit = fam_memo_s.get(sv)
                if hit is None:
                    hit = classify_subset_size_family(sv, fallback_set) == eff
                    fam_memo_s[sv] = hit
                mask.append(hit)

        if all(mask):
            return candidates
        if any(mask):
            filtered_df = candidates.loc[mask]
            # Build/attach unscoped index eagerly only if caller needs it; avoid needless full-DF copy
            return filtered_df
        return candidates

    # 2. Sequence of dicts or subset name strings
    if isinstance(candidates, (list, tuple)):
        if not candidates:
            return list(candidates)
        filtered: list[Any] = []
        for item in candidates:
            if isinstance(item, dict):
                sub_val = str(
                    item.get(subset_col)
                    or item.get("Subset_Parallel")
                    or item.get("subset")
                    or item.get("subset_name")
                    or ""
                )
                set_val = str(item.get(set_col) or item.get("set_name") or item.get("set") or fallback_set or "")
            else:
                sub_val = str(item or "")
                set_val = fallback_set
            if classify_subset_size_family(sub_val, set_val) == eff:
                filtered.append(item)
        return filtered if filtered else list(candidates)

    return candidates


def _safe_long_path_str(p: Path | str) -> str:
    """Windows long-path aware string (C9 `Core.safe_image_io.long_path` with local fallback)."""
    try:
        from Core.safe_image_io import long_path as _lp

        return str(_lp(p))
    except Exception:
        s = str(p)
        if os.name == "nt" and len(s) > 240 and not s.startswith("\\\\?\\"):
            try:
                s_abs = os.path.abspath(s)
            except Exception:
                s_abs = s
            if s_abs.startswith("\\\\"):
                return "\\\\?\\UNC\\" + s_abs.lstrip("\\")
            return "\\\\?\\" + s_abs
        return s


def _imread_bgr_safe(p: Path | str, flags: int = cv2.IMREAD_COLOR) -> Optional[np.ndarray]:
    """
    Unicode / long-path safe `cv2.imread` replacement: prefers `Core.safe_image_io.imread_safe` (C9),
    falling back to `np.fromfile` + `cv2.imdecode` (never raises; returns None on failure).
    """
    try:
        from Core.safe_image_io import imread_safe as _imread_safe

        return _imread_safe(p, flags)
    except ImportError:
        pass
    except Exception:
        return None
    try:
        buf = np.fromfile(_safe_long_path_str(p), dtype=np.uint8)
        if buf.size == 0:
            return None
        return cv2.imdecode(buf, flags)
    except Exception:
        return None


def _load_rgb_image_any(src: Any) -> Optional[np.ndarray]:
    """Loads a PIL Image, numpy ndarray, or filesystem path into an RGB uint8 array."""
    if src is None:
        return None
    if isinstance(src, (str, Path)):
        p = Path(src)
        if not p.exists() or not p.is_file():
            if not Path(_safe_long_path_str(p)).is_file():
                return None
        try:
            if Image is not None:
                with Image.open(_safe_long_path_str(p)) as im:
                    return _ensure_rgb_uint8(im)
            bgr = _imread_bgr_safe(p, cv2.IMREAD_COLOR)
            if bgr is None:
                return None
            return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        except Exception:
            return None
    try:
        return _ensure_rgb_uint8(src)
    except Exception:
        return None


def _extract_back_visual_signature(rgb: np.ndarray) -> dict[str, np.ndarray]:
    """
    Computes a compact, deterministic visual descriptor for a card Back image:
      - ``color_hist``: L2-normalized HSV + LAB color histogram
      - ``border_vec``: L2-normalized outer-perimeter color/tone descriptor
      - ``spatial_vec``: L2-normalized 4x6 grid mean LAB + edge-energy layout vector
    """
    resized = cv2.resize(rgb, (96, 144), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(resized, cv2.COLOR_RGB2HSV)
    lab = cv2.cvtColor(resized, cv2.COLOR_RGB2LAB).astype(np.float32)

    # 1. Color histograms (HSV + LAB)
    h_hist = cv2.calcHist([hsv], [0], None, [18], [0, 180]).flatten()
    s_hist = cv2.calcHist([hsv], [1], None, [8], [0, 256]).flatten()
    v_hist = cv2.calcHist([hsv], [2], None, [8], [0, 256]).flatten()
    l_hist = cv2.calcHist([lab.astype(np.uint8)], [0], None, [8], [0, 256]).flatten()
    a_hist = cv2.calcHist([lab.astype(np.uint8)], [1], None, [12], [0, 256]).flatten()
    b_hist = cv2.calcHist([lab.astype(np.uint8)], [2], None, [12], [0, 256]).flatten()
    color_hist = _l2_normalize(np.concatenate([h_hist, s_hist, v_hist, l_hist, a_hist, b_hist]).astype(np.float32))

    # 2. Outer perimeter border tone (12% strips)
    h_px, w_px = resized.shape[:2]
    bh = max(4, int(round(h_px * 0.12)))
    bw = max(4, int(round(w_px * 0.12)))
    strips = np.concatenate(
        [
            lab[:bh, :, :].reshape(-1, 3),
            lab[h_px - bh :, :, :].reshape(-1, 3),
            lab[bh : h_px - bh, :bw, :].reshape(-1, 3),
            lab[bh : h_px - bh, w_px - bw :, :].reshape(-1, 3),
        ],
        axis=0,
    )
    b_mean = strips.mean(axis=0) / 255.0
    b_std = strips.std(axis=0) / 128.0
    border_rgb_strips = np.concatenate(
        [
            resized[:bh, :, :].reshape(-1, 3),
            resized[h_px - bh :, :, :].reshape(-1, 3),
            resized[bh : h_px - bh, :bw, :].reshape(-1, 3),
            resized[bh : h_px - bh, w_px - bw :, :].reshape(-1, 3),
        ],
        axis=0,
    ).astype(np.float32)
    b_rgb_mean = border_rgb_strips.mean(axis=0) / 255.0
    border_vec = _l2_normalize(np.concatenate([b_mean, b_std, b_rgb_mean]).astype(np.float32))

    # 3. Spatial 4x6 grid mean LAB + Sobel edge magnitude (captures back layout & top-number presence)
    gray = cv2.cvtColor(resized, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    edge_mag = np.sqrt(gx * gx + gy * gy)

    grid_feats: list[float] = []
    rows, cols = 6, 4
    rh, cw = h_px // rows, w_px // cols
    for r_i in range(rows):
        y0, y1 = r_i * rh, (r_i + 1) * rh if r_i < rows - 1 else h_px
        for c_i in range(cols):
            x0, x1 = c_i * cw, (c_i + 1) * cw if c_i < cols - 1 else w_px
            cell_lab = lab[y0:y1, x0:x1, :].mean(axis=(0, 1)) / 255.0
            cell_edge = float(edge_mag[y0:y1, x0:x1].mean())
            grid_feats.extend([float(cell_lab[0]), float(cell_lab[1]), float(cell_lab[2]), cell_edge])
    spatial_vec = _l2_normalize(np.asarray(grid_feats, dtype=np.float32))

    return {
        "color_hist": color_hist,
        "border_vec": border_vec,
        "spatial_vec": spatial_vec,
        "mean_rgb": resized.astype(np.float32).mean(axis=(0, 1)),
    }


def _compare_back_signatures(sig_a: dict[str, np.ndarray], sig_b: dict[str, np.ndarray]) -> float:
    c_sim = max(0.0, _cosine_sim_1d(sig_a["color_hist"], sig_b["color_hist"]))
    b_sim = max(0.0, _cosine_sim_1d(sig_a["border_vec"], sig_b["border_vec"]))
    s_sim = max(0.0, _cosine_sim_1d(sig_a["spatial_vec"], sig_b["spatial_vec"]))
    # Penalize large global RGB shifts so distinct back tints (e.g. red Brooklyn vs cream A&G vs white) separate sharply
    rgb_diff = float(np.linalg.norm(sig_a["mean_rgb"] - sig_b["mean_rgb"])) / 441.673
    rgb_sim = max(0.0, 1.0 - rgb_diff)
    return float(np.clip(0.40 * c_sim + 0.20 * b_sim + 0.25 * s_sim + 0.15 * rgb_sim, 0.0, 1.0))


def _collect_back_refs_for_subset(
    subset_name: str,
    template_catalog: Optional[dict],
    reviewed_by_card: Optional[dict],
    set_name: str = "",
    card_number: str = "",
    max_refs: int = 4,
) -> list[Any]:
    """Collects back reference images/paths for a candidate subset from reviewed cards and template catalog."""
    refs: list[Any] = []
    seen_keys: set[str] = set()
    sub_norm = _norm_subset_key(subset_name)
    s_key = Core.config.canonical_set_key(set_name) if set_name else ""
    n_cnum = Core.config.norm(str(card_number or "").lstrip("#")) if card_number else ""

    def _add_ref(obj: Any):
        if obj is None or len(refs) >= max_refs:
            return
        if isinstance(obj, (str, Path)):
            s_p = str(obj).strip()
            if not s_p or s_p in seen_keys:
                return
            seen_keys.add(s_p)
            refs.append(s_p)
        else:
            refs.append(obj)

    def _sub_matches(cand_sub: str) -> bool:
        if _norm_subset_key(cand_sub) == sub_norm:
            return True
        if set_name:
            try:
                return Core.config.canonical_subset_key(cand_sub, set_name) == Core.config.canonical_subset_key(subset_name, set_name)
            except Exception:
                return False
        return False

    # 1. Reviewed cards (same scanner/lighting) — exact card first, then subset peers
    if isinstance(reviewed_by_card, dict) and reviewed_by_card:
        exact_keys = []
        if s_key and n_cnum:
            exact_keys.append((s_key, n_cnum))
        if set_name and card_number:
            exact_keys.append((set_name, str(card_number).lstrip("#")))
        for ek in exact_keys:
            for item in reviewed_by_card.get(ek, []) or []:
                if isinstance(item, (list, tuple)) and len(item) >= 5 and _sub_matches(str(item[0])):
                    _add_ref(item[4])
                elif isinstance(item, dict) and _sub_matches(str(item.get("subset") or item.get("Subset") or "")):
                    _add_ref(item.get("back_path") or item.get("back_img"))

        if len(refs) < max_refs and s_key:
            for k_rc, items in reviewed_by_card.items():
                if len(refs) >= max_refs:
                    break
                if isinstance(k_rc, tuple) and len(k_rc) >= 1 and str(k_rc[0]) == s_key:
                    for item in items or []:
                        if len(refs) >= max_refs:
                            break
                        if isinstance(item, (list, tuple)) and len(item) >= 5 and _sub_matches(str(item[0])):
                            _add_ref(item[4])
                        elif isinstance(item, dict) and _sub_matches(str(item.get("subset") or item.get("Subset") or "")):
                            _add_ref(item.get("back_path") or item.get("back_img"))

    # 2. Template catalog (supports both full set->subset->cards schema and simple subset->img/path schema)
    if isinstance(template_catalog, dict) and template_catalog and len(refs) < max_refs:
        # Check direct subset mapping first (e.g. {"Mini A&G Back": Path(...) or PIL.Image})
        for k_sub, val in template_catalog.items():
            if len(refs) >= max_refs:
                break
            if isinstance(k_sub, str) and _sub_matches(k_sub):
                if isinstance(val, dict):
                    if "back_path" in val or "back_img" in val:
                        _add_ref(val.get("back_path") or val.get("back_img"))
                    for bp in val.get("back_paths", []) or []:
                        _add_ref(bp)
                    cards_map = val.get("cards")
                    if isinstance(cards_map, dict):
                        if n_cnum and n_cnum in cards_map:
                            for rec in cards_map.get(n_cnum, []) or []:
                                if isinstance(rec, dict):
                                    _add_ref(rec.get("back_path") or rec.get("back_img"))
                        for c_recs in cards_map.values():
                            if len(refs) >= max_refs:
                                break
                            for rec in c_recs or []:
                                if isinstance(rec, dict):
                                    _add_ref(rec.get("back_path") or rec.get("back_img"))
                elif isinstance(val, (list, tuple)):
                    for item in val:
                        _add_ref(item)
                else:
                    _add_ref(val)

        # Check set-keyed catalog (canonical_set_key or raw set_name)
        set_buckets: list[dict] = []
        if s_key and isinstance(template_catalog.get(s_key), dict):
            set_buckets.append(template_catalog[s_key])
        if set_name and set_name != s_key and isinstance(template_catalog.get(set_name), dict):
            set_buckets.append(template_catalog[set_name])

        for sb in set_buckets:
            for t_sub, t_bkt in sb.items():
                if len(refs) >= max_refs:
                    break
                if not isinstance(t_sub, str) or not _sub_matches(t_sub):
                    continue
                if isinstance(t_bkt, dict):
                    if "back_path" in t_bkt or "back_img" in t_bkt:
                        _add_ref(t_bkt.get("back_path") or t_bkt.get("back_img"))
                    for bp in t_bkt.get("back_paths", []) or []:
                        _add_ref(bp)
                    cards_map = t_bkt.get("cards")
                    if isinstance(cards_map, dict):
                        # Exact card number first
                        for cn_k in (n_cnum, str(card_number or "").lstrip("#")):
                            if cn_k and cn_k in cards_map:
                                for rec in cards_map.get(cn_k, []) or []:
                                    if isinstance(rec, dict):
                                        _add_ref(rec.get("back_path") or rec.get("back_img"))
                        # Fallback to subset-level peer backs (shared design across Mini back variations)
                        for c_recs in cards_map.values():
                            if len(refs) >= max_refs:
                                break
                            for rec in c_recs or []:
                                if isinstance(rec, dict):
                                    _add_ref(rec.get("back_path") or rec.get("back_img"))
                elif isinstance(t_bkt, (list, tuple)):
                    for item in t_bkt:
                        _add_ref(item)
                else:
                    _add_ref(t_bkt)

    return refs


def disambiguate_mini_back_variation(
    back_img: Any,
    candidate_subsets: list[str] | tuple[str, ...],
    template_catalog: Optional[dict] = None,
    set_name: str = "",
    card_number: str = "",
    reviewed_by_card: Optional[dict] = None,
) -> dict[str, Any]:
    """
    Disambiguates Mini card variations that share identical Fronts (e.g. ``Mini``,
    ``Mini A&G Back``, ``Mini No Number``, ``Mini Brooklyn Back``) by comparing the
    cropped Back image against candidate Back reference templates/embeddings, with
    color-histogram & border-tone visual similarity fallback.

    Returns::

        {
            "best_subset": str,
            "scores": dict[str, float],
            "confidence": float,
            "used_back_templates": bool,
        }
    """
    dedup_cands: list[str] = []
    seen_c: set[str] = set()
    for c in candidate_subsets or []:
        s_c = str(c or "").strip()
        if s_c and s_c.lower() not in seen_c:
            seen_c.add(s_c.lower())
            dedup_cands.append(s_c)

    if not dedup_cands:
        return {
            "best_subset": "",
            "recommended_subset": "",
            "method": "none",
            "scores": {},
            "confidence": 0.0,
            "used_back_templates": False,
            "reason": "no_candidates",
        }
    if len(dedup_cands) == 1:
        return {
            "best_subset": dedup_cands[0],
            "recommended_subset": dedup_cands[0],
            "method": "none",
            "scores": {dedup_cands[0]: 1.0},
            "confidence": 1.0,
            "used_back_templates": False,
            "reason": "single_candidate",
        }

    q_rgb = _load_rgb_image_any(back_img)
    if q_rgb is None or q_rgb.size == 0:
        return {
            "best_subset": dedup_cands[0],
            "recommended_subset": dedup_cands[0],
            "method": "none",
            "scores": {c: 0.0 for c in dedup_cands},
            "confidence": 0.0,
            "used_back_templates": False,
            "reason": "invalid_back_image",
        }

    q_sig = _extract_back_visual_signature(q_rgb)

    scores: dict[str, float] = {}
    used_back_templates = False
    for cand in dedup_cands:
        ref_objs = _collect_back_refs_for_subset(
            cand,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            set_name=set_name,
            card_number=card_number,
        )
        sims: list[float] = []
        for robj in ref_objs:
            ref_rgb = _load_rgb_image_any(robj)
            if ref_rgb is None or ref_rgb.size == 0:
                continue
            ref_sig = _extract_back_visual_signature(ref_rgb)
            sims.append(_compare_back_signatures(q_sig, ref_sig))
        if sims:
            used_back_templates = True
            sims.sort(reverse=True)
            top_k = sims[:2]
            scores[cand] = round(float(sum(top_k) / len(top_k)), 4)

    if used_back_templates:
        for cand in dedup_cands:
            scores.setdefault(cand, 0.0)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        best_sub, top_s = ranked[0]
        second_s = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = max(0.0, top_s - second_s)
        confidence = round(float(np.clip(0.55 * top_s + 0.45 * min(1.0, margin * 4.0), 0.0, 1.0)), 4)
        return {
            "best_subset": best_sub,
            "recommended_subset": best_sub,
            "method": "back_template",
            "scores": scores,
            "confidence": confidence,
            "used_back_templates": True,
            "reason": f"back_template_match({best_sub}={top_s:.3f}, margin={margin:.3f})",
        }

    # Upgraded border/color/emblem heuristic fallback when no TCDB back templates are available
    resized_h = cv2.resize(q_rgb, (96, 144), interpolation=cv2.INTER_AREA)
    hsv_h = cv2.cvtColor(resized_h, cv2.COLOR_RGB2HSV)
    gray_h = cv2.cvtColor(resized_h, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
    hh, ww = resized_h.shape[:2]
    bh = max(4, int(round(hh * 0.12)))
    bw = max(4, int(round(ww * 0.12)))

    border_mask = np.zeros((hh, ww), dtype=bool)
    border_mask[:bh, :] = True
    border_mask[hh - bh :, :] = True
    border_mask[:, :bw] = True
    border_mask[:, ww - bw :] = True

    b_rgb = resized_h[border_mask].astype(np.float32)
    b_hsv = hsv_h[border_mask].astype(np.float32)
    br_m, bg_m, bb_m = float(b_rgb[:, 0].mean()), float(b_rgb[:, 1].mean()), float(b_rgb[:, 2].mean())

    # Outer border signals (Gold Border, Black Border)
    black_border_score = float(np.mean((b_hsv[:, 2] <= 75.0) & (b_hsv[:, 1] <= 120.0)))
    gold_border_score = float(
        np.mean(
            (b_hsv[:, 0] >= 12.0)
            & (b_hsv[:, 0] <= 38.0)
            & (b_hsv[:, 1] >= 75.0)
            & (b_hsv[:, 2] >= 105.0)
        )
    )
    gold_rgb_bias = max(0.0, ((br_m + bg_m) * 0.5 - bb_m) / 180.0)
    gold_signal = float(np.clip(0.65 * gold_border_score + 0.35 * gold_rgb_bias, 0.0, 1.0))

    # Global back tone signals (Brooklyn Red, A&G Back warm sepia + emblem density, neutral Mini Base)
    mean_rgb = q_sig["mean_rgb"]
    r_m, g_m, b_m = float(mean_rgb[0]), float(mean_rgb[1]), float(mean_rgb[2])
    red_bias = float(np.clip((r_m - max(g_m, b_m)) / 140.0, 0.0, 1.0))
    warm_sepia = float(np.clip(((r_m + g_m) * 0.5 - b_m) / 110.0, 0.0, 1.0))
    light_neutral = float(
        np.clip(
            (1.0 - (max(r_m, g_m, b_m) - min(r_m, g_m, b_m)) / 180.0) * (min(r_m, g_m, b_m) / 200.0),
            0.0,
            1.0,
        )
    )

    # Central decorative emblem edge density (A&G Back has ornate central crest/ad vs sparse text)
    center_gray = gray_h[int(hh * 0.22) : int(hh * 0.78), int(ww * 0.18) : int(ww * 0.82)]
    gx_c = cv2.Sobel(center_gray, cv2.CV_32F, 1, 0, ksize=3)
    gy_c = cv2.Sobel(center_gray, cv2.CV_32F, 0, 1, ksize=3)
    emblem_density = float(np.clip(np.mean(np.hypot(gx_c, gy_c)) * 2.4, 0.0, 1.0))

    for cand in dedup_cands:
        cl = cand.lower()
        if "gold" in cl and "border" in cl:
            sc = 0.25 + 0.65 * gold_signal - 0.25 * black_border_score - 0.15 * red_bias
        elif "black" in cl and "border" in cl:
            sc = 0.25 + 0.68 * black_border_score - 0.25 * gold_signal - 0.15 * red_bias
        elif "brooklyn" in cl:
            sc = 0.28 + 0.62 * red_bias - 0.20 * black_border_score
        elif "a&g" in cl or "a & g" in cl:
            sc = 0.30 + 0.42 * warm_sepia + 0.22 * emblem_density - 0.25 * red_bias - 0.25 * black_border_score
        elif "no number" in cl:
            sc = 0.28 + 0.32 * light_neutral - 0.20 * red_bias - 0.20 * black_border_score
        else:
            # Ordinary Mini / Mini Base: high light_neutral, low border/red/emblem anomalies
            sc = (
                0.34
                + 0.44 * light_neutral
                - 0.22 * red_bias
                - 0.25 * black_border_score
                - 0.22 * gold_signal
                - 0.14 * emblem_density
            )
        scores[cand] = round(float(np.clip(sc, 0.05, 0.92)), 4)

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    best_sub, top_s = ranked[0]
    second_s = ranked[1][1] if len(ranked) > 1 else 0.0
    margin = max(0.0, top_s - second_s)

    if margin >= 0.04 or (top_s >= 0.52 and margin >= 0.025):
        confidence = round(
            float(np.clip(0.45 + 0.16 * min(1.0, margin * 3.5) + 0.08 * max(0.0, top_s - 0.45), 0.45, 0.65)),
            4,
        )
        method = "border_color_heuristic"
        reason = (
            f"border_color_heuristic({best_sub}={top_s:.3f}, margin={margin:.3f}, "
            f"gold={gold_signal:.2f}, black={black_border_score:.2f}, red={red_bias:.2f}, "
            f"sepia={warm_sepia:.2f}, emblem={emblem_density:.2f})"
        )
    else:
        confidence = round(float(np.clip(0.25 * top_s + 0.25 * margin, 0.0, 0.35)), 4)
        method = "none"
        reason = f"inconclusive_heuristic(top={best_sub}:{top_s:.3f}, margin={margin:.3f})"

    return {
        "best_subset": best_sub,
        "recommended_subset": best_sub,
        "method": method,
        "scores": scores,
        "confidence": confidence,
        "used_back_templates": False,
        "reason": reason,
    }


# ==============================================================================
# v0.27.0-beta.25 — CLEAN PARALLEL CANDIDATES, TOPLOADER INNER-CARD LOCATOR,
# AND BASE-DELTA HARD-LOCK GATE
# ==============================================================================
_TELEMETRY_TOKEN_PREFIXES: tuple[str, ...] = (
    "grp:",
    "pargrp:",
    "backgrp:",
    "rej:",
    "belowconf",
    "[fs=",
    "fs=",
    "1v1:",
    "foil:",
    "zs:",
    "backvis:",
    "backonly:",
    "sn_basedisqualified",
    "sn_insertrootdisqualified",
    "insertpriorgate",
    "parlowconf",
    "gm_backrejected",
    "canvas_smoothpaperrejected",
    "blackborder_rejected",
    "goldborder_rejected",
    "varrejected",
    "relicrejected",
    "fmtreject",
    "noparallelrefs",
    "validated(",
    "visualverified(",
    "parallelselfcorrected(",
)

_TELEMETRY_SUBSTRINGS_RE = re.compile(
    r"(?:\bGrp\s*:|\bParGrp\s*:|\bBackGrp\s*:|\bRej\s*:|\bBelowConf\b|\[FS=|\bFS=[^|\]]*\|\s*T=)",
    re.IGNORECASE,
)


def is_telemetry_or_diagnostic_token(token: Any) -> bool:
    """Returns True if `token` is a diagnostic/telemetry string rather than a valid checklist Subset."""
    s = str(token or "").strip()
    if not s:
        return True
    low = s.lower()
    if any(low.startswith(p) for p in _TELEMETRY_TOKEN_PREFIXES):
        return True
    if _TELEMETRY_SUBSTRINGS_RE.search(s):
        return True
    if low.endswith("(noparallelrefs)") or low.endswith("(rejected)") or low.endswith("(locked)"):
        return True
    return False


def sanitize_parallel_candidates(
    raw_candidates: Any,
    valid_subsets: Optional[list[str] | tuple[str, ...] | set[str]] = None,
    set_name: str = "",
) -> tuple[list[str], list[str]]:
    """
    Separates raw candidate strings/lists into `(clean_valid_subsets, moved_diagnostic_signals)`.
    `clean_valid_subsets` ONLY contains valid checklist `Subset` names for `(Set, Card_Number)`
    (when `valid_subsets` is provided) and NEVER contains `Grp:...`, `Rej:...`, `BelowConf(...)`,
    or `[FS=...|T=...|P=...]`.
    """
    allowed_by_canon: dict[str, str] = {}
    allowed_by_lower: dict[str, str] = {}
    has_allowlist = valid_subsets is not None and len(list(valid_subsets)) > 0
    if has_allowlist:
        for vs in valid_subsets or ():
            vs_clean = str(vs or "").strip()
            if not vs_clean or is_telemetry_or_diagnostic_token(vs_clean):
                continue
            allowed_by_lower.setdefault(vs_clean.lower(), vs_clean)
            ck = Core.config.canonical_subset_key(vs_clean, set_name)
            allowed_by_canon.setdefault(ck, vs_clean)

    def _split_top_level_pipes(s: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        p_depth = 0
        b_depth = 0
        for ch in s:
            if ch == "(":
                p_depth += 1
                buf.append(ch)
            elif ch == ")":
                p_depth = max(0, p_depth - 1)
                buf.append(ch)
            elif ch == "[":
                b_depth += 1
                buf.append(ch)
            elif ch == "]":
                b_depth = max(0, b_depth - 1)
                buf.append(ch)
            elif ch == "|" and p_depth == 0 and b_depth == 0:
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            parts.append(tail)
        return parts

    raw_items: list[str] = []
    if isinstance(raw_candidates, str):
        for chunk in _split_top_level_pipes(raw_candidates):
            if chunk:
                raw_items.append(chunk)
    elif isinstance(raw_candidates, (list, tuple, set)):
        for it in raw_candidates:
            if isinstance(it, dict):
                sub_v = str(it.get("subset") or it.get("sub_cand") or it.get("name") or "").strip()
                det_v = str(it.get("detail") or it.get("score_detail") or "").strip()
                if sub_v:
                    raw_items.append(sub_v)
                if det_v:
                    raw_items.append(det_v)
            else:
                c_s = str(it or "").strip()
                if c_s:
                    raw_items.append(c_s)

    clean_subsets: list[str] = []
    seen_clean: set[str] = set()
    moved_diagnostics: list[str] = []

    for item in raw_items:
        # Check if token has trailing score/detail parentheses like `Pink Holo Foil(0.842 [1v1:0.84...])`
        m_scored = re.match(r"^([^\(\[]+?)\s*\((.+)\)\s*$", item)
        if m_scored and not is_telemetry_or_diagnostic_token(m_scored.group(1)):
            cand_name = m_scored.group(1).strip()
            inner_det = m_scored.group(2).strip()
            if "[" in inner_det or is_telemetry_or_diagnostic_token(inner_det) or _TELEMETRY_SUBSTRINGS_RE.search(inner_det):
                moved_diagnostics.append(f"{cand_name}[{inner_det}]")
        else:
            cand_name = item.strip()

        if is_telemetry_or_diagnostic_token(cand_name):
            moved_diagnostics.append(item)
            continue

        resolved_sub: Optional[str] = None
        if has_allowlist:
            if cand_name.lower() in allowed_by_lower:
                resolved_sub = allowed_by_lower[cand_name.lower()]
            else:
                ck_c = Core.config.canonical_subset_key(cand_name, set_name)
                resolved_sub = allowed_by_canon.get(ck_c)
            if resolved_sub is None:
                moved_diagnostics.append(item)
                continue
        else:
            resolved_sub = cand_name

        dedup_k = Core.config.canonical_subset_key(resolved_sub, set_name) if set_name else resolved_sub.lower()
        if dedup_k not in seen_clean:
            seen_clean.add(dedup_k)
            clean_subsets.append(resolved_sub)

    return clean_subsets, moved_diagnostics


def format_clean_top3_candidates(
    scored_entries: list[tuple[str, float]],
    valid_subsets: Optional[list[str] | tuple[str, ...] | set[str]] = None,
    set_name: str = "",
    max_items: int = 3,
) -> str:
    """
    Formats top candidate subsets as `Subset(0.892) | Base(0.845)` strictly from valid checklist
    `Subset` names with zero telemetry tokens (`Grp:`, `Rej:`, `BelowConf`, `[FS=...]`) or internal pipes.
    """
    out_parts: list[str] = []
    seen_keys: set[str] = set()
    for raw_sub, raw_sc in scored_entries or []:
        clean_list, _ = sanitize_parallel_candidates([raw_sub], valid_subsets=valid_subsets, set_name=set_name)
        if not clean_list:
            continue
        sub_ok = clean_list[0]
        dk = Core.config.canonical_subset_key(sub_ok, set_name) if set_name else sub_ok.lower()
        if dk in seen_keys:
            continue
        seen_keys.add(dk)
        try:
            sc_f = float(raw_sc)
            if not math.isfinite(sc_f):
                sc_f = 0.0
        except Exception:
            sc_f = 0.0
        sc_clamped = max(0.0, min(1.0, sc_f))
        out_parts.append(f"{sub_ok}({sc_clamped:.3f})")
        if len(out_parts) >= max(1, int(max_items)):
            break
    return " | ".join(out_parts)


def _is_toploader_hint_or_pvc_band(
    rgb: np.ndarray,
    holder_type: str = "auto",
    source_hint: str = "",
) -> tuple[bool, float]:
    """
    Detects whether `rgb` is a `TL_*` toploader scan via explicit holder/filename hint OR
    characteristic blue-tinted rigid PVC plastic (`BGR~(225,195,185)`, OpenCV `H~98..126`)
    in the outer ring or asymmetric open-top pocket margins (both portrait `h > w` and landscape `w > h`).
    Returns `(is_toploader, pvc_blue_fraction)`.
    """
    h_low = str(holder_type or "").strip().lower()
    s_low = str(source_hint or "").strip().lower()
    explicit_tl = (
        h_low in ("toploader", "top_loader", "top-loader", "tl")
        or any(seg.startswith("tl_") or seg.startswith("tl-") for seg in re.split(r"[/\\]+", s_low) if seg)
        or "toploader" in s_low
    )
    explicit_non_tl = h_low in ("raw", "none", "penny_sleeve", "penny-sleeve", "ps", "sleeve")

    h, w = rgb.shape[:2]
    if h < 48 or w < 48:
        return explicit_tl, 0.0

    sm_w, sm_h = (200, 280) if h >= w else (280, 200)
    sm = cv2.resize(rgb, (sm_w, sm_h), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(sm, cv2.COLOR_RGB2HSV).astype(np.float32)

    def _pvc_frac_in_mask(mask: np.ndarray) -> float:
        if not np.any(mask):
            return 0.0
        h_p = hsv[:, :, 0][mask]
        s_p = hsv[:, :, 1][mask]
        v_p = hsv[:, :, 2][mask]
        b_dom = sm[:, :, 2][mask].astype(np.float32) - sm[:, :, 0][mask].astype(np.float32)
        pvc_px = (
            (h_p >= 96.0)
            & (h_p <= 128.0)
            & (s_p >= 12.0)
            & (s_p <= 105.0)
            & (v_p >= 142.0)
            & (b_dom >= 9.0)
        )
        return float(np.mean(pvc_px))

    pvc_mask = np.zeros((sm_h, sm_w), dtype=bool)
    o_y, i_y = max(2, int(round(sm_h * 0.030))), max(4, int(round(sm_h * 0.105)))
    o_x, i_x = max(2, int(round(sm_w * 0.030))), max(4, int(round(sm_w * 0.105)))
    pvc_mask[o_y : sm_h - o_y, o_x : sm_w - o_x] = True
    pvc_mask[i_y : sm_h - i_y, i_x : sm_w - i_x] = False
    pvc_frac = _pvc_frac_in_mask(pvc_mask)

    if explicit_tl:
        return True, pvc_frac
    if explicit_non_tl:
        return False, pvc_frac

    # Also measure per-side bands (handling asymmetric up-to-18% open-top pocket seating in portrait or landscape)
    side_masks = []
    for (y0, y1, x0, x1) in (
        (int(sm_h * 0.025), int(sm_h * 0.155), int(sm_w * 0.15), int(sm_w * 0.85)),  # Top
        (int(sm_h * 0.845), int(sm_h * 0.975), int(sm_w * 0.15), int(sm_w * 0.85)),  # Bottom
        (int(sm_h * 0.15), int(sm_h * 0.85), int(sm_w * 0.025), int(sm_w * 0.155)),  # Left
        (int(sm_h * 0.15), int(sm_h * 0.85), int(sm_w * 0.845), int(sm_w * 0.975)),  # Right
    ):
        m_s = np.zeros((sm_h, sm_w), dtype=bool)
        m_s[max(0, y0) : min(sm_h, y1), max(0, x0) : min(sm_w, x1)] = True
        side_masks.append(_pvc_frac_in_mask(m_s))
    high_pvc_sides = sum(1 for f_s in side_masks if f_s >= 0.42)
    eff_pvc_frac = max(pvc_frac, float(np.mean(sorted(side_masks, reverse=True)[:3])))

    if (pvc_frac >= 0.42 or high_pvc_sides >= 3) and h_low in ("", "auto"):
        gray = cv2.cvtColor(sm, cv2.COLOR_RGB2GRAY).astype(np.float32)
        gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
        gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
        ix0, ix1 = int(round(sm_w * 0.055)), int(round(sm_w * 0.215))
        iy0, iy1 = int(round(sm_h * 0.055)), int(round(sm_h * 0.215))
        edge_peak = max(
            float(np.max(gx[int(sm_h * 0.2) : int(sm_h * 0.8), ix0:ix1])) if ix1 > ix0 else 0.0,
            float(np.max(gy[iy0:iy1, int(sm_w * 0.2) : int(sm_w * 0.8)])) if iy1 > iy0 else 0.0,
        )
        if edge_peak >= 16.0:
            return True, eff_pvc_frac

    return False, eff_pvc_frac


def _is_penny_sleeve_hint_or_halo(
    rgb: np.ndarray,
    holder_type: str = "auto",
    source_hint: str = "",
) -> bool:
    """Detects `PS_*` penny-sleeve scans via explicit holder/filename hint or clear polypropylene sleeve rim."""
    h_low = str(holder_type or "").strip().lower()
    s_low = str(source_hint or "").strip().lower()
    if h_low in ("raw", "none", "toploader", "top_loader", "top-loader", "tl"):
        return False
    if (
        h_low in ("penny_sleeve", "penny-sleeve", "ps", "sleeve")
        or any(seg.startswith("ps_") or seg.startswith("ps-") for seg in re.split(r"[/\\]+", s_low) if seg)
        or "penny_sleeve" in s_low
        or "pennysleeve" in s_low
    ):
        return True
    return False


def _shave_residual_pvc_rim(
    rgb_full: np.ndarray,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    is_landscape: bool,
    min_asp: float,
    max_asp: float,
) -> tuple[int, int, int, int]:
    """
    Guarantees `0%` PVC rim remains inside `(x1, y1, x2, y2)` by checking the outer `0%–6%`
    of each side for cool-blue PVC pixels (`H in 96..128`, `B - R >= 9`, `V >= 138`) followed
    by an inward transition to physical cardstock.
    """
    h, w = rgb_full.shape[:2]
    crop = rgb_full[y1:y2, x1:x2]
    ch, cw = crop.shape[:2]
    if ch < 48 or cw < 48:
        return x1, y1, x2, y2

    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV).astype(np.float32)
    b_dom = crop[:, :, 2].astype(np.float32) - crop[:, :, 0].astype(np.float32)
    pvc_map = (
        (hsv[:, :, 0] >= 96.0)
        & (hsv[:, :, 0] <= 128.0)
        & (hsv[:, :, 1] >= 12.0)
        & (hsv[:, :, 1] <= 105.0)
        & (hsv[:, :, 2] >= 138.0)
        & (b_dom >= 9.0)
    ).astype(np.float32)

    ys0, ys1 = int(ch * 0.22), int(ch * 0.78)
    xs0, xs1 = int(cw * 0.22), int(cw * 0.78)
    max_shave_y = max(3, int(round(ch * 0.085)))
    max_shave_x = max(3, int(round(cw * 0.085)))

    def _find_pvc_exit(prof_1d: np.ndarray, max_k: int) -> int:
        if prof_1d.size < 6 or float(np.mean(prof_1d[: min(3, len(prof_1d))])) < 0.35:
            return 0
        # Only shave if interior past `max_k` is NOT a blue-bordered card itself!
        interior_ref = float(np.mean(prof_1d[min(len(prof_1d) - 1, max_k) : min(len(prof_1d), max_k + 8)]))
        if interior_ref >= 0.45:
            return 0
        for k in range(1, min(max_k, len(prof_1d) - 2) + 1):
            if float(np.mean(prof_1d[k : min(len(prof_1d), k + 3)])) < 0.10:
                return k
        return 0

    dy_top = _find_pvc_exit(pvc_map[:, xs0:xs1].mean(axis=1), max_shave_y)
    dy_bot = _find_pvc_exit(pvc_map[::-1, xs0:xs1].mean(axis=1), max_shave_y)
    dx_left = _find_pvc_exit(pvc_map[ys0:ys1, :].mean(axis=0), max_shave_x)
    dx_right = _find_pvc_exit(pvc_map[ys0:ys1, ::-1].mean(axis=0), max_shave_x)

    nx1 = min(x2 - 32, x1 + dx_left)
    nx2 = max(nx1 + 32, x2 - dx_right)
    ny1 = min(y2 - 32, y1 + dy_top)
    ny2 = max(ny1 + 32, y2 - dy_bot)

    ncw = max(16, nx2 - nx1)
    nch = max(16, ny2 - ny1)
    cur_asp = (ncw / float(nch)) if is_landscape else (nch / float(ncw))
    if not (min_asp <= cur_asp <= max_asp):
        clamped_asp = min(max_asp, max(min_asp, cur_asp))
        if is_landscape:
            # Adjust width or height INWARD (never expanding back into shaved PVC!)
            if cur_asp > max_asp:
                target_cw = int(round(nch * clamped_asp))
                cx = (nx1 + nx2) // 2
                nx1 = max(nx1, cx - target_cw // 2)
                nx2 = min(nx2, nx1 + target_cw)
            else:
                target_ch = int(round(ncw / clamped_asp))
                cy = (ny1 + ny2) // 2
                ny1 = max(ny1, cy - target_ch // 2)
                ny2 = min(ny2, ny1 + target_ch)
        else:
            if cur_asp > max_asp:
                target_ch = int(round(ncw * clamped_asp))
                cy = (ny1 + ny2) // 2
                ny1 = max(ny1, cy - target_ch // 2)
                ny2 = min(ny2, ny1 + target_ch)
            else:
                target_cw = int(round(nch / clamped_asp))
                cx = (nx1 + nx2) // 2
                nx1 = max(nx1, cx - target_cw // 2)
                nx2 = min(nx2, nx1 + target_cw)
    return int(max(0, nx1)), int(max(0, ny1)), int(min(w, nx2)), int(min(h, ny2))


def locate_inner_card_in_toploader(
    img_rgb: Any,
    *,
    holder_type: str = "auto",
    source_hint: str = "",
    target_aspect: float = 1.40,
    aspect_tol: float = 0.045,
) -> dict[str, Any]:
    """
    Universal Aspect-Constrained Inner-Card Locator for BOTH:
      - `TL_*` Toploader scans in **landscape (`w > h`)** AND **portrait (`h > w`)**,
        including asymmetric up-to-`18%`+ open-top toploader pocket depth (`0%` PVC rim), AND
      - `PS_*` Penny Sleeve scans (`2%–9.5%` clear polypropylene sleeve halo).
    Builds the true border sampling mask strictly at `0.8%–3.3%` INSIDE the located physical card edge.
    """
    rgb = _ensure_rgb_uint8(img_rgb)
    h, w = rgb.shape[:2]
    is_tl, pvc_frac = _is_toploader_hint_or_pvc_band(rgb, holder_type=holder_type, source_hint=source_hint)
    is_ps = (not is_tl) and _is_penny_sleeve_hint_or_halo(rgb, holder_type=holder_type, source_hint=source_hint)
    is_landscape = w > h

    if (not is_tl and not is_ps) or h < 48 or w < 48:
        # Already a raw/cropped card: full box is the card, border at 0.8%-3.3% inside
        oy = max(1, int(round(h * 0.008)))
        ox = max(1, int(round(w * 0.008)))
        iy = max(oy + 2, int(round(h * 0.033)))
        ix = max(ox + 2, int(round(w * 0.033)))
        bmask = np.zeros((h, w), dtype=bool)
        bmask[oy : h - oy, ox : w - ox] = True
        bmask[iy : h - iy, ix : w - ix] = False
        asp = float(max(h, w)) / float(max(1, min(h, w)))
        return {
            "is_toploader": False,
            "is_penny_sleeve": False,
            "holder_stripped": False,
            "pvc_blue_fraction": round(pvc_frac, 4),
            "box_px": (0, 0, w, h),
            "insets_frac": (0.0, 0.0, 0.0, 0.0),
            "aspect_ratio": round(asp, 4),
            "inner_crop_rgb": rgb,
            "border_ring_mask": bmask,
        }

    # Work on a deterministic medium-res grid for sub-millisecond edge & PVC/sleeve-exit profiling
    sm_w, sm_h = (336, 240) if is_landscape else (240, 336)
    sm = cv2.resize(rgb, (sm_w, sm_h), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(sm, cv2.COLOR_RGB2GRAY).astype(np.float32)
    hsv = cv2.cvtColor(sm, cv2.COLOR_RGB2HSV).astype(np.float32)
    lab = cv2.cvtColor(sm, cv2.COLOR_RGB2LAB).astype(np.float32)

    b_minus_r = sm[:, :, 2].astype(np.float32) - sm[:, :, 0].astype(np.float32)
    pvc_likeness = (
        ((hsv[:, :, 0] >= 96.0) & (hsv[:, :, 0] <= 128.0)).astype(np.float32)
        * np.clip((b_minus_r - 5.0) / 26.0, 0.0, 1.0)
        * np.clip((hsv[:, :, 2] - 132.0) / 80.0, 0.0, 1.0)
    )

    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    lab_gx = np.linalg.norm(lab[:, 1:, :] - lab[:, :-1, :], axis=2)
    lab_gy = np.linalg.norm(lab[1:, :, :] - lab[:-1, :, :], axis=2)

    y_span0, y_span1 = int(sm_h * 0.20), int(sm_h * 0.80)
    x_span0, x_span1 = int(sm_w * 0.20), int(sm_w * 0.80)

    def _score_edge_candidates(
        axis_len: int,
        grad_prof: np.ndarray,
        lab_step_prof: np.ndarray,
        pvc_prof: np.ndarray,
        min_frac: float,
        max_frac: float,
        prior_center: float,
        prior_sigma: float,
    ) -> list[tuple[int, float]]:
        k_min = max(1, int(round(axis_len * min_frac)))
        k_max = min(int(axis_len * 0.36), max(k_min + 2, int(round(axis_len * max_frac))))
        cands: list[tuple[int, float]] = []
        for k in range(k_min, k_max + 1):
            frac = k / float(axis_len)
            out_pvc = float(np.mean(pvc_prof[max(0, k - 6) : k])) if k > 0 else 0.0
            in_pvc = float(np.mean(pvc_prof[k : min(axis_len, k + 6)]))
            pvc_drop = max(0.0, out_pvc - in_pvc)
            g_s = min(80.0, float(grad_prof[min(len(grad_prof) - 1, k)]))
            l_s = min(45.0, float(lab_step_prof[min(len(lab_step_prof) - 1, max(0, k - 1))]))
            prior_pen = ((frac - prior_center) / max(0.015, prior_sigma)) ** 2
            if is_tl:
                pvc_inside_pen = 32.0 * in_pvc if frac < 0.125 else 14.0 * in_pvc
                sc = g_s * 0.45 + l_s * 1.10 + pvc_drop * 72.0 - prior_pen * 3.8 - pvc_inside_pen
            else:
                # Penny sleeve: look for sharp outer sleeve-to-cardstock gradient + LAB step
                sc = g_s * 0.65 + l_s * 1.25 - prior_pen * 4.5
            cands.append((k, sc))
        cands.sort(key=lambda kv: kv[1], reverse=True)
        return cands[:8]

    if is_tl:
        # Open-top pocket sits along the long axis (Top/Bottom in portrait, Left/Right in landscape)
        # and can reach 18%-22% inset while the seated opposite edge can be 4.5%-15%!
        if is_landscape:
            lr_min, lr_max, lr_center, lr_sigma = 0.045, 0.225, 0.130, 0.055
            tb_min, tb_max, tb_center, tb_sigma = 0.045, 0.185, 0.125, 0.040
        else:
            lr_min, lr_max, lr_center, lr_sigma = 0.045, 0.185, 0.125, 0.040
            tb_min, tb_max, tb_center, tb_sigma = 0.045, 0.225, 0.130, 0.055
    else:
        # Penny sleeve (`PS_*`): 0.8%-9.5% clear polypropylene rim
        lr_min, lr_max, lr_center, lr_sigma = 0.008, 0.100, 0.040, 0.032
        tb_min, tb_max, tb_center, tb_sigma = 0.008, 0.100, 0.040, 0.032

    left_cands = _score_edge_candidates(
        sm_w,
        gx[y_span0:y_span1, :].mean(axis=0),
        lab_gx[y_span0:y_span1, :].mean(axis=0),
        pvc_likeness[y_span0:y_span1, :].mean(axis=0),
        lr_min,
        lr_max,
        lr_center,
        lr_sigma,
    )
    right_cands = _score_edge_candidates(
        sm_w,
        gx[y_span0:y_span1, ::-1].mean(axis=0),
        lab_gx[y_span0:y_span1, ::-1].mean(axis=0),
        pvc_likeness[y_span0:y_span1, ::-1].mean(axis=0),
        lr_min,
        lr_max,
        lr_center,
        lr_sigma,
    )
    top_cands = _score_edge_candidates(
        sm_h,
        gy[:, x_span0:x_span1].mean(axis=1),
        lab_gy[:, x_span0:x_span1].mean(axis=1),
        pvc_likeness[:, x_span0:x_span1].mean(axis=1),
        tb_min,
        tb_max,
        tb_center,
        tb_sigma,
    )
    bot_cands = _score_edge_candidates(
        sm_h,
        gy[::-1, x_span0:x_span1].mean(axis=1),
        lab_gy[::-1, x_span0:x_span1].mean(axis=1),
        pvc_likeness[::-1, x_span0:x_span1].mean(axis=1),
        tb_min,
        tb_max,
        tb_center,
        tb_sigma,
    )

    min_asp = float(target_aspect - aspect_tol)
    max_asp = float(target_aspect + aspect_tol)
    best_quad: Optional[tuple[int, int, int, int]] = None
    best_total_sc = -1e9

    for lk, l_sc in left_cands:
        for rk, r_sc in right_cands:
            cw_px = (sm_w - rk - lk) * (w / float(sm_w))
            if cw_px <= w * 0.50:
                continue
            for tk, t_sc in top_cands:
                for bk, b_sc in bot_cands:
                    ch_px = (sm_h - bk - tk) * (h / float(sm_h))
                    if ch_px <= h * 0.50:
                        continue
                    asp_cand = (cw_px / ch_px) if is_landscape else (ch_px / cw_px)
                    if min_asp <= asp_cand <= max_asp:
                        asp_bonus = -abs(asp_cand - target_aspect) * 32.0
                        tot = l_sc + r_sc + t_sc + b_sc + asp_bonus
                        if tot > best_total_sc:
                            best_total_sc = tot
                            best_quad = (lk, tk, sm_w - rk, sm_h - bk)

    if best_quad is not None:
        x1 = int(round(best_quad[0] * (w / float(sm_w))))
        y1 = int(round(best_quad[1] * (h / float(sm_h))))
        x2 = int(round(best_quad[2] * (w / float(sm_w))))
        y2 = int(round(best_quad[3] * (h / float(sm_h))))
    else:
        nom_in = 0.130 if is_tl else 0.038
        cw_nom = w * (1.0 - 2.0 * nom_in)
        if is_landscape:
            ch_nom = cw_nom / target_aspect
            if ch_nom > h * (1.0 - 2.0 * (nom_in * 0.88)):
                ch_nom = h * (1.0 - 2.0 * nom_in)
                cw_nom = ch_nom * target_aspect
        else:
            ch_nom = cw_nom * target_aspect
            if ch_nom > h * (1.0 - 2.0 * (nom_in * 0.88)):
                ch_nom = h * (1.0 - 2.0 * nom_in)
                cw_nom = ch_nom / target_aspect
        x1 = max(0, int(round((w - cw_nom) * 0.5)))
        x2 = min(w, int(round(x1 + cw_nom)))
        y1 = max(0, int(round((h - ch_nom) * 0.5)))
        y2 = min(h, int(round(y1 + ch_nom)))

    # Enforce exact [target_aspect - aspect_tol, target_aspect + aspect_tol] after integer rounding
    cw_f = max(16, x2 - x1)
    ch_f = max(16, y2 - y1)
    cur_asp = (cw_f / float(ch_f)) if is_landscape else (ch_f / float(cw_f))
    if not (min_asp <= cur_asp <= max_asp):
        clamped_asp = min(max_asp, max(min_asp, cur_asp))
        if is_landscape:
            target_ch = int(round(cw_f / clamped_asp))
            cy = (y1 + y2) // 2
            y1 = max(0, cy - target_ch // 2)
            y2 = min(h, y1 + target_ch)
        else:
            target_cw = int(round(ch_f / clamped_asp))
            cx = (x1 + x2) // 2
            x1 = max(0, cx - target_cw // 2)
            x2 = min(w, x1 + target_cw)

    # Shave any residual PVC strip so `0%` PVC rim survives into inner_crop_rgb
    if is_tl:
        x1, y1, x2, y2 = _shave_residual_pvc_rim(
            rgb,
            x1,
            y1,
            x2,
            y2,
            is_landscape=is_landscape,
            min_asp=min_asp,
            max_asp=max_asp,
        )

    inner_crop = np.ascontiguousarray(rgb[y1:y2, x1:x2])
    ih, iw = inner_crop.shape[:2]

    # Sample borders strictly at 0.8%–3.3% INSIDE the located physical card edge
    oy = max(1, int(round(ih * 0.008)))
    ox = max(1, int(round(iw * 0.008)))
    iy = max(oy + 2, int(round(ih * 0.033)))
    ix = max(ox + 2, int(round(iw * 0.033)))
    bmask = np.zeros((ih, iw), dtype=bool)
    bmask[oy : ih - oy, ox : iw - ox] = True
    bmask[iy : ih - iy, ix : iw - ix] = False

    final_asp = (iw / float(max(1, ih))) if is_landscape else (ih / float(max(1, iw)))
    insets = (
        round(x1 / float(max(1, w)), 4),
        round(y1 / float(max(1, h)), 4),
        round((w - x2) / float(max(1, w)), 4),
        round((h - y2) / float(max(1, h)), 4),
    )
    return {
        "is_toploader": bool(is_tl),
        "is_penny_sleeve": bool(is_ps),
        "holder_stripped": bool(is_tl or is_ps),
        "pvc_blue_fraction": round(pvc_frac, 4),
        "box_px": (int(x1), int(y1), int(x2), int(y2)),
        "insets_frac": insets,
        "aspect_ratio": round(final_asp, 4),
        "inner_crop_rgb": inner_crop,
        "border_ring_mask": bmask,
    }


def _count_border_glyph_transitions(gray_2d: np.ndarray, oy: int, iy: int, ox: int, ix: int) -> float:
    """Measures local high-contrast glyph stroke transition density along the 4 outer border strips."""
    sh, sw = gray_2d.shape[:2]
    mx0, mx1 = int(sw * 0.14), int(sw * 0.86)
    my0, my1 = int(sh * 0.14), int(sh * 0.86)
    strips = [
        gray_2d[oy:iy, mx0:mx1],                        # Top horizontal
        gray_2d[sh - iy : sh - oy, mx0:mx1],            # Bottom horizontal
        gray_2d[my0:my1, ox:ix].T,                      # Left vertical -> horizontal
        gray_2d[my0:my1, sw - ix : sw - ox].T,          # Right vertical -> horizontal
    ]
    trans_counts: list[float] = []
    for st in strips:
        if st.size < 16:
            continue
        p05 = float(np.percentile(st, 5))
        p95 = float(np.percentile(st, 95))
        if (p95 - p05) < 35.0:
            trans_counts.append(0.0)
            continue
        mid = 0.5 * (p05 + p95)
        b_mask = st >= mid
        transitions = int(np.sum(b_mask[:, 1:] != b_mask[:, :-1]))
        trans_counts.append(float(transitions) / float(max(1, st.shape[0])))
    return float(np.mean(trans_counts)) if trans_counts else 0.0


def _sample_card_inner_border_stats_08_33(card_rgb: np.ndarray) -> dict[str, float]:
    """Samples HSV, CIELAB, Laplacian texture & printed-text stroke statistics strictly at `0.8%–3.3%` inside `card_rgb`."""
    h, w = card_rgb.shape[:2]
    target_wh = (336, 240) if w > h else (240, 336)
    sm = cv2.resize(card_rgb, target_wh, interpolation=cv2.INTER_AREA)
    sh, sw = sm.shape[:2]

    oy = max(2, int(round(sh * 0.008)))
    ox = max(2, int(round(sw * 0.008)))
    iy = max(oy + 3, int(round(sh * 0.033)))
    ix = max(ox + 3, int(round(sw * 0.033)))

    ring_mask = np.zeros((sh, sw), dtype=bool)
    ring_mask[oy : sh - oy, ox : sw - ox] = True
    ring_mask[iy : sh - iy, ix : sw - ix] = False

    lab = cv2.cvtColor(sm, cv2.COLOR_RGB2LAB).astype(np.float32)
    hsv = cv2.cvtColor(sm, cv2.COLOR_RGB2HSV).astype(np.float32)
    gray = cv2.cvtColor(sm, cv2.COLOR_RGB2GRAY).astype(np.float32)
    lap_abs = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))

    a_v = lab[:, :, 1][ring_mask] - 128.0
    b_v = lab[:, :, 2][ring_mask] - 128.0
    l_v = lab[:, :, 0][ring_mask]
    v_v = hsv[:, :, 2][ring_mask]
    s_v = hsv[:, :, 1][ring_mask]
    lap_v = lap_abs[ring_mask]
    chroma = np.sqrt(a_v * a_v + b_v * b_v)
    stroke_trans = _count_border_glyph_transitions(gray, oy, max(iy, int(round(sh * 0.042))), ox, max(ix, int(round(sw * 0.042))))

    return {
        "med_chroma": float(np.median(chroma)),
        "p85_chroma": float(np.percentile(chroma, 85)),
        "v_std": float(np.std(v_v)),
        "med_v": float(np.median(v_v)),
        "med_l": float(np.median(l_v)),
        "med_s": float(np.median(s_v)),
        "laplacian": float(np.mean(lap_v)),
        "stroke_transitions": float(stroke_trans),
    }


def _detect_localized_stamp_auto_relic_jump(scan_card_rgb: np.ndarray, base_card_rgb: np.ndarray) -> tuple[bool, float, str]:
    """
    Checks an aligned `8x6` interior patch grid (`8%..92%` of card) for a localized foil stamp
    (`1st Edition`, `35th Anniversary`, `All-Star`), blue/black ink autograph signature strokes,
    or relic swatch cutout jump relative to `[Base]` `_F`.
    """
    is_land = base_card_rgb.shape[1] > base_card_rgb.shape[0]
    wh = (280, 200) if is_land else (200, 280)
    s_rs = cv2.resize(scan_card_rgb, wh, interpolation=cv2.INTER_AREA)
    b_rs = cv2.resize(base_card_rgb, wh, interpolation=cv2.INTER_AREA)

    hh, ww = s_rs.shape[:2]
    y0, y1 = int(round(hh * 0.08)), int(round(hh * 0.92))
    x0, x1 = int(round(ww * 0.08)), int(round(ww * 0.92))

    s_in = cv2.GaussianBlur(s_rs[y0:y1, x0:x1], (5, 5), 1.0)
    b_in = cv2.GaussianBlur(b_rs[y0:y1, x0:x1], (5, 5), 1.0)
    s_lab = cv2.cvtColor(s_in, cv2.COLOR_RGB2LAB).astype(np.float32)
    b_lab = cv2.cvtColor(b_in, cv2.COLOR_RGB2LAB).astype(np.float32)

    ih, iw = s_lab.shape[:2]
    rows, cols = (6, 8) if is_land else (8, 6)
    patch_des: list[float] = []
    patch_chromas: list[float] = []
    for r in range(rows):
        py0, py1 = (r * ih) // rows, ((r + 1) * ih) // rows
        for c in range(cols):
            px0, px1 = (c * iw) // cols, ((c + 1) * iw) // cols
            s_mean = s_lab[py0:py1, px0:px1].mean(axis=(0, 1))
            b_mean = b_lab[py0:py1, px0:px1].mean(axis=(0, 1))
            de = float(np.linalg.norm(s_mean - b_mean))
            s_chr = float(math.hypot(float(s_mean[1]) - 128.0, float(s_mean[2]) - 128.0))
            b_chr = float(math.hypot(float(b_mean[1]) - 128.0, float(b_mean[2]) - 128.0))
            patch_des.append(de)
            patch_chromas.append(abs(s_chr - b_chr))

    arr_de = np.asarray(patch_des, dtype=np.float32)
    arr_dc = np.asarray(patch_chromas, dtype=np.float32)
    med_de = float(np.median(arr_de))
    max_de = float(np.max(arr_de))
    max_dc = float(np.max(arr_dc))
    jump_over_med = max_de - med_de
    jumped_count = int(np.sum(arr_de >= med_de + 22.0))

    # Localized jump: 1-8 patches jump sharply (>= +24 LAB delta over global median, or >= +20 chroma jump)
    # while most of the card matches Base (`med_de < 28`), indicating a localized stamp/auto/relic window!
    if med_de < 32.0 and 1 <= jumped_count <= 10 and (jump_over_med >= 24.0 or (jump_over_med >= 18.0 and max_dc >= 18.0)):
        return True, round(jump_over_med, 2), f"LocalizedPatchJump(dE={jump_over_med:.1f},n={jumped_count})"
    return False, round(jump_over_med, 2), ""


def evaluate_base_delta_gate(
    scan_rgb: Any,
    base_ref_rgb: Any,
    *,
    holder_type: str = "auto",
    source_hint: str = "",
    stamped_serial: Optional[str] = None,
    has_back_auto_or_relic_ocr: bool = False,
) -> dict[str, Any]:
    """
    Base-Delta Hard-Lock Gate against the upright Set Library `[Base]` `_F` reference:
      1. Isolates the inner `3.5"x2.5"` physical card on `TL_*` toploader scans (`~11.5%–14.5%`
         inset, aspect `1.40 ± 0.04`), stripping the `5.0%–11.8%` blue PVC plastic band.
      2. Aligns exposure/white-balance on the `22%–78%` central artwork interior against `[Base]` `_F`
         and samples borders strictly at `0.8%–3.3%` INSIDE the card edge.
      3. When `delta_med_chroma < 9`, `delta_p85_chroma < 13.5`, `delta_v_std < 15`, no localized
         stamp/auto/relic patch jump exists, and no serial number is stamped, hard-locks `[Base]`.
    """
    if scan_rgb is None or base_ref_rgb is None:
        return {"lock_base": False, "reason": "missing_reference"}

    s_rgb = _ensure_rgb_uint8(scan_rgb)
    b_rgb = _ensure_rgb_uint8(base_ref_rgb)
    if s_rgb.size == 0 or b_rgb.size == 0:
        return {"lock_base": False, "reason": "empty_image"}

    tl_info = locate_inner_card_in_toploader(s_rgb, holder_type=holder_type, source_hint=source_hint)
    s_card = tl_info["inner_crop_rgb"]
    h_hint_low = str(holder_type or "auto").strip().lower()
    already_card_aspect = 1.34 <= float(tl_info["aspect_ratio"]) <= 1.46
    if (
        not (tl_info.get("holder_stripped") or tl_info.get("is_toploader"))
        and h_hint_low not in ("raw", "none")
        and not (h_hint_low in ("", "auto") and already_card_aspect)
    ):
        try:
            from Core.neural_vision import strip_holder_glare_to_inner_card

            s_card, _ = strip_holder_glare_to_inner_card(s_card, holder_hint=holder_type)
        except Exception:
            pass

    b_tl = locate_inner_card_in_toploader(b_rgb, holder_type="raw")
    b_card = b_tl["inner_crop_rgb"]

    # Match portrait vs landscape if needed
    s_land = s_card.shape[1] > s_card.shape[0]
    b_land = b_card.shape[1] > b_card.shape[0]
    if s_land != b_land:
        b_rot_cw = cv2.rotate(b_card, cv2.ROTATE_90_CLOCKWISE)
        b_rot_ccw = cv2.rotate(b_card, cv2.ROTATE_90_COUNTERCLOCKWISE)
        # Pick whichever 90 deg rotation matches interior luminance better
        g_s = cv2.resize(cv2.cvtColor(s_card, cv2.COLOR_RGB2GRAY), (48, 48)).astype(np.float32)
        g_1 = cv2.resize(cv2.cvtColor(b_rot_cw, cv2.COLOR_RGB2GRAY), (48, 48)).astype(np.float32)
        g_2 = cv2.resize(cv2.cvtColor(b_rot_ccw, cv2.COLOR_RGB2GRAY), (48, 48)).astype(np.float32)
        b_card = b_rot_cw if float(np.mean(np.abs(g_s - g_1))) <= float(np.mean(np.abs(g_s - g_2))) else b_rot_ccw

    # Interior-anchored (22%-78%) CIELAB white-balance calibration so scanner cast doesn't inflate chroma
    s_cal = s_card
    try:
        from Core.color_calibration import calibrate_scan_to_reference

        s_cal = calibrate_scan_to_reference(s_card, b_card, interior_margin=0.22)
    except Exception:
        s_cal = s_card

    st_scan = _sample_card_inner_border_stats_08_33(s_cal)
    st_scan_raw = _sample_card_inner_border_stats_08_33(s_card)
    st_base = _sample_card_inner_border_stats_08_33(b_card)

    # Preserve true border luminance contrast (`|ΔMedV|`) when interior luminance is already matched
    sh_c, sw_c = s_card.shape[:2]
    bh_c, bw_c = b_card.shape[:2]
    s_int_v = float(np.median(cv2.cvtColor(s_card[int(sh_c * 0.22) : int(sh_c * 0.78), int(sw_c * 0.22) : int(sw_c * 0.78)], cv2.COLOR_RGB2HSV)[:, :, 2]))
    b_int_v = float(np.median(cv2.cvtColor(b_card[int(bh_c * 0.22) : int(bh_c * 0.78), int(bw_c * 0.22) : int(bw_c * 0.78)], cv2.COLOR_RGB2HSV)[:, :, 2]))

    delta_med_chroma = abs(st_scan["med_chroma"] - st_base["med_chroma"])
    delta_p85_chroma = abs(st_scan["p85_chroma"] - st_base["p85_chroma"])
    delta_v_std = abs(st_scan["v_std"] - st_base["v_std"])
    delta_med_v_cal = abs(st_scan["med_v"] - st_base["med_v"])
    delta_med_v_raw = abs(st_scan_raw["med_v"] - st_base["med_v"])
    delta_med_v = max(delta_med_v_cal, delta_med_v_raw) if abs(s_int_v - b_int_v) < 16.0 else delta_med_v_cal
    delta_laplacian = abs(st_scan["laplacian"] - st_base["laplacian"])
    delta_strokes = st_scan["stroke_transitions"] - st_base["stroke_transitions"]

    printed_border_text = bool(st_scan["stroke_transitions"] >= 4.0 and delta_strokes >= 3.0)
    has_patch_jump, patch_jump_de, patch_jump_note = _detect_localized_stamp_auto_relic_jump(s_cal, b_card)
    asg_foil_crest = bool(has_patch_jump)
    sn_clean = Core.config.format_print_run(stamped_serial or "")

    # Stage 2 Hard-Elimination triggers against `[Base]` / Base-Insert reference:
    # ΔMedChroma >= 13.5, |ΔMedV| >= 30, ΔP85_Chroma >= 16, ΔLaplacian >= 10, printed_border_text, or ASG foil crest!
    elim_reasons: list[str] = []
    if delta_med_chroma >= 13.5:
        elim_reasons.append(f"dMedChroma({delta_med_chroma:.1f}>=13.5)")
    if delta_med_v >= 30.0:
        elim_reasons.append(f"dMedV({delta_med_v:.1f}>=30)")
    if delta_p85_chroma >= 16.0:
        elim_reasons.append(f"dP85Chroma({delta_p85_chroma:.1f}>=16)")
    if delta_laplacian >= 10.0:
        elim_reasons.append(f"dLaplacian({delta_laplacian:.1f}>=10)")
    if printed_border_text:
        elim_reasons.append(f"printed_border_text(strokes={st_scan['stroke_transitions']:.1f})")
    if asg_foil_crest:
        elim_reasons.append(f"asg_foil_crest({patch_jump_note})")
    if sn_clean:
        elim_reasons.append(f"serial_stamped(#/{sn_clean})")

    eliminate_base = len(elim_reasons) > 0

    lock_base = bool(
        not eliminate_base
        and delta_med_chroma < 9.0
        and delta_p85_chroma < 13.5
        and delta_v_std < 15.0
        and delta_med_v < 30.0
        and delta_laplacian < 8.5
        and not has_patch_jump
        and not sn_clean
        and not has_back_auto_or_relic_ocr
    )

    reason = (
        f"BaseDeltaLock(dMedC={delta_med_chroma:.2f},dP85C={delta_p85_chroma:.2f},dVstd={delta_v_std:.2f})"
        if lock_base
        else (
            f"Stage2EliminateBase({','.join(elim_reasons)})"
            if eliminate_base
            else (
                ("BackAutoRelicOCR" if has_back_auto_or_relic_ocr else "")
                or f"BorderDeltaExceedsBase(dMedC={delta_med_chroma:.2f},dP85C={delta_p85_chroma:.2f},dVstd={delta_v_std:.2f},dMedV={delta_med_v:.1f},dLap={delta_laplacian:.1f})"
            )
        )
    )

    return {
        "lock_base": lock_base,
        "eliminate_base": eliminate_base,
        "eliminate_reasons": elim_reasons,
        "is_toploader": bool(tl_info["is_toploader"]),
        "is_penny_sleeve": bool(tl_info.get("is_penny_sleeve", False)),
        "holder_stripped": bool(tl_info.get("holder_stripped", tl_info["is_toploader"])),
        "inner_box_px": tl_info["box_px"],
        "inner_aspect_ratio": tl_info["aspect_ratio"],
        "insets_frac": tl_info["insets_frac"],
        "delta_med_chroma": round(delta_med_chroma, 3),
        "delta_p85_chroma": round(delta_p85_chroma, 3),
        "delta_v_std": round(delta_v_std, 3),
        "delta_med_v": round(delta_med_v, 3),
        "delta_laplacian": round(delta_laplacian, 3),
        "printed_border_text": printed_border_text,
        "asg_foil_crest": asg_foil_crest,
        "has_localized_patch_jump": bool(has_patch_jump),
        "patch_jump_de": patch_jump_de,
        "stamped_serial": sn_clean,
        "inner_crop_rgb": s_card,
        "reason": reason,
    }


# ==============================================================================
# STAGE 1: HARD ELIGIBILITY VETOES (SERIAL, AUTO/RELIC, CMP, BACK REFRACTOR, TRUE PHOTO)
# ==============================================================================
_KNOWN_SERIAL_ONLY_SUBSET_RE = re.compile(
    r"(?:"
    r"\b(?:first|1st)\s+card\b"
    r"|\b75\s+years\s+of\s+topps\b"
    r"|\bcanvas\b"
    r"|\bsuper\s*fractors?\b"
    r"|\bprinting\s+plates?\b"
    r"|\b(?:cyan|magenta|yellow|black)\s+plate\b"
    r"|\bindependence\s+day\b"
    r"|\bmemorial\s+day\b"
    r"|\bvintage\s+stock\b"
    r"|\bclear\b(?!\s+cut)"
    r"|\bwood\b"
    r")",
    re.IGNORECASE,
)

_AUTO_OR_RELIC_SUBSET_VETO_RE = re.compile(
    r"\b(?:"
    r"autographs?|autos?|certified\s+auto|signatures?|signed|on[\s\-]*card\s+auto"
    r"|relics?|memorabilia|jerseys?|patch(?:es)?|swatche?s?|materials?|threads"
    r"|game[\s\-]*used|player[\s\-]*worn|event[\s\-]*worn|manufactured\s+relic|medallions?"
    r")\b",
    re.IGNORECASE,
)

_AUTH_OCR_KEYWORDS_RE = re.compile(
    r"(?:"
    r"CERTIFIED\s*AUTOGRAPH"
    r"|\bWITNESSED\b"
    r"|\bCONGRATULATIONS\b"
    r"|GAME[\s\-]*USED"
    r"|\bMEMORABILIA\b"
    r"|PLAYER[\s\-]*WORN"
    r"|EVENT[\s\-]*WORN"
    r"|\bRELIC\b"
    r")",
    re.IGNORECASE,
)

_AUTH_OCR_NORM_TOKENS: tuple[str, ...] = (
    "CERTIFIEDAUTOGRAPH",
    "WITNESSED",
    "CONGRATULATIONS",
    "GAMEUSED",
    "MEMORABILIA",
    "PLAYERWORN",
    "EVENTWORN",
    "RELIC",
)

_BACK_REFRACTOR_RE = re.compile(r"\bREFRACTORS?\b", re.IGNORECASE)
_BACK_PRISM_RE = re.compile(r"\bPRISM\b", re.IGNORECASE)
_CHROME_BRAND_HINT_RE = re.compile(r"\b(?:chrome|finest|sterling|bowman\s+best)\b", re.IGNORECASE)
_TRUE_PHOTO_SUBSET_RE = re.compile(r"\btrue\s*photo(?:\s+variations?)?\b", re.IGNORECASE)
_INLINE_PRINT_RUN_RE = re.compile(r"#?\s*/\s*(\d{1,4})\b")


def _lookup_candidate_print_run(
    set_name: str,
    subset_name: str,
    card_number: str,
    print_run_map: Optional[Mapping[Any, Any]],
) -> str:
    pr_map = print_run_map or {}
    raw_cn = str(card_number or "").strip().lstrip("#")
    n_cn = Core.config.norm(raw_cn)
    for k in (
        (set_name, subset_name, n_cn),
        (set_name, subset_name, raw_cn),
        (Core.config.canonical_set_key(set_name), Core.config.canonical_subset_key(subset_name, set_name), n_cn),
        subset_name,
    ):
        val = pr_map.get(k)
        if val:
            pr_s = Core.config.format_print_run(val)
            if pr_s:
                return pr_s
    m_in = _INLINE_PRINT_RUN_RE.search(str(subset_name or ""))
    if m_in:
        return Core.config.format_print_run(m_in.group(1))
    return ""


def _has_authenticity_ocr_text(front_ocr_text: Any, back_ocr_text: Any) -> bool:
    parts: list[str] = []
    for src in (front_ocr_text, back_ocr_text):
        if isinstance(src, (list, tuple, set)):
            parts.extend(str(x) for x in src if x)
        elif src:
            parts.append(str(src))
    joined = "\n".join(parts)
    if not joined.strip():
        return False
    if _AUTH_OCR_KEYWORDS_RE.search(joined):
        return True
    n_blob = Core.config.norm(joined)
    return any(tok in n_blob for tok in _AUTH_OCR_NORM_TOKENS)


def detect_back_refractor_or_prism(
    back_ocr_text: Any = "",
    inner_back_rgb: Optional[np.ndarray] = None,
    *,
    ocr_fn: Optional[Callable[[Any], list[str]]] = None,
) -> dict[str, bool]:
    """
    Scans Back OCR (including a `2x` upscaled crop around the card-number/header zone on `inner_back_rgb`
    when `ocr_fn` is available) for `\\bREFRACTORS?\\b` and `\\bPRISM\\b`.
    """
    text_str = (
        "\n".join(str(x) for x in back_ocr_text if x)
        if isinstance(back_ocr_text, (list, tuple, set))
        else str(back_ocr_text or "")
    )
    has_ref = bool(_BACK_REFRACTOR_RE.search(text_str))
    has_prism = bool(_BACK_PRISM_RE.search(text_str))

    if not (has_ref and has_prism) and inner_back_rgb is not None and inner_back_rgb.size > 0:
        if ocr_fn is None:
            try:
                from Core.vision_grader import _run_rapidocr_lines as _vg_ocr_lines

                ocr_fn = _vg_ocr_lines
            except Exception:
                ocr_fn = None
        if callable(ocr_fn):
            bh, bw = inner_back_rgb.shape[:2]
            if bh >= 32 and bw >= 32:
                hdr_zone = inner_back_rgb[0 : max(16, int(bh * 0.30)), 0:bw]
                up_hdr = cv2.resize(
                    hdr_zone,
                    (max(64, hdr_zone.shape[1] * 2), max(32, hdr_zone.shape[0] * 2)),
                    interpolation=cv2.INTER_CUBIC,
                )
                extra_lines = list(ocr_fn(up_hdr) or [])
                if not extra_lines:
                    extra_lines = list(ocr_fn(255 - up_hdr) or [])
                extra_txt = "\n".join(str(x) for x in extra_lines if x)
                if _BACK_REFRACTOR_RE.search(extra_txt):
                    has_ref = True
                if _BACK_PRISM_RE.search(extra_txt):
                    has_prism = True

    return {
        "has_refractor": has_ref,
        "has_prism": has_prism,
        "has_any": bool(has_ref or has_prism),
    }


def apply_stage1_parallel_eligibility_vetoes(
    candidate_subsets: Sequence[str],
    *,
    set_name: str = "",
    card_number: str = "",
    stamped_serial: Optional[str] = None,
    print_run_map: Optional[Mapping[Any, Any]] = None,
    front_ocr_text: Any = "",
    back_ocr_text: Any = "",
    scan_cmp: str = "",
    subset_cmp_map: Optional[Mapping[str, Any]] = None,
    catalog_reader: Any = None,
    disk_back_paths: Optional[Mapping[str, Any]] = None,
    inner_front_rgb: Optional[np.ndarray] = None,
    inner_back_rgb: Optional[np.ndarray] = None,
    card_attributes: str = "",
    ocr_fn: Optional[Callable[[Any], list[str]]] = None,
    base_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    3-Stage Parallel Funnel — Stage 1 Hard Eligibility Vetoes (Front + Back First):
      1. Serial Stamp Veto (`/N` strict Print_Run filter; no `/N` -> veto `Print_Run != ""` + known serial-only subsets)
      2. Front + Back Auto / Relic / Memorabilia Veto (unless authenticity OCR keywords exist)
      3. Subset-Level CMP Code Verification & Veto (`CODE#CMP(\\d{5,6})` vs `catalog_mmap` / `cmp_code_index` / TCDB `_B`)
      4. Back `"REFRACTOR"` / `"PRISM"` Detector (hard-vetoes non-refractor `[Base]` on Chrome/Finest cards)
      5. `True Photo` Borderless Gate (hard-vetoes `True Photo` whenever tight-cropped inner card has a uniform outer border)
    """
    from Core.catalog_mmap import evaluate_cmp_subset_vetoes, extract_cmp_code_5_to_9, extract_cmp_from_back_image_2p5x
    from Core.prototype_composites import has_uniform_outer_border_frame

    orig_cands = list(dict.fromkeys(str(s).strip() for s in (candidate_subsets or []) if str(s).strip()))
    if not orig_cands:
        return {
            "eligible_subsets": [],
            "vetoed": {},
            "detected_serial": "",
            "has_auth_ocr": False,
            "has_back_refractor": False,
            "has_back_prism": False,
            "has_uniform_border": False,
            "scan_cmp": "",
        }

    vetoed: dict[str, str] = {}
    det_sn = Core.config.format_print_run(stamped_serial or "")
    has_auth_ocr = _has_authenticity_ocr_text(front_ocr_text, back_ocr_text)

    # 1. Serial Stamp Veto
    if det_sn:
        pr_matches: list[str] = []
        for sub_c in orig_cands:
            c_pr = _lookup_candidate_print_run(set_name, sub_c, card_number, print_run_map)
            if c_pr == det_sn:
                pr_matches.append(sub_c)
        if pr_matches:
            for sub_c in orig_cands:
                if sub_c not in pr_matches:
                    c_pr = _lookup_candidate_print_run(set_name, sub_c, card_number, print_run_map)
                    vetoed[sub_c] = f"serial_mismatch(read=/{det_sn},cand={c_pr or 'unnumbered'})"
        else:
            # Fallback to canonical year-gold / print-run name hints while still vetoing Base & conflicting Print_Runs
            for sub_c in orig_cands:
                sk_sub = Core.config.canonical_subset_key(sub_c, set_name)
                c_pr = _lookup_candidate_print_run(set_name, sub_c, card_number, print_run_map)
                if sk_sub == "BASE":
                    vetoed[sub_c] = f"serial_vetoes_base(read=/{det_sn})"
                elif c_pr and c_pr != det_sn:
                    vetoed[sub_c] = f"serial_mismatch(read=/{det_sn},cand=/{c_pr})"
    else:
        for sub_c in orig_cands:
            sk_sub = Core.config.canonical_subset_key(sub_c, set_name)
            if sk_sub == "BASE":
                continue
            c_pr = _lookup_candidate_print_run(set_name, sub_c, card_number, print_run_map)
            if c_pr:
                vetoed[sub_c] = f"unnumbered_scan_vetoes_print_run(/{c_pr})"
            elif _KNOWN_SERIAL_ONLY_SUBSET_RE.search(sub_c):
                vetoed[sub_c] = "unnumbered_scan_vetoes_serial_only_subset"

    # 2. Front + Back Auto / Relic / Memorabilia Veto
    if not has_auth_ocr:
        for sub_c in orig_cands:
            if sub_c in vetoed or Core.config.canonical_subset_key(sub_c, set_name) == "BASE":
                continue
            if _AUTO_OR_RELIC_SUBSET_VETO_RE.search(sub_c):
                vetoed[sub_c] = "missing_auto_relic_authenticity_ocr"

    # 3. Subset-Level CMP Code Verification & Veto
    eff_cmp = extract_cmp_code_5_to_9(scan_cmp) or extract_cmp_code_5_to_9(back_ocr_text)
    if not eff_cmp and inner_back_rgb is not None and inner_back_rgb.size > 0 and ocr_fn is not None:
        eff_cmp = extract_cmp_from_back_image_2p5x(inner_back_rgb, ocr_fn=ocr_fn, base_dir=base_dir)
    survivors_pre_cmp = [s for s in orig_cands if s not in vetoed]
    if eff_cmp and survivors_pre_cmp:
        cmp_res = evaluate_cmp_subset_vetoes(
            eff_cmp,
            set_name,
            survivors_pre_cmp,
            subset_cmp_map=subset_cmp_map,
            catalog_reader=catalog_reader,
            disk_back_paths=disk_back_paths,
            ocr_fn=ocr_fn,
            base_dir=base_dir,
        )
        for v_sub, v_rsn in (cmp_res.get("vetoed") or {}).items():
            vetoed[v_sub] = v_rsn

    # 4. Back "REFRACTOR" / "PRISM" Detector
    ref_det = detect_back_refractor_or_prism(back_ocr_text, inner_back_rgb, ocr_fn=ocr_fn)
    is_chrome_context = bool(
        _CHROME_BRAND_HINT_RE.search(set_name)
        or any(_BACK_REFRACTOR_RE.search(s) or _BACK_PRISM_RE.search(s) or "CHROME" in s.upper() for s in orig_cands)
    )
    if ref_det["has_any"] and is_chrome_context:
        survivors_now = [s for s in orig_cands if s not in vetoed]
        has_non_base_refractor_cand = any(
            Core.config.canonical_subset_key(s, set_name) != "BASE"
            and s.strip().upper() != "CHROME"
            for s in survivors_now
        )
        if has_non_base_refractor_cand:
            for sub_c in list(survivors_now):
                sk_sub = Core.config.canonical_subset_key(sub_c, set_name)
                if sk_sub == "BASE" or sub_c.strip().upper() == "CHROME":
                    tag_kw = "PRISM" if ref_det["has_prism"] else "REFRACTOR"
                    vetoed[sub_c] = f"back_{tag_kw.lower()}_text_vetoes_non_refractor_base"

    # 5. True Photo Borderless Gate
    has_uniform_border = False
    if inner_front_rgb is not None and inner_front_rgb.size > 0:
        has_uniform_border = has_uniform_outer_border_frame(inner_front_rgb, is_rgb=True)
        if has_uniform_border:
            for sub_c in orig_cands:
                if sub_c in vetoed:
                    continue
                if _TRUE_PHOTO_SUBSET_RE.search(sub_c):
                    vetoed[sub_c] = "uniform_outer_border_vetoes_true_photo"

    eligible = [s for s in orig_cands if s not in vetoed]
    if not eligible:
        # Never return an empty list if every single candidate was vetoed; keep Base or first candidate as last resort
        base_fb = next((s for s in orig_cands if Core.config.canonical_subset_key(s, set_name) == "BASE"), orig_cands[0])
        eligible = [base_fb]

    return {
        "eligible_subsets": eligible,
        "vetoed": vetoed,
        "detected_serial": det_sn,
        "has_auth_ocr": has_auth_ocr,
        "has_back_refractor": bool(ref_det["has_refractor"]),
        "has_back_prism": bool(ref_det["has_prism"]),
        "has_uniform_border": has_uniform_border,
        "scan_cmp": eff_cmp,
    }


__all__ = [
    "COLOR_DIM",
    "DEFAULT_RARITY_PRIOR_MAX_DELTA",
    "DEFAULT_TAXONOMY_PATH",
    "EMBED_DIM",
    "FINISH_DIM",
    "SPATIAL_DIM",
    "SUBSET_TIER_BASE",
    "SUBSET_TIER_INSERT",
    "SUBSET_TIER_INSERT_1",
    "SUBSET_TIER_LABELS",
    "SUBSET_TIER_PARALLEL",
    "SUBSET_TIER_PARALLEL_1",
    "ParallelCandidateScore",
    "ParallelTaxonomyMatch",
    "PatchEmbeddingExtractor",
    "ZeroShotParallelInferencer",
    "apply_stage1_parallel_eligibility_vetoes",
    "classify_subset_size_family",
    "classify_subset_taxonomy",
    "clear_parallel_inference_caches",
    "compute_rarity_log_prior",
    "decompose_parallel_name",
    "detect_back_refractor_or_prism",
    "detect_canonical_insert_root",
    "disambiguate_mini_back_variation",
    "enrich_checklist_taxonomy_df",
    "evaluate_base_delta_gate",
    "extract_ocr_serial_from_bundle",
    "filter_candidates_by_card_size",
    "format_clean_top3_candidates",
    "get_subset_pack_odds_info",
    "infer_known_insert_roots_from_subsets",
    "is_telemetry_or_diagnostic_token",
    "load_parallel_taxonomy",
    "load_set_pack_odds",
    "locate_inner_card_in_toploader",
    "rarity_guardrail_context",
    "resolve_set_pack_odds_path",
    "sanitize_parallel_candidates",
]
