"""
Isolated offline unit tests for Phase 1 Track 2:
  - PaperStream `_F`/`_B` & compact `F`/`B` document-stem pairing
  - Priority 2 `_1`/`_2` document-stem pairing alongside Priority 3 legacy odd/even
  - Multifeed deletion zero-shift resilience & missing single-side orphan detection
  - `Core/orphan_matcher.py` side hints, `RECOMMENDED_PAPERSTREAM_PATTERN`, and `flip_orphan_side`
  - `Core/batch_processor.py` graded batch ingest (`card_size="graded"`, cert extraction/lookup,
    skipping corner imaging & raw pre-grade estimation while preserving atomic image backups)

All tests run strictly against pytest `tmp_path` with zero live network calls or user-data access.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pandas as pd
import pytest
from PIL import Image

_WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))


def _make_img(
    path: Path,
    *,
    size: tuple[int, int] = (240, 180),
    color: tuple[int, int, int] = (50, 100, 160),
    fmt: str = "PNG",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    im.save(path, format=fmt)
    return path


# ==============================================================================
# 1. PAPERSTREAM _F/_B, COMPACT F/B, CASE-INSENSITIVITY & MULTIFEED GAPS
# ==============================================================================
def test_paperstream_explicit_fb_compact_and_case_insensitivity(tmp_path):
    from Core.batch_processor import pair_scan_folder_inputs

    batch_dir = tmp_path / "PaperStream_FB"
    batch_dir.mkdir()

    # Standard PaperStream _F / _B
    _make_img(batch_dir / "PS_0001_F.png")
    _make_img(batch_dir / "PS_0001_B.png")
    _make_img(batch_dir / "SR_0042_F.png")
    _make_img(batch_dir / "SR_0042_B.png")

    # Compact digit-anchored PaperStream F / B
    _make_img(batch_dir / "PS_0005F.png")
    _make_img(batch_dir / "PS_0005B.png")

    # Case-insensitive mixed forms (separator & compact)
    _make_img(batch_dir / "ps_0006_f.png")
    _make_img(batch_dir / "PS_0006_B.png")
    _make_img(batch_dir / "TL_0007-front.jpg", fmt="JPEG")
    _make_img(batch_dir / "tl_0007-BACK.jpg", fmt="JPEG")
    _make_img(batch_dir / "SR_0008f.png")
    _make_img(batch_dir / "sr_0008B.png")

    # Words ending in F/B NOT preceded by a digit must NOT falsely match compact F/B
    _make_img(batch_dir / "Staff.png")
    _make_img(batch_dir / "Card_Bob.png")

    units, orphans = pair_scan_folder_inputs(batch_dir)
    unit_map = {u.source_key: u for u in units}
    orphan_map = {o.path.name: o.reason for o in orphans}

    assert "PS_0001_F.png+PS_0001_B.png" in unit_map
    assert unit_map["PS_0001_F.png+PS_0001_B.png"].holder_type == "penny_sleeve"
    assert unit_map["PS_0001_F.png+PS_0001_B.png"].numeric_index == 1

    assert "SR_0042_F.png+SR_0042_B.png" in unit_map
    assert unit_map["SR_0042_F.png+SR_0042_B.png"].holder_type == "semi_rigid"
    assert unit_map["SR_0042_F.png+SR_0042_B.png"].numeric_index == 42

    assert "PS_0005F.png+PS_0005B.png" in unit_map
    assert unit_map["PS_0005F.png+PS_0005B.png"].numeric_index == 5

    assert "ps_0006_f.png+PS_0006_B.png" in unit_map
    assert "TL_0007-front.jpg+tl_0007-BACK.jpg" in unit_map
    assert unit_map["TL_0007-front.jpg+tl_0007-BACK.jpg"].holder_type == "toploader"
    assert "SR_0008f.png+sr_0008B.png" in unit_map

    # Non-digit words ending in f/b remain unrecognized single images
    assert orphan_map.get("Staff.png") == "unrecognized_single_image_naming"
    assert orphan_map.get("Card_Bob.png") == "unrecognized_single_image_naming"
    assert len(units) == 6
    assert len(orphans) == 2


def test_paperstream_deleted_multifeed_gap_has_zero_shift(tmp_path):
    from Core.batch_processor import pair_scan_folder_inputs

    batch_dir = tmp_path / "Multifeed_Gap"
    batch_dir.mkdir()

    # PS_0002_F and PS_0002_B completely deleted mid-batch
    _make_img(batch_dir / "PS_0001_F.png")
    _make_img(batch_dir / "PS_0001_B.png")
    _make_img(batch_dir / "PS_0003_F.png")
    _make_img(batch_dir / "PS_0003_B.png")

    # PS_0004_F deleted leaving only PS_0004_B; PS_0005_B deleted leaving only PS_0005_F
    _make_img(batch_dir / "PS_0004_B.png")
    _make_img(batch_dir / "PS_0005_F.png")
    _make_img(batch_dir / "PS_0006_F.png")
    _make_img(batch_dir / "PS_0006_B.png")

    units, orphans = pair_scan_folder_inputs(batch_dir)
    unit_keys = {u.source_key for u in units}
    orphan_map = {o.path.name: o.reason for o in orphans}

    assert unit_keys == {
        "PS_0001_F.png+PS_0001_B.png",
        "PS_0003_F.png+PS_0003_B.png",
        "PS_0006_F.png+PS_0006_B.png",
    }
    assert orphan_map == {
        "PS_0004_B.png": "missing_odd_front_for_even_back",
        "PS_0005_F.png": "missing_explicit_back",
    }


# ==============================================================================
# 2. PRIORITY 2 (_1/_2 DOCUMENT STEM) ALONGSIDE PRIORITY 3 (LEGACY ODD/EVEN)
# ==============================================================================
def test_doc_stem_1_2_pairing_alongside_legacy_odd_even(tmp_path):
    from Core.batch_processor import pair_scan_folder_inputs

    batch_dir = tmp_path / "Mixed_P2_P3"
    batch_dir.mkdir()

    # Priority 2: explicit `_1` / `_2` document stems (no `_3`+)
    _make_img(batch_dir / "PS_0001_1.png")
    _make_img(batch_dir / "PS_0001_2.png")
    _make_img(batch_dir / "PS_0002_1.png")
    _make_img(batch_dir / "PS_0002_2.png")
    # Priority 2 single-side orphans
    _make_img(batch_dir / "PS_0003_1.png")
    _make_img(batch_dir / "PS_0004_2.png")

    # Priority 3: standard sequential odd/even
    _make_img(batch_dir / "scan_0001.png")
    _make_img(batch_dir / "scan_0002.png")
    _make_img(batch_dir / "scan_0003.png")
    _make_img(batch_dir / "scan_0004.png")

    # Priority 3 fallback: stem ending in digit WITH _3 and _4 must NOT be treated as Priority 2!
    _make_img(batch_dir / "batch1_1.png")
    _make_img(batch_dir / "batch1_2.png")
    _make_img(batch_dir / "batch1_3.png")
    _make_img(batch_dir / "batch1_4.png")

    units, orphans = pair_scan_folder_inputs(batch_dir)
    unit_keys = {u.source_key for u in units}
    orphan_map = {o.path.name: o.reason for o in orphans}

    assert "PS_0001_1.png+PS_0001_2.png" in unit_keys
    assert "PS_0002_1.png+PS_0002_2.png" in unit_keys
    assert "scan_0001.png+scan_0002.png" in unit_keys
    assert "scan_0003.png+scan_0004.png" in unit_keys
    assert "batch1_1.png+batch1_2.png" in unit_keys
    assert "batch1_3.png+batch1_4.png" in unit_keys
    assert len(units) == 6

    assert orphan_map == {
        "PS_0003_1.png": "missing_explicit_back",
        "PS_0004_2.png": "missing_odd_front_for_even_back",
    }


# ==============================================================================
# 3. ORPHAN SIDE HINTS, RECOMMENDED PAPERSTREAM PATTERN & FLIP PERSISTENCE
# ==============================================================================
def test_orphan_side_hints_and_flip_orphan_side_persistence_and_cleanup(tmp_path):
    from Core.orphan_matcher import (
        RECOMMENDED_PAPERSTREAM_PATTERN,
        RECOMMENDED_SCAN_PATTERN,
        flip_orphan_side,
        infer_orphan_side_hint,
        list_batch_orphans,
        pair_orphan_scans,
    )

    assert infer_orphan_side_hint("PS_0001F.png") == "front"
    assert infer_orphan_side_hint("PS_0001B.png") == "back"
    assert infer_orphan_side_hint("PS_0001_1.png") == "front"
    assert infer_orphan_side_hint("PS_0001_2.png") == "back"

    input_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = input_root / "Flip_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    batches_root.mkdir(parents=True, exist_ok=True)

    f_img = _make_img(batch_dir / "PS_0007F.png", color=(20, 40, 80))
    b_img = _make_img(batch_dir / "PS_0008B.png", color=(80, 40, 20))

    initial = list_batch_orphans("Flip_Batch", input_root=input_root, batches_root=batches_root)
    assert initial["recommended_pattern"] == RECOMMENDED_SCAN_PATTERN == "scan_$(nnnn)"
    assert initial["recommended_paperstream_pattern"] == RECOMMENDED_PAPERSTREAM_PATTERN
    assert initial["orphan_count"] == 2

    by_name = {o["filename"]: o for o in initial["orphans"]}
    assert by_name["PS_0007F.png"]["original_path"] == str(f_img)
    assert by_name["PS_0007F.png"]["side_hint"] == "front"
    assert by_name["PS_0007F.png"]["inferred_side_hint"] == "front"
    assert by_name["PS_0007F.png"]["side_flipped"] is False

    assert by_name["PS_0008B.png"]["original_path"] == str(b_img)
    assert by_name["PS_0008B.png"]["side_hint"] == "back"
    assert by_name["PS_0008B.png"]["inferred_side_hint"] == "back"
    assert by_name["PS_0008B.png"]["side_flipped"] is False

    # Toggle PS_0007F.png from front -> back
    flip_res = flip_orphan_side("Flip_Batch", "PS_0007F.png", input_root=input_root, batches_root=batches_root)
    assert flip_res["success"] is True
    assert flip_res["batch_name"] == "Flip_Batch"
    assert flip_res["filename"] == "PS_0007F.png"
    assert flip_res["previous_side"] == "front"
    assert flip_res["side_hint"] == "back"

    # Persisted in batch_ingest_report.json
    report_path = batch_dir / "batch_ingest_report.json"
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["orphan_side_overrides"]["ps_0007f.png"] == "back"

    # Re-listing reflects persisted flip
    after_flip = list_batch_orphans("Flip_Batch", input_root=input_root, batches_root=batches_root)
    after_by_name = {o["filename"]: o for o in after_flip["orphans"]}
    assert after_by_name["PS_0007F.png"]["side_hint"] == "back"
    assert after_by_name["PS_0007F.png"]["inferred_side_hint"] == "front"
    assert after_by_name["PS_0007F.png"]["side_flipped"] is True

    # Explicit target_side on PS_0008B.png -> front
    flip_res2 = flip_orphan_side(
        "Flip_Batch", "PS_0008B.png", target_side="front", input_root=input_root, batches_root=batches_root
    )
    assert flip_res2["side_hint"] == "front"
    assert flip_res2["previous_side"] == "back"

    # Invalid target_side raises ValueError
    with pytest.raises(ValueError):
        flip_orphan_side("Flip_Batch", "PS_0008B.png", target_side="sideways", input_root=input_root)

    # Pair the flipped orphans (PS_0008B as front, PS_0007F as back) -> cleans up orphan_side_overrides
    pair_res = pair_orphan_scans(
        "Flip_Batch",
        pairs=[{"front": "PS_0008B.png", "back": "PS_0007F.png"}],
        input_root=input_root,
        batches_root=batches_root,
    )
    assert pair_res["success"] is True
    assert pair_res["remaining_orphan_count"] == 0
    saved_after_pair = json.loads(report_path.read_text(encoding="utf-8"))
    assert "ps_0007f.png" not in saved_after_pair.get("orphan_side_overrides", {})
    assert "ps_0008b.png" not in saved_after_pair.get("orphan_side_overrides", {})


# ==============================================================================
# 4. GRADED BATCH INGEST (SKIPS CORNERS & RAW PREGRADE, PRESERVES ATOMIC BACKUPS)
# ==============================================================================
def _stub_preprocess_pair(front_raw, back_raw, **_kwargs):
    w, h = front_raw.size
    return SimpleNamespace(
        front_upright_img=front_raw.copy(),
        back_upright_img=back_raw.copy(),
        front_id_crop_img=None,
        back_id_crop_img=None,
        front_box_px=(10, 10, w - 10, h - 10),
        back_box_px=(10, 10, w - 10, h - 10),
        ocr_bundle={"back_rotation_angle": 0, "pre_card_number": "1"},
        batch_geometry={"schema_version": 1, "front": {}, "back": {}},
        back_rotation_cw=0,
        pre_cnum="1",
    )


def _stub_identify_card(**_kwargs):
    return {
        "Set": "2024 Topps Chrome",
        "Card_Number": "1",
        "Player": "Fallback Player",
        "Team": "Yankees",
        "Attributes": "RC",
        "Subset": "Base",
        "valid_subsets": ["Base"],
        "OCR_Confidence": 85,
        "OCR_Signals": "stub_ocr",
        "Template_Similarity": 0.91,
        "Top_3_Template_Candidates": "Base:0.91",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Needs_Review": False,
        "front_patch_tokens": None,
    }


def test_process_scan_batch_graded_skips_corners_and_pregrade(tmp_path, monkeypatch):
    import Core.batch_processor as bp
    import Core.vision_grader as vg

    assert "graded" in bp.VALID_CARD_SIZE_MODES

    scan_dir = tmp_path / "Incoming_Graded"
    batches_dir = tmp_path / "Batches"
    scan_dir.mkdir(parents=True, exist_ok=True)
    batches_dir.mkdir(parents=True, exist_ok=True)

    _make_img(scan_dir / "PS_0001_F.png", size=(300, 420), color=(30, 60, 110))
    _make_img(scan_dir / "PS_0001_B.png", size=(300, 420), color=(110, 60, 30))

    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: 1001)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)
    monkeypatch.setattr(bp, "load_grading_tiers_cache", lambda: {})
    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _stub_preprocess_pair)
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _stub_identify_card)

    def _forbid_pregrade(*_args, **_kwargs):
        raise AssertionError("estimate_card_pregrade MUST NOT be called for graded slabs!")

    def _forbid_corners(*_args, **_kwargs):
        raise AssertionError("build_corners_inspection_sheet MUST NOT be called for graded slabs!")

    monkeypatch.setattr(vg, "estimate_card_pregrade", _forbid_pregrade)
    monkeypatch.setattr(vg, "build_corners_inspection_sheet", _forbid_corners)

    def _fake_cert_extractor(_front_img, **_kwargs):
        return {
            "detected": True,
            "company": "PSA",
            "cert_number": "88776655",
            "grade": "10",
        }

    def _fake_cert_lookup(company, cert_number):
        assert company == "PSA"
        assert cert_number == "88776655"
        return {
            "company": "PSA",
            "grade": "10",
            "set_name": "2024 Topps Chrome",
            "card_number": "99",
            "player": "Aaron Judge",
            "variety": "Refractor",
            "estimated_value": 145.50,
            "subgrades": {"centering": 10, "corners": 10},
            "cert_url": "https://www.psacard.com/cert/88776655",
            "verified": True,
        }

    out_dir, manifest_df = bp.process_scan_batch(
        batch_name="Graded_Test_Batch",
        source_folder=scan_dir,
        card_size="graded",
        auto_split_flatbed=False,
        cert_extractor_fn=_fake_cert_extractor,
        cert_lookup_fn=_fake_cert_lookup,
    )

    assert len(manifest_df) == 1
    row = manifest_df.iloc[0].to_dict()

    # Graded metadata & identity from cert lookup
    assert row["Is_Graded"] == "True"
    assert row["Grading_Company"] == "PSA"
    assert row["Graded_Grade"] == "10"
    assert row["Cert_Number"] == "88776655"
    assert json.loads(row["Graded_Subgrades"]) == {"centering": 10, "corners": 10}
    assert row["Cert_Lookup_URL"] == "https://www.psacard.com/cert/88776655"
    assert row["Slab_Verified"] == "True"
    assert row["Skip_Label"] == "True"
    assert row["Card_Size"] == "graded"
    assert row["Player"] == "Aaron Judge"
    assert row["Card_Number"] == "#99"
    assert row["Subset_Parallel"] == "Refractor"
    assert row["Rec_Sale_Price"] == "145.50"

    # Raw grading skipped
    assert row["Corners_File"] == ""
    assert row["Est_Grade"] == ""
    assert row["Est_PSA"] == ""
    assert row["Est_BGS"] == ""
    assert row["Centering_LR"] == ""
    assert row["Centering_TB"] == ""
    assert row["Sub_Centering"] == ""
    assert row["Sub_Corners"] == ""
    assert row["Sub_Edges"] == ""
    assert row["Sub_Surface"] == ""
    assert row["Grading_Notes"] == "Graded slab — raw pre-grading skipped"
    assert row["Best_Grader"] == "PSA"
    assert row["Recommended_Action"] == "GRADED SLAB"

    # Working Front/Back and _Raw_Originals/ saved atomically; ZERO corner sheets created
    import Core.image_deskew as ideskew
    front_file = out_dir / row["Front_File"]
    back_file = out_dir / row["Back_File"]
    assert front_file.exists()
    assert back_file.exists()
    assert not (out_dir / "_Raw_Originals").exists()
    assert ideskew.get_raw_original_path(front_file).exists()
    assert ideskew.get_raw_original_path(back_file).exists()
    assert list(out_dir.glob("*_C.jpg")) == []


def test_process_scan_batch_graded_lookup_error_falls_back_cleanly(tmp_path, monkeypatch):
    import Core.batch_processor as bp
    import Core.vision_grader as vg

    scan_dir = tmp_path / "Incoming_Graded_Offline"
    batches_dir = tmp_path / "Batches"
    scan_dir.mkdir(parents=True, exist_ok=True)
    batches_dir.mkdir(parents=True, exist_ok=True)

    _make_img(scan_dir / "PS_0001_F.png", size=(300, 420), color=(40, 70, 120))
    _make_img(scan_dir / "PS_0001_B.png", size=(300, 420), color=(120, 70, 40))

    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: 2001)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)
    monkeypatch.setattr(bp, "load_grading_tiers_cache", lambda: {})
    monkeypatch.setattr(vg, "preprocess_raw_scan_pair_for_batch", _stub_preprocess_pair)
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _stub_identify_card)
    monkeypatch.setattr(vg, "estimate_card_pregrade", mock.Mock(side_effect=AssertionError("should skip")))
    monkeypatch.setattr(vg, "build_corners_inspection_sheet", mock.Mock(side_effect=AssertionError("should skip")))

    def _failing_lookup(_company, _cert):
        raise RuntimeError("Offline simulated network error")

    _, manifest_df = bp.process_scan_batch(
        batch_name="Graded_Offline_Batch",
        source_folder=scan_dir,
        is_graded_batch=True,
        auto_split_flatbed=False,
        cert_extractor_fn=lambda _im, **_kw: {"detected": True, "company": "SGC", "cert_number": "1234567", "grade": "9.5"},
        cert_lookup_fn=_failing_lookup,
    )

    assert len(manifest_df) == 1
    row = manifest_df.iloc[0].to_dict()
    assert row["Is_Graded"] == "True"
    assert row["Grading_Company"] == "SGC"
    assert row["Graded_Grade"] == "9.5"
    assert row["Cert_Number"] == "1234567"
    assert row["Slab_Verified"] == "False"
    assert row["Skip_Label"] == "True"
    assert row["Card_Size"] == "graded"
    assert row["Player"] == "Fallback Player"
    assert row["Corners_File"] == ""
    assert row["Best_Grader"] == "SGC"
    assert row["Recommended_Action"] == "GRADED SLAB"
