from __future__ import annotations

import csv
import json
import sqlite3
import sys
from pathlib import Path

from PIL import Image
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import Core.config as cfg
import Core.global_scan_queue as gsq
import Core.review_api_helpers as rah
import Core.scope_staging as ss
import launch_tabulas_hub as hub
import cli


def _make_dummy_png(path: Path, color: tuple[int, int, int] = (200, 30, 30)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 170), color=color).save(path, format="PNG")


def _make_dummy_jpg(path: Path, color: tuple[int, int, int] = (200, 30, 30)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 170), color=color).save(path, format="JPEG")


def test_redetect_parallels_completes_with_progress_and_zero_batches_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_dir = tmp_path / "hub"
    batches_dir = base_dir / "Batches"
    tmpl_dir = base_dir / "Reference_Library"
    rev_dir = base_dir / "Reviewed"
    chk_path = base_dir / "Master_Checklist.csv"
    b_name = "Toploaders_-_12052026_-_100000"
    b_dir = batches_dir / b_name
    b_dir.mkdir(parents=True, exist_ok=True)

    # Minimal checklist CSV with Base and Gold parallels
    with open(chk_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["Set", "Year", "Sport", "Subset", "Card Number", "Player", "Print Run", "Attributes", "TCDB_ID"],
        )
        w.writeheader()
        w.writerow({
            "Set": "2026 Topps Baseball",
            "Year": "2026",
            "Sport": "Baseball",
            "Subset": "Base",
            "Card Number": "10",
            "Player": "Test Player",
            "Print Run": "",
            "Attributes": "",
            "TCDB_ID": "1001",
        })
        w.writerow({
            "Set": "2026 Topps Baseball",
            "Year": "2026",
            "Sport": "Baseball",
            "Subset": "Gold",
            "Card Number": "10",
            "Player": "Test Player",
            "Print Run": "2026",
            "Attributes": "",
            "TCDB_ID": "1002",
        })

    # Reference images in target Set folder
    set_ref_dir = tmpl_dir / "2026_Topps_Baseball"
    _make_dummy_jpg(set_ref_dir / "[2026_Topps_Baseball]_[Base]_[#10]_[Test_Player]_[TCDB1001]_F.jpg", (235, 235, 235))
    _make_dummy_jpg(set_ref_dir / "[2026_Topps_Baseball]_[Base]_[#10]_[Test_Player]_[TCDB1001]_B.jpg", (220, 220, 220))
    _make_dummy_jpg(set_ref_dir / "[2026_Topps_Baseball]_[Gold]_[#10]_[Test_Player]_[TCDB1002]_F.jpg", (215, 175, 55))
    _make_dummy_jpg(set_ref_dir / "[2026_Topps_Baseball]_[Gold]_[#10]_[Test_Player]_[TCDB1002]_B.jpg", (215, 175, 55))

    # Batch scan images & manifest
    _make_dummy_png(b_dir / "101001_F.png", (215, 175, 55))
    _make_dummy_png(b_dir / "101001_B.png", (215, 175, 55))

    cols = list(cfg.BATCH_MANIFEST_COLUMNS)
    row = {c: "" for c in cols}
    row.update({
        "SKU": "101001",
        "Set": "2026 Topps Baseball",
        "Subset_Parallel": "Base",
        "Card_Number": "10",
        "Player": "Test Player",
        "Front_File": "101001_F.png",
        "Back_File": "101001_B.png",
        "Needs_Review": "True",
        "Template_Similarity": "0.650",
    })
    with open(b_dir / "Batch_Inventory_Manifest.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerow(row)

    monkeypatch.setattr(hub, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)

    logs: list[str] = []
    progress_calls: list[tuple[int, int, str]] = []

    def _on_prog(c_i: int, t_i: int, rec: dict) -> None:
        progress_calls.append((c_i, t_i, str(rec.get("SKU") or "")))
        # Read-only /api/batches discovery must remain non-blocking during redetect
        discovered = hub._discover_uncommitted_batches()
        assert len(discovered) == 1
        assert discovered[0]["batchName"] == b_name

    st_code, res = rah.redetect_batch_parallels(
        batches_dir=batches_dir,
        b_name=b_name,
        checklist_path=chk_path,
        templates_dir=tmpl_dir,
        reviewed_dir=rev_dir,
        enqueue_stage2=False,
        progress_callback=_on_prog,
        log_cb=logs.append,
    )

    assert st_code == 200
    assert res["ok"] is True
    assert res["checked"] == 1
    assert progress_calls == [(1, 1, "101001")]
    assert any("Initializing Re-Detect Parallels" in line for line in logs), f"logs={logs}"
    assert any("Re-Detect Parallels finished" in line for line in logs), f"logs={logs}"


def test_redropped_incoming_folder_clears_stale_sqlite_row_and_appears_in_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inc_root = tmp_path / "Incoming_Scans"
    batches_dir = tmp_path / "Batches"
    db_path = tmp_path / "global_scan_queue.sqlite3"
    assign_path = tmp_path / "scope_assignments.json"

    b_name = "Toploaders - 12022026 - 201103"
    folder = inc_root / b_name
    _make_dummy_png(folder / "TL_2704_F.png")
    _make_dummy_png(folder / "TL_2704_B.png")

    # Seed historical READY_FOR_REVIEW row in SQLite (simulating previous run)
    gsq.init_queue_db(db_path=db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO scan_batches (batch_name, folder_path, out_dir, batting_order, status, total_cards)
        VALUES (?, ?, ?, 1, 'READY_FOR_REVIEW', 1)
        """,
        (b_name, str(folder), str(batches_dir / "Toploaders_-_12022026_-_201103")),
    )
    conn.execute(
        """
        INSERT INTO scan_card_items (batch_name, batting_order, scan_index, preassigned_sku, source_key, unit_json, status)
        VALUES (?, 1, 0, '1018032', 'tl_2704', '{}', 'done')
        """,
        (b_name,),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(ss, "_get_live_scan_roots", lambda scan_roots=None: [inc_root])
    monkeypatch.setattr(ss, "_get_live_batches_dir", lambda: batches_dir)
    monkeypatch.setattr(ss, "get_assignments_path", lambda: assign_path)
    monkeypatch.setattr(gsq, "resolve_queue_db_path", lambda p=None: db_path)
    ss.clear_scope_staging_caches()

    inc_items = ss.discover_incoming_scans_cached(force_refresh=True, scan_roots=[inc_root])
    assert len(inc_items) == 1
    assert inc_items[0]["batchName"] == b_name
    assert inc_items[0]["cardCount"] == 1

    st_payload = ss.get_scan_staging_state(force_refresh=True)
    unassigned_names = [b["batchName"] for b in st_payload["unassigned_batches"]]
    assert b_name in unassigned_names, f"st_payload={st_payload}"

    # Stale SQLite row should have been cleared so the folder can be staged & run cleanly
    conn = sqlite3.connect(db_path)
    cnt = conn.execute("SELECT COUNT(*) FROM scan_batches WHERE batch_name = ?", (b_name,)).fetchone()[0]
    conn.close()
    assert cnt == 0


def test_flush_writes_manifest_and_batches_discovery_isolates_corrupt_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    batches_dir = tmp_path / "Batches"
    db_path = tmp_path / "global_scan_queue.sqlite3"
    b_name = "Fresh Batch 01"
    out_dir = batches_dir / "Fresh_Batch_01"
    out_dir.mkdir(parents=True, exist_ok=True)

    gsq.init_queue_db(db_path=db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO scan_batches (batch_name, folder_path, out_dir, batting_order, status, total_cards)
        VALUES (?, ?, ?, 1, 'running', 1)
        """,
        (b_name, str(tmp_path / b_name), str(out_dir)),
    )
    man_row = json.dumps({
        "SKU": "102001",
        "Set": "2026 Topps Baseball",
        "Subset_Parallel": "Base",
        "Card_Number": "1",
        "Player": "Jane Doe",
        "Needs_Review": "True",
    })
    conn.execute(
        """
        INSERT INTO scan_card_items (batch_name, batting_order, scan_index, preassigned_sku, source_key, unit_json, status, manifest_row_json)
        VALUES (?, 1, 0, '102001', 'card_1', '{}', 'done', ?)
        """,
        (b_name, man_row),
    )
    conn.commit()
    conn.close()

    flush_res = gsq.flush_batch_outputs_from_queue(b_name, db_path=db_path, finalize_if_complete=True)
    assert flush_res["ok"] is True
    assert (out_dir / "Batch_Inventory_Manifest.csv").is_file()

    # Add a corrupt/unreadable batch folder alongside the valid one
    bad_dir = batches_dir / "Corrupt_Batch"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "Batch_Inventory_Manifest.csv").mkdir()  # Directory where CSV file expected -> PermissionError/IsADirectoryError

    monkeypatch.setattr(hub, "BATCHES_DIR", batches_dir)
    discovered = hub._discover_uncommitted_batches()
    discovered_names = [d["batchName"] for d in discovered]
    assert "Fresh_Batch_01" in discovered_names
    fresh = next(d for d in discovered if d["batchName"] == "Fresh_Batch_01")
    assert fresh["cardCount"] == 1
