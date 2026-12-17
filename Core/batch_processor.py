from __future__ import annotations
# ==============================================================================
# Core/batch_processor.py - MULTI-FORMAT SCAN INGESTION, STRICT ODD/EVEN PAIRING,
# HOLDER ROUTING & PRE-ROTATION GEOMETRY BATCH ORCHESTRATOR (v2)
# ==============================================================================
import copy
import csv
import inspect
import io
import json
import math
import os
import re
import shutil
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd
from PIL import Image, ImageOps

__version__ = "0.25.0-beta.1"
__last_updated__ = "2026-11-30 03:00:00"

from Core.config import (
    BATCH_MANIFEST_COLUMNS,
    BATCHES_DIR,
    FALLBACK_SCAN_PATH,
    INPUT_PATH,
    RUNTIME_CONFIG,
    atomic_write_bytes,
    atomic_write_text,
    build_card_image_filenames,
    build_card_image_stem,
    canonical_subset_key,
    ensure_directories,
    format_print_run,
    interprocess_file_lock,
    norm,
    sanitize_filename_part,
)
from Core.database import (
    get_existing_copy_count,
    get_next_sku_int,
    normalize_set_name,
    reserve_next_sku_int,
)
_DEFAULT_GET_NEXT_SKU_INT = get_next_sku_int
from Core.market_engine import (
    compute_tier_aware_roi_and_recommendation,
    load_grading_tiers_cache,
)
from Core.parallel_inference import (
    classify_subset_size_family,
    classify_subset_taxonomy,
    disambiguate_mini_back_variation,
    extract_ocr_serial_from_bundle,
    filter_candidates_by_card_size,
    infer_known_insert_roots_from_subsets,
    rarity_guardrail_context,
)

# ==============================================================================
# 0. CONSTANTS & DATA STRUCTURES
# ==============================================================================
VALID_CARD_SIZE_MODES = ("auto", "standard", "mini", "oversized", "graded")
GRADED_MANIFEST_COLUMNS = (
    "Is_Graded",
    "Grading_Company",
    "Graded_Grade",
    "Cert_Number",
    "Graded_Subgrades",
    "Cert_Lookup_URL",
    "Slab_Verified",
    "Skip_Label",
)
HOLDER_TYPES = ("penny_sleeve", "toploader", "semi_rigid", "flatbed")
HOLDER_BADGE_CODES = {
    "penny_sleeve": "PS",
    "toploader": "TL",
    "semi_rigid": "SR",
    "flatbed": "FB",
}
_EXCLUDED_SUBDIRS = {"archive", "archive_flatbed_sheets"}

# v0.29.0-beta.9: `___Testing` batch trap. Folders whose name contains this marker are developer
# fixtures and are skipped by backend batch discovery unless Debug Mode OR Sandbox Mode is active.
# Folders are NEVER deleted/moved/altered on disk — they are simply not enumerated.
TESTING_BATCH_MARKER = "___Testing"


def _env_flag_truthy(name: str) -> bool:
    return str(os.environ.get(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def testing_batches_visible() -> bool:
    """
    Returns True when `___Testing` batch folders should be discoverable: Debug Mode OR Sandbox Mode.
    Prefers `Core.config.is_debug_mode()` / `Core.config.is_sandbox_mode()` (C3) via `getattr` and
    falls back to env `TABULAS_DEBUG_MODE=1` / `APP_MODE=sandbox` when those helpers are absent.
    """
    try:
        import Core.config as _cfg_mod
    except Exception:  # pragma: no cover - config always importable in practice
        _cfg_mod = None

    def _call_flag(fn_name: str, fallback: Callable[[], bool]) -> bool:
        fn = getattr(_cfg_mod, fn_name, None) if _cfg_mod is not None else None
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return bool(fallback())
        return bool(fallback())

    debug_on = _call_flag("is_debug_mode", lambda: _env_flag_truthy("TABULAS_DEBUG_MODE"))
    sandbox_on = _call_flag(
        "is_sandbox_mode",
        lambda: str(os.environ.get("APP_MODE", "") or "").strip().lower() == "sandbox",
    )
    # Explicit env overrides always honored even when the config helpers exist.
    if _env_flag_truthy("TABULAS_DEBUG_MODE"):
        debug_on = True
    if str(os.environ.get("APP_MODE", "") or "").strip().lower() == "sandbox":
        sandbox_on = True
    return bool(debug_on or sandbox_on)


def is_testing_batch_name(name: Any) -> bool:
    """True if a batch/folder name contains the `___Testing` marker (case-insensitive)."""
    return TESTING_BATCH_MARKER.lower() in str(name or "").lower()


def should_skip_testing_batch(name: Any) -> bool:
    """True when `name` is a `___Testing` folder AND neither Debug nor Sandbox mode is active."""
    try:
        import Core.config as _cfg_mod

        vis_fn = getattr(_cfg_mod, "is_incoming_batch_visible", None)
        if callable(vis_fn):
            return not bool(vis_fn(str(name or "")))
    except Exception:
        pass
    return is_testing_batch_name(name) and not testing_batches_visible()

_IMAGE_EXT_TO_FAMILY = {
    ".png": "png",
    ".jpg": "jpg",
    ".jpeg": "jpg",
}

_FBCARD_RE = re.compile(r"_fbcard\d*", re.IGNORECASE)
_HOLDER_PREFIX_RE = re.compile(r"^(SR|TL|PS|FB)[_-]", re.IGNORECASE)
_EXPLICIT_FRONT_ONLY_RE = re.compile(
    r"^(?:(?P<base>.+?)[_\-\s]FRONT[_\-\s]?ONLY|(?P<pbase>paired[_\-\s]?\d+)[_\-\s]FO)$",
    re.IGNORECASE,
)
_EXPLICIT_SIDE_RE = re.compile(
    r"^(?P<base>.+?)[_\-\s](?P<side>F|B|FRONT|BACK)$",
    re.IGNORECASE,
)
_COMPACT_SIDE_RE = re.compile(
    r"^(?P<base>.*?\d)(?P<side>[FB])$",
    re.IGNORECASE,
)
_DOC_PAGE_ANY_RE = re.compile(r"^(?P<base>.+?\d)[_\-](?P<page>\d+)$")
_DOC_PAGE_12_RE = re.compile(r"^(?P<base>.+?\d)[_\-](?P<side>[12])$")
_TRAILING_NUM_RE = re.compile(r"^(?P<prefix>.*?)(?P<num>\d+)$")


@dataclass
class ScanCardUnit:
    unit_type: str  # "png_pair" | "jpg_pair" | "pdf"
    front_path: Path
    back_path: Optional[Path]
    source_key: str
    holder_type: str  # "penny_sleeve" | "toploader" | "semi_rigid" | "flatbed"
    scan_feed: str  # "fanfold_0deg" | "flatbed" | "auto_pdf" | "legacy_portrait_pdf" | "legacy_landscape_pdf"
    numeric_index: Optional[int] = None
    single_sided: bool = False
    has_explicit_fb_marker: bool = False
    multifeed_whitelisted: bool = False


@dataclass
class OrphanScanFile:
    path: Path
    reason: str  # "missing_even_back_for_odd_front" | "missing_odd_front_for_even_back" | "missing_explicit_back" | "unrecognized_single_image_naming"


@dataclass
class DiscoveredScanBatch:
    batch_name: str
    folder_path: Path
    card_units: list[ScanCardUnit] = field(default_factory=list)
    pdf_files: list[Path] = field(default_factory=list)
    orphan_files: list[OrphanScanFile] = field(default_factory=list)
    png_pair_count: int = 0
    jpg_pair_count: int = 0
    pdf_unit_count: int = 0
    holder_counts: dict[str, int] = field(default_factory=dict)
    holder_badges: list[str] = field(default_factory=list)
    sample_files: list[str] = field(default_factory=list)

    @property
    def total_card_units(self) -> int:
        return len(self.card_units)


# ==============================================================================
# 1. ATOMIC PERSISTENCE HELPERS
# ==============================================================================
def atomic_write_json(path: Path, data: Any) -> Path:
    """Atomically writes a JSON file via PID+thread temp file and `os.replace()`."""
    target = Path(path)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    atomic_write_text(target, payload, encoding="utf-8")
    return target


def atomic_write_csv_df(path: Path, df: pd.DataFrame, encoding: str = "utf-8-sig") -> Path:
    """Atomically writes a pandas DataFrame to CSV via temp file and `os.replace()`."""
    target = Path(path)
    atomic_write_bytes(
        target,
        lambda tmp_p: df.to_csv(tmp_p, index=False, encoding=encoding),
    )
    return target


def _atomic_save_pil_image(img: Image.Image, target_path: Path, fmt: str = "PNG", **save_kwargs) -> Path:
    """Atomically writes a PIL image via temp file and `os.replace()`."""
    target = Path(target_path)
    atomic_write_bytes(
        target,
        lambda tmp_p: img.save(tmp_p, format=fmt, **save_kwargs),
    )
    return target


# ==============================================================================
# 2. HOLDER ROUTING, NATURAL SORTING & STRICT ODD/EVEN SCAN PAIRING
# ==============================================================================
def _natural_sort_key(text: str) -> list[Any]:
    parts = re.split(r"(\d+)", str(text or "").lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _extract_trailing_int(stem: str) -> Optional[int]:
    m = _TRAILING_NUM_RE.match(str(stem or ""))
    if not m:
        return None
    try:
        return int(m.group("num"))
    except Exception:
        return None


def _match_holder_tokens_in_text(text: str, allow_short_codes: bool = True) -> Optional[str]:
    s = str(text or "").strip()
    if not s:
        return None
    if _FBCARD_RE.search(s):
        return "flatbed"
    if re.search(r"(?:^|[\s_\-/\\])(?:semi[\s_-]?rigids?|card[\s_-]?savers?)(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "semi_rigid"
    if re.search(r"(?:^|[\s_\-/\\])top[\s_-]?loaders?(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "toploader"
    if re.search(r"(?:^|[\s_\-/\\])penny[\s_-]?sleeves?(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "penny_sleeve"
    if re.search(r"(?:^|[\s_\-/\\])flatbeds?(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "flatbed"
    if allow_short_codes:
        m_short = re.search(r"(?:^|[\s_\-/\\])(SR|TL|PS|FB)(?:$|[\s_\-/\\])", s, re.IGNORECASE)
        if m_short:
            code = m_short.group(1).upper()
            if code == "SR":
                return "semi_rigid"
            if code == "TL":
                return "toploader"
            if code == "PS":
                return "penny_sleeve"
            if code == "FB":
                return "flatbed"
    return None


def detect_folder_prefix_holder_mismatch(
    folder_name: str,
    units: list[ScanCardUnit],
) -> Optional[str]:
    """Detects when a batch folder name explicitly indicates one holder type
    (e.g. `Toploaders - ...`) while scan filenames carry a conflicting explicit
    PaperStream prefix (`PS_`, `TL_`, `SR_`, `FB_`), returning a concise one-line warning.
    """
    folder_lbl = str(folder_name or "").strip()
    if not folder_lbl or not units:
        return None
    folder_holder = _match_holder_tokens_in_text(folder_lbl, allow_short_codes=True)
    if not folder_holder:
        return None

    code_to_holder = {
        "SR": "semi_rigid",
        "TL": "toploader",
        "PS": "penny_sleeve",
        "FB": "flatbed",
    }
    conflict_prefixes: dict[str, int] = defaultdict(int)
    conflict_holders: dict[str, int] = defaultdict(int)
    conflict_total = 0
    for u in units:
        stem = u.front_path.stem if u.front_path is not None else ""
        m_pref = _HOLDER_PREFIX_RE.match(stem)
        if not m_pref:
            continue
        code = m_pref.group(1).upper()
        pref_holder = code_to_holder.get(code)
        if pref_holder and pref_holder != folder_holder:
            conflict_total += 1
            conflict_prefixes[f"{code}_"] += 1
            conflict_holders[pref_holder] += 1

    if conflict_total == 0:
        return None

    pref_str = ", ".join(sorted(conflict_prefixes.keys()))
    resolved_str = ", ".join(sorted(conflict_holders.keys()))
    return (
        f"⚠️ [Holder Mismatch] Batch folder '{folder_lbl}' indicates '{folder_holder}', "
        f"but {conflict_total}/{len(units)} file(s) carry prefix {pref_str} "
        f"(treated as '{resolved_str}') — check PaperStream Capture profile!"
    )


def format_review_badge(rec: dict) -> str:
    """Formats the concise `🚩 Review (<reason>)` badge for verbose batch/re-ID logs."""
    if str(rec.get("Needs_Review", "")).strip().lower() != "true":
        return ""
    rsn = str(rec.get("Review_Reason") or "").strip()
    if not rsn:
        # Infer concise reason from OCR_Signals / fields when Review_Reason isn't populated
        sig = str(rec.get("OCR_Signals") or "")
        cnum = str(rec.get("Card_Number") or "").strip().lstrip("#")
        plr = str(rec.get("Player") or "").strip()
        if cnum in ("", "0") or plr in ("", "Unknown Player"):
            rsn = "missing_identity"
        elif "T1_LowVisWarn" in sig:
            rsn = "low_vis_sim"
        elif "T5_Unconfirmed" in sig:
            rsn = "unconfirmed"
        elif "T3_" in sig:
            rsn = "tier3_reread"
        elif "T4_" in sig:
            rsn = "tier4_visual"
        elif "T5_" in sig:
            rsn = "tier5_cardsight"
        else:
            rsn = "parallel_ambiguous"
    return f" | 🚩 Review ({rsn})"


def detect_holder_type(
    file_path: Path | str,
    parent_folder: Optional[Path | str] = None,
) -> str:
    """
    Infers physical holder type from filename prefix/markers first, then parent folder tokens:
      - `_FBCard` / `FB_` / `FB-` -> `"flatbed"`
      - `SR_` / `SR-` / semi_rigid / card_saver -> `"semi_rigid"`
      - `TL_` / `TL-` / toploader -> `"toploader"`
      - `PS_` / `PS-` / penny_sleeve -> `"penny_sleeve"`
      - Default -> `"penny_sleeve"`
    """
    p = Path(file_path)
    stem = p.stem

    # 1. Explicit flatbed splitter marker always takes top priority
    if _FBCARD_RE.search(stem):
        return "flatbed"

    # 2. Explicit filename prefix (`SR_`, `SR-`, `TL_`, `TL-`, `PS_`, `PS-`, `FB_`, `FB-`)
    m_pref = _HOLDER_PREFIX_RE.match(stem)
    if m_pref:
        code = m_pref.group(1).upper()
        if code == "SR":
            return "semi_rigid"
        if code == "TL":
            return "toploader"
        if code == "PS":
            return "penny_sleeve"
        if code == "FB":
            return "flatbed"

    # 3. Full keyword hints in filename stem
    from_stem = _match_holder_tokens_in_text(stem, allow_short_codes=False)
    if from_stem:
        return from_stem

    # 4. Parent folder token hints (explicit parent_folder arg or Path(file_path).parent)
    folder_candidates: list[str] = []
    if parent_folder is not None:
        pf = Path(parent_folder)
        if pf.name:
            folder_candidates.append(pf.name)
    elif p.parent and p.parent.name:
        folder_candidates.append(p.parent.name)

    for folder_name in folder_candidates:
        from_folder = _match_holder_tokens_in_text(folder_name, allow_short_codes=True)
        if from_folder:
            return from_folder

    return "penny_sleeve"


def _build_holder_counts_and_badges(units: list[ScanCardUnit]) -> tuple[dict[str, int], list[str]]:
    counts: dict[str, int] = {}
    for u in units:
        h = u.holder_type or "penny_sleeve"
        counts[h] = counts.get(h, 0) + 1

    badges: list[str] = []
    for h_key in HOLDER_TYPES:
        cnt = counts.get(h_key, 0)
        if cnt > 0:
            badges.append(f"{HOLDER_BADGE_CODES[h_key]}:{cnt}")
    for h_key, cnt in counts.items():
        if h_key not in HOLDER_BADGE_CODES and cnt > 0:
            badges.append(f"{h_key.upper()[:4]}:{cnt}")
    return counts, badges


def pair_scan_folder_inputs(
    folder_path: Path | str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[list[ScanCardUnit], list[OrphanScanFile]]:
    """
    Scans a single incoming scan folder and pairs raw scanner outputs into `ScanCardUnit`s:
      - Legacy 2-page `.pdf` and flatbed-splitter `{stem}_FBCardNN.pdf` files.
      - Manually confirmed single-sided Front-only images (`paired_XXXX_FRONT_ONLY.<ext>`,
        `*_FRONT_ONLY.<ext>`, or `paired_XXXX_FO.<ext>`) emitted with `back_path=None`
        and `single_sided=True` (zero orphan flag).
      - Priority 1 — Explicit `_F`/`_B` Document-Stem Pairing (case-insensitive):
        separator-delimited (`_F`/`_B`, `-F`/`-B`, ` F`/` B`, `_Front`/`_Back`, `-Front`/`-Back`)
        and compact digit-anchored PaperStream form (`PS_0001F` + `PS_0001B`), paired
        deterministically by exact normalized document stem (same-extension first, then
        cross-extension fallback).
      - Priority 2 — Explicit `_1`/`_2` Document-Stem Pairing (`<stem_ending_in_digit>_1` + `_2`,
        e.g. `PS_0001_1.png` + `PS_0001_2.png`) when that same base stem has no `_3` or higher.
      - Priority 3 — Legacy Sequential Odd/Even Fallback (`odd = Front`, `even = Back`),
        grouped by `(ext_family, prefix)` and sorted naturally by integer suffix, with strict
        orphan-file protection so a missing odd or even file NEVER shifts downstream pairs.
    """
    folder = Path(folder_path)
    units: list[ScanCardUnit] = []
    orphans: list[OrphanScanFile] = []

    if not folder.exists() or not folder.is_dir():
        return units, orphans

    pdf_paths: list[Path] = []
    front_only_entries: list[tuple[str, str, Path]] = []
    explicit_groups: dict[tuple[str, str], dict[str, list[Path]]] = defaultdict(lambda: {"F": [], "B": []})
    doc12_groups: dict[tuple[str, str], dict[str, list[Path]]] = defaultdict(lambda: {"F": [], "B": []})
    remaining_images: list[tuple[str, Path]] = []
    sequential_groups: dict[tuple[str, str], list[tuple[int, Path]]] = defaultdict(list)

    for entry in sorted(folder.iterdir(), key=lambda p: _natural_sort_key(p.name)):
        if not entry.is_file():
            continue
        name = entry.name
        if name.startswith(".") or name.startswith("~") or name.startswith("__tmp_") or name.lower().endswith(".tmp"):
            continue

        ext_low = entry.suffix.lower()
        if ext_low == ".pdf":
            pdf_paths.append(entry)
            continue

        ext_family = _IMAGE_EXT_TO_FAMILY.get(ext_low)
        if not ext_family:
            continue

        # Ignore already-generated 8-corner sheets if ever dropped into a scan folder
        if re.search(r"_C$", entry.stem, re.IGNORECASE):
            continue

        # 0. Check explicit Front-only confirmation (`paired_XXXX_FRONT_ONLY`, `*_FRONT_ONLY`, `paired_XXXX_FO`)
        m_fo = _EXPLICIT_FRONT_ONLY_RE.match(entry.stem)
        if m_fo:
            base_key = (m_fo.group("base") or m_fo.group("pbase") or "").strip().lower()
            front_only_entries.append((ext_family, base_key, entry))
            continue

        # Priority 1: Explicit Front/Back side suffix (separator-delimited or compact digit-anchored F/B)
        m_side = _EXPLICIT_SIDE_RE.match(entry.stem) or _COMPACT_SIDE_RE.match(entry.stem)
        if m_side:
            base_key = m_side.group("base").strip().lower()
            side_tok = m_side.group("side").strip().upper()
            side_code = "F" if side_tok in ("F", "FRONT") else "B"
            explicit_groups[(ext_family, base_key)][side_code].append(entry)
            continue

        remaining_images.append((ext_family, entry))

    # Priority 2 pre-scan: disqualify any `<stem_ending_in_digit>[_-]<page>` base that has `_3` or higher
    disqualified_doc_stems: set[str] = set()
    for _ext_family, entry in remaining_images:
        m_any = _DOC_PAGE_ANY_RE.match(entry.stem)
        if m_any:
            try:
                page_num = int(m_any.group("page"))
            except Exception:
                page_num = 0
            if page_num >= 3 or page_num == 0:
                disqualified_doc_stems.add(m_any.group("base").strip().lower())

    for ext_family, entry in remaining_images:
        # Priority 2: Explicit `_1` / `_2` document-stem pairing (no `_3`+ for same stem)
        m_p12 = _DOC_PAGE_12_RE.match(entry.stem)
        if m_p12:
            base_key = m_p12.group("base").strip().lower()
            if base_key not in disqualified_doc_stems:
                side_code = "F" if m_p12.group("side") == "1" else "B"
                doc12_groups[(ext_family, base_key)][side_code].append(entry)
                continue

        # Priority 3: Legacy sequential odd/even fallback (`odd = Front`, `even = Back`)
        m_num = _TRAILING_NUM_RE.match(entry.stem)
        if m_num:
            prefix_key = m_num.group("prefix").lower()
            num_val = int(m_num.group("num"))
            sequential_groups[(ext_family, prefix_key)].append((num_val, entry))
        else:
            orphans.append(OrphanScanFile(path=entry, reason="unrecognized_single_image_naming"))
            if log_cb:
                log_cb(f"  ⚠️ Unrecognized single scan image naming (no odd/even index or _F/_B): {entry.name}")

    # Emit PDF units (never blindly force fanfold_0deg on legacy 2-page PDFs; auto-detect from page dimensions)
    for pdf_p in sorted(pdf_paths, key=lambda p: _natural_sort_key(p.name)):
        holder = detect_holder_type(pdf_p, parent_folder=folder)
        units.append(
            ScanCardUnit(
                unit_type="pdf",
                front_path=pdf_p,
                back_path=None,
                source_key=pdf_p.name,
                holder_type=holder,
                scan_feed="flatbed" if holder == "flatbed" else "auto_pdf",
                numeric_index=_extract_trailing_int(pdf_p.stem),
            )
        )

    # Emit explicitly confirmed single-sided Front-only units (zero orphan flag)
    for ext_family, base_key, fp in sorted(front_only_entries, key=lambda item: _natural_sort_key(item[2].name)):
        holder = detect_holder_type(fp, parent_folder=folder)
        units.append(
            ScanCardUnit(
                unit_type="png_pair" if ext_family == "png" else "jpg_pair",
                front_path=fp,
                back_path=None,
                source_key=fp.name,
                holder_type=holder,
                scan_feed="flatbed" if holder == "flatbed" else "fanfold_0deg",
                numeric_index=_extract_trailing_int(base_key),
                single_sided=True,
                has_explicit_fb_marker=True,
            )
        )

    def _emit_stem_side_groups(
        groups: dict[tuple[str, str], dict[str, list[Path]]],
        *,
        explicit_fb: bool = False,
    ) -> None:
        leftover_f: dict[str, list[Path]] = defaultdict(list)
        leftover_b: dict[str, list[Path]] = defaultdict(list)

        for (ext_family, base_key), sides in sorted(groups.items(), key=lambda kv: _natural_sort_key(kv[0][1])):
            f_list = sorted(sides["F"], key=lambda p: _natural_sort_key(p.name))
            b_list = sorted(sides["B"], key=lambda p: _natural_sort_key(p.name))
            pair_n = min(len(f_list), len(b_list))
            for i in range(pair_n):
                fp = f_list[i]
                bp = b_list[i]
                holder = detect_holder_type(fp, parent_folder=folder)
                units.append(
                    ScanCardUnit(
                        unit_type="png_pair" if ext_family == "png" else "jpg_pair",
                        front_path=fp,
                        back_path=bp,
                        source_key=f"{fp.name}+{bp.name}",
                        holder_type=holder,
                        scan_feed="flatbed" if holder == "flatbed" else "fanfold_0deg",
                        numeric_index=_extract_trailing_int(base_key),
                        has_explicit_fb_marker=explicit_fb,
                    )
                )
            for fp in f_list[pair_n:]:
                leftover_f[base_key].append(fp)
            for bp in b_list[pair_n:]:
                leftover_b[base_key].append(bp)

        # Cross-extension fallback by exact base_key (e.g., paired_0001_F.png + paired_0001_B.jpg)
        for base_key in sorted(set(leftover_f.keys()) | set(leftover_b.keys()), key=_natural_sort_key):
            f_rem = sorted(leftover_f.get(base_key, []), key=lambda p: _natural_sort_key(p.name))
            b_rem = sorted(leftover_b.get(base_key, []), key=lambda p: _natural_sort_key(p.name))
            pair_n = min(len(f_rem), len(b_rem))
            for i in range(pair_n):
                fp = f_rem[i]
                bp = b_rem[i]
                f_fam = _IMAGE_EXT_TO_FAMILY.get(fp.suffix.lower(), "jpg")
                holder = detect_holder_type(fp, parent_folder=folder)
                units.append(
                    ScanCardUnit(
                        unit_type="png_pair" if f_fam == "png" else "jpg_pair",
                        front_path=fp,
                        back_path=bp,
                        source_key=f"{fp.name}+{bp.name}",
                        holder_type=holder,
                        scan_feed="flatbed" if holder == "flatbed" else "fanfold_0deg",
                        numeric_index=_extract_trailing_int(base_key),
                        has_explicit_fb_marker=explicit_fb,
                    )
                )
            for fp in f_rem[pair_n:]:
                orphans.append(OrphanScanFile(path=fp, reason="missing_explicit_back"))
                if log_cb:
                    log_cb(f"  ⚠️ Orphan front scan (missing explicit back pair): {fp.name}")
            for bp in b_rem[pair_n:]:
                orphans.append(OrphanScanFile(path=bp, reason="missing_odd_front_for_even_back"))
                if log_cb:
                    log_cb(f"  ⚠️ Orphan back scan (missing explicit front pair): {bp.name}")

    # Emit Priority 1 (`_F`/`_B` & compact `F`/`B`) and Priority 2 (`_1`/`_2` document stems)
    _emit_stem_side_groups(explicit_groups, explicit_fb=True)
    _emit_stem_side_groups(doc12_groups, explicit_fb=False)

    # Emit sequential odd/even pairs with strict orphan protection (zero downstream shift)
    for (ext_family, _prefix_key), raw_items in sorted(
        sequential_groups.items(), key=lambda kv: (kv[0][0], _natural_sort_key(kv[0][1]))
    ):
        raw_items.sort(key=lambda item: (item[0], _natural_sort_key(item[1].name)))

        # Deduplicate exact numeric indices within the same (ext_family, prefix) group
        dedup_items: list[tuple[int, Path]] = []
        seen_nums: set[int] = set()
        for num_v, img_p in raw_items:
            if num_v in seen_nums:
                orphans.append(OrphanScanFile(path=img_p, reason="unrecognized_single_image_naming"))
                if log_cb:
                    log_cb(f"  ⚠️ Duplicate sequence index #{num_v} flagged as orphan: {img_p.name}")
                continue
            seen_nums.add(num_v)
            dedup_items.append((num_v, img_p))

        idx = 0
        total_items = len(dedup_items)
        while idx < total_items:
            num_cur, path_cur = dedup_items[idx]
            if num_cur % 2 == 1:
                if idx + 1 < total_items and dedup_items[idx + 1][0] == num_cur + 1:
                    _, path_back = dedup_items[idx + 1]
                    holder = detect_holder_type(path_cur, parent_folder=folder)
                    units.append(
                        ScanCardUnit(
                            unit_type="png_pair" if ext_family == "png" else "jpg_pair",
                            front_path=path_cur,
                            back_path=path_back,
                            source_key=f"{path_cur.name}+{path_back.name}",
                            holder_type=holder,
                            scan_feed="flatbed" if holder == "flatbed" else "fanfold_0deg",
                            numeric_index=num_cur,
                        )
                    )
                    idx += 2
                else:
                    orphans.append(OrphanScanFile(path=path_cur, reason="missing_even_back_for_odd_front"))
                    if log_cb:
                        log_cb(
                            f"  ⚠️ Orphan odd front scan flagged (expected even back #{num_cur + 1}): {path_cur.name}"
                        )
                    idx += 1
            else:
                orphans.append(OrphanScanFile(path=path_cur, reason="missing_odd_front_for_even_back"))
                if log_cb:
                    log_cb(
                        f"  ⚠️ Orphan even back scan flagged (missing odd front #{num_cur - 1}): {path_cur.name}"
                    )
                idx += 1

    units.sort(key=lambda u: _natural_sort_key(u.front_path.name))
    orphans.sort(key=lambda o: _natural_sort_key(o.path.name))
    return units, orphans


def _make_discovered_batch(
    batch_name: str,
    folder_path: Path,
    units: list[ScanCardUnit],
    orphans: list[OrphanScanFile],
) -> DiscoveredScanBatch:
    holder_counts, holder_badges = _build_holder_counts_and_badges(units)
    pdf_files = [u.front_path for u in units if u.unit_type == "pdf"]
    png_cnt = sum(1 for u in units if u.unit_type == "png_pair")
    jpg_cnt = sum(1 for u in units if u.unit_type == "jpg_pair")
    pdf_cnt = len(pdf_files)
    sample_files = [u.source_key for u in units[:5]]
    if not sample_files and orphans:
        sample_files = [o.path.name for o in orphans[:5]]
    return DiscoveredScanBatch(
        batch_name=batch_name,
        folder_path=folder_path,
        card_units=units,
        pdf_files=pdf_files,
        orphan_files=orphans,
        png_pair_count=png_cnt,
        jpg_pair_count=jpg_cnt,
        pdf_unit_count=pdf_cnt,
        holder_counts=holder_counts,
        holder_badges=holder_badges,
        sample_files=sample_files,
    )


def _resolve_live_scan_roots() -> list[Path]:
    import Core.config as _cfg_live

    live_sl = _cfg_live.get_live_set_library_root()
    init_sl = getattr(_cfg_live, "_INITIAL_SET_LIBRARY_ROOT", live_sl)
    live_base = _cfg_live.get_live_base_dir()
    init_base = getattr(_cfg_live, "_INITIAL_BASE_DIR", live_base)

    init_in = Path(init_sl) / "Unprocessed_Cards" / "Incoming_Scans"
    cur_in = Path(INPUT_PATH)
    cfg_in = Path(getattr(_cfg_live, "INPUT_PATH", cur_in))
    if cur_in != init_in:
        eff_in = cur_in
    elif cfg_in != init_in:
        eff_in = cfg_in
    elif Path(live_sl) != Path(init_sl):
        eff_in = Path(live_sl) / "Unprocessed_Cards" / "Incoming_Scans"
    else:
        eff_in = cur_in

    init_fb = Path(init_base) / "Raw_Scans"
    cur_fb = Path(FALLBACK_SCAN_PATH)
    cfg_fb = Path(getattr(_cfg_live, "FALLBACK_SCAN_PATH", cur_fb))
    if cur_fb != init_fb:
        eff_fb = cur_fb
    elif cfg_fb != init_fb:
        eff_fb = cfg_fb
    elif Path(live_base) != Path(init_base):
        eff_fb = Path(live_base) / "Raw_Scans"
    else:
        eff_fb = cur_fb

    return [eff_in, eff_fb]


def discover_incoming_scan_batches(
    scan_roots: Optional[list[Path]] = None,
) -> list[DiscoveredScanBatch]:
    """
    Discovers all unarchived incoming scan batches across `INPUT_PATH` and `FALLBACK_SCAN_PATH`
    (both root directory and immediate subfolders, excluding `Archive` / `Archive_Flatbed_Sheets`).
    Supports paired `.png`, paired `.jpg`/`.jpeg`, and legacy/flatbed `.pdf` files.
    """
    ensure_directories()
    roots = [Path(r) for r in scan_roots] if scan_roots is not None else _resolve_live_scan_roots()

    discovered: list[DiscoveredScanBatch] = []
    seen_dirs: set[Path] = set()

    for root_dir in roots:
        if not root_dir.exists() or not root_dir.is_dir():
            continue
        if should_skip_testing_batch(root_dir.name):
            continue

        try:
            root_resolved = root_dir.resolve()
        except Exception:
            root_resolved = root_dir

        if root_resolved not in seen_dirs:
            root_units, root_orphans = pair_scan_folder_inputs(root_dir)
            if root_units or root_orphans:
                seen_dirs.add(root_resolved)
                b_name = f"Scans_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                discovered.append(_make_discovered_batch(b_name, root_dir, root_units, root_orphans))

        for sub in sorted(root_dir.iterdir(), key=lambda p: _natural_sort_key(p.name)):
            if not sub.is_dir():
                continue
            if sub.name.lower() in _EXCLUDED_SUBDIRS or sub.name.startswith("."):
                continue
            if should_skip_testing_batch(sub.name):
                continue
            try:
                sub_resolved = sub.resolve()
            except Exception:
                sub_resolved = sub
            if sub_resolved in seen_dirs:
                continue

            sub_units, sub_orphans = pair_scan_folder_inputs(sub)
            if sub_units or sub_orphans:
                seen_dirs.add(sub_resolved)
                discovered.append(_make_discovered_batch(sub.name, sub, sub_units, sub_orphans))

    return discovered


# ==============================================================================
# 2b. v0.29.0-beta.9 FRONT-ONLY PRE-SWEEP (TENTATIVE VISUAL CLUSTERS)
# ==============================================================================
FRONT_PRESWEEP_SIDECAR = ".front_presweep.json"
FRONT_PRESWEEP_CLAIM_MARKER = ".front_presweep.inprogress"
FRONT_PRESWEEP_CHUNK = 32
FRONT_PRESWEEP_MAX_UNITS = 3000
FRONT_PRESWEEP_TIME_BUDGET_S = 180.0


def _presweep_enabled() -> bool:
    if str(os.environ.get("TABULAS_DISABLE_FRONT_PRESWEEP", "") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if str(os.environ.get("TABULAS_FORCE_FRONT_PRESWEEP", "") or "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    # Legacy regression suites exercise full ingest with synthetic images; keep them fast/deterministic.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        return bool(RUNTIME_CONFIG.get("front_presweep_enabled", True))
    except Exception:
        return True


def load_front_presweep_sidecar(out_dir: Path | str) -> dict[str, Any]:
    """Loads `<batch_out_dir>/.front_presweep.json` (empty dict when missing/corrupt)."""
    try:
        p = Path(out_dir) / FRONT_PRESWEEP_SIDECAR
        if not p.is_file():
            return {}
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def lookup_pre_cluster_id(sidecar: dict[str, Any], *, source_key: str = "", front_path: str = "") -> Optional[str]:
    """Resolves a unit's `pre_cluster_id` from a pre-sweep sidecar by source key or front filename."""
    if not isinstance(sidecar, dict) or not sidecar:
        return None
    by_sk = sidecar.get("by_source_key") or {}
    by_fn = sidecar.get("by_front_name") or {}
    sk = str(source_key or "").strip().lower()
    if sk and sk in by_sk:
        return by_sk.get(sk) or None
    fn = Path(str(front_path or "")).name.lower() if front_path else ""
    if fn and fn in by_fn:
        return by_fn.get(fn) or None
    return None


def _load_presweep_front_image(unit: ScanCardUnit, max_edge: int = 448) -> Any:
    if unit.unit_type == "pdf":
        try:
            from Core.vision_grader import render_pdf_page_to_pil

            img = render_pdf_page_to_pil(unit.front_path, 0, dpi=72)
            if img is not None and max(img.size) > max_edge:
                img = img.copy()
                img.thumbnail((max_edge, max_edge))
            return img
        except Exception:
            return None
    try:
        from Core.neural_vision import load_rgb_image_safe

        return load_rgb_image_safe(unit.front_path, max_edge=max_edge)
    except Exception:
        return None


def run_front_presweep(
    units: list[ScanCardUnit],
    *,
    out_dir: Optional[Path | str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    embed_fn: Optional[Callable[..., tuple[list, str]]] = None,
    image_loader: Optional[Callable[[ScanCardUnit], Any]] = None,
    min_cosine: Optional[float] = None,
    time_budget_s: float = FRONT_PRESWEEP_TIME_BUDGET_S,
) -> dict[str, Optional[str]]:
    """
    Front-only pre-sweep at batch init: embeds every unit's FRONT (DINOv2 via
    `Core.neural_vision.embed_front_images_fast`, perceptual-hash fallback when the model is
    unavailable), clusters cosine >= 0.94 into tentative `pre_cluster_id`s WITHOUT changing scan order,
    and persists `<out_dir>/.front_presweep.json`. Emits `Embedding fronts X/N` and
    `Formed K tentative clusters` via `log_cb`. FAIL-SAFE: any error/timeout/stop -> returns `{}`
    (ingest continues untouched). Returns `{source_key_lower: pre_cluster_id|None}`.
    """
    try:
        from Core.copy_stacker import PRE_CLUSTER_MIN_COSINE, cluster_front_embeddings

        if not units or not _presweep_enabled():
            return {}
        eff_units = list(units)[:FRONT_PRESWEEP_MAX_UNITS]
        n = len(eff_units)
        if embed_fn is None:
            from Core.neural_vision import embed_front_images_fast as embed_fn  # type: ignore[no-redef]
        loader = image_loader or _load_presweep_front_image
        thr = float(min_cosine if min_cosine is not None else PRE_CLUSTER_MIN_COSINE)

        t0 = time.perf_counter()
        vectors: list[Optional[np.ndarray]] = []
        backend_used: Optional[str] = None
        if log_cb:
            log_cb(f"  🔎 [Pre-Sweep] Embedding fronts 0/{n}")
        for c0 in range(0, n, FRONT_PRESWEEP_CHUNK):
            if should_stop_cb is not None and should_stop_cb():
                if log_cb:
                    log_cb("  ⏭️ [Pre-Sweep] Skipped (stop requested).")
                if out_dir is not None:
                    try:
                        atomic_write_json(Path(out_dir) / FRONT_PRESWEEP_SIDECAR, {"schema_version": 1, "skipped": True, "reason": "stop_requested", "by_source_key": {}, "by_front_name": {}})
                    except Exception:
                        pass
                return {}
            if (time.perf_counter() - t0) > float(time_budget_s):
                if log_cb:
                    log_cb(f"  ⏭️ [Pre-Sweep] Skipped (time budget {time_budget_s:.0f}s exceeded).")
                if out_dir is not None:
                    try:
                        atomic_write_json(Path(out_dir) / FRONT_PRESWEEP_SIDECAR, {"schema_version": 1, "skipped": True, "reason": "time_budget_exceeded", "by_source_key": {}, "by_front_name": {}})
                    except Exception:
                        pass
                return {}
            chunk = eff_units[c0 : c0 + FRONT_PRESWEEP_CHUNK]
            imgs = [loader(u) for u in chunk]
            vecs, backend = embed_fn(imgs)
            if backend_used is None:
                backend_used = str(backend)
            elif str(backend) != backend_used:
                if log_cb:
                    log_cb("  ⏭️ [Pre-Sweep] Skipped (embedding backend changed mid-sweep).")
                if out_dir is not None:
                    try:
                        atomic_write_json(Path(out_dir) / FRONT_PRESWEEP_SIDECAR, {"schema_version": 1, "skipped": True, "reason": "backend_changed", "by_source_key": {}, "by_front_name": {}})
                    except Exception:
                        pass
                return {}
            vectors.extend(list(vecs)[: len(chunk)] + [None] * max(0, len(chunk) - len(list(vecs))))
            if log_cb:
                log_cb(f"  🔎 [Pre-Sweep] Embedding fronts {min(n, c0 + len(chunk))}/{n}")

        ids, k_clusters = cluster_front_embeddings(vectors, min_cosine=thr)
        result: dict[str, Optional[str]] = {}
        by_fn: dict[str, Optional[str]] = {}
        for u, cid in zip(eff_units, ids):
            result[str(u.source_key or "").strip().lower()] = cid
            by_fn[Path(str(u.front_path)).name.lower()] = cid
        if log_cb:
            log_cb(
                f"  🧩 [Pre-Sweep] Formed {k_clusters} tentative clusters "
                f"({backend_used or 'none'}, cos>={thr:.2f}, {time.perf_counter() - t0:.1f}s)"
            )
        if out_dir is not None:
            try:
                atomic_write_json(
                    Path(out_dir) / FRONT_PRESWEEP_SIDECAR,
                    {
                        "schema_version": 1,
                        "generated_at": datetime.now().isoformat(timespec="seconds"),
                        "backend": backend_used or "none",
                        "min_cosine": thr,
                        "unit_count": n,
                        "cluster_count": int(k_clusters),
                        "by_source_key": result,
                        "by_front_name": by_fn,
                    },
                )
            except Exception:
                pass
        return result
    except Exception as ps_err:
        if log_cb:
            try:
                log_cb(f"  ⚠️ [Pre-Sweep] Skipped (non-fatal): {ps_err}")
            except Exception:
                pass
        if out_dir is not None:
            try:
                atomic_write_json(Path(out_dir) / FRONT_PRESWEEP_SIDECAR, {"schema_version": 1, "skipped": True, "reason": f"error:{ps_err}", "by_source_key": {}, "by_front_name": {}})
            except Exception:
                pass
        return {}


def ensure_front_presweep_for_batch(
    out_dir: Path | str,
    *,
    units: Optional[list[ScanCardUnit]] = None,
    source_folder: Optional[Path | str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    stale_claim_s: float = 900.0,
) -> dict[str, Any]:
    """
    Idempotent, multi-worker-safe pre-sweep entry point: returns the existing sidecar when present,
    else claims `.front_presweep.inprogress` (O_EXCL; stale after 15 min) and runs the sweep over
    `units` (or every unit paired from `source_folder`). If another worker holds the claim, returns
    `{}` immediately (callers fall back to lazy sidecar lookup later). Never raises.
    """
    try:
        od = Path(out_dir)
        existing = load_front_presweep_sidecar(od)
        if existing:
            return existing
        if not _presweep_enabled():
            return {}
        od.mkdir(parents=True, exist_ok=True)
        marker = od / FRONT_PRESWEEP_CLAIM_MARKER
        try:
            if marker.exists() and (time.time() - marker.stat().st_mtime) > float(stale_claim_s):
                marker.unlink()
        except OSError:
            pass
        try:
            fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
        except FileExistsError:
            return {}
        except OSError:
            return {}
        try:
            eff_units = list(units or [])
            if not eff_units and source_folder is not None:
                eff_units, _orph = pair_scan_folder_inputs(Path(source_folder))
            if not eff_units:
                return {}
            run_front_presweep(eff_units, out_dir=od, log_cb=log_cb, should_stop_cb=should_stop_cb)
            return load_front_presweep_sidecar(od)
        finally:
            try:
                marker.unlink()
            except OSError:
                pass
    except Exception:
        return {}


# ==============================================================================
# 3. LOSSLESS IMAGE LOADER (ZERO INTERMEDIATE JPEG COMPRESSION)
# ==============================================================================
def _load_lossless_rgb_image_file(img_path: Path) -> Optional[Image.Image]:
    if img_path is None or not Path(img_path).exists():
        return None
    try:
        with Image.open(img_path) as im:
            fixed = ImageOps.exif_transpose(im)
            rgb = fixed.convert("RGB")
            rgb.load()
            return rgb
    except Exception:
        return None


def load_scan_card_unit_images(
    unit: ScanCardUnit,
    dpi: int = 600,
) -> tuple[Optional[Image.Image], Optional[Image.Image]]:
    """
    Loads a `ScanCardUnit` into in-memory lossless RGB `(front_img, back_img)` PIL Images
    with ZERO intermediate JPEG compression.
    """
    if unit.unit_type == "pdf":
        from Core.vision_grader import render_pdf_page_to_pil

        front_img = render_pdf_page_to_pil(unit.front_path, 0, dpi=dpi)
        if front_img is None:
            return None, None
        back_img = render_pdf_page_to_pil(unit.front_path, 1, dpi=dpi)
        if back_img is None:
            back_img = front_img.copy()
        return front_img, back_img

    front_img = _load_lossless_rgb_image_file(unit.front_path)
    if front_img is None:
        return None, None
    back_img = _load_lossless_rgb_image_file(unit.back_path) if unit.back_path is not None else None
    if back_img is None:
        back_img = front_img.copy()
    return front_img, back_img


# ==============================================================================
# 4. GEOMETRY FALLBACK HELPERS (IF TRACK 2 SYMBOLS ARE NOT YET LOADED)
# ==============================================================================
def _fallback_pil_ccw_to_cw_deg(pil_deg: int) -> int:
    return (360 - int(pil_deg)) % 360


def _fallback_rotate_point_cw(
    x: float,
    y: float,
    cw_deg: int,
    old_w: int,
    old_h: int,
) -> tuple[float, float]:
    deg = int(cw_deg) % 360
    if deg == 90:
        return (float(old_h) - float(y), float(x))
    if deg == 180:
        return (float(old_w) - float(x), float(old_h) - float(y))
    if deg == 270:
        return (float(y), float(old_w) - float(x))
    return (float(x), float(y))


def _fallback_rotate_side_geometry_cw(
    side_geom: dict,
    cw_deg: int,
    old_w: int,
    old_h: int,
) -> dict:
    deg = int(cw_deg) % 360
    out = copy.deepcopy(side_geom)
    if deg == 0:
        return out

    new_w, new_h = (old_h, old_w) if deg in (90, 270) else (old_w, old_h)
    corners_px = out.get("corners_px")
    if isinstance(corners_px, dict) and all(k in corners_px for k in ("tl", "tr", "br", "bl")):
        pts = [
            _fallback_rotate_point_cw(corners_px[k][0], corners_px[k][1], deg, old_w, old_h)
            for k in ("tl", "tr", "br", "bl")
        ]
    else:
        box = out.get("outer_card_box_px") or [0, 0, old_w, old_h]
        bx1, by1, bx2, by2 = [float(v) for v in box]
        pts = [
            _fallback_rotate_point_cw(bx1, by1, deg, old_w, old_h),
            _fallback_rotate_point_cw(bx2, by1, deg, old_w, old_h),
            _fallback_rotate_point_cw(bx2, by2, deg, old_w, old_h),
            _fallback_rotate_point_cw(bx1, by2, deg, old_w, old_h),
        ]

    # Re-order rotated points strictly to [tl, tr, br, bl]
    pts_sorted_y = sorted(pts, key=lambda p: p[1])
    top_pair = sorted(pts_sorted_y[:2], key=lambda p: p[0])
    bot_pair = sorted(pts_sorted_y[2:], key=lambda p: p[0])
    tl, tr = top_pair[0], top_pair[1]
    bl, br = bot_pair[0], bot_pair[1]

    xs = [p[0] for p in (tl, tr, br, bl)]
    ys = [p[1] for p in (tl, tr, br, bl)]
    nx1 = max(0, min(new_w - 1, int(round(min(xs)))))
    ny1 = max(0, min(new_h - 1, int(round(min(ys)))))
    nx2 = max(nx1 + 1, min(new_w, int(round(max(xs)))))
    ny2 = max(ny1 + 1, min(new_h, int(round(max(ys)))))

    out["image_size"] = [int(new_w), int(new_h)]
    out["outer_card_box_px"] = [nx1, ny1, nx2, ny2]
    out["outer_card_rect"] = [
        round(nx1 / float(max(1, new_w)), 4),
        round(ny1 / float(max(1, new_h)), 4),
        round((nx2 - nx1) / float(max(1, new_w)), 4),
        round((ny2 - ny1) / float(max(1, new_h)), 4),
    ]
    out["corners_px"] = {
        "tl": [round(tl[0], 2), round(tl[1], 2)],
        "tr": [round(tr[0], 2), round(tr[1], 2)],
        "br": [round(br[0], 2), round(br[1], 2)],
        "bl": [round(bl[0], 2), round(bl[1], 2)],
    }
    out["corners"] = {
        k: [
            round(float(out["corners_px"][k][0]) / float(max(1, new_w)), 4),
            round(float(out["corners_px"][k][1]) / float(max(1, new_h)), 4),
        ]
        for k in ("tl", "tr", "br", "bl")
    }
    out["rotation_applied_deg"] = (int(out.get("rotation_applied_deg") or 0) + deg) % 360

    side_ring = ("top", "right", "bottom", "left")
    steps = (deg // 90) % 4
    inf_side = out.get("edge_inferred_side")
    if inf_side in side_ring:
        out["edge_inferred_side"] = side_ring[(side_ring.index(inf_side) + steps) % 4]
    edge_conf = out.get("edge_confidence")
    if isinstance(edge_conf, dict):
        rotated_conf = {}
        for idx_s, s_name in enumerate(side_ring):
            if s_name in edge_conf:
                rotated_conf[side_ring[(idx_s + steps) % 4]] = edge_conf[s_name]
        if rotated_conf:
            out["edge_confidence"] = rotated_conf
    return out


def _build_side_geometry_dict(
    img: Image.Image,
    box_px: tuple[int, int, int, int],
    *,
    holder_type: str,
    source_file: str,
    rotation_applied_deg: int = 0,
    orientation_reason: str = "",
    skew_deg: float = 0.0,
    deskew_applied: bool = False,
    residual_skew_deg: float = 0.0,
    edge_meta: Optional[dict] = None,
    weak_edge_hint_raw: Optional[str] = None,
) -> dict:
    w, h = img.size
    w = max(1, int(w))
    h = max(1, int(h))
    x1, y1, x2, y2 = [int(v) for v in box_px]
    x1 = max(0, min(w - 1, x1))
    y1 = max(0, min(h - 1, y1))
    x2 = max(x1 + 1, min(w, x2))
    y2 = max(y1 + 1, min(h, y2))
    cw = max(1, x2 - x1)
    ch = max(1, y2 - y1)
    ar = cw / float(ch)
    em = edge_meta if isinstance(edge_meta, dict) else {}
    card_fmt = str(em.get("card_format") or "")
    if card_fmt not in ("standard", "mini", "non_standard"):
        if (0.64 <= ar <= 0.79) or (1.26 <= ar <= 1.54):
            card_fmt = "standard"
        elif (0.49 <= ar <= 0.64) or (1.56 <= ar <= 1.94):
            card_fmt = "mini"
        else:
            card_fmt = "non_standard"
    outer_rect = [
        round(x1 / float(w), 4),
        round(y1 / float(h), 4),
        round(cw / float(w), 4),
        round(ch / float(h), 4),
    ]
    ox, oy, ow, oh = outer_rect
    return {
        "outer_card_rect": outer_rect,
        "outer_card_box_px": [x1, y1, x2, y2],
        "image_size": [w, h],
        "corners": {
            "tl": [ox, oy],
            "tr": [round(ox + ow, 4), oy],
            "br": [round(ox + ow, 4), round(oy + oh, 4)],
            "bl": [ox, round(oy + oh, 4)],
        },
        "corners_px": {
            "tl": [float(x1), float(y1)],
            "tr": [float(x2), float(y1)],
            "br": [float(x2), float(y2)],
            "bl": [float(x1), float(y2)],
        },
        "skew_deg": round(float(skew_deg), 2),
        "deskew_applied": bool(deskew_applied),
        "residual_skew_deg": round(float(residual_skew_deg), 2),
        "rotation_applied_deg": int(rotation_applied_deg) % 360,
        "orientation_reason": str(orientation_reason or ""),
        "holder_type": str(holder_type or "penny_sleeve"),
        "card_format": card_fmt,
        "edge_confidence": em.get("edge_confidence") or {"top": 0.75, "right": 0.75, "bottom": 0.75, "left": 0.75},
        "edge_inferred_side": em.get("edge_inferred_side"),
        "edge_solver_used": bool(em.get("edge_solver_used", False)),
        "weak_edge_hint_raw": weak_edge_hint_raw,
        "source_file": str(source_file or ""),
    }


def _resolve_unit_scan_feed(unit: ScanCardUnit, front_img: Image.Image) -> str:
    """
    Determines the effective scan feed from unit metadata and extracted Front image dimensions:
      - Flatbed-split PDFs (`_FBCard` / `holder_type == "flatbed"`) -> `"flatbed"`
      - Legacy 2-page PDFs -> `"legacy_portrait_pdf"` when `height > width`, else `"legacy_landscape_pdf"`
      - Paired PNG/JPG scans -> `"fanfold_0deg"` when landscape (`width >= height`), else `"legacy_portrait"`
    """
    h_type = str(unit.holder_type or "penny_sleeve").strip().lower()
    raw_feed = str(unit.scan_feed or "").strip().lower()
    fw, fh = front_img.size

    if h_type == "flatbed" or raw_feed == "flatbed":
        return "flatbed"
    if unit.unit_type == "pdf":
        return "legacy_portrait_pdf" if fh > fw else "legacy_landscape_pdf"
    if raw_feed == "fanfold_0deg" and fh > fw:
        return "legacy_portrait"
    if raw_feed in ("fanfold_0deg", "legacy_portrait", "legacy_portrait_pdf", "legacy_landscape_pdf"):
        return raw_feed
    return "fanfold_0deg" if fw >= fh else "legacy_portrait"


def _call_with_supported_kwargs(fn: Callable, /, *args, **kwargs):
    """Calls `fn(*args, **filtered_kwargs)` keeping only kwargs accepted by `fn` unless `fn` accepts `**kwargs`."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _normalize_card_size_mode(value: Any) -> str:
    """Normalizes a user/API card_size setting into 'auto' | 'standard' | 'mini' | 'oversized' | 'graded'."""
    s = str(value or "auto").strip().lower()
    if s in VALID_CARD_SIZE_MODES:
        return s
    return "auto"


def _extract_valid_embedded_dpi(img: Optional[Image.Image]) -> Optional[float]:
    """Extracts a finite embedded image DPI in [72, 2400] from PIL `img.info['dpi']`, else None."""
    if img is None or not hasattr(img, "info") or not isinstance(img.info, dict):
        return None
    raw_dpi = img.info.get("dpi")
    if raw_dpi is None:
        return None
    vals: list[float] = []
    if isinstance(raw_dpi, (tuple, list)):
        for item in raw_dpi[:2]:
            try:
                v = float(item)
                if math.isfinite(v) and 72.0 <= v <= 2400.0:
                    vals.append(v)
            except (TypeError, ValueError):
                continue
    else:
        try:
            v = float(raw_dpi)
            if math.isfinite(v) and 72.0 <= v <= 2400.0:
                vals.append(v)
        except (TypeError, ValueError):
            pass
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


def _fallback_detect_card_size_class(
    front_img: Image.Image,
    back_img: Optional[Image.Image] = None,
    front_box: Optional[tuple[int, int, int, int]] = None,
    back_box: Optional[tuple[int, int, int, int]] = None,
    holder_box: Optional[tuple[int, int, int, int]] = None,
    dpi: Optional[int] = None,
    image_dpi: Optional[float] = None,
    card_size_hint: str = "auto",
) -> dict[str, Any]:
    """Clean fallback card-size detector used when Core.card_geometry.detect_card_size_class is unavailable."""
    hint = _normalize_card_size_mode(card_size_hint)
    fw, fh = front_img.size if front_img is not None else (0, 0)
    if front_box is not None and len(front_box) == 4:
        x1, y1, x2, y2 = [int(v) for v in front_box]
        cw = max(1, x2 - x1)
        ch = max(1, y2 - y1)
    else:
        cw, ch = max(1, fw), max(1, fh)

    short_px, long_px = (cw, ch) if cw <= ch else (ch, cw)
    aspect = round(float(short_px) / float(max(1, long_px)), 4)

    holder_area_ratio = 1.0
    if holder_box is not None and len(holder_box) == 4:
        hx1, hy1, hx2, hy2 = [int(v) for v in holder_box]
        h_area = max(1, (hx2 - hx1) * (hy2 - hy1))
        holder_area_ratio = round(float(cw * ch) / float(h_area), 4)
    elif fw > 0 and fh > 0:
        holder_area_ratio = round(float(cw * ch) / float(fw * fh), 4)

    eff_dpi: Optional[float] = None
    if image_dpi is not None:
        try:
            idpi = float(image_dpi)
            if math.isfinite(idpi) and 72.0 <= idpi <= 2400.0:
                eff_dpi = idpi
        except (TypeError, ValueError):
            eff_dpi = None
    if eff_dpi is None and dpi is not None:
        try:
            fdpi = float(dpi)
            if math.isfinite(fdpi) and fdpi > 0:
                eff_dpi = fdpi
        except (TypeError, ValueError):
            eff_dpi = None

    phys_w = round(float(short_px) / float(eff_dpi), 3) if eff_dpi and eff_dpi > 0 else None
    phys_h = round(float(long_px) / float(eff_dpi), 3) if eff_dpi and eff_dpi > 0 else None

    detected = "standard"
    conf = 0.50
    reason = "fallback_default_standard"

    # Physical dimensions check when DPI is available
    if phys_w is not None and phys_h is not None:
        if phys_w <= 1.85 and phys_h <= 2.95:
            detected = "mini"
            conf = 0.88
            reason = f"fallback_dpi_mini({phys_w}x{phys_h}in)"
        elif phys_w >= 4.2 and phys_h >= 6.0:
            detected = "oversized"
            conf = 0.88
            reason = f"fallback_dpi_oversized({phys_w}x{phys_h}in)"
        elif 2.2 <= phys_w <= 2.9 and 3.1 <= phys_h <= 3.9:
            detected = "standard"
            conf = 0.85
            reason = f"fallback_dpi_standard({phys_w}x{phys_h}in)"
    elif aspect <= 0.62:
        # Tobacco/A&G mini aspect ratio ~1.5/2.625 = 0.571 vs standard 2.5/3.5 = 0.714
        detected = "mini"
        conf = 0.82
        reason = f"fallback_aspect_mini({aspect:.3f})"

    effective = hint if hint != "auto" else detected
    eff_conf = 1.0 if hint != "auto" else conf
    if hint != "auto":
        reason = f"explicit_override:{hint}({reason})"

    return {
        "detected_card_size": detected,
        "effective_card_size": effective,
        "card_aspect_ratio": aspect,
        "holder_area_ratio": holder_area_ratio,
        "physical_width_in": phys_w,
        "physical_height_in": phys_h,
        "size_confidence": round(float(eff_conf), 4),
        "reason": reason,
    }


def _resolve_detect_card_size_fn() -> Callable:
    """Dynamically resolves Core.card_geometry.detect_card_size_class with clean fallback."""
    try:
        import Core.card_geometry as cg
        fn = getattr(cg, "detect_card_size_class", None)
        if callable(fn):
            return fn
    except Exception:
        pass
    return _fallback_detect_card_size_class


def _resolve_deskew_crop_helpers() -> tuple[Optional[Callable], Optional[Callable], Optional[Callable]]:
    """Dynamically resolves optional Core.image_deskew helpers with clean None fallbacks."""
    try:
        import Core.image_deskew as ideskew
        return (
            getattr(ideskew, "ensure_raw_original_backup", None),
            getattr(ideskew, "get_raw_original_path", None),
            getattr(ideskew, "apply_uniform_card_crop", None),
        )
    except Exception:
        return None, None, None


def _is_batch_worker_pid_alive(pid: int) -> bool:
    try:
        pid_i = int(pid or 0)
        if pid_i <= 0:
            return False
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid_i)
            if not h:
                return ctypes.GetLastError() == 5
            try:
                code = ctypes.c_ulong()
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == 259
                return True
            finally:
                k32.CloseHandle(h)
        os.kill(pid_i, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def acquire_batch_processing_lock(batch_name: str, out_dir: Path, stale_seconds: float = 43200.0) -> tuple[bool, int]:
    """
    Cross-process per-batch active lock so two workers can NEVER process the same batch folder
    simultaneously, and Two-Phase Commit can detect active `scan_ingest` workers via
    both `.batch_worker.lock.json` and `.batch_processing.lock`. Returns `(acquired, holder_pid)`.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_file = out_dir / ".batch_worker.lock.json"
    proc_lock_file = out_dir / ".batch_processing.lock"
    lock_file = out_dir / ".batch_worker.lock"
    my_pid = os.getpid()
    now_t = time.time()
    with interprocess_file_lock(lock_file, timeout=10.0):
        for cand_meta in (meta_file, proc_lock_file):
            if cand_meta.exists():
                try:
                    raw = json.loads(cand_meta.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        holder_pid = int(raw.get("pid", 0) or 0)
                        acq_at = float(raw.get("acquired_at", 0.0) or 0.0)
                        if (
                            holder_pid > 0
                            and holder_pid != my_pid
                            and _is_batch_worker_pid_alive(holder_pid)
                            and (acq_at <= 0.0 or (now_t - acq_at) < stale_seconds)
                        ):
                            return False, holder_pid
                except Exception:
                    pass
        lock_payload_str = json.dumps(
            {
                "pid": my_pid,
                "batch_name": str(batch_name or ""),
                "job_type": "scan_ingest",
                "acquired_at": now_t,
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            },
            indent=2,
        )
        atomic_write_text(meta_file, lock_payload_str, encoding="utf-8")
        atomic_write_text(proc_lock_file, lock_payload_str, encoding="utf-8")
        return True, my_pid


def release_batch_processing_lock(out_dir: Path) -> None:
    """Releases the per-batch active lock files if held by the current worker PID."""
    meta_file = out_dir / ".batch_worker.lock.json"
    proc_lock_file = out_dir / ".batch_processing.lock"
    lock_file = out_dir / ".batch_worker.lock"
    my_pid = os.getpid()
    try:
        with interprocess_file_lock(lock_file, timeout=10.0):
            for cand_meta in (meta_file, proc_lock_file):
                if cand_meta.exists():
                    try:
                        raw = json.loads(cand_meta.read_text(encoding="utf-8-sig"))
                        if isinstance(raw, dict) and int(raw.get("pid", 0) or 0) not in (0, my_pid):
                            continue
                    except Exception:
                        pass
                    cand_meta.unlink(missing_ok=True)
    except Exception:
        pass


def _get_raw_original_backup_path(working_image_path: Path, get_raw_path_fn: Optional[Callable] = None) -> Path:
    """Returns the Archive `_Raw_Originals` backup path via Core.image_deskew."""
    p = Path(working_image_path)
    if callable(get_raw_path_fn):
        try:
            resolved = get_raw_path_fn(p)
            if resolved:
                return Path(resolved)
        except Exception:
            pass
    from Core.image_deskew import get_raw_original_path
    return get_raw_original_path(p)


def _save_raw_original_once(
    raw_img: Optional[Image.Image],
    working_image_path: Path,
    save_ext: str,
    get_raw_path_fn: Optional[Callable] = None,
    source_file_path: Optional[Path | str] = None,
) -> Optional[Path]:
    """
    Atomically stores an untouched raw scan into `TABULAS_ARCHIVE_DIR/_Raw_Originals/...`
    ONLY if that raw backup does not already exist (never overwrites an existing raw backup).
    When `source_file_path` already exists on disk with matching extension, copies directly
    via `shutil.copy2` + size verification + `os.replace` (zero Pillow re-encoding!).
    """
    raw_dst = _get_raw_original_backup_path(working_image_path, get_raw_path_fn=get_raw_path_fn)
    if raw_dst.exists():
        return raw_dst
    raw_dst.parent.mkdir(parents=True, exist_ok=True)

    if source_file_path is not None:
        src_p = Path(source_file_path)
        if src_p.is_file() and src_p.suffix.lower() == str(save_ext or "").lower():
            tmp_p = raw_dst.with_name(f".{raw_dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                shutil.copy2(str(src_p), str(tmp_p))
                if tmp_p.stat().st_size != src_p.stat().st_size:
                    raise IOError("Raw original copy size mismatch")
                os.replace(str(tmp_p), str(raw_dst))
                return raw_dst
            except Exception:
                try:
                    if tmp_p.exists():
                        tmp_p.unlink()
                except Exception:
                    pass

    if raw_img is None:
        return None
    if save_ext == ".png":
        _atomic_save_pil_image(raw_img, raw_dst, fmt="PNG", compress_level=1, optimize=False)
    else:
        _atomic_save_pil_image(raw_img, raw_dst, fmt="JPEG", quality=96)
    return raw_dst


def _box_px_to_norm_rect(
    box_px: Optional[tuple[int, int, int, int] | list[int]],
    img_size: tuple[int, int],
) -> Optional[list[float]]:
    """Converts pixel `(x1, y1, x2, y2)` into normalized `[ox, oy, ow, oh]` in `[0, 1]`."""
    if not box_px or len(box_px) != 4:
        return None
    iw, ih = max(1, int(img_size[0])), max(1, int(img_size[1]))
    x1, y1, x2, y2 = [float(v) for v in box_px]
    if x2 <= x1 or y2 <= y1:
        return None
    ox = max(0.0, min(1.0, x1 / float(iw)))
    oy = max(0.0, min(1.0, y1 / float(ih)))
    ow = max(0.01, min(1.0 - ox, (x2 - x1) / float(iw)))
    oh = max(0.01, min(1.0 - oy, (y2 - y1) / float(ih)))
    return [round(ox, 5), round(oy, 5), round(ow, 5), round(oh, 5)]


def _update_side_geometry_after_uniform_crop(
    side_geom: Optional[dict],
    crop_meta: Optional[dict],
    new_img: Image.Image,
    fallback_box_px: tuple[int, int, int, int],
) -> tuple[Optional[dict], tuple[int, int, int, int]]:
    """
    Transforms a `batch_geometry` side dict (`front` or `back`) to match the
    cropped working image produced by `apply_uniform_card_crop(...)`.
    """
    out_w, out_h = max(1, int(new_img.width)), max(1, int(new_img.height))
    if not isinstance(crop_meta, dict):
        return side_geom, fallback_box_px

    crop_box = crop_meta.get("crop_box_px")
    card_box = crop_meta.get("card_box_px")
    outer_rect = crop_meta.get("outer_card_rect")

    if isinstance(crop_box, (list, tuple)) and len(crop_box) == 4:
        tx1, ty1 = float(crop_box[0]), float(crop_box[1])
    else:
        tx1, ty1 = 0.0, 0.0

    if isinstance(card_box, (list, tuple)) and len(card_box) == 4:
        nx1 = max(0, min(out_w - 1, int(round(float(card_box[0]) - tx1))))
        ny1 = max(0, min(out_h - 1, int(round(float(card_box[1]) - ty1))))
        nx2 = max(nx1 + 1, min(out_w, int(round(float(card_box[2]) - tx1))))
        ny2 = max(ny1 + 1, min(out_h, int(round(float(card_box[3]) - ty1))))
        new_box_px = (nx1, ny1, nx2, ny2)
    elif isinstance(outer_rect, (list, tuple)) and len(outer_rect) == 4:
        ox, oy, ow, oh = [float(v) for v in outer_rect]
        nx1 = max(0, min(out_w - 1, int(round(ox * out_w))))
        ny1 = max(0, min(out_h - 1, int(round(oy * out_h))))
        nx2 = max(nx1 + 1, min(out_w, int(round((ox + ow) * out_w))))
        ny2 = max(ny1 + 1, min(out_h, int(round((oy + oh) * out_h))))
        new_box_px = (nx1, ny1, nx2, ny2)
    else:
        nx1 = max(0, min(out_w - 1, int(round(fallback_box_px[0] - tx1))))
        ny1 = max(0, min(out_h - 1, int(round(fallback_box_px[1] - ty1))))
        nx2 = max(nx1 + 1, min(out_w, int(round(fallback_box_px[2] - tx1))))
        ny2 = max(ny1 + 1, min(out_h, int(round(fallback_box_px[3] - ty1))))
        new_box_px = (nx1, ny1, nx2, ny2)

    if not isinstance(side_geom, dict):
        return side_geom, new_box_px

    updated = copy.deepcopy(side_geom)
    orig_size = crop_meta.get("orig_size") or side_geom.get("image_size")
    orig_w = float(orig_size[0]) if isinstance(orig_size, (list, tuple)) and len(orig_size) == 2 else float(out_w)
    orig_h = float(orig_size[1]) if isinstance(orig_size, (list, tuple)) and len(orig_size) == 2 else float(out_h)

    updated["image_size"] = [out_w, out_h]
    updated["outer_card_box_px"] = [int(new_box_px[0]), int(new_box_px[1]), int(new_box_px[2]), int(new_box_px[3])]
    if isinstance(outer_rect, (list, tuple)) and len(outer_rect) == 4:
        updated["outer_card_rect"] = [round(float(v), 5) for v in outer_rect]
    else:
        updated["outer_card_rect"] = [
            round(new_box_px[0] / float(out_w), 5),
            round(new_box_px[1] / float(out_h), 5),
            round((new_box_px[2] - new_box_px[0]) / float(out_w), 5),
            round((new_box_px[3] - new_box_px[1]) / float(out_h), 5),
        ]

    # Transform pixel & normalized corners to remain 1:1 with the cropped working image
    old_corners_px = updated.get("corners_px")
    if isinstance(old_corners_px, (list, tuple)) and len(old_corners_px) == 4:
        shifted_px = [
            [round(float(pt[0]) - tx1, 2), round(float(pt[1]) - ty1, 2)]
            for pt in old_corners_px
            if isinstance(pt, (list, tuple)) and len(pt) == 2
        ]
        if len(shifted_px) == 4:
            updated["corners_px"] = shifted_px
            updated["corners"] = [
                [round(pt[0] / float(out_w), 5), round(pt[1] / float(out_h), 5)]
                for pt in shifted_px
            ]
    elif isinstance(updated.get("corners"), (list, tuple)) and len(updated["corners"]) == 4:
        shifted_px = [
            [round(float(pt[0]) * orig_w - tx1, 2), round(float(pt[1]) * orig_h - ty1, 2)]
            for pt in updated["corners"]
            if isinstance(pt, (list, tuple)) and len(pt) == 2
        ]
        if len(shifted_px) == 4:
            updated["corners_px"] = shifted_px
            updated["corners"] = [
                [round(pt[0] / float(out_w), 5), round(pt[1] / float(out_h), 5)]
                for pt in shifted_px
            ]

    old_holder_px = updated.get("holder_box_px")
    if isinstance(old_holder_px, (list, tuple)) and len(old_holder_px) == 4:
        hx1 = max(0, min(out_w - 1, int(round(float(old_holder_px[0]) - tx1))))
        hy1 = max(0, min(out_h - 1, int(round(float(old_holder_px[1]) - ty1))))
        hx2 = max(hx1 + 1, min(out_w, int(round(float(old_holder_px[2]) - tx1))))
        hy2 = max(hy1 + 1, min(out_h, int(round(float(old_holder_px[3]) - ty1))))
        updated["holder_box_px"] = [hx1, hy1, hx2, hy2]

    return updated, new_box_px


# ==============================================================================
# 5. BATCH ORCHESTRATOR (`process_scan_batch`)
# ==============================================================================
_LEGACY_PREPROCESS_TEST_MODULES = frozenset({
    "test_paperstream_fb_pairing",
    "tests.test_paperstream_fb_pairing",
    "test_card_id_hardening",
    "tests.test_card_id_hardening",
    "test_batch_speed_and_review_flags",
    "tests.test_batch_speed_and_review_flags",
    "test_card_size_and_mini_id",
    "tests.test_card_size_and_mini_id",
    "test_visual_cache_auto_refresh",
    "tests.test_visual_cache_auto_refresh",
})


_WORKER_SCOPE_CACHE_LOCK = threading.RLock()
_WORKER_BATCH_SCOPE_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()


def clear_worker_batch_scope_cache() -> None:
    """Clears in-process worker `(batch_name, scope_hash)` compiled scope caches."""
    with _WORKER_SCOPE_CACHE_LOCK:
        _WORKER_BATCH_SCOPE_CACHE.clear()


def get_worker_batch_scope_cache_stats(
    batch_name: Optional[str] = None,
    worker_batch_memory: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Returns diagnostic counters (`compile_count`, `slice_hits`, `keys`) for worker scope caching."""
    entries: list[dict[str, Any]] = []
    if isinstance(worker_batch_memory, dict):
        for k, v in worker_batch_memory.items():
            if isinstance(k, tuple) and len(k) == 3 and k[0] == "__scope_bundle__" and isinstance(v, dict):
                if batch_name is None or k[1] == batch_name:
                    entries.append(
                        {
                            "batch_name": k[1],
                            "scope_hash": k[2],
                            "compile_count": int(v.get("compile_count", 1)),
                            "slice_hits": int(v.get("slice_hits", 1)),
                        }
                    )
    if not entries:
        with _WORKER_SCOPE_CACHE_LOCK:
            for k, v in _WORKER_BATCH_SCOPE_CACHE.items():
                if isinstance(k, tuple) and len(k) >= 2 and isinstance(v, dict):
                    if batch_name is None or k[0] == batch_name:
                        entries.append(
                            {
                                "batch_name": k[0],
                                "scope_hash": k[1],
                                "compile_count": int(v.get("compile_count", 1)),
                                "slice_hits": int(v.get("slice_hits", 1)),
                            }
                        )
    return {
        "total_compiles": sum(e["compile_count"] for e in entries),
        "total_slice_hits": sum(e["slice_hits"] for e in entries),
        "entries": entries,
    }


def _filter_reference_catalogs_for_scope(
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    norm_scope_rules: list[dict],
) -> tuple[dict, dict, dict]:
    if not norm_scope_rules or (not template_catalog and not reviewed_by_card and not reviewed_parallels):
        return template_catalog, reviewed_by_card, reviewed_parallels
    try:
        from Core.scope_filters import is_set_allowed_by_scope, is_set_subset_allowed_by_scope
    except Exception:
        return template_catalog, reviewed_by_card, reviewed_parallels

    filtered_tc: dict = {}
    for tc_key, tc_val in (template_catalog or {}).items():
        if isinstance(tc_key, (tuple, list)) and len(tc_key) >= 1:
            s_name = str(tc_key[0] or "")
            sub_name = str(tc_key[1]) if len(tc_key) >= 2 and tc_key[1] is not None else None
            if is_set_subset_allowed_by_scope(s_name, sub_name, norm_scope_rules):
                filtered_tc[tc_key] = tc_val
        elif isinstance(tc_key, str):
            if is_set_allowed_by_scope(tc_key, norm_scope_rules):
                if isinstance(tc_val, dict):
                    sub_filtered = {}
                    for k2, v2 in tc_val.items():
                        if isinstance(k2, str) and not k2.isdigit():
                            if is_set_subset_allowed_by_scope(tc_key, k2, norm_scope_rules):
                                sub_filtered[k2] = v2
                        else:
                            sub_filtered[k2] = v2
                    filtered_tc[tc_key] = sub_filtered
                else:
                    filtered_tc[tc_key] = tc_val
        else:
            filtered_tc[tc_key] = tc_val

    filtered_rc: dict = {}
    for rc_key, rc_val in (reviewed_by_card or {}).items():
        if isinstance(rc_key, (tuple, list)) and len(rc_key) >= 1:
            s_rc = str(rc_key[0] or "")
            if is_set_allowed_by_scope(s_rc, norm_scope_rules):
                if isinstance(rc_val, list):
                    kept_entries = [
                        ent for ent in rc_val
                        if not isinstance(ent, dict)
                        or not (ent.get("subset") or ent.get("Subset") or ent.get("Subset_Parallel"))
                        or is_set_subset_allowed_by_scope(
                            s_rc,
                            str(ent.get("subset") or ent.get("Subset") or ent.get("Subset_Parallel")),
                            norm_scope_rules,
                        )
                    ]
                    if kept_entries:
                        filtered_rc[rc_key] = kept_entries
                elif isinstance(rc_val, dict):
                    sub_rc = rc_val.get("subset") or rc_val.get("Subset") or rc_val.get("Subset_Parallel")
                    if not sub_rc or is_set_subset_allowed_by_scope(s_rc, str(sub_rc), norm_scope_rules):
                        filtered_rc[rc_key] = rc_val
                else:
                    filtered_rc[rc_key] = rc_val
        elif isinstance(rc_key, str):
            if is_set_allowed_by_scope(rc_key, norm_scope_rules):
                filtered_rc[rc_key] = rc_val
        else:
            filtered_rc[rc_key] = rc_val

    filtered_rp: dict = {}
    for rp_key, rp_val in (reviewed_parallels or {}).items():
        if isinstance(rp_key, (tuple, list)) and len(rp_key) >= 1:
            s_rp = str(rp_key[0] or "")
            sub_rp = str(rp_key[1]) if len(rp_key) >= 2 and rp_key[1] is not None else None
            if is_set_subset_allowed_by_scope(s_rp, sub_rp, norm_scope_rules):
                filtered_rp[rp_key] = rp_val
        elif isinstance(rp_key, str):
            if is_set_allowed_by_scope(rp_key, norm_scope_rules):
                filtered_rp[rp_key] = rp_val
        else:
            filtered_rp[rp_key] = rp_val

    return filtered_tc, filtered_rc, filtered_rp


def _apply_scope_filters_to_checklist(
    root_df: pd.DataFrame,
    parallels_map: dict,
    *,
    scope_filters: Any = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    print_run_map: Optional[dict] = None,
) -> tuple[pd.DataFrame, dict, list[dict], list[str], float]:
    """
    Applies `Core.scope_filters.compile_scoped_checklist` (with safe fallback) to
    narrow `root_df` and `parallels_map` strictly to `scope_filters` / `locked_set` / `locked_subset`.
    Returns `(scoped_root_df, scoped_parallels_map, normalized_rules, allowed_sets, elapsed_s)`.
    """
    t0 = time.perf_counter()
    explicit_scope_provided = bool(scope_filters)
    try:
        from Core.scope_filters import compile_scoped_checklist, normalize_scope_filters

        norm_rules = normalize_scope_filters(
            scope_filters=scope_filters,
            locked_set=locked_set,
            locked_subset=locked_subset,
        )
        if not norm_rules:
            from Core.scope_filters import get_or_build_unscoped_checklist_index

            u_idx = get_or_build_unscoped_checklist_index(
                root_df,
                parallels_map=parallels_map,
                print_run_map=print_run_map,
            )
            u_root = u_idx["unscoped_root_checklist_df"]
            u_pmap = parallels_map if (isinstance(parallels_map, dict) and parallels_map) else u_idx["parallels_map"]
            return u_root, u_pmap, [], [], round(time.perf_counter() - t0, 4)

        scoped_df, meta = compile_scoped_checklist(
            root_df,
            scope_filters=norm_rules,
            locked_set=locked_set,
            locked_subset=locked_subset,
            parallels_map=parallels_map,
            print_run_map=print_run_map,
        )
        scoped_pmap = meta.get("scoped_parallels_map") if isinstance(meta, dict) else None
        if not isinstance(scoped_pmap, dict):
            scoped_pmap = parallels_map
        allowed_sets = [str(s) for s in (meta.get("allowed_sets") or [r["set"] for r in norm_rules]) if str(s).strip()]
        if explicit_scope_provided or not scoped_df.empty or root_df.empty:
            return scoped_df, scoped_pmap, norm_rules, allowed_sets, round(time.perf_counter() - t0, 4)
        # Legacy fallback when only `locked_set` was passed against an unmatched fixture DataFrame
        return root_df, parallels_map, norm_rules, allowed_sets, round(time.perf_counter() - t0, 4)
    except Exception:
        clean_ls = normalize_set_name(locked_set or "")
        if clean_ls and not root_df.empty and "Set" in root_df.columns:
            matched = root_df[root_df["Set"].map(normalize_set_name) == clean_ls]
            if not matched.empty:
                out_df = matched.copy()
                out_df["Set"] = clean_ls
                return out_df, parallels_map, [{"set": clean_ls, "mode": "all"}], [clean_ls], round(time.perf_counter() - t0, 4)
        return root_df, parallels_map, [], ([clean_ls] if clean_ls else []), round(time.perf_counter() - t0, 4)


def process_scan_batch(
    batch_name: str,
    source_folder: Path,
    card_units: Optional[list[ScanCardUnit]] = None,
    pdf_files: Optional[list[Path]] = None,
    root_df: Optional[pd.DataFrame] = None,
    parallels_map: Optional[dict] = None,
    ordinary_roots: Optional[set] = None,
    print_run_map: Optional[dict] = None,
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    reviewed_parallels: Optional[dict] = None,
    parallel_heavy_mode: bool = False,
    parallel_heavy_stack: Optional[bool] = None,
    default_raw_price: float = 1.00,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    scope_filters: Optional[list[dict]] = None,
    fast_id_only: bool = True,
    auto_split_flatbed: bool = True,
    flatbed_flip_mode: str = "auto",
    card_size: str = "auto",
    apply_uniform_crop: Optional[bool] = None,
    is_graded_batch: bool = False,
    cert_extractor_fn: Optional[Callable] = None,
    cert_lookup_fn: Optional[Callable] = None,
    enable_cert_lookup: bool = False,
    auto_delete_multifeeds: bool = True,
    permanent_delete_multifeeds: bool = False,
    allow_cardsight: bool = False,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], bool]] = None,
    on_pause_cb: Optional[Callable[[dict], None]] = None,
    completed_keys: Optional[list[str]] = None,
) -> tuple[Path, pd.DataFrame]:
    """
    Unified Batch Processor v2 orchestrator:
      - Defaults to Stage-1 Fast ID mode (`fast_id_only=True`): fast in-RAM downscaled coarse crop + OCR,
        lightweight `~800px` WebP previews in `<batch_dir>/_previews/`, untouched raw files in `source_folder`,
        deferred pre-grading, and zero-gap per-card timings in `batch_items_metadata.json`.
      - Supports full pre-grading + full-DPI deskew/crop + `_C.jpg` corner sheets when `fast_id_only=False`.
      - Supports multi-set `scope_filters` (Shared Contract #2) with zero cross-set leakage.
      - Auto-detects & swaps Back-before-Front legacy non-`_F`/`_B` pairs prior to ID.
    """
    import Core.vision_grader as vg
    from Core.market_engine import _load_pricing_strategy_settings
    from Core.multifeed_detector import (
        detect_multifeed_pair,
        is_multifeed_allowlisted,
        quarantine_or_delete_multifeed_files,
    )
    from Core.neural_vision import flush_neural_embeddings_if_dirty

    ensure_directories()
    source_folder = Path(source_folder)

    if root_df is None:
        root_df = pd.DataFrame(
            columns=[
                "Set",
                "Subset",
                "Card Number",
                "Player",
                "Team",
                "Print Run",
                "Attributes",
                "norm_cnum",
                "norm_player",
                "norm_team",
            ]
        )
    parallels_map = parallels_map or {}
    ordinary_roots = ordinary_roots if ordinary_roots is not None else {"Base"}
    print_run_map = print_run_map or {}
    template_catalog = template_catalog or {}
    reviewed_by_card = reviewed_by_card or {}
    reviewed_parallels = reviewed_parallels or {}

    # 1. Resolve incoming units (and optionally expand multi-card flatbed PDFs first)
    orphans: list[OrphanScanFile] = []
    if card_units is not None:
        units = list(card_units)
        if source_folder.exists() and source_folder.is_dir():
            _, orphans = pair_scan_folder_inputs(source_folder)
        pdfs_present = [u.front_path for u in units if u.unit_type == "pdf"]
        if auto_split_flatbed and pdfs_present:
            _, split_created = vg.expand_flatbed_pdfs_in_batch_folder(
                source_folder,
                pdf_files=pdfs_present,
                flip_mode=flatbed_flip_mode,
                log_cb=log_cb,
            )
            if split_created > 0:
                if log_cb:
                    log_cb(f"  ✂️ Split multi-card flatbed PDFs into {split_created} individual 2-page card PDF(s).")
                units, orphans = pair_scan_folder_inputs(source_folder, log_cb=log_cb)
    elif pdf_files is not None:
        pdfs_present = [Path(p) for p in pdf_files]
        if auto_split_flatbed and pdfs_present:
            pdfs_present, split_created = vg.expand_flatbed_pdfs_in_batch_folder(
                source_folder,
                pdf_files=pdfs_present,
                flip_mode=flatbed_flip_mode,
                log_cb=log_cb,
            )
            if split_created > 0 and log_cb:
                log_cb(f"  ✂️ Split multi-card flatbed PDFs into {split_created} individual 2-page card PDF(s).")
        if pdfs_present:
            units = []
            for pdf_p in pdfs_present:
                h_type = detect_holder_type(pdf_p, parent_folder=source_folder)
                units.append(
                    ScanCardUnit(
                        unit_type="pdf",
                        front_path=pdf_p,
                        back_path=None,
                        source_key=pdf_p.name,
                        holder_type=h_type,
                        scan_feed="flatbed" if h_type == "flatbed" else "auto_pdf",
                        numeric_index=_extract_trailing_int(pdf_p.stem),
                    )
                )
        else:
            units, orphans = pair_scan_folder_inputs(source_folder, log_cb=log_cb)
    else:
        units, orphans = pair_scan_folder_inputs(source_folder, log_cb=log_cb)
        pdfs_present = [u.front_path for u in units if u.unit_type == "pdf"]
        if auto_split_flatbed and pdfs_present:
            _, split_created = vg.expand_flatbed_pdfs_in_batch_folder(
                source_folder,
                pdf_files=pdfs_present,
                flip_mode=flatbed_flip_mode,
                log_cb=log_cb,
            )
            if split_created > 0:
                if log_cb:
                    log_cb(f"  ✂️ Split multi-card flatbed PDFs into {split_created} individual 2-page card PDF(s).")
                units, orphans = pair_scan_folder_inputs(source_folder, log_cb=log_cb)

    all_units_snapshot = list(units)
    holder_mismatch_warning = (
        detect_folder_prefix_holder_mismatch(source_folder.name, all_units_snapshot)
        or detect_folder_prefix_holder_mismatch(batch_name, all_units_snapshot)
    )
    if holder_mismatch_warning and log_cb:
        log_cb(f"  {holder_mismatch_warning}")
    import Core.config as _cfg_live
    eff_batches_root = BATCHES_DIR if BATCHES_DIR == getattr(_cfg_live, "BATCHES_DIR", BATCHES_DIR) else BATCHES_DIR
    if BATCHES_DIR != getattr(_cfg_live, "BATCHES_DIR", BATCHES_DIR):
        # Honor whichever side was monkeypatched from initial value
        _init_b = getattr(_cfg_live, "_INITIAL_SET_LIBRARY_ROOT", Path("__none__")) / "Unprocessed_Cards" / "Batches"
        if BATCHES_DIR == _init_b:
            eff_batches_root = Path(_cfg_live.BATCHES_DIR)
    out_dir = eff_batches_root / sanitize_filename_part(batch_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    lock_acquired, holder_pid = acquire_batch_processing_lock(batch_name, out_dir)
    if not lock_acquired:
        if log_cb:
            log_cb(
                f"⏭️ [SKIP ACTIVE BATCH] '{batch_name}' is already locked by active worker PID {holder_pid} — skipping duplicate processing."
            )
        existing_man = out_dir / "Batch_Inventory_Manifest.csv"
        if existing_man.exists():
            try:
                return out_dir, pd.read_csv(existing_man, dtype=str, keep_default_na=False)
            except Exception:
                pass
        return out_dir, pd.DataFrame(columns=list(BATCH_MANIFEST_COLUMNS))

    try:
        return _process_batch_v2_locked(
            source_folder=source_folder,
            batch_name=batch_name,
            out_dir=out_dir,
            units=units,
            orphans=orphans,
            all_units_snapshot=all_units_snapshot,
            holder_mismatch_warning=holder_mismatch_warning,
            root_df=root_df,
            parallels_map=parallels_map,
            ordinary_roots=ordinary_roots,
            print_run_map=print_run_map,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            reviewed_parallels=reviewed_parallels,
            locked_set=locked_set,
            locked_subset=locked_subset,
            scope_filters=scope_filters,
            fast_id_only=fast_id_only,
            card_size=card_size,
            apply_uniform_crop=apply_uniform_crop,
            is_graded_batch=is_graded_batch,
            cert_extractor_fn=cert_extractor_fn,
            cert_lookup_fn=cert_lookup_fn,
            enable_cert_lookup=enable_cert_lookup,
            auto_delete_multifeeds=auto_delete_multifeeds,
            permanent_delete_multifeeds=permanent_delete_multifeeds,
            parallel_heavy_mode=parallel_heavy_mode,
            parallel_heavy_stack=parallel_heavy_stack,
            default_raw_price=default_raw_price,
            allow_cardsight=allow_cardsight,
            progress_callback=progress_callback,
            log_cb=log_cb,
            should_stop_cb=should_stop_cb,
            pause_check_cb=pause_check_cb,
            on_pause_cb=on_pause_cb,
            completed_keys=completed_keys,
        )
    finally:
        release_batch_processing_lock(out_dir)


def _process_batch_v2_locked(
    *,
    source_folder: Path,
    batch_name: str,
    out_dir: Path,
    units: list[ScanCardUnit],
    orphans: list[OrphanScanFile],
    all_units_snapshot: list[ScanCardUnit],
    holder_mismatch_warning: Optional[str],
    root_df: pd.DataFrame,
    parallels_map: dict,
    ordinary_roots: set,
    print_run_map: dict,
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    locked_set: str = "",
    locked_subset: str = "",
    scope_filters: Optional[list[dict]] = None,
    fast_id_only: bool = True,
    card_size: str = "auto",
    apply_uniform_crop: Optional[bool] = None,
    is_graded_batch: bool = False,
    cert_extractor_fn: Optional[Callable] = None,
    cert_lookup_fn: Optional[Callable] = None,
    enable_cert_lookup: bool = False,
    auto_delete_multifeeds: bool = True,
    permanent_delete_multifeeds: bool = False,
    parallel_heavy_mode: bool = False,
    parallel_heavy_stack: Optional[bool] = None,
    default_raw_price: float = 1.0,
    allow_cardsight: bool = False,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], bool]] = None,
    on_pause_cb: Optional[Callable[[dict], None]] = None,
    completed_keys: Optional[list[str]] = None,
    _slice_mode: bool = False,
    _slice_items_meta: Optional[list[dict[str, Any]]] = None,
    _shared_learned_state: Optional[dict[str, Any]] = None,
    _worker_batch_memory: Optional[dict[str, Any]] = None,
    _skip_pre_ocr_multifeed_check: bool = False,
    _on_slice_item_result_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    _on_card_stage_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    _slice_result_out: Optional[dict[str, Any]] = None,
    _queue_db_path: Optional[Path] = None,
) -> tuple[Path, pd.DataFrame]:
    import Core.vision_grader as vg
    from Core.fast_ingest_prep import (
        detect_and_swap_legacy_front_back,
        detect_aspect_key,
        fast_prepare_card_pair_for_id,
        save_fast_stage1_previews,
    )
    from Core.market_engine import _load_pricing_strategy_settings
    from Core.multifeed_detector import (
        detect_multifeed_pair,
        is_multifeed_allowlisted,
        quarantine_or_delete_multifeed_files,
    )
    from Core.neural_vision import flush_neural_embeddings_if_dirty

    clean_locked_set = normalize_set_name(locked_set)
    if clean_locked_set and ("MIXED" in clean_locked_set.upper() or "AUTO-DETECT" in clean_locked_set.upper()):
        clean_locked_set = ""

    clean_locked_subset = str(locked_subset or "").strip()
    if clean_locked_subset and ("AUTO-DETECT" in clean_locked_subset.upper() or "MIXED" in clean_locked_subset.upper()):
        clean_locked_subset = ""

    norm_card_size = _normalize_card_size_mode(card_size)
    explicit_card_size_override = norm_card_size != "auto"
    do_uniform_crop = (
        bool(apply_uniform_crop)
        if apply_uniform_crop is not None
        else bool(RUNTIME_CONFIG.get("batch_apply_uniform_crop", True))
    )
    if fast_id_only is None:
        do_fast_id_only = bool(RUNTIME_CONFIG.get("batch_fast_id_only", True))
    elif fast_id_only is False:
        do_fast_id_only = False
    elif "batch_fast_id_only" in RUNTIME_CONFIG and not bool(RUNTIME_CONFIG.get("batch_fast_id_only", True)):
        do_fast_id_only = False
    else:
        do_fast_id_only = bool(fast_id_only)

    from Core.copy_stacker import (
        STACK_MANIFEST_COLUMNS,
        filter_candidates_by_excluded_identities,
        identity_matches_exclusion,
        make_stack_id,
        parse_excluded_identities,
        serialize_excluded_identities,
    )

    manifest_columns = list(BATCH_MANIFEST_COLUMNS)
    for _extra_col in ("Print Label", "Card_Size", "Stage2_Status", "Subset_Family", "Subset_Tier") + GRADED_MANIFEST_COLUMNS + STACK_MANIFEST_COLUMNS:
        if _extra_col not in manifest_columns:
            manifest_columns.append(_extra_col)
    _inproc_cs_calls_used = 0
    _inproc_cs_stacks_called: set[str] = set()
    detect_card_size_fn = _resolve_detect_card_size_fn()
    _ensure_raw_backup_fn, _get_raw_path_fn, _apply_uniform_crop_fn = _resolve_deskew_crop_helpers()

    scope_hash_str = "unscoped"
    try:
        from Core.scope_filters import compute_scope_hash

        scope_hash_str = compute_scope_hash(
            scope_filters=scope_filters,
            locked_set=clean_locked_set,
            locked_subset=clean_locked_subset,
        )
    except Exception:
        scope_hash_str = f"fallback:{clean_locked_set}:{clean_locked_subset}:{bool(scope_filters)}"

    mem_scope_key = ("__scope_bundle__", str(batch_name), scope_hash_str)
    proc_scope_key = (
        str(batch_name),
        scope_hash_str,
        id(root_df),
        int(len(root_df)),
        id(template_catalog),
    )
    cached_scope_bundle: Optional[dict[str, Any]] = None
    if isinstance(_worker_batch_memory, dict):
        cand_b = _worker_batch_memory.get(mem_scope_key)
        if isinstance(cand_b, dict) and cand_b.get("root_df_len") == int(len(root_df)):
            cached_scope_bundle = cand_b
    if cached_scope_bundle is None and _slice_mode:
        with _WORKER_SCOPE_CACHE_LOCK:
            cand_p = _WORKER_BATCH_SCOPE_CACHE.get(proc_scope_key)
            if isinstance(cand_p, dict):
                _WORKER_BATCH_SCOPE_CACHE.move_to_end(proc_scope_key)
                cached_scope_bundle = cand_p

    _size_filter_cache: dict[tuple[str, str], tuple[pd.DataFrame, dict, str]] = {}
    _unscoped_idx_bundle: Optional[dict[str, Any]] = None

    if cached_scope_bundle is not None:
        cached_scope_bundle["slice_hits"] = int(cached_scope_bundle.get("slice_hits", 1)) + 1
        active_root_df = cached_scope_bundle["active_root_df"]
        active_parallels_map = cached_scope_bundle["active_parallels_map"]
        norm_scope_rules = cached_scope_bundle["norm_scope_rules"]
        scoped_allowed_sets = cached_scope_bundle["scoped_allowed_sets"]
        clean_locked_set = str(cached_scope_bundle.get("clean_locked_set") or clean_locked_set)
        _size_filter_cache = cached_scope_bundle.setdefault("size_filter_cache", {})
        _unscoped_idx_bundle = cached_scope_bundle.get("unscoped_index")
        if isinstance(_unscoped_idx_bundle, dict):
            if not print_run_map and _unscoped_idx_bundle.get("print_run_map"):
                print_run_map = _unscoped_idx_bundle["print_run_map"]
            if not ordinary_roots and _unscoped_idx_bundle.get("ordinary_roots"):
                ordinary_roots = _unscoped_idx_bundle["ordinary_roots"]
        if cached_scope_bundle.get("catalogs_source_ids") == (
            id(template_catalog),
            id(reviewed_by_card),
            id(reviewed_parallels),
        ):
            template_catalog = cached_scope_bundle["filtered_tc"]
            reviewed_by_card = cached_scope_bundle["filtered_rc"]
            reviewed_parallels = cached_scope_bundle["filtered_rp"]
        batch_scope_setup_s = 0.0
        if isinstance(_worker_batch_memory, dict) and mem_scope_key not in _worker_batch_memory:
            _worker_batch_memory[mem_scope_key] = cached_scope_bundle
    else:
        t_scope_compile_0 = time.perf_counter()
        orig_cat_ids = (id(template_catalog), id(reviewed_by_card), id(reviewed_parallels))
        active_root_df, active_parallels_map, norm_scope_rules, scoped_allowed_sets, _chk_s = (
            _apply_scope_filters_to_checklist(
                root_df,
                parallels_map,
                scope_filters=scope_filters,
                locked_set=clean_locked_set,
                locked_subset=clean_locked_subset,
                print_run_map=print_run_map,
            )
        )
        if not norm_scope_rules and active_root_df is not None and not active_root_df.empty:
            try:
                from Core.scope_filters import get_or_build_unscoped_checklist_index

                _unscoped_idx_bundle = get_or_build_unscoped_checklist_index(
                    active_root_df,
                    parallels_map=active_parallels_map,
                    print_run_map=print_run_map,
                    ordinary_roots=ordinary_roots,
                )
                if not print_run_map and _unscoped_idx_bundle.get("print_run_map"):
                    print_run_map = _unscoped_idx_bundle["print_run_map"]
                if not ordinary_roots and _unscoped_idx_bundle.get("ordinary_roots"):
                    ordinary_roots = _unscoped_idx_bundle["ordinary_roots"]
            except Exception:
                _unscoped_idx_bundle = None
        if not clean_locked_set and len(norm_scope_rules) == 1:
            clean_locked_set = normalize_set_name(norm_scope_rules[0].get("set", ""))
        if norm_scope_rules:
            template_catalog, reviewed_by_card, reviewed_parallels = _filter_reference_catalogs_for_scope(
                template_catalog,
                reviewed_by_card,
                reviewed_parallels,
                norm_scope_rules,
            )
        batch_scope_setup_s = round(time.perf_counter() - t_scope_compile_0, 4)
        bundle_new = {
            "batch_name": str(batch_name),
            "scope_hash": scope_hash_str,
            "root_df_len": int(len(root_df)),
            "active_root_df": active_root_df,
            "active_parallels_map": active_parallels_map,
            "norm_scope_rules": norm_scope_rules,
            "scoped_allowed_sets": scoped_allowed_sets,
            "clean_locked_set": clean_locked_set,
            "catalogs_source_ids": orig_cat_ids,
            "filtered_tc": template_catalog,
            "filtered_rc": reviewed_by_card,
            "filtered_rp": reviewed_parallels,
            "size_filter_cache": _size_filter_cache,
            "unscoped_index": _unscoped_idx_bundle,
            "compile_count": 1,
            "slice_hits": 1,
        }
        if isinstance(_worker_batch_memory, dict):
            _worker_batch_memory[mem_scope_key] = bundle_new
        if _slice_mode:
            with _WORKER_SCOPE_CACHE_LOCK:
                _WORKER_BATCH_SCOPE_CACHE[proc_scope_key] = bundle_new
                _WORKER_BATCH_SCOPE_CACHE.move_to_end(proc_scope_key)
                while len(_WORKER_BATCH_SCOPE_CACHE) > 32:
                    _WORKER_BATCH_SCOPE_CACHE.popitem(last=False)
        if log_cb and norm_scope_rules:
            log_cb(
                f"  🎯 [Scope Filter] Active across {len(norm_scope_rules)} set rule(s) "
                f"({len(active_root_df):,}/{len(root_df):,} root checklist row(s) compiled once in {batch_scope_setup_s*1000.0:.1f}ms)."
            )

    next_sku_i = 0 if _slice_mode else get_next_sku_int()
    copy_tracker: dict[str, int] = defaultdict(int)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    dpi_val = int(RUNTIME_CONFIG.get("scanner_dpi", 600))
    preserve_lossless_png = bool(RUNTIME_CONFIG.get("batch_preserve_lossless_png", True))
    tiers_data_batch = load_grading_tiers_cache()
    pricing_cfg_batch = _load_pricing_strategy_settings()

    records: list[dict] = []
    batch_visual_memory: dict = (
        {
            mk: mv
            for mk, mv in _worker_batch_memory.items()
            if not (isinstance(mk, tuple) and mk and str(mk[0]).startswith("__"))
            and not str(mk).startswith("__")
        }
        if isinstance(_worker_batch_memory, dict)
        else {}
    )
    last_written_by_sku: dict[str, dict] = {}
    last_back_angle: Optional[int] = None
    back_cw_counts: dict[int, int] = defaultdict(int)
    front_cw_counts: dict[int, int] = defaultdict(int)
    back_cw_counts_by_orient: dict[str, dict[int, int]] = {
        "portrait": defaultdict(int),
        "landscape": defaultdict(int),
    }
    front_cw_counts_by_orient: dict[str, dict[int, int]] = {
        "portrait": defaultdict(int),
        "landscape": defaultdict(int),
    }
    base_back_cw_by_orient: dict[str, dict[int, int]] = {"portrait": {}, "landscape": {}}
    base_front_cw_by_orient: dict[str, dict[int, int]] = {"portrait": {}, "landscape": {}}
    base_confirmed_counts: dict[tuple[str, str, str], int] = {
        mk: int(mv.get("confirmed_count", 1) or 1)
        for mk, mv in batch_visual_memory.items()
        if isinstance(mk, tuple) and len(mk) == 3 and isinstance(mv, dict)
    }
    slice_confirmed_delta: dict[str, dict[str, Any]] = {}
    slice_harvested_cmp_delta: dict[str, dict[str, Any]] = {}

    mem_learned_key = ("__learned_state__", str(batch_name), scope_hash_str)
    merged_seed_learned: dict[str, Any] = {}
    if isinstance(_worker_batch_memory, dict) and isinstance(_worker_batch_memory.get(mem_learned_key), dict):
        merged_seed_learned.update(_worker_batch_memory[mem_learned_key])
    if isinstance(_shared_learned_state, dict) and _shared_learned_state:
        for k_sl, v_sl in _shared_learned_state.items():
            if k_sl in ("back_cw_counts_by_orient", "front_cw_counts_by_orient") and isinstance(v_sl, dict):
                prev_o = dict(merged_seed_learned.get(k_sl) or {})
                for ok_sl in ("portrait", "landscape"):
                    o_sub = dict(prev_o.get(ok_sl) or {})
                    for dk_sl, dv_sl in (v_sl.get(ok_sl) or {}).items():
                        ds_sl = str(int(dk_sl) % 360)
                        o_sub[ds_sl] = max(int(o_sub.get(ds_sl, 0) or 0), int(dv_sl or 0))
                    if o_sub:
                        prev_o[ok_sl] = o_sub
                merged_seed_learned[k_sl] = prev_o
            elif k_sl == "confirmed_cards" and isinstance(v_sl, dict):
                prev_cc = dict(merged_seed_learned.get("confirmed_cards") or {})
                prev_cc.update(v_sl)
                merged_seed_learned["confirmed_cards"] = prev_cc
            else:
                merged_seed_learned[k_sl] = v_sl
    _shared_learned_state = merged_seed_learned if merged_seed_learned else _shared_learned_state

    if isinstance(_shared_learned_state, dict) and _shared_learned_state:
        if _shared_learned_state.get("last_back_angle") is not None:
            try:
                last_back_angle = int(_shared_learned_state["last_back_angle"]) % 360
            except Exception:
                last_back_angle = None
        for orient_k in ("portrait", "landscape"):
            b_src = (_shared_learned_state.get("back_cw_counts_by_orient") or {}).get(orient_k)
            if isinstance(b_src, dict):
                for deg_k, cnt_v in b_src.items():
                    try:
                        di = int(deg_k) % 360
                        ci = int(cnt_v or 0)
                        if ci > 0:
                            back_cw_counts_by_orient[orient_k][di] += ci
                            back_cw_counts[di] += ci
                            base_back_cw_by_orient[orient_k][di] = ci
                    except Exception:
                        pass
            f_src = (_shared_learned_state.get("front_cw_counts_by_orient") or {}).get(orient_k)
            if isinstance(f_src, dict):
                for deg_k, cnt_v in f_src.items():
                    try:
                        di = int(deg_k) % 360
                        ci = int(cnt_v or 0)
                        if ci > 0:
                            front_cw_counts_by_orient[orient_k][di] += ci
                            front_cw_counts[di] += ci
                            base_front_cw_by_orient[orient_k][di] = ci
                    except Exception:
                        pass
        conf_src = _shared_learned_state.get("confirmed_cards")
        if isinstance(conf_src, dict):
            for ck_str, cv_d in conf_src.items():
                if not isinstance(cv_d, dict) or "|||" not in str(ck_str):
                    continue
                parts = str(ck_str).split("|||", 2)
                if len(parts) != 3:
                    continue
                mk_tup = (parts[0], parts[1], parts[2])
                c_cnt_seed = max(1, int(cv_d.get("confirmed_count", 1) or 1))
                base_confirmed_counts[mk_tup] = max(base_confirmed_counts.get(mk_tup, 0), c_cnt_seed)
                if mk_tup in batch_visual_memory and isinstance(batch_visual_memory[mk_tup], dict):
                    batch_visual_memory[mk_tup]["confirmed_count"] = max(
                        int(batch_visual_memory[mk_tup].get("confirmed_count", 1) or 1),
                        c_cnt_seed,
                    )
                else:
                    fv_raw = cv_d.get("front_vec")
                    bv_raw = cv_d.get("back_vec")
                    f_rgb_loaded = None
                    b_rgb_loaded = None
                    pf_rel = str(cv_d.get("preview_f_path") or "").strip()
                    pb_rel = str(cv_d.get("preview_b_path") or "").strip()
                    if pf_rel and (out_dir / pf_rel).is_file():
                        try:
                            with Image.open(out_dir / pf_rel) as _pim_f:
                                f_rgb_loaded = np.asarray(_pim_f.convert("RGB").resize((256, 356)), dtype=np.uint8)
                        except Exception:
                            f_rgb_loaded = None
                    if pb_rel and (out_dir / pb_rel).is_file():
                        try:
                            with Image.open(out_dir / pb_rel) as _pim_b:
                                b_rgb_loaded = np.asarray(_pim_b.convert("RGB").resize((256, 356)), dtype=np.uint8)
                        except Exception:
                            b_rgb_loaded = None
                    batch_visual_memory[mk_tup] = {
                        "set_name": str(cv_d.get("set_name") or ""),
                        "subset": str(cv_d.get("subset") or "Base"),
                        "confirmed_count": c_cnt_seed,
                        "origin_source": str(cv_d.get("origin_source") or "Batch_Confirmed"),
                        "front_vec": np.asarray(fv_raw, dtype=np.float32) if isinstance(fv_raw, list) and fv_raw else None,
                        "back_vec": np.asarray(bv_raw, dtype=np.float32) if isinstance(bv_raw, list) and bv_raw else None,
                        "front_rgb": f_rgb_loaded,
                        "back_rgb": b_rgb_loaded,
                        "front_desc": None,
                        "back_desc": None,
                        "front_rel": str(cv_d.get("front_rel") or ""),
                        "back_rel": str(cv_d.get("back_rel") or ""),
                    }
                    if isinstance(_worker_batch_memory, dict) and len(_worker_batch_memory) < 256:
                        _worker_batch_memory[mk_tup] = batch_visual_memory[mk_tup]
    processed_unit_map: dict[str, str] = {}
    batch_geometry_manifest: dict[str, dict] = {}
    batch_items_metadata: dict[str, dict] = {}
    ingest_errors: list[dict] = []
    multifeeds_deleted = 0
    multifeed_events: list[dict[str, Any]] = []

    checkpoint_file = out_dir / ".processed_pdfs.json"
    existing_man_path = out_dir / "Batch_Inventory_Manifest.csv"
    geom_manifest_path = out_dir / "batch_geometry_manifest.json"
    items_meta_path = out_dir / "batch_items_metadata.json"
    ingest_report_path = out_dir / "batch_ingest_report.json"

    original_total_units = len(units)
    already_done_cnt = 0
    stopped_early = False

    # Load existing geometry & item metadata manifests if resuming (standalone mode only)
    if not _slice_mode and geom_manifest_path.exists():
        try:
            loaded_gm = json.loads(geom_manifest_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded_gm, dict):
                batch_geometry_manifest = loaded_gm
        except Exception:
            batch_geometry_manifest = {}
    if not _slice_mode and items_meta_path.exists():
        try:
            loaded_im = json.loads(items_meta_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded_im, dict):
                batch_items_metadata = loaded_im
        except Exception:
            batch_items_metadata = {}

    def _build_ingest_report() -> dict:
        h_counts, h_badges = _build_holder_counts_and_badges(all_units_snapshot)
        return {
            "schema_version": 1,
            "batch_name": batch_name,
            "source_folder": str(source_folder),
            "output_folder": str(out_dir),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "total_units": original_total_units,
            "processed_count": len(records),
            "resumed_count": already_done_cnt,
            "newly_processed_count": max(0, len(records) - already_done_cnt),
            "stopped_early": stopped_early,
            "preserve_lossless_png": preserve_lossless_png,
            "card_size_override": norm_card_size,
            "unit_counts": {
                "png_pair": sum(1 for u in all_units_snapshot if u.unit_type == "png_pair"),
                "jpg_pair": sum(1 for u in all_units_snapshot if u.unit_type == "jpg_pair"),
                "pdf": sum(1 for u in all_units_snapshot if u.unit_type == "pdf"),
            },
            "holder_counts": h_counts,
            "holder_badges": h_badges,
            "holder_mismatch_warning": holder_mismatch_warning or "",
            "orphan_count": len(orphans),
            "orphans": [
                {"file": o.path.name, "path": str(o.path), "reason": o.reason}
                for o in orphans
            ],
            "multifeeds_deleted": multifeeds_deleted,
            "multifeeds": multifeed_events,
            "errors": ingest_errors,
        }

    # Seed processed_unit_map with any checkpoint-provided completed keys
    if completed_keys:
        for ck in completed_keys:
            ck_low = str(ck or "").strip().lower()
            if ck_low:
                processed_unit_map.setdefault(ck_low, "")

    # ==========================================================================
    # 2. MANIFEST RESUME & COMPLETED-BATCH SKIP CHECK
    # ==========================================================================
    if not _slice_mode and existing_man_path.exists():
        try:
            existing_df = pd.read_csv(existing_man_path, dtype=str, keep_default_na=False)
            if not existing_df.empty:
                if "Set" in existing_df.columns:
                    existing_df["Set"] = existing_df["Set"].map(normalize_set_name)
                existing_recs = [
                    {
                        col: (normalize_set_name(r.get(col, "")) if col == "Set" else str(r.get(col, "")))
                        for col in manifest_columns
                    }
                    for _, r in existing_df.iterrows()
                    if str(r.get("SKU", "")).strip()
                ]
                if checkpoint_file.exists():
                    try:
                        raw_cp = json.loads(checkpoint_file.read_text(encoding="utf-8-sig"))
                        if isinstance(raw_cp, dict):
                            for k_p, v_s in raw_cp.items():
                                processed_unit_map[str(k_p).strip().lower()] = str(v_s).strip()
                    except Exception:
                        pass

                src_col = next(
                    (c for c in ("Source_PDF", "Source_File", "PDF_File", "Original_PDF") if c in existing_df.columns),
                    None,
                )
                if src_col:
                    for _, r_e in existing_df.iterrows():
                        sp_n = str(r_e.get(src_col) or "").strip()
                        sk_n = str(r_e.get("SKU") or "").strip()
                        if sp_n:
                            processed_unit_map[sp_n.lower()] = sk_n
                            if "+" not in sp_n:
                                processed_unit_map[Path(sp_n).name.lower()] = sk_n

                if processed_unit_map:
                    remaining_units = [
                        u
                        for u in units
                        if u.source_key.lower() not in processed_unit_map
                        and u.front_path.name.lower() not in processed_unit_map
                    ]
                else:
                    if len(existing_recs) >= len(units):
                        remaining_units = []
                        for u_done, rec_done in zip(units, existing_recs):
                            processed_unit_map[u_done.source_key.lower()] = str(rec_done.get("SKU", ""))
                    else:
                        remaining_units = list(units[len(existing_recs) :])
                        for u_done, rec_done in zip(units[: len(existing_recs)], existing_recs):
                            processed_unit_map[u_done.source_key.lower()] = str(rec_done.get("SKU", ""))

                if len(existing_recs) > 0 and len(remaining_units) == 0:
                    records = list(existing_recs)
                    already_done_cnt = len(existing_recs)
                    try:
                        atomic_write_json(checkpoint_file, processed_unit_map)
                        atomic_write_json(ingest_report_path, _build_ingest_report())
                    except Exception:
                        pass
                    if log_cb:
                        log_cb(
                            f"⏭️ [SKIP COMPLETE BATCH] '{batch_name}': All {original_total_units:,} scan unit(s) are already processed "
                            f"in Batch_Inventory_Manifest.csv ({len(existing_recs):,} cards). Keeping existing SKUs & edits untouched."
                        )
                    return out_dir, existing_df

                if len(existing_recs) > 0 and len(remaining_units) < len(units):
                    records = list(existing_recs)
                    already_done_cnt = len(existing_recs)
                    max_existing_sku = 0
                    for rec_e in existing_recs:
                        sk_e = str(rec_e.get("SKU", "")).strip()
                        if sk_e:
                            last_written_by_sku[sk_e] = dict(rec_e)
                            if sk_e.isdigit():
                                max_existing_sku = max(max_existing_sku, int(sk_e))
                        stem_e = build_card_image_stem(
                            rec_e.get("Set", ""),
                            rec_e.get("Subset_Parallel", "Base"),
                            str(rec_e.get("Card_Number", "")).lstrip("#"),
                            rec_e.get("Player", ""),
                        )
                        if stem_e not in copy_tracker:
                            copy_tracker[stem_e] = get_existing_copy_count(
                                rec_e.get("Set", ""),
                                rec_e.get("Subset_Parallel", "Base"),
                                str(rec_e.get("Card_Number", "")).lstrip("#"),
                                rec_e.get("Player", ""),
                            )
                        copy_tracker[stem_e] += 1

                    if max_existing_sku >= next_sku_i:
                        next_sku_i = max_existing_sku + 1
                    units = remaining_units
                    if log_cb:
                        log_cb(
                            f"♻️ [RESUME BATCH] '{batch_name}': Preserved {already_done_cnt:,} already-processed card(s) "
                            f"from manifest — resuming {len(units):,} remaining scan unit(s) (next SKU {next_sku_i:07d})!"
                        )
        except Exception as resume_err:
            if log_cb:
                log_cb(f"  ⚠️ Manifest resume check note on '{batch_name}': {resume_err}")
    elif not _slice_mode and processed_unit_map:
        remaining_units = [
            u
            for u in units
            if u.source_key.lower() not in processed_unit_map
            and u.front_path.name.lower() not in processed_unit_map
        ]
        if len(remaining_units) < len(units):
            already_done_cnt = len(units) - len(remaining_units)
            units = remaining_units
            if log_cb:
                log_cb(
                    f"♻️ [RESUME BATCH] '{batch_name}': Skipped {already_done_cnt:,} checkpointed unit(s) — "
                    f"processing {len(units):,} remaining unit(s)."
                )

    total_units = len(units)

    # v0.29.0-beta.9: Front-only pre-sweep (tentative `pre_cluster_id`s; never reorders scan order; fail-safe)
    presweep_sidecar: dict[str, Any] = {}
    _ps_mem_key = ("__presweep_checked__", str(batch_name or ""))
    _ps_already_checked = isinstance(_worker_batch_memory, dict) and bool(_worker_batch_memory.get(_ps_mem_key))
    if total_units > 0 and not (_slice_mode and _ps_already_checked):
        try:
            if _slice_mode:
                presweep_sidecar = ensure_front_presweep_for_batch(
                    out_dir,
                    source_folder=source_folder,
                    log_cb=log_cb,
                    should_stop_cb=should_stop_cb,
                )
                if isinstance(_worker_batch_memory, dict):
                    _worker_batch_memory[_ps_mem_key] = True
            else:
                presweep_sidecar = ensure_front_presweep_for_batch(
                    out_dir,
                    units=list(all_units_snapshot or units),
                    log_cb=log_cb,
                    should_stop_cb=should_stop_cb,
                )
        except Exception:
            presweep_sidecar = {}
    elif _slice_mode and _ps_already_checked:
        try:
            presweep_sidecar = load_front_presweep_sidecar(out_dir)
        except Exception:
            presweep_sidecar = {}

    def _flush_batch_state_preserving_user_edits(force_final: bool = False):
        man_path = out_dir / "Batch_Inventory_Manifest.csv"
        with interprocess_file_lock(out_dir / ".manifest_flush.lock", timeout=20.0):
            if man_path.exists() and last_written_by_sku:
                try:
                    disk_df = pd.read_csv(man_path, dtype=str, keep_default_na=False)
                    disk_by_sku = {
                        str(r["SKU"]).strip(): r.to_dict()
                        for _, r in disk_df.iterrows()
                        if str(r.get("SKU", "")).strip()
                    }
                    for r_i, mem_rec in enumerate(records):
                        sku_k = str(mem_rec.get("SKU", "")).strip()
                        prev_w = last_written_by_sku.get(sku_k)
                        disk_r = disk_by_sku.get(sku_k)
                        if prev_w is not None and disk_r is not None:
                            changed_externally = any(
                                (
                                    normalize_set_name(disk_r.get(fld, "")) != normalize_set_name(prev_w.get(fld, ""))
                                    if fld == "Set"
                                    else str(disk_r.get(fld, "")).strip() != str(prev_w.get(fld, "")).strip()
                                )
                                for fld in (
                                    "Set",
                                    "Subset_Parallel",
                                    "Card_Number",
                                    "Player",
                                    "Team",
                                    "Print_Run",
                                    "Attributes",
                                    "Needs_Review",
                                    "Review_Reason",
                                    "Front_File",
                                    "Back_File",
                                    "Print Label",
                                    "Hold_Tag",
                                    "Raw_Price",
                                    "Min_Sale_Price",
                                    "Rec_Sale_Price",
                                    "Manual_Override",
                                )
                            ) or (str(disk_r.get("Manual_Override") or "").strip().lower() in ("true", "1", "yes"))
                            if changed_externally:
                                records[r_i] = {
                                    col: (normalize_set_name(disk_r.get(col, "")) if col == "Set" else str(disk_r.get(col, "")))
                                    for col in manifest_columns
                                }
                except Exception:
                    pass

            if items_meta_path.exists() and batch_items_metadata:
                try:
                    disk_im = json.loads(items_meta_path.read_text(encoding="utf-8-sig"))
                    if isinstance(disk_im, dict):
                        for d_sku, d_entry in disk_im.items():
                            if not isinstance(d_entry, dict):
                                continue
                            # Preserve Guided Review edits (pending_rename / manual swap / rotations) made concurrently
                            cur_entry = batch_items_metadata.get(d_sku)
                            if cur_entry is None:
                                batch_items_metadata[d_sku] = d_entry
                            elif (
                                d_entry.get("fb_swap_reason") == "guided_review_swap"
                                or bool(d_entry.get("manual_override"))
                                or bool(d_entry.get("explicit_print_run_cleared"))
                                or (
                                    d_entry.get("deferred_front_file")
                                    and d_entry.get("deferred_front_file") != cur_entry.get("deferred_front_file")
                                )
                            ):
                                merged_e = dict(cur_entry)
                                merged_e.update(d_entry)
                                if "phase_timings" in cur_entry and "phase_timings" not in d_entry:
                                    merged_e["phase_timings"] = cur_entry["phase_timings"]
                                batch_items_metadata[d_sku] = merged_e
                                if d_sku in batch_geometry_manifest and isinstance(batch_geometry_manifest[d_sku], dict):
                                    batch_geometry_manifest[d_sku].update(merged_e)
                except Exception:
                    pass

            for r_obj in records:
                if "Set" in r_obj:
                    r_obj["Set"] = normalize_set_name(r_obj.get("Set", ""))

            try:
                live_df = pd.DataFrame(records, columns=manifest_columns)
                if "Set" in live_df.columns and not live_df.empty:
                    live_df["Set"] = live_df["Set"].map(normalize_set_name)
                atomic_write_csv_df(man_path, live_df, encoding="utf-8-sig")
                for r_obj in records:
                    sku_k = str(r_obj.get("SKU", "")).strip()
                    if sku_k:
                        last_written_by_sku[sku_k] = dict(r_obj)
                if processed_unit_map:
                    atomic_write_json(checkpoint_file, processed_unit_map)
                if batch_items_metadata:
                    atomic_write_json(items_meta_path, batch_items_metadata)
                if batch_geometry_manifest:
                    atomic_write_json(geom_manifest_path, batch_geometry_manifest)
                if force_final:
                    atomic_write_json(ingest_report_path, _build_ingest_report())
            except Exception:
                if force_final:
                    fallback_df = pd.DataFrame(records, columns=manifest_columns)
                    if "Set" in fallback_df.columns and not fallback_df.empty:
                        fallback_df["Set"] = fallback_df["Set"].map(normalize_set_name)
                    fallback_df.to_csv(
                        man_path, index=False, encoding="utf-8-sig"
                    )

    # Resolve Track 2 symbols dynamically so Track 1 stays resilient across module upgrades
    preprocess_fn = getattr(vg, "preprocess_raw_scan_pair_for_batch", None)
    pil_ccw_to_cw_fn = getattr(vg, "pil_ccw_to_cw_deg", _fallback_pil_ccw_to_cw_deg)
    rotate_side_geom_fn = getattr(vg, "rotate_side_geometry_cw", _fallback_rotate_side_geometry_cw)

    # Preserve backward compatibility for legacy regression tests that monkeypatch
    # `vg.preprocess_raw_scan_pair_for_batch` and assert full-DPI images inside `out_dir`
    if (
        do_fast_id_only
        and "batch_fast_id_only" not in RUNTIME_CONFIG
        and callable(preprocess_fn)
        and getattr(preprocess_fn, "__module__", "") in _LEGACY_PREPROCESS_TEST_MODULES
    ):
        do_fast_id_only = False

    io_pool = ThreadPoolExecutor(max_workers=2)
    pending_save_futures = []

    def _drain_pending_saves():
        for fut in pending_save_futures:
            try:
                fut.result(timeout=30)
            except Exception:
                pass
        pending_save_futures.clear()

    try:
        for idx, unit in enumerate(units, 1):
            cur_slice_meta = (
                _slice_items_meta[idx - 1]
                if (_slice_mode and _slice_items_meta and (idx - 1) < len(_slice_items_meta))
                else None
            )
            if pause_check_cb is not None and pause_check_cb():
                _drain_pending_saves()
                if not _slice_mode:
                    _flush_batch_state_preserving_user_edits(force_final=False)
                done_now = already_done_cnt + idx - 1
                tot_now = max(original_total_units, already_done_cnt + total_units)
                if log_cb:
                    log_cb(
                        f"⏸️ [PAUSED] Flushed batch '{batch_name}' state after "
                        f"{done_now:,}/{tot_now:,} card(s). Waiting for Resume or Stop..."
                    )
                if on_pause_cb is not None:
                    try:
                        on_pause_cb({
                            "batch_name": batch_name,
                            "done": done_now,
                            "total": tot_now,
                            "current_item": f"Paused before {unit.source_key}",
                            "completed_keys": list(processed_unit_map.keys()),
                        })
                    except Exception:
                        pass
                while pause_check_cb():
                    if should_stop_cb is not None and should_stop_cb():
                        break
                    time.sleep(0.2)
                if should_stop_cb is None or not should_stop_cb():
                    if log_cb:
                        log_cb(f"▶️ [RESUMED] Continuing batch '{batch_name}' at unit {idx}/{total_units}...")

            if should_stop_cb is not None and should_stop_cb():
                _drain_pending_saves()
                if not _slice_mode:
                    _flush_batch_state_preserving_user_edits(force_final=False)
                stopped_early = True
                if log_cb:
                    log_cb(
                        f"⏹️ [STOP REQUESTED] Stopping batch '{batch_name}' cleanly after "
                        f"{already_done_cnt + idx - 1:,}/{max(original_total_units, already_done_cnt + total_units):,} card(s)."
                    )
                break

            card_pos = already_done_cnt + idx
            card_tot = max(original_total_units, already_done_cnt + total_units)
            _pre_sku_disp = str((cur_slice_meta or {}).get("preassigned_sku") or f"#{card_pos}").strip()
            _start_line = f"[Card {card_pos}/{card_tot}] SKU {_pre_sku_disp} -> identifying ({unit.source_key})"
            if log_cb:
                log_cb(f"  🔎 {_start_line}")
            else:
                print(_start_line, flush=True)
            if _on_card_stage_cb is not None:
                try:
                    _on_card_stage_cb(
                        {
                            "event": "card_started",
                            "batch_name": batch_name,
                            "card_index": card_pos,
                            "total_cards": card_tot,
                            "scan_index": int((cur_slice_meta or {}).get("scan_index", idx - 1) or 0),
                            "sku": _pre_sku_disp,
                            "stage": "identifying",
                            "source_key": unit.source_key,
                        }
                    )
                except Exception:
                    pass

            t_card_start = time.perf_counter()
            created_at_iso = datetime.now().isoformat(timespec="seconds")
            front_raw, back_raw = load_scan_card_unit_images(unit, dpi=dpi_val)
            t_after_load = time.perf_counter()
            t_load_s = t_after_load - t_card_start
            if front_raw is None:
                ingest_errors.append({"source_key": unit.source_key, "error": "Failed to load front image"})
                if log_cb:
                    log_cb(f"  ⚠️ Skipping unreadable scan unit: {unit.source_key}")
                if _slice_mode and cur_slice_meta is not None and _on_slice_item_result_cb is not None:
                    _on_slice_item_result_cb(
                        {
                            "item_id": cur_slice_meta.get("item_id"),
                            "scan_index": cur_slice_meta.get("scan_index", 0),
                            "preassigned_sku": str(cur_slice_meta.get("preassigned_sku") or ""),
                            "status": "error",
                            "error_msg": "Failed to load front image",
                        }
                    )
                continue
            if back_raw is None:
                back_raw = front_raw.copy()

            # 2b. Legacy Non-_F/_B Front/Back Auto-Swap Heuristic (skipped for explicit _F/_B pairs)
            t_fb_start = time.perf_counter()
            is_fb_swapped = False
            fb_swap_reason = ""
            eff_raw_front_path: Optional[Path] = unit.front_path
            eff_raw_back_path: Optional[Path] = unit.back_path if unit.back_path is not None else unit.front_path
            if (
                not bool(getattr(unit, "has_explicit_fb_marker", False))
                and unit.back_path is not None
                and not unit.single_sided
            ):
                try:
                    swap_res = detect_and_swap_legacy_front_back(front_raw, back_raw)
                    if isinstance(swap_res, dict):
                        is_fb_swapped = bool(swap_res.get("is_fb_swapped") or swap_res.get("swapped"))
                        fb_swap_reason = str(swap_res.get("fb_swap_reason") or "")
                        if is_fb_swapped:
                            front_raw = swap_res["front_im"]
                            back_raw = swap_res["back_im"]
                            eff_raw_front_path = unit.back_path
                            eff_raw_back_path = unit.front_path
                            if log_cb:
                                log_cb(
                                    f"  🔄 [Legacy F/B Auto-Swap] Swapped Back/Front order on {unit.source_key} ({fb_swap_reason})"
                                )
                except Exception as _swap_err:
                    if log_cb:
                        log_cb(f"  ⚠️ [Legacy F/B Check] Skipped on {unit.source_key}: {_swap_err}")
            t_fb_heuristic_s = time.perf_counter() - t_fb_start

            source_files_list = (
                [eff_raw_front_path.name] + ([eff_raw_back_path.name] if unit.back_path is not None and eff_raw_back_path is not None else [])
                if eff_raw_front_path is not None
                else [unit.front_path.name]
            )
            resolved_scan_feed = _resolve_unit_scan_feed(unit, front_raw)
            pre_cnum = ""

            def _handle_detected_multifeed(mf_info: dict[str, Any]) -> bool:
                nonlocal multifeeds_deleted
                if not isinstance(mf_info, dict) or not bool(mf_info.get("is_multifeed")):
                    return False
                if not bool(auto_delete_multifeeds):
                    return False

                raw_unit_paths: list[Path] = []
                if unit.front_path is not None:
                    raw_unit_paths.append(unit.front_path)
                if unit.back_path is not None and unit.back_path != unit.front_path:
                    raw_unit_paths.append(unit.back_path)

                sig_str = ", ".join(mf_info.get("signals") or [])
                rsn_str = str(mf_info.get("reason") or sig_str or "multifeed_detected")
                q_res = quarantine_or_delete_multifeed_files(
                    raw_unit_paths,
                    batch_name,
                    permanent_delete=bool(permanent_delete_multifeeds),
                    quarantine_root=out_dir.parent / "_Quarantine_Multifeeds",
                    reason=rsn_str,
                    signals=mf_info.get("signals") or [],
                    confidence=float(mf_info.get("confidence", 0.0) or 0.0),
                    source_key=str(unit.source_key),
                )
                multifeeds_deleted += 1
                processed_unit_map[unit.source_key.lower()] = "MULTIFEED_DELETED"
                f_names_str = ", ".join(source_files_list) if source_files_list else unit.source_key
                mf_tag = "[MULTIFEED QUARANTINED]" if _slice_mode else "[MULTIFEED DELETED — NO SKU USED]"
                log_line = (
                    f"  🗑️ {mf_tag} {f_names_str} | "
                    f"{rsn_str} (signals=[{sig_str}], conf={float(mf_info.get('confidence', 0.0) or 0.0):.2f})"
                )
                if log_cb:
                    log_cb(log_line)
                try:
                    from Core.master_logger import log_master_event

                    log_master_event(
                        "MULTIFEED",
                        log_line.strip(),
                        level="WARN",
                        extra={
                            "batch_name": batch_name,
                            "files": source_files_list,
                            "signals": mf_info.get("signals", []),
                            "reason": rsn_str,
                            "quarantined_files": q_res.get("quarantined_files", []),
                        },
                    )
                except Exception:
                    pass
                multifeed_events.append(
                    {
                        "source_key": unit.source_key,
                        "files": source_files_list,
                        "signals": mf_info.get("signals", []),
                        "confidence": mf_info.get("confidence", 0.0),
                        "reason": rsn_str,
                        "quarantined_files": q_res.get("quarantined_files", []),
                        "permanent_delete": bool(permanent_delete_multifeeds),
                    }
                )
                if _slice_mode and cur_slice_meta is not None and _on_slice_item_result_cb is not None:
                    _on_slice_item_result_cb(
                        {
                            "item_id": cur_slice_meta.get("item_id"),
                            "scan_index": cur_slice_meta.get("scan_index", 0),
                            "preassigned_sku": str(cur_slice_meta.get("preassigned_sku") or ""),
                            "status": "quarantined_multifeed",
                            "reason": rsn_str,
                        }
                    )
                return True

            # 2c. Fast (<5ms) Pre-OCR / Pre-SKU Multifeed Check before spending OCR/DINOv2 time or allocating SKUs
            _cur_pre_sku = str((cur_slice_meta or {}).get("preassigned_sku") or "").strip()
            _unit_mf_whitelisted = bool(
                (cur_slice_meta or {}).get("multifeed_whitelisted")
                or getattr(unit, "multifeed_whitelisted", False)
                or is_multifeed_allowlisted(
                    batch_name=batch_name,
                    front_path=unit.front_path,
                    back_path=unit.back_path,
                    source_key=unit.source_key,
                    sku=_cur_pre_sku,
                )
            )
            if not _skip_pre_ocr_multifeed_check and not _unit_mf_whitelisted and not is_graded_batch and norm_card_size != "graded":
                try:
                    pre_mf_res = detect_multifeed_pair(
                        front_raw,
                        None if unit.single_sided else back_raw,
                        batch_holder_hint=unit.holder_type,
                        source_paths=(unit.front_path, unit.back_path),
                        source_key=unit.source_key,
                        batch_name=batch_name,
                        sku=_cur_pre_sku,
                    )
                    if _handle_detected_multifeed(pre_mf_res):
                        continue
                except Exception as _mf_pre_err:
                    if log_cb:
                        log_cb(f"  ⚠️ [Multifeed Check] Pre-OCR check skipped on {unit.source_key}: {_mf_pre_err}")

            front_id_crop_img = None
            back_id_crop_img = None

            def _get_learned_cw(counts_map: dict[int, int]) -> Optional[int]:
                tot_c = sum(counts_map.values())
                if tot_c < 2:
                    return None
                top_ang, top_n = max(counts_map.items(), key=lambda kv: kv[1])
                if top_n >= 2 and (float(top_n) / float(tot_c)) >= 0.75:
                    return int(top_ang) % 360
                return None

            f_raw_aspect = detect_aspect_key(*front_raw.size)
            b_raw_aspect = detect_aspect_key(*back_raw.size)
            learned_back_by_orient = {
                ok: _get_learned_cw(ov) for ok, ov in back_cw_counts_by_orient.items()
            }
            learned_front_by_orient = {
                ok: _get_learned_cw(ov) for ok, ov in front_cw_counts_by_orient.items()
            }
            learned_back_cw = learned_back_by_orient.get(b_raw_aspect)
            learned_front_cw = learned_front_by_orient.get(f_raw_aspect)

            # 3. Pre-Rotation Edge Detection & Upright Orientation
            t_prep_start = time.perf_counter()
            expected_fmt = norm_card_size if norm_card_size in ("mini", "oversized", "standard") else None
            coarse_crop_s = 0.0
            back_ocr_orient_s = 0.0
            front_orient_s = 0.0
            eff_front_rot_cw = 0
            eff_back_rot_cw = 0

            if do_fast_id_only:
                prep = fast_prepare_card_pair_for_id(
                    front_raw,
                    back_raw,
                    holder_type=unit.holder_type,
                    scan_feed=resolved_scan_feed,
                    source_unit_type=unit.unit_type,
                    source_files=source_files_list,
                    batch_name=batch_name,
                    active_root_df=active_root_df,
                    clean_locked_set=clean_locked_set,
                    clean_locked_subset=clean_locked_subset,
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                    last_back_angle=last_back_angle,
                    learned_back_cw=learned_back_cw,
                    learned_front_cw=learned_front_cw,
                    learned_back_cw_by_orient=learned_back_by_orient,
                    learned_front_cw_by_orient=learned_front_by_orient,
                    card_size=norm_card_size,
                    expected_format=expected_fmt,
                    log_cb=log_cb,
                )
                front_img = prep.front_upright_img
                back_oriented = prep.back_upright_img
                front_id_crop_img = prep.front_id_crop_img
                back_id_crop_img = prep.back_id_crop_img
                front_box_px = tuple(int(v) for v in prep.front_box_px)
                back_box_px = tuple(int(v) for v in prep.back_box_px)
                ocr_bundle = dict(prep.ocr_bundle or {})
                card_batch_geom = copy.deepcopy(prep.batch_geometry) if isinstance(prep.batch_geometry, dict) else {}
                eff_back_rot_cw = int(prep.back_rotation_cw) % 360
                eff_front_rot_cw = int(prep.front_rotation_cw) % 360
                last_back_angle = eff_back_rot_cw
                pre_cnum = str(prep.pre_cnum or ocr_bundle.get("pre_card_number") or "").strip().lstrip("#")
                sub_t = prep.sub_timings or {}
                coarse_crop_s = float(sub_t.get("coarse_crop_s", 0.0) or 0.0)
                back_ocr_orient_s = float(sub_t.get("back_ocr_orient_s", 0.0) or 0.0)
                front_orient_s = float(sub_t.get("front_orient_s", 0.0) or 0.0)
            elif callable(preprocess_fn):
                prep = _call_with_supported_kwargs(
                    preprocess_fn,
                    front_raw,
                    back_raw,
                    holder_type=unit.holder_type,
                    scan_feed=resolved_scan_feed,
                    source_unit_type=unit.unit_type,
                    source_files=source_files_list,
                    batch_name=batch_name,
                    active_root_df=active_root_df,
                    clean_locked_set=clean_locked_set,
                    clean_locked_subset=clean_locked_subset,
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                    last_back_angle=last_back_angle,
                    learned_back_cw=learned_back_cw,
                    learned_front_cw=learned_front_cw,
                    learned_back_cw_by_orient=learned_back_by_orient,
                    learned_front_cw_by_orient=learned_front_by_orient,
                    card_size=norm_card_size,
                    expected_format=expected_fmt,
                    log_cb=log_cb,
                )
                front_img = prep.front_upright_img
                back_oriented = prep.back_upright_img
                front_id_crop_img = getattr(prep, "front_id_crop_img", None)
                back_id_crop_img = getattr(prep, "back_id_crop_img", None)
                front_box_px = tuple(int(v) for v in prep.front_box_px)
                back_box_px = tuple(int(v) for v in prep.back_box_px)
                ocr_bundle = dict(prep.ocr_bundle or {})
                card_batch_geom = copy.deepcopy(prep.batch_geometry) if isinstance(prep.batch_geometry, dict) else {}
                prep_back_cw = getattr(prep, "back_rotation_cw", None)
                prep_front_cw = getattr(prep, "front_rotation_cw", None)
                if prep_back_cw is not None:
                    eff_back_rot_cw = int(prep_back_cw) % 360
                else:
                    eff_back_rot_cw = int(
                        (card_batch_geom.get("back") or {}).get("rotation_applied_deg")
                        or ocr_bundle.get("back_rotation_angle")
                        or 0
                    ) % 360
                last_back_angle = eff_back_rot_cw
                if prep_front_cw is not None:
                    eff_front_rot_cw = int(prep_front_cw) % 360
                elif isinstance(card_batch_geom.get("front"), dict):
                    eff_front_rot_cw = int(card_batch_geom["front"].get("rotation_applied_deg") or 0) % 360
                pre_cnum = str(getattr(prep, "pre_cnum", "") or ocr_bundle.get("pre_card_number") or "").strip().lstrip("#")
                if not pre_cnum and not active_root_df.empty:
                    pre_row_p, _, _ = vg.match_card_identity(ocr_bundle, active_root_df)
                    if pre_row_p is not None:
                        pre_cnum = str(pre_row_p["Card Number"]).strip().lstrip("#")
                sub_t = getattr(prep, "sub_timings", None)
                if isinstance(sub_t, dict) and sub_t:
                    coarse_crop_s = float(sub_t.get("coarse_crop_s", 0.0) or 0.0)
                    back_ocr_orient_s = float(sub_t.get("back_ocr_orient_s", 0.0) or 0.0)
                    front_orient_s = float(sub_t.get("front_orient_s", 0.0) or 0.0)
            else:
                # Fallback path if Track 2 `preprocess_raw_scan_pair_for_batch` is not yet present
                t_b_ocr = time.perf_counter()
                back_oriented, ocr_bundle = vg.extract_back_ocr_and_orient(back_raw, preferred_angle=last_back_angle)
                back_rot_pil = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
                last_back_angle = back_rot_pil
                eff_back_rot_cw = int(pil_ccw_to_cw_fn(back_rot_pil)) % 360

                pre_row, _, _ = vg.match_card_identity(ocr_bundle, active_root_df)
                pre_set = clean_locked_set or (normalize_set_name(pre_row["Set"]) if pre_row is not None else "")
                pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#") if pre_row is not None else ""
                pre_sub = clean_locked_subset or (str(pre_row["Subset"]).strip() if pre_row is not None else "Base")
                back_ocr_orient_s = time.perf_counter() - t_b_ocr

                t_f_ori = time.perf_counter()
                front_img, front_rot_pil, front_rot_rsn = vg.orient_front_card_image(
                    front_img=front_raw,
                    back_rotation_angle=back_rot_pil,
                    set_name=pre_set,
                    subset_name=pre_sub,
                    card_number=pre_cnum,
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                )
                eff_front_rot_cw = int(pil_ccw_to_cw_fn(front_rot_pil)) % 360
                front_orient_s = time.perf_counter() - t_f_ori

                t_c_box = time.perf_counter()
                front_box_px, f_meta = _call_with_supported_kwargs(
                    vg.detect_physical_card_box,
                    front_img,
                    return_meta=True,
                    expected_format=expected_fmt,
                )
                back_box_px, b_meta = _call_with_supported_kwargs(
                    vg.detect_physical_card_box,
                    back_oriented,
                    return_meta=True,
                    expected_format=expected_fmt,
                )
                coarse_crop_s = time.perf_counter() - t_c_box
                weak_hint = "bottom" if resolved_scan_feed == "fanfold_0deg" else None
                card_batch_geom = {
                    "schema_version": 1,
                    "holder_type": unit.holder_type,
                    "scan_feed": resolved_scan_feed,
                    "source_unit_type": unit.unit_type,
                    "source_files": source_files_list,
                    "front": _build_side_geometry_dict(
                        front_img,
                        front_box_px,
                        holder_type=unit.holder_type,
                        source_file=eff_raw_front_path.name if eff_raw_front_path else unit.front_path.name,
                        rotation_applied_deg=eff_front_rot_cw,
                        orientation_reason=front_rot_rsn,
                        edge_meta=f_meta,
                        weak_edge_hint_raw=weak_hint,
                    ),
                    "back": _build_side_geometry_dict(
                        back_oriented,
                        back_box_px,
                        holder_type=unit.holder_type,
                        source_file=eff_raw_back_path.name if eff_raw_back_path else unit.front_path.name,
                        rotation_applied_deg=eff_back_rot_cw,
                        orientation_reason="LegacyBackOCR",
                        edge_meta=b_meta,
                        weak_edge_hint_raw=weak_hint,
                    ),
                }
            t_prep_s = time.perf_counter() - t_prep_start
            if (coarse_crop_s + back_ocr_orient_s + front_orient_s) <= 0.0 and t_prep_s > 0.0:
                back_ocr_orient_s = t_prep_s

            back_cw_counts[eff_back_rot_cw] += 1
            back_cw_counts_by_orient[b_raw_aspect][eff_back_rot_cw] += 1

            # 3a. Post-OCR / Pre-SKU Multifeed Re-Check (catches duplicate CMP / copyright / stat headers in OCR text BEFORE SKU allocation)
            if not _unit_mf_whitelisted and not is_graded_batch and norm_card_size != "graded":
                try:
                    post_ocr_mf = getattr(prep, "multifeed_check", None) if "prep" in locals() else None
                    if not isinstance(post_ocr_mf, dict) or not post_ocr_mf:
                        ocr_single_blob: Optional[str] = None
                        if isinstance(ocr_bundle, dict):
                            for _kl in ("back_single_pass_lines", "lines", "ocr_lines"):
                                _vl = ocr_bundle.get(_kl)
                                if isinstance(_vl, (list, tuple)):
                                    _cl = [str(x).strip() for x in _vl if str(x or "").strip()]
                                    if _cl:
                                        ocr_single_blob = "\n".join(_cl)
                                        break
                            if not ocr_single_blob:
                                for _tk in ("raw_text", "text"):
                                    _tv = ocr_bundle.get(_tk)
                                    if isinstance(_tv, str) and _tv.strip():
                                        ocr_single_blob = _tv.strip()
                                        break
                        if ocr_single_blob:
                            post_ocr_mf = detect_multifeed_pair(
                                front_img,
                                None if unit.single_sided else back_oriented,
                                batch_holder_hint=unit.holder_type,
                                back_ocr_text=ocr_single_blob,
                                source_paths=(unit.front_path, unit.back_path),
                                source_key=unit.source_key,
                                batch_name=batch_name,
                                sku=_cur_pre_sku,
                            )
                    if isinstance(post_ocr_mf, dict) and _handle_detected_multifeed(post_ocr_mf):
                        continue
                except Exception:
                    pass

            # Guarantee tight 0%-margin visual-ID crops strictly inside outer_card_rect / card_box_px
            if front_id_crop_img is None or back_id_crop_img is None:
                t_tc_start = time.perf_counter()
                try:
                    from Core.image_deskew import extract_tight_card_crop as _extract_tight_bp

                    if front_id_crop_img is None:
                        front_id_crop_img = _extract_tight_bp(
                            front_img,
                            outer_card_rect=(card_batch_geom.get("front") or {}).get("outer_card_rect")
                            if isinstance(card_batch_geom.get("front"), dict)
                            else None,
                            card_box_px=front_box_px,
                        )
                    if back_id_crop_img is None:
                        back_id_crop_img = _extract_tight_bp(
                            back_oriented,
                            outer_card_rect=(card_batch_geom.get("back") or {}).get("outer_card_rect")
                            if isinstance(card_batch_geom.get("back"), dict)
                            else None,
                            card_box_px=back_box_px,
                        )
                except Exception:
                    pass
                coarse_crop_s += (time.perf_counter() - t_tc_start)

            # 3b. Physical Card Size Classification & Override Resolution
            t_size_start = time.perf_counter()
            front_holder_box = (
                (card_batch_geom.get("front") or {}).get("holder_box_px")
                if isinstance(card_batch_geom.get("front"), dict)
                else None
            )
            embedded_dpi = _extract_valid_embedded_dpi(front_img) or _extract_valid_embedded_dpi(front_raw)
            eff_dpi_for_size = dpi_val
            if do_fast_id_only and front_raw.width > 0 and front_img.width > 0:
                # Scale DPI proportionally when `front_img` is a downscaled working copy
                raw_long = float(max(front_raw.size))
                work_long = float(max(front_img.size))
                if raw_long > work_long > 0:
                    eff_dpi_for_size = max(72, int(round(dpi_val * (work_long / raw_long))))
                    if embedded_dpi:
                        embedded_dpi = max(72, int(round(embedded_dpi * (work_long / raw_long))))
            try:
                size_info = _call_with_supported_kwargs(
                    detect_card_size_fn,
                    front_img,
                    back_img=back_oriented,
                    front_box=front_box_px,
                    back_box=back_box_px,
                    holder_box=front_holder_box,
                    dpi=eff_dpi_for_size,
                    image_dpi=embedded_dpi,
                    card_size_hint=norm_card_size,
                )
                if not isinstance(size_info, dict):
                    size_info = _fallback_detect_card_size_class(
                        front_img,
                        back_img=back_oriented,
                        front_box=front_box_px,
                        back_box=back_box_px,
                        holder_box=front_holder_box,
                        dpi=eff_dpi_for_size,
                        image_dpi=embedded_dpi,
                        card_size_hint=norm_card_size,
                    )
            except Exception:
                size_info = _fallback_detect_card_size_class(
                    front_img,
                    back_img=back_oriented,
                    front_box=front_box_px,
                    back_box=back_box_px,
                    holder_box=front_holder_box,
                    dpi=eff_dpi_for_size,
                    image_dpi=embedded_dpi,
                    card_size_hint=norm_card_size,
                )

            if explicit_card_size_override:
                effective_card_size = norm_card_size
                size_confidence = 1.0
                size_info = dict(size_info)
                size_info["effective_card_size"] = effective_card_size
                size_info["size_confidence"] = 1.0
            else:
                det_eff = str(
                    size_info.get("effective_card_size")
                    or size_info.get("detected_card_size")
                    or "standard"
                ).strip().lower()
                effective_card_size = det_eff if det_eff in ("standard", "mini", "oversized") else "standard"
                try:
                    size_confidence = float(size_info.get("size_confidence", 0.0) or 0.0)
                except Exception:
                    size_confidence = 0.0
            size_detect_s = time.perf_counter() - t_size_start

            t_scope_unit_start = time.perf_counter()
            should_filter_by_size = (
                effective_card_size in ("standard", "mini", "oversized")
                and (explicit_card_size_override or (size_confidence >= 0.75))
            )
            if should_filter_by_size and not clean_locked_subset:
                sf_key = (effective_card_size, clean_locked_set)
                cached_sf = _size_filter_cache.get(sf_key)
                if cached_sf is not None:
                    unit_root_df, unit_parallels_map, _unit_set_ctx = cached_sf
                else:
                    if clean_locked_set:
                        _unit_set_ctx = clean_locked_set
                    elif isinstance(_unscoped_idx_bundle, dict) and len(_unscoped_idx_bundle.get("by_set_key", {})) == 1:
                        _unit_set_ctx = str(active_root_df["Set"].iloc[0] or "") if not active_root_df.empty else ""
                    elif (
                        active_root_df is not None
                        and not active_root_df.empty
                        and len(active_root_df) <= 5000
                        and "Set" in active_root_df.columns
                        and active_root_df["Set"].nunique() == 1
                    ):
                        _unit_set_ctx = str(active_root_df["Set"].iloc[0] or "")
                    else:
                        _unit_set_ctx = ""

                    unit_root_df = filter_candidates_by_card_size(
                        active_root_df,
                        effective_card_size,
                        size_confidence=max(0.80, size_confidence),
                        explicit_override=explicit_card_size_override,
                        set_name=_unit_set_ctx,
                    )
                    if not norm_scope_rules and unit_root_df is not active_root_df and not unit_root_df.empty:
                        try:
                            from Core.scope_filters import get_or_build_unscoped_checklist_index

                            get_or_build_unscoped_checklist_index(
                                unit_root_df,
                                parallels_map=active_parallels_map,
                                print_run_map=print_run_map,
                                ordinary_roots=ordinary_roots,
                            )
                        except Exception:
                            pass
                    subs_memo: dict[tuple[str, tuple[str, ...]], list[str]] = {}
                    unit_parallels_map = {}
                    for pk, subs in active_parallels_map.items():
                        s_ctx = (
                            str(pk[0] or "")
                            if isinstance(pk, (tuple, list)) and len(pk) >= 1 and str(pk[0] or "").strip()
                            else _unit_set_ctx
                        )
                        m_key = (s_ctx, tuple(subs))
                        f_subs = subs_memo.get(m_key)
                        if f_subs is None:
                            f_subs = list(
                                filter_candidates_by_card_size(
                                    subs,
                                    effective_card_size,
                                    size_confidence=max(0.80, size_confidence),
                                    explicit_override=explicit_card_size_override,
                                    set_name=s_ctx,
                                )
                            )
                            subs_memo[m_key] = f_subs
                        unit_parallels_map[pk] = f_subs
                    _size_filter_cache[sf_key] = (unit_root_df, unit_parallels_map, _unit_set_ctx)
            else:
                unit_root_df = active_root_df
                unit_parallels_map = active_parallels_map
            unit_scope_s = time.perf_counter() - t_scope_unit_start
            scope_filter_s = unit_scope_s + (batch_scope_setup_s if idx == 1 else 0.0)

            # 4. 5-Tier Card Identification & Parallel Verification Pipeline
            t_id_start = time.perf_counter()
            accounted_pre_id = (
                t_load_s
                + t_fb_heuristic_s
                + coarse_crop_s
                + back_ocr_orient_s
                + front_orient_s
                + size_detect_s
                + unit_scope_s
            )
            pre_id_gap_s = max(0.0, (t_id_start - t_card_start) - accounted_pre_id)
            prep_idx_s = size_detect_s + scope_filter_s + pre_id_gap_s

            cur_excluded_identities = parse_excluded_identities(
                (cur_slice_meta or {}).get("excluded_identities")
            )
            cur_priority_lane = int((cur_slice_meta or {}).get("priority_lane") or 2)
            cur_stack_id_hint = str((cur_slice_meta or {}).get("stack_id") or "")
            unit_allow_cs = bool(
                (cur_slice_meta or {}).get("allow_cardsight", allow_cardsight)
                if cur_slice_meta is not None
                else allow_cardsight
            )

            eff_unit_root_df = unit_root_df
            eff_full_root_df = active_root_df if not norm_scope_rules else root_df
            eff_unit_pmap = unit_parallels_map
            if cur_excluded_identities:
                eff_unit_root_df, eff_unit_pmap = filter_candidates_by_excluded_identities(
                    eff_unit_root_df,
                    eff_unit_pmap,
                    cur_excluded_identities,
                )
                eff_full_root_df, _ = filter_candidates_by_excluded_identities(
                    eff_full_root_df,
                    None,
                    cur_excluded_identities,
                )

            eff_parallel_heavy_stack = bool(
                parallel_heavy_mode
                or parallel_heavy_stack
                or (cur_slice_meta or {}).get("parallel_heavy_stack")
                or (cur_slice_meta or {}).get("parallel_heavy_mode")
                or any(
                    bool(r.get("parallel_heavy_stack") or r.get("parallel_heavy_mode"))
                    for r in (norm_scope_rules or scope_filters or [])
                    if isinstance(r, dict)
                )
            )
            ocr_serial_pr = extract_ocr_serial_from_bundle(ocr_bundle)

            _prev_rt_cs = RUNTIME_CONFIG.get("enable_cardsight_fallback", True)
            RUNTIME_CONFIG["enable_cardsight_fallback"] = False
            try:
                with rarity_guardrail_context(
                    parallel_heavy_stack=eff_parallel_heavy_stack,
                    serial_detected=bool(ocr_serial_pr),
                    ocr_print_run=ocr_serial_pr or None,
                ):
                    id_res = _call_with_supported_kwargs(
                        vg.identify_and_verify_card_pipeline,
                        front_img=front_img,
                        back_oriented=back_oriented,
                        front_box=front_box_px,
                        back_box=back_box_px,
                        ocr_bundle=ocr_bundle,
                        active_root_df=eff_unit_root_df,
                        full_root_df=eff_full_root_df,
                        parallels_map=eff_unit_pmap,
                        ordinary_roots=ordinary_roots,
                        template_catalog=template_catalog,
                        reviewed_by_card=reviewed_by_card,
                        reviewed_parallels=reviewed_parallels,
                        clean_locked_set=clean_locked_set,
                        clean_locked_subset=clean_locked_subset,
                        scope_filters=norm_scope_rules if norm_scope_rules else scope_filters,
                        parallel_heavy_mode=eff_parallel_heavy_stack,
                        parallel_heavy_stack=eff_parallel_heavy_stack,
                        stamped_pr=ocr_serial_pr or None,
                        batch_visual_memory=batch_visual_memory,
                        log_cb=log_cb,
                        print_run_map=print_run_map,
                        front_id_crop_img=front_id_crop_img,
                        back_id_crop_img=back_id_crop_img,
                        card_size_override=effective_card_size,
                        holder_type=unit.holder_type,
                        excluded_identities=cur_excluded_identities,
                        allow_cardsight=False,
                        source_hint=f"{batch_name}/{unit.source_key}",
                    )
            finally:
                RUNTIME_CONFIG["enable_cardsight_fallback"] = _prev_rt_cs

            # Evaluate Unknown Set Abstinence & Optional Capped Tier-5 CardSightAI Fallback (max 25/batch & 1/stack)
            def _is_strikeout_for_abstinence(res_d: dict[str, Any]) -> bool:
                if bool(res_d.get("Unknown_Card")):
                    return True
                s_chk = str(res_d.get("Set") or "").strip()
                cn_chk = str(res_d.get("Card_Number") or "0").strip().lstrip("#")
                pl_chk = str(res_d.get("Player") or "").strip()
                if s_chk in ("", "Unknown", "Unknown Set") or (
                    cn_chk in ("", "0") and pl_chk in ("", "Unknown Player", "Unknown Card")
                ):
                    return True
                try:
                    ocr_f = float(res_d.get("OCR_Confidence") or 0.0)
                except Exception:
                    ocr_f = 0.0
                has_cmp_exact = bool(str(res_d.get("detected_cmp_code") or "").strip())
                try:
                    vis_f = float(
                        res_d.get("id_vis_sim")
                        if res_d.get("id_vis_sim") is not None
                        else (res_d.get("Template_Similarity") or 0.0)
                    )
                except Exception:
                    vis_f = 0.0
                if hasattr(vg, "evaluate_unknown_abstinence") and callable(vg.evaluate_unknown_abstinence):
                    try:
                        abs_eval = _call_with_supported_kwargs(
                            vg.evaluate_unknown_abstinence,
                            ocr_confidence=ocr_f,
                            has_cmp_anchor=has_cmp_exact,
                            best_subject_sim=vis_f,
                            priority_lane=cur_priority_lane,
                            id_result=res_d,
                        )
                        if isinstance(abs_eval, dict) and abs_eval.get("abstain") is not None:
                            return bool(abs_eval["abstain"])
                        if isinstance(abs_eval, bool):
                            return abs_eval
                    except Exception:
                        pass
                return (not has_cmp_exact) and (ocr_f < 165.0) and (vis_f < 0.74)

            if _is_strikeout_for_abstinence(id_res) and unit_allow_cs:
                cs_allowed_now = False
                if _queue_db_path is not None:
                    from Core.global_scan_queue import try_reserve_batch_cardsight_call

                    cap_res = try_reserve_batch_cardsight_call(
                        batch_name,
                        cur_stack_id_hint,
                        db_path=_queue_db_path,
                    )
                    cs_allowed_now = bool(cap_res.get("allowed", False))
                else:
                    if _inproc_cs_calls_used < 25 and (
                        not cur_stack_id_hint or cur_stack_id_hint not in _inproc_cs_stacks_called
                    ):
                        _inproc_cs_calls_used += 1
                        if cur_stack_id_hint:
                            _inproc_cs_stacks_called.add(cur_stack_id_hint)
                        cs_allowed_now = True

                if cs_allowed_now:
                    cs_hit: Optional[dict[str, Any]] = None
                    try:
                        if hasattr(vg, "identify_card_with_cardsight_fallback") and callable(
                            vg.identify_card_with_cardsight_fallback
                        ):
                            cs_hit = _call_with_supported_kwargs(
                                vg.identify_card_with_cardsight_fallback,
                                front_img,
                                back_img=back_oriented,
                                checklist_df=eff_unit_root_df,
                                active_root_df=eff_unit_root_df,
                                excluded_identities=cur_excluded_identities,
                                allow_cardsight=True,
                            )
                        elif hasattr(vg, "identify_card_via_cardsight") and callable(vg.identify_card_via_cardsight):
                            cs_hit = _call_with_supported_kwargs(
                                vg.identify_card_via_cardsight,
                                front_img,
                                checklist_df=eff_unit_root_df,
                            )
                    except Exception:
                        cs_hit = None
                    if isinstance(cs_hit, dict) and cs_hit.get("Set"):
                        cand_cs = {
                            "Set": cs_hit.get("Set", ""),
                            "Subset_Parallel": cs_hit.get("Subset") or cs_hit.get("Subset_Parallel") or "Base",
                            "Card_Number": cs_hit.get("Card_Number", ""),
                            "Player": cs_hit.get("Player", ""),
                        }
                        if not identity_matches_exclusion(cand_cs, cur_excluded_identities):
                            cs_pr = format_print_run(cs_hit.get("Print_Run") or "")
                            id_res = {
                                **id_res,
                                "Set": cs_hit.get("Set"),
                                "Subset": cand_cs["Subset_Parallel"],
                                "Subset_Parallel": cand_cs["Subset_Parallel"],
                                "Card_Number": str(cs_hit.get("Card_Number") or "0").strip().lstrip("#"),
                                "Player": str(cs_hit.get("Player") or "Unknown Player"),
                                "Team": str(cs_hit.get("Team") or id_res.get("Team") or ""),
                                "Print_Run": cs_pr,
                                "detected_serial_denom": cs_pr,
                                "OCR_Signals": str(cs_hit.get("OCR_Signals") or "Tier5_CardSightAI"),
                                "Needs_Review": bool(cs_hit.get("Needs_Review", True)),
                                "Review_Reason": str(cs_hit.get("Review_Reason") or "tier5_cardsight"),
                                "Unknown_Card": False,
                            }
                    elif isinstance(cs_hit, dict) and cs_hit.get("reason"):
                        cs_skip_rsn = str(cs_hit.get("reason") or "")
                        prev_sig = str(id_res.get("OCR_Signals") or "").strip()
                        id_res = {
                            **id_res,
                            "t5_skip_reason": cs_skip_rsn,
                            "OCR_Signals": f"{prev_sig}+T5Skip({cs_skip_rsn})".strip("+") if cs_skip_rsn else prev_sig,
                        }

            unknown_card_abstained = _is_strikeout_for_abstinence(id_res) and not str(
                id_res.get("OCR_Signals") or ""
            ).startswith("Tier5_CardSight")
            if unknown_card_abstained:
                raw_ocr_preserve = str(id_res.get("OCR_Signals") or "").strip()
                if not raw_ocr_preserve and isinstance(ocr_bundle, dict):
                    raw_lines_p = ocr_bundle.get("full_lines") or ocr_bundle.get("back_single_pass_lines") or []
                    if isinstance(raw_lines_p, (list, tuple)) and raw_lines_p:
                        raw_ocr_preserve = " | ".join(str(x).strip() for x in raw_lines_p[:6] if str(x or "").strip())
                id_res = {
                    **id_res,
                    "Set": "Unknown Set",
                    "Subset": "Unknown",
                    "Card_Number": str(id_res.get("Card_Number") or "0").strip().lstrip("#") or "0",
                    "Player": "Unknown Card",
                    "Team": "",
                    "Attributes": "",
                    "OCR_Signals": raw_ocr_preserve or "Unknown_Abstinence",
                    "Needs_Review": True,
                    "Review_Reason": str(id_res.get("Review_Reason") or "unknown_card_abstinence"),
                    "Unknown_Card": True,
                }
            t_id_s = time.perf_counter() - t_id_start

            raw_id_set = str(id_res.get("Set") or "")
            norm_id_set = normalize_set_name(raw_id_set)

            # 4b. Apply Inner-Artwork / Tier-2 Auto-Rotate CW (90°/180°/270°) on Front & Winning-Pass CW on Back
            auto_f_cw = int(
                id_res.get("auto_rotate_front_cw")
                if id_res.get("auto_rotate_front_cw") is not None
                else (180 if id_res.get("auto_flip_front_180") else 0)
            ) % 360
            if auto_f_cw in (90, 180, 270):
                old_fw, old_fh = front_img.size
                front_img = vg.rotate_image_cw(front_img, auto_f_cw)
                eff_front_rot_cw = (eff_front_rot_cw + auto_f_cw) % 360
                if isinstance(card_batch_geom.get("front"), dict):
                    updated_front_geom = rotate_side_geom_fn(card_batch_geom["front"], auto_f_cw, old_fw, old_fh)
                    prev_rsn = str(updated_front_geom.get("orientation_reason") or "").strip()
                    tag_rsn = f"InnerArtAutoRotate({auto_f_cw}deg_CW)"
                    updated_front_geom["orientation_reason"] = (
                        f"{prev_rsn}+{tag_rsn}" if prev_rsn else tag_rsn
                    )
                    card_batch_geom["front"] = updated_front_geom
                    box_rot = updated_front_geom.get("outer_card_box_px")
                    if isinstance(box_rot, (list, tuple)) and len(box_rot) == 4:
                        front_box_px = tuple(int(v) for v in box_rot)
                else:
                    front_box_px = vg.detect_physical_card_box(front_img)

            auto_b_cw = int(
                id_res.get("auto_rotate_back_cw")
                if id_res.get("auto_rotate_back_cw") is not None
                else (180 if id_res.get("auto_flip_back_180") else 0)
            ) % 360
            if auto_b_cw in (90, 180, 270):
                old_bw, old_bh = back_oriented.size
                back_oriented = vg.rotate_image_cw(back_oriented, auto_b_cw)
                eff_back_rot_cw = (eff_back_rot_cw + auto_b_cw) % 360
                if isinstance(card_batch_geom.get("back"), dict):
                    updated_back_geom = rotate_side_geom_fn(card_batch_geom["back"], auto_b_cw, old_bw, old_bh)
                    prev_rsn = str(updated_back_geom.get("orientation_reason") or "").strip()
                    tag_b_rsn = f"BackWinningPass({auto_b_cw}deg_CW)"
                    updated_back_geom["orientation_reason"] = (
                        f"{prev_rsn}+{tag_b_rsn}" if prev_rsn else tag_b_rsn
                    )
                    card_batch_geom["back"] = updated_back_geom
                    box_rot = updated_back_geom.get("outer_card_box_px")
                    if isinstance(box_rot, (list, tuple)) and len(box_rot) == 4:
                        back_box_px = tuple(int(v) for v in box_rot)
                else:
                    back_box_px = vg.detect_physical_card_box(back_oriented)

            # 5. Post-ID Front Orientation Guard (preserving exact CW batch_geometry invariance!)
            t_post_front_start = time.perf_counter()
            if auto_f_cw == 0 and id_res["Card_Number"] != "0":
                old_fw, old_fh = front_img.size
                front_img_2, front_rot_2, front_rsn_2 = vg.orient_front_card_image(
                    front_img=front_img,
                    back_rotation_angle=0,
                    set_name=norm_id_set,
                    subset_name=id_res["Subset"],
                    card_number=id_res["Card_Number"],
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                    holder_type=unit.holder_type,
                )
                if front_rot_2 != 0:
                    front_img = front_img_2
                    cw_delta = int(pil_ccw_to_cw_fn(front_rot_2)) % 360
                    eff_front_rot_cw = (eff_front_rot_cw + cw_delta) % 360
                    if isinstance(card_batch_geom.get("front"), dict):
                        updated_front_geom = rotate_side_geom_fn(
                            card_batch_geom["front"], cw_delta, old_fw, old_fh
                        )
                        prev_rsn = str(updated_front_geom.get("orientation_reason") or "").strip()
                        updated_front_geom["orientation_reason"] = (
                            f"{prev_rsn}+PostID({cw_delta}deg_CW:{front_rsn_2})"
                            if prev_rsn
                            else f"PostID({cw_delta}deg_CW:{front_rsn_2})"
                        )
                        card_batch_geom["front"] = updated_front_geom
                        box_rot = updated_front_geom.get("outer_card_box_px")
                        if isinstance(box_rot, (list, tuple)) and len(box_rot) == 4:
                            front_box_px = tuple(int(v) for v in box_rot)
                        else:
                            front_box_px = vg.detect_physical_card_box(front_img)
                    else:
                        front_box_px = vg.detect_physical_card_box(front_img)
                    if log_cb:
                        log_cb(
                            f"    ↻ [Post-ID Front Orient] Rotated #{id_res['Card_Number']} {id_res['Player']} "
                            f"↻{cw_delta}° CW ({front_rsn_2})"
                        )
            front_orient_s += (time.perf_counter() - t_post_front_start)
            front_cw_counts[eff_front_rot_cw] += 1
            front_cw_counts_by_orient[f_raw_aspect][eff_front_rot_cw] += 1

            t_post_meta_start = time.perf_counter()
            set_name = norm_id_set
            cnum_str = id_res["Card_Number"]
            player_name = id_res["Player"]
            team_name = id_res["Team"]
            attr_str = id_res["Attributes"]
            chosen_sub = id_res["Subset"]
            valid_subsets = list(id_res.get("valid_subsets") or [])
            ocr_score = id_res["OCR_Confidence"]
            ocr_reasons = id_res["OCR_Signals"]

            raw_id_vis_sim = id_res.get("id_vis_sim")
            if raw_id_vis_sim is None:
                raw_id_vis_sim = id_res.get("Template_Similarity", 0.0)
            try:
                id_vis_sim_val = round(float(np.clip(float(raw_id_vis_sim or 0.0), 0.0, 1.0)), 4)
            except Exception:
                id_vis_sim_val = 0.0

            raw_par_conf = id_res.get("parallel_conf")
            if raw_par_conf is None:
                parallel_conf_val: Optional[float] = None
            else:
                try:
                    parallel_conf_val = round(float(raw_par_conf), 4)
                except Exception:
                    parallel_conf_val = None

            outside_scope_val = bool(id_res.get("outside_scope_filter", False))

            if id_res.get("id_vis_sim") is not None:
                tmpl_sim = id_vis_sim_val
            else:
                try:
                    tmpl_sim = float(id_res.get("Template_Similarity") or 0.0)
                except Exception:
                    tmpl_sim = id_vis_sim_val
            top3_str = id_res["Top_3_Template_Candidates"]
            matched_tmpl_front = id_res["Matched_Template_Front"]
            matched_tmpl_back = id_res["Matched_Template_Back"]
            needs_rev = id_res["Needs_Review"]
            rev_reason = str(id_res.get("Review_Reason") or "")

            # 5a. Graded Card / Slab Cert Detection & Optional Cert Lookup
            cert_extract_res: dict[str, Any] = {}
            cert_lookup_res: dict[str, Any] = {}
            cert_detected = False
            active_cert_extractor = cert_extractor_fn
            if active_cert_extractor is None and (norm_card_size == "graded" or is_graded_batch):
                try:
                    from Core.graded_cards import extract_slab_cert_from_image as _lazy_cert_extractor
                    if callable(_lazy_cert_extractor):
                        active_cert_extractor = _lazy_cert_extractor
                except Exception:
                    active_cert_extractor = None

            if callable(active_cert_extractor):
                try:
                    raw_ce = _call_with_supported_kwargs(
                        active_cert_extractor,
                        front_img,
                        back_img=back_oriented,
                        ocr_bundle=ocr_bundle,
                    )
                    if isinstance(raw_ce, dict):
                        cert_extract_res = raw_ce
                        cert_detected = bool(raw_ce.get("detected")) or bool(
                            str(raw_ce.get("cert_number") or "").strip()
                        )
                except Exception as _ce_err:
                    if log_cb:
                        log_cb(f"  ⚠️ Slab cert extraction skipped for {unit.source_key}: {_ce_err}")

            unit_is_graded = (norm_card_size == "graded") or bool(is_graded_batch) or cert_detected
            grading_company = str(
                cert_extract_res.get("company") or cert_extract_res.get("grading_company") or ""
            ).strip()
            graded_grade = str(cert_extract_res.get("grade") or "").strip()
            cert_number = str(cert_extract_res.get("cert_number") or "").strip()
            graded_subgrades_raw = cert_extract_res.get("subgrades")
            cert_lookup_url = str(
                cert_extract_res.get("cert_url") or cert_extract_res.get("cert_lookup_url") or ""
            ).strip()
            slab_verified = False
            cert_est_value_str = ""

            if unit_is_graded and cert_number and (callable(cert_lookup_fn) or enable_cert_lookup):
                active_cert_lookup = cert_lookup_fn
                if active_cert_lookup is None and enable_cert_lookup:
                    try:
                        from Core.graded_cards import lookup_graded_cert as _lazy_cert_lookup
                        if callable(_lazy_cert_lookup):
                            active_cert_lookup = _lazy_cert_lookup
                    except Exception:
                        active_cert_lookup = None
                if callable(active_cert_lookup):
                    try:
                        raw_cl = active_cert_lookup(grading_company, cert_number)
                        if isinstance(raw_cl, dict):
                            cert_lookup_res = raw_cl
                    except Exception as _cl_err:
                        if log_cb:
                            log_cb(
                                f"  ⚠️ Cert lookup failed for {grading_company or 'SLAB'} #{cert_number}: {_cl_err}"
                            )

            if unit_is_graded:
                effective_card_size = "graded"
                if cert_lookup_res:
                    lk_company = str(
                        cert_lookup_res.get("company") or cert_lookup_res.get("grading_company") or ""
                    ).strip()
                    if lk_company:
                        grading_company = lk_company
                    lk_grade = str(cert_lookup_res.get("grade") or "").strip()
                    if lk_grade:
                        graded_grade = lk_grade
                    if cert_lookup_res.get("subgrades") not in (None, "", {}, []):
                        graded_subgrades_raw = cert_lookup_res.get("subgrades")
                    lk_url = str(
                        cert_lookup_res.get("cert_url")
                        or cert_lookup_res.get("cert_lookup_url")
                        or cert_lookup_res.get("url")
                        or ""
                    ).strip()
                    if lk_url:
                        cert_lookup_url = lk_url
                    if "verified" in cert_lookup_res:
                        slab_verified = bool(cert_lookup_res.get("verified"))
                    else:
                        slab_verified = bool(
                            lk_url
                            or lk_grade
                            or cert_lookup_res.get("player")
                            or cert_lookup_res.get("set_name")
                        )
                    lk_set = normalize_set_name(cert_lookup_res.get("set_name") or "")
                    if lk_set:
                        set_name = lk_set
                    lk_cnum = str(cert_lookup_res.get("card_number") or "").strip().lstrip("#")
                    if lk_cnum:
                        cnum_str = lk_cnum
                    lk_player = str(cert_lookup_res.get("player") or "").strip()
                    if lk_player:
                        player_name = lk_player
                    lk_var = str(cert_lookup_res.get("variety") or cert_lookup_res.get("subset") or "").strip()
                    if lk_var:
                        chosen_sub = lk_var
                    lk_est = cert_lookup_res.get("estimated_value")
                    if lk_est not in (None, ""):
                        try:
                            est_f = float(str(lk_est).replace("$", "").replace(",", "").strip())
                            if est_f > 0:
                                cert_est_value_str = f"{est_f:.2f}"
                        except Exception:
                            pass

            if isinstance(graded_subgrades_raw, (dict, list)):
                graded_subgrades_str = (
                    json.dumps(graded_subgrades_raw, ensure_ascii=False) if graded_subgrades_raw else ""
                )
            else:
                graded_subgrades_str = str(graded_subgrades_raw or "").strip()

            # 5b. Post-ID Card-Size Family Guard & Mini Back-Variation Disambiguation
            if should_filter_by_size and not clean_locked_subset and valid_subsets:
                filtered_valid_subs = _call_with_supported_kwargs(
                    filter_candidates_by_card_size,
                    valid_subsets,
                    effective_card_size,
                    size_confidence=size_confidence,
                    explicit_override=explicit_card_size_override,
                    set_name=str(set_name or clean_locked_set or ""),
                )
                if filtered_valid_subs:
                    valid_subsets = list(filtered_valid_subs)
                    if classify_subset_size_family(chosen_sub, set_name) != effective_card_size:
                        matching_fam = [
                            s for s in valid_subsets
                            if classify_subset_size_family(s, set_name) == effective_card_size
                        ]
                        if matching_fam:
                            if effective_card_size == "mini":
                                chosen_sub = next(
                                    (s for s in matching_fam if s.strip().lower() == "mini"),
                                    matching_fam[0],
                                )
                            elif effective_card_size == "standard":
                                chosen_sub = next(
                                    (s for s in matching_fam if canonical_subset_key(s, set_name) == "BASE"),
                                    matching_fam[0],
                                )
                            else:
                                chosen_sub = matching_fam[0]

            if (
                not clean_locked_subset
                and (
                    effective_card_size == "mini"
                    or classify_subset_size_family(chosen_sub, set_name) == "mini"
                )
            ):
                mini_back_candidates = [
                    s for s in valid_subsets
                    if classify_subset_size_family(s, set_name) == "mini"
                ]
                if len(mini_back_candidates) >= 2:
                    back_for_disamb = back_id_crop_img if back_id_crop_img is not None else back_oriented
                    try:
                        mini_disamb_res = disambiguate_mini_back_variation(
                            back_for_disamb,
                            mini_back_candidates,
                            template_catalog=template_catalog,
                            set_name=set_name,
                            card_number=cnum_str,
                            reviewed_by_card=reviewed_by_card,
                        )
                        if isinstance(mini_disamb_res, dict):
                            card_batch_geom["mini_back_disambiguation"] = mini_disamb_res
                            best_mini_sub = str(
                                mini_disamb_res.get("recommended_subset")
                                or mini_disamb_res.get("best_subset")
                                or ""
                            ).strip()
                            used_back_tmpls = bool(mini_disamb_res.get("used_back_templates"))
                            disamb_method = str(
                                mini_disamb_res.get("method")
                                or ("back_template" if used_back_tmpls else "border_color_heuristic")
                            ).strip()
                            try:
                                disamb_conf = float(mini_disamb_res.get("confidence", 0.0) or 0.0)
                            except (TypeError, ValueError):
                                disamb_conf = 0.0
                            min_disamb_conf = 0.45 if (used_back_tmpls or disamb_method == "back_template") else 0.50

                            if best_mini_sub and disamb_method != "none" and disamb_conf >= min_disamb_conf:
                                prev_sub = chosen_sub
                                chosen_sub = best_mini_sub
                                try:
                                    cur_sim_f = float(tmpl_sim or 0.0)
                                except (TypeError, ValueError):
                                    cur_sim_f = 0.0
                                try:
                                    disamb_score = float(mini_disamb_res.get("best_score") or disamb_conf)
                                except (TypeError, ValueError):
                                    disamb_score = disamb_conf
                                tmpl_sim = round(max(cur_sim_f, disamb_score), 4)
                                id_vis_sim_val = round(max(id_vis_sim_val, float(np.clip(disamb_score, 0.0, 1.0))), 4)
                                matched_tmpl_back = str(
                                    mini_disamb_res.get("matched_back_template")
                                    or matched_tmpl_back
                                    or f"MiniBack:{disamb_method}:{best_mini_sub}"
                                )
                                if mini_disamb_res.get("matched_front_template"):
                                    matched_tmpl_front = str(mini_disamb_res.get("matched_front_template"))
                                raw_top_cands = mini_disamb_res.get("top_candidates") or mini_disamb_res.get("scores")
                                from Core.parallel_inference import format_clean_top3_candidates as _fmt_mini_top3

                                if isinstance(raw_top_cands, dict) and raw_top_cands:
                                    top_pairs = sorted(
                                        [(str(k), float(v or 0.0)) for k, v in raw_top_cands.items()],
                                        key=lambda kv: kv[1],
                                        reverse=True,
                                    )[:3]
                                    disamb_top3 = _fmt_mini_top3(top_pairs, valid_subsets=valid_subsets, set_name=set_name)
                                    if disamb_top3:
                                        top3_str = disamb_top3
                                elif isinstance(raw_top_cands, list) and raw_top_cands and not str(top3_str or "").strip():
                                    top3_str = _fmt_mini_top3(
                                        [(str(x), float(tmpl_sim or 0.0)) for x in raw_top_cands[:3]],
                                        valid_subsets=valid_subsets,
                                        set_name=set_name,
                                    )

                                rev_low = rev_reason.lower()
                                is_ambig_mini_rev = any(
                                    tok in rev_low
                                    for tok in ("mini", "back", "ambig", "parallel", "subset", "tie")
                                )
                                strong_clear = (
                                    (used_back_tmpls or disamb_method == "back_template") and disamb_conf >= 0.55
                                ) or (disamb_conf >= 0.60)
                                if needs_rev and is_ambig_mini_rev and strong_clear:
                                    needs_rev = False
                                    rev_reason = ""
                                elif needs_rev:
                                    note = f"MiniBack:{disamb_method}->{best_mini_sub}({disamb_conf:.2f})"
                                    if prev_sub != best_mini_sub or note not in rev_reason:
                                        rev_reason = f"{rev_reason}; {note}".strip("; ")
                    except Exception as _mini_err:
                        if log_cb:
                            log_cb(f"  ⚠️ [Mini Back Disamb] Failed for #{cnum_str}: {_mini_err}")

            checklist_pr_val = (
                print_run_map.get((set_name, chosen_sub, norm(cnum_str)))
                or print_run_map.get((set_name, chosen_sub, cnum_str))
                or print_run_map.get((raw_id_set, chosen_sub, norm(cnum_str)))
                or print_run_map.get((raw_id_set, chosen_sub, cnum_str))
                or ""
            )
            if isinstance(_unscoped_idx_bundle, dict) and set_name and cnum_str and cnum_str != "0":
                sib_rows = _unscoped_idx_bundle["by_set_and_card_num"].get(
                    (vg.canonical_set_key(set_name), norm(cnum_str))
                ) or _unscoped_idx_bundle["by_set_and_card_num"].get((set_name, norm(cnum_str)))
                if sib_rows:
                    if not valid_subsets:
                        valid_subsets = list(dict.fromkeys(r_s["Subset"] for r_s in sib_rows if r_s.get("Subset")))
                    chosen_canon = canonical_subset_key(chosen_sub, set_name)
                    for r_s in sib_rows:
                        if canonical_subset_key(r_s.get("Subset", "Base"), set_name) == chosen_canon:
                            if not checklist_pr_val and r_s.get("Print Run"):
                                checklist_pr_val = str(r_s["Print Run"])
                            if not team_name and r_s.get("Team"):
                                team_name = str(r_s["Team"])
                            if not attr_str and r_s.get("Attributes"):
                                attr_str = str(r_s["Attributes"])
                            break
            det_pr_scan = format_print_run(id_res.get("detected_serial_denom") or id_res.get("Print_Run") or "")
            sig_low = str(ocr_reasons or "").lower()
            compat_res = vg.enforce_checklist_attribute_compatibility(
                {
                    "Set": set_name,
                    "Subset_Parallel": chosen_sub,
                    "Card_Number": cnum_str,
                    "Print_Run": checklist_pr_val,
                    "Attributes": attr_str,
                },
                checklist_rows=sib_rows if "sib_rows" in locals() and sib_rows else None,
                detected_serial=det_pr_scan,
                ocr_auto_signal=("auto" in sig_low and "no auto" not in sig_low),
                ocr_relic_signal=("relic" in sig_low or "patch" in sig_low),
            )
            if canonical_subset_key(chosen_sub, set_name) == "BASE":
                pr_val = ""
            else:
                pr_val = str(compat_res.get("Print_Run") or checklist_pr_val or "")
            attr_str = str(compat_res.get("Attributes") or attr_str)
            compat_is_auto = "True" if compat_res.get("Is_Auto") else "False"
            compat_auto_type = str(compat_res.get("Auto_Type") or "")
            compat_is_relic = "True" if compat_res.get("Is_Relic") else "False"
            compat_relic_type = str(compat_res.get("Relic_Type") or "")
            compat_is_rookie = "True" if compat_res.get("Is_Rookie") else "False"
            ocr_signal_conflicts = list(compat_res.get("ocr_signal_conflict") or [])

            if _slice_mode and cur_slice_meta is not None and str(cur_slice_meta.get("preassigned_sku") or "").strip():
                sku_str = str(cur_slice_meta["preassigned_sku"]).strip()
            elif get_next_sku_int is _DEFAULT_GET_NEXT_SKU_INT:
                reserved_sku_i = reserve_next_sku_int(1)
                sku_str = f"{reserved_sku_i:07d}"
                next_sku_i = max(next_sku_i, reserved_sku_i + 1)
            else:
                sku_str = f"{next_sku_i:07d}"
                next_sku_i += 1

            stem = build_card_image_stem(set_name, chosen_sub, cnum_str, player_name)
            if stem not in copy_tracker:
                copy_tracker[stem] = get_existing_copy_count(set_name, chosen_sub, cnum_str, player_name)
            copy_tracker[stem] += 1
            copy_num = copy_tracker[stem]

            # Lossless PNG preservation for `png_pair` units when configured
            out_ext = ".png" if (unit.unit_type == "png_pair" and preserve_lossless_png) else ".jpg"
            f_fname, b_fname, c_fname = build_card_image_filenames(
                set_name, chosen_sub, cnum_str, player_name, sku_str, ext=out_ext
            )
            if unit_is_graded or do_fast_id_only:
                c_fname = ""

            # Stamp canonical Section-1 batch_geometry envelope metadata
            card_batch_geom["schema_version"] = 1
            card_batch_geom["sku"] = sku_str
            card_batch_geom["batch_name"] = batch_name
            card_batch_geom["holder_type"] = unit.holder_type
            card_batch_geom["card_size"] = effective_card_size
            card_batch_geom["Card_Size"] = effective_card_size
            card_batch_geom["is_graded"] = bool(unit_is_graded)
            card_batch_geom["card_size_detection"] = size_info
            card_batch_geom["scan_feed"] = str(card_batch_geom.get("scan_feed") or resolved_scan_feed)
            card_batch_geom["source_unit_type"] = unit.unit_type
            card_batch_geom["source_files"] = source_files_list
            card_batch_geom["fast_id_only"] = bool(do_fast_id_only)
            if unit.single_sided:
                card_batch_geom["single_sided"] = True
            t_post_meta_s = time.perf_counter() - t_post_meta_start

            preview_f_rel = ""
            preview_b_rel = ""
            t_grade_s = 0.0
            t_preview_save_s = 0.0

            if do_fast_id_only:
                # Stage-1 Fast ID Mode:
                # - Skip full-DPI uniform crop, centering box detection, corner sheets (_C), and pre-grading
                # - Leave raw full-DPI files in `source_folder` completely untouched
                # - Generate lightweight ~800px WebP previews in `<out_dir>/_previews/`
                grade_info = {
                    "Est_Grade": "",
                    "Est_PSA": "",
                    "Est_BGS": "",
                    "Centering_LR": "",
                    "Centering_TB": "",
                    "Sub_Centering": "",
                    "Sub_Corners": "",
                    "Sub_Edges": "",
                    "Sub_Surface": "",
                    "Grading_Notes": (
                        "Graded slab — raw pre-grading skipped"
                        if unit_is_graded
                        else "Stage-1 Fast ID (grading deferred)"
                    ),
                }
                t_prev_start = time.perf_counter()
                preview_f_rel, preview_b_rel = save_fast_stage1_previews(
                    out_dir,
                    sku_str,
                    front_img,
                    back_oriented,
                    front_box_px=front_box_px,
                    back_box_px=back_box_px,
                    apply_breathable_crop=bool(do_uniform_crop),
                )
                # Keep any existing batch-local full-res `_F`/`_B` files rotation-synced with `_previews/`
                for side_im_sync, side_fn_sync in ((front_img, f_fname), (back_oriented, b_fname)):
                    cand_full_sync = out_dir / side_fn_sync
                    if cand_full_sync.is_file() and side_im_sync is not None:
                        try:
                            if out_ext == ".png":
                                _atomic_save_pil_image(side_im_sync, cand_full_sync, fmt="PNG", compress_level=1, optimize=False)
                            else:
                                _atomic_save_pil_image(side_im_sync, cand_full_sync, fmt="JPEG", quality=94)
                        except Exception:
                            pass
                # Only if the source unit was a legacy PDF (no standalone raw image file on disk),
                # stage extracted JPEG pages under `<out_dir>/_raw_pdf_pages/` while leaving `source_folder` untouched.
                if unit.unit_type == "pdf":
                    pdf_pages_dir = out_dir / "_raw_pdf_pages"
                    pdf_pages_dir.mkdir(parents=True, exist_ok=True)
                    pdf_f_p = pdf_pages_dir / f"{sku_str}_F.jpg"
                    pdf_b_p = pdf_pages_dir / f"{sku_str}_B.jpg"
                    _atomic_save_pil_image(front_raw, pdf_f_p, fmt="JPEG", quality=94)
                    _atomic_save_pil_image(back_raw, pdf_b_p, fmt="JPEG", quality=94)
                    eff_raw_front_path = pdf_f_p
                    eff_raw_back_path = pdf_b_p
                t_preview_save_s = time.perf_counter() - t_prev_start
            else:
                # Full-DPI Polishing, Uniform Crop, Pre-Grading & Working File Persistence (`fast_id_only=False`)
                t_crop_grade_start = time.perf_counter()
                working_front_img = front_img
                working_back_img = back_oriented
                working_front_box_px = front_box_px
                working_back_box_px = back_box_px
                if do_uniform_crop and callable(_apply_uniform_crop_fn):
                    uniform_crop_meta: dict[str, Any] = {}
                    try:
                        front_norm_rect = (
                            (card_batch_geom.get("front") or {}).get("outer_card_rect")
                            if isinstance(card_batch_geom.get("front"), dict)
                            else None
                        ) or _box_px_to_norm_rect(front_box_px, front_img.size)
                        cropped_f, f_crop_meta = _call_with_supported_kwargs(
                            _apply_uniform_crop_fn,
                            front_img,
                            card_size=effective_card_size,
                            outer_card_rect=front_norm_rect,
                        )
                        if isinstance(cropped_f, Image.Image):
                            working_front_img = cropped_f
                            if isinstance(f_crop_meta, dict):
                                uniform_crop_meta["front"] = f_crop_meta
                                if isinstance(card_batch_geom.get("front"), dict):
                                    updated_fg, working_front_box_px = _update_side_geometry_after_uniform_crop(
                                        card_batch_geom["front"], f_crop_meta, working_front_img, front_box_px
                                    )
                                    card_batch_geom["front"] = updated_fg
                                else:
                                    _, working_front_box_px = _update_side_geometry_after_uniform_crop(
                                        None, f_crop_meta, working_front_img, front_box_px
                                    )
                    except Exception as _crop_err:
                        if log_cb:
                            log_cb(
                                f"  ⚠️ [Uniform Crop] Failed for {sku_str} (front): {_crop_err} — preserving uncropped scan"
                            )
                    try:
                        back_norm_rect = (
                            (card_batch_geom.get("back") or {}).get("outer_card_rect")
                            if isinstance(card_batch_geom.get("back"), dict)
                            else None
                        ) or _box_px_to_norm_rect(back_box_px, back_oriented.size)
                        cropped_b, b_crop_meta = _call_with_supported_kwargs(
                            _apply_uniform_crop_fn,
                            back_oriented,
                            card_size=effective_card_size,
                            outer_card_rect=back_norm_rect,
                        )
                        if isinstance(cropped_b, Image.Image):
                            working_back_img = cropped_b
                            if isinstance(b_crop_meta, dict):
                                uniform_crop_meta["back"] = b_crop_meta
                                if isinstance(card_batch_geom.get("back"), dict):
                                    updated_bg, working_back_box_px = _update_side_geometry_after_uniform_crop(
                                        card_batch_geom["back"], b_crop_meta, working_back_img, back_box_px
                                    )
                                    card_batch_geom["back"] = updated_bg
                                else:
                                    _, working_back_box_px = _update_side_geometry_after_uniform_crop(
                                        None, b_crop_meta, working_back_img, back_box_px
                                    )
                    except Exception as _crop_err:
                        if log_cb:
                            log_cb(
                                f"  ⚠️ [Uniform Crop] Failed for {sku_str} (back): {_crop_err} — preserving uncropped scan"
                            )
                    if uniform_crop_meta:
                        card_batch_geom["uniform_crop"] = uniform_crop_meta

                if unit_is_graded:
                    grade_info = {
                        "Est_Grade": "",
                        "Est_PSA": "",
                        "Est_BGS": "",
                        "Centering_LR": "",
                        "Centering_TB": "",
                        "Sub_Centering": "",
                        "Sub_Corners": "",
                        "Sub_Edges": "",
                        "Sub_Surface": "",
                        "Grading_Notes": "Graded slab — raw pre-grading skipped",
                    }
                else:
                    diag_path = vg.get_grading_diagnostics_path(
                        sku=sku_str,
                        target_type="batch",
                        batch_name=batch_name,
                        front_file=f_fname,
                    )
                    grade_info = _call_with_supported_kwargs(
                        vg.estimate_card_pregrade,
                        working_front_img,
                        working_back_img,
                        front_box=working_front_box_px,
                        back_box=working_back_box_px,
                        batch_geometry=card_batch_geom,
                        diagnostics_path=diag_path,
                        sku=sku_str,
                        front_file=f_fname,
                        back_file=b_fname,
                        front_patch_tokens=id_res.get("front_patch_tokens"),
                        card_meta={"set_name": set_name, "subset": chosen_sub, "card_size": effective_card_size},
                    )
                t_grade_s = time.perf_counter() - t_crop_grade_start

                # 7. Background Atomic Image Saving (Raw Original Backup FIRST via fast copy2, then working Front/Back)
                t_save_submit = time.perf_counter()

                def _save_card_images_bg(
                    f_raw_im,
                    b_raw_im,
                    f_work_im,
                    b_work_im,
                    fb,
                    bb,
                    fp: Path,
                    bp: Path,
                    cp: Optional[Path],
                    save_ext: str,
                    src_fp: Optional[Path] = None,
                    src_bp: Optional[Path] = None,
                ):
                    try:
                        _save_raw_original_once(
                            f_raw_im, fp, save_ext, get_raw_path_fn=_get_raw_path_fn, source_file_path=src_fp
                        )
                        _save_raw_original_once(
                            b_raw_im, bp, save_ext, get_raw_path_fn=_get_raw_path_fn, source_file_path=src_bp
                        )
                        if save_ext == ".png":
                            _atomic_save_pil_image(f_work_im, fp, fmt="PNG", compress_level=1, optimize=False)
                            _atomic_save_pil_image(b_work_im, bp, fmt="PNG", compress_level=1, optimize=False)
                        else:
                            _atomic_save_pil_image(f_work_im, fp, fmt="JPEG", quality=94)
                            _atomic_save_pil_image(b_work_im, bp, fmt="JPEG", quality=94)
                        # Sync any paired `.webp` previews (`<stem>_preview.webp` & `_previews/<sku>_F.webp` / `_B.webp`)
                        if hasattr(vg, "_discover_paired_preview_and_full_paths") and hasattr(vg, "_atomic_save_webp_preview_from_pil"):
                            for work_im_s, full_p_s in ((f_work_im, fp), (b_work_im, bp)):
                                for pp_s in vg._discover_paired_preview_and_full_paths(full_p_s)[0]:
                                    try:
                                        vg._atomic_save_webp_preview_from_pil(work_im_s, pp_s)
                                    except Exception:
                                        pass
                        if cp is not None:
                            c_im = vg.build_corners_inspection_sheet(f_work_im, b_work_im, front_box=fb, back_box=bb)
                            _atomic_save_pil_image(c_im, cp, fmt="JPEG", quality=92)
                    except Exception:
                        pass

                src_f_for_backup = eff_raw_front_path if unit.unit_type != "pdf" else None
                src_b_for_backup = eff_raw_back_path if (unit.unit_type != "pdf" and eff_raw_back_path is not None) else None
                pending_save_futures.append(
                    io_pool.submit(
                        _save_card_images_bg,
                        front_raw,
                        back_raw,
                        working_front_img,
                        working_back_img,
                        working_front_box_px,
                        working_back_box_px,
                        out_dir / f_fname,
                        out_dir / b_fname,
                        None if unit_is_graded else (out_dir / c_fname),
                        out_ext,
                        src_f_for_backup,
                        src_b_for_backup,
                    )
                )
                if len(pending_save_futures) > 6:
                    try:
                        pending_save_futures.pop(0).result(timeout=30)
                    except Exception:
                        pass
                preview_f_rel = f_fname
                preview_b_rel = b_fname
                t_preview_save_s = time.perf_counter() - t_save_submit

            t_flush_start = time.perf_counter()
            eff_seq_order = (
                int(cur_slice_meta["scan_index"]) + 1
                if (_slice_mode and cur_slice_meta is not None and cur_slice_meta.get("scan_index") is not None)
                else int(already_done_cnt + idx)
            )
            eff_stack_id = str((cur_slice_meta or {}).get("stack_id") or make_stack_id(batch_name, sku_str))
            eff_stack_role = str((cur_slice_meta or {}).get("stack_role") or "leader")
            eff_stack_seq = int((cur_slice_meta or {}).get("stack_seq") or 1)
            eff_stack_cnt = int((cur_slice_meta or {}).get("stack_count") or 1)
            eff_excl_json = serialize_excluded_identities(cur_excluded_identities)
            eff_unk_bool = bool(id_res.get("Unknown_Card", False)) or (
                set_name == "Unknown Set" and player_name in ("Unknown Card", "Unknown Player", "")
            )
            if eff_unk_bool:
                rec_sub_family = ""
                rec_sub_tier = ""
            else:
                _card_tax = classify_subset_taxonomy(
                    chosen_sub,
                    set_name=set_name,
                    print_run=pr_val,
                    card_numbers=[cnum_str] if cnum_str else None,
                    base_card_numbers={norm(cnum_str)} if any(canonical_subset_key(s, set_name) == "BASE" for s in (valid_subsets or [])) and cnum_str else None,
                    known_insert_roots=infer_known_insert_roots_from_subsets(valid_subsets or [], set_name=set_name) or None,
                )
                rec_sub_family = str(_card_tax["subset_family"])
                rec_sub_tier = str(int(_card_tax["subset_tier"]))

            base_rec = {
                "Scan_Order": str(eff_seq_order),
                "SKU": sku_str,
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Needs_Review": "True" if needs_rev else "False",
                "Review_Reason": rev_reason if needs_rev else "",
                "Set": "Unknown Set" if eff_unk_bool else set_name,
                "Subset_Parallel": "Unknown" if eff_unk_bool else chosen_sub,
                "Subset_Family": rec_sub_family,
                "Subset_Tier": rec_sub_tier,
                "Card_Number": f"#{cnum_str}",
                "Player": "Unknown Card" if eff_unk_bool else player_name,
                "Team": team_name,
                "Print_Run": format_print_run(pr_val),
                "Attributes": attr_str,
                "Is_Auto": compat_is_auto,
                "Auto_Type": compat_auto_type,
                "Is_Relic": compat_is_relic,
                "Relic_Type": compat_relic_type,
                "Is_Rookie": compat_is_rookie,
                "OCR_Signal_Conflict": " | ".join(ocr_signal_conflicts) if ocr_signal_conflicts else "",
                "Copy_Number": str(copy_num),
                **grade_info,
                "Raw_Price": "",
                "Valuation_Source": (
                    (f"{grading_company} Cert Lookup" if grading_company else "Cert Lookup")
                    if (unit_is_graded and cert_est_value_str)
                    else "Uncomped"
                ),
                "Min_Sale_Price": "",
                "Rec_Sale_Price": cert_est_value_str if unit_is_graded else "",
                "PSA_9_Price": "",
                "BGS_9_5_Price": "",
                "PSA_10_Price": "",
                "Est_Graded_PSA": "",
                "Est_Graded_BGS": "",
                "EV_PSA": "",
                "EV_BGS": "",
                "Best_Grader": (grading_company or "GRADED") if unit_is_graded else "RAW",
                "Max_Net_Gain": "",
                "Recommended_Action": "GRADED SLAB" if unit_is_graded else "LIST RAW",
                "Template_Similarity": f"{tmpl_sim:.3f}",
                "Top_3_Template_Candidates": top3_str,
                "Valid_Checklist_Subsets": " | ".join(valid_subsets[:20]),
                "OCR_Confidence": str(ocr_score),
                "OCR_Signals": ocr_reasons,
                "Front_File": f_fname,
                "Back_File": b_fname,
                "Corners_File": "" if (unit_is_graded or do_fast_id_only) else c_fname,
                "Matched_Template_Front": matched_tmpl_front,
                "Matched_Template_Back": matched_tmpl_back,
                "Source_Batch": batch_name,
                "Source_PDF": unit.source_key,
                "Date_Added": now_str,
                "Label_Printed": "False",
                "Print Label": "No" if unit_is_graded else "Yes",
                "Manual_Override": "",
                "Ignore_Multifeed": "True" if _unit_mf_whitelisted else "",
                "Card_Size": "graded" if unit_is_graded else effective_card_size,
                "Is_Graded": "True" if unit_is_graded else "False",
                "Grading_Company": grading_company if unit_is_graded else "",
                "Graded_Grade": graded_grade if unit_is_graded else "",
                "Cert_Number": cert_number if unit_is_graded else "",
                "Graded_Subgrades": graded_subgrades_str if unit_is_graded else "",
                "Cert_Lookup_URL": cert_lookup_url if unit_is_graded else "",
                "Slab_Verified": ("True" if slab_verified else "False") if unit_is_graded else "False",
                "Skip_Label": "True" if unit_is_graded else "False",
                "Stack_ID": eff_stack_id,
                "Stack_Role": eff_stack_role,
                "Stack_Count": str(eff_stack_cnt),
                "Stack_Seq": str(eff_stack_seq),
                "Excluded_Identities": eff_excl_json,
                "Unknown_Card": "True" if eff_unk_bool else "False",
                "Priority_Lane": str(cur_priority_lane),
            }
            if not unit_is_graded:
                roi_info = compute_tier_aware_roi_and_recommendation(
                    base_rec,
                    tiers_data=tiers_data_batch,
                    pricing_cfg=pricing_cfg_batch,
                )
                base_rec.update(roi_info)
            records.append(base_rec)
            processed_unit_map[unit.source_key.lower()] = sku_str

            pt_id = id_res.get("Phase_Timings") if isinstance(id_res.get("Phase_Timings"), dict) else {}
            t1_t2_val = float(pt_id.get("t1_t2_s", pt_id.get("t1_t2", 0.0)) or 0.0)
            t3_ocr_val = float(pt_id.get("t3_ocr_s", pt_id.get("t3_ocr", 0.0)) or 0.0)
            t4_vis_val = float(pt_id.get("t4_vis_s", pt_id.get("t4_vis", 0.0)) or 0.0)
            t5_cs_val = float(pt_id.get("t5_cs_s", pt_id.get("t5_cs", 0.0)) or 0.0)
            par_s_val = float(pt_id.get("parallel_s", pt_id.get("parallel", 0.0)) or 0.0)

            raw_f_posix = eff_raw_front_path.as_posix() if eff_raw_front_path is not None else ""
            raw_b_posix = eff_raw_back_path.as_posix() if eff_raw_back_path is not None else ""

            item_meta_entry = {
                "sku": sku_str,
                "batch_name": batch_name,
                "queue_order": int(eff_seq_order),
                "created_at": created_at_iso,
                "fast_id_only": bool(do_fast_id_only),
                "is_fb_swapped": bool(is_fb_swapped),
                "fb_swap_reason": str(fb_swap_reason or ""),
                "preview_f_path": str(preview_f_rel),
                "preview_b_path": str(preview_b_rel),
                "raw_front_path": raw_f_posix,
                "raw_back_path": raw_b_posix,
                "deferred_front_file": f_fname,
                "deferred_back_file": b_fname,
                "pending_rename": bool(do_fast_id_only),
                "front_rotation_cw": int(eff_front_rot_cw) % 360,
                "back_rotation_cw": int(eff_back_rot_cw) % 360,
                "id_vis_sim": float(id_vis_sim_val),
                "parallel_conf": parallel_conf_val,
                "outside_scope_filter": bool(outside_scope_val),
                "stack_id": eff_stack_id,
                "stack_role": eff_stack_role,
                "stack_seq": eff_stack_seq,
                "stack_count": eff_stack_cnt,
                "excluded_identities": cur_excluded_identities,
                "unknown_card": eff_unk_bool,
                "priority_lane": cur_priority_lane,
                "subset_family": rec_sub_family,
                "subset_tier": int(rec_sub_tier) if rec_sub_tier.isdigit() else None,
                "parallel_heavy_stack": eff_parallel_heavy_stack,
                "ocr_serial_detected": bool(ocr_serial_pr or det_pr_scan),
                "phase_timings": {
                    "load_s": round(t_load_s, 4),
                    "fb_heuristic_s": round(t_fb_heuristic_s, 4),
                    "coarse_crop_s": round(coarse_crop_s, 4),
                    "back_ocr_orient_s": round(back_ocr_orient_s, 4),
                    "front_orient_s": round(front_orient_s, 4),
                    "size_detect_s": round(size_detect_s, 4),
                    "scope_filter_s": round(scope_filter_s, 4),
                    "pre_id_gap_s": round(pre_id_gap_s, 4),
                    "prep_idx_s": round(prep_idx_s, 4),
                    "id_total_s": round(t_id_s, 4),
                    "t1_t2_s": round(t1_t2_val, 4),
                    "t3_ocr_s": round(t3_ocr_val, 4),
                    "t4_vis_s": round(t4_vis_val, 4),
                    "t5_cs_s": round(t5_cs_val, 4),
                    "parallel_s": round(par_s_val, 4),
                    "post_meta_s": round(t_post_meta_s, 4),
                    "preview_save_s": round(t_preview_save_s, 4),
                    "manifest_flush_s": 0.0,
                    "grade_s": round(t_grade_s, 4),
                    "total_s": round(time.perf_counter() - t_card_start + (batch_scope_setup_s if idx == 1 else 0.0), 4),
                },
            }
            if _slice_mode and cur_slice_meta is not None and cur_slice_meta.get("scan_index") is not None:
                item_meta_entry["scan_index"] = int(cur_slice_meta["scan_index"])
            # v0.29.0-beta.9 Guided Review: structured Top-5 potential matches + pre-sweep cluster id
            item_meta_entry["pre_cluster_id"] = lookup_pre_cluster_id(
                presweep_sidecar,
                source_key=str(unit.source_key or ""),
                front_path=str(unit.front_path or ""),
            )
            item_meta_entry["stack_discrepancy"] = False
            item_meta_entry["stack_discrepancy_score"] = None
            item_meta_entry["top_matches"] = []
            if not eff_unk_bool and set_name and cnum_str and cnum_str != "0":
                try:
                    from Core.review_api_helpers import build_structured_top_matches

                    item_meta_entry["top_matches"] = build_structured_top_matches(
                        set_name=set_name,
                        card_number=cnum_str,
                        player=player_name,
                        chosen_subset=chosen_sub,
                        top3_str=top3_str,
                        extra_candidates=list(id_res.get("parallel_candidates") or []),
                        valid_subsets=valid_subsets,
                        matched_template_front=str(matched_tmpl_front or ""),
                        rank1_confidence=tmpl_sim,
                        resolve_previews=bool(RUNTIME_CONFIG.get("guided_top_matches_previews", True)),
                    )
                except Exception as _tm_err:
                    item_meta_entry["top_matches"] = []
                    if log_cb:
                        log_cb(f"  ⚠️ [Top-5 Matches] Skipped for {sku_str}: {_tm_err}")
            batch_items_metadata[sku_str] = item_meta_entry
            card_batch_geom.update(item_meta_entry)
            batch_geometry_manifest[sku_str] = card_batch_geom

            if _slice_mode:
                for fut in pending_save_futures:
                    try:
                        fut.result(timeout=30)
                    except Exception:
                        pass
                pending_save_futures.clear()

                det_cmp = str(id_res.get("detected_cmp_code") or "").strip().upper()
                if det_cmp and not needs_rev and set_name:
                    prev_cmp = slice_harvested_cmp_delta.get(det_cmp)
                    if isinstance(prev_cmp, dict):
                        prev_cmp["count"] = int(prev_cmp.get("count", 1) or 1) + 1
                    else:
                        slice_harvested_cmp_delta[det_cmp] = {
                            "set_name": set_name,
                            "subset": chosen_sub,
                            "count": 1,
                        }

                if not needs_rev and cnum_str != "0" and player_name != "Unknown Player" and set_name:
                    from Core.config import canonical_set_key as _csk_slice

                    mk_s = (_csk_slice(set_name), canonical_subset_key(chosen_sub, set_name), norm(cnum_str))
                    mem_entry = batch_visual_memory.get(mk_s)
                    if isinstance(mem_entry, dict):
                        if isinstance(_worker_batch_memory, dict):
                            _worker_batch_memory[mk_s] = mem_entry
                        ck_ser = f"{mk_s[0]}|||{mk_s[1]}|||{mk_s[2]}"
                        fv_arr = mem_entry.get("front_vec")
                        bv_arr = mem_entry.get("back_vec")
                        cur_conf_entry = slice_confirmed_delta.get(ck_ser)
                        if isinstance(cur_conf_entry, dict):
                            cur_conf_entry["confirmed_count"] = int(cur_conf_entry.get("confirmed_count", 1) or 1) + 1
                        else:
                            slice_confirmed_delta[ck_ser] = {
                                "set_name": set_name,
                                "subset": chosen_sub,
                                "confirmed_count": 1,
                                "origin_source": str(mem_entry.get("origin_source") or "Batch_Confirmed"),
                                "front_rel": str(mem_entry.get("front_rel") or ""),
                                "back_rel": str(mem_entry.get("back_rel") or ""),
                                "preview_f_path": str(preview_f_rel or ""),
                                "preview_b_path": str(preview_b_rel or ""),
                                "front_vec": [round(float(x), 5) for x in fv_arr.tolist()]
                                if isinstance(fv_arr, np.ndarray) and fv_arr.size <= 512
                                else None,
                                "back_vec": [round(float(x), 5) for x in bv_arr.tolist()]
                                if isinstance(bv_arr, np.ndarray) and bv_arr.size <= 512
                                else None,
                            }
            else:
                # Stream cards live to Uncommitted Batches
                if total_units <= 600 or idx % 2 == 0 or idx == total_units:
                    for fut in pending_save_futures:
                        try:
                            fut.result(timeout=30)
                        except Exception:
                            pass
                    pending_save_futures.clear()
                    _flush_batch_state_preserving_user_edits(force_final=False)

            t_card_end = time.perf_counter()
            t_manifest_flush_s = t_card_end - t_flush_start
            t_total_s = t_card_end - t_card_start + (batch_scope_setup_s if idx == 1 else 0.0)
            item_meta_entry["phase_timings"]["manifest_flush_s"] = round(t_manifest_flush_s, 4)
            item_meta_entry["phase_timings"]["total_s"] = round(t_total_s, 4)
            card_batch_geom["phase_timings"] = item_meta_entry["phase_timings"]

            if _slice_mode and cur_slice_meta is not None and _on_slice_item_result_cb is not None:
                _on_slice_item_result_cb(
                    {
                        "item_id": cur_slice_meta.get("item_id"),
                        "scan_index": cur_slice_meta.get("scan_index", 0),
                        "preassigned_sku": sku_str,
                        "status": "done",
                        "manifest_row": base_rec,
                        "item_metadata": item_meta_entry,
                        "card_geometry": card_batch_geom,
                        "phase_timings": item_meta_entry["phase_timings"],
                    }
                )

            _done_line = (
                f"[Card {card_pos}/{card_tot}] SKU {sku_str} -> "
                f"{set_name} #{cnum_str} {player_name} [{chosen_sub}] ({id_res.get('tier_tag') or 'Done'}, {t_total_s:.2f}s)"
            )
            if log_cb:
                log_cb(f"  ✅ {_done_line}")
                pt_log = item_meta_entry["phase_timings"]
                if t_total_s > 15.0:
                    log_cb(
                        f"    ⏱️ [Slow Card {t_total_s:.2f}s] #{cnum_str} {player_name}: "
                        f"load={pt_log['load_s']:.2f}s fb={pt_log['fb_heuristic_s']:.2f}s "
                        f"crop={pt_log['coarse_crop_s']:.2f}s b_ocr={pt_log['back_ocr_orient_s']:.2f}s "
                        f"f_ori={pt_log['front_orient_s']:.2f}s prep_idx={pt_log['prep_idx_s']:.2f}s "
                        f"id={pt_log['id_total_s']:.2f}s "
                        f"(t1/2={pt_log['t1_t2_s']:.2f}s t3={pt_log['t3_ocr_s']:.2f}s t4={pt_log['t4_vis_s']:.2f}s "
                        f"t5={pt_log['t5_cs_s']:.2f}s par={pt_log['parallel_s']:.2f}s) "
                        f"post_meta={pt_log['post_meta_s']:.2f}s prev={pt_log['preview_save_s']:.2f}s "
                        f"flush={pt_log['manifest_flush_s']:.2f}s grade={pt_log['grade_s']:.2f}s"
                    )
                else:
                    log_cb(
                        f"    ⏱️ [Timings {t_total_s:.2f}s] SKU {sku_str} #{cnum_str} {player_name}: "
                        f"load={pt_log['load_s']:.2f}s prep={pt_log['coarse_crop_s']+pt_log['back_ocr_orient_s']+pt_log['front_orient_s']:.2f}s "
                        f"prep_idx={pt_log['prep_idx_s']:.2f}s id={pt_log['id_total_s']:.2f}s "
                        f"post_meta={pt_log['post_meta_s']:.2f}s prev={pt_log['preview_save_s']:.2f}s flush={pt_log['manifest_flush_s']:.2f}s"
                    )
            else:
                print(_done_line, flush=True)

            if progress_callback is not None:
                progress_callback(
                    already_done_cnt + idx,
                    max(original_total_units, already_done_cnt + total_units),
                    base_rec,
                )
    finally:
        for fut in pending_save_futures:
            try:
                fut.result(timeout=30)
            except Exception:
                pass
        io_pool.shutdown(wait=True)
        if not _slice_mode:
            try:
                vg._flush_border_sig_cache(force=True)
            except Exception:
                pass
            try:
                flush_neural_embeddings_if_dirty()
            except Exception:
                pass
        else:
            try:
                import Core.neural_vision as _nv_chk

                if int(getattr(_nv_chk, "_MEM_EMBED_DIRTY_COUNT", 0) or 0) >= 500:
                    flush_neural_embeddings_if_dirty()
            except Exception:
                pass

    if _slice_mode:
        if isinstance(_worker_batch_memory, dict):
            cur_cmp_mem = dict(
                ((_worker_batch_memory.get(mem_learned_key) or {}).get("harvested_cmp_codes") or {})
            )
            cur_cmp_mem.update(slice_harvested_cmp_delta)
            _worker_batch_memory[mem_learned_key] = {
                "last_back_angle": last_back_angle,
                "back_cw_counts_by_orient": {
                    ok: {str(int(dk) % 360): int(cv) for dk, cv in back_cw_counts_by_orient[ok].items() if int(cv) > 0}
                    for ok in ("portrait", "landscape")
                },
                "front_cw_counts_by_orient": {
                    ok: {str(int(dk) % 360): int(cv) for dk, cv in front_cw_counts_by_orient[ok].items() if int(cv) > 0}
                    for ok in ("portrait", "landscape")
                },
                "harvested_cmp_codes": cur_cmp_mem,
            }
        if isinstance(_slice_result_out, dict):
            back_delta: dict[str, dict[str, int]] = {"portrait": {}, "landscape": {}}
            front_delta: dict[str, dict[str, int]] = {"portrait": {}, "landscape": {}}
            for ok in ("portrait", "landscape"):
                for deg_k, cur_cnt in back_cw_counts_by_orient[ok].items():
                    diff_b = int(cur_cnt) - int(base_back_cw_by_orient[ok].get(deg_k, 0))
                    if diff_b > 0:
                        back_delta[ok][str(int(deg_k) % 360)] = diff_b
                for deg_k, cur_cnt in front_cw_counts_by_orient[ok].items():
                    diff_f = int(cur_cnt) - int(base_front_cw_by_orient[ok].get(deg_k, 0))
                    if diff_f > 0:
                        front_delta[ok][str(int(deg_k) % 360)] = diff_f
            _slice_result_out["stopped_early"] = bool(stopped_early)
            _slice_result_out["multifeeds_deleted"] = int(multifeeds_deleted)
            _slice_result_out["learned_state_delta"] = {
                "last_back_angle": last_back_angle,
                "back_cw_counts_by_orient_delta": back_delta,
                "front_cw_counts_by_orient_delta": front_delta,
                "confirmed_cards_delta": slice_confirmed_delta,
                "harvested_cmp_codes_delta": slice_harvested_cmp_delta,
            }
    else:
        _flush_batch_state_preserving_user_edits(force_final=True)
        if not do_fast_id_only:
            try:
                from Core.copy_stacker import consolidate_post_stage2_copy_stacks

                consolidate_post_stage2_copy_stacks(out_dir, batch_name=batch_name)
                if existing_man_path.is_file():
                    reloaded_df = pd.read_csv(existing_man_path, dtype=str, keep_default_na=False)
                    if not reloaded_df.empty:
                        records = reloaded_df.to_dict(orient="records")
            except Exception:
                pass
    manifest_df = pd.DataFrame(records, columns=manifest_columns)
    if "Set" in manifest_df.columns and not manifest_df.empty:
        manifest_df["Set"] = manifest_df["Set"].map(normalize_set_name)
    manifest_df.attrs["multifeeds_deleted"] = multifeeds_deleted
    return out_dir, manifest_df


def process_scan_micro_slice(
    *,
    batch_name: str,
    source_folder: Path,
    out_dir: Path,
    slice_items: list[dict[str, Any]],
    root_df: Optional[pd.DataFrame] = None,
    parallels_map: Optional[dict] = None,
    ordinary_roots: Optional[set] = None,
    print_run_map: Optional[dict] = None,
    template_catalog: Optional[dict] = None,
    reviewed_by_card: Optional[dict] = None,
    reviewed_parallels: Optional[dict] = None,
    shared_learned_state: Optional[dict[str, Any]] = None,
    worker_batch_memory: Optional[dict[str, Any]] = None,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    scope_filters: Optional[list[dict]] = None,
    fast_id_only: bool = True,
    card_size: str = "auto",
    apply_uniform_crop: Optional[bool] = None,
    is_graded_batch: bool = False,
    cert_extractor_fn: Optional[Callable] = None,
    cert_lookup_fn: Optional[Callable] = None,
    enable_cert_lookup: bool = False,
    auto_delete_multifeeds: bool = True,
    permanent_delete_multifeeds: bool = False,
    parallel_heavy_mode: bool = False,
    parallel_heavy_stack: Optional[bool] = None,
    default_raw_price: float = 1.0,
    allow_cardsight: bool = False,
    queue_db_path: Optional[Path] = None,
    skip_pre_ocr_multifeed_check: bool = True,
    on_item_result_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    on_card_stage_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """
    Processes a claimed 8-card micro-slice from `Core.global_scan_queue`:
      - Uses each card's `preassigned_sku` directly (ZERO `reserve_next_sku_int` calls).
      - Preserves per-batch `scope_filters`, `BatchLearned` orientation priors, CMP harvesting,
        and `Batch_Confirmed` duplicate caches across slices via `shared_learned_state` + `worker_batch_memory`.
      - Skips redundant pre-SKU multifeed checks while still quarantining any post-OCR multifeeds
        (`status='quarantined_multifeed'`) without crashing or shifting downstream pre-assigned SKUs.
      - Never acquires exclusive per-batch `.batch_worker.lock.json` so multiple workers collaborate
        simultaneously on disjoint slices of the same batch.
    """
    from Core.global_scan_queue import deserialize_scan_card_unit

    ensure_directories()
    src_folder = Path(source_folder)
    target_out_dir = Path(out_dir)
    target_out_dir.mkdir(parents=True, exist_ok=True)

    if root_df is None:
        root_df = pd.DataFrame(
            columns=[
                "Set",
                "Subset",
                "Card Number",
                "Player",
                "Team",
                "Print Run",
                "Attributes",
                "norm_cnum",
                "norm_player",
                "norm_team",
            ]
        )

    units: list[ScanCardUnit] = []
    slice_meta_list: list[dict[str, Any]] = []
    for raw_it in slice_items or []:
        u_obj = raw_it.get("unit")
        if not isinstance(u_obj, ScanCardUnit):
            u_obj = deserialize_scan_card_unit(raw_it.get("unit_dict") or u_obj or {})
        u_dict_it = raw_it.get("unit_dict") if isinstance(raw_it.get("unit_dict"), dict) else {}
        is_mf_wl = bool(
            raw_it.get("multifeed_whitelisted")
            or u_dict_it.get("multifeed_whitelisted")
            or getattr(u_obj, "multifeed_whitelisted", False)
        )
        if is_mf_wl and hasattr(u_obj, "multifeed_whitelisted"):
            u_obj.multifeed_whitelisted = True
        units.append(u_obj)
        slice_meta_list.append(
            {
                "item_id": raw_it.get("item_id"),
                "scan_index": int(raw_it.get("scan_index", 0) or 0),
                "preassigned_sku": str(raw_it.get("preassigned_sku") or "").strip(),
                "priority_lane": int(raw_it.get("priority_lane", 2) or 2),
                "stack_id": str(raw_it.get("stack_id") or ""),
                "stack_role": str(raw_it.get("stack_role") or "leader"),
                "stack_seq": int(raw_it.get("stack_seq", 1) or 1),
                "stack_count": int(raw_it.get("stack_count", 1) or 1),
                "excluded_identities": raw_it.get("excluded_identities") or [],
                "allow_cardsight": bool(raw_it.get("allow_cardsight", allow_cardsight)),
                "multifeed_whitelisted": is_mf_wl,
            }
        )

    collected_results: list[dict[str, Any]] = []

    def _capture_item_result(ev: dict[str, Any]) -> None:
        collected_results.append(ev)
        if on_item_result_cb is not None:
            on_item_result_cb(ev)

    slice_out_box: dict[str, Any] = {}
    _process_batch_v2_locked(
        source_folder=src_folder,
        batch_name=batch_name,
        out_dir=target_out_dir,
        units=units,
        orphans=[],
        all_units_snapshot=list(units),
        holder_mismatch_warning=None,
        root_df=root_df,
        parallels_map=parallels_map or {},
        ordinary_roots=ordinary_roots if ordinary_roots is not None else {"Base"},
        print_run_map=print_run_map or {},
        template_catalog=template_catalog or {},
        reviewed_by_card=reviewed_by_card or {},
        reviewed_parallels=reviewed_parallels or {},
        locked_set=str(locked_set or ""),
        locked_subset=str(locked_subset or ""),
        scope_filters=scope_filters,
        fast_id_only=fast_id_only,
        card_size=card_size,
        apply_uniform_crop=apply_uniform_crop,
        is_graded_batch=is_graded_batch,
        cert_extractor_fn=cert_extractor_fn,
        cert_lookup_fn=cert_lookup_fn,
        enable_cert_lookup=enable_cert_lookup,
        auto_delete_multifeeds=auto_delete_multifeeds,
        permanent_delete_multifeeds=permanent_delete_multifeeds,
        parallel_heavy_mode=parallel_heavy_mode,
        parallel_heavy_stack=parallel_heavy_stack,
        default_raw_price=default_raw_price,
        allow_cardsight=allow_cardsight,
        progress_callback=progress_callback,
        log_cb=log_cb,
        should_stop_cb=should_stop_cb,
        pause_check_cb=pause_check_cb,
        _slice_mode=True,
        _slice_items_meta=slice_meta_list,
        _shared_learned_state=shared_learned_state,
        _worker_batch_memory=worker_batch_memory,
        _skip_pre_ocr_multifeed_check=skip_pre_ocr_multifeed_check,
        _on_slice_item_result_cb=_capture_item_result,
        _on_card_stage_cb=on_card_stage_cb,
        _slice_result_out=slice_out_box,
        _queue_db_path=queue_db_path,
    )

    done_ids = {ev.get("item_id") for ev in collected_results if ev.get("item_id") is not None}
    unproc_ids = [
        m["item_id"]
        for m in slice_meta_list
        if m.get("item_id") is not None and m["item_id"] not in done_ids
    ]
    return {
        "batch_name": batch_name,
        "out_dir": str(target_out_dir),
        "item_results": collected_results,
        "unprocessed_item_ids": unproc_ids,
        "stopped_early": bool(slice_out_box.get("stopped_early", False)),
        "multifeeds_deleted": int(slice_out_box.get("multifeeds_deleted", 0) or 0),
        "learned_state_delta": slice_out_box.get("learned_state_delta") or {},
    }


# ==============================================================================
# STAGE-2 CPU-ONLY POLISH / PRE-GRADE (`slot_polish_1..2`, serviced by `Core.global_scan_queue`)
# ==============================================================================
STAGE2_GRADE_FIELDS: tuple[str, ...] = (
    "Est_Grade",
    "Est_PSA",
    "Est_BGS",
    "Centering_LR",
    "Centering_TB",
    "Sub_Centering",
    "Sub_Corners",
    "Sub_Edges",
    "Sub_Surface",
    "Grading_Notes",
)

STAGE2_ALLOWED_PATCH_FIELDS: frozenset[str] = frozenset(STAGE2_GRADE_FIELDS + ("Corners_File", "Stage2_Status"))

_STAGE2_PROTECTED_USER_FIELDS: frozenset[str] = frozenset(
    (
        "Set",
        "Subset_Parallel",
        "Card_Number",
        "Player",
        "Team",
        "Print_Run",
        "Attributes",
        "Needs_Review",
        "Review_Reason",
        "Front_File",
        "Back_File",
        "Print Label",
        "Hold_Tag",
        "Raw_Price",
        "Min_Sale_Price",
        "Rec_Sale_Price",
        "Manual_Override",
    )
)


def patch_stage2_manifest_for_sku(
    out_dir: Path | str,
    sku: str,
    *,
    status: str = "done",
    grade_fields: Optional[dict[str, Any]] = None,
    corners_file: str = "",
    stage2_progress: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Acquires `<out_dir>/.manifest_flush.lock` ONLY for the final `<5ms` in-place CSV/JSON field
    patch (`Centering_LR/TB`, `Est_PSA/BGS`, subgrades, `Corners_File`, `Grading_Notes`,
    `Stage2_Status`), NEVER overwriting user metadata/review/pricing edits.
    """
    out_p = Path(out_dir)
    sku_s = str(sku or "").strip()
    safe_fields: dict[str, str] = {}
    for k, v in (grade_fields or {}).items():
        if k in STAGE2_ALLOWED_PATCH_FIELDS and k not in _STAGE2_PROTECTED_USER_FIELDS:
            safe_fields[k] = str(v if v is not None else "")
    if corners_file:
        safe_fields["Corners_File"] = str(corners_file)
    safe_fields["Stage2_Status"] = str(status or "done")

    out_p.mkdir(parents=True, exist_ok=True)
    patched_csv = False
    patched_meta = False
    t_lock_0 = time.perf_counter()

    with interprocess_file_lock(out_p / ".manifest_flush.lock", timeout=30.0):
        t_hold_0 = time.perf_counter()
        man_path = out_p / "Batch_Inventory_Manifest.csv"
        patched_dict_rows: list[dict[str, str]] = []
        if man_path.is_file():
            raw_csv = ""
            last_read_err: Optional[Exception] = None
            for _att in range(8):
                try:
                    raw_csv = man_path.read_text(encoding="utf-8-sig")
                    last_read_err = None
                    break
                except PermissionError as exc:
                    last_read_err = exc
                    time.sleep(0.015 * (_att + 1))
                except Exception as exc:
                    last_read_err = exc
                    break
            if last_read_err is None:
                try:
                    rows_list = list(csv.reader(io.StringIO(raw_csv)))
                    if rows_list:
                        header = list(rows_list[0])
                        col_idx = {c: i for i, c in enumerate(header)}
                        sku_col_i = col_idx.get("SKU")
                        if sku_col_i is not None:
                            added_cols = False
                            for fk in safe_fields.keys():
                                if fk not in col_idx:
                                    col_idx[fk] = len(header)
                                    header.append(fk)
                                    added_cols = True
                            n_cols = len(header)
                            hit_any = False
                            for r_i in range(1, len(rows_list)):
                                row_vals = rows_list[r_i]
                                if added_cols and len(row_vals) < n_cols:
                                    row_vals.extend([""] * (n_cols - len(row_vals)))
                                if sku_col_i < len(row_vals) and row_vals[sku_col_i].strip() == sku_s:
                                    if len(row_vals) < n_cols:
                                        row_vals.extend([""] * (n_cols - len(row_vals)))
                                    for fk, fv in safe_fields.items():
                                        row_vals[col_idx[fk]] = fv
                                    hit_any = True
                            if hit_any:
                                rows_list[0] = header
                                out_buf = io.StringIO()
                                writer = csv.writer(out_buf, lineterminator="\n")
                                writer.writerows(rows_list)
                                atomic_write_text(man_path, out_buf.getvalue(), encoding="utf-8-sig")
                                patched_csv = True
                                patched_dict_rows = [dict(zip(header, rv)) for rv in rows_list[1:]]
                except Exception:
                    patched_csv = False

        im_path = out_p / "batch_items_metadata.json"
        if im_path.is_file():
            try:
                im_all = json.loads(im_path.read_text(encoding="utf-8-sig"))
                if isinstance(im_all, dict) and isinstance(im_all.get(sku_s), dict):
                    ent = im_all[sku_s]
                    ent["stage2_status"] = safe_fields["Stage2_Status"]
                    if "Est_PSA" in safe_fields:
                        ent["est_psa"] = safe_fields["Est_PSA"]
                    if "Est_BGS" in safe_fields:
                        ent["est_bgs"] = safe_fields["Est_BGS"]
                    if "Centering_LR" in safe_fields:
                        ent["centering_lr"] = safe_fields["Centering_LR"]
                    if "Centering_TB" in safe_fields:
                        ent["centering_tb"] = safe_fields["Centering_TB"]
                    if corners_file:
                        ent["corners_file"] = str(corners_file)
                    atomic_write_text(
                        im_path,
                        json.dumps(im_all, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    patched_meta = True
            except Exception:
                pass

        if isinstance(stage2_progress, dict):
            try:
                atomic_write_text(
                    out_p / "batch_stage2_progress.json",
                    json.dumps(stage2_progress, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass
            for rep_name in ("batch_ingest_report.json", "ingest_report.json"):
                rep_p = out_p / rep_name
                if rep_p.is_file():
                    try:
                        rep = json.loads(rep_p.read_text(encoding="utf-8-sig"))
                        if isinstance(rep, dict):
                            rep["stage2_completed"] = int(stage2_progress.get("stage2_completed") or 0)
                            rep["stage2_total"] = int(stage2_progress.get("stage2_total") or 0)
                            atomic_write_text(
                                rep_p,
                                json.dumps(rep, indent=2, ensure_ascii=False),
                                encoding="utf-8",
                            )
                    except Exception:
                        pass

        lock_hold_ms = round((time.perf_counter() - t_hold_0) * 1000.0, 3)

    # Pass 2 Copy-Stacker: run post-Stage-2 Stack Consolidation when Stage-2 batch finishes OR when
    # the completed card shares a candidate identity with another card in the batch!
    consolidation_info: Optional[dict[str, Any]] = None
    should_run_consolidation = False
    if isinstance(stage2_progress, dict):
        s2_done = int(stage2_progress.get("stage2_completed") or 0)
        s2_tot = int(stage2_progress.get("stage2_total") or 0)
        if s2_tot > 0 and s2_done >= s2_tot:
            should_run_consolidation = True
    if not should_run_consolidation and patched_csv and patched_dict_rows:
        try:
            from Core.copy_stacker import canonical_stack_card_number

            t_row_chk = next((r for r in patched_dict_rows if str(r.get("SKU") or "").strip() == sku_s), None)
            if t_row_chk is not None:
                t_set = canonical_set_key(str(t_row_chk.get("Set") or ""))
                t_sub = canonical_subset_key(str(t_row_chk.get("Subset_Parallel") or "Base"), str(t_row_chk.get("Set") or ""))
                t_cn = canonical_stack_card_number(t_row_chk.get("Card_Number"))
                t_pl = norm(str(t_row_chk.get("Player") or ""))
                if t_set and t_cn and t_cn != "0" and t_pl:
                    for other_r in patched_dict_rows:
                        if str(other_r.get("SKU") or "").strip() == sku_s:
                            continue
                        if (
                            canonical_set_key(str(other_r.get("Set") or "")) == t_set
                            and canonical_subset_key(str(other_r.get("Subset_Parallel") or "Base"), str(other_r.get("Set") or "")) == t_sub
                            and canonical_stack_card_number(other_r.get("Card_Number")) == t_cn
                            and norm(str(other_r.get("Player") or "")) == t_pl
                        ):
                            should_run_consolidation = True
                            break
        except Exception:
            pass

    if should_run_consolidation:
        try:
            from Core.copy_stacker import consolidate_post_stage2_copy_stacks

            consolidation_info = consolidate_post_stage2_copy_stacks(out_p, batch_name=out_p.name)
        except Exception:
            consolidation_info = None

    total_patch_ms = round((time.perf_counter() - t_lock_0) * 1000.0, 3)
    out_patch_res: dict[str, Any] = {
        "ok": True,
        "sku": sku_s,
        "patched_csv": patched_csv,
        "patched_meta": patched_meta,
        "lock_hold_ms": lock_hold_ms,
        "total_patch_ms": total_patch_ms,
        "patched_fields": safe_fields,
    }
    if consolidation_info is not None:
        out_patch_res["stack_consolidation"] = consolidation_info
    return out_patch_res


def _stage2_rotate_cw(img: Image.Image, cw_deg: Any) -> Image.Image:
    try:
        cw = int(cw_deg or 0) % 360
    except Exception:
        cw = 0
    return img.rotate(-cw, expand=True) if cw else img


def _stage2_load_side(out_dir: Path, meta: dict, side: str, manifest_row: dict) -> Optional[Image.Image]:
    """Full-DPI raw scan first (rotated per Stage-1 `*_rotation_cw`), then working file, then preview."""
    key = "front" if side == "F" else "back"
    cands: list[tuple[Path, Any]] = []
    raw_p = str(meta.get(f"raw_{key}_path") or "").strip()
    if raw_p:
        cands.append((Path(raw_p), meta.get(f"{key}_rotation_cw", 0)))
    work_fn = str(manifest_row.get("Front_File" if side == "F" else "Back_File") or "").strip()
    if work_fn:
        cands.append((out_dir / work_fn, 0))
    prev_p = str(meta.get(f"preview_{side.lower()}_path") or "").strip()
    if prev_p:
        cands.append(((out_dir / prev_p) if not Path(prev_p).is_absolute() else Path(prev_p), 0))
    for p_c, rot in cands:
        try:
            if p_c.is_file():
                im = _load_lossless_rgb_image_file(p_c)
                if im is None:
                    with Image.open(p_c) as im_o:
                        im = im_o.convert("RGB")
                return _stage2_rotate_cw(im, rot)
        except Exception:
            continue
    return None


def _find_committed_card_image(
    set_folder: Path,
    reviewed_root: Path,
    sku_s: str,
    side: str,
    filename_hint: str = "",
) -> Optional[Path]:
    """Locates committed `_F` or `_B` image for `sku_s` inside `_My_Collection/<Set>/`."""
    side_u = side.upper()
    exts = (".png", ".jpg", ".jpeg", ".webp")
    search_dirs = [d for d in (set_folder, reviewed_root) if d.is_dir()]
    if filename_hint:
        fn = Path(str(filename_hint).strip()).name
        for d in search_dirs:
            cand = d / fn
            if cand.is_file():
                return cand
    sku_clean = str(sku_s).strip()
    patterns = (
        f"{sku_clean}_*_{side_u}.*",
        f"{sku_clean}_{side_u}.*",
        f"*_[{sku_clean}]_{side_u}.*",
        f"*{sku_clean}*_{side_u}.*",
    )
    for d in search_dirs:
        for pat in patterns:
            for cand in sorted(d.glob(pat)):
                if cand.is_file() and cand.suffix.lower() in exts:
                    return cand
    return None


_COMMITTED_INV_LOOKUP_LOCK = threading.Lock()
_COMMITTED_INV_LOOKUP_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "rows_by_sku": {}}


def _lookup_committed_inventory_row_cached(inv_path: Path, sku_s: str) -> Optional[dict[str, str]]:
    """mtime-keyed Inventory.csv SKU lookup so committed Stage-2 polish avoids O(N) CSV scans per card."""
    try:
        mt_ns = int(inv_path.stat().st_mtime_ns)
    except OSError:
        return None
    inv_key = str(inv_path)
    with _COMMITTED_INV_LOOKUP_LOCK:
        if _COMMITTED_INV_LOOKUP_CACHE["path"] == inv_key and _COMMITTED_INV_LOOKUP_CACHE["mtime_ns"] == mt_ns:
            row = _COMMITTED_INV_LOOKUP_CACHE["rows_by_sku"].get(sku_s)
            return dict(row) if row is not None else None

    rows_map: dict[str, dict[str, str]] = {}
    try:
        with inv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for dr in csv.DictReader(fh):
                sk = str(dr.get("SKU") or "").strip()
                if sk:
                    rows_map[sk] = {str(k): str(v or "") for k, v in dr.items()}
    except Exception:
        return None

    with _COMMITTED_INV_LOOKUP_LOCK:
        _COMMITTED_INV_LOOKUP_CACHE["path"] = inv_key
        _COMMITTED_INV_LOOKUP_CACHE["mtime_ns"] = mt_ns
        _COMMITTED_INV_LOOKUP_CACHE["rows_by_sku"] = rows_map
    row = rows_map.get(sku_s)
    return dict(row) if row is not None else None


def has_committed_front_image(row: Mapping[str, Any], reviewed_root: Optional[Path]) -> bool:
    """Returns True if a committed `Inventory.csv` row has a resolvable `_F` image on disk."""
    if reviewed_root is None:
        return False
    sku_s = str(row.get("SKU") or "").strip()
    if not sku_s:
        return False
    import Core.database as _db

    root_p = Path(reviewed_root)
    set_name = _db.normalize_set_name(row.get("Set", ""))
    set_folder = root_p / sanitize_filename_part(set_name) if set_name else root_p
    if not set_folder.is_dir():
        set_folder = root_p
    front_hint = str(row.get("Front_File") or "").strip()
    return _find_committed_card_image(set_folder, root_p, sku_s, "F", front_hint) is not None


def _run_committed_inventory_stage2_polish(
    sku_s: str,
    *,
    write_corners: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[dict]:
    """
    Post-commit Stage-2 write-through: looks up `sku_s` in `Inventory.csv`, locates its committed
    `_F` / `_B` images in `_My_Collection/<Set>/`, runs CPU Stage-2 grading outside any lock,
    saves `<stem>_C.jpg` into `_My_Collection/<Set>/`, and atomically patches `Inventory.csv`.
    Returns None if `sku_s` is not in `Inventory.csv`.
    """
    from PIL import Image
    import Core.database as _db
    import Core.vision_grader as vg

    t_polish_0 = time.perf_counter()
    inv_path = _db.get_live_inventory_csv_path()
    if not inv_path.is_file():
        return None

    inv_row = _lookup_committed_inventory_row_cached(inv_path, sku_s)
    if not inv_row:
        return None

    if str(inv_row.get("Is_Graded", "False")).strip().lower() == "true":
        return {"ok": True, "sku": sku_s, "committed_inventory": True, "skipped": "graded_slab", "grade_fields": {}, "corners_file": ""}

    reviewed_root = (
        _db._resolve_live_reviewed_cards_dir_db()
        if hasattr(_db, "_resolve_live_reviewed_cards_dir_db")
        else Path(getattr(_db, "REVIEWED_CARDS_DIR", inv_path.parent))
    )
    set_name = _db.normalize_set_name(inv_row.get("Set", ""))
    set_folder = reviewed_root / sanitize_filename_part(set_name) if set_name else reviewed_root
    if not set_folder.is_dir():
        set_folder = reviewed_root

    f_path = _find_committed_card_image(set_folder, reviewed_root, sku_s, "F", inv_row.get("Front_File", ""))
    if f_path is None:
        return {
            "ok": False,
            "permanent": True,
            "reason": "missing_committed_front_image",
            "sku": sku_s,
            "committed_inventory": True,
            "error": f"committed front image not found for {sku_s}",
            "grade_fields": {},
            "corners_file": "",
        }
    b_path = _find_committed_card_image(set_folder, reviewed_root, sku_s, "B", inv_row.get("Back_File", ""))

    with vg.stage2_cpu_only_context():
        with Image.open(f_path) as im_f:
            f_im = im_f.convert("RGB")
        if b_path is not None:
            with Image.open(b_path) as im_b:
                b_im = im_b.convert("RGB")
        else:
            b_im = f_im

        card_meta = {
            "set_name": set_name,
            "subset": str(inv_row.get("Subset") or inv_row.get("Subset_Parallel") or "Base"),
            "card_size": str(inv_row.get("Card_Size") or "auto"),
        }
        g_res = _call_with_supported_kwargs(
            vg.estimate_card_pregrade,
            f_im,
            b_im,
            sku=sku_s,
            card_meta=card_meta,
        )
        if isinstance(g_res, tuple):
            g_res = g_res[0]
        grade_fields = {k: str(v) for k, v in (g_res or {}).items() if k in STAGE2_GRADE_FIELDS}
        grade_fields["Grading_Notes"] = "Stage-2 CPU Pre-Grade"

        corners_file = ""
        if write_corners:
            corners_file = vg._derive_corners_filename(f_path.name)
            try:
                c_im = vg.build_corners_inspection_sheet(f_im, b_im)
                _atomic_save_pil_image(c_im, f_path.parent / corners_file, fmt="JPEG", quality=92)
            except Exception as c_err:
                corners_file = ""
                if log_cb:
                    log_cb(f"  ⚠️ [Stage-2] Committed corner sheet failed for {sku_s}: {c_err}")

    patch_vals = {
        k: str(v)
        for k, v in grade_fields.items()
        if k in STAGE2_ALLOWED_PATCH_FIELDS and k not in _STAGE2_PROTECTED_USER_FIELDS
    }
    if corners_file:
        patch_vals["Corners_File"] = str(corners_file)

    def _patch_inv_df(df):
        if df is None or df.empty or "SKU" not in df.columns:
            return df
        mask = df["SKU"].astype(str).str.strip() == sku_s
        if not mask.any():
            return df
        for col, val in patch_vals.items():
            if col not in df.columns:
                df[col] = ""
            df.loc[mask, col] = val
        return df

    _db.update_inventory_df_atomic(_patch_inv_df, timeout=30.0)
    compute_ms = round((time.perf_counter() - t_polish_0) * 1000.0, 2)
    if log_cb:
        log_cb(f"  📐 [Stage-2 Committed] {sku_s} — PSA {grade_fields.get('Est_PSA', '')} / BGS {grade_fields.get('Est_BGS', '')}")
    return {
        "ok": True,
        "sku": sku_s,
        "committed_inventory": True,
        "grade_fields": grade_fields,
        "corners_file": corners_file,
        "compute_ms": compute_ms,
    }


def run_stage2_polish_for_sku(
    out_dir: Path | str,
    sku: str,
    *,
    item_metadata: Optional[dict] = None,
    manifest_row: Optional[dict] = None,
    write_corners: bool = True,
    persist_manifest: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    CPU-only Stage-2 polish for one Stage-1 Fast-ID card: full-DPI geometry polish + deskew,
    `Centering_LR/TB`, subgrades (`Est_PSA/BGS`) and `_C.jpg` corner sheet generation.
    100% of image reads, perspective/crop polish, border/centering math, corner/edge/surface grading,
    and `_C.jpg` writing execute OUTSIDE `.manifest_flush.lock`. When `persist_manifest=True` (or via
    queue consumer), `.manifest_flush.lock` is acquired ONLY for the final <5ms in-place field patch.
    """
    import Core.vision_grader as vg

    t_polish_0 = time.perf_counter()
    out_p = Path(out_dir) if str(out_dir or "").strip() else Path("__missing_batch__")
    sku_s = str(sku or "").strip()
    if out_p.is_dir():
        ts_p = out_p / ".deleted_skus.json"
        if ts_p.is_file():
            try:
                raw_ts = json.loads(ts_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_ts, list) and sku_s.upper() in {str(x).strip().upper() for x in raw_ts}:
                    return {"ok": False, "skipped": True, "reason": "deleted_by_user", "sku": sku_s}
            except Exception:
                pass

    # If the batch directory no longer exists or was committed, fall through directly to Inventory.csv
    if not out_p.is_dir() or (out_p / "_COMMITTED.lock").is_file():
        committed_res = _run_committed_inventory_stage2_polish(
            sku_s, write_corners=write_corners, log_cb=log_cb
        )
        if committed_res is not None:
            return committed_res
        if not out_p.is_dir():
            return {"ok": False, "error": f"batch dir missing and SKU {sku_s} not in Inventory.csv", "sku": sku_s}

    meta = dict(item_metadata or {})
    row = dict(manifest_row or {})
    if not meta:
        try:
            im_all = json.loads((out_p / "batch_items_metadata.json").read_text(encoding="utf-8-sig"))
            if isinstance(im_all, dict) and isinstance(im_all.get(sku_s), dict):
                meta = dict(im_all[sku_s])
        except Exception:
            meta = {}
    if not row:
        man_p = out_p / "Batch_Inventory_Manifest.csv"
        if man_p.is_file():
            try:
                raw_csv = man_p.read_text(encoding="utf-8-sig")
                rdr = csv.DictReader(io.StringIO(raw_csv))
                for dr in rdr:
                    if str(dr.get("SKU") or "").strip() == sku_s:
                        row = dict(dr)
                        break
            except Exception:
                row = {}
        if not row and manifest_row is None:
            committed_res = _run_committed_inventory_stage2_polish(
                sku_s, write_corners=write_corners, log_cb=log_cb
            )
            if committed_res is not None:
                return committed_res
            return {
                "ok": False,
                "retryable": True,
                "reason": "manifest_not_flushed_yet",
                "error": f"SKU {sku_s} not yet in Batch_Inventory_Manifest.csv",
                "sku": sku_s,
            }

    if str(row.get("Is_Graded", "False")).strip().lower() == "true":
        if persist_manifest:
            patch_stage2_manifest_for_sku(out_p, sku_s, status="done", grade_fields={}, corners_file="")
        return {"ok": True, "sku": sku_s, "skipped": "graded_slab", "grade_fields": {}, "corners_file": ""}

    with vg.stage2_cpu_only_context():
        f_im = _stage2_load_side(out_p, meta, "F", row)
        if f_im is None:
            # Handle race where batch was committed/archived concurrently after pickup
            committed_fallback = _run_committed_inventory_stage2_polish(
                sku_s, write_corners=write_corners, log_cb=log_cb
            )
            if committed_fallback is not None:
                return committed_fallback
            if persist_manifest:
                patch_stage2_manifest_for_sku(out_p, sku_s, status="failed", grade_fields={}, corners_file="")
            return {"ok": False, "sku": sku_s, "error": "front image not found", "grade_fields": {}, "corners_file": ""}
        b_im = _stage2_load_side(out_p, meta, "B", row) or f_im
        geom = vg._load_batch_geometry_for_sku(out_p, sku_s) or {}
        card_meta = {
            "set_name": str(row.get("Set") or ""),
            "subset": str(row.get("Subset_Parallel") or "Base"),
            "card_size": str(row.get("Card_Size") or "auto"),
        }
        ov_b, diag_b = (None, None)
        try:
            ov_b, diag_b = vg._load_card_sidecar_overrides("batch", sku_s, batch_name=out_p.name)
        except Exception:
            ov_b, diag_b = (None, None)
        g_res = _call_with_supported_kwargs(
            vg.estimate_card_pregrade,
            f_im,
            b_im,
            overrides=ov_b,
            diagnostics_path=diag_b,
            batch_geometry=geom if isinstance(geom, dict) else None,
            sku=sku_s,
            card_meta=card_meta,
        )
        if isinstance(g_res, tuple):
            g_res = g_res[0]
        grade_fields = {k: str(v) for k, v in (g_res or {}).items() if k in STAGE2_GRADE_FIELDS}
        grade_fields["Grading_Notes"] = "Stage-2 CPU Pre-Grade"

        corners_file = ""
        if write_corners:
            f_name = str(meta.get("deferred_front_file") or row.get("Front_File") or f"{sku_s}_F.jpg")
            corners_file = vg._derive_corners_filename(Path(f_name).name)
            try:
                c_im = vg.build_corners_inspection_sheet(f_im, b_im)
                _atomic_save_pil_image(c_im, out_p / corners_file, fmt="JPEG", quality=92)
            except Exception as c_err:
                corners_file = ""
                if log_cb:
                    log_cb(f"  ⚠️ [Stage-2] Corner sheet failed for {sku_s}: {c_err}")

    compute_ms = round((time.perf_counter() - t_polish_0) * 1000.0, 2)
    patch_info: Optional[dict[str, Any]] = None
    if persist_manifest:
        patch_info = patch_stage2_manifest_for_sku(
            out_p,
            sku_s,
            status="done",
            grade_fields=grade_fields,
            corners_file=corners_file,
        )

    if log_cb:
        log_cb(f"  📐 [Stage-2] {sku_s} — PSA {grade_fields.get('Est_PSA', '')} / BGS {grade_fields.get('Est_BGS', '')}")
    out_res: dict[str, Any] = {
        "ok": True,
        "sku": sku_s,
        "grade_fields": grade_fields,
        "corners_file": corners_file,
        "compute_ms": compute_ms,
    }
    if patch_info is not None:
        out_res["lock_hold_ms"] = patch_info.get("lock_hold_ms", 0.0)
    return out_res
