from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw

import Core.batch_processor as bp
import Core.config as cfg
import Core.database as db
from Core.parallel_inference import (
    classify_subset_size_family,
    decompose_parallel_name,
    disambiguate_mini_back_variation,
    filter_candidates_by_card_size,
    load_parallel_taxonomy,
)


def _make_synthetic_back(style: str, size: tuple[int, int] = (180, 300)) -> Image.Image:
    """Creates visually distinct synthetic Mini back images for deterministic offline testing."""
    w, h = size
    if style == "mini_base":
        img = Image.new("RGB", (w, h), (236, 238, 240))
        draw = ImageDraw.Draw(img)
        draw.rectangle([10, 10, w - 10, h - 10], outline=(40, 40, 45), width=4)
        draw.rectangle([20, 20, 70, 52], fill=(30, 60, 140))  # top card number box
        for y in range(90, h - 30, 18):
            draw.line([(20, y), (w - 20, y)], fill=(80, 80, 90), width=2)
        return img
    if style == "mini_ag_back":
        img = Image.new("RGB", (w, h), (225, 198, 138))  # warm cream/vintage A&G ad back
        draw = ImageDraw.Draw(img)
        draw.rectangle([8, 8, w - 8, h - 8], outline=(110, 75, 25), width=6)
        draw.ellipse([30, 60, w - 30, h - 60], fill=(185, 145, 72), outline=(85, 50, 15), width=5)
        return img
    if style == "mini_brooklyn_back":
        img = Image.new("RGB", (w, h), (195, 52, 48))  # distinctive red-crimson Brooklyn back
        draw = ImageDraw.Draw(img)
        draw.rectangle([12, 12, w - 12, h - 12], outline=(245, 225, 210), width=5)
        draw.rectangle([24, h // 2 - 28, w - 24, h // 2 + 28], fill=(120, 24, 24))
        return img
    if style == "mini_no_number":
        img = Image.new("RGB", (w, h), (205, 224, 212))  # pale sage-green back without number box
        draw = ImageDraw.Draw(img)
        draw.rectangle([10, 10, w - 10, h - 10], outline=(45, 95, 65), width=5)
        draw.polygon([(w // 2, 45), (w - 30, h // 2), (w // 2, h - 45), (30, h // 2)], fill=(70, 135, 95))
        return img
    raise ValueError(f"Unknown style: {style}")


# ==============================================================================
# 1. TAXONOMY & SIZE-FAMILY CLASSIFICATION TESTS
# ==============================================================================
@pytest.mark.parametrize(
    "subset_name,set_name,expected",
    [
        ("Mini", "2025 Topps Allen & Ginter", "mini"),
        ("Mini A&G Back", "2025 Topps Allen & Ginter", "mini"),
        ("Mini Brooklyn Back", "2025 Topps Allen & Ginter", "mini"),
        ("Mini No Number", "2025 Topps Allen & Ginter", "mini"),
        ("Mini Gold Border", "2025 Topps Allen & Ginter", "mini"),
        ("Mini Black Border", "2025 Topps Allen & Ginter", "mini"),
        ("Chrome Mini", "2025 Topps Allen & Ginter Chrome", "mini"),
        ("Tobacco", "2024 Topps 206", "mini"),
        ("Base", "2024 Topps 206", "mini"),
        ("T206 Piedmont", "1909 T206", "mini"),
        # Framed minis, rip cards & full-size cards -> standard
        ("Framed Mini Relics", "2025 Topps Allen & Ginter", "standard"),
        ("Framed Mini Autographs", "2025 Topps Allen & Ginter", "standard"),
        ("Framed Silk", "2025 Topps Allen & Ginter", "standard"),
        ("Framed Cloth", "2025 Topps Allen & Ginter", "standard"),
        ("Rip Card", "2025 Topps Allen & Ginter", "standard"),
        ("Full-Size Relics", "2025 Topps Allen & Ginter", "standard"),
        # Oversized / 5x7 / Boxloader / Jumbo -> oversized
        ("Oversized", "2025 Topps Baseball", "oversized"),
        ("5x7 Base", "2025 Topps Baseball", "oversized"),
        ('5"x7" Boxloader', "2025 Topps Allen & Ginter", "oversized"),
        ("5 x 7 Gold", "2025 Topps Baseball", "oversized"),
        ("Boxloader", "2025 Topps Allen & Ginter", "oversized"),
        ("Box Topper", "2025 Topps Heritage", "oversized"),
        ("Boxtopper", "2025 Topps Heritage", "oversized"),
        ("Jumbo Patch", "2025 Topps Series 1", "oversized"),
        # Default standard
        ("Base", "2025 Topps Allen & Ginter", "standard"),
        ("Refractor", "2025 Topps Chrome", "standard"),
        ("Gold Foil", "2025 Topps Series 1", "standard"),
    ],
)
def test_classify_subset_size_family(subset_name: str, set_name: str, expected: str):
    assert classify_subset_size_family(subset_name, set_name) == expected


def test_parallel_taxonomy_mini_gold_and_black_borders():
    tax = load_parallel_taxonomy()
    gold_syns = [s.lower() for s in tax["colors"]["gold"]["synonyms"]]
    black_syns = [s.lower() for s in tax["colors"]["black"]["synonyms"]]
    assert "mini gold border" in gold_syns
    assert "gold border" in gold_syns
    assert "mini black border" in black_syns
    assert "black border" in black_syns

    m_gold = decompose_parallel_name("Mini Gold Border", taxonomy=tax)
    assert m_gold.color == "gold"
    assert m_gold.is_base is False
    assert m_gold.color_matched is True

    m_black = decompose_parallel_name("Mini Black Border", taxonomy=tax)
    assert m_black.color == "black"
    assert m_black.is_base is False
    assert m_black.color_matched is True


# ==============================================================================
# 2. CARD-SIZE CANDIDATE FILTERING TESTS
# ==============================================================================
def test_filter_candidates_by_card_size_dataframe_and_lists():
    df = pd.DataFrame(
        [
            {"Set": "2025 Topps Allen & Ginter", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge"},
            {"Set": "2025 Topps Allen & Ginter", "Subset": "Framed Mini Relics", "Card Number": "1", "Player": "Aaron Judge"},
            {"Set": "2025 Topps Allen & Ginter", "Subset": "Mini", "Card Number": "1", "Player": "Aaron Judge"},
            {"Set": "2025 Topps Allen & Ginter", "Subset": "Mini A&G Back", "Card Number": "1", "Player": "Aaron Judge"},
            {"Set": "2025 Topps Allen & Ginter", "Subset": '5"x7" Boxloader', "Card Number": "1", "Player": "Aaron Judge"},
        ]
    )

    # Explicit override mini always restricts to Mini-only (Base excluded) even with low confidence
    mini_df = filter_candidates_by_card_size(df, "mini", size_confidence=0.20, explicit_override=True)
    assert set(mini_df["Subset"]) == {"Mini", "Mini A&G Back"}

    # Auto mode filters when confidence >= 0.75
    auto_high = filter_candidates_by_card_size(df, "mini", size_confidence=0.75, explicit_override=False)
    assert set(auto_high["Subset"]) == {"Mini", "Mini A&G Back"}

    # Auto mode does NOT filter when confidence < 0.75
    auto_low = filter_candidates_by_card_size(df, "mini", size_confidence=0.74, explicit_override=False)
    assert len(auto_low) == len(df)

    # Standard excludes Mini-only and Oversized-only, keeps Base and Framed Mini
    std_df = filter_candidates_by_card_size(df, "standard", size_confidence=0.90, explicit_override=False)
    assert set(std_df["Subset"]) == {"Base", "Framed Mini Relics"}

    # Oversized restricts to Oversized 5"x7" Boxloader
    ov_df = filter_candidates_by_card_size(df, "oversized", size_confidence=0.92, explicit_override=False)
    assert set(ov_df["Subset"]) == {'5"x7" Boxloader'}

    # List of subset strings
    subs = ["Base", "Mini", "Mini Gold Border", "Oversized 5x7"]
    assert filter_candidates_by_card_size(subs, "mini", explicit_override=True) == ["Mini", "Mini Gold Border"]
    assert filter_candidates_by_card_size(subs, "standard", explicit_override=True) == ["Base"]
    assert filter_candidates_by_card_size(subs, "oversized", explicit_override=True) == ["Oversized 5x7"]

    # List of dicts
    dicts = [{"Subset": "Base", "Set": "2025 A&G"}, {"Subset": "Mini Brooklyn Back", "Set": "2025 A&G"}]
    assert [d["Subset"] for d in filter_candidates_by_card_size(dicts, "mini", explicit_override=True)] == [
        "Mini Brooklyn Back"
    ]

    # Fallback when no matching size family exists in pool
    base_only = ["Base", "Refractor"]
    assert filter_candidates_by_card_size(base_only, "mini", explicit_override=True) == base_only


# ==============================================================================
# 3. MINI BACK-IMAGE VARIATION DISAMBIGUATION TESTS
# ==============================================================================
def test_disambiguate_mini_back_variation_with_templates(tmp_path: Path):
    set_name = "2025 Topps Allen & Ginter"
    s_key = cfg.canonical_set_key(set_name)

    styles = {
        "Mini": "mini_base",
        "Mini A&G Back": "mini_ag_back",
        "Mini Brooklyn Back": "mini_brooklyn_back",
        "Mini No Number": "mini_no_number",
    }

    template_catalog: dict = {s_key: {}}
    for sub, st_name in styles.items():
        p = tmp_path / f"{st_name}.png"
        _make_synthetic_back(st_name).save(p)
        template_catalog[s_key][sub] = {
            "cards": {
                "1": [{"front_path": "", "back_path": str(p)}],
            }
        }

    candidates = list(styles.keys())
    for expected_sub, st_name in styles.items():
        # Query with slight brightness perturbation to mimic real scan variance
        query_arr = np.asarray(_make_synthetic_back(st_name), dtype=np.int16)
        query_arr = np.clip(query_arr + 4, 0, 255).astype(np.uint8)
        query_img = Image.fromarray(query_arr, mode="RGB")

        res = disambiguate_mini_back_variation(
            query_img,
            candidates,
            template_catalog=template_catalog,
            set_name=set_name,
            card_number="1",
        )
        assert res["used_back_templates"] is True
        assert res["best_subset"] == expected_sub
        assert res["confidence"] >= 0.55
        assert set(res["scores"].keys()) == set(candidates)
        assert res["scores"][expected_sub] == max(res["scores"].values())


def test_disambiguate_mini_back_variation_no_templates_fallback():
    query_img = _make_synthetic_back("mini_brooklyn_back")
    res = disambiguate_mini_back_variation(
        query_img,
        ["Mini", "Mini A&G Back", "Mini Brooklyn Back", "Mini No Number"],
        template_catalog=None,
    )
    assert res["used_back_templates"] is False
    assert res["best_subset"] == "Mini Brooklyn Back"
    assert 0.0 <= res["confidence"] <= 0.65


# ==============================================================================
# 4. BATCH INGEST + RAW ORIGINALS + COMMIT PRESERVATION TESTS
# ==============================================================================
def _patch_isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    batches_dir = tmp_path / "Batches"
    reviewed_dir = tmp_path / "_My_Collection"
    input_dir = tmp_path / "Incoming_Scans"
    archive_scans_dir = tmp_path / "Archive" / "Raw_Scans"
    archive_batches_dir = tmp_path / "Archive" / "Committed_Batches"
    inv_dir = tmp_path / "Data"
    inv_file = inv_dir / "Inventory.csv"
    logs_dir = tmp_path / "Logs"
    diag_dir = tmp_path / "Cache" / "Grading_Diagnostics"

    for d in (batches_dir, reviewed_dir, input_dir, archive_scans_dir, archive_batches_dir, inv_dir, logs_dir, diag_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Patch Core.config
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "ARCHIVE_SCAN_PATH", archive_scans_dir)
    monkeypatch.setattr(cfg, "PROCESSED_ARCHIVE_DIR", archive_batches_dir)
    monkeypatch.setattr(cfg, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir, raising=False)
    monkeypatch.setattr(cfg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir, raising=False)

    # Patch Core.batch_processor imported constants
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", input_dir)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)

    # Patch Core.database imported constants
    monkeypatch.setattr(db, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(db, "INPUT_PATH", input_dir)
    monkeypatch.setattr(db, "ARCHIVE_SCAN_PATH", archive_scans_dir)
    monkeypatch.setattr(db, "PROCESSED_ARCHIVE_DIR", archive_batches_dir)
    monkeypatch.setattr(db, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", logs_dir / "job_log.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", logs_dir / "legacy_log.log")
    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", logs_dir / "job_state.json")
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    return {
        "batches_dir": batches_dir,
        "reviewed_dir": reviewed_dir,
        "input_dir": input_dir,
        "inv_file": inv_file,
        "diag_dir": diag_dir,
    }


def test_batch_ingest_mini_filtering_disambiguation_and_raw_originals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import Core.vision_grader as vg

    env = _patch_isolated_env(monkeypatch, tmp_path)
    src_folder = env["input_dir"] / "MiniBatch01"
    src_folder.mkdir(parents=True, exist_ok=True)

    # Create raw Front & Back scans (with distinct raw size 300x500)
    raw_front = Image.new("RGB", (300, 500), (220, 215, 200))
    raw_back = _make_synthetic_back("mini_ag_back", size=(300, 500))
    front_path = src_folder / "card_0001.png"
    back_path = src_folder / "card_0002.png"
    raw_front.save(front_path)
    raw_back.save(back_path)

    # Build back templates for Mini vs Mini A&G Back vs Mini Brooklyn Back
    set_name = "2025 Topps Allen & Ginter"
    s_key = cfg.canonical_set_key(set_name)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    tmpl_paths = {}
    for sub, st in (
        ("Mini", "mini_base"),
        ("Mini A&G Back", "mini_ag_back"),
        ("Mini Brooklyn Back", "mini_brooklyn_back"),
    ):
        p = tmpl_dir / f"{st}.png"
        _make_synthetic_back(st, size=(180, 300)).save(p)
        tmpl_paths[sub] = str(p)

    template_catalog = {
        s_key: {
            sub: {"cards": {"1": [{"front_path": "", "back_path": p}]}}
            for sub, p in tmpl_paths.items()
        }
    }

    root_df = pd.DataFrame(
        [
            {
                "Set": set_name,
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": "1",
                "norm_player": "aaron judge",
                "norm_team": "yankees",
            },
            {
                "Set": set_name,
                "Subset": "Mini",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": "1",
                "norm_player": "aaron judge",
                "norm_team": "yankees",
            },
        ]
    )
    parallels_map = {
        (set_name, "1", "aaron judge"): ["Base", "Mini", "Mini A&G Back", "Mini Brooklyn Back"],
    }

    captured_root_subsets: list[list[str]] = []
    captured_valid_subsets: list[list[str]] = []

    def _fake_preprocess(front_raw_im, back_raw_im, **kwargs):
        return SimpleNamespace(
            front_upright_img=front_raw_im.copy(),
            back_upright_img=back_raw_im.copy(),
            front_id_crop_img=None,
            back_id_crop_img=None,
            front_box_px=(20, 20, 280, 480),
            back_box_px=(20, 20, 280, 480),
            ocr_bundle={"full_lines": ["1", "Aaron Judge"]},
            batch_geometry={"front": {}, "back": {}},
            back_rotation_cw=0,
            pre_cnum="1",
        )

    def _fake_identify(**kwargs):
        rdf = kwargs["active_root_df"]
        pmap = kwargs["parallels_map"]
        captured_root_subsets.append(rdf["Subset"].tolist())
        v_subs = list(pmap.get((set_name, "1", "aaron judge"), ["Mini"]))
        captured_valid_subsets.append(v_subs)
        return {
            "Set": set_name,
            "Card_Number": "1",
            "Player": "Aaron Judge",
            "Team": "Yankees",
            "Attributes": "",
            "Subset": "Mini",
            "valid_subsets": v_subs,
            "OCR_Confidence": 210,
            "OCR_Signals": "TestLock",
            "Template_Similarity": 0.91,
            "Top_3_Template_Candidates": "Mini (0.91)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
        }

    def _fake_pregrade(*args, **kwargs):
        return {
            "Centering_LR": "50/50",
            "Centering_TB": "50/50",
            "Sub_Centering": "10.0",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Grading_Notes": "Synthetic test",
        }

    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _fake_preprocess, raising=False)
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_identify)
    monkeypatch.setattr(vg, "estimate_card_pregrade", _fake_pregrade)
    monkeypatch.setattr(vg, "build_corners_inspection_sheet", lambda f, b, **kw: Image.new("RGB", (64, 64), (200, 200, 200)))
    monkeypatch.setattr(vg, "get_grading_diagnostics_path", lambda **kw: env["diag_dir"] / "diag.json")
    monkeypatch.setattr(vg, "_flush_border_sig_cache", lambda force=True: None)

    # Simulate a uniform crop helper that produces a slightly smaller working crop (260x440)
    def _fake_uniform_crop(im: Image.Image, card_size: str = "standard", outer_card_rect=None, margin_ratio: float = 0.055):
        return im.crop((20, 30, 280, 470)), {"card_size": card_size, "cropped": True}

    monkeypatch.setattr(
        bp,
        "_resolve_deskew_crop_helpers",
        lambda: (None, None, _fake_uniform_crop),
    )

    out_dir, manifest_df = bp.process_scan_batch(
        batch_name="MiniBatch01",
        source_folder=src_folder,
        root_df=root_df,
        parallels_map=parallels_map,
        template_catalog=template_catalog,
        card_size="mini",
        apply_uniform_crop=True,
    )

    # 1. Base was filtered out before identification
    assert captured_root_subsets == [["Mini"]]
    assert "Base" not in captured_valid_subsets[0]
    assert set(captured_valid_subsets[0]) == {"Mini", "Mini A&G Back", "Mini Brooklyn Back"}

    # 2. Back-image disambiguation selected "Mini A&G Back"
    assert len(manifest_df) == 1
    row = manifest_df.iloc[0]
    assert row["Subset_Parallel"] == "Mini A&G Back"
    assert row["Card_Size"] == "mini"

    # 3. Manifest CSV and batch_geometry_manifest.json both record Card_Size="mini"
    disk_df = pd.read_csv(out_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert disk_df.iloc[0]["Card_Size"] == "mini"

    geom_data = json.loads((out_dir / "batch_geometry_manifest.json").read_text(encoding="utf-8"))
    sku = row["SKU"]
    assert geom_data[sku]["card_size"] == "mini"
    assert geom_data[sku]["Card_Size"] == "mini"
    assert geom_data[sku]["mini_back_disambiguation"]["best_subset"] == "Mini A&G Back"

    # 4. Working images are cropped (260x440), while _Raw_Originals/ preserves untouched raw scans (300x500)
    f_fname = row["Front_File"]
    b_fname = row["Back_File"]
    with Image.open(out_dir / f_fname) as wf:
        assert wf.size == (260, 440)
    with Image.open(out_dir / b_fname) as wb:
        assert wb.size == (260, 440)

    import Core.image_deskew as ideskew
    assert not (out_dir / "_Raw_Originals").exists()
    raw_f_path = ideskew.get_raw_original_path(out_dir / f_fname)
    raw_b_path = ideskew.get_raw_original_path(out_dir / b_fname)
    assert raw_f_path.exists()
    assert raw_b_path.exists()
    with Image.open(raw_f_path) as rf:
        assert rf.size == (300, 500)
    with Image.open(raw_b_path) as rb:
        assert rb.size == (300, 500)

    # 5. _save_raw_original_once never overwrites an existing backup
    sentinel = Image.new("RGB", (50, 50), (0, 0, 0))
    bp._save_raw_original_once(sentinel, out_dir / f_fname, ".png")
    with Image.open(raw_f_path) as rf2:
        assert rf2.size == (300, 500)


def test_commit_v2_and_v1_preserve_raw_originals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    env = _patch_isolated_env(monkeypatch, tmp_path)
    set_name = "2025 Topps Allen & Ginter"

    # --- Test commit_batch_to_inventory_v2 (move_images_and_archive=True) ---
    batch_v2 = env["batches_dir"] / "CommitV2Batch"
    (batch_v2 / "_Raw_Originals").mkdir(parents=True, exist_ok=True)
    f_name, b_name, c_name = cfg.build_card_image_filenames(
        set_name, "Mini A&G Back", "1", "Aaron Judge", "1000001", ext=".png"
    )
    Image.new("RGB", (260, 440), (180, 180, 180)).save(batch_v2 / f_name)
    Image.new("RGB", (260, 440), (190, 170, 130)).save(batch_v2 / b_name)
    Image.new("RGB", (64, 64), (200, 200, 200)).save(batch_v2 / c_name)
    Image.new("RGB", (320, 520), (220, 215, 200)).save(batch_v2 / "_Raw_Originals" / f_name)
    Image.new("RGB", (320, 520), (225, 198, 138)).save(batch_v2 / "_Raw_Originals" / b_name)

    man_cols = list(cfg.BATCH_MANIFEST_COLUMNS) + ["Card_Size"]
    row_v2 = {col: "" for col in man_cols}
    row_v2.update(
        {
            "Scan_Order": "1",
            "SKU": "1000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": set_name,
            "Subset_Parallel": "Mini A&G Back",
            "Card_Number": "#1",
            "Player": "Aaron Judge",
            "Team": "Yankees",
            "Copy_Number": "1",
            "Front_File": f_name,
            "Back_File": b_name,
            "Corners_File": c_name,
            "Source_Batch": "CommitV2Batch",
            "Card_Size": "mini",
        }
    )
    pd.DataFrame([row_v2], columns=man_cols).to_csv(
        batch_v2 / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
    )

    res_v2 = db.commit_batch_to_inventory_v2(
        batch_v2,
        move_images_and_archive=True,
        recalculate_sales_strategy=False,
    )
    assert res_v2["success"] is True
    assert res_v2["committed_cards"] == 1

    import Core.image_deskew as ideskew
    dest_set_dir = env["reviewed_dir"] / cfg.sanitize_filename_part(set_name)
    assert (dest_set_dir / f_name).exists()
    assert (dest_set_dir / b_name).exists()
    assert not (dest_set_dir / "_Raw_Originals").exists()
    raw_inv_f = ideskew.get_raw_original_path(dest_set_dir / f_name)
    raw_inv_b = ideskew.get_raw_original_path(dest_set_dir / b_name)
    assert raw_inv_f.exists()
    assert raw_inv_b.exists()
    with Image.open(raw_inv_f) as rf_inv:
        assert rf_inv.size == (320, 520)

    # --- Test commit_batch_to_inventory (v1) with _Raw_Originals present ---
    batch_v1 = env["batches_dir"] / "CommitV1Batch"
    (batch_v1 / "_Raw_Originals").mkdir(parents=True, exist_ok=True)
    f1, b1, c1 = cfg.build_card_image_filenames(
        set_name, "Mini", "2", "Shohei Ohtani", "1000002", ext=".png"
    )
    Image.new("RGB", (260, 440), (180, 180, 180)).save(batch_v1 / f1)
    Image.new("RGB", (260, 440), (190, 190, 190)).save(batch_v1 / b1)
    Image.new("RGB", (64, 64), (200, 200, 200)).save(batch_v1 / c1)
    Image.new("RGB", (310, 510), (210, 210, 210)).save(batch_v1 / "_Raw_Originals" / f1)
    Image.new("RGB", (310, 510), (215, 215, 215)).save(batch_v1 / "_Raw_Originals" / b1)

    row_v1 = {col: "" for col in man_cols}
    row_v1.update(
        {
            "Scan_Order": "1",
            "SKU": "1000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": set_name,
            "Subset_Parallel": "Mini",
            "Card_Number": "#2",
            "Player": "Shohei Ohtani",
            "Team": "Dodgers",
            "Copy_Number": "1",
            "Front_File": f1,
            "Back_File": b1,
            "Corners_File": c1,
            "Source_Batch": "CommitV1Batch",
            "Card_Size": "mini",
        }
    )
    pd.DataFrame([row_v1], columns=man_cols).to_csv(
        batch_v1 / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
    )

    # Stub load_master_checklist so v1 commit stays 100% isolated offline
    monkeypatch.setattr(db, "load_master_checklist", lambda *a, **kw: pd.DataFrame())
    res_v1 = db.commit_batch_to_inventory(
        batch_v1,
        move_images_and_archive=True,
        recalculate_sales_strategy=False,
    )
    assert res_v1["committed_cards"] == 1
    raw_v1_f = ideskew.get_raw_original_path(dest_set_dir / f1)
    raw_v1_b = ideskew.get_raw_original_path(dest_set_dir / b1)
    assert raw_v1_f.exists()
    assert raw_v1_b.exists()
    with Image.open(raw_v1_f) as rf_v1:
        assert rf_v1.size == (310, 510)

    # --- Test commit_batch_to_inventory_v2 succeeds cleanly when _Raw_Originals is absent ---
    batch_no_raw = env["batches_dir"] / "CommitNoRawBatch"
    batch_no_raw.mkdir(parents=True, exist_ok=True)
    f3, b3, c3 = cfg.build_card_image_filenames(
        set_name, "Base", "3", "Mike Trout", "1000003", ext=".jpg"
    )
    Image.new("RGB", (250, 350), (200, 200, 200)).save(batch_no_raw / f3)
    Image.new("RGB", (250, 350), (205, 205, 205)).save(batch_no_raw / b3)
    Image.new("RGB", (64, 64), (200, 200, 200)).save(batch_no_raw / c3)

    row_v3 = {col: "" for col in man_cols}
    row_v3.update(
        {
            "Scan_Order": "1",
            "SKU": "1000003",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": set_name,
            "Subset_Parallel": "Base",
            "Card_Number": "#3",
            "Player": "Mike Trout",
            "Team": "Angels",
            "Copy_Number": "1",
            "Front_File": f3,
            "Back_File": b3,
            "Corners_File": c3,
            "Source_Batch": "CommitNoRawBatch",
            "Card_Size": "standard",
        }
    )
    pd.DataFrame([row_v3], columns=man_cols).to_csv(
        batch_no_raw / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
    )

    res_v3 = db.commit_batch_to_inventory_v2(
        batch_no_raw,
        move_images_and_archive=False,
        recalculate_sales_strategy=False,
    )
    assert res_v3["success"] is True
    assert res_v3["committed_cards"] == 1
    assert (dest_set_dir / f3).exists()
    assert not ideskew.get_raw_original_path(dest_set_dir / f3).exists()
