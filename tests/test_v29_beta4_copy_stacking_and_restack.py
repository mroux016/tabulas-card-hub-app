from __future__ import annotations

import csv
import http.client
import io
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pandas as pd
from PIL import Image
import pytest


def _setup_isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    import Core.batch_processor as bp
    import Core.compute_backend as cb
    import Core.config as cfg
    import Core.database as db
    import Core.global_scan_queue as gsq
    import Core.review_api_helpers as rah
    import launch_tabulas_hub as hub

    hub_dir = tmp_path / "Hub"
    lib_dir = tmp_path / "SetLib"
    arc_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    batches_dir = lib_dir / "Unprocessed_Cards" / "Batches"
    incoming_dir = lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = lib_dir / "_My_Collection"
    ref_dir = lib_dir / "Reference_Library"
    data_dir = hub_dir / "Data"
    logs_dir = hub_dir / "Cache" / "System"

    for d in (hub_dir, lib_dir, arc_dir, vault_dir, batches_dir, incoming_dir, reviewed_dir, ref_dir, data_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    chk_path = data_dir / "Master_Checklist.csv"
    chk_path.write_text(
        "Set,Subset,Card Number,Player,Team,Print Run,Attributes\n"
        "2026 Topps Baseball,Base,359,Adael Amador,Colorado Rockies,,\n"
        "2026 Topps Baseball,All-Star Game,359,Adael Amador,Colorado Rockies,,\n"
        "2026 Topps Baseball,Pink Holo Foil,359,Adael Amador,Colorado Rockies,,\n"
        "2026 Topps Baseball,First Pitch,FP-14,Madison Marilla,MLB,,\n",
        encoding="utf-8-sig",
    )

    monkeypatch.setenv("CARDS_BASE_DIR", str(hub_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    for mod in (cfg, db, gsq, bp, rah, hub):
        for attr, val in (
            ("BASE_DIR", hub_dir),
            ("SET_LIBRARY_ROOT", lib_dir),
            ("ARCHIVE_DIR", arc_dir),
            ("BATCHES_DIR", batches_dir),
            ("INPUT_PATH", incoming_dir),
            ("REVIEWED_CARDS_DIR", reviewed_dir),
            ("REFERENCE_TEMPLATES_DIR", ref_dir),
            ("CHECKLIST_PATH", chk_path),
            ("CACHE_DIR", hub_dir / "Cache"),
            ("CACHE_SYSTEM_DIR", logs_dir),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", logs_dir / "compute_settings.json", raising=False)
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", logs_dir / "gpu_claims.json", raising=False)
    gsq.set_stage2_polish_fn(None)
    return {
        "hub": hub_dir,
        "lib": lib_dir,
        "batches": batches_dir,
        "incoming": incoming_dir,
        "chk": chk_path,
        "db_path": logs_dir / "global_scan_queue.sqlite3",
    }


def _make_card_bgr(
    *,
    border_bgr: tuple[int, int, int] = (238, 238, 238),
    seed: int = 77,
    card_num_txt: str = "359",
    cmp_txt: str = "CMP099812",
) -> tuple[np.ndarray, np.ndarray]:
    H, W = 336, 240
    f = np.full((H, W, 3), border_bgr, dtype=np.uint8)
    rng = np.random.RandomState(seed)
    art = rng.randint(45, 195, size=(28, 20, 3), dtype=np.uint8)
    art_up = cv2.resize(art, (192, 268), interpolation=cv2.INTER_NEAREST)
    f[34:302, 24:216] = art_up
    cv2.rectangle(f, (24, 34), (216, 302), (30, 35, 50), 2)
    cv2.putText(f, f"#{card_num_txt}", (48, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (25, 25, 25), 2)

    b = np.full((H, W, 3), (230, 228, 222), dtype=np.uint8)
    cv2.putText(b, f"NO. {card_num_txt}", (28, 42), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (20, 20, 20), 2)
    for yy in range(86, 260, 22):
        cv2.line(b, (28, yy), (212, yy), (80, 85, 95), 2)
    cv2.putText(b, cmp_txt, (56, 320), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (30, 30, 30), 1)
    return f, b


def _wrap_toploader_shifted(
    card_bgr: np.ndarray,
    *,
    shift_x: int = 0,
    shift_y: int = 0,
    l_delta: int = 0,
) -> np.ndarray:
    """Places a physical card inside a simulated cool-blue PVC toploader with `(shift_x, shift_y)` slide."""
    ch, cw = card_bgr.shape[:2]
    total_w = cw + 120
    total_h = ch + 140
    # Cool-blue PVC toploader frame in BGR: (228, 200, 185) => RGB (185, 200, 228)
    canvas = np.full((total_h, total_w, 3), (228, 200, 185), dtype=np.uint8)
    cx = 60 + shift_x
    cy = 70 + shift_y
    adj = np.clip(card_bgr.astype(np.int16) + l_delta, 0, 255).astype(np.uint8)
    canvas[cy : cy + ch, cx : cx + cw] = adj
    return canvas


class _EphemeralServer:
    def __init__(self) -> None:
        import launch_tabulas_hub as hub

        self.server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_EphemeralServer":
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)

    def get_json(self, path: str) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        finally:
            conn.close()

    def post_json(self, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        body = json.dumps(payload).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
        finally:
            conn.close()


# ==============================================================================
# (a) Toploader ±18px Shift Alignment & Batch-Wide Stacking Across Micro-Slices
# ==============================================================================
def test_toploader_shifted_copies_stack_across_separate_worker_micro_slices(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import Core.global_scan_queue as gsq
    from Core.copy_stacker import are_signatures_stack_compatible, extract_copy_stack_signature

    paths = _setup_isolated_env(monkeypatch, tmp_path)
    b_name = "Toploaders_Shift_Batch"
    inc_dir = paths["incoming"] / b_name
    inc_dir.mkdir(parents=True, exist_ok=True)

    card_f, card_b = _make_card_bgr(border_bgr=(238, 238, 238), seed=359, card_num_txt="359", cmp_txt="CMP102662")
    # Shift copy 1 by (-18, -12) and copy 2 by (+18, +12) inside PVC toploader frames + mild L* shimmer
    tl_f1 = _wrap_toploader_shifted(card_f, shift_x=-18, shift_y=-12, l_delta=-4)
    tl_b1 = _wrap_toploader_shifted(card_b, shift_x=-18, shift_y=-12, l_delta=-3)
    tl_f2 = _wrap_toploader_shifted(card_f, shift_x=+18, shift_y=+12, l_delta=+6)
    tl_b2 = _wrap_toploader_shifted(card_b, shift_x=+18, shift_y=+12, l_delta=+5)

    p_f1, p_b1 = inc_dir / "TL_0001_F.png", inc_dir / "TL_0001_B.png"
    p_f2, p_b2 = inc_dir / "TL_0002_F.png", inc_dir / "TL_0002_B.png"
    cv2.imwrite(str(p_f1), tl_f1)
    cv2.imwrite(str(p_b1), tl_b1)
    cv2.imwrite(str(p_f2), tl_f2)
    cv2.imwrite(str(p_b2), tl_b2)

    # 1. Verify direct Stage-0 compatibility on ±18px shifted PVC toploader scans
    sig1 = extract_copy_stack_signature(p_f1, p_b1, holder_type="toploader")
    sig2 = extract_copy_stack_signature(p_f2, p_b2, holder_type="toploader")
    ok_st0, rsn_st0 = are_signatures_stack_compatible(sig1, sig2)
    assert ok_st0 is True, f"Expected ±18px shifted toploader copies to stack, got: {rsn_st0}"

    # 2. Enqueue with `enable_copy_stacking=False` initially and process in 1-card worker micro-slices
    #    (`slice_size=1`) to prove batch-wide consolidation stacks copies processed in separate micro-slices!
    enq = gsq.enqueue_scoped_batches(
        [
            {
                "batch_name": b_name,
                "batting_order": 1,
                "scope_mode": "unscoped_auto",
                "enable_copy_stacking": False,
            }
        ],
        db_path=paths["db_path"],
        auto_spawn_workers=False,
    )
    assert enq["total_cards_enqueued"] == 2

    def _proc_single(item_ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "All-Star Game",
            "Card_Number": "359",
            "Player": "Adael Amador",
            "Team": "Colorado Rockies",
            "Print_Run": "",
            "Needs_Review": "False",
            "Manual_Override": "False",
        }

    # Two separate 1-card worker micro-slices (`slice_size=1`)
    gsq.run_queue_consumer_worker(
        "slot_1",
        slice_size=1,
        db_path=paths["db_path"],
        card_processor_fn=_proc_single,
    )

    man_p = paths["batches"] / b_name / "Batch_Inventory_Manifest.csv"
    df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
    assert len(df) == 2
    assert df["Stack_ID"].nunique() == 1
    assert df["Stack_Role"].tolist() == ["leader", "member"]
    assert df["Stack_Count"].tolist() == ["2", "2"]
    assert df["Stack_Seq"].tolist() == ["1", "2"]


# ==============================================================================
# (b) Dynamic Split & Merge on Edits (`apply_to_stack=False` / `True` & Kick-Out)
# ==============================================================================
def test_dynamic_split_and_merge_on_member_edit_and_kickout_respect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from Core.review_api_helpers import kick_out_batch_stack_sku, update_batch_card

    paths = _setup_isolated_env(monkeypatch, tmp_path)
    b_name = "Dynamic_Split_Merge_Batch"
    b_dir = paths["batches"] / b_name
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)

    base_f, _ = _make_card_bgr(border_bgr=(238, 238, 238), seed=41, card_num_txt="359")
    pink_f, _ = _make_card_bgr(border_bgr=(195, 110, 245), seed=41, card_num_txt="359")

    # 3× Base stack (0000001..0000003) + 1× existing Pink Holo Foil standalone (0000004)
    for sk, img_bgr in (("0000001", base_f), ("0000002", base_f), ("0000003", pink_f), ("0000004", pink_f)):
        Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)).save(b_dir / "_previews" / f"{sk}_F.webp", format="WEBP")

    headers = [
        "SKU", "Scan_Order", "Set", "Subset_Parallel", "Card_Number", "Player", "Team", "Print_Run",
        "Front_File", "Back_File", "Needs_Review", "Manual_Override", "Excluded_Identities",
        "Unknown_Card", "Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq",
    ]
    rows_init = [
        {
            "SKU": "0000001", "Scan_Order": "1", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base",
            "Card_Number": "359", "Player": "Adael Amador", "Team": "Colorado Rockies", "Print_Run": "",
            "Front_File": "_previews/0000001_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "True",
            "Excluded_Identities": "[]", "Unknown_Card": "False",
            "Stack_ID": "stk_dyn_0000001", "Stack_Role": "leader", "Stack_Count": "3", "Stack_Seq": "1",
        },
        {
            "SKU": "0000002", "Scan_Order": "2", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base",
            "Card_Number": "359", "Player": "Adael Amador", "Team": "Colorado Rockies", "Print_Run": "",
            "Front_File": "_previews/0000002_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "True",
            "Excluded_Identities": "[]", "Unknown_Card": "False",
            "Stack_ID": "stk_dyn_0000001", "Stack_Role": "member", "Stack_Count": "3", "Stack_Seq": "2",
        },
        {
            "SKU": "0000003", "Scan_Order": "3", "Set": "2026 Topps Baseball", "Subset_Parallel": "Base",
            "Card_Number": "359", "Player": "Adael Amador", "Team": "Colorado Rockies", "Print_Run": "",
            "Front_File": "_previews/0000003_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "True",
            "Excluded_Identities": "[]", "Unknown_Card": "False",
            "Stack_ID": "stk_dyn_0000001", "Stack_Role": "member", "Stack_Count": "3", "Stack_Seq": "3",
        },
        {
            "SKU": "0000004", "Scan_Order": "4", "Set": "2026 Topps Baseball", "Subset_Parallel": "Pink Holo Foil",
            "Card_Number": "359", "Player": "Adael Amador", "Team": "Colorado Rockies", "Print_Run": "",
            "Front_File": "_previews/0000004_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "True",
            "Excluded_Identities": "[]", "Unknown_Card": "False",
            "Stack_ID": "stk_dyn_0000004", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
        },
    ]
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    with man_p.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers, lineterminator="\n")
        w.writeheader()
        w.writerows(rows_init)
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps(
            {
                r["SKU"]: {
                    "sku": r["SKU"],
                    "batch_name": b_name,
                    "preview_f_path": r["Front_File"],
                    "stack_id": r["Stack_ID"],
                    "stack_role": r["Stack_Role"],
                    "stack_count": int(r["Stack_Count"]),
                    "stack_seq": int(r["Stack_Seq"]),
                    "manual_override": True,
                }
                for r in rows_init
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 1. Edit 1 member (`0000003`) of the 3× Base stack to `Pink Holo Foil` with `apply_to_stack=False`:
    #    -> MUST split out of Base (leaving 2× Base) AND automatically merge with `0000004` into 2× Pink Holo Foil!
    upd = update_batch_card(
        b_dir,
        b_name,
        {"SKU": "0000003", "Subset_Parallel": "Pink Holo Foil", "Manual_Override": "True"},
        apply_to_stack=False,
    )
    assert upd["ok"] is True
    by_sku = {str(c["SKU"]): c for c in upd["cards"]}
    assert by_sku["0000001"]["stack_count"] == 2 and by_sku["0000001"]["Stack_Count"] == "2" and by_sku["0000001"]["Stack_Role"] == "leader"
    assert by_sku["0000002"]["stack_count"] == 2 and by_sku["0000002"]["Stack_Count"] == "2" and by_sku["0000002"]["Stack_Role"] == "member"
    assert by_sku["0000001"]["Stack_ID"] == by_sku["0000002"]["Stack_ID"]

    assert by_sku["0000003"]["stack_count"] == 2 and by_sku["0000003"]["Stack_Count"] == "2" and by_sku["0000003"]["Stack_Role"] == "leader"
    assert by_sku["0000004"]["stack_count"] == 2 and by_sku["0000004"]["Stack_Count"] == "2" and by_sku["0000004"]["Stack_Role"] == "member"
    assert by_sku["0000003"]["Stack_ID"] == by_sku["0000004"]["Stack_ID"]
    assert by_sku["0000003"]["Stack_ID"] != by_sku["0000001"]["Stack_ID"]

    # 2. Kick out `0000002` from the 2× Base stack (`reidentify=False`) -> stays detached on unchanged Base,
    #    then explicitly editing `0000002` to `Pink Holo Foil` clears stale detachment and merges into 3× Pink Holo Foil!
    st_ko, ko_res = kick_out_batch_stack_sku(paths["batches"], b_name, "0000002", reidentify=False)
    assert st_ko == 200 and ko_res["ok"] is True
    upd_after_ko = update_batch_card(
        b_dir,
        b_name,
        {"SKU": "0000002", "Subset_Parallel": "Pink Holo Foil", "Manual_Override": "True"},
        apply_to_stack=False,
    )
    by_sku_2 = {str(c["SKU"]): c for c in upd_after_ko["cards"]}
    assert by_sku_2["0000001"]["stack_count"] == 1
    assert by_sku_2["0000002"]["stack_count"] == 3 and by_sku_2["0000002"]["Stack_Role"] == "leader"
    assert by_sku_2["0000003"]["stack_count"] == 3 and by_sku_2["0000003"]["Stack_Role"] == "member"
    assert by_sku_2["0000004"]["stack_count"] == 3 and by_sku_2["0000004"]["Stack_Role"] == "member"


# ==============================================================================
# (c) Unconfirmed Pink + Base Sharing Temporary `[Base]` Guess Do NOT Merge
# ==============================================================================
def test_unconfirmed_pink_and_base_do_not_merge_finish_vec_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from Core.copy_stacker import recompute_batch_copy_stacks

    paths = _setup_isolated_env(monkeypatch, tmp_path)
    b_name = "Finish_Guard_Batch"
    b_dir = paths["batches"] / b_name
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)

    base_f, _ = _make_card_bgr(border_bgr=(240, 240, 238), seed=99, card_num_txt="359")
    pink_f, _ = _make_card_bgr(border_bgr=(190, 95, 248), seed=99, card_num_txt="359")
    dark_f, _ = _make_card_bgr(border_bgr=(35, 35, 38), seed=99, card_num_txt="359")

    for sk, img_bgr in (("0000101", base_f), ("0000102", pink_f), ("0000103", dark_f), ("0000104", base_f)):
        Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)).save(b_dir / "_previews" / f"{sk}_F.webp", format="WEBP")

    headers = [
        "SKU", "Scan_Order", "Set", "Subset_Parallel", "Card_Number", "Player", "Print_Run",
        "Front_File", "Needs_Review", "Manual_Override", "Unknown_Card",
        "Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq",
    ]
    rows_init = [
        {
            "SKU": sk, "Scan_Order": str(i), "Set": "2026 Topps Baseball", "Subset_Parallel": "Base",
            "Card_Number": "359", "Player": "Adael Amador", "Print_Run": "",
            "Front_File": f"_previews/{sk}_F.webp", "Needs_Review": "True", "Manual_Override": "False",
            "Unknown_Card": "False", "Stack_ID": f"stk_fg_{sk}", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
        }
        for i, sk in enumerate(("0000101", "0000102", "0000103", "0000104"), start=1)
    ]
    with (b_dir / "Batch_Inventory_Manifest.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers, lineterminator="\n")
        w.writeheader()
        w.writerows(rows_init)

    res = recompute_batch_copy_stacks(b_name, batch_dir=b_dir, respect_detached=True)
    assert res["ok"] is True
    assert res["stack_groups"] == 1
    assert res["grouped_duplicates"] == 1

    df = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False).set_index("SKU")
    # Base copies (0000101 & 0000104) stack cleanly; Pink (0000102, high ΔMedChroma) & Dark (0000103, high |ΔMedV|) stay separate!
    assert df.loc["0000101", "Stack_Count"] == "2" and df.loc["0000101", "Stack_Role"] == "leader"
    assert df.loc["0000104", "Stack_Count"] == "2" and df.loc["0000104", "Stack_Role"] == "member"
    assert df.loc["0000101", "Stack_ID"] == df.loc["0000104", "Stack_ID"]
    assert df.loc["0000102", "Stack_Count"] == "1" and df.loc["0000102", "Stack_Role"] == "leader"
    assert df.loc["0000103", "Stack_Count"] == "1" and df.loc["0000103", "Stack_Role"] == "leader"


# ==============================================================================
# (d) `POST /api/batches/stacks/restack` on Already-Processed Manifest + `GET /api/batches`
#     & `App.jsx` Bootloader + Toolbar Checks
# ==============================================================================
def test_restack_endpoint_groups_existing_manifest_and_ui_bootloader(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import launch_tabulas_hub as hub

    paths = _setup_isolated_env(monkeypatch, tmp_path)
    b_name = "Toploaders_-_12022026_-_201103"
    b_dir = paths["batches"] / b_name
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)

    f_amador, _ = _make_card_bgr(border_bgr=(238, 238, 238), seed=359, card_num_txt="359")
    f_marilla, _ = _make_card_bgr(border_bgr=(220, 224, 228), seed=14, card_num_txt="FP-14")
    for sk, im in (
        ("1019525", f_amador),
        ("1019526", f_amador),
        ("1019945", f_marilla),
        ("1019946", f_marilla),
        ("1019947", f_marilla),
    ):
        Image.fromarray(cv2.cvtColor(im, cv2.COLOR_BGR2RGB)).save(b_dir / "_previews" / f"{sk}_F.webp", format="WEBP")

    # Include BOTH uppercase & legacy lowercase `stack_*` columns set to `leader` / `1` (matching live 201103!)
    headers = [
        "SKU", "Scan_Order", "Set", "Subset_Parallel", "Card_Number", "Player", "Team", "Print_Run",
        "Front_File", "Back_File", "Needs_Review", "Manual_Override", "Unknown_Card",
        "Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq",
        "stack_id", "stack_role", "stack_seq", "stack_count",
    ]
    rows_init = [
        {
            "SKU": "1019525", "Scan_Order": "1", "Set": "2026 Topps Baseball", "Subset_Parallel": "All-Star Game",
            "Card_Number": "#359", "Player": "Adael Amador", "Team": "Colorado Rockies", "Print_Run": "",
            "Front_File": "_previews/1019525_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "True",
            "Unknown_Card": "False", "Stack_ID": "stk_old_1019525", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
            "stack_id": "stk_old_1019525", "stack_role": "leader", "stack_seq": "1", "stack_count": "1",
        },
        {
            "SKU": "1019526", "Scan_Order": "2", "Set": "2026 Topps Baseball", "Subset_Parallel": "All-Star Game",
            "Card_Number": "#359", "Player": "Adael Amador", "Team": "Colorado Rockies", "Print_Run": "",
            "Front_File": "_previews/1019526_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "True",
            "Unknown_Card": "False", "Stack_ID": "stk_old_1019526", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
            "stack_id": "stk_old_1019526", "stack_role": "leader", "stack_seq": "1", "stack_count": "1",
        },
        {
            "SKU": "1019945", "Scan_Order": "3", "Set": "2026 Topps Baseball", "Subset_Parallel": "First Pitch",
            "Card_Number": "#FP-14", "Player": "Madison Marilla", "Team": "MLB", "Print_Run": "",
            "Front_File": "_previews/1019945_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "",
            "Unknown_Card": "False", "Stack_ID": "stk_old_1019945", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
            "stack_id": "stk_old_1019945", "stack_role": "leader", "stack_seq": "1", "stack_count": "1",
        },
        {
            "SKU": "1019946", "Scan_Order": "4", "Set": "2026 Topps Baseball", "Subset_Parallel": "First Pitch",
            "Card_Number": "#FP-14", "Player": "Madison Marilla", "Team": "MLB", "Print_Run": "",
            "Front_File": "_previews/1019946_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "",
            "Unknown_Card": "False", "Stack_ID": "stk_old_1019946", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
            "stack_id": "stk_old_1019946", "stack_role": "leader", "stack_seq": "1", "stack_count": "1",
        },
        {
            "SKU": "1019947", "Scan_Order": "5", "Set": "2026 Topps Baseball", "Subset_Parallel": "First Pitch",
            "Card_Number": "#FP-14", "Player": "Madison Marilla", "Team": "MLB", "Print_Run": "",
            "Front_File": "_previews/1019947_F.webp", "Back_File": "", "Needs_Review": "False", "Manual_Override": "",
            "Unknown_Card": "False", "Stack_ID": "stk_old_1019947", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1",
            "stack_id": "stk_old_1019947", "stack_role": "leader", "stack_seq": "1", "stack_count": "1",
        },
    ]
    with (b_dir / "Batch_Inventory_Manifest.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers, lineterminator="\n")
        w.writeheader()
        w.writerows(rows_init)
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps(
            {
                r["SKU"]: {
                    "sku": r["SKU"],
                    "batch_name": b_name,
                    "preview_f_path": r["Front_File"],
                    "stack_id": r["Stack_ID"],
                    "stack_role": "leader",
                    "stack_count": 1,
                    "stack_seq": 1,
                }
                for r in rows_init
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    with _EphemeralServer() as srv:
        t0 = time.perf_counter()
        st_rs, res_rs = srv.post_json("/api/batches/stacks/restack", {"batch_name": "Toploaders - 12022026 - 201103"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert st_rs == 200
        assert res_rs["ok"] is True
        assert res_rs["batch_name"] == b_name
        assert res_rs["total_cards"] == 5
        assert res_rs["stack_groups"] == 2
        assert res_rs["grouped_duplicates"] == 3
        assert elapsed_ms < 2000.0

        st_b, batches_res = srv.get_json(f"/api/batches?batch={b_name}")
        assert st_b == 200 and isinstance(batches_res, list) and len(batches_res) == 1
        cards_by_sku = {str(c["SKU"]): c for c in batches_res[0]["cards"]}
        assert cards_by_sku["1019525"]["stack_count"] == 2 and isinstance(cards_by_sku["1019525"]["stack_count"], int)
        assert cards_by_sku["1019525"]["Stack_Count"] == "2" and cards_by_sku["1019525"]["Stack_Role"] == "leader"
        assert cards_by_sku["1019526"]["stack_count"] == 2 and cards_by_sku["1019526"]["Stack_Role"] == "member"
        assert cards_by_sku["1019525"]["Stack_ID"] == cards_by_sku["1019526"]["Stack_ID"]
        assert cards_by_sku["1019945"]["stack_count"] == 3 and cards_by_sku["1019945"]["Stack_Role"] == "leader"
        assert cards_by_sku["1019946"]["stack_count"] == 3 and cards_by_sku["1019946"]["Stack_Role"] == "member"
        assert cards_by_sku["1019947"]["stack_count"] == 3 and cards_by_sku["1019947"]["Stack_Role"] == "member"

    # Verify App.jsx compiles cleanly through `_build_tabulas_react_html_v2` with version >= `0.29.0-beta.4` & Re-Stack UI wired
    from Core.app_version import DEFAULT_FALLBACK_VERSION, parse_version_tuple

    cur_ver = DEFAULT_FALLBACK_VERSION
    assert parse_version_tuple(cur_ver) >= parse_version_tuple("0.29.0-beta.4")
    app_jsx_p = Path(__file__).resolve().parent.parent / "App.jsx"
    html = hub._build_tabulas_react_html_v2(app_jsx_p)
    assert cur_ver in html
    assert "/batches/stacks/restack" in html
    assert "📚 Re-Stack" in html
    m_src = re.search(r"<script[^>]*id=[\"']tabulas-jsx-source[\"'][^>]*>(.*?)</script>", html, re.S)
    src = m_src.group(1) if m_src else html
    bad_es = [ln for ln in src.splitlines() if re.match(r"^\s*(?:import|export)\s+", ln)]
    assert not bad_es, f"Surviving top-level ES import/export: {bad_es[:3]}"
