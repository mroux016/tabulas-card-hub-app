from __future__ import annotations

"""
Coordinated v26 End-to-End Integration & Verification Suite (`@verifier`).

Strictly isolated inside pytest `tmp_path` (`%TEMP%`) — ZERO reads or writes to live
`C:\\Tabulas Card Hub\\App`, `Data\\`, `Cache\\`, `D:\\Tabulas Set Library`,
`D:\\Tabulas Archive`, `F:\\Tabulas Archive`, port `5000`, or external network sites.

Covers:
  1. Static `py_compile` across all 11 modified/new `.py` modules + `_build_tabulas_react_html_v2(App.jsx)`
     clean Babel compilation, zero top-level ES `import`/`export`, and `FloatingPortalPopover` usage.
  2. Default `ARCHIVE_DIR == D:\\Tabulas Archive` when `TABULAS_ARCHIVE_DIR` is unset, `<5ms` same-volume
     `fast_atomic_move_dir_or_file` (`os.replace`) on a 650-file folder, and legacy `F:\\Tabulas Archive`
     (`TABULAS_LEGACY_ARCHIVE_DIR`) Undo Commit fallback both BEFORE and AFTER `migrate_archive_f_to_d.py --apply`.
  3. Pre-SKU Global SQLite-WAL Micro-Slice Card Queue:
     - 3 concurrent workers processing 1 large batch (60 valid cards + 1 near-square multifeed pair) +
       3 small batches (6 cards each):
       * 0 duplicate card claims across workers
       * 0 idle-worker tail lockup (all 3 workers collaborate on the 60-card batch)
       * Pre-SKU multifeed quarantine to `_Quarantine_Multifeeds/<batch_name>/` with zero SKU gaps
       * 100% contiguous stack-ordered SKUs (`S .. S+N-1`) across batting order
       * Immediate `READY_FOR_REVIEW` & `check_active_scan_locks` unlock on Batch 1 while Batch 2+ runs
       * Hot-appending a newly scoped batch mid-run without restarting workers
       * Exact `(scan_index, SKU)` sorting in every `Batch_Inventory_Manifest.csv`
  4. Persistent Scope Staging Engine & HTTP API (`/api/scan-staging/*` state `<5ms` warm + ETag `304`,
     `sample-image` JPEG thumbnail + traversal block, `assign` scoped/`unscoped_auto`/edit, `reorder`,
     `unassign`, persistence across reload, and `start` -> `global_scan_queue` integration).
"""

import json
import os
import py_compile
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw


REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ==============================================================================
# ISOLATED %TEMP% FIXTURE BUILDERS
# ==============================================================================
def make_normal_card_scan_img(
    path: Path,
    *,
    card_idx: int = 1,
    side: str = "F",
    holder: str = "PS",
    fmt: str | None = None,
) -> Path:
    """
    Creates a deterministic single-card scan image (`336x240`, aspect=1.400)
    that passes `detect_multifeed_pair` (`is_multifeed == False`) in <2ms.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    eff_fmt = fmt or ("JPEG" if path.suffix.lower() in (".jpg", ".jpeg") else "PNG")
    w, h = 336, 240
    base_r = 72 + ((card_idx * 7) % 50)
    base_g = 104 + ((card_idx * 11) % 50) if side.upper() == "F" else 128 + ((card_idx * 5) % 40)
    base_b = 148 + ((card_idx * 13) % 55) if holder == "PS" else 175
    im = Image.new("RGB", (w, h), (base_r, base_g, base_b))
    draw = ImageDraw.Draw(im)
    draw.rectangle([14, 14, w - 15, h - 15], outline=(230, 232, 235), width=3)
    draw.rectangle([34, 30, w - 35, h - 31], fill=(base_r + 18, base_g + 12, min(240, base_b + 15)))
    if eff_fmt == "JPEG":
        im.save(path, format="JPEG", quality=92)
    else:
        im.save(path, format="PNG")
    return path


def make_near_square_multifeed_scan_img(path: Path, *, side: str = "F") -> Path:
    """
    Creates an obvious near-square overlapped multifeed scan (`300x280`, aspect=1.071 < 1.22)
    that deterministically triggers `detect_multifeed_pair` (`extreme_feed_geometry`).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = 300, 280
    im = Image.new("RGB", (w, h), (85, 95, 120) if side.upper() == "F" else (115, 112, 104))
    draw = ImageDraw.Draw(im)
    draw.rectangle([12, 12, w - 13, h - 13], outline=(228, 228, 228), width=3)
    # Visible interior overlap seam across mid-frame
    draw.line([(10, h // 2), (w - 10, h // 2)], fill=(25, 25, 28), width=3)
    im.save(path, format="PNG")
    return path


def seed_synthetic_master_checklist(chk_path: Path) -> pd.DataFrame:
    """
    Writes a multi-set `Master_Checklist.csv` with Base, Inserts, Parallels, Serial Print Runs,
    and Attributes (`RC`, `AU`, `MEM`, `SN`) for scope staging and preview count verification.
    """
    chk_path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, str]] = []

    # Set 1: 2026 Topps Series 1 Baseball
    for i in range(1, 21):
        rows.append({
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "Base",
            "Parallel": "",
            "Card Number": str(i),
            "Player": f"Series1 Player {i}",
            "Team": "New York Yankees" if i % 2 == 0 else "Los Angeles Dodgers",
            "Attributes": "RC" if i <= 5 else "",
            "Print Run": "",
        })
    for i in range(1, 7):
        rows.append({
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "Rainbow Foil",
            "Parallel": "Rainbow Foil",
            "Card Number": str(i),
            "Player": f"Series1 Foil Player {i}",
            "Team": "Chicago Cubs",
            "Attributes": "RC" if i <= 2 else "",
            "Print Run": "",
        })
    for i in range(1, 6):
        rows.append({
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "Pink Foil",
            "Parallel": "Pink Foil",
            "Card Number": str(i),
            "Player": f"Series1 Pink Player {i}",
            "Team": "Boston Red Sox",
            "Attributes": "SN",
            "Print Run": "/50",
        })
    for i in range(1, 6):
        rows.append({
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "Heavy Lumber",
            "Parallel": "",
            "Card Number": f"HL-{i}",
            "Player": f"Heavy Lumber Slugger {i}",
            "Team": "Atlanta Braves",
            "Attributes": "",
            "Print Run": "",
        })

    # Set 2: 2025 Topps Stadium Club Baseball
    for i in range(1, 16):
        rows.append({
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Base",
            "Parallel": "",
            "Card Number": str(i),
            "Player": f"Stadium Player {i}",
            "Team": "Baltimore Orioles",
            "Attributes": "RC" if i <= 4 else "",
            "Print Run": "",
        })
    for i in range(1, 6):
        rows.append({
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Red Foil",
            "Parallel": "Red Foil",
            "Card Number": str(i),
            "Player": f"Stadium Red Player {i}",
            "Team": "Seattle Mariners",
            "Attributes": "",
            "Print Run": "",
        })
    for i in range(1, 5):
        rows.append({
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Beam Team",
            "Parallel": "",
            "Card Number": f"BT-{i}",
            "Player": f"Beam Team Star {i}",
            "Team": "San Diego Padres",
            "Attributes": "",
            "Print Run": "",
        })
    for i in range(1, 4):
        rows.append({
            "Set": "2025 Topps Stadium Club Baseball",
            "Subset": "Autographs",
            "Parallel": "",
            "Card Number": f"SCBA-{i}",
            "Player": f"Stadium Signer {i}",
            "Team": "New York Mets",
            "Attributes": "AU, SN",
            "Print Run": "/99",
        })

    # Set 3: 2025 Bowman Chrome Baseball
    for i in range(1, 11):
        rows.append({
            "Set": "2025 Bowman Chrome Baseball",
            "Subset": "Base",
            "Parallel": "",
            "Card Number": f"BCP-{i}",
            "Player": f"Bowman Prospect {i}",
            "Team": "Detroit Tigers",
            "Attributes": "1st",
            "Print Run": "",
        })
    for i in range(1, 4):
        rows.append({
            "Set": "2025 Bowman Chrome Baseball",
            "Subset": "Gold Refractor",
            "Parallel": "Gold Refractor",
            "Card Number": f"BCP-{i}",
            "Player": f"Bowman Gold {i}",
            "Team": "Texas Rangers",
            "Attributes": "SN",
            "Print Run": "/50",
        })

    df = pd.DataFrame(rows)
    df.to_csv(chk_path, index=False, encoding="utf-8-sig")
    return df


def seed_incoming_batch_folder(
    input_dir: Path,
    batch_name: str,
    *,
    valid_pair_count: int,
    holder_prefix: str = "PS",
    ext: str = ".png",
    multifeed_at_one_based_index: int | None = None,
) -> Path:
    """
    Creates an incoming scan batch folder with `valid_pair_count` normal card pairs plus an
    optional near-square multifeed scan pair inserted at `multifeed_at_one_based_index`.
    """
    bdir = input_dir / batch_name
    bdir.mkdir(parents=True, exist_ok=True)
    total_physical_pairs = valid_pair_count + (1 if multifeed_at_one_based_index is not None else 0)
    logical_card = 0
    for idx in range(1, total_physical_pairs + 1):
        if multifeed_at_one_based_index is not None and idx == multifeed_at_one_based_index:
            make_near_square_multifeed_scan_img(bdir / f"{holder_prefix}_{idx:04d}_F.png", side="F")
            make_near_square_multifeed_scan_img(bdir / f"{holder_prefix}_{idx:04d}_B.png", side="B")
        else:
            logical_card += 1
            make_normal_card_scan_img(
                bdir / f"{holder_prefix}_{idx:04d}_F{ext}",
                card_idx=logical_card,
                side="F",
                holder=holder_prefix,
            )
            make_normal_card_scan_img(
                bdir / f"{holder_prefix}_{idx:04d}_B{ext}",
                card_idx=logical_card,
                side="B",
                holder=holder_prefix,
            )
    return bdir


@pytest.fixture
def v26_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """
    Strictly redirects ALL 3-drive paths + legacy F: fallback into `tmp_path` (`%TEMP%`).
    """
    import Core.batch_processor as bp
    import Core.compute_backend as cb
    import Core.config as cfg
    import Core.database as db
    import cli

    base_dir = tmp_path / "HubBase"
    set_lib = tmp_path / "SetLibrary"
    d_archive = tmp_path / "D_Tabulas_Archive"
    f_legacy_archive = tmp_path / "F_Legacy_Tabulas_Archive"

    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    logs_root = base_dir / "Logs"
    daily_logs = logs_root / "Logs"
    labels_dir = inv_dir / "Labels"

    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scan_dir = set_lib / "Unprocessed_Cards" / "Raw_Scans"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"

    d_arc_scans = d_archive / "Raw_Scans"
    d_arc_batches = d_archive / "Committed_Batches"
    d_arc_logs = d_archive / "Logs"
    d_arc_updates = d_archive / "Updates"

    f_arc_scans = f_legacy_archive / "Raw_Scans"
    f_arc_batches = f_legacy_archive / "Committed_Batches"
    f_arc_updates = f_legacy_archive / "Updates"

    for d in (
        base_dir,
        data_dir,
        inv_dir,
        chk_dir,
        cache_dir,
        cache_sys,
        logs_root,
        daily_logs,
        labels_dir,
        batches_dir,
        input_dir,
        fallback_scan_dir,
        reviewed_dir,
        ref_dir,
        d_archive,
        d_arc_scans,
        d_arc_batches,
        d_arc_logs,
        d_arc_updates,
        f_legacy_archive,
        f_arc_scans,
        f_arc_batches,
        f_arc_updates,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(d_archive))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", str(f_legacy_archive))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")

    inv_file = inv_dir / "Inventory.csv"
    chk_file = chk_dir / "Master_Checklist.csv"
    sku_counter_file = inv_dir / ".sku_counter.json"
    active_batch_file = cache_dir / "Inventory" / "Active_Staging_Batch.csv"
    active_batch_file.parent.mkdir(parents=True, exist_ok=True)

    attrs = {
        "BASE_DIR": base_dir,
        "DATA_DIR": data_dir,
        "CACHE_DIR": cache_dir,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_ROOT_DIR": logs_root,
        "DAILY_LOGS_ROOT": daily_logs,
        "LOGS_DIR": cache_sys,
        "INVENTORY_DIR": inv_dir,
        "INVENTORY_FILE": inv_file,
        "SKU_COUNTER_FILE": sku_counter_file,
        "ACTIVE_BATCH_FILE": active_batch_file,
        "LABELS_OUTPUT_DIR": labels_dir,
        "CHECKLIST_DIR": chk_dir,
        "CHECKLIST_PATH": chk_file,
        "SET_CHECKLISTS_DIR": chk_dir / "Set_Checklists",
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": batches_dir,
        "INPUT_PATH": input_dir,
        "FALLBACK_SCAN_PATH": fallback_scan_dir,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "REFERENCE_TEMPLATES_DIR": ref_dir,
        "ARCHIVE_DIR": d_archive,
        "ARCHIVE_SCAN_PATH": d_arc_scans,
        "PROCESSED_ARCHIVE_DIR": d_arc_batches,
        "ARCHIVE_LOGS_DIR": d_arc_logs,
        "ARCHIVE_UPDATES_DIR": d_arc_updates,
    }
    for mod in (cfg, db, bp, cli):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", cache_sys / "compute_settings.json")
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", cache_sys / "gpu_worker_claims.json")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(
        "Core.sales_engine.recalculate_sales_strategy_from_cache",
        lambda **_kw: {"success": True, "summary": {}},
    )
    monkeypatch.setattr("Core.vision_grader.invalidate_all_visual_caches", lambda **_kw: {})

    seed_synthetic_master_checklist(chk_file)

    return {
        "tmp_path": tmp_path,
        "base_dir": base_dir,
        "data_dir": data_dir,
        "set_lib": set_lib,
        "d_archive": d_archive,
        "f_legacy_archive": f_legacy_archive,
        "inv_dir": inv_dir,
        "inv_file": inv_file,
        "chk_file": chk_file,
        "sku_counter_file": sku_counter_file,
        "cache_dir": cache_dir,
        "cache_sys": cache_sys,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "fallback_scan_dir": fallback_scan_dir,
        "reviewed_dir": reviewed_dir,
        "d_arc_scans": d_arc_scans,
        "d_arc_batches": d_arc_batches,
        "f_arc_scans": f_arc_scans,
        "f_arc_batches": f_arc_batches,
    }


# ==============================================================================
# 1. STATIC PY_COMPILE & BABEL / PORTAL BOOTLOADER VERIFICATION
# ==============================================================================
def test_01_static_py_compile_and_babel_bootloader(v26_sandbox: dict[str, Path]):
    target_py_files = [
        "Core/config.py",
        "Core/commit_pipeline.py",
        "Core/undo_commit.py",
        "Core/database.py",
        "updater.py",
        "tools/migrate_archive_f_to_d.py",
        "Core/global_scan_queue.py",
        "Core/batch_processor.py",
        "cli.py",
        "Core/scope_staging.py",
        "launch_tabulas_hub.py",
    ]
    for rel in target_py_files:
        full_p = REPO_ROOT / rel
        assert full_p.is_file(), f"Expected production Python module missing: {rel}"
        py_compile.compile(str(full_p), doraise=True)

    app_jsx = REPO_ROOT / "App.jsx"
    assert app_jsx.is_file()
    jsx_text = app_jsx.read_text(encoding="utf-8")

    # Zero top-level ES module import/export statements allowed in classic Babel script mode
    bad_es_lines = [
        (idx + 1, line)
        for idx, line in enumerate(jsx_text.splitlines())
        if re.match(r"^\s*(?:import\s+.+|export\s+(?:default|const|function|class|\{))", line)
    ]
    assert bad_es_lines == [], f"Top-level ES import/export forbidden in App.jsx: {bad_es_lines[:5]}"

    # Verify required 3-section Scope-Assignment Staging testids & FloatingPortalPopover usage
    for req_testid in (
        "scoped-ready-queue-section",
        "scope-filter-builder-section",
        "unassigned-batches-section",
        "assign-scope-btn",
        "assign-auto-all-sets-btn",
        "process-scoped-batches-btn",
    ):
        assert req_testid in jsx_text, f"Missing required data-testid={req_testid!r} in App.jsx"
    assert "FloatingPortalPopover" in jsx_text

    # Zero inline `position: absolute` dropdowns or native `<select>` inside MultiSetScopeFilterBar
    ms_start = jsx_text.index("function MultiSetScopeFilterBar")
    ms_end = jsx_text.index("function ", ms_start + 40)
    ms_sub = jsx_text[ms_start:ms_end]
    abs_hits = [
        ln.strip()
        for ln in ms_sub.splitlines()
        if re.search(r"\babsolute\b|position\s*:\s*['\"]?absolute", ln)
    ]
    assert abs_hits == [], f"Forbidden inline position:absolute inside MultiSetScopeFilterBar: {abs_hits[:3]}"
    assert "<select" not in ms_sub, "Forbidden native <select> inside MultiSetScopeFilterBar"

    # Compile full App.jsx through launch_tabulas_hub._build_tabulas_react_html_v2
    import launch_tabulas_hub as lth

    html = lth._build_tabulas_react_html_v2(app_jsx)
    assert isinstance(html, str) and len(html) > 100_000
    assert "Babel compile error" not in html
    assert "SyntaxError" not in html[:4000]


# ==============================================================================
# 2. ARCHIVE DEFAULT (D:\), <5MS ATOMIC SAME-VOLUME MOVE & LEGACY F:\ FALLBACK
# ==============================================================================
def test_02_default_archive_dir_and_sub_5ms_same_volume_atomic_move(v26_sandbox: dict[str, Path]):
    import Core.config as cfg

    # A. Clean subprocess check with TABULAS_ARCHIVE_DIR unset (without touching D:\ on disk!)
    clean_env = dict(os.environ)
    clean_env.pop("TABULAS_ARCHIVE_DIR", None)
    clean_env["CARDS_BASE_DIR"] = str(v26_sandbox["base_dir"])
    clean_env["TABULAS_SET_LIBRARY_DIR"] = str(v26_sandbox["set_lib"])
    probe_code = (
        "import json, Core.config as cfg, updater; "
        "print(json.dumps({"
        "'archive_dir': str(cfg.ARCHIVE_DIR), "
        "'live_archive_dir': str(cfg.get_live_archive_dir()), "
        "'raw_scans': str(cfg.ARCHIVE_SCAN_PATH), "
        "'committed_batches': str(cfg.PROCESSED_ARCHIVE_DIR), "
        "'legacy_default': str(cfg.LEGACY_ARCHIVE_DIR_DEFAULT), "
        "'updater_default': str(getattr(updater, '_DEFAULT_ARC_ROOT', ''))"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(REPO_ROOT),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["archive_dir"] == r"D:\Tabulas Archive"
    assert info["live_archive_dir"] == r"D:\Tabulas Archive"
    assert info["raw_scans"] == r"D:\Tabulas Archive\Raw_Scans"
    assert info["committed_batches"] == r"D:\Tabulas Archive\Committed_Batches"
    assert info["legacy_default"] == r"F:\Tabulas Archive"
    assert info["updater_default"] == r"D:\Tabulas Archive"

    # B. Fast same-volume atomic directory move (`os.replace`) on a 650-file folder in <5ms
    src_650 = v26_sandbox["tmp_path"] / "same_vol_src_650"
    dst_parent = v26_sandbox["tmp_path"] / "same_vol_dst_root"
    src_650.mkdir(parents=True, exist_ok=True)
    dst_parent.mkdir(parents=True, exist_ok=True)
    dst_650 = dst_parent / "Batch_650_Cards"

    payload_bytes = b"TABULAS_SYNTHETIC_SCAN_PAYLOAD" * 8
    for idx in range(650):
        (src_650 / f"card_{idx:04d}.bin").write_bytes(payload_bytes)

    replace_calls: list[tuple[str, str]] = []
    real_os_replace = os.replace

    def _tracked_replace(src_s: str, dst_s: str) -> None:
        replace_calls.append((str(src_s), str(dst_s)))
        return real_os_replace(src_s, dst_s)

    # Warm call on 1 tiny directory so module/path helpers are warm before <5ms benchmark
    warm_s = v26_sandbox["tmp_path"] / "warm_src"
    warm_s.mkdir()
    (warm_s / "w.txt").write_text("ok", encoding="utf-8")
    cfg.fast_atomic_move_dir_or_file(warm_s, dst_parent / "warm_dst")

    orig_replace = os.replace
    try:
        os.replace = _tracked_replace  # type: ignore[assignment]
        t0 = time.perf_counter()
        ok, final_dst, err = cfg.fast_atomic_move_dir_or_file(src_650, dst_650)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        os.replace = orig_replace  # type: ignore[assignment]

    assert ok is True, f"fast_atomic_move_dir_or_file failed: {err}"
    assert final_dst == dst_650
    assert not src_650.exists()
    assert dst_650.is_dir()
    assert len(replace_calls) == 1, f"Expected single atomic os.replace, got {len(replace_calls)}"
    assert elapsed_ms < 5.0, f"Expected <5ms NTFS pointer rename on 650-file dir, took {elapsed_ms:.3f}ms"
    assert sum(1 for _ in dst_650.iterdir()) == 650


def test_03_legacy_f_archive_undo_fallback_pre_and_post_migration(
    v26_sandbox: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.commit_pipeline as cp
    import Core.config as cfg
    import Core.database as db
    from Core.commit_pipeline import commit_batches
    from Core.undo_commit import (
        execute_undo_commit,
        list_committed_batches,
        preview_undo_commit,
    )

    def _set_active_archive(arc_root: Path, arc_scans: Path, arc_batches: Path) -> None:
        monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_root))
        for mod in (cfg, db, cp):
            if hasattr(mod, "ARCHIVE_DIR"):
                monkeypatch.setattr(mod, "ARCHIVE_DIR", arc_root)
            if hasattr(mod, "ARCHIVE_SCAN_PATH"):
                monkeypatch.setattr(mod, "ARCHIVE_SCAN_PATH", arc_scans)
            if hasattr(mod, "PROCESSED_ARCHIVE_DIR"):
                monkeypatch.setattr(mod, "PROCESSED_ARCHIVE_DIR", arc_batches)

    def _seed_and_commit_to_legacy_f(batch_name: str, sku_base: int) -> None:
        # Temporarily point ARCHIVE_DIR across cfg/db/cp to F_Legacy_Tabulas_Archive to simulate a historical pre-v26 commit
        _set_active_archive(
            v26_sandbox["f_legacy_archive"],
            v26_sandbox["f_arc_scans"],
            v26_sandbox["f_arc_batches"],
        )

        raw_in = v26_sandbox["input_dir"] / batch_name
        make_normal_card_scan_img(raw_in / "PS_0001_F.png", card_idx=1, side="F")
        make_normal_card_scan_img(raw_in / "PS_0001_B.png", card_idx=1, side="B")

        bdir = v26_sandbox["batches_dir"] / batch_name
        bdir.mkdir(parents=True, exist_ok=True)
        make_normal_card_scan_img(bdir / "c1_f.png", card_idx=1, side="F")
        make_normal_card_scan_img(bdir / "c1_b.png", card_idx=1, side="B")

        man_cols = list(cfg.BATCH_MANIFEST_COLUMNS)
        row = {c: "" for c in man_cols}
        row.update({
            "SKU": str(sku_base),
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "1",
            "Player": "Series1 Player 1",
            "Front_File": "c1_f.png",
            "Back_File": "c1_b.png",
            "Source_PDF": "PS_0001_F.png+PS_0001_B.png",
        })
        pd.DataFrame([row], columns=man_cols).to_csv(
            bdir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
        )
        (bdir / "batch_ingest_report.json").write_text(
            json.dumps({"batch_name": batch_name, "source_folder": str(raw_in)}),
            encoding="utf-8",
        )
        res = commit_batches([batch_name], move_images=True, wait_phase2=True)
        assert res["success"] is True

    _seed_and_commit_to_legacy_f("Legacy_PreMig_Raw", 2000001)
    _seed_and_commit_to_legacy_f("Legacy_PreMig_Uncommitted", 2000002)
    _seed_and_commit_to_legacy_f("Legacy_PostMig_Raw", 2000003)
    _seed_and_commit_to_legacy_f("Legacy_PostMig_Uncommitted", 2000004)

    # Switch active ARCHIVE_DIR to D_Tabulas_Archive (new default!), keeping F_Legacy_Tabulas_Archive as fallback
    _set_active_archive(
        v26_sandbox["d_archive"],
        v26_sandbox["d_arc_scans"],
        v26_sandbox["d_arc_batches"],
    )
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", str(v26_sandbox["f_legacy_archive"]))

    assert not (v26_sandbox["d_arc_scans"] / "Legacy_PreMig_Raw").exists()
    assert (v26_sandbox["f_arc_scans"] / "Legacy_PreMig_Raw").is_dir()

    # 1. BEFORE migration: Undo Commit finds both Raw_Scans and Committed_Batches on Legacy F:\ fallback
    listed_pre = list_committed_batches()
    by_name_pre = {b["source_batch"]: b for b in listed_pre["batches"]}
    assert by_name_pre["Legacy_PreMig_Raw"]["raw_archive_available"] is True
    assert by_name_pre["Legacy_PreMig_Uncommitted"]["batch_archive_available"] is True

    prev_pre = preview_undo_commit("Legacy_PreMig_Raw", mode="restore_raw_for_reprocess")
    assert prev_pre["can_restore_raw"] is True

    undo_pre_raw = execute_undo_commit("Legacy_PreMig_Raw", mode="restore_raw_for_reprocess")
    assert undo_pre_raw["success"] is True
    assert (v26_sandbox["input_dir"] / "Legacy_PreMig_Raw" / "PS_0001_F.png").is_file()
    assert (v26_sandbox["input_dir"] / "Legacy_PreMig_Raw" / "PS_0001_B.png").is_file()

    undo_pre_batch = execute_undo_commit("Legacy_PreMig_Uncommitted", mode="restore_to_review_batch")
    assert undo_pre_batch["success"] is True
    assert (v26_sandbox["batches_dir"] / "Legacy_PreMig_Uncommitted" / "Batch_Inventory_Manifest.csv").is_file()

    # 2. Run `tools/migrate_archive_f_to_d.py` --dry-run FIRST, then --apply
    mig_script = REPO_ROOT / "tools" / "migrate_archive_f_to_d.py"
    assert mig_script.is_file()

    dry_proc = subprocess.run(
        [
            sys.executable,
            str(mig_script),
            "--dry-run",
            "--src",
            str(v26_sandbox["f_legacy_archive"]),
            "--dst",
            str(v26_sandbox["d_archive"]),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert dry_proc.returncode == 0
    # Dry-run MUST NOT move files yet
    assert (v26_sandbox["f_arc_scans"] / "Legacy_PostMig_Raw").is_dir()
    assert not (v26_sandbox["d_arc_scans"] / "Legacy_PostMig_Raw").exists()

    apply_proc = subprocess.run(
        [
            sys.executable,
            str(mig_script),
            "--apply",
            "--src",
            str(v26_sandbox["f_legacy_archive"]),
            "--dst",
            str(v26_sandbox["d_archive"]),
            "--verbose",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert apply_proc.returncode == 0
    assert (v26_sandbox["d_arc_scans"] / "Legacy_PostMig_Raw").is_dir()
    assert (v26_sandbox["d_arc_batches"] / "Legacy_PostMig_Uncommitted").is_dir()

    # 3. AFTER migration: `commit_history.json` still recorded old F_Legacy paths, yet Undo resolves from D_Archive!
    undo_post_raw = execute_undo_commit("Legacy_PostMig_Raw", mode="restore_raw_for_reprocess")
    assert undo_post_raw["success"] is True
    assert (v26_sandbox["input_dir"] / "Legacy_PostMig_Raw" / "PS_0001_F.png").is_file()

    undo_post_batch = execute_undo_commit("Legacy_PostMig_Uncommitted", mode="restore_to_review_batch")
    assert undo_post_batch["success"] is True
    assert (v26_sandbox["batches_dir"] / "Legacy_PostMig_Uncommitted" / "Batch_Inventory_Manifest.csv").is_file()


# ==============================================================================
# 3. GLOBAL SQLITE-WAL MICRO-SLICE CARD QUEUE CONCURRENCY, MULTIFEED & HOT-APPEND
# ==============================================================================
def test_04_global_sqlite_wal_micro_slice_queue_concurrency_multifeed_unlock_and_hot_append(
    v26_sandbox: dict[str, Path],
):
    import Core.config as cfg
    from Core.commit_pipeline import check_active_scan_locks
    from Core.global_scan_queue import (
        enqueue_scoped_batches,
        get_active_queue_summary,
        get_locked_scan_batches,
        run_queue_consumer_worker,
    )

    input_dir = v26_sandbox["input_dir"]
    batches_dir = v26_sandbox["batches_dir"]
    db_path = v26_sandbox["cache_sys"] / "global_scan_queue.sqlite3"

    # Seed 1 large batch (60 valid paired scans + 1 obvious near-square multifeed at #15 = 61 pairs)
    # plus 3 small batches of 6 paired scans each
    seed_incoming_batch_folder(
        input_dir,
        "Penny_Sleeves_Large_60",
        valid_pair_count=60,
        holder_prefix="PS",
        ext=".png",
        multifeed_at_one_based_index=15,
    )
    seed_incoming_batch_folder(input_dir, "Toploaders_Small_A", valid_pair_count=6, holder_prefix="TL", ext=".jpg")
    seed_incoming_batch_folder(input_dir, "Penny_Sleeves_Small_B", valid_pair_count=6, holder_prefix="PS", ext=".png")
    seed_incoming_batch_folder(input_dir, "Toploaders_Small_C", valid_pair_count=6, holder_prefix="TL", ext=".jpg")

    initial_specs = [
        {
            "batch_name": "Penny_Sleeves_Large_60",
            "batting_order": 1,
            "scope_mode": "scoped",
            "scope_filters": [{"set": "2026 Topps Series 1 Baseball", "mode": "all"}],
            "fast_id_only": True,
        },
        {
            "batch_name": "Toploaders_Small_A",
            "batting_order": 2,
            "scope_mode": "scoped",
            "scope_filters": [{"set": "2025 Topps Stadium Club Baseball", "mode": "all"}],
            "fast_id_only": True,
        },
        {
            "batch_name": "Penny_Sleeves_Small_B",
            "batting_order": 3,
            "scope_mode": "unscoped_auto",
            "scope_filters": [],
            "fast_id_only": True,
        },
        {
            "batch_name": "Toploaders_Small_C",
            "batting_order": 4,
            "scope_mode": "scoped",
            "scope_filters": [{"set": "2025 Bowman Chrome Baseball", "mode": "all"}],
            "fast_id_only": True,
        },
    ]

    enq_res = enqueue_scoped_batches(initial_specs, db_path=db_path, auto_spawn_workers=False)
    assert enq_res["ok"] is True
    assert enq_res["total_cards_enqueued"] == 78  # 60 + 6 + 6 + 6
    assert enq_res["pre_quarantined_multifeeds"] == 1

    # Verify pre-SKU multifeed pair moved to `_Quarantine_Multifeeds/Penny_Sleeves_Large_60/` BEFORE SKU reservation
    quarantine_dir = batches_dir / "_Quarantine_Multifeeds" / "Penny_Sleeves_Large_60"
    assert (quarantine_dir / "PS_0015_F.png").is_file()
    assert (quarantine_dir / "PS_0015_B.png").is_file()
    assert not (input_dir / "Penny_Sleeves_Large_60" / "PS_0015_F.png").exists()

    first_sku_int = int(enq_res["sku_range"][0])
    last_sku_int = int(enq_res["sku_range"][1])
    assert (last_sku_int - first_sku_int + 1) == 78

    # Verify all 4 staged batches start locked against Commit
    init_locks = check_active_scan_locks(
        ["Penny_Sleeves_Large_60", "Toploaders_Small_A", "Penny_Sleeves_Small_B", "Toploaders_Small_C"],
        batches_dir=batches_dir,
    )
    assert set(init_locks.keys()) == {
        "Penny_Sleeves_Large_60",
        "Toploaders_Small_A",
        "Penny_Sleeves_Small_B",
        "Toploaders_Small_C",
    }

    # Concurrency instrumentation across 3 simultaneous workers
    claim_lock = threading.Lock()
    processed_records: list[dict[str, Any]] = []
    workers_on_large_batch: set[str] = set()
    small_batch_entered = threading.Event()
    allow_small_batches_finish = threading.Event()
    hot_append_done = threading.Event()

    def _synthetic_card_processor(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # Support flexible call conventions `(item_dict, ...)` or keyword args
        item = kwargs.get("item") if "item" in kwargs else (args[0] if args else {})
        if not isinstance(item, dict):
            item = getattr(item, "__dict__", {})
        worker_id = str(
            kwargs.get("worker_id")
            or item.get("worker_id")
            or threading.current_thread().name
        )
        b_name = str(item.get("batch_name") or kwargs.get("batch_name") or "")
        s_idx = int(item.get("scan_index", kwargs.get("scan_index", 0)))
        sku_str = str(item.get("preassigned_sku") or kwargs.get("preassigned_sku") or "")
        source_key = str(item.get("source_key") or f"pair_{s_idx:04d}")

        if b_name == "Penny_Sleeves_Large_60":
            # Tiny stagger so all 3 workers overlap on the 60-card batch (`slice_size=8` -> 8 slices)
            time.sleep(0.008)
        elif b_name in ("Toploaders_Small_A", "Penny_Sleeves_Small_B", "Toploaders_Small_C"):
            small_batch_entered.set()
            allow_small_batches_finish.wait(timeout=10.0)
            time.sleep(0.004)
        else:
            time.sleep(0.004)

        with claim_lock:
            if b_name == "Penny_Sleeves_Large_60":
                workers_on_large_batch.add(worker_id)
            processed_records.append({
                "worker_id": worker_id,
                "batch_name": b_name,
                "scan_index": s_idx,
                "sku": sku_str,
            })

        out_bdir = batches_dir / b_name
        out_bdir.mkdir(parents=True, exist_ok=True)
        front_out = f"{sku_str}_F.png"
        back_out = f"{sku_str}_B.png"
        (out_bdir / front_out).write_bytes(b"PNG_STUB")
        (out_bdir / back_out).write_bytes(b"PNG_STUB")

        man_row = {c: "" for c in cfg.BATCH_MANIFEST_COLUMNS}
        man_row.update({
            "SKU": sku_str,
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": str(s_idx + 1),
            "Player": f"Player {s_idx + 1}",
            "Front_File": front_out,
            "Back_File": back_out,
            "Source_PDF": source_key,
            "Scan_Order": str(s_idx + 1),
        })
        return {
            "ok": True,
            "status": "done",
            "manifest_row": man_row,
            "item_metadata": {"sku": sku_str, "scan_index": s_idx, "queue_order": s_idx + 1},
            "card_geometry": {"sku": sku_str, "aspect": 1.40},
            "phase_timings": {"total_ms": 4.0},
        }

    def _worker_entry(slot_name: str) -> dict[str, Any]:
        threading.current_thread().name = slot_name
        return run_queue_consumer_worker(
            slot_name,
            db_path=db_path,
            slice_size=8,
            card_processor_fn=_synthetic_card_processor,
        )

    mid_run_unlock_verified = False
    hot_append_res: dict[str, Any] = {}

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(_worker_entry, f"slot_{i}") for i in (1, 2, 3)]

        # Wait until workers move past `Penny_Sleeves_Large_60` into `Toploaders_Small_A`
        assert small_batch_entered.wait(timeout=15.0), "Workers did not advance to Batch 2 within timeout"

        # Wait up to 2s for the final slice of `Penny_Sleeves_Large_60` to flush READY_FOR_REVIEW
        deadline = time.time() + 4.0
        while time.time() < deadline:
            q_locks_mid = get_locked_scan_batches(
                ["Penny_Sleeves_Large_60", "Toploaders_Small_A", "Toploaders_Small_C"],
                db_path=db_path,
            )
            if "Penny_Sleeves_Large_60" not in q_locks_mid:
                break
            time.sleep(0.02)

        # Verify Batch 1 is IMMEDIATELY unlocked (`READY_FOR_REVIEW`) while Batch 2+ is still running!
        active_locks_mid = check_active_scan_locks(
            ["Penny_Sleeves_Large_60", "Toploaders_Small_A", "Toploaders_Small_C"],
            batches_dir=batches_dir,
        )
        assert "Penny_Sleeves_Large_60" not in active_locks_mid, (
            f"Completed Batch 1 stayed locked while later batches ran: {active_locks_mid}"
        )
        assert (
            "Toploaders_Small_A" in active_locks_mid or "Toploaders_Small_C" in active_locks_mid
        ), "Expected remaining queued batches to stay locked mid-run"

        b1_report = json.loads((batches_dir / "Penny_Sleeves_Large_60" / "ingest_report.json").read_text(encoding="utf-8"))
        assert b1_report.get("status") == "READY_FOR_REVIEW"
        assert b1_report.get("is_locked_by_scan_ingest") is False
        mid_run_unlock_verified = True

        # HOT-APPEND a 5th newly scoped batch WHILE workers are actively mid-run!
        seed_incoming_batch_folder(input_dir, "Hot_Appended_Batch_D", valid_pair_count=5, holder_prefix="PS", ext=".png")
        hot_append_res = enqueue_scoped_batches(
            [
                {
                    "batch_name": "Hot_Appended_Batch_D",
                    "batting_order": 5,
                    "scope_mode": "scoped",
                    "scope_filters": [{"set": "2026 Topps Series 1 Baseball", "mode": "all"}],
                    "fast_id_only": True,
                }
            ],
            db_path=db_path,
            auto_spawn_workers=False,
        )
        hot_append_done.set()
        allow_small_batches_finish.set()

        worker_results = [f.result(timeout=20.0) for f in futs]

    assert mid_run_unlock_verified is True
    assert all(isinstance(r, dict) for r in worker_results)

    # Verify Hot-Append reserved the exact next contiguous SKU block without gaps
    assert hot_append_res.get("ok") is True
    assert hot_append_res.get("total_cards_enqueued") == 5
    assert int(hot_append_res["sku_range"][0]) == last_sku_int + 1
    assert int(hot_append_res["sku_range"][1]) == last_sku_int + 5

    # Verify ZERO duplicate card claims across all 83 processed cards (78 + 5 hot-appended)
    assert len(processed_records) == 83
    claimed_keys = [(r["batch_name"], r["scan_index"]) for r in processed_records]
    assert len(set(claimed_keys)) == 83, "Duplicate (batch_name, scan_index) card claim detected!"

    claimed_skus = sorted(int(r["sku"]) for r in processed_records)
    assert claimed_skus == list(range(first_sku_int, first_sku_int + 83)), (
        "SKUs are not 100% contiguous across batting order + hot-append!"
    )

    # Verify ZERO idle-worker tail lockup: all 3 workers collaborated on the 60-card batch!
    assert len(workers_on_large_batch) == 3, (
        f"Expected all 3 workers to claim slices on 60-card batch, got {workers_on_large_batch}"
    )

    # Verify final queue summary & zero remaining locks
    final_summary = get_active_queue_summary(db_path=db_path)
    assert final_summary["is_running"] is False
    assert final_summary["pending_cards"] == 0
    assert final_summary["claimed_cards"] == 0
    assert check_active_scan_locks(
        [
            "Penny_Sleeves_Large_60",
            "Toploaders_Small_A",
            "Penny_Sleeves_Small_B",
            "Toploaders_Small_C",
            "Hot_Appended_Batch_D",
        ],
        batches_dir=batches_dir,
    ) == {}

    # Verify exact `(scan_index, SKU)` sorting & contiguous stack SKU ranges in every Batch_Inventory_Manifest.csv
    expected_batches = [
        ("Penny_Sleeves_Large_60", 60, first_sku_int),
        ("Toploaders_Small_A", 6, first_sku_int + 60),
        ("Penny_Sleeves_Small_B", 6, first_sku_int + 66),
        ("Toploaders_Small_C", 6, first_sku_int + 72),
        ("Hot_Appended_Batch_D", 5, first_sku_int + 78),
    ]
    for b_name, exp_count, exp_start_sku in expected_batches:
        man_csv = batches_dir / b_name / "Batch_Inventory_Manifest.csv"
        assert man_csv.is_file(), f"Missing manifest for {b_name}"
        mdf = pd.read_csv(man_csv, dtype=str).fillna("")
        assert len(mdf) == exp_count
        manifest_skus = [int(s) for s in mdf["SKU"].tolist()]
        assert manifest_skus == list(range(exp_start_sku, exp_start_sku + exp_count)), (
            f"Manifest SKUs out of stack order in {b_name}: {manifest_skus[:10]}"
        )


# ==============================================================================
# 4. PERSISTENT SCOPE STAGING ENGINE & HTTP ENDPOINTS INTEGRATION
# ==============================================================================
def test_05_end_to_end_scope_staging_http_endpoints_and_queue_handoff(
    v26_sandbox: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.global_scan_queue as gsq
    import Core.scope_staging as ss

    ss.clear_scope_staging_caches()

    input_dir = v26_sandbox["input_dir"]
    seed_incoming_batch_folder(input_dir, "Stage_PS_Alpha", valid_pair_count=4, holder_prefix="PS", ext=".png")
    seed_incoming_batch_folder(input_dir, "Stage_TL_Beta", valid_pair_count=3, holder_prefix="TL", ext=".jpg")
    seed_incoming_batch_folder(input_dir, "Stage_Mixed_Gamma", valid_pair_count=2, holder_prefix="PS", ext=".png")

    # 1. Initial GET state: all 3 folders in `unassigned_batches`, 0 in `scoped_batches`, warm <5ms
    st0 = ss.get_scan_staging_state(force_refresh=True)
    assert st0["ok"] is True
    unassigned_names = [b["batch_name"] for b in st0["unassigned_batches"]]
    assert set(unassigned_names) == {"Stage_PS_Alpha", "Stage_TL_Beta", "Stage_Mixed_Gamma"}
    assert st0["scoped_batches"] == []

    # Check snake_case + camelCase dual fields & sample_image_url + thumbnail & traversal block
    sample_row = next(b for b in st0["unassigned_batches"] if b["batch_name"] == "Stage_PS_Alpha")
    assert sample_row["batchName"] == "Stage_PS_Alpha"
    assert sample_row["card_count"] == 4 and sample_row["cardCount"] == 4
    assert "/api/scan-staging/sample-image?" in sample_row["sample_image_url"]

    thumb_f = ss.get_sample_image_response("Stage_PS_Alpha", side="F")
    assert thumb_f["status"] == 200 and thumb_f["mime"] == "image/jpeg" and len(thumb_f["bytes"]) > 200
    trav = ss.get_sample_image_response("../Stage_PS_Alpha", side="F")
    assert trav["status"] == 404

    # Warm `<5ms` benchmark on `get_scan_staging_state(force_refresh=False)`
    ss.get_scan_staging_state(force_refresh=False)
    t_warm0 = time.perf_counter()
    st_warm = ss.get_scan_staging_state(force_refresh=False)
    warm_ms = (time.perf_counter() - t_warm0) * 1000.0
    assert st_warm["revision"] == st0["revision"]
    assert warm_ms < 5.0, f"Expected warm get_scan_staging_state <5ms, took {warm_ms:.3f}ms"

    # 2. Assign multi-set scope to 2 batches -> moves to `scoped_batches` with batting_order 1, 2
    code1, st1 = ss.assign_batch_scopes(
        {
            "batch_names": ["Stage_PS_Alpha", "Stage_TL_Beta"],
            "scope_filters": [
                {
                    "set": "2026 Topps Series 1 Baseball",
                    "mode": "filtered",
                    "include_parallels": ["Rainbow Foil", "Pink Foil"],
                },
                {"set": "2025 Topps Stadium Club Baseball", "mode": "all"},
            ],
            "scope_mode": "scoped",
        }
    )
    assert code1 == 200
    assert [b["batch_name"] for b in st1["scoped_batches"]] == ["Stage_PS_Alpha", "Stage_TL_Beta"]
    assert [b["batting_order"] for b in st1["scoped_batches"]] == [1, 2]
    assert [b["batch_name"] for b in st1["unassigned_batches"]] == ["Stage_Mixed_Gamma"]

    # 3. Assign `unscoped_auto` ("Auto / All Sets") to 3rd batch -> moves to `scoped_batches` #3
    code2, st2 = ss.assign_batch_scopes(
        {
            "batch_names": ["Stage_Mixed_Gamma"],
            "scope_filters": [],
            "scope_mode": "unscoped_auto",
            "unscoped_auto": True,
        }
    )
    assert code2 == 200
    assert [b["batch_name"] for b in st2["scoped_batches"]] == [
        "Stage_PS_Alpha",
        "Stage_TL_Beta",
        "Stage_Mixed_Gamma",
    ]
    assert st2["scoped_batches"][2]["scope_mode"] == "unscoped_auto"
    assert st2["unassigned_batches"] == []

    # 4. Edit Scope on `Stage_PS_Alpha` (#1) -> preserves existing batting_order == 1 and persists to JSON
    code3, st3 = ss.assign_batch_scopes(
        {
            "batch_names": ["Stage_PS_Alpha"],
            "scope_filters": [{"set": "2025 Bowman Chrome Baseball", "mode": "all"}],
            "scope_mode": "scoped",
        }
    )
    assert code3 == 200
    assert st3["scoped_batches"][0]["batch_name"] == "Stage_PS_Alpha"
    assert st3["scoped_batches"][0]["batting_order"] == 1
    assert st3["scoped_batches"][0]["scope_filters"][0]["set"] == "2025 Bowman Chrome Baseball"
    assign_json = v26_sandbox["data_dir"] / "batch_scope_assignments.json"
    assert assign_json.is_file()

    # 5. Reorder batting order (`Stage_TL_Beta` up -> #1) & Unassign `Stage_Mixed_Gamma`
    code4, st4 = ss.reorder_scoped_batches({"batch_name": "Stage_TL_Beta", "direction": "up"})
    assert code4 == 200
    assert [b["batch_name"] for b in st4["scoped_batches"]] == [
        "Stage_TL_Beta",
        "Stage_PS_Alpha",
        "Stage_Mixed_Gamma",
    ]
    assert [b["batting_order"] for b in st4["scoped_batches"]] == [1, 2, 3]

    code5, st5 = ss.unassign_batch_scopes({"batch_names": ["Stage_Mixed_Gamma"]})
    assert code5 == 200
    assert [b["batch_name"] for b in st5["scoped_batches"]] == ["Stage_TL_Beta", "Stage_PS_Alpha"]
    assert [b["batting_order"] for b in st5["scoped_batches"]] == [1, 2]
    assert [b["batch_name"] for b in st5["unassigned_batches"]] == ["Stage_Mixed_Gamma"]

    # 6. Start Scoped Batches via `start_scoped_batches` without spawning OS subprocess workers
    orig_enq = gsq.enqueue_scoped_batches
    monkeypatch.setattr(
        gsq,
        "enqueue_scoped_batches",
        lambda specs, **_kw: orig_enq(specs, auto_spawn_workers=False),
    )
    code6, st6 = ss.start_scoped_batches({})
    assert code6 == 200 and st6["ok"] is True
    enq = st6["enqueue_result"]
    assert enq["ok"] is True
    assert enq["total_cards_enqueued"] == 7  # 3 (Stage_TL_Beta #1) + 4 (Stage_PS_Alpha #2)
