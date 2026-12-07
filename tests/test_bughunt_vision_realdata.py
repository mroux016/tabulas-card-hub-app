from __future__ import annotations

"""
tests/test_bughunt_vision_realdata.py — v0.29.0-beta.8 Vision / OCR / ID bug-hunt regression suite (Worker 1).

100% self-contained in pytest `tmp_path`. Optionally samples READ-ONLY real Reference_Library JPEGs from
`D:\\Tabulas Set Library` when present (skipped otherwise); every write goes to `tmp_path`.
"""

import csv
import json
import os
from pathlib import Path
import warnings

import cv2
import numpy as np
from PIL import Image
import pytest


@pytest.fixture()
def iso_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base = tmp_path / "hub"
    lib = tmp_path / "lib"
    arc = tmp_path / "arc"
    vault = tmp_path / "vault"
    for p in (
        base / "Data" / "Checklists_and_Resources",
        base / "Data" / "Inventory_Management",
        base / "Cache" / "System",
        lib / "Reference_Library",
        lib / "_My_Collection",
        arc,
        vault,
    ):
        p.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")

    def _no_http(*_a, **_kw):
        raise AssertionError("Outbound HTTP is forbidden in this suite")

    try:
        import requests

        monkeypatch.setattr(requests, "get", _no_http, raising=False)
        monkeypatch.setattr(requests, "post", _no_http, raising=False)
    except Exception:
        pass

    yield {"base": base, "lib": lib, "ref": lib / "Reference_Library", "rev": lib / "_My_Collection", "tmp": tmp_path}

    from Core.catalog_mmap import close_all_catalog_readers

    close_all_catalog_readers()


def _write_checklist(path: Path, rows: list[dict[str, str]]) -> None:
    cols = ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


# ==============================================================================
# 1. DESIGN_FAMILY_ROOT: pure Base parallels must NEVER split into phantom insert families
# ==============================================================================
@pytest.mark.parametrize(
    "subset",
    [
        "White Refractor",
        "White Lava Refractor",
        "Dark Green Border",
        "Light Purple Border",
        "Ray Wave Refractor",
        "Blue Ray Wave Refractor",
        "Red White and Blue",
        "Red White & Blue Refractor",
        "Father s Day Powder Blue",
        "Mother\u2019s Day Hot Pink",
        "Printing Plates Black",
        "Forest Camo",
        "Navy Camo",
        "Snow Camo",
        "Tie Dye Geometric Refractor",
    ],
)
def test_base_parallels_resolve_to_base_family(subset: str) -> None:
    from Core.catalog_mmap import resolve_design_family_root

    fam, full_sub, is_dist = resolve_design_family_root(subset)
    assert fam == "Base", f"{subset!r} split into phantom family {fam!r}"
    assert is_dist is False
    assert full_sub


@pytest.mark.parametrize(
    "subset,expected",
    [
        ("Golden Mirror Image Variation SSP", "Golden Mirror"),
        ("True Photo Variation", "True Photo"),
        ("Dugout Peeks", "Dugout Peeks"),
        ("Companion Cards (Series One)", "Companion Cards"),
    ],
)
def test_distinct_variations_stay_distinct(subset: str, expected: str) -> None:
    from Core.catalog_mmap import resolve_design_family_root

    fam, _, is_dist = resolve_design_family_root(subset)
    assert fam == expected and is_dist is True


def test_known_insert_root_not_collapsed_to_base() -> None:
    from Core.catalog_mmap import resolve_design_family_root

    fam, _, is_dist = resolve_design_family_root("Gold Star", known_insert_roots={"Gold Star"})
    assert fam != "Base" and is_dist is True


# ==============================================================================
# 2. CMP extraction: 5-digit CMP must never glue a trailing copyright year
# ==============================================================================
@pytest.mark.parametrize(
    "blob,expected",
    [
        ("CODE#CMP12345 \u00a9 2025 THE TOPPS COMPANY", "CMP12345"),
        ("WWW.TOPPS.COM.CODE#CMP12345\u00a92025THETOPPS", "CMP12345"),
        ("CODE#CMP104577.", "CMP104577"),
        ("CODE#CMPO88141", "CMP088141"),
        ("CODE#CMP1356666", "CMP1356666"),
    ],
)
def test_cmp_5_to_9_no_copyright_year_glue(blob: str, expected: str) -> None:
    from Core.catalog_mmap import extract_cmp_code_5_to_9
    import Core.vision_grader as vg

    assert extract_cmp_code_5_to_9(blob) == expected
    assert vg._extract_cmp_code_from_blob(blob) == expected


# ==============================================================================
# 3. Unicode folding: stroke/ligature letters, Cyrillic homoglyphs, curly quotes & dashes
# ==============================================================================
def test_unicode_folding_player_tokens_and_parallel_text() -> None:
    from Core.catalog_mmap import _extract_player_tokens, _fold_unicode_ascii, _norm_folded
    from Core.parallel_inference import _normalize_parallel_text

    assert "HOJLUND" in _extract_player_tokens("Rasmus H\u00f8jlund")
    assert "ODEGAARD" in _extract_player_tokens("Martin \u00d8degaard")
    assert "ACUNA" in _extract_player_tokens("Ronald Acu\u00f1a Jr.")
    assert "LEWANDOWSKI" in _extract_player_tokens("Robert Lewandowski")
    assert _norm_folded("\u0141ukasz") == "LUKASZ"
    assert _norm_folded("Pel\u0435") == _norm_folded("Pele")  # Cyrillic U+0435
    assert _fold_unicode_ascii("O\u2019Neill 1990\u201391") == "O'Neill 1990-91"
    assert _normalize_parallel_text("O\u2019Neill \u2013 Gold") == _normalize_parallel_text("O'Neill - Gold")


# ==============================================================================
# 4. Image coercion torture matrix (shape / dtype / mode / NaN) across all owned modules
# ==============================================================================
def _torture_cases() -> list[tuple[str, object]]:
    rng = np.random.default_rng(7)
    rgb = rng.integers(30, 220, size=(140, 100, 3), dtype=np.uint8)
    return [
        ("gray2d", rgb[:, :, 0].copy()),
        ("gray3d_1ch", rgb[:, :, :1].copy()),
        ("la_2ch", rgb[:, :, :2].copy()),
        ("rgba", np.dstack([rgb, np.full(rgb.shape[:2], 255, np.uint8)])),
        ("u16_hi_byte", rgb.astype(np.uint16) << 8),
        ("f32_01", rgb.astype(np.float32) / 255.0),
        ("f32_nan", np.where(rgb > 210, np.nan, rgb.astype(np.float32))),
        ("pil_L", Image.fromarray(rgb[:, :, 0], mode="L")),
        ("pil_P", Image.fromarray(rgb, mode="RGB").convert("P")),
        ("pil_CMYK", Image.fromarray(rgb, mode="RGB").convert("CMYK")),
    ]


@pytest.mark.parametrize("case_name,img", _torture_cases())
def test_coercers_return_valid_3ch_uint8_without_warnings(case_name: str, img: object) -> None:
    from Core import centering_calibration, copy_stacker, parallel_inference, prototype_composites
    import Core.multifeed_detector as md
    import Core.vision_grader as vg

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        outs = {
            "proto": prototype_composites._coerce_bgr(img),
            "cent": centering_calibration._coerce_bgr(img),
            "par": parallel_inference._ensure_rgb_uint8(img),
            "vg": vg._coerce_id_crop_rgb(img),
            "stack": copy_stacker._to_bgr_array(img, max_long_side=0) if isinstance(img, np.ndarray) else copy_stacker._to_bgr_array(img),
            "multi": md._to_fast_work_bgr(img),
        }
    for name, out in outs.items():
        assert isinstance(out, np.ndarray), f"{case_name}/{name} returned {type(out)}"
        assert out.ndim == 3 and out.shape[2] == 3 and out.dtype == np.uint8, f"{case_name}/{name}: {out.shape} {out.dtype}"
        if case_name in ("u16_hi_byte", "f32_01"):
            assert float(np.std(out)) > 5.0, f"{case_name}/{name} collapsed to uniform"


@pytest.mark.parametrize("case_name,img", _torture_cases())
def test_vision_pipelines_survive_torture_inputs(case_name: str, img: object) -> None:
    from Core import catalog_mmap, centering_calibration, copy_stacker, parallel_inference, prototype_composites
    import Core.multifeed_detector as md

    prototype_composites.extract_card_dual_vectors(img, img)
    centering_calibration.compute_borderless_dual_anchor_centering(img, img, base_ref_front_bgr=img)
    centering_calibration.infer_frame_edge_polarity(img, [0.0, 0.0, 1.0, 1.0], [0.05, 0.05, 0.90, 0.90])
    parallel_inference.locate_inner_card_in_toploader(img, holder_type="toploader")
    copy_stacker.extract_copy_stack_signature(img, img)
    md.detect_multifeed_pair(img, img)
    catalog_mmap.extract_cmp_from_back_image_2p5x(img, ocr_fn=lambda _x: [])


@pytest.mark.parametrize("mode", ["L", "LA", "P", "RGBA", "CMYK"])
def test_pregrade_and_side_centering_accept_non_rgb_pil(mode: str) -> None:
    import Core.vision_grader as vg

    rng = np.random.default_rng(3)
    base = Image.fromarray(rng.integers(30, 220, size=(280, 200, 3), dtype=np.uint8), mode="RGB")
    pim = base.convert(mode)
    vg._measure_side_centering(pim, (10, 10, 190, 270))
    vg.estimate_card_pregrade(pim, pim, front_box=(10, 10, 190, 270), back_box=(10, 10, 190, 270), card_meta={"is_borderless_front": True})


def test_vector_guards_nan_and_zero_norm() -> None:
    from Core import copy_stacker, parallel_inference, prototype_composites

    bad = np.array([np.nan, np.inf, 1.0, -np.inf], dtype=np.float32)
    zero = np.zeros(4, dtype=np.float32)
    for v in (prototype_composites._l2_norm(bad), parallel_inference._l2_normalize(bad), parallel_inference._l2_normalize_rows(np.stack([bad, zero]))):
        assert np.all(np.isfinite(v))
    assert np.allclose(prototype_composites._l2_norm(zero), 0.0)
    assert np.isfinite(copy_stacker._cosine_sim(bad, bad))
    assert copy_stacker._cosine_sim(zero, bad) == 0.0
    assert np.isfinite(copy_stacker._normalized_patch_ncc(bad.reshape(2, 2), bad.reshape(2, 2)))


# ==============================================================================
# 5. 2-line card-number stitching from RapidOCR geometry (box + cx/cy fallback)
# ==============================================================================
def test_stitch_two_line_card_number_from_detailed_items() -> None:
    import Core.vision_grader as vg

    items_box = [
        {"text": "90CB-", "box": [100, 100, 250, 144]},
        {"text": "NEWYORKYANKEES", "box": [300, 100, 650, 134]},
        {"text": "11", "box": [130, 150, 216, 220]},
    ]
    assert "90CB-11" in vg.stitch_vertical_card_number_boxes(items_box)

    # Legacy `_run_rapidocr_detailed` dicts without `box` (normalized cx/cy + pixel bw/bh)
    items_c = [
        {"text": "90CB-", "cx": 0.175, "cy": 0.122, "bw": 150.0, "bh": 44.0},
        {"text": "11", "cx": 0.173, "cy": 0.185, "bw": 86.0, "bh": 70.0},
    ]
    assert "90CB-11" in vg.stitch_vertical_card_number_boxes(items_c)


# ==============================================================================
# 6. Catalog end-to-end: single Base family across parallels, stitched-cnum P1 triage, Unicode lookup
# ==============================================================================
def test_catalog_family_split_triage_and_unicode(iso_env: dict[str, Path]) -> None:
    from Core.catalog_mmap import ensure_shared_catalog

    chk = iso_env["base"] / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    s = "2025 Topps Chrome Baseball"
    rows = []
    for sub in ("Base", "Refractor", "White Refractor", "Ray Wave Refractor", "Red White & Blue Refractor", "Printing Plates Black"):
        rows.append({"Set": s, "Subset": sub, "Card Number": "50", "Player": "Rasmus H\u00f8jlund", "Team": "Man Utd"})
    rows.append({"Set": s, "Subset": "1990 Topps Baseball 35th Anniversary", "Card Number": "90CB-11", "Player": "Aaron Judge", "Team": "New York Yankees"})
    _write_checklist(chk, rows)

    rdr = ensure_shared_catalog(base_dir=iso_env["base"], checklist_path=chk, inventory_path=iso_env["base"] / "missing.csv")
    fams = rdr.get_design_family_roots(s, card_number="50")
    assert list(fams) == ["Base"], f"phantom families: {fams}"
    assert len(rdr.get_parallels_by_set_card(s, "50", design_family_root="Base")) == 6

    hits = rdr.lookup_by_card_and_player(None, player_tokens="Hojlund")
    assert hits and hits[0]["Card_Number"] == "50"

    tri = rdr.score_stage1_triage(
        {
            "stitched_box_cnums": ["90CB-11"],
            "full_lines": ["90CB-", "NEWYORKYANKEES", "11", "DRFTD:YANKEES #1-JUNE,2013", "BORN: 4/26/92", "Aaron Judge"],
        }
    )
    assert tri["top_candidates"][0]["Card_Number"] == "90CB-11"
    assert tri["priority_lane"] == 1, tri


def test_catalog_readonly_uri_never_creates_sidecars(iso_env: dict[str, Path]) -> None:
    from Core.catalog_mmap import _open_readonly_mmap_sqlite
    import sqlite3

    db = iso_env["tmp"] / "ro dir #1" / "cat.sqlite3"
    db.parent.mkdir(parents=True)
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE t (x INTEGER)")
    c.commit()
    c.close()
    ro = _open_readonly_mmap_sqlite(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO t VALUES (1)")
    finally:
        ro.close()
    assert not Path(str(db) + "-wal").exists()


# ==============================================================================
# 7. Prototype template discovery: 48-char truncated `[Set]` bracket + `.webp`
# ==============================================================================
def test_discover_templates_recovers_truncated_set_and_webp(iso_env: dict[str, Path]) -> None:
    from Core.config import canonical_set_key
    from Core.prototype_composites import _discover_set_template_pairs_in_folders, _scan_set_folder_fingerprints

    folder = "2025_Topps_Chrome_Sapphire_Edition_Formula_1_Racing"
    trunc = "2025_Topps_Chrome_Sapphire_Edition_Formula_1_Rac"
    sdir = iso_env["ref"] / folder
    sdir.mkdir(parents=True)
    img = Image.fromarray(np.full((140, 100, 3), 128, np.uint8))
    for side in ("F", "B"):
        img.save(sdir / f"[{trunc}]_[Base]_[#7]_[Lando_Norris]_[TCDB123456]_{side}.jpg")
        img.save(sdir / f"[{trunc}]_[Base]_[#8]_[Oscar_Piastri]_[TCDB123457]_{side}.webp")

    fps = _scan_set_folder_fingerprints(iso_env["ref"])
    assert fps[folder]["jpg_count"] == 4
    full_key = canonical_set_key(folder.replace("_", " "))
    disc = _discover_set_template_pairs_in_folders(iso_env["ref"], {folder})
    assert full_key in disc, f"keys={list(disc)}"
    assert len(disc[full_key]) == 2
    assert all(it["set_raw"].endswith("Racing") and it["back_path"] is not None for it in disc[full_key])


# ==============================================================================
# 8. Template index cache keyed by directory (no stale cross-dir cache, no live cache writes)
# ==============================================================================
def test_template_index_cache_is_keyed_by_dirs(iso_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.vision_grader as vg

    monkeypatch.setattr(vg, "ensure_directories", lambda *a, **k: None)
    monkeypatch.setattr(vg, "FEATURE_CACHE_FILE", iso_env["tmp"] / "feat_cache.pkl")
    monkeypatch.setattr(vg, "_MEM_TEMPLATE_CACHE", None)
    monkeypatch.setattr(vg, "_MEM_TEMPLATE_CACHE_KEY", None)

    img = Image.fromarray(np.full((140, 100, 3), 90, np.uint8))
    dir_a = iso_env["tmp"] / "refA"
    dir_b = iso_env["tmp"] / "refB"
    for d, cn in ((dir_a, "1"), (dir_b, "2")):
        sd = d / "2025_Topps_Baseball"
        sd.mkdir(parents=True)
        img.save(sd / f"[2025_Topps_Baseball]_[Base]_[#{cn}]_[Player_{cn}]_[TCDB9{cn}]_F.webp")
    empty_rev = iso_env["tmp"] / "rev_empty"
    empty_rev.mkdir()

    cat_a = vg.index_set_templates_and_reviewed_cards(templates_dir=dir_a, reviewed_dir=empty_rev)[0]
    cat_b = vg.index_set_templates_and_reviewed_cards(templates_dir=dir_b, reviewed_dir=empty_rev)[0]
    assert cat_a is not cat_b
    assert json.dumps(cat_a, default=str) != json.dumps(cat_b, default=str)
    assert not (iso_env["tmp"] / "feat_cache.pkl").exists()


# ==============================================================================
# 9. Multifeed: opaque near-square body still flagged; quarantine manifest kept out of the image folder
# ==============================================================================
def test_multifeed_opaque_square_flagged_and_manifest_sidecar(iso_env: dict[str, Path]) -> None:
    import Core.multifeed_detector as md

    d = iso_env["tmp"] / "mf"
    d.mkdir()
    body = np.full((420, 396, 3), 18, dtype=np.uint8)
    body[20:400, 18:378] = (180, 135, 85)
    fp, bp = d / "PS_0003_F.png", d / "PS_0003_B.png"
    cv2.imwrite(str(fp), body)
    cv2.imwrite(str(bp), body)
    res = md.detect_multifeed_pair(fp, bp)
    assert res["is_multifeed"] is True and "extreme_feed_geometry" in res["signals"]

    q_root = iso_env["tmp"] / "_Quarantine_Multifeeds"
    q = md.quarantine_or_delete_multifeed_files([fp, bp], "Batch_A", quarantine_root=q_root, signals=res["signals"])
    assert q["ok"] is True
    assert sorted(p.name for p in (q_root / "Batch_A").iterdir()) == ["PS_0003_B.png", "PS_0003_F.png"]
    assert (q_root / ".Batch_A_quarantine_manifest.json").is_file()


def test_multifeed_clean_single_card_not_flagged(iso_env: dict[str, Path]) -> None:
    import Core.multifeed_detector as md

    d = iso_env["tmp"] / "single"
    d.mkdir()
    f = np.full((520, 380, 3), 18, dtype=np.uint8)
    f[20:500, 18:362] = (60, 120, 210)
    b = np.full((520, 380, 3), 18, dtype=np.uint8)
    b[20:500, 18:362] = (238, 238, 235)
    cv2.imwrite(str(d / "PS_0001_F.png"), f)
    cv2.imwrite(str(d / "PS_0001_B.png"), b)
    assert md.detect_multifeed_pair(d / "PS_0001_F.png", d / "PS_0001_B.png")["is_multifeed"] is False


# ==============================================================================
# 10. Optional READ-ONLY real Reference_Library sample (skipped when the live library is absent)
# ==============================================================================
_LIVE_REF = Path(os.environ.get("TABULAS_BUGHUNT_LIVE_REF", r"D:\Tabulas Set Library\Reference_Library"))


@pytest.mark.skipif(not _LIVE_REF.is_dir(), reason="Live Reference_Library not present")
def test_live_reference_sample_readonly_dual_vectors_finite() -> None:
    from Core import prototype_composites

    sampled = 0
    for set_dir in sorted(p for p in _LIVE_REF.iterdir() if p.is_dir())[:6]:
        for img_p in sorted(set_dir.glob("*_F.jpg"))[:2]:
            buf = np.fromfile(str(img_p), dtype=np.uint8)
            bgr = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
            if bgr is None:
                continue
            dual = prototype_composites.extract_card_dual_vectors(bgr, bgr)
            for k in ("subject_vec", "patch_grid_8x12", "finish_vec"):
                assert np.all(np.isfinite(np.asarray(dual[k], dtype=np.float32))), f"{img_p.name}:{k}"
            sampled += 1
    assert sampled > 0
