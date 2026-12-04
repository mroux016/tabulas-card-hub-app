from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

import Core.compute_backend as cb
import Core.config as cfg
import Core.database as db
import Core.memory_manager as mm
import Core.neural_vision as nv
import Core.scope_filters as sf
from Core.undo_memory_routes import handle_undo_memory_http_request


@pytest.fixture
def isolated_hub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolates all Hub paths into tmp_path so zero live files or processes are ever touched."""
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    archive_dir = tmp_path / "Archive"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"

    for d in (base_dir, set_lib, archive_dir, cache_dir, cache_sys, batches_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    attrs = {
        "BASE_DIR": base_dir,
        "CACHE_DIR": cache_dir,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_DIR": cache_sys,
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": batches_dir,
        "ARCHIVE_DIR": archive_dir,
    }
    for mod in (cfg, db):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    mm.reset_shutdown_state_for_tests()
    yield {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "cache_dir": cache_dir,
        "cache_sys": cache_sys,
        "batches_dir": batches_dir,
    }
    mm.reset_shutdown_state_for_tests()


def _spawn_sleeper(cwd: Path, seconds: int = 60) -> subprocess.Popen:
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({int(seconds)})"],
        **kwargs,
    )


def _cleanup_procs(*procs: subprocess.Popen) -> None:
    for p in procs:
        if p is None:
            continue
        try:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=2)
        except Exception:
            pass


# ==============================================================================
# 1. LIVE MEMORY STATS (WIN32 PSAPI + PSUTIL + SLOT WORKER TELEMETRY)
# ==============================================================================
def test_memory_stats_win32_and_slot_workers(isolated_hub_env: dict[str, Path]):
    if os.name == "nt":
        w32 = mm._get_process_memory_win32(os.getpid())
        assert w32 is not None
        rss_w32, priv_w32 = w32
        assert rss_w32 > 1.0
        assert priv_w32 > 1.0

    worker = _spawn_sleeper(isolated_hub_env["base_dir"])
    try:
        slot_path = isolated_hub_env["cache_sys"] / "job_state_slot_2.json"
        slot_path.write_text(
            json.dumps({
                "lane": "slot_2",
                "status": "RUNNING",
                "job_type": "scan_ingest",
                "pid": worker.pid,
            }),
            encoding="utf-8",
        )

        st, stats = handle_undo_memory_http_request(
            "GET",
            "/api/dev/memory-stats",
            server_context={
                "server_pid": os.getpid(),
                "get_hub_cache_stats": lambda: {"master_checklist_rows": 1250, "inventory_cached_rows": 42},
            },
        )
        assert st == 200 and stats["ok"] is True
        assert stats["backend"]["pid"] == os.getpid()
        assert stats["backend"]["rss_mb"] > 1.0
        assert stats["caches"]["hub"]["master_checklist_rows"] == 1250
        assert "gpu" in stats and isinstance(stats["gpu"], dict)

        worker_pids = {w["pid"]: w for w in stats["workers"]}
        assert worker.pid in worker_pids
        assert worker_pids[worker.pid]["slot"] == "slot_2"
        assert worker_pids[worker.pid]["is_idle"] is False
        assert worker_pids[worker.pid]["rss_mb"] > 0.0
        assert stats["active_worker_count"] == 1
        assert stats["total_rss_mb"] >= stats["backend"]["rss_mb"]
    finally:
        _cleanup_procs(worker)


# ==============================================================================
# 2. PURGE MEMORY (`images_and_gpu` VS `full_cold`, IDLE WORKER RECYCLE & TEMP)
# ==============================================================================
def test_purge_memory_modes_idle_recycle_and_disk_temp(isolated_hub_env: dict[str, Path]):
    idle_proc = _spawn_sleeper(isolated_hub_env["base_dir"])
    active_proc = _spawn_sleeper(isolated_hub_env["base_dir"])
    try:
        (isolated_hub_env["cache_sys"] / "job_state_slot_1.json").write_text(
            json.dumps({
                "lane": "slot_1",
                "status": "COMPLETED",
                "job_type": "reidentify_batch",
                "pid": idle_proc.pid,
            }),
            encoding="utf-8",
        )
        (isolated_hub_env["cache_sys"] / "job_state_slot_3.json").write_text(
            json.dumps({
                "lane": "slot_3",
                "status": "RUNNING",
                "job_type": "scan_ingest",
                "pid": active_proc.pid,
            }),
            encoding="utf-8",
        )

        # Seed in-memory caches
        nv._MEM_EMBED_CACHE = {"schema": "v25", "embeddings": {"fake.png": {"vec": [1, 2, 3]}}}
        cb._CACHED_OCR_ENGINE = object()
        sf._DF_INDEX_CACHE[("dummy", 1)] = object()  # type: ignore[assignment]
        db._CACHED_CHECKLIST_TUPLE = ("dummy_df",)  # type: ignore[assignment]

        # Seed disk scratch file AND uncommitted batch _previews WebP (must NEVER be deleted!)
        scratch_f = isolated_hub_env["cache_dir"] / "Temp" / "transient_crop.png"
        scratch_f.parent.mkdir(parents=True, exist_ok=True)
        scratch_f.write_bytes(b"x" * 8192)

        preview_webp = isolated_hub_env["batches_dir"] / "Active_Batch" / "_previews" / "1000001_F.webp"
        preview_webp.parent.mkdir(parents=True, exist_ok=True)
        preview_webp.write_bytes(b"RIFF_WEBP_PREVIEW")

        hub_clear_modes: list[str] = []
        srv_ctx = {
            "server_pid": os.getpid(),
            "clear_hub_caches": lambda m: hub_clear_modes.append(m),
            "get_hub_cache_stats": lambda: {"master_checklist_rows": 0 if "full_cold" in hub_clear_modes else 500},
        }

        # Mode A: `images_and_gpu` + `clear_disk_temp=True`
        st1, res1 = handle_undo_memory_http_request(
            "POST",
            "/api/dev/purge-memory",
            payload={"mode": "images_and_gpu", "clear_disk_temp": True},
            server_context=srv_ctx,
        )
        assert st1 == 200 and res1["ok"] is True
        assert res1["mode"] == "images_and_gpu"
        assert isinstance(res1["before_ram_mb"], float)
        assert isinstance(res1["after_ram_mb"], float)
        assert isinstance(res1["freed_ram_mb"], float)

        # Idle worker recycled; RUNNING worker untouched!
        assert idle_proc.pid in res1["recycled_idle_workers"]
        assert active_proc.pid not in res1["recycled_idle_workers"]
        idle_proc.wait(timeout=3)
        assert idle_proc.poll() is not None
        assert active_proc.poll() is None

        # Neural & OCR sessions dropped, disk temp cleaned, uncommitted _previews preserved, Hub checklist kept!
        assert nv._MEM_EMBED_CACHE is None
        assert cb._CACHED_OCR_ENGINE is None
        assert not scratch_f.exists()
        assert preview_webp.is_file()
        assert hub_clear_modes == []
        assert len(sf._DF_INDEX_CACHE) == 1
        assert db._CACHED_CHECKLIST_TUPLE is not None

        # Mode B: `full_cold` drops Hub caches + scope_filters + DB checklist cache
        st2, res2 = handle_undo_memory_http_request(
            "POST",
            "/api/dev/purge-memory",
            payload={"mode": "full_cold", "clear_disk_temp": False},
            server_context=srv_ctx,
        )
        assert st2 == 200 and res2["ok"] is True
        assert hub_clear_modes == ["full_cold"]
        assert len(sf._DF_INDEX_CACHE) == 0
        assert db._CACHED_CHECKLIST_TUPLE is None
        assert active_proc.poll() is None
    finally:
        _cleanup_procs(idle_proc, active_proc)


# ==============================================================================
# 3. GRACEFUL SHUTDOWN (CHILD SUBPROCESS TREE TERMINATION, SAFETY & IDEMPOTENCY)
# ==============================================================================
def test_graceful_shutdown_terminates_child_tree_only_and_is_idempotent(isolated_hub_env: dict[str, Path]):
    grandchild_pid_file = isolated_hub_env["base_dir"] / "grandchild.pid"
    tree_script = (
        "import subprocess, sys, time, pathlib; "
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path(r'{grandchild_pid_file}').write_text(str(gc.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    kwargs: dict = {
        "cwd": str(isolated_hub_env["base_dir"]),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    worker_tree_proc = subprocess.Popen([sys.executable, "-c", tree_script], **kwargs)
    unrelated_proc = _spawn_sleeper(isolated_hub_env["base_dir"])

    try:
        # Wait briefly for grandchild PID to be recorded
        deadline = time.time() + 5.0
        while not grandchild_pid_file.is_file() and time.time() < deadline:
            time.sleep(0.05)
        assert grandchild_pid_file.is_file()
        grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
        assert mm._is_pid_alive(grandchild_pid)

        slot_file = isolated_hub_env["cache_sys"] / "job_state_slot_4.json"
        slot_file.write_text(
            json.dumps({
                "lane": "slot_4",
                "status": "RUNNING",
                "job_type": "scan_ingest",
                "pid": worker_tree_proc.pid,
            }),
            encoding="utf-8",
        )

        # Dry-run shutdown check leaves everything running
        st_dry, dry_resp = handle_undo_memory_http_request(
            "POST",
            "/api/system/shutdown",
            payload={"dry_run": True},
        )
        assert st_dry == 200 and dry_resp["shutting_down"] is False
        assert worker_tree_proc.poll() is None

        # Execute shutdown via HTTP route with `defer_exit_for_test=True`
        stopped_flags: list[bool] = []
        cleared_modes: list[str] = []
        srv_ctx = {
            "server_pid": os.getpid(),
            "defer_exit_for_test": True,
            "stop_http_server": lambda: stopped_flags.append(True),
            "clear_hub_caches": lambda m: cleared_modes.append(m),
        }
        st_sd, sd_resp = handle_undo_memory_http_request(
            "POST",
            "/api/system/shutdown",
            payload={},
            server_context=srv_ctx,
        )
        assert st_sd == 200 and sd_resp["ok"] is True
        assert sd_resp["shutting_down"] is True

        # Both worker AND grandchild terminated cleanly
        worker_tree_proc.wait(timeout=3)
        assert worker_tree_proc.poll() is not None
        assert not mm._is_pid_alive(grandchild_pid)

        # Unrelated process (not in slot JSONs and not a cli.py/commit_pipeline worker) is UNTOUCHED!
        assert unrelated_proc.poll() is None

        # Slot file marked STOPPED & server stop + cold cache clear executed
        slot_after = json.loads(slot_file.read_text(encoding="utf-8"))
        assert slot_after["status"] == "STOPPED"
        assert stopped_flags == [True]
        assert cleared_modes == ["full_cold"]

        # Second call is idempotent
        second = mm.shutdown_all_resources(server_context=srv_ctx, reason="repeat", exit_process=False)
        assert second["already_shut_down"] is True
        assert len(stopped_flags) == 1

        # Hook registration works idempotently
        hook_res = mm.register_graceful_shutdown_hooks(server_context_provider=lambda: srv_ctx)
        assert hook_res["ok"] is True
        assert hook_res["atexit_registered"] is True
    finally:
        _cleanup_procs(worker_tree_proc, unrelated_proc)
