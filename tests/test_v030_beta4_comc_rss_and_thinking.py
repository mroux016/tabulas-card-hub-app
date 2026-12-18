from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
import urllib.error
import urllib.request

import pytest

import cli
import Core.comc_rss_engine as comc
import Core.config as cfg
import Core.maintenance_scheduler as ms
import Core.pricing_policy as pp
import Core.secret_vault as sv
import Core.settings_backup as sb
import Core.valuation_ai_pipeline as ai_pipe
import Core.valuation_engine as ve
import Core.valuation_store as vs
import launch_tabulas_hub as hub


F1_RSS_BATCH_1 = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>COMC - 2026 Topps Chrome Formula 1 - [Base]</title>
    <ttl>60</ttl>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #1 - F1 Drivers - Max Verstappen</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/1/F1_Drivers_-_Max_Verstappen/30001</link>
      <description>&lt;p&gt;Sale Price: $5.99&lt;br/&gt;Qty: 2&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #12 - Grand Prix Driver of the Day - Kimi Antonelli</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/12/Kimi_Antonelli/30012</link>
      <description>&lt;p&gt;Sale Price: $11.36&lt;br/&gt;Qty: 1&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #12 - Grand Prix Driver of the Day - Kimi Antonelli [EX to NM]</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/12/Kimi_Antonelli/30012/Ungraded/COMC/EX-NM</link>
      <description>&lt;p&gt;Sale Price: $4.50&lt;br/&gt;Qty: 1&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #44 - F1 Duos - George Russell, Kimi Antonelli</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/44/George_Russell_Kimi_Antonelli/30044</link>
      <description>&lt;p&gt;Sale Price: $2.50&lt;br/&gt;Qty: 4&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #3 - F1 Drivers - Nico Hulkenberg</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/3/Nico_Hulkenberg/30003</link>
      <description>&lt;p&gt;Sale Price: $0.95&lt;br/&gt;Qty: 7&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #4 - F1 Drivers - Lance Stroll</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/4/Lance_Stroll/30004</link>
      <description>&lt;p&gt;Sale Price: $0.85&lt;br/&gt;Qty: 9&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #5 - F1 Drivers - Pierre Gasly</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/5/Pierre_Gasly/30005</link>
      <description>&lt;p&gt;Sale Price: $1.00&lt;br/&gt;Qty: 5&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #6 - F1 Drivers - Esteban Ocon</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/6/Esteban_Ocon/30006</link>
      <description>&lt;p&gt;Sale Price: $0.90&lt;br/&gt;Qty: 6&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #7 - F1 Drivers - Yuki Tsunoda</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/7/Yuki_Tsunoda/30007</link>
      <description>&lt;p&gt;Sale Price: $1.10&lt;br/&gt;Qty: 4&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #8 - F1 Drivers - Alex Albon</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/8/Alex_Albon/30008</link>
      <description>&lt;p&gt;Sale Price: $1.05&lt;br/&gt;Qty: 5&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #9 - F1 Drivers - Carlos Sainz</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/9/Carlos_Sainz/30009</link>
      <description>&lt;p&gt;Sale Price: $1.25&lt;br/&gt;Qty: 6&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #10 - F1 Drivers - Valtteri Bottas</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/10/Valtteri_Bottas/30010</link>
      <description>&lt;p&gt;Sale Price: $0.95&lt;br/&gt;Qty: 8&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #11 - F1 Drivers - Kevin Magnussen</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/11/Kevin_Magnussen/30011</link>
      <description>&lt;p&gt;Sale Price: $0.80&lt;br/&gt;Qty: 10&lt;/p&gt;</description>
    </item>
  </channel>
</rss>
"""

F1_RSS_BATCH_2_ROLLING = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>COMC - 2026 Topps Chrome Formula 1 - [Base]</title>
    <ttl>60</ttl>
    <item>
      <title>2026 Topps Chrome Formula 1 - [Base] #16 - F1 Drivers - Charles Leclerc</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base/16/Charles_Leclerc/30016</link>
      <description>&lt;p&gt;Sale Price: $2.25&lt;br/&gt;Qty: 3&lt;/p&gt;</description>
    </item>
  </channel>
</rss>
"""

AG_RELIC_AND_SLAB_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>COMC - 2026 Topps Allen &amp; Ginter - Mini Framed Relics</title>
    <ttl>60</ttl>
    <item>
      <title>2026 Topps Allen &amp; Ginter - Mini Framed Relics #FMR-RR - Ronald Acuna Jr.</title>
      <link>https://www.comc.com/Cards/Baseball/2026/Topps_Allen_Ginter_-_Mini_Framed_Relics/FMR-RR/Ronald_Acuna_Jr/40001</link>
      <description>&lt;p&gt;Sale Price: $4.50&lt;br/&gt;Qty: 2&lt;/p&gt;</description>
    </item>
    <item>
      <title>2026 Topps Allen &amp; Ginter - [Base] #1 Aaron Judge [PSA 10]</title>
      <link>https://www.comc.com/Cards/Baseball/2026/Topps_Allen_Ginter_-_Base/1/Aaron_Judge/40002/Graded/PSA/10</link>
      <description>&lt;p&gt;Sale Price: $25.00&lt;br/&gt;Qty: 1&lt;/p&gt;</description>
    </item>
  </channel>
</rss>
"""


@pytest.fixture()
def isolated_comc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    data = base / "Data"
    settings_dir = data / "Settings"
    backup_dir = data / "Backups" / "Settings"
    cache_sys = base / "Cache" / "System"
    vault_dir = tmp_path / "Vault"
    for p in (settings_dir, backup_dir, cache_sys, vault_dir, data / "Inventory_Management", data / "Checklists_and_Resources"):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(tmp_path / "SetLib"))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(tmp_path / "Archive"))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    monkeypatch.setattr(cfg, "BASE_DIR", base)
    monkeypatch.setattr(cfg, "DATA_DIR", data)
    monkeypatch.setattr(cfg, "SETTINGS_DIR", settings_dir)
    monkeypatch.setattr(cfg, "SETTINGS_BACKUP_DIR", backup_dir)
    monkeypatch.setattr(cfg, "CACHE_DIR", base / "Cache")
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "SCRAPER_SETTINGS_FILE", cache_sys / "scraper_settings.json")
    monkeypatch.setattr(cfg, "COMPUTE_SETTINGS_FILE", cache_sys / "compute_settings.json")
    monkeypatch.setattr(cfg, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cfg, "MAINTENANCE_SCHEDULE_FILE", data / "maintenance_schedule.json")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)

    db_path = cache_sys / "valuation_cache.sqlite3"
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    return {"base": base, "data": data, "db_path": db_path, "backup_dir": backup_dir}


def test_comc_url_normalization_and_no_network_guard(isolated_comc_env):
    u1 = comc.normalize_comc_rss_url("https://www.comc.com/Search.aspx?SportID=4&Year=2026&SetPath=Topps_Chrome_Formula_1_-_Base&Sort=r")
    assert u1.startswith("https://www.comc.com/SearchFeed?")
    assert "PageSize=100" in u1
    assert "SportID=4" in u1 and "Year=2026" in u1

    u2 = comc.normalize_comc_rss_url("https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base")
    assert u2.startswith("https://www.comc.com/SearchFeed?")
    assert "SportID=" not in u2
    assert "ParentSetPath=Racing%2F2026%2FTopps_Chrome_Formula_1" in u2
    assert "PageSize=100" in u2

    feed = comc.add_or_update_comc_rss_feed(u2, db_path=isolated_comc_env["db_path"])
    blocked = comc.sync_comc_rss_feed(feed["feed_id"], force=True, transport=None, db_path=isolated_comc_env["db_path"])
    assert blocked["ok"] is False and blocked["reason"] == "isolated_no_network"


def test_comc_shipping_backout_condition_split_and_rolling_upsert(isolated_comc_env):
    db_path = isolated_comc_env["db_path"]

    parsed_f1 = comc.parse_comc_rss_xml(F1_RSS_BATCH_1)
    assert parsed_f1["ttl_minutes"] == 60
    by_key = {it["floor_key"]: it for it in parsed_f1["items"]}

    # Standard raw $0.50 back-out: Antonelli $11.36 -> $10.86; Verstappen $5.99 -> $5.49
    ant_nm = by_key[comc.make_comc_floor_key("2026 Topps Chrome Formula 1", "Base", "12", "RAW_NM_MT")]
    assert ant_nm["player"] == "Kimi Antonelli"
    assert ant_nm["shipping_deduction_usd"] == 0.50
    assert ant_nm["net_floor_usd"] == 10.86
    assert ant_nm["qty"] == 1

    # EX-NM split stays in RAW_EX_NM and NEVER overwrites RAW_NM_MT
    ant_ex = by_key[comc.make_comc_floor_key("2026 Topps Chrome Formula 1", "Base", "12", "RAW_EX_NM")]
    assert ant_ex["net_floor_usd"] == 4.00
    assert ant_nm["net_floor_usd"] == 10.86

    ver_nm = by_key[comc.make_comc_floor_key("2026 Topps Chrome Formula 1", "Base", "1", "RAW_NM_MT")]
    assert ver_nm["player"] == "Max Verstappen"
    assert ver_nm["net_floor_usd"] == 5.49

    duo_nm = by_key[comc.make_comc_floor_key("2026 Topps Chrome Formula 1", "Base", "44", "RAW_NM_MT")]
    assert duo_nm["player"] == "George Russell, Kimi Antonelli"

    # Relic ($1.00 back-out) & Graded Slab ($2.00 back-out)
    parsed_ag = comc.parse_comc_rss_xml(AG_RELIC_AND_SLAB_RSS)
    ag_by_key = {it["floor_key"]: it for it in parsed_ag["items"]}
    relic_it = ag_by_key[comc.make_comc_floor_key("2026 Topps Allen & Ginter", "Mini Framed Relics", "FMR-RR", "RAW_NM_MT")]
    assert relic_it["item_class"] == "thick_relic_jumbo"
    assert relic_it["shipping_deduction_usd"] == 1.00
    assert relic_it["net_floor_usd"] == 3.50

    slab_it = ag_by_key[comc.make_comc_floor_key("2026 Topps Allen & Ginter", "Base", "1", "GRADED")]
    assert slab_it["item_class"] == "graded_slab"
    assert slab_it["shipping_deduction_usd"] == 2.00
    assert slab_it["net_floor_usd"] == 23.00

    # Sync batch 1, verify TTL cooldown blocks immediate re-sync, then force-sync rolling batch 2
    t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    feed = comc.add_or_update_comc_rss_feed(
        "https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base",
        set_name="2026 Topps Chrome Formula 1",
        db_path=db_path,
        now=t0,
    )
    r1 = comc.sync_comc_rss_feed(feed["feed_id"], transport=lambda _r: {"status_code": 200, "text": F1_RSS_BATCH_1}, db_path=db_path, now=t0)
    assert r1["ok"] is True and r1["upserted"] == 13

    r_ttl = comc.sync_comc_rss_feed(feed["feed_id"], transport=lambda _r: {"status_code": 200, "text": F1_RSS_BATCH_2_ROLLING}, db_path=db_path, now=t0 + timedelta(minutes=15))
    assert r_ttl["skipped"] is True and r_ttl["reason"] == "ttl_cooldown_active"

    r2 = comc.sync_comc_rss_feed(feed["feed_id"], force=True, transport=lambda _r: {"status_code": 200, "text": F1_RSS_BATCH_2_ROLLING}, db_path=db_path, now=t0 + timedelta(minutes=16))
    assert r2["ok"] is True and r2["upserted"] == 1

    # Earlier cards preserved after rolling sync!
    clean_ant = comc.lookup_comc_card_floor({"Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card_Number": "12", "Player": "Kimi Antonelli", "Est_PSA": "9"}, db_path=db_path, now=t0)
    poor_ant = comc.lookup_comc_card_floor({"Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card_Number": "12", "Player": "Kimi Antonelli", "Est_PSA": "5.5"}, db_path=db_path, now=t0)
    lec = comc.lookup_comc_card_floor({"Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card_Number": "16", "Player": "Charles Leclerc"}, db_path=db_path, now=t0)
    assert clean_ant is not None and clean_ant["condition_bucket"] == "RAW_NM_MT" and clean_ant["net_floor_usd"] == 10.86
    assert poor_ant is not None and poor_ant["condition_bucket"] == "RAW_EX_NM" and poor_ant["net_floor_usd"] == 4.00
    assert lec is not None and lec["net_floor_usd"] == 1.75


def test_empirical_play_idx_level2_ebay_gate_and_ask_premium_flag(isolated_comc_env):
    db_path = isolated_comc_env["db_path"]
    t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    comc.ingest_comc_rss_file(F1_RSS_BATCH_1, db_path=db_path, now=t0)

    cal = comc.compute_comc_set_calibration("2026 Topps Chrome Formula 1", "Base", db_path=db_path, now=t0)
    assert cal["active"] is True and cal["sample_count"] >= 10
    assert cal["player_index_by_card_num"]["12"] == 8.0  # Kimi Antonelli clamped at 8.0x
    assert cal["player_index_by_card_num"]["1"] > 4.0   # Max Verstappen > 4x

    # Uncomped Antonelli vs Stroll Gold /50 parallel: empirical Play_idx scales Antonelli well above Stroll
    ant_par = ve.price_single_card(
        {"SKU": "F1-ANT-50", "Set": "2026 Topps Chrome Formula 1", "Subset": "Gold Refractor", "Card_Number": "12", "Player": "Kimi Antonelli", "Print_Run": "/50"},
        offline_only=True,
        db_path=db_path,
        reference_now=t0,
    )
    str_par = ve.price_single_card(
        {"SKU": "F1-STR-50", "Set": "2026 Topps Chrome Formula 1", "Subset": "Gold Refractor", "Card_Number": "4", "Player": "Lance Stroll", "Print_Run": "/50"},
        offline_only=True,
        db_path=db_path,
        reference_now=t0,
    )
    assert ant_par["v2_valuation"]["internal_valuation"]["comc_calibrated"] is True
    assert ant_par["ival_usd"] > str_par["ival_usd"] * 2.5

    # Level-2 verification gate: batch fast-path skips eBay on sub-$4 high-qty common (#3 Hulkenberg $0.45 qty 7),
    # while ALWAYS verifying Antonelli (#12 $10.86) and Verstappen (#1 $5.49) and flagging comc_ask_premium when sold < ask/1.5
    seen_tier1_skus: list[str] = []

    def mock_net_transport(req: dict):
        if req.get("source") == "130point":
            card = req.get("card") or {}
            sku = str(card.get("SKU") or "")
            seen_tier1_skus.append(sku)
            if sku == "F1-ANT-BASE":
                return [
                    {"title": "2026 Topps Chrome Formula 1 #12 Kimi Antonelli", "item_price": 4.00, "sale_date": "2026-12-10"},
                    {"title": "2026 Topps Chrome Formula 1 #12 Kimi Antonelli", "item_price": 4.50, "sale_date": "2026-12-12"},
                ]
            if sku == "F1-VER-BASE":
                return [
                    {"title": "2026 Topps Chrome Formula 1 #1 Max Verstappen", "item_price": 5.00, "sale_date": "2026-12-11"},
                ]
        return []

    batch_res = ve.price_card_batch(
        [
            {"SKU": "F1-HULK-BASE", "Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card_Number": "3", "Player": "Nico Hulkenberg"},
            {"SKU": "F1-ANT-BASE", "Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card_Number": "12", "Player": "Kimi Antonelli"},
            {"SKU": "F1-VER-BASE", "Set": "2026 Topps Chrome Formula 1", "Subset": "Base", "Card_Number": "1", "Player": "Max Verstappen"},
        ],
        force_refresh=True,
        comc_fast_path=True,
        transport=mock_net_transport,
        db_path=db_path,
    )
    by_sku = batch_res["results_by_sku"]
    assert "F1-HULK-BASE" not in seen_tier1_skus
    assert "F1-ANT-BASE" in seen_tier1_skus
    assert "F1-VER-BASE" in seen_tier1_skus
    assert by_sku["F1-HULK-BASE"]["comc_fast_path_used"] is True
    assert "comc_ask_premium" in by_sku["F1-ANT-BASE"]["audit_flags"]
    assert 4.00 <= by_sku["F1-ANT-BASE"]["Raw_Price"] <= 4.50  # Sold comps govern FMV over $10.86 COMC ask


def test_low_thinking_and_hydrogen_medium_default(isolated_comc_env):
    assert "low" in ai_pipe.VALID_THINKING_LEVELS
    assert "minimal" not in ai_pipe.VALID_THINKING_LEVELS

    pol = pp.load_pricing_policy()
    assert pol["valuation_v2"]["default_ai_model"] == "gemini-4-hydrogen"
    assert pol["valuation_v2"]["default_thinking_level"] == "medium"

    ok_low, err_low = pp.validate_pricing_policy_updates({"valuation_v2": {"default_thinking_level": "low"}})
    assert ok_low is True and err_low is None
    ok_min, _ = pp.validate_pricing_policy_updates({"valuation_v2": {"default_thinking_level": "minimal"}})
    assert ok_min is False

    sv.set_secret("GEMINI_API_KEY", "AIzaMockSecretForBeta4Tests")
    captured_levels: list[str] = []

    def mock_ai(req: dict):
        captured_levels.append(req["json"]["generation_config"]["thinking_level"])
        return {
            "id": "int_b4_1",
            "usage": {"total_input_tokens": 4500, "total_cached_tokens": 4000, "total_output_tokens": 100},
            "output_text": json.dumps({
                "disambiguation_confidence": "HIGH",
                "card_role": "Veteran",
                "auto_type": "None",
                "relic_tier": "None",
                "disambiguated_subset": "Base",
                "disambiguated_print_run": 0,
                "stale_warning": False,
                "sell_through_rate_pct": 50.0,
                "pop_dilution_risk": "LOW",
                "sold_low_usd": 4.0,
                "sold_median_usd": 5.0,
                "sold_high_usd": 6.0,
                "active_floor_usd": 5.5,
                "active_median_usd": 6.0,
                "active_high_usd": 7.0,
                "quick_liquidation_usd": 4.5,
                "market_clearing_bin_obo_usd": 5.99,
                "patient_breakout_ask_usd": 7.5,
                "needs_neon_review": False,
                "accepted_comp_urls": [],
                "rejected_comp_reasons": [],
                "comp_audit_notes": "OK",
            }),
        }

    card = {"SKU": "T-1", "Set": "2026 Topps", "Subset": "Base", "Card_Number": "1", "Player": "Aaron Judge"}
    res_def = ai_pipe.run_valuation_ai_pipeline(card, model_id="gemini-4-hydrogen", bypass_gate=True, transport=mock_ai, db_path=isolated_comc_env["db_path"])
    assert res_def["thinking_level"] == "medium"
    res_low = ai_pipe.run_valuation_ai_pipeline(card, model_id="gemini-4-hydrogen", thinking_level="low", bypass_gate=True, transport=mock_ai, db_path=isolated_comc_env["db_path"])
    assert res_low["thinking_level"] == "low"
    res_neon_5 = ai_pipe.run_valuation_ai_pipeline({**card, "Print_Run": "/5"}, model_id="gemini-4-neon", bypass_gate=True, transport=mock_ai, db_path=isolated_comc_env["db_path"])
    assert res_neon_5["thinking_level"] == "xhigh"
    assert captured_levels == ["medium", "low", "xhigh"]

    with pytest.raises(ValueError):
        ai_pipe.run_valuation_ai_pipeline(card, model_id="gemini-4-hydrogen", thinking_level="minimal", bypass_gate=True, transport=mock_ai, db_path=isolated_comc_env["db_path"])


def test_rest_routes_worker_scheduler_and_backup_roundtrip(isolated_comc_env, monkeypatch: pytest.MonkeyPatch):
    assert "comc_rss_sync" in cli.JOB_TYPE_ICON_MAP
    assert "comc_rss_sync" not in cli.TCDB_RATE_LIMITED_JOB_TYPES
    assert "comc_rss_sync" in ms.TASK_DEFINITIONS

    monkeypatch.setattr(hub, "_DEFAULT_COMC_RSS_TRANSPORT", lambda _req: {"status_code": 200, "text": F1_RSS_BATCH_1})

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    def req(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            return he.code, json.loads(he.read().decode("utf-8"))

    try:
        st, add_res = req("POST", "/api/valuation/comc-feeds", {"url": "https://www.comc.com/Cards/Racing/2026/Topps_Chrome_Formula_1_-_Base"})
        assert st == 200 and add_res["ok"] is True, f"got {st}: {add_res}"
        fid = add_res["feed"]["feed_id"]

        st_s, sync_res = req("POST", "/api/valuation/comc-feeds/sync", {"force": True})
        assert st_s == 200 and sync_res["feeds_synced"] == 1 and sync_res["total_upserted"] == 13

        st_u, up_res = req("POST", "/api/valuation/comc-feeds/upload", {"filename": "ag.rss", "xml": AG_RELIC_AND_SLAB_RSS})
        assert st_u == 200 and up_res["upserted"] == 2

        st_sum, sum_res = req("GET", "/api/valuation/comc-floors/summary")
        assert st_sum == 200 and sum_res["total_cards_cached"] == 15

        # Settings backup & restore preserves comc_rss policy & comc_rss_feeds
        snap = sb.create_snapshot(reason="comc_backup_test", backup_dir=isolated_comc_env["backup_dir"])
        assert snap["created"] is True
        st_del, del_res = req("DELETE", f"/api/valuation/comc-feeds/{fid}")
        assert st_del == 200 and del_res["deleted"] is True and len(del_res["feeds"]) == 0

        rest = sb.restore_snapshot(snap["snapshot_id"], backup_dir=isolated_comc_env["backup_dir"])
        assert rest["success"] is True and "comc_rss_feeds" in rest["restored_sections"]
        assert len(comc.list_comc_rss_feeds(db_path=isolated_comc_env["db_path"])) == 1
    finally:
        server.shutdown()
        server.server_close()
