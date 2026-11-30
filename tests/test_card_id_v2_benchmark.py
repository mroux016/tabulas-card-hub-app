from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

import tools.benchmark_card_id_v2 as bench_mod
from tools.benchmark_card_id_v2 import _iter_front_card_files, main, run_benchmark


# ==============================================================================
# SYNTHETIC CARD & SCAN RENDERING HELPERS (OFFLINE, DETERMINISTIC)
# ==============================================================================
def _render_player_interior(player_seed: int, h: int = 280, w: int = 200) -> np.ndarray:
    """Renders a distinct synthetic player portrait interior `(h, w, 3)` RGB uint8."""
    rng = np.random.default_rng(10_000 + player_seed * 97)
    img = np.zeros((h, w, 3), dtype=np.uint8)

    bg_top = rng.integers(35, 225, size=3, dtype=np.int32)
    bg_bot = rng.integers(35, 225, size=3, dtype=np.int32)
    t_y = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    grad = np.clip(bg_top * (1.0 - t_y) + bg_bot * t_y, 0, 255).astype(np.uint8)
    img[:, :, :] = grad

    stripe_color = tuple(int(x) for x in rng.integers(25, 235, size=3))
    offset = int(rng.integers(-30, 30))
    cv2.line(img, (20, 60 + offset), (w - 20, 140 - offset), stripe_color, 8)
    cv2.line(img, (20, 170 - offset), (w - 20, 95 + offset), stripe_color, 5)

    jersey_color = tuple(int(x) for x in rng.integers(20, 240, size=3))
    cap_color = tuple(int(x) for x in rng.integers(20, 240, size=3))
    skin_color = (210, 168, 140)
    cx = w // 2 + int(rng.integers(-18, 19))
    cy = int(h * 0.46) + int(rng.integers(-12, 13))

    cv2.ellipse(img, (cx, cy + 52), (42, 58), 0, 0, 360, jersey_color, -1)
    accent = tuple(int(255 - x) for x in jersey_color)
    cv2.rectangle(img, (cx - 14, cy + 32), (cx + 14, cy + 68), accent, -1)
    cv2.circle(img, (cx, cy - 12), 20, skin_color, -1)
    cv2.ellipse(img, (cx, cy - 24), (21, 12), 0, 180, 360, cap_color, -1)

    bat_dx = int(rng.integers(-45, 46))
    cv2.line(img, (cx + 15, cy + 35), (cx + 15 + bat_dx, cy - 40), (165, 118, 68), 6)

    banner_color = tuple(int(x) for x in rng.integers(15, 220, size=3))
    cv2.rectangle(img, (30, h - 58), (w - 30, h - 36), banner_color, -1)
    return img


def _render_parallel_card(
    player_seed: int,
    parallel_style: str,
    scan_seed: int = 0,
    darken_factor: float = 1.0,
    noise_sigma: float = 0.0,
    h: int = 280,
    w: int = 200,
    border_frac: float = 0.14,
) -> np.ndarray:
    """
    Renders a synthetic card `(h, w, 3)` RGB uint8 with physically distinct
    parallel border styles and optional scanner darkening + sensor noise.
    """
    rng = np.random.default_rng(50_000 + player_seed * 131 + scan_seed * 7919)
    card = _render_player_interior(player_seed, h=h, w=w).astype(np.float32)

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
        sheen_r = 22.0 * np.sin(phase)
        sheen_g = 28.0 * np.sin(phase + 2.094)
        sheen_b = 34.0 * np.sin(phase + 4.188)
        spec_band = 18.0 * np.cos(2.0 * np.pi * (1.2 * xx - 0.9 * yy))
        border_canvas[:, :, 0] = base_rgb[0] + sheen_r + spec_band
        border_canvas[:, :, 1] = base_rgb[1] + sheen_g + 0.8 * spec_band
        border_canvas[:, :, 2] = base_rgb[2] + sheen_b + 0.5 * spec_band

    elif style_low == "black sandglitter":
        base_rgb = np.array([24.0, 24.0, 28.0], dtype=np.float32)
        border_canvas[:, :, :] = base_rgb
        grain = rng.normal(0.0, 10.0, size=(h, w, 1)).astype(np.float32)
        sparkle_mask = rng.random((h, w, 1)) < 0.16
        sparkle_amp = rng.uniform(55.0, 145.0, size=(h, w, 1)).astype(np.float32) * sparkle_mask
        dark_pit_mask = rng.random((h, w, 1)) < 0.08
        dark_pit = -rng.uniform(12.0, 22.0, size=(h, w, 1)).astype(np.float32) * dark_pit_mask
        border_canvas = border_canvas + grain + sparkle_amp + dark_pit

    elif style_low == "orange sandglitter":
        base_rgb = np.array([234.0, 118.0, 26.0], dtype=np.float32)
        border_canvas[:, :, :] = base_rgb
        grain = rng.normal(0.0, 10.0, size=(h, w, 1)).astype(np.float32)
        sparkle_mask = rng.random((h, w, 1)) < 0.16
        sparkle_amp = rng.uniform(45.0, 115.0, size=(h, w, 1)).astype(np.float32) * sparkle_mask
        dark_pit_mask = rng.random((h, w, 1)) < 0.12
        dark_pit = -rng.uniform(35.0, 75.0, size=(h, w, 1)).astype(np.float32) * dark_pit_mask
        border_canvas = border_canvas + grain + sparkle_amp + dark_pit

    else:
        raise ValueError(f"Unsupported synthetic style: {parallel_style}")

    card[border_mask] = border_canvas[border_mask]

    if darken_factor != 1.0:
        card = card * float(darken_factor)
    if noise_sigma > 0.0:
        card += rng.normal(0.0, float(noise_sigma), size=(h, w, 3)).astype(np.float32)

    return np.clip(np.round(card), 0, 255).astype(np.uint8)


def _save_img(path: Path, rgb: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.fromarray(rgb)
    if path.suffix.lower() == ".png":
        im.save(path, format="PNG")
    else:
        im.save(path, format="JPEG", quality=96)


def _snapshot_tree(root: Path) -> list[tuple[str, int, int]]:
    """Captures `(relative_posix_path, size_bytes, mtime_ns)` for every entry under `root`."""
    entries: list[tuple[str, int, int]] = []
    for p in sorted(root.rglob("*")):
        st = p.stat()
        entries.append((p.relative_to(root).as_posix(), st.st_size if p.is_file() else -1, st.st_mtime_ns))
    return entries


def _build_synthetic_benchmark_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """
    Creates synthetic `scans_dir` and `ref_dir` in `tmp_path` with:
      - Set 1 (`2026_Topps_Baseball`): Player A (#10) + Peers B..F (#11..#15) across
        Base, Orange Rainbow Foil, Black Sandglitter, Orange Sandglitter.
      - Set 2 (`2026_Bowman_Baseball`): Player G (#20) + Peers H..J (#21..#23) across
        Base, Orange Sandglitter (placed flat in `scans_dir` to exercise flat + subfolder loading).
      - Slightly darkened + noisy front scans (plus decoy `_B` back images and non-card files).
    """
    scans_dir = tmp_path / "scans"
    ref_dir = tmp_path / "refs"
    scans_dir.mkdir(parents=True, exist_ok=True)
    ref_dir.mkdir(parents=True, exist_ok=True)

    styles = [
        ("Base", "Base"),
        ("Orange Rainbow Foil", "Orange_Rainbow_Foil"),
        ("Black Sandglitter", "Black_Sandglitter"),
        ("Orange Sandglitter", "Orange_Sandglitter"),
    ]

    # Set 1 references in <Set_Folder>/ subdirectory
    topps_ref_sub = ref_dir / "2026_Topps_Baseball"
    topps_players = [
        (1, "10", "Player_A"),
        (2, "11", "Player_B"),
        (3, "12", "Player_C"),
        (4, "13", "Player_D"),
        (5, "14", "Player_E"),
        (6, "15", "Player_F"),
    ]
    cid_counter = 101
    for p_seed, cnum, pname in topps_players:
        for style_label, style_slug in styles:
            rgb = _render_parallel_card(player_seed=p_seed, parallel_style=style_label, scan_seed=cid_counter)
            fname = f"[2026_Topps_Baseball]_[{style_slug}]_[#{cnum}]_[{pname}]_[TCDB{cid_counter}]_F.jpg"
            _save_img(topps_ref_sub / fname, rgb)
            cid_counter += 1

    # Add a back reference image to ensure _B files are ignored
    _save_img(
        topps_ref_sub / "[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[TCDB999]_B.jpg",
        _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=999),
    )

    # Set 1 slightly darkened & noisy scans in <Set_Folder>/ subdirectory
    topps_scan_sub = scans_dir / "2026_Topps_Baseball"
    sku_counter = 1000001
    for style_label, style_slug in styles:
        scan_rgb = _render_parallel_card(
            player_seed=1,
            parallel_style=style_label,
            scan_seed=5000 + sku_counter,
            darken_factor=0.84,
            noise_sigma=1.8,
        )
        fname = f"[2026_Topps_Baseball]_[{style_slug}]_[#10]_[Player_A]_[{sku_counter}]_F.png"
        _save_img(topps_scan_sub / fname, scan_rgb)
        sku_counter += 1

    # Non-front and non-matching files in scans_dir must be ignored cleanly
    _save_img(
        topps_scan_sub / "[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[1000001]_B.png",
        _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=7777),
    )
    (topps_scan_sub / "notes.txt").write_text("ignore me", encoding="utf-8")

    # Set 2 references (2026 Bowman Baseball)
    bowman_ref_sub = ref_dir / "2026_Bowman_Baseball"
    bowman_styles = [
        ("Base", "Base"),
        ("Orange Sandglitter", "Orange_Sandglitter"),
    ]
    bowman_players = [
        (21, "20", "Player_G"),
        (22, "21", "Player_H"),
        (23, "22", "Player_I"),
        (24, "23", "Player_J"),
    ]
    for p_seed, cnum, pname in bowman_players:
        for style_label, style_slug in bowman_styles:
            rgb = _render_parallel_card(player_seed=p_seed, parallel_style=style_label, scan_seed=cid_counter)
            fname = f"[2026_Bowman_Baseball]_[{style_slug}]_[#{cnum}]_[{pname}]_[TCDB{cid_counter}]_F.jpg"
            _save_img(bowman_ref_sub / fname, rgb)
            cid_counter += 1

    # Set 2 scans placed FLAT in scans_dir root to verify mixed flat + subfolder discovery
    for style_label, style_slug in bowman_styles:
        scan_rgb = _render_parallel_card(
            player_seed=21,
            parallel_style=style_label,
            scan_seed=9000 + sku_counter,
            darken_factor=0.86,
            noise_sigma=1.5,
        )
        fname = f"[2026_Bowman_Baseball]_[{style_slug}]_[#20]_[Player_G]_[{sku_counter}]_F.png"
        _save_img(scans_dir / fname, scan_rgb)
        sku_counter += 1

    return scans_dir, ref_dir


# ==============================================================================
# TESTS
# ==============================================================================
def test_benchmark_end_to_end_cli_json_and_readonly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)
    out_json = tmp_path / "reports" / "card_id_v2_report.json"

    scans_before = _snapshot_tree(scans_dir)
    refs_before = _snapshot_tree(ref_dir)

    rc = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Topps Baseball",
            "--out-json",
            str(out_json),
        ]
    )
    assert rc == 0
    assert out_json.is_file()

    captured = capsys.readouterr()
    assert "Card ID v2 Offline Benchmark Summary" in captured.out
    assert "Zero-Shot Masked Parallel Top-1" in captured.out

    report = json.loads(out_json.read_text(encoding="utf-8"))
    required_keys = {
        "base_top1",
        "base_count",
        "base_correct",
        "exact_parallel_top1",
        "parallel_count",
        "exact_parallel_correct",
        "zeroshot_masked_parallel_top1",
        "zeroshot_masked_parallel_correct",
        "avg_ms_per_card",
        "worst_misses",
    }
    assert required_keys.issubset(set(report.keys()))

    assert report["base_count"] == 1
    assert report["base_correct"] == 1
    assert report["base_top1"] == 1.0

    assert report["parallel_count"] == 3
    assert report["exact_parallel_correct"] == 3
    assert report["exact_parallel_top1"] == 1.0

    assert report["zeroshot_masked_parallel_correct"] == 3
    assert report["zeroshot_masked_parallel_top1"] == 1.0

    assert report["avg_ms_per_card"] > 0.0
    assert report["worst_misses"] == []
    assert report["sets_evaluated"] == ["2026 Topps Baseball"]

    # Strictly read-only verification: zero mutations, zero new cache files, identical mtimes
    assert _snapshot_tree(scans_dir) == scans_before
    assert _snapshot_tree(ref_dir) == refs_before


def test_benchmark_set_filter_variants_and_max_cards_cap(tmp_path: Path) -> None:
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)

    # 1. Canonical set key match ("2026TOPPSBASEBALL")
    rep_canon = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026TOPPSBASEBALL",
        print_summary=False,
    )
    assert rep_canon["sets_evaluated"] == ["2026 Topps Baseball"]
    assert rep_canon["evaluated_cards"] == 4
    assert rep_canon["base_top1"] == 1.0
    assert rep_canon["exact_parallel_top1"] == 1.0
    assert rep_canon["zeroshot_masked_parallel_top1"] == 1.0

    # 2. Case-insensitive substring match for second set ("bowman")
    rep_bowman = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="bowman",
        print_summary=False,
    )
    assert rep_bowman["sets_evaluated"] == ["2026 Bowman Baseball"]
    assert rep_bowman["base_count"] == 1
    assert rep_bowman["parallel_count"] == 1
    assert rep_bowman["base_top1"] == 1.0
    assert rep_bowman["exact_parallel_top1"] == 1.0
    assert rep_bowman["zeroshot_masked_parallel_top1"] == 1.0

    # 3. Deterministic --max-cards cap across both sets (total 6 scans -> capped to 2)
    rep_cap_1 = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        max_cards=2,
        print_summary=False,
    )
    rep_cap_2 = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        max_cards=2,
        print_summary=False,
    )
    assert rep_cap_1["evaluated_cards"] == 2
    assert rep_cap_1["base_count"] == rep_cap_2["base_count"]
    assert rep_cap_1["parallel_count"] == rep_cap_2["parallel_count"]
    assert rep_cap_1["sets_evaluated"] == rep_cap_2["sets_evaluated"]


def test_benchmark_worst_misses_captures_mislabeled_scans_and_caps_at_10(tmp_path: Path) -> None:
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)

    # Add 6 deliberately mislabeled parallel scans (each generates 2 misses: exact + masked = 12 misses)
    # Image is physically Base paper border, but filename claims Orange_Sandglitter / Black_Sandglitter
    topps_scan_sub = scans_dir / "2026_Topps_Baseball"
    mislabeled_specs = [
        ("Orange_Sandglitter", 1, "10", "Player_A", "9000001"),
        ("Black_Sandglitter", 1, "10", "Player_A", "9000002"),
        ("Orange_Rainbow_Foil", 1, "10", "Player_A", "9000003"),
        ("Orange_Sandglitter", 2, "11", "Player_B", "9000004"),
        ("Black_Sandglitter", 3, "12", "Player_C", "9000005"),
        ("Orange_Rainbow_Foil", 4, "13", "Player_D", "9000006"),
    ]
    for idx, (fake_slug, p_seed, cnum, pname, sku) in enumerate(mislabeled_specs):
        wrong_img = _render_parallel_card(
            player_seed=p_seed,
            parallel_style="Base",
            scan_seed=8000 + idx,
            darken_factor=0.88,
            noise_sigma=1.2,
        )
        fname = f"[2026_Topps_Baseball]_[{fake_slug}]_[#{cnum}]_[{pname}]_[{sku}]_F.png"
        _save_img(topps_scan_sub / fname, wrong_img)

    scans_before = _snapshot_tree(scans_dir)
    refs_before = _snapshot_tree(ref_dir)

    report = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        print_summary=False,
    )

    assert report["total_misses"] >= 12
    misses = report["worst_misses"]
    assert len(misses) == 10  # Strictly capped at top 10

    # Verify descending margin_deficit sort order
    deficits = [float(m["margin_deficit"]) for m in misses]
    assert deficits == sorted(deficits, reverse=True)
    assert deficits[0] > 0.0

    required_miss_keys = {
        "scan_file",
        "set_name",
        "card_number",
        "player",
        "sku",
        "eval_mode",
        "true_subset",
        "predicted_subset",
        "predicted_score",
        "true_score",
        "margin_deficit",
        "predicted_breakdown",
        "true_breakdown",
    }
    required_breakdown_keys = {
        "parallel_score",
        "interior_sim",
        "factorized_score",
        "color_sim",
        "finish_sim",
        "active_weights",
        "taxonomy",
    }
    for miss in misses:
        assert required_miss_keys.issubset(set(miss.keys()))
        assert miss["predicted_subset"] == "Base"
        assert miss["eval_mode"] in {"exact_parallel", "zeroshot_masked_parallel"}
        assert miss["margin_deficit"] == pytest.approx(
            float(miss["predicted_score"]) - float(miss["true_score"]),
            abs=1e-5,
        )
        assert isinstance(miss["predicted_breakdown"], dict) and miss["predicted_breakdown"]
        assert isinstance(miss["true_breakdown"], dict) and miss["true_breakdown"]
        assert required_breakdown_keys.issubset(set(miss["predicted_breakdown"].keys()))
        assert required_breakdown_keys.issubset(set(miss["true_breakdown"].keys()))

    # Strictly read-only even when recording misses
    assert _snapshot_tree(scans_dir) == scans_before
    assert _snapshot_tree(ref_dir) == refs_before


def test_benchmark_direct_script_invocation(tmp_path: Path) -> None:
    """Confirms `tools/benchmark_card_id_v2.py` executes cleanly as a standalone script."""
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)
    out_json = tmp_path / "cli_out.json"
    script_path = Path(__file__).resolve().parents[1] / "tools" / "benchmark_card_id_v2.py"

    env = dict(os.environ)
    env["CARDS_BASE_DIR"] = str(tmp_path / "isolated_base")
    env["TABULAS_SET_LIBRARY_DIR"] = str(tmp_path / "isolated_lib")
    env["TABULAS_ARCHIVE_DIR"] = str(tmp_path / "isolated_archive")

    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Topps Baseball",
            "--out-json",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert out_json.is_file()
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["base_top1"] == 1.0
    assert payload["exact_parallel_top1"] == 1.0
    assert payload["zeroshot_masked_parallel_top1"] == 1.0
    # Ensure isolated_base was NEVER created by ensure_directories()
    assert not (tmp_path / "isolated_base").exists()


def test_benchmark_model_path_forwarding_and_missing_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `--model-path` is passed directly into `PatchEmbeddingExtractor(model_path=...)`
    and falls back cleanly to offline mode when omitted or pointing to a missing file.
    """
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)
    missing_model = tmp_path / "nonexistent_models" / "dinov2_vits14.onnx"
    out_json = tmp_path / "missing_model_report.json"

    observed_model_paths: list[Path | None] = []
    real_extractor_cls = bench_mod.PatchEmbeddingExtractor

    class _SpyExtractor(real_extractor_cls):
        def __init__(self, *args, **kwargs) -> None:
            observed_model_paths.append(kwargs.get("model_path"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(bench_mod, "PatchEmbeddingExtractor", _SpyExtractor)

    # 1. Explicit non-existent --model-path via CLI: forwarded directly & falls back cleanly
    rc = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Bowman Baseball",
            "--model-path",
            str(missing_model),
            "--out-json",
            str(out_json),
        ]
    )
    assert rc == 0
    assert observed_model_paths == [missing_model]
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["model_path"] == str(missing_model)
    assert report["backend_mode"] == "offline_fallback"
    assert report["provider"] == "offline_cpu"
    assert report["base_top1"] == 1.0
    assert report["exact_parallel_top1"] == 1.0
    assert report["zeroshot_masked_parallel_top1"] == 1.0

    # 2. Omitted --model-path: forwarded as None & runs cleanly offline
    observed_model_paths.clear()
    rep_omitted = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Bowman Baseball",
        print_summary=False,
    )
    assert observed_model_paths == [None]
    assert rep_omitted["backend_mode"] == "offline_fallback"
    assert rep_omitted["provider"] == "offline_cpu"
    assert rep_omitted["base_top1"] == 1.0


def test_benchmark_stratified_sampling_and_parallels_only(tmp_path: Path) -> None:
    """
    Verifies `--max-base`, `--max-parallels`, `--parallels-only`, and harmonious
    interaction with `--max-cards` when alphabetical ordering places all Base cards first.
    """
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)
    topps_scan_sub = scans_dir / "2026_Topps_Baseball"

    # Add 3 extra Base scans (total 4 Base scans) + 1 extra Parallel scan (total 4 Parallel scans)
    # In sorted order, all 4 `[Base]` files precede `[Black_Sandglitter]` / `[Orange_*]`.
    extra_base_players = [
        (2, "11", "Player_B", "2000011"),
        (3, "12", "Player_C", "2000012"),
        (4, "13", "Player_D", "2000013"),
    ]
    for idx, (p_seed, cnum, pname, sku) in enumerate(extra_base_players):
        rgb = _render_parallel_card(
            player_seed=p_seed,
            parallel_style="Base",
            scan_seed=6100 + idx,
            darken_factor=0.85,
            noise_sigma=1.5,
        )
        _save_img(
            topps_scan_sub / f"[2026_Topps_Baseball]_[Base]_[#{cnum}]_[{pname}]_[{sku}]_F.png",
            rgb,
        )

    extra_parallel_rgb = _render_parallel_card(
        player_seed=2,
        parallel_style="Orange Sandglitter",
        scan_seed=6200,
        darken_factor=0.85,
        noise_sigma=1.5,
    )
    _save_img(
        topps_scan_sub
        / "[2026_Topps_Baseball]_[Orange_Sandglitter]_[#11]_[Player_B]_[2000021]_F.png",
        extra_parallel_rgb,
    )

    # Baseline unstratified --max-cards 3 takes first 3 alphabetical (all Base)
    rep_legacy = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        max_cards=3,
        print_summary=False,
    )
    assert rep_legacy["evaluated_cards"] == 3
    assert rep_legacy["base_count"] == 3
    assert rep_legacy["parallel_count"] == 0

    # 1. Stratified CLI: --max-base 2 --max-parallels 2
    out_strat = tmp_path / "stratified.json"
    rc = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Topps Baseball",
            "--max-base",
            "2",
            "--max-parallels",
            "2",
            "--out-json",
            str(out_strat),
        ]
    )
    assert rc == 0
    rep_strat = json.loads(out_strat.read_text(encoding="utf-8"))
    assert rep_strat["evaluated_cards"] == 4
    assert rep_strat["base_count"] == 2
    assert rep_strat["parallel_count"] == 2
    assert rep_strat["max_base"] == 2
    assert rep_strat["max_parallels"] == 2
    assert rep_strat["parallels_only"] is False
    assert rep_strat["base_top1"] == 1.0
    assert rep_strat["exact_parallel_top1"] == 1.0
    assert rep_strat["zeroshot_masked_parallel_top1"] == 1.0

    # 2. --parallels-only CLI excludes all Base cards cleanly
    out_ponly = tmp_path / "parallels_only.json"
    rc_ponly = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Topps Baseball",
            "--parallels-only",
            "--out-json",
            str(out_ponly),
        ]
    )
    assert rc_ponly == 0
    rep_ponly = json.loads(out_ponly.read_text(encoding="utf-8"))
    assert rep_ponly["base_count"] == 0
    assert rep_ponly["parallel_count"] == 4
    assert rep_ponly["evaluated_cards"] == 4
    assert rep_ponly["parallels_only"] is True
    assert rep_ponly["exact_parallel_top1"] == 1.0
    assert rep_ponly["zeroshot_masked_parallel_top1"] == 1.0

    # 3. --parallels-only combined with --max-parallels
    rep_ponly_cap = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        parallels_only=True,
        max_parallels=2,
        print_summary=False,
    )
    assert rep_ponly_cap["base_count"] == 0
    assert rep_ponly_cap["parallel_count"] == 2
    assert rep_ponly_cap["evaluated_cards"] == 2

    # 4. --max-base 0 --max-parallels 3 selects only 3 parallels
    rep_zero_base = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        max_base=0,
        max_parallels=3,
        print_summary=False,
    )
    assert rep_zero_base["base_count"] == 0
    assert rep_zero_base["parallel_count"] == 3
    assert rep_zero_base["evaluated_cards"] == 3

    # 5. Harmonious interaction: --max-base 3 --max-parallels 3 --max-cards 4 -> 2 Base + 2 Parallel
    rep_harmony = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        max_base=3,
        max_parallels=3,
        max_cards=4,
        print_summary=False,
    )
    assert rep_harmony["evaluated_cards"] == 4
    assert rep_harmony["base_count"] == 2
    assert rep_harmony["parallel_count"] == 2

    # 6. --parallels-only combined with --max-cards 2 -> 0 Base + 2 Parallel
    rep_ponly_max_cards = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        parallels_only=True,
        max_cards=2,
        print_summary=False,
    )
    assert rep_ponly_max_cards["base_count"] == 0
    assert rep_ponly_max_cards["parallel_count"] == 2
    assert rep_ponly_max_cards["evaluated_cards"] == 2


def test_benchmark_png_jpg_jpeg_discovery_and_corner_sheet_skip(tmp_path: Path) -> None:
    """
    Verifies case-insensitive `.png`, `.jpg`, `.jpeg` discovery for both scans and
    references while skipping `_C.` corner sheets and `_B.` back images.
    """
    scans_dir = tmp_path / "mixed_scans"
    ref_dir = tmp_path / "mixed_refs"
    set_ref = ref_dir / "2026_Topps_Baseball"
    set_scan = scans_dir / "2026_Topps_Baseball"

    styles = [
        ("Base", "Base"),
        ("Orange Rainbow Foil", "Orange_Rainbow_Foil"),
        ("Black Sandglitter", "Black_Sandglitter"),
        ("Orange Sandglitter", "Orange_Sandglitter"),
    ]
    ref_exts = [".png", ".PNG", ".jpg", ".JPG", ".jpeg", ".JPEG"]
    players = [
        (1, "10", "Player_A"),
        (2, "11", "Player_B"),
        (3, "12", "Player_C"),
        (4, "13", "Player_D"),
    ]

    cid = 301
    for p_idx, (p_seed, cnum, pname) in enumerate(players):
        for s_idx, (style_label, style_slug) in enumerate(styles):
            ext = ref_exts[(p_idx * len(styles) + s_idx) % len(ref_exts)]
            rgb = _render_parallel_card(player_seed=p_seed, parallel_style=style_label, scan_seed=cid)
            _save_img(
                set_ref
                / f"[2026_Topps_Baseball]_[{style_slug}]_[#{cnum}]_[{pname}]_[TCDB{cid}]_F{ext}",
                rgb,
            )
            cid += 1

    # Add corner-sheet and back decoys in ref_dir across all extensions & cases
    decoy_rgb = _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=901)
    for ext in (".png", ".PNG", ".jpg", ".JPG", ".jpeg", ".JPEG"):
        _save_img(
            set_ref / f"[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[TCDB901]_C{ext}",
            decoy_rgb,
        )
        _save_img(
            set_ref / f"[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[TCDB902]_B{ext}",
            decoy_rgb,
        )
    _save_img(
        set_ref / "[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[TCDB903]_c.png",
        decoy_rgb,
    )

    # Create front scans across .png, .PNG, .jpg, .JPEG
    scan_specs = [
        ("Base", "Base", ".png", "3000001"),
        ("Orange Rainbow Foil", "Orange_Rainbow_Foil", ".PNG", "3000002"),
        ("Black Sandglitter", "Black_Sandglitter", ".jpg", "3000003"),
        ("Orange Sandglitter", "Orange_Sandglitter", ".JPEG", "3000004"),
    ]
    for idx, (style_label, style_slug, ext, sku) in enumerate(scan_specs):
        rgb = _render_parallel_card(
            player_seed=1,
            parallel_style=style_label,
            scan_seed=7100 + idx,
            darken_factor=0.86,
            noise_sigma=1.4,
        )
        _save_img(
            set_scan
            / f"[2026_Topps_Baseball]_[{style_slug}]_[#10]_[Player_A]_[{sku}]_F{ext}",
            rgb,
        )

    # Add corner-sheet and back decoys in scans_dir across all extensions & cases
    for ext in (".png", ".PNG", ".jpg", ".JPG", ".jpeg", ".JPEG"):
        _save_img(
            set_scan / f"[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[3000001]_C{ext}",
            decoy_rgb,
        )
        _save_img(
            set_scan / f"[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[3000001]_B{ext}",
            decoy_rgb,
        )
    _save_img(
        set_scan / "[2026_Topps_Baseball]_[Base]_[#10]_[Player_A]_[3000099]_c.png",
        decoy_rgb,
    )

    discovered_refs = _iter_front_card_files(ref_dir)
    discovered_scans = _iter_front_card_files(scans_dir)
    assert len(discovered_refs) == len(players) * len(styles)
    assert len(discovered_scans) == len(scan_specs)
    assert all(not r.path.stem.upper().endswith("_C") for r in discovered_refs)
    assert all(not s.path.stem.upper().endswith("_C") for s in discovered_scans)
    assert {s.path.suffix.lower() for s in discovered_scans} == {".png", ".jpg", ".jpeg"}
    assert {r.path.suffix.lower() for r in discovered_refs} == {".png", ".jpg", ".jpeg"}

    scans_before = _snapshot_tree(scans_dir)
    refs_before = _snapshot_tree(ref_dir)

    report = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        print_summary=False,
    )
    assert report["evaluated_cards"] == 4
    assert report["base_count"] == 1
    assert report["parallel_count"] == 3
    assert report["base_top1"] == 1.0
    assert report["exact_parallel_top1"] == 1.0
    assert report["zeroshot_masked_parallel_top1"] == 1.0
    assert _snapshot_tree(scans_dir) == scans_before
    assert _snapshot_tree(ref_dir) == refs_before


def test_benchmark_reuses_single_inferencer_instance_per_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Confirms `run_benchmark` instantiates a single `ZeroShotParallelInferencer` once
    per run and reuses that exact instance across all Base and Parallel cards.
    """
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)

    real_inferencer_cls = bench_mod.ZeroShotParallelInferencer
    created_ids: list[int] = []
    infer_instance_ids: list[int] = []

    class _TrackingInferencer(real_inferencer_cls):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            created_ids.append(id(self))

        def infer(self, *args, **kwargs):
            infer_instance_ids.append(id(self))
            return super().infer(*args, **kwargs)

    monkeypatch.setattr(bench_mod, "ZeroShotParallelInferencer", _TrackingInferencer)

    report = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Topps Baseball",
        print_summary=False,
    )
    assert report["base_count"] == 1
    assert report["parallel_count"] == 3
    # Exactly ONE inferencer instantiated for the entire run
    assert len(created_ids) == 1
    # 1 base call + 2 calls per parallel (exact + masked) = 7 calls on the SAME instance
    assert len(infer_instance_ids) == 1 + 2 * 3
    assert set(infer_instance_ids) == {created_ids[0]}

    # Also verify caller-supplied inferencer is reused directly with zero extra instantiations
    created_ids.clear()
    infer_instance_ids.clear()
    supplied = _TrackingInferencer()
    assert len(created_ids) == 1

    rep_supplied = run_benchmark(
        scans_dir=scans_dir,
        ref_dir=ref_dir,
        set_filter="2026 Bowman Baseball",
        inferencer=supplied,
        print_summary=False,
    )
    assert rep_supplied["evaluated_cards"] == 2
    assert len(created_ids) == 1
    assert len(infer_instance_ids) == 1 + 2 * 1
    assert set(infer_instance_ids) == {id(supplied)}


def test_benchmark_inner_crop_strips_scanner_margins_and_no_inner_crop_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies default inner-card cropping strips outer dark scanner/sleeve margins
    before CIELAB calibration and inference, while `--no-inner-crop` disables it.
    """
    scans_dir = tmp_path / "padded_scans"
    ref_dir = tmp_path / "tight_refs"
    set_ref = ref_dir / "2024_Topps_Allen_and_Ginter"
    set_scan = scans_dir / "2024_Topps_Allen_and_Ginter"

    styles = [
        ("Base", "Base"),
        ("Orange Rainbow Foil", "Orange_Rainbow_Foil"),
        ("Orange Sandglitter", "Orange_Sandglitter"),
    ]
    players = [
        (1, "10", "Player_A"),
        (2, "11", "Player_B"),
        (3, "12", "Player_C"),
        (4, "13", "Player_D"),
    ]

    cid = 501
    for p_seed, cnum, pname in players:
        for style_label, style_slug in styles:
            tight_rgb = _render_parallel_card(player_seed=p_seed, parallel_style=style_label, scan_seed=cid)
            _save_img(
                set_ref
                / f"[2024_Topps_Allen_and_Ginter]_[{style_slug}]_[#{cnum}]_[{pname}]_[TCDB{cid}]_F.jpg",
                tight_rgb,
            )
            cid += 1

    # Save full-frame scans surrounded by a thick dark scanner-mat margin (48px top/bot, 40px left/right)
    for idx, (style_label, style_slug) in enumerate(styles):
        inner_card = _render_parallel_card(
            player_seed=1,
            parallel_style=style_label,
            scan_seed=9100 + idx,
            darken_factor=0.86,
            noise_sigma=1.5,
        )
        ch, cw = inner_card.shape[:2]
        pad_y, pad_x = 48, 40
        full_frame = np.full((ch + 2 * pad_y, cw + 2 * pad_x, 3), 12, dtype=np.uint8)
        full_frame[pad_y : pad_y + ch, pad_x : pad_x + cw] = inner_card
        _save_img(
            set_scan
            / f"[2024_Topps_Allen_and_Ginter]_[{style_slug}]_[#10]_[Player_A]_[800000{idx + 1}]_F.png",
            full_frame,
        )

    detect_calls: list[tuple[int, int]] = []
    crop_calls: list[tuple[int, int]] = []
    real_detect = bench_mod.detect_physical_card_box
    real_crop = bench_mod._crop_inner_card_for_id

    def _spy_detect(pil_img, *args, **kwargs):
        detect_calls.append((int(pil_img.height), int(pil_img.width)))
        return real_detect(pil_img, *args, **kwargs)

    def _spy_crop(img, *args, **kwargs):
        crop_calls.append((int(img.shape[0]), int(img.shape[1])))
        return real_crop(img, *args, **kwargs)

    monkeypatch.setattr(bench_mod, "detect_physical_card_box", _spy_detect)
    monkeypatch.setattr(bench_mod, "_crop_inner_card_for_id", _spy_crop)

    # 1. Default inner_crop=True strips dark margins and recovers 100% Top-1
    out_cropped = tmp_path / "cropped_report.json"
    rc_cropped = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--out-json",
            str(out_cropped),
        ]
    )
    assert rc_cropped == 0
    rep_cropped = json.loads(out_cropped.read_text(encoding="utf-8"))
    assert rep_cropped["inner_crop"] is True
    assert len(detect_calls) == 3
    assert rep_cropped["base_top1"] == 1.0
    assert rep_cropped["exact_parallel_top1"] == 1.0
    assert rep_cropped["zeroshot_masked_parallel_top1"] == 1.0

    # 2. --no-inner-crop disables both detect_physical_card_box and _crop_inner_card_for_id
    detect_calls.clear()
    crop_calls.clear()
    out_nocrop = tmp_path / "nocrop_report.json"
    rc_nocrop = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--no-inner-crop",
            "--out-json",
            str(out_nocrop),
        ]
    )
    assert rc_nocrop == 0
    rep_nocrop = json.loads(out_nocrop.read_text(encoding="utf-8"))
    assert rep_nocrop["inner_crop"] is False
    assert len(detect_calls) == 0
    assert len(crop_calls) == 0


def test_benchmark_inner_crop_strips_light_ricoh_margins_via_detect_physical_card_box(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `_load_scan_rgb_canonical` strips light/gray Ricoh scanner & sleeve
    margins using `detect_physical_card_box` first (which `_crop_inner_card_for_id`
    alone skips on bright perimeters), falls back to `_crop_inner_card_for_id` when
    `detect_physical_card_box` returns a full-frame box, and bypasses cropping with
    `--no-inner-crop`.
    """
    scans_dir = tmp_path / "ricoh_light_scans"
    ref_dir = tmp_path / "ricoh_tight_refs"
    set_ref = ref_dir / "2024_Topps_Allen_and_Ginter"
    set_scan = scans_dir / "2024_Topps_Allen_and_Ginter"

    styles = [
        ("Base", "Base"),
        ("Orange Rainbow Foil", "Orange_Rainbow_Foil"),
        ("Orange Sandglitter", "Orange_Sandglitter"),
    ]
    players = [
        (1, "10", "Player_A"),
        (2, "11", "Player_B"),
        (3, "12", "Player_C"),
        (4, "13", "Player_D"),
    ]

    cid = 601
    for p_seed, cnum, pname in players:
        for style_label, style_slug in styles:
            tight_rgb = _render_parallel_card(player_seed=p_seed, parallel_style=style_label, scan_seed=cid)
            _save_img(
                set_ref
                / f"[2024_Topps_Allen_and_Ginter]_[{style_slug}]_[#{cnum}]_[{pname}]_[TCDB{cid}]_F.jpg",
                tight_rgb,
            )
            cid += 1

    # Save scans surrounded by a light/gray Ricoh scanner & sleeve margin (RGB 172, 178, 188;
    # bright enough that _crop_inner_card_for_id alone skips it, requiring detect_physical_card_box)
    # with a realistic 2px card-edge drop shadow.
    for idx, (style_label, style_slug) in enumerate(styles):
        inner_card = _render_parallel_card(
            player_seed=1,
            parallel_style=style_label,
            scan_seed=9200 + idx,
            darken_factor=0.92,
            noise_sigma=1.4,
        )
        ch, cw = inner_card.shape[:2]
        pad_y, pad_x = 44, 36
        light_frame = np.empty((ch + 2 * pad_y, cw + 2 * pad_x, 3), dtype=np.uint8)
        light_frame[:, :, 0] = 172
        light_frame[:, :, 1] = 178
        light_frame[:, :, 2] = 188
        light_frame[pad_y - 2 : pad_y + ch + 2, pad_x - 2 : pad_x + cw + 2] = (118, 122, 128)
        light_frame[pad_y : pad_y + ch, pad_x : pad_x + cw] = inner_card
        _save_img(
            set_scan
            / f"[2024_Topps_Allen_and_Ginter]_[{style_slug}]_[#10]_[Player_A]_[810000{idx + 1}]_F.png",
            light_frame,
        )

    detect_boxes: list[tuple[int, int, int, int]] = []
    real_detect = bench_mod.detect_physical_card_box

    def _spy_detect(pil_img, *args, **kwargs):
        box = real_detect(pil_img, *args, **kwargs)
        detect_boxes.append(tuple(int(v) for v in box))
        return box

    monkeypatch.setattr(bench_mod, "detect_physical_card_box", _spy_detect)

    # 1. Default inner_crop=True strips light Ricoh margins via detect_physical_card_box -> 100% Top-1
    out_cropped = tmp_path / "ricoh_cropped.json"
    rc_cropped = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--out-json",
            str(out_cropped),
        ]
    )
    assert rc_cropped == 0
    rep_cropped = json.loads(out_cropped.read_text(encoding="utf-8"))
    assert rep_cropped["inner_crop"] is True
    assert len(detect_boxes) == 3
    # Confirm detect_physical_card_box actually tightened the light-margin scans
    assert any(x1 > 5 or y1 > 5 for x1, y1, _x2, _y2 in detect_boxes)
    assert rep_cropped["base_top1"] == 1.0
    assert rep_cropped["exact_parallel_top1"] == 1.0
    assert rep_cropped["zeroshot_masked_parallel_top1"] == 1.0

    # 2. --no-inner-crop skips detect_physical_card_box completely
    detect_boxes.clear()
    out_nocrop = tmp_path / "ricoh_nocrop.json"
    rc_nocrop = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--no-inner-crop",
            "--out-json",
            str(out_nocrop),
        ]
    )
    assert rc_nocrop == 0
    rep_nocrop = json.loads(out_nocrop.read_text(encoding="utf-8"))
    assert rep_nocrop["inner_crop"] is False
    assert len(detect_boxes) == 0

    # 3. Fallback check: if detect_physical_card_box returns full frame, falls back to _crop_inner_card_for_id
    fallback_calls: list[tuple[int, int]] = []
    real_crop = bench_mod._crop_inner_card_for_id

    def _full_frame_detect(pil_img, *args, **kwargs):
        return (0, 0, pil_img.width, pil_img.height)

    def _spy_fallback_crop(img, *args, **kwargs):
        fallback_calls.append((int(img.shape[0]), int(img.shape[1])))
        return real_crop(img, *args, **kwargs)

    monkeypatch.setattr(bench_mod, "detect_physical_card_box", _full_frame_detect)
    monkeypatch.setattr(bench_mod, "_crop_inner_card_for_id", _spy_fallback_crop)

    sample_scan = next(set_scan.glob("*_F.png"))
    res_fb = bench_mod._load_scan_rgb_canonical(sample_scan, {}, inner_crop=True)
    assert res_fb.shape == (784, 560, 3)
    assert len(fallback_calls) == 1


def test_benchmark_include_and_exclude_subsets_cli(tmp_path: Path) -> None:
    """
    Verifies `--exclude-subsets` cleanly removes front-identical size/back subsets
    (`Mini`, `Mini A&G Back`) and standalone inserts (`Career 250`) from both
    evaluated scans and candidate pools without colliding with `Mini Black Border`,
    and `--include-subsets` restricts evaluated scans as expected.
    """
    scans_dir, ref_dir = _build_synthetic_benchmark_fixture(tmp_path)
    topps_ref_sub = ref_dir / "2026_Topps_Baseball"
    topps_scan_sub = scans_dir / "2026_Topps_Baseball"

    # Add front-identical size/back subsets ("Mini", "Mini_A&G_Back") and insert ("Career_250")
    # plus a genuine visual Mini parallel ("Mini_Black_Border" using Black Sandglitter border)
    base_ref_img = _render_parallel_card(player_seed=1, parallel_style="Base", scan_seed=101)
    for decoy_slug in ("Mini", "Mini_A&G_Back", "Career_250"):
        _save_img(
            topps_ref_sub
            / f"[2026_Topps_Baseball]_[{decoy_slug}]_[#10]_[Player_A]_[TCDB950_{decoy_slug}]_F.jpg",
            base_ref_img,
        )
        _save_img(
            topps_scan_sub
            / f"[2026_Topps_Baseball]_[{decoy_slug}]_[#10]_[Player_A]_[770_{decoy_slug}]_F.png",
            base_ref_img,
        )

    # Also add Mini_Black_Border references + scan to ensure excluding "Mini" does NOT exclude "Mini Black Border"
    for idx, (p_seed, cnum, pname) in enumerate([(1, "10", "Player_A"), (2, "11", "Player_B")]):
        mbb_ref = _render_parallel_card(player_seed=p_seed, parallel_style="Black Sandglitter", scan_seed=960 + idx)
        _save_img(
            topps_ref_sub
            / f"[2026_Topps_Baseball]_[Mini_Black_Border]_[#{cnum}]_[{pname}]_[TCDB96{idx}]_F.jpg",
            mbb_ref,
        )
    mbb_scan = _render_parallel_card(
        player_seed=1,
        parallel_style="Black Sandglitter",
        scan_seed=970,
        darken_factor=0.86,
        noise_sigma=1.4,
    )
    _save_img(
        topps_scan_sub / "[2026_Topps_Baseball]_[Mini_Black_Border]_[#10]_[Player_A]_[770999]_F.png",
        mbb_scan,
    )

    # 1. --exclude-subsets via CLI removes Mini, Mini A&G Back, Career 250 while keeping Mini Black Border
    out_excl = tmp_path / "excluded.json"
    rc_excl = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Topps Baseball",
            "--exclude-subsets",
            "Mini, Mini A&G Back, Career 250",
            "--out-json",
            str(out_excl),
        ]
    )
    assert rc_excl == 0
    rep_excl = json.loads(out_excl.read_text(encoding="utf-8"))
    assert rep_excl["exclude_subsets"] == ["Mini", "Mini A&G Back", "Career 250"]
    assert rep_excl["include_subsets"] == []
    # 1 Base + 4 Parallels (Orange Rainbow Foil, Black Sandglitter, Orange Sandglitter, Mini Black Border) = 5
    assert rep_excl["base_count"] == 1
    assert rep_excl["parallel_count"] == 4
    assert rep_excl["evaluated_cards"] == 5
    assert rep_excl["base_top1"] == 1.0

    # 2. --include-subsets via CLI evaluates ONLY the requested subsets
    out_incl = tmp_path / "included.json"
    rc_incl = main(
        [
            "--scans-dir",
            str(scans_dir),
            "--ref-dir",
            str(ref_dir),
            "--set-filter",
            "2026 Topps Baseball",
            "--include-subsets",
            "Base, Orange Sandglitter",
            "--exclude-subsets",
            "Mini, Mini A&G Back, Career 250",
            "--out-json",
            str(out_incl),
        ]
    )
    assert rc_incl == 0
    rep_incl = json.loads(out_incl.read_text(encoding="utf-8"))
    assert rep_incl["include_subsets"] == ["Base", "Orange Sandglitter"]
    assert rep_incl["base_count"] == 1
    assert rep_incl["parallel_count"] == 1
    assert rep_incl["evaluated_cards"] == 2
    assert rep_incl["base_top1"] == 1.0
    assert rep_incl["exact_parallel_top1"] == 1.0
    assert rep_incl["zeroshot_masked_parallel_top1"] == 1.0
