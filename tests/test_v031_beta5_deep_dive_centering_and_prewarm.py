from __future__ import annotations

import io
import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from PIL import Image


def _make_solid_card_png(path: Path, width: int, height: int, *, stripe_rgb: tuple[int, int, int] = (20, 80, 180)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((height, width, 3), 240, dtype=np.uint8)
    mx = max(8, width // 10)
    my = max(8, height // 10)
    arr[my : height - my, mx : width - mx] = stripe_rgb
    # Add asymmetric corner patch so quarter-turn orientation is unambiguously verifiable
    pw = max(12, width // 8)
    ph = max(12, height // 8)
    arr[:ph, :pw] = (220, 40, 40)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")


def _seed_sku_1008561_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as idesk
    import Core.inventory_db as idb
    import Core.vision_grader as vg
    import Core.review_api_helpers as rah

    hub = tmp_path / "Hub"
    set_lib = tmp_path / "SetLib"
    arc_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    rev_dir = set_lib / "_My_Collection"
    set_name = "2026 Topps Heritage Baseball"
    set_dir = rev_dir / "2026_Topps_Heritage_Baseball"
    diag_dir = hub / "Cache" / "Grading_Diagnostics"
    inv_file = hub / "Data" / "Inventory_Management" / "Inventory.csv"
    inv_db = hub / "Data" / "inventory.sqlite3"
    cat_db = hub / "Data" / "catalog.sqlite3"
    cache_sys = hub / "Cache" / "System"
    snap_dir = hub / "Cache" / "Session_Undo"

    for d in (set_dir, diag_dir, inv_file.parent, cache_sys, arc_dir, vault_dir, snap_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_ROOT", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")

    monkeypatch.setattr(cfg, "BASE_DIR", hub, raising=False)
    monkeypatch.setattr(cfg, "DATA_DIR", hub / "Data", raising=False)
    monkeypatch.setattr(cfg, "CACHE_DIR", hub / "Cache", raising=False)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys, raising=False)
    monkeypatch.setattr(cfg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir, raising=False)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(cfg, "INVENTORY_SQLITE_DB_PATH", inv_db, raising=False)
    monkeypatch.setattr(cfg, "CATALOG_SQLITE_DB_PATH", cat_db, raising=False)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", set_lib, raising=False)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", rev_dir, raising=False)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", arc_dir, raising=False)

    monkeypatch.setattr(db, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(vg, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", rev_dir, raising=False)
    monkeypatch.setattr(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir, raising=False)
    monkeypatch.setattr(idesk, "CACHE_SESSION_SNAPSHOTS_DIR", snap_dir, raising=False)

    idb.reset_inventory_db_for_tests()

    sku = "1008561"
    f_name = "2026_Topps_Heritage_Baseball_Base_123_Test_Player_[1008561]_F.png"
    b_name = "2026_Topps_Heritage_Baseball_Base_123_Test_Player_[1008561]_B.png"
    c_name = "2026_Topps_Heritage_Baseball_Base_123_Test_Player_[1008561]_C.jpg"

    f_path = set_dir / f_name
    b_path = set_dir / b_name
    c_path = set_dir / c_name

    # Portrait working image (1663x2329) matching the forensic audit SKU 1008561
    _make_solid_card_png(f_path, 1663, 2329, stripe_rgb=(30, 100, 200))
    _make_solid_card_png(b_path, 1663, 2329, stripe_rgb=(90, 140, 100))
    Image.new("RGB", (600, 600), (200, 200, 200)).save(c_path, format="JPEG", quality=90)

    # Landscape _Raw_Originals scan (2639x2042) that must NEVER be pulled silently
    raw_f_path = idesk.get_raw_original_path(f_path)
    _make_solid_card_png(raw_f_path, 2639, 2042, stripe_rgb=(200, 120, 30))

    row = {col: "" for col in cfg.INVENTORY_COLUMNS}
    row.update({
        "SKU": sku,
        "Status": "In Stock",
        "Set": set_name,
        "Subset": "Base",
        "Card Number": "123",
        "Player": "Test Player",
        "Front_File": f_name,
        "Back_File": b_name,
        "Corners_File": c_name,
        "Centering_LR": "50/50",
        "Centering_TB": "50/50",
        "Sub_Centering": "10.0",
        "Sub_Corners": "9.5",
        "Sub_Edges": "9.5",
        "Sub_Surface": "9.5",
        "Est_PSA": "10",
        "Est_BGS": "9.5",
    })
    df = pd.DataFrame([row])
    inv_file.write_text(df.to_csv(index=False), encoding="utf-8-sig")
    idb.ensure_inventory_synced_from_csv(inv_path=inv_file, db_path=inv_db, force=True)

    f_mtime = round(f_path.stat().st_mtime, 3)
    b_mtime = round(b_path.stat().st_mtime, 3)
    diag_path = diag_dir / f"{sku}.json"
    diag_seed = {
        "schema_version": vg._GRADING_DIAG_SCHEMA_VERSION,
        "sku": sku,
        "centering": {
            "front": {
                "outer_card_rect": [0.05, 0.05, 0.90, 0.90],
                "inner_frame_rect": [0.10, 0.10, 0.80, 0.80],
                "inner_design_rect": [0.10, 0.10, 0.80, 0.80],
                "corners": {"tl": [0.05, 0.05], "tr": [0.95, 0.05], "bl": [0.05, 0.95], "br": [0.95, 0.95]},
                "lr_left": 50,
                "lr_right": 50,
                "tb_top": 50,
                "tb_bottom": 50,
                "lr": "50/50",
                "tb": "50/50",
                "sub_centering": 10.0,
            },
            "back": {
                "outer_card_rect": [0.05, 0.05, 0.90, 0.90],
                "inner_frame_rect": [0.10, 0.10, 0.80, 0.80],
                "inner_design_rect": [0.10, 0.10, 0.80, 0.80],
                "corners": {"tl": [0.05, 0.05], "tr": [0.95, 0.05], "bl": [0.05, 0.95], "br": [0.95, 0.95]},
                "lr_left": 50,
                "lr_right": 50,
                "tb_top": 50,
                "tb_bottom": 50,
                "lr": "50/50",
                "tb": "50/50",
                "sub_centering": 10.0,
            },
        },
        "transform_state": {
            "front": {"coarse_rot_deg": 0, "straighten_deg": 0.0, "crop_mode": "none", "manual_crop_box_norm": None, "expand_manual_border": True},
            "back": {"coarse_rot_deg": 0, "straighten_deg": 0.0, "crop_mode": "none", "manual_crop_box_norm": None, "expand_manual_border": True},
        },
        "overrides": {
            "dismissed_defect_ids": [],
            "manual_defects": [],
            "sleeve_inset_pct": 0.0,
            "light_border_mode": False,
            "subgrade_overrides": {},
            "manual_geometry": {},
        },
        "subgrades": {"centering": 10.0, "corners": 9.5, "edges": 9.5, "surface": 9.5},
        "grades": {
            "psa": {"overall": 10, "subgrades": {"centering": 10.0, "corners": 9.5, "edges": 9.5, "surface": 9.5}},
            "bgs": {"overall": 9.5, "subgrades": {"centering": 10.0, "corners": 9.5, "edges": 9.5, "surface": 9.5}},
        },
        "confirmed_defects": [],
        "raw_confirmed_defects": [],
        "source_images": {
            "front_file": f_name,
            "front_mtime": f_mtime,
            "front_size": [1663, 2329],
            "back_file": b_name,
            "back_mtime": b_mtime,
            "back_size": [1663, 2329],
        },
    }
    diag_path.write_text(json.dumps(diag_seed), encoding="utf-8")

    # Ensure rah caches are clean for this temp run
    rah._INV_IMG_LOC_CACHE.clear()
    rah._DIAG_FAST_MEM_CACHE.clear()

    return {
        "hub": hub,
        "sku": sku,
        "inv_file": inv_file,
        "inv_db": inv_db,
        "f_path": f_path,
        "b_path": b_path,
        "c_path": c_path,
        "raw_f_path": raw_f_path,
        "diag_path": diag_path,
        "f_mtime": f_mtime,
        "b_mtime": b_mtime,
    }


def test_centering_only_save_preserves_working_image_and_updates_sqlite_directly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.database as db
    import Core.image_deskew as idesk
    import Core.inventory_db as idb
    import Core.review_api_helpers as rah
    import Core.vision_grader as vg

    env = _seed_sku_1008561_env(tmp_path, monkeypatch)
    f_bytes_before = env["f_path"].read_bytes()
    f_mtime_ns_before = env["f_path"].stat().st_mtime_ns
    c_bytes_before = env["c_path"].read_bytes()
    csv_bytes_before = env["inv_file"].read_bytes()
    csv_mtime_ns_before = env["inv_file"].stat().st_mtime_ns

    # Prevent debounced CSV mirror from racing during assertions
    monkeypatch.setattr(idb, "schedule_inventory_csv_mirror_flush", lambda *a, **kw: None)

    # Guard against accidental full-CSV rewrite or sync
    def _fail_csv_write(*a, **kw):
        raise AssertionError("Centering-only save must NOT rewrite Inventory.csv or call save_inventory_df")

    monkeypatch.setattr(db, "save_inventory_df", _fail_csv_write)
    monkeypatch.setattr(rah, "_write_inventory_csv_fast", _fail_csv_write)

    # Verify render_non_destructive_card_transform defaults to use_raw_original=False
    r_work = idesk.render_non_destructive_card_transform(env["f_path"], crop_mode="none")
    assert r_work["output_size"] == [1663, 2329]
    r_raw = idesk.render_non_destructive_card_transform(env["f_path"], crop_mode="none", use_raw_original=True)
    assert r_raw["output_size"] == [2639, 2042]

    # Call fast_deep_dive_save with modified outer_card_rect, inner_frame_rect, AND non-rectangular corners
    res = rah.fast_deep_dive_save(
        env["sku"],
        {
            "target_type": "inventory",
            "side": "Front",
            "outer_card_rect": [0.04, 0.04, 0.92, 0.92],
            "inner_frame_rect": [0.10, 0.09, 0.82, 0.82],
            "corners": {
                "tl": [0.042, 0.041],
                "tr": [0.958, 0.039],
                "bl": [0.038, 0.961],
                "br": [0.962, 0.959],
            },
        },
    )
    assert res["ok"] is True and res["success"] is True
    assert res["async_regrade_queued"] is False
    assert res["frontCacheBust"] == 0
    assert res["backCacheBust"] == 0

    # Working _F.png bytes, dimensions (1663x2329), and mtime are 100% untouched
    assert env["f_path"].read_bytes() == f_bytes_before
    assert env["f_path"].stat().st_mtime_ns == f_mtime_ns_before
    with Image.open(env["f_path"]) as im_f:
        assert im_f.size == (1663, 2329)
    assert env["c_path"].read_bytes() == c_bytes_before

    # Inventory.csv was NOT synchronously rewritten; inventory.sqlite3 was updated directly
    assert env["inv_file"].read_bytes() == csv_bytes_before
    assert env["inv_file"].stat().st_mtime_ns == csv_mtime_ns_before
    db_row = idb.get_inventory_row_by_sku(env["sku"], db_path=env["inv_db"], inv_path=env["inv_file"])
    assert db_row is not None
    assert db_row["Centering_Manual_Override"] == "True"
    assert db_row["Centering_LR"] == "60/40"
    assert db_row["Centering_TB"] == "50/50"

    # Diagnostics source_images.front_mtime stayed intact -> inspect-card hits cache!
    saved_diag = json.loads(env["diag_path"].read_text(encoding="utf-8"))
    assert float(saved_diag["source_images"]["front_mtime"]) == env["f_mtime"]
    assert saved_diag["source_images"]["front_size"] == [1663, 2329]

    insp = vg.inspect_card_grading_diagnostics("inventory", env["sku"])
    assert insp["success"] is True
    assert insp["cached"] is True

    # Also verify apply_deep_dive_unified_save() isolates centering-only edits identically
    res_u = vg.apply_deep_dive_unified_save(
        env["sku"],
        {
            "target_type": "inventory",
            "side": "Front",
            "outer_card_rect": [0.04, 0.04, 0.92, 0.92],
            "inner_frame_rect": [0.12, 0.09, 0.80, 0.82],
            "corners": {
                "tl": [0.045, 0.042],
                "tr": [0.955, 0.040],
                "bl": [0.041, 0.960],
                "br": [0.959, 0.958],
            },
            "mirror_outer_corners": False,
        },
    )
    assert res_u["success"] is True
    assert env["f_path"].read_bytes() == f_bytes_before
    assert env["f_path"].stat().st_mtime_ns == f_mtime_ns_before
    assert env["c_path"].read_bytes() == c_bytes_before
    assert float(res_u["diagnostics"]["source_images"]["front_mtime"]) == env["f_mtime"]


def test_sync_quarter_turn_rotate_270_uses_working_image_and_syncs_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.inventory_db as idb
    import Core.review_api_helpers as rah
    import Core.vision_grader as vg

    env = _seed_sku_1008561_env(tmp_path, monkeypatch)
    monkeypatch.setattr(idb, "schedule_inventory_csv_mirror_flush", lambda *a, **kw: None)

    res = rah.fast_deep_dive_save(
        env["sku"],
        {
            "target_type": "inventory",
            "side": "Front",
            "rotate_90": 270,
        },
        session_id="sess-rot-270",
    )
    assert res["ok"] is True and res["success"] is True
    assert res["async_regrade_queued"] is False
    assert res["frontCacheBust"] > 0
    assert res["backCacheBust"] == 0

    # Working 1663x2329 rotated 270 deg CW -> 2329x1663 (NOT raw 2639x2042!)
    with Image.open(env["f_path"]) as im_rot:
        assert im_rot.size == (2329, 1663)
        # Red top-left marker moved to bottom-left on 270 CW (90 CCW) rotation
        px_bl = im_rot.getpixel((5, 1658))
        assert px_bl[0] > 180 and px_bl[1] < 80

    # Diagnostics source_images.front_mtime & front_size updated synchronously
    new_mtime = round(env["f_path"].stat().st_mtime, 3)
    diag = json.loads(env["diag_path"].read_text(encoding="utf-8"))
    assert diag["source_images"]["front_size"] == [2329, 1663]
    assert float(diag["source_images"]["front_mtime"]) == new_mtime
    assert diag["transform_state"]["front"]["coarse_rot_deg"] == 270

    # inspect-card hits cache immediately (< 30 ms) without re-running estimate_card_pregrade
    insp = vg.inspect_card_grading_diagnostics("inventory", env["sku"])
    assert insp["success"] is True
    assert insp["cached"] is True


def test_per_sku_monotonic_gen_cancels_stale_async_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.image_deskew as idesk
    import Core.inventory_db as idb
    import Core.review_api_helpers as rah
    import Core.vision_grader as vg

    env = _seed_sku_1008561_env(tmp_path, monkeypatch)
    monkeypatch.setattr(idb, "schedule_inventory_csv_mirror_flush", lambda *a, **kw: None)

    lock_key = f"inventory::::{env['sku']}"
    gen_before = rah._get_deep_dive_sku_gen(lock_key)

    entered_render = threading.Event()
    release_render = threading.Event()
    orig_render = idesk.render_non_destructive_card_transform

    def _blocking_render(*args, **kwargs):
        entered_render.set()
        release_render.wait(timeout=5.0)
        return orig_render(*args, **kwargs)

    monkeypatch.setattr(idesk, "render_non_destructive_card_transform", _blocking_render)

    # Save 1 triggers async worker (gen + 1)
    r1 = rah.fast_deep_dive_save(
        env["sku"],
        {
            "target_type": "inventory",
            "side": "Front",
            "straighten_deg": 1.25,
            "outer_card_rect": [0.05, 0.05, 0.90, 0.90],
            "inner_frame_rect": [0.10, 0.10, 0.80, 0.80],
        },
    )
    assert r1["async_regrade_queued"] is True
    gen_1 = rah._get_deep_dive_sku_gen(lock_key)
    assert gen_1 == gen_before + 1

    assert entered_render.wait(timeout=5.0)

    # Bump generation while worker 1 is mid-render (simulating a newer save superseding worker 1)
    gen_2 = rah._bump_deep_dive_sku_gen(lock_key)
    assert gen_2 == gen_1 + 1

    # Write newer state into diagnostics and SQLite to ensure stale worker 1 does NOT overwrite it
    newer_diag = json.loads(env["diag_path"].read_text(encoding="utf-8"))
    newer_diag["centering"]["front"]["lr"] = "70/30"
    newer_diag["centering"]["front"]["lr_left"] = 70
    newer_diag["centering"]["front"]["lr_right"] = 30
    env["diag_path"].write_text(json.dumps(newer_diag), encoding="utf-8")

    row_cur = idb.get_inventory_row_by_sku(env["sku"], db_path=env["inv_db"], inv_path=env["inv_file"])
    assert row_cur is not None
    row_cur["Centering_LR"] = "70/30"
    idb.upsert_inventory_rows([row_cur], columns=list(row_cur.keys()), db_path=env["inv_db"], mark_dirty=True)

    release_render.set()
    assert rah.wait_for_async_deep_dive_tasks(timeout=5.0) is True

    # Stale worker 1 bailed out without overwriting newer 70/30 state
    diag_after = json.loads(env["diag_path"].read_text(encoding="utf-8"))
    assert diag_after["centering"]["front"]["lr"] == "70/30"
    row_after = idb.get_inventory_row_by_sku(env["sku"], db_path=env["inv_db"], inv_path=env["inv_file"])
    assert row_after is not None and row_after["Centering_LR"] == "70/30"

    # Revert also increments generation token
    gen_pre_rev = rah._get_deep_dive_sku_gen(lock_key)
    vg.revert_deep_dive_session_for_sku(env["sku"], "no-such-session", target_type="inventory")
    assert rah._get_deep_dive_sku_gen(lock_key) == gen_pre_rev + 1


def test_grading_crop_uses_single_sku_sqlite_and_suppresses_winerror_10053(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.server
    import Core.database as db
    import launch_tabulas_hub as hub

    env = _seed_sku_1008561_env(tmp_path, monkeypatch)
    monkeypatch.setattr(hub, "INVENTORY_FILE", env["inv_file"], raising=False)
    monkeypatch.setattr(hub, "REVIEWED_CARDS_DIR", env["f_path"].parent.parent, raising=False)

    # Hard fail if GET /api/grading/crop ever attempts full 11k-row load_inventory_df()
    def _forbid_full_load(*a, **kw):
        raise AssertionError("GET /api/grading/crop must NOT call load_inventory_df()")

    monkeypatch.setattr(db, "load_inventory_df", _forbid_full_load)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://127.0.0.1:{port}/api/grading/crop?targetType=inventory&sku={env['sku']}&side=front&x=0.1&y=0.1&w=0.2&h=0.2&size=128"
        with urllib.request.urlopen(url, timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/jpeg"
            body = resp.read()
            with Image.open(io.BytesIO(body)) as crop_im:
                assert crop_im.size == (128, 128)
    finally:
        server.shutdown()
        server.server_close()

    # Directly verify ConnectionAbortedError(10053) is suppressed with zero HTTP 500 response
    sent_errors: list[tuple[Any, int]] = []

    class _AbortWriter:
        def write(self, _data: bytes) -> int:
            err = ConnectionAbortedError(10053, "An established connection was aborted by the software in your host machine")
            err.winerror = 10053  # type: ignore[attr-defined]
            raise err

    handler = object.__new__(hub._TabulasPythonApiAndReactHandler)
    handler.path = f"/api/grading/crop?targetType=inventory&sku={env['sku']}&side=front&x=0.1&y=0.1&w=0.2&h=0.2&size=128"
    handler.headers = {}
    handler.wfile = _AbortWriter()  # type: ignore[assignment]
    handler.send_response = lambda *a, **kw: None  # type: ignore[method-assign]
    handler.send_header = lambda *a, **kw: None  # type: ignore[method-assign]
    handler.end_headers = lambda *a, **kw: None  # type: ignore[method-assign]
    handler._send_json = lambda payload, status=200, **kw: sent_errors.append((payload, status))  # type: ignore[method-assign]
    handler._handle_get_api(handler.path) if hasattr(handler, "_handle_get_api") else handler.do_GET()

    assert sent_errors == [], f"Benign WinError 10053 must not trigger HTTP 500: {sent_errors}"


def test_startup_prewarm_and_sales_routes_share_single_inventory_df_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.server
    import Core.database as db
    import launch_tabulas_hub as hub

    env = _seed_sku_1008561_env(tmp_path, monkeypatch)
    monkeypatch.setattr(hub, "INVENTORY_FILE", env["inv_file"], raising=False)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", env["hub"] / "Cache" / "System", raising=False)
    monkeypatch.setattr(hub, "_INV_MEM_CACHE", {"path": "", "mtime": -1.0, "rows": []}, raising=False)
    monkeypatch.setattr(hub, "_INV_DF_MEM_CACHE", {"path": "", "mtime": -1.0, "df": None}, raising=False)
    hub._SALES_LOTS_CACHE.clear()

    load_calls = 0
    orig_load = db.load_inventory_df

    def _counting_load(*args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(db, "load_inventory_df", _counting_load)

    # 1. Warm via _get_cached_inventory_records (same helper used by startup pre-warm)
    recs = hub._get_cached_inventory_records()
    assert len(recs) == 1
    assert load_calls == 1

    # 2. _get_cached_inventory_df_and_mtime reuses the exact same cached DataFrame
    df_c, _ = hub._get_cached_inventory_df_and_mtime()
    assert len(df_c) == 1
    assert load_calls == 1

    # 3. Both sales routes reuse the shared cached DataFrame with zero extra loads
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        for ep in ("/api/sales/strategy-recommendations", "/api/sales/lots"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=10) as resp:
                assert resp.status == 200
                _ = json.loads(resp.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()

    assert load_calls == 1, f"Expected single cold load_inventory_df() across pre-warm + sales routes, got {load_calls}"
