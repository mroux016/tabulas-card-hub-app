from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "hub"
    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    settings_dir = data_dir / "Settings"
    logs_dir = base_dir / "Logs"
    cache_sys = base_dir / "Cache" / "System"
    set_lib = tmp_path / "Set_Library"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    archive_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "vault"

    for d in (inv_dir, settings_dir, logs_dir, cache_sys, batches_dir, archive_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("APP_MODE", "prod")
    monkeypatch.setenv("TABULAS_DEV_SANDBOX", "0")

    import Core.compute_backend as cb
    import Core.config as cfg
    import Core.valuation_engine as ve
    import Core.valuation_store as vs
    import cli
    import launch_tabulas_hub as hub

    inv_file = inv_dir / "Inventory.csv"
    db_path = cache_sys / "valuation_cache.sqlite3"
    compute_cfg_file = settings_dir / "compute_settings.json"

    monkeypatch.setattr(cfg, "BASE_DIR", base_dir)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "COMPUTE_SETTINGS_FILE", compute_cfg_file)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", base_dir / "Sandbox_Data")
    monkeypatch.setattr(cfg, "APP_MODE_FILE", cache_sys / "app_mode.json")
    monkeypatch.setattr(cfg, "SANDBOX_ACTIVE_AT_IMPORT", False)

    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", compute_cfg_file)
    monkeypatch.setattr(cb, "GPU_WORKER_CLAIMS_FILE", cache_sys / "gpu_worker_claims.json")

    monkeypatch.setattr(cli, "BASE_DIR", base_dir)
    monkeypatch.setattr(cli, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cli, "DAILY_LOGS_ROOT", logs_dir)

    monkeypatch.setattr(hub, "HUB_DIR", base_dir)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(hub, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    monkeypatch.setattr(ve, "_DEFAULT_VALUATION_DB_PATH", db_path, raising=False)

    vs.reset_valuation_db_init_cache()

    return {
        "base_dir": base_dir,
        "data_dir": data_dir,
        "logs_dir": logs_dir,
        "cache_sys": cache_sys,
        "db_path": db_path,
        "compute_cfg_file": compute_cfg_file,
    }


def _mp_sqlite_worker(db_path_str: str, worker_idx: int, iterations: int) -> list[str]:
    """Subprocess worker exercising concurrent writes + reads on valuation_cache.sqlite3."""
    import Core.comc_rss_engine as comc
    import Core.valuation_engine as ve
    import Core.valuation_store as vs

    errors: list[str] = []
    db_p = Path(db_path_str)
    for i in range(iterations):
        try:
            card = {
                "SKU": f"MP-{worker_idx}-{i}",
                "Set": "2026 Topps Series 1",
                "Subset": "Base",
                "Card_Number": str(100 + i),
                "Player": f"Player {worker_idx}",
            }
            payload = {
                "stack_key": f"2026toppsseries1|base|{100 + i}|raw|na",
                "Market_Value": 2.50 + i * 0.1,
                "Cache_TTL_Tier": "30d_stable",
                "cache_ttl_days": 30,
                "v2_valuation": {"schema_version": 2, "liquidity_tier": "High"},
            }
            ve._write_stack_cache(card, payload, db_path=db_p)
            ve.record_card_valuation_audit(card["SKU"], payload, db_path=db_p)
            comc.upsert_comc_checklist_floors(
                [
                    {
                        "floor_key": comc.make_comc_floor_key("2026 Topps Series 1", "Base", str(100 + i), "RAW_NM_MT"),
                        "set_name": "2026 Topps Series 1",
                        "subset_name": "Base",
                        "card_number": str(100 + i),
                        "player": f"Player {worker_idx}",
                        "condition_bucket": "RAW_NM_MT",
                        "rss_price_usd": 1.25,
                        "shipping_deduction_usd": 0.50,
                        "net_floor_usd": 0.75,
                        "qty": 3,
                    }
                ],
                db_path=db_p,
            )
            vs.set_listing_exclusion(
                payload["stack_key"],
                {"title": f"Listing {worker_idx}-{i}", "price": 3.0, "source": "eBay"},
                bucket="active",
                excluded=(i % 2 == 0),
                db_path=db_p,
            )
            _ = ve.get_card_valuation_audit(card["SKU"], db_path=db_p)
            _ = comc.lookup_comc_card_floor(card, db_path=db_p)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
    return errors


def test_sqlite_concurrent_reads_writes_and_single_schema_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    db_path = paths["db_path"]

    import Core.comc_rss_engine as comc
    import Core.valuation_engine as ve
    import Core.valuation_store as vs

    init_calls = 0
    orig_ensure_schema = ve._ensure_schema

    def _spy_ensure_schema(conn: sqlite3.Connection) -> None:
        nonlocal init_calls
        init_calls += 1
        orig_ensure_schema(conn)

    monkeypatch.setattr(ve, "_ensure_schema", _spy_ensure_schema)

    # First write initializes the DB exactly once
    ve._write_stack_cache(
        {"SKU": "INIT-1", "Set": "2026 Topps", "Subset": "Base", "Card_Number": "1", "Player": "Judge"},
        {"stack_key": "2026topps|base|1|raw|na", "Market_Value": 5.0},
        db_path=db_path,
    )
    assert init_calls == 1

    # Multi-thread concurrent writes & reads must incur 0 lock errors and 0 extra schema inits
    thread_errors: list[str] = []

    def _thread_worker(tid: int) -> None:
        for i in range(15):
            try:
                sku = f"TH-{tid}-{i}"
                card = {"SKU": sku, "Set": "2026 Topps", "Subset": "Base", "Card_Number": str(i + 1), "Player": "Judge"}
                pl = {"stack_key": f"2026topps|base|{i + 1}|raw|na", "Market_Value": 3.0 + i}
                ve._write_stack_cache(card, pl, db_path=db_path)
                ve.record_card_valuation_audit(sku, pl, db_path=db_path)
                comc.upsert_comc_checklist_floors(
                    [
                        {
                            "floor_key": comc.make_comc_floor_key("2026 Topps", "Base", str(i + 1), "RAW_NM_MT"),
                            "set_name": "2026 Topps",
                            "subset_name": "Base",
                            "card_number": str(i + 1),
                            "player": "Judge",
                            "condition_bucket": "RAW_NM_MT",
                            "rss_price_usd": 1.00,
                            "shipping_deduction_usd": 0.50,
                            "net_floor_usd": 0.50,
                            "qty": 2,
                        }
                    ],
                    db_path=db_path,
                )
                vs.set_listing_exclusion(
                    pl["stack_key"],
                    {"title": f"Comp {tid}-{i}", "price": 2.0, "source": "eBay"},
                    bucket="sold",
                    excluded=True,
                    db_path=db_path,
                )
                _ = ve.get_card_valuation_audit(sku, db_path=db_path)
                _ = vs.get_v2_audit_summaries_by_skus([sku], db_path=db_path)
                _ = comc.lookup_comc_card_floor(card, db_path=db_path)
                _ = comc.get_comc_set_floors_summary(db_path=db_path)
            except Exception as exc:
                thread_errors.append(f"T{tid}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=_thread_worker, args=(t,)) for t in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)

    assert thread_errors == []
    assert init_calls == 1

    # Multi-process concurrency test (simulates parallel slot_2/slot_3 workers + UI server)
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=3) as pool:
        mp_results = pool.starmap(_mp_sqlite_worker, [(str(db_path), idx, 8) for idx in range(3)])
    assert [err for sub in mp_results for err in sub] == []

    # Resetting cache or deleting DB triggers re-init exactly once
    vs.reset_valuation_db_init_cache(db_path)
    ve.record_card_valuation_audit("INIT-2", {"stack_key": "k2", "Market_Value": 1.0}, db_path=db_path)
    assert init_calls == 2


def test_sqlite_write_retry_handles_transient_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.valuation_store as vs

    monkeypatch.setattr(vs.time, "sleep", lambda _s: None)
    attempts = 0

    def _flaky_write() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert vs._run_sqlite_write_with_retry(_flaky_write, max_attempts=5) == "ok"
    assert attempts == 3


def test_duplicate_job_guard_returns_409_and_writes_starting_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch)

    import cli
    import launch_tabulas_hub as hub

    spawned_cmds: list[Any] = []

    class _FakeProc:
        def __init__(self, pid_val: int) -> None:
            self.pid = pid_val

    def _fake_popen(cmd, **kwargs):
        spawned_cmds.append(cmd)
        # Return our own live PID so _is_pid_running() sees an active process
        return _FakeProc(os.getpid())

    monkeypatch.setattr(cli.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cli, "_is_pid_running", lambda pid: int(pid or 0) == os.getpid())

    class _HandlerStub:
        def __init__(self) -> None:
            self.responses: list[tuple[int, dict]] = []

        def _send_json(self, data: dict, status: int = 200, no_cache: bool = False) -> None:
            self.responses.append((status, dict(data)))

    # 1. First launch of refresh_market_valuations succeeds and immediately marks lane STARTING
    res1 = cli.start_or_queue_background_job(
        job_type="refresh_market_valuations",
        title="Value Unvalued Cards",
        payload={"unvalued_only": True},
    )
    assert res1["pid"] == os.getpid()
    assert res1["status"] == "STARTING"
    assert len(spawned_cmds) == 1

    lane_state = cli.get_active_job_state(lane=res1["lane"])
    assert lane_state["status"] == "STARTING"
    assert lane_state["target_signature"].startswith("singleton:refresh_market_valuations")
    assert lane_state["job_id"] == res1["job_id"]

    # 2. Second launch of identical mode/scope while STARTING returns already_running and does NOT spawn another worker
    res2 = cli.start_or_queue_background_job(
        job_type="refresh_market_valuations",
        title="Value Unvalued Cards Again",
        payload={"unvalued_only": True},
    )
    assert res2["already_running"] is True
    assert res2["existing_lane"] == res1["lane"]
    assert res2["existing_pid"] == os.getpid()
    assert len(spawned_cmds) == 1

    # 3. HTTP _send_duplicate_job_409 emits HTTP 409 with expected JSON shape
    stub = _HandlerStub()
    assert hub._send_duplicate_job_409(stub, res2, "refresh_market_valuations") is True
    assert len(stub.responses) == 1
    st_code, body = stub.responses[0]
    assert st_code == 409
    assert body["ok"] is False
    assert body["success"] is False
    assert body["already_running"] is True
    assert body["existing_lane"] == res1["lane"]
    assert body["existing_pid"] == os.getpid()
    assert body["job_type"] == "refresh_market_valuations"

    # 4. Target-scoped jobs deduplicate identical targets while allowing distinct targets
    batch_a = cli.start_or_queue_background_job(
        job_type="reidentify_batch",
        title="Re-ID Batch A",
        payload={"batch_name": "Batch_Alpha"},
    )
    assert batch_a.get("already_running") is not True
    assert len(spawned_cmds) == 2

    batch_a_dup = cli.start_or_queue_background_job(
        job_type="reidentify_batch",
        title="Re-ID Batch A Again",
        payload={"batch_name": "Batch_Alpha"},
    )
    assert batch_a_dup["already_running"] is True
    assert len(spawned_cmds) == 2

    batch_b = cli.start_or_queue_background_job(
        job_type="reidentify_batch",
        title="Re-ID Batch B",
        payload={"batch_name": "Batch_Beta"},
    )
    assert batch_b.get("already_running") is not True
    assert len(spawned_cmds) == 3


def test_deterministic_dgpu_pinning_and_stealth_browser_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_isolated_env(tmp_path, monkeypatch)

    import Core.compute_backend as cb
    import Core.scraper_engine as se

    igpu_first = [
        {
            "device_id": 0,
            "name": "AMD Radeon(TM) Graphics",
            "vendor": "AMD",
            "vram_gb": 0.47,
            "dedicated_vram_bytes": int(0.47 * (1024 ** 3)),
            "is_discrete": False,
            "adapter_type": "iGPU",
        },
        {
            "device_id": 1,
            "name": "AMD Radeon RX 9070 XT",
            "vendor": "AMD",
            "vram_gb": 16.0,
            "dedicated_vram_bytes": 16 * (1024 ** 3),
            "is_discrete": True,
            "adapter_type": "dGPU",
        },
    ]
    dgpu_first = [
        {**igpu_first[1], "device_id": 0},
        {**igpu_first[0], "device_id": 1},
    ]

    # 1. Pinned by preferred_gpu_name survives DXGI #0 <-> #1 index flip
    cfg_pinned = {"compute_mode": "auto", "preferred_gpu_device_id": 0, "preferred_gpu_name": "AMD Radeon RX 9070 XT"}
    id1, ad1 = cb.resolve_target_gpu_device(settings=cfg_pinned, adapters=dgpu_first)
    assert id1 == 0 and ad1["name"] == "AMD Radeon RX 9070 XT"

    id2, ad2 = cb.resolve_target_gpu_device(settings=cfg_pinned, adapters=igpu_first)
    assert id2 == 1 and ad2["name"] == "AMD Radeon RX 9070 XT"

    # 2. Auto mode NEVER selects a 0.47 GB iGPU even if stale preferred_gpu_device_id=0 points to it
    stale_igpu_cfg = {"compute_mode": "auto", "preferred_gpu_device_id": 0, "preferred_gpu_name": ""}
    id3, ad3 = cb.resolve_target_gpu_device(settings=stale_igpu_cfg, adapters=igpu_first)
    assert id3 == 1 and ad3["is_discrete"] is True and ad3["vram_gb"] == 16.0

    # 3. Diagnostics metadata is included cleanly
    diag = cb.get_process_gpu_diagnostics(
        selected_gpu=ad3,
        dxgi_adapters=igpu_first,
        settings=cfg_pinned,
        active_provider="DmlExecutionProvider",
    )
    assert diag["python_target_gpu_type"] == "dGPU"
    assert diag["python_on_dgpu"] is True
    assert diag["has_discrete_gpu"] is True
    assert "webview2_gpu_mode" in diag

    # 4. Stealth browser defaults to --disable-gpu,--disable-gpu-compositing
    monkeypatch.delenv("TABULAS_STEALTH_BROWSER_DISABLE_GPU", raising=False)
    monkeypatch.setattr(se, "load_scraper_settings", lambda: {})
    flags = se.build_stealth_browser_chromium_args(active_proxy="socks5://127.0.0.1:40000")
    assert "--disable-gpu" in flags
    assert "--disable-gpu-compositing" in flags
    assert "--proxy-server=socks5://127.0.0.1:40000" in flags

    flags_no_disable = se.build_stealth_browser_chromium_args(active_proxy="", disable_gpu=False)
    assert "--disable-gpu" not in flags_no_disable


def test_comc_sync_toast_clarity_distinguishes_ttl_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch)
    db_path = paths["db_path"]

    import Core.comc_rss_engine as comc

    now_dt = datetime.now(timezone.utc)
    f1 = comc.add_or_update_comc_rss_feed(
        "https://www.comc.com/SearchFeed?ParentSetPath=Baseball/2026/Topps_Series_1",
        set_name="2026 Topps Series 1",
        db_path=db_path,
        now=now_dt,
    )
    f2 = comc.add_or_update_comc_rss_feed(
        "https://www.comc.com/SearchFeed?ParentSetPath=Baseball/2026/Topps_Heritage",
        set_name="2026 Topps Heritage",
        db_path=db_path,
        now=now_dt,
    )

    # Mark both feeds as fetched 5 minutes ago (within 60-min TTL cooldown)
    recent_s = now_dt.isoformat(timespec="seconds")
    import Core.valuation_store as vs
    with vs._connect_valuation_cache(db_path) as conn:
        conn.execute("UPDATE comc_rss_feeds SET last_fetched_at = ?", (recent_s,))

    sync_res = comc.sync_all_comc_rss_feeds(
        feed_ids=[f1["feed_id"], f2["feed_id"]],
        force=False,
        transport=lambda _req: {"status_code": 200, "text": "<rss><channel></channel></rss>"},
        db_path=db_path,
        now=now_dt,
    )
    assert sync_res["feeds_total"] == 2
    assert sync_res["feeds_synced"] == 0
    assert sync_res["feeds_skipped"] == 2
    assert sync_res["feeds_ttl_skipped"] == 2
    assert sync_res["feeds_failed"] == 0
    assert "2 fresh/TTL skipped" in sync_res["message"]
    assert "Synced 0/2 feed(s) (2 fresh/TTL skipped), upserted 0 floor(s)." == sync_res["message"]
