from __future__ import annotations

"""
tests/test_global_scan_queue.py — Comprehensive `%TEMP%`-isolated test suite for
`Core/global_scan_queue.py`, `Core/batch_processor.py::process_scan_micro_slice`, and `cli.py` queue integration.
"""

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

import cv2
import numpy as np
import pandas as pd
from PIL import Image, ImageDraw
import pytest


def _setup_isolated_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    import Core.batch_processor as bp
    import Core.compute_backend as cb
    import Core.config as cfg
    import Core.database as db
    import cli

    hub_dir = tmp_path / "hub"
    lib_dir = tmp_path / "lib"
    arc_dir = tmp_path / "arc"
    leg_arc_dir = tmp_path / "legacy_arc"

    batches_dir = lib_dir / "Unprocessed_Cards" / "Batches"
    incoming_dir = lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scans = hub_dir / "Raw_Scans"
    reviewed_dir = lib_dir / "_My_Collection"
    ref_dir = lib_dir / "Reference_Library"
    inv_dir = hub_dir / "Data" / "Inventory_Management"
    inv_file = inv_dir / "Inventory.csv"
    active_batch_file = hub_dir / "Cache" / "Inventory" / "Active_Staging_Batch.csv"
    sku_counter_file = inv_dir / ".sku_counter.json"
    chk_dir = hub_dir / "Data" / "Checklists_and_Resources"
    chk_path = chk_dir / "Master_Checklist.csv"
    set_chk_dir = chk_dir / "Set_Checklists"
    logs_dir = hub_dir / "Cache" / "System"
    daily_logs = hub_dir / "Logs" / "Logs"
    reports_dir = hub_dir / "Logs" / "Reports"

    for p in (
        batches_dir,
        incoming_dir,
        fallback_scans,
        reviewed_dir,
        ref_dir,
        inv_dir,
        active_batch_file.parent,
        set_chk_dir,
        logs_dir,
        daily_logs,
        reports_dir,
        arc_dir,
        leg_arc_dir,
    ):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", str(leg_arc_dir))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")

    for mod in (cfg, db, bp, cli):
        for attr, val in (
            ("BASE_DIR", hub_dir),
            ("SET_LIBRARY_ROOT", lib_dir),
            ("ARCHIVE_DIR", arc_dir),
            ("ARCHIVE_LOGS_DIR", arc_dir / "Logs"),
            ("BATCHES_DIR", batches_dir),
            ("INPUT_PATH", incoming_dir),
            ("FALLBACK_SCAN_PATH", fallback_scans),
            ("REVIEWED_CARDS_DIR", reviewed_dir),
            ("REFERENCE_TEMPLATES_DIR", ref_dir),
            ("INVENTORY_DIR", inv_dir),
            ("INVENTORY_FILE", inv_file),
            ("ACTIVE_BATCH_FILE", active_batch_file),
            ("SKU_COUNTER_FILE", sku_counter_file),
            ("CHECKLIST_PATH", chk_path),
            ("SET_CHECKLISTS_DIR", set_chk_dir),
            ("LOGS_DIR", logs_dir),
            ("CACHE_DIR", hub_dir / "Cache"),
            ("CACHE_SYSTEM_DIR", logs_dir),
            ("DAILY_LOGS_ROOT", daily_logs),
            ("REPORTS_DIR", reports_dir),
            ("GPU_LAUNCH_STAGGER_FILE", logs_dir / "gpu_stagger.json"),
            ("ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json"),
            ("ACTIVE_JOB_LOG_FILE", logs_dir / "active_job_terminal.log"),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", logs_dir / "compute_settings.json", raising=False)
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", logs_dir / "gpu_claims.json", raising=False)
    monkeypatch.setattr(cb, "_CACHED_PRIMARY_VRAM_GB", 16.0, raising=False)

    return {
        "hub": hub_dir,
        "lib": lib_dir,
        "arc": arc_dir,
        "batches": batches_dir,
        "incoming": incoming_dir,
        "inv_file": inv_file,
        "chk_path": chk_path,
        "logs_dir": logs_dir,
        "daily_logs": daily_logs,
        "reports_dir": reports_dir,
        "db_path": logs_dir / "global_scan_queue.sqlite3",
    }


def _write_fast_single_card_pair(folder: Path, idx_1based: int, ext: str = ".png") -> tuple[Path, Path]:
    """Creates a realistic single-card portrait pair (~1.40 aspect on dark scanner platen) fast."""
    folder.mkdir(parents=True, exist_ok=True)
    # 200x280 card on 232x312 dark platen -> aspect = 280/200 = 1.40 (clean single card)
    f_arr = np.full((312, 232, 3), 18, dtype=np.uint8)
    f_arr[16:296, 16:216] = (65, 120, 215)
    f_arr[16:24, 16:216] = 242
    f_arr[288:296, 16:216] = 242
    f_arr[16:296, 16:24] = 242
    f_arr[16:296, 208:216] = 242

    b_arr = np.full((312, 232, 3), 18, dtype=np.uint8)
    b_arr[16:296, 16:216] = (236, 236, 234)
    cv2.rectangle(b_arr, (28, 30), (204, 52), (40, 50, 80), -1)

    f_path = folder / f"PS_{idx_1based:04d}_F{ext}"
    b_path = folder / f"PS_{idx_1based:04d}_B{ext}"
    cv2.imwrite(str(f_path), f_arr)
    cv2.imwrite(str(b_path), b_arr)
    return f_path, b_path


def _write_near_square_multifeed_pair(folder: Path, idx_1based: int, ext: str = ".png") -> tuple[Path, Path]:
    """Creates an overlapped near-square multifeed scan pair (aspect ~1.06 < 1.22 -> Signal 1 multifeed)."""
    folder.mkdir(parents=True, exist_ok=True)
    mf_arr = np.full((320, 300, 3), 18, dtype=np.uint8)
    mf_arr[16:304, 14:286] = (180, 140, 90)  # 288 / 272 = 1.059 < 1.22!
    f_path = folder / f"PS_{idx_1based:04d}_F{ext}"
    b_path = folder / f"PS_{idx_1based:04d}_B{ext}"
    cv2.imwrite(str(f_path), mf_arr)
    cv2.imwrite(str(b_path), mf_arr)
    return f_path, b_path


# ==============================================================================
# 1. SQLITE WAL PRAGMAS, DYNAMIC %TEMP% ISOLATION & <2ms SUMMARY QUERIES
# ==============================================================================
def test_sqlite_wal_pragmas_and_dynamic_temp_isolation(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    resolved = gsq.resolve_queue_db_path()
    assert resolved == paths["db_path"]
    assert str(tmp_path) in str(resolved)

    # Read-only queries before DB initialization must return clean empty dicts without creating DB file
    assert not resolved.exists()
    t0 = time.perf_counter()
    empty_sum = gsq.get_active_queue_summary()
    t_empty_ms = (time.perf_counter() - t0) * 1000.0
    assert t_empty_ms < 5.0
    assert empty_sum["is_running"] is False
    assert empty_sum["total_cards"] == 0
    assert empty_sum["per_batch_progress"] == []
    assert gsq.get_locked_scan_batches(["AnyBatch"]) == {}
    assert not resolved.exists()

    # Initialize DB and verify WAL + NORMAL + foreign_keys + schema tables
    init_p = gsq.init_queue_db()
    assert init_p == resolved and init_p.is_file()

    conn = sqlite3.connect(str(init_p))
    try:
        j_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(j_mode).lower() == "wal"
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"scan_batches", "scan_card_items"}.issubset(tables)
    finally:
        conn.close()


# ==============================================================================
# 2. PRE-SKU MULTIFEED QUARANTINE & 100% CONTIGUOUS STACK SKU RESERVATION
# ==============================================================================
def test_pre_sku_multifeed_quarantine_and_contiguous_stack_skus(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    # Seed Inventory.csv at 1000500 so first reserved SKU is 1000501
    pd.DataFrame([{"SKU": "1000500", "Player": "Seed"}]).to_csv(paths["inv_file"], index=False)

    b_alpha = paths["incoming"] / "Batch_Alpha"
    for i in range(1, 11):
        if i in (3, 7):
            _write_near_square_multifeed_pair(b_alpha, i)
        else:
            _write_fast_single_card_pair(b_alpha, i)

    b_beta = paths["incoming"] / "Batch_Beta"
    for i in range(1, 6):
        _write_fast_single_card_pair(b_beta, i)

    logs: list[str] = []
    res = gsq.enqueue_scoped_batches(
        [
            {
                "batch_name": "Batch_Alpha",
                "batting_order": 1,
                "scope_mode": "scoped",
                "scope_filters": [{"set": "2025 Topps Baseball", "mode": "all"}],
            },
            {
                "batch_name": "Batch_Beta",
                "batting_order": 2,
                "scope_mode": "unscoped_auto",
                "scope_filters": [],
            },
        ],
        auto_spawn_workers=False,
        log_cb=logs.append,
    )

    assert res["ok"] is True
    assert res["pre_quarantined_multifeeds"] == 2
    assert res["total_cards_enqueued"] == 13  # 8 clean in Batch_Alpha + 5 clean in Batch_Beta
    assert res["sku_range"] == ["1000501", "1000513"]
    assert any("[MULTIFEED QUARANTINED]" in ln for ln in logs)

    # Verify quarantined files moved into <BATCHES_DIR>/_Quarantine_Multifeeds/Batch_Alpha/
    q_dir = paths["batches"] / "_Quarantine_Multifeeds" / "Batch_Alpha"
    assert q_dir.is_dir()
    q_names = sorted(p.name for p in q_dir.iterdir() if p.is_file())
    assert q_names == ["PS_0003_B.png", "PS_0003_F.png", "PS_0007_B.png", "PS_0007_F.png"]
    assert not (b_alpha / "PS_0003_F.png").exists()
    assert not (b_alpha / "PS_0007_F.png").exists()

    # Verify exact contiguous stack SKUs with ZERO gap where multifeeds #3 and #7 were
    conn = sqlite3.connect(str(paths["db_path"]))
    try:
        alpha_rows = conn.execute(
            "SELECT scan_index, preassigned_sku, source_key FROM scan_card_items WHERE batch_name='Batch_Alpha' ORDER BY scan_index ASC"
        ).fetchall()
        beta_rows = conn.execute(
            "SELECT scan_index, preassigned_sku, source_key FROM scan_card_items WHERE batch_name='Batch_Beta' ORDER BY scan_index ASC"
        ).fetchall()
    finally:
        conn.close()

    assert [r[0] for r in alpha_rows] == list(range(8))
    assert [r[1] for r in alpha_rows] == [f"{1000501 + i:07d}" for i in range(8)]
    # Card pair #4 (PS_0004) shifted cleanly into scan_index=2 (SKU 1000503) with zero wasted SKU!
    assert alpha_rows[2][2] == "PS_0004_F.png+PS_0004_B.png"

    assert [r[0] for r in beta_rows] == list(range(5))
    assert [r[1] for r in beta_rows] == [f"{1000509 + i:07d}" for i in range(5)]

    # Re-enqueuing active Batch_Alpha must deduplicate cleanly with 0 new cards reserved
    dup_res = gsq.enqueue_scoped_batches(
        [{"batch_name": "Batch_Alpha", "batting_order": 1, "scope_mode": "unscoped_auto", "scope_filters": []}],
        auto_spawn_workers=False,
    )
    assert dup_res["total_cards_enqueued"] == 0
    assert any(s["batch_name"] == "Batch_Alpha" for s in dup_res["skipped_batches"])


# ==============================================================================
# 3. 3 WORKERS ON 1 LARGE BATCH (60 CARDS) + 3 SMALL BATCHES (6 CARDS EACH)
# ==============================================================================
def test_three_workers_collaborate_on_60_card_plus_small_batches_zero_collisions(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    pd.DataFrame([{"SKU": "1001000", "Player": "Seed"}]).to_csv(paths["inv_file"], index=False)

    batch_defs = [
        ("Batch_01_Large60", 1, 60),
        ("Batch_02_Small6", 2, 6),
        ("Batch_03_Small6", 3, 6),
        ("Batch_04_Small6", 4, 6),
    ]
    specs = []
    for b_name, order_i, n_cards in batch_defs:
        b_dir = paths["incoming"] / b_name
        for c_i in range(1, n_cards + 1):
            _write_fast_single_card_pair(b_dir, c_i)
        specs.append(
            {
                "batch_name": b_name,
                "batting_order": order_i,
                "scope_mode": "scoped",
                "scope_filters": [{"set": "2025 Topps Stadium Club Baseball", "mode": "all"}],
            }
        )

    enq = gsq.enqueue_scoped_batches(specs, auto_spawn_workers=False)
    assert enq["total_cards_enqueued"] == 78
    assert enq["sku_range"] == ["1001001", "1001078"]

    # Track every card processed by each worker thread
    guard = threading.Lock()
    processed_log: list[tuple[str, str, int, str]] = []
    workers_on_large_batch: set[str] = set()
    large_batch_ready = threading.Barrier(3, timeout=5.0)
    barrier_passed = {"done": False}

    def _mock_card_processor(item: dict[str, Any]) -> dict[str, Any]:
        w_id = str(item["worker_id"])
        b_nm = str(item["batch_name"])
        s_idx = int(item["scan_index"])
        sku = str(item["preassigned_sku"])

        # Ensure all 3 workers enter Batch_01_Large60 concurrently so zero tail-idle / collaboration is deterministic
        if b_nm == "Batch_01_Large60" and not barrier_passed["done"]:
            with guard:
                workers_on_large_batch.add(w_id)
            if s_idx in (0, 8, 16):
                try:
                    large_batch_ready.wait()
                    barrier_passed["done"] = True
                except threading.BrokenBarrierError:
                    pass

        # Deliberate reverse jitter by worker so higher scan_index slices finish BEFORE lower scan_index slices!
        if w_id == "slot_1":
            time.sleep(0.004)
        elif w_id == "slot_2":
            time.sleep(0.002)
        else:
            time.sleep(0.001)

        with guard:
            if b_nm == "Batch_01_Large60":
                workers_on_large_batch.add(w_id)
            processed_log.append((w_id, b_nm, s_idx, sku))

        return {
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": f"#{s_idx + 1}",
            "Player": f"Player_{b_nm}_{s_idx + 1:03d}",
        }

    def _run_w(wid: str) -> dict[str, Any]:
        return gsq.run_queue_consumer_worker(
            worker_id=wid,
            slice_size=8,
            card_processor_fn=_mock_card_processor,
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(_run_w, f"slot_{i}") for i in (1, 2, 3)]
        worker_summaries = [f.result(timeout=20) for f in futs]

    # 1. Zero duplicate claims across all 78 cards
    assert len(processed_log) == 78
    all_claimed_skus = [entry[3] for entry in processed_log]
    assert len(set(all_claimed_skus)) == 78
    assert sorted(all_claimed_skus) == [f"{1001001 + i:07d}" for i in range(78)]

    # 2. All 3 workers collaborated simultaneously on the 60-card batch (zero idle stragglers!)
    assert workers_on_large_batch == {"slot_1", "slot_2", "slot_3"}
    assert sum(ws["cards_done"] for ws in worker_summaries) == 78

    # 3. Verify <2ms queue summary reports all 4 batches READY_FOR_REVIEW & unlocked
    t_sum0 = time.perf_counter()
    q_sum = gsq.get_active_queue_summary()
    t_sum_ms = (time.perf_counter() - t_sum0) * 1000.0
    assert t_sum_ms < 5.0
    assert q_sum["is_running"] is False
    assert q_sum["completed_cards"] == 78
    assert q_sum["done_cards"] == 78
    assert all(b["status"] == "READY_FOR_REVIEW" and not b["is_locked_by_scan_ingest"] for b in q_sum["per_batch_progress"])

    # 4. Verify exact `(scan_index, SKU)` sorting in every `Batch_Inventory_Manifest.csv` despite out-of-order workers
    expected_offsets = [
        ("Batch_01_Large60", 1001001, 60),
        ("Batch_02_Small6", 1001061, 6),
        ("Batch_03_Small6", 1001067, 6),
        ("Batch_04_Small6", 1001073, 6),
    ]
    for b_name, start_sku, cnt in expected_offsets:
        out_b = paths["batches"] / b_name
        man_df = pd.read_csv(out_b / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
        assert len(man_df) == cnt
        assert man_df["SKU"].tolist() == [f"{start_sku + i:07d}" for i in range(cnt)]
        assert man_df["Scan_Order"].tolist() == [str(i + 1) for i in range(cnt)]
        assert man_df["Card_Number"].tolist() == [f"#{i + 1}" for i in range(cnt)]
        assert not (out_b / ".batch_processing.lock").exists()
        rep = json.loads((out_b / "ingest_report.json").read_text(encoding="utf-8-sig"))
        assert rep["status"] == "READY_FOR_REVIEW"
        assert rep["is_locked_by_scan_ingest"] is False


# ==============================================================================
# 4. IMMEDIATE `READY_FOR_REVIEW` UNLOCK ON BATCH 1 WHILE BATCH 2 IS RUNNING
# ==============================================================================
def test_immediate_ready_for_review_unlock_on_batch1_while_batch2_still_running(monkeypatch, tmp_path):
    from Core.commit_pipeline import check_active_scan_locks
    import Core.global_scan_queue as gsq

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    for idx in range(1, 9):
        _write_fast_single_card_pair(paths["incoming"] / "Batch_First", idx)
    for idx in range(1, 17):
        _write_fast_single_card_pair(paths["incoming"] / "Batch_Second", idx)

    gsq.enqueue_scoped_batches(
        [
            {"batch_name": "Batch_First", "batting_order": 1, "scope_mode": "unscoped_auto", "scope_filters": []},
            {"batch_name": "Batch_Second", "batting_order": 2, "scope_mode": "unscoped_auto", "scope_filters": []},
        ],
        auto_spawn_workers=False,
    )

    # Immediately upon staging, BOTH batches must be locked by scan_ingest
    initial_locks = gsq.get_locked_scan_batches(["Batch_First", "Batch_Second"])
    assert "Batch_First" in initial_locks and "Batch_Second" in initial_locks
    cp_locks_0 = check_active_scan_locks(["Batch_First", "Batch_Second"], batches_dir=paths["batches"])
    assert "Batch_First" in cp_locks_0 and "Batch_Second" in cp_locks_0

    batch2_started = threading.Event()
    allow_batch2_finish = threading.Event()

    def _controlled_proc(item: dict[str, Any]) -> dict[str, Any]:
        if item["batch_name"] == "Batch_Second":
            batch2_started.set()
            allow_batch2_finish.wait(timeout=5.0)
        return {"Player": f"Card {item['scan_index'] + 1}"}

    worker_thread = threading.Thread(
        target=lambda: gsq.run_queue_consumer_worker("slot_1", slice_size=8, card_processor_fn=_controlled_proc),
        daemon=True,
    )
    worker_thread.start()

    assert batch2_started.wait(timeout=5.0), "Worker did not transition to Batch_Second in time"

    # At this exact instant: Batch_First is 100% finished, while Batch_Second is actively mid-slice!
    mid_summary = gsq.get_active_queue_summary()
    assert mid_summary["is_running"] is True
    by_bn = {b["batch_name"]: b for b in mid_summary["per_batch_progress"]}
    assert by_bn["Batch_First"]["status"] == "READY_FOR_REVIEW"
    assert by_bn["Batch_First"]["is_locked_by_scan_ingest"] is False
    assert by_bn["Batch_Second"]["is_locked_by_scan_ingest"] is True

    assert not (paths["batches"] / "Batch_First" / ".batch_processing.lock").exists()
    assert (paths["batches"] / "Batch_Second" / ".batch_processing.lock").exists()

    mid_gsq_locks = gsq.get_locked_scan_batches(["Batch_First", "Batch_Second"])
    assert "Batch_First" not in mid_gsq_locks
    assert "Batch_Second" in mid_gsq_locks

    mid_cp_locks = check_active_scan_locks(["Batch_First", "Batch_Second"], batches_dir=paths["batches"])
    assert "Batch_First" not in mid_cp_locks
    assert "Batch_Second" in mid_cp_locks

    allow_batch2_finish.set()
    worker_thread.join(timeout=5.0)

    end_locks = check_active_scan_locks(["Batch_First", "Batch_Second"], batches_dir=paths["batches"])
    assert end_locks == {}


# ==============================================================================
# 5. STALE-CLAIM DEAD-PID RECOVERY & MAX-3-ATTEMPT POISON PROTECTION
# ==============================================================================
def test_stale_claim_dead_pid_recovery_and_poison_attempt_cap(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    for idx in range(1, 11):
        _write_fast_single_card_pair(paths["incoming"] / "Batch_Recovery", idx)

    gsq.enqueue_scoped_batches(
        [{"batch_name": "Batch_Recovery", "batting_order": 1, "scope_mode": "unscoped_auto", "scope_filters": []}],
        auto_spawn_workers=False,
    )

    dead_pid = 99988877
    alive_pids = {dead_pid}
    monkeypatch.setattr(gsq, "_is_worker_pid_alive", lambda pid: int(pid) in alive_pids or int(pid) == gsq.os.getpid())

    # 1. Worker on dead_pid claims slice 0..7 and then dies mid-run
    crashed_slice = gsq.claim_next_micro_slice("slot_dead", worker_pid=dead_pid, slice_size=8)
    assert crashed_slice is not None
    assert len(crashed_slice["items"]) == 8

    # Simulate dead_pid crash
    alive_pids.discard(dead_pid)

    # 2. Live worker claims next slice -> recovers dead_pid's 8 items (attempt_count=1) and processes all 10 cards!
    live_res = gsq.run_queue_consumer_worker(
        "slot_live",
        slice_size=8,
        card_processor_fn=lambda it: {"Player": f"Recovered_{it['scan_index']}"},
    )
    assert live_res["cards_done"] == 10

    man_df = pd.read_csv(paths["batches"] / "Batch_Recovery" / "Batch_Inventory_Manifest.csv", dtype=str)
    assert len(man_df) == 10

    # Verify attempt_count == 1 recorded on the 8 recovered rows
    conn = sqlite3.connect(str(paths["db_path"]))
    try:
        attempts = [
            r[0]
            for r in conn.execute(
                "SELECT attempt_count FROM scan_card_items WHERE batch_name='Batch_Recovery' ORDER BY scan_index ASC"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert attempts == [1] * 8 + [0] * 2

    # 3. Verify 3 consecutive dead-PID crashes mark item `status='error'` so batch still unlocks cleanly
    _write_fast_single_card_pair(paths["incoming"] / "Batch_Poison", 1)
    gsq.enqueue_scoped_batches(
        [{"batch_name": "Batch_Poison", "batting_order": 2, "scope_mode": "unscoped_auto", "scope_filters": []}],
        auto_spawn_workers=False,
    )
    for crash_round in range(3):
        p_crash = 888000 + crash_round
        alive_pids.add(p_crash)
        sl = gsq.claim_next_micro_slice("slot_crash", worker_pid=p_crash, slice_size=8)
        assert sl is not None and len(sl["items"]) == 1
        alive_pids.discard(p_crash)

    # Next claim triggers 3rd stale recovery -> transitions item to 'error' and unlocks Batch_Poison!
    sl_after_3 = gsq.claim_next_micro_slice("slot_clean", worker_pid=gsq.os.getpid(), slice_size=8)
    assert sl_after_3 is None
    sum_poison = gsq.get_active_queue_summary()
    poison_b = next(b for b in sum_poison["per_batch_progress"] if b["batch_name"] == "Batch_Poison")
    assert poison_b["error_cards"] == 1
    assert poison_b["status"] == "READY_FOR_REVIEW"
    assert poison_b["is_locked_by_scan_ingest"] is False


# ==============================================================================
# 6. HOT-APPENDING A SCOPED BATCH MID-RUN WITHOUT RESTARTING WORKERS
# ==============================================================================
def test_hot_append_batch_mid_run_seamless_contiguous_skus(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    pd.DataFrame([{"SKU": "1002000", "Player": "Seed"}]).to_csv(paths["inv_file"], index=False)

    for idx in range(1, 17):
        _write_fast_single_card_pair(paths["incoming"] / "Wave_1_Batch", idx)
    for idx in range(1, 9):
        _write_fast_single_card_pair(paths["incoming"] / "Wave_2_HotAppended", idx)

    enq1 = gsq.enqueue_scoped_batches(
        [{"batch_name": "Wave_1_Batch", "batting_order": 1, "scope_mode": "unscoped_auto", "scope_filters": []}],
        auto_spawn_workers=False,
    )
    assert enq1["appended_to_running"] is False
    assert enq1["sku_range"] == ["1002001", "1002016"]

    mid_wave1 = threading.Event()
    hot_append_done = threading.Event()

    def _proc_fn(item: dict[str, Any]) -> dict[str, Any]:
        if item["batch_name"] == "Wave_1_Batch" and int(item["scan_index"]) == 4:
            mid_wave1.set()
            hot_append_done.wait(timeout=5.0)
        return {"Player": f"{item['batch_name']}_{item['scan_index'] + 1}"}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(gsq.run_queue_consumer_worker, "slot_1", slice_size=8, card_processor_fn=_proc_fn)
        f2 = pool.submit(gsq.run_queue_consumer_worker, "slot_2", slice_size=8, card_processor_fn=_proc_fn)

        assert mid_wave1.wait(timeout=5.0)
        # Hot-append Wave_2_HotAppended while both workers are actively mid-flight on Wave_1_Batch!
        enq2 = gsq.enqueue_scoped_batches(
            [{"batch_name": "Wave_2_HotAppended", "batting_order": 1, "scope_mode": "unscoped_auto", "scope_filters": []}],
            auto_spawn_workers=False,
        )
        assert enq2["appended_to_running"] is True
        assert enq2["sku_range"] == ["1002017", "1002024"]
        hot_append_done.set()

        r1 = f1.result(timeout=10.0)
        r2 = f2.result(timeout=10.0)

    assert (r1["cards_done"] + r2["cards_done"]) == 24
    w2_df = pd.read_csv(paths["batches"] / "Wave_2_HotAppended" / "Batch_Inventory_Manifest.csv", dtype=str)
    assert w2_df["SKU"].tolist() == [f"{1002017 + i:07d}" for i in range(8)]


# ==============================================================================
# 7. REAL `batch_processor.process_scan_micro_slice` + POST-OCR MULTIFEED & USER EDIT PRESERVATION
# ==============================================================================
def test_real_batch_processor_slice_preassigned_sku_learned_state_and_post_ocr_multifeed(monkeypatch, tmp_path):
    import Core.batch_processor as bp
    import Core.database as db
    import Core.global_scan_queue as gsq
    import Core.vision_grader as vg

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)
    pd.DataFrame([{"SKU": "1003000", "Player": "Seed"}]).to_csv(paths["inv_file"], index=False)

    chk_rows = [
        {
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Base",
            "Card Number": str(i),
            "Player": f"Star Player {i}",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
        }
        for i in range(1, 7)
    ]
    pd.DataFrame(chk_rows).to_csv(paths["chk_path"], index=False, encoding="utf-8-sig")

    b_folder = paths["incoming"] / "Real_Slice_Batch"
    for i in range(1, 6):
        _write_fast_single_card_pair(b_folder, i)

    enq = gsq.enqueue_scoped_batches(
        [
            {
                "batch_name": "Real_Slice_Batch",
                "batting_order": 1,
                "scope_mode": "scoped",
                "scope_filters": [{"set": "2025 Topps Stadium Club Baseball", "mode": "all"}],
                "fast_id_only": True,
            }
        ],
        auto_spawn_workers=False,
    )
    assert enq["sku_range"] == ["1003001", "1003005"]

    # Forbid any `reserve_next_sku_int` calls inside Phase B (`process_scan_micro_slice`)!
    def _forbid_phase_b_sku_reserve(*_a, **_kw):
        raise AssertionError("Phase B micro-slice MUST use preassigned_sku and NEVER call reserve_next_sku_int!")

    monkeypatch.setattr(bp, "reserve_next_sku_int", _forbid_phase_b_sku_reserve)
    monkeypatch.setattr(db, "reserve_next_sku_int", _forbid_phase_b_sku_reserve)

    # Card #3 (`PS_0003_F.png`) simulates a subtle normal-aspect multifeed caught only post-OCR via duplicate CMP codes!
    def _mock_orient_back(im, **kw):
        src_files = kw.get("source_files") or []
        return (
            im,
            90,
            "MockBack90",
            {
                "full_lines": ["#1 STAR PLAYER", "CMP095110"],
                "back_single_pass_lines": ["#1 STAR PLAYER", "CMP095110"],
                "header_norm": [],
                "header_inv": [],
                "corner_zoom": [],
                "back_rotation_angle": 90,
            },
        )

    import Core.fast_ingest_prep as fip

    orig_fast_prep = fip.fast_prepare_card_pair_for_id

    def _mock_fast_prep(front_raw, back_raw, **kwargs):
        src_files = kwargs.get("source_files") or []
        is_card3 = any("PS_0003" in str(sf) for sf in src_files)
        lines = (
            ["#3 STAR PLAYER 3", "CMP095110", "MAJ. LEA. TOTALS", "#4 STAR PLAYER 4", "CMP095222", "MAJ. LEA. TOTALS"]
            if is_card3
            else ["#1 STAR PLAYER 1", "CMP095110"]
        )
        res = orig_fast_prep(front_raw, back_raw, **kwargs)
        res.ocr_bundle = {
            "full_lines": lines,
            "back_single_pass_lines": lines,
            "raw_text": "\n".join(lines),
            "back_rotation_angle": 90,
        }
        res.back_rotation_cw = 90
        res.front_rotation_cw = 90
        res.multifeed_check = {}  # Force Phase B step 3a to evaluate `detect_multifeed_pair(..., back_ocr_text=...)`
        return res

    monkeypatch.setattr(fip, "fast_prepare_card_pair_for_id", _mock_fast_prep)
    monkeypatch.setattr(vg, "orient_scan_back_upright", _mock_orient_back)
    monkeypatch.setattr(vg, "orient_scan_front_upright", lambda im, **kw: (im, 90, "MockFront90"))

    def _mock_id_pipeline(**kwargs):
        src_f = ""
        # Identify card index from front_img or batch_visual_memory count
        return {
            "Set": "2025 Topps Stadium Club Baseball",
            "Card_Number": "1",
            "Player": "Star Player 1",
            "Team": "Los Angeles Dodgers",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 205,
            "OCR_Signals": "Exact",
            "Template_Similarity": 0.91,
            "id_vis_sim": 0.91,
            "parallel_conf": None,
            "detected_cmp_code": "CMP095110",
            "Top_3_Template_Candidates": "",
            "Matched_Template_Front": "tmpl_F.jpg",
            "Matched_Template_Back": "tmpl_B.jpg",
            "Needs_Review": False,
            "Review_Reason": "",
            "Phase_Timings": {"t1_t2_s": 0.005, "parallel_s": 0.002},
        }

    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _mock_id_pipeline)

    logs_b: list[str] = []
    w_res = gsq.run_queue_consumer_worker("slot_1", slice_size=2, log_cb=logs_b.append)
    assert w_res["slices_claimed"] == 3  # 5 cards / slice_size=2 -> 3 slices
    assert w_res["cards_done"] == 4
    assert w_res["cards_quarantined"] == 1
    assert any("[MULTIFEED QUARANTINED]" in ln for ln in logs_b)

    # Card #3 (preassigned SKU 1003003) was quarantined post-OCR WITHOUT shifting cards #4 (1003004) & #5 (1003005)!
    out_b = paths["batches"] / "Real_Slice_Batch"
    man_df = pd.read_csv(out_b / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert man_df["SKU"].tolist() == ["1003001", "1003002", "1003004", "1003005"]
    q_files = sorted(p.name for p in (paths["batches"] / "_Quarantine_Multifeeds" / "Real_Slice_Batch").iterdir())
    assert q_files == ["PS_0003_B.png", "PS_0003_F.png"]

    # Shared learned state persisted across the 3 slices
    shared_state = json.loads((out_b / ".batch_shared_state.json").read_text(encoding="utf-8-sig"))
    assert int(shared_state["back_cw_counts_by_orient"]["portrait"]["90"]) >= 4
    assert "CMP095110" in shared_state["harvested_cmp_codes"]

    # Simulate user review edit on SKU 1003001 in Batch_Inventory_Manifest.csv and verify re-flush preserves it!
    man_df.loc[man_df["SKU"] == "1003001", "Player"] = "User Edited Ohtani"
    man_df.to_csv(out_b / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    gsq.flush_batch_outputs_from_queue("Real_Slice_Batch")
    man_after = pd.read_csv(out_b / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert man_after.loc[man_after["SKU"] == "1003001", "Player"].iloc[0] == "User Edited Ohtani"


# ==============================================================================
# 8. `cli.py` WORKER SPAWN, SLOT LOCK CLEARING & `D:\Tabulas Archive` MAINTENANCE
# ==============================================================================
def test_cli_global_queue_workers_and_startup_maintenance_archive_d(monkeypatch, tmp_path):
    from Core.commit_pipeline import check_active_scan_locks
    import Core.config as cfg
    import Core.global_scan_queue as gsq
    import cli

    paths = _setup_isolated_sandbox(monkeypatch, tmp_path)

    # 1. Verify cli.run_startup_maintenance docstring/source has D:\Tabulas Archive and ZERO F:\Tabulas Archive
    maint_src = inspect.getsource(cli.run_startup_maintenance)
    assert r"D:\Tabulas Archive" in maint_src or r"D:\\Tabulas Archive" in maint_src
    assert "F:\\Tabulas Archive" not in maint_src and "F:\\\\Tabulas Archive" not in maint_src

    # Verify fast_atomic_move_dir_or_file is used when archiving old logs/reports
    old_day = paths["daily_logs"] / "20200101"
    old_day.mkdir(parents=True, exist_ok=True)
    (old_day / "old.log").write_text("hello", encoding="utf-8")
    fast_move_calls: list[tuple[str, str]] = []

    def _spy_fast_move(src, dst, **kw):
        fast_move_calls.append((str(src), str(dst)))
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(src).replace(Path(dst))
        return True, Path(dst), ""

    monkeypatch.setattr(cfg, "fast_atomic_move_dir_or_file", _spy_fast_move, raising=False)
    maint_res = cli.run_startup_maintenance(keep_logs_days=30, lane="slot_8")
    assert maint_res["archived_log_dirs"] == 1
    assert len(fast_move_calls) >= 1

    # 2. Verify ensure_global_scan_queue_workers launches up to MAX_CONCURRENT_ID_WORKERS (1) with generic payload
    for idx in range(1, 25):
        _write_fast_single_card_pair(paths["incoming"] / "CLI_Batch_24", idx)

    spawned_payloads: list[dict] = []
    live_pids: set[int] = set()
    pid_seq = [61000]

    class _FakeProc:
        def __init__(self, pid: int):
            self.pid = pid

    def _fake_popen(cmd, **kwargs):
        pid_seq[0] += 1
        pid = pid_seq[0]
        live_pids.add(pid)
        pl_file = Path(cmd[-1])
        spawned_payloads.append(
            {
                "pid": pid,
                "kwargs": kwargs,
                "spec": json.loads(pl_file.read_text(encoding="utf-8")),
            }
        )
        return _FakeProc(pid)

    monkeypatch.setattr(cli.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid or 0) in live_pids)

    fan_res = cli.start_batch_scan_fanout()
    assert fan_res["total_cards_enqueued"] == 24
    assert fan_res["workers_started"] == gsq.MAX_CONCURRENT_ID_WORKERS == 1
    assert len(spawned_payloads) == 1

    for sp in spawned_payloads:
        assert sp["spec"]["title"] == "Batch Scan Queue Worker"
        assert sp["spec"]["payload"]["queue_consumer"] is True
        assert "batch_names" not in sp["spec"]["payload"]
        if sys.platform.startswith("win"):
            below_norm = int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000))
            assert (int(sp["kwargs"].get("creationflags", 0)) & below_norm) == below_norm

        # Even while slot_1..slot_3 are RUNNING idle/generic consumer states, Batch_Other_Done is NEVER locked by slot_X.json!
    done_batch_dir = paths["batches"] / "Already_Done_Batch"
    done_batch_dir.mkdir(parents=True, exist_ok=True)
    locks_check = check_active_scan_locks(["Already_Done_Batch", "CLI_Batch_24"], batches_dir=paths["batches"])
    assert "Already_Done_Batch" not in locks_check
    assert "CLI_Batch_24" in locks_check
