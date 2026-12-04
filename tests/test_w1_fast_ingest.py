from __future__ import annotations

import json
import os
import subprocess
import sys
import warnings
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw


def _make_card_front_pil(width: int = 1500, height: int = 2100) -> Image.Image:
    """Generates a colorful full-bleed sports card front on a dark scanner bed."""
    bed = np.full((height + 160, width + 160, 3), 18, dtype=np.uint8)
    y0, x0 = 80, 80
    yy = np.linspace(0, 1, height, dtype=np.float32)[:, None]
    xx = np.linspace(0, 1, width, dtype=np.float32)[None, :]
    r = np.clip(40 + 195 * xx, 0, 255).astype(np.uint8)
    g = np.clip(30 + 180 * yy, 0, 255).astype(np.uint8)
    b = np.clip(210 - 150 * xx * yy, 0, 255).astype(np.uint8)
    card = np.dstack([np.broadcast_to(r, (height, width)), np.broadcast_to(g, (height, width)), np.broadcast_to(b, (height, width))]).copy()
    # Outer white card border + rich central player portrait colors
    card[:36, :] = 245
    card[-36:, :] = 245
    card[:, :36] = 245
    card[:, -36:] = 245
    cv2.circle(card, (width // 2, height // 2), min(width, height) // 4, (235, 190, 60), -1)
    bed[y0 : y0 + height, x0 : x0 + width] = card
    return Image.fromarray(bed, mode="RGB")


def _make_card_back_pil(width: int = 1500, height: int = 2100, card_num: str = "101") -> Image.Image:
    """Generates a light neutral sports card back with dense dark stat lines, legal footer, and CMP code."""
    bed = np.full((height + 160, width + 160, 3), 18, dtype=np.uint8)
    y0, x0 = 80, 80
    card = np.full((height, width, 3), 238, dtype=np.uint8)
    pil_card = Image.fromarray(card, mode="RGB")
    draw = ImageDraw.Draw(pil_card)

    # Header bar + card number
    draw.rectangle((60, 60, width - 60, 170), fill=(35, 45, 70))
    draw.text((90, 95), f"#{card_num} SHOHEI OHTANI - LOS ANGELES DODGERS", fill=(250, 250, 250))

    # Dense horizontal stat table rows
    draw.text((90, 240), "MAJOR LEAGUE BATTING RECORD", fill=(20, 20, 20))
    for i in range(14):
        ry = 300 + i * 72
        draw.line((80, ry, width - 80, ry), fill=(30, 30, 30), width=3)
        for col_i in range(9):
            cx = 95 + col_i * 145
            draw.rectangle((cx, ry + 18, cx + 88, ry + 42), fill=(25, 25, 25))

    # Bio & Legal copyright footer + CMP code
    for j in range(6):
        by = 1420 + j * 48
        draw.rectangle((95, by, width - 120, by + 16), fill=(35, 35, 35))

    draw.text((95, height - 160), "OFFICIALLY LICENSED PRODUCT OF MLB PLAYERS INC", fill=(25, 25, 25))
    draw.text((95, height - 110), "THE TOPPS COMPANY INC ALL RIGHTS RESERVED CMP095110", fill=(25, 25, 25))

    bed[y0 : y0 + height, x0 : x0 + width] = np.asarray(pil_card, dtype=np.uint8)
    return Image.fromarray(bed, mode="RGB")


def _configure_isolated_sandbox_paths(monkeypatch, tmp_path: Path) -> dict[str, Path]:
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.database as db
    import cli

    hub_dir = tmp_path / "hub"
    lib_dir = tmp_path / "lib"
    arc_dir = tmp_path / "arc"

    batches_dir = lib_dir / "Unprocessed_Cards" / "Batches"
    incoming_dir = lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = lib_dir / "_My_Collection"
    ref_dir = lib_dir / "Reference_Library"
    inv_file = hub_dir / "Data" / "Inventory_Management" / "Inventory.csv"
    chk_dir = hub_dir / "Data" / "Checklists_and_Resources"
    chk_path = chk_dir / "Master_Checklist.csv"
    set_chk_dir = chk_dir / "Set_Checklists"
    logs_dir = hub_dir / "Cache" / "System"
    daily_logs = hub_dir / "Logs" / "Logs"
    diag_dir = hub_dir / "Cache" / "Grading_Diagnostics"

    for p in (batches_dir, incoming_dir, reviewed_dir, ref_dir, inv_file.parent, set_chk_dir, logs_dir, daily_logs, diag_dir, arc_dir):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")

    for mod in (cfg, db, bp, cli):
        for attr, val in (
            ("BASE_DIR", hub_dir),
            ("SET_LIBRARY_ROOT", lib_dir),
            ("ARCHIVE_DIR", arc_dir),
            ("BATCHES_DIR", batches_dir),
            ("INPUT_PATH", incoming_dir),
            ("REVIEWED_CARDS_DIR", reviewed_dir),
            ("REFERENCE_TEMPLATES_DIR", ref_dir),
            ("INVENTORY_FILE", inv_file),
            ("CHECKLIST_PATH", chk_path),
            ("SET_CHECKLISTS_DIR", set_chk_dir),
            ("LOGS_DIR", logs_dir),
            ("CACHE_SYSTEM_DIR", logs_dir),
            ("DAILY_LOGS_ROOT", daily_logs),
            ("GPU_LAUNCH_STAGGER_FILE", logs_dir / "gpu_stagger.json"),
            ("ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json"),
            ("ACTIVE_JOB_LOG_FILE", logs_dir / "active_job_terminal.log"),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    return {
        "hub": hub_dir,
        "lib": lib_dir,
        "arc": arc_dir,
        "batches": batches_dir,
        "incoming": incoming_dir,
        "reviewed": reviewed_dir,
        "ref": ref_dir,
        "inv_file": inv_file,
        "chk_path": chk_path,
        "set_chk_dir": set_chk_dir,
        "logs_dir": logs_dir,
        "daily_logs": daily_logs,
    }


def _sample_checklist_df() -> tuple[pd.DataFrame, dict, set, dict]:
    rows = [
        {
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Base",
            "Card Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "norm_cnum": "101",
            "norm_player": "SHOHEIOHTANI",
            "norm_team": "LOSANGELESDODGERS",
        },
        {
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Beam Team",
            "Card Number": "BT-1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "",
            "Attributes": "",
            "norm_cnum": "BT1",
            "norm_player": "AARONJUDGE",
            "norm_team": "NEWYORKYANKEES",
        },
        {
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Bobby Witt Jr.",
            "Team": "Kansas City Royals",
            "Print Run": "",
            "Attributes": "",
            "norm_cnum": "1",
            "norm_player": "BOBBYWITTJR",
            "norm_team": "KANSASCITYROYALS",
        },
    ]
    df = pd.DataFrame(rows)
    pmap = {
        ("2025 Topps Stadium Club Baseball", "101", "SHOHEIOHTANI"): ["Base", "Sepia", "Red Foil", "Pink Foil"],
        ("2025 Topps Stadium Club Baseball", "BT1", "AARONJUDGE"): ["Beam Team", "Beam Team - Gold"],
        ("2026 Topps Baseball", "1", "BOBBYWITTJR"): ["Base", "Gold Foil"],
    }
    return df, pmap, {"Base"}, {("2025 Topps Stadium Club Baseball", "Pink Foil", "101"): "99"}


def test_stage1_fast_id_mode_skips_grading_and_saves_webp_previews_and_zero_gap_timings(monkeypatch, tmp_path):
    import Core.batch_processor as bp
    import Core.vision_grader as vg

    paths = _configure_isolated_sandbox_paths(monkeypatch, tmp_path)
    src_batch = paths["incoming"] / "PS_FastBatch_01"
    src_batch.mkdir(parents=True, exist_ok=True)

    f_p = src_batch / "card_0001_F.png"
    b_p = src_batch / "card_0001_B.png"
    _make_card_front_pil(1400, 1960).save(f_p, format="PNG")
    _make_card_back_pil(1400, 1960, card_num="101").save(b_p, format="PNG")
    orig_f_bytes = f_p.read_bytes()
    orig_b_bytes = b_p.read_bytes()

    monkeypatch.setattr(bp, "reserve_next_sku_int", lambda n=1: 1000501)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)

    grade_called = {"count": 0}
    corners_called = {"count": 0}

    def _forbid_grade(*a, **kw):
        grade_called["count"] += 1
        raise AssertionError("estimate_card_pregrade must NOT run in fast_id_only=True mode")

    def _forbid_corners(*a, **kw):
        corners_called["count"] += 1
        raise AssertionError("build_corners_inspection_sheet must NOT run in fast_id_only=True mode")

    monkeypatch.setattr(vg, "estimate_card_pregrade", _forbid_grade)
    monkeypatch.setattr(vg, "build_corners_inspection_sheet", _forbid_corners)
    monkeypatch.setattr(
        vg,
        "orient_scan_back_upright",
        lambda im, **kw: (
            im,
            0,
            "MockBack0",
            {
                "full_lines": ["#101 SHOHEI OHTANI", "CMP095110"],
                "header_norm": ["#101"],
                "header_inv": [],
                "corner_zoom": ["101"],
                "ricoh_0deg": [],
                "back_rotation_angle": 0,
            },
        ),
    )
    monkeypatch.setattr(vg, "orient_scan_front_upright", lambda im, **kw: (im, 0, "MockFront0"))

    seen_crop_sizes = []

    def _fake_id_pipeline(**kwargs):
        f_crop = kwargs.get("front_id_crop_img")
        if f_crop is not None:
            seen_crop_sizes.append(max(f_crop.size))
        return {
            "Set": "2025 Topps Stadium Club Baseball",
            "Card_Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Attributes": "",
            "Subset": "Sepia",
            "valid_subsets": ["Base", "Sepia"],
            "OCR_Confidence": 210,
            "OCR_Signals": "ExactCNum+Player",
            "Template_Similarity": 0.892,
            "id_vis_sim": 0.892,
            "parallel_conf": 0.741,
            "outside_scope_filter": False,
            "Top_3_Template_Candidates": "Sepia (0.74)",
            "Matched_Template_Front": "tmpl_F.jpg",
            "Matched_Template_Back": "tmpl_B.jpg",
            "Needs_Review": False,
            "Review_Reason": "",
            "Phase_Timings": {
                "t1_t2_s": 0.012,
                "t3_ocr_s": 0.0,
                "t4_vis_s": 0.0,
                "t5_cs_s": 0.0,
                "parallel_s": 0.008,
            },
        }

    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_id_pipeline)

    root_df, pmap, ord_roots, pr_map = _sample_checklist_df()
    out_dir, man_df = bp.process_scan_batch(
        batch_name="PS_FastBatch_01",
        source_folder=src_batch,
        root_df=root_df,
        parallels_map=pmap,
        ordinary_roots=ord_roots,
        print_run_map=pr_map,
    )

    assert grade_called["count"] == 0
    assert corners_called["count"] == 0
    assert seen_crop_sizes and seen_crop_sizes[0] <= 518

    # Raw source files must remain untouched in source_folder; zero full-DPI working PNGs in out_dir
    assert f_p.read_bytes() == orig_f_bytes
    assert b_p.read_bytes() == orig_b_bytes
    assert not list(out_dir.glob("*_F.png"))
    assert not list(out_dir.glob("*_C.jpg"))

    # Manifest assertions
    assert len(man_df) == 1
    row = man_df.iloc[0].to_dict()
    assert row["SKU"] == "1000501"
    assert row["Grading_Notes"] == "Stage-1 Fast ID (grading deferred)"
    assert row["Corners_File"] == ""
    assert row["Est_PSA"] == ""
    assert row["Print Label"] == "Yes"
    assert row["Template_Similarity"] == "0.892"

    # WebP previews (~800px max edge)
    prev_f = out_dir / "_previews" / "1000501_F.webp"
    prev_b = out_dir / "_previews" / "1000501_B.webp"
    assert prev_f.is_file() and prev_b.is_file()
    with Image.open(prev_f) as pf_im:
        assert max(pf_im.size) <= 800

    # Shared Contract #1: batch_items_metadata.json + mirrored batch_geometry_manifest.json
    meta_file = out_dir / "batch_items_metadata.json"
    geom_file = out_dir / "batch_geometry_manifest.json"
    assert meta_file.is_file() and geom_file.is_file()
    items_meta = json.loads(meta_file.read_text(encoding="utf-8-sig"))
    geom_meta = json.loads(geom_file.read_text(encoding="utf-8-sig"))
    assert "1000501" in items_meta
    m = items_meta["1000501"]
    assert m["sku"] == "1000501"
    assert m["batch_name"] == "PS_FastBatch_01"
    assert m["queue_order"] == 1
    assert m["fast_id_only"] is True
    assert m["pending_rename"] is True
    assert m["preview_f_path"] == "_previews/1000501_F.webp"
    assert m["preview_b_path"] == "_previews/1000501_B.webp"
    assert Path(m["raw_front_path"]) == f_p
    assert Path(m["raw_back_path"]) == b_p
    assert m["id_vis_sim"] == pytest.approx(0.892)
    assert m["parallel_conf"] == pytest.approx(0.741)
    assert m["outside_scope_filter"] is False
    assert geom_meta["1000501"]["preview_f_path"] == "_previews/1000501_F.webp"

    pt = m["phase_timings"]
    required_timing_keys = {
        "load_s", "fb_heuristic_s", "coarse_crop_s", "back_ocr_orient_s", "front_orient_s",
        "size_detect_s", "scope_filter_s", "pre_id_gap_s", "id_total_s",
        "t1_t2_s", "t3_ocr_s", "t4_vis_s", "t5_cs_s", "parallel_s",
        "preview_save_s", "manifest_flush_s", "grade_s", "total_s",
    }
    assert required_timing_keys.issubset(pt.keys())
    assert pt["grade_s"] == 0.0
    sum_sub = (
        pt["load_s"] + pt["fb_heuristic_s"] + pt["coarse_crop_s"] + pt["back_ocr_orient_s"]
        + pt["front_orient_s"] + pt["size_detect_s"] + pt["scope_filter_s"] + pt["pre_id_gap_s"]
        + pt["id_total_s"] + pt["preview_save_s"] + pt["manifest_flush_s"] + pt["grade_s"]
    )
    assert abs(pt["total_s"] - sum_sub) < 0.05


def test_fast_id_false_runs_full_grading_and_stage2_grading_valuation_sale_prep_job(monkeypatch, tmp_path):
    import Core.batch_processor as bp
    import Core.database as db
    import Core.vision_grader as vg
    import cli

    paths = _configure_isolated_sandbox_paths(monkeypatch, tmp_path)
    src_batch = paths["incoming"] / "PS_FullGrade_01"
    src_batch.mkdir(parents=True, exist_ok=True)
    _make_card_front_pil(800, 1120).save(src_batch / "c1_F.png", format="PNG")
    _make_card_back_pil(800, 1120, card_num="101").save(src_batch / "c1_B.png", format="PNG")

    monkeypatch.setattr(bp, "reserve_next_sku_int", lambda n=1: 1000601)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)
    monkeypatch.setattr(
        vg,
        "orient_scan_back_upright",
        lambda im, **kw: (
            im,
            0,
            "MockBack0",
            {"full_lines": ["101"], "header_norm": [], "header_inv": [], "corner_zoom": [], "back_rotation_angle": 0},
        ),
    )
    monkeypatch.setattr(vg, "orient_scan_front_upright", lambda im, **kw: (im, 0, "MockFront0"))
    monkeypatch.setattr(
        vg,
        "identify_and_verify_card_pipeline",
        lambda **kw: {
            "Set": "2025 Topps Stadium Club Baseball",
            "Card_Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 200,
            "OCR_Signals": "Exact",
            "Template_Similarity": 0.91,
            "id_vis_sim": 0.91,
            "parallel_conf": None,
            "Top_3_Template_Candidates": "",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
        },
    )

    grade_calls = {"n": 0}

    def _mock_pregrade(*a, **kw):
        grade_calls["n"] += 1
        return {
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Centering_LR": "51/49",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Grading_Notes": "Clean gem candidate",
        }

    monkeypatch.setattr(vg, "estimate_card_pregrade", _mock_pregrade)
    monkeypatch.setattr(vg, "build_corners_inspection_sheet", lambda f_im, b_im, **kw: Image.new("RGB", (200, 200), (255, 255, 255)))

    root_df, pmap, ord_roots, pr_map = _sample_checklist_df()
    out_dir, man_df = bp.process_scan_batch(
        batch_name="PS_FullGrade_01",
        source_folder=src_batch,
        root_df=root_df,
        parallels_map=pmap,
        ordinary_roots=ord_roots,
        print_run_map=pr_map,
        fast_id_only=False,
    )
    assert grade_calls["n"] == 1
    assert man_df.iloc[0]["Est_PSA"] == "10"
    assert man_df.iloc[0]["Corners_File"].endswith("_C.jpg")
    assert (out_dir / man_df.iloc[0]["Corners_File"]).is_file()

    # Now verify Stage-2 `grading_valuation_sale_prep` background job on a deferred Inventory SKU
    inv_df = pd.DataFrame([
        {
            "SKU": "1000777",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Base",
            "Card Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "Copy_Number": "1",
            "Est_PSA": "",
            "Est_BGS": "",
            "Grading_Notes": "Stage-1 Fast ID (grading deferred)",
            "Front_File": "[2025_Topps_Stadium_Club_Baseball]_[Base]_[#101]_[Shohei_Ohtani]_[1000777]_F.png",
            "Back_File": "[2025_Topps_Stadium_Club_Baseball]_[Base]_[#101]_[Shohei_Ohtani]_[1000777]_B.png",
            "Corners_File": "",
            "Print Label": "Yes",
            "Source_Batch": "Stage1Batch",
        }
    ])
    db.save_inventory_df(inv_df)

    captured_regrade = {}
    captured_val = {}

    def _fake_regrade_inv(inv_df, regenerate_corner_sheets=True, log_cb=None, progress_callback=None):
        captured_regrade["corners_col"] = list(inv_df["Corners_File"])
        captured_regrade["regen"] = regenerate_corner_sheets
        upd = inv_df.copy()
        upd["Est_PSA"] = "9"
        upd["Est_BGS"] = "9.0"
        upd["Grading_Notes"] = "Stage-2 Graded"
        db.merge_inventory_updates_by_sku(upd)
        if progress_callback:
            progress_callback(1, 1, upd.iloc[0].to_dict())

    def _fake_val(df_in, fetch_live_web_comps=True, refresh_grading_tiers=True, **kw):
        captured_val["live_comps"] = fetch_live_web_comps
        captured_val["live_tiers"] = refresh_grading_tiers
        out = df_in.copy()
        out["Raw_Price"] = "4.50"
        out["Valuation_Source"] = "Cached Comps"
        return out, [], {"Total_Raw_Value": 4.50}

    monkeypatch.setattr(cli, "regrade_inventory_cards", _fake_regrade_inv)
    monkeypatch.setattr(cli, "refresh_inventory_market_valuations", _fake_val)

    import Core.sales_engine as se
    strat_called = {"n": 0}
    monkeypatch.setattr(
        se,
        "recalculate_sales_strategy_from_cache",
        lambda **kw: (strat_called.__setitem__("n", strat_called["n"] + 1) or {"updated_cards": 1, "summary": {}}),
    )

    payload_file = paths["logs_dir"] / "bg_stage2_test.json"
    payload_file.write_text(
        json.dumps({
            "lane": "slot_1",
            "job_type": "grading_valuation_sale_prep",
            "title": "Stage 2 Prep",
            "payload": {"skus": ["1000777"], "ungraded_only": True},
        }),
        encoding="utf-8",
    )
    cli.run_background_job_from_file(payload_file)

    assert captured_regrade["regen"] is True
    assert captured_regrade["corners_col"][0].endswith("_C.jpg")
    assert captured_val["live_comps"] is False
    assert captured_val["live_tiers"] is False
    assert strat_called["n"] == 1

    final_inv = db.load_inventory_df()
    row_after = final_inv[final_inv["SKU"] == "1000777"].iloc[0]
    assert row_after["Est_PSA"] == "9"
    assert row_after["Raw_Price"] == "4.50"
    assert row_after["Corners_File"].endswith("_C.jpg")


def test_surface_defect_engine_collinear_polyfit_zero_rank_warnings():
    import Core.surface_defect_engine as sde

    with warnings.catch_warnings():
        warnings.simplefilter("error", sde._NP_RANK_WARNING)
        # Strictly identical / collinear / zero-spread / near-zero-spread / NaN inputs
        assert sde._safe_linear_polyfit(np.array([10.0, 10.0, 10.0, 10.0]), np.array([1.0, 2.0, 3.0, 4.0])) is None
        assert sde._safe_linear_polyfit(np.array([5.0, 5.0 + 1e-6, 5.0 - 1e-6]), np.array([1.0, 2.0, 3.0])) is None
        assert sde._safe_linear_polyfit(np.array([1.0, np.nan, np.inf]), np.array([2.0, 3.0, 4.0])) is None
        fit_ok = sde._safe_linear_polyfit(np.array([0.0, 10.0, 20.0, 30.0]), np.array([5.0, 25.0, 45.0, 65.0]))
        assert fit_ok is not None
        assert fit_ok[0] == pytest.approx(2.0, abs=1e-4)
        assert fit_ok[1] == pytest.approx(5.0, abs=1e-4)

        # Synthetic axis-aligned sharp rectangular card through corner & edge silhouette detectors
        canvas = np.zeros((500, 400, 3), dtype=np.uint8)
        canvas[50:450, 40:360] = 240
        lab = cv2.cvtColor(canvas, cv2.COLOR_RGB2LAB)
        glare_m = np.zeros((500, 400), dtype=bool)
        streak_m = np.zeros((500, 400), dtype=bool)
        margin_avail = {"left": True, "right": True, "top": True, "bottom": True}
        sde._detect_corner_softness(lab, (40, 50, 360, 450), margin_avail, glare_m, streak_m, "Front")
        sde._detect_edge_silhouette_dings(lab, (40, 50, 360, 450), margin_avail, glare_m, streak_m, "Front")


def test_compute_backend_cpu_defaults_for_opencl_and_ocr_gpu_for_dinov2(monkeypatch, tmp_path):
    import Core.compute_backend as cb

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", tmp_path / "compute_settings.json")
    settings = cb.load_compute_settings()
    assert settings["enable_ocr_gpu"] is False
    assert settings["ocr_gpu"] is False
    assert settings["enable_opencl_cv"] is False
    assert settings["enable_opencl"] is False
    assert settings["opencl"] is False
    assert settings["enable_neural_embeddings"] is True

    fake_ort = {
        "installed": True,
        "version": "1.20.0",
        "available_providers": ["DmlExecutionProvider", "CPUExecutionProvider"],
        "has_cuda": False,
        "has_directml": True,
        "has_cpu": True,
    }

    ocr_prov = cb.resolve_target_onnx_provider(settings=settings, ort_info=fake_ort, purpose="ocr")
    assert ocr_prov == "CPUExecutionProvider"

    dino_prov = cb.resolve_target_onnx_provider(settings=settings, ort_info=fake_ort, purpose="neural")
    assert dino_prov == "DmlExecutionProvider"


def test_scan_worker_cap_3_below_normal_priority_and_non_gpu_parallel_slots(monkeypatch, tmp_path):
    import cli

    _configure_isolated_sandbox_paths(monkeypatch, tmp_path)
    assert cli.MAX_CONCURRENT_SCAN_WORKERS == 3

    spawned_calls = []
    next_pid = {"val": 51000}
    live_pids: set[int] = set()

    class _DummyProc:
        def __init__(self, pid: int):
            self.pid = pid

    def _fake_popen(cmd, **kwargs):
        next_pid["val"] += 1
        pid = next_pid["val"]
        live_pids.add(pid)
        spawned_calls.append({"cmd": cmd, "kwargs": kwargs, "pid": pid})
        return _DummyProc(pid)

    monkeypatch.setattr(cli.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid or 0) in live_pids)

    # Launch 5 scan_ingest jobs: first 3 start on slot_1..slot_3, 4th & 5th queue behind active scan workers
    results = []
    for i in range(1, 6):
        res = cli.start_or_queue_background_job(
            job_type="scan_ingest",
            title=f"Scan Batch {i}",
            payload={"batch_names": [f"Batch_{i}"], "estimated_total": 10},
        )
        results.append(res)

    started = [r for r in results if not r["queued"]]
    queued = [r for r in results if r["queued"]]
    assert len(started) == 3
    assert [r["lane"] for r in started] == ["slot_1", "slot_2", "slot_3"]
    assert len(queued) == 2
    assert all(r["lane"] in {"slot_1", "slot_2", "slot_3"} for r in queued)

    if sys.platform.startswith("win"):
        below_norm = int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000))
        for call in spawned_calls:
            assert (int(call["kwargs"].get("creationflags", 0)) & below_norm) == below_norm

    # Non-GPU / non-TCDB job (e.g. refresh_market_valuations) must STILL claim idle slot_4 immediately!
    non_gpu_res = cli.start_or_queue_background_job(
        job_type="refresh_market_valuations",
        title="Market Refresh",
        payload={"fetch_live_web_comps": False},
    )
    assert non_gpu_res["queued"] is False
    assert non_gpu_res["lane"] == "slot_4"


def test_scope_filters_fanout_lazy_index_and_portrait_landscape_rotation_isolation(monkeypatch, tmp_path):
    import Core.batch_processor as bp
    import cli
    from Core.fast_ingest_prep import detect_aspect_key, fast_prepare_card_pair_for_id

    paths = _configure_isolated_sandbox_paths(monkeypatch, tmp_path)

    # 1. Checklist + parallels_map strict scope filtering (zero cross-set leakage)
    root_df, pmap, _, pr_map = _sample_checklist_df()
    rules = [
        {
            "set": "2025 Topps Stadium Club Baseball",
            "mode": "filtered",
            "include_parallels": ["Sepia", "Pink Foil"],
            "include_subsets": ["Beam Team"],
            "exclude_card_types": ["Base"],
        }
    ]
    scoped_df, scoped_pmap, norm_rules, allowed_sets, _ = bp._apply_scope_filters_to_checklist(
        root_df, pmap, scope_filters=rules, print_run_map=pr_map
    )
    assert allowed_sets == ["2025 Topps Stadium Club Baseball"]
    assert set(scoped_df["Set"].unique()) == {"2025 Topps Stadium Club Baseball"}
    ohtani_subs = scoped_pmap[("2025 Topps Stadium Club Baseball", "101", "SHOHEIOHTANI")]
    assert "Sepia" in ohtani_subs and "Pink Foil" in ohtani_subs
    assert "Base" not in ohtani_subs and "Red Foil" not in ohtani_subs

    # 2. Lazy template catalog pruning by scope
    raw_tc = {
        ("2025 Topps Stadium Club Baseball", "Sepia"): {"101": "sepia.jpg"},
        ("2025 Topps Stadium Club Baseball", "Red Foil"): {"101": "red.jpg"},
        ("2026 Topps Baseball", "Base"): {"1": "other_set.jpg"},
    }
    pruned_tc, _, _ = cli._filter_indexed_catalogs_by_scope(raw_tc, {}, {}, norm_rules)
    assert ("2025 Topps Stadium Club Baseball", "Sepia") in pruned_tc
    assert ("2025 Topps Stadium Club Baseball", "Red Foil") not in pruned_tc
    assert ("2026 Topps Baseball", "Base") not in pruned_tc

    # 3. Portrait vs Landscape rotation memory isolation
    portrait_front = _make_card_front_pil(700, 980)
    portrait_back = _make_card_back_pil(700, 980)
    landscape_front = _make_card_front_pil(980, 700)
    landscape_back = _make_card_back_pil(980, 700)
    assert detect_aspect_key(*portrait_front.size) == "portrait"
    assert detect_aspect_key(*landscape_front.size) == "landscape"

    import Core.vision_grader as vg
    seen_learned_angles = []

    def _spy_back_upright(im, learned_batch_cw_deg=None, **kw):
        seen_learned_angles.append(learned_batch_cw_deg)
        return im, 0, "Keep", {"full_lines": ["101"], "header_norm": [], "header_inv": [], "corner_zoom": [], "back_rotation_angle": 0}

    monkeypatch.setattr(vg, "orient_scan_back_upright", _spy_back_upright)
    monkeypatch.setattr(vg, "orient_scan_front_upright", lambda im, **kw: (im, 0, "Keep"))

    learned_by_orient = {"portrait": 180, "landscape": None}
    fast_prepare_card_pair_for_id(
        portrait_front,
        portrait_back,
        learned_back_cw_by_orient=learned_by_orient,
        learned_front_cw_by_orient=learned_by_orient,
    )
    fast_prepare_card_pair_for_id(
        landscape_front,
        landscape_back,
        learned_back_cw_by_orient=learned_by_orient,
        learned_front_cw_by_orient=learned_by_orient,
    )
    # Portrait receives its learned 180° angle; Landscape receives None (never polluted by portrait!)
    assert seen_learned_angles[0] == 180
    assert seen_learned_angles[1] is None


def test_legacy_non_fb_pairing_autoswap_vs_explicit_fb_protection(monkeypatch, tmp_path):
    import Core.batch_processor as bp
    import Core.vision_grader as vg

    paths = _configure_isolated_sandbox_paths(monkeypatch, tmp_path)

    # Batch A: legacy sequential numeric filenames (`0001.png` = Back, `0002.png` = Front) -> MUST auto-swap!
    legacy_dir = paths["incoming"] / "Legacy_Swap_Batch"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    p_0001 = legacy_dir / "0001.png"  # Deliberately save BACK first!
    p_0002 = legacy_dir / "0002.png"  # Deliberately save FRONT second!
    _make_card_back_pil(1200, 1680, card_num="101").save(p_0001, format="PNG")
    _make_card_front_pil(1200, 1680).save(p_0002, format="PNG")

    units_leg, _ = bp.pair_scan_folder_inputs(legacy_dir)
    assert len(units_leg) == 1
    assert units_leg[0].has_explicit_fb_marker is False

    # Batch B: explicit `_F` / `_B` filenames -> MUST NEVER auto-swap!
    explicit_dir = paths["incoming"] / "Explicit_FB_Batch"
    explicit_dir.mkdir(parents=True, exist_ok=True)
    p_exp_f = explicit_dir / "scan_01_F.png"
    p_exp_b = explicit_dir / "scan_01_B.png"
    _make_card_back_pil(1200, 1680, card_num="101").save(p_exp_f, format="PNG")
    _make_card_front_pil(1200, 1680).save(p_exp_b, format="PNG")

    units_exp, _ = bp.pair_scan_folder_inputs(explicit_dir)
    assert len(units_exp) == 1
    assert units_exp[0].has_explicit_fb_marker is True

    sku_seq = iter([1000801, 1000802])
    monkeypatch.setattr(bp, "reserve_next_sku_int", lambda n=1: next(sku_seq))
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)
    monkeypatch.setattr(
        vg,
        "orient_scan_back_upright",
        lambda im, **kw: (
            im,
            0,
            "MockBack0",
            {"full_lines": ["101"], "header_norm": [], "header_inv": [], "corner_zoom": [], "back_rotation_angle": 0},
        ),
    )
    monkeypatch.setattr(vg, "orient_scan_front_upright", lambda im, **kw: (im, 0, "MockFront0"))
    monkeypatch.setattr(
        vg,
        "identify_and_verify_card_pipeline",
        lambda **kw: {
            "Set": "2025 Topps Stadium Club Baseball",
            "Card_Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 195,
            "OCR_Signals": "Exact",
            "Template_Similarity": 0.88,
            "id_vis_sim": 0.88,
            "parallel_conf": None,
            "Top_3_Template_Candidates": "",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
        },
    )

    root_df, pmap, ord_roots, pr_map = _sample_checklist_df()
    out_leg, _ = bp.process_scan_batch(
        batch_name="Legacy_Swap_Batch",
        source_folder=legacy_dir,
        root_df=root_df,
        parallels_map=pmap,
        ordinary_roots=ord_roots,
        print_run_map=pr_map,
    )
    meta_leg = json.loads((out_leg / "batch_items_metadata.json").read_text(encoding="utf-8-sig"))["1000801"]
    assert meta_leg["is_fb_swapped"] is True
    assert meta_leg["fb_swap_reason"] == "legacy_back_front_heuristic"
    assert Path(meta_leg["raw_front_path"]) == p_0002
    assert Path(meta_leg["raw_back_path"]) == p_0001

    out_exp, _ = bp.process_scan_batch(
        batch_name="Explicit_FB_Batch",
        source_folder=explicit_dir,
        root_df=root_df,
        parallels_map=pmap,
        ordinary_roots=ord_roots,
        print_run_map=pr_map,
    )
    meta_exp = json.loads((out_exp / "batch_items_metadata.json").read_text(encoding="utf-8-sig"))["1000802"]
    assert meta_exp["is_fb_swapped"] is False
    assert meta_exp["fb_swap_reason"] == ""
    assert Path(meta_exp["raw_front_path"]) == p_exp_f
    assert Path(meta_exp["raw_back_path"]) == p_exp_b


def test_worker_log_filename_w_slot_pid_queue_events_log_and_commit_delegation(monkeypatch, tmp_path):
    import Core.database as db
    import cli

    paths = _configure_isolated_sandbox_paths(monkeypatch, tmp_path)

    # 1. Worker log filename includes `_w{worker_id}_{pid}.log`
    log_p = cli.get_task_log_file("scan_ingest", worker_id="slot_2", pid=42424)
    assert log_p.name.endswith("_scan_ingest_wslot_2_42424.log")

    # 2. Queued notices route to DAILY_LOGS_ROOT / <YYYY-MM-DD> / queue_events.log with ZERO stub job logs
    live_pids = {77001}
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid or 0) in live_pids)
    cli.write_job_state("RUNNING", "tcdb_scrape", "Active TCDB", pid=77001, lane="slot_1")

    day_dir = paths["daily_logs"] / datetime.now().strftime("%Y-%m-%d")
    before_logs = set(day_dir.glob("*.log")) if day_dir.exists() else set()

    q_res = cli.start_or_queue_background_job(
        job_type="tcdb_scrape",
        title="Second TCDB Job",
        payload={},
    )
    assert q_res["queued"] is True
    q_ev_path = day_dir / "queue_events.log"
    assert q_ev_path.is_file()
    assert "Second TCDB Job" in q_ev_path.read_text(encoding="utf-8")
    after_logs = set(day_dir.glob("*.log"))
    stub_job_logs = [p for p in (after_logs - before_logs) if p.name != "queue_events.log"]
    assert stub_job_logs == []

    # 3. `commit_batches` job in `cli.py` delegates to `Core.database.commit_batches(...)`
    delegated = {}

    def _fake_commit_batches(batch_names, **kwargs):
        delegated["batch_names"] = list(batch_names)
        delegated["kwargs"] = kwargs
        return {
            "success": True,
            "committed_batches": len(batch_names),
            "committed_cards": 5,
            "archived": False,
            "phase2_detached": True,
            "phase2_pid": 88888,
        }

    monkeypatch.setattr(db, "commit_batches", _fake_commit_batches, raising=False)
    commit_payload_file = paths["logs_dir"] / "bg_commit_delegate.json"
    commit_payload_file.write_text(
        json.dumps({
            "lane": "slot_2",
            "job_type": "commit_batches",
            "title": "Commit Test",
            "payload": {"batch_names": ["Batch_A", "Batch_B"], "move_images": True},
        }),
        encoding="utf-8",
    )
    cli.run_background_job_from_file(commit_payload_file)
    assert delegated["batch_names"] == ["Batch_A", "Batch_B"]
    assert delegated["kwargs"]["move_images"] is True


def test_fast_ingest_prep_single_card_cmp_zero_false_positive_and_dir_aliases(monkeypatch, tmp_path):
    import io
    import Core.fast_ingest_prep as fip
    import Core.scraper_engine as se
    import Core.vision_grader as vg
    import launch_tabulas_hub as hub

    paths = _configure_isolated_sandbox_paths(monkeypatch, tmp_path)

    # 1. Single card with CMP code + copyright line repeated across header/full/footer zooms must NOT false-positive as multifeed
    f_im = Image.new("RGB", (600, 840), (35, 95, 185))
    b_im = Image.new("RGB", (600, 840), (242, 242, 240))
    ocr_det = [
        {"text": "2025 TOPPS SERIES 1", "conf": 0.99, "bw": 220, "bh": 22, "cy": 0.10},
        {"text": "#25 MOOKIE BETTS", "conf": 0.99, "bw": 180, "bh": 22, "cy": 0.16},
        {"text": "YR TM G AB HR RBI AVG MAJ. LEA. TOTALS", "conf": 0.98, "bw": 250, "bh": 18, "cy": 0.35},
        {"text": "© 2025 THE TOPPS COMPANY, INC. OFFICIALLY LICENSED CMP098501", "conf": 0.99, "bw": 260, "bh": 16, "cy": 0.90},
    ]
    monkeypatch.setattr(vg, "_run_rapidocr_detailed", lambda _im: ocr_det)
    monkeypatch.setattr(vg, "_run_rapidocr_lines", lambda _im: [d["text"] for d in ocr_det])

    prep = fip.fast_prepare_card_pair_for_id(
        f_im,
        b_im,
        holder_type="penny_sleeve",
        scan_feed="fanfold_0deg",
        source_unit_type="png_pair",
        source_files=["PS_0001_F.png", "PS_0001_B.png"],
        batch_name="SingleCardCMPBatch",
    )
    assert prep.multifeed_check.get("is_multifeed") is False, f"False positive multifeed on single card CMP: {prep.multifeed_check}"
    assert prep.ocr_bundle.get("back_single_pass_lines")

    # 2. `TCDB_Set_Directory.csv` with `"Set Name"` / `"URL"` header aliases loads cleanly and never wipes CSV
    dir_csv = tmp_path / "TCDB_Set_Directory.csv"
    dir_csv.write_text(
        "SID,Year,Sport,Set Name,URL\n"
        "450001,2025,Baseball,2025 Topps Series 1,https://www.tcdb.com/ViewSet.cfm/sid/450001\n",
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(se, "MASTER_DIRECTORY_FILE", dir_csv)
    monkeypatch.setattr(se, "TRACKING_FILE", tmp_path / "empty_tracked.json")
    df_dir = se.load_tcdb_master_directory()
    assert len(df_dir) == 1
    assert df_dir.iloc[0]["Set_Name"] == "2025 Topps Series 1"
    assert "450001" in df_dir.iloc[0]["TCDB_URL"]

    # 3. Non-dict JSON body on POST `/api/batches/update` returns `400 Bad Request` (not `404`)
    raw_arr = b"[1, 2, 3]"
    h = hub._TabulasPythonApiAndReactHandler.__new__(hub._TabulasPythonApiAndReactHandler)
    h.path = "/api/batches/update"
    h.command = "POST"
    h.client_address = ("127.0.0.1", 55555)
    h.headers = {"Content-Length": str(len(raw_arr)), "Content-Type": "application/json"}
    h.rfile = io.BytesIO(raw_arr)
    h.wfile = io.BytesIO()
    captured = {}
    h._send_json = lambda data, status=200, **_kw: captured.update({"status": status, "data": data})
    h.do_POST()
    assert captured["status"] == 400
    assert "Invalid JSON object payload" in str(captured["data"].get("error", ""))

