"""Isolated API unit tests for the UI & Operations Polish Sprint (Phase 2).

Covers:
1. POST /api/maintenance/reconcile-downloads (dry-run vs apply)
2. GET  /api/templates/lookup (synthetic parallel preview fallback + exact match)
3. GET  /api/batches (batch_ingest_report.json holder_badges, orphan_count, orphans)
4. GET  /api/lanes (merged foreground CLI lanes + inline tasks + background maintenance tasks,
   active proxy_profile, and cloudflare_captcha_needed / cloudflare_captcha_ts / cloudflare_alert)
5. POST /api/devtools/action (prototype_bank_stats, refresh_template_cache, neural_index_stats)
"""

from __future__ import annotations

import base64
import csv
import io
import json
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image


def _make_rgb_image(path: Path, rgb: tuple[int, int, int], size: tuple[int, int] = (80, 112)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    Image.fromarray(arr).save(path, format="JPEG" if path.suffix.lower() in (".jpg", ".jpeg") else "PNG")
    return path


def _make_fake_handler(hub_mod):
    class _FakeHandler(hub_mod._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses: list[tuple[int, object]] = []
            self.wfile = io.BytesIO()

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

    return _FakeHandler


def _invoke_get(hub_mod, path: str):
    cls = _make_fake_handler(hub_mod)
    h = cls()
    h.path = path
    h.do_GET()
    assert h.responses, f"No response recorded for GET {path}"
    return h.responses[0]


def _invoke_post(hub_mod, path: str, payload: dict):
    cls = _make_fake_handler(hub_mod)
    body = json.dumps(payload).encode("utf-8")
    h = cls()
    h.path = path
    h.headers = {"Content-Length": str(len(body))}
    h.rfile = io.BytesIO(body)
    h.do_POST()
    assert h.responses, f"No response recorded for POST {path}"
    return h.responses[0]


def test_reconcile_downloads_endpoint_dry_run_and_apply(tmp_path, monkeypatch):
    import launch_tabulas_hub as hub

    checklist_csv = tmp_path / "Master_Checklist.csv"
    ref_dir = tmp_path / "Reference_Library"
    reviewed_dir = tmp_path / "_My_Collection"
    set_folder = ref_dir / "2025_Topps_Test"
    set_folder.mkdir(parents=True, exist_ok=True)
    reviewed_dir.mkdir(parents=True, exist_ok=True)

    # Row 1: marked downloaded=True, but missing on disk (stale flag)
    # Row 2: marked downloaded=False, but valid front image exists on disk (unmarked)
    rows = [
        {
            "Set": "2025 Topps Test",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Alice Alpha",
            "Team": "Tigers",
            "TCDB_CID": "10001",
            "Front_Downloaded": "True",
            "Back_Downloaded": "False",
        },
        {
            "Set": "2025 Topps Test",
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Bob Beta",
            "Team": "Tigers",
            "TCDB_CID": "10002",
            "Front_Downloaded": "False",
            "Back_Downloaded": "False",
        },
    ]
    with open(checklist_csv, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    _make_rgb_image(
        set_folder / "[2025_Topps_Test]_[Base]_[#2]_[Bob_Beta]_[TCDB10002]_F.jpg",
        (40, 120, 200),
    )
    # Orphan image with no matching checklist row
    _make_rgb_image(
        set_folder / "[2025_Topps_Test]_[Base]_[#999]_[Unknown_Player]_[TCDB99999]_F.jpg",
        (200, 60, 60),
    )

    monkeypatch.setattr(hub, "CHECKLIST_PATH", checklist_csv)
    monkeypatch.setattr(hub, "SET_LIBRARY_DIR", ref_dir)
    monkeypatch.setattr(hub, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # 1. Async dry-run preview returns job_id + task_id immediately and registers in Task Monitor
    status_dry, start_dry = _invoke_post(
        hub,
        "/api/maintenance/reconcile-downloads",
        {"dry_run": True, "apply": False, "include_reviewed": True},
    )
    assert status_dry == 200
    assert start_dry["success"] is True
    assert start_dry["async"] is True
    assert start_dry["job_id"].startswith("rec_")
    assert start_dry["task_id"].startswith("inline_")

    import time
    data_dry = None
    for _ in range(100):
        st_poll, poll_res = _invoke_get(
            hub, f"/api/maintenance/reconcile-downloads/status?job_id={start_dry['job_id']}"
        )
        assert st_poll == 200
        if poll_res.get("status") == "COMPLETED":
            data_dry = poll_res.get("result")
            assert any("[Reconcile]" in ln for ln in (poll_res.get("logs") or []))
            break
        time.sleep(0.05)

    assert data_dry is not None, "Dry-run reconcile background job did not complete in time"
    assert data_dry["ok"] is True
    assert data_dry["dry_run"] is True
    assert data_dry["applied"] is False
    assert data_dry["checked_rows"] == 2
    assert data_dry["missing_on_disk_count"] >= 1
    assert data_dry["unmarked_on_checklist_count"] >= 1
    assert data_dry["unaccounted_on_disk_count"] >= 1

    # Verify CSV untouched during dry-run
    with open(checklist_csv, "r", encoding="utf-8") as fh:
        dry_rows = list(csv.DictReader(fh))
    assert dry_rows[0]["Front_Downloaded"] == "True"
    assert dry_rows[1]["Front_Downloaded"] == "False"

    # 2. Async apply fixes atomically
    status_app, start_app = _invoke_post(
        hub,
        "/api/maintenance/reconcile-downloads",
        {"dry_run": False, "apply": True, "include_reviewed": True},
    )
    assert status_app == 200
    assert start_app["success"] is True
    assert start_app["job_id"].startswith("rec_")

    data_app = None
    for _ in range(100):
        st_poll, poll_res = _invoke_get(
            hub, f"/api/maintenance/reconcile-downloads/status?job_id={start_app['job_id']}"
        )
        assert st_poll == 200
        if poll_res.get("status") == "COMPLETED":
            data_app = poll_res.get("result")
            break
        time.sleep(0.05)

    assert data_app is not None, "Apply reconcile background job did not complete in time"
    assert data_app["ok"] is True
    assert data_app["applied"] is True
    assert data_app["csv_written"] is True
    assert data_app["fixed_count"] >= 2

    with open(checklist_csv, "r", encoding="utf-8") as fh:
        applied_rows = list(csv.DictReader(fh))
    assert applied_rows[0]["Front_Downloaded"] == "No"
    assert applied_rows[1]["Front_Downloaded"] == "Yes"


def test_templates_lookup_synthetic_parallel_preview_fallback(tmp_path, monkeypatch):
    import Core.database as db
    import launch_tabulas_hub as hub

    ref_dir = tmp_path / "Reference_Library"
    set_dir = ref_dir / "2025_Topps_Chrome"
    set_dir.mkdir(parents=True, exist_ok=True)

    # Player #10 has Base Front + Back, but NO Gold Refractor image
    _make_rgb_image(
        set_dir / "[2025_Topps_Chrome]_[Base]_[#10]_[Jane_Doe]_[TCDB50010]_F.jpg",
        (30, 60, 180),
    )
    _make_rgb_image(
        set_dir / "[2025_Topps_Chrome]_[Base]_[#10]_[Jane_Doe]_[TCDB50010]_B.jpg",
        (90, 90, 90),
    )
    # Two peer cards (#11, #12) DO have Gold Refractor Front images
    _make_rgb_image(
        set_dir / "[2025_Topps_Chrome]_[Gold_Refractor]_[#11]_[Peer_One]_[TCDB50011]_F.jpg",
        (220, 185, 40),
    )
    _make_rgb_image(
        set_dir / "[2025_Topps_Chrome]_[Gold_Refractor]_[#12]_[Peer_Two]_[TCDB50012]_F.jpg",
        (230, 190, 50),
    )

    monkeypatch.setattr(db, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(hub, "SET_LIBRARY_DIR", ref_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # 1. Exact Base lookup -> no synthetic preview
    st_base, res_base = _invoke_get(
        hub, "/api/templates/lookup?set=2025%20Topps%20Chrome&subset=Base&cardNumber=10"
    )
    assert st_base == 200
    assert res_base["match_kind"] == "exact_card"
    assert res_base["is_synthetic_preview"] is False
    assert res_base["synthetic_peer_count"] == 0

    # 2. Missing exact Gold Refractor for #10 -> triggers synthetic peer preview from Base #10 + 2 peers
    st_syn, res_syn = _invoke_get(
        hub, "/api/templates/lookup?set=2025%20Topps%20Chrome&subset=Gold%20Refractor&cardNumber=10"
    )
    assert st_syn == 200
    assert res_syn["is_synthetic_preview"] is True
    assert res_syn["synthetic_peer_count"] == 2
    assert res_syn["match_kind"] == "synthetic_preview"
    assert res_syn["front_data_url"].startswith("data:image/jpeg;base64,")
    raw_b64 = res_syn["front_data_url"].split(",", 1)[1]
    decoded = base64.b64decode(raw_b64)
    with Image.open(io.BytesIO(decoded)) as im:
        assert im.size == (80, 112)


def test_batches_endpoint_surfaces_batch_ingest_report(tmp_path, monkeypatch):
    import launch_tabulas_hub as hub

    batches_root = tmp_path / "Batches"
    b1 = batches_root / "Batch_2025_V2"
    b1.mkdir(parents=True, exist_ok=True)

    with open(b1 / "Batch_Inventory_Manifest.csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["SKU", "Set", "Subset_Parallel", "Card_Number", "Player", "OCR_Confidence", "Needs_Review"],
        )
        writer.writeheader()
        writer.writerow({
            "SKU": "1000001",
            "Set": "2025 Topps",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Test Player",
            "OCR_Confidence": "200",
            "Needs_Review": "False",
        })

    ingest_report = {
        "schema_version": 1,
        "batch_name": "Batch_2025_V2",
        "holder_counts": {"penny_sleeve": 3, "toploader": 1},
        "holder_badges": ["PS:3", "TL:1"],
        "orphan_count": 2,
        "orphans": [
            {"file": "scan_009.png", "path": str(b1 / "scan_009.png"), "reason": "unpaired trailing image"},
            {"file": "scan_011.jpg", "path": str(b1 / "scan_011.jpg"), "reason": "unpaired trailing image"},
        ],
    }
    (b1 / "batch_ingest_report.json").write_text(json.dumps(ingest_report), encoding="utf-8")

    # Second batch without an ingest report (legacy compatibility)
    b2 = batches_root / "Batch_Legacy"
    b2.mkdir(parents=True, exist_ok=True)
    with open(b2 / "Batch_Inventory_Manifest.csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["SKU", "OCR_Confidence", "Needs_Review"])
        writer.writeheader()
        writer.writerow({"SKU": "1000002", "OCR_Confidence": "195", "Needs_Review": "False"})

    monkeypatch.setattr(hub, "BATCHES_DIR", batches_root)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    st, payload = _invoke_get(hub, "/api/batches")
    assert st == 200
    assert isinstance(payload, list)
    by_name = {b["batchName"]: b for b in payload}
    assert "Batch_2025_V2" in by_name
    assert by_name["Batch_2025_V2"]["holder_badges"] == ["PS:3", "TL:1"]
    assert by_name["Batch_2025_V2"]["holderBadges"] == ["PS:3", "TL:1"]
    assert by_name["Batch_2025_V2"]["orphan_count"] == 2
    assert len(by_name["Batch_2025_V2"]["orphans"]) == 2
    assert by_name["Batch_2025_V2"]["ingest_report"]["batch_name"] == "Batch_2025_V2"

    assert by_name["Batch_Legacy"]["holder_badges"] == []
    assert by_name["Batch_Legacy"]["orphan_count"] == 0
    assert by_name["Batch_Legacy"]["orphans"] == []


def test_lanes_monitor_merges_foreground_and_background_tasks_with_proxy_and_cf_alert(monkeypatch):
    import cli
    import Core.maintenance_scheduler as ms
    import Core.scraper_engine as se
    import launch_tabulas_hub as hub

    ms.clear_background_task_registry()
    se.clear_cloudflare_action_required()

    bg_run_id = ms.register_background_task(
        task_id="neural_index_sync",
        job_type="neural_index_sync",
        title="Neural Embedding Cache & Visual Index Rebuild",
        icon="🧬",
        trigger="scheduled",
        detail="Embedding 120 new images...",
    )
    ms.update_background_task(bg_run_id, current=30, total=120, log_line="Processed 30/120 images")

    fake_lanes = {
        "slot_1": {
            "lane": "slot_1",
            "base_lane": "slot_1",
            "status": "PAUSED",
            "job_type": "tcdb_scrape",
            "title": "TCDB Image Scraper",
            "process_name": "TCDB Image Scraper",
            "percent": 42,
            "current_item": "Waiting for manual Cloudflare verification",
            "pause_reason": "Cloudflare challenge requires user attention",
            "proxy_profile": "wp1 (wg_ca) (127.0.0.1:8881)",
            "proxy_switch_count": 2,
            "cloudflare_captcha_needed": True,
            "cloudflare_captcha_ts": 1700001234.5,
            "cloudflare_captcha_reason": "Manual Cloudflare verification needed",
            "parallel_workers": [],
        }
    }

    inline_tid = hub._begin_inline_task("reconcile_downloads", "Reconcile Dry-Run", icon="🔁", detail="Scanning...")
    try:
        with mock.patch.object(cli, "get_all_lanes_state", return_value=fake_lanes), \
             mock.patch.object(cli, "PROCESS_LANES", {"slot_1": {"short_name": "Worker 1", "icon": "⚡"}}), \
             mock.patch.object(cli, "get_active_job_logs", return_value="[CLOUDFLARE_ACTION_REQUIRED] Manual check"), \
             mock.patch.object(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None):
            st, data = _invoke_get(hub, "/api/lanes")
    finally:
        hub._end_inline_task(inline_tid)
        ms.finish_background_task(bg_run_id, status="COMPLETED")
        ms.clear_background_task_registry()

    assert st == 200
    # Foreground CLI lane preserves proxy_profile & Cloudflare alert fields
    s1 = data["lanes"]["slot_1"]
    assert s1["proxy_profile"] == "wp1 (wg_ca) (127.0.0.1:8881)"
    assert s1["cloudflare_captcha_needed"] is True
    assert s1["cloudflare_captcha_ts"] == 1700001234.5

    # Top-level cloudflare_alert summary is populated
    assert data["cloudflare_alert"]["needed"] is True
    assert data["cloudflare_alert"]["ts"] == 1700001234.5
    assert data["cloudflare_alert"]["lane"] == "slot_1"
    assert data["cloudflare_alert"]["proxy_profile"] == "wp1 (wg_ca) (127.0.0.1:8881)"

    # Merged inline_tasks contains BOTH the foreground inline task and the background scheduled task
    by_id = {t.get("task_id"): t for t in data["inline_tasks"]}
    assert inline_tid in by_id and by_id[inline_tid]["is_background"] is False
    assert bg_run_id in by_id and by_id[bg_run_id]["is_background"] is True
    assert by_id[bg_run_id]["trigger"] == "scheduled"
    assert any("Processed 30/120 images" in ln for ln in (by_id[bg_run_id].get("logs") or []))

    # Unified active_processes includes CLI lane, inline task, and background task
    proc_ids = {p["id"] for p in data["active_processes"]}
    assert {"slot_1", inline_tid, bg_run_id}.issubset(proc_ids)


def test_devtools_refresh_and_stats_actions(tmp_path, monkeypatch):
    import Core.config as cfg
    import launch_tabulas_hub as hub

    cache_dir = tmp_path / "Cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "dinov2_neural_index.npz").write_bytes(b"0" * 1024)

    monkeypatch.setattr(cfg, "CACHE_DIR", cache_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    st1, r1 = _invoke_post(hub, "/api/devtools/action", {"action": "prototype_bank_stats"})
    assert st1 == 200 and r1["success"] is True and r1["prototype_count"] == 0

    st2, r2 = _invoke_post(hub, "/api/devtools/action", {"action": "refresh_template_cache"})
    assert st2 == 200 and r2["success"] is True

    st3, r3 = _invoke_post(hub, "/api/devtools/action", {"action": "neural_index_stats"})
    assert st3 == 200 and r3["success"] is True
    assert any(f["name"] == "dinov2_neural_index.npz" for f in r3["files"])


def test_lanes_cloudflare_alert_stable_while_paused_and_silent_on_user_pause_or_stop(tmp_path, monkeypatch):
    import cli
    import Core.maintenance_scheduler as ms
    import Core.scraper_engine as se
    import launch_tabulas_hub as hub

    ms.clear_background_task_registry()
    se.clear_cloudflare_action_required()

    # 1. Repeated /api/lanes polls while PAUSED on Cloudflare must return identical ts & alert_id
    #    even when updated_epoch advances on heartbeats and even when cloudflare_captcha_ts is 0.0.
    paused_cf_lane = {
        "slot_1": {
            "lane": "slot_1",
            "base_lane": "slot_1",
            "status": "PAUSED",
            "job_type": "tcdb_scrape",
            "title": "TCDB Image Scraper",
            "process_name": "TCDB Image Scraper",
            "start_epoch": 1700000000.0,
            "updated_epoch": 1700000100.0,
            "pause_reason": "Auto-paused: Cloudflare WAF challenge",
            "proxy_profile": "wp1 (wg_ca) (127.0.0.1:8881)",
            "cloudflare_captcha_needed": True,
            "cloudflare_captcha_ts": 0.0,
            "cloudflare_alert_id": "",
            "cloudflare_captcha_reason": "Manual Cloudflare verification required",
            "parallel_workers": [],
        }
    }

    with mock.patch.object(cli, "get_all_lanes_state", side_effect=lambda: json.loads(json.dumps(paused_cf_lane))), \
         mock.patch.object(cli, "PROCESS_LANES", {"slot_1": {"short_name": "Worker 1", "icon": "⚡"}}), \
         mock.patch.object(cli, "get_active_job_logs", return_value="[CLOUDFLARE_ACTION_REQUIRED] Manual check"), \
         mock.patch.object(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None):
        st1, d1 = _invoke_get(hub, "/api/lanes")
        paused_cf_lane["slot_1"]["updated_epoch"] = 1700000155.0
        st2, d2 = _invoke_get(hub, "/api/lanes")

    assert st1 == 200 and st2 == 200
    assert d1["cloudflare_alert"]["needed"] is True
    assert d2["cloudflare_alert"]["needed"] is True
    assert d1["cloudflare_alert"]["ts"] == 0.0
    assert d2["cloudflare_alert"]["ts"] == 0.0
    assert d1["cloudflare_alert"]["alert_id"] != ""
    assert d1["cloudflare_alert"]["alert_id"] == d2["cloudflare_alert"]["alert_id"]

    # 2. Routine user-initiated pause must return cloudflare_alert.needed == False,
    #    even if an older [CLOUDFLARE_ACTION_REQUIRED] line exists in the lane log.
    user_paused_lane = {
        "slot_1": {
            "lane": "slot_1",
            "base_lane": "slot_1",
            "status": "PAUSED",
            "job_type": "tcdb_scrape",
            "title": "TCDB Image Scraper",
            "process_name": "TCDB Image Scraper",
            "start_epoch": 1700000000.0,
            "updated_epoch": 1700000200.0,
            "pause_reason": "Paused by user — click Resume to continue",
            "cloudflare_captcha_needed": False,
            "cloudflare_captcha_ts": 0.0,
            "cloudflare_alert_id": "",
            "cloudflare_captcha_reason": "",
            "parallel_workers": [],
        }
    }
    with mock.patch.object(cli, "get_all_lanes_state", return_value=user_paused_lane), \
         mock.patch.object(cli, "PROCESS_LANES", {"slot_1": {"short_name": "Worker 1", "icon": "⚡"}}), \
         mock.patch.object(cli, "get_active_job_logs", return_value="[CLOUDFLARE_ACTION_REQUIRED] Earlier resolved block"), \
         mock.patch.object(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None):
        st_up, d_up = _invoke_get(hub, "/api/lanes")
    assert st_up == 200
    assert d_up["cloudflare_alert"]["needed"] is False
    assert d_up["lanes"]["slot_1"]["cloudflare_captcha_needed"] is False

    # 3. Stopped / finished lanes must NEVER emit cloudflare_alert.needed == True
    stopped_lane = {
        "slot_1": {
            "lane": "slot_1",
            "base_lane": "slot_1",
            "status": "STOPPED",
            "job_type": "tcdb_scrape",
            "title": "TCDB Image Scraper",
            "process_name": "TCDB Image Scraper",
            "cloudflare_captcha_needed": True,
            "cloudflare_captcha_ts": 1700001234.5,
            "cloudflare_alert_id": "cf_stale_1",
            "parallel_workers": [],
        }
    }
    with mock.patch.object(cli, "get_all_lanes_state", return_value=stopped_lane), \
         mock.patch.object(cli, "PROCESS_LANES", {"slot_1": {"short_name": "Worker 1", "icon": "⚡"}}), \
         mock.patch.object(cli, "get_active_job_logs", return_value="[CLOUDFLARE_ACTION_REQUIRED] Stale"), \
         mock.patch.object(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None):
        st_stop, d_stop = _invoke_get(hub, "/api/lanes")
    assert st_stop == 200
    assert d_stop["cloudflare_alert"]["needed"] is False
    assert d_stop["lanes"]["slot_1"]["cloudflare_captcha_needed"] is False

    # 4. cli.pause_active_job (user pause) never sets cloudflare_captcha_needed=True,
    #    and cli.stop_active_job clears a paused Cloudflare incident cleanly.
    logs_dir = tmp_path / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", logs_dir / "active_job.log")
    monkeypatch.setattr(cli, "ensure_directories", lambda: None)

    cli.write_job_state("RUNNING", "tcdb_scrape", "Test Scrape", current=1, total=10, pid=0, lane="slot_1")
    se.mark_cloudflare_action_required(reason="Stale global alert", emit_log=False)
    cli.pause_active_job(lane="slot_1", reason="Paused by user — click Resume to continue")
    st_after_user_pause = cli.get_active_job_state(lane="slot_1")
    assert st_after_user_pause["status"] == "PAUSED"
    assert st_after_user_pause["cloudflare_captcha_needed"] is False

    # Now simulate a real Cloudflare pause followed by explicit user stop
    cli.resume_active_job(lane="slot_1")
    cf_snap = se.mark_cloudflare_action_required(reason="Auto-paused: Cloudflare block", emit_log=False)
    cli.pause_active_job(lane="slot_1", reason="Auto-paused: Cloudflare block", cloudflare_pause=True)
    st_cf_paused = cli.get_active_job_state(lane="slot_1")
    assert st_cf_paused["cloudflare_captcha_needed"] is True
    assert st_cf_paused["cloudflare_captcha_ts"] == cf_snap["cloudflare_captcha_ts"]
    assert st_cf_paused["cloudflare_alert_id"] == cf_snap["cloudflare_alert_id"]

    cli.stop_active_job(lane="slot_1", wait_timeout=0.2)
    st_after_stop = cli.get_active_job_state(lane="slot_1")
    assert st_after_stop["status"] == "STOPPED"
    assert st_after_stop["cloudflare_captcha_needed"] is False
    assert st_after_stop["cloudflare_captcha_ts"] == 0.0
    assert st_after_stop["cloudflare_alert_id"] == ""
    assert se.get_cloudflare_alert_state()["cloudflare_captcha_needed"] is False


def test_inventory_set_name_normalization_and_maintenance_api(tmp_path, monkeypatch):
    import Core.database as db
    import launch_tabulas_hub as hub

    inv_csv = tmp_path / "Inventory.csv"
    rows = [
        {
            "SKU": "1000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps  Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Shohei Ohtani",
            "Team": "Dodgers",
            "Print Run": "",
            "Raw_Price": "5.00",
            "Rec_Sale_Price": "6.00",
        },
        {
            "SKU": "1000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps\u00a0\u00a0Baseball",
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Aaron Judge",
            "Team": "Yankees",
            "Print Run": "",
            "Raw_Price": "4.00",
            "Rec_Sale_Price": "5.00",
        },
        {
            "SKU": "1000003",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "3",
            "Player": "Bobby Witt Jr.",
            "Team": "Royals",
            "Print Run": "",
            "Raw_Price": "3.00",
            "Rec_Sale_Price": "4.00",
        },
    ]
    with open(inv_csv, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)
    with hub._MEM_CACHE_LOCK:
        hub._INV_MEM_CACHE["mtime"] = -1.0

    # 1. GET /api/inventory returns whitespace-normalized Set names
    st_get, inv_rows = _invoke_get(hub, "/api/inventory")
    assert st_get == 200
    assert len(inv_rows) == 3
    assert {r["Set"] for r in inv_rows} == {"2026 Topps Baseball"}

    # 2. Dry-run maintenance endpoint reports 2 rows needing cleanup without modifying disk
    st_dry, res_dry = _invoke_post(hub, "/api/maintenance/normalize-inventory-sets", {"dry_run": True})
    assert st_dry == 200
    assert res_dry["success"] is True
    assert res_dry["dry_run"] is True
    assert res_dry["applied"] is False
    assert res_dry["rows_changed"] == 2
    assert res_dry["unique_sets_before"] == 3
    assert res_dry["unique_sets_after"] == 1
    with open(inv_csv, "r", encoding="utf-8-sig") as fh:
        disk_before = list(csv.DictReader(fh))
    assert disk_before[0]["Set"] == "2026 Topps  Baseball"

    # 3. Apply cleanup atomically updates CSV while preserving SKUs and other columns
    st_app, res_app = _invoke_post(hub, "/api/maintenance/normalize-inventory-sets", {"dry_run": False})
    assert st_app == 200
    assert res_app["success"] is True
    assert res_app["applied"] is True
    assert res_app["rows_changed"] == 2
    with open(inv_csv, "r", encoding="utf-8-sig") as fh:
        disk_after = list(csv.DictReader(fh))
    assert [r["SKU"] for r in disk_after] == ["1000001", "1000002", "1000003"]
    assert [r["Set"] for r in disk_after] == ["2026 Topps Baseball"] * 3

    # 4. POST /api/inventory normalizes incoming multi-space Set names on save
    disk_after[0]["Set"] = "2026   Topps   Baseball"
    st_save, res_save = _invoke_post(hub, "/api/inventory", disk_after)
    assert st_save == 200
    assert res_save["success"] is True
    assert {r["Set"] for r in res_save["rows"]} == {"2026 Topps Baseball"}


def test_tcdb_directory_sid_matching_and_duplicate_sid_blocking_api(tmp_path, monkeypatch):
    import Core.scraper_engine as se
    import launch_tabulas_hub as hub

    dir_csv = tmp_path / "TCDB_Set_Directory.csv"
    trk_json = tmp_path / "tracked_sets.json"
    cart_json = tmp_path / "tcdb_set_cart.json"
    rel_json = tmp_path / "set_release_dates.json"
    set_chk_dir = tmp_path / "Set_Checklists"
    ref_dir = tmp_path / "Reference_Library"
    set_chk_dir.mkdir(parents=True, exist_ok=True)
    ref_dir.mkdir(parents=True, exist_ok=True)

    # Directory has "2025 Topps Allen & Ginter" with SID 563439 and a different URL slug
    dir_rows = [
        {
            "Sport": "Baseball",
            "Year": "2025",
            "Set_Name": "2025 Topps Allen & Ginter",
            "Manufacturer": "Topps",
            "Category": "Major Releases",
            "SID": "563439",
            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
            "Image_Pct": "95%",
            "Release_Date": "2025-11-01",
            "Release_Status": "",
        },
        {
            "Sport": "Baseball",
            "Year": "2026",
            "Set_Name": "2026 Topps Heritage",
            "Manufacturer": "Topps",
            "Category": "Major Releases",
            "SID": "600001",
            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/600001/2026-Topps-Heritage",
            "Image_Pct": "50%",
            "Release_Date": "2026-03-01",
            "Release_Status": "",
        },
    ]
    with open(dir_csv, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(dir_rows[0].keys()))
        w.writeheader()
        w.writerows(dir_rows)

    # Tracked sets has "2025 Topps Allen & Ginter Baseball" with SAME SID 563439 (different URL slug)
    trk_data = {
        "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-and-Ginter-Baseball": {
            "folder_name": "2025_Topps_Allen_and_Ginter_Baseball",
            "sport": "Baseball",
            "year": "2025",
            "manufacturer": "Topps",
            "checklist_source": "Auto",
            "last_scraped": "2026-10-15 12:00:00",
            "last_upgraded": "",
            "release_date": "2025-11-01",
            "release_status": "",
        }
    }
    trk_json.write_text(json.dumps(trk_data, indent=2), encoding="utf-8")
    cart_json.write_text("[]", encoding="utf-8")
    rel_json.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(hub, "MASTER_DIRECTORY_CSV_FILE", dir_csv)
    monkeypatch.setattr(hub, "TRACKING_FILE", trk_json)
    monkeypatch.setattr(hub, "SET_CART_JSON_FILE", cart_json)
    monkeypatch.setattr(se, "MASTER_DIRECTORY_FILE", dir_csv)
    monkeypatch.setattr(se, "TRACKING_FILE", trk_json)
    monkeypatch.setattr(se, "SET_CART_FILE", cart_json)
    monkeypatch.setattr(se, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(se, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)
    import Core.release_date_sync as rds
    monkeypatch.setattr(rds, "load_release_dates_store", lambda *_a, **_kw: {})
    with hub._MEM_CACHE_LOCK:
        hub._DIR_MEM_CACHE["mtime"] = -1.0

    # 1. GET /api/directory matches Allen & Ginter (SID 563439) as Downloaded/Tracked via SID, NOT Available
    st_dir, enriched_dir = _invoke_get(hub, "/api/directory")
    assert st_dir == 200
    ag_row = next(r for r in enriched_dir if r["SID"] == "563439")
    her_row = next(r for r in enriched_dir if r["SID"] == "600001")
    assert ag_row["Is_Tracked"] is True
    assert ag_row["Is_Downloaded"] is True
    assert ag_row["Status"] == "Downloaded"
    assert ag_row["Matched_By"] == "sid"
    assert her_row["Is_Tracked"] is False
    assert her_row["Status"] == "Available"

    # 2. GET /api/config/tracked-sets includes canonical SID
    st_trk, trk_list = _invoke_get(hub, "/api/config/tracked-sets")
    assert st_trk == 200
    assert len(trk_list) == 1
    assert trk_list[0]["SID"] == "563439"

    # 3. POST /api/config/set-cart blocks staging duplicate SID 563439 while accepting new SID 600001
    st_cart, cart_res = _invoke_post(
        hub,
        "/api/config/set-cart",
        [
            {
                "SID": "563439",
                "Set_Name": "2025 Topps Allen & Ginter",
                "Folder_Name": "2025_Topps_Allen_Ginter",
                "Sport": "Baseball",
                "Year": "2025",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
            },
            {
                "SID": "600001",
                "Set_Name": "2026 Topps Heritage",
                "Folder_Name": "2026_Topps_Heritage",
                "Sport": "Baseball",
                "Year": "2026",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/600001/2026-Topps-Heritage",
            },
        ],
    )
    assert st_cart == 200
    assert cart_res["success"] is True
    assert cart_res["skippedDuplicates"] == 1
    assert len(cart_res["cart"]) == 1
    assert cart_res["cart"][0]["SID"] == "600001"

    # 4. POST /api/config/set-cart commit skips duplicate SID 563439 and adds only 600001
    st_commit, commit_res = _invoke_post(
        hub,
        "/api/config/set-cart",
        {
            "action": "commit",
            "cart": [
                {
                    "SID": "563439",
                    "Folder_Name": "2025_Topps_Allen_Ginter",
                    "Sport": "Baseball",
                    "Year": "2025",
                    "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
                },
                {
                    "SID": "600001",
                    "Folder_Name": "2026_Topps_Heritage",
                    "Sport": "Baseball",
                    "Year": "2026",
                    "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/600001/2026-Topps-Heritage",
                },
            ],
        },
    )
    assert st_commit == 200
    assert commit_res["success"] is True
    assert commit_res["committedCount"] == 1
    assert commit_res["skippedDuplicates"] == 1
    assert len(commit_res["trackedSets"]) == 2

    # 5. POST /api/config/tracked-sets deduplicates duplicate SIDs and tolerates non-dict items (P0-2 guard)
    st_save_trk, save_trk_res = _invoke_post(
        hub,
        "/api/config/tracked-sets",
        [
            "invalid-non-dict-entry",
            {
                "Folder_Name": "2025_Topps_Allen_Ginter_Old",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-01-01 00:00:00",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/old-slug",
            },
            {
                "Folder_Name": "2025_Topps_Allen_and_Ginter_Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-10-15 12:00:00",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-and-Ginter-Baseball",
            },
        ],
    )
    assert st_save_trk == 200
    assert save_trk_res["success"] is True
    assert save_trk_res["removedDuplicates"] == 1
    assert len(save_trk_res["trackedSets"]) == 1
    assert save_trk_res["trackedSets"][0]["Last_Scraped"] == "2026-10-15 12:00:00"


def test_devtools_ast_audit_and_global_error_guard_regressions(monkeypatch):
    import launch_tabulas_hub as hub

    # 1. P0-1 regression: ast_audit must NOT raise UnboundLocalError for APP_DIR
    st_ast, res_ast = _invoke_post(hub, "/api/devtools/action", {"action": "ast_audit"})
    assert st_ast == 200
    assert res_ast["success"] is True
    results = res_ast.get("results") or []
    assert len(results) >= 20
    assert all(r.get("ok") is True for r in results), f"Failed AST audit entries: {[r for r in results if not r.get('ok')]}"
    checked_files = {r["file"] for r in results}
    assert "Core/tcdb_directory.py" in checked_files
    assert "Core/batch_processor.py" in checked_files

    # 2. P0-2 regression: unexpected exception inside do_GET returns HTTP 500 JSON cleanly instead of crashing
    monkeypatch.setattr(hub, "_get_cached_inventory_records", mock.MagicMock(side_effect=RuntimeError("boom-test")))
    st_err, res_err = _invoke_get(hub, "/api/inventory")
    assert st_err == 500
    assert res_err["success"] is False
    assert "boom-test" in res_err["error"]


def test_paused_lane_elapsed_timer_frozen_and_excludes_paused_duration_on_resume(tmp_path, monkeypatch):
    import cli
    import launch_tabulas_hub as hub

    logs_dir = tmp_path / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    clock = [1000.0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "DAILY_LOGS_ROOT", logs_dir / "Logs")
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", logs_dir / "active_job_terminal.log")
    monkeypatch.setattr(cli, "ensure_directories", lambda: logs_dir.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(cli, "get_live_scraper_monitor_meta", lambda: {})
    monkeypatch.setattr(cli, "clear_cloudflare_action_required", lambda: None)
    monkeypatch.setattr(hub, "_get_active_inline_tasks", lambda: [])

    # 1. Start running job at t=1000.0
    cli.write_job_state(
        "RUNNING",
        "scan_ingest",
        "Test Pause Timer Batch",
        current=2,
        total=10,
        current_item="Card 2 of 10",
        start_epoch=1000.0,
        pid=0,
        lane="slot_1",
    )

    # 2. Advance 20s while RUNNING -> active_elapsed_seconds == 20.0
    clock[0] = 1020.0
    st1, data1 = _invoke_get(hub, "/api/lanes")
    assert st1 == 200
    lane1 = data1["lanes"]["slot_1"]
    assert lane1["status"] == "RUNNING"
    assert lane1["active_elapsed_seconds"] == 20.0
    assert lane1["paused_at_epoch"] is None
    assert lane1["total_paused_seconds"] == 0.0

    # 3. Pause at t=1020.0 via POST /api/jobs/pause
    st_p, res_p = _invoke_post(hub, "/api/jobs/pause", {"lane": "slot_1", "reason": "User paused"})
    assert st_p == 200
    assert res_p["success"] is True
    lane_p = res_p["lanes"]["lanes"]["slot_1"]
    assert lane_p["status"] == "PAUSED"
    assert lane_p["paused_at_epoch"] == 1020.0
    assert lane_p["total_paused_seconds"] == 0.0
    assert lane_p["active_elapsed_seconds"] == 20.0

    # 4. Repeated GET /api/lanes polls at t=1080.0 and t=1140.0 keep active_elapsed_seconds completely frozen
    clock[0] = 1080.0
    st_poll1, data_poll1 = _invoke_get(hub, "/api/lanes")
    assert st_poll1 == 200
    assert data_poll1["lanes"]["slot_1"]["active_elapsed_seconds"] == 20.0
    assert data_poll1["lanes"]["slot_1"]["elapsed_seconds"] == 20.0
    assert data_poll1["lanes"]["slot_1"]["paused_at_epoch"] == 1020.0

    clock[0] = 1140.0
    # Re-calling pause while already paused must NOT overwrite paused_at_epoch
    cli.pause_active_job(lane="slot_1", reason="Still paused")
    st_poll2, data_poll2 = _invoke_get(hub, "/api/lanes")
    assert st_poll2 == 200
    assert data_poll2["lanes"]["slot_1"]["active_elapsed_seconds"] == 20.0
    assert data_poll2["lanes"]["slot_1"]["paused_at_epoch"] == 1020.0
    assert data_poll2["lanes"]["slot_1"]["total_paused_seconds"] == 0.0

    # 5. Resume at t=1140.0 (120s paused) -> total_paused_seconds == 120.0, active_elapsed stays 20.0
    st_r, res_r = _invoke_post(hub, "/api/jobs/resume", {"lane": "slot_1"})
    assert st_r == 200
    assert res_r["success"] is True
    lane_r = res_r["lanes"]["lanes"]["slot_1"]
    assert lane_r["status"] == "RUNNING"
    assert lane_r["paused_at_epoch"] is None
    assert lane_r["total_paused_seconds"] == 120.0
    assert lane_r["active_elapsed_seconds"] == 20.0

    # 6. Advance 10s after resume (t=1150.0) -> active_elapsed_seconds == 30.0 (excludes 120s pause)
    clock[0] = 1150.0
    st_after, data_after = _invoke_get(hub, "/api/lanes")
    assert st_after == 200
    lane_after = data_after["lanes"]["slot_1"]
    assert lane_after["active_elapsed_seconds"] == 30.0
    assert lane_after["elapsed_seconds"] == 30.0
    assert lane_after["total_paused_seconds"] == 120.0

    # 7. ETA calculation excludes paused duration: 3/10 items in 30s active -> ETA = 70.0s (not 350.0s)
    cli.write_job_state(
        "RUNNING",
        "scan_ingest",
        "Test Pause Timer Batch",
        current=3,
        total=10,
        current_item="Card 3 of 10",
        start_epoch=1000.0,
        pid=0,
        lane="slot_1",
    )
    st_eta, data_eta = _invoke_get(hub, "/api/lanes")
    assert st_eta == 200
    assert data_eta["lanes"]["slot_1"]["active_elapsed_seconds"] == 30.0
    assert data_eta["lanes"]["slot_1"]["eta_seconds"] == 70.0


def test_post_malformed_json_returns_400_and_empty_body_still_accepted(monkeypatch):
    import launch_tabulas_hub as hub

    cls = _make_fake_handler(hub)

    # 1. Non-empty malformed JSON -> HTTP 400 JSON
    bad_body = b"{invalid-json:"
    h_bad = cls()
    h_bad.path = "/api/sales/action"
    h_bad.headers = {"Content-Length": str(len(bad_body))}
    h_bad.rfile = io.BytesIO(bad_body)
    h_bad.do_POST()
    assert h_bad.responses == [(400, {"success": False, "error": "Invalid JSON body"})]

    # 2. Empty POST body (Content-Length: 0) still accepted cleanly as {}
    monkeypatch.setattr(hub, "_discover_incoming_scans", lambda force_refresh=False: [{"batchName": "B1"}])
    h_empty = cls()
    h_empty.path = "/api/incoming-scans/refresh"
    h_empty.headers = {"Content-Length": "0"}
    h_empty.rfile = io.BytesIO(b"")
    h_empty.do_POST()
    assert len(h_empty.responses) == 1
    assert h_empty.responses[0][0] == 200
    assert h_empty.responses[0][1]["success"] is True

    # 3. Whitespace-only body also accepted cleanly as {}
    h_ws = cls()
    h_ws.path = "/api/incoming-scans/refresh"
    ws_body = b"   \n\t  "
    h_ws.headers = {"Content-Length": str(len(ws_body))}
    h_ws.rfile = io.BytesIO(ws_body)
    h_ws.do_POST()
    assert len(h_ws.responses) == 1
    assert h_ws.responses[0][0] == 200
    assert h_ws.responses[0][1]["success"] is True


def test_sales_action_unknown_action_returns_400_and_no_dead_system_update():
    import cli
    import launch_tabulas_hub as hub

    status, res = _invoke_post(hub, "/api/sales/action", {"action": "totally_unknown_action"})
    assert status == 400
    assert res["success"] is False
    assert "Unknown sales action" in str(res.get("error") or "")

    assert "system_update" not in cli.JOB_TYPE_ICON_MAP
    assert "system_update" not in cli.JOB_TYPE_TO_LANE


def test_unified_updater_timeline_and_github_merge_api(monkeypatch):
    import launch_tabulas_hub as hub
    import updater
    from Core.app_version import APP_VERSION

    # 1. GET /api/updater/timeline (offline local CHANGELOG.json)
    st_tl, tl = _invoke_get(hub, "/api/updater/timeline?includeRemote=false")
    assert st_tl == 200
    assert tl["success"] is True
    assert tl["current_version"] == APP_VERSION
    assert isinstance(tl["releases"], list) and len(tl["releases"]) >= 1
    assert tl["releases"][0]["version"] == APP_VERSION
    assert tl["releases"][0]["is_current"] is True
    assert isinstance(tl.get("config"), dict)

    # 2. POST /api/updater/check-github merges mocked GitHub release into timeline (zero network calls)
    fake_remote_rel = {
        "version": "9.9.9",
        "tag_name": "v9.9.9",
        "date": "2026-12-05",
        "title": "Future Mock Release",
        "summary": "Mocked remote release summary",
        "notes": "### Features & Improvements\n- Added mock test capability",
        "sections": {"Features & Improvements": ["Added mock test capability"]},
        "source": "github",
        "html_url": "https://github.com/example/tabulas/releases/tag/v9.9.9",
        "prerelease": False,
        "zip_asset_api_url": "https://api.github.com/repos/example/tabulas/releases/assets/1",
        "zip_asset_name": "tabulas-v9.9.9.zip",
        "checksum_asset_api_url": "https://api.github.com/repos/example/tabulas/releases/assets/2",
    }
    monkeypatch.setattr(
        updater,
        "check_github_release",
        lambda cfg, cur_v: {
            "current_version": cur_v,
            "latest_version": "9.9.9",
            "tag_name": "v9.9.9",
            "release_name": "Future Mock Release",
            "update_available": True,
            "channel": cfg.get("channel", "beta"),
            "html_url": fake_remote_rel["html_url"],
            "zip_asset_api_url": fake_remote_rel["zip_asset_api_url"],
        },
    )
    monkeypatch.setattr(updater, "fetch_github_releases_list", lambda cfg, limit=20: [fake_remote_rel])

    st_gh, gh = _invoke_post(
        hub,
        "/api/updater/check-github",
        {"repo": "example/tabulas", "channel": "beta", "include_timeline": True},
    )
    assert st_gh == 200
    assert gh["success"] is True
    assert gh["update_available"] is True
    assert gh["latest_version"] == "9.9.9"
    versions_in_timeline = [r["version"] for r in gh["releases"]]
    assert "9.9.9" in versions_in_timeline
    assert APP_VERSION in versions_in_timeline


def test_release_date_sync_options_and_filter_era_payload_validation(monkeypatch):
    import Core.release_date_sync as rds
    import launch_tabulas_hub as hub

    # 1. GET /api/maintenance/release-dates/options
    st_opt, opts = _invoke_get(hub, "/api/maintenance/release-dates/options")
    assert st_opt == 200
    assert opts["success"] is True
    assert opts["modern_era_cutoff_year"] == 1952
    assert opts["on_demand_default_excluded"] is True
    assert opts["sport_era_min_year"]["Racing"] >= 1950

    # 2. Validation: invalid era_mode -> 400
    st_bad_era, bad_era = _invoke_post(
        hub,
        "/api/maintenance/release-dates/start",
        {"era_mode": "jurassic_era"},
    )
    assert st_bad_era == 400
    assert bad_era["success"] is False

    # 3. Validation: min_year > max_year -> 400
    st_bad_yr, bad_yr = _invoke_post(
        hub,
        "/api/maintenance/release-dates/start",
        {"min_year": 2025, "max_year": 2020},
    )
    assert st_bad_yr == 400
    assert bad_yr["success"] is False

    # 4. Valid filtered modern payload forwards cleanly (mocked job launcher — zero network)
    captured = {}

    def _fake_start_job(**kwargs):
        captured.clear()
        captured.update(kwargs)
        return {
            "status": "running",
            "running": True,
            "scope": kwargs.get("scope"),
            "era_mode": kwargs.get("era_mode"),
            "include_on_demand": kwargs.get("include_on_demand"),
            "total": 0,
            "processed": 0,
        }

    monkeypatch.setattr(rds, "get_release_date_sync_status", lambda: {"running": False, "status": "idle"})
    monkeypatch.setattr(rds, "start_release_date_sync_job", _fake_start_job)

    st_ok, res_ok = _invoke_post(
        hub,
        "/api/maintenance/release-dates/start",
        {
            "scope": "modern_directory",
            "era_mode": "modern",
            "sports": ["Baseball", "Basketball"],
            "manufacturers": ["Topps"],
            "release_types": ["Chrome / Hobby"],
            "min_year": 2020,
            "max_year": 2026,
        },
    )
    assert st_ok == 200
    assert res_ok["success"] is True
    assert captured["era_mode"] == "modern"
    assert captured["include_on_demand"] is False
    assert captured["sports"] == ["Baseball", "Basketball"]
    assert captured["manufacturers"] == ["Topps"]
    assert captured["release_types"] == ["Chrome / Hobby"]
    assert captured["min_year"] == 2020
    assert captured["max_year"] == 2026

    # 5. Dedicated Pre-1952 Vintage Era payload forwards era_mode="pre_1952_vintage"
    st_vin, res_vin = _invoke_post(
        hub,
        "/api/maintenance/release-dates/start",
        {
            "scope": "all",
            "vintage_pre_1952": True,
            "min_year": 1933,
            "max_year": 1951,
            "sports": ["Baseball"],
        },
    )
    assert st_vin == 200
    assert res_vin["success"] is True
    assert captured["era_mode"] == "pre_1952_vintage"
    assert captured["min_year"] == 1933
    assert captured["max_year"] == 1951


def test_orphan_pairing_endpoints_list_preview_and_atomic_pair(tmp_path, monkeypatch):
    import launch_tabulas_hub as hub

    in_root = tmp_path / "Incoming_Scans"
    batches_root = tmp_path / "Batches"
    batch_dir = in_root / "Batch_Orphan_API"
    batch_dir.mkdir(parents=True, exist_ok=True)
    batches_root.mkdir(parents=True, exist_ok=True)

    _make_rgb_image(batch_dir / "scan_0001.png", (30, 140, 210), size=(64, 90))
    _make_rgb_image(batch_dir / "scan_0004.png", (180, 90, 40), size=(64, 90))
    _make_rgb_image(batch_dir / "loose_front_scan.png", (60, 190, 120), size=(64, 90))

    monkeypatch.setattr(hub, "INPUT_PATH", in_root)
    monkeypatch.setattr(hub, "BATCHES_DIR", batches_root)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # 1. GET /api/batches/orphans?batch=...
    st_list, data_list = _invoke_get(hub, "/api/batches/orphans?batch=Batch_Orphan_API")
    assert st_list == 200
    assert data_list["success"] is True
    assert data_list["orphan_count"] == 3
    assert data_list["recommended_pattern"] == "scan_$(nnnn)"
    names = {o["filename"] for o in data_list["orphans"]}
    assert names == {"scan_0001.png", "scan_0004.png", "loose_front_scan.png"}
    assert all("/api/batches/orphan-image?" in o["preview_url"] for o in data_list["orphans"])

    # 2. Path traversal blocked on both /api/batches/orphans and /api/batches/orphan-image
    st_trav, _ = _invoke_get(hub, "/api/batches/orphans?batch=../escape")
    assert st_trav == 400
    st_img_trav, _ = _invoke_get(hub, "/api/batches/orphan-image?batch=Batch_Orphan_API&file=../secret.png")
    assert st_img_trav == 404

    # 3. Valid /api/batches/orphan-image serves PNG bytes
    cls = _make_fake_handler(hub)
    served = {}

    class _StaticCapturingHandler(cls):
        def _serve_static_file(self, file_path, root_dir=None):
            served["path"] = Path(file_path)
            served["bytes"] = Path(file_path).read_bytes()

    h_img = _StaticCapturingHandler()
    h_img.path = "/api/batches/orphan-image?batch=Batch_Orphan_API&file=scan_0001.png"
    h_img.do_GET()
    assert served["path"].name == "scan_0001.png"
    assert len(served["bytes"]) > 0

    # 4. POST /api/batches/pair-orphans pairs Front+Back and marks Front-only atomically
    st_pair, res_pair = _invoke_post(
        hub,
        "/api/batches/pair-orphans",
        {
            "batchName": "Batch_Orphan_API",
            "pairs": [{"front": "scan_0001.png", "back": "scan_0004.png"}],
            "front_only": ["loose_front_scan.png"],
        },
    )
    assert st_pair == 200
    assert res_pair["success"] is True
    assert len(res_pair["paired_units"]) == 1
    assert len(res_pair["front_only_units"]) == 1
    assert res_pair["remaining_orphan_count"] == 0
    assert (batch_dir / "paired_0001_F.png").exists()
    assert (batch_dir / "paired_0001_B.png").exists()
    assert (batch_dir / "paired_0002_FRONT_ONLY.png").exists()

    report_data = json.loads((batch_dir / "batch_ingest_report.json").read_text(encoding="utf-8"))
    assert report_data["orphan_count"] == 0
    assert report_data["orphans"] == []
    assert len(report_data["manual_pairings"]) == 2


def test_sprint15_grading_endpoints_save_only_auto_inner_crop_revert_and_mirror_rotate(tmp_path, monkeypatch):
    """Covers Sprint 1.5 grading endpoints:
      - POST /api/grading/flag-error (holder_edge_false_positive, no auto-reprocess)
      - POST /api/grading/update-geometry (reprocess=False default vs True)
      - POST /api/grading/auto-inner-box (strictly inside outer box, never mutates outer)
      - POST /api/grading/apply-uniform-crop & POST /api/grading/revert-raw-image
      - POST /api/grading/micro-rotate-image (mirror_opposite_side=True vs False)
    """
    import importlib
    import numpy as np
    import pandas as pd
    from PIL import Image

    base_dir = tmp_path / "base"
    set_lib = tmp_path / "set_lib"
    archive_dir = tmp_path / "archive"
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache").mkdir(parents=True, exist_ok=True)
    set_name = "2024 Topps Allen Ginter"

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as ideskew
    import Core.vision_grader as vg
    importlib.reload(cfg)
    importlib.reload(db)
    importlib.reload(vg)
    importlib.reload(ideskew)
    cfg.ensure_directories()

    rev_dir = cfg.REVIEWED_CARDS_DIR / cfg.sanitize_filename_part(set_name)
    rev_dir.mkdir(parents=True, exist_ok=True)

    import launch_tabulas_hub as hub
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # Create synthetic card-on-scanner-bed images with clear outer border + inner artwork frame
    def _make_card_scan(path: Path, inner_rgb: tuple[int, int, int]):
        arr = np.full((600, 440, 3), 236, dtype=np.uint8)
        arr[60:540, 60:380] = (248, 245, 238)
        arr[60:64, 60:380] = (45, 45, 50)
        arr[536:540, 60:380] = (45, 45, 50)
        arr[60:540, 60:64] = (45, 45, 50)
        arr[60:540, 376:380] = (45, 45, 50)
        arr[104:496, 96:344] = inner_rgb
        Image.fromarray(arr, mode="RGB").save(path, format="PNG")

    sku = "1009915"
    f_path = rev_dir / f"{sku}_F.png"
    b_path = rev_dir / f"{sku}_B.png"
    _make_card_scan(f_path, (35, 95, 165))
    _make_card_scan(b_path, (130, 80, 55))
    orig_front_bytes = f_path.read_bytes()
    orig_back_bytes = b_path.read_bytes()

    inv_row = {col: "" for col in cfg.INVENTORY_COLUMNS}
    inv_row.update({
        "SKU": sku,
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Set": set_name,
        "Subset": "Mini",
        "Card Number": "101",
        "Player": "Test Player",
        "Front_File": f_path.name,
        "Back_File": b_path.name,
        "Est_PSA": "9",
        "Est_BGS": "9.0",
        "Sub_Centering": "9.0",
        "Sub_Corners": "9.0",
        "Sub_Edges": "9.0",
        "Sub_Surface": "9.0",
    })
    db.save_inventory_df(pd.DataFrame([inv_row]))

    # Seed initial diagnostics
    st_insp, res_insp = _invoke_post(hub, "/api/grading/inspect-card", {
        "targetType": "inventory",
        "sku": sku,
    })
    assert st_insp == 200 and res_insp["success"] is True

    # 1. POST /api/grading/flag-error with holder_edge_false_positive must NOT trigger full estimate_card_pregrade
    pregrade_calls = {"n": 0}
    real_est = vg.estimate_card_pregrade

    def _spy_est(*a, **kw):
        pregrade_calls["n"] += 1
        return real_est(*a, **kw)

    monkeypatch.setattr(vg, "estimate_card_pregrade", _spy_est)
    st_flag, res_flag = _invoke_post(hub, "/api/grading/flag-error", {
        "targetType": "inventory",
        "sku": sku,
        "errorType": "holder_edge_false_positive",
        "side": "Front",
        "notes": "Semi-rigid weld seam",
    })
    assert st_flag == 200 and res_flag["success"] is True
    assert res_flag.get("reprocessed") is False
    assert pregrade_calls["n"] == 0

    # 2. POST /api/grading/update-geometry defaults to save-only (reprocess=False)
    st_geom, res_geom = _invoke_post(hub, "/api/grading/update-geometry", {
        "targetType": "inventory",
        "sku": sku,
        "side": "Front",
        "outer_card_rect": [0.1364, 0.10, 0.7273, 0.80],
        "inner_frame_rect": [0.2182, 0.1733, 0.5636, 0.6533],
    })
    assert st_geom == 200 and res_geom["success"] is True
    assert res_geom.get("reprocessed") is False
    assert pregrade_calls["n"] == 0

    # 3. POST /api/grading/auto-inner-box places inner strictly inside saved outer without mutating outer
    saved_outer = [0.1364, 0.10, 0.7273, 0.80]
    st_ib, res_ib = _invoke_post(hub, "/api/grading/auto-inner-box", {
        "targetType": "inventory",
        "sku": sku,
        "side": "Front",
        "outer_card_rect": saved_outer,
        "card_size": "standard",
        "save": True,
    })
    assert st_ib == 200 and res_ib["success"] is True
    assert res_ib["outer_card_rect"] == saved_outer
    ib = res_ib["inner_design_rect"]
    assert len(ib) == 4
    assert ib[0] >= saved_outer[0] and ib[1] >= saved_outer[1]
    assert ib[0] + ib[2] <= saved_outer[0] + saved_outer[2] + 1e-4
    assert ib[1] + ib[3] <= saved_outer[1] + saved_outer[3] + 1e-4
    assert pregrade_calls["n"] == 0

    # 4. POST /api/grading/apply-uniform-crop + POST /api/grading/revert-raw-image
    st_crop, res_crop = _invoke_post(hub, "/api/grading/apply-uniform-crop", {
        "targetType": "inventory",
        "sku": sku,
        "side": "Both",
        "card_size": "standard",
    })
    assert st_crop == 200 and res_crop["success"] is True
    assert res_crop["has_raw_original"] is True
    assert isinstance(res_crop.get("imageCacheBust"), int)
    assert f_path.read_bytes() != orig_front_bytes

    st_rev, res_rev = _invoke_post(hub, "/api/grading/revert-raw-image", {
        "targetType": "inventory",
        "sku": sku,
        "side": "Both",
    })
    assert st_rev == 200 and res_rev["success"] is True
    assert res_rev["has_raw_original"] is True
    assert f_path.read_bytes() == orig_front_bytes
    assert b_path.read_bytes() == orig_back_bytes

    # 5. POST /api/grading/micro-rotate-image with mirror_opposite_side=True rotates Front +5.5 & Back -5.5
    st_rot, res_rot = _invoke_post(hub, "/api/grading/micro-rotate-image", {
        "targetType": "inventory",
        "sku": sku,
        "side": "Front",
        "angle_deg": 5.5,
        "mirror_opposite_side": True,
    })
    assert st_rot == 200 and res_rot["success"] is True
    assert res_rot["mirrored"] is True
    assert res_rot["mirroredSide"] == "Back"
    assert abs(float(res_rot["mirroredAngleDeg"]) - (-5.5)) <= 0.05
    assert isinstance(res_rot.get("frontCacheBust"), int) and isinstance(res_rot.get("backCacheBust"), int)
    assert f_path.read_bytes() != orig_front_bytes
    assert b_path.read_bytes() != orig_back_bytes

    # 6. Independent rotation (mirror_opposite_side=False) rotates Front only, leaving Back untouched
    back_before_indep = b_path.read_bytes()
    st_ind, res_ind = _invoke_post(hub, "/api/grading/micro-rotate-image", {
        "targetType": "inventory",
        "sku": sku,
        "side": "Front",
        "angle_deg": -2.0,
        "mirror_opposite_side": False,
    })
    assert st_ind == 200 and res_ind["success"] is True
    assert res_ind["mirrored"] is False
    assert b_path.read_bytes() == back_before_indep


def test_notifications_toast_only_routing_and_error_warning_override(tmp_path, monkeypatch):
    """Routine toast_only notifications archive in history while bypassing unread inbox;
    errors & warnings always override toast_only and route into the inbox."""
    import Core.config as cfg
    import launch_tabulas_hub as hub

    notif_csv = tmp_path / "Notifications_History.csv"
    monkeypatch.setattr(cfg, "NOTIFICATIONS_HISTORY_CSV", notif_csv)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    # 1. Routine edit toast_only=True -> archived in history, excluded from inbox notifications
    st1, r1 = _invoke_post(hub, "/api/notifications", {
        "Category": "Grading",
        "Title": "Centering Saved (Front)",
        "Message": "Saved centering box.",
        "Severity": "success",
        "toast_only": True,
    })
    assert st1 == 200 and r1["success"] is True
    assert r1["notification"]["Toast_Only"] == "True"
    assert r1["notification"]["Inbox"] == "False"

    # 2. Error with toast_only=True -> forced into Inbox
    st2, r2 = _invoke_post(hub, "/api/notifications", {
        "Category": "System",
        "Title": "Save Failed",
        "Message": "Disk write failed.",
        "Severity": "error",
        "toast_only": True,
    })
    assert st2 == 200 and r2["success"] is True
    assert r2["notification"]["Toast_Only"] == "False"
    assert r2["notification"]["Inbox"] == "True"

    # 3. Warning with toast_only=True -> forced into Inbox
    st3, r3 = _invoke_post(hub, "/api/notifications", {
        "Category": "Scraper",
        "Title": "Cloudflare Prompt",
        "Message": "Verify challenge.",
        "Severity": "warning",
        "toast_only": True,
    })
    assert st3 == 200 and r3["success"] is True
    assert r3["notification"]["Toast_Only"] == "False"
    assert r3["notification"]["Inbox"] == "True"

    # 4. GET /api/notifications returns only the 2 inbox items in `notifications` and all 3 in `history`
    st_get, data_get = _invoke_get(hub, "/api/notifications")
    assert st_get == 200
    assert len(data_get["notifications"]) == 2
    assert len(data_get["history"]) == 3
    inbox_titles = {n["Title"] for n in data_get["notifications"]}
    assert inbox_titles == {"Save Failed", "Cloudflare Prompt"}
    hist_titles = {n["Title"] for n in data_get["history"]}
    assert hist_titles == {"Centering Saved (Front)", "Save Failed", "Cloudflare Prompt"}






# ==============================================================================
# SPRINT 2 API REGRESSION TESTS (Graded Cards, Update Images, Labels, Orphans)
# ==============================================================================
def _make_png_b64(rgb: tuple[int, int, int], size: tuple[int, int] = (90, 126)) -> str:
    arr = np.full((size[1], size[0], 3), rgb, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def test_sprint2_graded_settings_and_lookup_cert_api(tmp_path, monkeypatch):
    import Core.config as cfg
    import Core.graded_cards as gc_mod
    import launch_tabulas_hub as hub

    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "Data")
    monkeypatch.setattr(cfg, "LOGS_DIR", tmp_path / "Logs")
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    st_p, res_p = _invoke_post(hub, "/api/graded/settings", {"psa_api_token": "secret_psa_token_123456"})
    assert st_p == 200 and res_p["success"] is True
    assert res_p["settings"]["has_psa_api_token"] is True
    assert "secret_psa_token_123456" not in str(res_p["settings"])

    st_g, res_g = _invoke_get(hub, "/api/graded/settings")
    assert st_g == 200 and res_g["settings"]["has_psa_api_token"] is True
    assert "secret_psa_token_123456" not in str(res_g["settings"])

    captured = {}

    def _fake_lookup(company: str, cert_number: str, api_token: str = "", **_kw):
        captured["company"] = company
        captured["cert_number"] = cert_number
        captured["api_token"] = api_token
        return {
            "success": True,
            "company": "PSA",
            "cert_number": cert_number,
            "grade": "10",
            "player": "Shohei Ohtani",
            "cert_url": f"https://www.psacard.com/cert/{cert_number}",
            "verified": True,
            "error": "",
        }

    monkeypatch.setattr(gc_mod, "lookup_graded_cert", _fake_lookup)
    st_l, res_l = _invoke_post(hub, "/api/graded/lookup-cert", {"company": "PSA", "certNumber": "84729103"})
    assert st_l == 200 and res_l["success"] is True
    assert res_l["grade"] == "10"
    assert captured["api_token"] == "secret_psa_token_123456"


def test_sprint2_update_images_and_grading_info_endpoints(tmp_path, monkeypatch):
    import Core.config as cfg
    import Core.database as db
    import Core.vision_grader as vg
    import launch_tabulas_hub as hub
    import pandas as pd

    inv_dir = tmp_path / "Data" / "Inventory_Management"
    inv_csv = inv_dir / "Inventory.csv"
    reviewed_dir = tmp_path / "_My_Collection"
    diag_dir = tmp_path / "Cache" / "Grading_Diagnostics"
    inv_dir.mkdir(parents=True, exist_ok=True)
    reviewed_dir.mkdir(parents=True, exist_ok=True)
    diag_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(db, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(cfg, "CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    set_dir = reviewed_dir / "2025_Topps_Test"
    _make_rgb_image(set_dir / "[2025_Topps_Test]_[Base]_[#1]_[Test_Player]_[1000001]_F.png", (20, 40, 60))
    _make_rgb_image(set_dir / "[2025_Topps_Test]_[Base]_[#1]_[Test_Player]_[1000001]_B.png", (60, 40, 20))

    df = pd.DataFrame([{
        "SKU": "1000001",
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Set": "2025 Topps Test",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Test Player",
        "Team": "Tigers",
        "Front_File": "[2025_Topps_Test]_[Base]_[#1]_[Test_Player]_[1000001]_F.png",
        "Back_File": "[2025_Topps_Test]_[Base]_[#1]_[Test_Player]_[1000001]_B.png",
        "Corners_File": "",
        "Label_Printed": "False",
    }])
    db.save_inventory_df(df)

    corner_calls = []
    grade_calls = []

    def _fake_corners(f_im, b_im, **_kw):
        corner_calls.append(True)
        return Image.fromarray(np.full((60, 60, 3), (120, 120, 120), dtype=np.uint8))

    def _fake_pregrade(f_im, b_im, **_kw):
        grade_calls.append(True)
        return {
            "Centering_LR": "51/49",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Est_Grade": "PSA 10",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Grading_Notes": "Auto re-graded",
        }

    monkeypatch.setattr(vg, "build_corners_inspection_sheet", _fake_corners)
    monkeypatch.setattr(vg, "estimate_card_pregrade", _fake_pregrade)

    # 1. Raw card update-images triggers corner sheet + re-grade
    st_u1, res_u1 = _invoke_post(hub, "/api/inventory/update-images", {
        "sku": "1000001",
        "frontBase64": _make_png_b64((200, 10, 10)),
        "frontFileName": "new_front.png",
    })
    assert st_u1 == 200 and res_u1["success"] is True
    assert res_u1["is_graded"] is False
    assert res_u1["skipped_grading"] is False
    assert len(corner_calls) == 1 and len(grade_calls) == 1
    assert res_u1["card"]["Est_PSA"] == "10"

    # 2. Convert to Graded Slab via /api/inventory/grading-info
    st_g1, res_g1 = _invoke_post(hub, "/api/inventory/grading-info", {
        "sku": "1000001",
        "company": "PSA",
        "grade": "10",
        "certNumber": "99887766",
        "slabVerified": True,
    })
    assert st_g1 == 200 and res_g1["success"] is True
    assert res_g1["card"]["Is_Graded"] == "True"
    assert res_g1["card"]["Skip_Label"] == "True"
    assert res_g1["card"]["Grading_Company"] == "PSA"
    assert res_g1["card"]["Graded_Grade"] == "10"
    assert res_g1["card"]["Est_PSA"] == ""

    # 3. Updating images on a Graded SKU skips corner imaging and raw pre-grading
    st_u2, res_u2 = _invoke_post(hub, "/api/inventory/update-images", {
        "sku": "1000001",
        "backBase64": _make_png_b64((10, 200, 10)),
        "backFileName": "slab_back.png",
    })
    assert st_u2 == 200 and res_u2["success"] is True
    assert res_u2["is_graded"] is True
    assert res_u2["skipped_grading"] is True
    assert res_u2["skipped_corner_imaging"] is True
    assert len(corner_calls) == 1 and len(grade_calls) == 1


def test_sprint2_card_level_separation_and_label_exclusion(tmp_path, monkeypatch):
    import Core.database as db
    import Core.label_engine as le
    import launch_tabulas_hub as hub
    import pandas as pd

    inv_dir = tmp_path / "Data" / "Inventory_Management"
    inv_csv = inv_dir / "Inventory.csv"
    labels_dir = inv_dir / "Labels"
    inv_dir.mkdir(parents=True, exist_ok=True)
    labels_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(db, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", tmp_path / "_My_Collection")
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(hub, "LABELS_OUTPUT_DIR", labels_dir)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    df = pd.DataFrame([
        {"SKU": "1000001", "Set": "2025 Topps", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Label_Printed": "False", "Is_Graded": "False"},
        {"SKU": "1000002", "Set": "2025 Topps", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Label_Printed": "False", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10", "Cert_Number": "11111111", "Skip_Label": "True"},
        {"SKU": "1000003", "Set": "2025 Topps", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Label_Printed": "False", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "9", "Cert_Number": "22222222", "Skip_Label": "True"},
        {"SKU": "1000004", "Set": "2025 Topps", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Label_Printed": "False", "Is_Graded": "True", "Grading_Company": "BGS", "Graded_Grade": "9.5", "Cert_Number": "33333333", "Skip_Label": "True"},
    ])
    db.save_inventory_df(df)

    # 1. GET /api/inventory/card-level separates Raw + PSA 10 + PSA 9 + BGS 9.5 into 4 distinct rows
    st_cl, res_cl = _invoke_get(hub, "/api/inventory/card-level")
    assert st_cl == 200
    assert res_cl["totalUniqueCards"] == 4
    badges = {(r.get("Is_Graded"), r.get("Grading_Company"), r.get("Graded_Grade")) for r in res_cl["rows"]}
    assert ("False", "", "") in badges
    assert ("True", "PSA", "10") in badges
    assert ("True", "PSA", "9") in badges
    assert ("True", "BGS", "9.5") in badges

    # 2. POST /api/labels/generate excludes graded cards by default
    printed_capture = []

    def _fake_gen_pdf(target_df, **_kw):
        skus = target_df["SKU"].astype(str).tolist()
        printed_capture.append(skus)
        out_p = labels_dir / "mock_labels.pdf"
        out_p.write_bytes(b"%PDF-1.4\n")
        return {"output_pdf_path": str(out_p), "cards_printed": len(skus), "pages_rendered": 1, "printed_skus": skus}

    monkeypatch.setattr(le, "generate_labels_pdf", _fake_gen_pdf)

    st_lb1, res_lb1 = _invoke_post(hub, "/api/labels/generate", {"mode": "production", "reprintMode": "unprinted_only", "markPrinted": False})
    assert st_lb1 == 200 and res_lb1["success"] is True
    assert res_lb1["skippedGradedCount"] == 3
    assert res_lb1["printedSkus"] == ["1000001"]

    # 3. Opt-in includeGraded=True includes all 4
    st_lb2, res_lb2 = _invoke_post(hub, "/api/labels/generate", {"mode": "production", "reprintMode": "unprinted_only", "includeGraded": True})
    assert st_lb2 == 200 and res_lb2["success"] is True
    assert res_lb2["skippedGradedCount"] == 0
    assert len(res_lb2["printedSkus"]) == 4


def test_sprint2_flip_orphan_side_api_with_paperstream_fb(tmp_path, monkeypatch):
    import launch_tabulas_hub as hub

    in_root = tmp_path / "Incoming_Scans"
    b_root = tmp_path / "Batches"
    batch_dir = in_root / "PS_Batch_01"
    batch_dir.mkdir(parents=True, exist_ok=True)
    b_root.mkdir(parents=True, exist_ok=True)

    _make_rgb_image(batch_dir / "PS_0001_F.png", (20, 80, 140))
    _make_rgb_image(batch_dir / "PS_0001_B.png", (140, 80, 20))
    _make_rgb_image(batch_dir / "PS_0003_F.png", (90, 90, 90))  # orphan front

    monkeypatch.setattr(hub, "INPUT_PATH", in_root)
    monkeypatch.setattr(hub, "BATCHES_DIR", b_root)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    st_get, res_get = _invoke_get(hub, "/api/batches/orphans?batch=PS_Batch_01")
    assert st_get == 200
    assert res_get["orphan_count"] == 1
    assert res_get["orphans"][0]["filename"] == "PS_0003_F.png"
    assert res_get["orphans"][0]["side_hint"] == "front"

    st_flip, res_flip = _invoke_post(hub, "/api/batches/flip-orphan-side", {
        "batchName": "PS_Batch_01",
        "filename": "PS_0003_F.png",
    })
    assert st_flip == 200 and res_flip["success"] is True
    assert res_flip["side_hint"] == "back"
    assert res_flip["orphans"][0]["side_hint"] == "back"


def test_sprint3_values_comps_api_end_to_end(tmp_path, monkeypatch):
    import pandas as pd
    import Core.config as cfg
    import Core.database as db
    import Core.sales_engine as se
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    inv_dir = data_dir / "Inventory_Management"
    inv_dir.mkdir(parents=True, exist_ok=True)
    inv_csv = inv_dir / "Inventory.csv"

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)

    rows = [
        {
            "SKU": "2000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2025 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Est_Grade": "PSA 9",
            "Raw_Price": "4.50",
            "Est_Graded_PSA": "28.00",
            "Est_Graded_BGS": "24.00",
            "Valuation_Source": "SportsCardsPro",
            "Front_File": "2000001_F.png",
            "Back_File": "2000001_B.png",
            "Corners_File": "2000001_C.png",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
            "Cert_Number": "",
        },
        {
            "SKU": "2000002",
            "Status": "In Stock",
            "Hold_Tag": "Personal Collection",
            "Set": "2025 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Est_Grade": "PSA 10",
            "Raw_Price": "4.50",
            "Est_Graded_PSA": "95.00",
            "Est_Graded_BGS": "72.00",
            "Valuation_Source": "SportsCardsPro",
            "Front_File": "2000002_F.png",
            "Back_File": "2000002_B.png",
            "Corners_File": "",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "Cert_Number": "88776655",
        },
    ]
    db.save_inventory_df(pd.DataFrame(rows))

    # 1. GET /api/values-comps/list
    st_list, res_list = _invoke_get(hub, "/api/values-comps/list?search=judge")
    assert st_list == 200 and res_list["success"] is True
    assert res_list["total"] == 1
    card_row = res_list["rows"][0]
    assert card_row["copy_count"] == 2
    assert card_row["highest_sku"] == "2000002"
    assert card_row["highest_value"] == 95.0
    ck = card_row["card_key"]

    # 2. GET /api/values-comps/detail
    st_det, res_det = _invoke_get(hub, f"/api/values-comps/detail?card_key={ck}")
    assert st_det == 200 and res_det["success"] is True
    detail = res_det["detail"]
    assert len(detail["copies"]) == 2
    assert detail["copies"][0]["sku"] == "2000002"  # highest copy first
    assert detail["copies"][1]["front_url"].endswith("2000001_F.png")
    assert detail["copies"][1]["back_url"].endswith("2000001_B.png")
    assert detail["copies"][1]["corners_url"].endswith("2000001_C.png")
    assert len(detail["comp_sources"]) >= 6
    assert all(s.get("search_url") for s in detail["comp_sources"])

    # 3. POST /api/values-comps/manual-value (set + clear)
    st_m1, res_m1 = _invoke_post(hub, "/api/values-comps/manual-value", {
        "sku": "2000001",
        "card_key": ck,
        "action": "set",
        "amount": 12.50,
        "grade_context": "raw",
        "note": "Card show offer",
    })
    assert st_m1 == 200 and res_m1["success"] is True
    cp1 = next(c for c in res_m1["detail"]["copies"] if c["sku"] == "2000001")
    assert cp1["active_value"] == 12.5
    assert cp1["value_source"] == "Manual Entry"

    st_m2, res_m2 = _invoke_post(hub, "/api/values-comps/manual-value", {
        "sku": "2000001",
        "card_key": ck,
        "action": "clear",
    })
    assert st_m2 == 200 and res_m2["success"] is True

    # 4. POST /api/values-comps/set-comp (set + clear)
    st_c1, res_c1 = _invoke_post(hub, "/api/values-comps/set-comp", {
        "sku": "2000001",
        "card_key": ck,
        "action": "set",
        "comp_spec": {
            "set_name": "2024 Topps Series 1",
            "subset": "Base",
            "card_number": "99",
            "player": "Aaron Judge",
            "comp_value": 20.0,
            "multiplier": 0.5,
            "note": "Prior year base comp",
        },
    })
    assert st_c1 == 200 and res_c1["success"] is True
    cp1_c = next(c for c in res_c1["detail"]["copies"] if c["sku"] == "2000001")
    assert cp1_c["active_value"] == 10.0
    assert cp1_c["value_kind"] == "comp"

    st_c2, res_c2 = _invoke_post(hub, "/api/values-comps/set-comp", {
        "sku": "2000001",
        "card_key": ck,
        "action": "clear",
    })
    assert st_c2 == 200 and res_c2["success"] is True

    # 5. POST /api/values-comps/refresh (mocked offline)
    monkeypatch.setattr(se, "refresh_single_card_valuation", lambda card, **_kw: {
        "raw_value": 6.25,
        "psa_value": 34.0,
        "bgs_value": 29.0,
        "active_value": 6.25,
        "value_kind": "comp",
        "source": "130point",
        "matched_comps": [{"title": "2025 Topps Series 1 #1 Aaron Judge", "price": 6.25}],
        "rejected_comps": [{"title": "2025 Topps Series 1 #1 Aaron Judge PSA 10", "rejection_reasons": ["graded_slab_for_raw"]}],
        "sources_checked": ["130point"],
        "refreshed_at": "2026-12-01T18:00:00Z",
    })
    st_ref, res_ref = _invoke_post(hub, "/api/values-comps/refresh", {"sku": "2000001", "card_key": ck})
    assert st_ref == 200 and res_ref["success"] is True
    assert res_ref["valuation"]["raw_value"] == 6.25
    assert len(res_ref["valuation"]["rejected_comps"]) == 1

    # 6. GET /api/values-comps/audit
    st_aud, res_aud = _invoke_get(hub, "/api/values-comps/audit")
    assert st_aud == 200 and res_aud["success"] is True
    assert res_aud["audit"]["total_cards"] == 2


def test_sprint3_comp_sources_settings_api(tmp_path, monkeypatch):
    import Core.config as cfg
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)

    st_g, res_g = _invoke_get(hub, "/api/settings/comp-sources")
    assert st_g == 200 and res_g["success"] is True
    assert len(res_g["sources"]) >= 6

    st_add, res_add = _invoke_post(hub, "/api/settings/comp-sources", {
        "action": "add",
        "source": {
            "name": "Alt.xyz",
            "base_url": "https://app.alt.xyz",
            "search_url_template": "https://app.alt.xyz/research?q={query}",
            "source_type": "comp",
            "supports_raw": False,
            "supports_graded": True,
        },
    })
    assert st_add == 200 and res_add["success"] is True
    custom_id = res_add["source"]["id"]

    st_tog, res_tog = _invoke_post(hub, "/api/settings/comp-sources", {"action": "toggle", "id": custom_id})
    assert st_tog == 200 and res_tog["source"]["enabled"] is False

    # Built-in deletion rejected
    st_del_bi, res_del_bi = _invoke_post(hub, "/api/settings/comp-sources", {"action": "delete", "id": "sportscardspro"})
    assert st_del_bi == 400 and res_del_bi["success"] is False

    # Custom deletion succeeds
    st_del_c, res_del_c = _invoke_post(hub, "/api/settings/comp-sources", {"action": "delete", "id": custom_id})
    assert st_del_c == 200 and res_del_c["success"] is True
    assert all(s["id"] != custom_id for s in res_del_c["sources"])

    st_rst, res_rst = _invoke_post(hub, "/api/settings/comp-sources", {"action": "reset"})
    assert st_rst == 200 and res_rst["success"] is True and len(res_rst["sources"]) == 6


def test_sprint4_bookkeeping_inventory_assets_api(tmp_path, monkeypatch):
    import pandas as pd
    import Core.config as cfg
    import Core.database as db
    import Core.sales_engine as se
    import Core.valuation_store as vs
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    inv_csv = data_dir / "Inventory.csv"
    sold_csv = data_dir / "Sold_Cards.csv"
    exp_csv = data_dir / "Expenses.csv"

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(cfg, "SOLD_CARDS_CSV", sold_csv)
    monkeypatch.setattr(cfg, "EXPENSES_CSV_FILE", exp_csv)
    monkeypatch.setattr(hub, "SOLD_CARDS_CSV", sold_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)

    inv_rows = [
        # Active Raw card with market price ($12.00)
        {
            "SKU": "4000001", "Set": "2025 Topps Series 1", "Subset": "Base",
            "Card Number": "1", "Player": "Aaron Judge", "Status": "In Stock",
            "Is_Graded": "False", "Raw_Price": "12.00", "PSA_10_Price": "80.00",
        },
        # Active Raw card with manual override ($25.00 overrides $4.00)
        {
            "SKU": "4000002", "Set": "2025 Topps Series 1", "Subset": "Rainbow Foil",
            "Card Number": "2", "Player": "Shohei Ohtani", "Status": "In Stock",
            "Is_Graded": "False", "Raw_Price": "4.00", "PSA_10_Price": "150.00",
        },
        # Active Graded PSA 10 slab ($180.00)
        {
            "SKU": "4000003", "Set": "2025 Bowman Chrome", "Subset": "Prospects",
            "Card Number": "BCP-1", "Player": "Paul Skenes", "Status": "In Stock",
            "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10",
            "Raw_Price": "20.00", "PSA_10_Price": "180.00",
        },
        # Active Raw card awaiting valuation
        {
            "SKU": "4000004", "Set": "2025 Bowman Chrome", "Subset": "Base",
            "Card Number": "50", "Player": "Unpriced Rookie", "Status": "In Stock",
            "Is_Graded": "False", "Raw_Price": "", "PSA_10_Price": "",
        },
        # Sold card — MUST be excluded from active inventory assets
        {
            "SKU": "4000005", "Set": "2025 Topps Series 1", "Subset": "Base",
            "Card Number": "99", "Player": "Sold Player", "Status": "Sold",
            "Is_Graded": "False", "Raw_Price": "50.00",
        },
    ]
    pd.DataFrame(inv_rows).to_csv(inv_csv, index=False, encoding="utf-8-sig")

    overrides_json = data_dir / "valuation_overrides.json"
    history_json = data_dir / "valuation_history.json"
    vs.set_manual_value(
        "4000002",
        25.0,
        note="Verified local show offer",
        overrides_path=overrides_json,
        history_path=history_json,
    )
    orig_load_overrides = vs.load_valuation_overrides
    monkeypatch.setattr(vs, "load_valuation_overrides", lambda: orig_load_overrides(path=overrides_json))

    sold_rows = [
        {
            "Sale_ID": "SALE-1", "Sale_Date": "2026-12-01", "SKU": "4000005",
            "Sale_Price": "60.00", "Shipping_Collected": "5.00",
            "Marketplace_Fees": "8.00", "Shipping_Cost": "4.00", "Cost_Basis": "10.00",
        }
    ]
    with open(sold_csv, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(sold_rows[0].keys()))
        w.writeheader()
        w.writerows(sold_rows)

    monkeypatch.setattr(se, "load_expenses_and_pricing_config", lambda: {
        "expenses_ledger": [
            {"Category": "Hobby Box / COGS", "Cost": "100.00"},
            {"Category": "Supplies", "Cost": "15.00"},
        ],
        "pricing_strategy": {},
    })

    st, res = _invoke_get(hub, "/api/bookkeeping/inventory-assets")
    assert st == 200 and res["success"] is True
    assert res["raw_card_count"] == 3
    assert res["raw_valued_count"] == 2
    assert res["raw_market_value"] == 37.0  # 12.0 + 25.0 manual override
    assert res["graded_card_count"] == 1
    assert res["graded_valued_count"] == 1
    assert res["graded_market_value"] == 180.0
    assert res["total_active_cards"] == 4
    assert res["unvalued_card_count"] == 1
    assert res["excluded_inactive_count"] == 1
    assert res["total_inventory_market_value"] == 217.0
    # Expense COGS (100) minus sold cost basis (10) = 90.0
    assert res["inventory_cost_basis"] == 90.0
    assert res["unrealized_gain_loss"] == 127.0
    assert len(res["set_breakdown"]) == 2
    assert res["set_breakdown"][0]["set_name"] == "2025 Bowman Chrome"
    assert res["balance_sheet_summary"]["total_inventory_market_value"] == 217.0
    assert res["balance_sheet_summary"]["valuation_basis_label"] == "Market-Value Basis"


def test_sprint4_listing_drafts_delete_and_grading_recs_api(tmp_path, monkeypatch):
    import pandas as pd
    import Core.config as cfg
    import Core.database as db
    import Core.sales_engine as se
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    drafts_csv = data_dir / "Listing_Drafts.csv"
    inv_csv = data_dir / "Inventory.csv"

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "LISTING_DRAFTS_FILE", drafts_csv)
    monkeypatch.setattr(se, "LISTING_DRAFTS_FILE", drafts_csv)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)

    inv_rows = [
        {
            "SKU": "5000001", "Set": "2025 Topps Series 1", "Subset": "Gold",
            "Card Number": "1", "Player": "Aaron Judge", "Status": "In Stock",
            "Est_PSA": "10", "Est_BGS": "9.5", "Est_Grade": "PSA 10",
            "Best_Grader": "PSA", "Raw_Price": "20.00", "Max_Net_Gain": "65.00",
            "Recommended_Action": "GRADE (PSA)",
        },
        {
            "SKU": "5000002", "Set": "2025 Bowman Chrome", "Subset": "Refractor",
            "Card Number": "7", "Player": "Paul Skenes", "Status": "In Stock",
            "Est_PSA": "9", "Est_BGS": "9.5", "Est_Grade": "BGS 9.5",
            "Best_Grader": "BGS", "Raw_Price": "30.00", "Max_Net_Gain": "35.00",
            "Recommended_Action": "GRADE (BGS)",
        },
        {
            "SKU": "5000003", "Set": "2025 Topps Series 1", "Subset": "Base",
            "Card Number": "12", "Player": "Common Player", "Status": "In Stock",
            "Est_PSA": "8", "Est_BGS": "8", "Est_Grade": "PSA 8",
            "Best_Grader": "RAW", "Raw_Price": "2.00", "Max_Net_Gain": "-15.00",
            "Recommended_Action": "SELL RAW",
        },
    ]
    pd.DataFrame(inv_rows).to_csv(inv_csv, index=False, encoding="utf-8-sig")
    inv_before = inv_csv.read_text(encoding="utf-8-sig")

    draft_rows = [
        {"Draft_ID": "DRF-5000001", "SKU_or_Lot_ID": "5000001", "SEO_Title_80Char": "Judge Gold", "Recommended_Price": "24.99"},
        {"Draft_ID": "DRF-5000002", "SKU_or_Lot_ID": "5000002", "SEO_Title_80Char": "Skenes Ref", "Recommended_Price": "39.99"},
        {"Draft_ID": "DRF-5000003", "SKU_or_Lot_ID": "5000003", "SEO_Title_80Char": "Common Base", "Recommended_Price": "1.99"},
    ]
    se.save_listing_drafts_df(pd.DataFrame(draft_rows))

    # 1. Missing payload -> 400
    st_bad, res_bad = _invoke_post(hub, "/api/sales/drafts/delete", {})
    assert st_bad == 400 and res_bad["success"] is False

    # 2. Missing single draft -> 404
    st_404, res_404 = _invoke_post(hub, "/api/sales/drafts/delete", {"draft_id": "DRF-NOPE"})
    assert st_404 == 404 and res_404["success"] is False

    # 3. Single delete -> 200
    st_one, res_one = _invoke_post(hub, "/api/sales/drafts/delete", {"draft_id": "DRF-5000001"})
    assert st_one == 200 and res_one["success"] is True
    assert res_one["deleted_id"] == "DRF-5000001"
    assert res_one["remaining_count"] == 2
    assert len(res_one["drafts"]) == 2

    # 4. Bulk delete (with one missing ID) -> 200
    st_bulk, res_bulk = _invoke_post(
        hub,
        "/api/sales/drafts/delete",
        {"draft_ids": ["DRF-5000002", "DRF-MISSING"]},
    )
    assert st_bulk == 200 and res_bulk["success"] is True
    assert res_bulk["deleted_ids"] == ["DRF-5000002"]
    assert res_bulk["missing_ids"] == ["DRF-MISSING"]
    assert res_bulk["remaining_count"] == 1

    # 5. Action endpoint delete_draft -> 200
    st_act, res_act = _invoke_post(hub, "/api/sales/action", {"action": "delete_draft", "draft_id": "DRF-5000003"})
    assert st_act == 200 and res_act["success"] is True and res_act["remaining_count"] == 0

    # Inventory CSV MUST be completely untouched
    assert inv_csv.read_text(encoding="utf-8-sig") == inv_before

    # 6. GET /api/sales/grading-recommendations with filters & filter_options
    st_g1, res_g1 = _invoke_get(hub, "/api/sales/grading-recommendations")
    assert st_g1 == 200 and res_g1["success"] is True
    assert res_g1["total_count"] == 2 and res_g1["filtered_count"] == 2
    assert "PSA" in res_g1["filter_options"]["graders"]
    assert "BGS" in res_g1["filter_options"]["graders"]
    assert "Hold Raw" in res_g1["filter_options"]["graders"]

    st_g2, res_g2 = _invoke_get(hub, "/api/sales/grading-recommendations?player=judge&est_grade=PSA+10&min_net_profit=50")
    assert st_g2 == 200 and res_g2["filtered_count"] == 1
    assert res_g2["items"][0]["SKU"] == "5000001"

    st_g3, res_g3 = _invoke_get(hub, "/api/sales/grading-recommendations?grader=Hold+Raw")
    assert st_g3 == 200 and res_g3["filtered_count"] == 1
    assert res_g3["items"][0]["SKU"] == "5000003"


def test_sprint5_marketplace_hub_and_collx_messaging_api_endpoints(tmp_path, monkeypatch):
    import pandas as pd

    import Core.config as cfg
    import Core.database as db
    import Core.valuation_store as vs
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    inv_csv = data_dir / "Inventory.csv"

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)

    # Seed isolated active + sold inventory and a Sprint 3 valuation override
    inv_rows = [
        {
            "SKU": "6000001",
            "Set": "2025 Topps Chrome",
            "Subset": "Refractor",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Status": "In Stock",
            "Is_Graded": "False",
            "Raw_Price": "20.00",
            "Listing_Price": "18.00",
        },
        {
            "SKU": "6000002",
            "Set": "2025 Bowman Chrome",
            "Subset": "Base",
            "Card Number": "7",
            "Player": "Paul Skenes",
            "Status": "In Stock",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "PSA_10_Price": "150.00",
            "Listing_Price": "120.00",
        },
        {
            "SKU": "6000003",
            "Set": "2025 Topps Series 1",
            "Subset": "Base",
            "Card Number": "99",
            "Player": "Low Value Card",
            "Status": "In Stock",
            "Is_Graded": "False",
            "Raw_Price": "0.50",
            "Listing_Price": "0.75",
        },
        {
            "SKU": "6000004",
            "Set": "2025 Topps Series 1",
            "Subset": "Base",
            "Card Number": "100",
            "Player": "Already Sold",
            "Status": "Sold",
            "Is_Graded": "False",
            "Raw_Price": "50.00",
            "Listing_Price": "40.00",
        },
    ]
    pd.DataFrame(inv_rows).to_csv(inv_csv, index=False, encoding="utf-8-sig")
    vs.set_manual_value("6000001", 30.00, note="Sprint 5 reprice test")

    # 1. GET /api/marketplace/overview
    st_ov, res_ov = _invoke_get(hub, "/api/marketplace/overview")
    assert st_ov == 200 and res_ov["success"] is True
    platform_ids = [p["id"] for p in res_ov["platforms"]]
    assert {"ebay", "card_dealer_pro", "collx"}.issubset(set(platform_ids))
    assert all(p["sandbox_mode"] is True and p["require_manual_approval"] is True for p in res_ov["platforms"])
    assert "collx_messaging_summary" in res_ov
    assert res_ov["summary"]["collx_outbox_count"] == 0

    # 2. POST /api/marketplace/config — update, mask secrets, add_custom, delete_custom, reject built-in delete
    st_upd, res_upd = _invoke_post(
        hub,
        "/api/marketplace/config",
        {
            "action": "update",
            "platform_id": "ebay",
            "patch": {
                "enabled": True,
                "credentials": {"client_id": "ebay-client-9876", "client_secret": "super-secret-xyz1234"},
                "automation_rules": {"markup_pct": 10.0, "min_floor_price": 2.0, "min_reprice_delta_pct": 5.0},
            },
        },
    )
    assert st_upd == 200 and res_upd["success"] is True
    assert res_upd["platform"]["enabled"] is True
    assert "super-secret-xyz1234" not in json.dumps(res_upd)

    st_add, res_add = _invoke_post(
        hub,
        "/api/marketplace/config",
        {"action": "add_custom", "name": "COMC", "integration_mode": "csv_selenium"},
    )
    assert st_add == 200 and res_add["success"] is True
    assert res_add["platform"]["id"] == "comc"
    assert res_add["platform"]["sandbox_mode"] is True

    # Built-in deletion must return HTTP 400
    st_bad_del, res_bad_del = _invoke_post(
        hub,
        "/api/marketplace/config",
        {"action": "delete_custom", "platform_id": "ebay"},
    )
    assert st_bad_del == 400 and res_bad_del["success"] is False

    st_del, res_del = _invoke_post(
        hub,
        "/api/marketplace/config",
        {"action": "delete_custom", "platform_id": "comc"},
    )
    assert st_del == 200 and res_del["success"] is True

    # Invalid action -> 400
    st_bad_act, _ = _invoke_post(hub, "/api/marketplace/config", {"action": "nope"})
    assert st_bad_act == 400

    # 3. POST /api/marketplace/reprice-preview — respects overrides, Raw vs Graded, floor price, skips Sold
    st_rep, res_rep = _invoke_post(
        hub,
        "/api/marketplace/reprice-preview",
        {
            "platform_id": "ebay",
            "rules_override": {"markup_pct": 10.0, "min_floor_price": 2.0, "min_reprice_delta_pct": 5.0},
        },
    )
    assert st_rep == 200 and res_rep["success"] is True
    by_sku = {c["sku"]: c for c in res_rep["candidates"]}
    assert "6000004" not in by_sku  # Sold card excluded
    assert by_sku["6000001"]["market_value"] == 30.0  # Manual override applied
    assert by_sku["6000001"]["proposed_price"] == 33.0
    assert by_sku["6000002"]["state"] == "graded"
    assert by_sku["6000002"]["proposed_price"] == 165.0
    assert by_sku["6000003"]["proposed_price"] == 2.0  # Floor price enforced
    assert by_sku["6000003"]["floor_applied"] is True

    # 4. POST /api/marketplace/queue — enqueue, approve, pause, cancel, simulate_dispatch, delete
    st_enq, res_enq = _invoke_post(
        hub,
        "/api/marketplace/queue",
        {
            "action": "enqueue",
            "items": [
                {
                    "platform_id": "ebay",
                    "action": "reprice",
                    "sku": "6000001",
                    "card_title": "2025 Topps Chrome #1 Aaron Judge",
                    "current_price": 18.0,
                    "target_price": 33.0,
                },
                {
                    "platform_id": "ebay",
                    "action": "post",
                    "sku": "6000002",
                    "card_title": "2025 Bowman Chrome #7 Paul Skenes",
                    "target_price": 165.0,
                    "scheduled_for": "2099-01-01T12:00:00Z",
                },
            ],
        },
    )
    assert st_enq == 200 and res_enq["success"] is True and res_enq["enqueued_count"] == 2
    id1 = res_enq["enqueued_items"][0]["id"]
    id2 = res_enq["enqueued_items"][1]["id"]
    assert res_enq["enqueued_items"][0]["approval_status"] == "pending_approval"

    # Approve both, then dry-run dispatch -> only immediate due item simulates, future drop stays scheduled
    st_app, _ = _invoke_post(hub, "/api/marketplace/queue", {"action": "approve", "item_ids": [id1, id2]})
    assert st_app == 200
    st_sim, res_sim = _invoke_post(
        hub,
        "/api/marketplace/queue",
        {"action": "simulate_dispatch", "now_iso": "2026-12-01T15:00:00Z"},
    )
    assert st_sim == 200 and res_sim["success"] is True
    assert res_sim["dispatched_count"] == 1
    assert res_sim["skipped_future_scheduled"] == 1

    st_pause, _ = _invoke_post(hub, "/api/marketplace/queue", {"action": "pause", "item_ids": [id2]})
    assert st_pause == 200
    st_can, _ = _invoke_post(hub, "/api/marketplace/queue", {"action": "cancel", "item_ids": [id2]})
    assert st_can == 200
    st_qdel, res_qdel = _invoke_post(hub, "/api/marketplace/queue", {"action": "delete", "item_ids": [id2]})
    assert st_qdel == 200 and res_qdel["success"] is True

    # 5. GET & POST /api/marketplace/collx/messages
    st_cg, res_cg = _invoke_get(hub, "/api/marketplace/collx/messages")
    assert st_cg == 200 and res_cg["success"] is True
    assert len(res_cg["templates"]) == 5
    assert "{buyer_name}" in res_cg["placeholder_tokens"]

    st_cs, res_cs = _invoke_post(
        hub,
        "/api/marketplace/collx/messages",
        {
            "action": "save_settings",
            "settings": {"daily_send_cap": 10, "dedupe_window_hours": 48, "quiet_hours_start": "21:00", "quiet_hours_end": "09:00"},
        },
    )
    assert st_cs == 200 and res_cs["settings"]["daily_send_cap"] == 10

    st_ct, res_ct = _invoke_post(
        hub,
        "/api/marketplace/collx/messages",
        {
            "action": "save_template",
            "template": {"id": "custom_vip", "name": "VIP Ping", "body": "Hi {buyer_name}, special on {card_title}!"},
        },
    )
    assert st_ct == 200 and res_ct["template"]["id"] == "custom_vip"

    st_ce1, res_ce1 = _invoke_post(
        hub,
        "/api/marketplace/collx/messages",
        {
            "action": "enqueue",
            "buyer_handle": "@collector_vip",
            "template_id": "custom_vip",
            "sku": "6000001",
            "context": {"buyer_name": "Alex", "card_title": "Judge Refractor"},
            "now_iso": "2026-12-01T14:00:00Z",
        },
    )
    assert st_ce1 == 200 and res_ce1["success"] is True
    msg_id = res_ce1["message"]["id"]
    assert res_ce1["message"]["status"] == "pending_approval"

    # Duplicate outreach within cooldown -> HTTP 409
    st_cd, res_cd = _invoke_post(
        hub,
        "/api/marketplace/collx/messages",
        {
            "action": "enqueue",
            "buyer_handle": "@collector_vip",
            "template_id": "custom_vip",
            "now_iso": "2026-12-01T15:00:00Z",
        },
    )
    assert st_cd == 409 and res_cd["blocked_by_cooldown"] is True

    # Approve, export companion JSON, simulate dispatch outside quiet hours, mark sent, delete template, reset templates
    st_ca, _ = _invoke_post(hub, "/api/marketplace/collx/messages", {"action": "approve", "msg_ids": [msg_id]})
    assert st_ca == 200

    st_exp, res_exp = _invoke_post(hub, "/api/marketplace/collx/messages", {"action": "export_companion"})
    assert st_exp == 200 and res_exp["companion_export"]["count"] == 1
    assert res_exp["companion_export"]["platform"] == "collx"

    st_csim, res_csim = _invoke_post(
        hub,
        "/api/marketplace/collx/messages",
        {"action": "simulate_dispatch", "now_iso": "2026-12-01T15:00:00Z"},
    )
    assert st_csim == 200 and res_csim["dispatch_report"]["dispatched_count"] == 1

    st_ms, res_ms = _invoke_post(
        hub,
        "/api/marketplace/collx/messages",
        {"action": "mark_sent", "msg_id": msg_id, "note": "Copied manually"},
    )
    assert st_ms == 200 and res_ms["message"]["status"] == "sent"

    st_tdel, _ = _invoke_post(hub, "/api/marketplace/collx/messages", {"action": "delete_template", "template_id": "custom_vip"})
    assert st_tdel == 200
    st_trst, res_trst = _invoke_post(hub, "/api/marketplace/collx/messages", {"action": "reset_templates"})
    assert st_trst == 200 and res_trst["reset_count"] == 5

    st_mdel, _ = _invoke_post(hub, "/api/marketplace/collx/messages", {"action": "delete", "msg_ids": [msg_id]})
    assert st_mdel == 200


def test_sprint_a_values_comps_audit_provenance_refresh_and_bulk_jobs_api(tmp_path, monkeypatch):
    import pandas as pd
    import cli
    import Core.comp_provenance as cp_mod
    import Core.config as cfg
    import Core.database as db
    import Core.market_engine as me
    import Core.valuation_store as vs
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    inv_dir = data_dir / "Inventory_Management"
    inv_dir.mkdir(parents=True, exist_ok=True)
    inv_csv = inv_dir / "Inventory.csv"
    comps_csv = data_dir / "Market_Comps.csv"

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(cfg, "MARKET_COMPS_CACHE_FILE", comps_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(me, "MARKET_COMPS_CACHE_FILE", comps_csv)

    rows = [
        {
            "SKU": "3000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "5.00",
            "PSA_9_Price": "18.00",
            "PSA_10_Price": "45.00",
            "BGS_9_5_Price": "26.00",
            "Est_Graded_PSA": "45.00",
            "Est_Graded_BGS": "26.00",
            "Rec_Sale_Price": "5.00",
            "Valuation_Source": "Verified Median Comp",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
        {
            "SKU": "3000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "",
            "PSA_9_Price": "",
            "PSA_10_Price": "",
            "BGS_9_5_Price": "",
            "Est_Graded_PSA": "",
            "Est_Graded_BGS": "",
            "Rec_Sale_Price": "",
            "Valuation_Source": "Uncomped",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
        {
            "SKU": "3000003",
            "Status": "In Stock",
            "Hold_Tag": "Personal Collection",
            "Set": "2026 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "12.00",
            "Est_Graded_PSA": "45.00",
            "Est_Graded_BGS": "26.00",
            "Rec_Sale_Price": "12.00",
            "Valuation_Source": "Manual Entry",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
        {
            "SKU": "3000004",
            "Status": "Sold",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "4.00",
            "Est_Graded_PSA": "40.00",
            "Est_Graded_BGS": "22.00",
            "Rec_Sale_Price": "4.00",
            "Valuation_Source": "Verified SCP Exact",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
    ]
    db.save_inventory_df(pd.DataFrame(rows))

    # Set a manual override on SKU 3000003 so refresh must not overwrite it
    vs.set_manual_value("3000003", 14.50, grade_context="raw", note="PC manual override")

    comp_key = me.build_comp_key("2026 Topps Series 1", "Base", "1", "Aaron Judge")
    card_key = vs.build_values_card_key(rows[0])
    scp_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-1/aaron-judge-1"

    pd.DataFrame([
        {
            "Comp_Key": comp_key,
            "Set": "2026 Topps Series 1",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Print Run": "",
            "Ungraded": "5.00",
            "Grade_9": "18.00",
            "BGS_9_5": "26.00",
            "PSA_10": "45.00",
            "Valuation_Source": "Verified Median Comp",
            "Card_URL": scp_url,
            "Source_URL": scp_url,
            "Last_Updated": "2026-12-02 10:00:00",
        }
    ]).to_csv(comps_csv, index=False)

    cp_mod.upsert_card_provenance(
        comp_key,
        source_quotes={
            "sportscardspro": {
                "source_id": "sportscardspro",
                "source_name": "SportsCardsPro",
                "raw_value": 5.00,
                "psa_value": 45.00,
                "bgs_value": 26.00,
                "direct_url": scp_url,
                "fetched_at": "2026-12-02T10:00:00Z",
                "match_kind": "VERIFIED_MEDIAN",
                "comp_count": 2,
            }
        },
        comps_used=[
            {
                "title": "2026 Topps Series 1 #1 Aaron Judge Raw",
                "price": 4.75,
                "date": "2026-11-28",
                "grade_bucket": "Raw",
                "url": "https://www.ebay.com/itm/111",
                "source": "SportsCardsPro",
            },
            {
                "title": "2026 Topps Series 1 #1 Aaron Judge Base",
                "price": 5.25,
                "date": "2026-12-01",
                "grade_bucket": "Raw",
                "url": "https://www.ebay.com/itm/222",
                "source": "SportsCardsPro",
            },
        ],
        card_key=card_key,
        matched_title="Aaron Judge #1",
        direct_url=scp_url,
        match_kind="VERIFIED_MEDIAN",
    )

    # 1. GET /api/values-comps/audit -> non-zero health, populated set_name/card_number/severity, SIBLING_UNALLOCATED
    st_aud, res_aud = _invoke_get(hub, "/api/values-comps/audit")
    assert st_aud == 200 and res_aud["success"] is True
    aud = res_aud["audit"]
    assert aud["health_score"] > 0.0
    assert aud["sibling_unallocated_count"] >= 1
    sib_warns = [w for w in aud["warnings"] if w["issue_type"] == "SIBLING_UNALLOCATED"]
    assert len(sib_warns) >= 1
    assert sib_warns[0]["sku"] == "3000002"
    assert sib_warns[0]["set_name"] == "2026 Topps Series 1"
    assert sib_warns[0]["card_number"] == "1"
    assert sib_warns[0]["severity"] == "warning"

    # 2. GET /api/values-comps/detail -> comps_used, direct_url, enriched source_links with inline values
    st_det, res_det = _invoke_get(hub, f"/api/values-comps/detail?card_key={card_key}")
    assert st_det == 200 and res_det["success"] is True
    det = res_det["detail"]
    assert det["direct_url"] == scp_url
    assert len(det["comps_used"]) == 2
    assert det["comps_used"][0]["date"] == "2026-12-01"
    scp_link = next(s for s in det["source_links"] if s["id"] == "sportscardspro")
    assert scp_link["has_direct_quote"] is True
    assert scp_link["direct_url"] == scp_url
    assert scp_link["effective_url"] == scp_url
    assert scp_link["raw_value"] == 5.0
    assert scp_link["psa_value"] == 45.0
    assert scp_link["bgs_value"] == 26.0

    # 3. POST /api/values-comps/refresh -> live SCP path (mocked offline) propagates to active siblings, skips Sold & manual-override sibling
    def _fake_fetch_card_market_comps(**_kw):
        return {
            "Comp_Key": comp_key,
            "Ungraded": "6.50",
            "Grade_9": "21.00",
            "BGS_9_5": "31.00",
            "PSA_10": "52.00",
            "Valuation_Source": "Verified Median Comp",
            "Card_URL": scp_url,
            "Source_URL": scp_url,
            "direct_url": scp_url,
            "matched_title": "Aaron Judge #1",
            "match_kind": "VERIFIED_MEDIAN",
            "comps_used": [
                {
                    "title": "2026 Topps Series 1 #1 Aaron Judge",
                    "price": 6.50,
                    "date": "2026-12-02",
                    "grade_bucket": "Raw",
                    "url": "https://www.ebay.com/itm/333",
                    "source": "SportsCardsPro",
                }
            ],
            "source_quotes": {
                "sportscardspro": {
                    "source_id": "sportscardspro",
                    "source_name": "SportsCardsPro",
                    "raw_value": 6.50,
                    "psa_value": 52.00,
                    "bgs_value": 31.00,
                    "direct_url": scp_url,
                    "fetched_at": "2026-12-02T12:00:00Z",
                    "match_kind": "VERIFIED_MEDIAN",
                    "comp_count": 1,
                }
            },
        }

    monkeypatch.setattr(me, "fetch_card_market_comps", _fake_fetch_card_market_comps)
    st_ref, res_ref = _invoke_post(hub, "/api/values-comps/refresh", {"sku": "3000001", "card_key": card_key})
    assert st_ref == 200 and res_ref["success"] is True
    assert res_ref["updated_skus_count"] == 2  # 3000001 and 3000002 updated; 3000003 (manual override) & 3000004 (Sold) skipped
    assert len(res_ref["comps_used"]) == 1
    assert res_ref["comps_used"][0]["price"] == 6.5

    inv_after = db.load_inventory_df()
    row_by_sku = {str(r["SKU"]): r for _, r in inv_after.iterrows()}
    assert float(row_by_sku["3000001"]["Raw_Price"]) == 6.50
    assert float(row_by_sku["3000002"]["Raw_Price"]) == 6.50
    assert float(row_by_sku["3000003"]["Raw_Price"]) == 12.00  # preserved manual-override sibling CSV
    assert float(row_by_sku["3000004"]["Raw_Price"]) == 4.00   # preserved Sold row

    # 4. POST /api/values-comps/manual-value with apply_to_all_copies=True propagates across active siblings
    st_m_all, res_m_all = _invoke_post(hub, "/api/values-comps/manual-value", {
        "sku": "3000001",
        "card_key": card_key,
        "action": "set",
        "amount": 9.99,
        "grade_context": "raw",
        "note": "Bulk manual test",
        "apply_to_all_copies": True,
    })
    assert st_m_all == 200 and res_m_all["success"] is True
    ov_after = vs.load_valuation_overrides()
    assert ov_after["manual_values"]["3000001"]["amount"] == 9.99
    assert ov_after["manual_values"]["3000002"]["amount"] == 9.99
    assert "3000004" not in ov_after["manual_values"]  # Sold copy excluded

    # 5. POST /api/jobs/start forwards unvalued_only, force_refresh, and set_filter
    captured_jobs = []
    monkeypatch.setattr(
        cli,
        "start_or_queue_background_job",
        lambda **kw: captured_jobs.append(kw) or {"lane": "slot_1", "queued": False},
    )
    st_j1, res_j1 = _invoke_post(hub, "/api/jobs/start", {
        "jobType": "refresh_market_valuations",
        "title": "Value Unvalued Cards",
        "payload": {"unvalued_only": True, "set_filter": "2026 Topps Series 1"},
    })
    assert st_j1 == 200 and res_j1["success"] is True
    assert captured_jobs[-1]["payload"]["unvalued_only"] is True
    assert captured_jobs[-1]["payload"]["set_filter"] == "2026 Topps Series 1"

    st_j2, res_j2 = _invoke_post(hub, "/api/jobs/start", {
        "jobType": "refresh_market_valuations",
        "title": "Refresh Existing Values",
        "force_refresh": True,
    })
    assert st_j2 == 200 and res_j2["success"] is True
    assert captured_jobs[-1]["payload"]["force_refresh"] is True


def test_sprint_a5_values_comps_flag_bind_and_remove_match_api(tmp_path, monkeypatch):
    import pandas as pd
    import Core.comp_provenance as cp_mod
    import Core.config as cfg
    import Core.database as db
    import Core.market_engine as me
    import Core.valuation_store as vs
    import launch_tabulas_hub as hub

    data_dir = tmp_path / "Data"
    inv_dir = data_dir / "Inventory_Management"
    inv_dir.mkdir(parents=True, exist_ok=True)
    inv_csv = inv_dir / "Inventory.csv"
    comps_csv = data_dir / "Market_Comps.csv"

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(cfg, "MARKET_COMPS_CACHE_FILE", comps_csv)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(me, "MARKET_COMPS_CACHE_FILE", comps_csv)
    monkeypatch.setattr(me, "ensure_directories", lambda: None)

    rows = [
        {
            "SKU": "5000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "500",
            "Player": "Shohei Ohtani",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "45.00",
            "PSA_9_Price": "80.00",
            "PSA_10_Price": "160.00",
            "BGS_9_5_Price": "110.00",
            "Est_Graded_PSA": "160.00",
            "Est_Graded_BGS": "110.00",
            "Rec_Sale_Price": "45.00",
            "Valuation_Source": "Verified SCP Exact",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
        {
            "SKU": "5000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "500",
            "Player": "Shohei Ohtani",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "45.00",
            "PSA_9_Price": "80.00",
            "PSA_10_Price": "160.00",
            "BGS_9_5_Price": "110.00",
            "Est_Graded_PSA": "160.00",
            "Est_Graded_BGS": "110.00",
            "Rec_Sale_Price": "45.00",
            "Valuation_Source": "Verified SCP Exact",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
        {
            "SKU": "5000003",
            "Status": "Sold",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "500",
            "Player": "Shohei Ohtani",
            "Print Run": "",
            "Est_Grade": "PSA 9",
            "Raw_Price": "5.00",
            "Est_Graded_PSA": "40.00",
            "Est_Graded_BGS": "25.00",
            "Rec_Sale_Price": "5.00",
            "Valuation_Source": "Verified SCP Exact",
            "Is_Graded": "False",
            "Grading_Company": "",
            "Graded_Grade": "",
        },
    ]
    db.save_inventory_df(pd.DataFrame(rows))

    comp_key = me.build_comp_key("2026 Topps Baseball", "Base", "500", "Shohei Ohtani")
    card_key = vs.build_values_card_key(rows[0])
    bad_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-real-one-relic/shohei-ohtani-500"
    good_s2_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-2/shohei-ohtani-500"

    me.save_market_comps_cache(
        pd.DataFrame([
            {
                "Comp_Key": comp_key,
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": "500",
                "Player": "Shohei Ohtani",
                "Print Run": "",
                "Ungraded": "45.00",
                "Valuation_Source": "Verified SCP Exact",
                "Card_URL": bad_url,
                "Source_URL": bad_url,
                "Last_Updated": "2026-12-02 10:00",
            }
        ])
    )
    cp_mod.upsert_card_provenance(
        comp_key,
        {"sportscardspro": {"source_id": "sportscardspro", "raw_value": 45.00, "direct_url": bad_url}},
        [],
        card_key=card_key,
        matched_title="Real One Relic Ohtani #500",
        direct_url=bad_url,
        match_kind="PRICE_GUIDE",
    )

    # 1. POST /api/values-comps/flag-mismatch blacklists bad_url, passes rejected_urls on re-search, updates active siblings
    captured_rejected = []

    def _fake_fetch_for_flag(**kw):
        captured_rejected.append(set(kw.get("rejected_urls") or set()))
        return {
            "Comp_Key": comp_key,
            "Ungraded": "4.75",
            "Grade_9": "15.00",
            "BGS_9_5": "25.00",
            "PSA_10": "40.00",
            "Valuation_Source": "Verified Median Comp",
            "Card_URL": good_s2_url,
            "Source_URL": good_s2_url,
            "direct_url": good_s2_url,
            "matched_title": "2026 Topps Series 2 Shohei Ohtani #500",
            "match_kind": "VERIFIED_MEDIAN",
            "comps_used": [
                {
                    "title": "2026 Topps Series 2 #500 Shohei Ohtani",
                    "price": 4.75,
                    "date": "2026-12-01",
                    "grade_bucket": "Raw",
                    "url": "https://www.ebay.com/itm/5001",
                    "source": "SportsCardsPro",
                }
            ],
            "source_quotes": {
                "sportscardspro": {
                    "source_id": "sportscardspro",
                    "source_name": "SportsCardsPro",
                    "raw_value": 4.75,
                    "psa_value": 40.00,
                    "bgs_value": 25.00,
                    "direct_url": good_s2_url,
                    "match_kind": "VERIFIED_MEDIAN",
                    "comp_count": 1,
                }
            },
        }

    monkeypatch.setattr(me, "fetch_card_market_comps", _fake_fetch_for_flag)
    st_flag, res_flag = _invoke_post(hub, "/api/values-comps/flag-mismatch", {
        "sku": "5000001",
        "card_key": card_key,
        "research": True,
    })
    assert st_flag == 200 and res_flag["success"] is True
    assert res_flag["flagged_url"] == bad_url
    assert bad_url in res_flag["rejected_urls"]
    assert captured_rejected and bad_url in captured_rejected[0]
    assert res_flag["updated_skus_count"] == 2
    assert bad_url in res_flag["detail"]["rejected_urls"]
    assert res_flag["detail"]["direct_url"] == good_s2_url

    inv_after_flag = db.load_inventory_df()
    by_sku_flag = {str(r["SKU"]): r for _, r in inv_after_flag.iterrows()}
    assert float(by_sku_flag["5000001"]["Raw_Price"]) == 4.75
    assert float(by_sku_flag["5000002"]["Raw_Price"]) == 4.75
    assert float(by_sku_flag["5000003"]["Raw_Price"]) == 5.00  # Sold untouched

    # 2. POST /api/values-comps/bind-url validates URL, pins exact URL, parses mocked SCP HTML, propagates to active siblings
    st_bad_url, res_bad_url = _invoke_post(hub, "/api/values-comps/bind-url", {
        "sku": "5000001",
        "card_key": card_key,
        "url": "https://example.com/not-scp",
    })
    assert st_bad_url == 400 and res_bad_url["success"] is False

    class _MockResp:
        def __init__(self, text: str, url: str):
            self.status_code = 200
            self.text = text
            self.url = url

    mock_scp_html = """
    <html>
      <body>
        <h1>2026 Topps Series 2 Shohei Ohtani #500</h1>
        <table>
          <tr>
            <td id="used_price"><span class="price">$5.50</span></td>
            <td id="graded_price"><span class="price">$19.00</span></td>
            <td id="box_only_price"><span class="price">$30.00</span></td>
            <td id="manual_only_price"><span class="price">$48.00</span></td>
          </tr>
        </table>
        <table id="completed-auctions-used">
          <tr>
            <td class="date">2026-12-02</td>
            <td class="title"><a href="https://www.ebay.com/itm/7777">2026 Topps Series 2 #500 Shohei Ohtani</a></td>
            <td class="numeric">$5.25</td>
          </tr>
        </table>
      </body>
    </html>
    """
    monkeypatch.setattr(me, "_adaptive_http_get", lambda ep, url, **kw: _MockResp(mock_scp_html, url))

    st_bind, res_bind = _invoke_post(hub, "/api/values-comps/bind-url", {
        "sku": "5000001",
        "card_key": card_key,
        "url": good_s2_url,
    })
    assert st_bind == 200 and res_bind["success"] is True
    assert res_bind["pinned_url"] == good_s2_url
    assert res_bind["updated_skus_count"] == 2
    assert res_bind["detail"]["pinned_url"] == good_s2_url
    assert len(res_bind["comps_used"]) == 1
    assert res_bind["comps_used"][0]["price"] == 5.25

    inv_after_bind = db.load_inventory_df()
    by_sku_bind = {str(r["SKU"]): r for _, r in inv_after_bind.iterrows()}
    assert float(by_sku_bind["5000001"]["Raw_Price"]) == 5.25
    assert float(by_sku_bind["5000002"]["Raw_Price"]) == 5.25
    assert by_sku_bind["5000001"]["Valuation_Source"] == "Pinned SCP Match"
    assert by_sku_bind["5000002"]["Valuation_Source"] == "Pinned SCP Match"
    assert float(by_sku_bind["5000003"]["Raw_Price"]) == 5.00  # Sold untouched

    # 3. POST /api/values-comps/remove-match clears cache/pin & resets active siblings to Uncomped (preserving Sold)
    st_rem, res_rem = _invoke_post(hub, "/api/values-comps/remove-match", {
        "sku": "5000001",
        "card_key": card_key,
        "blacklist_url": True,
    })
    assert st_rem == 200 and res_rem["success"] is True
    assert res_rem["removed"] is True
    assert res_rem["updated_skus_count"] == 2
    assert res_rem["detail"]["pinned_url"] == ""
    assert good_s2_url in res_rem["detail"]["rejected_urls"]

    inv_after_rem = db.load_inventory_df()
    by_sku_rem = {str(r["SKU"]): r for _, r in inv_after_rem.iterrows()}
    assert str(by_sku_rem["5000001"]["Raw_Price"]).strip() == ""
    assert str(by_sku_rem["5000002"]["Raw_Price"]).strip() == ""
    assert by_sku_rem["5000001"]["Valuation_Source"] == "Uncomped"
    assert by_sku_rem["5000002"]["Valuation_Source"] == "Uncomped"
    assert float(by_sku_rem["5000003"]["Raw_Price"]) == 5.00  # Sold untouched


def test_grading_learning_status_endpoint_and_explicit_only_policy(tmp_path, monkeypatch):
    import Core.vision_grader as vg
    import launch_tabulas_hub as hub

    fb_log = tmp_path / "grading_feedback_log.jsonl"
    priors_json = tmp_path / "learned_set_priors.json"
    monkeypatch.setattr(vg, "GRADING_FEEDBACK_LOG_FILE", fb_log, raising=False)
    monkeypatch.setattr(vg, "LEARNED_SET_PRIORS_FILE", priors_json, raising=False)

    st, data = _invoke_get(hub, "/api/grading/learning-status")
    assert st == 200
    assert data["success"] is True
    assert data["untouched_cards_ignored"] is True
    assert data["explicit_geometry_edits"] == 0
    assert data["explicit_defect_flags"] == 0
    assert data["active_set_count"] == 0
    assert data["pending_set_count"] == 0
    assert isinstance(data["active_sets"], list)
    assert isinstance(data["pending_sets"], list)


def test_jobs_start_forwards_apply_uniform_crop_default_true_and_opt_out(monkeypatch):
    import cli
    import launch_tabulas_hub as hub

    captured = []

    def _fake_start_job(**kwargs):
        captured.append(kwargs)
        return {"lane": "slot_1", "pid": 99999, "status": "RUNNING"}

    monkeypatch.setattr(cli, "start_or_queue_background_job", _fake_start_job)
    monkeypatch.setattr(hub, "_get_live_lanes_and_logs", lambda: {"lanes": {}})

    # 1. Default scan_ingest omits apply_uniform_crop -> defaults to True
    st1, r1 = _invoke_post(hub, "/api/jobs/start", {
        "jobType": "scan_ingest",
        "title": "Batch Scan Processing (Test)",
        "payload": {"batch_names": ["TestBatch"], "card_size": "mini"},
    })
    assert st1 == 200 and r1["success"] is True
    assert captured[-1]["job_type"] == "scan_ingest"
    assert captured[-1]["payload"]["apply_uniform_crop"] is True
    assert captured[-1]["payload"]["card_size"] == "mini"

    # 2. Explicit opt-out apply_uniform_crop=False is respected
    st2, r2 = _invoke_post(hub, "/api/jobs/start", {
        "jobType": "scan_ingest",
        "title": "Batch Scan Processing (No Crop)",
        "payload": {"batch_names": ["TestBatch"], "apply_uniform_crop": False},
    })
    assert st2 == 200 and r2["success"] is True
    assert captured[-1]["payload"]["apply_uniform_crop"] is False


def test_lanes_completed_commit_and_tcdb_jobs_sync_server_visual_caches_once(monkeypatch):
    import cli
    import Core.vision_grader as vg
    import launch_tabulas_hub as hub

    with hub._SYNCED_TERMINAL_VISUAL_JOBS_LOCK:
        hub._SYNCED_TERMINAL_VISUAL_JOBS.clear()

    inv_calls = []

    def _fake_invalidate(reason="", changed_sets=None, purge_disk_caches=True):
        inv_calls.append({
            "reason": reason,
            "changed_sets": changed_sets,
            "purge_disk_caches": purge_disk_caches,
        })
        return {"ok": True}

    monkeypatch.setattr(vg, "invalidate_all_visual_caches", _fake_invalidate)

    fake_lanes = {
        "slot_1": {
            "lane": "slot_1",
            "status": "COMPLETED",
            "job_type": "commit_batches",
            "start_epoch": 1700010001.0,
            "active_set_name": "2026 Topps Allen & Ginter",
            "parallel_workers": [],
        },
        "slot_2": {
            "lane": "slot_2",
            "status": "COMPLETED",
            "job_type": "tcdb_scrape",
            "start_epoch": 1700010002.0,
            "active_set_name": "2024 Topps 206",
            "parallel_workers": [],
        },
    }

    with mock.patch.object(cli, "get_all_lanes_state", return_value=fake_lanes), \
         mock.patch.object(cli, "PROCESS_LANES", {"slot_1": {}, "slot_2": {}}), \
         mock.patch.object(cli, "get_active_job_logs", return_value=""):
        hub._get_live_lanes_and_logs()
        # Second poll with identical completed timestamps must NOT re-invalidate
        hub._get_live_lanes_and_logs()

    assert len(inv_calls) == 2
    reasons = {c["reason"] for c in inv_calls}
    assert "hub_job_completed:commit_batches" in reasons
    assert "hub_job_completed:tcdb_scrape" in reasons
    assert all(c["purge_disk_caches"] is False for c in inv_calls)


def test_analytics_inventory_value_endpoint(tmp_path, monkeypatch):
    import pandas as pd
    import launch_tabulas_hub as hub
    import Core.config as cfg
    import Core.database as db
    import Core.valuation_store as vs

    hist_csv = tmp_path / "Collection_Value_History.csv"
    hist_csv.write_text(
        "Date,Total_Raw_Value,Total_Rec_Sale_Value,Total_Optimal_EV,Total_Cards\n"
        "2026-11-30,100.00,120.00,150.00,2\n",
        encoding="utf-8",
    )
    inv_df = pd.DataFrame([
        {
            "SKU": "SKU-ACT-1",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "Yankees",
            "Raw_Price": "20.00",
            "Rec_Sale_Price": "25.00",
            "Est_PSA": "10",
            "Est_Graded_PSA": "120.00",
            "EV_PSA": "95.00",
            "EV_BGS": "80.00",
            "Is_Graded": "False",
        },
        {
            "SKU": "SKU-SOLD-1",
            "Status": "Sold",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Sold Player",
            "Team": "Yankees",
            "Raw_Price": "500.00",
            "Rec_Sale_Price": "600.00",
            "Est_PSA": "10",
            "EV_PSA": "800.00",
            "Is_Graded": "False",
        },
    ])

    monkeypatch.setattr(cfg, "COLLECTION_HISTORY_FILE", hist_csv)
    monkeypatch.setattr(db, "load_inventory_df", lambda *_a, **_kw: inv_df)
    monkeypatch.setattr(vs, "load_valuation_overrides", lambda *_a, **_kw: {"manual_values": {}, "custom_comps": {}})

    status, payload = _invoke_get(hub, "/api/analytics/inventory-value")
    assert status == 200
    assert payload["success"] is True
    summary = payload["summary"]
    assert summary["total_active_cards"] == 1
    assert summary["excluded_inactive_count"] == 1
    assert summary["current_total_worth"] == 20.0
    assert summary["selling_price_portfolio_worth"] == 25.0
    assert summary["grading_margin_uplift_usd"] == 75.0
    assert summary["grading_uplift_candidates_count"] == 1
    assert len(payload["set_valuation_breakdown"]) == 1
    assert payload["set_valuation_breakdown"][0]["set_name"] == "2026 Topps Baseball"
    assert len(payload["value_history_series"]) >= 2
    assert len(payload["grade_value_distribution"]) == 5


def test_sales_lots_endpoint_returns_included_and_missing_cards(tmp_path, monkeypatch):
    import pandas as pd
    import launch_tabulas_hub as hub
    import Core.database as db
    import Core.sales_engine as se

    chk_csv = tmp_path / "Master_Checklist.csv"
    chk_df = pd.DataFrame([
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees"},
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "2", "Player": "Juan Soto", "Team": "Yankees"},
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "3", "Player": "Gerrit Cole", "Team": "Yankees"},
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "4", "Player": "Anthony Volpe", "Team": "Yankees"},
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "5", "Player": "Giancarlo Stanton", "Team": "Yankees"},
    ])
    chk_df.to_csv(chk_csv, index=False)

    # 2 copies each of cards #1, #2, #3 (so 1 surplus copy each -> 3-card Yankees team lot missing #4 and #5)
    inv_rows = []
    for cnum, player in [("1", "Aaron Judge"), ("2", "Juan Soto"), ("3", "Gerrit Cole")]:
        for copy_i in (1, 2):
            inv_rows.append({
                "SKU": f"SKU-{cnum}-{copy_i}",
                "Status": "In Stock",
                "Hold_Tag": "Personal Collection (PC)" if copy_i == 1 else "For Sale",
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card Number": cnum,
                "Player": player,
                "Team": "Yankees",
                "Raw_Price": "4.00",
                "Rec_Sale_Price": "5.50",
                "Est_Grade": "9",
                "Est_PSA": "9",
            })
    inv_df = pd.DataFrame(inv_rows)

    monkeypatch.setattr(se, "CHECKLIST_PATH", chk_csv)
    monkeypatch.setattr(se, "RECOMMENDED_LOTS_FILE", tmp_path / "recommended_lots.json")
    monkeypatch.setattr(se, "load_card_level_targets", lambda: {})
    monkeypatch.setattr(db, "load_inventory_df", lambda *_a, **_kw: inv_df)

    status, payload = _invoke_get(hub, "/api/sales/lots?strictMulti=true")
    assert status == 200
    assert isinstance(payload.get("lots"), list)
    team_lots = [l for l in payload["lots"] if l.get("Lot_Category") == "Team Set / Lot"]
    assert len(team_lots) == 1
    lot = team_lots[0]
    assert lot["Lot_ID"].startswith("LOT-")
    assert lot["Target_Total_Cards"] == 5
    assert lot["Included_Count"] == 3
    assert lot["Missing_Count"] == 2
    assert "2 cards missing" in lot["Completion_Summary"].lower()
    assert len(lot["Included_Cards"]) == 3
    assert [m["card_number"] for m in lot["Missing_Cards"]] == ["4", "5"]
    # Verify strict JSON serialization (no NaN/inf)
    serialized = json.dumps(payload, allow_nan=False)
    assert "LOT-" in serialized


def test_market_data_and_inventory_value_analytics_no_unbound_local_error(tmp_path, monkeypatch):
    import pandas as pd
    import Core.database as db
    import launch_tabulas_hub as hub

    hist_csv = tmp_path / "Collection_Value_History.csv"
    hist_csv.write_text(
        "Date,Total_Raw_Value,Total_Graded_Value\n2026-12-01,100.00,50.00\n",
        encoding="utf-8",
    )
    comps_csv = tmp_path / "Market_Comps.csv"
    comps_csv.write_text("Set,Player,Raw_Price\n", encoding="utf-8")

    monkeypatch.setattr(hub, "COLLECTION_HISTORY_FILE", hist_csv)
    monkeypatch.setattr(hub, "MARKET_COMPS_CACHE_FILE", comps_csv)
    monkeypatch.setattr(hub, "MARKET_ALERTS_FILE", tmp_path / "market_alerts.json")
    monkeypatch.setattr(hub, "MARKET_SETTINGS_FILE", tmp_path / "market_alert_settings.json")
    monkeypatch.setattr(db, "load_inventory_df", lambda *_a, **_kw: pd.DataFrame())

    st1, p1 = _invoke_get(hub, "/api/market-data")
    assert st1 == 200
    assert isinstance(p1.get("history"), list)
    assert len(p1["history"]) == 1

    st2, p2 = _invoke_get(hub, "/api/analytics/inventory-value")
    assert st2 == 200
    assert p2.get("success") is True


def test_deep_dive_save_assisted_snap_revert_session_and_learning_status_api(tmp_path, monkeypatch):
    import numpy as np
    import pandas as pd
    from PIL import Image, ImageDraw
    import Core.config as cfg
    import Core.database as db
    import Core.image_deskew as idesk
    import Core.vision_grader as vg
    import launch_tabulas_hub as hub

    base_dir = tmp_path / "base"
    set_lib = tmp_path / "set_lib"
    arc_dir = tmp_path / "archive"
    cache_dir = base_dir / "Cache"
    reviewed_dir = set_lib / "_My_Collection" / "2026_Topps_Baseball"
    reviewed_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    arc_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "DATA_DIR", base_dir / "Data")
    monkeypatch.setattr(cfg, "CACHE_DIR", cache_dir)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", reviewed_dir.parent)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", arc_dir)
    if hasattr(cfg, "RAW_ORIGINALS_ARCHIVE_ROOT"):
        monkeypatch.setattr(cfg, "RAW_ORIGINALS_ARCHIVE_ROOT", arc_dir / "_Raw_Originals")
    monkeypatch.setattr(idesk, "CACHE_SESSION_SNAPSHOTS_DIR", cache_dir / "Session_Undo")
    monkeypatch.setattr(vg, "REVIEWED_CARDS_DIR", reviewed_dir.parent)
    monkeypatch.setattr(vg, "ARCHIVE_DIR", arc_dir)
    monkeypatch.setattr(vg, "CACHE_GRADING_DIAGNOSTICS_DIR", cache_dir / "Grading_Diagnostics")
    monkeypatch.setattr(vg, "CACHE_GRADING_FEEDBACK_DIR", cache_dir / "Grading_Feedback")
    monkeypatch.setattr(vg, "GRADING_FEEDBACK_LOG_FILE", cache_dir / "grading_feedback_log.jsonl")
    monkeypatch.setattr(vg, "LEARNED_SET_PRIORS_FILE", cache_dir / "learned_set_priors.json")

    def _make_card(path: Path, inner_col=(40, 120, 210)):
        im = Image.new("RGB", (500, 700), (22, 24, 28))
        d = ImageDraw.Draw(im)
        d.rectangle([50, 50, 449, 649], fill=(242, 240, 234), outline=(190, 190, 190), width=2)
        d.rectangle([90, 95, 409, 604], fill=inner_col)
        im.save(path, format="JPEG", quality=95)

    f_path = reviewed_dir / "SKU001_F.jpg"
    b_path = reviewed_dir / "SKU001_B.jpg"
    _make_card(f_path, (30, 110, 200))
    _make_card(b_path, (180, 140, 70))
    orig_front_bytes = f_path.read_bytes()

    inv_csv = base_dir / "Data" / "Inventory.csv"
    inv_csv.parent.mkdir(parents=True, exist_ok=True)
    inv_df = pd.DataFrame([{
        "SKU": "SKU001",
        "Status": "In Stock",
        "Set": "2026 Topps Baseball",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Test Player",
        "Front_File": "SKU001_F.jpg",
        "Back_File": "SKU001_B.jpg",
        "Card_Size": "Standard",
        "Est_PSA": "9",
        "Est_BGS": "9.0",
        "Sub_Centering": "9.0",
        "Sub_Corners": "9.0",
        "Sub_Edges": "9.0",
        "Sub_Surface": "9.0",
    }])
    inv_df.to_csv(inv_csv, index=False)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_csv)
    monkeypatch.setattr(db, "load_inventory_df", lambda *_a, **_kw: pd.read_csv(inv_csv, dtype=str).fillna(""))
    monkeypatch.setattr(db, "save_inventory_df", lambda df_in, **_kw: (df_in.to_csv(inv_csv, index=False), df_in)[1])
    monkeypatch.setattr(vg, "load_inventory_df", lambda *_a, **_kw: pd.read_csv(inv_csv, dtype=str).fillna(""))

    # 1. Read-only Assisted Edge Snap
    st_snap, res_snap = _invoke_post(hub, "/api/grading/assisted-edge-snap", {
        "targetType": "inventory",
        "sku": "SKU001",
        "side": "Front",
        "rough_outer_rect_norm": [0.09, 0.065, 0.91, 0.935],
    })
    assert st_snap == 200
    assert res_snap.get("success") is True
    assert len(res_snap.get("snapped_outer_rect_norm") or []) == 4
    assert f_path.read_bytes() == orig_front_bytes

    # 2. Unified Deep-Dive Save with session_id + assisted snap telemetry + mirroring
    sess_id = "test_sess_ui_ops"
    st_save, res_save = _invoke_post(hub, "/api/grading/deep-dive-save", {
        "targetType": "inventory",
        "sku": "SKU001",
        "session_id": sess_id,
        "side": "Front",
        "straighten_deg": 1.2,
        "crop_mode": "auto",
        "mirror_straighten": True,
        "mirror_outer_corners": True,
        "outer_card_rect_norm": res_snap["snapped_outer_rect_norm"],
        "used_assisted_snap": True,
        "edge_telemetry": res_snap["edge_telemetry"],
        "edge_confidence": res_snap["edge_confidence"],
    })
    assert st_save == 200
    assert res_save.get("success") is True
    assert res_save.get("has_session_snapshot") is True
    assert abs(res_save["diagnostics"]["transform_state"]["front"]["straighten_deg"] - 1.2) < 1e-4
    assert abs(res_save["diagnostics"]["transform_state"]["back"]["straighten_deg"] - (-1.2)) < 1e-4

    # 3. Learning status surfaces assisted_edge_snap_priors
    st_learn, res_learn = _invoke_get(hub, "/api/grading/learning-status")
    assert st_learn == 200
    assert res_learn.get("assisted_edge_snap_edits", 0) >= 1

    # 4. Revert Session restores pre-session bytes cleanly
    st_rev, res_rev = _invoke_post(hub, "/api/grading/revert-session", {
        "targetType": "inventory",
        "sku": "SKU001",
        "session_id": sess_id,
    })
    assert st_rev == 200
    assert res_rev.get("success") is True
    assert res_rev.get("has_session_snapshot") is False
    assert f_path.read_bytes() == orig_front_bytes




