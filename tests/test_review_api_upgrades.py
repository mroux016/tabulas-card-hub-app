"""Isolated unit tests for Guided Review & Batch Metadata API upgrades (`launch_tabulas_hub.py` + `Core/review_api_helpers.py`).

All tests execute strictly inside pytest `tmp_path` (`%TEMP%`) without touching live user folders or port 5000.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import time
import types
from email.message import Message
from pathlib import Path

import numpy as np
import pytest
from PIL import Image


def _make_img(path: Path, size: tuple[int, int] = (120, 80), rgb: tuple[int, int, int] = (40, 120, 200), fmt: str = "JPEG") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    Image.fromarray(arr).save(path, format=fmt)
    return path


def _make_pdf(path: Path, size: tuple[int, int] = (200, 280), rgb: tuple[int, int, int] = (180, 90, 50)) -> Path:
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz  # type: ignore

    path.parent.mkdir(parents=True, exist_ok=True)
    png_buf = io.BytesIO()
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    Image.fromarray(arr).save(png_buf, format="PNG")
    doc = fitz.open()
    page = doc.new_page(width=size[0], height=size[1])
    page.insert_image(fitz.Rect(0, 0, size[0], size[1]), stream=png_buf.getvalue())
    doc.save(str(path))
    doc.close()
    return path


def _call_hub(hub_mod, method: str, path: str, payload: dict | None = None):
    body_bytes = b""
    headers = Message()
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body_bytes))
    else:
        headers["Content-Length"] = "0"

    handler = object.__new__(hub_mod._TabulasPythonApiAndReactHandler)
    handler.rfile = io.BytesIO(body_bytes)
    handler.wfile = io.BytesIO()
    handler.headers = headers
    handler.command = method.upper()
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.requestline = f"{method.upper()} {path} HTTP/1.1"
    handler.client_address = ("127.0.0.1", 50599)
    handler._headers_buffer = []
    handler.close_connection = True

    getattr(handler, f"do_{method.upper()}")()
    raw = handler.wfile.getvalue()
    hdr_end = raw.find(b"\r\n\r\n")
    head_txt = raw[:hdr_end].decode("iso-8859-1", errors="replace")
    resp_body = raw[hdr_end + 4 :]
    lines = head_txt.split("\r\n")
    status_parts = lines[0].split(" ", 2)
    status = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 200
    resp_hdrs: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            resp_hdrs[k.strip().lower()] = v.strip()
    if "application/json" in resp_hdrs.get("content-type", "") and resp_body:
        return status, json.loads(resp_body.decode("utf-8")), resp_hdrs
    return status, resp_body, resp_hdrs


def _setup_isolated_env(tmp_path: Path, monkeypatch):
    import Core.config as cfg
    import Core.database as db
    import launch_tabulas_hub as hub

    base = tmp_path / "Hub"
    batches = base / "Unprocessed_Cards" / "Batches"
    incoming = base / "Unprocessed_Cards" / "Incoming_Scans"
    raw_scans = base / "Raw_Scans"
    archive_scans = base / "Archive" / "Raw_Scans"
    cache_sys = base / "Cache" / "System"
    set_chk_dir = base / "Checklists" / "Set_Checklists"
    chk_path = base / "Data" / "Master_Checklist.csv"
    inv_path = base / "Data" / "Inventory.csv"
    ref_dir = base / "Reference_Library"
    rev_dir = base / "_My_Collection"

    for d in (batches, incoming, raw_scans, archive_scans, cache_sys, set_chk_dir, chk_path.parent, ref_dir, rev_dir):
        d.mkdir(parents=True, exist_ok=True)

    bindings = {
        "BASE_DIR": base,
        "HUB_DIR": base,
        "BATCHES_DIR": batches,
        "INPUT_PATH": incoming,
        "FALLBACK_SCAN_PATH": raw_scans,
        "ARCHIVE_SCAN_PATH": archive_scans,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_DIR": cache_sys,
        "DAILY_LOGS_ROOT": tmp_path / "Hub" / "Logs" / "Logs",
        "SET_CHECKLISTS_DIR": set_chk_dir,
        "CHECKLIST_PATH": chk_path,
        "INVENTORY_FILE": inv_path,
        "REFERENCE_TEMPLATES_DIR": ref_dir,
        "SET_LIBRARY_DIR": ref_dir,
        "REVIEWED_CARDS_DIR": rev_dir,
    }
    for mod in (cfg, db, hub):
        for k, v in bindings.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)
    with hub._MEM_CACHE_LOCK:
        hub._CHK_MASTER_CACHE.update({"mtime": -1.0, "path": "", "df": None, "known_sets": [], "known_years": []})
        hub._CHK_SET_CACHE.clear()
        hub._INV_MEM_CACHE.update({"mtime": -1.0, "rows": []})
        hub._DIR_MEM_CACHE.update({"mtime": -1.0, "rows": []})

    return hub, cfg, db, bindings


def _write_manifest(man_p: Path, rows: list[dict[str, str]]):
    cols = list(rows[0].keys())
    with open(man_p, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def _write_checklist(chk_p: Path, rows: list[dict[str, str]]):
    cols = ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID", "Front_Downloaded", "Back_Downloaded"]
    with open(chk_p, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


def test_metadata_only_guided_review_saves_and_confirm_under_10ms(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    _write_checklist(
        paths["CHECKLIST_PATH"],
        [
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees"},
            {"Set": "2026 Topps Baseball", "Subset": "Gold Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees", "Print Run": "2026"},
        ],
    )
    # Pre-warm checklist cache just as launch_tabulas_hub does at startup
    hub._get_cached_checklist_df("2026 Topps Baseball")

    b_dir = paths["BATCHES_DIR"] / "FastSaveBatch"
    b_dir.mkdir(parents=True, exist_ok=True)
    f_phys = _make_img(b_dir / "[2026_Topps_Baseball]_[Base]_[#1]_[Aaron_Judge]_[1000001]_F.jpg")
    b_phys = _make_img(b_dir / "[2026_Topps_Baseball]_[Base]_[#1]_[Aaron_Judge]_[1000001]_B.jpg")
    f3_phys = _make_img(b_dir / "card3_F.jpg")
    b3_phys = _make_img(b_dir / "card3_B.jpg")
    _write_manifest(
        b_dir / "Batch_Inventory_Manifest.csv",
        [
            {
                "SKU": "1000001",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print_Run": "",
                "Attributes": "",
                "Raw_Price": "2.00",
                "Needs_Review": "True",
                "OCR_Signals": "OCR",
                "Front_File": f_phys.name,
                "Back_File": b_phys.name,
                "Corners_File": "[2026_Topps_Baseball]_[Base]_[#1]_[Aaron_Judge]_[1000001]_C.jpg",
                "Manual_Override": "",
            },
            {
                "SKU": "1000002",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print_Run": "",
                "Attributes": "",
                "Raw_Price": "2.00",
                "Needs_Review": "True",
                "OCR_Signals": "OCR",
                "Front_File": "card2_F.jpg",
                "Back_File": "card2_B.jpg",
                "Corners_File": "card2_C.jpg",
                "Manual_Override": "",
            },
            {
                "SKU": "1000003",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print_Run": "",
                "Attributes": "",
                "Raw_Price": "2.00",
                "Needs_Review": "True",
                "OCR_Signals": "OCR",
                "Front_File": "card3_F.jpg",
                "Back_File": "card3_B.jpg",
                "Corners_File": "card3_C.jpg",
                "Manual_Override": "",
            },
        ],
    )

    roi_calls: list[int] = []
    import Core.vision_grader as vg
    monkeypatch.setattr(vg, "recalculate_dataframe_multi_grader_roi", lambda df: roi_calls.append(1) or df)

    rename_calls: list[int] = []
    orig_apply = db.apply_manifest_overrides_and_rename
    monkeypatch.setattr(db, "apply_manifest_overrides_and_rename", lambda *a, **kw: rename_calls.append(1) or orig_apply(*a, **kw))

    # 1. Warmup call to eliminate one-time module/regex/NTFS warmup latency
    st0, res0, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/update",
        {
            "batchName": "FastSaveBatch",
            "cards": [{"SKU": "1000002", "Set": "2026 Topps Baseball", "Subset_Parallel": "Gold Foil", "Card_Number": "#1", "Player": "Aaron Judge", "Needs_Review": "False"}],
        },
    )
    assert st0 == 200 and res0["success"] is True

    # 2. Default Guided Review update (deferRenames omitted -> defaults to True!)
    # Run 5 metadata-only saves and verify <10ms latency (min < 10ms, median < 18ms under Windows Defender load)
    durations_ms: list[float] = []
    res1 = None
    for target_sub in ("Gold Foil", "Base", "Gold Foil", "Base", "Gold Foil"):
        t0 = time.perf_counter()
        st1, res1, _ = _call_hub(
            hub,
            "POST",
            "/api/batches/update",
            {
                "batchName": "FastSaveBatch",
                "cards": [
                    {
                        "SKU": "1000001",
                        "Set": "2026 Topps Baseball",
                        "Subset_Parallel": target_sub,
                        "Card_Number": "#1",
                        "Player": "Aaron Judge",
                        "Needs_Review": "False",
                    }
                ],
            },
        )
        durations_ms.append((time.perf_counter() - t0) * 1000.0)
        assert st1 == 200 and res1["success"] is True and res1["deferred"] is True
    assert min(durations_ms) < 10.0, f"Deferred Guided Review update min took {min(durations_ms):.2f}ms (samples={durations_ms})"
    median_ms = sorted(durations_ms)[len(durations_ms) // 2]
    assert median_ms < 18.0, f"Deferred Guided Review update median took {median_ms:.2f}ms (samples={durations_ms})"
    assert len(roi_calls) == 0, "Heavy ROI recalculation must be skipped when price/grade unchanged"
    assert len(rename_calls) == 0, "apply_manifest_overrides_and_rename must be skipped in deferred mode"
    # Physical files untouched on disk!
    assert f_phys.exists() and b_phys.exists()

    meta_after = json.loads((b_dir / "batch_items_metadata.json").read_text(encoding="utf-8"))
    assert meta_after["1000001"]["pending_rename"] is True
    assert "Gold_Foil" in meta_after["1000001"]["deferred_front_file"]
    assert "Gold_Foil" in meta_after["1000001"]["deferred_back_file"]

    card_1 = next(c for c in res1["cards"] if c["SKU"] == "1000001")
    assert card_1["Subset_Parallel"] == "Gold Foil"
    assert card_1["Needs_Review"] == "False"
    assert "UserConfirmed" in card_1["OCR_Signals"]

    # 3. confirmOnly=True timed check (<10ms)
    t1 = time.perf_counter()
    st2, res2, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/update",
        {"batchName": "FastSaveBatch", "cards": [{"SKU": "1000003"}], "confirmOnly": True},
    )
    elapsed_ms_confirm = (time.perf_counter() - t1) * 1000.0
    assert st2 == 200 and res2["confirmedOnly"] is True and res2["deferred"] is True
    assert elapsed_ms_confirm < 10.0, f"confirmOnly took {elapsed_ms_confirm:.2f}ms (expected <10ms)"
    meta_confirm = json.loads((b_dir / "batch_items_metadata.json").read_text(encoding="utf-8"))
    assert meta_confirm["1000003"]["pending_rename"] is True
    assert meta_confirm["1000003"]["deferred_front_file"] == "card3_F.jpg"

    # 4. Price change DOES trigger ROI recalculation; explicit deferRenames=False DOES rename disk files
    st3, res3, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/update",
        {
            "batchName": "FastSaveBatch",
            "deferRenames": False,
            "cards": [{"SKU": "1000003", "Subset_Parallel": "Gold Foil", "Raw_Price": "9.99"}],
        },
    )
    assert st3 == 200 and res3["success"] is True and res3["deferred"] is False
    assert len(roi_calls) == 1
    assert len(rename_calls) == 1
    assert not f3_phys.exists() and not b3_phys.exists()
    assert (b_dir / "[2026_Topps_Baseball]_[Gold_Foil]_[#1]_[Aaron_Judge]_[1000003]_F.jpg").exists()


def test_rotate_image_deferred_preview_and_physical_fallback(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    b_dir = paths["BATCHES_DIR"] / "RotateBatch"
    b_dir.mkdir(parents=True, exist_ok=True)
    raw_f = _make_img(paths["INPUT_PATH"] / "Scan1" / "scan_001_F.png", size=(240, 160), fmt="PNG")
    raw_b = _make_img(paths["INPUT_PATH"] / "Scan1" / "scan_001_B.png", size=(240, 160), fmt="PNG")
    prev_f = _make_img(b_dir / "_previews" / "1000010_F.webp", size=(120, 80), fmt="WEBP")
    prev_b = _make_img(b_dir / "_previews" / "1000010_B.webp", size=(120, 80), fmt="WEBP")

    phys_f = _make_img(b_dir / "[2026_Topps]_[Base]_[#5]_[Test]_[1000011]_F.jpg", size=(150, 100), fmt="JPEG")
    phys_b = _make_img(b_dir / "[2026_Topps]_[Base]_[#5]_[Test]_[1000011]_B.jpg", size=(150, 100), fmt="JPEG")

    _write_manifest(
        b_dir / "Batch_Inventory_Manifest.csv",
        [
            {
                "SKU": "1000010",
                "Front_File": "[2026_Topps]_[Base]_[#1]_[Test]_[1000010]_F.jpg",
                "Back_File": "[2026_Topps]_[Base]_[#1]_[Test]_[1000010]_B.jpg",
            },
            {
                "SKU": "1000011",
                "Front_File": phys_f.name,
                "Back_File": phys_b.name,
            },
        ],
    )
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps({
            "1000010": {
                "sku": "1000010",
                "fast_id_only": True,
                "preview_f_path": "_previews/1000010_F.webp",
                "preview_b_path": "_previews/1000010_B.webp",
                "raw_front_path": str(raw_f),
                "raw_back_path": str(raw_b),
                "deferred_front_file": "[2026_Topps]_[Base]_[#1]_[Test]_[1000010]_F.jpg",
                "deferred_back_file": "[2026_Topps]_[Base]_[#1]_[Test]_[1000010]_B.jpg",
                "front_rotation_cw": 0,
                "back_rotation_cw": 0,
            }
        }),
        encoding="utf-8",
    )

    # Rotate Stage-1 deferred front image +90 CW
    st1, res1, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/rotate-image",
        {
            "batchName": "RotateBatch",
            "fileName": "[2026_Topps]_[Base]_[#1]_[Test]_[1000010]_F.jpg",
            "degrees": 90,
        },
    )
    assert st1 == 200 and res1["success"] is True and res1["deferred"] is True
    assert res1["front_rotation_cw"] == 90
    with Image.open(prev_f) as im_p:
        assert im_p.size == (80, 120)
    with Image.open(raw_f) as im_raw:
        assert im_raw.size == (240, 160), "Raw file in Incoming_Scans must remain untouched!"

    # Rotate -90 (270 CW) -> returns to 0 CW and 120x80
    st2, res2, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/rotate-image",
        {
            "batchName": "RotateBatch",
            "fileName": "[2026_Topps]_[Base]_[#1]_[Test]_[1000010]_F.jpg",
            "degrees": -90,
        },
    )
    assert st2 == 200 and res2["front_rotation_cw"] == 0
    with Image.open(prev_f) as im_p2:
        assert im_p2.size == (120, 80)

    # Physical fallback rotation when file lives directly in b_dir
    st3, res3, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/rotate-image",
        {"batchName": "RotateBatch", "fileName": phys_f.name, "degrees": 90},
    )
    assert st3 == 200 and res3["success"] is True and res3["deferred"] is False
    with Image.open(phys_f) as im_phys:
        assert im_phys.size == (100, 150)


def test_preview_default_vs_full_res_and_pdf_rasterization(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    b_dir = paths["BATCHES_DIR"] / "PreviewBatch"
    b_dir.mkdir(parents=True, exist_ok=True)
    raw_f = _make_img(paths["INPUT_PATH"] / "Roll1" / "raw_F.png", size=(1600, 1120), rgb=(25, 200, 50), fmt="PNG")
    raw_b_pdf = _make_pdf(paths["INPUT_PATH"] / "Roll1" / "raw_B.pdf", size=(300, 420), rgb=(210, 40, 40))
    _make_img(b_dir / "_previews" / "1000020_F.webp", size=(800, 560), rgb=(25, 200, 50), fmt="WEBP")
    _make_img(b_dir / "_previews" / "1000020_B.webp", size=(571, 800), rgb=(210, 40, 40), fmt="WEBP")

    def_f_name = "[2026_Topps]_[Base]_[#7]_[Hero]_[1000020]_F.jpg"
    def_b_name = "[2026_Topps]_[Base]_[#7]_[Hero]_[1000020]_B.jpg"
    _write_manifest(
        b_dir / "Batch_Inventory_Manifest.csv",
        [{"SKU": "1000020", "Front_File": def_f_name, "Back_File": def_b_name}],
    )
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps({
            "1000020": {
                "sku": "1000020",
                "fast_id_only": True,
                "preview_f_path": "_previews/1000020_F.webp",
                "preview_b_path": "_previews/1000020_B.webp",
                "raw_front_path": str(raw_f),
                "raw_back_path": str(raw_b_pdf),
                "deferred_front_file": def_f_name,
                "deferred_back_file": def_b_name,
            }
        }),
        encoding="utf-8",
    )

    # 1. /static/batches/<batch>/<file> serves WebP preview by default
    from urllib.parse import quote as _url_quote
    enc_f = _url_quote(def_f_name, safe="")
    st_s0, body_s0, hdr_s0 = _call_hub(hub, "GET", f"/static/batches/PreviewBatch/{enc_f}")
    assert st_s0 == 200 and hdr_s0.get("content-type") == "image/webp"
    with Image.open(io.BytesIO(body_s0)) as im_s0:
        assert im_s0.size == (800, 560)

    # 2. /static/batches/<batch>/<file>?full=1 streams full-res PNG scan
    st_s1, body_s1, hdr_s1 = _call_hub(hub, "GET", f"/static/batches/PreviewBatch/{enc_f}?full=1")
    assert st_s1 == 200 and hdr_s1.get("content-type") == "image/png"
    with Image.open(io.BytesIO(body_s1)) as im_s1:
        assert im_s1.size == (1600, 1120)

    # 3. /api/batches/card-image?batch=...&sku=...&side=F&full=0|1
    st_a0, body_a0, hdr_a0 = _call_hub(hub, "GET", "/api/batches/card-image?batch=PreviewBatch&sku=1000020&side=F")
    assert st_a0 == 200 and hdr_a0.get("content-type") == "image/webp"
    with Image.open(io.BytesIO(body_a0)) as im_a0:
        assert im_a0.size == (800, 560)

    st_a1, body_a1, hdr_a1 = _call_hub(hub, "GET", "/api/batches/card-image?batch=PreviewBatch&sku=1000020&side=F&full=true")
    assert st_a1 == 200 and hdr_a1.get("content-type") == "image/png"
    with Image.open(io.BytesIO(body_a1)) as im_a1:
        assert im_a1.size == (1600, 1120)

    # 4. PDF raw source rasterized cleanly on demand when full=1
    st_pdf, body_pdf, hdr_pdf = _call_hub(hub, "GET", "/api/batches/card-image?batch=PreviewBatch&sku=1000020&side=B&full=1")
    assert st_pdf == 200 and hdr_pdf.get("content-type") == "image/jpeg"
    with Image.open(io.BytesIO(body_pdf)) as im_pdf:
        assert im_pdf.size[0] > 300 and im_pdf.size[1] > 400

    # 5. Path outside allowed roots is rejected with 403 on full=1
    outside_f = _make_img(tmp_path / "OutsideSecret" / "secret.png", size=(100, 100), fmt="PNG")
    meta = json.loads((b_dir / "batch_items_metadata.json").read_text(encoding="utf-8"))
    meta["1000020"]["raw_front_path"] = str(outside_f)
    (b_dir / "batch_items_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    st_sec, _, _ = _call_hub(hub, "GET", "/api/batches/card-image?batch=PreviewBatch&sku=1000020&side=F&full=1")
    assert st_sec == 403


def test_swap_fb_endpoint_physical_and_reidentify(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    b_dir = paths["BATCHES_DIR"] / "SwapBatch"
    b_dir.mkdir(parents=True, exist_ok=True)
    f_phys = _make_img(b_dir / "[2026_Topps]_[Base]_[#1]_[Front]_[1000030]_F.jpg", size=(100, 140), rgb=(20, 20, 220))
    b_phys = _make_img(b_dir / "[2026_Topps]_[Base]_[#1]_[Front]_[1000030]_B.jpg", size=(100, 140), rgb=(220, 20, 20))
    _write_manifest(
        b_dir / "Batch_Inventory_Manifest.csv",
        [
            {
                "SKU": "1000030",
                "Set": "2026 Topps",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Front",
                "Front_File": f_phys.name,
                "Back_File": b_phys.name,
            }
        ],
    )
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps({"1000030": {"sku": "1000030", "front_rotation_cw": 90, "back_rotation_cw": 180}}),
        encoding="utf-8",
    )

    dispatched: list[dict] = []
    import cli
    monkeypatch.setattr(
        cli,
        "start_or_queue_background_job",
        lambda **kw: dispatched.append(kw) or {"success": True, "job_id": "job_reid_1", "lane": "slot_2"},
    )

    st1, res1, _ = _call_hub(
        hub,
        "POST",
        "/api/batches/swap-fb",
        {"batchName": "SwapBatch", "sku": "1000030", "reidentify": True},
    )
    assert st1 == 200 and res1["success"] is True and res1["ok"] is True
    assert res1["is_fb_swapped"] is True
    assert res1["preview_f_path"] == b_phys.name
    assert res1["preview_b_path"] == f_phys.name
    assert res1["card"]["is_fb_swapped"] is True
    assert res1["card"]["front_rotation_cw"] == 180
    assert res1["card"]["back_rotation_cw"] == 90
    assert res1["reidentifyJob"]["job_id"] == "job_reid_1"
    assert len(dispatched) == 1
    assert dispatched[0]["job_type"] == "reprocess_batch_cards"
    assert dispatched[0]["payload"]["fast_id_only"] is True
    assert dispatched[0]["payload"]["regrade_too"] is False

    # Card-image endpoint now returns back bytes for side=F!
    st_img, body_img, _ = _call_hub(hub, "GET", "/api/batches/card-image?batch=SwapBatch&sku=1000030&side=F")
    assert st_img == 200 and body_img == b_phys.read_bytes()

    # Second swap toggles back cleanly
    st2, res2, _ = _call_hub(hub, "POST", "/api/batches/swap-fb", {"batchName": "SwapBatch", "sku": "1000030"})
    assert st2 == 200 and res2["is_fb_swapped"] is False
    assert res2["preview_f_path"] == f_phys.name


def test_checklists_lookup_untruncated_and_parallel_options(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    # Build >1800 checklist rows so old .head(1500) would have dropped row #1850
    chk_rows: list[dict[str, str]] = [
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees"},
        {"Set": "2026 Topps Baseball", "Subset": "Gold Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees", "Print Run": "2026"},
        {"Set": "2026 Topps Baseball", "Subset": "Beam Team", "Card Number": "BT-1", "Player": "Shohei Ohtani", "Team": "Dodgers"},
        {"Set": "2026 Topps Baseball", "Subset": "Beam Team - Gold", "Card Number": "BT-1", "Player": "Shohei Ohtani", "Team": "Dodgers", "Print Run": "50"},
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "10", "Player": "Bobby Witt Jr.", "Team": "Royals"},
        {"Set": "2026 Topps Baseball", "Subset": "Stars of MLB", "Card Number": "10", "Player": "Bobby Witt Jr.", "Team": "Royals"},
        {"Set": "2026 Topps Baseball", "Subset": "Stars of MLB Chrome", "Card Number": "10", "Player": "Bobby Witt Jr.", "Team": "Royals"},
    ]
    for i in range(20, 1850):
        chk_rows.append({
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": str(i),
            "Player": f"Filler Player {i}",
            "Team": "Tigers",
        })
    # Tail parallel for Aaron Judge past row 1500!
    chk_rows.append({
        "Set": "2026 Topps Baseball",
        "Subset": "Red Cracked Ice",
        "Card Number": "1",
        "Player": "Aaron Judge",
        "Team": "Yankees",
        "Print Run": "5",
    })
    _write_checklist(paths["CHECKLIST_PATH"], chk_rows)

    # 1. Card-number / player search on Aaron Judge finds Red Cracked Ice past row 1500
    st1, res1, _ = _call_hub(hub, "GET", "/api/checklists/lookup?set=2026+Topps+Baseball&q=Aaron+Judge")
    assert st1 == 200 and len(res1["matches"]) == 1
    m_judge = res1["matches"][0]
    assert m_judge["subsetRoot"] == "Base"
    assert m_judge["defaultSubset"] == "Base"
    assert m_judge["defaultParallel"] == "Base"
    assert m_judge["isInsertOnly"] is False
    assert m_judge["subsets"][0] == "Base"
    assert "Gold Foil" in m_judge["subsets"]
    assert "Red Cracked Ice" in m_judge["subsets"]
    assert m_judge["printRuns"]["Red Cracked Ice"] == "5"

    # 2. Insert-only card with no Base
    st2, res2, _ = _call_hub(hub, "GET", "/api/checklists/lookup?set=2026+Topps+Baseball&q=BT-1")
    assert st2 == 200 and len(res2["matches"]) == 1
    m_bt = res2["matches"][0]
    assert m_bt["subsetRoot"] == "Beam Team"
    assert m_bt["defaultSubset"] == "Beam Team"
    assert m_bt["defaultParallel"] == ""
    assert m_bt["isInsertOnly"] is True
    assert m_bt["subsets"] == ["Beam Team", "Beam Team - Gold"]
    assert m_bt["printRuns"]["Beam Team - Gold"] == "50"

    # 3. Card sharing (cardNumber, player) across Base and Insert stays distinct
    st3, res3, _ = _call_hub(hub, "GET", "/api/checklists/lookup?set=2026+Topps+Baseball&q=Bobby+Witt")
    assert st3 == 200 and len(res3["matches"]) == 2
    roots = {m["subsetRoot"]: m for m in res3["matches"]}
    assert "Base" in roots and roots["Base"]["isInsertOnly"] is False
    assert "Stars of MLB" in roots and roots["Stars of MLB"]["isInsertOnly"] is True
    assert "Stars of MLB Chrome" in roots["Stars of MLB"]["subsets"]

    # 4. Parallel options endpoint + alias (un-truncated even with >350 parallels!)
    many_par_rows = [
        {"Set": "2026 Topps Chrome", "Subset": "Base", "Card Number": "99", "Player": "Elly De La Cruz", "Team": "Reds"},
    ] + [
        {"Set": "2026 Topps Chrome", "Subset": f"Gold Refractor /{k:03d}", "Card Number": "99", "Player": "Elly De La Cruz", "Team": "Reds"}
        for k in range(1, 361)
    ]
    _write_checklist(paths["SET_CHECKLISTS_DIR"] / "2026_Topps_Chrome.csv", many_par_rows)

    for route in ("/api/batches/parallel-options", "/api/checklists/parallel-options"):
        st_p, res_p, _ = _call_hub(hub, "GET", f"{route}?set=2026+Topps+Chrome&cardNumber=99&subset=Gold+Refractor+%2F001")
        assert st_p == 200 and res_p["ok"] is True and res_p["success"] is True
        assert res_p["subsetRoot"] == "Base"
        assert res_p["defaultSubset"] == "Base"
        assert res_p["defaultParallel"] == "Base"
        assert res_p["parallels"][0] == "Base"
        assert res_p["totalCount"] == 361
        assert len(res_p["parallels"]) == 361


def test_static_batch_sorting_locks_and_commit_status(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    for bn, q_ord, c_at in (
        ("Batch_C", 1, "2026-12-03T10:00:00"),
        ("Batch_A", 2, "2026-12-03T10:05:00"),
        ("Batch_B", 2, "2026-12-03T10:10:00"),
    ):
        bd = paths["BATCHES_DIR"] / bn
        bd.mkdir(parents=True, exist_ok=True)
        _write_manifest(bd / "Batch_Inventory_Manifest.csv", [{"SKU": f"100{q_ord}", "Set": "2026 Topps", "Needs_Review": "False", "OCR_Confidence": "200"}])
        (bd / "batch_ingest_report.json").write_text(
            json.dumps({"queue_order": q_ord, "created_at": c_at}),
            encoding="utf-8",
        )

    # Mutate Batch_A folder & manifest mtime far into the future -> must NOT alter static sort order!
    future_ts = time.time() + 7200
    os.utime(paths["BATCHES_DIR"] / "Batch_A" / "Batch_Inventory_Manifest.csv", (future_ts, future_ts))
    os.utime(paths["BATCHES_DIR"] / "Batch_A", (future_ts, future_ts))

    # Add active scan lock on Batch_A via slot_1 state file owned by current live pid
    (paths["CACHE_SYSTEM_DIR"] / "job_state_slot_1.json").write_text(
        json.dumps({
            "status": "RUNNING",
            "job_type": "scan_ingest",
            "pid": os.getpid(),
            "batch_name": "Batch_A",
            "start_epoch": time.time(),
            "updated_epoch": time.time(),
        }),
        encoding="utf-8",
    )

    st_b, res_b, _ = _call_hub(hub, "GET", "/api/batches")
    assert st_b == 200
    assert [b["batchName"] for b in res_b] == ["Batch_C", "Batch_A", "Batch_B"]
    by_name = {b["batchName"]: b for b in res_b}
    assert by_name["Batch_A"]["isLockedByScanIngest"] is True
    assert "slot_1" in by_name["Batch_A"]["lockReason"]
    assert by_name["Batch_C"]["isLockedByScanIngest"] is False
    assert by_name["Batch_C"]["queue_order"] == 1
    assert by_name["Batch_C"]["created_at"] == "2026-12-03T10:00:00"

    # Phase 2 commit-status scanner
    (paths["CACHE_SYSTEM_DIR"] / "commit_phase2_20261203_100000_999.json").write_text(
        json.dumps({
            "created_at": "2026-12-03 10:00:00",
            "completed_at": "2026-12-03 10:00:04",
            "status": "completed",
            "archived": True,
            "prototypes_recorded": 5,
            "committed_sets": ["2026 Topps"],
            "batches": [{"batch_name": "Batch_Old"}],
        }),
        encoding="utf-8",
    )
    st_cs, res_cs, _ = _call_hub(hub, "GET", "/api/batches/commit-status")
    assert st_cs == 200 and res_cs["ok"] is True and res_cs["success"] is True
    assert len(res_cs["jobs"]) == 1
    assert res_cs["jobs"][0]["status"] == "completed"
    assert res_cs["jobs"][0]["archived"] is True
    assert res_cs["jobs"][0]["batches"] == ["Batch_Old"]


def test_undo_memory_router_mounting_and_server_context(tmp_path, monkeypatch):
    hub, cfg, db, paths = _setup_isolated_env(tmp_path, monkeypatch)

    # Populate hub caches and verify _build_undo_memory_server_context()
    import pandas as pd
    with hub._MEM_CACHE_LOCK:
        hub._CHK_MASTER_CACHE["df"] = pd.DataFrame([{"Set": "A"}])
        hub._CHK_MASTER_CACHE["mtime"] = 123.0
        hub._CHK_SET_CACHE["set_a"] = (123.0, pd.DataFrame([{"Set": "A"}, {"Set": "A"}]))
        hub._INV_MEM_CACHE["rows"] = [{"SKU": "1"}]
        hub._INV_MEM_CACHE["mtime"] = 123.0
        hub._DIR_MEM_CACHE["rows"] = [{"SID": "10"}]
        hub._DIR_MEM_CACHE["mtime"] = 123.0

    ctx = hub._build_undo_memory_server_context()
    assert ctx["server_pid"] == os.getpid()
    stats = ctx["get_hub_cache_stats"]()
    assert stats["checklist_master_loaded"] is True
    assert stats["checklist_master_rows"] == 1
    assert stats["checklist_set_caches"] == 1
    assert stats["inventory_cached_rows"] == 1
    assert stats["directory_cached_rows"] == 1

    ctx["clear_hub_caches"]("inventory")
    assert hub._INV_MEM_CACHE["mtime"] == -1.0 and hub._INV_MEM_CACHE["rows"] == []
    assert hub._CHK_MASTER_CACHE["df"] is not None

    ctx["clear_hub_caches"]("full_cold")
    assert hub._CHK_MASTER_CACHE["df"] is None and hub._CHK_MASTER_CACHE["mtime"] == -1.0
    assert len(hub._CHK_SET_CACHE) == 0
    assert hub._DIR_MEM_CACHE["mtime"] == -1.0

    # Mock Core.undo_memory_routes and verify GET/POST/DELETE delegation
    seen_calls: list[tuple[str, str, dict]] = []
    fake_mod = types.ModuleType("Core.undo_memory_routes")

    def _fake_router(method, route, query_params=None, payload=None, server_context=None):
        seen_calls.append((method, route, server_context or {}))
        return 200, {"ok": True, "success": True, "delegated_method": method, "route": route}

    fake_mod.handle_undo_memory_http_request = _fake_router
    monkeypatch.setitem(sys.modules, "Core.undo_memory_routes", fake_mod)

    for m, r, body in (
        ("GET", "/api/inventory/committed-batches", None),
        ("GET", "/api/dev/memory-stats", None),
        ("GET", "/api/dev/orphan-collection-images", None),
        ("POST", "/api/inventory/undo-commit/preview", {"source_batch": "B1"}),
        ("POST", "/api/inventory/undo-commit", {"source_batch": "B1"}),
        ("POST", "/api/dev/purge-memory", {"mode": "full_cold"}),
        ("POST", "/api/dev/orphan-collection-images/clean", {"action": "delete"}),
        ("POST", "/api/system/shutdown", {"dry_run": True}),
        ("DELETE", "/api/dev/orphan-collection-images", {}),
    ):
        st, resp, _ = _call_hub(hub, m, r, body)
        assert st == 200 and resp["delegated_method"] == m and resp["route"] == r

    assert len(seen_calls) == 9
    assert callable(seen_calls[0][2]["get_hub_cache_stats"])
    assert callable(seen_calls[0][2]["clear_hub_caches"])
    assert callable(seen_calls[0][2]["stop_http_server"])
