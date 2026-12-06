from __future__ import annotations

"""
tests/test_v28_beta2_stacks_inventory_and_deepdive.py — 100% `%TEMP%`-isolated pytest suite for Wave 2 (`v0.28.0-beta.2`):
  1. `<15ms` Deep-Dive save SLA (`POST /api/grading/deep-dive-save` & `POST /api/batches/deep-dive-save`)
     measured over warm HTTP requests + `Centering_Manual_Override == "True"` + `centering_priors.json`
     persistence + optional async geometry regrade completion (`wait_for_async_deep_dive_tasks`).
  2. `GET /api/templates/parallel-preview` exact `(Set, Subset_Parallel, Card_Number)` match (`exact_card_match=True`),
     42-char truncated `[Subset]` prefix match, and highest-resolution sibling fallback (`exact_card_match=False`,
     `"Set Parallel Sample (#...)"`) in `<5ms` with ZERO `rglob`.
  3. `POST /api/batches/reprocess-from-scratch` from `Archive/Raw_Scans/<batch>` AND fallback from `Batches/<batch>`,
     verifying `batch_scope_assignments.json` preservation and `keep_manual_overrides=True` retention.
  4. Stack-aware `/api/batches/update` (`apply_to_stack=True` vs `False`), `/api/batches/rotate-image`, and
     `/api/batches/swap-fb` propagating leader identity/transforms to stack members while strictly preserving
     distinct member SKUs/files/grades, plus `/api/batches/stacks/kick-out` masking `Excluded_Identities`.
"""

import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any

# Strictly isolate `sys.path` and initial env to `App_Sandbox` + `%TEMP%` BEFORE any `Core` / `cli` / `launch_tabulas_hub` imports!
_SANDBOX_ROOT = Path(__file__).resolve().parent.parent
sys.path[:] = [
    str(_SANDBOX_ROOT),
    *[
        p
        for p in sys.path
        if str(Path(p).resolve() if p else "").lower() != r"c:\tabulas card hub\app"
        and str(p).lower() != str(_SANDBOX_ROOT).lower()
    ],
]
_BOOT_TMP = Path(tempfile.gettempdir()) / "tabulas_v28_beta2_boot_sandbox"
_BOOT_TMP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("CARDS_BASE_DIR", str(_BOOT_TMP / "hub"))
os.environ.setdefault("TABULAS_SET_LIBRARY_DIR", str(_BOOT_TMP / "lib"))
os.environ.setdefault("TABULAS_ARCHIVE_DIR", str(_BOOT_TMP / "arc"))

import cv2
import numpy as np
import pandas as pd
import pytest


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
    gsq.set_stage2_polish_fn(None)
    ss.clear_scope_staging_caches()
    rah._SET_LIB_ROOT_MAP_CACHE.clear()
    rah._SET_LIB_PARALLEL_IDX_CACHE.clear()
    rah._IMG_PIXEL_AREA_CACHE.clear()
    rah._INV_FAST_MEM_CACHE.clear()
    rah._DIAG_FAST_MEM_CACHE.clear()

    return {
        "hub": hub_dir,
        "lib": lib_dir,
        "arc": arc_dir,
        "arc_raw_scans": arc_raw_scans,
        "batches": batches_dir,
        "incoming": incoming_dir,
        "reviewed": reviewed_dir,
        "ref_dir": ref_dir,
        "inv_file": inv_file,
        "chk_path": chk_path,
        "logs_dir": logs_dir,
        "diag_dir": diag_dir,
        "db_path": logs_dir / "global_scan_queue.sqlite3",
    }


@pytest.fixture(autouse=True)
def _cleanup_all_resources():
    yield
    try:
        from Core.review_api_helpers import wait_for_async_deep_dive_tasks

        wait_for_async_deep_dive_tasks(timeout=5.0)
    except Exception:
        pass
    try:
        import Core.global_scan_queue as gsq

        gsq.set_stage2_polish_fn(None)
    except Exception:
        pass
    try:
        from Core.catalog_mmap import close_all_catalog_readers

        close_all_catalog_readers()
    except Exception:
        pass


def _make_card_image(
    dst_path: Path,
    *,
    width: int = 276,
    height: int = 380,
    border_bgr: tuple[int, int, int] = (238, 238, 238),
    seed: int = 101,
    label_txt: str = "#1",
) -> Path:
    """Draws a crisp synthetic card on a dark scanner platen with clean single-card edges."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    im = np.full((height, width, 3), 18, dtype=np.uint8)
    mx, my = max(12, int(width * 0.07)), max(12, int(height * 0.055))
    im[my : height - my, mx : width - mx] = border_bgr
    ix, iy = max(24, int(width * 0.16)), max(24, int(height * 0.14))
    rng = np.random.RandomState(seed)
    photo_small = rng.randint(40, 195, size=(24, 18, 3), dtype=np.uint8)
    photo = cv2.resize(photo_small, (width - 2 * ix, height - 2 * iy), interpolation=cv2.INTER_NEAREST)
    im[iy : height - iy, ix : width - ix] = photo
    cv2.rectangle(im, (ix, iy), (width - ix, height - iy), (30, 45, 70), 2)
    cv2.putText(im, label_txt, (mx + 10, height - my - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (20, 20, 20), 2)
    cv2.imwrite(str(dst_path), im)
    return dst_path


class _EphemeralHubServer:
    """Starts `TabulasHubRequestHandler` on ephemeral `127.0.0.1:0` in-process for `%TEMP%` API tests."""

    def __init__(self):
        import launch_tabulas_hub as hub

        self.server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._keep_conn: http.client.HTTPConnection | None = None

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._keep_conn is not None:
            try:
                self._keep_conn.close()
            except Exception:
                pass
            self._keep_conn = None
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)

    def _conn(self) -> http.client.HTTPConnection:
        import socket

        if self._keep_conn is None:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            conn.connect()
            if conn.sock is not None:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._keep_conn = conn
        return self._keep_conn

    def get_json(self, path: str) -> tuple[int, dict[str, Any]]:
        conn = self._conn()
        try:
            conn.request("GET", path, headers={"Connection": "keep-alive"})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        except Exception:
            self._keep_conn = None
            conn2 = self._conn()
            conn2.request("GET", path, headers={"Connection": "keep-alive"})
            resp = conn2.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}

    def get_bytes(self, path: str) -> tuple[int, bytes]:
        conn = self._conn()
        conn.request("GET", path, headers={"Connection": "keep-alive"})
        resp = conn.getresponse()
        return int(resp.status), resp.read()

    def post_json(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        req_head = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
        pkt = req_head + data
        conn = self._conn()
        try:
            conn.sock.sendall(pkt)
            resp = conn.response_class(conn.sock, method="POST")
            resp.begin()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        except Exception:
            self._keep_conn = None
            conn2 = self._conn()
            conn2.sock.sendall(pkt)
            resp = conn2.response_class(conn2.sock, method="POST")
            resp.begin()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}


# ==============================================================================
# 1. <15ms DEEP-DIVE SAVE SLA + CENTERING PRIOR + ASYNC GEOMETRY REGRADE
# ==============================================================================
def test_deep_dive_save_under_15ms_centering_prior_and_async_geometry_regrade(monkeypatch, tmp_path):
    from Core.centering_calibration import get_calibrated_centering_prior, get_centering_priors_path
    from Core.review_api_helpers import wait_for_async_deep_dive_tasks

    paths = _setup_sandbox(monkeypatch, tmp_path)

    # Seed a batch card (SKU 0000101) AND an inventory card (SKU 0000201)
    b_dir = paths["batches"] / "DeepDive_Batch"
    b_dir.mkdir(parents=True, exist_ok=True)
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)
    f_b = _make_card_image(
        b_dir / "[2026_Topps_Series_1_Baseball]_[Base]_[#1]_[Aaron_Judge]_[0000101]_F.jpg",
        seed=11,
        label_txt="#1",
    )
    b_b = _make_card_image(
        b_dir / "[2026_Topps_Series_1_Baseball]_[Base]_[#1]_[Aaron_Judge]_[0000101]_B.jpg",
        seed=12,
        label_txt="#1B",
    )
    pd.DataFrame(
        [
            {
                "Scan_Order": "1",
                "SKU": "0000101",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Print_Run": "",
                "Needs_Review": "True",
                "Manual_Override": "",
                "Front_File": f_b.name,
                "Back_File": b_b.name,
                "Corners_File": "",
                "Centering_LR": "50/50",
                "Centering_TB": "50/50",
                "Sub_Centering": "10.0",
                "Est_PSA": "10",
                "Est_BGS": "9.5",
                "Est_Grade": "PSA 10 (Gem Mint)",
            }
        ]
    ).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    inv_set_dir = paths["reviewed"] / "2026_Topps_Series_1_Baseball"
    f_inv = _make_card_image(
        inv_set_dir / "[2026_Topps_Series_1_Baseball]_[Base]_[#7]_[Bobby_Witt_Jr]_[0000201]_F.jpg",
        seed=21,
        label_txt="#7",
    )
    b_inv = _make_card_image(
        inv_set_dir / "[2026_Topps_Series_1_Baseball]_[Base]_[#7]_[Bobby_Witt_Jr]_[0000201]_B.jpg",
        seed=22,
        label_txt="#7B",
    )
    pd.DataFrame(
        [
            {
                "SKU": "0000201",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "7",
                "Player": "Bobby Witt Jr.",
                "Team": "Kansas City Royals",
                "Front_File": f_inv.name,
                "Back_File": b_inv.name,
                "Corners_File": "",
                "Centering_LR": "50/50",
                "Centering_TB": "50/50",
                "Sub_Centering": "10.0",
                "Est_PSA": "10",
                "Est_BGS": "9.5",
                "Manual_Override": "",
            }
        ]
    ).to_csv(paths["inv_file"], index=False, encoding="utf-8-sig")

    with _EphemeralHubServer() as srv:
        # Warm-up call on `/api/batches/deep-dive-save`
        st_w, res_w = srv.post_json(
            "/api/batches/deep-dive-save",
            {
                "batch_name": "DeepDive_Batch",
                "sku": "0000101",
                "side": "Front",
                "outer_box": [0.05, 0.05, 0.90, 0.90],
                "inner_box": [0.10, 0.10, 0.80, 0.80],
            },
        )
        assert st_w == 200 and res_w["ok"] is True

        # Measure warm HTTP request SLA (< 15ms!) for `/api/batches/deep-dive-save` with metadata + centering edit
        # Outer=[0.04, 0.04, 0.92, 0.92], Inner=[0.10, 0.09, 0.82, 0.82] -> dl=0.06, dr=0.04 -> 60/40 L/R, 50/50 T/B!
        batch_payload = {
            "batch_name": "DeepDive_Batch",
            "sku": "0000101",
            "side": "Front",
            "Subset_Parallel": "Gold",
            "Print_Run": "/2026",
            "Needs_Review": False,
            "outer_box": [0.04, 0.04, 0.92, 0.92],
            "inner_box": [0.10, 0.09, 0.82, 0.82],
        }
        elapsed_samples_ms: list[float] = []
        last_res: dict[str, Any] = {}
        for _ in range(3):
            t0 = time.perf_counter()
            st_b, last_res = srv.post_json("/api/batches/deep-dive-save", batch_payload)
            elapsed_samples_ms.append((time.perf_counter() - t0) * 1000.0)
            assert st_b == 200 and last_res["ok"] is True and last_res["success"] is True

        assert min(elapsed_samples_ms) < 15.0, f"Expected warm HTTP save <15ms, got {elapsed_samples_ms}ms"
        assert last_res["saved_sku"] == "0000101"
        assert last_res["async_regrade_queued"] is False
        assert last_res["card"]["Centering_Manual_Override"] == "True"
        assert last_res["card"]["Manual_Override"] == "True"
        assert last_res["card"]["Subset_Parallel"] == "Gold"
        assert last_res["card"]["Print_Run"] == "2026"
        assert last_res["card"]["Centering_LR"] == "60/40"
        assert last_res["card"]["Centering_TB"] == "50/50"
        assert last_res["diagnostics"]["centering_manual_override"] is True

        # Verify `centering_priors.json` persisted the learned calibration prior
        priors_file = get_centering_priors_path(paths["hub"])
        assert priors_file.is_file()
        prior = get_calibrated_centering_prior("2026 Topps Series 1 Baseball", "Gold", "portrait", base_dir=paths["hub"])
        assert prior is not None and int(prior["sample_count"]) >= 1

        # Verify `/api/grading/deep-dive-save` on Inventory card ALSO completes in <15ms on warm HTTP hit
        srv.post_json(
            "/api/grading/deep-dive-save",
            {
                "targetType": "inventory",
                "sku": "0000201",
                "side": "Front",
                "outer_card_rect": [0.05, 0.05, 0.90, 0.90],
                "inner_frame_rect": [0.10, 0.10, 0.80, 0.80],
            },
        )
        inv_samples_ms: list[float] = []
        res_i: dict[str, Any] = {}
        for _ in range(3):
            t_inv0 = time.perf_counter()
            st_i, res_i = srv.post_json(
                "/api/grading/deep-dive-save",
                {
                    "targetType": "inventory",
                    "sku": "0000201",
                    "side": "Front",
                    "outer_card_rect": [0.05, 0.05, 0.90, 0.90],
                    "inner_frame_rect": [0.11, 0.10, 0.80, 0.80],
                },
            )
            inv_samples_ms.append((time.perf_counter() - t_inv0) * 1000.0)
            assert st_i == 200 and res_i["ok"] is True
        assert min(inv_samples_ms) < 15.0, f"Expected warm Inventory Deep-Dive save <15ms, got {inv_samples_ms}ms"
        assert res_i["card"]["Centering_Manual_Override"] == "True"
        assert res_i["async_regrade_queued"] is False

        # Trigger geometry change (`straighten_deg=1.5`, `crop_mode='auto'`) -> queues non-blocking async regrade!
        t_geom0 = time.perf_counter()
        st_g, res_g = srv.post_json(
            "/api/batches/deep-dive-save",
            {
                "batch_name": "DeepDive_Batch",
                "sku": "0000101",
                "side": "Front",
                "straighten_deg": 1.5,
                "crop_mode": "auto",
            },
        )
        geom_http_ms = (time.perf_counter() - t_geom0) * 1000.0
        assert st_g == 200 and res_g["ok"] is True
        assert geom_http_ms < 15.0, f"Geometry-changing HTTP save must still return <15ms, got {geom_http_ms:.2f}ms"
        assert res_g["async_regrade_queued"] is True

        assert wait_for_async_deep_dive_tasks(timeout=5.0) is True

    # Confirm background task rebuilt `_C.jpg` & `.webp` preview and preserved `Centering_Manual_Override == "True"`
    man_after = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
    assert man_after.loc["0000101", "Centering_Manual_Override"] == "True"
    assert man_after.loc["0000101", "Manual_Override"] == "True"
    c_fn_after = man_after.loc["0000101", "Corners_File"]
    assert c_fn_after and (b_dir / c_fn_after).is_file()
    assert (b_dir / "_previews" / "0000101_F.webp").is_file()


# ==============================================================================
# 2. <5ms PARALLEL PREVIEW (EXACT + 42-CHAR TRUNCATED SUBSET + SIBLING FALLBACK)
# ==============================================================================
def test_parallel_preview_exact_truncated_and_sibling_fallback_under_5ms(monkeypatch, tmp_path):
    paths = _setup_sandbox(monkeypatch, tmp_path)

    set_folder = paths["ref_dir"] / "2026_Topps_Series_1_Baseball"
    set_folder.mkdir(parents=True, exist_ok=True)

    # 1. Exact card #1 Pink Diamante (_F and _B)
    _make_card_image(
        set_folder / "[2026_Topps_Series_1_Baseball]_[Pink_Diamante]_[#1]_[Aaron_Judge]_[TCDB1001]_F.jpg",
        width=400,
        height=560,
        border_bgr=(190, 120, 245),
        seed=301,
    )
    _make_card_image(
        set_folder / "[2026_Topps_Series_1_Baseball]_[Pink_Diamante]_[#1]_[Aaron_Judge]_[TCDB1001]_B.jpg",
        width=400,
        height=560,
        seed=302,
    )

    # 2. 42-char truncated `[Subset]` filename for `"1991 Topps Baseball 35th Anniversary (Series One)"`
    #    (`FILENAME_SUBSET_TRUNC_LEN == 42` -> `"1991_Topps_Baseball_35th_Anniversary_(Seri"`)
    _make_card_image(
        set_folder / "[2026_Topps_Series_1_Baseball]_[1991_Topps_Baseball_35th_Anniversary_(Seri]_[#27]_[Mike_Trout]_[TCDB2027]_F.jpg",
        width=420,
        height=588,
        seed=303,
    )

    # 3. Sibling fallback for `[Gold_Foil]` when card `#99` is absent:
    #    - `#12` is low-res (180x250)
    #    - `#44` is high-res (720x1008) -> MUST pick `#44`!
    _make_card_image(
        set_folder / "[2026_Topps_Series_1_Baseball]_[Gold_Foil]_[#12]_[Low_Res_Player]_[TCDB3012]_F.jpg",
        width=180,
        height=250,
        border_bgr=(40, 185, 235),
        seed=304,
    )
    _make_card_image(
        set_folder / "[2026_Topps_Series_1_Baseball]_[Gold_Foil]_[#44]_[High_Res_Sibling]_[TCDB3044]_F.jpg",
        width=720,
        height=1008,
        border_bgr=(40, 185, 235),
        seed=305,
    )

    # Forbid any `Path.rglob` call during `/api/templates/parallel-preview`!
    def _forbid_rglob(*_args, **_kwargs):
        raise AssertionError("Path.rglob is strictly forbidden on /api/templates/parallel-preview!")

    monkeypatch.setattr(Path, "rglob", _forbid_rglob)

    with _EphemeralHubServer() as srv:
        # Exact card match
        st_ex, ex = srv.get_json(
            "/api/templates/parallel-preview?set_name=2026+Topps+Series+1+Baseball&card_number=1&subset_parallel=Pink+Diamante"
        )
        assert st_ex == 200 and ex["ok"] is True and ex["found"] is True
        assert ex["exact_card_match"] is True
        assert ex["sample_label"] == "Exact Card Ref"
        assert ex["front_url"].startswith("/static/templates/")
        assert ex["back_url"].startswith("/static/templates/")

        # Verify `/static/templates/...` actually serves the image bytes cleanly!
        st_img, img_bytes = srv.get_bytes(ex["front_url"])
        assert st_img == 200 and len(img_bytes) > 500

        # 42-char truncated `[Subset]` prefix match (also testing `set`, `cardNumber`, `subset` query param aliases)
        st_tr, tr = srv.get_json(
            "/api/templates/parallel-preview?set=2026+Topps+Series+1+Baseball&cardNumber=%2327"
            "&subset=1991+Topps+Baseball+35th+Anniversary+(Series+One)"
        )
        assert st_tr == 200 and tr["found"] is True
        assert tr["exact_card_match"] is True
        assert tr["sample_label"] == "Exact Card Ref"

        # Sibling fallback when card #99 lacks Gold Foil -> picks highest-res #44 and warm-runs in <5ms!
        srv.get_json(
            "/api/templates/parallel-preview?set_name=2026+Topps+Series+1+Baseball&card_number=99&subset_parallel=Gold+Foil"
        )
        sib_times_ms: list[float] = []
        sib: dict[str, Any] = {}
        for _ in range(5):
            t0 = time.perf_counter()
            st_sb, sib = srv.get_json(
                "/api/templates/parallel-preview?set_name=2026+Topps+Series+1+Baseball&card_number=99&subset_parallel=Gold+Foil"
            )
            sib_times_ms.append((time.perf_counter() - t0) * 1000.0)
            assert st_sb == 200

        assert min(sib_times_ms) < 5.0, f"Expected warm parallel-preview <5ms, got {sib_times_ms}ms"
        assert sib["found"] is True
        assert sib["exact_card_match"] is False
        assert sib["sample_label"] == "Set Parallel Sample (#44)"
        assert "%2344" in sib["front_url"] or "#44" in sib["front_url"]

        # Unknown / un-downloaded parallel returns `found=False` cleanly
        st_ms, ms = srv.get_json(
            "/api/templates/parallel-preview?set_name=2026+Topps+Series+1+Baseball&card_number=1&subset_parallel=Superfractor"
        )
        assert st_ms == 200 and ms == {
            "ok": True,
            "found": False,
            "exact_card_match": False,
            "front_url": "",
            "back_url": "",
            "sample_label": "",
        }


# ==============================================================================
# 3. 1-CLICK REPROCESS BATCH FROM SCRATCH (ARCHIVE + BATCH FALLBACK + OVERRIDES)
# ==============================================================================
def test_reprocess_batch_from_scratch_archive_and_fallback_preserving_scope_and_overrides(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq
    import Core.scope_staging as ss

    paths = _setup_sandbox(monkeypatch, tmp_path)

    # --- Part A: Restore from `Archive/Raw_Scans/<batch>` + `keep_manual_overrides=True` + scope preservation ---
    arc_batch = paths["arc_raw_scans"] / "Reproc_Arc_Batch"
    _make_card_image(arc_batch / "PS_0001_F.png", seed=401, label_txt="#10")
    _make_card_image(arc_batch / "PS_0001_B.png", seed=402, label_txt="#10B")
    _make_card_image(arc_batch / "PS_0002_F.png", seed=403, label_txt="#20")
    _make_card_image(arc_batch / "PS_0002_B.png", seed=404, label_txt="#20B")

    # Seed existing uncommitted batch manifest with a manual override on Scan_Order 1 + centering override
    b_arc_out = paths["batches"] / "Reproc_Arc_Batch"
    b_arc_out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "Scan_Order": "1",
                "SKU": "0000401",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Gold",
                "Card_Number": "#10",
                "Player": "Paul Skenes",
                "Team": "Pittsburgh Pirates",
                "Print_Run": "/2026",
                "Needs_Review": "False",
                "Manual_Override": "True",
                "Centering_Manual_Override": "True",
                "Centering_LR": "52/48",
                "Centering_TB": "51/49",
                "Sub_Centering": "10.0",
                "Est_PSA": "10",
                "Est_BGS": "9.5",
                "Est_Grade": "PSA 10 (Gem Mint)",
                "Front_File": "[2026_Topps_Series_1_Baseball]_[Gold]_[#10]_[Paul_Skenes]_[0000401]_F.jpg",
                "Back_File": "[2026_Topps_Series_1_Baseball]_[Gold]_[#10]_[Paul_Skenes]_[0000401]_B.jpg",
                "Source_PDF": "PS_0001",
            },
            {
                "Scan_Order": "2",
                "SKU": "0000402",
                "Set": "Unknown Set",
                "Subset_Parallel": "Unknown",
                "Card_Number": "#0",
                "Player": "Unknown Card",
                "Team": "",
                "Print_Run": "",
                "Needs_Review": "True",
                "Manual_Override": "",
                "Centering_Manual_Override": "",
                "Front_File": "old_402_F.jpg",
                "Back_File": "old_402_B.jpg",
                "Source_PDF": "PS_0002",
            },
        ]
    ).to_csv(b_arc_out / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    # Persist an explicit scope assignment in `batch_scope_assignments.json`
    ss.save_scope_assignments(
        {
            "Reproc_Arc_Batch": {
                "batch_name": "Reproc_Arc_Batch",
                "batting_order": 1,
                "scope_mode": "scoped",
                "scope_filters": [
                    {"set": "2026 Topps Series 1 Baseball", "subsets": ["Base", "Gold"], "parallels": ["ALL"]}
                ],
                "preset_name": "Series 1 Scope",
                "fast_id_only": True,
            },
            "Reproc_Fallback_Batch": {
                "batch_name": "Reproc_Fallback_Batch",
                "batting_order": 2,
                "scope_mode": "scoped",
                "scope_filters": [
                    {"set": "2026 Bowman Baseball", "subsets": ["ALL"], "parallels": ["ALL"]}
                ],
                "preset_name": "Bowman Scope",
                "fast_id_only": True,
            },
        }
    )

    with _EphemeralHubServer() as srv:
        st_rp1, rp1 = srv.post_json(
            "/api/batches/reprocess-from-scratch",
            {
                "batch_name": "Reproc_Arc_Batch",
                "keep_manual_overrides": True,
                "auto_spawn_workers": False,
            },
        )
        assert st_rp1 == 200 and rp1["ok"] is True
        assert rp1["batch_name"] == "Reproc_Arc_Batch"
        assert rp1["restored_pairs"] == 2
        assert rp1["preserved_manual_overrides"] == 1
        assert bool(rp1["staging_job_id"])

        w1 = gsq.wait_for_active_staging(
            db_path=paths["db_path"],
            staging_job_id=rp1["staging_job_id"],
            timeout=30.0,
        )
        assert w1["ok"] is True, f"Staging timed out or failed: {w1}"

        # Verify `batch_scope_assignments.json` preserved the exact scope rule for `Reproc_Arc_Batch`
        asg_after_1 = ss.load_scope_assignments()
        assert "Reproc_Arc_Batch" in asg_after_1
        assert asg_after_1["Reproc_Arc_Batch"]["scope_mode"] == "scoped"
        assert asg_after_1["Reproc_Arc_Batch"]["scope_filters"][0]["set"] == "2026 Topps Series 1 Baseball"
        assert (paths["incoming"] / "Reproc_Arc_Batch" / "PS_0001_F.png").is_file()

        # Drain queued items with mock Stage-2 consumer worker
        gsq.run_queue_consumer_worker(
            "slot_1",
            db_path=paths["db_path"],
            card_processor_fn=lambda it: {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": f"#{int(it['scan_index']) + 50}",
                "Player": f"Reprocessed Player {int(it['scan_index']) + 1}",
                "Needs_Review": "False",
            },
        )

        man_rp1 = pd.read_csv(b_arc_out / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
        assert len(man_rp1) == 2
        r1 = man_rp1.iloc[0]
        r2 = man_rp1.iloc[1]
        # Card 1 retained all manual overrides + Centering_Manual_Override!
        assert r1["Manual_Override"] == "True"
        assert r1["Centering_Manual_Override"] == "True"
        assert r1["Subset_Parallel"] == "Gold"
        assert r1["Print_Run"] == "/2026"
        assert r1["Player"] == "Paul Skenes"
        assert r1["Centering_LR"] == "52/48"
        # Card 2 was freshly reprocessed!
        assert r2["Player"] == "Reprocessed Player 2"
        assert r2["Subset_Parallel"] == "Base"

        # --- Part B: Fallback from `Batches/<batch>` when NO Archive copy exists (`keep_manual_overrides=False`) ---
        b_fb_out = paths["batches"] / "Reproc_Fallback_Batch"
        b_fb_out.mkdir(parents=True, exist_ok=True)
        fb_f1 = _make_card_image(
            b_fb_out / "[2026_Bowman_Baseball]_[Base]_[#1]_[Prospect_One]_[0000501]_F.png",
            seed=501,
            label_txt="#B1",
        )
        fb_b1 = _make_card_image(
            b_fb_out / "[2026_Bowman_Baseball]_[Base]_[#1]_[Prospect_One]_[0000501]_B.png",
            seed=502,
            label_txt="#B1B",
        )
        fb_f2 = _make_card_image(
            b_fb_out / "[2026_Bowman_Baseball]_[Base]_[#2]_[Prospect_Two]_[0000502]_F.png",
            seed=503,
            label_txt="#B2",
        )
        fb_b2 = _make_card_image(
            b_fb_out / "[2026_Bowman_Baseball]_[Base]_[#2]_[Prospect_Two]_[0000502]_B.png",
            seed=504,
            label_txt="#B2B",
        )
        pd.DataFrame(
            [
                {
                    "Scan_Order": "1",
                    "SKU": "0000501",
                    "Set": "2026 Bowman Baseball",
                    "Subset_Parallel": "Chrome",
                    "Card_Number": "#1",
                    "Player": "Old Manual Edit",
                    "Manual_Override": "True",
                    "Front_File": fb_f1.name,
                    "Back_File": fb_b1.name,
                },
                {
                    "Scan_Order": "2",
                    "SKU": "0000502",
                    "Set": "2026 Bowman Baseball",
                    "Subset_Parallel": "Base",
                    "Card_Number": "#2",
                    "Player": "Prospect Two",
                    "Manual_Override": "",
                    "Front_File": fb_f2.name,
                    "Back_File": fb_b2.name,
                },
            ]
        ).to_csv(b_fb_out / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

        st_rp2, rp2 = srv.post_json(
            "/api/batches/reprocess-from-scratch",
            {
                "batchName": "Reproc_Fallback_Batch",
                "keepManualOverrides": False,
                "auto_spawn_workers": False,
            },
        )
        assert st_rp2 == 200 and rp2["ok"] is True
        assert rp2["restored_pairs"] == 2
        assert rp2["preserved_manual_overrides"] == 0
        assert rp2["restore_source"] == "batch_working_scans"
        assert bool(rp2["staging_job_id"])

        w2 = gsq.wait_for_active_staging(
            db_path=paths["db_path"],
            staging_job_id=rp2["staging_job_id"],
            timeout=30.0,
        )
        assert w2["ok"] is True, f"Fallback staging timed out or failed: {w2}"
        asg_after_2 = ss.load_scope_assignments()
        assert asg_after_2["Reproc_Fallback_Batch"]["scope_filters"][0]["set"] == "2026 Bowman Baseball"

        gsq.run_queue_consumer_worker(
            "slot_1",
            db_path=paths["db_path"],
            card_processor_fn=lambda it: {
                "Set": "2026 Bowman Baseball",
                "Subset_Parallel": "Paper",
                "Card_Number": f"#BP-{int(it['scan_index']) + 1}",
                "Player": f"Fresh Bowman {int(it['scan_index']) + 1}",
                "Needs_Review": "False",
            },
        )

        man_rp2 = pd.read_csv(b_fb_out / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
        assert len(man_rp2) == 2
        assert man_rp2.iloc[0]["Player"] == "Fresh Bowman 1"
        assert man_rp2.iloc[0]["Manual_Override"] == ""


# ==============================================================================
# 4. STACK-AWARE BATCH UPDATES + ROTATE/SWAP + KICK-OUT NEGATIVE EXCLUSION
# ==============================================================================
def test_stack_aware_batch_updates_rotate_swap_and_kick_out_exclusion(monkeypatch, tmp_path):
    paths = _setup_sandbox(monkeypatch, tmp_path)

    pd.DataFrame(
        [
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Parallel": "",
                "Card Number": "1",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Parallel": "Rainbow Foil",
                "Card Number": "1",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Flagship Collection",
                "Parallel": "",
                "Card Number": "1",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
        ]
    ).to_csv(paths["chk_path"], index=False, encoding="utf-8-sig")

    b_dir = paths["batches"] / "Stack_Edit_Batch"
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)

    stack_id = "stk_Stack_Edit_Batch_0000701"
    rows_seed = []
    meta_seed: dict[str, dict[str, Any]] = {}
    member_specs = [
        ("0000701", "leader", "1", "50/50", "50/50", "10.0", "10", "9.5", "PSA 10 (Gem Mint)"),
        ("0000702", "member", "2", "58/42", "52/48", "9.0", "9", "9.0", "PSA 9 (Mint)"),
        ("0000703", "member", "3", "66/34", "55/45", "8.0", "8", "8.5", "PSA 8 (NM-MT)"),
    ]
    for idx_m, (sk, role, seq, lr, tb, sub_c, psa, bgs, eg) in enumerate(member_specs, start=1):
        f_fn = f"[2026_Topps_Series_1_Baseball]_[Base]_[#1]_[Shohei_Ohtani]_[{sk}]_F.jpg"
        b_fn = f"[2026_Topps_Series_1_Baseball]_[Base]_[#1]_[Shohei_Ohtani]_[{sk}]_B.jpg"
        c_fn = f"[2026_Topps_Series_1_Baseball]_[Base]_[#1]_[Shohei_Ohtani]_[{sk}]_C.jpg"
        _make_card_image(b_dir / f_fn, width=300, height=420, seed=700 + idx_m, label_txt=sk)
        _make_card_image(b_dir / b_fn, width=300, height=420, seed=710 + idx_m, label_txt=f"{sk}B")
        _make_card_image(b_dir / c_fn, width=200, height=200, seed=720 + idx_m, label_txt=f"{sk}C")
        rows_seed.append(
            {
                "Scan_Order": str(idx_m),
                "SKU": sk,
                "Set": "2026 Topps Series 1 Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "#1",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print_Run": "",
                "Attributes": "",
                "Needs_Review": "True",
                "Unknown_Card": "False",
                "Manual_Override": "",
                "Front_File": f_fn,
                "Back_File": b_fn,
                "Corners_File": c_fn,
                "Centering_LR": lr,
                "Centering_TB": tb,
                "Sub_Centering": sub_c,
                "Est_PSA": psa,
                "Est_BGS": bgs,
                "Est_Grade": eg,
                "Stack_ID": stack_id,
                "Stack_Role": role,
                "Stack_Count": "3",
                "Stack_Seq": seq,
                "Excluded_Identities": "[]",
            }
        )
        meta_seed[sk] = {
            "sku": sk,
            "batch_name": "Stack_Edit_Batch",
            "stack_id": stack_id,
            "stack_role": role,
            "stack_count": 3,
            "stack_seq": int(seq),
        }

    pd.DataFrame(rows_seed).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    (b_dir / "batch_items_metadata.json").write_text(json.dumps(meta_seed), encoding="utf-8")

    with _EphemeralHubServer() as srv:
        # 1. `apply_to_stack=False` updates ONLY target SKU (0000702), leaving 0000701 & 0000703 as Base!
        st_u0, u0 = srv.post_json(
            "/api/batches/update",
            {
                "batchName": "Stack_Edit_Batch",
                "apply_to_stack": False,
                "cards": [{"SKU": "0000702", "Subset_Parallel": "Flagship Collection"}],
            },
        )
        assert st_u0 == 200 and u0["ok"] is True
        df_u0 = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
        assert df_u0.loc["0000701", "Subset_Parallel"] == "Base"
        assert df_u0.loc["0000702", "Subset_Parallel"] == "Flagship Collection"
        assert df_u0.loc["0000702", "Manual_Override"] == "True"
        assert df_u0.loc["0000703", "Subset_Parallel"] == "Base"

        # 2. `apply_to_stack=True` on leader 0000701 updates ALL 3 stack members' identity
        #    while strictly preserving each member's unique SKU, _F/_B/_C filenames, and grades/centering!
        st_u1, u1 = srv.post_json(
            "/api/batches/update",
            {
                "batchName": "Stack_Edit_Batch",
                "apply_to_stack": True,
                "cards": [
                    {
                        "SKU": "0000701",
                        "Set": "2026 Topps Series 1 Baseball",
                        "Subset_Parallel": "Rainbow Foil",
                        "Card_Number": "1",
                        "Player": "Shohei Ohtani",
                        "Needs_Review": "False",
                    }
                ],
            },
        )
        assert st_u1 == 200 and u1["ok"] is True
        df_u1 = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
        for sk_chk, exp_lr, exp_psa in (("0000701", "50/50", "10"), ("0000702", "58/42", "9"), ("0000703", "66/34", "8")):
            assert df_u1.loc[sk_chk, "Subset_Parallel"] == "Rainbow Foil"
            assert df_u1.loc[sk_chk, "Needs_Review"] == "False"
            assert f"[{sk_chk}]_F" in df_u1.loc[sk_chk, "Front_File"]
            assert f"[{sk_chk}]_B" in df_u1.loc[sk_chk, "Back_File"]
            assert f"[{sk_chk}]_C" in df_u1.loc[sk_chk, "Corners_File"]
            assert df_u1.loc[sk_chk, "Centering_LR"] == exp_lr
            assert df_u1.loc[sk_chk, "Est_PSA"] == exp_psa

        # 3. `apply_to_stack=True` on `/api/batches/rotate-image` & `/api/batches/swap-fb`
        st_rot, rot_res = srv.post_json(
            "/api/batches/rotate-image",
            {
                "batchName": "Stack_Edit_Batch",
                "fileName": df_u1.loc["0000701", "Front_File"],
                "sku": "0000701",
                "side": "F",
                "degrees": 90,
                "apply_to_stack": True,
            },
        )
        assert st_rot == 200 and rot_res["ok"] is True
        assert sorted(rot_res.get("stackRotatedSkus") or []) == ["0000702", "0000703"]

        st_sw, sw_res = srv.post_json(
            "/api/batches/swap-fb",
            {
                "batchName": "Stack_Edit_Batch",
                "sku": "0000701",
                "applyToStack": True,
            },
        )
        assert st_sw == 200 and sw_res["ok"] is True
        assert sorted(sw_res.get("stackSwappedSkus") or []) == ["0000701", "0000702", "0000703"]

        # 4. Kick-Out SKU 0000703 (`POST /api/batches/stacks/kick-out`): detaches SKU, appends
        #    Rainbow Foil #1 to `Excluded_Identities`, and masks it out during re-identification!
        import Core.vision_grader as vg

        monkeypatch.setattr(vg, "extract_back_ocr_and_orient", lambda b_im, **_kw: (b_im, {"raw_text": "1 Shohei Ohtani"}), raising=False)
        monkeypatch.setattr(
            vg,
            "identify_and_verify_card_pipeline",
            lambda **_kw: {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Rainbow Foil",  # intentionally return excluded identity to prove masking guard!
                "Card_Number": "1",
                "Player": "Shohei Ohtani",
                "Needs_Review": True,
            },
            raising=False,
        )
        st_ko, ko_res = srv.post_json(
            "/api/batches/stacks/kick-out",
            {"batch_name": "Stack_Edit_Batch", "sku": "0000703", "reidentify": True},
        )
        assert st_ko == 200 and ko_res["ok"] is True
        excl = ko_res["excluded_identities"]
        assert any(e.get("Subset_Parallel") == "Rainbow Foil" for e in excl)
        assert ko_res["card"]["Stack_Count"] == "1"
        assert ko_res["card"]["Stack_Role"] == "leader"
        assert ko_res["card"]["Subset_Parallel"] != "Rainbow Foil"

        df_ko = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
        assert df_ko.loc["0000701", "Stack_Count"] == "2"
        assert df_ko.loc["0000702", "Stack_Count"] == "2"
        assert df_ko.loc["0000703", "Stack_Count"] == "1"
