from __future__ import annotations

import base64
import io
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

import openpyxl
import pandas as pd
import pytest
import requests

import Core.checklist_cleaner as cc
import Core.comp_sources as cs
import Core.compute_backend as cb
import Core.config as cfg
import Core.maintenance_scheduler as ms
import Core.market_engine as me
import Core.pack_odds_engine as poe
import Core.player_thesaurus as pt
import Core.pricing_policy as pp
import Core.secret_vault as sv
import Core.settings_backup as sb
import Core.valuation_engine as ve
import Core.valuation_store as vs
import launch_tabulas_hub as hub
import updater


@pytest.fixture()
def isolated_v030_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    set_lib = tmp_path / "SetLib"
    arc_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    inv_dir = base / "Data" / "Inventory_Management"
    chk_dir = base / "Data" / "Checklists_and_Resources"
    sq_dir = chk_dir / "SlabSquatch_Imports"
    settings_dir = base / "Data" / "Settings"
    backup_dir = base / "Data" / "Backups" / "Settings"
    cache_sys = base / "Cache" / "System"
    sales_cache = base / "Cache" / "Sales_and_Market"
    logs_dir = base / "Logs" / "Logs"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    reviewed_dir = set_lib / "_My_Collection"

    for d in (
        inv_dir, chk_dir, sq_dir, settings_dir, backup_dir, cache_sys,
        sales_cache, logs_dir, batches_dir, reviewed_dir, arc_dir, vault_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    # Forbid unmocked outbound HTTP
    def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Unmocked network call is strictly forbidden in pytest!")

    monkeypatch.setattr(requests, "get", _forbid)
    monkeypatch.setattr(requests, "post", _forbid)
    monkeypatch.setattr(requests.Session, "request", _forbid)

    inv_file = inv_dir / "Inventory.csv"
    val_db = cache_sys / "valuation_cache.sqlite3"

    # Seed Inventory.csv with all canonical columns
    rows = [
        {
            "SKU": "3000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "",
            "Attributes": "RC",
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Raw_Price": "25.00",
            "Rec_Sale_Price": "32.00",
            "Valuation_Source": "✓ Verified Sold (4)",
            "Is_Graded": "False",
        },
        {
            "SKU": "3000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Bench Common",
            "Team": "New York Yankees",
            "Print Run": "",
            "Attributes": "",
            "Est_Grade": "8.5",
            "Est_PSA": "8",
            "Est_BGS": "8.5",
            "Raw_Price": "0.35",
            "Rec_Sale_Price": "1.25",
            "Valuation_Source": "≈ Est. (IVal v2)",
            "Is_Graded": "False",
        },
    ]
    df = pd.DataFrame(rows)
    for col in cfg.INVENTORY_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    df.to_csv(inv_file, index=False, encoding="utf-8-sig")

    # Patch module-level path globals to tmp_path
    for mod in (cfg, hub, poe, pt, pp, sb, ve, vs, cb, me, ms, cs, cc, updater):
        for attr, val in (
            ("BASE_DIR", base),
            ("DATA_DIR", base / "Data"),
            ("SETTINGS_DIR", settings_dir),
            ("SETTINGS_BACKUP_DIR", backup_dir),
            ("INVENTORY_FILE", inv_file),
            ("BATCHES_DIR", batches_dir),
            ("CHECKLIST_DIR", chk_dir),
            ("CACHE_DIR", base / "Cache"),
            ("CACHE_SYSTEM_DIR", cache_sys),
            ("LOGS_DIR", logs_dir),
            ("COMPUTE_SETTINGS_FILE", cache_sys / "compute_settings.json"),
            ("SCRAPER_SETTINGS_FILE", cache_sys / "scraper_settings.json"),
            ("MAINTENANCE_SCHEDULE_FILE", base / "Data" / "maintenance_schedule.json"),
            ("UPDATER_CONFIG_FILE", base / "Data" / "updater_config.json"),
            ("MARKET_SETTINGS_FILE", sales_cache / "market_alert_settings.json"),
            ("UI_PREFS_FILE", settings_dir / "ui_preferences.json"),
            ("SCHEDULES_FILE", cache_sys / "schedules.json"),
            ("COMP_SOURCES_FILE", base / "Data" / "comp_sources.json"),
            ("CHECKLIST_CLEANUP_RULES_FILE", settings_dir / "checklist_cleanup_rules.json"),
            ("EXPENSES_PRICING_CONFIG_FILE", sales_cache / "pricing_strategy.json"),
            ("VALUATION_HISTORY_FILE", chk_dir / "valuation_history.json"),
            ("INVENTORY_SQLITE_DB_PATH", base / "Data" / "inventory.sqlite3"),
            ("CATALOG_SQLITE_DB_PATH", base / "Data" / "catalog.sqlite3"),
            ("REF_THUMBS_CACHE_DIR", base / "Cache" / "Ref_Thumbs"),
            ("_DEFAULT_VALUATION_DB_PATH", val_db),
            ("DEFAULT_VALUATION_DB_PATH", val_db),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", base, raising=False)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", base / "app_mode.json", raising=False)
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(cb, "ensure_directories", lambda: None, raising=False)
    monkeypatch.setattr(me, "ensure_directories", lambda: None, raising=False)
    monkeypatch.setattr(ms, "ensure_directories", lambda: None, raising=False)
    with hub._MEM_CACHE_LOCK:
        hub._INV_MEM_CACHE["mtime"] = -1.0

    def _mock_val_transport(req: dict[str, Any]) -> Any:
        src = str(req.get("source") or "")
        if src == "130point":
            return [
                {
                    "title": "2026 Topps Baseball #1 Aaron Judge",
                    "item_price": 24.00,
                    "shipping_price": 1.00,
                    "sale_date": "2026-12-01",
                    "url": "https://www.ebay.com/itm/123456",
                },
                {
                    "title": "2026 Topps Baseball #1 Aaron Judge",
                    "item_price": 26.00,
                    "shipping_price": 0.0,
                    "sale_date": "2026-12-05",
                    "url": "https://www.ebay.com/itm/123457",
                },
            ]
        if src == "ebay_browse":
            return {
                "currency": "USD",
                "itemSummaries": [
                    {
                        "title": "2026 Topps Baseball #1 Aaron Judge",
                        "buyingOptions": ["FIXED_PRICE"],
                        "price": {"value": "29.00", "currency": "USD"},
                        "shippingOptions": [{"shippingCostType": "FREE"}],
                    }
                ],
            }
        return {}

    def _mock_ai_transport(req: dict[str, Any]) -> Any:
        return {
            "id": "int_v030_test_1",
            "usage": {
                "total_input_tokens": 5200,
                "total_cached_tokens": 4500,
                "total_output_tokens": 180,
                "total_thought_tokens": 90,
            },
            "output_text": json.dumps(
                {
                    "disambiguation_confidence": "HIGH",
                    "card_role": "Rookie_Base",
                    "auto_type": "None",
                    "relic_tier": "None",
                    "disambiguated_subset": "Base",
                    "disambiguated_print_run": 0,
                    "stale_warning": False,
                    "sell_through_rate_pct": 66.7,
                    "pop_dilution_risk": "LOW",
                    "sold_low_usd": 24.0,
                    "sold_median_usd": 25.0,
                    "sold_high_usd": 26.0,
                    "active_floor_usd": 29.0,
                    "active_median_usd": 29.0,
                    "active_high_usd": 29.0,
                    "quick_liquidation_usd": 24.0,
                    "market_clearing_bin_obo_usd": 29.50,
                    "patient_breakout_ask_usd": 36.88,
                    "needs_neon_review": False,
                    "accepted_comp_urls": ["https://www.ebay.com/itm/123456"],
                    "rejected_comp_reasons": [],
                    "comp_audit_notes": "Clean 2026 Topps Base RC comps.",
                }
            ),
        }

    def _mock_rss_transport(_req: dict[str, Any]) -> dict[str, Any]:
        return {
            "xml": """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>SlabSquatch</title>
<item><title>2026 Topps Chrome Print Runs</title><link>https://slabsquatch.substack.com/p/2026-topps-chrome</link><pubDate>Tue, 16 Dec 2026 10:00:00 GMT</pubDate></item>
</channel></rss>"""
        }

    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_TRANSPORT", _mock_val_transport)
    monkeypatch.setattr(hub, "_DEFAULT_AI_COMP_TRANSPORT", _mock_ai_transport)
    monkeypatch.setattr(hub, "_DEFAULT_SLABSQUATCH_RSS_TRANSPORT", _mock_rss_transport)

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    def _req(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            return he.code, json.loads(he.read().decode("utf-8"))

    try:
        yield {
            "base": base,
            "inv_file": inv_file,
            "sq_dir": sq_dir,
            "val_db": val_db,
            "req": _req,
        }
    finally:
        server.shutdown()
        server.server_close()


def test_v030_valuation_audit_policy_price_cards_and_ai_deep_comp(isolated_v030_server):
    req = isolated_v030_server["req"]
    inv_file: Path = isolated_v030_server["inv_file"]

    # 1. Policy GET + validation + POST/PUT
    st, pol_get = req("GET", "/api/valuation/policy")
    assert st == 200 and pol_get["ok"] is True
    assert "valuation_v2" in pol_get["policy"]
    assert "slabsquatch_automation" in pol_get["policy"]
    assert "ebay_fee_tier_under_10" in pol_get["preview"]

    st_bad, bad_pol = req("POST", "/api/valuation/policy", {"valuation_v2": {"default_thinking_level": "minimal"}})
    assert st_bad == 400 and bad_pol["ok"] is False

    st_ok, pol_post = req("POST", "/api/valuation/policy", {"valuation_v2": {"ai_escalation_min_usd": 6.50, "default_thinking_level": "xhigh"}})
    assert st_ok == 200 and pol_post["policy"]["valuation_v2"]["ai_escalation_min_usd"] == 6.50

    # 2. Price cards v2 preserving 14 canonical CSV columns
    st_pc, pc_res = req("POST", "/api/valuation/price-cards", {"skus": ["3000001"], "force_refresh": True, "persist_csv": True, "instant": True})
    assert st_pc == 200 and pc_res["ok"] is True
    assert "ai_budget" in pc_res
    df_after = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    for col in ("Raw_Price", "Valuation_Source", "Min_Sale_Price", "Rec_Sale_Price", "PSA_9_Price", "BGS_9_5_Price", "PSA_10_Price", "Est_Graded_PSA", "Est_Graded_BGS", "EV_PSA", "EV_BGS", "Best_Grader", "Max_Net_Gain", "Recommended_Action"):
        assert col in df_after.columns

    # 3. Audit/<sku> v2 payload
    st_au, au_res = req("GET", "/api/valuation/audit/3000001")
    assert st_au == 200 and au_res["schema_version"] == 2
    for key in (
        "completed_sales_range", "current_listings_range", "str_pct", "liquidity_tier",
        "recommended_list_prices", "internal_valuation", "gyr_ratio", "pop_dilution_risk",
        "fallback_tier", "disambiguation_confidence", "dynamic_floor", "ai_budget_summary",
    ):
        assert key in au_res

    # 4. AI Deep-Comp Gemini 4 Hydrogen/Neon + thinking_level + cache hit tokens & USD cost
    sv.set_secret("GEMINI_API_KEY", "AIzaMockGeminiSecretForV030Test")
    st_ai_bad, _ = req("POST", "/api/valuation/ai-deep-comp", {"sku": "3000001", "model_id": "gemini-4-hydrogen", "thinking_level": "minimal"})
    assert st_ai_bad == 400

    st_ai, ai_res = req("POST", "/api/valuation/ai-deep-comp", {"sku": "3000001", "model_id": "gemini-4-neon", "thinking_level": "xhigh", "persist": True})
    assert st_ai == 200 and ai_res["ok"] is True
    assert ai_res["model_id"] == "gemini-4-neon"
    assert ai_res["thinking_level"] == "xhigh"
    assert ai_res["cached_tokens"] == 4500
    assert ai_res["cached_hit_rate_pct"] > 80.0
    assert ai_res["est_cost_usd"] > 0.0

    # 5. Fast Values & Comps list/detail (read-only SQLite)
    st_vl, vl_res = req("GET", "/api/values-comps/list")
    assert st_vl == 200 and vl_res["success"] is True and len(vl_res["rows"]) >= 2
    st_vd, vd_res = req("GET", "/api/values-comps/detail?sku=3000001")
    assert st_vd == 200 and vd_res["success"] is True and vd_res["detail"]["v2_audit"] is not None


def test_v030_apply_tier_portfolio_quotas_thesaurus_and_slabsquatch(isolated_v030_server):
    req = isolated_v030_server["req"]
    sq_dir: Path = isolated_v030_server["sq_dir"]
    inv_file: Path = isolated_v030_server["inv_file"]

    # 1. Apply-tier + valuation_history.json snapshot
    st_at, at_res = req("POST", "/api/valuation/v2/apply-tier", {"sku": "3000001", "tier": "patient_breakout_ask_usd", "price": 42.50})
    assert st_at == 200 and at_res["ok"] is True and at_res["applied_price_usd"] == 42.50
    df_i = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    row_1 = df_i[df_i["SKU"] == "3000001"].iloc[0]
    assert row_1["Rec_Sale_Price"] == "42.50"
    hist = vs.get_valuation_history("3000001")
    assert any(h.get("source") == "v2_tier:patient_breakout_ask_usd" for h in hist)

    # 2. Portfolio floor summary, quotas, ai-budget, active-market
    st_pf, pf_res = req("GET", "/api/valuation/v2/portfolio-floor-summary?marketplace=ebay&include_per_sku=1")
    assert st_pf == 200 and pf_res["ok"] is True and pf_res["summary"]["for_sale_count"] == 2
    st_q, q_res = req("GET", "/api/valuation/v2/quotas")
    assert st_q == 200 and "ebay_browse" in q_res and "compsniper" in q_res and "compsapi" in q_res
    st_ab, ab_res = req("GET", "/api/valuation/ai-budget")
    assert st_ab == 200 and "daily_cap_usd" in ab_res and "monthly_cap_usd" in ab_res
    st_am, am_res = req("GET", "/api/valuation/active-market/3000001")
    assert st_am == 200 and "str_pct" in am_res and "liquidity_tier" in am_res

    # 3. Thesaurus status / overrides / refresh
    st_to, to_res = req("POST", "/api/valuation/thesaurus/overrides", {"players": {"Aaron Judge": {"sport": "MLB", "position_group": "HITTER", "career_stage": "VETERAN", "liquid_anchor_usd": 25.0}}})
    assert st_to == 200 and "Aaron Judge" in to_res["overrides"]["players"]
    st_tr, tr_res = req("POST", "/api/valuation/thesaurus/refresh", {})
    assert st_tr == 200 and tr_res["clusters_written"] >= 1
    st_ts, ts_res = req("GET", "/api/valuation/thesaurus/status?player=Aaron%20Judge")
    assert st_ts == 200 and ts_res["clusters_count"] >= 1 and ts_res["overrides_count"] == 1

    # 4. SlabSquatch ingest (.xlsx + raw HTML), scan + pending_<slug>.json, log, RSS
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Subset", "Est Print Run", "Hobby"])
    ws.append(["Gold Foil", "1500", "1:18"])
    buf = io.BytesIO()
    wb.save(buf)
    b64_xlsx = base64.b64encode(buf.getvalue()).decode("ascii")

    st_si, si_res = req("POST", "/api/pack-odds/slabsquatch-ingest", {"filename": "2026_Topps_SlabSquatch.xlsx", "set_name": "2026 Topps Baseball", "content_base64": b64_xlsx})
    assert st_si == 200 and si_res["ok"] is True and si_res["subsets_updated"] >= 1

    st_html, html_res = req("POST", "/api/pack-odds/slabsquatch-ingest", {"raw_text": "<p>Base Foil Filagree- ~820 ea</p>", "set_name": "2026 Topps Chrome"})
    assert st_html == 200 and html_res["ok"] is True

    # Seed pending stub and scan
    (sq_dir / "pending_2026_bowman.json").write_text(
        json.dumps({
            "set_name": "2026 Bowman Baseball",
            "post_title": "2026 Bowman Print Runs",
            "post_url": "https://slabsquatch.substack.com/p/2026-bowman",
            "detected_links": ["https://slabsquatch.substack.com/p/2026-bowman"],
            "received_at": "2026-12-10T00:00:00Z",
        }),
        encoding="utf-8",
    )
    st_sc, sc_res = req("POST", "/api/pack-odds/slabsquatch-scan", {"include_gdrive": False})
    assert st_sc == 200 and sc_res["success"] is True

    st_lg, lg_res = req("GET", "/api/pack-odds/slabsquatch-log?limit=10")
    assert st_lg == 200 and lg_res["count"] >= 2
    assert lg_res["unresolved_pending_count"] == 1
    assert lg_res["pending_stubs"][0]["post_url"] == "https://slabsquatch.substack.com/p/2026-bowman"

    st_rss, rss_res = req("POST", "/api/pack-odds/slabsquatch-rss", {})
    assert st_rss == 200 and rss_res["ok"] is True and len(rss_res["entries"]) == 1


def test_v030_vault_compsniper_compsapi_and_settings_backup_zero_secret_leakage(isolated_v030_server):
    req = isolated_v030_server["req"]

    # Configure all 6 sensitive keys in isolated test vault
    secret_pairs = {
        "GEMINI_API_KEY": "AIzaSecretV030Gemini999",
        "COMPSNIPER_API_KEY": "csniper_secret_v030_888",
        "COMPSAPI_API_KEY": "compsapi_secret_v030_777",
        "CARDSIGHT_API_KEY": "cardsight_secret_v030_666",
        "EBAY_CLIENT_ID": "ebay_client_id_v030_555",
        "EBAY_CLIENT_SECRET": "ebay_client_sec_v030_444",
    }
    for k, v in secret_pairs.items():
        st_s, s_res = req("POST", "/api/security/secrets", {"provider": k, "value": v})
        assert st_s == 200 and s_res["providers"][k]["configured"] is True
        assert v not in json.dumps(s_res)

    st_st, st_res = req("GET", "/api/security/secrets/status")
    assert st_st == 200
    for k, v in secret_pairs.items():
        assert st_res["providers"][k]["configured"] is True
        assert v not in json.dumps(st_res)

    # Save v2 policy + thesaurus overrides, then snapshot, mutate, export, diff & restore
    pp.save_pricing_policy({
        "valuation_v2": {"ai_escalation_min_usd": 7.25, "default_ai_model": "gemini-4-neon"},
        "slabsquatch_automation": {"pending_reminder_hours": 24.0},
    })
    pt.save_player_thesaurus_overrides({
        "players": {"Shohei Ohtani": {"sport": "MLB", "position_group": "HITTER", "career_stage": "VETERAN", "liquid_anchor_usd": 45.0}}
    })

    snap = sb.create_snapshot(reason="v030_backup_test")
    snap_txt = Path(snap["path"]).read_text(encoding="utf-8")
    exported_txt = json.dumps(sb.export_snapshot("current"))

    for raw_sec in secret_pairs.values():
        assert raw_sec not in snap_txt
        assert raw_sec not in exported_txt

    snap_obj = json.loads(snap_txt)
    assert snap_obj["sections"]["pricing_policy"]["valuation_v2"]["ai_escalation_min_usd"] == 7.25
    assert snap_obj["sections"]["pricing_policy"]["slabsquatch_automation"]["pending_reminder_hours"] == 24.0
    assert "Shohei Ohtani" in snap_obj["sections"]["player_thesaurus_overrides"]["players"]

    # Mutate both and restore snapshot
    pp.save_pricing_policy({"valuation_v2": {"ai_escalation_min_usd": 12.00}})
    pt.save_player_thesaurus_overrides({"players": {}})
    rest = sb.restore_snapshot(snap["snapshot_id"])
    assert rest["success"] is True
    assert "pricing_policy" in rest["restored_sections"]
    assert "player_thesaurus_overrides" in rest["restored_sections"]
    assert pp.load_pricing_policy()["valuation_v2"]["ai_escalation_min_usd"] == 7.25
    assert "Shohei Ohtani" in pt.load_player_thesaurus_overrides()["players"]
