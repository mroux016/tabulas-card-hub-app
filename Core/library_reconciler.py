from __future__ import annotations
# ==============================================================================
# Core/library_reconciler.py - TWO-WAY DOWNLOAD <-> CHECKLIST RECONCILIATION
# ==============================================================================
# Audits and optionally repairs mismatches in BOTH directions:
#   1. Checklist -> Disk: Rows marked Front_Downloaded / Back_Downloaded ('Yes')
#      whose image files are missing, 0-byte, or have corrupt/invalid headers.
#   2. Disk -> Checklist: Valid card images (.png/.jpg/.jpeg, excluding *_C.*
#      corner sheets) in Reference_Library (and optional _My_Collection) whose
#      checklist flags are not marked downloaded, plus orphaned/unaccounted
#      images that do not match any checklist row.
#
# Supports safe dry-run previews (apply_fixes=False) and atomic CSV updates
# (apply_fixes=True) guarded by `interprocess_file_lock` + `atomic_write_text`.
# ==============================================================================

import csv
import io
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Optional

from Core.config import (
    CHECKLIST_COLUMNS,
    CHECKLIST_PATH,
    REFERENCE_TEMPLATES_DIR,
    atomic_write_text,
    canonical_set_key,
    canonical_subset_key,
    interprocess_file_lock,
    norm,
    normalize_numeric_tcdb_cid,
    parse_unified_card_filename,
    sanitize_filename_part,
)

__version__ = "0.25.0-beta.7"

VALID_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg"})
_CORNER_SHEET_STEM_RE = re.compile(r"_c$", re.IGNORECASE)
_TRUTHY_FLAGS: frozenset[str] = frozenset({"yes", "y", "true", "1"})
_SAMPLE_CAP = 50


def _is_truthy_flag(val: Any) -> bool:
    return str(val or "").strip().lower() in _TRUTHY_FLAGS


def _is_corner_sheet(path: Path) -> bool:
    """Returns True for `*_C.png` / `*_C.jpg` / `*_C.jpeg` corner inspection sheets."""
    return bool(_CORNER_SHEET_STEM_RE.search(path.stem))


def _validate_image_file(path: Path) -> tuple[bool, str]:
    """
    Fast, zero-dependency image integrity check:
      - Exists and is a regular file
      - Non-empty (> 0 bytes)
      - Valid JPEG (`FF D8 FF`) or PNG (`89 50 4E 47 0D 0A 1A 0A`) magic header
    """
    try:
        if not path.exists() or not path.is_file():
            return False, "missing_on_disk"
        size = path.stat().st_size
        if size <= 0:
            return False, "empty_file"
        with open(path, "rb") as fh:
            head = fh.read(16)
        if head.startswith(b"\xff\xd8\xff"):
            return True, "ok"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return True, "ok"
        return False, "corrupt_image_header"
    except OSError as exc:
        return False, f"read_error:{exc}"


def _build_row_design_keys(
    set_name: str,
    subset_name: str,
    card_number: str,
) -> set[tuple[str, str, str]]:
    """
    Computes canonical `(set_key, subset_key, norm_card_number)` lookup keys for a
    checklist row, including the stem-truncated variant produced by `build_card_image_stem`.
    """
    keys: set[tuple[str, str, str]] = set()
    clean_cn = str(card_number or "").strip().lstrip("#")
    sub_str = str(subset_name or "").strip() or "Base"
    s_key = canonical_set_key(set_name)
    sub_key = canonical_subset_key(sub_str, set_name)
    cn_key = norm(clean_cn)
    if s_key and cn_key:
        keys.add((s_key, sub_key, cn_key))

    # Also match filenames truncated by build_card_image_stem (48/42/18 char caps)
    trunc_set = sanitize_filename_part(set_name)[:48].rstrip("_").replace("_", " ")
    trunc_sub = sanitize_filename_part(sub_str)[:42].rstrip("_").replace("_", " ")
    trunc_cn = sanitize_filename_part(clean_cn or "0")[:18].rstrip("_")
    ts_key = canonical_set_key(trunc_set)
    tsub_key = canonical_subset_key(trunc_sub, set_name)
    tcn_key = norm(trunc_cn)
    if ts_key and tcn_key:
        keys.add((ts_key, tsub_key, tcn_key))
    return keys


def _row_matches_set_filter(row_set: str, target_set_key: str, target_set_raw_lower: str) -> bool:
    if not target_set_key and not target_set_raw_lower:
        return True
    if str(row_set or "").strip().lower() == target_set_raw_lower:
        return True
    return canonical_set_key(row_set) == target_set_key


def _file_matches_set_filter(
    img_path: Path,
    root_dir: Path,
    parsed: Optional[dict[str, Any]],
    target_set_key: str,
    target_trunc_set_key: str,
) -> bool:
    if not target_set_key:
        return True
    if parsed and parsed.get("set"):
        p_key = canonical_set_key(parsed["set"])
        if p_key in (target_set_key, target_trunc_set_key):
            return True
        return False
    # Unparseable filename: scope by ancestor directory under root_dir
    try:
        rel_parts = img_path.relative_to(root_dir).parts[:-1]
    except Exception:
        rel_parts = img_path.parts[:-1]
    for part in rel_parts:
        part_key = canonical_set_key(part.replace("_", " "))
        if part_key and part_key in (target_set_key, target_trunc_set_key):
            return True
    return False


def _serialize_csv_rows(fieldnames: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=fieldnames,
        extrasaction="ignore",
        lineterminator="\n",
    )
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in fieldnames})
    return buf.getvalue()


def _resolve_explicit_row_path(
    row: dict[str, str],
    side: str,
    ref_dir: Path,
    reviewed_dir: Optional[Path],
) -> Optional[Path]:
    """Optional fallback for checklists carrying explicit path columns."""
    side_cols = ("Front_Image", "Local_Image_Path") if side == "F" else ("Back_Image",)
    for col in side_cols:
        raw = str(row.get(col) or "").strip()
        if not raw:
            continue
        cand = Path(raw)
        if cand.is_absolute():
            return cand
        for base in (ref_dir, reviewed_dir):
            if base is not None:
                joined = base / cand
                if joined.exists():
                    return joined
        return ref_dir / cand
    return None


def reconcile_downloads_with_checklist(
    checklist_path: Path | str = CHECKLIST_PATH,
    ref_dir: Path | str = REFERENCE_TEMPLATES_DIR,
    reviewed_dir: Optional[Path | str] = None,
    set_filter: Optional[str] = None,
    apply_fixes: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """
    Performs two-way reconciliation between a checklist CSV (`Master_Checklist.csv`
    or per-set CSV) and card image files on disk (`Reference_Library` and optionally
    `_My_Collection`).

    - Direction 1 (Checklist -> Disk): Verifies rows marked `Front_Downloaded` /
      `Back_Downloaded` ('Yes') exist on disk as non-empty valid images. When
      `apply_fixes=True`, atomically clears stale flags to `'No'`.
    - Direction 2 (Disk -> Checklist): Scans `.png`, `.jpg`, `.jpeg` files
      (skipping `*_C.*` corner sheets), matches valid images back to checklist rows
      to detect unmarked rows (setting flags to `'Yes'` when `apply_fixes=True`),
      and reports orphaned/unaccounted images that do not match any checklist row.
    """
    t0 = time.perf_counter()
    chk_path = Path(checklist_path)
    ref_path = Path(ref_dir)
    rev_path = Path(reviewed_dir) if reviewed_dir is not None and str(reviewed_dir).strip() else None

    clean_filter = str(set_filter or "").strip() or None
    target_set_key = canonical_set_key(clean_filter) if clean_filter else ""
    target_trunc_set_key = (
        canonical_set_key(sanitize_filename_part(clean_filter)[:48].rstrip("_").replace("_", " "))
        if clean_filter
        else ""
    )
    target_set_raw_lower = clean_filter.lower() if clean_filter else ""

    messages: list[str] = []

    def _emit(msg: str) -> None:
        messages.append(msg)
        if log_cb is not None:
            try:
                log_cb(msg)
            except Exception:
                pass

    def _emit_progress(
        phase: str,
        checked_rows_val: int,
        total_rows_val: int,
        checked_files_val: int,
        current_set_val: str,
        percent_val: int,
    ) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb({
                "phase": phase,
                "checked_rows": int(checked_rows_val),
                "total_rows": int(total_rows_val),
                "checked_files": int(checked_files_val),
                "current_set": str(current_set_val or ""),
                "percent": max(0, min(100, int(percent_val))),
            })
        except Exception:
            pass

    def _check_pause_or_stop() -> bool:
        """Returns True if stop was requested (waiting cooperatively while paused)."""
        if should_stop_cb is not None and should_stop_cb():
            return True
        if pause_check_cb is not None:
            while pause_check_cb():
                if should_stop_cb is not None and should_stop_cb():
                    return True
                time.sleep(0.2)
        return bool(should_stop_cb is not None and should_stop_cb())

    mode_tag = "APPLY" if apply_fixes else "DRY-RUN"
    scope_tag = f"set='{clean_filter}'" if clean_filter else "all sets"
    _emit(f"[Reconcile] Starting two-way download <-> checklist reconciliation [{mode_tag}] ({scope_tag}).")
    _emit_progress("loading_checklist", 0, 0, 0, clean_filter or "Loading checklist...", 5)

    # ------------------------------------------------------------------
    # 1. Load checklist CSV rows (preserving all columns & original order)
    # ------------------------------------------------------------------
    if not chk_path.exists():
        _emit(f"Checklist file not found: {chk_path}")
        return {
            "ok": False,
            "dry_run": not apply_fixes,
            "applied": False,
            "set_filter": clean_filter,
            "checked_rows": 0,
            "checked_files": 0,
            "missing_on_disk_count": 0,
            "unaccounted_on_disk_count": 0,
            "unmarked_on_checklist_count": 0,
            "corrupt_on_disk_count": 0,
            "skipped_corner_sheets_count": 0,
            "fixed_count": 0,
            "cleared_stale_flags_count": 0,
            "synced_missing_flags_count": 0,
            "sample_missing": [],
            "sample_unaccounted": [],
            "sample_unmarked": [],
            "messages": messages,
            "checklist_path": str(chk_path),
            "ref_dir": str(ref_path),
            "reviewed_dir": str(rev_path) if rev_path is not None else None,
        }

    with open(chk_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        raw_fieldnames = list(reader.fieldnames or [])
        all_rows: list[dict[str, str]] = [dict(r) for r in reader]

    fieldnames = list(raw_fieldnames)
    for req_col in ("Front_Downloaded", "Back_Downloaded"):
        if req_col not in fieldnames:
            fieldnames.append(req_col)
    if not fieldnames:
        fieldnames = list(CHECKLIST_COLUMNS)

    # Index rows in scope for fast matching
    scoped_row_indices: list[int] = []
    rows_by_set: dict[str, list[int]] = defaultdict(list)
    cid_to_row_indices: dict[str, list[int]] = defaultdict(list)
    design_to_row_indices: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    row_meta: dict[int, dict[str, Any]] = {}

    for idx, row in enumerate(all_rows):
        row_set = str(row.get("Set") or "").strip()
        if not _row_matches_set_filter(row_set, target_set_key, target_set_raw_lower):
            continue
        scoped_row_indices.append(idx)
        rows_by_set[row_set or "(Unspecified Set)"].append(idx)

        row_sub = str(row.get("Subset") or "").strip() or "Base"
        row_cn = str(row.get("Card Number") or row.get("Card_Number") or "").strip()
        row_player = str(row.get("Player") or "").strip()
        row_cid = normalize_numeric_tcdb_cid(row.get("TCDB_CID", ""))
        if row_cid == "0":
            row_cid = ""

        d_keys = _build_row_design_keys(row_set, row_sub, row_cn)
        row_meta[idx] = {
            "set": row_set,
            "subset": row_sub,
            "card_number": row_cn,
            "player": row_player,
            "norm_player": norm(row_player),
            "cid": row_cid,
            "design_keys": d_keys,
        }
        if row_cid:
            cid_to_row_indices[row_cid].append(idx)
        for dk in d_keys:
            design_to_row_indices[dk].append(idx)

    total_scoped_rows = len(scoped_row_indices)
    _emit(
        f"[Reconcile] Loaded {len(all_rows):,} checklist row(s); "
        f"{total_scoped_rows:,} row(s) in scope across {len(rows_by_set):,} set(s)."
    )
    _emit_progress("scanning_disk", 0, total_scoped_rows, 0, clean_filter or "Scanning disk...", 15)

    # ------------------------------------------------------------------
    # 2. Scan disk directories (Reference_Library + optional _My_Collection)
    # ------------------------------------------------------------------
    scan_roots: list[tuple[str, Path]] = [("reference_library", ref_path)]
    if rev_path is not None:
        try:
            same_dir = rev_path.resolve() == ref_path.resolve()
        except Exception:
            same_dir = str(rev_path) == str(ref_path)
        if not same_dir:
            scan_roots.append(("reviewed_collection", rev_path))

    checked_files = 0
    skipped_corner_sheets_count = 0
    corrupt_on_disk_count = 0
    unaccounted_on_disk_count = 0
    sample_unaccounted: list[dict[str, Any]] = []
    files_by_set_key: dict[str, int] = defaultdict(int)
    stopped_early = False

    # Map (row_idx, side) -> list of valid & invalid file records matched to that row-side
    valid_files_by_row_side: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    invalid_files_by_row_side: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)

    def _match_parsed_to_rows(parsed: dict[str, Any]) -> list[int]:
        matched: list[int] = []
        cid = str(parsed.get("cid") or "").strip()
        if cid and cid != "0" and cid in cid_to_row_indices:
            matched = list(cid_to_row_indices[cid])

        if not matched:
            p_set = parsed.get("set") or ""
            p_sub = parsed.get("subset") or "Base"
            p_cn = parsed.get("card_number") or ""
            dk = (canonical_set_key(p_set), canonical_subset_key(p_sub, p_set), norm(p_cn.lstrip("#")))
            cands = list(design_to_row_indices.get(dk, []))
            if len(cands) > 1 and parsed.get("player"):
                p_norm = norm(parsed["player"])
                narrowed = [
                    ridx for ridx in cands
                    if p_norm and (
                        row_meta[ridx]["norm_player"] == p_norm
                        or p_norm in row_meta[ridx]["norm_player"]
                        or row_meta[ridx]["norm_player"] in p_norm
                    )
                ]
                if narrowed:
                    cands = narrowed
            matched = cands
        return matched

    for source_label, root_dir in scan_roots:
        if stopped_early or _check_pause_or_stop():
            stopped_early = True
            break
        if not root_dir.exists():
            _emit(f"[Reconcile] Directory not found (skipping scan): {root_dir}")
            continue
        _emit(f"[Reconcile] Scanning disk directory ({source_label}): {root_dir}")
        last_dir_label = ""
        for img_p in sorted(root_dir.rglob("*")):
            if not img_p.is_file():
                continue
            if img_p.suffix.lower() not in VALID_IMAGE_EXTENSIONS:
                continue
            # Always skip *_C.* corner sheets
            if _is_corner_sheet(img_p):
                skipped_corner_sheets_count += 1
                continue

            parsed = parse_unified_card_filename(img_p.name)
            if parsed is not None and parsed.get("side") == "C":
                skipped_corner_sheets_count += 1
                continue

            if not _file_matches_set_filter(img_p, root_dir, parsed, target_set_key, target_trunc_set_key):
                continue

            checked_files += 1
            dir_lbl = (parsed.get("set") if parsed else "") or img_p.parent.name.replace("_", " ")
            if dir_lbl:
                files_by_set_key[canonical_set_key(dir_lbl)] += 1
            if dir_lbl != last_dir_label or checked_files % 100 == 0:
                last_dir_label = dir_lbl
                _emit_progress("scanning_disk", 0, total_scoped_rows, checked_files, dir_lbl, 35)
                if _check_pause_or_stop():
                    stopped_early = True
                    break

            is_valid, reason = _validate_image_file(img_p)
            if not is_valid:
                corrupt_on_disk_count += 1

            matched_rows = _match_parsed_to_rows(parsed) if parsed is not None else []
            side = parsed["side"] if parsed is not None else ""

            if not matched_rows or side not in ("F", "B"):
                unaccounted_on_disk_count += 1
                if len(sample_unaccounted) < _SAMPLE_CAP:
                    sample_unaccounted.append({
                        "path": str(img_p),
                        "filename": img_p.name,
                        "source": source_label,
                        "reason": (
                            "unrecognized_filename"
                            if parsed is None
                            else ("no_matching_checklist_row" if is_valid else f"no_matching_checklist_row ({reason})")
                        ),
                        "valid_image": is_valid,
                        "parsed_set": parsed.get("set", "") if parsed else "",
                        "parsed_subset": parsed.get("subset", "") if parsed else "",
                        "parsed_card_number": parsed.get("card_number", "") if parsed else "",
                        "parsed_side": side,
                    })
                continue

            rec = {"path": str(img_p), "source": source_label, "reason": reason}
            for ridx in matched_rows:
                if is_valid:
                    valid_files_by_row_side[(ridx, side)].append(rec)
                else:
                    invalid_files_by_row_side[(ridx, side)].append(rec)

    _emit(
        f"[Reconcile] Scanned {checked_files:,} card image(s) on disk "
        f"(skipped {skipped_corner_sheets_count:,} corner sheet(s), "
        f"{corrupt_on_disk_count:,} invalid/0-byte file(s))."
    )

    # ------------------------------------------------------------------
    # 3. Reconcile Direction 1 (Checklist -> Disk) & Direction 2 (Disk -> Checklist)
    # ------------------------------------------------------------------
    missing_on_disk_count = 0
    unmarked_on_checklist_count = 0
    cleared_stale_flags_count = 0
    synced_missing_flags_count = 0
    sample_missing: list[dict[str, Any]] = []
    sample_unmarked: list[dict[str, Any]] = []

    has_image_downloaded_col = "Image_Downloaded" in fieldnames
    csv_modified = False
    checked_rows_done = 0
    set_entries = list(rows_by_set.items())
    total_sets = len(set_entries)

    for set_idx, (set_label, set_row_indices) in enumerate(set_entries, 1):
        if stopped_early or _check_pause_or_stop():
            stopped_early = True
            break
        set_files_cnt = files_by_set_key.get(canonical_set_key(set_label), 0)
        _emit(
            f"[Reconcile] Scanning set {set_idx}/{total_sets}: {set_label} "
            f"({len(set_row_indices):,} rows, {set_files_cnt:,} files)"
        )
        pct_now = 50 + int((set_idx / max(1, total_sets)) * 45)
        _emit_progress("reconciling_rows", checked_rows_done, total_scoped_rows, checked_files, set_label, pct_now)

        for ridx in set_row_indices:
            checked_rows_done += 1
            row = all_rows[ridx]
            meta = row_meta[ridx]

            # If a custom CSV only uses legacy Image_Downloaded without Front/Back values,
            # treat Image_Downloaded as Front_Downloaded signal.
            front_col_val = row.get("Front_Downloaded", "")
            back_col_val = row.get("Back_Downloaded", "")
            legacy_img_flag = (
                has_image_downloaded_col
                and not str(front_col_val).strip()
                and not str(back_col_val).strip()
                and _is_truthy_flag(row.get("Image_Downloaded"))
            )

            side_specs = (
                ("F", "Front_Downloaded", _is_truthy_flag(front_col_val) or legacy_img_flag),
                ("B", "Back_Downloaded", _is_truthy_flag(back_col_val)),
            )

            row_changed = False
            for side, col_name, is_marked in side_specs:
                valid_matches = valid_files_by_row_side.get((ridx, side), [])
                invalid_matches = invalid_files_by_row_side.get((ridx, side), [])

                # Fallback to explicit path column if present and not matched via library scan
                if not valid_matches:
                    explicit_p = _resolve_explicit_row_path(row, side, ref_path, rev_path)
                    if explicit_p is not None and not _is_corner_sheet(explicit_p):
                        if explicit_p.suffix.lower() in VALID_IMAGE_EXTENSIONS:
                            ok_exp, reason_exp = _validate_image_file(explicit_p)
                            if ok_exp:
                                valid_matches = [{"path": str(explicit_p), "source": "explicit_path", "reason": "ok"}]
                            elif not invalid_matches and explicit_p.exists():
                                invalid_matches = [{"path": str(explicit_p), "source": "explicit_path", "reason": reason_exp}]

                has_valid_on_disk = len(valid_matches) > 0

                # Direction 1: Checklist says downloaded, but disk has no valid file
                if is_marked and not has_valid_on_disk:
                    missing_on_disk_count += 1
                    inv_first = invalid_matches[0] if invalid_matches else None
                    miss_reason = inv_first["reason"] if inv_first else "missing_on_disk"
                    miss_path = inv_first["path"] if inv_first else ""
                    if len(sample_missing) < _SAMPLE_CAP:
                        sample_missing.append({
                            "set": meta["set"],
                            "subset": meta["subset"],
                            "card_number": meta["card_number"],
                            "player": meta["player"],
                            "tcdb_cid": meta["cid"],
                            "side": side,
                            "reason": miss_reason,
                            "path": miss_path,
                        })
                    if apply_fixes:
                        row[col_name] = "No"
                        cleared_stale_flags_count += 1
                        row_changed = True

                # Direction 2: Valid image exists on disk, but checklist is NOT marked downloaded
                elif not is_marked and has_valid_on_disk:
                    unmarked_on_checklist_count += 1
                    val_first = valid_matches[0]
                    if len(sample_unmarked) < _SAMPLE_CAP:
                        sample_unmarked.append({
                            "set": meta["set"],
                            "subset": meta["subset"],
                            "card_number": meta["card_number"],
                            "player": meta["player"],
                            "tcdb_cid": meta["cid"],
                            "side": side,
                            "path": val_first["path"],
                            "source": val_first["source"],
                        })
                    if apply_fixes:
                        row[col_name] = "Yes"
                        synced_missing_flags_count += 1
                        row_changed = True

            if row_changed:
                csv_modified = True
                if has_image_downloaded_col:
                    any_dl = _is_truthy_flag(row.get("Front_Downloaded")) or _is_truthy_flag(row.get("Back_Downloaded"))
                    row["Image_Downloaded"] = "Yes" if any_dl else "No"

    fixed_count = cleared_stale_flags_count + synced_missing_flags_count
    _emit(
        f"[Reconcile] Checklist->Disk: {missing_on_disk_count:,} missing/corrupt | "
        f"Disk->Checklist: {unmarked_on_checklist_count:,} unmarked, {unaccounted_on_disk_count:,} orphaned"
    )

    # ------------------------------------------------------------------
    # 4. Atomic write when apply_fixes=True and changes exist
    # ------------------------------------------------------------------
    csv_written = False
    if stopped_early:
        _emit("[Reconcile] Stopped early by user request; no checklist CSV changes written.")
    elif apply_fixes and csv_modified:
        _emit_progress("writing_csv", checked_rows_done, total_scoped_rows, checked_files, "Writing checklist CSV...", 97)
        csv_text = _serialize_csv_rows(fieldnames, all_rows)
        lock_path = chk_path.with_suffix(".csv.lock")
        with interprocess_file_lock(lock_path):
            atomic_write_text(chk_path, csv_text, encoding="utf-8-sig")
        csv_written = True
        _emit(
            f"[Reconcile] Applied {fixed_count:,} fix(es) to {chk_path.name} "
            f"(cleared {cleared_stale_flags_count:,} stale flag(s), "
            f"synced {synced_missing_flags_count:,} missing flag(s))."
        )
    elif apply_fixes:
        _emit("[Reconcile] No checklist flag changes needed; file left untouched.")
    else:
        _emit(
            f"[Reconcile] Dry-run complete: {missing_on_disk_count:,} missing/invalid on disk, "
            f"{unmarked_on_checklist_count:,} unmarked on checklist, "
            f"{unaccounted_on_disk_count:,} unaccounted/orphaned on disk."
        )

    elapsed_seconds = round(max(0.0, time.perf_counter() - t0), 2)
    _emit(
        f"[Reconcile] Completed [{mode_tag}] in {elapsed_seconds:.2f}s — "
        f"{checked_rows_done:,} rows, {checked_files:,} files, "
        f"{missing_on_disk_count:,} missing/corrupt, {unmarked_on_checklist_count:,} unmarked, "
        f"{unaccounted_on_disk_count:,} orphaned, {fixed_count:,} fixed."
    )
    _emit_progress("done", checked_rows_done, total_scoped_rows, checked_files, "", 100)

    return {
        "ok": True,
        "stopped": stopped_early,
        "dry_run": not apply_fixes,
        "applied": bool(apply_fixes and not stopped_early),
        "csv_written": csv_written,
        "set_filter": clean_filter,
        "checked_rows": checked_rows_done if stopped_early else total_scoped_rows,
        "checked_files": checked_files,
        "missing_on_disk_count": missing_on_disk_count,
        "unaccounted_on_disk_count": unaccounted_on_disk_count,
        "unmarked_on_checklist_count": unmarked_on_checklist_count,
        "corrupt_on_disk_count": corrupt_on_disk_count,
        "skipped_corner_sheets_count": skipped_corner_sheets_count,
        "fixed_count": fixed_count,
        "cleared_stale_flags_count": cleared_stale_flags_count,
        "synced_missing_flags_count": synced_missing_flags_count,
        "elapsed_seconds": elapsed_seconds,
        "sample_missing": sample_missing,
        "sample_unaccounted": sample_unaccounted,
        "sample_unmarked": sample_unmarked,
        "messages": messages,
        "checklist_path": str(chk_path),
        "ref_dir": str(ref_path),
        "reviewed_dir": str(rev_path) if rev_path is not None else None,
    }
