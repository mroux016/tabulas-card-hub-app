from __future__ import annotations

import csv
import json
import sqlite3
import time
from pathlib import Path

import pandas as pd
import pytest
from PIL import Image


def _make_card_img(path: Path, color: tuple[int, int, int] = (40, 90, 160)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (300, 420), color=color)
    im.save(path, format="PNG")


def test_flush_200_completed_rows_under_100ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.database as db
    import Core.global_scan_queue as gsq

    inv_path = tmp_path / "Data" / "Inventory.csv"
    inv_path.parent.mkdir(parents=True, exist_ok=True)
    inv_rows = [
        {
            "SKU": str(1000000 + i),
            "Set": "1991 Topps",
            "Subset": "Base",
            "Card Number": str(i),
            "Player": f"Existing Player {i}",
            "Is_Graded": "False",
        }
        for i in range(1, 501)
    ]
    pd.DataFrame(inv_rows).to_csv(inv_path, index=False, encoding="utf-8-sig")
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_path)
    db._INV_COPY_COUNT_CACHE["sig"] = None
    db._INV_COPY_COUNT_CACHE["counts"] = {}

    db_path = tmp_path / "queue.sqlite3"
    out_dir = tmp_path / "Batches" / "Batch_FastFlush"
    out_dir.mkdir(parents=True, exist_ok=True)

    conn = gsq._open_queue_db(db_path, ensure_schema=True)
    try:
        conn.execute(
            """
            INSERT INTO scan_batches (batch_name, folder_path, out_dir, status, total_cards, batting_order)
            VALUES (?, ?, ?, 'running', 200, 1)
            """,
            ("Batch_FastFlush", str(tmp_path / "Incoming"), str(out_dir)),
        )
        for i in range(1, 201):
            sku = str(2000000 + i)
            mrow = {
                "SKU": sku,
                "Set": "1991 Topps",
                "Subset_Parallel": "Base",
                "Card_Number": str(i),
                "Player": f"Player {i}",
                "Needs_Review": "False",
                "Est_PSA": "",
                "Source_Batch": "Batch_FastFlush",
            }
            conn.execute(
                """
                INSERT INTO scan_card_items (
                    batch_name, batting_order, scan_index, source_key, preassigned_sku,
                    status, manifest_row_json, item_metadata_json, card_geometry_json
                ) VALUES (?, 1, ?, ?, ?, 'done', ?, ?, ?)
                """,
                (
                    "Batch_FastFlush",
                    i,
                    f"unit_{i:03d}.png",
                    sku,
                    json.dumps(mrow),
                    json.dumps({"sku": sku}),
                    json.dumps({"sku": sku}),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    # Warm the mtime cache once, then time the flush with 200 completed rows
    db.get_existing_copy_counts_batch()
    t0 = time.perf_counter()
    res = gsq.flush_batch_outputs_from_queue("Batch_FastFlush", db_path=db_path, finalize_if_complete=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert res["ok"] is True
    assert res["rows_written"] == 200
    assert elapsed_ms < 100.0, f"flush_batch_outputs_from_queue took {elapsed_ms:.1f}ms (>= 100ms)"


def test_stage2_post_flush_enqueue_unflushed_requeue_and_reconcile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.batch_processor as bp
    import Core.database as db
    import Core.global_scan_queue as gsq

    monkeypatch.setattr(db, "INVENTORY_FILE", tmp_path / "Data" / "Inventory.csv")
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", tmp_path / "_My_Collection")
    db_path = tmp_path / "queue.sqlite3"
    out_dir = tmp_path / "Batches" / "Batch_Sync"
    out_dir.mkdir(parents=True, exist_ok=True)
    man_path = out_dir / "Batch_Inventory_Manifest.csv"
    man_path.write_text("SKU,Player,Needs_Review,Is_Graded,Est_PSA,Stage2_Status\n1000001,Test Card,False,False,,\n", encoding="utf-8-sig")

    # 1. Unflushed SKU (not yet in Batch_Inventory_Manifest.csv) must NOT be treated as deleted_by_user
    res_unflushed = bp.run_stage2_polish_for_sku(out_dir, "1000999")
    assert res_unflushed["ok"] is False
    assert res_unflushed.get("reason") != "deleted_by_user"
    assert res_unflushed.get("retryable") is True

    # 2. Enqueue 1000999 in stage2_polish_queue and verify process_stage2_item requeues with backoff instead of marking done
    gsq.enqueue_stage2_polish("Batch_Sync", ["1000999"], db_path=db_path, out_dir=out_dir, start_workers=False)
    claimed = gsq.claim_next_stage2_items("slot_polish_1", limit=1, db_path=db_path)
    assert len(claimed) == 1
    p_res = gsq.process_stage2_item(claimed[0], db_path=db_path)
    assert p_res.get("requeued") is True
    assert p_res.get("retry_count") == 1

    conn = gsq._open_queue_db(db_path, ensure_schema=False)
    try:
        row = conn.execute("SELECT status, retry_count, available_after FROM stage2_polish_queue WHERE sku='1000999'").fetchone()
        assert row["status"] == "pending"
        assert int(row["retry_count"]) == 1
        assert float(row["available_after"]) > time.time()
    finally:
        conn.close()

    # 3. Reconcile must reset 'done' rows back to 'pending' when Est_PSA is still empty on disk
    gsq.enqueue_stage2_polish("Batch_Sync", ["1000001"], db_path=db_path, out_dir=out_dir, start_workers=False)
    conn = gsq._open_queue_db(db_path, ensure_schema=False)
    try:
        conn.execute("UPDATE stage2_polish_queue SET status='done' WHERE sku='1000001'")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(gsq, "_resolve_live_batches_dir", lambda: tmp_path / "Batches")
    rec_res = gsq.reconcile_missing_stage2_items(db_path=db_path, release_orphaned_claimed=True)
    assert rec_res["reconciled_stage2"] >= 1
    conn = gsq._open_queue_db(db_path, ensure_schema=False)
    try:
        row2 = conn.execute("SELECT status FROM stage2_polish_queue WHERE sku='1000001'").fetchone()
        assert row2["status"] == "pending"
    finally:
        conn.close()


def test_post_commit_stage2_grades_directly_in_inventory_and_prioritizes_ready_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import Core.batch_processor as bp
    import Core.database as db
    import Core.global_scan_queue as gsq
    import Core.vision_grader as vg

    inv_path = tmp_path / "Data" / "Inventory.csv"
    inv_path.parent.mkdir(parents=True, exist_ok=True)
    reviewed_dir = tmp_path / "_My_Collection"
    set_dir = reviewed_dir / "1991_Topps"
    front_name = "1991_Topps_Base_100_Ken_Griffey_Jr_[3000001]_F.png"
    back_name = "1991_Topps_Base_100_Ken_Griffey_Jr_[3000001]_B.png"
    _make_card_img(set_dir / front_name, (20, 60, 120))
    _make_card_img(set_dir / back_name, (120, 60, 20))

    pd.DataFrame(
        [
            {
                "SKU": "3000001",
                "Set": "1991 Topps",
                "Subset": "Base",
                "Card Number": "100",
                "Player": "Ken Griffey Jr.",
                "Is_Graded": "False",
                "Front_File": front_name,
                "Back_File": back_name,
                "Corners_File": "",
                "Est_PSA": "",
                "Est_BGS": "",
                "Centering_LR": "",
                "Centering_TB": "",
                "Grading_Notes": "Stage-1 Fast ID",
                "Source_Batch": "Batch_Committed",
            }
        ]
    ).to_csv(inv_path, index=False, encoding="utf-8-sig")

    monkeypatch.setattr(db, "INVENTORY_FILE", inv_path)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda f_im, b_im, **_kw: {
            "Est_PSA": "9",
            "Est_BGS": "9.0",
            "Est_Grade": "PSA 9 / BGS 9.0",
            "Centering_LR": "52/48",
            "Centering_TB": "51/49",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.0",
            "Sub_Edges": "9.0",
            "Sub_Surface": "9.0",
        },
    )

    # Batch directory no longer exists because it was committed
    missing_batch_dir = tmp_path / "Batches" / "Batch_Committed"
    db_path = tmp_path / "queue.sqlite3"
    gsq.enqueue_stage2_polish("Batch_Committed", ["3000001"], db_path=db_path, out_dir=missing_batch_dir, start_workers=False)

    # Also test Stage-1-complete batch prioritization in claim_next_stage2_items
    conn = gsq._open_queue_db(db_path, ensure_schema=True)
    try:
        conn.execute(
            "INSERT INTO scan_batches (batch_name, folder_path, out_dir, status, total_cards, batting_order) VALUES ('Batch_ActiveS1', 'x', 'y', 'running', 1, 1)"
        )
        conn.execute(
            "INSERT INTO scan_card_items (batch_name, batting_order, scan_index, source_key, preassigned_sku, status) VALUES ('Batch_ActiveS1', 1, 1, 'a.png', '3000099', 'claimed')"
        )
        conn.execute(
            "INSERT INTO scan_batches (batch_name, folder_path, out_dir, status, total_cards, batting_order) VALUES ('Batch_Committed', 'x', ?, 'READY_FOR_REVIEW', 1, 2)",
            (str(missing_batch_dir),),
        )
        conn.execute(
            "INSERT INTO stage2_polish_queue (batch_name, sku, out_dir, status, source, enqueued_at) VALUES ('Batch_ActiveS1', '3000099', 'y', 'pending', 'stage1_definitive', 1.0)"
        )
        # Ensure Batch_ActiveS1 was inserted with lower s2_id or test ordering: Batch_Committed has no pending/claimed S1 items so it must be claimed first!
        conn.execute("UPDATE stage2_polish_queue SET s2_id = 100 WHERE sku = '3000001'")
        conn.execute("UPDATE stage2_polish_queue SET s2_id = 1 WHERE sku = '3000099'")
        conn.commit()
    finally:
        conn.close()

    claimed = gsq.claim_next_stage2_items("slot_polish_1", limit=1, db_path=db_path)
    assert len(claimed) == 1
    assert claimed[0]["sku"] == "3000001", "Stage-1-complete batch should be prioritized ahead of active scanning batch"

    # Run process_stage2_item on the committed batch SKU
    gsq.set_stage2_polish_fn(None)
    res = gsq.process_stage2_item(claimed[0], db_path=db_path)
    assert res["ok"] is True
    assert res["grade_fields"]["Est_PSA"] == "9"
    assert not missing_batch_dir.exists(), "Committed batch folder must not be recreated"

    expected_c = set_dir / "1991_Topps_Base_100_Ken_Griffey_Jr_[3000001]_C.jpg"
    assert expected_c.is_file()

    inv_after = pd.read_csv(inv_path, dtype=str, keep_default_na=False)
    r = inv_after[inv_after["SKU"] == "3000001"].iloc[0]
    assert r["Est_PSA"] == "9"
    assert r["Centering_LR"] == "52/48"
    assert r["Corners_File"] == expected_c.name
    assert r["Grading_Notes"] == "Stage-2 CPU Pre-Grade"
