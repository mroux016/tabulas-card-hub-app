from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import cli
import Core.config as core_config
import Core.database as core_database
import Core.maintenance_scheduler as ms
import Core.review_api_helpers as rah
import Core.scraper_engine as scraper_engine
import Core.valuation_engine as valuation_engine
import launch_tabulas_hub as hub


@pytest.fixture(autouse=True)
def _isolate_vault_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    ms.clear_background_task_registry()
    yield
    ms.clear_background_task_registry()


def test_strip_redundant_set_prefix_matrix_and_scrape_time():
    fn = core_config.strip_redundant_set_prefix

    assert fn("2025 Topps Stadium Club Baseball", "2025 Stadium Club In Case of Emergency") == "In Case of Emergency"
    assert (
        fn("2025 Topps Stadium Club Baseball", "2025 Topps Stadium Club In Case of Emergency - Red Foil")
        == "In Case of Emergency - Red Foil"
    )
    assert fn("2025 Topps Stadium Club Baseball", "Topps Stadium Club In Case of Emergency") == "In Case of Emergency"
    assert (
        fn("2025 Topps Stadium Club Baseball", "2025 Stadium Club In Case of Emergency - Red Foil")
        == "In Case of Emergency - Red Foil"
    )
    # Retro/throwback insert years MUST be preserved
    assert fn("2025-26 Topps Basketball", "2025 26 Topps 1980 81 Topps Basketball") == "1980 81 Topps Basketball"
    assert fn("2026 Topps Baseball", "2026 Topps 1952 Base Card Variations") == "1952 Base Card Variations"
    assert fn("2026 Topps Baseball", "1952 Base Card Variations") == "1952 Base Card Variations"
    # Base-set equality never returns empty or bare sport
    assert fn("2025 Topps Stadium Club Baseball", "2025 Topps Stadium Club Baseball") == "Base"
    assert fn("2025 Topps Stadium Club Baseball", "2025 Topps Stadium Club") == "Base"
    # Standalone parallel modifier is never stripped
    assert fn("2025 Topps Chrome Baseball", "Gold") == "Gold"
    # Valuation engine delegates identically
    assert valuation_engine.deduplicate_subset_prefix("2025 Topps Stadium Club Baseball", "2025 Stadium Club In Case of Emergency") == "In Case of Emergency"
    # Scrape-time clean_tcdb_subset_title strips redundant prefixes automatically
    assert (
        scraper_engine.clean_tcdb_subset_title(
            "2025 Topps Stadium Club Baseball - 2025 Stadium Club In Case of Emergency",
            checklist_set_name="2025 Topps Stadium Club Baseball",
        )
        == "In Case of Emergency"
    )
    # canonical_subset_key matches both cleaned and legacy set-prefixed labels
    assert core_config.canonical_subset_key("2025 Stadium Club In Case of Emergency", "2025 Topps Stadium Club Baseball") == core_config.canonical_subset_key(
        "In Case of Emergency", "2025 Topps Stadium Club Baseball"
    )


def test_cleanup_redundant_set_prefixes_dry_run_apply_and_collision_guard(tmp_path: Path):
    chk_dir = tmp_path / "Set_Checklists"
    chk_dir.mkdir(parents=True)
    master_csv = tmp_path / "Master_Checklist.csv"
    inv_csv = tmp_path / "Inventory.csv"
    batches_dir = tmp_path / "Batches"
    b1_dir = batches_dir / "Batch_01"
    b1_dir.mkdir(parents=True)
    ref_dir = tmp_path / "Reference_Library"
    ref_set_dir = ref_dir / "2025_Topps_Stadium_Club_Baseball"
    ref_set_dir.mkdir(parents=True)

    set_name = "2025 Topps Stadium Club Baseball"
    chk_csv = chk_dir / "2025_Topps_Stadium_Club_Baseball.csv"
    pd.DataFrame(
        [
            {
                "Set": set_name,
                "Card_Number": "ICE-1",
                "Player": "Shohei Ohtani",
                "Team": "Dodgers",
                "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
                "TCDB_CID": "90001",
            },
            # Collision pair: #ICE-2 already has clean "In Case of Emergency" AND a legacy duplicate
            {
                "Set": set_name,
                "Card_Number": "ICE-2",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Subset_Parallel": "In Case of Emergency",
                "TCDB_CID": "90002",
            },
            {
                "Set": set_name,
                "Card_Number": "ICE-2",
                "Player": "Aaron Judge (Alt)",
                "Team": "Yankees",
                "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
                "TCDB_CID": "90003",
            },
        ]
    ).to_csv(chk_csv, index=False)

    pd.DataFrame(
        [
            {
                "SKU": "1000101",
                "Set": set_name,
                "Card Number": "ICE-1",
                "Player": "Shohei Ohtani",
                "Subset": "2025 Stadium Club In Case of Emergency",
                "Front_File": "D:/My_Collection/img_F.jpg",
                "Back_File": "D:/My_Collection/img_B.jpg",
                "Needs_Revalue": "False",
                "Needs_Revalue_Reason": "",
            }
        ]
    ).to_csv(inv_csv, index=False)

    pd.DataFrame(
        [
            {
                "SKU": "B001",
                "Set": set_name,
                "Card_Number": "ICE-1",
                "Player": "Shohei Ohtani",
                "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
            }
        ]
    ).to_csv(b1_dir / "Batch_Inventory_Manifest.csv", index=False)

    old_ref = ref_set_dir / "[2025_Topps_Stadium_Club_Baseball]_[2025_Stadium_Club_In_Case_of_Emergency]_[#ICE-1]_[Shohei_Ohtani]_[TCDB90001]_F.jpg"
    old_ref.write_bytes(b"fake_jpg_data")

    dry = core_database.cleanup_redundant_set_prefixes_in_checklists(
        dry_run=True,
        set_checklists_dir=chk_dir,
        master_checklist_path=master_csv,
        inventory_file=inv_csv,
        batches_dir=batches_dir,
        reference_templates_dir=ref_dir,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["total_checklist_rows"] == 1
    assert dry["collisions_skipped"] == 1
    assert dry["total_inventory_skus"] == 1
    assert dry["total_batch_rows"] == 1
    assert dry["total_ref_images"] == 1

    app = core_database.cleanup_redundant_set_prefixes_in_checklists(
        dry_run=False,
        set_checklists_dir=chk_dir,
        master_checklist_path=master_csv,
        inventory_file=inv_csv,
        batches_dir=batches_dir,
        reference_templates_dir=ref_dir,
    )
    assert app["ok"] is True
    assert app["applied"] is True
    assert app["fixed_skus"] == ["1000101"]
    assert app["renamed_ref_images"] == 1

    df_chk_after = pd.read_csv(chk_csv, dtype=str, keep_default_na=False)
    assert df_chk_after.loc[df_chk_after["TCDB_CID"] == "90001", "Subset_Parallel"].iloc[0] == "In Case of Emergency"
    # Colliding row 90003 was preserved untouched
    assert df_chk_after.loc[df_chk_after["TCDB_CID"] == "90003", "Subset_Parallel"].iloc[0] == "2025 Stadium Club In Case of Emergency"
    assert master_csv.is_file()

    df_inv_after = pd.read_csv(inv_csv, dtype=str, keep_default_na=False)
    assert df_inv_after.iloc[0]["Subset"] == "In Case of Emergency"
    assert df_inv_after.iloc[0]["Needs_Revalue"] == "True"
    assert df_inv_after.iloc[0]["Needs_Revalue_Reason"] == "subset_prefix_cleaned"
    assert df_inv_after.iloc[0]["Front_File"] == "D:/My_Collection/img_F.jpg"

    df_bat_after = pd.read_csv(b1_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert df_bat_after.iloc[0]["Subset_Parallel"] == "In Case of Emergency"

    expected_new_ref = ref_set_dir / "[2025_Topps_Stadium_Club_Baseball]_[In_Case_of_Emergency]_[#ICE-1]_[Shohei_Ohtani]_[TCDB90001]_F.jpg"
    assert expected_new_ref.is_file()
    assert not old_ref.exists()


def test_idle_detector_ignores_polling_dispatches_zero_ai_and_yields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sched_path = tmp_path / "maintenance_schedule.json"
    ms.update_idle_maintenance_config({"enabled": True, "idle_threshold_minutes": 10}, schedule_path=sched_path)

    t0 = 1_700_000_000.0
    from Core import idle_governor as ig
    ig.reset_idle_governor_for_tests(app_started_at=t0 - 1000.0, last_user_activity_at=t0)
    ms.set_last_user_activity_ts(t0, route="/api/inventory")
    # Polling routes MUST NOT reset last_user_activity_ts
    for poll_rt in ("/api/lanes", "/api/jobs/live", "/api/health", "/api/logs", "/api/maintenance/idle-status"):
        assert ms.record_user_activity(poll_rt, source="http", now_epoch=t0 + 500.0) is False
    assert ms.get_last_user_activity_ts() == t0

    # Non-polling interactive route DOES reset last_user_activity_ts
    assert ms.record_user_activity("/api/inventory", source="http", now_epoch=t0 + 100.0) is True
    assert ms.get_last_user_activity_ts() == t0 + 100.0

    # Not idle before threshold
    res_early = ms.tick_idle_maintenance(
        schedule_path=sched_path,
        now_epoch=t0 + 300.0,
        busy_checker=lambda: (False, ""),
    )
    assert res_early["ran"] is False

    # Busy foreground worker blocks idle dispatch
    res_busy = ms.tick_idle_maintenance(
        schedule_path=sched_path,
        now_epoch=t0 + 2000.0,
        busy_checker=lambda: (True, "slot_1: batch_scan"),
    )
    assert res_busy["ran"] is False
    assert "worker_busy" in res_busy["reason"]

    # When idle and free, dispatches zero-cost task with [IDLE] Monitor entry
    dispatched: list[str] = []

    def _fake_runner(tid: str):
        dispatched.append(tid)
        return True, f"Ran {tid} offline"

    res_run = ms.tick_idle_maintenance(
        schedule_path=sched_path,
        now_epoch=t0 + 2000.0,
        now_dt=datetime.fromtimestamp(t0 + 2000.0),
        busy_checker=lambda: (False, ""),
        task_runner=_fake_runner,
    )
    assert res_run["ran"] is True
    assert len(dispatched) == 1
    bg_tasks = ms.get_active_background_tasks(include_recent_seconds=60.0)
    assert any("[IDLE]" in str(t.get("title") or "") for t in bg_tasks)

    # Verify run_idle_valuation_refresh forces allow_neon_escalation=False & manual_deep_ai=False
    captured_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        core_database,
        "load_inventory_df",
        lambda: pd.DataFrame([{"SKU": "1000001", "Status": "In Stock", "Needs_Revalue": "True"}]),
    )

    def _fake_exec_val(**kwargs):
        captured_calls.append(kwargs)
        return {"ok": True, "updated_skus": ["1000001"]}

    monkeypatch.setattr(cli, "execute_valuation_pricing_workflow", _fake_exec_val)
    val_res = ms.run_idle_valuation_refresh(max_cards_per_run=5)
    assert val_res["ok"] is True
    assert captured_calls and captured_calls[0]["allow_neon_escalation"] is False
    assert captured_calls[0]["manual_deep_ai"] is False

    # Verify yield on resumed user activity
    ms.set_last_user_activity_ts(t0 + 1000.0)
    yield_res = ms.run_idle_valuation_refresh(should_yield=lambda: True)
    assert yield_res.get("yielded") is True


def test_idle_tcdb_image_recon_builds_queue(tmp_path: Path):
    chk_dir = tmp_path / "Set_Checklists"
    chk_dir.mkdir(parents=True)
    ref_dir = tmp_path / "Reference_Library"
    s_dir = ref_dir / "2021_Bowman_Draft_Baseball"
    s_dir.mkdir(parents=True)
    out_q = tmp_path / "tcdb_recon_queue.json"

    pd.DataFrame(
        [
            {"Set": "2021 Bowman Draft Baseball", "Card_Number": "BDC-1", "Subset_Parallel": "Base", "TCDB_CID": "101"},
            {"Set": "2021 Bowman Draft Baseball", "Card_Number": "BDC-2", "Subset_Parallel": "Base", "TCDB_CID": "102"},
            {"Set": "2021 Bowman Draft Baseball", "Card_Number": "BDC-3", "Subset_Parallel": "Base", "TCDB_CID": "103"},
        ]
    ).to_csv(chk_dir / "2021_Bowman_Draft_Baseball.csv", index=False)

    # Card 101: small low-res front (<35KB), missing back
    (s_dir / "[2021_Bowman_Draft_Baseball]_[Base]_[#BDC-1]_[Player_A]_[TCDB101]_F.jpg").write_bytes(b"x" * 1024)
    # Card 102: high-res front & back (>35KB)
    (s_dir / "[2021_Bowman_Draft_Baseball]_[Base]_[#BDC-2]_[Player_B]_[TCDB102]_F.jpg").write_bytes(b"x" * 40960)
    (s_dir / "[2021_Bowman_Draft_Baseball]_[Base]_[#BDC-2]_[Player_B]_[TCDB102]_B.jpg").write_bytes(b"x" * 40960)
    # Card 103: missing front completely

    res = ms.run_idle_tcdb_image_recon(
        set_checklists_dir=chk_dir,
        reference_templates_dir=ref_dir,
        output_path=out_q,
    )
    assert out_q.is_file()
    saved = json.loads(out_q.read_text(encoding="utf-8"))
    assert saved["totals"]["missing_fronts"] == 1
    assert saved["totals"]["missing_backs"] == 1
    assert saved["totals"]["upgrade_candidates"] == 1
    assert res["sets_needing_action"] == 1


def test_post_download_cache_bump_card_number_fallback_and_scoped_visual_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gen_file = tmp_path / "reference_cache_generation.json"
    monkeypatch.setattr(rah, "get_reference_cache_generation_path", lambda: gen_file)
    monkeypatch.setattr(rah, "get_set_checklist_cid_index", lambda s, **kw: rah._empty_set_checklist_cid_index(s))

    ref_dir = tmp_path / "Reference_Library"
    s_dir = ref_dir / "2021_Bowman_Draft_Baseball"
    s_dir.mkdir(parents=True)

    # Initial lookup: empty folder -> found=False
    r0 = rah.resolve_parallel_preview("2021 Bowman Draft Baseball", "BDC-77", "Chrome", reference_templates_dir=ref_dir)
    assert r0["found"] is False

    # Simulate downloader writing a new image + bumping reference cache generation
    new_img = s_dir / "[2021_Bowman_Draft_Baseball]_[Chrome]_[#BDC-77]_[Marcelo_Mayer]_[TCDB777]_F.jpg"
    new_img.write_bytes(b"img_bytes_123")
    scraper_engine.notify_post_download_cache_and_visual_sync(
        ["2021 Bowman Draft Baseball"],
        reason="tcdb_download_all_images",
        dispatch_visual_sync=False,
    )
    assert gen_file.is_file()

    # Subsequent lookup immediately sees the newly downloaded image without manual cache clear
    r1 = rah.resolve_parallel_preview("2021 Bowman Draft Baseball", "BDC-77", "Chrome", reference_templates_dir=ref_dir)
    assert r1["found"] is True
    assert "TCDB777" in r1["front_url"]

    # Card-Number fallback mismatch hint when user edits card as "Base" while disk has #BDC-77 under "Chrome"
    r_fb = rah.resolve_parallel_preview("2021 Bowman Draft Baseball", "BDC-77", "Base", reference_templates_dir=ref_dir)
    assert r_fb["exact_card_match"] is False
    assert r_fb["suggested_subset"] == "Chrome"
    assert "Chrome" in r_fb["mismatch_hint"]
    assert "TCDB777" in r_fb["card_number_fallback_front_url"]

    # Verify run_incremental_visual_db_sync scopes both neural index and prototypes to set_names
    neural_calls: list[dict[str, Any]] = []
    proto_calls: list[dict[str, Any]] = []
    import Core.neural_vision as nv
    import Core.prototype_composites as pc

    monkeypatch.setattr(nv, "build_or_update_neural_embedding_index", lambda **kw: neural_calls.append(kw) or {"newly_embedded": 2, "skipped_cached": 5})
    monkeypatch.setattr(pc, "rebuild_prototype_composites", lambda **kw: proto_calls.append(kw) or {"updated_sets": 1})

    monkeypatch.setattr(cli, "REFERENCE_TEMPLATES_DIR", ref_dir)
    vs_res = cli.run_incremental_visual_db_sync(set_names=["2021 Bowman Draft Baseball"], reason="post_download")
    assert vs_res["ok"] is True
    assert neural_calls and neural_calls[0]["force_rebuild"] is False
    assert neural_calls[0]["set_names"] == ["2021 Bowman Draft Baseball"]
    assert proto_calls and proto_calls[0]["incremental"] is True
    assert proto_calls[0]["set_names"] == ["2021 Bowman Draft Baseball"]


def test_unified_verbose_monitor_logging_surfaced_in_lanes():
    with ms.begin_monitored_operation(
        "test_op_1",
        "valuation_revalue",
        "💰 Revalue (1 SKU(s))",
        icon="💰",
        trigger="manual",
        detail="Starting verbose revalue test",
    ) as op:
        op.log("SKU 1000001 | 2025 Topps #1 Judge [Base] | sites=['130point','ebay'] | query='2025 Topps Judge #1' | sold=12 active=4 | FMV=$14.50 (180ms)")
        op.finish(status="COMPLETED", detail="Revalued 1 card(s) in 180ms.")

    snap = hub._get_live_lanes_and_logs()
    inline = snap.get("inline_tasks") or []
    bg_active = snap.get("background_tasks") or []
    recent_bg = snap.get("recent_background_tasks") or []
    assert not any(t.get("job_type") == "valuation_revalue" for t in inline), "Completed task must not stay in active inline_tasks"
    assert not any(t.get("job_type") == "valuation_revalue" for t in bg_active), "Completed task must not stay in active background_tasks"
    matched = [t for t in recent_bg if t.get("job_type") == "valuation_revalue"]
    assert matched, "Completed monitored operation should be surfaced in recent_background_tasks"
    logs = matched[0].get("logs") or []
    assert any("FMV=$14.50" in ln for ln in logs)
