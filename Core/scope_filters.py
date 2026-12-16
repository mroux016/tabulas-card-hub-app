from __future__ import annotations

"""
Core/scope_filters.py — Multi-Set Scoped Filter Engine, Fast Vectorized Preview Counter & Preset Store.

Implements Shared Contract #2:
  - `normalize_scope_filters(scope_filters=None, locked_set=None, locked_subset=None) -> list[dict]`
  - `classify_checklist_row_card_types(subset, attributes="", print_run="", parallel="") -> set[str]`
  - `compile_scoped_checklist(df, scope_filters=None, locked_set=None, locked_subset=None, parallels_map=None) -> tuple[pd.DataFrame, dict]`
  - `is_set_allowed_by_scope(set_name, scope_filters=None, locked_set=None) -> bool`
  - `is_set_subset_allowed_by_scope(set_name, subset_name=None, scope_filters=None, ...) -> bool`
  - `get_scope_filter_options(set_name="", df=None, checklist_path=None) -> dict`
  - `preview_scope_filter_counts(scope_filters=None, locked_set=None, locked_subset=None, df=None, checklist_path=None) -> dict`
  - `list_scope_filter_presets()`, `save_scope_filter_preset(...)`, `delete_scope_filter_preset(...)`
  - `handle_scope_filter_http_request(method, route, query_params=None, payload=None) -> Optional[tuple[int, dict]]`
"""

from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
import pandas as pd

import Core.config as _cfg
from Core.config import (
    atomic_write_text,
    canonical_set_key,
    canonical_subset_key,
    format_print_run,
    get_live_base_dir,
    norm,
    strip_accents,
)

__version__ = "0.25.0-w2"

VALID_CARD_TYPES: tuple[str, ...] = (
    "Base",
    "Insert",
    "Parallel",
    "Autograph",
    "Relic",
    "Numbered",
    "Image Variation(s)",
)
_CARD_TYPE_CANON_MAP: dict[str, str] = {
    "base": "Base",
    "insert": "Insert",
    "inserts": "Insert",
    "parallel": "Parallel",
    "parallels": "Parallel",
    "autograph": "Autograph",
    "autographs": "Autograph",
    "auto": "Autograph",
    "autos": "Autograph",
    "au": "Autograph",
    "relic": "Relic",
    "relics": "Relic",
    "memorabilia": "Relic",
    "mem": "Relic",
    "rel": "Relic",
    "patch": "Relic",
    "jersey": "Relic",
    "numbered": "Numbered",
    "serial": "Numbered",
    "serial numbered": "Numbered",
    "sn": "Numbered",
    "image variation(s)": "Image Variation(s)",
    "image variation": "Image Variation(s)",
    "image variations": "Image Variation(s)",
    "photo variation": "Image Variation(s)",
    "photo variations": "Image Variation(s)",
    "design variation": "Image Variation(s)",
    "design variations": "Image Variation(s)",
    "variation": "Image Variation(s)",
    "variations": "Image Variation(s)",
    "sp": "Image Variation(s)",
    "ssp": "Image Variation(s)",
    "short print": "Image Variation(s)",
    "short prints": "Image Variation(s)",
    "super short print": "Image Variation(s)",
    "super short prints": "Image Variation(s)",
    "golden mirror": "Image Variation(s)",
    "true photo": "Image Variation(s)",
}

_TYPE_BIT = {
    "Base": 1 << 0,
    "Insert": 1 << 1,
    "Parallel": 1 << 2,
    "Autograph": 1 << 3,
    "Relic": 1 << 4,
    "Numbered": 1 << 5,
    "Image Variation(s)": 1 << 6,
}

_IGNORE_SET_SENTINELS = {
    "",
    "all",
    "all sets",
    "auto",
    "auto-detect",
    "autodetect",
    "mixed",
    "mixed sets",
    "none",
    "null",
}
_IGNORE_SUBSET_SENTINELS = {
    "",
    "all",
    "all subsets",
    "auto",
    "auto-detect",
    "autodetect",
    "mixed",
    "none",
    "null",
}
_CANON_BASE_NAMES = {
    "",
    "BASE",
    "BASE SET",
    "BASE CARD",
    "BASE PAPER",
    "PAPER BASE",
    "BASE ROOKIE",
    "BASE ROOKIES",
    "BASE VETERAN",
    "BASE VETERANS",
    "BASE VETERAN COMBOS",
    "BASE ROOKIE DEBUT",
}

# Insert names that contain color/material words as part of the canonical Insert title itself
_PROTECTED_INSERT_ROOT_NORMS = {
    "BLACKGOLD",
    "1993TOPPSBLACKGOLD",
    "TOPPSBLACKGOLD",
    "TOPPSBLACKANDGOLD",
    "HEAVYLUMBER",
    "GOLDLABEL",
    "GOLDMEDALLION",
    "GOLDENGREATS",
    "SILVERPACK",
    "1990TOPPSBASEBALLSILVERPACK",
    "1991TOPPSBASEBALLSILVERPACK",
    "GREENLIGHT",
    "REDHOTROOKIES",
    "BLUECHIP",
    "BLUERIBBON",
    "CHROMEPERSPECTIVES",
    "CHROMETITANS",
    "PINKERTON",
}

_AUTO_ATTR_RE = re.compile(r"(?<![A-Z0-9])(?:AU|AUTO|AUTOS|AUTOGRAPH)(?![A-Z0-9])", re.IGNORECASE)
_AUTO_SUBSET_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:autographs?|autos?|signatures?|signed|cut\s+sig(?:nature)?s?|(?:red|blue|green|gold|black|silver|purple|orange|pink)\s+ink)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RELIC_ATTR_RE = re.compile(
    r"(?<![A-Z0-9])(?:MEM|REL|RELIC|PATCH|JERSEY|SWATCH|MEMORABILIA)(?![A-Z0-9])",
    re.IGNORECASE,
)
_RELIC_SUBSET_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:relics?|memorabilia|patch(?:es)?|jerseys?|swatch(?:es)?|materials?|bats?|artifacts?|framed\s+mini\s+(?:cloth|silk)|silk\s+collection)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SN_ATTR_RE = re.compile(r"(?<![A-Z0-9])SN(?![A-Z0-9])|#\s*/\s*\d+|(?<!\d)/\s*\d{1,4}\b", re.IGNORECASE)
_SERIAL_IN_TEXT_RE = re.compile(r"(?:#\s*/\s*\d{1,4}\b|\b1\s*/\s*1\b|(?<!\d)/\s*\d{1,4}\b)", re.IGNORECASE)
_IMAGE_VAR_SUBSET_RE = re.compile(
    r"(?:"
    r"\b(?:image|photo|design|back|action|nickname|throwback)\s+variations?\b"
    r"|\b(?:super\s+)?short\s+prints?\b"
    r"|\b(?:ssp|sp)\b"
    r"|\bgolden\s+mirror\b"
    r"|\btrue\s+photo\b"
    r"|\bcolor\s+swap\b"
    r"|\b(?:french|spanish)\s+text\b"
    r"|\bvariations?\b"
    r")",
    re.IGNORECASE,
)
_IMAGE_VAR_ATTR_RE = re.compile(r"\b(?:VAR|SP|SSP|IV)\b", re.IGNORECASE)

# Parallel qualifier tokens that frequently appear on Topps / Bowman / Allen & Ginter / Stadium Club / Chrome sets
_EXTRA_PARALLEL_QUALIFIER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"sepia|refractors?|x[\s\-]?fractors?|superfractors?|foilfractors?|logofractors?|"
    r"raywave|shimmer|speckle|sparkle|mojo|lava|prism|wave|sonar|sapphire|"
    r"holo(?:\s+foil)?|rainbow(?:\s+foil)?|diamante|sandglitter|crackleboard|foilboard|"
    r"foil\s+filigree|filigree(?:\s+foil)?|silver\s+portrait|glossy|"
    r"golden\s+mirror|true\s+photo|vintage\s+stock|independence\s+day|"
    r"mother'?s\s+day(?:\s+(?:hot\s+)?pink)?|father'?s\s+day(?:\s+(?:powder\s+)?blue)?|memorial\s+day(?:\s+camo)?|"
    r"printing\s+plate(?:\s+(?:black|cyan|magenta|yellow))?|first\s+card|first\s+day\s+issue|"
    r"members\s+only|photographer'?s\s+proof|gold\s+minted|design\s+variation|image\s+variation|photo\s+variation|"
    r"short\s+print|super\s+short\s+print|ssp|"
    r"minis?|a\s*&\s*g\s+back|brooklyn\s+back|no\s+number|black\s+border|gold\s+border|"
    r"wood|metal|stained\s+glass|clear|acetate|canvas|"
    r"koi\s+fish|cherry\s+blossom|team\s+color|companion|"
    r"meijer(?:\s+purple)?|walmart(?:\s+blue)?|target(?:\s+red)?|fanatics|spring\s+training|holiday"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_TRAILING_PARALLEL_SPLIT_RE = re.compile(
    r"^(?P<root>.+?)\s+(?:[-:]\s*|\(\s*)?(?P<qual>"
    r"(?:light\s+blue|sky\s+blue|powder\s+blue|navy\s+blue|royal\s+blue|ice\s+blue|"
    r"hot\s+pink|rose\s+gold|neon\s+green|lime\s+green|forest\s+green|burnt\s+orange|"
    r"red|blue|green|yellow|gold|orange|purple|pink|magenta|aqua|teal|black|silver|bronze|platinum|sepia|white|camo)"
    r"(?:\s+(?:foil|holo(?:\s+foil)?|refractor|prism|wave|raywave|shimmer|mojo|lava|sparkle|speckle|diamante|sandglitter|border|chrome|mini))?"
    r"|(?:rainbow\s+foil|holo\s+foil|gold\s+foil|pink\s+foil|green\s+foil|orange\s+foil|red\s+foil|blue\s+foil|black\s+foil|"
    r"refractor|prism\s+refractor|x[\s\-]?fractor|superfractor|foilfractor|koi\s+fish|cherry\s+blossom|"
    r"members\s+only|first\s+day\s+issue|photographer'?s\s+proof|gold\s+minted)"
    r")(?:\s*/\s*\d+|\s*\))?$",
    re.IGNORECASE,
)

_TAXONOMY_WORD_RE_CACHE: Optional[re.Pattern[str]] = None
_ORIG_CFG_CHECKLIST_PATH = _cfg.CHECKLIST_PATH
_INDEX_CACHE_LOCK = threading.RLock()
_FILE_INDEX_CACHE: OrderedDict[tuple[str, int, int], "_CompiledChecklistIndex"] = OrderedDict()
_DF_INDEX_CACHE: OrderedDict[tuple[Any, ...], "_CompiledChecklistIndex"] = OrderedDict()
_SUBSET_CANON_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()
_SET_CANON_CACHE: OrderedDict[str, str] = OrderedDict()
_COMPILED_RULES_CACHE: OrderedDict[tuple[Any, ...], dict[str, "_CompiledSetRule"]] = OrderedDict()
_PRESET_LOCK = threading.RLock()


def _fast_canonical_set_key(set_name: Any) -> str:
    raw = str(set_name or "").strip()
    if not raw:
        return ""
    cached = _SET_CANON_CACHE.get(raw)
    if cached is not None:
        return cached
    val = canonical_set_key(raw)
    with _INDEX_CACHE_LOCK:
        _SET_CANON_CACHE[raw] = val
        if len(_SET_CANON_CACHE) > 8192:
            _SET_CANON_CACHE.popitem(last=False)
    return val


def _fast_canonical_subset_key(sub_str: Any, set_name: str = "", set_key: str = "") -> str:
    raw = str(sub_str or "").strip()
    sk = set_key or _fast_canonical_set_key(set_name)
    ck = (raw, sk)
    cached = _SUBSET_CANON_CACHE.get(ck)
    if cached is not None:
        return cached
    val = canonical_subset_key(raw, set_name)
    with _INDEX_CACHE_LOCK:
        _SUBSET_CANON_CACHE[ck] = val
        if len(_SUBSET_CANON_CACHE) > 65536:
            _SUBSET_CANON_CACHE.popitem(last=False)
    return val


def _get_taxonomy_parallel_token_re() -> re.Pattern[str]:
    global _TAXONOMY_WORD_RE_CACHE
    if _TAXONOMY_WORD_RE_CACHE is not None:
        return _TAXONOMY_WORD_RE_CACHE
    phrases: set[str] = set()
    try:
        from Core.parallel_inference import load_parallel_taxonomy

        tax = load_parallel_taxonomy()
        for axis in ("colors", "finishes"):
            axis_map = tax.get(axis) or {}
            for canon_k, spec in axis_map.items():
                if canon_k in ("base_white", "paper_base"):
                    continue
                phrases.add(canon_k.replace("_", " ").strip().lower())
                syns = spec.get("synonyms", []) if isinstance(spec, dict) else spec
                for syn in syns or []:
                    s_clean = str(syn or "").strip().lower()
                    if s_clean and s_clean not in ("base", "paper", "regular", "standard", "common"):
                        phrases.add(s_clean)
    except Exception:
        phrases = {"pink", "sepia", "light blue", "blue", "red", "green", "gold", "orange", "purple", "black", "foil", "refractor", "chrome"}
    ordered = sorted((p for p in phrases if p), key=len, reverse=True)
    pat = r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(p) for p in ordered) + r")(?![A-Za-z0-9])"
    _TAXONOMY_WORD_RE_CACHE = re.compile(pat, re.IGNORECASE)
    return _TAXONOMY_WORD_RE_CACHE


def _clean_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, (list, tuple, set)):
        out: list[str] = []
        seen: set[str] = set()
        for item in val:
            s = str(item or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        return out
    return []


def _clean_card_types(val: Any) -> list[str]:
    raw_list = _clean_str_list(val)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        mapped = _CARD_TYPE_CANON_MAP.get(item.strip().lower())
        if mapped and mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def _normalize_set_str(val: Any) -> str:
    if val is None:
        return ""
    cleaned = " ".join(str(val).replace("\u00a0", " ").split()).strip()
    if cleaned.casefold() == "unknown set":
        return "Unknown Set"
    return cleaned


def _pick_canonical_set_display_name(
    variants_counts: dict[str, int],
    canonical_lookup: Optional[dict[str, str]] = None,
) -> str:
    """
    Chooses a single canonical Title-Case / Set_Checklists / TCDB_Set_Directory display
    name from case/whitespace variants in a set bucket.
    """
    if not variants_counts:
        return ""
    try:
        from Core.checklist_cleaner import normalize_set_name_casing
    except Exception:
        normalize_set_name_casing = None

    if canonical_lookup:
        # Prefer exact casefold match in canonical lookup (highest row-count variant wins ties)
        for v, _cnt in sorted(variants_counts.items(), key=lambda kv: (-kv[1], kv[0].casefold())):
            hit = canonical_lookup.get(v.strip().casefold())
            if hit:
                return hit

    def _variant_score(item: tuple[str, int]) -> tuple[int, int, int, int, str]:
        name, cnt = item
        if name.casefold() == "unknown set":
            return (1, 1, 1, cnt, "Unknown Set")
        is_mixed = 1 if (not name.islower() and not name.isupper()) else 0
        norm_title = normalize_set_name_casing(name) if normalize_set_name_casing is not None else name
        matches_title = 1 if name == norm_title else 0
        return (matches_title, is_mixed, cnt, len(name), name)

    best_raw = max(variants_counts.items(), key=_variant_score)[0]
    if best_raw.casefold() == "unknown set":
        return "Unknown Set"
    if best_raw.islower() or best_raw.isupper():
        return normalize_set_name_casing(best_raw) if normalize_set_name_casing is not None else best_raw.title()
    return normalize_set_name_casing(best_raw) if normalize_set_name_casing is not None else best_raw


def _is_canon_base_text(text: str) -> bool:
    s = strip_accents(str(text or "")).upper().strip()
    s = re.sub(r"[_\-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s in _CANON_BASE_NAMES


def _extract_attr_tokens(attributes: str) -> frozenset[str]:
    if not attributes:
        return frozenset()
    no_br = re.sub(r"\[[^\]]*\]", " ", str(attributes))
    toks: set[str] = set()
    for raw_t in re.split(r"[,;|/]+", no_br):
        t = raw_t.strip().upper()
        if not t:
            continue
        toks.add(t)
        if t.startswith("#/") or re.match(r"^/?\d+$", t):
            toks.add("SN")
        for sub_w in re.findall(r"[A-Z0-9]+", t):
            if sub_w in ("AU", "RC", "RD", "SN", "MEM", "REL", "VAR", "SP", "SSP", "LL", "TC", "CPC", "MGR", "CL", "ASR", "FS"):
                toks.add(sub_w)
    return frozenset(toks)


def decompose_checklist_subset_and_parallel(
    subset: Any,
    parallel: Any = "",
    known_insert_roots: Optional[set[str]] = None,
) -> tuple[str, str, bool]:
    """
    Decomposes `(subset, parallel)` into `(root_subset, parallel_qualifier, is_base_root)`.

    Handles both:
      1. 1-column `Master_Checklist.csv` rows (`Subset="Light Blue"`, `Subset="Beam Team"`, `Subset="Beam Team - Red"`)
      2. 2-column rows (`Subset="Base", Parallel="Light Blue"` or `Subset="Beam Team", Parallel="Red"`).
    """
    raw_sub = _normalize_set_str(subset) or "Base"
    raw_par = _normalize_set_str(parallel)
    if raw_par.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
        raw_par = ""

    # Explicit 2-column Parallel provided
    if raw_par:
        if _is_canon_base_text(raw_sub):
            return "Base", raw_par, True
        return raw_sub, raw_par, False

    # Canonical plain Base
    if _is_canon_base_text(raw_sub):
        return "Base", "", True

    # Explicit "Base <Parallel>" or "Base - <Parallel>"
    m_base_pref = re.match(r"^base(?:\s+set)?(?:\s*[-:]\s*|\s+)(?P<qual>.+)$", raw_sub, re.IGNORECASE)
    if m_base_pref:
        qual = m_base_pref.group("qual").strip()
        if qual and not _is_canon_base_text(f"Base {qual}"):
            return "Base", qual, True

    # Protected canonical Insert titles (e.g. "Black Gold", "Heavy Lumber", "Gold Label")
    raw_norm = norm(raw_sub)
    if raw_norm in _PROTECTED_INSERT_ROOT_NORMS:
        return raw_sub, "", False

    # Explicit separator "<Insert> - <Parallel>" or "<Insert>: <Parallel>"
    for sep in (" - ", ": ", " – ", " — "):
        if sep in raw_sub:
            left_s, right_s = raw_sub.split(sep, 1)
            left_s, right_s = left_s.strip(), right_s.strip()
            if _is_canon_base_text(left_s):
                return "Base", right_s, True
            if left_s and right_s:
                if _EXTRA_PARALLEL_QUALIFIER_RE.search(right_s) or _get_taxonomy_parallel_token_re().search(right_s) or _SERIAL_IN_TEXT_RE.search(right_s):
                    return left_s, right_s, False

    # Known set-level insert roots check (e.g. "Beam Team" known -> "Beam Team Pink Foil" splits cleanly)
    if known_insert_roots:
        if raw_sub in known_insert_roots:
            return raw_sub, "", False
        for root_cand in sorted(known_insert_roots, key=len, reverse=True):
            if raw_sub.lower().startswith(root_cand.lower() + " "):
                tail = raw_sub[len(root_cand) :].strip(" -:")
                if tail and (
                    _EXTRA_PARALLEL_QUALIFIER_RE.search(tail)
                    or _get_taxonomy_parallel_token_re().search(tail)
                    or _SERIAL_IN_TEXT_RE.search(tail)
                ):
                    return root_cand, tail, False

    # Check if the entire string is a pure Base-parallel name (e.g. "Light Blue", "Sepia", "Pink",
    # "Mini", "Mini A&G Back", "Mini Gold Border", "Green Foil", "Refractor", "Koi Fish", "Silver Portrait")
    stripped = _SERIAL_IN_TEXT_RE.sub(" ", raw_sub)
    stripped = _EXTRA_PARALLEL_QUALIFIER_RE.sub(" ", stripped)
    stripped = _get_taxonomy_parallel_token_re().sub(" ", stripped)
    # Remove neutral parallel connectors / articles / framing words
    stripped = re.sub(
        r"(?<![A-Za-z0-9])(?:base|set|card|cards|parallel|parallels|variation|variations|back|backs|border|borders|edition|issue|version|stock|foil|chrome|mini|minis|and|&|the|of|in|on|with|no|number)(?![A-Za-z0-9])",
        " ",
        stripped,
        flags=re.IGNORECASE,
    )
    rem_alnum = re.sub(r"[^A-Za-z0-9]+", "", stripped)
    if rem_alnum == "":
        # Safeguard: Autograph/Relic-titled subsets (e.g. "Autographs", "Framed Mini Relics") are Inserts, not Base parallels
        if _AUTO_SUBSET_RE.search(raw_sub) or _RELIC_SUBSET_RE.search(raw_sub):
            return raw_sub, "", False
        return "Base", raw_sub, True

    # Check if `<Insert Title> <Trailing Parallel Qualifier>` (e.g. "Beam Team Pink Foil", "Stars of MLB Chrome")
    if not _AUTO_SUBSET_RE.search(raw_sub) and not _RELIC_SUBSET_RE.search(raw_sub):
        m_trail = _TRAILING_PARALLEL_SPLIT_RE.match(raw_sub)
        if m_trail:
            root_part = m_trail.group("root").strip(" -:")
            qual_part = m_trail.group("qual").strip()
            if root_part and qual_part and norm(raw_sub) not in _PROTECTED_INSERT_ROOT_NORMS:
                # Avoid splitting year-named inserts like "1990 Topps" where qual_part wasn't a real parallel
                if not _is_canon_base_text(root_part):
                    return root_part, qual_part, False

    # Otherwise it is a canonical non-Base Insert subset (e.g. "Beam Team", "Stars of MLB", "All Etch")
    return raw_sub, "", False


def classify_checklist_row_card_types(
    subset: Any,
    attributes: Any = "",
    print_run: Any = "",
    parallel: Any = "",
    *,
    known_insert_roots: Optional[set[str]] = None,
) -> set[str]:
    """
    Classifies a checklist row into a subset of:
      `{"Base", "Insert", "Parallel", "Autograph", "Relic", "Numbered", "Image Variation(s)"}`.

    Rules:
      - `AU` / `Auto` -> `"Autograph"`
      - `MEM` / `REL` / `Relic` / `Patch` / `Jersey` -> `"Relic"`
      - `SN` or positive numeric `Print Run` -> `"Numbered"`
      - Image/Photo/Design Variation, SP/SSP, Golden Mirror, True Photo (matched strictly on
        `Subset`/`Parallel`/`Attributes` with word boundaries, never `Set` name) -> `"Image Variation(s)"`
      - Canonical `Base` root with no parallel/variation qualifier (and not AU/Relic/Numbered) -> `"Base"`
      - Parallel of Base or Insert -> `"Parallel"`
      - Non-Base insert subset -> `"Insert"`
    """
    sub_s = _normalize_set_str(subset) or "Base"
    par_s = _normalize_set_str(parallel)
    attr_s = str(attributes or "").strip()
    pr_clean = format_print_run(print_run)
    combined_sub = f"{sub_s} {par_s}".strip()

    types: set[str] = set()

    # 1. Autograph
    if _AUTO_ATTR_RE.search(attr_s) or _AUTO_SUBSET_RE.search(combined_sub):
        types.add("Autograph")

    # 2. Relic
    if _RELIC_ATTR_RE.search(attr_s) or _RELIC_SUBSET_RE.search(combined_sub):
        types.add("Relic")

    # 3. Numbered
    has_pos_pr = bool(pr_clean and pr_clean.isdigit() and int(pr_clean) > 0)
    if has_pos_pr or _SN_ATTR_RE.search(attr_s) or _SERIAL_IN_TEXT_RE.search(combined_sub):
        types.add("Numbered")

    # 4. Image Variation(s) — strictly on Subset / Parallel / Attributes (never Set name)
    is_image_var = bool(_IMAGE_VAR_SUBSET_RE.search(combined_sub) or _IMAGE_VAR_ATTR_RE.search(attr_s))
    if is_image_var:
        types.add("Image Variation(s)")

    # 5. Base vs Insert vs Parallel
    root_sub, par_qual, is_base_root = decompose_checklist_subset_and_parallel(
        sub_s, par_s, known_insert_roots=known_insert_roots
    )
    if is_image_var:
        # Pure image/photo variations (e.g. "Image Variation", "Golden Mirror", "SP", "SSP")
        # should NOT be tagged "Parallel" unless they also carry a color/finish/serial qualifier.
        rem_no_var = _IMAGE_VAR_SUBSET_RE.sub(" ", combined_sub)
        rem_no_var = _SERIAL_IN_TEXT_RE.sub(" ", rem_no_var)
        has_extra_par = bool(
            has_pos_pr
            or _EXTRA_PARALLEL_QUALIFIER_RE.search(rem_no_var)
            or _get_taxonomy_parallel_token_re().search(rem_no_var)
        )
        if has_extra_par:
            types.add("Parallel")
        if not is_base_root:
            types.add("Insert")
    elif is_base_root:
        if par_qual:
            types.add("Parallel")
        elif "Autograph" in types or "Relic" in types:
            # On-card Base Autograph / Base Relic is not plain common Base
            pass
        elif "Numbered" in types:
            types.add("Parallel")
        else:
            types.add("Base")
    else:
        types.add("Insert")
        if par_qual:
            types.add("Parallel")

    return types


def _types_to_bitmask(types: set[str] | list[str] | tuple[str, ...]) -> int:
    mask = 0
    for t in types:
        mask |= _TYPE_BIT.get(t, 0)
    return mask


def normalize_scope_filters(
    scope_filters: Any = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
) -> list[dict[str, Any]]:
    """
    Normalizes `scope_filters` (with backward-compatible fallback to `locked_set`/`locked_subset`)
    into a canonical list of per-set rule dicts.
    """
    raw_rules: list[Any] = []
    if isinstance(scope_filters, str):
        s_trim = scope_filters.strip()
        if s_trim:
            try:
                parsed = json.loads(s_trim)
                if isinstance(parsed, list):
                    raw_rules = parsed
                elif isinstance(parsed, dict):
                    raw_rules = [parsed]
            except Exception:
                raw_rules = []
    elif isinstance(scope_filters, dict):
        if "scope_filters" in scope_filters or "scopeFilters" in scope_filters:
            inner = scope_filters.get("scope_filters") or scope_filters.get("scopeFilters")
            raw_rules = list(inner) if isinstance(inner, (list, tuple)) else ([inner] if isinstance(inner, dict) else [])
        else:
            raw_rules = [scope_filters]
    elif isinstance(scope_filters, (list, tuple)):
        raw_rules = list(scope_filters)

    normalized_by_set_key: OrderedDict[str, dict[str, Any]] = OrderedDict()

    for item in raw_rules:
        if isinstance(item, str):
            set_str = _normalize_set_str(item)
            if set_str.lower() in _IGNORE_SET_SENTINELS:
                continue
            item = {"set": set_str, "mode": "all"}
        elif not isinstance(item, dict):
            continue

        set_str = _normalize_set_str(item.get("set") or item.get("set_name") or item.get("setName") or "")
        if set_str.lower() in _IGNORE_SET_SENTINELS:
            continue
        sk = canonical_set_key(set_str)
        if not sk:
            continue

        inc_subs = _clean_str_list(item.get("include_subsets") or item.get("includeSubsets"))
        exc_subs = _clean_str_list(item.get("exclude_subsets") or item.get("excludeSubsets"))
        inc_skw = _clean_str_list(item.get("include_subset_keywords") or item.get("includeSubsetKeywords"))
        exc_skw = _clean_str_list(item.get("exclude_subset_keywords") or item.get("excludeSubsetKeywords"))
        inc_pars = _clean_str_list(item.get("include_parallels") or item.get("includeParallels"))
        exc_pars = _clean_str_list(item.get("exclude_parallels") or item.get("excludeParallels"))
        inc_pkw = _clean_str_list(item.get("include_parallel_keywords") or item.get("includeParallelKeywords"))
        exc_pkw = _clean_str_list(item.get("exclude_parallel_keywords") or item.get("excludeParallelKeywords"))
        inc_types = _clean_card_types(item.get("include_card_types") or item.get("includeCardTypes"))
        exc_types = _clean_card_types(item.get("exclude_card_types") or item.get("excludeCardTypes"))
        inc_attrs = [a.upper() for a in _clean_str_list(item.get("include_attributes") or item.get("includeAttributes"))]
        exc_attrs = [a.upper() for a in _clean_str_list(item.get("exclude_attributes") or item.get("excludeAttributes"))]

        has_any_subfilter = any(
            (inc_subs, exc_subs, inc_skw, exc_skw, inc_pars, exc_pars, inc_pkw, exc_pkw, inc_types, exc_types, inc_attrs, exc_attrs)
        )
        raw_mode = str(item.get("mode") or "").strip().lower()
        if raw_mode == "all" or not has_any_subfilter:
            eff_mode = "all"
        else:
            eff_mode = "filtered"

        rule_obj: dict[str, Any] = {
            "set": set_str,
            "mode": eff_mode,
            "include_subsets": inc_subs,
            "exclude_subsets": exc_subs,
            "include_parallels": inc_pars,
            "exclude_parallels": exc_pars,
            "include_parallel_keywords": inc_pkw,
            "exclude_parallel_keywords": exc_pkw,
            "include_card_types": inc_types,
            "exclude_card_types": exc_types,
            "include_attributes": inc_attrs,
            "exclude_attributes": exc_attrs,
        }
        if inc_skw:
            rule_obj["include_subset_keywords"] = inc_skw
        if exc_skw:
            rule_obj["exclude_subset_keywords"] = exc_skw

        if sk in normalized_by_set_key:
            # Merge duplicate rules targeting the same canonical set cleanly, preferring Title-Case display name
            prev = normalized_by_set_key[sk]
            prev["set"] = _pick_canonical_set_display_name({prev["set"]: 1, set_str: 1})
            if prev["mode"] == "all" or eff_mode == "all":
                prev["mode"] = "all"
                for k_lst in (
                    "include_subsets", "exclude_subsets", "include_parallels", "exclude_parallels",
                    "include_parallel_keywords", "exclude_parallel_keywords", "include_card_types",
                    "exclude_card_types", "include_attributes", "exclude_attributes",
                ):
                    prev[k_lst] = []
                prev.pop("include_subset_keywords", None)
                prev.pop("exclude_subset_keywords", None)
            else:
                for k_lst in (
                    "include_subsets", "exclude_subsets", "include_parallels", "exclude_parallels",
                    "include_parallel_keywords", "exclude_parallel_keywords", "include_card_types",
                    "exclude_card_types", "include_attributes", "exclude_attributes",
                ):
                    prev[k_lst] = _clean_str_list(list(prev[k_lst]) + list(rule_obj[k_lst]))
                for k_opt in ("include_subset_keywords", "exclude_subset_keywords"):
                    merged_opt = _clean_str_list(list(prev.get(k_opt, [])) + list(rule_obj.get(k_opt, [])))
                    if merged_opt:
                        prev[k_opt] = merged_opt
        else:
            normalized_by_set_key[sk] = rule_obj

    if normalized_by_set_key:
        return list(normalized_by_set_key.values())

    # Legacy fallback: locked_set + optional locked_subset
    l_set = _normalize_set_str(locked_set)
    if l_set.lower() in _IGNORE_SET_SENTINELS:
        return []
    l_sub = _normalize_set_str(locked_subset)
    if l_sub.lower() in _IGNORE_SUBSET_SENTINELS:
        return [
            {
                "set": l_set,
                "mode": "all",
                "include_subsets": [],
                "exclude_subsets": [],
                "include_parallels": [],
                "exclude_parallels": [],
                "include_parallel_keywords": [],
                "exclude_parallel_keywords": [],
                "include_card_types": [],
                "exclude_card_types": [],
                "include_attributes": [],
                "exclude_attributes": [],
            }
        ]

    if _is_canon_base_text(l_sub):
        return [
            {
                "set": l_set,
                "mode": "filtered",
                "include_subsets": ["Base"],
                "exclude_subsets": [],
                "include_parallels": [],
                "exclude_parallels": [],
                "include_parallel_keywords": [],
                "exclude_parallel_keywords": [],
                "include_card_types": ["Base"],
                "exclude_card_types": [],
                "include_attributes": [],
                "exclude_attributes": [],
            }
        ]

    # Non-Base locked_subset could be either an Insert ("Beam Team") or a Parallel ("Light Blue")
    return [
        {
            "set": l_set,
            "mode": "filtered",
            "include_subsets": [l_sub],
            "exclude_subsets": [],
            "include_parallels": [l_sub],
            "exclude_parallels": [],
            "include_parallel_keywords": [],
            "exclude_parallel_keywords": [],
            "include_card_types": [],
            "exclude_card_types": [],
            "include_attributes": [],
            "exclude_attributes": [],
        }
    ]


@dataclass(frozen=True)
class _CompiledSetRule:
    set_name: str
    set_key: str
    is_all: bool
    inc_sub_canons: frozenset[str]
    exc_sub_canons: frozenset[str]
    inc_par_canons: frozenset[str]
    exc_par_canons: frozenset[str]
    inc_sub_kws: tuple[str, ...]
    exc_sub_kws: tuple[str, ...]
    inc_par_kws: tuple[str, ...]
    exc_par_kws: tuple[str, ...]
    has_union_selector: bool
    inc_type_mask: int
    exc_type_mask: int
    inc_attrs: frozenset[str]
    exc_attrs: frozenset[str]


def _rules_cache_signature(norm_rules: list[dict[str, Any]]) -> tuple[Any, ...]:
    sig_items: list[tuple[Any, ...]] = []
    for r in norm_rules:
        if not isinstance(r, dict):
            continue
        sig_items.append(
            (
                str(r.get("set") or ""),
                str(r.get("mode") or ""),
                tuple(r.get("include_subsets") or ()),
                tuple(r.get("exclude_subsets") or ()),
                tuple(r.get("include_subset_keywords") or ()),
                tuple(r.get("exclude_subset_keywords") or ()),
                tuple(r.get("include_parallels") or ()),
                tuple(r.get("exclude_parallels") or ()),
                tuple(r.get("include_parallel_keywords") or ()),
                tuple(r.get("exclude_parallel_keywords") or ()),
                tuple(r.get("include_card_types") or ()),
                tuple(r.get("exclude_card_types") or ()),
                tuple(r.get("include_attributes") or ()),
                tuple(r.get("exclude_attributes") or ()),
            )
        )
    return tuple(sig_items)


def compute_scope_hash(
    scope_filters: Any = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
) -> str:
    """Returns a deterministic SHA-1 hex digest for `(scope_filters, locked_set, locked_subset)`."""
    norm_rules = normalize_scope_filters(
        scope_filters=scope_filters,
        locked_set=locked_set,
        locked_subset=locked_subset,
    )
    if not norm_rules:
        return "unscoped"
    raw = json.dumps(norm_rules, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def _compile_rules_map(norm_rules: list[dict[str, Any]]) -> dict[str, _CompiledSetRule]:
    if not norm_rules:
        return {}
    sig = _rules_cache_signature(norm_rules)
    with _INDEX_CACHE_LOCK:
        cached = _COMPILED_RULES_CACHE.get(sig)
        if cached is not None:
            _COMPILED_RULES_CACHE.move_to_end(sig)
            return cached

    compiled: dict[str, _CompiledSetRule] = {}
    for r in norm_rules:
        s_name = r["set"]
        sk = _fast_canonical_set_key(s_name)
        if not sk:
            continue
        is_all = r.get("mode") == "all"
        inc_subs = frozenset(_fast_canonical_subset_key(x, s_name, sk) for x in r.get("include_subsets", []) if str(x).strip())
        exc_subs = frozenset(_fast_canonical_subset_key(x, s_name, sk) for x in r.get("exclude_subsets", []) if str(x).strip())
        inc_pars = frozenset(_fast_canonical_subset_key(x, s_name, sk) for x in r.get("include_parallels", []) if str(x).strip())
        exc_pars = frozenset(_fast_canonical_subset_key(x, s_name, sk) for x in r.get("exclude_parallels", []) if str(x).strip())
        inc_skw = tuple(str(x).strip().lower() for x in r.get("include_subset_keywords", []) if str(x).strip())
        exc_skw = tuple(str(x).strip().lower() for x in r.get("exclude_subset_keywords", []) if str(x).strip())
        inc_pkw = tuple(str(x).strip().lower() for x in r.get("include_parallel_keywords", []) if str(x).strip())
        exc_pkw = tuple(str(x).strip().lower() for x in r.get("exclude_parallel_keywords", []) if str(x).strip())
        inc_tmask = _types_to_bitmask(r.get("include_card_types", []))
        exc_tmask = _types_to_bitmask(r.get("exclude_card_types", []))
        inc_a = frozenset(str(x).strip().upper() for x in r.get("include_attributes", []) if str(x).strip())
        exc_a = frozenset(str(x).strip().upper() for x in r.get("exclude_attributes", []) if str(x).strip())

        compiled[sk] = _CompiledSetRule(
            set_name=s_name,
            set_key=sk,
            is_all=is_all,
            inc_sub_canons=inc_subs,
            exc_sub_canons=exc_subs,
            inc_par_canons=inc_pars,
            exc_par_canons=exc_pars,
            inc_sub_kws=inc_skw,
            exc_sub_kws=exc_skw,
            inc_par_kws=inc_pkw,
            exc_par_kws=exc_pkw,
            has_union_selector=bool(inc_subs or inc_pars or inc_skw or inc_pkw),
            inc_type_mask=inc_tmask,
            exc_type_mask=exc_tmask,
            inc_attrs=inc_a,
            exc_attrs=exc_a,
        )
    with _INDEX_CACHE_LOCK:
        _COMPILED_RULES_CACHE[sig] = compiled
        _COMPILED_RULES_CACHE.move_to_end(sig)
        while len(_COMPILED_RULES_CACHE) > 256:
            _COMPILED_RULES_CACHE.popitem(last=False)
    return compiled


@dataclass(frozen=True)
class _IndexedGroupEntry:
    set_name: str
    set_key: str
    raw_subset: str
    raw_parallel: str
    root_subset: str
    par_qual: str
    eff_sub_canon: str
    root_sub_canon: str
    par_canon: str
    sub_par_lower: str
    par_lower: str
    type_mask: int
    card_types: frozenset[str]
    attr_tokens: frozenset[str]
    row_count: int
    row_indices: np.ndarray


class _CompiledChecklistIndex:
    """Pre-parsed, set-bucketed group index enabling <5ms filtering/counting on 1M+ rows."""

    def __init__(self, df: pd.DataFrame):
        self.total_rows: int = int(len(df))
        self.groups_by_set_key: dict[str, list[_IndexedGroupEntry]] = defaultdict(list)
        self.set_display_by_key: dict[str, str] = {}
        self.all_sets_sorted: list[str] = []

        if self.total_rows == 0:
            return

        set_col = df["Set"].astype(str) if "Set" in df.columns else pd.Series([""] * self.total_rows)
        sub_name_col = "Subset" if "Subset" in df.columns else ("Subset_Parallel" if "Subset_Parallel" in df.columns else None)
        sub_col = df[sub_name_col].astype(str) if sub_name_col else pd.Series(["Base"] * self.total_rows)
        par_col = df["Parallel"].astype(str) if "Parallel" in df.columns else pd.Series([""] * self.total_rows)
        attr_col = df["Attributes"].astype(str) if "Attributes" in df.columns else pd.Series([""] * self.total_rows)
        pr_name_col = "Print Run" if "Print Run" in df.columns else ("Print_Run" if "Print_Run" in df.columns else None)
        pr_col = df[pr_name_col].astype(str) if pr_name_col else pd.Series([""] * self.total_rows)

        # Normalize Print Run strictly to boolean has_pos_pr so distinct "/99" vs "/50" don't explode group count
        pr_has_num = pr_col.str.contains(r"[1-9]", regex=True, na=False)

        grouped_df = pd.DataFrame(
            {
                "s": set_col,
                "sub": sub_col,
                "par": par_col,
                "attr": attr_col,
                "pr_pos": pr_has_num,
            },
            copy=False,
        )

        # First pass: collect distinct subsets & casing variants per canonical set key
        raw_groups = grouped_df.groupby(["s", "sub", "par", "attr", "pr_pos"], sort=False, observed=True).indices
        subsets_per_set_key: dict[str, set[str]] = defaultdict(set)
        set_variants_by_key: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for (s_raw, sub_raw, par_raw, _attr_raw, _pr_pos), idx_arr in raw_groups.items():
            s_clean = _normalize_set_str(s_raw)
            if not s_clean:
                continue
            sk = _fast_canonical_set_key(s_clean)
            if not sk:
                continue
            set_variants_by_key[sk][s_clean] += int(len(idx_arr))
            subsets_per_set_key[sk].add(_normalize_set_str(sub_raw) or "Base")

        try:
            from Core.checklist_cleaner import build_canonical_set_name_lookup

            canon_set_lookup = build_canonical_set_name_lookup()
        except Exception:
            canon_set_lookup = {"unknown set": "Unknown Set"}

        for sk, var_counts in set_variants_by_key.items():
            self.set_display_by_key[sk] = _pick_canonical_set_display_name(
                var_counts, canonical_lookup=canon_set_lookup
            )

        insert_roots_by_set_key: dict[str, set[str]] = {}
        for sk, sub_set in subsets_per_set_key.items():
            cand_roots: set[str] = set()
            for sv in sub_set:
                r_sub, p_qual, is_b = decompose_checklist_subset_and_parallel(sv, "")
                if not is_b and not p_qual:
                    cand_roots.add(r_sub)
            insert_roots_by_set_key[sk] = cand_roots

        for (s_raw, sub_raw, par_raw, attr_raw, pr_pos), idx_arr in raw_groups.items():
            s_clean = _normalize_set_str(s_raw)
            if not s_clean:
                continue
            sk = _fast_canonical_set_key(s_clean)
            if not sk:
                continue
            canon_disp = self.set_display_by_key.get(sk, s_clean)

            known_roots = insert_roots_by_set_key.get(sk)
            sub_clean = _normalize_set_str(sub_raw) or "Base"
            par_clean = _normalize_set_str(par_raw)
            if par_clean.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
                par_clean = ""

            root_sub, par_qual, is_base_root = decompose_checklist_subset_and_parallel(
                sub_clean, par_clean, known_insert_roots=known_roots
            )
            pr_sample = "1" if pr_pos else ""
            c_types = frozenset(
                classify_checklist_row_card_types(
                    sub_clean, attr_raw, pr_sample, par_clean, known_insert_roots=known_roots
                )
            )
            t_mask = _types_to_bitmask(c_types)
            a_toks = _extract_attr_tokens(str(attr_raw or ""))

            if par_clean:
                eff_sub_str = par_clean if is_base_root else f"{root_sub} - {par_clean}"
            else:
                eff_sub_str = sub_clean

            eff_sub_canon = canonical_subset_key(eff_sub_str, canon_disp)
            root_sub_canon = canonical_subset_key(root_sub, canon_disp)
            par_canon = canonical_subset_key(par_qual, canon_disp) if par_qual else ""

            sub_par_low = f"{sub_clean} {par_clean}".strip().lower()
            par_low = (par_qual or (sub_clean if "Parallel" in c_types else "")).strip().lower()
            idx_np = np.asarray(idx_arr, dtype=np.int64)

            entry = _IndexedGroupEntry(
                set_name=canon_disp,
                set_key=sk,
                raw_subset=sub_clean,
                raw_parallel=par_clean,
                root_subset=root_sub,
                par_qual=par_qual,
                eff_sub_canon=eff_sub_canon,
                root_sub_canon=root_sub_canon,
                par_canon=par_canon,
                sub_par_lower=sub_par_low,
                par_lower=par_low,
                type_mask=t_mask,
                card_types=c_types,
                attr_tokens=a_toks,
                row_count=int(idx_np.size),
                row_indices=idx_np,
            )
            self.groups_by_set_key[sk].append(entry)

        dedup_sets_cf: dict[str, str] = {}
        for disp_s in self.set_display_by_key.values():
            cf_s = disp_s.strip().casefold()
            if cf_s and cf_s not in dedup_sets_cf:
                dedup_sets_cf[cf_s] = disp_s
        self.all_sets_sorted = sorted(dedup_sets_cf.values(), key=lambda x: x.casefold())


def _match_group_against_rule(grp: _IndexedGroupEntry, rule: _CompiledSetRule) -> bool:
    """Evaluates a single set rule with strict union/intersection/veto semantics."""
    if rule.is_all:
        return True

    # 1. Hard exclude_* vetoes
    if rule.exc_type_mask and (grp.type_mask & rule.exc_type_mask):
        return False
    if rule.exc_sub_canons and (grp.eff_sub_canon in rule.exc_sub_canons or grp.root_sub_canon in rule.exc_sub_canons):
        return False
    if rule.exc_par_canons and grp.par_canon and (grp.par_canon in rule.exc_par_canons or grp.eff_sub_canon in rule.exc_par_canons):
        return False
    if rule.exc_sub_kws and any(kw in grp.sub_par_lower for kw in rule.exc_sub_kws):
        return False
    if rule.exc_par_kws and any(kw in grp.sub_par_lower for kw in rule.exc_par_kws):
        return False
    if rule.exc_attrs and (grp.attr_tokens & rule.exc_attrs):
        return False

    # 2. Union selector: (include_subsets ∪ include_subset_keywords ∪ include_parallels ∪ include_parallel_keywords)
    if rule.has_union_selector:
        matched_union = False
        if rule.inc_sub_canons and grp.eff_sub_canon in rule.inc_sub_canons:
            matched_union = True
        if not matched_union and rule.inc_sub_kws:
            raw_sub_low = grp.raw_subset.lower()
            if any(kw in raw_sub_low for kw in rule.inc_sub_kws):
                matched_union = True
        if not matched_union and rule.inc_par_canons:
            if grp.par_canon and grp.par_canon in rule.inc_par_canons:
                matched_union = True
            elif ("Parallel" in grp.card_types) and grp.eff_sub_canon in rule.inc_par_canons:
                matched_union = True
        if not matched_union and rule.inc_par_kws:
            # Keyword matches parallel qualifier or parallel/subset name (excluding plain Base)
            target_txt = grp.par_lower if grp.par_lower else ("" if "Base" in grp.card_types else grp.sub_par_lower)
            if target_txt and any(kw in target_txt for kw in rule.inc_par_kws):
                matched_union = True
        if not matched_union:
            return False

    # 3. Intersect with include_card_types (if non-empty)
    if rule.inc_type_mask and not (grp.type_mask & rule.inc_type_mask):
        return False

    # 4. Intersect with include_attributes (if non-empty)
    if rule.inc_attrs and not (grp.attr_tokens & rule.inc_attrs):
        return False

    return True


def _resolve_live_checklist_path(checklist_path: Optional[Path | str] = None) -> Path:
    if checklist_path is not None:
        return Path(checklist_path)
    if _cfg.CHECKLIST_PATH != _ORIG_CFG_CHECKLIST_PATH and Path(_cfg.CHECKLIST_PATH).exists():
        return Path(_cfg.CHECKLIST_PATH)
    live_base = get_live_base_dir()
    candidates = (
        live_base / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv",
        live_base / "Checklists" / "Master_Checklist.csv",
        live_base / "Data" / "Master_Checklist.csv",
    )
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def _get_or_build_file_index(checklist_path: Optional[Path | str] = None) -> _CompiledChecklistIndex:
    path = _resolve_live_checklist_path(checklist_path)
    if not path.exists() or not path.is_file():
        return _CompiledChecklistIndex(pd.DataFrame())
    st = path.stat()
    key = (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    with _INDEX_CACHE_LOCK:
        cached = _FILE_INDEX_CACHE.get(key)
        if cached is not None:
            _FILE_INDEX_CACHE.move_to_end(key)
            return cached

    # Fast minimal-column CSV load
    use_cols_set = {"Set", "Subset", "Subset_Parallel", "Parallel", "Attributes", "Print Run", "Print_Run"}
    df = pd.read_csv(
        path,
        dtype=str,
        keep_default_na=False,
        usecols=lambda c: c in use_cols_set,
    )
    idx_obj = _CompiledChecklistIndex(df)
    with _INDEX_CACHE_LOCK:
        stale = [k for k in _FILE_INDEX_CACHE if k[0] == key[0] and k != key]
        for sk_old in stale:
            _FILE_INDEX_CACHE.pop(sk_old, None)
        _FILE_INDEX_CACHE[key] = idx_obj
        _FILE_INDEX_CACHE.move_to_end(key)
        while len(_FILE_INDEX_CACHE) > 2:
            _FILE_INDEX_CACHE.popitem(last=False)
    return idx_obj


def _get_or_build_df_index(df: pd.DataFrame) -> _CompiledChecklistIndex:
    if df is None or df.empty:
        return _CompiledChecklistIndex(pd.DataFrame())
    n = len(df)
    if n < 1500:
        return _CompiledChecklistIndex(df)
    step = max(1, n // 64)
    sample_cols = [c for c in ("Set", "Subset", "Subset_Parallel", "Parallel", "Attributes", "Print Run") if c in df.columns]
    sample_df = df[sample_cols].iloc[::step] if sample_cols else df.iloc[::step]
    fp_hash = int(pd.util.hash_pandas_object(sample_df, index=True).sum())
    key = (n, tuple(df.columns), fp_hash)
    with _INDEX_CACHE_LOCK:
        cached = _DF_INDEX_CACHE.get(key)
        if cached is not None:
            _DF_INDEX_CACHE.move_to_end(key)
            return cached
    idx_obj = _CompiledChecklistIndex(df)
    with _INDEX_CACHE_LOCK:
        _DF_INDEX_CACHE[key] = idx_obj
        _DF_INDEX_CACHE.move_to_end(key)
        while len(_DF_INDEX_CACHE) > 4:
            _DF_INDEX_CACHE.popitem(last=False)
    return idx_obj


def is_set_allowed_by_scope(
    set_name: str,
    scope_filters: Any = None,
    locked_set: Optional[str] = None,
    **_extra_kwargs: Any,
) -> bool:
    """Returns True if `set_name` is permitted by `scope_filters` (or True when unscoped)."""
    norm_rules = normalize_scope_filters(scope_filters=scope_filters, locked_set=locked_set)
    if not norm_rules:
        return True
    sk = canonical_set_key(set_name)
    if not sk:
        return False
    allowed_keys = {canonical_set_key(r["set"]) for r in norm_rules}
    return sk in allowed_keys


def _is_subset_allowed_by_compiled_rule(
    rule: _CompiledSetRule,
    set_name: str,
    subset_name: Optional[str],
    *,
    parallel: str = "",
    attributes: str = "",
    print_run: str = "",
    known_insert_roots: Optional[set[str]] = None,
) -> bool:
    if subset_name is None or rule.is_all:
        return True

    sub_clean = _normalize_set_str(subset_name) or "Base"
    par_clean = _normalize_set_str(parallel)
    if par_clean.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
        par_clean = ""

    # Ultra-fast O(1) frozenset short-circuit when no card_type/attribute/exclude filters are active
    if (
        not par_clean
        and not rule.exc_type_mask
        and not rule.inc_type_mask
        and not rule.exc_attrs
        and not rule.inc_attrs
        and not rule.exc_sub_canons
        and not rule.exc_par_canons
        and not rule.exc_sub_kws
        and not rule.exc_par_kws
        and not rule.inc_sub_kws
        and not rule.inc_par_kws
    ):
        eff_canon_fast = _fast_canonical_subset_key(sub_clean, set_name, rule.set_key)
        if eff_canon_fast in rule.inc_sub_canons:
            return True

    root_sub, par_qual, is_base_root = decompose_checklist_subset_and_parallel(
        sub_clean, par_clean, known_insert_roots=known_insert_roots
    )
    c_types = frozenset(
        classify_checklist_row_card_types(
            sub_clean, attributes, print_run, par_clean, known_insert_roots=known_insert_roots
        )
    )
    eff_sub_str = (par_clean if is_base_root else f"{root_sub} - {par_clean}") if par_clean else sub_clean
    grp = _IndexedGroupEntry(
        set_name=_normalize_set_str(set_name),
        set_key=rule.set_key,
        raw_subset=sub_clean,
        raw_parallel=par_clean,
        root_subset=root_sub,
        par_qual=par_qual,
        eff_sub_canon=_fast_canonical_subset_key(eff_sub_str, set_name, rule.set_key),
        root_sub_canon=_fast_canonical_subset_key(root_sub, set_name, rule.set_key),
        par_canon=_fast_canonical_subset_key(par_qual, set_name, rule.set_key) if par_qual else "",
        sub_par_lower=f"{sub_clean} {par_clean}".strip().lower(),
        par_lower=(par_qual or (sub_clean if "Parallel" in c_types else "")).strip().lower(),
        type_mask=_types_to_bitmask(c_types),
        card_types=c_types,
        attr_tokens=_extract_attr_tokens(attributes),
        row_count=1,
        row_indices=np.empty(0, dtype=np.int64),
    )
    if _match_group_against_rule(grp, rule):
        return True
    if looks_like_truncated_filename_subset(sub_clean):
        dk = _fast_canonical_subset_key(sub_clean, set_name, rule.set_key)
        if len(dk) >= 12:
            if any(c.startswith(dk) for c in rule.exc_sub_canons):
                return False
            if any(c.startswith(dk) for c in (rule.inc_sub_canons | rule.inc_par_canons)):
                return True
    return False


def is_set_subset_allowed_by_scope(
    set_name: str,
    subset_name: Optional[str] = None,
    scope_filters: Any = None,
    *,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    parallel: str = "",
    attributes: str = "",
    print_run: str = "",
    known_insert_roots: Optional[set[str]] = None,
    **_extra_kwargs: Any,
) -> bool:
    """
    Fast check used during Reference_Library / DINOv2 lazy indexing and parallel candidate filtering.
    When `subset_name is None`, checks set-level membership only.
    """
    norm_rules = (
        scope_filters
        if (
            isinstance(scope_filters, list)
            and scope_filters
            and isinstance(scope_filters[0], dict)
            and "include_subsets" in scope_filters[0]
            and "mode" in scope_filters[0]
        )
        else normalize_scope_filters(scope_filters=scope_filters, locked_set=locked_set, locked_subset=locked_subset)
    )
    if not norm_rules:
        return True

    sk = _fast_canonical_set_key(set_name)
    if not sk:
        return False

    rules_map = _compile_rules_map(norm_rules)
    rule = rules_map.get(sk)
    if rule is None:
        return False
    return _is_subset_allowed_by_compiled_rule(
        rule,
        set_name,
        subset_name,
        parallel=parallel,
        attributes=attributes,
        print_run=print_run,
        known_insert_roots=known_insert_roots,
    )


# ==============================================================================
# TRUNCATED `[Subset]` FILENAME MATCHING (Set Library refs) + HARD-LOCKED SCOPE ESCAPE GATE
# ==============================================================================
FILENAME_SUBSET_TRUNC_LEN = 42  # mirrors `Core.config.build_card_image_stem` sub_part[:42]
SCOPE_ESCAPE_MIN_OCR = 225
SCOPE_ESCAPE_MIN_VIS_SIM = 0.90


def _sanitize_subset_for_filename(val: Any) -> str:
    s = strip_accents(str(val or "")).strip()
    s = re.sub(r"[\\/:*?\"<>|\[\]]+", "_", s)
    s = re.sub(r"\s+", "_", s)
    return re.sub(r"_+", "_", s).strip("_")


def looks_like_truncated_filename_subset(subset_name: Any) -> bool:
    """True when a disk-parsed `[Subset]` is long enough to have been cut by the 42-char filename cap."""
    return len(_sanitize_subset_for_filename(subset_name)) >= FILENAME_SUBSET_TRUNC_LEN - 4


def truncate_subset_like_filename(subset_name: Any) -> str:
    return _sanitize_subset_for_filename(subset_name or "Base")[:FILENAME_SUBSET_TRUNC_LEN].rstrip("_") or "Base"


def subset_matches_truncated_prefix(disk_subset: Any, full_subset: Any, set_name: str = "") -> bool:
    """
    Prefix-tolerant `[Subset]` equality between a (possibly truncated) disk filename subset and a
    full `Master_Checklist.csv` subset (e.g. `1991 Topps Baseball 35th Anniversary (Seri` vs
    `1991 Topps Baseball 35th Anniversary (Series One)`).
    """
    d_raw = str(disk_subset or "").strip()
    f_raw = str(full_subset or "").strip()
    if not d_raw or not f_raw:
        return False
    dk = canonical_subset_key(d_raw, set_name)
    fk = canonical_subset_key(f_raw, set_name)
    if dk == fk:
        return True
    if not looks_like_truncated_filename_subset(d_raw):
        return False
    if truncate_subset_like_filename(f_raw).lower() == _sanitize_subset_for_filename(d_raw).lower():
        return True
    return len(dk) >= 12 and fk.startswith(dk)


def should_allow_outside_scope_escape(
    has_explicit_scope: bool,
    *,
    foreign_cmp_exact: bool = False,
    ocr_score: Any = 0,
    id_vis_sim: Any = 0.0,
) -> bool:
    """
    Hard-locked explicit Set Scope gate: with explicit scope rules (not `unscoped_auto`), a card may
    ONLY escape to `outside_scope_filter` on an exact foreign CMP code OR (OCR >= 225 AND vis >= 0.90).
    Unscoped batches never need the escape (always True).
    """
    if not has_explicit_scope:
        return True
    if foreign_cmp_exact:
        return True
    try:
        o = float(ocr_score or 0)
        v = float(id_vis_sim or 0.0)
    except Exception:
        return False
    return o >= SCOPE_ESCAPE_MIN_OCR and v >= SCOPE_ESCAPE_MIN_VIS_SIM


def compile_scoped_checklist(
    df: pd.DataFrame,
    scope_filters: Any = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    parallels_map: Optional[dict] = None,
    print_run_map: Optional[dict] = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """
    Compiles a scoped checklist DataFrame across the union of per-set rules with zero cross-set leakage.

    Returns `(filtered_df, meta)` where `meta` contains:
      - `is_scoped: bool`
      - `normalized_filters: list[dict]`
      - `allowed_sets: list[str]`
      - `total_rows: int`
      - `scoped_rows: int`
      - `per_set_counts: dict[str, int]`
      - `elapsed_ms: float`
      - `scoped_parallels_map: dict` (populated when `parallels_map` is provided)
    """
    t0 = time.perf_counter()
    norm_rules = normalize_scope_filters(
        scope_filters=scope_filters, locked_set=locked_set, locked_subset=locked_subset
    )
    if df is None:
        empty_df = pd.DataFrame()
        return empty_df, {
            "is_scoped": bool(norm_rules),
            "normalized_filters": norm_rules,
            "allowed_sets": [r["set"] for r in norm_rules],
            "total_rows": 0,
            "scoped_rows": 0,
            "per_set_counts": {},
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "scoped_parallels_map": {},
        }

    total_rows = int(len(df))
    if not norm_rules:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return df, {
            "is_scoped": False,
            "normalized_filters": [],
            "allowed_sets": [],
            "total_rows": total_rows,
            "scoped_rows": total_rows,
            "per_set_counts": {},
            "elapsed_ms": elapsed_ms,
            "scoped_parallels_map": dict(parallels_map) if isinstance(parallels_map, dict) else {},
        }

    rules_map = _compile_rules_map(norm_rules)

    # Special support when `df` is a deduplicated `root_df` accompanied by `parallels_map`
    if isinstance(parallels_map, dict) and parallels_map and not df.empty:
        pr_lookup = print_run_map or {}
        kept_indices: list[int] = []
        updated_subsets: dict[int, str] = {}
        scoped_pmap: dict[Any, list[str]] = {}
        per_set_counts: dict[str, int] = {r["set"]: 0 for r in norm_rules}

        # Vectorized `.isin(frozenset)` pre-filter on `Set` eliminates out-of-scope sets in C speed
        allowed_set_keys = frozenset(rules_map.keys())
        if "Set" in df.columns:
            set_series = df["Set"].astype(str)
            unique_sets = set_series.unique()
            matching_raw_sets = frozenset(
                s_u for s_u in unique_sets if _fast_canonical_set_key(_normalize_set_str(s_u)) in allowed_set_keys
            )
            set_mask = set_series.isin(matching_raw_sets).to_numpy()
            cand_positions = np.flatnonzero(set_mask)
        else:
            cand_positions = np.arange(len(df), dtype=np.int64)

        if cand_positions.size > 0:
            sub_df = df.iloc[cand_positions]
            s_vals = sub_df["Set"].astype(str).tolist() if "Set" in sub_df.columns else [""] * len(sub_df)
            cn_vals = sub_df["Card Number"].astype(str).tolist() if "Card Number" in sub_df.columns else [""] * len(sub_df)
            ncn_vals = sub_df["norm_cnum"].astype(str).tolist() if "norm_cnum" in sub_df.columns else [None] * len(sub_df)
            plr_vals = sub_df["Player"].astype(str).tolist() if "Player" in sub_df.columns else [""] * len(sub_df)
            nplr_vals = sub_df["norm_player"].astype(str).tolist() if "norm_player" in sub_df.columns else [None] * len(sub_df)
            attr_vals = sub_df["Attributes"].astype(str).tolist() if "Attributes" in sub_df.columns else [""] * len(sub_df)
            sub_vals = sub_df["Subset"].astype(str).tolist() if "Subset" in sub_df.columns else ["Base"] * len(sub_df)
            pr_vals = sub_df["Print Run"].astype(str).tolist() if "Print Run" in sub_df.columns else [""] * len(sub_df)

            decision_memo: dict[tuple[str, str, str, str], bool] = {}

            for orig_pos_np, s_raw, cn_raw, ncn_raw, plr_raw, nplr_raw, attr_raw, cur_sub_raw, pr_raw in zip(
                cand_positions, s_vals, cn_vals, ncn_vals, plr_vals, nplr_vals, attr_vals, sub_vals, pr_vals
            ):
                row_pos = int(orig_pos_np)
                s_val = _normalize_set_str(s_raw)
                sk = _fast_canonical_set_key(s_val)
                rule = rules_map.get(sk)
                if rule is None:
                    continue
                cn_val = cn_raw.strip()
                n_cn = str(ncn_raw) if ncn_raw else norm(cn_val)
                plr_val = plr_raw.strip()
                n_plr = str(nplr_raw) if nplr_raw else norm(plr_val)
                attr_val = attr_raw.strip()
                cur_sub = cur_sub_raw or "Base"
                pk_norm = (s_val, n_cn, n_plr)
                pk_raw = (s_val, cn_val, plr_val)
                cand_subs = parallels_map.get(pk_norm) or parallels_map.get(pk_raw) or [cur_sub]

                if rule.is_all:
                    allowed_subs = list(cand_subs)
                else:
                    allowed_subs = []
                    for sub_c in cand_subs:
                        pr_c = (
                            pr_lookup.get((s_val, sub_c, n_cn))
                            or pr_lookup.get((s_val, sub_c, cn_val))
                            or (pr_raw if sub_c == cur_sub else "")
                        )
                        pr_flag = "1" if (pr_c and any(ch.isdigit() and ch != "0" for ch in str(pr_c))) else ""
                        m_key = (sk, sub_c, attr_val, pr_flag)
                        ok_sub = decision_memo.get(m_key)
                        if ok_sub is None:
                            ok_sub = _is_subset_allowed_by_compiled_rule(
                                rule, s_val, sub_c, attributes=attr_val, print_run=pr_c
                            )
                            decision_memo[m_key] = ok_sub
                        if ok_sub:
                            allowed_subs.append(sub_c)

                if allowed_subs:
                    kept_indices.append(row_pos)
                    scoped_pmap[pk_norm] = allowed_subs
                    if pk_raw != pk_norm:
                        scoped_pmap[pk_raw] = allowed_subs
                    if cur_sub not in allowed_subs:
                        updated_subsets[row_pos] = allowed_subs[0]
                    per_set_counts[rule.set_name] = per_set_counts.get(rule.set_name, 0) + 1

        if kept_indices:
            out_df = df.iloc[kept_indices].copy()
            if updated_subsets and "Subset" in out_df.columns:
                new_sub_vals = [
                    updated_subsets.get(orig_pos, cur_s)
                    for orig_pos, cur_s in zip(kept_indices, out_df["Subset"])
                ]
                out_df["Subset"] = new_sub_vals
            out_df.reset_index(drop=True, inplace=True)
        else:
            out_df = df.iloc[0:0].copy()

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return out_df, {
            "is_scoped": True,
            "normalized_filters": norm_rules,
            "allowed_sets": [r["set"] for r in norm_rules],
            "total_rows": total_rows,
            "scoped_rows": int(len(out_df)),
            "per_set_counts": per_set_counts,
            "elapsed_ms": elapsed_ms,
            "scoped_parallels_map": scoped_pmap,
        }

    # Standard row-accurate vectorized checklist filtering via pre-indexed groups
    idx_obj = _get_or_build_df_index(df)
    matched_arrays: list[np.ndarray] = []
    per_set_counts = {r["set"]: 0 for r in norm_rules}

    for sk, rule in rules_map.items():
        grp_list = idx_obj.groups_by_set_key.get(sk, [])
        set_cnt = 0
        for grp in grp_list:
            if _match_group_against_rule(grp, rule):
                matched_arrays.append(grp.row_indices)
                set_cnt += grp.row_count
        per_set_counts[rule.set_name] = set_cnt

    if matched_arrays:
        all_idx = np.concatenate(matched_arrays) if len(matched_arrays) > 1 else matched_arrays[0]
        if len(matched_arrays) > 1:
            all_idx = np.sort(all_idx)
        filtered_df = df.iloc[all_idx].copy().reset_index(drop=True)
    else:
        filtered_df = df.iloc[0:0].copy()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return filtered_df, {
        "is_scoped": True,
        "normalized_filters": norm_rules,
        "allowed_sets": [r["set"] for r in norm_rules],
        "total_rows": total_rows,
        "scoped_rows": int(len(filtered_df)),
        "per_set_counts": per_set_counts,
        "elapsed_ms": elapsed_ms,
        "scoped_parallels_map": {},
    }


def preview_scope_filter_counts(
    scope_filters: Any = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    df: Optional[pd.DataFrame] = None,
    checklist_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Evaluates `scope_filters` against the cached pre-parsed checklist index in <5ms (well under 50ms
    even on 1,000,000+ rows).
    """
    t0 = time.perf_counter()
    idx_obj = _get_or_build_df_index(df) if df is not None else _get_or_build_file_index(checklist_path)
    norm_rules = normalize_scope_filters(
        scope_filters=scope_filters, locked_set=locked_set, locked_subset=locked_subset
    )

    total_rows = idx_obj.total_rows
    if not norm_rules:
        per_set_all: dict[str, int] = {}
        cf_to_disp: dict[str, str] = {}
        for sk, grps in idx_obj.groups_by_set_key.items():
            if sk not in idx_obj.set_display_by_key:
                continue
            disp = idx_obj.set_display_by_key[sk]
            cf = disp.strip().casefold()
            cnt = sum(g.row_count for g in grps)
            if cf in cf_to_disp:
                canon_d = cf_to_disp[cf]
                per_set_all[canon_d] = per_set_all.get(canon_d, 0) + cnt
            else:
                cf_to_disp[cf] = disp
                per_set_all[disp] = cnt
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "ok": True,
            "success": True,
            "total_rows": total_rows,
            "scoped_rows": total_rows,
            "per_set_counts": per_set_all,
            "elapsed_ms": elapsed_ms,
            "normalized_filters": [],
        }

    rules_map = _compile_rules_map(norm_rules)
    per_set_counts: dict[str, int] = {}
    cf_rule_to_disp: dict[str, str] = {}
    scoped_rows = 0

    for sk, rule in rules_map.items():
        set_cnt = 0
        for grp in idx_obj.groups_by_set_key.get(sk, []):
            if _match_group_against_rule(grp, rule):
                set_cnt += grp.row_count
        disp_nm = idx_obj.set_display_by_key.get(sk) or rule.set_name
        cf_nm = disp_nm.strip().casefold()
        if cf_nm in cf_rule_to_disp:
            target_nm = cf_rule_to_disp[cf_nm]
            per_set_counts[target_nm] = per_set_counts.get(target_nm, 0) + set_cnt
        else:
            cf_rule_to_disp[cf_nm] = disp_nm
            per_set_counts[disp_nm] = set_cnt
        scoped_rows += set_cnt

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": True,
        "success": True,
        "total_rows": total_rows,
        "scoped_rows": scoped_rows,
        "per_set_counts": per_set_counts,
        "elapsed_ms": elapsed_ms,
        "normalized_filters": norm_rules,
    }


def get_scope_filter_options(
    set_name: str = "",
    df: Optional[pd.DataFrame] = None,
    checklist_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Returns distinct `subsets` (inserts/roots), `parallels`, `card_types`, and `attributes`
    for `set_name` from `Master_Checklist.csv` (or all distinct sets if `set_name` is omitted).
    """
    idx_obj = _get_or_build_df_index(df) if df is not None else _get_or_build_file_index(checklist_path)
    clean_set = _normalize_set_str(set_name)
    if not clean_set or clean_set.lower() in _IGNORE_SET_SENTINELS:
        return {
            "ok": True,
            "success": True,
            "set": "",
            "sets": idx_obj.all_sets_sorted,
            "total_rows": idx_obj.total_rows,
            "subsets": [],
            "parallels": [],
            "card_types": list(VALID_CARD_TYPES),
            "attributes": [],
        }

    sk = canonical_set_key(clean_set)
    grps = idx_obj.groups_by_set_key.get(sk, [])
    resolved_set = idx_obj.set_display_by_key.get(sk, clean_set)

    subsets_set: set[str] = set()
    parallels_set: set[str] = set()
    card_types_present: set[str] = set()
    attrs_set: set[str] = set()
    set_rows = 0

    for g in grps:
        set_rows += g.row_count
        if g.root_subset:
            subsets_set.add(g.root_subset)
        if "Insert" in g.card_types and not g.par_qual:
            subsets_set.add(g.raw_subset)
        if g.par_qual:
            parallels_set.add(g.par_qual)
        elif "Parallel" in g.card_types:
            parallels_set.add(g.raw_subset)
        card_types_present.update(g.card_types)
        attrs_set.update(g.attr_tokens)

    ordered_subsets = sorted(subsets_set, key=lambda x: (0 if x == "Base" else 1, x.lower()))
    ordered_parallels = sorted(parallels_set, key=lambda x: x.lower())
    ordered_types = [t for t in VALID_CARD_TYPES if t in card_types_present]
    ordered_attrs = sorted(attrs_set)

    return {
        "ok": True,
        "success": True,
        "set": resolved_set,
        "sets": idx_obj.all_sets_sorted,
        "total_rows": set_rows,
        "subsets": ordered_subsets,
        "parallels": ordered_parallels,
        "card_types": ordered_types,
        "attributes": ordered_attrs,
    }


# ==============================================================================
# PRESET PERSISTENCE (`<LIVE_BASE_DIR>/Data/scope_filter_presets.json`)
# ==============================================================================
def get_scope_filter_presets_path() -> Path:
    return _cfg.resolve_sandbox_write_path(get_live_base_dir() / "Data" / "scope_filter_presets.json")


def _slugify_preset_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", strip_accents(str(name or "")).lower()).strip("-")
    return slug or f"preset-{int(time.time() * 1000)}"


def list_scope_filter_presets(presets_path: Optional[Path | str] = None) -> list[dict[str, Any]]:
    path = Path(presets_path) if presets_path is not None else get_scope_filter_presets_path()
    with _PRESET_LOCK:
        if not path.exists() or not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and isinstance(raw.get("presets"), list):
                items = raw["presets"]
            elif isinstance(raw, list):
                items = raw
            else:
                items = []
            out: list[dict[str, Any]] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or it.get("id") or "").strip()
                if not name:
                    continue
                pid = str(it.get("id") or _slugify_preset_id(name)).strip()
                filters = normalize_scope_filters(
                    it.get("scope_filters") or it.get("scopeFilters") or it.get("filters") or []
                )
                out.append(
                    {
                        "id": pid,
                        "name": name,
                        "description": str(it.get("description") or "").strip(),
                        "scope_filters": filters,
                        "updated_at": str(it.get("updated_at") or ""),
                    }
                )
            return out
        except Exception:
            return []


def save_scope_filter_preset(
    name: str,
    scope_filters: Any,
    *,
    preset_id: Optional[str] = None,
    description: str = "",
    presets_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    clean_name = str(name or preset_id or "").strip()
    if not clean_name:
        raise ValueError("Preset 'name' is required.")
    pid = str(preset_id or _slugify_preset_id(clean_name)).strip()
    norm_filters = normalize_scope_filters(scope_filters)
    now_iso = datetime.now().isoformat(timespec="seconds")

    path = Path(presets_path) if presets_path is not None else get_scope_filter_presets_path()
    with _PRESET_LOCK:
        existing = list_scope_filter_presets(presets_path=path)
        new_entry = {
            "id": pid,
            "name": clean_name,
            "description": str(description or "").strip(),
            "scope_filters": norm_filters,
            "updated_at": now_iso,
        }
        updated_list: list[dict[str, Any]] = []
        replaced = False
        for item in existing:
            if item["id"].lower() == pid.lower() or item["name"].lower() == clean_name.lower():
                if not replaced:
                    updated_list.append(new_entry)
                    replaced = True
            else:
                updated_list.append(item)
        if not replaced:
            updated_list.append(new_entry)

        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            path,
            json.dumps({"schema_version": 1, "presets": updated_list}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    return new_entry


def delete_scope_filter_preset(
    identifier: str,
    *,
    presets_path: Optional[Path | str] = None,
) -> bool:
    ident = str(identifier or "").strip()
    if not ident:
        return False
    ident_low = ident.lower()
    ident_slug = _slugify_preset_id(ident).lower()

    path = Path(presets_path) if presets_path is not None else get_scope_filter_presets_path()
    with _PRESET_LOCK:
        existing = list_scope_filter_presets(presets_path=path)
        kept = [
            it
            for it in existing
            if it["id"].lower() not in (ident_low, ident_slug) and it["name"].lower() != ident_low
        ]
        deleted = len(kept) < len(existing)
        if deleted:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                path,
                json.dumps({"schema_version": 1, "presets": kept}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
    return deleted


# ==============================================================================
# HTTP DELEGATION HANDLER (`/api/scope-filters/...`)
# ==============================================================================
def _first_query_param(query_params: Optional[dict], *keys: str) -> str:
    if not isinstance(query_params, dict):
        return ""
    for k in keys:
        val = query_params.get(k)
        if isinstance(val, (list, tuple)):
            if val and str(val[0]).strip():
                return str(val[0]).strip()
        elif val is not None and str(val).strip():
            return str(val).strip()
    return ""


def handle_scope_filter_http_request(
    method: str,
    route: str,
    query_params: Optional[dict] = None,
    payload: Optional[dict] = None,
) -> Optional[tuple[int, dict[str, Any]]]:
    """
    Unified HTTP handler for `/api/scope-filters/*` delegated from `launch_tabulas_hub.py`.
    Returns `(status_code, response_dict)` when `route` matches `/api/scope-filters*`, else `None`.
    """
    raw_route = str(route or "")
    if "?" in raw_route:
        parsed_u = urlparse(raw_route)
        clean_route = unquote(parsed_u.path).rstrip("/") or "/"
        if not query_params:
            query_params = parse_qs(parsed_u.query)
    else:
        clean_route = unquote(raw_route).rstrip("/") or "/"

    if not clean_route.startswith("/api/scope-filters"):
        return None

    m_up = str(method or "GET").strip().upper()
    if isinstance(payload, list):
        body: dict[str, Any] = {"scope_filters": payload}
    elif isinstance(payload, dict):
        body = payload
    else:
        body = {}

    try:
        # 1. GET /api/scope-filters/options?set=<name>
        if clean_route == "/api/scope-filters/options":
            set_q = _first_query_param(query_params, "set", "set_name", "setName") or str(
                body.get("set") or body.get("set_name") or body.get("setName") or ""
            ).strip()
            return 200, get_scope_filter_options(set_name=set_q)

        # 2. POST (or GET) /api/scope-filters/preview-count
        if clean_route == "/api/scope-filters/preview-count":
            sf_arg = (
                body.get("scope_filters")
                if "scope_filters" in body
                else (body.get("scopeFilters") if "scopeFilters" in body else body.get("filters"))
            )
            if sf_arg is None and query_params:
                sf_q = _first_query_param(query_params, "scope_filters", "scopeFilters")
                if sf_q:
                    sf_arg = sf_q
            l_set = body.get("locked_set") or body.get("lockedSet") or _first_query_param(query_params, "locked_set", "lockedSet")
            l_sub = body.get("locked_subset") or body.get("lockedSubset") or _first_query_param(query_params, "locked_subset", "lockedSubset")
            return 200, preview_scope_filter_counts(
                scope_filters=sf_arg,
                locked_set=l_set,
                locked_subset=l_sub,
            )

        # 3. Presets CRUD
        if clean_route == "/api/scope-filters/presets":
            if m_up == "GET":
                presets = list_scope_filter_presets()
                return 200, {"ok": True, "success": True, "presets": presets}

            if m_up in ("POST", "PUT"):
                action = str(body.get("action") or "").strip().lower()
                if action == "delete":
                    ident = str(body.get("id") or body.get("name") or "").strip()
                    if not ident:
                        return 400, {"ok": False, "success": False, "error": "Preset 'id' or 'name' required to delete."}
                    deleted = delete_scope_filter_preset(ident)
                    return 200, {"ok": True, "success": True, "deleted": deleted, "presets": list_scope_filter_presets()}

                p_name = str(body.get("name") or body.get("preset_name") or body.get("id") or "").strip()
                if not p_name:
                    return 400, {"ok": False, "success": False, "error": "Preset 'name' is required."}
                p_id = str(body.get("id") or "").strip() or None
                p_desc = str(body.get("description") or "").strip()
                sf_val = (
                    body.get("scope_filters")
                    if "scope_filters" in body
                    else (body.get("scopeFilters") if "scopeFilters" in body else body.get("filters", []))
                )
                saved = save_scope_filter_preset(
                    name=p_name,
                    scope_filters=sf_val,
                    preset_id=p_id,
                    description=p_desc,
                )
                return 200, {"ok": True, "success": True, "preset": saved, "presets": list_scope_filter_presets()}

            if m_up == "DELETE":
                ident = (
                    _first_query_param(query_params, "id", "name", "preset")
                    or str(body.get("id") or body.get("name") or "").strip()
                )
                if not ident:
                    return 400, {"ok": False, "success": False, "error": "Preset 'id' or 'name' required to delete."}
                deleted = delete_scope_filter_preset(ident)
                return 200, {"ok": True, "success": True, "deleted": deleted, "presets": list_scope_filter_presets()}

        if clean_route == "/api/scope-filters/presets/delete" and m_up in ("POST", "DELETE"):
            ident = (
                str(body.get("id") or body.get("name") or body.get("preset") or "").strip()
                or _first_query_param(query_params, "id", "name", "preset")
            )
            if not ident:
                return 400, {"ok": False, "success": False, "error": "Preset 'id' or 'name' required to delete."}
            deleted = delete_scope_filter_preset(ident)
            return 200, {"ok": True, "success": True, "deleted": deleted, "presets": list_scope_filter_presets()}

        if clean_route.startswith("/api/scope-filters/presets/") and m_up == "DELETE":
            tail_ident = clean_route[len("/api/scope-filters/presets/") :].strip("/")
            if tail_ident:
                deleted = delete_scope_filter_preset(tail_ident)
                return 200, {"ok": True, "success": True, "deleted": deleted, "presets": list_scope_filter_presets()}

        return 404, {"ok": False, "success": False, "error": f"Unknown scope-filters route: {m_up} {clean_route}"}
    except Exception as exc:
        return 500, {"ok": False, "success": False, "error": str(exc)}


_UNSCOPED_ROOT_INDEX_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
_UNSCOPED_PLACEHOLDER_NORMS: frozenset[str] = frozenset(
    {
        "",
        "UNKNOWN",
        "UNKNOWNPLAYER",
        "TBD",
        "TBA",
        "NA",
        "N/A",
        "NONE",
        "NULL",
        "BLANK",
        "EMPTY",
        "NOPLAYER",
    }
)
_UNSCOPED_SPORT_PRIORITY: dict[str, int] = {
    "Baseball": 0,
    "Basketball": 1,
    "Football": 2,
    "Hockey": 3,
    "Soccer": 4,
    "Racing": 5,
}
_UNSCOPED_LEADING_YEAR_RE = re.compile(r"^\s*((?:19|20)\d{2})\b")
_UNSCOPED_ALPHA_TOKEN_RE = re.compile(r"[A-Z0-9]{3,}")


def _infer_unscoped_set_sport(set_name: str) -> Optional[str]:
    u = str(set_name or "").upper()
    if any(k in u for k in ("BASEBALL", "BOWMAN", "SERIES 1", "SERIES 2", "UPDATE SERIES", "ALLEN & GINTER", "ALLEN AND GINTER", "STADIUM CLUB", "HERITAGE")):
        if not any(k in u for k in ("BASKETBALL", "FOOTBALL", "HOCKEY", "SOCCER", "FORMULA 1", "F1", "UFC", "WRESTLING")):
            return "Baseball"
    if any(k in u for k in ("BASKETBALL", "HOOPS", "NBA")):
        return "Basketball"
    if any(k in u for k in ("FOOTBALL", "NFL", "GRIDIRON")):
        return "Football"
    if any(k in u for k in ("HOCKEY", "NHL", "UPPER DECK SERIES", "O-PEE-CHEE")):
        return "Hockey"
    if any(k in u for k in ("SOCCER", "UEFA", "PREMIER LEAGUE", "MLS", "FIFA", "BUNDESLIGA", "LALIGA")):
        return "Soccer"
    if any(k in u for k in ("FORMULA 1", "F1", "NASCAR", "RACING")):
        return "Racing"
    return None


def _is_placeholder_player_fast(raw_player: str, n_plr: str) -> bool:
    if not n_plr or n_plr in _UNSCOPED_PLACEHOLDER_NORMS:
        return True
    if "/" in raw_player:
        parts = [norm(p) for p in raw_player.split("/") if p.strip()]
        if not parts or all(p in _UNSCOPED_PLACEHOLDER_NORMS for p in parts):
            return True
    return False


def lookup_cached_unscoped_index(df: Optional[pd.DataFrame]) -> Optional[dict[str, Any]]:
    """Fast O(1) lookup for a pre-built unscoped checklist index associated with `df`."""
    if df is None or getattr(df, "empty", True):
        return None
    attrs_key = getattr(df, "attrs", {}).get("_unscoped_index_key")
    with _INDEX_CACHE_LOCK:
        if attrs_key is not None and attrs_key in _UNSCOPED_ROOT_INDEX_CACHE:
            _UNSCOPED_ROOT_INDEX_CACHE.move_to_end(attrs_key)
            return _UNSCOPED_ROOT_INDEX_CACHE[attrs_key]
        direct_prefix = (id(df), int(len(df)))
        for k, val in _UNSCOPED_ROOT_INDEX_CACHE.items():
            if len(k) >= 2 and k[0] == direct_prefix[0] and k[1] == direct_prefix[1]:
                _UNSCOPED_ROOT_INDEX_CACHE.move_to_end(k)
                return val
    return None


def get_or_build_unscoped_checklist_index(
    checklist_df: pd.DataFrame,
    *,
    parallels_map: Optional[dict] = None,
    print_run_map: Optional[dict] = None,
    ordinary_roots: Optional[set[str]] = None,
    checklist_path: Optional[Path | str] = None,
    cmp_code_map: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Pre-builds and caches once per worker process (keyed by `(id(checklist_df), len(checklist_df), mtime_ns)`):
      1. `unscoped_root_checklist_df`: pre-deduplicated canonical root rows (~89k instead of 1.005M parallel rows),
         quarantined-placeholder-free, pre-sorted by Recency/Sport priority.
      2. O(1) dict indexes:
         - `by_cmp_code`: CMP code -> `{set, set_key, subset, row_indices}`
         - `by_exact_card_num`: normalized/exact card number -> `list[int]` root row positions
         - `by_set_and_card_num`: `(set_key, norm_cnum)` & `(Set, norm_cnum)` -> `list[dict]` all parallel rows
         - `by_player_token`: normalized player name / surname / token / 5-gram -> `list[int]` root row positions
    """
    if checklist_df is None or checklist_df.empty:
        empty_df = checklist_df if checklist_df is not None else pd.DataFrame()
        return {
            "unscoped_root_checklist_df": empty_df,
            "parallels_map": dict(parallels_map or {}),
            "print_run_map": dict(print_run_map or {}),
            "ordinary_roots": set(ordinary_roots or {"Base"}),
            "rows_records": [],
            "by_cmp_code": {},
            "by_set_key": {},
            "by_exact_card_num": {},
            "by_set_and_card_num": {},
            "by_player_token": {},
            "by_sport_indices": {},
            "recency_tiers": [("all", empty_df)],
            "recency_tier_indices": {"all": []},
            "build_ms": 0.0,
        }

    existing = lookup_cached_unscoped_index(checklist_df)
    if existing is not None:
        # Refresh dynamic learned CMP codes in <0.1ms if any new CMP codes were learned
        if isinstance(cmp_code_map, dict) and cmp_code_map:
            by_set_k = existing["by_set_key"]
            by_cmp = existing["by_cmp_code"]
            for c_code, c_ent in cmp_code_map.items():
                cc = str(c_code or "").strip().upper()
                if not cc or cc in by_cmp:
                    continue
                s_raw = str(c_ent.get("set") if isinstance(c_ent, dict) else c_ent or "").strip()
                sk = _fast_canonical_set_key(_normalize_set_str(s_raw))
                if sk in by_set_k:
                    by_cmp[cc] = {
                        "set": s_raw,
                        "set_key": sk,
                        "subset": str(c_ent.get("subset") or "") if isinstance(c_ent, dict) else "",
                        "row_indices": by_set_k[sk],
                    }
        return existing

    mtime_ns = 0
    if checklist_path is not None:
        try:
            p_chk = Path(checklist_path)
            if p_chk.exists():
                mtime_ns = int(p_chk.stat().st_mtime_ns)
        except Exception:
            mtime_ns = 0

    cache_key = (id(checklist_df), int(len(checklist_df)), mtime_ns)
    with _INDEX_CACHE_LOCK:
        cached = _UNSCOPED_ROOT_INDEX_CACHE.get(cache_key)
        if cached is not None:
            _UNSCOPED_ROOT_INDEX_CACHE.move_to_end(cache_key)
            return cached

    t0 = time.perf_counter()
    n_total = len(checklist_df)
    cols = checklist_df.columns

    s_list = checklist_df["Set"].astype(str).tolist() if "Set" in cols else [""] * n_total
    sub_list = checklist_df["Subset"].astype(str).tolist() if "Subset" in cols else ["Base"] * n_total
    cn_list = checklist_df["Card Number"].astype(str).tolist() if "Card Number" in cols else (
        checklist_df["Card_Number"].astype(str).tolist() if "Card_Number" in cols else [""] * n_total
    )
    plr_list = checklist_df["Player"].astype(str).tolist() if "Player" in cols else (
        checklist_df["Player_Name"].astype(str).tolist() if "Player_Name" in cols else [""] * n_total
    )
    tm_list = checklist_df["Team"].astype(str).tolist() if "Team" in cols else [""] * n_total
    pr_list = checklist_df["Print Run"].astype(str).tolist() if "Print Run" in cols else (
        checklist_df["Print_Run"].astype(str).tolist() if "Print_Run" in cols else [""] * n_total
    )
    attr_list = checklist_df["Attributes"].astype(str).tolist() if "Attributes" in cols else [""] * n_total

    ncn_list = checklist_df["norm_cnum"].astype(str).tolist() if "norm_cnum" in cols else [norm(v) for v in cn_list]
    nplr_list = checklist_df["norm_player"].astype(str).tolist() if "norm_player" in cols else [norm(v) for v in plr_list]
    ntm_list = checklist_df["norm_team"].astype(str).tolist() if "norm_team" in cols else [norm(v) for v in tm_list]
    has_preparsed_parts = "norm_player_parts" in cols and "norm_player_lasts" in cols and "attr_tags" in cols
    parts_list = checklist_df["norm_player_parts"].tolist() if has_preparsed_parts else None
    lasts_list = checklist_df["norm_player_lasts"].tolist() if has_preparsed_parts else None
    tags_list = checklist_df["attr_tags"].tolist() if has_preparsed_parts else None

    # Pre-compute per-Set metadata once across unique sets (~65-500 sets instead of 1M rows)
    set_meta_map: dict[str, tuple[str, str, int, int, Optional[str], str]] = {}
    for raw_s in set(s_list):
        norm_s = _normalize_set_str(raw_s)
        sk = _fast_canonical_set_key(norm_s)
        m_yr = _UNSCOPED_LEADING_YEAR_RE.match(norm_s)
        yr = int(m_yr.group(1)) if m_yr else 0
        sp = _infer_unscoped_set_sport(norm_s)
        sp_prio = _UNSCOPED_SPORT_PRIORITY.get(sp or "", 9)
        rec_lbl = "2026" if yr >= 2026 else ("2025" if yr == 2025 else ("2024_2020" if 2020 <= yr <= 2024 else "older"))
        set_meta_map[raw_s] = (norm_s, sk, yr, sp_prio, sp, rec_lbl)

    built_pmap: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    if isinstance(parallels_map, dict) and parallels_map:
        for pk, subs_v in parallels_map.items():
            built_pmap[pk] = list(subs_v)

    built_pr_map: dict[tuple[str, str, str], str] = dict(print_run_map) if isinstance(print_run_map, dict) else {}
    by_set_and_card_num: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    seen_parallel_row_keys: set[tuple[str, str, str, str]] = set()
    card_num_subsets: dict[tuple[str, str], list[str]] = defaultdict(list)

    # Deduplicate (norm_s, n_cn, n_plr) -> best canonical root row index & rank
    best_root_for_key: dict[tuple[str, str, str], tuple[int, int, int]] = {}

    for idx_i in range(n_total):
        raw_plr = plr_list[idx_i].strip()
        n_plr = nplr_list[idx_i]
        if _is_placeholder_player_fast(raw_plr, n_plr):
            continue
        raw_s = s_list[idx_i]
        norm_s, sk, _yr, _sp_p, _sp, _rec_l = set_meta_map[raw_s]
        sub_v = sub_list[idx_i].strip() or "Base"
        cn_v = cn_list[idx_i].strip()
        n_cn = ncn_list[idx_i] or norm(cn_v)
        tm_v = tm_list[idx_i].strip()
        pr_v = format_print_run(pr_list[idx_i]) if pr_list[idx_i] else ""
        attr_v = attr_list[idx_i].strip()

        if not isinstance(parallels_map, dict) or not parallels_map:
            k_norm = (norm_s, n_cn, n_plr)
            b_subs = built_pmap[k_norm]
            if sub_v not in b_subs:
                b_subs.append(sub_v)
            k_raw = (norm_s, cn_v, raw_plr)
            if k_raw != k_norm:
                r_subs = built_pmap[k_raw]
                if sub_v not in r_subs:
                    r_subs.append(sub_v)

        cns_bkt = card_num_subsets[(norm_s, n_cn)]
        if sub_v not in cns_bkt:
            cns_bkt.append(sub_v)

        if pr_v:
            built_pr_map.setdefault((norm_s, sub_v, n_cn), pr_v)
            built_pr_map.setdefault((norm_s, sub_v, cn_v), pr_v)

        prow_sig = (sk, n_cn, n_plr, _fast_canonical_subset_key(sub_v, norm_s))
        if prow_sig not in seen_parallel_row_keys:
            seen_parallel_row_keys.add(prow_sig)
            prow_dict = {
                "Set": norm_s,
                "Subset": sub_v,
                "Card Number": cn_v,
                "Player": raw_plr,
                "Team": tm_v,
                "Print Run": pr_v,
                "Attributes": attr_v,
                "norm_cnum": n_cn,
                "norm_player": n_plr,
            }
            by_set_and_card_num[(sk, n_cn)].append(prow_dict)
            if norm_s != sk:
                by_set_and_card_num[(norm_s, n_cn)].append(prow_dict)

        sub_up = sub_v.upper()
        is_base_rank = 0 if (sub_up == "BASE" or sub_up.startswith("BASE ")) else 1
        sub_len = len(sub_v)
        rk_key = (norm_s, n_cn, n_plr)
        prev_best = best_root_for_key.get(rk_key)
        if prev_best is None or (is_base_rank, sub_len) < (prev_best[0], prev_best[1]):
            best_root_for_key[rk_key] = (is_base_rank, sub_len, idx_i)

    built_ord_roots: set[str] = set(ordinary_roots) if ordinary_roots else {"Base"}
    if not ordinary_roots:
        for subs_l in card_num_subsets.values():
            if subs_l:
                built_ord_roots.add(min(subs_l, key=len))

    # Hydrate sibling parallel rows from `built_pmap` when input `checklist_df` was already deduplicated `root_df`
    for (_norm_s, _n_cn, _n_plr), (_br, _sl, root_orig_i) in best_root_for_key.items():
        raw_s = s_list[root_orig_i]
        norm_s, sk, _, _, _, _ = set_meta_map[raw_s]
        cn_v = cn_list[root_orig_i].strip()
        n_cn = ncn_list[root_orig_i] or norm(cn_v)
        raw_plr = plr_list[root_orig_i].strip()
        n_plr = nplr_list[root_orig_i]
        tm_v = tm_list[root_orig_i].strip()
        attr_v = attr_list[root_orig_i].strip()
        all_subs = built_pmap.get((norm_s, n_cn, n_plr)) or built_pmap.get((norm_s, cn_v, raw_plr)) or []
        for sib_sub in all_subs:
            prow_sig = (sk, n_cn, n_plr, _fast_canonical_subset_key(sib_sub, norm_s))
            if prow_sig not in seen_parallel_row_keys:
                seen_parallel_row_keys.add(prow_sig)
                sib_pr = (
                    built_pr_map.get((norm_s, sib_sub, n_cn))
                    or built_pr_map.get((norm_s, sib_sub, cn_v))
                    or ""
                )
                prow_dict = {
                    "Set": norm_s,
                    "Subset": sib_sub,
                    "Card Number": cn_v,
                    "Player": raw_plr,
                    "Team": tm_v,
                    "Print Run": sib_pr,
                    "Attributes": attr_v,
                    "norm_cnum": n_cn,
                    "norm_player": n_plr,
                }
                by_set_and_card_num[(sk, n_cn)].append(prow_dict)
                if norm_s != sk:
                    by_set_and_card_num[(norm_s, n_cn)].append(prow_dict)

    # Sort deduplicated root indices by Recency (newest year first) then Sport priority
    kept_orig_indices = [v[2] for v in best_root_for_key.values()]
    kept_orig_indices.sort(
        key=lambda oi: (
            -set_meta_map[s_list[oi]][2],
            set_meta_map[s_list[oi]][3],
            set_meta_map[s_list[oi]][0],
            oi,
        )
    )

    root_df_out = checklist_df.iloc[kept_orig_indices].reset_index(drop=True)
    if "norm_cnum" not in root_df_out.columns:
        root_df_out = root_df_out.copy()
        root_df_out["norm_cnum"] = [ncn_list[oi] for oi in kept_orig_indices]
    if "norm_player" not in root_df_out.columns:
        if "norm_cnum" in cols:
            root_df_out = root_df_out.copy()
        root_df_out["norm_player"] = [nplr_list[oi] for oi in kept_orig_indices]
    if "norm_team" not in root_df_out.columns:
        root_df_out["norm_team"] = [ntm_list[oi] for oi in kept_orig_indices]

    # Build O(1) dict indexes over `root_df_out` positions `0 .. len(root_df_out) - 1`
    rows_records: list[dict[str, Any]] = []
    by_set_key: dict[str, list[int]] = defaultdict(list)
    by_exact_card_num: dict[str, list[int]] = defaultdict(list)
    by_player_token: dict[str, list[int]] = defaultdict(list)
    by_sport_indices: dict[str, list[int]] = defaultdict(list)
    recency_tier_indices: dict[str, list[int]] = {"2026": [], "2025": [], "2024_2020": [], "older": []}

    for new_pos, oi in enumerate(kept_orig_indices):
        raw_s = s_list[oi]
        norm_s, sk, yr, _sp_p, sp_val, rec_lbl = set_meta_map[raw_s]
        sub_v = sub_list[oi].strip() or "Base"
        cn_v = cn_list[oi].strip()
        n_cn = ncn_list[oi] or norm(cn_v)
        raw_plr = plr_list[oi].strip()
        n_plr = nplr_list[oi]
        tm_v = tm_list[oi].strip()
        n_tm = ntm_list[oi]
        pr_v = pr_list[oi].strip()
        attr_v = attr_list[oi].strip()

        r_tags = tags_list[oi] if tags_list is not None else ()
        r_parts = parts_list[oi] if parts_list is not None else ()
        r_lasts = lasts_list[oi] if lasts_list is not None else ()
        is_multi = ("/" in raw_plr) or ("[" in attr_v) or ("&" in raw_plr)

        rec_dict = {
            "_pos": new_pos,
            "Set": norm_s,
            "Subset": sub_v,
            "Card Number": cn_v,
            "Player": raw_plr,
            "Team": tm_v,
            "Print Run": pr_v,
            "Attributes": attr_v,
            "norm_cnum": n_cn,
            "norm_player": n_plr,
            "norm_team": n_tm,
            "attr_tags": r_tags,
            "norm_player_parts": r_parts,
            "norm_player_lasts": r_lasts,
            "is_multi_player": is_multi,
            "_set_key": sk,
            "_set_year": yr if yr > 0 else None,
            "_set_sport": sp_val,
            "_recency_tier": rec_lbl,
        }
        rows_records.append(rec_dict)

        by_set_key[sk].append(new_pos)
        recency_tier_indices[rec_lbl].append(new_pos)
        if sp_val:
            by_sport_indices[sp_val].append(new_pos)
        else:
            # Ambiguous/multi-sport set participates in all sport buckets
            for sp_k in _UNSCOPED_SPORT_PRIORITY:
                by_sport_indices[sp_k].append(new_pos)

        if n_cn and n_cn != "0":
            by_exact_card_num[n_cn].append(new_pos)
            cn_up_clean = cn_v.lstrip("#").strip().upper()
            if cn_up_clean and cn_up_clean != n_cn:
                by_exact_card_num[cn_up_clean].append(new_pos)

        seen_ptoks: set[str] = set()
        if len(n_plr) >= 3:
            seen_ptoks.add(n_plr)
        clean_plr_up = strip_accents(raw_plr).upper()
        for tok in _UNSCOPED_ALPHA_TOKEN_RE.findall(clean_plr_up):
            if len(tok) >= 3 and tok not in _UNSCOPED_PLACEHOLDER_NORMS:
                seen_ptoks.add(tok)
                if len(tok) >= 5:
                    seen_ptoks.add(tok[:5])
        if len(n_tm) >= 5 and ("TC" in attr_v.upper() or n_plr == n_tm or n_plr.startswith("CHECKLISTTEAMCARD")):
            seen_ptoks.add(n_tm)
            for t_tok in _UNSCOPED_ALPHA_TOKEN_RE.findall(strip_accents(tm_v).upper()):
                if len(t_tok) >= 5:
                    seen_ptoks.add(t_tok)
                    seen_ptoks.add(t_tok[:5])
        for ptok in seen_ptoks:
            by_player_token[ptok].append(new_pos)

    # Build CMP O(1) index from static CMP hints + learned CMP registry
    by_cmp_code: dict[str, dict[str, Any]] = {}
    merged_cmp_sources: dict[str, tuple[str, str]] = {}
    try:
        from Core.cmp_indexer import load_cmp_code_index

        for c_k, c_v in (load_cmp_code_index() or {}).items():
            if isinstance(c_v, dict) and c_v.get("set"):
                merged_cmp_sources[str(c_k).strip().upper()] = (
                    str(c_v.get("set") or "").strip(),
                    str(c_v.get("subset") or "").strip(),
                )
    except Exception:
        pass
    if isinstance(cmp_code_map, dict):
        for c_k, c_v in cmp_code_map.items():
            if isinstance(c_v, dict) and c_v.get("set"):
                merged_cmp_sources[str(c_k).strip().upper()] = (
                    str(c_v.get("set") or "").strip(),
                    str(c_v.get("subset") or "").strip(),
                )
            elif isinstance(c_v, (tuple, list)) and len(c_v) >= 1:
                merged_cmp_sources[str(c_k).strip().upper()] = (
                    str(c_v[0] or "").strip(),
                    str(c_v[1] or "").strip() if len(c_v) > 1 else "",
                )
    for cc_up, (cmp_set_name, cmp_sub_name) in merged_cmp_sources.items():
        if not cc_up or not cmp_set_name:
            continue
        c_sk = _fast_canonical_set_key(_normalize_set_str(cmp_set_name))
        if c_sk in by_set_key:
            by_cmp_code[cc_up] = {
                "set": cmp_set_name,
                "set_key": c_sk,
                "subset": cmp_sub_name,
                "row_indices": by_set_key[c_sk],
            }

    # Pre-slice Recency Cascade DataFrames once so `partition_checklist_by_recency_tiers` is O(1)
    recency_tiers: list[tuple[str, pd.DataFrame]] = []
    covered_cnt = 0
    for t_lbl in ("2026", "2025", "2024_2020"):
        idxs = recency_tier_indices[t_lbl]
        if idxs:
            t_slice = root_df_out.iloc[idxs]
            recency_tiers.append((t_lbl, t_slice))
            covered_cnt += len(idxs)
    if not recency_tiers or covered_cnt < len(root_df_out) or len(recency_tiers) > 1:
        recency_tiers.append(("all", root_df_out))

    root_key = (id(root_df_out), int(len(root_df_out)), mtime_ns)
    try:
        root_df_out.attrs["_sanitized_clean"] = True
        root_df_out.attrs["_unscoped_index_key"] = root_key
        checklist_df.attrs["_unscoped_index_key"] = cache_key
    except Exception:
        pass

    build_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    bundle = {
        "cache_key": cache_key,
        "root_key": root_key,
        "unscoped_root_checklist_df": root_df_out,
        "parallels_map": dict(built_pmap),
        "print_run_map": built_pr_map,
        "ordinary_roots": built_ord_roots,
        "rows_records": rows_records,
        "by_cmp_code": by_cmp_code,
        "by_set_key": dict(by_set_key),
        "by_exact_card_num": dict(by_exact_card_num),
        "by_set_and_card_num": dict(by_set_and_card_num),
        "by_player_token": dict(by_player_token),
        "by_sport_indices": dict(by_sport_indices),
        "recency_tiers": recency_tiers,
        "recency_tier_indices": recency_tier_indices,
        "build_ms": build_ms,
    }
    with _INDEX_CACHE_LOCK:
        _UNSCOPED_ROOT_INDEX_CACHE[cache_key] = bundle
        _UNSCOPED_ROOT_INDEX_CACHE[root_key] = bundle
        while len(_UNSCOPED_ROOT_INDEX_CACHE) > 12:
            _UNSCOPED_ROOT_INDEX_CACHE.popitem(last=False)
    return bundle


def classify_scope_parallel_policy(
    scope_filters: Any = None,
    set_name: str = "",
    *,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
) -> dict[str, Any]:
    """
    Evaluates strict parallel-ID bypass policy for `(scope_filters, set_name)`:
      - `strict_base_only`: True ONLY when Base is in scope and NO Parallels, Inserts,
        Image Variation(s), Autographs, Relics, or Numbered types are in scope.
        -> `bypass_parallel_inference=True`, `skip_front_visual_match=True`.
      - Inserts in scope WITHOUT Parallels (and without Image Variation(s)):
        -> `bypass_parallel_inference=True`, `skip_front_visual_match=False` (preserves Insert `chosen_sub`).
      - `Image Variation(s)` in scope WITHOUT Parallels:
        -> `parallels_allowed=False` (blocks all Parallels), `bypass_parallel_inference=False`
           (keeps front-image comparison needed to separate photo/image variations from Base).
    """
    norm_rules = normalize_scope_filters(
        scope_filters=scope_filters,
        locked_set=locked_set,
        locked_subset=locked_subset,
    )
    if not norm_rules:
        return {
            "scoped": False,
            "strict_base_only": False,
            "base_allowed": True,
            "parallels_allowed": True,
            "inserts_allowed": True,
            "image_variations_allowed": True,
            "bypass_parallel_inference": False,
            "skip_front_visual_match": False,
        }

    rules_map = _compile_rules_map(norm_rules)
    target_rules: list[_CompiledSetRule] = []
    if set_name:
        sk = _fast_canonical_set_key(set_name)
        r = rules_map.get(sk)
        if r is not None:
            target_rules = [r]
    if not target_rules:
        target_rules = list(rules_map.values())

    if not target_rules or any(r.is_all for r in target_rules):
        return {
            "scoped": bool(target_rules),
            "strict_base_only": False,
            "base_allowed": True,
            "parallels_allowed": True,
            "inserts_allowed": True,
            "image_variations_allowed": True,
            "bypass_parallel_inference": False,
            "skip_front_visual_match": False,
        }

    any_base = False
    any_par = False
    any_ins = False
    any_img_var = False
    any_special = False  # Autograph / Relic / Numbered

    for r in target_rules:
        inc_mask = r.inc_type_mask
        exc_mask = r.exc_type_mask

        # Base allowed?
        r_base = not bool(exc_mask & _TYPE_BIT["Base"])
        if inc_mask:
            r_base = r_base and bool(inc_mask & _TYPE_BIT["Base"])
        elif r.has_union_selector:
            r_base = r_base and (
                "BASE" in r.inc_sub_canons
                or any("base" in kw for kw in r.inc_sub_kws)
            )
            if r.inc_par_canons or r.inc_par_kws:
                if "BASE" not in r.inc_sub_canons:
                    r_base = False

        # Image Variation(s) allowed?
        r_img_var = not bool(exc_mask & _TYPE_BIT["Image Variation(s)"])
        if inc_mask:
            r_img_var = r_img_var and bool(inc_mask & _TYPE_BIT["Image Variation(s)"])
        elif r.has_union_selector:
            r_img_var = r_img_var and any(
                _IMAGE_VAR_SUBSET_RE.search(s)
                for s in (
                    list(r.inc_sub_canons)
                    + list(r.inc_par_canons)
                    + list(r.inc_sub_kws)
                    + list(r.inc_par_kws)
                )
            )

        # Parallels allowed?
        r_par = not bool(exc_mask & _TYPE_BIT["Parallel"])
        if inc_mask:
            r_par = r_par and bool(inc_mask & (_TYPE_BIT["Parallel"] | _TYPE_BIT["Numbered"]))
        elif r.has_union_selector:
            if r.inc_par_canons or r.inc_par_kws:
                r_par = r_par and True
            else:
                # Only allow parallels if any included subset itself decomposes into a parallel qualifier
                r_par = r_par and any(
                    bool(decompose_checklist_subset_and_parallel(s, "")[1])
                    and not _IMAGE_VAR_SUBSET_RE.search(s)
                    for s in r.inc_sub_canons
                    if s != "BASE"
                ) or bool(r.inc_sub_kws)

        # Inserts allowed?
        r_ins = not bool(exc_mask & _TYPE_BIT["Insert"])
        if inc_mask:
            r_ins = r_ins and bool(inc_mask & (_TYPE_BIT["Insert"] | _TYPE_BIT["Autograph"] | _TYPE_BIT["Relic"]))
        elif r.has_union_selector:
            r_ins = r_ins and (
                any(s != "BASE" and not decompose_checklist_subset_and_parallel(s, "")[2] for s in r.inc_sub_canons)
                or any("base" not in kw for kw in r.inc_sub_kws)
            )

        # Autograph / Relic / Numbered allowed?
        r_spec = bool(inc_mask & (_TYPE_BIT["Autograph"] | _TYPE_BIT["Relic"] | _TYPE_BIT["Numbered"]))

        any_base = any_base or r_base
        any_par = any_par or r_par
        any_ins = any_ins or r_ins
        any_img_var = any_img_var or r_img_var
        any_special = any_special or r_spec

    strict_base_only = (
        any_base
        and not any_par
        and not any_ins
        and not any_img_var
        and not any_special
    )
    bypass_parallel = (not any_par) and (not any_img_var) and (any_base or any_ins)
    return {
        "scoped": True,
        "strict_base_only": strict_base_only,
        "base_allowed": any_base,
        "parallels_allowed": any_par,
        "inserts_allowed": any_ins,
        "image_variations_allowed": any_img_var,
        "bypass_parallel_inference": bypass_parallel,
        "skip_front_visual_match": strict_base_only,
    }


def is_scope_base_only(
    scope_filters: Any = None,
    set_name: str = "",
    *,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
) -> bool:
    """Returns True ONLY when the active scope strictly allows Base and excludes Parallels/Inserts/Variations."""
    return bool(
        classify_scope_parallel_policy(
            scope_filters=scope_filters,
            set_name=set_name,
            locked_set=locked_set,
            locked_subset=locked_subset,
        )["strict_base_only"]
    )


def should_bypass_parallel_inference(
    scope_filters: Any = None,
    set_name: str = "",
    *,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
) -> bool:
    """Returns True when Parallels & Image Variation(s) are both out of scope so Parallel ID can be skipped."""
    return bool(
        classify_scope_parallel_policy(
            scope_filters=scope_filters,
            set_name=set_name,
            locked_set=locked_set,
            locked_subset=locked_subset,
        )["bypass_parallel_inference"]
    )


def clear_scope_filter_caches() -> None:
    """Clears in-memory compiled checklist index caches (useful in unit tests)."""
    with _INDEX_CACHE_LOCK:
        _FILE_INDEX_CACHE.clear()
        _DF_INDEX_CACHE.clear()
        _SUBSET_CANON_CACHE.clear()
        _SET_CANON_CACHE.clear()
        _COMPILED_RULES_CACHE.clear()
        _UNSCOPED_ROOT_INDEX_CACHE.clear()


__all__ = [
    "VALID_CARD_TYPES",
    "classify_checklist_row_card_types",
    "classify_scope_parallel_policy",
    "clear_scope_filter_caches",
    "compile_scoped_checklist",
    "compute_scope_hash",
    "decompose_checklist_subset_and_parallel",
    "delete_scope_filter_preset",
    "get_or_build_unscoped_checklist_index",
    "get_scope_filter_options",
    "get_scope_filter_presets_path",
    "handle_scope_filter_http_request",
    "is_scope_base_only",
    "is_set_allowed_by_scope",
    "is_set_subset_allowed_by_scope",
    "list_scope_filter_presets",
    "lookup_cached_unscoped_index",
    "normalize_scope_filters",
    "preview_scope_filter_counts",
    "save_scope_filter_preset",
    "should_bypass_parallel_inference",
]
