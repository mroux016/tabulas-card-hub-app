from __future__ import annotations

"""
Core/catalog_mmap.py — Windows-Safe Immutable-Generation Shared SQLite/Mmap Catalog Engine (v0.28.0).

Provides:
  - Immutable generation SQLite builds (`catalog_gen_<NNNN>.sqlite3`) under
    `<get_live_base_dir()>/Cache/System/Catalog/` with atomic `catalog_active.json` pointer.
  - Sub-10ms read-only memory-mapped reader attach (`PRAGMA mmap_size=536870912; PRAGMA query_only=ON;`)
    sharing OS page cache across workers without re-parsing large CSVs.
  - Automatic `(size, mtime_ns)` source change detection over `Master_Checklist.csv`,
    `Inventory.csv`, and `cmp_code_index.json`, with graceful empty-catalog support.
  - Strict separation of shared card numbers across distinct `Design_Family_Root` families
    (`Base #1` vs `Flagship Collection (Series One) #1` vs `Golden Mirror #1` vs `Dugout Peeks #1`, etc.).
  - Stage-1 OCR Triage (`P1 / P2 / P3` priority lanes) and `excluded_identities` negative masking.
  - Clean reader registry & `close_all_catalog_readers()` teardown with zero Windows `WinError 32`.
"""

import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

import Core.config as _cfg
from Core.cmp_indexer import extract_cmp_code_from_text, extract_cmp_codes_from_text
from Core.config import (
    CMP_SUBSET_HINTS,
    assert_sandbox_write_allowed,
    atomic_write_text,
    canonical_set_key,
    canonical_subset_key,
    clean_valid_tcdb_cid,
    extract_checklist_row_cid,
    format_print_run,
    get_live_base_dir,
    interprocess_file_lock,
    is_sandbox_write_redirect_active,
    norm,
    prepare_sandbox_cow_write_path,
    resolve_sandbox_read_path,
    resolve_sandbox_write_path,
    strip_accents,
)
from Core.scope_filters import decompose_checklist_subset_and_parallel

__version__ = "0.29.0-beta.7"

CATALOG_SCHEMA_VERSION = "v29_beta8_taxonomy_unicode_1"
DEFAULT_MMAP_BYTES = 536870912  # 512 MB

_ORIG_CFG_CHECKLIST_PATH = _cfg.CHECKLIST_PATH
_ORIG_CFG_INVENTORY_FILE = _cfg.INVENTORY_FILE

_UNICODE_ASCII_FOLD_TABLE = str.maketrans(
    {
        "ø": "o",
        "Ø": "O",
        "ł": "l",
        "Ł": "L",
        "đ": "d",
        "Đ": "D",
        "ð": "d",
        "Ð": "D",
        "ħ": "h",
        "Ħ": "H",
        "ı": "i",
        "İ": "I",
        "ĸ": "k",
        "ß": "ss",
        "ẞ": "SS",
        "æ": "ae",
        "Æ": "AE",
        "œ": "oe",
        "Œ": "OE",
        "þ": "th",
        "Þ": "TH",
        # Cyrillic homoglyphs present in scraped TCDB checklist rows
        "\u0430": "a",
        "\u0410": "A",
        "\u0435": "e",
        "\u0415": "E",
        "\u043e": "o",
        "\u041e": "O",
        "\u0440": "p",
        "\u0420": "P",
        "\u0441": "c",
        "\u0421": "C",
        "\u0443": "y",
        "\u0423": "Y",
        "\u0445": "x",
        "\u0425": "X",
        # Curly apostrophes / quotes / prime marks & Unicode dashes
        "\u2018": "'",
        "\u2019": "'",
        "\u02bc": "'",
        "\u2032": "'",
        "`": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
    }
)


def _fold_unicode_ascii(text: Any) -> str:
    """Folds NFKD accents PLUS non-NFKD Latin stroke/ligature letters, Cyrillic homoglyphs, curly quotes, and dashes."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    return strip_accents(s.translate(_UNICODE_ASCII_FOLD_TABLE))


def _norm_folded(text: Any) -> str:
    """Canonical uppercase alphanumeric normalizer preserving folded stroke/ligature letters (ø->O, ł->L, Đ->D, ß->SS)."""
    return re.sub(r"[^A-Z0-9]", "", _fold_unicode_ascii(text).upper())


# Distinct variation / companion families whose inner photography or card layout differs from Base
# and MUST NEVER be averaged or collapsed into `Design_Family_Root = "Base"`.
_DISTINCT_VARIATION_FAMILY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:base(?:\s*[-:]\s*|\s+))?golden\s+mirror(?:\s+image\s+variations?|\s+ssp|\s+variations?)?$", re.IGNORECASE), "Golden Mirror"),
    (re.compile(r"^(?:base(?:\s*[-:]\s*|\s+))?true\s+photo(?:\s+variations?)?$", re.IGNORECASE), "True Photo"),
    (re.compile(r"^(?:base(?:\s*[-:]\s*|\s+))?rookie\s+design\s+variations?$", re.IGNORECASE), "Rookie Design Variation"),
    (re.compile(r"^(?:base(?:\s*[-:]\s*|\s+))?image\s+variations?$", re.IGNORECASE), "Image Variation"),
    (re.compile(r"^(?:base(?:\s*[-:]\s*|\s+))?photo\s+variations?$", re.IGNORECASE), "Photo Variation"),
    (re.compile(r"^(?:base(?:\s*[-:]\s*|\s+))?design\s+variations?$", re.IGNORECASE), "Design Variation"),
    (re.compile(r"^super\s+box\s+companion(?:\s+cards?)?(?:\s*\([^)]+\))?$", re.IGNORECASE), "Super Box Companion Cards"),
    (re.compile(r"^companion\s+cards?(?:\s*\([^)]+\))?$", re.IGNORECASE), "Companion Cards"),
    (re.compile(r"^dugout\s+peeks$", re.IGNORECASE), "Dugout Peeks"),
)

_MANDATORY_VISUAL_VARIATION_RE = re.compile(
    r"\b(?:golden\s+mirror|true\s+photo|image\s+variation|photo\s+variation|design\s+variation|"
    r"dugout\s+peeks|companion\s+cards?|super\s+box\s+companion|short\s+print|ssp)\b",
    re.IGNORECASE,
)

_PLAYER_STOP_TOKENS = {
    "JR",
    "SR",
    "II",
    "III",
    "IV",
    "THE",
    "AND",
    "RC",
    "RD",
    "CARD",
    "BASE",
    "TOPPS",
    "BOWMAN",
}

_OCR_BLOB_BOILERPLATE_TOKENS = {
    "HT",
    "WT",
    "BATS",
    "THROWS",
    "THR0WS",
    "B0RN",
    "H0ME",
    "DRFTD",
    "DRAFTED",
    "ACQ",
    "ACQUIRED",
    "OFFICIALLY",
    "LICENSED",
    "PRODUCT",
    "MLBPLAYERS",
    "PLAYERSCHOICE",
    "TOPPSCOM",
    "WWWTOPPSCOM",
    "CODECMP",
}

_READER_REGISTRY_LOCK = threading.RLock()
_ACTIVE_READERS: list["CatalogReader"] = []
_SHARED_READER_BY_DIR: dict[str, "CatalogReader"] = {}

_CMP_5_9_TRANS = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "Q": "0",
        "D": "0",
        "I": "1",
        "l": "1",
        "|": "1",
        "!": "1",
        "S": "5",
        "s": "5",
        "B": "8",
        "Z": "2",
        "z": "2",
        "G": "6",
    }
)
_CODE_CMP_5_9_RE = re.compile(
    r"(?:CODE\s*#?\s*)?(?<![A-Za-z0-9])CMP[\s\-.:#]*([0-9OoQDIl|!SsBZzG]{5,9})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CODE_CMP_BLOB_5_9_RE = re.compile(r"CMP([0-9OISLBZG]{5,9})(?![0-9])", re.IGNORECASE)
_VARIATION_OR_INSERT_CMP_EXCLUSIVE_RE = re.compile(
    r"\b(?:first\s+card|1st\s+card|75\s+years\s+of\s+topps|real\s+one\s+relics?|relics?|memorabilia|"
    r"golden\s+mirror|true\s+photo|flagship\s+collection|companion|super\s+box|dugout\s+peeks|"
    r"image\s+variation|photo\s+variation|design\s+variation|autographs?)\b",
    re.IGNORECASE,
)

_TCDB_BACK_CMP_LOCK = threading.RLock()
_TCDB_BACK_CMP_MEM_CACHE: dict[tuple[str, int], str] = {}


def extract_cmp_code_5_to_9(text_or_lines: Any) -> str:
    """
    Extracts canonical `CMP\\d{5,9}` (including `CODE#CMP(\\d{5,6})` and `CMP(\\d{6,9})`)
    from raw OCR lines or normalized blobs without gluing trailing copyright years onto 5-digit CMPs.
    """
    if text_or_lines is None:
        return ""
    raw_text = (
        "\n".join(str(x or "") for x in text_or_lines)
        if isinstance(text_or_lines, (list, tuple))
        else str(text_or_lines or "")
    )
    if not raw_text:
        return ""
    # 1. Check boundary-aware 5..9 digit token pattern FIRST before any space-stripping blob fallback!
    for m in _CODE_CMP_5_9_RE.finditer(raw_text):
        tail = re.sub(r"[\s\-.:#]+", "", m.group(1) or "")
        if 5 <= len(tail) <= 9 and sum(1 for ch in tail if "0" <= ch <= "9") >= 2:
            mapped = tail.translate(_CMP_5_9_TRANS)
            if mapped.isdigit():
                return f"CMP{mapped}"
    hit6 = extract_cmp_code_from_text(text_or_lines)
    if hit6:
        return hit6
    if "CMP" in raw_text.upper():
        up_blob = re.sub(r"[^A-Z0-9]", "", raw_text.upper())
        for m_b in _CODE_CMP_BLOB_5_9_RE.finditer(up_blob):
            tail_b = m_b.group(1) or ""
            if 5 <= len(tail_b) <= 9 and sum(1 for ch in tail_b if "0" <= ch <= "9") >= 3:
                mapped_b = tail_b.translate(_CMP_5_9_TRANS)
                if mapped_b.isdigit():
                    # Guard against 5-digit CMP glued to a 4-digit copyright year (e.g. "CODE#CMP12345 © 2025 THE TOPPS")
                    if len(mapped_b) == 9 and re.match(r"^(?:199\d|20[0-3]\d)$", mapped_b[-4:]):
                        after_blob = up_blob[m_b.end() : m_b.end() + 24]
                        if re.match(r"^(?:THE|TOPPS|BOWMAN|PANINI|UPPER|MLB|ALLRIGHTS|COMPANY|INC)", after_blob):
                            mapped_b = mapped_b[:5]
                    return f"CMP{mapped_b}"
    return ""


def _resolve_tcdb_back_cmp_cache_path(
    base_dir: Optional[Path | str] = None,
    *,
    for_write: bool = False,
) -> Path:
    root = Path(base_dir) if base_dir is not None else get_live_base_dir()
    test_vault_env = os.environ.get("TABULAS_TEST_VAULT_DIR", "").strip()
    if test_vault_env and not _cfg._is_temp_override_path(root):
        return Path(test_vault_env) / "tcdb_back_cmp_cache.json"
    raw_p = root / "Cache" / "Checklists" / "tcdb_back_cmp_cache.json"
    if base_dir is None:
        return prepare_sandbox_cow_write_path(raw_p, copy_if_missing=True) if for_write else resolve_sandbox_read_path(raw_p)
    return raw_p


def extract_cmp_from_back_image_2p5x(
    img_or_path: Any,
    *,
    ocr_fn: Optional[Callable[[Any], list[str]]] = None,
    base_dir: Optional[Path | str] = None,
) -> str:
    """
    Extracts `CODE#CMP(\\d{5,6})` / `CMP(\\d{5,9})` from a `2.5x`-upscaled bottom fine-print ROI
    on `_B` (with lazy `(resolved_path, mtime_ns)` caching when `img_or_path` is a file path).
    """
    import cv2
    import numpy as np
    from PIL import Image

    cache_key: Optional[tuple[str, int]] = None
    disk_cache_p: Optional[Path] = None
    path_key_str = ""
    if isinstance(img_or_path, (str, Path)):
        p_obj = Path(img_or_path)
        if not p_obj.is_file():
            return ""
        try:
            path_key_str = os.path.normcase(str(p_obj.resolve()))
            mt_ns = int(p_obj.stat().st_mtime_ns)
            cache_key = (path_key_str, mt_ns)
            with _TCDB_BACK_CMP_LOCK:
                if cache_key in _TCDB_BACK_CMP_MEM_CACHE:
                    return _TCDB_BACK_CMP_MEM_CACHE[cache_key]
            disk_cache_p = _resolve_tcdb_back_cmp_cache_path(base_dir=base_dir)
            if disk_cache_p.is_file():
                raw_dc = json.loads(disk_cache_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_dc, dict):
                    ent = raw_dc.get(path_key_str)
                    if isinstance(ent, dict) and int(ent.get("mtime_ns", -1)) == mt_ns:
                        val_c = str(ent.get("cmp_code") or "")
                        with _TCDB_BACK_CMP_LOCK:
                            _TCDB_BACK_CMP_MEM_CACHE[cache_key] = val_c
                        return val_c
        except Exception:
            pass
        try:
            with Image.open(p_obj) as im_o:
                rgb = np.asarray(im_o.convert("RGB"), dtype=np.uint8)
        except Exception:
            return ""
    elif isinstance(img_or_path, Image.Image):
        rgb = np.asarray(img_or_path.convert("RGB"), dtype=np.uint8)
    elif isinstance(img_or_path, np.ndarray):
        arr_in = img_or_path
        if arr_in.size == 0:
            return ""
        if arr_in.dtype == np.uint8:
            arr_u8 = arr_in
        elif arr_in.dtype == np.uint16:
            arr_u8 = (arr_in >> 8).astype(np.uint8)
        else:
            arr_f = np.nan_to_num(arr_in.astype(np.float32), nan=0.0, posinf=255.0, neginf=0.0)
            finite_max = float(arr_f.max()) if arr_f.size > 0 else 0.0
            if 0.0 < finite_max <= 1.001:
                arr_f = arr_f * 255.0
            elif finite_max > 255.5 and np.issubdtype(arr_in.dtype, np.integer):
                arr_f = arr_f / 257.0
            arr_u8 = np.clip(np.round(arr_f), 0.0, 255.0).astype(np.uint8)
        if arr_u8.ndim == 2:
            rgb = cv2.cvtColor(arr_u8, cv2.COLOR_GRAY2RGB)
        elif arr_u8.ndim == 3 and arr_u8.shape[2] == 1:
            rgb = cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2RGB)
        elif arr_u8.ndim == 3 and arr_u8.shape[2] == 2:
            rgb = cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2RGB)
        elif arr_u8.ndim == 3 and arr_u8.shape[2] >= 3:
            rgb = np.ascontiguousarray(arr_u8[:, :, :3], dtype=np.uint8)
        else:
            return ""
    else:
        return ""

    if rgb.size == 0 or rgb.shape[0] < 24 or rgb.shape[1] < 24:
        return ""

    if ocr_fn is None:
        try:
            from Core.vision_grader import _run_rapidocr_lines as _default_ocr_fn

            ocr_fn = _default_ocr_fn
        except Exception:
            return ""

    h, w = rgb.shape[:2]
    rois = [
        rgb[int(h * 0.80) : max(int(h * 0.80) + 8, int(h * 0.99)), int(w * 0.03) : max(int(w * 0.03) + 8, int(w * 0.97))],
        rgb[int(h * 0.01) : max(int(h * 0.01) + 8, int(h * 0.18)), int(w * 0.03) : max(int(w * 0.03) + 8, int(w * 0.97))],
    ]
    found_cmp = ""
    for roi in rois:
        if roi.size == 0:
            continue
        rh, rw = roi.shape[:2]
        up_w = max(48, int(round(rw * 2.5)))
        up_h = max(24, int(round(rh * 2.5)))
        up_rgb = cv2.resize(roi, (up_w, up_h), interpolation=cv2.INTER_CUBIC)
        gray = cv2.cvtColor(up_rgb, cv2.COLOR_RGB2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 4)).apply(gray)
        blur = cv2.GaussianBlur(clahe, (0, 0), 1.0)
        sharp = cv2.addWeighted(clahe, 1.45, blur, -0.45, 0)
        sharp_rgb = cv2.cvtColor(sharp, cv2.COLOR_GRAY2RGB)
        lines = list(ocr_fn(sharp_rgb) or [])
        found_cmp = extract_cmp_code_5_to_9(lines)
        if not found_cmp:
            inv_lines = list(ocr_fn(255 - sharp_rgb) or [])
            found_cmp = extract_cmp_code_5_to_9(inv_lines)
        if found_cmp:
            break

    if cache_key is not None:
        with _TCDB_BACK_CMP_LOCK:
            _TCDB_BACK_CMP_MEM_CACHE[cache_key] = found_cmp
        if disk_cache_p is not None and path_key_str:
            try:
                write_cache_p = _resolve_tcdb_back_cmp_cache_path(base_dir=base_dir, for_write=True)
                write_cache_p.parent.mkdir(parents=True, exist_ok=True)
                cur_map: dict[str, Any] = {}
                if write_cache_p.is_file():
                    try:
                        loaded_m = json.loads(write_cache_p.read_text(encoding="utf-8-sig"))
                        if isinstance(loaded_m, dict):
                            cur_map = loaded_m
                    except Exception:
                        cur_map = {}
                cur_map[path_key_str] = {
                    "mtime_ns": cache_key[1],
                    "cmp_code": found_cmp,
                }
                atomic_write_text(write_cache_p, json.dumps(cur_map, indent=2))
            except Exception:
                pass
    return found_cmp


def canonical_design_family_key(family_name: str) -> str:
    """Normalizes a `Design_Family_Root` name into a collision-free uppercase alphanumeric key."""
    s = _fold_unicode_ascii(family_name or "Base").upper().strip()
    if s in ("", "BASE", "BASE SET", "BASE CARD", "PAPER BASE"):
        return "BASE"
    return re.sub(r"[^A-Z0-9]", "", s) or "BASE"


_PURE_BASE_PARALLEL_PHRASE_TOKENS = {
    # Connectors & shades
    "and",
    "dark",
    "light",
    "bright",
    "deep",
    "electric",
    "hot",
    "neon",
    "powder",
    "royal",
    "sky",
    "ice",
    "lime",
    "forest",
    "navy",
    "crimson",
    "blood",
    "cherry",
    "blossom",
    "tie",
    "dye",
    "rose",
    "atomic",
    # Colors
    "white",
    "black",
    "red",
    "blue",
    "green",
    "gold",
    "golden",
    "silver",
    "orange",
    "purple",
    "pink",
    "yellow",
    "aqua",
    "aquamarine",
    "teal",
    "cyan",
    "magenta",
    "brown",
    "bronze",
    "copper",
    "platinum",
    "pearl",
    "sepia",
    "negative",
    "burgundy",
    "maroon",
    "violet",
    "lavender",
    "indigo",
    "emerald",
    "ruby",
    "sapphire",
    "canary",
    "charcoal",
    "slate",
    # Finishes, borders, plates & stocks
    "base",
    "chrome",
    "prizm",
    "prizms",
    "choice",
    "refractor",
    "refractors",
    "xfractor",
    "x",
    "fractor",
    "superfractor",
    "foilfractor",
    "logofractor",
    "foil",
    "foilboard",
    "rainbow",
    "holo",
    "holographic",
    "border",
    "borders",
    "bordered",
    "printing",
    "plate",
    "plates",
    "framed",
    "mini",
    "vintage",
    "stock",
    "clear",
    "acetate",
    "wood",
    "metal",
    "metallic",
    "matte",
    # Parallel textures, camos, geometric & cosmic refractor finishes
    "ray",
    "wave",
    "raywave",
    "waves",
    "lava",
    "pulsar",
    "geometric",
    "camo",
    "camouflage",
    "snow",
    "team",
    "sparkle",
    "sparkles",
    "speckle",
    "shimmer",
    "mojo",
    "lazer",
    "laser",
    "prism",
    "hyper",
    "velocity",
    "surge",
    "power",
    "digital",
    "static",
    "spark",
    "shock",
    "high",
    "voltage",
    "checker",
    "checkered",
    "flag",
    "flags",
    "plaid",
    "diamante",
    "diamond",
    "diamonds",
    "cracked",
    "disco",
    "scope",
    "mosaic",
    "swirl",
    "nebula",
    "galactic",
    "interstellar",
    "equinox",
    "eclipse",
    "lunar",
    "moon",
    "space",
    "dust",
    "nucleus",
    "flare",
    "hole",
    "cosmos",
    "skylight",
    "molten",
    "mercury",
    "pulse",
    "denim",
    "tear",
    "football",
    "leather",
    "basketball",
    "topps",
    "polka",
    "dot",
    "dots",
    "holiday",
    "snowflake",
    "snowflakes",
    "glitter",
    "confetti",
    "union",
    "jack",
}

_BASE_HOLIDAY_STAMP_PARALLEL_RE = re.compile(
    r"^(?:father(?:'|\s+)?s\s+day|mother(?:'|\s+)?s\s+day|independence\s+day|memorial\s+day|"
    r"st\.?\s*patrick(?:'|\s+)?s\s+day|valentine(?:'|\s+)?s\s+day|opening\s+day|spring\s+training)\b",
    re.IGNORECASE,
)

_SET_PREFIXED_BASE_PARALLEL_RE = re.compile(
    r"^(?:19|20)\d{2}(?:-\d{2})?\s+(?:topps\s+)?(?:stadium\s+club|finest|heritage|bowman)\s+(.+)$",
    re.IGNORECASE,
)


def _is_pure_base_parallel_phrase(
    raw_sub: str,
    known_insert_roots: Optional[set[str]] = None,
) -> bool:
    """
    Returns True when `raw_sub` consists solely of Base parallel finish/color/shade/pattern/plate/holiday
    modifiers (e.g. `White Refractor`, `Dark Green Border`, `Ray Wave Refractor`, `Red White and Blue`,
    `Father s Day Powder Blue`, `Printing Plates Black`, `Prizms Choice Blue`, `2025 Stadium Club Blue Foil`)
    and does NOT match any known insert root.
    """
    s = _fold_unicode_ascii(raw_sub).strip()
    if not s or _MANDATORY_VISUAL_VARIATION_RE.search(s):
        return False

    s_orig_low = s.lower()

    # Strip leading `<YYYY> Stadium Club / Finest` prefix ONLY to test if the remainder is pure Base parallel tokens
    m_sp = _SET_PREFIXED_BASE_PARALLEL_RE.match(s)
    if m_sp:
        s = m_sp.group(1).strip()

    # Strip holiday parallel prefix (e.g. "Father s Day Powder Blue", "Mother's Day Hot Pink")
    m_hol = _BASE_HOLIDAY_STAMP_PARALLEL_RE.match(s)
    if m_hol:
        rem = s[m_hol.end() :].strip(" -:/")
        if not rem:
            toks = ["holiday"]
        else:
            s = rem
            toks = []
    else:
        toks = []

    if not toks:
        # Strip trailing print-run denominator (e.g. "/99", "#/50")
        s = re.sub(r"(?:\s*#?\s*/\s*\d+|\b1\s*of\s*1\b)\s*$", "", s, flags=re.IGNORECASE).strip()
        if not s:
            return False
        toks = re.findall(r"[a-z0-9]+", s.lower())
        if not toks:
            return False
        if len(toks) == 1 and toks[0] in ("topps", "basketball", "football", "leather", "team", "snow", "forest", "navy", "holiday", "union", "jack", "checker", "flag", "power", "high", "space", "dust", "moon", "hole", "flare"):
            return False
        if not all(t in _PURE_BASE_PARALLEL_PHRASE_TOKENS for t in toks):
            return False

    if known_insert_roots:
        for ins in known_insert_roots:
            ins_clean = _fold_unicode_ascii(ins).strip().lower()
            if ins_clean and ins_clean != "base":
                if s_orig_low == ins_clean or s_orig_low.startswith(ins_clean + " ") or s_orig_low.startswith(ins_clean + " -"):
                    return False

    return True


def resolve_design_family_root(
    subset_name: Any,
    parallel_name: Any = "",
    known_insert_roots: Optional[set[str]] = None,
) -> tuple[str, str, bool]:
    """
    Resolves `(design_family_root, parallel_subset, is_distinct_variation_or_insert)`.

    Guarantees strict separation across shared card numbers:
      - `Base` and its true color/foil/stamp parallels (`Gold`, `Pink`, `Spring Training`,
        `1st Edition`, `Team Color Border`, `Vintage Stock`, `Advanced Stats`, `White Refractor`,
        `Dark Green Border`, `Ray Wave Refractor`, `Printing Plates Black`, `Father s Day Powder Blue`)
        -> `("Base", <subset>, False)`
      - Distinct variations & companion sets (`Golden Mirror`, `True Photo`, `Dugout Peeks`,
        `Super Box Companion Cards`, `Flagship Collection (Series One)`, `Flagship Collection (Series Two)`,
        `Big Ticket Players`, `Flagship Collection Big Time Players`) -> keep their own `Design_Family_Root`!
      - Insert parallels (`Gameday Drip - Pink`, `8-Bit Ballers Gold`, `Big Ticket Players - Red`) ->
        group under their parent insert `Design_Family_Root` (`"Gameday Drip"`, `"8-Bit Ballers"`, `"Big Ticket Players"`).
    """
    raw_sub = re.sub(r"\s+", " ", _fold_unicode_ascii(subset_name or "").strip()) or "Base"
    raw_par = re.sub(r"\s+", " ", _fold_unicode_ascii(parallel_name or "").strip())
    if raw_par.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
        raw_par = ""

    full_subset = f"{raw_sub} - {raw_par}" if (raw_par and raw_par.lower() not in raw_sub.lower()) else raw_sub

    # 1. Check explicit distinct variation families before generic parallel decomposition
    for pat, canon_root in _DISTINCT_VARIATION_FAMILY_PATTERNS:
        if pat.match(raw_sub):
            return canon_root, full_subset, True

    # Prefix match on distinct variation families with parallel qualifiers (e.g., "Dugout Peeks - Gold", "Companion Cards Pink")
    for pat_pref, canon_root in (
        (r"^(?:base(?:\s*[-:]\s*|\s+))?golden\s+mirror\b", "Golden Mirror"),
        (r"^(?:base(?:\s*[-:]\s*|\s+))?true\s+photo\b", "True Photo"),
        (r"^(?:base(?:\s*[-:]\s*|\s+))?image\s+variations?\b", "Image Variation"),
        (r"^super\s+box\s+companion(?:\s+cards?)?\b", "Super Box Companion Cards"),
        (r"^companion\s+cards?\b", "Companion Cards"),
        (r"^dugout\s+peeks\b", "Dugout Peeks"),
    ):
        m_v = re.match(pat_pref, raw_sub, flags=re.IGNORECASE)
        if m_v:
            return canon_root, full_subset, True

    # Explicit Flagship Collection families (keep "(Series One)" vs "(Series Two)" vs "Chrome" vs "Big Time Players" strictly distinct!)
    m_flagship_sep = re.match(
        r"^(flagship\s+collection(?:\s+chrome)?(?:\s*\([^)]+\)|\s+[A-Za-z0-9 '&]+?)?)\s*(?:[-:]\s*|\s+)"
        r"(gold|red|blue|green|orange|purple|pink|black|white|platinum|foilfractor|superfractor|canary|aqua|magenta"
        r"|(?:light|sky|royal|powder|navy|ice)\s+blue|(?:hot)\s+pink|(?:neon|lime|forest|dark)\s+green|rose\s+gold)"
        r"(?:\s+foil|\s+refractors?|\s*/\s*\d+)?$",
        raw_sub,
        flags=re.IGNORECASE,
    )
    if m_flagship_sep:
        root_f = m_flagship_sep.group(1).strip()
        return root_f, full_subset, True
    if re.match(r"^flagship\s+collection\b", raw_sub, flags=re.IGNORECASE):
        if raw_par:
            return raw_sub, full_subset, True
        # Check "<Family> - <Qual>" separator
        for sep in (" - ", ": "):
            if sep in raw_sub:
                left_f, right_f = raw_sub.split(sep, 1)
                if left_f.strip() and right_f.strip():
                    return left_f.strip(), full_subset, True
        return raw_sub, full_subset, True

    # 2. Delegate to checklist subset/parallel decomposer for general Base parallels & Inserts
    root_sub, par_qual, is_base_root = decompose_checklist_subset_and_parallel(
        raw_sub,
        raw_par,
        known_insert_roots=known_insert_roots,
    )
    if is_base_root:
        # Guard against variation keywords accidentally stripped to Base
        if _MANDATORY_VISUAL_VARIATION_RE.search(raw_sub):
            return raw_sub, full_subset, True
        eff_par = full_subset if par_qual else "Base"
        return "Base", eff_par, False

    # 3. Catch multi-token Base parallels left split by generic decomposer (`White Refractor`, `Dark Green Border`,
    #    `Ray Wave Refractor`, `Red White & Blue`, `Father s Day Powder Blue`, `Printing Plates Black`, `Prizms ...`)
    if _is_pure_base_parallel_phrase(raw_sub, known_insert_roots=known_insert_roots):
        return "Base", full_subset, False

    return root_sub or raw_sub, full_subset, True


def _extract_player_tokens(player_name: str, *, filter_ocr_boilerplate: bool = False) -> list[str]:
    cleaned = _fold_unicode_ascii(player_name or "").upper()
    raw_toks = re.findall(r"[A-Z0-9]{2,}", cleaned)
    out: list[str] = []
    seen: set[str] = set()
    for t in raw_toks:
        if t in _PLAYER_STOP_TOKENS or t.isdigit():
            continue
        if filter_ocr_boilerplate and t in _OCR_BLOB_BOILERPLATE_TOKENS:
            continue
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def normalize_excluded_identities(excluded_identities: Any) -> list[dict[str, str]]:
    """
    Normalizes `excluded_identities` from `list[dict]`, JSON `str`, or `None` into canonical
    dicts with keys `set_key`, `subset_canon`, `norm_cnum`, `norm_player`, plus raw strings.
    """
    if not excluded_identities:
        return []
    raw_items: Any = excluded_identities
    if isinstance(raw_items, str):
        s_trim = raw_items.strip()
        if not s_trim:
            return []
        try:
            raw_items = json.loads(s_trim)
        except Exception:
            return []
    if isinstance(raw_items, dict):
        raw_items = [raw_items]
    if not isinstance(raw_items, (list, tuple, set)):
        return []

    out: list[dict[str, str]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        s_raw = str(item.get("Set") or item.get("set") or item.get("set_name") or "").strip()
        sub_raw = str(
            item.get("Subset_Parallel")
            or item.get("Subset")
            or item.get("subset_parallel")
            or item.get("subset")
            or ""
        ).strip()
        cn_raw = str(
            item.get("Card_Number")
            or item.get("Card Number")
            or item.get("card_number")
            or ""
        ).strip().lstrip("#")
        plr_raw = str(item.get("Player") or item.get("player") or "").strip()
        if not (s_raw or sub_raw or cn_raw or plr_raw):
            continue
        out.append(
            {
                "Set": s_raw,
                "Subset_Parallel": sub_raw,
                "Card_Number": cn_raw,
                "Player": plr_raw,
                "set_key": canonical_set_key(s_raw) if s_raw else "",
                "subset_canon": canonical_subset_key(sub_raw, s_raw) if sub_raw else "",
                "norm_cnum": _norm_folded(cn_raw) if cn_raw else "",
                "norm_player": _norm_folded(plr_raw) if plr_raw else "",
            }
        )
    return out


def is_identity_excluded(
    candidate: dict[str, Any],
    excluded_identities: Any,
    *,
    match_subset: bool = True,
) -> bool:
    """
    Returns True if `candidate` matches any entry in `excluded_identities`.
    """
    norm_excls = normalize_excluded_identities(excluded_identities)
    if not norm_excls:
        return False

    c_set = str(candidate.get("Set") or candidate.get("set_name") or candidate.get("set") or "").strip()
    c_sub = str(
        candidate.get("Subset_Parallel")
        or candidate.get("Subset")
        or candidate.get("subset")
        or ""
    ).strip()
    c_cn = str(
        candidate.get("Card_Number")
        or candidate.get("Card Number")
        or candidate.get("card_number")
        or ""
    ).strip().lstrip("#")
    c_plr = str(candidate.get("Player") or candidate.get("player") or "").strip()

    c_set_k = str(candidate.get("set_key") or (canonical_set_key(c_set) if c_set else ""))
    c_sub_k = str(candidate.get("subset_canon") or (canonical_subset_key(c_sub, c_set) if c_sub else ""))
    c_cn_k = str(candidate.get("norm_cnum") or (_norm_folded(c_cn) if c_cn else ""))
    c_plr_k = str(candidate.get("norm_player") or (_norm_folded(c_plr) if c_plr else ""))

    for ex in norm_excls:
        if ex["set_key"] and c_set_k and ex["set_key"] != c_set_k:
            continue
        if ex["norm_cnum"] and c_cn_k and ex["norm_cnum"] != c_cn_k:
            continue
        if ex["norm_player"] and c_plr_k and ex["norm_player"] != c_plr_k:
            continue
        if match_subset and ex["subset_canon"] and c_sub_k:
            if ex["subset_canon"] != c_sub_k:
                continue
        # Require at least one concrete field to have matched
        if ex["set_key"] or ex["norm_cnum"] or ex["norm_player"] or (match_subset and ex["subset_canon"]):
            return True
    return False


def get_catalog_dir(base_dir: Optional[Path | str] = None) -> Path:
    """Returns `<base_dir or get_live_base_dir()>/Cache/System/Catalog` (sandbox-aware)."""
    if base_dir is not None:
        return Path(base_dir) / "Cache" / "System" / "Catalog"
    return resolve_sandbox_write_path(get_live_base_dir() / "Cache" / "System" / "Catalog")


def _resolve_checklist_csv_path(
    base_dir: Optional[Path | str] = None,
    checklist_path: Optional[Path | str] = None,
) -> Path:
    if checklist_path is not None:
        return Path(checklist_path)
    if base_dir is None and _cfg.CHECKLIST_PATH != _ORIG_CFG_CHECKLIST_PATH:
        return Path(_cfg.CHECKLIST_PATH)
    root = Path(base_dir) if base_dir is not None else get_live_base_dir()
    candidates = (
        root / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv",
        root / "Checklists" / "Master_Checklist.csv",
        root / "Data" / "Master_Checklist.csv",
        root / "Master_Checklist.csv",
    )
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def _resolve_inventory_csv_path(
    base_dir: Optional[Path | str] = None,
    inventory_path: Optional[Path | str] = None,
) -> Path:
    if inventory_path is not None:
        return Path(inventory_path)
    if base_dir is None and _cfg.INVENTORY_FILE != _ORIG_CFG_INVENTORY_FILE:
        return Path(_cfg.INVENTORY_FILE)
    root = Path(base_dir) if base_dir is not None else get_live_base_dir()
    candidates = (
        root / "Data" / "Inventory_Management" / "Inventory.csv",
        root / "Inventory" / "Inventory.csv",
        root / "Data" / "Inventory.csv",
        root / "Inventory.csv",
    )
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def _resolve_cmp_index_path(base_dir: Optional[Path | str] = None) -> Path:
    if base_dir is not None:
        return Path(base_dir) / "Cache" / "Checklists" / "cmp_code_index.json"
    return resolve_sandbox_read_path(get_live_base_dir() / "Cache" / "Checklists" / "cmp_code_index.json")


def _stat_sig(p: Path) -> dict[str, Any]:
    try:
        if p.exists() and p.is_file():
            st = p.stat()
            return {
                "path": str(p.resolve()),
                "exists": True,
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
            }
    except Exception:
        pass
    return {
        "path": str(p),
        "exists": False,
        "size": -1,
        "mtime_ns": -1,
    }


def _compute_source_fingerprint(
    checklist_p: Path,
    inventory_p: Path,
    cmp_p: Path,
) -> dict[str, Any]:
    return {
        "schema": CATALOG_SCHEMA_VERSION,
        "checklist": _stat_sig(checklist_p),
        "inventory": _stat_sig(inventory_p),
        "cmp_index": _stat_sig(cmp_p),
    }


def _fingerprints_equal(fp_a: Any, fp_b: Any) -> bool:
    if not (isinstance(fp_a, dict) and isinstance(fp_b, dict)):
        return False
    if fp_a.get("schema") != fp_b.get("schema"):
        return False
    for k in ("checklist", "inventory", "cmp_index"):
        sa = fp_a.get(k)
        sb = fp_b.get(k)
        if not (isinstance(sa, dict) and isinstance(sb, dict)):
            return False
        if (
            bool(sa.get("exists")) != bool(sb.get("exists"))
            or int(sa.get("size", -2)) != int(sb.get("size", -3))
            or int(sa.get("mtime_ns", -2)) != int(sb.get("mtime_ns", -3))
            or os.path.normcase(str(sa.get("path") or "")) != os.path.normcase(str(sb.get("path") or ""))
        ):
            return False
    return True


def _compile_set_scope_keys(set_scope: Any) -> Optional[set[str]]:
    """Normalizes `set_scope` (`str`, `Iterable[str]`, `list[dict]`, `dict`, or `None`) into `set_key`s."""
    if not set_scope:
        return None
    raw_names: list[str] = []
    if isinstance(set_scope, str):
        s_clean = set_scope.strip()
        if s_clean.lower() not in ("", "all", "all sets", "auto", "auto-detect", "mixed", "none"):
            raw_names.append(s_clean)
    elif isinstance(set_scope, dict):
        if set_scope.get("set") or set_scope.get("Set") or set_scope.get("locked_set"):
            raw_names.append(str(set_scope.get("set") or set_scope.get("Set") or set_scope.get("locked_set")))
        for r in (set_scope.get("rules") or set_scope.get("sets") or []):
            if isinstance(r, dict) and (r.get("set") or r.get("Set")):
                raw_names.append(str(r.get("set") or r.get("Set")))
            elif isinstance(r, str):
                raw_names.append(r)
    elif isinstance(set_scope, (list, tuple, set)):
        for item in set_scope:
            if isinstance(item, str):
                if item.strip().lower() not in ("", "all", "all sets", "auto", "auto-detect", "mixed", "none"):
                    raw_names.append(item.strip())
            elif isinstance(item, dict):
                s_val = str(item.get("set") or item.get("Set") or item.get("set_name") or "").strip()
                if s_val and s_val.lower() not in ("all", "all sets", "auto", "auto-detect", "mixed", "none"):
                    raw_names.append(s_val)
    keys = {canonical_set_key(s) for s in raw_names if canonical_set_key(s)}
    return keys if keys else None


def _open_readonly_mmap_sqlite(db_path: Path) -> sqlite3.Connection:
    """Attaches to an immutable catalog generation SQLite file in read-only mmap mode (`<10ms`)."""
    posix_p = db_path.resolve().as_posix()
    # Encode special path chars safely for SQLite file URI while keeping drive colon on Windows
    if re.match(r"^[A-Za-z]:/", posix_p):
        drv, rest = posix_p[:2], posix_p[2:]
        uris = (
            f"file:///{drv}{quote(rest, safe='/')}?mode=ro",
            f"file:/{drv}{quote(rest, safe='/')}?mode=ro",
        )
    else:
        uris = (f"file:{quote(posix_p, safe='/')}?mode=ro",)
    conn: Optional[sqlite3.Connection] = None
    last_err: Optional[Exception] = None
    for uri in uris:
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=5.0)
            break
        except Exception as exc:
            last_err = exc
    if conn is None:
        if last_err is not None and not db_path.exists():
            raise last_err
        conn = sqlite3.connect(f"file:{posix_p}?mode=ro", uri=True, check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute(f"PRAGMA mmap_size={DEFAULT_MMAP_BYTES};")
    conn.execute("PRAGMA query_only=ON;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    return conn


class CatalogReader:
    """
    Thread-safe, memory-mapped read-only handle to an immutable `catalog_gen_<NNNN>.sqlite3` file.
    """

    def __init__(
        self,
        db_path: Path,
        generation: int,
        source_fingerprint: Optional[dict[str, Any]] = None,
        catalog_dir: Optional[Path] = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._generation = int(generation)
        self._source_fingerprint = dict(source_fingerprint or {})
        self._catalog_dir = Path(catalog_dir) if catalog_dir is not None else self._db_path.parent
        self._tls = threading.local()
        self._conn_lock = threading.RLock()
        self._conns: list[sqlite3.Connection] = []
        self._closed = False
        # Eagerly attach initial connection to validate `<10ms` read-only mmap attach
        _ = self._get_conn()
        with _READER_REGISTRY_LOCK:
            _ACTIVE_READERS.append(self)

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def source_fingerprint(self) -> dict[str, Any]:
        return dict(self._source_fingerprint)

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _get_conn(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError(f"CatalogReader for generation {self._generation} is closed.")
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            return conn
        with self._conn_lock:
            if self._closed:
                raise RuntimeError(f"CatalogReader for generation {self._generation} is closed.")
            conn = _open_readonly_mmap_sqlite(self._db_path)
            self._tls.conn = conn
            self._conns.append(conn)
            return conn

    def close(self) -> None:
        with self._conn_lock:
            self._closed = True
            conns_to_close = list(self._conns)
            self._conns.clear()
            if hasattr(self._tls, "conn"):
                self._tls.conn = None
        for c in conns_to_close:
            try:
                c.close()
            except Exception:
                pass
        with _READER_REGISTRY_LOCK:
            try:
                _ACTIVE_READERS.remove(self)
            except ValueError:
                pass
            dead_keys = [k for k, v in _SHARED_READER_BY_DIR.items() if v is self]
            for dk in dead_keys:
                _SHARED_READER_BY_DIR.pop(dk, None)

    def __enter__(self) -> "CatalogReader":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @staticmethod
    def _row_to_card_dict(r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        sub_val = str(r["subset"]) if "subset" in keys else "Base"
        return {
            "Set": str(r["set_name"]) if "set_name" in keys else "",
            "Subset": sub_val,
            "Subset_Parallel": sub_val,
            "Design_Family_Root": str(r["design_family_root"]) if "design_family_root" in keys else "Base",
            "Card_Number": str(r["card_number"]) if "card_number" in keys else "",
            "Player": str(r["player"]) if "player" in keys else "",
            "Team": str(r["team"]) if "team" in keys else "",
            "Print_Run": str(r["print_run"]) if "print_run" in keys else "",
            "Attributes": str(r["attributes"]) if "attributes" in keys else "",
            "TCDB_CID": str(r["tcdb_cid"]) if "tcdb_cid" in keys else "",
            "set_key": str(r["set_key"]) if "set_key" in keys else "",
            "subset_canon": str(r["subset_canon"]) if "subset_canon" in keys else "",
            "norm_cnum": str(r["norm_cnum"]) if "norm_cnum" in keys else "",
            "norm_player": str(r["norm_player"]) if "norm_player" in keys else "",
        }

    def get_parallels_by_set_card(
        self,
        set_name: str,
        card_number: str,
        design_family_root: Optional[str] = None,
        excluded_identities: Any = None,
    ) -> list[dict[str, Any]]:
        conn = self._get_conn()
        s_key = canonical_set_key(set_name)
        n_cnum = norm(str(card_number or "").lstrip("#"))
        if not s_key or not n_cnum:
            return []
        if design_family_root:
            fam_key = canonical_design_family_key(design_family_root)
            rows = conn.execute(
                """
                SELECT * FROM parallels_by_set_card
                WHERE set_key = ? AND design_family_key = ? AND norm_cnum = ?
                ORDER BY id ASC
                """,
                (s_key, fam_key, n_cnum),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM parallels_by_set_card
                WHERE set_key = ? AND norm_cnum = ?
                ORDER BY id ASC
                """,
                (s_key, n_cnum),
            ).fetchall()
        out = [self._row_to_card_dict(r) for r in rows]
        if excluded_identities:
            out = [d for d in out if not is_identity_excluded(d, excluded_identities, match_subset=True)]
        return out

    def get_card_by_cid(self, tcdb_cid: str, set_name: str = "") -> Optional[dict[str, Any]]:
        """O(log N) lookup of a checklist row by its numeric `tcdb_cid` (`TCDB<CID>`)."""
        cid_clean = clean_valid_tcdb_cid(tcdb_cid)
        if not cid_clean:
            return None
        conn = self._get_conn()
        s_key = canonical_set_key(set_name) if set_name else ""
        if s_key:
            row = conn.execute(
                """
                SELECT * FROM parallels_by_set_card
                WHERE tcdb_cid = ? AND set_key = ?
                ORDER BY id ASC
                LIMIT 1
                """,
                (cid_clean, s_key),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM parallels_by_set_card
                WHERE tcdb_cid = ?
                ORDER BY id ASC
                LIMIT 1
                """,
                (cid_clean,),
            ).fetchone()
        return self._row_to_card_dict(row) if row is not None else None

    def get_set_cid_rows(self, set_name: str) -> list[dict[str, Any]]:
        """Returns all checklist rows `(subset, subset_canon, card_number, norm_cnum, player, tcdb_cid, design_family_root)` for a set."""
        s_key = canonical_set_key(set_name)
        if not s_key:
            return []
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT subset, subset_canon, card_number, norm_cnum, player, tcdb_cid, design_family_root
            FROM parallels_by_set_card
            WHERE set_key = ?
            ORDER BY id ASC
            """,
            (s_key,),
        ).fetchall()
        return [
            {
                "subset": str(r["subset"] or "Base"),
                "subset_canon": str(r["subset_canon"] or ""),
                "card_number": str(r["card_number"] or ""),
                "cnum_norm": str(r["norm_cnum"] or ""),
                "player": str(r["player"] or ""),
                "tcdb_cid": clean_valid_tcdb_cid(r["tcdb_cid"]),
                "design_family_root": str(r["design_family_root"] or "Base"),
            }
            for r in rows
        ]

    def get_design_family_roots(
        self,
        set_name: str,
        card_number: Optional[str] = None,
    ) -> list[str]:
        conn = self._get_conn()
        s_key = canonical_set_key(set_name)
        if not s_key:
            return []
        if card_number is not None and str(card_number).strip() != "":
            n_cnum = norm(str(card_number).lstrip("#"))
            rows = conn.execute(
                """
                SELECT DISTINCT design_family_root, design_family_key
                FROM parallels_by_set_card
                WHERE set_key = ? AND norm_cnum = ?
                """,
                (s_key, n_cnum),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT design_family_root, design_family_key
                FROM design_family_roots
                WHERE set_key = ?
                """,
                (s_key,),
            ).fetchall()
        seen: set[str] = set()
        roots: list[str] = []
        for r in rows:
            fk = str(r["design_family_key"])
            fn = str(r["design_family_root"])
            if fk not in seen:
                seen.add(fk)
                roots.append(fn)
        roots.sort(key=lambda x: (0 if canonical_design_family_key(x) == "BASE" else 1, x.lower()))
        return roots

    def lookup_by_cmp_code(
        self,
        cmp_code: str,
        card_number: Optional[str] = None,
        set_scope: Any = None,
        excluded_identities: Any = None,
    ) -> list[dict[str, Any]]:
        conn = self._get_conn()
        canon_cmp = extract_cmp_code_5_to_9(cmp_code) or str(cmp_code or "").strip().upper()
        if not canon_cmp.startswith("CMP"):
            return []
        scope_keys = _compile_set_scope_keys(set_scope)
        cmp_rows = conn.execute(
            """
            SELECT cmp_code, set_name, set_key, subset, design_family_root, confidence, source
            FROM cmp_codes
            WHERE cmp_code = ?
            ORDER BY confidence DESC
            """,
            (canon_cmp,),
        ).fetchall()
        if not cmp_rows:
            return []

        filtered_cmp = [
            r for r in cmp_rows if (scope_keys is None or str(r["set_key"]) in scope_keys)
        ]
        if not filtered_cmp:
            return []

        if card_number is None or str(card_number).strip() == "":
            return [
                {
                    "cmp_code": str(r["cmp_code"]),
                    "Set": str(r["set_name"]),
                    "Subset": str(r["subset"]),
                    "Subset_Parallel": str(r["subset"]),
                    "Design_Family_Root": str(r["design_family_root"]),
                    "confidence": float(r["confidence"]),
                    "source": str(r["source"]),
                    "set_key": str(r["set_key"]),
                }
                for r in filtered_cmp
            ]

        n_cnum = norm(str(card_number).lstrip("#"))
        results: list[dict[str, Any]] = []
        seen_ids: set[tuple[str, str, str, str]] = set()
        for cr in filtered_cmp:
            sk = str(cr["set_key"])
            cmp_fam_k = canonical_design_family_key(str(cr["design_family_root"]))
            cmp_sub_k = canonical_subset_key(str(cr["subset"]), str(cr["set_name"]))
            # Prefer exact family/subset hits first, then fallback to set + card_number
            c_rows = conn.execute(
                """
                SELECT * FROM parallels_by_set_card
                WHERE set_key = ? AND norm_cnum = ?
                ORDER BY
                    CASE
                        WHEN subset_canon = ? THEN 0
                        WHEN design_family_key = ? THEN 1
                        ELSE 2
                    END ASC,
                    id ASC
                """,
                (sk, n_cnum, cmp_sub_k, cmp_fam_k),
            ).fetchall()
            for r in c_rows:
                d = self._row_to_card_dict(r)
                if excluded_identities and is_identity_excluded(d, excluded_identities, match_subset=True):
                    continue
                dedup_k = (d["set_key"], d["subset_canon"], d["norm_cnum"], d["norm_player"])
                if dedup_k not in seen_ids:
                    seen_ids.add(dedup_k)
                    d["cmp_code"] = canon_cmp
                    d["cmp_confidence"] = float(cr["confidence"])
                    d["cmp_family_match"] = bool(
                        canonical_design_family_key(d["Design_Family_Root"]) == cmp_fam_k
                    )
                    results.append(d)
        return results

    def get_subset_cmp_map(
        self,
        set_name: str,
        *,
        disk_back_paths: Optional[Mapping[str, Any]] = None,
        ocr_fn: Optional[Callable[[Any], list[str]]] = None,
        base_dir: Optional[Path | str] = None,
        candidate_subsets: Optional[Sequence[str]] = None,
        max_disk_ocr_probes: int = 6,
    ) -> dict[str, set[str]]:
        """
        Returns canonical subset key -> set of known `CMP\\d{5,9}` codes for `set_name`,
        combining `cmp_codes` in `catalog_mmap`, live `cmp_code_index.json`, and lazy-cached
        `2.5x` bottom-strip OCR of on-disk TCDB `_B` reference images.
        Also populates `FAM:<design_family_key>` keys for family-level CMP lookups.
        """
        sk = canonical_set_key(set_name)
        if not sk:
            return {}
        out: dict[str, set[str]] = {}

        def _register(sub_raw: str, fam_raw: str, code_raw: str) -> None:
            c_norm = extract_cmp_code_5_to_9(code_raw)
            if not c_norm:
                return
            sub_k = canonical_subset_key(sub_raw or "Base", set_name)
            out.setdefault(sub_k, set()).add(c_norm)
            fam_eff = fam_raw or resolve_design_family_root(sub_raw or "Base")[0]
            fam_k = canonical_design_family_key(fam_eff)
            if fam_k:
                out.setdefault(f"FAM:{fam_k}", set()).add(c_norm)

        try:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT cmp_code, subset, design_family_root FROM cmp_codes WHERE set_key = ?",
                (sk,),
            ).fetchall()
            for r in rows:
                _register(str(r["subset"]), str(r["design_family_root"]), str(r["cmp_code"]))
        except Exception:
            pass

        _merge_cmp_index_file_into_map(sk, set_name, _register, base_dir=base_dir)
        _probe_disk_back_cmps_bounded(
            set_name,
            out,
            _register,
            disk_back_paths=disk_back_paths,
            ocr_fn=ocr_fn,
            base_dir=base_dir,
            candidate_subsets=candidate_subsets,
            max_disk_ocr_probes=max_disk_ocr_probes,
        )
        return out

    def lookup_by_card_and_player(
        self,
        card_number: Optional[str],
        player_tokens: Iterable[str] | str = (),
        set_scope: Any = None,
        excluded_identities: Any = None,
    ) -> list[dict[str, Any]]:
        conn = self._get_conn()
        n_cnum = norm(str(card_number or "").lstrip("#")) if card_number else ""
        if isinstance(player_tokens, str):
            toks = _extract_player_tokens(player_tokens)
        else:
            toks = []
            for raw_t in (player_tokens or ()):
                toks.extend(_extract_player_tokens(str(raw_t)))
            toks = list(dict.fromkeys(toks))

        scope_keys = _compile_set_scope_keys(set_scope)
        candidate_rows: list[sqlite3.Row] = []
        if n_cnum:
            if scope_keys and len(scope_keys) <= 16:
                placeholders = ",".join("?" for _ in scope_keys)
                candidate_rows = conn.execute(
                    f"SELECT * FROM roots WHERE norm_cnum = ? AND set_key IN ({placeholders}) ORDER BY row_id ASC",
                    (n_cnum, *sorted(scope_keys)),
                ).fetchall()
            else:
                candidate_rows = conn.execute(
                    "SELECT * FROM roots WHERE norm_cnum = ? ORDER BY row_id ASC",
                    (n_cnum,),
                ).fetchall()
        elif toks:
            placeholders = ",".join("?" for _ in toks[:8])
            candidate_rows = conn.execute(
                f"""
                SELECT r.*, COUNT(DISTINCT pt.token) AS tok_hits
                FROM player_tokens pt
                JOIN roots r ON r.row_id = pt.row_id
                WHERE pt.token IN ({placeholders})
                GROUP BY r.row_id
                ORDER BY tok_hits DESC, r.row_id ASC
                LIMIT 200
                """,
                tuple(toks[:8]),
            ).fetchall()
        else:
            return []

        norm_excls = normalize_excluded_identities(excluded_identities)
        joined_query_plr = "".join(toks)
        scored: list[tuple[float, dict[str, Any]]] = []

        for r in candidate_rows:
            if scope_keys is not None and str(r["set_key"]) not in scope_keys:
                continue
            d = self._row_to_card_dict(r)
            n_plr = d["norm_player"]

            tok_match_cnt = sum(1 for t in toks if t in n_plr) if toks else 0
            if toks and n_cnum and tok_match_cnt == 0:
                # Keep card-number-only candidates at much lower score unless player tokens matched
                base_sc = 55.0
            elif toks and not n_cnum and tok_match_cnt == 0:
                continue
            else:
                base_sc = (95.0 if n_cnum else 0.0) + (50.0 * tok_match_cnt)
                if joined_query_plr and n_plr == joined_query_plr:
                    base_sc += 35.0

            if norm_excls:
                if is_identity_excluded(d, norm_excls, match_subset=True):
                    # Check if ANY non-excluded parallel of this same card+player+family remains
                    rem_pars = [
                        p
                        for p in self.get_parallels_by_set_card(
                            d["Set"],
                            d["Card_Number"],
                            design_family_root=d["Design_Family_Root"],
                            excluded_identities=norm_excls,
                        )
                        if (not d["norm_player"] or p["norm_player"] == d["norm_player"])
                    ]
                    if not rem_pars:
                        continue
                    # Promote the first remaining allowed parallel, but demote if player tokens didn't explicitly confirm
                    alt = dict(rem_pars[0])
                    if tok_match_cnt == 0:
                        continue
                    d = alt
                    base_sc -= 15.0
                elif is_identity_excluded(d, norm_excls, match_subset=False) and tok_match_cnt == 0:
                    # Same Set + Card_Number + Player was kicked out and scan has zero player token confirmation for that player
                    continue

            d["match_score"] = round(float(base_sc), 2)
            d["player_token_hits"] = int(tok_match_cnt)
            scored.append((base_sc, d))

        scored.sort(
            key=lambda item: (
                -item[0],
                0 if canonical_design_family_key(item[1]["Design_Family_Root"]) == "BASE" else 1,
                item[1]["Set"],
            )
        )
        return [item[1] for item in scored]

    def get_inventory_copy_count(
        self,
        set_name: str,
        subset: str,
        card_number: str,
    ) -> int:
        conn = self._get_conn()
        s_key = canonical_set_key(set_name)
        sub_k = canonical_subset_key(subset or "Base", set_name)
        n_cnum = norm(str(card_number or "").lstrip("#"))
        if not s_key or not n_cnum:
            return 0
        row = conn.execute(
            """
            SELECT copy_count FROM inventory_counts
            WHERE set_key = ? AND subset_canon = ? AND norm_cnum = ?
            """,
            (s_key, sub_k, n_cnum),
        ).fetchone()
        return int(row["copy_count"]) if row is not None else 0

    def score_stage1_triage(
        self,
        ocr_signals: dict[str, Any],
        set_scope: Any = None,
        excluded_identities: Any = None,
    ) -> dict[str, Any]:
        """
        Scores Stage-1 OCR bundle / tokens against the shared mmap catalog and assigns
        `priority_lane` (`1` = High-Conf fast lock, `2` = Mid-Conf / shared Card # / variation check,
        `3` = Low-Conf `<120` / 0 checklist hits).
        """
        sig = ocr_signals if isinstance(ocr_signals, dict) else {}
        text_chunks: list[str] = []
        for k in ("raw_text", "text", "back_ocr_blob", "front_ocr_blob", "OCR_Signals"):
            if sig.get(k):
                text_chunks.append(str(sig[k]))
        for lk in ("stitched_box_cnums", "top_center_lines", "top_center_cnum_lines", "header_norm", "back_lines", "front_lines", "full_lines", "ricoh_0deg"):
            vals = sig.get(lk)
            if isinstance(vals, (list, tuple)):
                text_chunks.extend(str(x) for x in vals if x)
            elif isinstance(vals, str) and vals.strip():
                text_chunks.append(vals)
        joined_text = _fold_unicode_ascii("\n".join(text_chunks))

        cmp_code = str(sig.get("cmp_code") or sig.get("cmp") or sig.get("detected_cmp_code") or "").strip()
        if not cmp_code and joined_text:
            cmp_code = extract_cmp_code_5_to_9(joined_text)
        else:
            cmp_code = extract_cmp_code_5_to_9(cmp_code) or cmp_code.upper()

        explicit_cnum_input = str(sig.get("card_number") or sig.get("Card_Number") or sig.get("cnum") or "").strip().lstrip("#")
        if not explicit_cnum_input and isinstance(sig.get("card_numbers"), (list, tuple)) and sig["card_numbers"]:
            explicit_cnum_input = str(sig["card_numbers"][0]).strip().lstrip("#")
        if not explicit_cnum_input and isinstance(sig.get("stitched_box_cnums"), (list, tuple)) and sig["stitched_box_cnums"]:
            explicit_cnum_input = str(sig["stitched_box_cnums"][0]).strip().lstrip("#")
        if explicit_cnum_input == "0":
            explicit_cnum_input = ""

        has_explicit_cnum = bool(explicit_cnum_input) or bool(sig.get("explicit_card_number_read"))
        raw_cnum = explicit_cnum_input
        if not raw_cnum:
            # 1. Check dedicated top-center / corner card-number ROI lines FIRST
            tc_vals = sig.get("top_center_lines") or sig.get("top_center_cnum_lines") or ()
            for tc_ln in (tc_vals if isinstance(tc_vals, (list, tuple)) else (tc_vals,)):
                tc_s = _fold_unicode_ascii(tc_ln).strip()
                m_tc = re.match(
                    r"^\s*(?:NO\.?\s*|CARD\s*)?#?\s*([A-Z]{1,6}\-\d{1,4}[A-Z]?|[A-Z]{1,4}\d{1,4}[A-Z]?|\d{1,4}[A-Z]?)\s*$",
                    tc_s,
                    flags=re.IGNORECASE,
                )
                if m_tc:
                    cand_tc = m_tc.group(1).strip()
                    num_only = int(re.sub(r"\D", "", cand_tc) or "0")
                    if num_only > 0 and not (cand_tc.isdigit() and 1980 <= num_only <= 2035):
                        raw_cnum = cand_tc
                        has_explicit_cnum = True
                        break

        if not raw_cnum and joined_text:
            # 2. Stitched 2-line card numbers (e.g. "91C-\n80", "T91-\n17", or "90CB-\nNEWYORKYANKEES\n11")
            m_st = re.search(
                r"(?:^|[\r\n])\s*(?:NO\.?\s*)?#?([A-Z0-9]{1,6})\s*-\s*[\r\n]+(?:\s*[A-Z .'\-]{4,36}[\r\n]+)?\s*#?(\d{1,4}[A-Z]?)\s*(?:$|[\r\n])",
                joined_text,
                flags=re.IGNORECASE,
            )
            if m_st and any(ch.isalpha() for ch in m_st.group(1)) and not re.match(r"^(?:19|20)\d{2}$", m_st.group(1)):
                raw_cnum = f"{m_st.group(1).upper()}-{m_st.group(2).upper()}"
                has_explicit_cnum = True

        if not raw_cnum:
            # 3. Standalone short card-number header line at top of back (e.g. "H82", "111", "BST-11", "FGW-12")
            hdr_cands: list[str] = []
            for hk in ("header_norm", "back_lines", "full_lines"):
                hv = sig.get(hk)
                if isinstance(hv, (list, tuple)):
                    hdr_cands.extend(str(x) for x in hv[:6] if x)
            for h_ln in hdr_cands[:8]:
                hs = _fold_unicode_ascii(h_ln).strip()
                m_hl = re.match(
                    r"^\s*(?:NO\.?\s*|CARD\s*)?#?\s*([A-Z]{1,6}\-\d{1,4}[A-Z]?|[A-Z]{1,3}\d{1,4}[A-Z]?|\d{1,4}[A-Z]?)\s*$",
                    hs,
                    flags=re.IGNORECASE,
                )
                if m_hl:
                    cand_hl = m_hl.group(1).strip()
                    up_hl = cand_hl.upper()
                    num_hl = int(re.sub(r"\D", "", up_hl) or "0")
                    if (
                        num_hl > 0
                        and not (up_hl.isdigit() and 1980 <= num_hl <= 2035)
                        and not up_hl.startswith(("CMP", "PKG", "WT", "HT", "PR"))
                    ):
                        raw_cnum = cand_hl
                        has_explicit_cnum = True
                        break

        if not raw_cnum and joined_text:
            # 4. General inline search AFTER stripping draft-pick / birthdate / height bio clauses
            #    (so `DRFTD: YANKEES #1-JUNE, 2013` or `DRAFTED: ROCKIES NO1-JULY, 2025` never hijacks `#1`!)
            scrubbed_cnum_text = re.sub(
                r"(?:DRFTD|DRAFTED)\s*:?[^\r\n]*|#\s*\d{1,3}\s*-\s*(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*",
                " ",
                joined_text,
                flags=re.IGNORECASE,
            )
            m_cn = re.search(
                r"(?:#\s*([A-Z]{0,6}\-?\d{1,4}[A-Z]?)\b|\b([A-Z]{1,6}[0-9]{0,2}\-\d{1,4}[A-Z]?)\b|\b(?:No\.?|Card)\s*#?\s*([A-Z]{0,5}\-?\d{1,4}[A-Z]?)\b)",
                scrubbed_cnum_text,
                flags=re.IGNORECASE,
            )
            if m_cn:
                cand_cn = next((g for g in m_cn.groups() if g), "").strip()
                if not re.match(r"^(?:19|20)\d{2}\-", cand_cn):
                    raw_cnum = cand_cn
                    has_explicit_cnum = True

        plr_input = sig.get("player_tokens") or sig.get("name_tokens") or sig.get("player") or sig.get("Player") or ""
        if isinstance(plr_input, str):
            plr_tokens = _extract_player_tokens(plr_input)
        elif isinstance(plr_input, (list, tuple, set)):
            plr_tokens = []
            for p_x in plr_input:
                plr_tokens.extend(_extract_player_tokens(str(p_x)))
            plr_tokens = list(dict.fromkeys(plr_tokens))
        else:
            plr_tokens = []
        if not plr_tokens and joined_text:
            plr_tokens = _extract_player_tokens(joined_text, filter_ocr_boilerplate=True)[:18]

        serial_denom = format_print_run(
            sig.get("stamped_serial") or sig.get("serial") or sig.get("print_run") or ""
        )
        if not serial_denom and joined_text:
            # Remove 3-part slash dates (`4/26/92`, `06/03/1999`) before looking for stamped `/NNN` serials!
            scrubbed_serial_text = re.sub(r"\b\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{2,4}\b", " ", joined_text)
            m_sn = re.search(
                r"(?:#\s*/\s*(\d{1,4})\b|\b0\d{1,3}\s*/\s*(\d{1,4})\b|\b([1-9]\d{0,3})\s*/\s*(1|5|10|15|25|50|75|99|125|150|199|250|299|350|399|499|599|799|999|2024|2025|2026)\b)",
                scrubbed_serial_text,
            )
            if m_sn:
                if m_sn.group(1) or m_sn.group(2):
                    serial_denom = format_print_run(m_sn.group(1) or m_sn.group(2))
                elif m_sn.group(3) and m_sn.group(4) and int(m_sn.group(3)) <= int(m_sn.group(4)):
                    serial_denom = format_print_run(m_sn.group(4))

        eff_scope = set_scope or sig.get("set_scope") or sig.get("set_name") or sig.get("Set")

        cmp_hits = (
            self.lookup_by_cmp_code(cmp_code, card_number=raw_cnum or None, set_scope=eff_scope, excluded_identities=excluded_identities)
            if cmp_code
            else []
        )
        has_cmp_anchor = bool(cmp_code and len(cmp_hits) > 0)

        card_plr_hits = self.lookup_by_card_and_player(
            raw_cnum,
            player_tokens=plr_tokens,
            set_scope=eff_scope,
            excluded_identities=excluded_identities,
        )

        # Merge CMP hits and Card+Player hits
        merged: list[dict[str, Any]] = []
        seen_k: set[tuple[str, str, str, str]] = set()
        for h in cmp_hits:
            if "Card_Number" not in h:
                continue
            cand = dict(h)
            p_hits = sum(1 for t in plr_tokens if t in cand.get("norm_player", ""))
            sc = 115.0 + (35.0 if cand.get("cmp_family_match") else 10.0) + (45.0 * min(2, p_hits))
            cand["triage_candidate_score"] = round(sc, 2)
            dk = (cand["set_key"], cand["subset_canon"], cand["norm_cnum"], cand["norm_player"])
            if dk not in seen_k:
                seen_k.add(dk)
                merged.append(cand)

        for h in card_plr_hits:
            cand = dict(h)
            sc = float(cand.get("match_score") or 0.0)
            if has_cmp_anchor and any(ch.get("set_key") == cand.get("set_key") for ch in cmp_hits):
                sc += 45.0
            cand["triage_candidate_score"] = round(sc, 2)
            dk = (cand["set_key"], cand["subset_canon"], cand["norm_cnum"], cand["norm_player"])
            if dk not in seen_k:
                seen_k.add(dk)
                merged.append(cand)

        merged.sort(key=lambda d: -float(d.get("triage_candidate_score") or 0.0))
        candidate_count = len(merged)

        explicit_ocr = sig.get("ocr_score") if sig.get("ocr_score") is not None else sig.get("ocr_confidence")
        top_cand_score = float(merged[0]["triage_candidate_score"]) if merged else 0.0
        if explicit_ocr is not None:
            try:
                triage_score = max(float(explicit_ocr), top_cand_score if has_cmp_anchor else 0.0)
                if candidate_count == 0 and not has_cmp_anchor:
                    triage_score = min(triage_score, 95.0)
            except Exception:
                triage_score = top_cand_score
        else:
            triage_score = top_cand_score

        # Kill Set Confirmation Bias: NEVER award P1 / T1 Lock (>=155) or CMP_SetLock when Card_Number
        # was NOT explicitly read in OCR!
        if not has_explicit_cnum:
            triage_score = min(float(triage_score), 145.0)

        # Count distinct design families sharing this card number in the top candidate's set
        shared_families = 0
        has_mandatory_var = False
        if merged and raw_cnum:
            top_set = merged[0]["Set"]
            fam_roots = self.get_design_family_roots(top_set, card_number=raw_cnum)
            shared_families = len(fam_roots)
            all_pars = self.get_parallels_by_set_card(top_set, raw_cnum, excluded_identities=excluded_identities)
            has_mandatory_var = any(
                bool(_MANDATORY_VISUAL_VARIATION_RE.search(p["Subset"])) for p in all_pars
            )

        eff_cmp_lock = bool(has_cmp_anchor and has_explicit_cnum)
        reasons: list[str] = []
        if candidate_count == 0 or triage_score < 120.0:
            priority_lane = 3
            if not has_explicit_cnum:
                reasons.append("missing_explicit_card_number")
            reasons.append("zero_candidates" if candidate_count == 0 else f"low_ocr({triage_score:.0f}<120)")
        elif (
            has_explicit_cnum
            and triage_score >= 185.0
            and not serial_denom
            and (shared_families <= 1 or eff_cmp_lock)
            and not (has_mandatory_var and not eff_cmp_lock and shared_families > 1)
        ):
            priority_lane = 1
            reasons.append("cmp_anchor_lock" if eff_cmp_lock else f"high_conf_lock({triage_score:.0f})")
        else:
            priority_lane = 2
            if not has_explicit_cnum:
                reasons.append("missing_explicit_card_number_4angle_tournament_required")
            if shared_families > 1 and not eff_cmp_lock:
                reasons.append(f"shared_card_number_families({shared_families})")
            if serial_denom:
                reasons.append(f"stamped_serial(/{serial_denom})")
            if triage_score < 185.0:
                reasons.append(f"mid_conf({triage_score:.0f})")
            if has_mandatory_var:
                reasons.append("mandatory_variation_check")

        top_candidates = [
            {
                "Set": c["Set"],
                "Subset": c["Subset"],
                "Subset_Parallel": c["Subset_Parallel"],
                "Design_Family_Root": c["Design_Family_Root"],
                "Card_Number": c.get("Card_Number", ""),
                "Player": c.get("Player", ""),
                "Team": c.get("Team", ""),
                "Print_Run": c.get("Print_Run", ""),
                "Attributes": c.get("Attributes", ""),
                "score": float(c.get("triage_candidate_score") or 0.0),
            }
            for c in merged[:5]
        ]

        return {
            "priority_lane": int(priority_lane),
            "triage_score": round(float(triage_score), 2),
            "candidate_count": int(candidate_count),
            "shared_card_number_families": int(shared_families),
            "has_cmp_anchor": bool(eff_cmp_lock),
            "has_explicit_card_number": bool(has_explicit_cnum),
            "top_candidates": top_candidates,
            "reason": "+".join(reasons) if reasons else f"P{priority_lane}",
        }


def _create_catalog_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE roots (
            row_id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_name TEXT NOT NULL,
            set_key TEXT NOT NULL,
            subset TEXT NOT NULL,
            subset_canon TEXT NOT NULL,
            design_family_root TEXT NOT NULL,
            design_family_key TEXT NOT NULL,
            card_number TEXT NOT NULL,
            norm_cnum TEXT NOT NULL,
            player TEXT NOT NULL,
            norm_player TEXT NOT NULL,
            team TEXT NOT NULL,
            print_run TEXT NOT NULL,
            attributes TEXT NOT NULL,
            tcdb_cid TEXT NOT NULL,
            is_distinct_variation INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE parallels_by_set_card (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_name TEXT NOT NULL,
            set_key TEXT NOT NULL,
            design_family_root TEXT NOT NULL,
            design_family_key TEXT NOT NULL,
            subset TEXT NOT NULL,
            subset_canon TEXT NOT NULL,
            card_number TEXT NOT NULL,
            norm_cnum TEXT NOT NULL,
            player TEXT NOT NULL,
            norm_player TEXT NOT NULL,
            team TEXT NOT NULL,
            print_run TEXT NOT NULL,
            attributes TEXT NOT NULL,
            tcdb_cid TEXT NOT NULL
        );

        CREATE TABLE cmp_codes (
            cmp_code TEXT NOT NULL,
            set_name TEXT NOT NULL,
            set_key TEXT NOT NULL,
            subset TEXT NOT NULL,
            design_family_root TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0.90,
            source TEXT NOT NULL DEFAULT 'hint',
            PRIMARY KEY (cmp_code, set_key, subset)
        );

        CREATE TABLE design_family_roots (
            set_name TEXT NOT NULL,
            set_key TEXT NOT NULL,
            design_family_root TEXT NOT NULL,
            design_family_key TEXT NOT NULL,
            card_count INTEGER NOT NULL DEFAULT 0,
            has_parallels INTEGER NOT NULL DEFAULT 0,
            is_distinct_variation INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (set_key, design_family_key)
        );

        CREATE TABLE player_tokens (
            token TEXT NOT NULL,
            row_id INTEGER NOT NULL,
            norm_cnum TEXT NOT NULL,
            set_key TEXT NOT NULL
        );

        CREATE TABLE inventory_counts (
            set_key TEXT NOT NULL,
            subset_canon TEXT NOT NULL,
            norm_cnum TEXT NOT NULL,
            copy_count INTEGER NOT NULL DEFAULT 0,
            set_name TEXT NOT NULL,
            subset TEXT NOT NULL,
            card_number TEXT NOT NULL,
            PRIMARY KEY (set_key, subset_canon, norm_cnum)
        );
        """
    )


def _create_catalog_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX idx_roots_cnum ON roots(norm_cnum);
        CREATE INDEX idx_roots_set_cnum ON roots(set_key, norm_cnum);
        CREATE INDEX idx_par_set_cnum ON parallels_by_set_card(set_key, norm_cnum);
        CREATE INDEX idx_par_set_fam_cnum ON parallels_by_set_card(set_key, design_family_key, norm_cnum);
        CREATE INDEX IF NOT EXISTS idx_par_cid ON parallels_by_set_card(tcdb_cid);
        CREATE INDEX idx_ptok_token ON player_tokens(token);
        CREATE INDEX idx_ptok_cnum_tok ON player_tokens(norm_cnum, token);
        CREATE INDEX idx_cmp_code ON cmp_codes(cmp_code);
        """
    )


def _populate_catalog_db(
    conn: sqlite3.Connection,
    checklist_p: Path,
    inventory_p: Path,
    cmp_p: Path,
    generation: int,
    fingerprint: dict[str, Any],
) -> None:
    # 1. Parse Master_Checklist.csv (if present) in two fast passes:
    #    Pass A collects ordinary non-parallel insert titles per set so "<Insert> Pink Foil" splits accurately;
    #    Pass B populates `parallels_by_set_card`, `roots`, `design_family_roots`, `player_tokens`, and inline CMPs.
    raw_rows: list[tuple[str, str, str, str, str, str, str, str, str]] = []
    known_inserts_by_set: dict[str, set[str]] = {}
    pass_a_cache: dict[tuple[str, str], tuple[str, str, bool]] = {}
    set_key_cache: dict[str, str] = {}

    if checklist_p.exists() and checklist_p.is_file():
        with open(checklist_p, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if not isinstance(row, dict):
                    continue
                s_name = str(row.get("Set") or "").strip()
                sub_name = str(row.get("Subset") or row.get("Subset_Parallel") or "Base").strip() or "Base"
                par_col = str(row.get("Parallel") or "").strip()
                c_num = str(row.get("Card Number") or row.get("Card_Number") or "").strip().lstrip("#")
                plr = str(row.get("Player") or "").strip()
                team = str(row.get("Team") or "").strip()
                pr = format_print_run(row.get("Print Run") or row.get("Print_Run") or "")
                attr = str(row.get("Attributes") or "").strip()
                cid = extract_checklist_row_cid(row)
                if not s_name or not c_num:
                    continue
                raw_rows.append((s_name, sub_name, par_col, c_num, plr, team, pr, attr, cid))
                # Seed plain insert roots when no parallel separator or serial is present
                pa_k = (sub_name, par_col)
                res0 = pass_a_cache.get(pa_k)
                if res0 is None:
                    res0 = resolve_design_family_root(sub_name, par_col)
                    pass_a_cache[pa_k] = res0
                fam_r0, _, is_ins0 = res0
                if is_ins0 and fam_r0 == sub_name and not pr:
                    sk0 = set_key_cache.get(s_name)
                    if sk0 is None:
                        sk0 = canonical_set_key(s_name)
                        set_key_cache[s_name] = sk0
                    known_inserts_by_set.setdefault(sk0, set()).add(fam_r0)

    par_batch: list[tuple[Any, ...]] = []
    # Deduplicated roots per `(set_key, design_family_key, norm_cnum, norm_player)` preferring canonical family root row
    roots_map: dict[tuple[str, str, str, str], tuple[int, tuple[Any, ...]]] = {}
    family_stats: dict[tuple[str, str], dict[str, Any]] = {}
    inline_cmps: dict[tuple[str, str, str], tuple[str, str, str, str, float, str]] = {}
    pass_b_cache: dict[tuple[str, str, str], tuple[str, str, bool, str, str]] = {}

    for s_name, sub_name, par_col, c_num, plr, team, pr, attr, cid in raw_rows:
        s_key = set_key_cache.get(s_name)
        if s_key is None:
            s_key = canonical_set_key(s_name)
            set_key_cache[s_name] = s_key
        pb_k = (s_name, sub_name, par_col)
        pb_val = pass_b_cache.get(pb_k)
        if pb_val is None:
            known_ins = known_inserts_by_set.get(s_key)
            fam_root, full_sub, is_dist = resolve_design_family_root(sub_name, par_col, known_insert_roots=known_ins)
            fam_key = canonical_design_family_key(fam_root)
            sub_canon = canonical_subset_key(full_sub, s_name)
            pb_val = (fam_root, full_sub, is_dist, fam_key, sub_canon)
            pass_b_cache[pb_k] = pb_val
        else:
            fam_root, full_sub, is_dist, fam_key, sub_canon = pb_val
        n_cnum = _norm_folded(c_num)
        n_plr = _norm_folded(plr)
        if not s_key or not n_cnum:
            continue

        par_batch.append(
            (s_name, s_key, fam_root, fam_key, full_sub, sub_canon, c_num, n_cnum, plr, n_plr, team, pr, attr, cid)
        )

        # Track family stats
        f_stat = family_stats.get((s_key, fam_key))
        is_parallel_of_fam = (canonical_subset_key(full_sub, s_name) != canonical_subset_key(fam_root, s_name))
        if f_stat is None:
            family_stats[(s_key, fam_key)] = {
                "set_name": s_name,
                "set_key": s_key,
                "design_family_root": fam_root,
                "design_family_key": fam_key,
                "cnums": {n_cnum},
                "has_parallels": 1 if is_parallel_of_fam else 0,
                "is_distinct_variation": 1 if is_dist else 0,
            }
        else:
            f_stat["cnums"].add(n_cnum)
            if is_parallel_of_fam:
                f_stat["has_parallels"] = 1
            if is_dist:
                f_stat["is_distinct_variation"] = 1

        # Prefer canonical root subset row (`Base` for Base family, `fam_root` for Insert/Variation family)
        is_exact_root_sub = (sub_canon == canonical_subset_key(fam_root, s_name))
        prio = 0 if is_exact_root_sub else (1 if not pr else 2)
        rk = (s_key, fam_key, n_cnum, n_plr)
        existing_rk = roots_map.get(rk)
        root_sub_display = fam_root if is_exact_root_sub else (existing_rk[1][2] if existing_rk else full_sub)
        root_sub_canon = canonical_subset_key(root_sub_display, s_name)
        cand_tuple = (
            s_name,
            s_key,
            root_sub_display,
            root_sub_canon,
            fam_root,
            fam_key,
            c_num,
            n_cnum,
            plr,
            n_plr,
            team,
            pr if is_exact_root_sub else "",
            attr,
            cid,
            1 if is_dist else 0,
        )
        if existing_rk is None or prio < existing_rk[0]:
            roots_map[rk] = (prio, cand_tuple)

        # Harvest any CMP codes embedded in Attributes
        if "CMP" in attr.upper():
            for code_c in extract_cmp_codes_from_text(attr):
                inline_cmps[(code_c, s_key, full_sub)] = (code_c, s_name, s_key, full_sub, fam_root, 0.95, "checklist_attr")

    if par_batch:
        conn.executemany(
            """
            INSERT INTO parallels_by_set_card (
                set_name, set_key, design_family_root, design_family_key,
                subset, subset_canon, card_number, norm_cnum,
                player, norm_player, team, print_run, attributes, tcdb_cid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            par_batch,
        )

    ptok_batch: list[tuple[str, int, str, str]] = []
    cur = conn.cursor()
    for _, root_tup in roots_map.values():
        cur.execute(
            """
            INSERT INTO roots (
                set_name, set_key, subset, subset_canon,
                design_family_root, design_family_key, card_number, norm_cnum,
                player, norm_player, team, print_run, attributes, tcdb_cid, is_distinct_variation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            root_tup,
        )
        rid = int(cur.lastrowid)
        p_str = root_tup[8]
        n_cn = root_tup[7]
        sk = root_tup[1]
        for tok in _extract_player_tokens(p_str):
            ptok_batch.append((tok, rid, n_cn, sk))

    if ptok_batch:
        conn.executemany(
            "INSERT INTO player_tokens (token, row_id, norm_cnum, set_key) VALUES (?, ?, ?, ?)",
            ptok_batch,
        )

    if family_stats:
        conn.executemany(
            """
            INSERT INTO design_family_roots (
                set_name, set_key, design_family_root, design_family_key,
                card_count, has_parallels, is_distinct_variation
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    fs["set_name"],
                    fs["set_key"],
                    fs["design_family_root"],
                    fs["design_family_key"],
                    len(fs["cnums"]),
                    fs["has_parallels"],
                    fs["is_distinct_variation"],
                )
                for fs in family_stats.values()
            ],
        )

    # 2. Populate CMP mappings (builtin hints + cmp_code_index.json + inline checklist attrs)
    cmp_records: dict[tuple[str, str, str], tuple[str, str, str, str, float, str]] = {}
    for raw_c, (s_h, sub_h) in (CMP_SUBSET_HINTS or {}).items():
        canon_c = extract_cmp_code_5_to_9(raw_c) or str(raw_c).strip().upper()
        if canon_c:
            sk_h = canonical_set_key(s_h)
            fam_h, _, _ = resolve_design_family_root(sub_h, known_insert_roots=known_inserts_by_set.get(sk_h))
            cmp_records[(canon_c, sk_h, sub_h)] = (canon_c, s_h, sk_h, sub_h, fam_h, 0.99, "builtin_hint")

    if cmp_p.exists() and cmp_p.is_file():
        try:
            raw_cmp_json = json.loads(cmp_p.read_text(encoding="utf-8-sig"))
            entries = raw_cmp_json.get("entries") if isinstance(raw_cmp_json, dict) and isinstance(raw_cmp_json.get("entries"), dict) else raw_cmp_json
            if isinstance(entries, dict):
                for k_c, v_c in entries.items():
                    canon_c = extract_cmp_code_5_to_9(k_c) or str(k_c or "").strip().upper()
                    if not canon_c.startswith("CMP") or not isinstance(v_c, dict):
                        continue
                    s_c = str(v_c.get("set") or "").strip()
                    if not s_c:
                        continue
                    sk_c = canonical_set_key(s_c)
                    conf_c = float(v_c.get("confidence", 0.90) or 0.90)
                    src_c = str(v_c.get("source") or "learned")
                    subs_list = v_c.get("subsets")
                    if isinstance(subs_list, (list, tuple)) and subs_list:
                        for sv_i in subs_list:
                            sub_c_i = str(sv_i or "Base").strip() or "Base"
                            fam_c_i, _, _ = resolve_design_family_root(sub_c_i, known_insert_roots=known_inserts_by_set.get(sk_c))
                            cmp_records[(canon_c, sk_c, sub_c_i)] = (canon_c, s_c, sk_c, sub_c_i, fam_c_i, conf_c, src_c)
                    else:
                        sub_c = str(v_c.get("subset") or "Base").strip() or "Base"
                        fam_c, _, _ = resolve_design_family_root(sub_c, known_insert_roots=known_inserts_by_set.get(sk_c))
                        cmp_records[(canon_c, sk_c, sub_c)] = (canon_c, s_c, sk_c, sub_c, fam_c, conf_c, src_c)
        except Exception:
            pass

    cmp_records.update(inline_cmps)
    if cmp_records:
        conn.executemany(
            """
            INSERT OR REPLACE INTO cmp_codes (
                cmp_code, set_name, set_key, subset, design_family_root, confidence, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            list(cmp_records.values()),
        )

    # 3. Populate Inventory.csv copy counts (if present)
    inv_counts: dict[tuple[str, str, str], list[Any]] = {}
    if inventory_p.exists() and inventory_p.is_file():
        with open(inventory_p, "r", encoding="utf-8-sig", errors="replace", newline="") as f_inv:
            inv_reader = csv.DictReader(f_inv)
            for r_inv in inv_reader:
                if not isinstance(r_inv, dict):
                    continue
                s_i = str(r_inv.get("Set") or "").strip()
                sub_i = str(r_inv.get("Subset") or r_inv.get("Subset_Parallel") or "Base").strip() or "Base"
                cn_i = str(r_inv.get("Card Number") or r_inv.get("Card_Number") or "").strip().lstrip("#")
                if not s_i or not cn_i:
                    continue
                sk_i = canonical_set_key(s_i)
                subk_i = canonical_subset_key(sub_i, s_i)
                ncn_i = norm(cn_i)
                ik = (sk_i, subk_i, ncn_i)
                entry_i = inv_counts.get(ik)
                if entry_i is None:
                    inv_counts[ik] = [sk_i, subk_i, ncn_i, 1, s_i, sub_i, cn_i]
                else:
                    entry_i[3] += 1

    if inv_counts:
        conn.executemany(
            """
            INSERT INTO inventory_counts (
                set_key, subset_canon, norm_cnum, copy_count, set_name, subset, card_number
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [tuple(v) for v in inv_counts.values()],
        )

    meta_rows = [
        ("schema_version", CATALOG_SCHEMA_VERSION),
        ("generation", str(generation)),
        ("built_at", datetime.now().isoformat(timespec="seconds")),
        ("source_fingerprint", json.dumps(fingerprint, sort_keys=True)),
        ("roots_count", str(len(roots_map))),
        ("parallels_count", str(len(par_batch))),
        ("inventory_groups_count", str(len(inv_counts))),
    ]
    conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)


def _best_effort_gc_old_generations(catalog_dir: Path, active_gen_filename: str) -> None:
    """
    Best-effort deletes unreferenced `catalog_gen_*.sqlite3` files (and any stale sidecars),
    silently ignoring `PermissionError` / `WinError 32` if another reader still holds an old generation.
    """
    try:
        for p in catalog_dir.iterdir():
            name = p.name
            if name in ("catalog_active.json", "catalog_build.lock", active_gen_filename):
                continue
            if name.startswith("catalog_gen_"):
                if name.startswith(active_gen_filename):
                    continue
                try:
                    p.unlink()
                except (PermissionError, OSError):
                    pass
    except Exception:
        pass


def _read_active_pointer(catalog_dir: Path) -> Optional[dict[str, Any]]:
    active_p = catalog_dir / "catalog_active.json"
    if not active_p.exists() or not active_p.is_file():
        return None
    try:
        data = json.loads(active_p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _max_existing_generation(catalog_dir: Path, active_meta: Optional[dict[str, Any]]) -> int:
    max_g = int((active_meta or {}).get("generation") or 0)
    if catalog_dir.exists():
        for p in catalog_dir.glob("catalog_gen_*.sqlite3"):
            m = re.match(r"^catalog_gen_(\d+)\.sqlite3$", p.name)
            if m:
                max_g = max(max_g, int(m.group(1)))
    return max_g


def ensure_shared_catalog(
    base_dir: Optional[Path | str] = None,
    checklist_path: Optional[Path | str] = None,
    inventory_path: Optional[Path | str] = None,
    force_rebuild: bool = False,
) -> CatalogReader:
    """
    Ensures the immutable generation catalog is up to date with `(size, mtime_ns)` of
    `Master_Checklist.csv` and `Inventory.csv`, rebuilding into a new `catalog_gen_<NNNN>.sqlite3`
    ONLY when source files changed (or `force_rebuild=True`), and returns an attached `CatalogReader`.
    """
    catalog_dir = get_catalog_dir(base_dir)
    catalog_dir.mkdir(parents=True, exist_ok=True)
    dir_key = os.path.normcase(str(catalog_dir.resolve()))

    checklist_p = _resolve_checklist_csv_path(base_dir=base_dir, checklist_path=checklist_path)
    inventory_p = _resolve_inventory_csv_path(base_dir=base_dir, inventory_path=inventory_path)
    cmp_p = _resolve_cmp_index_path(base_dir=base_dir)
    cur_fp = _compute_source_fingerprint(checklist_p, inventory_p, cmp_p)

    # Fast lock-free check against in-process cached reader & `catalog_active.json`
    if not force_rebuild:
        with _READER_REGISTRY_LOCK:
            cached_reader = _SHARED_READER_BY_DIR.get(dir_key)
            if (
                cached_reader is not None
                and not cached_reader.is_closed
                and cached_reader.db_path.exists()
                and _fingerprints_equal(cached_reader.source_fingerprint, cur_fp)
            ):
                return cached_reader

        active_meta = _read_active_pointer(catalog_dir)
        if active_meta and _fingerprints_equal(active_meta.get("source_fingerprint"), cur_fp):
            gen_file = catalog_dir / str(active_meta.get("db_filename") or "")
            if gen_file.exists() and gen_file.is_file():
                reader = CatalogReader(
                    db_path=gen_file,
                    generation=int(active_meta.get("generation") or 1),
                    source_fingerprint=cur_fp,
                    catalog_dir=catalog_dir,
                )
                with _READER_REGISTRY_LOCK:
                    _SHARED_READER_BY_DIR[dir_key] = reader
                return reader

    # Build a new immutable generation under interprocess lock
    lock_path = catalog_dir / "catalog_build.lock"
    with interprocess_file_lock(lock_path):
        active_meta = _read_active_pointer(catalog_dir)
        if not force_rebuild and active_meta and _fingerprints_equal(active_meta.get("source_fingerprint"), cur_fp):
            gen_file = catalog_dir / str(active_meta.get("db_filename") or "")
            if gen_file.exists() and gen_file.is_file():
                reader = CatalogReader(
                    db_path=gen_file,
                    generation=int(active_meta.get("generation") or 1),
                    source_fingerprint=cur_fp,
                    catalog_dir=catalog_dir,
                )
                with _READER_REGISTRY_LOCK:
                    _SHARED_READER_BY_DIR[dir_key] = reader
                return reader

        next_gen = _max_existing_generation(catalog_dir, active_meta) + 1
        gen_filename = f"catalog_gen_{next_gen:04d}.sqlite3"
        final_db_path = assert_sandbox_write_allowed(catalog_dir / gen_filename)
        tmp_db_path = assert_sandbox_write_allowed(
            catalog_dir / f"catalog_gen_{next_gen:04d}.tmp.{os.getpid()}.{threading.get_ident()}.sqlite3"
        )

        conn_w: Optional[sqlite3.Connection] = None
        try:
            conn_w = sqlite3.connect(str(tmp_db_path), timeout=5.0)
            conn_w.execute("PRAGMA journal_mode=WAL;")
            conn_w.execute("PRAGMA synchronous=NORMAL;")
            conn_w.execute("PRAGMA busy_timeout=5000;")
            _create_catalog_schema(conn_w)
            _populate_catalog_db(conn_w, checklist_p, inventory_p, cmp_p, next_gen, cur_fp)
            _create_catalog_indexes(conn_w)
            conn_w.commit()
            # Checkpoint WAL and finalize into a clean single-file immutable SQLite image before closing
            conn_w.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn_w.execute("PRAGMA journal_mode=DELETE;")
            conn_w.commit()
            conn_w.close()
            conn_w = None

            os.replace(str(tmp_db_path), str(final_db_path))

            pointer_payload = {
                "schema_version": CATALOG_SCHEMA_VERSION,
                "generation": next_gen,
                "db_filename": gen_filename,
                "built_at": datetime.now().isoformat(timespec="seconds"),
                "source_fingerprint": cur_fp,
            }
            atomic_write_text(
                catalog_dir / "catalog_active.json",
                json.dumps(pointer_payload, indent=2, sort_keys=True),
            )
        finally:
            if conn_w is not None:
                try:
                    conn_w.close()
                except Exception:
                    pass
            for suf in ("", "-wal", "-shm"):
                tp = Path(str(tmp_db_path) + suf)
                if tp.exists():
                    try:
                        tp.unlink()
                    except Exception:
                        pass

        # Close superseded process-cached reader for this directory if no external caller needs it,
        # and best-effort GC older generation files (ignoring WinError 32 if another reader is still open!)
        reader = CatalogReader(
            db_path=final_db_path,
            generation=next_gen,
            source_fingerprint=cur_fp,
            catalog_dir=catalog_dir,
        )
        with _READER_REGISTRY_LOCK:
            _SHARED_READER_BY_DIR[dir_key] = reader

        _best_effort_gc_old_generations(catalog_dir, gen_filename)
        return reader


def _merge_cmp_index_file_into_map(
    set_key: str,
    set_name: str,
    register_fn: Callable[[str, str, str], None],
    *,
    base_dir: Optional[Path | str] = None,
) -> None:
    cmp_idx_p = _resolve_cmp_index_path(base_dir=base_dir)
    if not cmp_idx_p.is_file():
        return
    try:
        raw_j = json.loads(cmp_idx_p.read_text(encoding="utf-8-sig"))
        entries = (
            raw_j.get("entries")
            if isinstance(raw_j, dict) and isinstance(raw_j.get("entries"), dict)
            else raw_j
        )
        if isinstance(entries, dict):
            for k_c, v_c in entries.items():
                if not isinstance(v_c, dict):
                    continue
                if canonical_set_key(str(v_c.get("set") or "")) != set_key:
                    continue
                subs_v = v_c.get("subsets")
                if isinstance(subs_v, (list, tuple)):
                    for sv in subs_v:
                        register_fn(str(sv), str(v_c.get("design_family_root") or ""), str(k_c))
                else:
                    register_fn(
                        str(v_c.get("subset") or "Base"),
                        str(v_c.get("design_family_root") or ""),
                        str(k_c),
                    )
    except Exception:
        pass


def _probe_disk_back_cmps_bounded(
    set_name: str,
    out_map: dict[str, set[str]],
    register_fn: Callable[[str, str, str], None],
    *,
    disk_back_paths: Optional[Mapping[str, Any]] = None,
    ocr_fn: Optional[Callable[[Any], list[str]]] = None,
    base_dir: Optional[Path | str] = None,
    candidate_subsets: Optional[Sequence[str]] = None,
    max_disk_ocr_probes: int = 6,
) -> None:
    if not isinstance(disk_back_paths, Mapping) or not disk_back_paths:
        return
    cand_canons = (
        {canonical_subset_key(str(s), set_name) for s in candidate_subsets if str(s or "").strip()}
        if candidate_subsets
        else None
    )

    def _priority_key(item: tuple[str, Any]) -> tuple[int, str]:
        s_name = str(item[0])
        sk_sub = canonical_subset_key(s_name, set_name)
        if sk_sub == "BASE":
            return (0, s_name)
        if _VARIATION_OR_INSERT_CMP_EXCLUSIVE_RE.search(s_name):
            return (1, s_name)
        return (2, s_name)

    ordered_items = sorted(disk_back_paths.items(), key=_priority_key)
    uncached_probes = 0
    probe_cap = max(0, int(max_disk_ocr_probes))

    for sub_name, paths_val in ordered_items:
        sk_sub = canonical_subset_key(str(sub_name or "Base"), set_name)
        if cand_canons is not None and sk_sub not in cand_canons:
            continue
        if out_map.get(sk_sub):
            continue
        p_list = [paths_val] if isinstance(paths_val, (str, Path)) else list(paths_val or [])
        for bp in p_list[:2]:
            if not bp:
                continue
            bp_obj = Path(bp)
            if not bp_obj.is_file():
                continue
            was_mem_cached = False
            try:
                ck = (os.path.normcase(str(bp_obj.resolve())), int(bp_obj.stat().st_mtime_ns))
                with _TCDB_BACK_CMP_LOCK:
                    was_mem_cached = ck in _TCDB_BACK_CMP_MEM_CACHE
            except Exception:
                was_mem_cached = False
            if not was_mem_cached and probe_cap > 0 and uncached_probes >= probe_cap:
                return
            c_hit = extract_cmp_from_back_image_2p5x(bp_obj, ocr_fn=ocr_fn, base_dir=base_dir)
            if not was_mem_cached:
                uncached_probes += 1
            if c_hit:
                register_fn(str(sub_name), "", c_hit)
                break


def _load_subset_cmp_map_without_db(
    set_name: str,
    *,
    disk_back_paths: Optional[Mapping[str, Any]] = None,
    ocr_fn: Optional[Callable[[Any], list[str]]] = None,
    base_dir: Optional[Path | str] = None,
    candidate_subsets: Optional[Sequence[str]] = None,
    max_disk_ocr_probes: int = 6,
) -> dict[str, set[str]]:
    sk = canonical_set_key(set_name)
    if not sk:
        return {}
    out: dict[str, set[str]] = {}

    def _register(sub_raw: str, fam_raw: str, code_raw: str) -> None:
        c_norm = extract_cmp_code_5_to_9(code_raw)
        if not c_norm:
            return
        sub_k = canonical_subset_key(sub_raw or "Base", set_name)
        out.setdefault(sub_k, set()).add(c_norm)
        fam_eff = fam_raw or resolve_design_family_root(sub_raw or "Base")[0]
        fam_k = canonical_design_family_key(fam_eff)
        if fam_k:
            out.setdefault(f"FAM:{fam_k}", set()).add(c_norm)

    _merge_cmp_index_file_into_map(sk, set_name, _register, base_dir=base_dir)
    _probe_disk_back_cmps_bounded(
        set_name,
        out,
        _register,
        disk_back_paths=disk_back_paths,
        ocr_fn=ocr_fn,
        base_dir=base_dir,
        candidate_subsets=candidate_subsets,
        max_disk_ocr_probes=max_disk_ocr_probes,
    )
    return out


def try_open_existing_shared_catalog_readonly(base_dir: Optional[Path | str] = None) -> Optional[CatalogReader]:
    """
    Fast (<2ms), non-blocking read-only attachment to an existing `CatalogReader` if one is
    already built on disk (sandbox first, falling back read-only to Prod in sandbox mode).
    NEVER triggers a synchronous full SQLite rebuild.
    """
    cand_dirs: list[Path] = []
    if base_dir is not None:
        cand_dirs.append(get_catalog_dir(base_dir))
    else:
        cand_dirs.append(get_catalog_dir(None))
        if is_sandbox_write_redirect_active():
            prod_cat_dir = get_live_base_dir() / "Cache" / "System" / "Catalog"
            if prod_cat_dir not in cand_dirs:
                cand_dirs.append(prod_cat_dir)

    checklist_p = _resolve_checklist_csv_path(base_dir=base_dir)
    chk_sig = _stat_sig(checklist_p)

    for cat_dir in cand_dirs:
        try:
            dir_key = os.path.normcase(str(cat_dir.resolve()))
        except Exception:
            dir_key = os.path.normcase(str(cat_dir))
        with _READER_REGISTRY_LOCK:
            cached_reader = _SHARED_READER_BY_DIR.get(dir_key)
            if (
                cached_reader is not None
                and not cached_reader.is_closed
                and cached_reader.db_path.exists()
            ):
                fp_chk = (cached_reader.source_fingerprint or {}).get("checklist") or {}
                if fp_chk.get("mtime_ns") == chk_sig.get("mtime_ns") and fp_chk.get("size") == chk_sig.get("size"):
                    return cached_reader

        active_meta = _read_active_pointer(cat_dir)
        if not active_meta:
            continue
        fp_meta = active_meta.get("source_fingerprint") or {}
        fp_chk = fp_meta.get("checklist") or {}
        if fp_chk.get("mtime_ns") != chk_sig.get("mtime_ns") or fp_chk.get("size") != chk_sig.get("size"):
            continue
        gen_file = cat_dir / str(active_meta.get("db_filename") or "")
        if not (gen_file.exists() and gen_file.is_file()):
            continue
        try:
            reader = CatalogReader(
                db_path=gen_file,
                generation=int(active_meta.get("generation") or 1),
                source_fingerprint=fp_meta,
                catalog_dir=cat_dir,
            )
            with _READER_REGISTRY_LOCK:
                _SHARED_READER_BY_DIR[dir_key] = reader
            return reader
        except Exception:
            continue
    return None


def get_shared_catalog(base_dir: Optional[Path | str] = None) -> CatalogReader:
    """
    Returns a process-shared read-only `CatalogReader` for `base_dir` (or `get_live_base_dir()`),
    attaching in `<10ms` if an up-to-date generation already exists on disk or building if needed.
    """
    return ensure_shared_catalog(base_dir=base_dir, force_rebuild=False)


def close_all_catalog_readers() -> None:
    """
    Closes ALL open `CatalogReader` SQLite connections across all threads so Windows
    never raises `SQLITE_BUSY` or `WinError 32` during `%TEMP%` directory cleanup.
    """
    with _READER_REGISTRY_LOCK:
        readers = list(_ACTIVE_READERS)
        _ACTIVE_READERS.clear()
        _SHARED_READER_BY_DIR.clear()
    for r in readers:
        try:
            r.close()
        except Exception:
            pass


def evaluate_cmp_subset_vetoes(
    scan_cmp: str,
    set_name: str,
    candidate_subsets: Sequence[str],
    *,
    subset_cmp_map: Optional[Mapping[str, Any]] = None,
    catalog_reader: Optional[CatalogReader] = None,
    disk_back_paths: Optional[Mapping[str, Any]] = None,
    ocr_fn: Optional[Callable[[Any], list[str]]] = None,
    base_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Subset-Level CMP Code Verification & Veto:
      - If `scan_cmp` matches `[Base]` CMP and a candidate subset/variation (`First Card`,
        `75 Years of Topps`, `Flagship Real One Relics`, `Golden Mirror`, `True Photo`,
        `Flagship Collection`, `Companion`, etc.) has a different known CMP code -> HARD-VETO that subset.
      - Conversely, if `scan_cmp` matches a variation/insert CMP and differs from `[Base]` CMP ->
        HARD-VETO `[Base]` (and any other subset whose known CMP differs from `scan_cmp`).
    """
    cands = list(candidate_subsets or [])
    canon_scan = extract_cmp_code_5_to_9(scan_cmp)
    if not canon_scan or not cands:
        return {
            "scan_cmp": canon_scan,
            "allowed_subsets": cands,
            "vetoed": {},
            "matched_subsets": [],
        }

    eff_map: dict[str, set[str]] = {}
    rdr_use = catalog_reader
    if rdr_use is None:
        try:
            rdr_use = try_open_existing_shared_catalog_readonly(base_dir=base_dir)
        except Exception:
            rdr_use = None

    if rdr_use is not None:
        try:
            for k, v in rdr_use.get_subset_cmp_map(
                set_name,
                disk_back_paths=disk_back_paths,
                ocr_fn=ocr_fn,
                base_dir=base_dir,
                candidate_subsets=cands,
                max_disk_ocr_probes=6,
            ).items():
                eff_map.setdefault(k, set()).update(v)
        except Exception:
            pass
    else:
        try:
            for k, v in _load_subset_cmp_map_without_db(
                set_name,
                disk_back_paths=disk_back_paths,
                ocr_fn=ocr_fn,
                base_dir=base_dir,
                candidate_subsets=cands,
                max_disk_ocr_probes=6,
            ).items():
                eff_map.setdefault(k, set()).update(v)
        except Exception:
            pass

    if isinstance(subset_cmp_map, Mapping):
        for k_raw, v_raw in subset_cmp_map.items():
            sub_k = (
                str(k_raw)
                if str(k_raw).startswith("FAM:")
                else canonical_subset_key(str(k_raw or "Base"), set_name)
            )
            vals = [v_raw] if isinstance(v_raw, str) else list(v_raw or [])
            for cv in vals:
                cc = extract_cmp_code_5_to_9(cv)
                if cc:
                    eff_map.setdefault(sub_k, set()).add(cc)

    def _cmps_for_subset(sub_name: str) -> set[str]:
        sk_sub = canonical_subset_key(sub_name, set_name)
        direct = set(eff_map.get(sk_sub) or ())
        if direct:
            return direct
        # Only fall back to family CMP if the subset IS the family root or not an exclusive variation/stamp/relic
        if not _VARIATION_OR_INSERT_CMP_EXCLUSIVE_RE.search(sub_name):
            fam_r, _, _ = resolve_design_family_root(sub_name)
            fam_k = canonical_design_family_key(fam_r)
            if fam_k and fam_k != "BASE":
                return set(eff_map.get(f"FAM:{fam_k}") or ())
        return set()

    base_cmps = set(eff_map.get("BASE") or ())
    matched_subsets: list[str] = []
    matched_non_base: list[str] = []
    for sub_c in cands:
        c_set = _cmps_for_subset(sub_c)
        if canon_scan in c_set:
            matched_subsets.append(sub_c)
            if canonical_subset_key(sub_c, set_name) != "BASE":
                matched_non_base.append(sub_c)

    vetoed: dict[str, str] = {}
    for sub_c in cands:
        sk_sub = canonical_subset_key(sub_c, set_name)
        c_set = _cmps_for_subset(sub_c)
        if sk_sub == "BASE":
            if base_cmps and canon_scan not in base_cmps:
                vetoed[sub_c] = f"cmp_base_mismatch(scan={canon_scan},base={sorted(base_cmps)[0]})"
            elif not base_cmps and matched_non_base and any(
                _VARIATION_OR_INSERT_CMP_EXCLUSIVE_RE.search(m_s) for m_s in matched_non_base
            ):
                vetoed[sub_c] = f"cmp_variation_match(scan={canon_scan})"
            continue

        if c_set and canon_scan not in c_set:
            vetoed[sub_c] = f"cmp_subset_mismatch(scan={canon_scan},expected={sorted(c_set)[0]})"

    allowed = [s for s in cands if s not in vetoed]
    if not allowed:
        return {
            "scan_cmp": canon_scan,
            "allowed_subsets": cands,
            "vetoed": {},
            "matched_subsets": matched_subsets,
        }
    return {
        "scan_cmp": canon_scan,
        "allowed_subsets": allowed,
        "vetoed": vetoed,
        "matched_subsets": matched_subsets,
    }
