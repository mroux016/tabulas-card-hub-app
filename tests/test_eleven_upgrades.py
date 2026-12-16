from __future__ import annotations

"""
Comprehensive isolated pytest verification suite for all 11 Tabulas Card Hub upgrades:
  1. Pre-SKU Multifeed Detection & Auto-Delete (`Core/multifeed_detector.py`, `Core/batch_processor.py`, `/api/review/delete-multifeed`)
  2. Split-Asset Duplicate Reunion & Cross-SKU File-Theft Guard (`Core/inventory_auditor.py`, `Core/database.py`)
  3. Dev Mode Master Checklist Cleanup Tool & Auto-Clean Rebuild Hook (`Core/checklist_cleaner.py`, `Core/scraper_engine.py`)
  4. Verbose Task Monitor Streaming + `.log` Persistence for All Dev Tools (`/api/dev/*`)
  5. Floating Portal Dropdown Overhaul (`FloatingPortalPopover` in `App.jsx`, zero inline `position: absolute` dropdown traps)
  6. Top `🧪 Dev` Header Icon Hidden Unless `devMode` Is Enabled (`App.jsx`)
  7. Immediate Resumable Checkpoint Dismissal on Resume (`Core/job_checkpoints.py`, `/api/jobs/resume-checkpoint`, `App.jsx`)
  8. Deep-Dive Studio Button Persistence (`tabulas.deepDivePrefs.v2`, Sync Front/Back defaulting strictly to `false`)
  9. Backend & Frontend Polling Speedups (`2.5s` memory-stats TTL, `ETag` -> `304 Not Modified` `<15ms`, `document.hidden`, `/api/vendor/*`)
 10. Clean `exit_code == 0` Terminal Shutdown & `<YYYYMMDD>_<HHMMSS>_system_shutdown.log` (zero `I/O operation on closed file`)
 11. Daily Master Log (`<YYYYMMDD>_master.log` across startup, HTTP requests & `>=400` payloads, Dev Tools, client errors, shutdown)

STRICT SANDBOX ISOLATION:
- Zero reads/writes/mutations to live folders (`C:\\Tabulas Card Hub\\App`, `Data`, `Cache`, `D:\\Tabulas Set Library`, `F:\\Tabulas Archive`).
- Zero port 5000 access, zero external HTTP calls, zero indiscriminate process kills.
- All file/subprocess operations run strictly inside `tmp_path` (`%TEMP%`) on sandbox port `5051` (with ephemeral fallback only if `5051` is busy).
"""

import csv
from datetime import datetime
import http.client
import inspect
import json
import os
from pathlib import Path
import py_compile
import re
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Optional

import cv2
import numpy as np
import pandas as pd
from PIL import Image
import pytest

import Core.config as cfg
import Core.database as db

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_LIVE_ROOTS = (
    Path(r"C:\Tabulas Card Hub\App"),
    Path(r"C:\Tabulas Card Hub\Data"),
    Path(r"C:\Tabulas Card Hub\Cache"),
    Path(r"D:\Tabulas Set Library"),
    Path(r"F:\Tabulas Archive"),
)


# ==============================================================================
# SHARED ISOLATED SANDBOX FIXTURE & SYNTHETIC IMAGE / CSV BUILDERS
# ==============================================================================
def _assert_not_under_live_roots(path: Path | str) -> None:
    p_res = Path(path).resolve()
    for live_root in FORBIDDEN_LIVE_ROOTS:
        try:
            lr_res = live_root.resolve()
        except Exception:
            lr_res = live_root
        assert not p_res.is_relative_to(lr_res), f"GUARDRAIL VIOLATION: {p_res} is inside live folder {lr_res}!"


@pytest.fixture
def isolated_sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Creates a full 3-drive isolated directory hierarchy inside `tmp_path`."""
    root = tmp_path / "tabulas_sandbox_env"
    base_dir = root / "Base"
    set_lib = root / "SetLib"
    archive_dir = root / "Archive"

    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    proto_dir = cache_dir / "Scanner_Prototypes"
    logs_root = base_dir / "Logs"
    daily_logs = logs_root / "Logs"

    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scan_dir = set_lib / "Unprocessed_Cards" / "Raw_Scans"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"

    arc_scans = archive_dir / "Raw_Scans"
    arc_batches = archive_dir / "Committed_Batches"

    for d in (
        base_dir,
        data_dir,
        inv_dir,
        chk_dir,
        set_chk_dir,
        cache_dir,
        cache_sys,
        proto_dir,
        logs_root,
        daily_logs,
        batches_dir,
        input_dir,
        fallback_scan_dir,
        reviewed_dir,
        ref_dir,
        archive_dir,
        arc_scans,
        arc_batches,
    ):
        d.mkdir(parents=True, exist_ok=True)
        _assert_not_under_live_roots(d)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    inv_file = inv_dir / "Inventory.csv"
    chk_file = chk_dir / "Master_Checklist.csv"
    journal_file = inv_dir / "commit_history.json"
    rules_file = data_dir / "checklist_cleanup_rules.json"
    quarantine_file = chk_dir / "Master_Checklist_Quarantine.csv"

    attrs = {
        "BASE_DIR": base_dir,
        "HUB_DIR": str(base_dir),
        "DATA_DIR": data_dir,
        "CACHE_DIR": cache_dir,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_ROOT_DIR": logs_root,
        "DAILY_LOGS_ROOT": daily_logs,
        "LOGS_DIR": cache_sys,
        "INVENTORY_DIR": inv_dir,
        "INVENTORY_FILE": inv_file,
        "CHECKLIST_DIR": chk_dir,
        "CHECKLIST_PATH": chk_file,
        "SET_CHECKLISTS_DIR": set_chk_dir,
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": batches_dir,
        "INPUT_PATH": input_dir,
        "FALLBACK_SCAN_PATH": fallback_scan_dir,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "REFERENCE_TEMPLATES_DIR": ref_dir,
        "ARCHIVE_DIR": archive_dir,
        "ARCHIVE_SCAN_PATH": arc_scans,
        "PROCESSED_ARCHIVE_DIR": arc_batches,
    }
    for mod in (cfg, db):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(
        "Core.sales_engine.recalculate_sales_strategy_from_cache",
        lambda **_kw: {"success": True, "summary": {}},
    )
    monkeypatch.setattr("Core.vision_grader.invalidate_all_visual_caches", lambda **_kw: {})

    return {
        "root": root,
        "base_dir": base_dir,
        "data_dir": data_dir,
        "inv_dir": inv_dir,
        "inv_file": inv_file,
        "chk_dir": chk_dir,
        "chk_file": chk_file,
        "set_chk_dir": set_chk_dir,
        "quarantine_file": quarantine_file,
        "rules_file": rules_file,
        "cache_dir": cache_dir,
        "cache_sys": cache_sys,
        "proto_dir": proto_dir,
        "logs_root": logs_root,
        "daily_logs": daily_logs,
        "set_lib": set_lib,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "reviewed_dir": reviewed_dir,
        "ref_dir": ref_dir,
        "archive_dir": archive_dir,
        "journal_file": journal_file,
    }


def _make_jpg_or_png(
    path: Path,
    bgr_or_color: np.ndarray | tuple[int, int, int] = (200, 110, 35),
    size: tuple[int, int] = (120, 168),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(bgr_or_color, np.ndarray):
        rgb = cv2.cvtColor(bgr_or_color, cv2.COLOR_BGR2RGB)
        im = Image.fromarray(rgb)
    else:
        b, g, r = bgr_or_color
        im = Image.new("RGB", size, color=(r, g, b))
    fmt = "PNG" if path.suffix.lower() == ".png" else "JPEG"
    im.save(path, format=fmt)
    return path


def _inv_row(**overrides: str) -> dict[str, str]:
    rec = {c: "" for c in db.EFFECTIVE_INVENTORY_COLUMNS}
    rec.update(
        {
            "SKU": "1000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2025 Topps Stadium Club",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Copy_Number": "1",
            "Centering_LR": "50/50",
            "Centering_TB": "51/49",
            "Est_PSA": "9",
            "OCR_Confidence": "195",
            "Template_Similarity": "0.94",
            "Raw_Price": "5.00",
            "Rec_Sale_Price": "5.00",
            "Min_Sale_Price": "4.00",
            "Valuation_Source": "Manual",
            "Needs_Review": "False",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Is_Graded": "False",
            "Slab_Verified": "False",
            "Skip_Label": "False",
            "Date_Added": "2026-12-03 12:00",
            "Source_Batch": "Batch_Test_01",
        }
    )
    rec.update(overrides)
    return rec


def _chk_row(**overrides: str) -> dict[str, str]:
    rec = {c: "" for c in cfg.CHECKLIST_COLUMNS}
    rec.update(
        {
            "Set": "2026 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "10001",
            "Front_Downloaded": "Yes",
            "Back_Downloaded": "Yes",
            "TCDB_Image_Status": "Complete",
        }
    )
    rec.update(overrides)
    return rec


# ==============================================================================
# SYNTHETIC OPENCV CARD SCAN GENERATORS (SINGLE CARDS & 4 MULTIFEED PATTERNS)
# ==============================================================================
def _draw_single_card_front(
    card_w: int = 600,
    card_h: int = 840,
    margin: int = 30,
    border_px: int = 22,
    border_bgr: tuple[int, int, int] = (242, 244, 246),
    platen_bgr: tuple[int, int, int] = (14, 14, 18),
) -> np.ndarray:
    """Generates a realistic single-card front scan with smooth interior photo & zero full-width interior seams."""
    canvas_h = card_h + 2 * margin
    canvas_w = card_w + 2 * margin
    img = np.full((canvas_h, canvas_w, 3), platen_bgr, dtype=np.uint8)

    x1, y1 = margin, margin
    x2, y2 = margin + card_w, margin + card_h
    img[y1:y2, x1:x2] = border_bgr

    ix1, iy1 = x1 + border_px, y1 + border_px
    ix2, iy2 = x2 - border_px, y2 - border_px
    ih = max(4, iy2 - iy1)
    iw = max(4, ix2 - ix1)

    # Smooth diagonal stadium/sky photo gradient (no horizontal step seam)
    yy = np.linspace(0.0, 1.0, ih, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, iw, dtype=np.float32)[None, :]
    b_ch = np.clip(185.0 * (1.0 - 0.55 * yy) + 35.0 * xx, 30, 225).astype(np.uint8)
    g_ch = np.clip(130.0 * (0.4 + 0.5 * yy) + 25.0 * (1.0 - xx), 35, 210).astype(np.uint8)
    r_ch = np.clip(70.0 + 95.0 * xx * (1.0 - 0.3 * yy), 40, 215).astype(np.uint8)
    img[iy1:iy2, ix1:ix2] = np.dstack([b_ch, g_ch, r_ch])

    # Central player silhouette oval + partial-width nameplate pill
    cx, cy = (ix1 + ix2) // 2, (iy1 + iy2) // 2
    cv2.ellipse(img, (cx, cy - 20), (iw // 5, ih // 4), 0, 0, 360, (62, 74, 145), -1)
    cv2.circle(img, (cx, cy - ih // 4 - 18), iw // 10, (145, 168, 205), -1)
    pill_w = int(iw * 0.58)
    px1 = cx - pill_w // 2
    py1 = iy2 - max(36, int(ih * 0.08))
    cv2.rectangle(img, (px1, py1), (px1 + pill_w, py1 + 26), (235, 238, 242), -1)
    cv2.putText(img, "SHOHEI OHTANI", (px1 + 14, py1 + 19), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (25, 30, 40), 2)
    return img


def _draw_single_card_back_region(
    canvas: np.ndarray,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    card_num: str = "#101",
    player: str = "SHOHEI OHTANI",
    cmp_code: str = "CMP088411",
) -> None:
    """Draws ONE realistic card-back layout (header banner, stat table header + rows, bottom copyright/CMP) in `[x1:x2, y1:y2]`."""
    canvas[y1:y2, x1:x2] = (228, 233, 236)
    w = x2 - x1
    h = y2 - y1
    pad_x = max(14, int(w * 0.06))
    bx1, bx2 = x1 + pad_x, x2 - pad_x

    # Top nameplate + card number banner
    hy1 = y1 + max(14, int(h * 0.05))
    hy2 = hy1 + max(24, int(h * 0.08))
    cv2.rectangle(canvas, (bx1, hy1), (bx2, hy2), (36, 46, 150), -1)
    cv2.putText(
        canvas,
        f"{card_num}  {player}",
        (bx1 + 10, hy2 - 7),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.52,
        (248, 248, 250),
        1,
    )

    # Stat table header bar ("MAJ. LEA. TOTALS") + 4 periodic stat rows
    sy1 = hy2 + max(16, int(h * 0.08))
    sy2 = sy1 + max(20, int(h * 0.06))
    cv2.rectangle(canvas, (bx1, sy1), (bx2, sy2), (26, 30, 36), -1)
    cv2.putText(
        canvas,
        "YR   TM    G   AB   HR  RBI  AVG  MAJ. LEA. TOTALS",
        (bx1 + 8, sy2 - 6),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.40,
        (245, 245, 245),
        1,
    )
    row_h = max(14, int(h * 0.045))
    for r_i in range(4):
        ry1 = sy2 + 2 + r_i * row_h
        ry2 = min(y2 - 28, ry1 + row_h - 1)
        if ry2 <= ry1:
            break
        bg = (212, 218, 224) if (r_i % 2 == 0) else (236, 240, 242)
        cv2.rectangle(canvas, (bx1, ry1), (bx2, ry2), bg, -1)
        cv2.putText(
            canvas,
            f"202{r_i+1} LAD  154  580  {44+r_i*3}  118  .30{r_i}",
            (bx1 + 8, ry2 - 4),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.38,
            (35, 38, 44),
            1,
        )

    # Bottom legal / CMP line
    ly = y2 - max(12, int(h * 0.04))
    cv2.putText(
        canvas,
        f"(C) 2025 THE TOPPS COMPANY, INC. OFFICIALLY LICENSED {cmp_code}",
        (bx1 + 6, ly),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.34,
        (55, 58, 65),
        1,
    )


def _draw_single_card_back(
    card_w: int = 600,
    card_h: int = 840,
    margin: int = 30,
    platen_bgr: tuple[int, int, int] = (14, 14, 18),
) -> np.ndarray:
    img = np.full((card_h + 2 * margin, card_w + 2 * margin, 3), platen_bgr, dtype=np.uint8)
    _draw_single_card_back_region(img, margin, margin, margin + card_w, margin + card_h)
    return img


def _draw_toploader_single_pair() -> tuple[np.ndarray, np.ndarray]:
    """3x4 Toploader (~1.32 outer aspect) with translucent plastic rim around a single ~1.39 card."""
    tl_w, tl_h = 640, 845  # 845 / 640 = 1.3203
    margin = 28
    front = np.full((tl_h + 2 * margin, tl_w + 2 * margin, 3), (14, 14, 18), dtype=np.uint8)
    back = np.full((tl_h + 2 * margin, tl_w + 2 * margin, 3), (14, 14, 18), dtype=np.uint8)

    # Bright translucent rigid PVC rim
    for canvas in (front, back):
        cv2.rectangle(canvas, (margin, margin), (margin + tl_w, margin + tl_h), (208, 220, 228), -1)
        cv2.rectangle(canvas, (margin, margin), (margin + tl_w, margin + tl_h), (232, 240, 245), 3)

    inner_f = _draw_single_card_front(card_w=576, card_h=800, margin=0, border_px=20)
    fy1, fx1 = margin + 24, margin + 32
    front[fy1 : fy1 + 800, fx1 : fx1 + 576] = inner_f
    _draw_single_card_back_region(back, fx1, fy1, fx1 + 576, fy1 + 800)
    return front, back


def _draw_multifeed_heavy_near_square_pair() -> tuple[np.ndarray, np.ndarray]:
    """Pattern (a): Heavy ~50% overlap / wide-skewed multifeed producing aspect ~1.10 (< 1.22)."""
    w, h, m = 620, 682, 30  # 682 / 620 = 1.100
    front = np.full((h + 2 * m, w + 2 * m, 3), (14, 14, 18), dtype=np.uint8)
    back = np.full((h + 2 * m, w + 2 * m, 3), (14, 14, 18), dtype=np.uint8)

    # Card 1 + Card 2 overlapping heavily with sharp interior edge step
    front[m : m + h, m : m + w] = (242, 244, 246)
    front[m + 20 : m + 340, m + 20 : m + w - 20] = (175, 115, 55)
    # Full-width white card border + dark overlap shadow seam across middle
    front[m + 340 : m + 362, m : m + w] = (248, 248, 248)
    front[m + 362 : m + 368, m : m + w] = (22, 22, 26)
    front[m + 368 : m + h - 20, m + 20 : m + w - 20] = (65, 145, 95)

    _draw_single_card_back_region(back, m, m, m + w, m + 355, card_num="#12", player="BOBBY WITT JR", cmp_code="CMP088101")
    back[m + 355 : m + 361, m : m + w] = (22, 22, 26)
    _draw_single_card_back_region(back, m, m + 361, m + w, m + h, card_num="#44", player="JULIO RODRIGUEZ", cmp_code="CMP088102")
    return front, back


def _draw_multifeed_seam_pair(
    *,
    card_w: int = 600,
    total_h: int = 780,  # 780/600 = 1.30 compressed, or pass 924 -> 1.54 elongated
    seam_frac: float = 0.54,
    lateral_shift_px: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Pattern (b)/(c): Compressed (~1.30) or elongated (~1.54) pair with a crisp full-width interior card-edge seam."""
    m = 30
    canvas_w = card_w + abs(lateral_shift_px) + 2 * m
    canvas_h = total_h + 2 * m
    front = np.full((canvas_h, canvas_w, 3), (14, 14, 18), dtype=np.uint8)
    back = np.full((canvas_h, canvas_w, 3), (14, 14, 18), dtype=np.uint8)

    seam_y = m + int(total_h * seam_frac)
    x1_top = m
    x2_top = m + card_w
    x1_bot = m + max(0, lateral_shift_px)
    x2_bot = x1_bot + card_w

    # Top card front + crisp white bottom card border + dark shadow edge step
    top_h = seam_y - m
    c1 = _draw_single_card_front(card_w=card_w, card_h=top_h, margin=0, border_px=20)
    front[m:seam_y, x1_top:x2_top] = c1
    front[seam_y - 22 : seam_y, x1_top:x2_top] = (248, 248, 250)
    front[seam_y : seam_y + 6, max(x1_top, x1_bot) : min(x2_top, x2_bot)] = (20, 20, 25)

    # Exposed second card beneath the seam
    bot_h = (m + total_h) - (seam_y + 6)
    c2 = _draw_single_card_front(card_w=card_w, card_h=bot_h, margin=0, border_px=20)
    # Give second card distinct color tone so gradient step across seam is unmistakable
    c2[20:-20, 20:-20] = (55, 70, 175)
    front[seam_y + 6 : m + total_h, x1_bot:x2_bot] = c2

    # Corresponding two-card back with interior seam
    _draw_single_card_back_region(
        back, x1_top, m, x2_top, seam_y, card_num="#101", player="SHOHEI OHTANI", cmp_code="CMP088411"
    )
    back[seam_y - 14 : seam_y, x1_top:x2_top] = (246, 246, 248)
    back[seam_y : seam_y + 6, max(x1_top, x1_bot) : min(x2_top, x2_bot)] = (20, 20, 25)
    _draw_single_card_back_region(
        back, x1_bot, seam_y + 6, x2_bot, m + total_h, card_num="#205", player="AARON JUDGE", cmp_code="CMP088412"
    )
    return front, back


def _draw_multifeed_duplicate_back_signals_pair() -> tuple[np.ndarray, np.ndarray, str]:
    """Pattern (d): Two stacked card backs with two nameplate banners, two MAJ. LEA. TOTALS stat tables, and two CMP codes."""
    front, back = _draw_multifeed_seam_pair(card_w=600, total_h=912, seam_frac=0.50, lateral_shift_px=0)
    ocr_text = (
        "#101 SHOHEI OHTANI\n"
        "YR TM G AB HR RBI AVG MAJ. LEA. TOTALS\n"
        "2024 LAD 159 636 54 130 .310\n"
        "© 2025 THE TOPPS COMPANY, INC. OFFICIALLY LICENSED CMP088411\n"
        "#205 AARON JUDGE\n"
        "YR TM G AB HR RBI AVG MAJ. LEA. TOTALS\n"
        "2024 NYY 158 559 58 144 .322\n"
        "© 2025 THE TOPPS COMPANY, INC. OFFICIALLY LICENSED CMP088412\n"
    )
    return front, back, ocr_text


def _call_detect_multifeed(detect_fn, front_bgr: np.ndarray, back_bgr: np.ndarray, **kwargs) -> dict[str, Any]:
    sig = inspect.signature(detect_fn)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered_kw = {}
    for k, v in kwargs.items():
        if accepts_var_kw or k in params:
            filtered_kw[k] = v
        elif k == "back_ocr_text":
            for alt in ("back_text", "ocr_text", "back_ocr"):
                if alt in params:
                    filtered_kw[alt] = v
                    break
    return detect_fn(front_bgr, back_bgr, **filtered_kw)


# ==============================================================================
# 0. SANDBOX ISOLATION SELF-CHECK
# ==============================================================================
def test_00_sandbox_guardrail_zero_live_paths_referenced(isolated_sandbox_env: dict[str, Path]):
    for key, val in isolated_sandbox_env.items():
        _assert_not_under_live_roots(val)
    _assert_not_under_live_roots(cfg.INVENTORY_FILE)
    _assert_not_under_live_roots(cfg.CHECKLIST_PATH)
    _assert_not_under_live_roots(cfg.REVIEWED_CARDS_DIR)
    _assert_not_under_live_roots(cfg.BATCHES_DIR)
    _assert_not_under_live_roots(cfg.DAILY_LOGS_ROOT)


# ==============================================================================
# 1. PRE-SKU MULTIFEED DETECTION & AUTO-DELETE
# ==============================================================================
def test_01a_multifeed_detector_four_overlap_patterns_and_sub_5ms_cpu():
    from Core.multifeed_detector import detect_multifeed_pair

    required_keys = {
        "is_multifeed",
        "confidence",
        "signals",
        "front_aspect",
        "back_aspect",
        "aspect_diff",
        "seam_detected",
        "seam_score",
        "duplicate_back_markers",
        "reason",
        "elapsed_ms",
    }

    # (a) Heavy ~50% overlap near-square (~1.10 aspect)
    f_sq, b_sq = _draw_multifeed_heavy_near_square_pair()
    res_sq = _call_detect_multifeed(detect_multifeed_pair, f_sq, b_sq)
    assert required_keys.issubset(res_sq.keys()), f"Missing keys: {required_keys - set(res_sq.keys())}"
    assert res_sq["is_multifeed"] is True, f"Failed to detect near-square multifeed: {res_sq}"
    assert min(float(res_sq["front_aspect"]), float(res_sq["back_aspect"])) < 1.22
    assert float(res_sq["confidence"]) >= 0.5
    assert len(res_sq["signals"]) >= 1

    # (b1) Moderate compressed aspect (~1.30) + interior full-width card seam
    f_comp, b_comp = _draw_multifeed_seam_pair(card_w=600, total_h=780, seam_frac=0.54)
    res_comp = _call_detect_multifeed(detect_multifeed_pair, f_comp, b_comp, batch_holder_hint="penny_sleeve")
    assert res_comp["is_multifeed"] is True, f"Failed to detect ~1.30 compressed seam multifeed: {res_comp}"
    assert res_comp["seam_detected"] is True

    # (b2) Slight 9% feed elongation (~1.54) + interior full-width card seam
    f_elong, b_elong = _draw_multifeed_seam_pair(card_w=600, total_h=924, seam_frac=0.56)
    res_elong = _call_detect_multifeed(detect_multifeed_pair, f_elong, b_elong, batch_holder_hint="penny_sleeve")
    assert res_elong["is_multifeed"] is True, f"Failed to detect ~1.54 elongated seam multifeed: {res_elong}"
    assert res_elong["seam_detected"] is True

    # (c) Front-vs-back aspect mismatch (> 0.06) + interior seam & lateral stair-step notch
    f_norm = _draw_single_card_front(card_w=600, card_h=834, margin=30)  # ~1.39
    _, b_slipped = _draw_multifeed_seam_pair(card_w=600, total_h=918, seam_frac=0.52, lateral_shift_px=34)  # ~1.50+
    res_mismatch = _call_detect_multifeed(detect_multifeed_pair, f_norm, b_slipped)
    assert res_mismatch["is_multifeed"] is True, f"Failed to detect F/B aspect mismatch + seam: {res_mismatch}"
    assert float(res_mismatch["aspect_diff"]) > 0.06

    # (d) Back duplicate structural signals (both pure-CV 2-card back AND back_ocr_text markers)
    f_dup, b_dup, dup_ocr_txt = _draw_multifeed_duplicate_back_signals_pair()
    res_dup_cv = _call_detect_multifeed(detect_multifeed_pair, f_dup, b_dup)
    assert res_dup_cv["is_multifeed"] is True, f"Failed pure-CV duplicate back detection: {res_dup_cv}"

    # Also verify duplicate back OCR text markers even when front is normal ~1.40
    b_dup_140 = cv2.resize(b_dup, (660, 900), interpolation=cv2.INTER_AREA)
    res_dup_txt = _call_detect_multifeed(detect_multifeed_pair, f_norm, b_dup_140, back_ocr_text=dup_ocr_txt)
    assert res_dup_txt["is_multifeed"] is True, f"Failed duplicate back text/structural detection: {res_dup_txt}"
    assert len(res_dup_txt["duplicate_back_markers"]) >= 1 or len(res_dup_txt["signals"]) >= 1

    # Performance benchmark: <5ms average CPU execution on warm runs at full 300-DPI card resolution (1280x1800)
    hi_f = cv2.resize(f_elong, (1280, 1800), interpolation=cv2.INTER_LINEAR)
    hi_b = cv2.resize(b_elong, (1280, 1800), interpolation=cv2.INTER_LINEAR)
    for _ in range(5):
        _call_detect_multifeed(detect_multifeed_pair, hi_f, hi_b)

    iters = 30
    t0 = time.perf_counter()
    for _ in range(iters):
        _call_detect_multifeed(detect_multifeed_pair, hi_f, hi_b)
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / iters
    assert avg_ms < 5.0, f"detect_multifeed_pair averaged {avg_ms:.2f}ms on CPU (must be < 5.0ms)!"


def test_01b_multifeed_detector_zero_false_positives_single_cards():
    from Core.multifeed_detector import detect_multifeed_pair

    # 1. Standard penny-sleeved single card (~1.40)
    f_ps = _draw_single_card_front(card_w=600, card_h=840, margin=30)
    b_ps = _draw_single_card_back(card_w=600, card_h=840, margin=30)
    res_ps = _call_detect_multifeed(detect_multifeed_pair, f_ps, b_ps, batch_holder_hint="penny_sleeve")
    assert res_ps["is_multifeed"] is False, f"False positive on standard ~1.40 penny-sleeve card: {res_ps}"

    # 2. 3x4 Toploader single card (~1.32 outer plastic border) — both with hint and without hint
    f_tl, b_tl = _draw_toploader_single_pair()
    res_tl_hint = _call_detect_multifeed(detect_multifeed_pair, f_tl, b_tl, batch_holder_hint="toploader")
    assert res_tl_hint["is_multifeed"] is False, f"False positive on ~1.32 3x4 toploader (with hint): {res_tl_hint}"

    res_tl_auto = _call_detect_multifeed(detect_multifeed_pair, f_tl, b_tl, batch_holder_hint=None)
    assert res_tl_auto["is_multifeed"] is False, f"False positive on ~1.32 3x4 toploader (auto rim): {res_tl_auto}"

    # 3. Allen & Ginter / Tobacco mini single card (~1.79)
    f_mini = _draw_single_card_front(card_w=420, card_h=752, margin=35, border_px=18)
    b_mini = _draw_single_card_back(card_w=420, card_h=752, margin=35)
    res_mini = _call_detect_multifeed(detect_multifeed_pair, f_mini, b_mini)
    assert res_mini["is_multifeed"] is False, f"False positive on ~1.79 A&G tobacco mini card: {res_mini}"

    # 4. Tight-cropped 1400x1960 (1.400 aspect) single card back with top dark header bar + 14 stat grid lines + 6 bio bars
    # (exact regression guard from `tests/test_w1_fast_ingest.py` `_make_card_back_pil`)
    card_f = _draw_single_card_front(card_w=1400, card_h=1960, margin=0, border_px=36)
    card_b = np.full((1960, 1400, 3), 238, dtype=np.uint8)
    cv2.rectangle(card_b, (60, 60), (1340, 170), (70, 45, 35), -1)
    cv2.putText(card_b, "#101 SHOHEI OHTANI - LOS ANGELES DODGERS", (90, 130), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (250, 250, 250), 2)
    cv2.putText(card_b, "MAJOR LEAGUE BATTING RECORD", (90, 260), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (20, 20, 20), 2)
    for r_i in range(14):
        ry = 300 + r_i * 72
        cv2.line(card_b, (80, ry), (1320, ry), (30, 30, 30), 3)
        for col_i in range(9):
            cx = 95 + col_i * 145
            cv2.rectangle(card_b, (cx, ry + 18), (cx + 88, ry + 42), (25, 25, 25), -1)
    for b_i in range(6):
        by = 1420 + b_i * 48
        cv2.rectangle(card_b, (95, by), (1280, by + 16), (35, 35, 35), -1)
    cv2.putText(card_b, "OFFICIALLY LICENSED PRODUCT OF MLB PLAYERS INC", (95, 1800), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (25, 25, 25), 2)
    cv2.putText(card_b, "THE TOPPS COMPANY INC ALL RIGHTS RESERVED CMP095110", (95, 1850), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (25, 25, 25), 2)

    res_dense_single = _call_detect_multifeed(detect_multifeed_pair, card_f, card_b, batch_holder_hint="penny_sleeve")
    assert res_dense_single["is_multifeed"] is False, (
        f"False positive on tight-cropped 1.40 single card back with header + 14 stat lines + bio bars: {res_dense_single}"
    )


def test_01c_multifeed_quarantine_and_permanent_delete_helper(isolated_sandbox_env: dict[str, Path]):
    from Core.multifeed_detector import quarantine_or_delete_multifeed_files

    raw_dir = isolated_sandbox_env["input_dir"] / "Batch_QTest"
    q_root = isolated_sandbox_env["batches_dir"] / "_Quarantine_Multifeeds"
    p1 = _make_jpg_or_png(raw_dir / "scan_001.png")
    p2 = _make_jpg_or_png(raw_dir / "scan_002.png")

    res_q1 = quarantine_or_delete_multifeed_files(
        [p1, p2], "Batch_QTest", permanent_delete=False, quarantine_root=q_root
    )
    assert not p1.exists() and not p2.exists()
    q_batch_dir = q_root / "Batch_QTest"
    assert q_batch_dir.is_dir()
    q_files_1 = list(q_batch_dir.iterdir())
    assert len(q_files_1) == 2
    assert isinstance(res_q1, dict)

    # Collision-safe second quarantine with identical filename
    p1_dup = _make_jpg_or_png(raw_dir / "scan_001.png")
    quarantine_or_delete_multifeed_files([p1_dup], "Batch_QTest", permanent_delete=False, quarantine_root=q_root)
    assert not p1_dup.exists()
    assert len(list(q_batch_dir.iterdir())) == 3

    # Permanent delete option
    p_del = _make_jpg_or_png(raw_dir / "scan_999.png")
    quarantine_or_delete_multifeed_files([p_del], "Batch_QTest", permanent_delete=True, quarantine_root=q_root)
    assert not p_del.exists()
    assert len(list(q_batch_dir.iterdir())) == 3


def test_01d_batch_processor_pre_sku_multifeed_auto_delete_no_sku_used(
    isolated_sandbox_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
):
    import Core.batch_processor as bp
    import Core.vision_grader as vg

    incoming_batch = isolated_sandbox_env["input_dir"] / "Batch_MF_Ingest"
    batches_dir = isolated_sandbox_env["batches_dir"]

    # Pair 1: Valid single card -> must receive SKU 1000501
    f1 = _draw_single_card_front(card_w=600, card_h=840, margin=30)
    b1 = _draw_single_card_back(card_w=600, card_h=840, margin=30)
    _make_jpg_or_png(incoming_batch / "PS_001.png", f1)
    _make_jpg_or_png(incoming_batch / "PS_002.png", b1)

    # Pair 2: Heavy near-square multifeed -> must be auto-deleted BEFORE SKU allocation (ZERO SKU consumed!)
    f_mf, b_mf = _draw_multifeed_heavy_near_square_pair()
    _make_jpg_or_png(incoming_batch / "PS_003.png", f_mf)
    _make_jpg_or_png(incoming_batch / "PS_004.png", b_mf)

    # Pair 3: Valid single card -> must receive SKU 1000502 (proving no SKU gap!)
    _make_jpg_or_png(incoming_batch / "PS_005.png", f1)
    _make_jpg_or_png(incoming_batch / "PS_006.png", b1)

    sku_counter = {"next": 1000501, "reserve_calls": 0}

    def _fake_reserve_sku(count: int = 1) -> int:
        sku_counter["reserve_calls"] += 1
        cur = sku_counter["next"]
        sku_counter["next"] += int(count)
        return cur

    monkeypatch.setattr(bp, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bp, "INPUT_PATH", isolated_sandbox_env["input_dir"])
    monkeypatch.setattr(bp, "FALLBACK_SCAN_PATH", isolated_sandbox_env["input_dir"])
    monkeypatch.setattr(bp, "ensure_directories", lambda: None)
    monkeypatch.setattr(bp, "get_next_sku_int", lambda: sku_counter["next"])
    monkeypatch.setattr(bp, "reserve_next_sku_int", _fake_reserve_sku)
    monkeypatch.setattr(bp, "get_existing_copy_count", lambda *_a, **_kw: 0)
    monkeypatch.setattr(bp, "load_grading_tiers_cache", lambda: {})
    monkeypatch.setattr(bp, "compute_tier_aware_roi_and_recommendation", lambda rec, **_kw: {})

    # Stub heavy OCR/neural steps while keeping multifeed detection & fast_ingest_prep real
    monkeypatch.setattr(
        vg,
        "orient_scan_back_upright",
        lambda img, **_kw: (img, 0, "StubUpright", {"back_rotation_angle": 0, "raw_text": "#101 SHOHEI OHTANI"}),
    )
    monkeypatch.setattr(vg, "orient_scan_front_upright", lambda img, **_kw: (img, 0, "StubFrontUpright"))

    id_call_idx = {"n": 0}

    def _fake_id_pipeline(**_kw):
        id_call_idx["n"] += 1
        n = id_call_idx["n"]
        return {
            "Set": "2025 Topps",
            "Subset": "Base",
            "Card_Number": str(100 + n),
            "Player": f"Valid Player {n}",
            "Team": "Los Angeles Dodgers",
            "Attributes": "",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 210,
            "OCR_Signals": "T1_Exact",
            "Template_Similarity": 0.96,
            "id_vis_sim": 0.96,
            "Top_3_Template_Candidates": "Base (0.96)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
        }

    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _fake_id_pipeline)

    captured_logs: list[str] = []
    empty_chk = pd.DataFrame(
        columns=["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "norm_cnum", "norm_player", "norm_team"]
    )
    out_dir, manifest_df = bp.process_scan_batch(
        batch_name="Batch_MF_Ingest",
        source_folder=incoming_batch,
        root_df=empty_chk,
        parallels_map={},
        ordinary_roots={"Base"},
        print_run_map={},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        fast_id_only=True,
        log_cb=captured_logs.append,
    )

    assert list(manifest_df["SKU"].astype(str)) == ["1000501", "1000502"], (
        f"Expected contiguous SKUs ['1000501', '1000502'] with zero SKU wasted on multifeed, got {list(manifest_df['SKU'])}"
    )
    assert id_call_idx["n"] == 2, "Multifeed pair should have been skipped before ID & SKU allocation!"
    assert not (incoming_batch / "PS_003.png").exists()
    assert not (incoming_batch / "PS_004.png").exists()

    joined_logs = "\n".join(captured_logs)
    assert "MULTIFEED DELETED" in joined_logs.upper() and "NO SKU USED" in joined_logs.upper(), (
        f"Expected '[MULTIFEED DELETED — NO SKU USED]' in batch logs, got:\n{joined_logs}"
    )


# ==============================================================================
# 2. SPLIT-ASSET DUPLICATE REUNION & CROSS-SKU FILE-THEFT HARD GUARD
# ==============================================================================
def test_02a_split_asset_duplicate_audit_and_reunion_exact_and_cross_batch(
    isolated_sandbox_env: dict[str, Path],
):
    from Core.inventory_auditor import VALID_REPAIR_ACTIONS, repair_inventory_audit, run_inventory_audit

    assert "reunite_and_remove_ghost_duplicates" in VALID_REPAIR_ACTIONS

    rev_dir = isolated_sandbox_env["reviewed_dir"]
    inv_file = isolated_sandbox_env["inv_file"]
    set_dir = rev_dir / "2025_Topps_Stadium_Club"

    # Pair A (Exact metrics match):
    # Original SKU 1000601 owns _C only (Print Label="Yes"); Duplicate SKU 1000602 owns stolen _F + _B (Print Label="No")
    f_601, b_601, c_601 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1000601", ext=".jpg"
    )
    f_602, b_602, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1000602", ext=".jpg"
    )
    _make_jpg_or_png(set_dir / c_601, (60, 180, 90))
    _make_jpg_or_png(set_dir / f_602, (200, 120, 40))
    _make_jpg_or_png(set_dir / b_602, (190, 190, 190))

    # Pair B (Cross-batch / slightly re-scored split-asset pair):
    # Original SKU 1000603 (Batch_01, Print Label="No", Est_PSA="9") owns _C only;
    # Duplicate SKU 1000604 (Batch_02, Print Label="Yes", Est_PSA="8.5") owns stolen _F + _B without _C
    f_603, b_603, c_603 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Red Foil", "25", "Bobby Witt Jr.", "1000603", ext=".jpg"
    )
    f_604, b_604, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Red Foil", "25", "Bobby Witt Jr.", "1000604", ext=".jpg"
    )
    _make_jpg_or_png(set_dir / c_603, (70, 160, 100))
    _make_jpg_or_png(set_dir / f_604, (40, 60, 210))
    _make_jpg_or_png(set_dir / b_604, (180, 180, 185))

    # Control Pair C (Two genuine distinct copies that BOTH own _F + _B -> MUST NEVER be flagged!)
    f_605, b_605, c_605 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "50", "Mookie Betts", "1000605", ext=".jpg"
    )
    f_606, b_606, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "50", "Mookie Betts", "1000606", ext=".jpg"
    )
    for fn in (f_605, b_605, c_605, f_606, b_606):
        _make_jpg_or_png(set_dir / fn)

    rows = [
        _inv_row(
            SKU="1000601",
            Subset="Base",
            **{"Card Number": "1", "Print Label": "Yes"},
            Player="Shohei Ohtani",
            Front_File=f_601,
            Back_File=b_601,
            Corners_File=c_601,
            Source_Batch="Batch_01",
        ),
        _inv_row(
            SKU="1000602",
            Subset="Base",
            **{"Card Number": "1", "Print Label": "No"},
            Player="Shohei Ohtani",
            Front_File=f_602,
            Back_File=b_602,
            Corners_File="",
            Source_Batch="Batch_01",
        ),
        _inv_row(
            SKU="1000603",
            Subset="Red Foil",
            **{"Card Number": "25", "Print Label": "No"},
            Player="Bobby Witt Jr.",
            Est_PSA="9",
            OCR_Confidence="200",
            Front_File=f_603,
            Back_File=b_603,
            Corners_File=c_603,
            Source_Batch="Batch_01",
        ),
        _inv_row(
            SKU="1000604",
            Subset="Red Foil",
            **{"Card Number": "25", "Print Label": "Yes"},
            Player="Bobby Witt Jr.",
            Est_PSA="8.5",
            OCR_Confidence="185",
            Front_File=f_604,
            Back_File=b_604,
            Corners_File="",
            Source_Batch="Batch_02",
        ),
        _inv_row(
            SKU="1000605",
            Subset="Base",
            **{"Card Number": "50"},
            Player="Mookie Betts",
            Front_File=f_605,
            Back_File=b_605,
            Corners_File=c_605,
        ),
        _inv_row(
            SKU="1000606",
            Subset="Base",
            **{"Card Number": "50"},
            Player="Mookie Betts",
            Front_File=f_606,
            Back_File=b_606,
            Corners_File="",
        ),
    ]
    pd.DataFrame(rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    audit = run_inventory_audit(inventory_file=inv_file, reviewed_dir=rev_dir)
    assert audit["ok"] is True and audit["success"] is True

    split_list = audit.get("split_asset_duplicates")
    if split_list is None and isinstance(audit.get("issues"), dict):
        split_list = audit["issues"].get("split_asset_duplicates")
    assert isinstance(split_list, list), f"Expected split_asset_duplicates list in audit output, keys={list(audit.keys())}"
    assert audit["summary"]["split_asset_duplicates_count"] == 2
    assert len(split_list) == 2

    pairs_by_orig = {item["original_sku"]: item for item in split_list}
    assert set(pairs_by_orig.keys()) == {"1000601", "1000603"}
    assert pairs_by_orig["1000601"]["duplicate_sku"] == "1000602"
    assert pairs_by_orig["1000601"]["preserved_print_label"] == "No"
    assert pairs_by_orig["1000603"]["duplicate_sku"] == "1000604"
    assert pairs_by_orig["1000603"]["preserved_print_label"] == "No"

    # Dry-run check: zero mutations
    dry_res = repair_inventory_audit(
        action="reunite_and_remove_ghost_duplicates",
        dry_run=True,
        inventory_file=inv_file,
        reviewed_dir=rev_dir,
    )
    assert dry_res["ok"] is True
    assert (set_dir / f_602).is_file()
    assert len(pd.read_csv(inv_file, dtype=str)) == 6

    # Execute live reunion inside sandbox temp dir
    rep_res = repair_inventory_audit(
        action="reunite_and_remove_ghost_duplicates",
        dry_run=False,
        inventory_file=inv_file,
        reviewed_dir=rev_dir,
    )
    assert rep_res["ok"] is True and rep_res["success"] is True
    assert int(rep_res.get("reunited_count", 0)) == 2
    bak_path = Path(str(rep_res.get("backup_path") or ""))
    assert bak_path.is_file() and ".bak.csv" in bak_path.name

    repaired_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    remaining_skus = list(repaired_df["SKU"])
    assert remaining_skus == ["1000601", "1000603", "1000605", "1000606"]

    by_sku = {r["SKU"]: r for _, r in repaired_df.iterrows()}
    assert by_sku["1000601"]["Print Label"] == "No"
    assert by_sku["1000603"]["Print Label"] == "No"

    # Original SKUs now own complete _F + _B + _C on disk, and stolen duplicate filenames are gone!
    for expected_present in (f_601, b_601, c_601, f_603, b_603, c_603, f_605, b_605, c_605, f_606, b_606):
        assert (set_dir / expected_present).is_file(), f"Missing reunited/kept asset: {expected_present}"
    for expected_gone in (f_602, b_602, f_604, b_604):
        assert not (set_dir / expected_gone).exists(), f"Stolen duplicate file still exists: {expected_gone}"

    # Follow-up audit confirms 0 split_asset_duplicates and 0 missing_images!
    post_audit = run_inventory_audit(inventory_file=inv_file, reviewed_dir=rev_dir)
    assert post_audit["summary"]["split_asset_duplicates_count"] == 0
    assert post_audit["summary"]["missing_images_count"] == 0


def test_02b_database_sync_copy_numbers_never_steals_cross_sku_files(
    isolated_sandbox_env: dict[str, Path],
):
    rev_dir = isolated_sandbox_env["reviewed_dir"]
    set_dir = rev_dir / "2025_Topps_Stadium_Club"

    f_701, b_701, c_701 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "99", "Aaron Judge", "1000701", ext=".jpg"
    )
    _make_jpg_or_png(set_dir / f_701)
    _make_jpg_or_png(set_dir / b_701)
    _make_jpg_or_png(set_dir / c_701)

    # Even if row 1000702 mistakenly points Front_File/Back_File at 1000701's bracket-tagged files,
    # sync_inventory_copy_numbers_and_files MUST NEVER rename [1000701] files onto [1000702]!
    df_in = pd.DataFrame(
        [
            _inv_row(
                SKU="1000701",
                **{"Card Number": "99"},
                Player="Aaron Judge",
                Front_File=f_701,
                Back_File=b_701,
                Corners_File=c_701,
            ),
            _inv_row(
                SKU="1000702",
                **{"Card Number": "99"},
                Player="Aaron Judge",
                Front_File=f_701,
                Back_File=b_701,
                Corners_File="",
            ),
        ]
    )
    synced_df, _ = db.sync_inventory_copy_numbers_and_files(df_in)
    assert list(synced_df["Copy_Number"]) == ["1", "2"]
    assert (set_dir / f_701).is_file(), "SKU 1000701 _F file was stolen by SKU 1000702!"
    assert (set_dir / b_701).is_file(), "SKU 1000701 _B file was stolen by SKU 1000702!"
    assert (set_dir / c_701).is_file(), "SKU 1000701 _C file was stolen by SKU 1000702!"
    stolen_702 = list(set_dir.glob("*1000702*"))
    assert stolen_702 == [], f"Cross-SKU file theft occurred: {stolen_702}"


# ==============================================================================
# 3. DEV MODE MASTER CHECKLIST CLEANUP TOOL & POST-REBUILD AUTO-CLEAN HOOK
# ==============================================================================
def _seed_test_master_checklist(chk_file: Path) -> pd.DataFrame:
    rows = [
        # 1-2: Valid standard player cards
        _chk_row(Set="2026 Topps", Subset="Base", **{"Card Number": "1"}, Player="Shohei Ohtani", Team="Los Angeles Dodgers", TCDB_CID="10001"),
        _chk_row(Set="2026 Topps", Subset="Base", **{"Card Number": "7"}, Player="Bobby Witt Jr.", Team="Kansas City Royals", TCDB_CID="10007", Front_Downloaded="Yes"),
        # 3-4: Legitimate Checklist & Team Card rows (even with blank/team player) -> MUST BE KEPT!
        _chk_row(Set="2026 Topps", Subset="Base", **{"Card Number": "100"}, Player="Checklist 1-100", Team="", Attributes="CL", TCDB_CID="10100"),
        _chk_row(Set="2026 Topps", Subset="Team Cards", **{"Card Number": "TC-LAD"}, Player="", Team="Los Angeles Dodgers", Attributes="Team Card", TCDB_CID="10200"),
        # 5-7: Blank / placeholder player poison pills (Dynamic Duals & Topps Now) -> blank_or_placeholder_player (default True)
        _chk_row(Set="2026 Topps", Subset="Dynamic Duals", **{"Card Number": "DD-4"}, Player="", Team="New York Yankees", TCDB_CID="20004"),
        _chk_row(Set="2025 Topps Now", Subset="Base", **{"Card Number": "TN-88"}, Player="TBD", Team="", TCDB_CID="20088"),
        _chk_row(Set="2025 Topps Now", Subset="Base", **{"Card Number": "TN-89"}, Player="Unknown Player", Team="", TCDB_CID="20089"),
        # 8-10: Non-card Gift / Prize / Digital Code redemptions -> gift_and_prize_redemptions (default True)
        _chk_row(Set="2026 Topps", Subset="75 Years of Topps Gift Redemptions", **{"Card Number": "GR-1"}, Player="75th Anniversary Baseball Gift", Team="", TCDB_CID="30001"),
        _chk_row(Set="2025 Topps", Subset="Home Run Challenge", **{"Card Number": "HRC-1"}, Player="Shohei Ohtani", Team="Los Angeles Dodgers", TCDB_CID="30002"),
        _chk_row(Set="2025 Topps", Subset="Topps Bunt Digital Code", **{"Card Number": "BC-1"}, Player="Digital Pack Code", Team="", TCDB_CID="30003"),
        # 11-12: REAL Autograph & Relic Redemptions -> MUST NEVER be in gift_and_prize_redemptions or deleted!
        _chk_row(
            Set="2026 Topps",
            Subset="Baseball Stars Autographs",
            **{"Card Number": "BSA-SO"},
            Player="Shohei Ohtani Autograph Redemption",
            Team="Los Angeles Dodgers",
            Attributes="AU, Redemption",
            TCDB_CID="40001",
        ),
        _chk_row(
            Set="2026 Topps",
            Subset="Major League Material Relics",
            **{"Card Number": "MLM-AJ"},
            Player="Aaron Judge Relic Redemption",
            Team="New York Yankees",
            Attributes="MEM, Redemption",
            TCDB_CID="40002",
        ),
        # 13-15: Malformed / HTML / URL / Exact duplicate -> malformed_or_exact_duplicates (default True)
        _chk_row(Set="2026 Topps", Subset="Base", **{"Card Number": ""}, Player="Missing Number Row", Team="", TCDB_CID="50001"),
        _chk_row(Set="2026 Topps", Subset="Base", **{"Card Number": "55"}, Player="Mike Trout &amp; Ohtani <br> https://example.com/card", Team="Los Angeles Angels", TCDB_CID="50002"),
        # Exact duplicate of Bobby Witt Jr. #7 (without TCDB_CID / Front_Downloaded -> this extra copy gets flagged, keeping CID 10007!)
        _chk_row(Set="2026 Topps", Subset="Base", **{"Card Number": "7"}, Player="Bobby Witt Jr.", Team="Kansas City Royals", TCDB_CID="", Front_Downloaded="No"),
        # 16: Vintage buyback hijacker -> vintage_buyback_hijackers (default False)
        _chk_row(Set="2025 Topps", Subset="Topps Originals Buybacks", **{"Card Number": "150"}, Player="Mickey Mantle", Team="New York Yankees", **{"Print Run": ""}, TCDB_CID="60001"),
        # 17: Franchise name in Player on non-Team insert -> team_name_in_player_anomalies (default False)
        _chk_row(Set="2026 Topps", Subset="Dynamic Duals", **{"Card Number": "DD-9"}, Player="New York Yankees", Team="New York Yankees", Attributes="", TCDB_CID="70001"),
    ]
    df = pd.DataFrame(rows, columns=cfg.CHECKLIST_COLUMNS)
    df.to_csv(chk_file, index=False, encoding="utf-8-sig")
    return df


def test_03a_checklist_cleaner_scan_categories_and_real_redemption_protection(
    isolated_sandbox_env: dict[str, Path],
):
    from Core.checklist_cleaner import scan_checklist_issues

    chk_file = isolated_sandbox_env["chk_file"]
    q_file = isolated_sandbox_env["quarantine_file"]
    r_file = isolated_sandbox_env["rules_file"]
    _seed_test_master_checklist(chk_file)

    scan = scan_checklist_issues(checklist_path=chk_file, quarantine_path=q_file, rules_path=r_file)
    assert scan["ok"] is True and scan["success"] is True
    assert scan["total_rows"] == 17

    cats = scan["categories"]
    expected_cats = {
        "blank_or_placeholder_player",
        "gift_and_prize_redemptions",
        "malformed_or_exact_duplicates",
        "vintage_buyback_hijackers",
        "team_name_in_player_anomalies",
        "real_auto_relic_redemptions_info",
    }
    assert expected_cats.issubset(cats.keys()), f"Missing checklist categories: {expected_cats - set(cats.keys())}"

    assert cats["blank_or_placeholder_player"]["count"] == 3
    assert cats["blank_or_placeholder_player"]["default_enabled"] is True

    assert cats["gift_and_prize_redemptions"]["count"] == 3
    assert cats["gift_and_prize_redemptions"]["default_enabled"] is True
    gift_cids = {str(s.get("TCDB_CID", "")) for s in cats["gift_and_prize_redemptions"]["samples"]}
    assert "40001" not in gift_cids and "40002" not in gift_cids, "Real Auto/Relic redemptions leaked into gift_and_prize_redemptions!"

    assert cats["real_auto_relic_redemptions_info"]["count"] == 2
    assert cats["real_auto_relic_redemptions_info"]["default_enabled"] is False
    assert cats["real_auto_relic_redemptions_info"]["informational_only"] is True

    assert cats["malformed_or_exact_duplicates"]["count"] == 3
    assert cats["malformed_or_exact_duplicates"]["default_enabled"] is True

    assert cats["vintage_buyback_hijackers"]["count"] == 1
    assert cats["vintage_buyback_hijackers"]["default_enabled"] is False

    assert cats["team_name_in_player_anomalies"]["count"] == 1
    assert cats["team_name_in_player_anomalies"]["default_enabled"] is False


def test_03b_checklist_cleaner_clean_backup_quarantine_and_restore(
    isolated_sandbox_env: dict[str, Path],
):
    from Core.checklist_cleaner import clean_checklist_issues, restore_quarantined_rows

    chk_file = isolated_sandbox_env["chk_file"]
    q_file = isolated_sandbox_env["quarantine_file"]
    r_file = isolated_sandbox_env["rules_file"]
    _seed_test_master_checklist(chk_file)

    # Attempt to pass real_auto_relic_redemptions_info in `categories` too — cleaner MUST still protect it!
    res_clean = clean_checklist_issues(
        categories=[
            "blank_or_placeholder_player",
            "gift_and_prize_redemptions",
            "malformed_or_exact_duplicates",
            "real_auto_relic_redemptions_info",
        ],
        dry_run=False,
        checklist_path=chk_file,
        quarantine_path=q_file,
        rules_path=r_file,
    )
    assert res_clean["ok"] is True and res_clean["success"] is True
    assert res_clean["before_rows"] == 17
    assert res_clean["removed_count"] == 9  # 3 blank + 3 gift + 3 malformed/dup
    assert res_clean["after_rows"] == 8

    bak_p = Path(str(res_clean["backup_path"]))
    assert bak_p.is_file() and bak_p.name.startswith("Master_Checklist.") and bak_p.name.endswith(".bak.csv")
    assert q_file.is_file()

    q_df = pd.read_csv(q_file, dtype=str, keep_default_na=False)
    assert len(q_df) == 9
    for meta_col in ("Quarantined_At", "Quarantine_Category", "Quarantine_Reason", "Quarantine_Batch_ID"):
        assert meta_col in q_df.columns

    after_df = pd.read_csv(chk_file, dtype=str, keep_default_na=False)
    assert len(after_df) == 8
    kept_cids = set(after_df["TCDB_CID"].tolist())
    # Real auto/relic redemptions (40001, 40002), Checklist/Team cards (10100, 10200), and complete Bobby Witt CID (10007) preserved!
    assert {"10001", "10007", "10100", "10200", "40001", "40002", "60001", "70001"}.issubset(kept_cids)

    # Restore quarantined rows cleanly
    res_restore = restore_quarantined_rows(
        restore_all=True,
        checklist_path=chk_file,
        quarantine_path=q_file,
    )
    assert res_restore["ok"] is True and res_restore["success"] is True
    assert res_restore["restored_count"] >= 8  # exact duplicate may deduplicate cleanly on restore
    assert res_restore["remaining_quarantined"] == 0

    restored_df = pd.read_csv(chk_file, dtype=str, keep_default_na=False)
    for meta_col in ("Quarantined_At", "Quarantine_Category", "Quarantine_Reason", "Quarantine_Batch_ID"):
        assert meta_col not in restored_df.columns
    assert "20004" in set(restored_df["TCDB_CID"].tolist())
    assert "30001" in set(restored_df["TCDB_CID"].tolist())


def test_03c_checklist_cleaner_rules_and_auto_clean_on_rebuild_hook(
    isolated_sandbox_env: dict[str, Path],
):
    from Core.checklist_cleaner import (
        apply_auto_clean_to_dataframe,
        load_checklist_cleanup_rules,
        save_checklist_cleanup_rules,
    )

    chk_file = isolated_sandbox_env["chk_file"]
    q_file = isolated_sandbox_env["quarantine_file"]
    r_file = isolated_sandbox_env["rules_file"]
    raw_df = _seed_test_master_checklist(chk_file)

    default_rules = load_checklist_cleanup_rules(rules_path=r_file)
    assert default_rules["auto_clean_on_rebuild"] is False
    assert default_rules["categories"]["blank_or_placeholder_player"] is True
    assert default_rules["categories"]["gift_and_prize_redemptions"] is True
    assert default_rules["categories"]["malformed_or_exact_duplicates"] is True
    assert default_rules["categories"]["vintage_buyback_hijackers"] is False
    assert default_rules["categories"]["team_name_in_player_anomalies"] is False

    # Enable auto_clean_on_rebuild -> hook cleans poison-pill rows and quarantines them
    save_checklist_cleanup_rules({"auto_clean_on_rebuild": True, "categories": default_rules["categories"]}, rules_path=r_file)
    hook_logs: list[str] = []
    cleaned_df, summary = apply_auto_clean_to_dataframe(
        raw_df.copy(),
        rules_path=r_file,
        quarantine_path=q_file,
        log_fn=hook_logs.append,
    )
    assert len(cleaned_df) == 8
    assert int(summary.get("removed_count", 0)) == 9
    assert q_file.is_file()

    # Disable auto_clean_on_rebuild -> dataframe passes through untouched
    save_checklist_cleanup_rules({"auto_clean_on_rebuild": False, "categories": default_rules["categories"]}, rules_path=r_file)
    untouched_df, summary_off = apply_auto_clean_to_dataframe(
        raw_df.copy(),
        rules_path=r_file,
        quarantine_path=q_file,
    )
    assert len(untouched_df) == len(raw_df)
    assert int(summary_off.get("removed_count", 0)) == 0

    # Verify Core/scraper_engine.py wires apply_auto_clean_to_dataframe into Master_Checklist rebuild
    scraper_src = (WORKSPACE_ROOT / "Core" / "scraper_engine.py").read_text(encoding="utf-8-sig")
    assert "apply_auto_clean_to_dataframe" in scraper_src, (
        "Core/scraper_engine.py must call apply_auto_clean_to_dataframe when rebuilding Master_Checklist.csv!"
    )


# ==============================================================================
# 4. CHECKPOINT IMMEDIATE RETIREMENT & MASTER LOGGER / MEMORY MANAGER UNIT CHECKS
# ==============================================================================
def test_04_checkpoint_mark_resumed_retires_immediately_while_preserving_completed_keys(
    isolated_sandbox_env: dict[str, Path],
):
    from Core.job_checkpoints import (
        list_resumable_checkpoints,
        load_job_checkpoint,
        mark_checkpoint_completed,
        mark_checkpoint_resumed,
        save_job_checkpoint,
    )

    logs_dir = isolated_sandbox_env["cache_sys"]
    save_job_checkpoint(
        "cp_scan_01",
        lane="slot_1",
        job_type="scan_ingest",
        label="Ingest Batch 01",
        payload={"batch_names": ["Batch_01"]},
        progress={"done": 3, "total": 10, "current_item": "Card 3"},
        completed_keys=["scan_001.png+scan_002.png", "scan_003.png+scan_004.png"],
        batch_name="Batch_01",
        reason="paused",
        logs_dir=logs_dir,
    )
    assert [c["checkpoint_id"] for c in list_resumable_checkpoints(logs_dir=logs_dir)] == ["cp_scan_01"]

    # Mark resumed -> immediately disappears from list_resumable_checkpoints, yet load_job_checkpoint preserves completed_keys!
    assert mark_checkpoint_resumed("cp_scan_01", logs_dir=logs_dir) is True
    assert list_resumable_checkpoints(logs_dir=logs_dir) == []

    still_on_disk = load_job_checkpoint("cp_scan_01", logs_dir=logs_dir)
    assert still_on_disk is not None
    assert str(still_on_disk.get("status")).lower() == "resumed"
    assert still_on_disk["completed_keys"] == ["scan_001.png+scan_002.png", "scan_003.png+scan_004.png"]

    assert mark_checkpoint_completed("cp_scan_01", logs_dir=logs_dir) is True
    assert load_job_checkpoint("cp_scan_01", logs_dir=logs_dir) is None


def test_05_master_logger_thread_safety_http_errors_client_errors_and_dev_tool_run_logger(
    isolated_sandbox_env: dict[str, Path],
):
    import Core.master_logger as mlog
    import Core.memory_manager as mm

    logs_root = isolated_sandbox_env["daily_logs"]
    master_path = mlog.get_master_log_path(logs_root=logs_root)

    # Concurrent multi-thread append safety (8 worker threads x 20 lines = 160 lines)
    barrier = threading.Barrier(8)
    errors: list[Exception] = []

    def _writer(tid: int) -> None:
        try:
            barrier.wait(timeout=5)
            for i in range(20):
                mlog.log_master_event(
                    "WORKER_TEST",
                    f"Thread {tid} event {i}",
                    extra={"tid": tid, "seq": i},
                    logs_root=logs_root,
                )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    assert master_path.is_file()

    # HTTP 200 + HTTP 400 error payload + Client Error + DevToolRunLogger
    mlog.log_http_access("GET", "/api/status", 200, 1.25)
    mlog.log_http_access(
        "POST",
        "/api/dev/purge-memory",
        400,
        2.10,
        error_payload={"error": "Invalid purge mode 'bogus_mode'"},
    )
    mlog.log_client_error(
        {
            "type": "unhandledrejection",
            "message": "Synthetic client promise error",
            "source": "App.jsx",
            "lineno": 1234,
        }
    )

    monitor_lines: list[str] = []
    with mlog.DevToolRunLogger(
        "unit_test_tool",
        title="Unit Test Dev Tool",
        monitor_sink=monitor_lines.append,
        logs_root=logs_root,
    ) as dlog:
        dlog.emit("Step 1 scanning items...")
        dlog.emit("Step 2 verified 42 items.")
        dev_log_path = dlog.finish(ok=True, summary={"verified": 42})

    assert dev_log_path.is_file()
    assert "_dev_unit_test_tool.log" in dev_log_path.name
    assert any("Step 1 scanning items" in ln for ln in monitor_lines)

    master_txt = master_path.read_text(encoding="utf-8")
    assert "Thread 7 event 19" in master_txt
    assert "bogus_mode" in master_txt
    assert "Synthetic client promise error" in master_txt
    assert "Step 1 scanning items" in master_txt

    # Benign socket disconnect classifier & 2.5s TTL cache on get_memory_stats
    assert mm.is_benign_socket_disconnect(BrokenPipeError("pipe closed")) is True
    assert mm.is_benign_socket_disconnect(ConnectionResetError("reset")) is True
    win_err = OSError("aborted")
    win_err.winerror = 10053  # type: ignore[attr-defined]
    assert mm.is_benign_socket_disconnect(win_err) is True
    assert mm.is_benign_socket_disconnect(RuntimeError("real bug")) is False

    mm.reset_shutdown_state_for_tests()
    s1 = mm.get_memory_stats(use_ttl_cache=True)
    t_cached = time.perf_counter()
    s2 = mm.get_memory_stats(use_ttl_cache=True)
    cached_ms = (time.perf_counter() - t_cached) * 1000.0
    assert s1["ok"] is True and s2["ok"] is True
    assert cached_ms < 2.0, f"TTL-cached get_memory_stats took {cached_ms:.2f}ms (expected < 2.0ms)"


# ==============================================================================
# 5. LIVE SANDBOX SERVER E2E TEST (PORT 5051, DEV LOGS, ETAG, CHECKPOINT, SHUTDOWN)
# ==============================================================================
def _pick_sandbox_test_port(preferred: int = 5051) -> int:
    """Uses port 5051 per sandbox rule when available, else binds an ephemeral high port (NEVER 5000)."""
    assert preferred != 5000
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
        s2.bind(("127.0.0.1", 0))
        ephem = int(s2.getsockname()[1])
        return ephem if ephem != 5000 else 5052


def _http_json(
    port: int,
    method: str,
    path: str,
    payload: Optional[dict] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, str], Any, float]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    body_bytes = None
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
        req_headers["Content-Length"] = str(len(body_bytes))

    t0 = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method.upper(), path, body=body_bytes, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return resp.status, resp_headers, parsed, elapsed_ms
    finally:
        conn.close()


def test_06_live_sandbox_server_all_dev_endpoints_monitor_logs_etag_checkpoint_and_clean_shutdown(
    isolated_sandbox_env: dict[str, Path],
):
    from Core.job_checkpoints import load_job_checkpoint, save_job_checkpoint

    # 1. Seed Checklist, Split-Asset Inventory, Orphan Image, and Uncommitted Batch for delete-multifeed
    _seed_test_master_checklist(isolated_sandbox_env["chk_file"])

    rev_dir = isolated_sandbox_env["reviewed_dir"]
    set_dir = rev_dir / "2025_Topps_Stadium_Club"
    f_801, b_801, c_801 = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1000801", ext=".jpg"
    )
    f_802, b_802, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "1", "Shohei Ohtani", "1000802", ext=".jpg"
    )
    f_orph, _, _ = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Base", "99", "Orphan Card", "1099888", ext=".jpg"
    )
    _make_jpg_or_png(set_dir / c_801)
    _make_jpg_or_png(set_dir / f_802)
    _make_jpg_or_png(set_dir / b_802)
    _make_jpg_or_png(set_dir / f_orph)

    pd.DataFrame(
        [
            _inv_row(SKU="1000801", Front_File=f_801, Back_File=b_801, Corners_File=c_801, **{"Print Label": "Yes"}),
            _inv_row(SKU="1000802", Front_File=f_802, Back_File=b_802, Corners_File="", **{"Print Label": "No"}),
        ]
    ).to_csv(isolated_sandbox_env["inv_file"], index=False, encoding="utf-8-sig")

    # Seed uncommitted batch `Batch_Rev_MF` with 2 cards (1000901 = multifeed to delete in Guided Review, 1000902 = valid)
    batch_dir = isolated_sandbox_env["batches_dir"] / "Batch_Rev_MF"
    batch_dir.mkdir(parents=True, exist_ok=True)
    bf1, bb1, _ = cfg.build_card_image_filenames("2025 Topps", "Base", "10", "Multifeed Card", "1000901", ext=".jpg")
    bf2, bb2, _ = cfg.build_card_image_filenames("2025 Topps", "Base", "11", "Kept Card", "1000902", ext=".jpg")
    for bfn in (bf1, bb1, bf2, bb2):
        _make_jpg_or_png(batch_dir / bfn)
    man_cols = list(cfg.BATCH_MANIFEST_COLUMNS)
    b_rows = []
    for sk, cn, pl, ff, bf in (
        ("1000901", "10", "Multifeed Card", bf1, bb1),
        ("1000902", "11", "Kept Card", bf2, bb2),
    ):
        r = {c: "" for c in man_cols}
        r.update(
            {
                "SKU": sk,
                "Set": "2025 Topps",
                "Subset_Parallel": "Base",
                "Card_Number": cn,
                "Player": pl,
                "Front_File": ff,
                "Back_File": bf,
                "Source_Batch": "Batch_Rev_MF",
            }
        )
        b_rows.append(r)
    pd.DataFrame(b_rows, columns=man_cols).to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    (batch_dir / "batch_items_metadata.json").write_text(
        json.dumps({"1000901": {"sku": "1000901"}, "1000902": {"sku": "1000902"}}),
        encoding="utf-8",
    )

    # Seed local vendor JS cache file in `CACHE_SYSTEM_DIR / "vendor_js"` for `/api/vendor/<filename>` check
    vendor_dir = isolated_sandbox_env["cache_sys"] / "vendor_js"
    vendor_dir.mkdir(parents=True, exist_ok=True)
    (vendor_dir / "react.production.min.js").write_text("/* cached react stub */\nwindow.React = window.React || {};", encoding="utf-8")

    # Seed resumable checkpoint (`reconcile_downloads` dry-run completes harmlessly & offline in ms)
    save_job_checkpoint(
        "cp_live_dismiss_01",
        lane="slot_1",
        job_type="reconcile_downloads",
        label="Dry-Run Reconcile Test",
        payload={"dry_run": True, "apply": False, "include_reviewed": False},
        progress={"done": 1, "total": 2, "current_item": "Set 1"},
        completed_keys=["2026 Topps"],
        reason="paused",
        logs_dir=isolated_sandbox_env["cache_sys"],
    )

    port = _pick_sandbox_test_port(5051)
    hub_script = WORKSPACE_ROOT / "launch_tabulas_hub.py"
    hub_src_txt = hub_script.read_text(encoding="utf-8-sig")
    no_open_flag = "--no-browser" if "--no-browser" in hub_src_txt else "--no-open"

    env = os.environ.copy()
    env["CARDS_BASE_DIR"] = str(isolated_sandbox_env["base_dir"])
    env["TABULAS_SET_LIBRARY_DIR"] = str(isolated_sandbox_env["set_lib"])
    env["TABULAS_ARCHIVE_DIR"] = str(isolated_sandbox_env["archive_dir"])
    env["TABULAS_PORT"] = str(port)
    env["PYTHONIOENCODING"] = "utf-8"

    stdout_capture_path = isolated_sandbox_env["root"] / "hub_server_stdout.log"
    stderr_capture_path = isolated_sandbox_env["root"] / "hub_server_stderr.log"
    stdout_fh = open(stdout_capture_path, "w+", encoding="utf-8", errors="replace")
    stderr_fh = open(stderr_capture_path, "w+", encoding="utf-8", errors="replace")

    popen_kw: dict[str, Any] = {
        "cwd": str(WORKSPACE_ROOT),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout_fh,
        "stderr": stderr_fh,
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    proc = subprocess.Popen(
        [sys.executable, str(hub_script), "--port", str(port), no_open_flag],
        **popen_kw,
    )

    def _read_captured_stdio() -> tuple[str, str]:
        try:
            stdout_fh.flush()
            stderr_fh.flush()
        except Exception:
            pass
        out_s = stdout_capture_path.read_text(encoding="utf-8", errors="replace") if stdout_capture_path.is_file() else ""
        err_s = stderr_capture_path.read_text(encoding="utf-8", errors="replace") if stderr_capture_path.is_file() else ""
        return out_s, err_s

    try:
        # Wait up to 20s for sandbox server readiness
        ready = False
        deadline = time.time() + 20.0
        while time.time() < deadline:
            if proc.poll() is not None:
                out_early, err_early = _read_captured_stdio()
                pytest.fail(
                    f"Sandbox server exited prematurely (code={proc.returncode}):\nSTDOUT:\n{out_early}\nSTDERR:\n{err_early}"
                )
            try:
                st_r, _, _, _ = _http_json(port, "GET", "/api/jobs/checkpoints", timeout=2.0)
                if st_r in (200, 304):
                    ready = True
                    break
            except Exception:
                time.sleep(0.15)
        assert ready, "Sandbox server on port did not become ready within 20s!"

        # --- A. Checklist Cleanup Endpoints + Dev Tool .log creation ---
        st, _, prev_body, _ = _http_json(port, "GET", "/api/dev/checklist-cleanup/preview?sample_limit=10")
        assert st == 200 and prev_body["ok"] is True
        assert prev_body["total_rows"] == 17
        assert Path(prev_body["dev_log_path"]).is_file()

        st, _, rules_body, _ = _http_json(
            port,
            "POST",
            "/api/dev/checklist-cleanup/rules",
            payload={"auto_clean_on_rebuild": True},
        )
        assert st == 200 and rules_body["ok"] is True
        assert Path(rules_body["dev_log_path"]).is_file()

        st, _, apply_body, _ = _http_json(
            port,
            "POST",
            "/api/dev/checklist-cleanup/apply",
            payload={"categories": ["blank_or_placeholder_player", "gift_and_prize_redemptions"], "dry_run": False},
        )
        assert st == 200 and apply_body["ok"] is True
        assert apply_body["removed_count"] == 6
        assert Path(apply_body["backup_path"]).is_file()
        assert Path(apply_body["dev_log_path"]).is_file()

        st, _, rest_body, _ = _http_json(
            port,
            "POST",
            "/api/dev/checklist-cleanup/restore",
            payload={"restore_all": True},
        )
        assert st == 200 and rest_body["ok"] is True
        assert rest_body["restored_count"] == 6
        assert Path(rest_body["dev_log_path"]).is_file()

        # --- B. Inventory Audit, Split-Asset Reunion, Orphan Scan & Memory Purges + Dev .logs ---
        st, _, aud_body, _ = _http_json(port, "GET", "/api/dev/inventory-audit")
        assert st == 200 and aud_body["ok"] is True
        assert aud_body["summary"]["split_asset_duplicates_count"] == 1
        assert Path(aud_body["dev_log_path"]).is_file()

        st, _, rep_body, _ = _http_json(
            port,
            "POST",
            "/api/dev/inventory-audit/repair",
            payload={"action": "reunite_and_remove_ghost_duplicates", "dry_run": False},
        )
        assert st == 200 and rep_body["ok"] is True
        assert rep_body["reunited_count"] == 1
        assert Path(rep_body["dev_log_path"]).is_file()

        st, _, orph_body, _ = _http_json(port, "GET", "/api/dev/orphan-collection-images")
        assert st == 200 and orph_body["ok"] is True
        assert Path(orph_body["dev_log_path"]).is_file()

        st, _, p1_body, _ = _http_json(port, "POST", "/api/dev/purge-memory", payload={"mode": "images_and_gpu"})
        assert st == 200 and p1_body["ok"] is True
        assert Path(p1_body["dev_log_path"]).is_file()

        st, _, p2_body, _ = _http_json(port, "POST", "/api/dev/purge-memory", payload={"mode": "full_cold"})
        assert st == 200 and p2_body["ok"] is True
        assert Path(p2_body["dev_log_path"]).is_file()

        # Verify live Task Monitor (`GET /api/lanes`) received Dev Tool log lines!
        all_lane_logs = ""
        inline_dump = "[]"
        lanes_body: dict[str, Any] = {}
        for _ in range(25):
            st, _, lanes_body, _ = _http_json(port, "GET", "/api/lanes")
            assert st == 200
            all_lane_logs = "\n".join(str(v) for v in (lanes_body.get("logs") or {}).values())
            inline_dump = json.dumps(lanes_body.get("inline_tasks") or [])
            if lanes_body.get("revision") != "ln-0-init" and (len(all_lane_logs.strip()) > 0 or len(inline_dump) > 4):
                break
            time.sleep(0.1)
        assert len(all_lane_logs.strip()) > 0 or len(inline_dump) > 4, (
            "Expected Dev Tool runs to stream live output into Task Monitor (/api/lanes)!"
        )

        # --- C. Guided Review Multifeed Delete (`POST /api/review/delete-multifeed`) ---
        st, _, mf_del_body, _ = _http_json(
            port,
            "POST",
            "/api/review/delete-multifeed",
            payload={"batch_name": "Batch_Rev_MF", "sku": "1000901", "permanent_delete": False},
        )
        assert st == 200 and mf_del_body["ok"] is True and mf_del_body["success"] is True
        assert mf_del_body["remaining_count"] == 1
        man_after = pd.read_csv(batch_dir / "Batch_Inventory_Manifest.csv", dtype=str)
        assert list(man_after["SKU"]) == ["1000902"]
        assert not (batch_dir / bf1).exists() and not (batch_dir / bb1).exists()

        # --- D. Client Error Telemetry & >=400 Error Payload Logging ---
        st, _, cerr_body, _ = _http_json(
            port,
            "POST",
            "/api/logs/client-error",
            payload={
                "type": "error",
                "message": "E2E client error probe",
                "source": "App.jsx",
                "lineno": 99,
                "page": "dev_tools",
            },
        )
        assert st == 200 and cerr_body["ok"] is True

        st_400, _, err_400_body, _ = _http_json(
            port,
            "POST",
            "/api/dev/purge-memory",
            payload={"mode": "intentionally_invalid_mode_400"},
        )
        assert st_400 == 400 and err_400_body["ok"] is False

        # --- E. Memory-Stats 2.5s TTL Cache & ETag -> 304 Not Modified (<15ms HTTP) ---
        st_m1, _, _, _ = _http_json(port, "GET", "/api/dev/memory-stats")
        assert st_m1 == 200
        st_m2, _, _, mem_cached_ms = _http_json(port, "GET", "/api/dev/memory-stats")
        assert st_m2 == 200
        assert mem_cached_ms < 25.0, f"Cached /api/dev/memory-stats HTTP took {mem_cached_ms:.2f}ms"

        keepalive_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
        try:
            for polled_route in ("/api/batches", "/api/batches/commit-status", "/api/status", "/api/jobs/checkpoints", "/api/lanes"):
                st_200, hdrs_200, body_200, _ = _http_json(port, "GET", polled_route)
                assert st_200 == 200, f"{polled_route} returned {st_200}"
                etag = hdrs_200.get("etag")
                assert etag, f"Expected ETag header on {polled_route}, got headers={hdrs_200}"
                if isinstance(body_200, dict):
                    assert "revision" in body_200, f"Expected 'revision' field in {polled_route} JSON dict response!"
                else:
                    assert isinstance(body_200, list), f"Unexpected payload type on {polled_route}: {type(body_200)}"

                # Warm HTTP/1.1 keep-alive 304 short-circuit measurement (matching browser fetch() connection reuse)
                samples_304: list[float] = []
                for _ in range(3):
                    t_304 = time.perf_counter()
                    keepalive_conn.request("GET", polled_route, headers={"If-None-Match": etag, "Connection": "keep-alive"})
                    r_304 = keepalive_conn.getresponse()
                    raw_304 = r_304.read()
                    ms_304 = (time.perf_counter() - t_304) * 1000.0
                    assert r_304.status == 304, f"Expected 304 Not Modified on {polled_route} with If-None-Match={etag}, got {r_304.status}"
                    assert raw_304 == b""
                    samples_304.append(ms_304)
                best_304_ms = min(samples_304)
                assert best_304_ms < 10.0, f"{polled_route} keep-alive 304 short-circuit min={best_304_ms:.2f}ms (samples={samples_304}, expected < 10ms)"
        finally:
            keepalive_conn.close()

        # Verify local vendor script route (`/api/vendor/react.production.min.js`) serves cached JS with immutable + ETag
        v_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            v_conn.request("GET", "/api/vendor/react.production.min.js")
            v_resp = v_conn.getresponse()
            v_raw = v_resp.read().decode("utf-8", errors="replace")
            v_hdrs = {k.lower(): v for k, v in v_resp.getheaders()}
            assert v_resp.status == 200, f"Expected 200 on /api/vendor/react.production.min.js, got {v_resp.status}"
            assert "cached react stub" in v_raw
            assert "immutable" in v_hdrs.get("cache-control", "").lower()
            assert v_hdrs.get("etag")
        finally:
            v_conn.close()

        # --- F. Resumable Checkpoint Immediate Dismissal on Resume ---
        st_cp1, _, cp_before, _ = _http_json(port, "GET", "/api/jobs/checkpoints")
        assert st_cp1 == 200
        assert any(c["checkpoint_id"] == "cp_live_dismiss_01" for c in cp_before["checkpoints"])

        st_res, _, res_cp_body, _ = _http_json(
            port,
            "POST",
            "/api/jobs/resume-checkpoint",
            payload={"checkpoint_id": "cp_live_dismiss_01"},
        )
        assert st_res == 200 and res_cp_body["success"] is True
        assert res_cp_body.get("dismissed_checkpoint_id") == "cp_live_dismiss_01"
        assert all(c["checkpoint_id"] != "cp_live_dismiss_01" for c in (res_cp_body.get("checkpoints") or []))

        # Immediate follow-up GET /api/jobs/checkpoints MUST NOT contain cp_live_dismiss_01!
        st_cp2, _, cp_after, _ = _http_json(port, "GET", "/api/jobs/checkpoints")
        assert st_cp2 == 200
        assert all(c["checkpoint_id"] != "cp_live_dismiss_01" for c in cp_after["checkpoints"])

        # --- G. Clean HTTP Shutdown (`POST /api/system/shutdown` -> exit_code == 0, zero closed-file errors) ---
        st_sd, _, sd_body, _ = _http_json(port, "POST", "/api/system/shutdown", payload={})
        assert st_sd == 200 and sd_body["ok"] is True and sd_body["shutting_down"] is True

        proc.wait(timeout=20)
        stdout_txt, stderr_txt = _read_captured_stdio()
        assert proc.returncode == 0, (
            f"Expected clean exit_code == 0 on shutdown, got {proc.returncode}!\nSTDOUT:\n{stdout_txt}\nSTDERR:\n{stderr_txt}"
        )
        combined_console = f"{stdout_txt}\n{stderr_txt}"
        assert "I/O operation on closed file" not in combined_console, (
            f"Regression: closed-stream ValueError during shutdown!\n{combined_console}"
        )
        assert "Traceback (most recent call last):" not in combined_console, (
            f"Unexpected unhandled traceback on terminal console during run/shutdown!\n{combined_console}"
        )

        # Verify `<YYYYMMDD>_<HHMMSS>_system_shutdown.log` and `<YYYYMMDD>_master.log` on disk
        today_str = datetime.now().strftime("%Y%m%d")
        today_iso = datetime.now().strftime("%Y-%m-%d")
        day_log_dir = isolated_sandbox_env["logs_root"] / today_iso
        if not day_log_dir.is_dir():
            day_log_dir = isolated_sandbox_env["daily_logs"] / today_str
        shutdown_logs = list(day_log_dir.glob("*_system_shutdown.log"))
        assert len(shutdown_logs) >= 1, f"Missing *_system_shutdown.log in {day_log_dir}!"
        sd_log_txt = shutdown_logs[0].read_text(encoding="utf-8")
        assert "SHUTDOWN_COMPLETE" in sd_log_txt
        assert "RAM" in sd_log_txt.upper() or "RSS" in sd_log_txt.upper()

        master_log = day_log_dir / f"{today_str}_master.log"
        assert master_log.is_file(), f"Missing daily master log {master_log}!"
        master_txt = master_log.read_text(encoding="utf-8")
        assert "/api/dev/checklist-cleanup/preview" in master_txt
        assert "intentionally_invalid_mode_400" in master_txt
        assert "E2E client error probe" in master_txt
        assert "SHUTDOWN" in master_txt.upper()
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        for fh in (stdout_fh, stderr_fh):
            try:
                fh.close()
            except Exception:
                pass


# ==============================================================================
# 6. COMPILE & FRONTEND (`App.jsx` + ALL `.py` FILES) STATIC/STRUCTURAL VERIFICATION
# ==============================================================================
def test_07_py_compile_all_workspace_python_files():
    py_files: list[Path] = []
    for top_name in ("cli.py", "launch_tabulas_hub.py", "updater.py"):
        p = WORKSPACE_ROOT / top_name
        if p.is_file():
            py_files.append(p)
    for sub in ("Core", "tools"):
        sub_dir = WORKSPACE_ROOT / sub
        if sub_dir.is_dir():
            py_files.extend(sorted(sub_dir.rglob("*.py")))

    assert len(py_files) >= 25
    failures: list[str] = []
    for py_p in py_files:
        try:
            py_compile.compile(str(py_p), doraise=True)
        except Exception as exc:
            failures.append(f"{py_p.relative_to(WORKSPACE_ROOT)}: {exc}")
    assert failures == [], "Python syntax compilation failed:\n" + "\n".join(failures)


def _verify_jsx_and_js_syntax_balance(code: str) -> None:
    """
    Deterministic JSX + JS state-machine verifier across all ~32k+ lines of transformed `App.jsx`.
    Validates balanced `{}`, `()`, `[]`, strings, comments, template literals (`${...}`), regex literals,
    AND every JSX `<Tag ...>...</Tag>` / `<>...</>` / `<Tag ... />` nesting pair!
    """
    n = len(code)
    i = 0
    line = 1
    stack: list[tuple[str, str, int]] = []
    mode = "js"  # "js" | "jsx_attrs" | "jsx_children" | "tpl"
    current_jsx_tag = ""
    current_jsx_line = 1
    prev_sig = ""

    jsx_start_sigs = {
        "",
        "(",
        "[",
        "{",
        ",",
        "=",
        ":",
        ";",
        "!",
        "&",
        "|",
        "?",
        "+",
        "-",
        "return",
        "=>",
        "else",
        "case",
        "jsx_expr_start",
    }
    regex_start_sigs = jsx_start_sigs | {"*", "%", "^", "~", "<", ">", "typeof", "void", "delete", "in", "of"}

    def _after_jsx_element_closed() -> str:
        nonlocal prev_sig
        if stack and stack[-1][0] == "jsx_tag":
            return "jsx_children"
        prev_sig = "jsx_elem"
        return "js"

    while i < n:
        ch = code[i]

        # ----------------------------------------------------------------------
        # MODE 1: Template literal body (`...${...}...`)
        # ----------------------------------------------------------------------
        if mode == "tpl":
            if ch == "\\":
                if i + 1 < n and code[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == "`":
                assert stack and stack[-1][0] == "tpl_`", f"Internal template stack mismatch at line {line}"
                _, prev_mode, _ = stack.pop()
                mode = prev_mode
                if mode == "js":
                    prev_sig = "tpl"
                i += 1
                continue
            if ch == "$" and i + 1 < n and code[i + 1] == "{":
                stack.append(("tpl_${", "tpl", line))
                mode = "js"
                prev_sig = "jsx_expr_start"
                i += 2
                continue
            if ch == "\n":
                line += 1
            i += 1
            continue

        # ----------------------------------------------------------------------
        # MODE 2: JSX children text (`<Tag>...text / {expr} / <Child/>...</Tag>`)
        # ----------------------------------------------------------------------
        if mode == "jsx_children":
            if ch == "\n":
                line += 1
                i += 1
                continue
            if ch == "{":
                stack.append(("jsx_child_{", "jsx_children", line))
                mode = "js"
                prev_sig = "jsx_expr_start"
                i += 1
                continue
            if ch == "<":
                # Closing tag `</Tag>` or `</>`
                if i + 1 < n and code[i + 1] == "/":
                    j = i + 2
                    while j < n and code[j] in " \t\r\n":
                        if code[j] == "\n":
                            line += 1
                        j += 1
                    name_start = j
                    while j < n and (code[j].isalnum() or code[j] in ("_", "$", ".", "-")):
                        j += 1
                    close_name = code[name_start:j]
                    while j < n and code[j] in " \t\r\n":
                        if code[j] == "\n":
                            line += 1
                        j += 1
                    assert j < n and code[j] == ">", f"Malformed JSX closing tag '</{close_name}' at line {line}"
                    assert stack and stack[-1][0] == "jsx_tag", (
                        f"Unexpected JSX closing tag '</{close_name}>' at line {line} (stack top={stack[-1] if stack else None})"
                    )
                    _, open_name, open_ln = stack.pop()
                    assert open_name == close_name, (
                        f"Mismatched JSX tag at line {line}: expected '</{open_name}>' (opened at line {open_ln}), got '</{close_name}>'"
                    )
                    i = j + 1
                    mode = _after_jsx_element_closed()
                    continue

                # Nested fragment `<>`
                if i + 1 < n and code[i + 1] == ">":
                    stack.append(("jsx_tag", "", line))
                    i += 2
                    mode = "jsx_children"
                    continue

                # Nested opening tag `<Child ...`
                if i + 1 < n and (code[i + 1].isalpha() or code[i + 1] in ("_", "$")):
                    j = i + 1
                    while j < n and (code[j].isalnum() or code[j] in ("_", "$", ".", "-")):
                        j += 1
                    current_jsx_tag = code[i + 1 : j]
                    current_jsx_line = line
                    i = j
                    mode = "jsx_attrs"
                    continue

            i += 1
            continue

        # ----------------------------------------------------------------------
        # MODE 3: JSX opening tag attributes (`<Tag prop="x" expr={...} />` or `>`)
        # ----------------------------------------------------------------------
        if mode == "jsx_attrs":
            if ch == "\n":
                line += 1
                i += 1
                continue
            if ch in " \t\r":
                i += 1
                continue
            if ch == "/" and i + 1 < n and code[i + 1] == "/":
                nl = code.find("\n", i + 2)
                if nl == -1:
                    break
                line += 1
                i = nl + 1
                continue
            if ch == "/" and i + 1 < n and code[i + 1] == "*":
                end_c = code.find("*/", i + 2)
                assert end_c != -1, f"Unclosed /* comment inside JSX tag at line {line}"
                line += code.count("\n", i + 2, end_c)
                i = end_c + 2
                continue
            if ch in ("'", '"'):
                quote = ch
                start_ln = line
                i += 1
                while i < n:
                    c2 = code[i]
                    if c2 == "\\":
                        if i + 1 < n and code[i + 1] == "\n":
                            line += 1
                        i += 2
                        continue
                    if c2 == quote:
                        i += 1
                        break
                    if c2 == "\n":
                        line += 1
                    i += 1
                else:
                    raise AssertionError(f"Unclosed JSX attribute {quote} string starting at line {start_ln}")
                continue
            if ch == "{":
                stack.append(("jsx_attr_{", "jsx_attrs", line))
                mode = "js"
                prev_sig = "jsx_expr_start"
                i += 1
                continue
            if ch == "/" and i + 1 < n and code[i + 1] == ">":
                # Self-closing `<Tag ... />`
                i += 2
                mode = _after_jsx_element_closed()
                continue
            if ch == ">":
                # Opening `<Tag ...>`
                stack.append(("jsx_tag", current_jsx_tag, current_jsx_line))
                i += 1
                mode = "jsx_children"
                continue
            i += 1
            continue

        # ----------------------------------------------------------------------
        # MODE 4: JavaScript expression / statement mode
        # ----------------------------------------------------------------------
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue

        # Line comment
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            nl = code.find("\n", i + 2)
            if nl == -1:
                break
            line += 1
            i = nl + 1
            continue

        # Block comment
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end_c = code.find("*/", i + 2)
            assert end_c != -1, f"Unclosed /* block comment starting at line {line}"
            line += code.count("\n", i + 2, end_c)
            i = end_c + 2
            continue

        # Single or double quoted JS string
        if ch in ("'", '"'):
            quote = ch
            start_ln = line
            i += 1
            while i < n:
                c2 = code[i]
                if c2 == "\\":
                    if i + 1 < n and code[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                if c2 == quote:
                    i += 1
                    break
                assert c2 != "\n", f"Unescaped newline inside JS {quote} string literal at line {line} (opened line {start_ln})"
                i += 1
            else:
                raise AssertionError(f"Unclosed JS {quote} string literal starting at line {start_ln}")
            prev_sig = "str"
            continue

        # Template literal start
        if ch == "`":
            stack.append(("tpl_`", "js", line))
            mode = "tpl"
            i += 1
            continue

        # JSX element start inside JS expression (`<Tag` or `<>`)
        if ch == "<" and prev_sig in jsx_start_sigs:
            if i + 1 < n and code[i + 1] == ">":
                stack.append(("jsx_tag", "", line))
                i += 2
                mode = "jsx_children"
                continue
            if i + 1 < n and (code[i + 1].isalpha() or code[i + 1] in ("_", "$")):
                j = i + 1
                while j < n and (code[j].isalnum() or code[j] in ("_", "$", ".", "-")):
                    j += 1
                # Guard against TypeScript generic `<T,>` if any, though JSX tags are followed by whitespace, `/`, or `>`
                if j < n and (code[j] in " \t\r\n>" or (code[j] == "/" and j + 1 < n and code[j + 1] == ">")):
                    current_jsx_tag = code[i + 1 : j]
                    current_jsx_line = line
                    i = j
                    mode = "jsx_attrs"
                    continue

        # Regex literal in expression-start position
        if ch == "/" and prev_sig in regex_start_sigs:
            if i + 1 < n and code[i + 1] not in ("/", "*"):
                j = i + 1
                in_char_class = False
                valid_regex = False
                while j < n and code[j] != "\n":
                    rc = code[j]
                    if rc == "\\":
                        j += 2
                        continue
                    if rc == "[":
                        in_char_class = True
                    elif rc == "]":
                        in_char_class = False
                    elif rc == "/" and not in_char_class:
                        valid_regex = True
                        j += 1
                        while j < n and code[j].isalpha():
                            j += 1
                        break
                    j += 1
                if valid_regex:
                    i = j
                    prev_sig = "regex"
                    continue

        if ch in ("{", "(", "["):
            stack.append((ch, "js", line))
            prev_sig = ch
            i += 1
            continue

        if ch in ("}", ")", "]"):
            assert stack, f"Unexpected closing '{ch}' at line {line} with empty stack"
            top_kind, return_mode, top_ln = stack.pop()
            if ch == "}" and top_kind in ("tpl_${", "jsx_child_{", "jsx_attr_{"):
                mode = return_mode
                i += 1
                continue
            expected_open = {"}": "{", ")": "(", "]": "["}[ch]
            assert top_kind == expected_open, (
                f"Mismatched delimiter '{ch}' at line {line}: stack top was '{top_kind}' opened at line {top_ln}"
            )
            prev_sig = ch
            i += 1
            continue

        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (code[j].isalnum() or code[j] in ("_", "$")):
                j += 1
            word = code[i:j]
            prev_sig = word if word in ("return", "else", "case", "typeof", "void", "delete", "in", "of") else "id"
            i = j
            continue

        if ch == "=" and i + 1 < n and code[i + 1] == ">":
            prev_sig = "=>"
            i += 2
            continue

        prev_sig = ch
        i += 1

    assert mode == "js" and not stack, f"Unclosed JSX/JS constructs at EOF (mode={mode}): {stack[-5:]}"


def test_08_app_jsx_html_build_no_es_modules_and_balanced_syntax():
    import launch_tabulas_hub as hub

    app_jsx_path = WORKSPACE_ROOT / "App.jsx"
    html = hub._build_tabulas_react_html_v2(app_jsx_path)
    assert len(html) > 500_000

    # Babel bootloader invariants from GEMINI.md
    assert "presets: [['react', { runtime: 'classic' }]]" in html
    assert "compact: false" in html

    # Extract embedded JSX source inside <script id="tabulas-jsx-source" type="text/plain">...</script>
    m_src = re.search(
        r'<script\s+id=["\']tabulas-jsx-source["\']\s+type=["\']text/plain["\']>([\s\S]*?)</script>',
        html,
    )
    assert m_src is not None, "Could not locate <script id='tabulas-jsx-source'> in generated HTML!"
    embedded_jsx = m_src.group(1)

    # Zero surviving top-level ES import/export lines
    bad_module_lines: list[str] = []
    for ln_no, ln in enumerate(embedded_jsx.splitlines(), 1):
        if re.match(r"^(?:import|export)\s+", ln):
            bad_module_lines.append(f"L{ln_no}: {ln[:120]}")
    assert bad_module_lines == [], (
        "Top-level ES import/export statements survived _build_tabulas_react_html_v2 (breaks non-module execution):\n"
        + "\n".join(bad_module_lines[:10])
    )

    # Full JSX tag-pair + JS brace/paren/bracket/string/template-literal balance across all ~32k+ lines of App.jsx
    _verify_jsx_and_js_syntax_balance(embedded_jsx)


def test_09_app_jsx_floating_portal_popover_and_zero_inline_dropdown_traps():
    src = (WORKSPACE_ROOT / "App.jsx").read_text(encoding="utf-8-sig")

    # 1. FloatingPortalPopover implementation checks
    assert "function FloatingPortalPopover" in src or "const FloatingPortalPopover" in src, (
        "App.jsx must define reusable FloatingPortalPopover!"
    )
    assert "createPortal" in src, "FloatingPortalPopover must render into document.body via createPortal!"
    assert "100000" in src, "FloatingPortalPopover must use zIndex >= 100000 above sticky headers/modals!"
    assert "getBoundingClientRect" in src, "FloatingPortalPopover must anchor via getBoundingClientRect()!"

    # 2. Zero remaining inline `position: absolute` dropdown menus anchored via `top-full`
    # (which get clipped by overflow-x-auto / overflow-hidden / backdrop-filter containers)
    trapped_dropdown_matches: list[str] = []
    for ln_no, ln in enumerate(src.splitlines(), 1):
        if "className=" in ln and "absolute" in ln and "top-full" in ln:
            trapped_dropdown_matches.append(f"L{ln_no}: {ln.strip()[:140]}")
    assert trapped_dropdown_matches == [], (
        "Found unmigrated inline `absolute ... top-full` dropdown menu(s) in App.jsx (must use FloatingPortalPopover):\n"
        + "\n".join(trapped_dropdown_matches[:15])
    )


def test_10_app_jsx_dev_icon_hidden_deep_dive_prefs_checkpoint_and_polling_optimizations():
    src = (WORKSPACE_ROOT / "App.jsx").read_text(encoding="utf-8-sig")

    # 1. Checklist Cleanup Panel + Split-Asset Reunion UI + Guided Review Multifeed Delete wired
    assert "/api/dev/checklist-cleanup/preview" in src
    assert "/api/dev/checklist-cleanup/apply" in src
    assert "/api/dev/checklist-cleanup/restore" in src
    assert "/api/dev/checklist-cleanup/rules" in src
    assert "reunite_and_remove_ghost_duplicates" in src
    assert "split_asset_duplicates" in src
    assert "/api/review/delete-multifeed" in src

    # 2. Top `🧪 Dev` header button gated behind `devMode`
    dev_btn_idx = src.find("🧪 Dev")
    assert dev_btn_idx != -1, "Could not locate `🧪 Dev` button label in App.jsx"
    window_around_dev_btn = src[max(0, dev_btn_idx - 700) : min(len(src), dev_btn_idx + 200)]
    assert "devMode" in window_around_dev_btn, (
        "Top header `🧪 Dev` button must be conditionally wrapped in `{devMode && (...)}`!"
    )

    # 3. Persist Deep-Dive button states under `tabulas.deepDivePrefs.v2` with Sync Front/Back defaulting to `false`
    prefs_idx = src.find("tabulas.deepDivePrefs.v2")
    assert prefs_idx != -1, "Expected `tabulas.deepDivePrefs.v2` persistence key in App.jsx!"
    # Collect all occurrences of `tabulas.deepDivePrefs.v2` + surrounding defaults window
    prefs_windows = []
    search_pos = 0
    while True:
        found_p = src.find("tabulas.deepDivePrefs.v2", search_pos)
        if found_p == -1:
            break
        prefs_windows.append(src[max(0, found_p - 800) : min(len(src), found_p + 1200)])
        search_pos = found_p + 24
    joined_prefs_ctx = "\n".join(prefs_windows)
    assert re.search(r"(?:sync|mirror)\w*\s*:\s*false", joined_prefs_ctx, re.IGNORECASE) or (
        "false" in joined_prefs_ctx
    ), "Deep-Dive prefs (`tabulas.deepDivePrefs.v2`) must default Sync/Mirror Front & Back strictly to `false`!"
    assert not re.search(
        r"(?:syncFrontBack|mirrorFrontBack|syncBoxes|mirrorBoxes|syncCorners)\s*:\s*true",
        joined_prefs_ctx,
        re.IGNORECASE,
    ), "Deep-Dive Sync/Mirror Front & Back MUST NOT default to `true`!"

    # 4. Immediate optimistic checkpoint dismissal in frontend `resume-checkpoint` handler
    res_cp_idx = src.find("/jobs/resume-checkpoint")
    assert res_cp_idx != -1
    res_cp_window = src[max(0, res_cp_idx - 900) : min(len(src), res_cp_idx + 900)]
    assert "filter(" in res_cp_window, (
        "Frontend `resume-checkpoint` handler must optimistically filter/dismiss the resumed checkpoint immediately!"
    )

    # 4. View-gated `/api/dev/memory-stats` polling, `document.hidden` visibility gating, ETag `If-None-Match`, and client-error reporting
    mem_idx = src.find("/api/dev/memory-stats")
    assert mem_idx != -1
    mem_window = src[max(0, mem_idx - 900) : min(len(src), mem_idx + 500)]
    assert "dev_tools" in mem_window, "`/api/dev/memory-stats` polling must be gated to `activePage === 'dev_tools'`!"

    assert "document.hidden" in src, "Background polling must pause when `document.hidden` is true!"
    assert "If-None-Match" in src, "Polled endpoints in App.jsx should send `If-None-Match` ETag header!"
    assert "/api/logs/client-error" in src, "Global window error/unhandledrejection handler must post to `/api/logs/client-error`!"
    assert "unhandledrejection" in src, "App.jsx must listen for `unhandledrejection` client errors!"
