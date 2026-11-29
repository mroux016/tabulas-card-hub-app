"""Tests for Core.color_calibration."""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from Core.color_calibration import (
    CalibrationStats,
    LocalScannerPrototypeBank,
    PrototypeMatch,
    build_synthetic_parallel_preview,
    calibrate_scan_to_reference,
    extract_lab_border_stats,
)


def _make_synthetic_card(
    height: int = 280,
    width: int = 200,
    border_rgb: tuple[int, int, int] = (245, 245, 245),
    seed: int = 42,
) -> np.ndarray:
    """Create a synthetic card with a textured interior and solid border."""
    rng = np.random.default_rng(seed)
    card = np.empty((height, width, 3), dtype=np.uint8)
    card[:, :] = np.array(border_rgb, dtype=np.uint8)

    iy1 = int(round(height * 0.15))
    iy2 = height - iy1
    ix1 = int(round(width * 0.15))
    ix2 = width - ix1

    # Rich, varied interior (gradient + colored blocks + mild texture)
    yy, xx = np.mgrid[iy1:iy2, ix1:ix2]
    ny = (yy - iy1) / max(1, iy2 - iy1 - 1)
    nx = (xx - ix1) / max(1, ix2 - ix1 - 1)

    r = np.clip(70 + 130 * nx + 25 * np.sin(ny * np.pi * 3), 20, 235)
    g = np.clip(60 + 110 * ny + 25 * np.cos(nx * np.pi * 2), 20, 235)
    b = np.clip(180 - 110 * nx + 20 * np.sin((nx + ny) * np.pi), 20, 235)
    noise = rng.normal(0.0, 6.0, size=(iy2 - iy1, ix2 - ix1, 3))

    interior = np.stack([r, g, b], axis=-1) + noise
    card[iy1:iy2, ix1:ix2] = np.clip(np.round(interior), 0, 255).astype(np.uint8)
    return card


def _apply_lab_degradation(
    rgb: np.ndarray,
    l_scale: float = 0.65,
    l_shift: float = -8.0,
    ab_scale: float = 0.60,
) -> np.ndarray:
    """Simulate a darkened, desaturated scanner capture in CIELAB space."""
    lab = cv2.cvtColor(rgb.astype(np.float32) / 255.0, cv2.COLOR_RGB2LAB)
    lab[:, :, 0] = np.clip(lab[:, :, 0] * l_scale + l_shift, 0.0, 100.0)
    lab[:, :, 1] = np.clip(lab[:, :, 1] * ab_scale, -127.0, 127.0)
    lab[:, :, 2] = np.clip(lab[:, :, 2] * ab_scale, -127.0, 127.0)
    out = cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)
    return np.clip(np.round(out * 255.0), 0, 255).astype(np.uint8)


def test_interior_anchored_calibration_preserves_orange_border_vs_naive():
    """Interior-anchored calibration fixes darkened/desaturated scan while preserving Orange border,
    whereas naive whole-card Lab matching (interior_margin=0.0) washes out the Orange border."""
    orange_rgb = (255, 115, 0)
    base_ref = _make_synthetic_card(border_rgb=(245, 245, 245), seed=7)
    orange_true = _make_synthetic_card(border_rgb=orange_rgb, seed=7)

    # Darkened & desaturated scan of the Orange parallel card
    dark_orange_scan = _apply_lab_degradation(
        orange_true, l_scale=0.65, l_shift=-8.0, ab_scale=0.60
    )

    # Interior-anchored calibration (margin=0.15)
    cal_anchored, stats = calibrate_scan_to_reference(
        dark_orange_scan, base_ref, interior_margin=0.15, return_stats=True
    )
    assert isinstance(stats, CalibrationStats)
    assert stats.interior_margin == pytest.approx(0.15)
    assert stats.interior_delta_e_before > 12.0
    assert stats.interior_delta_e_after < 2.5
    assert stats.interior_delta_e_after < stats.interior_delta_e_before * 0.2

    # Naive whole-card calibration (margin=0.0) includes the white vs orange border mismatch
    cal_naive, naive_stats = calibrate_scan_to_reference(
        dark_orange_scan, base_ref, interior_margin=0.0, return_stats=True
    )

    # Compare border chroma & color fidelity against true Orange border
    anchored_border = extract_lab_border_stats(cal_anchored, border_ratio=0.15)
    naive_border = extract_lab_border_stats(cal_naive, border_ratio=0.15)
    true_border = extract_lab_border_stats(orange_true, border_ratio=0.15)

    # Border mean (L*, a*, b*) are indices 0, 4, 8
    anchored_chroma = float(np.hypot(anchored_border[4], anchored_border[8]))
    naive_chroma = float(np.hypot(naive_border[4], naive_border[8]))
    true_chroma = float(np.hypot(true_border[4], true_border[8]))

    # Anchored preserves bright Orange chroma; naive washes it out toward white/neutral
    assert anchored_chroma > 65.0
    assert anchored_chroma > naive_chroma + 20.0
    assert abs(anchored_chroma - true_chroma) < abs(naive_chroma - true_chroma)

    # Anchored border Delta E to true Orange border is much smaller than naive
    anchored_border_de = float(np.linalg.norm(anchored_border[[0, 4, 8]] - true_border[[0, 4, 8]]))
    naive_border_de = float(np.linalg.norm(naive_border[[0, 4, 8]] - true_border[[0, 4, 8]]))
    assert anchored_border_de < 10.0
    assert anchored_border_de < naive_border_de * 0.4

    # Also verify return_stats=False and mismatched reference resolution handling
    small_ref = cv2.resize(base_ref, (100, 140), interpolation=cv2.INTER_AREA)
    cal_resized = calibrate_scan_to_reference(
        dark_orange_scan, small_ref, interior_margin=0.15, return_stats=False
    )
    assert isinstance(cal_resized, np.ndarray)
    assert cal_resized.shape == dark_orange_scan.shape
    assert cal_resized.dtype == np.uint8


def test_calibrate_flat_interior_no_div_zero():
    """Uniform interior with zero variance should not divide by zero."""
    flat_scan = np.full((100, 80, 3), 90, dtype=np.uint8)
    flat_ref = np.full((100, 80, 3), 180, dtype=np.uint8)
    cal, stats = calibrate_scan_to_reference(
        flat_scan, flat_ref, interior_margin=0.15, return_stats=True
    )
    assert stats.lab_gain == (1.0, 1.0, 1.0)
    assert cal.shape == flat_scan.shape
    assert stats.interior_delta_e_after < 2.0


def test_extract_lab_border_stats_shape_and_separation():
    """extract_lab_border_stats returns float32 (12,) and separates Orange vs Black borders."""
    orange = _make_synthetic_card(border_rgb=(255, 115, 0), seed=1)
    black = _make_synthetic_card(border_rgb=(18, 18, 22), seed=1)

    s_orange = extract_lab_border_stats(orange, border_ratio=0.15)
    s_black = extract_lab_border_stats(black, border_ratio=0.15)

    assert s_orange.dtype == np.float32
    assert s_orange.shape == (12,)
    assert s_black.shape == (12,)
    # L* mean (idx 0) and b* mean (idx 8) should be far higher for Orange than Black
    assert s_orange[0] > s_black[0] + 40.0
    assert s_orange[8] > s_black[8] + 50.0


def test_local_scanner_prototype_bank_save_load_query(tmp_path: Path, monkeypatch):
    """LocalScannerPrototypeBank saves (npz + json), reloads, and queries cleanly in tmp_path."""
    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path))

    bank = LocalScannerPrototypeBank()
    assert bank.storage_dir == tmp_path / "Cache" / "Scanner_Prototypes"

    orange_card = _make_synthetic_card(border_rgb=(255, 115, 0), seed=10)
    black_card = _make_synthetic_card(border_rgb=(20, 20, 22), seed=11)
    base_card = _make_synthetic_card(border_rgb=(245, 245, 245), seed=12)

    emb_orange_1 = np.array([1.0, 0.1, 0.0, 0.0], dtype=np.float32)
    emb_orange_2 = np.array([0.95, 0.15, 0.0, 0.0], dtype=np.float32)
    emb_black = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
    emb_base = np.array([0.0, 0.0, 0.0, 1.0], dtype=np.float32)

    bank.add_prototype(
        set_name="2025 Topps Chrome",
        subset_name="Orange Sandglitter",
        scanner_source="epson_v600",
        border_embedding=emb_orange_1,
        card_rgb=orange_card,
    )
    bank.add_prototype(
        set_name="2025 Topps Chrome",
        subset_name="Orange Sandglitter",
        scanner_source="epson_v600",
        border_embedding=emb_orange_2,
        card_rgb=orange_card,
    )
    bank.add_prototype(
        set_name="2025 Topps Chrome",
        subset_name="Black Sandglitter",
        scanner_source="epson_v600",
        border_embedding=emb_black,
        card_rgb=black_card,
    )
    bank.add_prototype(
        set_name="2025 Topps Chrome",
        subset_name="Base",
        scanner_source="fujitsu_fi7160",
        border_embedding=emb_base,
        card_rgb=base_card,
    )

    vec_path, meta_path = bank.save()
    assert vec_path.name == "prototypes_vectors.npz"
    assert meta_path.name == "prototypes_meta.json"
    assert vec_path.exists()
    assert meta_path.exists()

    meta_json = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_json["count"] == 3

    # Reload into a fresh instance
    reloaded = LocalScannerPrototypeBank(storage_dir=bank.storage_dir)
    assert reloaded.load() is True

    # Query for Orange Sandglitter
    query_card = _make_synthetic_card(border_rgb=(250, 118, 5), seed=99)
    matches = reloaded.query(
        set_name="2025 Topps Chrome",
        border_embedding=np.array([0.98, 0.12, 0.0, 0.0], dtype=np.float32),
        card_rgb=query_card,
        top_k=3,
    )
    assert len(matches) == 3
    assert isinstance(matches[0], PrototypeMatch)
    assert matches[0].subset_name == "Orange Sandglitter"
    assert matches[0].sample_count == 2
    assert 0.9 <= matches[0].similarity <= 1.0
    assert matches[0].similarity > matches[1].similarity

    # Filter by subset_candidates & scanner_source
    filtered = reloaded.query(
        set_name="2025 Topps Chrome",
        border_embedding=emb_base,
        card_rgb=base_card,
        subset_candidates=["Base", "Black Sandglitter"],
        scanner_source="fujitsu_fi7160",
    )
    assert len(filtered) == 1
    assert filtered[0].subset_name == "Base"

    # score_subset helper
    score = reloaded.score_subset(
        set_name="2025 Topps Chrome",
        subset_name="Orange Sandglitter",
        border_embedding=np.array([0.98, 0.12, 0.0, 0.0], dtype=np.float32),
        card_rgb=query_card,
    )
    assert score is not None and 0.9 <= score <= 1.0
    assert (
        reloaded.score_subset(
            set_name="2025 Topps Chrome",
            subset_name="Nonexistent Parallel",
            border_embedding=emb_orange_1,
        )
        is None
    )


def test_build_synthetic_parallel_preview_median_border_and_exact_interior():
    """build_synthetic_parallel_preview composites median peer border around Player A's exact interior."""
    h, w = 200, 140
    border_ratio = 0.15
    iy1 = int(round(h * border_ratio))
    iy2 = h - iy1
    ix1 = int(round(w * border_ratio))
    ix2 = w - ix1

    player_a_base = _make_synthetic_card(height=h, width=w, border_rgb=(245, 245, 245), seed=101)

    # 5 peers with Orange border (255, 115, 0) and distinct player interiors
    peers = []
    for idx in range(5):
        peer = _make_synthetic_card(height=h, width=w, border_rgb=(255, 115, 0), seed=200 + idx)
        peers.append(peer)

    # Inject a strong outlier patch into peer[0]'s top-left border to verify median robustness
    peers[0][:10, :10] = np.array([0, 0, 255], dtype=np.uint8)
    # Resize peer[4] to test automatic peer resizing
    peers[4] = cv2.resize(peers[4], (w // 2, h // 2), interpolation=cv2.INTER_AREA)

    preview = build_synthetic_parallel_preview(
        player_base_warped=player_a_base,
        peer_parallel_warped_list=peers,
        border_ratio=border_ratio,
    )

    assert preview.shape == player_a_base.shape
    assert preview.dtype == np.uint8

    # Player A's interior pixels must be bit-for-bit unmodified
    assert np.array_equal(preview[iy1:iy2, ix1:ix2], player_a_base[iy1:iy2, ix1:ix2])

    # Border must match Orange median (outlier in peer[0] rejected by median)
    assert np.allclose(preview[:10, :10], np.array([255, 115, 0]), atol=2)
    assert np.allclose(preview[5, w // 2], np.array([255, 115, 0]), atol=2)
    assert np.allclose(preview[h - 5, w // 2], np.array([255, 115, 0]), atol=2)
