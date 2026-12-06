from __future__ import annotations

"""
tests/test_v28_composites_and_centering.py — Isolated %TEMP% Pytest Suite for Worker 1 (`v0.28.0-beta.1`).

Covers:
  1. `Core.catalog_mmap`: immutable generation SQLite builds, `<10ms` read-only mmap attach,
     `(size, mtime_ns)` auto-rebuild, `Design_Family_Root` isolation, Stage-1 `P1/P2/P3` triage,
     `excluded_identities` filtering, and clean `close_all_catalog_readers()` teardown with zero `WinError 32`.
  2. `Core.prototype_composites`: Reference Cleaner (margin trim + `cv2.phaseCorrelate` alignment + `<500px`
     low-res down-weighting), `Proto_Card` strict separation across shared card numbers (`Base #1` vs
     `Flagship Collection (Series One/Two) #1` vs `Golden Mirror #1` vs `Dugout Peeks #1` vs
     `Super Box Companion Cards #1`, and `Big Ticket Players #BTP-1` vs `Flagship Collection Big Time Players #BTP-1`),
     `Proto_Finish` Card-Relative Residual on borderless inserts (`Gameday Drip`, `Stadium Club`), and
     `Team Color Border` / `Color Match` team-conditioning (never averaged across teams).
  3. `Core.vision_grader`: Phase 3A 4-gate base exclusion (tripping on `Spring Training` stamp / blue auto ink /
     relic window in `8x12` patch gate, border chroma shift, or `/NNNN` / `Golden Mirror` / `Vintage Stock` /
     `Advanced Stats` back gate), Phase 3B `<1ms` composite parallel matching, `evaluate_unknown_abstinence`,
     `excluded_identities` negative masking, and `allow_cardsight` batch gating.
  4. `Core.centering_calibration` + `Core.vision_grader`: manual geometry save (`update_card_grading_geometry`)
     setting `Centering_Manual_Override="True"` -> `±2.5%` learned prior constraint ignoring jersey stripe decoy,
     and borderless Dual-Anchor centering tagging `"Centering: Anchor+Back (Borderless)"`.
"""

import csv
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any

import cv2
import numpy as np
import pandas as pd
from PIL import Image
import pytest

from Core.catalog_mmap import (
    close_all_catalog_readers,
    ensure_shared_catalog,
    get_catalog_dir,
    get_shared_catalog,
    resolve_design_family_root,
)
from Core.centering_calibration import (
    BORDERLESS_CENTERING_NOTE,
    compute_borderless_dual_anchor_centering,
    constrain_inner_box_with_prior,
    get_calibrated_centering_prior,
    record_manual_centering_calibration,
)
from Core.config import build_template_image_filenames, sanitize_filename_part
from Core.prototype_composites import (
    clean_reference_image,
    clear_prototype_memory_cache,
    compute_card_relative_residual,
    compute_low_res_weight,
    extract_card_dual_vectors,
    get_prototype_cache_status,
    get_prototype_library,
    rebuild_prototype_composites,
)
import Core.vision_grader as vg


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """
    Strictly isolates `CARDS_BASE_DIR`, `TABULAS_SET_LIBRARY_DIR`, and `TABULAS_ARCHIVE_DIR`
    inside pytest `tmp_path` (`%TEMP%`) with zero touches to live C:/D:/F: paths.
    """
    base_dir = tmp_path / "hub_base"
    set_lib_dir = tmp_path / "set_library"
    archive_dir = tmp_path / "archive"

    (base_dir / "Data" / "Checklists_and_Resources").mkdir(parents=True, exist_ok=True)
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache" / "System").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache" / "Grading_Feedback").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache" / "Grading_Diagnostics").mkdir(parents=True, exist_ok=True)
    (set_lib_dir / "Reference_Library").mkdir(parents=True, exist_ok=True)
    (set_lib_dir / "_My_Collection").mkdir(parents=True, exist_ok=True)
    (set_lib_dir / "Unprocessed_Cards" / "Batches").mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")

    import Core.config as _cfg

    monkeypatch.setattr(_cfg, "INVENTORY_FILE", base_dir / "Data" / "Inventory_Management" / "Inventory.csv", raising=False)
    monkeypatch.setattr(_cfg, "CHECKLIST_PATH", base_dir / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv", raising=False)
    monkeypatch.setattr(vg, "BATCHES_DIR", set_lib_dir / "Unprocessed_Cards" / "Batches", raising=False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", set_lib_dir / "Reference_Library", raising=False)
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", set_lib_dir / "_My_Collection", raising=False)
    monkeypatch.setattr(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", base_dir / "Cache" / "Grading_Diagnostics", raising=False)
    monkeypatch.setattr(vg, "CACHE_GRADING_FEEDBACK_DIR", base_dir / "Cache" / "Grading_Feedback", raising=False)
    monkeypatch.setattr(vg, "GRADING_FEEDBACK_LOG_FILE", base_dir / "Cache" / "Grading_Feedback" / "grading_feedback_log.jsonl", raising=False)
    monkeypatch.setattr(vg, "LEARNED_SET_PRIORS_FILE", base_dir / "Cache" / "Grading_Feedback" / "learned_set_priors.json", raising=False)

    yield {
        "base_dir": base_dir,
        "set_lib_dir": set_lib_dir,
        "ref_dir": set_lib_dir / "Reference_Library",
        "batches_dir": set_lib_dir / "Unprocessed_Cards" / "Batches",
        "checklist_path": base_dir / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv",
        "inventory_path": base_dir / "Data" / "Inventory_Management" / "Inventory.csv",
    }

    close_all_catalog_readers()
    clear_prototype_memory_cache()


def _write_checklist_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    cols = [
        "Set",
        "Subset",
        "Card Number",
        "Player",
        "Team",
        "Print Run",
        "Attributes",
        "TCDB_CID",
        "Front_Downloaded",
        "Back_Downloaded",
        "TCDB_Image_Status",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=cols)
        writer.writeheader()
        for r in rows:
            out = {c: str(r.get(c, "")) for c in cols}
            writer.writerow(out)


def _make_patterned_artwork_bgr(seed: int, height: int = 840, width: int = 600, base_tint_bgr: tuple[int, int, int] = (120, 140, 130)) -> np.ndarray:
    """Generates a rich, deterministic synthetic player/stadium artwork pattern unique to `seed`."""
    rng = np.random.default_rng(seed)
    canvas = np.zeros((height, width, 3), dtype=np.uint8)
    canvas[:, :] = np.array(base_tint_bgr, dtype=np.uint8)

    # Smooth background gradient
    yy = np.linspace(0, 1, height, dtype=np.float32)[:, None]
    xx = np.linspace(0, 1, width, dtype=np.float32)[None, :]
    g1 = ((np.sin(xx * (3.0 + (seed % 5)) + seed) * 0.5 + 0.5) * 80.0).astype(np.uint8)
    g2 = ((np.cos(yy * (4.0 + (seed % 4)) - seed) * 0.5 + 0.5) * 80.0).astype(np.uint8)
    canvas[:, :, 0] = np.clip(canvas[:, :, 0].astype(np.int32) + g1 - 40, 20, 235).astype(np.uint8)
    canvas[:, :, 1] = np.clip(canvas[:, :, 1].astype(np.int32) + g2 - 40, 20, 235).astype(np.uint8)

    # Distinct geometric subject silhouettes inside 18%..82%
    for _ in range(7):
        cx = int(rng.integers(int(width * 0.22), int(width * 0.78)))
        cy = int(rng.integers(int(height * 0.22), int(height * 0.78)))
        rx = int(rng.integers(28, 95))
        ry = int(rng.integers(32, 120))
        col = tuple(int(v) for v in rng.integers(25, 235, size=3))
        cv2.ellipse(canvas, (cx, cy), (rx, ry), int(rng.integers(0, 180)), 0, 360, col, -1)
        cv2.ellipse(canvas, (cx, cy), (rx, ry), 0, 0, 360, (20, 20, 20), 3)

    for _ in range(5):
        x1 = int(rng.integers(int(width * 0.20), int(width * 0.65)))
        y1 = int(rng.integers(int(height * 0.20), int(height * 0.65)))
        x2 = min(int(width * 0.80), x1 + int(rng.integers(40, 130)))
        y2 = min(int(height * 0.80), y1 + int(rng.integers(35, 110)))
        col = tuple(int(v) for v in rng.integers(30, 240, size=3))
        cv2.rectangle(canvas, (x1, y1), (x2, y2), col, -1)
    return canvas


def _make_bordered_card_bgr(
    artwork_seed: int,
    border_bgr: tuple[int, int, int] = (242, 242, 242),
    *,
    height: int = 840,
    width: int = 600,
    border_insets_pct: tuple[float, float, float, float] = (0.05, 0.05, 0.05, 0.05),
    frame_line_bgr: tuple[int, int, int] = (30, 30, 30),
    crackle_noise: bool = False,
) -> np.ndarray:
    """Builds a standard bordered card (`left, right, top, bottom` border % around inner artwork)."""
    img = np.full((height, width, 3), border_bgr, dtype=np.uint8)
    if crackle_noise:
        rng_c = np.random.default_rng(9001 + artwork_seed)
        pat = rng_c.integers(-55, 55, size=(height // 2, width // 2, 1), dtype=np.int16)
        pat_up = cv2.resize(pat.astype(np.float32), (width, height), interpolation=cv2.INTER_NEAREST)[:, :, None]
        img = np.clip(img.astype(np.float32) + pat_up, 0, 255).astype(np.uint8)

    lp, rp, tp, bp = border_insets_pct
    ix1 = int(round(width * lp))
    ix2 = int(round(width * (1.0 - rp)))
    iy1 = int(round(height * tp))
    iy2 = int(round(height * (1.0 - bp)))

    art = _make_patterned_artwork_bgr(artwork_seed, height=iy2 - iy1, width=ix2 - ix1)
    img[iy1:iy2, ix1:ix2] = art
    cv2.rectangle(img, (ix1, iy1), (ix2 - 1, iy2 - 1), frame_line_bgr, 3)
    return img


def _make_borderless_card_bgr(
    artwork_seed: int,
    foil_shift_bgr: tuple[int, int, int] = (0, 0, 0),
    *,
    height: int = 840,
    width: int = 600,
    anchor_shift_px: tuple[int, int] = (0, 0),
) -> np.ndarray:
    """
    Builds a true full-bleed / borderless card (`Stadium Club` / `Gameday Drip` style) where sky/stadium
    artwork bleeds to `0%` edge with distinct top vs bottom colors + top logo & bottom nameplate anchors.
    """
    img = _make_patterned_artwork_bgr(artwork_seed, height=height, width=width)
    # Distinct sky at top vs turf at bottom so full-bleed edges have zero uniform border frame
    img[: int(height * 0.18), :] = np.clip(
        img[: int(height * 0.18), :].astype(np.int32) * 0.5 + np.array([195, 130, 65]),
        0,
        255,
    ).astype(np.uint8)
    img[int(height * 0.80) :, :] = np.clip(
        img[int(height * 0.80) :, :].astype(np.int32) * 0.5 + np.array([45, 155, 55]),
        0,
        255,
    ).astype(np.uint8)

    # Apply global parallel foil color shift (e.g., Pink / Gold / Red Foil on borderless insert)
    if any(v != 0 for v in foil_shift_bgr):
        shift_arr = np.array(foil_shift_bgr, dtype=np.int32).reshape(1, 1, 3)
        img = np.clip(img.astype(np.int32) + shift_arr, 0, 255).astype(np.uint8)

    dx, dy = anchor_shift_px
    # Top logo anchor box & crisp bars
    lx1, ly1 = int(width * 0.14) + dx, int(height * 0.07) + dy
    lx2, ly2 = int(width * 0.48) + dx, int(height * 0.15) + dy
    cv2.rectangle(img, (lx1, ly1), (lx2, ly2), (245, 245, 245), -1)
    cv2.rectangle(img, (lx1, ly1), (lx2, ly2), (15, 15, 15), 4)
    cv2.line(img, (lx1 + 14, (ly1 + ly2) // 2), (lx2 - 14, (ly1 + ly2) // 2), (20, 20, 20), 4)

    # Bottom nameplate anchor banner
    nx1, ny1 = int(width * 0.12) + dx, int(height * 0.83) + dy
    nx2, ny2 = int(width * 0.88) + dx, int(height * 0.91) + dy
    cv2.rectangle(img, (nx1, ny1), (nx2, ny2), (250, 250, 250), -1)
    cv2.rectangle(img, (nx1, ny1), (nx2, ny2), (10, 10, 10), 4)
    cv2.putText(img, "STADIUM CLUB", (nx1 + 22, ny2 - 18), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (15, 15, 15), 3)
    return img


def _save_template_pair(
    ref_root: Path,
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
    cid: str,
    front_bgr: np.ndarray,
    back_bgr: Optional[np.ndarray] = None,
) -> tuple[Path, Path]:
    set_folder = ref_root / sanitize_filename_part(set_name)
    set_folder.mkdir(parents=True, exist_ok=True)
    f_name, b_name = build_template_image_filenames(set_name, subset_name, card_number, player_name, cid)
    f_path = set_folder / f_name
    b_path = set_folder / b_name
    cv2.imwrite(str(f_path), front_bgr)
    if back_bgr is None:
        back_bgr = _make_bordered_card_bgr(artwork_seed=777, border_bgr=(236, 236, 236))
    cv2.imwrite(str(b_path), back_bgr)
    return f_path, b_path


# ==============================================================================
# 1. `Core/catalog_mmap.py` — Immutable Generation Mmap Catalog & Triage
# ==============================================================================
def test_catalog_mmap_generations_attach_triage_exclusions_and_teardown(isolated_env: dict[str, Path]) -> None:
    base_dir = isolated_env["base_dir"]
    chk_path = isolated_env["checklist_path"]
    inv_path = isolated_env["inventory_path"]

    # Graceful empty catalog when CSVs do not exist yet
    empty_reader = ensure_shared_catalog(base_dir=base_dir)
    assert empty_reader.generation == 1
    assert empty_reader.db_path.exists()
    assert empty_reader.get_design_family_roots("2026 Topps Baseball") == []

    # Write Master_Checklist.csv + Inventory.csv -> `(size, mtime_ns)` change triggers Generation 2!
    rows = [
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": "CMP123053", "TCDB_CID": "1001"},
        {"Set": "2026 Topps Baseball", "Subset": "Pink", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": "", "TCDB_CID": "1002"},
        {"Set": "2026 Topps Baseball", "Subset": "Gold", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "2026", "Attributes": "SN", "TCDB_CID": "1003"},
        {"Set": "2026 Topps Baseball", "Subset": "Flagship Collection (Series One)", "Card Number": "1", "Player": "Mike Trout", "Team": "Los Angeles Angels", "Print Run": "", "Attributes": "", "TCDB_CID": "1004"},
        {"Set": "2026 Topps Baseball", "Subset": "Flagship Collection (Series Two)", "Card Number": "1", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "", "Attributes": "", "TCDB_CID": "1005"},
        {"Set": "2026 Topps Baseball", "Subset": "Golden Mirror", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": "SSP", "TCDB_CID": "1006"},
        {"Set": "2026 Topps Baseball", "Subset": "Dugout Peeks", "Card Number": "1", "Player": "Bryce Harper", "Team": "Philadelphia Phillies", "Print Run": "", "Attributes": "", "TCDB_CID": "1007"},
        {"Set": "2026 Topps Baseball", "Subset": "Super Box Companion Cards", "Card Number": "1", "Player": "Bobby Witt Jr.", "Team": "Kansas City Royals", "Print Run": "", "Attributes": "", "TCDB_CID": "1008"},
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "250", "Player": "Paul Skenes", "Team": "Pittsburgh Pirates", "Print Run": "", "Attributes": "", "TCDB_CID": "1009"},
    ]
    _write_checklist_csv(chk_path, rows)

    with open(inv_path, "w", encoding="utf-8-sig", newline="") as f_inv:
        w = csv.DictWriter(f_inv, fieldnames=["SKU", "Set", "Subset", "Card Number", "Player"])
        w.writeheader()
        w.writerow({"SKU": "1000001", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge"})
        w.writerow({"SKU": "1000002", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge"})
        w.writerow({"SKU": "1000003", "Set": "2026 Topps Baseball", "Subset": "Pink", "Card Number": "1", "Player": "Aaron Judge"})

    rebuilt_reader = ensure_shared_catalog(base_dir=base_dir)
    assert rebuilt_reader.generation == 2
    assert rebuilt_reader.get_inventory_copy_count("2026 Topps Baseball", "Base", "1") == 2
    assert rebuilt_reader.get_inventory_copy_count("2026 Topps Baseball", "Pink", "1") == 1

    # Verify `<10ms` read-only mmap attach on fresh reader when sources have not changed
    close_all_catalog_readers()
    t0 = time.perf_counter()
    fast_reader = get_shared_catalog(base_dir=base_dir)
    attach_ms = (time.perf_counter() - t0) * 1000.0
    assert fast_reader.generation == 2
    assert attach_ms < 10.0, f"Expected <10ms mmap catalog attach, got {attach_ms:.2f}ms"

    # Distinct Design_Family_Root separation on shared card #1
    fam_roots_1 = fast_reader.get_design_family_roots("2026 Topps Baseball", card_number="1")
    assert set(fam_roots_1) == {
        "Base",
        "Dugout Peeks",
        "Flagship Collection (Series One)",
        "Flagship Collection (Series Two)",
        "Golden Mirror",
        "Super Box Companion Cards",
    }

    # `excluded_identities` negative masking: kick out `#1 Aaron Judge Base` when only `#1` was read
    excl_judge = [{"Set": "2026 Topps Baseball", "Subset_Parallel": "Base", "Card_Number": "1", "Player": "Aaron Judge"}]
    hits_excl = fast_reader.lookup_by_card_and_player("1", player_tokens=(), excluded_identities=excl_judge)
    assert all(h["Player"] != "Aaron Judge" for h in hits_excl)
    assert any(h["Subset"] == "Flagship Collection (Series One)" and h["Player"] == "Mike Trout" for h in hits_excl)

    # Stage-1 Triage lanes: P1 (unique card + player), P2 (shared card #1 without CMP), P3 (0 hits / low OCR)
    t_p1 = fast_reader.score_stage1_triage({"card_number": "250", "player": "Paul Skenes"})
    assert t_p1["priority_lane"] == 1
    assert t_p1["triage_score"] >= 185.0

    t_p2 = fast_reader.score_stage1_triage({"card_number": "1", "player": "Mike Trout"})
    assert t_p2["priority_lane"] == 2
    assert t_p2["shared_card_number_families"] >= 5

    t_p3 = fast_reader.score_stage1_triage({"card_number": "9999", "player": "Nobody", "ocr_score": 40})
    assert t_p3["priority_lane"] == 3
    assert t_p3["candidate_count"] == 0

    # Teardown test: close all readers and immediately delete the entire Catalog folder (zero WinError 32!)
    cat_dir = get_catalog_dir(base_dir)
    close_all_catalog_readers()
    shutil.rmtree(cat_dir)
    assert not cat_dir.exists()


# ==============================================================================
# 2. `Core/prototype_composites.py` — Cleaner, Proto_Card Isolation, Borderless Residual & Team Conditioning
# ==============================================================================
def test_reference_cleaner_margin_trim_phase_correlate_and_low_res_weight() -> None:
    base_card = _make_bordered_card_bgr(artwork_seed=42, height=700, width=500)

    # Add 3% black scanner background margin on all 4 sides + shift by (+9px, -7px)
    pad_y, pad_x = 20, 15
    padded = cv2.copyMakeBorder(base_card, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_CONSTANT, value=(8, 8, 8))
    m_shift = np.array([[1.0, 0.0, 9.0], [0.0, 1.0, -7.0]], dtype=np.float32)
    shifted_variant = cv2.warpAffine(base_card, m_shift, (500, 700), borderMode=cv2.BORDER_REPLICATE)

    cleaned_pad, meta_pad = clean_reference_image(padded)
    assert sum(meta_pad["trimmed_px"]) >= 50
    assert meta_pad["low_res_weight"] == 1.0

    aligned_var, meta_align = clean_reference_image(shifted_variant, base_ref_bgr=base_card)
    dx_rec, dy_rec = meta_align["phase_shift_px"]
    # Alignment shift moves (+9, -7) back toward (0, 0), so applied shift is approximately (-9, +7)
    assert -13.0 <= dx_rec <= -5.0
    assert 4.0 <= dy_rec <= 11.0
    assert aligned_var.shape == shifted_variant.shape

    # Low-resolution (<500px min/max dim) down-weighting
    w_tiny = compute_low_res_weight(308, 220)
    w_med = compute_low_res_weight(560, 400)
    w_hi = compute_low_res_weight(840, 600)
    assert w_tiny < 0.45
    assert w_tiny < w_med < w_hi == 1.0


def test_proto_card_shared_numbers_borderless_residual_and_team_conditioning(isolated_env: dict[str, Path]) -> None:
    base_dir = isolated_env["base_dir"]
    set_lib_dir = isolated_env["set_lib_dir"]
    ref_dir = isolated_env["ref_dir"]
    chk_path = isolated_env["checklist_path"]

    s_topps = "2026 Topps Baseball"
    chk_rows = [
        # Shared #1 families
        {"Set": s_topps, "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "TCDB_CID": "2001"},
        {"Set": s_topps, "Subset": "Pink", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "TCDB_CID": "2002"},
        {"Set": s_topps, "Subset": "Gold", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "2026", "TCDB_CID": "2003"},
        {"Set": s_topps, "Subset": "Flagship Collection (Series One)", "Card Number": "1", "Player": "Mike Trout", "Team": "Los Angeles Angels", "TCDB_CID": "2004"},
        {"Set": s_topps, "Subset": "Flagship Collection (Series Two)", "Card Number": "1", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "TCDB_CID": "2005"},
        {"Set": s_topps, "Subset": "Dugout Peeks", "Card Number": "1", "Player": "Bryce Harper", "Team": "Philadelphia Phillies", "TCDB_CID": "2006"},
        {"Set": s_topps, "Subset": "Super Box Companion Cards", "Card Number": "1", "Player": "Bobby Witt Jr.", "Team": "Kansas City Royals", "TCDB_CID": "2007"},
        {"Set": s_topps, "Subset": "Golden Mirror", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "TCDB_CID": "2008"},
        # Shared #BTP-1 families
        {"Set": s_topps, "Subset": "Big Ticket Players", "Card Number": "BTP-1", "Player": "Juan Soto", "Team": "New York Mets", "TCDB_CID": "2009"},
        {"Set": s_topps, "Subset": "Flagship Collection Big Time Players", "Card Number": "BTP-1", "Player": "Ronald Acuna Jr.", "Team": "Atlanta Braves", "TCDB_CID": "2010"},
        # Team-conditioned Team Color Border across 2 different MLB teams
        {"Set": s_topps, "Subset": "Team Color Border", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "TCDB_CID": "2011"},
        {"Set": s_topps, "Subset": "Base", "Card Number": "2", "Player": "Gunnar Henderson", "Team": "Baltimore Orioles", "TCDB_CID": "2012"},
        {"Set": s_topps, "Subset": "Team Color Border", "Card Number": "2", "Player": "Gunnar Henderson", "Team": "Baltimore Orioles", "TCDB_CID": "2013"},
        # Borderless insert (`Gameday Drip`) with Pink foil parallel across sibling cards
        {"Set": s_topps, "Subset": "Gameday Drip", "Card Number": "GD-1", "Player": "Elly De La Cruz", "Team": "Cincinnati Reds", "TCDB_CID": "2014"},
        {"Set": s_topps, "Subset": "Gameday Drip - Pink", "Card Number": "GD-1", "Player": "Elly De La Cruz", "Team": "Cincinnati Reds", "TCDB_CID": "2015"},
        {"Set": s_topps, "Subset": "Gameday Drip", "Card Number": "GD-2", "Player": "Julio Rodriguez", "Team": "Seattle Mariners", "TCDB_CID": "2016"},
        {"Set": s_topps, "Subset": "Gameday Drip - Pink", "Card Number": "GD-2", "Player": "Julio Rodriguez", "Team": "Seattle Mariners", "TCDB_CID": "2017"},
        {"Set": s_topps, "Subset": "Gameday Drip - Gold", "Card Number": "GD-1", "Player": "Elly De La Cruz", "Team": "Cincinnati Reds", "TCDB_CID": "2018"},
    ]
    _write_checklist_csv(chk_path, chk_rows)

    # Save templates: Base #1, Pink #1, Gold #1 share artwork_seed=101; distinct variations each have unique seeds!
    _save_template_pair(ref_dir, s_topps, "Base", "1", "Aaron Judge", "2001", _make_bordered_card_bgr(101, (242, 242, 242)))
    _save_template_pair(ref_dir, s_topps, "Pink", "1", "Aaron Judge", "2002", _make_bordered_card_bgr(101, (185, 115, 245)))
    _save_template_pair(ref_dir, s_topps, "Gold", "1", "Aaron Judge", "2003", _make_bordered_card_bgr(101, (35, 195, 240)))
    _save_template_pair(ref_dir, s_topps, "Flagship Collection (Series One)", "1", "Mike Trout", "2004", _make_bordered_card_bgr(202, (50, 40, 45)))
    _save_template_pair(ref_dir, s_topps, "Flagship Collection (Series Two)", "1", "Shohei Ohtani", "2005", _make_bordered_card_bgr(303, (60, 45, 35)))
    _save_template_pair(ref_dir, s_topps, "Dugout Peeks", "1", "Bryce Harper", "2006", _make_bordered_card_bgr(404, (235, 235, 235)))
    _save_template_pair(ref_dir, s_topps, "Super Box Companion Cards", "1", "Bobby Witt Jr.", "2007", _make_bordered_card_bgr(505, (230, 225, 220)))
    _save_template_pair(ref_dir, s_topps, "Golden Mirror", "1", "Aaron Judge", "2008", _make_bordered_card_bgr(606, (242, 242, 242)))
    _save_template_pair(ref_dir, s_topps, "Big Ticket Players", "BTP-1", "Juan Soto", "2009", _make_bordered_card_bgr(707, (220, 220, 235)))
    _save_template_pair(ref_dir, s_topps, "Flagship Collection Big Time Players", "BTP-1", "Ronald Acuna Jr.", "2010", _make_bordered_card_bgr(808, (40, 40, 60)))

    # Team Color Border: Yankees = dark navy BGR(110, 35, 20), Orioles = bright orange BGR(20, 115, 245)
    _save_template_pair(ref_dir, s_topps, "Team Color Border", "1", "Aaron Judge", "2011", _make_bordered_card_bgr(101, (110, 35, 20)))
    _save_template_pair(ref_dir, s_topps, "Base", "2", "Gunnar Henderson", "2012", _make_bordered_card_bgr(102, (242, 242, 242)))
    _save_template_pair(ref_dir, s_topps, "Team Color Border", "2", "Gunnar Henderson", "2013", _make_bordered_card_bgr(102, (20, 115, 245)))

    # Borderless Gameday Drip: GD-1 and GD-2 have totally different artwork, Pink adds BGR(+25, -45, +75), Gold adds BGR(-55, +45, +75)
    gd1_base = _make_borderless_card_bgr(901, foil_shift_bgr=(0, 0, 0))
    gd1_pink = _make_borderless_card_bgr(901, foil_shift_bgr=(25, -45, 75))
    gd1_gold = _make_borderless_card_bgr(901, foil_shift_bgr=(-55, 45, 75))
    gd2_base = _make_borderless_card_bgr(902, foil_shift_bgr=(0, 0, 0))
    gd2_pink = _make_borderless_card_bgr(902, foil_shift_bgr=(25, -45, 75))
    _save_template_pair(ref_dir, s_topps, "Gameday Drip", "GD-1", "Elly De La Cruz", "2014", gd1_base)
    _save_template_pair(ref_dir, s_topps, "Gameday Drip - Pink", "GD-1", "Elly De La Cruz", "2015", gd1_pink)
    _save_template_pair(ref_dir, s_topps, "Gameday Drip", "GD-2", "Julio Rodriguez", "2016", gd2_base)
    _save_template_pair(ref_dir, s_topps, "Gameday Drip - Pink", "GD-2", "Julio Rodriguez", "2017", gd2_pink)
    _save_template_pair(ref_dir, s_topps, "Gameday Drip - Gold", "GD-1", "Elly De La Cruz", "2018", gd1_gold)

    status = rebuild_prototype_composites(base_dir=base_dir, set_library_dir=set_lib_dir, checklist_path=chk_path)
    assert status["ready"] is True
    assert status["generation"] == 1
    assert status["sets_indexed"] == 1
    assert status["borderless_families_count"] >= 1
    assert status["team_conditioned_finishes_count"] == 2

    lib = get_prototype_library(base_dir=base_dir, set_library_dir=set_lib_dir)
    assert lib is not None

    # 1. Verify strict Proto_Card separation across all 6 families sharing #1 + 2 families sharing #BTP-1
    pc_base_1 = lib.get_proto_card(s_topps, "Base", "1")
    pc_fc1_1 = lib.get_proto_card(s_topps, "Flagship Collection (Series One)", "1")
    pc_fc2_1 = lib.get_proto_card(s_topps, "Flagship Collection (Series Two)", "1")
    pc_dp_1 = lib.get_proto_card(s_topps, "Dugout Peeks", "1")
    pc_sb_1 = lib.get_proto_card(s_topps, "Super Box Companion Cards", "1")
    pc_gm_1 = lib.get_proto_card(s_topps, "Golden Mirror", "1")
    pc_btp_a = lib.get_proto_card(s_topps, "Big Ticket Players", "BTP-1")
    pc_btp_b = lib.get_proto_card(s_topps, "Flagship Collection Big Time Players", "BTP-1")

    for pc in (pc_base_1, pc_fc1_1, pc_fc2_1, pc_dp_1, pc_sb_1, pc_gm_1, pc_btp_a, pc_btp_b):
        assert pc is not None
    # Base #1 averaged across Base + Pink + Gold + Team Color Border (4 true parallels of Base #1), NEVER Golden Mirror / Flagship!
    assert pc_base_1["sample_count"] == 4
    for rival_pc in (pc_fc1_1, pc_fc2_1, pc_dp_1, pc_sb_1, pc_gm_1):
        assert float(np.dot(pc_base_1["subject_vec"], rival_pc["subject_vec"])) < 0.65
    assert float(np.dot(pc_btp_a["subject_vec"], pc_btp_b["subject_vec"])) < 0.65

    # 2. Borderless Card-Relative Residual (`Variant - Base_of_Same_Card`)
    assert lib.is_family_borderless(s_topps, "Gameday Drip") is True
    assert lib.is_family_borderless(s_topps, "Base") is False

    d_gd1_base = extract_card_dual_vectors(gd1_base)
    d_gd1_pink = extract_card_dual_vectors(gd1_pink)
    d_gd2_base = extract_card_dual_vectors(gd2_base)
    d_gd2_pink = extract_card_dual_vectors(gd2_pink)
    res_1 = compute_card_relative_residual(d_gd1_pink, d_gd1_base)
    res_2 = compute_card_relative_residual(d_gd2_pink, d_gd2_base)
    assert float(np.dot(res_1, res_2)) > 0.90

    # Score an unseen card `#GD-3` in Pink foil using GD-3's base!
    gd3_base = _make_borderless_card_bgr(903, foil_shift_bgr=(0, 0, 0))
    gd3_pink = _make_borderless_card_bgr(903, foil_shift_bgr=(25, -45, 75))
    ranked_gd3 = lib.score_phase3b_parallel_composites(
        extract_card_dual_vectors(gd3_pink),
        set_name=s_topps,
        design_family_root="Gameday Drip",
        allowed_subsets=["Gameday Drip - Pink", "Gameday Drip - Gold"],
        base_dual=extract_card_dual_vectors(gd3_base),
    )
    assert ranked_gd3[0]["subset"] == "Gameday Drip - Pink"
    assert ranked_gd3[0]["score"] > ranked_gd3[1]["score"] + 0.15

    # 3. Team-Conditioned `Team Color Border` isolation (Yankees vs Orioles NEVER averaged!)
    fins_nyy = [f for f in lib.get_proto_finishes(s_topps, "Base", team_name="New York Yankees") if f["is_team_conditioned"]]
    fins_bal = [f for f in lib.get_proto_finishes(s_topps, "Base", team_name="Baltimore Orioles") if f["is_team_conditioned"]]
    fins_bos = [f for f in lib.get_proto_finishes(s_topps, "Base", team_name="Boston Red Sox") if f["is_team_conditioned"]]
    assert len(fins_nyy) == 1 and fins_nyy[0]["team"] == "New York Yankees"
    assert len(fins_bal) == 1 and fins_bal[0]["team"] == "Baltimore Orioles"
    assert len(fins_bos) == 0  # Unseen team gets zero false Team Color Border prototype!
    assert float(np.dot(fins_nyy[0]["finish_vec"], fins_bal[0]["finish_vec"])) < 0.75


# ==============================================================================
# 3. Phase 3A (4-Gate Base Exclusion), Phase 3B (<1ms Matcher), Abstinence & `allow_cardsight`
# ==============================================================================
def test_phase3a_four_gates_phase3b_sub_1ms_abstinence_and_cardsight_gate(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = isolated_env["base_dir"]
    set_lib_dir = isolated_env["set_lib_dir"]
    ref_dir = isolated_env["ref_dir"]
    chk_path = isolated_env["checklist_path"]

    s_name = "2026 Topps Baseball"
    _write_checklist_csv(
        chk_path,
        [
            {"Set": s_name, "Subset": "Base", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "TCDB_CID": "3001"},
            {"Set": s_name, "Subset": "Pink", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "TCDB_CID": "3002"},
            {"Set": s_name, "Subset": "Gold", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "2026", "TCDB_CID": "3003"},
            {"Set": s_name, "Subset": "Spring Training", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "TCDB_CID": "3004"},
            {"Set": s_name, "Subset": "Advanced Stats", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "300", "TCDB_CID": "3005"},
            {"Set": s_name, "Subset": "Vintage Stock", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Print Run": "99", "TCDB_CID": "3006"},
            {"Set": s_name, "Subset": "Golden Mirror", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "TCDB_CID": "3007"},
        ],
    )

    base_f_bgr = _make_bordered_card_bgr(555, (242, 242, 242))
    base_b_bgr = _make_bordered_card_bgr(556, (238, 238, 238))
    pink_f_bgr = _make_bordered_card_bgr(555, (185, 110, 245))
    gold_f_bgr = _make_bordered_card_bgr(555, (30, 195, 242))

    _save_template_pair(ref_dir, s_name, "Base", "10", "Shohei Ohtani", "3001", base_f_bgr, base_b_bgr)
    _save_template_pair(ref_dir, s_name, "Pink", "10", "Shohei Ohtani", "3002", pink_f_bgr, base_b_bgr)
    _save_template_pair(ref_dir, s_name, "Gold", "10", "Shohei Ohtani", "3003", gold_f_bgr, base_b_bgr)
    rebuild_prototype_composites(base_dir=base_dir, set_library_dir=set_lib_dir, checklist_path=chk_path)
    lib = get_prototype_library(base_dir=base_dir, set_library_dir=set_lib_dir)

    base_f_rgb = cv2.cvtColor(base_f_bgr, cv2.COLOR_BGR2RGB)
    base_b_rgb = cv2.cvtColor(base_b_bgr, cv2.COLOR_BGR2RGB)

    # A. Clean Base scan -> ALL 4 gates pass -> instant `lock_base == True`
    g_clean = vg.evaluate_phase3a_base_exclusion(
        base_f_rgb,
        base_f_rgb,
        scan_back_crop_rgb=base_b_rgb,
        base_ref_back_rgb=base_b_rgb,
        set_name=s_name,
        card_number="10",
        proto_library=lib,
    )
    assert g_clean["lock_base"] is True
    assert g_clean["tripped_gates"] == []

    # B. Small `Spring Training` foil stamp in upper-right artwork corner -> trips `patch_8x12_gate`!
    stamp_f_bgr = base_f_bgr.copy()
    cv2.circle(stamp_f_bgr, (int(600 * 0.78), int(840 * 0.16)), 32, (20, 195, 245), -1)
    cv2.circle(stamp_f_bgr, (int(600 * 0.78), int(840 * 0.16)), 24, (30, 145, 40), 4)
    g_stamp = vg.evaluate_phase3a_base_exclusion(
        cv2.cvtColor(stamp_f_bgr, cv2.COLOR_BGR2RGB),
        base_f_rgb,
        scan_back_crop_rgb=base_b_rgb,
        base_ref_back_rgb=base_b_rgb,
        set_name=s_name,
        card_number="10",
        proto_library=lib,
    )
    assert g_stamp["lock_base"] is False
    assert "patch_8x12_gate" in g_stamp["tripped_gates"]

    # C. Blue Sharpie on-card autograph strokes -> trips `patch_8x12_gate` (`blue_auto_ink`)!
    auto_f_bgr = base_f_bgr.copy()
    pts = np.array([[150, 620], [210, 585], [260, 635], [330, 590], [395, 625], [440, 600]], dtype=np.int32)
    cv2.polylines(auto_f_bgr, [pts], False, (225, 45, 15), thickness=7)
    cv2.polylines(auto_f_bgr, [pts + np.array([0, 18])], False, (215, 35, 10), thickness=5)
    g_auto = vg.evaluate_phase3a_base_exclusion(
        cv2.cvtColor(auto_f_bgr, cv2.COLOR_BGR2RGB),
        base_f_rgb,
        scan_back_crop_rgb=base_b_rgb,
        base_ref_back_rgb=base_b_rgb,
        set_name=s_name,
        card_number="10",
        proto_library=lib,
    )
    assert g_auto["lock_base"] is False
    assert "patch_8x12_gate" in g_auto["tripped_gates"]

    # D. Pink border -> trips `border_delta_gate`, and Phase 3B matches `Pink` in `<1ms`!
    pink_f_rgb = cv2.cvtColor(pink_f_bgr, cv2.COLOR_BGR2RGB)
    g_pink = vg.evaluate_phase3a_base_exclusion(
        pink_f_rgb,
        base_f_rgb,
        scan_back_crop_rgb=base_b_rgb,
        base_ref_back_rgb=base_b_rgb,
        set_name=s_name,
        card_number="10",
        proto_library=lib,
    )
    assert g_pink["photo_gate_passed"] is True
    assert g_pink["lock_base"] is False
    assert "border_delta_gate" in g_pink["tripped_gates"]

    # Warm once & verify median Phase 3B runtime < 1.0 ms!
    valid_subs = ["Base", "Pink", "Gold", "Spring Training", "Advanced Stats"]
    _ = vg.run_phase3b_composite_parallel_matcher(
        g_pink["scan_dual"],
        set_name=s_name,
        card_number="10",
        valid_subsets=valid_subs,
        base_dual=g_pink["base_dual"],
        phase3a_result=g_pink,
        proto_library=lib,
    )
    timings_ms = []
    p3b_res = None
    for _ in range(5):
        p3b_res = vg.run_phase3b_composite_parallel_matcher(
            g_pink["scan_dual"],
            set_name=s_name,
            card_number="10",
            valid_subsets=valid_subs,
            base_dual=g_pink["base_dual"],
            phase3a_result=g_pink,
            proto_library=lib,
        )
        timings_ms.append(p3b_res["elapsed_ms"])
    assert p3b_res is not None
    assert p3b_res["winner_subset"] == "Pink"
    assert float(np.median(timings_ms)) < 1.0, f"Expected <1ms Phase 3B composite match, got {timings_ms}"

    # E. Back Gate trips on `/300` + `Advanced Stats` headers AND on `Golden Mirror` gold back!
    gold_back_bgr = np.full_like(base_b_bgr, (45, 195, 240))  # Rich golden-yellow back in BGR
    g_gm_back = vg.evaluate_phase3a_base_exclusion(
        base_f_rgb,
        base_f_rgb,
        scan_back_crop_rgb=cv2.cvtColor(gold_back_bgr, cv2.COLOR_BGR2RGB),
        base_ref_back_rgb=base_b_rgb,
        set_name=s_name,
        card_number="10",
        proto_library=lib,
    )
    assert g_gm_back["lock_base"] is False
    assert "back_gate" in g_gm_back["tripped_gates"]
    assert "golden_mirror_back_tint" in g_gm_back["back_anomaly_reason"]

    g_adv = vg.evaluate_phase3a_base_exclusion(
        base_f_rgb,
        base_f_rgb,
        scan_back_crop_rgb=base_b_rgb,
        base_ref_back_rgb=base_b_rgb,
        set_name=s_name,
        card_number="10",
        stamped_serial="125/300",
        back_ocr_lines=["wOBA .412 | wRC+ 178 | BABIP .340 | ADVANCED STATS"],
        proto_library=lib,
    )
    assert g_adv["lock_base"] is False
    assert "back_gate" in g_adv["tripped_gates"]
    p3b_adv = vg.run_phase3b_composite_parallel_matcher(
        g_adv["scan_dual"],
        set_name=s_name,
        card_number="10",
        valid_subsets=["Base", "Pink", "Advanced Stats", "Vintage Stock"],
        stamped_print_run="300",
        print_run_map={(s_name, "Advanced Stats", "10"): "300", (s_name, "Vintage Stock", "10"): "99"},
        base_dual=g_adv["base_dual"],
        phase3a_result=g_adv,
        proto_library=lib,
    )
    assert p3b_adv["winner_subset"] == "Advanced Stats"

    # F. Unknown Set / Card Abstinence (`OCR < 165`, no CMP, `Subject_Vec < 0.74`) + `allow_cardsight` batch gating
    abstained = vg.evaluate_unknown_abstinence(
        {
            "Set": s_name,
            "Subset": "Base",
            "Card_Number": "10",
            "Player": "Shohei Ohtani",
            "OCR_Confidence": 95,
            "OCR_Signals": "WeakOCR",
            "id_vis_sim": 0.41,
            "Tier_Tag": "T5_Unconfirmed",
        },
        raw_ocr_tokens=["BLURRY", "TEXT", "99X"],
    )
    assert abstained["Set"] == "Unknown Set"
    assert abstained["Subset_Parallel"] == "Unknown"
    assert abstained["Player"] == "Unknown Card"
    assert abstained["Unknown_Card"] is True
    assert abstained["Needs_Review"] is True
    assert "RawOCR[BLURRY / TEXT / 99X]" in abstained["OCR_Signals"]

    # Verify `identify_and_verify_card_pipeline` in batch mode skips CardSightAI unless `allow_cardsight=True`
    cs_calls: list[int] = []

    def _mock_cardsight(*args, **kwargs):
        cs_calls.append(1)
        return {
            "Set": s_name,
            "Card_Number": "10",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base", "Pink"],
        }

    monkeypatch.setattr(vg, "identify_card_with_cardsight_fallback", _mock_cardsight)
    monkeypatch.setattr(vg, "match_card_identity", lambda *a, **kw: (None, 45, "NoHit"))
    monkeypatch.setattr(vg, "_extract_enhanced_back_and_front_ocr", lambda *a, **kw: {"full_lines": ["GARBLED_TOKEN_XYZ"]})
    monkeypatch.setattr(vg, "_search_set_visually", lambda *a, **kw: None)

    root_df = pd.DataFrame(
        [{"Set": s_name, "Subset": "Base", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Attributes": "", "norm_cnum": "10", "norm_player": "SHOHEIOHTANI"}]
    )
    unrelated_pil = Image.fromarray(cv2.cvtColor(_make_bordered_card_bgr(9999), cv2.COLOR_BGR2RGB))

    res_no_cs = vg.identify_and_verify_card_pipeline(
        front_img=unrelated_pil,
        back_oriented=unrelated_pil,
        front_box=(0, 0, 600, 840),
        back_box=(0, 0, 600, 840),
        ocr_bundle={"full_lines": ["GARBLED_TOKEN_XYZ"]},
        active_root_df=root_df,
        parallels_map={(s_name, "10", "SHOHEIOHTANI"): ["Base", "Pink"]},
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        source_hint="TestBatch/card_001.pdf",
        allow_cardsight=False,
    )
    assert len(cs_calls) == 0
    assert res_no_cs["t5_skip_reason"] == "allow_cardsight_disabled"
    assert res_no_cs["Set"] == "Unknown Set"
    assert res_no_cs["Unknown_Card"] is True
    assert "GARBLED_TOKEN_XYZ" in res_no_cs["OCR_Signals"]

    res_with_cs = vg.identify_and_verify_card_pipeline(
        front_img=unrelated_pil,
        back_oriented=unrelated_pil,
        front_box=(0, 0, 600, 840),
        back_box=(0, 0, 600, 840),
        ocr_bundle={"full_lines": ["GARBLED_TOKEN_XYZ"]},
        active_root_df=root_df,
        parallels_map={(s_name, "10", "SHOHEIOHTANI"): ["Base", "Pink"]},
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        source_hint="TestBatch/card_001.pdf",
        allow_cardsight=True,
    )
    assert len(cs_calls) == 1
    assert res_with_cs["Tier_Tag"] == "T5_CardSightAI"
    assert res_with_cs["Player"] == "Shohei Ohtani"
    assert res_with_cs["Unknown_Card"] is False


# ==============================================================================
# 4. `Core/centering_calibration.py` + `vision_grader.py` — ±2.5% Prior vs Jersey Stripe & Borderless Dual-Anchor
# ==============================================================================
def test_centering_calibration_jersey_stripe_constraint_and_borderless_dual_anchor(
    isolated_env: dict[str, Path],
) -> None:
    batches_dir = isolated_env["batches_dir"]
    ref_dir = isolated_env["ref_dir"]
    s_name = "2026 Topps Baseball"

    # Build a synthetic batch folder with SKU 1000101 to test `update_card_grading_geometry` end-to-end
    batch_name = "Calib_Test_Batch"
    b_dir = batches_dir / batch_name
    b_dir.mkdir(parents=True, exist_ok=True)

    # Card 1: clean 5.0% white border (`[0.05, 0.05, 0.90, 0.90]` inside full-bleed card crop `[0, 0, 1, 1]`)
    c1_f = _make_bordered_card_bgr(77, border_bgr=(245, 245, 245), border_insets_pct=(0.05, 0.05, 0.05, 0.05))
    c1_b = _make_bordered_card_bgr(78, border_bgr=(240, 240, 240), border_insets_pct=(0.05, 0.05, 0.05, 0.05))
    f1_name = "[2026_Topps_Baseball]_[Base]_[#7]_[Bobby_Witt_Jr]_[1000101]_F.jpg"
    b1_name = "[2026_Topps_Baseball]_[Base]_[#7]_[Bobby_Witt_Jr]_[1000101]_B.jpg"
    cv2.imwrite(str(b_dir / f1_name), c1_f)
    cv2.imwrite(str(b_dir / b1_name), c1_b)

    man_df = pd.DataFrame(
        [
            {
                "Scan_Order": "1",
                "SKU": "1000101",
                "Status": "Staged",
                "Set": s_name,
                "Subset_Parallel": "Base",
                "Card_Number": "7",
                "Player": "Bobby Witt Jr.",
                "Front_File": f1_name,
                "Back_File": b1_name,
                "Centering_LR": "50/50",
                "Centering_TB": "50/50",
                "Sub_Centering": "10.0",
                "Sub_Corners": "9.5",
                "Sub_Edges": "9.5",
                "Sub_Surface": "9.5",
                "Est_Grade": "9.5",
                "Est_PSA": "10.0",
                "Est_BGS": "9.5",
                "Grading_Notes": "Gem Mint tier",
            }
        ]
    )
    man_df.to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    # Save manual outer/inner boxes on SKU 1000101 -> must set Centering_Manual_Override="True" & persist prior!
    upd = vg.update_card_grading_geometry(
        target_type="batch",
        sku="1000101",
        batch_name=batch_name,
        payload={
            "side": "Front",
            "outer_card_rect": [0.0, 0.0, 1.0, 1.0],
            "inner_frame_rect": [0.05, 0.05, 0.90, 0.90],
        },
    )
    assert upd["success"] is True
    assert upd["card"]["Centering_Manual_Override"] == "True"

    prior = get_calibrated_centering_prior(s_name, "Pink", "portrait")  # Parallel "Pink" resolves to Design_Family_Root="Base"!
    assert prior is not None
    assert abs(prior["nominal_insets_pct"]["left"] - 0.05) < 0.003
    assert abs(prior["nominal_insets_pct"]["top"] - 0.05) < 0.003

    # Verify geometric `constrain_inner_box_with_prior` rejects a 19% jersey stripe decoy!
    constrained = constrain_inner_box_with_prior(
        outer_box=[0.0, 0.0, 1.0, 1.0],
        detected_inner_box=[0.19, 0.05, 0.76, 0.90],  # Left latched onto jersey stripe at x=19%, right at 5%
        prior=prior,
        tolerance_pct=0.025,
    )
    assert 0.025 <= constrained[0] <= 0.075
    assert abs((constrained[0] + constrained[2]) - 0.95) <= 0.01

    # Verify live `_measure_side_centering` on an unedited card with a subtle 5% frame AND a huge black jersey stripe decoy at x=19%
    decoy_bgr = np.full((840, 600, 3), (242, 242, 242), dtype=np.uint8)
    # Subtle real frame at 5% (30px)
    cv2.rectangle(decoy_bgr, (30, 42), (570, 798), (212, 212, 212), 2)
    # Massive high-contrast jersey stripe decoy at x=19% (114px) running top-to-bottom!
    cv2.rectangle(decoy_bgr, (114, 60), (132, 780), (10, 10, 10), -1)
    decoy_pil = Image.fromarray(cv2.cvtColor(decoy_bgr, cv2.COLOR_BGR2RGB))

    cent_with_prior = vg._measure_side_centering(
        decoy_pil,
        (0, 0, 600, 840),
        card_meta={"Set": s_name, "Subset": "Pink", "Centering_Manual_Override": "False"},
        side="front",
    )
    assert 47 <= cent_with_prior["lr_left"] <= 53, f"Expected ~50/50 ignoring jersey stripe, got {cent_with_prior['lr']}"

    # Borderless Dual-Anchor Centering (`2026 Topps Stadium Club`):
    # Canonical `[Base]` `_F` has centered (0, 0) logo/nameplate; scanned card has logo/nameplate shifted RIGHT by +12px (+2% of 600px -> ~60/40 L/R)
    sc_set = "2026 Topps Stadium Club"
    sc_ref_front = _make_borderless_card_bgr(888, anchor_shift_px=(0, 0))
    sc_scan_front = _make_borderless_card_bgr(888, anchor_shift_px=(12, 0))
    # Back cut shifted correspondingly (40/60 on back -> mirrors to 60/40 on front)
    sc_scan_back = _make_bordered_card_bgr(889, border_insets_pct=(0.04, 0.06, 0.05, 0.05))
    ref_f_p, _ = _save_template_pair(ref_dir, sc_set, "Base", "25", "Ken Griffey Jr.", "4001", sc_ref_front, sc_scan_back)

    da_direct = compute_borderless_dual_anchor_centering(
        sc_scan_front,
        sc_scan_back,
        base_ref_front_bgr=sc_ref_front,
    )
    assert da_direct["note"] == BORDERLESS_CENTERING_NOTE
    assert da_direct["used_base_ref"] is True
    assert da_direct["lr_left"] >= 56  # Detected rightward graphic shift -> wider left margin!

    csv_grade, diag_bl = vg.estimate_card_pregrade(
        Image.fromarray(cv2.cvtColor(sc_scan_front, cv2.COLOR_BGR2RGB)),
        Image.fromarray(cv2.cvtColor(sc_scan_back, cv2.COLOR_BGR2RGB)),
        front_box=(0, 0, 600, 840),
        back_box=(0, 0, 600, 840),
        return_diagnostics=True,
        card_meta={
            "Set": sc_set,
            "Subset": "Base",
            "Card_Number": "25",
            "is_borderless_front": True,
            "base_ref_front_path": str(ref_f_p),
        },
    )
    assert BORDERLESS_CENTERING_NOTE in csv_grade["Grading_Notes"]
    assert diag_bl["centering"]["front"]["borderless_dual_anchor"] is True
    assert int(csv_grade["Centering_LR"].split("/")[0]) >= 56
