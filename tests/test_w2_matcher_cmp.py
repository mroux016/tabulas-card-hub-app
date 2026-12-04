"""Comprehensive isolated test suite for @matcher-cmp (Wave 2 Card ID & Scoped Filter Overhaul).

Covers all 8 deliverables in isolated sandbox directories (zero live data or network touches):
  1. Multi-Set Scoped Filter Engine (`Core/scope_filters.py`, `Core/vision_grader.py`, `Core/neural_vision.py`)
     including `<50ms` preview counts, HTTP handler CRUD, scoped indexing, and `outside_scope_filter` Escape Hatch.
  2. Newest-First Recency Cascade (`2026` -> `2025` -> `2024..2020` -> `all`).
  3. Sport-First Filtering (Back-OCR legal lines across 6 sports + DINOv2 sport centroids).
  4. Topps CMP Code (`CMP\\d{6,9}`) extraction, digit-confusion recovery, auto-harvest, and 2-pass consensus CLI.
  5. Strict separation of `id_vis_sim` vs `parallel_conf` (fixing the `Vis 72%` overwrite bug).
  6. Strong Canonical Base-Insert Prior (`>= 0.06` margin + explicit color/foil evidence gate).
  7. Sanitization of `Master_Checklist.csv` poison pills (blank/TBD players, Buyback/TC/MGR/CL, multi-player `/` & `&`, Tier 4 constraints).
  8. Soft Batch Set/Subset Prior (`5+` cards), `Disk_RefFallback` -> `Batch_Confirmed` descriptor caching,
     independent `portrait` vs `landscape` learned rotations, and Tier 5 (`CardSightAI`) timing + `t5_skip_reason`.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image


def _make_card_rgb(
    border_rgb: tuple[int, int, int] = (242, 242, 242),
    center_rgb: tuple[int, int, int] = (55, 95, 155),
    w: int = 240,
    h: int = 336,
) -> np.ndarray:
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :] = border_rgb
    arr[28 : h - 28, 22 : w - 22] = center_rgb
    for y in range(40, h - 40, 14):
        arr[y : y + 5, 32 : w - 32] = (195, 170, 95)
    return arr


def _build_norm_checklist(rows: list[dict]) -> pd.DataFrame:
    import Core.vision_grader as vg

    df = pd.DataFrame(rows)
    for col in ("Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes"):
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str)
    df["norm_cnum"] = df["Card Number"].map(vg.norm)
    df["norm_player"] = df["Player"].map(vg.norm)
    df["norm_team"] = df["Team"].map(vg.norm)
    return df


@pytest.fixture
def sandbox_env(tmp_path, monkeypatch):
    base_dir = tmp_path / "tabulas_sandbox_w2"
    set_lib = base_dir / "SetLibrary"
    archive_dir = base_dir / "Archive"
    (base_dir / "Data").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache" / "Checklists").mkdir(parents=True, exist_ok=True)
    (base_dir / "Logs" / "Logs").mkdir(parents=True, exist_ok=True)
    (set_lib / "_My_Collection").mkdir(parents=True, exist_ok=True)
    (set_lib / "Reference_Library").mkdir(parents=True, exist_ok=True)
    (set_lib / "Unprocessed_Cards" / "Incoming_Scans").mkdir(parents=True, exist_ok=True)
    (set_lib / "Unprocessed_Cards" / "Batches").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.cmp_indexer as cmp_idx
    import Core.config as cfg
    import Core.database as db
    import Core.neural_vision as nv
    import Core.parallel_inference as pi
    import Core.scope_filters as sf
    import Core.vision_grader as vg

    importlib.reload(cfg)
    importlib.reload(db)
    importlib.reload(vg)
    cfg.ensure_directories()
    cmp_idx._MEM_CMP_CACHE.clear()
    cmp_idx._HARVESTED_BACK_PATHS_MEMO.clear()

    return {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "cfg": cfg,
        "db": db,
        "sf": sf,
        "cmp": cmp_idx,
        "nv": nv,
        "pi": pi,
        "vg": vg,
    }


# ==============================================================================
# 1. MULTI-SET SCOPED FILTER ENGINE, <50ms PREVIEW, HTTP CRUD & ESCAPE HATCH
# ==============================================================================
def test_scope_filters_legacy_normalization_and_card_type_classification(sandbox_env):
    sf = sandbox_env["sf"]

    # Legacy locked_set + locked_subset compatibility
    legacy_rules = sf.normalize_scope_filters(
        None, locked_set="2026 Topps Baseball", locked_subset="Gold Foil"
    )
    assert len(legacy_rules) == 1
    assert legacy_rules[0]["set"] == "2026 Topps Baseball"
    assert legacy_rules[0]["include_subsets"] == ["Gold Foil"]
    assert legacy_rules[0]["include_parallels"] == ["Gold Foil"]

    # Card-type classification across Base, Insert, Parallel, Autograph, Relic, Numbered
    assert sf.classify_checklist_row_card_types("Base", "", "") == {"Base"}
    assert sf.classify_checklist_row_card_types("Light Blue", "", "") == {"Parallel"}
    assert sf.classify_checklist_row_card_types("Beam Team", "", "") == {"Insert"}
    assert sf.classify_checklist_row_card_types("Beam Team - Pink Foil", "SN", "/50") == {
        "Insert",
        "Parallel",
        "Numbered",
    }
    assert sf.classify_checklist_row_card_types("1991 Topps Baseball Autographs", "AU, SN", "99") == {
        "Autograph",
        "Insert",
        "Numbered",
    }
    assert sf.classify_checklist_row_card_types("Major League Material", "MEM", "") == {"Insert", "Relic"}


def test_scope_filters_four_set_union_zero_cross_set_leakage(sandbox_env):
    sf = sandbox_env["sf"]

    rows = [
        # Set 1: 2025 Topps Allen & Ginter (Mini keyword only)
        {"Set": "2025 Topps Allen & Ginter", "Subset": "Base", "Card Number": "1", "Player": "Shohei Ohtani", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Allen & Ginter", "Subset": "Foil Filigree", "Card Number": "1", "Player": "Shohei Ohtani", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Allen & Ginter", "Subset": "Mini", "Card Number": "1", "Player": "Shohei Ohtani", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Allen & Ginter", "Subset": "Mini Allen & Ginter Back", "Card Number": "1", "Player": "Shohei Ohtani", "Print Run": "", "Attributes": ""},
        # Set 2: 2025 Topps Stadium Club (exclude Base, include 3 parallels + 3 base inserts)
        {"Set": "2025 Topps Stadium Club", "Subset": "Base", "Card Number": "10", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Red Foil", "Card Number": "10", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Light Blue", "Card Number": "10", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Sepia", "Card Number": "10", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Pink", "Card Number": "10", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Beam Team", "Card Number": "BT-1", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Power Packed", "Card Number": "PP-2", "Player": "Bobby Witt Jr.", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Virtuosos of Velocity", "Card Number": "VV-3", "Player": "Juan Soto", "Print Run": "", "Attributes": ""},
        {"Set": "2025 Topps Stadium Club", "Subset": "Chief Fantasy Professionals", "Card Number": "CFP-4", "Player": "Mookie Betts", "Print Run": "", "Attributes": ""},
        # Set 3: 2026 Topps Baseball (exclude Autograph, Relic, Numbered)
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "100", "Player": "Paul Skenes", "Print Run": "", "Attributes": ""},
        {"Set": "2026 Topps Baseball", "Subset": "Yellow", "Card Number": "100", "Player": "Paul Skenes", "Print Run": "", "Attributes": ""},
        {"Set": "2026 Topps Baseball", "Subset": "Gold", "Card Number": "100", "Player": "Paul Skenes", "Print Run": "2026", "Attributes": "SN"},
        {"Set": "2026 Topps Baseball", "Subset": "Baseball Stars Autographs", "Card Number": "BSA-PS", "Player": "Paul Skenes", "Print Run": "", "Attributes": "AU"},
        {"Set": "2026 Topps Baseball", "Subset": "Major League Material", "Card Number": "MLM-PS", "Player": "Paul Skenes", "Print Run": "", "Attributes": "MEM"},
        # Set 4: 2026 Topps Chrome Formula 1 (unfiltered / mode=all -> 100%)
        {"Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card Number": "1", "Player": "Max Verstappen", "Print Run": "", "Attributes": ""},
        {"Set": "2026 Topps Chrome Formula 1", "Subset": "Checkered Flag Refractor", "Card Number": "1", "Player": "Max Verstappen", "Print Run": "50", "Attributes": "SN"},
        {"Set": "2026 Topps Chrome Formula 1", "Subset": "Chrome Autographs", "Card Number": "CA-MV", "Player": "Max Verstappen", "Print Run": "", "Attributes": "AU"},
        # Out-of-scope set (must have ZERO leakage)
        {"Set": "2025 Bowman Baseball", "Subset": "Base", "Card Number": "1", "Player": "Bryce Harper", "Print Run": "", "Attributes": ""},
    ]
    df = pd.DataFrame(rows)

    scope_filters = [
        {
            "set": "2025 Topps Allen & Ginter",
            "include_parallel_keywords": ["Mini"],
        },
        {
            "set": "2025 Topps Stadium Club",
            "exclude_card_types": ["Base"],
            "include_parallels": ["Light Blue", "Sepia", "Pink"],
            "include_subsets": ["Beam Team", "Power Packed", "Virtuosos of Velocity"],
        },
        {
            "set": "2026 Topps Baseball",
            "exclude_card_types": ["Autograph", "Relic", "Numbered"],
        },
        {
            "set": "2026 Topps Chrome Formula 1",
            "mode": "all",
        },
    ]

    scoped_df, meta = sf.compile_scoped_checklist(df, scope_filters=scope_filters)

    assert "2025 Bowman Baseball" not in set(scoped_df["Set"])
    ag_subs = set(scoped_df[scoped_df["Set"] == "2025 Topps Allen & Ginter"]["Subset"])
    assert ag_subs == {"Mini", "Mini Allen & Ginter Back"}

    sc_subs = set(scoped_df[scoped_df["Set"] == "2025 Topps Stadium Club"]["Subset"])
    assert sc_subs == {
        "Light Blue",
        "Sepia",
        "Pink",
        "Beam Team",
        "Power Packed",
        "Virtuosos of Velocity",
    }

    tb_subs = set(scoped_df[scoped_df["Set"] == "2026 Topps Baseball"]["Subset"])
    assert tb_subs == {"Base", "Yellow"}

    f1_subs = set(scoped_df[scoped_df["Set"] == "2026 Topps Chrome Formula 1"]["Subset"])
    assert f1_subs == {"Base", "Checkered Flag Refractor", "Chrome Autographs"}
    assert meta["per_set_counts"]["2026 Topps Chrome Formula 1"] == 3


def test_scope_filter_http_options_presets_and_sub50ms_preview_count(sandbox_env):
    sf = sandbox_env["sf"]
    cfg = sandbox_env["cfg"]

    # Build a 120,000-row synthetic Master_Checklist.csv to benchmark <50ms preview-count
    n_rows = 120_000
    sets_arr = np.where(
        np.arange(n_rows) % 3 == 0,
        "2025 Topps Stadium Club",
        np.where(np.arange(n_rows) % 3 == 1, "2026 Topps Baseball", "2026 Topps Chrome Formula 1"),
    )
    subs_cycle = np.array(["Base", "Light Blue", "Sepia", "Pink", "Beam Team", "Gold"], dtype=object)
    subs_arr = subs_cycle[(np.arange(n_rows) // 3) % len(subs_cycle)]
    pr_arr = np.where(subs_arr == "Gold", "2026", "")
    attr_arr = np.where(subs_arr == "Gold", "SN", "")

    big_df = pd.DataFrame(
        {
            "Set": sets_arr,
            "Subset": subs_arr,
            "Card Number": (np.arange(n_rows) % 300 + 1).astype(str),
            "Player": "Test Player",
            "Team": "Test Team",
            "Print Run": pr_arr,
            "Attributes": attr_arr,
        }
    )
    chk_path = cfg.get_live_base_dir() / "Data" / "Master_Checklist.csv"
    big_df.to_csv(chk_path, index=False)

    # 1. GET /api/scope-filters/options?set=2025 Topps Stadium Club
    st_opt, body_opt = sf.handle_scope_filter_http_request(
        "GET", "/api/scope-filters/options", {"set": "2025 Topps Stadium Club"}, None
    )
    assert st_opt == 200
    assert body_opt["success"] is True
    assert "Beam Team" in body_opt["subsets"]
    assert {"Light Blue", "Sepia", "Pink"}.issubset(set(body_opt["parallels"]))

    # 2. Warm the compiled checklist cache once, then assert <50ms on 120K rows
    payload_preview = {
        "scope_filters": [
            {
                "set": "2025 Topps Stadium Club",
                "exclude_card_types": ["Base"],
                "include_parallels": ["Light Blue", "Sepia", "Pink"],
                "include_subsets": ["Beam Team"],
            },
            {"set": "2026 Topps Chrome Formula 1", "mode": "all"},
        ]
    }
    sf.handle_scope_filter_http_request("POST", "/api/scope-filters/preview-count", {}, payload_preview)
    st_prev, body_prev = sf.handle_scope_filter_http_request(
        "POST", "/api/scope-filters/preview-count", {}, payload_preview
    )
    assert st_prev == 200
    assert body_prev["success"] is True
    assert body_prev["total_rows"] == n_rows
    assert body_prev["scoped_rows"] > 0
    assert body_prev["elapsed_ms"] < 50.0

    # 3. Preset CRUD persisted at Data/scope_filter_presets.json
    st_save, body_save = sf.handle_scope_filter_http_request(
        "POST",
        "/api/scope-filters/presets",
        {},
        {"name": "4-Set Rip Stack", "scope_filters": payload_preview["scope_filters"]},
    )
    assert st_save == 200 and body_save["success"] is True
    presets_file = cfg.get_live_base_dir() / "Data" / "scope_filter_presets.json"
    assert presets_file.is_file()

    st_list, body_list = sf.handle_scope_filter_http_request("GET", "/api/scope-filters/presets", {}, None)
    assert st_list == 200
    assert any(p["name"] == "4-Set Rip Stack" for p in body_list["presets"])

    st_del, body_del = sf.handle_scope_filter_http_request(
        "DELETE", "/api/scope-filters/presets", {"name": "4-Set Rip Stack"}, None
    )
    assert st_del == 200 and body_del["deleted"] is True


def test_scoped_template_and_neural_indexing_and_escape_hatch(sandbox_env, monkeypatch):
    vg = sandbox_env["vg"]
    nv = sandbox_env["nv"]
    set_lib = sandbox_env["set_lib"]

    # Create Reference_Library folders for an allowed set/subset vs disallowed set & disallowed subset
    sc_dir = set_lib / "Reference_Library" / "2025_Topps_Stadium_Club"
    bow_dir = set_lib / "Reference_Library" / "2025_Bowman_Baseball"
    sc_dir.mkdir(parents=True, exist_ok=True)
    bow_dir.mkdir(parents=True, exist_ok=True)

    im_ok = Image.fromarray(_make_card_rgb((110, 185, 235), (60, 80, 120)))
    im_ok.save(sc_dir / "[2025_Topps_Stadium_Club]_[Light_Blue]_[#10]_[Aaron_Judge]_[TCDB1]_F.jpg", format="JPEG")
    im_ok.save(sc_dir / "[2025_Topps_Stadium_Club]_[Base]_[#10]_[Aaron_Judge]_[TCDB2]_F.jpg", format="JPEG")
    im_ok.save(bow_dir / "[2025_Bowman_Baseball]_[Base]_[#1]_[Bryce_Harper]_[TCDB3]_F.jpg", format="JPEG")

    rules = [
        {
            "set": "2025 Topps Stadium Club",
            "exclude_card_types": ["Base"],
            "include_parallels": ["Light Blue"],
        }
    ]
    tmpl_cat, _, _ = vg.index_set_templates_and_reviewed_cards(
        templates_dir=set_lib / "Reference_Library",
        reviewed_dir=set_lib / "_My_Collection",
        scope_filters=rules,
    )
    sc_key = vg.canonical_set_key("2025 Topps Stadium Club")
    bow_key = vg.canonical_set_key("2025 Bowman Baseball")
    assert bow_key not in tmpl_cat
    assert "Light Blue" in tmpl_cat.get(sc_key, {})
    assert "Base" not in tmpl_cat.get(sc_key, {})

    # Verify Escape Hatch (`outside_scope_filter = True` + Recency Cascade on `full_root_df`)
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(vg, "_extract_enhanced_back_and_front_ocr", lambda *a, **kw: kw.get("ocr_bundle") or a[4])

    full_df = _build_norm_checklist(
        [
            {
                "Set": "2026 Topps Chrome Formula 1",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Max Verstappen",
                "Team": "Red Bull Racing",
            },
            {
                "Set": "2025 Bowman Baseball",
                "Subset": "Base",
                "Card Number": "55",
                "Player": "Jackson Chourio",
                "Team": "Milwaukee Brewers",
            },
        ]
    )
    par_map = {
        ("2026 Topps Chrome Formula 1", "1", "MAXVERSTAPPEN"): ["Base"],
        ("2025 Bowman Baseball", "55", "JACKSONCHOURIO"): ["Base"],
    }
    card_im = Image.fromarray(_make_card_rgb())
    box = (0, 0, card_im.width, card_im.height)

    res = vg.identify_and_verify_card_pipeline(
        front_img=card_im,
        back_oriented=card_im,
        front_box=box,
        back_box=box,
        ocr_bundle={
            "full_lines": ["2025 BOWMAN BASEBALL", "#55", "JACKSON CHOURIO", "MILWAUKEE BREWERS", "MLBPA"],
            "header_norm": ["#55", "JACKSON CHOURIO"],
            "header_inv": [],
            "corner_zoom": ["55"],
            "ricoh_0deg": [],
        },
        active_root_df=full_df[full_df["Set"] == "2026 Topps Chrome Formula 1"].copy(),
        parallels_map=par_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        scope_filters=[{"set": "2026 Topps Chrome Formula 1", "mode": "all"}],
        full_root_df=full_df,
        allow_scope_escape_hatch=True,
    )
    assert res["outside_scope_filter"] is True
    assert res["Needs_Review"] is True
    assert "outside_scope_filter" in res["Review_Reason"]
    assert res["Set"] == "2025 Bowman Baseball"
    assert res["Player"] == "Jackson Chourio"
    assert res["Card_Number"] == "55"


# ==============================================================================
# 2. NEWEST-FIRST RECENCY CASCADE (2026 -> 2025 -> 2024..2020 -> ALL)
# ==============================================================================
def test_newest_first_recency_cascade_early_stop_and_fallback(sandbox_env, monkeypatch):
    vg = sandbox_env["vg"]
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)

    catalog_df = _build_norm_checklist(
        [
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees"},
            {"Set": "2025 Topps Baseball", "Subset": "Base", "Card Number": "27", "Player": "Mike Trout", "Team": "Los Angeles Angels"},
            {"Set": "2022 Topps Baseball", "Subset": "Base", "Card Number": "215", "Player": "Wander Franco", "Team": "Tampa Bay Rays"},
            {"Set": "1993 Topps Baseball", "Subset": "Base", "Card Number": "98", "Player": "Derek Jeter", "Team": "New York Yankees"},
        ]
    )
    par_map = {
        ("2026 Topps Baseball", "1", "AARONJUDGE"): ["Base"],
        ("2025 Topps Baseball", "27", "MIKETROUT"): ["Base"],
        ("2022 Topps Baseball", "215", "WANDERFRANCO"): ["Base"],
        ("1993 Topps Baseball", "98", "DEREKJETER"): ["Base"],
    }

    tiers = vg.partition_checklist_by_recency_tiers(catalog_df)
    assert [lbl for lbl, _ in tiers] == ["2026", "2025", "2024_2020", "all"]

    card_im = Image.fromarray(_make_card_rgb())
    box = (0, 0, card_im.width, card_im.height)

    # 2026 card stops immediately on the `2026` tier!
    seen_tier_sizes: list[int] = []
    real_match = vg.match_card_identity

    def _spy_match(bundle, df, *a, **kw):
        seen_tier_sizes.append(len(df))
        return real_match(bundle, df, *a, **kw)

    monkeypatch.setattr(vg, "match_card_identity", _spy_match)
    res_2026 = vg.identify_and_verify_card_pipeline(
        front_img=card_im,
        back_oriented=card_im,
        front_box=box,
        back_box=box,
        ocr_bundle={
            "full_lines": ["2026 TOPPS BASEBALL", "1", "AARON JUDGE", "NEW YORK YANKEES", "MLBPA"],
            "header_norm": ["1", "AARON JUDGE"],
            "header_inv": [],
            "corner_zoom": ["1"],
            "ricoh_0deg": [],
        },
        active_root_df=catalog_df,
        parallels_map=par_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res_2026["Set"] == "2026 Topps Baseball"
    assert "Recency(2026)" in res_2026["OCR_Signals"]
    # Stopped on the single-row 2026 tier without scanning 2025, 2024_2020, or all!
    assert seen_tier_sizes == [1]

    # 2022 card cascades 2026 -> 2025 -> 2024_2020 and stops before scanning 1993 (`all`)!
    seen_tier_sizes.clear()
    res_2022 = vg.identify_and_verify_card_pipeline(
        front_img=card_im,
        back_oriented=card_im,
        front_box=box,
        back_box=box,
        ocr_bundle={
            "full_lines": ["2022 TOPPS BASEBALL", "215", "WANDER FRANCO", "TAMPA BAY RAYS", "MLBPA"],
            "header_norm": ["215", "WANDER FRANCO"],
            "header_inv": [],
            "corner_zoom": ["215"],
            "ricoh_0deg": [],
        },
        active_root_df=catalog_df,
        parallels_map=par_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res_2022["Set"] == "2022 Topps Baseball"
    assert "Recency(2024_2020)" in res_2022["OCR_Signals"]
    assert 4 not in seen_tier_sizes  # Never needed the 4-row `all` catalog fallback!


# ==============================================================================
# 3. SPORT-FIRST FILTERING (LEGAL LINES + DINOV2 SPORT CENTROIDS)
# ==============================================================================
def test_sport_first_ocr_and_dinov2_descriptor_filtering(sandbox_env):
    vg = sandbox_env["vg"]
    nv = sandbox_env["nv"]

    # Legal-line detection across all 6 sports
    cases = [
        (["MAJOR LEAGUE BASEBALL PLAYERS ASSOCIATION MLBPA"], "Baseball"),
        (["OFFICIAL LICENSED PRODUCT OF NBPA NBA PROPERTIES"], "Basketball"),
        (["OFFICIALLY LICENSED BY NFLPA"], "Football"),
        (["NHLPA OFFICIAL LICENSED PRODUCT"], "Hockey"),
        (["FORMULA 1 FIA WORLD CHAMPIONSHIP"], "Racing"),
        (["UEFA CHAMPIONS LEAGUE OFFICIAL"], "Soccer"),
    ]
    for lines, exp_sport in cases:
        sp, conf, src = vg.detect_card_sport({"full_lines": lines})
        assert sp == exp_sport
        assert conf >= 0.70
        assert src == "BackOCR"

    # DINOv2 sport centroid fallback when Back OCR has no legal line
    vec_f1 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    vec_bb = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    centroids = {"Racing": vec_f1, "Baseball": vec_bb}
    q_desc = {"global_vec": np.array([0.98, 0.12, 0.0, 0.0], dtype=np.float32)}
    pred_nn = nv.predict_sport_from_descriptor(q_desc, sport_centroids=centroids)
    assert pred_nn["sport"] == "Racing"
    assert pred_nn["confidence"] > 0.60

    sp_det, conf_det, src_det = vg.detect_card_sport(
        {"full_lines": ["#1", "MAX VERSTAPPEN"]}, scan_front_desc=q_desc, sport_centroids=centroids
    )
    assert sp_det == "Racing"
    assert src_det == "DINOv2"


# ==============================================================================
# 4. TOPPS CMP EXTRACTION, AUTO-HARVEST & 2-PASS CONSENSUS CLI
# ==============================================================================
def test_cmp_code_extraction_digit_confusions_autoharvest_and_2pass_cli(sandbox_env, tmp_path, monkeypatch):
    cmp_mod = sandbox_env["cmp"]
    vg = sandbox_env["vg"]
    import tools.harvest_cmp_codes as harvest_cli

    # Digit-confusion recovery immediately after CMP (O->0, I/l->1, S->5)
    assert cmp_mod.extract_cmp_code_from_text("PKG © 2026 TOPPS CMPO15823") == "CMP015823"
    assert cmp_mod.extract_cmp_code_from_text("CODE CMPll5092 PRINTED IN USA") == "CMP115092"
    assert cmp_mod.extract_cmp_code_from_text("LEGAL CMPS04129 MLBPA") == "CMP504129"

    # Auto-harvest from confirmed scan into Cache/Checklists/cmp_code_index.json
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    df = _build_norm_checklist(
        [
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees"},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "2", "Player": "Juan Soto", "Team": "New York Mets"},
            {"Set": "2025 Topps Baseball", "Subset": "Base", "Card Number": "2", "Player": "Juan Soto", "Team": "New York Yankees"},
        ]
    )
    par_map = {
        ("2026 Topps Baseball", "1", "AARONJUDGE"): ["Base"],
        ("2026 Topps Baseball", "2", "JUANSOTO"): ["Base"],
        ("2025 Topps Baseball", "2", "JUANSOTO"): ["Base"],
    }
    im = Image.fromarray(_make_card_rgb())
    box = (0, 0, im.width, im.height)

    res1 = vg.identify_and_verify_card_pipeline(
        front_img=im,
        back_oriented=im,
        front_box=box,
        back_box=box,
        ocr_bundle={
            "full_lines": ["2026 TOPPS BASEBALL", "1", "AARON JUDGE", "NEW YORK YANKEES", "CMPO88412", "MLBPA"],
            "header_norm": ["1", "AARON JUDGE"],
            "header_inv": [],
            "corner_zoom": ["1"],
            "ricoh_0deg": [],
        },
        active_root_df=df,
        parallels_map=par_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res1["Needs_Review"] is False
    assert res1["detected_cmp_code"] == "CMP088412"
    idx_path = cmp_mod.get_cmp_index_path()
    assert idx_path.is_file()
    hit = cmp_mod.lookup_cmp_code("CMP088412")
    assert hit is not None and hit["set"] == "2026 Topps Baseball" and hit["subset"] == "Base"

    # Next card in batch with CMP088412 + ambiguous year locks onto 2026 Topps Baseball via CMP_SetLock!
    res2 = vg.identify_and_verify_card_pipeline(
        front_img=im,
        back_oriented=im,
        front_box=box,
        back_box=box,
        ocr_bundle={
            "full_lines": ["2", "JUAN SOTO", "CMP088412"],
            "header_norm": ["2", "JUAN SOTO"],
            "header_inv": [],
            "corner_zoom": ["2"],
            "ricoh_0deg": [],
        },
        active_root_df=df,
        parallels_map=par_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res2["Set"] == "2026 Topps Baseball"
    assert "CMP_SetLock(CMP088412)" in res2["OCR_Signals"]

    # Offline 2-pass consensus CLI (`tools/harvest_cmp_codes.py`) where Pass 1 misses low-contrast footer
    # and Pass 2 CLAHE+unsharp 22% strip recovers the CMP code!
    ref_lib_parent = tmp_path / "local_refs"
    ref_root = ref_lib_parent / "2025_Topps_Stadium_Club"
    ref_root.mkdir(parents=True, exist_ok=True)
    back_arr = np.full((400, 280, 3), 128, dtype=np.uint8)
    # Add faint gradient pattern in bottom strip so CLAHE significantly increases std contrast
    back_arr[340:390, 20:260] = 132
    back_arr[355:375, 40:240] = 122
    back_file = ref_root / "[2025_Topps_Stadium_Club]_[Beam_Team]_[#BT-1]_[Aaron_Judge]_[TCDB1]_B.jpg"
    Image.fromarray(back_arr).save(back_file, format="JPEG", quality=95)

    pass_shapes: list[tuple[int, int, float]] = []

    def _fake_2pass_ocr(strip_arr: np.ndarray) -> list[str]:
        ptp_val = float(np.ptp(strip_arr))
        pass_shapes.append((strip_arr.shape[0], strip_arr.shape[1], ptp_val))
        # Pass 1 raw low-contrast strip (ptp==10) misses CMP; Pass 2 CLAHE+unsharp strip (ptp>30) reads it!
        if ptp_val > 25.0:
            return ["MLBPA OFFICIAL", "PKG CMP077321 TOPPS"]
        return ["MLBPA"]

    summary = harvest_cli.harvest_cmp_codes(roots=[ref_lib_parent], ocr_fn=_fake_2pass_ocr)
    assert summary["scanned_backs"] == 1
    assert summary["cmp_found"] == 1
    assert len(pass_shapes) >= 4  # Pass 1 top+bottom + Pass 2 enhanced top+bottom 22% strips
    bt_hit = cmp_mod.lookup_cmp_code("CMP077321")
    assert bt_hit is not None
    assert bt_hit["set"] == "2025 Topps Stadium Club"
    assert bt_hit["subset"] == "Beam Team"


# ==============================================================================
# 5. FIX `VIS 72%` OVERWRITE BUG (`id_vis_sim` vs `parallel_conf`)
# ==============================================================================
def test_vis_72_never_overwrites_dinov2_identity_match(sandbox_env, monkeypatch):
    vg = sandbox_env["vg"]
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)

    df = _build_norm_checklist(
        [{"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "7", "Player": "Bobby Witt Jr.", "Team": "Kansas City Royals"}]
    )
    par_map = {("2026 Topps Baseball", "7", "BOBBYWITTJR"): ["Base", "Aqua Foil", "Pink Foil"]}
    im = Image.fromarray(_make_card_rgb())
    box = (0, 0, im.width, im.height)

    # Identity verification returns 89% DINOv2 match, while template_catalog is empty
    # (so match_front_to_templates internally hits the 0.72 `Prior` fallback!).
    monkeypatch.setattr(
        vg,
        "_verify_candidate_whole_image",
        lambda *a, **kw: {
            "has_ref": True,
            "sim": 0.89,
            "front_sim": 0.89,
            "back_sim": 0.89,
            "front_rel": "ref_7_F.jpg",
            "back_rel": "ref_7_B.jpg",
            "source": "Reference_Library+DINOv2",
            "origin_source": "Reference_Library+DINOv2",
        },
    )

    res = vg.identify_and_verify_card_pipeline(
        front_img=im,
        back_oriented=im,
        front_box=box,
        back_box=box,
        ocr_bundle={
            "full_lines": ["2026 TOPPS BASEBALL", "7", "BOBBY WITT JR", "KANSAS CITY ROYALS", "MLBPA"],
            "header_norm": ["7", "BOBBY WITT JR"],
            "header_inv": [],
            "corner_zoom": ["7"],
            "ricoh_0deg": [],
        },
        active_root_df=df,
        parallels_map=par_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res["id_vis_sim"] == pytest.approx(0.89, abs=1e-4)
    assert res["Template_Similarity"] == pytest.approx(0.89, abs=1e-4)
    assert res["parallel_conf"] is None
    assert res["Needs_Review"] is False
    assert "low_vis_sim" not in res["Review_Reason"]


# ==============================================================================
# 6. STRONG BASE-INSERT PRIOR IN PARALLEL MATCHER
# ==============================================================================
def test_strong_base_insert_prior_prevents_false_pink_green_koi_fish(sandbox_env, tmp_path, monkeypatch):
    vg = sandbox_env["vg"]
    pi = sandbox_env["pi"]
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)

    assert pi.detect_canonical_insert_root(["Beam Team", "Beam Team - Pink Foil", "Beam Team - Gold Minted"]) == "Beam Team"
    assert pi.detect_canonical_insert_root(["Stars of MLB - Green Foil", "Stars of MLB", "Stars of MLB - Black"]) == "Stars of MLB"
    assert pi.detect_canonical_insert_root(["All Etch - Koi Fish", "All Etch", "All Etch - Orange"]) == "All Etch"

    # Neutral/silver-gray canonical insert card vs Pink Foil / Koi Fish / Green Foil candidates
    canon_card = _make_card_rgb(border_rgb=(205, 208, 212), center_rgb=(65, 95, 145))
    slight_var_card = _make_card_rgb(border_rgb=(207, 206, 210), center_rgb=(65, 95, 145))
    true_pink_card = _make_card_rgb(border_rgb=(235, 95, 165), center_rgb=(65, 95, 145))

    p_canon = tmp_path / "bt_canon_F.jpg"
    p_koi = tmp_path / "bt_koi_F.jpg"
    p_pink = tmp_path / "bt_pink_F.jpg"
    Image.fromarray(canon_card).save(p_canon, format="JPEG", quality=95)
    Image.fromarray(slight_var_card).save(p_koi, format="JPEG", quality=95)
    Image.fromarray(true_pink_card).save(p_pink, format="JPEG", quality=95)

    set_name = "2025 Topps Chrome Baseball"
    tmpl_cat = {
        vg.canonical_set_key(set_name): {
            "All Etch": {"front_vecs": [], "back_vecs": [], "cards": {"AE-1": [{"front_path": str(p_canon), "back_path": ""}]}},
            "All Etch - Koi Fish": {"front_vecs": [], "back_vecs": [], "cards": {"AE-1": [{"front_path": str(p_koi), "back_path": ""}]}},
            "All Etch - Pink Foil": {"front_vecs": [], "back_vecs": [], "cards": {"AE-1": [{"front_path": str(p_pink), "back_path": ""}]}},
        }
    }

    # 1. Neutral canonical insert scan MUST stay on "All Etch" (never flipping to Koi Fish or Pink Foil!)
    ver_canon = vg.verify_and_correct_parallel_match(
        front_img=Image.fromarray(slight_var_card),
        front_box=(0, 0, slight_var_card.shape[1], slight_var_card.shape[0]),
        back_img=None,
        back_box=None,
        set_name=set_name,
        card_number="AE-1",
        current_subset="All Etch - Koi Fish",
        valid_subsets=["All Etch", "All Etch - Koi Fish", "All Etch - Pink Foil"],
        ordinary_roots={"All Etch"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert ver_canon["subset"] == "All Etch"
    assert ver_canon["is_ambiguous"] is False

    # 2. Genuine vivid Pink Foil scan clears >= 0.06 margin + explicit Pink border color evidence -> wins!
    ver_pink = vg.verify_and_correct_parallel_match(
        front_img=Image.fromarray(true_pink_card),
        front_box=(0, 0, true_pink_card.shape[1], true_pink_card.shape[0]),
        back_img=None,
        back_box=None,
        set_name=set_name,
        card_number="AE-1",
        current_subset="All Etch",
        valid_subsets=["All Etch", "All Etch - Koi Fish", "All Etch - Pink Foil"],
        ordinary_roots={"All Etch"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert ver_pink["subset"] == "All Etch - Pink Foil"


# ==============================================================================
# 7. SANITIZE `MASTER_CHECKLIST.CSV` POISON PILLS & TIER 4 CONSTRAINTS
# ==============================================================================
def test_checklist_poison_pills_placeholders_buybacks_multiplayer_and_tier4_constraints(sandbox_env, tmp_path, monkeypatch):
    vg = sandbox_env["vg"]
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)

    poison_df = _build_norm_checklist(
        [
            # Placeholder poison pills (Dynamic Duals / Topps Now blank & TBD rows)
            {"Set": "2026 Topps Dynamic Duals", "Subset": "Base", "Card Number": "1", "Player": "", "Team": "New York Yankees"},
            {"Set": "2025 Topps Now", "Subset": "Base", "Card Number": "1", "Player": "TBD", "Team": "Los Angeles Dodgers"},
            {"Set": "2025 Topps Now", "Subset": "Base", "Card Number": "2", "Player": "Unknown", "Team": ""},
            # Buyback & TC/MGR/CL rows
            {"Set": "2026 Topps Baseball", "Subset": "1987 Buyback", "Card Number": "99", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": "Buyback"},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "99", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": "TC, CL"},
            # Multi-player slash/ampersand vs single-player exact card
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "99", "Player": "Aaron Judge / Juan Soto", "Team": "New York Yankees", "Attributes": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "99", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": ""},
        ]
    )

    sanitized = vg.sanitize_checklist_df(poison_df)
    assert len(sanitized) == 4  # All 3 blank/TBD/Unknown rows quarantined!

    row, score, reasons = vg.match_card_identity(
        {
            "full_lines": ["2026 TOPPS BASEBALL", "99", "AARON JUDGE", "NEW YORK YANKEES", "MLBPA"],
            "header_norm": ["99", "AARON JUDGE"],
            "header_inv": [],
            "corner_zoom": ["99"],
            "ricoh_0deg": [],
        },
        poison_df,
    )
    assert row is not None
    # Exact single-player non-buyback non-TC/CL row MUST beat "Aaron Judge / Juan Soto", Buyback, and TC/CL!
    assert row["Player"] == "Aaron Judge"
    assert row["Subset"] == "Base"
    assert row["Attributes"] == ""

    # Tier 4 (`_search_set_visually`) honors sport + recency year + scope_filters constraints
    card_rgb = _make_card_rgb(border_rgb=(30, 120, 210), center_rgb=(180, 60, 60))
    f_p = tmp_path / "t4_f.jpg"
    b_p = tmp_path / "t4_b.jpg"
    Image.fromarray(card_rgb).save(f_p, format="JPEG", quality=95)
    Image.fromarray(card_rgb).save(b_p, format="JPEG", quality=95)

    t4_df = _build_norm_checklist(
        [
            {"Set": "2021 Topps Basketball", "Subset": "Base", "Card Number": "10", "Player": "LeBron James", "Team": "Lakers"},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Dodgers"},
        ]
    )
    t4_par = {
        ("2021 Topps Basketball", "10", "LEBRONJAMES"): ["Base"],
        ("2026 Topps Baseball", "10", "SHOHEIOHTANI"): ["Base"],
    }
    t4_cat = {
        vg.canonical_set_key("2021 Topps Basketball"): {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": str(f_p), "back_path": str(b_p)}]}}
        },
        vg.canonical_set_key("2026 Topps Baseball"): {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": {"10": [{"front_path": str(f_p), "back_path": str(b_p)}]}}
        },
    }
    im_q = Image.fromarray(card_rgb)
    box_q = (0, 0, im_q.width, im_q.height)
    t4_hit = vg._search_set_visually(
        front_img=im_q,
        front_box=box_q,
        back_img=im_q,
        back_box=box_q,
        set_name="2021 Topps Basketball",
        preferred_subset="Base",
        active_root_df=t4_df,
        parallels_map=t4_par,
        template_catalog=t4_cat,
        reviewed_by_card={},
        detected_sport="Baseball",
        allowed_recency_years={2026},
        scope_filters=[{"set": "2026 Topps Baseball", "mode": "all"}],
    )
    assert t4_hit is not None
    assert t4_hit["Set"] == "2026 Topps Baseball"
    assert t4_hit["Player"] == "Shohei Ohtani"


# ==============================================================================
# 8. BATCH PRIOR, `Batch_Confirmed` CACHING, PORTRAIT/LANDSCAPE & TIER 5 AUDIT
# ==============================================================================
def test_batch_prior_disk_reffallback_caching_aspect_orientation_and_tier5_audit(sandbox_env, monkeypatch):
    vg = sandbox_env["vg"]
    set_lib = sandbox_env["set_lib"]

    # A. Soft Batch Set/Subset Prior requires >= 5 confirmed cards
    batch_mem: dict = {}
    for idx in range(1, 5):
        batch_mem[("2026TOPPSBASEBALL", "GOLD", str(idx))] = {
            "set_name": "2026 Topps Baseball",
            "subset": "Gold",
            "confirmed_count": 1,
        }
    assert vg.compute_batch_set_subset_priors(batch_mem, min_confirmed=5)["dominant_set_key"] == ""
    batch_mem[("2026TOPPSBASEBALL", "GOLD", "5")] = {
        "set_name": "2026 Topps Baseball",
        "subset": "Gold",
        "confirmed_count": 1,
    }
    priors = vg.compute_batch_set_subset_priors(batch_mem, min_confirmed=5)
    assert priors["dominant_set_key"] == vg.canonical_set_key("2026 Topps Baseball")
    assert priors["dominant_subset_canon"] == vg.canonical_subset_key("Gold", "2026 Topps Baseball")

    # B. Disk_RefFallback confirmed card caches `Batch_Confirmed` with DINOv2 `front_desc`/`back_desc`
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    ref_folder = set_lib / "Reference_Library" / "2026_Topps_Baseball"
    ref_folder.mkdir(parents=True, exist_ok=True)
    disk_card = _make_card_rgb(border_rgb=(220, 220, 225), center_rgb=(40, 110, 85))
    Image.fromarray(disk_card).save(
        ref_folder / "[2026_Topps_Baseball]_[Base]_[#50]_[Mookie_Betts]_[TCDB50]_F.jpg", format="JPEG", quality=95
    )
    Image.fromarray(disk_card).save(
        ref_folder / "[2026_Topps_Baseball]_[Base]_[#50]_[Mookie_Betts]_[TCDB50]_B.jpg", format="JPEG", quality=95
    )
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", set_lib / "Reference_Library")
    monkeypatch.setattr(sandbox_env["db"], "REFERENCE_TEMPLATES_DIR", set_lib / "Reference_Library")

    df_disk = _build_norm_checklist(
        [{"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "50", "Player": "Mookie Betts", "Team": "Dodgers"}]
    )
    par_disk = {("2026 Topps Baseball", "50", "MOOKIEBETTS"): ["Base"]}
    im_disk = Image.fromarray(disk_card)
    box_disk = (0, 0, im_disk.width, im_disk.height)
    live_mem: dict = {}
    fake_f_desc = {"global_vec": np.ones(8, dtype=np.float32) / np.sqrt(8.0)}
    fake_b_desc = {"global_vec": np.ones(8, dtype=np.float32) / np.sqrt(8.0)}

    res_disk = vg.identify_and_verify_card_pipeline(
        front_img=im_disk,
        back_oriented=im_disk,
        front_box=box_disk,
        back_box=box_disk,
        ocr_bundle={
            "full_lines": ["50", "MOOKIE BETTS"],  # Sub-185 OCR -> confirmed via Tier 2 Disk_RefFallback!
            "header_norm": ["50", "MOOKIE BETTS"],
            "header_inv": [],
            "corner_zoom": ["50"],
            "ricoh_0deg": [],
        },
        active_root_df=df_disk,
        parallels_map=par_disk,
        ordinary_roots={"Base"},
        template_catalog={},  # Empty RAM catalog forces Disk_RefFallback!
        reviewed_by_card={},
        reviewed_parallels={},
        batch_visual_memory=live_mem,
        precomputed_front_desc=fake_f_desc,
        precomputed_back_desc=fake_b_desc,
    )
    assert res_disk["Needs_Review"] is False
    mem_k = (vg.canonical_set_key("2026 Topps Baseball"), "BASE", "50")
    assert mem_k in live_mem
    assert live_mem[mem_k]["front_desc"] is fake_f_desc
    assert live_mem[mem_k]["back_desc"] is fake_b_desc
    assert "Disk_RefFallback" in live_mem[mem_k]["origin_source"] or "T2_VisualConfirmed" in live_mem[mem_k]["origin_source"]

    # C. Portrait vs Landscape learned orientation isolation
    # Portrait learned = 90 CW (for 420x280 fanfold raw -> 280x420 upright portrait),
    # Landscape learned = None -> horizontal card MUST NOT inherit portrait 90 CW!
    orient_mem = {"front": {"portrait": 90, "landscape": None}, "back": {"portrait": 90, "landscape": None}}
    assert vg._resolve_aspect_learned_cw(orient_mem["back"], 420, 280, is_fanfold=True, expected_is_landscape=False) == (
        90,
        "portrait",
    )
    assert vg._resolve_aspect_learned_cw(orient_mem["back"], 420, 280, is_fanfold=True, expected_is_landscape=True) == (
        None,
        "landscape",
    )

    # Verify orient_scan_front_upright with a horizontal card (expected_is_landscape=True) and portrait-only learned memory
    landscape_im = Image.new("RGB", (420, 280), (235, 235, 235))
    monkeypatch.setattr(vg, "_run_rapidocr_detailed", lambda *a, **kw: [])
    monkeypatch.setattr(vg, "orient_front_card_image", lambda im, **kw: (im, 0, "KeepLandscape0"))
    out_f, f_cw, f_rsn = vg.orient_scan_front_upright(
        landscape_im,
        front_box_px=(10, 10, 410, 270),
        scan_feed="flatbed",
        back_is_landscape=True,
        learned_orientation_memory=orient_mem["front"],
    )
    assert f_cw == 0
    assert "BatchLearnedFrontOCR(90deg_CW)" not in f_rsn

    # D. Tier 5 Audit: unconfirmed card with t3_same_card_locked (`ocr=170, sim=0.65`) MUST still invoke Tier 5
    # and record exact `t5_cs` timing + `t5_skip_reason`!
    monkeypatch.setattr(vg, "CARDSIGHT_API_KEY", "")
    monkeypatch.delenv("CARDSIGHT_API_KEY", raising=False)
    vg.RUNTIME_CONFIG["cardsight_api_key"] = ""
    vg.RUNTIME_CONFIG["enable_cardsight_fallback"] = True

    monkeypatch.setattr(vg, "match_card_identity", lambda bundle, df, *a, **kw: (df.iloc[0], 170, "Num+Plr"))
    monkeypatch.setattr(vg, "_extract_enhanced_back_and_front_ocr", lambda *a, **kw: {"full_lines": ["50", "MOOKIE BETTS"]})
    monkeypatch.setattr(
        vg,
        "_verify_candidate_whole_image",
        lambda *a, **kw: {"has_ref": True, "sim": 0.65, "front_sim": 0.65, "back_sim": 0.65, "front_rel": "f.jpg", "back_rel": "", "source": "Ref"},
    )

    res_t5 = vg.identify_and_verify_card_pipeline(
        front_img=im_disk,
        back_oriented=im_disk,
        front_box=box_disk,
        back_box=box_disk,
        ocr_bundle={"full_lines": ["50", "MOOKIE BETTS"]},
        active_root_df=df_disk,
        parallels_map=par_disk,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res_t5["Needs_Review"] is True
    assert res_t5["Tier_Tag"] == "T5_Unconfirmed"
    assert res_t5["t5_skip_reason"] == "missing_api_key"
    assert "T5Skip(missing_api_key)" in res_t5["OCR_Signals"]
    assert "t5_cs" in res_t5["Phase_Timings"]
    assert "t5_cs_s" in res_t5["Phase_Timings"]
