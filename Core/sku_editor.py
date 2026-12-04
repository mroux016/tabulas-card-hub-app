from __future__ import annotations

"""
Core/sku_editor.py — Safe Inventory SKU Reassign (`old_sku -> new_sku`) and
Atomic Two-Card SKU Swap (`old_sku <-> new_sku`) Engine.

Provides:
  - `preview_edit_sku(old_sku, new_sku, mode="auto", ...)` (`POST /api/inventory/edit-sku/preview`)
  - `execute_edit_sku(old_sku, new_sku, mode="reassign", allow_swap=False, ...)` (`POST /api/inventory/edit-sku`)
"""

from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any, Optional
import uuid

import pandas as pd

import Core.config as _cfg
import Core.database as _db
from Core.graded_cards import graded_group_key
from Core.inventory_auditor import (
    _IMAGE_EXTENSIONS,
    _create_inventory_backup,
    _index_collection_directory,
    _is_path_under_dir,
    _prepare_df_for_inventory_save,
    _prune_empty_dirs_under,
    _read_inventory_raw_df,
    _read_journal_entries,
    _resolve_runtime_paths,
    _safe_move_file,
    extract_sku_and_side_from_filename,
    resolve_row_owned_image,
)

__version__ = "0.25.0"

VALID_SKU_EDIT_MODES = ("auto", "reassign", "swap")
_VALID_SKU_RE = re.compile(r"^\d{5,12}$")


def _validate_sku_pair(old_sku_raw: Any, new_sku_raw: Any) -> tuple[str, str, Optional[str]]:
    old_s = str(old_sku_raw if old_sku_raw is not None else "").strip()
    new_s = str(new_sku_raw if new_sku_raw is not None else "").strip()
    if not old_s or not _VALID_SKU_RE.match(old_s):
        return old_s, new_s, f"Invalid source SKU '{old_s}': must be 5 to 12 numeric digits."
    if not new_s or not _VALID_SKU_RE.match(new_s):
        return old_s, new_s, f"Invalid target SKU '{new_s}': must be 5 to 12 numeric digits."
    if old_s == new_s:
        return old_s, new_s, "Target SKU must be different from the current SKU."
    return old_s, new_s, None


def _build_card_summary(row: dict[str, Any]) -> dict[str, Any]:
    sku_s = str(row.get("SKU") or "").strip()
    norm_set = _db.normalize_set_name(row.get("Set") or "") or "Unknown_Set"
    sub_s = str(row.get("Subset") or row.get("Subset_Parallel") or "Base").strip() or "Base"
    cnum_s = str(row.get("Card Number") or row.get("Card_Number") or "0").strip().lstrip("#") or "0"
    plr_s = str(row.get("Player") or "Unknown Player").strip() or "Unknown Player"
    pl_val = _db.resolve_print_label_value(row)
    return {
        "sku": sku_s,
        "set": norm_set,
        "subset": sub_s,
        "card_number": cnum_s,
        "player": plr_s,
        "team": str(row.get("Team") or "").strip(),
        "copy_number": str(row.get("Copy_Number") or "1").strip() or "1",
        "status": str(row.get("Status") or "In Stock").strip() or "In Stock",
        "hold_tag": str(row.get("Hold_Tag") or "For Sale").strip() or "For Sale",
        "est_psa": str(row.get("Est_PSA") or "").strip(),
        "est_bgs": str(row.get("Est_BGS") or "").strip(),
        "centering_lr": str(row.get("Centering_LR") or "").strip(),
        "centering_tb": str(row.get("Centering_TB") or "").strip(),
        "raw_price": str(row.get("Raw_Price") or "").strip(),
        "rec_sale_price": str(row.get("Rec_Sale_Price") or "").strip(),
        "print_label": pl_val,
        "label_printed": "True" if pl_val == "No" else "False",
        "source_batch": str(row.get("Source_Batch") or "").strip(),
        "front_file": str(row.get("Front_File") or "").strip(),
        "back_file": str(row.get("Back_File") or "").strip(),
        "corners_file": str(row.get("Corners_File") or "").strip(),
    }


def _plan_card_file_renames(
    row: dict[str, Any],
    assigned_new_sku: str,
    reviewed_dir: Path,
    sku_side_map: dict[tuple[str, str], Path],
    *,
    two_phase: bool,
    tmp_token: str,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """
    Computes exact `_My_Collection` file rename operations (`F`, `B`, `C`) and updated
    CSV column values (`Front_File`, `Back_File`, `Corners_File`) for a card receiving
    `assigned_new_sku`.
    """
    old_sku = str(row.get("SKU") or "").strip()
    norm_set = _db.normalize_set_name(row.get("Set") or "") or "Unknown_Set"
    sub_s = str(row.get("Subset") or row.get("Subset_Parallel") or "Base").strip() or "Base"
    cnum_s = str(row.get("Card Number") or row.get("Card_Number") or "0").strip().lstrip("#") or "0"
    plr_s = str(row.get("Player") or "Unknown Player").strip() or "Unknown Player"
    is_graded = _db.is_card_graded(row)

    src_f = resolve_row_owned_image(row, "F", reviewed_dir, sku_side_map)
    src_b = resolve_row_owned_image(row, "B", reviewed_dir, sku_side_map)
    src_c = resolve_row_owned_image(row, "C", reviewed_dir, sku_side_map)

    old_f_col = str(row.get("Front_File") or "").strip()
    old_b_col = str(row.get("Back_File") or "").strip()
    old_c_col = str(row.get("Corners_File") or "").strip()

    f_ext = _db._extract_card_image_ext(src_f.name if src_f is not None else old_f_col, default=".jpg")
    b_ext = _db._extract_card_image_ext(src_b.name if src_b is not None else (old_b_col or f_ext), default=f_ext)

    new_f, new_b, new_c = _cfg.build_card_image_filenames(
        norm_set, sub_s, cnum_s, plr_s, assigned_new_sku, ext=f_ext
    )
    if b_ext != f_ext:
        _, new_b, _ = _cfg.build_card_image_filenames(
            norm_set, sub_s, cnum_s, plr_s, assigned_new_sku, ext=b_ext
        )

    dst_set_dir = reviewed_dir / _cfg.sanitize_filename_part(norm_set)
    ops: list[dict[str, Any]] = []

    for side_idx, (side_tag, src_p, old_col_val, dst_fname) in enumerate(
        (
            ("F", src_f, old_f_col, new_f),
            ("B", src_b, old_b_col, new_b),
            ("C", src_c, old_c_col, new_c),
        )
    ):
        if src_p is None and not old_col_val:
            continue
        if side_tag == "C" and is_graded and src_p is None:
            continue

        src_fname = src_p.name if src_p is not None else Path(old_col_val).name
        src_full = src_p if src_p is not None else (dst_set_dir / src_fname)
        dst_full = dst_set_dir / dst_fname
        dst_stem = Path(dst_fname).stem
        dst_suf = Path(dst_fname).suffix or ".jpg"
        tmp_fname = f"{dst_stem}.__sku_tmp_{tmp_token}_{old_sku}_{side_tag}{dst_suf}"
        tmp_full = dst_set_dir / tmp_fname

        ops.append(
            {
                "owner_old_sku": old_sku,
                "owner_new_sku": assigned_new_sku,
                "side": side_tag,
                "exists_on_disk": bool(src_p is not None and src_p.is_file()),
                "src_filename": src_fname,
                "tmp_filename": tmp_fname if two_phase else "",
                "dst_filename": dst_fname,
                "src_path": str(src_full),
                "tmp_path": str(tmp_full) if two_phase else "",
                "dst_path": str(dst_full),
                "two_phase": bool(two_phase),
            }
        )

    new_csv_cols = {
        "Front_File": new_f if (src_f is not None or old_f_col) else "",
        "Back_File": new_b if (src_b is not None or old_b_col) else "",
        "Corners_File": "" if is_graded else (new_c if (src_c is not None or old_c_col) else ""),
    }
    return ops, new_csv_cols


def _count_journal_sku_refs(journal_file: Path, target_skus: set[str]) -> int:
    if not journal_file.is_file() or not target_skus:
        return 0
    sku_pat = re.compile(
        r"(?:\[(" + "|".join(re.escape(s) for s in sorted(target_skus)) + r")\]|(?:^|_)(" + "|".join(re.escape(s) for s in sorted(target_skus)) + r")_[FBC]\.)",
        re.IGNORECASE,
    )
    count = 0
    for entry in _read_journal_entries(journal_file):
        for sk in entry.get("skus") or []:
            if str(sk or "").strip() in target_skus:
                count += 1
        for mf in entry.get("moved_files") or []:
            if isinstance(mf, str):
                if sku_pat.search(mf):
                    count += 1
            elif isinstance(mf, dict):
                if str(mf.get("sku") or "").strip() in target_skus:
                    count += 1
                else:
                    for k in ("front_file", "back_file", "corners_file", "path"):
                        if sku_pat.search(str(mf.get(k) or "")):
                            count += 1
                            break
    return count


def _count_prototype_sku_refs(prototypes_dir: Path, target_skus: set[str]) -> int:
    if not target_skus:
        return 0
    count = 0
    meta_path = prototypes_dir / "prototypes_meta.json"
    if meta_path.is_file():
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            for entry in (payload.get("prototypes") or []) if isinstance(payload, dict) else []:
                if not isinstance(entry, dict):
                    continue
                hit = False
                if str(entry.get("sku") or "").strip() in target_skus:
                    hit = True
                elif isinstance(entry.get("skus"), list) and any(
                    str(x or "").strip() in target_skus for x in entry["skus"]
                ):
                    hit = True
                if hit:
                    count += 1
        except Exception:
            pass

    if prototypes_dir.is_dir():
        for root_str, dirs, files in os.walk(prototypes_dir):
            dirs[:] = [d for d in sorted(dirs) if not d.startswith(".") and not d.lower().startswith("quarantine")]
            for fn in files:
                fp = Path(root_str) / fn
                if fp.suffix.lower() not in _IMAGE_EXTENSIONS:
                    continue
                f_sku, _ = extract_sku_and_side_from_filename(fn)
                if f_sku in target_skus:
                    count += 1
    return count


def _simultaneous_replace_sku_in_string(
    raw_str: str,
    sku_map: dict[str, str],
    fname_map: dict[str, str],
) -> str:
    if not raw_str:
        return raw_str
    # Check exact filename or path suffix replacement first
    p_obj = Path(raw_str)
    if p_obj.name in fname_map:
        new_name = fname_map[p_obj.name]
        if raw_str == p_obj.name:
            return new_name
        if "/" in raw_str and "\\" not in raw_str:
            parent_posix = p_obj.parent.as_posix()
            return f"{parent_posix}/{new_name}" if parent_posix != "." else new_name
        return str(p_obj.with_name(new_name))

    escaped = "|".join(re.escape(k) for k in sorted(sku_map.keys(), key=len, reverse=True))
    br_re = re.compile(rf"(\[)({escaped})(\])")
    out = br_re.sub(lambda m: f"{m.group(1)}{sku_map[m.group(2)]}{m.group(3)}", raw_str)
    pl_re = re.compile(rf"(^|_)({escaped})(_[FBC]\.[A-Za-z0-9]+$)", re.IGNORECASE)
    out = pl_re.sub(lambda m: f"{m.group(1)}{sku_map[m.group(2)]}{m.group(3)}", out)
    return out


def _update_journal_sku_references(
    journal_file: Path,
    sku_map: dict[str, str],
    fname_map: dict[str, str],
) -> int:
    if not journal_file.is_file() or not sku_map:
        return 0

    updated_entries = 0
    lock_p = journal_file.with_suffix(".json.lock")
    with _cfg.interprocess_file_lock(lock_p, timeout=20.0):
        try:
            raw_obj = json.loads(journal_file.read_text(encoding="utf-8-sig"))
        except Exception:
            return 0

        is_dict_wrapper = isinstance(raw_obj, dict)
        if is_dict_wrapper:
            list_key = "commits" if "commits" in raw_obj else ("entries" if "entries" in raw_obj else "commits")
            entries = list(raw_obj.get(list_key) or [])
        elif isinstance(raw_obj, list):
            list_key = ""
            entries = list(raw_obj)
        else:
            return 0

        any_changed = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_changed = False

            if isinstance(entry.get("skus"), list):
                new_skus = []
                for s in entry["skus"]:
                    s_clean = str(s or "").strip()
                    mapped = sku_map.get(s_clean, s_clean)
                    if mapped != s_clean:
                        entry_changed = True
                    new_skus.append(mapped)
                if entry_changed:
                    entry["skus"] = new_skus

            if isinstance(entry.get("moved_files"), list):
                new_mf: list[Any] = []
                for mf in entry["moved_files"]:
                    if isinstance(mf, str):
                        rep = _simultaneous_replace_sku_in_string(mf, sku_map, fname_map)
                        if rep != mf:
                            entry_changed = True
                        new_mf.append(rep)
                    elif isinstance(mf, dict):
                        mf_copy = dict(mf)
                        sk_v = str(mf_copy.get("sku") or "").strip()
                        if sk_v in sku_map:
                            mf_copy["sku"] = sku_map[sk_v]
                            entry_changed = True
                        for k in ("front_file", "back_file", "corners_file", "path", "src", "dst"):
                            if k in mf_copy and isinstance(mf_copy[k], str):
                                rep_k = _simultaneous_replace_sku_in_string(mf_copy[k], sku_map, fname_map)
                                if rep_k != mf_copy[k]:
                                    mf_copy[k] = rep_k
                                    entry_changed = True
                        new_mf.append(mf_copy)
                    else:
                        new_mf.append(mf)
                entry["moved_files"] = new_mf

            if entry_changed:
                updated_entries += 1
                any_changed = True

        if any_changed:
            if is_dict_wrapper:
                out_payload = dict(raw_obj)
                out_payload[list_key] = entries
                out_payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            else:
                out_payload = entries
            _cfg.atomic_write_text(
                journal_file,
                json.dumps(out_payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

    return updated_entries


def _update_prototypes_sku_references(
    prototypes_dir: Path,
    sku_map: dict[str, str],
    fname_map: dict[str, str],
) -> int:
    if not sku_map:
        return 0

    updated_count = 0
    meta_path = prototypes_dir / "prototypes_meta.json"
    if meta_path.is_file():
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict) and isinstance(payload.get("prototypes"), list):
                meta_changed = False
                for entry in payload["prototypes"]:
                    if not isinstance(entry, dict):
                        continue
                    e_changed = False
                    if "sku" in entry and str(entry.get("sku") or "").strip() in sku_map:
                        entry["sku"] = sku_map[str(entry["sku"]).strip()]
                        e_changed = True
                    if isinstance(entry.get("skus"), list):
                        new_list = []
                        for x in entry["skus"]:
                            xs = str(x or "").strip()
                            mapped = sku_map.get(xs, xs)
                            if mapped != xs:
                                e_changed = True
                            new_list.append(mapped)
                        entry["skus"] = new_list
                    if e_changed:
                        updated_count += 1
                        meta_changed = True
                if meta_changed:
                    _cfg.atomic_write_text(meta_path, json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    # Two-phase rename for any SKU-tagged image files inside Scanner_Prototypes
    if prototypes_dir.is_dir():
        proto_moves: list[tuple[Path, Path, Path]] = []
        tok = uuid.uuid4().hex[:8]
        for root_str, dirs, files in os.walk(prototypes_dir):
            dirs[:] = [d for d in sorted(dirs) if not d.startswith(".") and not d.lower().startswith("quarantine")]
            root_p = Path(root_str)
            for fn in sorted(files):
                fp = root_p / fn
                if fp.suffix.lower() not in _IMAGE_EXTENSIONS:
                    continue
                f_sku, _ = extract_sku_and_side_from_filename(fn)
                if f_sku in sku_map:
                    new_fn = _simultaneous_replace_sku_in_string(fn, sku_map, fname_map)
                    if new_fn != fn:
                        tmp_p = root_p / f"{fp.stem}.__sku_tmp_{tok}{fp.suffix}"
                        dst_p = root_p / new_fn
                        proto_moves.append((fp, tmp_p, dst_p))

        staged: list[tuple[Path, Path]] = []
        for src_p, tmp_p, dst_p in proto_moves:
            if _safe_move_file(src_p, tmp_p):
                staged.append((tmp_p, dst_p))
        for tmp_p, dst_p in staged:
            if _safe_move_file(tmp_p, dst_p):
                updated_count += 1

    return updated_count


def _recompute_copy_numbers_only(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()
    copy_counts: dict[tuple[str, str, str, str, tuple[str, str, str]], int] = defaultdict(int)
    for idx, row in out.iterrows():
        set_name = _db.normalize_set_name(row.get("Set") or "") or "Unknown_Set"
        sub_name = str(row.get("Subset") or "Base").strip() or "Base"
        cnum_str = str(row.get("Card Number") or "0").strip().lstrip("#") or "0"
        player_name = str(row.get("Player") or "Unknown Player").strip() or "Unknown Player"
        design_key = (
            _cfg.norm(set_name),
            _cfg.canonical_subset_key(sub_name, set_name),
            _cfg.norm(cnum_str),
            _cfg.norm(player_name),
            graded_group_key(row),
        )
        copy_counts[design_key] += 1
        out.at[idx, "Copy_Number"] = str(copy_counts[design_key])
    return out


def _bump_sku_counter_high_water_if_needed(inv_file: Path, assigned_skus: list[str]) -> None:
    """Ensures `.sku_counter.json` is >= any newly assigned SKU so future commits never collide."""
    numeric_vals = [int(s) for s in assigned_skus if str(s or "").isdigit()]
    if not numeric_vals:
        return
    target_max = max(numeric_vals)
    counter_file = inv_file.parent / ".sku_counter.json"
    if not counter_file.is_file() and target_max < _cfg.SKU_START:
        return
    lock_p = counter_file.with_suffix(".json.lock")
    try:
        with _cfg.interprocess_file_lock(lock_p, timeout=10.0):
            cur_max = _cfg.SKU_START - 1
            if counter_file.is_file():
                try:
                    raw = json.loads(counter_file.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        cur_max = int(raw.get("last_reserved_sku", cur_max) or cur_max)
                except Exception:
                    pass
            if target_max > cur_max:
                _cfg.atomic_write_text(
                    counter_file,
                    json.dumps(
                        {
                            "last_reserved_sku": int(target_max),
                            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "pid": os.getpid(),
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
    except Exception:
        pass


def preview_edit_sku(
    old_sku: str,
    new_sku: str,
    mode: str = "auto",
    *,
    inventory_file: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    journal_file: Optional[Path | str] = None,
    cache_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Read-only validation and dry-run preview for reassigning `old_sku -> new_sku`
    or swapping `old_sku <-> new_sku`.
    """
    old_s, new_s, fmt_err = _validate_sku_pair(old_sku, new_sku)
    if fmt_err:
        return {
            "ok": False,
            "success": False,
            "valid": False,
            "status_code": 400,
            "error": fmt_err,
        }

    clean_mode = str(mode or "auto").strip().lower() or "auto"
    if clean_mode not in VALID_SKU_EDIT_MODES:
        return {
            "ok": False,
            "success": False,
            "valid": False,
            "status_code": 400,
            "error": f"Invalid SKU edit mode '{clean_mode}'. Expected one of {VALID_SKU_EDIT_MODES}.",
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

    df = _read_inventory_raw_df(inv_path)
    sku_to_row: dict[str, dict[str, Any]] = {}
    for _, r_ser in df.iterrows():
        r_d = r_ser.to_dict()
        sk = str(r_d.get("SKU") or "").strip()
        if sk:
            sku_to_row[sk] = r_d

    if old_s not in sku_to_row:
        return {
            "ok": False,
            "success": False,
            "valid": False,
            "status_code": 400,
            "error": f"Source SKU '{old_s}' does not exist in Inventory.csv.",
        }

    target_exists = new_s in sku_to_row
    collision = target_exists
    recommended_mode = "swap" if target_exists else "reassign"
    effective_mode = recommended_mode if clean_mode == "auto" else clean_mode

    _, sku_side_map = _index_collection_directory(rev_dir)
    preview_tok = "preview"

    src_row = sku_to_row[old_s]
    source_card = _build_card_summary(src_row)
    target_card = _build_card_summary(sku_to_row[new_s]) if target_exists else None

    file_operations, _ = _plan_card_file_renames(
        src_row,
        new_s,
        rev_dir,
        sku_side_map,
        two_phase=target_exists,
        tmp_token=preview_tok,
    )
    if target_exists:
        swap_ops, _ = _plan_card_file_renames(
            sku_to_row[new_s],
            old_s,
            rev_dir,
            sku_side_map,
            two_phase=True,
            tmp_token=preview_tok,
        )
        file_operations.extend(swap_ops)

    warnings: list[str] = []
    if target_exists and target_card is not None:
        warnings.append(
            f"Target SKU {new_s} is already in use by {target_card['player']} "
            f"(#{target_card['card_number']} — {target_card['set']} {target_card['subset']}). "
            "Enable Swap SKUs to swap atomically."
        )
    if clean_mode == "swap" and not target_exists:
        warnings.append(
            f"Target SKU {new_s} is unused; mode 'reassign' will be required instead of 'swap'."
        )
    missing_disk_ops = [
        op for op in file_operations if op["side"] in ("F", "B") and not op["exists_on_disk"]
    ]
    if missing_disk_ops:
        warnings.append(
            f"{len(missing_disk_ops)} expected Front/Back image file(s) were not found on disk in _My_Collection."
        )

    lookup_skus = {old_s, new_s} if target_exists else {old_s}
    journal_refs_count = _count_journal_sku_refs(j_path, lookup_skus)
    prototype_refs_count = _count_prototype_sku_refs(proto_dir, lookup_skus)

    return {
        "ok": True,
        "success": True,
        "valid": True,
        "old_sku": old_s,
        "new_sku": new_s,
        "collision": collision,
        "target_exists": target_exists,
        "can_reassign": not target_exists,
        "can_swap": target_exists,
        "recommended_mode": recommended_mode,
        "mode": effective_mode,
        "source_card": source_card,
        "target_card": target_card,
        "file_operations": file_operations,
        "journal_refs_count": journal_refs_count,
        "prototype_refs_count": prototype_refs_count,
        "warnings": warnings,
    }


def execute_edit_sku(
    old_sku: str,
    new_sku: str,
    mode: str = "reassign",
    allow_swap: bool = False,
    *,
    server_context: Optional[dict[str, Any]] = None,
    inventory_file: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    journal_file: Optional[Path | str] = None,
    cache_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Atomically executes a single-card SKU reassignment (`old_sku -> new_sku`) or a
    two-card SKU swap (`old_sku <-> new_sku`) under `interprocess_file_lock`:
      - Rejects collisions with HTTP 409 unless `mode == "swap"` or `allow_swap=True`.
      - Writes timestamped `Inventory.<YYYYMMDD_HHMMSS>.bak.csv` BEFORE mutating anything.
      - Uses two-phase `<stem>.__sku_tmp_<uuid><ext>` temporary intermediate filenames with
        automatic rollback so swapping two copies of the exact same card never clobbers files.
      - Preserves every card's `"Print Label"`, grading, centering, OCR, and valuation columns.
      - Updates `commit_history.json` and `Scanner_Prototypes` simultaneously.
    """
    old_s, new_s, fmt_err = _validate_sku_pair(old_sku, new_sku)
    if fmt_err:
        return {
            "ok": False,
            "success": False,
            "status_code": 400,
            "error": fmt_err,
        }

    clean_mode = str(mode or "reassign").strip().lower() or "reassign"
    if clean_mode not in VALID_SKU_EDIT_MODES:
        return {
            "ok": False,
            "success": False,
            "status_code": 400,
            "error": f"Invalid SKU edit mode '{clean_mode}'. Expected one of {VALID_SKU_EDIT_MODES}.",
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
    arc_dir = rt["archive_dir"]

    if not inv_path.is_file():
        return {
            "ok": False,
            "success": False,
            "status_code": 400,
            "error": f"Inventory file not found: {inv_path}",
        }

    inv_lock = inv_path.with_suffix(inv_path.suffix + ".lock")
    with _cfg.interprocess_file_lock(inv_lock, timeout=30.0):
        df = _read_inventory_raw_df(inv_path)
        sku_to_idx: dict[str, int] = {}
        for idx, r_ser in df.iterrows():
            sk = str(r_ser.get("SKU") or "").strip()
            if sk:
                sku_to_idx[sk] = int(idx)

        if old_s not in sku_to_idx:
            return {
                "ok": False,
                "success": False,
                "status_code": 400,
                "error": f"Source SKU '{old_s}' does not exist in Inventory.csv.",
            }

        target_exists = new_s in sku_to_idx
        if target_exists and clean_mode != "swap" and not bool(allow_swap):
            t_card = _build_card_summary(df.loc[sku_to_idx[new_s]].to_dict())
            return {
                "ok": False,
                "success": False,
                "status_code": 409,
                "collision": True,
                "target_exists": True,
                "target_card": t_card,
                "error": "Target SKU already exists in Inventory.csv. Enable Swap mode to swap SKUs safely.",
            }

        if not target_exists and clean_mode == "swap":
            return {
                "ok": False,
                "success": False,
                "status_code": 400,
                "collision": False,
                "target_exists": False,
                "error": "Target SKU does not exist in Inventory.csv for swap; use mode='reassign'.",
            }

        effective_mode = "swap" if target_exists else "reassign"
        idx_a = sku_to_idx[old_s]
        idx_b = sku_to_idx[new_s] if effective_mode == "swap" else None

        # 1. Snapshot EVERY row's Print Label by DataFrame index before any mutation
        row_print_label_by_idx: dict[int, str] = {
            int(i): _db.resolve_print_label_value(df.loc[i].to_dict())
            for i in df.index
        }

        # 2. Build two-phase temporary file rename plan
        _, sku_side_map = _index_collection_directory(rev_dir)
        tmp_uuid = uuid.uuid4().hex[:10]

        row_a_dict = df.loc[idx_a].to_dict()
        ops_a, new_cols_a = _plan_card_file_renames(
            row_a_dict,
            new_s,
            rev_dir,
            sku_side_map,
            two_phase=True,
            tmp_token=tmp_uuid,
        )
        all_ops = list(ops_a)
        new_cols_b: dict[str, str] = {}
        if effective_mode == "swap" and idx_b is not None:
            row_b_dict = df.loc[idx_b].to_dict()
            ops_b, new_cols_b = _plan_card_file_renames(
                row_b_dict,
                old_s,
                rev_dir,
                sku_side_map,
                two_phase=True,
                tmp_token=tmp_uuid,
            )
            all_ops.extend(ops_b)

        # Also plan two-phase moves for any _Raw_Originals sidecars inside isolated roots
        sidecar_moves: list[tuple[Path, Path, Path]] = []
        try:
            from Core.image_deskew import get_raw_original_path, resolve_existing_raw_original_path

            arc_raw_root = arc_dir / "_Raw_Originals"
            for s_idx, op in enumerate(all_ops):
                if not op["exists_on_disk"] or op["side"] not in ("F", "B"):
                    continue
                src_img = Path(op["src_path"])
                dst_img = Path(op["dst_path"])
                raw_src = None
                # Check local _Raw_Originals first, then isolated archive _Raw_Originals
                local_raw = src_img.parent / "_Raw_Originals" / src_img.name
                if local_raw.is_file():
                    raw_src = local_raw
                    raw_dst = dst_img.parent / "_Raw_Originals" / dst_img.name
                else:
                    cand_arc = get_raw_original_path(src_img, archive_root=arc_raw_root)
                    if cand_arc.is_file():
                        raw_src = cand_arc
                        raw_dst = get_raw_original_path(dst_img, archive_root=arc_raw_root)
                    else:
                        resolved_r = resolve_existing_raw_original_path(src_img)
                        if resolved_r is not None and resolved_r.is_file() and (
                            _is_path_under_dir(resolved_r, rev_dir) or _is_path_under_dir(resolved_r, arc_dir)
                        ):
                            raw_src = resolved_r
                            raw_dst = get_raw_original_path(dst_img, archive_root=arc_raw_root)
                if raw_src is not None and raw_src.is_file():
                    raw_tmp = raw_dst.with_name(
                        f"{raw_dst.stem}.__sku_tmp_{tmp_uuid}_raw_{s_idx}{raw_dst.suffix}"
                    )
                    sidecar_moves.append((raw_src, raw_tmp, raw_dst))
        except Exception:
            sidecar_moves = []

        # 3. Write timestamped `.bak.csv` backup FIRST before moving files or saving CSV
        backup_path = _create_inventory_backup(inv_path)

        # 4. Execute Two-Phase File Renames (`src -> tmp -> dst`) with full rollback on error
        disk_ops = [op for op in all_ops if op["exists_on_disk"]]
        phase1_done: list[tuple[Path, Path]] = []  # (src, tmp)
        phase2_done: list[tuple[Path, Path, Path]] = []  # (src, tmp, dst)
        sidecar_p1: list[tuple[Path, Path]] = []
        sidecar_p2: list[tuple[Path, Path, Path]] = []

        try:
            for op in disk_ops:
                s_p = Path(op["src_path"])
                t_p = Path(op["tmp_path"])
                if not _safe_move_file(s_p, t_p):
                    raise OSError(f"Failed staging '{s_p.name}' to temporary file '{t_p.name}'.")
                phase1_done.append((s_p, t_p))

            for r_src, r_tmp, _r_dst in sidecar_moves:
                if _safe_move_file(r_src, r_tmp):
                    sidecar_p1.append((r_src, r_tmp))

            for op in disk_ops:
                s_p = Path(op["src_path"])
                t_p = Path(op["tmp_path"])
                d_p = Path(op["dst_path"])
                if not _safe_move_file(t_p, d_p):
                    raise OSError(f"Failed moving temporary file '{t_p.name}' to '{d_p.name}'.")
                phase2_done.append((s_p, t_p, d_p))

            for r_src, r_tmp, r_dst in sidecar_moves:
                if r_tmp.is_file() and _safe_move_file(r_tmp, r_dst):
                    sidecar_p2.append((r_src, r_tmp, r_dst))
        except Exception as move_exc:
            # Rollback Phase 2 -> tmp, then Phase 1 -> original src
            for _s_p, t_p, d_p in reversed(phase2_done):
                if d_p.is_file():
                    _safe_move_file(d_p, t_p)
            for s_p, t_p in reversed(phase1_done):
                if t_p.is_file():
                    _safe_move_file(t_p, s_p)
            for _rs, rt_p, rd_p in reversed(sidecar_p2):
                if rd_p.is_file():
                    _safe_move_file(rd_p, rt_p)
            for rs_p, rt_p in reversed(sidecar_p1):
                if rt_p.is_file():
                    _safe_move_file(rt_p, rs_p)
            return {
                "ok": False,
                "success": False,
                "status_code": 500,
                "error": f"Atomic file rename rolled back cleanly after error: {move_exc}",
            }

        for op in disk_ops:
            old_parent = Path(op["src_path"]).parent
            if old_parent != Path(op["dst_path"]).parent:
                _prune_empty_dirs_under(old_parent, rev_dir)

        renamed_files = [
            {
                "owner_old_sku": op["owner_old_sku"],
                "owner_new_sku": op["owner_new_sku"],
                "side": op["side"],
                "old_filename": op["src_filename"],
                "new_filename": op["dst_filename"],
                "old_path": op["src_path"],
                "new_path": op["dst_path"],
            }
            for op in disk_ops
        ]

        # 5. Update Inventory DataFrame preserving ALL grading/valuation/status/Print Label columns
        out_df = df.copy()
        out_df.at[idx_a, "SKU"] = new_s
        for col_k, col_v in new_cols_a.items():
            if col_k not in out_df.columns:
                out_df[col_k] = ""
            out_df.at[idx_a, col_k] = col_v

        if effective_mode == "swap" and idx_b is not None:
            out_df.at[idx_b, "SKU"] = old_s
            for col_k, col_v in new_cols_b.items():
                if col_k not in out_df.columns:
                    out_df[col_k] = ""
                out_df.at[idx_b, col_k] = col_v

        out_df = _prepare_df_for_inventory_save(out_df)
        out_df = _recompute_copy_numbers_only(out_df)

        # Re-apply snapshotted Print Label strictly per row index so "No" is NEVER reset
        for r_i, pl_snap in row_print_label_by_idx.items():
            if r_i in out_df.index:
                out_df.at[r_i, "Print Label"] = "No" if pl_snap == "No" else "Yes"
                out_df.at[r_i, "Label_Printed"] = "True" if pl_snap == "No" else "False"

        _cfg.atomic_write_bytes(
            inv_path,
            lambda tmp_p: out_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )

        _bump_sku_counter_high_water_if_needed(
            inv_path,
            [new_s, old_s] if effective_mode == "swap" else [new_s],
        )

    # 6. Simultaneously update commit_history.json and Scanner_Prototypes
    sku_map = {old_s: new_s, new_s: old_s} if effective_mode == "swap" else {old_s: new_s}
    fname_map = {op["src_filename"]: op["dst_filename"] for op in all_ops if op["src_filename"] != op["dst_filename"]}

    journal_updated_count = _update_journal_sku_references(j_path, sku_map, fname_map)
    prototypes_updated_count = _update_prototypes_sku_references(proto_dir, sku_map, fname_map)

    if isinstance(server_context, dict):
        clear_fn = server_context.get("clear_hub_caches")
        if callable(clear_fn):
            try:
                clear_fn("inventory")
            except Exception:
                pass

    updated_source_card = _build_card_summary(out_df.loc[idx_a].to_dict())
    updated_target_card = (
        _build_card_summary(out_df.loc[idx_b].to_dict())
        if (effective_mode == "swap" and idx_b is not None)
        else None
    )
    updated_records = out_df.fillna("").to_dict(orient="records")

    return {
        "ok": True,
        "success": True,
        "mode": effective_mode,
        "swapped": effective_mode == "swap",
        "old_sku": old_s,
        "new_sku": new_s,
        "backup_path": str(backup_path),
        "renamed_files": renamed_files,
        "renamed_files_count": len(renamed_files),
        "journal_updated": bool(journal_updated_count > 0),
        "journal_updated_count": journal_updated_count,
        "prototypes_updated": bool(prototypes_updated_count > 0),
        "prototypes_updated_count": prototypes_updated_count,
        "print_label_preserved": True,
        "source_card": updated_source_card,
        "target_card": updated_target_card,
        "rows": updated_records,
    }


__all__ = [
    "VALID_SKU_EDIT_MODES",
    "execute_edit_sku",
    "preview_edit_sku",
]
