from __future__ import annotations

"""
tools/migrate_archive_f_to_d.py — Safe CLI Migration Helper (`F:\\Tabulas Archive` -> `D:\\Tabulas Archive`)

Defaults to `--dry-run` unless `--apply` is explicitly passed.
Checks source existence, counts files/folders/bytes across archive categories, verifies
destination free disk space (`bytes_needed + 512 MB` safety buffer) via `shutil.disk_usage`,
and safely moves/merges remaining files & folders using `Core.config.fast_atomic_move_dir_or_file`.
"""

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from Core.config import fast_atomic_move_dir_or_file

DEFAULT_SRC = r"F:\Tabulas Archive"
DEFAULT_DST = r"D:\Tabulas Archive"
SAFETY_BUFFER_BYTES = 512 * 1024 * 1024  # 512 MB safety buffer
KNOWN_ARCHIVE_SUBDIRS = (
    "Raw_Scans",
    "Committed_Batches",
    "_Raw_Originals",
    "Logs",
    "Updates",
    "Checklists_Snapshots",
)


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.2f} TB"


def _find_existing_disk_probe(path: Path) -> Path:
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


def scan_archive_inventory(src_dir: Path, dst_dir: Path) -> dict[str, Any]:
    """
    Walks `src_dir` and collects counts and byte totals per archive category,
    estimating `bytes_needed` after accounting for files already present at `dst_dir`
    with matching byte sizes.
    """
    categories: dict[str, dict[str, int]] = {
        cat: {"files": 0, "folders": 0, "bytes": 0, "bytes_needed": 0, "already_at_dst": 0}
        for cat in KNOWN_ARCHIVE_SUBDIRS
    }
    categories["_other"] = {"files": 0, "folders": 0, "bytes": 0, "bytes_needed": 0, "already_at_dst": 0}

    total_files = 0
    total_dirs = 0
    total_bytes = 0
    bytes_needed = 0
    already_at_dst = 0

    known_low = {c.lower(): c for c in KNOWN_ARCHIVE_SUBDIRS}

    for root_str, dirnames, filenames in os.walk(src_dir):
        root_p = Path(root_str)
        rel_root = root_p.relative_to(src_dir) if root_p != src_dir else Path(".")
        parts = rel_root.parts
        if parts and parts[0].lower() in known_low:
            cat_key = known_low[parts[0].lower()]
        else:
            cat_key = "_other"

        if root_p != src_dir:
            total_dirs += 1
            categories[cat_key]["folders"] += 1

        for fn in filenames:
            fp = root_p / fn
            try:
                sz = int(fp.stat().st_size)
            except Exception:
                sz = 0
            rel_file = fp.relative_to(src_dir)
            dst_file = dst_dir / rel_file
            is_same_at_dst = False
            try:
                if dst_file.is_file() and int(dst_file.stat().st_size) == sz:
                    is_same_at_dst = True
            except Exception:
                is_same_at_dst = False

            total_files += 1
            total_bytes += sz
            categories[cat_key]["files"] += 1
            categories[cat_key]["bytes"] += sz
            if is_same_at_dst:
                already_at_dst += 1
                categories[cat_key]["already_at_dst"] += 1
            else:
                bytes_needed += sz
                categories[cat_key]["bytes_needed"] += sz

    return {
        "total_files": total_files,
        "total_dirs": total_dirs,
        "total_bytes": total_bytes,
        "bytes_needed": bytes_needed,
        "already_at_dst": already_at_dst,
        "categories": categories,
    }


def _prune_empty_dirs_keep_root(root_dir: Path) -> None:
    if not root_dir.is_dir():
        return
    for dirpath, _dirnames, _filenames in os.walk(root_dir, topdown=False):
        dp = Path(dirpath)
        if dp == root_dir:
            continue
        try:
            if dp.is_dir() and not any(dp.iterdir()):
                dp.rmdir()
        except Exception:
            pass


def migrate_archive(
    src: Path | str = DEFAULT_SRC,
    dst: Path | str = DEFAULT_DST,
    *,
    apply: bool = False,
    verbose: bool = False,
    safety_buffer_bytes: int = SAFETY_BUFFER_BYTES,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Migrates archive contents from `src` (`F:\\Tabulas Archive`) to `dst` (`D:\\Tabulas Archive`).
    Runs in dry-run mode unless `apply=True`.
    """
    dry_run = not bool(apply)
    src_p = Path(src)
    dst_p = Path(dst)

    def _emit(msg: str, *, always: bool = False) -> None:
        if log_cb is not None:
            if always or verbose:
                log_cb(msg)
        elif always or verbose:
            print(msg, flush=True)

    if not src_p.exists() or not src_p.is_dir():
        err = f"Source archive directory does not exist: {src_p}"
        _emit(f"[ERROR] {err}", always=True)
        return {
            "ok": False,
            "success": False,
            "dry_run": dry_run,
            "applied": False,
            "src": str(src_p),
            "dst": str(dst_p),
            "error": err,
        }

    try:
        src_res = src_p.resolve()
        dst_res = dst_p.resolve()
        if src_res == dst_res:
            err = f"Source and destination resolve to the same path: {src_res}"
            _emit(f"[ERROR] {err}", always=True)
            return {
                "ok": False,
                "success": False,
                "dry_run": dry_run,
                "applied": False,
                "src": str(src_p),
                "dst": str(dst_p),
                "error": err,
            }
        if dst_res.is_relative_to(src_res):
            err = f"Destination '{dst_p}' cannot be inside source '{src_p}'"
            _emit(f"[ERROR] {err}", always=True)
            return {
                "ok": False,
                "success": False,
                "dry_run": dry_run,
                "applied": False,
                "src": str(src_p),
                "dst": str(dst_p),
                "error": err,
            }
    except Exception:
        pass

    scan = scan_archive_inventory(src_p, dst_p)
    probe = _find_existing_disk_probe(dst_p)
    try:
        usage = shutil.disk_usage(str(probe))
        free_bytes = int(usage.free)
    except Exception as exc:
        err = f"Could not inspect destination free disk space at '{probe}': {exc}"
        _emit(f"[ERROR] {err}", always=True)
        return {
            "ok": False,
            "success": False,
            "dry_run": dry_run,
            "applied": False,
            "src": str(src_p),
            "dst": str(dst_p),
            **scan,
            "error": err,
        }

    buf = max(0, int(safety_buffer_bytes))
    required_bytes = int(scan["bytes_needed"]) + buf
    has_sufficient_space = free_bytes >= required_bytes

    _emit(
        f"Archive Migration {'DRY-RUN' if dry_run else 'APPLY'}: {src_p} -> {dst_p}",
        always=True,
    )
    _emit(
        f"  Discovered {scan['total_files']} file(s) across {scan['total_dirs']} folder(s) "
        f"({_format_bytes(scan['total_bytes'])} total, {_format_bytes(scan['bytes_needed'])} to transfer).",
        always=True,
    )
    _emit(
        f"  Destination free space: {_format_bytes(free_bytes)} | Required (incl. {_format_bytes(buf)} buffer): {_format_bytes(required_bytes)}",
        always=True,
    )

    if verbose:
        for cat_name, cat_stats in scan["categories"].items():
            if cat_stats["files"] or cat_stats["folders"]:
                _emit(
                    f"    - {cat_name}: {cat_stats['files']} file(s), {cat_stats['folders']} folder(s), "
                    f"{_format_bytes(cat_stats['bytes'])} ({cat_stats['already_at_dst']} already at dst)",
                )

    if dry_run:
        summary = {
            "ok": True,
            "success": True,
            "dry_run": True,
            "applied": False,
            "src": str(src_p),
            "dst": str(dst_p),
            **scan,
            "free_bytes": free_bytes,
            "safety_buffer_bytes": buf,
            "required_bytes": required_bytes,
            "has_sufficient_space": has_sufficient_space,
            "moved_items": 0,
            "failed_items": 0,
            "errors": [],
        }
        if not has_sufficient_space:
            summary["warning"] = (
                f"Insufficient destination space for --apply: free={_format_bytes(free_bytes)}, "
                f"required={_format_bytes(required_bytes)}"
            )
            _emit(f"  [WARNING] {summary['warning']}", always=True)
        else:
            _emit("  Dry-run complete. Re-run with --apply to execute migration.", always=True)
        return summary

    if not has_sufficient_space:
        err = (
            f"Refusing --apply: insufficient free disk space on '{dst_p}' "
            f"(free={_format_bytes(free_bytes)}, required={_format_bytes(required_bytes)} "
            f"including {_format_bytes(buf)} safety buffer)."
        )
        _emit(f"[ERROR] {err}", always=True)
        return {
            "ok": False,
            "success": False,
            "dry_run": False,
            "applied": False,
            "src": str(src_p),
            "dst": str(dst_p),
            **scan,
            "free_bytes": free_bytes,
            "safety_buffer_bytes": buf,
            "required_bytes": required_bytes,
            "has_sufficient_space": False,
            "moved_items": 0,
            "failed_items": 0,
            "errors": [err],
            "error": err,
        }

    dst_p.mkdir(parents=True, exist_ok=True)
    moved_items = 0
    failed_items = 0
    errors: list[str] = []

    top_entries = sorted(src_p.iterdir(), key=lambda p: p.name.lower())
    for top_entry in top_entries:
        if top_entry.is_dir() and top_entry.name in KNOWN_ARCHIVE_SUBDIRS:
            dst_sub = dst_p / top_entry.name
            dst_sub.mkdir(parents=True, exist_ok=True)
            children = sorted(top_entry.iterdir(), key=lambda p: p.name.lower())
            if not children:
                continue
            for idx, child in enumerate(children, 1):
                target = dst_sub / child.name
                _emit(f"  [{top_entry.name} {idx}/{len(children)}] Moving {child.name} -> {target}")
                ok_mv, _final_dst, err_mv = fast_atomic_move_dir_or_file(
                    child,
                    target,
                    merge_if_exists=True,
                    collision_safe_rename=False,
                    retries=4,
                )
                if ok_mv:
                    moved_items += 1
                else:
                    failed_items += 1
                    msg = err_mv or f"Failed moving {child} -> {target}"
                    errors.append(msg)
                    _emit(f"  [!] Error: {msg}", always=True)
        else:
            target = dst_p / top_entry.name
            _emit(f"  Moving {top_entry.name} -> {target}")
            ok_mv, _final_dst, err_mv = fast_atomic_move_dir_or_file(
                top_entry,
                target,
                merge_if_exists=True,
                collision_safe_rename=False,
                retries=4,
            )
            if ok_mv:
                moved_items += 1
            else:
                failed_items += 1
                msg = err_mv or f"Failed moving {top_entry} -> {target}"
                errors.append(msg)
                _emit(f"  [!] Error: {msg}", always=True)

    _prune_empty_dirs_keep_root(src_p)
    post_scan = scan_archive_inventory(src_p, dst_p)

    ok_final = failed_items == 0
    _emit(
        f"Migration complete: moved_items={moved_items}, failed_items={failed_items}, "
        f"remaining_src_files={post_scan['total_files']}",
        always=True,
    )

    return {
        "ok": ok_final,
        "success": ok_final,
        "dry_run": False,
        "applied": True,
        "src": str(src_p),
        "dst": str(dst_p),
        **scan,
        "free_bytes": free_bytes,
        "safety_buffer_bytes": buf,
        "required_bytes": required_bytes,
        "has_sufficient_space": True,
        "moved_items": moved_items,
        "failed_items": failed_items,
        "remaining_files_in_src": post_scan["total_files"],
        "remaining_bytes_in_src": post_scan["total_bytes"],
        "errors": errors,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely migrate Tabulas Archive from F:\\Tabulas Archive to D:\\Tabulas Archive (defaults to --dry-run).",
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview files/sizes and verify disk space without modifying disk (default).",
    )
    mode_grp.add_argument(
        "--apply",
        action="store_true",
        help="Execute migration (moves/merges source archive into destination after disk space check).",
    )
    parser.add_argument(
        "--src",
        default=DEFAULT_SRC,
        help=f"Source archive directory (default: {DEFAULT_SRC})",
    )
    parser.add_argument(
        "--dst",
        default=DEFAULT_DST,
        help=f"Destination archive directory (default: {DEFAULT_DST})",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Print per-category breakdown and per-item move progress.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON summary to stdout after completion.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    do_apply = bool(args.apply) and not bool(args.dry_run)
    res = migrate_archive(
        src=args.src,
        dst=args.dst,
        apply=do_apply,
        verbose=bool(args.verbose),
    )
    if args.json:
        print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
