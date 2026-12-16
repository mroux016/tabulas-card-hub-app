from __future__ import annotations

import csv
import json
import os
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image


def _make_rgb_img(path: Path, color: tuple[int, int, int] = (40, 120, 200)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (60, 80), color).save(path)


# ---------------------------------------------------------------------------
# 1. Stage-2 67-card failure loop & permanent missing-image handling
# ---------------------------------------------------------------------------
def test_stage2_committed_eligibility_skips_missing_front_image(tmp_path: Path, monkeypatch):
    import Core.batch_processor as bp
    import Core.database as db
    import Core.global_scan_queue as gsq

    reviewed_root = tmp_path / "_My_Collection"
    set_dir = reviewed_root / "2025_Topps_Stadium_Club_Baseball"
    set_dir.mkdir(parents=True, exist_ok=True)

    # Row A: missing _C.jpg AND missing _F image on disk -> must NOT be eligible
    row_missing = {
        "SKU": "1012450",
        "Set": "2025 Topps Stadium Club Baseball",
        "Is_Graded": "FALSE",
        "Est_PSA": "9",
        "Centering_LR": "50/50",
        "Centering_TB": "42/58",
        "Front_File": "[2025_Topps_Stadium_Club_Baseball]_[Base]_[#3]_[Michael_Busch]_[1012450]_F.png",
        "Corners_File": "[2025_Topps_Stadium_Club_Baseball]_[Base]_[#3]_[Michael_Busch]_[1012450]_C.jpg",
    }
    assert gsq.classify_committed_stage2_eligibility(row_missing, reviewed_root) == "missing_front_image"
    assert gsq._committed_row_needs_stage2_pregrade(row_missing, reviewed_root) is False

    # Row B: missing _C.jpg, but _F image IS on disk -> eligible
    front_b = set_dir / "[2025_Topps_Stadium_Club_Baseball]_[Base]_[#4]_[Player_B]_[1012451]_F.png"
    _make_rgb_img(front_b)
    row_ready = {
        "SKU": "1012451",
        "Set": "2025 Topps Stadium Club Baseball",
        "Is_Graded": "FALSE",
        "Est_PSA": "",
        "Centering_LR": "",
        "Centering_TB": "",
        "Front_File": front_b.name,
        "Corners_File": "",
    }
    assert gsq.classify_committed_stage2_eligibility(row_ready, reviewed_root) == "eligible"
    assert gsq._committed_row_needs_stage2_pregrade(row_ready, reviewed_root) is True

    # Row C: _run_committed_inventory_stage2_polish returns permanent=True when _F is missing
    inv_csv = tmp_path / "Inventory.csv"
    with inv_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(row_missing.keys()))
        w.writeheader()
        w.writerow(row_missing)

    monkeypatch.setattr(db, "get_live_inventory_csv_path", lambda: inv_csv)
    monkeypatch.setattr(db, "_resolve_live_reviewed_cards_dir_db", lambda: reviewed_root)

    res = bp._run_committed_inventory_stage2_polish("1012450")
    assert res is not None
    assert res["ok"] is False
    assert res["permanent"] is True
    assert res["reason"] == "missing_committed_front_image"

    # Worker marks permanent missing-image items as 'skipped_missing_image' (terminal, non-pending)
    db_path = tmp_path / "queue.db"
    gsq.enqueue_stage2_polish(
        "Committed_Inventory",
        ["1012450"],
        source="inventory_backfill",
        scope="committed",
        batch_or_set="_My_Collection",
        db_path=db_path,
        out_dir="",
        start_workers=False,
    )
    old_fn = gsq._STAGE2_POLISH_FN
    gsq.set_stage2_polish_fn(lambda out_dir, sku, log_cb=None: bp._run_committed_inventory_stage2_polish(sku, log_cb=log_cb))
    try:
        w_res = gsq.run_stage2_polish_worker("slot_polish_1", db_path=db_path, idle_exit_sec=0.05, force=True)
    finally:
        gsq.set_stage2_polish_fn(old_fn)

    assert w_res["processed"] == 1
    assert w_res["succeeded"] == 0
    assert w_res["skipped"] == 1
    assert w_res["failed"] == 0

    conn = gsq._open_readonly_queue_db(db_path)
    try:
        st_row = conn.execute("SELECT status FROM stage2_polish_queue WHERE sku = '1012450'").fetchone()
        assert st_row is not None
        assert st_row["status"] == "skipped_missing_image"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Off-request-path /api/compute/status cache & single-flight probe
# ---------------------------------------------------------------------------
def test_compute_status_off_request_path_and_single_flight(tmp_path: Path, monkeypatch):
    import Core.compute_backend as cb

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", tmp_path / "compute_settings.json")
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", tmp_path / "gpu_claims.json")

    with cb._HW_PROBE_LOCK:
        cb._CACHED_HW_PROBE = None
        cb._HW_PROBE_TIMESTAMP = 0.0
        cb._HW_PROBE_INFLIGHT = False
        cb._HW_PROBE_DONE_EVENT = None
        cb._CACHED_PRIMARY_VRAM_GB = None

    probe_calls = {"dxgi": 0, "opencl": 0}

    def slow_dxgi():
        probe_calls["dxgi"] += 1
        time.sleep(0.25)
        return [{"device_id": 0, "name": "Test Discrete GPU", "vendor": "AMD", "vram_gb": 16.0, "is_discrete": True, "adapter_type": "Discrete"}]

    def slow_opencl():
        probe_calls["opencl"] += 1
        time.sleep(0.15)
        return {"available": False, "device_name": "", "global_mem_gb": 0.0, "driver_version": ""}

    monkeypatch.setattr(cb, "_probe_dxgi_adapters", slow_dxgi)
    monkeypatch.setattr(cb, "_probe_opencv_opencl_info", slow_opencl)
    monkeypatch.setattr(cb, "_probe_onnxruntime_info", lambda: {"has_directml": True, "has_cuda": False, "providers": ["DmlExecutionProvider", "CPUExecutionProvider"]})

    # Cold non-blocking HTTP call returns immediately (<80ms) with placeholder
    t0 = time.perf_counter()
    cold_res = cb.probe_system_hardware(force_refresh=False, wait=False)
    cold_dt = time.perf_counter() - t0
    assert cold_dt < 0.08
    assert cold_res["probing"] is True

    # Wait for background probe to finish
    for _ in range(40):
        with cb._HW_PROBE_LOCK:
            if cb._CACHED_HW_PROBE is not None and not cb._HW_PROBE_INFLIGHT:
                break
        time.sleep(0.05)

    dxgi_after_cold = probe_calls["dxgi"]
    assert dxgi_after_cold >= 1
    assert probe_calls["opencl"] == 1

    # Warm call must NOT re-run OpenCL or DXGI probes and must return in <100ms
    t1 = time.perf_counter()
    warm_res = cb.probe_system_hardware(force_refresh=False, wait=False)
    warm_dt = time.perf_counter() - t1
    assert warm_dt < 0.10
    assert warm_res["primary_gpu"]["name"] == "Test Discrete GPU"
    assert probe_calls["dxgi"] == dxgi_after_cold
    assert probe_calls["opencl"] == 1

    # save_compute_settings marks cache stale without wiping GPU info
    cb.save_compute_settings({"compute_mode": "directml", "enable_ocr_gpu": False})
    after_save = cb.probe_system_hardware(force_refresh=True, wait=False)
    assert after_save["primary_gpu"]["name"] == "Test Discrete GPU"
    assert after_save["settings"]["compute_mode"] == "directml"


# ---------------------------------------------------------------------------
# 3. Lock contention decoupling + /api/sales/lots cache + async parallel mem
# ---------------------------------------------------------------------------
def test_directory_cache_does_not_hold_mem_cache_lock(tmp_path: Path, monkeypatch):
    import launch_tabulas_hub as hub

    dir_csv = tmp_path / "TCDB_Set_Directory.csv"
    dir_csv.write_text("SID,Set_Name,TCDB_URL,Year,Sport,Manufacturer,Category\n1,2025 Topps Baseball,https://www.tcdb.com/ViewSet.cfm/sid/1,2025,Baseball,Topps,Baseball\n", encoding="utf-8")

    monkeypatch.setattr(hub, "MASTER_DIRECTORY_CSV_FILE", dir_csv)
    monkeypatch.setattr(hub, "SET_CART_JSON_FILE", tmp_path / "set_cart.json")

    with hub._MEM_CACHE_LOCK:
        hub._DIR_MEM_CACHE["mtime"] = -1.0
        hub._DIR_MEM_CACHE["rows"] = []
        hub._DIR_ENRICHED_CACHE["sig"] = None
        hub._DIR_ENRICHED_CACHE["rows"] = []

    def slow_load_dir():
        time.sleep(0.25)
        return pd.read_csv(dir_csv, dtype=str, keep_default_na=False)

    monkeypatch.setattr("Core.scraper_engine.load_tcdb_master_directory", slow_load_dir)

    lock_acquire_ms: list[float] = []
    t_bg = threading.Thread(target=hub._get_cached_directory_records)
    t_bg.start()
    time.sleep(0.05)

    t_lock0 = time.perf_counter()
    with hub._MEM_CACHE_LOCK:
        lock_acquire_ms.append((time.perf_counter() - t_lock0) * 1000.0)
    t_bg.join(timeout=5.0)

    assert lock_acquire_ms[0] < 50.0, f"_MEM_CACHE_LOCK blocked for {lock_acquire_ms[0]:.1f}ms"
    # Second call hits enriched cache
    rows = hub._get_cached_directory_records()
    assert len(rows) == 1
    assert rows[0]["Set_Name"] == "2025 Topps Baseball"


def test_fast_deferred_batch_update_offloads_parallel_memory(tmp_path: Path, monkeypatch):
    import Core.review_api_helpers as rah

    b_dir = tmp_path / "TestBatch"
    b_dir.mkdir()
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    man_p.write_text(
        "SKU,Set,Subset_Parallel,Card_Number,Player,Team,Print_Run,Attributes,Needs_Review,Manual_Override,Front_File,Back_File,Corners_File\n"
        "1021450,2025 Topps Baseball,Base,#453,Esteury Ruiz,Athletics,,,True,False,1021450_F.png,1021450_B.png,\n",
        encoding="utf-8",
    )
    _make_rgb_img(b_dir / "1021450_F.png")
    _make_rgb_img(b_dir / "1021450_B.png")

    mem_threads: list[int] = []
    done_ev = threading.Event()

    def slow_par_mem(bd, rows, meta, skus):
        mem_threads.append(threading.get_ident())
        time.sleep(1.5)
        done_ev.set()

    monkeypatch.setattr(rah, "_record_confirmed_parallel_memory_for_skus", slow_par_mem)
    monkeypatch.setattr("Core.copy_stacker.recompute_batch_copy_stacks", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr("Core.global_scan_queue.sync_user_card_edits_to_queue", lambda *a, **kw: None)
    monkeypatch.setattr(rah, "enrich_batch_cards_for_guided_review", lambda *a, **kw: None)
    monkeypatch.delenv("TABULAS_SYNC_PARALLEL_MEMORY", raising=False)

    caller_tid = threading.get_ident()
    t0 = time.perf_counter()
    res = rah.fast_deferred_batch_update(
        b_dir,
        "TestBatch",
        [{"SKU": "1021450", "Needs_Review": "False"}],
        get_checklist_df_fn=lambda _s: pd.DataFrame(),
    )
    dt = time.perf_counter() - t0
    assert res["ok"] is True
    assert dt < 0.50, f"fast_deferred_batch_update blocked for {dt:.3f}s"
    assert done_ev.wait(timeout=3.0)
    assert mem_threads and mem_threads[0] != caller_tid


# ---------------------------------------------------------------------------
# 4. Ghost prior-session worker completion & domain-scoped invalidation
# ---------------------------------------------------------------------------
def test_lanes_snapshot_tags_prior_session_and_app_jsx_scopes_domains():
    import launch_tabulas_hub as hub

    snap = hub._build_empty_lanes_snapshot()
    assert "server_boot_epoch" in snap
    assert "server_session_id" in snap

    app_text = Path(__file__).resolve().parent.parent / "App.jsx"
    src = app_text.read_text(encoding="utf-8-sig")
    assert "function classifyCompletedJobDomains(finishedJobs)" in src
    assert "lanesBaselineSeededRef" in src
    assert "notifiedCompletionKeysRef" in src
    assert "st?.prior_session" in src
    assert "jt === 'stage2_polish'" in src
    assert "'crawl_tcdb_directory'" in src


# ---------------------------------------------------------------------------
# 5. Tier-4 visual search wall-clock cap
# ---------------------------------------------------------------------------
def test_tier4_visual_search_respects_wall_clock_cap(monkeypatch):
    import Core.vision_grader as vg

    df = pd.DataFrame(
        [
            {
                "Set": "2025 Topps Baseball",
                "Subset": "Base",
                "Card Number": str(i),
                "Player": f"Player {i}",
                "Team": "Team A",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": str(i),
                "norm_player": f"player {i}",
                "norm_team": "team a",
            }
            for i in range(1, 51)
        ]
    )

    reviewed_by_card = {
        ("2025TOPPSBASEBALL", str(i)): [("Base", None, None, f"fake_{i}_F.jpg", "")]
        for i in range(1, 51)
    }

    def slow_lazy_vec(_path: str):
        time.sleep(0.05)
        v = np.zeros(16, dtype=np.float32)
        v[0] = 1.0
        return v

    monkeypatch.setattr(vg, "_get_lazy_visual_feature_vector", slow_lazy_vec)
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(vg, "_compute_visual_feature_vector", lambda *a, **kw: np.ones(16, dtype=np.float32))

    q_img = Image.new("RGB", (100, 140), (128, 128, 128))
    logs: list[str] = []
    t0 = time.perf_counter()
    vg._search_set_visually(
        front_img=q_img,
        front_box=(0, 0, 100, 140),
        back_img=None,
        back_box=None,
        set_name="2025 Topps Baseball",
        preferred_subset="Base",
        active_root_df=df,
        parallels_map={},
        template_catalog={},
        reviewed_by_card=reviewed_by_card,
        log_cb=logs.append,
        deadline_mono=time.perf_counter() + 0.15,
    )
    dt = time.perf_counter() - t0
    assert dt < 0.45, f"Tier 4 visual search exceeded deadline cap ({dt:.3f}s)"
    assert any("Tier 4 Budget Cap" in m for m in logs)
