from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

import Core.config as core_config
import Core.database as core_database
import Core.review_api_helpers as rah
import Core.sqlite_store as sqs
import launch_tabulas_hub as hub


def _http_req(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return int(err.code), body


@pytest.fixture()
def v031_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    chk_dir = base / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    inv_file = base / "Data" / "Inventory_Management" / "Inventory.csv"
    db_file = base / "Data" / "tabulas_core.sqlite3"
    logs_root = base / "Logs"
    cache_sys = base / "Cache" / "System"
    for p in (chk_dir, inv_file.parent, logs_root, cache_sys):
        p.mkdir(parents=True, exist_ok=True)

    set_name = "2025 Topps Series 1"
    chk_csv = chk_dir / "2025_Topps_Series_1.csv"
    pd.DataFrame([
        {
            "Set": set_name, "Subset": "Base", "Card Number": "1",
            "Player": "Shohei Ohtani", "Team": "Dodgers", "Print Run": "", "Attributes": "RC", "TCDB_CID": "1001",
        },
        {
            "Set": set_name, "Subset": "Orange Rainbow Foil", "Card Number": "1",
            "Player": "Shohei Ohtani", "Team": "Dodgers", "Print Run": "25", "Attributes": "SN", "TCDB_CID": "1002",
        },
        {
            "Set": set_name, "Subset": "1990 Topps Autographs", "Card Number": "90AU-1",
            "Player": "Shohei Ohtani", "Team": "Dodgers", "Print Run": "50", "Attributes": "AU, SN", "TCDB_CID": "1003",
        },
    ]).to_csv(chk_csv, index=False, encoding="utf-8-sig")

    # 5,000-row inventory
    rows = []
    for i in range(5000):
        sku = f"{2000000 + i}"
        if i == 0:
            rows.append({
                "SKU": sku, "Set": set_name, "Subset": "Orange Rainbow Foil",
                "Card Number": "1", "Player": "Shohei Ohtani", "Team": "Dodgers",
                "Print Run": "5", "Is_Auto": "True", "Auto_Type": "Autograph",
                "Is_Relic": "False", "Relic_Type": "", "Is_Rookie": "False",
                "Attributes": "AU, SN", "Raw_Price": "120.00", "Rec_Sale_Price": "135.00",
                "Hold_Tag": "For Sale", "Status": "In Stock", "Print Label": "Yes", "Label_Printed": "False",
            })
        elif i == 1:
            rows.append({
                "SKU": sku, "Set": set_name, "Subset": "Mystery Unlisted Parallel",
                "Card Number": "1", "Player": "Shohei Ohtani", "Team": "Dodgers",
                "Print Run": "10", "Is_Auto": "False", "Auto_Type": "",
                "Is_Relic": "False", "Relic_Type": "", "Is_Rookie": "False",
                "Attributes": "SN", "Raw_Price": "25.00", "Rec_Sale_Price": "30.00",
                "Hold_Tag": "For Sale", "Status": "In Stock", "Print Label": "Yes", "Label_Printed": "False",
            })
        else:
            rows.append({
                "SKU": sku, "Set": set_name, "Subset": "Base",
                "Card Number": "1", "Player": "Shohei Ohtani", "Team": "Dodgers",
                "Print Run": "", "Is_Auto": "False", "Auto_Type": "",
                "Is_Relic": "False", "Relic_Type": "", "Is_Rookie": "True",
                "Attributes": "RC", "Raw_Price": "5.00", "Rec_Sale_Price": "6.00",
                "Hold_Tag": "For Sale", "Status": "In Stock", "Print Label": "Yes", "Label_Printed": "False",
            })
    pd.DataFrame(rows).to_csv(inv_file, index=False, encoding="utf-8-sig")

    monkeypatch.setattr(core_config, "BASE_DIR", base, raising=False)
    monkeypatch.setattr(core_config, "DATA_DIR", base / "Data", raising=False)
    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(core_config, "SET_CHECKLISTS_DIR", chk_dir, raising=False)
    monkeypatch.setattr(core_config, "CORE_SQLITE_DB_PATH", db_file, raising=False)
    monkeypatch.setattr(core_config, "DAILY_LOGS_ROOT", logs_root, raising=False)
    monkeypatch.setattr(core_config, "LOGS_ROOT_DIR", logs_root, raising=False)
    monkeypatch.setattr(core_config, "CACHE_SYSTEM_DIR", cache_sys, raising=False)

    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(core_database, "SET_CHECKLISTS_DIR", chk_dir, raising=False)

    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(hub, "SET_CHECKLISTS_DIR", chk_dir, raising=False)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_sys, raising=False)
    monkeypatch.setattr(hub, "DAILY_LOGS_ROOT", logs_root, raising=False)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", cache_sys / "val.sqlite3", raising=False)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *a, **kw: None, raising=False)

    sqs.reset_sqlite_store_for_tests()
    rah.clear_checklist_ram_index_cache()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield {
            "base": base,
            "inv_file": inv_file,
            "db_file": db_file,
            "chk_dir": chk_dir,
            "logs_root": logs_root,
            "set_name": set_name,
            "base_url": f"http://127.0.0.1:{port}",
        }
    finally:
        srv.shutdown()
        srv.server_close()
        sqs.reset_sqlite_store_for_tests()


def test_sqlite_wal_patch_5000_rows_fast_no_sync_csv_rewrite_and_shrink_guard(v031_env):
    inv_file: Path = v031_env["inv_file"]
    base_url: str = v031_env["base_url"]

    # Cold sync once
    st0, b0 = _http_req(base_url, "PATCH", "/api/inventory/2000010", {"updates": {"Hold_Tag": "PC Hold"}})
    assert st0 == 200 and b0["ok"] is True and b0["csv_flush_queued"] is True
    csv_mtime_before = inv_file.stat().st_mtime_ns

    # Warm PATCH must be < 100 ms and MUST NOT synchronously rewrite Inventory.csv
    t0 = time.perf_counter()
    st1, b1 = _http_req(base_url, "PATCH", "/api/inventory/2000011", {"updates": {"Hold_Tag": "Grade Queue"}})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert st1 == 200 and b1["ok"] is True
    assert b1["row"]["Hold_Tag"] == "Grade Queue"
    assert b1["csv_flush_queued"] is True
    assert elapsed_ms < 100.0, f"Warm SQLite WAL PATCH took {elapsed_ms:.2f}ms (expected <100ms)"
    assert inv_file.stat().st_mtime_ns == csv_mtime_before, "Inventory.csv must NOT be synchronously rewritten on PATCH!"

    # Explicit flush mirrors cleanly to Inventory.csv
    flush_res = sqs.flush_inventory_csv_mirror(force=True)
    assert flush_res["ok"] is True and flush_res["flushed"] is True and flush_res["rows"] == 5000
    disk_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    assert len(disk_df) == 5000
    assert disk_df.loc[disk_df["SKU"] == "2000011", "Hold_Tag"].iloc[0] == "Grade Queue"

    # 50% catastrophic shrink guard enforced on mirror flush
    sqs.delete_inventory_skus_in_db([f"{2000000 + i}" for i in range(4000)], mark_dirty=True)
    with pytest.raises(ValueError, match="Catastrophic inventory shrink blocked"):
        sqs.flush_inventory_csv_mirror(force=True)


def test_sqlite_checklist_lookup_and_enriched_parallel_options(v031_env):
    base_url: str = v031_env["base_url"]
    set_name: str = v031_env["set_name"]

    # Prime SQLite checklist index
    sync_res = sqs.sync_set_checklists_to_sqlite(set_name)
    assert sync_res["ok"] is True and sync_res["synced_files"] == 1

    # Lookup endpoint < 50ms warm
    t0 = time.perf_counter()
    st_lk, b_lk = _http_req(
        base_url,
        "GET",
        f"/api/checklists/lookup?set={urllib.request.quote(set_name)}&q=Ohtani&card_num=1",
    )
    lk_ms = (time.perf_counter() - t0) * 1000.0
    assert st_lk == 200 and b_lk.get("matches")
    assert lk_ms < 50.0, f"SQLite checklist lookup took {lk_ms:.2f}ms (expected <50ms)"

    # Enriched parallel-options endpoint < 50ms warm
    t1 = time.perf_counter()
    st_po, b_po = _http_req(
        base_url,
        "GET",
        f"/api/batches/parallel-options?set={urllib.request.quote(set_name)}&card_number=1",
    )
    po_ms = (time.perf_counter() - t1) * 1000.0
    assert st_po == 200 and b_po["ok"] is True
    assert po_ms < 50.0, f"SQLite parallel-options took {po_ms:.2f}ms (expected <50ms)"

    # Verify enriched fields on subset_options AND options
    sub_opts = {o["subset_name"]: o for o in b_po["subset_options"]}
    assert "Orange Rainbow Foil" in sub_opts
    orf_so = sub_opts["Orange Rainbow Foil"]
    assert orf_so["name"] == "Orange Rainbow Foil"
    assert orf_so["matches_card_number"] is True
    assert orf_so["print_run"] == "25"
    assert isinstance(orf_so["attributes"], dict)  # backward-compat for existing tests
    assert "SN" in orf_so["attributes_text"]
    assert orf_so["is_auto"] is False
    assert orf_so["is_relic"] is False
    assert orf_so["is_rookie"] is False

    opts_by_name = {o["name"]: o for o in b_po["options"]}
    assert "Orange Rainbow Foil" in opts_by_name
    orf_op = opts_by_name["Orange Rainbow Foil"]
    assert orf_op["print_run"] == "25"
    assert "SN" in orf_op["attributes"]
    assert isinstance(orf_op["attribute_flags"], dict)
    assert orf_op["matches_card_number"] is True


def test_audit_never_reverts_assigned_parallel_to_base_and_flags_unmatched(v031_env):
    set_name: str = v031_env["set_name"]
    sqs.sync_set_checklists_to_sqlite(set_name)

    inv_df = core_database.load_inventory_df()
    # Dry-run audit
    res = core_database.audit_inventory_attributes_against_checklist(
        inv_df,
        set_names=[set_name],
        skus=["2000000", "2000001"],
        apply_fixes=False,
    )
    assert res["ok"] is True
    by_sku = {m["sku"]: m for m in res["mismatches"]}

    # SKU 2000000 (Orange Rainbow Foil) must NEVER propose changing Subset to Base
    mm_orf = by_sku["2000000"]
    assert "Subset" not in mm_orf["diffs"]
    assert mm_orf["diffs"]["Print Run"] == {"current": "5", "checklist": "25"}
    assert mm_orf["diffs"]["Is_Auto"] == {"current": True, "checklist": False}

    # SKU 2000001 (Mystery Unlisted Parallel) must be informational unmatched_parallel
    mm_unm = by_sku["2000001"]
    assert mm_unm["unmatched_parallel"] is True
    assert mm_unm["informational"] is True
    assert mm_unm["exclude_from_bulk_apply"] is True
    assert mm_unm["mismatch_categories"] == ["Unmatched Parallel"]
    assert mm_unm["diffs"] == {}

    # apply_fixes=True fixes 2000000 attributes while keeping Subset intact and leaves 2000001 untouched
    res_fix = core_database.audit_inventory_attributes_against_checklist(
        inv_df,
        set_names=[set_name],
        skus=["2000000", "2000001"],
        apply_fixes=True,
    )
    assert "2000000" in res_fix["fixed_skus"]
    assert "2000001" not in res_fix["fixed_skus"]

    after_df = core_database.load_inventory_df()
    r0 = after_df[after_df["SKU"] == "2000000"].iloc[0]
    assert r0["Subset"] == "Orange Rainbow Foil"
    assert r0["Print Run"] == "25"
    assert r0["Is_Auto"] == "False"

    r1 = after_df[after_df["SKU"] == "2000001"].iloc[0]
    assert r1["Subset"] == "Mystery Unlisted Parallel"
    assert r1["Print Run"] == "10"


def test_sync_logs_aliases_regenerate_digest_before_staging(v031_env):
    base_url: str = v031_env["base_url"]
    logs_root: Path = v031_env["logs_root"]
    today_iso = datetime.now().strftime("%Y-%m-%d")
    today_ymd = datetime.now().strftime("%Y%m%d")
    day_dir = logs_root / today_iso
    day_dir.mkdir(parents=True, exist_ok=True)
    master_log = day_dir / f"{today_ymd}_master.log"
    master_log.write_text(
        f"{today_iso} 10:00:00 | INFO | BOOT | Tabulas Hub started cleanly\n"
        f"{today_iso} 10:00:05 | ERROR | TEST | Sample diagnostic error for digest\n",
        encoding="utf-8",
    )

    for alias in ("/api/dev/sync-logs", "/api/backup/sync-logs"):
        digest_p = day_dir / f"{today_ymd}_tabulas_digest.txt"
        if digest_p.exists():
            digest_p.unlink()
        st, body = _http_req(base_url, "POST", alias, {"date_str": today_iso})
        assert st == 200 and body["ok"] is True
        assert body["digest_regenerated"] is True
        assert digest_p.is_file() and digest_p.stat().st_size > 0
        assert "last_synced_at_utc" in body

    st_stat, b_stat = _http_req(base_url, "GET", "/api/backup/sync-logs/status")
    assert st_stat == 200 and b_stat["ok"] is True
    assert "last_synced_at_utc" in b_stat


def test_spawn_detached_shutdown_log_sync_flags_and_test_guard():
    from Core.maintenance_scheduler import spawn_detached_shutdown_log_sync

    # Disabled by default in pytest/isolated test vault
    res_def = spawn_detached_shutdown_log_sync()
    assert res_def["ok"] is True and res_def["spawned"] is False

    # Explicit test override verifies detached windowless creationflags and cli.py flag
    mock_proc = MagicMock()
    mock_proc.pid = 42424
    captured: dict[str, Any] = {}

    def _fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        captured["kwargs"] = kw
        return mock_proc

    res_mock = spawn_detached_shutdown_log_sync(allow_in_test=True, popen_fn=_fake_popen)
    assert res_mock["ok"] is True and res_mock["spawned"] is True and res_mock["pid"] == 42424
    assert any(str(a).endswith("cli.py") for a in captured["cmd"])
    assert "--bg-shutdown-log-sync" in captured["cmd"]
    assert captured["kwargs"]["close_fds"] is True
    if os.name == "nt":
        flags = captured["kwargs"]["creationflags"]
        assert flags & 0x00000008  # DETACHED_PROCESS
        assert flags & 0x00000200  # CREATE_NEW_PROCESS_GROUP
        assert flags & 0x08000000  # CREATE_NO_WINDOW


def test_prod_paths_completely_untouched():
    prod_roots = getattr(core_config, "_IMMUTABLE_PROD_ROOTS", ())
    assert prod_roots, "Expected _IMMUTABLE_PROD_ROOTS to be initialized"
    for root_p in (
        Path(r"C:\Tabulas Card Hub\Data\Inventory_Management\Inventory.csv"),
        Path(r"C:\Tabulas Card Hub\Data\tabulas_core.sqlite3"),
    ):
        with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
            core_config.assert_pytest_prod_write_blocked(root_p, operation="v031_guard_probe")
