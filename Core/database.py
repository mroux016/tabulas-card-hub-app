from __future__ import annotations
# ==============================================================================
# Core/database.py - 1-CARD-PER-ROW INVENTORY, 7-DIGIT SKU & CHECKLIST ENGINE
# ==============================================================================
import csv
import gc
import inspect
import io
import json
import logging
import os
import pickle
import re
import shutil
import stat
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import pandas as pd

__version__ = "0.25.0-beta.1"
__last_updated__ = "2026-11-21 18:45:00"

from Core.config import (
    ACTIVE_BATCH_FILE,
    ARCHIVE_SCAN_PATH,
    ATTRIBUTE_AND_REVALUE_COLUMNS,
    BASE_DIR,
    BATCHES_DIR,
    BATCH_MANIFEST_COLUMNS,
    CHECKLIST_CACHE_FILE,
    CHECKLIST_PATH,
    FALLBACK_SCAN_PATH,
    INPUT_PATH,
    INVENTORY_COLUMNS,
    INVENTORY_DIR,
    INVENTORY_FILE,
    LOGS_DIR,
    PROCESSED_ARCHIVE_DIR,
    REFERENCE_TEMPLATES_DIR,
    REVIEWED_CARDS_DIR,
    SET_CHECKLISTS_DIR,
    SKU_COUNTER_FILE,
    SKU_START,
    atomic_write_bytes,
    atomic_write_text,
    build_card_image_filenames,
    build_card_image_stem,
    canonical_set_key,
    canonical_subset_key,
    case_safe_rename_path,
    ensure_directories,
    fast_atomic_move_dir_or_file,
    format_print_run,
    interprocess_file_lock,
    norm,
    parse_unified_card_filename,
    sanitize_filename_part,
    series_stripped_subset_key,
    strip_accents,
    strip_redundant_set_prefix,
)
import Core.config as _cfg
from Core.graded_cards import (
    GRADED_INVENTORY_COLUMNS,
    format_graded_badge,
    graded_group_key,
    is_card_graded,
    normalize_graded_fields,
)

from Core.parallel_inference import (
    classify_subset_taxonomy,
    enrich_checklist_taxonomy_df as _enrich_checklist_taxonomy_df_impl,
)

CHECKLIST_TAXONOMY_COLUMNS: tuple[str, ...] = ("Subset_Family", "Subset_Tier")

EFFECTIVE_INVENTORY_COLUMNS: list[str] = list(INVENTORY_COLUMNS) + [
    c for c in GRADED_INVENTORY_COLUMNS if c not in INVENTORY_COLUMNS
] + [
    c for c in ATTRIBUTE_AND_REVALUE_COLUMNS if c not in INVENTORY_COLUMNS and c not in GRADED_INVENTORY_COLUMNS
]

ACTIVE_JOB_STATE_FILE = LOGS_DIR / "job_state_ingest_inventory.json"
ACTIVE_JOB_LOG_FILE = LOGS_DIR / "job_log_ingest_inventory.log"
LEGACY_JOB_LOG_FILE = LOGS_DIR / "active_job_terminal.log"

_INITIAL_INVENTORY_FILE: Path = Path(INVENTORY_FILE)
_INITIAL_ACTIVE_JOB_STATE_FILE: Path = Path(ACTIVE_JOB_STATE_FILE)
_INITIAL_ACTIVE_JOB_LOG_FILE: Path = Path(ACTIVE_JOB_LOG_FILE)
_INITIAL_LEGACY_JOB_LOG_FILE: Path = Path(LEGACY_JOB_LOG_FILE)
_INVENTORY_AUTO_BACKUP_INTERVAL_SEC: float = 1800.0
_INVENTORY_AUTO_BACKUP_MAX_KEEP: int = 10


# ==============================================================================
# 0. VERBOSE CONSOLE & LIVE MONITOR ACTION LOGGER + ONEDRIVE-SAFE FILE OPS
# ==============================================================================
def log_action_detail(
    msg: str,
    monitor_title: Optional[str] = None,
    current: int = 1,
    total: int = 1,
    status: str = "COMPLETED",
):
    """
    Prints detailed action logs immediately to the console (stdout) AND appends
    them to the Scan & Inventory lane log (job_log_ingest_inventory.log).
    """
    ensure_directories()
    ts = datetime.now().strftime("%H:%M:%S")
    clean_msg = str(msg).rstrip("\r\n")
    if not clean_msg:
        return

    formatted = f"[{ts}] {clean_msg}"
    try:
        print(formatted, flush=True)
    except UnicodeEncodeError:
        print(formatted.encode("ascii", errors="replace").decode("ascii"), flush=True)
    except Exception:
        pass

    ascii_line = clean_msg.encode("ascii", "ignore").decode("ascii")
    from Core.config import assert_pytest_prod_write_blocked
    cur_sys_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", LOGS_DIR))
    eff_act_log = Path(ACTIVE_JOB_LOG_FILE) if Path(ACTIVE_JOB_LOG_FILE) != _INITIAL_ACTIVE_JOB_LOG_FILE else (cur_sys_dir / "job_log_ingest_inventory.log")
    eff_leg_log = Path(LEGACY_JOB_LOG_FILE) if Path(LEGACY_JOB_LOG_FILE) != _INITIAL_LEGACY_JOB_LOG_FILE else (cur_sys_dir / "active_job_terminal.log")
    eff_state_file = Path(ACTIVE_JOB_STATE_FILE) if Path(ACTIVE_JOB_STATE_FILE) != _INITIAL_ACTIVE_JOB_STATE_FILE else (cur_sys_dir / "job_state_ingest_inventory.json")
    for log_f in (eff_act_log, eff_leg_log):
        try:
            assert_pytest_prod_write_blocked(log_f, operation="log_action_detail")
            log_f.parent.mkdir(parents=True, exist_ok=True)
            with open(log_f, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] {ascii_line}\n")
        except Exception as exc:
            if "PYTEST PROD WRITE BLOCKED" in str(exc):
                raise
            pass

    if monitor_title:
        try:
            assert_pytest_prod_write_blocked(eff_state_file, operation="log_action_detail_state")
            running_bg = False
            if eff_state_file.exists():
                with open(eff_state_file, "r", encoding="utf-8") as fr:
                    cur_state = json.load(fr)
                if cur_state.get("status") == "RUNNING" and int(cur_state.get("pid", 0)) > 0:
                    running_bg = True
            if not running_bg:
                now_ep = time.time()
                pct = min(100, int(round(100.0 * current / max(1, total))))
                new_state = {
                    "lane": "ingest_inventory",
                    "status": status,
                    "job_type": "ui_action",
                    "title": monitor_title,
                    "current": int(current),
                    "total": max(1, int(total)),
                    "percent": pct,
                    "current_item": clean_msg[:95],
                    "start_epoch": now_ep,
                    "updated_epoch": now_ep,
                    "elapsed_seconds": 0.0,
                    "eta_seconds": None,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "pid": 0,
                    "error_msg": "",
                }
                eff_state_file.parent.mkdir(parents=True, exist_ok=True)
                with open(eff_state_file, "w", encoding="utf-8") as fw:
                    json.dump(new_state, fw, indent=2)
        except Exception as exc:
            if "PYTEST PROD WRITE BLOCKED" in str(exc):
                raise
            pass


def _clear_readonly_flag(path: Path):
    try:
        if path.exists():
            os.chmod(path, stat.S_IWRITE)
    except Exception:
        pass


def _safe_move_file(src: Path, dst: Path, retries: int = 5) -> bool:
    """Moves a single file safely using `fast_atomic_move_dir_or_file`."""
    src_p = Path(src)
    dst_p = Path(dst)
    if not src_p.exists() or not src_p.is_file():
        return False
    ok, _final_dst, err = fast_atomic_move_dir_or_file(
        src_p,
        dst_p,
        merge_if_exists=False,
        collision_safe_rename=False,
        retries=retries,
    )
    if not ok and err:
        log_action_detail(f"  [!] Warning: Could not move file {src_p.name} -> {dst_p}: {err}")
    return ok


def _carry_raw_original_image(
    src_dir: Path,
    src_filename: str,
    dst_dir: Path,
    dst_filename: str,
    *,
    move_file: bool = True,
) -> bool:
    """
    Relocates or copies a card's untouched `_Raw_Originals` backup from `src_dir / src_filename`
    to `dst_dir / dst_filename` inside `TABULAS_ARCHIVE_DIR/_Raw_Originals/` (falling back
    seamlessly to any legacy local `_Raw_Originals` file). Never raises or fails commit if absent.
    """
    try:
        src_fn = str(src_filename or "").strip()
        dst_fn = str(dst_filename or "").strip()
        if not src_fn or not dst_fn:
            return False
        from Core.image_deskew import relocate_raw_original_backup

        res = relocate_raw_original_backup(
            Path(src_dir) / src_fn,
            Path(dst_dir) / dst_fn,
            remove_source=bool(move_file),
        )
        return res is not None
    except Exception:
        return False


def _make_collision_safe_archive_path(dst_dir: Path) -> Path:
    """Returns a non-colliding archive destination path, appending a timestamp (and counter if needed)."""
    dst_dir = Path(dst_dir)
    if not dst_dir.exists():
        return dst_dir
    ts_suf = datetime.now().strftime("%Y%m%d_%H%M%S")
    cand = dst_dir.parent / f"{dst_dir.name}_{ts_suf}"
    idx = 1
    while cand.exists():
        cand = dst_dir.parent / f"{dst_dir.name}_{ts_suf}_{idx}"
        idx += 1
    return cand


def _is_same_filesystem(path_a: Path, path_b: Path) -> bool:
    """Returns True when `path_a` and `path_b` reside on the same drive / filesystem."""
    try:
        a_res = Path(path_a).resolve()
        b_parent = Path(path_b).parent.resolve()
        if os.name == "nt":
            return bool(a_res.drive and b_parent.drive and a_res.drive.lower() == b_parent.drive.lower())
        return a_res.stat().st_dev == b_parent.stat().st_dev
    except Exception:
        return False


def _verify_copied_tree(src_dir: Path, dst_dir: Path) -> tuple[bool, str]:
    """Verifies every file under `src_dir` exists under `dst_dir` with matching byte size."""
    try:
        for item in src_dir.rglob("*"):
            if not item.is_file():
                continue
            rel = item.relative_to(src_dir)
            dst_item = dst_dir / rel
            if not dst_item.is_file():
                return False, f"Missing archived file: {rel}"
            if dst_item.stat().st_size != item.stat().st_size:
                return False, f"Size mismatch on archived file: {rel}"
        return True, ""
    except Exception as exc:
        return False, f"Verification error: {exc}"


def _archive_directory_atomic(
    src_dir: Path,
    dst_dir: Path,
    retries: int = 4,
) -> tuple[bool, Optional[Path], str]:
    """
    Cross-drive-safe atomic directory archival (`D:` -> `D:` via <5ms `os.replace`,
    or cross-drive copy-verify-delete) backed by `Core.config.fast_atomic_move_dir_or_file`.
    Returns `(ok, final_dst_path, warning_msg)`.
    """
    src_p = Path(src_dir)
    dst_p = Path(dst_dir)
    if not src_p.exists() or not src_p.is_dir():
        return False, None, f"Source directory does not exist: {src_p}"
    return fast_atomic_move_dir_or_file(
        src_p,
        dst_p,
        merge_if_exists=False,
        collision_safe_rename=True,
        retries=retries,
    )


def _safe_archive_directory(src_dir: Path, dst_dir: Path) -> Path:
    """Moves a directory into Archive without crashing on Windows/OneDrive file locks."""
    ok, final_dst, _warn = _archive_directory_atomic(src_dir, dst_dir)
    if final_dst is not None:
        return final_dst
    return Path(dst_dir)


# ==============================================================================
# 1. SET NAME NORMALIZATION & NATURAL ALPHANUMERIC CARD NUMBER SORTING
# ==============================================================================
def normalize_set_name(name: Optional[str]) -> str:
    """
    Canonicalizes a card Set name so whitespace variants never create duplicate sets:
      - Converts None / NaN / pd.NA to "".
      - Replaces NBSP (\u00a0) and other Unicode whitespace / tabs / newlines.
      - Strips leading/trailing whitespace and collapses internal runs to a single space.
    """
    if name is None:
        return ""
    try:
        if pd.isna(name):
            return ""
    except (TypeError, ValueError):
        pass
    return " ".join(str(name).replace("\u00a0", " ").split())


def natural_card_sort_key(val) -> str:
    """Converts a card number like 'BCP-15' or '103' into a zero-padded natural sort string."""
    s = str(val or "").strip().lstrip("#").upper()
    if not s:
        return "9_ZZZZZZ"
    prefix = "0" if s[0].isdigit() else "1"
    padded = re.sub(r"(\d+)", lambda m: f"{int(m.group(1)):010d}", s)
    return f"{prefix}_{padded}"


def sort_cards_df(df: pd.DataFrame) -> pd.DataFrame:
    """Sorts a card DataFrame naturally by Set, Card Number, Subset, Copy_Number, and SKU."""
    if df is None or df.empty:
        return df
    out = df.copy()
    cnum_col = "Card Number" if "Card Number" in out.columns else ("Card_Number" if "Card_Number" in out.columns else None)
    sub_col = "Subset" if "Subset" in out.columns else ("Subset_Parallel" if "Subset_Parallel" in out.columns else None)

    out["_sort_set"] = out["Set"].map(normalize_set_name) if "Set" in out.columns else ""
    out["_sort_cnum"] = out[cnum_col].map(natural_card_sort_key) if cnum_col else ""
    out["_sort_sub"] = out[sub_col].astype(str) if sub_col else ""
    out["_sort_copy"] = pd.to_numeric(out.get("Copy_Number", 1), errors="coerce").fillna(1).astype(int)
    out["_sort_sku"] = pd.to_numeric(out.get("SKU", 0), errors="coerce").fillna(0).astype(int)

    out = out.sort_values(
        by=["_sort_set", "_sort_cnum", "_sort_sub", "_sort_copy", "_sort_sku"],
        ascending=[True, True, True, True, True],
    ).drop(columns=["_sort_set", "_sort_cnum", "_sort_sub", "_sort_copy", "_sort_sku"]).reset_index(drop=True)
    return out


# ==============================================================================
# 2. MASTER CHECKLIST LOADER, BINARY CACHE & INSTANT CARD LOOKUP ENGINE
# ==============================================================================
_CACHED_CHECKLIST_TUPLE = None
_CACHED_CHECKLIST_MTIME = None


def invalidate_master_checklist_cache(delete_disk_cache: bool = True) -> None:
    """Invalidates in-RAM and binary pickle Master Checklist caches across `Core.database` and `Core.scope_filters`."""
    global _CACHED_CHECKLIST_TUPLE, _CACHED_CHECKLIST_MTIME
    _CACHED_CHECKLIST_TUPLE = None
    _CACHED_CHECKLIST_MTIME = None
    if delete_disk_cache:
        import Core.config as _cfg_live

        cand_caches = [CHECKLIST_CACHE_FILE, getattr(_cfg_live, "CHECKLIST_CACHE_FILE", CHECKLIST_CACHE_FILE)]
        live_base = _cfg_live.get_live_base_dir()
        cand_caches.append(live_base / "Cache" / "Checklists" / "master_checklist_cache_v18.pkl")
        for cp in cand_caches:
            try:
                p_obj = Path(cp)
                if p_obj.is_file():
                    p_obj.unlink()
            except Exception:
                pass
    try:
        from Core.scope_filters import clear_scope_filter_caches

        clear_scope_filter_caches()
    except Exception:
        pass


def enrich_checklist_taxonomy_df(
    df: pd.DataFrame,
    *,
    force_recompute: bool = False,
    inplace: bool = False,
) -> pd.DataFrame:
    """
    Populates `Subset_Family` and `Subset_Tier` (`"0"`..`"4"`) across a checklist DataFrame
    using `Core/parallel_taxonomy.json` and per-Set card-number ownership analysis.
    """
    return _enrich_checklist_taxonomy_df_impl(df, force_recompute=force_recompute, inplace=inplace)


def persist_checklist_taxonomy(
    checklist_path: Path,
    *,
    force_recompute: bool = False,
) -> pd.DataFrame:
    """
    Reads a checklist CSV, ensures `Subset_Family` and `Subset_Tier` are populated,
    and atomically persists the enriched CSV back to `checklist_path`.
    """
    target = Path(checklist_path)
    if not target.is_file():
        return pd.DataFrame(
            columns=["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", *CHECKLIST_TAXONOMY_COLUMNS]
        )
    with interprocess_file_lock(target.with_suffix(".csv.lock")):
        df = pd.read_csv(target, dtype=str, keep_default_na=False)
        enriched = enrich_checklist_taxonomy_df(df, force_recompute=force_recompute)
        atomic_write_bytes(
            target,
            lambda tmp_p: enriched.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )
    return enriched


_CHECKLIST_LOAD_LOCK = threading.Lock()


def load_master_checklist(
    checklist_path: Path = CHECKLIST_PATH,
    force_reload: bool = False,
) -> tuple[pd.DataFrame, dict, set, dict]:
    """
    Loads Master_Checklist.csv and builds:
      - root_df: Deduplicated base/insert root cards with precomputed Subset_Family, Subset_Tier, norm_cnum, norm_player, norm_team
      - parallels_map: {(Set, norm_cnum, norm_player): [valid Subsets...]}
      - ordinary_roots: set of base/insert root subset names
      - print_run_map: {(Set, Subset, norm_cnum): print_run_str}
    """
    global _CACHED_CHECKLIST_TUPLE, _CACHED_CHECKLIST_MTIME
    ensure_directories()
    checklist_path = Path(checklist_path)

    if not checklist_path.exists():
        empty_root = pd.DataFrame(
            columns=[
                "Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes",
                "Subset_Family", "Subset_Tier", "norm_cnum", "norm_player", "norm_team",
            ]
        )
        return empty_root, {}, {"Base"}, {}

    is_master_file = False
    try:
        is_master_file = checklist_path.resolve() == CHECKLIST_PATH.resolve()
    except Exception:
        is_master_file = (checklist_path.name == CHECKLIST_PATH.name)

    mtime = checklist_path.stat().st_mtime
    ov_p = None
    ov_mtime_ns = 0
    if is_master_file and getattr(_cfg, "is_dev_sandbox_overlay", lambda: False)():
        ov_p = _cfg.get_sandbox_checklist_overlay_path()
        if ov_p.is_file():
            try:
                ov_mtime_ns = int(ov_p.stat().st_mtime_ns)
            except OSError:
                ov_mtime_ns = 0
    cache_sig = (str(checklist_path), mtime, ov_mtime_ns)
    if not force_reload and _CACHED_CHECKLIST_TUPLE is not None and _CACHED_CHECKLIST_MTIME == cache_sig:
        return _CACHED_CHECKLIST_TUPLE

    with _CHECKLIST_LOAD_LOCK:
        if not force_reload and _CACHED_CHECKLIST_TUPLE is not None and _CACHED_CHECKLIST_MTIME == cache_sig:
            return _CACHED_CHECKLIST_TUPLE

        chk_cache_read = _cfg.resolve_sandbox_read_path(CHECKLIST_CACHE_FILE)
        if is_master_file and not force_reload and chk_cache_read.exists():
            try:
                with open(chk_cache_read, "rb") as f:
                    cached = pickle.load(f)
                if isinstance(cached, dict) and cached.get("mtime") == (mtime, ov_mtime_ns) and "data" in cached:
                    cached_data = cached["data"]
                    cached_root = cached_data[0] if isinstance(cached_data, tuple) and len(cached_data) >= 1 else None
                    if (
                        cached_root is not None
                        and hasattr(cached_root, "columns")
                        and "Subset_Family" in cached_root.columns
                        and "Subset_Tier" in cached_root.columns
                    ):
                        _CACHED_CHECKLIST_TUPLE = cached_data
                        _CACHED_CHECKLIST_MTIME = cache_sig
                        return _CACHED_CHECKLIST_TUPLE
            except Exception:
                pass

        df = pd.read_csv(checklist_path, dtype=str, keep_default_na=False)
        if ov_p is not None and ov_p.is_file() and ov_p.stat().st_size > 0:
            try:
                ov_df = pd.read_csv(ov_p, dtype=str, keep_default_na=False)
                if not ov_df.empty and "Set" in ov_df.columns:
                    ov_sets = {normalize_set_name(s) for s in ov_df["Set"].dropna().tolist() if str(s).strip()}
                    if ov_sets and "Set" in df.columns:
                        df = df[~df["Set"].map(normalize_set_name).isin(ov_sets)]
                    df = pd.concat([df, ov_df], ignore_index=True)
            except Exception:
                pass
        for col in ("Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes"):
            if col not in df.columns:
                df[col] = ""
            df[col] = df[col].map(strip_accents).str.strip()

        df["Set"] = df["Set"].map(normalize_set_name)
        df["Subset"] = df["Subset"].replace("", "Base")
        df["Print Run"] = df["Print Run"].map(format_print_run)
        df = enrich_checklist_taxonomy_df(df, inplace=True)
        df["norm_cnum"] = df["Card Number"].map(norm)
        df["norm_player"] = df["Player"].map(norm)
        df["norm_team"] = df["Team"].map(norm)

        def _extract_attr_tags_and_subplayers(p_str: str, attr_str: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
            raw_parts = [p.strip() for p in str(p_str or "").split("/") if p.strip()]
            m_br = re.search(r"\[([^\]]+)\]", str(attr_str or ""))
            if m_br:
                for sub_p in m_br.group(1).split("/"):
                    sp_clean = sub_p.strip()
                    if sp_clean and sp_clean not in raw_parts:
                        raw_parts.append(sp_clean)

            tag_tokens = []
            clean_attr_no_br = re.sub(r"\[[^\]]*\]", "", str(attr_str or ""))
            for tok in clean_attr_no_br.split(","):
                t_c = tok.strip().upper()
                if t_c:
                    tag_tokens.append(t_c)

            norm_parts = tuple(norm(p) for p in raw_parts if norm(p))
            lasts = []
            for p in raw_parts:
                toks = [t for t in re.split(r"\s+", strip_accents(p).strip()) if t]
                if not toks:
                    continue
                if len(toks) >= 2 and toks[-1].upper().rstrip(".") in ("JR", "SR", "II", "III", "IV"):
                    last_tok = norm(toks[-2])
                    init_last = norm(toks[0][0] + toks[-2])
                else:
                    last_tok = norm(toks[-1])
                    init_last = norm(toks[0][0] + toks[-1]) if len(toks) >= 2 else last_tok
                if last_tok:
                    lasts.append(last_tok)
                if init_last and init_last != last_tok:
                    lasts.append(init_last)
            return tuple(tag_tokens), norm_parts, tuple(lasts)

        parsed_meta = [
            _extract_attr_tags_and_subplayers(p_v, a_v)
            for p_v, a_v in zip(df["Player"], df["Attributes"])
        ]
        df["attr_tags"] = [m[0] for m in parsed_meta]
        df["norm_player_parts"] = [m[1] for m in parsed_meta]
        df["norm_player_lasts"] = [m[2] for m in parsed_meta]
        df["is_multi_player"] = [
            ("/" in str(p_v)) or ("[" in str(a_v))
            for p_v, a_v in zip(df["Player"], df["Attributes"])
        ]

        parallels_map: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        card_num_subsets: dict[tuple[str, str], list[str]] = defaultdict(list)
        print_run_map: dict[tuple[str, str, str], str] = {}

        for s_val, sub_val, cn_val, n_cn, plr_val, n_plr, pr_val in zip(
            df["Set"],
            df["Subset"],
            df["Card Number"],
            df["norm_cnum"],
            df["Player"],
            df["norm_player"],
            df["Print Run"],
        ):
            k_norm = (s_val, n_cn, n_plr)
            if sub_val not in parallels_map[k_norm]:
                parallels_map[k_norm].append(sub_val)

            k_raw = (s_val, cn_val, plr_val)
            if k_raw != k_norm and sub_val not in parallels_map[k_raw]:
                parallels_map[k_raw].append(sub_val)

            if sub_val not in card_num_subsets[(s_val, n_cn)]:
                card_num_subsets[(s_val, n_cn)].append(sub_val)

            if pr_val:
                print_run_map[(s_val, sub_val, n_cn)] = pr_val
                print_run_map[(s_val, sub_val, cn_val)] = pr_val

        ordinary_roots = {"Base"}
        for (_, _), subs in card_num_subsets.items():
            if subs:
                shortest = min(subs, key=len)
                ordinary_roots.add(shortest)

        df["_sub_len"] = df["Subset"].str.len()
        df["_is_base"] = df["Subset"].str.upper().apply(lambda x: 0 if x == "BASE" or x.startswith("BASE ") else 1)
        df["_tier_int"] = pd.to_numeric(df["Subset_Tier"], errors="coerce").fillna(3).astype(int)
        root_df = (
            df.sort_values(by=["_is_base", "_tier_int", "_sub_len"])
            .drop_duplicates(subset=["Set", "norm_cnum", "norm_player"], keep="first")
            .drop(columns=["_sub_len", "_is_base", "_tier_int"])
            .reset_index(drop=True)
        )

        result_tuple = (root_df, dict(parallels_map), ordinary_roots, print_run_map)
        _CACHED_CHECKLIST_TUPLE = result_tuple
        _CACHED_CHECKLIST_MTIME = cache_sig

        if is_master_file:
            try:
                chk_cache_write = _cfg.resolve_sandbox_write_path(CHECKLIST_CACHE_FILE)

                def _dump_chk_cache(tmp_p: Path):
                    with open(tmp_p, "wb") as f:
                        pickle.dump({"mtime": (mtime, ov_mtime_ns), "data": result_tuple}, f, protocol=pickle.HIGHEST_PROTOCOL)
                atomic_write_bytes(chk_cache_write, _dump_chk_cache)
            except Exception:
                pass

        return result_tuple


def lookup_card_details(
    master_df: pd.DataFrame,
    set_name: str,
    card_number: str,
    subset_name: Optional[str] = None,
    player_hint: Optional[str] = None,
) -> dict:
    """Looks up a card in Master_Checklist.csv by (Set, Card Number, optional Subset, optional Player hint)."""
    clean_cnum = str(card_number or "").strip().lstrip("#")
    default_out = {
        "card_number": clean_cnum,
        "player": player_hint.strip() if player_hint and player_hint.strip() else "Unknown Player",
        "team": "",
        "print_run": "",
        "attributes": "",
        "available_subsets": ["Base"],
    }
    clean_set = normalize_set_name(set_name)
    if master_df is None or master_df.empty or not clean_set or not clean_cnum:
        return default_out

    set_slice = master_df[master_df["Set"] == clean_set]
    if set_slice.empty and "Set" in master_df.columns:
        set_slice = master_df[master_df["Set"].map(normalize_set_name) == clean_set]
    if set_slice.empty and "Set" in master_df.columns:
        clean_set_cf = clean_set.casefold()
        set_slice = master_df[master_df["Set"].map(lambda v: normalize_set_name(v).casefold() == clean_set_cf)]
    if set_slice.empty:
        return default_out

    exact_cnum = set_slice[set_slice["Card Number"].str.lower() == clean_cnum.lower()]
    if exact_cnum.empty:
        n_cnum = norm(clean_cnum)
        exact_cnum = set_slice[set_slice["Card Number"].map(norm) == n_cnum]

    if exact_cnum.empty:
        return default_out

    if player_hint and player_hint.strip() and player_hint.strip() != "Unknown Player":
        n_plr = norm(player_hint)
        plr_filtered = exact_cnum[
            exact_cnum["Player"].map(norm).apply(lambda p: n_plr in p or p in n_plr)
        ]
        if not plr_filtered.empty:
            exact_cnum = plr_filtered

    avail_subsets = list(dict.fromkeys(exact_cnum["Subset"].dropna().tolist()))
    if not avail_subsets:
        avail_subsets = ["Base"]

    chosen_row = exact_cnum.iloc[0]
    if subset_name:
        sub_clean = subset_name.strip().lower()
        sub_matches = exact_cnum[exact_cnum["Subset"].str.lower() == sub_clean]
        if sub_matches.empty:
            target_canon = canonical_subset_key(subset_name, set_name)
            sub_matches = exact_cnum[
                exact_cnum["Subset"].apply(lambda s: canonical_subset_key(s, set_name) == target_canon)
            ]
        if not sub_matches.empty:
            chosen_row = sub_matches.iloc[0]

    raw_plr = str(chosen_row.get("Player", "Unknown Player")).strip() or "Unknown Player"
    raw_tm = str(chosen_row.get("Team", "")).strip()
    if (
        raw_plr.upper() in ("CHECKLIST", "CHECKLIST TEAM CARD", "TEAM CHECKLIST", "TEAM CARD")
        or raw_plr.upper().startswith("CHECKLIST TEAM CARD")
    ) and raw_tm and raw_tm.upper() not in ("NO TEAM", "UNKNOWN"):
        raw_plr = raw_tm.split("/")[0].strip()

    raw_sub_chosen = str(chosen_row.get("Subset", subset_name or "Base")).strip() or "Base"
    fam_chosen = str(chosen_row.get("Subset_Family", "")).strip()
    tier_raw = str(chosen_row.get("Subset_Tier", "")).strip()
    if fam_chosen and tier_raw in {"0", "1", "2", "3", "4"}:
        tier_chosen = int(tier_raw)
    else:
        base_cnums = set(
            set_slice.loc[
                set_slice["Subset"].astype(str).str.strip().str.upper().isin({"", "BASE", "BASE SET"}),
                "Card Number",
            ].astype(str).map(lambda x: norm(x.lstrip("#"))).tolist()
        )
        raw_subs_u = [
            str(s).strip()
            for s in set_slice["Subset"].dropna().unique().tolist()
            if str(s).strip() and canonical_subset_key(str(s), clean_set) != "BASE"
        ]
        # Keep shortest non-child roots so `<Insert> <Parallel>` resolves to `<Insert>`
        known_ins: list[str] = []
        for s_cand in sorted(raw_subs_u, key=len):
            s_low = s_cand.lower()
            if not any(
                s_low.startswith(r.lower() + " ") or s_low.startswith(r.lower() + "-") or s_low.startswith(r.lower() + ":")
                for r in known_ins
            ):
                known_ins.append(s_cand)
        tax_info = classify_subset_taxonomy(
            raw_sub_chosen,
            set_name=clean_set,
            print_run=chosen_row.get("Print Run", ""),
            card_numbers=[str(chosen_row.get("Card Number", clean_cnum))],
            base_card_numbers=base_cnums,
            known_insert_roots=set(known_ins),
        )
        fam_chosen = str(tax_info["subset_family"])
        tier_chosen = int(tax_info["subset_tier"])

    return {
        "card_number": str(chosen_row.get("Card Number", clean_cnum)).strip().lstrip("#"),
        "player": raw_plr,
        "team": raw_tm,
        "print_run": format_print_run(chosen_row.get("Print Run", "")),
        "attributes": str(chosen_row.get("Attributes", "")).strip(),
        "available_subsets": avail_subsets,
        "subset_family": fam_chosen,
        "subset_tier": tier_chosen,
    }


def _bool_str(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    try:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return False
    except Exception:
        pass
    return str(val or "").strip().lower() in ("true", "1", "yes", "y")


INVENTORY_BOOLEAN_COLUMNS: frozenset[str] = frozenset(
    {
        "is_auto",
        "is_relic",
        "is_rookie",
        "manual_attr_override",
        "needs_revalue",
        "manual_override",
        "is_graded",
        "is_rip_card",
        "slab_verified",
        "skip_label",
        "label_printed",
        "auto_revalue",
    }
)


def _normalize_field_for_diff(col: str, val: Any) -> Any:
    """
    Canonical field normalizer for inventory diffing and merge comparisons.
    Treats None, "", "false", "0", "no", "nan", "<NA>", and False identically as False
    for boolean columns, and strips/normalizes text/Set/Card Number/Print Run columns.
    """
    col_s = str(col or "").strip()
    col_low = col_s.lower()
    is_na = False
    try:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            is_na = True
    except Exception:
        is_na = False

    if col_low in INVENTORY_BOOLEAN_COLUMNS:
        if is_na:
            return False
        if isinstance(val, bool):
            return val
        s_low = str(val).strip().lower()
        if s_low in ("", "false", "0", "no", "n", "nan", "<na>", "none"):
            return False
        if s_low in ("true", "1", "yes", "y"):
            return True
        return False

    if is_na:
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "<na>", "none"):
        return ""
    if col_low in ("card number", "card_number"):
        return s.lstrip("#")
    if col_low == "set":
        return normalize_set_name(s) if s else ""
    if col_low in ("print run", "print_run"):
        return format_print_run(s)
    return s


def derive_canonical_attributes_from_checklist_row(
    row_dict: Mapping[str, Any],
    set_name: str = "",
) -> dict[str, Any]:
    """Derives canonical Is_Auto, Auto_Type, Is_Relic, Relic_Type, Is_Rookie, Print_Run, Player, Team, Attributes strictly from a checklist row."""
    sub_s = str(row_dict.get("Subset") or row_dict.get("Subset_Parallel") or "Base").strip() or "Base"
    attr_raw = str(row_dict.get("Attributes") or "").strip()
    pr_s = format_print_run(row_dict.get("Print Run") or row_dict.get("Print_Run") or "")
    plr_s = str(row_dict.get("Player") or "").strip()
    tm_s = str(row_dict.get("Team") or "").strip()

    attr_tokens = [t.strip() for t in re.split(r"[,;|]+", attr_raw) if t.strip()]
    attr_up = f" {' '.join(t.upper() for t in attr_tokens)} "
    sub_low = sub_s.lower()

    is_auto = bool(
        re.search(r"\b(?:AU|AUTO|AUTOGRAPH|AUTOGRAPHED)\b", attr_up)
        or re.search(r"\b(?:autograph|autographs|auto|signed|signatures|red\s+ink|blue\s+ink|green\s+ink|gold\s+ink)\b", sub_low)
    )
    auto_type = ""
    if is_auto:
        if "sticker" in sub_low or "sticker" in attr_raw.lower():
            auto_type = "Sticker"
        elif "red ink" in sub_low:
            auto_type = "Red Ink"
        elif "on-card" in sub_low or "on card" in sub_low or "real one" in sub_low:
            auto_type = "On-Card"
        else:
            auto_type = "Autograph"

    is_relic = bool(
        re.search(r"\b(?:MEM|REL|RELIC|PATCH|JSY|JERSEY|BAT)\b", attr_up)
        or re.search(r"\b(?:relic|relics|patch|patches|jersey|bat|memorabilia|swatch|material|threads|game\s*used)\b", sub_low)
    )
    relic_type = ""
    if is_relic:
        if "patch" in sub_low or "patch" in attr_raw.lower():
            relic_type = "Patch"
        elif "bat" in sub_low:
            relic_type = "Bat"
        elif "jersey" in sub_low:
            relic_type = "Jersey"
        else:
            relic_type = "Relic"

    is_rookie = bool(
        re.search(r"\b(?:RC|ROOKIE)\b", attr_up)
        or "rookie" in sub_low
        or _bool_str(row_dict.get("Is_Rookie"))
    )

    # Ensure canonical attribute tags reflect truth without stale tags
    clean_tokens: list[str] = []
    seen_tok: set[str] = set()
    for t in attr_tokens:
        tu = t.upper()
        if tu in ("AU", "AUTO", "AUTOGRAPH") and not is_auto:
            continue
        if tu in ("MEM", "REL", "RELIC", "PATCH") and not is_relic:
            continue
        if tu == "SN" and not pr_s:
            continue
        if tu not in seen_tok:
            seen_tok.add(tu)
            clean_tokens.append(t)
    if is_rookie and "RC" not in seen_tok:
        seen_tok.add("RC")
        clean_tokens.append("RC")
    if is_auto and not ({"AU", "AUTO", "AUTOGRAPH"} & seen_tok):
        seen_tok.add("AU")
        clean_tokens.append("AU")
    if is_relic and not ({"MEM", "REL", "RELIC", "PATCH"} & seen_tok):
        seen_tok.add("MEM")
        clean_tokens.append("MEM")
    if pr_s and "SN" not in seen_tok:
        seen_tok.add("SN")
        clean_tokens.append("SN")

    return {
        "Is_Auto": is_auto,
        "Auto_Type": auto_type,
        "Is_Relic": is_relic,
        "Relic_Type": relic_type,
        "Is_Rookie": is_rookie,
        "Print_Run": pr_s,
        "Player": plr_s,
        "Team": tm_s,
        "Attributes": ", ".join(clean_tokens),
    }


def _load_set_checklist_df_for_attrs(set_name: str, checklist_df: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return pd.DataFrame()
    if checklist_df is not None and not checklist_df.empty:
        df_src = checklist_df
        set_slice = df_src[df_src["Set"].map(normalize_set_name) == clean_set] if "Set" in df_src.columns else df_src
        if set_slice.empty and "Set" in df_src.columns:
            cf = clean_set.casefold()
            set_slice = df_src[df_src["Set"].map(lambda v: normalize_set_name(v).casefold() == cf)]
        return set_slice

    # Try Set_Checklists/<set>.csv first (sandbox-aware), then Master_Checklist.csv
    try:
        from Core.config import SET_CHECKLISTS_DIR, resolve_sandbox_read_path, sanitize_filename_part

        chk_dir = resolve_sandbox_read_path(SET_CHECKLISTS_DIR)
        if Path(chk_dir).is_dir():
            cand_p = Path(chk_dir) / f"{sanitize_filename_part(clean_set)}.csv"
            if cand_p.is_file():
                df_s = pd.read_csv(cand_p, dtype=str, keep_default_na=False)
                if not df_s.empty:
                    if "Set" not in df_s.columns:
                        df_s["Set"] = clean_set
                    return df_s
    except Exception:
        pass

    try:
        master_df, _, _, _ = load_master_checklist(getattr(_cfg, "CHECKLIST_PATH", CHECKLIST_PATH))
        if master_df is not None and not master_df.empty and "Set" in master_df.columns:
            set_slice = master_df[master_df["Set"].map(normalize_set_name) == clean_set]
            if set_slice.empty:
                cf = clean_set.casefold()
                set_slice = master_df[master_df["Set"].map(lambda v: normalize_set_name(v).casefold() == cf)]
            return set_slice
    except Exception:
        pass
    return pd.DataFrame()


_CARD_NUM_VAR_SUFFIX_RE = re.compile(r"^(.+?\d)[a-z]$")


def base_card_number_key(card_num: Any) -> str:
    """
    Canonical lowercase base stem for variation-suffixed card numbers:
      - `90AS-8a` -> `90as8`
      - `90AS-8b` -> `90as8`
      - `90AS-8`  -> `90as8`
      - `T90`     -> `t90`
      - `90AS-80` -> `90as80`
    """
    cn_n = norm(str(card_num or "").strip().lstrip("#")).lower()
    if not cn_n:
        return ""
    m = _CARD_NUM_VAR_SUFFIX_RE.match(cn_n)
    return m.group(1) if m else cn_n


def expand_card_number_variants(card_num: Any) -> tuple[str, ...]:
    """Returns deduplicated lowercase `(exact_norm, base_stem)` keys (exact first)."""
    cn_n = norm(str(card_num or "").strip().lstrip("#")).lower()
    if not cn_n:
        return ()
    stem = base_card_number_key(cn_n)
    if stem and stem != cn_n:
        return (cn_n, stem)
    return (cn_n,)


def resolve_checklist_attributes(
    set_name: str,
    card_number: str,
    subset_parallel: str = "",
    *,
    checklist_df: Optional[pd.DataFrame] = None,
) -> dict[str, Any]:
    """
    Card-Number-First Checklist Attribute Resolver:
    Anchors on `(Set, Card_Number)` first (including letter-suffixed variation siblings such as
    `90AS-8` <-> `90AS-8a`/`90AS-8b` with exact matches at highest priority), validates whether
    `subset_parallel` exists for that `Card_Number`, and derives canonical attributes strictly
    from the matched checklist row.
    """
    clean_set = normalize_set_name(set_name)
    clean_cnum = str(card_number or "").strip().lstrip("#")
    req_sub = str(subset_parallel or "").strip()

    empty_out = {
        "found": False,
        "set_name": clean_set,
        "card_number": clean_cnum,
        "subset_parallel": req_sub or "Base",
        "requested_subset_valid": True,
        "subset_corrected": False,
        "available_subsets": [],
        "Is_Auto": False,
        "Auto_Type": "",
        "Is_Relic": False,
        "Relic_Type": "",
        "Is_Rookie": False,
        "Print_Run": "",
        "Player": "",
        "Team": "",
        "Attributes": "",
    }
    if not clean_set or not clean_cnum:
        return empty_out

    set_slice = _load_set_checklist_df_for_attrs(clean_set, checklist_df=checklist_df)
    if set_slice is None or set_slice.empty or "Card Number" not in set_slice.columns:
        return empty_out

    cnum_series = set_slice["Card Number"].fillna("").astype(str).str.strip().str.lstrip("#")
    exact_cnum = set_slice[cnum_series.str.lower() == clean_cnum.lower()]
    if exact_cnum.empty:
        n_cnum = norm(clean_cnum)
        exact_cnum = set_slice[cnum_series.map(norm) == n_cnum]

    # Include variation-stem siblings (e.g. 90AS-8 <-> 90AS-8a / 90AS-8b), keeping exact rows first
    base_key = base_card_number_key(clean_cnum)
    if base_key:
        var_siblings = set_slice[cnum_series.map(base_card_number_key) == base_key]
        if not var_siblings.empty:
            if exact_cnum.empty:
                exact_cnum = var_siblings
            else:
                extra_siblings = var_siblings[~var_siblings.index.isin(exact_cnum.index)]
                if not extra_siblings.empty:
                    exact_cnum = pd.concat([exact_cnum, extra_siblings])

    if exact_cnum.empty:
        return empty_out

    avail_subsets = list(dict.fromkeys(
        str(s or "").strip() or "Base" for s in exact_cnum.get("Subset", pd.Series(dtype=str)).tolist()
    ))
    if not avail_subsets:
        avail_subsets = ["Base"]

    chosen_row = None
    req_valid = False
    if req_sub:
        req_low = req_sub.lower()
        sub_col = exact_cnum["Subset"].fillna("").astype(str).str.strip()
        m_exact = exact_cnum[sub_col.str.lower() == req_low]
        if not m_exact.empty:
            chosen_row = m_exact.iloc[0]
            req_valid = True
        else:
            req_canon = canonical_subset_key(req_sub, clean_set)
            m_canon = exact_cnum[sub_col.map(lambda s: canonical_subset_key(s, clean_set) == req_canon)]
            if not m_canon.empty:
                chosen_row = m_canon.iloc[0]
                req_valid = True

    if chosen_row is None:
        # Card-number-first fallback: prefer unnumbered root subset for this Card_Number
        unnumbered = exact_cnum[exact_cnum.get("Print Run", pd.Series("", index=exact_cnum.index)).map(format_print_run) == ""]
        pool = unnumbered if not unnumbered.empty else exact_cnum
        # Prefer Base if present, else shortest subset name
        base_rows = pool[pool["Subset"].fillna("").astype(str).str.strip().str.lower().isin(["", "base", "base set"])]
        if not base_rows.empty:
            chosen_row = base_rows.iloc[0]
        else:
            pool_sorted = pool.assign(_slen=pool["Subset"].fillna("").astype(str).str.len()).sort_values("_slen")
            chosen_row = pool_sorted.iloc[0]
        req_valid = not bool(req_sub)

    chosen_dict = chosen_row.to_dict()
    resolved_sub = str(chosen_dict.get("Subset") or "Base").strip() or "Base"
    derived = derive_canonical_attributes_from_checklist_row(chosen_dict, set_name=clean_set)
    return {
        "found": True,
        "set_name": clean_set,
        "card_number": str(chosen_dict.get("Card Number") or clean_cnum).strip().lstrip("#"),
        "subset_parallel": resolved_sub,
        "requested_subset_valid": bool(req_valid),
        "subset_corrected": bool(req_sub and not req_valid),
        "available_subsets": avail_subsets,
        **derived,
    }


def detect_checklist_attribute_deviations(
    row_dict: Mapping[str, Any],
    checklist_attrs: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Returns conflicting attribute fields between `row_dict` and `checklist_attrs`."""
    if not checklist_attrs or not checklist_attrs.get("found"):
        return []
    deviations: list[dict[str, Any]] = []

    chk_auto = bool(checklist_attrs.get("Is_Auto", False))
    row_auto = _bool_str(row_dict.get("Is_Auto"))
    if row_auto != chk_auto:
        deviations.append({"field": "Is_Auto", "checklist_value": chk_auto, "manual_value": row_auto})

    chk_atype = str(checklist_attrs.get("Auto_Type") or "").strip()
    row_atype = str(row_dict.get("Auto_Type") or "").strip()
    if row_auto and chk_auto and row_atype and chk_atype and row_atype.lower() != chk_atype.lower():
        deviations.append({"field": "Auto_Type", "checklist_value": chk_atype, "manual_value": row_atype})

    chk_relic = bool(checklist_attrs.get("Is_Relic", False))
    row_relic = _bool_str(row_dict.get("Is_Relic"))
    if row_relic != chk_relic:
        deviations.append({"field": "Is_Relic", "checklist_value": chk_relic, "manual_value": row_relic})

    chk_pr = format_print_run(checklist_attrs.get("Print_Run") or "")
    row_pr = format_print_run(row_dict.get("Print Run") or row_dict.get("Print_Run") or "")
    if row_pr != chk_pr:
        deviations.append({"field": "Print_Run", "checklist_value": chk_pr, "manual_value": row_pr})

    chk_rc = bool(checklist_attrs.get("Is_Rookie", False))
    row_rc = _bool_str(row_dict.get("Is_Rookie"))
    if row_rc != chk_rc:
        deviations.append({"field": "Is_Rookie", "checklist_value": chk_rc, "manual_value": row_rc})

    return deviations


def sync_card_attributes_with_checklist(
    row_dict: Mapping[str, Any],
    prev_row: Optional[Mapping[str, Any]] = None,
    *,
    checklist_df: Optional[pd.DataFrame] = None,
    confirm_deviation: bool = False,
    manual_subset_override: bool = False,
    override_note: str = "",
) -> dict[str, Any]:
    """
    Synchronizes a card row's attributes with checklist truth:
    - When `Set`, `Card Number`, or `Subset` changes (unless `confirm_deviation=True`):
      * If the requested `Subset` matches a checklist row (including variation-stem siblings),
        automatically syncs `Is_Auto`, `Auto_Type`, `Is_Relic`, `Relic_Type`, `Is_Rookie`,
        `Print Run`, `Attributes`, and clears `Manual_Attr_Override`.
      * NEVER silently overwrites a user-chosen/custom `Subset` with an unrelated checklist
        parallel (e.g. snapping `'Base'` to `'...All Stars Pink'`). Instead preserves the
        user's `Subset` verbatim and returns a non-blocking `subset_warning`.
    - When attribute fields contradict checklist truth without `confirm_deviation`,
      returns `requires_deviation_confirm=True` with `deviations`.
    """
    out = dict(row_dict)
    set_s = normalize_set_name(out.get("Set") or "")
    cnum_s = str(out.get("Card Number") or out.get("Card_Number") or "").strip().lstrip("#")
    sub_s = str(out.get("Subset") or out.get("Subset_Parallel") or "Base").strip() or "Base"

    id_changed = False
    if prev_row is not None:
        prev_set = normalize_set_name(prev_row.get("Set") or "")
        prev_cnum = str(prev_row.get("Card Number") or prev_row.get("Card_Number") or "").strip().lstrip("#")
        prev_sub = str(prev_row.get("Subset") or prev_row.get("Subset_Parallel") or "Base").strip() or "Base"
        id_changed = (set_s != prev_set) or (cnum_s.lower() != prev_cnum.lower()) or (sub_s.lower() != prev_sub.lower())

    chk = resolve_checklist_attributes(set_s, cnum_s, sub_s, checklist_df=checklist_df)
    if not chk.get("found"):
        return {"row": out, "checklist_attrs": chk, "deviations": [], "requires_deviation_confirm": False}

    # NEVER silently overwrite a user-selected or custom Subset that is absent from this card number's checklist rows
    if chk.get("subset_corrected"):
        warn_msg = (
            f"Subset '{sub_s}' not found in checklist for #{cnum_s} — "
            "saved as custom/manual override"
        )
        out["Subset"] = sub_s
        if "Subset_Parallel" in out:
            out["Subset_Parallel"] = sub_s
        if id_changed or manual_subset_override or confirm_deviation:
            return {
                "row": out,
                "checklist_attrs": chk,
                "deviations": [],
                "requires_deviation_confirm": False,
                "synced_from_checklist": False,
                "subset_warning": warn_msg,
            }

    if id_changed and not confirm_deviation:
        out["Is_Auto"] = "True" if chk["Is_Auto"] else "False"
        out["Auto_Type"] = chk["Auto_Type"]
        out["Is_Relic"] = "True" if chk["Is_Relic"] else "False"
        out["Relic_Type"] = chk["Relic_Type"]
        out["Is_Rookie"] = "True" if chk["Is_Rookie"] else "False"
        out["Print Run"] = chk["Print_Run"]
        if "Print_Run" in out:
            out["Print_Run"] = chk["Print_Run"]
        out["Attributes"] = chk["Attributes"]
        if chk.get("Player") and (not str(out.get("Player") or "").strip() or (prev_row and cnum_s.lower() != str(prev_row.get("Card Number") or prev_row.get("Card_Number") or "").strip().lstrip("#").lower())):
            out["Player"] = chk["Player"]
        if chk.get("Team") and (not str(out.get("Team") or "").strip() or (prev_row and cnum_s.lower() != str(prev_row.get("Card Number") or prev_row.get("Card_Number") or "").strip().lstrip("#").lower())):
            out["Team"] = chk["Team"]
        out["Manual_Attr_Override"] = "False"
        out["Manual_Attr_Override_Fields"] = ""
        out["Manual_Attr_Override_Note"] = ""
        return {"row": out, "checklist_attrs": chk, "deviations": [], "requires_deviation_confirm": False, "synced_from_checklist": True}

    deviations = detect_checklist_attribute_deviations(out, chk)
    if deviations:
        if confirm_deviation or _bool_str(out.get("Manual_Attr_Override")):
            out["Manual_Attr_Override"] = "True"
            out["Manual_Attr_Override_Fields"] = ",".join(d["field"] for d in deviations)
            if override_note:
                out["Manual_Attr_Override_Note"] = str(override_note).strip()
            return {"row": out, "checklist_attrs": chk, "deviations": deviations, "requires_deviation_confirm": False}
        return {"row": out, "checklist_attrs": chk, "deviations": deviations, "requires_deviation_confirm": True}

    return {"row": out, "checklist_attrs": chk, "deviations": [], "requires_deviation_confirm": False}


def _build_set_checklist_attr_index(set_name: str, set_df: Optional[pd.DataFrame]) -> Optional[dict[str, Any]]:
    """Builds an O(1) lookup index for a single set's checklist DataFrame."""
    if set_df is None or set_df.empty or "Card Number" not in set_df.columns:
        return None
    clean_set = normalize_set_name(set_name)
    by_cnum_lower: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_cnum_norm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_cnum_base: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_cnum_sub_exact: dict[tuple[str, str], dict[str, Any]] = {}
    by_cnum_sub_canon: dict[tuple[str, str], dict[str, Any]] = {}
    by_cnum_sub_stripped: dict[tuple[str, str], dict[str, Any]] = {}
    derived_cache: dict[int, dict[str, Any]] = {}

    for rec in set_df.to_dict(orient="records"):
        cnum_raw = str(rec.get("Card Number") or "").strip().lstrip("#")
        if not cnum_raw:
            continue
        sub_raw = str(rec.get("Subset") or rec.get("Subset_Parallel") or "Base").strip() or "Base"
        c_low = cnum_raw.lower()
        c_n = norm(cnum_raw)
        c_base = base_card_number_key(cnum_raw)
        sub_low = sub_raw.lower()
        sub_canon = canonical_subset_key(sub_raw, clean_set)
        sub_stripped = series_stripped_subset_key(sub_raw, clean_set)
        rec_copy = dict(rec)
        rec_copy["_sub_resolved"] = sub_raw
        rec_copy["_sub_canon"] = sub_canon
        rec_copy["_sub_stripped"] = sub_stripped
        rec_copy["_pr_fmt"] = format_print_run(rec.get("Print Run") or rec.get("Print_Run") or "")
        by_cnum_lower[c_low].append(rec_copy)
        if c_n:
            by_cnum_norm[c_n].append(rec_copy)
        if c_base:
            by_cnum_base[c_base].append(rec_copy)
        sk_ex = (c_low, sub_low)
        if sk_ex not in by_cnum_sub_exact:
            by_cnum_sub_exact[sk_ex] = rec_copy
        if c_n and (c_n, sub_low) not in by_cnum_sub_exact:
            by_cnum_sub_exact[(c_n, sub_low)] = rec_copy
        sk_cn = (c_low, sub_canon)
        if sk_cn not in by_cnum_sub_canon:
            by_cnum_sub_canon[sk_cn] = rec_copy
        if c_n and (c_n, sub_canon) not in by_cnum_sub_canon:
            by_cnum_sub_canon[(c_n, sub_canon)] = rec_copy
        if sub_stripped:
            sk_st = (c_low, sub_stripped)
            if sk_st not in by_cnum_sub_stripped:
                by_cnum_sub_stripped[sk_st] = rec_copy
            if c_n and (c_n, sub_stripped) not in by_cnum_sub_stripped:
                by_cnum_sub_stripped[(c_n, sub_stripped)] = rec_copy

    return {
        "set_name": clean_set,
        "by_cnum_lower": by_cnum_lower,
        "by_cnum_norm": by_cnum_norm,
        "by_cnum_base": by_cnum_base,
        "by_cnum_sub_exact": by_cnum_sub_exact,
        "by_cnum_sub_canon": by_cnum_sub_canon,
        "by_cnum_sub_stripped": by_cnum_sub_stripped,
        "derived_cache": derived_cache,
    }


def _resolve_from_set_index(
    idx_obj: Optional[dict[str, Any]],
    card_number: str,
    subset_parallel: str = "",
) -> dict[str, Any]:
    clean_cnum = str(card_number or "").strip().lstrip("#")
    req_sub = str(subset_parallel or "").strip()
    if idx_obj is None or not clean_cnum:
        return {"found": False}
    c_low = clean_cnum.lower()
    exact_matches = list(idx_obj["by_cnum_lower"].get(c_low) or [])
    if not exact_matches:
        exact_matches = list(idx_obj["by_cnum_norm"].get(norm(clean_cnum)) or [])
    c_base = base_card_number_key(clean_cnum)
    base_matches = list((idx_obj.get("by_cnum_base") or {}).get(c_base) or []) if c_base else []
    if not exact_matches:
        matches = base_matches
    elif base_matches:
        seen_ids = {id(m) for m in exact_matches}
        matches = exact_matches + [m for m in base_matches if id(m) not in seen_ids]
    else:
        matches = exact_matches
    if not matches:
        return {"found": False}

    chosen = None
    req_valid = False
    if req_sub:
        req_low = req_sub.lower()
        c_n = norm(clean_cnum)
        req_canon = canonical_subset_key(req_sub, idx_obj["set_name"])
        req_stripped = series_stripped_subset_key(req_sub, idx_obj["set_name"])
        chosen = idx_obj["by_cnum_sub_exact"].get((c_low, req_low)) or (
            idx_obj["by_cnum_sub_exact"].get((c_n, req_low)) if c_n else None
        )
        if chosen is not None:
            req_valid = True
        else:
            chosen = idx_obj["by_cnum_sub_canon"].get((c_low, req_canon)) or (
                idx_obj["by_cnum_sub_canon"].get((c_n, req_canon)) if c_n else None
            )
            if chosen is not None:
                req_valid = True
            else:
                stripped_map = idx_obj.get("by_cnum_sub_stripped") or {}
                if req_stripped:
                    chosen = stripped_map.get((c_low, req_stripped)) or (
                        stripped_map.get((c_n, req_stripped)) if c_n else None
                    )
                if chosen is not None:
                    req_valid = True
                else:
                    for cand in matches:
                        if cand["_sub_resolved"].lower() == req_low:
                            chosen = cand
                            req_valid = True
                            break
                        c_canon = cand.get("_sub_canon") or canonical_subset_key(cand["_sub_resolved"], idx_obj["set_name"])
                        if c_canon == req_canon:
                            chosen = cand
                            req_valid = True
                            break
                    if chosen is None and req_stripped:
                        for cand in matches:
                            c_stripped = cand.get("_sub_stripped") or series_stripped_subset_key(cand["_sub_resolved"], idx_obj["set_name"])
                            if c_stripped == req_stripped:
                                chosen = cand
                                req_valid = True
                                break

    if chosen is None:
        unnumbered = [m for m in matches if not m.get("_pr_fmt")]
        pool = unnumbered if unnumbered else matches
        base_rows = [m for m in pool if m["_sub_resolved"].lower() in ("", "base", "base set")]
        chosen = base_rows[0] if base_rows else min(pool, key=lambda m: len(m["_sub_resolved"]))
        req_valid = not bool(req_sub)

    cid = id(chosen)
    derived = idx_obj["derived_cache"].get(cid)
    if derived is None:
        derived = derive_canonical_attributes_from_checklist_row(chosen, set_name=idx_obj["set_name"])
        idx_obj["derived_cache"][cid] = derived

    return {
        "found": True,
        "set_name": idx_obj["set_name"],
        "card_number": str(chosen.get("Card Number") or clean_cnum).strip().lstrip("#"),
        "subset_parallel": chosen["_sub_resolved"],
        "requested_subset_valid": bool(req_valid),
        "subset_corrected": bool(req_sub and not req_valid),
        **derived,
    }


_MISMATCH_FIELD_CATEGORIES: dict[str, str] = {
    "Is_Auto": "Auto",
    "Auto_Type": "Auto",
    "Print Run": "Print Run / Serial",
    "Is_Relic": "Relic",
    "Relic_Type": "Relic",
    "Is_Rookie": "Rookie",
    "Subset": "Subset",
    "Player": "Player/Team",
    "Team": "Player/Team",
    "Attributes": "Attributes",
}


def _load_set_checklist_df_via_sqlite_or_csv(set_name: str, checklist_df: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    if checklist_df is not None and not checklist_df.empty:
        return _load_set_checklist_df_for_attrs(set_name, checklist_df=checklist_df)
    try:
        from Core.catalog_db import query_checklist_rows_for_card_catalog

        sq_rows = query_checklist_rows_for_card_catalog(set_name, card_number="", limit=None)
        if sq_rows:
            return pd.DataFrame(sq_rows)
    except Exception:
        pass
    return _load_set_checklist_df_for_attrs(set_name, checklist_df=None)


def audit_inventory_attributes_against_checklist(
    inventory_df: Optional[pd.DataFrame] = None,
    *,
    checklist_df: Optional[pd.DataFrame] = None,
    skus: Optional[Sequence[str]] = None,
    set_names: Optional[Sequence[str]] = None,
    subset_filter: str = "",
    search_query: str = "",
    mismatch_types: Optional[Sequence[str]] = None,
    apply_fixes: bool = False,
    db_path: Optional[Path | str] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """
    O(1)-indexed scan of non-Sold, non-Manual_Attr_Override inventory SKUs against
    set checklists using `(Set, Card_Number, Subset)`. Supports pre-run filters,
    verbose per-set `progress_cb`, cooperative `cancel_event`, and `apply_fixes`.
    """
    from datetime import datetime, timezone

    df_in = inventory_df.copy() if inventory_df is not None else load_inventory_df()
    gen_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if df_in is None or df_in.empty:
        return {
            "ok": True,
            "success": True,
            "scanned": 0,
            "sets_scanned": 0,
            "mismatches": [],
            "mismatch_count": 0,
            "fixed_count": 0,
            "fixed_skus": [],
            "skipped_overridden": 0,
            "skipped_confirmed": 0,
            "cancelled": False,
            "generated_at_utc": gen_utc,
        }

    sku_filter = {str(s).strip().upper() for s in (skus or ()) if str(s or "").strip()}
    target_set_keys = {
        canonical_set_key(str(s).strip())
        for s in (set_names or ())
        if str(s or "").strip() and str(s).strip().lower() not in ("all", "all sets")
    }
    sub_filter_low = str(subset_filter or "").strip().lower()
    if sub_filter_low in ("all", "all subsets"):
        sub_filter_low = ""
    search_low = str(search_query or "").strip().lower()
    want_types = {str(t).strip().lower() for t in (mismatch_types or ()) if str(t or "").strip() and str(t).strip().lower() != "all"}
    want_types_norm = set(want_types)
    if "unmatched_parallel" in want_types_norm:
        want_types_norm.add("unmatched parallel")
    if "unmatched parallel" in want_types_norm:
        want_types_norm.add("unmatched_parallel")

    mismatches: list[dict[str, Any]] = []
    skipped_overridden = 0
    skipped_confirmed = 0
    scanned = 0
    fixed_skus: list[str] = []
    invalidated_keys: set[str] = set()

    # Group eligible inventory indices by normalized Set name so each checklist is indexed once
    rows_by_set: dict[str, list[tuple[Any, dict[str, Any]]]] = defaultdict(list)
    for idx_r, row_rec in zip(df_in.index, df_in.to_dict(orient="records")):
        if str(row_rec.get("Status") or "").strip().lower() == "sold":
            continue
        sku_s = str(row_rec.get("SKU") or "").strip()
        if not sku_s:
            continue
        if sku_filter and sku_s.upper() not in sku_filter:
            continue
        set_s = normalize_set_name(row_rec.get("Set") or "")
        if target_set_keys and canonical_set_key(set_s) not in target_set_keys:
            continue
        sub_s = str(row_rec.get("Subset") or "Base").strip() or "Base"
        if sub_filter_low and sub_filter_low not in sub_s.lower():
            continue
        if search_low:
            blob = f"{sku_s} {set_s} {sub_s} {row_rec.get('Card Number', '')} {row_rec.get('Player', '')} {row_rec.get('Team', '')}".lower()
            if search_low not in blob:
                continue
        if _bool_str(row_rec.get("Manual_Attr_Override")):
            skipped_overridden += 1
            continue
        conf_at = str(row_rec.get("Audit_Confirmed_At") or row_rec.get("audit_confirmed_at") or "").strip()
        if conf_at:
            upd_at = str(
                row_rec.get("updated_at")
                or row_rec.get("Updated_At")
                or row_rec.get("_updated_at")
                or ""
            ).strip()
            is_newer_edit = False
            if upd_at:
                try:
                    dt_conf = datetime.fromisoformat(conf_at.replace("Z", "+00:00"))
                    dt_upd = datetime.fromisoformat(upd_at.replace("Z", "+00:00"))
                    is_newer_edit = dt_upd > dt_conf
                except Exception:
                    is_newer_edit = upd_at > conf_at
            if not is_newer_edit:
                skipped_confirmed += 1
                continue
        rows_by_set[set_s].append((idx_r, row_rec))

    total_sets = len(rows_by_set)
    sets_scanned = 0
    cancelled = False

    for set_idx, (set_s, set_rows) in enumerate(rows_by_set.items(), start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        sets_scanned += 1
        chk_source = _load_set_checklist_df_via_sqlite_or_csv(set_s, checklist_df=checklist_df)
        set_index = _build_set_checklist_attr_index(set_s, chk_source)
        set_scanned = 0
        set_mm_count = 0

        if set_index is None:
            if progress_cb is not None:
                try:
                    progress_cb(set_idx, total_sets, f"[Set {set_idx}/{total_sets}] {set_s} — no checklist found ({len(set_rows)} SKUs)")
                except Exception:
                    pass
            continue

        for row_pos, (idx_r, row_rec) in enumerate(set_rows, start=1):
            if cancel_event is not None and (row_pos % 250 == 0) and cancel_event.is_set():
                cancelled = True
                break
            sku_s = str(row_rec.get("SKU") or "").strip()
            cnum_s = str(row_rec.get("Card Number") or "").strip().lstrip("#")
            sub_s = str(row_rec.get("Subset") or "Base").strip() or "Base"
            scanned += 1
            set_scanned += 1

            chk = _resolve_from_set_index(set_index, cnum_s, sub_s)
            if not chk.get("found"):
                continue

            is_assigned_parallel = sub_s.strip().lower() not in ("", "base", "base set")
            if chk.get("subset_corrected"):
                # HARD RULE: NEVER propose reverting an assigned non-empty parallel/subset to Base
                # (or comparing its attributes against the wrong Base/unrelated row).
                if is_assigned_parallel:
                    if want_types_norm and not (want_types_norm & {"unmatched parallel", "unmatched_parallel"}):
                        continue
                    set_mm_count += 1
                    mismatches.append({
                        "sku": sku_s,
                        "set": set_s,
                        "card_number": cnum_s,
                        "subset": sub_s,
                        "player": str(row_rec.get("Player") or chk.get("Player") or ""),
                        "team": str(row_rec.get("Team") or chk.get("Team") or ""),
                        "mismatch_categories": ["Unmatched Parallel"],
                        "unmatched_parallel": True,
                        "informational": True,
                        "exclude_from_bulk_apply": True,
                        "diffs": {},
                        "reason": f"Assigned parallel '{sub_s}' not found in checklist for #{cnum_s}",
                    })
                continue

            diffs: dict[str, dict[str, Any]] = {}
            cur_pr = format_print_run(row_rec.get("Print Run") or "")
            if cur_pr != chk["Print_Run"]:
                diffs["Print Run"] = {"current": cur_pr, "checklist": chk["Print_Run"]}
            cur_auto = _bool_str(row_rec.get("Is_Auto"))
            if cur_auto != bool(chk["Is_Auto"]):
                diffs["Is_Auto"] = {"current": cur_auto, "checklist": bool(chk["Is_Auto"])}
            cur_atype = str(row_rec.get("Auto_Type") or "").strip()
            if cur_atype != str(chk["Auto_Type"] or "").strip():
                diffs["Auto_Type"] = {"current": cur_atype, "checklist": str(chk["Auto_Type"] or "").strip()}
            cur_relic = _bool_str(row_rec.get("Is_Relic"))
            if cur_relic != bool(chk["Is_Relic"]):
                diffs["Is_Relic"] = {"current": cur_relic, "checklist": bool(chk["Is_Relic"])}
            cur_rtype = str(row_rec.get("Relic_Type") or "").strip()
            if cur_rtype != str(chk["Relic_Type"] or "").strip():
                diffs["Relic_Type"] = {"current": cur_rtype, "checklist": str(chk["Relic_Type"] or "").strip()}
            cur_rc = _bool_str(row_rec.get("Is_Rookie"))
            if cur_rc != bool(chk["Is_Rookie"]):
                diffs["Is_Rookie"] = {"current": cur_rc, "checklist": bool(chk["Is_Rookie"])}
            cur_attrs = str(row_rec.get("Attributes") or "").strip()
            if cur_attrs != str(chk["Attributes"] or "").strip():
                diffs["Attributes"] = {"current": cur_attrs, "checklist": str(chk["Attributes"] or "").strip()}

            if not diffs:
                continue

            categories = sorted({
                _MISMATCH_FIELD_CATEGORIES.get(k, k)
                for k in diffs.keys()
            })
            if want_types_norm:
                cat_lows = {c.lower() for c in categories} | {k.lower() for k in diffs.keys()}
                if not (want_types_norm & cat_lows):
                    continue

            set_mm_count += 1
            mismatches.append({
                "sku": sku_s,
                "set": set_s,
                "card_number": cnum_s,
                "subset": sub_s,
                "player": str(row_rec.get("Player") or chk.get("Player") or ""),
                "team": str(row_rec.get("Team") or chk.get("Team") or ""),
                "mismatch_categories": categories,
                "diffs": diffs,
            })

            if apply_fixes:
                try:
                    from Core.valuation_engine import build_stack_cache_key

                    old_sk = build_stack_cache_key(row_rec)
                    if old_sk:
                        invalidated_keys.add(old_sk)
                except Exception:
                    pass

                # HARD RULE: never mutate Subset during attribute audit apply_fixes
                df_in.at[idx_r, "Print Run"] = chk["Print_Run"]
                df_in.at[idx_r, "Is_Auto"] = "True" if chk["Is_Auto"] else "False"
                df_in.at[idx_r, "Auto_Type"] = chk["Auto_Type"]
                df_in.at[idx_r, "Is_Relic"] = "True" if chk["Is_Relic"] else "False"
                df_in.at[idx_r, "Relic_Type"] = chk["Relic_Type"]
                df_in.at[idx_r, "Is_Rookie"] = "True" if chk["Is_Rookie"] else "False"
                df_in.at[idx_r, "Attributes"] = chk["Attributes"]
                df_in.at[idx_r, "Needs_Revalue"] = "True"
                df_in.at[idx_r, "Needs_Revalue_Reason"] = f"Checklist attribute sync ({', '.join(diffs.keys())})"
                fixed_skus.append(sku_s)

                try:
                    from Core.valuation_engine import build_stack_cache_key

                    new_sk = build_stack_cache_key(df_in.loc[idx_r].to_dict())
                    if new_sk:
                        invalidated_keys.add(new_sk)
                except Exception:
                    pass

        if progress_cb is not None:
            try:
                progress_cb(
                    set_idx,
                    total_sets,
                    f"[Set {set_idx}/{total_sets}] {set_s} — {set_scanned} SKUs scanned | {set_mm_count} mismatch(es)",
                )
            except Exception:
                pass
        if cancelled:
            break

    if apply_fixes and fixed_skus and not cancelled:
        save_inventory_df(df_in)
        try:
            from Core.valuation_engine import invalidate_stack_cache_key

            for sk_inv in invalidated_keys:
                invalidate_stack_cache_key(sk_inv, db_path=db_path)
        except Exception:
            pass
        try:
            import cli as _cli_mod

            meta_updates = {
                sk_f: {
                    "Needs_Revalue": True,
                    "Needs_Revalue_Reason": "Checklist attribute sync",
                }
                for sk_f in fixed_skus
            }
            _cli_mod.upsert_inventory_valuation_meta(meta_updates)
        except Exception:
            pass

    return {
        "ok": True,
        "success": True,
        "scanned": scanned,
        "sets_scanned": sets_scanned,
        "skipped_overridden": skipped_overridden,
        "skipped_confirmed": skipped_confirmed,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "fixed_count": len(fixed_skus) if not cancelled else 0,
        "fixed_skus": fixed_skus if not cancelled else [],
        "cancelled": cancelled,
        "generated_at_utc": gen_utc,
    }


_REF_BRACKET_RE = re.compile(r"^(\[[^\]]+\]_)\[([^\]]+)\](_\[#.*)$")


def cleanup_redundant_set_prefixes_in_checklists(
    *,
    dry_run: bool = True,
    set_names: Optional[Sequence[str]] = None,
    subset_filter: str = "",
    search_query: str = "",
    selected_pairs: Optional[Sequence[dict[str, Any]]] = None,
    sync_inventory_and_refs: bool = True,
    set_checklists_dir: Optional[Path | str] = None,
    master_checklist_path: Optional[Path | str] = None,
    inventory_file: Optional[Path | str] = None,
    batches_dir: Optional[Path | str] = None,
    reference_templates_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """
    Scans `Set_Checklists/*.csv` (and `Master_Checklist.csv`) for redundant set-name
    prefixes in `Subset_Parallel`/`Subset` using `strip_redundant_set_prefix()`.
    In `dry_run=True` mode, returns per-(Set, Old_Subset -> New_Subset) diffs with
    affected checklist/inventory/batch/reference counts and collision skips.
    In `dry_run=False` mode, atomically updates Set_Checklists, rebuilds Master_Checklist,
    updates Inventory.csv (marking `Needs_Revalue=True` + invalidating stack cache),
    updates uncommitted batch manifests, safely renames non-colliding Reference_Library
    templates, and bumps reference cache generation.
    """
    def _emit(msg: str) -> None:
        if log_cb is not None:
            try:
                log_cb(msg)
            except Exception:
                pass

    is_custom_paths = any(
        p is not None
        for p in (set_checklists_dir, master_checklist_path, inventory_file, batches_dir, reference_templates_dir)
    )
    eff_chk_dir = Path(set_checklists_dir) if set_checklists_dir is not None else Path(SET_CHECKLISTS_DIR)
    eff_master_path = Path(master_checklist_path) if master_checklist_path is not None else Path(CHECKLIST_PATH)
    eff_inv_path = Path(inventory_file) if inventory_file is not None else Path(INVENTORY_FILE)
    eff_batches_dir = Path(batches_dir) if batches_dir is not None else Path(BATCHES_DIR)
    eff_ref_dir = Path(reference_templates_dir) if reference_templates_dir is not None else Path(REFERENCE_TEMPLATES_DIR)

    if not is_custom_paths:
        eff_chk_dir = _cfg.resolve_sandbox_write_path(eff_chk_dir)
        eff_master_path = _cfg.resolve_sandbox_write_path(eff_master_path)
        eff_inv_path = _cfg.resolve_sandbox_write_path(eff_inv_path)
        eff_batches_dir = _cfg.resolve_sandbox_write_path(eff_batches_dir)
        eff_ref_dir = _cfg.resolve_sandbox_write_path(eff_ref_dir)

    target_set_keys = {
        canonical_set_key(str(s).strip())
        for s in (set_names or ())
        if str(s or "").strip() and str(s).strip().lower() not in ("all", "all sets")
    }
    selected_pair_keys: Optional[set[tuple[str, str]]] = None
    if selected_pairs is not None:
        selected_pair_keys = {
            (canonical_set_key(str(p.get("set_name") or p.get("set") or "")), str(p.get("old_subset") or "").strip())
            for p in selected_pairs
            if isinstance(p, dict) and str(p.get("old_subset") or "").strip()
        }

    # Pre-index Inventory.csv rows by (canonical_set_key(Set), subset)
    inv_df = None
    inv_counts: dict[tuple[str, str], int] = defaultdict(int)
    if eff_inv_path.is_file():
        try:
            inv_df = pd.read_csv(eff_inv_path, dtype=str, keep_default_na=False)
            for _, ir in inv_df.iterrows():
                s_k = canonical_set_key(str(ir.get("Set") or ""))
                sub_v = str(ir.get("Subset") or ir.get("Subset_Parallel") or "").strip()
                if s_k and sub_v:
                    inv_counts[(s_k, sub_v)] += 1
        except Exception:
            inv_df = None

    # Pre-index uncommitted batches
    batch_files: list[tuple[Path, Path, pd.DataFrame]] = []
    batch_counts: dict[tuple[str, str], int] = defaultdict(int)
    if eff_batches_dir.is_dir():
        for b_dir in sorted(eff_batches_dir.iterdir()):
            if not b_dir.is_dir() or (b_dir / "_COMMITTED.lock").exists():
                continue
            man_p = b_dir / "Batch_Inventory_Manifest.csv"
            if not man_p.is_file():
                continue
            try:
                bdf = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                batch_files.append((b_dir, man_p, bdf))
                for _, br in bdf.iterrows():
                    s_k = canonical_set_key(str(br.get("Set") or ""))
                    sub_v = str(br.get("Subset_Parallel") or br.get("Subset") or "").strip()
                    if s_k and sub_v:
                        batch_counts[(s_k, sub_v)] += 1
            except Exception:
                continue

    # Pre-index Reference_Library/<Set>/ folders by canonical_set_key
    ref_set_dirs: dict[str, Path] = {}
    if eff_ref_dir.is_dir():
        for ent in sorted(eff_ref_dir.iterdir()):
            if not ent.is_dir() or ent.name.startswith(".") or ent.name.lower() in ("logs", "reports"):
                continue
            sk = canonical_set_key(ent.name.replace("_", " "))
            if sk and sk not in ref_set_dirs:
                ref_set_dirs[sk] = ent

    def _find_ref_rename_candidates(set_key: str, old_sub: str, new_sub: str) -> list[tuple[Path, Path]]:
        s_dir = ref_set_dirs.get(set_key)
        if s_dir is None or not s_dir.is_dir():
            return []
        old_san = sanitize_filename_part(old_sub)[:42].rstrip("_")
        new_san = sanitize_filename_part(new_sub)[:42].rstrip("_")
        if not old_san or not new_san or old_san == new_san:
            return []
        cands: list[tuple[Path, Path]] = []
        for f in sorted(s_dir.iterdir()):
            if not f.is_file():
                continue
            m = _REF_BRACKET_RE.match(f.name)
            if not m:
                continue
            if m.group(2) != old_san:
                continue
            dst = s_dir / f"{m.group(1)}[{new_san}]{m.group(3)}"
            if not dst.exists():
                cands.append((f, dst))
        return cands

    csv_files: list[Path] = []
    if eff_chk_dir.is_dir():
        csv_files = sorted(p for p in eff_chk_dir.glob("*.csv") if p.is_file())

    sets_scanned = 0
    diff_map: dict[tuple[str, str], dict[str, Any]] = {}
    total_collisions_skipped = 0
    modified_csv_frames: list[tuple[Path, pd.DataFrame]] = []
    all_set_frames_for_master: list[pd.DataFrame] = []
    affected_sets_list: list[str] = []
    seen_affected_sk: set[str] = set()

    _emit(f"Scanning {len(csv_files)} set checklist(s) for redundant subset prefixes (dry_run={dry_run})...")
    sub_filter_low = str(subset_filter or "").strip().lower()
    search_low = str(search_query or "").strip().lower()
    total_csvs = len(csv_files)
    cancelled = False

    for csv_idx, csv_p in enumerate(csv_files, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            _emit("⏹ Redundant subset scan cancelled by user.")
            break
        try:
            df = pd.read_csv(csv_p, dtype=str, keep_default_na=False)
        except Exception:
            continue
        if df.empty:
            all_set_frames_for_master.append(df)
            continue

        sub_col = "Subset_Parallel" if "Subset_Parallel" in df.columns else ("Subset" if "Subset" in df.columns else "")
        set_col = "Set" if "Set" in df.columns else ""
        cnum_col = "Card_Number" if "Card_Number" in df.columns else ("Card Number" if "Card Number" in df.columns else "")
        if not sub_col:
            all_set_frames_for_master.append(df)
            continue

        set_name_disp = ""
        if set_col:
            for v in df[set_col]:
                if str(v or "").strip():
                    set_name_disp = str(v).strip()
                    break
        if not set_name_disp:
            set_name_disp = csv_p.stem.replace("_", " ")

        sk = canonical_set_key(set_name_disp)
        if target_set_keys and sk not in target_set_keys:
            all_set_frames_for_master.append(df)
            continue

        sets_scanned += 1
        set_redundant_subsets: set[str] = set()

        # Build existing (norm(Card_Number), norm(Subset)) -> set of row indices for collision guard
        existing_by_cnum_sub: dict[tuple[str, str], list[int]] = defaultdict(list)
        for idx_r, row_r in df.iterrows():
            cn_n = norm(str(row_r.get(cnum_col) or "").lstrip("#")) if cnum_col else ""
            sb_n = norm(str(row_r.get(sub_col) or ""))
            existing_by_cnum_sub[(cn_n, sb_n)].append(idx_r)

        planned_targets: set[tuple[str, str]] = set()
        csv_dirty = False

        for idx_r, row_r in df.iterrows():
            row_set = str(row_r.get(set_col) or "").strip() or set_name_disp
            row_sk = canonical_set_key(row_set)
            old_sub = str(row_r.get(sub_col) or "").strip()
            if not old_sub:
                continue
            if sub_filter_low and sub_filter_low not in old_sub.lower():
                continue
            if search_low and search_low not in f"{row_set} {old_sub}".lower():
                continue
            new_sub = strip_redundant_set_prefix(row_set, old_sub)
            if not new_sub or new_sub == old_sub:
                continue
            if selected_pair_keys is not None and (row_sk, old_sub) not in selected_pair_keys:
                continue

            cn_n = norm(str(row_r.get(cnum_col) or "").lstrip("#")) if cnum_col else ""
            dest_key = (cn_n, norm(new_sub))
            existing_holders = existing_by_cnum_sub.get(dest_key) or []
            has_collision = any(h != idx_r for h in existing_holders) or (cn_n != "" and dest_key in planned_targets)

            dkey = (row_set, old_sub)
            if dkey not in diff_map:
                ref_cands = _find_ref_rename_candidates(row_sk, old_sub, new_sub)
                diff_map[dkey] = {
                    "set_name": row_set,
                    "set_key": row_sk,
                    "old_subset": old_sub,
                    "new_subset": new_sub,
                    "checklist_rows_affected": 0,
                    "inventory_skus_affected": int(inv_counts.get((row_sk, old_sub), 0)),
                    "batch_rows_affected": int(batch_counts.get((row_sk, old_sub), 0)),
                    "ref_images_affected": len(ref_cands),
                    "collisions_skipped": 0,
                }
            set_redundant_subsets.add(old_sub)

            if has_collision:
                diff_map[dkey]["collisions_skipped"] += 1
                total_collisions_skipped += 1
                continue

            planned_targets.add(dest_key)
            diff_map[dkey]["checklist_rows_affected"] += 1

            if not dry_run:
                df.at[idx_r, sub_col] = new_sub
                if sub_col == "Subset_Parallel" and "Subset" in df.columns:
                    df.at[idx_r, "Subset"] = new_sub
                csv_dirty = True
                if row_sk not in seen_affected_sk:
                    seen_affected_sk.add(row_sk)
                    affected_sets_list.append(row_set)

        if progress_cb is not None:
            try:
                progress_cb(
                    csv_idx,
                    total_csvs,
                    f"[Set {csv_idx}/{total_csvs}] {set_name_disp} — {len(set_redundant_subsets)} redundant subset(s)",
                )
            except Exception:
                pass
        if csv_dirty and not dry_run:
            modified_csv_frames.append((csv_p, df))
            _emit(f"  [Clean] {set_name_disp}: cleaned subset prefixes in {csv_p.name}")
        all_set_frames_for_master.append(df)

    diffs_list = sorted(
        diff_map.values(),
        key=lambda d: (d["set_name"].lower(), d["old_subset"].lower()),
    )

    fixed_skus: list[str] = []
    updated_batch_rows = 0
    renamed_ref_images = 0

    if not cancelled and not dry_run and (modified_csv_frames or any(d["checklist_rows_affected"] > 0 for d in diffs_list)):
        # 1. Atomically write modified Set_Checklists/*.csv
        for csv_p, df_mod in modified_csv_frames:
            atomic_write_text(csv_p, df_mod.to_csv(index=False), encoding="utf-8-sig")

        # 2. Rebuild Master_Checklist.csv atomically
        if all_set_frames_for_master:
            try:
                master_df = pd.concat(all_set_frames_for_master, ignore_index=True)
                eff_master_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(eff_master_path, master_df.to_csv(index=False), encoding="utf-8-sig")
            except Exception as mc_err:
                _emit(f"  [!] Master checklist rebuild note: {mc_err}")
        invalidate_master_checklist_cache(delete_disk_cache=True)

        # Build fast lookup (set_key, old_sub) -> new_sub for non-zero cleaned diffs
        rename_map: dict[tuple[str, str], str] = {
            (d["set_key"], d["old_subset"]): d["new_subset"]
            for d in diffs_list
            if d["checklist_rows_affected"] > 0
        }

        if sync_inventory_and_refs and rename_map:
            # 3. Cascade to Inventory.csv (preserving verified Front_File/Back_File/Corners_File!)
            if inv_df is not None and not inv_df.empty:
                inv_dirty = False
                inv_sub_col = "Subset" if "Subset" in inv_df.columns else ("Subset_Parallel" if "Subset_Parallel" in inv_df.columns else "")
                invalidated_keys: set[str] = set()
                if inv_sub_col:
                    for idx_i, ir in inv_df.iterrows():
                        row_set = str(ir.get("Set") or "").strip()
                        r_sk = canonical_set_key(row_set)
                        old_sub = str(ir.get(inv_sub_col) or "").strip()
                        new_sub = rename_map.get((r_sk, old_sub))
                        if not new_sub or new_sub == old_sub:
                            continue
                        try:
                            from Core.valuation_engine import build_stack_cache_key

                            old_sk = build_stack_cache_key(ir.to_dict())
                            if old_sk:
                                invalidated_keys.add(old_sk)
                        except Exception:
                            pass
                        inv_df.at[idx_i, inv_sub_col] = new_sub
                        if "Subset_Parallel" in inv_df.columns and inv_sub_col != "Subset_Parallel":
                            inv_df.at[idx_i, "Subset_Parallel"] = new_sub
                        inv_df.at[idx_i, "Needs_Revalue"] = "True"
                        inv_df.at[idx_i, "Needs_Revalue_Reason"] = "subset_prefix_cleaned"
                        inv_dirty = True
                        sku_v = str(ir.get("SKU") or "").strip()
                        if sku_v:
                            fixed_skus.append(sku_v)
                        try:
                            from Core.valuation_engine import build_stack_cache_key

                            new_sk = build_stack_cache_key(inv_df.loc[idx_i].to_dict())
                            if new_sk:
                                invalidated_keys.add(new_sk)
                        except Exception:
                            pass
                if inv_dirty:
                    if inventory_file is None:
                        save_inventory_df(inv_df)
                    else:
                        atomic_write_text(eff_inv_path, inv_df.to_csv(index=False), encoding="utf-8-sig")
                    try:
                        from Core.valuation_engine import invalidate_stack_cache_key

                        for sk_inv in invalidated_keys:
                            invalidate_stack_cache_key(sk_inv, db_path=db_path)
                    except Exception:
                        pass
                    if inventory_file is None and fixed_skus:
                        try:
                            import cli as _cli_mod

                            _cli_mod.upsert_inventory_valuation_meta(
                                {
                                    sk_f: {"Needs_Revalue": True, "Needs_Revalue_Reason": "subset_prefix_cleaned"}
                                    for sk_f in fixed_skus
                                }
                            )
                        except Exception:
                            pass
                    _emit(f"  [Inventory] Updated {len(fixed_skus)} SKU(s) & marked Needs_Revalue=True")

            # 4. Cascade to uncommitted batches
            for b_dir, man_p, bdf in batch_files:
                if bdf.empty:
                    continue
                b_col = "Subset_Parallel" if "Subset_Parallel" in bdf.columns else ("Subset" if "Subset" in bdf.columns else "")
                if not b_col:
                    continue
                b_dirty = False
                changed_b_skus: dict[str, str] = {}
                for idx_b, br in bdf.iterrows():
                    r_sk = canonical_set_key(str(br.get("Set") or ""))
                    old_sub = str(br.get(b_col) or "").strip()
                    new_sub = rename_map.get((r_sk, old_sub))
                    if not new_sub or new_sub == old_sub:
                        continue
                    bdf.at[idx_b, b_col] = new_sub
                    if "Subset" in bdf.columns and b_col != "Subset":
                        bdf.at[idx_b, "Subset"] = new_sub
                    b_dirty = True
                    updated_batch_rows += 1
                    sku_b = str(br.get("SKU") or "").strip()
                    if sku_b:
                        changed_b_skus[sku_b] = new_sub
                if b_dirty:
                    atomic_write_text(man_p, bdf.to_csv(index=False), encoding="utf-8-sig")
                    meta_p = b_dir / "batch_items_metadata.json"
                    if meta_p.is_file() and changed_b_skus:
                        try:
                            raw_m = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                            if isinstance(raw_m, dict):
                                for sku_b, n_sub in changed_b_skus.items():
                                    if isinstance(raw_m.get(sku_b), dict):
                                        raw_m[sku_b]["Subset_Parallel"] = n_sub
                                        raw_m[sku_b]["Subset"] = n_sub
                                atomic_write_text(meta_p, json.dumps(raw_m, indent=2), encoding="utf-8")
                        except Exception:
                            pass

            # 5. Safely rename non-colliding Reference_Library/<Set>/ template files
            for (r_sk, old_sub), new_sub in rename_map.items():
                for src_p, dst_p in _find_ref_rename_candidates(r_sk, old_sub, new_sub):
                    try:
                        if src_p.exists() and not dst_p.exists():
                            os.replace(str(src_p), str(dst_p))
                            renamed_ref_images += 1
                    except Exception:
                        pass

            # 6. Bump reference cache generation & clear review API caches
            try:
                from Core.review_api_helpers import bump_reference_cache_generation, clear_review_api_caches

                bump_reference_cache_generation(changed_sets=affected_sets_list, reason="subset_prefix_cleanup")
                clear_review_api_caches()
            except Exception:
                pass

    from datetime import datetime, timezone

    return {
        "ok": True,
        "success": True,
        "dry_run": bool(dry_run),
        "applied": not bool(dry_run) and not cancelled,
        "cancelled": cancelled,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sets_scanned": sets_scanned,
        "sets_affected": len({d["set_key"] for d in diffs_list if d["checklist_rows_affected"] > 0}),
        "affected_sets": affected_sets_list,
        "total_diffs": len(diffs_list),
        "total_checklist_rows": sum(d["checklist_rows_affected"] for d in diffs_list),
        "total_inventory_skus": sum(d["inventory_skus_affected"] for d in diffs_list),
        "total_batch_rows": sum(d["batch_rows_affected"] for d in diffs_list),
        "total_ref_images": sum(d["ref_images_affected"] for d in diffs_list),
        "collisions_skipped": total_collisions_skipped,
        "fixed_skus": fixed_skus,
        "updated_batch_rows": updated_batch_rows,
        "renamed_ref_images": renamed_ref_images,
        "diffs": diffs_list,
    }


# ==============================================================================
# 3. 1-ROW-PER-CARD INVENTORY.CSV & 7-DIGIT SKU ALLOCATOR
# ==============================================================================
_PRINT_LABEL_TRUTHY = {"true", "1", "yes", "y", "on"}
_PRINT_LABEL_FALSY = {"false", "0", "no", "n", "off"}


def resolve_print_label_value(row) -> str:
    """
    Resolves canonical `Print Label` ('Yes' or 'No') from a row/dict/Series.
    Preserves 'No' across legacy `Label_Printed`, `Skip_Label`, `Print Label`, and graded slabs.
    """
    if is_card_graded(row):
        return "No"

    def _get(k: str) -> str:
        if isinstance(row, dict):
            val = row.get(k, "")
        else:
            try:
                val = row[k] if k in row else getattr(row, k, "")
            except Exception:
                val = ""
        return str(val or "").strip().lower()

    if _get("Print Label") in _PRINT_LABEL_FALSY:
        return "No"
    if _get("Label_Printed") in _PRINT_LABEL_TRUTHY:
        return "No"
    if _get("Skip_Label") in _PRINT_LABEL_TRUTHY:
        return "No"
    return "Yes"


def normalize_print_label_df(df: pd.DataFrame) -> pd.DataFrame:
    """
    Normalizes `Print Label` ('Yes'/'No') and keeps `Label_Printed` ('False'/'True')
    strictly in sync without ever losing 'No' on already-printed or graded SKUs.
    """
    if df is None:
        return pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)
    out = df.fillna("").copy()
    if out.empty:
        if "Print Label" not in out.columns:
            out["Print Label"] = ""
        if "Label_Printed" not in out.columns:
            out["Label_Printed"] = ""
        return out

    idx = out.index
    col_or_empty = lambda c: (
        out[c].fillna("").astype(str).str.strip().str.lower().replace({"nan": "", "none": "", "<na>": ""})
        if c in out.columns
        else pd.Series("", index=idx, dtype=str)
    )

    is_g = col_or_empty("Is_Graded").isin(_PRINT_LABEL_TRUTHY) | (
        (col_or_empty("Grading_Company") != "") & (col_or_empty("Graded_Grade") != "")
    )
    pl_no = col_or_empty("Print Label").isin(_PRINT_LABEL_FALSY)
    lp_yes = col_or_empty("Label_Printed").isin(_PRINT_LABEL_TRUTHY)
    sl_yes = col_or_empty("Skip_Label").isin(_PRINT_LABEL_TRUTHY)

    no_mask = is_g | pl_no | lp_yes | sl_yes
    out["Print Label"] = no_mask.map({True: "No", False: "Yes"})
    out["Label_Printed"] = no_mask.map({True: "True", False: "False"})
    return out


_FORBIDDEN_INVENTORY_CSV_COLUMNS: frozenset[str] = frozenset({
    "ai_deep_comp",
    "v2_valuation",
    "accepted_comps",
    "vetoed_comps",
    "active_listings",
    "bundle_profit_breakdown",
    "grading_breakdown",
    "card_summary",
    "comc_floor",
    "comc_calibration",
    "comc_ask_ladder",
    "comc_cross_ratio",
    "ai_output",
    "local_math",
    "analysis",
})

_V2_LOWERCASE_TO_CANONICAL_CSV_COLUMNS: dict[str, str] = {
    "schema_version": "Schema_Version",
    "ival_usd": "IVal_USD",
    "sold_low_usd": "Sold_Low_USD",
    "sold_median_usd": "Sold_Median_USD",
    "sold_high_usd": "Sold_High_USD",
    "sold_stale_warning": "Sold_Stale_Warning",
    "active_floor_usd": "Active_Floor_USD",
    "active_median_usd": "Active_Median_USD",
    "active_high_usd": "Active_High_USD",
    "tier_a_usd": "Tier_A_USD",
    "tier_b_usd": "Tier_B_USD",
    "tier_c_usd": "Tier_C_USD",
    "liquidity_tier": "Liquidity_Tier",
    "str_pct": "STR_Pct",
    "pop_dilution_risk": "Pop_Dilution_Risk",
    "gyr_ratio": "GYR_Ratio",
    "fallback_tier": "Fallback_Tier",
}


def sanitize_inventory_csv_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Consolidates duplicate lowercase v2 columns into canonical Title_Case columns,
    drops forbidden nested/sidecar columns (`ai_deep_comp`, `v2_valuation`, etc.),
    and prevents raw Python dicts/lists from being serialized into `Inventory.csv`.
    """
    if df is None or not isinstance(df, pd.DataFrame):
        return df
    out = df.copy()
    for low_col, canon_col in _V2_LOWERCASE_TO_CANONICAL_CSV_COLUMNS.items():
        if low_col not in out.columns:
            continue
        if canon_col in out.columns:
            canon_vals = out[canon_col].fillna("").astype(str)
            low_vals = out[low_col].fillna("").astype(str)
            out[canon_col] = [c if c.strip() else l for c, l in zip(canon_vals, low_vals)]
            out.drop(columns=[low_col], inplace=True)
        else:
            has_vals = out[low_col].fillna("").astype(str).str.strip().ne("").any()
            if has_vals:
                out.rename(columns={low_col: canon_col}, inplace=True)
            else:
                out.drop(columns=[low_col], inplace=True)

    drop_cols = [c for c in out.columns if c in _FORBIDDEN_INVENTORY_CSV_COLUMNS]
    if drop_cols:
        out.drop(columns=drop_cols, inplace=True)

    eff_set = set(EFFECTIVE_INVENTORY_COLUMNS)
    nested_extra = [
        c
        for c in out.columns
        if c not in eff_set and out[c].map(lambda v: isinstance(v, (dict, list))).any()
    ]
    if nested_extra:
        out.drop(columns=nested_extra, inplace=True)
    return out


def _normalize_loaded_inventory_df(df: pd.DataFrame) -> pd.DataFrame:
    df = df.fillna("")
    df = sanitize_inventory_csv_columns(df)

    if "Subset_Parallel" in df.columns and "Subset" not in df.columns:
        df.rename(columns={"Subset_Parallel": "Subset"}, inplace=True)
    if "Card_Number" in df.columns and "Card Number" not in df.columns:
        df.rename(columns={"Card_Number": "Card Number"}, inplace=True)
    if "Print_Run" in df.columns and "Print Run" not in df.columns:
        df.rename(columns={"Print_Run": "Print Run"}, inplace=True)

    for col in EFFECTIVE_INVENTORY_COLUMNS:
        if col not in df.columns:
            if col == "Status":
                df[col] = "In Stock"
            elif col == "Hold_Tag":
                df[col] = "For Sale"
            elif col == "Copy_Number":
                df[col] = "1"
            elif col == "Print Label":
                df[col] = "Yes"
            elif col in (
                "Needs_Review", "Label_Printed", "Is_Graded", "Slab_Verified", "Skip_Label",
                "Is_Auto", "Is_Relic", "Is_Rookie", "Manual_Attr_Override", "Needs_Revalue",
            ):
                df[col] = "False"
            elif col == "Valuation_Source":
                df[col] = ""
            elif col in ("Rec_Sale_Price", "Min_Sale_Price"):
                df[col] = df.get("Raw_Price", "")
            else:
                df[col] = ""

    df["Set"] = df["Set"].map(normalize_set_name)
    df["Hold_Tag"] = df["Hold_Tag"].replace("", "For Sale")
    df["Is_Graded"] = df["Is_Graded"].replace("", "False")
    df["Slab_Verified"] = df["Slab_Verified"].replace("", "False")
    df["Skip_Label"] = df["Skip_Label"].replace("", "False")
    df = normalize_print_label_df(df)
    df["Min_Sale_Price"] = [
        msp if str(msp).strip() else str(raw or "").strip()
        for msp, raw in zip(df["Min_Sale_Price"], df["Raw_Price"])
    ]
    df["Rec_Sale_Price"] = [
        rsp if str(rsp).strip() else str(raw or "").strip()
        for rsp, raw in zip(df["Rec_Sale_Price"], df["Raw_Price"])
    ]
    df["Valuation_Source"] = [
        vs if str(vs).strip() else ("Uncomped" if not str(raw or "").strip() else "")
        for vs, raw in zip(df["Valuation_Source"], df["Raw_Price"])
    ]
    df["Card Number"] = df["Card Number"].fillna("").astype(str).str.strip().str.lstrip("#")
    df["Print Run"] = df["Print Run"].map(format_print_run)
    df = assign_missing_skus(df)
    ordered_cols = list(EFFECTIVE_INVENTORY_COLUMNS) + [
        c for c in df.columns if c not in EFFECTIVE_INVENTORY_COLUMNS
    ]
    return df[ordered_cols]


def load_inventory_df(copy_on_write_prod: bool = True, use_sqlite: bool = True) -> pd.DataFrame:
    """
    Loads Inventory from authoritative `Data/inventory.sqlite3` when `use_sqlite=True`
    (falling back to `Inventory.csv` when empty/uninitialized or `use_sqlite=False`),
    ensuring all `EFFECTIVE_INVENTORY_COLUMNS` exist and SKUs are assigned.
    """
    ensure_directories()
    inv_file = get_live_inventory_csv_path()
    from Core.config import LIVE_PROD_INVENTORY_FILE, copy_on_write_from_prod, is_dev_sandbox_overlay
    if copy_on_write_prod and is_dev_sandbox_overlay() and not inv_file.exists() and LIVE_PROD_INVENTORY_FILE is not None:
        if Path(LIVE_PROD_INVENTORY_FILE).is_file():
            copy_on_write_from_prod(LIVE_PROD_INVENTORY_FILE, inv_file)

    if use_sqlite:
        try:
            from Core.inventory_db import (
                ensure_inventory_synced_from_csv,
                is_inventory_db_dirty,
                load_all_inventory_rows_from_db,
            )

            ensure_inventory_synced_from_csv(inv_path=inv_file)
            sq_dirty = is_inventory_db_dirty()
            sq_rows, sq_cols = load_all_inventory_rows_from_db()
            if sq_rows or sq_dirty:
                df_sq = pd.DataFrame(sq_rows) if sq_rows else pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)
                if sq_cols:
                    for sc in sq_cols:
                        if sc != "_updated_at" and sc not in df_sq.columns:
                            df_sq[sc] = ""
                return _normalize_loaded_inventory_df(df_sq)
        except Exception:
            pass

    if not inv_file.exists():
        empty_df = pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)
        inv_lock = inv_file.with_suffix(".csv.lock")
        with interprocess_file_lock(inv_lock):
            if not inv_file.exists():
                atomic_write_bytes(
                    inv_file,
                    lambda tmp_p: empty_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
                )
        return empty_df

    try:
        df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    except Exception:
        return pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)
    return _normalize_loaded_inventory_df(df)


def _count_csv_data_rows(csv_path: Path) -> int:
    """Counts non-empty data rows (excluding header and blank lines) in an existing CSV file."""
    if not csv_path.is_file():
        return 0
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            total = sum(1 for row in reader if any(str(cell).strip() for cell in row))
        return max(0, total - 1)
    except Exception:
        return 0


def _resolve_inventory_backup_dir(inv_file: Path) -> Path:
    """Resolves `Data/Backups` relative to the target `Inventory.csv` path."""
    p = Path(inv_file)
    if p.parent.name.lower() == "inventory_management" and p.parent.parent.name.lower() == "data":
        return p.parent.parent / "Backups"
    if p.parent.name.lower() == "data":
        return p.parent / "Backups"
    return p.parent / "Data" / "Backups"


def _maybe_create_inventory_auto_backup(
    inv_file: Path,
    *,
    min_interval_seconds: Optional[float] = None,
    max_backups: Optional[int] = None,
) -> Optional[Path]:
    """
    Creates a rate-limited rolling snapshot (`Data/Backups/Inventory_auto_<YYYYMMDD_HHMMSS>.csv`)
    before overwriting an existing non-empty `Inventory.csv`, keeping the last `max_backups` files.
    """
    from Core.config import assert_pytest_prod_write_blocked

    inv_p = Path(inv_file)
    if not inv_p.is_file():
        return None
    try:
        if inv_p.stat().st_size <= 0:
            return None
    except OSError:
        return None

    interval = _INVENTORY_AUTO_BACKUP_INTERVAL_SEC if min_interval_seconds is None else max(0.0, float(min_interval_seconds))
    keep_n = _INVENTORY_AUTO_BACKUP_MAX_KEEP if max_backups is None else max(1, int(max_backups))
    backups_dir = _resolve_inventory_backup_dir(inv_p)
    assert_pytest_prod_write_blocked(backups_dir / "Inventory_auto_probe.csv", operation="inventory_auto_backup")

    existing: list[Path] = []
    if backups_dir.is_dir():
        existing = sorted(
            (p for p in backups_dir.glob("Inventory_auto_*.csv") if p.is_file()),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
    if interval > 0.0 and existing:
        try:
            if (time.time() - existing[0].stat().st_mtime) < interval:
                return None
        except OSError:
            pass

    backups_dir.mkdir(parents=True, exist_ok=True)
    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    snap_path = backups_dir / f"Inventory_auto_{ts_str}.csv"
    idx = 1
    while snap_path.exists():
        snap_path = backups_dir / f"Inventory_auto_{ts_str}_{idx}.csv"
        idx += 1

    atomic_write_bytes(snap_path, lambda tmp_p: shutil.copyfile(str(inv_p), str(tmp_p)))

    all_snaps = sorted(
        (p for p in backups_dir.glob("Inventory_auto_*.csv") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    for stale in all_snaps[keep_n:]:
        if stale == snap_path:
            continue
        try:
            stale.unlink()
        except OSError:
            pass
    return snap_path


def save_inventory_df(
    df: pd.DataFrame,
    *,
    allow_mass_delete: bool = False,
    _skip_sqlite_sync: bool = False,
) -> pd.DataFrame:
    """
    Saves Inventory/Inventory.csv safely with all standard, graded, and preserved extra columns.
    Includes a Catastrophic Inventory Shrink Guard (>= 50 existing rows -> < 50% new rows blocked
    unless `allow_mass_delete=True`) and rate-limited rolling `Data/Backups/Inventory_auto_*.csv`.
    """
    ensure_directories()
    from Core.config import assert_pytest_prod_write_blocked, assert_sandbox_write_allowed
    inv_file = assert_pytest_prod_write_blocked(get_live_inventory_csv_path(), operation="save_inventory_df")
    inv_file = assert_sandbox_write_allowed(inv_file)
    out = sanitize_inventory_csv_columns(df.fillna("").copy())
    if "_updated_at" in out.columns:
        out.drop(columns=["_updated_at"], inplace=True)
    for col in out.columns:
        out[col] = out[col].map(
            lambda v: "" if (v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() in ("nan", "NaN", "<NA>")) else v
        )
    for col in EFFECTIVE_INVENTORY_COLUMNS:
        if col not in out.columns:
            if col == "Hold_Tag":
                out[col] = "For Sale"
            elif col == "Rec_Sale_Price":
                out[col] = out.get("Raw_Price", "")
            elif col == "Print Label":
                out[col] = "Yes"
            elif col in (
                "Is_Graded", "Slab_Verified", "Skip_Label",
                "Is_Auto", "Is_Relic", "Is_Rookie", "Manual_Attr_Override", "Needs_Revalue",
            ):
                out[col] = "False"
            else:
                out[col] = ""
    out["Set"] = out["Set"].map(normalize_set_name)
    out["Hold_Tag"] = out["Hold_Tag"].replace("", "For Sale")
    out["Is_Graded"] = out["Is_Graded"].replace("", "False")
    out["Slab_Verified"] = out["Slab_Verified"].replace("", "False")
    out["Skip_Label"] = out["Skip_Label"].replace("", "False")
    for bool_col in ("Is_Auto", "Is_Relic", "Is_Rookie", "Manual_Attr_Override", "Needs_Revalue"):
        if bool_col in out.columns:
            out[bool_col] = out[bool_col].map(lambda v: "True" if _bool_str(v) else "False")
    out = normalize_print_label_df(out)
    out["Card Number"] = out["Card Number"].fillna("").astype(str).str.strip().str.lstrip("#")
    out["Print Run"] = out["Print Run"].map(format_print_run)
    ordered_cols = list(EFFECTIVE_INVENTORY_COLUMNS) + [
        c for c in out.columns if c not in EFFECTIVE_INVENTORY_COLUMNS
    ]
    out = out[ordered_cols]
    inv_lock = inv_file.with_suffix(".csv.lock")
    with interprocess_file_lock(inv_lock):
        if inv_file.is_file() and not allow_mass_delete:
            existing_rows = _count_csv_data_rows(inv_file)
            new_rows = len(out)
            if existing_rows >= 50 and new_rows < (existing_rows * 0.5):
                warn_msg = (
                    f"Catastrophic inventory shrink blocked: refusing to overwrite {inv_file} "
                    f"({existing_rows} rows) with {new_rows} rows (< 50% threshold). "
                    "Pass allow_mass_delete=True to override."
                )
                logging.getLogger(__name__).critical(warn_msg)
                try:
                    from Core.master_logger import log_master_event
                    log_master_event("INVENTORY", warn_msg, level="CRITICAL")
                except Exception:
                    pass
                raise ValueError(warn_msg)
        try:
            _maybe_create_inventory_auto_backup(inv_file)
        except Exception as exc:
            if "PYTEST PROD WRITE BLOCKED" in str(exc):
                raise
        atomic_write_bytes(
            inv_file,
            lambda tmp_p: out.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )
    if not _skip_sqlite_sync:
        try:
            from Core.inventory_db import replace_all_inventory_rows_in_db

            replace_all_inventory_rows_in_db(out, csv_path=inv_file)
        except Exception as exc:
            if "PYTEST PROD WRITE BLOCKED" in str(exc):
                raise
    return out


def update_inventory_df_atomic(
    mutator_fn: Callable[[pd.DataFrame], pd.DataFrame],
    timeout: float = 30.0,
    *,
    allow_mass_delete: bool = False,
) -> pd.DataFrame:
    """
    Executes a read-modify-write on Inventory.csv under an interprocess file lock so concurrent
    HTTP requests and background workers never overwrite each other's commits or edits.
    """
    ensure_directories()
    from Core.config import assert_pytest_prod_write_blocked, assert_sandbox_write_allowed
    inv_file = assert_pytest_prod_write_blocked(get_live_inventory_csv_path(), operation="update_inventory_df_atomic")
    inv_file = assert_sandbox_write_allowed(inv_file)
    inv_lock = inv_file.with_suffix(".csv.lock")
    with interprocess_file_lock(inv_lock, timeout=timeout):
        current_df = load_inventory_df()
        updated_df = mutator_fn(current_df.copy())
        return save_inventory_df(current_df if updated_df is None else updated_df, allow_mass_delete=allow_mass_delete)


def merge_inventory_updates_by_sku(
    updated_rows_df: pd.DataFrame,
    baseline_df: Optional[pd.DataFrame] = None,
    columns_to_merge: Optional[list[str]] = None,
    timeout: float = 30.0,
) -> pd.DataFrame:
    """
    Re-reads Inventory.csv under lock and merges only mutated cells/columns keyed by SKU.
    When `baseline_df` is provided, only cells whose values changed relative to `baseline_df`
    are applied onto the fresh DataFrame, preserving concurrent edits and newly committed SKUs.
    """
    if updated_rows_df is None or updated_rows_df.empty or "SKU" not in updated_rows_df.columns:
        return load_inventory_df()

    upd = updated_rows_df.copy()
    upd["SKU"] = upd["SKU"].astype(str).str.strip()
    upd = upd[upd["SKU"] != ""]
    if upd.empty:
        return load_inventory_df()

    base_lookup: dict[str, dict] = {}
    if baseline_df is not None and not baseline_df.empty and "SKU" in baseline_df.columns:
        for _, b_row in baseline_df.iterrows():
            b_sku = str(b_row.get("SKU") or "").strip()
            if b_sku:
                base_lookup[b_sku] = b_row.to_dict()

    allowed_cols = (
        [c for c in columns_to_merge if c != "SKU" and c in upd.columns]
        if columns_to_merge is not None
        else [c for c in upd.columns if c != "SKU"]
    )

    def _apply_merge(fresh_df: pd.DataFrame) -> pd.DataFrame:
        if fresh_df.empty or "SKU" not in fresh_df.columns or not allowed_cols:
            return fresh_df
        fresh_df = fresh_df.copy()
        fresh_df["SKU"] = fresh_df["SKU"].astype(str).str.strip()
        sku_to_idx: dict[str, int] = {}
        for f_idx, f_sku in zip(fresh_df.index, fresh_df["SKU"]):
            if f_sku:
                sku_to_idx[f_sku] = f_idx

        for _, u_row in upd.iterrows():
            u_sku = str(u_row.get("SKU") or "").strip()
            target_idx = sku_to_idx.get(u_sku)
            if target_idx is None:
                continue
            b_rec = base_lookup.get(u_sku)
            pl_updated = False
            lp_updated = False
            for col in allowed_cols:
                new_val = normalize_set_name(u_row.get(col)) if col == "Set" else u_row.get(col)
                if b_rec is not None:
                    old_val = normalize_set_name(b_rec.get(col, "")) if col == "Set" else b_rec.get(col, "")
                    if _normalize_field_for_diff(col, new_val) == _normalize_field_for_diff(col, old_val):
                        continue
                if col not in fresh_df.columns:
                    fresh_df[col] = ""
                fresh_df.at[target_idx, col] = new_val
                if col == "Print Label":
                    pl_updated = True
                elif col == "Label_Printed":
                    lp_updated = True
            if pl_updated and not lp_updated:
                pl_norm = str(fresh_df.at[target_idx, "Print Label"] or "").strip().lower()
                if pl_norm in _PRINT_LABEL_FALSY:
                    fresh_df.at[target_idx, "Print Label"] = "No"
                    fresh_df.at[target_idx, "Label_Printed"] = "True"
                elif pl_norm in _PRINT_LABEL_TRUTHY:
                    fresh_df.at[target_idx, "Print Label"] = "Yes"
                    fresh_df.at[target_idx, "Label_Printed"] = "False"
                    if "Skip_Label" in fresh_df.columns and not is_card_graded(fresh_df.loc[target_idx]):
                        fresh_df.at[target_idx, "Skip_Label"] = "False"
            elif lp_updated and not pl_updated:
                lp_norm = str(fresh_df.at[target_idx, "Label_Printed"] or "").strip().lower()
                if lp_norm in _PRINT_LABEL_TRUTHY:
                    fresh_df.at[target_idx, "Print Label"] = "No"
                    fresh_df.at[target_idx, "Label_Printed"] = "True"
                elif lp_norm in _PRINT_LABEL_FALSY:
                    fresh_df.at[target_idx, "Print Label"] = "Yes"
                    fresh_df.at[target_idx, "Label_Printed"] = "False"
                    if "Skip_Label" in fresh_df.columns and not is_card_graded(fresh_df.loc[target_idx]):
                        fresh_df.at[target_idx, "Skip_Label"] = "False"
        return fresh_df

    return update_inventory_df_atomic(_apply_merge, timeout=timeout)


def set_inventory_print_label(
    print_label: str,
    skus: Optional[list[str]] = None,
    min_sku: Optional[int | str] = None,
    max_sku: Optional[int | str] = None,
    cutoff_sku: Optional[int | str] = None,
    source_batch: Optional[str] = None,
) -> dict:
    """
    Bulk-updates `Print Label` ('Yes' or 'No') on Inventory.csv by explicit SKU list
    and/or SKU numeric range/cutoff (`min_sku`, `max_sku` / `cutoff_sku`) and/or `source_batch`.
    Keeps `Label_Printed` and `Skip_Label` synchronized so `Print Label` never drifts.
    """
    raw_pl = str(print_label or "").strip().lower()
    if raw_pl in _PRINT_LABEL_TRUTHY:
        target_val = "Yes"
    elif raw_pl in _PRINT_LABEL_FALSY:
        target_val = "No"
    else:
        raise ValueError(f"Invalid print_label value '{print_label}'; expected 'Yes' or 'No'.")

    sku_set: set[str] = set()
    for s in (skus or []):
        s_clean = str(s or "").strip()
        if not s_clean:
            continue
        sku_set.add(s_clean)
        if s_clean.isdigit():
            sku_set.add(s_clean.zfill(7))
            sku_set.add(str(int(s_clean)))

    def _parse_opt_int(val) -> Optional[int]:
        if val is None or str(val).strip() == "":
            return None
        digits = re.sub(r"[^0-9]", "", str(val).strip())
        return int(digits) if digits else None

    lo_sku = _parse_opt_int(min_sku)
    hi_sku = _parse_opt_int(max_sku if max_sku is not None and str(max_sku).strip() != "" else cutoff_sku)
    batch_filter = str(source_batch or "").strip()

    if not sku_set and lo_sku is None and hi_sku is None and not batch_filter:
        cur_df = load_inventory_df()
        return {
            "success": True,
            "print_label": target_val,
            "updated_count": 0,
            "updated_skus": [],
            "total_rows": len(cur_df),
        }

    updated_skus: list[str] = []

    def _apply_bulk(df: pd.DataFrame) -> pd.DataFrame:
        if df.empty or "SKU" not in df.columns:
            return df
        df = df.copy()
        sku_series = df["SKU"].astype(str).str.strip()
        mask = pd.Series(True, index=df.index)
        if sku_set:
            mask = mask & sku_series.isin(sku_set)
        if lo_sku is not None or hi_sku is not None:
            sku_nums = pd.to_numeric(sku_series, errors="coerce")
            if lo_sku is not None:
                mask = mask & (sku_nums >= lo_sku)
            if hi_sku is not None:
                mask = mask & (sku_nums <= hi_sku)
        if batch_filter:
            if "Source_Batch" in df.columns:
                mask = mask & (df["Source_Batch"].astype(str).str.strip() == batch_filter)
            else:
                mask = pd.Series(False, index=df.index)

        for idx_r in df.index[mask]:
            row_d = df.loc[idx_r].to_dict()
            if target_val == "Yes" and is_card_graded(row_d):
                # Graded slabs always stay 'No'
                df.at[idx_r, "Print Label"] = "No"
                df.at[idx_r, "Label_Printed"] = "True"
                continue
            df.at[idx_r, "Print Label"] = target_val
            df.at[idx_r, "Label_Printed"] = "False" if target_val == "Yes" else "True"
            if target_val == "Yes" and "Skip_Label" in df.columns:
                df.at[idx_r, "Skip_Label"] = "False"
            s_val = str(df.at[idx_r, "SKU"] or "").strip()
            if s_val:
                updated_skus.append(s_val)
        return df

    saved_df = update_inventory_df_atomic(_apply_bulk)
    return {
        "success": True,
        "print_label": target_val,
        "updated_count": len(updated_skus),
        "updated_skus": updated_skus,
        "total_rows": len(saved_df),
    }


def normalize_inventory_set_names(
    inventory_path: Optional[Path | str] = None,
    dry_run: bool = False,
) -> dict:
    """
    Safe, atomic maintenance helper that canonicalizes the `Set` column of an inventory CSV
    using `normalize_set_name(...)` while leaving all SKUs, column ordering, and other columns
    completely untouched.

    - Defaults to `INVENTORY_FILE` when `inventory_path` is None.
    - When `dry_run=True`, performs strictly read-only inspection (zero disk mutations or lockfiles).
    - When `dry_run=False` and changes exist, acquires the inventory interprocess lock and writes
      atomically via same-directory temp file + `os.replace` (`atomic_write_bytes`).
    """
    target_path = Path(inventory_path) if inventory_path is not None else INVENTORY_FILE

    def _scan_and_build(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
        rows_scanned = int(len(df))
        if df.empty or "Set" not in df.columns:
            return df, {
                "success": True,
                "path": str(target_path),
                "dry_run": bool(dry_run),
                "applied": False,
                "rows_scanned": rows_scanned,
                "rows_changed": 0,
                "unique_sets_before": 0,
                "unique_sets_after": 0,
                "duplicate_set_variants_collapsed": 0,
                "changes": [],
                "changed_examples": [],
            }

        raw_sets = df["Set"].tolist()
        norm_sets = [normalize_set_name(val) for val in raw_sets]
        skus = df["SKU"].tolist() if "SKU" in df.columns else [""] * rows_scanned

        variant_counts: dict[tuple[str, str], int] = defaultdict(int)
        variant_sample_skus: dict[tuple[str, str], list[str]] = defaultdict(list)
        changed_examples: list[dict] = []
        rows_changed = 0

        for idx_pos, (raw_val, norm_val, sku_val) in enumerate(zip(raw_sets, norm_sets, skus)):
            raw_str = "" if raw_val is None else str(raw_val)
            if raw_str != norm_val:
                rows_changed += 1
                pair = (raw_str, norm_val)
                variant_counts[pair] += 1
                sku_str = str(sku_val or "").strip()
                if sku_str and len(variant_sample_skus[pair]) < 5:
                    variant_sample_skus[pair].append(sku_str)
                if len(changed_examples) < 50:
                    changed_examples.append({
                        "sku": sku_str,
                        "row_index": idx_pos,
                        "before": raw_str,
                        "after": norm_val,
                    })

        unique_before = len({str(s) for s in raw_sets if str(s or "") != ""})
        unique_after = len({s for s in norm_sets if s != ""})

        changes = [
            {
                "from": raw_k,
                "to": norm_k,
                "count": cnt,
                "sample_skus": variant_sample_skus[(raw_k, norm_k)],
            }
            for (raw_k, norm_k), cnt in sorted(
                variant_counts.items(),
                key=lambda item: (-item[1], item[0][0], item[0][1]),
            )
        ]

        out_df = df.copy()
        if rows_changed > 0:
            out_df["Set"] = norm_sets

        report = {
            "success": True,
            "path": str(target_path),
            "dry_run": bool(dry_run),
            "applied": False,
            "rows_scanned": rows_scanned,
            "rows_changed": rows_changed,
            "unique_sets_before": unique_before,
            "unique_sets_after": unique_after,
            "duplicate_set_variants_collapsed": max(0, unique_before - unique_after),
            "changes": changes,
            "changed_examples": changed_examples,
        }
        return out_df, report

    if not target_path.exists():
        return {
            "success": True,
            "path": str(target_path),
            "dry_run": bool(dry_run),
            "applied": False,
            "rows_scanned": 0,
            "rows_changed": 0,
            "unique_sets_before": 0,
            "unique_sets_after": 0,
            "duplicate_set_variants_collapsed": 0,
            "changes": [],
            "changed_examples": [],
        }

    if dry_run:
        raw_df = pd.read_csv(target_path, dtype=str, keep_default_na=False)
        _, report = _scan_and_build(raw_df)
        return report

    inv_lock = target_path.with_name(f"{target_path.name}.lock")
    with interprocess_file_lock(inv_lock, timeout=30.0):
        raw_df = pd.read_csv(target_path, dtype=str, keep_default_na=False)
        updated_df, report = _scan_and_build(raw_df)
        if report["rows_changed"] > 0:
            atomic_write_bytes(
                target_path,
                lambda tmp_p: updated_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
            )
            report["applied"] = True
        return report


_CARD_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png")
_RESTORABLE_SCAN_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg")


def _is_corner_sheet_image(path: Path | str) -> bool:
    """Returns True if filename represents a `_C` corner inspection sheet (`.jpg`/`.jpeg`/`.png`, case-insensitive)."""
    p = Path(path)
    return p.suffix.lower() in _CARD_IMAGE_EXTENSIONS and p.stem.upper().endswith("_C")


def _is_card_image_file(path: Path, *, skip_corner_sheets: bool = True) -> bool:
    """Returns True for supported card image files (`.png`/`.jpg`/`.jpeg`, case-insensitive)."""
    if not path.is_file():
        return False
    if path.suffix.lower() not in _CARD_IMAGE_EXTENSIONS:
        return False
    if skip_corner_sheets and path.stem.upper().endswith("_C"):
        return False
    return True


def iter_reviewed_card_images(
    root_dir: Optional[Path] = None,
    *,
    skip_corner_sheets: bool = True,
) -> list[Path]:
    """
    Discovers all supported card images (`.png`, `.jpg`, `.jpeg`, case-insensitive) under
    `REVIEWED_CARDS_DIR` (or `root_dir`), skipping `_C.` corner sheets by default.
    """
    target_root = Path(root_dir) if root_dir is not None else REVIEWED_CARDS_DIR
    if not target_root.exists():
        return []
    return sorted(
        p for p in target_root.rglob("*")
        if _is_card_image_file(p, skip_corner_sheets=skip_corner_sheets)
    )


def _extract_card_image_ext(filename: str | Path | None, default: str = ".jpg") -> str:
    raw = str(filename or "").strip()
    if not raw:
        return default
    suf = Path(raw).suffix.lower()
    return suf if suf in _CARD_IMAGE_EXTENSIONS else default


def _get_sku_counter_file() -> Path:
    """Derives the persisted SKU counter path from live `INVENTORY_FILE` so isolated test paths auto-isolate."""
    return get_live_inventory_csv_path().parent / ".sku_counter.json"


def _read_persisted_sku_high_water() -> int:
    counter_file = _get_sku_counter_file()
    if not counter_file.exists():
        return SKU_START - 1
    try:
        raw = json.loads(counter_file.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return max(SKU_START - 1, int(raw.get("last_reserved_sku", SKU_START - 1) or (SKU_START - 1)))
    except Exception:
        pass
    return SKU_START - 1


def _scan_disk_max_sku_int(include_reviewed_images: bool = True) -> int:
    """
    Scans Inventory.csv, Active_Staging_Batch.csv, staged batch manifests (explicitly including
    `Batches/_Parked_Unknowns/Batch_Inventory_Manifest.csv`), active SQLite queue SKUs, and
    optionally reviewed images for the global max SKU so parked/staged SKUs are NEVER re-issued.
    """
    max_sku = SKU_START - 1

    csv_candidates: list[Path] = [get_live_inventory_csv_path(), Path(INVENTORY_FILE), Path(ACTIVE_BATCH_FILE)]
    batches_roots: list[Path] = [Path(BATCHES_DIR)]
    try:
        from Core.config import get_live_batches_dir as _get_live_bdir

        live_bdir = Path(_get_live_bdir())
        if live_bdir not in batches_roots:
            batches_roots.append(live_bdir)
    except Exception:
        pass

    seen_csv: set[str] = set()
    for b_root in batches_roots:
        if not b_root.exists():
            continue
        # Explicitly include the persistent `_Parked_Unknowns` holding batch manifest first
        parked_man = b_root / "_Parked_Unknowns" / "Batch_Inventory_Manifest.csv"
        if parked_man.is_file():
            csv_candidates.append(parked_man)
        for cand_m in b_root.rglob("Batch_Inventory_Manifest.csv"):
            csv_candidates.append(cand_m)

    for csv_p in csv_candidates:
        if not csv_p.is_file():
            continue
        try:
            ck = str(csv_p.resolve()).lower()
        except OSError:
            ck = str(csv_p).lower()
        if ck in seen_csv:
            continue
        seen_csv.add(ck)
        try:
            s_df = pd.read_csv(csv_p, usecols=lambda c: c == "SKU", dtype=str, keep_default_na=False)
            if "SKU" in s_df.columns:
                nums = pd.to_numeric(s_df["SKU"], errors="coerce").dropna()
                if not nums.empty:
                    max_sku = max(max_sku, int(nums.max()))
        except Exception:
            pass

    # Cross-check live SQLite scan queue `scan_card_items.preassigned_sku` (read-safe WAL)
    try:
        import sqlite3
        from Core.global_scan_queue import resolve_queue_db_path

        q_db = resolve_queue_db_path(None)
        if q_db and Path(q_db).is_file():
            q_uri = f"file:{Path(q_db).resolve().as_posix()}?mode=ro"
            q_conn = sqlite3.connect(q_uri, uri=True, timeout=5.0)
            try:
                q_conn.execute("PRAGMA query_only=ON;")
                q_conn.execute("PRAGMA busy_timeout=5000;")
                has_tbl = q_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_card_items'"
                ).fetchone()
                if has_tbl is not None:
                    row_max = q_conn.execute(
                        "SELECT MAX(CAST(preassigned_sku AS INTEGER)) FROM scan_card_items "
                        "WHERE preassigned_sku GLOB '[0-9]*'"
                    ).fetchone()
                    if row_max and row_max[0] is not None:
                        max_sku = max(max_sku, int(row_max[0]))
            finally:
                q_conn.close()
    except Exception:
        pass

    eff_rev_dir = _resolve_live_reviewed_cards_dir_db()
    if include_reviewed_images and eff_rev_dir.exists():
        sku_re = re.compile(r"_\[(\d{7})\]_[FB]\.(?:jpe?g|png)$", re.IGNORECASE)
        for p in iter_reviewed_card_images(eff_rev_dir, skip_corner_sheets=True):
            m = sku_re.search(p.name)
            if m:
                max_sku = max(max_sku, int(m.group(1)))

    return max_sku


def get_next_sku_int() -> int:
    """Read-only peek of the next available 7-digit SKU across persisted counter, Inventory, Batches, and _My_Collection."""
    ensure_directories()
    persisted_max = _read_persisted_sku_high_water()
    disk_max = _scan_disk_max_sku_int(include_reviewed_images=True)
    return max(SKU_START, persisted_max + 1, disk_max + 1)


def reserve_next_sku_int(count: int = 1) -> int:
    """
    Atomically reserves `count` strictly unique, monotonically increasing 7-digit SKU(s)
    across concurrent worker processes using `interprocess_file_lock` + a persisted
    high-water counter (`SKU_COUNTER_FILE`) cross-checked against live `Inventory.csv`
    and staged batch manifests. Returns the first reserved integer SKU.
    """
    ensure_directories()
    n_reserve = max(1, int(count or 1))
    counter_file = _get_sku_counter_file()
    counter_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = counter_file.with_suffix(".json.lock")
    with interprocess_file_lock(lock_path, timeout=30.0):
        counter_existed = counter_file.exists()
        persisted_max = _read_persisted_sku_high_water()
        # Full image scan on first initialization; fast CSV/manifest scan on every reservation
        disk_max = _scan_disk_max_sku_int(include_reviewed_images=not counter_existed)
        base_max = max(SKU_START - 1, persisted_max, disk_max)
        first_sku = base_max + 1
        new_high_water = base_max + n_reserve
        atomic_write_text(
            counter_file,
            json.dumps(
                {
                    "last_reserved_sku": int(new_high_water),
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "pid": os.getpid(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return int(first_sku)


def reserve_next_sku_str() -> str:
    """Atomically reserves and returns a single zero-padded 7-digit SKU string."""
    return f"{reserve_next_sku_int(1):07d}"


def assign_missing_skus(df: pd.DataFrame) -> pd.DataFrame:
    """Assigns sequential 7-digit SKUs to any rows in df missing a valid SKU."""
    if df is None or df.empty:
        return df
    if "SKU" in df.columns:
        sku_series = df["SKU"].astype(str).str.strip()
        if sku_series.str.fullmatch(r"\d{7,}").all() and not sku_series.duplicated().any():
            return df

    out = df.copy()
    if "SKU" not in out.columns:
        out["SKU"] = ""

    existing_valid: set[str] = set()
    needs_sku_indices = []
    max_in_df = SKU_START - 1
    for idx, v in out["SKU"].items():
        s = str(v).strip()
        if s.isdigit() and int(s) >= SKU_START:
            val_i = int(s)
            max_in_df = max(max_in_df, val_i)
            if s in existing_valid:
                needs_sku_indices.append(idx)
            else:
                existing_valid.add(s)
                out.at[idx, "SKU"] = s
        else:
            needs_sku_indices.append(idx)

    if not needs_sku_indices:
        return out

    reserved_first = reserve_next_sku_int(len(needs_sku_indices))
    next_val = max(reserved_first, max_in_df + 1)
    assigned_max = max_in_df
    for idx in needs_sku_indices:
        while f"{next_val:07d}" in existing_valid:
            next_val += 1
        sku_str = f"{next_val:07d}"
        out.at[idx, "SKU"] = sku_str
        existing_valid.add(sku_str)
        assigned_max = max(assigned_max, next_val)
        next_val += 1

    # Ensure persisted `.sku_counter.json` high-water mark never lags behind `assigned_max`
    counter_file = _get_sku_counter_file()
    lock_path = counter_file.with_suffix(".json.lock")
    try:
        with interprocess_file_lock(lock_path, timeout=15.0):
            cur_hw = _read_persisted_sku_high_water()
            if assigned_max > cur_hw:
                atomic_write_text(
                    counter_file,
                    json.dumps(
                        {
                            "last_reserved_sku": int(assigned_max),
                            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "pid": os.getpid(),
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
    except Exception:
        pass

    return out


_EMBEDDED_BRACKET_SKU_RE = re.compile(r"\[(\d{5,12})\]")
_EMBEDDED_PLAIN_SKU_SIDE_RE = re.compile(r"(?:^|_)(\d{5,12})_([FBC])\.[A-Za-z0-9]+$", re.IGNORECASE)


def _skus_equal(sku_a: str, sku_b: str) -> bool:
    a = str(sku_a or "").strip()
    b = str(sku_b or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    if a.isdigit() and b.isdigit():
        return int(a) == int(b)
    return False


def _extract_embedded_skus_from_filename(path_or_name: Path | str) -> list[str]:
    """Extracts all explicit `[digits]` or `_digits_{F|B|C}` SKU tokens embedded in a card image filename."""
    fn = Path(str(path_or_name or "")).name
    if not fn:
        return []
    found: list[str] = []
    parsed = parse_unified_card_filename(fn)
    if isinstance(parsed, dict) and not parsed.get("is_template"):
        id_tag = str(parsed.get("id_tag") or "").strip()
        if id_tag.isdigit():
            found.append(id_tag)
    for m_tok in _EMBEDDED_BRACKET_SKU_RE.findall(fn):
        if m_tok not in found:
            found.append(m_tok)
    m_plain = _EMBEDDED_PLAIN_SKU_SIDE_RE.search(fn)
    if m_plain and m_plain.group(1) not in found:
        found.append(m_plain.group(1))
    return found


def _file_allowed_for_sku(path_or_name: Path | str, row_sku: str) -> bool:
    """
    HARD GUARD: If a filename embeds ANY `[OTHER_SKU]` token that differs from `row_sku`,
    returns False so `sync_inventory_copy_numbers_and_files` NEVER matches, claims, or
    renames another SKU's image file onto `row_sku`.
    """
    target_sku = str(row_sku or "").strip()
    embedded = _extract_embedded_skus_from_filename(path_or_name)
    if not embedded:
        return True
    if not target_sku:
        return False
    return all(_skus_equal(tok, target_sku) for tok in embedded)


def _index_reviewed_cards_by_sku(*, include_corner_sheets: bool = True) -> dict[tuple[str, str], Path]:
    """Builds a fast lookup {(sku_str, side_tag): Path} across all image files (.jpg/.jpeg/.png) in _Cards."""
    index_map: dict[tuple[str, str], Path] = {}
    if not REVIEWED_CARDS_DIR.exists():
        return index_map
    pat = re.compile(r"_\[(\d{5,12})\]_([FBC])\.(?:jpe?g|png)$", re.IGNORECASE)
    for p in iter_reviewed_card_images(REVIEWED_CARDS_DIR, skip_corner_sheets=not include_corner_sheets):
        m = pat.search(p.name)
        if m:
            raw_sk = m.group(1)
            side_u = m.group(2).upper()
            if not _file_allowed_for_sku(p.name, raw_sk):
                continue
            for sk_var in ({raw_sk, f"{int(raw_sk):07d}"} if raw_sk.isdigit() else {raw_sk}):
                key = (sk_var, side_u)
                existing = index_map.get(key)
                if existing is None or (p.suffix.lower() == ".png" and existing.suffix.lower() != ".png"):
                    index_map[key] = p
    return index_map


def _locate_card_image_in_repository(
    old_filename: str,
    sku_str: str,
    side_tag: str,
    candidate_sets: list[str],
    sku_file_index: dict[tuple[str, str], Path],
) -> Optional[Path]:
    """
    Finds a physical card image (.jpg/.jpeg/.png) in _Cards by exact set folder path or by SKU,
    strictly rejecting any candidate file whose filename embeds a DIFFERENT `[OTHER_SKU]` token.
    """
    if old_filename and _file_allowed_for_sku(old_filename, sku_str):
        old_p = Path(old_filename)
        old_suf = old_p.suffix.lower()
        for s_name in candidate_sets:
            if not s_name:
                continue
            s_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(s_name)
            cand_p = s_dir / old_p.name
            if cand_p.exists() and _file_allowed_for_sku(cand_p.name, sku_str):
                return cand_p
            if old_suf in _CARD_IMAGE_EXTENSIONS:
                for alt_ext in (".png", ".jpg", ".jpeg"):
                    if alt_ext == old_suf:
                        continue
                    alt_p = s_dir / f"{old_p.stem}{alt_ext}"
                    if alt_p.exists() and _file_allowed_for_sku(alt_p.name, sku_str):
                        return alt_p
    for sk_key in ({sku_str, f"{int(sku_str):07d}"} if str(sku_str or "").isdigit() else {sku_str}):
        if (sk_key, side_tag.upper()) in sku_file_index:
            p = sku_file_index[(sk_key, side_tag.upper())]
            if p.exists() and _file_allowed_for_sku(p.name, sku_str):
                return p
    return None


def resolve_template_reference_paths(
    set_name: str,
    subset_name: str,
    card_number: str,
) -> dict:
    """
    Looks up the matching Front (`_F.jpg`) and Back (`_B.jpg`) template reference images
    in `D:\\Tabulas Set Library` (`REFERENCE_TEMPLATES_DIR`) for `(set_name, subset_name, card_number)`.
    """
    empty_res = {
        "front_rel": "",
        "back_rel": "",
        "front_abs": "",
        "back_abs": "",
        "match_kind": "none",
        "cid_tag": "",
    }
    set_name = normalize_set_name(set_name)
    if not set_name:
        return empty_res

    ref_dirs = (
        _cfg.get_reference_templates_read_dirs()
        if hasattr(_cfg, "get_reference_templates_read_dirs") and Path(REFERENCE_TEMPLATES_DIR) == Path(getattr(_cfg, "REFERENCE_TEMPLATES_DIR", REFERENCE_TEMPLATES_DIR))
        else [REFERENCE_TEMPLATES_DIR]
    )
    s_dir = None
    matched_ref_root = REFERENCE_TEMPLATES_DIR
    target_s_key = canonical_set_key(set_name)
    sanitized_sn = sanitize_filename_part(set_name)
    for r_root in ref_dirs:
        if not r_root.exists():
            continue
        cand = r_root / sanitized_sn
        if not cand.exists() or not cand.is_dir():
            cand = next(
                (
                    d for d in r_root.iterdir()
                    if d.is_dir()
                    and d.name.lower() not in ("logs", "reports", ".verified_backups")
                    and canonical_set_key(d.name.replace("_", " ")) == target_s_key
                ),
                None,
            )
        if cand is not None and cand.exists():
            s_dir = cand
            matched_ref_root = r_root
            break
    if s_dir is None or not s_dir.exists():
        return empty_res

    target_sub_canon = canonical_subset_key(subset_name or "Base", set_name)
    target_cnum_norm = norm(str(card_number or "").lstrip("#"))

    exact_f: Optional[Path] = None
    exact_b: Optional[Path] = None
    exact_cid = ""

    exemplar_f: Optional[Path] = None
    exemplar_b: Optional[Path] = None
    exemplar_cid = ""

    for img_p in sorted(p for p in s_dir.iterdir() if _is_card_image_file(p, skip_corner_sheets=True)):
        parsed = parse_unified_card_filename(img_p.name)
        if not parsed:
            continue
        sub_c = canonical_subset_key(parsed["subset"], set_name)
        if sub_c != target_sub_canon:
            continue
        cn_n = norm(parsed["card_number"])
        side_c = parsed["side"]
        id_tag = parsed["id_tag"]

        if target_cnum_norm and cn_n == target_cnum_norm:
            if side_c == "F" and exact_f is None:
                exact_f = img_p
                exact_cid = id_tag
            elif side_c == "B" and exact_b is None:
                exact_b = img_p
                if not exact_cid:
                    exact_cid = id_tag
        else:
            if side_c == "F" and exemplar_f is None:
                exemplar_f = img_p
                exemplar_cid = id_tag
            elif side_c == "B" and exemplar_b is None:
                exemplar_b = img_p
                if not exemplar_cid:
                    exemplar_cid = id_tag

        if exact_f is not None and exact_b is not None:
            break

    base_canon = canonical_subset_key("Base", set_name)
    allow_exemplar = target_sub_canon != base_canon
    chosen_f = exact_f or (exemplar_f if allow_exemplar else None)
    chosen_b = exact_b or (exemplar_b if (exact_f is None and allow_exemplar) else None)
    match_kind = "exact_card" if (exact_f is not None or exact_b is not None) else (
        "subset_exemplar" if (exemplar_f is not None or exemplar_b is not None) else "none"
    )
    chosen_cid = exact_cid or exemplar_cid

    front_rel = chosen_f.relative_to(matched_ref_root).as_posix() if chosen_f else ""
    back_rel = chosen_b.relative_to(matched_ref_root).as_posix() if chosen_b else ""

    return {
        "front_rel": front_rel,
        "back_rel": back_rel,
        "front_abs": str(chosen_f) if chosen_f else "",
        "back_abs": str(chosen_b) if chosen_b else "",
        "match_kind": match_kind,
        "cid_tag": chosen_cid,
    }


_COPY_SYNC_LOCK = threading.Lock()
_COPY_SYNC_LAST_SIG: Any = None
_COPY_SYNC_LAST_TS: float = 0.0


def _compute_copy_sync_signature(df: pd.DataFrame) -> tuple[int, int]:
    """Fast hash over identity & image-filename columns for Copy_Number single-flight cooldown."""
    if df is None or df.empty:
        return (0, 0)
    cols = [
        c for c in (
            "SKU", "Set", "Subset", "Card Number", "Player",
            "Is_Graded", "Grading_Company", "Graded_Grade", "Grade_Score",
            "Front_File", "Back_File", "Corners_File",
        )
        if c in df.columns
    ]
    if not cols:
        return (len(df), 0)
    try:
        h = int(pd.util.hash_pandas_object(df[cols].fillna("").astype(str), index=False).sum())
    except Exception:
        h = hash(tuple(df[cols].fillna("").astype(str).itertuples(index=False, name=None)))
    return (len(df), h)


def sync_inventory_copy_numbers_and_files(
    inv_df: pd.DataFrame,
    previous_inv_df: Optional[pd.DataFrame] = None,
    *,
    cooldown_sec: float = 30.0,
    force: bool = False,
    scoped_skus: Optional[Any] = None,
) -> tuple[pd.DataFrame, int]:
    """
    Recalculates sequential Copy_Number (1, 2, 3...) for every card in inv_df and
    automatically renames/moves linked _F.jpg, _B.jpg, and _C.jpg files inside _Cards/<Set>/.
    Protected by single-flight + signature cooldown so duplicate back-to-back saves
    (or non-identity edits) never stall the server across 11k+ SKUs.
    When `scoped_skus` is provided, performs an O(K) scoped Copy_Number assignment
    for only those SKUs without full-collection rglob("*") or cooldown skipping.
    """
    global _COPY_SYNC_LAST_SIG, _COPY_SYNC_LAST_TS
    if inv_df is None or inv_df.empty:
        return inv_df, 0

    ensure_directories()
    scoped_set = {str(s).strip() for s in (scoped_skus or []) if str(s).strip()}
    if scoped_set:
        from Core.config import canonical_subset_key, norm as _cfg_norm

        out = assign_missing_skus(inv_df.fillna("").copy())
        n_rows = len(out)
        skus = [str(x).strip() for x in (out["SKU"].tolist() if "SKU" in out.columns else [""] * n_rows)]
        sets = out["Set"].tolist() if "Set" in out.columns else [""] * n_rows
        subs = out["Subset"].tolist() if "Subset" in out.columns else ["Base"] * n_rows
        cns = out["Card Number"].tolist() if "Card Number" in out.columns else [""] * n_rows
        plrs = out["Player"].tolist() if "Player" in out.columns else [""] * n_rows
        isgr = out["Is_Graded"].tolist() if "Is_Graded" in out.columns else [""] * n_rows
        gcmp = out["Grading_Company"].tolist() if "Grading_Company" in out.columns else [""] * n_rows
        ggrd = out["Graded_Grade"].tolist() if "Graded_Grade" in out.columns else [""] * n_rows
        copies = [str(x) for x in (out["Copy_Number"].tolist() if "Copy_Number" in out.columns else [""] * n_rows)]

        def _row_dkey(idx: int) -> tuple[str, str, str, str, str]:
            ns = normalize_set_name(sets[idx] or "")
            sub_k = canonical_subset_key(str(subs[idx] or "Base"), ns)
            cn_k = _cfg_norm(str(cns[idx] or "").lstrip("#"))
            pl_k = _cfg_norm(str(plrs[idx] or ""))
            is_g = str(isgr[idx] or "").strip().lower() == "true"
            gr_k = (
                f"{str(gcmp[idx] or '').strip().upper()}:{str(ggrd[idx] or '').strip().upper()}"
                if is_g
                else "RAW"
            )
            return (ns, sub_k, cn_k, pl_k, gr_k)

        scoped_indices: list[int] = []
        scoped_keys: dict[int, tuple[str, str, str, str, str]] = {}
        touched_counts: dict[tuple[str, str, str, str, str], int] = {}
        for idx, sku_val in enumerate(skus):
            if sku_val in scoped_set:
                dk = _row_dkey(idx)
                scoped_indices.append(idx)
                scoped_keys[idx] = dk
                touched_counts.setdefault(dk, 0)

        if touched_counts:
            for idx, sku_val in enumerate(skus):
                if sku_val not in scoped_set:
                    dk = _row_dkey(idx)
                    if dk in touched_counts:
                        touched_counts[dk] += 1
            for idx in scoped_indices:
                dk = scoped_keys[idx]
                touched_counts[dk] += 1
                copies[idx] = str(touched_counts[dk])
            out["Copy_Number"] = copies

        out = normalize_print_label_df(out)
        return out, 0

    with _COPY_SYNC_LOCK:
        cur_sig = _compute_copy_sync_signature(inv_df)
        now_m = time.monotonic()
        if (
            not force
            and _COPY_SYNC_LAST_SIG is not None
            and cur_sig == _COPY_SYNC_LAST_SIG
            and (now_m - _COPY_SYNC_LAST_TS) < float(cooldown_sec)
        ):
            return inv_df, 0

        if not force and previous_inv_df is not None and not previous_inv_df.empty:
            if _compute_copy_sync_signature(previous_inv_df) == cur_sig:
                _COPY_SYNC_LAST_SIG = cur_sig
                _COPY_SYNC_LAST_TS = now_m
                return inv_df, 0

        bg_rid = ""
        try:
            from Core.maintenance_scheduler import register_background_task, finish_background_task

            bg_rid = register_background_task(
                task_id="sync_copy_numbers",
                job_type="sync_copy_numbers",
                title=f"Syncing Copy_Number ({len(inv_df):,} SKUs)",
                icon="🔢",
                trigger="background",
                detail=f"Syncing Copy_Number & verifying filenames across {len(inv_df):,} SKU(s)...",
            )
        except Exception:
            bg_rid = ""
        try:
            res_df, renamed_cnt = _sync_inventory_copy_numbers_and_files_inner(inv_df, previous_inv_df=previous_inv_df)
            _COPY_SYNC_LAST_SIG = _compute_copy_sync_signature(res_df)
            _COPY_SYNC_LAST_TS = time.monotonic()
            if bg_rid:
                try:
                    finish_background_task(
                        bg_rid,
                        status="COMPLETED",
                        detail=f"Synced {len(res_df):,} SKU(s), {renamed_cnt} renamed.",
                    )
                except Exception:
                    pass
            return res_df, renamed_cnt
        except Exception as exc:
            if bg_rid:
                try:
                    finish_background_task(bg_rid, status="FAILED", error_msg=str(exc))
                except Exception:
                    pass
            raise


def rename_scoped_inventory_card_files(
    rename_specs: list[dict[str, Any]],
) -> tuple[int, dict[str, dict[str, str]]]:
    """
    O(K) lock-free scoped image rename helper for single-SKU and small batch edits.
    NEVER calls `_index_reviewed_cards_by_sku()` or `rglob("*")` across the full
    `_My_Collection` directory tree — looks up ONLY each target SKU's known filenames
    inside its `old_set` / `new_set` subfolder.

    Returns `(renamed_count, path_updates_by_sku)` where each entry in
    `path_updates_by_sku[sku]` contains only the updated filename columns
    (`Front_File`, `Back_File`, `Corners_File`, and/or `Matched_Template_Front`,
    `Matched_Template_Back`).
    """
    if not rename_specs:
        return 0, {}
    ensure_directories()
    renamed_count = 0
    path_updates: dict[str, dict[str, str]] = {}

    for spec in rename_specs:
        if not isinstance(spec, dict):
            continue
        sku_str = str(spec.get("sku") or "").strip()
        if not sku_str:
            continue
        old_set = normalize_set_name(spec.get("old_set") or spec.get("new_set") or "") or "Unknown_Set"
        new_set = normalize_set_name(spec.get("new_set") or old_set) or "Unknown_Set"
        sub_name = str(spec.get("subset") or "Base").strip() or "Base"
        cnum_str = str(spec.get("card_number") or "0").strip().lstrip("#") or "0"
        player_name = str(spec.get("player") or "Unknown Player").strip() or "Unknown Player"

        old_f_raw = str(spec.get("front_file") or "").strip()
        old_b_raw = str(spec.get("back_file") or "").strip()
        old_c_raw = str(spec.get("corners_file") or "").strip()
        old_f = old_f_raw if _file_allowed_for_sku(old_f_raw, sku_str) else ""
        old_b = old_b_raw if _file_allowed_for_sku(old_b_raw, sku_str) else ""
        old_c = old_c_raw if _file_allowed_for_sku(old_c_raw, sku_str) else ""

        updates_for_sku: dict[str, str] = {}
        if old_f_raw and not old_f:
            updates_for_sku["Front_File"] = ""
        if old_b_raw and not old_b:
            updates_for_sku["Back_File"] = ""
        if old_c_raw and not old_c:
            updates_for_sku["Corners_File"] = ""

        # Refresh matched template refs on identity change
        if spec.get("identity_changed"):
            try:
                tmpl_ref = resolve_template_reference_paths(new_set, sub_name, cnum_str)
                updates_for_sku["Matched_Template_Front"] = str(tmpl_ref.get("front_rel") or "")
                updates_for_sku["Matched_Template_Back"] = str(tmpl_ref.get("back_rel") or "")
            except Exception:
                pass

        if not (old_f or old_b or old_c):
            if updates_for_sku:
                path_updates[sku_str] = updates_for_sku
            continue

        candidate_dirs: list[Path] = []
        seen_dirs: set[str] = set()
        for sn in (old_set, new_set):
            d_cand = REVIEWED_CARDS_DIR / sanitize_filename_part(sn)
            dk = os.path.normcase(str(d_cand))
            if dk not in seen_dirs:
                seen_dirs.add(dk)
                candidate_dirs.append(d_cand)

        def _find_known_file(fname: str) -> Optional[Path]:
            if not fname or not _file_allowed_for_sku(fname, sku_str):
                return None
            for cd in candidate_dirs:
                p = cd / fname
                if p.is_file():
                    return p
            return None

        src_f = _find_known_file(old_f)
        src_b = _find_known_file(old_b)
        src_c = _find_known_file(old_c)

        f_ext = _extract_card_image_ext(src_f.name if src_f is not None else old_f)
        b_ext = _extract_card_image_ext(src_b.name if src_b is not None else (old_b or f_ext))
        new_f, new_b, new_c = build_card_image_filenames(
            new_set, sub_name, cnum_str, player_name, sku_str, ext=f_ext
        )
        if b_ext != f_ext:
            _, new_b, _ = build_card_image_filenames(
                new_set, sub_name, cnum_str, player_name, sku_str, ext=b_ext
            )
        target_set_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(new_set)

        card_renamed = False
        for src_path, new_fname, side_tag, col_name, old_val in (
            (src_f, new_f, "F", "Front_File", old_f),
            (src_b, new_b, "B", "Back_File", old_b),
            (src_c, new_c, "C", "Corners_File", old_c),
        ):
            if src_path is not None and src_path.exists():
                if not _file_allowed_for_sku(src_path.name, sku_str):
                    continue
                target_set_dir.mkdir(parents=True, exist_ok=True)
                if os.name == "nt" and target_set_dir.name != src_path.parent.name and target_set_dir.name.lower() == src_path.parent.name.lower():
                    try:
                        case_safe_rename_path(src_path.parent, target_set_dir)
                    except OSError:
                        pass
                dst_path = target_set_dir / new_fname
                needs_move = (src_path.resolve() != dst_path.resolve()) or (src_path.name != dst_path.name)
                if needs_move:
                    moved_ok = False
                    if os.name == "nt" and src_path.parent.resolve() == dst_path.parent.resolve() and src_path.name.lower() == dst_path.name.lower():
                        try:
                            moved_ok = case_safe_rename_path(src_path, dst_path)
                        except OSError:
                            moved_ok = False
                    else:
                        moved_ok = _safe_move_file(src_path, dst_path)
                    if moved_ok:
                        card_renamed = True
                        if side_tag in ("F", "B"):
                            try:
                                _carry_raw_original_image(
                                    src_path.parent,
                                    src_path.name,
                                    target_set_dir,
                                    new_fname,
                                    move_file=True,
                                )
                            except Exception:
                                pass
                        updates_for_sku[col_name] = new_fname
            elif old_val and ((not is_card_graded(spec)) if side_tag == "C" else True):
                if old_val != new_fname:
                    updates_for_sku[col_name] = new_fname

        if is_card_graded(spec) and old_c:
            updates_for_sku["Corners_File"] = ""

        if card_renamed:
            renamed_count += 1
        if updates_for_sku:
            path_updates[sku_str] = updates_for_sku

    return renamed_count, path_updates


def _sync_inventory_copy_numbers_and_files_inner(
    inv_df: pd.DataFrame,
    previous_inv_df: Optional[pd.DataFrame] = None,
) -> tuple[pd.DataFrame, int]:
    out = assign_missing_skus(inv_df.fillna("").copy())

    prev_by_sku = {}
    if previous_inv_df is not None and not previous_inv_df.empty and "SKU" in previous_inv_df.columns:
        prev_by_sku = {str(r["SKU"]).strip(): r.to_dict() for _, r in previous_inv_df.iterrows()}

    sku_file_index = _index_reviewed_cards_by_sku()
    copy_counts: dict[tuple[str, str, str, str, tuple[str, str, str]], int] = defaultdict(int)
    renamed_sets_count = 0
    copy_changed_count = 0

    log_action_detail(
        f"Syncing Copy_Number & verifying _Cards filenames across {len(out)} inventory SKU(s)...",
        monitor_title="Syncing Inventory Copy #s & Filenames",
        current=0,
        total=len(out),
        status="RUNNING",
    )

    for idx, row in out.iterrows():
        sku_str = str(row.get("SKU", "")).strip()
        set_name = normalize_set_name(row.get("Set", "")) or "Unknown_Set"
        sub_name = str(row.get("Subset", "Base")).strip() or "Base"
        cnum_str = str(row.get("Card Number", "0")).strip().lstrip("#") or "0"
        player_name = str(row.get("Player", "Unknown Player")).strip() or "Unknown Player"
        old_copy_str = str(row.get("Copy_Number", "1")).strip()

        out.at[idx, "Set"] = set_name
        out.at[idx, "Subset"] = sub_name
        out.at[idx, "Card Number"] = cnum_str
        out.at[idx, "Player"] = player_name
        out.at[idx, "Print Run"] = format_print_run(row.get("Print Run", ""))

        design_key = (
            norm(set_name),
            canonical_subset_key(sub_name, set_name),
            norm(cnum_str),
            norm(player_name),
            graded_group_key(row),
        )
        copy_counts[design_key] += 1
        new_copy_str = str(copy_counts[design_key])
        out.at[idx, "Copy_Number"] = new_copy_str
        if old_copy_str != new_copy_str:
            copy_changed_count += 1

        prev_row = prev_by_sku.get(sku_str, {})
        old_set = normalize_set_name(prev_row.get("Set", set_name))
        old_sub = str(prev_row.get("Subset", sub_name)).strip() or "Base"
        old_cnum = str(prev_row.get("Card Number", cnum_str)).strip().lstrip("#") or "0"
        old_f_raw = str(prev_row.get("Front_File") or row.get("Front_File") or "").strip()
        old_b_raw = str(prev_row.get("Back_File") or row.get("Back_File") or "").strip()
        old_c_raw = str(prev_row.get("Corners_File") or row.get("Corners_File") or "").strip()
        # HARD GUARD: Strip any foreign `[OTHER_SKU]` file reference before locating or renaming
        old_f = old_f_raw if _file_allowed_for_sku(old_f_raw, sku_str) else ""
        old_b = old_b_raw if _file_allowed_for_sku(old_b_raw, sku_str) else ""
        old_c = old_c_raw if _file_allowed_for_sku(old_c_raw, sku_str) else ""
        if old_f_raw and not old_f:
            out.at[idx, "Front_File"] = ""
        if old_b_raw and not old_b:
            out.at[idx, "Back_File"] = ""
        if old_c_raw and not old_c:
            out.at[idx, "Corners_File"] = ""

        # Re-resolve Set Library reference template paths whenever card identity changes
        if prev_row and (old_set != set_name or old_sub != sub_name or old_cnum != cnum_str):
            tmpl_ref = resolve_template_reference_paths(set_name, sub_name, cnum_str)
            out.at[idx, "Matched_Template_Front"] = tmpl_ref.get("front_rel", "")
            out.at[idx, "Matched_Template_Back"] = tmpl_ref.get("back_rel", "")

        has_linked_files = bool(
            old_f
            or old_b
            or old_c
            or (sku_str, "F") in sku_file_index
            or (sku_str, "B") in sku_file_index
            or (sku_str, "C") in sku_file_index
        )
        if not has_linked_files:
            continue

        src_f = _locate_card_image_in_repository(old_f, sku_str, "F", [old_set, set_name], sku_file_index)
        src_b = _locate_card_image_in_repository(old_b, sku_str, "B", [old_set, set_name], sku_file_index)
        src_c = _locate_card_image_in_repository(old_c, sku_str, "C", [old_set, set_name], sku_file_index)

        f_ext = _extract_card_image_ext(src_f.name if src_f is not None else old_f)
        b_ext = _extract_card_image_ext(src_b.name if src_b is not None else (old_b or f_ext))
        new_f, new_b, new_c = build_card_image_filenames(
            set_name, sub_name, cnum_str, player_name, sku_str, ext=f_ext
        )
        if b_ext != f_ext:
            _, new_b, _ = build_card_image_filenames(
                set_name, sub_name, cnum_str, player_name, sku_str, ext=b_ext
            )
        target_set_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(set_name)

        card_renamed = False
        for src_path, new_fname, side_tag in (
            (src_f, new_f, "F"),
            (src_b, new_b, "B"),
            (src_c, new_c, "C"),
        ):
            if src_path is not None and src_path.exists():
                # HARD GUARD: Never claim or rename a disk file tagged with a different SKU!
                if not _file_allowed_for_sku(src_path.name, sku_str):
                    continue
                target_set_dir.mkdir(parents=True, exist_ok=True)
                if os.name == "nt" and target_set_dir.name != src_path.parent.name and target_set_dir.name.lower() == src_path.parent.name.lower():
                    try:
                        case_safe_rename_path(src_path.parent, target_set_dir)
                    except OSError:
                        pass
                dst_path = target_set_dir / new_fname
                needs_move = (src_path.resolve() != dst_path.resolve()) or (src_path.name != dst_path.name)
                if needs_move:
                    moved_ok = False
                    if os.name == "nt" and src_path.parent.resolve() == dst_path.parent.resolve() and src_path.name.lower() == dst_path.name.lower():
                        try:
                            moved_ok = case_safe_rename_path(src_path, dst_path)
                        except OSError:
                            moved_ok = False
                    else:
                        moved_ok = _safe_move_file(src_path, dst_path)
                    if moved_ok:
                        sku_file_index[(sku_str, side_tag)] = dst_path
                        card_renamed = True
                        if side_tag in ("F", "B"):
                            _carry_raw_original_image(
                                src_path.parent,
                                src_path.name,
                                target_set_dir,
                                new_fname,
                                move_file=True,
                            )

        if card_renamed or (old_f, old_b, old_c) != (new_f, new_b, new_c):
            renamed_sets_count += 1

        if src_f is not None or old_f or (sku_str, "F") in sku_file_index:
            out.at[idx, "Front_File"] = new_f
        if src_b is not None or old_b or (sku_str, "B") in sku_file_index:
            out.at[idx, "Back_File"] = new_b
        if is_card_graded(row):
            out.at[idx, "Corners_File"] = ""
        elif src_c is not None or old_c or (sku_str, "C") in sku_file_index:
            out.at[idx, "Corners_File"] = new_c

    out = normalize_print_label_df(out)
    log_action_detail(
        f"Inventory sync complete: {len(out)} SKU(s) verified, {copy_changed_count} copy #s adjusted, {renamed_sets_count} image set(s) renamed.",
        monitor_title=f"Inventory Sync Complete ({renamed_sets_count} Renamed)",
        current=len(out),
        total=len(out),
        status="COMPLETED",
    )
    return out, renamed_sets_count


def delete_inventory_skus(
    skus_to_delete: list[str],
    delete_card_images: bool = False,
) -> dict:
    """Removes one or more SKUs from Inventory.csv and optionally deletes their images from _Cards."""
    inv_df = load_inventory_df()
    if inv_df.empty or not skus_to_delete:
        return {"deleted_rows": 0, "deleted_images": 0}

    del_set = {str(s).strip() for s in skus_to_delete if str(s).strip()}
    to_remove_df = inv_df[inv_df["SKU"].isin(del_set)]
    remaining_df = inv_df[~inv_df["SKU"].isin(del_set)].reset_index(drop=True)

    deleted_imgs = 0
    for _, r in to_remove_df.iterrows():
        if delete_card_images:
            s_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(normalize_set_name(r.get("Set", "")))
            for col in ("Front_File", "Back_File", "Corners_File"):
                fn = str(r.get(col, "")).strip()
                if fn and (s_dir / fn).exists():
                    try:
                        _clear_readonly_flag(s_dir / fn)
                        (s_dir / fn).unlink()
                        deleted_imgs += 1
                    except Exception:
                        pass

    remaining_df, _ = sync_inventory_copy_numbers_and_files(remaining_df, previous_inv_df=inv_df)
    save_inventory_df(remaining_df)
    return {"deleted_rows": len(to_remove_df), "deleted_images": deleted_imgs}


# ==============================================================================
# 4. EXISTING COPY COUNTER & BATCH DISCOVERY
# ==============================================================================
_INV_COPY_COUNT_CACHE: dict[str, Any] = {"sig": None, "counts": {}}


def _resolve_live_reviewed_cards_dir_db() -> Path:
    """Returns canonical live `REVIEWED_CARDS_DIR` (`_My_Collection`), honoring monkeypatches & env overrides."""
    import Core.config as _cfg_live_db

    init_v24_rc = getattr(_cfg_live_db, "_INITIAL_SET_LIBRARY_ROOT", Path("__none__")) / "_My_Collection"
    init_leg_rc = getattr(_cfg_live_db, "_INITIAL_BASE_DIR", Path("__none__")) / "_Cards"
    if Path(REVIEWED_CARDS_DIR) not in (init_v24_rc, init_leg_rc):
        return Path(REVIEWED_CARDS_DIR)
    if hasattr(_cfg_live_db, "get_live_reviewed_cards_dir"):
        return Path(_cfg_live_db.get_live_reviewed_cards_dir())
    return Path(REVIEWED_CARDS_DIR)


def get_live_inventory_csv_path() -> Path:
    """Returns the canonical live `Inventory.csv` path, honoring monkeypatches on `Core.database.INVENTORY_FILE` or `Core.config.INVENTORY_FILE` and `CARDS_BASE_DIR` overrides."""
    import Core.config as _cfg_live_db

    db_cur = Path(INVENTORY_FILE)
    db_init = Path(_INITIAL_INVENTORY_FILE)
    if db_cur != db_init:
        return db_cur
    cfg_cur = Path(getattr(_cfg_live_db, "INVENTORY_FILE", db_cur))
    cfg_init = Path(getattr(_cfg_live_db, "_INITIAL_INVENTORY_FILE", db_init))
    if cfg_cur != cfg_init:
        return cfg_cur
    if hasattr(_cfg_live_db, "get_live_inventory_file"):
        return Path(_cfg_live_db.get_live_inventory_file())
    return db_cur


def get_existing_copy_counts_batch() -> dict[tuple[str, str, str, str], int]:
    """
    Returns an mtime-cached mapping of `(norm(Set), canonical_subset_key(Subset, Set),
    norm(Card_Number), norm(Player)) -> existing raw copy count` from `Inventory.csv`
    in a single O(M) pass so `flush_batch_outputs_from_queue` never does per-row CSV/disk I/O.
    """
    inv_p = get_live_inventory_csv_path()
    if not inv_p.is_file():
        return {}
    try:
        st = inv_p.stat()
        sig = (str(inv_p), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return {}

    if _INV_COPY_COUNT_CACHE.get("sig") == sig and isinstance(_INV_COPY_COUNT_CACHE.get("counts"), dict):
        return _INV_COPY_COUNT_CACHE["counts"]

    counts: dict[tuple[str, str, str, str], int] = {}
    try:
        inv_df = pd.read_csv(inv_p, dtype=str, keep_default_na=False)
        if not inv_df.empty and "Set" in inv_df.columns:
            c_col = "Card Number" if "Card Number" in inv_df.columns else "Card_Number"
            s_col = "Subset" if "Subset" in inv_df.columns else "Subset_Parallel"
            for _, row in inv_df.iterrows():
                if graded_group_key(row)[0] == "GRADED":
                    continue
                s_v = normalize_set_name(row.get("Set", ""))
                sub_v = row.get(s_col, "")
                cn_v = str(row.get(c_col, "") or "").strip().lstrip("#")
                p_v = row.get("Player", "")
                key = (norm(s_v), canonical_subset_key(sub_v, s_v), norm(cn_v), norm(p_v))
                counts[key] = counts.get(key, 0) + 1
    except Exception:
        return {}

    _INV_COPY_COUNT_CACHE["sig"] = sig
    _INV_COPY_COUNT_CACHE["counts"] = counts
    return counts


def get_existing_copy_count(
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    graded_key: Optional[tuple[str, str, str]] = None,
    is_graded: bool = False,
    grading_company: str = "",
    graded_grade: str = "",
) -> int:
    """
    Counts how many physical copies of (Set, Subset, Card Number, Player, graded_group_key)
    already exist in Inventory or _Cards. Raw and Graded copies (and distinct company/grade
    combinations) are counted separately.
    """
    ensure_directories()
    set_name = normalize_set_name(set_name)
    cnum_clean = str(card_number or "").strip().lstrip("#")
    target_set_norm = norm(set_name)
    target_sub_canon = canonical_subset_key(subset_name, set_name)
    target_cnum_norm = norm(cnum_clean)
    target_plr_norm = norm(player_name)
    target_graded_key = (
        graded_key
        if graded_key is not None
        else graded_group_key(
            {
                "Is_Graded": is_graded,
                "Grading_Company": grading_company,
                "Graded_Grade": graded_grade,
            }
        )
    )

    inv_count = 0
    graded_skus_in_inv: set[str] = set()
    if INVENTORY_FILE.exists():
        try:
            inv_df = pd.read_csv(INVENTORY_FILE, dtype=str, keep_default_na=False)
            if not inv_df.empty and "Set" in inv_df.columns:
                c_col = "Card Number" if "Card Number" in inv_df.columns else "Card_Number"
                s_col = "Subset" if "Subset" in inv_df.columns else "Subset_Parallel"
                for _, row in inv_df.iterrows():
                    row_gkey = graded_group_key(row)
                    if row_gkey[0] == "GRADED":
                        row_sku = str(row.get("SKU", "")).strip()
                        if row_sku:
                            graded_skus_in_inv.add(row_sku)
                    s_v = row.get("Set", "")
                    sub_v = row.get(s_col, "")
                    cn_v = row.get(c_col, "")
                    p_v = row.get("Player", "")
                    if (
                        norm(s_v) == target_set_norm
                        and canonical_subset_key(sub_v, s_v) == target_sub_canon
                        and norm(str(cn_v).lstrip("#")) == target_cnum_norm
                        and norm(p_v) == target_plr_norm
                        and row_gkey == target_graded_key
                    ):
                        inv_count += 1
        except Exception:
            pass

    if target_graded_key[0] == "GRADED":
        return inv_count

    cards_dir_count = 0
    set_folder = REVIEWED_CARDS_DIR / sanitize_filename_part(set_name)
    if set_folder.exists():
        stem_prefix = build_card_image_stem(set_name, subset_name, cnum_clean, player_name)
        sku_re = re.compile(r"_\[(\d{7})\]_F\.(?:jpe?g|png)$", re.IGNORECASE)
        for p in set_folder.iterdir():
            if (
                _is_card_image_file(p, skip_corner_sheets=True)
                and p.stem.upper().endswith("_F")
                and p.name.startswith(stem_prefix)
            ):
                m_sku = sku_re.search(p.name)
                if m_sku and m_sku.group(1) in graded_skus_in_inv:
                    continue
                cards_dir_count += 1

    return max(inv_count, cards_dir_count)


def find_unarchived_scan_batches() -> list[tuple[str, Path, list[Path]]]:
    """
    Discovers all unarchived scanner PDF folders inside Incoming_Scans (or legacy Raw_Scans),
    returning [(batch_name, folder_path, [pdf_paths...]), ...].
    """
    ensure_directories()
    discovered = []
    seen_dirs = set()

    for root_scan_dir in (INPUT_PATH, FALLBACK_SCAN_PATH):
        if not root_scan_dir.exists():
            continue

        root_pdfs = sorted(root_scan_dir.glob("*.pdf"))
        if root_pdfs and root_scan_dir.resolve() not in seen_dirs:
            seen_dirs.add(root_scan_dir.resolve())
            b_name = f"Scans_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            discovered.append((b_name, root_scan_dir, root_pdfs))

        for sub in sorted(root_scan_dir.iterdir()):
            if not sub.is_dir() or sub.name.lower() == "archive":
                continue
            if sub.resolve() in seen_dirs:
                continue
            pdfs = sorted(sub.glob("*.pdf"))
            if pdfs:
                seen_dirs.add(sub.resolve())
                discovered.append((sub.name, sub, pdfs))

    return discovered


def list_uncommitted_batch_folders() -> list[Path]:
    """Returns all uncommitted processed batch folders containing Batch_Inventory_Manifest.csv."""
    ensure_directories()
    candidates = []
    for search_dir in (BATCHES_DIR, BASE_DIR / "Processed_Cards"):
        if not search_dir.exists():
            continue
        for d in search_dir.iterdir():
            if not d.is_dir() or d.name.lower() == "archive":
                continue
            if (d / "_COMMITTED.lock").exists() or not (d / "Batch_Inventory_Manifest.csv").exists():
                if (d / "_COMMITTED.lock").exists():
                    shutil.rmtree(str(d), ignore_errors=True)
                continue
            candidates.append(d)
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates


def clear_uncommitted_batch(
    batch_dir: Optional[Path] = None,
    clear_all: bool = False,
    restore_raw_scans_from_archive: bool = True,
    *,
    db_path: Optional[Path] = None,
) -> dict:
    """
    Clears one or all uncommitted batch folders in `Batches/` (`BATCHES_DIR`), restores any archived
    raw scans from `Archive/Raw_Scans/<batch>` (plus any pre-quarantined multifeed scans) back into
    `Incoming_Scans/<canonical_batch_name>` supporting space-vs-underscore normalization, and purges
    stale SQLite queue records so re-staging and processing NEVER skips the folder!
    """
    from Core.config import get_legacy_archive_fallback_dirs, sanitize_filename_part

    ensure_directories()
    targets = list_uncommitted_batch_folders() if clear_all else ([Path(batch_dir)] if batch_dir else [])
    cleared_batches = []
    restored_pdfs = 0

    def _find_matching_dir(parent_p: Path, target_nm: str) -> Optional[Path]:
        if not parent_p or not parent_p.is_dir():
            return None
        ex = parent_p / target_nm
        if ex.is_dir():
            return ex
        t_san = sanitize_filename_part(target_nm)
        if t_san:
            sp = parent_p / t_san
            if sp.is_dir():
                return sp
            try:
                for sub_d in sorted(parent_p.iterdir()):
                    if sub_d.is_dir() and sanitize_filename_part(sub_d.name) == t_san:
                        return sub_d
            except OSError:
                pass
        return None

    arc_roots = [Path(ARCHIVE_SCAN_PATH)]
    try:
        for fb_d in get_legacy_archive_fallback_dirs():
            fb_rs = Path(fb_d) / "Raw_Scans"
            if fb_rs not in arc_roots:
                arc_roots.append(fb_rs)
    except Exception:
        pass

    def _purge_queue_aliases_for_name(raw_nm: str, extra_nm: str = "") -> None:
        try:
            from Core.global_scan_queue import cancel_and_remove_batch_from_queue

            seen_q: set[str] = set()
            for base_nm in (raw_nm, extra_nm):
                bn_clean = str(base_nm or "").strip()
                if not bn_clean:
                    continue
                for cand_nm in (
                    bn_clean,
                    sanitize_filename_part(bn_clean),
                    bn_clean.replace(" ", "_"),
                    bn_clean.replace("_-_", " - ").replace("_", " "),
                    bn_clean.replace("_", " "),
                ):
                    c_s = str(cand_nm or "").strip()
                    if c_s and c_s not in seen_q and c_s != "Unknown":
                        seen_q.add(c_s)
                        cancel_and_remove_batch_from_queue(c_s, db_path=db_path)
        except Exception:
            pass

    for t_dir in targets:
        if not t_dir:
            continue
        req_name = t_dir.name
        if not t_dir.exists() and t_dir.parent.is_dir():
            alt_t = _find_matching_dir(t_dir.parent, t_dir.name)
            if alt_t is not None:
                t_dir = alt_t
        if not t_dir.exists() or t_dir.name.startswith("_"):
            if req_name and not req_name.startswith("_"):
                _purge_queue_aliases_for_name(req_name)
            continue

        b_name = t_dir.name
        matched_inc = _find_matching_dir(Path(INPUT_PATH), b_name)
        matched_arc: Optional[Path] = None
        for ar in arc_roots:
            ma = _find_matching_dir(ar, b_name)
            if ma is not None:
                matched_arc = ma
                break

        canonical_inc_name = (
            matched_inc.name
            if matched_inc is not None
            else (matched_arc.name if matched_arc is not None else b_name)
        )
        dst_inc = matched_inc if matched_inc is not None else (Path(INPUT_PATH) / canonical_inc_name)

        if restore_raw_scans_from_archive:
            if matched_arc is not None and matched_arc.is_dir():
                dst_inc.mkdir(parents=True, exist_ok=True)
                for scan_f in sorted(matched_arc.iterdir()):
                    if scan_f.is_file() and scan_f.suffix.lower() in _RESTORABLE_SCAN_EXTENSIONS:
                        if _safe_move_file(scan_f, dst_inc / scan_f.name):
                            restored_pdfs += 1

            quar_parent = t_dir.parent / "_Quarantine_Multifeeds"
            matched_quar = _find_matching_dir(quar_parent, b_name)
            if matched_quar is not None and matched_quar.is_dir():
                dst_inc.mkdir(parents=True, exist_ok=True)
                for q_f in sorted(matched_quar.iterdir()):
                    if q_f.is_file() and q_f.suffix.lower() in _RESTORABLE_SCAN_EXTENSIONS:
                        dst_qf = dst_inc / q_f.name
                        if not dst_qf.exists():
                            if _safe_move_file(q_f, dst_qf):
                                restored_pdfs += 1
                try:
                    shutil.rmtree(str(matched_quar), ignore_errors=True)
                except Exception:
                    pass

        try:
            def _on_rm_err(func, p, _exc):
                try:
                    os.chmod(p, stat.S_IWRITE)
                    func(p)
                except Exception:
                    pass

            try:
                shutil.rmtree(str(t_dir), onexc=_on_rm_err)
            except TypeError:
                shutil.rmtree(str(t_dir), onerror=lambda f, p, e: _on_rm_err(f, p, e))
        except Exception:
            pass

        if t_dir.exists():
            man_p = t_dir / "Batch_Inventory_Manifest.csv"
            if man_p.exists():
                try:
                    _clear_readonly_flag(man_p)
                    man_p.unlink()
                except Exception:
                    pass

        _purge_queue_aliases_for_name(b_name, req_name if req_name != b_name else canonical_inc_name)
        if canonical_inc_name not in (b_name, req_name):
            _purge_queue_aliases_for_name(canonical_inc_name)

        cleared_batches.append(b_name)

    try:
        from Core.scope_staging import clear_scope_staging_caches

        clear_scope_staging_caches()
    except Exception:
        pass

    return {
        "cleared_count": len(cleared_batches),
        "cleared_batches": cleared_batches,
        "restored_pdfs": restored_pdfs,
    }


def resolve_manual_override_subset(user_input: str, valid_subsets: list, set_name: str = "") -> tuple[str, str]:
    """Matches a user's manual subset/parallel override against valid_subsets for that card."""
    raw = strip_accents(str(user_input or "")).strip()
    if not raw:
        return (valid_subsets[0] if valid_subsets else "Base"), "Default"
    if not valid_subsets:
        return raw, "Custom (No Checklist Subsets)"

    for vs in valid_subsets:
        if vs.lower() == raw.lower():
            return vs, "Exact Match"

    raw_canon = canonical_subset_key(raw, set_name)
    for vs in valid_subsets:
        if canonical_subset_key(vs, set_name) == raw_canon:
            return vs, f"Canonical Match -> {vs}"

    best_vs = raw
    best_score = 0.0
    raw_tokens = set(re.findall(r"[a-z0-9]+", raw.lower()))

    for vs in valid_subsets:
        vs_low = vs.lower()
        vs_tokens = set(re.findall(r"[a-z0-9]+", vs_low))
        seq_ratio = SequenceMatcher(None, raw.lower(), vs_low).ratio()
        tok_overlap = (len(raw_tokens & vs_tokens) / max(1, len(raw_tokens))) if raw_tokens else 0.0
        combined_score = 0.55 * seq_ratio + 0.45 * tok_overlap
        if raw.lower() in vs_low or vs_low in raw.lower():
            combined_score += 0.15
        if combined_score > best_score:
            best_score = combined_score
            best_vs = vs

    if best_score >= 0.62:
        return best_vs, f"Fuzzy Match ({best_score:.2f})"
    return raw, "Custom Override"


def apply_manifest_overrides_and_rename(
    batch_dir: Path,
    df_override: pd.DataFrame = None,
    target_skus: Optional[set[str]] = None,
    master_df_override: Optional[pd.DataFrame] = None,
    defer_renames: bool = False,
) -> tuple[pd.DataFrame, int, int]:
    """
    Validates and applies overrides on a batch manifest, auto-updates Team, Print_Run,
    Attributes, and Matched_Template_Front/Back, and renames _F, _B, _C files.
    When `target_skus` is supplied (e.g. single-card save in Guided Batch Review),
    skips heavy checklist/template lookups on untouched rows for instant saves.
    """
    batch_dir = Path(batch_dir)
    manifest_path = batch_dir / "Batch_Inventory_Manifest.csv"
    df = df_override.copy() if df_override is not None else pd.read_csv(manifest_path, dtype=str, keep_default_na=False)
    if "Set" in df.columns and not df.empty:
        df["Set"] = df["Set"].map(normalize_set_name)

    log_action_detail(
        f"Validating overrides & filenames in batch '{batch_dir.name}' ({len(target_skus) if target_skus else len(df)} target card(s))...",
        monitor_title=f"Validating & Renaming Batch '{batch_dir.name}'",
        current=0,
        total=max(1, len(target_skus) if target_skus else len(df)),
        status="RUNNING",
    )

    if master_df_override is not None:
        master_df = master_df_override
    else:
        master_df = pd.read_csv(CHECKLIST_PATH, dtype=str, keep_default_na=False) if CHECKLIST_PATH.exists() else pd.DataFrame()
    set_slices_cache: dict[str, pd.DataFrame] = {}
    if not master_df.empty and "Set" in master_df.columns:
        for s_k, grp in master_df.groupby(master_df["Set"].map(normalize_set_name), sort=False):
            set_slices_cache[str(s_k)] = grp

    _BOOL_OVERRIDE_LITERALS = frozenset({"true", "false", "1", "0", "yes", "no", "on", "off"})
    _PROTECTED_BOOL_OVERRIDE_COLS = frozenset({"centering_manual_override"})
    override_cols = [
        c for c in df.columns
        if "override" in c.lower()
        and c.strip().lower() not in _PROTECTED_BOOL_OVERRIDE_COLS
        and not c.strip().lower().endswith("_manual_override")
    ]
    if "Manual_Override" not in df.columns:
        df["Manual_Override"] = ""
        if "Manual_Override" not in override_cols:
            override_cols.append("Manual_Override")

    df = assign_missing_skus(df)

    copy_tracker = defaultdict(int)
    seeded_inventory_stems: set[str] = set()
    renamed_count = 0
    override_applied_count = 0
    temp_moves = []

    for row_idx, row in df.iterrows():
        sku_str = str(row.get("SKU", "")).strip()
        set_name = normalize_set_name(row.get("Set", ""))
        df.at[row_idx, "Set"] = set_name
        cnum_raw = str(row.get("Card_Number", row.get("Card Number", ""))).strip().lstrip("#")
        player_name = str(row.get("Player", "")).strip()
        current_sub = str(row.get("Subset_Parallel", row.get("Subset", "Base"))).strip() or "Base"
        old_f = str(row.get("Front_File", "")).strip()
        old_b = str(row.get("Back_File", "")).strip()
        old_c = str(row.get("Corners_File", "")).strip()

        manual_val = ""
        for oc in override_cols:
            val = str(row.get(oc, "")).strip()
            if val and val.lower() not in _BOOL_OVERRIDE_LITERALS:
                manual_val = val
                break

        # Fast-skip untouched rows during single-card Guided Review saves
        if target_skus is not None and sku_str not in target_skus and not manual_val:
            card_stem_skip = build_card_image_stem(set_name, current_sub, cnum_raw, player_name)
            copy_tracker[card_stem_skip] += 1
            continue

        set_chk_slice = set_slices_cache.get(set_name, pd.DataFrame())
        details = lookup_card_details(set_chk_slice, set_name, cnum_raw, current_sub, player_hint=player_name)
        valid_subsets = details["available_subsets"]

        if manual_val:
            final_sub, _ = resolve_manual_override_subset(manual_val, valid_subsets, set_name)
            override_applied_count += 1
        else:
            final_sub, _ = resolve_manual_override_subset(current_sub, valid_subsets, set_name)

        if str(final_sub or "").strip().lower() in _BOOL_OVERRIDE_LITERALS:
            safe_cur = current_sub if str(current_sub or "").strip().lower() not in _BOOL_OVERRIDE_LITERALS else "Base"
            print(f"  [!] Guarded against boolean literal Subset '{final_sub}' on SKU {sku_str}; keeping '{safe_cur}'.")
            final_sub = safe_cur

        if final_sub == current_sub:
            final_details = details
        else:
            final_details = lookup_card_details(set_chk_slice, set_name, cnum_raw, final_sub, player_hint=player_name)
        cnum_final = final_details["card_number"] or cnum_raw
        if final_details["player"] and final_details["player"] != "Unknown Player":
            player_final = final_details["player"]
        else:
            player_final = player_name or "Unknown Player"

        team_final = final_details["team"] or str(row.get("Team", "")).strip()
        if canonical_subset_key(final_sub, set_name) == "BASE":
            pr_final = ""
        else:
            pr_final = final_details["print_run"] or format_print_run(row.get("Print_Run", ""))
        attr_final = final_details.get("attributes") or str(row.get("Attributes", "")).strip()

        df.at[row_idx, "Subset_Parallel"] = final_sub
        df.at[row_idx, "Card_Number"] = f"#{cnum_final}"
        df.at[row_idx, "Player"] = player_final
        df.at[row_idx, "Team"] = team_final
        df.at[row_idx, "Print_Run"] = pr_final
        df.at[row_idx, "Attributes"] = attr_final

        for oc in override_cols:
            if oc == "Manual_Override" and str(row.get(oc, "")).strip().lower() in _BOOL_OVERRIDE_LITERALS:
                continue
            df.at[row_idx, oc] = ""

        card_stem = build_card_image_stem(set_name, final_sub, cnum_final, player_final)
        if card_stem not in seeded_inventory_stems:
            copy_tracker[card_stem] += get_existing_copy_count(set_name, final_sub, cnum_final, player_final)
            seeded_inventory_stems.add(card_stem)
        copy_tracker[card_stem] += 1
        copy_num = copy_tracker[card_stem]

        f_ext = _extract_card_image_ext(old_f)
        b_ext = _extract_card_image_ext(old_b or old_f)
        new_f, new_b, new_c = build_card_image_filenames(
            set_name, final_sub, cnum_final, player_final, sku_str, ext=f_ext
        )
        if b_ext != f_ext:
            _, new_b, _ = build_card_image_filenames(
                set_name, final_sub, cnum_final, player_final, sku_str, ext=b_ext
            )

        df.at[row_idx, "Copy_Number"] = str(copy_num)
        df.at[row_idx, "Front_File"] = new_f
        df.at[row_idx, "Back_File"] = new_b
        df.at[row_idx, "Corners_File"] = new_c

        tmpl_ref = resolve_template_reference_paths(set_name, final_sub, cnum_final)
        if tmpl_ref["front_rel"]:
            df.at[row_idx, "Matched_Template_Front"] = tmpl_ref["front_rel"]
        if tmpl_ref["back_rel"]:
            df.at[row_idx, "Matched_Template_Back"] = tmpl_ref["back_rel"]

        if (old_f, old_b, old_c) != (new_f, new_b, new_c):
            renamed_count += 1
            if not defer_renames:
                for old_name, new_name, tag in [(old_f, new_f, "F"), (old_b, new_b, "B"), (old_c, new_c, "C")]:
                    if not old_name:
                        continue
                    src_p = batch_dir / old_name
                    tmp_ext = Path(new_name).suffix or ".jpg"
                    tmp_p = batch_dir / f"__tmp_rename_{row_idx}_{tag}{tmp_ext}"
                    dst_p = batch_dir / new_name
                    if src_p.exists():
                        _safe_move_file(src_p, tmp_p)
                        temp_moves.append((tmp_p, dst_p))
                    if tag in ("F", "B"):
                        from Core.image_deskew import get_raw_original_path, resolve_existing_raw_original_path
                        raw_src_p = resolve_existing_raw_original_path(batch_dir / old_name)
                        if raw_src_p is not None and raw_src_p.exists():
                            raw_dst_p = get_raw_original_path(batch_dir / new_name)
                            raw_dst_p.parent.mkdir(parents=True, exist_ok=True)
                            raw_tmp_p = raw_dst_p.with_name(f"__tmp_rename_{row_idx}_{tag}{tmp_ext}")
                            _safe_move_file(raw_src_p, raw_tmp_p)
                            temp_moves.append((raw_tmp_p, raw_dst_p))

    for tmp_p, dst_p in temp_moves:
        if tmp_p.exists():
            _safe_move_file(tmp_p, dst_p)
    try:
        from Core.image_deskew import prune_empty_raw_originals_for_dir
        prune_empty_raw_originals_for_dir(batch_dir)
    except Exception:
        pass

    cols_to_drop = [
        c for c in override_cols
        if c != "Manual_Override"
        and c.strip().lower() not in _PROTECTED_BOOL_OVERRIDE_COLS
        and not c.strip().lower().endswith("_manual_override")
    ]
    if cols_to_drop:
        df.drop(columns=cols_to_drop, inplace=True)
    if "Manual_Override" in df.columns:
        other_cols = [c for c in df.columns if c != "Manual_Override"]
        df = df[other_cols + ["Manual_Override"]]
    else:
        df["Manual_Override"] = ""

    with interprocess_file_lock(manifest_path.with_suffix(".csv.lock")):
        atomic_write_bytes(
            manifest_path,
            lambda tmp_p: df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )
    return df, override_applied_count, renamed_count


# ==============================================================================
# 6. COMMIT BATCH TO 1-ROW-PER-CARD INVENTORY & PERMANENT _CARDS LIBRARY
# ==============================================================================
def commit_batch_to_inventory(
    batch_dir: Path,
    move_images_and_archive: bool = True,
    recalculate_sales_strategy: bool = True,
) -> dict:
    """Finalizes a verified batch, moves images to _Cards, and appends rows to Inventory.csv."""
    batch_dir = Path(batch_dir)
    df, overrides_applied, renamed_sets = apply_manifest_overrides_and_rename(batch_dir)
    if df.empty:
        return {"committed_cards": 0, "moved_images": 0, "skus": []}

    df = assign_missing_skus(df)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    moved_img_count = 0
    if move_images_and_archive:
        for row_idx, row in df.iterrows():
            sku_str = str(row["SKU"]).strip()
            set_name_norm = normalize_set_name(row.get("Set", ""))
            df.at[row_idx, "Set"] = set_name_norm
            set_folder_name = sanitize_filename_part(set_name_norm)
            target_set_dir = REVIEWED_CARDS_DIR / set_folder_name
            target_set_dir.mkdir(parents=True, exist_ok=True)

            old_f_name = str(row.get("Front_File") or "").strip()
            old_b_name = str(row.get("Back_File") or "").strip()
            f_ext = _extract_card_image_ext(old_f_name)
            b_ext = _extract_card_image_ext(old_b_name or old_f_name)
            f_name, b_name, c_name = build_card_image_filenames(
                set_name_norm,
                row["Subset_Parallel"],
                str(row["Card_Number"]).lstrip("#"),
                row["Player"],
                sku_str,
                ext=f_ext,
            )
            if b_ext != f_ext:
                _, b_name, _ = build_card_image_filenames(
                    set_name_norm,
                    row["Subset_Parallel"],
                    str(row["Card_Number"]).lstrip("#"),
                    row["Player"],
                    sku_str,
                    ext=b_ext,
                )

            for col_name, final_fname in [("Front_File", f_name), ("Back_File", b_name), ("Corners_File", c_name)]:
                old_col_fn = str(row.get(col_name, "") or "").strip()
                src_img = (batch_dir / old_col_fn) if old_col_fn else None
                dst_img = target_set_dir / final_fname
                if src_img is not None and src_img.exists():
                    if _safe_move_file(src_img, dst_img):
                        moved_img_count += 1
                if col_name in ("Front_File", "Back_File") and old_col_fn:
                    _carry_raw_original_image(
                        batch_dir,
                        old_col_fn,
                        target_set_dir,
                        final_fname,
                        move_file=True,
                    )
                df.at[row_idx, col_name] = final_fname
        try:
            from Core.image_deskew import prune_empty_raw_originals_for_dir
            prune_empty_raw_originals_for_dir(batch_dir)
        except Exception:
            pass

    inv_df = load_inventory_df()
    existing_skus = set(inv_df["SKU"].astype(str).tolist())

    new_inv_rows = []
    for _, row in df.iterrows():
        sku_str = str(row["SKU"]).strip()
        raw_p = str(row.get("Raw_Price", "")).strip()
        val_src = str(row.get("Valuation_Source", "")).strip() or (
            "Manual" if raw_p else "Uncomped"
        )
        min_p = str(row.get("Min_Sale_Price", "")).strip() or raw_p
        rec_p = str(row.get("Rec_Sale_Price", "")).strip() or raw_p
        new_rec = {
            "SKU": sku_str,
            "Status": str(row.get("Status", "In Stock")).strip() or "In Stock",
            "Hold_Tag": str(row.get("Hold_Tag", "For Sale")).strip() or "For Sale",
            "Set": normalize_set_name(row.get("Set", "")),
            "Subset": str(row.get("Subset_Parallel", row.get("Subset", "Base"))).strip(),
            "Card Number": str(row.get("Card_Number", row.get("Card Number", ""))).strip().lstrip("#"),
            "Player": str(row.get("Player", "")).strip(),
            "Team": str(row.get("Team", "")).strip(),
            "Print Run": format_print_run(row.get("Print_Run", row.get("Print Run", ""))),
            "Attributes": str(row.get("Attributes", "")).strip(),
            "Copy_Number": str(row.get("Copy_Number", "1")).strip(),
            "Centering_LR": str(row.get("Centering_LR", "")).strip(),
            "Centering_TB": str(row.get("Centering_TB", "")).strip(),
            "Sub_Centering": str(row.get("Sub_Centering", "")).strip(),
            "Sub_Corners": str(row.get("Sub_Corners", "")).strip(),
            "Sub_Edges": str(row.get("Sub_Edges", "")).strip(),
            "Sub_Surface": str(row.get("Sub_Surface", "")).strip(),
            "Est_Grade": str(row.get("Est_Grade", "")).strip(),
            "Est_PSA": str(row.get("Est_PSA", "")).strip(),
            "Est_BGS": str(row.get("Est_BGS", "")).strip(),
            "Grading_Notes": str(row.get("Grading_Notes", "")).strip(),
            "Raw_Price": raw_p,
            "Valuation_Source": val_src,
            "Min_Sale_Price": min_p,
            "Rec_Sale_Price": rec_p,
            "PSA_9_Price": str(row.get("PSA_9_Price", "")).strip(),
            "BGS_9_5_Price": str(row.get("BGS_9_5_Price", "")).strip(),
            "PSA_10_Price": str(row.get("PSA_10_Price", "")).strip(),
            "Est_Graded_PSA": str(row.get("Est_Graded_PSA", "")).strip(),
            "Est_Graded_BGS": str(row.get("Est_Graded_BGS", "")).strip(),
            "EV_PSA": str(row.get("EV_PSA", "")).strip(),
            "EV_BGS": str(row.get("EV_BGS", "")).strip(),
            "Best_Grader": str(row.get("Best_Grader", "")).strip(),
            "Max_Net_Gain": str(row.get("Max_Net_Gain", "")).strip(),
            "Recommended_Action": str(row.get("Recommended_Action", "")).strip(),
            "Front_File": str(row.get("Front_File", "")).strip(),
            "Back_File": str(row.get("Back_File", "")).strip(),
            "Corners_File": str(row.get("Corners_File", "")).strip(),
            "Matched_Template_Front": str(row.get("Matched_Template_Front", "")).strip(),
            "Matched_Template_Back": str(row.get("Matched_Template_Back", "")).strip(),
            "OCR_Confidence": str(row.get("OCR_Confidence", "")).strip(),
            "Template_Similarity": str(row.get("Template_Similarity", "")).strip(),
            "Needs_Review": "False",
            "Print Label": resolve_print_label_value(row),
            "Label_Printed": "True" if resolve_print_label_value(row) == "No" else "False",
            "Date_Added": str(row.get("Date_Added", now_str)).strip() or now_str,
            "Source_Batch": str(row.get("Source_Batch", batch_dir.name)).strip(),
        }
        new_rec.update(normalize_graded_fields(row))
        if sku_str in existing_skus:
            inv_df.loc[inv_df["SKU"] == sku_str, EFFECTIVE_INVENTORY_COLUMNS] = [
                new_rec[c] for c in EFFECTIVE_INVENTORY_COLUMNS
            ]
        else:
            new_inv_rows.append(new_rec)

    if new_inv_rows:
        new_rows_df = pd.DataFrame(new_inv_rows)
        inv_df = new_rows_df if inv_df.empty else pd.concat([inv_df, new_rows_df], ignore_index=True)

    save_inventory_df(inv_df)
    man_p = batch_dir / "Batch_Inventory_Manifest.csv"
    with interprocess_file_lock(man_p.with_suffix(".csv.lock")):
        atomic_write_bytes(
            man_p,
            lambda tmp_p: df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )

    if recalculate_sales_strategy:
        try:
            from Core.sales_engine import recalculate_sales_strategy_from_cache
            recalculate_sales_strategy_from_cache(save_inventory=True, trigger_source="auto_on_commit")
        except Exception:
            pass

    archived_scans = False
    archived_batch = False
    archive_warnings: list[str] = []
    archive_paths: dict[str, Any] = {"batch": None, "scans": []}

    if move_images_and_archive:
        ingest_report_v1 = _load_batch_ingest_report(batch_dir)
        # Mark committed immediately before archive moves so UI never sees a ghost batch
        try:
            (batch_dir / "_COMMITTED.lock").write_text(
                f"Committed {len(df)} cards to Inventory.csv on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
                encoding="utf-8",
            )
        except Exception:
            pass

        src_dirs_v1 = _resolve_source_scan_dirs_for_batch(
            batch_dir=batch_dir,
            batch_df=df,
            input_path=INPUT_PATH,
            fallback_scan_path=FALLBACK_SCAN_PATH,
            ingest_report=ingest_report_v1,
        )
        for src_scan_dir in src_dirs_v1:
            ready_ok, ready_warn = _check_source_scan_dir_ready_for_archive(src_scan_dir, batch_dir, df)
            if not ready_ok:
                archive_warnings.append(ready_warn)
                continue
            ARCHIVE_SCAN_PATH.mkdir(parents=True, exist_ok=True)
            ok_s, dst_s, warn_s = _archive_directory_atomic(src_scan_dir, ARCHIVE_SCAN_PATH / src_scan_dir.name)
            if dst_s is not None:
                archive_paths["scans"].append(str(dst_s))
            if ok_s:
                archived_scans = True
            elif warn_s:
                archive_warnings.append(warn_s)

        if batch_dir.exists() and batch_dir not in (BATCHES_DIR, INVENTORY_DIR):
            PROCESSED_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            ok_b, dst_b, warn_b = _archive_directory_atomic(batch_dir, PROCESSED_ARCHIVE_DIR / batch_dir.name)
            if dst_b is not None:
                archive_paths["batch"] = str(dst_b)
            if ok_b:
                archived_batch = True
            elif warn_b:
                archive_warnings.append(warn_b)

    archive_warning_str = "; ".join(w for w in archive_warnings if w)
    archived_ok = bool(move_images_and_archive and archived_batch and not archive_warning_str)

    # Refresh visual pipeline caches after committing batch rows & images (non-blocking)
    try:
        committed_sets_v1: list[str] = []
        if "Set" in df.columns and not df.empty:
            seen_s1: set[str] = set()
            for raw_s in df["Set"].tolist():
                sv = normalize_set_name(raw_s)
                if sv and sv.lower() not in seen_s1:
                    seen_s1.add(sv.lower())
                    committed_sets_v1.append(sv)
        from Core.vision_grader import invalidate_all_visual_caches

        invalidate_all_visual_caches(
            reason="batch_commit",
            changed_sets=committed_sets_v1 or None,
            purge_disk_caches=True,
        )
        print(f"  🔄 Visual pipeline caches refreshed for {committed_sets_v1 or ['all sets']}")
    except Exception:
        pass

    return {
        "committed_cards": len(df),
        "moved_images": moved_img_count,
        "overrides_applied": overrides_applied,
        "renamed_sets": renamed_sets,
        "skus": df["SKU"].tolist(),
        "archived": archived_ok,
        "archived_batch": archived_batch,
        "archived_scans": archived_scans,
        "archive_paths": archive_paths,
        "archive_warning": archive_warning_str,
    }



def _safe_move_file_overwrite(src: Path, dst: Path) -> bool:
    """Safely moves a file (even across Windows drives or over existing destinations)."""
    src_p = Path(src)
    dst_p = Path(dst)
    if not src_p.exists() or not src_p.is_file():
        return False
    ok, _final_dst, _err = fast_atomic_move_dir_or_file(
        src_p,
        dst_p,
        merge_if_exists=False,
        collision_safe_rename=False,
        retries=3,
    )
    return bool(ok)


def _safe_archive_folder_move(src_dir: Path, dst_dir: Path) -> bool:
    """
    Safely archives a folder (e.g. D: -> F:) with copy-verify-delete and collision-safe
    timestamped target naming. Returns True only when source folder is fully moved/removed.
    """
    ok, _final_dst, _warn = _archive_directory_atomic(src_dir, dst_dir)
    return bool(ok)


def _load_batch_ingest_report(batch_dir: Path) -> dict:
    """Safely loads `batch_ingest_report.json` from `batch_dir` if present."""
    rep_p = Path(batch_dir) / "batch_ingest_report.json"
    if not rep_p.is_file():
        return {}
    try:
        raw = json.loads(rep_p.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _resolve_source_scan_dirs_for_batch(
    batch_dir: Path,
    batch_df: pd.DataFrame,
    input_path: Path,
    fallback_scan_path: Optional[Path] = None,
    ingest_report: Optional[dict] = None,
) -> list[Path]:
    """
    Resolves the original `Incoming_Scans/<batch>` source folder(s) corresponding to a
    processed staging folder in `BATCHES_DIR`, handling sanitized vs. unsanitized folder
    names (e.g. `Toploaders_-_2026_Chrome` <-> `Toploaders - 2026 Chrome`).
    Never returns `input_path` or `fallback_scan_path` itself.
    """
    batch_dir = Path(batch_dir)
    input_root = Path(input_path)
    roots: list[Path] = [input_root]
    if fallback_scan_path is not None:
        roots.append(Path(fallback_scan_path))

    resolved_roots: set[Path] = set()
    for r in roots:
        try:
            resolved_roots.add(r.resolve())
        except Exception:
            resolved_roots.add(r)

    def _is_valid_sub_dir(cand: Path) -> bool:
        try:
            if not cand.exists() or not cand.is_dir():
                return False
            c_res = cand.resolve()
            if c_res in resolved_roots:
                return False
            # Must be inside one of the scan roots (never arbitrary system folders)
            return any(rr in c_res.parents for rr in resolved_roots)
        except Exception:
            return False

    candidates: list[Path] = []
    seen_res: set[Path] = set()

    def _add_cand(p: Optional[Path]) -> None:
        if p is None or not _is_valid_sub_dir(p):
            return
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp not in seen_res:
            seen_res.add(rp)
            candidates.append(p)

    # 1. Exact `source_folder` recorded in `batch_ingest_report.json`
    rep = ingest_report if isinstance(ingest_report, dict) else {}
    rep_src = str(rep.get("source_folder") or "").strip()
    if rep_src:
        _add_cand(Path(rep_src))
    rep_bn = str(rep.get("batch_name") or "").strip()
    if rep_bn:
        for r in roots:
            _add_cand(r / rep_bn)

    # 2. Unique `Source_Batch` values in manifest CSV
    if isinstance(batch_df, pd.DataFrame) and "Source_Batch" in batch_df.columns:
        for sb_val in batch_df["Source_Batch"].dropna().unique().tolist():
            sb_name = str(sb_val or "").strip()
            if sb_name:
                for r in roots:
                    _add_cand(r / sb_name)

    # 3. Exact `batch_dir.name` inside scan roots
    for r in roots:
        _add_cand(r / batch_dir.name)

    # 4. Sanitized-name match against immediate subfolders (fixes spaces/punctuation -> `_`)
    if not candidates:
        target_san = sanitize_filename_part(batch_dir.name).lower()
        for r in roots:
            if not r.exists() or not r.is_dir():
                continue
            try:
                for sub in r.iterdir():
                    if not sub.is_dir():
                        continue
                    if sub.name.lower() in ("archive", "archive_flatbed_sheets") or sub.name.startswith("."):
                        continue
                    if sanitize_filename_part(sub.name).lower() == target_san:
                        _add_cand(sub)
            except Exception:
                pass

    return candidates


def _check_source_scan_dir_ready_for_archive(
    src_dir: Path,
    batch_dir: Path,
    batch_df: pd.DataFrame,
) -> tuple[bool, str]:
    """
    Verifies a source `Incoming_Scans/<batch>` folder has no remaining unresolved orphan
    scans or uncommitted scan units before archiving it out of `Incoming_Scans`.
    """
    try:
        from Core.batch_processor import pair_scan_folder_inputs

        units, orphans = pair_scan_folder_inputs(src_dir)
    except Exception:
        return True, ""

    if orphans:
        return (
            False,
            f"Source scan folder '{src_dir.name}' has {len(orphans)} unresolved orphan scan(s); kept in Incoming_Scans.",
        )

    committed_keys: set[str] = set()
    if isinstance(batch_df, pd.DataFrame):
        for col_s in ("Source_PDF", "Source_File", "PDF_File", "Original_PDF"):
            if col_s in batch_df.columns:
                for val in batch_df[col_s].dropna().tolist():
                    s_v = str(val or "").strip().lower()
                    if s_v:
                        committed_keys.add(s_v)
                        if "+" not in s_v:
                            committed_keys.add(Path(s_v).name.lower())

    cp_file = Path(batch_dir) / ".processed_pdfs.json"
    if cp_file.is_file():
        try:
            cp_raw = json.loads(cp_file.read_text(encoding="utf-8-sig"))
            if isinstance(cp_raw, dict):
                for k_cp in cp_raw.keys():
                    k_low = str(k_cp or "").strip().lower()
                    if k_low:
                        committed_keys.add(k_low)
        except Exception:
            pass

    if committed_keys and units:
        remaining = [
            u
            for u in units
            if u.source_key.lower() not in committed_keys
            and u.front_path.name.lower() not in committed_keys
        ]
        if remaining:
            return (
                False,
                f"Source scan folder '{src_dir.name}' still has {len(remaining)} uncommitted scan unit(s); kept in Incoming_Scans.",
            )

    return True, ""


def remove_cards_from_batch(
    batch_dir: Path,
    skus: list[str],
    delete_files: bool = True,
) -> dict:
    """
    Removes one or more card SKU(s) from an uncommitted batch's `Batch_Inventory_Manifest.csv`
    and deletes their `_F.jpg`, `_B.jpg`, and `_C.jpg` image files from `batch_dir`.
    Marks any matching entries in `.processed_pdfs.json` as `"DELETED"` so resuming the batch
    never re-imports a scan the user intentionally removed.
    """
    import json

    batch_dir = Path(batch_dir)
    man_p = batch_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.exists():
        return {"success": False, "error": f"Batch manifest not found: {batch_dir.name}"}

    sku_set = {str(s or "").strip() for s in (skus or []) if str(s or "").strip()}
    if not sku_set:
        return {"success": False, "error": "No SKU(s) specified for deletion."}

    df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
    if df.empty or "SKU" not in df.columns:
        return {"success": True, "removedCount": 0, "removedSkus": [], "deletedFiles": 0, "cards": []}

    df["SKU"] = df["SKU"].astype(str).str.strip()
    if "Set" in df.columns and not df.empty:
        df["Set"] = df["Set"].map(normalize_set_name)
    del_mask = df["SKU"].isin(sku_set)
    removed_df = df[del_mask].copy()
    kept_df = df[~del_mask].copy()
    removed_skus = [str(s).strip() for s in removed_df["SKU"].tolist()]

    deleted_files = 0
    if delete_files and not removed_df.empty:
        for _, r in removed_df.iterrows():
            for col_f in ("Front_File", "Back_File", "Corners_File"):
                fn = str(r.get(col_f) or "").strip()
                if fn:
                    fp = batch_dir / fn
                    if fp.exists() and fp.is_file():
                        try:
                            fp.unlink()
                            deleted_files += 1
                        except Exception:
                            pass
            # Also catch any orphaned _[{SKU}]_{F|B|C}.{jpg|jpeg|png} or legacy _{SKU}_{F|B|C}.{jpg|jpeg|png} matching the removed SKU
            sk_s = str(r.get("SKU") or "").strip()
            if sk_s:
                sk_up = sk_s.upper()
                for cand_f in batch_dir.iterdir():
                    if not cand_f.is_file() or cand_f.suffix.lower() not in _CARD_IMAGE_EXTENSIONS:
                        continue
                    n_up = cand_f.name.upper()
                    if f"_[{sk_up}]_" not in n_up and f"_{sk_up}_" not in n_up:
                        continue
                    try:
                        cand_f.unlink()
                        deleted_files += 1
                    except Exception:
                        pass

    with interprocess_file_lock(batch_dir / ".manifest_flush.lock", timeout=20.0):
        atomic_write_bytes(
            man_p,
            lambda tmp_p: kept_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
        )

        # Preserve deleted PDFs in .processed_pdfs.json so batch resume won't re-ingest deleted scans
        cp_file = batch_dir / ".processed_pdfs.json"
        if cp_file.exists() and removed_skus:
            try:
                cp_data = json.loads(cp_file.read_text(encoding="utf-8-sig"))
                if isinstance(cp_data, dict):
                    rm_set = set(removed_skus)
                    changed_cp = False
                    for k_pdf, v_sku in list(cp_data.items()):
                        if str(v_sku).strip() in rm_set:
                            cp_data[k_pdf] = f"DELETED_{v_sku}"
                            changed_cp = True
                    if changed_cp:
                        atomic_write_text(cp_file, json.dumps(cp_data, indent=2), encoding="utf-8")
            except Exception:
                pass

    return {
        "success": True,
        "batchName": batch_dir.name,
        "removedCount": len(removed_skus),
        "removedSkus": removed_skus,
        "deletedFiles": deleted_files,
        "cards": kept_df.to_dict(orient="records"),
    }


def _load_batch_geometry_manifest(batch_dir: Path) -> dict[str, dict]:
    """Safely loads `batch_geometry_manifest.json` from a batch directory if present."""
    manifest_path = Path(batch_dir) / "batch_geometry_manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return {str(k).strip(): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def _derive_scanner_source_from_geom(geom_entry: Optional[dict]) -> str:
    """
    Derives a normalized `scanner_source` label from a `batch_geometry_manifest.json`
    card entry (`scan_feed` / `holder_type`), defaulting cleanly to `"local_scanner"`.
    """
    if not isinstance(geom_entry, dict):
        return "local_scanner"

    front_geom = geom_entry.get("front") if isinstance(geom_entry.get("front"), dict) else {}
    scan_feed = str(geom_entry.get("scan_feed") or front_geom.get("scan_feed") or "").strip().lower()
    holder_type = str(geom_entry.get("holder_type") or front_geom.get("holder_type") or "").strip().lower()

    if scan_feed and holder_type:
        return scan_feed if scan_feed == holder_type else f"{scan_feed}:{holder_type}"
    if scan_feed:
        return scan_feed
    if holder_type:
        return holder_type
    return "local_scanner"


def _record_committed_cards_to_prototype_bank(
    committed_items: list[dict],
    geom_manifest: Optional[dict[str, dict]] = None,
    storage_dir: Optional[Path | str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> int:
    """
    Self-learning loop: records confirmed committed Front card images into
    `LocalScannerPrototypeBank` via `PatchEmbeddingExtractor(auto_discover_model=True)`
    and persists with a single atomic `bank.save()`.

    Fully guarded in `try/except` so prototype extraction or I/O errors can NEVER block
    or fail a batch commit.
    """
    if not committed_items:
        return 0

    try:
        import numpy as np
        from PIL import Image, ImageOps
        from Core.color_calibration import LocalScannerPrototypeBank
        from Core.parallel_inference import PatchEmbeddingExtractor

        if storage_dir is not None:
            target_storage_dir = Path(storage_dir)
        else:
            from Core.config import CACHE_DIR, resolve_sandbox_write_path, prepare_sandbox_cow_write_path

            cand_dir = Path(CACHE_DIR) / "Scanner_Prototypes"
            if os.environ.get("CARDS_BASE_DIR") and cand_dir == Path(_cfg._INITIAL_BASE_DIR) / "Cache" / "Scanner_Prototypes":
                cand_dir = Path(os.environ["CARDS_BASE_DIR"]) / "Cache" / "Scanner_Prototypes"
            target_storage_dir = resolve_sandbox_write_path(cand_dir)
            if target_storage_dir != cand_dir:
                for fn in ("prototypes_vectors.npz", "prototypes_meta.json"):
                    prepare_sandbox_cow_write_path(cand_dir / fn, copy_if_missing=True)

        extractor = PatchEmbeddingExtractor(auto_discover_model=True)
        bank = LocalScannerPrototypeBank(storage_dir=target_storage_dir)
        geom_map = geom_manifest if isinstance(geom_manifest, dict) else {}

        recorded_count = 0
        for item in committed_items:
            try:
                set_name = normalize_set_name(item.get("set_name"))
                subset_name = str(item.get("subset_name") or "").strip()
                if not set_name or set_name.lower() == "unknown set" or not subset_name:
                    continue

                front_path: Optional[Path] = None
                for cand in item.get("front_paths") or ():
                    if cand is None:
                        continue
                    cand_p = Path(cand)
                    try:
                        if (
                            _is_card_image_file(cand_p, skip_corner_sheets=True)
                            and cand_p.stat().st_size > 0
                        ):
                            front_path = cand_p
                            break
                    except OSError:
                        continue

                if front_path is None:
                    continue

                with Image.open(front_path) as raw_im:
                    transposed = ImageOps.exif_transpose(raw_im)
                    card_rgb = np.asarray(transposed.convert("RGB"), dtype=np.uint8)

                if card_rgb.ndim != 3 or card_rgb.shape[0] <= 0 or card_rgb.shape[1] <= 0:
                    continue

                orig_sku = str(item.get("orig_sku") or "").strip()
                final_sku = str(item.get("sku") or "").strip()
                geom_entry = geom_map.get(orig_sku) or geom_map.get(final_sku)
                scanner_source = _derive_scanner_source_from_geom(geom_entry)

                # PatchEmbeddingExtractor internally wraps DirectML calls with dml_inference_guard
                _, border_grid, _ = extractor.extract(card_rgb)
                border_embedding = extractor.pool_border_embedding(border_grid)

                bank.record_confirmed_card(
                    set_name=set_name,
                    subset_name=subset_name,
                    scanner_source=scanner_source,
                    border_embedding=border_embedding,
                    card_rgb=card_rgb,
                    auto_save=False,
                )
                recorded_count += 1
            except Exception as card_proto_err:
                if log_cb:
                    log_cb(
                        f"  [!] Warning: Skipped prototype update for SKU {item.get('sku', '?')}: {card_proto_err}"
                    )

        if recorded_count > 0:
            bank.save()
            if log_cb:
                log_cb(
                    f"  🧠 Recorded {recorded_count:,} confirmed card prototype(s) -> {target_storage_dir}"
                )
        return recorded_count
    except Exception as proto_err:
        if log_cb:
            log_cb(f"  [!] Warning: LocalScannerPrototypeBank update skipped: {proto_err}")
        return 0


def commit_batch_to_inventory_v2(
    batch_dir: Path,
    move_images_and_archive: bool = True,
    progress_callback: Optional[Callable[[int, int, dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    recalculate_sales_strategy: bool = True,
) -> dict:
    """
    Hardened 3-Drive Batch Commit Engine (`v0.24.0-beta.44`):
      - Preserves each batch's exact `Source_Batch = batch_dir.name` so committing multiple
        or all batches keeps every batch cleanly separated in Inventory & Label Hub.
      - Auto-resolves any SKU collision against `Inventory.csv` before writing.
      - Moves (or copies) `_F/_B/_C.{jpg|jpeg|png}` scans safely into `D:\\Tabulas Set Library\\_My_Collection\\<Set>\\`.
      - Writes `_COMMITTED.lock` immediately and safely archives raw PDFs & batch manifests to
        `F:\\Tabulas Archive\\` without ever crashing on existing archive folders or Windows locks.
      - Feeds confirmed non-empty Front card scans into `LocalScannerPrototypeBank` (self-learning loop).
    """
    from Core.config import (
        ARCHIVE_SCAN_PATH as _CFG_ARCHIVE_SCAN_PATH,
        FALLBACK_SCAN_PATH as _CFG_FALLBACK_SCAN_PATH,
        INPUT_PATH as _CFG_INPUT_PATH,
        INVENTORY_COLUMNS,
        PROCESSED_ARCHIVE_DIR as _CFG_PROCESSED_ARCHIVE_DIR,
        REVIEWED_CARDS_DIR as _CFG_REVIEWED_CARDS_DIR,
        ensure_directories,
        format_print_run,
        sanitize_filename_part,
    )

    ensure_directories()
    eff_input_path = _CFG_INPUT_PATH
    eff_fallback_scan_path = _CFG_FALLBACK_SCAN_PATH
    eff_archive_scan_path = _CFG_ARCHIVE_SCAN_PATH
    eff_processed_archive_dir = _CFG_PROCESSED_ARCHIVE_DIR
    eff_reviewed_cards_dir = _CFG_REVIEWED_CARDS_DIR

    batch_dir = Path(batch_dir)
    batch_name = batch_dir.name
    man_p = batch_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.exists():
        return {"success": False, "batch_name": batch_name, "committed_cards": 0, "error": f"Manifest not found in {batch_dir}"}

    batch_df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
    if batch_df.empty:
        return {"success": False, "batch_name": batch_name, "committed_cards": 0, "error": f"Batch '{batch_name}' has 0 cards to commit."}

    # Capture batch_geometry_manifest.json & batch_ingest_report.json BEFORE batch_dir is archived
    geom_manifest = _load_batch_geometry_manifest(batch_dir)
    ingest_report = _load_batch_ingest_report(batch_dir)

    prev_inv_df = load_inventory_df()
    existing_skus: set[str] = set()
    max_sku_num = 1000000
    if not prev_inv_df.empty and "SKU" in prev_inv_df.columns:
        for s_v in prev_inv_df["SKU"].astype(str).str.strip().tolist():
            if s_v:
                existing_skus.add(s_v)
                if s_v.isdigit():
                    max_sku_num = max(max_sku_num, int(s_v))

    today_str = datetime.now().strftime("%Y-%m-%d")
    new_rows: list[dict] = []
    proto_candidates: list[dict] = []
    moved_images = 0
    total_batch_rows = len(batch_df)

    if log_cb:
        log_cb(f"📂 Committing batch '{batch_name}' ({total_batch_rows:,} card(s), move_and_archive={move_images_and_archive})...")

    for row_pos, (_, r) in enumerate(batch_df.iterrows(), 1):
        orig_sku_s = str(r.get("SKU") or "").strip()
        sku_s = orig_sku_s
        if not sku_s or sku_s in existing_skus:
            max_sku_num += 1
            sku_s = f"{max_sku_num:07d}"
        existing_skus.add(sku_s)

        set_n = normalize_set_name(r.get("Set")) or "Unknown Set"
        sub_n = str(r.get("Subset_Parallel") or r.get("Subset") or "Base").strip() or "Base"
        cnum_n = str(r.get("Card_Number") or r.get("Card Number") or "0").strip().lstrip("#")
        plr_n = str(r.get("Player") or "Unknown Player").strip()
        tm_n = str(r.get("Team") or "").strip()
        pr_n = "" if canonical_subset_key(sub_n, set_n) == "BASE" else format_print_run(r.get("Print_Run") or r.get("Print Run") or "")

        dest_set_dir = eff_reviewed_cards_dir / sanitize_filename_part(set_n)
        dest_set_dir.mkdir(parents=True, exist_ok=True)
        old_f_v2 = str(r.get("Front_File") or "").strip()
        old_b_v2 = str(r.get("Back_File") or "").strip()
        f_ext_v2 = _extract_card_image_ext(old_f_v2)
        b_ext_v2 = _extract_card_image_ext(old_b_v2 or old_f_v2)
        canon_f, canon_b, canon_c = build_card_image_filenames(
            set_n, sub_n, cnum_n, plr_n, sku_s, ext=f_ext_v2
        )
        if b_ext_v2 != f_ext_v2:
            _, canon_b, _ = build_card_image_filenames(
                set_n, sub_n, cnum_n, plr_n, sku_s, ext=b_ext_v2
            )

        final_files = {"Front_File": "", "Back_File": "", "Corners_File": ""}
        for col_f, canon_fn in (("Front_File", canon_f), ("Back_File", canon_b), ("Corners_File", canon_c)):
            old_fn = str(r.get(col_f) or "").strip()
            src_fp = (batch_dir / old_fn) if old_fn else None
            if src_fp is not None and src_fp.exists() and src_fp.is_file():
                dst_fp = dest_set_dir / canon_fn
                if move_images_and_archive:
                    if _safe_move_file_overwrite(src_fp, dst_fp):
                        moved_images += 1
                        final_files[col_f] = canon_fn
                    else:
                        final_files[col_f] = old_fn
                else:
                    try:
                        shutil.copy2(str(src_fp), str(dst_fp))
                        moved_images += 1
                        final_files[col_f] = canon_fn
                    except Exception:
                        final_files[col_f] = old_fn
                if col_f in ("Front_File", "Back_File"):
                    _carry_raw_original_image(
                        batch_dir,
                        old_fn,
                        dest_set_dir,
                        final_files[col_f] or canon_fn,
                        move_file=move_images_and_archive,
                    )
            elif old_fn:
                final_files[col_f] = old_fn
                if col_f in ("Front_File", "Back_File"):
                    _carry_raw_original_image(
                        batch_dir,
                        old_fn,
                        dest_set_dir,
                        canon_fn,
                        move_file=move_images_and_archive,
                    )

        proto_candidates.append({
            "orig_sku": orig_sku_s,
            "sku": sku_s,
            "set_name": set_n,
            "subset_name": sub_n,
            "old_front_file": old_f_v2,
            "initial_front_file": final_files["Front_File"],
        })

        inv_rec = {col: "" for col in EFFECTIVE_INVENTORY_COLUMNS}
        inv_rec.update({
            "SKU": sku_s,
            "Set": set_n,
            "Subset": sub_n,
            "Card Number": cnum_n,
            "Player": plr_n,
            "Team": tm_n,
            "Print Run": pr_n,
            "Attributes": str(r.get("Attributes") or "").strip(),
            "Copy_Number": str(r.get("Copy_Number") or "1").strip(),
            "Status": str(r.get("Status") or "In Stock").strip() or "In Stock",
            "Hold_Tag": str(r.get("Hold_Tag") or "For Sale").strip() or "For Sale",
            "Print Label": resolve_print_label_value(r),
            "Label_Printed": "True" if resolve_print_label_value(r) == "No" else "False",
            "Needs_Review": str(r.get("Needs_Review") or "False").strip() or "False",
            "Source_Batch": batch_name,
            "Date_Added": today_str,
            "Front_File": final_files["Front_File"],
            "Back_File": final_files["Back_File"],
            "Corners_File": final_files["Corners_File"],
            "Matched_Template_Front": str(r.get("Matched_Template_Front") or "").strip(),
            "Matched_Template_Back": str(r.get("Matched_Template_Back") or "").strip(),
            "OCR_Confidence": str(r.get("OCR_Confidence") or "").strip(),
            "Template_Similarity": str(r.get("Template_Similarity") or "").strip(),
            "Est_Grade": str(r.get("Est_Grade") or "").strip(),
            "Est_PSA": str(r.get("Est_PSA") or "").strip(),
            "Est_BGS": str(r.get("Est_BGS") or "").strip(),
            "Centering_LR": str(r.get("Centering_LR") or "").strip(),
            "Centering_TB": str(r.get("Centering_TB") or "").strip(),
            "Sub_Centering": str(r.get("Sub_Centering") or "").strip(),
            "Sub_Corners": str(r.get("Sub_Corners") or "").strip(),
            "Sub_Edges": str(r.get("Sub_Edges") or "").strip(),
            "Sub_Surface": str(r.get("Sub_Surface") or "").strip(),
            "Grading_Notes": str(r.get("Grading_Notes") or "").strip(),
            "Raw_Price": str(r.get("Raw_Price") or "").strip(),
            "Valuation_Source": str(r.get("Valuation_Source") or "").strip() or (
                "Uncomped" if not str(r.get("Raw_Price") or "").strip() else "Verified SCP Exact"
            ),
            "Min_Sale_Price": str(r.get("Min_Sale_Price") or "").strip(),
            "Rec_Sale_Price": str(r.get("Rec_Sale_Price") or r.get("Raw_Price") or "").strip(),
            "PSA_9_Price": str(r.get("PSA_9_Price") or "").strip(),
            "BGS_9_5_Price": str(r.get("BGS_9_5_Price") or "").strip(),
            "PSA_10_Price": str(r.get("PSA_10_Price") or "").strip(),
            "Est_Graded_PSA": str(r.get("Est_Graded_PSA") or "").strip(),
            "Est_Graded_BGS": str(r.get("Est_Graded_BGS") or "").strip(),
            "EV_PSA": str(r.get("EV_PSA") or "").strip(),
            "EV_BGS": str(r.get("EV_BGS") or "").strip(),
            "Best_Grader": str(r.get("Best_Grader") or "").strip(),
            "Max_Net_Gain": str(r.get("Max_Net_Gain") or "").strip(),
            "Recommended_Action": str(r.get("Recommended_Action") or "").strip(),
        })
        inv_rec.update(normalize_graded_fields(r))
        new_rows.append(inv_rec)
        if progress_callback is not None:
            progress_callback(row_pos, total_batch_rows, inv_rec)

    if log_cb:
        log_cb(f"  💾 Moved {moved_images:,} scan image(s) to _My_Collection. Syncing copy numbers & writing Inventory.csv...")

    new_df = pd.DataFrame(new_rows, columns=EFFECTIVE_INVENTORY_COLUMNS)
    synced_df = new_df
    inv_lock = INVENTORY_FILE.with_suffix(".csv.lock")
    with interprocess_file_lock(inv_lock):
        latest_inv_df = load_inventory_df()
        combined_df = new_df if latest_inv_df.empty else pd.concat([latest_inv_df, new_df], ignore_index=True)
        combined_df = assign_missing_skus(combined_df)
        try:
            synced_df, _ = sync_inventory_copy_numbers_and_files(combined_df, previous_inv_df=latest_inv_df)
        except Exception:
            synced_df = combined_df
        save_inventory_df(synced_df)

    # Mark committed immediately before archive moves so UI never sees a ghost batch
    try:
        (batch_dir / "_COMMITTED.lock").write_text(
            f"Committed {len(new_rows)} cards to Inventory.csv on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
            encoding="utf-8",
        )
    except Exception:
        pass

    archived_scans = False
    archived_batch = False
    archive_warnings: list[str] = []
    archive_paths: dict[str, Any] = {"batch": None, "scans": []}
    if move_images_and_archive:
        src_scan_dirs = _resolve_source_scan_dirs_for_batch(
            batch_dir=batch_dir,
            batch_df=batch_df,
            input_path=eff_input_path,
            fallback_scan_path=eff_fallback_scan_path,
            ingest_report=ingest_report,
        )
        for raw_scan_dir in src_scan_dirs:
            ready_ok, ready_warn = _check_source_scan_dir_ready_for_archive(raw_scan_dir, batch_dir, batch_df)
            if not ready_ok:
                archive_warnings.append(ready_warn)
                if log_cb:
                    log_cb(f"  ⚠️ {ready_warn}")
                continue
            if log_cb:
                log_cb(f"  📦 Archiving raw scanner folder '{raw_scan_dir.name}' -> {eff_archive_scan_path / raw_scan_dir.name} ...")
            ok_s, dst_s, warn_s = _archive_directory_atomic(raw_scan_dir, eff_archive_scan_path / raw_scan_dir.name)
            if dst_s is not None:
                archive_paths["scans"].append(str(dst_s))
            if ok_s:
                archived_scans = True
            elif warn_s:
                archive_warnings.append(warn_s)
                if log_cb:
                    log_cb(f"  ⚠️ Archive warning (raw scans): {warn_s}")

        try:
            from Core.image_deskew import prune_empty_raw_originals_for_dir
            prune_empty_raw_originals_for_dir(batch_dir)
        except Exception:
            pass
        if log_cb:
            log_cb(f"  📦 Archiving committed batch folder -> {eff_processed_archive_dir / batch_name} ...")
        ok_b, dst_b, warn_b = _archive_directory_atomic(batch_dir, eff_processed_archive_dir / batch_name)
        if dst_b is not None:
            archive_paths["batch"] = str(dst_b)
        if ok_b:
            archived_batch = True
        elif warn_b:
            archive_warnings.append(warn_b)
            if log_cb:
                log_cb(f"  ⚠️ Archive warning (batch folder): {warn_b}")

    archive_warning_str = "; ".join(w for w in archive_warnings if w)
    archived_ok = bool(move_images_and_archive and archived_batch and not archive_warning_str)

    # Self-learning loop: feed confirmed Front scans into LocalScannerPrototypeBank (non-blocking)
    prototypes_recorded = 0
    try:
        synced_by_sku: dict[str, dict] = {}
        if isinstance(synced_df, pd.DataFrame) and not synced_df.empty and "SKU" in synced_df.columns:
            for _, s_row in synced_df.iterrows():
                s_key = str(s_row.get("SKU") or "").strip()
                if s_key:
                    synced_by_sku[s_key] = {
                        "set_name": normalize_set_name(s_row.get("Set")),
                        "subset_name": str(s_row.get("Subset") or "").strip(),
                        "front_file": str(s_row.get("Front_File") or "").strip(),
                    }

        proto_items: list[dict] = []
        for cand in proto_candidates:
            s_info = synced_by_sku.get(cand["sku"], {})
            final_set = s_info.get("set_name") or cand["set_name"]
            final_sub = s_info.get("subset_name") or cand["subset_name"]
            synced_front_fn = s_info.get("front_file") or ""
            init_front_fn = cand["initial_front_file"]
            old_front_fn = cand["old_front_file"]

            candidate_paths: list[Path] = []
            if synced_front_fn:
                candidate_paths.append(eff_reviewed_cards_dir / sanitize_filename_part(final_set) / synced_front_fn)
            if init_front_fn:
                candidate_paths.append(eff_reviewed_cards_dir / sanitize_filename_part(cand["set_name"]) / init_front_fn)
            if old_front_fn:
                candidate_paths.append(batch_dir / old_front_fn)
                if archive_paths.get("batch"):
                    candidate_paths.append(Path(archive_paths["batch"]) / old_front_fn)
                candidate_paths.append(eff_processed_archive_dir / batch_name / old_front_fn)

            proto_items.append({
                "orig_sku": cand["orig_sku"],
                "sku": cand["sku"],
                "set_name": final_set,
                "subset_name": final_sub,
                "front_paths": candidate_paths,
            })

        prototypes_recorded = _record_committed_cards_to_prototype_bank(
            proto_items,
            geom_manifest=geom_manifest,
            log_cb=log_cb,
        )
    except Exception as proto_outer_err:
        if log_cb:
            log_cb(f"  [!] Warning: Prototype self-learning loop skipped: {proto_outer_err}")

    # Refresh visual pipeline caches after committing batch rows & images (non-blocking)
    try:
        committed_sets_v2: list[str] = []
        seen_s2: set[str] = set()
        for r_item in new_rows:
            sv = normalize_set_name(r_item.get("Set"))
            if sv and sv.lower() not in seen_s2:
                seen_s2.add(sv.lower())
                committed_sets_v2.append(sv)
        from Core.vision_grader import invalidate_all_visual_caches

        invalidate_all_visual_caches(
            reason="batch_commit",
            changed_sets=committed_sets_v2 or None,
            purge_disk_caches=True,
        )
        if log_cb:
            log_cb(f"  🔄 Visual pipeline caches refreshed for {committed_sets_v2 or ['all sets']}")
    except Exception as vis_err:
        if log_cb:
            log_cb(f"  [!] Warning: Visual pipeline cache refresh skipped: {vis_err}")

    sales_strategy_res = None
    if recalculate_sales_strategy:
        try:
            from Core.sales_engine import recalculate_sales_strategy_from_cache
            sales_strategy_res = recalculate_sales_strategy_from_cache(
                save_inventory=True,
                trigger_source="auto_on_commit",
            )
            if log_cb:
                log_cb(
                    f"  📈 Auto-recalculated Sales Strategy from cached comps: "
                    f"Unit COGS=${sales_strategy_res['summary'].get('overall_unit_cogs', 0.0):.2f} | "
                    f"Verified Market=${sales_strategy_res.get('total_verified_market_value', 0.0):,.2f} "
                    f"({sales_strategy_res.get('comped_cards_count', 0)} comped, "
                    f"{sales_strategy_res.get('uncomped_cards_count', 0)} uncomped) | "
                    f"Lots={sales_strategy_res.get('lots_count', 0)}"
                )
        except Exception as strat_err:
            if log_cb:
                log_cb(f"  [!] Warning: Auto Sales Strategy recalculation skipped: {strat_err}")

    if log_cb:
        log_cb(
            f"  ✅ Batch '{batch_name}' committed: {len(new_rows):,} card(s) added to Inventory.csv "
            f"(Source_Batch={batch_name} | images moved={moved_images:,} | raw PDFs archived={archived_scans} | prototypes={prototypes_recorded:,})."
        )

    return {
        "success": True,
        "batch_name": batch_name,
        "committed_cards": len(new_rows),
        "moved_images": moved_images,
        "archived": archived_ok,
        "archived_scans": archived_scans,
        "archived_batch": archived_batch,
        "archive_paths": archive_paths,
        "archive_warning": archive_warning_str,
        "prototypes_recorded": prototypes_recorded,
        "sales_strategy_recalculated": bool(sales_strategy_res and sales_strategy_res.get("success")),
        "sales_strategy_summary": (sales_strategy_res or {}).get("summary", {}),
    }


def commit_batches(
    batch_names,
    move_images: bool = True,
    wait_phase2: bool = False,
    recalculate_sales_strategy: bool = True,
    auto_park_holdouts: bool = False,
    commit_ready_only: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, int, dict], None]] = None,
) -> dict:
    """
    Two-Phase Batch Commit Engine (`Core/commit_pipeline.py`):
      - Phase 1 (Fast Foreground): active scan_ingest lock guard, hard Unknown-Set commit guard,
        optional `auto_park_holdouts` / `_Parked_Unknowns` partial `commit_ready_only`,
        idempotent SKU deduplication, deferred Guided Review renames / F-B swaps / rotations /
        Stage-1 raw materialization, fast os.replace moves to _My_Collection, single end-of-commit
        Copy_Number sync & Sales Strategy recalculation, and immediate _COMMITTED.lock stamp.
      - Phase 2 (Detached Background Worker unless wait_phase2=True): raw & batch archival to
        ARCHIVE_DIR, Scanner_Prototypes updates, and visual cache refresh.
    """
    from Core.commit_pipeline import commit_batches as _commit_batches_impl

    return _commit_batches_impl(
        batch_names=batch_names,
        move_images=move_images,
        wait_phase2=wait_phase2,
        recalculate_sales_strategy=recalculate_sales_strategy,
        auto_park_holdouts=auto_park_holdouts,
        commit_ready_only=commit_ready_only,
        log_cb=log_cb,
        progress_cb=progress_cb,
    )


# ==============================================================================
# 7. GRADED CARD GROUPING, IMAGE REPLACEMENT & SLAB CONVERSION HELPERS
# ==============================================================================
def _parse_numeric_price(val) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace("$", "").replace(",", "")
    if not s:
        return None
    try:
        num = float(s)
        return num if num >= 0 else None
    except ValueError:
        return None


def _normalize_image_ext(ext: str, default: str = ".png") -> str:
    s = str(ext or "").strip().lower()
    if s and not s.startswith("."):
        s = "." + s
    return s if s in _CARD_IMAGE_EXTENSIONS else default


def _validate_pil_image_bytes(img_bytes: bytes, side_label: str) -> None:
    if not isinstance(img_bytes, (bytes, bytearray)) or len(img_bytes) == 0:
        raise ValueError(f"Empty {side_label} image bytes.")
    from PIL import Image

    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im.load()
    except Exception as exc:
        raise ValueError(f"Invalid {side_label} image bytes: {exc}") from exc


def group_inventory_with_graded_separation(inv_df: pd.DataFrame) -> pd.DataFrame:
    """
    Groups inventory rows by (Set, Subset, Card Number, Player, graded_group_key),
    ensuring Raw cards never merge with Graded slabs and graded copies split strictly
    by (Grading_Company, Graded_Grade).
    """
    out_cols = [
        "Set",
        "Subset",
        "Card Number",
        "Player",
        "Is_Graded",
        "Grading_Company",
        "Graded_Grade",
        "Graded_Badge",
        "Total_Owned",
        "SKUs",
        "Cert_Numbers",
        "Avg_Value",
        "Total_Value",
        "Front_File",
        "Back_File",
    ]
    if inv_df is None or inv_df.empty:
        return pd.DataFrame(columns=out_cols)

    c_col = "Card Number" if "Card Number" in inv_df.columns else ("Card_Number" if "Card_Number" in inv_df.columns else None)
    s_col = "Subset" if "Subset" in inv_df.columns else ("Subset_Parallel" if "Subset_Parallel" in inv_df.columns else None)

    buckets: dict[tuple[str, str, str, str, tuple[str, str, str]], dict] = {}
    for _, row in inv_df.iterrows():
        set_name = normalize_set_name(row.get("Set", ""))
        sub_name = str(row.get(s_col, "Base") if s_col else "Base").strip() or "Base"
        cnum = str(row.get(c_col, "") if c_col else "").strip().lstrip("#")
        player = str(row.get("Player", "")).strip()
        g_key = graded_group_key(row)
        norm_g = normalize_graded_fields(row)

        bucket_key = (
            norm(set_name),
            canonical_subset_key(sub_name, set_name),
            norm(cnum),
            norm(player),
            g_key,
        )
        if bucket_key not in buckets:
            buckets[bucket_key] = {
                "Set": set_name,
                "Subset": sub_name,
                "Card Number": cnum,
                "Player": player,
                "Is_Graded": norm_g["Is_Graded"],
                "Grading_Company": norm_g["Grading_Company"],
                "Graded_Grade": norm_g["Graded_Grade"],
                "Graded_Badge": format_graded_badge(norm_g),
                "Total_Owned": 0,
                "SKUs": [],
                "Cert_Numbers": [],
                "_prices": [],
                "Front_File": "",
                "Back_File": "",
            }

        b = buckets[bucket_key]
        b["Total_Owned"] += 1

        sku_str = str(row.get("SKU", "")).strip()
        if sku_str and sku_str not in b["SKUs"]:
            b["SKUs"].append(sku_str)

        cert_str = norm_g["Cert_Number"]
        if cert_str and cert_str not in b["Cert_Numbers"]:
            b["Cert_Numbers"].append(cert_str)

        price_val = _parse_numeric_price(row.get("Rec_Sale_Price"))
        if price_val is None:
            price_val = _parse_numeric_price(row.get("Raw_Price"))
        if price_val is not None:
            b["_prices"].append(price_val)

        if not b["Front_File"]:
            ff = str(row.get("Front_File", "")).strip()
            if ff:
                b["Front_File"] = ff
        if not b["Back_File"]:
            bf = str(row.get("Back_File", "")).strip()
            if bf:
                b["Back_File"] = bf

    rows_out = []
    for b in buckets.values():
        prices = b.pop("_prices")
        total_val = round(sum(prices), 2) if prices else 0.0
        avg_val = round(total_val / len(prices), 2) if prices else 0.0
        b["Avg_Value"] = avg_val
        b["Total_Value"] = total_val
        rows_out.append(b)

    return pd.DataFrame(rows_out, columns=out_cols)


def _invoke_pregrade_fn(
    pregrade_fn: Callable,
    front_img,
    back_img,
    diagnostics_path: Optional[Path],
    sku: str,
    front_file: str,
    back_file: str,
) -> dict:
    """Invokes `estimate_card_pregrade` or an injected test stub with only supported kwargs."""
    candidate_kwargs = {
        "diagnostics_path": diagnostics_path,
        "sku": sku,
        "front_file": front_file,
        "back_file": back_file,
    }
    try:
        sig = inspect.signature(pregrade_fn)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_varkw:
            filtered = candidate_kwargs
        else:
            filtered = {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
        res = pregrade_fn(front_img, back_img, **filtered)
    except (TypeError, ValueError):
        res = pregrade_fn(front_img, back_img)
    if isinstance(res, tuple) and res:
        res = res[0]
    return res if isinstance(res, dict) else {}


def replace_inventory_card_images(
    sku: str,
    front_bytes: Optional[bytes] = None,
    back_bytes: Optional[bytes] = None,
    front_ext: str = ".png",
    back_ext: str = ".png",
    rerun_grading: bool = True,
    corner_sheet_fn=None,
    pregrade_fn=None,
) -> dict:
    """
    Atomically replaces Front and/or Back images for an existing inventory SKU in
    `REVIEWED_CARDS_DIR / <Set>/` and `_Raw_Originals/`.
      - For Raw cards with `rerun_grading=True`, regenerates `_C.jpg` and re-runs
        `estimate_card_pregrade`, updating all grading fields in `Inventory.csv`.
      - For Graded cards, explicitly skips corner imaging and raw grade estimation,
        leaving `Corners_File` blank.
    """
    from PIL import Image

    sku_str = str(sku or "").strip()
    if not sku_str:
        return {"success": False, "error": "SKU is required."}
    if front_bytes is None and back_bytes is None:
        return {"success": False, "error": "At least one of front_bytes or back_bytes must be provided."}

    try:
        if front_bytes is not None:
            _validate_pil_image_bytes(front_bytes, "front")
        if back_bytes is not None:
            _validate_pil_image_bytes(back_bytes, "back")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    inv_df = load_inventory_df()
    if inv_df.empty or "SKU" not in inv_df.columns:
        return {"success": False, "error": f"SKU '{sku_str}' not found in Inventory.csv."}
    matches = inv_df[inv_df["SKU"].astype(str).str.strip() == sku_str]
    if matches.empty:
        return {"success": False, "error": f"SKU '{sku_str}' not found in Inventory.csv."}

    row = matches.iloc[0].to_dict()
    set_name = normalize_set_name(row.get("Set", "")) or "Unknown Set"
    sub_name = str(row.get("Subset", "Base")).strip() or "Base"
    cnum_str = str(row.get("Card Number", "0")).strip().lstrip("#") or "0"
    player_name = str(row.get("Player", "Unknown Player")).strip() or "Unknown Player"

    target_set_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(set_name)
    target_set_dir.mkdir(parents=True, exist_ok=True)

    f_ext = _normalize_image_ext(front_ext, default=".png")
    b_ext = _normalize_image_ext(back_ext, default=".png")

    existing_f = str(row.get("Front_File", "")).strip()
    existing_b = str(row.get("Back_File", "")).strip()

    canon_f, _, canon_c = build_card_image_filenames(set_name, sub_name, cnum_str, player_name, sku_str, ext=f_ext)
    _, canon_b, _ = build_card_image_filenames(set_name, sub_name, cnum_str, player_name, sku_str, ext=b_ext)

    final_f = canon_f if front_bytes is not None else (existing_f or canon_f)
    final_b = canon_b if back_bytes is not None else (existing_b or canon_b)
    replaced_sides: list[str] = []

    from Core.image_deskew import ensure_raw_original_backup

    if front_bytes is not None:
        front_dst = target_set_dir / final_f
        atomic_write_bytes(front_dst, lambda tmp_p: tmp_p.write_bytes(front_bytes))
        ensure_raw_original_backup(front_dst, force_overwrite=True)
        replaced_sides.append("front")

    if back_bytes is not None:
        back_dst = target_set_dir / final_b
        atomic_write_bytes(back_dst, lambda tmp_p: tmp_p.write_bytes(back_bytes))
        ensure_raw_original_backup(back_dst, force_overwrite=True)
        replaced_sides.append("back")

    card_is_graded = is_card_graded(row)
    skipped_grading = True
    skipped_corner_imaging = True
    grading_summary: dict = {}
    updates: dict[str, str] = {}

    if front_bytes is not None:
        updates["Front_File"] = final_f
    if back_bytes is not None:
        updates["Back_File"] = final_b

    if card_is_graded:
        updates["Corners_File"] = ""
    elif rerun_grading:
        front_path = target_set_dir / final_f if final_f else None
        back_path = target_set_dir / final_b if final_b else None

        front_img = None
        back_img = None
        if front_path is not None and front_path.exists():
            with Image.open(front_path) as im_f:
                front_img = im_f.convert("RGB").copy()
        if back_path is not None and back_path.exists():
            with Image.open(back_path) as im_b:
                back_img = im_b.convert("RGB").copy()

        if front_img is None and back_img is not None:
            front_img = back_img.copy()
        if back_img is None and front_img is not None:
            back_img = front_img.copy()

        if front_img is not None and back_img is not None:
            if corner_sheet_fn is None or pregrade_fn is None:
                from Core import vision_grader as _vg
                if corner_sheet_fn is None:
                    corner_sheet_fn = _vg.build_corners_inspection_sheet
                if pregrade_fn is None:
                    pregrade_fn = _vg.estimate_card_pregrade
                diag_path = _vg.get_grading_diagnostics_path(
                    sku=sku_str,
                    target_type="inventory",
                    front_file=final_f,
                )
            else:
                try:
                    from Core.vision_grader import get_grading_diagnostics_path
                    diag_path = get_grading_diagnostics_path(
                        sku=sku_str,
                        target_type="inventory",
                        front_file=final_f,
                    )
                except Exception:
                    diag_path = None

            corners_img = corner_sheet_fn(front_img, back_img)
            if corners_img is not None:
                atomic_write_bytes(
                    target_set_dir / canon_c,
                    lambda tmp_p: corners_img.convert("RGB").save(tmp_p, format="JPEG", quality=92),
                )
                updates["Corners_File"] = canon_c
                skipped_corner_imaging = False

            grade_res = _invoke_pregrade_fn(
                pregrade_fn,
                front_img,
                back_img,
                diagnostics_path=diag_path,
                sku=sku_str,
                front_file=final_f,
                back_file=final_b,
            )
            skipped_grading = False
            grading_summary = dict(grade_res)
            for g_col in (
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
            ):
                if g_col in grade_res:
                    updates[g_col] = str(grade_res.get(g_col, "") or "").strip()

    updated_card_holder: dict = {}

    def _mutate(df: pd.DataFrame) -> pd.DataFrame:
        mask = df["SKU"].astype(str).str.strip() == sku_str
        if not mask.any():
            return df
        idx = df.index[mask][0]
        for k, v in updates.items():
            if k in df.columns:
                df.at[idx, k] = v
        updated_card_holder.update(df.loc[idx].to_dict())
        return df

    update_inventory_df_atomic(_mutate)

    return {
        "success": True,
        "sku": sku_str,
        "replaced_sides": replaced_sides,
        "is_graded": bool(card_is_graded),
        "skipped_grading": bool(skipped_grading),
        "skipped_corner_imaging": bool(skipped_corner_imaging),
        "grading_summary": grading_summary,
        "card": updated_card_holder,
        "imageCacheBust": int(time.time() * 1000),
    }


def apply_grading_info_to_sku(
    sku: str,
    grading_info: dict,
    front_bytes: Optional[bytes] = None,
    back_bytes: Optional[bytes] = None,
    front_ext: str = ".png",
    back_ext: str = ".png",
) -> dict:
    """
    Converts/updates an inventory SKU as a Graded Slab atomically:
      - Sets Is_Graded="True", Skip_Label="True", and normalized graded metadata.
      - Clears raw pre-grading fields (Est_*, Centering_*, Sub_*, Corners_File).
      - Sets Best_Grader=<company>, Recommended_Action="GRADED SLAB".
      - Optionally writes slab Front/Back images (+ _Raw_Originals/) WITHOUT corner
        imaging or raw pre-grading.
      - Syncs copy numbers so the newly graded SKU separates from raw copies.
    """
    sku_str = str(sku or "").strip()
    if not sku_str:
        return {"success": False, "error": "SKU is required."}

    try:
        if front_bytes is not None:
            _validate_pil_image_bytes(front_bytes, "front")
        if back_bytes is not None:
            _validate_pil_image_bytes(back_bytes, "back")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    inv_df = load_inventory_df()
    if inv_df.empty or "SKU" not in inv_df.columns:
        return {"success": False, "error": f"SKU '{sku_str}' not found in Inventory.csv."}
    matches = inv_df[inv_df["SKU"].astype(str).str.strip() == sku_str]
    if matches.empty:
        return {"success": False, "error": f"SKU '{sku_str}' not found in Inventory.csv."}

    row = matches.iloc[0].to_dict()
    info = grading_info if isinstance(grading_info, dict) else {}

    merged_graded_input = {
        "Is_Graded": "True",
        "Grading_Company": info.get("Grading_Company", info.get("company", row.get("Grading_Company", ""))),
        "Graded_Grade": info.get("Graded_Grade", info.get("grade", row.get("Graded_Grade", ""))),
        "Cert_Number": info.get("Cert_Number", info.get("cert_number", row.get("Cert_Number", ""))),
        "Graded_Subgrades": info.get("Graded_Subgrades", info.get("subgrades", row.get("Graded_Subgrades", ""))),
        "Cert_Lookup_URL": info.get("Cert_Lookup_URL", info.get("cert_url", row.get("Cert_Lookup_URL", ""))),
        "Slab_Verified": info.get("Slab_Verified", info.get("verified", row.get("Slab_Verified", "False"))),
        "Skip_Label": "True",
    }
    norm_graded = normalize_graded_fields(merged_graded_input)
    norm_graded["Is_Graded"] = "True"
    norm_graded["Skip_Label"] = "True"

    set_name = normalize_set_name(row.get("Set", "")) or "Unknown Set"
    sub_name = str(row.get("Subset", "Base")).strip() or "Base"
    cnum_str = str(row.get("Card Number", "0")).strip().lstrip("#") or "0"
    player_name = str(row.get("Player", "Unknown Player")).strip() or "Unknown Player"

    file_updates: dict[str, str] = {}
    if front_bytes is not None or back_bytes is not None:
        target_set_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(set_name)
        target_set_dir.mkdir(parents=True, exist_ok=True)
        from Core.image_deskew import ensure_raw_original_backup

        if front_bytes is not None:
            f_ext = _normalize_image_ext(front_ext, default=".png")
            canon_f, _, _ = build_card_image_filenames(set_name, sub_name, cnum_str, player_name, sku_str, ext=f_ext)
            front_dst = target_set_dir / canon_f
            atomic_write_bytes(front_dst, lambda tmp_p: tmp_p.write_bytes(front_bytes))
            ensure_raw_original_backup(front_dst, force_overwrite=True)
            file_updates["Front_File"] = canon_f

        if back_bytes is not None:
            b_ext = _normalize_image_ext(back_ext, default=".png")
            _, canon_b, _ = build_card_image_filenames(set_name, sub_name, cnum_str, player_name, sku_str, ext=b_ext)
            back_dst = target_set_dir / canon_b
            atomic_write_bytes(back_dst, lambda tmp_p: tmp_p.write_bytes(back_bytes))
            ensure_raw_original_backup(back_dst, force_overwrite=True)
            file_updates["Back_File"] = canon_b

    valuation_updates: dict[str, str] = {}
    for v_col in ("Raw_Price", "Rec_Sale_Price", "Min_Sale_Price", "Valuation_Source"):
        if v_col in info and str(info.get(v_col, "") or "").strip():
            valuation_updates[v_col] = str(info[v_col]).strip()
    est_val = str(info.get("estimated_value", "") or "").strip()
    if est_val:
        clean_ev = est_val.lstrip("$").replace(",", "").strip()
        if clean_ev:
            valuation_updates.setdefault("Rec_Sale_Price", clean_ev)
            valuation_updates.setdefault("Min_Sale_Price", clean_ev)

    raw_clear_cols = (
        "Est_Grade",
        "Est_PSA",
        "Est_BGS",
        "Centering_LR",
        "Centering_TB",
        "Sub_Centering",
        "Sub_Corners",
        "Sub_Edges",
        "Sub_Surface",
        "Corners_File",
    )

    updated_card_holder: dict = {}

    def _mutate(df: pd.DataFrame) -> pd.DataFrame:
        prev_df = df.copy()
        mask = df["SKU"].astype(str).str.strip() == sku_str
        if not mask.any():
            return df
        idx = df.index[mask][0]

        for k, v in norm_graded.items():
            if k in df.columns:
                df.at[idx, k] = v
        if "Print Label" in df.columns:
            df.at[idx, "Print Label"] = "No"
        if "Label_Printed" in df.columns:
            df.at[idx, "Label_Printed"] = "True"
        for c_col in raw_clear_cols:
            if c_col in df.columns:
                df.at[idx, c_col] = ""
        if "Best_Grader" in df.columns:
            df.at[idx, "Best_Grader"] = norm_graded["Grading_Company"]
        if "Recommended_Action" in df.columns:
            df.at[idx, "Recommended_Action"] = "GRADED SLAB"
        for k, v in valuation_updates.items():
            if k in df.columns:
                df.at[idx, k] = v
        for k, v in file_updates.items():
            if k in df.columns:
                df.at[idx, k] = v

        synced_df, _ = sync_inventory_copy_numbers_and_files(df, previous_inv_df=prev_df)
        s_mask = synced_df["SKU"].astype(str).str.strip() == sku_str
        if s_mask.any():
            s_idx = synced_df.index[s_mask][0]
            if "Corners_File" in synced_df.columns:
                synced_df.at[s_idx, "Corners_File"] = ""
            updated_card_holder.update(synced_df.loc[s_idx].to_dict())
        return synced_df

    update_inventory_df_atomic(_mutate)

    return {
        "success": True,
        "sku": sku_str,
        "card": updated_card_holder,
        "skipped_grading": True,
        "skipped_corner_imaging": True,
        "imageCacheBust": int(time.time() * 1000),
    }
