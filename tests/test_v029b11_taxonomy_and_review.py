from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from Core.database import (
    enrich_checklist_taxonomy_df,
    load_master_checklist,
    lookup_card_details,
    persist_checklist_taxonomy,
)
from Core.parallel_inference import (
    DEFAULT_RARITY_PRIOR_MAX_DELTA,
    EMBED_DIM,
    PatchEmbeddingExtractor,
    ZeroShotParallelInferencer,
    classify_subset_taxonomy,
    compute_rarity_log_prior,
    extract_ocr_serial_from_bundle,
    rarity_guardrail_context,
)
from Core.review_api_helpers import (
    build_guided_subset_options,
    enrich_batch_cards_for_guided_review,
    extract_card_detected_attributes,
    get_set_checklist_cid_index,
    resolve_quick_base,
)


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


# ==============================================================================
# 1. SUBSET_FAMILY & SUBSET_TIER TAXONOMY CLASSIFICATION
# ==============================================================================
def test_checklist_taxonomy_classification_tiers_and_families(tmp_path: Path) -> None:
    set_name = "2026 Topps Series 1"
    chk_path = tmp_path / "Master_Checklist.csv"
    rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Rainbow Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Holo Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Foil Filigree", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Refractor", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Aqua Rainbow Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Red Holo Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Black Sand Glitter", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Gold Foil Filigree", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Gold /50", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "50", "Attributes": "SN"},
        {"Set": set_name, "Subset": "Stars of the MLB", "Card Number": "SMLB-14", "Player": "Shohei Ohtani", "Team": "LAD", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Stars of the MLB Crackle Foil", "Card Number": "SMLB-14", "Player": "Shohei Ohtani", "Team": "LAD", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Titans of the Game", "Card Number": "TG-7", "Player": "Bobby Witt Jr.", "Team": "KC", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Titans of the Game Pink Foil", "Card Number": "TG-7", "Player": "Bobby Witt Jr.", "Team": "KC", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Chrome Variation", "Card Number": "CV-3", "Player": "Paul Skenes", "Team": "PIT", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Chrome Variation Refractor", "Card Number": "CV-3", "Player": "Paul Skenes", "Team": "PIT", "Print Run": "", "Attributes": ""},
    ]
    _write_csv(chk_path, ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes"], rows)

    # Backward-compatible load when Subset_Family & Subset_Tier columns are absent in CSV
    root_df, _, _, _ = load_master_checklist(chk_path, force_reload=True)
    assert "Subset_Family" in root_df.columns
    assert "Subset_Tier" in root_df.columns

    # Persist taxonomy columns back into tmp_path CSV and verify all 16 rows
    enriched_df = persist_checklist_taxonomy(chk_path, force_recompute=True)
    by_sub = {r["Subset"]: (r["Subset_Family"], int(r["Subset_Tier"])) for _, r in enriched_df.iterrows()}

    assert by_sub["Base"] == ("Base", 0)
    assert by_sub["Rainbow Foil"] == ("Base", 1)
    assert by_sub["Holo Foil"] == ("Base", 1)
    assert by_sub["Foil Filigree"] == ("Base", 1)
    assert by_sub["Refractor"] == ("Base", 1)

    assert by_sub["Aqua Rainbow Foil"] == ("Base", 2)
    assert by_sub["Red Holo Foil"] == ("Base", 2)
    assert by_sub["Black Sand Glitter"] == ("Base", 2)
    assert by_sub["Gold Foil Filigree"] == ("Base", 2)
    assert by_sub["Gold /50"] == ("Base", 2)

    assert by_sub["Stars of the MLB"] == ("Stars of the MLB", 3)
    assert by_sub["Stars of the MLB Crackle Foil"] == ("Stars of the MLB", 4)
    assert by_sub["Titans of the Game"] == ("Titans of the Game", 3)
    assert by_sub["Titans of the Game Pink Foil"] == ("Titans of the Game", 4)
    assert by_sub["Chrome Variation"] == ("Chrome Variation", 3)
    assert by_sub["Chrome Variation Refractor"] == ("Chrome Variation", 4)

    # lookup_card_details exposes subset_family and subset_tier cleanly
    det_smlb = lookup_card_details(enriched_df, set_name, "SMLB-14", subset_name="Stars of the MLB Crackle Foil")
    assert det_smlb["subset_family"] == "Stars of the MLB"
    assert det_smlb["subset_tier"] == 4

    # review_api_helpers CID index computes Subset_Family & Subset_Tier even without columns in CSV
    cid_idx = get_set_checklist_cid_index(set_name, checklist_path=chk_path, set_checklists_dir=tmp_path / "Set_Checklists")
    assert cid_idx["subset_taxonomy"]["Foil Filigree"]["subset_family"] == "Base"
    assert cid_idx["subset_taxonomy"]["Foil Filigree"]["subset_tier"] == 1
    assert cid_idx["subset_taxonomy"]["Stars of the MLB Crackle Foil"]["subset_family"] == "Stars of the MLB"
    assert cid_idx["subset_taxonomy"]["Stars of the MLB Crackle Foil"]["subset_tier"] == 4

    # Standalone classify_subset_taxonomy handles /50 without checklist context
    lone_50 = classify_subset_taxonomy("/50", set_name=set_name, print_run="50")
    assert lone_50["subset_family"] == "Base"
    assert lone_50["subset_tier"] == 2


# ==============================================================================
# 2. CONTEXT-AWARE QUICK "BASE" RESOLUTION (STARS OF THE MLB FIX)
# ==============================================================================
def test_context_aware_quick_base_resolution_and_guided_payload(tmp_path: Path) -> None:
    set_name = "2026 Topps Series 1"
    smlb_rows = [
        {"Subset": "Stars of the MLB", "Card Number": "SMLB-14", "Print Run": "", "Attributes": ""},
        {"Subset": "Stars of the MLB Crackle Foil", "Card Number": "SMLB-14", "Print Run": "", "Attributes": ""},
    ]
    res_insert = resolve_quick_base(
        set_name,
        "SMLB-14",
        "Stars of the MLB Crackle Foil",
        subset_rows=smlb_rows,
    )
    assert res_insert["quick_base_target"] == "Stars of the MLB"
    assert res_insert["quick_base_label"] == "Base Insert"
    assert res_insert["subset_family"] == "Stars of the MLB"
    assert res_insert["target_tier"] == 3

    # Main-set parallel resolves to main-set Base
    base_rows = [
        {"Subset": "Base", "Card Number": "1", "Print Run": "", "Attributes": ""},
        {"Subset": "Foil Filigree", "Card Number": "1", "Print Run": "", "Attributes": ""},
        {"Subset": "Gold Foil Filigree", "Card Number": "1", "Print Run": "50", "Attributes": "SN"},
    ]
    res_base = resolve_quick_base(
        set_name,
        "1",
        "Gold Foil Filigree",
        subset_rows=base_rows,
    )
    assert res_base["quick_base_target"] == "Base"
    assert res_base["quick_base_label"] == "Base"
    assert res_base["subset_family"] == "Base"
    assert res_base["target_tier"] == 0

    # End-to-end Guided Review payload enrichment via enrich_batch_cards_for_guided_review
    chk_path = tmp_path / "Master_Checklist.csv"
    _write_csv(
        chk_path,
        ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID"],
        [
            {"Set": set_name, "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": "", "TCDB_CID": "1001"},
            {"Set": set_name, "Subset": "Foil Filigree", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "", "Attributes": "", "TCDB_CID": "1002"},
            {"Set": set_name, "Subset": "Gold Foil Filigree", "Card Number": "1", "Player": "Aaron Judge", "Team": "NYY", "Print Run": "50", "Attributes": "SN", "TCDB_CID": "1003"},
            {"Set": set_name, "Subset": "Stars of the MLB", "Card Number": "SMLB-14", "Player": "Shohei Ohtani", "Team": "LAD", "Print Run": "", "Attributes": "", "TCDB_CID": "2001"},
            {"Set": set_name, "Subset": "Stars of the MLB Crackle Foil", "Card Number": "SMLB-14", "Player": "Shohei Ohtani", "Team": "LAD", "Print Run": "", "Attributes": "", "TCDB_CID": "2002"},
        ],
    )
    b_dir = tmp_path / "Batch_01"
    b_dir.mkdir(parents=True, exist_ok=True)
    cards = [
        {
            "SKU": "1000001",
            "Set": set_name,
            "Subset_Parallel": "Stars of the MLB Crackle Foil",
            "Card_Number": "#SMLB-14",
            "Player": "Shohei Ohtani",
            "Print_Run": "",
            "Attributes": "",
            "OCR_Signals": "T3_Match",
            "Card_Size": "standard",
        },
        {
            "SKU": "1000002",
            "Set": set_name,
            "Subset_Parallel": "Gold Foil Filigree",
            "Card_Number": "#1",
            "Player": "Aaron Judge",
            "Print_Run": "/50",
            "Attributes": "SN",
            "OCR_Signals": "SN_Match(#/50)",
            "Card_Size": "standard",
        },
    ]
    enrich_batch_cards_for_guided_review(
        b_dir,
        "Batch_01",
        cards,
        checklist_path=chk_path,
        set_checklists_dir=tmp_path / "Set_Checklists",
    )

    c_smlb, c_judge = cards[0], cards[1]
    assert c_smlb["quick_base_target"] == "Stars of the MLB"
    assert c_smlb["quick_base_label"] == "Base Insert"
    assert c_smlb["subset_family"] == "Stars of the MLB"
    assert c_smlb["subset_tier"] == 4
    assert isinstance(c_smlb["subset_options"], list) and len(c_smlb["subset_options"]) >= 2

    assert c_judge["quick_base_target"] == "Base"
    assert c_judge["quick_base_label"] == "Base"
    assert c_judge["subset_family"] == "Base"
    assert c_judge["subset_tier"] == 2
    assert c_judge["detected_attributes"] == {
        "auto": False,
        "relic": False,
        "sn": True,
        "mini": False,
        "sp_var": False,
    }


# ==============================================================================
# 3. COMMON-TO-RARE SUBSET ORDERING & ATTRIBUTE METADATA
# ==============================================================================
def test_guided_subset_options_strict_common_to_rare_ordering_and_attributes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_name = "2026 Topps Series 1"
    subset_rows = [
        {"Subset": "Red Foil Filigree", "Card Number": "1", "Print Run": "5", "Attributes": "SN"},
        {"Subset": "Gold Foil Filigree", "Card Number": "1", "Print Run": "50", "Attributes": "SN"},
        {"Subset": "Blue Foil Filigree", "Card Number": "1", "Print Run": "150", "Attributes": "SN"},
        {"Subset": "Black Foil Filigree", "Card Number": "1", "Print Run": "", "Attributes": ""},
        {"Subset": "Foil Filigree", "Card Number": "1", "Print Run": "", "Attributes": ""},
        {"Subset": "Rainbow Foil", "Card Number": "1", "Print Run": "", "Attributes": ""},
        {"Subset": "Base", "Card Number": "1", "Print Run": "", "Attributes": ""},
        {"Subset": "Stars of the MLB", "Card Number": "SMLB-14", "Print Run": "", "Attributes": ""},
        {"Subset": "Stars of the MLB Crackle Foil", "Card Number": "SMLB-14", "Print Run": "", "Attributes": ""},
        {"Subset": "1990 Topps Autographs", "Card Number": "90A-1", "Print Run": "99", "Attributes": "AU, SN"},
        {"Subset": "Mini Brooklyn Back", "Card Number": "1", "Print Run": "25", "Attributes": "SN"},
    ]

    # 3a. Deterministic fallback when pack_odds_engine and Set_Pack_Odds.json are absent
    opts_fb = build_guided_subset_options(
        set_name,
        "1",
        subset_rows=subset_rows,
        pack_odds_path=tmp_path / "missing_pack_odds.json",
    )
    names_fb = [o["subset_name"] for o in opts_fb]

    # Matching card #1 entries come BEFORE non-matching SMLB-14 / 90A-1
    idx_smlb = names_fb.index("Stars of the MLB")
    for card1_sub in (
        "Base", "Foil Filigree", "Rainbow Foil",
        "Black Foil Filigree", "Blue Foil Filigree", "Gold Foil Filigree", "Red Foil Filigree",
    ):
        assert names_fb.index(card1_sub) < idx_smlb

    # Tier 0 Base first, then Tier 1 (Foil Filigree, Rainbow Foil) BEFORE Tier 2 colored/numbered parallels
    assert names_fb[0] == "Base"
    assert set(names_fb[1:3]) == {"Foil Filigree", "Rainbow Foil"}
    assert names_fb.index("Foil Filigree") < names_fb.index("Black Foil Filigree")
    assert names_fb.index("Foil Filigree") < names_fb.index("Blue Foil Filigree")
    assert names_fb.index("Foil Filigree") < names_fb.index("Gold Foil Filigree")
    assert names_fb.index("Foil Filigree") < names_fb.index("Red Foil Filigree")
    # Within Tier 2 serials, larger print run (more common) comes before smaller print run
    assert names_fb.index("Blue Foil Filigree") < names_fb.index("Gold Foil Filigree") < names_fb.index("Red Foil Filigree")

    # Non-matching inserts preserve Tier 3 before Tier 4
    assert names_fb.index("Stars of the MLB") < names_fb.index("Stars of the MLB Crackle Foil")

    # Attribute metadata accuracy on options
    by_name_fb = {o["subset_name"]: o for o in opts_fb}
    assert by_name_fb["1990 Topps Autographs"]["attributes"]["auto"] is True
    assert by_name_fb["1990 Topps Autographs"]["attributes"]["sn"] is True
    assert by_name_fb["Mini Brooklyn Back"]["attributes"]["mini"] is True
    assert by_name_fb["Mini Brooklyn Back"]["attributes"]["sn"] is True
    assert by_name_fb["Mini Brooklyn Back"]["attributes"]["sp_var"] is True

    # 3b. Lazy Core.pack_odds_engine integration (common Rainbow Foil rank=2 ahead of Foil Filigree rank=4)
    fake_ranks = {
        "Base": {"rarity_rank": 1, "est_print_run": 500000},
        "Rainbow Foil": {"rarity_rank": 2, "est_print_run": 40000},
        "Foil Filigree": {"rarity_rank": 4, "est_print_run": 15000},
        "Black Foil Filigree": {"rarity_rank": 8, "est_print_run": 2500},
        "Blue Foil Filigree": {"rarity_rank": 10, "est_print_run": 150},
        "Gold Foil Filigree": {"rarity_rank": 12, "est_print_run": 50},
        "Red Foil Filigree": {"rarity_rank": 15, "est_print_run": 5},
    }
    stub_po_mod = SimpleNamespace(
        get_subset_rarity_info=lambda s_n, sub_n: fake_ranks.get(sub_n)
    )
    monkeypatch.setitem(sys.modules, "Core.pack_odds_engine", stub_po_mod)

    opts_po = build_guided_subset_options(set_name, "1", subset_rows=subset_rows)
    names_po = [o["subset_name"] for o in opts_po]
    assert names_po[0] == "Base"
    assert names_po[1] == "Rainbow Foil"
    assert names_po[2] == "Foil Filigree"
    assert opts_po[1]["est_print_run"] == 40000
    assert opts_po[1]["rarity_rank"] == 2


def test_extract_card_detected_attributes_signals_and_checklist() -> None:
    checklist_rows = [
        {"Subset": "Base", "Card Number": "10", "Print Run": "", "Attributes": "RC"},
        {"Subset": "Gold /50", "Card Number": "10", "Print Run": "50", "Attributes": "RC, SN"},
    ]
    # Unnumbered base scan does NOT inherit /50 SN from sibling Gold /50
    det_base = extract_card_detected_attributes(
        {"Set": "2026 Topps", "Card_Number": "#10", "Subset_Parallel": "Base", "OCR_Signals": "T3_Match", "Card_Size": "standard"},
        checklist_rows=checklist_rows,
    )
    assert det_base == {"auto": False, "relic": False, "sn": False, "mini": False, "sp_var": False}

    # Scan with OCR /50 + autograph + relic + mini + SP cues detects all flags
    det_rich = extract_card_detected_attributes(
        {
            "Set": "2026 Topps",
            "Card_Number": "#10",
            "Subset_Parallel": "Base",
            "Print_Run": "/50",
            "OCR_Signals": "Certified Autograph | Game-Used Patch | Image Variation",
            "Card_Size": "mini",
        },
        checklist_rows=checklist_rows,
    )
    assert det_rich == {"auto": True, "relic": True, "sn": True, "mini": True, "sp_var": True}


# ==============================================================================
# 4. STRONGER RARITY LOG-PRIOR (±0.10) & RARE-BATCH GUARDRAILS
# ==============================================================================
def test_rarity_log_prior_clamped_and_guardrails(tmp_path: Path) -> None:
    assert DEFAULT_RARITY_PRIOR_MAX_DELTA == pytest.approx(0.10)

    # Strictly clamped to [-0.10, +0.10] and monotonic from common to rare
    p_base = compute_rarity_log_prior("Base", est_print_run=1_000_000)
    p_rf = compute_rarity_log_prior("Rainbow Foil", est_print_run=25_000)
    p_50 = compute_rarity_log_prior("Gold /50", est_print_run=50)
    p_1 = compute_rarity_log_prior("Superfractor 1/1", est_print_run=1)

    assert -0.10 <= p_1 < p_50 < p_rf < p_base <= 0.10
    assert p_base == pytest.approx(0.10)
    assert p_1 == pytest.approx(-0.10)

    # Guardrail A: parallel_heavy_stack=True -> 0.0
    assert compute_rarity_log_prior("Superfractor 1/1", est_print_run=1, parallel_heavy_stack=True) == 0.0
    assert compute_rarity_log_prior("Base", est_print_run=1_000_000, parallel_heavy_stack=True) == 0.0

    # Guardrail B: OCR serial detection -> 0.0
    assert compute_rarity_log_prior("Superfractor 1/1", est_print_run=1, serial_detected=True) == 0.0
    assert compute_rarity_log_prior("Gold /50", est_print_run=50, ocr_print_run="/50") == 0.0

    # ZeroShotParallelInferencer tie-breaker via Set_Pack_Odds.json
    pack_odds_file = tmp_path / "Set_Pack_Odds.json"
    pack_odds_file.write_text(
        json.dumps(
            {
                "sets": {
                    "2026 Topps Series 1": {
                        "subsets": {
                            "Base": {"est_print_run": 500000, "rarity_rank": 1},
                            "Red /5": {"est_print_run": 5, "rarity_rank": 15},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Constant visual backend so Base and Red /5 have identical raw visual score
    def _tied_backend(rgb: np.ndarray):
        int_v = np.zeros((EMBED_DIM,), dtype=np.float32)
        int_v[0] = 1.0
        grid = np.zeros((8, EMBED_DIM), dtype=np.float32)
        grid[:, 0] = 0.7
        grid[:, 32] = 0.7
        return int_v, grid, np.mean(grid, axis=0)

    ext = PatchEmbeddingExtractor(backend_fn=_tied_backend)
    inf = ZeroShotParallelInferencer(extractor=ext, pack_odds_path=pack_odds_file)
    img = np.full((64, 48, 3), 180, dtype=np.uint8)

    # Without guardrails: common Base wins over rare Red /5 via clamped rarity log-prior
    ranked_normal = inf.infer(
        query_rgb=img,
        candidate_parallels=["Red /5", "Base"],
        player_refs={"Base": img, "Red /5": img},
        set_name="2026 Topps Series 1",
    )
    assert ranked_normal[0].subset_name == "Base"
    by_n = {r.subset_name: r for r in ranked_normal}
    assert -0.10 <= by_n["Red /5"].breakdown["rarity_prior_delta"] < 0.0
    assert 0.0 < by_n["Base"].breakdown["rarity_prior_delta"] <= 0.10
    assert by_n["Base"].breakdown["rarity_guardrail_active"] is False

    # Guardrail A active (parallel_heavy_stack=True): rarity penalty disabled (delta == 0.0)
    ranked_heavy = inf.infer(
        query_rgb=img,
        candidate_parallels=["Red /5", "Base"],
        player_refs={"Base": img, "Red /5": img},
        set_name="2026 Topps Series 1",
        parallel_heavy_stack=True,
    )
    for r in ranked_heavy:
        assert r.breakdown["rarity_prior_delta"] == 0.0
        assert r.breakdown["rarity_guardrail_active"] is True

    # Guardrail B active (OCR /5 serial detected): rarity penalty disabled (delta == 0.0)
    ranked_sn = inf.infer(
        query_rgb=img,
        candidate_parallels=["Red /5", "Base"],
        player_refs={"Base": img, "Red /5": img},
        set_name="2026 Topps Series 1",
        serial_detected=True,
        ocr_print_run="/5",
    )
    for r in ranked_sn:
        assert r.breakdown["rarity_prior_delta"] == 0.0
        assert r.breakdown["rarity_guardrail_active"] is True

    # Context manager + OCR bundle extraction check
    assert extract_ocr_serial_from_bundle({"full_lines": ["TOPPS 2026", "14 / 50", "AARON JUDGE"]}) == "50"
    with rarity_guardrail_context(parallel_heavy_stack=True, serial_detected=True, ocr_print_run="50"):
        ranked_ctx = inf.infer(
            query_rgb=img,
            candidate_parallels=["Red /5", "Base"],
            player_refs={"Base": img, "Red /5": img},
            set_name="2026 Topps Series 1",
        )
        for r in ranked_ctx:
            assert r.breakdown["rarity_prior_delta"] == 0.0
            assert r.breakdown["rarity_guardrail_active"] is True


def test_batch_processor_passes_parallel_heavy_stack_and_ocr_serial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.vision_grader as vg

    src_dir = tmp_path / "Incoming"
    src_dir.mkdir(parents=True, exist_ok=True)
    batches_dir = tmp_path / "Batches"
    batches_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: 900001)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *a, **kw: 0)

    f_img = src_dir / "card_001_F.png"
    b_img = src_dir / "card_001_B.png"
    Image.new("RGB", (200, 280), (220, 220, 220)).save(f_img)
    Image.new("RGB", (200, 280), (200, 200, 200)).save(b_img)

    captured_calls: list[dict[str, Any]] = []

    def _fake_ocr(back_raw, preferred_angle=0):
        return back_raw, {
            "full_lines": ["2026 TOPPS SERIES 1", "12 / 50", "#1 AARON JUDGE"],
            "back_rotation_angle": 0,
        }

    def _fake_id_pipeline(**kwargs):
        from Core.parallel_inference import _get_active_rarity_guardrail_state

        captured_calls.append(
            {
                "parallel_heavy_mode": kwargs.get("parallel_heavy_mode"),
                "parallel_heavy_stack": kwargs.get("parallel_heavy_stack"),
                "stamped_pr": kwargs.get("stamped_pr"),
                "tls_ctx": _get_active_rarity_guardrail_state(),
            }
        )
        return {
            "Set": "2026 Topps Series 1",
            "Subset": "Gold /50",
            "Card_Number": "1",
            "Player": "Aaron Judge",
            "Team": "NYY",
            "Attributes": "SN",
            "Print_Run": "/50",
            "detected_serial_denom": "/50",
            "valid_subsets": ["Base", "Gold /50"],
            "OCR_Confidence": 210,
            "OCR_Signals": "T3_Match+SN_Match(#/50)",
            "Template_Similarity": 0.92,
            "Top_3_Template_Candidates": "Gold /50(0.920)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
            "Unknown_Card": False,
        }

    def _fake_fast_prep(front_raw, back_raw, **kwargs):
        return SimpleNamespace(
            front_upright_img=front_raw,
            back_upright_img=back_raw,
            front_id_crop_img=None,
            back_id_crop_img=None,
            front_box_px=(0, 0, front_raw.width, front_raw.height),
            back_box_px=(0, 0, back_raw.width, back_raw.height),
            ocr_bundle={
                "full_lines": ["2026 TOPPS SERIES 1", "12 / 50", "#1 AARON JUDGE"],
                "back_rotation_angle": 0,
            },
            batch_geometry={},
            back_rotation_cw=0,
            front_rotation_cw=0,
            pre_cnum="1",
            sub_timings={},
            multifeed_check=None,
            is_fb_swapped=False,
            fb_swap_reason="",
        )

    import Core.fast_ingest_prep as fip

    monkeypatch.setattr(fip, "fast_prepare_card_pair_for_id", _fake_fast_prep)
    monkeypatch.setattr(vg, "extract_back_ocr_and_orient", _fake_ocr)
    monkeypatch.setattr(vg, "orient_front_card_image", lambda front_img, **kw: (front_img, 0, "upright"))
    monkeypatch.setattr(vg, "detect_physical_card_box", lambda img: (0, 0, img.width, img.height))
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_id_pipeline)
    monkeypatch.setattr(bp, "compute_tier_aware_roi_and_recommendation", lambda rec, **kw: {})

    root_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps Series 1",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "NYY",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": "1",
                "norm_player": "aaronjudge",
                "norm_team": "nyy",
            }
        ]
    )
    out_dir, man_df = bp.process_scan_batch(
        batch_name="Test_Guardrail_Batch",
        source_folder=src_dir,
        root_df=root_df,
        parallels_map={("2026 Topps Series 1", "1", "aaronjudge"): ["Base", "Gold /50"]},
        parallel_heavy_stack=True,
        fast_id_only=True,
    )

    assert len(captured_calls) == 1
    c = captured_calls[0]
    assert c["parallel_heavy_stack"] is True
    assert c["stamped_pr"] == "50"
    assert c["tls_ctx"]["parallel_heavy_stack"] is True
    assert c["tls_ctx"]["serial_detected"] is True
    assert c["tls_ctx"]["ocr_print_run"] == "50"

    assert "Subset_Family" in man_df.columns
    assert "Subset_Tier" in man_df.columns
    assert man_df.iloc[0]["Subset_Family"] == "Base"
    assert str(man_df.iloc[0]["Subset_Tier"]) == "2"
    assert (out_dir / "Batch_Inventory_Manifest.csv").is_file()
