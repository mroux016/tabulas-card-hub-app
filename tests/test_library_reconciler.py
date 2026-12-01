from __future__ import annotations

import csv
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from Core.config import (
    CHECKLIST_COLUMNS,
    build_card_image_filenames,
    build_template_image_filename,
)
from Core.library_reconciler import reconcile_downloads_with_checklist
from Core.maintenance_scheduler import (
    clear_background_task_registry,
    evaluate_and_run_due_tasks,
    finish_background_task,
    get_active_background_tasks,
    load_maintenance_schedule,
    register_background_task,
    run_maintenance_task,
    update_background_task,
    update_maintenance_schedule,
)

# Minimal valid image byte headers (fast, zero external deps)
VALID_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
VALID_PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"


def _write_checklist_csv(path: Path, rows: list[dict[str, str]], fieldnames: list[str] | None = None) -> None:
    cols = fieldnames or list(CHECKLIST_COLUMNS)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, lineterminator="\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in cols})


def _read_checklist_csv(path: Path) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _make_row(
    set_name: str,
    subset: str,
    card_num: str,
    player: str,
    cid: str,
    front_dl: str = "No",
    back_dl: str = "No",
) -> dict[str, str]:
    return {
        "Set": set_name,
        "Subset": subset,
        "Card Number": card_num,
        "Player": player,
        "Team": "Yankees",
        "Print Run": "",
        "Attributes": "",
        "TCDB_CID": cid,
        "Front_Downloaded": front_dl,
        "Back_Downloaded": back_dl,
        "TCDB_Image_Status": "Front+Back",
    }


def test_direction1_missing_zero_byte_corrupt_and_atomic_fix(tmp_path: Path):
    chk = tmp_path / "Data" / "Master_Checklist.csv"
    ref_dir = tmp_path / "SetLibrary" / "Reference_Library"
    set_name = "2025 Topps Baseball"
    set_dir = ref_dir / "2025_Topps_Baseball"
    set_dir.mkdir(parents=True)

    rows = [
        # Card 1: Both Front & Back marked Yes; Front is valid JPG, Back is missing on disk
        _make_row(set_name, "Base", "1", "Aaron Judge", "100001", front_dl="Yes", back_dl="Yes"),
        # Card 2: Front marked Yes, file is 0 bytes; Back marked Yes, file is corrupt HTML
        _make_row(set_name, "Base", "2", "Juan Soto", "100002", front_dl="Yes", back_dl="Yes"),
        # Card 3: Front marked Yes, ONLY corner sheet *_C.jpg exists -> still missing!
        _make_row(set_name, "Base", "3", "Shohei Ohtani", "100003", front_dl="Yes", back_dl="No"),
    ]
    _write_checklist_csv(chk, rows)
    original_bytes = chk.read_bytes()

    # Write valid front for card 1
    f1 = set_dir / build_template_image_filename(set_name, "Base", "1", "Aaron Judge", "100001", "F")
    f1.write_bytes(VALID_JPEG_BYTES)

    # Write 0-byte front and corrupt back for card 2
    f2 = set_dir / build_template_image_filename(set_name, "Base", "2", "Juan Soto", "100002", "F")
    f2.write_bytes(b"")
    b2 = set_dir / build_template_image_filename(set_name, "Base", "2", "Juan Soto", "100002", "B")
    b2.write_bytes(b"<html><body>403 Forbidden</body></html>")

    # Write corner sheet *_C.jpg and *_C.png for card 3 (must be ignored!)
    c3_jpg = set_dir / f2.name.replace("100002", "100003").replace("Juan_Soto", "Shohei_Ohtani").replace("_F.jpg", "_C.jpg")
    c3_jpg.write_bytes(VALID_JPEG_BYTES)
    c3_png = set_dir / c3_jpg.name.replace("_C.jpg", "_C.png")
    c3_png.write_bytes(VALID_PNG_BYTES)

    logged: list[str] = []
    dry = reconcile_downloads_with_checklist(
        chk,
        ref_dir,
        apply_fixes=False,
        log_cb=logged.append,
    )
    assert dry["dry_run"] is True
    assert dry["applied"] is False
    assert dry["checked_rows"] == 3
    assert dry["missing_on_disk_count"] == 4  # Card 1 B, Card 2 F (0-byte), Card 2 B (corrupt), Card 3 F (only _C)
    assert dry["corrupt_on_disk_count"] == 2
    assert dry["skipped_corner_sheets_count"] == 2
    assert dry["unaccounted_on_disk_count"] == 0
    assert dry["fixed_count"] == 0
    assert dry["cleared_stale_flags_count"] == 0
    assert len(dry["sample_missing"]) == 4
    assert len(logged) >= 3
    # Dry-run MUST leave CSV untouched
    assert chk.read_bytes() == original_bytes

    reasons_by_cid_side = {(m["tcdb_cid"], m["side"]): m["reason"] for m in dry["sample_missing"]}
    assert reasons_by_cid_side[("100001", "B")] == "missing_on_disk"
    assert reasons_by_cid_side[("100002", "F")] == "empty_file"
    assert reasons_by_cid_side[("100002", "B")] == "corrupt_image_header"
    assert reasons_by_cid_side[("100003", "F")] == "missing_on_disk"

    # Now apply fixes atomically
    applied = reconcile_downloads_with_checklist(chk, ref_dir, apply_fixes=True)
    assert applied["dry_run"] is False
    assert applied["applied"] is True
    assert applied["fixed_count"] == 4
    assert applied["cleared_stale_flags_count"] == 4
    assert applied["synced_missing_flags_count"] == 0

    updated_rows = _read_checklist_csv(chk)
    by_cid = {r["TCDB_CID"]: r for r in updated_rows}
    assert by_cid["100001"]["Front_Downloaded"] == "Yes"
    assert by_cid["100001"]["Back_Downloaded"] == "No"
    assert by_cid["100002"]["Front_Downloaded"] == "No"
    assert by_cid["100002"]["Back_Downloaded"] == "No"
    assert by_cid["100003"]["Front_Downloaded"] == "No"
    assert by_cid["100003"]["Back_Downloaded"] == "No"

    # Second run is clean (no remaining stale flags)
    recheck = reconcile_downloads_with_checklist(chk, ref_dir, apply_fixes=True)
    assert recheck["missing_on_disk_count"] == 0
    assert recheck["fixed_count"] == 0


def test_direction2_extensions_unmarked_orphans_set_filter_and_reviewed_dir(tmp_path: Path):
    chk = tmp_path / "Data" / "Master_Checklist.csv"
    ref_dir = tmp_path / "SetLibrary" / "Reference_Library"
    reviewed_dir = tmp_path / "SetLibrary" / "_My_Collection"

    set_a = "2025 Topps Baseball"
    set_b = "2024 Bowman Baseball"

    rows = [
        _make_row(set_a, "Base", "10", "Mookie Betts", "200010", front_dl="No", back_dl="No"),
        _make_row(set_a, "Base", "11", "Freddie Freeman", "200011", front_dl="No", back_dl="No"),
        _make_row(set_b, "Base", "50", "Paul Skenes", "300050", front_dl="No", back_dl="No"),
    ]
    _write_checklist_csv(chk, rows)

    dir_a = ref_dir / "2025_Topps_Baseball"
    dir_b = ref_dir / "2024_Bowman_Baseball"
    rev_a = reviewed_dir / "2025_Topps_Baseball"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    rev_a.mkdir(parents=True)

    # Set A Card 10: Front as .PNG, Back as .jpeg (both valid, both unmarked in CSV)
    f10_name = build_template_image_filename(set_a, "Base", "10", "Mookie Betts", "200010", "F").replace(".jpg", ".PNG")
    b10_name = build_template_image_filename(set_a, "Base", "10", "Mookie Betts", "200010", "B").replace(".jpg", ".jpeg")
    (dir_a / f10_name).write_bytes(VALID_PNG_BYTES)
    (dir_a / b10_name).write_bytes(VALID_JPEG_BYTES)

    # Corner sheet *_C.jpeg in Set A (must be skipped!)
    c10_name = b10_name.replace("_B.jpeg", "_C.jpeg")
    (dir_a / c10_name).write_bytes(VALID_JPEG_BYTES)

    # Set A Card 11: Present ONLY in reviewed_dir (_My_Collection) with SKU filename + _C.png corner sheet
    rf11, rb11, rc11 = build_card_image_filenames(set_a, "Base", "11", "Freddie Freeman", "1000042", ext=".jpg")
    (rev_a / rf11).write_bytes(VALID_JPEG_BYTES)
    (rev_a / rc11.replace(".jpg", ".png")).write_bytes(VALID_PNG_BYTES)

    # Orphaned/unaccounted files in Set A:
    # 1. Valid unified filename with unknown CID & card number
    orphan_unified = dir_a / build_template_image_filename(set_a, "Base", "999", "Ghost Player", "999999", "F")
    orphan_unified.write_bytes(VALID_JPEG_BYTES)
    # 2. Stray non-unified PNG in Set A folder
    orphan_stray = dir_a / "stray_scan_unmatched.png"
    orphan_stray.write_bytes(VALID_PNG_BYTES)

    # Set B Card 50: Valid JPG on disk (unmarked in CSV) + Set B orphan
    f50 = dir_b / build_template_image_filename(set_b, "Base", "50", "Paul Skenes", "300050", "F")
    f50.write_bytes(VALID_JPEG_BYTES)
    (dir_b / "bowman_orphan.jpg").write_bytes(VALID_JPEG_BYTES)

    # 1) Test set_filter scoped strictly to Set A (with reviewed_dir)
    scoped_dry = reconcile_downloads_with_checklist(
        chk,
        ref_dir,
        reviewed_dir=reviewed_dir,
        set_filter=set_a,
        apply_fixes=False,
    )
    assert scoped_dry["set_filter"] == set_a
    assert scoped_dry["checked_rows"] == 2
    assert scoped_dry["unmarked_on_checklist_count"] == 3  # Card 10 F+B from ref_dir, Card 11 F from reviewed_dir
    assert scoped_dry["unaccounted_on_disk_count"] == 2  # orphan_unified + orphan_stray (Set B ignored!)
    assert scoped_dry["skipped_corner_sheets_count"] == 2  # c10_name + rc11
    assert scoped_dry["missing_on_disk_count"] == 0

    unmarked_sources = {(u["tcdb_cid"], u["side"]): u["source"] for u in scoped_dry["sample_unmarked"]}
    assert unmarked_sources[("200010", "F")] == "reference_library"
    assert unmarked_sources[("200010", "B")] == "reference_library"
    assert unmarked_sources[("200011", "F")] == "reviewed_collection"

    # Apply fixes ONLY for Set A -> Set B row must stay untouched ("No")
    scoped_apply = reconcile_downloads_with_checklist(
        chk,
        ref_dir,
        reviewed_dir=reviewed_dir,
        set_filter=set_a,
        apply_fixes=True,
    )
    assert scoped_apply["synced_missing_flags_count"] == 3
    assert scoped_apply["fixed_count"] == 3
    # Orphaned files on disk are NEVER deleted
    assert orphan_unified.exists()
    assert orphan_stray.exists()

    after_a = {r["TCDB_CID"]: r for r in _read_checklist_csv(chk)}
    assert after_a["200010"]["Front_Downloaded"] == "Yes"
    assert after_a["200010"]["Back_Downloaded"] == "Yes"
    assert after_a["200011"]["Front_Downloaded"] == "Yes"
    assert after_a["200011"]["Back_Downloaded"] == "No"
    assert after_a["300050"]["Front_Downloaded"] == "No"  # Set B untouched!

    # 2) Unfiltered apply catches Set B unmarked flag and all 3 orphans across both sets
    full_apply = reconcile_downloads_with_checklist(
        chk,
        ref_dir,
        reviewed_dir=reviewed_dir,
        set_filter=None,
        apply_fixes=True,
    )
    assert full_apply["checked_rows"] == 3
    assert full_apply["unmarked_on_checklist_count"] == 1
    assert full_apply["synced_missing_flags_count"] == 1
    assert full_apply["unaccounted_on_disk_count"] == 3

    after_all = {r["TCDB_CID"]: r for r in _read_checklist_csv(chk)}
    assert after_all["300050"]["Front_Downloaded"] == "Yes"


def test_reconciler_verbose_structured_logging_progress_and_stop(tmp_path: Path):
    chk = tmp_path / "Data" / "Master_Checklist.csv"
    ref_dir = tmp_path / "SetLibrary" / "Reference_Library"
    set_a = "2025 Topps Baseball"
    set_b = "2024 Bowman Baseball"

    rows = [
        _make_row(set_a, "Base", "1", "Aaron Judge", "500001", front_dl="Yes", back_dl="No"),
        _make_row(set_b, "Base", "2", "Paul Skenes", "500002", front_dl="No", back_dl="No"),
    ]
    _write_checklist_csv(chk, rows)
    (ref_dir / "2024_Bowman_Baseball").mkdir(parents=True)
    f2 = ref_dir / "2024_Bowman_Baseball" / build_template_image_filename(set_b, "Base", "2", "Paul Skenes", "500002", "F")
    f2.write_bytes(VALID_JPEG_BYTES)

    logs: list[str] = []
    progress_events: list[dict] = []
    res = reconcile_downloads_with_checklist(
        chk,
        ref_dir,
        apply_fixes=False,
        log_cb=logs.append,
        progress_cb=progress_events.append,
    )
    assert res["ok"] is True
    assert res["stopped"] is False
    assert isinstance(res.get("elapsed_seconds"), float)
    assert any("[Reconcile] Starting two-way download <-> checklist reconciliation [DRY-RUN]" in ln for ln in logs)
    assert any("[Reconcile] Scanning set 1/2: 2025 Topps Baseball" in ln for ln in logs)
    assert any("[Reconcile] Scanning set 2/2: 2024 Bowman Baseball" in ln for ln in logs)
    assert any("[Reconcile] Checklist->Disk: 1 missing/corrupt | Disk->Checklist: 1 unmarked, 0 orphaned" in ln for ln in logs)
    assert any("[Reconcile] Completed [DRY-RUN] in " in ln for ln in logs)
    assert any(ev.get("phase") == "reconciling_rows" for ev in progress_events)
    assert progress_events[-1]["percent"] == 100

    # Verify cooperative stop aborts cleanly without writing CSV even when apply_fixes=True
    original_bytes = chk.read_bytes()
    stopped_res = reconcile_downloads_with_checklist(
        chk,
        ref_dir,
        apply_fixes=True,
        should_stop_cb=lambda: True,
    )
    assert stopped_res["stopped"] is True
    assert stopped_res["csv_written"] is False
    assert chk.read_bytes() == original_bytes


def test_background_task_registry_and_maintenance_visibility(tmp_path: Path):
    clear_background_task_registry()
    sched_path = tmp_path / "Data" / "maintenance_schedule.json"
    load_maintenance_schedule(sched_path)

    # 1. Direct registry lifecycle
    rid = register_background_task(
        task_id="custom_reconcile",
        job_type="library_reconcile",
        title="Library Reconciliation",
        icon="🔍",
        trigger="background",
        detail="Scanning files",
    )
    update_background_task(rid, current=5, total=10, log_line="Scanned 5/10 sets")
    active = get_active_background_tasks()
    assert len(active) == 1
    task_snap = active[0]
    assert task_snap["run_id"] == rid
    assert task_snap["task_id"] == "custom_reconcile"
    assert task_snap["job_type"] == "library_reconcile"
    assert task_snap["title"] == "Library Reconciliation"
    assert task_snap["process_name"] == "Library Reconciliation"
    assert task_snap["job_icon"] == "🔍"
    assert task_snap["status"] == "RUNNING"
    assert task_snap["is_background"] is True
    assert task_snap["trigger"] == "background"
    assert task_snap["current"] == 5
    assert task_snap["total"] == 10
    assert task_snap["percent"] == 50
    assert any("Scanned 5/10 sets" in line for line in task_snap["logs"])

    finish_background_task(rid, status="COMPLETED", detail="All clean")
    assert get_active_background_tasks(include_recent_seconds=0.0) == []
    recent = get_active_background_tasks(include_recent_seconds=30.0)
    assert len(recent) == 1
    assert recent[0]["status"] == "COMPLETED"
    assert recent[0]["percent"] == 100
    assert recent[0]["detail"] == "All clean"

    # 2. Live running maintenance task visibility via run_maintenance_task
    clear_background_task_registry()
    started_evt = threading.Event()
    release_evt = threading.Event()

    def _blocking_runner(tid: str):
        started_evt.set()
        release_evt.wait(timeout=5.0)
        return True, f"Completed {tid}"

    result_box: dict = {}

    def _worker():
        result_box["res"] = run_maintenance_task(
            "housekeeping_hygiene",
            schedule_path=sched_path,
            manual=True,
            respect_idle_guard=True,
            busy_checker=lambda: (False, ""),
            task_runner=_blocking_runner,
            now=datetime(2026, 11, 30, 12, 0, 0),
        )

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    assert started_evt.wait(timeout=3.0)

    running_now = get_active_background_tasks()
    assert len(running_now) == 1
    assert running_now[0]["task_id"] == "housekeeping_hygiene"
    assert running_now[0]["is_background"] is True
    assert running_now[0]["status"] == "RUNNING"
    assert running_now[0]["trigger"] == "manual"
    assert len(running_now[0]["logs"]) >= 1

    release_evt.set()
    th.join(timeout=3.0)
    assert result_box["res"]["success"] is True
    assert get_active_background_tasks() == []

    recent_after = get_active_background_tasks(include_recent_seconds=30.0)
    assert len(recent_after) == 1
    assert recent_after[0]["status"] == "COMPLETED"
    assert recent_after[0]["task_id"] == "housekeeping_hygiene"

    # 3. Error transition cleanly marks FAILED
    clear_background_task_registry()

    def _failing_runner(_tid: str):
        raise RuntimeError("Simulated disk read error")

    err_res = run_maintenance_task(
        "neural_index_sync",
        schedule_path=sched_path,
        manual=False,
        respect_idle_guard=False,
        task_runner=_failing_runner,
        now=datetime(2026, 11, 30, 12, 5, 0),
    )
    assert err_res["success"] is False
    assert get_active_background_tasks() == []
    failed_recent = get_active_background_tasks(include_recent_seconds=30.0)
    assert len(failed_recent) == 1
    assert failed_recent[0]["status"] == "FAILED"
    assert failed_recent[0]["trigger"] == "scheduled"
    assert "Simulated disk read error" in failed_recent[0]["error_msg"]

    # 4. Deferred scheduled run via evaluate_and_run_due_tasks registers DEFERRED cleanly
    clear_background_task_registry()
    update_maintenance_schedule(
        {
            "learned_set_priors_refresh": {
                "enabled": True,
                "cron_or_interval": "daily",
                "time_of_day": "02:00",
            }
        },
        schedule_path=sched_path,
    )
    deferred_res = evaluate_and_run_due_tasks(
        schedule_path=sched_path,
        now=datetime(2026, 11, 30, 10, 0, 0),
        busy_checker=lambda: (True, "slot_1: Active Scan"),
        task_runner=lambda tid: (True, f"OK {tid}"),
    )
    assert len(deferred_res) == 1
    assert deferred_res[0]["deferred"] is True
    assert get_active_background_tasks() == []
    def_recent = get_active_background_tasks(include_recent_seconds=30.0)
    assert len(def_recent) == 1
    assert def_recent[0]["status"] == "DEFERRED"
    assert def_recent[0]["is_background"] is True
    clear_background_task_registry()
