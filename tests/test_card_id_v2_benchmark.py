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

from tools.benchmark_card_id_v2 import main, run_benchmark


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
