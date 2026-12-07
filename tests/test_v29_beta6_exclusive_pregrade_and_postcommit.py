from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pandas as pd
import pytest
from PIL import Image


def _make_scan_png_pair(folder: Path, idx_1based: int, seed: int = 101) -> tuple[Path, Path]:
    """Creates a realistic synthetic Front/Back `.png` scan pair on a dark platen for Stage-0 discovery."""
    folder.mkdir(parents=True, exist_ok=True)
    H, W = 380, 276
    f_im = np.full((H, W, 3), 18, dtype=np.uint8)
    b_im = np.full((H, W, 3), 18, dtype=np.uint8)
    f_im[20:360, 20:256] = (238, 238, 238)
    rng = np.random.RandomState(seed + idx_1based * 37)
    photo_small = rng.randint(40, 195, size=(24, 18, 3), dtype=np.uint8)
    photo = cv2.resize(photo_small, (180, 268), interpolation=cv2.INTER_NEAREST)
    f_im[56:324, 48:228] = photo
    cv2.rectangle(f_im, (48, 56), (228, 324), (30, 45, 70), 2)
    b_im[20:360, 20:256] = (232, 230, 224)
    for row_y in range(95, 285, 24):
        cv2.line(b_im, (36, row_y), (240, row_y), (90, 95, 105), 2)
    f_path = folder / f"PS_{idx_1based:04d}_F.png"
    b_path = folder / f"PS_{idx_1based:04d}_B.png"
    cv2.imwrite(str(f_path), f_im)
    cv2.imwrite(str(b_path), b_im)
    return f_path, b_path


def _make_card_jpeg(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (320, 448), color=color)
    im.save(path, format="JPEG", quality=88)


def _make_card_webp(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (180, 252), color=color)
    im.save(path, format="WEBP", quality=80)


def _build_manifest_row(
    sku: str,
    *,
    set_name: str = "2024 Topps Chrome",
    subset: str = "Base",
    card_num: str = "#1",
    player: str = "Shohei Ohtani",
    team: str = "Dodgers",
    needs_review: str = "False",
    unknown_card: str = "False",
    est_psa: str = "",
    centering_lr: str = "",
    centering_tb: str = "",
    corners_file: str = "",
    is_graded: str = "False",
) -> dict[str, str]:
    return {
        "SKU": sku,
        "Set": set_name,
        "Subset_Parallel": subset,
        "Card_Number": card_num,
        "Player": player,
        "Team": team,
        "Print_Run": "",
        "Attributes": "",
        "Copy_Number": "1",
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Needs_Review": needs_review,
        "Unknown_Card": unknown_card,
        "Manual_Override": "False",
        "OCR_Confidence": "195" if unknown_card != "True" else "35",
        "OCR_Signals": "Card# | Player",
        "Identification_Signals": "Tier1",
        "Raw_OCR": "TOPPS",
        "Holder_Type": "Toploader",
        "Template_Similarity": "0.950" if unknown_card != "True" else "0.100",
        "Top_3_Template_Candidates": "",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Front_File": f"{sku}_F.jpg",
        "Back_File": f"{sku}_B.jpg",
        "Corners_File": corners_file,
        "Est_Grade": "",
        "Est_PSA": est_psa,
        "Est_BGS": "",
        "Centering_LR": centering_lr,
        "Centering_TB": centering_tb,
        "Sub_Centering": "",
        "Sub_Corners": "",
        "Sub_Edges": "",
        "Sub_Surface": "",
        "Grading_Notes": "Stage-1 Fast ID",
        "Raw_Price": "2.00",
        "Min_Sale_Price": "1.50",
        "Rec_Sale_Price": "2.00",
        "PSA_9_Price": "",
        "BGS_9_5_Price": "",
        "PSA_10_Price": "",
        "Est_Graded_PSA": "",
        "Est_Graded_BGS": "",
        "EV_PSA": "",
        "EV_BGS": "",
        "Best_Grader": "",
        "Max_Net_Gain": "",
        "Recommended_Action": "",
        "Is_Graded": is_graded,
        "Graded_Company": "",
        "Graded_Grade": "",
        "Cert_Number": "",
        "Cert_Lookup_URL": "",
        "Stack_ID": "",
        "Stack_Role": "leader",
        "Stack_Count": "1",
        "Stack_Seq": "1",
        "Original_Batch": "",
        "Parked_At": "",
        "Parked_Note": "",
    }


def _write_manifest(batch_dir: Path, rows: list[dict[str, str]]) -> None:
    batch_dir.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0].keys()) if rows else ["SKU", "Set", "Player"]
    with open(batch_dir / "Batch_Inventory_Manifest.csv", "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "Hub"
    set_lib_dir = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"

    data_dir = base_dir / "Data"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    logs_dir = base_dir / "Logs"
    batches_dir = set_lib_dir / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = set_lib_dir / "_My_Collection"
    ref_dir = set_lib_dir / "Reference_Library"
    processed_arc = archive_dir / "Processed_Batches"
    raw_arc = archive_dir / "Raw_Scans"

    for d in (
        data_dir,
        cache_dir,
        cache_sys,
        logs_dir,
        batches_dir,
        input_dir,
        reviewed_dir,
        ref_dir,
        processed_arc,
        raw_arc,
        vault_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    inv_file = data_dir / "Inventory.csv"
    chk_file = data_dir / "Master_Checklist.csv"
    active_file = data_dir / "Active_Staging_Batch.csv"
    q_db = cache_sys / "global_scan_queue.sqlite3"

    pd.DataFrame(
        [
            {
                "Set": "2024 Topps Chrome",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Shohei Ohtani",
                "Team": "Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2024 Topps Chrome",
                "Subset": "Base",
                "Card Number": "2",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print Run": "",
                "Attributes": "",
            },
        ]
    ).to_csv(chk_file, index=False, encoding="utf-8-sig")

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    import Core.batch_processor as _bp
    import Core.commit_pipeline as _cp
    import Core.config as _cfg
    import Core.database as _db
    import Core.global_scan_queue as _gsq
    import Core.scope_staging as _ss
    import Core.vision_grader as _vg
    import cli as _cli

    for mod in (_cfg, _db, _bp, _vg):
        monkeypatch.setattr(mod, "BASE_DIR", base_dir, raising=False)
        monkeypatch.setattr(mod, "SET_LIBRARY_DIR", set_lib_dir, raising=False)
        monkeypatch.setattr(mod, "ARCHIVE_DIR", archive_dir, raising=False)
        monkeypatch.setattr(mod, "DATA_DIR", data_dir, raising=False)
        monkeypatch.setattr(mod, "CACHE_DIR", cache_dir, raising=False)
        monkeypatch.setattr(mod, "CACHE_SYSTEM_DIR", cache_sys, raising=False)
        monkeypatch.setattr(mod, "LOGS_DIR", logs_dir, raising=False)
        monkeypatch.setattr(mod, "INVENTORY_FILE", inv_file, raising=False)
        monkeypatch.setattr(mod, "CHECKLIST_PATH", chk_file, raising=False)
        monkeypatch.setattr(mod, "ACTIVE_BATCH_FILE", active_file, raising=False)
        monkeypatch.setattr(mod, "BATCHES_DIR", batches_dir, raising=False)
        monkeypatch.setattr(mod, "INPUT_PATH", input_dir, raising=False)
        monkeypatch.setattr(mod, "FALLBACK_SCAN_PATH", input_dir, raising=False)
        monkeypatch.setattr(mod, "REVIEWED_CARDS_DIR", reviewed_dir, raising=False)
        monkeypatch.setattr(mod, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
        monkeypatch.setattr(mod, "PROCESSED_ARCHIVE_DIR", processed_arc, raising=False)
        monkeypatch.setattr(mod, "ARCHIVE_SCAN_PATH", raw_arc, raising=False)

    monkeypatch.setattr(_cli, "BASE_DIR", base_dir, raising=False)
    monkeypatch.setattr(_cli, "LOGS_DIR", logs_dir, raising=False)
    monkeypatch.setattr(_cli, "_resolve_live_logs_dir", lambda: logs_dir, raising=False)
    monkeypatch.setattr(_ss, "_get_live_batches_dir", lambda: batches_dir, raising=False)
    monkeypatch.setattr(_gsq, "_resolve_live_batches_dir", lambda: batches_dir, raising=False)

    monkeypatch.setattr(
        _cp,
        "_resolve_runtime_paths",
        lambda: {
            "base_dir": base_dir,
            "set_lib_dir": set_lib_dir,
            "archive_dir": archive_dir,
            "batches_dir": batches_dir,
            "reviewed_dir": reviewed_dir,
            "input_path": input_dir,
            "fallback_scan_path": input_dir,
            "archive_scan_path": raw_arc,
            "processed_archive_dir": processed_arc,
            "cache_dir": cache_dir,
            "cache_system_dir": cache_sys,
            "logs_dir": logs_dir,
            "inventory_file": inv_file,
        },
        raising=False,
    )

    yield {
        "base_dir": base_dir,
        "set_lib_dir": set_lib_dir,
        "archive_dir": archive_dir,
        "data_dir": data_dir,
        "cache_sys": cache_sys,
        "logs_dir": logs_dir,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "reviewed_dir": reviewed_dir,
        "inv_file": inv_file,
        "chk_file": chk_file,
        "q_db": q_db,
    }
    _gsq.set_stage2_polish_fn(None)


def test_two_concurrent_workers_claim_40_strictly_disjoint_skus_and_deduplicate_enqueues(
    isolated_env: dict[str, Path],
) -> None:
    """
    Root Cause #1:
      - Enqueue 40 pending SKUs into `stage2_polish_queue` (plus duplicate enqueue attempts
        across repeated calls and spaced/underscored aliases) and verify SQLite holds strictly 40 rows.
      - Run 2 concurrent workers (`slot_polish_1` and `slot_polish_2`) draining the queue in parallel.
      - Verify 40 total SKUs processed, BOTH workers participate, and `len(set(w1) & set(w2)) == 0`.
    """
    import Core.global_scan_queue as gsq

    db_path = isolated_env["q_db"]
    gsq.init_queue_db(db_path)

    skus_40 = [f"{1019601 + i:07d}" for i in range(40)]
    r1 = gsq.enqueue_stage2_polish(
        "Committed_Inventory",
        skus_40,
        source="post_commit_auto",
        scope="committed",
        batch_or_set="_My_Collection",
        priority=50,
        db_path=db_path,
        out_dir="",
        start_workers=False,
    )
    assert r1["enqueued"] == 40

    # Duplicate enqueue calls (including under another batch label / inventory backfill) MUST NOT duplicate pending rows
    r_dup1 = gsq.enqueue_stage2_polish(
        "Committed_Inventory",
        skus_40[:15],
        source="post_commit_auto",
        scope="committed",
        batch_or_set="_My_Collection",
        db_path=db_path,
        out_dir="",
        start_workers=False,
    )
    assert r_dup1["enqueued"] == 0

    r_dup2 = gsq.enqueue_stage2_polish(
        "Toploaders - 12022026 - 201103",
        skus_40[:10],
        source="manual_regrade_batch",
        scope="uncommitted_batch",
        db_path=db_path,
        out_dir="",
        start_workers=False,
        force_uncommitted=True,
    )
    assert r_dup2["enqueued"] == 0

    conn = sqlite3.connect(str(db_path))
    try:
        cnt_rows = conn.execute("SELECT COUNT(*) FROM stage2_polish_queue WHERE status = 'pending'").fetchone()[0]
    finally:
        conn.close()
    assert cnt_rows == 40

    w1_claimed: list[str] = []
    w2_claimed: list[str] = []
    overlap_guard_lock = threading.Lock()
    active_now: set[str] = set()
    concurrent_duplicates: list[str] = []

    def _mock_polish(_out_dir: Any, sku_s: str, **_kw: Any) -> dict[str, Any]:
        with overlap_guard_lock:
            if sku_s in active_now:
                concurrent_duplicates.append(sku_s)
            active_now.add(sku_s)
        time.sleep(0.015)
        with overlap_guard_lock:
            active_now.discard(sku_s)
        return {
            "ok": True,
            "committed_inventory": True,
            "grade_fields": {
                "Est_PSA": "9",
                "Est_BGS": "9.0",
                "Centering_LR": "52/48",
                "Centering_TB": "51/49",
            },
            "corners_file": f"{sku_s}_C.jpg",
        }

    gsq.set_stage2_polish_fn(_mock_polish)
    start_barrier = threading.Barrier(2)

    def _run_worker(lane_id: str, sink: list[str]) -> dict[str, Any]:
        start_barrier.wait(timeout=5.0)
        return gsq.run_stage2_polish_worker(
            lane_id,
            db_path=db_path,
            idle_exit_sec=0.35,
            progress_cb=lambda ev: sink.append(str(ev["sku"])) if ev.get("event") == "item_claimed" else None,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_worker, "slot_polish_1", w1_claimed)
        f2 = pool.submit(_run_worker, "slot_polish_2", w2_claimed)
        res1 = f1.result(timeout=30.0)
        res2 = f2.result(timeout=30.0)

    assert res1["ok"] is True and res2["ok"] is True
    assert concurrent_duplicates == []
    assert len(w1_claimed) > 0, "Worker #1 must claim SKUs"
    assert len(w2_claimed) > 0, "Worker #2 must claim SKUs"
    assert len(w1_claimed) + len(w2_claimed) == 40
    assert len(set(w1_claimed) & set(w2_claimed)) == 0
    assert set(w1_claimed) | set(w2_claimed) == set(skus_40)

    # Verify DB rows are all 'done' and preserve distinct per-worker `claimed_by` attribution
    conn = sqlite3.connect(str(db_path))
    try:
        rows_db = conn.execute("SELECT sku, status, claimed_by FROM stage2_polish_queue").fetchall()
    finally:
        conn.close()
    assert len(rows_db) == 40
    assert all(r[1] == "done" for r in rows_db)
    assert {r[2] for r in rows_db} == {"slot_polish_1", "slot_polish_2"}


def test_api_lanes_reports_distinct_active_skus_for_slot_polish_1_and_slot_polish_2(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Root Cause #2:
      - Hold `slot_polish_1` actively claiming SKU `1019612` and `slot_polish_2` claiming SKU `1019613`.
      - Verify `/api/lanes` (`_get_live_lanes_and_logs()`) reports distinct per-worker `current_sku`,
        `subtitle` (`Grading SKU 1019612` vs `Grading SKU 1019613`), and `stage2_workers` entries.
      - Verify when only `slot_polish_1` holds a claim, `slot_polish_2` NEVER mirrors `1019612`.
    """
    import Core.global_scan_queue as gsq
    import launch_tabulas_hub as hub

    db_path = isolated_env["q_db"]
    gsq.init_queue_db(db_path)

    # Ensure `get_active_queue_summary` inside `_get_live_lanes_and_logs` reads our %TEMP% DB
    monkeypatch.setattr(gsq, "resolve_queue_db_path", lambda p=None: Path(p) if p else db_path)

    gsq.enqueue_stage2_polish(
        "Committed_Inventory",
        ["1019612", "1019613"],
        source="post_commit_auto",
        scope="committed",
        batch_or_set="_My_Collection",
        priority=50,
        db_path=db_path,
        out_dir="",
        start_workers=False,
    )

    c1 = gsq.claim_next_stage2_polish_item("slot_polish_1", db_path=db_path)
    assert c1 is not None and c1["sku"] == "1019612" and c1["claimed_by"] == "slot_polish_1"

    # With ONLY slot_polish_1 claimed, slot_polish_2 MUST NOT display slot_polish_1's SKU!
    snap_one = hub._get_live_lanes_and_logs()
    lanes_one = snap_one["lanes"]
    assert lanes_one["slot_polish_1"]["current_sku"] == "1019612"
    assert "Grading SKU 1019612" in lanes_one["slot_polish_1"]["subtitle"]
    assert lanes_one["slot_polish_2"]["current_sku"] == ""
    assert "1019612" not in str(lanes_one["slot_polish_2"].get("subtitle") or "")

    # Now slot_polish_2 claims the second distinct SKU (`1019613`)
    c2 = gsq.claim_next_stage2_polish_item("slot_polish_2", db_path=db_path)
    assert c2 is not None and c2["sku"] == "1019613" and c2["claimed_by"] == "slot_polish_2"

    snap_both = hub._get_live_lanes_and_logs()
    lanes_both = snap_both["lanes"]
    assert lanes_both["slot_polish_1"]["status"] == "RUNNING"
    assert lanes_both["slot_polish_2"]["status"] == "RUNNING"
    assert lanes_both["slot_polish_1"]["current_sku"] == "1019612"
    assert lanes_both["slot_polish_2"]["current_sku"] == "1019613"
    assert "Grading SKU 1019612" in lanes_both["slot_polish_1"]["subtitle"]
    assert "Grading SKU 1019613" in lanes_both["slot_polish_2"]["subtitle"]
    assert "Grading SKU 1019612" in lanes_both["slot_polish_1"]["current_item"]
    assert "Grading SKU 1019613" in lanes_both["slot_polish_2"]["current_item"]

    s2_workers = {w["slot"]: w for w in snap_both["active_queue_summary"]["stage2_workers"]}
    assert s2_workers["slot_polish_1"]["current_sku"] == "1019612"
    assert s2_workers["slot_polish_2"]["current_sku"] == "1019613"
    assert s2_workers["slot_polish_1"]["subtitle"] == "Grading SKU 1019612"
    assert s2_workers["slot_polish_2"]["subtitle"] == "Grading SKU 1019613"


def test_zero_uncommitted_auto_enqueue_and_post_commit_auto_enqueue_with_manual_override(
    isolated_env: dict[str, Path],
) -> None:
    """
    Root Cause #3:
      1. Stage-1/2 scan completion on an uncommitted batch enqueues `0` items in `stage2_polish_queue`.
      2. Uncommitted `enqueue_stage2_polish(..., force_uncommitted=False)` & `enqueue_confirmed_skus_for_stage2()`
         refuse uncommitted batches (`enqueued == 0`).
      3. Manual override (`enqueue_batch_for_manual_pregrade(..., force_uncommitted=True)`) works on demand.
      4. `commit_batches(..., auto_park_holdouts=True)` auto-enqueues ONLY the committed `_My_Collection`
         SKUs (NOT parked `_Parked_Unknowns` holdouts), stays dormant while another Stage-1 scan item is
         pending, and automatically wakes + grades once Stage-1 drains to 0!
    """
    from Core.commit_pipeline import commit_batches
    import Core.global_scan_queue as gsq

    db_path = isolated_env["q_db"]
    batches_dir = isolated_env["batches_dir"]
    input_dir = isolated_env["input_dir"]

    # --- Part A: Stage-1/2 ingestion on uncommitted batch MUST enqueue 0 pre-grade items ---
    bn_uncomm = "Toploaders - 12022026 - 201103"
    scan_dir = input_dir / bn_uncomm
    for i in range(1, 4):
        _make_scan_png_pair(scan_dir, i, seed=100 + i * 50)

    enq_uncomm = gsq.enqueue_scoped_batches(
        [{"batch_name": bn_uncomm, "folder_path": str(scan_dir), "batting_order": 1}],
        db_path=db_path,
        auto_spawn_workers=False,
    )
    assert int((enq_uncomm.get("active_queue_summary") or {}).get("total_cards") or 0) == 3

    graded_skus: list[str] = []

    def _mock_stage2(_out_dir: Any, sku_s: str, **_kw: Any) -> dict[str, Any]:
        graded_skus.append(str(sku_s))
        return {
            "ok": True,
            "committed_inventory": True,
            "grade_fields": {
                "Est_PSA": "9",
                "Est_BGS": "9.0",
                "Centering_LR": "50/50",
                "Centering_TB": "50/50",
            },
            "corners_file": f"{sku_s}_C.jpg",
        }

    gsq.set_stage2_polish_fn(_mock_stage2)

    gsq.run_queue_consumer_worker(
        "slot_1",
        db_path=db_path,
        card_processor_fn=lambda it: {
            "SKU": it["preassigned_sku"],
            "Set": "2024 Topps Chrome",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Shohei Ohtani",
            "Needs_Review": "False",
            "Is_Graded": "False",
            "Est_PSA": "",
        },
    )

    conn = sqlite3.connect(str(db_path))
    try:
        s2_count_after_s1 = conn.execute("SELECT COUNT(*) FROM stage2_polish_queue").fetchone()[0]
    finally:
        conn.close()
    assert s2_count_after_s1 == 0, "Stage-1/2 completion MUST enqueue 0 pre-grade items for uncommitted batches"
    assert graded_skus == []

    # Uncommitted auto-enqueue / Guided Review confirmation hooks MUST also enqueue 0 rows
    r_refused = gsq.enqueue_stage2_polish(
        bn_uncomm,
        ["1000001"],
        source="stage1_definitive",
        db_path=db_path,
        start_workers=False,
    )
    assert r_refused["enqueued"] == 0 and r_refused.get("skipped_uncommitted") is True
    r_conf = gsq.enqueue_confirmed_skus_for_stage2(bn_uncomm, ["1000001"], db_path=db_path)
    assert r_conf["enqueued"] == 0

    # --- Part B: Build uncommitted batch with 2 ready cards + 1 Unknown holdout for Manual Override & Commit ---
    bn_commit = "Toploaders_Commit_Test"
    b_dir = batches_dir / bn_commit
    prev_dir = b_dir / "_previews"
    rows = [
        _build_manifest_row("1019701", player="Shohei Ohtani", card_num="#1", needs_review="False", unknown_card="False", est_psa=""),
        _build_manifest_row("1019702", player="Aaron Judge", card_num="#2", needs_review="False", unknown_card="False", est_psa="9", centering_lr="50/50", centering_tb="50/50", corners_file=""),
        _build_manifest_row("1019703", set_name="Unknown Set", player="Unknown Player", card_num="", needs_review="True", unknown_card="True", est_psa=""),
    ]
    for r in rows:
        sk = r["SKU"]
        _make_card_jpeg(b_dir / f"{sk}_F.jpg", (80, 140, 210))
        _make_card_jpeg(b_dir / f"{sk}_B.jpg", (210, 190, 170))
        _make_card_webp(prev_dir / f"{sk}_F.webp", (80, 140, 210))
        _make_card_webp(prev_dir / f"{sk}_B.webp", (210, 190, 170))
    _write_manifest(b_dir, rows)
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps(
            {
                r["SKU"]: {
                    "preview_f_path": f"_previews/{r['SKU']}_F.webp",
                    "preview_b_path": f"_previews/{r['SKU']}_B.webp",
                }
                for r in rows
            }
        ),
        encoding="utf-8",
    )

    # Explicit manual override (`force_uncommitted=True`) MUST work on demand!
    man_res = gsq.enqueue_batch_for_manual_pregrade(
        bn_commit,
        skus=["1019701"],
        out_dir=b_dir,
        db_path=db_path,
        force_uncommitted=True,
        force_workers=True,
    )
    assert man_res["enqueued"] == 1
    assert gsq.wait_for_stage2_polish_idle(db_path=db_path, timeout=10.0)
    assert "1019701" in graded_skus

    # Clear queue & graded log before testing strict post-commit auto-enqueue + Stage-1 dormancy gate
    graded_skus.clear()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DELETE FROM stage2_polish_queue")
        conn.commit()
    finally:
        conn.close()

    # Stage an active Stage-1 scan batch so `has_active_scan_queue_work(db_path)` is True during Commit!
    active_s1_dir = input_dir / "Active_S1_Batch"
    _make_scan_png_pair(active_s1_dir, 1, seed=777)
    gsq.enqueue_scoped_batches(
        [{"batch_name": "Active_S1_Batch", "folder_path": str(active_s1_dir), "batting_order": 1}],
        db_path=db_path,
        auto_spawn_workers=False,
    )
    assert gsq.has_active_scan_queue_work(db_path) is True

    # Commit with `auto_park_holdouts=True`: commits 1019701 (ungraded) + 1019702 (missing _C.jpg),
    # parks 1019703 into _Parked_Unknowns!
    res_commit = commit_batches(
        [bn_commit],
        move_images=True,
        wait_phase2=True,
        recalculate_sales_strategy=False,
        auto_park_holdouts=True,
    )
    assert res_commit["success"] is True
    assert res_commit["committed_cards"] == 2
    assert res_commit["parked_cards"] == 1
    assert res_commit["parked_skus"] == ["1019703"]

    s3_info = res_commit["stage3_grading"]
    assert s3_info["enqueued"] == 2
    assert sorted(s3_info["matched_skus"]) == ["1019701", "1019702"]
    assert s3_info["dormant"] is True
    assert s3_info["workers_started"] == 0
    assert graded_skus == [], "Pre-graders must stay strictly dormant while Stage-1 scan work is active"

    # Confirm ONLY committed `_My_Collection` SKUs sit in `stage2_polish_queue` (NEVER parked holdout 1019703!)
    conn = sqlite3.connect(str(db_path))
    try:
        q_rows = conn.execute(
            "SELECT sku, scope, batch_or_set, status FROM stage2_polish_queue ORDER BY sku ASC"
        ).fetchall()
    finally:
        conn.close()
    assert q_rows == [
        ("1019701", "committed", "_My_Collection", "pending"),
        ("1019702", "committed", "_My_Collection", "pending"),
    ]

    # Drain Active_S1_Batch -> Stage-1 hits 0 pending/claimed -> wakes Stage-2 workers for committed SKUs ONLY!
    gsq.run_queue_consumer_worker(
        "slot_1",
        db_path=db_path,
        card_processor_fn=lambda it: {
            "SKU": it["preassigned_sku"],
            "Set": "2024 Topps Chrome",
            "Player": "Shohei Ohtani",
            "Needs_Review": "False",
            "Is_Graded": "False",
            "Est_PSA": "",
        },
    )
    assert gsq.has_active_scan_queue_work(db_path) is False
    assert gsq.wait_for_stage2_polish_idle(db_path=db_path, timeout=10.0)
    assert sorted(graded_skus) == ["1019701", "1019702"]
    assert "1019703" not in graded_skus
