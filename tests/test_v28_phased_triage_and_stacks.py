from __future__ import annotations

"""
tests/test_v28_phased_triage_and_stacks.py — `%TEMP%`-isolated pytest suite for v0.28.0-beta.1:
  1. Stage-0 physical SKU & `Stack_Seq` order preservation across out-of-order `P1 -> P2 -> P3` execution.
  2. 4-Signal Copy-Stacking (`Base` copies stack; `Pink` border, Chrome `#CSMLB-1` vs Paper `#SMLB-1`, and
     glared/skewed scans stay separate) + Leader->Member Stage-2 propagation preserving unique SKUs,
     `_F`/`_B`/`_C` files, and independent Stage-3 grades/centering.
  3. `POST /api/batches/stacks/kick-out` (detaches SKU, promotes new leader when former leader kicked out,
     appends `Excluded_Identities`, and masks former identity during re-identification) + `POST /api/batches/stacks/merge`.
  4. `P1 -> P2 -> P3` priority claiming (`priority_lane ASC, batting_order ASC, item_id ASC`), dynamic mid-slice
     `P1` preemption ahead of `P2`/`P3`, `P3` Unknown Set abstinence routing, `allow_cardsight` caps (25/batch, 1/stack),
     and on-demand `POST /api/batches/cardsight-identify` with stack propagation.
  5. Stage-3 (`slot_polish_1..2`) strict dormancy while Stage-0/1/2 items are `pending`/`claimed`, `force=True`
     override via `/api/inventory/backfill-stage2`, post-commit/post-drain Stage-3 trigger, and
     `/api/dev/prototypes/status` + `/api/dev/prototypes/rebuild` + TCDB post-scrape incremental hook.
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
_BOOT_TMP = Path(tempfile.gettempdir()) / "tabulas_v28_boot_sandbox"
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
    import cli
    import launch_tabulas_hub as hub

    hub_dir = tmp_path / "hub"
    lib_dir = tmp_path / "lib"
    arc_dir = tmp_path / "arc"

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
        daily_logs,
        reports_dir,
        arc_dir,
    ):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_GPU_LAUNCH_STAGGER_SEC", "0")
    monkeypatch.setenv("TABULAS_STAGE2_IN_PROCESS", "1")

    for mod in (cfg, db, bp, cli, hub):
        for attr, val in (
            ("BASE_DIR", hub_dir),
            ("SET_LIBRARY_ROOT", lib_dir),
            ("ARCHIVE_DIR", arc_dir),
            ("ARCHIVE_LOGS_DIR", arc_dir / "Logs"),
            ("BATCHES_DIR", batches_dir),
            ("INPUT_PATH", incoming_dir),
            ("FALLBACK_SCAN_PATH", fallback_scans),
            ("REVIEWED_CARDS_DIR", reviewed_dir),
            ("REFERENCE_TEMPLATES_DIR", ref_dir),
            ("INVENTORY_DIR", inv_dir),
            ("INVENTORY_FILE", inv_file),
            ("ACTIVE_BATCH_FILE", active_batch_file),
            ("SKU_COUNTER_FILE", sku_counter_file),
            ("CHECKLIST_PATH", chk_path),
            ("SET_CHECKLISTS_DIR", set_chk_dir),
            ("LOGS_DIR", logs_dir),
            ("CACHE_DIR", hub_dir / "Cache"),
            ("CACHE_SYSTEM_DIR", logs_dir),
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

    return {
        "hub": hub_dir,
        "lib": lib_dir,
        "arc": arc_dir,
        "batches": batches_dir,
        "incoming": incoming_dir,
        "reviewed": reviewed_dir,
        "ref_dir": ref_dir,
        "inv_file": inv_file,
        "chk_path": chk_path,
        "logs_dir": logs_dir,
        "db_path": logs_dir / "global_scan_queue.sqlite3",
    }


@pytest.fixture(autouse=True)
def _cleanup_readers_and_polish():
    yield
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


def _draw_card_pair(
    folder: Path,
    idx_1based: int,
    *,
    border_bgr: tuple[int, int, int] = (238, 238, 238),
    subject_seed: int = 101,
    card_num_txt: str = "SMLB-1",
    cmp_txt: str = "CMP012345",
    add_glare: bool = False,
    skew_deg: float = 0.0,
) -> tuple[Path, Path]:
    """Draws a crisp synthetic card Front + Back scan pair on dark platen with controllable 4-signal features."""
    folder.mkdir(parents=True, exist_ok=True)
    H, W = 380, 276
    f_im = np.full((H, W, 3), 18, dtype=np.uint8)
    b_im = np.full((H, W, 3), 18, dtype=np.uint8)

    # Card outer box: (20, 20) -> (256, 360) => 236 x 340 (~1.44 portrait aspect)
    f_im[20:360, 20:256] = border_bgr

    # Deterministic textured subject photo inside [56:324, 48:228]
    rng = np.random.RandomState(subject_seed)
    photo_small = rng.randint(40, 195, size=(24, 18, 3), dtype=np.uint8)
    photo = cv2.resize(photo_small, (180, 268), interpolation=cv2.INTER_NEAREST)
    f_im[56:324, 48:228] = photo
    cv2.rectangle(f_im, (48, 56), (228, 324), (30, 45, 70), 2)
    cv2.putText(f_im, f"#{card_num_txt}", (60, 46), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (25, 25, 25), 2)

    if add_glare:
        # Large saturated pure-white specular washout across subject interior
        cv2.ellipse(f_im, (138, 190), (58, 42), 25.0, 0, 360, (255, 255, 255), -1)

    # Back layout with top card-number header + stat table lines + bottom CMP code
    b_im[20:360, 20:256] = (232, 230, 224)
    cv2.putText(b_im, f"NO. {card_num_txt}", (34, 52), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (20, 20, 20), 2)
    for row_y in range(95, 285, 24):
        cv2.line(b_im, (36, row_y), (240, row_y), (90, 95, 105), 2)
    cv2.putText(b_im, cmp_txt, (72, 344), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (30, 30, 30), 1)

    if abs(skew_deg) > 0.1:
        M = cv2.getRotationMatrix2D((W / 2.0, H / 2.0), skew_deg, 0.92)
        f_im = cv2.warpAffine(f_im, M, (W, H), borderValue=(18, 18, 18))
        b_im = cv2.warpAffine(b_im, M, (W, H), borderValue=(18, 18, 18))

    f_path = folder / f"PS_{idx_1based:04d}_F.png"
    b_path = folder / f"PS_{idx_1based:04d}_B.png"
    cv2.imwrite(str(f_path), f_im)
    cv2.imwrite(str(b_path), b_im)
    return f_path, b_path


class _EphemeralHubServer:
    """Starts `TabulasHubRequestHandler` on ephemeral `127.0.0.1:0` in-process for `%TEMP%` API tests."""

    def __init__(self):
        import launch_tabulas_hub as hub

        self.server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
        self.port = int(self.server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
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
            conn.request("POST", path, body=data, headers={"Content-Type": "application/json", "Content-Length": str(len(data))})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        finally:
            conn.close()


# ==============================================================================
# 1. PHYSICAL SKU & SCAN_ORDER PRESERVATION ACROSS OUT-OF-ORDER P1/P2/P3 FINISH
# ==============================================================================
def test_stage0_physical_sku_order_preserved_under_p1_p2_p3_lanes(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_sandbox(monkeypatch, tmp_path)
    b_folder = paths["incoming"] / "Order_Preservation_Batch"

    lanes_by_src: dict[str, int] = {}
    planned_lanes = [3, 2, 1, 3, 1, 2]
    for idx, lane in enumerate(planned_lanes, start=1):
        f_p, _ = _draw_card_pair(
            b_folder,
            idx,
            subject_seed=500 + idx,
            card_num_txt=f"ORD-{idx}",
            cmp_txt=f"CMP000{idx}",
        )
        lanes_by_src[f_p.name] = lane

    enq = gsq.enqueue_scoped_batches(
        [
            {
                "batch_name": "Order_Preservation_Batch",
                "batting_order": 1,
                "scope_mode": "unscoped_auto",
                "priority_lanes_by_source": lanes_by_src,
            }
        ],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )
    assert enq["total_cards_enqueued"] == 6

    execution_order_lanes: list[int] = []
    execution_order_scan_idx: list[int] = []

    def _proc(item_ctx: dict[str, Any]) -> dict[str, Any]:
        execution_order_lanes.append(int(item_ctx["priority_lane"]))
        execution_order_scan_idx.append(int(item_ctx["scan_index"]))
        return {
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": f"ORD-{item_ctx['scan_index'] + 1}",
            "Player": f"Player_{item_ctx['scan_index'] + 1}",
        }

    gsq.run_queue_consumer_worker(
        "slot_1",
        slice_size=8,
        db_path=paths["db_path"],
        card_processor_fn=_proc,
    )

    # Worker MUST execute P1 -> P2 -> P3 (out of physical scan order!)
    assert execution_order_lanes == [1, 1, 2, 2, 3, 3]
    assert execution_order_scan_idx == [2, 4, 1, 5, 0, 3]

    # Manifest MUST preserve exact physical 1..6 Scan_Order and contiguous monotonic SKUs!
    man_df = pd.read_csv(
        paths["batches"] / "Order_Preservation_Batch" / "Batch_Inventory_Manifest.csv",
        dtype=str,
        keep_default_na=False,
    )
    assert man_df["Scan_Order"].tolist() == ["1", "2", "3", "4", "5", "6"]
    skus_int = [int(s) for s in man_df["SKU"].tolist()]
    assert skus_int == list(range(skus_int[0], skus_int[0] + 6))
    assert man_df["Player"].tolist() == [f"Player_{i}" for i in range(1, 7)]


# ==============================================================================
# 2. 4-SIGNAL COPY-STACKING + LEADER PROPAGATION + INDEPENDENT GRADES/FILES
# ==============================================================================
def test_4signal_copy_stacking_and_leader_propagation_independent_grades(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq

    paths = _setup_sandbox(monkeypatch, tmp_path)
    b_folder = paths["incoming"] / "Stack_Batch"

    # Physical order:
    # 1: Base #SMLB-1 (Stack A leader)
    # 2: Pink border #SMLB-1 (MUST NOT merge into Base!)
    # 3: Base #SMLB-1 copy #2 (Stack A member seq=2)
    # 4: Chrome #CSMLB-1 (MUST NOT merge into Paper #SMLB-1!)
    # 5: Glared + skewed Base #SMLB-1 (MUST stay standalone flagged row!)
    # 6: Base #SMLB-1 copy #3 (Stack A member seq=3)
    f1, _ = _draw_card_pair(b_folder, 1, border_bgr=(238, 238, 238), subject_seed=77, card_num_txt="SMLB-1", cmp_txt="CMP210")
    f2, _ = _draw_card_pair(b_folder, 2, border_bgr=(195, 115, 245), subject_seed=77, card_num_txt="SMLB-1", cmp_txt="CMP210")  # Pink BGR
    f3, _ = _draw_card_pair(b_folder, 3, border_bgr=(238, 238, 238), subject_seed=77, card_num_txt="SMLB-1", cmp_txt="CMP210")
    f4, _ = _draw_card_pair(b_folder, 4, border_bgr=(238, 238, 238), subject_seed=77, card_num_txt="CSMLB-1", cmp_txt="CMP245")  # Chrome
    f5, _ = _draw_card_pair(
        b_folder, 5, border_bgr=(238, 238, 238), subject_seed=77, card_num_txt="SMLB-1", cmp_txt="CMP210", add_glare=True, skew_deg=9.0
    )
    f6, _ = _draw_card_pair(b_folder, 6, border_bgr=(238, 238, 238), subject_seed=77, card_num_txt="SMLB-1", cmp_txt="CMP210")

    ocr_map = {
        f1.name: {"card_number": "SMLB-1", "cmp_code": "CMP210", "ocr_confidence": 200},
        f2.name: {"card_number": "SMLB-1", "cmp_code": "CMP210", "ocr_confidence": 195},
        f3.name: {"card_number": "SMLB-1", "cmp_code": "CMP210", "ocr_confidence": 200},
        f4.name: {"card_number": "CSMLB-1", "cmp_code": "CMP245", "ocr_confidence": 200},
        f5.name: {"card_number": "SMLB-1", "cmp_code": "CMP210", "ocr_confidence": 130},
        f6.name: {"card_number": "SMLB-1", "cmp_code": "CMP210", "ocr_confidence": 200},
    }

    gsq.enqueue_scoped_batches(
        [
            {
                "batch_name": "Stack_Batch",
                "batting_order": 1,
                "scope_mode": "unscoped_auto",
                "ocr_signals_by_source": ocr_map,
            }
        ],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )

    stage2_called_scan_indices: list[int] = []

    def _stage2_id(it: dict[str, Any]) -> dict[str, Any]:
        s_idx = int(it["scan_index"])
        stage2_called_scan_indices.append(s_idx)
        if s_idx == 0:
            return {"Set": "2026 Topps Series 1 Baseball", "Subset_Parallel": "Stars of MLB", "Card_Number": "SMLB-1", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Needs_Review": "False"}
        if s_idx == 1:
            return {"Set": "2026 Topps Series 1 Baseball", "Subset_Parallel": "Stars of MLB Pink", "Card_Number": "SMLB-1", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Needs_Review": "False"}
        if s_idx == 3:
            return {"Set": "2026 Topps Series 1 Baseball", "Subset_Parallel": "Chrome Stars of MLB", "Card_Number": "CSMLB-1", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Needs_Review": "False"}
        return {"Set": "2026 Topps Series 1 Baseball", "Subset_Parallel": "Stars of MLB", "Card_Number": "SMLB-1", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers", "Needs_Review": "True", "Review_Reason": "glare_skew_anomaly"}

    gsq.run_queue_consumer_worker("slot_1", db_path=paths["db_path"], card_processor_fn=_stage2_id)

    # Stage-2 ONLY ran on the 4 leaders (indices 0, 1, 3, 4) — NEVER on stacked members (indices 2, 5)!
    assert sorted(stage2_called_scan_indices) == [0, 1, 3, 4]

    out_dir = paths["batches"] / "Stack_Batch"
    man_df = pd.read_csv(out_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert len(man_df) == 6
    assert len(set(man_df["SKU"].tolist())) == 6

    # Base copies (rows 0, 2, 5) share one Stack_ID with leader + 2 members (Stack_Seq 1, 2, 3)
    base_sid = man_df.iloc[0]["Stack_ID"]
    assert man_df.iloc[0]["Stack_Role"] == "leader"
    assert man_df.iloc[0]["Stack_Count"] == "3"
    assert man_df.iloc[0]["Stack_Seq"] == "1"
    assert man_df.iloc[2]["Stack_ID"] == base_sid
    assert man_df.iloc[2]["Stack_Role"] == "member"
    assert man_df.iloc[2]["Stack_Seq"] == "2"
    assert man_df.iloc[5]["Stack_ID"] == base_sid
    assert man_df.iloc[5]["Stack_Role"] == "member"
    assert man_df.iloc[5]["Stack_Seq"] == "3"

    # Pink (row 1), Chrome #CSMLB-1 (row 3), and Glared/Skewed (row 4) stayed strictly separate!
    assert man_df.iloc[1]["Stack_ID"] != base_sid and man_df.iloc[1]["Stack_Count"] == "1"
    assert man_df.iloc[3]["Stack_ID"] != base_sid and man_df.iloc[3]["Stack_Count"] == "1"
    assert man_df.iloc[4]["Stack_ID"] != base_sid and man_df.iloc[4]["Stack_Count"] == "1"

    # Leader identity propagated to members, and each member owns its unique SKU preview & Front/Back filename!
    for member_idx in (0, 2, 5):
        r_m = man_df.iloc[member_idx]
        m_sku = r_m["SKU"]
        assert r_m["Player"] == "Shohei Ohtani"
        assert r_m["Subset_Parallel"] == "Stars of MLB"
        assert m_sku in r_m["Front_File"]
        assert m_sku in r_m["Back_File"]
        if member_idx in (2, 5):
            assert (out_dir / "_previews" / f"{m_sku}_F.webp").is_file()
            assert (out_dir / "_previews" / f"{m_sku}_B.webp").is_file()

    # Run independent Stage-3 grading across the 3 stack copies -> each member gets its OWN distinct grade/centering & _C file!
    distinct_grades = {
        man_df.iloc[0]["SKU"]: ("10", "50/50"),
        man_df.iloc[2]["SKU"]: ("9", "56/44"),
        man_df.iloc[5]["SKU"]: ("8", "63/37"),
    }

    def _indep_stage3(od: Path, sku_arg: str, **_kw) -> dict[str, Any]:
        psa_v, lr_v = distinct_grades[sku_arg]
        c_file = f"corners_{sku_arg}_C.jpg"
        (Path(od) / c_file).write_bytes(b"fake_jpg")
        return {
            "ok": True,
            "corners_file": c_file,
            "grade_fields": {
                "Est_PSA": psa_v,
                "Est_BGS": psa_v,
                "Est_Grade": f"PSA {psa_v}",
                "Centering_LR": lr_v,
                "Centering_TB": "51/49",
            },
        }

    gsq.set_stage2_polish_fn(_indep_stage3)
    gsq.enqueue_stage2_polish("Stack_Batch", list(distinct_grades.keys()), db_path=paths["db_path"], out_dir=out_dir)
    assert gsq.wait_for_stage2_polish_idle(db_path=paths["db_path"], timeout=10.0)

    man_graded = pd.read_csv(out_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
    for sk_k, (exp_psa, exp_lr) in distinct_grades.items():
        assert man_graded.loc[sk_k, "Est_PSA"] == exp_psa
        assert man_graded.loc[sk_k, "Centering_LR"] == exp_lr
        assert man_graded.loc[sk_k, "Corners_File"] == f"corners_{sk_k}_C.jpg"


# ==============================================================================
# 3. KICK-OUT NEGATIVE EXCLUSION & STACK MERGE HTTP ENDPOINTS
# ==============================================================================
def test_stack_kick_out_negative_exclusion_leader_promotion_and_merge_api(monkeypatch, tmp_path):
    paths = _setup_sandbox(monkeypatch, tmp_path)

    # Seed Master_Checklist.csv with #1 Aaron Judge [Base] AND #1 Mike Trout [Flagship Collection]
    pd.DataFrame(
        [
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Flagship Collection",
                "Card Number": "1",
                "Player": "Mike Trout",
                "Team": "Los Angeles Angels",
                "Print Run": "",
                "Attributes": "Insert",
            },
        ]
    ).to_csv(paths["chk_path"], index=False, encoding="utf-8-sig")

    b_dir = paths["batches"] / "KickMerge_Batch"
    b_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "Scan_Order": "1",
            "SKU": "0000101",
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Front_File": "2026_Topps_Base_1_Aaron_Judge_0000101_F.jpg",
            "Back_File": "2026_Topps_Base_1_Aaron_Judge_0000101_B.jpg",
            "Corners_File": "2026_Topps_Base_1_Aaron_Judge_0000101_C.jpg",
            "Est_PSA": "10",
            "Centering_LR": "50/50",
            "Needs_Review": "False",
            "Stack_ID": "stk_judge_101",
            "Stack_Role": "leader",
            "Stack_Count": "3",
            "Stack_Seq": "1",
            "Excluded_Identities": "[]",
            "Unknown_Card": "False",
        },
        {
            "Scan_Order": "2",
            "SKU": "0000102",
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Front_File": "2026_Topps_Base_1_Aaron_Judge_0000102_F.jpg",
            "Back_File": "2026_Topps_Base_1_Aaron_Judge_0000102_B.jpg",
            "Corners_File": "2026_Topps_Base_1_Aaron_Judge_0000102_C.jpg",
            "Est_PSA": "9",
            "Centering_LR": "55/45",
            "Needs_Review": "False",
            "Stack_ID": "stk_judge_101",
            "Stack_Role": "member",
            "Stack_Count": "3",
            "Stack_Seq": "2",
            "Excluded_Identities": "[]",
            "Unknown_Card": "False",
        },
        {
            "Scan_Order": "3",
            "SKU": "0000103",
            "Set": "2026 Topps Series 1 Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Front_File": "2026_Topps_Base_1_Aaron_Judge_0000103_F.jpg",
            "Back_File": "2026_Topps_Base_1_Aaron_Judge_0000103_B.jpg",
            "Corners_File": "2026_Topps_Base_1_Aaron_Judge_0000103_C.jpg",
            "Est_PSA": "8",
            "Centering_LR": "60/40",
            "Needs_Review": "False",
            "Stack_ID": "stk_judge_101",
            "Stack_Role": "member",
            "Stack_Count": "3",
            "Stack_Seq": "3",
            "Excluded_Identities": "[]",
            "Unknown_Card": "False",
        },
        {
            "Scan_Order": "4",
            "SKU": "0000104",
            "Set": "Unknown Set",
            "Subset_Parallel": "Unknown",
            "Card_Number": "#0",
            "Player": "Unknown Card",
            "Team": "",
            "Front_File": "Unknown_0000104_F.jpg",
            "Back_File": "Unknown_0000104_B.jpg",
            "Corners_File": "Unknown_0000104_C.jpg",
            "Est_PSA": "9.5",
            "Centering_LR": "52/48",
            "Needs_Review": "True",
            "Stack_ID": "stk_solo_104",
            "Stack_Role": "leader",
            "Stack_Count": "1",
            "Stack_Seq": "1",
            "Excluded_Identities": "[]",
            "Unknown_Card": "True",
        },
    ]
    pd.DataFrame(rows).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    with _EphemeralHubServer() as srv:
        # 1. Kick out slipped-in SKU 0000102 (#1 Trout Flagship Collection) -> masks #1 Judge [Base]!
        st1, ko1 = srv.post_json(
            "/api/batches/stacks/kick-out",
            {"batch_name": "KickMerge_Batch", "sku": "0000102", "reidentify": True},
        )
        assert st1 == 200 and ko1["ok"] is True
        assert any(
            ex["Player"] == "Aaron Judge" and ex["Card_Number"] == "1" and ex["Subset_Parallel"] == "Base"
            for ex in ko1["excluded_identities"]
        )
        assert ko1["card"]["Player"] == "Mike Trout"
        assert ko1["card"]["Subset_Parallel"] == "Flagship Collection"
        assert ko1["card"]["Stack_Role"] == "leader"
        assert ko1["card"]["Stack_Count"] == "1"

        # 2. Kick out the former stack LEADER (0000101) -> promotes remaining member 0000103 to leader!
        st2, ko2 = srv.post_json(
            "/api/batches/stacks/kick-out",
            {"batch_name": "KickMerge_Batch", "sku": "0000101", "reidentify": False},
        )
        assert st2 == 200 and ko2["promoted_leader_sku"] == "0000103"

        # 3. Merge outlier 0000104 into 0000103's stack -> syncs Judge identity while preserving 0000104's SKU & 52/48 grade!
        st3, mg = srv.post_json(
            "/api/batches/stacks/merge",
            {
                "batch_name": "KickMerge_Batch",
                "target_leader_sku": "0000103",
                "member_skus": ["0000104"],
            },
        )
        assert st3 == 200 and mg["stack_count"] == 2

    final_df = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
    assert final_df.loc["0000103", "Stack_Role"] == "leader"
    assert final_df.loc["0000103", "Stack_Count"] == "2"
    assert final_df.loc["0000104", "Stack_Role"] == "member"
    assert final_df.loc["0000104", "Stack_ID"] == final_df.loc["0000103", "Stack_ID"]
    assert final_df.loc["0000104", "Player"] == "Aaron Judge"
    assert final_df.loc["0000104", "Est_PSA"] == "9.5"
    assert final_df.loc["0000104", "Centering_LR"] == "52/48"
    assert "0000104" in final_df.loc["0000104", "Front_File"]


# ==============================================================================
# 4. P1 PREEMPTION + P3 UNKNOWN ABSTINENCE + CARDSIGHT CAPS + ON-DEMAND ENDPOINT
# ==============================================================================
def test_dynamic_p1_preemption_unknown_routing_cardsight_caps_and_ondemand_api(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq
    import Core.vision_grader as vg

    paths = _setup_sandbox(monkeypatch, tmp_path)

    # Part A: Dynamic P1 preemption mid-slice ahead of queued P3 items
    p3_folder = paths["incoming"] / "Slow_P3_Batch"
    p1_folder = paths["incoming"] / "Urgent_P1_Batch"
    p3_lanes = {}
    for i in range(1, 5):
        fp, _ = _draw_card_pair(p3_folder, i, subject_seed=800 + i, card_num_txt=f"P3-{i}", cmp_txt=f"CMP80{i}")
        p3_lanes[fp.name] = 3
    p1_lanes = {}
    for i in range(1, 3):
        fp, _ = _draw_card_pair(p1_folder, i, subject_seed=900 + i, card_num_txt=f"P1-{i}", cmp_txt=f"CMP90{i}")
        p1_lanes[fp.name] = 1

    gsq.enqueue_scoped_batches(
        [{"batch_name": "Slow_P3_Batch", "batting_order": 1, "priority_lanes_by_source": p3_lanes}],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )

    processed_sequence: list[tuple[str, int]] = []
    injected_p1 = [False]

    def _preempt_proc(it: dict[str, Any]) -> dict[str, Any]:
        processed_sequence.append((str(it["batch_name"]), int(it["priority_lane"])))
        if not injected_p1[0]:
            injected_p1[0] = True
            # Stage Urgent_P1_Batch while worker is mid-slice on card #1 of Slow_P3_Batch!
            gsq.enqueue_scoped_batches(
                [{"batch_name": "Urgent_P1_Batch", "batting_order": 2, "priority_lanes_by_source": p1_lanes}],
                db_path=paths["db_path"],
                auto_spawn_workers=False,
            )
        if int(it["priority_lane"]) == 3:
            return {"Set": "Unknown Set", "Subset_Parallel": "Unknown", "Card_Number": "0", "Player": "Unknown Card", "Unknown_Card": "True", "Needs_Review": "True"}
        return {"Set": "2026 Topps Series 1 Baseball", "Subset_Parallel": "Base", "Card_Number": "1", "Player": "Bobby Witt Jr."}

    gsq.run_queue_consumer_worker("slot_1", slice_size=4, db_path=paths["db_path"], card_processor_fn=_preempt_proc)

    # After 1st P3 card, worker preempted remaining 3 P3 cards, ran BOTH P1 cards immediately, then finished P3!
    assert processed_sequence == [
        ("Slow_P3_Batch", 3),
        ("Urgent_P1_Batch", 1),
        ("Urgent_P1_Batch", 1),
        ("Slow_P3_Batch", 3),
        ("Slow_P3_Batch", 3),
        ("Slow_P3_Batch", 3),
    ]

    p3_man = pd.read_csv(paths["batches"] / "Slow_P3_Batch" / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert (p3_man["Set"] == "Unknown Set").all()
    assert (p3_man["Unknown_Card"] == "True").all()
    assert (p3_man["Needs_Review"] == "True").all()

    # Part B: CardSightAI batch cap (max 25/batch) & stack cap (max 1/stack) + allow_cardsight=False block
    gsq.enqueue_scoped_batches(
        [{"batch_name": "No_CS_Batch", "batting_order": 3, "allow_cardsight": False, "folder_path": str(p1_folder)}],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )
    denied = gsq.try_reserve_batch_cardsight_call("No_CS_Batch", "stk_1", db_path=paths["db_path"])
    assert denied["allowed"] is False and denied["reason"] == "allow_cardsight_disabled"

    cs_cap_folder = paths["incoming"] / "CS_Cap_Batch"
    _draw_card_pair(cs_cap_folder, 1, subject_seed=999, card_num_txt="CAP-1", cmp_txt="CMP999")
    gsq.enqueue_scoped_batches(
        [{"batch_name": "CS_Cap_Batch", "batting_order": 4, "allow_cardsight": True}],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )
    # 1st call on stk_dup succeeds; 2nd call on same stk_dup is rejected (max 1/stack!)
    r1 = gsq.try_reserve_batch_cardsight_call("CS_Cap_Batch", "stk_dup", db_path=paths["db_path"])
    r2 = gsq.try_reserve_batch_cardsight_call("CS_Cap_Batch", "stk_dup", db_path=paths["db_path"])
    assert r1["allowed"] is True
    assert r2["allowed"] is False and r2["reason"] == "stack_cap_exceeded"

    # Remaining 24 distinct stacks succeed (total 25), and 26th stack is rejected (max 25/batch!)
    allowed_count = 1
    for k in range(2, 31):
        rk = gsq.try_reserve_batch_cardsight_call("CS_Cap_Batch", f"stk_{k}", db_path=paths["db_path"])
        if rk["allowed"]:
            allowed_count += 1
    assert allowed_count == 25

    # Part C: On-Demand POST /api/batches/cardsight-identify updates Unknown Stack Leader + propagates to Stack Members!
    unk_b_dir = paths["batches"] / "Unknown_Stack_Batch"
    unk_b_dir.mkdir(parents=True, exist_ok=True)
    f_u1, b_u1 = _draw_card_pair(unk_b_dir, 1, subject_seed=321, card_num_txt="UNK-7", cmp_txt="CMP777")
    f_u2, b_u2 = _draw_card_pair(unk_b_dir, 2, subject_seed=321, card_num_txt="UNK-7", cmp_txt="CMP777")
    pd.DataFrame(
        [
            {
                "Scan_Order": "1",
                "SKU": "0000501",
                "Set": "Unknown Set",
                "Subset_Parallel": "Unknown",
                "Card_Number": "#0",
                "Player": "Unknown Card",
                "Team": "",
                "Front_File": f_u1.name,
                "Back_File": b_u1.name,
                "Corners_File": "",
                "Needs_Review": "True",
                "Stack_ID": "stk_unk_501",
                "Stack_Role": "leader",
                "Stack_Count": "2",
                "Stack_Seq": "1",
                "Excluded_Identities": "[]",
                "Unknown_Card": "True",
            },
            {
                "Scan_Order": "2",
                "SKU": "0000502",
                "Set": "Unknown Set",
                "Subset_Parallel": "Unknown",
                "Card_Number": "#0",
                "Player": "Unknown Card",
                "Team": "",
                "Front_File": f_u2.name,
                "Back_File": b_u2.name,
                "Corners_File": "",
                "Needs_Review": "True",
                "Stack_ID": "stk_unk_501",
                "Stack_Role": "member",
                "Stack_Count": "2",
                "Stack_Seq": "2",
                "Excluded_Identities": "[]",
                "Unknown_Card": "True",
            },
        ]
    ).to_csv(unk_b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    cs_mock_calls: list[int] = []

    def _mock_cardsight_fallback(*_a, **_kw):
        cs_mock_calls.append(1)
        return {
            "Set": "2026 Topps Heritage Baseball",
            "Subset_Parallel": "Short Print",
            "Card_Number": "425",
            "Player": "Gunnar Henderson",
            "Team": "Baltimore Orioles",
            "Needs_Review": False,
            "OCR_Signals": "Tier5_CardSightAI_Mock",
        }

    monkeypatch.setattr(vg, "identify_card_with_cardsight_fallback", _mock_cardsight_fallback, raising=False)

    with _EphemeralHubServer() as srv:
        st_cs, res_cs = srv.post_json(
            "/api/batches/cardsight-identify",
            {"batch_name": "Unknown_Stack_Batch"},
        )
        assert st_cs == 200 and res_cs["ok"] is True
        assert res_cs["calls_made"] == 1 and len(cs_mock_calls) == 1
        assert sorted(res_cs["updated_skus"]) == ["0000501", "0000502"]
        assert res_cs["propagated_member_skus"] == ["0000502"]

    unk_after = pd.read_csv(unk_b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
    for sk_u in ("0000501", "0000502"):
        assert unk_after.loc[sk_u, "Set"] == "2026 Topps Heritage Baseball"
        assert unk_after.loc[sk_u, "Subset_Parallel"] == "Short Print"
        assert unk_after.loc[sk_u, "Player"] == "Gunnar Henderson"
        assert unk_after.loc[sk_u, "Unknown_Card"] == "False"
        assert sk_u in unk_after.loc[sk_u, "Front_File"]


# ==============================================================================
# 5. STAGE-3 DORMANCY + FORCE OVERRIDE + POST-COMMIT/DRAIN + PROTOTYPES DEV API
# ==============================================================================
def test_stage3_strict_dormancy_force_override_post_commit_and_prototypes_api(monkeypatch, tmp_path):
    import Core.global_scan_queue as gsq
    import cli

    paths = _setup_sandbox(monkeypatch, tmp_path)

    # Seed an ungraded committed card in _My_Collection + Inventory.csv
    set_col_dir = paths["reviewed"] / "2026 Topps Series 1 Baseball"
    set_col_dir.mkdir(parents=True, exist_ok=True)
    f_col, b_col = _draw_card_pair(set_col_dir, 1, subject_seed=42, card_num_txt="10", cmp_txt="CMP010")
    f_named = set_col_dir / "2026_Topps_Series_1_Baseball_Base_10_Paul_Skenes_[0000901]_F.png"
    b_named = set_col_dir / "2026_Topps_Series_1_Baseball_Base_10_Paul_Skenes_[0000901]_B.png"
    f_col.replace(f_named)
    b_col.replace(b_named)

    pd.DataFrame(
        [
            {
                "SKU": "0000901",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "10",
                "Player": "Paul Skenes",
                "Front_File": f_named.name,
                "Back_File": b_named.name,
                "Corners_File": "",
                "Est_PSA": "",
                "Grading_Notes": "Stage-1 Fast ID (grading deferred)",
                "Is_Graded": "False",
                "Source_Batch": "Committed_Skenes",
            },
            {
                "SKU": "0000902",
                "Set": "2026 Topps Series 1 Baseball",
                "Subset": "Base",
                "Card Number": "11",
                "Player": "Elly De La Cruz",
                "Front_File": f_named.name,
                "Back_File": b_named.name,
                "Corners_File": "",
                "Est_PSA": "",
                "Grading_Notes": "Stage-1 Fast ID (grading deferred)",
                "Is_Graded": "False",
                "Source_Batch": "Committed_Elly",
            },
        ]
    ).to_csv(paths["inv_file"], index=False, encoding="utf-8-sig")

    graded_by_stage3: list[str] = []

    def _mock_stage3_polish(_out_dir, sku_s: str, **_kw) -> dict[str, Any]:
        graded_by_stage3.append(str(sku_s))
        return {
            "ok": True,
            "committed_inventory": True,
            "grade_fields": {"Est_PSA": "10", "Est_BGS": "9.5", "Centering_LR": "50/50", "Centering_TB": "50/50"},
            "corners_file": "",
        }

    gsq.set_stage2_polish_fn(_mock_stage3_polish)

    # Stage an active scan batch so `has_active_scan_queue_work()` is True!
    active_scan_dir = paths["incoming"] / "Active_Scan_Batch"
    _draw_card_pair(active_scan_dir, 1, subject_seed=55, card_num_txt="55", cmp_txt="CMP055")
    gsq.enqueue_scoped_batches(
        [{"batch_name": "Active_Scan_Batch", "batting_order": 1}],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )
    assert gsq.has_active_scan_queue_work(paths["db_path"]) is True

    # 1. Post-commit auto-trigger while scan queue is active MUST enqueue SKU 0000901 but stay STRICTLY DORMANT!
    post_c_dormant = gsq.enqueue_committed_skus_for_stage3(["0000901"], db_path=paths["db_path"])
    assert post_c_dormant["enqueued"] == 1
    assert post_c_dormant["dormant"] is True
    assert post_c_dormant["workers_started"] == 0
    time.sleep(0.15)
    assert graded_by_stage3 == []

    with _EphemeralHubServer() as srv:
        # 2. /api/inventory/backfill-stage2 WITHOUT force stays dormant while scan queue has pending items!
        st_bf0, bf0 = srv.post_json("/api/inventory/backfill-stage2", {"skus": ["0000901"], "force": False})
        assert st_bf0 == 200 and bf0["dormant"] is True and bf0["workers_started"] == 0
        assert graded_by_stage3 == []

        # 3. /api/inventory/backfill-stage2 WITH force=True overrides dormancy and grades 0000901 immediately!
        st_bf1, bf1 = srv.post_json("/api/inventory/backfill-stage2", {"skus": ["0000901"], "force": True})
        assert st_bf1 == 200 and bf1["force"] is True and bf1["dormant"] is False
        assert gsq.wait_for_stage2_polish_idle(db_path=paths["db_path"], timeout=10.0)
        assert "0000901" in graded_by_stage3

        # 4. Enqueue SKU 0000902 post-commit while Active_Scan_Batch is still pending -> stays dormant,
        #    then drain Active_Scan_Batch -> automatically wakes Stage-3 and grades 0000902!
        post_c2 = gsq.enqueue_committed_skus_for_stage3(["0000902"], db_path=paths["db_path"])
        assert post_c2["dormant"] is True
        assert "0000902" not in graded_by_stage3

        gsq.run_queue_consumer_worker(
            "slot_1",
            db_path=paths["db_path"],
            card_processor_fn=lambda _it: {"Set": "2026 Topps Series 1 Baseball", "Player": "Active Done", "Needs_Review": "True"},
        )
        assert gsq.has_active_scan_queue_work(paths["db_path"]) is False
        assert gsq.wait_for_stage2_polish_idle(db_path=paths["db_path"], timeout=10.0)
        assert "0000902" in graded_by_stage3

        # 5. Prototype Cache Dev Endpoints (`/api/dev/prototypes/status` + `/api/dev/prototypes/rebuild`) & CLI TCDB hook
        ref_set_dir = paths["ref_dir"] / "2026 Topps Series 1 Baseball"
        ref_set_dir.mkdir(parents=True, exist_ok=True)
        rf_p, rb_p = _draw_card_pair(ref_set_dir, 1, subject_seed=601, card_num_txt="1", cmp_txt="CMP001")
        rf_p.replace(ref_set_dir / "2026_Topps_Series_1_Baseball_[Base]_1_Aaron_Judge_F.jpg")
        rb_p.replace(ref_set_dir / "2026_Topps_Series_1_Baseball_[Base]_1_Aaron_Judge_B.jpg")

        st_ps0, ps0 = srv.get_json("/api/dev/prototypes/status")
        assert st_ps0 == 200 and ps0["ok"] is True

        st_rb, rb_res = srv.post_json(
            "/api/dev/prototypes/rebuild",
            {"set_names": ["2026 Topps Series 1 Baseball"], "incremental": True, "sync": True},
        )
        assert st_rb == 200 and rb_res["ok"] is True and rb_res["sync"] is True

        st_ps1, ps1 = srv.get_json("/api/dev/prototypes/status")
        assert st_ps1 == 200 and ps1["ready"] is True and int(ps1["generation"]) >= 1

        # Verify CLI post-TCDB-scrape incremental prototype hook
        hook_logs: list[str] = []
        hook_res = cli._run_incremental_prototype_hook_after_tcdb_scrape(
            "tcdb_scrape",
            {"target_queue": {"2026 Topps Series 1 Baseball": "mock_url"}},
            log_cb=hook_logs.append,
        )
        assert isinstance(hook_res, dict)
        assert any("[Prototype Hook]" in ln for ln in hook_logs)
