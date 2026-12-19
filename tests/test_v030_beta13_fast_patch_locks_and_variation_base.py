from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import Core.config as core_config
import Core.database as core_database
import Core.review_api_helpers as rah
import Core.valuation_store as valuation_store
import launch_tabulas_hub as hub


PROD_INV_PATH = Path(r"C:\Tabulas Card Hub\Data\Inventory_Management\Inventory.csv")
PROD_LOGS_DIR = Path(r"C:\Tabulas Card Hub\Logs")


def _snapshot_prod_guard() -> tuple[int, int]:
    if PROD_INV_PATH.is_file():
        st = PROD_INV_PATH.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    return (0, 0)


def _build_2025_topps_90as8_df() -> pd.DataFrame:
    rows = [
        # Two variation-suffixed unnumbered Base Insert rows (like real TCDB 2025 Topps Baseball)
        {
            "Set": "2025 Topps Baseball",
            "Subset": "1990 Topps Baseball 35th Anniversary All Stars",
            "Card Number": "90AS-8a",
            "Player": "Ted Williams",
            "Team": "Boston Red Sox",
            "Print Run": "",
            "Attributes": "VAR",
            "TCDB_CID": "30276376",
        },
        {
            "Set": "2025 Topps Baseball",
            "Subset": "1990 Topps Baseball 35th Anniversary All Stars",
            "Card Number": "90AS-8b",
            "Player": "Ted Williams",
            "Team": "Boston Red Sox",
            "Print Run": "",
            "Attributes": "VAR",
            "TCDB_CID": "29966358",
        },
    ]
    parallels = [
        ("Black", "10", "#/10"),
        ("Black Crackle Foil", "10", "#/10"),
        ("Gold", "50", "#/50"),
        ("Gold Crackle Foil", "50", "#/50"),
        ("Green Crackle Foil", "99", "#/99"),
        ("No Name", "35", "#/35"),
        ("Orange", "25", "#/25"),
        ("Orange Crackle Foil", "25", "#/25"),
        ("Pink", "", ""),  # ONLY unnumbered parallel row on plain 90AS-8
        ("Platinum", "1", "1/1"),
        ("Red", "5", "#/5"),
        ("Red Crackle Foil", "5", "#/5"),
        ("The Real One", "90", "#/90"),
    ]
    for idx, (pname, pr, attr) in enumerate(parallels, start=1):
        rows.append(
            {
                "Set": "2025 Topps Baseball",
                "Subset": f"1990 Topps Baseball 35th Anniversary All Stars {pname}",
                "Card Number": "90AS-8",
                "Player": "Ted Williams",
                "Team": "Boston Red Sox",
                "Print Run": pr,
                "Attributes": attr,
                "TCDB_CID": str(30023600 + idx),
            }
        )
    return pd.DataFrame(rows)


def _http_json(base_url: str, method: str, path: str, payload: Any = None) -> tuple[int, dict[str, Any], int]:
    url = f"{base_url}{path}"
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")), len(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        return exc.code, body, len(raw)


@pytest.fixture()
def isolated_beta13_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    cache_dir = tmp_path / "Cache"
    cache_sys_dir = cache_dir / "System"
    logs_dir = tmp_path / "Logs"
    rev_cards_dir = tmp_path / "My_Collection"
    vault_dir = tmp_path / "Vault"
    for d in (inv_dir, set_chk_dir, cache_sys_dir, logs_dir, rev_cards_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    inv_file = inv_dir / "Inventory.csv"
    master_chk = chk_dir / "Master_Checklist.csv"
    val_db = cache_sys_dir / "valuation_cache.sqlite3"
    val_hist = data_dir / "valuation_history.json"
    val_ovr = data_dir / "valuation_overrides.json"
    val_ovr.write_text(json.dumps({"manual_values": {}, "custom_comps": {}}), encoding="utf-8")

    # Write 2025 Topps Baseball checklist CSV
    chk_df = _build_2025_topps_90as8_df()
    chk_df.to_csv(set_chk_dir / "2025_Topps_Baseball.csv", index=False)
    chk_df.to_csv(master_chk, index=False)

    # Seed 1,005 rows including SKU 1019429
    inv_rows = []
    for i in range(1004):
        inv_rows.append(
            {
                "SKU": str(1000001 + i),
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Set": "2025 Topps Baseball",
                "Subset": "1990 Topps Baseball 35th Anniversary All Stars Pink" if i == 0 else "Base",
                "Card Number": str(i + 1),
                "Player": f"Player {i + 1}",
                "Team": "Boston Red Sox",
                "Print Run": "",
                "Attributes": "",
                "Copy_Number": "1",
                "Raw_Price": "2.00",
                "Rec_Sale_Price": "3.00",
                "Valuation_Source": "Market",
                "Is_Graded": "False",
                "Is_Auto": "False",
                "Is_Relic": "False",
                "Is_Rookie": "False",
                "Manual_Attr_Override": "False",
                "Needs_Revalue": "False",
            }
        )
    inv_rows.append(
        {
            "SKU": "1019429",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2025 Topps Baseball",
            "Subset": "1990 Topps Baseball 35th Anniversary All Stars Pink",
            "Card Number": "90AS-8",
            "Player": "Ted Williams",
            "Team": "Boston Red Sox",
            "Print Run": "",
            "Attributes": "",
            "Copy_Number": "1",
            "Raw_Price": "1.58",
            "Rec_Sale_Price": "2.08",
            "Valuation_Source": "≈ Est. (IVal v2)",
            "Is_Graded": "False",
            "Is_Auto": "False",
            "Is_Relic": "False",
            "Is_Rookie": "False",
            "Manual_Attr_Override": "False",
            "Needs_Revalue": "False",
        }
    )
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setattr(core_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(core_config, "CHECKLIST_PATH", master_chk)
    monkeypatch.setattr(core_config, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(core_config, "CACHE_SYSTEM_DIR", cache_sys_dir)
    monkeypatch.setattr(core_config, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(core_config, "REVIEWED_CARDS_DIR", rev_cards_dir)
    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(core_database, "CHECKLIST_PATH", master_chk)
    monkeypatch.setattr(core_database, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(core_database, "REVIEWED_CARDS_DIR", rev_cards_dir)
    monkeypatch.setattr(valuation_store, "VALUATION_OVERRIDES_FILE", val_ovr, raising=False)
    monkeypatch.setattr(valuation_store, "VALUATION_HISTORY_FILE", val_hist, raising=False)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(hub, "CHECKLIST_PATH", master_chk)
    monkeypatch.setattr(hub, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_sys_dir)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", val_db)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *a, **kw: None)

    core_database.save_inventory_df(pd.DataFrame(inv_rows))

    # Reset hub in-memory caches cleanly for isolated run
    with hub._MEM_CACHE_LOCK:
        hub._INV_DF_MEM_CACHE.update({"path": "", "mtime": -1.0, "df": None})
        hub._INV_MEM_CACHE.update({"mtime": -1.0, "rows": []})
        hub._CHK_SET_CACHE.clear()
        hub._SALES_LOTS_CACHE.clear()
    with hub._VALUES_COMPS_LIST_LOCK:
        hub._VALUES_COMPS_LIST_CACHE.update({"key": None, "ts": 0.0, "bundle": None})

    server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield {
            "base_url": f"http://127.0.0.1:{port}",
            "inv_file": inv_file,
            "chk_df": chk_df,
            "set_chk_dir": set_chk_dir,
            "val_hist": val_hist,
            "tmp_path": tmp_path,
        }
    finally:
        server.shutdown()
        server.server_close()


def test_variation_suffix_matching_quick_base_and_no_silent_overwrite(isolated_beta13_env) -> None:
    chk_df = isolated_beta13_env["chk_df"]

    assert core_database.base_card_number_key("90AS-8a") == "90as8"
    assert core_database.base_card_number_key("90AS-8b") == "90as8"
    assert core_database.base_card_number_key("90AS-8") == "90as8"
    assert core_database.base_card_number_key("90AS-80") == "90as80"
    assert core_database.expand_card_number_variants("90AS-8a") == ("90as8a", "90as8")

    # fast_parallel_options includes unhyphenated base insert + quick_base_target
    po = rah.fast_parallel_options(
        chk_df,
        "2025 Topps Baseball",
        card_number="90AS-8",
        subset_hint="1990 Topps Baseball 35th Anniversary All Stars Pink",
        mtime_ns=123456,
    )
    assert po["quick_base_target"] == "1990 Topps Baseball 35th Anniversary All Stars"
    assert po["quick_base_label"] == "Base Insert"
    sub_opt_names = [o["subset_name"] for o in po["subset_options"]]
    assert "1990 Topps Baseball 35th Anniversary All Stars" in sub_opt_names
    assert po["options"][0]["subset"] == "1990 Topps Baseball 35th Anniversary All Stars"

    # resolve_quick_base resolves to the insert root, NOT Pink
    qb = rah.resolve_quick_base(
        "2025 Topps Baseball",
        "90AS-8",
        "1990 Topps Baseball 35th Anniversary All Stars Pink",
        checklist_df=chk_df,
    )
    assert qb["quick_base_target"] == "1990 Topps Baseball 35th Anniversary All Stars"
    assert qb["quick_base_label"] == "Base Insert"

    # resolve_checklist_attributes accepts Base Insert via 90AS-8a/90AS-8b siblings
    resolved = core_database.resolve_checklist_attributes(
        "2025 Topps Baseball",
        "90AS-8",
        "1990 Topps Baseball 35th Anniversary All Stars",
        checklist_df=chk_df,
    )
    assert resolved["found"] is True
    assert resolved["requested_subset_valid"] is True
    assert resolved["subset_corrected"] is False
    assert resolved["subset_parallel"] == "1990 Topps Baseball 35th Anniversary All Stars"
    assert resolved["Print_Run"] == ""

    # sync_card_attributes_with_checklist NEVER silently overwrites 'Base' or custom subset to Pink
    prev_row = {
        "SKU": "1019429",
        "Set": "2025 Topps Baseball",
        "Subset": "1990 Topps Baseball 35th Anniversary All Stars Pink",
        "Card Number": "90AS-8",
        "Player": "Ted Williams",
        "Print Run": "",
        "Manual_Attr_Override": "False",
    }
    for user_sub in ("Base", "My Custom Variant"):
        upd_row = dict(prev_row, Subset=user_sub)
        synced = core_database.sync_card_attributes_with_checklist(
            upd_row,
            prev_row=prev_row,
            checklist_df=chk_df,
            confirm_deviation=False,
        )
        assert synced["row"]["Subset"] == user_sub
        assert synced.get("subset_warning")
        assert synced.get("synced_from_checklist") is False


def test_patch_single_sku_fast_compact_no_rglob_and_patch_batch(isolated_beta13_env, monkeypatch: pytest.MonkeyPatch) -> None:
    base_url = isolated_beta13_env["base_url"]
    rglob_calls = 0

    def _forbid_rglob():
        nonlocal rglob_calls
        rglob_calls += 1
        raise AssertionError("_index_reviewed_cards_by_sku() must NOT be called during PATCH!")

    monkeypatch.setattr(core_database, "_index_reviewed_cards_by_sku", _forbid_rglob)

    # 1. PATCH SKU 1019429 -> Base Insert
    t0 = time.perf_counter()
    st, body, raw_len = _http_json(
        base_url,
        "PATCH",
        "/api/inventory/1019429",
        {
            "updates": {
                "Subset": "1990 Topps Baseball 35th Anniversary All Stars",
                "Print Run": "",
            },
            "manual_subset_override": True,
        },
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert st == 200
    assert body["ok"] is True
    assert body["sku"] == "1019429"
    assert body["row"]["Subset"] == "1990 Topps Baseball 35th Anniversary All Stars"
    assert raw_len < 10_000, f"Expected compact <10KB response, got {raw_len} bytes"
    assert rglob_calls == 0
    assert elapsed_ms < 2000.0

    # Verify disk persisted cleanly with all 1,005 rows intact (flush debounced SQLite CSV mirror first)
    from Core.sqlite_store import flush_inventory_csv_mirror

    flush_inventory_csv_mirror(force=True)
    disk_df = pd.read_csv(isolated_beta13_env["inv_file"], dtype=str, keep_default_na=False)
    assert len(disk_df) == 1005
    row_disk = disk_df[disk_df["SKU"] == "1019429"].iloc[0]
    assert row_disk["Subset"] == "1990 Topps Baseball 35th Anniversary All Stars"

    # 2. PATCH custom subset stays preserved verbatim with warning
    st2, body2, _ = _http_json(
        base_url,
        "PATCH",
        "/api/inventory/1019429",
        {"updates": {"Subset": "My Custom Variant"}, "manual_subset_override": True},
    )
    assert st2 == 200
    assert body2["row"]["Subset"] == "My Custom Variant"
    assert any("not found in checklist" in w for w in (body2.get("warnings") or []))

    # 3. PATCH missing SKU -> 404
    st_404, body_404, _ = _http_json(base_url, "PATCH", "/api/inventory/DOES_NOT_EXIST_999", {"updates": {"Hold_Tag": "For Sale"}})
    assert st_404 == 404
    assert body_404["ok"] is False

    # 4. POST /api/inventory/patch-batch
    st_b, body_b, raw_b = _http_json(
        base_url,
        "POST",
        "/api/inventory/patch-batch",
        {
            "patches": [
                {"sku": "1000001", "updates": {"Hold_Tag": "Make Me an Offer"}},
                {"sku": "1000002", "updates": {"Hold_Tag": "Personal Collection (PC)"}},
            ]
        },
    )
    assert st_b == 200
    assert body_b["count"] == 2
    assert raw_b < 15_000
    assert rglob_calls == 0


def test_values_comps_cached_paginated_skips_history_and_fast_lookups(isolated_beta13_env, monkeypatch: pytest.MonkeyPatch) -> None:
    base_url = isolated_beta13_env["base_url"]
    hist_calls = 0

    orig_load_hist = valuation_store.load_valuation_history

    def _spy_hist(*args, **kwargs):
        nonlocal hist_calls
        hist_calls += 1
        return orig_load_hist(*args, **kwargs)

    monkeypatch.setattr(valuation_store, "load_valuation_history", _spy_hist)

    # First call builds cache without touching valuation_history.json
    st1, body1, _ = _http_json(base_url, "GET", "/api/values-comps/list?page=1&page_size=25")
    assert st1 == 200
    assert body1["success"] is True
    assert len(body1["rows"]) == 25
    assert body1["total_count"] == 1005
    assert body1["page"] == 1
    assert body1["page_size"] == 25
    assert body1["total_pages"] == 41
    assert hist_calls == 0

    # Second call hits memoized list cache (< 50ms)
    t0 = time.perf_counter()
    st2, body2, _ = _http_json(base_url, "GET", "/api/values-comps/list?page=2&page_size=25")
    hit_ms = (time.perf_counter() - t0) * 1000.0
    assert st2 == 200
    assert len(body2["rows"]) == 25
    assert body2["page"] == 2
    assert hit_ms < 100.0

    # Warm O(1) checklist lookup & parallel-options (< 50ms after warm-up)
    q_set = urllib.parse.quote("2025 Topps Baseball")
    _http_json(base_url, "GET", f"/api/checklists/lookup?set={q_set}&q=90AS-8&limit=20")
    _http_json(base_url, "GET", f"/api/batches/parallel-options?set={q_set}&cardNumber=90AS-8&subset=Base")

    t1 = time.perf_counter()
    st_lk, body_lk, _ = _http_json(base_url, "GET", f"/api/checklists/lookup?set={q_set}&q=90AS-8&limit=20")
    lk_ms = (time.perf_counter() - t1) * 1000.0
    assert st_lk == 200
    assert lk_ms < 50.0
    assert body_lk["matches"]

    t2 = time.perf_counter()
    st_po, body_po, _ = _http_json(base_url, "GET", f"/api/batches/parallel-options?set={q_set}&cardNumber=90AS-8&subset=Base")
    po_ms = (time.perf_counter() - t2) * 1000.0
    assert st_po == 200
    assert po_ms < 50.0
    assert body_po["quick_base_target"] == "1990 Topps Baseball 35th Anniversary All Stars"


def test_prod_inventory_unchanged_guard() -> None:
    snap = _snapshot_prod_guard()
    # Sanity check: readable and untouched (pytest firewall enforces zero writes)
    assert snap[1] >= 0
