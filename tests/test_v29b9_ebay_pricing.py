from __future__ import annotations

import base64
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import requests

import Core.config as _cfg
import Core.market_engine as market_engine
from Core.pricing_policy import (
    ACTIVE_BLEND_POLICY_VERSION,
    FLAG_LABEL_LOW_SUPPLY_PRICE_MAKER,
    FLAG_LABEL_OVERPRICED_VS_LIVE_SUPPLY,
    FLAG_LOW_SUPPLY_PRICE_MAKER,
    FLAG_OVERPRICED_VS_LIVE_SUPPLY,
    compute_active_vs_sold_blend,
    trim_active_bin_prices,
)
import Core.secret_vault as secret_vault
import Core.valuation_engine as valuation_engine
import Core.valuation_store as valuation_store


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture(autouse=True)
def isolated_ebay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Strictly isolates vault, 3-drive paths, OAuth cache, and forbids unmocked HTTP."""
    base_dir = tmp_path / "hub_base"
    lib_dir = tmp_path / "set_library"
    arc_dir = tmp_path / "archive"
    vault_dir = tmp_path / "vault_isolated"

    for d in (base_dir, lib_dir, arc_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)
    (base_dir / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base_dir / "Cache" / "System").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setattr(_cfg, "INVENTORY_FILE", base_dir / "Data" / "Inventory_Management" / "Inventory.csv")

    market_engine.reset_ebay_app_token_cache()

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Unmocked network call is strictly forbidden in pytest!")

    monkeypatch.setattr(requests, "get", _forbid)
    monkeypatch.setattr(requests, "post", _forbid)
    monkeypatch.setattr(requests.Session, "request", _forbid)
    return base_dir


def test_ebay_oauth_status_caching_autorefresh_and_zero_secret_leakage(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Unconfigured status makes zero network calls
    st0 = market_engine.get_ebay_app_token_status()
    assert st0 == {
        "configured": False,
        "token_cached": False,
        "expires_in_s": None,
        "user_token_present": False,
        "error": None,
    }
    fail_unconf = market_engine.refresh_ebay_app_token()
    assert fail_unconf["ok"] is False
    assert fail_unconf["error"]

    # 2. Configure client credentials + optional user token
    cid_raw = "ebay_client_id_super_secret_111"
    csec_raw = "ebay_client_sec_super_secret_222"
    utok_raw = "v^1.1#user_oauth_secret_333"
    secret_vault.set_secret("EBAY_CLIENT_ID", cid_raw)
    secret_vault.set_secret("EBAY_CLIENT_SECRET", csec_raw)
    secret_vault.set_secret("EBAY_USER_TOKEN", utok_raw)

    st_conf = market_engine.get_ebay_app_token_status()
    assert st_conf["configured"] is True
    assert st_conf["token_cached"] is False
    assert st_conf["user_token_present"] is True

    # 3. Mock OAuth token endpoint and verify Basic auth header + caching
    oauth_calls: list[dict[str, Any]] = []
    token_counter = {"n": 0}

    def _mock_post(url: str, **kwargs: Any) -> _FakeResponse:
        token_counter["n"] += 1
        oauth_calls.append({"url": url, "headers": dict(kwargs.get("headers") or {}), "data": dict(kwargs.get("data") or {})})
        return _FakeResponse(200, {"access_token": f"app_tok_secret_{token_counter['n']}", "expires_in": 7200})

    monkeypatch.setattr(requests, "post", _mock_post)

    ref = market_engine.refresh_ebay_app_token()
    assert ref == {"ok": True, "expires_in_s": 7200, "error": None}
    assert len(oauth_calls) == 1
    expected_b64 = base64.b64encode(f"{cid_raw}:{csec_raw}".encode("utf-8")).decode("ascii")
    assert oauth_calls[0]["url"] == "https://api.ebay.com/identity/v1/oauth2/token"
    assert oauth_calls[0]["headers"]["Authorization"] == f"Basic {expected_b64}"
    assert oauth_calls[0]["data"]["grant_type"] == "client_credentials"

    st_cached = market_engine.get_ebay_app_token_status()
    assert st_cached["configured"] is True
    assert st_cached["token_cached"] is True
    assert st_cached["expires_in_s"] is not None and 7000 <= st_cached["expires_in_s"] <= 7200
    assert st_cached["user_token_present"] is True
    assert st_cached["error"] is None

    # Second get_ebay_app_token() reuses cached token without HTTP call
    tok1, err1 = market_engine.get_ebay_app_token()
    assert err1 is None and tok1 == "app_tok_secret_1"
    assert len(oauth_calls) == 1

    # Simulate approaching expiry -> auto-refresh triggers
    market_engine._EBAY_OAUTH_CACHE["refresh_at"] = 1.0
    tok2, err2 = market_engine.get_ebay_app_token()
    assert err2 is None and tok2 == "app_tok_secret_2"
    assert len(oauth_calls) == 2

    # 4. Zero secret leakage in error paths, status dicts, and logs
    def _mock_post_err(_url: str, **_kwargs: Any) -> _FakeResponse:
        raise RuntimeError(f"Connection failed using {cid_raw} / {csec_raw} / app_tok_secret_2")

    monkeypatch.setattr(requests, "post", _mock_post_err)
    with caplog.at_level(logging.INFO):
        err_res = market_engine.refresh_ebay_app_token()
        logging.getLogger("tabulas.test.ebay").error("OAuth error: %s", err_res["error"])

    assert err_res["ok"] is False
    serialized = json.dumps({"status": market_engine.get_ebay_app_token_status(), "refresh": err_res})
    for secret_str in (cid_raw, csec_raw, utok_raw, "app_tok_secret_1", "app_tok_secret_2"):
        assert secret_str not in serialized
        assert secret_str not in caplog.text


def test_browse_api_query_params_headers_and_shipping_inclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_vault.set_secret("EBAY_CLIENT_ID", "cid_browse_001")
    secret_vault.set_secret("EBAY_CLIENT_SECRET", "csec_browse_002")

    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: _FakeResponse(200, {"access_token": "tok_browse_123", "expires_in": 7200}),
    )

    captured_gets: list[dict[str, Any]] = []

    def _mock_get(url: str, **kwargs: Any) -> _FakeResponse:
        captured_gets.append(
            {
                "url": url,
                "headers": dict(kwargs.get("headers") or {}),
                "params": dict(kwargs.get("params") or {}),
            }
        )
        return _FakeResponse(
            200,
            {
                "itemSummaries": [
                    {
                        "itemId": "v1|1001|0",
                        "title": "2026 Topps Baseball #150 Dylan Crews RC",
                        "buyingOptions": ["FIXED_PRICE"],
                        "price": {"value": "4.00", "currency": "USD"},
                        "shippingOptions": [
                            {"shippingCostType": "FIXED", "shippingCost": {"value": "1.25", "currency": "USD"}}
                        ],
                        "itemWebUrl": "https://www.ebay.com/itm/1001",
                    },
                    {
                        "itemId": "v1|1002|0",
                        "title": "2026 Topps Baseball #150 Dylan Crews RC Auction",
                        "buyingOptions": ["AUCTION"],
                        "price": {"value": "0.99", "currency": "USD"},
                        "itemWebUrl": "https://www.ebay.com/itm/1002",
                    },
                    {
                        "itemId": "v1|1003|0",
                        "title": "2026 Topps Baseball #150 Dylan Crews RC Free Ship",
                        "buyingOptions": ["FIXED_PRICE"],
                        "price": {"value": "6.50", "currency": "USD"},
                        "shippingOptions": [{"shippingCostType": "FREE"}],
                        "itemWebUrl": "https://www.ebay.com/itm/1003",
                    },
                ]
            },
        )

    monkeypatch.setattr(requests, "get", _mock_get)

    res = market_engine.search_ebay_browse_active("2026 Topps Baseball Dylan Crews #150")
    assert res["ok"] is True
    assert len(captured_gets) == 1
    req = captured_gets[0]
    assert req["url"] == "https://api.ebay.com/buy/browse/v1/item_summary/search"
    assert req["params"]["category_ids"] == "212"
    assert req["params"]["filter"] == "buyingOptions:{FIXED_PRICE}"
    assert req["params"]["sort"] == "price"
    assert req["headers"]["X-EBAY-C-ENDUSERCTX"] == "contextualLocation=country=US"
    assert req["headers"]["Authorization"] == "Bearer tok_browse_123"

    # Unbid auction excluded; shipping added to FIXED_PRICE item
    items = res["items"]
    assert len(items) == 2
    assert items[0]["item_price"] == 4.00
    assert items[0]["shipping_price"] == 1.25
    assert items[0]["total_price"] == 5.25
    assert items[1]["total_price"] == 6.50


def test_ebay_sandbox_keyset_guardrail_and_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    import Core.health_checks as hc

    sbx_cid = "Tabulas-CardHub-SBX-1234567890"
    sbx_sec = "SBX-secret-999999999"
    secret_vault.set_secret("EBAY_CLIENT_ID", sbx_cid)
    secret_vault.set_secret("EBAY_CLIENT_SECRET", sbx_sec)

    # 1. Production mode + -SBX- keyset -> clear diagnostic message, no HTTP 401 call
    monkeypatch.setenv("APP_MODE", "prod")
    st_prod = market_engine.get_ebay_app_token_status()
    assert st_prod["configured"] is True
    assert "Sandbox (-SBX-) keyset detected" in str(st_prod["error"])
    assert "developer.ebay.com" in str(st_prod["error"])
    assert sbx_cid not in str(st_prod["error"])

    ref_prod = market_engine.refresh_ebay_app_token()
    assert ref_prod["ok"] is False
    assert ref_prod["error"] == market_engine.EBAY_SBX_PROD_MISMATCH_MSG

    chk = hc.check_ebay_oauth()
    assert chk["status"] == "yellow"
    assert chk["fixable"] is False
    assert chk["message"] == market_engine.EBAY_SBX_PROD_MISMATCH_MSG
    assert sbx_cid not in chk["message"]

    # 2. Sandbox mode + -SBX- keyset -> routes OAuth & Browse API to api.sandbox.ebay.com
    monkeypatch.setenv("APP_MODE", "sandbox")
    seen_urls: list[str] = []

    def _mock_post_sbx(url: str, **_kw: Any) -> _FakeResponse:
        seen_urls.append(url)
        return _FakeResponse(200, {"access_token": "sbx_tok_001", "expires_in": 7200})

    def _mock_get_sbx(url: str, **_kw: Any) -> _FakeResponse:
        seen_urls.append(url)
        return _FakeResponse(200, {"itemSummaries": []})

    monkeypatch.setattr(requests, "post", _mock_post_sbx)
    monkeypatch.setattr(requests, "get", _mock_get_sbx)

    ref_sbx = market_engine.refresh_ebay_app_token()
    assert ref_sbx["ok"] is True
    browse_sbx = market_engine.search_ebay_browse_active("2026 Topps #1")
    assert browse_sbx["ok"] is True
    assert seen_urls == [
        "https://api.sandbox.ebay.com/identity/v1/oauth2/token",
        "https://api.sandbox.ebay.com/buy/browse/v1/item_summary/search",
    ]


def test_sqlite_valuation_cache_ttl_expiry_and_daily_budget(
    isolated_ebay_env: Path,
) -> None:
    db_path = valuation_store.get_valuation_cache_db_path()
    expected_db = isolated_ebay_env / "Cache" / "System" / "valuation_cache.sqlite3"
    assert db_path == expected_db

    # TTL clamping: 24-72h, default 48h
    assert valuation_store.clamp_active_market_ttl_hours(None) == 48
    assert valuation_store.clamp_active_market_ttl_hours(12) == 24
    assert valuation_store.clamp_active_market_ttl_hours(96) == 72
    assert valuation_store.clamp_active_market_ttl_hours(36) == 36

    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    valuation_store.write_active_market_cache(
        "ebay_browse|stack_1",
        {"items": [{"total_price": 5.50}], "currency": "USD"},
        query="2026 Topps #1",
        ttl_hours=48,
        db_path=db_path,
        now=t0,
    )

    # Fresh at +47h, expired at +48h
    hit = valuation_store.read_active_market_cache(
        "ebay_browse|stack_1", db_path=db_path, now=t0 + timedelta(hours=47)
    )
    assert hit is not None
    assert hit["items"][0]["total_price"] == 5.50

    expired = valuation_store.read_active_market_cache(
        "ebay_browse|stack_1", db_path=db_path, now=t0 + timedelta(hours=48)
    )
    assert expired is None

    # Daily budget tracking (5,000/day)
    u0 = valuation_store.get_daily_api_usage("ebay_browse", day_key="2026-12-07", db_path=db_path)
    assert u0["used"] == 0
    assert u0["daily_budget"] == 5000
    assert u0["remaining"] == 5000

    valuation_store.increment_daily_api_usage("ebay_browse", 4999, day_key="2026-12-07", db_path=db_path)
    ok_one, st_one = valuation_store.can_spend_daily_api_budget("ebay_browse", 1, day_key="2026-12-07", db_path=db_path)
    assert ok_one is True
    assert st_one["remaining"] == 1

    valuation_store.increment_daily_api_usage("ebay_browse", 1, day_key="2026-12-07", db_path=db_path)
    ok_over, st_over = valuation_store.can_spend_daily_api_budget("ebay_browse", 1, day_key="2026-12-07", db_path=db_path)
    assert ok_over is False
    assert st_over["exhausted"] is True

    with sqlite3.connect(str(db_path)) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"


def test_active_bin_trimming_overpriced_guardrail_and_scarcity_premium() -> None:
    # 1. Trimming math: 10 items -> drop bottom 10% (1) and top 15% (2) -> 7 items
    raw_10 = [1.00, 4.99, 5.25, 5.50, 6.00, 6.25, 6.50, 7.00, 19.99, 99.00]
    trimmed = trim_active_bin_prices(raw_10)
    assert trimmed["raw_count"] == 10
    assert trimmed["trimmed_count"] == 7
    assert trimmed["active_count"] == 7
    assert trimmed["active_min"] == 4.99
    assert trimmed["active_median"] == 6.00
    assert trimmed["trimmed_prices"] == [4.99, 5.25, 5.50, 6.00, 6.25, 6.50, 7.00]

    # Small counts (1..3) preserved cleanly without dropping below 1
    small = trim_active_bin_prices([5.00, 6.00, 7.00])
    assert small["raw_count"] == 3
    assert small["trimmed_count"] == 3
    assert small["active_min"] == 5.00

    # 2. Overpriced Guardrail: sub-$10 liquid single (`active_median < 10.0`) -> `active_min - 0.05`
    blend_sub10 = compute_active_vs_sold_blend(
        sold_prices=[6.00, 6.50, 7.00, 7.20, 8.10],
        active_prices=raw_10,
    )
    assert blend_sub10["provenance"]["policy_version"] == ACTIVE_BLEND_POLICY_VERSION
    assert blend_sub10["sold_baseline_p75"] > blend_sub10["active"]["active_p25"] * 1.15
    assert FLAG_OVERPRICED_VS_LIVE_SUPPLY in blend_sub10["flags"]
    assert FLAG_LABEL_OVERPRICED_VS_LIVE_SUPPLY in blend_sub10["flag_labels"]
    assert blend_sub10["suggested_price"] == 4.94  # round(4.99 - 0.05, 2)

    # 3. Overpriced Guardrail: >=$10 single (`active_median >= 10.0`) -> capped at `active_median`
    higher_active = [18.00, 19.00, 20.00, 22.00, 24.00, 25.00, 26.00]
    blend_high = compute_active_vs_sold_blend(
        sold_prices=[28.00, 30.00, 32.00, 35.00],
        active_prices=higher_active,
    )
    assert FLAG_OVERPRICED_VS_LIVE_SUPPLY in blend_high["flags"]
    assert blend_high["suggested_price"] == blend_high["active"]["active_median"]

    # 4. Scarcity Premium (`active_count == 0`): holds at `sold_p85` for >=2 comps, +18% for 1 comp
    blend_scarcity_multi = compute_active_vs_sold_blend(
        sold_prices=[40.00, 45.00, 50.00, 60.00],
        active_prices=[],
    )
    assert blend_scarcity_multi["active"]["active_count"] == 0
    assert FLAG_LOW_SUPPLY_PRICE_MAKER in blend_scarcity_multi["flags"]
    assert FLAG_LABEL_LOW_SUPPLY_PRICE_MAKER in blend_scarcity_multi["flag_labels"]
    assert blend_scarcity_multi["suggested_price"] == blend_scarcity_multi["sold_p85"]

    blend_scarcity_single = compute_active_vs_sold_blend(
        sold_prices=[50.00],
        active_prices=[],
    )
    assert FLAG_LOW_SUPPLY_PRICE_MAKER in blend_scarcity_single["flags"]
    assert blend_scarcity_single["suggested_price"] == 59.00  # 50.00 * 1.18


def test_build_active_market_pricing_and_batch_prioritization(
    isolated_ebay_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_csv = isolated_ebay_env / "Data" / "Inventory_Management" / "Inventory.csv"
    db_path = valuation_store.get_valuation_cache_db_path()

    # Seed Inventory.csv with 4 active cards (varying value & staleness) + 1 Sold card
    rows = [
        {
            "SKU": "SKU_LOW_FRESH",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "10",
            "Player": "Common Guy",
            "Status": "In Stock",
            "Raw_Price": "2.00",
            "Last_Updated": "2026-12-06T10:00:00+00:00",
        },
        {
            "SKU": "SKU_HIGH_FRESH",
            "Set": "2026 Topps Chrome",
            "Subset": "Gold Refractor",
            "Card Number": "25",
            "Player": "Bobby Witt Jr",
            "Print Run": "50",
            "Status": "In Stock",
            "Raw_Price": "45.00",
            "Last_Updated": "2026-12-05T10:00:00+00:00",
        },
        {
            "SKU": "SKU_LOW_STALE",
            "Set": "2025 Topps Baseball",
            "Subset": "Base",
            "Card Number": "55",
            "Player": "Veteran Player",
            "Status": "In Stock",
            "Raw_Price": "3.50",
            "Last_Updated": "2026-09-01T10:00:00+00:00",
        },
        {
            "SKU": "SKU_HIGH_STALE",
            "Set": "2026 Topps Baseball",
            "Subset": "Pink Holo Foil",
            "Card Number": "200",
            "Player": "Paul Skenes",
            "Status": "In Stock",
            "Raw_Price": "35.00",
            "Last_Updated": "2026-10-01T10:00:00+00:00",
        },
        {
            "SKU": "SKU_SOLD",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "99",
            "Player": "Sold Card",
            "Status": "Sold",
            "Raw_Price": "120.00",
            "Last_Updated": "2026-01-01T10:00:00+00:00",
        },
    ]
    pd.DataFrame(rows).to_csv(inv_csv, index=False)

    # Seed sold comps in card_valuation_audit for SKU_HIGH_STALE
    valuation_engine.record_card_valuation_audit(
        "SKU_HIGH_STALE",
        {
            "SKU": "SKU_HIGH_STALE",
            "stack_key": "2026 TOPPS BASEBALL|PINK HOLO FOIL|200|RAW_NM_MT|NA",
            "Raw_Price": 35.0,
            "accepted_comps": [
                {"title": "2026 Topps #200 Paul Skenes Pink Holo Foil", "item_price": 32.0, "recency_weight": 1.0},
                {"title": "2026 Topps #200 Paul Skenes Pink Holo Foil", "item_price": 34.0, "recency_weight": 1.0},
                {"title": "2026 Topps #200 Paul Skenes Pink Holo Foil", "item_price": 36.0, "recency_weight": 1.0},
                {"title": "2026 Topps #200 Paul Skenes Pink Holo Foil", "item_price": 38.0, "recency_weight": 1.0},
            ],
        },
        db_path=db_path,
    )

    secret_vault.set_secret("EBAY_CLIENT_ID", "cid_c7_test_111")
    secret_vault.set_secret("EBAY_CLIENT_SECRET", "csec_c7_test_222")
    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: _FakeResponse(200, {"access_token": "tok_c7_test", "expires_in": 7200}),
    )

    browse_queries: list[str] = []

    def _mock_get(_url: str, **kwargs: Any) -> _FakeResponse:
        q = str((kwargs.get("params") or {}).get("q") or "")
        browse_queries.append(q)
        if "Paul Skenes" in q:
            return _FakeResponse(
                200,
                {
                    "itemSummaries": [
                        {
                            "title": "2026 Topps Baseball #200 Paul Skenes Pink Holo Foil",
                            "price": {"value": "20.00", "currency": "USD"},
                            "shippingOptions": [{"shippingCost": {"value": "1.00"}}],
                        },
                        {
                            "title": "2026 Topps Baseball #200 Paul Skenes Pink Holo Foil",
                            "price": {"value": "22.00", "currency": "USD"},
                            "shippingOptions": [{"shippingCost": {"value": "1.00"}}],
                        },
                        {
                            "title": "2026 Topps Baseball #200 Paul Skenes Pink Holo Foil",
                            "price": {"value": "24.00", "currency": "USD"},
                            "shippingOptions": [{"shippingCost": {"value": "1.00"}}],
                        },
                        # Lot item should be vetoed before active supply math
                        {
                            "title": "2026 Topps Baseball #200 Paul Skenes Pink Holo Foil Lot of 5",
                            "price": {"value": "95.00", "currency": "USD"},
                        },
                    ]
                },
            )
        return _FakeResponse(200, {"itemSummaries": []})

    monkeypatch.setattr(requests, "get", _mock_get)

    now_dt = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)

    # 1. Single-SKU active market pricing -> hits Browse API, triggers Overpriced Guardrail
    res = valuation_engine.build_active_market_pricing("SKU_HIGH_STALE", db_path=db_path, now=now_dt)
    assert res["ok"] is True
    assert res["sku"] == "SKU_HIGH_STALE"
    assert "Paul Skenes" in res["query"]
    assert res["active"]["cache_hit"] is False
    assert res["active"]["source"] == "ebay_browse"
    assert res["active"]["raw_count"] == 3  # Lot vetoed!
    assert res["active"]["active_min"] == 21.00
    assert res["active"]["active_median"] == 23.00
    assert FLAG_OVERPRICED_VS_LIVE_SUPPLY in res["pricing"]["flags"]
    assert res["pricing"]["suggested_price"] == 23.00  # Capped at active_median
    assert res["pricing"]["provenance"] == {
        "sold_comps_count": 4,
        "active_source": "ebay_browse",
        "policy_version": "active_blend_v1",
    }

    # 2. Second call hits SQLite cache (no new HTTP call)
    res_cached = valuation_engine.build_active_market_pricing("SKU_HIGH_STALE", db_path=db_path, now=now_dt)
    assert res_cached["active"]["cache_hit"] is True
    assert len(browse_queries) == 1

    # 3. force=True bypasses cache
    res_forced = valuation_engine.build_active_market_pricing("SKU_HIGH_STALE", force=True, db_path=db_path, now=now_dt)
    assert res_forced["active"]["cache_hit"] is False
    assert len(browse_queries) == 2

    # 4. Batch refresh prioritization: limit=2 picks SKU_HIGH_STALE (cached -> skipped) & SKU_HIGH_FRESH (uncached -> refreshed)
    # Wait: since SKU_HIGH_STALE was just cached at now_dt, let's verify priority order with limit=3:
    # SKU_HIGH_FRESH (>=25) + SKU_LOW_STALE (>30d) + SKU_HIGH_STALE (already cached)
    browse_queries.clear()
    batch = valuation_engine.refresh_active_market_batch(
        limit=3,
        min_value=25.0,
        stale_days=30,
        db_path=db_path,
        now=now_dt,
    )
    assert batch["ok"] is True
    assert batch["refreshed"] == 2
    assert batch["skipped_cached"] == 1
    assert batch["failed"] == 0
    assert batch["daily_budget"] == 5000
    assert batch["calls_used_today"] == 4
    # First uncached query must be high-value SKU_HIGH_FRESH (Bobby Witt Jr), then stale SKU_LOW_STALE (Veteran Player)
    assert "Bobby Witt Jr" in browse_queries[0]
    assert "Veteran Player" in browse_queries[1]
    assert all("Sold Card" not in q for q in browse_queries)


def test_c7_scarcity_unconfigured_budget_exhausted_and_health_hooks(
    isolated_ebay_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_csv = isolated_ebay_env / "Data" / "Inventory_Management" / "Inventory.csv"
    db_path = valuation_store.get_valuation_cache_db_path()
    pd.DataFrame(
        [
            {
                "SKU": "SKU_SCARCE",
                "Set": "2026 Topps Allen & Ginter Baseball",
                "Subset": "Carte de Visite Autograph",
                "Card Number": "CDVA-CCA",
                "Player": "Corbin Carroll",
                "Print Run": "10",
                "Attributes": "AU, SN",
                "Status": "In Stock",
                "Raw_Price": "140.00",
            }
        ]
    ).to_csv(inv_csv, index=False)
    valuation_engine.record_card_valuation_audit(
        "SKU_SCARCE",
        {
            "SKU": "SKU_SCARCE",
            "stack_key": "2026 TOPPS ALLEN & GINTER BASEBALL|CARTE DE VISITE AUTOGRAPH|CDVA-CCA|RAW_NM_MT|NA",
            "Raw_Price": 140.0,
            "accepted_comps": [
                {"title": "2026 Allen & Ginter Corbin Carroll #CDVA-CCA /10", "item_price": 140.0, "recency_weight": 1.0}
            ],
        },
        db_path=db_path,
    )

    # 1. Unconfigured eBay credentials -> clean error, no false low_supply_price_maker flag
    unconf = valuation_engine.build_active_market_pricing("SKU_SCARCE", db_path=db_path)
    assert unconf["ok"] is False
    assert unconf["error"] == "ebay_not_configured"
    assert unconf["pricing"]["flags"] == []

    # 2. Configure credentials, return 0 active listings -> triggers Scarcity Premium (+18% for 1 sold comp)
    secret_vault.set_secret("EBAY_CLIENT_ID", "cid_scarce_1")
    secret_vault.set_secret("EBAY_CLIENT_SECRET", "csec_scarce_2")
    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: _FakeResponse(200, {"access_token": "tok_scarce_1", "expires_in": 7200}),
    )
    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: _FakeResponse(200, {"itemSummaries": []}),
    )

    scarce_res = valuation_engine.build_active_market_pricing("SKU_SCARCE", db_path=db_path)
    assert scarce_res["ok"] is True
    assert scarce_res["active"]["active_count"] == 0
    assert FLAG_LOW_SUPPLY_PRICE_MAKER in scarce_res["pricing"]["flags"]
    assert scarce_res["pricing"]["suggested_price"] == 165.20  # 140.0 * 1.18

    # 3. Exhausted daily budget blocks further live calls cleanly
    valuation_store.increment_daily_api_usage("ebay_browse", 4999, db_path=db_path)
    exhausted = valuation_engine.build_active_market_pricing("SKU_SCARCE", force=True, db_path=db_path)
    assert exhausted["ok"] is False
    assert exhausted["error"] == "ebay_daily_budget_exhausted"

    # 4. Verify Worker 1 health_checks hooks call our C7 functions cleanly
    import Core.health_checks as health_checks

    health_checks.reset_caches()
    market_engine.reset_ebay_app_token_cache()
    chk_before = health_checks.check_ebay_oauth()
    assert chk_before["status"] == "yellow"
    fix_res = health_checks.fix_ebay_oauth({})
    assert fix_res["ok"] is True
    chk_after = health_checks.check_ebay_oauth()
    assert chk_after["status"] == "green"
    assert "App token cached" in chk_after["message"]

