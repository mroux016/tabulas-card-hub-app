"""Isolated offline unit & regression tests for v0.27.0-beta.5:
  1. Tight 0%-margin visual-ID crop decoupled from 5.5% breathable display crop.
  2. Fast zero-reencode raw backup (`shutil.copy2`) and `compress_level=1` PNG writes.
  3. Batch-learned orientation fast-path (back & front) avoiding multi-angle sweeps.
  4. Tier 2 confirmed Base cards (`OCR 179`, `Vis >= 0.76`) NOT falsely flagged Review,
     Tier 2/3 Base preference over alphabetical parallels, and concise Review reasons.
  5. Shared per-set Chrome parallel embedding cache + folder-vs-prefix holder warning.
  6. Hardened post-commit archival (v1, v2, HTTP `/api/batches/commit`, sanitized folder
     matching, `_Raw_Originals/` preservation, collision handling, orphan guard).
"""

from __future__ import annotations

import importlib
import io
import json
import shutil
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image


def _make_card_on_white_bed(
    w: int = 500,
    h: int = 700,
    margin_x: int = 70,
    margin_y: int = 90,
    card_color: tuple[int, int, int] = (34, 72, 138),
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Creates a clean synthetic card on a pure-white scanner bed (248, 248, 248)."""
    arr = np.full((h, w, 3), 248, dtype=np.uint8)
    x1, y1, x2, y2 = margin_x, margin_y, w - margin_x, h - margin_y
    cv2.rectangle(arr, (x1, y1), (x2, y2), card_color, -1)
    cv2.rectangle(arr, (x1 + 18, y1 + 22), (x2 - 18, y2 - 22), (210, 175, 95), -1)
    cv2.rectangle(arr, (x1 + 50, y1 + 60), (x2 - 50, y2 - 60), (48, 120, 82), -1)
    return Image.fromarray(arr, mode="RGB"), (x1, y1, x2, y2)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    base_dir = tmp_path / "TabulasBase"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache").mkdir(parents=True, exist_ok=True)
    (base_dir / "Logs" / "Logs").mkdir(parents=True, exist_ok=True)
    (set_lib / "_My_Collection").mkdir(parents=True, exist_ok=True)
    (set_lib / "Reference_Library").mkdir(parents=True, exist_ok=True)
    (set_lib / "Unprocessed_Cards" / "Incoming_Scans").mkdir(parents=True, exist_ok=True)
    (set_lib / "Unprocessed_Cards" / "Batches").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as ideskew
    import Core.parallel_inference as pi
    import Core.vision_grader as vg

    importlib.reload(cfg)
    importlib.reload(db)
    importlib.reload(ideskew)
    importlib.reload(vg)
    importlib.reload(bp)
    cfg.ensure_directories()

    return {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "cfg": cfg,
        "db": db,
        "ideskew": ideskew,
        "pi": pi,
        "vg": vg,
        "bp": bp,
    }


# ==============================================================================
# 1. TIGHT 0%-MARGIN VISUAL-ID CROP VS. 5.5% BREATHABLE DISPLAY CROP
# ==============================================================================
def test_tight_visual_id_crop_decoupled_from_uniform_display_crop(isolated_env, monkeypatch):
    ideskew = isolated_env["ideskew"]
    bp = isolated_env["bp"]
    vg = isolated_env["vg"]
    cfg = isolated_env["cfg"]

    img, box = _make_card_on_white_bed(w=500, h=700, margin_x=70, margin_y=90)
    x1, y1, x2, y2 = box
    outer_rect = [x1 / 500.0, y1 / 700.0, (x2 - x1) / 500.0, (y2 - y1) / 700.0]

    # Display crop retains 5.5% breathable margin around the physical card
    disp_img, disp_meta = ideskew.apply_uniform_card_crop(
        img, card_size="standard", outer_card_rect=outer_rect, margin_ratio=0.055
    )
    assert disp_img.width > (x2 - x1)
    assert disp_img.height > (y2 - y1)
    assert disp_meta["margin_ratio"] == pytest.approx(0.055, abs=1e-4)

    # Tight visual-ID crop is strictly 0% margin inside outer_card_rect (no white bed!)
    tight_img = ideskew.extract_tight_card_crop(
        disp_img, outer_card_rect=disp_meta["outer_card_rect"]
    )
    assert abs(tight_img.width - (x2 - x1)) <= 2
    assert abs(tight_img.height - (y2 - y1)) <= 2
    # Perimeter of tight crop must be card border color (blue-ish), NOT pure white scanner bed (248)
    tight_arr = np.asarray(tight_img, dtype=np.uint8)
    assert float(tight_arr[0, :, :].mean()) < 120.0
    assert float(tight_arr[-1, :, :].mean()) < 120.0

    # End-to-end check through process_scan_batch: visual ID gets tight 0%-margin crop,
    # saved display PNG preserves 5.5% breathable uniform crop!
    src_folder = cfg.INPUT_PATH / "Test_TightCrop_Batch"
    src_folder.mkdir(parents=True, exist_ok=True)
    f_src = src_folder / "PS_0001_F.png"
    b_src = src_folder / "PS_0001_B.png"
    img.save(f_src, format="PNG", compress_level=1)
    img.save(b_src, format="PNG", compress_level=1)

    captured_id_crops: list[tuple[int, int]] = []

    def _fake_prep(front_raw, back_raw, **kwargs):
        tight_f = ideskew.extract_tight_card_crop(front_raw, outer_card_rect=outer_rect, card_box_px=box)
        tight_b = ideskew.extract_tight_card_crop(back_raw, outer_card_rect=outer_rect, card_box_px=box)
        return vg.PreprocessedCardPair(
            front_upright_img=front_raw,
            back_upright_img=back_raw,
            front_box_px=box,
            back_box_px=box,
            front_id_crop_img=tight_f,
            back_id_crop_img=tight_b,
            ocr_bundle={"full_lines": ["2026 TOPPS CHROME", "#1", "TEST PLAYER"], "back_rotation_angle": 0},
            batch_geometry={
                "schema_version": 1,
                "front": {"outer_card_rect": outer_rect, "outer_card_box_px": list(box), "image_size": [500, 700]},
                "back": {"outer_card_rect": outer_rect, "outer_card_box_px": list(box), "image_size": [500, 700]},
            },
            pre_cnum="1",
            front_rotation_cw=0,
            back_rotation_cw=0,
        )

    def _fake_id(**kwargs):
        fc = kwargs.get("front_id_crop_img")
        assert fc is not None
        captured_id_crops.append((fc.width, fc.height))
        return {
            "Set": "2026 Topps Chrome Baseball",
            "Card_Number": "1",
            "Player": "Test Player",
            "Team": "Yankees",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 192,
            "OCR_Signals": "T1_OCR_Lock",
            "Template_Similarity": 0.91,
            "Top_3_Template_Candidates": "Base(0.910)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
        }

    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _fake_prep)
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_id)
    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *a, **kw: {
            "Est_Grade": "PSA 9",
            "Est_PSA": "9",
            "Est_BGS": "9",
            "Centering_LR": "50/50",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9",
            "Sub_Edges": "9",
            "Sub_Surface": "9",
            "Grading_Notes": "",
        },
    )

    out_dir, man_df = bp.process_scan_batch(
        batch_name="Test_TightCrop_Batch",
        source_folder=src_folder,
        apply_uniform_crop=True,
    )
    assert len(captured_id_crops) == 1
    assert captured_id_crops[0] == (x2 - x1, y2 - y1)

    saved_front = out_dir / str(man_df.iloc[0]["Front_File"])
    assert saved_front.is_file()
    with Image.open(saved_front) as saved_im:
        assert saved_im.width > (x2 - x1)
        assert saved_im.height > (y2 - y1)


# ==============================================================================
# 2. FAST ZERO-REENCODE RAW BACKUP & COMPRESS_LEVEL=1 PNG WRITES
# ==============================================================================
def test_fast_raw_backup_copy2_and_png_compress_level_1(isolated_env, tmp_path, monkeypatch):
    ideskew = isolated_env["ideskew"]
    bp = isolated_env["bp"]

    src_dir = tmp_path / "scans"
    src_dir.mkdir(parents=True, exist_ok=True)
    src_png = src_dir / "PS_0001_F.png"
    img, _ = _make_card_on_white_bed(w=240, h=336, margin_x=20, margin_y=28)
    img.save(src_png, format="PNG", compress_level=1)
    orig_bytes = src_png.read_bytes()

    copy_calls: list[tuple[str, str]] = []
    real_copy2 = shutil.copy2

    def _spy_copy2(s, d, *a, **kw):
        copy_calls.append((str(s), str(d)))
        return real_copy2(s, d, *a, **kw)

    monkeypatch.setattr(ideskew.shutil, "copy2", _spy_copy2)
    raw_p = ideskew.ensure_raw_original_backup(src_png)
    assert raw_p.is_file()
    assert len(copy_calls) == 1
    assert raw_p.read_bytes() == orig_bytes

    # Calling again is a no-op (never overwrites existing raw backup)
    ideskew.ensure_raw_original_backup(src_png)
    assert len(copy_calls) == 1

    # `_save_raw_original_once` with source_file_path also uses shutil.copy2 with zero PIL re-encode
    bp_copy_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(bp.shutil, "copy2", lambda s, d, *a, **kw: (bp_copy_calls.append((str(s), str(d))), real_copy2(s, d, *a, **kw))[1])
    work_p = tmp_path / "batch_out" / "card_F.png"
    work_p.parent.mkdir(parents=True, exist_ok=True)
    raw_bp = bp._save_raw_original_once(None, work_p, ".png", source_file_path=src_png)
    assert raw_bp is not None and raw_bp.is_file()
    assert len(bp_copy_calls) == 1
    assert raw_bp.read_bytes() == orig_bytes

    # Working PNG writes via `save_card_image_atomic` pass `compress_level=1, optimize=False`
    save_kwargs_seen: list[dict] = []
    orig_save = Image.Image.save

    def _spy_save(self, fp, format=None, **params):
        if str(format or "").upper() == "PNG":
            save_kwargs_seen.append(dict(params))
        return orig_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", _spy_save)
    ideskew.save_card_image_atomic(img, work_p)
    assert save_kwargs_seen
    assert save_kwargs_seen[-1].get("compress_level") == 1
    assert save_kwargs_seen[-1].get("optimize") is False


# ==============================================================================
# 3. BATCH-LEARNED ORIENTATION FAST-PATH
# ==============================================================================
def test_batch_learned_orientation_fast_path_tries_learned_angle_first(isolated_env, monkeypatch):
    vg = isolated_env["vg"]

    # Landscape raw back scan that needs 90 deg CW to become upright portrait
    raw_back = Image.new("RGB", (600, 420), (240, 240, 240))
    ocr_angles_seen: list[tuple[int, int]] = []

    def _fake_ocr_detailed(arr_np, **kwargs):
        h, w = arr_np.shape[:2]
        ocr_angles_seen.append((w, h))
        # Upright portrait (h > w) returns rich card back OCR tokens
        if h > w:
            return [
                {"text": "2026 TOPPS CHROME", "bw": 180, "bh": 22, "conf": 0.98, "cy": 0.12},
                {"text": "BATTING STATS", "bw": 150, "bh": 20, "conf": 0.96, "cy": 0.25},
                {"text": "HEIGHT 6-2 WEIGHT 210", "bw": 170, "bh": 20, "conf": 0.95, "cy": 0.40},
                {"text": "NEW YORK YANKEES", "bw": 160, "bh": 20, "conf": 0.95, "cy": 0.55},
                {"text": "MLBPA OFFICIAL", "bw": 140, "bh": 20, "conf": 0.94, "cy": 0.85},
            ]
        return []

    monkeypatch.setattr(vg, "_run_rapidocr_detailed", _fake_ocr_detailed)
    monkeypatch.setattr(vg, "_run_rapidocr_lines", lambda arr_np: ["2026 TOPPS CHROME"])

    # With learned_batch_cw_deg=90, orient_scan_back_upright tries 90 deg CW FIRST and fast-exits in 1 pass!
    upright_b, cw_deg, reason, _bundle = vg.orient_scan_back_upright(
        raw_back,
        back_box_px=(20, 20, 580, 400),
        learned_batch_cw_deg=90,
    )
    assert cw_deg == 90
    assert "BatchLearnedBackOCR(90deg_CW" in reason
    assert len(ocr_angles_seen) == 1
    assert upright_b.height > upright_b.width

    # Same fast-path for front orientation with learned_batch_cw_deg=90
    front_calls: list[tuple[int, int]] = []

    def _fake_front_ocr(arr_np, **kwargs):
        h, w = arr_np.shape[:2]
        front_calls.append((w, h))
        if h > w:
            return [
                {"text": "AARON JUDGE", "bw": 160, "bh": 22, "conf": 0.97, "cy": 0.15},
                {"text": "TOPPS CHROME", "bw": 140, "bh": 20, "conf": 0.96, "cy": 0.85},
            ]
        return []

    monkeypatch.setattr(vg, "_run_rapidocr_detailed", _fake_front_ocr)
    upright_f, f_cw, f_reason = vg.orient_scan_front_upright(
        raw_back,
        front_box_px=(20, 20, 580, 400),
        scan_feed="fanfold_0deg",
        learned_batch_cw_deg=90,
    )
    assert f_cw == 90
    assert "BatchLearnedFrontOCR(90deg_CW)" in f_reason
    assert len(front_calls) == 1
    assert upright_f.height > upright_f.width


# ==============================================================================
# 4. TIER 2 CONFIRMED BASE CARDS NOT FALSELY FLAGGED REVIEW + CONCISE REASONS
# ==============================================================================
def test_tier2_confirmed_base_card_not_falsely_flagged_and_review_reason_logged(isolated_env, monkeypatch):
    vg = isolated_env["vg"]
    bp = isolated_env["bp"]

    root_df = pd.DataFrame([
        {
            "Set": "2026 Topps Chrome Black Baseball",
            "Subset": "Base",
            "Card Number": "42",
            "Player": "Shohei Ohtani",
            "Team": "Dodgers",
            "Print Run": "",
            "Attributes": "",
            "norm_cnum": "42",
            "norm_player": "SHOHEIOHTANI",
            "norm_team": "DODGERS",
        }
    ])
    # Alphabetical parallels BEFORE "Base" to also test Tier 2 Base preference!
    parallels_map = {
        ("2026 Topps Chrome Black Baseball", "42", "SHOHEIOHTANI"): [
            "Aqua Refractor",
            "Base",
            "Green Refractor",
            "Refractor",
        ]
    }
    img, box = _make_card_on_white_bed(w=400, h=560, margin_x=40, margin_y=56)

    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(vg, "match_card_identity", lambda bundle, df: (df.iloc[0], 179, "Num+Plr"))

    verified_subsets_checked: list[str] = []

    def _fake_verify(scan_f, scan_b, set_name, sub_name, cnum, *a, **kw):
        verified_subsets_checked.append(sub_name)
        return {
            "has_ref": True,
            "sim": 0.78,
            "front_sim": 0.78,
            "back_sim": 0.78,
            "front_rel": "ref_F.jpg",
            "back_rel": "ref_B.jpg",
            "source": "Reference_Library+DINOv2",
        }

    monkeypatch.setattr(vg, "_verify_candidate_whole_image", _fake_verify)
    # Simulate match_front_to_templates returning Base with is_ambig=True (tight Chrome margin)
    monkeypatch.setattr(
        vg,
        "match_front_to_templates",
        lambda **kw: ("Base", 0.77, "Base(0.77) | Refractor(0.76)", True, 0.77, 0.01, "Set_Library_Exact", "ref_F.jpg", "ref_B.jpg"),
    )
    monkeypatch.setattr(vg, "score_border_ring_parallel", lambda *a, **kw: {"is_colored_border": False, "score_delta": 0.0, "reason": ""})

    res = vg.identify_and_verify_card_pipeline(
        front_img=img,
        back_oriented=img,
        front_box=box,
        back_box=box,
        ocr_bundle={"full_lines": ["2026 TOPPS CHROME BLACK", "#42", "SHOHEI OHTANI"]},
        active_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    # Tier 2 MUST have checked "Base" (not alphabetical "Aqua Refractor")
    assert verified_subsets_checked == ["Base"]
    assert res["Subset"] == "Base"
    assert res["Needs_Review"] is False
    assert res["Review_Reason"] == ""
    assert bp.format_review_badge({"Needs_Review": "False", "Review_Reason": ""}) == ""

    # Now verify flagged cards emit concise review reasons in Review_Reason and format_review_badge
    monkeypatch.setattr(vg, "match_card_identity", lambda bundle, df: (df.iloc[0], 195, "Num+Plr+Team"))
    monkeypatch.setattr(
        vg,
        "_verify_candidate_whole_image",
        lambda *a, **kw: {"has_ref": True, "sim": 0.61, "front_sim": 0.61, "back_sim": 0.61, "front_rel": "ref_F.jpg", "back_rel": "", "source": "Ref"},
    )
    monkeypatch.setattr(
        vg,
        "match_front_to_templates",
        lambda **kw: ("Base", 0.61, "Base(0.61)", False, 0.61, 0.15, "Set_Library_Exact", "ref_F.jpg", ""),
    )
    res_low = vg.identify_and_verify_card_pipeline(
        front_img=img,
        back_oriented=img,
        front_box=box,
        back_box=box,
        ocr_bundle={"full_lines": ["2026 TOPPS CHROME BLACK", "#42", "SHOHEI OHTANI"]},
        active_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res_low["Needs_Review"] is True
    assert "low_vis_sim" in res_low["Review_Reason"]
    badge = bp.format_review_badge({"Needs_Review": "True", "Review_Reason": res_low["Review_Reason"]})
    assert badge == " | 🚩 Review (low_vis_sim)"

    # Ambiguous non-base parallel badge
    badge_ambig = bp.format_review_badge({"Needs_Review": "True", "Review_Reason": "parallel_ambiguous"})
    assert badge_ambig == " | 🚩 Review (parallel_ambiguous)"


# ==============================================================================
# 5. PER-SET PARALLEL EMBEDDING CACHE & FOLDER-VS-PREFIX HOLDER WARNING
# ==============================================================================
def test_per_set_parallel_cache_avoids_recomputation_across_chrome_cards(isolated_env, tmp_path, monkeypatch):
    vg = isolated_env["vg"]
    vg.clear_zeroshot_caches()
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)

    ref_dir = tmp_path / "chrome_refs"
    ref_dir.mkdir(parents=True, exist_ok=True)
    # Create synthetic references for 3 cards (Base + Green Refractor)
    paths: dict[tuple[str, str], str] = {}
    for cn, col_b, col_g in [
        ("1", (215, 215, 220), (40, 175, 75)),
        ("2", (210, 212, 218), (45, 180, 70)),
        ("3", (220, 218, 215), (38, 170, 80)),
    ]:
        im_b, _ = _make_card_on_white_bed(w=220, h=308, margin_x=10, margin_y=14, card_color=col_b)
        p_b = ref_dir / f"card_{cn}_Base_F.jpg"
        im_b.save(p_b, format="JPEG", quality=90)
        paths[(cn, "Base")] = str(p_b)

        im_g, _ = _make_card_on_white_bed(w=220, h=308, margin_x=10, margin_y=14, card_color=col_g)
        p_g = ref_dir / f"card_{cn}_Green_F.jpg"
        im_g.save(p_g, format="JPEG", quality=90)
        paths[(cn, "Green Refractor")] = str(p_g)

    set_tmpls = {
        "Base": {
            "cards": {
                "1": [{"front_path": paths[("1", "Base")]}],
                "2": [{"front_path": paths[("2", "Base")]}],
                "3": [{"front_path": paths[("3", "Base")]}],
            }
        },
        "Green Refractor": {
            "cards": {
                # Card 1 and Card 2 lack direct Green Refractor refs (zero-shot via peer #3!)
                "3": [{"front_path": paths[("3", "Green Refractor")]}],
            }
        },
    }

    q_arr = np.asarray(_make_card_on_white_bed(w=220, h=308, margin_x=10, margin_y=14, card_color=(42, 178, 74))[0])
    inf = vg.get_shared_zeroshot_inferencer(use_neural=False)
    assert inf is not None

    # Card 1 populates the cache for peer #3 (Base + Green Refractor) and card #1 Base
    r1 = vg._run_zeroshot_parallel_tournament(
        scan_front_cal=q_arr,
        set_name="2026 Topps Chrome Baseball",
        card_number="1",
        candidates_to_check=["Base", "Green Refractor"],
        set_tmpls=set_tmpls,
        exact_card_revs=[],
        set_rev_pars={},
    )
    assert r1
    stats_after_1 = inf.ref_cache_stats

    # Card 2 reuses peer #3's cached embeddings with ZERO extra misses for peer #3!
    r2 = vg._run_zeroshot_parallel_tournament(
        scan_front_cal=q_arr,
        set_name="2026 Topps Chrome Baseball",
        card_number="2",
        candidates_to_check=["Base", "Green Refractor"],
        set_tmpls=set_tmpls,
        exact_card_revs=[],
        set_rev_pars={},
    )
    assert r2
    stats_after_2 = inf.ref_cache_stats
    assert stats_after_2["hits"] > stats_after_1["hits"]

    # Running Card 2 again should have 100% cache hits (0 new misses!)
    misses_before_repeat = stats_after_2["misses"]
    hits_before_repeat = stats_after_2["hits"]
    vg._run_zeroshot_parallel_tournament(
        scan_front_cal=q_arr,
        set_name="2026 Topps Chrome Baseball",
        card_number="2",
        candidates_to_check=["Base", "Green Refractor"],
        set_tmpls=set_tmpls,
        exact_card_revs=[],
        set_rev_pars={},
    )
    stats_after_3 = inf.ref_cache_stats
    assert stats_after_3["misses"] == misses_before_repeat
    assert stats_after_3["hits"] > hits_before_repeat


def test_folder_vs_prefix_holder_mismatch_warning(isolated_env, tmp_path):
    bp = isolated_env["bp"]
    folder = tmp_path / "Toploaders - 2026 Chrome"
    folder.mkdir(parents=True, exist_ok=True)
    f1 = folder / "PS_0001_F.png"
    b1 = folder / "PS_0001_B.png"
    f1.write_bytes(b"x")
    b1.write_bytes(b"x")

    units, _orphans = bp.pair_scan_folder_inputs(folder)
    assert len(units) == 1
    assert units[0].holder_type == "penny_sleeve"

    warn = bp.detect_folder_prefix_holder_mismatch(folder.name, units)
    assert warn is not None
    assert "Holder Mismatch" in warn
    assert "toploader" in warn
    assert "PS_" in warn
    assert "penny_sleeve" in warn

    # Matching prefix produces no warning
    folder_ok = tmp_path / "Toploaders - Clean"
    folder_ok.mkdir(parents=True, exist_ok=True)
    (folder_ok / "TL_0001_F.png").write_bytes(b"x")
    (folder_ok / "TL_0001_B.png").write_bytes(b"x")
    units_ok, _ = bp.pair_scan_folder_inputs(folder_ok)
    assert bp.detect_folder_prefix_holder_mismatch(folder_ok.name, units_ok) is None


# ==============================================================================
# 6. POST-COMMIT BATCH ARCHIVAL (v1, v2, HTTP ENDPOINT, COLLISIONS & ORPHANS)
# ==============================================================================
def _seed_uncommitted_batch(cfg, raw_folder_name: str, with_orphan: bool = False):
    """Creates both an `Incoming_Scans/<raw_folder_name>` folder (with spaces/punctuation)
    and its sanitized processed `BATCHES_DIR/<sanitized>` staging folder + `_Raw_Originals/`.
    """
    src_dir = cfg.INPUT_PATH / raw_folder_name
    src_dir.mkdir(parents=True, exist_ok=True)
    img, _ = _make_card_on_white_bed(w=240, h=336, margin_x=20, margin_y=28)
    img.save(src_dir / "PS_0001_F.png", format="PNG", compress_level=1)
    img.save(src_dir / "PS_0001_B.png", format="PNG", compress_level=1)
    if with_orphan:
        img.save(src_dir / "PS_0003_F.png", format="PNG", compress_level=1)

    san_name = cfg.sanitize_filename_part(raw_folder_name)
    batch_dir = cfg.BATCHES_DIR / san_name
    batch_dir.mkdir(parents=True, exist_ok=True)
    raw_orig_dir = batch_dir / "_Raw_Originals"
    raw_orig_dir.mkdir(parents=True, exist_ok=True)

    f_fn = "[2026_Topps_Chrome]_[Base]_[#1]_[Test_Player]_[1000001]_F.png"
    b_fn = "[2026_Topps_Chrome]_[Base]_[#1]_[Test_Player]_[1000001]_B.png"
    c_fn = "[2026_Topps_Chrome]_[Base]_[#1]_[Test_Player]_[1000001]_C.jpg"
    img.save(batch_dir / f_fn, format="PNG", compress_level=1)
    img.save(batch_dir / b_fn, format="PNG", compress_level=1)
    img.save(batch_dir / c_fn, format="JPEG", quality=90)
    # Untouched raw originals in batch staging folder
    img.save(raw_orig_dir / f_fn, format="PNG", compress_level=1)
    img.save(raw_orig_dir / b_fn, format="PNG", compress_level=1)

    manifest_df = pd.DataFrame([
        {
            "Scan_Order": "1",
            "SKU": "1000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": "2026 Topps Chrome",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Test Player",
            "Team": "Yankees",
            "Print_Run": "",
            "Attributes": "",
            "Copy_Number": "1",
            "Front_File": f_fn,
            "Back_File": b_fn,
            "Corners_File": c_fn,
            "Source_Batch": raw_folder_name,
            "Source_PDF": "PS_0001_F.png+PS_0001_B.png",
        }
    ])
    manifest_df.to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    (batch_dir / ".processed_pdfs.json").write_text(
        json.dumps({"ps_0001_f.png+ps_0001_b.png": "1000001"}), encoding="utf-8"
    )
    (batch_dir / "batch_ingest_report.json").write_text(
        json.dumps({"batch_name": raw_folder_name, "source_folder": str(src_dir)}), encoding="utf-8"
    )
    return src_dir, batch_dir, san_name


def test_commit_v2_archives_sanitized_batch_and_preserves_raw_originals(isolated_env):
    cfg = isolated_env["cfg"]
    db = isolated_env["db"]

    import launch_tabulas_hub as hub
    importlib.reload(hub)

    raw_name = "Toploaders - 2026 Chrome Batch"
    src_dir, batch_dir, san_name = _seed_uncommitted_batch(cfg, raw_name)

    # Pre-create a colliding archive folder to verify collision-safe timestamped naming
    (cfg.PROCESSED_ARCHIVE_DIR / san_name).mkdir(parents=True, exist_ok=True)
    (cfg.ARCHIVE_SCAN_PATH / raw_name).mkdir(parents=True, exist_ok=True)

    before_batches = [b["batchName"] for b in hub._discover_uncommitted_batches()]
    assert san_name in before_batches

    res = db.commit_batch_to_inventory_v2(
        batch_dir,
        move_images_and_archive=True,
        recalculate_sales_strategy=False,
    )
    assert res["success"] is True
    assert res["committed_cards"] == 1
    assert res["archived"] is True
    assert res["archived_batch"] is True
    assert res["archived_scans"] is True
    assert res["archive_warning"] == ""
    assert not batch_dir.exists()
    assert not src_dir.exists()

    # Collision-safe timestamped destinations exist in TABULAS_ARCHIVE_DIR
    archived_batch_path = Path(res["archive_paths"]["batch"])
    assert archived_batch_path.is_dir()
    assert archived_batch_path.name.startswith(f"{san_name}_")
    assert len(res["archive_paths"]["scans"]) == 1
    archived_scan_path = Path(res["archive_paths"]["scans"][0])
    assert archived_scan_path.is_dir()
    assert archived_scan_path.name.startswith(f"{raw_name}_")

    # Immediately disappears from _discover_uncommitted_batches
    after_batches = [b["batchName"] for b in hub._discover_uncommitted_batches()]
    assert san_name not in after_batches

    # _Raw_Originals preserved in TABULAS_ARCHIVE_DIR/_Raw_Originals/ (not in _My_Collection/)
    import Core.image_deskew as ideskew
    set_inv_dir = cfg.REVIEWED_CARDS_DIR / cfg.sanitize_filename_part("2026 Topps Chrome")
    inv_raw_dir = set_inv_dir / "_Raw_Originals"
    assert not inv_raw_dir.exists()
    f_fn = "[2026_Topps_Chrome]_[Base]_[#1]_[Test_Player]_[1000001]_F.png"
    b_fn = "[2026_Topps_Chrome]_[Base]_[#1]_[Test_Player]_[1000001]_B.png"
    assert ideskew.get_raw_original_path(set_inv_dir / f_fn).is_file()
    assert ideskew.get_raw_original_path(set_inv_dir / b_fn).is_file()


def test_commit_v1_archives_cleanly_and_orphan_guard_warns(isolated_env):
    cfg = isolated_env["cfg"]
    db = isolated_env["db"]

    # 1. Clean v1 commit
    src_dir, batch_dir, _ = _seed_uncommitted_batch(cfg, "Legacy V1 - Mixed Batch")
    res_v1 = db.commit_batch_to_inventory(
        batch_dir,
        move_images_and_archive=True,
        recalculate_sales_strategy=False,
    )
    assert res_v1["committed_cards"] == 1
    assert res_v1["archived"] is True
    assert res_v1["archived_batch"] is True
    assert res_v1["archived_scans"] is True
    assert res_v1["archive_warning"] == ""
    assert not batch_dir.exists()
    assert not src_dir.exists()
    assert Path(res_v1["archive_paths"]["batch"]).is_dir()

    # 2. Batch whose Incoming_Scans folder still has an unresolved orphan scan
    src_orph, batch_orph, _ = _seed_uncommitted_batch(cfg, "Orphan Guard Batch", with_orphan=True)
    res_orph = db.commit_batch_to_inventory_v2(
        batch_orph,
        move_images_and_archive=True,
        recalculate_sales_strategy=False,
    )
    assert res_orph["success"] is True
    assert res_orph["archived_batch"] is True
    assert res_orph["archived_scans"] is False
    assert res_orph["archived"] is False
    assert "orphan" in res_orph["archive_warning"].lower()
    assert not batch_orph.exists()
    assert src_orph.exists()  # Source folder preserved because orphan scan remains!


def test_http_commit_endpoint_sync_archives_and_returns_status(isolated_env):
    cfg = isolated_env["cfg"]

    import launch_tabulas_hub as hub
    importlib.reload(hub)

    src_dir, batch_dir, san_name = _seed_uncommitted_batch(cfg, "HTTP Sync - Commit Test")

    # Invoke HubAPIHandler.do_POST directly with an in-memory mock socket/stream
    body_bytes = json.dumps({
        "batchNames": [san_name],
        "moveImages": True,
        "sync": True,
    }).encode("utf-8")

    responses: list[tuple[int, dict]] = []
    handler_cls = hub._TabulasPythonApiAndReactHandler
    handler = handler_cls.__new__(handler_cls)
    handler.path = "/api/batches/commit"
    handler.headers = {"Content-Length": str(len(body_bytes))}
    handler.rfile = io.BytesIO(body_bytes)
    handler._send_json = lambda data, status=200: responses.append((status, data))

    handler.do_POST()
    assert len(responses) == 1
    status_code, resp_data = responses[0]
    assert status_code == 200
    assert resp_data["success"] is True
    assert resp_data["asyncJob"] is False
    assert resp_data["committed_cards"] == 1
    assert resp_data["archived"] is True
    assert resp_data["archive_warning"] == ""
    assert san_name in resp_data["archive_paths"]
    assert not batch_dir.exists()
    assert not src_dir.exists()
    assert all(b["batchName"] != san_name for b in resp_data["batches"])
