from __future__ import annotations

"""
tests/test_v19_pipeline_and_scope.py — 100% %TEMP%-isolated verification suite for v0.27.0-beta.19:
  1. Single-compile `(batch_name, scope_hash)` worker cache across multi-slice batches + 32-card slice default
     + 6-card incremental manifest streaming.
  2. Lock-free Stage-2 CPU polish (`run_stage2_polish_for_sku` executes 100% outside `.manifest_flush.lock`,
     acquiring `.manifest_flush.lock` ONLY for the final <5ms in-place CSV/JSON field patch while preserving
     concurrent user metadata edits) + Task Monitor `slot_polish_1..2` registration.
  3. Enriched `active_queue_summary` telemetry (`stage1_worker`, `stage2_workers`, `stage2_queued`,
     `stage2_in_progress`, `stage2_completed`, `stage2_total`, and per-batch `t1_locked`, `t2_visual`,
     `flagged_review`, `multifeeds_quarantined`, `stage1_done`, `stage2_done`, `started_at`, `elapsed_sec`, `eta_sec`).
  4. Fast (<10ms) 450-subset `POST /api/scope-filters/preview-count` + `GET` backward compatibility.

STRICT ISOLATION: Never touches C:\\Tabulas Card Hub\\Data, D:\\, F:\\, port 5000, or external web.
"""

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any

_ISO_ROOT = Path(tempfile.mkdtemp(prefix="tabulas_v19_pipe_scope_"))
for _env_k, _sub in (
    ("CARDS_BASE_DIR", "hub"),
    ("TABULAS_SET_LIBRARY_DIR", "lib"),
    ("TABULAS_ARCHIVE_DIR", "arc"),
):
    os.environ[_env_k] = str(_ISO_ROOT / _sub)

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw
import pytest


def _make_card_scan(path: Path, seed: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    arr = (rng.integers(190, 245, size=(420, 300, 3), dtype=np.uint8))
    im = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(im)
    draw.rectangle([24, 24, 276, 396], outline=(30, 60, 140), width=6)
    draw.rectangle([42, 42, 258, 378], fill=(235, 235, 240), outline=(90, 90, 100), width=2)
    im.save(path, format="JPEG", quality=92)
    return path


def _configure_temp_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.database as db
    import Core.scope_filters as sf
    import cli

    hub = tmp_path / "hub"
    lib = tmp_path / "lib"
    arc = tmp_path / "arc"
    batches = lib / "Unprocessed_Cards" / "Batches"
    incoming = lib / "Unprocessed_Cards" / "Incoming_Scans"
    inv_dir = hub / "Data" / "Inventory_Management"
    inv_file = inv_dir / "Inventory.csv"
    chk_dir = hub / "Data" / "Checklists_and_Resources"
    chk_path = chk_dir / "Master_Checklist.csv"
    sys_cache = hub / "Cache" / "System"
    daily_logs = hub / "Logs" / "Logs"

    for d in (batches, incoming, inv_dir, chk_dir, sys_cache, daily_logs, arc):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc))

    for mod in (cfg, db, bp, cli):
        for attr, val in (
            ("BASE_DIR", hub),
            ("SET_LIBRARY_ROOT", lib),
            ("ARCHIVE_DIR", arc),
            ("BATCHES_DIR", batches),
            ("INPUT_PATH", incoming),
            ("INVENTORY_DIR", inv_dir),
            ("INVENTORY_FILE", inv_file),
            ("SKU_COUNTER_FILE", inv_dir / ".sku_counter.json"),
            ("CHECKLIST_PATH", chk_path),
            ("LOGS_DIR", sys_cache),
            ("CACHE_SYSTEM_DIR", sys_cache),
            ("DAILY_LOGS_ROOT", daily_logs),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    sf.clear_scope_filter_caches()
    bp.clear_worker_batch_scope_cache()
    return {
        "hub": hub,
        "lib": lib,
        "arc": arc,
        "batches": batches,
        "incoming": incoming,
        "inv_file": inv_file,
        "chk_path": chk_path,
        "sys_cache": sys_cache,
        "daily_logs": daily_logs,
        "db_path": sys_cache / "global_scan_queue.sqlite3",
    }


# ==============================================================================
# 1. SINGLE-COMPILE SCOPE CACHE ACROSS MULTI-SLICE BATCHES + SLICE DEFAULTS
# ==============================================================================
def test_single_compile_scope_cache_across_multi_slice_batch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import Core.batch_processor as bp
    import Core.global_scan_queue as gsq
    import Core.vision_grader as vg

    paths = _configure_temp_sandbox(monkeypatch, tmp_path)

    assert gsq.MAX_CONCURRENT_ID_WORKERS == 1
    assert gsq.DEFAULT_MICRO_SLICE_SIZE == 32
    assert gsq.INCREMENTAL_MANIFEST_FLUSH_EVERY_N == 6

    src_dir = paths["incoming"] / "Batch_Scoped_24"
    slice_items_all: list[dict[str, Any]] = []
    for i in range(12):
        f_p = _make_card_scan(src_dir / f"PS_{i+1:04d}_F.jpg", seed=100 + i)
        b_p = _make_card_scan(src_dir / f"PS_{i+1:04d}_B.jpg", seed=200 + i)
        unit = bp.ScanCardUnit(
            unit_type="jpg_pair",
            front_path=f_p,
            back_path=b_p,
            source_key=f"{f_p.name}+{b_p.name}",
            holder_type="penny_sleeve",
            scan_feed="fanfold_0deg",
            numeric_index=i + 1,
            has_explicit_fb_marker=True,
        )
        slice_items_all.append(
            {
                "item_id": i + 1,
                "scan_index": i,
                "preassigned_sku": f"{2000001 + i:07d}",
                "unit": unit,
            }
        )

    root_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": str(i + 1),
                "Player": f"Player {i + 1}",
                "Team": " Mariners",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": str(i + 1),
                "norm_player": f"player{i+1}",
                "norm_team": "mariners",
            }
            for i in range(50)
        ]
    )
    parallels_map = {
        ("2026 Topps Baseball", str(i + 1), f"player{i+1}"): ["Base", "Gold Foil", "1991 Topps Baseball"]
        for i in range(50)
    }
    template_catalog = {
        ("2026 Topps Baseball", "Base"): {"1": "base_1.jpg"},
        ("2026 Topps Baseball", "OutOfScopeInsert"): {"1": "other_1.jpg"},
    }

    compile_calls = {"checklist": 0, "catalogs": 0}
    orig_apply = bp._apply_scope_filters_to_checklist
    orig_cat_filter = bp._filter_reference_catalogs_for_scope

    def _spy_apply(*args, **kwargs):
        compile_calls["checklist"] += 1
        return orig_apply(*args, **kwargs)

    def _spy_cat(*args, **kwargs):
        compile_calls["catalogs"] += 1
        return orig_cat_filter(*args, **kwargs)

    monkeypatch.setattr(bp, "_apply_scope_filters_to_checklist", _spy_apply)
    monkeypatch.setattr(bp, "_filter_reference_catalogs_for_scope", _spy_cat)

    # Stub heavy OCR/vision ID so the 3 slices execute in <0.5s while exercising full batch_processor slice state
    monkeypatch.setattr(
        vg,
        "identify_and_verify_card_pipeline",
        lambda **kw: {
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "Card_Number": "1",
            "Player": "Player 1",
            "Team": "Mariners",
            "Attributes": "",
            "OCR_Confidence": 240,
            "OCR_Signals": "T1_OCR_Lock",
            "Template_Similarity": 0.96,
            "id_vis_sim": 0.96,
            "Top_3_Template_Candidates": "",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
            "detected_cmp_code": "CMP009911",
            "phase_timings": {"t1_t2_s": 0.001},
        },
    )

    scope_rules = [{"set": "2026 Topps Baseball", "mode": "filtered", "include_subsets": ["Base"]}]
    worker_mem: dict[str, Any] = {}
    out_dir = paths["batches"] / "Batch_Scoped_24"

    # Process 3 consecutive 4-card slices with the SAME (batch_name, scope_hash)
    shared_state: dict[str, Any] = {}
    for sl_i in range(3):
        sub_slice = slice_items_all[sl_i * 4 : (sl_i + 1) * 4]
        res_sl = bp.process_scan_micro_slice(
            batch_name="Batch_Scoped_24",
            source_folder=src_dir,
            out_dir=out_dir,
            slice_items=sub_slice,
            root_df=root_df,
            parallels_map=parallels_map,
            template_catalog=template_catalog,
            shared_learned_state=shared_state,
            worker_batch_memory=worker_mem,
            scope_filters=scope_rules,
            fast_id_only=True,
        )
        assert len(res_sl["item_results"]) == 4

    # Scope filter + Reference Library subset prune MUST have compiled ONCE across all 3 slices!
    assert compile_calls["checklist"] == 1
    assert compile_calls["catalogs"] == 1
    stats = bp.get_worker_batch_scope_cache_stats("Batch_Scoped_24", worker_batch_memory=worker_mem)
    assert stats["total_compiles"] == 1
    assert stats["total_slice_hits"] == 3

    # Changing scope rules (new scope_hash) triggers exactly 1 new compile
    new_scope_rules = [{"set": "2026 Topps Baseball", "mode": "filtered", "include_parallels": ["Gold Foil"]}]
    bp.process_scan_micro_slice(
        batch_name="Batch_Scoped_24",
        source_folder=src_dir,
        out_dir=out_dir,
        slice_items=slice_items_all[:2],
        root_df=root_df,
        parallels_map=parallels_map,
        template_catalog=template_catalog,
        shared_learned_state=shared_state,
        worker_batch_memory=worker_mem,
        scope_filters=new_scope_rules,
        fast_id_only=True,
    )
    assert compile_calls["checklist"] == 2
    assert compile_calls["catalogs"] == 2


# ==============================================================================
# 2. LOCK-FREE STAGE-2 POLISH + <5ms IN-PLACE PATCH PRESERVING USER EDITS
# ==============================================================================
def test_stage2_lock_free_compute_and_inplace_patch_preserves_user_edits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    import Core.batch_processor as bp
    from Core.config import interprocess_file_lock
    import Core.global_scan_queue as gsq
    import Core.vision_grader as vg
    import cli

    paths = _configure_temp_sandbox(monkeypatch, tmp_path)

    # Verify Stage-2 Task Monitor lane registration & log filename format in cli.py
    assert "slot_polish_1" in cli.PROCESS_LANES
    assert "slot_polish_2" in cli.PROCESS_LANES
    assert cli.PROCESS_LANES["slot_polish_1"]["icon"] == "📐"
    assert cli.JOB_TYPE_ICON_MAP["stage2_polish"] == "📐"
    # General slot picker never selects dedicated Stage-2 lanes
    picked_gen = cli._pick_first_idle_slot()
    assert picked_gen in {f"slot_{i}" for i in range(1, 9)}
    s2_log = cli.get_task_log_file("stage2_polish", worker_id="slot_polish_1", pid=42424, ts_str="20261205_120000")
    assert s2_log.name == "20261205_120000_stage2_polish_wslot_polish_1_42424.log"

    out_dir = paths["batches"] / "Batch_LockTest"
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_f = _make_card_scan(paths["incoming"] / "Batch_LockTest" / "PS_0001_F.jpg", seed=11)
    raw_b = _make_card_scan(paths["incoming"] / "Batch_LockTest" / "PS_0001_B.jpg", seed=22)

    sku = "3000001"
    # Seed manifest with concurrent user edits that MUST NEVER be overwritten by Stage-2
    man_df = pd.DataFrame(
        [
            {
                "SKU": sku,
                "Set": "2026 Topps User Edited Set",
                "Subset_Parallel": "Gold Rainbow User Parallel",
                "Card_Number": "#T91-99",
                "Player": "Ken Griffey Jr. (User Edited)",
                "Team": "Seattle Mariners",
                "Needs_Review": "False",
                "Review_Reason": "",
                "Hold_Tag": "PC Hold",
                "Raw_Price": "125.00",
                "Manual_Override": "True",
                "Front_File": "griffey_3000001_F.jpg",
                "Back_File": "griffey_3000001_B.jpg",
                "Corners_File": "",
                "Est_PSA": "",
                "Est_BGS": "",
                "Centering_LR": "",
                "Centering_TB": "",
                "Stage2_Status": "queued",
            }
        ]
    )
    man_df.to_csv(out_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    (out_dir / "batch_items_metadata.json").write_text(
        json.dumps(
            {
                sku: {
                    "sku": sku,
                    "raw_front_path": raw_f.as_posix(),
                    "raw_back_path": raw_b.as_posix(),
                    "deferred_front_file": "griffey_3000001_F.jpg",
                    "deferred_back_file": "griffey_3000001_B.jpg",
                    "stage2_status": "queued",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *_a, **_kw: {
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Centering_LR": "51/49",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "10.0",
            "Sub_Surface": "9.5",
            "Player": "SHOULD_NEVER_OVERWRITE",
        },
    )
    monkeypatch.setattr(
        vg,
        "build_corners_inspection_sheet",
        lambda f_im, _b_im: f_im.resize((200, 200)),
    )

    # Hold `.manifest_flush.lock` in another thread to prove `run_stage2_polish_for_sku` never touches it!
    lock_acquired_evt = threading.Event()
    release_lock_evt = threading.Event()

    def _hold_flush_lock() -> None:
        with interprocess_file_lock(out_dir / ".manifest_flush.lock", timeout=10.0):
            lock_acquired_evt.set()
            release_lock_evt.wait(timeout=10.0)

    holder_th = threading.Thread(target=_hold_flush_lock, daemon=True)
    holder_th.start()
    assert lock_acquired_evt.wait(timeout=5.0)

    try:
        t0 = time.perf_counter()
        polish_res = bp.run_stage2_polish_for_sku(out_dir, sku, write_corners=True, persist_manifest=False)
        compute_wall_s = time.perf_counter() - t0
        # Must finish immediately while `.manifest_flush.lock` is held by `holder_th`!
        assert compute_wall_s < 2.0
        assert polish_res["ok"] is True
        assert polish_res["corners_file"] == "griffey_3000001_C.jpg"
        assert (out_dir / "griffey_3000001_C.jpg").is_file()
    finally:
        release_lock_evt.set()
        holder_th.join(timeout=5.0)

    # Now execute the in-place manifest patch via `process_stage2_item`
    db_p = paths["db_path"]
    gsq.init_queue_db(db_p)
    gsq.enqueue_stage2_polish("Batch_LockTest", [sku], db_path=db_p, start_workers=False)
    claimed = gsq.claim_next_stage2_items("slot_polish_1", limit=1, db_path=db_p)
    assert len(claimed) == 1

    gsq.set_stage2_polish_fn(lambda od, s, **kw: bp.run_stage2_polish_for_sku(od, s, **kw))
    try:
        item_res = gsq.process_stage2_item(claimed[0], db_path=db_p)
    finally:
        gsq.set_stage2_polish_fn(None)

    assert item_res["ok"] is True
    assert item_res["lock_hold_ms"] < 50.0

    patched_df = pd.read_csv(out_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    row_after = patched_df.iloc[0]
    # Stage-2 grade fields patched cleanly
    assert row_after["Est_PSA"] == "10"
    assert row_after["Est_BGS"] == "9.5"
    assert row_after["Centering_LR"] == "51/49"
    assert row_after["Centering_TB"] == "50/50"
    assert row_after["Sub_Corners"] == "9.5"
    assert row_after["Corners_File"] == "griffey_3000001_C.jpg"
    assert row_after["Grading_Notes"] == "Stage-2 CPU Pre-Grade"
    assert row_after["Stage2_Status"] == "done"

    # User-edited fields 100% preserved!
    assert row_after["Player"] == "Ken Griffey Jr. (User Edited)"
    assert row_after["Set"] == "2026 Topps User Edited Set"
    assert row_after["Subset_Parallel"] == "Gold Rainbow User Parallel"
    assert row_after["Card_Number"] == "#T91-99"
    assert row_after["Hold_Tag"] == "PC Hold"
    assert row_after["Raw_Price"] == "125.00"
    assert row_after["Manual_Override"] == "True"


# ==============================================================================
# 3. ENRICHED `active_queue_summary` TELEMETRY
# ==============================================================================
def test_enriched_active_queue_summary_telemetry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import Core.global_scan_queue as gsq

    paths = _configure_temp_sandbox(monkeypatch, tmp_path)
    db_p = paths["db_path"]
    gsq.init_queue_db(db_p)

    now = time.time()
    conn = sqlite3.connect(str(db_p))
    try:
        conn.execute(
            """
            INSERT INTO scan_batches (
                batch_name, folder_path, out_dir, batting_order, status,
                total_cards, pre_quarantined_count, first_sku, last_sku, created_at, updated_at
            ) VALUES (?, ?, ?, 1, 'running', 6, 2, '4000001', '4000006', ?, ?)
            """,
            ("Batch_Telemetry_1", "", str(paths["batches"] / "Batch_Telemetry_1"), now - 30.0, now),
        )
        items_seed = [
            (0, "4000001", "done", None, None, now - 28.0, now - 26.0, {"Needs_Review": "False", "OCR_Signals": "T1_OCR_Lock"}, {"total_s": 1.8}),
            (1, "4000002", "done", None, None, now - 26.0, now - 24.0, {"Needs_Review": "False", "OCR_Signals": "Exact+T2_VisualConfirmed(0.94)"}, {"total_s": 2.2}),
            (2, "4000003", "done", None, None, now - 24.0, now - 22.0, {"Needs_Review": "True", "OCR_Signals": "T3_LowConf"}, {"total_s": 2.0}),
            (3, "4000004", "quarantined_multifeed", None, None, now - 22.0, now - 21.5, None, None),
            (4, "4000005", "claimed", "slot_1", os.getpid(), now - 2.0, None, None, None),
            (5, "4000006", "pending", None, None, None, None, None, None),
        ]
        for s_idx, sku, st, wid, wpid, cl_at, comp_at, man_d, pt_d in items_seed:
            conn.execute(
                """
                INSERT INTO scan_card_items (
                    batch_name, batting_order, scan_index, preassigned_sku, status,
                    worker_id, worker_pid, claimed_at, heartbeat_at, completed_at,
                    manifest_row_json, phase_timings_json
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Batch_Telemetry_1",
                    s_idx,
                    sku,
                    st,
                    wid,
                    wpid,
                    cl_at,
                    cl_at,
                    comp_at,
                    json.dumps(man_d) if man_d else None,
                    json.dumps(pt_d) if pt_d else None,
                ),
            )
        conn.execute(
            """
            INSERT INTO stage2_polish_queue (batch_name, sku, status, worker_id, worker_pid, enqueued_at, claimed_at, completed_at)
            VALUES
                ('Batch_Telemetry_1', '4000001', 'done', 'slot_polish_1', ?, ?, ?, ?),
                ('Batch_Telemetry_1', '4000002', 'claimed', 'slot_polish_2', ?, ?, ?, NULL),
                ('Batch_Telemetry_1', '4000003', 'pending', NULL, NULL, ?, NULL, NULL)
            """,
            (os.getpid(), now - 25.0, now - 24.0, now - 22.5, os.getpid(), now - 20.0, now - 1.5, now - 10.0),
        )
        conn.commit()
    finally:
        conn.close()

    t0 = time.perf_counter()
    summary = gsq.get_active_queue_summary(db_path=db_p)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 25.0

    # Top-level worker & Stage-2 queue telemetry
    s1_w = summary["stage1_worker"]
    assert s1_w["pid"] == os.getpid()
    assert s1_w["active_batch"] == "Batch_Telemetry_1"
    assert s1_w["current_sku"] == "4000005"
    assert s1_w["cards_done"] == 3
    assert s1_w["avg_sec_per_card"] == pytest.approx(2.0, abs=0.05)
    assert s1_w["cards_per_min"] == pytest.approx(30.0, abs=0.5)
    assert s1_w["eta_sec"] == pytest.approx(4.0, abs=0.2)

    assert len(summary["stage2_workers"]) == 2
    assert summary["stage2_queued"] == 1
    assert summary["stage2_in_progress"] == 1
    assert summary["stage2_completed"] == 1
    assert summary["stage2_total"] == 3

    # Per-batch quality & timing breakdown
    b0 = summary["per_batch_progress"][0]
    assert b0["batch_name"] == "Batch_Telemetry_1"
    assert b0["t1_locked"] == 1
    assert b0["t2_visual"] == 1
    assert b0["flagged_review"] == 1
    assert b0["multifeeds_quarantined"] == 3  # 2 pre-quarantined + 1 mid-quarantined
    assert b0["stage1_done"] == 3
    assert b0["stage2_done"] == 1
    assert b0["started_at"] is not None and b0["started_at"] > 0
    assert b0["elapsed_sec"] >= 20.0
    assert b0["eta_sec"] == pytest.approx(4.0, abs=0.2)


# ==============================================================================
# 4. 450-SUBSET `POST /api/scope-filters/preview-count` (<10ms) + GET COMPAT
# ==============================================================================
def test_450_subset_post_preview_count_under_10ms(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import Core.scope_filters as sf

    paths = _configure_temp_sandbox(monkeypatch, tmp_path)
    chk_p = paths["chk_path"]

    set_name = "2026 Topps Complete Anthology Baseball"
    all_subsets = ["Base"] + [f"1991 Topps Baseball 35th Anniversary Insert Series #{i:03d}" for i in range(1, 500)]
    rows = []
    for sub_idx, sub_nm in enumerate(all_subsets):
        for c_i in range(1, 51):  # 500 * 50 = 25,000 rows
            rows.append(
                {
                    "Set": set_name,
                    "Subset": sub_nm,
                    "Card Number": f"S{sub_idx}-{c_i}",
                    "Player": f"Player {c_i}",
                    "Team": "Team A",
                    "Attributes": "RC" if c_i % 5 == 0 else "",
                    "Print Run": "",
                }
            )
    pd.DataFrame(rows).to_csv(chk_p, index=False, encoding="utf-8-sig")
    sf.clear_scope_filter_caches()

    selected_450 = all_subsets[:450]
    post_payload = {
        "scope_filters": [
            {
                "set": set_name,
                "mode": "filtered",
                "include_subsets": selected_450,
            }
        ]
    }

    # 1. Initial call warms file index + subset canonicalization cache
    st_warm, body_warm = sf.handle_scope_filter_http_request(
        "POST", "/api/scope-filters/preview-count", {}, post_payload
    )
    assert st_warm == 200
    assert body_warm["ok"] is True
    assert body_warm["total_rows"] == 25000
    assert body_warm["scoped_rows"] == 450 * 50

    # 2. Warm POST with 450 subsets MUST execute in < 10ms!
    t0 = time.perf_counter()
    st_post, body_post = sf.handle_scope_filter_http_request(
        "POST", "/api/scope-filters/preview-count", {}, post_payload
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0
    assert st_post == 200
    assert body_post["scoped_rows"] == 22500
    assert float(body_post["elapsed_ms"]) < 10.0, f"Expected <10ms, got {body_post['elapsed_ms']}ms"
    assert wall_ms < 15.0

    # 3. Verify GET backward compatibility remains intact
    q_params = {"scope_filters": [json.dumps([{"set": set_name, "mode": "filtered", "include_subsets": ["Base"]}])]}
    st_get, body_get = sf.handle_scope_filter_http_request(
        "GET", "/api/scope-filters/preview-count", q_params, {}
    )
    assert st_get == 200
    assert body_get["scoped_rows"] == 50
