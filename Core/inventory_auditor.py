from __future__ import annotations

"""
Core/inventory_auditor.py — Read-Only Inventory ↔ `_My_Collection` ↔ `Scanner_Prototypes`
Integrity Auditor and Safe Selective Repair Engine.

Provides:
  - `run_inventory_audit(...)` (`GET /api/dev/inventory-audit`)
  - `repair_inventory_audit(...)` (`POST /api/dev/inventory-audit/repair`)
  - Shared card+scan signature & strict `[SKU]` disk ownership helpers used by
    `tools/dedupe_stadium_club_batch.py`.
"""

from collections import defaultdict
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any, Optional
import uuid

import numpy as np
import pandas as pd

import Core.config as _cfg
import Core.database as _db
from Core.graded_cards import graded_group_key

__version__ = "0.25.0"

VALID_REPAIR_ACTIONS = (
    "rename_mismatched_files",
    "quarantine_orphan_images",
    "remove_ghost_duplicates",
    "reunite_and_remove_ghost_duplicates",
    "purge_orphan_prototypes",
)

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
_ANY_EXT_UNIFIED_RE = re.compile(
    r"^\[([^\]]+)\]_\[([^\]]+)\]_\[#?([^\]]+)\]_\[([^\]]+)\]_\[([^\]]+)\]_([FBC])\.[A-Za-z0-9]+$",
    re.IGNORECASE,
)
_BRACKET_SKU_SIDE_RE = re.compile(r"_\[(\d{5,12})\]_([FBC])\.[A-Za-z0-9]+$", re.IGNORECASE)
_BRACKET_SKU_ANY_RE = re.compile(r"\[(\d{5,12})\]", re.IGNORECASE)
_PLAIN_SKU_SIDE_RE = re.compile(r"(?:^|_)(\d{5,12})_([FBC])\.[A-Za-z0-9]+$", re.IGNORECASE)
_SIDE_SUFFIX_RE = re.compile(r"_([FBC])\.[A-Za-z0-9]+$", re.IGNORECASE)


def _resolve_runtime_paths(
    *,
    inventory_file: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    journal_file: Optional[Path | str] = None,
    cache_dir: Optional[Path | str] = None,
) -> dict[str, Path]:
    """
    Resolves canonical 3-drive paths dynamically at call time so env overrides,
    pytest monkeypatches on `Core.config` / `Core.database`, and explicit kwargs
    all apply cleanly without ever touching live production directories during tests.
    """
    cfg_base = Path(getattr(_cfg, "BASE_DIR", _cfg.get_live_base_dir()))
    cfg_set_lib = Path(getattr(_cfg, "SET_LIBRARY_ROOT", _cfg.get_live_set_library_root()))
    cfg_archive = Path(getattr(_cfg, "ARCHIVE_DIR", _cfg.ARCHIVE_DIR))

    res_reviewed = (
        Path(reviewed_dir)
        if reviewed_dir is not None
        else Path(
            getattr(_db, "REVIEWED_CARDS_DIR", getattr(_cfg, "REVIEWED_CARDS_DIR", cfg_set_lib / "_My_Collection"))
        )
    )
    res_inv = (
        Path(inventory_file)
        if inventory_file is not None
        else Path(
            getattr(
                _db,
                "INVENTORY_FILE",
                getattr(_cfg, "INVENTORY_FILE", cfg_base / "Data" / "Inventory_Management" / "Inventory.csv"),
            )
        )
    )

    if cache_dir is not None:
        res_cache = Path(cache_dir)
    else:
        res_cache = _cfg.resolve_sandbox_write_path(
            Path(getattr(_db, "CACHE_DIR", getattr(_cfg, "CACHE_DIR", cfg_base / "Cache")))
        )
        if cfg_base != _cfg._INITIAL_BASE_DIR and res_cache == _cfg._INITIAL_BASE_DIR / "Cache":
            res_cache = _cfg.resolve_sandbox_write_path(cfg_base / "Cache")
        # If inventory_file was explicitly overridden to an isolated temp dir while base_dir wasn't rebound,
        # derive cache_dir alongside inventory_file's root so quarantine/prototypes stay isolated.
        if inventory_file is not None and not _is_path_under_dir(res_inv, cfg_base):
            if res_inv.parent.name == "Inventory_Management" and res_inv.parent.parent.name == "Data":
                res_cache = res_inv.parent.parent.parent / "Cache"
            else:
                res_cache = res_inv.parent / "Cache"

    res_proto = Path(prototypes_dir) if prototypes_dir is not None else (res_cache / "Scanner_Prototypes")
    res_journal = Path(journal_file) if journal_file is not None else (res_inv.parent / "commit_history.json")

    return {
        "base_dir": cfg_base,
        "set_lib_dir": cfg_set_lib,
        "archive_dir": cfg_archive,
        "inventory_file": res_inv,
        "reviewed_dir": res_reviewed,
        "cache_dir": res_cache,
        "prototypes_dir": res_proto,
        "journal_file": res_journal,
    }


def _is_path_under_dir(child: Path, parent: Path) -> bool:
    try:
        return Path(child).resolve().is_relative_to(Path(parent).resolve())
    except Exception:
        return False


def _clear_readonly(path: Path) -> None:
    try:
        if path.exists():
            os.chmod(path, stat.S_IWRITE)
    except Exception:
        pass


def _safe_move_file(src: Path, dst: Path) -> bool:
    src_p = Path(src)
    dst_p = Path(dst)
    if not src_p.is_file():
        return False
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    try:
        same_resolved = src_p.resolve() == dst_p.resolve()
    except Exception:
        same_resolved = False

    # Handle case-only rename on case-insensitive Windows filesystems via temp hop
    if same_resolved:
        if src_p.name == dst_p.name:
            return True
        tmp_hop = src_p.with_name(f"{src_p.stem}.__case_tmp_{uuid.uuid4().hex[:8]}{src_p.suffix}")
        try:
            _clear_readonly(src_p)
            os.replace(str(src_p), str(tmp_hop))
            os.replace(str(tmp_hop), str(dst_p))
            return dst_p.is_file()
        except Exception:
            if tmp_hop.is_file() and not src_p.exists():
                try:
                    os.replace(str(tmp_hop), str(src_p))
                except Exception:
                    pass
            return False

    try:
        return bool(_db._safe_move_file_overwrite(src_p, dst_p))
    except Exception:
        try:
            _clear_readonly(src_p)
            if dst_p.exists():
                _clear_readonly(dst_p)
                dst_p.unlink()
            shutil.move(str(src_p), str(dst_p))
            return dst_p.is_file()
        except Exception:
            return False


def _prune_empty_dirs_under(target_dir: Path, stop_at: Path) -> None:
    try:
        cur = Path(target_dir).resolve()
        root = Path(stop_at).resolve()
        while cur != root and cur.is_relative_to(root):
            if cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir()
                cur = cur.parent
            else:
                break
    except Exception:
        pass


def _create_inventory_backup(inv_file: Path) -> Path:
    """Writes a timestamped `Inventory.<YYYYMMDD_HHMMSS>.bak.csv` atomically before mutation."""
    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak_path = inv_file.with_name(f"{inv_file.stem}.{ts_str}.bak.csv")
    if bak_path.exists():
        bak_path = inv_file.with_name(f"{inv_file.stem}.{ts_str}_{int(time.time() * 1000) % 1000:03d}.bak.csv")
    orig_bytes = inv_file.read_bytes() if inv_file.is_file() else b""
    _cfg.atomic_write_bytes(bak_path, lambda tmp_p: tmp_p.write_bytes(orig_bytes))
    return bak_path


def _parse_card_filename_any_ext(filename: str) -> Optional[dict[str, Any]]:
    """
    Parses `[Set]_[Subset]_[#CardNumber]_[Player]_[SKU]_{F|B|C}.ext` using
    `Core.config.parse_unified_card_filename` first, falling back to a matching
    pattern for `.webp`/`.bmp`/`.tif`/`.tiff` extensions if needed.
    """
    fn = Path(filename).name
    parsed = _cfg.parse_unified_card_filename(fn)
    if parsed is not None:
        return parsed
    m = _ANY_EXT_UNIFIED_RE.match(fn)
    if not m:
        return None
    s_raw, sub_raw, cn_raw, p_raw, id_raw, side_raw = m.groups()
    is_tmpl = id_raw.upper().startswith("TCDB")
    return {
        "set": s_raw.replace("_", " ").strip(),
        "subset": sub_raw.replace("_", " ").strip() or "Base",
        "card_number": cn_raw.lstrip("#").strip(),
        "player": p_raw.replace("_", " ").strip(),
        "id_tag": id_raw,
        "is_template": is_tmpl,
        "cid": _cfg.normalize_numeric_tcdb_cid(id_raw) if is_tmpl else "",
        "sku": "" if is_tmpl else id_raw,
        "side": side_raw.upper(),
    }


def extract_sku_and_side_from_filename(filename: str) -> tuple[str, str]:
    """Extracts `(sku, side)` from canonical or legacy SKU-tagged image filenames."""
    fn = Path(filename).name
    parsed = _parse_card_filename_any_ext(fn)
    if isinstance(parsed, dict) and not parsed.get("is_template") and parsed.get("sku"):
        return str(parsed["sku"]).strip(), str(parsed.get("side") or "").upper()
    m_br = _BRACKET_SKU_SIDE_RE.search(fn)
    if m_br:
        return m_br.group(1).strip(), m_br.group(2).upper()
    m_pl = _PLAIN_SKU_SIDE_RE.search(fn)
    if m_pl:
        return m_pl.group(1).strip(), m_pl.group(2).upper()
    m_any = _BRACKET_SKU_ANY_RE.search(fn)
    m_side = _SIDE_SUFFIX_RE.search(fn)
    side_s = m_side.group(1).upper() if m_side else ""
    if m_any:
        return m_any.group(1).strip(), side_s
    return "", side_s


def _skus_match(sku_a: str, sku_b: str) -> bool:
    a = str(sku_a or "").strip()
    b = str(sku_b or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    if a.isdigit() and b.isdigit():
        return int(a) == int(b)
    return False


def file_belongs_to_sku(path: Path | str, row_sku: str) -> bool:
    """
    Enforces strict SKU ownership: a file with a bracketed/explicit `[OTHER_SKU]`
    tag belongs ONLY to `OTHER_SKU` and NEVER satisfies a different SKU row.
    """
    f_sku, _ = extract_sku_and_side_from_filename(Path(path).name)
    if f_sku:
        return _skus_match(f_sku, row_sku)
    return True


def _canon_single_numeric_or_token(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or s.lower() in ("nan", "none", "<na>"):
        return ""
    try:
        val = float(s)
        if math.isfinite(val):
            fmt = f"{val:.6f}".rstrip("0").rstrip(".")
            return "0" if fmt in ("", "-0") else fmt
    except Exception:
        pass
    return _cfg.norm(s)


def canonicalize_scan_metric(val: Any) -> str:
    """
    Canonicalizes numeric/ratio strings (`"0.98"` == `"0.980"`, `"9"` == `"9.0"`,
    `"52.0/48.0"` == `"52/48"`) while keeping `""` strictly distinct from `"0.0000"`.
    """
    s = str(val if val is not None else "").strip()
    if not s or s.lower() in ("nan", "none", "<na>"):
        return ""
    if "/" in s:
        parts = [_canon_single_numeric_or_token(p) for p in s.split("/")]
        return "/".join(parts)
    return _canon_single_numeric_or_token(s)


def build_card_scan_signature(row: dict[str, Any]) -> tuple[str, ...]:
    """
    Builds the 10-field normalized card + scan signature across Inventory rows:
      `(Source_Batch, norm_set, canonical_subset_key, norm_card_number, norm_player,
        norm_centering_lr, norm_centering_tb, norm_est_psa, norm_ocr_conf, norm_template_sim)`
    """
    sb = str(row.get("Source_Batch") or "").strip().lower()
    raw_set = str(row.get("Set") or "").strip()
    norm_set = _db.normalize_set_name(raw_set)
    raw_sub = str(row.get("Subset") or row.get("Subset_Parallel") or "Base").strip() or "Base"
    raw_cnum = str(row.get("Card Number") or row.get("Card_Number") or "0").strip().lstrip("#") or "0"
    raw_plr = str(row.get("Player") or "").strip()

    return (
        sb,
        _cfg.norm(norm_set),
        _cfg.canonical_subset_key(raw_sub, norm_set),
        _cfg.norm(raw_cnum),
        _cfg.norm(raw_plr),
        canonicalize_scan_metric(row.get("Centering_LR")),
        canonicalize_scan_metric(row.get("Centering_TB")),
        canonicalize_scan_metric(row.get("Est_PSA")),
        canonicalize_scan_metric(row.get("OCR_Confidence")),
        canonicalize_scan_metric(row.get("Template_Similarity")),
    )


def build_card_metrics_signature_no_batch(row: dict[str, Any]) -> tuple[str, ...]:
    """
    Builds the 9-field normalized card + scan metrics key (independent of `Source_Batch`):
      `(norm_set, canonical_subset_key, norm_card_number, norm_player,
        norm_centering_lr, norm_centering_tb, norm_est_psa, norm_ocr_conf, norm_template_sim)`
    """
    return build_card_scan_signature(row)[1:]


def _derive_reunited_target_path(
    orig_row: dict[str, Any],
    orig_sku: str,
    orig_c_path: Optional[Path],
    src_file_path: Path,
    side_tag: str,
    rev_dir: Path,
) -> Path:
    """Derives target `[Set]_[Subset]_[#Card]_[Player]_[orig_sku]_{F|B}.ext` matching `orig_c_path` stem."""
    side_u = side_tag.upper()
    ext = src_file_path.suffix.lower() if src_file_path.suffix.lower() in _IMAGE_EXTENSIONS else ".jpg"
    raw_set = str(orig_row.get("Set") or "").strip()
    norm_set = _db.normalize_set_name(raw_set) or "Unknown_Set"
    sub_s = str(orig_row.get("Subset") or "Base").strip() or "Base"
    cnum_s = str(orig_row.get("Card Number") or "0").strip().lstrip("#") or "0"
    plr_s = str(orig_row.get("Player") or "Unknown Player").strip() or "Unknown Player"

    target_dir = (
        orig_c_path.parent
        if (orig_c_path is not None and orig_c_path.parent.is_dir())
        else (rev_dir / _cfg.sanitize_filename_part(norm_set))
    )
    if orig_c_path is not None:
        m_c = re.match(r"^(.*_\[\d{5,12}\])_C\.[A-Za-z0-9]+$", orig_c_path.name, flags=re.IGNORECASE)
        if m_c:
            stem_with_sku = re.sub(r"_\[(\d{5,12})\]$", f"_[{orig_sku}]", m_c.group(1))
            return target_dir / f"{stem_with_sku}_{side_u}{ext}"

    build_ext = ext if ext in (".jpg", ".jpeg", ".png") else ".jpg"
    exp_f, exp_b, exp_c = _cfg.build_card_image_filenames(
        norm_set, sub_s, cnum_s, plr_s, orig_sku, ext=build_ext
    )
    chosen = {"F": exp_f, "B": exp_b, "C": exp_c}[side_u]
    if ext not in (".jpg", ".jpeg", ".png"):
        chosen = f"{Path(chosen).stem}{ext}"
    return target_dir / chosen


def detect_split_asset_duplicates(
    row_asset_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Detects Split-Asset Duplicates where legacy `Copy_Number` sync stole `_F` and `_B`
    onto re-committed duplicate SKUs while leaving `_C` on the original SKUs:
      1. `exact_metrics`: shares normalized `(Set, Subset, Card Number, Player, Centering_LR,
         Centering_TB, Est_PSA, OCR_Confidence, Template_Similarity)` (+ graded key) where
         `original_sku` owns `_C` (missing `_F` and/or `_B`) and `duplicate_sku` owns `_F + _B`
         (without `_C` or newer SKU).
      2. `cross_batch_card_identity`: shares normalized `(Set, Subset, Card Number, Player)`
         (+ graded key) where `original_sku` owns `_C` only (missing `_F` and `_B`) while
         `duplicate_sku` owns `_F + _B` without `_C`.
    """
    paired_skus: set[str] = set()
    results: list[dict[str, Any]] = []

    def _sku_num(sk: str) -> int:
        s = str(sk or "").strip()
        return int(s) if s.isdigit() else 999999999

    def _record_pair(orig_rec: dict[str, Any], dup_rec: dict[str, Any], match_type: str) -> None:
        orig_row = orig_rec["row"]
        dup_row = dup_rec["row"]
        orig_sku = orig_rec["sku"]
        dup_sku = dup_rec["sku"]
        orig_pl = _db.resolve_print_label_value(orig_row)
        dup_pl = _db.resolve_print_label_value(dup_row)
        preserved_pl = "No" if (orig_pl == "No" or dup_pl == "No") else orig_pl

        orig_c: Optional[Path] = orig_rec["actual_c"]
        dup_f: Optional[Path] = dup_rec["actual_f"]
        dup_b: Optional[Path] = dup_rec["actual_b"]

        results.append(
            {
                "original_sku": orig_sku,
                "duplicate_sku": dup_sku,
                "set": orig_rec["norm_set"],
                "subset": orig_rec["subset"],
                "card_number": orig_rec["card_number"],
                "player": orig_rec["player"],
                "source_batch": str(orig_row.get("Source_Batch") or dup_row.get("Source_Batch") or "").strip(),
                "duplicate_source_batch": str(dup_row.get("Source_Batch") or "").strip(),
                "original_c_file": orig_c.name if orig_c is not None else "",
                "stolen_f_file": dup_f.name if dup_f is not None else "",
                "stolen_b_file": dup_b.name if dup_b is not None else "",
                "original_c_path": str(orig_c) if orig_c is not None else "",
                "stolen_f_path": str(dup_f) if dup_f is not None else "",
                "stolen_b_path": str(dup_b) if dup_b is not None else "",
                "original_print_label": orig_pl,
                "duplicate_print_label": dup_pl,
                "preserved_print_label": preserved_pl,
                "match_type": match_type,
            }
        )
        paired_skus.add(orig_sku)
        paired_skus.add(dup_sku)

    # Tier 1: Exact 9-field card + scan metrics match
    metrics_groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for rec in row_asset_records:
        if not rec["sku"] or rec["is_graded"]:
            continue
        m_key = (build_card_metrics_signature_no_batch(rec["row"]), graded_group_key(rec["row"]))
        metrics_groups[m_key].append(rec)

    for _m_key, members in metrics_groups.items():
        if len(members) < 2:
            continue
        orig_cands = sorted(
            [
                m
                for m in members
                if m["sku"] not in paired_skus
                and m["actual_c"] is not None
                and (m["actual_f"] is None or m["actual_b"] is None)
            ],
            key=lambda x: _sku_num(x["sku"]),
        )
        dup_cands = sorted(
            [
                m
                for m in members
                if m["sku"] not in paired_skus
                and m["actual_f"] is not None
                and m["actual_b"] is not None
            ],
            key=lambda x: (0 if x["actual_c"] is None else 1, _sku_num(x["sku"])),
        )
        for orig_m in orig_cands:
            if orig_m["sku"] in paired_skus:
                continue
            for dup_m in dup_cands:
                if dup_m["sku"] in paired_skus or _skus_match(orig_m["sku"], dup_m["sku"]):
                    continue
                if dup_m["actual_c"] is not None and _sku_num(dup_m["sku"]) <= _sku_num(orig_m["sku"]):
                    continue
                _record_pair(orig_m, dup_m, "exact_metrics")
                break

    # Tier 2: Cross-batch / re-scored same-card split-asset match (`_C` only vs `_F + _B` without `_C`)
    identity_groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for rec in row_asset_records:
        if not rec["sku"] or rec["sku"] in paired_skus or rec["is_graded"]:
            continue
        id_key = (
            _cfg.norm(rec["norm_set"]),
            _cfg.canonical_subset_key(rec["subset"], rec["norm_set"]),
            _cfg.norm(rec["card_number"]),
            _cfg.norm(rec["player"]),
            graded_group_key(rec["row"]),
        )
        identity_groups[id_key].append(rec)

    for _id_key, members in identity_groups.items():
        if len(members) < 2:
            continue
        orig_cands = sorted(
            [
                m
                for m in members
                if m["sku"] not in paired_skus
                and m["actual_c"] is not None
                and m["actual_f"] is None
                and m["actual_b"] is None
            ],
            key=lambda x: _sku_num(x["sku"]),
        )
        dup_cands = sorted(
            [
                m
                for m in members
                if m["sku"] not in paired_skus
                and m["actual_f"] is not None
                and m["actual_b"] is not None
                and m["actual_c"] is None
            ],
            key=lambda x: _sku_num(x["sku"]),
        )
        for orig_m in orig_cands:
            if orig_m["sku"] in paired_skus:
                continue
            for dup_m in dup_cands:
                if dup_m["sku"] in paired_skus or _skus_match(orig_m["sku"], dup_m["sku"]):
                    continue
                _record_pair(orig_m, dup_m, "cross_batch_card_identity")
                break

    return results


def _index_collection_directory(
    reviewed_dir: Path,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], Path]]:
    """
    Scans `reviewed_dir` (`_My_Collection`) once, skipping hidden/quarantine folders,
    returning `(all_file_entries, sku_side_map)`.
    """
    entries: list[dict[str, Any]] = []
    sku_side_map: dict[tuple[str, str], Path] = {}
    if not reviewed_dir.is_dir():
        return entries, sku_side_map

    for root_str, dirs, files in os.walk(reviewed_dir):
        # Prune hidden and quarantine folders in-place
        dirs[:] = [
            d
            for d in sorted(dirs)
            if not d.startswith(".")
            and not d.lower().startswith("_quarantine")
            and not d.lower().startswith("quarantine")
            and d.lower() != "orphan_collection_quarantine"
        ]
        root_p = Path(root_str)
        parts_rel = root_p.relative_to(reviewed_dir).parts if root_p != reviewed_dir else ()
        in_raw_originals = "_Raw_Originals" in parts_rel

        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fp = root_p / fname
            if fp.suffix.lower() not in _IMAGE_EXTENSIONS:
                continue
            f_sku, f_side = extract_sku_and_side_from_filename(fname)
            try:
                rel_posix = fp.relative_to(reviewed_dir).as_posix()
            except Exception:
                rel_posix = fname

            entries.append(
                {
                    "path": fp,
                    "rel_posix": rel_posix,
                    "filename": fname,
                    "set_folder": parts_rel[0] if parts_rel else "",
                    "sku": f_sku,
                    "side": f_side,
                    "in_raw_originals": in_raw_originals,
                }
            )

            if not in_raw_originals and f_sku and f_side in ("F", "B", "C"):
                for sk_key in ({f_sku, f"{int(f_sku):07d}"} if f_sku.isdigit() else {f_sku}):
                    existing = sku_side_map.get((sk_key, f_side))
                    if existing is None or (
                        fp.suffix.lower() == ".png" and existing.suffix.lower() != ".png"
                    ):
                        sku_side_map[(sk_key, f_side)] = fp

    return entries, sku_side_map


def resolve_row_owned_image(
    row: dict[str, Any],
    side: str,
    reviewed_dir: Path,
    sku_side_map: dict[tuple[str, str], Path],
) -> Optional[Path]:
    """
    Resolves the actual on-disk `_My_Collection` image for `(row, side)` (`"F"`, `"B"`, `"C"`),
    enforcing strict `[SKU]` ownership so a file tagged `_[OTHER_SKU]_` never matches `row`.
    """
    sku_s = str(row.get("SKU") or "").strip()
    col_map = {"F": "Front_File", "B": "Back_File", "C": "Corners_File"}
    col_name = col_map[side.upper()]
    col_fname = str(row.get(col_name) or "").strip()

    raw_set = str(row.get("Set") or "").strip()
    norm_set = _db.normalize_set_name(raw_set)
    cand_sets: list[str] = []
    for s in (norm_set, raw_set):
        if s and s not in cand_sets:
            cand_sets.append(s)

    if col_fname:
        clean_name = Path(col_fname).name
        for s_name in cand_sets:
            cand_p = reviewed_dir / _cfg.sanitize_filename_part(s_name) / clean_name
            if cand_p.is_file() and file_belongs_to_sku(cand_p, sku_s):
                return cand_p

    if sku_s:
        direct = sku_side_map.get((sku_s, side.upper()))
        if direct is None and sku_s.isdigit():
            direct = sku_side_map.get((f"{int(sku_s):07d}", side.upper()))
        if direct is not None and direct.is_file() and file_belongs_to_sku(direct, sku_s):
            return direct

    return None


def row_owns_real_collection_image(
    row: dict[str, Any],
    reviewed_dir: Path,
    sku_side_map: Optional[dict[tuple[str, str], Path]] = None,
) -> bool:
    """Returns True iff `row` owns at least one real `_F` or `_B` image on disk in `_My_Collection`."""
    idx_map = sku_side_map if sku_side_map is not None else _index_collection_directory(reviewed_dir)[1]
    return (
        resolve_row_owned_image(row, "F", reviewed_dir, idx_map) is not None
        or resolve_row_owned_image(row, "B", reviewed_dir, idx_map) is not None
    )


def _read_inventory_raw_df(inv_file: Path) -> pd.DataFrame:
    if not inv_file.is_file():
        return pd.DataFrame(columns=_db.EFFECTIVE_INVENTORY_COLUMNS)
    try:
        df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    except Exception:
        return pd.DataFrame(columns=_db.EFFECTIVE_INVENTORY_COLUMNS)
    if "Subset_Parallel" in df.columns and "Subset" not in df.columns:
        df.rename(columns={"Subset_Parallel": "Subset"}, inplace=True)
    if "Card_Number" in df.columns and "Card Number" not in df.columns:
        df.rename(columns={"Card_Number": "Card Number"}, inplace=True)
    if "Print_Run" in df.columns and "Print Run" not in df.columns:
        df.rename(columns={"Print_Run": "Print Run"}, inplace=True)
    return df


def _read_journal_entries(journal_file: Path) -> list[dict[str, Any]]:
    if not journal_file.is_file():
        return []
    try:
        raw = json.loads(journal_file.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            items = raw.get("commits") or raw.get("entries") or []
            return [x for x in items if isinstance(x, dict)]
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)]
    except Exception:
        pass
    return []


def _extract_entry_skus(entry: dict[str, Any]) -> list[str]:
    out: list[str] = []
    raw_single = entry.get("sku")
    if raw_single is not None and str(raw_single).strip():
        out.append(str(raw_single).strip())
    raw_multi = entry.get("skus")
    if isinstance(raw_multi, (list, tuple, set)):
        for v in raw_multi:
            sv = str(v or "").strip()
            if sv and sv not in out:
                out.append(sv)
    elif isinstance(raw_multi, str) and raw_multi.strip():
        for part in re.split(r"[,;\s]+", raw_multi.strip()):
            if part and part not in out:
                out.append(part)
    return out


def _audit_orphan_prototypes(
    prototypes_dir: Path,
    journal_file: Path,
    live_skus: set[str],
    inv_set_subset_pairs: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """
    Audits `Scanner_Prototypes` (`prototypes_meta.json`, image files, and `commit_history.json`)
    for orphan entries absent from `Inventory.csv`.
    """
    orphans: list[dict[str, Any]] = []
    meta_path = prototypes_dir / "prototypes_meta.json"

    # Build map of orphaned commit_history scanner_prototypes where ALL commit SKUs are absent
    # AND no remaining row in Inventory.csv matches (Set, Subset).
    journal_orphan_specs: list[tuple[str, str, str, list[str]]] = []
    for je in _read_journal_entries(journal_file):
        j_skus = [str(s).strip() for s in (je.get("skus") or []) if str(s or "").strip()]
        if not j_skus:
            continue
        if any(sk in live_skus for sk in j_skus):
            continue
        for sp in je.get("scanner_prototypes") or []:
            if not isinstance(sp, dict):
                continue
            sp_set = _db.normalize_set_name(sp.get("set_name") or sp.get("Set") or "")
            sp_sub = str(sp.get("subset_name") or sp.get("Subset") or "").strip()
            sp_src = str(sp.get("scanner_source") or "").strip()
            if not sp_set or not sp_sub:
                continue
            pair_key = (_cfg.norm(sp_set), _cfg.canonical_subset_key(sp_sub, sp_set))
            if pair_key not in inv_set_subset_pairs:
                journal_orphan_specs.append((sp_set, sp_sub, sp_src, j_skus))

    if meta_path.is_file():
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            proto_list = payload.get("prototypes", []) if isinstance(payload, dict) else []
        except Exception:
            proto_list = []

        for idx, entry in enumerate(proto_list):
            if not isinstance(entry, dict):
                continue
            s_name = str(entry.get("set_name") or "").strip()
            sub_name = str(entry.get("subset_name") or "Base").strip() or "Base"
            src_name = str(entry.get("scanner_source") or "").strip()
            sample_count = int(entry.get("sample_count", 1) or 1)
            entry_skus = _extract_entry_skus(entry)

            norm_s = _db.normalize_set_name(s_name)
            pair_key = (_cfg.norm(norm_s), _cfg.canonical_subset_key(sub_name, norm_s))

            reason = ""
            orphan_skus: list[str] = []

            # (a) Explicit sku / skus in prototypes_meta.json with NONE in Inventory.csv
            if entry_skus and not any(sk in live_skus for sk in entry_skus):
                reason = "prototype_skus_absent_from_inventory"
                orphan_skus = list(entry_skus)

            # (c) Commit journal entry whose SKUs are all absent and (Set, Subset) absent
            if not reason and journal_orphan_specs:
                for j_set, j_sub, j_src, j_skus in journal_orphan_specs:
                    if (
                        _cfg.norm(norm_s) == _cfg.norm(j_set)
                        and _cfg.canonical_subset_key(sub_name, norm_s)
                        == _cfg.canonical_subset_key(j_sub, j_set)
                        and (not j_src or not src_name or j_src.lower() == src_name.lower())
                    ):
                        reason = "commit_journal_skus_absent_from_inventory"
                        orphan_skus = list(j_skus)
                        break

            # (d) Zero matching (Set, Subset) rows in Inventory.csv
            if not reason and pair_key not in inv_set_subset_pairs:
                reason = "no_matching_set_subset_in_inventory"
                orphan_skus = [sk for sk in entry_skus if sk not in live_skus]

            if reason:
                orphans.append(
                    {
                        "index": idx,
                        "set_name": s_name,
                        "subset_name": sub_name,
                        "scanner_source": src_name,
                        "sample_count": sample_count,
                        "orphan_skus": orphan_skus,
                        "file_path": str(meta_path),
                        "reason": reason,
                    }
                )

    # (b) Any image file inside Scanner_Prototypes whose [SKU] does not exist in Inventory.csv
    if prototypes_dir.is_dir():
        for root_str, dirs, files in os.walk(prototypes_dir):
            dirs[:] = [
                d
                for d in sorted(dirs)
                if not d.startswith(".") and not d.lower().startswith("quarantine")
            ]
            root_p = Path(root_str)
            for fname in sorted(files):
                fp = root_p / fname
                if fp.suffix.lower() not in _IMAGE_EXTENSIONS:
                    continue
                f_sku, _ = extract_sku_and_side_from_filename(fname)
                parsed = _parse_card_filename_any_ext(fname)
                p_set = str(parsed.get("set") or "") if isinstance(parsed, dict) else ""
                p_sub = str(parsed.get("subset") or "") if isinstance(parsed, dict) else ""

                is_img_orphan = False
                img_reason = ""
                if f_sku and f_sku not in live_skus:
                    is_img_orphan = True
                    img_reason = "prototype_image_sku_absent_from_inventory"
                elif not f_sku and p_set:
                    norm_ps = _db.normalize_set_name(p_set)
                    if (_cfg.norm(norm_ps), _cfg.canonical_subset_key(p_sub or "Base", norm_ps)) not in inv_set_subset_pairs:
                        is_img_orphan = True
                        img_reason = "prototype_image_set_absent_from_inventory"

                if is_img_orphan:
                    orphans.append(
                        {
                            "index": None,
                            "set_name": p_set,
                            "subset_name": p_sub,
                            "scanner_source": "prototype_image",
                            "sample_count": 1,
                            "orphan_skus": [f_sku] if f_sku else [],
                            "file_path": str(fp),
                            "reason": img_reason,
                        }
                    )

    return orphans


def run_inventory_audit(
    *,
    inventory_file: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    journal_file: Optional[Path | str] = None,
    cache_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Read-only comprehensive audit cross-checking every row in `Inventory.csv` against
    `_My_Collection` (`reviewed_dir`) and `Scanner_Prototypes` (`prototypes_dir`).
    Never mutates files on disk.
    """
    rt = _resolve_runtime_paths(
        inventory_file=inventory_file,
        reviewed_dir=reviewed_dir,
        prototypes_dir=prototypes_dir,
        journal_file=journal_file,
        cache_dir=cache_dir,
    )
    inv_path = rt["inventory_file"]
    rev_dir = rt["reviewed_dir"]
    proto_dir = rt["prototypes_dir"]
    j_path = rt["journal_file"]

    df = _read_inventory_raw_df(inv_path)
    col_entries, sku_side_map = _index_collection_directory(rev_dir)

    live_skus: set[str] = set()
    referenced_names_low: set[str] = set()
    referenced_rel_low: set[str] = set()
    inv_set_subset_pairs: set[tuple[str, str]] = set()

    missing_images: list[dict[str, Any]] = []
    missing_corners_non_critical: list[dict[str, Any]] = []
    filename_mismatches: list[dict[str, Any]] = []
    sig_groups: dict[tuple[str, ...], list[tuple[int, dict[str, Any], bool]]] = defaultdict(list)
    row_asset_records: list[dict[str, Any]] = []

    for row_idx, row_ser in df.iterrows():
        row = row_ser.to_dict()
        sku_s = str(row.get("SKU") or "").strip()
        raw_set = str(row.get("Set") or "").strip()
        norm_set = _db.normalize_set_name(raw_set) or "Unknown_Set"
        sub_s = str(row.get("Subset") or "Base").strip() or "Base"
        cnum_s = str(row.get("Card Number") or "0").strip().lstrip("#") or "0"
        plr_s = str(row.get("Player") or "Unknown Player").strip() or "Unknown Player"
        sb_s = str(row.get("Source_Batch") or "").strip()
        f_col = str(row.get("Front_File") or "").strip()
        b_col = str(row.get("Back_File") or "").strip()
        c_col = str(row.get("Corners_File") or "").strip()

        if sku_s:
            live_skus.add(sku_s)
            if sku_s.isdigit():
                live_skus.add(f"{int(sku_s):07d}")

        if raw_set or norm_set:
            inv_set_subset_pairs.add(
                (_cfg.norm(norm_set), _cfg.canonical_subset_key(sub_s, norm_set))
            )

        s_folder_low = _cfg.sanitize_filename_part(norm_set).lower()
        for fn_ref in (f_col, b_col, c_col):
            if fn_ref:
                # Only treat untagged or self-tagged references as valid references
                ref_sku, _ = extract_sku_and_side_from_filename(fn_ref)
                if not ref_sku or _skus_match(ref_sku, sku_s):
                    fn_low = Path(fn_ref).name.lower()
                    referenced_names_low.add(fn_low)
                    referenced_rel_low.add(f"{s_folder_low}/{fn_low}")

        actual_f = resolve_row_owned_image(row, "F", rev_dir, sku_side_map)
        actual_b = resolve_row_owned_image(row, "B", rev_dir, sku_side_map)
        actual_c = resolve_row_owned_image(row, "C", rev_dir, sku_side_map)

        front_missing = actual_f is None
        back_missing = actual_b is None
        is_graded = _db.is_card_graded(row)
        corners_missing = (not is_graded) and (actual_c is None)

        # 1. Missing Images (critical _F / _B vs non-critical Stage-1 Fast ID _C)
        if front_missing or back_missing:
            missing_images.append(
                {
                    "sku": sku_s,
                    "set": norm_set,
                    "subset": sub_s,
                    "card_number": cnum_s,
                    "player": plr_s,
                    "source_batch": sb_s,
                    "front_file": f_col,
                    "back_file": b_col,
                    "corners_file": c_col,
                    "front_missing": front_missing,
                    "back_missing": back_missing,
                    "corners_missing": corners_missing,
                    "severity": "critical",
                }
            )
        elif corners_missing:
            missing_corners_non_critical.append(
                {
                    "sku": sku_s,
                    "set": norm_set,
                    "subset": sub_s,
                    "card_number": cnum_s,
                    "player": plr_s,
                    "source_batch": sb_s,
                    "front_file": f_col,
                    "back_file": b_col,
                    "corners_file": c_col,
                    "front_missing": False,
                    "back_missing": False,
                    "corners_missing": True,
                    "severity": "non_critical",
                }
            )

        # 2. Filename vs. CSV Metadata Mismatches
        expected_dir = rev_dir / _cfg.sanitize_filename_part(norm_set)
        for side_tag, actual_p, csv_col_val in (
            ("F", actual_f, f_col),
            ("B", actual_b, b_col),
            ("C", actual_c, c_col),
        ):
            if actual_p is None:
                continue
            ext_for_build = actual_p.suffix.lower() if actual_p.suffix.lower() in (".jpg", ".jpeg", ".png") else ".jpg"
            exp_f, exp_b, exp_c = _cfg.build_card_image_filenames(
                norm_set, sub_s, cnum_s, plr_s, sku_s, ext=ext_for_build
            )
            exp_fname = {"F": exp_f, "B": exp_b, "C": exp_c}[side_tag]
            if side_tag == "C" and actual_p.suffix.lower() == ".png":
                # Note: build_card_image_filenames always emits `_C.jpg`
                exp_fname = exp_c
            expected_p = expected_dir / exp_fname

            act_parsed = _parse_card_filename_any_ext(actual_p.name)
            exp_parsed = _parse_card_filename_any_ext(exp_fname)

            mismatched_fields: list[str] = []
            if act_parsed is None or exp_parsed is None:
                mismatched_fields.append("filename_format")
            else:
                if _cfg.norm(act_parsed["set"]) != _cfg.norm(exp_parsed["set"]):
                    mismatched_fields.append("set")
                if _cfg.norm(act_parsed["subset"]) != _cfg.norm(exp_parsed["subset"]):
                    mismatched_fields.append("subset")
                if _cfg.norm(act_parsed["card_number"]) != _cfg.norm(exp_parsed["card_number"]):
                    mismatched_fields.append("card_number")
                if _cfg.norm(act_parsed["player"]) != _cfg.norm(exp_parsed["player"]):
                    mismatched_fields.append("player")
                if not _skus_match(act_parsed.get("sku", ""), exp_parsed.get("sku", "")):
                    mismatched_fields.append("sku")

            try:
                wrong_folder = actual_p.parent.resolve() != expected_dir.resolve()
            except Exception:
                wrong_folder = _cfg.norm(actual_p.parent.name) != _cfg.norm(expected_dir.name)
            if wrong_folder and "set_folder" not in mismatched_fields:
                mismatched_fields.append("set_folder")

            if csv_col_val and Path(csv_col_val).name.lower() != actual_p.name.lower():
                mismatched_fields.append("csv_filename")

            if mismatched_fields:
                filename_mismatches.append(
                    {
                        "sku": sku_s,
                        "side": side_tag,
                        "current_filename": actual_p.name,
                        "expected_filename": exp_fname,
                        "current_path": str(actual_p),
                        "expected_path": str(expected_p),
                        "mismatched_fields": mismatched_fields,
                        "csv": {
                            "set": norm_set,
                            "subset": sub_s,
                            "card_number": cnum_s,
                            "player": plr_s,
                            "sku": sku_s,
                        },
                        "filename": {
                            "set": act_parsed["set"] if act_parsed else "",
                            "subset": act_parsed["subset"] if act_parsed else "",
                            "card_number": act_parsed["card_number"] if act_parsed else "",
                            "player": act_parsed["player"] if act_parsed else "",
                            "sku": act_parsed["sku"] if act_parsed else extract_sku_and_side_from_filename(actual_p.name)[0],
                        },
                    }
                )

        # 4. Collect signature group entry (real_image = owns _F or _B on disk) & split-asset record
        owns_real_img = (actual_f is not None) or (actual_b is not None)
        sig_key = build_card_scan_signature(row)
        sig_groups[sig_key].append((int(row_idx), row, owns_real_img))
        row_asset_records.append(
            {
                "row_idx": int(row_idx),
                "row": row,
                "sku": sku_s,
                "norm_set": norm_set,
                "subset": sub_s,
                "card_number": cnum_s,
                "player": plr_s,
                "is_graded": bool(is_graded),
                "actual_f": actual_f,
                "actual_b": actual_b,
                "actual_c": actual_c,
            }
        )

    # 3. Orphan Images in `_My_Collection`
    orphan_images: list[dict[str, Any]] = []
    total_collection_files = 0
    for item in col_entries:
        fp: Path = item["path"]
        fname = item["filename"]
        rel_posix = item["rel_posix"]
        f_sku = item["sku"]
        f_side = item["side"]
        in_raw_orig = item["in_raw_originals"]

        if in_raw_orig:
            if (f_sku and f_sku in live_skus) or (fname.lower() in referenced_names_low):
                continue
            is_orphan = True
        else:
            total_collection_files += 1
            if f_sku:
                is_orphan = f_sku not in live_skus
            else:
                is_orphan = (
                    rel_posix.lower() not in referenced_rel_low
                    and fname.lower() not in referenced_names_low
                )

        if not is_orphan:
            continue

        try:
            sz = int(fp.stat().st_size)
        except Exception:
            sz = 0

        orphan_images.append(
            {
                "sku": f_sku,
                "side": f_side,
                "filename": fname,
                "path": str(fp),
                "rel_path": rel_posix,
                "set_folder": item["set_folder"],
                "size_bytes": sz,
                "size_mb": round(sz / (1024.0 * 1024.0), 4),
            }
        )

    # 4a. Detect Split-Asset Duplicates FIRST so `_C`-owning original SKUs are NEVER misclassified
    # as imageless ghost rows!
    split_asset_duplicates = detect_split_asset_duplicates(row_asset_records)
    split_involved_skus: set[str] = set()
    for sp_item in split_asset_duplicates:
        split_involved_skus.add(sp_item["original_sku"])
        split_involved_skus.add(sp_item["duplicate_sku"])

    # 4b. Finalize Signature Duplicates (Imageless Ghost Rows vs Real Imaged Rows)
    signature_duplicates: list[dict[str, Any]] = []
    for _sig_key, members in sig_groups.items():
        if len(members) < 2:
            continue
        filtered_members = [
            m for m in members if str(m[1].get("SKU") or "").strip() not in split_involved_skus
        ]
        if len(filtered_members) < 2:
            continue
        real_rows = [m for m in filtered_members if m[2]]
        ghost_rows = [m for m in filtered_members if not m[2]]
        if not real_rows or not ghost_rows:
            continue

        # Prefer real row with Print Label == "No", then earliest numeric SKU
        def _real_rank(m_item: tuple[int, dict[str, Any], bool]) -> tuple[int, int]:
            r_d = m_item[1]
            is_no = 0 if _db.resolve_print_label_value(r_d) == "No" else 1
            sk = str(r_d.get("SKU") or "").strip()
            sk_num = int(sk) if sk.isdigit() else 999999999
            return (is_no, sk_num)

        real_sorted = sorted(real_rows, key=_real_rank)
        keeper_row = real_sorted[0][1]
        keeper_sku = str(keeper_row.get("SKU") or "").strip()
        keeper_pl = _db.resolve_print_label_value(keeper_row)
        any_group_no = (keeper_pl == "No") or any(
            _db.resolve_print_label_value(g[1]) == "No" for g in ghost_rows
        )

        for _, g_row, _ in ghost_rows:
            g_sku = str(g_row.get("SKU") or "").strip()
            g_pl = _db.resolve_print_label_value(g_row)
            preserved_pl = "No" if (any_group_no or g_pl == "No" or keeper_pl == "No") else keeper_pl
            norm_s = _db.normalize_set_name(g_row.get("Set") or keeper_row.get("Set") or "")
            signature_duplicates.append(
                {
                    "ghost_sku": g_sku,
                    "real_sku": keeper_sku,
                    "source_batch": str(g_row.get("Source_Batch") or keeper_row.get("Source_Batch") or "").strip(),
                    "set": norm_s,
                    "subset": str(g_row.get("Subset") or "Base").strip() or "Base",
                    "card_number": str(g_row.get("Card Number") or "0").strip().lstrip("#") or "0",
                    "player": str(g_row.get("Player") or "").strip(),
                    "centering_lr": str(g_row.get("Centering_LR") or "").strip(),
                    "centering_tb": str(g_row.get("Centering_TB") or "").strip(),
                    "est_psa": str(g_row.get("Est_PSA") or "").strip(),
                    "ocr_confidence": str(g_row.get("OCR_Confidence") or "").strip(),
                    "template_similarity": str(g_row.get("Template_Similarity") or "").strip(),
                    "ghost_print_label": g_pl,
                    "real_print_label": keeper_pl,
                    "preserved_print_label": preserved_pl,
                }
            )

    # 5. Orphan Scanner_Prototypes
    orphan_prototypes = _audit_orphan_prototypes(
        prototypes_dir=proto_dir,
        journal_file=j_path,
        live_skus=live_skus,
        inv_set_subset_pairs=inv_set_subset_pairs,
    )

    issues_dict = {
        "missing_images": missing_images,
        "missing_corners_non_critical": missing_corners_non_critical,
        "filename_mismatches": filename_mismatches,
        "orphan_images": orphan_images,
        "signature_duplicates": signature_duplicates,
        "split_asset_duplicates": split_asset_duplicates,
        "orphan_prototypes": orphan_prototypes,
    }

    return {
        "ok": True,
        "success": True,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "inventory_path": str(inv_path),
        "reviewed_dir": str(rev_dir),
        "prototypes_dir": str(proto_dir),
        "summary": {
            "total_inventory_rows": int(len(df)),
            "total_collection_files": int(total_collection_files),
            "missing_images_count": len(missing_images),
            "missing_corners_only_count": len(missing_corners_non_critical),
            "filename_mismatches_count": len(filename_mismatches),
            "orphan_images_count": len(orphan_images),
            "signature_duplicates_count": len(signature_duplicates),
            "split_asset_duplicates_count": len(split_asset_duplicates),
            "orphan_prototypes_count": len(orphan_prototypes),
        },
        "issues": issues_dict,
        "missing_images": missing_images,
        "missing_corners_non_critical": missing_corners_non_critical,
        "filename_mismatches": filename_mismatches,
        "orphan_images": orphan_images,
        "signature_duplicates": signature_duplicates,
        "split_asset_duplicates": split_asset_duplicates,
        "orphan_prototypes": orphan_prototypes,
    }


def _recompute_copy_numbers_and_sync_isolated(
    working_df: pd.DataFrame,
    previous_df: pd.DataFrame,
    inv_file: Path,
    reviewed_dir: Path,
    cache_dir: Optional[Path] = None,
    archive_dir: Optional[Path] = None,
) -> pd.DataFrame:
    """
    Runs `_db.sync_inventory_copy_numbers_and_files` with `_db`/`_cfg` paths (including
    job log/state files and `ensure_directories`) temporarily bound to isolated paths so
    custom path kwargs or post-import env overrides never touch live production directories.
    """
    if working_df.empty:
        return pd.DataFrame(columns=_db.EFFECTIVE_INVENTORY_COLUMNS)

    sys_dir = (Path(cache_dir) / "System") if cache_dir is not None else (inv_file.parent / "_sync_logs")
    sys_dir.mkdir(parents=True, exist_ok=True)

    saved_db: dict[str, Any] = {}
    saved_cfg: dict[str, Any] = {}
    db_overrides = {
        "INVENTORY_FILE": inv_file,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "LOGS_DIR": sys_dir,
        "ACTIVE_JOB_STATE_FILE": sys_dir / "job_state_ingest_inventory.json",
        "ACTIVE_JOB_LOG_FILE": sys_dir / "job_log_ingest_inventory.log",
        "LEGACY_JOB_LOG_FILE": sys_dir / "active_job_terminal.log",
        "ensure_directories": lambda: None,
    }
    cfg_overrides = {
        "INVENTORY_FILE": inv_file,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "LOGS_DIR": sys_dir,
        "ensure_directories": lambda: None,
    }
    if archive_dir is not None:
        db_overrides["ARCHIVE_DIR"] = archive_dir
        cfg_overrides["ARCHIVE_DIR"] = archive_dir
    try:
        for k, v in db_overrides.items():
            if hasattr(_db, k):
                saved_db[k] = getattr(_db, k)
                setattr(_db, k, v)
        for k, v in cfg_overrides.items():
            if hasattr(_cfg, k):
                saved_cfg[k] = getattr(_cfg, k)
                setattr(_cfg, k, v)
        synced_df, _ = _db.sync_inventory_copy_numbers_and_files(
            working_df,
            previous_inv_df=previous_df,
        )
        return synced_df
    finally:
        for k, v in saved_db.items():
            setattr(_db, k, v)
        for k, v in saved_cfg.items():
            setattr(_cfg, k, v)


def _prepare_df_for_inventory_save(df: pd.DataFrame) -> pd.DataFrame:
    out = df.fillna("").copy()
    for col in _db.EFFECTIVE_INVENTORY_COLUMNS:
        if col not in out.columns:
            if col == "Status":
                out[col] = "In Stock"
            elif col == "Hold_Tag":
                out[col] = "For Sale"
            elif col == "Copy_Number":
                out[col] = "1"
            elif col == "Print Label":
                out[col] = "Yes"
            elif col in ("Needs_Review", "Label_Printed", "Is_Graded", "Slab_Verified", "Skip_Label"):
                out[col] = "False"
            else:
                out[col] = ""
    out["Set"] = out["Set"].map(_db.normalize_set_name)
    out["Hold_Tag"] = out["Hold_Tag"].replace("", "For Sale")
    out["Is_Graded"] = out["Is_Graded"].replace("", "False")
    out["Slab_Verified"] = out["Slab_Verified"].replace("", "False")
    out["Skip_Label"] = out["Skip_Label"].replace("", "False")
    out["Card Number"] = out["Card Number"].astype(str).str.strip().str.lstrip("#")
    out["Print Run"] = out["Print Run"].map(_cfg.format_print_run)
    out = _db.normalize_print_label_df(out)
    ordered_cols = list(_db.EFFECTIVE_INVENTORY_COLUMNS) + [
        c for c in out.columns if c not in _db.EFFECTIVE_INVENTORY_COLUMNS
    ]
    return out[ordered_cols]


def _safe_invalidate_visual_caches(
    rt: dict[str, Path],
    reason: str,
    changed_sets: Optional[list[str]] = None,
) -> None:
    try:
        import sys as _sys

        vg_mod = _sys.modules.get("Core.vision_grader")
        if vg_mod is not None and hasattr(vg_mod, "_LAZY_PROTO_BANK_CACHE"):
            vg_mod._LAZY_PROTO_BANK_CACHE.clear()
    except Exception:
        pass

    try:
        import Core.neural_vision as _nv
        import Core.vision_grader as _vg

        orig_nv_cache = getattr(_nv, "NEURAL_EMBEDDINGS_CACHE_FILE", None)
        orig_vg_cache = getattr(_vg, "FEATURE_CACHE_FILE", None)
        rebound_nv = False
        rebound_vg = False
        try:
            if orig_nv_cache is not None and not _is_path_under_dir(Path(orig_nv_cache), rt["base_dir"]):
                _nv.NEURAL_EMBEDDINGS_CACHE_FILE = rt["cache_dir"] / "Library" / "neural_embeddings_v1.pkl"
                rebound_nv = True
            if orig_vg_cache is not None and not _is_path_under_dir(Path(orig_vg_cache), rt["base_dir"]):
                _vg.FEATURE_CACHE_FILE = rt["cache_dir"] / "Library" / "template_feature_cache_v22.pkl"
                rebound_vg = True
            _vg.invalidate_all_visual_caches(
                reason=reason,
                changed_sets=changed_sets or None,
            )
        finally:
            if rebound_nv:
                _nv.NEURAL_EMBEDDINGS_CACHE_FILE = orig_nv_cache
            if rebound_vg:
                _vg.FEATURE_CACHE_FILE = orig_vg_cache
    except Exception:
        pass


def _parse_repair_actions(
    action: Optional[str],
    actions: Optional[list[str]],
) -> tuple[list[str], Optional[str]]:
    raw_list: list[str] = []
    if isinstance(actions, (list, tuple)):
        for a in actions:
            sa = str(a or "").strip().lower()
            if sa:
                raw_list.append(sa)
    if action is not None and str(action).strip():
        sa = str(action).strip().lower()
        if sa not in raw_list:
            raw_list.insert(0, sa)

    if not raw_list:
        return [], f"Missing repair action. Expected one of {VALID_REPAIR_ACTIONS}."

    expanded: list[str] = []
    for item in raw_list:
        if item == "all":
            for canonical_a in (
                "reunite_and_remove_ghost_duplicates",
                "remove_ghost_duplicates",
                "rename_mismatched_files",
                "quarantine_orphan_images",
                "purge_orphan_prototypes",
            ):
                if canonical_a not in expanded:
                    expanded.append(canonical_a)
        elif item in VALID_REPAIR_ACTIONS:
            if item not in expanded:
                expanded.append(item)
        else:
            return [], f"Invalid repair action '{item}'. Expected one of {VALID_REPAIR_ACTIONS}."

    return expanded, None


def repair_inventory_audit(
    *,
    action: Optional[str] = None,
    actions: Optional[list[str]] = None,
    dry_run: bool = False,
    skus: Optional[list[str]] = None,
    paths: Optional[list[str]] = None,
    server_context: Optional[dict[str, Any]] = None,
    inventory_file: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    journal_file: Optional[Path | str] = None,
    cache_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Executes (or previews when `dry_run=True`) selective safe repairs for findings from
    `run_inventory_audit`:
      - `rename_mismatched_files`
      - `quarantine_orphan_images`
      - `remove_ghost_duplicates`
      - `purge_orphan_prototypes`
    """
    actions_run, err_msg = _parse_repair_actions(action, actions)
    if err_msg:
        return {
            "ok": False,
            "success": False,
            "error": err_msg,
        }

    rt = _resolve_runtime_paths(
        inventory_file=inventory_file,
        reviewed_dir=reviewed_dir,
        prototypes_dir=prototypes_dir,
        journal_file=journal_file,
        cache_dir=cache_dir,
    )
    inv_path = rt["inventory_file"]
    rev_dir = rt["reviewed_dir"]
    proto_dir = rt["prototypes_dir"]
    j_path = rt["journal_file"]
    c_dir = rt["cache_dir"]

    skus_filter = (
        {str(s).strip() for s in skus if str(s or "").strip()}
        if isinstance(skus, (list, tuple, set)) and len(skus) > 0
        else None
    )
    paths_filter: Optional[set[str]] = None
    if isinstance(paths, (list, tuple, set)) and len(paths) > 0:
        paths_filter = set()
        for raw_p in paths:
            sp = str(raw_p or "").strip()
            if not sp:
                continue
            cp = Path(sp) if Path(sp).is_absolute() else (rev_dir / sp)
            try:
                paths_filter.add(str(cp.resolve()).lower())
            except Exception:
                paths_filter.add(str(cp).lower())

    pre_audit = run_inventory_audit(
        inventory_file=inv_path,
        reviewed_dir=rev_dir,
        prototypes_dir=proto_dir,
        journal_file=j_path,
        cache_dir=c_dir,
    )

    def _matches_path_filter(p_str: str) -> bool:
        if paths_filter is None:
            return True
        try:
            rk = str(Path(p_str).resolve()).lower()
        except Exception:
            rk = str(p_str).lower()
        return rk in paths_filter

    planned_mismatches = [
        m
        for m in pre_audit["filename_mismatches"]
        if (skus_filter is None or m["sku"] in skus_filter)
        and _matches_path_filter(m["current_path"])
    ] if "rename_mismatched_files" in actions_run else []

    planned_orphans = [
        o
        for o in pre_audit["orphan_images"]
        if (skus_filter is None or (o["sku"] and o["sku"] in skus_filter))
        and _matches_path_filter(o["path"])
    ] if "quarantine_orphan_images" in actions_run else []

    run_dup_and_reunion = (
        "remove_ghost_duplicates" in actions_run
        or "reunite_and_remove_ghost_duplicates" in actions_run
    )

    planned_splits = [
        sp
        for sp in pre_audit["split_asset_duplicates"]
        if (
            skus_filter is None
            or sp["original_sku"] in skus_filter
            or sp["duplicate_sku"] in skus_filter
        )
    ] if run_dup_and_reunion else []

    planned_ghosts = [
        g
        for g in pre_audit["signature_duplicates"]
        if (skus_filter is None or g["ghost_sku"] in skus_filter)
    ] if run_dup_and_reunion else []

    planned_protos = list(pre_audit["orphan_prototypes"]) if "purge_orphan_prototypes" in actions_run else []

    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    planned_quarantine_dir = c_dir / "Quarantine" / f"Orphan_Collection_{ts_tag}"
    primary_action = str(action).strip().lower() if (action and str(action).strip()) else actions_run[0]

    if dry_run:
        preview_renames = [
            {
                "sku": m["sku"],
                "side": m["side"],
                "old_path": m["current_path"],
                "new_path": m["expected_path"],
                "old_filename": m["current_filename"],
                "new_filename": m["expected_filename"],
            }
            for m in planned_mismatches
        ]
        return {
            "ok": True,
            "success": True,
            "dry_run": True,
            "action": primary_action,
            "actions_run": actions_run,
            "backup_path": "",
            "inventory_mutated": False,
            "renamed_files_count": len(preview_renames),
            "renamed_files": preview_renames,
            "quarantined_images_count": len(planned_orphans),
            "quarantine_dir": str(planned_quarantine_dir) if planned_orphans else "",
            "reunited_count": len(planned_splits),
            "reunited_pairs": planned_splits,
            "removed_rows": len(planned_ghosts) + len(planned_splits),
            "removed_duplicate_skus": [sp["duplicate_sku"] for sp in planned_splits],
            "removed_ghost_count": len(planned_ghosts),
            "removed_ghost_skus": [g["ghost_sku"] for g in planned_ghosts],
            "purged_prototypes_count": len(planned_protos),
            "print_label_preserved": True,
            "rows": None,
            "audit": pre_audit,
        }

    backup_path_str = ""
    inventory_mutated = False
    renamed_files: list[dict[str, Any]] = []
    reunited_pairs: list[dict[str, Any]] = []
    removed_dup_skus: list[str] = []
    removed_ghost_skus: list[str] = []
    quarantined_count = 0
    quarantine_dir_used = ""
    purged_prototypes_count = 0
    updated_records: Optional[list[dict[str, Any]]] = None

    # ------------------------------------------------------------------
    # Phase 1: CSV + Linked Collection File Repairs under Inventory Lock
    # ------------------------------------------------------------------
    needs_csv_phase = bool(planned_splits or planned_ghosts or planned_mismatches)
    if needs_csv_phase and inv_path.is_file():
        inv_lock = inv_path.with_suffix(inv_path.suffix + ".lock")
        with _cfg.interprocess_file_lock(inv_lock, timeout=30.0):
            orig_df = _read_inventory_raw_df(inv_path)
            if not orig_df.empty:
                # Re-audit under lock for concurrency safety
                locked_audit = run_inventory_audit(
                    inventory_file=inv_path,
                    reviewed_dir=rev_dir,
                    prototypes_dir=proto_dir,
                    journal_file=j_path,
                    cache_dir=c_dir,
                )
                locked_splits = [
                    sp
                    for sp in locked_audit["split_asset_duplicates"]
                    if (
                        skus_filter is None
                        or sp["original_sku"] in skus_filter
                        or sp["duplicate_sku"] in skus_filter
                    )
                ] if run_dup_and_reunion else []

                locked_ghosts = [
                    g
                    for g in locked_audit["signature_duplicates"]
                    if (skus_filter is None or g["ghost_sku"] in skus_filter)
                ] if run_dup_and_reunion else []

                locked_mismatches = [
                    m
                    for m in locked_audit["filename_mismatches"]
                    if (skus_filter is None or m["sku"] in skus_filter)
                    and _matches_path_filter(m["current_path"])
                ] if "rename_mismatched_files" in actions_run else []

                if locked_splits or locked_ghosts or locked_mismatches:
                    bak_p = _create_inventory_backup(inv_path)
                    backup_path_str = str(bak_p)

                    # Snapshot every SKU's resolved Print Label BEFORE any mutation
                    print_label_by_sku: dict[str, str] = {}
                    for _, r_ser in orig_df.iterrows():
                        r_d = r_ser.to_dict()
                        sk = str(r_d.get("SKU") or "").strip()
                        if sk:
                            print_label_by_sku[sk] = _db.resolve_print_label_value(r_d)

                    working_df = orig_df.copy()

                    # 1A-0. Reunite Split-Asset Duplicates: atomically move stolen `_F` and `_B`
                    # from duplicate SKU back onto original `_C`-owning SKU, preserve Print Label,
                    # and delete the duplicate SKU row!
                    if locked_splits and not working_df.empty:
                        sku_to_idx_sp = {
                            str(working_df.at[i, "SKU"]).strip(): i
                            for i in working_df.index
                            if str(working_df.at[i, "SKU"]).strip()
                        }
                        dup_skus_to_drop: set[str] = set()
                        for sp in locked_splits:
                            orig_sku = sp["original_sku"]
                            dup_sku = sp["duplicate_sku"]
                            if orig_sku not in sku_to_idx_sp or dup_sku not in sku_to_idx_sp:
                                continue
                            orig_idx = sku_to_idx_sp[orig_sku]
                            dup_idx = sku_to_idx_sp[dup_sku]
                            orig_row_d = working_df.loc[orig_idx].to_dict()
                            dup_row_d = working_df.loc[dup_idx].to_dict()

                            orig_c_p = Path(sp["original_c_path"]) if sp.get("original_c_path") else None
                            src_f_p = Path(sp["stolen_f_path"]) if sp.get("stolen_f_path") else None
                            src_b_p = Path(sp["stolen_b_path"]) if sp.get("stolen_b_path") else None

                            if src_f_p is None or not src_f_p.is_file() or src_b_p is None or not src_b_p.is_file():
                                continue

                            dst_f_p = _derive_reunited_target_path(
                                orig_row_d, orig_sku, orig_c_p, src_f_p, "F", rev_dir
                            )
                            dst_b_p = _derive_reunited_target_path(
                                orig_row_d, orig_sku, orig_c_p, src_b_p, "B", rev_dir
                            )

                            moved_f = _safe_move_file(src_f_p, dst_f_p)
                            if not moved_f:
                                continue
                            moved_b = _safe_move_file(src_b_p, dst_b_p)
                            if not moved_b:
                                # Rollback F move on unexpected B failure so files never split further
                                _safe_move_file(dst_f_p, src_f_p)
                                continue

                            for s_old_p, s_new_p in ((src_f_p, dst_f_p), (src_b_p, dst_b_p)):
                                try:
                                    _db._carry_raw_original_image(
                                        s_old_p.parent,
                                        s_old_p.name,
                                        s_new_p.parent,
                                        s_new_p.name,
                                        move_file=True,
                                    )
                                except Exception:
                                    pass
                                if s_old_p.parent != s_new_p.parent:
                                    _prune_empty_dirs_under(s_old_p.parent, rev_dir)

                            for col_nm, fn_val in (
                                ("Front_File", dst_f_p.name),
                                ("Back_File", dst_b_p.name),
                                ("Corners_File", orig_c_p.name if orig_c_p is not None else orig_row_d.get("Corners_File", "")),
                            ):
                                if col_nm not in working_df.columns:
                                    working_df[col_nm] = ""
                                working_df.at[orig_idx, col_nm] = fn_val

                            # Backfill any missing valuation/telemetry fields from duplicate row
                            for fill_c in (
                                "Raw_Price",
                                "Rec_Sale_Price",
                                "Min_Sale_Price",
                                "Centering_LR",
                                "Centering_TB",
                                "Est_PSA",
                                "Est_BGS",
                                "Est_Grade",
                                "OCR_Confidence",
                                "Template_Similarity",
                            ):
                                if fill_c in working_df.columns and not str(working_df.at[orig_idx, fill_c] or "").strip():
                                    cand_v = str(dup_row_d.get(fill_c) or "").strip()
                                    if cand_v:
                                        working_df.at[orig_idx, fill_c] = cand_v

                            if (
                                sp.get("preserved_print_label") == "No"
                                or print_label_by_sku.get(orig_sku) == "No"
                                or print_label_by_sku.get(dup_sku) == "No"
                            ):
                                print_label_by_sku[orig_sku] = "No"

                            dup_skus_to_drop.add(dup_sku)
                            removed_dup_skus.append(dup_sku)
                            reunited_entry = dict(sp)
                            reunited_entry["reunited_f_file"] = dst_f_p.name
                            reunited_entry["reunited_b_file"] = dst_b_p.name
                            reunited_entry["reunited_f_path"] = str(dst_f_p)
                            reunited_entry["reunited_b_path"] = str(dst_b_p)
                            reunited_pairs.append(reunited_entry)
                            renamed_files.extend(
                                [
                                    {
                                        "sku": orig_sku,
                                        "side": "F",
                                        "old_path": str(src_f_p),
                                        "new_path": str(dst_f_p),
                                        "old_filename": src_f_p.name,
                                        "new_filename": dst_f_p.name,
                                    },
                                    {
                                        "sku": orig_sku,
                                        "side": "B",
                                        "old_path": str(src_b_p),
                                        "new_path": str(dst_b_p),
                                        "old_filename": src_b_p.name,
                                        "new_filename": dst_b_p.name,
                                    },
                                ]
                            )

                        if dup_skus_to_drop:
                            working_df = working_df[
                                ~working_df["SKU"].astype(str).str.strip().isin(dup_skus_to_drop)
                            ].reset_index(drop=True)
                            inventory_mutated = True

                    # 1A. Remove verified imageless ghost duplicates
                    if locked_ghosts:
                        ghost_set: set[str] = set()
                        for g in locked_ghosts:
                            g_sku = g["ghost_sku"]
                            r_sku = g["real_sku"]
                            ghost_set.add(g_sku)
                            removed_ghost_skus.append(g_sku)
                            if (
                                g.get("preserved_print_label") == "No"
                                or print_label_by_sku.get(g_sku) == "No"
                                or print_label_by_sku.get(r_sku) == "No"
                            ):
                                print_label_by_sku[r_sku] = "No"
                        working_df = working_df[
                            ~working_df["SKU"].astype(str).str.strip().isin(ghost_set)
                        ].reset_index(drop=True)
                        inventory_mutated = True

                    # 1B. Rename mismatched `_My_Collection` files & update CSV columns
                    if locked_mismatches and not working_df.empty:
                        sku_to_widx = {
                            str(working_df.at[i, "SKU"]).strip(): i
                            for i in working_df.index
                            if str(working_df.at[i, "SKU"]).strip()
                        }
                        col_for_side = {"F": "Front_File", "B": "Back_File", "C": "Corners_File"}
                        for m in locked_mismatches:
                            m_sku = m["sku"]
                            if m_sku not in sku_to_widx:
                                continue
                            w_idx = sku_to_widx[m_sku]
                            src_p = Path(m["current_path"])
                            dst_p = Path(m["expected_path"])
                            side_t = m["side"]
                            old_parent = src_p.parent

                            moved_ok = True
                            if src_p.is_file():
                                moved_ok = _safe_move_file(src_p, dst_p)
                                if moved_ok and side_t in ("F", "B"):
                                    try:
                                        _db._carry_raw_original_image(
                                            old_parent,
                                            src_p.name,
                                            dst_p.parent,
                                            dst_p.name,
                                            move_file=True,
                                        )
                                    except Exception:
                                        pass
                                if moved_ok and old_parent != dst_p.parent:
                                    _prune_empty_dirs_under(old_parent, rev_dir)

                            if moved_ok:
                                col_k = col_for_side.get(side_t)
                                if col_k:
                                    if col_k not in working_df.columns:
                                        working_df[col_k] = ""
                                    working_df.at[w_idx, col_k] = dst_p.name
                                renamed_files.append(
                                    {
                                        "sku": m_sku,
                                        "side": side_t,
                                        "old_path": str(src_p),
                                        "new_path": str(dst_p),
                                        "old_filename": src_p.name,
                                        "new_filename": dst_p.name,
                                    }
                                )
                                inventory_mutated = True

                    if inventory_mutated:
                        if not working_df.empty:
                            working_df = _recompute_copy_numbers_and_sync_isolated(
                                working_df=working_df,
                                previous_df=working_df,
                                inv_file=inv_path,
                                reviewed_dir=rev_dir,
                                cache_dir=c_dir,
                                archive_dir=rt["archive_dir"],
                            )
                            working_df = _prepare_df_for_inventory_save(working_df)
                            # Strictly restore every surviving SKU's Print Label (including "No" upgrades)
                            for w_idx in working_df.index:
                                sk = str(working_df.at[w_idx, "SKU"] or "").strip()
                                if sk in print_label_by_sku:
                                    pl_v = print_label_by_sku[sk]
                                    working_df.at[w_idx, "Print Label"] = "No" if pl_v == "No" else "Yes"
                                    working_df.at[w_idx, "Label_Printed"] = "True" if pl_v == "No" else "False"
                        else:
                            working_df = pd.DataFrame(columns=_db.EFFECTIVE_INVENTORY_COLUMNS)

                        _cfg.atomic_write_bytes(
                            inv_path,
                            lambda tmp_p: working_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
                        )
                        updated_records = working_df.fillna("").to_dict(orient="records")

    # ------------------------------------------------------------------
    # Phase 2: Quarantine Orphan `_My_Collection` Images
    # ------------------------------------------------------------------
    if "quarantine_orphan_images" in actions_run:
        fresh_audit_for_orphans = run_inventory_audit(
            inventory_file=inv_path,
            reviewed_dir=rev_dir,
            prototypes_dir=proto_dir,
            journal_file=j_path,
            cache_dir=c_dir,
        )
        verified_orphans = [
            o
            for o in fresh_audit_for_orphans["orphan_images"]
            if (skus_filter is None or (o["sku"] and o["sku"] in skus_filter))
            and _matches_path_filter(o["path"])
        ]
        for o_item in verified_orphans:
            src_p = Path(o_item["path"])
            if not src_p.is_file() or not _is_path_under_dir(src_p, rev_dir):
                continue
            rel_p = Path(o_item.get("rel_path") or src_p.name)
            dst_q = planned_quarantine_dir / rel_p
            if _safe_move_file(src_p, dst_q):
                quarantined_count += 1
                quarantine_dir_used = str(planned_quarantine_dir)
                _prune_empty_dirs_under(src_p.parent, rev_dir)

    # ------------------------------------------------------------------
    # Phase 3: Purge Orphan `Scanner_Prototypes` Entries & Image Files
    # (Also cleans up any orphan prototypes belonging to deleted split-asset duplicate SKUs)
    # ------------------------------------------------------------------
    if "purge_orphan_prototypes" in actions_run or removed_dup_skus:
        fresh_proto_audit = run_inventory_audit(
            inventory_file=inv_path,
            reviewed_dir=rev_dir,
            prototypes_dir=proto_dir,
            journal_file=j_path,
            cache_dir=c_dir,
        )
        all_orphan_proto_items = fresh_proto_audit["orphan_prototypes"]
        if "purge_orphan_prototypes" in actions_run:
            orphan_proto_items = all_orphan_proto_items
        else:
            rm_dup_set = set(removed_dup_skus)
            orphan_proto_items = [
                it
                for it in all_orphan_proto_items
                if any(sk in rm_dup_set for sk in (it.get("orphan_skus") or []))
            ]
        orphan_indices = {
            int(it["index"])
            for it in orphan_proto_items
            if it.get("index") is not None
        }
        affected_proto_sets: list[str] = []

        meta_path = proto_dir / "prototypes_meta.json"
        vectors_path = proto_dir / "prototypes_vectors.npz"
        if orphan_indices and meta_path.is_file():
            try:
                raw_payload = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                orig_protos = list(raw_payload.get("prototypes", [])) if isinstance(raw_payload, dict) else []
                keep_indices = [i for i in range(len(orig_protos)) if i not in orphan_indices]
                kept_protos = [orig_protos[i] for i in keep_indices]
                for i in orphan_indices:
                    if 0 <= i < len(orig_protos):
                        sn = _db.normalize_set_name(orig_protos[i].get("set_name") or "")
                        if sn and sn not in affected_proto_sets:
                            affected_proto_sets.append(sn)

                if vectors_path.is_file():
                    with np.load(vectors_path) as npz_data:
                        emb_mat = np.asarray(npz_data["embeddings"], dtype=np.float32)
                        lab_mat = np.asarray(npz_data["lab_stats"], dtype=np.float32)
                    if keep_indices and emb_mat.shape[0] >= max(keep_indices) + 1:
                        kept_emb = emb_mat[keep_indices].astype(np.float32)
                        kept_lab = lab_mat[keep_indices].astype(np.float32)
                    else:
                        kept_emb = np.zeros((0, 0), dtype=np.float32)
                        kept_lab = np.zeros((0, 12), dtype=np.float32)

                    def _write_npz(tmp_p: Path) -> None:
                        with open(tmp_p, "wb") as fh:
                            np.savez(fh, embeddings=kept_emb, lab_stats=kept_lab)

                    _cfg.atomic_write_bytes(vectors_path, _write_npz)

                new_payload = dict(raw_payload) if isinstance(raw_payload, dict) else {"version": 1}
                new_payload["count"] = len(kept_protos)
                new_payload["prototypes"] = kept_protos
                _cfg.atomic_write_text(meta_path, json.dumps(new_payload, indent=2), encoding="utf-8")
                purged_prototypes_count += len(orig_protos) - len(kept_protos)
            except Exception:
                pass

        proto_quarantine_dir = c_dir / "Quarantine" / f"Orphan_Prototypes_{ts_tag}"
        for it in orphan_proto_items:
            if it.get("index") is not None:
                continue
            fp = Path(str(it.get("file_path") or ""))
            if fp.is_file() and _is_path_under_dir(fp, proto_dir):
                rel_fp = fp.relative_to(proto_dir)
                if _safe_move_file(fp, proto_quarantine_dir / rel_fp):
                    purged_prototypes_count += 1
                    _prune_empty_dirs_under(fp.parent, proto_dir)

        if purged_prototypes_count > 0:
            _safe_invalidate_visual_caches(
                rt,
                reason="purge_orphan_prototypes",
                changed_sets=affected_proto_sets or None,
            )

    if inventory_mutated and isinstance(server_context, dict):
        clear_fn = server_context.get("clear_hub_caches")
        if callable(clear_fn):
            try:
                clear_fn("inventory")
            except Exception:
                pass

    post_audit = run_inventory_audit(
        inventory_file=inv_path,
        reviewed_dir=rev_dir,
        prototypes_dir=proto_dir,
        journal_file=j_path,
        cache_dir=c_dir,
    )

    return {
        "ok": True,
        "success": True,
        "dry_run": False,
        "action": primary_action,
        "actions_run": actions_run,
        "backup_path": backup_path_str,
        "inventory_mutated": inventory_mutated,
        "renamed_files_count": len(renamed_files),
        "renamed_files": renamed_files,
        "quarantined_images_count": quarantined_count,
        "quarantine_dir": quarantine_dir_used,
        "reunited_count": len(reunited_pairs),
        "reunited_pairs": reunited_pairs,
        "removed_rows": len(removed_ghost_skus) + len(reunited_pairs),
        "removed_duplicate_skus": list(removed_dup_skus),
        "removed_ghost_count": len(removed_ghost_skus),
        "removed_ghost_skus": removed_ghost_skus,
        "purged_prototypes_count": purged_prototypes_count,
        "print_label_preserved": True,
        "rows": updated_records,
        "audit": post_audit,
    }


__all__ = [
    "VALID_REPAIR_ACTIONS",
    "build_card_metrics_signature_no_batch",
    "build_card_scan_signature",
    "canonicalize_scan_metric",
    "detect_split_asset_duplicates",
    "extract_sku_and_side_from_filename",
    "file_belongs_to_sku",
    "repair_inventory_audit",
    "resolve_row_owned_image",
    "row_owns_real_collection_image",
    "run_inventory_audit",
]
