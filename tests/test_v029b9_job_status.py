from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_job_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base_dir = tmp_path / "hub"
    lib_dir = tmp_path / "lib"
    arc_dir = tmp_path / "arc"
    vault_dir = tmp_path / "vault"
    for d in (base_dir, lib_dir, arc_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "1")

    import Core.config as cfg
    import Core.health_checks as hc
    import cli

    cache_sys = base_dir / "Cache" / "System"
    logs_root = base_dir / "Logs"
    cache_sys.mkdir(parents=True, exist_ok=True)
    logs_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cfg, "LOGS_ROOT_DIR", logs_root)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(cli, "BASE_DIR", base_dir)
    monkeypatch.setattr(cli, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cli, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(cli, "ACTIVE_JOB_STATE_FILE", cache_sys / "active_job_state.json")
    monkeypatch.setattr(cli, "ACTIVE_JOB_LOG_FILE", cache_sys / "active_job.log")

    hc._PROGRESS_TRACKER = None
    yield tmp_path
    hc._PROGRESS_TRACKER = None


def test_atomic_write_json_and_text_no_tmp_leftover(tmp_path: Path) -> None:
    from Core.job_checkpoints import atomic_write_json, atomic_write_text

    jp = tmp_path / "hub" / "Cache" / "System" / "sample_state.json"
    atomic_write_json(jp, {"status": "RUNNING", "current": 5, "total": 20})
    assert json.loads(jp.read_text(encoding="utf-8"))["current"] == 5

    atomic_write_json(jp, {"status": "COMPLETED", "current": 20, "total": 20})
    assert json.loads(jp.read_text(encoding="utf-8"))["status"] == "COMPLETED"

    tp = tmp_path / "hub" / "Cache" / "System" / "sample.txt"
    atomic_write_text(tp, "hello atomic")
    assert tp.read_text(encoding="utf-8") == "hello atomic"
    assert list(jp.parent.glob("*.tmp")) == []


def test_unified_live_jobs_schema_and_ordering(monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.health_checks as hc
    import cli

    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid) == os.getpid())
    now = time.time()

    cli.get_lane_state_file("slot_1").write_text(
        json.dumps({"job_id": "slot_1:tcdb_scrape:100", "lane": "slot_1", "job_type": "tcdb_scrape", "title": "Scrape Set", "status": "RUNNING", "current": 5, "total": 10, "start_epoch": now - 10, "updated_epoch": now, "pid": os.getpid()}),
        encoding="utf-8",
    )
    cli.get_lane_state_file("slot_3").write_text(
        json.dumps({"job_id": "slot_3:scan_ingest:101", "lane": "slot_3", "job_type": "scan_ingest", "title": "Ingest", "status": "PAUSED", "current": 12, "total": 40, "start_epoch": now - 20, "updated_epoch": now, "pid": os.getpid()}),
        encoding="utf-8",
    )
    cli.get_lane_pause_file("slot_3").write_text('{"reason":"Paused"}', encoding="utf-8")
    cli.get_lane_queue_file("slot_1").write_text(
        json.dumps([{"queue_id": "q1", "job_type": "tcdb_upgrade", "title": "Upgrade Queued", "queued_at": "2026-12-07 15:00:00"}]),
        encoding="utf-8",
    )
    # 12 terminal jobs across extra slots -> capped to <=10 terminal
    for idx in range(12):
        slot_k = f"slot_3__p{idx + 2}"
        cli.get_lane_state_file(slot_k).write_text(
            json.dumps({"job_id": f"{slot_k}:scan_ingest:{200 + idx}", "lane": slot_k, "job_type": "scan_ingest", "status": "COMPLETED" if idx % 2 == 0 else "FAILED", "current": 10, "total": 10, "start_epoch": now - 100, "updated_epoch": now - (30 + idx)}),
            encoding="utf-8",
        )

    # Mock get_all_lanes_state to include our synthetic parallel terminal slots
    orig_get_all = cli.get_all_lanes_state

    def _patched_all():
        res = orig_get_all()
        pws = list(res["slot_3"].get("parallel_workers") or [])
        for idx in range(12):
            slot_k = f"slot_3__p{idx + 2}"
            pws.append(json.loads(cli.get_lane_state_file(slot_k).read_text(encoding="utf-8")))
        res["slot_3"]["parallel_workers"] = pws
        return res

    monkeypatch.setattr(cli, "get_all_lanes_state", _patched_all)

    # Write >60 log lines to slot_1 to verify <= 50 recent_logs cap
    cli.get_lane_log_file("slot_1").write_text("\n".join(f"line {i}" for i in range(75)), encoding="utf-8")

    res = hc.build_live_jobs(cli_mod=cli)
    assert res["ok"] is True
    assert res["active_job_id"] == "slot_1:tcdb_scrape:100"
    statuses = [j["status"] for j in res["jobs"]]
    assert statuses[:3] == ["running", "paused", "queued"]
    terminal = [s for s in statuses if s in ("completed", "failed")]
    assert len(terminal) == 10

    for j in res["jobs"]:
        assert {"job_id", "task_type", "title", "lane", "stage", "completed", "total", "percent", "status", "started_at", "updated_at", "recent_logs"} <= set(j.keys())
    assert len(res["jobs"][0]["recent_logs"]) == 50


def test_pause_resume_clears_stale_flags_and_keeps_progress_monotonic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.global_scan_queue as gsq
    import Core.health_checks as hc
    import cli

    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid) == os.getpid())
    db_p = tmp_path / "hub" / "Cache" / "System" / "global_scan_queue.sqlite"
    monkeypatch.setattr(gsq, "resolve_queue_db_path", lambda _p=None: db_p)

    # Start running scan_ingest job on slot_3
    cli.write_job_state(
        "RUNNING",
        "scan_ingest",
        "Batch Alpha",
        current=12,
        total=40,
        current_item="Embedding fronts 12/40",
        pid=os.getpid(),
        lane="slot_3",
        start_epoch=1733612345.0,
    )
    job_before = hc.get_job_for_lane("slot_3", cli_mod=cli)
    assert job_before is not None
    jid = job_before["job_id"]
    assert jid == "slot_3:scan_ingest:1733612345"
    assert job_before["completed"] == 12 and job_before["total"] == 40

    # Pause via job_id resolution + set queue-level pause flag
    assert hc.resolve_job_lane({"job_id": jid}) == "slot_3"
    cli.pause_active_job(lane="slot_3", reason="User pause")
    gsq._write_queue_pause_flag(db_p, reason="Queue paused")
    assert gsq._is_queue_pause_flag_set(db_p) is True

    # Simulate stale PAUSED in active_job_state.json after pause flag is removed
    cli.resume_active_job(lane="slot_3")
    assert gsq._is_queue_pause_flag_set(db_p) is False
    assert not cli.get_lane_pause_file("slot_3").exists()
    st_disk = json.loads(cli.get_lane_state_file("slot_3").read_text(encoding="utf-8"))
    st_active = json.loads(cli.ACTIVE_JOB_STATE_FILE.read_text(encoding="utf-8"))
    assert st_disk["status"] == "RUNNING"
    assert st_active["status"] == "RUNNING"
    assert st_disk["job_id"] == jid

    # Simulate resumed worker momentarily emitting current=0, total=1 or current=0, total=40
    cli.write_job_state(
        "RUNNING",
        "scan_ingest",
        "Batch Alpha",
        current=0,
        total=1,
        current_item="Resuming...",
        pid=os.getpid(),
        lane="slot_3",
        start_epoch=1733612345.0,
    )
    job_after = hc.get_job_for_lane("slot_3", cli_mod=cli)
    assert job_after is not None
    assert job_after["job_id"] == jid
    assert job_after["completed"] == 12
    assert job_after["total"] == 40
    assert job_after["percent"] == 30.0


def test_http_jobs_live_pause_resume_by_job_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import Core.health_checks as hc
    import cli
    import launch_tabulas_hub as hub

    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid) == os.getpid())
    cli.write_job_state(
        "RUNNING",
        "tcdb_scrape",
        "Scrape Test",
        current=3,
        total=10,
        current_item="Card 3/10",
        pid=os.getpid(),
        lane="slot_1",
        start_epoch=1733612500.0,
    )

    class _H(hub._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses: list[tuple[int, object]] = []
            self.headers: dict[str, str] = {}
            self.wfile = io.BytesIO()
            self._last_http_status = 200

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

    h_live = _H()
    h_live.path = "/api/jobs/live"
    h_live._do_get_inner()
    st_l, body_l = h_live.responses[0]
    assert st_l == 200 and body_l["ok"] is True
    jid = body_l["active_job_id"]
    assert jid == "slot_1:tcdb_scrape:1733612500"

    # Pause by job_id
    raw_p = json.dumps({"job_id": jid, "reason": "Manual pause"}).encode("utf-8")
    h_p = _H()
    h_p.path = "/api/jobs/pause"
    h_p.headers = {"Content-Length": str(len(raw_p))}
    h_p.rfile = io.BytesIO(raw_p)
    h_p._do_post_inner()
    st_p, body_p = h_p.responses[0]
    assert st_p == 200 and body_p["ok"] is True
    assert body_p["job"]["job_id"] == jid
    assert body_p["job"]["status"] == "paused"

    # Resume by job_id
    raw_r = json.dumps({"job_id": jid}).encode("utf-8")
    h_r = _H()
    h_r.path = "/api/jobs/resume"
    h_r.headers = {"Content-Length": str(len(raw_r))}
    h_r.rfile = io.BytesIO(raw_r)
    h_r._do_post_inner()
    st_r, body_r = h_r.responses[0]
    assert st_r == 200 and body_r["ok"] is True
    assert body_r["job"]["job_id"] == jid
    assert body_r["job"]["status"] == "running"
    assert body_r["job"]["completed"] == 3 and body_r["job"]["total"] == 10
