from __future__ import annotations
# ==============================================================================
# tools/dedupe_stadium_club_batch.py - SAFE DRY-RUN / APPLY BATCH DEDUPLICATION
# ==============================================================================
import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import Core.config as _cfg
import Core.database as _db
from Core.graded_cards import graded_group_key
from Core.inventory_auditor import (
    _derive_reunited_target_path,
    _index_collection_directory,
    _resolve_runtime_paths,
    _safe_move_file,
    build_card_scan_signature,
    detect_split_asset_duplicates,
    file_belongs_to_sku,
    resolve_row_owned_image,
)


def _recompute_copy_numbers(df: pd.DataFrame) -> pd.DataFrame:
    """Recomputes sequential Copy_Number (1, 2, 3...) across the inventory DataFrame."""
    if df.empty:
        return df
    out = df.copy()
    copy_counts: dict[tuple[str, str, str, str, tuple[str, str, str]], int] = defaultdict(int)
    s_col = "Subset" if "Subset" in out.columns else "Subset_Parallel"
    c_col = "Card Number" if "Card Number" in out.columns else "Card_Number"
    for idx, row in out.iterrows():
        set_name = _db.normalize_set_name(row.get("Set", "")) or "Unknown_Set"
        sub_name = str(row.get(s_col, "Base") or "Base").strip() or "Base"
        cnum_str = str(row.get(c_col, "0") or "0").strip().lstrip("#") or "0"
        player_name = str(row.get("Player", "Unknown Player") or "Unknown Player").strip() or "Unknown Player"
        design_key = (
            _cfg.norm(set_name),
            _cfg.canonical_subset_key(sub_name, set_name),
            _cfg.norm(cnum_str),
            _cfg.norm(player_name),
            graded_group_key(row),
        )
        copy_counts[design_key] += 1
        if "Copy_Number" in out.columns:
            out.at[idx, "Copy_Number"] = str(copy_counts[design_key])
    return out


def dedupe_batch_inventory_rows(
    csv_path: Path | str,
    source_batch: str = "Penny_Sleeves_-_12022026_-_142231",
    target_set: str = "2025 Topps Stadium Club",
    apply: bool = False,
    reviewed_dir: Optional[Path | str] = None,
) -> dict:
    """
    Safely inspects (dry-run by default) or deduplicates duplicate committed rows in an
    inventory CSV scoped to `(source_batch, target_set)`.

    - Groups rows using the canonical 10-field card+scan signature (`build_card_scan_signature`),
      graded slab key, and non-empty `Source_PDF`/`Source_File` provenance.
    - Enforces strict `[SKU]` disk image ownership (`resolve_row_owned_image` / `file_belongs_to_sku`)
      so imageless ghost rows (`1012669`–`1012734`) are cleanly separated from real imaged rows
      (`1012450`–`1012668`) while genuine multi-copy scans that both own real disk images are protected.
    - Preserves `Print Label = "No"` if ANY duplicate row in the group was `"No"` / printed.
    - Never deletes surviving SKU image files on disk.
    - When `apply=True` and duplicates exist, writes a timestamped `.bak.csv` before atomic save
      and re-syncs `Copy_Number`.
    """
    target_csv = Path(csv_path)
    if not target_csv.is_file():
        return {
            "success": False,
            "error": f"CSV file not found: {target_csv}",
            "csv_path": str(target_csv),
        }

    df = pd.read_csv(target_csv, dtype=str, keep_default_na=False)
    total_before = int(len(df))
    target_set_norm = _db.normalize_set_name(target_set) if target_set else ""
    src_batch_clean = str(source_batch or "").strip()

    if df.empty:
        return {
            "success": True,
            "csv_path": str(target_csv),
            "source_batch": src_batch_clean,
            "target_set": target_set_norm,
            "dry_run": not apply,
            "applied": False,
            "backup_path": "",
            "total_inventory_before": 0,
            "total_inventory_after": 0,
            "scope_rows_before": 0,
            "scope_rows_after": 0,
            "duplicates_removed": 0,
            "reunited_count": 0,
            "reunited_pairs": [],
            "removed_skus": [],
            "kept_skus": [],
            "print_label_no_preserved": 0,
        }

    rt = _resolve_runtime_paths(inventory_file=target_csv, reviewed_dir=reviewed_dir)
    reviewed_root = rt["reviewed_dir"]
    _, sku_side_map = _index_collection_directory(reviewed_root)

    # Determine which row indices belong to the target (source_batch, target_set) scope
    scope_indices: list[int] = []
    for idx, row in df.iterrows():
        row_sb = str(row.get("Source_Batch") or "").strip()
        row_set = _db.normalize_set_name(row.get("Set") or "")
        if src_batch_clean and row_sb != src_batch_clean:
            continue
        if target_set_norm and row_set != target_set_norm:
            continue
        scope_indices.append(idx)

    scope_before = len(scope_indices)
    if scope_before <= 1:
        return {
            "success": True,
            "csv_path": str(target_csv),
            "source_batch": src_batch_clean,
            "target_set": target_set_norm,
            "dry_run": not apply,
            "applied": False,
            "backup_path": "",
            "total_inventory_before": total_before,
            "total_inventory_after": total_before,
            "scope_rows_before": scope_before,
            "scope_rows_after": scope_before,
            "duplicates_removed": 0,
            "reunited_count": 0,
            "reunited_pairs": [],
            "removed_skus": [],
            "kept_skus": [str(df.at[i, "SKU"]).strip() for i in scope_indices if "SKU" in df.columns],
            "print_label_no_preserved": 0,
        }

    def _row_provenance(row_d: dict) -> str:
        for pk in ("Source_PDF", "Source_File", "Original_PDF", "PDF_File"):
            pv = str(row_d.get(pk) or "").strip()
            if pv:
                return pv.lower()
        return ""

    def _owns_disk_image(idx: int) -> bool:
        row_d = df.loc[idx].to_dict()
        return (
            resolve_row_owned_image(row_d, "F", reviewed_root, sku_side_map) is not None
            or resolve_row_owned_image(row_d, "B", reviewed_root, sku_side_map) is not None
        )

    def _has_scan_telemetry(row_d: dict) -> bool:
        return any(
            bool(str(row_d.get(k) or "").strip())
            for k in ("Centering_LR", "Centering_TB", "Est_PSA", "OCR_Confidence", "Template_Similarity")
        )

    # First detect any Split-Asset Duplicates in scope (where original SKU owns _C and
    # duplicate SKU stole _F + _B) so original _C-owning SKUs are reunited rather than dropped!
    scope_asset_records: list[dict] = []
    sku_to_scope_idx: dict[str, int] = {}
    for idx in scope_indices:
        row_d = df.loc[idx].to_dict()
        sk_s = str(row_d.get("SKU") or "").strip()
        if sk_s:
            sku_to_scope_idx[sk_s] = idx
        scope_asset_records.append(
            {
                "row_idx": int(idx),
                "row": row_d,
                "sku": sk_s,
                "norm_set": _db.normalize_set_name(row_d.get("Set") or "") or "Unknown_Set",
                "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or "Base").strip() or "Base",
                "card_number": str(row_d.get("Card Number") or row_d.get("Card_Number") or "0").strip().lstrip("#") or "0",
                "player": str(row_d.get("Player") or "Unknown Player").strip() or "Unknown Player",
                "is_graded": bool(_db.is_card_graded(row_d)),
                "actual_f": resolve_row_owned_image(row_d, "F", reviewed_root, sku_side_map),
                "actual_b": resolve_row_owned_image(row_d, "B", reviewed_root, sku_side_map),
                "actual_c": resolve_row_owned_image(row_d, "C", reviewed_root, sku_side_map),
            }
        )

    split_pairs = detect_split_asset_duplicates(scope_asset_records)
    split_handled_skus: set[str] = set()
    for sp in split_pairs:
        split_handled_skus.add(sp["original_sku"])
        split_handled_skus.add(sp["duplicate_sku"])

    # Group remaining scoped indices by 10-field card+scan signature (+ graded key + non-empty provenance)
    groups: dict[tuple, list[int]] = defaultdict(list)
    for idx in scope_indices:
        row_d = df.loc[idx].to_dict()
        sk_s = str(row_d.get("SKU") or "").strip()
        if sk_s in split_handled_skus:
            continue
        prov = _row_provenance(row_d)
        sig_key = (
            build_card_scan_signature(row_d),
            graded_group_key(row_d),
            prov,
        )
        groups[sig_key].append(idx)

    owned_cache: dict[int, bool] = {idx: _owns_disk_image(idx) for idx in scope_indices}

    def _row_score(idx: int) -> tuple[int, int, int, int]:
        row_d = df.loc[idx].to_dict()
        has_disk_file = int(owned_cache.get(idx, False))
        is_no = int(_db.resolve_print_label_value(row_d) == "No")
        has_price = int(
            bool(str(row_d.get("Raw_Price") or "").strip() or str(row_d.get("Rec_Sale_Price") or "").strip())
        )
        sku_str = str(row_d.get("SKU") or "").strip()
        neg_sku = -int(sku_str) if sku_str.isdigit() else -999999999
        return (has_disk_file, is_no, has_price, neg_sku)

    indices_to_drop: set[int] = set()
    kept_skus: list[str] = []
    removed_skus: list[str] = []
    reunited_pairs_out: list[dict] = []
    pending_split_moves: list[tuple[Path, Path, Path, Path]] = []
    preserved_no_count = 0
    out_df = df.copy()

    # Snapshot every row's resolved Print Label before mutation
    surviving_print_label: dict[int, str] = {
        int(idx): _db.resolve_print_label_value(out_df.loc[idx].to_dict())
        for idx in out_df.index
    }

    for sp in split_pairs:
        orig_sku = sp["original_sku"]
        dup_sku = sp["duplicate_sku"]
        orig_idx = sku_to_scope_idx.get(orig_sku)
        dup_idx = sku_to_scope_idx.get(dup_sku)
        if orig_idx is None or dup_idx is None:
            continue
        orig_row_d = out_df.loc[orig_idx].to_dict()
        dup_row_d = out_df.loc[dup_idx].to_dict()
        orig_c_p = Path(sp["original_c_path"]) if sp.get("original_c_path") else None
        src_f_p = Path(sp["stolen_f_path"]) if sp.get("stolen_f_path") else None
        src_b_p = Path(sp["stolen_b_path"]) if sp.get("stolen_b_path") else None
        if src_f_p is None or src_b_p is None:
            continue

        dst_f_p = _derive_reunited_target_path(orig_row_d, orig_sku, orig_c_p, src_f_p, "F", reviewed_root)
        dst_b_p = _derive_reunited_target_path(orig_row_d, orig_sku, orig_c_p, src_b_p, "B", reviewed_root)
        pending_split_moves.append((src_f_p, dst_f_p, src_b_p, dst_b_p))

        if "Front_File" in out_df.columns:
            out_df.at[orig_idx, "Front_File"] = dst_f_p.name
        if "Back_File" in out_df.columns:
            out_df.at[orig_idx, "Back_File"] = dst_b_p.name
        if "Corners_File" in out_df.columns and orig_c_p is not None:
            out_df.at[orig_idx, "Corners_File"] = orig_c_p.name

        for fill_col in ("Raw_Price", "Rec_Sale_Price", "Min_Sale_Price"):
            if fill_col in out_df.columns and not str(out_df.at[orig_idx, fill_col] or "").strip():
                cand_v = str(dup_row_d.get(fill_col) or "").strip()
                if cand_v:
                    out_df.at[orig_idx, fill_col] = cand_v

        if surviving_print_label.get(int(orig_idx)) == "No" or surviving_print_label.get(int(dup_idx)) == "No":
            surviving_print_label[int(orig_idx)] = "No"
            preserved_no_count += 1

        kept_skus.append(orig_sku)
        removed_skus.append(dup_sku)
        indices_to_drop.add(dup_idx)
        sp_out = dict(sp)
        sp_out["reunited_f_file"] = dst_f_p.name
        sp_out["reunited_b_file"] = dst_b_p.name
        reunited_pairs_out.append(sp_out)

    for _, grp_idxs in groups.items():
        if len(grp_idxs) == 1:
            kept_idx = grp_idxs[0]
            kept_skus.append(str(out_df.at[kept_idx, "SKU"]).strip() if "SKU" in out_df.columns else "")
            continue

        real_idxs = [i for i in grp_idxs if owned_cache.get(i, False)]
        ghost_idxs = [i for i in grp_idxs if not owned_cache.get(i, False)]

        if real_idxs and ghost_idxs:
            # Primary Stadium Club case: 1+ real imaged row(s) and 1+ imageless ghost row(s).
            # Keep ALL real imaged rows; remove ONLY imageless ghost rows!
            best_real_idx = max(real_idxs, key=_row_score)
            for r_i in real_idxs:
                kept_skus.append(str(out_df.at[r_i, "SKU"]).strip() if "SKU" in out_df.columns else "")

            any_no = any(surviving_print_label.get(int(i)) == "No" for i in grp_idxs)
            if any_no:
                surviving_print_label[int(best_real_idx)] = "No"
                preserved_no_count += 1

            for fill_col in ("Raw_Price", "Rec_Sale_Price", "Min_Sale_Price"):
                if fill_col in out_df.columns and not str(out_df.at[best_real_idx, fill_col] or "").strip():
                    for g_i in ghost_idxs:
                        cand_v = str(out_df.at[g_i, fill_col] or "").strip()
                        if cand_v:
                            out_df.at[best_real_idx, fill_col] = cand_v
                            break

            for g_i in ghost_idxs:
                indices_to_drop.add(g_i)
                if "SKU" in out_df.columns:
                    removed_skus.append(str(out_df.at[g_i, "SKU"]).strip())
            continue

        if len(real_idxs) >= 2 and not ghost_idxs:
            # Both rows own distinct real disk images: if they carry scan telemetry, keep both copies!
            if any(_has_scan_telemetry(out_df.loc[i].to_dict()) for i in real_idxs):
                for r_i in real_idxs:
                    kept_skus.append(str(out_df.at[r_i, "SKU"]).strip() if "SKU" in out_df.columns else "")
                continue

        # Fallback for synthetic fixtures where either no disk images exist or all scan telemetry is blank
        best_idx = max(grp_idxs, key=_row_score)
        best_sku = str(out_df.at[best_idx, "SKU"]).strip() if "SKU" in out_df.columns else ""
        kept_skus.append(best_sku)

        any_no = any(surviving_print_label.get(int(i)) == "No" for i in grp_idxs)
        if any_no:
            surviving_print_label[int(best_idx)] = "No"
            preserved_no_count += 1

        for fill_col in ("Front_File", "Back_File", "Corners_File", "Raw_Price", "Rec_Sale_Price", "Min_Sale_Price"):
            if fill_col in out_df.columns and not str(out_df.at[best_idx, fill_col] or "").strip():
                for i in grp_idxs:
                    cand_v = str(out_df.at[i, fill_col] or "").strip()
                    if not cand_v:
                        continue
                    if fill_col in ("Front_File", "Back_File", "Corners_File") and not file_belongs_to_sku(cand_v, best_sku):
                        continue
                    out_df.at[best_idx, fill_col] = cand_v
                    break

        for i in grp_idxs:
            if i != best_idx:
                indices_to_drop.add(i)
                if "SKU" in out_df.columns:
                    removed_skus.append(str(out_df.at[i, "SKU"]).strip())

    if "Print Label" not in out_df.columns:
        out_df["Print Label"] = ""
    if "Label_Printed" not in out_df.columns:
        out_df["Label_Printed"] = ""
    for row_i in out_df.index:
        if row_i in indices_to_drop:
            continue
        pl_v = surviving_print_label.get(int(row_i), "Yes")
        out_df.at[row_i, "Print Label"] = "No" if pl_v == "No" else "Yes"
        out_df.at[row_i, "Label_Printed"] = "True" if pl_v == "No" else "False"

    out_df = out_df.drop(index=list(indices_to_drop)).reset_index(drop=True)
    out_df = _db.normalize_print_label_df(out_df)
    out_df = _recompute_copy_numbers(out_df)

    removed_count = len(indices_to_drop)
    scope_after = scope_before - removed_count
    backup_path_str = ""

    if apply and removed_count > 0:
        lock_p = target_csv.with_suffix(target_csv.suffix + ".lock")
        with _cfg.interprocess_file_lock(lock_p):
            ts_bak = datetime.now().strftime("%Y%m%d_%H%M%S")
            bak_path = target_csv.with_name(f"{target_csv.stem}.{ts_bak}.bak.csv")
            orig_bytes = target_csv.read_bytes()
            _cfg.atomic_write_bytes(bak_path, lambda tmp_p: tmp_p.write_bytes(orig_bytes))
            backup_path_str = str(bak_path)
            for src_f_p, dst_f_p, src_b_p, dst_b_p in pending_split_moves:
                if src_f_p.is_file() and src_b_p.is_file():
                    if _safe_move_file(src_f_p, dst_f_p):
                        if not _safe_move_file(src_b_p, dst_b_p):
                            _safe_move_file(dst_f_p, src_f_p)
            _cfg.atomic_write_bytes(
                target_csv,
                lambda tmp_p: out_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
            )

    return {
        "success": True,
        "csv_path": str(target_csv),
        "source_batch": src_batch_clean,
        "target_set": target_set_norm,
        "dry_run": not apply,
        "applied": bool(apply and removed_count > 0),
        "backup_path": backup_path_str,
        "total_inventory_before": total_before,
        "total_inventory_after": int(len(out_df)),
        "scope_rows_before": scope_before,
        "scope_rows_after": scope_after,
        "duplicates_removed": removed_count,
        "reunited_count": len(reunited_pairs_out),
        "reunited_pairs": reunited_pairs_out,
        "removed_skus": removed_skus,
        "kept_skus": kept_skus,
        "print_label_no_preserved": preserved_no_count,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely deduplicate duplicate committed batch rows in Inventory.csv (dry-run by default)."
    )
    parser.add_argument(
        "--csv",
        default=None,
        help="Path to Inventory.csv",
    )
    parser.add_argument(
        "--reviewed-dir",
        default=None,
        help="Optional path to _My_Collection directory",
    )
    parser.add_argument(
        "--source-batch",
        default="Penny_Sleeves_-_12022026_-_142231",
        help="Target Source_Batch folder name",
    )
    parser.add_argument(
        "--set",
        dest="target_set",
        default="2025 Topps Stadium Club",
        help="Target Set name",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply changes atomically with timestamped .bak.csv backup (default is --dry-run)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Inspect only without modifying disk (default)",
    )
    args = parser.parse_args(argv)
    do_apply = bool(args.apply and not args.dry_run)
    rt = _resolve_runtime_paths(
        inventory_file=args.csv,
        reviewed_dir=args.reviewed_dir,
    )

    res = dedupe_batch_inventory_rows(
        csv_path=rt["inventory_file"],
        source_batch=args.source_batch,
        target_set=args.target_set,
        apply=do_apply,
        reviewed_dir=rt["reviewed_dir"],
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
