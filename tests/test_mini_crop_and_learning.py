from __future__ import annotations

import json
import logging
import os
import pickle
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw


def _make_card_on_light_bed(
    canvas_w: int,
    canvas_h: int,
    card_box: tuple[int, int, int, int],
    pocket_box: tuple[int, int, int, int] | None = None,
    card_rgb: tuple[int, int, int] = (210, 175, 130),
    inner_rgb: tuple[int, int, int] = (45, 80, 145),
    bed_rgb: tuple[int, int, int] = (246, 246, 246),
    pocket_rgb: tuple[int, int, int] = (202, 208, 218),
) -> Image.Image:
    """Creates a synthetic light-bed scan with optional translucent holder pocket & inner artwork."""
    img = Image.new("RGB", (canvas_w, canvas_h), bed_rgb)
    draw = ImageDraw.Draw(img)
    if pocket_box is not None:
        draw.rectangle(pocket_box, fill=pocket_rgb)
    x1, y1, x2, y2 = card_box
    draw.rectangle((x1, y1, x2, y2), fill=card_rgb, outline=(70, 60, 50), width=2)
    cw, ch = x2 - x1, y2 - y1
    ix1, iy1 = x1 + int(cw * 0.10), y1 + int(ch * 0.10)
    ix2, iy2 = x2 - int(cw * 0.10), y2 - int(ch * 0.10)
    draw.rectangle((ix1, iy1, ix2, iy2), fill=inner_rgb, outline=(25, 35, 55), width=2)
    return img


def test_runtime_config_batch_apply_uniform_crop_enabled():
    from Core.config import RUNTIME_CONFIG

    assert RUNTIME_CONFIG.get("batch_apply_uniform_crop") is True


def test_detect_card_size_class_300dpi_standard_never_mini():
    from Core.card_geometry import detect_card_size_class

    # 300-DPI Standard card: 2.5" x 3.5" = 750 x 1050 px (AR = 0.7143)
    img_with_dpi = Image.new("RGB", (750, 1050), (235, 230, 220))
    img_with_dpi.info["dpi"] = (300, 300)

    # Even when caller passes fallback dpi=600, embedded 300 DPI wins
    res_embedded = detect_card_size_class(
        img_with_dpi,
        front_box=(0, 0, 750, 1050),
        dpi=600.0,
        card_size_hint="auto",
    )
    assert res_embedded["detected_card_size"] == "standard"
    assert res_embedded["effective_card_size"] == "standard"
    assert res_embedded["dpi_verified"] is True
    assert abs(res_embedded["dpi_used"] - 300.0) < 1e-3

    # Explicit image_dpi kwarg also overrides fallback dpi=600
    img_no_dpi = Image.new("RGB", (750, 1050), (235, 230, 220))
    res_kw = detect_card_size_class(
        img_no_dpi,
        front_box=(0, 0, 750, 1050),
        dpi=600.0,
        image_dpi=(300.0, 300.0),
        card_size_hint="auto",
    )
    assert res_kw["effective_card_size"] == "standard"
    assert res_kw["dpi_verified"] is True

    # Without embedded DPI (only unverified fallback dpi=600), Standard AR (~0.714) must STILL be "standard"
    res_unverified = detect_card_size_class(
        img_no_dpi,
        front_box=(0, 0, 750, 1050),
        dpi=600.0,
        card_size_hint="auto",
    )
    assert res_unverified["detected_card_size"] == "standard"
    assert res_unverified["effective_card_size"] == "standard"
    assert res_unverified["dpi_verified"] is False

    # Explicit card_size_hint locks size with high confidence
    for hint in ("mini", "standard", "oversized"):
        res_hint = detect_card_size_class(
            img_no_dpi,
            front_box=(0, 0, 750, 1050),
            dpi=600.0,
            card_size_hint=hint,
        )
        assert res_hint["effective_card_size"] == hint
        assert res_hint["size_confidence"] >= 0.95


def test_filter_candidates_by_card_size_preserves_topps_206_set_context():
    from Core.parallel_inference import filter_candidates_by_card_size

    t206_subs = ["Base", "Piedmont Back", "Polar Bear Back"]
    kept = filter_candidates_by_card_size(
        t206_subs,
        effective_card_size="mini",
        size_confidence=0.92,
        set_name="2024 Topps 206",
    )
    assert kept == t206_subs

    # Allen & Ginter mixed list filters properly
    ag_subs = ["Base", "Foil Filigree", "Mini", "Mini A&G Back", "Mini Gold Border", "Framed Mini Autographs"]
    ag_mini = filter_candidates_by_card_size(
        ag_subs,
        effective_card_size="mini",
        size_confidence=0.92,
        set_name="2026 Topps Allen & Ginter",
    )
    assert set(ag_mini) == {"Mini", "Mini A&G Back", "Mini Gold Border"}

    ag_std = filter_candidates_by_card_size(
        ag_subs,
        effective_card_size="standard",
        size_confidence=0.92,
        set_name="2026 Topps Allen & Ginter",
    )
    assert "Mini" not in ag_std
    assert "Base" in ag_std
    assert "Framed Mini Autographs" in ag_std


def test_disambiguate_mini_back_variation_heuristic_and_template():
    from Core.parallel_inference import disambiguate_mini_back_variation

    cands = ["Mini", "Mini A&G Back", "Mini Gold Border", "Mini Black Border", "Mini Brooklyn Back"]

    # 1. Black Border heuristic (no back templates)
    black_img = Image.new("RGB", (180, 315), (20, 20, 22))
    draw = ImageDraw.Draw(black_img)
    draw.rectangle((26, 40, 154, 275), fill=(225, 220, 210))
    res_blk = disambiguate_mini_back_variation(black_img, cands, template_catalog={})
    assert res_blk["method"] == "border_color_heuristic"
    assert res_blk["used_back_templates"] is False
    assert res_blk["recommended_subset"] == "Mini Black Border"
    assert res_blk["best_subset"] == "Mini Black Border"
    assert res_blk["confidence"] >= 0.45

    # 2. Gold Border heuristic (no back templates)
    gold_img = Image.new("RGB", (180, 315), (218, 175, 42))
    draw_g = ImageDraw.Draw(gold_img)
    draw_g.rectangle((26, 40, 154, 275), fill=(235, 228, 210))
    res_gld = disambiguate_mini_back_variation(gold_img, cands, template_catalog={})
    assert res_gld["method"] == "border_color_heuristic"
    assert res_gld["used_back_templates"] is False
    assert res_gld["recommended_subset"] == "Mini Gold Border"
    assert res_gld["confidence"] >= 0.45

    # 3. Back template match returns method="back_template"
    red_back = Image.new("RGB", (180, 315), (185, 40, 42))
    cream_back = Image.new("RGB", (180, 315), (235, 228, 212))
    tmpl_cat = {
        "Mini Brooklyn Back": {"back_img": red_back},
        "Mini": {"back_img": cream_back},
    }
    res_tpl = disambiguate_mini_back_variation(red_back, ["Mini", "Mini Brooklyn Back"], template_catalog=tmpl_cat)
    assert res_tpl["method"] == "back_template"
    assert res_tpl["used_back_templates"] is True
    assert res_tpl["recommended_subset"] == "Mini Brooklyn Back"
    assert res_tpl["confidence"] >= 0.70


def test_mini_boxing_in_penny_sleeve_and_toploader_and_standard_non_regression():
    from Core.vision_grader import detect_physical_card_box

    # Mini card (~180x315, AR=0.571) inside a standard-sized penny_sleeve / toploader pocket on light bed
    mini_in_holder = _make_card_on_light_bed(
        canvas_w=600,
        canvas_h=840,
        pocket_box=(50, 60, 550, 780),
        card_box=(210, 260, 390, 575),
    )
    for h_type in ("penny_sleeve", "toploader"):
        box_m, meta_m = detect_physical_card_box(
            mini_in_holder,
            return_meta=True,
            expected_format="mini",
            holder_type=h_type,
        )
        bw = box_m[2] - box_m[0]
        bh = box_m[3] - box_m[1]
        ar = min(bw, bh) / float(max(1, max(bw, bh)))
        assert bw < 320, f"{h_type} Mini box expanded onto outer pocket: {box_m}"
        assert 0.48 <= ar <= 0.66, f"{h_type} Mini aspect ratio off: {ar:.3f} box={box_m}"
        assert meta_m["card_format"] == "mini"

    # Standard card (400x560, AR=0.714) inside penny_sleeve & toploader must remain Standard (non-regression)
    std_in_holder = _make_card_on_light_bed(
        canvas_w=600,
        canvas_h=840,
        pocket_box=(40, 50, 560, 790),
        card_box=(100, 140, 500, 700),
    )
    for h_type in ("penny_sleeve", "toploader"):
        box_s, meta_s = detect_physical_card_box(
            std_in_holder,
            return_meta=True,
            holder_type=h_type,
        )
        bw = box_s[2] - box_s[0]
        bh = box_s[3] - box_s[1]
        ar = min(bw, bh) / float(max(1, max(bw, bh)))
        assert 0.63 <= ar <= 0.80, f"{h_type} Standard aspect ratio degraded: {ar:.3f} box={box_s}"
        assert meta_s["card_format"] == "standard"


def test_preprocess_forwards_expected_format_mini():
    import Core.vision_grader as vg

    img = _make_card_on_light_bed(500, 700, (160, 190, 340, 505))
    seen_fmts: list[str | None] = []
    orig_detect = vg.detect_physical_card_box

    def _spy_detect(*args, **kwargs):
        seen_fmts.append(kwargs.get("expected_format"))
        return orig_detect(*args, **kwargs)

    with mock.patch.object(vg, "detect_physical_card_box", side_effect=_spy_detect), \
         mock.patch.object(vg, "orient_scan_back_upright", return_value=(img, 0, "mock_0", {"full_lines": []})), \
         mock.patch.object(vg, "orient_scan_front_upright", return_value=(img, 0, "mock_0")):
        prep = vg.preprocess_raw_scan_pair_for_batch(
            front_img=img,
            back_img=img,
            holder_type="penny_sleeve",
            card_size="mini",
        )
    assert "mini" in seen_fmts
    assert prep.batch_geometry["expected_format"] == "mini"


def test_card_size_override_mini_never_penalized_as_standard():
    from Core.vision_grader import _detect_card_format_geometry

    # Even if image/box has Standard 0.714 aspect ratio, card_size_override="mini" must lock is_mini=True, is_standard=False
    std_img = Image.new("RGB", (500, 700), (220, 215, 205))
    geom = _detect_card_format_geometry(
        std_img,
        std_img,
        front_box=(20, 20, 480, 680),
        back_box=(20, 20, 480, 680),
        card_size_override="mini",
    )
    assert geom["is_mini"] is True
    assert geom["is_standard"] is False
    assert geom["card_size_override"] == "mini"


def test_reidentify_batch_cards_mini_path(tmp_path):
    import Core.vision_grader as vg

    batch_dir = tmp_path / "Mini_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    f_img = _make_card_on_light_bed(400, 640, (110, 120, 290, 435))
    b_img = _make_card_on_light_bed(
        400,
        640,
        (110, 120, 290, 435),
        card_rgb=(20, 20, 22),
        inner_rgb=(228, 222, 210),
    )
    f_path = batch_dir / "card1_F.png"
    b_path = batch_dir / "card1_B.png"
    f_img.save(f_path)
    b_img.save(b_path)

    man_df = pd.DataFrame([{
        "SKU": "1000001",
        "Set": "2026 Topps Allen & Ginter",
        "Subset_Parallel": "Base",
        "Card_Number": "#10",
        "Player": "Test Player",
        "Team": "Yankees",
        "Print_Run": "",
        "Attributes": "",
        "Front_File": "card1_F.png",
        "Back_File": "card1_B.png",
        "Corners_File": "card1_C.jpg",
        "OCR_Confidence": "100",
        "OCR_Signals": "",
        "Template_Similarity": "0.500",
        "Top_3_Template_Candidates": "",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Needs_Review": "True",
    }])
    man_df.to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False)

    chk_df = pd.DataFrame([
        {"Set": "2026 Topps Allen & Ginter", "Subset": "Base", "Card Number": "10", "Player": "Test Player", "Team": "Yankees", "Print Run": "", "Attributes": "", "norm_cnum": "10", "norm_player": "test player"},
        {"Set": "2026 Topps Allen & Ginter", "Subset": "Mini", "Card Number": "10", "Player": "Test Player", "Team": "Yankees", "Print Run": "", "Attributes": "", "norm_cnum": "10", "norm_player": "test player"},
        {"Set": "2026 Topps Allen & Ginter", "Subset": "Mini Black Border", "Card Number": "10", "Player": "Test Player", "Team": "Yankees", "Print Run": "", "Attributes": "", "norm_cnum": "10", "norm_player": "test player"},
    ])
    p_map = {
        ("2026 Topps Allen & Ginter", vg.norm("10"), vg.norm("Test Player")): ["Base", "Mini", "Mini Black Border"],
    }

    captured_kwargs: dict = {}

    def _fake_id_pipeline(**kwargs):
        captured_kwargs.update(kwargs)
        return {
            "Set": "2026 Topps Allen & Ginter",
            "Card_Number": "10",
            "Player": "Test Player",
            "Team": "Yankees",
            "Attributes": "",
            "Subset": "Mini",
            "OCR_Confidence": 200,
            "OCR_Signals": "MockOCR",
            "Template_Similarity": 0.60,
            "Top_3_Template_Candidates": "Mini(0.600)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": True,
        }

    with mock.patch.object(vg, "load_master_checklist", return_value=(chk_df, p_map, {"Base", "Mini"}, {})), \
         mock.patch.object(vg, "index_set_templates_and_reviewed_cards", return_value=({}, {}, {})), \
         mock.patch.object(vg, "extract_back_ocr_and_orient", return_value=(b_img, {"back_rotation_angle": 0, "full_lines": ["10", "Test Player"]})), \
         mock.patch.object(vg, "match_card_identity", return_value=(chk_df.iloc[1], 200, "MockOCR")), \
         mock.patch.object(vg, "orient_front_card_image", return_value=(f_img, 0, "mock")), \
         mock.patch.object(vg, "identify_and_verify_card_pipeline", side_effect=_fake_id_pipeline), \
         mock.patch.object(vg, "flush_neural_embeddings_if_dirty", return_value=None):
        vg.reidentify_batch_cards(
            batch_dir=batch_dir,
            locked_set="2026 Topps Allen & Ginter",
            card_size="mini",
            target_mode="all",
        )

    assert captured_kwargs.get("card_size_override") == "mini"
    # Verify Mini Back disambiguation upgraded Mini -> Mini Black Border on the black-bordered back
    out_df = pd.read_csv(batch_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert out_df.loc[0, "Subset_Parallel"] == "Mini Black Border"


def test_apply_uniform_card_crop_bounds_and_fallback(caplog):
    from Core.image_deskew import apply_uniform_card_crop

    # Standard, Mini, Oversized valid crops preserve full card box without clipping corners
    cases = [
        ("standard", (600, 840), [0.15, 0.15, 0.70, 0.70]),
        ("mini", (600, 840), [0.35, 0.25, 0.30, 0.38]),
        ("oversized", (1000, 1400), [0.02, 0.02, 0.96, 0.96]),  # near edge -> triggers padding, zero clipping
    ]
    for sz, (iw, ih), rect in cases:
        img = Image.new("RGB", (iw, ih), (242, 242, 242))
        out_img, meta = apply_uniform_card_crop(img, card_size=sz, outer_card_rect=rect, margin_ratio=0.055)
        assert meta["card_size"] == sz
        assert meta["fallback_used"] is False
        assert out_img.width >= meta["card_box_px"][2] - meta["card_box_px"][0]
        assert out_img.height >= meta["card_box_px"][3] - meta["card_box_px"][1]
        ox, oy, ow, oh = meta["outer_card_rect"]
        assert 0.0 <= ox and 0.0 <= oy and (ox + ow) <= 1.0001 and (oy + oh) <= 1.0001
        if sz == "oversized":
            assert meta["padded"] is True

    # Invalid degenerate sliver rect logs a warning and falls back cleanly instead of mis-cropping
    img_fb = _make_card_on_light_bed(500, 700, (80, 100, 420, 580))
    with caplog.at_level(logging.WARNING):
        out_fb, meta_fb = apply_uniform_card_crop(
            img_fb,
            card_size="standard",
            outer_card_rect=[0.1, 0.1, 0.02, 0.80],
            margin_ratio=0.055,
        )
    assert meta_fb["fallback_used"] is True
    assert "invalid_outer_card_rect" in meta_fb["fallback_reason"]
    assert out_fb.width >= 200 and out_fb.height >= 280


def test_invalidate_all_visual_caches_clears_memory_disk_and_neural(tmp_path):
    import Core.vision_grader as vg

    feat_file = tmp_path / "template_feature_cache_v22.pkl"
    bsig_file = tmp_path / "parallel_border_sigs_v24.pkl"
    with open(feat_file, "wb") as f:
        pickle.dump({"schema": "v24_lazy", "data": ({"2026 topps": {}}, {}, {})}, f)
    with open(bsig_file, "wb") as f:
        pickle.dump({"C:/fake/2026 topps/card1.png": np.zeros(8, dtype=np.float32)}, f)

    vg._MEM_TEMPLATE_CACHE = ({}, {}, {})
    vg._LAZY_VEC_CACHE["dummy_path"] = np.ones(4, dtype=np.float32)
    vg._LAZY_BORDER_SIG_CACHE["dummy_path"] = np.ones(4, dtype=np.float32)
    vg._SET_PEER_PATHS_CACHE[("dummy", 1)] = []
    vg._CAND_REF_RGB_CACHE["dummy"] = np.zeros((4, 4, 3), dtype=np.uint8)

    neural_called: list[dict] = []

    def _fake_inv_neural(**kwargs):
        neural_called.append(kwargs)
        return {"ok": True, "cleared": ["_MEM_EMBED_CACHE"]}

    with mock.patch.object(vg, "FEATURE_CACHE_FILE", feat_file), \
         mock.patch.object(vg, "_BORDER_SIG_CACHE_FILE", bsig_file), \
         mock.patch("Core.neural_vision.invalidate_neural_caches", side_effect=_fake_inv_neural, create=True):
        res = vg.invalidate_all_visual_caches(
            reason="tcdb_scrape_complete",
            changed_sets=None,
            purge_disk_caches=True,
        )

    assert res["ok"] is True
    assert res["reason"] == "tcdb_scrape_complete"
    assert vg._MEM_TEMPLATE_CACHE is None
    assert len(vg._LAZY_VEC_CACHE) == 0
    assert len(vg._LAZY_BORDER_SIG_CACHE) == 0
    assert len(vg._SET_PEER_PATHS_CACHE) == 0
    assert len(vg._CAND_REF_RGB_CACHE) == 0
    assert not feat_file.exists()
    assert not bsig_file.exists()
    assert feat_file.name in res["purged_disk"]
    assert bsig_file.name in res["purged_disk"]
    assert len(neural_called) == 1
    assert neural_called[0]["reason"] == "tcdb_scrape_complete"


def test_explicit_only_learning_priors_and_summary(tmp_path):
    import Core.vision_grader as vg

    fb_log = tmp_path / "grading_feedback_log.jsonl"
    priors_file = tmp_path / "learned_set_priors.json"

    f_img = _make_card_on_light_bed(500, 700, (60, 80, 440, 620))
    b_img = _make_card_on_light_bed(500, 700, (60, 80, 440, 620))

    with mock.patch.object(vg, "GRADING_FEEDBACK_LOG_FILE", fb_log), \
         mock.patch.object(vg, "LEARNED_SET_PRIORS_FILE", priors_file):
        # 1. STRICT INVARIANT: Running estimate_card_pregrade on untouched cards writes ZERO feedback & ZERO priors
        _, diag_untouched = vg.estimate_card_pregrade(
            f_img,
            b_img,
            return_diagnostics=True,
            card_meta={"set_name": "2026 Topps Allen & Ginter", "subset": "Mini"},
        )
        assert not fb_log.exists()
        assert not priors_file.exists()
        assert diag_untouched["learned_prior_applied"]["active"] is False

        # 2. Write 3 explicit geometry edits (with outer_card_rect + inner_frame_rect + corners)
        #    and 3 explicit flag-error edits (holder_edge_false_positive, light_border_mode, sleeve_inset_pct)
        #    plus 1 pending set (only 2 explicit geometry edits)
        records = []
        for i in range(3):
            records.append({
                "timestamp": f"2026-12-02T12:00:0{i}",
                "error_type": "manual_geometry_update",
                "side": "Front",
                "card_metadata": {"Set": "2026 Topps Allen & Ginter", "Subset": "Mini"},
                "image_size": [500, 700],
                "user_correction": {
                    "outer_card_rect": [0.12, 0.11, 0.76, 0.77],
                    "inner_frame_rect": [0.18, 0.17, 0.64, 0.65],
                    "corners": {
                        "tl": [0.13, 0.12],
                        "tr": [0.87, 0.12],
                        "bl": [0.13, 0.87],
                        "br": [0.87, 0.87],
                    },
                    "card_format": "mini",
                },
                "resolved_geometry": {
                    "outer_card_rect": [0.12, 0.11, 0.76, 0.77],
                    "inner_frame_rect": [0.18, 0.17, 0.64, 0.65],
                    "card_format": "mini",
                },
            })
        for i in range(3):
            records.append({
                "timestamp": f"2026-12-02T12:01:0{i}",
                "error_type": "holder_edge_false_positive",
                "side": "Front",
                "card_metadata": {"Set": "2026 Topps Allen & Ginter", "Subset": "Mini"},
                "bbox_norm": [0.02, 0.40, 0.05, 0.10],
                "user_correction": {
                    "sleeve_inset_pct": 0.03,
                    "light_border_mode": True,
                },
            })
        # Pending set with only 2 explicit edits (< 3 threshold)
        for i in range(2):
            records.append({
                "timestamp": f"2026-12-02T12:02:0{i}",
                "error_type": "manual_geometry_update",
                "side": "Front",
                "card_metadata": {"Set": "2026 Topps Chrome", "Subset": "Base"},
                "image_size": [500, 700],
                "user_correction": {
                    "outer_card_rect": [0.10, 0.10, 0.80, 0.80],
                    "inner_frame_rect": [0.16, 0.16, 0.68, 0.68],
                    "card_format": "standard",
                },
            })

        fb_log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        compiled = vg.rebuild_learned_set_priors(feedback_log_path=fb_log, priors_path=priors_file)
        assert priors_file.exists()
        assert compiled["explicit_geometry_edits"] == 5
        assert compiled["explicit_defect_flags"] == 3
        assert compiled["last_rebuilt_at"]

        prior = vg.lookup_learned_prior("2026 Topps Allen & Ginter", "Mini", side="front", priors_path=priors_file)
        assert prior is not None
        assert prior["active"] is True
        assert prior["corner_insets_norm"] is not None
        assert prior["holder_edge_false_positive"] is True
        assert prior["light_border_mode"] is True
        assert abs(prior["sleeve_inset_pct"] - 0.03) < 1e-4
        assert len(prior["ignored_defect_regions"]) == 1

        # Pending set (2 edits) must NOT activate
        pending_prior = vg.lookup_learned_prior("2026 Topps Chrome", "Base", side="front", priors_path=priors_file)
        assert pending_prior is None

        # 3. Future estimate_card_pregrade activates learned_prior_applied cleanly
        _, diag_learned = vg.estimate_card_pregrade(
            f_img,
            b_img,
            return_diagnostics=True,
            card_meta={"set_name": "2026 Topps Allen & Ginter", "subset": "Mini"},
        )
        lpa = diag_learned["learned_prior_applied"]
        assert lpa["active"] is True
        assert "2026 Topps Allen & Ginter" in lpa["bucket"]
        assert lpa["sample_count"] >= 6
        assert "corner_insets" in lpa["fields_applied"]
        assert "holder_defect_exclusions" in lpa["fields_applied"]
        assert diag_learned["overrides"]["light_border_mode"] is True
        assert abs(float(diag_learned["overrides"]["sleeve_inset_pct"]) - 0.03) < 1e-4

        # 4. get_grading_learning_summary reports active & pending sets accurately
        summary = vg.get_grading_learning_summary(feedback_log_path=fb_log, priors_path=priors_file)
        assert summary["ok"] is True
        assert summary["untouched_cards_ignored"] is True
        assert summary["explicit_geometry_edits"] == 5
        assert summary["explicit_defect_flags"] == 3
        assert summary["total_explicit_edits"] == 8
        assert summary["active_set_count"] >= 1
        assert summary["pending_set_count"] >= 1
        ag_active = [s for s in summary["active_sets"] if s["set_name"] == "2026 Topps Allen & Ginter" and s["subset"] == "Mini"]
        assert len(ag_active) == 1
        assert set(ag_active[0]["priors_active"]) >= {
            "Inner Centering",
            "Outer Box",
            "Corner Insets",
            "Holder/Defect Exclusions",
        }
        chrome_pending = [s for s in summary["pending_sets"] if s["set_name"] == "2026 Topps Chrome" and s["subset"] == "Base"]
        assert len(chrome_pending) == 1
        assert chrome_pending[0]["sample_count"] == 2


def _setup_isolated_batch(tmp_path: Path, batch_name: str = "Test_Batch", sku: str = "2000001"):
    import Core.vision_grader as vg

    batches_dir = tmp_path / "Batches"
    batch_dir = batches_dir / batch_name
    batch_dir.mkdir(parents=True, exist_ok=True)
    diag_dir = tmp_path / "Cache" / "Grading_Diagnostics"
    fb_dir = tmp_path / "Cache" / "Grading_Feedback"
    diag_dir.mkdir(parents=True, exist_ok=True)
    fb_dir.mkdir(parents=True, exist_ok=True)

    # Distinct Front (asymmetric inner box shifted left/top) & Back (shifted right/bottom)
    f_img = Image.new("RGB", (600, 840), (246, 246, 246))
    fd = ImageDraw.Draw(f_img)
    fd.rectangle((60, 70, 510, 770), fill=(215, 185, 145), outline=(45, 40, 35), width=3)
    fd.rectangle((95, 115, 445, 700), fill=(35, 80, 150), outline=(20, 30, 50), width=2)

    b_img = Image.new("RGB", (600, 840), (246, 246, 246))
    bd = ImageDraw.Draw(b_img)
    bd.rectangle((90, 70, 540, 770), fill=(225, 220, 210), outline=(45, 40, 35), width=3)
    bd.rectangle((165, 150, 495, 725), fill=(150, 55, 45), outline=(40, 20, 20), width=2)

    f_path = batch_dir / "card_F.png"
    b_path = batch_dir / "card_B.png"
    c_path = batch_dir / "card_C.jpg"
    f_img.save(f_path)
    b_img.save(b_path)
    Image.new("RGB", (200, 200), (120, 120, 120)).save(c_path, format="JPEG")

    man_df = pd.DataFrame([{
        "SKU": sku,
        "Set": "2026 Topps Chrome",
        "Subset_Parallel": "Base",
        "Card_Number": "#42",
        "Player": "Test Athlete",
        "Team": "Dodgers",
        "Front_File": "card_F.png",
        "Back_File": "card_B.png",
        "Corners_File": "card_C.jpg",
        "Est_PSA": "9.0",
        "Est_BGS": "9.0",
        "Centering_LR": "50/50",
        "Centering_TB": "50/50",
        "Sub_Centering": "10.0",
        "Sub_Corners": "9.5",
        "Sub_Edges": "9.5",
        "Sub_Surface": "9.5",
        "Grading_Notes": "",
    }])
    man_df.to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False)

    return {
        "batches_dir": batches_dir,
        "batch_dir": batch_dir,
        "diag_dir": diag_dir,
        "fb_log": fb_dir / "grading_feedback_log.jsonl",
        "priors_file": fb_dir / "learned_set_priors.json",
        "f_path": f_path,
        "b_path": b_path,
        "c_path": c_path,
        "sku": sku,
        "batch_name": batch_name,
    }


def _assert_centering_parity(diag: dict, card_row: dict):
    from Core.vision_grader import _compute_centering_from_norm_rects

    f_c = diag["centering"]["front"]
    b_c = diag["centering"]["back"]
    for side_c in (f_c, b_c):
        exp = _compute_centering_from_norm_rects(side_c["outer_card_rect"], side_c["inner_frame_rect"])
        for k in ("lr", "lr_text", "tb", "tb_text", "lr_left", "lr_right", "tb_top", "tb_bottom", "left_pct", "right_pct", "top_pct", "bottom_pct", "sub_centering", "centering_subgrade"):
            assert side_c[k] == exp[k], f"Mismatch on {k}: {side_c[k]} != {exp[k]}"

    expected_note = f"Front {f_c['lr']} L/R, {f_c['tb']} T/B | Back {b_c['lr']} L/R, {b_c['tb']} T/B"
    assert diag["notes_by_category"]["centering"].startswith(expected_note)
    assert card_row["Centering_LR"] == f_c["lr"]
    assert card_row["Centering_TB"] == f_c["tb"]
    assert float(card_row["Sub_Centering"]) == float(diag["grades"]["psa"]["subgrades"]["centering"])


def test_centering_readout_parity_across_operations(tmp_path):
    import Core.vision_grader as vg
    import Core.image_deskew as idesk

    env = _setup_isolated_batch(tmp_path, sku="2000001")
    snap_dir = tmp_path / "Session_Snapshots"

    with mock.patch.object(vg, "BATCHES_DIR", env["batches_dir"]), \
         mock.patch.object(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", env["diag_dir"]), \
         mock.patch.object(vg, "GRADING_FEEDBACK_LOG_FILE", env["fb_log"]), \
         mock.patch.object(vg, "LEARNED_SET_PRIORS_FILE", env["priors_file"]), \
         mock.patch.object(idesk, "CACHE_SESSION_SNAPSHOTS_DIR", snap_dir, create=True):
        insp = vg.inspect_card_grading_diagnostics("batch", env["sku"], batch_name=env["batch_name"])
        assert insp["success"] is True

        # Inject deliberately stale/desynced Back tb/lr strings and verify recompute_grades_from_diagnostics fixes them
        stale_diag = json.loads(json.dumps(insp["diagnostics"]))
        stale_diag["centering"]["back"]["outer_card_rect"] = [0.15, 0.08, 0.70, 0.84]
        stale_diag["centering"]["back"]["inner_frame_rect"] = [0.28, 0.22, 0.45, 0.50]
        stale_diag["centering"]["back"]["tb"] = "62/38"
        stale_diag["centering"]["back"]["tb_top"] = 62
        stale_diag["centering"]["back"]["tb_bottom"] = 38
        stale_diag["centering"]["front"]["outer_card_rect"] = [0.10, 0.08, 0.75, 0.84]
        stale_diag["centering"]["front"]["inner_frame_rect"] = [0.16, 0.14, 0.58, 0.68]
        stale_diag["centering"]["front"]["lr"] = "50/50"

        csv_g, synced_diag = vg.recompute_grades_from_diagnostics(stale_diag)
        _assert_centering_parity(synced_diag, csv_g)

        # Verify parity after unified save (geometry + straighten + mirror)
        save_res = vg.apply_deep_dive_unified_save(
            env["sku"],
            {
                "target_type": "batch",
                "batch_name": env["batch_name"],
                "side": "Front",
                "straighten_deg": 1.5,
                "outer_card_rect_norm": [0.10, 0.08, 0.85, 0.92],
                "inner_frame_rect_norm": [0.18, 0.16, 0.76, 0.84],
                "mirror_outer_corners": True,
                "mirror_straighten": True,
            },
            session_id="sess-parity",
        )
        assert save_res["success"] is True
        _assert_centering_parity(save_res["diagnostics"], save_res["card"])

        # Verify parity after revert
        rev_res = vg.revert_deep_dive_session_for_sku(
            env["sku"],
            "sess-parity",
            target_type="batch",
            batch_name=env["batch_name"],
        )
        assert rev_res["success"] is True
        _assert_centering_parity(rev_res["diagnostics"], rev_res["card"])


def test_deep_dive_unified_save_transform_mirror_and_no_inner_copy(tmp_path):
    import Core.vision_grader as vg
    import Core.image_deskew as idesk

    env = _setup_isolated_batch(tmp_path, sku="2000002")
    snap_dir = tmp_path / "Session_Snapshots"

    with mock.patch.object(vg, "BATCHES_DIR", env["batches_dir"]), \
         mock.patch.object(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", env["diag_dir"]), \
         mock.patch.object(vg, "GRADING_FEEDBACK_LOG_FILE", env["fb_log"]), \
         mock.patch.object(vg, "LEARNED_SET_PRIORS_FILE", env["priors_file"]), \
         mock.patch.object(idesk, "CACHE_SESSION_SNAPSHOTS_DIR", snap_dir, create=True):
        res = vg.apply_deep_dive_unified_save(
            env["sku"],
            {
                "target_type": "batch",
                "batch_name": env["batch_name"],
                "side": "Front",
                "coarse_rot_deg": 90,
                "straighten_deg": 2.5,
                "crop_mode": "manual",
                "manual_crop_box_norm": [0.05, 0.05, 0.85, 0.95],
                "outer_card_rect_norm": [0.10, 0.08, 0.82, 0.90],
                "inner_frame_rect_norm": [0.16, 0.14, 0.72, 0.82],
                "coords_post_crop": True,
                "mirror_straighten": True,
                "mirror_outer_corners": True,
                "mirror_crop": True,
            },
            session_id="sess-mirror",
        )
        assert res["success"] is True
        assert res["has_session_snapshot"] is True
        assert res["has_raw_original"] is True
        assert res["has_raw_original_front"] is True
        assert res["has_raw_original_back"] is True

        ts = res["transform_state"]
        # Coarse 90-deg rotation is strictly independent per side (never mirrored)
        assert ts["front"]["coarse_rot_deg"] == 90
        assert ts["back"]["coarse_rot_deg"] == 0
        # Straighten is mirrored as -straighten_deg
        assert abs(ts["front"]["straighten_deg"] - 2.5) < 1e-3
        assert abs(ts["back"]["straighten_deg"] - (-2.5)) < 1e-3
        # Manual crop box is mirrored horizontally on back
        assert ts["front"]["crop_mode"] == "manual"
        assert ts["back"]["crop_mode"] == "manual"
        assert abs(ts["back"]["manual_crop_box_norm"][0] - 0.15) < 1e-3
        assert abs(ts["back"]["manual_crop_box_norm"][2] - 0.95) < 1e-3

        f_c = res["diagnostics"]["centering"]["front"]
        b_c = res["diagnostics"]["centering"]["back"]
        # Back outer box is horizontally mirrored from Front: x_back = 1 - (x_front + w_front)
        assert abs(b_c["outer_card_rect"][0] - round(1.0 - (f_c["outer_card_rect"][0] + f_c["outer_card_rect"][2]), 4)) < 1e-3
        assert abs(b_c["outer_card_rect"][2] - f_c["outer_card_rect"][2]) < 1e-3
        # Front's inner artwork box MUST NOT be copied onto Back
        assert b_c["inner_frame_rect"] != f_c["inner_frame_rect"]
        assert "inner_frame_rect" not in (res["diagnostics"]["overrides"]["manual_geometry"].get("back") or {})


def test_assisted_edge_snap_readonly_and_explicit_learning_loop(tmp_path):
    import Core.vision_grader as vg
    import Core.image_deskew as idesk

    env = _setup_isolated_batch(tmp_path, sku="2000003")
    snap_dir = tmp_path / "Session_Snapshots"

    with mock.patch.object(vg, "BATCHES_DIR", env["batches_dir"]), \
         mock.patch.object(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", env["diag_dir"]), \
         mock.patch.object(vg, "GRADING_FEEDBACK_LOG_FILE", env["fb_log"]), \
         mock.patch.object(vg, "LEARNED_SET_PRIORS_FILE", env["priors_file"]), \
         mock.patch.object(idesk, "CACHE_SESSION_SNAPSHOTS_DIR", snap_dir, create=True):
        before_bytes = env["f_path"].read_bytes()
        snap_res = vg.run_assisted_edge_snap_for_sku(
            env["sku"],
            "Front",
            [0.08, 0.06, 0.87, 0.94],
            target_type="batch",
            batch_name=env["batch_name"],
        )
        assert snap_res["success"] is True
        assert snap_res["sku"] == env["sku"]
        assert len(snap_res["snapped_outer_rect_norm"]) == 4
        assert len(snap_res["snapped_outer_rect"]) == 4
        assert set(snap_res["snapped_corners_norm"].keys()) == {"tl", "tr", "bl", "br"}
        assert "edge_telemetry" in snap_res
        # Strictly read-only: zero disk mutation
        assert env["f_path"].read_bytes() == before_bytes
        assert not env["fb_log"].exists()
        assert not env["priors_file"].exists()

        # Untouched inspection writes zero learning entries
        vg.inspect_card_grading_diagnostics("batch", env["sku"], batch_name=env["batch_name"])
        assert not env["fb_log"].exists()

        # Confirm 3 assisted snaps via unified save -> builds active Assisted Edge Snap prior
        for idx in range(3):
            save_r = vg.apply_deep_dive_unified_save(
                env["sku"],
                {
                    "target_type": "batch",
                    "batch_name": env["batch_name"],
                    "side": "Front",
                    "outer_card_rect_norm": snap_res["snapped_outer_rect_norm"],
                    "used_assisted_snap": True,
                    "holder_type": "penny_sleeve",
                    "edge_telemetry": snap_res["edge_telemetry"],
                    "edge_confidence": snap_res["edge_confidence"],
                },
            )
            assert save_r["success"] is True

        assert env["fb_log"].exists()
        log_lines = [json.loads(ln) for ln in env["fb_log"].read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(log_lines) == 3
        assert all(rec["error_type"] == "assisted_edge_snap_confirmed" for rec in log_lines)

        summary = vg.get_grading_learning_summary(feedback_log_path=env["fb_log"], priors_path=env["priors_file"])
        assert summary["ok"] is True
        assert summary["untouched_cards_ignored"] is True
        assert summary["assisted_edge_snap_edits"] == 3
        assert summary["assisted_edge_snap_prior_count"] == 1
        p_entry = summary["assisted_edge_snap_priors"][0]
        assert p_entry["active"] is True
        assert p_entry["holder_type"] == "penny_sleeve"
        assert p_entry["sample_count"] == 3
        assert p_entry["mean_edge_strength"] is not None
        assert p_entry["card_aspect_ratio"] is not None


def test_revert_deep_dive_session_for_sku_restores_all(tmp_path):
    import Core.vision_grader as vg
    import Core.image_deskew as idesk

    env = _setup_isolated_batch(tmp_path, sku="2000004")
    snap_dir = tmp_path / "Session_Snapshots"

    with mock.patch.object(vg, "BATCHES_DIR", env["batches_dir"]), \
         mock.patch.object(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", env["diag_dir"]), \
         mock.patch.object(vg, "GRADING_FEEDBACK_LOG_FILE", env["fb_log"]), \
         mock.patch.object(vg, "LEARNED_SET_PRIORS_FILE", env["priors_file"]), \
         mock.patch.object(idesk, "CACHE_SESSION_SNAPSHOTS_DIR", snap_dir, create=True):
        orig_insp = vg.inspect_card_grading_diagnostics("batch", env["sku"], batch_name=env["batch_name"])
        assert orig_insp["success"] is True
        f_before = env["f_path"].read_bytes()
        b_before = env["b_path"].read_bytes()
        c_before = env["c_path"].read_bytes()

        vg.apply_deep_dive_unified_save(
            env["sku"],
            {
                "target_type": "batch",
                "batch_name": env["batch_name"],
                "side": "Front",
                "coarse_rot_deg": 90,
                "straighten_deg": 3.0,
                "crop_mode": "auto",
            },
            session_id="sess-revert",
        )
        assert env["f_path"].read_bytes() != f_before

        rev = vg.revert_deep_dive_session_for_sku(
            env["sku"],
            "sess-revert",
            target_type="batch",
            batch_name=env["batch_name"],
        )
        assert rev["success"] is True
        assert rev["has_session_snapshot"] is False
        assert env["f_path"].read_bytes() == f_before
        assert env["b_path"].read_bytes() == b_before
        assert env["c_path"].read_bytes() == c_before
        assert rev["diagnostics"]["transform_state"]["front"]["coarse_rot_deg"] == 0
        assert rev["diagnostics"]["transform_state"]["front"]["crop_mode"] == "none"
        _assert_centering_parity(rev["diagnostics"], rev["card"])
