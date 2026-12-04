from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _isolate_env_paths(monkeypatch, tmp_path: Path):
    """Redirects config, compute_backend, database, batch_processor, and cli paths into tmp_path."""
    import Core.batch_processor as bp
    import Core.compute_backend as cb
    import Core.config as cfg
    import Core.database as db
    import cli

    base_dir = tmp_path / "base"
    set_lib = tmp_path / "set_lib"
    archive_dir = tmp_path / "archive"
    logs_dir = base_dir / "Cache" / "System"
    daily_logs = base_dir / "Logs" / "Logs"
    inv_dir = base_dir / "Data" / "Inventory_Management"
    batches_dir = set_lib / "Unprocessed_Cards" / "Uncommitted_Batches"
    incoming_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = set_lib / "_My_Collection"

    for d in (logs_dir, daily_logs, inv_dir, batches_dir, incoming_dir, reviewed_dir, archive_dir):
        d.mkdir(parents=True, exist_ok=True)

    compute_settings_f = logs_dir / "compute_settings.json"
    gpu_claims_f = logs_dir / "gpu_worker_claims.json"
    gpu_stagger_f = logs_dir / "gpu_last_launch.json"
    inv_file = inv_dir / "Inventory.csv"
    active_batch_file = base_dir / "Cache" / "Inventory" / "Active_Staging_Batch.csv"
    active_batch_file.parent.mkdir(parents=True, exist_ok=True)
    sku_counter_file = inv_dir / ".sku_counter.json"

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")

    # Core.config
    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", set_lib)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", daily_logs)
    monkeypatch.setattr(cfg, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cfg, "ACTIVE_BATCH_FILE", active_batch_file)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", incoming_dir)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(cfg, "COMPUTE_SETTINGS_FILE", compute_settings_f)
    monkeypatch.setattr(cfg, "GPU_WORKER_CLAIMS_FILE", gpu_claims_f)
    monkeypatch.setattr(cfg, "GPU_LAUNCH_STAGGER_FILE", gpu_stagger_f)
    monkeypatch.setattr(cfg, "SKU_COUNTER_FILE", sku_counter_file)

    # Core.compute_backend
    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", compute_settings_f)
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", gpu_claims_f)
    monkeypatch.setattr(cb, "_CACHED_HW_PROBE", None)
    monkeypatch.setattr(cb, "_CACHED_PRIMARY_VRAM_GB", None)
    monkeypatch.setattr(cb, "_PROCESS_CLAIMED_GPU", False)

    # Core.database
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(db, "ACTIVE_BATCH_FILE", active_batch_file)
    monkeypatch.setattr(db, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(db, "SKU_COUNTER_FILE", sku_counter_file)

    # Core.batch_processor
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", incoming_dir)

    # cli
    monkeypatch.setattr(cli, "BASE_DIR", base_dir)
    monkeypatch.setattr(cli, "SET_LIBRARY_ROOT", set_lib)
    monkeypatch.setattr(cli, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "DAILY_LOGS_ROOT", daily_logs)
    monkeypatch.setattr(cli, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", logs_dir / "active_job_terminal.log")
    monkeypatch.setattr(cli, "GPU_LAUNCH_STAGGER_FILE", gpu_stagger_f)
    monkeypatch.setattr(cli, "TABULAS_VENV_PYTHON", Path(sys.executable))
    monkeypatch.setattr(cli, "_LAST_GPU_LAUNCH_TS", 0.0)
    daily_today = daily_logs / "20261203"
    daily_today.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "get_daily_log_dir", lambda date_obj=None: daily_today)

    return {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "logs_dir": logs_dir,
        "inv_file": inv_file,
        "batches_dir": batches_dir,
        "incoming_dir": incoming_dir,
        "sku_counter_file": sku_counter_file,
        "compute_settings_file": compute_settings_f,
    }


# ==============================================================================
# 1. VRAM-AWARE GPU WORKER DEFAULTS & CLAMPING [1..8]
# ==============================================================================
def test_vram_aware_gpu_worker_defaults_and_clamping(monkeypatch, tmp_path):
    _isolate_env_paths(monkeypatch, tmp_path)
    import Core.compute_backend as cb

    # 16 GB VRAM (e.g. RX 9070 XT) -> default 6, cap 8
    assert cb.get_recommended_max_gpu_workers(vram_gb=16.0, compute_mode="auto") == (6, 8)
    assert cb.get_recommended_max_gpu_workers(vram_gb=12.0, compute_mode="directml") == (6, 8)

    # 8-11 GB VRAM -> default 4, cap 6
    assert cb.get_recommended_max_gpu_workers(vram_gb=10.0, compute_mode="auto") == (4, 6)
    assert cb.get_recommended_max_gpu_workers(vram_gb=8.0, compute_mode="auto") == (4, 6)

    # <8 GB VRAM / CPU fallback -> conservative default (2-3)
    assert cb.get_recommended_max_gpu_workers(vram_gb=6.0, compute_mode="auto") == (3, 4)
    assert cb.get_recommended_max_gpu_workers(vram_gb=4.0, compute_mode="auto") == (2, 4)
    assert cb.get_recommended_max_gpu_workers(vram_gb=16.0, compute_mode="cpu") == (2, 4)

    # Mock primary DXGI VRAM = 16 GB with fresh (unconfigured) settings file -> loads 6
    monkeypatch.setattr(cb, "_CACHED_PRIMARY_VRAM_GB", 16.0)
    fresh_cfg = cb.load_compute_settings()
    assert fresh_cfg["max_concurrent_gpu_workers"] == 6
    assert cb.get_effective_max_gpu_workers(fresh_cfg) == 6

    # User configures 8 -> honored and persisted
    saved_8 = cb.save_compute_settings({"max_concurrent_gpu_workers": 8})
    assert saved_8["max_concurrent_gpu_workers"] == 8
    assert cb.load_compute_settings()["max_concurrent_gpu_workers"] == 8

    # Clamping outside [1..8]
    assert cb.clamp_gpu_worker_count(0) == 1
    assert cb.clamp_gpu_worker_count(-12) == 1
    assert cb.clamp_gpu_worker_count(99) == 8
    assert cb.save_compute_settings({"max_concurrent_gpu_workers": 99})["max_concurrent_gpu_workers"] == 8
    assert cb.save_compute_settings({"max_concurrent_gpu_workers": 0})["max_concurrent_gpu_workers"] == 1


# ==============================================================================
# 2. PARALLEL FAN-OUT QUEUE, DEDUPE, GPU WORKER CAP & AUTO-PROMOTION
# ==============================================================================
@dataclass
class _FakeBatch:
    batch_name: str
    total_card_units: int
    folder_path: Path = field(default_factory=lambda: Path("."))
    card_units: list = field(default_factory=list)


def test_parallel_batch_fanout_dedupe_cap_and_autopromotion(monkeypatch, tmp_path):
    paths = _isolate_env_paths(monkeypatch, tmp_path)
    import Core.compute_backend as cb
    import cli

    # Configure max_concurrent_gpu_workers = 6 (16 GB VRAM default)
    monkeypatch.setattr(cb, "_CACHED_PRIMARY_VRAM_GB", 16.0)
    cb.save_compute_settings({"max_concurrent_gpu_workers": 6})

    # Track fake launched PIDs so _is_pid_running reports them alive until we mark them finished
    alive_pids: set[int] = set()
    launched_records: list[dict] = []
    next_fake_pid = [50000]

    def _fake_popen(cmd, **kwargs):
        next_fake_pid[0] += 1
        pid = next_fake_pid[0]
        alive_pids.add(pid)
        # Read the bg payload file to record which batch was launched on which slot
        payload_path = Path(cmd[-1])
        pdata = json.loads(payload_path.read_text(encoding="utf-8"))
        launched_records.append({
            "pid": pid,
            "lane": pdata["lane"],
            "job_type": pdata["job_type"],
            "batch_names": pdata["payload"].get("batch_names", []),
        })
        return SimpleNamespace(pid=pid)

    monkeypatch.setattr(cli.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid or 0) in alive_pids)

    # 10 discovered incoming batches with varying card counts
    fake_batches = [
        _FakeBatch(batch_name=f"Batch_{i:02d}", total_card_units=10 + i, folder_path=paths["incoming_dir"] / f"Batch_{i:02d}")
        for i in range(1, 11)
    ]
    monkeypatch.setattr(cli, "discover_incoming_scan_batches", lambda: list(fake_batches))

    # First fan-out: should create 10 distinct per-batch jobs, start expected_scan_cap immediately, queue remainder
    expected_scan_cap = cli._get_effective_scan_worker_cap()
    res1 = cli.start_batch_scan_fanout(payload={"card_size": "auto"})
    assert res1["fanout"] is True
    assert res1["discovered_count"] == 10
    assert res1["dispatched_count"] == 10
    assert res1["started_count"] == expected_scan_cap
    assert res1["queued_count"] == 10 - expected_scan_cap
    assert res1["skipped_active_count"] == 0
    assert res1["max_gpu_workers"] == 6
    assert len(launched_records) == expected_scan_cap

    # Verify largest-first ordering (Batch_10 has 20 units -> launched first)
    launched_batches = [r["batch_names"][0] for r in launched_records]
    assert launched_batches == [f"Batch_{i:02d}" for i in range(10, 10 - expected_scan_cap, -1)]

    # Verify active RUNNING GPU slots capped strictly at expected_scan_cap
    assert len(cli._get_running_gpu_slots()) == expected_scan_cap

    # Second fan-out while all 10 are RUNNING/QUEUED -> deduplicates all 10 (0 new jobs)
    res2 = cli.start_batch_scan_fanout(payload={"card_size": "auto"})
    assert res2["dispatched_count"] == 0
    assert res2["started_count"] == 0
    assert res2["queued_count"] == 0
    assert res2["skipped_active_count"] == 10
    assert len(launched_records) == expected_scan_cap

    # Simulate active workers finishing one by one and auto-promoting queued jobs (including work-stealing!)
    while True:
        running_slots = cli._get_running_gpu_slots()
        if not running_slots:
            break
        # Finish the first running slot
        fin_slot = running_slots[0]
        st = cli.get_active_job_state(lane=fin_slot)
        alive_pids.discard(int(st.get("pid", 0)))
        cli.write_job_state(
            "COMPLETED",
            "scan_ingest",
            st.get("title", "Done"),
            current=1,
            total=1,
            current_item="Completed",
            pid=0,
            lane=fin_slot,
        )
        promoted = cli.promote_next_queued_job(fin_slot)
        if promoted is not None:
            assert promoted["queued"] is False
            assert len(cli._get_running_gpu_slots()) <= 6

    # All 10 distinct batches must have been executed exactly once!
    all_executed_batches = [r["batch_names"][0] for r in launched_records]
    assert len(all_executed_batches) == 10
    assert set(all_executed_batches) == {f"Batch_{i:02d}" for i in range(1, 11)}


def test_gpu_worker_launch_stagger_spaces_launches(monkeypatch, tmp_path):
    _isolate_env_paths(monkeypatch, tmp_path)
    import cli

    sleep_calls: list[float] = []
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "1.5")
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleep_calls.append(float(s)))

    # First launch: no prior timestamp -> no sleep
    slept1 = cli._apply_gpu_worker_launch_stagger()
    assert slept1 == 0.0
    assert len(sleep_calls) == 0

    # Immediate second launch -> sleeps ~1.5s
    slept2 = cli._apply_gpu_worker_launch_stagger()
    assert 1.0 <= slept2 <= 1.51
    assert len(sleep_calls) == 1


# ==============================================================================
# 3. CONCURRENT 8-WORKER ATOMIC SKU RESERVATION (THREADS + SUBPROCESSES)
# ==============================================================================
def test_concurrent_sku_reservation_8_threads_zero_collisions(monkeypatch, tmp_path):
    paths = _isolate_env_paths(monkeypatch, tmp_path)
    import Core.database as db

    # Seed existing Inventory.csv with SKU 1000500 so reservations must start at 1000501
    pd.DataFrame([{"SKU": "1000500", "Player": "Seed Player"}]).to_csv(paths["inv_file"], index=False)

    def _worker_reserve(_idx: int) -> list[int]:
        return [db.reserve_next_sku_int(1) for _ in range(15)]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker_reserve, range(8)))

    all_skus = [sku for batch in results for sku in batch]
    assert len(all_skus) == 120
    assert len(set(all_skus)) == 120, "Duplicate SKU allocated under 8-thread contention!"
    assert min(all_skus) == 1000501
    assert max(all_skus) == 1000620
    assert sorted(all_skus) == list(range(1000501, 1000621))
    assert all(len(f"{s:07d}") == 7 for s in all_skus)


def test_concurrent_sku_reservation_8_subprocesses_zero_collisions(tmp_path):
    """Spawns 8 genuinely separate OS Python processes reserving SKUs simultaneously against isolated tmp_path."""
    base_dir = tmp_path / "mp_base"
    set_lib = tmp_path / "mp_setlib"
    archive_dir = tmp_path / "mp_archive"
    inv_dir = base_dir / "Data" / "Inventory_Management"
    inv_dir.mkdir(parents=True, exist_ok=True)
    set_lib.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"SKU": "1001000", "Player": "Seed"}]).to_csv(inv_dir / "Inventory.csv", index=False)

    env = os.environ.copy()
    env["CARDS_BASE_DIR"] = str(base_dir)
    env["TABULAS_SET_LIBRARY_DIR"] = str(set_lib)
    env["TABULAS_ARCHIVE_DIR"] = str(archive_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)

    worker_code = (
        "import json; from Core.database import reserve_next_sku_int; "
        "skus = [reserve_next_sku_int(1) for _ in range(8)]; "
        "print(json.dumps(skus))"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]

    all_skus: list[int] = []
    for p in procs:
        out, err = p.communicate(timeout=45)
        assert p.returncode == 0, f"Worker failed: {err}"
        skus = json.loads(out.strip().splitlines()[-1])
        assert skus == sorted(skus), "Per-process SKUs must be monotonically increasing"
        all_skus.extend(skus)

    assert len(all_skus) == 64
    assert len(set(all_skus)) == 64, f"Cross-process SKU collision detected: {len(all_skus)} vs {len(set(all_skus))}"
    assert sorted(all_skus) == list(range(1001001, 1001065))


def test_per_batch_active_lock_prevents_concurrent_duplicate_processing(monkeypatch, tmp_path):
    paths = _isolate_env_paths(monkeypatch, tmp_path)
    import Core.batch_processor as bp

    batch_out = paths["batches_dir"] / "Test_Batch_Lock"
    batch_out.mkdir(parents=True, exist_ok=True)

    # Simulate another live worker PID holding the lock
    (batch_out / ".batch_worker.lock.json").write_text(
        json.dumps({"pid": 999999, "batch_name": "Test_Batch_Lock", "acquired_at": time.time()}),
        encoding="utf-8",
    )
    monkeypatch.setattr(bp, "_is_batch_worker_pid_alive", lambda pid: int(pid) == 999999)

    acquired, holder = bp.acquire_batch_processing_lock("Test_Batch_Lock", batch_out)
    assert acquired is False
    assert holder == 999999

    # Once holder PID is no longer alive, lock is cleanly reclaimed
    monkeypatch.setattr(bp, "_is_batch_worker_pid_alive", lambda pid: False)
    acquired2, holder2 = bp.acquire_batch_processing_lock("Test_Batch_Lock", batch_out)
    assert acquired2 is True
    assert holder2 == os.getpid()

    bp.release_batch_processing_lock(batch_out)
    assert not (batch_out / ".batch_worker.lock.json").exists()


# ==============================================================================
# 4. APP.JSX ORPHAN-MODAL DISPATCH & UI CONTRACT CHECKS
# ==============================================================================
def test_orphan_modal_dispatch_uses_canonical_batch_names_and_ingest_inventory():
    app_jsx = (REPO_ROOT / "App.jsx").read_text(encoding="utf-8")

    # No legacy 'batch_ingest' / batch_name: targetB mismatch anywhere in App.jsx
    assert "triggerJob('batch_ingest'" not in app_jsx
    assert "batch_name: targetB" not in app_jsx

    # Canonical orphan-modal dispatch present
    m = re.search(
        r"triggerJob\(\s*'ingest_inventory'\s*,\s*`Process Newly Paired Cards \(\$\{targetB\}\)`\s*,\s*'scan_ingest'\s*,\s*\{([\s\S]{0,1200}?)\}\s*\);",
        app_jsx,
    )
    assert m is not None, "Expected canonical triggerJob('ingest_inventory', ..., 'scan_ingest', { batch_names: [targetB], ... })"
    payload_block = m.group(1)
    assert "batch_names: [targetB]" in payload_block

    # Process All fan-out flag & 1-8 GPU worker selector & compact Queued (N) top-bar pill present
    assert "fan_out_all_batches: selectedIncomingBatch === 'ALL'" in app_jsx
    assert "Max Parallel GPU Workers (1–8)" in app_jsx
    assert "Queued ({totalQueuedCount})" in app_jsx
