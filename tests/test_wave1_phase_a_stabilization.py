from __future__ import annotations

import csv
import json
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from PIL import Image
import pytest

import Core.config as core_config
import Core.memory_manager as memory_manager
import Core.review_api_helpers as rah
import Core.scope_filters as sf
import Core.undo_memory_routes as umr
import Core.vision_grader as vg
import launch_tabulas_hub as hub


@pytest.fixture(autouse=True)
def _isolated_vault_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault_dir = tmp_path / "vault_isolated"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    yield
    rah.clear_review_api_caches()
    sf.clear_scope_filter_caches()


def _make_blank_rgb_img(color: tuple[int, int, int] = (235, 235, 235)) -> Image.Image:
    arr = np.full((280, 200, 3), color, dtype=np.uint8)
    return Image.fromarray(arr, mode="RGB")


def _write_batch_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})


# ==============================================================================
# 1. STRICT SCOPE BYPASS & IMAGE VARIATION(S) CLASSIFICATION
# ==============================================================================
def test_image_variation_word_boundary_and_sp_branded_set_safety() -> None:
    assert "Image Variation(s)" in sf.VALID_CARD_TYPES

    # SP-branded sets & substring-trap words must NEVER be tagged Image Variation(s)
    assert sf.classify_checklist_row_card_types("Base", "", "") == {"Base"}
    assert sf.classify_checklist_row_card_types("Prospects", "", "") == {"Insert"}
    assert sf.classify_checklist_row_card_types("Sparkle Foil", "", "") == {"Parallel"}
    assert sf.classify_checklist_row_card_types("Spring Training", "", "") == {"Parallel"}

    # Even in SP-branded sets ("2024 SP Authentic", "2023 SPx", "2024 SP Game Used"),
    # Base cards have Subset="Base" and must stay strictly {"Base"}
    df_sp_sets = pd.DataFrame(
        [
            {"Set": "2024 SP Authentic", "Subset": "Base", "Card Number": "1", "Player": "Connor Bedard", "Attributes": "", "Print Run": ""},
            {"Set": "2023 SPx", "Subset": "Base", "Card Number": "10", "Player": "Sidney Crosby", "Attributes": "", "Print Run": ""},
            {"Set": "2024 SP Game Used", "Subset": "Base", "Card Number": "25", "Player": "Auston Matthews", "Attributes": "", "Print Run": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Attributes": "", "Print Run": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Image Variation", "Card Number": "1", "Player": "Aaron Judge", "Attributes": "", "Print Run": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Golden Mirror", "Card Number": "1", "Player": "Aaron Judge", "Attributes": "", "Print Run": ""},
            {"Set": "2026 Topps Baseball", "Subset": "SP", "Card Number": "1", "Player": "Aaron Judge", "Attributes": "SP", "Print Run": ""},
            {"Set": "2026 Topps Baseball", "Subset": "Rainbow Foil", "Card Number": "1", "Player": "Aaron Judge", "Attributes": "", "Print Run": ""},
        ]
    )
    filtered_base, _ = sf.compile_scoped_checklist(
        df_sp_sets,
        scope_filters=[{"set": "2024 SP Authentic", "mode": "filtered", "include_card_types": ["Base"]}],
    )
    assert len(filtered_base) == 1
    assert filtered_base.iloc[0]["Subset"] == "Base"

    # Pure Image Variations get "Image Variation(s)" and NOT "Base" or "Parallel"
    for sub_nm, attr_nm in (
        ("Image Variation", ""),
        ("Photo Variation", ""),
        ("Golden Mirror", ""),
        ("Short Print", ""),
        ("SP", ""),
        ("SSP", ""),
        ("Base", "VAR"),
    ):
        types = sf.classify_checklist_row_card_types(sub_nm, attr_nm, "")
        assert "Image Variation(s)" in types, f"Expected Image Variation(s) for ({sub_nm!r}, {attr_nm!r}), got {types}"
        assert "Base" not in types
        assert "Parallel" not in types

    # Image Variation WITH color/serial parallel qualifier gets both
    combo_types = sf.classify_checklist_row_card_types("Image Variation Gold", "", "50")
    assert "Image Variation(s)" in combo_types
    assert "Parallel" in combo_types
    assert "Numbered" in combo_types

    # Filtering by include_card_types=["Image Variation(s)"] excludes Base and Parallels
    filtered_iv, _ = sf.compile_scoped_checklist(
        df_sp_sets,
        scope_filters=[{"set": "2026 Topps Baseball", "mode": "filtered", "include_card_types": ["Image Variation(s)"]}],
    )
    assert set(filtered_iv["Subset"].tolist()) == {"Image Variation", "Golden Mirror", "SP"}


def test_scope_parallel_policy_three_modes() -> None:
    # 1. Strictly Base-only -> skip front visual match & bypass parallel inference
    p_base = sf.classify_scope_parallel_policy(
        [{"set": "2026 Topps Baseball", "mode": "filtered", "include_card_types": ["Base"], "include_subsets": ["Base"]}],
        set_name="2026 Topps Baseball",
    )
    assert p_base["strict_base_only"] is True
    assert p_base["bypass_parallel_inference"] is True
    assert p_base["skip_front_visual_match"] is True

    # 2. Base + Insert without Parallels -> bypass parallel inference, do NOT skip front visual match
    p_ins = sf.classify_scope_parallel_policy(
        [{"set": "2026 Topps Baseball", "mode": "filtered", "include_card_types": ["Base", "Insert"]}],
        set_name="2026 Topps Baseball",
    )
    assert p_ins["strict_base_only"] is False
    assert p_ins["bypass_parallel_inference"] is True
    assert p_ins["skip_front_visual_match"] is False

    # 3. Base + Image Variation(s) without Parallels -> block Parallels, do NOT bypass parallel/front comparison
    p_iv = sf.classify_scope_parallel_policy(
        [{"set": "2026 Topps Baseball", "mode": "filtered", "include_card_types": ["Base", "Image Variation(s)"]}],
        set_name="2026 Topps Baseball",
    )
    assert p_iv["strict_base_only"] is False
    assert p_iv["parallels_allowed"] is False
    assert p_iv["image_variations_allowed"] is True
    assert p_iv["bypass_parallel_inference"] is False


def test_base_only_scope_bypasses_parallel_inference_completely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_name = "2026 Topps Baseball"
    front_img = _make_blank_rgb_img((220, 220, 220))
    back_img = _make_blank_rgb_img((200, 200, 200))

    # Build a synthetic Base + Parallel checklist & on-disk parallel reference
    root_df = pd.DataFrame(
        [
            {
                "Set": set_name,
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": "1",
                "norm_player": "aaronjudge",
                "norm_team": "newyorkyankees",
            }
        ]
    )
    parallels_map = {(set_name, "1", "aaronjudge"): ["Base", "Rainbow Foil", "Gold /50"]}

    ref_dir = tmp_path / "Reference_Library" / "2026_Topps_Baseball"
    ref_dir.mkdir(parents=True, exist_ok=True)
    par_ref = ref_dir / "2026_Topps_Baseball_[Rainbow_Foil]_#1_Aaron_Judge_F.jpg"
    front_img.save(par_ref)

    spy_calls: list[dict[str, Any]] = []

    def _spy_detect_parallel_variant(*args: Any, **kwargs: Any) -> dict[str, Any]:
        spy_calls.append({"args": args, "kwargs": kwargs})
        return {
            "subset": "Rainbow Foil",
            "score": 0.99,
            "is_ambiguous": False,
            "top3_str": "Rainbow Foil(0.990)",
            "front_rel": "",
            "back_rel": "",
            "note": "SPY",
        }

    monkeypatch.setattr(vg, "detect_parallel_variant", _spy_detect_parallel_variant)
    monkeypatch.setattr(
        vg,
        "match_card_identity",
        lambda *a, **kw: (
            root_df.iloc[0],
            260,
            "T1_OCR_Lock",
        ),
    )
    monkeypatch.setattr(
        vg,
        "collect_reference_variants_for_card",
        lambda *a, **kw: [{"subset": "Rainbow Foil", "front_path": str(par_ref), "back_path": "", "cid": ""}],
    )

    ocr_bundle = {
        "full_lines": ["TOPPS", "AARON JUDGE", "NEW YORK YANKEES", "#1"],
        "ricoh_0deg": [],
        "header_norm": ["AARON JUDGE"],
        "header_inv": [],
        "corner_zoom": ["1"],
        "back_rotation_angle": 0,
    }
    res = vg.identify_and_verify_card_pipeline(
        front_img=front_img,
        back_oriented=back_img,
        front_box=(10, 10, 190, 270),
        back_box=(10, 10, 190, 270),
        ocr_bundle=ocr_bundle,
        active_root_df=root_df,
        full_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        scope_filters=[{"set": set_name, "mode": "filtered", "include_card_types": ["Base"], "include_subsets": ["Base"]}],
        allow_cardsight=False,
    )

    assert len(spy_calls) == 0, "Base-only scope must bypass detect_parallel_variant completely!"
    assert res["Subset"] == "Base"
    assert float((res.get("phase_timings") or {}).get("parallel_s", 0.0)) < 0.1
    assert "ScopeBaseOnlyBypass" in str(res.get("OCR_Signals") or "")


def test_insert_only_without_parallels_preserves_insert_and_bypasses_parallel_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_name = "2026 Topps Baseball"
    front_img = _make_blank_rgb_img((215, 225, 235))
    back_img = _make_blank_rgb_img((195, 195, 195))

    root_df = pd.DataFrame(
        [
            {
                "Set": set_name,
                "Subset": "Stars of the MLB",
                "Card Number": "SMLB-14",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
                "norm_cnum": "SMLB14",
                "norm_player": "shoheiohtani",
                "norm_team": "losangelesdodgers",
            }
        ]
    )
    parallels_map = {(set_name, "SMLB14", "shoheiohtani"): ["Stars of the MLB", "Stars of the MLB Crackle Foil"]}

    spy_calls: list[Any] = []
    monkeypatch.setattr(vg, "detect_parallel_variant", lambda *a, **kw: spy_calls.append(1) or {"subset": "Stars of the MLB Crackle Foil", "score": 0.99, "is_ambiguous": False, "top3_str": "", "front_rel": "", "back_rel": "", "note": "SPY"})
    monkeypatch.setattr(vg, "match_card_identity", lambda *a, **kw: (root_df.iloc[0], 260, "T1_OCR_Lock"))
    monkeypatch.setattr(vg, "match_front_to_templates", lambda **kw: ("Stars of the MLB", 0.91, "Stars of the MLB(0.91)", False, 0.91, 0.0, "Exact", "", ""))

    ocr_bundle = {
        "full_lines": ["STARS OF THE MLB", "SHOHEI OHTANI", "SMLB-14"],
        "ricoh_0deg": [],
        "header_norm": ["SHOHEI OHTANI"],
        "header_inv": [],
        "corner_zoom": ["SMLB-14"],
        "back_rotation_angle": 0,
    }
    res = vg.identify_and_verify_card_pipeline(
        front_img=front_img,
        back_oriented=back_img,
        front_box=(10, 10, 190, 270),
        back_box=(10, 10, 190, 270),
        ocr_bundle=ocr_bundle,
        active_root_df=root_df,
        full_root_df=root_df,
        parallels_map=parallels_map,
        ordinary_roots={"Base", "Stars of the MLB"},
        template_catalog={},
        reviewed_by_card={},
        reviewed_parallels={},
        scope_filters=[{"set": set_name, "mode": "filtered", "include_card_types": ["Base", "Insert"]}],
        allow_cardsight=False,
    )

    assert len(spy_calls) == 0, "Insert-without-Parallels scope must bypass detect_parallel_variant!"
    assert res["Subset"] == "Stars of the MLB"
    assert "ScopeNoParallelBypass" in str(res.get("OCR_Signals") or "")


# ==============================================================================
# 2. LAZY SUBSET_OPTIONS CONTRACT (/api/batches/parallel-options)
# ==============================================================================
def test_fast_parallel_options_returns_enriched_subset_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_config, "CHECKLIST_PATH", tmp_path / "Master_Checklist.csv")
    monkeypatch.setattr(core_config, "SET_CHECKLISTS_DIR", tmp_path / "Set_Checklists")
    set_name = "2099 Synthetic Test Set"
    set_df = pd.DataFrame(
        [
            {"Set": set_name, "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
            {"Set": set_name, "Subset": "Rainbow Foil", "Card Number": "1", "Player": "Aaron Judge", "Print Run": "", "Attributes": ""},
            {"Set": set_name, "Subset": "Gold /50", "Card Number": "1", "Player": "Aaron Judge", "Print Run": "50", "Attributes": "SN"},
        ]
    )
    res1 = rah.fast_parallel_options(set_df, set_name, card_number="1", subset_hint="Gold /50", mtime_ns=12345)
    assert res1["ok"] is True
    assert res1["quick_base_target"] == "Base"
    assert res1["quick_base_label"] == "Base"
    opts = res1.get("subset_options") or []
    assert [o["subset_name"] for o in opts] == ["Base", "Rainbow Foil", "Gold /50"]
    assert opts[0]["subset_tier"] == 0
    assert opts[2]["attributes"]["sn"] is True

    # Cache hit returns identical enriched options
    res2 = rah.fast_parallel_options(set_df, set_name, card_number="1", subset_hint="Gold /50", mtime_ns=12345)
    assert res2["subset_options"] == opts


# ==============================================================================
# 3. ATOMIC SINGLE-WRITE BULK UPDATE ENDPOINT
# ==============================================================================
def test_bulk_update_batch_cards_atomic_single_write_and_stack_expansion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b_dir = tmp_path / "Batches" / "Batch_Bulk_01"
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    cols = [
        "SKU", "Set", "Subset_Parallel", "Card_Number", "Player", "Team",
        "Print_Run", "Attributes", "Needs_Review", "Review_Reason", "OCR_Signals",
        "Manual_Override", "Stack_ID", "Front_File", "Back_File", "Corners_File",
    ]
    rows = []
    for i in range(30):
        sku = f"2000{i:03d}"
        sid = "STK_ALPHA" if i in (0, 1, 2) else f"STK_{i}"
        rows.append(
            {
                "SKU": sku,
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Rainbow Foil" if i < 26 else "Gold /50",
                "Card_Number": f"#{i + 1}",
                "Player": f"Player {i + 1}",
                "Team": "New York Yankees",
                "Print_Run": "" if i < 26 else "50",
                "Attributes": "RC",
                "Needs_Review": "True",
                "Review_Reason": "parallel_ambiguous",
                "OCR_Signals": "T1_OCR_Lock",
                "Manual_Override": "",
                "Stack_ID": sid,
                "Front_File": f"old_{sku}_F.jpg",
                "Back_File": f"old_{sku}_B.jpg",
                "Corners_File": f"old_{sku}_C.jpg",
            }
        )
    _write_batch_csv(man_p, cols, rows)

    csv_writes = 0
    orig_write_manifest = rah.write_manifest_csv_rows

    def _spy_write_manifest(p: Path, fnames: list[str], r_list: list[dict[str, Any]]) -> None:
        nonlocal csv_writes
        csv_writes += 1
        orig_write_manifest(p, fnames, r_list)

    monkeypatch.setattr(rah, "write_manifest_csv_rows", _spy_write_manifest)

    # Select 25 SKUs (including 2000000 which shares STK_ALPHA with 2000001 and 2000002),
    # with 2000001/2000002 NOT explicitly in `skus` -> expanded via apply_to_stack=True.
    selected = ["2000000"] + [f"2000{i:03d}" for i in range(3, 27)]
    res = rah.bulk_update_batch_cards(
        b_dir,
        "Batch_Bulk_01",
        selected,
        fields={
            "Subset_Parallel": "Base",
            "clearPrintRun": True,
            "Needs_Review": "False",
        },
        apply_to_stack=True,
    )

    assert res["ok"] is True and res["success"] is True
    assert csv_writes == 1, f"Expected exactly 1 atomic CSV write, got {csv_writes}"
    assert res["stackExpandedCount"] == 2
    assert res["updatedCount"] == 27

    _, saved_rows = rah.read_manifest_csv_rows(man_p)
    by_sku = {r["SKU"]: r for r in saved_rows}
    for sk in ("2000000", "2000001", "2000002", "2000026"):
        assert by_sku[sk]["Subset_Parallel"] == "Base"
        assert by_sku[sk]["Print_Run"] == ""
        assert by_sku[sk]["Needs_Review"] == "False"
        assert by_sku[sk]["Manual_Override"] == "True"
    # Untouched SKU remains Gold /50
    assert by_sku["2000029"]["Subset_Parallel"] == "Gold /50"
    assert by_sku["2000029"]["Print_Run"] == "50"


# ==============================================================================
# 4. MEMORY STATS (THREADS + TRACEMALLOC), REAL PRIVATE_MB PURGE, STOP & QUIT
# ==============================================================================
def test_memory_stats_threads_tracemalloc_and_real_private_mb_purge(tmp_path: Path) -> None:
    # Start tracemalloc via route handler, verify stats, then stop cleanly
    st_start, body_start = umr.handle_undo_memory_http_request(
        "GET", "/api/dev/memory-stats", {"tracemalloc": ["start"]}, {}, {}
    )
    assert st_start == 200
    assert body_start["threads"]["count"] >= 1
    assert isinstance(body_start["threads"]["names"], list)
    assert body_start["tracemalloc"]["enabled"] is True
    assert isinstance(body_start["tracemalloc"]["top_allocators"], list)

    st_stop, body_stop = umr.handle_undo_memory_http_request(
        "GET", "/api/dev/memory-stats", {"tracemalloc": ["stop"]}, {}, {}
    )
    assert st_stop == 200
    assert body_stop["tracemalloc"]["enabled"] is False

    # Purge memory reports real private_mb fields and clears new caches
    sf._SET_CANON_CACHE["dummy"] = "DUMMY"
    rah._GUIDED_SUBSET_OPTS_CACHE[("dummy",)] = {"subset_options": []}
    purge_res = memory_manager.purge_memory(mode="full_cold", server_context={"server_pid": memory_manager.os.getpid()})
    assert purge_res["ok"] is True
    for k in (
        "before_private_mb",
        "after_private_mb",
        "freed_private_mb",
        "backend_before_private_mb",
        "backend_after_private_mb",
        "before_rss_mb",
        "after_rss_mb",
    ):
        assert k in purge_res
    assert purge_res["before_ram_mb"] == purge_res["before_private_mb"]
    assert len(sf._SET_CANON_CACHE) == 0
    assert len(rah._GUIDED_SUBSET_OPTS_CACHE) == 0


def test_shutdown_arms_watchdog_and_sets_shutdown_event(monkeypatch: pytest.MonkeyPatch) -> None:
    ev = threading.Event()
    armed_timers: list[tuple[float, str]] = []

    class _FakeTimer:
        def __init__(self, interval: float, fn: Any, *args: Any, **kwargs: Any) -> None:
            self.interval = interval
            self.fn = fn
            self.daemon = False
            self.name = ""

        def start(self) -> None:
            armed_timers.append((self.interval, self.name))

    monkeypatch.setattr(umr.threading, "Timer", _FakeTimer)
    st, body = umr.handle_undo_memory_http_request(
        "POST",
        "/api/system/shutdown",
        {},
        {},
        {"shutdown_event": ev},
    )
    assert st == 200
    assert body["shutting_down"] is True
    assert ev.is_set() is True
    assert any(name == "tabulas-shutdown-watchdog" and iv == 3.5 for iv, name in armed_timers)
    assert any(name == "tabulas-shutdown-graceful" and iv == 0.15 for iv, name in armed_timers)


def test_resolve_job_lane_supports_job_id_for_stop() -> None:
    from Core.health_checks import resolve_job_lane

    assert resolve_job_lane({"job_id": "slot_4:12345"}) == "slot_4"
    assert resolve_job_lane({"lane": "slot_7", "job_id": "slot_4:12345"}) == "slot_7"
    assert resolve_job_lane({}) == "slot_1"
