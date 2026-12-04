from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from urllib.parse import quote as url_quote

import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
import Core.label_engine as le
import launch_tabulas_hub as hub
from Core.commit_pipeline import commit_batches
from tools.dedupe_stadium_club_batch import dedupe_batch_inventory_rows


def _make_img(path: Path, size: tuple[int, int] = (120, 180), color: tuple[int, int, int] = (30, 120, 220), fmt: str = "PNG") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color=color)
    im.save(path, format=fmt)
    return path


@pytest.fixture
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolates all 3-drive paths strictly into tmp_path (zero live touches)."""
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    archive_dir = tmp_path / "Archive"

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

    arc_scans = archive_dir / "Raw_Scans"
    arc_batches = archive_dir / "Committed_Batches"

    for d in (
        base_dir, data_dir, inv_dir, chk_dir, cache_dir, cache_sys, logs_root, daily_logs,
        labels_dir, batches_dir, input_dir, fallback_scan_dir, reviewed_dir, ref_dir,
        archive_dir, arc_scans, arc_batches,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    inv_file = inv_dir / "Inventory.csv"
    chk_file = chk_dir / "Master_Checklist.csv"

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
        "ARCHIVE_DIR": archive_dir,
        "ARCHIVE_SCAN_PATH": arc_scans,
        "PROCESSED_ARCHIVE_DIR": arc_batches,
    }
    for mod in (cfg, db, hub):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)
    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", cache_sys / "job_state_ingest_inventory.json")
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", cache_sys / "job_log_ingest_inventory.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", cache_sys / "active_job_terminal.log")
    monkeypatch.setattr(hub, "SET_LIBRARY_DIR", ref_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    return {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "inv_file": inv_file,
        "chk_file": chk_file,
        "cache_sys": cache_sys,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "reviewed_dir": reviewed_dir,
        "arc_scans": arc_scans,
        "arc_batches": arc_batches,
        "labels_dir": labels_dir,
    }


def _invoke_handler(method: str, route: str, body: dict | None = None) -> tuple[int, object]:
    handler_cls = hub._TabulasPythonApiAndReactHandler
    handler = handler_cls.__new__(handler_cls)
    handler.path = route
    raw_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
    handler.headers = {"Content-Length": str(len(raw_bytes)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(raw_bytes)
    responses: list[tuple[int, object]] = []
    handler._send_json = lambda data, status=200, **_kw: responses.append((status, data))
    handler.wfile = io.BytesIO()
    handler._raw_headers_sent = []
    handler.send_response = lambda code: handler._raw_headers_sent.append(("status", code))
    handler.send_header = lambda k, v: handler._raw_headers_sent.append((k, v))
    handler.end_headers = lambda: None

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    elif method == "DELETE":
        handler.do_DELETE()
    else:
        raise ValueError(method)

    if responses:
        return responses[0]
    st_list = [v for k, v in handler._raw_headers_sent if k == "status"]
    return (st_list[0] if st_list else 200), {
        "headers": dict((k, v) for k, v in handler._raw_headers_sent if k != "status"),
        "bytes": handler.wfile.getvalue(),
    }


def _seed_batch(env: dict[str, Path], batch_name: str, rows: list[dict]) -> Path:
    bdir = env["batches_dir"] / batch_name
    bdir.mkdir(parents=True, exist_ok=True)
    man_cols = list(cfg.BATCH_MANIFEST_COLUMNS)
    for r in rows:
        for k in r.keys():
            if k not in man_cols:
                man_cols.append(k)
    norm_rows = []
    for r in rows:
        rec = {c: "" for c in man_cols}
        rec.update(r)
        norm_rows.append(rec)
    pd.DataFrame(norm_rows, columns=man_cols).to_csv(
        bdir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
    )
    return bdir


# ==============================================================================
# 1. TWO-PHASE COMMIT: LOCK GUARD, SINGLE SYNC, IDEMPOTENCY & DETACHED PHASE 2
# ==============================================================================
def test_commit_lock_guard_blocks_lockfile_and_slot_state(sandbox_env: dict[str, Path]):
    b1 = _seed_batch(sandbox_env, "Batch_Locked_1", [
        {"SKU": "1000001", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base", "Card_Number": "#1", "Player": "Aaron Judge"}
    ])
    b2 = _seed_batch(sandbox_env, "Batch_Clean_2", [
        {"SKU": "1000002", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base", "Card_Number": "#2", "Player": "Juan Soto"}
    ])

    # 1a. Live PID in .batch_processing.lock aborts BEFORE mutating any batch or Inventory.csv
    (b1 / ".batch_processing.lock").write_text(json.dumps({"pid": os.getpid(), "batch_name": "Batch_Locked_1"}), encoding="utf-8")
    res_lock = commit_batches(["Batch_Locked_1", "Batch_Clean_2"], wait_phase2=True)
    assert res_lock["success"] is False
    assert res_lock["locked_batches"] == ["Batch_Locked_1"]
    assert not sandbox_env["inv_file"].exists()
    assert not (b2 / "_COMMITTED.lock").exists()

    # HTTP /api/batches/commit returns 409 on locked batch
    st_409, body_409 = _invoke_handler("POST", "/api/batches/commit", {"batchNames": ["Batch_Locked_1"], "waitPhase2": True})
    assert st_409 == 409
    assert body_409["success"] is False
    assert "Batch_Locked_1" in body_409["locked_batches"]

    # 1b. Dead PID in .batch_processing.lock does NOT block, but active slot_2 scan_ingest JSON DOES block
    (b1 / ".batch_processing.lock").write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
    slot_file = sandbox_env["cache_sys"] / "job_state_slot_2.json"
    slot_file.write_text(json.dumps({
        "lane": "slot_2",
        "status": "RUNNING",
        "job_type": "scan_ingest",
        "batch_name": "Batch_Clean_2",
        "pid": os.getpid(),
    }), encoding="utf-8")
    res_slot = commit_batches(["Batch_Locked_1", "Batch_Clean_2"], wait_phase2=True)
    assert res_slot["success"] is False
    assert res_slot["locked_batches"] == ["Batch_Clean_2"]


def test_two_phase_commit_single_sync_idempotency_and_detached_phase2(sandbox_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    b1 = _seed_batch(sandbox_env, "Batch_Multi_1", [
        {"SKU": "1000010", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base", "Card_Number": "#10", "Player": "Mike Trout", "Front_File": "f10.png", "Back_File": "b10.png"},
    ])
    _make_img(b1 / "f10.png")
    _make_img(b1 / "b10.png")

    b2 = _seed_batch(sandbox_env, "Batch_Multi_2", [
        {"SKU": "1000011", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base", "Card_Number": "#10", "Player": "Mike Trout", "Front_File": "f11.png", "Back_File": "b11.png"},
        {"SKU": "1000012", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base", "Card_Number": "#99", "Player": "Shohei Ohtani", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"},
    ])
    _make_img(b2 / "f11.png")
    _make_img(b2 / "b11.png")

    sync_calls = 0
    orig_sync = db.sync_inventory_copy_numbers_and_files

    def _spy_sync(*args, **kwargs):
        nonlocal sync_calls
        sync_calls += 1
        return orig_sync(*args, **kwargs)

    monkeypatch.setattr(db, "sync_inventory_copy_numbers_and_files", _spy_sync)
    monkeypatch.setattr("Core.sales_engine.recalculate_sales_strategy_from_cache", lambda **_kw: {"success": True, "summary": {}})

    # Test fast foreground Phase 1 + detached Phase 2 spawn
    spawned_cmds = []

    class _FakeProc:
        pid = 43210

    def _fake_popen(cmd, **kwargs):
        spawned_cmds.append((cmd, kwargs))
        return _FakeProc()

    monkeypatch.setattr("Core.commit_pipeline.subprocess.Popen", _fake_popen)

    res = db.commit_batches(["Batch_Multi_1", "Batch_Multi_2"], move_images=True, wait_phase2=False)
    assert res["success"] is True
    assert res["committed_batches"] == 2
    assert res["committed_cards"] == 3
    assert sync_calls == 1
    assert res["phase2_detached"] is True
    assert res["phase2_pid"] == 43210
    assert Path(res["phase2_manifest"]).is_file()
    assert len(spawned_cmds) == 1
    assert "--phase2-manifest" in spawned_cmds[0][0]
    if os.name == "nt":
        assert spawned_cmds[0][1]["creationflags"] & 0x00004000

    # Immediate _COMMITTED.lock & .committed_skus.json exist before Phase 2 runs
    assert (b1 / "_COMMITTED.lock").is_file()
    assert (b2 / "_COMMITTED.lock").is_file()
    assert (b1 / ".committed_skus.json").is_file()

    # Check Inventory.csv rows, Print Label defaults, and Copy_Number sync
    inv_df = db.load_inventory_df()
    assert len(inv_df) == 3
    by_sku = inv_df.set_index("SKU").to_dict(orient="index")
    assert by_sku["1000010"]["Print Label"] == "Yes"
    assert by_sku["1000011"]["Print Label"] == "Yes"
    assert by_sku["1000012"]["Print Label"] == "No"  # Graded slab defaults to No
    assert by_sku["1000010"]["Copy_Number"] == "1"
    assert by_sku["1000011"]["Copy_Number"] == "2"

    # Idempotency retry: deleting _COMMITTED.lock and re-committing Batch_Multi_1 inserts 0 duplicates
    (b1 / "_COMMITTED.lock").unlink()
    res_retry = db.commit_batches(["Batch_Multi_1"], move_images=False, wait_phase2=True)
    assert res_retry["success"] is True
    assert res_retry["committed_cards"] == 0
    assert res_retry["skipped_duplicate_skus"] == 1
    assert len(db.load_inventory_df()) == 3


# ==============================================================================
# 2. STAGE-1 MATERIALIZATION, DEFERRED RENAMES, F/B SWAP, ROTATION & PREVIEWS
# ==============================================================================
def test_stage1_deferred_swap_rotation_static_preview_and_commit(sandbox_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("Core.sales_engine.recalculate_sales_strategy_from_cache", lambda **_kw: {"success": True, "summary": {}})
    monkeypatch.setattr("Core.vision_grader.invalidate_all_visual_caches", lambda **_kw: None)
    monkeypatch.setattr(db, "_record_committed_cards_to_prototype_bank", lambda *a, **kw: 1)

    scan_dir = sandbox_env["input_dir"] / "Stage1_Run"
    raw_0001 = _make_img(scan_dir / "0001.png", size=(200, 300), color=(220, 40, 40))  # Initially Front
    raw_0002 = _make_img(scan_dir / "0002.png", size=(240, 320), color=(40, 40, 220))  # Initially Back

    bdir = _seed_batch(sandbox_env, "Stage1_Run", [
        {
            "SKU": "1000050",
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Wrong Name",
            "Front_File": "[2026_Topps_Baseball]_[Base]_[#1]_[Wrong_Name]_[1000050]_F.png",
            "Back_File": "[2026_Topps_Baseball]_[Base]_[#1]_[Wrong_Name]_[1000050]_B.png",
            "Source_PDF": "0001.png+0002.png",
        }
    ])
    prev_f = _make_img(bdir / "_previews" / "1000050_F.webp", size=(80, 120), color=(220, 40, 40), fmt="WEBP")
    prev_b = _make_img(bdir / "_previews" / "1000050_B.webp", size=(80, 120), color=(40, 40, 220), fmt="WEBP")

    meta = {
        "1000050": {
            "sku": "1000050",
            "batch_name": "Stage1_Run",
            "queue_order": 1,
            "created_at": "2026-12-03T13:25:00",
            "fast_id_only": True,
            "is_fb_swapped": False,
            "preview_f_path": "_previews/1000050_F.webp",
            "preview_b_path": "_previews/1000050_B.webp",
            "raw_front_path": str(raw_0001),
            "raw_back_path": str(raw_0002),
            "deferred_front_file": "[2026_Topps_Baseball]_[Base]_[#1]_[Wrong_Name]_[1000050]_F.png",
            "deferred_back_file": "[2026_Topps_Baseball]_[Base]_[#1]_[Wrong_Name]_[1000050]_B.png",
            "pending_rename": True,
            "front_rotation_cw": 0,
            "back_rotation_cw": 0,
            "id_vis_sim": 0.912,
            "parallel_conf": 0.815,
        }
    }
    (bdir / "batch_items_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # 2a. Hydrate metadata in _discover_uncommitted_batches
    discovered = hub._discover_uncommitted_batches("Stage1_Run")
    assert len(discovered) == 1
    card0 = discovered[0]["cards"][0]
    assert card0["id_vis_sim"] == 0.912
    assert card0["parallel_conf"] == 0.815
    assert card0["preview_f_path"] == "_previews/1000050_F.webp"

    # 2b. /static/batches/<batch>/<file> falls back to _previews WebP when full-DPI file isn't in batch_dir
    st_img, img_resp = _invoke_handler("GET", f"/static/batches/Stage1_Run/{url_quote(card0['Front_File'], safe='')}")
    assert st_img == 200
    assert img_resp["headers"]["Content-Type"] == "image/webp"
    assert img_resp["bytes"] == prev_f.read_bytes()

    # 2c. Guided Review update with swapFb=True, Player rename, and 90° CW rotation (deferred!)
    st_upd, upd_resp = _invoke_handler("POST", "/api/batches/update", {
        "batchName": "Stage1_Run",
        "deferRenames": True,
        "cards": [{
            "SKU": "1000050",
            "Player": "Aaron Judge",
            "swapFb": True,
            "front_rotation_cw": 90,
        }],
    })
    assert st_upd == 200 and upd_resp["success"] is True
    # Raw full-DPI files in Incoming_Scans untouched during Guided Review
    assert raw_0001.is_file() and raw_0002.is_file()

    meta_after = json.loads((bdir / "batch_items_metadata.json").read_text(encoding="utf-8"))
    assert meta_after["1000050"]["pending_rename"] is True
    assert meta_after["1000050"]["is_fb_swapped"] is True
    # Previews & raw paths swapped cleanly
    assert meta_after["1000050"]["preview_f_path"] == "_previews/1000050_B.webp"
    assert meta_after["1000050"]["preview_b_path"] == "_previews/1000050_F.webp"
    assert meta_after["1000050"]["raw_front_path"] == str(raw_0002)
    assert meta_after["1000050"]["raw_back_path"] == str(raw_0001)

    # Static fallback now serves swapped preview for _F
    st_img2, img_resp2 = _invoke_handler("GET", f"/static/batches/Stage1_Run/{url_quote(meta_after['1000050']['deferred_front_file'], safe='')}")
    assert st_img2 == 200
    assert img_resp2["bytes"] == prev_b.read_bytes()

    # 2d. Commit (Phase 1 + Phase 2 synchronous) materializes canonical filenames, F/B swap, 90° rotation & archives raw+batch
    res_c = commit_batches(["Stage1_Run"], move_images=True, wait_phase2=True)
    assert res_c["success"] is True
    assert res_c["committed_cards"] == 1
    assert res_c["archived"] is True

    inv_df = db.load_inventory_df()
    row = inv_df.iloc[0]
    canon_f, canon_b, _ = cfg.build_card_image_filenames("2026 Topps Baseball", "Base", "1", "Aaron Judge", "1000050", ext=".png")
    assert row["Front_File"] == canon_f
    assert row["Back_File"] == canon_b

    col_set_dir = sandbox_env["reviewed_dir"] / "2026_Topps_Baseball"
    with Image.open(col_set_dir / canon_f) as im_f:
        # Original raw_0002 was 240x320; rotated 90° CW -> 320x240, blue pixel
        assert im_f.size == (320, 240)
        assert im_f.getpixel((10, 10)) == (40, 40, 220)
    with Image.open(col_set_dir / canon_b) as im_b:
        assert im_b.size == (200, 300)
        assert im_b.getpixel((10, 10)) == (220, 40, 40)

    assert not scan_dir.exists()
    assert not bdir.exists()


# ==============================================================================
# 3. PRINT LABEL MIGRATION, PRESERVATION, PRODUCTION AUTO-FLIP & BULK ENDPOINT
# ==============================================================================
def test_print_label_migration_preservation_and_endpoints(sandbox_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    assert "Print Label" in cfg.INVENTORY_COLUMNS
    assert "Print Label" in cfg.BATCH_MANIFEST_COLUMNS

    # Mixed CSV: Label_Printed only, Print Label only, BOTH (conflict), and Graded slab
    raw_df = pd.DataFrame([
        {"SKU": "1000001", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Player One", "Label_Printed": "True", "Is_Graded": "False"},
        {"SKU": "1000002", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "2", "Player": "Player Two", "Print Label": "No", "Label_Printed": "False", "Is_Graded": "False"},
        {"SKU": "1000003", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "3", "Player": "Player Three", "Print Label": "Yes", "Label_Printed": "True", "Is_Graded": "False"},
        {"SKU": "1000004", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "4", "Player": "Player Four", "Print Label": "Yes", "Label_Printed": "False", "Is_Graded": "False"},
        {"SKU": "1000005", "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "5", "Player": "Player Five", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"},
    ])
    raw_df.to_csv(sandbox_env["inv_file"], index=False, encoding="utf-8-sig")

    loaded = db.load_inventory_df()
    by_sku = loaded.set_index("SKU").to_dict(orient="index")
    assert by_sku["1000001"]["Print Label"] == "No"
    assert by_sku["1000002"]["Print Label"] == "No"
    assert by_sku["1000003"]["Print Label"] == "No"
    assert by_sku["1000004"]["Print Label"] == "Yes"
    assert by_sku["1000005"]["Print Label"] == "No"

    # Routine sync, merge, checklist repair, and /api/inventory save MUST preserve "No"
    synced, _ = db.sync_inventory_copy_numbers_and_files(loaded, previous_inv_df=loaded)
    db.save_inventory_df(synced)
    db.merge_inventory_updates_by_sku(
        pd.DataFrame([{"SKU": "1000001", "Team": "Yankees"}]),
        columns_to_merge=["Team"],
    )

    pd.DataFrame([{
        "Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1",
        "Player": "Aaron Judge", "Team": "New York Yankees", "Print Run": "", "Attributes": "",
    }]).to_csv(sandbox_env["chk_file"], index=False, encoding="utf-8-sig")
    hub._repair_inventory_names_from_checklist(skus=["1000001"])

    after_repair = db.load_inventory_df().set_index("SKU").to_dict(orient="index")
    assert after_repair["1000001"]["Player"] == "Aaron Judge"
    assert after_repair["1000001"]["Print Label"] == "No"

    # Routine /api/inventory save with player edit preserves Print Label = "No"
    inv_rows = db.load_inventory_df().to_dict(orient="records")
    inv_rows[1]["Player"] = "Player Two Edited"
    st_inv, _ = _invoke_handler("POST", "/api/inventory", inv_rows)
    assert st_inv == 200
    assert db.load_inventory_df().set_index("SKU").loc["1000002", "Print Label"] == "No"

    # /api/labels/generate in production mode prints ONLY 1000004 (Print Label == "Yes") and flips it to "No"
    monkeypatch.setattr(le, "generate_labels_pdf", lambda target_df, **_kw: (
        (sandbox_env["labels_dir"] / "out.pdf").write_bytes(b"%PDF-1.4\n"),
        {
            "output_pdf_path": sandbox_env["labels_dir"] / "out.pdf",
            "cards_printed": len(target_df),
            "pages_rendered": 1,
            "printed_skus": target_df["SKU"].astype(str).tolist(),
        },
    )[1])

    st_gen, gen_resp = _invoke_handler("POST", "/api/labels/generate", {"mode": "production"})
    assert st_gen == 200 and gen_resp["success"] is True
    assert gen_resp["printedSkus"] == ["1000004"]
    assert gen_resp["markedPrintedCount"] == 1
    assert db.load_inventory_df().set_index("SKU").loc["1000004", "Print Label"] == "No"

    # Bulk endpoint /api/labels/set-print-label with SKU range & cutoff_sku
    st_bulk1, b_resp1 = _invoke_handler("POST", "/api/labels/set-print-label", {
        "print_label": "Yes",
        "skus": ["1000001-1000003"],
    })
    assert st_bulk1 == 200 and b_resp1["updatedCount"] == 3
    df_b1 = db.load_inventory_df().set_index("SKU")
    assert df_b1.loc["1000001", "Print Label"] == "Yes"
    assert df_b1.loc["1000003", "Print Label"] == "Yes"

    st_bulk2, b_resp2 = _invoke_handler("POST", "/api/inventory/print-label", {
        "printLabel": "No",
        "cutoff_sku": "1000002",
    })
    assert st_bulk2 == 200
    df_b2 = db.load_inventory_df().set_index("SKU")
    assert df_b2.loc["1000001", "Print Label"] == "No"
    assert df_b2.loc["1000002", "Print Label"] == "No"
    assert df_b2.loc["1000003", "Print Label"] == "Yes"


# ==============================================================================
# 4. SCOPE-FILTER HTTP DELEGATION & JOB PAYLOAD PASS-THROUGH
# ==============================================================================
def test_scope_filters_delegation_and_job_payload_passthrough(sandbox_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    captured_sf: list[tuple[str, str, dict, dict]] = []

    fake_sf = types.ModuleType("Core.scope_filters")

    def _fake_handler(method, route, query, payload):
        captured_sf.append((method, route, query, payload))
        return (200, {"success": True, "method": method, "route": route, "payload": payload})

    fake_sf.handle_scope_filter_http_request = _fake_handler
    monkeypatch.setitem(sys.modules, "Core.scope_filters", fake_sf)

    st_g, rg = _invoke_handler("GET", "/api/scope-filters/options?set=2025%20Topps%20Stadium%20Club")
    assert st_g == 200 and rg["method"] == "GET"

    st_p, rp = _invoke_handler("POST", "/api/scope-filters/preview-count", {"scope_filters": [{"set": "2026 Topps Baseball"}]})
    assert st_p == 200 and rp["method"] == "POST"

    st_d, rd = _invoke_handler("DELETE", "/api/scope-filters/presets?name=MyPreset", {"name": "MyPreset"})
    assert st_d == 200 and rd["method"] == "DELETE"
    assert len(captured_sf) == 3

    # Job payload pass-through on /api/jobs/start, /api/jobs/start-batch-fanout, /api/batches/reprocess-card, /api/inventory/reprocess
    import cli
    dispatched: list[tuple[str, dict]] = []
    monkeypatch.setattr(cli, "start_or_queue_background_job", lambda **kw: (dispatched.append(("single", kw)), {"lane": "slot_1", "pid": 111})[1])
    monkeypatch.setattr(cli, "start_batch_scan_fanout", lambda **kw: (dispatched.append(("fanout", kw)), {"lane": "slot_1", "pid": 222})[1])

    _invoke_handler("POST", "/api/jobs/start", {
        "jobType": "scan_ingest",
        "scopeFilters": [{"set": "2026 Topps Baseball"}],
        "fastIdOnly": True,
    })
    _invoke_handler("POST", "/api/jobs/start-batch-fanout", {
        "batch_scope_filters": {"BatchA": [{"set": "2025 Topps Stadium Club"}]},
        "fast_id_only": True,
    })

    bdir = _seed_batch(sandbox_env, "Reproc_B", [{"SKU": "1000099", "Set": "2026 Topps Baseball", "Player": "Judge"}])
    _invoke_handler("POST", "/api/batches/reprocess-card", {
        "batchName": bdir.name,
        "sku": "1000099",
        "scope_filters": [{"set": "2026 Topps Baseball"}],
        "fastIdOnly": False,
    })
    _invoke_handler("POST", "/api/inventory/reprocess", {
        "sku": "1000099",
        "scopeFilters": [{"set": "2026 Topps Baseball"}],
        "fast_id_only": False,
    })

    assert len(dispatched) == 4
    assert dispatched[0][1]["payload"]["scope_filters"] == [{"set": "2026 Topps Baseball"}]
    assert dispatched[0][1]["payload"]["fast_id_only"] is True
    assert dispatched[1][1]["payload"]["batch_scope_filters"] == {"BatchA": [{"set": "2025 Topps Stadium Club"}]}
    assert dispatched[1][1]["payload"]["fast_id_only"] is True
    assert dispatched[2][1]["payload"]["scope_filters"] == [{"set": "2026 Topps Baseball"}]
    assert dispatched[2][1]["payload"]["fast_id_only"] is False
    assert dispatched[3][1]["payload"]["scope_filters"] == [{"set": "2026 Topps Baseball"}]
    assert dispatched[3][1]["payload"]["fast_id_only"] is False


# ==============================================================================
# 5. SAFE DRY-RUN / APPLY DEDUPLICATION SCRIPT (209 -> 143 STADIUM CLUB)
# ==============================================================================
def test_dedupe_stadium_club_batch_209_to_143_dry_run_and_apply(sandbox_env: dict[str, Path]):
    rows = []
    # 143 unique 2025 Topps Stadium Club cards in Penny_Sleeves_-_12022026_-_142231
    for i in range(1, 144):
        rows.append({
            "SKU": f"{1000000 + i:07d}",
            "Set": "2025 Topps Stadium Club",
            "Subset": "Base",
            "Card Number": str(i),
            "Player": f"Player {i}",
            "Copy_Number": "1",
            "Source_Batch": "Penny_Sleeves_-_12022026_-_142231",
            "Print Label": "Yes",
            "Label_Printed": "False",
        })
    # 66 duplicate re-committed rows (total 209); mark first 10 duplicate rows as Print Label="No"
    for j in range(1, 67):
        rows.append({
            "SKU": f"{1000200 + j:07d}",
            "Set": "2025 Topps Stadium Club",
            "Subset": "Base",
            "Card Number": str(j),
            "Player": f"Player {j}",
            "Copy_Number": "2",
            "Source_Batch": "Penny_Sleeves_-_12022026_-_142231",
            "Print Label": "No" if j <= 10 else "Yes",
            "Label_Printed": "True" if j <= 10 else "False",
        })
    # Unrelated batch row that must remain untouched
    rows.append({
        "SKU": "1000999",
        "Set": "2025 Topps Stadium Club",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Player 1",
        "Copy_Number": "3",
        "Source_Batch": "Other_Batch_01",
        "Print Label": "Yes",
        "Label_Printed": "False",
    })

    inv_csv = sandbox_env["inv_file"]
    pd.DataFrame(rows, columns=db.EFFECTIVE_INVENTORY_COLUMNS).fillna("").to_csv(
        inv_csv, index=False, encoding="utf-8-sig"
    )

    # Dry-run default does NOT mutate file
    res_dry = dedupe_batch_inventory_rows(inv_csv, apply=False)
    assert res_dry["success"] is True
    assert res_dry["dry_run"] is True
    assert res_dry["applied"] is False
    assert res_dry["scope_rows_before"] == 209
    assert res_dry["scope_rows_after"] == 143
    assert res_dry["duplicates_removed"] == 66
    assert len(pd.read_csv(inv_csv, dtype=str)) == 210

    # Apply creates .bak.csv, shrinks 209 -> 143, preserves Print Label="No", keeps Other_Batch_01
    res_app = dedupe_batch_inventory_rows(inv_csv, apply=True)
    assert res_app["success"] is True
    assert res_app["applied"] is True
    assert res_app["backup_path"] and Path(res_app["backup_path"]).is_file()
    assert res_app["scope_rows_after"] == 143
    assert res_app["duplicates_removed"] == 66
    assert res_app["print_label_no_preserved"] == 10

    after_df = pd.read_csv(inv_csv, dtype=str, keep_default_na=False)
    assert len(after_df) == 144  # 143 Stadium Club + 1 Other_Batch_01
    sc_df = after_df[after_df["Source_Batch"] == "Penny_Sleeves_-_12022026_-_142231"]
    assert len(sc_df) == 143
    # Cards 1..10 inherited Print Label == "No" from their duplicate row
    no_rows = sc_df[sc_df["Card Number"].isin([str(x) for x in range(1, 11)])]
    assert (no_rows["Print Label"] == "No").all()
    assert (no_rows["Label_Printed"] == "True").all()
    # Unrelated batch row preserved and Copy_Number re-synced cleanly
    other_row = after_df[after_df["SKU"] == "1000999"].iloc[0]
    assert other_row["Copy_Number"] == "2"


def test_zero_padded_sub_million_skus_print_label_and_expand_tokens(sandbox_env):
    import Core.database as db
    import launch_tabulas_hub as hub

    # 1. `_expand_sku_tokens` preserves leading zeros on single tokens and ranges < 1,000,000
    assert hub._expand_sku_tokens(["0000101"]) == ["0000101"]
    assert hub._expand_sku_tokens(["0000101-0000106"]) == [
        "0000101", "0000102", "0000103", "0000104", "0000105", "0000106"
    ]
    assert hub._expand_sku_tokens(["1000001-1000003"]) == ["1000001", "1000002", "1000003"]

    # 2. `POST /api/labels/set-print-label` updates zero-padded 7-digit SKUs (`0000101..0000106`) cleanly
    seed_rows = [
        {
            "SKU": f"000010{i}",
            "Status": "In Stock",
            "Set": "2025 Topps Series 1",
            "Subset": "Base",
            "Card Number": str(i),
            "Player": f"Player {i}",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Is_Graded": "False",
        }
        for i in range(1, 7)
    ]
    db.save_inventory_df(pd.DataFrame(seed_rows))

    st1, res1 = _invoke_handler("POST", "/api/labels/set-print-label", {"print_label": "No", "skus": ["0000101"]})
    assert st1 == 200 and res1["success"] is True and res1["updatedCount"] == 1
    assert db.load_inventory_df().set_index("SKU").loc["0000101", "Print Label"] == "No"

    st2, res2 = _invoke_handler("POST", "/api/labels/set-print-label", {"print_label": "No", "skus": ["0000101-0000106"]})
    assert st2 == 200 and res2["success"] is True and res2["updatedCount"] == 6
    assert (db.load_inventory_df()["Print Label"] == "No").all()

    # Unpadded numeric token ("102") also matches canonical "0000102" via database.set_inventory_print_label
    st3, res3 = _invoke_handler("POST", "/api/labels/set-print-label", {"print_label": "Yes", "skus": ["102"]})
    assert st3 == 200 and res3["success"] is True and res3["updatedCount"] == 1
    assert db.load_inventory_df().set_index("SKU").loc["0000102", "Print Label"] == "Yes"

