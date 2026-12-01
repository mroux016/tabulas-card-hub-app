"""
Isolated offline unit tests for Core/orphan_matcher.py and Core/batch_processor.py
manual orphan pairing & single-sided front-only scan support.

All tests run strictly against pytest `tmp_path` with synthetic PIL images and
zero access to live user directories or network resources.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

_WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))


def _make_img(
    path: Path,
    *,
    size: tuple[int, int] = (160, 120),
    color: tuple[int, int, int] = (60, 110, 180),
    fmt: str = "PNG",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    im.save(path, format=fmt)
    return path


def _snapshot_dir(directory: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(directory.iterdir()):
        if p.is_file():
            snap[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


# ==============================================================================
# 1. READ-ONLY DISCOVERY, METADATA, DEDUPLICATION & SIDE HINTS
# ==============================================================================
def test_list_batch_orphans_live_and_report_metadata_and_dedup(tmp_path):
    from Core.orphan_matcher import list_batch_orphans

    input_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = input_root / "Mix_Orphan_Batch"
    out_batch_dir = batches_root / "Mix_Orphan_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    out_batch_dir.mkdir(parents=True, exist_ok=True)

    # Already-paired sequential PNG pair (should count toward paired_count, NOT orphans)
    _make_img(batch_dir / "PS_0001.png", size=(200, 140), color=(10, 20, 30))
    _make_img(batch_dir / "PS_0002.png", size=(200, 140), color=(30, 20, 10))

    # Orphans of different types & side hints
    _make_img(batch_dir / "TL_0003.png", size=(320, 240), color=(100, 40, 40))       # odd -> front, toploader
    _make_img(batch_dir / "SR_0004.png", size=(300, 220), color=(40, 100, 40))       # even -> back, semi_rigid
    _make_img(batch_dir / "CustomCard_F.jpg", size=(260, 190), color=(40, 40, 100), fmt="JPEG")  # explicit front
    _make_img(batch_dir / "mystery_scan.png", size=(180, 150), color=(90, 90, 90))   # unknown side

    # Report in matching output batch dir containing:
    #  - duplicate of TL_0003.png (must deduplicate)
    #  - custom reason for mystery_scan.png (should enrich generic live reason)
    #  - stale entry for already-paired PS_0001.png (must NOT appear as orphan)
    #  - ghost entry for deleted file ghost_0009.png (must NOT appear as orphan)
    report_path = out_batch_dir / "batch_ingest_report.json"
    report_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "batch_name": "Mix_Orphan_Batch",
                "source_folder": str(batch_dir),
                "orphan_count": 4,
                "orphans": [
                    {"file": "TL_0003.png", "path": str(batch_dir / "TL_0003.png"), "reason": "missing_even_back_for_odd_front"},
                    {"file": "mystery_scan.png", "path": str(batch_dir / "mystery_scan.png"), "reason": "scanner_double_feed"},
                    {"file": "PS_0001.png", "path": str(batch_dir / "PS_0001.png"), "reason": "stale_orphan"},
                    {"file": "ghost_0009.png", "path": str(batch_dir / "ghost_0009.png"), "reason": "missing_even_back_for_odd_front"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Resolve by batch name
    res = list_batch_orphans(
        "Mix_Orphan_Batch",
        input_root=input_root,
        batches_root=batches_root,
    )

    assert res["batch_name"] == "Mix_Orphan_Batch"
    assert Path(res["batch_dir"]).resolve() == batch_dir.resolve()
    assert res["paired_count"] == 1
    assert res["orphan_count"] == 4
    assert res["recommended_pattern"] == "scan_$(nnnn)"
    assert Path(res["report_path"]).resolve() == report_path.resolve()

    by_name = {o["filename"]: o for o in res["orphans"]}
    assert set(by_name.keys()) == {"TL_0003.png", "SR_0004.png", "CustomCard_F.jpg", "mystery_scan.png"}

    tl = by_name["TL_0003.png"]
    assert tl["side_hint"] == "front"
    assert tl["reason"] == "missing_even_back_for_odd_front"
    assert tl["width"] == 320 and tl["height"] == 240
    assert tl["size_bytes"] > 0
    assert isinstance(tl["mtime_iso"], str) and len(tl["mtime_iso"]) >= 10
    assert tl["holder_hint"] == "toploader"
    assert tl["rel_path"] == "Mix_Orphan_Batch/TL_0003.png"
    assert tl["preview_rel_path"] == "Mix_Orphan_Batch/TL_0003.png"

    sr = by_name["SR_0004.png"]
    assert sr["side_hint"] == "back"
    assert sr["reason"] == "missing_odd_front_for_even_back"
    assert sr["holder_hint"] == "semi_rigid"
    assert sr["width"] == 300 and sr["height"] == 220

    cf = by_name["CustomCard_F.jpg"]
    assert cf["side_hint"] == "front"
    assert cf["reason"] == "missing_explicit_back"
    assert cf["width"] == 260 and cf["height"] == 190

    mys = by_name["mystery_scan.png"]
    assert mys["side_hint"] == "unknown"
    assert mys["reason"] == "scanner_double_feed"

    # Also verify resolving by explicit Path inside input_root gives identical count
    res_by_path = list_batch_orphans(batch_dir, input_root=input_root, batches_root=batches_root)
    assert res_by_path["orphan_count"] == 4
    assert res_by_path["paired_count"] == 1


# ==============================================================================
# 2. PATH TRAVERSAL & SAFE IMAGE PREVIEW RESOLUTION
# ==============================================================================
def test_resolve_orphan_image_path_and_path_traversal_rejection(tmp_path):
    from Core.orphan_matcher import list_batch_orphans, resolve_orphan_image_path

    input_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = input_root / "Safe_Batch"
    outside_dir = tmp_path / "Outside_Secrets"
    batch_dir.mkdir(parents=True, exist_ok=True)
    batches_root.mkdir(parents=True, exist_ok=True)
    outside_dir.mkdir(parents=True, exist_ok=True)

    valid_img = _make_img(batch_dir / "TL_0003.png")
    _make_img(outside_dir / "evil.png")
    (batch_dir / "readme.txt").write_text("not an image", encoding="utf-8")
    nested = batch_dir / "sub"
    nested.mkdir()
    _make_img(nested / "nested.png")

    # Valid resolution succeeds
    resolved = resolve_orphan_image_path("Safe_Batch", "TL_0003.png", input_root=input_root, batches_root=batches_root)
    assert resolved is not None and resolved.resolve() == valid_img.resolve()

    # Every traversal, non-basename, disallowed extension, or missing file returns None
    for bad_fname in [
        "../Outside_Secrets/evil.png",
        "..\\Outside_Secrets\\evil.png",
        "../evil.png",
        "sub/nested.png",
        "sub\\nested.png",
        str(outside_dir / "evil.png"),
        "readme.txt",
        "missing.png",
        "",
        "TL_0003.png\x00.jpg",
    ]:
        assert (
            resolve_orphan_image_path("Safe_Batch", bad_fname, input_root=input_root, batches_root=batches_root)
            is None
        ), f"Expected None for unsafe/invalid filename: {bad_fname!r}"

    # Batch-level path traversal must raise ValueError
    for bad_batch in [
        "../Outside_Secrets",
        "..\\Outside_Secrets",
        "..",
        ".",
        "Safe_Batch/../Outside_Secrets",
        outside_dir,
        str(outside_dir),
    ]:
        with pytest.raises(ValueError):
            list_batch_orphans(bad_batch, input_root=input_root, batches_root=batches_root)

        assert (
            resolve_orphan_image_path(bad_batch, "evil.png", input_root=input_root, batches_root=batches_root)
            is None
        )


# ==============================================================================
# 3. MANUAL FRONT+BACK PAIRING, NON-COLLISION & BATCH_PROCESSOR INTEGRATION
# ==============================================================================
def test_pair_orphan_scans_front_back_non_collision_and_batch_processor(tmp_path):
    from Core.batch_processor import pair_scan_folder_inputs
    from Core.orphan_matcher import list_batch_orphans, pair_orphan_scans

    input_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = input_root / "Pair_Test_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    batches_root.mkdir(parents=True, exist_ok=True)

    # Pre-existing paired_0001_F/B must NEVER be overwritten!
    ex_f = _make_img(batch_dir / "paired_0001_F.png", color=(1, 2, 3))
    ex_b = _make_img(batch_dir / "paired_0001_B.png", color=(4, 5, 6))
    ex_f_sha = hashlib.sha256(ex_f.read_bytes()).hexdigest()
    ex_b_sha = hashlib.sha256(ex_b.read_bytes()).hexdigest()

    # Orphans to pair:
    # 1) PNG + PNG
    o1_f = _make_img(batch_dir / "TL_0003.png", color=(200, 10, 10))
    o1_b = _make_img(batch_dir / "SR_0004.png", color=(10, 200, 10))
    o1_f_sha = hashlib.sha256(o1_f.read_bytes()).hexdigest()
    o1_b_sha = hashlib.sha256(o1_b.read_bytes()).hexdigest()

    # 2) Cross-extension PNG + JPG
    o2_f = _make_img(batch_dir / "scan_stray_a.png", color=(10, 10, 200))
    o2_b = _make_img(batch_dir / "scan_stray_b.jpg", color=(200, 200, 10), fmt="JPEG")
    o2_f_sha = hashlib.sha256(o2_f.read_bytes()).hexdigest()
    o2_b_sha = hashlib.sha256(o2_b.read_bytes()).hexdigest()

    # Initial report inside batch_dir with those 4 orphans
    report_path = batch_dir / "batch_ingest_report.json"
    report_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "batch_name": "Pair_Test_Batch",
                "orphan_count": 4,
                "orphans": [
                    {"file": "TL_0003.png", "reason": "missing_even_back_for_odd_front"},
                    {"file": "SR_0004.png", "reason": "missing_odd_front_for_even_back"},
                    {"file": "scan_stray_a.png", "reason": "unrecognized_single_image_naming"},
                    {"file": "scan_stray_b.jpg", "reason": "unrecognized_single_image_naming"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    result = pair_orphan_scans(
        batch_dir,
        pairs=[
            {"front": "TL_0003.png", "back": "SR_0004.png"},
            {"front": "scan_stray_a.png", "back": "scan_stray_b.jpg"},
        ],
        input_root=input_root,
        batches_root=batches_root,
    )

    assert result["success"] is True
    assert result["batch_name"] == "Pair_Test_Batch"
    assert len(result["paired_units"]) == 2
    assert result["front_only_units"] == []
    assert result["remaining_orphan_count"] == 0
    assert result["remaining_orphans"] == []

    # Verify deterministic paired_0002 & paired_0003 naming (non-colliding with paired_0001)
    u0, u1 = result["paired_units"]
    assert u0["pair_id"] == "paired_0002"
    assert u0["front_original"] == "TL_0003.png"
    assert u0["back_original"] == "SR_0004.png"
    assert u0["front_paired"] == "paired_0002_F.png"
    assert u0["back_paired"] == "paired_0002_B.png"
    assert u0["mode"] == "front_back"

    assert u1["pair_id"] == "paired_0003"
    assert u1["front_paired"] == "paired_0003_F.png"
    assert u1["back_paired"] == "paired_0003_B.jpg"
    assert u1["mode"] == "front_back"

    # Existing paired_0001_* untouched byte-for-byte
    assert hashlib.sha256((batch_dir / "paired_0001_F.png").read_bytes()).hexdigest() == ex_f_sha
    assert hashlib.sha256((batch_dir / "paired_0001_B.png").read_bytes()).hexdigest() == ex_b_sha

    # Newly paired files are exact lossless renames (byte-for-byte identical)
    assert hashlib.sha256((batch_dir / "paired_0002_F.png").read_bytes()).hexdigest() == o1_f_sha
    assert hashlib.sha256((batch_dir / "paired_0002_B.png").read_bytes()).hexdigest() == o1_b_sha
    assert hashlib.sha256((batch_dir / "paired_0003_F.png").read_bytes()).hexdigest() == o2_f_sha
    assert hashlib.sha256((batch_dir / "paired_0003_B.jpg").read_bytes()).hexdigest() == o2_b_sha

    # Verify batch_processor.pair_scan_folder_inputs recognizes all 3 pairs as complete ScanCardUnits!
    units, orphans = pair_scan_folder_inputs(batch_dir)
    assert orphans == []
    assert len(units) == 3
    by_key = {u.source_key: u for u in units}
    assert "paired_0001_F.png+paired_0001_B.png" in by_key
    assert "paired_0002_F.png+paired_0002_B.png" in by_key
    assert "paired_0003_F.png+paired_0003_B.jpg" in by_key
    assert by_key["paired_0002_F.png+paired_0002_B.png"].single_sided is False
    assert by_key["paired_0003_F.png+paired_0003_B.jpg"].back_path == batch_dir / "paired_0003_B.jpg"

    # Verify batch_ingest_report.json updated cleanly with orphan_count == 0 and manual_pairings audit trail
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["orphan_count"] == 0
    assert saved_report["orphans"] == []
    assert len(saved_report["manual_pairings"]) == 2
    assert saved_report["manual_pairings"][0]["pair_id"] == "paired_0002"
    assert saved_report["manual_pairings"][0]["front_original"] == "TL_0003.png"
    assert saved_report["manual_pairings"][0]["back_original"] == "SR_0004.png"
    assert saved_report["manual_pairings"][0]["mode"] == "front_back"
    assert saved_report["manual_pairings"][0]["paired_at"]

    # Re-listing orphans confirms 0 orphans and 3 paired units
    after = list_batch_orphans("Pair_Test_Batch", input_root=input_root, batches_root=batches_root)
    assert after["orphan_count"] == 0
    assert after["paired_count"] == 3


# ==============================================================================
# 4. MANUAL FRONT-ONLY CONFIRMATION & MATCHING OUTPUT REPORT UPDATE
# ==============================================================================
def test_pair_orphan_scans_front_only_and_output_report_sync(tmp_path):
    from Core.batch_processor import load_scan_card_unit_images, pair_scan_folder_inputs
    from Core.orphan_matcher import pair_orphan_scans

    input_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = input_root / "FrontOnly_Batch"
    out_batch_dir = batches_root / "FrontOnly_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    out_batch_dir.mkdir(parents=True, exist_ok=True)

    f1 = _make_img(batch_dir / "PS_0005.png", size=(240, 180), color=(70, 130, 190))
    f2 = _make_img(batch_dir / "single_card.jpg", size=(220, 160), color=(190, 130, 70), fmt="JPEG")
    f1_sha = hashlib.sha256(f1.read_bytes()).hexdigest()
    f2_sha = hashlib.sha256(f2.read_bytes()).hexdigest()

    out_report = out_batch_dir / "batch_ingest_report.json"
    out_report.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "batch_name": "FrontOnly_Batch",
                "source_folder": str(batch_dir),
                "processed_count": 10,
                "orphan_count": 2,
                "orphans": [
                    {"file": "PS_0005.png", "path": str(f1), "reason": "missing_even_back_for_odd_front"},
                    {"file": "single_card.jpg", "path": str(f2), "reason": "unrecognized_single_image_naming"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Confirm one via `pairs` with `back=None` (graceful front-only) and one via `front_only`
    res = pair_orphan_scans(
        "FrontOnly_Batch",
        pairs=[{"front": "PS_0005.png", "back": None}],
        front_only=["single_card.jpg"],
        input_root=input_root,
        batches_root=batches_root,
    )

    assert res["success"] is True
    assert res["paired_units"] == []
    assert len(res["front_only_units"]) == 2
    assert res["remaining_orphan_count"] == 0
    assert res["remaining_orphans"] == []

    fo1, fo2 = res["front_only_units"]
    assert fo1["pair_id"] == "paired_0001"
    assert fo1["front_original"] == "PS_0005.png"
    assert fo1["back_original"] is None
    assert fo1["front_paired"] == "paired_0001_FRONT_ONLY.png"
    assert fo1["back_paired"] is None
    assert fo1["mode"] == "front_only"

    assert fo2["pair_id"] == "paired_0002"
    assert fo2["front_original"] == "single_card.jpg"
    assert fo2["front_paired"] == "paired_0002_FRONT_ONLY.jpg"
    assert fo2["mode"] == "front_only"

    # Lossless bytes preserved
    assert hashlib.sha256((batch_dir / "paired_0001_FRONT_ONLY.png").read_bytes()).hexdigest() == f1_sha
    assert hashlib.sha256((batch_dir / "paired_0002_FRONT_ONLY.jpg").read_bytes()).hexdigest() == f2_sha

    # batch_processor recognizes both as valid single-sided ScanCardUnits with back_path=None and 0 orphans!
    units, orphans = pair_scan_folder_inputs(batch_dir)
    assert orphans == []
    assert len(units) == 2
    by_key = {u.source_key: u for u in units}
    assert "paired_0001_FRONT_ONLY.png" in by_key
    assert "paired_0002_FRONT_ONLY.jpg" in by_key
    for u in units:
        assert u.back_path is None
        assert u.single_sided is True
        im_f, im_b = load_scan_card_unit_images(u)
        assert im_f is not None and im_b is not None

    # Output batch report under batches_root was updated atomically while preserving existing fields!
    updated_out_rep = json.loads(out_report.read_text(encoding="utf-8"))
    assert updated_out_rep["processed_count"] == 10
    assert updated_out_rep["orphan_count"] == 0
    assert updated_out_rep["orphans"] == []
    assert len(updated_out_rep["manual_pairings"]) == 2
    assert all(m["mode"] == "front_only" for m in updated_out_rep["manual_pairings"])


# ==============================================================================
# 5. VALIDATION ERRORS LEAVE FILESYSTEM 100% UNTOUCHED
# ==============================================================================
def test_pair_orphan_scans_validation_errors_leave_filesystem_untouched(tmp_path):
    from Core.orphan_matcher import pair_orphan_scans

    input_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = input_root / "Validation_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    batches_root.mkdir(parents=True, exist_ok=True)

    _make_img(batch_dir / "orphan_a.png", color=(10, 20, 30))
    _make_img(batch_dir / "orphan_b.png", color=(40, 50, 60))
    (batch_dir / "corrupt.png").write_bytes(b"not-a-valid-png-header")
    (batch_dir / "notes.txt").write_text("plain text", encoding="utf-8")
    _make_img(tmp_path / "evil.png", color=(255, 0, 0))

    before_snap = _snapshot_dir(batch_dir)

    # 1. Missing back file
    with pytest.raises(FileNotFoundError):
        pair_orphan_scans(
            batch_dir,
            pairs=[{"front": "orphan_a.png", "back": "missing_back.png"}],
            input_root=input_root,
            batches_root=batches_root,
        )
    assert _snapshot_dir(batch_dir) == before_snap

    # 2. Duplicate file used as both front and back
    with pytest.raises(ValueError):
        pair_orphan_scans(
            batch_dir,
            pairs=[{"front": "orphan_a.png", "back": "orphan_a.png"}],
            input_root=input_root,
            batches_root=batches_root,
        )
    assert _snapshot_dir(batch_dir) == before_snap

    # 3. Duplicate file referenced across pairs and front_only
    with pytest.raises(ValueError):
        pair_orphan_scans(
            batch_dir,
            pairs=[{"front": "orphan_a.png", "back": "orphan_b.png"}],
            front_only=["orphan_a.png"],
            input_root=input_root,
            batches_root=batches_root,
        )
    assert _snapshot_dir(batch_dir) == before_snap

    # 4. Path traversal in filename (`../evil.png`, `..\evil.png`)
    for bad_pair in [
        [{"front": "../evil.png", "back": "orphan_b.png"}],
        [{"front": "orphan_a.png", "back": "..\\evil.png"}],
    ]:
        with pytest.raises(ValueError):
            pair_orphan_scans(
                batch_dir,
                pairs=bad_pair,
                input_root=input_root,
                batches_root=batches_root,
            )
        assert _snapshot_dir(batch_dir) == before_snap

    # 5. Disallowed extension (.txt)
    with pytest.raises(ValueError):
        pair_orphan_scans(
            batch_dir,
            pairs=[],
            front_only=["notes.txt"],
            input_root=input_root,
            batches_root=batches_root,
        )
    assert _snapshot_dir(batch_dir) == before_snap

    # 6. Corrupt non-image .png file
    with pytest.raises(ValueError):
        pair_orphan_scans(
            batch_dir,
            pairs=[{"front": "orphan_a.png", "back": "corrupt.png"}],
            input_root=input_root,
            batches_root=batches_root,
        )
    assert _snapshot_dir(batch_dir) == before_snap

    # 7. Empty request
    with pytest.raises(ValueError):
        pair_orphan_scans(
            batch_dir,
            pairs=[],
            front_only=[],
            input_root=input_root,
            batches_root=batches_root,
        )
    assert _snapshot_dir(batch_dir) == before_snap


# ==============================================================================
# 6. ATOMIC ROLLBACK ON MID-RENAME OS FAILURE
# ==============================================================================
def test_pair_orphan_scans_rolls_back_on_rename_error(tmp_path):
    from Core.orphan_matcher import pair_orphan_scans

    input_root = tmp_path / "Incoming_Scans"
    batch_dir = input_root / "Rollback_Batch"
    batch_dir.mkdir(parents=True, exist_ok=True)

    _make_img(batch_dir / "orphan_1.png", color=(11, 22, 33))
    _make_img(batch_dir / "orphan_2.png", color=(44, 55, 66))
    before_snap = _snapshot_dir(batch_dir)

    real_rename = os.rename
    call_count = {"n": 0}

    def _flaky_rename(src, dst):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise OSError("Simulated disk lock on second rename")
        return real_rename(src, dst)

    with mock.patch("Core.orphan_matcher.os.rename", side_effect=_flaky_rename):
        with pytest.raises(OSError, match="Simulated disk lock"):
            pair_orphan_scans(
                batch_dir,
                pairs=[{"front": "orphan_1.png", "back": "orphan_2.png"}],
                input_root=input_root,
            )

    # First rename must have been rolled back cleanly!
    assert _snapshot_dir(batch_dir) == before_snap
