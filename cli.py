from __future__ import annotations
# ==============================================================================
# cli.py - 6-SILO MULTI-PROCESS BACKGROUND WORKER, SAME-SILO QUEUE / PARALLEL
# ENGINE, UNIFIED SCHEDULED ACTIVITIES MANAGER & COMMAND-LINE RUNNER
# ==============================================================================
import argparse
import ast
import csv
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

warnings.filterwarnings(
    "ignore",
    message=r"builtin type (SwigPyPacked|SwigPyObject|swigvarlink) has no __module__ attribute",
    category=DeprecationWarning,
)

import pandas as pd

__version__ = "0.24.0-beta.45"
__last_updated__ = "2026-11-21 15:05:00"

_CLI_SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_HUB_DIR = r"C:\Tabulas Card Hub" if os.path.exists(r"C:\Tabulas Card Hub") else r"D:\OneDrive\Pictures\Cards"
_ROOT_DIR = Path(os.environ.get("CARDS_BASE_DIR", _DEFAULT_HUB_DIR))
for _sp in (_ROOT_DIR / "App", _ROOT_DIR):
    if _sp.exists() and str(_sp) not in sys.path:
        sys.path.insert(0, str(_sp))
if str(_CLI_SCRIPT_DIR) not in sys.path or sys.path[0] != str(_CLI_SCRIPT_DIR):
    if str(_CLI_SCRIPT_DIR) in sys.path:
        sys.path.remove(str(_CLI_SCRIPT_DIR))
    sys.path.insert(0, str(_CLI_SCRIPT_DIR))

from Core.config import (
    APP_DIR,
    APP_RELEASE_STAGE,
    APP_RELEASE_VERSION,
    ARCHIVE_DIR,
    ARCHIVE_LOGS_DIR,
    BASE_DIR,
    BATCHES_DIR,
    CHECKLIST_PATH,
    DAILY_LOGS_ROOT,
    GPU_LAUNCH_STAGGER_FILE,
    LOGS_DIR,
    REFERENCE_TEMPLATES_DIR,
    REPORTS_DIR,
    REVIEWED_CARDS_DIR,
    RUNTIME_CONFIG,
    SET_CHECKLISTS_DIR,
    SET_LIBRARY_CACHE_DIR,
    SET_LIBRARY_ROOT,
    TABULAS_VENV_PYTHON,
    UNPROCESSED_CARDS_DIR,
    atomic_write_text,
    ensure_directories,
    get_daily_log_dir,
    inspect_all_module_versions,
    interprocess_file_lock,
    sanitize_filename_part,
)
from Core.rate_learner import get_rate_learner
from Core.compute_backend import (
    GPU_USING_JOB_TYPES,
    MAX_CONCURRENT_SCAN_WORKERS as _DEFAULT_MAX_CONCURRENT_SCAN_WORKERS,
    get_effective_max_gpu_workers,
    get_effective_max_scan_workers,
    get_recommended_neural_batch_size,
    init_worker_compute_backend,
    probe_system_hardware,
    release_gpu_worker_slot,
)
MAX_CONCURRENT_SCAN_WORKERS = _DEFAULT_MAX_CONCURRENT_SCAN_WORKERS
from Core.neural_vision import build_or_update_neural_embedding_index, download_dinov2_small_model
from Core.database import (
    find_unarchived_scan_batches,
    load_inventory_df,
    load_master_checklist,
    merge_inventory_updates_by_sku,
    save_inventory_df,
)
from Core.market_engine import (
    refresh_dugout_vault_grading_tiers,
    refresh_inventory_market_valuations,
)
from Core.sales_engine import (
    generate_card_listing_copy,
    load_listing_drafts_df,
    save_listing_drafts_df,
)
from Core.scraper_engine import (
    CloudflareEdgeBlockPaused,
    DEFAULT_MAX_CARDS_PER_RUN,
    archive_existing_checklists_for_clean_slate,
    clear_cloudflare_action_required,
    crawl_tcdb_master_set_directory,
    get_live_scraper_monitor_meta,
    load_schedule_config,
    load_tracked_sets,
    mark_cloudflare_action_required,
    mode_download_all_catalog_images,
    mode_checklist_and_images_card_by_card,
    mode_image_update_pipeline,
    mode_missing_back_audit,
    mode_scraping_pipeline,
    repair_corrupted_checklists_and_processed_cards,
    clean_reference_library_names,
    repair_tcdb_set_directory,
    deduplicate_tracked_sets_and_directory,
    resume_saved_run,
    run_breakninja_pipeline,
    run_tcdb_checklist_pipeline,
    set_log_callback,
    set_pause_check_callback,
    set_pause_state_callback,
    set_progress_callback,
    set_stop_check_callback,
    sync_set_library_download_status,
)
from Core.batch_processor import (
    discover_incoming_scan_batches,
    process_scan_batch,
)
from Core.job_checkpoints import (
    delete_job_checkpoint,
    list_resumable_checkpoints,
    load_job_checkpoint,
    make_checkpoint_id,
    mark_checkpoint_completed,
    save_job_checkpoint,
)
from Core.vision_grader import (
    fix_card_rotations_and_regrade,
    index_set_templates_and_reviewed_cards,
    process_single_batch,
    regrade_batch_cards,
    regrade_inventory_cards,
    reidentify_batch_cards,
    reprocess_batch_cards_list,
    reprocess_inventory_skus,
)


def _ensure_secret_redaction_installed() -> None:
    """Installs Core.secret_vault log redaction filter safely at CLI/worker startup."""
    try:
        from Core.secret_vault import install_secret_redacting_filter

        install_secret_redacting_filter()
    except Exception:
        pass


_ensure_secret_redaction_installed()

# 8-Slot Dynamic Parallel Process Pool (`slot_1`..`slot_8`) + 2 Dedicated CPU Stage-2 Pre-Grade Lanes (`slot_polish_1`..`slot_polish_2`)
PROCESS_LANES = {
    "slot_1": {"name": "Worker Slot 1", "short_name": "Worker 1", "icon": "⚡", "port": 8501},
    "slot_2": {"name": "Worker Slot 2", "short_name": "Worker 2", "icon": "⚡", "port": 8502},
    "slot_3": {"name": "Worker Slot 3", "short_name": "Worker 3", "icon": "⚡", "port": 8503},
    "slot_4": {"name": "Worker Slot 4", "short_name": "Worker 4", "icon": "⚡", "port": 8504},
    "slot_5": {"name": "Worker Slot 5", "short_name": "Worker 5", "icon": "⚡", "port": 8505},
    "slot_6": {"name": "Worker Slot 6", "short_name": "Worker 6", "icon": "⚡", "port": 8506},
    "slot_7": {"name": "Worker Slot 7", "short_name": "Worker 7", "icon": "⚡", "port": 8507},
    "slot_8": {"name": "Worker Slot 8", "short_name": "Worker 8", "icon": "⚡", "port": 8508},
    "slot_polish_1": {
        "name": "Stage-2 CPU Pre-Grade Worker #1",
        "short_name": "Grade Worker #1",
        "icon": "📐",
        "port": 8509,
        "dedicated_job_type": "stage2_polish",
    },
    "slot_polish_2": {
        "name": "Stage-2 CPU Pre-Grade Worker #2",
        "short_name": "Grade Worker #2",
        "icon": "📐",
        "port": 8510,
        "dedicated_job_type": "stage2_polish",
    },
}

STAGE2_POLISH_LANE_KEYS: tuple[str, ...] = ("slot_polish_1", "slot_polish_2")


def _general_process_lane_keys() -> list[str]:
    """Returns the 8 general-purpose worker slots (`slot_1`..`slot_8`), respecting test monkeypatches."""
    gen = [sk for sk in PROCESS_LANES.keys() if not str(sk).startswith("slot_polish_")]
    return gen if gen else list(PROCESS_LANES.keys())


JOB_TYPE_ICON_MAP = {
    "scan_ingest": "📥",
    "stage2_polish": "📐",
    "reidentify_batch": "🧠",
    "redetect_parallels": "🎨",
    "regrade_batch": "🔄",
    "regrade_inventory": "🔄",
    "reprocess_inventory_skus": "🔄",
    "reprocess_batch_cards": "🔄",
    "reprocess_batch_from_scratch": "🔄",
    "fix_card_rotations": "↻",
    "install_directml": "⚡",
    "download_dinov2_model": "📥",
    "build_neural_index": "🧬",
    "visual_db_sync": "🧬",
    "commit_batches": "🎉",
    "grading_valuation_sale_prep": "💎",
    "tcdb_scrape": "🕷️",
    "tcdb_download_all_images": "📥",
    "tcdb_checklist_and_images": "⚡",
    "tcdb_upgrade": "✨",
    "tcdb_missing_back": "🔎",
    "tcdb_resume": "▶️",
    "tcdb_checklist_scrape": "🏛️",
    "repair_checklists": "🔧",
    "clean_reference_library": "🗂️",
    "deduplicate_tracked_sets": "🧹",
    "sync_set_library_status": "🔄",
    "rebuild_feature_cache": "🧠",
    "rebuild_prototypes": "🧬",
    "repair_tcdb_directory": "📊",
    "reconcile_downloads": "🔁",
    "crawl_tcdb_directory": "🌐",
    "refresh_market_valuations": "💰",
    "price_cards": "💵",
    "comc_rss_sync": "🏷️",
    "comc_rss_discover": "🔎",
    "slab_squatch_etl": "📊",
    "thesaurus_refresh": "🧬",
    "ai_disambiguate_batch": "🧠",
    "batch_generate_listings": "✍️",
    "system_startup": "🛠️",
    "system_maintenance": "🛠️",
}

# ONLY TCDB web scrapers serialize against each other (respecting TCDB's ~25 req/min Cloudflare rate limit).
# Everything else — including non-TCDB valuation jobs (`price_cards`, `refresh_market_valuations` via Core.valuation_engine;
# SportsCardsPro automated scraping is retired in v0.29), Dugout Vault, MLB StatsAPI, Wikipedia,
# Scan Ingestion, Card Reprocessing, Pre-Grading, Local Repairs/Syncs, and System Maintenance — runs in parallel!
TCDB_RATE_LIMITED_JOB_TYPES = {
    "tcdb_scrape",
    "tcdb_download_all_images",
    "tcdb_checklist_and_images",
    "tcdb_upgrade",
    "tcdb_missing_back",
    "tcdb_resume",
    "tcdb_checklist_scrape",
    "crawl_tcdb_directory",
}
HEAVY_TCDB_JOB_TYPES = TCDB_RATE_LIMITED_JOB_TYPES

ACTIVE_JOB_STATUSES: tuple[str, ...] = ("STARTING", "RUNNING", "PAUSED")

SINGLETON_JOB_TYPES: frozenset[str] = frozenset({
    "refresh_market_valuations",
    "comc_rss_sync",
    "comc_rss_discover",
    "neural_index_sync",
    "build_neural_index",
    "master_checklist_rollup",
    "refresh_pack_odds",
    "sync_set_library_status",
    "repair_checklists",
    "clean_reference_library",
    "repair_tcdb_directory",
    "deduplicate_tracked_sets",
    "thesaurus_refresh",
    "slab_squatch_etl",
    "system_maintenance",
})


def _build_valuation_mode_signature(job_type: str, pl: Optional[dict] = None) -> str:
    """
    Builds a mode+scope-aware deduplication signature for valuation jobs
    (`refresh_market_valuations` / `price_cards`).
    Identical mode+scope returns the same signature (409 dedup), while distinct
    modes (e.g. Revalue All vs Unvalued vs Stale) yield distinct signatures so they queue cleanly.
    """
    import hashlib as _hashlib

    p = pl if isinstance(pl, dict) else {}
    mode_s = str(p.get("mode") or "").strip().lower()
    if not mode_s:
        if p.get("unvalued_only") or str(p.get("scope") or "").strip().lower() == "unvalued_only":
            mode_s = "unvalued_only"
        elif p.get("needs_revalue_only"):
            mode_s = "stale_or_needs_revalue"
        elif p.get("force_refresh") or p.get("bypass_ttl_cache"):
            mode_s = "revalue_all"
        else:
            mode_s = "standard"

    raw_skus = p.get("skus") if isinstance(p.get("skus"), list) else (
        [p.get("sku") or p.get("SKU")] if (p.get("sku") or p.get("SKU")) else []
    )
    clean_skus = sorted({str(s).strip().upper() for s in raw_skus if str(s or "").strip()})
    scope: dict[str, object] = {
        "mode": mode_s,
        "set_filter": str(p.get("set_filter") or p.get("set_name") or "").strip().lower(),
        "batch": str(p.get("batch_name") or p.get("batchName") or "").strip().lower(),
        "skus": clean_skus,
    }
    digest = _hashlib.sha256(json.dumps(scope, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return f"singleton:refresh_market_valuations:{mode_s}:{digest}"


def build_job_target_signature(job_type: str, payload: Optional[dict] = None) -> str:
    """Builds a deterministic deduplication signature for an in-flight background job."""
    import hashlib as _hashlib

    jt = str(job_type or "").strip().lower()
    pl = payload if isinstance(payload, dict) else {}
    if jt in ("refresh_market_valuations", "price_cards"):
        has_skus = bool(pl.get("skus") or pl.get("sku") or pl.get("SKU"))
        has_batch = bool(str(pl.get("batch_name") or pl.get("batchName") or "").strip())
        if jt == "refresh_market_valuations" or (not has_skus and not has_batch):
            return _build_valuation_mode_signature(jt, pl)
    if jt in SINGLETON_JOB_TYPES:
        return f"singleton:{jt}"

    scope: dict[str, object] = {}
    b_name = str(pl.get("batch_name") or pl.get("batchName") or "").strip()
    if not b_name and pl.get("batch_dir"):
        b_name = Path(str(pl["batch_dir"])).name
    if b_name:
        scope["batch"] = b_name.lower()
    if isinstance(pl.get("batch_names"), list) and pl["batch_names"]:
        scope["batches"] = sorted(str(x).strip().lower() for x in pl["batch_names"] if str(x or "").strip())
    raw_skus = pl.get("skus") if isinstance(pl.get("skus"), list) else (
        [pl.get("sku") or pl.get("SKU")] if (pl.get("sku") or pl.get("SKU")) else []
    )
    clean_skus = sorted({str(s).strip().upper() for s in raw_skus if str(s or "").strip()})
    if clean_skus:
        scope["skus"] = clean_skus
    set_f = str(pl.get("set_filter") or pl.get("set_name") or "").strip()
    if set_f:
        scope["set"] = set_f.lower()
    if isinstance(pl.get("set_names"), list) and pl["set_names"]:
        scope["set_names"] = sorted(str(x).strip().lower() for x in pl["set_names"] if str(x or "").strip())
    if isinstance(pl.get("selected_tcdb_sets"), dict) and pl["selected_tcdb_sets"]:
        scope["tcdb_sets"] = sorted(str(k).strip().lower() for k in pl["selected_tcdb_sets"].keys())
    if isinstance(pl.get("target_queue"), dict) and pl["target_queue"]:
        scope["target_queue"] = sorted(str(k).strip().lower() for k in pl["target_queue"].keys())
    if isinstance(pl.get("feed_ids"), list) and pl["feed_ids"]:
        scope["feed_ids"] = sorted(str(x).strip().lower() for x in pl["feed_ids"] if str(x or "").strip())
    elif pl.get("feed_id"):
        scope["feed_ids"] = [str(pl.get("feed_id")).strip().lower()]
    if pl.get("target"):
        scope["target"] = str(pl["target"]).strip().lower()

    digest = _hashlib.sha256(json.dumps(scope, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return f"target:{jt}:{digest}"


def find_inflight_duplicate_job(
    job_type: str,
    payload: Optional[dict] = None,
    *,
    exclude_slot: Optional[str] = None,
) -> Optional[dict]:
    """
    Inspects active worker lanes (`STARTING` / `RUNNING` / `PAUSED` with a live PID or startup grace)
    and returns matching metadata if a singleton or identical `(job_type, target_signature)` job is active.
    """
    jt = str(job_type or "").strip().lower()
    if not jt:
        return None
    cand_sig = build_job_target_signature(jt, payload)
    excl = str(exclude_slot or "").strip()
    now_t = time.time()

    for sk in PROCESS_LANES.keys():
        if excl and sk == excl:
            continue
        st = get_active_job_state(lane=sk)
        status_s = str(st.get("status") or "").upper()
        if status_s not in ACTIVE_JOB_STATUSES:
            continue
        pid_val = int(st.get("pid", 0) or 0)
        start_ep = float(st.get("start_epoch") or 0.0)
        in_grace = (now_t - start_ep) < 25.0 if start_ep > 0 else False
        if pid_val > 0:
            if not _is_pid_running(pid_val) and not in_grace:
                continue
        elif not in_grace:
            continue

        active_jt = str(st.get("job_type") or "").strip().lower()
        active_sig = str(st.get("target_signature") or "").strip()
        if not active_sig:
            try:
                meta_pl = _read_lane_meta(sk).get("payload")
            except Exception:
                meta_pl = None
            active_sig = build_job_target_signature(active_jt, meta_pl if isinstance(meta_pl, dict) else None)

        is_dup = (
            (jt in SINGLETON_JOB_TYPES and jt != "refresh_market_valuations" and active_jt == jt)
            or (bool(active_sig) and active_sig == cand_sig)
        )
        if is_dup:
            return {
                "lane": sk,
                "pid": pid_val,
                "status": status_s,
                "job_type": active_jt,
                "title": str(st.get("title") or active_jt),
                "target_signature": active_sig,
                "job_id": str(st.get("job_id") or ""),
            }

    # Also check queued jobs across lanes so identical queued mode/scope returns 409
    for sk in _general_process_lane_keys():
        if excl and sk == excl:
            continue
        for q_item in load_lane_job_queue(sk):
            if not isinstance(q_item, dict):
                continue
            q_jt = str(q_item.get("job_type") or "").strip().lower()
            q_pl = q_item.get("payload") if isinstance(q_item.get("payload"), dict) else None
            q_sig = build_job_target_signature(q_jt, q_pl)
            if (jt in SINGLETON_JOB_TYPES and jt != "refresh_market_valuations" and q_jt == jt) or (
                bool(q_sig) and q_sig == cand_sig
            ):
                return {
                    "lane": sk,
                    "pid": 0,
                    "status": "QUEUED",
                    "job_type": q_jt,
                    "title": str(q_item.get("title") or q_jt),
                    "target_signature": q_sig,
                    "job_id": str(q_item.get("queue_id") or ""),
                }
    return None

_SLOT_DISPATCH_LOCK = threading.Lock()
GPU_WORKER_LAUNCH_STAGGER_SECONDS = 1.5
_LAST_GPU_LAUNCH_TS = 0.0


def _get_gpu_launch_stagger_seconds() -> float:
    raw = os.environ.get("TABULAS_GPU_LAUNCH_STAGGER_SEC", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except Exception:
            pass
    return max(0.0, float(GPU_WORKER_LAUNCH_STAGGER_SECONDS))


def _apply_gpu_worker_launch_stagger() -> float:
    """
    Spaces simultaneous GPU worker subprocess launches by ~1.5s so 6-8 DirectML
    (`DmlExecutionProvider`) sessions initialize cleanly without transient DXGI VRAM spikes.
    Returns actual seconds slept.
    """
    global _LAST_GPU_LAUNCH_TS
    stagger_s = _get_gpu_launch_stagger_seconds()
    now_t = time.time()
    last_ts = _LAST_GPU_LAUNCH_TS
    if GPU_LAUNCH_STAGGER_FILE.exists():
        try:
            raw_f = json.loads(GPU_LAUNCH_STAGGER_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(raw_f, dict):
                last_ts = max(last_ts, float(raw_f.get("last_launch_ts", 0.0) or 0.0))
        except Exception:
            pass
    slept = 0.0
    if stagger_s > 0.0 and last_ts > 0.0:
        elapsed = now_t - last_ts
        if 0.0 <= elapsed < stagger_s:
            slept = stagger_s - elapsed
            time.sleep(slept)
    launch_ts = time.time()
    _LAST_GPU_LAUNCH_TS = launch_ts
    try:
        atomic_write_text(
            GPU_LAUNCH_STAGGER_FILE,
            json.dumps({"last_launch_ts": launch_ts, "pid": os.getpid()}),
            encoding="utf-8",
        )
    except Exception:
        pass
    return slept


def _get_running_gpu_slots(exclude_slot: Optional[str] = None) -> list[str]:
    """Returns all worker slots (`slot_1`..`slot_8`) currently running/paused on a GPU-using job."""
    excl = base_lane_from_slot(exclude_slot) if exclude_slot else None
    running_gpu: list[str] = []
    for sk in PROCESS_LANES.keys():
        if excl and sk == excl:
            continue
        is_busy, st = _is_slot_currently_busy(sk)
        if is_busy and str(st.get("job_type") or "").strip() in GPU_USING_JOB_TYPES:
            running_gpu.append(sk)
    return running_gpu


def _get_effective_scan_worker_cap() -> int:
    """
    Returns effective max concurrent `scan_ingest` workers (default 3, bounded to 1..3
    unless explicitly overridden via `MAX_CONCURRENT_SCAN_WORKERS`).
    """
    if int(MAX_CONCURRENT_SCAN_WORKERS) != int(_DEFAULT_MAX_CONCURRENT_SCAN_WORKERS):
        return max(1, min(8, int(MAX_CONCURRENT_SCAN_WORKERS)))
    return max(1, min(int(MAX_CONCURRENT_SCAN_WORKERS), int(get_effective_max_scan_workers())))


def _get_running_scan_slots(exclude_slot: Optional[str] = None) -> list[str]:
    """Returns all worker slots (`slot_1`..`slot_8`) currently running/paused on `scan_ingest`."""
    excl = base_lane_from_slot(exclude_slot) if exclude_slot else None
    running_scan: list[str] = []
    for sk in PROCESS_LANES.keys():
        if excl and sk == excl:
            continue
        is_busy, st = _is_slot_currently_busy(sk)
        if is_busy and str(st.get("job_type") or "").strip() == "scan_ingest":
            running_scan.append(sk)
    return running_scan


def _extract_batch_names_from_job_payload(payload: Optional[dict], fallback_batch: str = "") -> set[str]:
    names: set[str] = set()
    if isinstance(payload, dict):
        b_list = payload.get("batch_names")
        if isinstance(b_list, list):
            for b in b_list:
                s = str(b or "").strip()
                if s:
                    names.add(s)
        b_single = str(payload.get("batch_name") or "").strip()
        if b_single:
            names.add(b_single)
    fb = str(fallback_batch or "").strip()
    if fb:
        names.add(fb)
    return names


def _get_active_or_queued_scan_batches() -> set[str]:
    """
    Returns the set of incoming batch names currently RUNNING, PAUSED, or QUEUED
    in the global scan queue or any `scan_ingest` worker slot so Process All never double-dispatches.
    """
    active_batches: set[str] = set()
    try:
        from Core.global_scan_queue import get_locked_scan_batches

        active_batches.update(get_locked_scan_batches().keys())
    except Exception:
        pass
    for sk in PROCESS_LANES.keys():
        is_busy, st = _is_slot_currently_busy(sk)
        if is_busy and str(st.get("job_type") or "").strip() == "scan_ingest":
            meta = _read_lane_meta(sk)
            active_batches.update(
                _extract_batch_names_from_job_payload(
                    meta.get("payload"),
                    fallback_batch=str(meta.get("batch_name") or ""),
                )
            )
        for q_item in load_lane_job_queue(sk):
            if isinstance(q_item, dict) and str(q_item.get("job_type") or "").strip() == "scan_ingest":
                active_batches.update(_extract_batch_names_from_job_payload(q_item.get("payload")))
    return active_batches


def _estimate_batch_remaining_units(batch_obj) -> int:
    """Returns estimated remaining (unprocessed) card units for an incoming batch object."""
    total_u = int(getattr(batch_obj, "total_card_units", 0) or 0)
    if total_u <= 0:
        return 0
    b_n = str(getattr(batch_obj, "batch_name", "") or "").strip()
    if not b_n:
        return total_u
    b_out_dir = BATCHES_DIR / sanitize_filename_part(b_n)
    b_man = b_out_dir / "Batch_Inventory_Manifest.csv"
    b_cp = b_out_dir / ".processed_pdfs.json"
    if not b_man.exists():
        return total_u
    try:
        b_df_chk = pd.read_csv(b_man, dtype=str, keep_default_na=False)
        done_rows = int((b_df_chk["SKU"].astype(str).str.strip() != "").sum()) if "SKU" in b_df_chk.columns else len(b_df_chk)
        if b_cp.exists():
            cp_m = json.loads(b_cp.read_text(encoding="utf-8-sig"))
            if isinstance(cp_m, dict):
                done_keys = {str(k).lower() for k in cp_m.keys()}
                return sum(
                    1
                    for unit in (getattr(batch_obj, "card_units", None) or [])
                    if unit.source_key.lower() not in done_keys
                    and unit.front_path.name.lower() not in done_keys
                )
        return max(0, total_u - done_rows)
    except Exception:
        return total_u


def _is_tcdb_rate_limited_job(job_type: str, payload: Optional[dict] = None, title: str = "") -> bool:
    """Returns True ONLY for jobs that actively scrape TCDB web endpoints (rate-limited by Cloudflare)."""
    jt = str(job_type or "").strip()
    if jt in TCDB_RATE_LIMITED_JOB_TYPES:
        return True
    if jt == "repair_tcdb_directory":
        if isinstance(payload, dict) and "fetch_missing_image_pct" in payload:
            return bool(payload.get("fetch_missing_image_pct", False))
        t_low = str(title or "").lower()
        return ("backfill" in t_low) or ("live" in t_low) or ("viewall" in t_low)
    return False


def _normalize_hook_set_name(raw_name: str) -> str:
    s = str(raw_name or "").strip()
    if not s:
        return ""
    if s.lower().startswith(("http://", "https://")) or "tcdb.com/" in s.lower():
        return ""
    return re.sub(r"\s+", " ", s.replace("_", " ")).strip()


def run_incremental_visual_db_sync(
    set_names: Optional[Sequence[str]] = None,
    *,
    reason: str = "post_download",
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Set-scoped incremental Visual DB sync:
      1. Bumps `reference_cache_generation.json` & clears in-memory reference caches.
      2. Runs incremental DINOv2 neural embedding update scoped to `set_names` (if installed).
      3. Runs incremental prototype composite rebuild scoped to `set_names`.
    """
    clean_sets = [str(s).strip() for s in (set_names or ()) if str(s or "").strip()]
    scope_lbl = ", ".join(clean_sets[:5]) + (f" (+{len(clean_sets) - 5} more)" if len(clean_sets) > 5 else "") if clean_sets else "all sets"

    def _emit(msg: str) -> None:
        if log_cb:
            try:
                log_cb(msg)
            except Exception:
                pass

    # Gracefully skip sets whose Reference Library folder does not exist (INFO, not WARN/ERROR)
    if clean_sets:
        valid_sets: list[str] = []
        skipped_missing_folders: list[str] = []
        for s_name in clean_sets:
            cand_dir = Path(REFERENCE_TEMPLATES_DIR) / sanitize_filename_part(s_name)
            cand_dir_raw = Path(REFERENCE_TEMPLATES_DIR) / s_name
            if cand_dir.is_dir() or cand_dir_raw.is_dir():
                valid_sets.append(s_name)
            else:
                skipped_missing_folders.append(s_name)
        if skipped_missing_folders:
            _emit(
                f"ℹ️ [Visual DB Sync] INFO: Skipping {len(skipped_missing_folders)} set(s) with no Reference Library folder yet: "
                + ", ".join(skipped_missing_folders[:5])
            )
        if not valid_sets:
            _emit("ℹ️ [Visual DB Sync] INFO: No existing Reference Library folders to sync — skipping cleanly.")
            return {
                "ok": True,
                "reason": reason,
                "set_names": [],
                "skipped_missing_folders": skipped_missing_folders,
                "neural": {"skipped": True, "newly_embedded": 0, "skipped_cached": 0},
                "prototypes": {"skipped": True},
            }
        clean_sets = valid_sets
        scope_lbl = ", ".join(clean_sets[:5]) + (f" (+{len(clean_sets) - 5} more)" if len(clean_sets) > 5 else "")

    try:
        from Core.review_api_helpers import bump_reference_cache_generation

        bump_reference_cache_generation(changed_sets=clean_sets or None, reason=reason)
    except Exception:
        pass

    neural_res: dict = {"skipped": False, "newly_embedded": 0, "skipped_cached": 0}
    try:
        from Core.neural_vision import build_or_update_neural_embedding_index

        _emit(f"🧬 [Visual DB Sync] Updating incremental DINOv2 embeddings ({scope_lbl})...")
        n_out = build_or_update_neural_embedding_index(
            set_names=clean_sets or None,
            force_rebuild=False,
            upgrade_legacy=False,
            log_cb=log_cb,
        )
        if isinstance(n_out, dict):
            neural_res = n_out
        _emit(
            f"🧬 [Visual DB Sync] Neural embeddings: newly_embedded={neural_res.get('newly_embedded', 0)}, "
            f"skipped_cached={neural_res.get('skipped_cached', 0)}"
        )
    except RuntimeError as rt_err:
        if "not installed" in str(rt_err).lower():
            neural_res = {"skipped": True, "reason": str(rt_err), "newly_embedded": 0}
            _emit(f"🧬 [Visual DB Sync] DINOv2 ONNX not installed — continuing prototype sync ({rt_err})")
        else:
            _emit(f"⚠️ [Visual DB Sync] Neural embedding sync note: {rt_err}")
            neural_res = {"skipped": True, "reason": str(rt_err), "newly_embedded": 0}
    except Exception as n_err:
        _emit(f"⚠️ [Visual DB Sync] Neural embedding sync note: {n_err}")
        neural_res = {"skipped": True, "reason": str(n_err), "newly_embedded": 0}

    proto_res: dict = {}
    try:
        from Core.prototype_composites import rebuild_prototype_composites

        _emit(f"🧬 [Visual DB Sync] Updating incremental prototype composites ({scope_lbl})...")
        p_out = rebuild_prototype_composites(set_names=clean_sets or None, incremental=True)
        if isinstance(p_out, dict):
            proto_res = p_out
        _emit(f"✅ [Visual DB Sync] Prototypes updated ({scope_lbl}): {proto_res}")
    except Exception as p_err:
        _emit(f"⚠️ [Visual DB Sync] Prototype sync note: {p_err}")

    return {
        "ok": True,
        "reason": reason,
        "set_names": clean_sets,
        "neural": neural_res,
        "prototypes": proto_res,
    }


def _run_incremental_prototype_hook_after_tcdb_scrape(
    job_type: str,
    payload: Optional[dict],
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[dict]:
    """
    Incremental Visual DB & Prototype Composite hook invoked automatically after TCDB image
    download / template scraper jobs finish so newly downloaded Set Library references immediately
    update reference caches, DINOv2 embeddings, and `Proto_Card`/`Proto_Finish` caches.
    """
    pl = payload if isinstance(payload, dict) else {}
    # Never run synchronous DINOv2 neural embedding or prototype composite rebuild inline
    # at the end of a foreground Image Download job; enqueue ONLY sets with newly downloaded images.
    if str(job_type or "").strip() in ("tcdb_download_all_images", "tcdb_checklist_and_images"):
        newly_dl = 0
        dl_sets: list[str] = []
        try:
            from Core.scraper_engine import get_last_image_download_summary

            sum_info = get_last_image_download_summary() or {}
            newly_dl = int(sum_info.get("newly_downloaded") or 0)
            dl_sets = [str(s).strip() for s in (sum_info.get("sets") or []) if str(s or "").strip()]
        except Exception:
            newly_dl = 0
            dl_sets = []
        if newly_dl <= 0 or not dl_sets:
            if log_cb:
                log_cb(f"ℹ️ [Visual DB Sync] INFO: 0 newly downloaded images after {job_type} — skipping idle enqueue.")
            return {"ok": True, "queued": False, "newly_downloaded": 0}
        try:
            from Core.idle_governor import enqueue_micro_task

            enq = enqueue_micro_task(
                "visual_index_sync",
                {"sets": dl_sets, "newly_downloaded": newly_dl},
            )
            if log_cb:
                log_cb(
                    f"ℹ️ [Visual DB Sync] Deferred {newly_dl} newly downloaded image(s) across {len(dl_sets)} set(s) to Idle Governor micro-task queue."
                )
            return {"ok": True, "queued": True, "newly_downloaded": newly_dl, "task": enq.get("task")}
        except Exception as exc:
            if log_cb:
                log_cb(f"ℹ️ [Visual DB Sync] INFO: Could not enqueue idle micro-task: {exc}")
            return {"ok": False, "queued": False}

    raw_tq = pl.get("target_queue") if pl.get("target_queue") is not None else pl.get("selected_tcdb_sets")
    set_names: Optional[list[str]] = None
    extracted: list[str] = []
    seen_low: set[str] = set()

    def _add_name(cand: str) -> None:
        clean_n = _normalize_hook_set_name(cand)
        if clean_n and clean_n.lower() not in seen_low:
            seen_low.add(clean_n.lower())
            extracted.append(clean_n)

    if isinstance(raw_tq, dict) and raw_tq:
        # `target_queue` maps `{tcdb_url: folder_or_set_name}` — extract values (not URL keys)
        for k_item, v_item in raw_tq.items():
            if isinstance(v_item, dict):
                _add_name(str(v_item.get("folder_name") or v_item.get("set_name") or v_item.get("Set") or v_item.get("name") or ""))
            else:
                v_str = str(v_item or "").strip()
                if v_str and not v_str.lower().startswith(("http://", "https://")):
                    _add_name(v_str)
                elif not str(k_item or "").strip().lower().startswith(("http://", "https://")):
                    _add_name(str(k_item or ""))
    elif isinstance(raw_tq, (list, tuple)) and raw_tq:
        for item in raw_tq:
            if isinstance(item, dict):
                _add_name(str(item.get("folder_name") or item.get("set_name") or item.get("Set") or item.get("name") or ""))
            elif str(item or "").strip():
                _add_name(str(item))

    if extracted:
        set_names = extracted

    try:
        return run_incremental_visual_db_sync(set_names=set_names, reason=job_type, log_cb=log_cb)
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ [Visual DB Sync] Skipped incremental visual DB update after {job_type}: {exc}")
        return None

JOB_TYPE_TO_LANE = {k: "slot_1" for k in JOB_TYPE_ICON_MAP}

ACTIVE_JOB_STATE_FILE = LOGS_DIR / "active_job_state.json"
ACTIVE_JOB_LOG_FILE = LOGS_DIR / "active_job_terminal.log"
RUN_LOGS_DIR = LOGS_DIR
TASK_LOGS_DIR = LOGS_DIR
_INITIAL_CLI_LOGS_DIR = LOGS_DIR
_ACTIVE_WORKER_CONTEXT: dict[str, object] = {"lane": "", "job_type": "", "pid": 0}


def _resolve_live_logs_dir() -> Path:
    """Resolves `LOGS_DIR` dynamically across `cli`, `Core.config`, and `CARDS_BASE_DIR` overrides."""
    import Core.config as _cfg_mod

    if LOGS_DIR != _INITIAL_CLI_LOGS_DIR:
        return Path(LOGS_DIR)
    cfg_ld = Path(getattr(_cfg_mod, "LOGS_DIR", LOGS_DIR))
    if cfg_ld != _INITIAL_CLI_LOGS_DIR:
        return cfg_ld
    live_base = _cfg_mod.get_live_base_dir()
    init_base = getattr(_cfg_mod, "_INITIAL_BASE_DIR", live_base)
    if live_base != init_base:
        if (live_base / "App").exists() or (live_base / "Data").exists() or (live_base / "Cache").exists():
            return live_base / "Cache" / "System"
        return live_base / "Logs"
    return Path(LOGS_DIR)


def _resolve_live_active_job_log_file() -> Path:
    if ACTIVE_JOB_LOG_FILE != (_INITIAL_CLI_LOGS_DIR / "active_job_terminal.log"):
        return Path(ACTIVE_JOB_LOG_FILE)
    return _resolve_live_logs_dir() / "active_job_terminal.log"


def _resolve_live_active_job_state_file() -> Path:
    if ACTIVE_JOB_STATE_FILE != (_INITIAL_CLI_LOGS_DIR / "active_job_state.json"):
        return Path(ACTIVE_JOB_STATE_FILE)
    return _resolve_live_logs_dir() / "active_job_state.json"


def _safe_log_master_event(category: str, message: str, *, level: str = "INFO", extra: Optional[dict] = None) -> None:
    try:
        from Core.master_logger import log_master_event

        log_master_event(category, message, level=level, extra=extra, source="cli")
    except Exception:
        pass


def _safe_log_worker_event(
    event: str,
    *,
    lane: str = "",
    job_type: str = "",
    pid: Optional[int] = None,
    details: Optional[dict] = None,
) -> None:
    try:
        from Core.master_logger import log_worker_event

        log_worker_event(event, lane=lane, job_type=job_type, pid=pid, details=details)
    except Exception:
        pass


def _safe_log_worker_line(lane: str, job_type: str, line: str, *, pid: Optional[int] = None) -> None:
    try:
        from Core.master_logger import log_worker_line

        log_worker_line(lane, job_type, line, pid=pid)
    except Exception:
        pass


def _safe_log_backend_exception(context: str, exc: Optional[BaseException] = None, *, tb_str: Optional[str] = None) -> None:
    try:
        from Core.master_logger import log_backend_exception

        log_backend_exception(context, exc=exc, tb_str=tb_str)
    except Exception:
        pass


class _WorkerStdoutTee:
    """
    Line-buffered stdout/stderr tee wrapper for child background workers (`--bg-job`) that
    writes to the per-task verbose `.log` file AND mirrors complete lines into `master_logger`.
    """

    def __init__(self, fh, *, lane: str, job_type: str, pid: int) -> None:
        self._fh = fh
        self.lane = str(lane or "slot_1")
        self.job_type = str(job_type or "")
        self.pid = int(pid or os.getpid())
        self.encoding = getattr(fh, "encoding", "utf-8")
        self.errors = getattr(fh, "errors", "replace")
        self._buf = ""
        self._lock = threading.RLock()

    @property
    def closed(self) -> bool:
        return bool(getattr(self._fh, "closed", False))

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._fh.fileno()

    def reconfigure(self, **kwargs) -> None:
        if hasattr(self._fh, "reconfigure"):
            try:
                self._fh.reconfigure(**kwargs)
            except Exception:
                pass

    def write(self, data: str) -> int:
        s = str(data or "")
        if not s:
            return 0
        try:
            if not self.closed:
                self._fh.write(s)
                if "\n" in s:
                    self._fh.flush()
        except (ValueError, OSError):
            pass
        except Exception:
            pass

        try:
            with self._lock:
                self._buf += s
                while "\n" in self._buf:
                    ln, self._buf = self._buf.split("\n", 1)
                    clean_ln = ln.rstrip("\r").strip()
                    if clean_ln:
                        _safe_log_worker_line(self.lane, self.job_type, clean_ln, pid=self.pid)
        except Exception:
            pass
        return len(s)

    def flush(self) -> None:
        try:
            if not self.closed:
                self._fh.flush()
        except (ValueError, OSError):
            pass
        except Exception:
            pass

    def flush_pending_buffer(self) -> None:
        try:
            with self._lock:
                rem = self._buf.rstrip("\r\n").strip()
                self._buf = ""
            if rem:
                _safe_log_worker_line(self.lane, self.job_type, rem, pid=self.pid)
        except Exception:
            pass
        self.flush()


def _resolve_live_daily_logs_root() -> Path:
    import Core.config as _cfg_mod
    cfg_dlr = Path(getattr(_cfg_mod, "DAILY_LOGS_ROOT", DAILY_LOGS_ROOT))
    init_b0 = getattr(_cfg_mod, "_INITIAL_BASE_DIR", Path("__none__"))
    # v0.29.0-beta.9 (C5): flattened `<BASE>/Logs`; legacy `<BASE>/Logs/Logs` also treated as a default
    default_dlrs = (init_b0 / "Logs", init_b0 / "Logs" / "Logs")
    if DAILY_LOGS_ROOT != cfg_dlr:
        if DAILY_LOGS_ROOT in default_dlrs:
            return cfg_dlr
    live_base = _cfg_mod.get_live_base_dir()
    init_b = getattr(_cfg_mod, "_INITIAL_BASE_DIR", live_base)
    if live_base != init_b and DAILY_LOGS_ROOT in (init_b / "Logs", init_b / "Logs" / "Logs"):
        return live_base / "Logs"
    return Path(DAILY_LOGS_ROOT)


def get_task_log_file(
    job_type: str,
    worker_id: str = "slot_1",
    pid: Optional[int] = None,
    ts_str: Optional[str] = None,
) -> Path:
    """
    Creates a timestamped verbose worker log path including `_w{worker_id}_{pid}` inside the daily log directory.
    """
    ensure_directories()
    dlr = _resolve_live_daily_logs_root()
    day_dir = dlr / datetime.now().strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    ts = str(ts_str or datetime.now().strftime("%Y%m%d_%H%M%S"))
    safe_jt = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(job_type or "general_task")).strip("_") or "general_task"
    safe_wid = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(worker_id or "slot_1")).strip("_") or "slot_1"
    eff_pid = int(pid) if (pid is not None and int(pid) > 0) else os.getpid()
    return day_dir / f"{ts}_{safe_jt}_w{safe_wid}_{eff_pid}.log"


def get_queue_events_log_file() -> Path:
    """
    Returns the single daily `DAILY_LOGS_ROOT / <YYYY-MM-DD> / 'queue_events.log'` path
    used for `[QUEUED]` notices (avoiding stub per-job log files).
    """
    ensure_directories()
    dlr = _resolve_live_daily_logs_root()
    day_dir = dlr / datetime.now().strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir / "queue_events.log"


def append_queue_event_log(msg: str, lane: str = "slot_1", job_type: str = "") -> Path:
    """Appends a `[QUEUED]` event line to the daily `queue_events.log` file."""
    q_path = get_queue_events_log_file()
    clean = str(msg or "").rstrip("\r\n")
    if clean:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        jt_tag = f" ({job_type})" if job_type else ""
        line = f"[{ts}] [{lane}{jt_tag}] {clean}\n"
        try:
            with interprocess_file_lock(q_path.with_suffix(".log.lock"), timeout=5.0):
                with open(q_path, "a", encoding="utf-8") as qf:
                    qf.write(line)
                    qf.flush()
        except Exception:
            try:
                with open(q_path, "a", encoding="utf-8") as qf:
                    qf.write(line)
                    qf.flush()
            except Exception:
                pass
        _safe_log_worker_event("QUEUED", lane=lane, job_type=job_type, details={"message": clean})
    return q_path


def clear_lane_monitor_log(lane: str = "slot_1") -> bool:
    """Clears the Live Monitor screen log (`job_log_<lane>.log`) without touching permanent per-process logs."""
    ensure_directories()
    log_f = get_lane_log_file(lane)
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_f.write_text(f"[{ts}] --- Monitor cleared ---\n", encoding="utf-8")
        return True
    except Exception:
        return False


def list_run_log_files(limit: int = 50) -> list[dict]:
    """Lists all verbose process log files directly in `C:\\Tabulas Card Hub\\Logs` sorted newest-first."""
    ensure_directories()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    candidates = [p for p in LOGS_DIR.glob("*.log") if p.is_file()]
    candidates.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    for p in candidates[:limit]:
        try:
            st = p.stat()
            rel = p.relative_to(LOGS_DIR).as_posix()
            out.append({
                "name": p.name,
                "relPath": rel,
                "fullPath": str(p),
                "sizeKb": round(st.st_size / 1024.0, 1),
                "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception:
            continue
    return out
UNIFIED_SCHEDULES_FILE = LOGS_DIR / "unified_schedules_registry.json"
WINDOWS_MARKET_TASK_NAME = "Tabulas_Daily_Market_Valuation_Job"
MAX_PARALLEL_SLOTS_PER_LANE = 4

SCHEDULED_PIPELINE_CATALOG = {
    "auto_checklists": {
        "label": "🏛️ TCDB Master Checklist Builder (With TCDB_CIDs)",
        "cli_flag": "--auto-checklists",
        "default_task_name": "Tabulas_Scheduled_Checklist_Build_Job",
        "lane": "set_scraper",
        "job_type": "tcdb_checklist_scrape",
    },
    "auto_scrape": {
        "label": "🕷️ TCDB Set Template Image Scraper",
        "cli_flag": "--auto-scrape",
        "default_task_name": "Tabulas_Scheduled_Pipeline_Job",
        "lane": "set_scraper",
        "job_type": "tcdb_scrape",
    },
    "auto_upgrade": {
        "label": "🔄 TCDB High-Res Image Upgrade",
        "cli_flag": "--auto-upgrade",
        "default_task_name": "Tabulas_Scheduled_HighRes_Upgrade_Job",
        "lane": "set_scraper",
        "job_type": "tcdb_upgrade",
    },
    "auto_market": {
        "label": "💰 Market Comps & Dugout Vault Grading Tiers Refresh",
        "cli_flag": "--auto-market",
        "default_task_name": "Tabulas_Daily_Market_Valuation_Job",
        "lane": "market_analytics",
        "job_type": "refresh_market_valuations",
    },
    "auto_directory": {
        "label": "🌐 TCDB All-Sports Master Set Directory Crawler",
        "cli_flag": "--auto-directory",
        "default_task_name": "Tabulas_Scheduled_Directory_Crawl_Job",
        "lane": "set_browser",
        "job_type": "crawl_tcdb_directory",
    },
    "process_scans": {
        "label": "🔍 Incoming_Scans PDF Batch Auto-Ingestion",
        "cli_flag": "--process-scans",
        "default_task_name": "Tabulas_Scheduled_Scan_Ingest_Job",
        "lane": "ingest_inventory",
        "job_type": "scan_ingest",
    },
}


def base_lane_from_slot(lane_or_slot: str) -> str:
    s = str(lane_or_slot or "slot_1").strip()
    base = s.split("__p", 1)[0]
    return base if base in PROCESS_LANES else "slot_1"


def _is_slot_currently_busy(slot_key: str) -> tuple[bool, dict]:
    """
    Checks whether `slot_key` is busy by trusting `get_active_job_state()` (which already
    enforces Win32 PID liveness + startup grace + 18s heartbeat grace) or a live tracked PID.
    Does not treat an orphaned queue file on a stopped/dead slot as permanently busy.
    """
    st = get_active_job_state(lane=slot_key)
    if st.get("status") in ACTIVE_JOB_STATUSES:
        return True, st
    pid = int(st.get("pid", 0) or 0)
    if pid > 0 and _is_pid_running(pid):
        return True, st
    return False, st


def _find_running_heavy_tcdb_slot(exclude_slot: Optional[str] = None) -> tuple[Optional[str], int]:
    """
    Returns `(slot_key, pid)` if any worker slot is currently starting/running/paused OR has queued
    a TCDB rate-limited scraper.
    """
    excl = base_lane_from_slot(exclude_slot) if exclude_slot else None
    for sk in PROCESS_LANES.keys():
        if excl and sk == excl:
            continue
        st = get_active_job_state(lane=sk)
        if st.get("status") in ACTIVE_JOB_STATUSES:
            if _is_tcdb_rate_limited_job(st.get("job_type", ""), title=st.get("title", "")):
                return sk, int(st.get("pid", 0))
        for q_item in load_lane_job_queue(sk):
            if isinstance(q_item, dict) and _is_tcdb_rate_limited_job(
                q_item.get("job_type", ""),
                payload=q_item.get("payload"),
                title=q_item.get("title", ""),
            ):
                return sk, int(st.get("pid", 0))
    return None, 0


def _pick_first_idle_slot(preferred: Optional[str] = None) -> Optional[str]:
    """Returns the first genuinely idle general worker slot across `slot_1` .. `slot_8`."""
    order = _general_process_lane_keys()
    if preferred and preferred in order:
        order = [preferred] + [s for s in order if s != preferred]
    for sk in order:
        is_busy, _ = _is_slot_currently_busy(sk)
        if not is_busy:
            return sk
    return None


def resolve_job_lane(job_type: str, explicit_lane: Optional[str] = None) -> str:
    if explicit_lane and str(explicit_lane).strip() in PROCESS_LANES:
        return str(explicit_lane).strip()
    idle = _pick_first_idle_slot()
    return idle or "slot_1"


def get_lane_state_file(lane: str) -> Path:
    s = str(lane or "slot_1").strip()
    base = base_lane_from_slot(s)
    suffix = s if s.startswith(base + "__p") else base
    return _resolve_live_logs_dir() / f"job_state_{suffix}.json"


def get_lane_log_file(lane: str) -> Path:
    s = str(lane or "slot_1").strip()
    base = base_lane_from_slot(s)
    suffix = s if s.startswith(base + "__p") else base
    return _resolve_live_logs_dir() / f"job_log_{suffix}.log"


def get_lane_pause_file(lane: str) -> Path:
    s = str(lane or "slot_1").strip()
    base = base_lane_from_slot(s)
    suffix = s if s.startswith(base + "__p") else base
    return _resolve_live_logs_dir() / f"job_pause_{suffix}.flag"


def get_lane_stop_file(lane: str) -> Path:
    s = str(lane or "slot_1").strip()
    base = base_lane_from_slot(s)
    suffix = s if s.startswith(base + "__p") else base
    return _resolve_live_logs_dir() / f"job_stop_{suffix}.flag"


def get_lane_meta_file(lane: str) -> Path:
    s = str(lane or "slot_1").strip()
    base = base_lane_from_slot(s)
    suffix = s if s.startswith(base + "__p") else base
    return _resolve_live_logs_dir() / f"job_meta_{suffix}.json"


def is_lane_paused(lane: str) -> bool:
    return get_lane_pause_file(lane).exists()


def is_lane_stop_requested(lane: str) -> bool:
    return get_lane_stop_file(lane).exists()


def _clear_lane_stop_file(lane: str) -> None:
    try:
        get_lane_stop_file(lane).unlink(missing_ok=True)
    except Exception:
        pass


def _read_lane_meta(lane: str) -> dict:
    mf = get_lane_meta_file(lane)
    if not mf.exists():
        return {}
    try:
        data = json.loads(mf.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class _CooperativeJobStop(BaseException):
    """Internal control-flow signal raised when a worker honors a cooperative stop flag."""


def _read_lane_pause_flag(lane: str) -> Optional[dict]:
    pause_file = get_lane_pause_file(lane)
    if not pause_file.exists():
        return None
    try:
        data = json.loads(pause_file.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"reason": "Paused by user — click Resume to continue", "lane": str(lane)}


def compute_active_elapsed_seconds(
    status: str,
    start_epoch: Optional[float],
    *,
    now_epoch: Optional[float] = None,
    paused_at_epoch: Optional[float] = None,
    total_paused_seconds: float = 0.0,
    fallback_elapsed: float = 0.0,
) -> float:
    """Compute active (non-paused) elapsed seconds; completely frozen while PAUSED."""
    st_u = str(status or "").upper()
    if st_u == "IDLE":
        return 0.0
    now_val = float(now_epoch if now_epoch is not None else time.time())
    s_ep = float(start_epoch or 0.0)
    tot_paused = max(0.0, float(total_paused_seconds or 0.0))
    p_ep = float(paused_at_epoch or 0.0) if paused_at_epoch is not None else 0.0
    if s_ep <= 0.0:
        return round(max(0.0, float(fallback_elapsed or 0.0)), 1)
    if st_u == "PAUSED":
        if p_ep > 0.0:
            return round(max(0.0, (p_ep - s_ep) - tot_paused), 1)
        if float(fallback_elapsed or 0.0) > 0.0:
            return round(max(0.0, float(fallback_elapsed)), 1)
        return round(max(0.0, (now_val - s_ep) - tot_paused), 1)
    if st_u == "RUNNING":
        return round(max(0.0, (now_val - s_ep) - tot_paused), 1)
    # Terminal states (COMPLETED, STOPPED, FAILED, INTERRUPTED)
    if p_ep > 0.0:
        return round(max(0.0, (p_ep - s_ep) - tot_paused), 1)
    if float(fallback_elapsed or 0.0) > 0.0:
        return round(max(0.0, float(fallback_elapsed)), 1)
    return round(max(0.0, (now_val - s_ep) - tot_paused), 1)


def pause_active_job(lane: Optional[str] = None, reason: str = "", cloudflare_pause: bool = False) -> bool:
    ensure_directories()
    target_lane = str(lane or "slot_1").strip()
    pause_msg = str(reason or "Paused by user — click Resume to continue").strip()
    pause_file = get_lane_pause_file(target_lane)
    prev_flag = _read_lane_pause_flag(target_lane)
    now_ep = time.time()
    state = get_active_job_state(lane=target_lane)
    existing_paused_ep = state.get("paused_at_epoch")
    if existing_paused_ep is not None and float(existing_paused_ep or 0.0) > 0.0:
        paused_at_ep = float(existing_paused_ep)
    elif isinstance(prev_flag, dict) and prev_flag.get("paused_at_epoch"):
        paused_at_ep = float(prev_flag["paused_at_epoch"])
    else:
        paused_at_ep = now_ep
    atomic_write_text(
        pause_file,
        json.dumps({
            "paused_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "paused_at_epoch": paused_at_ep,
            "reason": pause_msg,
            "lane": target_lane,
        }),
        encoding="utf-8",
    )
    if state.get("status") in ACTIVE_JOB_STATUSES:
        tot_paused = max(0.0, float(state.get("total_paused_seconds") or 0.0))
        active_el = compute_active_elapsed_seconds(
            "PAUSED",
            state.get("start_epoch"),
            now_epoch=now_ep,
            paused_at_epoch=paused_at_ep,
            total_paused_seconds=tot_paused,
            fallback_elapsed=float(state.get("active_elapsed_seconds") or state.get("elapsed_seconds") or 0.0),
        )
        state["status"] = "PAUSED"
        state["pause_reason"] = pause_msg
        state["current_item"] = pause_msg[:180]
        state["paused_at_epoch"] = paused_at_ep
        state["total_paused_seconds"] = round(tot_paused, 3)
        state["active_elapsed_seconds"] = active_el
        state["elapsed_seconds"] = active_el
        if state.get("sub_start_epoch"):
            sub_tot_paused = max(0.0, float(state.get("sub_total_paused_seconds") or 0.0))
            state["sub_elapsed_seconds"] = compute_active_elapsed_seconds(
                "PAUSED",
                state.get("sub_start_epoch"),
                now_epoch=now_ep,
                paused_at_epoch=paused_at_ep,
                total_paused_seconds=sub_tot_paused,
                fallback_elapsed=float(state.get("sub_elapsed_seconds") or 0.0),
            )
        state["updated_epoch"] = now_ep
        state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            meta = get_live_scraper_monitor_meta()
            if meta.get("proxy_profile"):
                state["proxy_profile"] = str(meta.get("proxy_profile") or "")
                state["proxy_profile_id"] = str(meta.get("proxy_profile_id") or "")
                state["proxy_profile_name"] = str(meta.get("proxy_profile_name") or "")
                state["proxy_switch_count"] = int(meta.get("proxy_switch_count") or 0)
                state["last_proxy_event"] = str(meta.get("last_proxy_event") or "")
            if state.get("cloudflare_captcha_needed"):
                # Preserve existing Cloudflare incident timestamp/ID without regenerating it
                if not float(state.get("cloudflare_captcha_ts") or 0.0) and meta.get("cloudflare_captcha_ts"):
                    state["cloudflare_captcha_ts"] = float(meta.get("cloudflare_captcha_ts") or 0.0)
                if not str(state.get("cloudflare_alert_id") or "").strip() and meta.get("cloudflare_alert_id"):
                    state["cloudflare_alert_id"] = str(meta.get("cloudflare_alert_id") or "")
            elif cloudflare_pause and meta.get("cloudflare_captcha_needed"):
                state["cloudflare_captcha_needed"] = True
                state["cloudflare_captcha_ts"] = float(meta.get("cloudflare_captcha_ts") or 0.0)
                state["cloudflare_alert_id"] = str(meta.get("cloudflare_alert_id") or "")
                state["cloudflare_captcha_reason"] = str(meta.get("cloudflare_captcha_reason") or pause_msg)
            else:
                # Routine user-initiated pause must NEVER set cloudflare_captcha_needed = True
                state["cloudflare_captcha_needed"] = False
                state["cloudflare_captcha_ts"] = 0.0
                state["cloudflare_alert_id"] = ""
                state["cloudflare_captcha_reason"] = ""
        except Exception:
            pass
        _atomic_write_json_file(get_lane_state_file(target_lane), state)
        _atomic_write_json_file(_resolve_live_active_job_state_file(), state)
    if prev_flag is None:
        append_job_log(f"⏸️ Pause requested ({pause_msg}).", lane=target_lane)
        _safe_log_worker_event(
            "PAUSED",
            lane=target_lane,
            job_type=str(state.get("job_type") or ""),
            pid=int(state.get("pid") or 0) or None,
            details={"reason": pause_msg, "cloudflare_pause": bool(cloudflare_pause)},
        )
    return True


def resume_active_job(lane: Optional[str] = None) -> bool:
    ensure_directories()
    target_lane = str(lane or "slot_1").strip()
    pause_file = get_lane_pause_file(target_lane)
    prev_flag = _read_lane_pause_flag(target_lane)
    was_paused = pause_file.exists()
    now_ep = time.time()
    try:
        pause_file.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        clear_cloudflare_action_required()
    except Exception:
        pass
    state = get_active_job_state(lane=target_lane)
    if state.get("status") == "PAUSED":
        was_paused = True
        pid = int(state.get("pid", 0) or 0)
        if pid == 0 or _is_pid_running(pid):
            prev_paused_ep = state.get("paused_at_epoch")
            if prev_paused_ep is None and isinstance(prev_flag, dict):
                prev_paused_ep = prev_flag.get("paused_at_epoch")
            prev_tot_paused = max(0.0, float(state.get("total_paused_seconds") or 0.0))
            if prev_paused_ep is not None and float(prev_paused_ep or 0.0) > 0.0:
                pause_delta = max(0.0, now_ep - float(prev_paused_ep))
                new_tot_paused = round(prev_tot_paused + pause_delta, 3)
                if state.get("sub_start_epoch"):
                    sub_s_ep = float(state["sub_start_epoch"])
                    sub_delta = max(0.0, now_ep - max(float(prev_paused_ep), sub_s_ep))
                    state["sub_total_paused_seconds"] = round(
                        max(0.0, float(state.get("sub_total_paused_seconds") or 0.0)) + sub_delta,
                        3,
                    )
            else:
                new_tot_paused = round(prev_tot_paused, 3)
            active_el = compute_active_elapsed_seconds(
                "RUNNING",
                state.get("start_epoch"),
                now_epoch=now_ep,
                paused_at_epoch=None,
                total_paused_seconds=new_tot_paused,
            )
            state["status"] = "RUNNING"
            state["pause_reason"] = ""
            state["paused_at_epoch"] = None
            state["total_paused_seconds"] = new_tot_paused
            state["active_elapsed_seconds"] = active_el
            state["elapsed_seconds"] = active_el
            if state.get("sub_start_epoch"):
                sub_tot_paused = max(0.0, float(state.get("sub_total_paused_seconds") or 0.0))
                state["sub_elapsed_seconds"] = compute_active_elapsed_seconds(
                    "RUNNING",
                    state.get("sub_start_epoch"),
                    now_epoch=now_ep,
                    paused_at_epoch=None,
                    total_paused_seconds=sub_tot_paused,
                )
            state["cloudflare_captcha_needed"] = False
            state["cloudflare_captcha_ts"] = 0.0
            state["cloudflare_alert_id"] = ""
            state["cloudflare_captcha_reason"] = ""
            state["current_item"] = "Resuming..."
            state["updated_epoch"] = now_ep
            state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _atomic_write_json_file(get_lane_state_file(target_lane), state)
            _atomic_write_json_file(_resolve_live_active_job_state_file(), state)
    # v0.29.0-beta.9 pause->resume stall fix (C4):
    #  1. A queue-level pause (`pause_scan_queue`) also blocks scan consumers; a per-lane Resume must clear it.
    #  2. Clear stale PAUSED flags left in `job_state_<slot>.json` / `active_job_state.json` (same job_id kept).
    try:
        if str(state.get("job_type") or "") in ("scan_ingest", "stage2_polish"):
            from Core.global_scan_queue import clear_queue_pause_for_lane_resume

            if clear_queue_pause_for_lane_resume():
                was_paused = True
    except Exception:
        pass
    try:
        from Core.job_checkpoints import clear_stale_paused_flags

        if clear_stale_paused_flags(
            [get_lane_state_file(target_lane), _resolve_live_active_job_state_file()],
            lane=target_lane,
            pause_flag_active=is_lane_paused(target_lane),
            now_epoch=now_ep,
        ):
            was_paused = True
    except Exception:
        pass
    if was_paused:
        append_job_log("▶️ Resume requested.", lane=target_lane)
        _safe_log_worker_event(
            "RESUMED",
            lane=target_lane,
            job_type=str(state.get("job_type") or ""),
            pid=int(state.get("pid") or 0) or None,
        )
    return True


def get_lane_queue_file(lane: str) -> Path:
    base = base_lane_from_slot(lane)
    return _resolve_live_logs_dir() / f"job_queue_{base}.json"


def _get_lane_queue_lock(lane: str) -> Path:
    return get_lane_queue_file(lane).with_suffix(".json.lock")


def load_lane_job_queue(lane: str) -> list[dict]:
    ensure_directories()
    q_file = get_lane_queue_file(lane)
    if not q_file.exists():
        return []
    try:
        data = json.loads(q_file.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_lane_job_queue(lane: str, queue_list: list[dict]) -> list[dict]:
    ensure_directories()
    base_lane = base_lane_from_slot(lane)
    with interprocess_file_lock(_get_lane_queue_lock(base_lane)):
        atomic_write_text(
            get_lane_queue_file(base_lane),
            json.dumps(queue_list, indent=2),
            encoding="utf-8",
        )
    return queue_list


def enqueue_job_for_lane(
    job_type: str,
    title: str,
    payload: dict,
    lane: Optional[str] = None,
    *,
    log_queue_notice: bool = True,
) -> dict:
    base_lane = base_lane_from_slot(resolve_job_lane(job_type, lane))
    with interprocess_file_lock(_get_lane_queue_lock(base_lane)):
        curr_q = load_lane_job_queue(base_lane)
        q_item = {
            "queue_id": f"Q-{int(time.time() * 1000)}-{len(curr_q) + 1}",
            "lane": base_lane,
            "job_type": job_type,
            "title": title,
            "payload": payload,
            "queued_at": datetime.now().strftime("%H:%M:%S"),
        }
        curr_q.append(q_item)
        save_lane_job_queue(base_lane, curr_q)
        q_len = len(curr_q)
    if log_queue_notice:
        q_msg = f"[QUEUED #{q_len}] '{title}' added to {PROCESS_LANES[base_lane]['short_name']} queue."
        append_job_log(q_msg, lane=base_lane)
        append_queue_event_log(q_msg, lane=base_lane, job_type=job_type)
    return q_item


def remove_queued_job(lane: str, queue_id: str) -> list[dict]:
    base_lane = base_lane_from_slot(lane)
    with interprocess_file_lock(_get_lane_queue_lock(base_lane)):
        curr_q = load_lane_job_queue(base_lane)
        return save_lane_job_queue(base_lane, [item for item in curr_q if str(item.get("queue_id")) != str(queue_id)])


def clear_lane_job_queue(lane: str):
    base_lane = base_lane_from_slot(lane)
    with interprocess_file_lock(_get_lane_queue_lock(base_lane)):
        save_lane_job_queue(base_lane, [])


def _is_queued_candidate_eligible_now(cand: dict, freeing_lane: str) -> bool:
    """Checks whether `cand` can start right now without violating TCDB, Scan, or GPU caps."""
    jt = str(cand.get("job_type") or "").strip()
    if _is_tcdb_rate_limited_job(jt, payload=cand.get("payload"), title=cand.get("title", "")):
        heavy_sk, _ = _find_running_heavy_tcdb_slot(exclude_slot=freeing_lane)
        return heavy_sk is None
    if jt == "scan_ingest":
        if len(_get_running_scan_slots(exclude_slot=freeing_lane)) >= _get_effective_scan_worker_cap():
            return False
    if jt in GPU_USING_JOB_TYPES:
        if len(_get_running_gpu_slots(exclude_slot=freeing_lane)) >= get_effective_max_gpu_workers():
            return False
    return True


def pop_next_queued_job(lane: str) -> Optional[dict]:
    base_lane = base_lane_from_slot(lane)
    with interprocess_file_lock(_get_lane_queue_lock(base_lane)):
        pending_q = load_lane_job_queue(base_lane)
        if not pending_q:
            return None
        for idx, cand in enumerate(pending_q):
            if isinstance(cand, dict) and _is_queued_candidate_eligible_now(cand, base_lane):
                next_item = pending_q.pop(idx)
                save_lane_job_queue(base_lane, pending_q)
                return next_item
        return None


def pop_next_queued_job_for_slot(lane: str) -> Optional[dict]:
    """
    Pops the next eligible queued job for `lane`. If `lane`'s own queue has no immediately
    runnable item, work-steals the next eligible non-TCDB queued job from any other slot
    (respecting `MAX_CONCURRENT_SCAN_WORKERS` and `GPU_USING_JOB_TYPES` caps).
    """
    base_lane = base_lane_from_slot(lane)
    own_item = pop_next_queued_job(base_lane)
    if own_item is not None:
        return own_item
    if str(base_lane).startswith("slot_polish_"):
        return None

    for other_slot in _general_process_lane_keys():
        if other_slot == base_lane:
            continue
        with interprocess_file_lock(_get_lane_queue_lock(other_slot)):
            pending_q = load_lane_job_queue(other_slot)
            if not pending_q:
                continue
            for idx, cand in enumerate(pending_q):
                if not isinstance(cand, dict):
                    continue
                if _is_tcdb_rate_limited_job(
                    cand.get("job_type", ""),
                    payload=cand.get("payload"),
                    title=cand.get("title", ""),
                ):
                    continue
                if not _is_queued_candidate_eligible_now(cand, base_lane):
                    continue
                stolen = pending_q.pop(idx)
                save_lane_job_queue(other_slot, pending_q)
                return stolen
    return None


def promote_next_queued_job(completed_lane: str, run_log_path: Optional[Path] = None) -> Optional[dict]:
    """
    Auto-promotes the next queued job onto `completed_lane` (using work-stealing if
    `completed_lane`'s own queue is empty). Returns the dispatch result dict or None.
    """
    base_lane = base_lane_from_slot(completed_lane)
    next_item = pop_next_queued_job_for_slot(base_lane)
    if not next_item:
        return None
    append_job_log(
        f"⏭️ Starting next queued task in {PROCESS_LANES[base_lane]['short_name']}: {next_item.get('title')}",
        lane=base_lane,
        run_log_file=run_log_path,
    )
    _safe_log_worker_event(
        "PROMOTE_QUEUED",
        lane=base_lane,
        job_type=str(next_item.get("job_type") or ""),
        details={"title": str(next_item.get("title") or "")},
    )
    return start_or_queue_background_job(
        job_type=str(next_item.get("job_type", "task")),
        title=str(next_item.get("title", "Queued Task")),
        payload=dict(next_item.get("payload", {})),
        lane=base_lane,
        execution_mode="queue",
        is_queued_continuation=True,
    )


def drain_queued_jobs_on_idle_lanes() -> list[dict]:
    """Promotes queued jobs on any idle general worker lane (e.g., after a mutating background task finishes)."""
    promoted: list[dict] = []
    for sk in _general_process_lane_keys():
        if not load_lane_job_queue(sk):
            continue
        is_busy, _ = _is_slot_currently_busy(sk)
        if not is_busy:
            res_p = promote_next_queued_job(sk)
            if res_p:
                promoted.append(res_p)
    return promoted


def _find_running_valuation_slot(exclude_slot: Optional[str] = None) -> tuple[Optional[str], int]:
    """Returns `(lane, pid)` if a `refresh_market_valuations` or `price_cards` worker is active."""
    now_t = time.time()
    excl = str(exclude_slot or "").strip()
    for sk in _general_process_lane_keys():
        if excl and sk == excl:
            continue
        st = get_active_job_state(lane=sk)
        if str(st.get("status") or "").upper() not in ACTIVE_JOB_STATUSES:
            continue
        if str(st.get("job_type") or "").strip().lower() not in ("refresh_market_valuations", "price_cards"):
            continue
        pid_val = int(st.get("pid", 0) or 0)
        start_ep = float(st.get("start_epoch") or 0.0)
        in_grace = (now_t - start_ep) < 25.0 if start_ep > 0 else False
        if (pid_val > 0 and _is_pid_running(pid_val)) or in_grace:
            return sk, pid_val
    return None, 0


def _default_idle_state(lane: str) -> dict:
    base_lane = base_lane_from_slot(lane)
    lane_meta = PROCESS_LANES.get(base_lane) or next(iter(PROCESS_LANES.values()))
    return {
        "lane": base_lane,
        "base_lane": base_lane,
        "status": "IDLE",
        "job_type": "none",
        "job_icon": lane_meta.get("icon", "⚡"),
        "process_name": "",
        "title": f"{lane_meta['short_name']}: Idle",
        "current": 0,
        "total": 1,
        "percent": 0,
        "current_item": "Ready",
        "updated_epoch": 0.0,
        "elapsed_seconds": 0.0,
        "active_elapsed_seconds": 0.0,
        "paused_at_epoch": None,
        "total_paused_seconds": 0.0,
        "eta_seconds": None,
        "updated_at": "",
        "pid": 0,
        "error_msg": "",
        "is_background": False,
        "proxy_profile": "",
        "proxy_profile_id": "",
        "proxy_profile_name": "",
        "proxy_switch_count": 0,
        "last_proxy_event": "",
        "cloudflare_captcha_needed": False,
        "cloudflare_captcha_ts": 0.0,
        "cloudflare_alert_id": "",
        "cloudflare_captcha_reason": "",
    }


_ACTIVE_LOG_MAX_BYTES = 5 * 1024 * 1024
_ACTIVE_LOG_KEEP_BYTES = 1 * 1024 * 1024
_JOB_STATE_THREAD_LOCK = threading.Lock()


def _rotate_log_if_oversized(lf: Path, max_bytes: int = _ACTIVE_LOG_MAX_BYTES, keep_bytes: int = _ACTIVE_LOG_KEEP_BYTES) -> None:
    """Windows-safe size rotation/truncation for active_job_terminal.log (never raises PermissionError)."""
    try:
        if not lf.is_file() or lf.stat().st_size <= max_bytes:
            return
    except OSError:
        return
    prev_p = lf.with_suffix(lf.suffix + ".prev")
    try:
        os.replace(str(lf), str(prev_p))
        return
    except OSError:
        pass
    try:
        with open(lf, "r+b") as fh:
            fh.seek(0, os.SEEK_END)
            sz = fh.tell()
            if sz > max_bytes:
                fh.seek(max(0, sz - keep_bytes))
                tail = fh.read()
                nl = tail.find(b"\n")
                if nl >= 0:
                    tail = tail[nl + 1:]
                fh.seek(0)
                fh.write(tail)
                fh.truncate()
    except OSError:
        pass


def append_job_log(msg: str, lane: str = "slot_1", run_log_file: Optional[Path] = None):
    ensure_directories()
    clean = str(msg).rstrip("\r\n")
    if not clean:
        return
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {clean}\n"
    active_log_f = _resolve_live_active_job_log_file()
    _rotate_log_if_oversized(active_log_f)
    targets = [get_lane_log_file(lane), active_log_f]
    if run_log_file is not None:
        targets.append(Path(run_log_file))
    for lf in targets:
        try:
            lf.parent.mkdir(parents=True, exist_ok=True)
            with open(lf, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass
    ctx_lane = str(_ACTIVE_WORKER_CONTEXT.get("lane") or "")
    ctx_jt = str(_ACTIVE_WORKER_CONTEXT.get("job_type") or "") if ctx_lane in ("", str(lane)) else ""
    ctx_pid = int(_ACTIVE_WORKER_CONTEXT.get("pid") or 0) or None
    _safe_log_worker_line(str(lane or "slot_1"), ctx_jt, clean, pid=ctx_pid)


def append_dev_tool_monitor_line(
    line: str,
    tool_name: str = "dev_tools",
    lane: Optional[str] = None,
) -> Optional[Path]:
    """
    Streams a live Dev Tool progress/summary line into the Task Monitor feed (`active_job_terminal.log`
    + an idle/selected worker lane log so `GET /api/status` displays it immediately).
    Compatible directly as `DevToolRunLogger(..., monitor_sink=append_dev_tool_monitor_line)`.
    """
    clean = str(line or "").rstrip("\r\n").strip()
    if not clean:
        return None
    t_clean = str(tool_name or "dev_tools").strip() or "dev_tools"
    formatted = clean if clean.startswith("[DEV") else f"[DEV:{t_clean}] {clean}"
    ts_line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {formatted}\n"

    if lane and str(lane).strip() in PROCESS_LANES:
        target_lane = str(lane).strip()
    else:
        try:
            s1_busy, _ = _is_slot_currently_busy("slot_1")
            if not s1_busy:
                target_lane = "slot_1"
            else:
                target_lane = _pick_first_idle_slot(preferred="slot_8") or "slot_8"
        except Exception:
            target_lane = "slot_1"

    active_log = _resolve_live_active_job_log_file()
    lane_log = get_lane_log_file(target_lane)
    written_path: Optional[Path] = None
    for lf in (lane_log, active_log):
        try:
            lf.parent.mkdir(parents=True, exist_ok=True)
            with open(lf, "a", encoding="utf-8") as f:
                f.write(ts_line)
                f.flush()
            written_path = lf
        except Exception:
            pass
    return written_path


append_lane_monitor_log = append_dev_tool_monitor_line


def get_all_lanes_state() -> dict[str, dict]:
    out = {}
    for lane_key in PROCESS_LANES.keys():
        primary = get_active_job_state(lane=lane_key)
        
        # Build clean primitives-only copies for parallel workers to prevent JSON circular references
        safe_primary = {k: v for k, v in primary.items() if k != "parallel_workers"}
        slots = [safe_primary]
        
        for s_idx in range(2, MAX_PARALLEL_SLOTS_PER_LANE + 1):
            slot_key = f"{lane_key}__p{s_idx}"
            if get_lane_state_file(slot_key).exists():
                st_s = get_active_job_state(lane=slot_key)
                if st_s.get("status") in ACTIVE_JOB_STATUSES or (time.time() - float(st_s.get("updated_epoch", 0.0)) < 180.0):
                    clean_slot = {k: v for k, v in st_s.items() if k != "parallel_workers"}
                    slots.append(clean_slot)
                    
        running_slots = [s for s in slots if s.get("status") in ACTIVE_JOB_STATUSES]
        primary["parallel_workers"] = slots
        primary["running_workers_count"] = len(running_slots)
        primary["queued_jobs"] = load_lane_job_queue(lane_key)
        out[lane_key] = primary
    return out


def get_active_job_logs(max_lines: int = 500, lane: Optional[str] = None) -> str:
    ensure_directories()
    log_f = get_lane_log_file(lane) if lane else _resolve_live_active_job_log_file()
    if not log_f.exists():
        return "No log output recorded for this lane yet."
    try:
        max_tail_bytes = 262144
        f_size = log_f.stat().st_size
        if f_size <= max_tail_bytes:
            raw_text = log_f.read_text(encoding="utf-8", errors="replace")
        else:
            with open(log_f, "rb") as fh:
                fh.seek(max(0, f_size - max_tail_bytes))
                chunk = fh.read()
            raw_text = chunk.decode("utf-8", errors="replace")
            nl_idx = raw_text.find("\n")
            if nl_idx != -1:
                raw_text = raw_text[nl_idx + 1 :]
        lines = raw_text.splitlines()
        return "\n".join(lines[-max_lines:]) if lines else "Log is empty."
    except Exception as e:
        return f"Error reading log: {e}"


def stop_active_job(lane: Optional[str] = None, wait_timeout: float = 4.5) -> bool:
    ensure_directories()
    state = get_active_job_state(lane=lane)
    target_lane = state.get("lane", lane or "slot_1")
    meta = _read_lane_meta(target_lane)
    pid = int(state.get("pid", 0) or 0)

    # 1. Write cooperative stop flag first so the worker can flush its checkpoint & manifest cleanly
    stop_file = get_lane_stop_file(target_lane)
    try:
        atomic_write_text(
            stop_file,
            json.dumps({
                "stopped_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "lane": target_lane,
                "pid": pid,
            }),
            encoding="utf-8",
        )
    except Exception:
        pass

    # Release any pause flag so a paused worker wakes up and notices the stop flag immediately
    try:
        get_lane_pause_file(target_lane).unlink(missing_ok=True)
    except Exception:
        pass

    append_job_log("⏹️ Stop requested — waiting for worker to save checkpoint...", lane=target_lane)

    # 2. Wait briefly for cooperative exit before falling back to hard process termination
    exited_cooperatively = False
    if pid > 0 and _is_pid_running(pid):
        deadline = time.monotonic() + max(0.2, float(wait_timeout))
        while time.monotonic() < deadline:
            if not _is_pid_running(pid):
                exited_cooperatively = True
                break
            time.sleep(0.15)
        if not exited_cooperatively and _is_pid_running(pid):
            # Persist fallback checkpoint from lane metadata if worker did not finish flushing in time
            cp_id = str(meta.get("checkpoint_id") or "").strip()
            if cp_id and load_job_checkpoint(cp_id, logs_dir=LOGS_DIR) is None:
                try:
                    save_job_checkpoint(
                        cp_id,
                        lane=target_lane,
                        job_type=str(meta.get("job_type") or state.get("job_type") or "task"),
                        label=str(meta.get("title") or state.get("title") or "Stopped Job"),
                        payload=dict(meta.get("payload") or {}),
                        progress={
                            "done": int(state.get("current", 0) or 0),
                            "total": int(state.get("total", 0) or 0),
                            "current_item": str(state.get("current_item") or "Stopped by user"),
                        },
                        completed_keys=list(meta.get("completed_keys") or []),
                        batch_name=str(meta.get("batch_name") or state.get("active_set_name") or ""),
                        reason="stopped",
                        started_epoch=state.get("start_epoch"),
                        paused_at_epoch=state.get("paused_at_epoch"),
                        total_paused_seconds=float(state.get("total_paused_seconds") or 0.0),
                        active_elapsed_seconds=float(state.get("active_elapsed_seconds") or state.get("elapsed_seconds") or 0.0),
                        logs_dir=LOGS_DIR,
                    )
                except Exception:
                    pass
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=6)
                else:
                    os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
            append_job_log(f"🛑 Worker PID {pid} did not exit within {wait_timeout:.1f}s; terminated.", lane=target_lane)
    else:
        exited_cooperatively = True

    _clear_lane_stop_file(target_lane)
    try:
        clear_cloudflare_action_required()
    except Exception:
        pass
    latest_st = get_active_job_state(lane=target_lane)
    if (
        latest_st.get("status") != "STOPPED"
        or int(latest_st.get("pid", 0) or 0) != 0
        or bool(latest_st.get("cloudflare_captcha_needed", False))
    ):
        write_job_state(
            "STOPPED",
            state.get("job_type", "none"),
            state.get("title", "Stopped"),
            current=int(latest_st.get("current", state.get("current", 0)) or 0),
            total=max(1, int(latest_st.get("total", state.get("total", 1)) or 1)),
            current_item="Stopped by user (checkpoint saved)." if exited_cooperatively else "Stopped by user.",
            pid=0,
            lane=target_lane,
        )
    clear_lane_job_queue(base_lane_from_slot(target_lane))
    append_job_log("🛑 Job stopped by user.", lane=target_lane)
    _safe_log_worker_event(
        "STOPPED",
        lane=target_lane,
        job_type=str(state.get("job_type") or ""),
        pid=pid or None,
        details={"exited_cooperatively": exited_cooperatively, "source": "stop_active_job"},
    )
    return True


def _find_available_parallel_slot(base_lane: str) -> str:
    b_lane = base_lane_from_slot(base_lane)
    primary = get_active_job_state(lane=b_lane)
    if primary.get("status") not in ACTIVE_JOB_STATUSES or (int(primary.get("pid", 0) or 0) > 0 and not _is_pid_running(int(primary.get("pid", 0)))):
        return b_lane
    for s_idx in range(2, MAX_PARALLEL_SLOTS_PER_LANE + 1):
        slot_key = f"{b_lane}__p{s_idx}"
        st_s = get_active_job_state(lane=slot_key)
        if st_s.get("status") not in ACTIVE_JOB_STATUSES or (int(st_s.get("pid", 0) or 0) > 0 and not _is_pid_running(int(st_s.get("pid", 0)))):
            return slot_key
    return f"{b_lane}__p2"


def _is_any_slot_running_in_lane(base_lane: str) -> tuple[bool, int]:
    """Returns (is_busy, running_pid) if primary or any parallel worker slot in `base_lane` is active."""
    b_lane = base_lane_from_slot(base_lane)
    slots = [b_lane] + [f"{b_lane}__p{i}" for i in range(2, MAX_PARALLEL_SLOTS_PER_LANE + 1)]
    for sk in slots:
        st = get_active_job_state(lane=sk)
        if st.get("status") in ACTIVE_JOB_STATUSES:
            pid = int(st.get("pid", 0))
            if (pid > 0 and _is_pid_running(pid)) or (pid == 0 and (time.time() - float(st.get("start_epoch") or 0.0)) < 25.0):
                return True, pid
    return False, 0


def start_or_queue_background_job(
    job_type: str,
    title: str,
    payload: dict,
    lane: Optional[str] = None,
    execution_mode: str = "queue",
    is_queued_continuation: bool = False,
    allow_duplicate: bool = False,
) -> dict:
    """
    Dynamic 8-Slot Parallel Worker Pool Dispatcher (`slot_1` .. `slot_8`):
      - Caps concurrent `scan_ingest` workers at `MAX_CONCURRENT_SCAN_WORKERS` (default 3)
        so extra scan batches queue cleanly while non-GPU/non-TCDB jobs use idle slots up to `slot_8`.
      - Heavy TCDB checklist/image jobs (`HEAVY_TCDB_JOB_TYPES`) automatically queue behind any
        active heavy TCDB job so they never collide on Set_Checklists CSVs or rate limits.
      - Routes `[QUEUED]` notices to `DAILY_LOGS_ROOT/<YYYY-MM-DD>/queue_events.log` without stub files,
        and names active worker logs with `_w{worker_id}_{pid}.log`.
    """
    ensure_directories()
    payload = dict(payload or {})
    if str(job_type or "").strip() == "scan_ingest":
        if "fast_id_only" in payload and payload["fast_id_only"] is not None:
            payload["fast_id_only"] = bool(payload["fast_id_only"])
        elif "fastIdOnly" in payload and payload["fastIdOnly"] is not None:
            payload["fast_id_only"] = bool(payload["fastIdOnly"])
        else:
            payload["fast_id_only"] = bool(RUNTIME_CONFIG.get("batch_fast_id_only", True))
    if "scopeFilters" in payload and "scope_filters" not in payload:
        payload["scope_filters"] = payload.get("scopeFilters")
    if "batchScopeFilters" in payload and "batch_scope_filters" not in payload:
        payload["batch_scope_filters"] = payload.get("batchScopeFilters")

    with _SLOT_DISPATCH_LOCK, interprocess_file_lock(LOGS_DIR / "slot_dispatch.lock", timeout=5.0):
        # 0. In-flight duplicate-job guard for singleton & identical target-scoped jobs
        if not is_queued_continuation and not allow_duplicate:
            dup = find_inflight_duplicate_job(job_type, payload)
            if dup is not None:
                return {
                    "ok": False,
                    "success": False,
                    "already_running": True,
                    "alreadyRunning": True,
                    "existing_lane": dup["lane"],
                    "existing_pid": dup["pid"],
                    "lane": dup["lane"],
                    "pid": dup["pid"],
                    "job_type": str(job_type or ""),
                    "queued": False,
                    "queuePosition": 0,
                    "message": f"'{dup['title']}' is already {dup['status'].lower()} on {dup['lane']} (PID {dup['pid'] or 'starting'}).",
                }

        # 1. ONLY TCDB web scrapers serialize behind each other (to respect TCDB's ~25 req/min rate limit).
        if _is_tcdb_rate_limited_job(job_type, payload=payload, title=title):
            exclude_sk = base_lane_from_slot(lane) if (is_queued_continuation and lane) else None
            heavy_slot, heavy_pid = _find_running_heavy_tcdb_slot(exclude_slot=exclude_sk)
            if heavy_slot is not None:
                enqueue_job_for_lane(job_type, title, payload, lane=heavy_slot, log_queue_notice=False)
                q_len = len(load_lane_job_queue(heavy_slot))
                q_msg = f"[QUEUED #{q_len} behind active TCDB scraper on {heavy_slot}] '{title}' waiting for PID {heavy_pid}."
                append_job_log(q_msg, lane=heavy_slot)
                q_ev_file = append_queue_event_log(q_msg, lane=heavy_slot, job_type=job_type)
                return {
                    "pid": heavy_pid,
                    "queued": True,
                    "queuePosition": q_len,
                    "lane": heavy_slot,
                    "taskLogFile": str(q_ev_file),
                    "queueEventsLog": str(q_ev_file),
                }

        # 1.25. Dedicated Scan Worker Concurrency Cap (`MAX_CONCURRENT_SCAN_WORKERS`, default 3):
        #       Queues excess `scan_ingest` jobs cleanly behind active scan workers while leaving
        #       remaining slots (`slot_4`..`slot_8`) free for non-GPU / non-TCDB jobs.
        if str(job_type or "").strip() == "scan_ingest":
            exclude_scan_sk = base_lane_from_slot(lane) if (is_queued_continuation and lane) else None
            max_scan_workers = _get_effective_scan_worker_cap()
            running_scan_slots = _get_running_scan_slots(exclude_slot=exclude_scan_sk)
            if len(running_scan_slots) >= max_scan_workers:
                least_scan_slot = min(running_scan_slots, key=lambda sk: len(load_lane_job_queue(sk)))
                st_scan_busy = get_active_job_state(lane=least_scan_slot)
                active_scan_pid = int(st_scan_busy.get("pid", 0))
                enqueue_job_for_lane(job_type, title, payload, lane=least_scan_slot, log_queue_notice=False)
                q_len = len(load_lane_job_queue(least_scan_slot))
                q_msg = (
                    f"[QUEUED #{q_len} — Scan Worker Cap {len(running_scan_slots)}/{max_scan_workers} Active] "
                    f"'{title}' queued on {least_scan_slot}."
                )
                append_job_log(q_msg, lane=least_scan_slot)
                q_ev_file = append_queue_event_log(q_msg, lane=least_scan_slot, job_type=job_type)
                return {
                    "pid": active_scan_pid,
                    "queued": True,
                    "queuePosition": q_len,
                    "lane": least_scan_slot,
                    "maxScanWorkers": max_scan_workers,
                    "taskLogFile": str(q_ev_file),
                    "queueEventsLog": str(q_ev_file),
                }

        # 1.5. Enforce configurable GPU worker cap (`max_concurrent_gpu_workers`, 1-8, VRAM-aware default)
        is_gpu_job = str(job_type or "").strip() in GPU_USING_JOB_TYPES
        if is_gpu_job:
            exclude_gpu_sk = base_lane_from_slot(lane) if (is_queued_continuation and lane) else None
            max_gpu_workers = get_effective_max_gpu_workers()
            running_gpu_slots = _get_running_gpu_slots(exclude_slot=exclude_gpu_sk)
            if len(running_gpu_slots) >= max_gpu_workers:
                least_gpu_slot = min(running_gpu_slots, key=lambda sk: len(load_lane_job_queue(sk)))
                st_gpu_busy = get_active_job_state(lane=least_gpu_slot)
                active_gpu_pid = int(st_gpu_busy.get("pid", 0))
                enqueue_job_for_lane(job_type, title, payload, lane=least_gpu_slot, log_queue_notice=False)
                q_len = len(load_lane_job_queue(least_gpu_slot))
                q_msg = (
                    f"[QUEUED #{q_len} — GPU Worker Cap {len(running_gpu_slots)}/{max_gpu_workers} Active] "
                    f"'{title}' queued on {least_gpu_slot}."
                )
                append_job_log(q_msg, lane=least_gpu_slot)
                q_ev_file = append_queue_event_log(q_msg, lane=least_gpu_slot, job_type=job_type)
                return {
                    "pid": active_gpu_pid,
                    "queued": True,
                    "queuePosition": q_len,
                    "lane": least_gpu_slot,
                    "maxGpuWorkers": max_gpu_workers,
                    "taskLogFile": str(q_ev_file),
                    "queueEventsLog": str(q_ev_file),
                }

        # 1.75. Serialize distinct valuation jobs & mutating background apply jobs cleanly via Batting Order queue
        #       (Dry-run `audit_attributes` and `cleanup_redundant_subsets` NEVER block valuation jobs!)
        if str(job_type or "").strip() in ("refresh_market_valuations", "price_cards"):
            exclude_val_sk = base_lane_from_slot(lane) if (is_queued_continuation and lane) else None
            val_slot, val_pid = _find_running_valuation_slot(exclude_slot=exclude_val_sk)
            mutating_bg = None
            try:
                from Core.maintenance_scheduler import has_active_mutating_background_task

                mutating_bg = has_active_mutating_background_task()
            except Exception:
                mutating_bg = None
            if val_slot is not None or mutating_bg is not None:
                target_q_slot = val_slot or "slot_1"
                enqueue_job_for_lane(job_type, title, payload, lane=target_q_slot, log_queue_notice=False)
                q_len = len(load_lane_job_queue(target_q_slot))
                blocker_desc = f"active valuation on {val_slot}" if val_slot else f"{mutating_bg.get('title', 'mutating background job')}"
                q_msg = f"[QUEUED #{q_len} behind {blocker_desc}] '{title}' waiting."
                append_job_log(q_msg, lane=target_q_slot)
                q_ev_file = append_queue_event_log(q_msg, lane=target_q_slot, job_type=job_type)
                return {
                    "ok": True,
                    "success": True,
                    "pid": val_pid,
                    "queued": True,
                    "queue_position": q_len,
                    "queuePosition": q_len,
                    "job_type": str(job_type),
                    "lane": target_q_slot,
                    "message": f"Queued (#{q_len}) — '{title}' will start automatically when active job finishes.",
                    "taskLogFile": str(q_ev_file),
                    "queueEventsLog": str(q_ev_file),
                }

        # 2. Pick target slot: dedicated `slot_polish_1..2` for `stage2_polish`, else `slot_1..slot_8`
        explicit_s = str(lane or "").strip()
        if str(job_type or "").strip() == "stage2_polish":
            polish_candidates = [sk for sk in STAGE2_POLISH_LANE_KEYS if sk in PROCESS_LANES] or _general_process_lane_keys()
            if explicit_s in polish_candidates:
                polish_order = [explicit_s] + [s for s in polish_candidates if s != explicit_s]
            else:
                polish_order = polish_candidates
            idle_slot = None
            for p_sk in polish_order:
                is_b_p, _ = _is_slot_currently_busy(p_sk)
                if not is_b_p:
                    idle_slot = p_sk
                    break
            if idle_slot is None:
                busy_p_slot = polish_order[0]
                st_p_busy = get_active_job_state(lane=busy_p_slot)
                return {
                    "pid": int(st_p_busy.get("pid", 0)),
                    "queued": False,
                    "alreadyRunning": True,
                    "queuePosition": 0,
                    "lane": busy_p_slot,
                    "taskLogFile": str(st_p_busy.get("run_log_file") or ""),
                }
        else:
            gen_slots = _general_process_lane_keys()
            preferred_s = explicit_s if explicit_s in gen_slots else None
            if is_queued_continuation and preferred_s:
                idle_slot = preferred_s
            else:
                idle_slot = _pick_first_idle_slot(preferred=preferred_s)

            if idle_slot is None:
                # All 8 parallel worker slots are genuinely busy -> queue onto the shortest-queue general slot
                least_slot = min(gen_slots, key=lambda sk: len(load_lane_job_queue(sk)))
                st_busy = get_active_job_state(lane=least_slot)
                active_pid = int(st_busy.get("pid", 0))
                enqueue_job_for_lane(job_type, title, payload, lane=least_slot, log_queue_notice=False)
                q_len = len(load_lane_job_queue(least_slot))
                q_msg = f"[QUEUED #{q_len} — All 8 Parallel Workers Busy] '{title}' queued on {least_slot}."
                append_job_log(q_msg, lane=least_slot)
                q_ev_file = append_queue_event_log(q_msg, lane=least_slot, job_type=job_type)
                return {
                    "pid": active_pid,
                    "queued": True,
                    "queuePosition": q_len,
                    "lane": least_slot,
                    "taskLogFile": str(q_ev_file),
                    "queueEventsLog": str(q_ev_file),
                }

        target_slot = idle_slot
        base_lane = idle_slot
        _clear_lane_stop_file(target_slot)
        try:
            get_lane_pause_file(target_slot).unlink(missing_ok=True)
        except Exception:
            pass

        inferred_batch = ""
        if isinstance(payload, dict):
            if payload.get("batch_name"):
                inferred_batch = str(payload.get("batch_name")).strip()
            elif isinstance(payload.get("batch_names"), list) and payload.get("batch_names"):
                inferred_batch = str(payload["batch_names"][0]).strip()
            elif payload.get("batch_dir"):
                inferred_batch = Path(str(payload["batch_dir"])).name
            elif payload.get("set_filter"):
                inferred_batch = str(payload.get("set_filter")).strip()

        cp_id_for_run = str((payload or {}).get("_checkpoint_id") or "").strip() or make_checkpoint_id(
            job_type, target_slot, inferred_batch
        )
        run_payload = dict(payload or {})
        run_payload["_checkpoint_id"] = cp_id_for_run

        try:
            atomic_write_text(
                get_lane_meta_file(target_slot),
                json.dumps(
                    {
                        "checkpoint_id": cp_id_for_run,
                        "lane": target_slot,
                        "job_type": job_type,
                        "title": title,
                        "batch_name": inferred_batch,
                        "payload": {k: v for k, v in run_payload.items() if not str(k).startswith("_")},
                        "completed_keys": list(run_payload.get("_completed_keys") or []),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

        log_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        live_logs_dir = _resolve_live_logs_dir()
        payload_file = live_logs_dir / f"bg_job_payload_{target_slot}_{int(time.time()*1000)}.json"
        atomic_write_text(
            payload_file,
            json.dumps(
                {
                    "lane": target_slot,
                    "base_lane": base_lane,
                    "job_type": job_type,
                    "title": title,
                    "payload": run_payload,
                    "log_ts": log_ts,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        try:
            _venv_ok = TABULAS_VENV_PYTHON.exists()
        except OSError:
            _venv_ok = False
        worker_python = str(TABULAS_VENV_PYTHON) if _venv_ok else sys.executable
        _cli_self = Path(__file__).resolve()
        cli_exe_path = (
            (APP_DIR / "cli.py")
            if (APP_DIR / "cli.py").exists()
            else ((BASE_DIR / "cli.py") if (BASE_DIR / "cli.py").exists() else _cli_self)
        )
        cmd = [worker_python, "-u", str(cli_exe_path), "--bg-job", str(payload_file)]
        try:
            from Core.idle_governor import get_subprocess_priority_flags

            creation_flags = get_subprocess_priority_flags("foreground")
        except Exception:
            creation_flags = 0
            if sys.platform.startswith("win"):
                creation_flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                creation_flags |= int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000))

        env = os.environ.copy()
        env["CARDS_BASE_DIR"] = os.environ.get("CARDS_BASE_DIR") or str(BASE_DIR)
        env["TABULAS_SET_LIBRARY_DIR"] = os.environ.get("TABULAS_SET_LIBRARY_DIR") or str(SET_LIBRARY_ROOT)
        env["TABULAS_ARCHIVE_DIR"] = os.environ.get("TABULAS_ARCHIVE_DIR") or str(ARCHIVE_DIR)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["TABULAS_BG_SUBPROCESS"] = "1"
        if str(job_type or "").strip() == "stage2_polish":
            env["TABULAS_STAGE2_CPU_ONLY"] = "1"
            env["CUDA_VISIBLE_DEVICES"] = "-1"

        resume_s_ep = run_payload.get("_resume_started_epoch")
        launch_ep = float(resume_s_ep) if resume_s_ep is not None and float(resume_s_ep or 0.0) > 0.0 else time.time()
        launch_tot_paused = max(0.0, float(run_payload.get("_resume_total_paused_seconds") or 0.0))
        est_total = max(1, int(payload.get("estimated_total", 1)))
        target_sig = build_job_target_signature(job_type, run_payload)
        job_id_str = f"{target_slot}:{job_type}:{int(launch_ep * 1000)}"
        write_job_state(
            "STARTING",
            job_type,
            title,
            current=0,
            total=est_total,
            current_item=f"Launching worker on {target_slot}...",
            start_epoch=launch_ep,
            pid=0,
            lane=target_slot,
            total_paused_seconds=launch_tot_paused,
            extra_fields={"target_signature": target_sig, "job_id": job_id_str},
        )

        if is_gpu_job:
            _apply_gpu_worker_launch_stagger()

        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
            env=env,
        )
        worker_pid = int(getattr(proc, "pid", 0) or os.getpid())
        try:
            from Core.memory_manager import register_child_pid

            register_child_pid(worker_pid)
        except Exception:
            pass
        task_log_file = get_task_log_file(
            job_type,
            worker_id=target_slot,
            pid=worker_pid,
            ts_str=log_ts,
        )
        _safe_log_worker_event(
            "DISPATCHED",
            lane=target_slot,
            job_type=job_type,
            pid=worker_pid,
            details={
                "title": title,
                "task_log_file": str(task_log_file),
                "is_queued_continuation": bool(is_queued_continuation),
            },
        )

        lane_log_file = get_lane_log_file(target_slot)
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        header_line = (
            f"========================================================================\n"
            f"=== [{PROCESS_LANES[base_lane]['short_name']}] {title} | Task: {job_type} | PID: {worker_pid} | Started: {now_s} ===\n"
            f"=== Auto-Saved Verbose Log: {task_log_file} ===\n"
            f"=== Payload: {json.dumps(payload, default=str)[:800]} ===\n"
            f"========================================================================\n"
        )
        lane_write_mode = "a" if is_queued_continuation else "w"
        with open(lane_log_file, lane_write_mode, encoding="utf-8") as lf:
            if is_queued_continuation:
                lf.write("\n")
            lf.write(header_line)
        try:
            with open(task_log_file, "a", encoding="utf-8") as tf:
                tf.write("\n" + header_line)
                tf.flush()
        except Exception:
            pass

        # Attach child PID only if child has not already written newer progress or finished
        cur_st = get_active_job_state(lane=target_slot)
        if (
            cur_st.get("status") in ("STARTING", "RUNNING")
            and int(cur_st.get("pid", 0)) == 0
            and abs(float(cur_st.get("start_epoch", 0.0)) - launch_ep) < 1.0
        ):
            write_job_state(
                str(cur_st.get("status") or "STARTING"),
                job_type,
                title,
                current=0,
                total=est_total,
                current_item=f"Starting PID {worker_pid} -> {task_log_file.name}",
                start_epoch=launch_ep,
                pid=worker_pid,
                lane=target_slot,
                total_paused_seconds=launch_tot_paused,
                extra_fields={"target_signature": target_sig, "job_id": job_id_str},
            )
        return {
            "pid": worker_pid,
            "queued": False,
            "queuePosition": 0,
            "lane": target_slot,
            "status": "STARTING",
            "job_id": job_id_str,
            "target_signature": target_sig,
            "taskLogFile": str(task_log_file),
        }


def start_background_job(
    job_type: str,
    title: str,
    payload: dict,
    lane: Optional[str] = None,
    execution_mode: str = "queue",
    is_queued_continuation: bool = False,
) -> int:
    res = start_or_queue_background_job(
        job_type=job_type,
        title=title,
        payload=payload,
        lane=lane,
        execution_mode=execution_mode,
        is_queued_continuation=is_queued_continuation,
    )
    return int(res.get("pid", 0))


def ensure_global_scan_queue_workers(
    max_workers: Optional[int] = None,
    db_path: Optional[Path] = None,
    fast_id_only: bool = True,
) -> dict:
    """
    Ensures up to `MAX_CONCURRENT_SCAN_WORKERS` (default 3, `BELOW_NORMAL_PRIORITY_CLASS`)
    generic `scan_ingest` queue-consumer workers are running across idle `slot_1..slot_8` lanes
    to consume micro-slices from `Core.global_scan_queue`. Never restarts already-running workers!
    """
    from Core.global_scan_queue import DEFAULT_MICRO_SLICE_SIZE, get_active_queue_summary

    ensure_directories()
    summary = get_active_queue_summary(db_path=db_path)
    pending_cards = int(summary.get("pending_cards") or 0)
    total_cards = max(1, int(summary.get("total_cards") or pending_cards or 1))

    scan_cap = (
        max(1, min(8, int(max_workers)))
        if max_workers is not None
        else _get_effective_scan_worker_cap()
    )
    gpu_cap = get_effective_max_gpu_workers()
    eff_cap = scan_cap if max_workers is not None else max(1, min(scan_cap, gpu_cap))
    # Stage-1 ID is capped to exactly 1 GPU consumer (`slot_id` role) so DINOv2 on DirectML is never
    # contended; CPU Stage-2 polish/pre-grade runs on `slot_polish_1..2` (Core.global_scan_queue).
    try:
        from Core.global_scan_queue import MAX_CONCURRENT_ID_WORKERS as _MAX_ID_W
    except Exception:
        _MAX_ID_W = 1
    eff_cap = max(1, min(int(eff_cap), int(_MAX_ID_W)))

    # If any existing `scan_ingest` consumer slot was previously PAUSED, unpause it so it wakes up immediately!
    if pending_cards > 0:
        for sk_chk in list(PROCESS_LANES.keys()):
            try:
                st_chk = get_active_job_state(lane=sk_chk)
                if (
                    str(st_chk.get("job_type") or "") == "scan_ingest"
                    and (str(st_chk.get("status") or "").upper() == "PAUSED" or get_lane_pause_file(sk_chk).exists())
                ):
                    resume_active_job(lane=sk_chk)
            except Exception:
                pass

    running_slots = _get_running_scan_slots()
    if pending_cards <= 0:
        pids_now = [int(get_active_job_state(lane=sk).get("pid") or 0) for sk in running_slots]
        return {
            "ok": True,
            "workers_started": 0,
            "workers_queued": 0,
            "active_workers": len(running_slots),
            "max_scan_workers": eff_cap,
            "lanes": list(running_slots),
            "pids": [p for p in pids_now if p > 0],
            "jobs": [],
        }

    slices_available = sum(
        max(1, (int(b.get("pending_cards") or 0) + DEFAULT_MICRO_SLICE_SIZE - 1) // DEFAULT_MICRO_SLICE_SIZE)
        for b in (summary.get("per_batch_progress") or [])
        if int(b.get("pending_cards") or 0) > 0
    )
    if slices_available <= 0:
        slices_available = max(1, (pending_cards + DEFAULT_MICRO_SLICE_SIZE - 1) // DEFAULT_MICRO_SLICE_SIZE)

    desired_workers = max(1, min(eff_cap, slices_available))
    to_spawn = max(0, desired_workers - len(running_slots))

    spawned_jobs: list[dict] = []
    started_cnt = 0
    queued_cnt = 0

    for _ in range(to_spawn):
        already_queued_consumer = any(
            isinstance(q_it, dict)
            and str(q_it.get("job_type") or "") == "scan_ingest"
            and bool((q_it.get("payload") or {}).get("queue_consumer"))
            for sk_q in PROCESS_LANES.keys()
            for q_it in load_lane_job_queue(sk_q)
        )
        if already_queued_consumer and (len(_get_running_scan_slots()) > 0 or queued_cnt > 0):
            break

        job_res = start_or_queue_background_job(
            job_type="scan_ingest",
            title="Batch Scan Queue Worker",
            payload={
                "queue_consumer": True,
                "fast_id_only": bool(fast_id_only),
                "db_path": str(db_path) if db_path is not None else "",
                "estimated_total": total_cards,
            },
            lane=None,
            execution_mode="queue",
        )
        spawned_jobs.append(job_res)
        if job_res.get("queued"):
            queued_cnt += 1
            break
        started_cnt += 1

    active_slots_after = _get_running_scan_slots()
    all_lanes = list(dict.fromkeys(list(active_slots_after) + [str(j.get("lane") or "") for j in spawned_jobs if j.get("lane")]))
    all_pids: list[int] = []
    for sk in active_slots_after:
        pv = int(get_active_job_state(lane=sk).get("pid") or 0)
        if pv > 0 and pv not in all_pids:
            all_pids.append(pv)
    for j in spawned_jobs:
        pv = int(j.get("pid") or 0)
        if pv > 0 and pv not in all_pids:
            all_pids.append(pv)

    return {
        "ok": True,
        "workers_started": started_cnt,
        "workers_queued": queued_cnt,
        "active_workers": len(active_slots_after),
        "max_scan_workers": eff_cap,
        "lanes": all_lanes,
        "pids": all_pids,
        "jobs": spawned_jobs,
    }


ensure_scan_queue_workers = ensure_global_scan_queue_workers


def _get_running_stage2_polish_slots() -> list[str]:
    running: list[str] = []
    for sk in STAGE2_POLISH_LANE_KEYS:
        if sk not in PROCESS_LANES:
            continue
        is_b, st = _is_slot_currently_busy(sk)
        if is_b and str(st.get("job_type") or "").strip() == "stage2_polish":
            running.append(sk)
    return running


def ensure_stage2_polish_subprocess_workers(
    db_path: Optional[Path] = None,
    max_workers: int = 2,
    pending_hint: Optional[int] = None,
    force: bool = False,
) -> dict:
    """
    Ensures up to `MAX_STAGE2_POLISH_WORKERS` (2, `BELOW_NORMAL_PRIORITY_CLASS`, CPU-only)
    dedicated `stage2_polish` worker subprocesses are running on `slot_polish_1` and `slot_polish_2`
    ONLY when `has_active_scan_queue_work(db_path)` is False (or `force=True` explicit override).
    """
    from Core.global_scan_queue import (
        MAX_STAGE2_POLISH_WORKERS,
        get_stage2_progress,
        has_active_scan_queue_work,
    )

    ensure_directories()
    cap = max(1, min(int(MAX_STAGE2_POLISH_WORKERS), int(max_workers or MAX_STAGE2_POLISH_WORKERS)))
    s2_map = get_stage2_progress(db_path=db_path)
    pending = (
        int(pending_hint)
        if pending_hint is not None
        else sum(int(v.get("stage2_pending") or 0) for v in s2_map.values())
    )
    total_s2 = max(1, sum(int(v.get("stage2_total") or 0) for v in s2_map.values()) or pending or 1)

    running_slots = _get_running_stage2_polish_slots()
    if not force and has_active_scan_queue_work(db_path=db_path):
        return {
            "ok": True,
            "workers_started": 0,
            "active_workers": len(running_slots),
            "slots": list(running_slots),
            "pids": [],
            "pending": pending,
            "jobs": [],
            "dormant": True,
            "dormant_reason": "active_scan_queue_work",
        }
    if pending <= 0:
        pids_now = [int(get_active_job_state(lane=sk).get("pid") or 0) for sk in running_slots]
        return {
            "ok": True,
            "workers_started": 0,
            "active_workers": len(running_slots),
            "slots": list(running_slots),
            "pids": [p for p in pids_now if p > 0],
            "pending": 0,
            "jobs": [],
            "dormant": False,
        }

    want = min(cap, max(len(running_slots), pending))
    to_spawn = max(0, want - len(running_slots))
    spawned_jobs: list[dict] = []
    started_cnt = 0

    for idx_slot, slot_name in enumerate(STAGE2_POLISH_LANE_KEYS[:cap], start=1):
        if started_cnt >= to_spawn:
            break
        if slot_name not in PROCESS_LANES:
            continue
        is_b, _ = _is_slot_currently_busy(slot_name)
        if is_b:
            continue
        worker_title = f"📐 Stage-2 CPU Pre-Grade Worker #{idx_slot}"
        job_res = start_or_queue_background_job(
            job_type="stage2_polish",
            title=worker_title,
            payload={
                "queue_consumer": True,
                "stage2_worker_index": idx_slot,
                "db_path": str(db_path) if db_path is not None else "",
                "estimated_total": total_s2,
                "force": bool(force),
            },
            lane=slot_name,
            execution_mode="queue",
        )
        spawned_jobs.append(job_res)
        if not job_res.get("alreadyRunning") and not job_res.get("queued"):
            started_cnt += 1

    active_after = _get_running_stage2_polish_slots()
    pids_after: list[int] = []
    for sk in active_after:
        pv = int(get_active_job_state(lane=sk).get("pid") or 0)
        if pv > 0 and pv not in pids_after:
            pids_after.append(pv)
    for j in spawned_jobs:
        pv = int(j.get("pid") or 0)
        if pv > 0 and pv not in pids_after:
            pids_after.append(pv)

    return {
        "ok": True,
        "workers_started": started_cnt,
        "active_workers": len(active_after),
        "slots": active_after,
        "pids": pids_after,
        "pending": pending,
        "jobs": spawned_jobs,
    }


def _build_scoped_specs_from_cli_payload(
    base_payload: dict,
    batches_list: list,
    *,
    sort_largest_first: bool = False,
) -> tuple[list[dict], list[str], list[str]]:
    """Builds `enqueue_scoped_batches` specs from CLI/API payload + discovered batch objects."""
    if "fast_id_only" in base_payload and base_payload["fast_id_only"] is not None:
        eff_fast_id = bool(base_payload["fast_id_only"])
    elif "fastIdOnly" in base_payload and base_payload["fastIdOnly"] is not None:
        eff_fast_id = bool(base_payload["fastIdOnly"])
    else:
        eff_fast_id = bool(RUNTIME_CONFIG.get("batch_fast_id_only", True))

    shared_scope = (
        base_payload.get("scope_filters")
        if "scope_filters" in base_payload
        else base_payload.get("scopeFilters")
    )
    raw_batch_scopes = (
        base_payload.get("batch_scope_filters")
        if isinstance(base_payload.get("batch_scope_filters"), dict)
        else (
            base_payload.get("batchScopeFilters")
            if isinstance(base_payload.get("batchScopeFilters"), dict)
            else {}
        )
    )
    active_or_queued = _get_active_or_queued_scan_batches()

    candidates: list[tuple[int, str, object]] = []
    skipped_active: list[str] = []
    skipped_empty: list[str] = []
    for batch_obj in batches_list:
        b_name = str(getattr(batch_obj, "batch_name", "") or "").strip()
        if not b_name:
            continue
        if b_name in active_or_queued:
            skipped_active.append(b_name)
            continue
        rem_est = _estimate_batch_remaining_units(batch_obj)
        if rem_est <= 0:
            skipped_empty.append(b_name)
            continue
        candidates.append((rem_est, b_name, batch_obj))

    if sort_largest_first:
        candidates.sort(key=lambda item: (-item[0], item[1].lower()))

    specs: list[dict] = []
    for order_idx, (_rem_est, b_name, batch_obj) in enumerate(candidates, 1):
        b_scope = (
            raw_batch_scopes[b_name]
            if b_name in raw_batch_scopes and raw_batch_scopes[b_name] is not None
            else shared_scope
        )
        specs.append(
            {
                "batch_name": b_name,
                "batting_order": order_idx,
                "scope_mode": "scoped" if b_scope else "unscoped_auto",
                "scope_filters": list(b_scope) if isinstance(b_scope, list) else [],
                "locked_set": base_payload.get("locked_set") or "",
                "locked_subset": base_payload.get("locked_subset") or "",
                "fast_id_only": eff_fast_id,
                "card_size": base_payload.get("card_size") or "auto",
                "default_raw_price": base_payload.get("default_raw_price", 1.0),
                "apply_uniform_crop": base_payload.get(
                    "apply_uniform_crop",
                    base_payload.get("applyUniformCrop", RUNTIME_CONFIG.get("batch_apply_uniform_crop", True)),
                ),
                "parallel_heavy_mode": bool(base_payload.get("parallel_heavy_mode", False)),
                "auto_split_flatbed": bool(base_payload.get("auto_split_flatbed", True)),
                "flatbed_flip_mode": str(base_payload.get("flatbed_flip_mode") or "auto"),
                "enable_cardsight_fallback": bool(base_payload.get("enable_cardsight_fallback", True)),
                "is_graded_batch": bool(base_payload.get("is_graded_batch", False)),
                "enable_cert_lookup": bool(base_payload.get("enable_cert_lookup", False)),
                "folder_path": str(getattr(batch_obj, "folder_path", "") or ""),
            }
        )
    return specs, skipped_active, skipped_empty


def start_batch_scan_fanout(
    payload: Optional[dict] = None,
    title_prefix: str = "Batch Scan Processing",
) -> dict:
    """
    Global SQLite-WAL Micro-Slice Queue dispatcher for "Process All" (`scan_ingest`):
      - Discovers pending incoming scan batches, deduplicating active/completed batches.
      - Enqueues all batches into `Core.global_scan_queue.enqueue_scoped_batches` (pre-SKU multifeed
        quarantine + strictly contiguous stack SKUs + hot-append support).
      - Launches up to `MAX_CONCURRENT_SCAN_WORKERS` (default 3, `BELOW_NORMAL_PRIORITY_CLASS`)
        generic queue-consumer workers across `slot_1..slot_8`.
    """
    from Core.global_scan_queue import enqueue_scoped_batches

    ensure_directories()
    base_payload = dict(payload or {})
    base_payload.pop("fan_out_all_batches", None)
    base_payload.pop("fanOutAllBatches", None)

    max_scan = _get_effective_scan_worker_cap()
    max_gpu = get_effective_max_gpu_workers()

    explicit_scoped = base_payload.get("scoped_batches")
    if isinstance(explicit_scoped, list) and explicit_scoped:
        discovered_count = len(explicit_scoped)
        skipped_active: list[str] = []
        skipped_empty_or_complete: list[str] = []
        specs = list(explicit_scoped)
    else:
        discovered = discover_incoming_scan_batches()
        discovered_count = len(discovered)
        target_names = set(base_payload.get("batch_names") or [])
        filtered_disc = [b for b in discovered if not target_names or b.batch_name in target_names]
        specs, skipped_active, skipped_empty_or_complete = _build_scoped_specs_from_cli_payload(
            base_payload,
            filtered_disc,
            sort_largest_first=not bool(target_names),
        )

    enqueue_res = (
        enqueue_scoped_batches(specs, auto_spawn_workers=True)
        if specs
        else {
            "ok": True,
            "success": True,
            "appended_to_running": False,
            "staged_batches": [],
            "skipped_batches": [],
            "total_cards_enqueued": 0,
            "pre_quarantined_multifeeds": 0,
            "sku_range": [],
            "workers_started": 0,
            "active_workers": len(_get_running_scan_slots()),
            "worker_lanes": _get_running_scan_slots(),
            "pids": [],
        }
    )

    for sb in enqueue_res.get("skipped_batches") or []:
        rsn = str(sb.get("reason") or "")
        bn_s = str(sb.get("batch_name") or "")
        if not bn_s:
            continue
        if "active" in rsn:
            if bn_s not in skipped_active:
                skipped_active.append(bn_s)
        elif bn_s not in skipped_empty_or_complete:
            skipped_empty_or_complete.append(bn_s)

    staged_list = list(enqueue_res.get("staged_batches") or [])
    w_lanes = list(enqueue_res.get("worker_lanes") or [])
    w_pids = list(enqueue_res.get("pids") or [])
    started_workers = int(enqueue_res.get("workers_started") or 0)
    first_lane = w_lanes[0] if w_lanes else "slot_1"
    first_pid = int(w_pids[0]) if w_pids else 0

    return {
        **enqueue_res,
        "fanout": True,
        "discovered_count": discovered_count,
        "dispatched_count": len(staged_list),
        "started_count": started_workers,
        "queued_count": max(0, len(staged_list) - started_workers),
        "skipped_active_count": len(skipped_active),
        "skipped_active_batches": skipped_active,
        "skipped_empty_or_complete_count": len(skipped_empty_or_complete),
        "skipped_empty_or_complete_batches": skipped_empty_or_complete,
        "max_scan_workers": max_scan,
        "max_gpu_workers": max_gpu,
        "jobs": staged_list,
        "lane": first_lane,
        "pid": first_pid,
        "queued": False,
        "queuePosition": 0,
    }


def _query_windows_task_status(task_name: str) -> tuple[str, str]:
    """Queries live OS status and Next Run Time from Windows Task Scheduler via schtasks."""
    if os.name != "nt" or not task_name:
        return "Local Registry Only", "—"
    try:
        res = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name, "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=6,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return "Not Registered in OS", "—"
        reader = csv.reader(io.StringIO(res.stdout.strip()))
        row = next(reader, None)
        if row and len(row) >= 3:
            next_run = str(row[1]).strip() or "—"
            os_stat = str(row[2]).strip() or "Ready"
            icon = "🟢" if os_stat.lower() in ("ready", "running") else "⏸️"
            return f"{icon} {os_stat}", next_run
    except Exception:
        pass
    return "Not Registered in OS", "—"


def load_all_scheduled_jobs(query_live_os_status: bool = True) -> list[dict]:
    ensure_directories()
    if not UNIFIED_SCHEDULES_FILE.exists():
        legacy_sched = SET_LIBRARY_CACHE_DIR / "unified_schedules_registry.json"
        if legacy_sched.exists():
            try:
                UNIFIED_SCHEDULES_FILE.write_text(legacy_sched.read_text(encoding="utf-8-sig"), encoding="utf-8")
            except Exception:
                pass
    jobs = []
    if UNIFIED_SCHEDULES_FILE.exists():
        try:
            loaded = json.loads(UNIFIED_SCHEDULES_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                jobs = loaded
        except Exception:
            jobs = []

    if query_live_os_status and os.name == "nt":
        for j in jobs:
            t_name = str(j.get("Task_Name") or "").strip()
            if t_name:
                os_stat, next_run = _query_windows_task_status(t_name)
                j["OS_Status"] = os_stat
                j["Next_Run"] = next_run
    return jobs


def save_and_sync_all_scheduled_jobs(jobs_list: list[dict]) -> tuple[list[dict], list[str]]:
    ensure_directories()
    prev_jobs = load_all_scheduled_jobs(query_live_os_status=False)
    prev_task_names = {str(j.get("Task_Name") or "").strip() for j in prev_jobs if str(j.get("Task_Name") or "").strip()}

    worker_py = str(TABULAS_VENV_PYTHON) if TABULAS_VENV_PYTHON.exists() else sys.executable
    _cli_self = Path(__file__).resolve()
    cli_script = str(
        (APP_DIR / "cli.py")
        if (APP_DIR / "cli.py").exists()
        else ((BASE_DIR / "cli.py") if (BASE_DIR / "cli.py").exists() else _cli_self)
    )
    sync_msgs: list[str] = []
    new_task_names: set[str] = set()
    cleaned_jobs: list[dict] = []

    for idx, j in enumerate(jobs_list or [], 1):
        p_mode = str(j.get("Pipeline_Mode") or "auto_scrape").strip()
        cat_meta = SCHEDULED_PIPELINE_CATALOG.get(p_mode, SCHEDULED_PIPELINE_CATALOG["auto_scrape"])
        t_name = re.sub(r"[^A-Za-z0-9_\-]", "_", str(j.get("Task_Name") or f"{cat_meta['default_task_name']}_{idx}").strip())
        freq = str(j.get("Frequency") or "DAILY").strip().upper()
        if freq not in ("DAILY", "WEEKLY", "HOURLY", "MONTHLY", "ONCE"):
            freq = "DAILY"
        t_24h = str(j.get("Time_24h") or "03:00").strip()
        if not re.match(r"^\d{1,2}:\d{2}$", t_24h):
            t_24h = "03:00"
        elif len(t_24h) == 4:
            t_24h = "0" + t_24h
        enabled = bool(j.get("Enabled", False))
        new_task_names.add(t_name)

        os_stat = "⏸️ Disabled"
        next_run = "—"
        if os.name == "nt":
            if enabled:
                task_cmd = f'"{worker_py}" "{cli_script}" {cat_meta["cli_flag"]}'
                cmd = ["schtasks", "/Create", "/F", "/SC", freq, "/TN", t_name, "/TR", task_cmd, "/ST", t_24h]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if res.returncode == 0:
                    os_stat, next_run = _query_windows_task_status(t_name)
                    sync_msgs.append(f"✅ Synced '{t_name}' ({freq} @ {t_24h})")
                else:
                    err_s = (res.stderr or res.stdout or "Unknown schtasks error").strip()
                    os_stat = f"⚠️ Sync Error"
                    sync_msgs.append(f"⚠️ Failed '{t_name}': {err_s[:120]}")
            else:
                subprocess.run(["schtasks", "/Delete", "/TN", t_name, "/F"], capture_output=True, text=True, timeout=6)
                sync_msgs.append(f"⏸️ Disabled/Removed OS task '{t_name}'")

        cleaned_jobs.append({
            "Schedule_ID": str(j.get("Schedule_ID") or f"SCHED-{idx:03d}").strip(),
            "Task_Name": t_name,
            "Pipeline_Mode": p_mode,
            "Activity_Label": str(j.get("Activity_Label") or cat_meta["label"]).strip(),
            "Frequency": freq,
            "Time_24h": t_24h,
            "Enabled": enabled,
            "OS_Status": os_stat,
            "Next_Run": next_run,
            "Notes": str(j.get("Notes") or "").strip(),
        })

    # Delete any Windows tasks that were removed from the schedule list
    if os.name == "nt":
        for removed_tn in sorted(prev_task_names - new_task_names):
            subprocess.run(["schtasks", "/Delete", "/TN", removed_tn, "/F"], capture_output=True, text=True, timeout=6)
            sync_msgs.append(f"🗑️ Deleted removed OS task '{removed_tn}'")

    atomic_write_text(UNIFIED_SCHEDULES_FILE, json.dumps(cleaned_jobs, indent=2), encoding="utf-8")
    return cleaned_jobs, sync_msgs or [f"Saved {len(cleaned_jobs)} scheduled job(s)."]


def run_startup_maintenance(keep_logs_days: int = 30, keep_recent_updates: int = 5, lane: Optional[str] = None) -> dict:
    """
    Runs startup & periodic housekeeping cleanly on an idle worker slot:
      1. Archives daily log folders (`Logs\\Logs\\YYYYMMDD\\`) & reports older than 30 days to `D:\\Tabulas Archive\\Logs\\`.
      2. Archives older update packages & snapshots beyond the 5 most recent to `D:\\Tabulas Archive\\Updates\\`.
      3. Cleans orphaned RUNNING states (dead PIDs) & stale `bg_job_payload_*.json` files.
    """
    import Core.config as _cfg

    _fast_move = getattr(_cfg, "fast_atomic_move_dir_or_file", None)
    ensure_directories()
    start_ep = time.time()
    log_file = get_task_log_file("system_startup")
    explicit_lane = str(lane or "").strip()
    if explicit_lane and explicit_lane in PROCESS_LANES:
        sys_slot = explicit_lane
    else:
        sys_slot = _pick_first_idle_slot(preferred="slot_8") or "slot_8"
        clear_lane_monitor_log(sys_slot)

    def _sys_log(msg: str, cur: int, tot: int):
        append_job_log(msg, lane=sys_slot, run_log_file=log_file)
        write_job_state("RUNNING", "system_startup", "System Maintenance & Housekeeping", current=cur, total=tot, current_item=msg, start_epoch=start_ep, pid=os.getpid(), lane=sys_slot)

    _sys_log("🛠️ Running Tabulas System Maintenance...", 0, 3)

    _sb_active = bool(getattr(_cfg, "is_sandbox_write_redirect_active", lambda: False)())
    _sb_root = _cfg._resolve_sandbox_data_dir() if (_sb_active and hasattr(_cfg, "_resolve_sandbox_data_dir")) else None

    # Self-heal any accidentally double-nested folders inside Reference_Library\ (from v0.24.0-beta.1..3)
    rescued_nested_imgs = 0
    if not _sb_active:
        for nested_name, real_target in (
            ("Reference_Library", REFERENCE_TEMPLATES_DIR),
            ("_My_Collection", REVIEWED_CARDS_DIR),
            ("Unprocessed_Cards", UNPROCESSED_CARDS_DIR),
        ):
            nested_dir = REFERENCE_TEMPLATES_DIR / nested_name
            if nested_dir.exists() and nested_dir.is_dir():
                try:
                    if nested_dir.resolve() != real_target.resolve():
                        for f_item in list(nested_dir.rglob("*")):
                            if f_item.is_file():
                                rel_p = f_item.relative_to(nested_dir)
                                dst_p = real_target / rel_p
                                dst_p.parent.mkdir(parents=True, exist_ok=True)
                                if not dst_p.exists():
                                    shutil.move(str(f_item), str(dst_p))
                                    rescued_nested_imgs += 1
                                else:
                                    f_item.unlink()
                        shutil.rmtree(nested_dir, ignore_errors=True)
                except Exception as heal_e:
                    append_job_log(f"[!] Nested library cleanup note ({nested_name}): {heal_e}", lane=sys_slot, run_log_file=log_file)
    if rescued_nested_imgs > 0:
        append_job_log(
            f"🩹 Rescued {rescued_nested_imgs:,} image(s) from nested Reference_Library\\ into {REFERENCE_TEMPLATES_DIR} and removed stray folders.",
            lane=sys_slot,
            run_log_file=log_file,
        )

    archived_log_dirs = 0
    archived_reports = 0
    cutoff_dt = datetime.now() - timedelta(days=keep_logs_days)
    cutoff_day = datetime(cutoff_dt.year, cutoff_dt.month, cutoff_dt.day)

    # v0.29.0-beta.9 (C5): prune BOTH ISO `YYYY-MM-DD` and legacy `YYYYMMDD` day folders from the
    # flattened root and any legacy `Logs\Logs` root; non-date folders (Reports, Logs) are never touched.
    _parse_day = getattr(_cfg, "parse_daily_log_dir_name", None)
    prune_roots: list[Path] = [Path(DAILY_LOGS_ROOT)]
    for leg_r in list(getattr(_cfg, "LEGACY_DAILY_LOGS_ROOTS", []) or []) + [Path(DAILY_LOGS_ROOT) / "Logs"]:
        if Path(leg_r) not in prune_roots:
            prune_roots.append(Path(leg_r))
    if _sb_active and _sb_root is not None:
        _sb_res = Path(os.path.abspath(str(_sb_root))).resolve()
        prune_roots = [
            pr for pr in prune_roots
            if Path(os.path.abspath(str(pr))).resolve() == _sb_res or Path(os.path.abspath(str(pr))).resolve().is_relative_to(_sb_res)
        ]
    for prune_root in prune_roots:
        if not prune_root.exists():
            continue
        for d in sorted(prune_root.iterdir()):
            if not d.is_dir():
                continue
            d_dt = _parse_day(d.name) if callable(_parse_day) else (
                datetime.strptime(d.name, "%Y%m%d") if re.fullmatch(r"\d{8}", d.name) else None
            )
            if d_dt is not None and d_dt < cutoff_day:
                dst_d = ARCHIVE_LOGS_DIR / d_dt.strftime("%Y-%m") / d.name
                try:
                    dst_d.parent.mkdir(parents=True, exist_ok=True)
                    moved_ok = False
                    if callable(_fast_move):
                        res_mv = _fast_move(d, dst_d, merge_if_exists=True)
                        moved_ok = bool(res_mv[0]) if isinstance(res_mv, tuple) else bool(res_mv)
                    if not moved_ok:
                        if dst_d.exists():
                            shutil.rmtree(dst_d, ignore_errors=True)
                        shutil.move(str(d), str(dst_d))
                    archived_log_dirs += 1
                except Exception:
                    pass

    if REPORTS_DIR.exists():
        cutoff_ep = cutoff_dt.timestamp()
        for rf in list(REPORTS_DIR.iterdir()):
            if rf.is_file() and rf.stat().st_mtime < cutoff_ep:
                dst_r = ARCHIVE_LOGS_DIR / "Reports" / rf.name
                try:
                    dst_r.parent.mkdir(parents=True, exist_ok=True)
                    moved_ok = False
                    if callable(_fast_move):
                        res_mv = _fast_move(rf, dst_r, merge_if_exists=True)
                        moved_ok = bool(res_mv[0]) if isinstance(res_mv, tuple) else bool(res_mv)
                    if not moved_ok:
                        shutil.move(str(rf), str(dst_r))
                    archived_reports += 1
                except Exception:
                    pass
    _sys_log(f"Archived {archived_log_dirs} old log folder(s) & {archived_reports} report(s) (> {keep_logs_days}d) -> {ARCHIVE_LOGS_DIR}", 1, 3)

    archived_pkgs, archived_snaps = 0, 0
    try:
        import updater
        _upd_dir = Path(getattr(updater, "UPDATES_DIR", ""))
        _upd_is_temp = bool(getattr(_cfg, "_is_temp_override_path", lambda _p: False)(_upd_dir))
        _upd_in_sb = bool(
            _sb_root is not None
            and Path(os.path.abspath(str(_upd_dir))).resolve().is_relative_to(Path(os.path.abspath(str(_sb_root))).resolve())
        )
        if not _sb_active or _upd_is_temp or _upd_in_sb:
            upd_arc = updater.archive_old_updates(keep_recent=keep_recent_updates)
            archived_pkgs = int(upd_arc.get("archived_packages", 0))
            archived_snaps = int(upd_arc.get("archived_snapshots", 0))
    except Exception as e:
        append_job_log(f"[!] Update archiving skipped: {e}", lane=sys_slot, run_log_file=log_file)
    _sys_log(f"Update retention (keep {keep_recent_updates}): archived {archived_pkgs} package(s) & {archived_snaps} snapshot(s) -> {ARCHIVE_DIR / 'Updates'}", 2, 3)

    cleaned_payloads = 0
    cleaned_orphans = 0
    now_ep = time.time()
    for pf in list(LOGS_DIR.glob("bg_job_payload_*.json")):
        try:
            if now_ep - pf.stat().st_mtime > 1800:
                pf.unlink()
                cleaned_payloads += 1
        except Exception:
            pass
    for lk in PROCESS_LANES.keys():
        if lk == sys_slot:
            continue
        sf = get_lane_state_file(lk)
        if sf.exists():
            try:
                st_d = json.loads(sf.read_text(encoding="utf-8"))
                if st_d.get("status") == "RUNNING" and not _is_pid_running(int(st_d.get("pid", 0))):
                    st_d["status"] = "IDLE"
                    st_d["current_item"] = "Cleaned orphaned state on startup"
                    _atomic_write_json_file(sf, st_d)
                    cleaned_orphans += 1
            except Exception:
                pass

    # Retire obsolete one-time-use scripts to D:\Tabulas Archive\Legacy_Cleanup\Retired_Scripts\
    retired_scripts_cnt = 0
    retired_dst_dir = ARCHIVE_DIR / "Legacy_Cleanup" / "Retired_Scripts"
    obsolete_names = (
        "migrate_set_library.py",
        "migrate_to_tabulas_hub.py",
        "reorganize_tabulas_workspace.py",
        "server.js",
        "api_server.py",
        "cleanup_and_init.py",
        "File_List.py",
    )
    if not _sb_active:
        for search_root in (BASE_DIR, APP_DIR, APP_DIR / "Tools"):
            if not search_root.exists():
                continue
            for fname in obsolete_names:
                cand_f = search_root / fname
                if cand_f.exists() and cand_f.is_file():
                    try:
                        retired_dst_dir.mkdir(parents=True, exist_ok=True)
                        dst_f = retired_dst_dir / fname
                        moved_ok = False
                        if callable(_fast_move):
                            res_mv = _fast_move(cand_f, dst_f, merge_if_exists=True)
                            moved_ok = bool(res_mv[0]) if isinstance(res_mv, tuple) else bool(res_mv)
                        if not moved_ok:
                            if dst_f.exists():
                                dst_f.unlink()
                            shutil.move(str(cand_f), str(dst_f))
                        retired_scripts_cnt += 1
                    except Exception:
                        pass
        tools_dir_cand = APP_DIR / "Tools"
        if tools_dir_cand.exists() and tools_dir_cand.is_dir():
            try:
                if not any(tools_dir_cand.iterdir()):
                    tools_dir_cand.rmdir()
            except Exception:
                pass
    if retired_scripts_cnt > 0:
        append_job_log(
            f"🧹 Retired {retired_scripts_cnt} obsolete one-time script(s) -> {retired_dst_dir}",
            lane=sys_slot,
            run_log_file=log_file,
        )

    summary = f"System maintenance complete: {archived_log_dirs} log dir(s), {archived_pkgs} update(s), {archived_snaps} snapshot(s) archived; {cleaned_orphans} orphan(s) cleared."
    append_job_log(f"✅ {summary}", lane=sys_slot, run_log_file=log_file)
    _safe_log_master_event(
        "MAINTENANCE",
        summary,
        extra={
            "archived_log_dirs": archived_log_dirs,
            "archived_reports": archived_reports,
            "archived_packages": archived_pkgs,
            "archived_snapshots": archived_snaps,
            "cleaned_orphans": cleaned_orphans,
            "lane": sys_slot,
        },
    )
    write_job_state("COMPLETED", "system_startup", "System Maintenance & Housekeeping", current=3, total=3, current_item=summary, start_epoch=start_ep, pid=0, lane=sys_slot)
    return {
        "archived_log_dirs": archived_log_dirs,
        "archived_reports": archived_reports,
        "archived_packages": archived_pkgs,
        "archived_snapshots": archived_snaps,
        "cleaned_payloads": cleaned_payloads,
        "cleaned_orphans": cleaned_orphans,
        "log_file": str(log_file),
        "message": summary,
    }


def _is_pid_running(pid: int) -> bool:
    """
    Zero-subprocess Win32 native PID liveness check (`OpenProcess` + `GetExitCodeProcess`).
    Completes in <0.05ms and never times out or throws PermissionError under heavy CPU load.
    """
    try:
        pid_i = int(pid or 0)
        if pid_i <= 0:
            return False
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_i)
            if not handle:
                err = ctypes.GetLastError()
                # ERROR_ACCESS_DENIED (5) means process exists under elevated/protected token
                return err == 5
            try:
                exit_code = ctypes.c_ulong()
                if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(handle)
        os.kill(pid_i, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _atomic_write_json_file(target_path: Path, data: dict):
    """Writes JSON atomically via unique PID+thread `.tmp` + retry `os.replace()` so UI pollers never read a torn 0-byte file."""
    try:
        atomic_write_text(target_path, json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_active_job_state(lane: Optional[str] = None) -> dict:
    """Transient-lock-resilient job state reader with 20s startup grace window (prevents phantom Idle flickers)."""
    ensure_directories()
    raw_lane = str(lane or "slot_1").strip()
    base_lane = base_lane_from_slot(raw_lane)
    clean_lane = raw_lane if raw_lane.startswith(base_lane + "__p") else base_lane
    sf = get_lane_state_file(clean_lane)
    if not sf.exists():
        return _default_idle_state(clean_lane)

    state = None
    for attempt in range(3):
        try:
            raw = sf.read_text(encoding="utf-8-sig")
            if raw.strip():
                state = json.loads(raw)
                break
        except Exception:
            time.sleep(0.025 * (attempt + 1))

    if not isinstance(state, dict):
        return _default_idle_state(clean_lane)

    if state.get("status") in ACTIVE_JOB_STATUSES:
        now_t = time.time()
        s_ep = float(state.get("start_epoch", now_t))
        upd_ep = float(state.get("updated_epoch", s_ep))
        pid_val = int(state.get("pid", 0))
        in_startup_grace = (now_t - s_ep) < 20.0
        recently_beat = (now_t - upd_ep) < 18.0
        if pid_val > 0 and not _is_pid_running(pid_val) and not in_startup_grace and not recently_beat:
            state["status"] = "INTERRUPTED"
            state["pid"] = 0
            state["current_item"] = "Worker exited unexpectedly."
            _atomic_write_json_file(sf, state)
            try:
                get_lane_pause_file(clean_lane).unlink(missing_ok=True)
            except Exception:
                pass
        else:
            pause_info = _read_lane_pause_flag(clean_lane)
            if pause_info is not None:
                p_reason = str(pause_info.get("reason") or state.get("pause_reason") or "Paused by user — click Resume to continue").strip()
                state["status"] = "PAUSED"
                state["pause_reason"] = p_reason
                if not state.get("current_item"):
                    state["current_item"] = p_reason[:180]
                if not state.get("paused_at_epoch") and pause_info.get("paused_at_epoch"):
                    state["paused_at_epoch"] = float(pause_info["paused_at_epoch"])
            tot_paused = max(0.0, float(state.get("total_paused_seconds") or 0.0))
            state["total_paused_seconds"] = round(tot_paused, 3)
            if state.get("status") == "PAUSED":
                p_ep = state.get("paused_at_epoch")
                if p_ep is None or float(p_ep or 0.0) <= 0.0:
                    p_ep = float(state.get("updated_epoch") or now_t)
                    state["paused_at_epoch"] = p_ep
                else:
                    p_ep = float(p_ep)
                active_el = compute_active_elapsed_seconds(
                    "PAUSED",
                    s_ep,
                    now_epoch=now_t,
                    paused_at_epoch=p_ep,
                    total_paused_seconds=tot_paused,
                    fallback_elapsed=float(state.get("active_elapsed_seconds") or state.get("elapsed_seconds") or 0.0),
                )
                state["active_elapsed_seconds"] = active_el
                state["elapsed_seconds"] = active_el
                if state.get("sub_start_epoch"):
                    sub_tot_p = max(0.0, float(state.get("sub_total_paused_seconds") or 0.0))
                    state["sub_elapsed_seconds"] = compute_active_elapsed_seconds(
                        "PAUSED",
                        state["sub_start_epoch"],
                        now_epoch=now_t,
                        paused_at_epoch=p_ep,
                        total_paused_seconds=sub_tot_p,
                        fallback_elapsed=float(state.get("sub_elapsed_seconds") or 0.0),
                    )
            else:
                state["paused_at_epoch"] = None
                active_el = compute_active_elapsed_seconds(
                    "RUNNING",
                    s_ep,
                    now_epoch=now_t,
                    paused_at_epoch=None,
                    total_paused_seconds=tot_paused,
                )
                state["active_elapsed_seconds"] = active_el
                state["elapsed_seconds"] = active_el
                if state.get("sub_start_epoch"):
                    sub_tot_p = max(0.0, float(state.get("sub_total_paused_seconds") or 0.0))
                    state["sub_elapsed_seconds"] = compute_active_elapsed_seconds(
                        "RUNNING",
                        state["sub_start_epoch"],
                        now_epoch=now_t,
                        paused_at_epoch=None,
                        total_paused_seconds=sub_tot_p,
                    )
    else:
        state.setdefault("paused_at_epoch", None)
        state["total_paused_seconds"] = round(max(0.0, float(state.get("total_paused_seconds") or 0.0)), 3)
        state["active_elapsed_seconds"] = round(
            max(0.0, float(state.get("active_elapsed_seconds") if state.get("active_elapsed_seconds") is not None else state.get("elapsed_seconds", 0.0))),
            1,
        )
    return state


def write_job_state(*args, **kwargs):
    """Thread-safe atomic job state writer preventing heartbeat races."""
    with _JOB_STATE_THREAD_LOCK:
        return _write_job_state_unlocked(*args, **kwargs)


def _write_job_state_unlocked(
    status: str,
    job_type: str,
    title: str,
    current: int = 0,
    total: int = 1,
    current_item: str = "",
    start_epoch: Optional[float] = None,
    pid: int = 0,
    error_msg: str = "",
    lane: str = "slot_1",
    sub_current: int = 0,
    sub_total: int = 0,
    sub_label: str = "",
    sub_start_epoch: Optional[float] = None,
    active_set_name: str = "",
    set_index: int = 0,
    total_sets: int = 0,
    completed_subsets: int = 0,
    total_subsets: int = 0,
    completed_cards: int = 0,
    total_cards: int = 0,
    cards_per_sec: float = 0.0,
    eta_override: Optional[float] = None,
    sub_eta_override: Optional[float] = None,
    percent_override: Optional[float] = None,
    pause_reason: str = "",
    paused_at_epoch: Optional[float] = None,
    total_paused_seconds: Optional[float] = None,
    sub_total_paused_seconds: Optional[float] = None,
    extra_fields: Optional[dict] = None,
):
    """Atomic job state writer preventing half-written JSON reads by the live UI poller."""
    ensure_directories()
    pause_info = {}
    if status == "RUNNING" and is_lane_paused(lane):
        pause_info = _read_lane_pause_flag(lane) or {}
        status = "PAUSED"
        pause_reason = str(pause_reason or pause_info.get("reason") or "Paused by user — click Resume to continue").strip()
    elif status == "PAUSED":
        pause_info = _read_lane_pause_flag(lane) or {}
    now_ep = time.time()

    prev_obj: dict = {}
    try:
        sf_prev = get_lane_state_file(lane)
        if sf_prev.exists():
            loaded_prev = json.loads(sf_prev.read_text(encoding="utf-8-sig"))
            if isinstance(loaded_prev, dict):
                prev_obj = loaded_prev
    except Exception:
        prev_obj = {}

    if start_epoch is not None and float(start_epoch) > 0:
        s_ep = float(start_epoch)
    elif prev_obj.get("status") in ("RUNNING", "PAUSED") and float(prev_obj.get("start_epoch") or 0.0) > 0:
        s_ep = float(prev_obj["start_epoch"])
    else:
        s_ep = now_ep

    same_run = bool(
        prev_obj
        and prev_obj.get("status") in ACTIVE_JOB_STATUSES
        and (
            abs(float(prev_obj.get("start_epoch") or 0.0) - s_ep) < 2.0
            or (int(pid or 0) > 0 and int(prev_obj.get("pid") or 0) == int(pid))
        )
    )
    prev_status = str(prev_obj.get("status") or "") if same_run else ""
    prev_tot_paused = max(0.0, float(prev_obj.get("total_paused_seconds") or 0.0)) if same_run else 0.0
    prev_paused_at = prev_obj.get("paused_at_epoch") if same_run else None
    eff_tot_paused = max(0.0, float(total_paused_seconds)) if total_paused_seconds is not None else prev_tot_paused
    if same_run and total_paused_seconds is not None:
        eff_tot_paused = max(eff_tot_paused, prev_tot_paused)

    same_sub = bool(
        same_run
        and sub_start_epoch
        and prev_obj.get("sub_start_epoch")
        and abs(float(prev_obj.get("sub_start_epoch") or 0.0) - float(sub_start_epoch)) < 1.0
    )
    prev_sub_tot_paused = max(0.0, float(prev_obj.get("sub_total_paused_seconds") or 0.0)) if same_sub else 0.0
    eff_sub_tot_paused = max(0.0, float(sub_total_paused_seconds)) if sub_total_paused_seconds is not None else prev_sub_tot_paused
    if same_sub and sub_total_paused_seconds is not None:
        eff_sub_tot_paused = max(eff_sub_tot_paused, prev_sub_tot_paused)

    eff_paused_at: Optional[float] = None
    if status == "PAUSED":
        if paused_at_epoch is not None and float(paused_at_epoch) > 0.0:
            eff_paused_at = float(paused_at_epoch)
        elif prev_paused_at is not None and float(prev_paused_at or 0.0) > 0.0:
            eff_paused_at = float(prev_paused_at)
        elif pause_info.get("paused_at_epoch"):
            eff_paused_at = float(pause_info["paused_at_epoch"])
        else:
            eff_paused_at = now_ep
    elif status == "RUNNING":
        if prev_status == "PAUSED" and prev_paused_at is not None and float(prev_paused_at or 0.0) > 0.0 and total_paused_seconds is None:
            eff_tot_paused += max(0.0, now_ep - float(prev_paused_at))
            if same_sub and sub_start_epoch and sub_total_paused_seconds is None:
                eff_sub_tot_paused += max(0.0, now_ep - max(float(prev_paused_at), float(sub_start_epoch)))
        eff_paused_at = None
    else:
        if prev_status == "PAUSED" and prev_paused_at is not None and float(prev_paused_at or 0.0) > 0.0:
            eff_paused_at = float(prev_paused_at)
        else:
            eff_paused_at = None

    active_elapsed = compute_active_elapsed_seconds(
        status,
        s_ep,
        now_epoch=now_ep,
        paused_at_epoch=eff_paused_at,
        total_paused_seconds=eff_tot_paused,
    )
    tot = max(1, int(total))
    cur = min(tot, max(0, int(current)))
    if same_run and status in ACTIVE_JOB_STATUSES and str(prev_obj.get("job_type") or "") == str(job_type or ""):
        try:
            prev_tot = max(0, int(prev_obj.get("total") or 0))
            prev_cur = max(0, int(prev_obj.get("current") or 0))
            if tot <= 1 < prev_tot:
                tot = prev_tot
            if tot == prev_tot:
                cur = max(cur, min(tot, prev_cur))
        except Exception:
            pass
    eff_job_id = (
        str(prev_obj.get("job_id") or "").strip()
        if same_run and str(prev_obj.get("job_id") or "").strip()
        else f"{str(lane or 'slot_1').strip()}:{str(job_type or 'task').strip()}:{int(s_ep)}"
    )
    if status == "COMPLETED":
        pct = 100
    elif percent_override is not None:
        pct = min(99, max(0, int(round(float(percent_override)))))
    else:
        pct = min(99, int(round(100.0 * cur / tot)))

    eta_sec = eta_override
    if eta_sec is None and status == "RUNNING" and cur > 0 and tot > cur and active_elapsed > 0.5:
        eta_sec = round((active_elapsed / float(cur)) * float(tot - cur), 1)
    elif eta_sec is None and status == "PAUSED" and same_run:
        eta_sec = prev_obj.get("eta_seconds")

    sub_tot = max(0, int(sub_total))
    sub_cur = min(sub_tot, max(0, int(sub_current))) if sub_tot > 0 else 0
    sub_pct = (100 if status == "COMPLETED" else min(99, int(round(100.0 * sub_cur / sub_tot)))) if sub_tot > 0 else 0
    sub_elapsed_val = (
        compute_active_elapsed_seconds(
            status,
            float(sub_start_epoch),
            now_epoch=now_ep,
            paused_at_epoch=eff_paused_at,
            total_paused_seconds=eff_sub_tot_paused,
        )
        if sub_start_epoch
        else 0.0
    )
    sub_eta_sec = sub_eta_override
    if sub_eta_sec is None and status == "RUNNING" and sub_tot > sub_cur > 0 and sub_start_epoch:
        if sub_elapsed_val > 0.3:
            sub_eta_sec = round((sub_elapsed_val / float(sub_cur)) * float(sub_tot - sub_cur), 1)
    elif sub_eta_sec is None and status == "PAUSED" and same_sub:
        sub_eta_sec = prev_obj.get("sub_eta_seconds")

    scraper_meta = {}
    try:
        if status in ("RUNNING", "PAUSED"):
            scraper_meta = get_live_scraper_monitor_meta() or {}
    except Exception:
        scraper_meta = {}

    prev_cf_needed = False
    prev_cf_ts = 0.0
    prev_cf_alert_id = ""
    prev_cf_reason = ""
    if status in ACTIVE_JOB_STATUSES and prev_obj.get("status") in ACTIVE_JOB_STATUSES and bool(prev_obj.get("cloudflare_captcha_needed", False)):
        prev_cf_needed = True
        prev_cf_ts = float(prev_obj.get("cloudflare_captcha_ts") or 0.0)
        prev_cf_alert_id = str(prev_obj.get("cloudflare_alert_id") or "")
        prev_cf_reason = str(prev_obj.get("cloudflare_captcha_reason") or "")

    if status in ACTIVE_JOB_STATUSES:
        meta_cf_needed = bool(scraper_meta.get("cloudflare_captcha_needed", False))
        if status == "PAUSED" and prev_cf_needed:
            cf_needed = True
            cf_ts = prev_cf_ts or float(scraper_meta.get("cloudflare_captcha_ts") or 0.0)
            cf_alert_id = prev_cf_alert_id or str(scraper_meta.get("cloudflare_alert_id") or "")
            cf_reason = prev_cf_reason or str(scraper_meta.get("cloudflare_captcha_reason") or pause_reason or "")
        elif meta_cf_needed:
            cf_needed = True
            cf_ts = (prev_cf_ts if prev_cf_needed and prev_cf_ts > 0.0 else float(scraper_meta.get("cloudflare_captcha_ts") or 0.0))
            cf_alert_id = (prev_cf_alert_id if prev_cf_needed and prev_cf_alert_id else str(scraper_meta.get("cloudflare_alert_id") or ""))
            cf_reason = str(scraper_meta.get("cloudflare_captcha_reason") or prev_cf_reason or "")
        else:
            cf_needed = False
            cf_ts = 0.0
            cf_alert_id = ""
            cf_reason = ""
    else:
        cf_needed = False
        cf_ts = 0.0
        cf_alert_id = ""
        cf_reason = ""

    state_payload = {
        "job_id": eff_job_id,
        "lane": lane,
        "base_lane": base_lane_from_slot(lane),
        "status": status,
        "job_type": job_type,
        "job_icon": JOB_TYPE_ICON_MAP.get(str(job_type), "⚡"),
        "process_name": title,
        "title": title,
        "current": cur,
        "total": tot,
        "percent": pct,
        "active_set_name": str(active_set_name or "")[:120],
        "set_index": int(set_index or 0),
        "total_sets": int(total_sets or 0),
        "completed_subsets": int(completed_subsets or 0),
        "total_subsets": int(total_subsets or 0),
        "completed_cards": int(completed_cards or 0),
        "total_cards": int(total_cards or 0),
        "cards_per_sec": round(float(cards_per_sec or 0.0), 3),
        "current_item": str(current_item)[:180],
        "start_epoch": s_ep,
        "updated_epoch": now_ep,
        "elapsed_seconds": active_elapsed,
        "active_elapsed_seconds": active_elapsed,
        "paused_at_epoch": eff_paused_at,
        "total_paused_seconds": round(eff_tot_paused, 3),
        "eta_seconds": eta_sec,
        "sub_current": sub_cur,
        "sub_total": sub_tot,
        "sub_percent": sub_pct,
        "sub_name": str(sub_label)[:120],
        "sub_label": str(sub_label)[:120],
        "sub_start_epoch": float(sub_start_epoch) if sub_start_epoch else None,
        "sub_elapsed_seconds": sub_elapsed_val,
        "sub_total_paused_seconds": round(eff_sub_tot_paused, 3),
        "sub_eta_seconds": sub_eta_sec,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "pid": int(pid),
        "error_msg": str(error_msg),
        "pause_reason": str(pause_reason or ""),
        "is_background": False,
        "proxy_profile": str(scraper_meta.get("proxy_profile") or ""),
        "proxy_profile_id": str(scraper_meta.get("proxy_profile_id") or ""),
        "proxy_profile_name": str(scraper_meta.get("proxy_profile_name") or ""),
        "proxy_switch_count": int(scraper_meta.get("proxy_switch_count") or 0),
        "last_proxy_event": str(scraper_meta.get("last_proxy_event") or ""),
        "cloudflare_captcha_needed": cf_needed,
        "cloudflare_captcha_ts": cf_ts,
        "cloudflare_alert_id": cf_alert_id,
        "cloudflare_captcha_reason": cf_reason,
    }
    if same_run and prev_obj.get("target_signature") and "target_signature" not in state_payload:
        state_payload["target_signature"] = str(prev_obj["target_signature"])
    if isinstance(extra_fields, dict) and extra_fields:
        for ek, ev in extra_fields.items():
            if ek == "job_id" and same_run and str(prev_obj.get("job_id") or "").strip():
                continue
            if ek not in state_payload or ek in ("job_id", "target_signature"):
                state_payload[ek] = ev
    _atomic_write_json_file(get_lane_state_file(lane), state_payload)
    _atomic_write_json_file(_resolve_live_active_job_state_file(), state_payload)


def _fmt_vis_pct(rec: dict) -> str:
    try:
        v = float(str(rec.get("Template_Similarity") or "0"))
        return f"{int(round(v * 100.0))}%" if v > 0 else "N/A"
    except Exception:
        return "N/A"


def _call_cli_target_with_supported_kwargs(fn, *args, **kwargs):
    """Calls `fn(*args, **filtered_kwargs)` safely across incremental cross-module signatures."""
    import inspect as _inspect
    try:
        sig = _inspect.signature(fn)
        if any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return fn(*args, **kwargs)
        accepted = set(sig.parameters.keys())
        return fn(*args, **{k: v for k, v in kwargs.items() if k in accepted})
    except (TypeError, ValueError):
        return fn(*args, **kwargs)


def _filter_indexed_catalogs_by_scope(
    template_catalog: dict,
    reviewed_by_card: dict,
    reviewed_parallels: dict,
    scope_rules: list[dict],
) -> tuple[dict, dict, dict]:
    """
    Prunes `template_catalog`, `reviewed_by_card`, and `reviewed_parallels` strictly to
    sets & subsets allowed by `scope_rules` so out-of-scope folders never load DINOv2 vectors.
    """
    if not scope_rules:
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
            if is_set_subset_allowed_by_scope(s_name, sub_name, scope_rules):
                filtered_tc[tc_key] = tc_val
        elif isinstance(tc_key, str):
            if is_set_allowed_by_scope(tc_key, scope_rules):
                if isinstance(tc_val, dict):
                    sub_filtered = {}
                    for k2, v2 in tc_val.items():
                        if isinstance(k2, str) and not k2.isdigit():
                            if is_set_subset_allowed_by_scope(tc_key, k2, scope_rules):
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
            if is_set_allowed_by_scope(str(rc_key[0] or ""), scope_rules):
                filtered_rc[rc_key] = rc_val
        elif isinstance(rc_key, str):
            if is_set_allowed_by_scope(rc_key, scope_rules):
                filtered_rc[rc_key] = rc_val
        else:
            filtered_rc[rc_key] = rc_val

    filtered_rp: dict = {}
    for rp_key, rp_val in (reviewed_parallels or {}).items():
        if isinstance(rp_key, (tuple, list)) and len(rp_key) >= 1:
            s_rp = str(rp_key[0] or "")
            sub_rp = str(rp_key[1]) if len(rp_key) >= 2 and rp_key[1] is not None else None
            if is_set_subset_allowed_by_scope(s_rp, sub_rp, scope_rules):
                filtered_rp[rp_key] = rp_val
        elif isinstance(rp_key, str):
            if is_set_allowed_by_scope(rp_key, scope_rules):
                filtered_rp[rp_key] = rp_val
        else:
            filtered_rp[rp_key] = rp_val

    return filtered_tc, filtered_rc, filtered_rp


def run_grading_valuation_sale_prep_job(
    payload: Optional[dict] = None,
    *,
    log_cb=None,
    progress_cb=None,
    stop_check_cb=None,
) -> dict:
    """
    Post-Inventory Stage-2 Background Job (`job_type == 'grading_valuation_sale_prep'`):
      1. Runs full pre-grading + `_C.jpg` corner inspection sheet generation on committed Inventory SKUs
         (populating `Corners_File` first for Stage-1 Fast ID cards whose `Corners_File` was deferred).
      2. Refreshes Market Valuations strictly from offline/cached comps (`fetch_live_web_comps=False`,
         `refresh_grading_tiers=False` — ZERO live TCDB / web requests).
      3. Recalculates Sales Strategy & multi-grader ROI (`recalculate_sales_strategy_from_cache`).
    """
    from Core.config import build_card_image_filenames
    from Core.sales_engine import recalculate_sales_strategy_from_cache

    pl = dict(payload or {})
    log_fn = log_cb or (lambda _m: None)

    inv_df = load_inventory_df()
    if inv_df is None or inv_df.empty:
        log_fn("⚠️ Inventory is empty — nothing to grade or value.")
        return {"success": True, "graded_count": 0, "valued_count": 0, "updated_strategy_cards": 0}

    req_skus = {str(s).strip() for s in (pl.get("skus") or []) if str(s or "").strip()}
    source_batch = str(pl.get("source_batch") or pl.get("batch_name") or "").strip()
    set_filter = str(pl.get("set_filter") or pl.get("set_name") or "").strip()
    ungraded_only = bool(pl.get("ungraded_only", False))
    regen_corners = bool(pl.get("regenerate_corner_sheets", True))

    mask = pd.Series(True, index=inv_df.index)
    if req_skus and "SKU" in inv_df.columns:
        mask &= inv_df["SKU"].astype(str).str.strip().isin(req_skus)
    else:
        if "Status" in inv_df.columns:
            mask &= inv_df["Status"].astype(str).str.strip().str.lower() != "sold"
        if source_batch and "Source_Batch" in inv_df.columns:
            mask &= inv_df["Source_Batch"].astype(str).str.strip() == source_batch
        if set_filter and "Set" in inv_df.columns:
            mask &= inv_df["Set"].astype(str).str.strip() == set_filter
        if ungraded_only:
            est_psa_blank = (
                inv_df["Est_PSA"].astype(str).str.strip().eq("")
                if "Est_PSA" in inv_df.columns
                else pd.Series(True, index=inv_df.index)
            )
            notes_def = (
                inv_df["Grading_Notes"].astype(str).str.contains("deferred", case=False, na=False)
                if "Grading_Notes" in inv_df.columns
                else pd.Series(False, index=inv_df.columns)
            )
            mask &= est_psa_blank | notes_def

    target_df = inv_df[mask].copy()
    if target_df.empty:
        log_fn("ℹ️ No matching Inventory SKUs required grading/valuation prep.")
        return {"success": True, "graded_count": 0, "valued_count": 0, "updated_strategy_cards": 0}

    # Ensure `Corners_File` is populated on raw Stage-1 cards before `regrade_inventory_cards`
    if regen_corners:
        if "Corners_File" not in target_df.columns:
            target_df["Corners_File"] = ""
        corners_seeded = 0
        for r_idx, row in target_df.iterrows():
            is_graded_row = str(row.get("Is_Graded", "False")).strip().lower() == "true"
            if is_graded_row:
                continue
            cur_c = str(row.get("Corners_File") or "").strip()
            if not cur_c:
                f_fn = str(row.get("Front_File") or "").strip()
                if re.search(r"_F\.(?:png|jpe?g)$", f_fn, flags=re.IGNORECASE):
                    derived_c = re.sub(r"_F\.(?:png|jpe?g)$", "_C.jpg", f_fn, flags=re.IGNORECASE)
                else:
                    _, _, derived_c = build_card_image_filenames(
                        str(row.get("Set") or ""),
                        str(row.get("Subset") or "Base"),
                        str(row.get("Card Number") or "").lstrip("#"),
                        str(row.get("Player") or ""),
                        str(row.get("SKU") or ""),
                        ext=".jpg",
                    )
                target_df.at[r_idx, "Corners_File"] = derived_c
                corners_seeded += 1
        if corners_seeded > 0:
            merge_inventory_updates_by_sku(target_df[["SKU", "Corners_File"]])

    log_fn(
        f"💎 [Stage-2 Post-Inventory Prep] Running full pre-grading + corner sheets across {len(target_df):,} SKU(s)..."
    )
    graded_count = 0

    def _on_prep_grade(c_i: int, t_i: int, rec: dict):
        nonlocal graded_count
        graded_count += 1
        if progress_cb is not None:
            progress_cb(c_i, t_i, rec)
        if stop_check_cb is not None and stop_check_cb():
            raise _CooperativeJobStop("Stopped during grading_valuation_sale_prep")

    regrade_inventory_cards(
        inv_df=target_df,
        regenerate_corner_sheets=regen_corners,
        log_cb=log_fn,
        progress_callback=_on_prep_grade,
    )

    # Step 2: Offline/Cached Market Valuation via Core.valuation_engine (ZERO live web/TCDB/SCP requests)
    inv_after_grade = load_inventory_df()
    log_fn("💰 [Stage-2 Post-Inventory Prep] Applying offline/cached market valuations via valuation_engine (zero live web calls)...")
    prep_skus_list = sorted(req_skus) if req_skus else None
    if not prep_skus_list and source_batch and "Source_Batch" in inv_after_grade.columns:
        prep_skus_list = [
            str(s).strip()
            for s in inv_after_grade.loc[
                inv_after_grade["Source_Batch"].astype(str).str.strip() == source_batch, "SKU"
            ].tolist()
            if str(s).strip()
        ]
    val_wf = execute_valuation_pricing_workflow(
        target="inventory",
        skus=prep_skus_list,
        set_filter=set_filter,
        offline_only=True,
        force_refresh=False,
        log_cb=log_fn,
    )
    valued_count = int(val_wf.get("total_cards") or 0)

    # Step 3: Recalculate Sales Strategy from cache
    log_fn("📈 [Stage-2 Post-Inventory Prep] Recalculating Sales Strategy & multi-grader ROI...")
    strat_res = recalculate_sales_strategy_from_cache(
        save_inventory=True,
        trigger_source="grading_valuation_sale_prep",
    )
    upd_strat = int(strat_res.get("updated_cards", 0) or 0)
    log_fn(
        f"✅ Stage-2 Prep Complete: Graded {graded_count:,} SKU(s), valued {valued_count:,} SKU(s) offline, "
        f"updated Sales Strategy across {upd_strat:,} card(s)."
    )
    return {
        "success": True,
        "graded_count": graded_count,
        "valued_count": valued_count,
        "updated_strategy_cards": upd_strat,
    }


VALUATION_EXTENDED_META_KEYS: tuple[str, ...] = (
    "Rip_Status",
    "Is_Rip_Card",
    "Shipping_Tier",
    "Net_Pocket_Profit",
    "Grading_Net_EV",
    "Grading_ROI_Pct",
    "Cache_TTL_Tier",
    "Comp_Count",
    "Comp_Confidence",
    "Market_Value",
    "Suggested_List_Price",
    "Projected_PSA9",
    "Projected_PSA10",
    "Last_Priced_At",
    "Schema_Version",
    "IVal_USD",
    "Sold_Low_USD",
    "Sold_Median_USD",
    "Sold_High_USD",
    "Sold_Stale_Warning",
    "Active_Floor_USD",
    "Active_Median_USD",
    "Active_High_USD",
    "Tier_A_USD",
    "Tier_B_USD",
    "Tier_C_USD",
    "Liquidity_Tier",
    "STR_Pct",
    "Pop_Dilution_Risk",
    "GYR_Ratio",
    "Fallback_Tier",
)


def get_inventory_valuation_meta_path(cache_system_dir: Optional[Path] = None) -> Path:
    """Resolves the sidecar JSON storing extended v0.29 valuation fields per Inventory SKU."""
    if cache_system_dir is not None:
        return Path(cache_system_dir) / "inventory_valuation_meta.json"
    import Core.config as _cfg

    env_base = os.environ.get("CARDS_BASE_DIR", "").strip()
    cfg_sys = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", BASE_DIR / "Cache" / "System"))
    if env_base:
        env_sys = Path(env_base) / "Cache" / "System"
        if str(cfg_sys).lower().startswith(r"c:\tabulas card hub") and not str(env_sys).lower().startswith(r"c:\tabulas card hub"):
            return env_sys / "inventory_valuation_meta.json"
    return cfg_sys / "inventory_valuation_meta.json"


def load_inventory_valuation_meta(meta_path: Optional[Path] = None) -> dict[str, dict]:
    target = Path(meta_path) if meta_path is not None else get_inventory_valuation_meta_path()
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return {str(k).strip(): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


_PRESERVED_NON_EMPTY_META_KEYS: frozenset[str] = frozenset({
    "Shipping_Tier",
    "Cache_TTL_Tier",
    "applied_tier",
    "applied_tier_price",
    "manual_tier_override",
})


def upsert_inventory_valuation_meta(updates_by_sku: dict[str, dict], meta_path: Optional[Path] = None) -> None:
    if not updates_by_sku:
        return
    target = Path(meta_path) if meta_path is not None else get_inventory_valuation_meta_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_p = target.with_suffix(".json.lock")
    with interprocess_file_lock(lock_p):
        cur = load_inventory_valuation_meta(target)
        for sku_k, meta_v in updates_by_sku.items():
            sk = str(sku_k or "").strip()
            if not sk or not isinstance(meta_v, dict):
                continue
            merged = dict(cur.get(sk) or {})
            for k, v in meta_v.items():
                if v is None:
                    continue
                if k in _PRESERVED_NON_EMPTY_META_KEYS and str(v).strip() == "" and str(merged.get(k) or "").strip():
                    continue
                merged[k] = v
            cur[sk] = merged
        atomic_write_text(target, json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")


def _pick_first_present(mapping: dict, keys: tuple[str, ...], default=None):
    for k in keys:
        if k in mapping and mapping[k] not in (None, ""):
            return mapping[k]
    return default


def _safe_pos_float(val, allow_zero: bool = False) -> Optional[float]:
    if val in (None, ""):
        return None
    try:
        s = str(val).strip().replace("$", "").replace(",", "").replace("%", "")
        if not s:
            return None
        f = float(s)
        if f > 0 or (allow_zero and f == 0.0):
            return round(f, 2)
    except Exception:
        pass
    return None


def _safe_signed_float(val) -> Optional[float]:
    if val in (None, ""):
        return None
    try:
        s = str(val).strip().replace("$", "").replace(",", "").replace("%", "")
        if not s:
            return None
        return round(float(s), 2)
    except Exception:
        return None


def apply_rip_status_to_card_dict(card: dict, rip_status: str) -> dict:
    """Normalizes Rip_Status ('Unripped' | 'Ripped') onto a card dict and its Attributes token list."""
    clean_rip = "Ripped" if str(rip_status or "").strip().lower() == "ripped" else "Unripped"
    out = dict(card)
    out["Rip_Status"] = clean_rip
    out["rip_status"] = clean_rip
    attrs_raw = str(out.get("Attributes") or "").strip()
    tokens = [t.strip() for t in re.split(r"[,;|]+", attrs_raw) if t.strip()]
    filtered = [t for t in tokens if t.lower() not in ("ripped", "unripped")]
    filtered.append(clean_rip)
    out["Attributes"] = ", ".join(filtered)
    return out


def _build_valuation_dedup_key(card: dict, *, is_batch: bool = False) -> str:
    rip_st = str(card.get("Rip_Status") or card.get("rip_status") or "").strip().lower()
    if not rip_st:
        attrs_l = str(card.get("Attributes") or "").lower()
        if "ripped" in attrs_l and "unripped" not in attrs_l:
            rip_st = "ripped"
        elif "unripped" in attrs_l:
            rip_st = "unripped"
    is_grd = str(card.get("Is_Graded") or "").strip().lower() in ("true", "1", "yes")
    grd_co = str(card.get("Grading_Company") or "").strip().upper() if is_grd else ""
    grd_val = str(card.get("Graded_Grade") or "").strip() if is_grd else ""
    if is_batch:
        st_id = str(card.get("Stack_ID") or "").strip()
        if st_id and not is_grd:
            return f"stack::{st_id}::{rip_st}"
    set_n = str(card.get("Set") or "").strip().lower()
    sub_n = str(card.get("Subset_Parallel") if "Subset_Parallel" in card else (card.get("Subset") or "Base")).strip().lower() or "base"
    cnum_n = str(card.get("Card_Number") if "Card_Number" in card else (card.get("Card Number") or "")).strip().lstrip("#").lower()
    plr_n = str(card.get("Player") or "").strip().lower()
    pr_n = str(card.get("Print_Run") if "Print_Run" in card else (card.get("Print Run") or "")).strip().lower()
    return f"card::{set_n}||{sub_n}||{cnum_n}||{plr_n}||{pr_n}||{rip_st}||{grd_co}||{grd_val}"


def normalize_priced_card_fields(card_row: dict, priced_res: dict) -> tuple[dict[str, str], dict[str, object]]:
    """
    Maps a `Core.valuation_engine` or `Core.ai_comp_analyst` result dict into:
      1. Backward-compatible CSV/Manifest string columns (`Raw_Price`, `Rec_Sale_Price`, `Min_Sale_Price`, `Valuation_Source`, etc.)
      2. Extended v0.29 metadata dict (`Rip_Status`, `Shipping_Tier`, `Net_Pocket_Profit`, `Grading_Net_EV`, `Grading_ROI_Pct`, `Cache_TTL_Tier`, `Comp_Count`, `Comp_Confidence`, etc.)
    """
    pr = dict(priced_res or {})
    grading_sub = pr.get("grading") or pr.get("grading_ev") or {}
    if not isinstance(grading_sub, dict):
        grading_sub = {}
    shipping_sub = pr.get("shipping") or pr.get("shipping_info") or {}
    if not isinstance(shipping_sub, dict):
        shipping_sub = {}
    profit_sub = pr.get("profit") or pr.get("bundle_and_profit") or {}
    if not isinstance(profit_sub, dict):
        profit_sub = {}

    mkt_val = _safe_pos_float(
        _pick_first_present(pr, ("Market_Value", "market_value", "Raw_Price", "raw_price", "raw_value", "fair_market_value"))
    )
    ask_val = _safe_pos_float(
        _pick_first_present(pr, ("Suggested_List_Price", "suggested_list_price", "Rec_Sale_Price", "rec_sale_price", "suggested_ask", "list_price"))
    )
    if ask_val is None and mkt_val is not None:
        ask_val = mkt_val
    min_val = _safe_pos_float(
        _pick_first_present(pr, ("Min_Sale_Price", "min_sale_price", "floor_price", "intrinsic_floor", "listing_floor"))
    )
    psa9_val = _safe_pos_float(
        _pick_first_present(pr, ("Projected_PSA9", "projected_psa9", "PSA_9_Price", "psa_9_price", "psa9_price"))
        or _pick_first_present(grading_sub, ("Projected_PSA9", "projected_psa9", "psa9_price", "psa_9_price"))
    )
    psa10_val = _safe_pos_float(
        _pick_first_present(pr, ("Projected_PSA10", "projected_psa10", "PSA_10_Price", "psa_10_price", "psa10_price"))
        or _pick_first_present(grading_sub, ("Projected_PSA10", "projected_psa10", "psa10_price", "psa_10_price"))
    )
    bgs95_val = _safe_pos_float(
        _pick_first_present(pr, ("BGS_9_5_Price", "bgs_9_5_price", "Projected_BGS95", "projected_bgs95"))
        or _pick_first_present(grading_sub, ("BGS_9_5_Price", "bgs_9_5_price", "bgs95_price"))
    )

    # Per-SKU grading recalculation if this copy's Est_PSA differs from the stack representative
    rep_est = str(pr.get("_rep_est_psa") or "").strip()
    row_est = str(card_row.get("Est_PSA") or card_row.get("Est_Grade") or "").strip()
    if rep_est and row_est and rep_est != row_est and mkt_val is not None and (psa9_val is not None or psa10_val is not None):
        try:
            import inspect as _insp
            from Core.pricing_policy import calculate_grading_ev_and_roi

            sig = _insp.signature(calculate_grading_ev_and_roi)
            kw_ev: dict[str, object] = {}
            for pname in sig.parameters:
                pl = pname.lower()
                if pl in ("raw_price", "raw_value", "market_value"):
                    kw_ev[pname] = mkt_val
                elif pl in ("psa9_price", "psa_9_price", "projected_psa9"):
                    kw_ev[pname] = psa9_val or 0.0
                elif pl in ("psa10_price", "psa_10_price", "projected_psa10"):
                    kw_ev[pname] = psa10_val or 0.0
                elif pl in ("est_psa", "est_grade", "estimated_grade"):
                    kw_ev[pname] = row_est
                elif pl == "card":
                    kw_ev[pname] = card_row
            re_ev = calculate_grading_ev_and_roi(**kw_ev)
            if isinstance(re_ev, dict):
                grading_sub = {**grading_sub, **re_ev}
        except Exception:
            pass

    ev_psa = _safe_signed_float(
        _pick_first_present(grading_sub, ("EV_PSA", "ev_psa", "expected_value", "gross_ev", "net_ev", "Grading_Net_EV", "grading_net_ev"))
        or _pick_first_present(pr, ("EV_PSA", "ev_psa", "Grading_Net_EV", "grading_net_ev"))
    )
    ev_bgs = _safe_signed_float(
        _pick_first_present(grading_sub, ("EV_BGS", "ev_bgs"))
        or _pick_first_present(pr, ("EV_BGS", "ev_bgs"))
    )
    grading_net_ev = _safe_signed_float(
        _pick_first_present(grading_sub, ("Grading_Net_EV", "grading_net_ev", "net_ev", "ev_psa"))
        or _pick_first_present(pr, ("Grading_Net_EV", "grading_net_ev", "EV_PSA", "ev_psa"))
    )
    max_net_gain = _safe_signed_float(
        _pick_first_present(grading_sub, ("Max_Net_Gain", "max_net_gain", "Grading_Net_Gain", "grading_net_gain", "psa_net_gain"))
        or _pick_first_present(pr, ("Max_Net_Gain", "max_net_gain", "Grading_Net_Gain", "grading_net_gain"))
    )
    if max_net_gain is None and grading_net_ev is not None and mkt_val is not None:
        max_net_gain = round(grading_net_ev - mkt_val, 2)
    grading_roi_pct = _safe_signed_float(
        _pick_first_present(grading_sub, ("Grading_ROI_Pct", "grading_roi_pct", "roi_pct", "roi"))
        or _pick_first_present(pr, ("Grading_ROI_Pct", "grading_roi_pct", "roi_pct"))
    )
    best_grader = str(
        _pick_first_present(grading_sub, ("Best_Grader", "best_grader", "grader"))
        or _pick_first_present(pr, ("Best_Grader", "best_grader"))
        or ("PSA" if (psa10_val or psa9_val or ev_psa is not None) else "")
    ).strip()
    rec_action = str(
        _pick_first_present(grading_sub, ("Recommended_Action", "recommended_action", "action", "decision"))
        or _pick_first_present(pr, ("Recommended_Action", "recommended_action", "action"))
        or ""
    ).strip()

    comp_source = str(
        _pick_first_present(pr, ("Comp_Source", "comp_source", "Valuation_Source", "valuation_source", "source"))
        or ("Uncomped" if mkt_val is None else "Estimated Model")
    ).strip()

    est_psa_num = _safe_pos_float(row_est)
    est_graded_psa = _safe_pos_float(
        _pick_first_present(pr, ("Est_Graded_PSA", "est_graded_psa"))
        or _pick_first_present(grading_sub, ("Est_Graded_PSA", "est_graded_psa"))
    )
    if est_graded_psa is None:
        if est_psa_num is not None and est_psa_num >= 9.5 and psa10_val is not None:
            est_graded_psa = psa10_val
        elif psa9_val is not None:
            est_graded_psa = psa9_val
        elif psa10_val is not None:
            est_graded_psa = psa10_val

    est_graded_bgs = _safe_pos_float(
        _pick_first_present(pr, ("Est_Graded_BGS", "est_graded_bgs"))
        or _pick_first_present(grading_sub, ("Est_Graded_BGS", "est_graded_bgs"))
    )

    csv_cols: dict[str, str] = {}
    if mkt_val is not None:
        csv_cols["Raw_Price"] = f"{mkt_val:.2f}"
    if ask_val is not None:
        csv_cols["Rec_Sale_Price"] = f"{ask_val:.2f}"
    if min_val is not None:
        csv_cols["Min_Sale_Price"] = f"{min_val:.2f}"
    if comp_source:
        csv_cols["Valuation_Source"] = comp_source
    if psa9_val is not None:
        csv_cols["PSA_9_Price"] = f"{psa9_val:.2f}"
    if psa10_val is not None:
        csv_cols["PSA_10_Price"] = f"{psa10_val:.2f}"
    if bgs95_val is not None:
        csv_cols["BGS_9_5_Price"] = f"{bgs95_val:.2f}"
    if est_graded_psa is not None:
        csv_cols["Est_Graded_PSA"] = f"{est_graded_psa:.2f}"
    if est_graded_bgs is not None:
        csv_cols["Est_Graded_BGS"] = f"{est_graded_bgs:.2f}"
    if ev_psa is not None:
        csv_cols["EV_PSA"] = f"{ev_psa:.2f}"
    if ev_bgs is not None:
        csv_cols["EV_BGS"] = f"{ev_bgs:.2f}"
    if best_grader:
        csv_cols["Best_Grader"] = best_grader
    if max_net_gain is not None:
        csv_cols["Max_Net_Gain"] = f"{max_net_gain:.2f}"
    if rec_action:
        csv_cols["Recommended_Action"] = rec_action

    rip_status = str(
        _pick_first_present(pr, ("Rip_Status", "rip_status"))
        or _pick_first_present(card_row, ("Rip_Status", "rip_status"))
        or ""
    ).strip()
    is_rip = bool(
        pr.get("Is_Rip_Card")
        or pr.get("is_rip_card")
        or card_row.get("Is_Rip_Card")
        or rip_status.lower() in ("ripped", "unripped")
    )
    v2_sub = pr.get("v2_valuation") if isinstance(pr.get("v2_valuation"), dict) else {}
    v2_cs = v2_sub.get("completed_sales_range") if isinstance(v2_sub.get("completed_sales_range"), dict) else {}
    v2_cl = v2_sub.get("current_listings_range") if isinstance(v2_sub.get("current_listings_range"), dict) else {}
    v2_rec = v2_sub.get("recommended_list_prices") if isinstance(v2_sub.get("recommended_list_prices"), dict) else {}
    fees_sub = pr.get("fees") if isinstance(pr.get("fees"), dict) else (
        v2_sub.get("fees") if isinstance(v2_sub.get("fees"), dict) else {}
    )

    shipping_tier = str(
        _pick_first_present(pr, ("Shipping_Tier", "shipping_tier"))
        or _pick_first_present(shipping_sub, ("Shipping_Tier", "shipping_tier", "tier", "method", "label"))
        or _pick_first_present(fees_sub, ("Shipping_Tier", "shipping_tier"))
        or _pick_first_present(card_row, ("Shipping_Tier", "shipping_tier"))
        or ""
    ).strip()
    if not shipping_tier and (ask_val is not None or mkt_val is not None):
        try:
            from Core.pricing_policy import calculate_shipping_tier

            shipping_tier = str(
                calculate_shipping_tier(float(ask_val or mkt_val or 0.0), card=card_row).get("shipping_tier") or ""
            ).strip()
        except Exception:
            pass

    net_profit = _safe_signed_float(
        _pick_first_present(pr, ("Net_Pocket_Profit", "net_pocket_profit"))
        or _pick_first_present(profit_sub, ("Net_Pocket_Profit", "net_pocket_profit", "net_profit", "pocket_profit"))
        or _pick_first_present(fees_sub, ("net_pocket_profit_tier_b", "net_pocket_profit"))
    )
    cache_ttl_tier = str(
        _pick_first_present(pr, ("Cache_TTL_Tier", "cache_ttl_tier", "ttl_tier"))
        or _pick_first_present(card_row, ("Cache_TTL_Tier", "cache_ttl_tier"))
        or ""
    ).strip()
    if not cache_ttl_tier:
        try:
            from Core.valuation_engine import classify_cache_ttl_tier

            cache_ttl_tier = str(
                classify_cache_ttl_tier(card_row, market_value=float(mkt_val or 0.0))[0] or ""
            ).strip()
        except Exception:
            pass

    comp_count_raw = _pick_first_present(pr, ("Comp_Count", "comp_count"))
    if comp_count_raw is None:
        acc_list = pr.get("accepted_comps") or pr.get("comps_used") or pr.get("sold_comps") or []
        comp_count_raw = len(acc_list) if isinstance(acc_list, list) else 0
    try:
        comp_count = int(float(str(comp_count_raw or 0)))
    except Exception:
        comp_count = 0
    comp_conf = str(
        _pick_first_present(pr, ("Comp_Confidence", "comp_confidence", "confidence"))
        or ("High" if comp_count >= 5 else ("Medium" if comp_count >= 2 else "Low"))
    ).strip()
    from datetime import timezone as _tz

    now_iso = datetime.now(_tz.utc).isoformat(timespec="seconds")
    raw_priced_at = str(_pick_first_present(pr, ("Last_Priced_At", "priced_at", "cached_at", "updated_at")) or "").strip()
    if raw_priced_at:
        try:
            dt_pa = datetime.fromisoformat(raw_priced_at.replace("Z", "+00:00"))
            if dt_pa.tzinfo is None:
                dt_pa = dt_pa.replace(tzinfo=_tz.utc)
            else:
                dt_pa = dt_pa.astimezone(_tz.utc)
            last_priced_iso = dt_pa.isoformat(timespec="seconds")
        except Exception:
            last_priced_iso = now_iso
    else:
        last_priced_iso = now_iso

    ext_meta: dict[str, object] = {
        "Rip_Status": rip_status,
        "Is_Rip_Card": is_rip,
        "Shipping_Tier": shipping_tier,
        "Net_Pocket_Profit": net_profit,
        "Grading_Net_EV": grading_net_ev,
        "Grading_ROI_Pct": grading_roi_pct,
        "Cache_TTL_Tier": cache_ttl_tier,
        "Comp_Count": comp_count,
        "Comp_Confidence": comp_conf,
        "Market_Value": mkt_val,
        "Suggested_List_Price": ask_val,
        "Projected_PSA9": psa9_val,
        "Projected_PSA10": psa10_val,
        "Last_Priced_At": last_priced_iso,
        "Schema_Version": int(pr.get("schema_version") or v2_sub.get("schema_version") or 2),
        "IVal_USD": _safe_pos_float(_pick_first_present(pr, ("ival_usd", "IVal_USD")) or v2_sub.get("ival_usd")),
        "Sold_Low_USD": _safe_pos_float(_pick_first_present(pr, ("sold_low_usd", "Sold_Low_USD")) or v2_cs.get("low_usd")),
        "Sold_Median_USD": _safe_pos_float(_pick_first_present(pr, ("sold_median_usd", "Sold_Median_USD")) or v2_cs.get("median_usd")),
        "Sold_High_USD": _safe_pos_float(_pick_first_present(pr, ("sold_high_usd", "Sold_High_USD")) or v2_cs.get("high_usd")),
        "Sold_Stale_Warning": bool(pr.get("sold_stale_warning") if pr.get("sold_stale_warning") is not None else v2_cs.get("stale_warning", False)),
        "Active_Floor_USD": _safe_pos_float(_pick_first_present(pr, ("active_floor_usd", "Active_Floor_USD")) or v2_cl.get("lowest_bin_usd")),
        "Active_Median_USD": _safe_pos_float(_pick_first_present(pr, ("active_median_usd", "Active_Median_USD")) or v2_cl.get("active_median_usd")),
        "Active_High_USD": _safe_pos_float(_pick_first_present(pr, ("active_high_usd", "Active_High_USD")) or v2_cl.get("active_high_usd")),
        "Tier_A_USD": _safe_pos_float(_pick_first_present(pr, ("tier_a_usd", "Tier_A_USD")) or v2_rec.get("quick_liquidation_usd")),
        "Tier_B_USD": _safe_pos_float(_pick_first_present(pr, ("tier_b_usd", "Tier_B_USD")) or v2_rec.get("market_clearing_bin_obo_usd")),
        "Tier_C_USD": _safe_pos_float(_pick_first_present(pr, ("tier_c_usd", "Tier_C_USD")) or v2_rec.get("patient_breakout_ask_usd")),
        "Liquidity_Tier": str(_pick_first_present(pr, ("liquidity_tier", "Liquidity_Tier")) or v2_sub.get("liquidity_tier") or "").strip(),
        "STR_Pct": _safe_pos_float(_pick_first_present(pr, ("str_pct", "STR_Pct")) if _pick_first_present(pr, ("str_pct", "STR_Pct")) is not None else v2_sub.get("str_pct"), allow_zero=True),
        "Pop_Dilution_Risk": str(_pick_first_present(pr, ("pop_dilution_risk", "Pop_Dilution_Risk")) or v2_sub.get("pop_dilution_risk") or "").strip(),
        "GYR_Ratio": _safe_pos_float(_pick_first_present(pr, ("gyr_ratio", "GYR_Ratio")) if _pick_first_present(pr, ("gyr_ratio", "GYR_Ratio")) is not None else v2_sub.get("gyr_ratio"), allow_zero=True),
        "Fallback_Tier": str(_pick_first_present(pr, ("fallback_tier", "Fallback_Tier")) or v2_sub.get("fallback_tier") or "").strip(),
    }
    if rip_status:
        patched_c = apply_rip_status_to_card_dict(card_row, rip_status)
        csv_cols["Attributes"] = str(patched_c.get("Attributes") or "")

    return csv_cols, ext_meta


def _extract_batch_priced_items(batch_out: object, expected_len: int) -> tuple[list[dict], dict]:
    if isinstance(batch_out, list):
        return [dict(x) if isinstance(x, dict) else {} for x in batch_out], {}
    if isinstance(batch_out, dict):
        items = batch_out.get("results")
        if not isinstance(items, list):
            items = batch_out.get("cards")
        if not isinstance(items, list):
            items = batch_out.get("items")
        summary = dict(batch_out.get("summary") or {k: v for k, v in batch_out.items() if k not in ("results", "cards", "items")})
        if isinstance(items, list):
            return [dict(x) if isinstance(x, dict) else {} for x in items], summary
        if expected_len == 1:
            return [dict(batch_out)], summary
    return [{} for _ in range(expected_len)], {}


def execute_valuation_pricing_workflow(
    *,
    target: str = "inventory",
    batch_name: str = "",
    batches_dir: Optional[Path] = None,
    inventory_file: Optional[Path] = None,
    meta_sidecar_path: Optional[Path] = None,
    skus: Optional[list[str]] = None,
    cards: Optional[list[dict]] = None,
    unvalued_only: bool = False,
    set_filter: str = "",
    force_refresh: bool = False,
    offline_only: bool = False,
    rip_status: Optional[str] = None,
    apply_to_stack: bool = True,
    persist: bool = True,
    transport=None,
    db_path: Optional[Path] = None,
    allow_neon_escalation: bool = False,
    manual_deep_ai: bool = False,
    enable_auction_houses: bool = False,
    enable_thesaurus: bool = True,
    mode: str = "",
    include_all_inventory: bool = False,
    bypass_ttl_cache: bool = False,
    needs_revalue_only: bool = False,
    comc_fast_path: Optional[bool] = None,
    progress_cb=None,
    log_cb=None,
) -> dict:
    """
    Unified stack-deduplicated pricing workflow backed by `Core.valuation_engine`.
    Persists standard columns to `Batch_Inventory_Manifest.csv` or `Inventory.csv` AND
    extended v0.29 fields to `batch_items_metadata.json` or `inventory_valuation_meta.json`.
    """
    from Core.valuation_engine import (
        _read_fresh_stack_cache,
        build_stack_cache_key,
        price_card_batch,
        price_single_card,
    )

    mode_norm = str(mode or "").strip().lower()
    if mode_norm == "revalue_all":
        force_refresh = True
        unvalued_only = False
        include_all_inventory = True
        bypass_ttl_cache = True
        if comc_fast_path is None:
            comc_fast_path = False
    elif mode_norm in ("stale_or_needs_revalue", "needs_revalue"):
        needs_revalue_only = True
        unvalued_only = False
    if bypass_ttl_cache:
        force_refresh = True
    eff_comc_fast = True if comc_fast_path is None else bool(comc_fast_path)

    req_skus = {str(s).strip() for s in (skus or []) if str(s or "").strip()}
    eff_batches_dir = Path(batches_dir) if batches_dir is not None else BATCHES_DIR

    # 1. Ad-hoc card dict(s) mode when caller passed `cards` explicitly without batch/inventory persistence
    if cards is not None and not batch_name and (not persist or not req_skus):
        in_cards = [dict(c) for c in cards if isinstance(c, dict)]
        if rip_status:
            in_cards = [apply_rip_status_to_card_dict(c, rip_status) for c in in_cards]
        if not in_cards:
            return {"ok": True, "success": True, "results": [], "updated_skus": [], "deduped_queries": 0, "total_cards": 0, "summary": {}}
        if len(in_cards) == 1:
            one_res = price_single_card(
                in_cards[0],
                force_refresh=force_refresh,
                offline_only=offline_only,
                transport=transport,
                db_path=db_path,
                enable_auction_houses=enable_auction_houses,
                enable_thesaurus=enable_thesaurus,
                enable_ai_escalation=bool(allow_neon_escalation or manual_deep_ai),
                ai_model_id="gemini-4-neon" if allow_neon_escalation else "gemini-4-hydrogen",
            )
            priced_list, summary_d = [dict(one_res or {})], {"unique_stacks": 1, "network_lookups": 0 if (one_res or {}).get("cache_hit") else 1}
        else:
            b_res = price_card_batch(
                in_cards,
                force_refresh=force_refresh,
                offline_only=offline_only,
                progress_cb=progress_cb,
                transport=transport,
                db_path=db_path,
                enable_auction_houses=enable_auction_houses,
                enable_thesaurus=enable_thesaurus,
                enable_ai_escalation=bool(allow_neon_escalation or manual_deep_ai),
                ai_model_id="gemini-4-neon" if allow_neon_escalation else "gemini-4-hydrogen",
            )
            priced_list, summary_d = _extract_batch_priced_items(b_res, len(in_cards))
        deduped_q = int(summary_d.get("unique_stacks") or len({
            _build_valuation_dedup_key(c, is_batch=bool(c.get("Stack_ID"))) for c in in_cards
        }))
        final_results = []
        for idx_c, c_item in enumerate(in_cards):
            raw_pr = priced_list[idx_c] if idx_c < len(priced_list) else {}
            csv_u, ext_u = normalize_priced_card_fields(c_item, raw_pr)
            final_results.append({**c_item, **raw_pr, **csv_u, **ext_u})
        return {
            "ok": True,
            "success": True,
            "results": final_results,
            "updated_skus": [str(r.get("SKU") or "") for r in final_results if str(r.get("SKU") or "").strip()],
            "deduped_queries": deduped_q,
            "unique_stacks": deduped_q,
            "network_lookups": int(summary_d.get("network_lookups", deduped_q)),
            "total_cards": len(in_cards),
            "summary": summary_d,
        }

    # Auto-detect uncommitted batch if SKUs were supplied without batch_name and aren't in Inventory.csv
    eff_batch_name = str(batch_name or "").strip()
    if not eff_batch_name and target != "batch" and req_skus and eff_batches_dir.is_dir():
        inv_cur = load_inventory_df()
        inv_skus_present = (
            set(inv_cur["SKU"].astype(str).str.strip())
            if (inv_cur is not None and not inv_cur.empty and "SKU" in inv_cur.columns)
            else set()
        )
        if not (req_skus & inv_skus_present):
            for cand_d in eff_batches_dir.iterdir():
                if not cand_d.is_dir() or (cand_d / "_COMMITTED.lock").exists():
                    continue
                cand_man = cand_d / "Batch_Inventory_Manifest.csv"
                if not cand_man.is_file():
                    continue
                try:
                    cdf = pd.read_csv(cand_man, dtype=str, keep_default_na=False)
                    if "SKU" in cdf.columns and (req_skus & set(cdf["SKU"].astype(str).str.strip())):
                        eff_batch_name = cand_d.name
                        break
                except Exception:
                    continue

    # 2. Uncommitted Batch Manifest + batch_items_metadata.json mode
    if eff_batch_name or target == "batch":
        b_dir = eff_batches_dir / eff_batch_name
        man_p = b_dir / "Batch_Inventory_Manifest.csv"
        if not eff_batch_name or not man_p.is_file():
            return {"ok": False, "success": False, "error": f"Batch manifest not found: {eff_batch_name}", "results": [], "updated_skus": [], "deduped_queries": 0, "total_cards": 0}
        df_man = pd.read_csv(man_p, dtype=str, keep_default_na=False)
        meta_p = b_dir / "batch_items_metadata.json"
        items_meta: dict[str, dict] = {}
        if meta_p.is_file():
            try:
                raw_m = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_m, dict):
                    items_meta = {str(k).strip(): dict(v) for k, v in raw_m.items() if isinstance(v, dict)}
            except Exception:
                items_meta = {}

        # Expand req_skus across Stack_ID when apply_to_stack is enabled and rip_status or SKU pricing was requested
        if req_skus and apply_to_stack and "SKU" in df_man.columns and "Stack_ID" in df_man.columns:
            touched_stacks = {
                str(r.get("Stack_ID") or "").strip()
                for _, r in df_man.iterrows()
                if str(r.get("SKU") or "").strip() in req_skus and str(r.get("Stack_ID") or "").strip()
            }
            if touched_stacks:
                for _, r in df_man.iterrows():
                    if str(r.get("Stack_ID") or "").strip() in touched_stacks:
                        sk_s = str(r.get("SKU") or "").strip()
                        if sk_s:
                            req_skus.add(sk_s)

        selected_indices: list[int] = []
        selected_cards: list[dict] = []
        for idx_r, row_s in df_man.iterrows():
            r_dict = row_s.to_dict()
            sk_s = str(r_dict.get("SKU") or "").strip()
            if sk_s and sk_s in items_meta:
                for mk, mv in items_meta[sk_s].items():
                    if mv is not None and mk not in r_dict:
                        r_dict[mk] = mv
                    elif mk in VALUATION_EXTENDED_META_KEYS and mv is not None:
                        r_dict[mk] = mv
            if req_skus and sk_s not in req_skus:
                continue
            if set_filter and str(r_dict.get("Set") or "").strip().lower() != set_filter.strip().lower():
                continue
            if unvalued_only:
                cur_raw = _safe_pos_float(r_dict.get("Raw_Price"))
                if cur_raw is not None:
                    continue
            if rip_status:
                r_dict = apply_rip_status_to_card_dict(r_dict, rip_status)
            selected_indices.append(int(idx_r))
            selected_cards.append(r_dict)

        if not selected_cards:
            return {"ok": True, "success": True, "batch_name": eff_batch_name, "results": [], "updated_skus": [], "deduped_queries": 0, "total_cards": 0, "summary": {}}

        if len(selected_cards) == 1:
            one_res = price_single_card(
                selected_cards[0],
                force_refresh=force_refresh,
                offline_only=offline_only,
                transport=transport,
                db_path=db_path,
                enable_auction_houses=enable_auction_houses,
                enable_thesaurus=enable_thesaurus,
                enable_ai_escalation=bool(allow_neon_escalation or manual_deep_ai),
                ai_model_id="gemini-4-neon" if allow_neon_escalation else "gemini-4-hydrogen",
            )
            priced_list, summary_d = [dict(one_res or {})], {"unique_stacks": 1, "network_lookups": 0 if (one_res or {}).get("cache_hit") else 1}
            if progress_cb:
                progress_cb(1, 1, f"Priced {selected_cards[0].get('Player', '')}")
        else:
            b_res = price_card_batch(
                selected_cards,
                force_refresh=force_refresh,
                offline_only=offline_only,
                progress_cb=progress_cb,
                transport=transport,
                db_path=db_path,
                enable_auction_houses=enable_auction_houses,
                enable_thesaurus=enable_thesaurus,
                enable_ai_escalation=bool(allow_neon_escalation or manual_deep_ai),
                ai_model_id="gemini-4-neon" if allow_neon_escalation else "gemini-4-hydrogen",
            )
            priced_list, summary_d = _extract_batch_priced_items(b_res, len(selected_cards))

        deduped_q = int(summary_d.get("unique_stacks") or 1)
        if log_cb:
            log_cb(f"💵 Priced {len(selected_cards)} card(s) in batch '{eff_batch_name}' ({deduped_q} unique stack/card queries).")
            for c_item, raw_pr in zip(selected_cards, priced_list):
                sk_l = str(c_item.get("SKU") or "-")
                id_l = f"{c_item.get('Set', '')} #{c_item.get('Card_Number', c_item.get('Card Number', ''))} {c_item.get('Player', '')} [{c_item.get('Subset_Parallel', c_item.get('Subset', 'Base'))}]".strip()
                st_l = raw_pr.get("sites_queried") or raw_pr.get("Valuation_Sources") or raw_pr.get("sources") or []
                q_l = raw_pr.get("search_query") or raw_pr.get("query") or ""
                s_n = raw_pr.get("sold_count", raw_pr.get("Sold_Count", 0))
                a_n = raw_pr.get("active_count", raw_pr.get("Active_Count", 0))
                fmv_l = raw_pr.get("Raw_Price") or raw_pr.get("fmv") or raw_pr.get("Market_Value") or "0"
                el_l = raw_pr.get("elapsed_ms", 0)
                log_cb(f"  SKU {sk_l} | {id_l} | sites={st_l} | query={q_l!r} | sold={s_n} active={a_n} | FMV=${fmv_l} ({el_l}ms)")

        updated_skus: list[str] = []
        final_results: list[dict] = []
        csv_updates_by_idx: dict[int, dict[str, str]] = {}
        meta_updates_by_sku: dict[str, dict] = {}

        for idx_c, (r_idx, c_item) in enumerate(zip(selected_indices, selected_cards)):
            raw_pr = priced_list[idx_c] if idx_c < len(priced_list) else {}
            csv_u, ext_u = normalize_priced_card_fields(c_item, raw_pr)
            sk_s = str(c_item.get("SKU") or "").strip()
            csv_updates_by_idx[r_idx] = csv_u
            if sk_s:
                updated_skus.append(sk_s)
                meta_updates_by_sku[sk_s] = ext_u
            final_results.append({**c_item, **raw_pr, **csv_u, **ext_u, "_BatchName": eff_batch_name})

        if persist:
            flush_lock = b_dir / ".manifest_flush.lock"
            with interprocess_file_lock(flush_lock):
                fresh_man = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                sku_to_fidx = {
                    str(r.get("SKU") or "").strip(): i
                    for i, r in fresh_man.iterrows()
                    if str(r.get("SKU") or "").strip()
                }
                for r_idx, c_item in zip(selected_indices, selected_cards):
                    sk_s = str(c_item.get("SKU") or "").strip()
                    f_i = sku_to_fidx.get(sk_s, r_idx if r_idx < len(fresh_man) else None)
                    if f_i is None:
                        continue
                    for col_k, col_v in csv_updates_by_idx.get(r_idx, {}).items():
                        if col_k not in fresh_man.columns:
                            fresh_man[col_k] = ""
                        fresh_man.at[f_i, col_k] = str(col_v)
                atomic_write_text(man_p, fresh_man.to_csv(index=False), encoding="utf-8-sig")

                fresh_meta: dict[str, dict] = {}
                if meta_p.is_file():
                    try:
                        rm2 = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                        if isinstance(rm2, dict):
                            fresh_meta = {str(k).strip(): dict(v) for k, v in rm2.items() if isinstance(v, dict)}
                    except Exception:
                        fresh_meta = {}
                for sk_s, ext_u in meta_updates_by_sku.items():
                    cur_m = dict(fresh_meta.get(sk_s) or {})
                    cur_m.update(ext_u)
                    fresh_meta[sk_s] = cur_m
                atomic_write_text(meta_p, json.dumps(fresh_meta, indent=2, ensure_ascii=False), encoding="utf-8")
            try:
                from Core.valuation_store import record_v2_valuation_history_snapshot

                for fr in final_results:
                    sk_h = str(fr.get("SKU") or "").strip()
                    if sk_h:
                        record_v2_valuation_history_snapshot(sk_h, fr, fr, note="v2 Price Refresh")
            except Exception:
                pass

        return {
            "ok": True,
            "success": True,
            "batch_name": eff_batch_name,
            "results": final_results,
            "updated_skus": updated_skus,
            "deduped_queries": deduped_q,
            "unique_stacks": deduped_q,
            "network_lookups": int(summary_d.get("network_lookups", deduped_q)),
            "total_cards": len(selected_cards),
            "summary": summary_d,
        }

    # 3. Authoritative inventory.sqlite3 (for live inventory) or custom CSV path mode
    from Core.database import get_live_inventory_csv_path

    _live_inv_p = Path(get_live_inventory_csv_path())
    _is_live_inv = inventory_file is None
    if not _is_live_inv:
        try:
            _is_live_inv = Path(inventory_file).resolve() == _live_inv_p.resolve()
        except Exception:
            _is_live_inv = False

    if _is_live_inv:
        inv_df = load_inventory_df()
    elif Path(inventory_file).exists():
        inv_df = pd.read_csv(inventory_file, dtype=str, keep_default_na=False)
    else:
        inv_df = load_inventory_df()

    if inv_df is None or inv_df.empty:
        return {"ok": True, "success": True, "results": [], "updated_skus": [], "deduped_queries": 0, "total_cards": 0, "summary": {}}

    orig_inv_df = inv_df.copy()
    existing_inv_meta = load_inventory_valuation_meta(meta_sidecar_path)

    # Expand across identical stack siblings in Inventory when apply_to_stack is True and specific SKUs were targeted
    if req_skus and apply_to_stack and "SKU" in inv_df.columns:
        seed_keys = set()
        for _, r in inv_df.iterrows():
            sk_s = str(r.get("SKU") or "").strip()
            if sk_s in req_skus:
                rd = r.to_dict()
                if sk_s in existing_inv_meta:
                    rd.update(existing_inv_meta[sk_s])
                seed_keys.add(_build_valuation_dedup_key(rd, is_batch=False))
        if seed_keys:
            for _, r in inv_df.iterrows():
                if str(r.get("Status") or "").strip().lower() == "sold":
                    continue
                sk_s = str(r.get("SKU") or "").strip()
                rd = r.to_dict()
                if sk_s in existing_inv_meta:
                    rd.update(existing_inv_meta[sk_s])
                if _build_valuation_dedup_key(rd, is_batch=False) in seed_keys and sk_s:
                    req_skus.add(sk_s)

    selected_indices = []
    selected_cards = []
    for idx_r, row_s in inv_df.iterrows():
        r_dict = row_s.to_dict()
        sk_s = str(r_dict.get("SKU") or "").strip()
        if str(r_dict.get("Status") or "").strip().lower() == "sold" and sk_s not in req_skus:
            continue
        if sk_s in existing_inv_meta:
            for mk, mv in existing_inv_meta[sk_s].items():
                if mv is not None:
                    r_dict[mk] = mv
        if req_skus and sk_s not in req_skus:
            continue
        if set_filter and str(r_dict.get("Set") or "").strip().lower() != set_filter.strip().lower():
            continue
        if unvalued_only and not include_all_inventory:
            cur_raw = _safe_pos_float(r_dict.get("Raw_Price"))
            if cur_raw is not None:
                continue
        if needs_revalue_only and not req_skus:
            is_nr = str(r_dict.get("Needs_Revalue") or "").strip().lower() in ("true", "1", "yes")
            if not is_nr:
                sk_chk = build_stack_cache_key(r_dict)
                if _read_fresh_stack_cache(sk_chk, db_path=db_path) is not None:
                    continue
        if rip_status:
            r_dict = apply_rip_status_to_card_dict(r_dict, rip_status)
        selected_indices.append(int(idx_r))
        selected_cards.append(r_dict)

    if not selected_cards:
        return {"ok": True, "success": True, "results": [], "updated_skus": [], "deduped_queries": 0, "total_cards": 0, "summary": {}}

    # Prioritize Needs_Revalue=True SKUs first
    if len(selected_cards) > 1:
        paired = sorted(
            zip(selected_indices, selected_cards),
            key=lambda pair: (
                0 if str(pair[1].get("Needs_Revalue") or "").strip().lower() in ("true", "1", "yes") else 1,
                pair[0],
            ),
        )
        selected_indices = [p[0] for p in paired]
        selected_cards = [p[1] for p in paired]

    if len(selected_cards) == 1:
        one_res = price_single_card(
            selected_cards[0],
            force_refresh=force_refresh,
            offline_only=offline_only,
            transport=transport,
            db_path=db_path,
            enable_auction_houses=enable_auction_houses,
            enable_thesaurus=enable_thesaurus,
            enable_ai_escalation=bool(allow_neon_escalation or manual_deep_ai),
            ai_model_id="gemini-4-neon" if allow_neon_escalation else "gemini-4-hydrogen",
            comc_fast_path=eff_comc_fast,
        )
        priced_list, summary_d = [dict(one_res or {})], {"unique_stacks": 1, "network_lookups": 0 if (one_res or {}).get("cache_hit") else 1}
        if progress_cb:
            progress_cb(1, 1, f"[1/1] {selected_cards[0].get('Set', '')} #{selected_cards[0].get('Card Number', '')} {selected_cards[0].get('Player', '')} -> ${(one_res or {}).get('Market_Value', 0):.2f}")
    else:
        b_res = price_card_batch(
            selected_cards,
            force_refresh=force_refresh,
            offline_only=offline_only,
            progress_cb=progress_cb,
            transport=transport,
            db_path=db_path,
            enable_auction_houses=enable_auction_houses,
            enable_thesaurus=enable_thesaurus,
            enable_ai_escalation=bool(allow_neon_escalation or manual_deep_ai),
            ai_model_id="gemini-4-neon" if allow_neon_escalation else "gemini-4-hydrogen",
            comc_fast_path=eff_comc_fast,
        )
        priced_list, summary_d = _extract_batch_priced_items(b_res, len(selected_cards))

    deduped_q = int(summary_d.get("unique_stacks") or 1)
    if log_cb:
        log_cb(f"💵 Priced {len(selected_cards):,} inventory SKU(s) via {deduped_q:,} stack-deduplicated comp query/queries.")
        for c_item, raw_pr in zip(selected_cards, priced_list):
            sk_l = str(c_item.get("SKU") or "-")
            id_l = f"{c_item.get('Set', '')} #{c_item.get('Card_Number', c_item.get('Card Number', ''))} {c_item.get('Player', '')} [{c_item.get('Subset_Parallel', c_item.get('Subset', 'Base'))}]".strip()
            st_l = raw_pr.get("sites_queried") or raw_pr.get("Valuation_Sources") or raw_pr.get("sources") or []
            q_l = raw_pr.get("search_query") or raw_pr.get("query") or ""
            s_n = raw_pr.get("sold_count", raw_pr.get("Sold_Count", 0))
            a_n = raw_pr.get("active_count", raw_pr.get("Active_Count", 0))
            fmv_l = raw_pr.get("Raw_Price") or raw_pr.get("fmv") or raw_pr.get("Market_Value") or "0"
            el_l = raw_pr.get("elapsed_ms", 0)
            log_cb(f"  SKU {sk_l} | {id_l} | sites={st_l} | query={q_l!r} | sold={s_n} active={a_n} | FMV=${fmv_l} ({el_l}ms)")

    updated_skus = []
    final_results = []
    meta_updates_by_sku = {}
    pricing_updates_by_sku = {}
    upd_df = inv_df.copy()

    for idx_c, (r_idx, c_item) in enumerate(zip(selected_indices, selected_cards)):
        raw_pr = priced_list[idx_c] if idx_c < len(priced_list) else {}
        csv_u, ext_u = normalize_priced_card_fields(c_item, raw_pr)
        sk_s = str(c_item.get("SKU") or "").strip()
        for col_k, col_v in csv_u.items():
            if col_k not in upd_df.columns:
                upd_df[col_k] = ""
            upd_df.at[r_idx, col_k] = str(col_v)
        if "Needs_Revalue" in upd_df.columns:
            upd_df.at[r_idx, "Needs_Revalue"] = "False"
        if "Needs_Revalue_Reason" in upd_df.columns:
            upd_df.at[r_idx, "Needs_Revalue_Reason"] = ""
        ext_u["Needs_Revalue"] = False
        ext_u["Needs_Revalue_Reason"] = ""
        if sk_s:
            updated_skus.append(sk_s)
            meta_updates_by_sku[sk_s] = ext_u
            p_upd = {ck: str(cv) for ck, cv in csv_u.items()}
            for extra_pk in (
                "Market_Value", "Suggested_List_Price", "Projected_PSA9", "Projected_PSA10",
                "Shipping_Tier", "Net_Pocket_Profit", "Grading_Net_EV", "Grading_ROI_Pct",
                "Cache_TTL_Tier", "Comp_Count", "Comp_Confidence", "Last_Priced_At",
            ):
                if extra_pk not in p_upd and extra_pk in ext_u and ext_u[extra_pk] is not None:
                    p_upd[extra_pk] = str(ext_u[extra_pk])
            pricing_updates_by_sku[sk_s] = p_upd
        final_results.append({**c_item, **raw_pr, **csv_u, **ext_u})

    if persist:
        if _is_live_inv:
            from Core.inventory_db import (
                flush_inventory_csv_mirror,
                schedule_inventory_csv_mirror_flush,
                upsert_inventory_pricing_rows,
            )

            upsert_inventory_pricing_rows(
                pricing_updates_by_sku,
                clear_needs_revalue=True,
                mark_dirty=True,
            )
            if inventory_file is not None:
                flush_inventory_csv_mirror(force=False, inv_path=_live_inv_p)
            else:
                schedule_inventory_csv_mirror_flush(5.0, inv_path=_live_inv_p)
        elif inventory_file is not None:
            lock_inv = Path(inventory_file).with_suffix(".csv.lock")
            with interprocess_file_lock(lock_inv):
                atomic_write_text(Path(inventory_file), upd_df.to_csv(index=False), encoding="utf-8-sig")
        else:
            merge_inventory_updates_by_sku(upd_df.loc[selected_indices], baseline_df=orig_inv_df.loc[selected_indices])
        upsert_inventory_valuation_meta(meta_updates_by_sku, meta_sidecar_path)
        try:
            from Core.valuation_store import record_v2_valuation_history_snapshot

            for fr in final_results:
                sk_h = str(fr.get("SKU") or "").strip()
                if sk_h:
                    record_v2_valuation_history_snapshot(sk_h, fr, fr, note="v2 Price Refresh")
        except Exception:
            pass

    return {
        "ok": True,
        "success": True,
        "results": final_results,
        "updated_skus": updated_skus,
        "deduped_queries": deduped_q,
        "unique_stacks": deduped_q,
        "network_lookups": int(summary_d.get("network_lookups", deduped_q)),
        "total_cards": len(selected_cards),
        "summary": summary_d,
    }


def run_background_job_from_file(payload_path: Path):
    _ensure_secret_redaction_installed()
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(line_buffering=True)
        sys.stdout.flush()
    except Exception:
        pass

    payload_path = Path(payload_path)
    if not payload_path.exists():
        return
    try:
        job_spec = json.loads(payload_path.read_text(encoding="utf-8"))
    except Exception:
        return
    finally:
        try:
            payload_path.unlink()
        except Exception:
            pass

    target_lane = str(job_spec.get("lane") or "slot_1")
    job_type = str(job_spec.get("job_type") or "task")
    title = str(job_spec.get("title") or job_type)
    payload = dict(job_spec.get("payload") or {})
    my_pid = os.getpid()
    _ACTIVE_WORKER_CONTEXT["lane"] = target_lane
    _ACTIVE_WORKER_CONTEXT["job_type"] = job_type
    _ACTIVE_WORKER_CONTEXT["pid"] = my_pid
    run_log_file_str = str(job_spec.get("run_log_file") or "").strip()
    log_ts_str = str(job_spec.get("log_ts") or "").strip()
    if run_log_file_str:
        run_log_path: Optional[Path] = Path(run_log_file_str)
    else:
        run_log_path = get_task_log_file(
            job_type,
            worker_id=target_lane,
            pid=my_pid,
            ts_str=log_ts_str or None,
        )

    _safe_log_worker_event(
        "STARTED",
        lane=target_lane,
        job_type=job_type,
        pid=my_pid,
        details={"title": title, "run_log_file": str(run_log_path)},
    )
    try:
        from Core.idle_governor import notify_foreground_job_start

        notify_foreground_job_start(f"{target_lane}:{job_type}:{my_pid}", job_type=job_type)
    except Exception:
        pass

    _bg_redirect_fh = None
    _bg_tee_stream: Optional[_WorkerStdoutTee] = None
    if os.environ.get("TABULAS_BG_SUBPROCESS") == "1" and run_log_path is not None:
        try:
            run_log_path.parent.mkdir(parents=True, exist_ok=True)
            _bg_redirect_fh = open(run_log_path, "a", encoding="utf-8", buffering=1)
            _bg_tee_stream = _WorkerStdoutTee(
                _bg_redirect_fh,
                lane=target_lane,
                job_type=job_type,
                pid=my_pid,
            )
            sys.stdout = _bg_tee_stream  # type: ignore[assignment]
            sys.stderr = _bg_tee_stream  # type: ignore[assignment]
            print(
                f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Worker {target_lane} (PID {my_pid}) stdout active -> {run_log_path.name}",
                flush=True,
            )
        except Exception:
            _bg_redirect_fh = None
            _bg_tee_stream = None

    resume_start_ep = payload.get("_resume_started_epoch")
    start_ep = float(resume_start_ep) if resume_start_ep is not None and float(resume_start_ep or 0.0) > 0.0 else time.time()
    init_total_paused = max(0.0, float(payload.get("_resume_total_paused_seconds") or 0.0))
    learner = get_rate_learner()
    state_tracker = {
        "current": 0,
        "total": max(1, int(payload.get("estimated_total", 1))),
        "active_set_name": "",
        "active_set_key": "",
        "set_index": 0,
        "total_sets": 0,
        "completed_subsets": 0,
        "total_subsets": 0,
        "completed_cards": 0,
        "total_cards": 0,
        "est_remaining_dl_cards": None,
        "sub_current": 0,
        "sub_total": 0,
        "sub_label": "",
        "sub_start_epoch": None,
        "mode_key": "",
        "structured_active": False,
        "total_paused_seconds": init_total_paused,
        "sub_total_paused_seconds": 0.0,
    }

    def _read_pause_accounting() -> tuple[float, float, Optional[float], str]:
        """Return (total_paused_seconds, sub_total_paused_seconds, paused_at_epoch, status) synced from lane state."""
        tot_p = max(0.0, float(state_tracker.get("total_paused_seconds") or 0.0))
        sub_p = max(0.0, float(state_tracker.get("sub_total_paused_seconds") or 0.0))
        p_ep: Optional[float] = None
        st_name = "RUNNING"
        try:
            sf_cur = get_lane_state_file(target_lane)
            if sf_cur.exists():
                disk_st = json.loads(sf_cur.read_text(encoding="utf-8-sig"))
                if isinstance(disk_st, dict):
                    tot_p = max(tot_p, max(0.0, float(disk_st.get("total_paused_seconds") or 0.0)))
                    state_tracker["total_paused_seconds"] = tot_p
                    if state_tracker["sub_start_epoch"] and disk_st.get("sub_start_epoch"):
                        if abs(float(disk_st["sub_start_epoch"]) - float(state_tracker["sub_start_epoch"])) < 1.0:
                            sub_p = max(sub_p, max(0.0, float(disk_st.get("sub_total_paused_seconds") or 0.0)))
                            state_tracker["sub_total_paused_seconds"] = sub_p
                    if disk_st.get("paused_at_epoch") is not None and float(disk_st.get("paused_at_epoch") or 0.0) > 0.0:
                        p_ep = float(disk_st["paused_at_epoch"])
                    st_name = str(disk_st.get("status") or "RUNNING")
        except Exception:
            pass
        return tot_p, sub_p, p_ep, st_name

    def _structured_progress_cb(ev: dict):
        state_tracker["structured_active"] = True
        prev_sub_start = state_tracker.get("sub_start_epoch")
        for k in (
            "active_set_name", "active_set_key", "set_index", "total_sets",
            "completed_subsets", "total_subsets", "completed_cards", "total_cards",
            "est_remaining_dl_cards", "sub_current", "sub_total", "sub_start_epoch", "mode_key",
        ):
            if k in ev and ev[k] is not None:
                state_tracker[k] = ev[k]
        if ev.get("sub_start_epoch") is not None and prev_sub_start != state_tracker.get("sub_start_epoch"):
            state_tracker["sub_total_paused_seconds"] = 0.0
        if ev.get("sub_name") is not None:
            state_tracker["sub_label"] = str(ev["sub_name"])

        tot_cards = int(state_tracker["total_cards"] or 0)
        comp_cards = int(state_tracker["completed_cards"] or 0)
        tot_subs = max(1, int(state_tracker["total_subsets"] or 1))
        comp_subs = int(state_tracker["completed_subsets"] or 0)
        s_cur = int(state_tracker["sub_current"] or 0)
        s_tot = max(1, int(state_tracker["sub_total"] or 1))
        now_ep = time.time()
        tot_p, sub_p, p_ep, st_name = _read_pause_accounting()
        eff_st = "PAUSED" if (st_name == "PAUSED" or is_lane_paused(target_lane)) else "RUNNING"
        run_el = compute_active_elapsed_seconds(
            eff_st,
            start_ep,
            now_epoch=now_ep,
            paused_at_epoch=p_ep if eff_st == "PAUSED" else None,
            total_paused_seconds=tot_p,
        )
        sub_el = (
            compute_active_elapsed_seconds(
                eff_st,
                float(state_tracker["sub_start_epoch"]),
                now_epoch=now_ep,
                paused_at_epoch=p_ep if eff_st == "PAUSED" else None,
                total_paused_seconds=sub_p,
            )
            if state_tracker["sub_start_epoch"]
            else 0.0
        )
        mk_str = str(state_tracker["mode_key"] or "checklist_and_images")

        if tot_cards > 0:
            overall_pct = min(99.5, (float(comp_cards) / float(tot_cards)) * 100.0)
            t1_eta, t2_eta, cps = learner.estimate_card_based_etas(
                mode_key=mk_str,
                completed_cards=comp_cards,
                total_cards=tot_cards,
                run_elapsed_sec=run_el,
                sub_current=s_cur,
                sub_total=int(state_tracker["sub_total"] or 0),
                sub_elapsed_sec=sub_el,
                active_set_key=str(state_tracker["active_set_key"] or ""),
                est_remaining_dl_cards=state_tracker["est_remaining_dl_cards"],
            )
            cur_primary, tot_primary = comp_cards, tot_cards
        else:
            frac_sub = min(1.0, float(s_cur) / float(s_tot)) if state_tracker["sub_total"] else 0.0
            overall_pct = min(99.5, ((float(comp_subs) + frac_sub) / float(tot_subs)) * 100.0)
            t1_eta, t2_eta = learner.estimate_learning_etas(
                mode_key=mk_str,
                completed_subsets=comp_subs,
                total_subsets=tot_subs,
                run_elapsed_sec=run_el,
                sub_current=s_cur,
                sub_total=int(state_tracker["sub_total"] or 0),
                sub_elapsed_sec=sub_el,
            )
            cps = 0.0
            cur_primary, tot_primary = comp_subs, tot_subs

        state_tracker["current"] = int(cur_primary)
        state_tracker["total"] = max(1, int(tot_primary))

        write_job_state(
            "RUNNING",
            job_type,
            title,
            current=cur_primary,
            total=tot_primary,
            current_item=str(ev.get("current_item") or ""),
            start_epoch=start_ep,
            pid=my_pid,
            lane=target_lane,
            sub_current=s_cur,
            sub_total=int(state_tracker["sub_total"] or 0),
            sub_label=state_tracker["sub_label"],
            sub_start_epoch=state_tracker["sub_start_epoch"],
            active_set_name=str(state_tracker["active_set_name"] or ""),
            set_index=int(state_tracker["set_index"] or 0),
            total_sets=int(state_tracker["total_sets"] or 0),
            completed_subsets=comp_subs,
            total_subsets=tot_subs,
            completed_cards=comp_cards,
            total_cards=tot_cards,
            cards_per_sec=cps,
            eta_override=t1_eta,
            sub_eta_override=t2_eta,
            percent_override=overall_pct,
        )

    def _worker_log_cb(msg: str):
        raw_s = str(msg)
        append_job_log(raw_s, lane=target_lane, run_log_file=run_log_path)
        if state_tracker["structured_active"]:
            return
        m_prog = re.search(r"\[(\d+)\s*/\s*(\d+)\]", raw_s)
        if m_prog:
            c_i, t_i = int(m_prog.group(1)), int(m_prog.group(2))
            if t_i >= c_i > 0:
                is_indented_sub = raw_s.startswith("  ") or raw_s.lstrip().startswith("↳")
                if is_indented_sub:
                    if state_tracker["sub_total"] != t_i or c_i <= 1:
                        state_tracker["sub_start_epoch"] = time.time()
                    state_tracker["sub_current"] = c_i
                    state_tracker["sub_total"] = t_i
                    state_tracker["sub_label"] = raw_s.strip()[:90]
                else:
                    state_tracker["current"] = c_i
                    state_tracker["total"] = max(1, t_i)
                    state_tracker["sub_current"] = 0
                    state_tracker["sub_total"] = 0
                    state_tracker["sub_label"] = ""
                    state_tracker["sub_start_epoch"] = None
        write_job_state(
            "RUNNING", job_type, title, current=state_tracker["current"], total=state_tracker["total"],
            current_item=raw_s.strip()[:160], start_epoch=start_ep, pid=my_pid, lane=target_lane,
            sub_current=state_tracker["sub_current"], sub_total=state_tracker["sub_total"],
            sub_label=state_tracker["sub_label"], sub_start_epoch=state_tracker["sub_start_epoch"],
        )

    write_job_state(
        "RUNNING", job_type, title,
        current=0, total=state_tracker["total"], current_item="Worker active...",
        start_epoch=start_ep, pid=my_pid, lane=target_lane,
        total_paused_seconds=init_total_paused,
    )
    _hb_stop = threading.Event()

    def _heartbeat_loop():
        sf_hb = get_lane_state_file(target_lane)
        while not _hb_stop.wait(5.0):
            try:
                with _JOB_STATE_THREAD_LOCK:
                    if not sf_hb.exists():
                        continue
                    st_now = json.loads(sf_hb.read_text(encoding="utf-8-sig"))
                    if st_now.get("status") in ACTIVE_JOB_STATUSES and int(st_now.get("pid", 0)) in (my_pid, 0):
                        now_h = time.time()
                        if (
                            st_now.get("status") == "PAUSED"
                            and int(st_now.get("pid", 0) or 0) == my_pid
                            and not is_lane_paused(target_lane)
                        ):
                            # v0.29.0-beta.9: stale PAUSED (heartbeat raced a Resume) -> RUNNING, fold paused time
                            p_ep_stale = st_now.get("paused_at_epoch")
                            if p_ep_stale is not None and float(p_ep_stale or 0.0) > 0.0:
                                st_now["total_paused_seconds"] = round(
                                    max(0.0, float(st_now.get("total_paused_seconds") or 0.0))
                                    + max(0.0, now_h - float(p_ep_stale)),
                                    3,
                                )
                            st_now["status"] = "RUNNING"
                            st_now["pause_reason"] = ""
                            st_now["paused_at_epoch"] = None
                        st_now["pid"] = my_pid
                        st_now["updated_epoch"] = now_h
                        tot_p_h = max(0.0, float(st_now.get("total_paused_seconds") or 0.0))
                        st_now["total_paused_seconds"] = round(tot_p_h, 3)
                        if st_now.get("status") == "PAUSED":
                            p_ep_h = st_now.get("paused_at_epoch")
                            if p_ep_h is None or float(p_ep_h or 0.0) <= 0.0:
                                p_ep_h = float(st_now.get("updated_epoch") or now_h)
                                st_now["paused_at_epoch"] = p_ep_h
                            active_h = compute_active_elapsed_seconds(
                                "PAUSED",
                                st_now.get("start_epoch", start_ep),
                                now_epoch=now_h,
                                paused_at_epoch=float(p_ep_h),
                                total_paused_seconds=tot_p_h,
                                fallback_elapsed=float(st_now.get("active_elapsed_seconds") or st_now.get("elapsed_seconds") or 0.0),
                            )
                            st_now["active_elapsed_seconds"] = active_h
                            st_now["elapsed_seconds"] = active_h
                        else:
                            st_now["paused_at_epoch"] = None
                            active_h = compute_active_elapsed_seconds(
                                "RUNNING",
                                st_now.get("start_epoch", start_ep),
                                now_epoch=now_h,
                                paused_at_epoch=None,
                                total_paused_seconds=tot_p_h,
                            )
                            st_now["active_elapsed_seconds"] = active_h
                            st_now["elapsed_seconds"] = active_h
                            if st_now.get("sub_start_epoch"):
                                sub_p_h = max(0.0, float(st_now.get("sub_total_paused_seconds") or 0.0))
                                st_now["sub_elapsed_seconds"] = compute_active_elapsed_seconds(
                                    "RUNNING",
                                    st_now["sub_start_epoch"],
                                    now_epoch=now_h,
                                    paused_at_epoch=None,
                                    total_paused_seconds=sub_p_h,
                                )
                        st_now["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        try:
                            hb_meta = get_live_scraper_monitor_meta() or {}
                            if hb_meta.get("proxy_profile"):
                                st_now["proxy_profile"] = str(hb_meta.get("proxy_profile") or "")
                                st_now["proxy_profile_id"] = str(hb_meta.get("proxy_profile_id") or "")
                                st_now["proxy_profile_name"] = str(hb_meta.get("proxy_profile_name") or "")
                                st_now["proxy_switch_count"] = int(hb_meta.get("proxy_switch_count") or 0)
                                st_now["last_proxy_event"] = str(hb_meta.get("last_proxy_event") or "")
                            meta_cf_needed = bool(hb_meta.get("cloudflare_captcha_needed", False))
                            if st_now.get("status") == "PAUSED":
                                if st_now.get("cloudflare_captcha_needed"):
                                    if not float(st_now.get("cloudflare_captcha_ts") or 0.0) and hb_meta.get("cloudflare_captcha_ts"):
                                        st_now["cloudflare_captcha_ts"] = float(hb_meta.get("cloudflare_captcha_ts") or 0.0)
                                    if not str(st_now.get("cloudflare_alert_id") or "").strip() and hb_meta.get("cloudflare_alert_id"):
                                        st_now["cloudflare_alert_id"] = str(hb_meta.get("cloudflare_alert_id") or "")
                                elif meta_cf_needed and "cloudflare" in str(st_now.get("pause_reason") or "").lower():
                                    st_now["cloudflare_captcha_needed"] = True
                                    st_now["cloudflare_captcha_ts"] = float(hb_meta.get("cloudflare_captcha_ts") or 0.0)
                                    st_now["cloudflare_alert_id"] = str(hb_meta.get("cloudflare_alert_id") or "")
                                    st_now["cloudflare_captcha_reason"] = str(hb_meta.get("cloudflare_captcha_reason") or "")
                                else:
                                    st_now["cloudflare_captcha_needed"] = False
                                    st_now["cloudflare_captcha_ts"] = 0.0
                                    st_now["cloudflare_alert_id"] = ""
                                    st_now["cloudflare_captcha_reason"] = ""
                            else:
                                if meta_cf_needed:
                                    was_cf = bool(st_now.get("cloudflare_captcha_needed", False))
                                    st_now["cloudflare_captcha_needed"] = True
                                    if not (was_cf and float(st_now.get("cloudflare_captcha_ts") or 0.0) > 0.0):
                                        st_now["cloudflare_captcha_ts"] = float(hb_meta.get("cloudflare_captcha_ts") or 0.0)
                                    if not (was_cf and str(st_now.get("cloudflare_alert_id") or "").strip()):
                                        st_now["cloudflare_alert_id"] = str(hb_meta.get("cloudflare_alert_id") or "")
                                    st_now["cloudflare_captcha_reason"] = str(hb_meta.get("cloudflare_captcha_reason") or "")
                                else:
                                    st_now["cloudflare_captcha_needed"] = False
                                    st_now["cloudflare_captcha_ts"] = 0.0
                                    st_now["cloudflare_alert_id"] = ""
                                    st_now["cloudflare_captcha_reason"] = ""
                        except Exception:
                            pass
                        _atomic_write_json_file(sf_hb, st_now)
            except Exception:
                pass

    threading.Thread(target=_heartbeat_loop, name=f"hb-{target_lane}", daemon=True).start()

    # Universal checkpoint tracking for cooperative Pause / Stop / Resume
    def _infer_batch_label(pl: dict) -> str:
        if not isinstance(pl, dict):
            return ""
        if pl.get("batch_name"):
            return str(pl.get("batch_name")).strip()
        if isinstance(pl.get("batch_names"), list) and pl.get("batch_names"):
            return str(pl["batch_names"][0]).strip()
        if pl.get("batch_dir"):
            return Path(str(pl["batch_dir"])).name
        if pl.get("set_filter"):
            return str(pl.get("set_filter")).strip()
        if isinstance(pl.get("target_queue"), dict) and pl.get("target_queue"):
            return str(next(iter(pl["target_queue"].keys()))).strip()
        if isinstance(pl.get("selected_tcdb_sets"), list) and pl.get("selected_tcdb_sets"):
            return str(pl["selected_tcdb_sets"][0]).strip()
        return ""

    initial_batch_name = _infer_batch_label(payload)
    active_checkpoint_id = str(payload.get("_checkpoint_id") or "").strip() or make_checkpoint_id(
        job_type, target_lane, initial_batch_name
    )
    clean_payload = {k: v for k, v in payload.items() if not str(k).startswith("_")}
    existing_cp = load_job_checkpoint(active_checkpoint_id, logs_dir=LOGS_DIR)
    seed_keys: list[str] = []
    if isinstance(payload.get("_completed_keys"), list):
        seed_keys.extend(str(k).strip() for k in payload["_completed_keys"] if str(k).strip())
    if existing_cp and isinstance(existing_cp.get("completed_keys"), list):
        seed_keys.extend(str(k).strip() for k in existing_cp["completed_keys"] if str(k).strip())
    dedup_seed_keys: list[str] = list(dict.fromkeys(seed_keys))

    cp_tracker: dict = {
        "checkpoint_id": active_checkpoint_id,
        "completed_keys": list(dedup_seed_keys),
        "completed_set": set(dedup_seed_keys),
        "done": len(dedup_seed_keys),
        "total": max(1, int(state_tracker["total"])),
        "current_item": "",
        "batch_name": initial_batch_name,
        "checkpoint_saved": False,
        "stopped_cooperatively": False,
    }

    def _record_completed_key(key_val: str) -> None:
        k_s = str(key_val or "").strip()
        if k_s and k_s not in cp_tracker["completed_set"]:
            cp_tracker["completed_set"].add(k_s)
            cp_tracker["completed_keys"].append(k_s)

    def _persist_checkpoint(
        reason: str = "paused",
        done_override: Optional[int] = None,
        total_override: Optional[int] = None,
        current_item_override: Optional[str] = None,
        batch_name_override: Optional[str] = None,
        extra_completed_keys: Optional[list[str]] = None,
    ) -> dict:
        if extra_completed_keys:
            for ek in extra_completed_keys:
                _record_completed_key(ek)
        done_v = int(done_override if done_override is not None else max(cp_tracker["done"], state_tracker["current"], len(cp_tracker["completed_keys"])))
        total_v = int(total_override if total_override is not None else max(cp_tracker["total"], state_tracker["total"], done_v, 1))
        cur_item_v = str(
            current_item_override
            if current_item_override is not None
            else (cp_tracker["current_item"] or state_tracker.get("active_set_name") or "")
        ).strip()
        bn_v = str(batch_name_override if batch_name_override is not None else (cp_tracker["batch_name"] or state_tracker.get("active_set_name") or "")).strip()
        tot_p_cp, _sub_p_cp, p_ep_cp, st_name_cp = _read_pause_accounting()
        now_cp = time.time()
        cp_is_paused = (reason in ("paused", "cloudflare_paused") or st_name_cp == "PAUSED")
        eff_p_cp = p_ep_cp if p_ep_cp is not None else (now_cp if cp_is_paused else None)
        active_el_cp = compute_active_elapsed_seconds(
            "PAUSED" if cp_is_paused else "STOPPED",
            start_ep,
            now_epoch=now_cp,
            paused_at_epoch=eff_p_cp,
            total_paused_seconds=tot_p_cp,
        )
        cp_rec = save_job_checkpoint(
            active_checkpoint_id,
            lane=target_lane,
            job_type=job_type,
            label=title,
            payload=clean_payload,
            progress={
                "done": done_v,
                "total": total_v,
                "current_item": cur_item_v,
            },
            completed_keys=cp_tracker["completed_keys"],
            batch_name=bn_v,
            reason=reason,
            started_epoch=start_ep,
            paused_at_epoch=eff_p_cp,
            total_paused_seconds=tot_p_cp,
            active_elapsed_seconds=active_el_cp,
            logs_dir=LOGS_DIR,
        )
        cp_tracker["checkpoint_saved"] = True
        return cp_rec

    def _stop_check_cb() -> bool:
        if _hb_stop.is_set():
            return True
        if is_lane_stop_requested(target_lane):
            return True
        try:
            sf_chk = get_lane_state_file(target_lane)
            if sf_chk.exists():
                st_chk = json.loads(sf_chk.read_text(encoding="utf-8-sig"))
                if str(st_chk.get("status", "")).upper() == "STOPPED":
                    return True
        except Exception:
            pass
        return False

    def _pause_check_cb() -> bool:
        return is_lane_paused(target_lane)

    def _pause_state_cb(paused: bool, reason: str = ""):
        if paused:
            is_cf_pause = "cloudflare" in str(reason or "").lower()
            cp_reason = "cloudflare_paused" if is_cf_pause else "paused"
            pause_active_job(lane=target_lane, reason=reason, cloudflare_pause=is_cf_pause)
            try:
                _persist_checkpoint(reason=cp_reason, current_item_override=reason or cp_tracker["current_item"])
            except Exception:
                pass
        else:
            resume_active_job(lane=target_lane)
            _read_pause_accounting()

    def _wait_if_paused_or_raise_stop(on_flush_cb=None) -> None:
        """Cooperative pause/stop gate for per-item job callbacks."""
        if _pause_check_cb():
            if on_flush_cb is not None:
                try:
                    on_flush_cb()
                except Exception:
                    pass
            _persist_checkpoint(reason="paused")
            append_job_log(
                f"⏸️ Paused '{title}' at {cp_tracker['done']}/{cp_tracker['total']} — checkpoint saved ({active_checkpoint_id}).",
                lane=target_lane,
                run_log_file=run_log_path,
            )
            while _pause_check_cb():
                if _stop_check_cb():
                    break
                time.sleep(0.2)
            if not _stop_check_cb():
                _read_pause_accounting()
                append_job_log(f"▶️ Resuming '{title}'...", lane=target_lane, run_log_file=run_log_path)

        if _stop_check_cb():
            if on_flush_cb is not None:
                try:
                    on_flush_cb()
                except Exception:
                    pass
            cp_tracker["stopped_cooperatively"] = True
            _persist_checkpoint(reason="stopped")
            raise _CooperativeJobStop(f"Cooperative stop requested on {target_lane}")

    set_log_callback(_worker_log_cb)
    set_progress_callback(_structured_progress_cb)
    set_stop_check_callback(_stop_check_cb)
    set_pause_check_callback(_pause_check_cb)
    set_pause_state_callback(_pause_state_cb)

    # Initialize GPU acceleration (DirectML/CUDA OCR + OpenCL UMat) & claim VRAM guardrail slot for vision jobs
    init_worker_compute_backend(job_type=job_type, log_cb=_worker_log_cb)

    try:
        if job_type in ("system_startup", "system_maintenance"):
            run_startup_maintenance(lane=target_lane)
        elif job_type == "scan_ingest":
            from Core.batch_processor import format_review_badge
            from Core.global_scan_queue import (
                enqueue_scoped_batches,
                get_active_queue_summary,
                resolve_queue_db_path,
                run_queue_consumer_worker,
            )

            # IMPORTANT: generic queue-consumer worker title & job_meta NEVER retain completed batch names
            title = "Batch Scan Queue Worker"
            eff_db_p = resolve_queue_db_path(payload.get("db_path") or None)
            if "enable_cardsight_fallback" in payload:
                RUNTIME_CONFIG["enable_cardsight_fallback"] = bool(payload.get("enable_cardsight_fallback", True))

            def _sync_worker_slice_meta(active_bn: str) -> None:
                try:
                    atomic_write_text(
                        get_lane_meta_file(target_lane),
                        json.dumps(
                            {
                                "checkpoint_id": active_checkpoint_id,
                                "lane": target_lane,
                                "job_type": "scan_ingest",
                                "title": title,
                                "batch_name": str(active_bn or ""),
                                "payload": {
                                    "queue_consumer": True,
                                    "fast_id_only": bool(payload.get("fast_id_only", True)),
                                },
                                "completed_keys": [],
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                except Exception:
                    pass

            _sync_worker_slice_meta("")

            # Support direct non-consumer `scan_ingest` calls (e.g., Orphan Pairing Modal / single-batch trigger)
            # by staging into `enqueue_scoped_batches` first, spawning companion workers if needed, and then consuming!
            if not bool(payload.get("queue_consumer")):
                _worker_log_cb(
                    f"🔍 [{target_lane}] Staging incoming scan batch(es) into Global SQLite-WAL Queue (PID {my_pid})..."
                )
                explicit_scoped_pl = payload.get("scoped_batches")
                if isinstance(explicit_scoped_pl, list) and explicit_scoped_pl:
                    specs_pl = list(explicit_scoped_pl)
                else:
                    target_batch_names = set(payload.get("batch_names") or [])
                    if payload.get("batch_name"):
                        target_batch_names.add(str(payload["batch_name"]).strip())
                    discovered = discover_incoming_scan_batches()
                    batches_to_stage = [
                        b for b in discovered if not target_batch_names or b.batch_name in target_batch_names
                    ]
                    specs_pl, _, _ = _build_scoped_specs_from_cli_payload(
                        payload,
                        batches_to_stage,
                        sort_largest_first=not bool(target_batch_names),
                    )
                if specs_pl:
                    enqueue_scoped_batches(
                        specs_pl,
                        db_path=eff_db_p,
                        auto_spawn_workers=True,
                        log_cb=_worker_log_cb,
                    )

            q_init = get_active_queue_summary(db_path=eff_db_p)
            state_tracker["structured_active"] = True
            state_tracker["total"] = max(1, int(q_init.get("total_cards") or 1))
            state_tracker["current"] = int(q_init.get("completed_cards") or 0)
            state_tracker["extra_fields"] = {"batch_name": ""}

            slice_ctx_state = {
                "batch_name": "",
                "slice_start_ep": time.time(),
                "slice_done": 0,
                "slice_total": 0,
                "worker_cards": 0,
            }

            def _on_queue_progress(ev: dict) -> None:
                ev_type = str(ev.get("event") or "")
                now_ep = time.time()
                if ev_type == "slice_claimed":
                    bn_cur = str(ev.get("batch_name") or "")
                    s_sz = int(ev.get("slice_size") or 0)
                    slice_ctx_state["batch_name"] = bn_cur
                    slice_ctx_state["slice_start_ep"] = now_ep
                    slice_ctx_state["slice_done"] = 0
                    slice_ctx_state["slice_total"] = s_sz
                    cp_tracker["batch_name"] = bn_cur
                    _sync_worker_slice_meta(bn_cur)
                    q_sum = get_active_queue_summary(db_path=eff_db_p)
                    tot_q = max(1, int(q_sum.get("total_cards") or 1))
                    comp_q = int(q_sum.get("completed_cards") or 0)
                    state_tracker["total"] = tot_q
                    state_tracker["current"] = comp_q
                    state_tracker["completed_cards"] = comp_q
                    state_tracker["total_cards"] = tot_q
                    state_tracker["extra_fields"] = {"batch_name": bn_cur}
                    msg_claim = (
                        f"⚡ [{target_lane}] Claimed {s_sz}-card slice "
                        f"[{int(ev.get('first_scan_index', 0)) + 1}..{int(ev.get('last_scan_index', 0)) + 1}] "
                        f"from '{bn_cur}'"
                    )
                    append_job_log(msg_claim, lane=target_lane, run_log_file=run_log_path)
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=comp_q,
                        total=tot_q,
                        current_item=msg_claim,
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        sub_current=0,
                        sub_total=s_sz,
                        sub_label=bn_cur,
                        sub_start_epoch=now_ep,
                        active_set_name=bn_cur,
                        completed_cards=comp_q,
                        total_cards=tot_q,
                        extra_fields={"batch_name": bn_cur},
                    )
                elif ev_type == "card_started":
                    bn_cur = str(ev.get("batch_name") or slice_ctx_state["batch_name"] or "")
                    sku_s = str(ev.get("sku") or "")
                    stage_s = str(ev.get("stage") or "identifying")
                    q_sum = get_active_queue_summary(db_path=eff_db_p)
                    tot_q = max(1, int(q_sum.get("total_cards") or 1))
                    comp_q = int(q_sum.get("completed_cards") or 0)
                    b_prog = next(
                        (
                            bp_it
                            for bp_it in (q_sum.get("per_batch_progress") or [])
                            if bp_it.get("batch_name") == bn_cur
                        ),
                        None,
                    )
                    b_done = int(b_prog["completed_cards"]) if b_prog else int(slice_ctx_state["slice_done"])
                    b_tot = max(1, int(b_prog["total_cards"])) if b_prog else max(1, int(slice_ctx_state["slice_total"]))
                    b_cur = min(b_tot, b_done + 1)
                    stage_line = f"[Card {b_cur}/{b_tot}] SKU {sku_s} -> {stage_s}"
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=comp_q,
                        total=tot_q,
                        current_item=stage_line,
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        sub_current=b_done,
                        sub_total=b_tot,
                        sub_label=bn_cur,
                        sub_start_epoch=slice_ctx_state["slice_start_ep"],
                        active_set_name=bn_cur,
                        completed_cards=comp_q,
                        total_cards=tot_q,
                        percent_override=min(99.5, (float(comp_q) / float(tot_q)) * 100.0),
                        extra_fields={"batch_name": bn_cur, "current_sku": sku_s, "card_stage": stage_s},
                    )
                elif ev_type == "card_completed":
                    bn_cur = str(ev.get("batch_name") or slice_ctx_state["batch_name"] or "")
                    slice_ctx_state["slice_done"] = int(slice_ctx_state["slice_done"]) + 1
                    slice_ctx_state["worker_cards"] = int(slice_ctx_state["worker_cards"]) + 1
                    rec = ev.get("manifest_row") if isinstance(ev.get("manifest_row"), dict) else {}
                    sku_c = str(ev.get("sku") or rec.get("SKU") or "")
                    if sku_c:
                        _record_completed_key(sku_c)
                    q_sum = get_active_queue_summary(db_path=eff_db_p)
                    tot_q = max(1, int(q_sum.get("total_cards") or 1))
                    comp_q = int(q_sum.get("completed_cards") or 0)
                    b_prog = next(
                        (
                            bp_it
                            for bp_it in (q_sum.get("per_batch_progress") or [])
                            if bp_it.get("batch_name") == bn_cur
                        ),
                        None,
                    )
                    b_done = int(b_prog["completed_cards"]) if b_prog else int(slice_ctx_state["slice_done"])
                    b_tot = max(1, int(b_prog["total_cards"])) if b_prog else max(1, int(slice_ctx_state["slice_total"]))

                    state_tracker["total"] = tot_q
                    state_tracker["current"] = comp_q
                    state_tracker["completed_cards"] = comp_q
                    state_tracker["total_cards"] = tot_q
                    state_tracker["extra_fields"] = {"batch_name": bn_cur}
                    cp_tracker["done"] = comp_q
                    cp_tracker["total"] = tot_q

                    if rec:
                        rev_badge = format_review_badge(rec)
                        vis_pct_str = _fmt_vis_pct(rec)
                        grade_seg = (
                            "Stage-1 Fast ID"
                            if not str(rec.get("Est_PSA") or "").strip()
                            else f"PSA {rec.get('Est_PSA','')} / BGS {rec.get('Est_BGS','')}"
                        )
                        card_line = (
                            f"[{b_done}/{b_tot}] SKU {rec.get('SKU','')} — {rec.get('Set','')} {rec.get('Card_Number','')} "
                            f"{rec.get('Player','')} [{rec.get('Subset_Parallel','Base')}] | "
                            f"{grade_seg} | OCR {rec.get('OCR_Confidence','0')} | Vis {vis_pct_str}{rev_badge}"
                        )
                    else:
                        card_line = f"[{b_done}/{b_tot}] [{bn_cur}] SKU {sku_c} -> {ev.get('status', 'done')}"

                    cp_tracker["current_item"] = card_line
                    append_job_log(f"  {card_line}", lane=target_lane, run_log_file=run_log_path)
                    run_el = max(0.1, now_ep - start_ep)
                    w_done = max(1, int(slice_ctx_state["worker_cards"]))
                    cps = round(w_done / run_el, 3)
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=comp_q,
                        total=tot_q,
                        current_item=card_line,
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        sub_current=b_done,
                        sub_total=b_tot,
                        sub_label=bn_cur,
                        sub_start_epoch=slice_ctx_state["slice_start_ep"],
                        active_set_name=str(rec.get("Set") or "") if rec else "",
                        completed_cards=comp_q,
                        total_cards=tot_q,
                        cards_per_sec=cps,
                        percent_override=min(99.5, (float(comp_q) / float(tot_q)) * 100.0),
                        extra_fields={"batch_name": bn_cur},
                    )
                elif ev_type == "slice_released":
                    bn_rel = str(ev.get("batch_name") or "")
                    # IMMEDIATELY clear batch references from `slot_X.json` & `job_meta_slot_X.json`
                    # so `check_active_scan_locks` never locks a finished batch while worker moves on!
                    slice_ctx_state["batch_name"] = ""
                    cp_tracker["batch_name"] = ""
                    state_tracker["extra_fields"] = {"batch_name": ""}
                    _sync_worker_slice_meta("")
                    q_sum = get_active_queue_summary(db_path=eff_db_p)
                    tot_q = max(1, int(q_sum.get("total_cards") or 1))
                    comp_q = int(q_sum.get("completed_cards") or 0)
                    state_tracker["total"] = tot_q
                    state_tracker["current"] = comp_q
                    state_tracker["completed_cards"] = comp_q
                    state_tracker["total_cards"] = tot_q
                    if ev.get("batch_completed") and bn_rel:
                        append_job_log(
                            f"✅ [{target_lane}] Batch '{bn_rel}' is 100% complete — READY_FOR_REVIEW & unlocked for Commit!",
                            lane=target_lane,
                            run_log_file=run_log_path,
                        )
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=comp_q,
                        total=tot_q,
                        current_item="Claiming next scan micro-slice...",
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        sub_current=0,
                        sub_total=0,
                        sub_label="",
                        sub_start_epoch=None,
                        active_set_name="",
                        completed_cards=comp_q,
                        total_cards=tot_q,
                        extra_fields={"batch_name": ""},
                    )

            worker_summary = run_queue_consumer_worker(
                worker_id=target_lane,
                db_path=eff_db_p,
                log_cb=_worker_log_cb,
                progress_cb=_on_queue_progress,
                stop_check_cb=_stop_check_cb,
                pause_check_cb=_pause_check_cb,
            )
            _sync_worker_slice_meta("")
            state_tracker["extra_fields"] = {"batch_name": ""}
            if worker_summary.get("stopped_early"):
                cp_tracker["stopped_cooperatively"] = True
                _persist_checkpoint(reason="stopped", batch_name_override="")
                _worker_log_cb(
                    f"⏹️ [{target_lane}] Queue consumer stopped cleanly after {worker_summary.get('cards_processed', 0)} card(s)."
                )
            else:
                _worker_log_cb(
                    f"✅ [{target_lane}] Queue consumer finished ({worker_summary.get('slices_claimed', 0)} slice(s), "
                    f"{worker_summary.get('cards_done', 0)} card(s) processed)."
                )
        elif job_type == "stage2_polish":
            from Core.global_scan_queue import (
                get_stage2_progress,
                resolve_queue_db_path,
                run_stage2_polish_worker,
            )

            os.environ["TABULAS_STAGE2_CPU_ONLY"] = "1"
            os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
            w_idx = int(payload.get("stage2_worker_index") or (2 if str(target_lane).endswith("2") else 1))
            title = f"📐 Stage-2 CPU Pre-Grade Worker #{w_idx}"
            eff_db_s2 = resolve_queue_db_path(payload.get("db_path") or None)

            s2_init_map = get_stage2_progress(db_path=eff_db_s2)
            s2_tot_init = max(1, sum(int(v.get("stage2_total") or 0) for v in s2_init_map.values()))
            s2_done_init = sum(int(v.get("stage2_completed") or 0) for v in s2_init_map.values())

            state_tracker["structured_active"] = True
            state_tracker["total"] = s2_tot_init
            state_tracker["current"] = s2_done_init
            state_tracker["extra_fields"] = {"batch_name": "", "current_sku": "", "worker_role": "stage2_polish"}

            s2_worker_stats = {"cards_done": 0, "sum_elapsed_s": 0.0}
            _worker_log_cb(
                f"📐 [{target_lane}] Starting {title} (CPU-only BELOW_NORMAL_PRIORITY_CLASS, PID {my_pid})..."
            )

            def _on_stage2_worker_progress(ev: dict) -> None:
                ev_t = str(ev.get("event") or "")
                now_ep = time.time()
                s2_m = get_stage2_progress(db_path=eff_db_s2)
                s2_tot = max(1, sum(int(v.get("stage2_total") or 0) for v in s2_m.values()))
                s2_done = sum(int(v.get("stage2_completed") or 0) for v in s2_m.values())
                s2_rem = sum(int(v.get("stage2_pending") or 0) + int(v.get("stage2_active") or 0) for v in s2_m.values())

                bn_ev = str(ev.get("batch_name") or "")
                sku_ev = str(ev.get("sku") or "")
                b_s2 = s2_m.get(bn_ev) or {}
                b_done_s2 = int(b_s2.get("stage2_completed") or 0)
                b_tot_s2 = max(1, int(b_s2.get("stage2_total") or 1))

                if ev_t == "item_claimed":
                    subtitle_msg = f"Grading SKU {sku_ev}" if sku_ev else "Claiming next SKU..."
                    item_msg = f"📐 [{bn_ev}] Grading SKU {sku_ev} (CPU full-DPI polish & centering)..."
                    ef_claimed = {
                        "batch_name": bn_ev,
                        "batch": bn_ev,
                        "current_sku": sku_ev,
                        "subtitle": subtitle_msg,
                        "worker_role": "stage2_polish",
                    }
                    state_tracker["extra_fields"] = ef_claimed
                    cp_tracker["current_item"] = item_msg
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=s2_done,
                        total=s2_tot,
                        current_item=item_msg,
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        sub_current=b_done_s2,
                        sub_total=b_tot_s2,
                        sub_label=bn_ev,
                        sub_start_epoch=now_ep,
                        active_set_name=bn_ev,
                        completed_cards=s2_done,
                        total_cards=s2_tot,
                        extra_fields=ef_claimed,
                    )
                elif ev_t == "item_completed":
                    s2_worker_stats["cards_done"] = int(s2_worker_stats["cards_done"]) + 1
                    s2_worker_stats["sum_elapsed_s"] = float(s2_worker_stats["sum_elapsed_s"]) + float(ev.get("elapsed_s") or 0.0)
                    if sku_ev:
                        _record_completed_key(sku_ev)
                    w_done_n = max(1, int(s2_worker_stats["cards_done"]))
                    wall_el = max(0.05, now_ep - start_ep)
                    cps = round(w_done_n / wall_el, 3)
                    cpm = round(cps * 60.0, 2)
                    eta_s = round(s2_rem / max(0.001, cps), 1) if s2_rem > 0 else 0.0
                    gf = ev.get("grade_fields") if isinstance(ev.get("grade_fields"), dict) else {}
                    psa_v = gf.get("Est_PSA", "-")
                    bgs_v = gf.get("Est_BGS", "-")
                    lr_v = gf.get("Centering_LR", "")
                    tb_v = gf.get("Centering_TB", "")
                    cent_seg = f" | L/R {lr_v} T/B {tb_v}" if lr_v else ""
                    lock_ms = float(ev.get("lock_hold_ms") or 0.0)
                    done_msg = (
                        f"[{s2_done}/{s2_tot}] [{bn_ev}] SKU {sku_ev} — PSA {psa_v} / BGS {bgs_v}"
                        f"{cent_seg} | {cpm:.1f} cards/min (lock {lock_ms:.1f}ms)"
                    )
                    state_tracker["total"] = s2_tot
                    state_tracker["current"] = s2_done
                    state_tracker["completed_cards"] = s2_done
                    state_tracker["total_cards"] = s2_tot
                    state_tracker["extra_fields"] = {
                        "batch_name": bn_ev,
                        "batch": bn_ev,
                        "current_sku": "",
                        "last_completed_sku": sku_ev,
                        "subtitle": f"Completed SKU {sku_ev}",
                        "cards_per_min": cpm,
                        "eta_sec": eta_s,
                        "worker_role": "stage2_polish",
                    }
                    cp_tracker["done"] = s2_done
                    cp_tracker["total"] = s2_tot
                    cp_tracker["current_item"] = done_msg
                    append_job_log(f"  {done_msg}", lane=target_lane, run_log_file=run_log_path)
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=s2_done,
                        total=s2_tot,
                        current_item=done_msg,
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        sub_current=b_done_s2,
                        sub_total=b_tot_s2,
                        sub_label=bn_ev,
                        active_set_name=bn_ev,
                        completed_cards=s2_done,
                        total_cards=s2_tot,
                        cards_per_sec=cps,
                        percent_override=min(99.5, (float(s2_done) / float(s2_tot)) * 100.0),
                        extra_fields=state_tracker["extra_fields"],
                    )
                elif ev_t == "waiting_for_stage1":
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=s2_done,
                        total=s2_tot,
                        current_item="Waiting for next Stage-1 identified card...",
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        completed_cards=s2_done,
                        total_cards=s2_tot,
                        extra_fields={"batch_name": "", "current_sku": "", "worker_role": "stage2_polish"},
                    )

            s2_summary = run_stage2_polish_worker(
                worker_id=target_lane,
                db_path=eff_db_s2,
                idle_exit_sec=2.5,
                keep_warm_while_stage1_active=False,
                force=bool(payload.get("force", False)),
                stop_check_cb=_stop_check_cb,
                pause_check_cb=_pause_check_cb,
                progress_cb=_on_stage2_worker_progress,
                log_cb=_worker_log_cb,
            )
            state_tracker["extra_fields"] = {"batch_name": "", "current_sku": "", "worker_role": "stage2_polish"}
            if s2_summary.get("stopped_early"):
                cp_tracker["stopped_cooperatively"] = True
                _worker_log_cb(
                    f"⏹️ [{target_lane}] {title} stopped cleanly after {s2_summary.get('processed', 0)} card(s)."
                )
            else:
                _worker_log_cb(
                    f"✅ [{target_lane}] {title} finished ({s2_summary.get('processed', 0)} card(s) graded, "
                    f"{s2_summary.get('failed', 0)} failed)."
                )
        elif job_type == "reidentify_batch":
            b_dir_ri = Path(payload.get("batch_dir", ""))
            cp_tracker["batch_name"] = b_dir_ri.name
            raw_sel_skus = [str(s).strip() for s in (payload.get("selected_skus") or []) if str(s).strip()]
            rem_sel_skus = [s for s in raw_sel_skus if s not in cp_tracker["completed_set"]] if raw_sel_skus else []
            if raw_sel_skus and not rem_sel_skus:
                _worker_log_cb(f"⏭️ All {len(raw_sel_skus)} SKU(s) already completed in checkpoint — skipping.")
            else:
                def _on_reid_card(c_i: int, t_i: int, rec: dict):
                    sku_v = str(rec.get("SKU") or "").strip()
                    _record_completed_key(sku_v)
                    from Core.batch_processor import format_review_badge
                    msg_l = (
                        f"[{c_i}/{t_i}] Re-Identified SKU {sku_v} — {rec.get('Set','')} {rec.get('Card_Number','')} "
                        f"{rec.get('Player','')} [{rec.get('Subset_Parallel','Base')}] | OCR {rec.get('OCR_Confidence','0')} | "
                        f"Vis {_fmt_vis_pct(rec)}"
                        f"{format_review_badge(rec)}"
                    )
                    cp_tracker["done"] = len(cp_tracker["completed_keys"])
                    cp_tracker["total"] = max(t_i, len(raw_sel_skus), cp_tracker["done"])
                    cp_tracker["current_item"] = msg_l
                    _worker_log_cb(msg_l)
                    _wait_if_paused_or_raise_stop()

                _raw_ri_size = str(payload.get("card_size") or "auto").strip().lower()
                card_size_ri = _raw_ri_size if _raw_ri_size in ("auto", "standard", "mini", "oversized", "graded") else "auto"
                payload["card_size"] = card_size_ri
                _call_cli_target_with_supported_kwargs(
                    reidentify_batch_cards,
                    batch_dir=b_dir_ri,
                    target_mode=str(payload.get("target_mode", "flagged_and_suspect")),
                    selected_skus=rem_sel_skus if raw_sel_skus else (payload.get("selected_skus") or []),
                    locked_set=payload.get("locked_set") or None,
                    locked_subset=payload.get("locked_subset") or None,
                    scope_filters=payload.get("scope_filters", payload.get("scopeFilters")) or None,
                    card_size=card_size_ri,
                    log_cb=_worker_log_cb,
                    progress_callback=_on_reid_card,
                )
        elif job_type == "redetect_parallels":
            from Core.review_api_helpers import redetect_batch_parallels

            b_name_rp = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_b_dir = str(payload.get("batch_dir") or "").strip()
            b_dir_rp = Path(raw_b_dir) if raw_b_dir else (BATCHES_DIR / b_name_rp)
            if not b_name_rp:
                b_name_rp = b_dir_rp.name
            cp_tracker["batch_name"] = b_name_rp

            raw_rp_skus = [str(s).strip() for s in (payload.get("skus") or payload.get("selected_skus") or []) if str(s).strip()]
            est_rp_total = max(1, int(payload.get("estimated_total") or len(raw_rp_skus) or 1))
            _worker_log_cb(f"[0/{est_rp_total}] Initializing Re-Detect Parallels for {b_name_rp}...")
            rem_rp_skus = [s for s in raw_rp_skus if s not in cp_tracker["completed_set"]] if raw_rp_skus else []
            if raw_rp_skus and not rem_rp_skus:
                _worker_log_cb(f"⏭️ All {len(raw_rp_skus)} selected SKU(s) already completed in checkpoint — skipping.")
            else:
                def _on_redetect_card(c_i: int, t_i: int, rec: dict):
                    sku_v = str(rec.get("SKU") or "").strip()
                    if sku_v:
                        _record_completed_key(sku_v)
                    msg_l = (
                        f"[{c_i}/{t_i}] Checked SKU {sku_v} — {rec.get('Card_Number','')} "
                        f"{rec.get('Player','')} [{rec.get('Subset_Parallel','Base')}]"
                    )
                    cp_tracker["done"] = c_i
                    cp_tracker["total"] = max(t_i, c_i)
                    cp_tracker["current_item"] = msg_l
                    _worker_log_cb(msg_l)
                    _wait_if_paused_or_raise_stop()

                _st_code, rp_res = redetect_batch_parallels(
                    batches_dir=b_dir_rp.parent,
                    b_name=b_name_rp,
                    skus=rem_rp_skus if raw_rp_skus else None,
                    force=bool(payload.get("force", False)),
                    progress_callback=_on_redetect_card,
                    log_cb=_worker_log_cb,
                )
                if isinstance(rp_res, dict) and int(rp_res.get("enqueued_stage2") or 0) > 0:
                    try:
                        from Core.global_scan_queue import ensure_stage2_polish_workers

                        ensure_stage2_polish_workers()
                    except Exception:
                        pass
        elif job_type == "regrade_batch":
            b_dir_rg = Path(payload.get("batch_dir", ""))
            cp_tracker["batch_name"] = b_dir_rg.name
            if bool(payload.get("use_stage2_queue", False)):
                from Core.global_scan_queue import enqueue_batch_for_manual_pregrade

                q_rg = enqueue_batch_for_manual_pregrade(
                    str(payload.get("batch_name") or b_dir_rg.name),
                    out_dir=b_dir_rg,
                    only_unfinished=bool(payload.get("only_unfinished", False)),
                    force_uncommitted=bool(payload.get("force_uncommitted", True)),
                    force_workers=bool(payload.get("force", False)),
                )
                _worker_log_cb(
                    f"📐 Enqueued {q_rg.get('enqueued', 0)} card(s) from '{b_dir_rg.name}' to Stage-2 CPU Pre-Grade workers."
                )
            else:
                rg_partial_rows: dict[str, dict] = {}

                def _flush_regrade_batch_partial():
                    if not rg_partial_rows:
                        return
                    man_p = b_dir_rg / "Batch_Inventory_Manifest.csv"
                    if not man_p.exists():
                        return
                    try:
                        df_m = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                        if "SKU" in df_m.columns:
                            for i_r, r_m in df_m.iterrows():
                                sk_m = str(r_m.get("SKU") or "").strip()
                                if sk_m in rg_partial_rows:
                                    for k_u, v_u in rg_partial_rows[sk_m].items():
                                        if k_u in df_m.columns:
                                            df_m.at[i_r, k_u] = str(v_u)
                            with interprocess_file_lock(b_dir_rg / ".manifest_flush.lock"):
                                atomic_write_text(man_p, df_m.to_csv(index=False), encoding="utf-8-sig")
                    except Exception:
                        pass

                def _on_regrade_batch_card(c_i: int, t_i: int, rec: dict):
                    sku_v = str(rec.get("SKU") or "").strip()
                    if sku_v:
                        rg_partial_rows[sku_v] = dict(rec)
                        _record_completed_key(sku_v)
                    msg_l = f"[{c_i}/{t_i}] Re-Graded Batch SKU {sku_v} — PSA {rec.get('Est_PSA','')} / BGS {rec.get('Est_BGS','')} ({rec.get('Player','')})"
                    cp_tracker["done"] = c_i
                    cp_tracker["total"] = max(t_i, c_i)
                    cp_tracker["current_item"] = msg_l
                    _worker_log_cb(msg_l)
                    _wait_if_paused_or_raise_stop(on_flush_cb=_flush_regrade_batch_partial)

                regrade_batch_cards(
                    batch_dir=b_dir_rg,
                    regenerate_corner_sheets=bool(payload.get("regenerate_corner_sheets", True)),
                    log_cb=_worker_log_cb,
                    progress_callback=_on_regrade_batch_card,
                )
        elif job_type == "regrade_inventory":
            inv_all_rg = load_inventory_df()
            orig_total_rg = len(inv_all_rg)
            if not inv_all_rg.empty and cp_tracker["completed_set"] and "SKU" in inv_all_rg.columns:
                inv_rem_rg = inv_all_rg[~inv_all_rg["SKU"].astype(str).str.strip().isin(cp_tracker["completed_set"])].copy()
            else:
                inv_rem_rg = inv_all_rg
            rgi_partial_rows: list[dict] = []

            def _flush_regrade_inv_partial():
                if not rgi_partial_rows:
                    return
                try:
                    part_df = pd.DataFrame(rgi_partial_rows)
                    merge_inventory_updates_by_sku(part_df)
                except Exception:
                    pass

            def _on_regrade_inv_card(c_i: int, t_i: int, rec: dict):
                sku_v = str(rec.get("SKU") or "").strip()
                rgi_partial_rows.append(dict(rec))
                _record_completed_key(sku_v)
                done_tot = len(cp_tracker["completed_keys"])
                tot_eff = max(orig_total_rg, t_i, done_tot)
                msg_l = f"[{done_tot}/{tot_eff}] Re-Graded SKU {sku_v} — PSA {rec.get('Est_PSA','')} / BGS {rec.get('Est_BGS','')} ({rec.get('Player','')})"
                cp_tracker["done"] = done_tot
                cp_tracker["total"] = tot_eff
                cp_tracker["current_item"] = msg_l
                _worker_log_cb(msg_l)
                _wait_if_paused_or_raise_stop(on_flush_cb=_flush_regrade_inv_partial)

            if inv_rem_rg.empty and orig_total_rg > 0:
                _worker_log_cb(f"⏭️ All {orig_total_rg:,} Inventory SKU(s) already re-graded in checkpoint.")
            else:
                regrade_inventory_cards(
                    inv_df=inv_rem_rg,
                    regenerate_corner_sheets=bool(payload.get("regenerate_corner_sheets", True)),
                    log_cb=_worker_log_cb,
                    progress_callback=_on_regrade_inv_card,
                )
        elif job_type == "reprocess_inventory_skus":
            all_skus_inv = [str(s).strip() for s in (payload.get("skus") or []) if str(s).strip()]
            rem_skus_inv = [s for s in all_skus_inv if s not in cp_tracker["completed_set"]]
            rp_inv_partial: list[dict] = []

            def _flush_rp_inv_partial():
                if not rp_inv_partial:
                    return
                try:
                    merge_inventory_updates_by_sku(pd.DataFrame(rp_inv_partial))
                except Exception:
                    pass

            if all_skus_inv and not rem_skus_inv:
                _worker_log_cb(f"⏭️ All {len(all_skus_inv)} Inventory SKU(s) already reprocessed in checkpoint.")
            else:
                def _on_rp_inv_card(c_i: int, t_i: int, rec: dict):
                    sku_v = str(rec.get("SKU") or "").strip()
                    rp_inv_partial.append(dict(rec))
                    _record_completed_key(sku_v)
                    done_tot = len(cp_tracker["completed_keys"])
                    tot_eff = max(len(all_skus_inv), t_i, done_tot)
                    msg_l = (
                        f"[{done_tot}/{tot_eff}] Reprocessed Inventory SKU {sku_v} — {rec.get('Set','')} #{rec.get('Card Number','')} "
                        f"{rec.get('Player','')} [{rec.get('Subset','Base')}] | OCR {rec.get('OCR_Confidence','0')} | Vis {_fmt_vis_pct(rec)}"
                    )
                    cp_tracker["done"] = done_tot
                    cp_tracker["total"] = tot_eff
                    cp_tracker["current_item"] = msg_l
                    _worker_log_cb(msg_l)
                    _wait_if_paused_or_raise_stop(on_flush_cb=_flush_rp_inv_partial)

                _call_cli_target_with_supported_kwargs(
                    reprocess_inventory_skus,
                    skus=rem_skus_inv,
                    locked_set=payload.get("locked_set") or None,
                    locked_subset=payload.get("locked_subset") or None,
                    scope_filters=payload.get("scope_filters", payload.get("scopeFilters")) or None,
                    regrade_too=bool(payload.get("regrade_too", True)),
                    log_cb=_worker_log_cb,
                    progress_callback=_on_rp_inv_card,
                )
        elif job_type == "reprocess_batch_cards":
            b_dir_rp = Path(payload.get("batch_dir", ""))
            cp_tracker["batch_name"] = b_dir_rp.name
            all_skus_b = [str(s).strip() for s in (payload.get("skus") or []) if str(s).strip()]
            rem_skus_b = [s for s in all_skus_b if s not in cp_tracker["completed_set"]]
            if all_skus_b and not rem_skus_b:
                _worker_log_cb(f"⏭️ All {len(all_skus_b)} Batch SKU(s) already reprocessed in checkpoint.")
            else:
                def _on_rp_batch_card(c_i: int, t_i: int, rec: dict):
                    sku_v = str(rec.get("SKU") or "").strip()
                    _record_completed_key(sku_v)
                    done_tot = len(cp_tracker["completed_keys"])
                    tot_eff = max(len(all_skus_b), t_i, done_tot)
                    msg_l = (
                        f"[{done_tot}/{tot_eff}] Reprocessed Batch SKU {sku_v} — {rec.get('Set','')} {rec.get('Card_Number','')} "
                        f"{rec.get('Player','')} [{rec.get('Subset_Parallel','Base')}] | OCR {rec.get('OCR_Confidence','0')} | Vis {_fmt_vis_pct(rec)}"
                    )
                    cp_tracker["done"] = done_tot
                    cp_tracker["total"] = tot_eff
                    cp_tracker["current_item"] = msg_l
                    _worker_log_cb(msg_l)
                    _wait_if_paused_or_raise_stop()

                _call_cli_target_with_supported_kwargs(
                    reprocess_batch_cards_list,
                    batch_dir=b_dir_rp,
                    skus=rem_skus_b,
                    locked_set=payload.get("locked_set") or None,
                    locked_subset=payload.get("locked_subset") or None,
                    scope_filters=payload.get("scope_filters", payload.get("scopeFilters")) or None,
                    regrade_too=bool(payload.get("regrade_too", True)),
                    log_cb=_worker_log_cb,
                    progress_callback=_on_rp_batch_card,
                )
        elif job_type == "reprocess_batch_from_scratch":
            from Core.scope_staging import reprocess_batch_from_scratch

            b_nm_rp = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            keep_man_rp = bool(
                payload.get("keep_manual_overrides")
                if "keep_manual_overrides" in payload
                else payload.get("keepManualOverrides", False)
            )
            _worker_log_cb(f"🔄 Reprocessing batch '{b_nm_rp}' from scratch (keep_manual_overrides={keep_man_rp})...")
            st_rp, res_rp = reprocess_batch_from_scratch(
                {
                    "batch_name": b_nm_rp,
                    "keep_manual_overrides": keep_man_rp,
                    "sync": bool(payload.get("sync", False)),
                }
            )
            if st_rp != 200 or not res_rp.get("ok"):
                raise RuntimeError(str(res_rp.get("error") or f"Reprocess batch failed ({st_rp})"))
            _worker_log_cb(
                f"✅ Staged {res_rp.get('restored_pairs', 0)} pair(s) for '{b_nm_rp}' "
                f"(preserved_manual_overrides={res_rp.get('preserved_manual_overrides', 0)}, job={res_rp.get('staging_job_id', '')})"
            )
        elif job_type == "fix_card_rotations":
            def _on_rot_card(c_i: int, t_i: int, info: dict):
                sku_v = str(info.get("SKU") or "").strip()
                if sku_v:
                    _record_completed_key(sku_v)
                msg_l = (
                    f"[{c_i}/{t_i}] Rotation Check ({info.get('scope_label','')}) — SKU {sku_v} "
                    f"{info.get('Player','')} | Fixed so far: {info.get('impacted', 0)}"
                )
                cp_tracker["done"] = c_i
                cp_tracker["total"] = max(t_i, c_i)
                cp_tracker["current_item"] = msg_l
                _worker_log_cb(msg_l)
                _wait_if_paused_or_raise_stop()

            fix_card_rotations_and_regrade(
                scope=str(payload.get("scope") or "all"),
                set_filter=str(payload.get("set_filter") or "").strip() or None,
                dry_run=bool(payload.get("dry_run", False)),
                log_cb=_worker_log_cb,
                progress_callback=_on_rot_card,
            )
        elif job_type == "install_directml":
            _worker_log_cb("[1/3] Checking current ONNX Runtime installation...")
            py_exe = sys.executable
            _worker_log_cb(f"  Python environment: {py_exe}")
            _worker_log_cb("[2/3] Swapping CPU onnxruntime -> onnxruntime-directml (AMD/Intel/NVIDIA Windows DirectML)...")
            for pip_args in (
                [py_exe, "-m", "pip", "uninstall", "-y", "onnxruntime", "onnxruntime-gpu"],
                [py_exe, "-m", "pip", "install", "--upgrade", "onnxruntime-directml"],
            ):
                p_res = subprocess.run(pip_args, capture_output=True, text=True)
                for ln in (p_res.stdout or "").splitlines():
                    if ln.strip():
                        _worker_log_cb(f"  {ln.strip()}")
                for ln in (p_res.stderr or "").splitlines():
                    if ln.strip() and "WARNING" not in ln.upper():
                        _worker_log_cb(f"  [pip] {ln.strip()}")
                if p_res.returncode != 0 and "install" in pip_args:
                    raise RuntimeError(f"pip install onnxruntime-directml failed (exit {p_res.returncode})")
            _worker_log_cb("[3/3] Verifying DirectML GPU provider...")
            chk_cmd = [py_exe, "-c", "import onnxruntime as ort; print(ort.__version__, ort.get_available_providers())"]
            v_res = subprocess.run(chk_cmd, capture_output=True, text=True)
            _worker_log_cb(f"  ✅ Verified ONNX Runtime: {(v_res.stdout or '').strip()}")
            probe_system_hardware(force_refresh=True)
        elif job_type == "download_dinov2_model":
            download_dinov2_small_model(
                force_redownload=bool(payload.get("force_redownload", False)),
                log_cb=_worker_log_cb,
                progress_callback=lambda cur_p, tot_p, msg: _worker_log_cb(f"[{cur_p}/{tot_p}] {msg}"),
            )
            probe_system_hardware(force_refresh=True)
        elif job_type == "build_neural_index":
            _last_ni_write = [0.0]
            _last_ni_phase = [""]

            def _on_neural_pause(pinfo: dict):
                _persist_checkpoint(
                    reason="paused",
                    done_override=int(pinfo.get("done") or cp_tracker["done"]),
                    total_override=int(pinfo.get("total") or cp_tracker["total"]),
                    current_item_override=str(pinfo.get("current_item") or "Paused neural index build"),
                    extra_completed_keys=list(pinfo.get("completed_keys") or []),
                )

            def _on_neural_phase(phase: str, cur_i: int, tot_i: int, msg: str):
                cp_tracker["done"] = int(cur_i)
                cp_tracker["total"] = max(1, int(tot_i), int(cur_i))
                cp_tracker["current_item"] = str(msg)
                state_tracker["current"] = cp_tracker["done"]
                state_tracker["total"] = cp_tracker["total"]
                state_tracker["current_item"] = str(msg)
                state_tracker["stage"] = str(phase)
                now_ep = time.time()
                state_tracker["last_progress_epoch"] = now_ep
                phase_changed = (phase != _last_ni_phase[0])
                if phase_changed or (now_ep - _last_ni_write[0]) >= 0.5 or cur_i == tot_i:
                    _last_ni_phase[0] = phase
                    _last_ni_write[0] = now_ep
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=cp_tracker["done"],
                        total=cp_tracker["total"],
                        current_item=f"[{phase}] {msg}",
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        completed_cards=cp_tracker["done"],
                        total_cards=cp_tracker["total"],
                    )

            def _on_neural_prog(cur_i: int, tot_i: int, msg: str):
                cp_tracker["done"] = cur_i
                cp_tracker["total"] = max(tot_i, cur_i)
                cp_tracker["current_item"] = msg
                if cur_i == tot_i or cur_i % 256 == 0:
                    _worker_log_cb(f"[{cur_i}/{tot_i}] {msg}")

            ni_res = build_or_update_neural_embedding_index(
                set_filter=str(payload.get("set_filter") or "").strip() or None,
                set_names=payload.get("set_names") if isinstance(payload.get("set_names"), list) else None,
                batch_size=int(payload.get("batch_size") or get_recommended_neural_batch_size()),
                force_rebuild=bool(payload.get("force_rebuild", False)),
                log_cb=_worker_log_cb,
                progress_callback=_on_neural_prog,
                should_stop_cb=_stop_check_cb,
                pause_check_cb=_pause_check_cb,
                on_pause_cb=_on_neural_pause,
                completed_keys=list(cp_tracker["completed_keys"]),
                phase_cb=_on_neural_phase,
            )
            if isinstance(ni_res, dict) and (ni_res.get("stopped") or _stop_check_cb()):
                cp_tracker["stopped_cooperatively"] = True
                _persist_checkpoint(
                    reason="stopped",
                    extra_completed_keys=list(ni_res.get("completed_keys") or []),
                )
            else:
                _on_neural_phase("hardware_probe", cp_tracker["done"], max(1, cp_tracker["total"]), "Refreshing hardware/neural status...")
                probe_system_hardware(force_refresh=True)
        elif job_type == "reconcile_downloads":
            from Core.library_reconciler import reconcile_downloads_with_checklist

            apply_rec = bool(payload.get("apply", False)) or (
                payload.get("dry_run") is not None and not bool(payload.get("dry_run"))
            )
            set_f_rec = str(payload.get("set_filter") or payload.get("set") or "").strip() or None
            include_rev_rec = bool(payload.get("include_reviewed", True))

            def _on_reconcile_prog(pinfo: dict):
                cp_tracker["done"] = int(pinfo.get("checked_rows") or 0)
                cp_tracker["total"] = max(1, int(pinfo.get("total_rows") or 1))
                cur_s = str(pinfo.get("current_set") or "")
                cp_tracker["current_item"] = cur_s or str(pinfo.get("phase") or "")
                if cur_s:
                    cp_tracker["batch_name"] = cur_s

            def _reconcile_pause_check() -> bool:
                if _pause_check_cb():
                    _persist_checkpoint(reason="paused")
                    return True
                return False

            rec_res = reconcile_downloads_with_checklist(
                checklist_path=CHECKLIST_PATH,
                ref_dir=REFERENCE_TEMPLATES_DIR,
                reviewed_dir=REVIEWED_CARDS_DIR if include_rev_rec else None,
                set_filter=set_f_rec,
                apply_fixes=apply_rec,
                log_cb=_worker_log_cb,
                progress_cb=_on_reconcile_prog,
                should_stop_cb=_stop_check_cb,
                pause_check_cb=_reconcile_pause_check,
            )
            if isinstance(rec_res, dict) and (rec_res.get("stopped") or _stop_check_cb()):
                cp_tracker["stopped_cooperatively"] = True
                _persist_checkpoint(reason="stopped")
        elif job_type == "commit_batches":
            import Core.database as _db_commit_mod
            from Core.config import BATCHES_DIR
            from Core.database import commit_batch_to_inventory_v2

            raw_b_names = payload.get("batch_names") or payload.get("batchNames") or (
                [payload.get("batch_name")] if payload.get("batch_name") else []
            )
            batch_names = [str(n).strip() for n in raw_b_names if str(n or "").strip()]
            move_imgs = bool(payload.get("move_images", payload.get("moveImages", True)))
            if not batch_names:
                raise RuntimeError("No batch name(s) provided to commit_batches worker.")

            if hasattr(_db_commit_mod, "commit_batches") and callable(_db_commit_mod.commit_batches):
                cards_done_cb = 0

                def _on_fast_commit_prog(c_i: int, t_i: int, rec: dict):
                    nonlocal cards_done_cb
                    cards_done_cb = max(cards_done_cb, int(c_i or 0))
                    tot_dyn = max(1, int(t_i or 1), cards_done_cb)
                    state_tracker["current"] = cards_done_cb
                    state_tracker["total"] = tot_dyn
                    state_tracker["completed_cards"] = cards_done_cb
                    state_tracker["total_cards"] = tot_dyn
                    sku_v = str((rec or {}).get("SKU") or "").strip()
                    if sku_v:
                        _record_completed_key(sku_v)
                    write_job_state(
                        "RUNNING",
                        job_type,
                        title,
                        current=cards_done_cb,
                        total=tot_dyn,
                        current_item=f"[{c_i}/{tot_dyn}] Committed SKU {sku_v} — {(rec or {}).get('Player', '')}",
                        start_epoch=start_ep,
                        pid=my_pid,
                        lane=target_lane,
                        completed_cards=cards_done_cb,
                        total_cards=tot_dyn,
                    )

                res_fast_commit = _call_cli_target_with_supported_kwargs(
                    _db_commit_mod.commit_batches,
                    batch_names,
                    move_images=move_imgs,
                    wait_phase2=bool(payload.get("wait_phase2", payload.get("waitPhase2", False))),
                    recalculate_sales_strategy=bool(
                        payload.get("recalculate_sales_strategy", payload.get("recalculateSalesStrategy", True))
                    ),
                    log_cb=_worker_log_cb,
                    progress_cb=_on_fast_commit_prog,
                )
                if not res_fast_commit.get("success"):
                    raise RuntimeError(str(res_fast_commit.get("error") or "commit_batches failed."))
                committed_cnt = int(res_fast_commit.get("committed_cards") or cards_done_cb or 0)
                state_tracker["current"] = max(1, committed_cnt)
                state_tracker["total"] = max(1, committed_cnt)
                state_tracker["completed_cards"] = committed_cnt
                state_tracker["total_cards"] = committed_cnt
                state_tracker["extra_fields"] = {
                    "archived": bool(res_fast_commit.get("archived", False)),
                    "archive_paths": res_fast_commit.get("archive_paths") or {},
                    "archive_warning": str(res_fast_commit.get("archive_warning") or ""),
                    "phase2_detached": bool(res_fast_commit.get("phase2_detached", False)),
                    "phase2_pid": int(res_fast_commit.get("phase2_pid") or 0),
                }
                _worker_log_cb(
                    f"🎉 Commit Complete (Two-Phase): Committed {committed_cnt:,} card(s) across "
                    f"{res_fast_commit.get('committed_batches', len(batch_names))} batch(es)!"
                )
                try:
                    s3_post = (
                        dict(res_fast_commit.get("stage3_grading"))
                        if isinstance(res_fast_commit.get("stage3_grading"), dict)
                        else None
                    )
                    if s3_post is None:
                        from Core.global_scan_queue import enqueue_committed_skus_for_stage3

                        s3_post = enqueue_committed_skus_for_stage3(
                            skus=res_fast_commit.get("skus") or [],
                            batch_name="Committed_Inventory",
                        )
                    state_tracker["extra_fields"]["stage3_grading"] = s3_post
                    if s3_post.get("enqueued"):
                        mode_s3 = "dormant (scan queue active)" if s3_post.get("dormant") else f"started ({s3_post.get('workers_started', 0)} worker(s))"
                        _worker_log_cb(f"📐 Stage-3 Post-Commit Pre-Grade queued {s3_post['enqueued']} SKU(s) -> {mode_s3}.")
                except Exception as _s3_exc:
                    _worker_log_cb(f"⚠️ Stage-3 Post-Commit trigger warning: {_s3_exc}")
            else:
                # Fallback to legacy per-batch commit loop
                valid_batches: list[tuple[str, Path, int]] = []
                total_cards_all = 0
                for bn in batch_names:
                    b_dir = BATCHES_DIR / bn
                    man_p = b_dir / "Batch_Inventory_Manifest.csv"
                    if not b_dir.exists() or not man_p.exists():
                        _worker_log_cb(f"⚠️ Skipping missing batch '{bn}' ({b_dir}).")
                        continue
                    try:
                        cnt_b = len(pd.read_csv(man_p, dtype=str, keep_default_na=False))
                    except Exception:
                        cnt_b = 1
                    valid_batches.append((bn, b_dir, max(1, cnt_b)))
                    total_cards_all += max(1, cnt_b)

                if not valid_batches:
                    raise RuntimeError("None of the selected batches have a valid Batch_Inventory_Manifest.csv.")

                total_batches_cnt = len(valid_batches)
                total_cards_all = max(1, total_cards_all)
                state_tracker["total"] = total_cards_all
                state_tracker["total_cards"] = total_cards_all
                cards_done_all = 0
                committed_batches_ok = 0
                commit_archived_all = True
                commit_archive_paths: list[dict] = []
                commit_archive_warnings: list[str] = []

                _worker_log_cb(
                    f"🎉 Starting Commit to Inventory across {total_batches_cnt} batch(es) "
                    f"({total_cards_all:,} total card(s) | move_and_archive={move_imgs})..."
                )

                for b_idx, (bn, b_dir, b_est) in enumerate(valid_batches, 1):
                    b_t0 = time.time()
                    batch_cards_done = 0

                    def _on_commit_card(c_i: int, t_i: int, rec: dict, _bn=bn, _bi=b_idx, _bt0=b_t0):
                        nonlocal cards_done_all, batch_cards_done
                        cards_done_all += 1
                        batch_cards_done = c_i
                        tot_dyn = max(total_cards_all, cards_done_all)
                        state_tracker["current"] = cards_done_all
                        state_tracker["completed_cards"] = cards_done_all
                        state_tracker["total_cards"] = tot_dyn

                        if c_i <= 3 or c_i % 25 == 0 or c_i == t_i:
                            line_c = (
                                f"[{c_i}/{t_i}] Moving SKU {rec.get('SKU','')} — {rec.get('Set','')} "
                                f"#{rec.get('Card Number','')} {rec.get('Player','')} [{rec.get('Subset','Base')}]"
                            )
                            append_job_log(f"  {line_c}", lane=target_lane, run_log_file=run_log_path)
                        else:
                            line_c = (
                                f"[{c_i}/{t_i}] SKU {rec.get('SKU','')} — {rec.get('Player','')} [{rec.get('Subset','Base')}]"
                            )

                        if c_i == 1 or c_i % 5 == 0 or c_i == t_i:
                            now_ep = time.time()
                            run_el = max(0.1, now_ep - start_ep)
                            b_el = max(0.1, now_ep - _bt0)
                            cps = round(cards_done_all / run_el, 3)
                            t1_eta = round((run_el / float(cards_done_all)) * max(0, tot_dyn - cards_done_all), 1)
                            t2_eta = round((b_el / float(max(1, c_i))) * max(0, t_i - c_i), 1)
                            write_job_state(
                                "RUNNING",
                                job_type,
                                title,
                                current=cards_done_all,
                                total=tot_dyn,
                                current_item=line_c,
                                start_epoch=start_ep,
                                pid=my_pid,
                                lane=target_lane,
                                sub_current=c_i,
                                sub_total=t_i,
                                sub_label=_bn,
                                sub_start_epoch=_bt0,
                                active_set_name=f"Batch {_bi}/{total_batches_cnt}: {_bn}",
                                set_index=_bi,
                                total_sets=total_batches_cnt,
                                completed_cards=cards_done_all,
                                total_cards=tot_dyn,
                                cards_per_sec=cps,
                                eta_override=t1_eta,
                                sub_eta_override=t2_eta,
                                percent_override=min(99.0, (float(cards_done_all) / float(tot_dyn)) * 96.0),
                            )

                    def _on_commit_log(msg_s: str, _bn=bn, _bi=b_idx, _bt0=b_t0, _btot=b_est):
                        append_job_log(str(msg_s), lane=target_lane, run_log_file=run_log_path)
                        now_ep = time.time()
                        run_el = max(0.1, now_ep - start_ep)
                        tot_dyn = max(total_cards_all, cards_done_all)
                        write_job_state(
                            "RUNNING",
                            job_type,
                            title,
                            current=cards_done_all,
                            total=tot_dyn,
                            current_item=str(msg_s).strip()[:175],
                            start_epoch=start_ep,
                            pid=my_pid,
                            lane=target_lane,
                            sub_current=min(_btot, batch_cards_done),
                            sub_total=_btot,
                            sub_label=_bn,
                            sub_start_epoch=_bt0,
                            active_set_name=f"Batch {_bi}/{total_batches_cnt}: {_bn}",
                            set_index=_bi,
                            total_sets=total_batches_cnt,
                            completed_cards=cards_done_all,
                            total_cards=tot_dyn,
                            cards_per_sec=round(cards_done_all / run_el, 3) if cards_done_all > 0 else 0.0,
                            percent_override=min(99.0, (float(cards_done_all) / float(tot_dyn)) * 98.0),
                        )

                    res_one = commit_batch_to_inventory_v2(
                        b_dir,
                        move_images_and_archive=move_imgs,
                        progress_callback=_on_commit_card,
                        log_cb=_on_commit_log,
                        recalculate_sales_strategy=False,
                    )
                    if res_one.get("success"):
                        committed_batches_ok += 1
                        if move_imgs and not res_one.get("archived", False):
                            commit_archived_all = False
                        if isinstance(res_one.get("archive_paths"), dict):
                            commit_archive_paths.append({"batch_name": bn, **res_one["archive_paths"]})
                        warn_one = str(res_one.get("archive_warning") or "").strip()
                        if warn_one:
                            commit_archive_warnings.append(f"{bn}: {warn_one}")
                            _worker_log_cb(f"⚠️ Archive Warning on '{bn}': {warn_one}")
                    else:
                        _worker_log_cb(f"⚠️ Failed committing batch '{bn}': {res_one.get('error')}")

                if committed_batches_ok == 0:
                    raise RuntimeError("No batches were successfully committed.")

                state_tracker["extra_fields"] = {
                    "archived": bool(move_imgs and commit_archived_all and not commit_archive_warnings),
                    "archive_paths": commit_archive_paths,
                    "archive_warning": "; ".join(commit_archive_warnings),
                }

                try:
                    from Core.sales_engine import recalculate_sales_strategy_from_cache
                    strat_res = recalculate_sales_strategy_from_cache(
                        save_inventory=True,
                        trigger_source="auto_on_commit",
                    )
                    _worker_log_cb(
                        f"📈 Auto-recalculated Sales Strategy: Unit COGS=${strat_res['summary'].get('overall_unit_cogs', 0.0):.2f} | "
                        f"Verified Market=${strat_res.get('total_verified_market_value', 0.0):,.2f} "
                        f"({strat_res.get('comped_cards_count', 0)} comped, {strat_res.get('uncomped_cards_count', 0)} uncomped) | "
                        f"Lots={strat_res.get('lots_count', 0)}"
                    )
                except Exception as strat_err:
                    _worker_log_cb(f"⚠️ Post-commit Sales Strategy recalculation skipped: {strat_err}")

                _worker_log_cb(
                    f"🎉 Commit Complete: Committed {cards_done_all:,} card(s) across {committed_batches_ok}/{total_batches_cnt} batch(es) to Inventory.csv!"
                )
        elif job_type == "grading_valuation_sale_prep":
            def _on_stage2_prog(c_i: int, t_i: int, rec: dict):
                sku_v = str((rec or {}).get("SKU") or "").strip()
                if sku_v:
                    _record_completed_key(sku_v)
                tot_eff = max(1, int(t_i or 1), int(c_i or 0))
                cp_tracker["done"] = int(c_i or 0)
                cp_tracker["total"] = tot_eff
                state_tracker["current"] = int(c_i or 0)
                state_tracker["total"] = tot_eff
                state_tracker["completed_cards"] = int(c_i or 0)
                state_tracker["total_cards"] = tot_eff
                msg_s2 = f"[{c_i}/{tot_eff}] Pre-Graded SKU {sku_v} — PSA {(rec or {}).get('Est_PSA', '')} / BGS {(rec or {}).get('Est_BGS', '')}"
                cp_tracker["current_item"] = msg_s2
                _worker_log_cb(msg_s2)
                _wait_if_paused_or_raise_stop()

            prep_res = run_grading_valuation_sale_prep_job(
                payload,
                log_cb=_worker_log_cb,
                progress_cb=_on_stage2_prog,
                stop_check_cb=_stop_check_cb,
            )
            state_tracker["extra_fields"] = dict(prep_res or {})
        elif job_type == "rebuild_feature_cache":
            _worker_log_cb("🧠 Rebuilding Reference Library & Collection lazy feature index cache (.pkl)...")
            index_set_templates_and_reviewed_cards(
                REFERENCE_TEMPLATES_DIR,
                REVIEWED_CARDS_DIR,
                force_rebuild=True,
                lazy_vectors=True,
                log_cb=_worker_log_cb,
            )
            _worker_log_cb("✅ Feature cache rebuild complete!")
        elif job_type == "rebuild_prototypes":
            from Core.prototype_composites import rebuild_prototype_composites

            raw_sets = payload.get("set_names")
            set_names_list = [str(s).strip() for s in raw_sets if str(s or "").strip()] if isinstance(raw_sets, list) else None
            inc_flag = bool(payload.get("incremental", True))
            _worker_log_cb(
                f"🧬 Rebuilding Zone-Decomposed Card & Parallel Composite Prototypes "
                f"(incremental={inc_flag}, sets={len(set_names_list) if set_names_list else 'ALL'})..."
            )

            def _on_proto_prog(cur_i: int, tot_i: int, msg: str = "") -> None:
                t_eff = max(1, int(tot_i or 1))
                c_eff = min(t_eff, max(0, int(cur_i or 0)))
                state_tracker["current"] = c_eff
                state_tracker["total"] = t_eff
                write_job_state(
                    "RUNNING",
                    job_type,
                    title,
                    current=c_eff,
                    total=t_eff,
                    current_item=msg or f"Building prototypes ({c_eff}/{t_eff})",
                    start_epoch=start_ep,
                    pid=my_pid,
                    lane=target_lane,
                )
                if msg:
                    _worker_log_cb(f"  {msg}")

            proto_res = rebuild_prototype_composites(
                set_names=set_names_list,
                incremental=inc_flag,
                progress_cb=_on_proto_prog,
            )
            state_tracker["extra_fields"] = dict(proto_res or {})
            _worker_log_cb(f"✅ Prototype composite rebuild complete: {proto_res}")
        elif job_type == "visual_db_sync":
            raw_sets = payload.get("set_names")
            set_names_list = [str(s).strip() for s in raw_sets if str(s or "").strip()] if isinstance(raw_sets, list) else None
            vs_res = run_incremental_visual_db_sync(
                set_names=set_names_list,
                reason=str(payload.get("reason") or "manual_sync"),
                log_cb=_worker_log_cb,
            )
            state_tracker["extra_fields"] = dict(vs_res or {})
        elif job_type == "deduplicate_tracked_sets":
            _worker_log_cb("🧹 Starting Tracked Sets & TCDB Directory Deduplication and Uniform Naming Cleanup...")
            deduplicate_tracked_sets_and_directory()
        elif job_type in (
            "tcdb_scrape",
            "tcdb_download_all_images",
            "tcdb_checklist_and_images",
            "tcdb_upgrade",
            "tcdb_missing_back",
            "tcdb_resume",
            "tcdb_checklist_scrape",
            "crawl_tcdb_directory",
        ) or (job_type == "repair_tcdb_directory" and bool(payload.get("fetch_missing_image_pct", False))):
            try:
                from Core.scraper_engine import initialize_configured_proxy

                init_px = initialize_configured_proxy(launch_local=True, reason=f"worker start ({job_type})")
                if init_px.get("attached"):
                    _worker_log_cb(f"🌐 [Proxy] Worker auto-attached profile: {init_px['profile'].get('display')}")
                elif init_px.get("all_quarantined"):
                    _worker_log_cb(
                        f"⏳ [Proxy] All configured proxies quarantined (earliest cooldown: {init_px.get('cooldown_eta_str')})"
                    )
            except Exception as _px_err:
                _worker_log_cb(f"⚠️ [Proxy] Worker proxy auto-init note: {_px_err}")

            if job_type == "tcdb_scrape":
                mode_scraping_pipeline(
                    target_queue=payload.get("target_queue"),
                    cooldown_seconds=int(payload.get("cooldown_seconds", 5)),
                    download_all_cataloged=True,
                    incremental=bool(payload.get("incremental", True)),
                    force_refresh=bool(payload.get("force_refresh", False)),
                )
                _run_incremental_prototype_hook_after_tcdb_scrape(job_type, payload, _worker_log_cb)
            elif job_type == "tcdb_download_all_images":
                raw_max = payload.get("max_cards_per_run", DEFAULT_MAX_CARDS_PER_RUN)
                max_cards = None if raw_max in (None, "", 0, "0") else int(raw_max)
                try:
                    mode_download_all_catalog_images(
                        target_queue=payload.get("target_queue"),
                        max_cards_per_run=max_cards,
                    )
                finally:
                    _run_incremental_prototype_hook_after_tcdb_scrape(job_type, payload, _worker_log_cb)
            elif job_type == "tcdb_checklist_and_images":
                from Core.scraper_engine import filter_sets_by_era_guardrail
                from Core.tcdb_directory import normalize_era_mode
                raw_tq = payload.get("target_queue") or payload.get("selected_tcdb_sets")
                eff_era = normalize_era_mode(
                    payload.get("era_mode"),
                    vintage_pre_1952=bool(payload.get("vintage_pre_1952", False)),
                    default="modern",
                )
                if isinstance(raw_tq, dict) and raw_tq:
                    filtered_tq, skipped_era = filter_sets_by_era_guardrail(
                        raw_tq,
                        era_mode=eff_era,
                        vintage_pre_1952=(eff_era == "pre_1952_vintage"),
                    )
                    if skipped_era:
                        _worker_log_cb(
                            f"🛡️ Era guardrail ({eff_era}) skipped {len(skipped_era)} set(s) in checklist+images queue."
                        )
                    raw_tq = filtered_tq
                try:
                    mode_checklist_and_images_card_by_card(
                        target_queue=raw_tq,
                        clean_slate_reset=bool(payload.get("clean_slate_reset", False)),
                        cooldown_seconds=int(payload.get("cooldown_seconds", 5)),
                        incremental=bool(payload.get("incremental", True)),
                        force_refresh=bool(payload.get("force_refresh", False)),
                    )
                finally:
                    _run_incremental_prototype_hook_after_tcdb_scrape(job_type, {**payload, "target_queue": raw_tq}, _worker_log_cb)
            elif job_type == "tcdb_upgrade":
                mode_image_update_pipeline(target_queue=payload.get("target_queue"))
                _run_incremental_prototype_hook_after_tcdb_scrape(job_type, payload, _worker_log_cb)
            elif job_type == "tcdb_missing_back":
                mode_missing_back_audit(target_queue=payload.get("target_queue"))
                _run_incremental_prototype_hook_after_tcdb_scrape(job_type, payload, _worker_log_cb)
            elif job_type == "tcdb_resume":
                resume_saved_run()
                _run_incremental_prototype_hook_after_tcdb_scrape(job_type, payload, _worker_log_cb)
            elif job_type == "tcdb_checklist_scrape":
                run_tcdb_checklist_pipeline(
                    selected_tcdb_sets=payload.get("selected_tcdb_sets"),
                    clean_slate_reset=bool(payload.get("clean_slate_reset", False)),
                    incremental=bool(payload.get("incremental", True)),
                    force_refresh=bool(payload.get("force_refresh", False)),
                    era_mode=str(payload.get("era_mode") or "modern"),
                    vintage_pre_1952=bool(payload.get("vintage_pre_1952", False)),
                )
            elif job_type == "crawl_tcdb_directory":
                eff_vintage = bool(payload.get("vintage_pre_1952", False)) or str(payload.get("era_mode") or "").strip().lower() == "pre_1952_vintage"
                default_sy = 1886 if eff_vintage else 2020
                default_ey = 1951 if eff_vintage else datetime.now().year
                crawl_tcdb_master_set_directory(
                    sports=payload.get("sports") or ["Baseball", "Football", "Basketball"],
                    start_year=int(payload.get("start_year", default_sy)),
                    end_year=int(payload.get("end_year", default_ey)),
                    fetch_set_image_pct=bool(payload.get("fetch_set_image_pct", True)),
                    max_image_pct_fetches=int(payload.get("max_image_pct_fetches", 150)),
                    era_mode="pre_1952_vintage" if eff_vintage else str(payload.get("era_mode") or "modern"),
                    vintage_pre_1952=eff_vintage,
                )
            elif job_type == "repair_tcdb_directory":
                repair_tcdb_set_directory(
                    fetch_missing_image_pct=bool(payload.get("fetch_missing_image_pct", False)),
                    max_live_fetches=int(payload.get("max_live_fetches", 120)),
                )
        elif job_type == "repair_checklists":
            repair_corrupted_checklists_and_processed_cards()
        elif job_type == "clean_reference_library":
            clean_reference_library_names(dry_run=bool(payload.get("dry_run", False)))
        elif job_type == "repair_tcdb_directory":
            repair_tcdb_set_directory(
                fetch_missing_image_pct=bool(payload.get("fetch_missing_image_pct", False)),
                max_live_fetches=int(payload.get("max_live_fetches", 120)),
            )
        elif job_type == "sync_set_library_status":
            sync_set_library_download_status(rebuild_master_checklist=True)
        elif job_type in ("price_cards", "refresh_market_valuations"):
            _worker_log_cb(f"💰 Initializing {title} ({job_type})...")
            val_mode = str(payload.get("mode") or "").strip()
            include_all_inv = bool(payload.get("include_all_inventory", False))
            bypass_ttl = bool(payload.get("bypass_ttl_cache", False))
            needs_reval_only = bool(payload.get("needs_revalue_only", False))
            unvalued_only = bool(payload.get("unvalued_only", False)) or str(payload.get("scope") or "").strip().lower() == "unvalued_only"
            force_refresh = bool(payload.get("force_refresh", False)) or bypass_ttl or (val_mode.lower() == "revalue_all")
            offline_only = bool(payload.get("offline_only", False)) or (
                "fetch_live_web_comps" in payload and not bool(payload.get("fetch_live_web_comps"))
            )
            set_filter = str(payload.get("set_filter") or payload.get("set_name") or "").strip()
            b_name_val = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_skus_val = payload.get("skus") if isinstance(payload.get("skus"), list) else (
                [payload["sku"]] if payload.get("sku") else None
            )
            skus_val = [str(s).strip() for s in (raw_skus_val or []) if str(s or "").strip()] or None
            rip_status_ovr = str(payload.get("rip_status") or payload.get("Rip_Status") or "").strip() or None
            apply_stack_val = bool(payload.get("apply_to_stack", True))

            if bool(payload.get("refresh_grading_tiers", False)) and not offline_only:
                try:
                    from Core.market_engine import GRADING_TIERS_CACHE_FILE
                    tiers_stale = True
                    if GRADING_TIERS_CACHE_FILE.is_file():
                        tiers_age = time.time() - GRADING_TIERS_CACHE_FILE.stat().st_mtime
                        tiers_stale = tiers_age > 21600.0
                    if tiers_stale:
                        _worker_log_cb("📊 Refreshing PSA/BGS grading tier turnaround cache...")
                        refresh_dugout_vault_grading_tiers()
                except Exception:
                    pass

            def _on_price_progress(c_i: int, t_i: int, msg: str = ""):
                cp_tracker["done"] = int(c_i)
                cp_tracker["total"] = max(1, int(t_i))
                if msg:
                    cp_tracker["current_item"] = str(msg)
                    _worker_log_cb(str(msg) if str(msg).startswith("[") else f"[{c_i}/{t_i}] {msg}")
                _wait_if_paused_or_raise_stop()

            wf_res = execute_valuation_pricing_workflow(
                target="batch" if b_name_val else str(payload.get("target") or "inventory"),
                batch_name=b_name_val,
                skus=skus_val,
                unvalued_only=unvalued_only,
                set_filter=set_filter,
                force_refresh=force_refresh,
                offline_only=offline_only,
                rip_status=rip_status_ovr,
                apply_to_stack=apply_stack_val,
                allow_neon_escalation=bool(payload.get("allow_neon_escalation", False)),
                manual_deep_ai=bool(payload.get("manual_deep_ai", False)),
                enable_auction_houses=bool(payload.get("enable_auction_houses", False)),
                enable_thesaurus=bool(payload.get("enable_thesaurus", True)),
                mode=val_mode,
                include_all_inventory=include_all_inv,
                bypass_ttl_cache=bypass_ttl,
                needs_revalue_only=needs_reval_only,
                progress_cb=_on_price_progress,
                log_cb=_worker_log_cb,
            )
            _worker_log_cb(
                f"✅ Valuation complete ({job_type}): priced {wf_res.get('total_cards', 0):,} card(s) "
                f"via {wf_res.get('deduped_queries', 0):,} stack-deduplicated comp query/queries | "
                f"Updated SKUs: {len(wf_res.get('updated_skus') or []):,}"
            )
        elif job_type == "comc_rss_sync":
            from Core.comc_rss_engine import sync_all_comc_rss_feeds

            _worker_log_cb("🏷️ Syncing tracked COMC RSS Level-1 checklist floor feeds...")
            raw_fids = payload.get("feed_ids") if isinstance(payload.get("feed_ids"), list) else None
            force_sync = bool(payload.get("force", False))

            def _on_comc_progress(c_i: int, t_i: int, msg: str = ""):
                cp_tracker["done"] = int(c_i)
                cp_tracker["total"] = max(1, int(t_i))
                if msg:
                    cp_tracker["current_item"] = str(msg)
                    _worker_log_cb(f"[{c_i}/{t_i}] COMC RSS: {msg}")
                _wait_if_paused_or_raise_stop()

            sync_res = sync_all_comc_rss_feeds(
                feed_ids=raw_fids,
                force=force_sync,
                progress_cb=_on_comc_progress,
            )
            _worker_log_cb(
                f"✅ COMC RSS sync complete: synced {sync_res.get('feeds_synced', 0)}/{sync_res.get('feeds_total', 0)} feed(s), "
                f"skipped {sync_res.get('feeds_skipped', 0)} (TTL), upserted {sync_res.get('total_upserted', 0)} floor(s)."
            )
        elif job_type == "comc_rss_discover":
            from Core.comc_rss_engine import discover_comc_feeds_for_tracked_sets

            _worker_log_cb("🔎 Auto-discovering COMC /SearchFeed feeds for tracked sets...")
            raw_sets = payload.get("set_names") if isinstance(payload.get("set_names"), list) else None
            force_disc = bool(payload.get("force", False))

            def _on_disc_progress(c_i: int, t_i: int, msg: str = ""):
                cp_tracker["done"] = int(c_i)
                cp_tracker["total"] = max(1, int(t_i))
                if msg:
                    cp_tracker["current_item"] = str(msg)
                    _worker_log_cb(f"[{c_i}/{t_i}] COMC Discover: {msg}")
                _wait_if_paused_or_raise_stop()

            disc_res = discover_comc_feeds_for_tracked_sets(
                set_names=raw_sets,
                force=force_disc,
                progress_cb=_on_disc_progress,
            )
            _worker_log_cb(
                f"✅ COMC auto-discovery complete: {disc_res.get('discovered_active', 0)} active, "
                f"{disc_res.get('awaiting_checklist', 0)} awaiting checklist, "
                f"{disc_res.get('awaiting_comc_listing', 0)} awaiting COMC listing."
            )
        elif job_type == "slab_squatch_etl":
            from Core.pack_odds_engine import DEFAULT_PENDING_REMINDER_HOURS, scan_and_ingest_slabsquatch_folder

            _worker_log_cb("📊 Scanning local & Google Drive SlabSquatch folders for spreadsheets & pending stubs...")
            etl_res = scan_and_ingest_slabsquatch_folder(
                imports_dir=payload.get("imports_dir"),
                gdrive_dir=payload.get("gdrive_dir"),
                include_gdrive=bool(payload.get("include_gdrive", True)),
                force=bool(payload.get("force", False)),
                pending_reminder_hours=float(payload.get("pending_reminder_hours") or DEFAULT_PENDING_REMINDER_HOURS),
            )
            _worker_log_cb(
                f"✅ SlabSquatch ETL complete: scanned {etl_res.get('files_scanned', 0)} file(s), "
                f"ingested {etl_res.get('files_ingested', 0)}, resolved {len(etl_res.get('pending_resolved') or [])} stub(s), "
                f"emitted {len(etl_res.get('pending_reminders') or [])} reminder(s)."
            )
        elif job_type == "thesaurus_refresh":
            from Core.player_thesaurus import refresh_player_benchmark_medians, refresh_player_thesaurus_from_records

            _worker_log_cb("🧬 Refreshing Position-Locked Player Comps Thesaurus & Benchmark Medians...")
            inv_df = load_inventory_df()
            recs = [r.to_dict() for _, r in inv_df.iterrows()] if (inv_df is not None and not inv_df.empty) else []
            th_res = refresh_player_thesaurus_from_records(recs)
            bm_res = refresh_player_benchmark_medians(recs)
            _worker_log_cb(
                f"✅ Thesaurus refresh complete: {th_res.get('clusters_written', 0)} player cluster(s), "
                f"{bm_res.get('benchmarks_written', 0)} benchmark median(s)."
            )
        elif job_type == "ai_disambiguate_batch":
            from Core.valuation_ai_pipeline import run_valuation_ai_pipeline

            inv_df = load_inventory_df()
            req_skus = {str(s).strip() for s in (payload.get("skus") or []) if str(s or "").strip()}
            rows_ai = inv_df[inv_df["SKU"].astype(str).str.strip().isin(req_skus)] if (req_skus and inv_df is not None and not inv_df.empty) else (inv_df.head(int(payload.get("limit") or 25)) if (inv_df is not None and not inv_df.empty) else pd.DataFrame())
            model_ai = str(payload.get("model_id") or "gemini-4-hydrogen").strip()
            tot_ai = max(1, len(rows_ai))
            done_ai = 0
            for idx_ai, (_, r_ai) in enumerate(rows_ai.iterrows(), 1):
                c_ai = r_ai.to_dict()
                res_ai = run_valuation_ai_pipeline(
                    c_ai,
                    model_id=model_ai,
                    manual_trigger=bool(payload.get("manual_trigger", False)),
                )
                if res_ai.get("status") == "completed":
                    done_ai += 1
                cp_tracker["done"] = idx_ai
                cp_tracker["total"] = tot_ai
                cp_tracker["current_item"] = f"[{idx_ai}/{tot_ai}] AI {model_ai}: {c_ai.get('Player', '')}"
                _wait_if_paused_or_raise_stop()
            _worker_log_cb(f"✅ AI Disambiguation Batch complete ({done_ai}/{tot_ai} completed via {model_ai}).")
        elif job_type == "batch_generate_listings":
            inv_df = load_inventory_df()
            curr_drafts = load_listing_drafts_df()
            existing_draft_skus = set(curr_drafts["SKU_or_Lot_ID"].astype(str).str.strip()) if not curr_drafts.empty else set()

            scope = str(payload.get("scope") or "for_sale").strip().lower()
            target_skus = set(str(s).strip() for s in (payload.get("skus") or []) if str(s).strip())
            set_filter = str(payload.get("set_name") or "").strip()
            batch_filter = str(payload.get("source_batch") or "").strip()
            content_opts = payload.get("content_options") if isinstance(payload.get("content_options"), dict) else None
            custom_set_blurb = str(payload.get("custom_set_blurb") or "").strip() or None
            force_web_ref = bool(payload.get("force_refresh_bio", False))
            platform_target = str(payload.get("platform") or "eBay & CollX").strip()

            if target_skus:
                rows_to_gen = inv_df[inv_df["SKU"].astype(str).isin(target_skus)].copy()
            else:
                rows_to_gen = inv_df[inv_df["Status"] != "Sold"].copy()
                if scope in ("for_sale", "unlisted", "missing_drafts"):
                    rows_to_gen = rows_to_gen[~rows_to_gen["Hold_Tag"].astype(str).str.contains("Personal Collection", case=False, na=False)]
                if scope == "unlisted":
                    rows_to_gen = rows_to_gen[rows_to_gen["Status"].astype(str).str.strip().str.lower() == "in stock"]
                elif scope == "missing_drafts":
                    rows_to_gen = rows_to_gen[~rows_to_gen["SKU"].astype(str).str.strip().isin(existing_draft_skus)]
                elif scope == "set" and set_filter and set_filter != "All Sets":
                    rows_to_gen = rows_to_gen[rows_to_gen["Set"].astype(str).str.strip() == set_filter]
                elif scope == "batch" and batch_filter and batch_filter != "All Batches":
                    rows_to_gen = rows_to_gen[rows_to_gen["Source_Batch"].astype(str).str.strip() == batch_filter]

            _worker_log_cb(
                f"✍️ Starting Scoped Batch Listing Writer (scope={scope}, cards={len(rows_to_gen):,}, platform={platform_target})..."
            )
            new_drafts = []
            tot_gen = max(1, len(rows_to_gen))
            for idx_g, (_, r) in enumerate(rows_to_gen.iterrows(), 1):
                c_dict = r.to_dict()
                sku_g = str(c_dict.get("SKU") or "").strip()
                if sku_g and sku_g in cp_tracker["completed_set"]:
                    continue
                copy_res = generate_card_listing_copy(
                    c_dict,
                    platform=platform_target,
                    force_web_refresh=force_web_ref,
                    content_options=content_opts,
                    custom_set_blurb=custom_set_blurb,
                )
                msg_g = f"[{idx_g}/{tot_gen}] Drafted SKU {sku_g} (${copy_res.get('Recommended_Price','')}) — {copy_res.get('SEO_Title_80Char','')}"
                _worker_log_cb(msg_g)
                new_drafts.append({
                    "Draft_ID": f"DRF-{c_dict.get('SKU')}",
                    "Listing_Type": "Single Card",
                    "SKU_or_Lot_ID": str(c_dict.get("SKU", "")),
                    "Set": str(c_dict.get("Set", "")),
                    "Subset": str(c_dict.get("Subset", "Base")),
                    "Card_Number": str(c_dict.get("Card Number", "")),
                    "Player_or_Bundle": str(c_dict.get("Player", "")),
                    "Team": str(c_dict.get("Team", "")),
                    "Quantity": "1",
                    "Recommended_Price": copy_res["Recommended_Price"],
                    "Platform_Target": platform_target,
                    "SEO_Title_80Char": copy_res["SEO_Title_80Char"],
                    "Description_Body": copy_res["Description_Body"],
                    "Front_File": str(c_dict.get("Front_File", "")),
                    "Back_File": str(c_dict.get("Back_File", "")),
                    "Created_At": datetime.now().strftime("%Y-%m-%d %H:%M"),
                })
                if sku_g:
                    _record_completed_key(sku_g)
                cp_tracker["done"] = len(cp_tracker["completed_keys"])
                cp_tracker["total"] = max(tot_gen, cp_tracker["done"])
                cp_tracker["current_item"] = msg_g

                def _flush_drafts_now():
                    nonlocal curr_drafts, new_drafts
                    if new_drafts:
                        nd_df = pd.DataFrame(new_drafts)
                        curr_drafts = save_listing_drafts_df(nd_df if curr_drafts.empty else pd.concat([curr_drafts, nd_df], ignore_index=True))
                        new_drafts = []

                if idx_g % 25 == 0 and new_drafts:
                    _flush_drafts_now()
                _wait_if_paused_or_raise_stop(on_flush_cb=_flush_drafts_now)
            if new_drafts:
                nd_df = pd.DataFrame(new_drafts)
                save_listing_drafts_df(nd_df if curr_drafts.empty else pd.concat([curr_drafts, nd_df], ignore_index=True))
            _worker_log_cb(f"✅ Completed Batch Listing Writer ({len(rows_to_gen):,} draft(s) saved to Listing_Drafts.csv).")
        else:
            raise ValueError(f"Unsupported background job_type: '{job_type}'")

        tot_p_fin, _sub_p_fin, p_ep_fin, _st_fin = _read_pause_accounting()
        total_el_s = compute_active_elapsed_seconds(
            "STOPPED" if (_stop_check_cb() or cp_tracker["stopped_cooperatively"]) else "COMPLETED",
            start_ep,
            now_epoch=time.time(),
            paused_at_epoch=p_ep_fin,
            total_paused_seconds=tot_p_fin,
        )
        el_m, el_sec = divmod(int(total_el_s), 60)
        el_h, el_m = divmod(el_m, 60)
        el_fmt = f"{el_h}:{el_m:02d}:{el_sec:02d}" if el_h > 0 else f"{el_m:02d}:{el_sec:02d}"
        if _stop_check_cb() or cp_tracker["stopped_cooperatively"]:
            if not cp_tracker["checkpoint_saved"]:
                _persist_checkpoint(reason="stopped")
            write_job_state(
                "STOPPED",
                job_type,
                title,
                current=max(int(state_tracker["current"] or 0), int(cp_tracker["done"] or 0)),
                total=max(1, int(state_tracker["total"] or 1), int(cp_tracker["total"] or 1)),
                current_item="Stopped by user (checkpoint saved).",
                start_epoch=start_ep,
                pid=0,
                lane=target_lane,
                completed_cards=int(state_tracker.get("completed_cards") or 0),
                total_cards=int(state_tracker.get("total_cards") or 0),
                total_paused_seconds=tot_p_fin,
                extra_fields=state_tracker.get("extra_fields") if isinstance(state_tracker.get("extra_fields"), dict) else None,
            )
            append_job_log(f"🛑 Job stopped cooperatively ({title}, PID {my_pid}) after {el_fmt}.", lane=target_lane, run_log_file=run_log_path)
            _safe_log_worker_event(
                "STOPPED",
                lane=target_lane,
                job_type=job_type,
                pid=my_pid,
                details={"title": title, "elapsed_seconds": total_el_s, "checkpoint_id": active_checkpoint_id},
            )
        else:
            mark_checkpoint_completed(active_checkpoint_id, logs_dir=LOGS_DIR)
            write_job_state(
                "COMPLETED",
                job_type,
                title,
                current=state_tracker["total"],
                total=state_tracker["total"],
                current_item=f"Completed in {el_fmt}!",
                start_epoch=start_ep,
                pid=0,
                lane=target_lane,
                completed_cards=int(state_tracker.get("completed_cards") or 0),
                total_cards=int(state_tracker.get("total_cards") or 0),
                total_paused_seconds=tot_p_fin,
                extra_fields=state_tracker.get("extra_fields") if isinstance(state_tracker.get("extra_fields"), dict) else None,
            )
            append_job_log(f"FINISHED [OK]: {title} (PID {my_pid}) | Elapsed: {el_fmt} ({total_el_s}s).", lane=target_lane, run_log_file=run_log_path)
            _safe_log_worker_event(
                "COMPLETED",
                lane=target_lane,
                job_type=job_type,
                pid=my_pid,
                details={"title": title, "elapsed_seconds": total_el_s},
            )
    except _CooperativeJobStop:
        if not cp_tracker["checkpoint_saved"]:
            _persist_checkpoint(reason="stopped")
        tot_p_stop, _sub_p_stop, p_ep_stop, _st_stop = _read_pause_accounting()
        total_el_s = compute_active_elapsed_seconds(
            "STOPPED",
            start_ep,
            now_epoch=time.time(),
            paused_at_epoch=p_ep_stop,
            total_paused_seconds=tot_p_stop,
        )
        el_m, el_sec = divmod(int(total_el_s), 60)
        el_h, el_m = divmod(el_m, 60)
        el_fmt = f"{el_h}:{el_m:02d}:{el_sec:02d}" if el_h > 0 else f"{el_m:02d}:{el_sec:02d}"
        write_job_state(
            "STOPPED",
            job_type,
            title,
            current=max(int(state_tracker["current"] or 0), int(cp_tracker["done"] or 0)),
            total=max(1, int(state_tracker["total"] or 1), int(cp_tracker["total"] or 1)),
            current_item="Stopped by user (checkpoint saved).",
            start_epoch=start_ep,
            pid=0,
            lane=target_lane,
            completed_cards=int(state_tracker.get("completed_cards") or 0),
            total_cards=int(state_tracker.get("total_cards") or 0),
        )
        append_job_log(f"🛑 Job stopped cooperatively ({title}, PID {my_pid}) after {el_fmt} — checkpoint saved ({active_checkpoint_id}).", lane=target_lane, run_log_file=run_log_path)
        _safe_log_worker_event(
            "STOPPED",
            lane=target_lane,
            job_type=job_type,
            pid=my_pid,
            details={"title": title, "elapsed_seconds": total_el_s, "checkpoint_id": active_checkpoint_id},
        )
    except CloudflareEdgeBlockPaused as cf_pause:
        try:
            if not (get_live_scraper_monitor_meta() or {}).get("cloudflare_captcha_needed"):
                mark_cloudflare_action_required(reason=str(cf_pause), emit_log=False)
        except Exception:
            pass
        try:
            _persist_checkpoint(reason="cloudflare_paused", current_item_override=str(cf_pause))
        except Exception:
            pass
        append_job_log(f"⏸️ PAUSED SAFELY: {cf_pause}", lane=target_lane, run_log_file=run_log_path)
        _safe_log_worker_event(
            "CLOUDFLARE_PAUSED",
            lane=target_lane,
            job_type=job_type,
            pid=my_pid,
            details={"reason": str(cf_pause)},
        )
        write_job_state(
            "PAUSED",
            job_type,
            title,
            current=state_tracker["current"],
            total=state_tracker["total"],
            current_item=str(cf_pause),
            start_epoch=start_ep,
            pid=0,
            lane=target_lane,
            completed_cards=int(state_tracker.get("completed_cards") or 0),
            total_cards=int(state_tracker.get("total_cards") or 0),
            pause_reason=str(cf_pause),
        )
    except Exception as e:
        tb_str = traceback.format_exc()
        append_job_log(f"ERROR [EXCEPTION]: {e}\n{tb_str}", lane=target_lane, run_log_file=run_log_path)
        _safe_log_backend_exception(f"worker:{target_lane}:{job_type}", exc=e, tb_str=tb_str)
        _safe_log_worker_event(
            "FAILED",
            lane=target_lane,
            job_type=job_type,
            pid=my_pid,
            details={"title": title, "error": str(e)[:600]},
        )
        write_job_state("FAILED", job_type, title, current=state_tracker["current"], total=state_tracker["total"], current_item=f"Error: {e}", start_epoch=start_ep, pid=0, error_msg=str(e), lane=target_lane)
    finally:
        try:
            from Core.idle_governor import notify_foreground_job_finish

            notify_foreground_job_finish(f"{target_lane}:{job_type}:{my_pid}", job_type=job_type)
        except Exception:
            pass
        was_stopped = _stop_check_cb() or bool(cp_tracker.get("stopped_cooperatively"))
        _hb_stop.set()
        release_gpu_worker_slot()
        set_log_callback(None)
        set_progress_callback(None)
        set_stop_check_callback(None)
        set_pause_check_callback(None)
        set_pause_state_callback(None)
        _clear_lane_stop_file(target_lane)
        try:
            get_lane_pause_file(target_lane).unlink(missing_ok=True)
        except Exception:
            pass
        try:
            get_lane_meta_file(target_lane).unlink(missing_ok=True)
        except Exception:
            pass
        base_lane = base_lane_from_slot(target_lane)
        if not was_stopped:
            promote_next_queued_job(base_lane, run_log_path=run_log_path)
        _ACTIVE_WORKER_CONTEXT["lane"] = ""
        _ACTIVE_WORKER_CONTEXT["job_type"] = ""
        _ACTIVE_WORKER_CONTEXT["pid"] = 0
        if _bg_tee_stream is not None:
            try:
                _bg_tee_stream.flush_pending_buffer()
            except Exception:
                pass
        if _bg_redirect_fh is not None:
            try:
                _bg_redirect_fh.flush()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="Tabulas Card Management Hub CLI & Background Worker")
    parser.add_argument("--version", "--check-versions", action="store_true", dest="check_versions")
    parser.add_argument("--bg-job", type=str)
    parser.add_argument("--bg-idle-micro-task", action="store_true")
    parser.add_argument("--task-id", type=str, default="")
    parser.add_argument("--manual-override", action="store_true")
    parser.add_argument("--startup-maintenance", action="store_true")
    parser.add_argument("--bg-shutdown-log-sync", action="store_true")
    parser.add_argument("--auto-scrape", action="store_true")
    parser.add_argument("--download-all-images", action="store_true")
    parser.add_argument("--auto-upgrade", action="store_true")
    parser.add_argument("--auto-checklists", action="store_true")
    parser.add_argument("--sync-library-status", action="store_true")
    parser.add_argument("--auto-directory", action="store_true")
    parser.add_argument("--auto-market", action="store_true")
    parser.add_argument("--unvalued-only", action="store_true")
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--set-filter", type=str, default="")
    parser.add_argument("--stale-days", type=int, default=None)
    parser.add_argument("--process-scans", "--ingest", action="store_true", dest="process_scans")
    parser.add_argument("--no-uniform-crop", action="store_true", dest="no_uniform_crop")
    parser.add_argument("--migrate-raw-originals", action="store_true", dest="migrate_raw_originals")
    parser.add_argument("--apply", action="store_true", dest="apply_changes")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if len(sys.argv) > 1 and not args.bg_job:
        _safe_log_master_event("CLI", f"CLI invoked: {' '.join(sys.argv[1:])}")

    if args.check_versions:
        print(f"=== Tabulas Card Management Hub — Release {APP_RELEASE_VERSION} ({APP_RELEASE_STAGE}) ===")
        for r in inspect_all_module_versions():
            print(f"  {r['Status']:<22} | {r['Module']:<24} | Loaded: {r['Loaded Version']:<15} | Disk: {r['Disk Version']:<15}")
        return
    if args.bg_job:
        run_background_job_from_file(Path(args.bg_job))
        return
    if args.bg_idle_micro_task:
        from Core.idle_governor import run_next_micro_chunk

        res_idle = run_next_micro_chunk(
            task_id=str(args.task_id or "").strip(),
            manual_override=bool(args.manual_override),
        )
        print(json.dumps(res_idle))
        return
    if args.bg_shutdown_log_sync:
        from Core.log_digest import run_daily_log_digest
        from Core.settings_backup import sync_daily_logs_to_gdrive

        try:
            run_daily_log_digest(mode="today", sync_to_gdrive=False, force=True)
        except Exception:
            pass
        try:
            sync_daily_logs_to_gdrive()
        except Exception:
            pass
        return
    if args.startup_maintenance:
        res = run_startup_maintenance()
        print(f"[System Maintenance] {res['message']}")
        return
    if args.auto_checklists:
        run_tcdb_checklist_pipeline()
        return
    if args.download_all_images:
        mode_download_all_catalog_images()
        return
    if args.auto_scrape:
        mode_scraping_pipeline()
        return
    if args.auto_upgrade:
        mode_image_update_pipeline()
        return
    if args.sync_library_status:
        sync_set_library_download_status(rebuild_master_checklist=True)
        return
    if args.auto_directory:
        crawl_tcdb_master_set_directory()
        return
    if args.auto_market:
        execute_valuation_pricing_workflow(
            target="inventory",
            unvalued_only=bool(args.unvalued_only),
            force_refresh=bool(args.force_refresh),
            set_filter=str(args.set_filter or "").strip(),
            offline_only=False,
            log_cb=lambda m: print(f"[Valuation] {m}"),
        )
        return
    if args.process_scans:
        discovered = discover_incoming_scan_batches()
        if not discovered:
            print("[Scan Ingest] No unarchived scanner batches found in Incoming_Scans.")
            return
        root_df, parallels_map, ordinary_roots, print_run_map = load_master_checklist(CHECKLIST_PATH)
        template_catalog, reviewed_by_card, reviewed_parallels = index_set_templates_and_reviewed_cards(
            REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR
        )
        for batch_obj in discovered:
            if batch_obj.orphan_files:
                print(
                    f"[Scan Ingest] Warning: '{batch_obj.batch_name}' has {len(batch_obj.orphan_files)} orphan scan file(s) skipped: "
                    + ", ".join(f"{o.path.name} ({o.reason})" for o in batch_obj.orphan_files[:5])
                )
            if batch_obj.total_card_units == 0:
                print(f"[Scan Ingest] Skipping '{batch_obj.batch_name}' (0 paired card units).")
                continue
            badges_str = f" [{', '.join(batch_obj.holder_badges)}]" if batch_obj.holder_badges else ""
            print(
                f"[Scan Ingest] Processing '{batch_obj.batch_name}' ({batch_obj.total_card_units} card units: "
                f"{batch_obj.png_pair_count} PNG pairs, {batch_obj.jpg_pair_count} JPG pairs, {batch_obj.pdf_unit_count} PDFs{badges_str})..."
            )
            process_scan_batch(
                batch_name=batch_obj.batch_name,
                source_folder=batch_obj.folder_path,
                card_units=batch_obj.card_units,
                pdf_files=batch_obj.pdf_files,
                root_df=root_df,
                parallels_map=parallels_map,
                ordinary_roots=ordinary_roots,
                print_run_map=print_run_map,
                template_catalog=template_catalog,
                reviewed_by_card=reviewed_by_card,
                reviewed_parallels=reviewed_parallels,
                apply_uniform_crop=(
                    False
                    if getattr(args, "no_uniform_crop", False)
                    else bool(RUNTIME_CONFIG.get("batch_apply_uniform_crop", True))
                ),
            )
        return
    if args.migrate_raw_originals:
        from Core.image_deskew import migrate_legacy_raw_originals_to_archive

        res_mig = migrate_legacy_raw_originals_to_archive(dry_run=not bool(args.apply_changes))
        print(json.dumps(res_mig, indent=2))
        return
    if args.resume:
        resume_saved_run()
        return

    parser.print_help()
    print("\nTip: Launch the Tabulas Card Management Hub desktop app via `python App/launch_tabulas_hub.py`.")


if __name__ == "__main__":
    main()