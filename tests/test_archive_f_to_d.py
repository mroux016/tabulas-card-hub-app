from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import time
from collections import namedtuple
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
import updater
from Core.commit_pipeline import check_active_scan_locks
from Core.undo_commit import (
    execute_undo_commit,
    list_committed_batches,
    preview_undo_commit,
    record_commit_journal_entry,
)
from tools.migrate_archive_f_to_d import SAFETY_BUFFER_BYTES, main as migrate_main, migrate_archive


def _make_img(path: Path, size: tuple[int, int] = (64, 96), color: tuple[int, int, int] = (50, 120, 200)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color=color).save(path, format="PNG")
    return path


@pytest.fixture
def isolated_archive_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    archive_dir = tmp_path / "ArchiveD"
    legacy_dir = tmp_path / "LegacyF"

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
    leg_scans = legacy_dir / "Raw_Scans"
    leg_batches = legacy_dir / "Committed_Batches"

    for d in (
        base_dir,
        data_dir,
        inv_dir,
        chk_dir,
        cache_dir,
        cache_sys,
        logs_root,
        daily_logs,
        labels_dir,
        batches_dir,
        input_dir,
        fallback_scan_dir,
        reviewed_dir,
        ref_dir,
        archive_dir,
        arc_scans,
        arc_batches,
        legacy_dir,
        leg_scans,
        leg_batches,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", str(legacy_dir))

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
    for mod in (cfg, db):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", cache_sys / "job_state_ingest_inventory.json")
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", cache_sys / "job_log_ingest_inventory.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", cache_sys / "active_job_terminal.log")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    return {
        "tmp": tmp_path,
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "legacy_dir": legacy_dir,
        "batches_dir": batches_dir,
        "input_dir": input_dir,
        "reviewed_dir": reviewed_dir,
        "inv_file": inv_file,
        "arc_scans": arc_scans,
        "arc_batches": arc_batches,
        "leg_scans": leg_scans,
        "leg_batches": leg_batches,
        "cache_sys": cache_sys,
    }


def test_default_archive_root_and_legacy_fallback_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert cfg.LEGACY_ARCHIVE_DIR_DEFAULT == Path(r"F:\Tabulas Archive")

    # Verify default resolution in an isolated child interpreter without TABULAS_ARCHIVE_DIR
    clean_env = os.environ.copy()
    clean_env.pop("TABULAS_ARCHIVE_DIR", None)
    clean_env.pop("TABULAS_LEGACY_ARCHIVE_DIR", None)
    clean_env["CARDS_BASE_DIR"] = str(tmp_path / "BaseProbe")
    clean_env["TABULAS_SET_LIBRARY_DIR"] = str(tmp_path / "SetProbe")
    repo_root = Path(__file__).resolve().parent.parent
    probe_code = (
        "import json, os, Core.config as c, updater as u; "
        "print(json.dumps({'cfg_default': c._DEFAULT_ARCHIVE, 'cfg_arc': str(c.ARCHIVE_DIR), "
        "'upd_arc': str(u._DEFAULT_ARC_ROOT), 'd_exists': os.path.exists('D:\\\\')}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(repo_root),
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    if info["d_exists"]:
        assert info["cfg_default"] == r"D:\Tabulas Archive"
        assert info["cfg_arc"] == r"D:\Tabulas Archive"
        assert info["upd_arc"] == r"D:\Tabulas Archive"

    # When TABULAS_ARCHIVE_DIR points to %TEMP% and TABULAS_LEGACY_ARCHIVE_DIR is unset,
    # get_legacy_archive_fallback_dirs() MUST return [] so tests never touch real F:\
    temp_arc = tmp_path / "TempArchive"
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(temp_arc))
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", temp_arc)
    monkeypatch.delenv("TABULAS_LEGACY_ARCHIVE_DIR", raising=False)
    assert cfg.get_live_archive_dir() == temp_arc
    assert cfg.get_legacy_archive_fallback_dirs() == []

    # When TABULAS_LEGACY_ARCHIVE_DIR is set, return it deterministically
    leg_tmp = tmp_path / "TempLegacyF"
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", str(leg_tmp))
    assert cfg.get_legacy_archive_fallback_dirs() == [leg_tmp]

    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    assert cfg.get_legacy_archive_fallback_dirs() == []


def test_fast_atomic_move_650_files_same_volume_os_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src_dir = tmp_path / "SetLib" / "Raw_650_Folder"
    src_dir.mkdir(parents=True, exist_ok=True)
    for i in range(650):
        (src_dir / f"card_{i:04d}.jpg").write_bytes(b"img")

    dst_dir = tmp_path / "ArchiveD" / "Raw_Scans" / "Raw_650_Folder"

    replace_calls: list[tuple[str, str]] = []
    orig_replace = os.replace

    def _spy_replace(s: str, d: str):
        replace_calls.append((s, d))
        return orig_replace(s, d)

    def _forbid_copytree(*_args, **_kwargs):
        raise AssertionError("shutil.copytree should NOT be called for same-volume non-colliding directory move")

    monkeypatch.setattr(os, "replace", _spy_replace)
    monkeypatch.setattr(shutil, "copytree", _forbid_copytree)

    t0 = time.perf_counter()
    ok, final_dst, err = cfg.fast_atomic_move_dir_or_file(
        src_dir,
        dst_dir,
        merge_if_exists=False,
        collision_safe_rename=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert ok is True, err
    assert err == ""
    assert final_dst == dst_dir
    assert not src_dir.exists()
    assert dst_dir.is_dir()
    assert len(list(dst_dir.iterdir())) == 650
    assert len(replace_calls) == 1
    assert elapsed_ms < 50.0, f"Expected O(1) directory rename <50ms (target <5ms), took {elapsed_ms:.2f}ms"


def test_fast_atomic_move_cross_volume_fallback_and_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. Cross-volume EXDEV fallback (verified copytree -> rmtree)
    src_x = tmp_path / "SrcCross"
    (src_x / "sub").mkdir(parents=True, exist_ok=True)
    (src_x / "a.txt").write_text("alpha", encoding="utf-8")
    (src_x / "sub" / "b.txt").write_text("beta", encoding="utf-8")
    dst_x = tmp_path / "DstCross"

    orig_replace = os.replace

    def _exdev_replace(s: str, d: str):
        if Path(s) == src_x:
            err = OSError(errno.EXDEV, "Cross-device link simulated")
            err.winerror = 17
            raise err
        return orig_replace(s, d)

    monkeypatch.setattr(os, "replace", _exdev_replace)
    ok_x, final_x, err_x = cfg.fast_atomic_move_dir_or_file(src_x, dst_x, collision_safe_rename=True)
    assert ok_x is True, err_x
    assert not src_x.exists()
    assert (final_x / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (final_x / "sub" / "b.txt").read_text(encoding="utf-8") == "beta"

    # 2. Merge when destination already exists + collision_safe_rename=True
    monkeypatch.undo()
    src_m = tmp_path / "SrcMerge"
    src_m.mkdir(parents=True, exist_ok=True)
    (src_m / "new_file.txt").write_text("new", encoding="utf-8")

    dst_m = tmp_path / "DstMerge"
    dst_m.mkdir(parents=True, exist_ok=True)
    (dst_m / "existing.txt").write_text("keep", encoding="utf-8")

    ok_m, final_m, err_m = cfg.fast_atomic_move_dir_or_file(src_m, dst_m, merge_if_exists=True)
    assert ok_m is True, err_m
    assert not src_m.exists()
    assert (final_m / "existing.txt").read_text(encoding="utf-8") == "keep"
    assert (final_m / "new_file.txt").read_text(encoding="utf-8") == "new"

    # 3. Collision-safe rename when dst exists and merge_if_exists=False
    src_c = tmp_path / "SrcCol"
    src_c.mkdir(parents=True, exist_ok=True)
    (src_c / "c.txt").write_text("col", encoding="utf-8")
    ok_c, final_c, err_c = cfg.fast_atomic_move_dir_or_file(src_c, dst_m, collision_safe_rename=True)
    assert ok_c is True, err_c
    assert final_c is not None and final_c != dst_m
    assert final_c.name.startswith("DstMerge_")
    assert (final_c / "c.txt").read_text(encoding="utf-8") == "col"


def test_check_active_scan_locks_global_queue_contract(
    isolated_archive_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    batches_dir = isolated_archive_env["batches_dir"]
    b_ready = batches_dir / "Batch_Queue_Ready"
    b_busy = batches_dir / "Batch_Queue_Busy"
    b_legacy_lock = batches_dir / "Batch_Legacy_Lock"
    for bd in (b_ready, b_busy, b_legacy_lock):
        bd.mkdir(parents=True, exist_ok=True)

    # Queue-managed .batch_processing.lock with live PID on b_ready,
    # while SQLite queue already transitioned b_ready to READY_FOR_REVIEW (so NOT in get_locked_scan_batches)
    (b_ready / ".batch_processing.lock").write_text(
        json.dumps({"pid": os.getpid(), "queue_managed": True}),
        encoding="utf-8",
    )
    # Non-queue-managed lockfile with live PID must still lock
    (b_legacy_lock / ".batch_processing.lock").write_text(
        json.dumps({"pid": os.getpid()}),
        encoding="utf-8",
    )

    fake_mod = ModuleType("Core.global_scan_queue")

    def _fake_get_locked_scan_batches(names: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        if "Batch_Queue_Busy" in names:
            out["Batch_Queue_Busy"] = "SQLite scan queue PROCESSING"
        return out

    fake_mod.get_locked_scan_batches = _fake_get_locked_scan_batches  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "Core.global_scan_queue", fake_mod)

    locks = check_active_scan_locks(
        ["Batch_Queue_Ready", "Batch_Queue_Busy", "Batch_Legacy_Lock"],
        batches_dir=batches_dir,
        state_dirs=[isolated_archive_env["cache_sys"]],
    )
    assert "Batch_Queue_Ready" not in locks
    assert "Batch_Queue_Busy" in locks
    assert "Batch_Legacy_Lock" in locks


def test_undo_commit_legacy_f_fallback_and_post_migration_remap(isolated_archive_env: dict[str, Path]):
    env = isolated_archive_env
    set_name = "2026 Topps"
    set_dir = env["reviewed_dir"] / "2026_Topps"

    # Batch 1: Pre-migration — raw & batch archives live ONLY in LegacyF
    b1_name = "Batch_PreMig_F"
    sku1 = "1000101"
    f1_name = cfg.build_card_image_filenames(set_name, "Base", "1", "Aaron Judge", sku1, ext=".png")[0]
    _make_img(set_dir / f1_name)
    (env["leg_scans"] / b1_name).mkdir(parents=True, exist_ok=True)
    _make_img(env["leg_scans"] / b1_name / "scan_001.png")
    (env["leg_batches"] / b1_name).mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"SKU": sku1, "Set": set_name, "Player": "Aaron Judge"}]).to_csv(
        env["leg_batches"] / b1_name / "Batch_Inventory_Manifest.csv",
        index=False,
        encoding="utf-8-sig",
    )

    # Batch 2: Post-migration — commit_history.json recorded F:\Tabulas Archive\... paths,
    # but folders now live under active ArchiveD (env["arc_scans"] / env["arc_batches"])
    b2_name = "Batch_PostMig_D"
    sku2 = "1000102"
    f2_name = cfg.build_card_image_filenames(set_name, "Base", "2", "Juan Soto", sku2, ext=".png")[0]
    _make_img(set_dir / f2_name)
    raw2_dir = env["arc_scans"] / "Raw_PostMig_Folder_20261201_120000"
    raw2_dir.mkdir(parents=True, exist_ok=True)
    _make_img(raw2_dir / "scan_002.png")
    batch2_dir = env["arc_batches"] / b2_name
    batch2_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"SKU": sku2, "Set": set_name, "Player": "Juan Soto"}]).to_csv(
        batch2_dir / "Batch_Inventory_Manifest.csv",
        index=False,
        encoding="utf-8-sig",
    )

    inv_rows = [
        {
            "SKU": sku1,
            "Set": set_name,
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Copy_Number": "1",
            "Source_Batch": b1_name,
            "Date_Added": "2026-12-01",
            "Front_File": f1_name,
        },
        {
            "SKU": sku2,
            "Set": set_name,
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Juan Soto",
            "Copy_Number": "1",
            "Source_Batch": b2_name,
            "Date_Added": "2026-12-02",
            "Front_File": f2_name,
        },
    ]
    pd.DataFrame(inv_rows, columns=db.EFFECTIVE_INVENTORY_COLUMNS).fillna("").to_csv(
        env["inv_file"], index=False, encoding="utf-8-sig"
    )

    j_path = env["inv_file"].parent / "commit_history.json"
    record_commit_journal_entry(
        source_batch=b2_name,
        skus=[sku2],
        sets=[set_name],
        raw_archive_path=r"F:\Tabulas Archive\Raw_Scans\Raw_PostMig_Folder_20261201_120000",
        batch_archive_path=rf"F:\Tabulas Archive\Committed_Batches\{b2_name}",
        journal_path=j_path,
    )

    # Verify list_committed_batches resolves BOTH pre-migration LegacyF and post-migration ArchiveD
    listed = list_committed_batches()
    by_sb = {b["source_batch"]: b for b in listed["batches"]}
    assert by_sb[b1_name]["raw_archive_available"] is True
    assert Path(by_sb[b1_name]["raw_archive_path"]) == env["leg_scans"] / b1_name
    assert by_sb[b1_name]["batch_archive_available"] is True

    assert by_sb[b2_name]["raw_archive_available"] is True
    assert Path(by_sb[b2_name]["raw_archive_path"]) == raw2_dir
    assert by_sb[b2_name]["batch_archive_available"] is True
    assert Path(by_sb[b2_name]["batch_archive_path"]) == batch2_dir

    # Preview & execute undo on LegacyF batch (Mode 1: restore_raw_for_reprocess)
    prev1 = preview_undo_commit(b1_name, mode="restore_raw_for_reprocess")
    assert prev1["can_restore_raw"] is True
    res1 = execute_undo_commit(b1_name, mode="restore_raw_for_reprocess")
    assert res1["success"] is True
    assert (env["input_dir"] / b1_name / "scan_001.png").is_file()
    assert not (env["leg_scans"] / b1_name).exists()

    # Preview & execute undo on post-migration remapped batch (Mode 2: restore_to_review_batch)
    prev2 = preview_undo_commit(b2_name, mode="restore_to_review_batch")
    assert prev2["batch_archive_available"] is True
    res2 = execute_undo_commit(b2_name, mode="restore_to_review_batch")
    assert res2["success"] is True
    assert (env["batches_dir"] / b2_name / f2_name).is_file()
    assert not batch2_dir.exists()


def test_updater_rollback_checks_d_and_legacy_f_snapshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    base_dir = tmp_path / "BaseUpd"
    app_dir = base_dir / "App"
    updates_dir = base_dir / "Updates"
    snaps_dir = updates_dir / ".snapshots"
    arc_d = tmp_path / "ArchiveD"
    leg_f = tmp_path / "LegacyF"

    for d in (app_dir / "Core", updates_dir, snaps_dir, arc_d / "Updates" / "Snapshots", leg_f / "Updates" / "Snapshots"):
        d.mkdir(parents=True, exist_ok=True)

    target_mod = app_dir / "Core" / "dummy_mod.py"
    target_mod.write_text('__version__ = "0.9.9"\n', encoding="utf-8")

    # Archived snapshot v0.9.1 ONLY in LegacyF
    snap_f = leg_f / "Updates" / "Snapshots" / "v0.9.1"
    (snap_f / "Core").mkdir(parents=True, exist_ok=True)
    (snap_f / "Core" / "dummy_mod.py").write_text('__version__ = "0.9.1"\n', encoding="utf-8")
    (snap_f / "snapshot_meta.json").write_text(json.dumps({"files": ["Core/dummy_mod.py"]}), encoding="utf-8")

    # Archived snapshot v0.9.2 ONLY in ArchiveD
    snap_d = arc_d / "Updates" / "Snapshots" / "v0.9.2"
    (snap_d / "Core").mkdir(parents=True, exist_ok=True)
    (snap_d / "Core" / "dummy_mod.py").write_text('__version__ = "0.9.2"\n', encoding="utf-8")
    (snap_d / "snapshot_meta.json").write_text(json.dumps({"files": ["Core/dummy_mod.py"]}), encoding="utf-8")

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_d))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", str(leg_f))

    monkeypatch.setattr(cfg, "ARCHIVE_DIR", arc_d)
    monkeypatch.setattr(updater, "BASE_DIR", base_dir)
    monkeypatch.setattr(updater, "APP_DIR", app_dir)
    monkeypatch.setattr(updater, "UPDATES_DIR", updates_dir)
    monkeypatch.setattr(updater, "SNAPSHOTS_DIR", snaps_dir)
    monkeypatch.setattr(updater, "REGISTRY_FILE", updates_dir / "version_registry.json")
    monkeypatch.setattr(updater, "VERIFIED_BACKUPS_DIR", app_dir / "Core" / ".verified_backups")
    monkeypatch.setattr(updater, "_DEFAULT_ARC_ROOT", arc_d)
    monkeypatch.setattr(updater, "ARCHIVE_UPDATES_PACKAGES_DIR", arc_d / "Updates" / "Packages")
    monkeypatch.setattr(updater, "ARCHIVE_UPDATES_SNAPSHOTS_DIR", arc_d / "Updates" / "Snapshots")
    monkeypatch.setattr(updater, "TRACKED_APP_FILES", ["Core/dummy_mod.py"])

    avail = updater.list_available_rollback_versions(include_archived=True)
    vers = {item["version"] for item in avail}
    assert "0.9.1" in vers
    assert "0.9.2" in vers
    assert updater.count_archived_rollback_snapshots() >= 2

    res_rb = updater.rollback_to_version("0.9.1")
    assert res_rb["success"] is True
    assert '__version__ = "0.9.1"' in target_mod.read_text(encoding="utf-8")


def test_migrate_archive_f_to_d_dry_run_space_guard_and_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    src_f = tmp_path / "FakeF"
    dst_d = tmp_path / "FakeD"

    (src_f / "Raw_Scans" / "Run_A").mkdir(parents=True, exist_ok=True)
    (src_f / "Raw_Scans" / "Run_A" / "card1.jpg").write_bytes(b"A" * 1024)
    (src_f / "Committed_Batches" / "Batch_A").mkdir(parents=True, exist_ok=True)
    (src_f / "Committed_Batches" / "Batch_A" / "manifest.csv").write_text("SKU\n100\n", encoding="utf-8")
    (src_f / "_Raw_Originals" / "SetX").mkdir(parents=True, exist_ok=True)
    (src_f / "_Raw_Originals" / "SetX" / "orig.png").write_bytes(b"B" * 512)
    (src_f / "Logs").mkdir(parents=True, exist_ok=True)
    (src_f / "Logs" / "app.log").write_text("log", encoding="utf-8")
    (src_f / "Updates" / "Snapshots" / "v1.0").mkdir(parents=True, exist_ok=True)
    (src_f / "Updates" / "Snapshots" / "v1.0" / "snap.txt").write_text("snap", encoding="utf-8")
    (src_f / "Checklists_Snapshots").mkdir(parents=True, exist_ok=True)
    (src_f / "Checklists_Snapshots" / "chk.csv").write_text("Set\n", encoding="utf-8")

    # Pre-seed an existing folder in dst_d to verify merge_if_exists=True
    (dst_d / "Raw_Scans" / "Run_B").mkdir(parents=True, exist_ok=True)
    (dst_d / "Raw_Scans" / "Run_B" / "existing.jpg").write_bytes(b"E" * 128)

    # 1. Default CLI (dry-run) leaves source intact
    rc_dry = migrate_main(["--src", str(src_f), "--dst", str(dst_d), "--verbose"])
    assert rc_dry == 0
    assert (src_f / "Raw_Scans" / "Run_A" / "card1.jpg").is_file()
    assert not (dst_d / "Raw_Scans" / "Run_A").exists()

    # 2. Insufficient disk space (+512MB safety buffer) refuses --apply
    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: DiskUsage(10**10, 10**10 - 100, 100))
    res_low = migrate_archive(src=src_f, dst=dst_d, apply=True, verbose=True)
    assert res_low["ok"] is False
    assert "insufficient" in res_low["error"].lower()
    assert (src_f / "Raw_Scans" / "Run_A" / "card1.jpg").is_file()

    # 3. Sufficient disk space executes --apply cleanly
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: DiskUsage(10**11, 10**9, SAFETY_BUFFER_BYTES + 1024 * 1024 * 100),
    )
    rc_apply = migrate_main(["--apply", "--src", str(src_f), "--dst", str(dst_d), "--verbose"])
    assert rc_apply == 0
    assert (dst_d / "Raw_Scans" / "Run_A" / "card1.jpg").is_file()
    assert (dst_d / "Raw_Scans" / "Run_B" / "existing.jpg").is_file()
    assert (dst_d / "Committed_Batches" / "Batch_A" / "manifest.csv").is_file()
    assert (dst_d / "_Raw_Originals" / "SetX" / "orig.png").is_file()
    assert (dst_d / "Logs" / "app.log").is_file()
    assert (dst_d / "Updates" / "Snapshots" / "v1.0" / "snap.txt").is_file()
    assert (dst_d / "Checklists_Snapshots" / "chk.csv").is_file()
    assert not (src_f / "Raw_Scans" / "Run_A").exists()
