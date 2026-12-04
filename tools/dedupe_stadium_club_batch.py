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
) -> dict:
    """
    Safely inspects (dry-run by default) or deduplicates duplicate committed rows in an
    inventory CSV scoped to `(source_batch, target_set)`.

    - Groups duplicate commits of the same physical card within that `(source_batch, target_set)`
      while preserving genuine multi-copy pulls distinguished by non-empty `Source_PDF`/`Source_File`.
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
            "removed_skus": [],
            "kept_skus": [],
            "print_label_no_preserved": 0,
        }

    s_col = "Subset" if "Subset" in df.columns else ("Subset_Parallel" if "Subset_Parallel" in df.columns else "Subset")
    c_col = "Card Number" if "Card Number" in df.columns else ("Card_Number" if "Card_Number" in df.columns else "Card Number")
    reviewed_root = Path(getattr(_db, "REVIEWED_CARDS_DIR", _cfg.REVIEWED_CARDS_DIR))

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
            "removed_skus": [],
            "kept_skus": [str(df.at[i, "SKU"]).strip() for i in scope_indices if "SKU" in df.columns],
            "print_label_no_preserved": 0,
        }

    # Check if provenance distinguishes genuine multi-copy pulls in this scope
    def _row_provenance(row_d: dict) -> str:
        for pk in ("Source_PDF", "Source_File", "Original_PDF", "PDF_File"):
            pv = str(row_d.get(pk) or "").strip()
            if pv:
                return pv.lower()
        return ""

    # Group scoped indices by physical card identity (+ non-empty scan provenance if present)
    groups: dict[tuple, list[int]] = defaultdict(list)
    for idx in scope_indices:
        row_d = df.loc[idx].to_dict()
        r_set = _db.normalize_set_name(row_d.get("Set") or "")
        r_sub = str(row_d.get(s_col) or "Base").strip() or "Base"
        r_cnum = str(row_d.get(c_col) or "0").strip().lstrip("#") or "0"
        r_plr = str(row_d.get("Player") or "").strip()
        prov = _row_provenance(row_d)
        card_key = (
            _cfg.norm(r_set),
            _cfg.canonical_subset_key(r_sub, r_set),
            _cfg.norm(r_cnum),
            _cfg.norm(r_plr),
            graded_group_key(row_d),
            prov,
        )
        groups[card_key].append(idx)

    def _row_score(idx: int) -> tuple[int, int, int, int]:
        row_d = df.loc[idx].to_dict()
        r_set = _db.normalize_set_name(row_d.get("Set") or "")
        set_dir = reviewed_root / _cfg.sanitize_filename_part(r_set)
        front_fn = str(row_d.get("Front_File") or "").strip()
        back_fn = str(row_d.get("Back_File") or "").strip()
        has_disk_file = int(
            (bool(front_fn) and (set_dir / front_fn).is_file())
            or (bool(back_fn) and (set_dir / back_fn).is_file())
        )
        is_no = int(_db.resolve_print_label_value(row_d) == "No")
        has_price = int(bool(str(row_d.get("Raw_Price") or "").strip() or str(row_d.get("Rec_Sale_Price") or "").strip()))
        sku_str = str(row_d.get("SKU") or "").strip()
        neg_sku = -int(sku_str) if sku_str.isdigit() else -999999999
        return (has_disk_file, is_no, has_price, neg_sku)

    indices_to_drop: set[int] = set()
    kept_skus: list[str] = []
    removed_skus: list[str] = []
    preserved_no_count = 0
    out_df = df.copy()

    for _, grp_idxs in groups.items():
        if len(grp_idxs) == 1:
            kept_idx = grp_idxs[0]
            kept_skus.append(str(out_df.at[kept_idx, "SKU"]).strip() if "SKU" in out_df.columns else "")
            continue

        # Pick survivor with highest quality score (disk image -> No label -> priced -> earliest SKU)
        best_idx = max(grp_idxs, key=_row_score)
        kept_skus.append(str(out_df.at[best_idx, "SKU"]).strip() if "SKU" in out_df.columns else "")

        any_no = any(_db.resolve_print_label_value(out_df.loc[i].to_dict()) == "No" for i in grp_idxs)
        if any_no:
            if "Print Label" not in out_df.columns:
                out_df["Print Label"] = ""
            if "Label_Printed" not in out_df.columns:
                out_df["Label_Printed"] = ""
            out_df.at[best_idx, "Print Label"] = "No"
            out_df.at[best_idx, "Label_Printed"] = "True"
            preserved_no_count += 1

        # Fill blank image/price columns on survivor from duplicates if missing
        for fill_col in ("Front_File", "Back_File", "Corners_File", "Raw_Price", "Rec_Sale_Price", "Min_Sale_Price"):
            if fill_col in out_df.columns and not str(out_df.at[best_idx, fill_col] or "").strip():
                for i in grp_idxs:
                    cand_v = str(out_df.at[i, fill_col] or "").strip()
                    if cand_v:
                        out_df.at[best_idx, fill_col] = cand_v
                        break

        for i in grp_idxs:
            if i != best_idx:
                indices_to_drop.add(i)
                if "SKU" in out_df.columns:
                    removed_skus.append(str(out_df.at[i, "SKU"]).strip())

    out_df = out_df.drop(index=list(indices_to_drop)).reset_index(drop=True)
    out_df = _db.normalize_print_label_df(out_df)
    out_df = _recompute_copy_numbers(out_df)

    removed_count = len(indices_to_drop)
    scope_after = scope_before - removed_count
    backup_path_str = ""

    if apply and removed_count > 0:
        ts_bak = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak_path = target_csv.with_name(f"{target_csv.stem}.{ts_bak}.bak.csv")
        orig_bytes = target_csv.read_bytes()
        _cfg.atomic_write_bytes(bak_path, lambda tmp_p: tmp_p.write_bytes(orig_bytes))
        backup_path_str = str(bak_path)

        lock_p = target_csv.with_suffix(target_csv.suffix + ".lock")
        with _cfg.interprocess_file_lock(lock_p):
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
        default=str(_cfg.INVENTORY_FILE),
        help="Path to Inventory.csv",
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

    res = dedupe_batch_inventory_rows(
        csv_path=Path(args.csv),
        source_batch=args.source_batch,
        target_set=args.target_set,
        apply=do_apply,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
