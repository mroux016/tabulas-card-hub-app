from __future__ import annotations

"""
Core/undo_commit.py — Undo Commit Rollback Engine & Orphan `_My_Collection` Image Scanner/Cleaner.

Provides:
  - Commit Journal (`commit_history.json` alongside `Inventory.csv`):
      * `record_commit_journal_entry(...)`
      * `update_commit_journal_phase2(...)`
      * `load_commit_journal(...)`
  - Historical + Journaled Batch Discovery:
      * `list_committed_batches(include_undone=False)`
  - Dry-Run Preview & Two-Mode Rollback Execution:
      * `preview_undo_commit(source_batch, commit_id=None, mode="restore_raw_for_reprocess")`
      * `execute_undo_commit(source_batch, commit_id=None, mode="restore_raw_for_reprocess", server_context=None)`
  - Orphan `_My_Collection` Scanner & Cleaner:
      * `scan_orphan_collection_images()`
      * `clean_orphan_collection_images(dry_run=True, action="quarantine", paths=None)`
"""

from datetime import datetime
import gc
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any, Optional
import uuid

import pandas as pd

import Core.config as _cfg
import Core.database as _db

__version__ = "0.25.0"

VALID_UNDO_MODES = ("restore_raw_for_reprocess", "restore_to_review_batch")
VALID_ORPHAN_ACTIONS = ("quarantine", "delete")

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
_ARCHIVE_TS_SUFFIX_RE = re.compile(r"^(?P<stem>.+?)_\d{8}_\d{6}(?:_\d+)?$", re.IGNORECASE)
_BRACKET_SKU_RE = re.compile(r"_\[(\d{5,12})\]_[FBC]\.[A-Za-z0-9]+$", re.IGNORECASE)
_PLAIN_SKU_RE = re.compile(r"(?:^|_)(\d{7})_[FBC]\.[A-Za-z0-9]+$", re.IGNORECASE)


def _resolve_runtime_paths() -> dict[str, Any]:
    """
    Resolves canonical 3-drive paths dynamically at call time so both production
    env overrides and pytest monkeypatches on `Core.config` / `Core.database` apply cleanly.
    """
    cfg_base = Path(getattr(_cfg, "BASE_DIR", _cfg.get_live_base_dir()))
    cfg_set_lib = Path(getattr(_cfg, "SET_LIBRARY_ROOT", _cfg.get_live_set_library_root()))
    cfg_archive = Path(getattr(_cfg, "ARCHIVE_DIR", _cfg.ARCHIVE_DIR))

    batches_dir = Path(
        getattr(_db, "BATCHES_DIR", getattr(_cfg, "BATCHES_DIR", cfg_set_lib / "Unprocessed_Cards" / "Batches"))
    )
    reviewed_dir = Path(
        getattr(_db, "REVIEWED_CARDS_DIR", getattr(_cfg, "REVIEWED_CARDS_DIR", cfg_set_lib / "_My_Collection"))
    )
    input_path = Path(
        getattr(_db, "INPUT_PATH", getattr(_cfg, "INPUT_PATH", cfg_set_lib / "Unprocessed_Cards" / "Incoming_Scans"))
    )
    fallback_scan_path = Path(
        getattr(
            _db,
            "FALLBACK_SCAN_PATH",
            getattr(_cfg, "FALLBACK_SCAN_PATH", cfg_set_lib / "Unprocessed_Cards" / "Raw_Scans"),
        )
    )
    inventory_file = Path(
        getattr(
            _db,
            "INVENTORY_FILE",
            getattr(_cfg, "INVENTORY_FILE", cfg_base / "Data" / "Inventory_Management" / "Inventory.csv"),
        )
    )

    archive_scan_path = Path(
        getattr(_db, "ARCHIVE_SCAN_PATH", getattr(_cfg, "ARCHIVE_SCAN_PATH", cfg_archive / "Raw_Scans"))
    )
    processed_archive_dir = Path(
        getattr(
            _db,
            "PROCESSED_ARCHIVE_DIR",
            getattr(_cfg, "PROCESSED_ARCHIVE_DIR", cfg_archive / "Committed_Batches"),
        )
    )
    if cfg_archive != _cfg._INITIAL_ARCHIVE_DIR:
        if archive_scan_path == _cfg._INITIAL_ARCHIVE_DIR / "Raw_Scans":
            archive_scan_path = cfg_archive / "Raw_Scans"
        if processed_archive_dir == _cfg._INITIAL_ARCHIVE_DIR / "Committed_Batches":
            processed_archive_dir = cfg_archive / "Committed_Batches"

    cache_dir = _cfg.resolve_sandbox_write_path(
        Path(getattr(_db, "CACHE_DIR", getattr(_cfg, "CACHE_DIR", cfg_base / "Cache")))
    )
    if cfg_base != _cfg._INITIAL_BASE_DIR and cache_dir == _cfg._INITIAL_BASE_DIR / "Cache":
        cache_dir = _cfg.resolve_sandbox_write_path(cfg_base / "Cache")
    cache_system_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", cache_dir / "System"))
    if (
        cache_dir != _cfg._INITIAL_BASE_DIR / "Cache"
        and cache_system_dir == _cfg._INITIAL_BASE_DIR / "Cache" / "System"
    ):
        cache_system_dir = cache_dir / "System"

    logs_dir = Path(getattr(_db, "LOGS_DIR", getattr(_cfg, "LOGS_DIR", cache_system_dir)))
    if cfg_base != _cfg._INITIAL_BASE_DIR and logs_dir == _cfg._INITIAL_BASE_DIR / "Cache" / "System":
        logs_dir = cache_system_dir

    return {
        "base_dir": cfg_base,
        "set_lib_dir": cfg_set_lib,
        "archive_dir": cfg_archive,
        "legacy_archive_dirs": _cfg.get_legacy_archive_fallback_dirs(),
        "batches_dir": batches_dir,
        "reviewed_dir": reviewed_dir,
        "input_path": input_path,
        "fallback_scan_path": fallback_scan_path,
        "archive_scan_path": archive_scan_path,
        "processed_archive_dir": processed_archive_dir,
        "inventory_file": inventory_file,
        "journal_file": inventory_file.parent / "commit_history.json",
        "cache_dir": cache_dir,
        "cache_system_dir": cache_system_dir,
        "logs_dir": logs_dir,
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
    ok, _final_dst, _err = _cfg.fast_atomic_move_dir_or_file(
        src_p,
        dst_p,
        merge_if_exists=False,
        collision_safe_rename=False,
        retries=3,
    )
    return bool(ok)


def _safe_move_or_merge_dir(src_dir: Path, dst_dir: Path) -> tuple[bool, Optional[Path], str]:
    """
    Moves `src_dir` to `dst_dir` using `Core.config.fast_atomic_move_dir_or_file`:
      - Same-volume non-existent `dst_dir` uses <5ms `os.replace`.
      - Cross-volume uses verified copy-delete, and existing `dst_dir` merges files safely.
    """
    src_p = Path(src_dir)
    dst_p = Path(dst_dir)
    if not src_p.is_dir():
        return False, None, f"Source folder does not exist: {src_p}"
    return _cfg.fast_atomic_move_dir_or_file(
        src_p,
        dst_p,
        merge_if_exists=True,
        collision_safe_rename=False,
        retries=4,
    )


def _prune_empty_dirs_under(target_dir: Path, stop_at: Path) -> None:
    """Removes empty directories upward from `target_dir` without ever deleting `stop_at`."""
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


# ==============================================================================
# 1. COMMIT JOURNAL (`commit_history.json` alongside `Inventory.csv`)
# ==============================================================================
def _resolve_journal_path(journal_path: Optional[Path | str] = None) -> Path:
    if journal_path is not None:
        return Path(journal_path)
    return _resolve_runtime_paths()["journal_file"]


def _read_journal_unlocked(j_path: Path) -> list[dict[str, Any]]:
    if not j_path.is_file():
        return []
    try:
        raw = json.loads(j_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            entries = raw.get("commits") or raw.get("entries") or []
            return [e for e in entries if isinstance(e, dict)]
        if isinstance(raw, list):
            return [e for e in raw if isinstance(e, dict)]
    except Exception:
        pass
    return []


def _write_journal_unlocked(j_path: Path, entries: list[dict[str, Any]]) -> None:
    j_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "commits": entries,
    }
    _cfg.atomic_write_text(j_path, json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def load_commit_journal(
    *,
    include_undone: bool = True,
    journal_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """Loads commit journal entries from `INVENTORY_FILE.parent / 'commit_history.json'`."""
    j_path = _resolve_journal_path(journal_path)
    entries = _read_journal_unlocked(j_path)
    if include_undone:
        return entries
    return [e for e in entries if not bool(e.get("undone", False))]


def _normalize_proto_spec_list(protos: Optional[list[Any]]) -> list[dict[str, str]]:
    if not protos:
        return []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in protos:
        if isinstance(item, dict):
            s_n = _db.normalize_set_name(item.get("set_name") or item.get("Set") or "")
            sub_n = str(item.get("subset_name") or item.get("Subset") or "").strip()
            src_n = str(item.get("scanner_source") or "").strip()
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            s_n = _db.normalize_set_name(item[0])
            sub_n = str(item[1] or "").strip()
            src_n = str(item[2] or "").strip() if len(item) >= 3 else ""
        else:
            continue
        if not s_n or not sub_n:
            continue
        key = (s_n.lower(), sub_n.lower(), src_n.lower())
        if key not in seen:
            seen.add(key)
            out.append({
                "set_name": s_n,
                "subset_name": sub_n,
                "scanner_source": src_n,
            })
    return out


def record_commit_journal_entry(
    source_batch: str,
    skus: list[str],
    moved_files: Optional[list[Any]] = None,
    *,
    commit_id: Optional[str] = None,
    timestamp: Optional[str] = None,
    sets: Optional[list[str]] = None,
    raw_archive_path: Optional[str] = None,
    raw_archive_paths: Optional[list[str]] = None,
    batch_archive_path: Optional[str] = None,
    scanner_prototypes: Optional[list[dict[str, str]]] = None,
    phase2_manifest: Optional[str] = None,
    journal_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Records a Phase 1 commit journal entry into `commit_history.json` protected by an
    interprocess file lock.
    """
    j_path = _resolve_journal_path(journal_path)
    j_path.parent.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now()
    ts_str = str(timestamp or now_dt.strftime("%Y-%m-%d %H:%M:%S")).strip()
    sb_clean = str(source_batch or "").strip()
    cid = str(commit_id or "").strip() or (
        f"cmt_{now_dt.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    )

    clean_skus = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
    clean_skus = list(dict.fromkeys(clean_skus))
    clean_sets = [_db.normalize_set_name(s) for s in (sets or []) if _db.normalize_set_name(s)]
    clean_sets = list(dict.fromkeys(clean_sets))

    raw_paths_list = [str(p).strip() for p in (raw_archive_paths or []) if str(p or "").strip()]
    if raw_archive_path and str(raw_archive_path).strip() not in raw_paths_list:
        raw_paths_list.insert(0, str(raw_archive_path).strip())

    entry: dict[str, Any] = {
        "commit_id": cid,
        "timestamp": ts_str,
        "source_batch": sb_clean,
        "skus": clean_skus,
        "sets": clean_sets,
        "moved_files": list(moved_files or []),
        "raw_archive_path": raw_paths_list[0] if raw_paths_list else "",
        "raw_archive_paths": raw_paths_list,
        "batch_archive_path": str(batch_archive_path or "").strip(),
        "scanner_prototypes": _normalize_proto_spec_list(scanner_prototypes),
        "phase2_manifest": str(phase2_manifest or "").strip(),
        "undone": False,
        "undone_at": None,
        "undo_mode": None,
    }

    lock_p = j_path.with_suffix(".json.lock")
    with _cfg.interprocess_file_lock(lock_p):
        entries = _read_journal_unlocked(j_path)
        replaced = False
        for idx, existing in enumerate(entries):
            if str(existing.get("commit_id") or "") == cid:
                entries[idx] = entry
                replaced = True
                break
        if not replaced:
            entries.append(entry)
        _write_journal_unlocked(j_path, entries)

    return entry


def update_commit_journal_phase2(
    commit_id: Optional[str] = None,
    *,
    source_batch: Optional[str] = None,
    raw_archive_path: Optional[str] = None,
    raw_archive_paths: Optional[list[str]] = None,
    batch_archive_path: Optional[str] = None,
    scanner_prototypes: Optional[list[dict[str, str]]] = None,
    prototypes_recorded: Optional[int] = None,
    archived: Optional[bool] = None,
    journal_path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """
    Updates an existing Phase 1 commit journal entry with Phase 2 archive paths and
    recorded `Scanner_Prototypes` entries.
    """
    j_path = _resolve_journal_path(journal_path)
    if not j_path.is_file():
        return None

    cid_clean = str(commit_id or "").strip()
    sb_clean = str(source_batch or "").strip()
    if not cid_clean and not sb_clean:
        return None

    lock_p = j_path.with_suffix(".json.lock")
    with _cfg.interprocess_file_lock(lock_p):
        entries = _read_journal_unlocked(j_path)
        target_idx: Optional[int] = None
        if cid_clean:
            for idx in range(len(entries) - 1, -1, -1):
                if str(entries[idx].get("commit_id") or "").strip() == cid_clean:
                    target_idx = idx
                    break
        if target_idx is None and sb_clean:
            for idx in range(len(entries) - 1, -1, -1):
                if (
                    str(entries[idx].get("source_batch") or "").strip() == sb_clean
                    and not bool(entries[idx].get("undone", False))
                ):
                    target_idx = idx
                    break
        if target_idx is None:
            return None

        entry = dict(entries[target_idx])
        raw_list = [str(p).strip() for p in (raw_archive_paths or []) if str(p or "").strip()]
        if raw_archive_path and str(raw_archive_path).strip() not in raw_list:
            raw_list.insert(0, str(raw_archive_path).strip())
        if raw_list:
            entry["raw_archive_paths"] = raw_list
            entry["raw_archive_path"] = raw_list[0]

        if batch_archive_path is not None and str(batch_archive_path).strip():
            entry["batch_archive_path"] = str(batch_archive_path).strip()

        if scanner_prototypes is not None:
            merged_protos = _normalize_proto_spec_list(
                list(entry.get("scanner_prototypes") or []) + list(scanner_prototypes)
            )
            entry["scanner_prototypes"] = merged_protos

        if prototypes_recorded is not None:
            entry["prototypes_recorded"] = int(prototypes_recorded)
        if archived is not None:
            entry["archived"] = bool(archived)
        entry["phase2_completed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        entries[target_idx] = entry
        _write_journal_unlocked(j_path, entries)
        return entry


# ==============================================================================
# 2. ARCHIVE & COLLECTION RESOLUTION HELPERS
# ==============================================================================
def _strip_archive_ts_suffix(folder_name: str) -> str:
    m = _ARCHIVE_TS_SUFFIX_RE.match(str(folder_name or "").strip())
    return m.group("stem") if m else str(folder_name or "").strip()


def _normalize_batch_stem(name: str) -> str:
    s = str(name or "").strip()
    if not s:
        return ""
    san = _cfg.sanitize_filename_part(s).lower()
    collapsed = re.sub(r"[\s_\-]+", "_", san).strip("_")
    return collapsed


def _locate_archive_folder(
    archive_parent: Path,
    source_batch: str,
    explicit_paths: Optional[list[str]] = None,
    extra_candidate_names: Optional[list[str]] = None,
) -> Optional[Path]:
    """
    Locates a matching archive folder under `archive_parent` (`Archive/Raw_Scans` or
    `Archive/Committed_Batches`):
      1. Explicit path(s) recorded in `commit_history.json` (if existing dir).
      2. Exact directory name `<archive_parent>/<source_batch>`.
      3. Collision-safe timestamped variant `<source_batch>_YYYYMMDD_HHMMSS[_N]`.
      4. Normalized stem match (e.g. `"Toploaders - 12022026 - 170740"` <->
         `"Toploaders_-_12022026_-_170740"`), with or without collision timestamp suffix.
    """
    for raw_p in explicit_paths or []:
        s_p = str(raw_p or "").strip()
        if s_p:
            cand = Path(s_p)
            if cand.is_dir():
                return cand

    sb = str(source_batch or "").strip()
    if not sb or not archive_parent.is_dir():
        return None

    cand_names = [sb] + [str(x).strip() for x in (extra_candidate_names or []) if str(x or "").strip()]
    for cn in cand_names:
        exact = archive_parent / cn
        if exact.is_dir():
            return exact

    target_norms = {_normalize_batch_stem(cn) for cn in cand_names if _normalize_batch_stem(cn)}
    ts_matches: list[tuple[float, Path]] = []
    norm_matches: list[tuple[float, Path]] = []

    try:
        children = [d for d in archive_parent.iterdir() if d.is_dir()]
    except Exception:
        children = []

    for d in children:
        d_name = d.name
        d_stripped = _strip_archive_ts_suffix(d_name)
        try:
            mt = float(d.stat().st_mtime)
        except Exception:
            mt = 0.0

        if any(d_stripped.lower() == cn.lower() and d_name != cn for cn in cand_names):
            ts_matches.append((mt, d))
            continue

        if _normalize_batch_stem(d_name) in target_norms or _normalize_batch_stem(d_stripped) in target_norms:
            norm_matches.append((mt, d))

    if ts_matches:
        ts_matches.sort(key=lambda t: (t[0], t[1].name), reverse=True)
        return ts_matches[0][1]
    if norm_matches:
        norm_matches.sort(key=lambda t: (t[0], t[1].name), reverse=True)
        return norm_matches[0][1]
    return None


def _remap_explicit_archive_path(
    raw_path: str,
    target_parent: Path,
    sub_category: str,
) -> list[Path]:
    """
    Remaps a recorded archive path (e.g. `F:\\Tabulas Archive\\Raw_Scans\\Foo` recorded
    before F->D migration) to `<target_parent>\\Foo` (or nested relative subpath).
    """
    s_p = str(raw_path or "").strip()
    if not s_p:
        return []
    p = Path(s_p)
    cands: list[Path] = []
    parts = list(p.parts)
    cat_low = sub_category.lower()
    for idx, part in enumerate(parts):
        if part.lower() == cat_low and idx + 1 < len(parts):
            cands.append(target_parent.joinpath(*parts[idx + 1:]))
            break
    if p.name:
        tail = target_parent / p.name
        if tail not in cands:
            cands.append(tail)
    return cands


def _locate_archive_folder_with_fallbacks(
    primary_parent: Path,
    legacy_roots: list[Path],
    sub_category: str,
    source_batch: str,
    explicit_paths: Optional[list[str]] = None,
    extra_candidate_names: Optional[list[str]] = None,
) -> Optional[Path]:
    """
    Resolves an archived `Raw_Scans` or `Committed_Batches` folder across:
      1. Active `primary_parent` (including remapping pre-migration `F:\\...` journal paths onto `D:\\...`),
      2. Direct explicit journal paths (pre-migration),
      3. Legacy archive fallback roots (`F:\\Tabulas Archive` / `TABULAS_LEGACY_ARCHIVE_DIR`).
    """
    exp_list = [str(x).strip() for x in (explicit_paths or []) if str(x or "").strip()]
    combined_extra: list[str] = [str(x).strip() for x in (extra_candidate_names or []) if str(x or "").strip()]
    for s_p in exp_list:
        p_name = Path(s_p).name
        if p_name and p_name not in combined_extra:
            combined_extra.append(p_name)
        stripped = _strip_archive_ts_suffix(p_name)
        if stripped and stripped not in combined_extra:
            combined_extra.append(stripped)

    # 1. Check active primary_parent with remapped explicit paths first (post-migration F: -> D:)
    for s_p in exp_list:
        cand_direct = Path(s_p)
        if _is_path_under_dir(cand_direct, primary_parent) and cand_direct.is_dir():
            return cand_direct
        for remapped in _remap_explicit_archive_path(s_p, primary_parent, sub_category):
            if remapped.is_dir():
                return remapped

    # 2. Search active primary_parent by batch name / normalized stem / timestamped variant
    found = _locate_archive_folder(
        primary_parent,
        source_batch,
        explicit_paths=None,
        extra_candidate_names=combined_extra,
    )
    if found is not None:
        return found

    # 3. Check explicit journal path directly (pre-migration), guarding against unconfigured F:\ probes in %TEMP% tests
    default_leg_prefix = os.path.abspath(str(_cfg.LEGACY_ARCHIVE_DIR_DEFAULT)).lower()
    allow_default_legacy = any(
        os.path.abspath(str(lr)).lower() == default_leg_prefix for lr in legacy_roots
    )
    for s_p in exp_list:
        cand = Path(s_p)
        cand_abs_low = os.path.abspath(str(cand)).lower()
        is_under_default_leg = (
            cand_abs_low == default_leg_prefix
            or cand_abs_low.startswith(default_leg_prefix + os.sep)
        )
        if is_under_default_leg and not allow_default_legacy:
            continue
        if cand.is_dir():
            return cand

    # 4. Read/restore fallback across legacy archive roots (F:\Tabulas Archive or TABULAS_LEGACY_ARCHIVE_DIR)
    for leg_root in legacy_roots:
        leg_parent = Path(leg_root) / sub_category
        for s_p in exp_list:
            for remapped in _remap_explicit_archive_path(s_p, leg_parent, sub_category):
                if remapped.is_dir():
                    return remapped
        found_leg = _locate_archive_folder(
            leg_parent,
            source_batch,
            explicit_paths=None,
            extra_candidate_names=combined_extra,
        )
        if found_leg is not None:
            return found_leg

    return None


def _extract_extra_raw_folder_hints(batch_archive_dir: Optional[Path]) -> list[str]:
    """Reads `batch_ingest_report.json` inside an archived batch folder (if present) for raw folder names."""
    if batch_archive_dir is None or not batch_archive_dir.is_dir():
        return []
    rep_p = batch_archive_dir / "batch_ingest_report.json"
    if not rep_p.is_file():
        return []
    hints: list[str] = []
    try:
        rep = json.loads(rep_p.read_text(encoding="utf-8-sig"))
        if isinstance(rep, dict):
            for k in ("source_folder", "raw_scan_dir", "incoming_dir", "batch_name"):
                val = str(rep.get(k) or "").strip()
                if val:
                    hints.append(Path(val).name)
    except Exception:
        pass
    return hints


def _extract_sku_from_filename(filename: str) -> str:
    """Extracts a card SKU from a canonical `[Set]_..._[1000123]_F.png` or `0000123_F.jpg` filename."""
    fn = Path(filename).name
    parsed = _cfg.parse_unified_card_filename(fn)
    if isinstance(parsed, dict) and not parsed.get("is_template") and parsed.get("sku"):
        return str(parsed["sku"]).strip()
    m_br = _BRACKET_SKU_RE.search(fn)
    if m_br:
        return m_br.group(1).strip()
    m_pl = _PLAIN_SKU_RE.search(fn)
    if m_pl:
        return m_pl.group(1).strip()
    return ""


def _collect_collection_images_for_rows(
    rows: list[dict[str, Any]],
    reviewed_dir: Path,
    journal_moved_files: Optional[list[Any]] = None,
) -> tuple[list[Path], dict[tuple[str, str], Path]]:
    """
    Finds all physical `_My_Collection/<Set>/` card images (`F`, `B`, `C`) for `rows`
    (checking both `Front_File`/`Back_File`/`Corners_File` and SKU-tagged files in those set dirs).
    Returns `(ordered_unique_paths, {(sku, side): path})`.
    """
    found_paths: list[Path] = []
    seen_resolved: set[str] = set()
    by_sku_side: dict[tuple[str, str], Path] = {}

    def _add_path(p: Path, sku: str = "", side: str = "") -> None:
        if not p.is_file() or not _is_path_under_dir(p, reviewed_dir):
            return
        try:
            rk = str(p.resolve()).lower()
        except Exception:
            rk = str(p).lower()
        if rk not in seen_resolved:
            seen_resolved.add(rk)
            found_paths.append(p)
        if sku and side and (sku, side) not in by_sku_side:
            by_sku_side[(sku, side)] = p

    target_skus: set[str] = set()
    candidate_set_dirs: list[Path] = []
    seen_sdirs: set[str] = set()

    for r in rows:
        sku_s = str(r.get("SKU") or "").strip()
        if sku_s:
            target_skus.add(sku_s)
        set_n = _db.normalize_set_name(r.get("Set") or "")
        if set_n:
            sdir = reviewed_dir / _cfg.sanitize_filename_part(set_n)
            sk_dir = str(sdir).lower()
            if sk_dir not in seen_sdirs and sdir.is_dir():
                seen_sdirs.add(sk_dir)
                candidate_set_dirs.append(sdir)
            for col, side in (("Front_File", "F"), ("Back_File", "B"), ("Corners_File", "C")):
                fn = str(r.get(col) or "").strip()
                if fn:
                    _add_path(sdir / fn, sku=sku_s, side=side)

    for mf in journal_moved_files or []:
        if isinstance(mf, str) and mf.strip():
            _add_path(Path(mf.strip()))
        elif isinstance(mf, dict):
            sku_m = str(mf.get("sku") or "").strip()
            if sku_m:
                target_skus.add(sku_m)
            s_n = _db.normalize_set_name(mf.get("set_name") or "")
            sdir = (reviewed_dir / _cfg.sanitize_filename_part(s_n)) if s_n else None
            if sdir is not None and sdir.is_dir() and str(sdir).lower() not in seen_sdirs:
                seen_sdirs.add(str(sdir).lower())
                candidate_set_dirs.append(sdir)
            for k_col, side in (("front_file", "F"), ("back_file", "B"), ("corners_file", "C"), ("path", "")):
                val = str(mf.get(k_col) or "").strip()
                if not val:
                    continue
                vp = Path(val)
                if vp.is_absolute():
                    _add_path(vp, sku=sku_m, side=side)
                elif sdir is not None:
                    _add_path(sdir / val, sku=sku_m, side=side)

    # Also scan candidate set folders (or all set folders if set was renamed) for `_[SKU]_{F|B|C}`
    if target_skus and reviewed_dir.is_dir():
        scan_dirs = list(candidate_set_dirs)
        try:
            for d in reviewed_dir.iterdir():
                if d.is_dir() and d.name != "_Raw_Originals" and str(d).lower() not in seen_sdirs:
                    scan_dirs.append(d)
        except Exception:
            pass
        for sdir in scan_dirs:
            try:
                for p in sdir.iterdir():
                    if not p.is_file() or p.suffix.lower() not in _IMAGE_EXTENSIONS:
                        continue
                    f_sku = _extract_sku_from_filename(p.name)
                    if f_sku and f_sku in target_skus:
                        stem_up = p.stem.upper()
                        side = "F" if stem_up.endswith("_F") else ("B" if stem_up.endswith("_B") else ("C" if stem_up.endswith("_C") else ""))
                        _add_path(p, sku=f_sku, side=side)
            except Exception:
                continue

    return found_paths, by_sku_side


def _build_prototype_specs_for_undo(
    rows: list[dict[str, Any]],
    journal_entry: Optional[dict[str, Any]] = None,
    batch_archive_dir: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """
    Builds prototype purge specifications for `LocalScannerPrototypeBank`:
      - Includes explicit `(set_name, subset_name, scanner_source)` recorded in `commit_history.json`.
      - Includes `(Set, Subset)` from every removed `Inventory.csv` row (matching all `scanner_source`
        values when `scanner_source` wasn't journaled, e.g. historical pre-journal batches!).
    """
    specs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(s_name: str, sub_name: str, src: Optional[str]) -> None:
        sn = _db.normalize_set_name(s_name)
        subn = str(sub_name or "").strip()
        src_s = str(src or "").strip() if src is not None else ""
        if not sn or sn.lower() == "unknown set" or not subn:
            return
        k = (sn.lower(), subn.lower(), src_s.lower())
        if k not in seen:
            seen.add(k)
            specs.append({
                "set_name": sn,
                "subset_name": subn,
                "scanner_source": src_s or None,
            })

    if isinstance(journal_entry, dict):
        for p in journal_entry.get("scanner_prototypes") or []:
            if isinstance(p, dict):
                _add(
                    str(p.get("set_name") or ""),
                    str(p.get("subset_name") or ""),
                    p.get("scanner_source"),
                )

    geom_map: dict[str, dict] = {}
    if batch_archive_dir is not None and batch_archive_dir.is_dir():
        geom_map = _db._load_batch_geometry_manifest(batch_archive_dir)

    for r in rows:
        s_n = _db.normalize_set_name(r.get("Set") or "")
        sub_n = str(r.get("Subset") or r.get("Subset_Parallel") or "").strip()
        sku_s = str(r.get("SKU") or "").strip()
        if sku_s and sku_s in geom_map:
            src_lbl = _db._derive_scanner_source_from_geom(geom_map.get(sku_s))
            _add(s_n, sub_n, src_lbl)
        # Also include wildcard scanner_source=None for historical / unrecorded scanner sources
        _add(s_n, sub_n, None)

    return specs


def _count_matching_prototypes_safe(cache_dir: Path, specs: list[dict[str, Any]]) -> int:
    if not specs:
        return 0
    proto_dir = Path(cache_dir) / "Scanner_Prototypes"
    if not (proto_dir / "prototypes_meta.json").is_file() or not (proto_dir / "prototypes_vectors.npz").is_file():
        return 0
    try:
        from Core.color_calibration import LocalScannerPrototypeBank

        bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
        return bank.count_matching_prototypes(specs)
    except Exception:
        return 0


# ==============================================================================
# 3. LIST COMMITTED BATCHES, DRY-RUN PREVIEW & TWO-MODE ROLLBACK EXECUTION
# ==============================================================================
def _resolve_batch_bundle(
    source_batch: str,
    commit_id: Optional[str] = None,
    *,
    inv_df: Optional[pd.DataFrame] = None,
    paths: Optional[dict[str, Path]] = None,
) -> dict[str, Any]:
    """Resolves combined journal + live `Inventory.csv` + archive state for `(source_batch, commit_id)`."""
    rt = paths or _resolve_runtime_paths()
    df = inv_df if inv_df is not None else _db.load_inventory_df()
    journal_entries = load_commit_journal(include_undone=False, journal_path=rt["journal_file"])

    sb = str(source_batch or "").strip()
    cid = str(commit_id or "").strip()

    matched_journal: Optional[dict[str, Any]] = None
    if cid:
        for e in reversed(journal_entries):
            if str(e.get("commit_id") or "").strip() == cid:
                matched_journal = e
                if not sb:
                    sb = str(e.get("source_batch") or "").strip()
                break
    if matched_journal is None and sb:
        for e in reversed(journal_entries):
            if str(e.get("source_batch") or "").strip() == sb:
                matched_journal = e
                cid = str(e.get("commit_id") or "").strip()
                break

    journal_skus: set[str] = set()
    if matched_journal:
        journal_skus = {str(s).strip() for s in (matched_journal.get("skus") or []) if str(s or "").strip()}

    matched_rows: list[dict[str, Any]] = []
    if not df.empty and "SKU" in df.columns:
        has_sb = "Source_Batch" in df.columns
        for _, r_ser in df.iterrows():
            r_dict = r_ser.to_dict()
            r_sku = str(r_dict.get("SKU") or "").strip()
            r_sb = str(r_dict.get("Source_Batch") or "").strip() if has_sb else ""
            if (sb and r_sb == sb) or (r_sku and r_sku in journal_skus):
                matched_rows.append(r_dict)

    skus = [str(r.get("SKU") or "").strip() for r in matched_rows if str(r.get("SKU") or "").strip()]
    skus = list(dict.fromkeys(skus))

    sets: list[str] = []
    seen_sets: set[str] = set()
    for r in matched_rows:
        sn = _db.normalize_set_name(r.get("Set") or "")
        if sn and sn.lower() not in seen_sets:
            seen_sets.add(sn.lower())
            sets.append(sn)
    if matched_journal:
        for sn_raw in matched_journal.get("sets") or []:
            sn = _db.normalize_set_name(sn_raw)
            if sn and sn.lower() not in seen_sets:
                seen_sets.add(sn.lower())
                sets.append(sn)

    legacy_roots = list(rt.get("legacy_archive_dirs") or [])

    explicit_batch_arc = (
        [str(matched_journal["batch_archive_path"])]
        if matched_journal and str(matched_journal.get("batch_archive_path") or "").strip()
        else None
    )
    batch_arc_dir = _locate_archive_folder_with_fallbacks(
        rt["processed_archive_dir"],
        legacy_roots,
        "Committed_Batches",
        sb,
        explicit_paths=explicit_batch_arc,
    )

    explicit_raw_arcs: list[str] = []
    if matched_journal:
        for p in matched_journal.get("raw_archive_paths") or []:
            if str(p or "").strip():
                explicit_raw_arcs.append(str(p).strip())
        if str(matched_journal.get("raw_archive_path") or "").strip():
            rp = str(matched_journal["raw_archive_path"]).strip()
            if rp not in explicit_raw_arcs:
                explicit_raw_arcs.insert(0, rp)

    extra_raw_hints = _extract_extra_raw_folder_hints(batch_arc_dir)
    raw_arc_dir = _locate_archive_folder_with_fallbacks(
        rt["archive_scan_path"],
        legacy_roots,
        "Raw_Scans",
        sb,
        explicit_paths=explicit_raw_arcs or None,
        extra_candidate_names=extra_raw_hints,
    )

    col_paths, by_sku_side = _collect_collection_images_for_rows(
        matched_rows,
        rt["reviewed_dir"],
        journal_moved_files=(matched_journal.get("moved_files") if matched_journal else None),
    )

    proto_specs = _build_prototype_specs_for_undo(
        matched_rows,
        journal_entry=matched_journal,
        batch_archive_dir=batch_arc_dir,
    )
    proto_count = _count_matching_prototypes_safe(rt["cache_dir"], proto_specs)

    date_added = ""
    for r in matched_rows:
        da = str(r.get("Date_Added") or "").strip()
        if da and da > date_added:
            date_added = da

    ts_val = str(matched_journal.get("timestamp") or "").strip() if matched_journal else ""
    if not ts_val:
        if batch_arc_dir is not None and batch_arc_dir.is_dir():
            try:
                ts_val = datetime.fromtimestamp(batch_arc_dir.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                ts_val = ""
        elif raw_arc_dir is not None and raw_arc_dir.is_dir():
            try:
                ts_val = datetime.fromtimestamp(raw_arc_dir.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                ts_val = ""
        if not ts_val and date_added:
            ts_val = f"{date_added} 00:00:00" if len(date_added) == 10 else date_added

    if not date_added and ts_val:
        date_added = ts_val[:10]

    return {
        "source_batch": sb,
        "commit_id": cid or None,
        "timestamp": ts_val,
        "date_added": date_added,
        "is_journaled": matched_journal is not None,
        "journal_entry": matched_journal,
        "rows": matched_rows,
        "skus": skus,
        "sku_count": len(skus),
        "sets": sets,
        "collection_paths": col_paths,
        "by_sku_side": by_sku_side,
        "raw_archive_dir": raw_arc_dir,
        "batch_archive_dir": batch_arc_dir,
        "proto_specs": proto_specs,
        "prototype_count": proto_count,
    }


def list_committed_batches(*, include_undone: bool = False) -> dict[str, Any]:
    """
    Lists committed batches eligible for Undo Commit by merging `commit_history.json`
    entries with historical `Source_Batch` groups discovered in `Inventory.csv`
    (such as pre-journal batches like `Toploaders_-_12022026_-_170740` and
    `Toploaders_-_12022026_-_145542`).
    """
    rt = _resolve_runtime_paths()
    df = _db.load_inventory_df()
    all_journal = load_commit_journal(include_undone=True, journal_path=rt["journal_file"])

    live_batches_in_inv: list[str] = []
    seen_sb: set[str] = set()
    if not df.empty and "Source_Batch" in df.columns:
        for raw_sb in df["Source_Batch"].astype(str).tolist():
            sb_s = raw_sb.strip()
            if sb_s and sb_s not in seen_sb:
                seen_sb.add(sb_s)
                live_batches_in_inv.append(sb_s)

    batches_out: list[dict[str, Any]] = []
    covered_source_batches: set[str] = set()

    # 1. Journaled commits (newest first when iterating later)
    for entry in all_journal:
        is_undone = bool(entry.get("undone", False))
        if is_undone and not include_undone:
            continue
        sb_e = str(entry.get("source_batch") or "").strip()
        cid_e = str(entry.get("commit_id") or "").strip()
        if not sb_e:
            continue

        if is_undone:
            legacy_roots_u = list(rt.get("legacy_archive_dirs") or [])
            raw_u_dir = _locate_archive_folder_with_fallbacks(
                rt["archive_scan_path"],
                legacy_roots_u,
                "Raw_Scans",
                sb_e,
                explicit_paths=([str(entry["raw_archive_path"])] if entry.get("raw_archive_path") else None),
            )
            batch_u_dir = _locate_archive_folder_with_fallbacks(
                rt["processed_archive_dir"],
                legacy_roots_u,
                "Committed_Batches",
                sb_e,
                explicit_paths=([str(entry["batch_archive_path"])] if entry.get("batch_archive_path") else None),
            )
            batches_out.append({
                "source_batch": sb_e,
                "commit_id": cid_e or None,
                "timestamp": str(entry.get("timestamp") or ""),
                "date_added": str(entry.get("timestamp") or "")[:10],
                "sku_count": len(entry.get("skus") or []),
                "skus": list(entry.get("skus") or []),
                "sets": list(entry.get("sets") or []),
                "raw_archive_available": raw_u_dir is not None,
                "raw_archive_path": str(raw_u_dir) if raw_u_dir is not None else str(entry.get("raw_archive_path") or ""),
                "batch_archive_available": batch_u_dir is not None,
                "batch_archive_path": str(batch_u_dir) if batch_u_dir is not None else str(entry.get("batch_archive_path") or ""),
                "collection_images_found": 0,
                "prototype_count": 0,
                "is_journaled": True,
                "undone": True,
            })
            continue

        bundle = _resolve_batch_bundle(sb_e, commit_id=cid_e, inv_df=df, paths=rt)
        if bundle["sku_count"] <= 0 and rt["inventory_file"].is_file():
            # All SKUs for this journal entry were already deleted from Inventory.csv
            continue
        covered_source_batches.add(sb_e)
        eff_skus = bundle["skus"] if bundle["sku_count"] > 0 else list(entry.get("skus") or [])
        batches_out.append({
            "source_batch": sb_e,
            "commit_id": cid_e or None,
            "timestamp": bundle["timestamp"],
            "date_added": bundle["date_added"],
            "sku_count": len(eff_skus),
            "skus": eff_skus,
            "sets": bundle["sets"],
            "raw_archive_available": bundle["raw_archive_dir"] is not None,
            "raw_archive_path": str(bundle["raw_archive_dir"]) if bundle["raw_archive_dir"] is not None else "",
            "batch_archive_available": bundle["batch_archive_dir"] is not None,
            "batch_archive_path": str(bundle["batch_archive_dir"]) if bundle["batch_archive_dir"] is not None else "",
            "collection_images_found": len(bundle["collection_paths"]),
            "prototype_count": bundle["prototype_count"],
            "is_journaled": True,
            "undone": False,
        })

    # 2. Historical pre-journal `Source_Batch` commits from `Inventory.csv`
    for sb_hist in live_batches_in_inv:
        if sb_hist in covered_source_batches:
            continue
        bundle = _resolve_batch_bundle(sb_hist, commit_id=None, inv_df=df, paths=rt)
        if bundle["sku_count"] <= 0:
            continue
        batches_out.append({
            "source_batch": sb_hist,
            "commit_id": None,
            "timestamp": bundle["timestamp"],
            "date_added": bundle["date_added"],
            "sku_count": bundle["sku_count"],
            "skus": bundle["skus"],
            "sets": bundle["sets"],
            "raw_archive_available": bundle["raw_archive_dir"] is not None,
            "raw_archive_path": str(bundle["raw_archive_dir"]) if bundle["raw_archive_dir"] is not None else "",
            "batch_archive_available": bundle["batch_archive_dir"] is not None,
            "batch_archive_path": str(bundle["batch_archive_dir"]) if bundle["batch_archive_dir"] is not None else "",
            "collection_images_found": len(bundle["collection_paths"]),
            "prototype_count": bundle["prototype_count"],
            "is_journaled": False,
            "undone": False,
        })

    batches_out.sort(
        key=lambda b: (
            0 if not b.get("undone") else 1,
            str(b.get("timestamp") or b.get("date_added") or ""),
            str(b.get("source_batch") or ""),
        ),
        reverse=True,
    )
    # Keep active batches before undone ones while sorting active newest-first
    if include_undone:
        active_b = [b for b in batches_out if not b.get("undone")]
        undone_b = [b for b in batches_out if b.get("undone")]
        batches_out = active_b + undone_b

    return {
        "ok": True,
        "success": True,
        "batches": batches_out,
    }


def preview_undo_commit(
    source_batch: str,
    commit_id: Optional[str] = None,
    mode: str = "restore_raw_for_reprocess",
) -> dict[str, Any]:
    """
    Dry-run preview of rolling back a committed batch without mutating disk or `Inventory.csv`.
    """
    clean_mode = str(mode or "restore_raw_for_reprocess").strip() or "restore_raw_for_reprocess"
    if clean_mode not in VALID_UNDO_MODES:
        return {
            "ok": False,
            "success": False,
            "error": f"Invalid undo mode '{clean_mode}'. Expected one of {VALID_UNDO_MODES}.",
        }

    rt = _resolve_runtime_paths()
    bundle = _resolve_batch_bundle(source_batch, commit_id=commit_id, paths=rt)
    sb = bundle["source_batch"]
    if not sb:
        return {
            "ok": False,
            "success": False,
            "error": "A 'source_batch' or valid 'commit_id' is required.",
        }

    raw_avail = bundle["raw_archive_dir"] is not None
    batch_avail = bundle["batch_archive_dir"] is not None
    sku_count = bundle["sku_count"]
    col_paths_str = [str(p) for p in bundle["collection_paths"]]

    warnings: list[str] = []
    if sku_count == 0:
        warnings.append(f"No active SKUs for '{sb}' were found in Inventory.csv.")
    if not bundle["is_journaled"]:
        warnings.append(
            f"Historical pre-journal batch '{sb}': resolved {sku_count} SKU(s) directly from Inventory.csv Source_Batch."
        )
    if clean_mode == "restore_raw_for_reprocess" and not raw_avail:
        warnings.append(
            f"No archived raw scan folder found in '{rt['archive_scan_path']}' for '{sb}'. "
            "SKUs and _My_Collection images will still be removed; choose 'restore_to_review_batch' if you want to keep images in Batches for re-review."
        )
    if clean_mode == "restore_to_review_batch" and not batch_avail and sku_count > 0:
        warnings.append(
            f"No archived Committed_Batches folder found for '{sb}'; Batch_Inventory_Manifest.csv and batch_items_metadata.json will be reconstructed from Inventory.csv and _My_Collection images."
        )
    if sku_count > 0 and not col_paths_str:
        warnings.append("No matching card images were found under _My_Collection for these SKUs.")

    return {
        "ok": True,
        "success": True,
        "source_batch": sb,
        "commit_id": bundle["commit_id"],
        "is_journaled": bundle["is_journaled"],
        "mode": clean_mode,
        "sku_count": sku_count,
        "skus": bundle["skus"],
        "sets": bundle["sets"],
        "image_count": len(col_paths_str),
        "collection_image_paths": col_paths_str,
        "raw_archive_available": raw_avail,
        "raw_archive_path": str(bundle["raw_archive_dir"]) if raw_avail else "",
        "batch_archive_available": batch_avail,
        "batch_archive_path": str(bundle["batch_archive_dir"]) if batch_avail else "",
        "prototype_count": bundle["prototype_count"],
        "can_restore_raw": raw_avail,
        "can_restore_review_batch": bool(batch_avail or sku_count > 0),
        "warnings": warnings,
    }


def _create_inventory_backup(inv_file: Path) -> Path:
    """Creates a timestamped `Inventory.<YYYYMMDD_HHMMSS>.bak.csv` alongside `Inventory.csv`."""
    inv_file.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = inv_file.with_name(f"Inventory.{ts}.bak.csv")
    idx = 1
    while bak.exists():
        bak = inv_file.with_name(f"Inventory.{ts}_{idx}.bak.csv")
        idx += 1
    if inv_file.is_file():
        shutil.copy2(str(inv_file), str(bak))
    else:
        pd.DataFrame(columns=_db.EFFECTIVE_INVENTORY_COLUMNS).to_csv(
            bak, index=False, encoding="utf-8-sig"
        )
    return bak


def _delete_collection_image_and_sidecars(img_path: Path, reviewed_dir: Path, archive_dir: Path) -> bool:
    """Deletes a card image inside `_My_Collection` plus any `_Raw_Originals` sidecars for it."""
    if not img_path.is_file() or not _is_path_under_dir(img_path, reviewed_dir):
        return False
    # Clean `_Raw_Originals` backups (both Archive mirror and legacy sibling folder)
    try:
        from Core.image_deskew import (
            get_legacy_local_raw_original_path,
            get_raw_original_path,
        )

        for raw_cand in (
            get_raw_original_path(img_path, archive_root=archive_dir / "_Raw_Originals"),
            get_legacy_local_raw_original_path(img_path),
        ):
            if raw_cand.is_file():
                _clear_readonly(raw_cand)
                raw_cand.unlink(missing_ok=True)
                if _is_path_under_dir(raw_cand, archive_dir):
                    _prune_empty_dirs_under(raw_cand.parent, archive_dir / "_Raw_Originals")
                elif _is_path_under_dir(raw_cand, reviewed_dir):
                    _prune_empty_dirs_under(raw_cand.parent, img_path.parent)
    except Exception:
        pass

    try:
        _clear_readonly(img_path)
        img_path.unlink(missing_ok=True)
        _prune_empty_dirs_under(img_path.parent, reviewed_dir)
        return not img_path.exists()
    except Exception:
        return False


def _reconstruct_or_sync_review_batch(
    dst_batch_dir: Path,
    source_batch: str,
    removed_rows: list[dict[str, Any]],
    restored_files_by_sku_side: dict[tuple[str, str], str],
) -> None:
    """
    Ensures `<BATCHES_DIR>/<source_batch>` has a complete `Batch_Inventory_Manifest.csv`
    and `batch_items_metadata.json` pointing to the restored card images, with `_COMMITTED.lock`
    and `.committed_skus.json` removed so Guided Review can open it immediately.
    """
    dst_batch_dir.mkdir(parents=True, exist_ok=True)
    for lock_fn in ("_COMMITTED.lock", ".committed_skus.json"):
        lp = dst_batch_dir / lock_fn
        if lp.exists():
            try:
                _clear_readonly(lp)
                lp.unlink()
            except Exception:
                pass

    man_p = dst_batch_dir / "Batch_Inventory_Manifest.csv"
    meta_p = dst_batch_dir / "batch_items_metadata.json"

    existing_man_by_sku: dict[str, dict[str, Any]] = {}
    extra_cols: list[str] = []
    if man_p.is_file():
        try:
            mdf = pd.read_csv(man_p, dtype=str, keep_default_na=False)
            for col in mdf.columns:
                if col not in _cfg.BATCH_MANIFEST_COLUMNS and col not in extra_cols:
                    extra_cols.append(col)
            if "SKU" in mdf.columns:
                for _, mr in mdf.iterrows():
                    sk = str(mr.get("SKU") or "").strip()
                    if sk:
                        existing_man_by_sku[sk] = mr.to_dict()
        except Exception:
            existing_man_by_sku = {}

    man_cols = list(_cfg.BATCH_MANIFEST_COLUMNS)
    for r in removed_rows:
        for k in ("Is_Graded", "Grading_Company", "Graded_Grade", "Cert_Number"):
            if k in r and k not in man_cols and k not in extra_cols:
                extra_cols.append(k)
    all_cols = man_cols + extra_cols

    rebuilt_rows: list[dict[str, Any]] = []
    for idx, inv_r in enumerate(removed_rows, 1):
        sku_s = str(inv_r.get("SKU") or "").strip()
        base_rec = {c: "" for c in all_cols}
        if sku_s in existing_man_by_sku:
            base_rec.update(existing_man_by_sku[sku_s])

        rest_f = restored_files_by_sku_side.get((sku_s, "F")) or str(inv_r.get("Front_File") or base_rec.get("Front_File") or "").strip()
        rest_b = restored_files_by_sku_side.get((sku_s, "B")) or str(inv_r.get("Back_File") or base_rec.get("Back_File") or "").strip()
        rest_c = restored_files_by_sku_side.get((sku_s, "C")) or str(inv_r.get("Corners_File") or base_rec.get("Corners_File") or "").strip()

        base_rec.update({
            "Scan_Order": str(base_rec.get("Scan_Order") or idx),
            "SKU": sku_s,
            "Status": str(inv_r.get("Status") or "In Stock"),
            "Hold_Tag": str(inv_r.get("Hold_Tag") or "For Sale"),
            "Needs_Review": "True",
            "Set": _db.normalize_set_name(inv_r.get("Set") or base_rec.get("Set") or ""),
            "Subset_Parallel": str(inv_r.get("Subset") or base_rec.get("Subset_Parallel") or "Base"),
            "Card_Number": str(inv_r.get("Card Number") or base_rec.get("Card_Number") or ""),
            "Player": str(inv_r.get("Player") or base_rec.get("Player") or ""),
            "Team": str(inv_r.get("Team") or base_rec.get("Team") or ""),
            "Print_Run": str(inv_r.get("Print Run") or base_rec.get("Print_Run") or ""),
            "Attributes": str(inv_r.get("Attributes") or base_rec.get("Attributes") or ""),
            "Copy_Number": str(inv_r.get("Copy_Number") or "1"),
            "Centering_LR": str(inv_r.get("Centering_LR") or base_rec.get("Centering_LR") or ""),
            "Centering_TB": str(inv_r.get("Centering_TB") or base_rec.get("Centering_TB") or ""),
            "Sub_Centering": str(inv_r.get("Sub_Centering") or base_rec.get("Sub_Centering") or ""),
            "Sub_Corners": str(inv_r.get("Sub_Corners") or base_rec.get("Sub_Corners") or ""),
            "Sub_Edges": str(inv_r.get("Sub_Edges") or base_rec.get("Sub_Edges") or ""),
            "Sub_Surface": str(inv_r.get("Sub_Surface") or base_rec.get("Sub_Surface") or ""),
            "Est_Grade": str(inv_r.get("Est_Grade") or base_rec.get("Est_Grade") or ""),
            "Est_PSA": str(inv_r.get("Est_PSA") or base_rec.get("Est_PSA") or ""),
            "Est_BGS": str(inv_r.get("Est_BGS") or base_rec.get("Est_BGS") or ""),
            "Grading_Notes": str(inv_r.get("Grading_Notes") or base_rec.get("Grading_Notes") or ""),
            "Raw_Price": str(inv_r.get("Raw_Price") or base_rec.get("Raw_Price") or ""),
            "Valuation_Source": str(inv_r.get("Valuation_Source") or base_rec.get("Valuation_Source") or ""),
            "Min_Sale_Price": str(inv_r.get("Min_Sale_Price") or base_rec.get("Min_Sale_Price") or ""),
            "Rec_Sale_Price": str(inv_r.get("Rec_Sale_Price") or base_rec.get("Rec_Sale_Price") or ""),
            "PSA_9_Price": str(inv_r.get("PSA_9_Price") or base_rec.get("PSA_9_Price") or ""),
            "BGS_9_5_Price": str(inv_r.get("BGS_9_5_Price") or base_rec.get("BGS_9_5_Price") or ""),
            "PSA_10_Price": str(inv_r.get("PSA_10_Price") or base_rec.get("PSA_10_Price") or ""),
            "Est_Graded_PSA": str(inv_r.get("Est_Graded_PSA") or base_rec.get("Est_Graded_PSA") or ""),
            "Est_Graded_BGS": str(inv_r.get("Est_Graded_BGS") or base_rec.get("Est_Graded_BGS") or ""),
            "EV_PSA": str(inv_r.get("EV_PSA") or base_rec.get("EV_PSA") or ""),
            "EV_BGS": str(inv_r.get("EV_BGS") or base_rec.get("EV_BGS") or ""),
            "Best_Grader": str(inv_r.get("Best_Grader") or base_rec.get("Best_Grader") or ""),
            "Max_Net_Gain": str(inv_r.get("Max_Net_Gain") or base_rec.get("Max_Net_Gain") or ""),
            "Recommended_Action": str(inv_r.get("Recommended_Action") or base_rec.get("Recommended_Action") or ""),
            "Template_Similarity": str(inv_r.get("Template_Similarity") or base_rec.get("Template_Similarity") or ""),
            "OCR_Confidence": str(inv_r.get("OCR_Confidence") or base_rec.get("OCR_Confidence") or ""),
            "Front_File": rest_f,
            "Back_File": rest_b,
            "Corners_File": rest_c,
            "Matched_Template_Front": str(inv_r.get("Matched_Template_Front") or base_rec.get("Matched_Template_Front") or ""),
            "Matched_Template_Back": str(inv_r.get("Matched_Template_Back") or base_rec.get("Matched_Template_Back") or ""),
            "Source_Batch": source_batch,
            "Date_Added": str(inv_r.get("Date_Added") or base_rec.get("Date_Added") or ""),
            "Label_Printed": str(inv_r.get("Label_Printed") or "False"),
            "Print Label": str(inv_r.get("Print Label") or "Yes"),
        })
        for gk in ("Is_Graded", "Grading_Company", "Graded_Grade", "Cert_Number"):
            if gk in all_cols:
                base_rec[gk] = str(inv_r.get(gk) or base_rec.get(gk) or "")
        rebuilt_rows.append(base_rec)

    tmp_man = man_p.with_suffix(".csv.tmp")
    pd.DataFrame(rebuilt_rows, columns=all_cols).to_csv(tmp_man, index=False, encoding="utf-8-sig")
    os.replace(str(tmp_man), str(man_p))

    existing_meta: dict[str, Any] = {}
    if meta_p.is_file():
        try:
            raw_m = json.loads(meta_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_m, dict):
                existing_meta = raw_m
        except Exception:
            existing_meta = {}

    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for idx, rec in enumerate(rebuilt_rows, 1):
        sk = str(rec.get("SKU") or "").strip()
        if not sk:
            continue
        m_item = dict(existing_meta.get(sk) or {}) if isinstance(existing_meta.get(sk), dict) else {}
        f_fn = str(rec.get("Front_File") or "").strip()
        b_fn = str(rec.get("Back_File") or "").strip()
        f_on_disk = bool(f_fn and (dst_batch_dir / f_fn).is_file())
        b_on_disk = bool(b_fn and (dst_batch_dir / b_fn).is_file())

        m_item.update({
            "sku": sk,
            "batch_name": source_batch,
            "queue_order": int(m_item.get("queue_order") or idx),
            "created_at": str(m_item.get("created_at") or now_iso),
            "pending_rename": False,
            "front_rotation_cw": 0,
            "back_rotation_cw": 0,
            "restored_from_undo_commit": True,
        })
        if f_on_disk:
            m_item["fast_id_only"] = False
            m_item["raw_front_path"] = str(dst_batch_dir / f_fn)
            m_item["deferred_front_file"] = f_fn
        if b_on_disk:
            m_item["raw_back_path"] = str(dst_batch_dir / b_fn)
            m_item["deferred_back_file"] = b_fn
        existing_meta[sk] = m_item

    _cfg.atomic_write_text(meta_p, json.dumps(existing_meta, indent=2, ensure_ascii=False), encoding="utf-8")


def execute_undo_commit(
    source_batch: str,
    commit_id: Optional[str] = None,
    mode: str = "restore_raw_for_reprocess",
    server_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Atomically rolls back a committed batch from `Inventory.csv`:
      - Mode 1 (`restore_raw_for_reprocess`):
          Creates `.bak.csv` backup, removes SKUs from `Inventory.csv`, deletes moved images
          (+ `_Raw_Originals` sidecars) from `_My_Collection`, moves archived raw scans back
          into `INPUT_PATH` (`Incoming_Scans`), clears `_COMMITTED.lock`/`.committed_skus.json`
          if batch dir exists, purges `Scanner_Prototypes`, invalidates caches, and re-syncs
          `Copy_Number` + Sales Strategy once.
      - Mode 2 (`restore_to_review_batch`):
          Creates `.bak.csv` backup, removes SKUs from `Inventory.csv`, restores archived
          batch folder (or reconstructs manifest + metadata) into `<BATCHES_DIR>/<batch>`,
          moves `_My_Collection` images back into `<BATCHES_DIR>/<batch>`, purges
          `Scanner_Prototypes`, invalidates caches, and re-syncs `Copy_Number` + Sales Strategy.
    """
    clean_mode = str(mode or "restore_raw_for_reprocess").strip() or "restore_raw_for_reprocess"
    if clean_mode not in VALID_UNDO_MODES:
        return {
            "ok": False,
            "success": False,
            "error": f"Invalid undo mode '{clean_mode}'. Expected one of {VALID_UNDO_MODES}.",
        }

    rt = _resolve_runtime_paths()

    # Check active scan_ingest locks first
    if str(source_batch or "").strip():
        try:
            from Core.commit_pipeline import check_active_scan_locks

            locks = check_active_scan_locks(
                [str(source_batch).strip()],
                batches_dir=rt["batches_dir"],
                state_dirs=[rt["logs_dir"], rt["cache_system_dir"]],
            )
            if locks:
                return {
                    "ok": False,
                    "success": False,
                    "locked": True,
                    "error": f"Cannot undo commit while scan_ingest worker holds batch '{source_batch}': {locks}",
                }
        except Exception:
            pass

    inv_file = rt["inventory_file"]
    inv_lock = inv_file.with_suffix(".csv.lock")

    with _cfg.interprocess_file_lock(inv_lock):
        inv_df = _db.load_inventory_df()
        bundle = _resolve_batch_bundle(source_batch, commit_id=commit_id, inv_df=inv_df, paths=rt)
        sb = bundle["source_batch"]
        if not sb:
            return {
                "ok": False,
                "success": False,
                "error": "A 'source_batch' or valid 'commit_id' is required.",
            }
        if bundle["sku_count"] == 0:
            return {
                "ok": False,
                "success": False,
                "source_batch": sb,
                "error": f"No committed SKUs found in Inventory.csv for batch '{sb}'.",
            }

        # 1. Timestamped `.bak.csv` backup BEFORE mutating anything
        backup_path = _create_inventory_backup(inv_file)

        removed_skus = list(bundle["skus"])
        removed_sku_set = set(removed_skus)
        removed_rows = list(bundle["rows"])
        affected_sets = list(bundle["sets"])
        col_paths = list(bundle["collection_paths"])
        by_sku_side = dict(bundle["by_sku_side"])

        cleaned_images_count = 0
        restored_raw_path = ""
        restored_batch_path = ""

        # 2. Execute file operations for selected mode
        if clean_mode == "restore_raw_for_reprocess":
            for img_p in col_paths:
                if _delete_collection_image_and_sidecars(img_p, rt["reviewed_dir"], rt["archive_dir"]):
                    cleaned_images_count += 1

            raw_arc_dir = bundle["raw_archive_dir"]
            if raw_arc_dir is not None and raw_arc_dir.is_dir():
                clean_raw_name = _strip_archive_ts_suffix(raw_arc_dir.name) or sb
                dst_raw = rt["input_path"] / clean_raw_name
                if dst_raw.exists():
                    dst_raw = _db._make_collision_safe_archive_path(dst_raw)
                ok_mv, final_raw_dst, _warn = _safe_move_or_merge_dir(raw_arc_dir, dst_raw)
                if ok_mv and final_raw_dst is not None:
                    restored_raw_path = str(final_raw_dst)

            existing_bdir = rt["batches_dir"] / sb
            if existing_bdir.is_dir():
                lock_f = existing_bdir / "_COMMITTED.lock"
                if lock_f.exists():
                    try:
                        _clear_readonly(lock_f)
                        lock_f.unlink()
                    except Exception:
                        pass
                c_skus_f = existing_bdir / ".committed_skus.json"
                if c_skus_f.is_file():
                    try:
                        raw_cs = json.loads(c_skus_f.read_text(encoding="utf-8-sig"))
                        cur_list = raw_cs.get("skus", []) if isinstance(raw_cs, dict) else (raw_cs if isinstance(raw_cs, list) else [])
                        rem_cs = [str(x).strip() for x in cur_list if str(x).strip() and str(x).strip() not in removed_sku_set]
                        if rem_cs:
                            _cfg.atomic_write_text(
                                c_skus_f,
                                json.dumps({"skus": sorted(rem_cs), "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, indent=2),
                                encoding="utf-8",
                            )
                        else:
                            c_skus_f.unlink(missing_ok=True)
                    except Exception:
                        pass

        else:  # Mode 2: restore_to_review_batch
            dst_batch_dir = rt["batches_dir"] / sb
            batch_arc_dir = bundle["batch_archive_dir"]
            if batch_arc_dir is not None and batch_arc_dir.is_dir():
                _safe_move_or_merge_dir(batch_arc_dir, dst_batch_dir)
            else:
                dst_batch_dir.mkdir(parents=True, exist_ok=True)

            restored_files_by_sku_side: dict[tuple[str, str], str] = {}
            moved_resolved: set[str] = set()

            for (sku_k, side_k), src_img_p in by_sku_side.items():
                if not src_img_p.is_file():
                    continue
                dst_img_p = dst_batch_dir / src_img_p.name
                # Relocate any _Raw_Originals backup back to batch dir first
                if side_k in ("F", "B"):
                    try:
                        from Core.image_deskew import relocate_raw_original_backup

                        relocate_raw_original_backup(src_img_p, dst_img_p, remove_source=True)
                    except Exception:
                        pass
                if _safe_move_file(src_img_p, dst_img_p):
                    cleaned_images_count += 1
                    restored_files_by_sku_side[(sku_k, side_k)] = dst_img_p.name
                    try:
                        moved_resolved.add(str(src_img_p.resolve()).lower())
                    except Exception:
                        moved_resolved.add(str(src_img_p).lower())
                    _prune_empty_dirs_under(src_img_p.parent, rt["reviewed_dir"])

            # Move any additional collection images discovered for those SKUs
            for extra_p in col_paths:
                try:
                    rk = str(extra_p.resolve()).lower()
                except Exception:
                    rk = str(extra_p).lower()
                if rk in moved_resolved or not extra_p.is_file():
                    continue
                if _safe_move_file(extra_p, dst_batch_dir / extra_p.name):
                    cleaned_images_count += 1
                    _prune_empty_dirs_under(extra_p.parent, rt["reviewed_dir"])

            _reconstruct_or_sync_review_batch(
                dst_batch_dir=dst_batch_dir,
                source_batch=sb,
                removed_rows=removed_rows,
                restored_files_by_sku_side=restored_files_by_sku_side,
            )
            restored_batch_path = str(dst_batch_dir)

        # 3. Purge Scanner_Prototypes entries so mis-IDs cannot poison DINOv2 matching
        prototypes_purged = 0
        proto_dir = rt["cache_dir"] / "Scanner_Prototypes"
        if bundle["proto_specs"] and (proto_dir / "prototypes_meta.json").is_file():
            try:
                from Core.color_calibration import LocalScannerPrototypeBank

                bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
                prototypes_purged = bank.remove_prototypes(bundle["proto_specs"], auto_save=True)
            except Exception:
                prototypes_purged = 0
        try:
            import sys as _sys

            vg_mod = _sys.modules.get("Core.vision_grader")
            if vg_mod is not None and hasattr(vg_mod, "_LAZY_PROTO_BANK_CACHE"):
                vg_mod._LAZY_PROTO_BANK_CACHE.clear()
        except Exception:
            pass

        # 4. Remove SKUs from Inventory.csv & run Copy_Number sync ONCE on remaining rows
        remaining_df = inv_df[~inv_df["SKU"].astype(str).str.strip().isin(removed_sku_set)].reset_index(drop=True)
        if not remaining_df.empty:
            remaining_df, _ = _db.sync_inventory_copy_numbers_and_files(
                remaining_df,
                previous_inv_df=inv_df,
            )
            remaining_df = _db.normalize_print_label_df(remaining_df)
        else:
            remaining_df = pd.DataFrame(columns=_db.EFFECTIVE_INVENTORY_COLUMNS)
        _db.save_inventory_df(remaining_df)

    # 5. Mark journal entry as undone=True (if journaled)
    j_path = rt["journal_file"]
    if j_path.is_file():
        try:
            with _cfg.interprocess_file_lock(j_path.with_suffix(".json.lock")):
                j_entries = _read_journal_unlocked(j_path)
                changed_j = False
                for je in j_entries:
                    if bool(je.get("undone", False)):
                        continue
                    je_cid = str(je.get("commit_id") or "").strip()
                    je_sb = str(je.get("source_batch") or "").strip()
                    if (bundle["commit_id"] and je_cid == bundle["commit_id"]) or (
                        not bundle["commit_id"] and je_sb == sb
                    ):
                        je["undone"] = True
                        je["undone_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        je["undo_mode"] = clean_mode
                        changed_j = True
                if changed_j:
                    _write_journal_unlocked(j_path, j_entries)
        except Exception:
            pass

    # 6. Recalculate Sales Strategy once on remaining rows (if non-empty)
    if not remaining_df.empty:
        try:
            from Core.sales_engine import recalculate_sales_strategy_from_cache

            recalculate_sales_strategy_from_cache(
                save_inventory=True,
                trigger_source="undo_commit",
            )
            remaining_df = _db.load_inventory_df()
        except Exception:
            pass

    # 7. Invalidate visual & hub caches (strictly isolated to active base_dir)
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
                reason="undo_commit",
                changed_sets=affected_sets or None,
            )
        finally:
            if rebound_nv:
                _nv.NEURAL_EMBEDDINGS_CACHE_FILE = orig_nv_cache
            if rebound_vg:
                _vg.FEATURE_CACHE_FILE = orig_vg_cache
    except Exception:
        pass

    if isinstance(server_context, dict):
        clear_fn = server_context.get("clear_hub_caches")
        if callable(clear_fn):
            try:
                clear_fn("inventory")
            except Exception:
                pass

    updated_records = (
        remaining_df.fillna("").to_dict(orient="records")
        if isinstance(remaining_df, pd.DataFrame) and not remaining_df.empty
        else []
    )

    return {
        "ok": True,
        "success": True,
        "mode": clean_mode,
        "source_batch": sb,
        "commit_id": bundle["commit_id"],
        "backup_path": str(backup_path),
        "removed_sku_count": len(removed_skus),
        "removed_skus": removed_skus,
        "cleaned_images_count": cleaned_images_count,
        "restored_raw_path": restored_raw_path,
        "restored_batch_path": restored_batch_path,
        "prototypes_purged": prototypes_purged,
        "rows": updated_records,
    }


# ==============================================================================
# 4. SCAN & CLEAN ORPHAN `_My_Collection` IMAGES
# ==============================================================================
def _build_batch_sku_hints(
    batches_dir: Path,
    processed_archive_dir: Path,
    extra_archive_dirs: Optional[list[Path]] = None,
) -> dict[str, str]:
    """Maps SKU -> batch_name across uncommitted/archived batch manifests for diagnostic hints."""
    hints: dict[str, str] = {}
    search_roots = [batches_dir, processed_archive_dir] + list(extra_archive_dirs or [])
    for root_d in search_roots:
        if not root_d.is_dir():
            continue
        try:
            b_dirs = [d for d in root_d.iterdir() if d.is_dir()]
        except Exception:
            continue
        for bd in b_dirs:
            man_p = bd / "Batch_Inventory_Manifest.csv"
            if man_p.is_file():
                try:
                    bdf = pd.read_csv(man_p, usecols=lambda c: c == "SKU", dtype=str, keep_default_na=False)
                    for sk in bdf["SKU"].astype(str).tolist():
                        sk_s = sk.strip()
                        if sk_s and sk_s not in hints:
                            hints[sk_s] = bd.name
                except Exception:
                    pass
    return hints


def scan_orphan_collection_images() -> dict[str, Any]:
    """
    Walks `_My_Collection` (`REVIEWED_CARDS_DIR`) and identifies orphaned card images
    whose SKU (extracted from `_[0000123]_F` or `0000123_F`) or filename is absent from
    `Inventory.csv` (such as partial image moves from interrupted commits like
    `Penny_Sleeves_-_12022026_-_181743`).
    """
    rt = _resolve_runtime_paths()
    reviewed_dir = rt["reviewed_dir"]
    if not reviewed_dir.is_dir():
        return {
            "ok": True,
            "success": True,
            "reviewed_dir": str(reviewed_dir),
            "orphan_count": 0,
            "total_bytes": 0,
            "total_mb": 0.0,
            "orphans": [],
        }

    inv_df = _db.load_inventory_df()
    live_skus: set[str] = set()
    referenced_names_low: set[str] = set()
    referenced_rel_low: set[str] = set()

    if not inv_df.empty:
        for _, r in inv_df.iterrows():
            sk = str(r.get("SKU") or "").strip()
            if sk:
                live_skus.add(sk)
                if sk.isdigit():
                    live_skus.add(f"{int(sk):07d}")
            set_n = _db.normalize_set_name(r.get("Set") or "")
            s_folder = _cfg.sanitize_filename_part(set_n).lower() if set_n else ""
            for col in ("Front_File", "Back_File", "Corners_File"):
                fn = str(r.get(col) or "").strip()
                if fn:
                    fn_low = Path(fn).name.lower()
                    referenced_names_low.add(fn_low)
                    if s_folder:
                        referenced_rel_low.add(f"{s_folder}/{fn_low}")

    batch_hints = _build_batch_sku_hints(
        rt["batches_dir"],
        rt["processed_archive_dir"],
        extra_archive_dirs=[Path(lr) / "Committed_Batches" for lr in (rt.get("legacy_archive_dirs") or [])],
    )

    orphans: list[dict[str, Any]] = []
    total_bytes = 0

    for root_str, _dirs, files in os.walk(reviewed_dir):
        root_p = Path(root_str)
        parts_rel = root_p.relative_to(reviewed_dir).parts if root_p != reviewed_dir else ()
        in_raw_originals = "_Raw_Originals" in parts_rel

        for fname in sorted(files):
            fp = root_p / fname
            if fp.suffix.lower() not in _IMAGE_EXTENSIONS:
                continue

            fn_low = fname.lower()
            try:
                rel_posix = fp.relative_to(reviewed_dir).as_posix()
            except Exception:
                rel_posix = fname

            sku_extracted = _extract_sku_from_filename(fname)

            if in_raw_originals:
                # Keep _Raw_Originals image if its parent card image is live in Inventory.csv
                parent_set_dir = root_p.parent if root_p.name == "_Raw_Originals" else reviewed_dir
                sibling_card = parent_set_dir / fname
                if (sku_extracted and sku_extracted in live_skus) or (fn_low in referenced_names_low) or (
                    sibling_card.is_file() and fn_low in referenced_names_low
                ):
                    continue
                is_orphan = True
            else:
                if sku_extracted:
                    is_orphan = (sku_extracted not in live_skus) and (rel_posix.lower() not in referenced_rel_low) and (fn_low not in referenced_names_low)
                else:
                    is_orphan = (rel_posix.lower() not in referenced_rel_low) and (fn_low not in referenced_names_low)

            if not is_orphan:
                continue

            try:
                st = fp.stat()
                sz = int(st.st_size)
                mt_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                sz = 0
                mt_str = ""

            total_bytes += sz
            set_folder_name = parts_rel[0] if parts_rel else ""
            orphans.append({
                "path": str(fp),
                "rel_path": rel_posix,
                "filename": fname,
                "set_folder": set_folder_name,
                "sku": sku_extracted,
                "size_bytes": sz,
                "size_mb": round(sz / (1024.0 * 1024.0), 4),
                "mtime": mt_str,
                "is_raw_original_sidecar": in_raw_originals,
                "source_batch_hint": batch_hints.get(sku_extracted, "") if sku_extracted else "",
            })

    return {
        "ok": True,
        "success": True,
        "reviewed_dir": str(reviewed_dir),
        "orphan_count": len(orphans),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024.0 * 1024.0), 3),
        "orphans": orphans,
    }


def clean_orphan_collection_images(
    dry_run: bool = True,
    action: str = "quarantine",
    paths: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Cleans verified orphan `_My_Collection` images:
      - `dry_run=True`: returns preview counts & paths without moving or unlinking any files.
      - `action="quarantine"`: moves orphans into `<ARCHIVE_DIR>/Orphan_Collection_Quarantine/<timestamp>/`.
      - `action="delete"`: unlinks orphans strictly inside `_My_Collection`.
    Never touches files outside `_My_Collection` or files belonging to live `Inventory.csv` SKUs.
    """
    clean_action = str(action or "quarantine").strip().lower()
    if clean_action not in VALID_ORPHAN_ACTIONS:
        return {
            "ok": False,
            "success": False,
            "error": f"Invalid orphan cleanup action '{clean_action}'. Expected one of {VALID_ORPHAN_ACTIONS}.",
        }

    rt = _resolve_runtime_paths()
    reviewed_dir = rt["reviewed_dir"]
    scan_res = scan_orphan_collection_images()
    verified_orphans = scan_res.get("orphans") or []

    verified_by_resolved: dict[str, dict[str, Any]] = {}
    for item in verified_orphans:
        try:
            rk = str(Path(item["path"]).resolve()).lower()
        except Exception:
            rk = str(item["path"]).lower()
        verified_by_resolved[rk] = item

    if paths is not None:
        selected_items: list[dict[str, Any]] = []
        seen_sel: set[str] = set()
        for raw_p in paths:
            s_p = str(raw_p or "").strip()
            if not s_p:
                continue
            cand_p = Path(s_p)
            if not cand_p.is_absolute():
                cand_p = reviewed_dir / s_p
            if not _is_path_under_dir(cand_p, reviewed_dir):
                continue
            try:
                rk = str(cand_p.resolve()).lower()
            except Exception:
                rk = str(cand_p).lower()
            if rk in verified_by_resolved and rk not in seen_sel:
                seen_sel.add(rk)
                selected_items.append(verified_by_resolved[rk])
    else:
        selected_items = list(verified_orphans)

    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    planned_quarantine_dir = rt["archive_dir"] / "Orphan_Collection_Quarantine" / ts_tag

    if dry_run:
        planned_bytes = sum(int(it.get("size_bytes") or 0) for it in selected_items)
        return {
            "ok": True,
            "success": True,
            "dry_run": True,
            "action": clean_action,
            "would_clean_count": len(selected_items),
            "cleaned_count": 0,
            "would_free_mb": round(planned_bytes / (1024.0 * 1024.0), 3),
            "freed_bytes": 0,
            "freed_mb": 0.0,
            "quarantine_dir": str(planned_quarantine_dir) if clean_action == "quarantine" and selected_items else "",
            "remaining_orphan_count": len(verified_orphans),
            "orphans": selected_items,
        }

    cleaned_count = 0
    freed_bytes = 0
    cleaned_paths: list[str] = []
    quarantine_used = False

    for item in selected_items:
        src_p = Path(item["path"])
        if not src_p.is_file() or not _is_path_under_dir(src_p, reviewed_dir):
            continue
        sz = int(item.get("size_bytes") or 0)
        rel_p = Path(item.get("rel_path") or src_p.name)

        if clean_action == "quarantine":
            dst_q = planned_quarantine_dir / rel_p
            if _safe_move_file(src_p, dst_q):
                quarantine_used = True
                cleaned_count += 1
                freed_bytes += sz
                cleaned_paths.append(str(src_p))
                # Also quarantine any Archive `_Raw_Originals` sidecar for this orphan
                try:
                    from Core.image_deskew import get_raw_original_path

                    arc_raw = get_raw_original_path(src_p, archive_root=rt["archive_dir"] / "_Raw_Originals")
                    if arc_raw.is_file():
                        _safe_move_file(arc_raw, planned_quarantine_dir / "_Archive_Raw_Originals" / rel_p)
                        _prune_empty_dirs_under(arc_raw.parent, rt["archive_dir"] / "_Raw_Originals")
                except Exception:
                    pass
                _prune_empty_dirs_under(src_p.parent, reviewed_dir)
        else:  # delete
            if _delete_collection_image_and_sidecars(src_p, reviewed_dir, rt["archive_dir"]):
                cleaned_count += 1
                freed_bytes += sz
                cleaned_paths.append(str(src_p))

    remaining = max(0, len(verified_orphans) - cleaned_count)
    return {
        "ok": True,
        "success": True,
        "dry_run": False,
        "action": clean_action,
        "cleaned_count": cleaned_count,
        "cleaned_paths": cleaned_paths,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024.0 * 1024.0), 3),
        "quarantine_dir": str(planned_quarantine_dir) if quarantine_used else "",
        "remaining_orphan_count": remaining,
    }


__all__ = [
    "VALID_ORPHAN_ACTIONS",
    "VALID_UNDO_MODES",
    "clean_orphan_collection_images",
    "execute_undo_commit",
    "list_committed_batches",
    "load_commit_journal",
    "preview_undo_commit",
    "record_commit_journal_entry",
    "scan_orphan_collection_images",
    "update_commit_journal_phase2",
]
