from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from PIL import Image


def _configure_wal_sqlite(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """
    100% `%TEMP%` (`tmp_path`) isolation fixture:
      - Redirects `TABULAS_TEST_VAULT_DIR`, `CARDS_BASE_DIR`, `TABULAS_SET_LIBRARY_DIR`,
        `TABULAS_ARCHIVE_DIR`, and `Core.config` / `launch_tabulas_hub` path globals so
        live `C:\\Tabulas Card Hub`, `D:\\`, `F:\\`, and OS credentials are NEVER touched.
    """
    vault_dir = tmp_path / "vault"
    base_dir = tmp_path / "hub_base"
    set_lib_root = tmp_path / "set_lib"
    archive_dir = tmp_path / "archive"

    data_dir = base_dir / "Data"
    settings_dir = data_dir / "Settings"
    cache_dir = base_dir / "Cache"
    cache_sys_dir = cache_dir / "System"
    batches_dir = base_dir / "Batches"
    incoming_dir = set_lib_root / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = set_lib_root / "_My_Collection"
    ref_lib_dir = set_lib_root / "Reference_Library"
    arc_raw_dir = archive_dir / "Raw_Scans"

    for d in (
        vault_dir,
        data_dir,
        settings_dir,
        cache_dir,
        cache_sys_dir,
        batches_dir,
        incoming_dir,
        reviewed_dir,
        ref_lib_dir,
        arc_raw_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_root))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.delenv("CARDSIGHT_API_KEY", raising=False)

    import Core.config as cfg

    chk_path = data_dir / "Master_Checklist.csv"
    inv_path = data_dir / "Inventory.csv"
    monkeypatch.setattr(cfg, "BASE_DIR", base_dir, raising=False)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(cfg, "CACHE_DIR", cache_dir, raising=False)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys_dir, raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(cfg, "INPUT_PATH", incoming_dir, raising=False)
    monkeypatch.setattr(cfg, "FALLBACK_SCAN_PATH", incoming_dir, raising=False)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", reviewed_dir, raising=False)
    monkeypatch.setattr(cfg, "SET_LIBRARY_ROOT", set_lib_root, raising=False)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_lib_dir, raising=False)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", archive_dir, raising=False)
    monkeypatch.setattr(cfg, "ARCHIVE_SCAN_PATH", arc_raw_dir, raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_path, raising=False)
    monkeypatch.setattr(cfg, "CARDSIGHT_API_KEY", "", raising=False)

    import Core.batch_processor as bp_mod
    import Core.database as db_mod

    monkeypatch.setattr(db_mod, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(db_mod, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(db_mod, "INPUT_PATH", incoming_dir, raising=False)
    monkeypatch.setattr(db_mod, "REVIEWED_CARDS_DIR", reviewed_dir, raising=False)
    monkeypatch.setattr(db_mod, "ACTIVE_BATCH_FILE", data_dir / "Active_Staging_Batch.csv", raising=False)
    monkeypatch.setattr(db_mod, "ARCHIVE_SCAN_PATH", arc_raw_dir, raising=False)
    monkeypatch.setattr(db_mod, "CHECKLIST_PATH", chk_path, raising=False)
    monkeypatch.setattr(db_mod, "INVENTORY_FILE", inv_path, raising=False)

    monkeypatch.setattr(bp_mod, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(bp_mod, "INPUT_PATH", incoming_dir, raising=False)
    monkeypatch.setattr(bp_mod, "FALLBACK_SCAN_PATH", incoming_dir, raising=False)
    monkeypatch.setattr(bp_mod, "ARCHIVE_SCAN_PATH", arc_raw_dir, raising=False)

    return {
        "vault_dir": vault_dir,
        "base_dir": base_dir,
        "data_dir": data_dir,
        "cache_sys_dir": cache_sys_dir,
        "batches_dir": batches_dir,
        "incoming_dir": incoming_dir,
        "ref_lib_dir": ref_lib_dir,
        "arc_raw_dir": arc_raw_dir,
        "chk_path": chk_path,
        "inv_path": inv_path,
        "val_db": cache_sys_dir / "valuation_cache.sqlite3",
        "queue_db": cache_sys_dir / "global_scan_queue.sqlite3",
    }


def _make_marker_image(width: int, height: int, *, fmt_color: tuple[int, int, int] = (40, 80, 140)) -> Image.Image:
    """Builds an asymmetric RGB card image with a bright red top-left quadrant marker for rotation checks."""
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    arr[:, :] = fmt_color
    # Inner card frame so tight-crop sees a realistic card boundary
    pad_y = max(4, height // 16)
    pad_x = max(4, width // 16)
    arr[pad_y : height - pad_y, pad_x : width - pad_x] = (235, 225, 190)
    # Distinct bright-red top-left corner marker
    arr[0 : max(12, height // 5), 0 : max(12, width // 5)] = (250, 20, 20)
    # Distinct bright-green bottom-right corner marker
    arr[height - max(12, height // 5) : height, width - max(12, width // 5) : width] = (20, 230, 40)
    return Image.fromarray(arr, mode="RGB")


def _write_checklist_csv(chk_path: Path) -> None:
    rows = [
        {
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "Base",
            "Parallel": "",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "TCDB_Card_ID": "990150",
        },
        {
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "Gold",
            "Parallel": "Gold",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "2026",
            "Attributes": "SN2026",
            "TCDB_Card_ID": "990151",
        },
        {
            "Set": "2026 Topps Series 1 Baseball",
            "Subset": "1991 Topps 35th Anniversary Chrome",
            "Parallel": "",
            "Card Number": "91C-80",
            "Player": "Bobby Witt Jr.",
            "Team": "Kansas City Royals",
            "Print Run": "",
            "Attributes": "",
            "TCDB_Card_ID": "990980",
        },
    ]
    pd.DataFrame(rows).to_csv(chk_path, index=False, encoding="utf-8-sig")


# ==============================================================================
# 1. CARDSIGHT END-TO-END: MISSING KEY DIAGNOSTIC + VAULT + STACK + QUOTA
# ==============================================================================
def test_cardsight_identify_missing_key_and_vault_stack_propagation(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import Core.secret_vault as sv
    import Core.valuation_engine as ve
    import Core.vision_grader as vg
    from Core.review_api_helpers import cardsight_identify_batch_skus, read_manifest_csv_rows

    _write_checklist_csv(isolated_env["chk_path"])
    monkeypatch.setitem(vg.RUNTIME_CONFIG, "cardsight_api_key", "")
    monkeypatch.setitem(vg.RUNTIME_CONFIG, "enable_cardsight_fallback", False)

    b_name = "Unknown_Stack_Batch"
    b_dir = isolated_env["batches_dir"] / b_name
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)

    manifest_rows = []
    items_meta: dict[str, dict[str, Any]] = {}
    for seq_i, sku in enumerate(("1000001", "1000002", "1000003"), start=1):
        f_name = f"Unknown_Set_[Base]_#0_Unknown_Card_[{sku}]_F.jpg"
        b_fn = f"Unknown_Set_[Base]_#0_Unknown_Card_[{sku}]_B.jpg"
        _make_marker_image(300, 420).save(b_dir / f_name, format="JPEG", quality=90)
        _make_marker_image(300, 420, fmt_color=(60, 60, 60)).save(b_dir / b_fn, format="JPEG", quality=90)
        role = "leader" if seq_i == 1 else "member"
        manifest_rows.append(
            {
                "SKU": sku,
                "Scan_Order": str(seq_i),
                "Set": "Unknown Set",
                "Subset_Parallel": "Base",
                "Card_Number": "0",
                "Player": "Unknown Card",
                "Team": "",
                "Print_Run": "",
                "Needs_Review": "True",
                "Unknown_Card": "True",
                "Stack_ID": "stack_001",
                "Stack_Role": role,
                "Stack_Seq": str(seq_i),
                "Stack_Count": "3",
                "Front_File": f_name,
                "Back_File": b_fn,
                "OCR_Signals": "Tier0_Unknown",
            }
        )
        items_meta[sku] = {
            "sku": sku,
            "batch_name": b_name,
            "unknown_card": True,
            "stack_id": "stack_001",
            "stack_role": role,
            "stack_seq": seq_i,
            "stack_count": 3,
        }

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    pd.DataFrame(manifest_rows).to_csv(man_p, index=False, encoding="utf-8-sig")
    (b_dir / "batch_items_metadata.json").write_text(json.dumps(items_meta), encoding="utf-8")

    # (A) Missing Vault Key -> 0 billable API calls, `cardsight_key_missing` diagnostic
    sv.delete_secret("CARDSIGHT_API_KEY")
    http_calls: list[dict[str, Any]] = []

    def _unexpected_post(*args, **kwargs):
        http_calls.append({"args": args, "kwargs": kwargs})
        raise AssertionError("HTTP must NOT be called when CARDSIGHT_API_KEY is missing")

    monkeypatch.setattr("requests.post", _unexpected_post)
    st_missing, res_missing = cardsight_identify_batch_skus(
        isolated_env["batches_dir"],
        b_name,
        skus=["1000001"],
        db_path=isolated_env["val_db"],
        checklist_path=isolated_env["chk_path"],
    )
    assert st_missing == 200
    assert res_missing["ok"] is False
    assert res_missing["calls_made"] == 0
    assert res_missing["identified_count"] == 0
    assert res_missing["error_code"] == "cardsight_key_missing"
    assert res_missing["per_sku_outcomes"]["1000001"]["reason"] == "cardsight_key_missing"
    assert res_missing["quota"]["used"] == 0
    assert len(http_calls) == 0

    # (B) Populate isolated DPAPI test vault with UUID-formatted synthetic key; mock 1 HTTP call
    synthetic_uuid_key = "12345678-9abc-def0-1234-56789abcdef0"
    sv.set_secret("CARDSIGHT_API_KEY", synthetic_uuid_key)

    class _MockResp:
        status_code = 200
        text = "{}"
        content = b'{"success":true}'

        @staticmethod
        def json() -> dict[str, Any]:
            return {
                "success": True,
                "requestId": "req_test_001",
                "detections": [
                    {
                        "confidence": "High",
                        "card": {
                            "id": "cs_card_150",
                            "sport": "baseball",
                            "year": "2026",
                            "manufacturer": "Topps",
                            "releaseName": "2026 Topps",
                            "setName": "Series 1",
                            "number": "150",
                            "name": "Shohei Ohtani",
                        },
                    }
                ],
            }

    def _mock_cardsight_post(url: str, headers: dict | None = None, files: dict | None = None, timeout: Any = None, **kw):
        http_calls.append(
            {
                "url": url,
                "has_stripped_uuid_header": bool(headers and headers.get("X-API-Key") == "123456789abcdef0123456789abcdef0"),
                "has_image_file": bool(files and "image" in files),
            }
        )
        return _MockResp()

    monkeypatch.setattr("requests.post", _mock_cardsight_post)

    st_ok, res_ok = cardsight_identify_batch_skus(
        isolated_env["batches_dir"],
        b_name,
        db_path=isolated_env["val_db"],
        checklist_path=isolated_env["chk_path"],
    )
    assert st_ok == 200
    assert res_ok["ok"] is True
    # 3 stacked cards deduplicated to 1 stack-leader call, and `back_img` did NOT burn a 2nd API call!
    assert len(http_calls) == 1
    assert http_calls[0]["has_stripped_uuid_header"] is True
    assert http_calls[0]["has_image_file"] is True
    assert res_ok["calls_made"] == 1
    assert res_ok["identified_count"] == 1, f"Unexpected res_ok: {res_ok}"
    assert res_ok["updated_skus"] == ["1000001", "1000002", "1000003"]
    assert res_ok["propagated_member_skus"] == ["1000002", "1000003"]
    assert res_ok["quota"]["used"] == 1
    assert res_ok["quota"]["limit"] == 750
    assert res_ok["quota"]["remaining"] == 749

    # Zero secret leakage in serialized response
    serialized_resp = json.dumps(res_ok)
    assert synthetic_uuid_key not in serialized_resp
    assert "123456789abcdef0123456789abcdef0" not in serialized_resp

    # Verify manifest rows on disk propagated identity across all 3 stack copies
    _, disk_rows = read_manifest_csv_rows(man_p)
    assert len(disk_rows) == 3
    for r in disk_rows:
        assert r["Set"] == "2026 Topps Series 1 Baseball"
        assert r["Card_Number"].lstrip("#") == "150"
        assert r["Player"] == "Shohei Ohtani"
        assert r["Unknown_Card"] == "False"

    assert ve.get_quota_status(db_path=isolated_env["val_db"])["cardsight"]["used"] == 1


# ==============================================================================
# 2. PRE-RESOLVED TCDB URLs + `?v=<mtime_ns>` & `<5ms` CARD-PARALLELS-MAP
# ==============================================================================
def test_pre_resolved_batch_urls_and_under_5ms_card_parallels_map(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import launch_tabulas_hub as hub
    from Core.review_api_helpers import resolve_card_parallels_map

    monkeypatch.setattr(hub, "BATCHES_DIR", isolated_env["batches_dir"], raising=False)
    monkeypatch.setattr(hub, "SET_LIBRARY_DIR", isolated_env["ref_lib_dir"], raising=False)
    monkeypatch.setattr(hub, "REFERENCE_TEMPLATES_DIR", isolated_env["ref_lib_dir"], raising=False)

    set_folder = isolated_env["ref_lib_dir"] / "2026_Topps_Series_1_Baseball"
    set_folder.mkdir(parents=True, exist_ok=True)
    for fn in (
        "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[TCDB990150]_F.jpg",
        "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[TCDB990150]_B.jpg",
        "2026_Topps_Series_1_Baseball_[Gold]_#150_Shohei_Ohtani_[TCDB990151]_F.jpg",
        "2026_Topps_Series_1_Baseball_[Gold]_#150_Shohei_Ohtani_[TCDB990151]_B.jpg",
        "2026_Topps_Series_1_Baseball_[Rainbow_Foil]_#200_Aaron_Judge_[TCDB990200]_F.jpg",
        "2026_Topps_Series_1_Baseball_[Rainbow_Foil]_#200_Aaron_Judge_[TCDB990200]_B.jpg",
    ):
        _make_marker_image(160, 220).save(set_folder / fn, format="JPEG", quality=85)

    b_name = "Fast_Guided_Batch"
    b_dir = isolated_env["batches_dir"] / b_name
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)
    f_scan = "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[2000001]_F.jpg"
    b_scan = "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[2000001]_B.jpg"
    _make_marker_image(300, 420).save(b_dir / f_scan, format="JPEG")
    _make_marker_image(300, 420).save(b_dir / b_scan, format="JPEG")
    _make_marker_image(120, 168).save(b_dir / "_previews" / "2000001_F.webp", format="WEBP")
    _make_marker_image(120, 168).save(b_dir / "_previews" / "2000001_B.webp", format="WEBP")

    pd.DataFrame(
        [
            {
                "SKU": "2000001",
                "Scan_Order": "1",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "150",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Needs_Review": "True",
                "Front_File": f_scan,
                "Back_File": b_scan,
            }
        ]
    ).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    batches_payload = hub._discover_uncommitted_batches(include_cards_for=b_name)
    assert len(batches_payload) == 1
    c0 = batches_payload[0]["cards"][0]
    assert c0["tcdb_front_url"].startswith("/static/templates/2026_Topps_Series_1_Baseball/")
    assert "TCDB990150" in c0["tcdb_front_url"]
    assert c0["tcdb_back_url"].startswith("/static/templates/2026_Topps_Series_1_Baseball/")
    assert "?v=" in c0["scan_front_url"] and c0["front_mtime_ns"] > 0
    assert "?v=" in c0["scan_back_url"] and c0["back_mtime_ns"] > 0

    # Warm index once, then benchmark `<5ms` `resolve_card_parallels_map`
    warm = resolve_card_parallels_map(
        "2026 Topps Series 1 Baseball",
        "150",
        reference_templates_dir=isolated_env["ref_lib_dir"],
    )
    assert warm["ok"] is True

    t0 = time.perf_counter()
    pmap_res = resolve_card_parallels_map(
        "2026 Topps Series 1 Baseball",
        "150",
        reference_templates_dir=isolated_env["ref_lib_dir"],
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0, f"Expected <5ms card-parallels-map lookup, got {elapsed_ms:.3f}ms"

    pmap = pmap_res["parallels"]
    assert pmap["Base"]["exact_card_match"] is True
    assert "TCDB990150" in pmap["Base"]["front_url"]
    assert pmap["Gold"]["exact_card_match"] is True
    assert "TCDB990151" in pmap["gold"]["front_url"]
    # Sibling sample parallel included for 0ms preview swap even when #150 Rainbow Foil isn't downloaded
    assert pmap["Rainbow Foil"]["exact_card_match"] is False
    assert "TCDB990200" in pmap["rainbowfoil"]["front_url"]

    # Verify HTTP `GET /api/templates/card-parallels-map` on ephemeral port (never port 5000)
    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        url = (
            f"http://127.0.0.1:{port}/api/templates/card-parallels-map"
            "?set_name=2026+Topps+Series+1+Baseball&card_number=150"
        )
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.status == 200
            http_json = json.loads(resp.read().decode("utf-8"))
        assert http_json["ok"] is True
        assert "Gold" in http_json["parallels"]
        assert "gold" in http_json["parallels"]
    finally:
        server.shutdown()
        server.server_close()


# ==============================================================================
# 3. ATOMIC FULL-RES + `.webp` ROTATION DISK SYNC & SCANNER PARALLEL MEMORY HOOK
# ==============================================================================
def test_atomic_full_res_and_webp_rotation_sync_and_parallel_memory_hook(
    isolated_env: dict[str, Path],
) -> None:
    from Core.review_api_helpers import (
        bulk_rotate_batch_cards,
        resolve_batch_card_image,
        rotate_batch_card_or_preview,
        update_batch_card,
    )
    from Core.vision_grader import rotate_card_image_file

    _write_checklist_csv(isolated_env["chk_path"])

    b_name = "Rotation_Sync_Batch"
    b_dir = isolated_env["batches_dir"] / b_name
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)

    f1 = "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[3000001]_F.jpg"
    b1 = "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[3000001]_B.jpg"
    f2 = "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[3000002]_F.jpg"
    b2 = "2026_Topps_Series_1_Baseball_[Base]_#150_Shohei_Ohtani_[3000002]_B.jpg"

    for fn in (f1, b1, f2, b2):
        _make_marker_image(200, 300).save(b_dir / fn, format="JPEG", quality=95)
    for sku in ("3000001", "3000002"):
        _make_marker_image(80, 120).save(b_dir / "_previews" / f"{sku}_F.webp", format="WEBP", quality=90)
        _make_marker_image(80, 120).save(b_dir / "_previews" / f"{sku}_B.webp", format="WEBP", quality=90)
    # Also create `<stem>_preview.webp` to verify stem-based previews rotate in lockstep too
    _make_marker_image(80, 120).save(b_dir / f"{Path(f1).stem}_preview.webp", format="WEBP", quality=90)

    pd.DataFrame(
        [
            {
                "SKU": "3000001",
                "Scan_Order": "1",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "150",
                "Player": "Shohei Ohtani",
                "Needs_Review": "True",
                "Front_File": f1,
                "Back_File": b1,
            },
            {
                "SKU": "3000002",
                "Scan_Order": "2",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "150",
                "Player": "Shohei Ohtani",
                "Needs_Review": "True",
                "Front_File": f2,
                "Back_File": b2,
            },
        ]
    ).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    # Even with `fast_id_only=True` in metadata AND `_previews/...` passed as `file_name`,
    # rotating MUST rotate BOTH full-res `_F.jpg` AND `.webp` previews on disk!
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps(
            {
                "3000001": {
                    "sku": "3000001",
                    "batch_name": b_name,
                    "fast_id_only": True,
                    "preview_f_path": "_previews/3000001_F.webp",
                    "preview_b_path": "_previews/3000001_B.webp",
                }
            }
        ),
        encoding="utf-8",
    )

    old_full_mt = (b_dir / f1).stat().st_mtime_ns
    old_prev_mt = (b_dir / "_previews" / "3000001_F.webp").stat().st_mtime_ns

    st_rot, rot_res = rotate_batch_card_or_preview(
        isolated_env["batches_dir"],
        b_name,
        "_previews/3000001_F.webp",
        90,
        sku_hint="3000001",
        side_hint="F",
        rotate_fn=rotate_card_image_file,
    )
    assert st_rot == 200
    assert rot_res["ok"] is True
    assert rot_res["rotatedFullRes"] is True
    assert rot_res["fullMtimeNs"] > old_full_mt
    assert rot_res["previewMtimeNs"] > old_prev_mt
    assert rot_res["mtime_ns"] >= max(rot_res["fullMtimeNs"], rot_res["previewMtimeNs"])

    # Both full-res (200x300 -> 300x200) and previews (80x120 -> landscape 300x200) rotated 90° CW on disk!
    with Image.open(b_dir / f1) as im_full:
        assert im_full.size == (300, 200)
    with Image.open(b_dir / "_previews" / "3000001_F.webp") as im_prev:
        assert im_prev.size[0] > im_prev.size[1], f"Expected landscape preview after 90° CW rotate, got {im_prev.size}"
    with Image.open(b_dir / f"{Path(f1).stem}_preview.webp") as im_stem_prev:
        assert im_stem_prev.size[0] > im_stem_prev.size[1], f"Expected landscape stem preview after 90° CW rotate, got {im_stem_prev.size}"

    # Full-res zoom resolver (`full=True`, used past `1.35x`) serves the rotated 300x200 image!
    full_resolved = resolve_batch_card_image(
        isolated_env["batches_dir"],
        [isolated_env["batches_dir"], isolated_env["incoming_dir"]],
        b_name,
        sku="3000001",
        side="F",
        full=True,
    )
    assert full_resolved["status"] == 200
    with Image.open(full_resolved["path"]) as im_zoom:
        assert im_zoom.size == (300, 200)

    # Bulk-rotate SKU 3000002 90° CW across both sides (`target="both"`)
    st_bulk, bulk_res = bulk_rotate_batch_cards(
        isolated_env["batches_dir"],
        b_name,
        ["3000002"],
        target="both",
        degrees=90,
        rotate_fn=rotate_card_image_file,
    )
    assert st_bulk == 200
    assert bulk_res["rotatedCount"] == 1
    assert bulk_res["mtime_ns"] > 0
    with Image.open(b_dir / f2) as im_f2, Image.open(b_dir / b2) as im_b2:
        assert im_f2.size == (300, 200)
        assert im_b2.size == (300, 200)
    with Image.open(b_dir / "_previews" / "3000002_F.webp") as im_pf2:
        assert im_pf2.size[0] > im_pf2.size[1], f"Expected landscape preview after bulk rotate, got {im_pf2.size}"

    # Confirming a parallel via `update_batch_card` records scanner-native parallel prototype memory
    upd_res = update_batch_card(
        b_dir,
        b_name,
        {
            "SKU": "3000001",
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Gold",
            "Card_Number": "150",
            "Player": "Shohei Ohtani",
            "Manual_Override": "Gold",
            "Print_Run": "/2026",
            "Needs_Review": "False",
        },
    )
    assert upd_res["ok"] is True
    mem_npz = isolated_env["cache_sys_dir"] / "scanner_parallel_memory.npz"
    assert mem_npz.is_file(), "Expected scanner_parallel_memory.npz to be populated on parallel confirm"


# ==============================================================================
# 4. ACTIVE-ONLY `get_scan_queue_summary()` & SPACED/UNDERSCORED STAGE-2 PURGE
# ==============================================================================
def test_active_only_scan_queue_summary_and_spaced_underscored_stage2_purge(
    isolated_env: dict[str, Path],
) -> None:
    import Core.global_scan_queue as gsq
    from Core.database import clear_uncommitted_batch
    from Core.scope_staging import reprocess_batch_from_scratch

    q_db = gsq.init_queue_db(isolated_env["queue_db"])
    now_ts = time.time()

    conn = gsq._open_queue_db(q_db, ensure_schema=True)
    try:
        _configure_wal_sqlite(conn)
        with conn:
            # Historical completed batch (1,254 cards, READY_FOR_REVIEW, 0 pending/claimed S1, 0 pending/active S2)
            conn.execute(
                """
                INSERT INTO scan_batches (
                    batch_name, folder_path, out_dir, batting_order, status,
                    total_cards, first_sku, last_sku, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Historical_Batch_1254",
                    str(isolated_env["incoming_dir"] / "Historical_Batch_1254"),
                    str(isolated_env["batches_dir"] / "Historical_Batch_1254"),
                    1,
                    "READY_FOR_REVIEW",
                    1254,
                    "1000001",
                    "1001254",
                    now_ts - 600,
                    now_ts - 300,
                    now_ts - 300,
                ),
            )
            for idx in range(1254):
                sku_h = f"{1000001 + idx:07d}"
                conn.execute(
                    """
                    INSERT INTO scan_card_items (
                        batch_name, scan_index, source_key, preassigned_sku, unit_json,
                        status, completed_at, manifest_row_json
                    ) VALUES (?, ?, ?, ?, '{}', 'done', ?, ?)
                    """,
                    (
                        "Historical_Batch_1254",
                        idx,
                        f"hist_{idx}",
                        sku_h,
                        now_ts - 310,
                        json.dumps({"SKU": sku_h, "Needs_Review": "False", "Est_PSA": "9", "Stage2_Status": "done"}),
                    ),
                )
            conn.execute(
                """
                INSERT INTO stage2_polish_queue (batch_name, sku, out_dir, status, source, enqueued_at, completed_at)
                VALUES (?, '1000001', ?, 'done', 'stage1', ?, ?)
                """,
                ("Historical_Batch_1254", str(isolated_env["batches_dir"] / "Historical_Batch_1254"), now_ts - 400, now_ts - 305),
            )

            # Active 631-card batch (166 done, 465 pending -> MUST report 166 / 631, NEVER 1,420 / 1,885!)
            conn.execute(
                """
                INSERT INTO scan_batches (
                    batch_name, folder_path, out_dir, batting_order, status,
                    total_cards, first_sku, last_sku, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Active_Batch_631",
                    str(isolated_env["incoming_dir"] / "Active_Batch_631"),
                    str(isolated_env["batches_dir"] / "Active_Batch_631"),
                    2,
                    "running",
                    631,
                    "2000001",
                    "2000631",
                    now_ts - 60,
                    now_ts,
                ),
            )
            for idx in range(631):
                sku_a = f"{2000001 + idx:07d}"
                st_a = "done" if idx < 166 else "pending"
                conn.execute(
                    """
                    INSERT INTO scan_card_items (
                        batch_name, scan_index, source_key, preassigned_sku, unit_json,
                        status, completed_at, manifest_row_json
                    ) VALUES (?, ?, ?, ?, '{}', ?, ?, ?)
                    """,
                    (
                        "Active_Batch_631",
                        idx,
                        f"act_{idx}",
                        sku_a,
                        st_a,
                        (now_ts - 5) if st_a == "done" else None,
                        json.dumps({"SKU": sku_a, "Needs_Review": "True"}) if st_a == "done" else "",
                    ),
                )
    finally:
        conn.close()

    assert gsq.get_scan_queue_summary is gsq.get_active_queue_summary
    summary = gsq.get_scan_queue_summary(db_path=q_db)
    assert summary["total_cards"] == 631, f"Unexpected summary: {summary}"
    assert summary["completed_cards"] == 166
    assert summary["done_cards"] == 166
    assert summary["remaining_cards"] == 465
    assert summary["pending_cards"] == 465

    # Mark Active_Batch_631 finished (`READY_FOR_REVIEW`, 0 pending/claimed S1, 0 pending/active S2)
    conn = gsq._open_queue_db(q_db, ensure_schema=True)
    try:
        _configure_wal_sqlite(conn)
        with conn:
            conn.execute("UPDATE scan_card_items SET status = 'done' WHERE batch_name = 'Active_Batch_631'")
            conn.execute("UPDATE scan_batches SET status = 'READY_FOR_REVIEW', completed_at = ? WHERE batch_name = 'Active_Batch_631'", (now_ts,))
    finally:
        conn.close()

    idle_summary = gsq.get_scan_queue_summary(db_path=q_db)
    assert idle_summary["total_cards"] == 0
    assert idle_summary["completed_cards"] == 0
    assert idle_summary["done_cards"] == 0
    assert idle_summary["remaining_cards"] == 0
    assert len(idle_summary["per_batch_progress"]) == 2

    # --- Test Spaced & Underscored `stage2_polish_queue` Purge across cancel, clear, and reprocess ---
    spaced_bn = "Toploaders - 2026 Topps"
    under_bn = "Toploaders_-_2026_Topps"

    def _seed_spaced_and_underscored_stage2() -> None:
        c_seed = gsq._open_queue_db(q_db, ensure_schema=True)
        try:
            _configure_wal_sqlite(c_seed)
            with c_seed:
                c_seed.execute(
                    """
                    INSERT OR REPLACE INTO stage2_polish_queue (batch_name, sku, out_dir, status, source, enqueued_at)
                    VALUES (?, '9000001', ?, 'pending', 'stage1', ?)
                    """,
                    (spaced_bn, str(isolated_env["batches_dir"] / under_bn), now_ts),
                )
                c_seed.execute(
                    """
                    INSERT OR REPLACE INTO stage2_polish_queue (batch_name, sku, out_dir, status, source, enqueued_at)
                    VALUES (?, '9000002', ?, 'claimed', 'stage1', ?)
                    """,
                    (under_bn, str(isolated_env["batches_dir"] / under_bn), now_ts),
                )
        finally:
            c_seed.close()

    def _count_matching_stage2() -> int:
        c_chk = gsq._open_queue_db(q_db, ensure_schema=False)
        try:
            _configure_wal_sqlite(c_chk)
            row = c_chk.execute(
                "SELECT COUNT(*) FROM stage2_polish_queue WHERE batch_name IN (?, ?)",
                (spaced_bn, under_bn),
            ).fetchone()
            return int(row[0] if row else 0)
        finally:
            c_chk.close()

    # (1) `cancel_and_remove_batch_from_queue` called with spaced name purges BOTH spaced & underscored
    _seed_spaced_and_underscored_stage2()
    assert _count_matching_stage2() == 2
    gsq.cancel_and_remove_batch_from_queue(spaced_bn, db_path=q_db)
    assert _count_matching_stage2() == 0

    # (2) `clear_uncommitted_batch` called on underscored `Batches/Toploaders_-_2026_Topps` purges BOTH
    b_under_dir = isolated_env["batches_dir"] / under_bn
    b_under_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"SKU": "9000001", "Set": "2026 Topps"}]).to_csv(
        b_under_dir / "Batch_Inventory_Manifest.csv", index=False
    )
    _seed_spaced_and_underscored_stage2()
    assert _count_matching_stage2() == 2
    clr_res = clear_uncommitted_batch(batch_dir=b_under_dir, restore_raw_scans_from_archive=False, db_path=q_db)
    assert under_bn in clr_res["cleared_batches"]
    assert _count_matching_stage2() == 0

    # (3) `reprocess_batch_from_scratch` purges BOTH spaced & underscored stale `stage2_polish_queue` rows
    pd.DataFrame([{"SKU": "5000000", "Player": "Seed"}]).to_csv(isolated_env["inv_path"], index=False)
    inc_spaced = isolated_env["incoming_dir"] / spaced_bn
    inc_spaced.mkdir(parents=True, exist_ok=True)
    _make_marker_image(200, 280).save(inc_spaced / "card_0001_F.jpg", format="JPEG")
    _make_marker_image(200, 280).save(inc_spaced / "card_0001_B.jpg", format="JPEG")
    _seed_spaced_and_underscored_stage2()
    assert _count_matching_stage2() == 2
    st_rep, rep_res = reprocess_batch_from_scratch(
        {
            "batch_name": under_bn,
            "db_path": str(q_db),
            "auto_spawn_workers": False,
            "sync": True,
        }
    )
    assert st_rep == 200 and rep_res["ok"] is True, f"reprocess failed: {rep_res}"
    assert _count_matching_stage2() == 0


# ==============================================================================
# 5. `App.jsx` BOOTLOADER, COMPACT ~34px ROWS, `Reset Widths` & VERSION SYNC
# ==============================================================================
def test_app_jsx_bootloader_compact_rows_reset_widths_and_version_sync() -> None:
    import launch_tabulas_hub as hub
    from Core.app_version import APP_VERSION, DEFAULT_FALLBACK_VERSION, parse_version_tuple
    from tools.check_or_bump_version import verify_version_sync

    ok_ver, ver_msg = verify_version_sync()
    assert ok_ver is True, ver_msg
    assert parse_version_tuple(DEFAULT_FALLBACK_VERSION) >= parse_version_tuple("0.29.0-beta.3")
    assert parse_version_tuple(APP_VERSION) >= parse_version_tuple("0.29.0-beta.3")

    repo_root = Path(__file__).resolve().parent.parent
    jsx_path = repo_root / "App.jsx"
    jsx_src = jsx_path.read_text(encoding="utf-8")

    # Zero top-level ES module `import` / `export` statements (classic Babel runtime invariant)
    top_level_es = re.findall(r"^(?:import|export)\s+", jsx_src, flags=re.MULTILINE)
    assert top_level_es == [], f"Unexpected top-level ES import/export in App.jsx: {top_level_es}"

    html_out = hub._build_tabulas_react_html_v2(jsx_path)
    assert APP_VERSION in html_out
    assert "Babel.transform" in html_out

    # Verify Guided Review 1.35x full-res upgrade, lazy loading >= 3, card-parallels-map, & CardSight quota/key UI
    assert "zoom > 1.35" in jsx_src
    assert "cardIndex >= 3" in jsx_src
    assert "/templates/card-parallels-map" in jsx_src
    assert "cardsight_key_missing" in jsx_src
    assert "tabulas:vault-quota-refresh" in jsx_src

    # Verify Uncommitted Batches compact ~34px single-line rows & Reset Widths (`DEFAULT_BATCH_COL_WIDTHS`)
    assert "DEFAULT_BATCH_COL_WIDTHS" in jsx_src
    assert "setColWidths(freshColWidths)" in jsx_src
    assert "<colgroup>" in jsx_src
    assert "height: '34px', whiteSpace: 'nowrap'" in jsx_src
