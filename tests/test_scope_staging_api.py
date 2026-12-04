"""Isolated unit & HTTP tests for `Core/scope_staging.py` and `/api/scan-staging/*` in `launch_tabulas_hub.py`.

All tests run strictly inside pytest `tmp_path` (`%TEMP%`) without touching live user data,
port 5000, or `tcdb.com`.
"""

from __future__ import annotations

import io
import json
import sys
import time
import types
from email.message import Message
from pathlib import Path

import numpy as np
import pytest
from PIL import Image


def _make_img(path: Path, size: tuple[int, int] = (900, 1260), rgb: tuple[int, int, int] = (30, 110, 210), fmt: str = "PNG") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    Image.fromarray(arr).save(path, format=fmt)
    return path


def _make_two_page_pdf(path: Path, size: tuple[int, int] = (720, 1000)) -> Path:
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz  # type: ignore

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    for rgb in ((200, 40, 40), (40, 40, 200)):
        buf = io.BytesIO()
        arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
        Image.fromarray(arr).save(buf, format="PNG")
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_image(fitz.Rect(0, 0, size[0], size[1]), stream=buf.getvalue())
    doc.save(str(path))
    doc.close()
    return path


def _call_hub(hub_mod, method: str, path: str, payload: dict | None = None, headers_extra: dict[str, str] | None = None):
    body_bytes = b""
    headers = Message()
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body_bytes))
    else:
        headers["Content-Length"] = "0"
    if headers_extra:
        for k, v in headers_extra.items():
            headers[k] = v

    handler = object.__new__(hub_mod._TabulasPythonApiAndReactHandler)
    handler.rfile = io.BytesIO(body_bytes)
    handler.wfile = io.BytesIO()
    handler.headers = headers
    handler.command = method.upper()
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.requestline = f"{method.upper()} {path} HTTP/1.1"
    handler.client_address = ("127.0.0.1", 50598)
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
    import Core.batch_processor as bp
    import Core.config as cfg
    import Core.scope_staging as ss
    import launch_tabulas_hub as hub

    base = tmp_path / "Hub"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    incoming = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    batches = set_lib / "Unprocessed_Cards" / "Batches"
    raw_scans = base / "Raw_Scans"
    data_dir = base / "Data"
    cache_sys = base / "Cache" / "System"
    logs_root = base / "Logs" / "Logs"

    for d in (incoming, batches, raw_scans, data_dir, cache_sys, logs_root, archive_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    bindings = {
        "BASE_DIR": base,
        "HUB_DIR": base,
        "DATA_DIR": data_dir,
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": batches,
        "INPUT_PATH": incoming,
        "FALLBACK_SCAN_PATH": raw_scans,
        "ARCHIVE_DIR": archive_dir,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_DIR": cache_sys,
        "DAILY_LOGS_ROOT": logs_root,
    }
    for mod in (cfg, bp, hub):
        for k, v in bindings.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)
    ss.clear_scope_staging_caches()
    return hub, cfg, ss, bindings


def test_state_partitioning_dual_case_and_under_5ms_warm_with_etag_304(tmp_path, monkeypatch):
    hub, _cfg, ss, paths = _setup_isolated_env(tmp_path, monkeypatch)
    inc = paths["INPUT_PATH"]

    b1 = inc / "PS_Batch_One"
    _make_img(b1 / "PS_0001.png")
    _make_img(b1 / "PS_0002.png")
    _make_img(b1 / "PS_0003.png")  # orphan

    b2 = inc / "TL_Batch_Two"
    _make_img(b2 / "TL_0001.jpg", fmt="JPEG")
    _make_img(b2 / "TL_0002.jpg", fmt="JPEG")

    # Warm-up call populates dir-sig + empty-assignments caches
    st1, body1, hdrs1 = _call_hub(hub, "GET", "/api/scan-staging/state?refresh=1")
    assert st1 == 200
    assert body1["ok"] is True
    assert body1["success"] is True
    assert body1["scoped_batches"] == []
    assert len(body1["unassigned_batches"]) == 2
    rev = body1["revision"]
    assert rev.startswith("ss-")
    assert hdrs1.get("etag") == f'"{rev}"'

    by_name = {b["batch_name"]: b for b in body1["unassigned_batches"]}
    one = by_name["PS_Batch_One"]
    assert one["batchName"] == "PS_Batch_One"
    assert one["card_count"] == 1 and one["cardCount"] == 1
    assert one["png_pair_count"] == 1 and one["pngPairCount"] == 1
    assert one["orphan_count"] == 1 and one["orphanCount"] == 1
    assert len(one["orphan_files"]) == 1 and len(one["orphanFiles"]) == 1
    assert one["holder_counts"] == {"penny_sleeve": 1}
    assert one["holderCounts"] == {"penny_sleeve": 1}
    assert one["holder_badges"] == ["PS:1"] and one["holderBadges"] == ["PS:1"]
    assert one["sample_image_url"] == "/api/scan-staging/sample-image?batch=PS_Batch_One&side=F"

    # Warm GET /api/scan-staging/state must execute in < 5ms
    t0 = time.perf_counter()
    for _ in range(10):
        st_w, body_w, _ = _call_hub(hub, "GET", "/api/scan-staging/state")
        assert st_w == 200
        assert body_w["revision"] == rev
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 10.0
    assert avg_ms < 5.0, f"Expected <5ms warm GET /api/scan-staging/state, got {avg_ms:.2f}ms"

    # ETag 304 Not Modified
    st_304, body_304, hdrs_304 = _call_hub(
        hub, "GET", "/api/scan-staging/state", headers_extra={"If-None-Match": f'"{rev}"'}
    )
    assert st_304 == 304
    assert body_304 == b""
    assert hdrs_304.get("etag") == f'"{rev}"'


def test_sample_image_thumbnail_pdf_full_and_traversal_rejection(tmp_path, monkeypatch):
    hub, _cfg, _ss, paths = _setup_isolated_env(tmp_path, monkeypatch)
    inc = paths["INPUT_PATH"]

    # Outside folder that must NEVER be accessible
    secret_dir = tmp_path / "SecretOutside"
    _make_img(secret_dir / "PS_0001.png")
    _make_img(secret_dir / "PS_0002.png")

    # Image pair batch
    img_batch = inc / "Img_Sample_Batch"
    _make_img(img_batch / "PS_0001.png", size=(1000, 1400), rgb=(220, 50, 50))
    _make_img(img_batch / "PS_0002.png", size=(1000, 1400), rgb=(40, 180, 70))

    # PDF 2-page batch
    pdf_batch = inc / "Pdf_Sample_Batch"
    _make_two_page_pdf(pdf_batch / "Card_001.pdf", size=(600, 840))

    # Empty batch
    (inc / "Empty_Batch").mkdir(parents=True, exist_ok=True)

    # 1. Front & Back thumbnail JPEG <= 480px max edge + ETag 304
    st_f, bytes_f, hdrs_f = _call_hub(hub, "GET", "/api/scan-staging/sample-image?batch=Img_Sample_Batch&side=F")
    assert st_f == 200
    assert hdrs_f.get("content-type") == "image/jpeg"
    im_f = Image.open(io.BytesIO(bytes_f))
    assert max(im_f.size) <= 480
    assert im_f.getpixel((im_f.width // 2, im_f.height // 2))[0] > 180

    st_304, _, _ = _call_hub(
        hub,
        "GET",
        "/api/scan-staging/sample-image?batch=Img_Sample_Batch&side=F",
        headers_extra={"If-None-Match": hdrs_f["etag"]},
    )
    assert st_304 == 304

    st_b, bytes_b, _ = _call_hub(hub, "GET", "/api/scan-staging/sample-image?batch=Img_Sample_Batch&side=B")
    assert st_b == 200
    im_b = Image.open(io.BytesIO(bytes_b))
    assert max(im_b.size) <= 480
    assert im_b.getpixel((im_b.width // 2, im_b.height // 2))[1] > 140

    # 2. full=1 returns full resolution
    st_full, bytes_full, _ = _call_hub(hub, "GET", "/api/scan-staging/sample-image?batch=Img_Sample_Batch&side=F&full=1")
    assert st_full == 200
    im_full = Image.open(io.BytesIO(bytes_full))
    assert im_full.size == (1000, 1400)

    # 3. PDF page 0 (F) and page 1 (B)
    st_pf, bytes_pf, _ = _call_hub(hub, "GET", "/api/scan-staging/sample-image?batch=Pdf_Sample_Batch&side=F")
    assert st_pf == 200
    im_pf = Image.open(io.BytesIO(bytes_pf))
    assert max(im_pf.size) <= 480
    assert im_pf.getpixel((im_pf.width // 2, im_pf.height // 2))[0] > 150

    st_pb, bytes_pb, _ = _call_hub(hub, "GET", "/api/scan-staging/sample-image?batch=Pdf_Sample_Batch&side=B")
    assert st_pb == 200
    im_pb = Image.open(io.BytesIO(bytes_pb))
    assert im_pb.getpixel((im_pb.width // 2, im_pb.height // 2))[2] > 150

    # 4. Path-traversal / unknown / empty rejection -> 404
    for bad in ("../SecretOutside", "..\\SecretOutside", "No_Such_Batch", "Empty_Batch", ""):
        st_bad, err_bad, _ = _call_hub(hub, "GET", f"/api/scan-staging/sample-image?batch={bad}&side=F")
        assert st_bad == 404
        assert err_bad["ok"] is False


def test_assign_edit_unassign_reorder_and_persistence_across_reload(tmp_path, monkeypatch):
    hub, _cfg, ss, paths = _setup_isolated_env(tmp_path, monkeypatch)
    inc = paths["INPUT_PATH"]

    for name in ("Batch_Alpha", "Batch_Beta", "Batch_Gamma"):
        _make_img(inc / name / "PS_0001.png")
        _make_img(inc / name / "PS_0002.png")

    # Invalid scoped assignment with empty rules -> 400
    st_err, _, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/assign",
        {"batch_names": ["Batch_Alpha"], "scope_mode": "scoped", "scope_filters": []},
    )
    assert st_err == 400

    # 1. Assign multi-set scoped rules to Alpha & Beta
    st_a, body_a, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/assign",
        {
            "batch_names": ["Batch_Alpha", "Batch_Beta"],
            "scope_mode": "scoped",
            "scope_filters": [
                {"set": "1993 Topps", "include_subsets": ["Base"], "exclude_parallels": ["Gold"]},
                {"set": "1994 Stadium Club", "mode": "all"},
            ],
            "preset_name": "93-94 Mix",
            "fast_id_only": False,
            "card_size": "standard",
            "default_raw_price": 2.5,
        },
    )
    assert st_a == 200
    assert [b["batch_name"] for b in body_a["unassigned_batches"]] == ["Batch_Gamma"]
    assert [b["batch_name"] for b in body_a["scoped_batches"]] == ["Batch_Alpha", "Batch_Beta"]
    assert [b["batting_order"] for b in body_a["scoped_batches"]] == [1, 2]
    assert body_a["scoped_batches"][0]["scope_mode"] == "scoped"
    assert len(body_a["scoped_batches"][0]["scope_filters"]) == 2
    assert body_a["scoped_batches"][0]["fast_id_only"] is False
    assert body_a["scoped_batches"][0]["card_size"] == "standard"
    assert body_a["scoped_batches"][0]["default_raw_price"] == 2.5

    # 2. Assign Gamma with explicit unscoped_auto=True
    st_g, body_g, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/assign",
        {
            "batch_names": ["Batch_Gamma"],
            "unscoped_auto": True,
            "scope_filters": [{"set": "Should Be Cleared"}],
        },
    )
    assert st_g == 200
    assert body_g["unassigned_batches"] == []
    assert [b["batch_name"] for b in body_g["scoped_batches"]] == ["Batch_Alpha", "Batch_Beta", "Batch_Gamma"]
    assert body_g["scoped_batches"][2]["scope_mode"] == "unscoped_auto"
    assert body_g["scoped_batches"][2]["scope_filters"] == []
    assert body_g["scoped_batches"][2]["batting_order"] == 3

    # 3. Edit Scope on Batch_Alpha preserves batting_order == 1!
    st_e, body_e, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/assign",
        {
            "batch_names": ["Batch_Alpha"],
            "scope_mode": "scoped",
            "scope_filters": [{"set": "1995 Topps", "mode": "all"}],
        },
    )
    assert st_e == 200
    alpha_after = next(b for b in body_e["scoped_batches"] if b["batch_name"] == "Batch_Alpha")
    assert alpha_after["batting_order"] == 1
    assert [r["set"] for r in alpha_after["scope_filters"]] == ["1995 Topps"]

    # 4. Reorder via direction='up' and via ordered_batch_names
    st_r1, body_r1, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/reorder",
        {"batch_name": "Batch_Gamma", "direction": "up"},
    )
    assert st_r1 == 200
    assert [b["batch_name"] for b in body_r1["scoped_batches"]] == ["Batch_Alpha", "Batch_Gamma", "Batch_Beta"]
    assert [b["batting_order"] for b in body_r1["scoped_batches"]] == [1, 2, 3]

    st_r2, body_r2, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/reorder",
        {"ordered_batch_names": ["Batch_Beta", "Batch_Gamma", "Batch_Alpha"]},
    )
    assert st_r2 == 200
    assert [b["batch_name"] for b in body_r2["scoped_batches"]] == ["Batch_Beta", "Batch_Gamma", "Batch_Alpha"]
    assert [b["batting_order"] for b in body_r2["scoped_batches"]] == [1, 2, 3]

    # 5. Persistence across full RAM cache clear / reload
    assign_file = paths["DATA_DIR"] / "batch_scope_assignments.json"
    assert assign_file.is_file()
    ss.clear_scope_staging_caches()
    st_rel, body_rel, _ = _call_hub(hub, "GET", "/api/scan-staging/state")
    assert st_rel == 200
    assert [b["batch_name"] for b in body_rel["scoped_batches"]] == ["Batch_Beta", "Batch_Gamma", "Batch_Alpha"]
    assert [b["batting_order"] for b in body_rel["scoped_batches"]] == [1, 2, 3]

    # 6. Unassign Batch_Gamma -> moves back to unassigned and re-normalizes remaining 1..2
    st_u, body_u, _ = _call_hub(
        hub,
        "POST",
        "/api/scan-staging/unassign",
        {"batch_names": ["Batch_Gamma"]},
    )
    assert st_u == 200
    assert [b["batch_name"] for b in body_u["unassigned_batches"]] == ["Batch_Gamma"]
    assert [b["batch_name"] for b in body_u["scoped_batches"]] == ["Batch_Beta", "Batch_Alpha"]
    assert [b["batting_order"] for b in body_u["scoped_batches"]] == [1, 2]


def test_start_enqueue_hot_append_unassign_guard_and_completed_prune(tmp_path, monkeypatch):
    hub, _cfg, ss, paths = _setup_isolated_env(tmp_path, monkeypatch)
    inc = paths["INPUT_PATH"]
    batches_dir = paths["BATCHES_DIR"]

    for name in ("Batch_1", "Batch_2", "Batch_3"):
        _make_img(inc / name / "PS_0001.png")
        _make_img(inc / name / "PS_0002.png")

    # Fake Core.global_scan_queue module to deterministically test API contract & hot-append
    queue_state = {
        "is_running": False,
        "total_cards": 0,
        "completed_cards": 0,
        "done_cards": 0,
        "quarantined_cards": 0,
        "pending_cards": 0,
        "claimed_cards": 0,
        "active_workers": 0,
        "worker_ids": [],
        "per_batch_progress": [],
    }
    enqueue_calls: list[dict] = []

    fake_q = types.ModuleType("Core.global_scan_queue")

    def _fake_summary():
        return json.loads(json.dumps(queue_state))

    def _fake_enqueue(ordered_specs, *, auto_spawn_workers=True, **_kw):
        enqueue_calls.append({"specs": list(ordered_specs), "auto_spawn_workers": auto_spawn_workers})
        queue_state["is_running"] = True
        queue_state["active_workers"] = 2
        for sp in ordered_specs:
            queue_state["total_cards"] += 1
            queue_state["pending_cards"] += 1
            queue_state["per_batch_progress"].append(
                {
                    "batch_name": sp["batch_name"],
                    "batting_order": sp["batting_order"],
                    "status": "running" if sp["batting_order"] == 1 else "staged",
                    "total_cards": 1,
                    "completed_cards": 0,
                    "done_cards": 0,
                    "quarantined_cards": 0,
                    "pending_cards": 1,
                    "claimed_cards": 0,
                    "active_workers": 1 if sp["batting_order"] == 1 else 0,
                    "is_locked_by_scan_ingest": True,
                    "first_sku": "0000001",
                    "last_sku": "0000001",
                }
            )
        return {"ok": True, "staged_batches": [s["batch_name"] for s in ordered_specs]}

    fake_q.get_active_queue_summary = _fake_summary
    fake_q.enqueue_scoped_batches = _fake_enqueue
    monkeypatch.setitem(sys.modules, "Core.global_scan_queue", fake_q)

    # Assign Batch_2 first, then Batch_1, then reorder Batch_1 to #1
    _call_hub(hub, "POST", "/api/scan-staging/assign", {"batch_names": ["Batch_2"], "unscoped_auto": True})
    _call_hub(
        hub,
        "POST",
        "/api/scan-staging/assign",
        {"batch_names": ["Batch_1"], "scope_mode": "scoped", "scope_filters": [{"set": "1993 Topps"}]},
    )
    _call_hub(hub, "POST", "/api/scan-staging/reorder", {"batch_name": "Batch_1", "direction": "up"})

    # Start queue
    st_go, body_go, _ = _call_hub(hub, "POST", "/api/scan-staging/start", {})
    assert st_go == 200
    assert body_go["ok"] is True
    assert "lanes" in body_go
    assert len(enqueue_calls) == 1
    assert enqueue_calls[0]["auto_spawn_workers"] is True
    assert [s["batch_name"] for s in enqueue_calls[0]["specs"]] == ["Batch_1", "Batch_2"]
    assert [s["batting_order"] for s in enqueue_calls[0]["specs"]] == [1, 2]
    assert body_go["active_queue_summary"]["is_running"] is True

    # Master log received SCAN_STAGING_START event
    log_files = list(paths["DAILY_LOGS_ROOT"].rglob("*_master.log"))
    assert log_files and "SCAN_STAGING_START" in log_files[0].read_text(encoding="utf-8")

    # Active batch cannot be unassigned without force=True -> 409
    st_lock, body_lock, _ = _call_hub(hub, "POST", "/api/scan-staging/unassign", {"batch_names": ["Batch_1"]})
    assert st_lock == 409
    assert "Batch_1" in body_lock["locked_batches"]

    # Hot-append Batch_3 while queue is running
    _call_hub(hub, "POST", "/api/scan-staging/assign", {"batch_names": ["Batch_3"], "unscoped_auto": True})
    st_hot, body_hot, _ = _call_hub(hub, "POST", "/api/scan-staging/start", {})
    assert st_hot == 200
    assert len(enqueue_calls) == 2
    assert [s["batch_name"] for s in enqueue_calls[1]["specs"]] == ["Batch_3"]
    assert enqueue_calls[1]["specs"][0]["batting_order"] == 3

    # Mark Batch_1 READY_FOR_REVIEW while Batch_2/3 are still running -> stays visible during active run
    queue_state["per_batch_progress"][0].update(
        {
            "status": "READY_FOR_REVIEW",
            "completed_cards": 1,
            "done_cards": 1,
            "pending_cards": 0,
            "active_workers": 0,
            "is_locked_by_scan_ingest": False,
        }
    )
    st_mid, body_mid, _ = _call_hub(hub, "GET", "/api/scan-staging/state")
    assert st_mid == 200
    assert [b["batch_name"] for b in body_mid["scoped_batches"]] == ["Batch_1", "Batch_2", "Batch_3"]
    assert body_mid["scoped_batches"][0]["queue_progress"]["status"] == "READY_FOR_REVIEW"

    # When queue finishes and Batch_1 is completed on disk (READY_FOR_REVIEW + .processed_pdfs.json),
    # Batch_1 auto-prunes cleanly and does not reappear in unassigned_batches or scoped_batches!
    b1_out = batches_dir / "Batch_1"
    b1_out.mkdir(parents=True, exist_ok=True)
    (b1_out / "ingest_report.json").write_text(json.dumps({"status": "READY_FOR_REVIEW"}), encoding="utf-8")
    (b1_out / ".processed_pdfs.json").write_text(json.dumps({"PS_0001.png+PS_0002.png": "0000001"}), encoding="utf-8")

    queue_state["is_running"] = False
    queue_state["active_workers"] = 0
    for p in queue_state["per_batch_progress"]:
        p["pending_cards"] = 0
        p["claimed_cards"] = 0
    # Mark only Batch_1 READY_FOR_REVIEW on disk; Batch_2 & Batch_3 remain pending in Incoming_Scans
    queue_state["per_batch_progress"] = [queue_state["per_batch_progress"][0]]

    ss.clear_scope_staging_caches()
    st_done, body_done, _ = _call_hub(hub, "GET", "/api/scan-staging/state")
    assert st_done == 200
    assert [b["batch_name"] for b in body_done["scoped_batches"]] == ["Batch_2", "Batch_3"]
    assert [b["batting_order"] for b in body_done["scoped_batches"]] == [1, 2]
    assert "Batch_1" not in [b["batch_name"] for b in body_done["unassigned_batches"]]
