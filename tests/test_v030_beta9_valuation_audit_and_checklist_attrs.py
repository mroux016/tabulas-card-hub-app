from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import cli
import Core.config as core_config
import Core.database as core_database
import Core.settings_backup as settings_backup
import Core.valuation_engine as valuation_engine
import Core.valuation_store as valuation_store
import Core.vision_grader as vision_grader
import launch_tabulas_hub as hub


@pytest.fixture(autouse=True)
def _isolated_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base_dir = tmp_path / "Hub"
    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    cache_sys = base_dir / "Cache" / "System"
    logs_root = base_dir / "Logs"
    vault_dir = tmp_path / "vault"
    for d in (inv_dir, cache_sys, logs_root, vault_dir):
        d.mkdir(parents=True, exist_ok=True)
    inv_file = inv_dir / "Inventory.csv"
    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setattr(core_config, "BASE_DIR", base_dir)
    monkeypatch.setattr(core_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(core_config, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(core_config, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_file)
    return vault_dir


def _build_sample_checklist_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Set": "2025 Topps Stadium Club Baseball",
                "Card Number": "ICE-18",
                "Player": "Hyeseong Kim",
                "Team": "Los Angeles Dodgers",
                "Subset": "2025 Stadium Club In Case of Emergency",
                "Print Run": "",
                "Attributes": "RC",
                "Is_Auto": "False",
                "Auto_Type": "",
                "Is_Relic": "False",
                "Relic_Type": "",
                "Is_Rookie": "True",
            },
            {
                "Set": "2025 Topps Stadium Club Baseball",
                "Card Number": "ICE-18",
                "Player": "Hyeseong Kim",
                "Team": "Los Angeles Dodgers",
                "Subset": "2025 Stadium Club In Case of Emergency Red",
                "Print Run": "/5",
                "Attributes": "RC, SN /5",
                "Is_Auto": "False",
                "Auto_Type": "",
                "Is_Relic": "False",
                "Relic_Type": "",
                "Is_Rookie": "True",
            },
            {
                "Set": "2025 Topps Bowman Draft Baseball",
                "Card Number": "BDC-77",
                "Player": "Prospect Example",
                "Team": "Chicago Cubs",
                "Subset": "Chrome",
                "Print Run": "",
                "Attributes": "",
                "Is_Auto": "False",
                "Auto_Type": "",
                "Is_Relic": "False",
                "Relic_Type": "",
                "Is_Rookie": "False",
            },
            {
                "Set": "2026 Topps Baseball",
                "Card Number": "663",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Subset": "Base",
                "Print Run": "",
                "Attributes": "",
                "Is_Auto": "False",
                "Auto_Type": "",
                "Is_Relic": "False",
                "Relic_Type": "",
                "Is_Rookie": "False",
            },
            {
                "Set": "2025 Topps Heritage",
                "Card Number": "RP-10",
                "Player": "Paul Skenes",
                "Team": "Pittsburgh Pirates",
                "Subset": "1976 Redefined",
                "Print Run": "",
                "Attributes": "",
                "Is_Auto": "False",
                "Auto_Type": "",
                "Is_Relic": "False",
                "Relic_Type": "",
                "Is_Rookie": "False",
            },
        ]
    )


def _setup_isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inv_rows: list[dict[str, Any]], checklist_df: pd.DataFrame):
    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = tmp_path / "Logs" / "2026-12-17"
    logs_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = tmp_path / "Cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    inv_path = data_dir / "Inventory.csv"
    chk_path = data_dir / "Master_Checklist.csv"
    db_path = cache_dir / "valuation_cache.sqlite3"
    meta_path = data_dir / "inventory_valuation_meta.json"
    hist_path = data_dir / "valuation_history.json"
    ui_log_path = logs_dir / f"{datetime.now().strftime('%Y%m%d')}_ui_actions.log"

    df_inv = pd.DataFrame(inv_rows)
    for col in core_database.EFFECTIVE_INVENTORY_COLUMNS:
        if col not in df_inv.columns:
            df_inv[col] = "False" if col in {"Is_Auto", "Is_Relic", "Is_Rookie", "Manual_Attr_Override", "Needs_Revalue"} else ""
    df_inv.to_csv(inv_path, index=False)
    checklist_df.to_csv(chk_path, index=False)

    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_path)
    monkeypatch.setattr(core_config, "CHECKLIST_PATH", chk_path)
    monkeypatch.setattr(core_config, "DAILY_LOGS_ROOT", tmp_path / "Logs")
    monkeypatch.setattr(core_config, "CACHE_SYSTEM_DIR", cache_dir)
    monkeypatch.setattr(core_config, "DATA_DIR", data_dir)

    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_path)
    monkeypatch.setattr(core_database, "CHECKLIST_PATH", chk_path)

    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", cache_dir)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_path)
    monkeypatch.setattr(hub, "CHECKLIST_PATH", chk_path)

    import Core.master_logger as master_logger

    monkeypatch.setattr(master_logger, "get_daily_log_dir", lambda date_obj=None: logs_dir)
    monkeypatch.setattr(hub, "get_daily_log_dir", lambda date_obj=None: logs_dir)
    monkeypatch.setattr(master_logger, "enqueue_async_log_call", lambda fn, *a, **kw: fn(*a, **kw))
    monkeypatch.setattr(hub, "enqueue_async_log_call", lambda fn, *a, **kw: fn(*a, **kw), raising=False)

    server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    def _req(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    return {
        "server": server,
        "req": _req,
        "inv_path": inv_path,
        "chk_path": chk_path,
        "db_path": db_path,
        "meta_path": meta_path,
        "hist_path": hist_path,
        "logs_dir": logs_dir,
        "ui_log_path": ui_log_path,
        "cache_dir": cache_dir,
    }


def test_1_resolve_checklist_attributes_card_number_first_resets_stale_attrs() -> None:
    chk_df = _build_sample_checklist_df()

    # Exact #ICE-18 insert match: non-auto, unnumbered, RC
    res = core_database.resolve_checklist_attributes(
        "2025 Topps Stadium Club Baseball",
        "ICE-18",
        "2025 Stadium Club In Case of Emergency",
        checklist_df=chk_df,
    )
    assert res["found"] is True
    assert res["Is_Auto"] is False
    assert res["Print_Run"] == ""
    assert res["Is_Rookie"] is True
    assert res["Player"] == "Hyeseong Kim"

    # #BDC-77 resolves to Chrome rather than Base
    res_bdc = core_database.resolve_checklist_attributes(
        "2025 Topps Bowman Draft Baseball",
        "BDC-77",
        "",
        checklist_df=chk_df,
    )
    assert res_bdc["found"] is True
    assert res_bdc["subset_parallel"] == "Chrome"
    assert res_bdc["Is_Auto"] is False

    # Switching a card's parallel from /5 back to unnumbered insert clears stale Is_Auto=True and Print_Run=/5
    stale_row = {
        "SKU": "1010495",
        "Set": "2025 Topps Stadium Club Baseball",
        "Card_Number": "ICE-18",
        "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
        "Is_Auto": "True",
        "Auto_Type": "On-Card",
        "Is_Relic": "True",
        "Print_Run": "/5",
        "Manual_Attr_Override": "False",
    }
    prev_row = dict(stale_row, Subset_Parallel="2025 Stadium Club In Case of Emergency Red")
    synced = core_database.sync_card_attributes_with_checklist(
        stale_row,
        prev_row=prev_row,
        checklist_df=chk_df,
        confirm_deviation=False,
    )
    assert synced.get("synced_from_checklist") is True
    assert synced["row"]["Is_Auto"] == "False"
    assert synced["row"]["Auto_Type"] == ""
    assert synced["row"]["Is_Relic"] == "False"
    assert synced["row"]["Print_Run"] == ""
    assert synced["row"]["Is_Rookie"] == "True"


def test_2_manual_attribute_deviation_trap_and_audit_skips_overridden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chk_df = _build_sample_checklist_df()
    # Detection blocks silent deviation unless confirmed
    chk_attrs = core_database.resolve_checklist_attributes(
        "2025 Topps Stadium Club Baseball",
        "ICE-18",
        "2025 Stadium Club In Case of Emergency",
        checklist_df=chk_df,
    )
    edited_row = {
        "SKU": "1010495",
        "Set": "2025 Topps Stadium Club Baseball",
        "Card_Number": "ICE-18",
        "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
        "Is_Auto": "True",
        "Auto_Type": "In-Person",
        "Is_Relic": "False",
        "Print_Run": "",
        "Is_Rookie": "True",
    }
    devs = core_database.detect_checklist_attribute_deviations(edited_row, chk_attrs)
    assert any(d["field"] == "Is_Auto" for d in devs)

    confirmed = core_database.sync_card_attributes_with_checklist(
        edited_row,
        prev_row=dict(edited_row, Is_Auto="False"),
        checklist_df=chk_df,
        confirm_deviation=True,
        override_note="In-person signing",
    )
    assert confirmed["row"]["Manual_Attr_Override"] == "True"
    assert "Is_Auto" in confirmed["row"]["Manual_Attr_Override_Fields"]
    assert confirmed["row"]["Manual_Attr_Override_Note"] == "In-person signing"

    # Full inventory audit: SKU A has Manual_Attr_Override=True (must skip); SKU B has stale Print Run=/5 & Is_Auto=True (must fix & set Needs_Revalue=True)
    inv_df = pd.DataFrame(
        [
            {
                "SKU": "1010001",
                "Set": "2025 Topps Stadium Club Baseball",
                "Card Number": "ICE-18",
                "Player": "Hyeseong Kim",
                "Subset": "2025 Stadium Club In Case of Emergency",
                "Print Run": "",
                "Is_Auto": "True",
                "Manual_Attr_Override": "True",
                "Manual_Attr_Override_Fields": "Is_Auto",
                "Needs_Revalue": "False",
                "Status": "In Stock",
            },
            {
                "SKU": "1010495",
                "Set": "2025 Topps Stadium Club Baseball",
                "Card Number": "ICE-18",
                "Player": "Hyeseong Kim",
                "Subset": "2025 Stadium Club In Case of Emergency",
                "Print Run": "/5",
                "Is_Auto": "True",
                "Manual_Attr_Override": "False",
                "Manual_Attr_Override_Fields": "",
                "Needs_Revalue": "False",
                "Status": "In Stock",
            },
        ]
    )
    for col in core_database.EFFECTIVE_INVENTORY_COLUMNS:
        if col not in inv_df.columns:
            inv_df[col] = ""

    base_dir = tmp_path / "t2_hub"
    data_dir = base_dir / "Data"
    cache_sys = base_dir / "Cache" / "System"
    logs_root = base_dir / "Logs"
    vault_dir = tmp_path / "t2_vault"
    for d in (data_dir / "Inventory_Management", cache_sys, logs_root, vault_dir):
        d.mkdir(parents=True, exist_ok=True)
    inv_csv_p = data_dir / "Inventory_Management" / "Inventory.csv"
    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setattr(core_config, "BASE_DIR", base_dir)
    monkeypatch.setattr(core_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(core_config, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(core_config, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(core_config, "INVENTORY_FILE", str(inv_csv_p))
    monkeypatch.setattr(core_database, "INVENTORY_FILE", str(inv_csv_p))
    inv_df.to_csv(inv_csv_p, index=False)

    dry = core_database.audit_inventory_attributes_against_checklist(inv_df, checklist_df=chk_df, apply_fixes=False)
    assert len(dry["mismatches"]) == 1
    assert dry["skipped_overridden"] == 1
    assert dry["mismatches"][0]["sku"] == "1010495"

    applied = core_database.audit_inventory_attributes_against_checklist(
        inv_df, checklist_df=chk_df, apply_fixes=True, db_path=tmp_path / "val.sqlite3"
    )
    assert applied["fixed_count"] == 1
    fixed_df = core_database.load_inventory_df()
    row_override = fixed_df.loc[fixed_df["SKU"] == "1010001"].iloc[0]
    row_fixed = fixed_df.loc[fixed_df["SKU"] == "1010495"].iloc[0]
    assert row_override["Is_Auto"] == "True"
    assert row_fixed["Is_Auto"] == "False"
    assert row_fixed["Print Run"] == ""
    assert row_fixed["Needs_Revalue"] == "True"


def test_3_card_id_checklist_compatibility_guard_and_training_label(tmp_path: Path) -> None:
    chk_df = _build_sample_checklist_df()

    # Reject dates, hyphenated scores, invalid numerator > denominator; accept valid serials
    assert vision_grader.validate_serial_stamp_token("5/23/2025") is None
    assert vision_grader.validate_serial_stamp_token("7-5") is None
    assert vision_grader.validate_serial_stamp_token("12/5") is None
    assert vision_grader.validate_serial_stamp_token("12/99") == (12, 99)
    assert vision_grader.validate_serial_stamp_token("05/25") == (5, 25)
    assert vision_grader._parse_serial_denominator_from_lines(["Topps Chrome Baseball Card Back", "05/23/2025", "12/99"]) == "99"
    assert vision_grader._parse_serial_denominator_from_lines(["Final 7-5", "Date 5/23"]) is None

    # Checklist compatibility guard refuses OCR Auto/Relic/Serial on non-auto non-numbered #ICE-18
    compat = vision_grader.enforce_checklist_attribute_compatibility(
        {
            "Set": "2025 Topps Stadium Club Baseball",
            "Card_Number": "ICE-18",
            "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
        },
        checklist_df=chk_df,
        detected_serial="/25",
        ocr_auto_signal=True,
        ocr_relic_signal=True,
    )
    assert compat["Is_Auto"] is False
    assert compat["Is_Relic"] is False
    assert compat["Print_Run"] == ""
    assert compat["ocr_signal_conflict"] != ""

    # Opt-in training label logger writes clean JSONL record
    out_jsonl = tmp_path / "Training_Data" / "attribute_labels.jsonl"
    rec = vision_grader.record_attribute_training_label(
        {"SKU": "1010495", "Set": "2025 Topps Stadium Club Baseball", "Card_Number": "ICE-18", "Player": "Hyeseong Kim"},
        confirmed_attributes={"Is_Auto": True, "Print_Run": "/25"},
        source="guided_review",
        enabled=True,
        training_file=out_jsonl,
    )
    assert rec is not None
    assert out_jsonl.is_file()
    lines = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    assert lines[0]["sku"] == "1010495"
    assert lines[0]["print_run"] == "25"


def test_4_subset_prefix_dedup_tier2_relaxation_veto_and_manual_include(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Subset prefix deduplication
    deduped = valuation_engine.deduplicate_subset_prefix(
        "2025 Topps Stadium Club Baseball",
        "2025 Stadium Club In Case of Emergency",
    )
    assert deduped == "In Case of Emergency"

    q_ice = valuation_engine.build_comp_search_query(
        {
            "Set": "2025 Topps Stadium Club Baseball",
            "Card_Number": "ICE-18",
            "Player": "Hyeseong Kim",
            "Subset_Parallel": "2025 Stadium Club In Case of Emergency",
        },
        include_negatives=False,
    )
    assert q_ice.count("Stadium Club") == 1
    assert "Hyeseong Kim" in q_ice
    assert "#ICE-18" in q_ice

    # Valid Tier-2 titles for 2026 Topps Baseball #663 and 2025 Topps Heritage #RP-10 must NOT be vetoed
    ev_663 = valuation_engine.evaluate_comp_candidate(
        {"Set": "2026 Topps Baseball", "Card_Number": "663", "Player": "Aaron Judge", "Subset_Parallel": "Base"},
        {"title": "2026 Topps Series 2 #663 Aaron Judge Yankees Base Card", "price": 2.99},
    )
    assert ev_663["accepted"] is True, ev_663

    ev_rp10 = valuation_engine.evaluate_comp_candidate(
        {"Set": "2025 Topps Heritage", "Card_Number": "RP-10", "Player": "Paul Skenes", "Subset_Parallel": "1976 Redefined"},
        {"title": "2025 Topps Heritage 1976 Redefined #RP-10 Paul Skenes Pirates", "price": 5.50},
    )
    assert ev_rp10["accepted"] is True, ev_rp10

    # Progressive relaxation triggers when stage 0 returns raw > 0 but accepted == 0
    monkeypatch.setattr(valuation_engine._vault, "get_secret", lambda name: "dummy-secret" if name.startswith("EBAY_") else "")
    calls: list[str] = []

    def _mock_ebay_browse(query: str, *, limit: int = 25, sort: str | None = "price") -> dict[str, Any]:
        calls.append(f"{sort}:{query}")
        if len(calls) <= 2:
            # Stage 0 returns 25 raw items that all get vetoed (e.g., lot listings)
            return {
                "ok": True,
                "items": [
                    {
                        "title": "2026 Topps Baseball #663 Aaron Judge 5 Card Lot",
                        "price": 12.00,
                        "total_price": 12.00,
                        "item_url": "https://www.ebay.com/itm/999001",
                    }
                ],
            }
        # Relaxed stage returns valid single card
        return {
            "ok": True,
            "items": [
                {
                    "title": "2026 Topps Baseball #663 Aaron Judge NY Yankees",
                    "price": 3.49,
                    "total_price": 3.49,
                    "item_url": "https://www.ebay.com/itm/123456",
                },
                {
                    "title": "2026 Topps Baseball #663 Aaron Judge You Pick Complete Your Set",
                    "price": 1.25,
                    "total_price": 1.25,
                    "item_url": "https://www.ebay.com/itm/123457",
                },
            ],
        }

    provenance_sink: list[dict[str, Any]] = []
    t2 = valuation_engine.fetch_tier2_ebay_browse_floor(
        {"Set": "2026 Topps Baseball", "Card_Number": "663", "Player": "Aaron Judge", "Subset_Parallel": "Base"},
        transport=_mock_ebay_browse,
        allow_relaxation=True,
        provenance_sink=provenance_sink,
    )
    assert len(calls) >= 3
    assert t2["active_bin_count"] == 1
    assert t2["active_bin_floor"] == pytest.approx(3.49)
    assert len(t2["vetoed_listings"]) >= 1
    assert t2["vetoed_listings"][0]["veto_reason"]
    assert provenance_sink and provenance_sink[0]["site"] == "eBay Browse Active"

    # Manual re-inclusion of a vetoed listing promotes it into active_listings on zero-network recalc
    db_path = tmp_path / "val.sqlite3"
    vetoed_item = {
        "title": "2026 Topps Baseball #663 Aaron Judge Reprint? No Real",
        "total_price": 4.25,
        "url": "https://www.ebay.com/itm/888777",
        "source": "eBay Active",
        "veto_reason": "parallel_or_reprint_mismatch",
        "bucket": "active",
    }
    card_row = {"SKU": "1010663", "Set": "2026 Topps Baseball", "Card_Number": "663", "Player": "Aaron Judge", "Subset_Parallel": "Base"}
    base_payload = valuation_engine.price_single_card(card_row, offline_only=True, db_path=db_path)
    base_payload["vetoed_comps"] = [vetoed_item]
    valuation_engine.record_card_valuation_audit(
        "1010663",
        base_payload,
        db_path=db_path,
    )
    sk = valuation_engine.build_stack_cache_key(card_row)
    valuation_store.set_listing_exclusion(
        sk,
        vetoed_item,
        bucket="active",
        excluded=False,
        from_vetoed=True,
        db_path=db_path,
    )
    recalc = valuation_engine.recalculate_card_valuation_from_audit(
        "1010663",
        db_path=db_path,
        inventory_file=tmp_path / "Inventory.csv",
        meta_sidecar_path=tmp_path / "meta.json",
        history_path=tmp_path / "history.json",
    )
    assert recalc["ok"] is True
    active_urls = [str(x.get("url") or "") for x in recalc["audit"].get("active_listings", [])]
    assert "https://www.ebay.com/itm/888777" in active_urls


def test_5_revalue_all_prioritizes_needs_revalue_and_records_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "val.sqlite3"
    inv_path = tmp_path / "Inventory.csv"
    meta_path = tmp_path / "inventory_valuation_meta.json"
    hist_path = tmp_path / "valuation_history.json"

    df_inv = pd.DataFrame(
        [
            {
                "SKU": "1000001",
                "Set": "2026 Topps Baseball",
                "Card_Number": "1",
                "Player": "Shohei Ohtani",
                "Subset_Parallel": "Base",
                "Market_Value": "5.00",
                "Needs_Revalue": "False",
                "Needs_Revalue_Reason": "",
            },
            {
                "SKU": "1000002",
                "Set": "2026 Topps Baseball",
                "Card_Number": "663",
                "Player": "Aaron Judge",
                "Subset_Parallel": "Base",
                "Market_Value": "3.00",
                "Needs_Revalue": "True",
                "Needs_Revalue_Reason": "Attributes changed",
            },
        ]
    )
    for col in core_database.EFFECTIVE_INVENTORY_COLUMNS:
        if col not in df_inv.columns:
            df_inv[col] = ""
    df_inv.to_csv(inv_path, index=False)

    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_path)
    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_path)

    seen_order: list[str] = []

    def _fake_price_single_card(card: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        sku = str(card.get("SKU") or "")
        seen_order.append(sku)
        prov = {
            "priced_at_utc": "2026-12-17T12:00:00+00:00",
            "sites_queried": [{"site": "130point", "status": "ok", "queries_used": [f"{card.get('Set')} #{card.get('Card_Number')}"], "raw_count": 2, "accepted_count": 2, "vetoed_count": 0}],
            "cross_check_links": valuation_engine.build_cross_check_links(card),
        }
        out = {
            "sku": sku,
            "stack_key": valuation_engine.build_stack_cache_key(card),
            "Market_Value": 12.50 if sku == "1000002" else 8.00,
            "market_value": 12.50 if sku == "1000002" else 8.00,
            "rec_sale_price": 15.00 if sku == "1000002" else 10.00,
            "Rec_Sale_Price": 15.00 if sku == "1000002" else 10.00,
            "priced_at_utc": "2026-12-17T12:00:00+00:00",
            "last_priced_at": "2026-12-17T12:00:00+00:00",
            "search_provenance": prov,
            "cross_check_links": prov["cross_check_links"],
            "accepted_comps": [{"title": "Sample Sale", "total_price": 12.50, "source": "130point", "url": "https://130point.com/sales/"}],
            "active_listings": [],
            "vetoed_comps": [],
            "valuation_sources": [],
            "cache_ttl_tier": "7d_active",
            "cache_ttl_days": 7,
            "confidence": "medium",
            "source": "130point",
            "summary": "Mocked",
        }
        valuation_engine.record_card_valuation_audit(sku, out, db_path=db_path)
        return out

    monkeypatch.setattr(valuation_engine, "price_single_card", _fake_price_single_card)

    res = cli.execute_valuation_pricing_workflow(
        mode="revalue_all",
        include_all_inventory=True,
        bypass_ttl_cache=True,
        inventory_file=str(inv_path),
        db_path=str(db_path),
        meta_sidecar_path=str(meta_path),
        offline_only=False,
    )
    assert res["ok"] is True
    assert seen_order == ["1000002", "1000001"]  # Needs_Revalue=True prioritized first, and valued SKU 1000001 also refreshed

    df_after = pd.read_csv(inv_path, dtype=str, keep_default_na=False)
    assert df_after.loc[df_after["SKU"] == "1000002", "Needs_Revalue"].iloc[0] == "False"
    audit_002 = valuation_engine.get_card_valuation_audit("1000002", db_path=db_path)
    assert audit_002 is not None
    assert audit_002.get("search_provenance", {}).get("sites_queried")
    link_names = {x["label"] for x in audit_002.get("cross_check_links", [])}
    assert {"130point", "eBay Sold", "eBay Active", "COMC", "Card Ladder", "SportsCardsPro"}.issubset(link_names)


def test_6_direct_values_comps_edit_and_inventory_field_diff_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chk_df = _build_sample_checklist_df()
    ctx = _setup_isolated_hub(
        tmp_path,
        monkeypatch,
        inv_rows=[
            {
                "SKU": "1010495",
                "Set": "2025 Topps Stadium Club Baseball",
                "Card Number": "ICE-18",
                "Player": "Hyeseong Kim",
                "Subset": "2025 Stadium Club In Case of Emergency",
                "Raw_Price": "4.00",
                "Rec_Sale_Price": "5.00",
                "Print Run": "",
                "Is_Auto": "False",
                "Manual_Attr_Override": "False",
                "Needs_Revalue": "False",
                "Status": "In Stock",
            }
        ],
        checklist_df=chk_df,
    )
    try:
        status, payload = ctx["req"](
            "POST",
            "/api/values-comps/direct-edit",
            {
                "sku": "1010495",
                "market_value": 18.50,
                "rec_sale_price": 22.00,
                "manual_comp": {
                    "source_site": "130point",
                    "title": "2025 Stadium Club ICE-18 Hyeseong Kim",
                    "url": "https://130point.com/sales/",
                    "price_usd": 18.50,
                    "bucket": "sold",
                },
            },
        )
        assert status == 200, payload
        assert payload["ok"] is True
        assert float(payload["updated_card"]["Market_Value"]) == pytest.approx(18.50)
        assert str(payload["audit"].get("priced_at_utc") or payload["audit"].get("last_priced_at") or "").endswith("+00:00")

        df_inv = pd.read_csv(ctx["inv_path"], dtype=str, keep_default_na=False)
        assert float(df_inv.loc[df_inv["SKU"] == "1010495", "Raw_Price"].iloc[0]) == pytest.approx(18.50)
        assert len(payload["audit"].get("valuation_history") or []) >= 1
        assert ctx["ui_log_path"].is_file()
        log_txt = ctx["ui_log_path"].read_text(encoding="utf-8")
        assert "1010495" in log_txt

        # Editing an attribute via POST /api/inventory (list payload) logs field diffs and flags Needs_Revalue=True
        st_inv, p_inv = ctx["req"](
            "POST",
            "/api/inventory",
            [
                {
                    "SKU": "1010495",
                    "Set": "2025 Topps Stadium Club Baseball",
                    "Card Number": "ICE-18",
                    "Subset": "2025 Stadium Club In Case of Emergency Red",
                    "confirm_deviation": True,
                }
            ],
        )
        assert st_inv == 200, p_inv
        df_inv2 = pd.read_csv(ctx["inv_path"], dtype=str, keep_default_na=False)
        assert df_inv2.loc[df_inv2["SKU"] == "1010495", "Needs_Revalue"].iloc[0] == "True"
        log_txt2 = ctx["ui_log_path"].read_text(encoding="utf-8")
        assert "Subset:" in log_txt2
    finally:
        ctx["server"].shutdown()
        ctx["server"].server_close()


def test_7_devtools_sync_logs_now_staging_targets_and_409_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs_root = tmp_path / "Logs"
    day_dir = logs_root / "2026-12-17"
    day_dir.mkdir(parents=True, exist_ok=True)
    (day_dir / "master.log").write_text("line1\n", encoding="utf-8")
    (day_dir / "ui_actions.log").write_text("action1\n", encoding="utf-8")
    (day_dir / "ignore.png").write_bytes(b"\x89PNG")

    stage_root = tmp_path / "stage"
    fake_rclone = tmp_path / "rclone.exe"
    fake_rclone.write_text("", encoding="utf-8")
    fake_conf = tmp_path / "rclone.conf"
    fake_conf.write_text("[gdrive]\ntype = drive\n", encoding="utf-8")

    recorded_cmds: list[list[str]] = []

    class _FakeCompleted:
        returncode = 0
        stdout = "Transferred: 2 / 2\n"
        stderr = ""

    def _fake_runner(cmd: list[str], **kwargs: Any) -> _FakeCompleted:
        recorded_cmds.append(list(cmd))
        return _FakeCompleted()

    # Prod destination
    res_prod = settings_backup.sync_daily_logs_to_gdrive(
        date_str="2026-12-17",
        sandbox_mode=False,
        logs_root=logs_root,
        stage_root=stage_root,
        rclone_bin=fake_rclone,
        rclone_conf=fake_conf,
        runner=_fake_runner,
    )
    assert res_prod["ok"] is True
    assert res_prod["synced_files"] == 2
    assert res_prod["remote_dest"] == "gdrive:Tabulas Card Hub/Log Digests/2026-12-17"
    assert (stage_root / "2026-12-17" / "master.log").is_file()
    assert not (stage_root / "2026-12-17" / "ignore.png").exists()
    assert recorded_cmds[0][3] == "gdrive:Tabulas Card Hub/Log Digests/2026-12-17"

    # Sandbox destination
    res_sb = settings_backup.sync_daily_logs_to_gdrive(
        date_str="2026-12-17",
        sandbox_mode=True,
        logs_root=logs_root,
        stage_root=stage_root,
        rclone_bin=fake_rclone,
        rclone_conf=fake_conf,
        runner=_fake_runner,
    )
    assert res_sb["ok"] is True
    assert res_sb["remote_dest"] == "gdrive:Tabulas Card Hub/Log Digests/Sandbox/2026-12-17"

    # Concurrent lock returns HTTP 409 already_running
    assert settings_backup._LOG_SYNC_LOCK.acquire(blocking=False)
    try:
        res_locked = settings_backup.sync_daily_logs_to_gdrive(
            date_str="2026-12-17",
            logs_root=logs_root,
            stage_root=stage_root,
            rclone_bin=fake_rclone,
            rclone_conf=fake_conf,
            runner=_fake_runner,
        )
        assert res_locked["ok"] is False
        assert res_locked["status_code"] == 409
        assert res_locked["already_running"] is True
    finally:
        settings_backup._LOG_SYNC_LOCK.release()
