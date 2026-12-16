from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from PIL import Image


def test_sandbox_cmp_indexer_cow_reads_prod_and_writes_sandbox_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.catalog_mmap as cm
    import Core.centering_calibration as cc
    import Core.cmp_indexer as ci
    import Core.config as cfg
    import Core.valuation_engine as ve
    import Core.vision_grader as vg

    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "1")

    prod_base = tmp_path / "ProdBase"
    prod_lib = tmp_path / "ProdLib"
    prod_arc = tmp_path / "ProdArc"
    sb_root = prod_base / "Sandbox_Data"
    for d in (
        prod_base / "Cache" / "Checklists",
        prod_base / "Cache" / "Library",
        prod_base / "Cache" / "System",
        prod_base / "Data",
        prod_lib / "Reference_Library",
        prod_arc,
    ):
        d.mkdir(parents=True, exist_ok=True)

    prod_cmp_path = prod_base / "Cache" / "Checklists" / "cmp_code_index.json"
    seed_payload = {
        "CMP011111": {
            "set": "2026 Topps",
            "subset": "Base",
            "confidence": 0.95,
            "count": 2,
            "source": "prod_seed",
            "back_tokens": ["TOPPS"],
        }
    }
    prod_cmp_bytes = json.dumps(seed_payload, indent=2).encode("utf-8")
    prod_cmp_path.write_bytes(prod_cmp_bytes)

    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("TABULAS_CODE_ENV", "dev")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "1")
    monkeypatch.setenv("CARDS_BASE_DIR", str(prod_base))
    monkeypatch.delenv("TABULAS_TEST_VAULT_DIR", raising=False)
    monkeypatch.setattr(cfg, "BASE_DIR", prod_base)
    monkeypatch.setattr(cfg, "_INITIAL_BASE_DIR", prod_base)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", prod_lib)
    monkeypatch.setattr(cfg, "_INITIAL_SET_LIBRARY_ROOT", prod_lib)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", prod_arc)
    monkeypatch.setattr(cfg, "_INITIAL_ARCHIVE_DIR", prod_arc)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", sb_root)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", prod_base / "Cache" / "System" / "app_mode.json")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", True)
    monkeypatch.setattr(ci, "_MEM_CMP_CACHE", {})

    # 1. Read falls back read-only to Prod seed when Sandbox copy doesn't exist yet
    hit_seed = ci.lookup_cmp_code("CMP011111")
    assert hit_seed is not None
    assert hit_seed["set"] == "2026 Topps"
    assert not (sb_root / "Cache" / "Checklists" / "cmp_code_index.json").exists()

    # 2. Write copies-on-write into Sandbox_Data without PermissionError and leaves Prod untouched
    rec = ci.record_cmp_code_observation(
        "CMP022222",
        "2026 Topps",
        "Gold",
        confidence=0.92,
        source="confirmed_scan",
    )
    assert rec is not None
    sb_cmp_path = sb_root / "Cache" / "Checklists" / "cmp_code_index.json"
    assert sb_cmp_path.is_file()
    assert prod_cmp_path.read_bytes() == prod_cmp_bytes

    sb_data = json.loads(sb_cmp_path.read_text(encoding="utf-8-sig"))
    assert "CMP011111" in sb_data
    assert "CMP022222" in sb_data
    assert sb_data["CMP022222"]["subset"] == "Gold"

    hit_new = ci.lookup_cmp_code("CMP022222")
    assert hit_new is not None
    assert hit_new["subset"] == "Gold"

    # 3. Hard write-guard is NOT weakened
    with pytest.raises(PermissionError, match="Sandbox write-guard"):
        cfg.assert_sandbox_write_allowed(prod_cmp_path)

    # 4. Other writable caches also resolve strictly inside Sandbox_Data
    prod_bs = prod_base / "Cache" / "Library" / "parallel_border_sigs_v24.pkl"
    monkeypatch.setattr(vg, "_BORDER_SIG_CACHE_FILE", prod_bs)
    monkeypatch.setattr(vg, "_BORDER_SIG_DIRTY_CNT", 1)
    vg._flush_border_sig_cache(force=True)
    assert (sb_root / "Cache" / "Library" / "parallel_border_sigs_v24.pkl").is_file()
    assert not prod_bs.exists()

    assert cm.get_catalog_dir().is_relative_to(sb_root)
    assert cm._resolve_tcdb_back_cmp_cache_path(for_write=True).is_relative_to(sb_root)
    assert cc.get_centering_priors_path(for_write=True).is_relative_to(sb_root)
    assert ve.get_valuation_db_path().is_relative_to(sb_root)


def test_environment_handoff_prod_strips_sandbox_env_and_resets_persisted_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.config as cfg
    import launch_tabulas_hub as hub

    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "1")

    prod_base = tmp_path / "Hub"
    (prod_base / "Cache" / "System").mkdir(parents=True, exist_ok=True)
    app_mode_file = prod_base / "Cache" / "System" / "app_mode.json"
    app_mode_file.write_text(json.dumps({"app_mode": "sandbox"}), encoding="utf-8")

    prod_app = tmp_path / "App"
    dev_app = tmp_path / "App_Sandbox"
    prod_app.mkdir()
    dev_app.mkdir()
    (prod_app / "launch_tabulas_hub.py").write_text("# prod\n", encoding="utf-8")
    (dev_app / "launch_tabulas_hub.py").write_text("# dev\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "BASE_DIR", prod_base)
    monkeypatch.setattr(cfg, "_INITIAL_BASE_DIR", prod_base)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", app_mode_file)
    monkeypatch.setattr(cfg, "PROD_APP_DIR", prod_app)
    monkeypatch.setattr(cfg, "DEV_SANDBOX_APP_DIR", dev_app)
    monkeypatch.setattr(cfg, "APP_DIR", dev_app)
    monkeypatch.setattr(hub, "_ACTIVE_HTTP_SERVER", None)
    monkeypatch.setattr(hub, "_ACTIVE_WEBVIEW_WINDOW", None)

    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("TABULAS_CODE_ENV", "dev")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "1")
    monkeypatch.setenv("TABULAS_APP_DIR", str(dev_app))

    captured: list[tuple[list[str], dict[str, Any]]] = []
    done_ev = threading.Event()

    def _fake_popen(cmd, **kwargs):
        captured.append((list(cmd), dict(kwargs)))
        done_ev.set()
        return None

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(hub, "_RESTART_IN_PROGRESS", False)
    code_p, body_p = hub.request_environment_handoff(
        "prod",
        confirm=True,
        port=5124,
        exit_fn=lambda: None,
        delay_seconds=0.0,
    )
    assert code_p == 200
    assert body_p["target_env"] == "prod"
    assert done_ev.wait(timeout=3.0)
    cmd_p, kw_p = captured[-1]
    env_p = kw_p["env"]
    assert env_p["APP_MODE"] == "prod"
    assert env_p["TABULAS_CODE_ENV"] == "prod"
    assert "TABULAS_DEV_SANDBOX" not in env_p
    assert "TABULAS_APP_DIR" not in env_p
    assert "--dev-sandbox" not in cmd_p
    assert cfg._read_persisted_app_mode(app_mode_file) == "prod"

    # Also verify switching to Dev explicitly sets all dev/sandbox env vars and --dev-sandbox
    captured.clear()
    done_ev.clear()
    monkeypatch.setattr(hub, "_RESTART_IN_PROGRESS", False)
    code_d, body_d = hub.request_environment_handoff(
        "dev",
        confirm=True,
        port=5125,
        exit_fn=lambda: None,
        delay_seconds=0.0,
    )
    assert code_d == 200
    assert body_d["target_env"] == "dev"
    assert done_ev.wait(timeout=3.0)
    cmd_d, kw_d = captured[-1]
    env_d = kw_d["env"]
    assert env_d["APP_MODE"] == "sandbox"
    assert env_d["TABULAS_CODE_ENV"] == "dev"
    assert env_d["TABULAS_DEV_SANDBOX"] == "1"
    assert env_d["TABULAS_APP_DIR"] == str(dev_app)
    assert "--dev-sandbox" in cmd_d


def test_cmp_veto_no_rebuild_choke_and_per_card_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.batch_processor as bp
    import Core.catalog_mmap as cm
    import Core.config as cfg
    import Core.fast_ingest_prep as fip
    import Core.multifeed_detector as md
    import Core.vision_grader as vg

    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "1")

    # 1. evaluate_cmp_subset_vetoes must NEVER call ensure_shared_catalog rebuild and caps OCR probes <= 6
    monkeypatch.setattr(
        cm,
        "ensure_shared_catalog",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Synchronous ensure_shared_catalog rebuild should never run!")),
    )
    monkeypatch.setattr(cm, "try_open_existing_shared_catalog_readonly", lambda **_kw: None)

    disk_backs: dict[str, list[str]] = {}
    for i in range(25):
        bp_img = tmp_path / f"sub_{i}_B.png"
        Image.new("RGB", (60, 80), (20, 30, 40)).save(bp_img)
        disk_backs[f"Parallel {i}"] = [str(bp_img)]

    ocr_calls = [0]

    def _counting_ocr(_img):
        ocr_calls[0] += 1
        return []

    res = cm.evaluate_cmp_subset_vetoes(
        "CMP099999",
        "2026 Topps",
        ["Base"] + [f"Parallel {i}" for i in range(25)],
        disk_back_paths=disk_backs,
        ocr_fn=_counting_ocr,
        base_dir=tmp_path,
    )
    assert res["scan_cmp"] == "CMP099999"
    # <= 6 image probes * 4 OCR calls per image (2 ROIs x norm/inv) = <= 24 OCR calls (not 25*4 = 100)
    assert ocr_calls[0] <= 24

    # 2. _process_batch_v2_locked emits [Card 1/1] SKU ... lines and card_started stage callbacks
    src_dir = tmp_path / "Incoming" / "B1"
    out_dir = tmp_path / "Batches" / "B1"
    src_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    f_p = src_dir / "card1_F.png"
    b_p = src_dir / "card1_B.png"
    Image.new("RGB", (120, 168), (50, 100, 150)).save(f_p)
    Image.new("RGB", (120, 168), (70, 110, 160)).save(b_p)

    unit = bp.ScanCardUnit(
        source_key="card1",
        unit_type="png_pair",
        front_path=f_p,
        back_path=b_p,
        holder_type="raw",
        scan_feed="auto",
        has_explicit_fb_marker=True,
    )
    root_df = pd.DataFrame(
        [{"Set": "2026 Topps", "Subset": "Base", "Card Number": "1", "Player": "Judge", "Team": "NYY", "Print Run": "", "Attributes": ""}]
    )

    monkeypatch.setattr(cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(cfg, "_INITIAL_BASE_DIR", tmp_path)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(
        bp,
        "load_scan_card_unit_images",
        lambda _u, **_kw: (Image.new("RGB", (120, 168), (50, 100, 150)), Image.new("RGB", (120, 168), (70, 110, 160))),
    )
    monkeypatch.setattr(md, "detect_multifeed_pair", lambda *_a, **_kw: {"is_multifeed": False})
    monkeypatch.setattr(
        fip,
        "fast_prepare_card_pair_for_id",
        lambda front_im, back_im, **_kw: type(
            "_Prep",
            (),
            {
                "front_upright_img": front_im,
                "back_upright_img": back_im,
                "front_id_crop_img": None,
                "back_id_crop_img": None,
                "front_box_px": (0, 0, front_im.width, front_im.height),
                "back_box_px": (0, 0, back_im.width, back_im.height),
                "ocr_bundle": {"back_rotation_angle": 0, "full_lines": ["1", "Judge"], "ocr_score": 180},
                "batch_geometry": {},
                "back_rotation_cw": 0,
                "front_rotation_cw": 0,
                "pre_cnum": "1",
                "sub_timings": {},
            },
        )(),
    )
    monkeypatch.setattr(
        vg,
        "extract_back_ocr_and_orient",
        lambda b_im, **_kw: (b_im, {"back_rotation_angle": 0, "full_lines": ["1", "Judge"], "ocr_score": 180}),
    )
    monkeypatch.setattr(vg, "match_card_identity", lambda *_a, **_kw: (root_df.iloc[0], 180, "test"))
    monkeypatch.setattr(vg, "orient_front_card_image", lambda front_img, **_kw: (front_img, 0, "ok"))
    monkeypatch.setattr(vg, "detect_physical_card_box", lambda im, **_kw: (0, 0, im.width, im.height))
    monkeypatch.setattr(
        vg,
        "identify_and_verify_card_pipeline",
        lambda **_kw: {
            "Set": "2026 Topps",
            "Subset": "Base",
            "Card_Number": "1",
            "Player": "Judge",
            "Team": "NYY",
            "Attributes": "",
            "OCR_Confidence": 180,
            "OCR_Signals": "T1_OCR_Lock",
            "Template_Similarity": 0.90,
            "id_vis_sim": 0.90,
            "Top_3_Template_Candidates": "Base(0.900)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
            "tier_tag": "T1_OCR_Lock",
            "valid_subsets": ["Base"],
        },
    )

    logs: list[str] = []
    stages: list[dict[str, Any]] = []
    bp._process_batch_v2_locked(
        source_folder=src_dir,
        batch_name="B1",
        out_dir=out_dir,
        units=[unit],
        orphans=[],
        all_units_snapshot=[unit],
        holder_mismatch_warning=None,
        root_df=root_df,
        parallels_map={("2026 Topps", "1", "Judge"): ["Base"]},
        ordinary_roots={"Base"},
        print_run_map={},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        fast_id_only=True,
        log_cb=logs.append,
        _slice_mode=True,
        _slice_items_meta=[{"item_id": 1, "scan_index": 0, "preassigned_sku": "0000101"}],
        _on_card_stage_cb=stages.append,
        _on_slice_item_result_cb=lambda _ev: None,
    )

    assert any(ev.get("event") == "card_started" and ev.get("sku") == "0000101" for ev in stages)
    assert any("[Card 1/1] SKU 0000101 -> identifying" in ln for ln in logs)
    assert any("[Card 1/1] SKU 0000101 -> 2026 Topps #1 Judge [Base]" in ln for ln in logs)
