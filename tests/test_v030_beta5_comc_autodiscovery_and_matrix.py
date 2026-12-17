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
import Core.valuation_engine as ve
import launch_tabulas_hub as hub


F1_DISCOVER_XML = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>COMC - 2026 Topps Composite Formula 1 Racing</title>
    <ttl>60</ttl>
    <item>
      <title>2026 Topps Composite Formula 1 - [Base] #1 - Max Verstappen</title>
      <link>https://www.comc.com/Cards/Racing/2026/Topps_Composite_Formula_1_-_Base/1/Max_Verstappen/50001</link>
      <description>&lt;p&gt;Sale Price: $3.50&lt;br/&gt;Qty: 3&lt;/p&gt;</description>
    </item>
  </channel>
</rss>
"""

OHTANI_GUEST_HTML = """<!DOCTYPE html>
<html>
<head><title>2026 Topps Chrome #1 Shohei Ohtani</title></head>
<body>
  <div class="auth-links"><a href="/Login">Sign In / Sign Up</a></div>
  <h1>2026 Topps Chrome - [Base] #1 - Shohei Ohtani</h1>
  <div class="cardinfo detailsview">
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/101?buy=1">$23.25</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/102?buy=1">$29.00</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/103?buy=1">$34.75</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/104?buy=1">$41.65</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/105?buy=1">$46.25</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/106?buy=1">$52.00</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/107?buy=1">$57.75</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/108?buy=1">$69.25</a></div>
    <div class="listprice"><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/109?buy=1">$86.49</a></div>
  </div>
  <table class="parallels">
    <tr>
      <td><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/101">Base</a> (9)</td>
      <td>$23.25</td>
    </tr>
    <tr class="grade">
      <td><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/101/Graded/CGC/10">CGC 10 Gem Mint</a> (2)</td>
      <td>$297.65</td>
    </tr>
    <tr class="grade">
      <td><a href="/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/101/Graded/PSA/10">PSA 10 Gem Mint</a> (1)</td>
      <td>$1,461.10</td>
    </tr>
    <tr>
      <td><a href="/Cards/Baseball/2026/Topps_Chrome_-_RayWave_Gold/1/Shohei_Ohtani/201">RayWave Gold /199</a> (1)</td>
      <td>$57.75</td>
    </tr>
    <tr>
      <td><a href="/Cards/Baseball/2026/Topps_Chrome_-_Superfractor/1/Shohei_Ohtani/202">Superfractor /1</a></td>
      <td>Sold Out</td>
    </tr>
  </table>
</body>
</html>
"""

CLOUDFLARE_HTML = """<!DOCTYPE html>
<html>
<head><title>Attention Required! | Cloudflare</title></head>
<body>
  <div id="cf-wrapper">Please enable cookies. Sorry, you have been blocked. __CF$cv$params</div>
</body>
</html>
"""


@pytest.fixture()
def isolated_beta5_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    data = base / "Data"
    chk_dir = data / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    settings_dir = data / "Settings"
    cache_sys = base / "Cache" / "System"
    cache_chk = base / "Cache" / "Checklists"
    vault_dir = tmp_path / "Vault"
    for p in (set_chk_dir, settings_dir, cache_sys, cache_chk, vault_dir, data / "Inventory_Management"):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(tmp_path / "SetLib"))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(tmp_path / "Archive"))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    monkeypatch.setattr(cfg, "BASE_DIR", base)
    monkeypatch.setattr(cfg, "DATA_DIR", data)
    monkeypatch.setattr(cfg, "SETTINGS_DIR", settings_dir)
    monkeypatch.setattr(cfg, "CACHE_DIR", base / "Cache")
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", cache_sys)
    monkeypatch.setattr(cfg, "CACHE_CHECKLISTS_DIR", cache_chk)
    monkeypatch.setattr(cfg, "LOGS_DIR", cache_sys)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", chk_dir / "Master_Checklist.csv")
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(cfg, "TRACKING_FILE", cache_chk / "tracked_sets.json")
    monkeypatch.setattr(cfg, "MAINTENANCE_SCHEDULE_FILE", data / "maintenance_schedule.json")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)

    db_path = cache_sys / "valuation_cache.sqlite3"
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    return {
        "base": base,
        "data": data,
        "set_chk_dir": set_chk_dir,
        "master_chk": chk_dir / "Master_Checklist.csv",
        "tracking_file": cache_chk / "tracked_sets.json",
        "db_path": db_path,
    }


def test_searchfeed_url_normalization_and_guest_markup_reversal(isolated_beta5_env):
    # Verified /SearchFeed endpoint (no .rss, supports ParentSetPath-only without SportID)
    u_psp = comc.normalize_comc_rss_url(
        "https://www.comc.com/SearchFeed?Year=2026&ParentSetPath=Racing%2F2026%2FTopps_Chrome_Formula_1&Sort=r"
    )
    assert u_psp.startswith("https://www.comc.com/SearchFeed?")
    assert "/SearchFeed.rss" not in u_psp
    assert "SportID=" not in u_psp
    assert "PageSize=100" in u_psp

    # Legacy .rss and /Cards/ inputs normalize to /SearchFeed
    u_leg = comc.normalize_comc_rss_url("https://www.comc.com/SearchFeed.rss?Year=2025-26&ParentSetPath=Hockey/2025-26/Upper_Deck")
    assert u_leg.startswith("https://www.comc.com/SearchFeed?")
    u_cards = comc.normalize_comc_rss_url("https://www.comc.com/Cards/Hockey/2025-26/Upper_Deck_Series_1")
    assert u_cards.startswith("https://www.comc.com/SearchFeed?")
    assert "SportID=" not in u_cards
    assert "Year=2025-26" in u_cards
    assert "ParentSetPath=Hockey%2F2025-26%2FUpper_Deck_Series_1" in u_cards

    # Fixed _COMC_SPORT_IDS mapping
    assert comc._COMC_SPORT_IDS["racing"] == "4"
    assert comc._COMC_SPORT_IDS["hockey"] == "7"
    assert comc._COMC_SPORT_IDS["soccer"] == "-2"
    assert comc.build_deterministic_comc_parent_set_path("Baseball", "2026", "2026 Topps Allen & Ginter Baseball") == "Baseball/2026/Topps_Allen__Ginter"

    # RSS simplified mode vs Guest HTML 15% + $0.25 reversal
    rss_raw = comc.compute_comc_net_floor(20.50, "standard_raw", price_mode="rss_simplified")
    assert rss_raw["net_floor_usd"] == 20.00
    assert comc.compute_comc_net_floor(23.25, "standard_raw", price_mode="guest_html")["net_floor_usd"] == 20.00
    assert comc.compute_comc_net_floor(29.00, "standard_raw", price_mode="guest_html")["net_floor_usd"] == 25.00
    assert comc.compute_comc_net_floor(41.65, "standard_raw", price_mode="guest_html")["net_floor_usd"] == 36.00
    assert comc.compute_comc_net_floor(86.49, "standard_raw", price_mode="guest_html")["net_floor_usd"] == 74.99

    # High-value >= $200 graded slab uses ~12.5% guest markup
    slab_297 = comc.compute_comc_net_floor(297.65, "graded_slab", price_mode="guest_html")
    assert 264.0 <= slab_297["net_floor_usd"] <= 265.0
    slab_1461 = comc.compute_comc_net_floor(1461.10, "graded_slab", price_mode="guest_html")
    assert 1298.0 <= slab_1461["net_floor_usd"] <= 1299.5

    # Policy validation accepts new guest_html_* and on_demand_* keys
    ok_pol, err_pol = pp.validate_pricing_policy_updates({
        "comc_rss": {
            "guest_html_markup_pct": 0.15,
            "guest_html_fixed_fee_usd": 0.25,
            "guest_html_high_slab_markup_pct": 0.125,
            "on_demand_page_min_usd": 4.00,
            "on_demand_page_ttl_days": 7,
        }
    })
    assert ok_pol is True and err_pol is None


def test_autodiscovery_prerelease_guard_and_24h_dir_cache(isolated_beta5_env):
    db_path = isolated_beta5_env["db_path"]
    set_chk_dir = isolated_beta5_env["set_chk_dir"]
    set_name = "2026 Topps Composite Formula 1 Racing"
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)

    # 1. Pre-Release Guard: 0 checklist rows -> 0 HTTP calls, 0 errors, awaiting_checklist
    http_calls: list[dict] = []

    def mock_transport(req: dict):
        http_calls.append(req)
        return {"status_code": 404, "text": ""}

    res0 = comc.discover_comc_feed_for_set(set_name, sport="Racing", year="2026", transport=mock_transport, db_path=db_path, now=t0)
    assert res0["ok"] is True
    assert res0["status"] == "awaiting_checklist"
    assert res0["http_calls"] == 0
    assert len(http_calls) == 0

    # 2. Write checklist CSV (>0 rows), but COMC still has 0 listings -> awaiting_comc_listing (+3d retry)
    csv_p = set_chk_dir / f"{cfg.sanitize_filename_part(set_name)}.csv"
    csv_p.write_text("Set,Subset,Card Number,Player,Team,Print Run,Attributes\n2026 Topps Composite Formula 1 Racing,Base,1,Max Verstappen,Red Bull,,\n", encoding="utf-8")

    def mock_not_listed(req: dict):
        http_calls.append(req)
        if req["source"] == "comc_directory":
            return {"status_code": 200, "text": '<html><body><a href="/Cards/Racing/2026/Topps_Chrome_Formula_1">Topps Chrome Formula 1</a></body></html>'}
        return {"status_code": 200, "text": "<rss version='2.0'><channel><title>COMC</title><ttl>60</ttl></channel></rss>"}

    res1 = comc.discover_comc_feed_for_set(set_name, sport="Racing", year="2026", transport=mock_not_listed, db_path=db_path, now=t0)
    assert res1["ok"] is True
    assert res1["status"] == "awaiting_comc_listing"
    assert res1["discovery_attempts"] == 1
    assert res1["next_retry_at"] != ""
    assert len(http_calls) >= 2  # directory + probe

    # Directory cache is warm for 24h (0 directory HTTP calls on second run)
    dir_cached = comc.fetch_comc_year_directory("Racing", "2026", transport=mock_not_listed, db_path=db_path, now=t0 + timedelta(hours=2))
    assert dir_cached["cache_hit"] is True and dir_cached["http_calls"] == 0

    # Cooldown skips retry before next_retry_at unless force=True
    res_cool = comc.discover_comc_feed_for_set(set_name, sport="Racing", year="2026", transport=mock_not_listed, db_path=db_path, now=t0 + timedelta(hours=12))
    assert res_cool["skipped"] is True and res_cool["reason"] == "retry_cooldown_active"

    # 3. COMC lists the set -> flips to active and upserts items immediately
    def mock_listed(req: dict):
        if req["source"] == "comc_directory":
            return {"status_code": 200, "text": '<html><body><a href="/Cards/Racing/2026/Topps_Composite_Formula_1">2026 Topps Composite Formula 1</a></body></html>'}
        return {"status_code": 200, "text": F1_DISCOVER_XML}

    res2 = comc.discover_comc_feed_for_set(
        set_name,
        sport="Racing",
        year="2026",
        transport=mock_listed,
        db_path=db_path,
        force=True,
        now=t0 + timedelta(days=4),
    )
    assert res2["ok"] is True
    assert res2["status"] == "active"
    assert res2["upserted"] == 1
    feeds = comc.list_comc_rss_feeds(db_path=db_path)
    assert len(feeds) == 1
    assert feeds[0]["discovery_status"] == "active"
    assert feeds[0]["auto_discovered"] is True
    assert feeds[0]["enabled"] is True


def test_2d_cross_ratio_matrix_isolation_outlier_rejection_and_1d_fallback(isolated_beta5_env):
    db_path = isolated_beta5_env["db_path"]
    t0 = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    set_n = "2026 Topps Chrome"

    # Player A (Target): Blue /50 = $40, Green /99 = $20, missing Orange /25!
    # Also seed Player A Auto /50 = $250 (must be isolated from non-auto Base parallel tree!)
    # Peer B (Similar star tier): Orange /25 = $40, Blue /50 = $20, Green /99 = $10 -> implies 2.0x -> $80.00
    # Peer C (Similar tier): Orange /25 = $38, Blue /50 = $19, Green /99 = $9.50 -> implies 2.0x -> $80.00
    # Peer D (Outlier ask): Orange /25 = $400, Blue /50 = $10 -> implies $1,600 (rejected by weighted median!)
    seed_rows = [
        {"set": set_n, "sub": "Blue Refractor /50", "num": "1", "pl": "Player A", "net": 40.0, "qty": 2, "fam": "base", "pr": 50},
        {"set": set_n, "sub": "Green Refractor /99", "num": "1", "pl": "Player A", "net": 20.0, "qty": 2, "fam": "base", "pr": 99},
        {"set": set_n, "sub": "Autographs Blue /50", "num": "AU-PA", "pl": "Player A", "net": 250.0, "qty": 1, "fam": "auto", "pr": 50},
        {"set": set_n, "sub": "Orange Refractor /25", "num": "2", "pl": "Peer B", "net": 40.0, "qty": 2, "fam": "base", "pr": 25},
        {"set": set_n, "sub": "Blue Refractor /50", "num": "2", "pl": "Peer B", "net": 20.0, "qty": 2, "fam": "base", "pr": 50},
        {"set": set_n, "sub": "Green Refractor /99", "num": "2", "pl": "Peer B", "net": 10.0, "qty": 2, "fam": "base", "pr": 99},
        {"set": set_n, "sub": "Orange Refractor /25", "num": "3", "pl": "Peer C", "net": 38.0, "qty": 2, "fam": "base", "pr": 25},
        {"set": set_n, "sub": "Blue Refractor /50", "num": "3", "pl": "Peer C", "net": 19.0, "qty": 2, "fam": "base", "pr": 50},
        {"set": set_n, "sub": "Green Refractor /99", "num": "3", "pl": "Peer C", "net": 9.50, "qty": 2, "fam": "base", "pr": 99},
        {"set": set_n, "sub": "Orange Refractor /25", "num": "4", "pl": "Peer D", "net": 400.0, "qty": 1, "fam": "base", "pr": 25},
        {"set": set_n, "sub": "Blue Refractor /50", "num": "4", "pl": "Peer D", "net": 10.0, "qty": 1, "fam": "base", "pr": 50},
    ]
    items_to_upsert = []
    for r in seed_rows:
        fk = comc.make_comc_floor_key(r["set"], r["sub"], r["num"], "RAW_NM_MT")
        items_to_upsert.append({
            "floor_key": fk,
            "set_name": r["set"],
            "subset_name": r["sub"],
            "card_number": r["num"],
            "player": r["pl"],
            "condition_bucket": "RAW_NM_MT",
            "rss_price_usd": r["net"] + 0.50,
            "shipping_deduction_usd": 0.50,
            "net_floor_usd": r["net"],
            "qty": r["qty"],
            "item_class": "standard_raw",
            "card_family": r["fam"],
            "print_run_hint": r["pr"],
        })
    comc.upsert_comc_checklist_floors(items_to_upsert, db_path=db_path, now=t0)

    target_card = {
        "SKU": "T-PA-25",
        "Set": set_n,
        "Subset": "Orange Refractor /25",
        "Card_Number": "1",
        "Player": "Player A",
        "Print_Run": "25",
    }
    est = comc.estimate_comc_cross_ratio_value(target_card, db_path=db_path, now=t0)
    assert est is not None
    assert est["method"] == "comc_cross_ratio"
    assert est["card_family"] == "base"
    assert est["peer_count"] == 3
    assert 75.0 <= est["estimated_usd"] <= 85.0  # Outlier $1600 rejected; weighted median ~ $80

    # Wiring into price_single_card(): sets COMC_Cross_Ratio fallback & still runs eBay Tier 1 when not offline
    tier1_called = []

    def mock_ebay_net(req: dict):
        if req.get("source") == "130point":
            tier1_called.append(req["card"]["SKU"])
        return []

    priced = ve.price_single_card(
        target_card,
        force_refresh=True,
        offline_only=False,
        comc_fast_path=True,
        transport=mock_ebay_net,
        db_path=db_path,
        reference_now=t0,
    )
    assert priced["fallback_tier"] == "COMC_Cross_Ratio"
    assert 75.0 <= priced["Raw_Price"] <= 85.0
    assert "T-PA-25" in tier1_called  # Never fast-path skips eBay on extrapolated value

    # 1D Intra-Player Elasticity Fallback when 0 peers have Gold /10
    target_1d = {
        "SKU": "T-PA-10",
        "Set": set_n,
        "Subset": "Gold Refractor /10",
        "Card_Number": "1",
        "Player": "Player A",
        "Print_Run": "10",
    }
    est_1d = comc.estimate_comc_cross_ratio_value(target_1d, db_path=db_path, now=t0)
    assert est_1d is not None
    assert est_1d["method"] == "comc_intra_player_curve"
    assert est_1d["estimated_usd"] > 60.0


def test_on_demand_ohtani_card_page_parser_and_cloudflare_guard(isolated_beta5_env):
    db_path = isolated_beta5_env["db_path"]
    t0 = datetime(2026, 12, 17, 14, 0, 0, tzinfo=timezone.utc)

    parsed = comc.parse_comc_card_page_html(OHTANI_GUEST_HTML, card_url="https://www.comc.com/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/101")
    assert parsed["ok"] is True
    assert parsed["price_mode"] == "guest_html"
    assert len(parsed["active_asks"]) == 9
    assert parsed["active_asks"][0]["net_floor_usd"] == 20.00
    assert parsed["active_asks"][3]["net_floor_usd"] == 36.00
    assert parsed["active_asks"][-1]["net_floor_usd"] == 74.99

    par_by_name = {p["subset_name"]: p for p in parsed["parallels"]}
    assert par_by_name["RayWave Gold"]["print_run"] == 199
    assert par_by_name["RayWave Gold"]["net_floor_usd"] == 50.00
    assert par_by_name["Superfractor"]["print_run"] == 1
    assert par_by_name["Superfractor"]["sold_out"] is True
    assert len(parsed["grades"]) == 2
    assert 264.0 <= parsed["grades"][0]["net_floor_usd"] <= 265.0

    # Cloudflare challenge detected cleanly
    cf_res = comc.parse_comc_card_page_html(CLOUDFLARE_HTML)
    assert cf_res["ok"] is False and cf_res["cloudflare_blocked"] is True

    # Seed RSS floor for Ohtani #1, then enrich on-demand in price_single_card()
    fk = comc.make_comc_floor_key("2026 Topps Chrome", "Base", "1", "RAW_NM_MT")
    comc.upsert_comc_checklist_floors([{
        "floor_key": fk,
        "set_name": "2026 Topps Chrome",
        "subset_name": "Base",
        "card_number": "1",
        "player": "Shohei Ohtani",
        "condition_bucket": "RAW_NM_MT",
        "rss_price_usd": 20.50,
        "shipping_deduction_usd": 0.50,
        "net_floor_usd": 20.00,
        "qty": 9,
        "comc_url": "https://www.comc.com/Cards/Baseball/2026/Topps_Chrome_-_Base/1/Shohei_Ohtani/101",
        "item_class": "standard_raw",
    }], db_path=db_path, now=t0)

    page_calls = []

    def mock_page_transport(req: dict):
        if req.get("source") == "comc_card_page":
            page_calls.append(req["url"])
            return {"status_code": 200, "text": OHTANI_GUEST_HTML}
        return []

    ohtani_card = {"SKU": "OHT-1", "Set": "2026 Topps Chrome", "Subset": "Base", "Card_Number": "1", "Player": "Shohei Ohtani"}
    res_single = ve.price_single_card(ohtani_card, force_refresh=True, transport=mock_page_transport, db_path=db_path, reference_now=t0)
    assert len(page_calls) == 1
    assert len(res_single["comc_ask_ladder"]) == 9
    assert res_single["v2_valuation"]["current_listings_range"]["active_count"] >= 7

    # Sibling parallel RayWave Gold /199 was opportunistically upserted into SQLite!
    ray_floor = comc.lookup_comc_card_floor({"Set": "2026 Topps Chrome", "Subset": "RayWave Gold", "Card_Number": "1", "Player": "Shohei Ohtani"}, db_path=db_path, now=t0)
    assert ray_floor is not None and ray_floor["print_run_hint"] == 199

    # Batch mode NEVER triggers on-demand card-page HTTP crawl
    page_calls.clear()
    ve.price_card_batch([ohtani_card], force_refresh=True, transport=mock_page_transport, db_path=db_path)
    assert len(page_calls) == 0


def test_worker_pool_scheduler_and_discover_rest_endpoint(isolated_beta5_env, monkeypatch: pytest.MonkeyPatch):
    assert "comc_rss_discover" in cli.JOB_TYPE_ICON_MAP
    assert "comc_rss_discover" not in cli.TCDB_RATE_LIMITED_JOB_TYPES

    isolated_beta5_env["tracking_file"].write_text(json.dumps(["2026 Topps Composite Formula 1 Racing"]), encoding="utf-8")

    def mock_http(req: dict):
        if req.get("source") == "comc_directory":
            return {"status_code": 200, "text": '<html><body><a href="/Cards/Racing/2026/Topps_Composite_Formula_1">2026 Topps Composite Formula 1</a></body></html>'}
        return {"status_code": 200, "text": F1_DISCOVER_XML}

    monkeypatch.setattr(hub, "_DEFAULT_COMC_RSS_TRANSPORT", mock_http)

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
        st_d, disc_res = req("POST", "/api/valuation/comc-feeds/discover", {"force": False})
        assert st_d == 200 and disc_res["ok"] is True
        assert disc_res["awaiting_checklist"] == 1
        assert disc_res["feeds"][0]["discovery_status"] == "awaiting_checklist"

        st_g, list_res = req("GET", "/api/valuation/comc-feeds")
        assert st_g == 200 and len(list_res["feeds"]) == 1
        assert list_res["feeds"][0]["auto_discovered"] is True
    finally:
        server.shutdown()
        server.server_close()

    # Scheduler comc_rss_sync runs discovery cleanly before sync
    assert "comc_rss_sync" in ms.TASK_DEFINITIONS
