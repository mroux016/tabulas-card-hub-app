from __future__ import annotations

import json
import os
import pickle
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from PIL import Image

# Ensure sandbox root is on sys.path and env vars point to isolated temp storage BEFORE importing Core
_SANDBOX_ROOT = Path(__file__).resolve().parent.parent
if str(_SANDBOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_SANDBOX_ROOT))

_BOOT_TMP = Path(tempfile.mkdtemp(prefix="tabulas_pytest_boot_"))
os.environ["CARDS_BASE_DIR"] = str(_BOOT_TMP / "Base")
os.environ["TABULAS_SET_LIBRARY_DIR"] = str(_BOOT_TMP / "SetLibrary")
os.environ["TABULAS_ARCHIVE_DIR"] = str(_BOOT_TMP / "Archive")

import Core.batch_processor as bp
import Core.database as db
import Core.neural_vision as nv
import Core.scraper_engine as se
import Core.tcdb_directory as td
import Core.vision_grader as vg


def _make_rgb_image(size: tuple[int, int] = (300, 420), color: tuple[int, int, int] = (200, 210, 220), dpi: tuple[int, int] | None = None) -> Image.Image:
    img = Image.new("RGB", size, color)
    if dpi is not None:
        img.info["dpi"] = dpi
    return img


def _setup_isolated_batch_env(tmp_path: Path, monkeypatch):
    base_dir = tmp_path / "Base"
    lib_dir = tmp_path / "SetLibrary"
    arch_dir = tmp_path / "Archive"
    batches_dir = lib_dir / "Unprocessed_Cards"
    reviewed_dir = lib_dir / "_My_Collection"
    ref_dir = lib_dir / "Reference_Library"
    data_dir = base_dir / "Data"
    cache_dir = base_dir / "Cache"
    diag_dir = cache_dir / "Grading_Diagnostics"
    for d in (batches_dir, reviewed_dir, ref_dir, data_dir, cache_dir, diag_dir, arch_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arch_dir))
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", batches_dir)
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", batches_dir)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: 1)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)
    monkeypatch.setattr(bp, "load_grading_tiers_cache", lambda: {})
    import Core.market_engine as me
    monkeypatch.setattr(me, "_load_pricing_strategy_settings", lambda: {}, raising=False)
    monkeypatch.setattr(bp, "_load_pricing_strategy_settings", lambda: {}, raising=False)
    return {
        "base_dir": base_dir,
        "lib_dir": lib_dir,
        "arch_dir": arch_dir,
        "batches_dir": batches_dir,
        "reviewed_dir": reviewed_dir,
        "ref_dir": ref_dir,
        "data_dir": data_dir,
        "cache_dir": cache_dir,
        "diag_dir": diag_dir,
    }


def _stub_batch_pipeline(
    monkeypatch,
    env: dict,
    *,
    capture: dict,
    size_mode: str = "standard",
    id_res_overrides: dict | None = None,
    mini_disamb_res: dict | None = None,
    crop_fn=None,
):
    def _fake_prep(front_raw, back_raw, **kwargs):
        capture["prep_kwargs"] = dict(kwargs)
        f_img = front_raw.copy()
        b_img = back_raw.copy()
        w, h = f_img.size
        return SimpleNamespace(
            front_upright_img=f_img,
            back_upright_img=b_img,
            front_id_crop_img=f_img.copy(),
            back_id_crop_img=b_img.copy(),
            front_box_px=(10, 10, w - 10, h - 10),
            back_box_px=(10, 10, w - 10, h - 10),
            ocr_bundle={"back_rotation_angle": 0, "pre_card_number": "1"},
            batch_geometry={
                "front": {
                    "outer_card_rect": [0.05, 0.05, 0.95, 0.95],
                    "outer_card_box_px": [10, 10, w - 10, h - 10],
                    "rotation_applied_deg": 0,
                },
                "back": {
                    "outer_card_rect": [0.05, 0.05, 0.95, 0.95],
                    "outer_card_box_px": [10, 10, w - 10, h - 10],
                    "rotation_applied_deg": 0,
                },
            },
            back_rotation_cw=0,
            front_rotation_cw=0,
            pre_cnum="1",
        )

    def _fake_id(**kwargs):
        capture["id_kwargs"] = dict(kwargs)
        base = {
            "Set": "2024 Topps 206",
            "Card_Number": "1",
            "Player": "Test Player",
            "Team": "Test Team",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base", "Piedmont Back", "Sweet Caporal Back"],
            "OCR_Confidence": 0.92,
            "OCR_Signals": "exact",
            "Template_Similarity": 0.65,
            "Top_3_Template_Candidates": "Base (0.65)",
            "Matched_Template_Front": "front.jpg",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
        }
        if id_res_overrides:
            base.update(id_res_overrides)
        return base

    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _fake_prep, raising=False)
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_id, raising=False)
    monkeypatch.setattr(vg, "orient_front_card_image", lambda **kw: (kw["front_img"], 0, "ok"), raising=False)
    monkeypatch.setattr(vg, "get_grading_diagnostics_path", lambda **kw: env["diag_dir"] / f"{kw.get('sku', '0000001')}.json", raising=False)
    monkeypatch.setattr(
        vg,
        "pre_grade_card_pair",
        lambda *a, **kw: {
            "Est_Grade": "9",
            "Est_PSA": "9",
            "Est_BGS": "9",
            "Centering_LR": "50/50",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9",
            "Sub_Edges": "9",
            "Sub_Surface": "9",
            "Grading_Notes": "ok",
        },
        raising=False,
    )

    def _fake_detect_size(front_img, **kwargs):
        capture["detect_size_kwargs"] = dict(kwargs)
        return {
            "detected_card_size": size_mode,
            "effective_card_size": size_mode,
            "size_confidence": 0.95,
            "reason": "mocked",
        }

    monkeypatch.setattr(bp, "_resolve_detect_card_size_fn", lambda: _fake_detect_size)

    filter_calls: list[dict] = []

    def _fake_filter(cands, card_size, **kwargs):
        filter_calls.append({"type": type(cands).__name__, "card_size": card_size, **kwargs})
        return cands

    capture["filter_calls"] = filter_calls
    monkeypatch.setattr(bp, "filter_candidates_by_card_size", _fake_filter)

    if mini_disamb_res is not None:
        monkeypatch.setattr(bp, "disambiguate_mini_back_variation", lambda *a, **kw: dict(mini_disamb_res))

    if crop_fn is not None:
        monkeypatch.setattr(
            bp,
            "_resolve_deskew_crop_helpers",
            lambda: (None, None, crop_fn),
        )


def test_batch_uniform_crop_default_opt_out_and_logging(tmp_path: Path, monkeypatch):
    env = _setup_isolated_batch_env(tmp_path, monkeypatch)
    src_dir = tmp_path / "Incoming"
    src_dir.mkdir()
    f_path = src_dir / "card_001_F.png"
    b_path = src_dir / "card_001_B.png"
    _make_rgb_image((400, 560)).save(f_path)
    _make_rgb_image((400, 560)).save(b_path)

    unit = bp.ScanCardUnit(
        unit_type="png_pair",
        front_path=f_path,
        back_path=b_path,
        source_key="card_001",
        holder_type="raw",
        scan_feed="fanfold_0deg",
        numeric_index=1,
    )
    root_df = pd.DataFrame(
        [{"Set": "2024 Topps", "Subset": "Base", "Card Number": "1", "Player": "Test Player", "Team": "T", "Print Run": "", "Attributes": ""}]
    )

    # 1) Default apply_uniform_crop=None -> enabled by default, _Raw_Originals preserved
    crop_calls = []

    def _ok_crop(img, **kwargs):
        crop_calls.append(kwargs.get("card_size"))
        return img.crop((10, 10, img.width - 10, img.height - 10)), {"cropped": True, "crop_box": [10, 10, img.width - 10, img.height - 10]}

    capture1: dict = {}
    _stub_batch_pipeline(monkeypatch, env, capture=capture1, crop_fn=_ok_crop)
    res1 = bp.process_scan_batch(
        source_folder=src_dir,
        batch_name="Batch_Default_Crop",
        root_df=root_df,
        card_units=[unit],
        auto_split_flatbed=False,
    )
    assert len(crop_calls) == 2
    df1 = res1[1]
    assert len(df1) == 1
    import Core.image_deskew as ideskew
    out_b1 = env["batches_dir"] / "Batch_Default_Crop"
    saved_f = out_b1 / df1.iloc[0]["Front_File"]
    assert not (out_b1 / "_Raw_Originals").exists()
    assert ideskew.has_raw_original_backup(saved_f)
    assert ideskew.get_raw_original_path(saved_f).is_file()
    with Image.open(saved_f) as im_out:
        assert im_out.size == (380, 540)

    # 2) Explicit apply_uniform_crop=False -> skipped
    crop_calls.clear()
    capture2: dict = {}
    _stub_batch_pipeline(monkeypatch, env, capture=capture2, crop_fn=_ok_crop)
    res2 = bp.process_scan_batch(
        source_folder=src_dir,
        batch_name="Batch_No_Crop",
        root_df=root_df,
        card_units=[unit],
        auto_split_flatbed=False,
        apply_uniform_crop=False,
    )
    assert len(crop_calls) == 0
    df2 = res2[1]
    saved_f2 = env["batches_dir"] / "Batch_No_Crop" / df2.iloc[0]["Front_File"]
    with Image.open(saved_f2) as im_out2:
        assert im_out2.size == (400, 560)

    # 3) Crop exception -> logged explicitly instead of swallowed silently
    logs: list[str] = []

    def _failing_crop(img, **kwargs):
        raise RuntimeError("synthetic crop failure")

    capture3: dict = {}
    _stub_batch_pipeline(monkeypatch, env, capture=capture3, crop_fn=_failing_crop)
    res3 = bp.process_scan_batch(
        source_folder=src_dir,
        batch_name="Batch_Fail_Crop",
        root_df=root_df,
        card_units=[unit],
        auto_split_flatbed=False,
        log_cb=logs.append,
    )
    assert len(res3[1]) == 1
    assert any("[Uniform Crop] Failed for" in m and "synthetic crop failure" in m for m in logs)


def test_batch_mini_forwarding_embedded_dpi_set_name_and_heuristic_back(tmp_path: Path, monkeypatch):
    env = _setup_isolated_batch_env(tmp_path, monkeypatch)
    src_dir = tmp_path / "IncomingMini"
    src_dir.mkdir()
    f_path = src_dir / "mini_001_F.png"
    b_path = src_dir / "mini_001_B.png"
    # 300 DPI embedded in image (should override scanner_dpi=600)
    _make_rgb_image((450, 780), dpi=(300, 300)).save(f_path, dpi=(300, 300))
    _make_rgb_image((450, 780), dpi=(300, 300)).save(b_path, dpi=(300, 300))

    unit = bp.ScanCardUnit(
        unit_type="png_pair",
        front_path=f_path,
        back_path=b_path,
        source_key="mini_001",
        holder_type="raw",
        scan_feed="fanfold_0deg",
        numeric_index=1,
    )
    root_df = pd.DataFrame(
        [
            {"Set": "2024 Topps 206", "Subset": "Base", "Card Number": "1", "Player": "Test Player", "Team": "T", "Print Run": "", "Attributes": ""},
            {"Set": "2024 Topps 206", "Subset": "Piedmont Back", "Card Number": "1", "Player": "Test Player", "Team": "T", "Print Run": "", "Attributes": ""},
        ]
    )

    capture: dict = {}
    _stub_batch_pipeline(
        monkeypatch,
        env,
        capture=capture,
        size_mode="mini",
        id_res_overrides={
            "Set": "2024 Topps 206",
            "Subset": "Base",
            "valid_subsets": ["Base", "Piedmont Back", "Sweet Caporal Back"],
            "Needs_Review": True,
            "Review_Reason": "Ambiguous mini back parallel tie",
            "Template_Similarity": 0.42,
            "Matched_Template_Back": "",
            "Top_3_Template_Candidates": "",
        },
        mini_disamb_res={
            "method": "border_color_heuristic",
            "used_back_templates": False,
            "recommended_subset": "Piedmont Back",
            "best_subset": "Piedmont Back",
            "confidence": 0.72,
            "top_candidates": {"Piedmont Back": 0.72, "Sweet Caporal Back": 0.41},
        },
    )
    monkeypatch.setattr(bp, "classify_subset_size_family", lambda sub, sname="": "mini")

    res = bp.process_scan_batch(
        source_folder=src_dir,
        batch_name="Batch_Mini",
        root_df=root_df,
        parallels_map={("2024 Topps 206", "Base", "1"): ["Base", "Piedmont Back", "Sweet Caporal Back"]},
        locked_set="2024 Topps 206",
        card_size="mini",
        card_units=[unit],
        auto_split_flatbed=False,
        apply_uniform_crop=False,
    )

    assert capture["prep_kwargs"]["card_size"] == "mini"
    assert capture["prep_kwargs"]["expected_format"] == "mini"
    assert capture["id_kwargs"]["card_size_override"] == "mini"
    assert capture["detect_size_kwargs"]["image_dpi"] == pytest.approx(300.0)
    assert any(c.get("set_name") == "2024 Topps 206" for c in capture["filter_calls"])

    row = res[1].iloc[0]
    assert row["Subset_Parallel"] == "Piedmont Back"
    assert row["Needs_Review"] == "False"
    assert row.get("Review_Reason", "") == ""
    assert float(row["Template_Similarity"]) >= 0.72
    assert "Piedmont Back" in row["Matched_Template_Back"]
    assert "Piedmont Back" in row["Top_3_Template_Candidates"]

    # Also verify _fallback_detect_card_size_class prefers image_dpi=300 over dpi=600
    fb_res = bp._fallback_detect_card_size_class(
        _make_rgb_image((750, 1050)),
        dpi=600,
        image_dpi=300.0,
        card_size_hint="auto",
    )
    assert fb_res["detected_card_size"] == "standard"


def test_neural_cache_invalidation_pruning_and_cross_process_reload(tmp_path: Path, monkeypatch):
    cache_dir = tmp_path / "Cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    pkl_path = cache_dir / "neural_embeddings_v1.pkl"
    monkeypatch.setattr(nv, "NEURAL_EMBEDDINGS_CACHE_FILE", pkl_path)

    sample_cache = {
        "schema": nv.NEURAL_CACHE_SCHEMA_V25,
        "model": nv.DINOV2_MODEL_FILENAME,
        "embeddings": {
            "d:/lib/2026_topps_chrome/card1_f.jpg": {
                "path": str(tmp_path / "2026_Topps_Chrome" / "card1_F.jpg"),
                "set_key": nv.canonical_set_key("2026 Topps Chrome"),
                "vec": [0.1, 0.2],
            },
            "d:/lib/2025_bowman/card2_f.jpg": {
                "path": str(tmp_path / "2025_Bowman" / "card2_F.jpg"),
                "set_key": nv.canonical_set_key("2025 Bowman"),
                "vec": [0.3, 0.4],
            },
        },
    }
    with open(pkl_path, "wb") as f:
        pickle.dump(sample_cache, f)

    loaded = nv.load_neural_embeddings_cache(force_reload=True)
    assert len(loaded["embeddings"]) == 2
    nv._SET_MATRIX_CACHE[("dummy", "F")] = (1, [], None)  # type: ignore[assignment]
    nv._PAR_GROUP_MATRIX_CACHE[("dummy",)] = (1, {})

    res = nv.invalidate_neural_caches(
        reason="unit_test",
        changed_sets=["2026 Topps Chrome"],
        purge_disk_cache=False,
    )
    assert res["ok"] is True
    assert res["pruned_disk_entries"] == 1
    assert res["purged_disk_file"] is False
    assert nv._MEM_EMBED_CACHE is None
    assert len(nv._SET_MATRIX_CACHE) == 0
    assert len(nv._PAR_GROUP_MATRIX_CACHE) == 0
    assert nv._neural_cache_gen_path().exists()

    reloaded = nv.load_neural_embeddings_cache()
    assert len(reloaded["embeddings"]) == 1
    assert "d:/lib/2025_bowman/card2_f.jpg" in reloaded["embeddings"]

    # Simulate another process bumping neural_cache_gen.json without changing pickle mtime
    orig_mtime = pkl_path.stat().st_mtime
    nv._write_neural_cache_gen_sidecar(reason="other_proc", changed_sets=["2025 Bowman"])
    # Ensure load_neural_embeddings_cache detects generation change
    assert nv._MEM_CACHE_GEN_TOKEN != nv._read_neural_cache_gen_token()
    reloaded2 = nv.load_neural_embeddings_cache()
    assert pkl_path.stat().st_mtime == orig_mtime
    assert nv._MEM_CACHE_GEN_TOKEN == nv._read_neural_cache_gen_token()
    assert len(reloaded2["embeddings"]) == 1

    # Offline refresh helper falls back cleanly when model is absent
    monkeypatch.setattr(nv, "get_neural_embedding_engine", lambda load_now=False: None)
    ref_res = nv.refresh_neural_embeddings_for_sets(["2025 Bowman"])
    assert ref_res["ok"] is True
    assert ref_res["refreshed"] is False
    assert ref_res["reason"] == "model_unavailable"

    # Full disk purge
    purge_res = nv.invalidate_neural_caches(reason="purge_test", purge_disk_cache=True)
    assert purge_res["purged_disk_file"] is True
    assert not pkl_path.exists()


def test_scraper_and_directory_sync_trigger_visual_cache_refresh(tmp_path: Path, monkeypatch):
    calls: list[dict] = []

    def _fake_invalidate(**kwargs):
        calls.append(dict(kwargs))
        return {"ok": True}

    monkeypatch.setattr(vg, "invalidate_all_visual_caches", _fake_invalidate, raising=False)

    # 1) scraper_engine.sync_set_library_download_status (offline)
    ref_dir = tmp_path / "Reference_Library"
    chk_dir = tmp_path / "Set_Checklists"
    master_csv = tmp_path / "Master_Checklist.csv"
    master_bak = tmp_path / "Master_Checklist_Backup.csv"
    ref_dir.mkdir(parents=True)
    chk_dir.mkdir(parents=True)

    set_csv = chk_dir / "2026_Topps_Test.csv"
    pd.DataFrame(
        [
            {
                "Set": "2026 Topps Test",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Player One",
                "Team": "Team A",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": "12345",
                "TCDB_Image_Status": "Front",
                "Front_Downloaded": "No",
                "Back_Downloaded": "No",
            }
        ]
    ).to_csv(set_csv, index=False, encoding="utf-8-sig")

    monkeypatch.setattr(se, "ensure_directories", lambda: None)
    monkeypatch.setattr(se, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(se, "SET_CHECKLISTS_DIR", chk_dir)
    monkeypatch.setattr(se, "CHECKLIST_PATH", master_csv)
    monkeypatch.setattr(se, "CHECKLIST_BACKUP_PATH", master_bak)
    monkeypatch.setattr(se, "log_msg", lambda *a, **kw: None)

    sync_res = se.sync_set_library_download_status(rebuild_master_checklist=True)
    assert sync_res["updated_sets"] == 1
    assert len(calls) == 1
    assert calls[0]["reason"] == "tcdb_reference_download"
    assert calls[0]["purge_disk_caches"] is True
    assert "2026 Topps Test" in (calls[0]["changed_sets"] or [])

    # 2) tcdb_directory.deduplicate_tracked_sets_json (offline)
    calls.clear()
    tracked_json = tmp_path / "tracked_sets.json"
    tracked_json.write_text(
        json.dumps(
            [
                {"Set": "2026 Topps Test", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/999001", "Last_Scraped": "2026-12-01 10:00"},
                {"Set": "2026 Topps Test", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/999001", "Last_Scraped": ""},
            ]
        ),
        encoding="utf-8",
    )
    dedup_res = td.deduplicate_tracked_sets_json(tracked_json)
    assert dedup_res["modified"] is True
    assert len(calls) == 1
    assert calls[0]["reason"] == "tcdb_directory_sync"
    assert calls[0]["purge_disk_caches"] is True


def test_database_commits_v1_and_v2_trigger_visual_cache_refresh(tmp_path: Path, monkeypatch):
    env = _setup_isolated_batch_env(tmp_path, monkeypatch)
    inv_csv = env["data_dir"] / "Inventory.csv"
    inv_bak = env["data_dir"] / "Inventory_Backup.csv"

    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "INVENTORY_BACKUP_FILE", inv_bak, raising=False)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", env["reviewed_dir"])
    monkeypatch.setattr(db, "PROCESSED_ARCHIVE_DIR", env["arch_dir"] / "Processed_Batches")
    monkeypatch.setattr(db, "ARCHIVE_SCAN_PATH", env["arch_dir"] / "Processed_Scans")
    monkeypatch.setattr(db, "INPUT_PATH", env["batches_dir"])
    monkeypatch.setattr(db, "FALLBACK_SCAN_PATH", env["batches_dir"])
    monkeypatch.setattr(db, "CACHE_DIR", env["cache_dir"], raising=False)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "save_inventory_df", lambda df: df.to_csv(inv_csv, index=False, encoding="utf-8-sig"))
    monkeypatch.setattr(db, "sync_inventory_copy_numbers", lambda df, save_if_changed=False: (df, 0), raising=False)
    monkeypatch.setattr(db, "_record_committed_cards_to_prototype_bank", lambda *a, **kw: 0)

    calls: list[dict] = []
    monkeypatch.setattr(
        vg,
        "invalidate_all_visual_caches",
        lambda **kw: calls.append(dict(kw)) or {"ok": True},
        raising=False,
    )

    # 1) commit_batch_to_inventory (v1)
    b1 = env["batches_dir"] / "Batch_V1"
    b1.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "SKU": "0000001",
                "Set": "2026 Topps Series 1",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Player V1",
                "Team": "Team V1",
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Front_File": "",
                "Back_File": "",
                "Needs_Review": "False",
                "Review_Reason": "",
            }
        ]
    ).to_csv(b1 / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    res_v1 = db.commit_batch_to_inventory(b1, move_images_and_archive=False, recalculate_sales_strategy=False)
    assert res_v1["committed_cards"] == 1
    assert len(calls) == 1
    assert calls[0]["reason"] == "batch_commit"
    assert calls[0]["purge_disk_caches"] is True
    assert "2026 Topps Series 1" in (calls[0]["changed_sets"] or [])

    # 2) commit_batch_to_inventory_v2 (v2)
    calls.clear()
    b2 = env["batches_dir"] / "Batch_V2"
    b2.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "SKU": "0000002",
                "Set": "2025 Bowman Chrome",
                "Subset_Parallel": "Base",
                "Card_Number": "#2",
                "Player": "Player V2",
                "Team": "Team V2",
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Front_File": "",
                "Back_File": "",
                "Needs_Review": "False",
                "Review_Reason": "",
            }
        ]
    ).to_csv(b2 / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    res_v2 = db.commit_batch_to_inventory_v2(b2, move_images_and_archive=False, recalculate_sales_strategy=False)
    assert res_v2["success"] is True
    assert res_v2["committed_cards"] == 1
    assert len(calls) == 1
    assert calls[0]["reason"] == "batch_commit"
    assert calls[0]["purge_disk_caches"] is True
    assert "2025 Bowman Chrome" in (calls[0]["changed_sets"] or [])
