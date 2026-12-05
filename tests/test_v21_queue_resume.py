from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Core import global_scan_queue as gsq
from Core import scope_staging as ss
import launch_tabulas_hub as hub


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "tabulas_base"
    data_dir = base_dir / "Data"
    cache_sys_dir = base_dir / "Cache" / "System"
    logs_dir = base_dir / "Logs" / "Logs"
    set_lib_dir = tmp_path / "SetLibrary"
    batches_dir = set_lib_dir / "_My_Collection"
    incoming_dir = set_lib_dir / "Unprocessed_Cards"
    archive_dir = tmp_path / "Archive"

    for d in (data_dir, cache_sys_dir, logs_dir, batches_dir, incoming_dir, archive_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_STAGE2_IN_PROCESS", "1")

    db_path = cache_sys_dir / "global_scan_queue.sqlite3"
    assignments_path = data_dir / "batch_scope_assignments.json"

    monkeypatch.setattr(ss, "get_assignments_path", lambda: assignments_path)
    monkeypatch.setattr(ss, "_get_live_batches_dir", lambda: batches_dir)
    monkeypatch.setattr(ss, "_get_live_scan_roots", lambda scan_roots=None: [incoming_dir])
    monkeypatch.setattr(gsq, "resolve_queue_db_path", lambda db_path_arg=None: Path(db_path_arg) if db_path_arg else db_path)
    monkeypatch.setattr(gsq, "_resolve_live_batches_dir", lambda: batches_dir)
    ss.clear_scope_staging_caches()

    return {
        "base_dir": base_dir,
        "data_dir": data_dir,
        "db_path": db_path,
        "batches_dir": batches_dir,
        "incoming_dir": incoming_dir,
        "assignments_path": assignments_path,
    }


def _seed_mid_slice_interrupted_db(env: dict[str, Path]) -> str:
    batch_name = "TestBatch_Interrupted_21"
    batch_in = env["incoming_dir"] / batch_name
    batch_out = env["batches_dir"] / batch_name
    batch_in.mkdir(parents=True, exist_ok=True)
    batch_out.mkdir(parents=True, exist_ok=True)

    # Create 8 dummy scan pairs in incoming so discovery sees the batch
    for idx in range(97, 105):
        (batch_in / f"card_{idx:04d}_F.jpg").write_bytes(b"F")
        (batch_in / f"card_{idx:04d}_B.jpg").write_bytes(b"B")

    # Persist scope assignment in Data/batch_scope_assignments.json
    ss.save_scope_assignments(
        {
            batch_name: {
                "batch_name": batch_name,
                "batting_order": 1,
                "scope_mode": "scoped",
                "scope_filters": [{"set_name": "2024 Topps", "subsets": [], "parallels": []}],
                "preset_name": "TestPreset",
            }
        }
    )

    gsq.init_queue_db(env["db_path"])
    conn = sqlite3.connect(str(env["db_path"]))
    try:
        conn.execute(
            """
            INSERT INTO scan_batches (
                batch_name, folder_path, out_dir, batting_order, status,
                scope_mode, scope_filters_json, total_cards, first_sku, last_sku, created_at, updated_at
            ) VALUES (?, ?, ?, 1, 'running', 'scoped', '[]', 8, '97', '104', 1000.0, 1000.0)
            """,
            (batch_name, str(batch_in), str(batch_out)),
        )
        # Cards 97..100 done (97, 98 confirmed Needs_Review=False without Stage2_Status=done; 99, 100 Needs_Review=True)
        for scan_i, sku_num in enumerate(range(97, 105), start=1):
            sku_s = str(sku_num)
            if sku_num <= 100:
                needs_rev = "False" if sku_num <= 98 else "True"
                mrow = {
                    "SKU": sku_s,
                    "Needs_Review": needs_rev,
                    "Is_Graded": "False",
                    "Est_PSA": "",
                    "Stage2_Status": "",
                }
                unit_obj = {
                    "front_path": str(batch_in / f"card_{sku_num:04d}_F.jpg"),
                    "back_path": str(batch_in / f"card_{sku_num:04d}_B.jpg"),
                }
                conn.execute(
                    """
                    INSERT INTO scan_card_items (
                        batch_name, batting_order, scan_index, source_key,
                        unit_json, preassigned_sku, status,
                        worker_id, worker_pid, claimed_at, completed_at, manifest_row_json
                    ) VALUES (?, 1, ?, ?, ?, ?, 'done', 'slot_1', 999999, 1000.0, 1005.0, ?)
                    """,
                    (
                        batch_name,
                        scan_i,
                        f"key_{sku_s}",
                        json.dumps(unit_obj),
                        sku_s,
                        json.dumps(mrow),
                    ),
                )
            else:
                # Cards 101..104 claimed by dead PID 999999
                unit_obj = {
                    "front_path": str(batch_in / f"card_{sku_num:04d}_F.jpg"),
                    "back_path": str(batch_in / f"card_{sku_num:04d}_B.jpg"),
                }
                conn.execute(
                    """
                    INSERT INTO scan_card_items (
                        batch_name, batting_order, scan_index, source_key,
                        unit_json, preassigned_sku, status,
                        worker_id, worker_pid, claimed_at, heartbeat_at
                    ) VALUES (?, 1, ?, ?, ?, ?, 'claimed', 'slot_1', 999999, 1000.0, 1000.0)
                    """,
                    (
                        batch_name,
                        scan_i,
                        f"key_{sku_s}",
                        json.dumps(unit_obj),
                        sku_s,
                    ),
                )
        conn.commit()
    finally:
        conn.close()

    # Stamp .batch_processing.lock to simulate active lock
    (batch_out / ".batch_processing.lock").write_text("locked", encoding="utf-8")
    return batch_name


def test_http_state_and_resume_recovers_dead_pid_and_reconciles_stage2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    batch_name = _seed_mid_slice_interrupted_db(env)

    # Stub worker spawners so we don't launch real background subprocesses
    s1_spawn_calls: list[dict] = []
    s2_spawn_calls: list[dict] = []
    monkeypatch.setattr(
        gsq,
        "_is_worker_pid_alive",
        lambda pid: False if int(pid or 0) == 999999 else True,
    )
    import cli as _cli_mod

    monkeypatch.setattr(
        _cli_mod,
        "ensure_global_scan_queue_workers",
        lambda **kwargs: (s1_spawn_calls.append(kwargs) or {"ok": True, "workers_started": 1}),
    )
    monkeypatch.setattr(
        gsq,
        "ensure_stage2_polish_workers",
        lambda **kwargs: (s2_spawn_calls.append(kwargs) or {"ok": True, "workers_started": 2}),
    )

    # Start isolated HTTP server on ephemeral port (never port 5000!)
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    import threading

    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        # 1. GET /api/scan-staging/state must detect dead PID 999999, release 4 claimed -> pending,
        #    and report active_workers=0, can_resume=True, remaining_cards=4, queue_state='paused_or_interrupted'
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/scan-staging/state", timeout=5) as resp:
            assert resp.status == 200
            st = json.loads(resp.read().decode("utf-8"))

        qsum = st["active_queue_summary"]
        assert qsum["active_workers"] == 0
        assert qsum["can_resume"] is True
        assert qsum["queue_state"] == "paused_or_interrupted"
        assert qsum["remaining_cards"] == 4
        assert qsum["completed_cards"] == 4
        assert qsum["pending_cards"] == 4
        assert qsum["claimed_cards"] == 0
        assert qsum["stage2_unqueued_confirmed"] == 2

        # 2. POST /api/scan-staging/resume recovers claimed cards, backfills Stage-2 for SKUs 97 & 98,
        #    preserves preassigned SKUs [97..104] without duplicates, and keeps batch_scope_assignments.json
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/scan-staging/resume",
            data=json.dumps({"auto_spawn_workers": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            res_body = json.loads(resp.read().decode("utf-8"))

        assert res_body["ok"] is True
        assert res_body["resume_result"]["reconcile_result"]["reconciled_stage2"] == 2
        assert len(s1_spawn_calls) == 1
        assert len(s2_spawn_calls) == 1

        # Verify SKUs [97..104] are intact and not duplicated
        conn = sqlite3.connect(str(env["db_path"]))
        try:
            skus = [
                r[0]
                for r in conn.execute(
                    "SELECT preassigned_sku FROM scan_card_items WHERE batch_name = ? ORDER BY scan_index ASC",
                    (batch_name,),
                ).fetchall()
            ]
            assert skus == [str(i) for i in range(97, 105)]

            s2_skus = [
                r[0]
                for r in conn.execute(
                    "SELECT sku FROM stage2_polish_queue WHERE batch_name = ? ORDER BY s2_id ASC",
                    (batch_name,),
                ).fetchall()
            ]
            assert s2_skus == ["97", "98"]
        finally:
            conn.close()

        # Verify batch_scope_assignments.json is 100% preserved
        saved_assign = json.loads(env["assignments_path"].read_text(encoding="utf-8"))
        assert batch_name in saved_assign

        # 3. POST /api/scan-staging/pause sets pause flag and reports can_resume=True, active_workers=0
        req_pause = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/scan-staging/pause",
            data=json.dumps({"reason": "Test pause"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_pause, timeout=5) as resp:
            assert resp.status == 200
            pause_body = json.loads(resp.read().decode("utf-8"))
        assert pause_body["active_queue_summary"]["is_paused"] is True
        assert pause_body["active_queue_summary"]["can_resume"] is True
        assert pause_body["active_queue_summary"]["active_workers"] == 0

        # 4. POST /api/scan-staging/reset-queue clears DB while 100% preserving batch_scope_assignments.json
        req_reset = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/scan-staging/reset-queue",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_reset, timeout=5) as resp:
            assert resp.status == 200
            reset_body = json.loads(resp.read().decode("utf-8"))
        assert reset_body["ok"] is True
        assert not env["db_path"].exists()
        assert env["assignments_path"].is_file()
        assert batch_name in json.loads(env["assignments_path"].read_text(encoding="utf-8"))
    finally:
        server.shutdown()
        server.server_close()
