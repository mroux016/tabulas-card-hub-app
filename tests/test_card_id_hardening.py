import sys
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from Core import vision_grader as vg


def _make_synthetic_card(border_rgb: tuple[int, int, int], center_rgb: tuple[int, int, int], w: int = 200, h: int = 280) -> np.ndarray:
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :] = border_rgb
    arr[36 : h - 36, 26 : w - 26] = center_rgb
    # Add deterministic texture inside center photo so center artwork is identical across Base & Parallel
    for y in range(44, h - 44, 12):
        arr[y : y + 4, 34 : w - 34] = (40, 80, 140)
    return arr


def _make_checklist_df(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["norm_cnum"] = df["Card Number"].astype(str).apply(vg.norm)
    df["norm_player"] = df["Player"].astype(str).apply(vg.norm)
    df["norm_team"] = df["Team"].astype(str).apply(vg.norm)
    df["attr_tags"] = [[] for _ in range(len(df))]
    df["is_multi_player"] = False
    df["norm_player_parts"] = [() for _ in range(len(df))]
    df["norm_player_lasts"] = [() for _ in range(len(df))]
    return df


def test_180_upside_down_orientation_recovery(monkeypatch):
    # Create a landscape card back (width > height) so we also verify aspect ratio preservation
    upright_img = Image.new("RGB", (360, 250), (245, 245, 240))
    upside_down_img = upright_img.rotate(180, expand=True)

    # Mock RapidOCR to return upright card tokens only when rotated 180° back to upright
    def fake_ocr_detailed(img_np):
        # Use a pixel marker on top-left vs bottom-right to distinguish 0° vs 180°
        # Or simply inspect image orientation & a deterministic corner pixel
        h, w = img_np.shape[:2]
        if w <= h:
            return []
        tl_mean = float(np.mean(img_np[:20, :20]))
        if tl_mean < 120.0:
            # Upright orientation has dark header marker at top-left
            return [
                {"text": "TOPPS BASEBALL SERIES ONE", "conf": 0.98, "bw": 220, "bh": 22, "cy": 0.14},
                {"text": "BATTING RECORD", "conf": 0.96, "bw": 160, "bh": 20, "cy": 0.30},
                {"text": "BORN 05/12/1999", "conf": 0.95, "bw": 150, "bh": 18, "cy": 0.42},
                {"text": "THE TOPPS COMPANY MLBPA", "conf": 0.97, "bw": 240, "bh": 18, "cy": 0.86},
            ]
        # Upside-down orientation (0°): footer is at top, low confidence gibberish
        return [
            {"text": "X", "conf": 0.35, "bw": 20, "bh": 18, "cy": 0.12},
        ]

    # Paint dark marker in top-left of upright_img -> moves to bottom-right in upside_down_img
    arr = np.array(upright_img)
    arr[:40, :40] = (20, 20, 20)
    upside_down_img = Image.fromarray(arr).rotate(180, expand=True)

    monkeypatch.setattr(vg, "_run_rapidocr_detailed", fake_ocr_detailed)
    monkeypatch.setattr(vg, "_run_rapidocr_lines", lambda np_im: [it["text"] for it in fake_ocr_detailed(np_im)])

    oriented_back, bundle = vg.extract_back_ocr_and_orient(upside_down_img, preferred_angle=0, force_all_angles=False)
    assert bundle["back_rotation_angle"] == 180
    assert oriented_back.width == 360 and oriented_back.height == 250
    assert bundle["back_is_landscape"] is True

    oriented_front, front_ang, meta = vg.normalize_card_orientation_for_id(upside_down_img, side="front")
    assert front_ang == 180
    assert oriented_front.width == 360 and oriented_front.height == 250
    assert meta["best_score"] > meta["score_0"]


def test_inner_card_crop_and_border_ring_parallel_scorer(tmp_path):
    # Create a yellow-bordered parallel card inside a dark scanner-mat / toploader margin
    yellow_card = _make_synthetic_card(border_rgb=(245, 210, 35), center_rgb=(180, 190, 200), w=200, h=280)
    base_card = _make_synthetic_card(border_rgb=(242, 242, 242), center_rgb=(180, 190, 200), w=200, h=280)

    # Wrap yellow_card in a 30px dark scanner mat margin (260x340)
    canvas = np.full((340, 260, 3), 18, dtype=np.uint8)
    canvas[30:310, 30:230] = yellow_card

    cropped = vg._crop_inner_card_for_id(canvas)
    # Dark margin must be stripped in-memory without touching disk
    assert cropped.shape[0] < 320 and cropped.shape[1] < 240
    assert cropped.shape[0] >= 260 and cropped.shape[1] >= 180

    # Save references in tmp_path
    base_p = tmp_path / "base_F.jpg"
    yel_p = tmp_path / "yellow_F.jpg"
    Image.fromarray(base_card).save(base_p, format="JPEG", quality=95)
    Image.fromarray(yellow_card).save(yel_p, format="JPEG", quality=95)

    # Border-ring scorer must separate Yellow parallel from White-bordered Base
    res_base = vg.score_border_ring_parallel(cropped, subset_name="Base", base_ref=base_card)
    res_yel = vg.score_border_ring_parallel(cropped, subset_name="Yellow", base_ref=base_card, candidate_ref=yellow_card)
    assert res_base["is_colored_border"] is True
    assert res_base["dominant_color"] == "yellow_gold"
    assert res_base["score_delta"] < 0
    assert res_yel["score_delta"] > 0.10

    # End-to-end tournament check: verify_and_correct_parallel_match picks Yellow over Base
    monkeypatch_disable_neural = False
    old_neural = vg.is_neural_embeddings_enabled
    vg.is_neural_embeddings_enabled = lambda: False
    try:
        tmpl_cat = {
            vg.canonical_set_key("2026 Topps Baseball"): {
                "Base": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": str(base_p), "back_path": ""}]}},
                "Yellow": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": str(yel_p), "back_path": ""}]}},
            }
        }
        ver = vg.verify_and_correct_parallel_match(
            front_img=Image.fromarray(canvas),
            front_box=(0, 0, canvas.shape[1], canvas.shape[0]),
            back_img=None,
            back_box=None,
            set_name="2026 Topps Baseball",
            card_number="10",
            current_subset="Base",
            valid_subsets=["Base", "Yellow"],
            ordinary_roots={"Base"},
            template_catalog=tmpl_cat,
            reviewed_by_card={},
            reviewed_parallels={},
        )
        assert ver["subset"] == "Yellow"
    finally:
        vg.is_neural_embeddings_enabled = old_neural


def test_serial_number_regex_and_base_disqualification(tmp_path):
    # Valid serials
    assert vg._parse_serial_denominator_from_lines(["174/399"]) == "399"
    assert vg._parse_serial_denominator_from_lines(["017/099"]) == "99"
    assert vg._parse_serial_denominator_from_lines(["0412/2026"]) == "2026"
    # Invalid / non-serials (dates, heights, batting lines)
    assert vg._parse_serial_denominator_from_lines(["Born 3/11/1998"]) is None
    assert vg._parse_serial_denominator_from_lines(["Date 03/11"]) is None
    assert vg._parse_serial_denominator_from_lines(["03/11"]) is None
    assert vg._parse_serial_denominator_from_lines(["HT 6/2 WT 210"]) is None
    assert vg._parse_serial_denominator_from_lines(["Batting 3/4 with 2 RBI"]) is None

    # Disqualify Base in favor of /399 parallel when 174/399 is detected
    base_card = _make_synthetic_card(border_rgb=(240, 240, 240), center_rgb=(170, 170, 170))
    base_p = tmp_path / "base_F.jpg"
    Image.fromarray(base_card).save(base_p, format="JPEG", quality=95)

    old_neural = vg.is_neural_embeddings_enabled
    vg.is_neural_embeddings_enabled = lambda: False
    try:
        tmpl_cat = {
            vg.canonical_set_key("2026 Topps Baseball"): {
                "Base": {"front_vecs": [], "back_vecs": [], "cards": {"42": [{"front_path": str(base_p), "back_path": ""}]}},
            }
        }
        pr_map = {("2026 Topps Baseball", "Green Foil", "42"): "399"}
        ver = vg.verify_and_correct_parallel_match(
            front_img=Image.fromarray(base_card),
            front_box=(0, 0, base_card.shape[1], base_card.shape[0]),
            back_img=None,
            back_box=None,
            set_name="2026 Topps Baseball",
            card_number="42",
            current_subset="Base",
            valid_subsets=["Base", "Green Foil"],
            ordinary_roots={"Base"},
            template_catalog=tmpl_cat,
            reviewed_by_card={},
            reviewed_parallels={},
            print_run_map=pr_map,
            detected_serial_denom="399",
        )
        assert ver["subset"] == "Green Foil"
        assert "SN_BaseDisqualified" in ver["top3_str"] or "SN_Match" in ver["top3_str"]
    finally:
        vg.is_neural_embeddings_enabled = old_neural


def test_sport_guardrail_stacked_alphanumeric_and_autograph_boost():
    root_df = _make_checklist_df([
        {
            "Set": "2025-26 Topps Basketball",
            "Subset": "Base",
            "Card Number": "91A-JC",
            "Player": "John Collins",
            "Team": "Jazz",
            "Attributes": "",
        },
        {
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "91A-JC",
            "Player": "Junior Caminero",
            "Team": "Rays",
            "Attributes": "",
        },
        {
            "Set": "2026 Topps Baseball",
            "Subset": "1991 Topps Baseball Autographs",
            "Card Number": "91A-JC",
            "Player": "Junior Caminero",
            "Team": "Rays",
            "Attributes": "AU",
        },
    ])

    ocr_bundle = {
        "full_lines": [
            "TOPPS BASEBALL",
            "91A-",
            "JC",
            "JUNIOR CAMINERO",
            "TOPPS CERTIFIED AUTOGRAPH ISSUE",
            "MAJOR LEAGUE BASEBALL MLBPA",
        ],
        "header_norm": ["91A-", "JC", "JUNIOR CAMINERO"],
        "header_inv": [],
        "corner_zoom": ["91A-", "JC"],
        "ricoh_0deg": [],
    }

    best_row, score, reasons = vg.match_card_identity(ocr_bundle, root_df)
    assert best_row is not None
    assert best_row["Set"] == "2026 Topps Baseball"
    assert best_row["Card Number"] == "91A-JC"
    assert best_row["Subset"] == "1991 Topps Baseball Autographs"
    assert "AutoOCRBoost" in reasons


def test_multi_angle_rotate_and_reprocess_ignores_stale_set(tmp_path, monkeypatch):
    # 1. Multi-angle rotate (+90, 180, -90 -> 270)
    im = Image.new("RGB", (120, 200), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.rectangle([0, 0, 59, 99], fill=(220, 30, 30))  # Top-left red quadrant
    img_p = tmp_path / "card_F.jpg"
    im.save(img_p, format="JPEG", quality=96)

    # Seed lazy caches to verify invalidation
    vg._LAZY_VEC_CACHE[str(img_p)] = np.ones(4, dtype=np.float32)

    res_90 = vg.rotate_card_image_file(img_p, 90)
    assert res_90["rotatedDegrees"] == 90
    assert (res_90["width"], res_90["height"]) == (200, 120)
    assert str(img_p) not in vg._LAZY_VEC_CACHE
    with Image.open(img_p) as r1:
        assert r1.size == (200, 120)
        # 90° CW moves top-left red quadrant to top-right
        assert r1.getpixel((170, 25))[0] > 180

    res_neg90 = vg.rotate_card_image_file(img_p, -90)
    assert res_neg90["rotatedDegrees"] == 270
    assert (res_neg90["width"], res_neg90["height"]) == (120, 200)

    res_180 = vg.rotate_card_image_file(img_p, 180)
    assert res_180["rotatedDegrees"] == 180
    assert (res_180["width"], res_180["height"]) == (120, 200)

    # 2. Reprocess batch card ignores stale wrong Set ("2025-26 Topps Basketball") and routes to Baseball
    batch_dir = tmp_path / "Batch_Test"
    batch_dir.mkdir()
    f_file = batch_dir / "Card_0001_F.jpg"
    b_file = batch_dir / "Card_0001_B.jpg"
    Image.new("RGB", (200, 280), (240, 240, 240)).save(f_file, format="JPEG", quality=94)
    Image.new("RGB", (200, 280), (240, 240, 240)).save(b_file, format="JPEG", quality=94)

    man_df = pd.DataFrame([{
        "SKU": "0000001",
        "Set": "2025-26 Topps Basketball",
        "Card_Number": "#999",
        "Player": "Wrong Player",
        "Team": "Wrong Team",
        "Subset_Parallel": "Base",
        "Print_Run": "",
        "Attributes": "",
        "Front_File": f_file.name,
        "Back_File": b_file.name,
        "Corners_File": "Card_0001_C.jpg",
        "OCR_Confidence": "40",
        "OCR_Signals": "",
        "Template_Similarity": "0.000",
        "Top_3_Template_Candidates": "",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Needs_Review": "True",
    }])
    man_df.to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False)

    chk_df = _make_checklist_df([
        {
            "Set": "2025-26 Topps Basketball",
            "Subset": "Base",
            "Card Number": "999",
            "Player": "Wrong Player",
            "Team": "Lakers",
            "Attributes": "",
        },
        {
            "Set": "2026 Topps Baseball",
            "Subset": "1991 Topps Baseball Autographs",
            "Card Number": "91A-JC",
            "Player": "Junior Caminero",
            "Team": "Rays",
            "Attributes": "AU",
        },
    ])

    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", tmp_path / "RefLib")
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", tmp_path / "Reviewed")
    monkeypatch.setattr(vg, "CHECKLIST_PATH", tmp_path / "Master_Checklist.csv")
    monkeypatch.setattr(
        vg,
        "load_master_checklist",
        lambda *a, **kw: (chk_df, {("2026 Topps Baseball", "91AJC", "JUNIORCAMINERO"): ["1991 Topps Baseball Autographs"]}, {"Base"}, {}),
    )
    monkeypatch.setattr(vg, "index_set_templates_and_reviewed_cards", lambda *a, **kw: ({}, {}, {}))
    monkeypatch.setattr(
        vg,
        "extract_back_ocr_and_orient",
        lambda b_im, **kw: (
            b_im,
            {
                "full_lines": ["TOPPS BASEBALL", "91A-", "JC", "JUNIOR CAMINERO", "TOPPS CERTIFIED AUTOGRAPH ISSUE", "MLBPA"],
                "header_norm": ["91A-", "JC", "JUNIOR CAMINERO"],
                "header_inv": [],
                "corner_zoom": ["91A-", "JC"],
                "ricoh_0deg": [],
                "back_rotation_angle": 0,
                "back_score_0": 150.0,
                "back_best_score": 150.0,
                "back_is_landscape": False,
            },
        ),
    )
    monkeypatch.setattr(vg, "orient_front_card_image", lambda front_img, **kw: (front_img, 0, "Default"))
    monkeypatch.setattr(vg, "detect_physical_card_box", lambda im_x, **kw: (0, 0, im_x.width, im_x.height))
    monkeypatch.setattr(
        vg,
        "apply_manifest_overrides_and_rename",
        lambda b_dir, df_override=None, **kw: (df_override, 0, 0),
    )

    reproc_res = vg.reprocess_single_batch_card(batch_dir=batch_dir, sku="0000001", regrade_too=False)
    assert reproc_res["success"] is True
    assert reproc_res["card"]["Set"] == "2026 Topps Baseball"
    assert reproc_res["card"]["Player"] == "Junior Caminero"
    assert reproc_res["card"]["Card_Number"] == "#91A-JC"


def test_front_and_back_id_crop_img_bypass_crop_inner_card_for_id(tmp_path, monkeypatch):
    """Supplying front_id_crop_img / back_id_crop_img bypasses _crop_inner_card_for_id across
    verify_and_correct_parallel_match, identify_and_verify_card_pipeline, and process_scan_batch,
    while keeping front_upright_img / back_upright_img untouched on disk."""
    import Core.batch_processor as bp
    from Core.vision_grader import PreprocessedCardPair

    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", tmp_path / "RefLib")
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", tmp_path / "Reviewed")
    monkeypatch.setattr(vg, "SCANNER_PROTOTYPES_DIR", tmp_path / "EmptyProtos")

    # Tight yellow parallel card vs full-frame bordered upright scan (with wide dark scanner mat)
    yellow_crop = _make_synthetic_card(border_rgb=(245, 210, 35), center_rgb=(180, 190, 200), w=200, h=280)
    base_card = _make_synthetic_card(border_rgb=(242, 242, 242), center_rgb=(180, 190, 200), w=200, h=280)
    back_crop = _make_synthetic_card(border_rgb=(235, 235, 230), center_rgb=(165, 170, 175), w=200, h=280)

    full_front = np.full((360, 280, 3), 18, dtype=np.uint8)
    full_front[40:320, 40:240] = yellow_crop
    full_back = np.full((360, 280, 3), 18, dtype=np.uint8)
    full_back[40:320, 40:240] = back_crop

    base_p = tmp_path / "base_F.jpg"
    yel_p = tmp_path / "yellow_F.jpg"
    back_p = tmp_path / "base_B.jpg"
    Image.fromarray(base_card).save(base_p, format="JPEG", quality=95)
    Image.fromarray(yellow_crop).save(yel_p, format="JPEG", quality=95)
    Image.fromarray(back_crop).save(back_p, format="JPEG", quality=95)

    set_name = "2026 Topps Baseball"
    tmpl_cat = {
        vg.canonical_set_key(set_name): {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": str(base_p), "back_path": str(back_p)}]}},
            "Yellow": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": str(yel_p), "back_path": str(back_p)}]}},
        }
    }

    def _forbid_crop(*args, **kwargs):
        raise AssertionError("_crop_inner_card_for_id must not be called when front_id_crop_img/back_id_crop_img are provided")

    monkeypatch.setattr(vg, "_crop_inner_card_for_id", _forbid_crop)

    # 1. Direct verify_and_correct_parallel_match with PIL front_id_crop_img & ndarray back_id_crop_img
    ver = vg.verify_and_correct_parallel_match(
        front_img=Image.fromarray(full_front),
        front_box=(40, 40, 240, 320),
        back_img=Image.fromarray(full_back),
        back_box=(40, 40, 240, 320),
        set_name=set_name,
        card_number="10",
        current_subset="Base",
        valid_subsets=["Base", "Yellow"],
        ordinary_roots={"Base"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        front_id_crop_img=Image.fromarray(yellow_crop),
        back_id_crop_img=back_crop,
    )
    assert ver["subset"] == "Yellow"
    assert ver["self_corrected"] is True

    # 2. Full identify_and_verify_card_pipeline with pre-cropped ID images
    root_df = _make_checklist_df([
        {
            "Set": set_name,
            "Subset": "Base",
            "Card Number": "10",
            "Player": "Shohei Ohtani",
            "Team": "Dodgers",
            "Attributes": "",
        }
    ])
    ocr_bundle = {
        "full_lines": ["2026 TOPPS BASEBALL", "10", "SHOHEI OHTANI", "DODGERS", "MLBPA"],
        "header_norm": ["10", "SHOHEI OHTANI"],
        "header_inv": [],
        "corner_zoom": ["10"],
        "ricoh_0deg": [],
    }
    parallels_map = {(set_name, "10", "SHOHEIOHTANI"): ["Base", "Yellow"]}
    batch_mem: dict = {}

    id_res = vg.identify_and_verify_card_pipeline(
        front_img=Image.fromarray(full_front),
        back_oriented=Image.fromarray(full_back),
        front_box=(40, 40, 240, 320),
        back_box=(40, 40, 240, 320),
        ocr_bundle=ocr_bundle,
        active_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        batch_visual_memory=batch_mem,
        front_id_crop_img=Image.fromarray(yellow_crop),
        back_id_crop_img=Image.fromarray(back_crop),
    )
    assert id_res["Card_Number"] == "10"
    assert id_res["Subset"] == "Yellow"

    # 3. Batch Processor v2 passes prep.front_id_crop_img / prep.back_id_crop_img and preserves full upright images on disk
    src_dir = tmp_path / "Incoming_CropWire"
    src_dir.mkdir()
    Image.fromarray(full_front).save(src_dir / "PS_0001.png", format="PNG")
    Image.fromarray(full_back).save(src_dir / "PS_0002.png", format="PNG")

    monkeypatch.setattr(bp, "BATCHES_DIR", tmp_path / "Batches")
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: 700001)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)
    monkeypatch.setattr(bp, "load_grading_tiers_cache", lambda: {})
    monkeypatch.setattr(vg, "get_grading_diagnostics_path", lambda **kw: tmp_path / "diag.json")
    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *a, **kw: {
            "Centering_LR": "50/50",
            "Centering_TB": "50/50",
            "Sub_Centering": "10.0",
            "Sub_Corners": "10.0",
            "Sub_Edges": "10.0",
            "Sub_Surface": "10.0",
            "Est_Grade": "10.0",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Grading_Notes": "Mock",
        },
    )
    monkeypatch.setattr(vg, "orient_front_card_image", lambda front_img, **kw: (front_img, 0, "Mock"))

    prep_front_pil = Image.fromarray(full_front)
    prep_back_pil = Image.fromarray(full_back)
    prep_front_crop = Image.fromarray(yellow_crop)
    prep_back_crop = Image.fromarray(back_crop)

    def _fake_preprocess(*a, **kw):
        return PreprocessedCardPair(
            front_upright_img=prep_front_pil,
            back_upright_img=prep_back_pil,
            front_box_px=(40, 40, 240, 320),
            back_box_px=(40, 40, 240, 320),
            front_id_crop_img=prep_front_crop,
            back_id_crop_img=prep_back_crop,
            ocr_bundle=ocr_bundle,
            batch_geometry={"schema_version": 1, "front": {}, "back": {}},
        )

    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _fake_preprocess)

    seen_kwargs: dict = {}
    orig_pipeline = vg.identify_and_verify_card_pipeline

    def _spy_pipeline(*args, **kwargs):
        seen_kwargs["front_id_crop_img"] = kwargs.get("front_id_crop_img")
        seen_kwargs["back_id_crop_img"] = kwargs.get("back_id_crop_img")
        return orig_pipeline(*args, **kwargs)

    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _spy_pipeline)

    out_dir, man_df = bp.process_scan_batch(
        batch_name="CropWireBatch",
        source_folder=src_dir,
        root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base"},
        print_run_map={},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        auto_split_flatbed=False,
        apply_uniform_crop=False,
    )
    assert len(man_df) == 1
    assert seen_kwargs["front_id_crop_img"] is prep_front_crop
    assert seen_kwargs["back_id_crop_img"] is prep_back_crop
    assert man_df.iloc[0]["Subset_Parallel"] == "Yellow"

    # Saved front & back upright images on disk must preserve the original full-frame dimensions untouched
    with Image.open(out_dir / str(man_df.iloc[0]["Front_File"])) as saved_f:
        assert saved_f.size == prep_front_pil.size
    with Image.open(out_dir / str(man_df.iloc[0]["Back_File"])) as saved_b:
        assert saved_b.size == prep_back_pil.size


def _render_parallel_card_local(
    player_seed: int,
    parallel_style: str,
    scan_seed: int = 0,
    h: int = 280,
    w: int = 200,
    border_frac: float = 0.14,
) -> np.ndarray:
    """Self-contained synthetic parallel card renderer (avoids importing `tests.*`)."""
    import cv2

    rng_p = np.random.default_rng(10_000 + player_seed * 97)
    img = np.zeros((h, w, 3), dtype=np.uint8)
    bg_top = rng_p.integers(35, 225, size=3, dtype=np.int32)
    bg_bot = rng_p.integers(35, 225, size=3, dtype=np.int32)
    t_y = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    img[:, :, :] = np.clip(bg_top * (1.0 - t_y) + bg_bot * t_y, 0, 255).astype(np.uint8)
    stripe_color = tuple(int(x) for x in rng_p.integers(25, 235, size=3))
    offset = int(rng_p.integers(-30, 30))
    cv2.line(img, (20, 60 + offset), (w - 20, 140 - offset), stripe_color, 8)
    cv2.line(img, (20, 170 - offset), (w - 20, 95 + offset), stripe_color, 5)
    jersey_color = tuple(int(x) for x in rng_p.integers(20, 240, size=3))
    cap_color = tuple(int(x) for x in rng_p.integers(20, 240, size=3))
    cx = w // 2 + int(rng_p.integers(-18, 19))
    cy = int(h * 0.46) + int(rng_p.integers(-12, 13))
    cv2.ellipse(img, (cx, cy + 52), (42, 58), 0, 0, 360, jersey_color, -1)
    accent = tuple(int(255 - x) for x in jersey_color)
    cv2.rectangle(img, (cx - 14, cy + 32), (cx + 14, cy + 68), accent, -1)
    cv2.circle(img, (cx, cy - 12), 20, (210, 168, 140), -1)
    cv2.ellipse(img, (cx, cy - 24), (21, 12), 0, 180, 360, cap_color, -1)
    bat_dx = int(rng_p.integers(-45, 46))
    cv2.line(img, (cx + 15, cy + 35), (cx + 15 + bat_dx, cy - 40), (165, 118, 68), 6)
    banner_color = tuple(int(x) for x in rng_p.integers(15, 220, size=3))
    cv2.rectangle(img, (30, h - 58), (w - 30, h - 36), banner_color, -1)

    rng = np.random.default_rng(50_000 + player_seed * 131 + scan_seed * 7919)
    card = img.astype(np.float32)
    bx = max(8, int(round(w * border_frac)))
    by = max(10, int(round(h * border_frac)))
    border_mask = np.ones((h, w), dtype=bool)
    border_mask[by : h - by, bx : w - bx] = False

    yy, xx = np.meshgrid(
        np.linspace(0.0, 1.0, h, dtype=np.float32),
        np.linspace(0.0, 1.0, w, dtype=np.float32),
        indexing="ij",
    )
    border_canvas = np.zeros((h, w, 3), dtype=np.float32)
    style_low = parallel_style.strip().lower()
    if style_low == "base":
        border_canvas[:, :, 0] = 242.0
        border_canvas[:, :, 1] = 240.0
        border_canvas[:, :, 2] = 235.0
        border_canvas += rng.normal(0.0, 0.8, size=(h, w, 3)).astype(np.float32)
    elif style_low == "orange rainbow foil":
        base_rgb = np.array([234.0, 118.0, 26.0], dtype=np.float32)
        phase = 2.0 * np.pi * (1.8 * xx + 1.4 * yy) + float(rng.uniform(-0.15, 0.15))
        spec_band = 18.0 * np.cos(2.0 * np.pi * (1.2 * xx - 0.9 * yy))
        border_canvas[:, :, 0] = base_rgb[0] + 22.0 * np.sin(phase) + spec_band
        border_canvas[:, :, 1] = base_rgb[1] + 28.0 * np.sin(phase + 2.094) + 0.8 * spec_band
        border_canvas[:, :, 2] = base_rgb[2] + 34.0 * np.sin(phase + 4.188) + 0.5 * spec_band
    elif style_low == "black sandglitter":
        border_canvas[:, :, :] = np.array([24.0, 24.0, 28.0], dtype=np.float32)
        grain = rng.normal(0.0, 10.0, size=(h, w, 1)).astype(np.float32)
        sparkle = rng.uniform(55.0, 145.0, size=(h, w, 1)).astype(np.float32) * (rng.random((h, w, 1)) < 0.16)
        pit = -rng.uniform(12.0, 22.0, size=(h, w, 1)).astype(np.float32) * (rng.random((h, w, 1)) < 0.08)
        border_canvas = border_canvas + grain + sparkle + pit
    elif style_low == "orange sandglitter":
        border_canvas[:, :, :] = np.array([234.0, 118.0, 26.0], dtype=np.float32)
        grain = rng.normal(0.0, 10.0, size=(h, w, 1)).astype(np.float32)
        sparkle = rng.uniform(45.0, 115.0, size=(h, w, 1)).astype(np.float32) * (rng.random((h, w, 1)) < 0.16)
        pit = -rng.uniform(35.0, 75.0, size=(h, w, 1)).astype(np.float32) * (rng.random((h, w, 1)) < 0.12)
        border_canvas = border_canvas + grain + sparkle + pit
    else:
        raise ValueError(f"Unsupported style: {parallel_style}")

    card[border_mask] = border_canvas[border_mask]
    if scan_seed != 0:
        card += rng.normal(0.0, 1.5, size=(h, w, 3)).astype(np.float32)
    return np.clip(np.round(card), 0, 255).astype(np.uint8)


def test_darkened_desaturated_orange_sandglitter_calibrates_and_self_corrects(tmp_path, monkeypatch):
    """A darkened/desaturated scanned Orange Sandglitter card is interior-calibrated against Player A's
    Base reference (interior_margin=0.15) and self-corrects from Base -> Orange Sandglitter via
    verify_and_correct_parallel_match (both with and without a lazily-loaded LocalScannerPrototypeBank)."""
    import cv2
    import Core.color_calibration as cc
    from Core.parallel_inference import PatchEmbeddingExtractor
    _render_parallel_card = _render_parallel_card_local

    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", tmp_path / "RefLib")
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", tmp_path / "Reviewed")
    proto_dir = tmp_path / "ProtoBank"
    monkeypatch.setattr(vg, "SCANNER_PROTOTYPES_DIR", proto_dir)
    vg._LAZY_PROTO_BANK_CACHE.clear()

    set_name = "2026 Topps Baseball"
    s_key = vg.canonical_set_key(set_name)

    def _save_card(name: str, arr: np.ndarray) -> str:
        p = tmp_path / f"{name}.jpg"
        Image.fromarray(arr).save(p, format="JPEG", quality=96)
        return str(p)

    # Player A (card "10") has Base, Orange Rainbow Foil, Black Sandglitter (NO Orange Sandglitter ref!)
    p_a_base = _save_card("A_base", _render_parallel_card(1, "Base", scan_seed=1))
    p_a_orf = _save_card("A_orf", _render_parallel_card(1, "Orange Rainbow Foil", scan_seed=2))
    p_a_bsg = _save_card("A_bsg", _render_parallel_card(1, "Black Sandglitter", scan_seed=3))

    base_cards = {"10": [{"front_path": p_a_base, "back_path": ""}]}
    osg_cards = {}
    for idx, cnum in enumerate(["11", "12", "13", "14"], start=2):
        base_cards[cnum] = [{"front_path": _save_card(f"P{cnum}_base", _render_parallel_card(idx, "Base", scan_seed=10 + idx)), "back_path": ""}]
        osg_cards[cnum] = [{"front_path": _save_card(f"P{cnum}_osg", _render_parallel_card(idx, "Orange Sandglitter", scan_seed=20 + idx)), "back_path": ""}]

    tmpl_cat = {
        s_key: {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": base_cards},
            "Orange Rainbow Foil": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": p_a_orf, "back_path": ""}]}},
            "Black Sandglitter": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": p_a_bsg, "back_path": ""}]}},
            "Orange Sandglitter": {"front_vecs": [], "back_vecs": [], "cards": osg_cards},
        }
    }

    # Strongly darkened & desaturated scan of Player A's Orange Sandglitter card in CIELAB
    clean_query = _render_parallel_card(1, "Orange Sandglitter", scan_seed=99)
    lab = cv2.cvtColor(clean_query.astype(np.float32) / 255.0, cv2.COLOR_RGB2LAB)
    lab[:, :, 0] = np.clip(lab[:, :, 0] * 0.62 - 8.0, 0.0, 100.0)
    lab[:, :, 1] = np.clip(lab[:, :, 1] * 0.58, -127.0, 127.0)
    lab[:, :, 2] = np.clip(lab[:, :, 2] * 0.58, -127.0, 127.0)
    dark_query = np.clip(np.round(cv2.cvtColor(lab, cv2.COLOR_LAB2RGB) * 255.0), 0, 255).astype(np.uint8)

    cal_calls: list[dict] = []
    orig_cal = cc.calibrate_scan_to_reference

    def _spy_calibrate(warped_scan, base_ref, interior_margin=0.15, return_stats=False):
        cal_calls.append({"interior_margin": interior_margin, "base_shape": tuple(np.asarray(base_ref).shape)})
        return orig_cal(warped_scan, base_ref, interior_margin=interior_margin, return_stats=return_stats)

    monkeypatch.setattr(cc, "calibrate_scan_to_reference", _spy_calibrate)

    # Pass 1: No prototypes on disk -> lazy bank returns None, interior calibration restores color & self-corrects
    res_no_proto = vg.verify_and_correct_parallel_match(
        front_img=Image.fromarray(dark_query),
        front_box=(0, 0, dark_query.shape[1], dark_query.shape[0]),
        back_img=None,
        back_box=None,
        set_name=set_name,
        card_number="10",
        current_subset="Base",
        valid_subsets=["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"],
        ordinary_roots={"Base"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        front_id_crop_img=dark_query,
    )
    assert len(cal_calls) >= 1
    assert cal_calls[0]["interior_margin"] == 0.15
    assert res_no_proto["subset"] == "Orange Sandglitter", f"Unexpected winner without prototypes: {res_no_proto}"
    assert res_no_proto["self_corrected"] is True

    # Pass 2: Seed LocalScannerPrototypeBank on disk -> lazy loader picks it up automatically & still self-corrects
    ext = PatchEmbeddingExtractor(prefer_gpu=False, auto_discover_model=False)
    bank = cc.LocalScannerPrototypeBank(storage_dir=proto_dir)
    for p_seed in (2, 3, 4):
        peer_card = _render_parallel_card(p_seed, "Orange Sandglitter", scan_seed=40 + p_seed)
        _, b_grid, _ = ext.extract(peer_card)
        bank.record_confirmed_card(
            set_name=set_name,
            subset_name="Orange Sandglitter",
            scanner_source="epson_v600",
            border_embedding=ext.pool_border_embedding(b_grid),
            card_rgb=peer_card,
            auto_save=True,
        )

    lazy_bank = vg._get_lazy_scanner_prototype_bank()
    assert lazy_bank is not None and len(lazy_bank) == 1

    res_with_proto = vg.verify_and_correct_parallel_match(
        front_img=Image.fromarray(dark_query),
        front_box=(0, 0, dark_query.shape[1], dark_query.shape[0]),
        back_img=None,
        back_box=None,
        set_name=set_name,
        card_number="10",
        current_subset="Base",
        valid_subsets=["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"],
        ordinary_roots={"Base"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        front_id_crop_img=dark_query,
        scanner_source="epson_v600",
    )
    assert res_with_proto["subset"] == "Orange Sandglitter", f"Unexpected winner with prototypes: {res_with_proto}"
    assert res_with_proto["self_corrected"] is True

