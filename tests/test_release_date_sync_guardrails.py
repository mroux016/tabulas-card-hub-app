import json
from pathlib import Path
from unittest import mock

import pandas as pd
import pytest

import Core.config as cfg
import Core.release_date_sync as rds
import Core.scraper_engine as se
import Core.tcdb_directory as td


def _seed_isolated_env(tmp_path: Path, monkeypatch, tracked: dict, directory_rows: list[dict], cart: list[dict] | None = None):
    cache_dir = tmp_path / "Cache" / "Checklists"
    data_dir = tmp_path / "Data" / "Checklists_and_Resources"
    cache_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    store_file = cache_dir / "set_release_dates.json"
    tracking_file = cache_dir / "tracked_sets.json"
    cart_file = cache_dir / "tcdb_set_cart.json"
    dir_file = data_dir / "TCDB_Set_Directory.csv"

    tracking_file.write_text(json.dumps(tracked, indent=2), encoding="utf-8")
    df = pd.DataFrame(directory_rows, columns=se.MASTER_DIRECTORY_COLUMNS)
    df.to_csv(dir_file, index=False, encoding="utf-8-sig")
    if cart is not None:
        cart_file.write_text(json.dumps(cart, indent=2), encoding="utf-8")

    monkeypatch.setattr(cfg, "SET_RELEASE_DATES_FILE", store_file)
    monkeypatch.setattr(cfg, "TRACKING_FILE", tracking_file)
    monkeypatch.setattr(cfg, "MASTER_DIRECTORY_CSV_FILE", dir_file)
    monkeypatch.setattr(cfg, "SET_CART_JSON_FILE", cart_file)
    monkeypatch.setattr(se, "TRACKING_FILE", tracking_file)
    monkeypatch.setattr(se, "MASTER_DIRECTORY_FILE", dir_file)
    monkeypatch.setattr(se, "SET_CART_FILE", cart_file)
    return {
        "store": store_file,
        "tracking": tracking_file,
        "cart": cart_file,
        "directory": dir_file,
    }


def _dir_row(sid: str, year: str, sport: str, set_name: str, mfg: str = "", cat: str = "Major Releases") -> dict:
    return {
        "SID": sid,
        "Year": year,
        "Era": year,
        "Sport": sport,
        "Set_Name": set_name,
        "Manufacturer": mfg,
        "Category": cat,
        "Release_Date": "",
        "Release_Status": "",
        "Image_Pct": "0%",
        "Folder_Name": set_name.replace(" ", "_"),
        "TCDB_URL": f"https://www.tcdb.com/ViewSet.cfm/sid/{sid}",
        "Last_Crawled": "2026-11-01",
    }


def test_is_on_demand_or_topps_now_patterns_and_explicit_types():
    on_demand_names = [
        "2025 Topps NOW Baseball",
        "2024 Topps Now Road to Opening Day",
        "2023 Topps On-Demand Dynamic Duals",
        "2022 Topps On Demand Ben Baller",
        "2020 Topps Project 2020",
        "2021 Topps Project70",
        "2021 Topps Project 70",
        "2022 Topps Project 100",
        "2022 Topps Project100",
        "2024 Topps Living Set Baseball",
        "2023 Topps Throwback Thursday",
        "2024 Topps Total Online Exclusive",
        "2025 Panini Instant NFL",
        "2024 Leaf Print-to-Order",
        "2024 Upper Deck e-Pack Instant",
        "2024 Upper Deck Game Dated Moments",
    ]
    for name in on_demand_names:
        assert rds.is_on_demand_or_topps_now(name) is True, f"Expected On-Demand match for {name}"

    assert rds.is_on_demand_or_topps_now("2025 Custom Set", release_type="on-demand") is True
    assert rds.is_on_demand_or_topps_now("2025 Custom Set", release_type="on_demand") is True
    assert rds.is_on_demand_or_topps_now("2025 Custom Set", release_type="topps_now") is True
    assert rds.is_on_demand_or_topps_now("2025 Custom Set", release_type="instant") is True

    regular_names = [
        "2025 Topps Series 1",
        "2025 Topps Chrome Baseball",
        "2003 Topps Total Baseball",
        "2024 Bowman Draft",
        "2024 Panini Prizm Football",
    ]
    for name in regular_names:
        assert rds.is_on_demand_or_topps_now(name) is False, f"Did not expect On-Demand match for {name}"

    # Configurable extra_patterns
    assert rds.is_on_demand_or_topps_now("2025 Topps Custom Flash Drop", extra_patterns=[r"\bflash\s+drop\b"]) is True


def test_infer_manufacturer_and_release_type():
    assert rds.infer_manufacturer("2025 Topps Chrome Baseball") == "Topps"
    assert rds.infer_manufacturer("2025 Bowman Draft Baseball") == "Bowman"
    assert rds.infer_manufacturer("2025 Panini Prizm Football") == "Prizm"
    assert rds.infer_manufacturer("2025 Mystery Set", manufacturer="Upper Deck") == "Upper Deck"

    assert rds.infer_release_type("2025 Topps NOW Baseball") == "On-Demand / Topps NOW"
    assert rds.infer_release_type("2025 Topps Chrome Baseball") == "Chrome / Hobby"
    assert rds.infer_release_type("2025 Topps Complete Factory Set") == "Factory / Box Set"
    assert rds.infer_release_type("2025 Topps Series 1 Baseball") == "Flagship / Retail"
    assert rds.infer_release_type("2025 Goodwin Champions Multi-Sport") == "Box / Multi-Sport"
    assert rds.infer_release_type("1933 Goudey Baseball", year=1933) == "Vintage"


def test_sport_era_min_year_and_plausibility_guardrails():
    assert rds.MODERN_ERA_CUTOFF_YEAR == 1952
    assert rds.get_sport_era_min_year("Baseball") == 1952
    assert rds.get_sport_era_min_year("Racing") == 1950
    assert rds.get_sport_era_min_year("Formula 1") == 1950
    assert rds.get_sport_era_min_year("F1") == 1950
    assert rds.get_sport_era_min_year("NASCAR") == 1950
    assert rds.get_sport_era_min_year("Basketball") == 1948
    assert rds.get_sport_era_min_year("Hockey") == 1910
    assert rds.get_sport_era_min_year("Football") == 1933
    assert rds.get_sport_era_min_year("Soccer") == 1950
    assert rds.get_sport_era_min_year("MMA") == 2006
    assert rds.get_sport_era_min_year("Pokemon") == 1996

    # Impossible years rejected even in vintage mode
    assert rds.is_plausible_sport_year(1886, "Racing") is False
    assert rds.is_plausible_sport_year(1886, "F1") is False
    assert rds.is_plausible_sport_year(1940, "Formula 1") is False
    assert rds.is_plausible_sport_year(1950, "Racing") is True

    assert rds.is_plausible_sport_year(1940, "Basketball") is False
    assert rds.is_plausible_sport_year(1948, "Basketball") is True

    assert rds.is_plausible_sport_year(1905, "Hockey") is False
    assert rds.is_plausible_sport_year(1910, "Hockey") is True

    assert rds.is_plausible_sport_year(1920, "Football") is False
    assert rds.is_plausible_sport_year(1933, "Football") is True

    assert rds.is_plausible_sport_year(1940, "Soccer") is False
    assert rds.is_plausible_sport_year(1950, "Soccer") is True

    # Vintage Baseball plausible >= 1886, but still pre-modern
    assert rds.is_plausible_sport_year(1933, "Baseball") is True
    assert rds.is_pre_modern_era(1933, "Baseball") is True
    assert rds.is_pre_modern_era(1952, "Baseball") is False
    assert rds.is_pre_modern_era(1950, "Wrestling") is True


def test_collect_and_sync_filters_topps_now_and_era_modes(tmp_path: Path, monkeypatch):
    rows = [
        _dir_row("101", "2026", "Baseball", "2026 Topps Chrome Baseball", mfg="Topps"),
        _dir_row("102", "2026", "Baseball", "2026 Topps NOW Baseball", mfg="Topps", cat="On-Demand"),
        _dir_row("103", "2025", "Basketball", "2025 Panini Prizm Basketball", mfg="Panini"),
        _dir_row("104", "2024", "Baseball", "2024 Topps Project 100", mfg="Topps"),
        _dir_row("105", "1933", "Baseball", "1933 Goudey Baseball", mfg="Goudey"),
        _dir_row("106", "1948", "Basketball", "1948 Bowman Basketball", mfg="Bowman"),
        _dir_row("107", "1886", "Racing", "1886 Impossible F1 Racing", mfg="Other"),
    ]
    paths = _seed_isolated_env(tmp_path, monkeypatch, tracked={}, directory_rows=rows)

    # 1. Default modern mode excludes On-Demand/Topps NOW, Pre-1952, and impossible 1886 Racing
    stats_modern: dict = {}
    modern_sets = rds.collect_all_sets_for_release_date_sync(
        directory_path=paths["directory"],
        tracking_path=paths["tracking"],
        cart_path=paths["cart"],
        store_path=paths["store"],
        scope="all",
        era_mode="modern",
        stats_out=stats_modern,
    )
    assert [s["sid"] for s in modern_sets] == ["101", "103"]
    assert stats_modern["skipped_on_demand"] == 2
    assert stats_modern["skipped_pre_modern"] == 2
    assert stats_modern["skipped_sport_era"] == 1
    assert stats_modern["skipped_by_filters"] == 5

    # 2. Opt-in include_on_demand=True includes 102 and 104
    optin_sets = rds.collect_all_sets_for_release_date_sync(
        directory_path=paths["directory"],
        tracking_path=paths["tracking"],
        cart_path=paths["cart"],
        store_path=paths["store"],
        scope="all",
        era_mode="modern",
        include_on_demand=True,
    )
    assert [s["sid"] for s in optin_sets] == ["101", "102", "103", "104"]

    # 3. Pre-1952 Vintage mode selects ONLY valid Pre-1952 sets (1933 Baseball, 1948 Basketball),
    #    still rejecting impossible 1886 Racing/F1!
    stats_vintage: dict = {}
    vintage_sets = rds.collect_all_sets_for_release_date_sync(
        directory_path=paths["directory"],
        tracking_path=paths["tracking"],
        cart_path=paths["cart"],
        store_path=paths["store"],
        scope="all",
        era_mode="pre_1952_vintage",
        stats_out=stats_vintage,
    )
    assert [s["sid"] for s in vintage_sets] == ["106", "105"]
    assert stats_vintage["era_mode"] == "pre_1952_vintage"
    assert stats_vintage["skipped_sport_era"] == 1

    # 4. Structured filters: manufacturers, sports, release_types, min_year, max_year
    filtered = rds.collect_all_sets_for_release_date_sync(
        directory_path=paths["directory"],
        tracking_path=paths["tracking"],
        cart_path=paths["cart"],
        store_path=paths["store"],
        scope="all",
        era_mode="modern",
        sports=["Baseball"],
        manufacturers=["Topps"],
        release_types=["Chrome / Hobby"],
        min_year=2025,
        max_year=2026,
    )
    assert [s["sid"] for s in filtered] == ["101"]

    # 5. sync_set_release_dates exposes filter counters and respects mocked fetch
    fetched: list[str] = []
    res = rds.sync_set_release_dates(
        scope="all",
        era_mode="modern",
        sports=["Basketball"],
        fetcher=lambda u: (fetched.append(u) or (200, "<dl><dt>Release Date</dt><dd>2025-05-01</dd></dl>")),
        backoff_base_sec=0.0,
    )
    assert res["status"] == "completed"
    assert res["total"] == 1
    assert res["updated"] == 1
    assert res["skipped_on_demand"] == 2
    assert res["skipped_pre_modern"] == 2
    assert res["skipped_sport_era"] == 1
    assert res["era_mode"] == "modern"
    assert len(fetched) == 1 and fetched[0].endswith("/103")

    # 6. Filter options helper exposes canonical metadata
    opts = rds.get_release_date_sync_filter_options(
        tracking_path=paths["tracking"],
        directory_path=paths["directory"],
        cart_path=paths["cart"],
    )
    assert "Baseball" in opts["sports"]
    assert "Topps" in opts["manufacturers"]
    assert "On-Demand / Topps NOW" in opts["release_types"]
    assert opts["sport_era_min_year"]["Racing"] == 1950
    assert opts["modern_era_cutoff_year"] == 1952


def test_directory_and_scraper_year_guardrails(tmp_path: Path, monkeypatch):
    # Modern mode never generates pre-1952 years
    assert td.build_directory_crawl_years("Baseball", start_year=1900, end_year=1955, era_mode="modern") == [1955, 1954, 1953, 1952]
    assert td.build_directory_crawl_years("Racing", start_year=1886, end_year=1953, era_mode="modern") == [1953, 1952]
    assert td.build_directory_crawl_years("MMA", start_year=1990, end_year=2008, era_mode="modern") == [2008, 2007, 2006]

    # Pre-1952 vintage mode only generates < 1952 and >= sport plausible min year
    assert td.build_directory_crawl_years("Racing", start_year=1886, end_year=1955, era_mode="pre_1952_vintage") == [1951, 1950]
    assert td.build_directory_crawl_years("Basketball", start_year=1900, end_year=1955, era_mode="pre_1952_vintage") == [1951, 1950, 1949, 1948]
    assert td.build_directory_crawl_years("Baseball", start_year=1930, end_year=1933, vintage_pre_1952=True) == [1933, 1932, 1931, 1930]

    # get_directory_crawl_plan respects era_mode
    plan_mod = se.get_directory_crawl_plan(sports=["Racing", "MMA"], start_year=1886, end_year=1953, era_mode="modern")
    assert plan_mod == {"Racing": [1953, 1952]}

    plan_vin = se.get_directory_crawl_plan(sports=["Racing", "Baseball"], start_year=1886, end_year=1955, era_mode="pre_1952_vintage")
    assert plan_vin["Racing"] == [1951, 1950]
    assert max(plan_vin["Baseball"]) == 1951
    assert min(plan_vin["Baseball"]) == 1886

    # filter_sets_by_era_guardrail protects checklist pipeline
    sets_in = {
        "https://www.tcdb.com/ViewSet.cfm/sid/1": "2025_Topps_Chrome_Baseball",
        "https://www.tcdb.com/ViewSet.cfm/sid/2": "1933_Goudey_Baseball",
        "https://www.tcdb.com/ViewSet.cfm/sid/3": "1886_F1_Racing",
    }
    kept_mod, skipped_mod = se.filter_sets_by_era_guardrail(sets_in, era_mode="modern")
    assert list(kept_mod.keys()) == ["https://www.tcdb.com/ViewSet.cfm/sid/1"]
    assert len(skipped_mod) == 2

    kept_vin, skipped_vin = se.filter_sets_by_era_guardrail(sets_in, vintage_pre_1952=True)
    assert list(kept_vin.keys()) == ["https://www.tcdb.com/ViewSet.cfm/sid/2"]
    assert len(skipped_vin) == 2

    # Mocked crawl_tcdb_master_set_directory only requests valid years for era_mode
    _seed_isolated_env(tmp_path, monkeypatch, tracked={}, directory_rows=[])
    requested_urls: list[str] = []

    def _fake_safe_get(_sess, url, **_kwargs):
        requested_urls.append(url)
        return type("Resp", (), {"status_code": 200, "text": "<html></html>", "content": b"<html></html>"})()

    with mock.patch.object(se, "connect_session", return_value=object()), \
         mock.patch.object(se, "safe_get", side_effect=_fake_safe_get), \
         mock.patch.object(se, "cleanup_orphaned_drivers"):
        se.crawl_tcdb_master_set_directory(sports=["Racing"], start_year=1886, end_year=1953, era_mode="modern")
    assert len(requested_urls) == 2
    assert all("/year/1953" in u or "/year/1952" in u for u in requested_urls)
