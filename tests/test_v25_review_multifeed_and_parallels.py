from __future__ import annotations

import atexit
import csv
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import urllib.error
import urllib.request

_BOOT_ISOLATION_ROOT = Path(tempfile.mkdtemp(prefix="tabulas_v25_boot_"))
atexit.register(shutil.rmtree, _BOOT_ISOLATION_ROOT, True)
os.environ["CARDS_BASE_DIR"] = str(_BOOT_ISOLATION_ROOT / "base")
os.environ["TABULAS_SET_LIBRARY_DIR"] = str(_BOOT_ISOLATION_ROOT / "sl")
os.environ["TABULAS_ARCHIVE_DIR"] = str(_BOOT_ISOLATION_ROOT / "arc")

import cv2
import numpy as np
import pandas as pd
from PIL import Image
import pytest


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "card_hub_base"
    sl_dir = tmp_path / "set_library"
    arc_dir = tmp_path / "archive"

    data_dir = base_dir / "Data"
    cache_sys = base_dir / "Cache" / "System"
    batches_dir = sl_dir / "Unprocessed_Cards" / "Batches"
    incoming_dir = sl_dir / "Unprocessed_Cards" / "Incoming_Scans"
    ref_dir = sl_dir / "Reference_Library"
    rev_dir = sl_dir / "_My_Collection"

    for d in (data_dir, cache_sys, batches_dir, incoming_dir, ref_dir, rev_dir, arc_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(sl_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))

    import Core.config as cfg
    import Core.database as db
    import Core.vision_grader as vg

    chk_path = data_dir / "Master_Checklist.csv"
    inv_path = data_dir / "Inventory.csv"
    monkeypatch.setattr(cfg, "BASE_DIR", base_dir, raising=False)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", sl_dir, raising=False)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", arc_dir, raising=False)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys, raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(cfg, "INPUT_PATH", incoming_dir, raising=False)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", rev_dir, raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_path, raising=False)

    monkeypatch.setattr(db, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_path, raising=False)
    monkeypatch.setattr(db, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(db, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", rev_dir, raising=False)

    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", rev_dir, raising=False)
    monkeypatch.setattr(vg, "CHECKLIST_PATH", chk_path, raising=False)

    return {
        "base_dir": base_dir,
        "sl_dir": sl_dir,
        "arc_dir": arc_dir,
        "data_dir": data_dir,
        "cache_sys": cache_sys,
        "batches_dir": batches_dir,
        "incoming_dir": incoming_dir,
        "ref_dir": ref_dir,
        "rev_dir": rev_dir,
        "chk_path": chk_path,
        "inv_path": inv_path,
    }


def _make_card_rgb(border_rgb: tuple[int, int, int] = (244, 244, 244), seed: int = 101, size_hw: tuple[int, int] = (560, 400)) -> np.ndarray:
    """Builds a realistic 3.5x2.5 (`1.40` aspect) card with asymmetric artwork so 0/90/180/270 are distinct."""
    h, w = size_hw
    rng = np.random.default_rng(seed)
    card = np.full((h, w, 3), border_rgb, dtype=np.uint8)

    by = int(round(h * 0.055))
    bx = int(round(w * 0.055))
    # Asymmetric vertical gradient + player silhouette + team banner in bottom-left
    yy = np.linspace(0.0, 1.0, h - 2 * by, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, w - 2 * bx, dtype=np.float32)[None, :]
    art = np.zeros((h - 2 * by, w - 2 * bx, 3), dtype=np.float32)
    art[:, :, 0] = 45.0 + 160.0 * yy + 30.0 * xx
    art[:, :, 1] = 180.0 - 110.0 * yy + 45.0 * xx
    art[:, :, 2] = 75.0 + 95.0 * (1.0 - xx)
    noise = rng.normal(0.0, 8.0, size=art.shape).astype(np.float32)
    card[by : h - by, bx : w - bx] = np.clip(art + noise, 0, 255).astype(np.uint8)

    # Distinct top-right jersey circle + bottom-left dark nameplate bar so 0 vs 180 is unmistakable
    cv2.circle(card, (int(w * 0.68), int(h * 0.30)), int(w * 0.12), (235, 210, 55), -1)
    cv2.rectangle(card, (int(w * 0.18), int(h * 0.64)), (int(w * 0.76), int(h * 0.75)), (25, 30, 65), -1)
    return card


def _wrap_card_in_pvc_toploader(card_rgb: np.ndarray, inset_frac: float = 0.130) -> np.ndarray:
    """
    Wraps a `3.5"x2.5"` physical card inside a `TL_*` scan where `5.0%–11.8%` is blue-tinted PVC
    plastic (`BGR=(225,195,185)` -> `RGB=(185,195,225)`, OpenCV `H~112`).
    """
    ch, cw = card_rgb.shape[:2]
    out_w = int(round(cw / (1.0 - 2.0 * inset_frac)))
    out_h = int(round(ch / (1.0 - 2.0 * inset_frac)))
    canvas = np.full((out_h, out_w, 3), (238, 240, 244), dtype=np.uint8)

    # 5.0%..11.8%+ blue-tinted rigid PVC plastic (RGB=(185, 195, 225) == BGR=(225, 195, 185))
    py0, py1 = int(round(out_h * 0.045)), int(round(out_h * 0.955))
    px0, px1 = int(round(out_w * 0.045)), int(round(out_w * 0.955))
    canvas[py0:py1, px0:px1] = np.array([185, 195, 225], dtype=np.uint8)

    x1 = (out_w - cw) // 2
    y1 = (out_h - ch) // 2
    canvas[y1 : y1 + ch, x1 : x1 + cw] = card_rgb
    return canvas


def test_clean_parallel_candidates_moves_all_telemetry_to_signals():
    from Core.parallel_inference import format_clean_top3_candidates, sanitize_parallel_candidates

    valid_subsets = ["Base", "Pink Holo Foil", "Gold", "Green Foil"]
    dirty_raw = (
        "Pink Holo Foil(0.812 [1v1:0.84|Foil:0.79|Grp:0.65(n=12)]) | "
        "Base(0.795 [FS=0.72|T=0.80|P=0.68]) | "
        "BelowConf(Orange:0.51) | "
        "Rej:ParLowConf(Gold:0.49),InsertPriorGate(Aqua)"
    )

    clean_subs, moved_diag = sanitize_parallel_candidates(dirty_raw, valid_subsets=valid_subsets, set_name="2026 Topps Baseball")
    assert clean_subs == ["Pink Holo Foil", "Base"]
    assert all(sub in valid_subsets for sub in clean_subs)
    assert any("Grp:0.65" in d for d in moved_diag)
    assert any("FS=0.72" in d for d in moved_diag)
    assert any("BelowConf" in d for d in moved_diag)
    assert any("Rej:" in d for d in moved_diag)

    top3 = format_clean_top3_candidates(
        [("Pink Holo Foil", 0.812), ("Grp:0.65", 0.65), ("Rej:Gold", 0.49), ("Base", 0.795)],
        valid_subsets=valid_subsets,
        set_name="2026 Topps Baseball",
    )
    assert top3 == "Pink Holo Foil(0.812) | Base(0.795)"
    for forbidden in ("Grp:", "Rej:", "BelowConf", "[FS="):
        assert forbidden not in top3


def test_toploader_inner_locator_and_base_delta_gate_locks_white_base_and_blocks_contagion(tmp_path, monkeypatch):
    env = _isolate_env(tmp_path, monkeypatch)
    import Core.config as cfg
    import Core.database as db
    from Core.parallel_inference import evaluate_base_delta_gate, locate_inner_card_in_toploader
    import Core.vision_grader as vg

    set_name = "2026 Topps Baseball"
    set_dir = env["ref_dir"] / "2026_Topps_Baseball"
    set_dir.mkdir(parents=True, exist_ok=True)

    base_486 = _make_card_rgb((245, 245, 245), seed=486)
    back_486 = _make_card_rgb((242, 242, 242), seed=1486)
    pink_peer = _make_card_rgb((238, 75, 160), seed=100)

    base_f_path = set_dir / "2026_Topps_Baseball_Base_#486_Colorado_Rockies_F.jpg"
    base_b_path = set_dir / "2026_Topps_Baseball_Base_#486_Colorado_Rockies_B.jpg"
    pink_peer_path = set_dir / "2026_Topps_Baseball_[Pink_Holo_Foil]_#100_Peer_Player_F.jpg"
    Image.fromarray(base_486).save(base_f_path, quality=95)
    Image.fromarray(back_486).save(base_b_path, quality=95)
    Image.fromarray(pink_peer).save(pink_peer_path, quality=95)

    tl_scan_486 = _wrap_card_in_pvc_toploader(base_486, inset_frac=0.13)
    loc = locate_inner_card_in_toploader(tl_scan_486, holder_type="toploader", source_hint="TL_Batch/TL_001_F.jpg")
    assert loc["is_toploader"] is True
    assert 1.36 <= loc["aspect_ratio"] <= 1.44
    assert all(0.105 <= f <= 0.160 for f in loc["insets_frac"])

    bd_base = evaluate_base_delta_gate(
        tl_scan_486,
        base_486,
        holder_type="toploader",
        source_hint="TL_Batch/TL_001_F.jpg",
    )
    assert bd_base["lock_base"] is True
    assert bd_base["delta_med_chroma"] < 9.0
    assert bd_base["delta_p85_chroma"] < 13.5
    assert bd_base["delta_v_std"] < 15.0
    assert bd_base["has_localized_patch_jump"] is False

    # Genuine Pink Holo Foil card in a toploader MUST NOT hard-lock Base
    pink_486 = _make_card_rgb((238, 70, 155), seed=486)
    tl_pink_486 = _wrap_card_in_pvc_toploader(pink_486, inset_frac=0.13)
    bd_pink = evaluate_base_delta_gate(tl_pink_486, base_486, holder_type="toploader", source_hint="TL_Batch/TL_002_F.jpg")
    assert bd_pink["lock_base"] is False
    assert bd_pink["delta_med_chroma"] >= 9.0

    # Localized foil stamp / auto patch jump on white-bordered card MUST NOT hard-lock Base
    stamped_486 = base_486.copy()
    cv2.rectangle(stamped_486, (90, 120), (165, 195), (20, 45, 220), -1)
    bd_patch = evaluate_base_delta_gate(_wrap_card_in_pvc_toploader(stamped_486), base_486, holder_type="toploader")
    assert bd_patch["has_localized_patch_jump"] is True
    assert bd_patch["lock_base"] is False

    # End-to-end pipeline check: even with 8 confirmed Pink Holo Foil cards in batch_visual_memory & reviewed_parallels,
    # `#486 Colorado Rockies` in `TL_*` with `parallel_heavy_mode=False` stays `Base` with clean candidates!
    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "486", "Player": "Colorado Rockies", "Team": "Colorado Rockies", "Print Run": "", "Attributes": "TC"},
        {"Set": set_name, "Subset": "Pink Holo Foil", "Card Number": "486", "Player": "Colorado Rockies", "Team": "Colorado Rockies", "Print Run": "", "Attributes": "TC"},
        {"Set": set_name, "Subset": "Base", "Card Number": "100", "Player": "Peer Player", "Team": "Colorado Rockies", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink Holo Foil", "Card Number": "100", "Player": "Peer Player", "Team": "Colorado Rockies", "Print Run": "", "Attributes": ""},
    ]
    pd.DataFrame(chk_rows).to_csv(env["chk_path"], index=False, encoding="utf-8-sig")
    root_df, parallels_map, ordinary_roots, print_run_map = db.load_master_checklist(env["chk_path"], force_reload=True)

    s_key = cfg.canonical_set_key(set_name)
    tmpl_cat = {
        s_key: {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": {"486": [{"front_path": str(base_f_path), "back_path": str(base_b_path)}]}},
            "Pink Holo Foil": {"front_vecs": [], "back_vecs": [], "cards": {"100": [{"front_path": str(pink_peer_path), "back_path": ""}]}},
        }
    }
    rev_pars = {s_key: {"Pink Holo Foil": [{"front_path": str(pink_peer_path), "back_path": ""}] * 6}}
    batch_mem = {
        (s_key, cfg.canonical_subset_key("Pink Holo Foil", set_name), str(i)): {
            "set_name": set_name,
            "subset": "Pink Holo Foil",
            "confirmed_count": 2,
        }
        for i in range(1, 7)
    }

    tl_pil = Image.fromarray(tl_scan_486)
    back_pil = Image.fromarray(back_486)
    ocr_bundle = {
        "full_lines": ["486", "COLORADO ROCKIES", "TEAM CARD", "SERIES TWO", "BASEBALL"],
        "header_norm": ["486", "COLORADO ROCKIES"],
        "header_inv": [],
        "corner_zoom": ["486"],
        "ricoh_0deg": [],
    }
    res = vg.identify_and_verify_card_pipeline(
        front_img=tl_pil,
        back_oriented=back_pil,
        front_box=(0, 0, tl_pil.width, tl_pil.height),
        back_box=(0, 0, back_pil.width, back_pil.height),
        ocr_bundle=ocr_bundle,
        active_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots=ordinary_roots,
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels=rev_pars,
        parallel_heavy_mode=False,
        batch_visual_memory=batch_mem,
        print_run_map=print_run_map,
        holder_type="toploader",
        source_hint="TL_Rockies/TL_486_F.jpg",
    )
    assert res["Subset"] == "Base", f"Batch contagion leaked Pink Holo Foil onto Base #486: {res}"
    for bad_tok in ("Grp:", "Rej:", "BelowConf", "[FS="):
        assert bad_tok not in res["Top_3_Template_Candidates"]
        assert bad_tok not in res["Parallel_Candidates"]


def test_unverified_parallel_requires_review_and_expanded_variation_list(tmp_path, monkeypatch):
    env = _isolate_env(tmp_path, monkeypatch)
    import Core.config as cfg
    import Core.database as db
    import Core.vision_grader as vg

    for var_name in (
        "Golden Mirror",
        "Dugout Peeks",
        "Super Box Companion",
        "Companion Cards",
        "Funko",
        "Oversized",
        "Baseball Stars Autographs",
        "Major League Material Relic",
    ):
        assert vg._is_mandatory_visual_confirm_variation(var_name) is True, f"Missing mandatory variation: {var_name}"
    assert vg._is_mandatory_visual_confirm_variation("Base") is False

    # Card assigned a non-Base parallel via border color/ZeroShot heuristics (NO exact parallel ref on disk for #55, NO serial stamp)
    # MUST set `Needs_Review = True` with `parallel_verify_required`!
    set_name = "2026 Topps Baseball"
    set_dir = env["ref_dir"] / "2026_Topps_Baseball"
    set_dir.mkdir(parents=True, exist_ok=True)

    base_55 = _make_card_rgb((244, 244, 244), seed=55)
    pink_55_scan = _make_card_rgb((240, 65, 155), seed=55)
    peer_12_base = _make_card_rgb((244, 244, 244), seed=12)
    peer_12_pink = _make_card_rgb((240, 65, 155), seed=12)
    back_55 = _make_card_rgb((240, 240, 240), seed=155)

    p_b55 = set_dir / "2026_Topps_Baseball_Base_#55_Bryce_Harper_F.jpg"
    p_bk55 = set_dir / "2026_Topps_Baseball_Base_#55_Bryce_Harper_B.jpg"
    p_b12 = set_dir / "2026_Topps_Baseball_Base_#12_Aaron_Judge_F.jpg"
    p_p12 = set_dir / "2026_Topps_Baseball_[Pink_Foil]_#12_Aaron_Judge_F.jpg"
    Image.fromarray(base_55).save(p_b55, quality=95)
    Image.fromarray(back_55).save(p_bk55, quality=95)
    Image.fromarray(peer_12_base).save(p_b12, quality=95)
    Image.fromarray(peer_12_pink).save(p_p12, quality=95)

    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "55", "Player": "Bryce Harper", "Team": "Philadelphia Phillies", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink Foil", "Card Number": "55", "Player": "Bryce Harper", "Team": "Philadelphia Phillies", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Base", "Card Number": "12", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink Foil", "Card Number": "12", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": ""},
    ]
    pd.DataFrame(chk_rows).to_csv(env["chk_path"], index=False, encoding="utf-8-sig")
    root_df, parallels_map, ordinary_roots, print_run_map = db.load_master_checklist(env["chk_path"], force_reload=True)
    s_key = cfg.canonical_set_key(set_name)
    tmpl_cat = {
        s_key: {
            "Base": {
                "front_vecs": [],
                "back_vecs": [],
                "cards": {
                    "55": [{"front_path": str(p_b55), "back_path": str(p_bk55)}],
                    "12": [{"front_path": str(p_b12), "back_path": ""}],
                },
            },
            "Pink Foil": {
                "front_vecs": [],
                "back_vecs": [],
                "cards": {
                    "12": [{"front_path": str(p_p12), "back_path": ""}],
                },
            },
        }
    }

    res_heur = vg.identify_and_verify_card_pipeline(
        front_img=Image.fromarray(pink_55_scan),
        back_oriented=Image.fromarray(back_55),
        front_box=(0, 0, pink_55_scan.shape[1], pink_55_scan.shape[0]),
        back_box=(0, 0, back_55.shape[1], back_55.shape[0]),
        ocr_bundle={
            "full_lines": ["55", "BRYCE HARPER", "PHILADELPHIA PHILLIES", "SERIES ONE", "BASEBALL"],
            "header_norm": ["55", "BRYCE HARPER"],
            "header_inv": [],
            "corner_zoom": ["55"],
            "ricoh_0deg": [],
        },
        active_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots=ordinary_roots,
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        print_run_map=print_run_map,
    )
    assert res_heur["Subset"] == "Pink Foil"
    assert res_heur["Needs_Review"] is True
    assert "parallel_verify_required" in res_heur["Review_Reason"]


def test_top_center_cnum_roi_dark_banner_and_hyphenated_guard(tmp_path, monkeypatch):
    env = _isolate_env(tmp_path, monkeypatch)
    import Core.database as db
    import Core.vision_grader as vg

    # Create synthetic card back with dark purple Flagship Collection top-center banner (`x=36%-64%, y=2%-18%`)
    back_arr = np.full((700, 500, 3), (242, 242, 242), dtype=np.uint8)
    # Dark purple banner at top-center
    cv2.rectangle(back_arr, (int(500 * 0.34), int(700 * 0.03)), (int(500 * 0.66), int(700 * 0.16)), (38, 16, 58), -1)
    cv2.putText(back_arr, "47", (222, 78), cv2.FONT_HERSHEY_SIMPLEX, 1.35, (245, 245, 250), 3, cv2.LINE_AA)

    captured_shapes: list[tuple[int, int]] = []

    def _mock_ocr_lines(arr_in):
        captured_shapes.append((int(arr_in.shape[0]), int(arr_in.shape[1])))
        # Dark text on bright background after inverted-polarity CLAHE has bright background (`mean > 150`)
        if float(np.mean(arr_in)) > 140.0:
            return ["47"]
        return []

    monkeypatch.setattr(vg, "_run_rapidocr_lines", _mock_ocr_lines)
    tc_lines, tc_digits = vg._extract_top_center_cnum_roi_lines(Image.fromarray(back_arr))
    # Original ROI width = 28% of 500 = 140 -> 2x upscaled + 20px border >= 280px wide!
    assert any(w >= 280 for _, w in captured_shapes)
    assert "47" in tc_digits
    assert "47" in tc_lines

    # Verify promotion into card_number candidates when NO hyphenated card number exists
    chk_rows = [
        {"Set": "2025 Topps Flagship Collection", "Subset": "Flagship Collection", "Card Number": "47", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Flagship Collection", "Subset": "Flagship Collection", "Card Number": "112", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
        {"Set": "2026 Topps Baseball", "Subset": "1991 Topps Baseball", "Card Number": "T91-17", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
    ]
    pd.DataFrame(chk_rows).to_csv(env["chk_path"], index=False, encoding="utf-8-sig")
    root_df, _, _, _ = db.load_master_checklist(env["chk_path"], force_reload=True)

    bundle_flagship = {
        "full_lines": ["SHOHEI OHTANI", "LOS ANGELES DODGERS", "112 RBI", "BASEBALL"],
        "header_norm": ["SHOHEI OHTANI"],
        "header_inv": [],
        "corner_zoom": [],
        "top_center_cnum_lines": ["47"],
        "top_center_cnum_digits": ["47"],
        "ricoh_0deg": [],
    }
    row_hit, sc_hit, _ = vg.match_card_identity(bundle_flagship, root_df)
    assert row_hit is not None
    assert str(row_hit["Card Number"]) == "47"
    assert sc_hit >= 150

    # When a hyphenated insert card number (`T91-17`) IS present, standalone digits are NOT promoted over it
    cands_h: set[str] = set()
    badges_h: set[str] = set()
    promoted_when_hyph = vg._promote_top_center_standalone_cnums(
        {"top_center_cnum_lines": ["17"], "top_center_cnum_digits": ["17"]},
        ["T91-17", "SHOHEI OHTANI"],
        [],
        cands_h,
        series_badge_cnums=badges_h,
    )
    assert promoted_when_hyph == []
    assert "17" not in badges_h


def test_inner_artwork_orientation_0_90_180_270_and_back_winning_pass(tmp_path, monkeypatch):
    env = _isolate_env(tmp_path, monkeypatch)
    import Core.vision_grader as vg

    ref_card = _make_card_rgb((244, 244, 244), seed=303)
    ref_path = env["ref_dir"] / "ref_303_F.jpg"
    Image.fromarray(ref_card).save(ref_path, quality=95)

    # Heavy dark patterned parallel border (0%-21%) + thick PVC wrapper depresses full-card similarity < 0.76,
    # while inner 22%-78% artwork matches cleanly!
    scan_card_upright = ref_card.copy()
    bh, bw = int(scan_card_upright.shape[0] * 0.21), int(scan_card_upright.shape[1] * 0.21)
    mask_outer = np.ones(scan_card_upright.shape[:2], dtype=bool)
    mask_outer[bh:-bh, bw:-bw] = False
    yy_g, xx_g = np.indices(scan_card_upright.shape[:2])
    checker = (((yy_g // 4) + (xx_g // 4)) % 2) * 240
    foil_pattern = np.stack([10 + checker, 245 - checker, 40 + (checker // 2)], axis=-1).astype(np.uint8)
    scan_card_upright[mask_outer] = foil_pattern[mask_outer]
    tl_upright = _wrap_card_in_pvc_toploader(scan_card_upright, inset_frac=0.155)
    # Add outer holder reflection streak outside the inner physical card
    tl_upright[: int(tl_upright.shape[0] * 0.14), :] = 252
    tl_upright[:, : int(tl_upright.shape[1] * 0.14)] = 25
    tl_upright_pil = Image.fromarray(tl_upright)

    # Verify full-card similarity on 0° vs ref_card is indeed < 0.76
    full_sim_upright = vg._compute_single_side_whole_image_similarity(tl_upright, ref_card)
    assert full_sim_upright < 0.76

    # Rotate upright scan away by 180°, 270° (requiring 90° CW fix), and 90° (requiring 270° CW fix)
    for applied_misrot_cw, expected_fix_cw in ((180, 180), (270, 90), (90, 270), (0, 0)):
        misrotated_pil = vg.rotate_image_cw(tl_upright_pil, applied_misrot_cw)
        res_art = vg.align_front_orientation_by_inner_artwork(
            misrotated_pil,
            ref_path,
            holder_type="toploader",
            min_margin_over_0=0.05,
        )
        assert res_art["best_cw"] == expected_fix_cw, (
            f"Expected {expected_fix_cw}° CW fix for misrot={applied_misrot_cw}°, got {res_art}"
        )
        if expected_fix_cw != 0:
            assert res_art["should_rotate"] is True
            assert res_art["margin_over_0"] >= 0.05

    # Verify `_B` rotates upright whenever Back OCR's winning pass came from 90°, 180°, or 270°
    upright_back = Image.fromarray(_make_card_rgb((240, 240, 240), seed=909, size_hw=(560, 400)))

    def _mock_detailed(arr_np, use_cls=False):
        # Upright portrait (h > w) has top-half green > bottom-half green in `_make_card_rgb`
        h_a, w_a = arr_np.shape[:2]
        if h_a > w_a and float(np.mean(arr_np[: h_a // 2, :, 1])) > float(np.mean(arr_np[h_a // 2 :, :, 1])) + 20.0:
            return [
                {"text": "303 CORBIN CARROLL", "conf": 0.96, "bw": 180.0, "bh": 22.0, "cy": 0.12},
                {"text": "ARIZONA DIAMONDBACKS", "conf": 0.95, "bw": 190.0, "bh": 20.0, "cy": 0.22},
                {"text": "MAJOR LEAGUE BATTING RECORD", "conf": 0.94, "bw": 210.0, "bh": 18.0, "cy": 0.40},
                {"text": "TOPPS LICENSED BASEBALL", "conf": 0.95, "bw": 200.0, "bh": 16.0, "cy": 0.88},
            ]
        return [{"text": "X", "conf": 0.30, "bw": 12.0, "bh": 40.0, "cy": 0.50}]

    monkeypatch.setattr(vg, "_run_rapidocr_detailed", _mock_detailed)
    monkeypatch.setattr(vg, "_run_rapidocr_lines", lambda _a: [])

    for misrot_b, expected_b_cw in ((270, 90), (180, 180), (90, 270)):
        misrot_back_raw = vg.rotate_image_cw(upright_back, misrot_b)
        b_up_im, b_win_cw, _, b_bundle = vg.orient_scan_back_upright(misrot_back_raw)
        assert b_win_cw == expected_b_cw
        assert b_bundle["back_winning_pass_cw"] == expected_b_cw
        assert b_up_im.height > b_up_im.width


def test_explicit_print_run_clear_and_manual_override_persist_across_flush_and_stage2(tmp_path, monkeypatch):
    env = _isolate_env(tmp_path, monkeypatch)
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.global_scan_queue as gsq
    import Core.review_api_helpers as rah

    set_name = "2026 Topps Baseball"
    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "25", "Player": "Bobby Witt Jr.", "Team": "Kansas City Royals", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Gold", "Card Number": "25", "Player": "Bobby Witt Jr.", "Team": "Kansas City Royals", "Print Run": "2026", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink Holo Foil", "Card Number": "25", "Player": "Bobby Witt Jr.", "Team": "Kansas City Royals", "Print Run": "", "Attributes": ""},
    ]
    pd.DataFrame(chk_rows).to_csv(env["chk_path"], index=False, encoding="utf-8-sig")

    b_name = "Test_PR_Clear_Batch"
    b_dir = env["batches_dir"] / b_name
    b_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = env["incoming_dir"] / b_name
    raw_dir.mkdir(parents=True, exist_ok=True)

    f_raw_p = raw_dir / "scan_001_F.jpg"
    b_raw_p = raw_dir / "scan_001_B.jpg"
    Image.fromarray(_make_card_rgb((242, 242, 242), seed=25)).save(f_raw_p, quality=92)
    Image.fromarray(_make_card_rgb((240, 240, 240), seed=125)).save(b_raw_p, quality=92)

    sku = "0005001"
    man_row = {col: "" for col in cfg.BATCH_MANIFEST_COLUMNS}
    man_row.update({
        "Scan_Order": "1",
        "SKU": sku,
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Needs_Review": "True",
        "Set": set_name,
        "Subset_Parallel": "Gold",
        "Card_Number": "#25",
        "Player": "Bobby Witt Jr.",
        "Team": "Kansas City Royals",
        "Print_Run": "2026",
        "Front_File": "2026_Topps_Baseball_[Gold]_#25_Bobby_Witt_Jr_[0005001]_F.jpg",
        "Back_File": "2026_Topps_Baseball_[Gold]_#25_Bobby_Witt_Jr_[0005001]_B.jpg",
        "Source_Batch": b_name,
        "Source_PDF": "scan_001_F.jpg",
    })
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    pd.DataFrame([man_row], columns=cfg.BATCH_MANIFEST_COLUMNS).to_csv(man_p, index=False, encoding="utf-8-sig")

    im_meta = {
        sku: {
            "sku": sku,
            "batch_name": b_name,
            "fast_id_only": True,
            "raw_front_path": f_raw_p.as_posix(),
            "raw_back_path": b_raw_p.as_posix(),
            "front_rotation_cw": 0,
            "back_rotation_cw": 0,
        }
    }
    rah.save_batch_items_metadata(b_dir, im_meta)

    # Seed SQLite queue with original `Gold` + `Print_Run = "2026"` so flush_batch_outputs_from_queue tests real DB merge!
    db_p = env["cache_sys"] / "global_scan_queue.sqlite3"
    gsq.init_queue_db(db_p)
    conn = gsq._open_queue_db(db_p, ensure_schema=True)
    try:
        now = 1700000000.0
        conn.execute(
            """
            INSERT INTO scan_batches (
                batch_name, folder_path, out_dir, batting_order, status,
                scope_mode, scope_filters_json, batch_config_json,
                shared_learned_state_json, total_cards, pre_quarantined_count,
                first_sku, last_sku, created_at, updated_at
            ) VALUES (?, ?, ?, 1, 'running', 'all', '[]', '{}', '{}', 1, 0, ?, ?, ?, ?)
            """,
            (b_name, str(raw_dir), str(b_dir), sku, sku, now, now),
        )
        conn.execute(
            """
            INSERT INTO scan_card_items (
                batch_name, batting_order, scan_index, preassigned_sku,
                source_key, unit_json, status, manifest_row_json, item_metadata_json, completed_at
            ) VALUES (?, 1, 0, ?, 'scan_001_F.jpg', '{}', 'done', ?, ?, ?)
            """,
            (b_name, sku, json.dumps(man_row), json.dumps(im_meta[sku]), now),
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Explicit `Print_Run = "# /"` clear EVEN WHILE staying on `Gold` must write `""` and NEVER re-hydrate `"2026"`!
    res_clear_on_gold = rah.update_batch_card(b_dir, b_name, {"SKU": sku, "Subset_Parallel": "Gold", "Print_Run": "# /"})
    assert res_clear_on_gold["ok"] is True
    _, rows_after_1 = rah.read_manifest_csv_rows(man_p)
    assert rows_after_1[0]["Print_Run"] == ""
    assert rows_after_1[0]["Manual_Override"] == "True"

    # 2. Switch to unnumbered `Pink Holo Foil` with `Print_Run = ""` -> never snaps back to `Gold` / `2026`!
    res_switch = rah.update_batch_card(
        b_dir,
        b_name,
        {"SKU": sku, "Subset_Parallel": "Pink Holo Foil", "Print_Run": "", "Needs_Review": "False"},
    )
    assert res_switch["ok"] is True
    _, rows_after_2 = rah.read_manifest_csv_rows(man_p)
    assert rows_after_2[0]["Subset_Parallel"] == "Pink Holo Foil"
    assert rows_after_2[0]["Print_Run"] == ""
    assert rows_after_2[0]["Manual_Override"] == "True"

    # 3. Run `flush_batch_outputs_from_queue` -> user's `Print_Run == ""` & `Pink Holo Foil` & `Manual_Override == "True"` MUST survive!
    gsq.flush_batch_outputs_from_queue(b_name, db_path=db_p, finalize_if_complete=False)
    df_flushed = pd.read_csv(man_p, dtype=str, keep_default_na=False)
    assert df_flushed.iloc[0]["Subset_Parallel"] == "Pink Holo Foil"
    assert df_flushed.iloc[0]["Print_Run"] == ""
    assert df_flushed.iloc[0]["Manual_Override"] == "True"

    # 4. Run `run_stage2_polish_for_sku(..., persist_manifest=True)` -> user edits MUST survive!
    import Core.vision_grader as vg

    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *a, **kw: {
            "Est_Grade": "9.5",
            "Est_PSA": "9",
            "Est_BGS": "9.5",
            "Centering_LR": "51/49",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.0",
        },
    )
    s2_res = bp.run_stage2_polish_for_sku(b_dir, sku, write_corners=False, persist_manifest=True)
    assert s2_res["ok"] is True

    df_post_s2 = pd.read_csv(man_p, dtype=str, keep_default_na=False)
    assert df_post_s2.iloc[0]["Subset_Parallel"] == "Pink Holo Foil"
    assert df_post_s2.iloc[0]["Print_Run"] == ""
    assert df_post_s2.iloc[0]["Manual_Override"] == "True"
    assert df_post_s2.iloc[0]["Est_PSA"] == "9"


def test_multifeed_quarantine_http_endpoints_list_image_restore_and_delete(tmp_path, monkeypatch):
    env = _isolate_env(tmp_path, monkeypatch)
    import Core.config as cfg
    from Core.multifeed_detector import detect_multifeed_pair, quarantine_or_delete_multifeed_files
    import launch_tabulas_hub as hub

    monkeypatch.setattr(hub, "BATCHES_DIR", env["batches_dir"], raising=False)
    monkeypatch.setattr(hub, "INPUT_PATH", env["incoming_dir"], raising=False)
    monkeypatch.setattr(hub, "INVENTORY_FILE", env["inv_path"], raising=False)
    monkeypatch.setattr(hub, "ARCHIVE_DIR", env["arc_dir"], raising=False)

    # 1. Seed uncommitted batch `Batch_Uncommitted` (`Batches/Batch_Uncommitted` exists without `_COMMITTED.lock`)
    uncomm_out = env["batches_dir"] / "Batch_Uncommitted"
    uncomm_out.mkdir(parents=True, exist_ok=True)
    uncomm_src = env["incoming_dir"] / "Batch_Uncommitted"
    uncomm_src.mkdir(parents=True, exist_ok=True)

    f1 = uncomm_src / "scan_010_F.jpg"
    b1 = uncomm_src / "scan_010_B.jpg"
    # Near-square overlap image (`aspect ~ 1.05 < 1.22`) triggers multifeed detector prior to whitelist
    sq_img = np.full((320, 310, 3), 210, dtype=np.uint8)
    Image.fromarray(sq_img).save(f1, quality=90)
    Image.fromarray(sq_img).save(b1, quality=90)

    q1 = quarantine_or_delete_multifeed_files(
        [f1, b1],
        "Batch_Uncommitted",
        quarantine_root=env["batches_dir"] / "_Quarantine_Multifeeds",
        reason="Extreme feed geometry (1.03 < 1.22)",
        signals=["extreme_feed_geometry"],
        confidence=0.94,
        source_key="scan_010_F.jpg",
    )
    assert q1["ok"] is True

    # 2. Seed already-committed batch `Batch_Committed` (recorded in `Inventory.csv`, no `Batches/Batch_Committed` dir)
    inv_df = pd.DataFrame(
        [{"SKU": "0001001", "Set": "2026 Topps Baseball", "Source_Batch": "Batch_Committed"}],
    )
    inv_df.to_csv(env["inv_path"], index=False, encoding="utf-8-sig")

    comm_tmp = tmp_path / "comm_raw"
    comm_tmp.mkdir(parents=True, exist_ok=True)
    f2 = comm_tmp / "scan_020_F.jpg"
    b2 = comm_tmp / "scan_020_B.jpg"
    Image.fromarray(sq_img).save(f2, quality=90)
    Image.fromarray(sq_img).save(b2, quality=90)
    q2 = quarantine_or_delete_multifeed_files(
        [f2, b2],
        "Batch_Committed",
        quarantine_root=env["batches_dir"] / "_Quarantine_Multifeeds",
        reason="Duplicate back structural markers (cmp_code)",
        signals=["duplicate_back_structure"],
        confidence=0.91,
        source_key="scan_020_F.jpg",
    )
    assert q2["ok"] is True

    # 3. Seed a third confirmed double-feed `Batch_ToDelete` to test `/api/multifeeds/delete`
    f3 = comm_tmp / "scan_030_F.jpg"
    b3 = comm_tmp / "scan_030_B.jpg"
    Image.fromarray(sq_img).save(f3, quality=90)
    Image.fromarray(sq_img).save(b3, quality=90)
    q3 = quarantine_or_delete_multifeed_files(
        [f3, b3],
        "Batch_Uncommitted",
        quarantine_root=env["batches_dir"] / "_Quarantine_Multifeeds",
        reason="Confirmed double feed",
        signals=["extreme_feed_geometry"],
        confidence=0.98,
        source_key="scan_030_F.jpg",
    )
    assert q3["ok"] is True

    # Spin up isolated ephemeral HTTP server (`127.0.0.1:0` -> OS-assigned ephemeral port, NEVER port 5000!)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = httpd.server_address[1]
    assert port != 5000
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    base_url = f"http://127.0.0.1:{port}"

    def _get_json(path: str) -> dict:
        with urllib.request.urlopen(f"{base_url}{path}", timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_json(path: str, body: dict) -> dict:
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        listed = _get_json("/api/multifeeds/quarantined")
        assert listed["ok"] is True
        assert len(listed["items"]) == 3
        by_front = {it["front_file"]: it for it in listed["items"]}
        assert set(by_front.keys()) == {"scan_010_F.jpg", "scan_020_F.jpg", "scan_030_F.jpg"}

        it1 = by_front["scan_010_F.jpg"]
        assert it1["batch_name"] == "Batch_Uncommitted"
        assert it1["signals"] == ["extreme_feed_geometry"]
        assert it1["confidence"] == pytest.approx(0.94)
        assert it1["front_url"].startswith("/api/multifeeds/image?")
        assert it1["back_url"].startswith("/api/multifeeds/image?")

        # Image preview serving works and rejects path traversal (`..`) with 403
        with urllib.request.urlopen(f"{base_url}{it1['front_url']}", timeout=10) as img_resp:
            assert img_resp.status == 200
            assert len(img_resp.read()) > 100

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/api/multifeeds/image?batch=..&file=../secret.txt", timeout=10)
        assert exc_info.value.code == 403

        # Restore both uncommitted (`scan_010`) and committed (`scan_020`) items
        it2 = by_front["scan_020_F.jpg"]
        rest_res = _post_json("/api/multifeeds/restore", {"ids": [it1["id"], it2["id"]]})
        assert rest_res["ok"] is True
        assert rest_res["restored_count"] == 2
        assert "Batch_Uncommitted" in rest_res["target_batches"]
        assert "Batch_Committed_Restored" in rest_res["target_batches"]

        # Uncommitted pair moved back & queued as `pending` in SQLite with reserved SKU, and whitelisted against re-quarantine!
        restored_f1 = uncomm_src / "scan_010_F.jpg"
        restored_b1 = uncomm_src / "scan_010_B.jpg"
        assert restored_f1.is_file() and restored_b1.is_file()
        recheck_mf = detect_multifeed_pair(restored_f1, restored_b1)
        assert recheck_mf["is_multifeed"] is False
        assert recheck_mf["reason"] == "user_restored_whitelist"

        import Core.global_scan_queue as gsq

        conn_v = gsq._open_queue_db(gsq.resolve_queue_db_path(), ensure_schema=False)
        try:
            q_items = conn_v.execute(
                "SELECT preassigned_sku, status FROM scan_card_items WHERE batch_name = 'Batch_Uncommitted'"
            ).fetchall()
            assert len(q_items) == 1
            assert q_items[0]["status"] == "pending"
            assert len(str(q_items[0]["preassigned_sku"]).strip()) >= 7
        finally:
            conn_v.close()

        # Committed pair restored into `Incoming_Scans/Batch_Committed_Restored`
        restored_comm_dir = env["incoming_dir"] / "Batch_Committed_Restored"
        assert (restored_comm_dir / "scan_020_F.jpg").is_file()
        assert (restored_comm_dir / "scan_020_B.jpg").is_file()

        # Delete the remaining confirmed double-feed (`scan_030`)
        it3 = by_front["scan_030_F.jpg"]
        del_res = _post_json("/api/multifeeds/delete", {"ids": [it3["id"]]})
        assert del_res == {"ok": True, "deleted_count": 1, "succeeded": 1, "failed": 0, "errors": []}

        listed_after = _get_json("/api/multifeeds/quarantined")
        assert listed_after == {"ok": True, "items": []}
        assert (env["arc_dir"] / "Confirmed_Multifeeds" / "Batch_Uncommitted" / "scan_030_F.jpg").is_file()
    finally:
        httpd.shutdown()
        httpd.server_close()
