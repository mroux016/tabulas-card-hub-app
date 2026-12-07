from __future__ import annotations

"""
tests/test_v28_beta3_reprocess_and_process_hotfix.py — 100% `%TEMP%`-isolated regression suite for `v0.28.0-beta.3`:
  1. Legacy `v0.27`-schema `global_scan_queue.sqlite3` (WITHOUT `priority_lane`, `stack_id`, `stack_role`,
     `stack_count`, `stack_seq`, `excluded_identities_json`, `unknown_card`, `allow_cardsight` columns, and WITH
     `queue_control.paused = 1` + `global_scan_queue.pause.json` + paused lane flag) upgraded seamlessly in-place
     without `sqlite3.OperationalError: no such column: priority_lane`, auto-unpaused (`paused == 0`), and executed
     end-to-end through `POST /api/scan-staging/process` (and `/api/scan-staging/start`) + `cli.py` worker execution!
  2. `POST /api/batches/reprocess-from-scratch` on a `v0.27`-schema + `paused=1` DB with space-vs-underscore batch
     names (`Batches/Toploaders_-_12022026_-_201103` vs `Incoming_Scans/Toploaders - 12022026 - 201103` +
     `_Quarantine_Multifeeds/Toploaders - 12022026 - 201103` + `batch_scope_assignments.json`), verifying zero
     duplicate underscored folders/keys, `keep_manual_overrides=True` preservation, auto-unpause, and full `cli.py`
     worker completion!
  3. Clearing an uncommitted batch via `POST /api/batches/clear`, restoring raw scans from `Archive/Raw_Scans/<spaced>`,
     purging stale SQLite `READY_FOR_REVIEW`/`COMPLETED`/`CANCELLED` rows (verifying explicit `COMMIT;` persistence on
     `isolation_level=None`), and processing cleanly without silent `already_done_keys` skips!
  4. `_build_tabulas_react_html_v2(Path('App.jsx'))` + UI wiring verification (toast `zIndex: 100100` > modal `100020`,
     inline `reprocessModalError`, `staging-error-banner`, and unassigned auto-stage Process guards).
"""

import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any

# Strictly isolate `sys.path` and initial env to `App_Hotfix` + `%TEMP%` BEFORE importing `Core` / `cli` / `launch_tabulas_hub`!
_HOTFIX_ROOT = Path(__file__).resolve().parent.parent
sys.path[:] = [
    str(_HOTFIX_ROOT),
    *[
        p
        for p in sys.path
        if str(Path(p).resolve() if p else "").lower()
        not in {r"c:\tabulas card hub\app", r"c:\tabulas card hub\app_sandbox"}
        and str(p).lower() != str(_HOTFIX_ROOT).lower()
    ],
]
_BOOT_TMP = Path(tempfile.gettempdir()) / "tabulas_v28_beta3_boot_sandbox"
_BOOT_TMP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("CARDS_BASE_DIR", str(_BOOT_TMP / "hub"))
os.environ.setdefault("TABULAS_SET_LIBRARY_DIR", str(_BOOT_TMP / "lib"))
os.environ.setdefault("TABULAS_ARCHIVE_DIR", str(_BOOT_TMP / "arc"))

import cv2
import numpy as np
import pandas as pd
import pytest


_LEGACY_V27_SCHEMA_SQL = """
CREATE TABLE scan_batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_name TEXT UNIQUE NOT NULL,
    folder_path TEXT NOT NULL DEFAULT '',
    out_dir TEXT NOT NULL DEFAULT '',
    batting_order INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'staged',
    scope_mode TEXT NOT NULL DEFAULT 'unscoped_auto',
    scope_filters_json TEXT NOT NULL DEFAULT '[]',
    batch_config_json TEXT NOT NULL DEFAULT '{}',
    shared_learned_state_json TEXT NOT NULL DEFAULT '{}',
    total_cards INTEGER NOT NULL DEFAULT 0,
    pre_quarantined_count INTEGER NOT NULL DEFAULT 0,
    first_sku TEXT NOT NULL DEFAULT '',
    last_sku TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL DEFAULT 0.0,
    completed_at REAL
);

CREATE TABLE scan_card_items (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_name TEXT NOT NULL,
    batting_order INTEGER NOT NULL DEFAULT 1,
    scan_index INTEGER NOT NULL,
    preassigned_sku TEXT UNIQUE NOT NULL,
    source_key TEXT NOT NULL DEFAULT '',
    unit_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    worker_id TEXT,
    worker_pid INTEGER,
    claimed_at REAL,
    heartbeat_at REAL,
    completed_at REAL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    manifest_row_json TEXT,
    item_metadata_json TEXT,
    card_geometry_json TEXT,
    phase_timings_json TEXT,
    error_msg TEXT,
    UNIQUE(batch_name, scan_index),
    FOREIGN KEY(batch_name) REFERENCES scan_batches(batch_name) ON DELETE CASCADE
);

CREATE INDEX idx_scan_batches_order_status ON scan_batches(status, batting_order, batch_id);
CREATE INDEX idx_scan_items_claim ON scan_card_items(status, batting_order, batch_name, scan_index);
CREATE INDEX idx_scan_items_batch_scan ON scan_card_items(batch_name, scan_index);

CREATE TABLE queue_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    paused INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT 'Legacy paused state',
    updated_at REAL NOT NULL DEFAULT 1700000000.0
);
INSERT INTO queue_control (id, paused, reason, updated_at) VALUES (1, 1, 'Legacy v0.27 paused queue', 1700000000.0);
"""


def _setup_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    import Core.batch_processor as bp
    import Core.compute_backend as cb
    import Core.config as cfg
    import Core.database as db
    import Core.global_scan_queue as gsq
    import Core.review_api_helpers as rah
    import Core.scope_staging as ss
    import Core.vision_grader as vg
    import cli
    import launch_tabulas_hub as hub

    hub_dir = tmp_path / "hub"
    lib_dir = tmp_path / "lib"
    arc_dir = tmp_path / "arc"
    arc_raw_scans = arc_dir / "Raw_Scans"

    batches_dir = lib_dir / "Unprocessed_Cards" / "Batches"
    incoming_dir = lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scans = hub_dir / "Raw_Scans"
    reviewed_dir = lib_dir / "_My_Collection"
    ref_dir = lib_dir / "Reference_Library"
    inv_dir = hub_dir / "Data" / "Inventory_Management"
    inv_file = inv_dir / "Inventory.csv"
    active_batch_file = hub_dir / "Cache" / "Inventory" / "Active_Staging_Batch.csv"
    sku_counter_file = inv_dir / ".sku_counter.json"
    chk_dir = hub_dir / "Data" / "Checklists_and_Resources"
    chk_path = chk_dir / "Master_Checklist.csv"
    set_chk_dir = chk_dir / "Set_Checklists"
    logs_dir = hub_dir / "Cache" / "System"
    diag_dir = hub_dir / "Cache" / "Grading_Diagnostics"
    daily_logs = hub_dir / "Logs" / "Logs"
    reports_dir = hub_dir / "Logs" / "Reports"

    for p in (
        batches_dir,
        incoming_dir,
        fallback_scans,
        reviewed_dir,
        ref_dir,
        inv_dir,
        active_batch_file.parent,
        set_chk_dir,
        logs_dir,
        diag_dir,
        daily_logs,
        reports_dir,
        arc_raw_scans,
        hub_dir / "Data",
    ):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")
    monkeypatch.setenv("TABULAS_STAGE2_IN_PROCESS", "1")
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))

    for mod in (cfg, db, bp, vg, cli, hub):
        for attr, val in (
            ("BASE_DIR", hub_dir),
            ("DATA_DIR", hub_dir / "Data"),
            ("SET_LIBRARY_ROOT", lib_dir),
            ("ARCHIVE_DIR", arc_dir),
            ("ARCHIVE_SCAN_PATH", arc_raw_scans),
            ("ARCHIVE_LOGS_DIR", arc_dir / "Logs"),
            ("BATCHES_DIR", batches_dir),
            ("INPUT_PATH", incoming_dir),
            ("FALLBACK_SCAN_PATH", fallback_scans),
            ("REVIEWED_CARDS_DIR", reviewed_dir),
            ("REFERENCE_TEMPLATES_DIR", ref_dir),
            ("SET_LIBRARY_DIR", ref_dir),
            ("INVENTORY_DIR", inv_dir),
            ("INVENTORY_FILE", inv_file),
            ("ACTIVE_BATCH_FILE", active_batch_file),
            ("SKU_COUNTER_FILE", sku_counter_file),
            ("CHECKLIST_PATH", chk_path),
            ("SET_CHECKLISTS_DIR", set_chk_dir),
            ("LOGS_DIR", logs_dir),
            ("CACHE_DIR", hub_dir / "Cache"),
            ("CACHE_SYSTEM_DIR", logs_dir),
            ("CACHE_GRADING_DIAGNOSTICS_DIR", diag_dir),
            ("DAILY_LOGS_ROOT", daily_logs),
            ("REPORTS_DIR", reports_dir),
            ("ACTIVE_JOB_STATE_FILE", logs_dir / "active_job_state.json"),
            ("ACTIVE_JOB_LOG_FILE", logs_dir / "active_job_terminal.log"),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", logs_dir / "compute_settings.json", raising=False)
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", logs_dir / "gpu_claims.json", raising=False)
    monkeypatch.setattr(cfg, "get_legacy_archive_fallback_dirs", lambda: [], raising=False)
    monkeypatch.setattr(db, "get_legacy_archive_fallback_dirs", lambda: [], raising=False)

    # Seed lightweight `%TEMP%` Master_Checklist.csv & Inventory.csv for worker boot
    pd.DataFrame(
        [
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Attributes": "",
                "Print Run": "",
            },
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Rainbow Foil",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Attributes": "",
                "Print Run": "",
            },
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "2",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Attributes": "",
                "Print Run": "",
            },
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "3",
                "Player": "Bobby Witt Jr.",
                "Team": "Kansas City Royals",
                "Attributes": "",
                "Print Run": "",
            },
        ]
    ).to_csv(chk_path, index=False, encoding="utf-8-sig")
    pd.DataFrame(columns=["SKU", "Set", "Subset", "Card Number", "Player", "Status"]).to_csv(
        inv_file, index=False, encoding="utf-8-sig"
    )

    gsq._INITIALIZED_DB_PATHS.clear()
    gsq.set_stage2_polish_fn(None)
    ss.clear_scope_staging_caches()
    rah._MANIFEST_MEM_CACHE.clear()
    rah._ITEMS_META_MEM_CACHE.clear()

    return {
        "hub": hub_dir,
        "lib": lib_dir,
        "arc": arc_dir,
        "arc_raw_scans": arc_raw_scans,
        "batches": batches_dir,
        "incoming": incoming_dir,
        "logs_dir": logs_dir,
        "db_path": logs_dir / "global_scan_queue.sqlite3",
        "chk_path": chk_path,
        "inv_file": inv_file,
    }


def _draw_scan_pair(folder: Path, idx_1based: int, *, seed: int = 100) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    H, W = 380, 276
    f_im = np.full((H, W, 3), 18, dtype=np.uint8)
    b_im = np.full((H, W, 3), 18, dtype=np.uint8)
    f_im[22:358, 22:254] = (238, 238, 238)
    rng = np.random.RandomState(seed + idx_1based * 17)
    patch = cv2.resize(rng.randint(35, 210, size=(24, 18, 3), dtype=np.uint8), (180, 260), interpolation=cv2.INTER_NEAREST)
    f_im[58:318, 48:228] = patch
    cv2.putText(f_im, f"#{idx_1based}", (60, 48), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (20, 20, 20), 2)

    b_im[22:358, 22:254] = (230, 228, 222)
    cv2.putText(b_im, f"NO. {idx_1based}", (40, 56), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (20, 20, 20), 2)

    f_p = folder / f"TL_{idx_1based:04d}_F.png"
    b_p = folder / f"TL_{idx_1based:04d}_B.png"
    cv2.imwrite(str(f_p), f_im)
    cv2.imwrite(str(b_p), b_im)
    return f_p, b_p


def _create_legacy_v27_paused_db(db_path: Path, *, seed_stale_batch: str = "") -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(_LEGACY_V27_SCHEMA_SQL)
        if seed_stale_batch:
            conn.execute(
                """
                INSERT INTO scan_batches (batch_name, folder_path, out_dir, batting_order, status, scope_mode, total_cards, first_sku, last_sku, created_at, updated_at, completed_at)
                VALUES (?, '', '', 1, 'READY_FOR_REVIEW', 'unscoped_auto', 2, '0000001', '0000002', 1700000000.0, 1700000010.0, 1700000010.0)
                """,
                (seed_stale_batch,),
            )
            conn.execute(
                """
                INSERT INTO scan_card_items (batch_name, batting_order, scan_index, preassigned_sku, source_key, status)
                VALUES (?, 1, 0, '0000001', 'TL_0001_F.png+TL_0001_B.png', 'done'),
                       (?, 1, 1, '0000002', 'TL_0002_F.png+TL_0002_B.png', 'done')
                """,
                (seed_stale_batch, seed_stale_batch),
            )
        conn.commit()
    finally:
        conn.close()
    (db_path.parent / "global_scan_queue.pause.json").write_text(
        json.dumps({"paused_at": "2026-12-05 23:00:00", "reason": "Paused before upgrade"}),
        encoding="utf-8",
    )


def _wire_inprocess_cli_worker_spawn(monkeypatch: pytest.MonkeyPatch, db_path: Path) -> dict[str, Any]:
    """
    Intercepts `cli.start_or_queue_background_job` for `scan_ingest` so `cli.ensure_global_scan_queue_workers`
    executes the real `cli._run_worker_job` consumer path in a background thread inside `%TEMP%` without
    spawning external OS processes or loading heavy neural ONNX weights!
    """
    import Core.batch_processor as bp
    import Core.global_scan_queue as gsq
    import cli

    tracker: dict[str, Any] = {"spawn_count": 0, "threads": [], "cards_identified": 0}

    def _fast_fake_micro_slice(
        *,
        batch_name: str,
        source_folder: Path,
        out_dir: Path,
        slice_items: list[dict[str, Any]],
        on_item_result_cb=None,
        **_kw,
    ) -> dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)
        prev_dir = out_dir / "_previews"
        prev_dir.mkdir(parents=True, exist_ok=True)
        cols = gsq._get_manifest_columns()
        players = ["Aaron Judge", "Shohei Ohtani", "Bobby Witt Jr."]
        for it in slice_items:
            s_idx = int(it["scan_index"])
            sku_s = str(it["preassigned_sku"])
            unit = it["unit"]
            p_nm = players[s_idx % len(players)]
            c_num = str((s_idx % 3) + 1)
            f_fn = f"2026_Topps_Series_1_Baseball_[Base]_{c_num}_{p_nm.replace(' ', '_')}_[{sku_s}]_F.png"
            b_fn = f"2026_Topps_Series_1_Baseball_[Base]_{c_num}_{p_nm.replace(' ', '_')}_[{sku_s}]_B.png"
            if getattr(unit, "front_path", None) and Path(unit.front_path).is_file():
                im = cv2.imread(str(unit.front_path))
                if im is not None:
                    cv2.imwrite(str(prev_dir / f"{sku_s}_F.webp"), im)
                    cv2.imwrite(str(prev_dir / f"{sku_s}_B.webp"), im)
            row = {c: "" for c in cols}
            row.update(
                {
                    "Scan_Order": str(s_idx + 1),
                    "SKU": sku_s,
                    "Status": "In Stock",
                    "Needs_Review": "False",
                    "Set": "2026 Topps Series 1 Baseball",
                    "Subset_Parallel": "Base",
                    "Card_Number": f"#{c_num}",
                    "Player": p_nm,
                    "Team": "New York Yankees" if c_num == "1" else "Los Angeles Dodgers",
                    "Copy_Number": "1",
                    "Grading_Notes": "Stage-1 Fast ID (grading deferred)",
                    "Template_Similarity": "0.960",
                    "OCR_Confidence": "220",
                    "OCR_Signals": "Exact",
                    "Front_File": f_fn,
                    "Back_File": b_fn,
                    "Source_Batch": batch_name,
                    "Source_PDF": str(it["source_key"]),
                    "Priority_Lane": str(it.get("priority_lane") or 2),
                    "Stack_ID": str(it.get("stack_id") or ""),
                    "Stack_Role": str(it.get("stack_role") or "leader"),
                    "Stack_Seq": str(it.get("stack_seq") or 1),
                    "Stack_Count": str(it.get("stack_count") or 1),
                    "Excluded_Identities": "[]",
                    "Unknown_Card": "False",
                }
            )
            imeta = {
                "sku": sku_s,
                "batch_name": batch_name,
                "scan_index": s_idx,
                "queue_order": s_idx + 1,
                "fast_id_only": True,
                "pending_rename": True,
                "deferred_front_file": f_fn,
                "deferred_back_file": b_fn,
                "preview_f_path": f"_previews/{sku_s}_F.webp",
                "preview_b_path": f"_previews/{sku_s}_B.webp",
                "raw_front_path": Path(unit.front_path).as_posix() if getattr(unit, "front_path", None) else "",
                "raw_back_path": Path(unit.back_path).as_posix() if getattr(unit, "back_path", None) else "",
            }
            tracker["cards_identified"] += 1
            if callable(on_item_result_cb):
                on_item_result_cb(
                    {
                        "item_id": int(it["item_id"]),
                        "scan_index": s_idx,
                        "preassigned_sku": sku_s,
                        "status": "done",
                        "manifest_row": row,
                        "item_metadata": imeta,
                        "card_geometry": {"schema_version": 1, **imeta},
                        "phase_timings": {"total_s": 0.01},
                    }
                )
        return {"processed": len(slice_items), "learned_state_delta": {}}

    monkeypatch.setattr(bp, "process_scan_micro_slice", _fast_fake_micro_slice)
    monkeypatch.setattr(cli, "init_worker_compute_backend", lambda **_kw: None)

    def _inproc_start_or_queue(job_type: str, title: str, payload: dict, lane=None, execution_mode="queue", **_kw):
        if job_type != "scan_ingest":
            return {"pid": 0, "queued": False, "lane": lane or "slot_2"}
        tracker["spawn_count"] += 1
        slot_k = "slot_1"
        cli.get_lane_pause_file(slot_k).unlink(missing_ok=True)
        pl_copy = dict(payload or {})
        pl_copy.setdefault("db_path", str(db_path))

        def _worker_entry():
            gsq.run_queue_consumer_worker(
                worker_id=f"{slot_k}:{os.getpid()}",
                db_path=Path(pl_copy["db_path"]) if pl_copy.get("db_path") else db_path,
            )

        th = threading.Thread(target=_worker_entry, name=f"test-cli-{slot_k}-{tracker['spawn_count']}", daemon=True)
        tracker["threads"].append(th)
        th.start()
        return {"pid": os.getpid(), "queued": False, "queuePosition": 0, "lane": slot_k}

    monkeypatch.setattr(cli, "start_or_queue_background_job", _inproc_start_or_queue)
    return tracker


class _EphemeralHubServer:
    def __init__(self):
        import launch_tabulas_hub as hub

        self.server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)

    def get_json(self, path: str) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        finally:
            conn.close()

    def post_json(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(
                "POST",
                path,
                body=data,
                headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        finally:
            conn.close()


def _wait_until_manifest_ready(man_path: Path, expected_rows: int, timeout: float = 15.0) -> pd.DataFrame:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if man_path.is_file() and not (man_path.parent / ".batch_processing.lock").exists():
            try:
                df = pd.read_csv(man_path, dtype=str, keep_default_na=False)
                if len(df) == expected_rows:
                    return df
            except Exception:
                pass
        time.sleep(0.08)
    raise AssertionError(f"Timed out waiting for {expected_rows} row(s) in {man_path}")


# ==============================================================================
# 1. LEGACY v0.27 DB + PAUSED=1 -> POST /api/scan-staging/process END-TO-END
# ==============================================================================
def test_legacy_v27_db_migration_and_paused_process_batch_end_to_end(monkeypatch, tmp_path):
    import cli

    paths = _setup_sandbox(monkeypatch, tmp_path)
    db_path = paths["db_path"]

    # Seed genuine v0.27 schema (missing priority_lane / stack_id) + queue_control.paused = 1 + pause.json + paused lane flag
    batch_name_spaced = "Toploaders - 12062026 - 150000"
    _create_legacy_v27_paused_db(db_path, seed_stale_batch=batch_name_spaced)
    cli.get_lane_pause_file("slot_1").write_text("paused", encoding="utf-8")

    # Verify v0.28 columns do NOT exist yet before hitting the API
    c0 = sqlite3.connect(str(db_path))
    cols_before = {r[1] for r in c0.execute("PRAGMA table_info(scan_card_items)").fetchall()}
    paused_before = c0.execute("SELECT paused FROM queue_control WHERE id = 1").fetchone()[0]
    c0.close()
    assert "priority_lane" not in cols_before
    assert "stack_id" not in cols_before
    assert paused_before == 1
    assert (db_path.parent / "global_scan_queue.pause.json").is_file()

    # Drop 3 card pairs into Incoming_Scans under spaced batch name (unassigned!)
    inc_folder = paths["incoming"] / batch_name_spaced
    for idx in (1, 2, 3):
        _draw_scan_pair(inc_folder, idx, seed=300)

    tracker = _wire_inprocess_cli_worker_spawn(monkeypatch, db_path)

    with _EphemeralHubServer() as srv:
        # 1. GET /api/scan-staging/state must migrate cleanly, purge stale cleared READY_FOR_REVIEW row, and list batch in unassigned_batches!
        st_s, state_body = srv.get_json("/api/scan-staging/state?refresh=1")
        assert st_s == 200 and state_body["ok"] is True
        assert [b["batch_name"] for b in state_body["unassigned_batches"]] == [batch_name_spaced]
        assert state_body["active_queue_summary"]["is_paused"] is True

        # 2. POST /api/scan-staging/process (even without prior Assign Scope!) auto-stages, auto-unpauses, migrates v0.27->v0.28, and spawns cli worker!
        st_p, proc_body = srv.post_json("/api/scan-staging/process", {"auto_delete_multifeeds": False})
        assert st_p == 200, f"Expected 200, got {st_p}: {proc_body}"
        assert proc_body["ok"] is True
        assert proc_body["active_queue_summary"]["is_paused"] is False

        out_man = paths["batches"] / "Toploaders_-_12062026_-_150000" / "Batch_Inventory_Manifest.csv"
        df_done = _wait_until_manifest_ready(out_man, expected_rows=3)
        for th in tracker["threads"]:
            th.join(timeout=5.0)

    assert tracker["spawn_count"] >= 1
    assert len(df_done) == 3
    assert list(df_done["Scan_Order"]) == ["1", "2", "3"]

    # Verify v0.28 schema columns + indexes exist AND queue_control.paused == 0 + pause.json removed!
    assert not (db_path.parent / "global_scan_queue.pause.json").exists()
    c1 = sqlite3.connect(str(db_path))
    item_cols_after = {r[1] for r in c1.execute("PRAGMA table_info(scan_card_items)").fetchall()}
    batch_cols_after = {r[1] for r in c1.execute("PRAGMA table_info(scan_batches)").fetchall()}
    idxs_after = {r[1] for r in c1.execute("PRAGMA index_list(scan_card_items)").fetchall()}
    paused_after = c1.execute("SELECT paused FROM queue_control WHERE id = 1").fetchone()[0]
    b_status = c1.execute("SELECT status FROM scan_batches WHERE batch_name = ?", (batch_name_spaced,)).fetchone()[0]
    c1.close()

    for expected_col in (
        "priority_lane",
        "triage_score",
        "triage_json",
        "stack_id",
        "stack_role",
        "stack_seq",
        "stack_count",
        "excluded_identities_json",
        "unknown_card",
        "allow_cardsight",
    ):
        assert expected_col in item_cols_after
    assert {"allow_cardsight", "cardsight_calls_used", "cardsight_stacks_json"}.issubset(batch_cols_after)
    assert {"idx_scan_items_priority_claim", "idx_scan_items_stack"}.issubset(idxs_after)
    assert paused_after == 0
    assert b_status == "READY_FOR_REVIEW"


# ==============================================================================
# 2. REPROCESS BATCH ON LEGACY v0.27 PAUSED DB WITH SPACES VS UNDERSCORES
# ==============================================================================
def test_reprocess_batch_on_v27_paused_db_normalizes_spaces_and_spawns_workers(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq
    import Core.scope_staging as ss

    paths = _setup_sandbox(monkeypatch, tmp_path)
    db_path = paths["db_path"]

    spaced_name = "Toploaders - 12022026 - 201103"
    underscored_name = "Toploaders_-_12022026_-_201103"

    # 1. Seed legacy v0.27 DB with paused=1 and historical spaced batch row
    _create_legacy_v27_paused_db(db_path, seed_stale_batch=spaced_name)

    # 2. Seed Incoming_Scans/<spaced_name> (2 pairs) + _Quarantine_Multifeeds/<spaced_name> (1 pair from prior run)
    inc_dir = paths["incoming"] / spaced_name
    _draw_scan_pair(inc_dir, 1, seed=410)
    _draw_scan_pair(inc_dir, 2, seed=420)
    quar_dir = paths["batches"] / "_Quarantine_Multifeeds" / spaced_name
    _draw_scan_pair(quar_dir, 3, seed=430)

    # 3. Seed uncommitted Batches/<underscored_name> with SKU 0000501 manually edited (`Manual_Override == "True"`)
    b_dir = paths["batches"] / underscored_name
    b_dir.mkdir(parents=True, exist_ok=True)
    cols = gsq._get_manifest_columns()
    prior_rows = []
    for idx_r, (sku_s, sub_v, man_v) in enumerate(
        [("0000501", "Rainbow Foil", "True"), ("0000502", "Base", "")], start=1
    ):
        r = {c: "" for c in cols}
        r.update(
            {
                "Scan_Order": str(idx_r),
                "SKU": sku_s,
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": sub_v,
                "Card_Number": f"#{idx_r}",
                "Player": "Aaron Judge" if idx_r == 1 else "Shohei Ohtani",
                "Needs_Review": "False",
                "Manual_Override": man_v,
                "Front_File": f"card_{sku_s}_F.png",
                "Back_File": f"card_{sku_s}_B.png",
                "Source_Batch": spaced_name,
                "Source_PDF": f"TL_{idx_r:04d}_F.png+TL_{idx_r:04d}_B.png",
            }
        )
        prior_rows.append(r)
    pd.DataFrame(prior_rows).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps({"0000501": {"sku": "0000501", "manual_override": True}}),
        encoding="utf-8",
    )

    # 4. Seed batch_scope_assignments.json under spaced_name with scoped set filter
    ss.save_scope_assignments(
        {
            spaced_name: {
                "batting_order": 1,
                "scope_mode": "scoped",
                "scope_filters": [{"set": "2026 Topps Series 1 Baseball", "mode": "all"}],
                "preset_name": "2026 S1",
                "fast_id_only": True,
                "card_size": "auto",
                "default_raw_price": 1.0,
                "apply_uniform_crop": True,
                "parallel_heavy_mode": False,
                "auto_split_flatbed": True,
                "enable_cardsight_fallback": False,
            }
        }
    )

    tracker = _wire_inprocess_cli_worker_spawn(monkeypatch, db_path)
    # Disable pre-SKU multifeed detector in test so all 3 restored pairs pass through to manifest
    monkeypatch.setattr(gsq, "detect_multifeed_pair", lambda *_a, **_kw: {"is_multifeed": False})

    with _EphemeralHubServer() as srv:
        st_rp, rp_body = srv.post_json(
            "/api/batches/reprocess-from-scratch",
            {
                "batch_name": underscored_name,  # exact underscored batchName sent by Step1BToolbar!
                "keep_manual_overrides": True,
            },
        )
        assert st_rp == 200, f"Reprocess failed ({st_rp}): {rp_body}"
        assert rp_body["ok"] is True
        assert rp_body["canonical_batch_name"] == spaced_name
        assert rp_body["restored_pairs"] == 3
        assert rp_body["preserved_manual_overrides"] == 1
        assert "lanes" in rp_body

        out_man = b_dir / "Batch_Inventory_Manifest.csv"
        df_reproc = _wait_until_manifest_ready(out_man, expected_rows=3)
        for th in tracker["threads"]:
            th.join(timeout=5.0)

    # Verify NO duplicate underscored folder was created in Incoming_Scans and NO duplicate key in assignments!
    inc_subdirs = [d.name for d in paths["incoming"].iterdir() if d.is_dir()]
    assert inc_subdirs == [spaced_name]
    asg_after = ss.load_scope_assignments()
    assert underscored_name not in asg_after
    if spaced_name in asg_after:
        assert asg_after[spaced_name]["scope_mode"] == "scoped"

    # Verify manual override on Scan_Order 1 ("Rainbow Foil") was preserved while all 3 pairs processed!
    assert len(df_reproc) == 3
    row1 = df_reproc.iloc[0]
    assert row1["Subset_Parallel"] == "Rainbow Foil"
    assert row1["Manual_Override"] == "True"
    assert tracker["spawn_count"] >= 1


# ==============================================================================
# 3. CLEAR BATCH -> RESTORE ARCHIVE SCANS -> RE-STAGE & PROCESS CLEANLY
# ==============================================================================
def test_clear_batch_purges_sqlite_restores_archive_and_processes_cleanly(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_sandbox(monkeypatch, tmp_path)
    db_path = paths["db_path"]
    monkeypatch.setattr(gsq, "detect_multifeed_pair", lambda *_a, **_kw: {"is_multifeed": False})
    tracker = _wire_inprocess_cli_worker_spawn(monkeypatch, db_path)

    spaced_name = "Toploaders - ClearFlow - 99"
    underscored_name = "Toploaders_-_ClearFlow_-_99"
    inc_dir = paths["incoming"] / spaced_name
    _draw_scan_pair(inc_dir, 1, seed=701)
    _draw_scan_pair(inc_dir, 2, seed=702)

    with _EphemeralHubServer() as srv:
        # First run: assign & start via /api/scan-staging/start
        st_a, _ = srv.post_json("/api/scan-staging/assign", {"batch_names": [spaced_name], "unscoped_auto": True})
        assert st_a == 200
        st_s1, _ = srv.post_json("/api/scan-staging/start", {})
        assert st_s1 == 200

        out_man = paths["batches"] / underscored_name / "Batch_Inventory_Manifest.csv"
        _wait_until_manifest_ready(out_man, expected_rows=2)
        for th in list(tracker["threads"]):
            th.join(timeout=5.0)

        # Simulate raw scans having been moved to Archive/Raw_Scans/<spaced_name> before Clear Batch
        arc_sub = paths["arc_raw_scans"] / spaced_name
        arc_sub.mkdir(parents=True, exist_ok=True)
        for f_in in list(inc_dir.iterdir()):
            f_in.replace(arc_sub / f_in.name)
        inc_dir.rmdir()

        # Clear uncommitted batch using underscored folder name (as Step1BToolbar sends)
        st_clr, clr_body = srv.post_json(
            "/api/batches/clear",
            {"batchName": underscored_name, "clearAll": False},
        )
        assert st_clr == 200 and clr_body["success"] is True
        assert clr_body["restored_pdfs"] == 4  # 2 pairs = 4 PNGs restored to Incoming_Scans/<spaced_name>
        assert not (paths["batches"] / underscored_name).exists()
        assert (paths["incoming"] / spaced_name).is_dir()

        # Verify SQLite has ZERO leftover rows for either spaced_name or underscored_name!
        conn_chk = sqlite3.connect(str(db_path))
        rem_b = conn_chk.execute("SELECT COUNT(*) FROM scan_batches").fetchone()[0]
        rem_i = conn_chk.execute("SELECT COUNT(*) FROM scan_card_items").fetchone()[0]
        conn_chk.close()
        assert rem_b == 0 and rem_i == 0

        # Verify GET /api/scan-staging/state immediately shows the restored batch ready to stage/process
        st_st2, st2_body = srv.get_json("/api/scan-staging/state?refresh=1")
        assert st_st2 == 200
        visible_names = [b["batch_name"] for b in st2_body["unassigned_batches"]] + [
            b["batch_name"] for b in st2_body["scoped_batches"]
        ]
        assert spaced_name in visible_names

        # Re-process via POST /api/scan-staging/process -> must NOT skip as already processed!
        prev_spawns = tracker["spawn_count"]
        st_p2, p2_body = srv.post_json("/api/scan-staging/process", {})
        assert st_p2 == 200 and p2_body["ok"] is True

        df_second = _wait_until_manifest_ready(out_man, expected_rows=2)
        for th in list(tracker["threads"]):
            th.join(timeout=5.0)

        assert len(df_second) == 2
        assert tracker["spawn_count"] > prev_spawns


# ==============================================================================
# 4. APP.JSX BOOTLOADER & UI WIRING INVARIANTS
# ==============================================================================
def test_app_jsx_html_build_and_hotfix_ui_guards():
    import re
    import launch_tabulas_hub as hub
    from Core.app_version import APP_VERSION

    app_jsx_path = _HOTFIX_ROOT / "App.jsx"
    src = app_jsx_path.read_text(encoding="utf-8")
    assert f'const APP_VERSION = "{APP_VERSION}";' in src

    # Zero top-level ES module import/export statements that would break classic Babel runtime
    bad_es_lines = [
        ln
        for ln in src.splitlines()
        if re.match(r"^\s*(import\s+.+\s+from\s+|export\s+(default|const|function|class)\s+)", ln)
    ]
    assert bad_es_lines == []

    # Verify _build_tabulas_react_html_v2 builds cleanly with compact: false and runtime: 'classic'
    html = hub._build_tabulas_react_html_v2(app_jsx_path)
    assert "compact: false" in html
    assert "runtime: 'classic'" in html

    # Verify toast zIndex (100100) sits above Reprocess modal zIndex (100020), inline error banners, & autoStageCandidates
    assert "zIndex: 100100" in src
    assert "zIndex: 100020" in src
    assert "reprocessModalError" in src
    assert 'data-testid="staging-error-banner"' in src
    assert "auto_assign_unassigned" in src
    assert "tabulas:scan-staging-refresh" in src
