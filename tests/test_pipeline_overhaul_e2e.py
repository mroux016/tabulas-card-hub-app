"""
Comprehensive End-to-End Integration & Contract Suite for the Tabulas Card Hub
Pipeline Overhaul (`tests/test_pipeline_overhaul_e2e.py`).

Covers all 6 mandatory verification areas and Shared Contracts #1, #2, and #3:
  1. Stage-1 Fast ID Mode, zero-gap `phase_timings`, ~800px WebP previews, untouched
     raw scans, collinear `np.polyfit` RankWarning guard, CPU OCR/OpenCL + DirectML
     DINOv2 defaults, `BELOW_NORMAL_PRIORITY_CLASS`, and `_w{worker_id}_{pid}` /
     `queue_events.log` hygiene.
  2. Multi-Set `scope_filters` exact 4-set scenario, zero cross-set leakage, `<50ms`
     `/api/scope-filters/preview-count`, `/api/scope-filters/options`, preset CRUD,
     and `outside_scope_filter` escape hatch on stray cards.
  3. Legacy non-`_F`/`_B` sequential numeric image pair auto-detection & F/B swap
     (`is_fb_swapped == True`), while explicit `_F`/`_B` pairs are never swapped.
  4. Recency cascade (`2026 -> 2025 -> 2024-2020 -> all`), sport-first filter
     (`MLBPA`/`NBA`/`NFLPA`/`FIA` + DINOv2 sport check), `CMP\\d{6,9}` lookup +
     auto-harvest + 2-pass consensus harvester, poison-pill sanitization, strong
     Base-Insert Prior, 5+ card Batch Set/Subset Prior, `Batch_Confirmed` caching,
     independent portrait/landscape rotation memory, Tier 5 audit, and strict
     `id_vis_sim` vs `parallel_conf` (`Vis 72%` non-overwrite).
  5. Two-Phase Commit: active `scan_ingest` lock hard guard, deferred Guided Review
     renames + F/B swaps + Stage-1 raw materialization, fast `os.replace`, duplicate
     SKU protection on partial re-commit, EXACTLY ONE `sync_inventory_copy_numbers_and_files`
     pass across multi-batch commits, and detached/joined Phase 2 archive + prototype +
     visual cache refresh.
  6. `Print Label` persistence across commit, copy-number sync, checklist repair,
     routine save, and simulated production label print (`"Yes"` -> `"No"`), mixed
     `Label_Printed` + `Print Label` migration, bulk SKU-list / SKU-cutoff endpoint,
     and `tools/dedupe_stadium_club_batch.py` (`209 -> 143`) dry-run & apply.

STRICT SANDBOX ISOLATION:
  - Runs 100% inside isolated temporary directories (`tmp_path` / `%TEMP%\\tabulas_sandbox_verifier`).
  - Zero live user directory reads/writes, zero port 5000 bindings, zero external HTTP calls.
"""
from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import warnings
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

# Enforce sandbox environment variables BEFORE importing any application modules
_DEFAULT_VERIFIER_SANDBOX = Path(tempfile.gettempdir()) / "tabulas_sandbox_verifier"
for _env_key, _sub in (
    ("CARDS_BASE_DIR", "hub"),
    ("TABULAS_SET_LIBRARY_DIR", "set_lib"),
    ("TABULAS_ARCHIVE_DIR", "archive"),
):
    _cur = os.environ.get(_env_key, "")
    if not _cur or "tabulas_sandbox" not in _cur.lower():
        _p = _DEFAULT_VERIFIER_SANDBOX / _sub
        _p.mkdir(parents=True, exist_ok=True)
        os.environ[_env_key] = str(_p)

_WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image, ImageDraw


# ==============================================================================
# ISOLATED SANDBOX ENVIRONMENT FIXTURE & IN-MEMORY HTTP HARNESS
# ==============================================================================
@pytest.fixture()
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """
    Redirects all 3-drive Tabulas paths (`CARDS_BASE_DIR`, `TABULAS_SET_LIBRARY_DIR`,
    `TABULAS_ARCHIVE_DIR`) and module-level path constants into `tmp_path` for 100%
    hermetic test execution.
    """
    base_dir = tmp_path / "Hub"
    set_lib_dir = tmp_path / "Set_Library"
    archive_dir = tmp_path / "Archive"

    data_inv_dir = base_dir / "Data" / "Inventory_Management"
    labels_dir = data_inv_dir / "Labels"
    chk_dir = base_dir / "Data" / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    sales_dir = base_dir / "Data" / "Sales_Hub"
    cache_dir = base_dir / "Cache"
    cache_sys_dir = cache_dir / "System"
    cache_lib_dir = cache_dir / "Library"
    cache_chk_dir = cache_dir / "Checklists"
    cache_inv_dir = cache_dir / "Inventory"
    cache_sales_dir = cache_dir / "Sales_and_Market"
    logs_root = base_dir / "Logs"
    daily_logs_root = logs_root / "Logs"

    reviewed_dir = set_lib_dir / "_My_Collection"
    unprocessed_dir = set_lib_dir / "Unprocessed_Cards"
    incoming_dir = unprocessed_dir / "Incoming_Scans"
    batches_dir = unprocessed_dir / "Batches"
    ref_lib_dir = set_lib_dir / "Reference_Library"
    fallback_scan_dir = base_dir / "Raw_Scans"

    archive_scan_dir = archive_dir / "Raw_Scans"
    processed_archive_dir = archive_dir / "Committed_Batches"

    for d in (
        data_inv_dir,
        labels_dir,
        chk_dir,
        set_chk_dir,
        sales_dir,
        cache_sys_dir,
        cache_lib_dir,
        cache_chk_dir,
        cache_inv_dir,
        cache_sales_dir,
        daily_logs_root,
        reviewed_dir,
        incoming_dir,
        batches_dir,
        ref_lib_dir,
        fallback_scan_dir,
        archive_scan_dir,
        processed_archive_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")

    inv_file = data_inv_dir / "Inventory.csv"
    sku_counter_file = data_inv_dir / ".sku_counter.json"
    checklist_file = chk_dir / "Master_Checklist.csv"

    import Core.config as cfg

    attr_overrides = {
        "BASE_DIR": base_dir,
        "HUB_DIR": str(base_dir),
        "DATA_DIR": base_dir / "Data",
        "CACHE_DIR": cache_dir,
        "CACHE_SYSTEM_DIR": cache_sys_dir,
        "CACHE_LIBRARY_DIR": cache_lib_dir,
        "CACHE_CHECKLISTS_DIR": cache_chk_dir,
        "CACHE_INVENTORY_DIR": cache_inv_dir,
        "CACHE_SALES_MARKET_DIR": cache_sales_dir,
        "LOGS_DIR": cache_sys_dir,
        "LOGS_ROOT_DIR": logs_root,
        "DAILY_LOGS_ROOT": daily_logs_root,
        "INVENTORY_DIR": data_inv_dir,
        "INVENTORY_FILE": inv_file,
        "SKU_COUNTER_FILE": sku_counter_file,
        "LABELS_OUTPUT_DIR": labels_dir,
        "CHECKLIST_DIR": chk_dir,
        "CHECKLIST_PATH": checklist_file,
        "SET_CHECKLISTS_DIR": set_chk_dir,
        "CHECKLIST_CACHE_FILE": cache_chk_dir / "checklist_cache_v22.pkl",
        "SET_LIBRARY_ROOT": set_lib_dir,
        "SET_LIBRARY_DIR": ref_lib_dir,
        "REFERENCE_TEMPLATES_DIR": ref_lib_dir,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "UNPROCESSED_CARDS_DIR": unprocessed_dir,
        "INPUT_PATH": incoming_dir,
        "FALLBACK_SCAN_PATH": fallback_scan_dir,
        "BATCHES_DIR": batches_dir,
        "ARCHIVE_DIR": archive_dir,
        "ARCHIVE_SCAN_PATH": archive_scan_dir,
        "PROCESSED_ARCHIVE_DIR": processed_archive_dir,
        "COMPUTE_SETTINGS_FILE": cache_sys_dir / "compute_settings.json",
        "GPU_WORKER_CLAIMS_FILE": cache_sys_dir / "gpu_worker_claims.json",
        "GPU_LAUNCH_STAGGER_FILE": cache_sys_dir / "gpu_last_launch.json",
        "SOLD_CARDS_CSV": sales_dir / "Sold_Cards.csv",
        "LISTING_DRAFTS_FILE": sales_dir / "Listing_Drafts.csv",
        "MARKET_COMPS_CACHE_FILE": sales_dir / "Market_Comps.csv",
    }

    for k, v in attr_overrides.items():
        if hasattr(cfg, k):
            monkeypatch.setattr(cfg, k, v)

    # Patch already-imported consumer modules so module-level bindings also point to tmp_path
    for mod_name in (
        "Core.database",
        "Core.batch_processor",
        "Core.label_engine",
        "Core.compute_backend",
        "Core.vision_grader",
        "Core.neural_vision",
        "Core.commit_pipeline",
        "Core.scope_filters",
        "Core.cmp_indexer",
        "cli",
        "launch_tabulas_hub",
    ):
        mod = sys.modules.get(mod_name)
        if mod is None:
            try:
                __import__(mod_name)
                mod = sys.modules.get(mod_name)
            except Exception:
                mod = None
        if mod is not None:
            for k, v in attr_overrides.items():
                if hasattr(mod, k):
                    monkeypatch.setattr(mod, k, v)
            if mod_name == "launch_tabulas_hub":
                if hasattr(mod, "HUB_DIR"):
                    monkeypatch.setattr(mod, "HUB_DIR", base_dir)
                if hasattr(mod, "SET_LIBRARY_DIR"):
                    monkeypatch.setattr(mod, "SET_LIBRARY_DIR", ref_lib_dir)

    return SimpleNamespace(
        base_dir=base_dir,
        set_lib_dir=set_lib_dir,
        archive_dir=archive_dir,
        inv_file=inv_file,
        sku_counter_file=sku_counter_file,
        checklist_file=checklist_file,
        labels_dir=labels_dir,
        incoming_dir=incoming_dir,
        batches_dir=batches_dir,
        reviewed_dir=reviewed_dir,
        ref_lib_dir=ref_lib_dir,
        cache_sys_dir=cache_sys_dir,
        cache_chk_dir=cache_chk_dir,
        daily_logs_root=daily_logs_root,
        archive_scan_dir=archive_scan_dir,
        processed_archive_dir=processed_archive_dir,
    )


def _call_hub_http(
    method: str,
    path: str,
    payload: Optional[Any] = None,
) -> tuple[int, Any, dict[str, str]]:
    """
    Executes `_TabulasPythonApiAndReactHandler` (`do_GET`, `do_POST`, `do_DELETE`)
    completely in-memory using `BytesIO` streams — zero TCP port bindings required.
    """
    import launch_tabulas_hub as hub

    # Ensure dynamic path bindings on `hub` match current `Core.config`
    import Core.config as cfg

    for k in (
        "BATCHES_DIR",
        "INVENTORY_FILE",
        "LABELS_OUTPUT_DIR",
        "REVIEWED_CARDS_DIR",
        "INPUT_PATH",
        "DAILY_LOGS_ROOT",
        "CHECKLIST_PATH",
    ):
        if hasattr(cfg, k) and hasattr(hub, k):
            setattr(hub, k, getattr(cfg, k))

    body_bytes = b""
    headers = Message()
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body_bytes))
    else:
        headers["Content-Length"] = "0"

    handler = object.__new__(hub._TabulasPythonApiAndReactHandler)
    handler.rfile = io.BytesIO(body_bytes)
    handler.wfile = io.BytesIO()
    handler.headers = headers
    handler.command = method.upper()
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.requestline = f"{method.upper()} {path} HTTP/1.1"
    handler.client_address = ("127.0.0.1", 50510)
    handler._headers_buffer = []
    handler.close_connection = True

    method_fn = getattr(handler, f"do_{method.upper()}", None)
    assert callable(method_fn), f"HTTP handler missing do_{method.upper()}"
    method_fn()

    raw_resp = handler.wfile.getvalue()
    header_end = raw_resp.find(b"\r\n\r\n")
    if header_end == -1:
        return 500, raw_resp, {}
    head_text = raw_resp[:header_end].decode("iso-8859-1", errors="replace")
    resp_body = raw_resp[header_end + 4 :]
    head_lines = head_text.split("\r\n")
    status_parts = head_lines[0].split(" ", 2)
    status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 200
    resp_headers: dict[str, str] = {}
    for hl in head_lines[1:]:
        if ":" in hl:
            hk, hv = hl.split(":", 1)
            resp_headers[hk.strip().lower()] = hv.strip()

    ctype = resp_headers.get("content-type", "")
    if "application/json" in ctype and resp_body:
        return status_code, json.loads(resp_body.decode("utf-8")), resp_headers
    return status_code, resp_body, resp_headers


# ==============================================================================
# DETERMINISTIC SYNTHETIC CARD FRONT / BACK IMAGE BUILDERS
# ==============================================================================
def _render_synthetic_card_front(
    path: Optional[Path] = None,
    *,
    w: int = 750,
    h: int = 1050,
    border_rgb: tuple[int, int, int] = (242, 240, 236),
    center_rgb: tuple[int, int, int] = (35, 95, 185),
    accent_rgb: tuple[int, int, int] = (215, 55, 45),
) -> Image.Image:
    """Creates a synthetic card FRONT with clean outer border + rich colorful action photo."""
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :] = border_rgb
    bx = max(24, int(w * 0.07))
    by = max(32, int(h * 0.07))
    # Smooth sky-to-turf gradient inside the photo box
    inner_h = h - 2 * by
    inner_w = w - 2 * bx
    grad = np.linspace(0.4, 1.0, inner_h, dtype=np.float32)[:, None, None]
    photo = np.clip(np.array(center_rgb, dtype=np.float32) * grad, 0, 255).astype(np.uint8)
    arr[by : h - by, bx : w - bx] = np.broadcast_to(photo, (inner_h, inner_w, 3)).copy()

    im = Image.fromarray(arr)
    draw = ImageDraw.Draw(im)
    # Player silhouette (smooth large geometric shapes, minimal high-freq text lines)
    cx, cy = w // 2, int(h * 0.48)
    draw.ellipse([cx - int(w * 0.18), cy, cx + int(w * 0.18), cy + int(h * 0.28)], fill=accent_rgb)
    draw.ellipse([cx - int(w * 0.09), cy - int(h * 0.14), cx + int(w * 0.09), cy + int(h * 0.02)], fill=(218, 175, 145))
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        im.save(path, format="PNG", compress_level=1)
    return im


def _render_synthetic_card_back(
    path: Optional[Path] = None,
    *,
    w: int = 750,
    h: int = 1050,
    cmp_code: str = "CMP094123",
    card_num: str = "1",
    player: str = "AARON JUDGE",
) -> Image.Image:
    """
    Creates a synthetic card BACK with light gray/white stock, dense horizontal stat-table
    grid lines/text bars across the middle, and a fine-print copyright/MLBPA/CMP legal strip
    along the bottom.
    """
    im = Image.new("RGB", (w, h), (246, 245, 240))
    draw = ImageDraw.Draw(im)

    # Top header banner + card number badge
    draw.rectangle([int(w * 0.06), int(h * 0.05), int(w * 0.94), int(h * 0.12)], fill=(25, 40, 75))
    draw.text((int(w * 0.09), int(h * 0.07)), f"#{card_num}  {player}  OF • NEW YORK YANKEES", fill=(255, 255, 255))

    # Dense bio & stat table rows (high horizontal text-transition density)
    y_cur = int(h * 0.16)
    for r_i in range(18):
        y_row = y_cur + r_i * int(h * 0.035)
        draw.line([(int(w * 0.07), y_row), (int(w * 0.93), y_row)], fill=(80, 80, 85), width=2)
        # Simulated stat columns / dense character blocks
        for col_i in range(9):
            x0 = int(w * (0.08 + col_i * 0.095))
            draw.rectangle([x0, y_row + 6, x0 + int(w * 0.065), y_row + 18], fill=(35, 35, 40))
            draw.rectangle([x0 + 4, y_row + 9, x0 + int(w * 0.03), y_row + 15], fill=(246, 245, 240))

    # Bottom fine-print legal copyright strip
    legal_y = int(h * 0.89)
    draw.line([(int(w * 0.08), legal_y - 8), (int(w * 0.92), legal_y - 8)], fill=(60, 60, 65), width=2)
    draw.text(
        (int(w * 0.08), legal_y),
        f"© 2026 THE TOPPS COMPANY, INC. ALL RIGHTS RESERVED. MLBPA. {cmp_code}",
        fill=(20, 20, 20),
    )
    draw.text(
        (int(w * 0.08), legal_y + 22),
        f"TOPPS IS A REGISTERED TRADEMARK OF THE TOPPS COMPANY, INC. {cmp_code}",
        fill=(20, 20, 20),
    )
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        im.save(path, format="PNG", compress_level=1)
    return im


def _build_prepared_checklist_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Builds a Master_Checklist-shaped DataFrame with vision_grader's normalized columns."""
    import Core.vision_grader as vg
    from Core.config import CHECKLIST_COLUMNS

    norm_rows = []
    for r in rows:
        rec = {c: "" for c in CHECKLIST_COLUMNS}
        rec.update(r)
        norm_rows.append(rec)
    df = pd.DataFrame(norm_rows)
    df["norm_cnum"] = df["Card Number"].astype(str).map(vg.norm)
    df["norm_player"] = df["Player"].astype(str).map(vg.norm)
    df["norm_team"] = df["Team"].astype(str).map(vg.norm)
    df["attr_tags"] = [
        [t.strip().upper() for t in str(a or "").replace("/", ",").split(",") if t.strip()]
        for a in df["Attributes"].tolist()
    ]
    df["is_multi_player"] = df["Player"].astype(str).str.contains(r"/|&|\band\b", case=False, regex=True)
    df["norm_player_parts"] = [
        tuple(vg.norm(p) for p in str(pl or "").replace("&", "/").split("/") if vg.norm(p))
        for pl in df["Player"].tolist()
    ]
    df["norm_player_lasts"] = [
        tuple(p.split()[-1] for p in parts if p.split())
        for parts in df["norm_player_parts"].tolist()
    ]
    return df


# ==============================================================================
# AREA 1: STAGE-1 FAST ID MODE, POLYFIT GUARD, COMPUTE DEFAULTS & CLI HYGIENE
# ==============================================================================
def test_area1_stage1_fast_id_mode_previews_metadata_and_untouched_raws(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.batch_processor as bp
    import Core.surface_defect_engine as sde
    import Core.vision_grader as vg

    # Write minimal Master_Checklist.csv in sandbox
    chk_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": "101",
                "Front_Downloaded": "Yes",
                "Back_Downloaded": "Yes",
                "TCDB_Image_Status": "Complete",
            }
        ]
    )
    chk_df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")

    scan_batch_dir = sandbox_env.incoming_dir / "Penny_Sleeves_FastID_Test"
    scan_batch_dir.mkdir(parents=True, exist_ok=True)
    raw_f = scan_batch_dir / "PS_0001_F.png"
    raw_b = scan_batch_dir / "PS_0001_B.png"
    _render_synthetic_card_front(raw_f, w=1200, h=1680)
    _render_synthetic_card_back(raw_b, w=1200, h=1680, cmp_code="CMP099001", card_num="1", player="AARON JUDGE")

    raw_f_sha_before = hashlib.sha256(raw_f.read_bytes()).hexdigest()
    raw_b_sha_before = hashlib.sha256(raw_b.read_bytes()).hexdigest()

    # Spy on grading & corner-sheet functions — NONE may execute in Stage-1 Fast ID mode!
    grading_calls: list[str] = []
    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *a, **kw: grading_calls.append("estimate_card_pregrade") or {},
    )
    monkeypatch.setattr(
        vg,
        "build_corners_inspection_sheet",
        lambda *a, **kw: grading_calls.append("build_corners_inspection_sheet") or Image.new("RGB", (64, 64)),
    )
    if hasattr(sde, "inspect_card_surface"):
        monkeypatch.setattr(
            sde,
            "inspect_card_surface",
            lambda *a, **kw: grading_calls.append("inspect_card_surface") or {},
        )

    # Deterministic fast ID mock returning Shared Contract #1 keys
    monkeypatch.setattr(
        vg,
        "index_set_templates_and_reviewed_cards",
        lambda *a, **kw: ({}, {}, {}),
    )
    monkeypatch.setattr(
        vg,
        "identify_and_verify_card_pipeline",
        lambda **kw: {
            "Set": "2026 Topps Baseball",
            "Card_Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 225,
            "OCR_Signals": "CardNum+PlayerExact+T1_OCR_Lock",
            "Template_Similarity": 0.914,
            "id_vis_sim": 0.914,
            "parallel_conf": 0.72,
            "outside_scope_filter": False,
            "detected_sport": "Baseball",
            "detected_cmp_code": "CMP099001",
            "t5_skip_reason": "confirmed_earlier_tier",
            "Top_3_Template_Candidates": "Base(0.914)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
            "Phase_Timings": {
                "t1_t2": 0.04,
                "t3_ocr": 0.0,
                "t4_vis": 0.0,
                "t5_cs": 0.0,
                "parallel": 0.02,
                "total": 0.06,
            },
        },
    )

    out_dir, man_df = bp.process_scan_batch(
        source_folder=scan_batch_dir,
        batch_name="Penny_Sleeves_FastID_Test",
        fast_id_only=True,
    )

    # 1. Zero grading / corner sheet calls
    assert grading_calls == [], f"Grading must not run in Stage-1 Fast ID mode, got {grading_calls}"
    assert list(out_dir.glob("*_C.jpg")) == []
    assert list(out_dir.glob("*_C.png")) == []

    # 2. Raw full-DPI scans in Incoming_Scans untouched
    assert raw_f.exists() and raw_b.exists()
    assert hashlib.sha256(raw_f.read_bytes()).hexdigest() == raw_f_sha_before
    assert hashlib.sha256(raw_b.read_bytes()).hexdigest() == raw_b_sha_before

    # 3. Manifest fields populated for deferred grading + Print Label
    assert len(man_df) == 1
    row0 = man_df.iloc[0].to_dict()
    sku = str(row0["SKU"]).strip()
    assert sku
    assert "Stage-1 Fast ID" in str(row0.get("Grading_Notes", ""))
    assert str(row0.get("Corners_File", "")) == ""
    assert str(row0.get("Print Label", "")) == "Yes"
    assert float(row0.get("Template_Similarity", 0.0)) == pytest.approx(0.914, abs=1e-3)

    # 4. Lightweight ~800px WebP previews generated, no slow full-DPI PNGs written into out_dir root
    previews_dir = out_dir / "_previews"
    assert previews_dir.is_dir(), "Expected <batch_dir>/_previews directory"
    prev_f = previews_dir / f"{sku}_F.webp"
    prev_b = previews_dir / f"{sku}_B.webp"
    if not prev_f.exists():
        prev_f = previews_dir / f"{sku}_F.jpg"
        prev_b = previews_dir / f"{sku}_B.jpg"
    assert prev_f.is_file() and prev_b.is_file()
    with Image.open(prev_f) as pf_im:
        assert max(pf_im.size) <= 850, f"Preview should be ~800px long-edge, got {pf_im.size}"

    # 5. Shared Contract #1: batch_items_metadata.json & zero-gap phase_timings
    meta_file = out_dir / "batch_items_metadata.json"
    assert meta_file.is_file(), "Expected batch_items_metadata.json in batch output folder"
    items_meta = json.loads(meta_file.read_text(encoding="utf-8-sig"))
    assert sku in items_meta
    entry = items_meta[sku]

    required_contract_keys = {
        "sku",
        "batch_name",
        "queue_order",
        "created_at",
        "fast_id_only",
        "is_fb_swapped",
        "fb_swap_reason",
        "preview_f_path",
        "preview_b_path",
        "raw_front_path",
        "raw_back_path",
        "deferred_front_file",
        "deferred_back_file",
        "pending_rename",
        "front_rotation_cw",
        "back_rotation_cw",
        "id_vis_sim",
        "parallel_conf",
        "outside_scope_filter",
        "phase_timings",
    }
    missing = required_contract_keys - set(entry.keys())
    assert not missing, f"batch_items_metadata.json[{sku}] missing Shared Contract #1 keys: {missing}"
    assert entry["fast_id_only"] is True
    assert entry["is_fb_swapped"] is False
    assert Path(entry["raw_front_path"]).resolve() == raw_f.resolve()
    assert Path(entry["raw_back_path"]).resolve() == raw_b.resolve()
    assert float(entry["id_vis_sim"]) == pytest.approx(0.914, abs=1e-3)
    assert float(entry["parallel_conf"]) == pytest.approx(0.72, abs=1e-3)

    pt = entry["phase_timings"]
    required_timing_keys = {
        "load_s",
        "fb_heuristic_s",
        "coarse_crop_s",
        "back_ocr_orient_s",
        "front_orient_s",
        "size_detect_s",
        "scope_filter_s",
        "pre_id_gap_s",
        "id_total_s",
        "t1_t2_s",
        "t3_ocr_s",
        "t4_vis_s",
        "t5_cs_s",
        "parallel_s",
        "preview_save_s",
        "manifest_flush_s",
        "grade_s",
        "total_s",
    }
    missing_pt = required_timing_keys - set(pt.keys())
    assert not missing_pt, f"phase_timings missing required keys: {missing_pt}"
    assert float(pt["grade_s"]) == 0.0
    top_level_sum = sum(
        float(pt[k])
        for k in (
            "load_s",
            "fb_heuristic_s",
            "coarse_crop_s",
            "back_ocr_orient_s",
            "front_orient_s",
            "size_detect_s",
            "scope_filter_s",
            "pre_id_gap_s",
            "id_total_s",
            "preview_save_s",
            "manifest_flush_s",
            "grade_s",
        )
    )
    assert float(pt["total_s"]) >= 0.0
    # Zero unaccounted multi-second gap between top-level step sum and total_s
    assert abs(float(pt["total_s"]) - top_level_sum) < 0.35


def test_area1_surface_defect_collinear_polyfit_zero_rank_warnings():
    import Core.surface_defect_engine as sde

    # Build a synthetic crisp axis-aligned corner contour on dark background so hx / vy_pts
    # contain perfectly collinear / zero-variance coordinates that previously triggered RankWarning.
    h, w = 360, 260
    rgb = np.full((h, w, 3), 18, dtype=np.uint8)
    rgb[20 : h - 20, 20 : w - 20] = (242, 242, 242)
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    glare = np.zeros((h, w), dtype=bool)
    streak = np.zeros((h, w), dtype=bool)
    margins = {"left": True, "right": True, "top": True, "bottom": True}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _ = sde._detect_corner_softness(
            lab=lab,
            local_box=(20, 20, w - 20, h - 20),
            margin_avail=margins,
            glare_mask=glare,
            streak_mask=streak,
            side_label="Front",
        )
        # Also force a degenerate contour where x-coordinates are 100% constant (`ptp == 0`)
        orig_find = cv2.findContours

        def _degenerate_contours(mask_img, mode, method):
            pts = np.array(
                [[[10, y]] for y in range(10, 60)] + [[[10, 59]] for _ in range(30)],
                dtype=np.int32,
            )
            return [pts], np.zeros((1, 1, 4), dtype=np.int32)

        try:
            cv2.findContours = _degenerate_contours
            _ = sde._detect_corner_softness(
                lab=lab,
                local_box=(20, 20, w - 20, h - 20),
                margin_avail=margins,
                glare_mask=glare,
                streak_mask=streak,
                side_label="Front",
            )
        finally:
            cv2.findContours = orig_find

    rank_warnings = [
        w for w in caught if "rankwarning" in type(w.message).__name__.lower() or "poorly conditioned" in str(w.message).lower()
    ]
    assert rank_warnings == [], f"Expected zero RankWarnings from surface_defect_engine, got: {rank_warnings}"


def test_area1_compute_defaults_worker_priority_and_cli_log_hygiene(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.compute_backend as cb
    import cli

    # 1. OpenCV OpenCL and RapidOCR default to CPU while Neural Embeddings (DINOv2) stay on GPU
    assert cb.DEFAULT_COMPUTE_SETTINGS["enable_opencl_cv"] is False
    assert cb.DEFAULT_COMPUTE_SETTINGS["enable_ocr_gpu"] is False
    assert cb.DEFAULT_COMPUTE_SETTINGS["enable_neural_embeddings"] is True

    fresh_settings = cb.load_compute_settings()
    assert fresh_settings["enable_opencl_cv"] is False
    assert fresh_settings["enable_ocr_gpu"] is False
    assert fresh_settings["enable_neural_embeddings"] is True

    # Verify create_onnx_session still steers DINOv2 to DmlExecutionProvider with CPU fallback
    src_onnx = inspect.getsource(cb.create_onnx_session)
    assert "DmlExecutionProvider" in src_onnx
    assert "CPUExecutionProvider" in src_onnx

    # 2. Concurrent scan_ingest worker cap (2-3) & BELOW_NORMAL_PRIORITY_CLASS + post-commit job type
    cli_src = Path(cli.__file__).read_text(encoding="utf-8")
    assert "BELOW_NORMAL_PRIORITY_CLASS" in cli_src
    assert "grading_valuation_sale_prep" in cli_src
    max_scan_cap = getattr(cli, "MAX_CONCURRENT_SCAN_WORKERS", getattr(cb, "MAX_CONCURRENT_SCAN_WORKERS", None))
    assert max_scan_cap in (2, 3), f"Expected MAX_CONCURRENT_SCAN_WORKERS in (2, 3), got {max_scan_cap}"

    # 3. Worker log filename includes `_w{worker_id}_{pid}`
    sig_log = inspect.signature(cli.get_task_log_file)
    if "worker_id" in sig_log.parameters or "lane" in sig_log.parameters:
        kw_log = {"worker_id": "slot_2"} if "worker_id" in sig_log.parameters else {"lane": "slot_2"}
        log_path = cli.get_task_log_file("scan_ingest", **kw_log)
    else:
        monkeypatch.setenv("TABULAS_WORKER_SLOT", "slot_2")
        log_path = cli.get_task_log_file("scan_ingest")
    assert f"_{os.getpid()}" in log_path.name and "_w" in log_path.name, (
        f"Expected _w<worker_id>_<pid> in log filename, got {log_path.name}"
    )

    # 4. Queued jobs append to daily `queue_events.log` instead of creating stub job log files
    # Simulate all scan slots busy so a new scan_ingest job queues
    monkeypatch.setattr(cli, "_is_slot_currently_busy", lambda sk: (True, {"status": "RUNNING", "job_type": "scan_ingest", "pid": os.getpid()}))
    q_res = cli.start_or_queue_background_job(
        job_type="scan_ingest",
        title="Queued Scan Test",
        payload={"batch_name": "Queued_Batch_1", "estimated_total": 5},
        execution_mode="queue",
    )
    assert q_res.get("queued") is True or q_res.get("status") == "QUEUED"
    queue_logs = list(sandbox_env.daily_logs_root.rglob("queue_events.log"))
    assert len(queue_logs) == 1, f"Expected single daily queue_events.log, found {queue_logs}"
    assert "QUEUED" in queue_logs[0].read_text(encoding="utf-8", errors="replace").upper()
    stub_logs = [
        p
        for p in sandbox_env.daily_logs_root.rglob("*.log")
        if p.name != "queue_events.log" and not p.name.endswith("_master.log")
    ]
    assert stub_logs == [], f"Queued jobs must not create stub per-job log files: {stub_logs}"


# ==============================================================================
# AREA 2: MULTI-SET `scope_filters` EXACT 4-SET SCENARIO, <50ms PREVIEW & ESCAPE HATCH
# ==============================================================================
def _build_4set_master_checklist_fixture() -> pd.DataFrame:
    rows: list[dict[str, Any]] = []

    # Set 1: 2025 Topps Allen & Ginter (only Mini-keyword subsets should survive)
    for sub, pr, attr in [
        ("Base", "", ""),
        ("Silver Portrait", "", ""),
        ("Pitching a Gem", "", ""),
        ("Mini", "", ""),
        ("Mini A&G Back", "", ""),
        ("Mini Black Border", "", ""),
        ("Mini Gold Border", "50", "SN"),
    ]:
        for i in range(1, 6):
            rows.append(
                {
                    "Set": "2025 Topps Allen & Ginter",
                    "Subset": sub,
                    "Card Number": str(i),
                    "Player": f"AG Player {i}",
                    "Team": "New York Yankees",
                    "Print Run": pr,
                    "Attributes": attr,
                }
            )

    # Set 2: 2025 Topps Stadium Club
    # Rule: exclude_card_types: ["Base"] + include_parallels: ["Light Blue", "Sepia", "Pink"]
    #       + include_subsets: ["Beam Team", "Power Packed", "Triumvirates"]
    for sub, pr, attr in [
        ("Base", "", ""),
        ("Red Foil", "", ""),
        ("Gold Minted", "", ""),
        ("Light Blue", "", ""),
        ("Sepia", "", ""),
        ("Pink", "", ""),
        ("Beam Team", "", ""),
        ("Power Packed", "", ""),
        ("Triumvirates", "", ""),
        ("Goin' Yard", "", ""),
    ]:
        for i in range(1, 5):
            rows.append(
                {
                    "Set": "2025 Topps Stadium Club",
                    "Subset": sub,
                    "Card Number": f"SC-{i}" if sub in ("Beam Team", "Power Packed", "Triumvirates", "Goin' Yard") else str(i),
                    "Player": f"SC Player {i}",
                    "Team": "Los Angeles Dodgers",
                    "Print Run": pr,
                    "Attributes": attr,
                }
            )

    # Set 3: 2026 Topps Baseball — exclude_card_types: ["Autograph", "Relic", "Numbered"]
    for sub, pr, attr in [
        ("Base", "", ""),
        ("Gold Foil", "", ""),
        ("Mini", "", ""),  # Must NOT be affected by Set 1's Mini rule; survives Set 3 rule!
        ("Stars of MLB", "", ""),
        ("Gold", "2026", "SN"),
        ("Baseball Stars Autographs", "", "AU"),
        ("Major League Material", "", "MEM"),
        ("Heavy Lumber Auto Relic", "25", "AU, MEM, SN"),
    ]:
        for i in range(1, 6):
            rows.append(
                {
                    "Set": "2026 Topps Baseball",
                    "Subset": sub,
                    "Card Number": str(i),
                    "Player": f"TB Player {i}",
                    "Team": "Chicago Cubs",
                    "Print Run": pr,
                    "Attributes": attr,
                }
            )

    # Set 4: 2026 Topps Chrome Formula 1 — unfiltered (`{"set": "2026 Topps Chrome Formula 1"}`)
    for sub, pr, attr in [
        ("Base", "", ""),
        ("Refractor", "", ""),
        ("Checkered Flag", "", ""),
        ("Gold Refractor", "50", "SN"),
        ("Chrome Autographs", "", "AU"),
    ]:
        for i in range(1, 5):
            rows.append(
                {
                    "Set": "2026 Topps Chrome Formula 1",
                    "Subset": sub,
                    "Card Number": str(i),
                    "Player": f"Driver {i}",
                    "Team": "McLaren",
                    "Print Run": pr,
                    "Attributes": attr,
                }
            )

    # Out-of-scope Set 5: 2025 Bowman Baseball (must have 0 rows in output)
    for i in range(1, 6):
        rows.append(
            {
                "Set": "2025 Bowman Baseball",
                "Subset": "Base",
                "Card Number": str(i),
                "Player": f"Prospect {i}",
                "Team": "Baltimore Orioles",
                "Print Run": "",
                "Attributes": "",
            }
        )

    return _build_prepared_checklist_df(rows)


def test_area2_exact_4_set_scope_filters_compile_and_zero_leakage(sandbox_env: SimpleNamespace):
    from Core import scope_filters as sf

    df = _build_4set_master_checklist_fixture()
    df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")

    exact_4_set_rules = [
        {
            "set": "2025 Topps Allen & Ginter",
            "include_parallel_keywords": ["Mini"],
        },
        {
            "set": "2025 Topps Stadium Club",
            "exclude_card_types": ["Base"],
            "include_parallels": ["Light Blue", "Sepia", "Pink"],
            "include_subsets": ["Beam Team", "Power Packed", "Triumvirates"],
        },
        {
            "set": "2026 Topps Baseball",
            "exclude_card_types": ["Autograph", "Relic", "Numbered"],
        },
        {
            "set": "2026 Topps Chrome Formula 1",
        },
    ]

    scoped_df, meta = sf.compile_scoped_checklist(df, scope_filters=exact_4_set_rules)

    # Zero cross-set leakage: 2025 Bowman Baseball completely excluded
    assert set(scoped_df["Set"].unique().tolist()) == {
        "2025 Topps Allen & Ginter",
        "2025 Topps Stadium Club",
        "2026 Topps Baseball",
        "2026 Topps Chrome Formula 1",
    }

    # Set 1: ONLY Mini-keyword subsets (4 subsets * 5 cards = 20)
    ag_subs = set(scoped_df[scoped_df["Set"] == "2025 Topps Allen & Ginter"]["Subset"].unique().tolist())
    assert ag_subs == {"Mini", "Mini A&G Back", "Mini Black Border", "Mini Gold Border"}
    assert len(scoped_df[scoped_df["Set"] == "2025 Topps Allen & Ginter"]) == 20

    # Set 2: NO plain Base, NO Red Foil/Gold Minted, NO Goin' Yard — EXACT 3 parallels + 3 base inserts (6 * 4 = 24)
    sc_subs = set(scoped_df[scoped_df["Set"] == "2025 Topps Stadium Club"]["Subset"].unique().tolist())
    assert sc_subs == {"Light Blue", "Sepia", "Pink", "Beam Team", "Power Packed", "Triumvirates"}
    assert "Base" not in sc_subs
    assert len(scoped_df[scoped_df["Set"] == "2025 Topps Stadium Club"]) == 24

    # Set 3: Excludes Autograph, Relic, Numbered (keeps Base, Gold Foil, Mini, Stars of MLB -> 4 * 5 = 20)
    tb_subs = set(scoped_df[scoped_df["Set"] == "2026 Topps Baseball"]["Subset"].unique().tolist())
    assert tb_subs == {"Base", "Gold Foil", "Mini", "Stars of MLB"}
    assert len(scoped_df[scoped_df["Set"] == "2026 Topps Baseball"]) == 20

    # Set 4: 100% unfiltered (all 5 subsets including Chrome Autographs & Gold Refractor /50 -> 5 * 4 = 20)
    f1_subs = set(scoped_df[scoped_df["Set"] == "2026 Topps Chrome Formula 1"]["Subset"].unique().tolist())
    assert f1_subs == {"Base", "Refractor", "Checkered Flag", "Gold Refractor", "Chrome Autographs"}
    assert len(scoped_df[scoped_df["Set"] == "2026 Topps Chrome Formula 1"]) == 20
    assert len(scoped_df) == 84

    # Backward compatibility with legacy locked_set + locked_subset
    norm_legacy = sf.normalize_scope_filters(
        scope_filters=None,
        locked_set="2026 Topps Baseball",
        locked_subset="Gold Foil",
    )
    leg_df, _ = sf.compile_scoped_checklist(df, scope_filters=norm_legacy)
    assert set(leg_df["Set"].unique().tolist()) == {"2026 Topps Baseball"}
    assert set(leg_df["Subset"].unique().tolist()) == {"Gold Foil"}


def test_area2_http_preview_count_under_50ms_options_and_preset_crud(sandbox_env: SimpleNamespace):
    df = _build_4set_master_checklist_fixture()
    df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")

    exact_4_set_rules = [
        {"set": "2025 Topps Allen & Ginter", "include_parallel_keywords": ["Mini"]},
        {
            "set": "2025 Topps Stadium Club",
            "exclude_card_types": ["Base"],
            "include_parallels": ["Light Blue", "Sepia", "Pink"],
            "include_subsets": ["Beam Team", "Power Packed", "Triumvirates"],
        },
        {"set": "2026 Topps Baseball", "exclude_card_types": ["Autograph", "Relic", "Numbered"]},
        {"set": "2026 Topps Chrome Formula 1"},
    ]

    # 1. GET /api/scope-filters/options?set=2025+Topps+Stadium+Club
    st_opt, opt_body, _ = _call_hub_http(
        "GET", "/api/scope-filters/options?set=2025%20Topps%20Stadium%20Club"
    )
    assert st_opt == 200 and opt_body.get("success") is True
    assert "Beam Team" in (opt_body.get("subsets") or [])
    assert "Sepia" in (opt_body.get("parallels") or opt_body.get("subsets") or [])
    assert "Base" in (opt_body.get("card_types") or [])

    # 2. Warm vectorized cache once, then assert POST /api/scope-filters/preview-count < 50ms
    st_warm, warm_body, _ = _call_hub_http(
        "POST", "/api/scope-filters/preview-count", {"scope_filters": exact_4_set_rules}
    )
    assert st_warm == 200 and warm_body.get("success") is True

    t0 = time.perf_counter()
    st_prev, prev_body, _ = _call_hub_http(
        "POST", "/api/scope-filters/preview-count", {"scope_filters": exact_4_set_rules}
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0
    assert st_prev == 200 and prev_body.get("success") is True
    assert prev_body["scoped_rows"] == 84
    assert prev_body["total_rows"] == len(df)
    assert prev_body["per_set_counts"]["2025 Topps Allen & Ginter"] == 20
    assert prev_body["per_set_counts"]["2025 Topps Stadium Club"] == 24
    assert prev_body["per_set_counts"]["2026 Topps Baseball"] == 20
    assert prev_body["per_set_counts"]["2026 Topps Chrome Formula 1"] == 20
    assert float(prev_body["elapsed_ms"]) < 50.0, f"preview-count elapsed_ms={prev_body['elapsed_ms']} >= 50ms"
    assert wall_ms < 50.0, f"HTTP round-trip preview-count wall_ms={wall_ms:.2f}ms >= 50ms"

    # 3. Preset CRUD persisted at <CARDS_BASE_DIR>/Data/scope_filter_presets.json
    st_save, save_body, _ = _call_hub_http(
        "POST",
        "/api/scope-filters/presets",
        {"name": "Mixed 4-Box Rip", "scope_filters": exact_4_set_rules},
    )
    assert st_save == 200 and save_body.get("success") is True
    preset_file = sandbox_env.base_dir / "Data" / "scope_filter_presets.json"
    assert preset_file.is_file()

    st_list, list_body, _ = _call_hub_http("GET", "/api/scope-filters/presets")
    assert st_list == 200 and list_body.get("success") is True
    presets = list_body.get("presets") or []
    assert any(p.get("name") == "Mixed 4-Box Rip" for p in presets)

    st_del, del_body, _ = _call_hub_http(
        "DELETE", "/api/scope-filters/presets?name=Mixed%204-Box%20Rip", {"name": "Mixed 4-Box Rip"}
    )
    assert st_del == 200 and del_body.get("success") is True
    st_list2, list_body2, _ = _call_hub_http("GET", "/api/scope-filters/presets")
    assert not any(p.get("name") == "Mixed 4-Box Rip" for p in (list_body2.get("presets") or []))


def test_area2_escape_hatch_outside_scope_filter_on_stray_card(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    from Core import scope_filters as sf
    import Core.vision_grader as vg

    full_df = _build_prepared_checklist_df(
        [
            {
                "Set": "2026 Topps Chrome Formula 1",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Lando Norris",
                "Team": "McLaren",
            },
            {
                "Set": "2025 Topps Baseball",
                "Subset": "Base",
                "Card Number": "99",
                "Player": "Bobby Witt Jr.",
                "Team": "Kansas City Royals",
            },
        ]
    )
    rules = [{"set": "2026 Topps Chrome Formula 1"}]
    scoped_df, _ = sf.compile_scoped_checklist(full_df, scope_filters=rules)

    front_im = _render_synthetic_card_front(w=400, h=560)
    back_im = _render_synthetic_card_back(w=400, h=560, card_num="99", player="BOBBY WITT JR.")

    # Stray card OCR unmistakably reads #99 Bobby Witt Jr. (Royals, MLBPA)
    ocr_bundle = {
        "full_lines": ["99", "BOBBY WITT JR.", "KANSAS CITY ROYALS", "SHORTSTOP", "MLBPA", "2025 TOPPS BASEBALL"],
        "header_norm": ["99", "BOBBY WITT JR.", "KANSAS CITY ROYALS"],
        "header_inv": [],
        "corner_zoom": ["99"],
        "ricoh_0deg": [],
    }
    monkeypatch.setattr(vg, "_extract_enhanced_back_and_front_ocr", lambda *a, **kw: ocr_bundle)
    monkeypatch.setattr(vg, "identify_card_with_cardsight_fallback", lambda *a, **kw: None)

    parallels_map = {
        ("2026 Topps Chrome Formula 1", "1", vg.norm("Lando Norris")): ["Base"],
        ("2025 Topps Baseball", "99", vg.norm("Bobby Witt Jr.")): ["Base"],
    }

    res = vg.identify_and_verify_card_pipeline(
        front_img=front_im,
        front_box=(20, 20, 380, 540),
        back_oriented=back_im,
        back_box=(20, 20, 380, 540),
        ocr_bundle=ocr_bundle,
        active_root_df=scoped_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        scope_filters=rules,
        full_root_df=full_df,
        allow_scope_escape_hatch=True,
    )

    assert res.get("outside_scope_filter") is True
    assert res.get("Needs_Review") is True
    assert "outside_scope_filter" in str(res.get("Review_Reason", ""))
    assert res["Set"] == "2025 Topps Baseball"
    assert res["Player"] == "Bobby Witt Jr."


# ==============================================================================
# AREA 3: LEGACY NON-`_F`/`_B` IMAGE PAIR AUTO-DETECTION & SWAP
# ==============================================================================
def test_area3_legacy_numeric_pair_auto_detects_and_swaps_fb_while_explicit_fb_preserved(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.batch_processor as bp
    from Core import fast_ingest_prep as fip
    import Core.vision_grader as vg

    chk_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": "7",
                "Player": "Juan Soto",
                "Team": "New York Mets",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": "201",
                "Front_Downloaded": "Yes",
                "Back_Downloaded": "Yes",
                "TCDB_Image_Status": "Complete",
            },
            {
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": "8",
                "Player": "Francisco Lindor",
                "Team": "New York Mets",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": "202",
                "Front_Downloaded": "Yes",
                "Back_Downloaded": "Yes",
                "TCDB_Image_Status": "Complete",
            },
        ]
    )
    chk_df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")

    legacy_dir = sandbox_env.incoming_dir / "Legacy_Swap_Batch"
    legacy_dir.mkdir(parents=True, exist_ok=True)

    # Unit 1 (Legacy odd/even numeric): 0001.png is physically the BACK, 0002.png is physically the FRONT!
    p_0001_back = legacy_dir / "0001.png"
    p_0002_front = legacy_dir / "0002.png"
    back_im = _render_synthetic_card_back(p_0001_back, w=900, h=1260, cmp_code="CMP088777", card_num="7", player="JUAN SOTO")
    front_im = _render_synthetic_card_front(p_0002_front, w=900, h=1260, center_rgb=(20, 75, 190))

    # Unit 2 (Explicit _F/_B): PS_0003_F.png + PS_0003_B.png — must NEVER auto-swap even if front looks like back!
    p_0003_f = legacy_dir / "PS_0003_F.png"
    p_0003_b = legacy_dir / "PS_0003_B.png"
    _render_synthetic_card_back(p_0003_f, w=900, h=1260, cmp_code="CMP088778", card_num="8", player="FRANCISCO LINDOR")
    _render_synthetic_card_front(p_0003_b, w=900, h=1260, center_rgb=(200, 65, 30))

    # Direct heuristic check
    swap_res = fip.detect_and_swap_legacy_front_back(back_im, front_im)
    swapped_flag = swap_res[0] if isinstance(swap_res, tuple) else bool(swap_res.get("swapped") or swap_res.get("is_fb_swapped"))
    assert swapped_flag is True, f"Expected legacy back/front pair to trigger swap, got: {swap_res}"

    # Verify pairing metadata flags
    units, orphans = bp.pair_scan_folder_inputs(legacy_dir)
    assert orphans == []
    by_key = {u.source_key: u for u in units}
    assert by_key["0001.png+0002.png"].has_explicit_fb_marker is False
    assert by_key["PS_0003_F.png+PS_0003_B.png"].has_explicit_fb_marker is True

    # Track what `front_img` colour reaches `identify_and_verify_card_pipeline`
    seen_front_means: list[float] = []

    def _mock_id_pipeline(**kw):
        f_im = kw["front_img"]
        seen_front_means.append(float(np.asarray(f_im.convert("RGB")).mean()))
        idx_call = len(seen_front_means)
        return {
            "Set": "2026 Topps Baseball",
            "Card_Number": "7" if idx_call == 1 else "8",
            "Player": "Juan Soto" if idx_call == 1 else "Francisco Lindor",
            "Team": "New York Mets",
            "Attributes": "",
            "Subset": "Base",
            "valid_subsets": ["Base"],
            "OCR_Confidence": 215,
            "OCR_Signals": "T1_OCR_Lock",
            "Template_Similarity": 0.901,
            "id_vis_sim": 0.901,
            "parallel_conf": None,
            "outside_scope_filter": False,
            "Top_3_Template_Candidates": "Base(0.901)",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": False,
            "Review_Reason": "",
            "Phase_Timings": {"t1_t2": 0.02, "total": 0.03},
        }

    monkeypatch.setattr(vg, "index_set_templates_and_reviewed_cards", lambda *a, **kw: ({}, {}, {}))
    monkeypatch.setattr(vg, "identify_and_verify_card_pipeline", _mock_id_pipeline)

    out_dir, man_df = bp.process_scan_batch(
        source_folder=legacy_dir,
        batch_name="Legacy_Swap_Batch",
        fast_id_only=True,
    )
    assert len(man_df) == 2

    meta = json.loads((out_dir / "batch_items_metadata.json").read_text(encoding="utf-8-sig"))
    sku_legacy = str(man_df.iloc[0]["SKU"]).strip()
    sku_explicit = str(man_df.iloc[1]["SKU"]).strip()

    assert meta[sku_legacy]["is_fb_swapped"] is True
    assert str(meta[sku_legacy].get("fb_swap_reason") or "") != ""
    assert Path(meta[sku_legacy]["raw_front_path"]).name == "0002.png"
    assert Path(meta[sku_legacy]["raw_back_path"]).name == "0001.png"

    # Explicit _F/_B pair MUST NOT be swapped!
    assert meta[sku_explicit]["is_fb_swapped"] is False
    assert Path(meta[sku_explicit]["raw_front_path"]).name == "PS_0003_F.png"
    assert Path(meta[sku_explicit]["raw_back_path"]).name == "PS_0003_B.png"


# ==============================================================================
# AREA 4: RECENCY CASCADE, SPORT FILTER, CMP INDEXER, POISON PILLS & VIS 72% FIX
# ==============================================================================
def test_area4_recency_cascade_and_sport_first_filter(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.neural_vision as nv
    import Core.vision_grader as vg

    # 1. Recency cascade searches 2026 -> 2025 -> 2024-2020 -> all
    cascade_df = _build_prepared_checklist_df(
        [
            {"Set": "1991 Topps Baseball", "Subset": "Base", "Card Number": "50", "Player": "Cal Ripken Jr.", "Team": "Orioles"},
            {"Set": "2022 Topps Baseball", "Subset": "Base", "Card Number": "50", "Player": "Wander Franco", "Team": "Rays"},
            {"Set": "2025 Topps Baseball", "Subset": "Base", "Card Number": "50", "Player": "Gunnar Henderson", "Team": "Orioles"},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "50", "Player": "Paul Skenes", "Team": "Pirates"},
        ]
    )

    searched_year_tiers: list[set[str]] = []
    orig_match = vg.match_card_identity

    def _spy_match_identity(bundle, cand_df, *a, **kw):
        if isinstance(cand_df, pd.DataFrame) and not cand_df.empty and "Set" in cand_df.columns:
            years = {str(s)[:4] for s in cand_df["Set"].unique().tolist()}
            searched_year_tiers.append(years)
        return orig_match(bundle, cand_df, *a, **kw)

    monkeypatch.setattr(vg, "match_card_identity", _spy_match_identity)

    # Query a 2022 card ("50", "Wander Franco", "Rays") with no scope_filters / locked_set
    f_im = _render_synthetic_card_front(w=320, h=448)
    b_im = _render_synthetic_card_back(w=320, h=448, card_num="50", player="WANDER FRANCO")
    ocr_2022 = {
        "full_lines": ["50", "WANDER FRANCO", "TAMPA BAY RAYS", "SHORTSTOP", "MLBPA"],
        "header_norm": ["50", "WANDER FRANCO", "RAYS"],
        "header_inv": [],
        "corner_zoom": ["50"],
        "ricoh_0deg": [],
    }
    monkeypatch.setattr(vg, "_extract_enhanced_back_and_front_ocr", lambda *a, **kw: ocr_2022)
    monkeypatch.setattr(vg, "identify_card_with_cardsight_fallback", lambda *a, **kw: None)

    res_2022 = vg.identify_and_verify_card_pipeline(
        front_img=f_im,
        front_box=(10, 10, 310, 438),
        back_oriented=b_im,
        back_box=(10, 10, 310, 438),
        ocr_bundle=ocr_2022,
        active_root_df=cascade_df,
        parallels_map={
            ("2022 Topps Baseball", "50", vg.norm("Wander Franco")): ["Base"],
            ("2025 Topps Baseball", "50", vg.norm("Gunnar Henderson")): ["Base"],
            ("2026 Topps Baseball", "50", vg.norm("Paul Skenes")): ["Base"],
            ("1991 Topps Baseball", "50", vg.norm("Cal Ripken Jr.")): ["Base"],
        },
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert res_2022["Set"] == "2022 Topps Baseball"
    assert res_2022["detected_sport"] == "Baseball"
    # Verify cascade evaluated 2026 first, then 2025, then 2024..2020 before 1991!
    assert len(searched_year_tiers) >= 3
    assert searched_year_tiers[0] == {"2026"}
    assert searched_year_tiers[1] == {"2025"}
    assert "2022" in searched_year_tiers[2] and "1991" not in searched_year_tiers[2]

    # 2. Sport-first detection across MLBPA / NBA / NFLPA / FIA + DINOv2 sport centroid check
    for legal_tok, expected_sport in [
        ("OFFICIAL LICENSEE OF MLBPA", "Baseball"),
        ("NATIONAL BASKETBALL PLAYERS ASSOCIATION NBPA NBA", "Basketball"),
        ("OFFICIALLY LICENSED PRODUCT OF NFLPA", "Football"),
        ("FORMULA 1 FIA CHAMPIONSHIP", "Racing"),
    ]:
        bundle_sp = {"full_lines": ["12", "TEST ATHLETE", legal_tok], "header_norm": [], "header_inv": [], "corner_zoom": [], "ricoh_0deg": []}
        res_sp = vg.identify_and_verify_card_pipeline(
            front_img=f_im,
            front_box=(10, 10, 310, 438),
            back_oriented=b_im,
            back_box=(10, 10, 310, 438),
            ocr_bundle=bundle_sp,
            active_root_df=cascade_df,
            parallels_map={},
            ordinary_roots={"Base"},
            template_catalog={},
            reviewed_by_card={},
            reviewed_parallels={},
        )
        assert res_sp.get("detected_sport") == expected_sport

    # DINOv2 sport predictor check
    assert hasattr(nv, "predict_sport_from_descriptor")
    v_bball = np.zeros(384, dtype=np.float32)
    v_bball[0] = 1.0
    v_f1 = np.zeros(384, dtype=np.float32)
    v_f1[1] = 1.0
    pred_sp = nv.predict_sport_from_descriptor(
        {"global_vec": v_f1},
        sport_centroids={"Baseball": v_bball, "Racing": v_f1},
    )
    sport_name = pred_sp[0] if isinstance(pred_sp, tuple) else (pred_sp.get("sport") if isinstance(pred_sp, dict) else pred_sp)
    assert sport_name == "Racing"


def test_area4_cmp_extraction_ocr_confusion_auto_harvest_and_2pass_cli(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    from Core import cmp_indexer
    from tools import harvest_cmp_codes

    # 1. CMP extraction handles O->0, I/l->1, S->5 confusions after CMP
    assert cmp_indexer.extract_cmp_code_from_text("COPYRIGHT TOPPS CMPO94I2S ALL RIGHTS") == "CMP094125"
    assert cmp_indexer.extract_cmp_code_from_text("PKG CMP12345678 MLBPA") == "CMP12345678"

    # 2. Local index lookup & persistence in <CARDS_BASE_DIR>/Cache/Checklists/cmp_code_index.json
    cmp_indexer.record_cmp_code_observation(
        "CMP094125",
        set_name="2025 Topps Stadium Club",
        subset_name="Beam Team",
        confidence=0.96,
        source="unit_test",
    )
    cmp_index_path = sandbox_env.base_dir / "Cache" / "Checklists" / "cmp_code_index.json"
    assert cmp_index_path.is_file()
    looked = cmp_indexer.lookup_cmp_code("CMP094125")
    assert looked is not None
    assert looked["set"] == "2025 Topps Stadium Club"
    assert looked["subset"] == "Beam Team"

    # 3. 2-pass consensus harvester over local reference back images (zero web calls)
    ref_set_dir = sandbox_env.ref_lib_dir / "2026_Topps_Baseball"
    ref_set_dir.mkdir(parents=True, exist_ok=True)
    back_ref_path = ref_set_dir / "[2026_Topps_Baseball]_[Base]_[#1]_[Aaron_Judge]_B.png"
    _render_synthetic_card_back(back_ref_path, w=600, h=840, cmp_code="CMP077321", card_num="1", player="AARON JUDGE")

    pass_calls: list[int] = []

    def _fake_ocr_strip(img_arr, *a, **kw):
        pass_calls.append(1)
        return ["© 2026 THE TOPPS COMPANY INC. CMP077321 MLBPA"]

    h_res = harvest_cmp_codes.harvest_cmp_codes(
        reference_dir=sandbox_env.ref_lib_dir,
        reviewed_dir=sandbox_env.reviewed_dir,
        prototypes_dir=sandbox_env.base_dir / "Cache" / "Scanner_Prototypes",
        ocr_lines_fn=_fake_ocr_strip,
    )
    assert isinstance(h_res, dict)
    assert len(pass_calls) >= 2, f"Expected 2-pass consensus OCR in harvester, got {len(pass_calls)} pass(es)"
    looked_harvest = cmp_indexer.lookup_cmp_code("CMP077321")
    assert looked_harvest is not None and "2026 Topps Baseball" in looked_harvest["set"]


def test_area4_poison_pills_base_insert_prior_batch_priors_rotation_and_tier5_audit(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.vision_grader as vg

    # 1. Poison-pill checklist sanitization:
    #    - Blank/placeholder Player ("", "TBD") in 2026 Topps Dynamic Duals & 2025 Topps Now quarantined
    #    - TC, MGR, CL / Buyback down-weighted without buyback OCR
    #    - Multi-player slash ("Aaron Judge / Juan Soto") normalized so exact single-player "Aaron Judge" wins!
    poison_df = _build_prepared_checklist_df(
        [
            {"Set": "2026 Topps Dynamic Duals", "Subset": "Base", "Card Number": "99", "Player": "", "Team": "New York Yankees", "Attributes": ""},
            {"Set": "2025 Topps Now", "Subset": "Base", "Card Number": "99", "Player": "TBD", "Team": "New York Yankees", "Attributes": ""},
            {"Set": "2026 Topps Baseball", "Subset": "1989 Buyback", "Card Number": "99", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": "TC, MGR, CL"},
            {"Set": "2026 Topps Baseball", "Subset": "Dual Combos", "Card Number": "99", "Player": "Aaron Judge / Juan Soto", "Team": "New York Yankees", "Attributes": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "99", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": ""},
        ]
    )
    ocr_judge = {
        "full_lines": ["99", "AARON JUDGE", "NEW YORK YANKEES", "OUTFIELD", "MLBPA"],
        "header_norm": ["99", "AARON JUDGE"],
        "header_inv": [],
        "corner_zoom": ["99"],
        "ricoh_0deg": [],
    }
    best_row, score, _ = vg.match_card_identity(ocr_judge, poison_df)
    assert best_row is not None
    assert best_row["Set"] == "2026 Topps Baseball"
    assert best_row["Player"] == "Aaron Judge"
    assert best_row["Subset"] == "Base"

    # Even if ONLY blank-player rows match card number #777, blank players MUST be quarantined (not matched!)
    blank_only_df = _build_prepared_checklist_df(
        [
            {"Set": "2026 Topps Dynamic Duals", "Subset": "Base", "Card Number": "777", "Player": "", "Team": "Yankees"},
            {"Set": "2025 Topps Now", "Subset": "Base", "Card Number": "777", "Player": "TBD", "Team": "Yankees"},
        ]
    )
    row_blank, _, _ = vg.match_card_identity(
        {"full_lines": ["777", "NEW YORK YANKEES"], "header_norm": ["777"], "header_inv": [], "corner_zoom": [], "ricoh_0deg": []},
        blank_only_df,
    )
    assert row_blank is None, "Blank/placeholder Player rows must be quarantined!"

    # 2. Strong Base-Insert Prior preventing false Pink Foil / Green Foil / Koi Fish on Insert family
    neutral_insert_scan = _render_synthetic_card_front(w=240, h=336, border_rgb=(235, 235, 238), center_rgb=(60, 90, 140))
    ref_insert_p = sandbox_env.ref_lib_dir / "beam_team_ref_F.png"
    neutral_insert_scan.save(ref_insert_p, format="PNG")
    old_neural = vg.is_neural_embeddings_enabled
    vg.is_neural_embeddings_enabled = lambda: False
    try:
        tmpl_cat = {
            vg.canonical_set_key("2025 Topps Stadium Club"): {
                "Beam Team": {"front_vecs": [], "back_vecs": [], "cards": {"BT-1": [{"front_path": str(ref_insert_p), "back_path": ""}]}},
            }
        }
        ver_ins = vg.verify_and_correct_parallel_match(
            front_img=neutral_insert_scan,
            front_box=(0, 0, 240, 336),
            back_img=None,
            back_box=None,
            set_name="2025 Topps Stadium Club",
            card_number="BT-1",
            current_subset="Beam Team",
            valid_subsets=["Beam Team", "Beam Team Pink Foil", "Beam Team Green Foil", "Beam Team Koi Fish"],
            ordinary_roots={"Base", "Beam Team"},
            template_catalog=tmpl_cat,
            reviewed_by_card={},
            reviewed_parallels={},
        )
        assert ver_ins["subset"] == "Beam Team", f"Base-Insert Prior failed; picked {ver_ins['subset']} ({ver_ins})"
    finally:
        vg.is_neural_embeddings_enabled = old_neural

    # 3. 5+ card soft Batch Set/Subset Prior + Disk_RefFallback -> Batch_Confirmed DINOv2 caching + Tier 5 skip-reason audit
    batch_mem: dict[Any, Any] = {}
    # Seed 5 confirmed cards in `2025 Topps Stadium Club` inside batch_visual_memory
    for idx_c in range(1, 6):
        k_mem = (vg.canonical_set_key("2025 Topps Stadium Club"), vg.canonical_subset_key("Base", "2025 Topps Stadium Club"), str(idx_c))
        batch_mem[k_mem] = {
            "set": "2025 Topps Stadium Club",
            "subset": "Base",
            "front_vec": np.ones(64, dtype=np.float32),
            "back_vec": np.ones(64, dtype=np.float32),
            "front_desc": {"global_vec": np.ones(384, dtype=np.float32) / np.sqrt(384)},
        }

    # Test Disk_RefFallback -> Batch_Confirmed caching with front_desc +Vis 72% non-overwrite + Tier 5 skip reason
    f_im = _render_synthetic_card_front(w=300, h=420)
    b_im = _render_synthetic_card_back(w=300, h=420, card_num="10", player="SHOHEI OHTANI")
    desc_vec = np.ones(384, dtype=np.float32) / np.sqrt(384)
    fake_desc = {"global_vec": desc_vec}

    monkeypatch.setattr(
        vg,
        "_verify_candidate_whole_image",
        lambda *a, **kw: {
            "has_ref": True,
            "sim": 0.892,
            "source": "Disk_RefFallback",
            "front_rel": "2025_Topps_Stadium_Club/Base/10_F.jpg",
            "back_rel": "",
        },
    )
    # Simulate parallel matcher returning 0.72 confidence on a confirmed 0.892 DINOv2 identity match!
    monkeypatch.setattr(
        vg,
        "match_front_to_templates",
        lambda *a, **kw: ("Sepia", 0.72, "Sepia(0.72) | Base(0.69)", False, 0, 0, 0, "", ""),
    )
    monkeypatch.setattr(
        vg,
        "verify_and_correct_parallel_match",
        lambda *a, **kw: {
            "subset": "Sepia",
            "score": 0.72,
            "top3_str": "Sepia(0.72)",
            "front_rel": "",
            "back_rel": "",
            "note": "ParVerify(Sepia)",
            "is_ambiguous": False,
        },
    )

    sc_df = _build_prepared_checklist_df(
        [
            {"Set": "2025 Topps Stadium Club", "Subset": "Base", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers"},
            {"Set": "2025 Topps Stadium Club", "Subset": "Sepia", "Card Number": "10", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers"},
        ]
    )
    res_vis = vg.identify_and_verify_card_pipeline(
        front_img=f_im,
        front_box=(10, 10, 290, 410),
        back_oriented=b_im,
        back_box=(10, 10, 290, 410),
        ocr_bundle={
            "full_lines": ["10", "SHOHEI OHTANI", "LOS ANGELES DODGERS", "MLBPA", "STADIUM CLUB"],
            "header_norm": ["10", "SHOHEI OHTANI"],
            "header_inv": [],
            "corner_zoom": ["10"],
            "ricoh_0deg": [],
        },
        active_root_df=sc_df,
        parallels_map={("2025 Topps Stadium Club", "10", vg.norm("Shohei Ohtani")): ["Base", "Sepia"]},
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        batch_visual_memory=batch_mem,
        precomputed_front_desc=fake_desc,
    )

    # Strict Vis 72% Non-Overwrite Assertions
    assert float(res_vis["id_vis_sim"]) == pytest.approx(0.892, abs=1e-3)
    assert float(res_vis["parallel_conf"]) == pytest.approx(0.72, abs=1e-2)
    assert float(res_vis["Template_Similarity"]) == pytest.approx(0.892, abs=1e-3), (
        f"Template_Similarity was overwritten by parallel_conf=0.72: {res_vis['Template_Similarity']}"
    )
    assert "low_vis_sim" not in str(res_vis.get("Review_Reason", ""))

    # Disk_RefFallback -> Batch_Confirmed cached with front_desc in batch_visual_memory
    cached_keys = [k for k in batch_mem.keys() if isinstance(k, tuple) and len(k) == 3 and k[2] == "10"]
    assert cached_keys, "Expected confirmed Disk_RefFallback card #10 to be cached in batch_visual_memory"
    assert batch_mem[cached_keys[0]].get("front_desc") is not None

    # 4. Independent portrait vs. landscape rotation memory
    # Portrait learned=180 must NOT be applied to a landscape (360x250) card!
    landscape_upright = Image.new("RGB", (360, 250), (240, 240, 236))
    arr_l = np.array(landscape_upright)
    arr_l[:35, :35] = (15, 15, 15)  # Upright marker at top-left (0 deg)
    landscape_upright = Image.fromarray(arr_l)

    def _ocr_landscape(np_im):
        h_i, w_i = np_im.shape[:2]
        if w_i > h_i and float(np.mean(np_im[:20, :20])) < 100.0:
            return [{"text": "TOPPS BASEBALL MLBPA", "conf": 0.98, "bw": 200, "bh": 20, "cy": 0.85}]
        return [{"text": "X", "conf": 0.30, "bw": 15, "bh": 15, "cy": 0.15}]

    monkeypatch.setattr(vg, "_run_rapidocr_detailed", _ocr_landscape)
    monkeypatch.setattr(vg, "_run_rapidocr_lines", lambda im_np: [x["text"] for x in _ocr_landscape(im_np)])

    sig_orient = inspect.signature(vg.extract_back_ocr_and_orient)
    orient_kw: dict[str, Any] = {"preferred_angle": 180}
    if "preferred_angle_by_orient" in sig_orient.parameters:
        orient_kw["preferred_angle_by_orient"] = {"portrait": 180, "landscape": 0}
    elif "learned_rotations" in sig_orient.parameters:
        orient_kw["learned_rotations"] = {"portrait": 180, "landscape": 0}
    oriented_l, b_l = vg.extract_back_ocr_and_orient(landscape_upright, **orient_kw)
    assert b_l["back_rotation_angle"] == 0
    assert oriented_l.size == (360, 250)

    # 5. Tier 5 timing & skip-reason audit on unconfirmed low-confidence card (no API key)
    monkeypatch.setattr(vg, "_verify_candidate_whole_image", lambda *a, **kw: {"has_ref": True, "sim": 0.42})
    monkeypatch.setattr(
        vg,
        "_extract_enhanced_back_and_front_ocr",
        lambda *a, **kw: {"full_lines": ["UNKNOWN"], "header_norm": [], "header_inv": [], "corner_zoom": [], "ricoh_0deg": []},
    )
    monkeypatch.setattr(vg, "_search_set_visually", lambda *a, **kw: None)
    monkeypatch.delenv("CARDSIGHT_API_KEY", raising=False)

    res_t5 = vg.identify_and_verify_card_pipeline(
        front_img=f_im,
        front_box=(10, 10, 290, 410),
        back_oriented=b_im,
        back_box=(10, 10, 290, 410),
        ocr_bundle={"full_lines": ["BLURRY"], "header_norm": [], "header_inv": [], "corner_zoom": [], "ricoh_0deg": []},
        active_root_df=sc_df,
        parallels_map={},
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
    )
    assert "t5_cs" in res_t5["Phase_Timings"]
    assert str(res_t5.get("t5_skip_reason") or "") != ""


# ==============================================================================
# AREA 5: TWO-PHASE COMMIT (LOCK GUARD, DEFERRED EDITS, SINGLE SYNC, PHASE 2)
# ==============================================================================
def _create_stage1_uncommitted_batch(
    sandbox_env: SimpleNamespace,
    batch_name: str,
    sku: str,
    *,
    card_num: str = "1",
    player: str = "Aaron Judge",
    set_name: str = "2026 Topps Baseball",
    subset: str = "Base",
    front_rgb: tuple[int, int, int] = (30, 110, 210),
    back_rgb: tuple[int, int, int] = (210, 60, 40),
) -> tuple[Path, Path, Path, Path]:
    from Core.config import BATCH_MANIFEST_COLUMNS, build_card_image_filenames

    inc_dir = sandbox_env.incoming_dir / batch_name
    inc_dir.mkdir(parents=True, exist_ok=True)
    raw_f = inc_dir / f"PS_{sku}_F.png"
    raw_b = inc_dir / f"PS_{sku}_B.png"
    Image.new("RGB", (600, 840), front_rgb).save(raw_f, format="PNG", compress_level=1)
    Image.new("RGB", (600, 840), back_rgb).save(raw_b, format="PNG", compress_level=1)

    b_dir = sandbox_env.batches_dir / batch_name
    prev_dir = b_dir / "_previews"
    prev_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 560), front_rgb).save(prev_dir / f"{sku}_F.webp", format="WEBP")
    Image.new("RGB", (400, 560), back_rgb).save(prev_dir / f"{sku}_B.webp", format="WEBP")

    def_f, def_b, _ = build_card_image_filenames(set_name, subset, card_num, player, sku, ext=".png")

    row = {c: "" for c in BATCH_MANIFEST_COLUMNS}
    row.update(
        {
            "Scan_Order": "1",
            "SKU": sku,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": set_name,
            "Subset_Parallel": subset,
            "Card_Number": f"#{card_num}",
            "Player": player,
            "Team": "New York Yankees",
            "Copy_Number": "1",
            "Grading_Notes": "Stage-1 Fast ID (grading deferred)",
            "Template_Similarity": "0.910",
            "OCR_Confidence": "220",
            "Front_File": def_f,
            "Back_File": def_b,
            "Corners_File": "",
            "Source_Batch": batch_name,
            "Source_PDF": f"{raw_f.name}+{raw_b.name}",
            "Date_Added": "2026-12-03 13:30",
            "Label_Printed": "False",
            "Print Label": "Yes",
        }
    )
    pd.DataFrame([row]).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    items_meta = {
        sku: {
            "sku": sku,
            "batch_name": batch_name,
            "queue_order": 1,
            "created_at": "2026-12-03T13:30:00",
            "fast_id_only": True,
            "is_fb_swapped": False,
            "fb_swap_reason": "",
            "preview_f_path": f"_previews/{sku}_F.webp",
            "preview_b_path": f"_previews/{sku}_B.webp",
            "raw_front_path": str(raw_f),
            "raw_back_path": str(raw_b),
            "deferred_front_file": def_f,
            "deferred_back_file": def_b,
            "pending_rename": True,
            "front_rotation_cw": 0,
            "back_rotation_cw": 0,
            "id_vis_sim": 0.91,
            "parallel_conf": 0.72,
            "outside_scope_filter": False,
            "phase_timings": {"total_s": 0.25, "grade_s": 0.0},
        }
    }
    (b_dir / "batch_items_metadata.json").write_text(json.dumps(items_meta, indent=2), encoding="utf-8")
    (b_dir / "batch_ingest_report.json").write_text(
        json.dumps({"batch_name": batch_name, "source_folder": str(inc_dir)}, indent=2),
        encoding="utf-8",
    )
    return b_dir, inc_dir, raw_f, raw_b


def test_area5_hard_guard_rejects_batch_locked_by_active_scan_ingest_worker(
    sandbox_env: SimpleNamespace,
):
    import Core.database as db

    b_dir, _, _, _ = _create_stage1_uncommitted_batch(sandbox_env, "Locked_Batch_1", "1000101")

    # Simulate active worker slot_2 running scan_ingest on Locked_Batch_1
    lane_state_file = sandbox_env.cache_sys_dir / "job_state_slot_2.json"
    lane_meta_file = sandbox_env.cache_sys_dir / "job_meta_slot_2.json"
    now_ep = time.time()
    lane_state_file.write_text(
        json.dumps(
            {
                "lane": "slot_2",
                "status": "RUNNING",
                "job_type": "scan_ingest",
                "title": "Scanning Locked_Batch_1",
                "pid": os.getpid(),
                "start_epoch": now_ep,
                "updated_epoch": now_ep,
            }
        ),
        encoding="utf-8",
    )
    lane_meta_file.write_text(
        json.dumps(
            {
                "lane": "slot_2",
                "job_type": "scan_ingest",
                "batch_name": "Locked_Batch_1",
                "payload": {"batch_name": "Locked_Batch_1"},
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    res_locked = db.commit_batches(["Locked_Batch_1"], move_images=True, wait_phase2=False)
    assert res_locked.get("success") is False
    assert "Locked_Batch_1" in (res_locked.get("locked_batches") or [])
    assert not sandbox_env.inv_file.exists() or db.load_inventory_df().empty

    # HTTP `/api/batches/commit` must also reject with 409 Conflict
    st_http, body_http, _ = _call_hub_http("POST", "/api/batches/commit", {"batchNames": ["Locked_Batch_1"]})
    assert st_http == 409
    assert body_http.get("success") is False

    # Clean up active lane state and test `.batch_processing.lock` live-PID guard
    lane_state_file.unlink(missing_ok=True)
    lane_meta_file.unlink(missing_ok=True)
    lock_p = b_dir / ".batch_processing.lock"
    lock_p.write_text(json.dumps({"pid": os.getpid(), "batch_name": "Locked_Batch_1"}), encoding="utf-8")
    res_lockfile = db.commit_batches(["Locked_Batch_1"], move_images=True, wait_phase2=False)
    assert res_lockfile.get("success") is False
    assert "Locked_Batch_1" in (res_lockfile.get("locked_batches") or [])


def test_area5_two_phase_commit_deferred_edits_fb_swap_dedupe_single_sync_and_phase2(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.commit_pipeline as cp
    import Core.database as db

    chk_df = pd.DataFrame(
        [
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Gold Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": ""},
        ]
    )
    chk_df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")

    # Batch A: front is BLUE (30, 110, 210), back is RED (210, 60, 40)
    b_dir_a, inc_dir_a, raw_f_a, raw_b_a = _create_stage1_uncommitted_batch(
        sandbox_env,
        "Commit_Batch_A",
        "1000201",
        card_num="1",
        player="Aaron Judge",
        subset="Base",
        front_rgb=(30, 110, 210),
        back_rgb=(210, 60, 40),
    )
    b_dir_b, inc_dir_b, _, _ = _create_stage1_uncommitted_batch(
        sandbox_env,
        "Commit_Batch_B",
        "1000202",
        card_num="1",
        player="Aaron Judge",
        subset="Base",
        front_rgb=(40, 180, 90),
        back_rgb=(180, 180, 180),
    )

    # 1. Verify `/static/batches/Commit_Batch_A/<deferred_front_file>` serves Stage-1 WebP preview seamlessly!
    from urllib.parse import quote as _url_quote

    meta_a0 = json.loads((b_dir_a / "batch_items_metadata.json").read_text(encoding="utf-8"))
    def_f_a0 = meta_a0["1000201"]["deferred_front_file"]
    st_static, static_bytes, static_hdrs = _call_hub_http(
        "GET", f"/static/batches/Commit_Batch_A/{_url_quote(def_f_a0, safe='')}"
    )
    assert st_static == 200 and len(static_bytes) > 20

    # Verify `_discover_uncommitted_batches` hydrates Stage-1 metadata fields
    st_batches, batches_payload, _ = _call_hub_http("GET", "/api/batches?batch=Commit_Batch_A")
    assert st_batches == 200
    b_entry = next(b for b in batches_payload if b["batchName"] == "Commit_Batch_A")
    card_hydrated = b_entry["cards"][0]
    assert "preview_f_path" in card_hydrated
    assert float(card_hydrated.get("id_vis_sim", 0.0)) == pytest.approx(0.91, abs=1e-2)

    # 2. Deferred Guided Review edit + F/B swap via `POST /api/batches/update`
    st_upd, upd_body, _ = _call_hub_http(
        "POST",
        "/api/batches/update",
        {
            "batchName": "Commit_Batch_A",
            "deferRenames": True,
            "cards": [
                {
                    "SKU": "1000201",
                    "Set": "2026 Topps Baseball",
                    "Subset_Parallel": "Gold Foil",
                    "Card_Number": "#1",
                    "Player": "Aaron Judge",
                    "swapFb": True,
                    "is_fb_swapped": True,
                }
            ],
        },
    )
    assert st_upd == 200 and upd_body.get("success") is True
    meta_a_after = json.loads((b_dir_a / "batch_items_metadata.json").read_text(encoding="utf-8"))
    assert meta_a_after["1000201"]["pending_rename"] is True
    assert meta_a_after["1000201"]["is_fb_swapped"] is True
    # Raw files in Incoming_Scans still untouched before commit!
    assert raw_f_a.exists() and raw_b_a.exists()

    # 3. Spy on `sync_inventory_copy_numbers_and_files`, `os.replace`, and Phase 2 spawn
    sync_calls: list[int] = []
    orig_sync = db.sync_inventory_copy_numbers_and_files

    def _spy_sync(*a, **kw):
        sync_calls.append(1)
        return orig_sync(*a, **kw)

    monkeypatch.setattr(db, "sync_inventory_copy_numbers_and_files", _spy_sync)
    if hasattr(cp, "sync_inventory_copy_numbers_and_files"):
        monkeypatch.setattr(cp, "sync_inventory_copy_numbers_and_files", _spy_sync)

    replace_calls: list[tuple[str, str]] = []
    orig_replace = os.replace

    def _spy_replace(src, dst):
        replace_calls.append((str(src), str(dst)))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)

    # First verify non-blocking Phase 1 (`wait_phase2=False`) spawns detached Phase 2 Popen
    popen_calls: list[Any] = []

    class _DummyProc:
        pid = 99991

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: popen_calls.append((cmd, kw)) or _DummyProc(),
    )

    res_p1 = db.commit_batches(
        ["Commit_Batch_A", "Commit_Batch_B"],
        move_images=True,
        wait_phase2=False,
        recalculate_sales_strategy=False,
    )
    assert res_p1.get("success") is True
    assert res_p1.get("committed_cards") == 2
    # MUST run sync_inventory_copy_numbers_and_files EXACTLY ONCE across multi-batch commit!
    assert len(sync_calls) == 1, f"Expected sync_inventory_copy_numbers_and_files once, got {len(sync_calls)}"
    assert len(popen_calls) == 1, "Expected Phase 1 to spawn 1 detached Phase 2 worker when wait_phase2=False"
    assert len(replace_calls) >= 1, "Expected fast os.replace calls during Phase 1"

    # Verify deferred rename ("Gold Foil") + F/B swap materialized in `_My_Collection`
    inv_df = db.load_inventory_df()
    assert len(inv_df) == 2
    row_201 = inv_df[inv_df["SKU"] == "1000201"].iloc[0]
    assert row_201["Subset"] == "Gold Foil"
    assert row_201["Print Label"] == "Yes"
    set_col_dir = sandbox_env.reviewed_dir / "2026_Topps_Baseball"
    final_f_201 = set_col_dir / row_201["Front_File"]
    final_b_201 = set_col_dir / row_201["Back_File"]
    assert final_f_201.is_file() and final_b_201.is_file()
    # Because F/B was swapped, final_f_201 must carry the RED (210, 60, 40) pixels and final_b_201 the BLUE pixels!
    with Image.open(final_f_201) as im_f_chk:
        mean_rgb_f = np.asarray(im_f_chk.convert("RGB")).mean(axis=(0, 1))
        assert mean_rgb_f[0] > 170 and mean_rgb_f[2] < 90, f"Expected swapped RED front image, got {mean_rgb_f}"

    # 4. Idempotent partial re-commit protection: re-committing Commit_Batch_A + 1 new batch C must NOT duplicate 1000201!
    b_dir_c, inc_dir_c, _, _ = _create_stage1_uncommitted_batch(
        sandbox_env, "Commit_Batch_C", "1000203", card_num="2", player="Juan Soto"
    )
    # Remove _COMMITTED.lock on A to simulate an interrupted partial retry where 1000201 is already in .committed_skus.json & Inventory.csv
    (b_dir_a / "_COMMITTED.lock").unlink(missing_ok=True)

    proto_calls: list[int] = []
    cache_inv_calls: list[str] = []
    monkeypatch.setattr(
        db,
        "_record_committed_cards_to_prototype_bank",
        lambda items, *a, **kw: proto_calls.append(len(items)) or len(items),
    )
    if hasattr(cp, "_record_committed_cards_to_prototype_bank"):
        monkeypatch.setattr(
            cp,
            "_record_committed_cards_to_prototype_bank",
            lambda items, *a, **kw: proto_calls.append(len(items)) or len(items),
        )
    import Core.vision_grader as vg

    monkeypatch.setattr(
        vg,
        "invalidate_all_visual_caches",
        lambda *a, **kw: cache_inv_calls.append("invalidated"),
    )

    res_recommit = db.commit_batches(
        ["Commit_Batch_A", "Commit_Batch_C"],
        move_images=True,
        wait_phase2=True,
        recalculate_sales_strategy=False,
    )
    assert res_recommit.get("success") is True
    inv_after = db.load_inventory_df()
    skus_after = inv_after["SKU"].astype(str).tolist()
    assert skus_after.count("1000201") == 1, f"Duplicate SKU 1000201 inserted on partial re-commit: {skus_after}"
    assert set(skus_after) == {"1000201", "1000202", "1000203"}

    # Phase 2 (`wait_phase2=True`) archived Batch C + Incoming_Scans/Commit_Batch_C and refreshed caches
    assert not b_dir_c.exists() or (sandbox_env.processed_archive_dir / "Commit_Batch_C").exists() or any(
        p.name.startswith("Commit_Batch_C") for p in sandbox_env.processed_archive_dir.iterdir()
    )
    assert len(cache_inv_calls) >= 1


# ==============================================================================
# AREA 6: `Print Label` PERSISTENCE, MIGRATION, BULK API & STADIUM CLUB DEDUPE
# ==============================================================================
def test_area6_print_label_lifecycle_migration_and_bulk_endpoints(sandbox_env: SimpleNamespace):
    import Core.config as cfg
    import Core.database as db

    # 1. Shared Contract #3: "Print Label" in canonical column schemas
    assert "Print Label" in cfg.INVENTORY_COLUMNS
    assert "Print Label" in cfg.BATCH_MANIFEST_COLUMNS

    # 2. Mixed CSV migration (`Label_Printed`, `Skip_Label`, `Is_Graded`, `Print Label`) WITHOUT losing any "No"!
    mixed_rows = [
        {"SKU": "1000001", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Print Label": "No", "Label_Printed": "False", "Source_Batch": "B1"},
        {"SKU": "1000002", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "2", "Player": "Juan Soto", "Print Label": "", "Label_Printed": "True", "Source_Batch": "B1"},
        {"SKU": "1000003", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "3", "Player": "Mookie Betts", "Print Label": "Yes", "Skip_Label": "True", "Source_Batch": "B1"},
        {"SKU": "1000004", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "4", "Player": "Shohei Ohtani", "Print Label": "", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10", "Source_Batch": "B1"},
        {"SKU": "1000005", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "5", "Player": "Bobby Witt Jr.", "Print Label": "", "Label_Printed": "False", "Source_Batch": "B1"},
        {"SKU": "1000006", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "6", "Player": "Paul Skenes", "Print Label": "Yes", "Label_Printed": "False", "Source_Batch": "B1"},
    ]
    pd.DataFrame(mixed_rows).to_csv(sandbox_env.inv_file, index=False, encoding="utf-8-sig")

    loaded_df = db.load_inventory_df()
    by_sku = {r["SKU"]: r for r in loaded_df.to_dict(orient="records")}
    assert by_sku["1000001"]["Print Label"] == "No"
    assert by_sku["1000002"]["Print Label"] == "No"
    assert by_sku["1000003"]["Print Label"] == "No"
    assert by_sku["1000004"]["Print Label"] == "No"
    assert by_sku["1000005"]["Print Label"] == "Yes"
    assert by_sku["1000006"]["Print Label"] == "Yes"

    # Persist normalized DataFrame
    db.save_inventory_df(loaded_df)

    # 3. Simulated production label print job (`mode="production"`) flips "Yes" -> "No"
    st_lbl, lbl_body, _ = _call_hub_http(
        "POST",
        "/api/labels/generate",
        {"mode": "production", "reprintMode": "unprinted_only", "sourceBatch": "B1"},
    )
    assert st_lbl == 200 and lbl_body.get("success") is True
    assert set(lbl_body.get("printedSkus") or []) == {"1000005", "1000006"}

    after_print_df = db.load_inventory_df()
    assert set(after_print_df["Print Label"].unique().tolist()) == {"No"}, (
        f"All printed/skipped/graded SKUs must now be 'No', got: {after_print_df[['SKU', 'Print Label']].to_dict('records')}"
    )

    # 4. Zero accidental resets across copy-number sync, merge_inventory_updates_by_sku, checklist repair, & routine /api/inventory save!
    synced_df, _ = db.sync_inventory_copy_numbers_and_files(after_print_df, previous_inv_df=after_print_df)
    db.save_inventory_df(synced_df)
    db.merge_inventory_updates_by_sku(
        pd.DataFrame([{"SKU": "1000005", "Raw_Price": "4.50"}]),
        columns_to_merge=["Raw_Price"],
    )

    if hasattr(db, "_repair_inventory_names_from_checklist"):
        chk_df = pd.DataFrame(
            [{"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": str(i), "Player": p, "Team": "MLB", "Print Run": "", "Attributes": ""} for i, p in enumerate(["Aaron Judge", "Juan Soto", "Mookie Betts", "Shohei Ohtani", "Bobby Witt Jr.", "Paul Skenes"], 1)]
        )
        chk_df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")
        db._repair_inventory_names_from_checklist()

    # Routine `/api/inventory` save updating price (label identity unchanged) must NOT reset Print Label to "Yes"!
    cur_rows = db.load_inventory_df().to_dict(orient="records")
    cur_rows[0]["Raw_Price"] = "9.99"
    cur_rows[0]["Rec_Sale_Price"] = "11.99"
    st_inv, inv_body, _ = _call_hub_http("POST", "/api/inventory", cur_rows)
    assert st_inv == 200 and inv_body.get("success") is True

    post_ops_df = db.load_inventory_df()
    assert set(post_ops_df["Print Label"].unique().tolist()) == {"No"}, (
        "Routine sync/merge/repair/price-save reset Print Label!"
    )

    # 5. Bulk `/api/labels/set-print-label` endpoint: SKU list, range string, and cutoff SKU
    st_bulk1, b1_body, _ = _call_hub_http(
        "POST",
        "/api/labels/set-print-label",
        {"skus": ["1000001-1000003", "1000006"], "print_label": "Yes"},
    )
    assert st_bulk1 == 200 and b1_body.get("success") is True
    df_b1 = db.load_inventory_df().set_index("SKU")
    assert df_b1.loc["1000001", "Print Label"] == "Yes"
    assert df_b1.loc["1000002", "Print Label"] == "Yes"
    assert df_b1.loc["1000003", "Print Label"] == "Yes"
    assert df_b1.loc["1000005", "Print Label"] == "No"
    assert df_b1.loc["1000006", "Print Label"] == "Yes"

    # Cutoff SKU (`cutoff_sku="1000003"` -> SKUs <= 1000003 flipped to "No")
    st_bulk2, b2_body, _ = _call_hub_http(
        "POST",
        "/api/labels/set-print-label",
        {"cutoff_sku": "1000003", "print_label": "No"},
    )
    assert st_bulk2 == 200 and b2_body.get("success") is True
    df_b2 = db.load_inventory_df().set_index("SKU")
    assert df_b2.loc["1000001", "Print Label"] == "No"
    assert df_b2.loc["1000002", "Print Label"] == "No"
    assert df_b2.loc["1000003", "Print Label"] == "No"
    assert df_b2.loc["1000006", "Print Label"] == "Yes"


def test_area6_dedupe_stadium_club_batch_209_to_143_preserving_print_label_no(
    sandbox_env: SimpleNamespace,
):
    from Core.config import INVENTORY_COLUMNS, build_card_image_filenames
    import Core.database as db
    from tools.dedupe_stadium_club_batch import dedupe_batch_inventory_rows

    batch_id = "Penny_Sleeves_-_12022026_-_142231"
    target_set = "2025 Topps Stadium Club"
    set_dir = sandbox_env.reviewed_dir / "2025_Topps_Stadium_Club"
    set_dir.mkdir(parents=True, exist_ok=True)

    rows_209: list[dict[str, str]] = []
    sku_num = 1005001

    # Create 143 unique physical cards in `Penny_Sleeves_-_12022026_-_142231`:
    # - Cards 1..66 were accidentally committed TWICE (66 duplicate rows -> 143 + 66 = 209 total rows!).
    # - On cards 1..30, the first commit was already printed (`Print Label = "No"`), while the
    #   partial re-commit row defaulted to `Print Label = "Yes"` — dedupe MUST preserve `"No"`!
    # - On cards 31..50, the second row had `Print Label = "No"` while the first had `"Yes"` — MUST also preserve `"No"`!
    for card_idx in range(1, 144):
        sku_1 = f"{sku_num:07d}"
        sku_num += 1
        cnum = str(card_idx)
        player = f"Stadium Player {card_idx}"
        sub = "Sepia" if card_idx % 5 == 0 else "Base"
        f1, b1, _ = build_card_image_filenames(target_set, sub, cnum, player, sku_1, ext=".png")
        (set_dir / f1).write_bytes(b"PNGDATA1")
        (set_dir / b1).write_bytes(b"PNGDATA1B")

        first_pl = "No" if card_idx <= 30 else "Yes"
        rec1 = {c: "" for c in INVENTORY_COLUMNS}
        rec1.update(
            {
                "SKU": sku_1,
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Set": target_set,
                "Subset": sub,
                "Card Number": cnum,
                "Player": player,
                "Team": "MLB",
                "Copy_Number": "1",
                "Front_File": f1,
                "Back_File": b1,
                "Date_Added": "2026-12-02",
                "Source_Batch": batch_id,
                "Print Label": first_pl,
                "Label_Printed": "True" if first_pl == "No" else "False",
            }
        )
        rows_209.append(rec1)

    for dup_idx in range(1, 67):
        sku_2 = f"{sku_num:07d}"
        sku_num += 1
        cnum = str(dup_idx)
        player = f"Stadium Player {dup_idx}"
        sub = "Sepia" if dup_idx % 5 == 0 else "Base"
        f2, b2, _ = build_card_image_filenames(target_set, sub, cnum, player, sku_2, ext=".png")
        (set_dir / f2).write_bytes(b"PNGDATA2")
        (set_dir / b2).write_bytes(b"PNGDATA2B")

        second_pl = "No" if (31 <= dup_idx <= 50) else "Yes"
        rec2 = {c: "" for c in INVENTORY_COLUMNS}
        rec2.update(
            {
                "SKU": sku_2,
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Set": target_set,
                "Subset": sub,
                "Card Number": cnum,
                "Player": player,
                "Team": "MLB",
                "Copy_Number": "2",
                "Front_File": f2,
                "Back_File": b2,
                "Date_Added": "2026-12-02",
                "Source_Batch": batch_id,
                "Print Label": second_pl,
                "Label_Printed": "True" if second_pl == "No" else "False",
            }
        )
        rows_209.append(rec2)

    assert len(rows_209) == 209
    pd.DataFrame(rows_209).to_csv(sandbox_env.inv_file, index=False, encoding="utf-8-sig")
    sha_before_dry = hashlib.sha256(sandbox_env.inv_file.read_bytes()).hexdigest()

    # 1. Dry-run (`apply=False`) MUST NOT mutate CSV or create `.bak.csv`
    dry_res = dedupe_batch_inventory_rows(
        sandbox_env.inv_file,
        source_batch=batch_id,
        target_set=target_set,
        apply=False,
    )
    assert hashlib.sha256(sandbox_env.inv_file.read_bytes()).hexdigest() == sha_before_dry
    assert list(sandbox_env.inv_file.parent.glob("*.bak.csv")) == []
    removed_dry = dry_res.get("duplicates_removed", dry_res.get("removed_count", dry_res.get("duplicates_found", 0)))
    assert int(removed_dry) == 66, f"Expected dry-run to find 66 duplicates (209->143), got: {dry_res}"

    # 2. Apply (`apply=True`) creates timestamped `.bak.csv`, reduces 209 -> 143, preserves "No", re-syncs Copy_Number
    apply_res = dedupe_batch_inventory_rows(
        sandbox_env.inv_file,
        source_batch=batch_id,
        target_set=target_set,
        apply=True,
    )
    bak_files = list(sandbox_env.inv_file.parent.glob("*.bak.csv"))
    assert len(bak_files) >= 1, "Expected timestamped .bak.csv backup before apply"
    assert int(apply_res.get("removed_count", apply_res.get("duplicates_removed", 66))) == 66

    deduped_df = db.load_inventory_df()
    assert len(deduped_df) == 143, f"Expected 143 unique cards after dedupe, got {len(deduped_df)}"

    by_cnum = {str(r["Card Number"]).strip(): r for r in deduped_df.to_dict(orient="records")}
    assert len(by_cnum) == 143
    for idx_no in range(1, 51):
        assert by_cnum[str(idx_no)]["Print Label"] == "No", (
            f"Card #{idx_no} lost 'Print Label' == 'No' during dedupe!"
        )
    for idx_yes in range(51, 144):
        assert by_cnum[str(idx_yes)]["Print Label"] == "Yes"
    # Surviving card image files remain intact & Copy_Number == "1"
    for r in by_cnum.values():
        assert str(r["Copy_Number"]).strip() == "1"
        assert (set_dir / r["Front_File"]).is_file()


# ==============================================================================
# CROSS-WORKER FULL PIPELINE INTEGRATION (UNMOCKED ID -> REVIEW -> COMMIT -> LABELS -> STAGE-2)
# ==============================================================================
def test_full_pipeline_unmocked_ingest_review_commit_labels_and_stage2_prep(
    sandbox_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
):
    """
    End-to-end cross-worker seam verification without mocking `identify_and_verify_card_pipeline`:
      1. `/api/jobs/start-batch-fanout` forwards `scope_filters` + `fast_id_only` cleanly.
      2. `process_scan_batch(fast_id_only=True, scope_filters=...)` runs `@fast-ingest` coarse prep
         + `@matcher-cmp` `compile_scoped_checklist` + real `identify_and_verify_card_pipeline`
         + CMP auto-harvest into `cmp_code_index.json`.
      3. `/api/batches/update` records deferred Guided Review edits without touching raw scans.
      4. `commit_batches(..., wait_phase2=True)` materializes canonical `_My_Collection` images,
         archives batch & raw scans, and writes `Inventory.csv` (`Print Label == "Yes"`).
      5. `/api/labels/generate` (`mode="production"`) flips `Print Label` -> `"No"`.
      6. `cli.run_grading_valuation_sale_prep_job` executes Stage-2 deferred grading + `_C.jpg`
         corner sheet generation + offline valuation/ROI while preserving `Print Label == "No"`.
    """
    import Core.batch_processor as bp
    from Core import cmp_indexer
    import Core.database as db
    import Core.vision_grader as vg
    import cli

    # 1. Verify `/api/jobs/start-batch-fanout` forwards `scopeFilters` & `fastIdOnly`
    captured_fanout: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cli,
        "start_batch_scan_fanout",
        lambda **kw: captured_fanout.append(kw) or {"success": True, "dispatched_count": 1, "dispatched": []},
        raising=False,
    )
    monkeypatch.setattr(
        cli,
        "start_or_queue_background_job",
        lambda **kw: captured_fanout.append(kw) or {"success": True, "lane": "slot_1", "pid": 12345},
    )
    scope_rules = [{"set": "2025 Topps Stadium Club", "exclude_card_types": ["Autograph"]}]
    st_job, job_body, _ = _call_hub_http(
        "POST",
        "/api/jobs/start",
        {
            "jobType": "scan_ingest",
            "scopeFilters": scope_rules,
            "fastIdOnly": True,
            "payload": {"batch_name": "E2E_Full_Batch", "estimated_total": 1},
        },
    )
    assert st_job == 200 and job_body.get("success") is True
    assert captured_fanout, "Expected /api/jobs/start to invoke cli job dispatcher"
    dispatched_pl = captured_fanout[-1].get("payload") or captured_fanout[-1]
    assert dispatched_pl.get("scope_filters") == scope_rules
    assert dispatched_pl.get("fast_id_only") is True

    # 2. Seed checklist + reference image for real `identify_and_verify_card_pipeline`
    chk_df = pd.DataFrame(
        [
            {
                "Set": "2025 Topps Stadium Club",
                "Subset": "Base",
                "Card Number": "25",
                "Player": "Mookie Betts",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": "525",
                "Front_Downloaded": "Yes",
                "Back_Downloaded": "Yes",
                "TCDB_Image_Status": "Complete",
            },
            {
                "Set": "2025 Topps Stadium Club",
                "Subset": "Sepia",
                "Card Number": "25",
                "Player": "Mookie Betts",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": "526",
                "Front_Downloaded": "Yes",
                "Back_Downloaded": "Yes",
                "TCDB_Image_Status": "Complete",
            },
        ]
    )
    chk_df.to_csv(sandbox_env.checklist_file, index=False, encoding="utf-8-sig")

    ref_dir = sandbox_env.ref_lib_dir / "2025_Topps_Stadium_Club"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref_f = ref_dir / "[2025_Topps_Stadium_Club]_[Base]_[#25]_[Mookie_Betts]_F.png"
    ref_b = ref_dir / "[2025_Topps_Stadium_Club]_[Base]_[#25]_[Mookie_Betts]_B.png"
    front_pil = _render_synthetic_card_front(ref_f, w=600, h=840, center_rgb=(35, 95, 195))
    back_pil = _render_synthetic_card_back(ref_b, w=600, h=840, cmp_code="CMP065432", card_num="25", player="MOOKIE BETTS")

    inc_batch = sandbox_env.incoming_dir / "E2E_Full_Batch"
    inc_batch.mkdir(parents=True, exist_ok=True)
    front_pil.save(inc_batch / "PS_0001_F.png", format="PNG")
    back_pil.save(inc_batch / "PS_0001_B.png", format="PNG")

    # Deterministic fast OCR lines so RapidOCR ONNX doesn't have to read tiny PIL bitmap font
    ocr_det = [
        {"text": "2025 TOPPS STADIUM CLUB", "conf": 0.99, "bw": 220, "bh": 22, "cy": 0.10},
        {"text": "25", "conf": 0.99, "bw": 40, "bh": 22, "cy": 0.12},
        {"text": "MOOKIE BETTS", "conf": 0.99, "bw": 180, "bh": 22, "cy": 0.18},
        {"text": "LOS ANGELES DODGERS", "conf": 0.98, "bw": 200, "bh": 18, "cy": 0.24},
        {"text": "THE TOPPS COMPANY INC MLBPA CMP065432", "conf": 0.98, "bw": 260, "bh": 16, "cy": 0.90},
    ]
    monkeypatch.setattr(vg, "_run_rapidocr_detailed", lambda _im: ocr_det)
    monkeypatch.setattr(vg, "_run_rapidocr_lines", lambda _im: [d["text"] for d in ocr_det])
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)

    prep_chk_df = _build_prepared_checklist_df(chk_df.to_dict(orient="records"))
    par_map_e2e = {("2025 Topps Stadium Club", "25", vg.norm("Mookie Betts")): ["Base", "Sepia"]}
    tmpl_cat_e2e, rev_cards_e2e, rev_pars_e2e = vg.index_set_templates_and_reviewed_cards(
        scope_filters=scope_rules
    )

    out_dir, man_df = bp.process_scan_batch(
        source_folder=inc_batch,
        batch_name="E2E_Full_Batch",
        root_df=prep_chk_df,
        parallels_map=par_map_e2e,
        template_catalog=tmpl_cat_e2e,
        reviewed_by_card=rev_cards_e2e,
        reviewed_parallels=rev_pars_e2e,
        scope_filters=scope_rules,
        fast_id_only=True,
    )
    assert len(man_df) == 1
    sku = str(man_df.iloc[0]["SKU"]).strip()
    assert man_df.iloc[0]["Set"] == "2025 Topps Stadium Club"
    assert man_df.iloc[0]["Player"] == "Mookie Betts"
    assert man_df.iloc[0]["Print Label"] == "Yes"

    # CMP065432 auto-harvested into cmp_code_index.json!
    cmp_hit = cmp_indexer.lookup_cmp_code("CMP065432")
    assert cmp_hit is not None and cmp_hit["set"] == "2025 Topps Stadium Club"

    # 3. Guided Review deferred edit (`Base` -> `Sepia`)
    st_u, u_body, _ = _call_hub_http(
        "POST",
        "/api/batches/update",
        {
            "batchName": "E2E_Full_Batch",
            "deferRenames": True,
            "cards": [{"SKU": sku, "Set": "2025 Topps Stadium Club", "Subset_Parallel": "Sepia", "Card_Number": "#25", "Player": "Mookie Betts"}],
        },
    )
    assert st_u == 200 and u_body.get("success") is True

    # 4. Two-Phase Commit (`wait_phase2=True`)
    c_res = db.commit_batches(["E2E_Full_Batch"], move_images=True, wait_phase2=True, recalculate_sales_strategy=False)
    assert c_res.get("success") is True and c_res.get("committed_cards") == 1
    inv_1 = db.load_inventory_df()
    assert len(inv_1) == 1
    assert inv_1.iloc[0]["Subset"] == "Sepia"
    assert inv_1.iloc[0]["Print Label"] == "Yes"

    # 5. Production label print flips `Print Label` -> `"No"`
    st_l, l_body, _ = _call_hub_http(
        "POST",
        "/api/labels/generate",
        {"mode": "production", "reprintMode": "unprinted_only", "sourceBatch": "E2E_Full_Batch"},
    )
    assert st_l == 200 and l_body.get("printedSkus") == [sku]
    assert db.load_inventory_df().iloc[0]["Print Label"] == "No"

    # 6. Stage-2 `run_grading_valuation_sale_prep_job` populates deferred grades + `_C.jpg` AND keeps `Print Label == "No"`!
    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *a, **kw: {
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Centering_LR": "51/49",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Grading_Notes": "Clean Stage-2 grade",
        },
    )
    prep_res = cli.run_grading_valuation_sale_prep_job(
        {"source_batch": "E2E_Full_Batch", "ungraded_only": True, "regenerate_corner_sheets": True}
    )
    assert prep_res.get("success") is True
    assert prep_res.get("graded_count") == 1

    inv_final = db.load_inventory_df()
    row_f = inv_final.iloc[0]
    assert str(row_f["Est_PSA"]).strip() == "10"
    assert str(row_f["Corners_File"]).strip().endswith("_C.jpg")
    assert (sandbox_env.reviewed_dir / "2025_Topps_Stadium_Club" / row_f["Corners_File"]).is_file()
    assert row_f["Print Label"] == "No", "Stage-2 grading/valuation/sale prep must preserve Print Label == 'No'!"

