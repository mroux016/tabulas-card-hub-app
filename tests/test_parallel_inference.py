from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import cv2
import numpy as np
import pytest

from Core.parallel_inference import (
    COLOR_DIM,
    EMBED_DIM,
    FINISH_DIM,
    ParallelCandidateScore,
    ParallelTaxonomyMatch,
    PatchEmbeddingExtractor,
    ZeroShotParallelInferencer,
    decompose_parallel_name,
    load_parallel_taxonomy,
)


# ==============================================================================
# SYNTHETIC CARD RENDERER (FAST, DETERMINISTIC, IN-MEMORY)
# ==============================================================================
def _render_player_interior(
    player_seed: int,
    h: int = 280,
    w: int = 200,
) -> np.ndarray:
    """Renders a distinct synthetic player portrait/action interior `(h, w, 3)` RGB uint8."""
    rng = np.random.default_rng(10_000 + player_seed * 97)
    img = np.zeros((h, w, 3), dtype=np.uint8)

    # Distinct sky/stadium background gradient per player
    bg_top = rng.integers(35, 225, size=3, dtype=np.int32)
    bg_bot = rng.integers(35, 225, size=3, dtype=np.int32)
    t_y = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    grad = np.clip(bg_top * (1.0 - t_y) + bg_bot * t_y, 0, 255).astype(np.uint8)
    img[:, :, :] = grad

    # Stadium diagonal stripes / structure
    stripe_color = tuple(int(x) for x in rng.integers(25, 235, size=3))
    offset = int(rng.integers(-30, 30))
    cv2.line(img, (20, 60 + offset), (w - 20, 140 - offset), stripe_color, 8)
    cv2.line(img, (20, 170 - offset), (w - 20, 95 + offset), stripe_color, 5)

    # Player jersey torso + shoulders (distinct color & position per player)
    jersey_color = tuple(int(x) for x in rng.integers(20, 240, size=3))
    cap_color = tuple(int(x) for x in rng.integers(20, 240, size=3))
    skin_color = (210, 168, 140)
    cx = w // 2 + int(rng.integers(-18, 19))
    cy = int(h * 0.46) + int(rng.integers(-12, 13))

    cv2.ellipse(img, (cx, cy + 52), (42, 58), 0, 0, 360, jersey_color, -1)
    # Jersey stripe / number accent
    accent = tuple(int(255 - x) for x in jersey_color)
    cv2.rectangle(img, (cx - 14, cy + 32), (cx + 14, cy + 68), accent, -1)
    # Head & cap
    cv2.circle(img, (cx, cy - 12), 20, skin_color, -1)
    cv2.ellipse(img, (cx, cy - 24), (21, 12), 0, 180, 360, cap_color, -1)

    # Bat / action pose element
    bat_dx = int(rng.integers(-45, 46))
    cv2.line(img, (cx + 15, cy + 35), (cx + 15 + bat_dx, cy - 40), (165, 118, 68), 6)

    # Bottom player nameplate banner inside the interior
    banner_color = tuple(int(x) for x in rng.integers(15, 220, size=3))
    cv2.rectangle(img, (30, h - 58), (w - 30, h - 36), banner_color, -1)
    return img


def _render_parallel_card(
    player_seed: int,
    parallel_style: str,
    scan_seed: int = 0,
    h: int = 280,
    w: int = 200,
    border_frac: float = 0.14,
) -> np.ndarray:
    """
    Renders a synthetic card `(h, w, 3)` RGB uint8 combining a player's interior photo
    with a physically plausible parallel border (Base, Orange Rainbow Foil,
    Black Sandglitter, Orange Sandglitter, etc.).
    """
    rng = np.random.default_rng(50_000 + player_seed * 131 + scan_seed * 7919)
    card = _render_player_interior(player_seed, h=h, w=w).astype(np.float32)

    bx = max(8, int(round(w * border_frac)))
    by = max(10, int(round(h * border_frac)))
    border_mask = np.ones((h, w), dtype=bool)
    border_mask[by : h - by, bx : w - bx] = False

    yy, xx = np.meshgrid(np.linspace(0.0, 1.0, h, dtype=np.float32), np.linspace(0.0, 1.0, w, dtype=np.float32), indexing="ij")
    border_canvas = np.zeros((h, w, 3), dtype=np.float32)

    style_low = parallel_style.strip().lower()
    if style_low == "base":
        # Smooth off-white paper border
        border_canvas[:, :, 0] = 242.0
        border_canvas[:, :, 1] = 240.0
        border_canvas[:, :, 2] = 235.0
        border_canvas += rng.normal(0.0, 0.8, size=(h, w, 3)).astype(np.float32)

    elif style_low == "orange rainbow foil":
        # Vivid orange border with smooth diagonal iridescent rainbow sheen bands
        base_rgb = np.array([234.0, 118.0, 26.0], dtype=np.float32)
        phase = 2.0 * np.pi * (1.8 * xx + 1.4 * yy) + float(rng.uniform(-0.15, 0.15))
        sheen_r = 22.0 * np.sin(phase)
        sheen_g = 28.0 * np.sin(phase + 2.094)
        sheen_b = 34.0 * np.sin(phase + 4.188)
        spec_band = 18.0 * np.cos(2.0 * np.pi * (1.2 * xx - 0.9 * yy))
        border_canvas[:, :, 0] = base_rgb[0] + sheen_r + spec_band
        border_canvas[:, :, 1] = base_rgb[1] + sheen_g + 0.8 * spec_band
        border_canvas[:, :, 2] = base_rgb[2] + sheen_b + 0.5 * spec_band

    elif style_low == "black sandglitter":
        # Deep black base with isotropic pinpoint high-frequency micro-glitter sparkles
        base_rgb = np.array([24.0, 24.0, 28.0], dtype=np.float32)
        border_canvas[:, :, :] = base_rgb
        grain = rng.normal(0.0, 10.0, size=(h, w, 1)).astype(np.float32)
        sparkle_mask = rng.random((h, w, 1)) < 0.16
        sparkle_amp = rng.uniform(55.0, 145.0, size=(h, w, 1)).astype(np.float32) * sparkle_mask
        dark_pit_mask = rng.random((h, w, 1)) < 0.08
        dark_pit = -rng.uniform(12.0, 22.0, size=(h, w, 1)).astype(np.float32) * dark_pit_mask
        border_canvas = border_canvas + grain + sparkle_amp + dark_pit

    elif style_low == "orange sandglitter":
        # Vivid orange base with the SAME isotropic pinpoint micro-glitter speckle physics
        base_rgb = np.array([234.0, 118.0, 26.0], dtype=np.float32)
        border_canvas[:, :, :] = base_rgb
        grain = rng.normal(0.0, 10.0, size=(h, w, 1)).astype(np.float32)
        sparkle_mask = rng.random((h, w, 1)) < 0.16
        sparkle_amp = rng.uniform(45.0, 115.0, size=(h, w, 1)).astype(np.float32) * sparkle_mask
        dark_pit_mask = rng.random((h, w, 1)) < 0.12
        dark_pit = -rng.uniform(35.0, 75.0, size=(h, w, 1)).astype(np.float32) * dark_pit_mask
        border_canvas = border_canvas + grain + sparkle_amp + dark_pit

    elif style_low == "filagree foil":
        # Neutral metallic foil border with smooth diagonal iridescent rainbow sheen
        base_rgb = np.array([196.0, 198.0, 204.0], dtype=np.float32)
        phase = 2.0 * np.pi * (1.8 * xx + 1.4 * yy) + float(rng.uniform(-0.15, 0.15))
        sheen_r = 24.0 * np.sin(phase)
        sheen_g = 26.0 * np.sin(phase + 2.094)
        sheen_b = 28.0 * np.sin(phase + 4.188)
        spec_band = 16.0 * np.cos(2.0 * np.pi * (1.2 * xx - 0.9 * yy))
        border_canvas[:, :, 0] = base_rgb[0] + sheen_r + spec_band
        border_canvas[:, :, 1] = base_rgb[1] + sheen_g + 0.9 * spec_band
        border_canvas[:, :, 2] = base_rgb[2] + sheen_b + 0.8 * spec_band

    elif style_low == "filagree blue foil":
        # Vivid blue foil border with the same diagonal iridescent rainbow sheen
        base_rgb = np.array([34.0, 96.0, 224.0], dtype=np.float32)
        phase = 2.0 * np.pi * (1.8 * xx + 1.4 * yy) + float(rng.uniform(-0.15, 0.15))
        sheen_r = 20.0 * np.sin(phase)
        sheen_g = 24.0 * np.sin(phase + 2.094)
        sheen_b = 26.0 * np.sin(phase + 4.188)
        spec_band = 16.0 * np.cos(2.0 * np.pi * (1.2 * xx - 0.9 * yy))
        border_canvas[:, :, 0] = base_rgb[0] + sheen_r + 0.6 * spec_band
        border_canvas[:, :, 1] = base_rgb[1] + sheen_g + 0.8 * spec_band
        border_canvas[:, :, 2] = base_rgb[2] + sheen_b + spec_band

    elif style_low == "chrome refractor":
        # Mid-silver/gray metallic chrome border with strong directional refractor bands
        base_rgb = np.array([138.0, 142.0, 150.0], dtype=np.float32)
        phase = 2.0 * np.pi * (2.3 * xx - 1.8 * yy) + float(rng.uniform(-0.15, 0.15))
        sheen_r = 38.0 * np.sin(phase)
        sheen_g = 38.0 * np.sin(phase + 2.094)
        sheen_b = 40.0 * np.sin(phase + 4.188)
        border_canvas[:, :, 0] = base_rgb[0] + sheen_r
        border_canvas[:, :, 1] = base_rgb[1] + sheen_g
        border_canvas[:, :, 2] = base_rgb[2] + sheen_b

    elif style_low == "mini black border":
        # Smooth matte black paper border (color=black, finish=paper_base)
        border_canvas[:, :, 0] = 24.0
        border_canvas[:, :, 1] = 24.0
        border_canvas[:, :, 2] = 28.0
        border_canvas += rng.normal(0.0, 0.8, size=(h, w, 3)).astype(np.float32)

    elif style_low == "silver portrait":
        # Smooth matte silver/gray paper border (color=silver, finish=paper_base)
        border_canvas[:, :, 0] = 172.0
        border_canvas[:, :, 1] = 175.0
        border_canvas[:, :, 2] = 182.0
        border_canvas += rng.normal(0.0, 0.9, size=(h, w, 3)).astype(np.float32)

    else:
        raise ValueError(f"Unsupported synthetic style: {parallel_style}")

    card[border_mask] = border_canvas[border_mask]

    # Subtle realistic scanner sensor noise across the whole card
    if scan_seed != 0:
        card += rng.normal(0.0, 1.5, size=(h, w, 3)).astype(np.float32)

    return np.clip(np.round(card), 0, 255).astype(np.uint8)


# ==============================================================================
# DUCK-TYPED PROTOTYPE BANK FOR INTEGRATION TESTS
# ==============================================================================
class _DuckPrototypeBank:
    """Matches `LocalScannerPrototypeBank.score_subset` contract for deterministic tests."""

    def __init__(self) -> None:
        self._protos: dict[tuple[str, str], list[np.ndarray]] = {}
        self.queries: list[dict[str, object]] = []

    def add_prototype(self, set_name: str, subset_name: str, border_embedding: np.ndarray) -> None:
        vec = np.asarray(border_embedding, dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 1e-6:
            vec = vec / norm
        self._protos.setdefault((set_name, subset_name), []).append(vec)

    def score_subset(
        self,
        set_name: str,
        subset_name: str,
        border_embedding: np.ndarray,
        card_rgb: Optional[np.ndarray] = None,
        lab_stats: Optional[np.ndarray] = None,
        scanner_source: Optional[str] = None,
    ) -> Optional[float]:
        self.queries.append(
            {
                "set_name": set_name,
                "subset_name": subset_name,
                "scanner_source": scanner_source,
                "has_rgb": card_rgb is not None,
            }
        )
        vecs = self._protos.get((set_name, subset_name))
        if not vecs:
            return None
        proto = np.mean(vecs, axis=0)
        proto_n = proto / max(1e-6, float(np.linalg.norm(proto)))
        q = np.asarray(border_embedding, dtype=np.float32)
        q_n = q / max(1e-6, float(np.linalg.norm(q)))
        cos = float(np.dot(q_n, proto_n))
        return float(np.clip(0.5 * (cos + 1.0), 0.0, 1.0))


# ==============================================================================
# TESTS: TAXONOMY LOADING & DECOMPOSITION
# ==============================================================================
def test_parallel_taxonomy_json_schema_and_axes() -> None:
    tax = load_parallel_taxonomy()
    expected_colors = {
        "base_white", "orange", "black", "gold", "blue", "red",
        "green", "purple", "pink", "yellow", "aqua", "silver", "sepia",
    }
    expected_finishes = {
        "paper_base", "rainbow_foil", "sandglitter", "refractor", "crackle",
        "holofoil", "shimmer", "wave", "mojo", "pulsar", "diamante",
    }
    assert expected_colors.issubset(set(tax["colors"].keys()))
    assert expected_finishes.issubset(set(tax["finishes"].keys()))


@pytest.mark.parametrize(
    ("raw", "exp_color", "exp_finish", "exp_base"),
    [
        ("Base", "base_white", "paper_base", True),
        ("", "base_white", "paper_base", True),
        ("Base Set", "base_white", "paper_base", True),
        ("Orange Sandglitter", "orange", "sandglitter", False),
        ("Orange Sandglitter /25", "orange", "sandglitter", False),
        ("Orange Rainbow Foil", "orange", "rainbow_foil", False),
        ("Black Sandglitter", "black", "sandglitter", False),
        ("Orange Crackle Foil /299", "orange", "crackle", False),
        ("Blue Holo Foil /99", "blue", "holofoil", False),
        ("Rose Gold Shimmer Refractor /50", "gold", "shimmer", False),
        ("Aqua Wave Refractor", "aqua", "wave", False),
        ("Purple Mojo Refractor", "purple", "mojo", False),
        ("Green Pulsar", "green", "pulsar", False),
        ("Pink Diamante Foil", "pink", "diamante", False),
        ("Sepia", "sepia", "paper_base", False),
        ("Silver Foil", "silver", "rainbow_foil", False),
        ("Base Red", "red", "paper_base", False),
        ("Mother's Day Hot Pink /50", "pink", "paper_base", False),
        ("Father's Day Powder Blue /50", "blue", "paper_base", False),
        ("Numbered Parallel", "base_white", "paper_base", False),
    ],
)
def test_decompose_parallel_name_longest_phrase_first(
    raw: str,
    exp_color: str,
    exp_finish: str,
    exp_base: bool,
) -> None:
    match = decompose_parallel_name(raw)
    assert isinstance(match, ParallelTaxonomyMatch)
    assert match.raw_name == raw
    assert match.color == exp_color
    assert match.finish == exp_finish
    assert match.is_base is exp_base


# ==============================================================================
# TESTS: EXTRACTOR SHAPES, SUBSPACES & MISSING-ONNX FALLBACK
# ==============================================================================
def test_extractor_shapes_and_missing_onnx_fallback(tmp_path: Path) -> None:
    missing_onnx = tmp_path / "does_not_exist_dinov2.onnx"
    ext = PatchEmbeddingExtractor(model_path=missing_onnx, prefer_gpu=True)
    assert ext.backend_mode == "offline_fallback"
    assert ext.provider == "offline_cpu"
    assert ext.load_error is not None

    # Corrupt ONNX file should also gracefully fall back without raising
    corrupt_onnx = tmp_path / "corrupt_dinov2.onnx"
    corrupt_onnx.write_bytes(b"not a valid onnx protobuf")
    ext_corrupt = PatchEmbeddingExtractor(model_path=corrupt_onnx, prefer_gpu=True)
    assert ext_corrupt.backend_mode == "offline_fallback"

    card = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter")
    int_v, border_g, full_v = ext.extract(card)

    assert int_v.dtype == np.float32 and int_v.shape == (EMBED_DIM,)
    assert full_v.dtype == np.float32 and full_v.shape == (EMBED_DIM,)
    assert border_g.dtype == np.float32 and border_g.shape == (ext.n_border_patches, EMBED_DIM)
    assert abs(float(np.linalg.norm(int_v)) - 1.0) < 1e-4
    assert abs(float(np.linalg.norm(full_v)) - 1.0) < 1e-4

    color_v, finish_v = ext.extract_color_finish_vectors(border_g)
    assert color_v.dtype == np.float32 and color_v.shape == (COLOR_DIM,)
    assert finish_v.dtype == np.float32 and finish_v.shape == (FINISH_DIM,)
    assert abs(float(np.linalg.norm(color_v)) - 1.0) < 1e-4
    assert abs(float(np.linalg.norm(finish_v)) - 1.0) < 1e-4

    # Deterministic check
    int_v2, border_g2, full_v2 = ext.extract(card)
    assert np.allclose(int_v, int_v2)
    assert np.allclose(border_g, border_g2)
    assert np.allclose(full_v, full_v2)


def test_extractor_custom_backend_fn() -> None:
    def _custom_fn(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        mean_c = rgb.mean(axis=(0, 1)).astype(np.float32) / 255.0
        int_v = np.pad(mean_c, (0, 29))
        grid = np.tile(np.pad(mean_c, (0, 29)), (12, 1))
        full_v = np.pad(mean_c, (0, 29))
        return int_v, grid, full_v

    ext = PatchEmbeddingExtractor(backend_fn=_custom_fn)
    assert ext.backend_mode == "custom_fn"
    card = _render_parallel_card(player_seed=1, parallel_style="Base")
    int_v, border_g, full_v = ext.extract(card)
    assert int_v.shape == (32,)
    assert border_g.shape == (12, 32)
    assert full_v.shape == (32,)
    c_v, f_v = ext.extract_color_finish_vectors(border_g)
    assert c_v.ndim == 1 and f_v.ndim == 1


# ==============================================================================
# TESTS: CANONICAL ZERO-SHOT SCENARIO (<1s OFFLINE)
# ==============================================================================
def test_canonical_zero_shot_orange_sandglitter_scenario(tmp_path: Path) -> None:
    """
    Canonical scenario verified offline in <1s:
      - Player A has `Base`, `Orange Rainbow Foil`, and `Black Sandglitter`.
      - Players B-F have `Orange Sandglitter` + `Base`.
      - Scanned `Player A - Orange Sandglitter` ranks #1 ahead of `Base`,
        `Orange Rainbow Foil`, and `Black Sandglitter`, with transparent
        score breakdowns (`interior_sim`, `style_delta_sim`, `factorized_score`,
        `color_sim`, `finish_sim`).
    """
    t0 = time.perf_counter()

    # Player A (seed=1) references — NO Orange Sandglitter!
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }

    # Peer Players B-F (seeds 2..6) each have Orange Sandglitter + Base
    peer_refs = {
        f"Player_{chr(66 + idx)}": {
            "Base": _render_parallel_card(player_seed=2 + idx, parallel_style="Base", scan_seed=20 + idx),
            "Orange Sandglitter": _render_parallel_card(
                player_seed=2 + idx, parallel_style="Orange Sandglitter", scan_seed=30 + idx
            ),
        }
        for idx in range(5)
    }

    # Query scan: unseen Player A - Orange Sandglitter with independent scanner noise/glitter seed
    query_scan = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter", scan_seed=999)

    # Also verify missing ONNX path falls back transparently in tmp_path
    extractor = PatchEmbeddingExtractor(model_path=tmp_path / "missing_dinov2.onnx")
    inferencer = ZeroShotParallelInferencer(extractor=extractor)

    candidates = ["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"]
    ranked = inferencer.infer(
        query_rgb=query_scan,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs,
        set_name="2025 Topps Series 1",
        card_number="1",
        scanner_source="epson_v600",
    )
    elapsed_sec = time.perf_counter() - t0

    assert elapsed_sec < 1.0, f"Canonical scenario took {elapsed_sec:.3f}s (expected <1.0s)"
    assert len(ranked) == 4
    assert all(isinstance(r, ParallelCandidateScore) for r in ranked)

    # Orange Sandglitter MUST rank #1 decisively
    assert ranked[0].subset_name == "Orange Sandglitter"
    by_name = {r.subset_name: r for r in ranked}
    osg = by_name["Orange Sandglitter"]
    orf = by_name["Orange Rainbow Foil"]
    bsg = by_name["Black Sandglitter"]
    base = by_name["Base"]

    assert osg.total_score > orf.total_score + 0.10
    assert osg.total_score > bsg.total_score + 0.10
    assert osg.total_score > base.total_score + 0.25

    # Transparent score breakdowns on winner
    assert osg.interior_sim > 0.85
    assert osg.direct_sim is None  # Unseen on Player A
    assert osg.style_delta_sim is not None and osg.style_delta_sim > 0.75
    assert osg.color_sim is not None and osg.color_sim > 0.85
    assert osg.finish_sim is not None and osg.finish_sim > 0.85
    assert osg.factorized_score is not None and osg.factorized_score > 0.85

    # Single-axis disentanglement verification:
    # Orange Rainbow Foil matches color (orange) but NOT finish (rainbow_foil vs sandglitter)
    assert orf.color_sim is not None and orf.color_sim > 0.80
    assert orf.finish_sim is not None and orf.finish_sim < osg.finish_sim - 0.25
    assert orf.factorized_score is not None and osg.factorized_score > orf.factorized_score + 0.15

    # Black Sandglitter matches finish (sandglitter) but NOT color (black vs orange)
    assert bsg.finish_sim is not None and bsg.finish_sim > 0.80
    assert bsg.color_sim is not None and bsg.color_sim < osg.color_sim - 0.40
    assert bsg.factorized_score is not None and osg.factorized_score > bsg.factorized_score + 0.20

    # Breakdown dict is complete and JSON-serializable
    for key in ("interior_sim", "style_delta_sim", "factorized_score", "color_sim", "finish_sim", "active_weights"):
        assert key in osg.breakdown
    assert osg.breakdown["style_delta_peer_count"] == 5
    json.dumps(osg.breakdown)


def test_pure_factorized_zero_shot_without_peers() -> None:
    """Even with ZERO peer references, Color x Finish factorization ranks Orange Sandglitter #1."""
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    query_scan = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter", scan_seed=777)

    inferencer = ZeroShotParallelInferencer()
    ranked = inferencer.infer(
        query_rgb=query_scan,
        candidate_parallels=["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter", "Purple Pulsar"],
        player_refs=player_a_refs,
        peer_refs=None,
    )

    assert ranked[0].subset_name == "Orange Sandglitter"
    assert ranked[0].direct_sim is None
    assert ranked[0].style_delta_sim is None
    assert ranked[0].factorized_score is not None and ranked[0].factorized_score > 0.80
    # Unsupported mystery candidate with no parallel evidence must rank last
    assert ranked[-1].subset_name == "Purple Pulsar"


@pytest.mark.parametrize("true_parallel", ["Base", "Orange Rainbow Foil", "Black Sandglitter"])
def test_seen_parallels_still_rank_first_when_scanned(true_parallel: str) -> None:
    """Control check: seen parallels on Player A still rank #1 when actually scanned."""
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    peer_refs = {
        f"Player_{chr(66 + idx)}": {
            "Base": _render_parallel_card(player_seed=2 + idx, parallel_style="Base", scan_seed=20 + idx),
            "Orange Sandglitter": _render_parallel_card(
                player_seed=2 + idx, parallel_style="Orange Sandglitter", scan_seed=30 + idx
            ),
        }
        for idx in range(5)
    }

    query_scan = _render_parallel_card(player_seed=1, parallel_style=true_parallel, scan_seed=888)
    inferencer = ZeroShotParallelInferencer()
    ranked = inferencer.infer(
        query_rgb=query_scan,
        candidate_parallels=["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"],
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    assert ranked[0].subset_name == true_parallel
    assert ranked[0].direct_sim is not None and ranked[0].direct_sim > 0.85


# ==============================================================================
# TESTS: LocalScannerPrototypeBank INTEGRATION (DUCK-TYPED + REAL IF AVAILABLE)
# ==============================================================================
def test_prototype_bank_duck_typed_integration() -> None:
    extractor = PatchEmbeddingExtractor()
    bank = _DuckPrototypeBank()
    set_name = "2025 Topps Series 1"

    # Register a previously confirmed scanner prototype for Orange Sandglitter
    for p_seed in (2, 3, 4):
        ref_card = _render_parallel_card(player_seed=p_seed, parallel_style="Orange Sandglitter", scan_seed=50 + p_seed)
        _, b_grid, _ = extractor.extract(ref_card)
        bank.add_prototype(set_name, "Orange Sandglitter", extractor.pool_border_embedding(b_grid))

    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    query_scan = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter", scan_seed=555)

    inferencer = ZeroShotParallelInferencer(extractor=extractor, prototype_bank=bank)
    ranked = inferencer.infer(
        query_rgb=query_scan,
        candidate_parallels=["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"],
        player_refs=player_a_refs,
        set_name=set_name,
        scanner_source="epson_v600",
    )

    assert len(bank.queries) == 4
    by_name = {r.subset_name: r for r in ranked}
    assert ranked[0].subset_name == "Orange Sandglitter"
    assert by_name["Orange Sandglitter"].prototype_sim is not None
    assert by_name["Orange Sandglitter"].prototype_sim > 0.85
    assert by_name["Base"].prototype_sim is None
    assert "prototype_sim" in by_name["Orange Sandglitter"].breakdown["active_weights"]


def test_real_local_scanner_prototype_bank_if_available(tmp_path: Path) -> None:
    """Integrates directly with Core.color_calibration.LocalScannerPrototypeBank when present."""
    try:
        from Core.color_calibration import LocalScannerPrototypeBank
    except ImportError:
        pytest.skip("Core.color_calibration.LocalScannerPrototypeBank not yet present in sandbox")

    extractor = PatchEmbeddingExtractor()
    bank = LocalScannerPrototypeBank(storage_dir=tmp_path / "scanner_protos")
    set_name = "2025 Topps Series 1"

    for p_seed in (2, 3, 4):
        ref_card = _render_parallel_card(player_seed=p_seed, parallel_style="Orange Sandglitter", scan_seed=60 + p_seed)
        _, b_grid, _ = extractor.extract(ref_card)
        bank.add_prototype(
            set_name=set_name,
            subset_name="Orange Sandglitter",
            scanner_source="epson_v600",
            border_embedding=extractor.pool_border_embedding(b_grid),
            card_rgb=ref_card,
        )
    bank.save()

    reloaded_bank = LocalScannerPrototypeBank(storage_dir=tmp_path / "scanner_protos")
    assert reloaded_bank.load() is True

    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    query_scan = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter", scan_seed=666)

    inferencer = ZeroShotParallelInferencer(extractor=extractor, prototype_bank=reloaded_bank)
    ranked = inferencer.infer(
        query_rgb=query_scan,
        candidate_parallels=["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"],
        player_refs=player_a_refs,
        set_name=set_name,
        scanner_source="epson_v600",
    )

    assert ranked[0].subset_name == "Orange Sandglitter"
    assert ranked[0].prototype_sim is not None and ranked[0].prototype_sim > 0.70


def test_vision_grader_verify_and_correct_parallel_match_zeroshot_orange_sandglitter(tmp_path, monkeypatch):
    """
    Phase 2 end-to-end integration test inside `Core.vision_grader.verify_and_correct_parallel_match`:
      - Player A has direct images ONLY for Base, Orange Rainbow Foil, Black Sandglitter
      - Peers B..E have Base + Orange Sandglitter
      - Scanned Player A (Orange Sandglitter) must self-correct from Base -> Orange Sandglitter
    """
    from PIL import Image
    from Core import vision_grader as vg

    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", tmp_path / "RefLib")
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", tmp_path / "Reviewed")

    set_name = "2026 Topps Baseball"
    s_key = vg.canonical_set_key(set_name)

    def _save_card(name: str, arr: np.ndarray) -> str:
        p = tmp_path / f"{name}.jpg"
        Image.fromarray(arr).save(p, format="JPEG", quality=96)
        return str(p)

    # Player A (card "10") has Base, Orange Rainbow Foil, Black Sandglitter (NO Orange Sandglitter!)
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

    query_arr = _render_parallel_card(1, "Orange Sandglitter", scan_seed=99)
    res = vg.verify_and_correct_parallel_match(
        front_img=Image.fromarray(query_arr),
        front_box=(0, 0, query_arr.shape[1], query_arr.shape[0]),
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
    )

    assert res["subset"] == "Orange Sandglitter", f"Unexpected winner: {res}"
    assert res["self_corrected"] is True
    assert "ZS:" in res["top3_str"]


# ==============================================================================
# TESTS: AUTO-DISCOVERY, DML INFERENCE GUARD & INFERENCER CONFIG HOOKS
# ==============================================================================
def _make_stub_ort_module(
    available_providers: list[str],
    *,
    run_error: Optional[Exception] = None,
    init_lock_states: Optional[list[bool]] = None,
    run_lock_states: Optional[list[bool]] = None,
):
    """Builds a lightweight offline stub `onnxruntime` module for unit tests."""
    import Core.compute_backend as cb

    class _FakeSessionOptions:
        def __init__(self) -> None:
            self.enable_mem_pattern = True
            self.execution_mode = 0

    class _FakeExecutionMode:
        ORT_SEQUENTIAL = 0

    class _FakeInferenceSession:
        def __init__(self, model_path: str, sess_options=None, providers=None) -> None:
            self.model_path = model_path
            self.sess_options = sess_options
            self._providers = list(providers or ["CPUExecutionProvider"])
            if init_lock_states is not None:
                init_lock_states.append(cb._DML_RUN_LOCK.locked())

        def get_providers(self) -> list[str]:
            return list(self._providers)

        def get_inputs(self):
            return [SimpleNamespace(name="pixel_values", shape=[1, 3, 224, 224])]

        def run(self, output_names, feed_dict):
            if run_lock_states is not None:
                run_lock_states.append(cb._DML_RUN_LOCK.locked())
            if run_error is not None:
                raise run_error
            # CLS + 4x4 spatial patch tokens (1, 17, 64)
            rng = np.random.default_rng(12345)
            tokens = rng.standard_normal((1, 17, 64)).astype(np.float32)
            return [tokens]

    return SimpleNamespace(
        get_available_providers=lambda: list(available_providers),
        SessionOptions=_FakeSessionOptions,
        ExecutionMode=_FakeExecutionMode,
        InferenceSession=_FakeInferenceSession,
    )


def test_extractor_auto_discover_model_missing_corrupt_disabled_and_stub_onnx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.config as core_cfg

    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(core_cfg, "NEURAL_MODELS_DIR", models_dir)

    # 1. Missing dinov2_vits14.onnx -> fast offline fallback with load_error=None
    ext_missing = PatchEmbeddingExtractor()
    assert ext_missing.auto_discover_model is True
    assert ext_missing.model_path is None
    assert ext_missing.backend_mode == "offline_fallback"
    assert ext_missing.provider == "offline_cpu"
    assert ext_missing.load_error is None

    # 2. Corrupt dinov2_vits14.onnx -> auto-discovered, falls back with load_error set
    cand = models_dir / "dinov2_vits14.onnx"
    cand.write_bytes(b"corrupt onnx weights payload")
    ext_corrupt = PatchEmbeddingExtractor()
    assert ext_corrupt.model_path == cand
    assert ext_corrupt.backend_mode == "offline_fallback"
    assert ext_corrupt.provider == "offline_cpu"
    assert ext_corrupt.load_error is not None

    # 3. auto_discover_model=False -> skips NEURAL_MODELS_DIR even when file exists
    ext_disabled = PatchEmbeddingExtractor(auto_discover_model=False)
    assert ext_disabled.auto_discover_model is False
    assert ext_disabled.model_path is None
    assert ext_disabled.backend_mode == "offline_fallback"
    assert ext_disabled.provider == "offline_cpu"
    assert ext_disabled.load_error is None

    # 4. Valid (stubbed) ONNX session at NEURAL_MODELS_DIR / "dinov2_vits14.onnx" -> "onnx" mode
    init_locks: list[bool] = []
    fake_ort = _make_stub_ort_module(
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        init_lock_states=init_locks,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)

    ext_onnx = PatchEmbeddingExtractor(prefer_gpu=True, auto_discover_model=True)
    assert ext_onnx.model_path == cand
    assert ext_onnx.backend_mode == "onnx"
    assert ext_onnx.provider == "DmlExecutionProvider"
    assert ext_onnx.load_error is None
    assert init_locks == [True]

    card = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter")
    int_v, border_g, full_v = ext_onnx.extract(card)
    assert int_v.shape == (EMBED_DIM,)
    assert border_g.shape == (ext_onnx.n_border_patches, EMBED_DIM)
    assert full_v.shape == (EMBED_DIM,)
    assert abs(float(np.linalg.norm(int_v)) - 1.0) < 1e-4
    assert abs(float(np.linalg.norm(full_v)) - 1.0) < 1e-4


def test_dml_inference_guard_in_run_onnx_spatial_tokens_and_error_demotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.compute_backend as cb

    model_file = tmp_path / "dinov2_vits14.onnx"
    model_file.write_bytes(b"stub-onnx-bytes")
    card = _render_parallel_card(player_seed=2, parallel_style="Base")

    # 1. DmlExecutionProvider acquires _DML_RUN_LOCK during session.run(...)
    dml_run_locks: list[bool] = []
    fake_ort_dml = _make_stub_ort_module(
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        run_lock_states=dml_run_locks,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort_dml)

    ext_dml = PatchEmbeddingExtractor(model_path=model_file, prefer_gpu=True)
    assert ext_dml.backend_mode == "onnx"
    assert ext_dml.provider == "DmlExecutionProvider"
    assert cb._DML_RUN_LOCK.locked() is False
    ext_dml.extract(card)
    assert dml_run_locks == [True]
    assert cb._DML_RUN_LOCK.locked() is False

    # 2. CPUExecutionProvider passes through without acquiring _DML_RUN_LOCK
    cpu_run_locks: list[bool] = []
    fake_ort_cpu = _make_stub_ort_module(
        ["CPUExecutionProvider"],
        run_lock_states=cpu_run_locks,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort_cpu)

    ext_cpu = PatchEmbeddingExtractor(model_path=model_file, prefer_gpu=False)
    assert ext_cpu.backend_mode == "onnx"
    assert ext_cpu.provider == "CPUExecutionProvider"
    ext_cpu.extract(card)
    assert cpu_run_locks == [False]
    assert cb._DML_RUN_LOCK.locked() is False

    # 3. Runtime error inside DirectML session.run releases _DML_RUN_LOCK and demotes cleanly
    err_run_locks: list[bool] = []
    fake_ort_err = _make_stub_ort_module(
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        run_error=RuntimeError("DirectML device hung"),
        run_lock_states=err_run_locks,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort_err)

    ext_err = PatchEmbeddingExtractor(model_path=model_file, prefer_gpu=True)
    assert ext_err.backend_mode == "onnx"
    assert ext_err.provider == "DmlExecutionProvider"

    int_v, border_g, full_v = ext_err.extract(card)
    assert err_run_locks == [True]
    assert cb._DML_RUN_LOCK.locked() is False
    assert ext_err.backend_mode == "offline_fallback"
    assert ext_err.provider == "offline_cpu"
    assert ext_err._session is None
    assert ext_err.load_error is not None and "DirectML device hung" in ext_err.load_error
    assert int_v.shape == (EMBED_DIM,)
    assert border_g.shape == (ext_err.n_border_patches, EMBED_DIM)
    assert full_v.shape == (EMBED_DIM,)


def test_inferencer_config_and_weight_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.config as core_cfg

    models_dir = tmp_path / "models_hook"
    models_dir.mkdir(parents=True, exist_ok=True)
    corrupt_default = models_dir / "dinov2_vits14.onnx"
    corrupt_default.write_bytes(b"invalid onnx bytes")
    monkeypatch.setattr(core_cfg, "NEURAL_MODELS_DIR", models_dir)

    # auto_discover_model=False skips NEURAL_MODELS_DIR and delegates backend_mode/provider
    inf_no_auto = ZeroShotParallelInferencer(auto_discover_model=False)
    assert inf_no_auto.backend_mode == "offline_fallback"
    assert inf_no_auto.provider == "offline_cpu"
    assert inf_no_auto.extractor.model_path is None
    assert inf_no_auto.extractor.load_error is None

    # model_path hook with stubbed ONNX session exposes onnx backend_mode & provider
    custom_model = tmp_path / "custom_dinov2.onnx"
    custom_model.write_bytes(b"stub-onnx")
    fake_ort = _make_stub_ort_module(["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)

    inf_onnx = ZeroShotParallelInferencer(model_path=custom_model, prefer_gpu=True)
    assert inf_onnx.backend_mode == "onnx"
    assert inf_onnx.provider == "DmlExecutionProvider"
    assert inf_onnx.extractor.model_path == custom_model

    # signal_weights and interior_blend_weight hooks are per-instance and affect scoring
    orig_class_weights = dict(ZeroShotParallelInferencer.SIGNAL_WEIGHTS)
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    peer_refs = {
        "Player_B": {
            "Base": _render_parallel_card(player_seed=2, parallel_style="Base", scan_seed=20),
            "Orange Sandglitter": _render_parallel_card(player_seed=2, parallel_style="Orange Sandglitter", scan_seed=30),
        }
    }
    query_scan = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter", scan_seed=99)

    inf_custom = ZeroShotParallelInferencer(
        auto_discover_model=False,
        signal_weights={"style_delta_sim": 0.90, "factorized_score": 0.10},
        interior_blend_weight=0.50,
    )
    assert ZeroShotParallelInferencer.SIGNAL_WEIGHTS == orig_class_weights
    assert inf_custom.signal_weights["style_delta_sim"] == pytest.approx(0.90)
    assert inf_custom.signal_weights["factorized_score"] == pytest.approx(0.10)
    assert inf_custom.signal_weights["direct_sim"] == pytest.approx(orig_class_weights["direct_sim"])
    assert inf_custom.interior_blend_weight == pytest.approx(0.50)

    ranked = inf_custom.infer(
        query_rgb=query_scan,
        candidate_parallels=["Base", "Orange Sandglitter"],
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    by_name = {r.subset_name: r for r in ranked}
    osg = by_name["Orange Sandglitter"]
    assert osg.breakdown["active_weights"]["style_delta_sim"] == pytest.approx(0.9, abs=1e-4)
    assert osg.breakdown["active_weights"]["factorized_score"] == pytest.approx(0.1, abs=1e-4)
    expected_total = 0.50 * osg.breakdown["parallel_score"] + 0.50 * osg.interior_sim
    assert osg.total_score == pytest.approx(expected_total, abs=1e-4)

    # interior_blend_weight=0.0 matches pure parallel_score
    inf_zero_int = ZeroShotParallelInferencer(
        auto_discover_model=False,
        interior_blend_weight=0.0,
    )
    ranked_zero = inf_zero_int.infer(
        query_rgb=query_scan,
        candidate_parallels=["Orange Sandglitter"],
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    assert ranked_zero[0].total_score == pytest.approx(ranked_zero[0].breakdown["parallel_score"], abs=1e-5)


# ==============================================================================
# TESTS: TAXONOMY MATCH FLAGS, NON-BASE LEAK FIX, RENORMALIZATION & REF CACHE
# ==============================================================================
@pytest.mark.parametrize(
    ("raw", "exp_color", "exp_finish", "exp_base", "exp_color_matched", "exp_finish_matched"),
    [
        ("Base", "base_white", "paper_base", True, True, True),
        ("", "base_white", "paper_base", True, False, False),
        ("Common", "base_white", "paper_base", True, False, False),
        ("Autograph Relics", "base_white", "paper_base", False, False, False),
        ("Numbered Parallel", "base_white", "paper_base", False, False, False),
        ("1990 Topps Baseball", "base_white", "paper_base", False, False, False),
        ("Orange Sandglitter", "orange", "sandglitter", False, True, True),
        ("White Foil", "base_white", "rainbow_foil", False, True, True),
        ("Rainbow Foil", "base_white", "rainbow_foil", False, False, True),
        ("Sepia", "sepia", "paper_base", False, True, False),
        ("Mother's Day Hot Pink /50", "pink", "paper_base", False, True, False),
        ("Base Red", "red", "paper_base", False, True, True),
        ("Clear /10", "base_white", "paper_base", False, True, False),
    ],
)
def test_taxonomy_color_and_finish_matched_flags(
    raw: str,
    exp_color: str,
    exp_finish: str,
    exp_base: bool,
    exp_color_matched: bool,
    exp_finish_matched: bool,
) -> None:
    match = decompose_parallel_name(raw)
    assert match.color == exp_color
    assert match.finish == exp_finish
    assert match.is_base is exp_base
    assert match.color_matched is exp_color_matched
    assert match.finish_matched is exp_finish_matched

    # Backwards compatibility: 4-argument positional construction still works
    legacy = ParallelTaxonomyMatch("Custom", "orange", "sandglitter", False)
    assert legacy.color_matched is False
    assert legacy.finish_matched is False


def test_base_scan_with_autograph_relics_ranks_base_first_without_taxonomy_leak() -> None:
    """
    Base scan with unrecognized non-base subsets ('Autograph Relics', '1990 Topps Baseball')
    and weak single-axis candidates must rank 'Base' #1, and unrecognized non-base subsets
    must NOT inherit color_sim/finish_sim from the base_white/paper_base pools.
    """
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    peer_refs = {
        "Player_B": {
            "Base": _render_parallel_card(player_seed=2, parallel_style="Base", scan_seed=20),
            "Orange Sandglitter": _render_parallel_card(player_seed=2, parallel_style="Orange Sandglitter", scan_seed=30),
            # Unrecognized non-base ref with a very different border must NOT pollute base_white/paper_base pools
            "Autograph Relics": _render_parallel_card(player_seed=2, parallel_style="Black Sandglitter", scan_seed=40),
        }
    }

    query_base = _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=901)
    inferencer = ZeroShotParallelInferencer(auto_discover_model=False)
    candidates = [
        "Autograph Relics",
        "1990 Topps Baseball",
        "Clear /10",
        "Rainbow Foil",
        "Base",
        "Orange Rainbow Foil",
        "Black Sandglitter",
        "Orange Sandglitter",
    ]
    ranked = inferencer.infer(
        query_rgb=query_base,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    by_name = {r.subset_name: r for r in ranked}

    assert ranked[0].subset_name == "Base"
    base_res = by_name["Base"]
    relic_res = by_name["Autograph Relics"]
    insert_res = by_name["1990 Topps Baseball"]
    clear_res = by_name["Clear /10"]
    rf_res = by_name["Rainbow Foil"]

    # Base decisively beats Autograph Relics, inserts, and single-axis candidates
    assert base_res.total_score > relic_res.total_score + 0.40
    assert base_res.total_score > insert_res.total_score + 0.40
    assert base_res.total_score > clear_res.total_score + 0.40
    assert base_res.total_score > rf_res.total_score + 0.40

    # Unrecognized non-base subsets do NOT pull color_sim/finish_sim from base_white/paper_base
    assert relic_res.taxonomy.is_base is False
    assert relic_res.taxonomy.color_matched is False
    assert relic_res.taxonomy.finish_matched is False
    assert relic_res.color_sim is None
    assert relic_res.finish_sim is None
    assert relic_res.factorized_score is None
    assert relic_res.breakdown["color_ref_count"] == 0
    assert relic_res.breakdown["finish_ref_count"] == 0
    assert insert_res.color_sim is None
    assert insert_res.finish_sim is None
    assert insert_res.factorized_score is None

    # Single-axis non-base candidates only pull the axis that actually matched
    assert clear_res.color_sim is not None
    assert clear_res.finish_sim is None
    assert clear_res.breakdown["finish_ref_count"] == 0
    assert rf_res.color_sim is None
    assert rf_res.finish_sim is not None
    assert rf_res.breakdown["color_ref_count"] == 0

    # Base pools excluded the unrecognized Autograph Relics peer ref (only 2 Base refs: Player A + Player B)
    assert base_res.breakdown["color_ref_count"] == 2
    assert base_res.breakdown["finish_ref_count"] == 2


def test_direct_evidence_beats_factorized_only_renormalization() -> None:
    """
    A candidate with strong `direct_sim` (even when `direct_sim < factorized_score`,
    typical of real scanner-vs-TCDB crops) must beat a factorized-only candidate
    with identical `factorized_score` and zero direct/peer/prototype evidence.
    """
    # Construct a deterministic backend where direct_sim (~0.72) is lower than
    # pooled color_sim / finish_sim (~0.98) — replicating real scanner crop jitter.
    def _jittered_direct_backend(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rng_val = float(rgb[0, 0, 0]) / 255.0
        int_v = np.zeros((EMBED_DIM,), dtype=np.float32)
        int_v[0] = 1.0

        grid = np.zeros((16, EMBED_DIM), dtype=np.float32)
        # Identical color & finish subspaces (high pooled color_sim & finish_sim ~1.0)
        grid[:, 0] = 0.62
        grid[:, COLOR_DIM] = 0.62
        # Slightly rotated spatial/noise subspace between query (rng_val > 0.5) and ref (rng_val <= 0.5)
        if rng_val > 0.5:
            grid[:, COLOR_DIM + FINISH_DIM] = 0.48
        else:
            grid[:, COLOR_DIM + FINISH_DIM + 1] = 0.48
            # Mild per-patch alternating jitter so per-patch cosine is ~0.72 while mean color/finish is ~1.0
            grid[0::2, 1] = 0.35
            grid[1::2, 1] = -0.35
            grid[0::2, COLOR_DIM + 1] = 0.35
            grid[1::2, COLOR_DIM + 1] = -0.35

        full_v = np.mean(grid, axis=0)
        return int_v, grid, full_v

    ext = PatchEmbeddingExtractor(backend_fn=_jittered_direct_backend)
    inferencer = ZeroShotParallelInferencer(extractor=ext)

    ref_img = np.full((64, 48, 3), 20, dtype=np.uint8)
    query_img = np.full((64, 48, 3), 240, dtype=np.uint8)

    # Compare seen "Base" (has direct_sim ~0.70 + factorized ~1.0) vs
    # unseen factorized-only "White Paper" (same base_white + paper_base factorized ~1.0, NO direct ref!)
    ranked_base = inferencer.infer(
        query_rgb=query_img,
        candidate_parallels=["White Paper", "Base", "Autograph Relics"],
        player_refs={"Base": ref_img},
        peer_refs=None,
    )
    by_name = {r.subset_name: r for r in ranked_base}
    assert ranked_base[0].subset_name == "Base"
    assert by_name["Base"].direct_sim is not None and 0.65 < by_name["Base"].direct_sim < 0.85
    assert by_name["White Paper"].direct_sim is None
    assert by_name["White Paper"].factorized_score == pytest.approx(by_name["Base"].factorized_score, abs=1e-4)
    assert by_name["Base"].breakdown["evidence_confidence"] == pytest.approx(1.0)
    assert by_name["White Paper"].breakdown["evidence_confidence"] == pytest.approx(
        inferencer.factorized_only_discount
    )
    assert by_name["Base"].total_score > by_name["White Paper"].total_score

    # Also verify on real synthetic cards: seen "Orange Rainbow Foil" beats unseen
    # same-taxonomy factorized-only "Copper Foil" when scanning Orange Rainbow Foil
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
    }
    query_orf = _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=505)
    real_inf = ZeroShotParallelInferencer(auto_discover_model=False)
    ranked_orf = real_inf.infer(
        query_rgb=query_orf,
        candidate_parallels=["Copper Foil", "Orange Rainbow Foil", "Base"],
        player_refs=player_a_refs,
    )
    assert ranked_orf[0].subset_name == "Orange Rainbow Foil"
    assert ranked_orf[0].total_score > ranked_orf[1].total_score + 0.05


def test_reference_embedding_cache_avoids_redundant_extractions_and_is_bounded() -> None:
    """
    Repeated `infer()` calls across cards in the same set reuse cached `_ExtractedRef`
    entries (even when passed fresh array copies), and cache size stays bounded via LRU.
    """
    extractor = PatchEmbeddingExtractor(auto_discover_model=False)
    orig_extract = extractor.extract
    extract_calls = 0

    def _counting_extract(card_rgb: np.ndarray):
        nonlocal extract_calls
        extract_calls += 1
        return orig_extract(card_rgb)

    extractor.extract = _counting_extract  # type: ignore[method-assign]

    inferencer = ZeroShotParallelInferencer(extractor=extractor, ref_cache_max_size=64)

    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Orange Rainbow Foil": _render_parallel_card(player_seed=1, parallel_style="Orange Rainbow Foil", scan_seed=11),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    peer_refs = {
        f"Player_{chr(66 + idx)}": {
            "Base": _render_parallel_card(player_seed=2 + idx, parallel_style="Base", scan_seed=20 + idx),
            "Orange Sandglitter": _render_parallel_card(
                player_seed=2 + idx, parallel_style="Orange Sandglitter", scan_seed=30 + idx
            ),
        }
        for idx in range(3)
    }
    candidates = ["Base", "Orange Rainbow Foil", "Black Sandglitter", "Orange Sandglitter"]

    # First infer: 1 query + 3 player refs + 6 peer refs = 10 extract() calls
    query_1 = _render_parallel_card(player_seed=1, parallel_style="Orange Sandglitter", scan_seed=101)
    ranked_1 = inferencer.infer(
        query_rgb=query_1,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    assert ranked_1[0].subset_name == "Orange Sandglitter"
    assert extract_calls == 10
    stats_1 = inferencer.ref_cache_stats
    assert stats_1["size"] == 9
    assert stats_1["hits"] == 0
    assert stats_1["misses"] == 9

    # Second infer with a different query and freshly copied ref arrays:
    # ONLY the new query should invoke extractor.extract() (+1 call = 11 total)!
    query_2 = _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=102)
    copied_player_refs = {k: v.copy() for k, v in player_a_refs.items()}
    copied_peer_refs = {pid: {k: v.copy() for k, v in m.items()} for pid, m in peer_refs.items()}

    ranked_2 = inferencer.infer(
        query_rgb=query_2,
        candidate_parallels=candidates,
        player_refs=copied_player_refs,
        peer_refs=copied_peer_refs,
    )
    assert ranked_2[0].subset_name == "Base"
    assert extract_calls == 11
    stats_2 = inferencer.ref_cache_stats
    assert stats_2["size"] == 9
    assert stats_2["hits"] == 9
    assert stats_2["misses"] == 9

    # Bounded LRU eviction check (max_size=3)
    extract_calls_bounded = 0
    ext_b = PatchEmbeddingExtractor(auto_discover_model=False)
    orig_b = ext_b.extract

    def _counting_b(card_rgb: np.ndarray):
        nonlocal extract_calls_bounded
        extract_calls_bounded += 1
        return orig_b(card_rgb)

    ext_b.extract = _counting_b  # type: ignore[method-assign]
    bounded_inf = ZeroShotParallelInferencer(extractor=ext_b, ref_cache_max_size=3)

    cards = [_render_parallel_card(player_seed=10 + i, parallel_style="Base", scan_seed=i) for i in range(5)]
    for c in cards[:3]:
        bounded_inf._extract_ref("Base", c)
    assert bounded_inf.ref_cache_stats["size"] == 3
    assert extract_calls_bounded == 3

    # Touch cards[0] so it becomes MRU; cards[1] becomes LRU
    bounded_inf._extract_ref("Base", cards[0])
    assert extract_calls_bounded == 3
    assert bounded_inf.ref_cache_stats["hits"] == 1

    # Inserting cards[3] evicts LRU (cards[1]), keeping size bounded at 3
    bounded_inf._extract_ref("Base", cards[3])
    assert bounded_inf.ref_cache_stats["size"] == 3
    assert extract_calls_bounded == 4

    # cards[0] is still cached (no new extract), while cards[1] was evicted (triggers extract)
    bounded_inf._extract_ref("Base", cards[0])
    assert extract_calls_bounded == 4
    bounded_inf._extract_ref("Base", cards[1])
    assert extract_calls_bounded == 5
    assert bounded_inf.ref_cache_stats["size"] == 3

    # clear_ref_cache resets entries and counters
    bounded_inf.clear_ref_cache()
    assert bounded_inf.ref_cache_stats == {"size": 0, "max_size": 3, "hits": 0, "misses": 0}


# ==============================================================================
# TESTS: SINGLE-AXIS PARALLELS (FINISH-ONLY & COLOR-ONLY) VS UNRECOGNIZED SUBSETS
# ==============================================================================
@pytest.mark.parametrize(
    ("raw", "exp_color", "exp_finish", "exp_base", "exp_color_matched", "exp_finish_matched"),
    [
        ("Filagree Foil", "base_white", "rainbow_foil", False, False, True),
        ("Filigree Foil", "base_white", "rainbow_foil", False, False, True),
        ("Filagree", "base_white", "rainbow_foil", False, False, True),
        ("Filagree Blue Foil", "blue", "rainbow_foil", False, True, True),
        ("Chrome Refractor", "base_white", "refractor", False, False, True),
        ("Chrome", "base_white", "refractor", False, False, True),
        ("Mini Black Border", "black", "paper_base", False, True, False),
        ("Silver Portrait", "silver", "paper_base", False, True, False),
        ("Autograph Relics", "base_white", "paper_base", False, False, False),
        ("Career 250", "base_white", "paper_base", False, False, False),
        ("Framed Mini Relics", "base_white", "paper_base", False, False, False),
    ],
)
def test_allen_and_ginter_taxonomy_decomposition(
    raw: str,
    exp_color: str,
    exp_finish: str,
    exp_base: bool,
    exp_color_matched: bool,
    exp_finish_matched: bool,
) -> None:
    match = decompose_parallel_name(raw)
    assert match.color == exp_color
    assert match.finish == exp_finish
    assert match.is_base is exp_base
    assert match.color_matched is exp_color_matched
    assert match.finish_matched is exp_finish_matched


def test_single_axis_finish_only_parallels_not_crushed_and_win() -> None:
    """
    Verifies finish-only parallels (`Filagree Foil`, `Chrome Refractor`) are NOT
    crushed by a 0.175 penalty:
      - `Filagree Foil` beats `Filagree Blue Foil` and `Base` on a non-blue Filagree Foil scan.
      - `Chrome Refractor` beats `Base` on a Chrome Refractor scan.
    """
    inferencer = ZeroShotParallelInferencer(auto_discover_model=False)

    # 1. Non-blue Filagree Foil scan (leave-one-out: Player A only has Base)
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
    }
    peer_refs_foil = {
        f"Peer_{idx}": {
            "Base": _render_parallel_card(player_seed=2 + idx, parallel_style="Base", scan_seed=20 + idx),
            "Filagree Foil": _render_parallel_card(
                player_seed=2 + idx, parallel_style="Filagree Foil", scan_seed=30 + idx
            ),
            "Filagree Blue Foil": _render_parallel_card(
                player_seed=2 + idx, parallel_style="Filagree Blue Foil", scan_seed=40 + idx
            ),
        }
        for idx in range(3)
    }
    query_filagree = _render_parallel_card(player_seed=1, parallel_style="Filagree Foil", scan_seed=701)

    ranked_foil = inferencer.infer(
        query_rgb=query_filagree,
        candidate_parallels=["Base", "Filagree Blue Foil", "Filagree Foil", "Framed Mini Relics"],
        player_refs=player_a_refs,
        peer_refs=peer_refs_foil,
        set_name="2024 Topps Allen & Ginter",
        card_number="1",
    )
    by_foil = {r.subset_name: r for r in ranked_foil}
    ff_res = by_foil["Filagree Foil"]
    fbf_res = by_foil["Filagree Blue Foil"]
    base_res = by_foil["Base"]
    fmr_res = by_foil["Framed Mini Relics"]

    assert ranked_foil[0].subset_name == "Filagree Foil"
    assert ff_res.finish_sim is not None and ff_res.finish_sim > 0.85
    # Must NOT be crushed to 0.175 * finish_sim or capped at 0.85 * finish_sim
    assert ff_res.factorized_score is not None
    assert ff_res.factorized_score > 0.85
    assert ff_res.factorized_score > 0.85 * ff_res.finish_sim + 0.05
    assert ff_res.factorized_score == pytest.approx(max(0.0, ff_res.finish_sim), abs=1e-5)
    assert ff_res.style_delta_sim is not None and fbf_res.style_delta_sim is not None
    assert ff_res.style_delta_sim > fbf_res.style_delta_sim
    assert ff_res.total_score > fbf_res.total_score + 0.15
    assert ff_res.total_score > base_res.total_score + 0.15
    assert fmr_res.factorized_score is None

    # 2. Chrome Refractor scan beats Base (both with peers and without direct ref)
    peer_refs_chrome = {
        f"Peer_{idx}": {
            "Base": _render_parallel_card(player_seed=2 + idx, parallel_style="Base", scan_seed=50 + idx),
            "Chrome Refractor": _render_parallel_card(
                player_seed=2 + idx, parallel_style="Chrome Refractor", scan_seed=60 + idx
            ),
        }
        for idx in range(3)
    }
    query_chrome = _render_parallel_card(player_seed=1, parallel_style="Chrome Refractor", scan_seed=702)
    ranked_chrome = inferencer.infer(
        query_rgb=query_chrome,
        candidate_parallels=["Base", "Chrome Refractor", "Autograph Relics"],
        player_refs=player_a_refs,
        peer_refs=peer_refs_chrome,
        set_name="2024 Topps Allen & Ginter",
        card_number="1",
    )
    by_chrome = {r.subset_name: r for r in ranked_chrome}
    cr_res = by_chrome["Chrome Refractor"]
    assert ranked_chrome[0].subset_name == "Chrome Refractor"
    assert cr_res.finish_sim is not None and cr_res.finish_sim > 0.85
    assert cr_res.factorized_score is not None and cr_res.factorized_score > 0.85
    assert cr_res.factorized_score > 0.85 * cr_res.finish_sim + 0.05
    assert cr_res.factorized_score == pytest.approx(max(0.0, cr_res.finish_sim), abs=1e-5)
    assert cr_res.total_score > by_chrome["Base"].total_score + 0.20


def test_single_axis_color_only_parallels_use_implied_paper_base_and_unrecognized_stay_none() -> None:
    """
    Verifies color-only parallels (`Mini Black Border`, `Silver Portrait`) score
    `finish_sim` against `paper_base` normally without a 0.175 penalty, while
    unrecognized non-base subsets (`Autograph Relics`, `Framed Mini Relics`, `Career 250`)
    still return `factorized_score = None` and lose decisively to `Base` on a Base scan.
    """
    inferencer = ZeroShotParallelInferencer(auto_discover_model=False)

    # Player A has Base + Black Sandglitter (provides `black` color proto even with zero Mini Black Border refs!)
    player_a_refs = {
        "Base": _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=10),
        "Black Sandglitter": _render_parallel_card(player_seed=1, parallel_style="Black Sandglitter", scan_seed=12),
    }
    peer_refs = {
        "Peer_B": {
            "Base": _render_parallel_card(player_seed=2, parallel_style="Base", scan_seed=20),
            "Silver Portrait": _render_parallel_card(player_seed=2, parallel_style="Silver Portrait", scan_seed=30),
            "Framed Mini Relics": _render_parallel_card(player_seed=2, parallel_style="Black Sandglitter", scan_seed=40),
        },
        "Peer_C": {
            "Base": _render_parallel_card(player_seed=3, parallel_style="Base", scan_seed=21),
            "Silver Portrait": _render_parallel_card(player_seed=3, parallel_style="Silver Portrait", scan_seed=31),
        },
    }
    candidates = [
        "Base",
        "Black Sandglitter",
        "Mini Black Border",
        "Silver Portrait",
        "Autograph Relics",
        "Framed Mini Relics",
        "Career 250",
    ]

    # 1. Mini Black Border scan (pure zero-shot compositional: black from Black Sandglitter + implied paper_base!)
    query_mbb = _render_parallel_card(player_seed=1, parallel_style="Mini Black Border", scan_seed=801)
    ranked_mbb = inferencer.infer(
        query_rgb=query_mbb,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    by_mbb = {r.subset_name: r for r in ranked_mbb}
    mbb_res = by_mbb["Mini Black Border"]
    assert ranked_mbb[0].subset_name == "Mini Black Border"
    assert mbb_res.color_sim is not None and mbb_res.color_sim > 0.85
    assert mbb_res.finish_sim is not None and mbb_res.finish_sim > 0.85
    assert mbb_res.factorized_score is not None and mbb_res.factorized_score > 0.85
    assert by_mbb["Black Sandglitter"].factorized_score is not None
    assert mbb_res.factorized_score > by_mbb["Black Sandglitter"].factorized_score + 0.15
    assert mbb_res.total_score > by_mbb["Black Sandglitter"].total_score
    assert mbb_res.total_score > by_mbb["Base"].total_score + 0.25

    # Also verify leave-one-out with peer Mini Black Border refs wins by a wide total_score margin
    peer_refs_with_mbb = {
        **peer_refs,
        "Peer_D": {
            "Base": _render_parallel_card(player_seed=4, parallel_style="Base", scan_seed=22),
            "Mini Black Border": _render_parallel_card(player_seed=4, parallel_style="Mini Black Border", scan_seed=32),
        },
    }
    ranked_mbb_peer = inferencer.infer(
        query_rgb=query_mbb,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs_with_mbb,
    )
    by_mbb_peer = {r.subset_name: r for r in ranked_mbb_peer}
    assert ranked_mbb_peer[0].subset_name == "Mini Black Border"
    assert by_mbb_peer["Mini Black Border"].total_score > by_mbb_peer["Black Sandglitter"].total_score + 0.12

    # 2. Silver Portrait scan (color=silver + implied finish=paper_base)
    query_sp = _render_parallel_card(player_seed=1, parallel_style="Silver Portrait", scan_seed=802)
    ranked_sp = inferencer.infer(
        query_rgb=query_sp,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    by_sp = {r.subset_name: r for r in ranked_sp}
    sp_res = by_sp["Silver Portrait"]
    assert ranked_sp[0].subset_name == "Silver Portrait"
    assert sp_res.color_sim is not None and sp_res.color_sim > 0.85
    assert sp_res.finish_sim is not None and sp_res.finish_sim > 0.85
    assert sp_res.factorized_score is not None and sp_res.factorized_score > 0.85
    assert sp_res.total_score > by_sp["Base"].total_score + 0.05

    # 3. Base scan: unrecognized non-base subsets return factorized_score=None and lose to Base
    query_base = _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=803)
    ranked_base = inferencer.infer(
        query_rgb=query_base,
        candidate_parallels=candidates,
        player_refs=player_a_refs,
        peer_refs=peer_refs,
    )
    by_base = {r.subset_name: r for r in ranked_base}
    assert ranked_base[0].subset_name == "Base"
    for unrec in ("Autograph Relics", "Framed Mini Relics", "Career 250"):
        u_res = by_base[unrec]
        assert u_res.color_sim is None
        assert u_res.finish_sim is None
        assert u_res.factorized_score is None
        assert by_base["Base"].total_score > u_res.total_score + 0.40
