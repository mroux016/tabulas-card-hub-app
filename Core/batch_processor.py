from __future__ import annotations
# ==============================================================================
# Core/batch_processor.py - MULTI-FORMAT SCAN INGESTION, STRICT ODD/EVEN PAIRING,
# HOLDER ROUTING & PRE-ROTATION GEOMETRY BATCH ORCHESTRATOR (v2)
# ==============================================================================
import copy
import inspect
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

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
    norm,
    sanitize_filename_part,
)
from Core.database import (
    get_existing_copy_count,
    get_next_sku_int,
    normalize_set_name,
)
from Core.market_engine import (
    compute_tier_aware_roi_and_recommendation,
    load_grading_tiers_cache,
)

# ==============================================================================
# 0. CONSTANTS & DATA STRUCTURES
# ==============================================================================
HOLDER_TYPES = ("penny_sleeve", "toploader", "semi_rigid", "flatbed")
HOLDER_BADGE_CODES = {
    "penny_sleeve": "PS",
    "toploader": "TL",
    "semi_rigid": "SR",
    "flatbed": "FB",
}
_EXCLUDED_SUBDIRS = {"archive", "archive_flatbed_sheets"}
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
    if re.search(r"(?:^|[\s_\-/\\])(?:semi[\s_-]?rigid|card[\s_-]?saver)(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "semi_rigid"
    if re.search(r"(?:^|[\s_\-/\\])top[\s_-]?loader(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "toploader"
    if re.search(r"(?:^|[\s_\-/\\])penny[\s_-]?sleeve(?:$|[\s_\-/\\])", s, re.IGNORECASE):
        return "penny_sleeve"
    if re.search(r"(?:^|[\s_\-/\\])flatbed(?:$|[\s_\-/\\])", s, re.IGNORECASE):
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
      1. Legacy 2-page `.pdf` and flatbed-splitter `{stem}_FBCardNN.pdf` files.
      2. Manually confirmed single-sided Front-only images (`paired_XXXX_FRONT_ONLY.<ext>`,
         `*_FRONT_ONLY.<ext>`, or `paired_XXXX_FO.<ext>`) emitted with `back_path=None`
         and `single_sided=True` (zero orphan flag).
      3. Explicit `_F`/`_B` (or `-front`/`-back`, `_front`/`_back`, including manually
         paired `paired_XXXX_F.<ext>` + `paired_XXXX_B.<ext>`) single-page `.png`/`.jpg`/`.jpeg`
         pairs (same-extension first, then cross-extension fallback by exact base key).
      4. Sequential single-page `.png` and `.jpg`/`.jpeg` pairs (`odd = Front`, `even = Back`),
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

        # 1. Check explicit Front-only confirmation (`paired_XXXX_FRONT_ONLY`, `*_FRONT_ONLY`, `paired_XXXX_FO`)
        m_fo = _EXPLICIT_FRONT_ONLY_RE.match(entry.stem)
        if m_fo:
            base_key = (m_fo.group("base") or m_fo.group("pbase") or "").strip().lower()
            front_only_entries.append((ext_family, base_key, entry))
            continue

        # 2. Check explicit Front/Back side suffix (`_F`/`_B`, `-front`/`-back`, `_front`/`_back`)
        m_side = _EXPLICIT_SIDE_RE.match(entry.stem)
        if m_side:
            base_key = m_side.group("base").strip().lower()
            side_tok = m_side.group("side").strip().upper()
            side_code = "F" if side_tok in ("F", "FRONT") else "B"
            explicit_groups[(ext_family, base_key)][side_code].append(entry)
            continue

        # 3. Sequential numeric suffix (`odd = Front`, `even = Back`)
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
            )
        )

    # Emit explicit `_F`/`_B` pairs (same-extension first, then cross-extension fallback by exact base_key)
    leftover_explicit_f: dict[str, list[Path]] = defaultdict(list)
    leftover_explicit_b: dict[str, list[Path]] = defaultdict(list)

    for (ext_family, base_key), sides in sorted(explicit_groups.items(), key=lambda kv: _natural_sort_key(kv[0][1])):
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
                )
            )
        for fp in f_list[pair_n:]:
            leftover_explicit_f[base_key].append(fp)
        for bp in b_list[pair_n:]:
            leftover_explicit_b[base_key].append(bp)

    # Cross-extension explicit pairing fallback (e.g., paired_0001_F.png + paired_0001_B.jpg)
    for base_key in sorted(set(leftover_explicit_f.keys()) | set(leftover_explicit_b.keys()), key=_natural_sort_key):
        f_rem = sorted(leftover_explicit_f.get(base_key, []), key=lambda p: _natural_sort_key(p.name))
        b_rem = sorted(leftover_explicit_b.get(base_key, []), key=lambda p: _natural_sort_key(p.name))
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


def discover_incoming_scan_batches(
    scan_roots: Optional[list[Path]] = None,
) -> list[DiscoveredScanBatch]:
    """
    Discovers all unarchived incoming scan batches across `INPUT_PATH` and `FALLBACK_SCAN_PATH`
    (both root directory and immediate subfolders, excluding `Archive` / `Archive_Flatbed_Sheets`).
    Supports paired `.png`, paired `.jpg`/`.jpeg`, and legacy/flatbed `.pdf` files.
    """
    ensure_directories()
    roots = [Path(r) for r in scan_roots] if scan_roots is not None else [Path(INPUT_PATH), Path(FALLBACK_SCAN_PATH)]

    discovered: list[DiscoveredScanBatch] = []
    seen_dirs: set[Path] = set()

    for root_dir in roots:
        if not root_dir.exists() or not root_dir.is_dir():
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
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **filtered)
    except Exception:
        return fn(*args, **kwargs)


# ==============================================================================
# 5. BATCH ORCHESTRATOR (`process_scan_batch`)
# ==============================================================================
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
    default_raw_price: float = 1.00,
    locked_set: Optional[str] = None,
    locked_subset: Optional[str] = None,
    auto_split_flatbed: bool = True,
    flatbed_flip_mode: str = "auto",
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], bool]] = None,
    on_pause_cb: Optional[Callable[[dict], None]] = None,
    completed_keys: Optional[list[str]] = None,
) -> tuple[Path, pd.DataFrame]:
    """
    Unified Batch Processor v2 orchestrator:
      - Accepts lossless `.png` pairs, `.jpg`/`.jpeg` pairs, and legacy/flatbed `.pdf` files.
      - Runs flatbed multi-card splitting (`expand_flatbed_pdfs_in_batch_folder`) when enabled.
      - Supports full resume/skip via `Batch_Inventory_Manifest.csv` & `.processed_pdfs.json`
        (keyed by `unit.source_key.lower()` and compatible with legacy PDF names).
      - Delegates pre-rotation edge detection, sub-degree deskew, and CW orientation to
        `Core.vision_grader.preprocess_raw_scan_pair_for_batch(...)` (with safe fallback).
      - Preserves lossless `.png` files for `png_pair` units when
        `RUNTIME_CONFIG["batch_preserve_lossless_png"]` is True; generates `_C.jpg` corners sheets.
      - Atomically writes `Batch_Inventory_Manifest.csv`, `.processed_pdfs.json`,
        `batch_geometry_manifest.json` (keyed by SKU), and `batch_ingest_report.json`.
      - Supports graceful mid-batch cancellation via `should_stop_cb`.
    """
    import Core.vision_grader as vg
    from Core.market_engine import _load_pricing_strategy_settings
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
    out_dir = BATCHES_DIR / sanitize_filename_part(batch_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    clean_locked_set = normalize_set_name(locked_set)
    if clean_locked_set and ("MIXED" in clean_locked_set.upper() or "AUTO-DETECT" in clean_locked_set.upper()):
        clean_locked_set = ""

    clean_locked_subset = str(locked_subset or "").strip()
    if clean_locked_subset and ("AUTO-DETECT" in clean_locked_subset.upper() or "MIXED" in clean_locked_subset.upper()):
        clean_locked_subset = ""

    if clean_locked_set and not root_df.empty and "Set" in root_df.columns:
        root_set_norm = root_df["Set"].map(normalize_set_name)
        matched_locked = root_df[root_set_norm == clean_locked_set]
        if not matched_locked.empty:
            active_root_df = matched_locked.copy()
            active_root_df["Set"] = clean_locked_set
        else:
            active_root_df = root_df
    else:
        active_root_df = root_df

    next_sku_i = get_next_sku_int()
    copy_tracker: dict[str, int] = defaultdict(int)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    dpi_val = int(RUNTIME_CONFIG.get("scanner_dpi", 600))
    preserve_lossless_png = bool(RUNTIME_CONFIG.get("batch_preserve_lossless_png", True))
    tiers_data_batch = load_grading_tiers_cache()
    pricing_cfg_batch = _load_pricing_strategy_settings()

    records: list[dict] = []
    batch_visual_memory: dict = {}
    last_written_by_sku: dict[str, dict] = {}
    last_back_angle: Optional[int] = None
    processed_unit_map: dict[str, str] = {}
    batch_geometry_manifest: dict[str, dict] = {}
    ingest_errors: list[dict] = []

    checkpoint_file = out_dir / ".processed_pdfs.json"
    existing_man_path = out_dir / "Batch_Inventory_Manifest.csv"
    geom_manifest_path = out_dir / "batch_geometry_manifest.json"
    ingest_report_path = out_dir / "batch_ingest_report.json"

    original_total_units = len(units)
    already_done_cnt = 0
    stopped_early = False

    # Load existing geometry manifest if resuming
    if geom_manifest_path.exists():
        try:
            loaded_gm = json.loads(geom_manifest_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded_gm, dict):
                batch_geometry_manifest = loaded_gm
        except Exception:
            batch_geometry_manifest = {}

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
            "unit_counts": {
                "png_pair": sum(1 for u in all_units_snapshot if u.unit_type == "png_pair"),
                "jpg_pair": sum(1 for u in all_units_snapshot if u.unit_type == "jpg_pair"),
                "pdf": sum(1 for u in all_units_snapshot if u.unit_type == "pdf"),
            },
            "holder_counts": h_counts,
            "holder_badges": h_badges,
            "orphan_count": len(orphans),
            "orphans": [
                {"file": o.path.name, "path": str(o.path), "reason": o.reason}
                for o in orphans
            ],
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
    if existing_man_path.exists():
        try:
            existing_df = pd.read_csv(existing_man_path, dtype=str, keep_default_na=False)
            if not existing_df.empty:
                if "Set" in existing_df.columns:
                    existing_df["Set"] = existing_df["Set"].map(normalize_set_name)
                existing_recs = [
                    {
                        col: (normalize_set_name(r.get(col, "")) if col == "Set" else str(r.get(col, "")))
                        for col in BATCH_MANIFEST_COLUMNS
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
    elif processed_unit_map:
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

    def _flush_batch_state_preserving_user_edits(force_final: bool = False):
        man_path = out_dir / "Batch_Inventory_Manifest.csv"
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
                                "Needs_Review",
                                "Front_File",
                                "Back_File",
                            )
                        )
                        if changed_externally:
                            records[r_i] = {
                                col: (normalize_set_name(disk_r.get(col, "")) if col == "Set" else str(disk_r.get(col, "")))
                                for col in BATCH_MANIFEST_COLUMNS
                            }
            except Exception:
                pass

        for r_obj in records:
            if "Set" in r_obj:
                r_obj["Set"] = normalize_set_name(r_obj.get("Set", ""))

        try:
            live_df = pd.DataFrame(records, columns=BATCH_MANIFEST_COLUMNS)
            if "Set" in live_df.columns and not live_df.empty:
                live_df["Set"] = live_df["Set"].map(normalize_set_name)
            atomic_write_csv_df(man_path, live_df, encoding="utf-8-sig")
            for r_obj in records:
                sku_k = str(r_obj.get("SKU", "")).strip()
                if sku_k:
                    last_written_by_sku[sku_k] = dict(r_obj)
            if processed_unit_map:
                atomic_write_json(checkpoint_file, processed_unit_map)
            if batch_geometry_manifest:
                atomic_write_json(geom_manifest_path, batch_geometry_manifest)
            if force_final:
                atomic_write_json(ingest_report_path, _build_ingest_report())
        except Exception:
            if force_final:
                fallback_df = pd.DataFrame(records, columns=BATCH_MANIFEST_COLUMNS)
                if "Set" in fallback_df.columns and not fallback_df.empty:
                    fallback_df["Set"] = fallback_df["Set"].map(normalize_set_name)
                fallback_df.to_csv(
                    man_path, index=False, encoding="utf-8-sig"
                )

    # Resolve Track 2 symbols dynamically so Track 1 stays resilient across module upgrades
    preprocess_fn = getattr(vg, "preprocess_raw_scan_pair_for_batch", None)
    pil_ccw_to_cw_fn = getattr(vg, "pil_ccw_to_cw_deg", _fallback_pil_ccw_to_cw_deg)
    rotate_side_geom_fn = getattr(vg, "rotate_side_geometry_cw", _fallback_rotate_side_geometry_cw)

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
            if pause_check_cb is not None and pause_check_cb():
                _drain_pending_saves()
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
                _flush_batch_state_preserving_user_edits(force_final=False)
                stopped_early = True
                if log_cb:
                    log_cb(
                        f"⏹️ [STOP REQUESTED] Stopping batch '{batch_name}' cleanly after "
                        f"{already_done_cnt + idx - 1:,}/{max(original_total_units, already_done_cnt + total_units):,} card(s)."
                    )
                break

            front_raw, back_raw = load_scan_card_unit_images(unit, dpi=dpi_val)
            if front_raw is None:
                ingest_errors.append({"source_key": unit.source_key, "error": "Failed to load front image"})
                if log_cb:
                    log_cb(f"  ⚠️ Skipping unreadable scan unit: {unit.source_key}")
                continue
            if back_raw is None:
                back_raw = front_raw.copy()

            source_files_list = [unit.front_path.name] + ([unit.back_path.name] if unit.back_path is not None else [])
            resolved_scan_feed = _resolve_unit_scan_feed(unit, front_raw)
            pre_cnum = ""

            front_id_crop_img = None
            back_id_crop_img = None

            # 3. Pre-Rotation Edge Detection, Sub-Degree Deskew & CW Upright Orientation
            if callable(preprocess_fn):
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
                if prep_back_cw is not None:
                    last_back_angle = int(prep_back_cw) % 360
                else:
                    last_back_angle = int(
                        (card_batch_geom.get("back") or {}).get("rotation_applied_deg")
                        or ocr_bundle.get("back_rotation_angle")
                        or 0
                    ) % 360
                pre_cnum = str(getattr(prep, "pre_cnum", "") or ocr_bundle.get("pre_card_number") or "").strip().lstrip("#")
                if not pre_cnum and not active_root_df.empty:
                    pre_row_p, _, _ = vg.match_card_identity(ocr_bundle, active_root_df)
                    if pre_row_p is not None:
                        pre_cnum = str(pre_row_p["Card Number"]).strip().lstrip("#")
            else:
                # Fallback path if Track 2 `preprocess_raw_scan_pair_for_batch` is not yet present
                back_oriented, ocr_bundle = vg.extract_back_ocr_and_orient(back_raw, preferred_angle=last_back_angle)
                back_rot_pil = int(ocr_bundle.get("back_rotation_angle", 0) or 0)
                last_back_angle = back_rot_pil

                pre_row, _, _ = vg.match_card_identity(ocr_bundle, active_root_df)
                pre_set = clean_locked_set or (normalize_set_name(pre_row["Set"]) if pre_row is not None else "")
                pre_cnum = str(pre_row["Card Number"]).strip().lstrip("#") if pre_row is not None else ""
                pre_sub = clean_locked_subset or (str(pre_row["Subset"]).strip() if pre_row is not None else "Base")

                front_img, front_rot_pil, front_rot_rsn = vg.orient_front_card_image(
                    front_img=front_raw,
                    back_rotation_angle=back_rot_pil,
                    set_name=pre_set,
                    subset_name=pre_sub,
                    card_number=pre_cnum,
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                )
                front_box_px, f_meta = vg.detect_physical_card_box(front_img, return_meta=True)
                back_box_px, b_meta = vg.detect_physical_card_box(back_oriented, return_meta=True)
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
                        source_file=unit.front_path.name,
                        rotation_applied_deg=pil_ccw_to_cw_fn(front_rot_pil),
                        orientation_reason=front_rot_rsn,
                        edge_meta=f_meta,
                        weak_edge_hint_raw=weak_hint,
                    ),
                    "back": _build_side_geometry_dict(
                        back_oriented,
                        back_box_px,
                        holder_type=unit.holder_type,
                        source_file=unit.back_path.name if unit.back_path is not None else unit.front_path.name,
                        rotation_applied_deg=pil_ccw_to_cw_fn(back_rot_pil),
                        orientation_reason="LegacyBackOCR",
                        edge_meta=b_meta,
                        weak_edge_hint_raw=weak_hint,
                    ),
                }

            # 4. 5-Tier Card Identification & Parallel Verification Pipeline
            id_res = _call_with_supported_kwargs(
                vg.identify_and_verify_card_pipeline,
                front_img=front_img,
                back_oriented=back_oriented,
                front_box=front_box_px,
                back_box=back_box_px,
                ocr_bundle=ocr_bundle,
                active_root_df=active_root_df,
                parallels_map=parallels_map,
                ordinary_roots=ordinary_roots,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                reviewed_parallels=reviewed_parallels,
                clean_locked_set=clean_locked_set,
                clean_locked_subset=clean_locked_subset,
                parallel_heavy_mode=parallel_heavy_mode,
                stamped_pr=None,
                batch_visual_memory=batch_visual_memory,
                log_cb=log_cb,
                print_run_map=print_run_map,
                front_id_crop_img=front_id_crop_img,
                back_id_crop_img=back_id_crop_img,
            )

            raw_id_set = str(id_res.get("Set") or "")
            norm_id_set = normalize_set_name(raw_id_set)

            # 5. Post-ID Front Orientation Guard (preserving exact CW batch_geometry invariance!)
            if id_res["Card_Number"] != pre_cnum and id_res["Card_Number"] != "0":
                old_fw, old_fh = front_img.size
                front_img_2, front_rot_2, front_rsn_2 = vg.orient_front_card_image(
                    front_img=front_img,
                    back_rotation_angle=0,
                    set_name=norm_id_set,
                    subset_name=id_res["Subset"],
                    card_number=id_res["Card_Number"],
                    template_catalog=template_catalog,
                    reviewed_by_card=reviewed_by_card,
                )
                if front_rot_2 != 0:
                    front_img = front_img_2
                    cw_delta = int(pil_ccw_to_cw_fn(front_rot_2)) % 360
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

            set_name = norm_id_set
            cnum_str = id_res["Card_Number"]
            player_name = id_res["Player"]
            team_name = id_res["Team"]
            attr_str = id_res["Attributes"]
            chosen_sub = id_res["Subset"]
            valid_subsets = id_res["valid_subsets"]
            ocr_score = id_res["OCR_Confidence"]
            ocr_reasons = id_res["OCR_Signals"]
            tmpl_sim = id_res["Template_Similarity"]
            top3_str = id_res["Top_3_Template_Candidates"]
            matched_tmpl_front = id_res["Matched_Template_Front"]
            matched_tmpl_back = id_res["Matched_Template_Back"]
            needs_rev = id_res["Needs_Review"]

            checklist_pr_val = (
                print_run_map.get((set_name, chosen_sub, norm(cnum_str)))
                or print_run_map.get((set_name, chosen_sub, cnum_str))
                or print_run_map.get((raw_id_set, chosen_sub, norm(cnum_str)))
                or print_run_map.get((raw_id_set, chosen_sub, cnum_str))
                or ""
            )
            pr_val = "" if (canonical_subset_key(chosen_sub, set_name) == "BASE" or not checklist_pr_val) else checklist_pr_val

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

            # Stamp canonical Section-1 batch_geometry envelope metadata
            card_batch_geom["schema_version"] = 1
            card_batch_geom["sku"] = sku_str
            card_batch_geom["batch_name"] = batch_name
            card_batch_geom["holder_type"] = unit.holder_type
            card_batch_geom["scan_feed"] = str(card_batch_geom.get("scan_feed") or resolved_scan_feed)
            card_batch_geom["source_unit_type"] = unit.unit_type
            card_batch_geom["source_files"] = source_files_list
            if unit.single_sided:
                card_batch_geom["single_sided"] = True

            # 6. Pre-Grading with Pre-Rotation Geometry & Sidecar Persistence
            diag_path = vg.get_grading_diagnostics_path(
                sku=sku_str,
                target_type="batch",
                batch_name=batch_name,
                front_file=f_fname,
            )
            grade_info = _call_with_supported_kwargs(
                vg.estimate_card_pregrade,
                front_img,
                back_oriented,
                front_box=front_box_px,
                back_box=back_box_px,
                batch_geometry=card_batch_geom,
                diagnostics_path=diag_path,
                sku=sku_str,
                front_file=f_fname,
                back_file=b_fname,
                front_patch_tokens=id_res.get("front_patch_tokens"),
                card_meta={"set_name": set_name, "subset": chosen_sub},
            )

            # 7. Background Atomic Image Saving (Lossless PNG for png_pair, high-quality JPEG for others)
            def _save_card_images_bg(f_im, b_im, fb, bb, fp: Path, bp: Path, cp: Path, save_ext: str):
                try:
                    if save_ext == ".png":
                        _atomic_save_pil_image(f_im, fp, fmt="PNG", compress_level=6)
                        _atomic_save_pil_image(b_im, bp, fmt="PNG", compress_level=6)
                    else:
                        _atomic_save_pil_image(f_im, fp, fmt="JPEG", quality=94)
                        _atomic_save_pil_image(b_im, bp, fmt="JPEG", quality=94)
                    c_im = vg.build_corners_inspection_sheet(f_im, b_im, front_box=fb, back_box=bb)
                    _atomic_save_pil_image(c_im, cp, fmt="JPEG", quality=92)
                except Exception:
                    pass

            pending_save_futures.append(
                io_pool.submit(
                    _save_card_images_bg,
                    front_img,
                    back_oriented,
                    front_box_px,
                    back_box_px,
                    out_dir / f_fname,
                    out_dir / b_fname,
                    out_dir / c_fname,
                    out_ext,
                )
            )
            if len(pending_save_futures) > 6:
                try:
                    pending_save_futures.pop(0).result(timeout=30)
                except Exception:
                    pass

            base_rec = {
                "Scan_Order": str(already_done_cnt + idx),
                "SKU": sku_str,
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Needs_Review": "True" if needs_rev else "False",
                "Set": set_name,
                "Subset_Parallel": chosen_sub,
                "Card_Number": f"#{cnum_str}",
                "Player": player_name,
                "Team": team_name,
                "Print_Run": format_print_run(pr_val),
                "Attributes": attr_str,
                "Copy_Number": str(copy_num),
                **grade_info,
                "Raw_Price": "",
                "Valuation_Source": "Uncomped",
                "Min_Sale_Price": "",
                "Rec_Sale_Price": "",
                "PSA_9_Price": "",
                "BGS_9_5_Price": "",
                "PSA_10_Price": "",
                "Est_Graded_PSA": "",
                "Est_Graded_BGS": "",
                "EV_PSA": "",
                "EV_BGS": "",
                "Best_Grader": "RAW",
                "Max_Net_Gain": "",
                "Recommended_Action": "LIST RAW",
                "Template_Similarity": f"{tmpl_sim:.3f}",
                "Top_3_Template_Candidates": top3_str,
                "Valid_Checklist_Subsets": " | ".join(valid_subsets[:20]),
                "OCR_Confidence": str(ocr_score),
                "OCR_Signals": ocr_reasons,
                "Front_File": f_fname,
                "Back_File": b_fname,
                "Corners_File": c_fname,
                "Matched_Template_Front": matched_tmpl_front,
                "Matched_Template_Back": matched_tmpl_back,
                "Source_Batch": batch_name,
                "Source_PDF": unit.source_key,
                "Date_Added": now_str,
                "Label_Printed": "False",
                "Manual_Override": "",
            }
            roi_info = compute_tier_aware_roi_and_recommendation(
                base_rec,
                tiers_data=tiers_data_batch,
                pricing_cfg=pricing_cfg_batch,
            )
            base_rec.update(roi_info)
            records.append(base_rec)
            batch_geometry_manifest[sku_str] = card_batch_geom
            processed_unit_map[unit.source_key.lower()] = sku_str

            # Stream cards live to Uncommitted Batches
            if total_units <= 600 or idx % 2 == 0 or idx == total_units:
                for fut in pending_save_futures:
                    try:
                        fut.result(timeout=30)
                    except Exception:
                        pass
                pending_save_futures.clear()
                _flush_batch_state_preserving_user_edits(force_final=False)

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
        try:
            vg._flush_border_sig_cache(force=True)
        except Exception:
            pass
        try:
            flush_neural_embeddings_if_dirty()
        except Exception:
            pass

    _flush_batch_state_preserving_user_edits(force_final=True)
    manifest_df = pd.DataFrame(records, columns=BATCH_MANIFEST_COLUMNS)
    if "Set" in manifest_df.columns and not manifest_df.empty:
        manifest_df["Set"] = manifest_df["Set"].map(normalize_set_name)
    return out_dir, manifest_df
