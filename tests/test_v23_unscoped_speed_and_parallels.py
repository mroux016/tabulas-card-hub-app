from __future__ import annotations

import csv
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw

import Core.config as cfg
import Core.database as db
import Core.neural_vision as nv
import Core.parallel_inference as pi
import Core.review_api_helpers as rah
import Core.scope_filters as sf
import Core.vision_grader as vg


def _isolate_sandbox_paths(tmp_path: Path, monkeypatch) -> dict[str, Path]:
    base_dir = tmp_path / "tabulas_base"
    lib_dir = tmp_path / "tabulas_set_lib"
    arch_dir = tmp_path / "tabulas_archive"
    data_dir = base_dir / "Data"
    chk_res_dir = data_dir / "Checklists_and_Resources"
    batches_dir = base_dir / "Uncommitted_Batches"
    cache_dir = base_dir / "Cache"
    ref_dir = lib_dir / "Reference_Library"
    rev_dir = lib_dir / "_My_Collection"

    for p in (chk_res_dir, batches_dir, cache_dir / "System", cache_dir / "Checklists", ref_dir, rev_dir, arch_dir):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arch_dir))

    chk_path = chk_res_dir / "Master_Checklist.csv"
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", rev_dir, raising=False)
    monkeypatch.setattr(db, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(db, "CHECKLIST_CACHE_FILE", cache_dir / "Checklists" / "master_checklist.pkl", raising=False)
    monkeypatch.setattr(vg, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", rev_dir, raising=False)
    monkeypatch.setattr(nv, "is_neural_embeddings_enabled", lambda: False)

    sf.clear_scope_filter_caches()
    vg.clear_reference_tolerant_index()
    db._CACHED_CHECKLIST_TUPLE = None
    db._CACHED_CHECKLIST_MTIME = None

    return {
        "base_dir": base_dir,
        "chk_path": chk_path,
        "batches_dir": batches_dir,
        "ref_dir": ref_dir,
        "rev_dir": rev_dir,
    }


def _make_patterned_card_rgb(
    border_rgb: tuple[int, int, int],
    *,
    width: int = 300,
    height: int = 420,
    seed: int = 42,
    refractor_sheen: bool = False,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.zeros((height, width, 3), dtype=np.uint8)
    img[:, :] = np.array(border_rgb, dtype=np.uint8)

    if refractor_sheen:
        yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
        wave_r = 38.0 * np.sin((xx + yy) * 0.065)
        wave_g = 38.0 * np.sin((xx - yy) * 0.065 + 2.1)
        wave_b = 38.0 * np.sin((xx * 0.5 + yy) * 0.08 + 4.2)
        sheen = np.stack([wave_r, wave_g, wave_b], axis=-1)
        img = np.clip(img.astype(np.float32) + sheen, 0, 255).astype(np.uint8)

    # Distinct inner player photo (inset 10% so 3%-9% ring measures the card border cleanly)
    bx = int(round(width * 0.10))
    by = int(round(height * 0.10))
    ph_h, ph_w = height - 2 * by, width - 2 * bx
    grid = rng.integers(55, 200, size=(14, 10, 3), dtype=np.uint8)
    photo = np.array(
        Image.fromarray(grid).resize((ph_w, ph_h), Image.Resampling.BILINEAR),
        dtype=np.uint8,
    )
    img[by : height - by, bx : width - bx] = photo

    # Crisp frame line around photo
    pil_im = Image.fromarray(img)
    drw = ImageDraw.Draw(pil_im)
    drw.rectangle([bx, by, width - bx - 1, height - by - 1], outline=(30, 35, 45), width=2)
    return np.array(pil_im, dtype=np.uint8)


def _wrap_in_bright_toploader(card_rgb: np.ndarray, pad_frac: float = 0.13) -> np.ndarray:
    ch, cw = card_rgb.shape[:2]
    px = int(round(cw * pad_frac))
    py = int(round(ch * pad_frac))
    tw, th = cw + 2 * px, ch + 2 * py
    holder = np.full((th, tw, 3), (239, 243, 249), dtype=np.uint8)
    # Realistic clear plastic haze/glare veil over the card inside the toploader
    card_hazy = np.clip(card_rgb.astype(np.float32) * 0.84 + 34.0, 0, 255).astype(np.uint8)
    holder[py : py + ch, px : px + cw] = card_hazy
    holder[:2, :] = (250, 252, 255)
    holder[-2:, :] = (250, 252, 255)
    holder[:, :2] = (250, 252, 255)
    holder[:, -2:] = (250, 252, 255)
    return holder


def test_unscoped_120k_checklist_index_sub20ms_and_zero_per_card_df_copies(tmp_path, monkeypatch):
    _isolate_sandbox_paths(tmp_path, monkeypatch)

    # Build a 120,000-row un-deduplicated checklist spanning multiple years, sports, parallels, and inserts
    sets = [
        "2026 Topps Baseball",
        "2025 Topps Chrome Baseball",
        "2025 Bowman Basketball",
        "2024 Topps Football",
        "2022 Upper Deck Hockey",
    ]
    parallels = ["Base", "Gold", "Pink", "Blue", "Green", "Orange", "Purple", "Aqua", "Black", "Chrome Refractor"]

    n_roots = 12_000
    rows_data = {
        "Set": [],
        "Subset": [],
        "Card Number": [],
        "Player": [],
        "Team": [],
        "Print Run": [],
        "Attributes": [],
    }
    for i in range(n_roots):
        s_name = sets[i % len(sets)]
        if i == 15:
            cnum = "SMLB-15"
            plr = "Shohei Ohtani"
            subs = ["Stars of MLB", "Stars of MLB Red", "Stars of MLB Black"]
        elif i == 25:
            cnum = "91C-12"
            plr = "Bobby Witt Jr"
            subs = ["1991 Topps Baseball Chrome", "1991 Topps Baseball Chrome Gold"]
        else:
            cnum = str((i % 2400) + 1)
            plr = f"PlayerFirst{i} Surname{i}"
            subs = parallels
        tm = "Los Angeles Dodgers" if i == 15 else f"Team{i % 30}"
        for sub in subs:
            pr = "2026" if sub == "Gold" else ("75" if sub == "Black" else "")
            rows_data["Set"].append(s_name)
            rows_data["Subset"].append(sub)
            rows_data["Card Number"].append(cnum)
            rows_data["Player"].append(plr)
            rows_data["Team"].append(tm)
            rows_data["Print Run"].append(pr)
            rows_data["Attributes"].append("RC" if i % 7 == 0 else "")

    checklist_df = pd.DataFrame(rows_data)
    assert len(checklist_df) >= 100_000

    # One-time per-worker index build
    idx_bundle = sf.get_or_build_unscoped_checklist_index(
        checklist_df,
        cmp_code_map={"CMP088711": ("2026 Topps Baseball", "Base")},
    )
    root_df = idx_bundle["unscoped_root_checklist_df"]
    assert len(root_df) == n_roots
    assert "CMP088711" in idx_bundle["by_cmp_code"]
    assert "SMLB15" in idx_bundle["by_exact_card_num"]
    assert "91C12" in idx_bundle["by_exact_card_num"]
    assert len(idx_bundle["by_set_and_card_num"][(cfg.canonical_set_key("2026 Topps Baseball"), "SMLB15")]) == 3
    assert "OHTANI" in idx_bundle["by_player_token"]

    # Pre-warm size filter once (simulating worker card #1 setup)
    _ = pi.filter_candidates_by_card_size(root_df, "standard", size_confidence=0.95)

    # Spy on DataFrame.copy to guarantee ZERO full-DataFrame copies per card
    large_df_copies = []
    orig_copy = pd.DataFrame.copy

    def _spy_copy(self, deep: bool = True):
        if len(self) >= 1000:
            large_df_copies.append(len(self))
        return orig_copy(self, deep=deep)

    monkeypatch.setattr(pd.DataFrame, "copy", _spy_copy)

    test_bundles = [
        {
            "full_lines": ["SMLB-15", "SHOHEI OHTANI", "LOS ANGELES DODGERS", "MAJOR LEAGUE BASEBALL"],
            "header_norm": ["SMLB-15", "SHOHEI OHTANI"],
            "header_inv": [],
            "corner_zoom": ["SMLB-15"],
            "ricoh_0deg": [],
        },
        {
            "full_lines": ["91C-12", "BOBBY WITT JR", "BASEBALL BATTING RECORD"],
            "header_norm": ["91C-12", "BOBBY WITT JR"],
            "header_inv": [],
            "corner_zoom": ["91C-12"],
            "ricoh_0deg": [],
        },
        {
            "full_lines": ["501", "PLAYERFIRST500 SURNAME500", "CMP088711", "SERIES ONE"],
            "header_norm": ["501", "PLAYERFIRST500 SURNAME500"],
            "header_inv": [],
            "corner_zoom": ["501"],
            "ricoh_0deg": [],
        },
    ]

    expected_cnums = ["SMLB-15", "91C-12", "501"]
    for tb, exp_cn in zip(test_bundles, expected_cnums):
        t_start = time.perf_counter()
        u_hit = sf.get_or_build_unscoped_checklist_index(checklist_df)
        row_m, sc_m, _rsn_m = vg.match_card_identity(tb, u_hit["unscoped_root_checklist_df"])
        sibs = u_hit["by_set_and_card_num"].get(
            (cfg.canonical_set_key(str(row_m["Set"])), cfg.norm(str(row_m["Card Number"]))), []
        )
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0

        assert row_m is not None
        assert str(row_m["Card Number"]) == exp_cn
        assert sc_m >= 120
        assert len(sibs) >= 2
        assert elapsed_ms < 20.0, f"Per-card unscoped lookup+meta took {elapsed_ms:.2f}ms (expected <20ms)"

    assert large_df_copies == [], f"Expected zero full-DF copies per card, got {large_df_copies}"


def test_visual_rescue_chrome_refractor_preserved_never_overwritten_to_base(tmp_path, monkeypatch):
    env = _isolate_sandbox_paths(tmp_path, monkeypatch)

    set_name = "2025 Topps Chrome Update"
    set_dir = env["ref_dir"] / set_name.replace(" ", "_")
    set_dir.mkdir(parents=True, exist_ok=True)

    # Base has plain matte border + photo seed 101; Chrome Refractor has prismatic border + photo seed 202
    base_rgb = _make_patterned_card_rgb((232, 232, 232), seed=101, refractor_sheen=False)
    ref_rgb = _make_patterned_card_rgb((195, 205, 220), seed=202, refractor_sheen=True)
    back_rgb = _make_patterned_card_rgb((242, 242, 242), seed=303, refractor_sheen=False)

    f_base_fn, b_base_fn = cfg.build_template_image_filenames(set_name, "Base", "720", "Tommy Edman", "720001")
    f_ref_fn, b_ref_fn = cfg.build_template_image_filenames(set_name, "Chrome Refractor", "720", "Tommy Edman", "720002")
    Image.fromarray(base_rgb).save(set_dir / f_base_fn, quality=95)
    Image.fromarray(back_rgb).save(set_dir / b_base_fn, quality=95)
    Image.fromarray(ref_rgb).save(set_dir / f_ref_fn, quality=95)
    Image.fromarray(back_rgb).save(set_dir / b_ref_fn, quality=95)

    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "720", "Player": "Tommy Edman", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Chrome Refractor", "Card Number": "720", "Player": "Tommy Edman", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink Refractor", "Card Number": "720", "Player": "Tommy Edman", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
    ]
    with open(env["chk_path"], "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(chk_rows[0].keys()))
        w.writeheader()
        w.writerows(chk_rows)

    root_df, parallels_map, ordinary_roots, print_run_map = db.load_master_checklist(env["chk_path"], force_reload=True)
    tmpl_cat, rev_cards, rev_pars = vg.index_set_templates_and_reviewed_cards(
        env["ref_dir"], env["rev_dir"], lazy_vectors=True
    )

    scan_front_pil = Image.fromarray(ref_rgb)
    scan_back_pil = Image.fromarray(back_rgb)

    # Test Tier-2 Visual Rescue (OCR < 185) AND Tier-1 OCR Lock (OCR >= 185)
    for ocr_bundle in (
        {
            "full_lines": ["720", "TOMMY EDMAN", "DODGERS BASEBALL"],
            "header_norm": ["720", "TOMMY EDMAN"],
            "header_inv": [],
            "corner_zoom": [],
            "ricoh_0deg": [],
        },
        {
            "full_lines": ["720", "TOMMY EDMAN", "LOS ANGELES DODGERS", "MAJOR LEAGUE BASEBALL"],
            "header_norm": ["720", "TOMMY EDMAN"],
            "header_inv": [],
            "corner_zoom": ["720"],
            "ricoh_0deg": [],
        },
    ):
        res = vg.identify_and_verify_card_pipeline(
            front_img=scan_front_pil,
            back_oriented=scan_back_pil,
            front_box=(0, 0, scan_front_pil.width, scan_front_pil.height),
            back_box=(0, 0, scan_back_pil.width, scan_back_pil.height),
            ocr_bundle=ocr_bundle,
            active_root_df=root_df,
            parallels_map=parallels_map,
            ordinary_roots=ordinary_roots,
            template_catalog=tmpl_cat,
            reviewed_by_card=rev_cards,
            reviewed_parallels=rev_pars,
            print_run_map=print_run_map,
        )
        assert res["Card_Number"] == "720"
        assert res["Player"] == "Tommy Edman"
        assert res["Subset"] == "Chrome Refractor", f"Expected Chrome Refractor, got {res['Subset']} ({res['OCR_Signals']})"
        assert res["Needs_Review"] is False, f"Unexpected review flag: {res.get('Review_Reason')}"


def test_toploader_colored_borders_resolve_parallel_in_stage1_when_base_sim_low(tmp_path, monkeypatch):
    env = _isolate_sandbox_paths(tmp_path, monkeypatch)

    set_name = "2026 Topps Baseball"
    set_dir = env["ref_dir"] / set_name.replace(" ", "_")
    set_dir.mkdir(parents=True, exist_ok=True)

    # Shared player composition (seed=77), with parallel color tint across border + graphic accents
    # (matching real Topps Pink/Gold/Blue foil/parallel cards where Base vis_sim drops < 0.72!)
    def _tinted_parallel(bdr: tuple[int, int, int], tint_wt: float) -> np.ndarray:
        card = _make_patterned_card_rgb(bdr, seed=77)
        if tint_wt > 0:
            ch, cw = card.shape[:2]
            bx, by = int(cw * 0.10), int(ch * 0.10)
            tint_arr = np.array(bdr, dtype=np.float32)
            card[by : ch - by, bx : cw - bx] = np.clip(
                card[by : ch - by, bx : cw - bx].astype(np.float32) * (1.0 - tint_wt) + tint_arr * tint_wt,
                0,
                255,
            ).astype(np.uint8)
        return card

    base_rgb = _tinted_parallel((242, 242, 242), 0.0)
    pink_rgb = _tinted_parallel((236, 65, 155), 0.42)
    gold_rgb = _tinted_parallel((224, 174, 28), 0.42)
    blue_rgb = _tinted_parallel((28, 102, 232), 0.42)
    back_rgb = _make_patterned_card_rgb((240, 240, 240), seed=88)

    Image.fromarray(base_rgb).save(set_dir / "2026_Topps_Baseball_Base_#42_Mookie_Betts_F.jpg", quality=95)
    Image.fromarray(back_rgb).save(set_dir / "2026_Topps_Baseball_Base_#42_Mookie_Betts_B.jpg", quality=95)
    Image.fromarray(pink_rgb).save(set_dir / "2026_Topps_Baseball_[Pink]_#42_Mookie_Betts_F.jpg", quality=95)
    # Also test `[Subset]` subfolder discovery (`<Set>/Gold/` and `<Set>/Blue/`)
    (set_dir / "Gold").mkdir(exist_ok=True)
    (set_dir / "Blue").mkdir(exist_ok=True)
    Image.fromarray(gold_rgb).save(set_dir / "Gold" / "2026_Topps_Baseball_[Gold]_#42_Mookie_Betts_F.jpg", quality=95)
    Image.fromarray(blue_rgb).save(set_dir / "Blue" / "#42_F.jpg", quality=95)

    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "42", "Player": "Mookie Betts", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink", "Card Number": "42", "Player": "Mookie Betts", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Gold", "Card Number": "42", "Player": "Mookie Betts", "Team": "Los Angeles Dodgers", "Print Run": "2026", "Attributes": ""},
        {"Set": set_name, "Subset": "Blue", "Card Number": "42", "Player": "Mookie Betts", "Team": "Los Angeles Dodgers", "Print Run": "150", "Attributes": ""},
    ]
    with open(env["chk_path"], "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(chk_rows[0].keys()))
        w.writeheader()
        w.writerows(chk_rows)

    root_df, parallels_map, ordinary_roots, print_run_map = db.load_master_checklist(env["chk_path"], force_reload=True)
    # Deliberately omit parallel refs from `tmpl_cat` (only `Base` in `tmpl_cat`) so:
    #   1) initial `[Base]` check against the toploader-wrapped scan gets depressed `vis_sim < 0.72`
    #   2) `detect_parallel_variant` discovers `[Pink]` / `[Gold]` / `[Blue]` directly from disk via `collect_reference_variants_for_card`!
    s_key = cfg.canonical_set_key(set_name)
    base_only_cat = {
        s_key: {
            "Base": {
                "front_vecs": [],
                "back_vecs": [],
                "cards": {
                    "42": [{
                        "front_path": str(set_dir / "2026_Topps_Baseball_Base_#42_Mookie_Betts_F.jpg"),
                        "back_path": str(set_dir / "2026_Topps_Baseball_Base_#42_Mookie_Betts_B.jpg"),
                    }]
                },
            }
        }
    }

    ocr_bundle = {
        "full_lines": ["42", "MOOKIE BETTS", "LOS ANGELES DODGERS", "SERIES ONE", "BASEBALL"],
        "header_norm": ["42", "MOOKIE BETTS"],
        "header_inv": [],
        "corner_zoom": ["42"],
        "ricoh_0deg": [],
    }

    orig_verify = vg._verify_candidate_whole_image

    def _sim_depressed_base_verify(f_crop, b_crop, s_n, sub_n, cn_s, *args, **kwargs):
        out = dict(orig_verify(f_crop, b_crop, s_n, sub_n, cn_s, *args, **kwargs))
        if cfg.canonical_subset_key(sub_n, s_n) == "BASE" and out.get("has_ref"):
            # Simulate Stage-1 DINOv2 depressed [Base] similarity (0.66 < 0.72) on a colored parallel in a toploader
            out["sim"] = 0.66
        return out

    monkeypatch.setattr(vg, "_verify_candidate_whole_image", _sim_depressed_base_verify)

    for exp_sub, card_arr in (("Pink", pink_rgb), ("Gold", gold_rgb), ("Blue", blue_rgb)):
        tl_scan = _wrap_in_bright_toploader(card_arr, pad_frac=0.12)
        stripped_arr, was_stripped = nv.strip_holder_glare_to_inner_card(tl_scan, holder_hint="toploader")
        assert was_stripped is True
        assert stripped_arr.shape[0] < tl_scan.shape[0] and stripped_arr.shape[1] < tl_scan.shape[1]

        tl_pil = Image.fromarray(tl_scan)
        back_pil = Image.fromarray(_wrap_in_bright_toploader(back_rgb, pad_frac=0.12))

        res = vg.identify_and_verify_card_pipeline(
            front_img=tl_pil,
            back_oriented=back_pil,
            front_box=(0, 0, tl_pil.width, tl_pil.height),
            back_box=(0, 0, back_pil.width, back_pil.height),
            ocr_bundle=ocr_bundle,
            active_root_df=root_df,
            parallels_map=parallels_map,
            ordinary_roots=ordinary_roots,
            template_catalog=base_only_cat,
            reviewed_by_card={},
            reviewed_parallels={},
            print_run_map=print_run_map,
            front_id_crop_img=tl_pil,
            back_id_crop_img=back_pil,
        )
        assert res["OCR_Confidence"] >= 150
        assert res["Subset"] == exp_sub, f"Expected {exp_sub}, got {res['Subset']} ({res['OCR_Signals']})"
        assert res["Needs_Review"] is False, f"False low_vis_sim was not cleared for {exp_sub}: {res.get('Review_Reason')}"


def test_redetect_parallels_upgrades_base_and_respects_manual_override(tmp_path, monkeypatch):
    env = _isolate_sandbox_paths(tmp_path, monkeypatch)

    set_name = "2025 Topps Baseball"
    set_dir = env["ref_dir"] / set_name.replace(" ", "_")
    set_dir.mkdir(parents=True, exist_ok=True)

    base_10 = _make_patterned_card_rgb((242, 242, 242), seed=510)
    pink_10 = _make_patterned_card_rgb((238, 88, 160), seed=510)
    base_499 = _make_patterned_card_rgb((242, 242, 242), seed=499)
    gold_499 = _make_patterned_card_rgb((220, 175, 45), seed=499)
    back_img = _make_patterned_card_rgb((240, 240, 240), seed=600)

    Image.fromarray(base_10).save(set_dir / "2025_Topps_Baseball_Base_#10_Elly_De_La_Cruz_F.jpg", quality=95)
    Image.fromarray(pink_10).save(set_dir / "2025_Topps_Baseball_[Pink]_#10_Elly_De_La_Cruz_F.jpg", quality=95)
    Image.fromarray(base_499).save(set_dir / "2025_Topps_Baseball_Base_#499_Blaze_Alexander_F.jpg", quality=95)

    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "10", "Player": "Elly De La Cruz", "Team": "Cincinnati Reds", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Pink", "Card Number": "10", "Player": "Elly De La Cruz", "Team": "Cincinnati Reds", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Orange", "Card Number": "10", "Player": "Elly De La Cruz", "Team": "Cincinnati Reds", "Print Run": "25", "Attributes": ""},
        {"Set": set_name, "Subset": "Base", "Card Number": "499", "Player": "Blaze Alexander", "Team": "Arizona Diamondbacks", "Print Run": "", "Attributes": ""},
        {"Set": set_name, "Subset": "Gold", "Card Number": "499", "Player": "Blaze Alexander", "Team": "Arizona Diamondbacks", "Print Run": "2025", "Attributes": ""},
    ]
    with open(env["chk_path"], "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(chk_rows[0].keys()))
        w.writeheader()
        w.writerows(chk_rows)

    db.load_master_checklist(env["chk_path"], force_reload=True)

    b_name = "Toploaders - 12022026 - 201103"
    b_dir = env["batches_dir"] / b_name
    prev_dir = b_dir / "_previews"
    prev_dir.mkdir(parents=True, exist_ok=True)

    # Save Stage-1 WebP previews inside bright toploader margins
    Image.fromarray(_wrap_in_bright_toploader(pink_10)).save(prev_dir / "0000001_F.webp", format="WEBP", quality=92)
    Image.fromarray(back_img).save(prev_dir / "0000001_B.webp", format="WEBP", quality=92)

    Image.fromarray(_wrap_in_bright_toploader(gold_499)).save(prev_dir / "0000002_F.webp", format="WEBP", quality=92)
    Image.fromarray(back_img).save(prev_dir / "0000002_B.webp", format="WEBP", quality=92)

    # SKU 0000003 has Pink image too, BUT Manual_Override == True -> MUST stay Base!
    Image.fromarray(_wrap_in_bright_toploader(pink_10)).save(prev_dir / "0000003_F.webp", format="WEBP", quality=92)
    Image.fromarray(back_img).save(prev_dir / "0000003_B.webp", format="WEBP", quality=92)

    # SKU 0000004 is user-confirmed non-Base (Needs_Review=False, Subset_Parallel=Orange) -> MUST stay Orange in whole-batch mode!
    Image.fromarray(_wrap_in_bright_toploader(pink_10)).save(prev_dir / "0000004_F.webp", format="WEBP", quality=92)
    Image.fromarray(back_img).save(prev_dir / "0000004_B.webp", format="WEBP", quality=92)

    man_fields = [
        "Scan_Order", "SKU", "Needs_Review", "Review_Reason", "Set", "Subset_Parallel",
        "Card_Number", "Player", "Team", "Print_Run", "Attributes", "Est_PSA",
        "Template_Similarity", "Top_3_Template_Candidates", "Valid_Checklist_Subsets",
        "OCR_Confidence", "OCR_Signals", "Front_File", "Back_File", "Manual_Override", "Is_Graded",
    ]
    man_rows = [
        {
            "Scan_Order": "1", "SKU": "0000001", "Needs_Review": "True", "Review_Reason": "low_vis_sim",
            "Set": set_name, "Subset_Parallel": "Base", "Card_Number": "#10", "Player": "Elly De La Cruz",
            "Team": "Cincinnati Reds", "Print_Run": "", "Attributes": "", "Est_PSA": "",
            "Template_Similarity": "0.640", "Top_3_Template_Candidates": "", "Valid_Checklist_Subsets": "Base | Pink | Orange",
            "OCR_Confidence": "195", "OCR_Signals": "Card#(10)+HeaderPlayer", "Front_File": "old1_F.jpg", "Back_File": "old1_B.jpg",
            "Manual_Override": "", "Is_Graded": "False",
        },
        {
            "Scan_Order": "2", "SKU": "0000002", "Needs_Review": "True", "Review_Reason": "low_vis_sim",
            "Set": set_name, "Subset_Parallel": "Base", "Card_Number": "#499", "Player": "Blaze Alexander",
            "Team": "Arizona Diamondbacks", "Print_Run": "", "Attributes": "", "Est_PSA": "",
            "Template_Similarity": "0.660", "Top_3_Template_Candidates": "", "Valid_Checklist_Subsets": "Base | Gold",
            "OCR_Confidence": "190", "OCR_Signals": "Card#(499)+0412/2025", "Front_File": "old2_F.jpg", "Back_File": "old2_B.jpg",
            "Manual_Override": "", "Is_Graded": "False",
        },
        {
            "Scan_Order": "3", "SKU": "0000003", "Needs_Review": "False", "Review_Reason": "",
            "Set": set_name, "Subset_Parallel": "Base", "Card_Number": "#10", "Player": "Elly De La Cruz",
            "Team": "Cincinnati Reds", "Print_Run": "", "Attributes": "", "Est_PSA": "",
            "Template_Similarity": "0.850", "Top_3_Template_Candidates": "", "Valid_Checklist_Subsets": "Base | Pink | Orange",
            "OCR_Confidence": "195", "OCR_Signals": "Manual_Override", "Front_File": "old3_F.jpg", "Back_File": "old3_B.jpg",
            "Manual_Override": "True", "Is_Graded": "False",
        },
        {
            "Scan_Order": "4", "SKU": "0000004", "Needs_Review": "False", "Review_Reason": "",
            "Set": set_name, "Subset_Parallel": "Orange", "Card_Number": "#10", "Player": "Elly De La Cruz",
            "Team": "Cincinnati Reds", "Print_Run": "25", "Attributes": "", "Est_PSA": "",
            "Template_Similarity": "0.900", "Top_3_Template_Candidates": "", "Valid_Checklist_Subsets": "Base | Pink | Orange",
            "OCR_Confidence": "195", "OCR_Signals": "UserConfirmed", "Front_File": "old4_F.jpg", "Back_File": "old4_B.jpg",
            "Manual_Override": "", "Is_Graded": "False",
        },
    ]
    rah.write_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv", man_fields, man_rows)
    rah.save_batch_items_metadata(
        b_dir,
        {
            "0000001": {"sku": "0000001", "fast_id_only": True, "pending_rename": True, "preview_f_path": "_previews/0000001_F.webp", "preview_b_path": "_previews/0000001_B.webp"},
            "0000002": {"sku": "0000002", "fast_id_only": True, "pending_rename": True, "preview_f_path": "_previews/0000002_F.webp", "preview_b_path": "_previews/0000002_B.webp"},
            "0000003": {"sku": "0000003", "fast_id_only": True, "pending_rename": True, "preview_f_path": "_previews/0000003_F.webp", "preview_b_path": "_previews/0000003_B.webp"},
            "0000004": {"sku": "0000004", "fast_id_only": True, "pending_rename": True, "preview_f_path": "_previews/0000004_F.webp", "preview_b_path": "_previews/0000004_B.webp"},
        },
    )

    logged_lines: list[str] = []
    status_code, summary = rah.redetect_batch_parallels(
        env["batches_dir"],
        b_name,
        checklist_path=env["chk_path"],
        templates_dir=env["ref_dir"],
        reviewed_dir=env["rev_dir"],
        enqueue_stage2=False,
        log_cb=logged_lines.append,
    )
    assert status_code == 200
    assert summary["ok"] is True
    assert summary["skipped_manual"] == 1
    assert summary["skipped_confirmed_parallel"] == 1
    assert summary["upgraded"] == 2

    _, updated_rows = rah.read_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv")
    by_sku = {r["SKU"]: r for r in updated_rows}

    assert by_sku["0000001"]["Subset_Parallel"] == "Pink"
    assert by_sku["0000001"]["Needs_Review"] == "False"
    assert float(by_sku["0000001"]["Template_Similarity"]) >= 0.75

    assert by_sku["0000002"]["Subset_Parallel"] == "Gold"
    assert by_sku["0000002"]["Print_Run"] == "2025"
    assert by_sku["0000002"]["Needs_Review"] == "False"
    assert any("#499 Blaze Alexander: [Base] -> [Gold] (/2025)" in ln for ln in logged_lines)

    # Manual_Override == True row MUST remain untouched!
    assert by_sku["0000003"]["Subset_Parallel"] == "Base"
    # Confirmed non-Base row MUST remain untouched in whole-batch mode!
    assert by_sku["0000004"]["Subset_Parallel"] == "Orange"

    # Explicit SKU selection STILL skips Manual_Override == True when force=False!
    st2, sum2 = rah.redetect_batch_parallels(
        env["batches_dir"],
        b_name,
        skus=["0000003"],
        force=False,
        checklist_path=env["chk_path"],
        templates_dir=env["ref_dir"],
        reviewed_dir=env["rev_dir"],
        enqueue_stage2=False,
    )
    assert st2 == 200
    assert sum2["skipped_manual"] == 1
    assert sum2["upgraded"] == 0
    _, rows_after_explicit = rah.read_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv")
    assert {r["SKU"]: r for r in rows_after_explicit}["0000003"]["Subset_Parallel"] == "Base"
