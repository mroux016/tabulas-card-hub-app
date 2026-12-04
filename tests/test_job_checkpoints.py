"""Isolated offline tests for Universal Pause/Stop Checkpointing & One-Click Resume.

Covers:
1. Core/job_checkpoints.py atomic save/load/list/complete/delete lifecycle.
2. Cooperative Pause & Stop writing valid atomic checkpoints for:
   - scan_ingest (Core/batch_processor.py + cli.run_background_job_from_file)
   - reprocess_batch_cards (cli.run_background_job_from_file)
   - build_neural_index (Core/neural_vision.py + cli.run_background_job_from_file)
3. Resuming a stopped scan_ingest batch via POST /api/jobs/resume-checkpoint skips
   already-completed cards, finishes remaining cards with zero duplicate SKUs, and
   clears the checkpoint on completion.
4. GET /api/jobs/checkpoints, GET /api/lanes (resumable_checkpoints), and
   POST /api/jobs/discard-checkpoint.
"""

from __future__ import annotations

import csv
import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
from PIL import Image


def _make_rgb_image(path: Path, rgb: tuple[int, int, int] = (40, 120, 200), size: tuple[int, int] = (120, 168)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    Image.fromarray(arr).save(path, format="PNG" if path.suffix.lower() == ".png" else "JPEG")
    return path


def _make_fake_handler(hub_mod):
    class _FakeHandler(hub_mod._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses: list[tuple[int, object]] = []
            self.wfile = io.BytesIO()

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

    return _FakeHandler


def _invoke_get(hub_mod, path: str):
    h = _make_fake_handler(hub_mod)()
    h.path = path
    h.do_GET()
    assert h.responses
    return h.responses[0]


def _invoke_post(hub_mod, path: str, payload: dict):
    body = json.dumps(payload).encode("utf-8")
    h = _make_fake_handler(hub_mod)()
    h.path = path
    h.headers = {"Content-Length": str(len(body))}
    h.rfile = io.BytesIO(body)
    h.do_POST()
    assert h.responses
    return h.responses[0]


def test_checkpoint_store_atomic_crud(tmp_path: Path):
    from Core.job_checkpoints import (
        delete_job_checkpoint,
        get_checkpoint_path,
        list_resumable_checkpoints,
        load_job_checkpoint,
        mark_checkpoint_completed,
        save_job_checkpoint,
    )

    logs_dir = tmp_path / "Logs"
    cp1 = save_job_checkpoint(
        "scan_batch_alpha",
        lane="slot_1",
        job_type="scan_ingest",
        label="Ingest Batch Alpha",
        payload={"batch_names": ["Batch_Alpha"], "locked_set": "2025 Topps"},
        progress={"done": 2, "total": 5, "current_item": "Card 2"},
        completed_keys=["scan_001.png+scan_002.png", "scan_003.png+scan_004.png", "scan_001.png+scan_002.png"],
        batch_name="Batch_Alpha",
        reason="paused",
        logs_dir=logs_dir,
    )
    cp_file = get_checkpoint_path("scan_batch_alpha", logs_dir=logs_dir)
    assert cp_file.exists()
    assert cp_file.name == "checkpoint_scan_batch_alpha.json"
    assert cp1["completed_keys"] == ["scan_001.png+scan_002.png", "scan_003.png+scan_004.png"]
    assert cp1["reason"] == "paused"

    loaded = load_job_checkpoint("scan_batch_alpha", logs_dir=logs_dir)
    assert loaded is not None
    assert loaded["job_type"] == "scan_ingest"
    assert loaded["progress"]["done"] == 2
    assert loaded["progress"]["total"] == 5

    time.sleep(0.02)
    save_job_checkpoint(
        "neural_idx_1",
        lane="slot_2",
        job_type="build_neural_index",
        label="Build Neural Index",
        payload={"set_filter": "2025 Topps"},
        progress={"done": 10, "total": 40, "current_item": "Embedded 10/40"},
        completed_keys=["k1", "k2"],
        batch_name="2025 Topps",
        reason="stopped",
        logs_dir=logs_dir,
    )
    listed = list_resumable_checkpoints(logs_dir=logs_dir)
    assert [c["checkpoint_id"] for c in listed] == ["neural_idx_1", "scan_batch_alpha"]

    assert mark_checkpoint_completed("scan_batch_alpha", logs_dir=logs_dir) is True
    assert load_job_checkpoint("scan_batch_alpha", logs_dir=logs_dir) is None
    assert [c["checkpoint_id"] for c in list_resumable_checkpoints(logs_dir=logs_dir)] == ["neural_idx_1"]

    assert delete_job_checkpoint("neural_idx_1", logs_dir=logs_dir) is True
    assert delete_job_checkpoint("neural_idx_1", logs_dir=logs_dir) is False
    assert list_resumable_checkpoints(logs_dir=logs_dir) == []


def test_reprocess_batch_cards_cooperative_stop_pause_and_resume(tmp_path: Path, monkeypatch):
    import cli
    import Core.config as cfg
    from Core.job_checkpoints import list_resumable_checkpoints

    logs_dir = tmp_path / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    batch_dir = tmp_path / "Batches" / "Batch_Reproc"
    batch_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", logs_dir / "active_job.log")
    monkeypatch.setattr(cli, "init_worker_compute_backend", lambda **_kw: None)
    monkeypatch.setattr(cli, "release_gpu_worker_slot", lambda: None)
    monkeypatch.setattr(cli, "ensure_directories", lambda: logs_dir.mkdir(parents=True, exist_ok=True))

    processed_log: list[str] = []

    def _fake_reprocess_batch_cards(batch_dir, skus, progress_callback=None, log_cb=None, **_kw):
        total = len(skus)
        for i, sku in enumerate(skus, 1):
            processed_log.append(sku)
            # Trigger cooperative stop right after SKU #1 on the first run
            if sku == "1000001":
                cli.get_lane_stop_file("slot_2").write_text('{"stopped_at":"now"}', encoding="utf-8")
            if progress_callback:
                progress_callback(i, total, {
                    "SKU": sku,
                    "Set": "2025 Topps",
                    "Card_Number": f"#{i}",
                    "Player": f"Player {sku}",
                    "Subset_Parallel": "Base",
                    "OCR_Confidence": "200",
                    "Template_Similarity": "0.95",
                })
        return {"success": True, "processedCount": len(skus), "skus": skus}

    monkeypatch.setattr(cli, "reprocess_batch_cards_list", _fake_reprocess_batch_cards)

    # 1. Run job -> stops cooperatively after 1000001 and saves checkpoint
    p1 = logs_dir / "job1.json"
    p1.write_text(json.dumps({
        "lane": "slot_2",
        "job_type": "reprocess_batch_cards",
        "title": "Reprocess Batch_Reproc",
        "payload": {
            "batch_dir": str(batch_dir),
            "skus": ["1000001", "1000002", "1000003"],
            "_checkpoint_id": "cp_reproc_test",
        },
    }), encoding="utf-8")
    cli.run_background_job_from_file(p1)

    assert processed_log == ["1000001"]
    cps = list_resumable_checkpoints(logs_dir=logs_dir)
    assert len(cps) == 1
    assert cps[0]["checkpoint_id"] == "cp_reproc_test"
    assert cps[0]["job_type"] == "reprocess_batch_cards"
    assert cps[0]["reason"] == "stopped"
    assert cps[0]["completed_keys"] == ["1000001"]

    # 2. Resume from checkpoint -> skips 1000001, finishes 1000002 & 1000003, clears checkpoint
    processed_log.clear()
    p2 = logs_dir / "job2.json"
    p2.write_text(json.dumps({
        "lane": "slot_2",
        "job_type": "reprocess_batch_cards",
        "title": "Reprocess Batch_Reproc",
        "payload": {
            **cps[0]["payload"],
            "_checkpoint_id": cps[0]["checkpoint_id"],
            "_completed_keys": cps[0]["completed_keys"],
        },
    }), encoding="utf-8")
    cli.run_background_job_from_file(p2)

    assert processed_log == ["1000002", "1000003"]
    assert list_resumable_checkpoints(logs_dir=logs_dir) == []


def test_build_neural_index_cooperative_pause_and_stop_checkpoint(tmp_path: Path, monkeypatch):
    import cli
    import Core.config as cfg
    import Core.neural_vision as nv
    from Core.job_checkpoints import list_resumable_checkpoints

    logs_dir = tmp_path / "Logs"
    cache_dir = tmp_path / "Cache"
    ref_dir = tmp_path / "Reference_Library"
    rev_dir = tmp_path / "_My_Collection"
    set_dir = ref_dir / "2025_Topps_Test"
    logs_dir.mkdir(parents=True)
    cache_dir.mkdir(parents=True)
    rev_dir.mkdir(parents=True)

    # Create 6 valid card images so batch_size=4 splits into 2 slices
    for i in range(1, 7):
        _make_rgb_image(
            set_dir / f"[2025_Topps_Test]_[Base]_[#{i}]_[Player_{i}]_[TCDB{1000+i}]_F.jpg",
            (20 * i, 80, 160),
            size=(64, 96),
        )

    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", logs_dir / "active_job.log")
    monkeypatch.setattr(cli, "init_worker_compute_backend", lambda **_kw: None)
    monkeypatch.setattr(cli, "release_gpu_worker_slot", lambda: None)
    monkeypatch.setattr(cli, "ensure_directories", lambda: logs_dir.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(nv, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(nv, "REVIEWED_CARDS_DIR", rev_dir)
    monkeypatch.setattr(nv, "NEURAL_EMBEDDINGS_CACHE_FILE", cache_dir / "neural_embeddings_v1.pkl")
    monkeypatch.setattr(nv, "ensure_directories", lambda: None)
    monkeypatch.setattr(nv, "load_compute_settings", lambda: {"enable_multiregion_neural": False})

    class _FakeEngine:
        is_ready = True
        active_provider = "CPUFake"
        model_path = Path("dinov2_fake.onnx")

        def ensure_loaded(self):
            return True

        def extract_descriptors_batch(self, crops_rgb, batch_size=4, include_color_foil=False):
            # Trigger pause + stop after the first slice executes
            cli.get_lane_pause_file("slot_3").write_text('{"reason":"paused"}', encoding="utf-8")

            def _switch_pause_to_stop():
                time.sleep(0.15)
                cli.get_lane_stop_file("slot_3").write_text('{"stopped_at":"now"}', encoding="utf-8")
                cli.get_lane_pause_file("slot_3").unlink(missing_ok=True)

            threading.Thread(target=_switch_pause_to_stop, daemon=True).start()
            return [{"vec": np.ones(8, dtype=np.float32)} for _ in crops_rgb]

    monkeypatch.setattr(nv, "get_neural_embedding_engine", lambda load_now=True: _FakeEngine())

    saved_reasons: list[str] = []
    orig_save = cli.save_job_checkpoint

    def _spy_save(*args, **kwargs):
        saved_reasons.append(str(kwargs.get("reason", "")))
        return orig_save(*args, **kwargs)

    monkeypatch.setattr(cli, "save_job_checkpoint", _spy_save)

    job_f = logs_dir / "neural_job.json"
    job_f.write_text(json.dumps({
        "lane": "slot_3",
        "job_type": "build_neural_index",
        "title": "Build Neural Index",
        "payload": {"batch_size": 4, "_checkpoint_id": "cp_neural_test"},
    }), encoding="utf-8")
    cli.run_background_job_from_file(job_f)

    assert "paused" in saved_reasons
    assert "stopped" in saved_reasons
    cps = list_resumable_checkpoints(logs_dir=logs_dir)
    assert len(cps) == 1
    assert cps[0]["checkpoint_id"] == "cp_neural_test"
    assert cps[0]["job_type"] == "build_neural_index"
    assert len(cps[0]["completed_keys"]) == 4
    assert (cache_dir / "neural_embeddings_v1.pkl").exists()


def test_scan_ingest_stop_resume_via_api_zero_duplicate_skus_and_clears_checkpoint(tmp_path: Path, monkeypatch):
    import cli
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.vision_grader as vg
    import launch_tabulas_hub as hub
    from Core.job_checkpoints import list_resumable_checkpoints

    logs_dir = tmp_path / "Logs"
    batches_dir = tmp_path / "Batches"
    incoming_dir = tmp_path / "Incoming_Scans" / "Batch_Alpha"
    logs_dir.mkdir(parents=True)
    batches_dir.mkdir(parents=True)
    incoming_dir.mkdir(parents=True)

    # Create 3 PNG front/back pairs (6 files -> 3 card units)
    for idx_u in range(1, 4):
        f_num = (idx_u * 2) - 1
        b_num = idx_u * 2
        _make_rgb_image(incoming_dir / f"scan_{f_num:03d}.png", (30 * idx_u, 100, 180))
        _make_rgb_image(incoming_dir / f"scan_{b_num:03d}.png", (80, 90, 100))

    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", incoming_dir.parent)
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", incoming_dir.parent)
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", incoming_dir.parent)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: 1000001)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *_a, **_kw: 0)
    monkeypatch.setattr(bp, "load_grading_tiers_cache", lambda: {})
    monkeypatch.setattr(bp, "compute_tier_aware_roi_and_recommendation", lambda rec, **_kw: {})
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", logs_dir / "active_job.log")
    monkeypatch.setattr(cli, "init_worker_compute_backend", lambda **_kw: None)
    monkeypatch.setattr(cli, "release_gpu_worker_slot", lambda: None)
    monkeypatch.setattr(cli, "ensure_directories", lambda: logs_dir.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(cli, "load_master_checklist", lambda *_a, **_kw: (pd.DataFrame(columns=["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "norm_cnum", "norm_player", "norm_team"]), {}, {"Base"}, {}))
    monkeypatch.setattr(cli, "index_set_templates_and_reviewed_cards", lambda *_a, **_kw: ({}, {}, {}))
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # Lightweight offline stubs for vision_grader preprocessing/ID/pre-grading
    def _fake_preprocess(front_raw, back_raw, **_kw):
        w, h = front_raw.size
        return SimpleNamespace(
            front_upright_img=front_raw,
            back_upright_img=back_raw,
            front_box_px=(4, 4, w - 4, h - 4),
            back_box_px=(4, 4, w - 4, h - 4),
            ocr_bundle={"back_rotation_angle": 0},
            batch_geometry={"front": {"outer_card_box_px": [4, 4, w - 4, h - 4]}, "back": {"outer_card_box_px": [4, 4, w - 4, h - 4]}},
            back_rotation_cw=0,
            pre_cnum="1",
        )

    card_calls: list[str] = []

    def _fake_identify(**_kw):
        idx_c = len(card_calls) + 1
        card_calls.append(f"card_{idx_c}")
        if idx_c == 1:
            cli.get_lane_stop_file("slot_1").write_text('{"stopped_at":"now"}', encoding="utf-8")
        return {
            "Set": "2025 Topps Test",
            "Card_Number": str(idx_c),
            "Player": f"Player {idx_c}",
            "Team": "Tigers",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 210,
            "OCR_Signals": "fake_ok",
            "Template_Similarity": 0.92,
            "Top_3_Template_Candidates": "",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
        }

    def _fake_pregrade(*_a, **_kw):
        # On the very first card processed, write the lane stop flag so card #2 & #3 are deferred!
        if len(card_calls) == 1:
            cli.get_lane_stop_file("slot_1").write_text('{"stopped_at":"now"}', encoding="utf-8")
        return {"Est_PSA": "9", "Est_BGS": "9", "Grading_Notes": "ok"}

    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _fake_preprocess)
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_identify)
    monkeypatch.setattr(vg, "estimate_card_pregrade", _fake_pregrade)
    monkeypatch.setattr(vg, "build_corners_inspection_sheet", lambda f_im, b_im, **_kw: f_im.copy())
    monkeypatch.setattr(vg, "get_grading_diagnostics_path", lambda **_kw: tmp_path / "diag.json")
    monkeypatch.setattr(vg, "_flush_border_sig_cache", lambda force=True: None)
    monkeypatch.setattr("Core.neural_vision.flush_neural_embeddings_if_dirty", lambda: None)

    # 1. Run scan_ingest -> stops cooperatively after card 1/3
    job1_path = logs_dir / "scan1.json"
    job1_path.write_text(json.dumps({
        "lane": "slot_1",
        "job_type": "scan_ingest",
        "title": "Ingest Batch_Alpha",
        "payload": {"batch_names": ["Batch_Alpha"], "_checkpoint_id": "cp_scan_alpha"},
    }), encoding="utf-8")
    cli.run_background_job_from_file(job1_path)

    man_path = batches_dir / "Batch_Alpha" / "Batch_Inventory_Manifest.csv"
    cp_pdfs = batches_dir / "Batch_Alpha" / ".processed_pdfs.json"
    geom_path = batches_dir / "Batch_Alpha" / "batch_geometry_manifest.json"
    assert man_path.exists()
    assert cp_pdfs.exists()
    assert geom_path.exists()

    df_partial = pd.read_csv(man_path, dtype=str, keep_default_na=False)
    assert len(df_partial) == 1
    assert df_partial["SKU"].tolist() == ["1000001"]

    # 2. Verify checkpoint is exposed via GET /api/jobs/checkpoints and GET /api/lanes
    st_cp, res_cp = _invoke_get(hub, "/api/jobs/checkpoints")
    assert st_cp == 200 and res_cp["success"] is True
    assert len(res_cp["checkpoints"]) == 1
    cp_obj = res_cp["checkpoints"][0]
    assert cp_obj["checkpoint_id"] == "cp_scan_alpha"
    assert cp_obj["job_type"] == "scan_ingest"
    assert cp_obj["batch_name"] == "Batch_Alpha"
    assert cp_obj["reason"] == "stopped"

    st_lanes, res_lanes = _invoke_get(hub, "/api/lanes")
    assert st_lanes == 200
    assert any(c["checkpoint_id"] == "cp_scan_alpha" for c in res_lanes.get("resumable_checkpoints", []))

    # 3. Resume via POST /api/jobs/resume-checkpoint -> capture dispatched job and execute in-process
    launched_specs: list[dict] = []

    def _capture_start(job_type, title, payload, lane=None, execution_mode="queue", **_kw):
        launched_specs.append({
            "lane": "slot_1",
            "job_type": job_type,
            "title": title,
            "payload": dict(payload),
        })
        return {"pid": 0, "queued": False, "lane": "slot_1"}

    monkeypatch.setattr(cli, "start_or_queue_background_job", _capture_start)

    st_res, data_res = _invoke_post(hub, "/api/jobs/resume-checkpoint", {"checkpoint_id": "cp_scan_alpha"})
    assert st_res == 200
    assert data_res["success"] is True
    assert data_res["resumed"] is True
    assert len(launched_specs) == 1

    # Execute the resumed scan_ingest job in-process -> skips card #1, finishes cards #2 & #3
    job2_path = logs_dir / "scan2.json"
    job2_path.write_text(json.dumps(launched_specs[0]), encoding="utf-8")
    cli.run_background_job_from_file(job2_path)

    # Verify all 3 cards completed with ZERO duplicate SKUs and checkpoint auto-cleared
    df_final = pd.read_csv(man_path, dtype=str, keep_default_na=False)
    assert len(df_final) == 3
    skus = df_final["SKU"].tolist()
    assert len(set(skus)) == 3
    assert skus == ["1000001", "1000002", "1000003"]
    assert len(card_calls) == 3  # Card 1 was NOT reprocessed!
    assert list_resumable_checkpoints(logs_dir=logs_dir) == []

    # 4. Also verify POST /api/jobs/discard-checkpoint removes an unwanted checkpoint cleanly
    cli.save_job_checkpoint(
        "cp_to_discard",
        lane="slot_4",
        job_type="build_neural_index",
        label="Discard Me",
        payload={},
        progress={"done": 1, "total": 10, "current_item": "x"},
        reason="paused",
        logs_dir=logs_dir,
    )
    st_disc, data_disc = _invoke_post(hub, "/api/jobs/discard-checkpoint", {"checkpoint_id": "cp_to_discard"})
    assert st_disc == 200
    assert data_disc["success"] is True
    assert data_disc["deleted"] is True
    assert list_resumable_checkpoints(logs_dir=logs_dir) == []
