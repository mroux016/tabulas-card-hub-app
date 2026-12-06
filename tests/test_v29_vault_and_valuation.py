from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import requests

from Core.ai_comp_analyst import SUPPORTED_AI_COMP_MODELS, run_ai_deep_comp
from Core.pricing_policy import (
    ACTION_BUNDLE_BASE,
    ACTION_GRADE,
    ACTION_POP_TRAP,
    ACTION_SELL_RAW,
    SHIPPING_TIER_GROUND,
    SHIPPING_TIER_PWE,
    calculate_bundle_and_net_profit,
    calculate_grading_ev_and_roi,
    calculate_shipping_tier,
    compute_dual_pricing,
    load_pricing_policy,
    save_pricing_policy,
)
import Core.secret_vault as secret_vault
from Core.valuation_engine import (
    SPORTSCARDSPRO_RETIRED,
    TTL_TIER_ACTIVE,
    TTL_TIER_HOT,
    TTL_TIER_STABLE,
    apply_valuation_to_inventory_and_batches,
    can_spend_cardsight_quota,
    classify_cache_ttl_tier,
    detect_rip_card_info,
    estimate_scarcity_model_value,
    evaluate_comp_candidate,
    fetch_cardsight_bulk_pricing,
    fetch_cardsight_population,
    filter_and_trim_comps,
    get_card_valuation_audit,
    get_quota_status,
    increment_quota_usage,
    price_card_batch,
    price_single_card,
    record_scarcity_anchor,
)


@pytest.fixture(autouse=True)
def isolated_sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Strictly isolates every test inside pytest `tmp_path` and hard-blocks all live external HTTP requests.
    """
    base_dir = tmp_path / "hub_base"
    lib_dir = tmp_path / "set_library"
    arc_dir = tmp_path / "archive"
    vault_dir = tmp_path / "vault_isolated"

    for d in (base_dir, lib_dir, arc_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Live external HTTP calls are strictly forbidden in pytest!")

    monkeypatch.setattr(requests, "get", _forbid_network)
    monkeypatch.setattr(requests, "post", _forbid_network)
    monkeypatch.setattr(requests.Session, "request", _forbid_network)
    return base_dir


# ==============================================================================
# 1. Secret Vault, Log Redaction, Legacy Migration, Mobile Auth & Win32 DPAPI
# ==============================================================================
def test_secret_value_redaction_and_masked_hints() -> None:
    sv_long = secret_vault.SecretValue("cs_live_9876543210abcd", key_name="CARDSIGHT_API_KEY")
    assert str(sv_long) == "[REDACTED_SECRET]"
    assert repr(sv_long) == "[REDACTED_SECRET]"
    assert f"Auth={sv_long}" == "Auth=[REDACTED_SECRET]"
    assert sv_long.masked_hint() == "••••abcd"
    assert "987654" not in sv_long.masked_hint()
    assert sv_long.reveal() == "cs_live_9876543210abcd"

    sv_short = secret_vault.SecretValue("short7", key_name="GEMINI_API_KEY")
    assert str(sv_short) == "[REDACTED_SECRET]"
    assert sv_short.masked_hint() == "••••"
    assert "short7" not in sv_short.masked_hint()


def test_secret_redacting_filter_scrubs_messages_args_and_tracebacks(caplog: pytest.LogCaptureFixture) -> None:
    secret_vault.install_secret_redacting_filter()
    raw_secret = "AIzaSyTestSuperSecretKey998877"
    secret_vault.set_secret("gemini", raw_secret)

    test_logger = logging.getLogger("tabulas.test.redaction")
    with caplog.at_level(logging.INFO):
        test_logger.info(f"Direct header x-goog-api-key: {raw_secret}")
        test_logger.warning("Formatted key=%s retries=%d", raw_secret, 3)
        try:
            raise ValueError(f"Upstream rejected credential {raw_secret} during handshake")
        except ValueError:
            test_logger.exception("Unhandled valuation exception")

    full_log_text = caplog.text
    assert raw_secret not in full_log_text
    assert "[REDACTED_SECRET]" in full_log_text
    for rec in caplog.records:
        assert raw_secret not in rec.getMessage()
        if rec.exc_text:
            assert raw_secret not in rec.exc_text
            assert "[REDACTED_SECRET]" in rec.exc_text


def test_vault_status_aliases_and_legacy_plaintext_migration(isolated_sandbox_env: Path) -> None:
    res = secret_vault.set_secret("cardsight", "cs_key_alpha_11223344")
    assert res["key_name"] == "CARDSIGHT_API_KEY"
    assert res["configured"] is True
    assert res["masked_hint"] == "••••3344"

    status = secret_vault.get_secrets_status()
    serialized = json.dumps(status)
    assert "cs_key_alpha_11223344" not in serialized
    assert status["providers"]["CARDSIGHT_API_KEY"]["configured"] is True
    assert status["providers"]["GEMINI_API_KEY"]["configured"] is False

    assert secret_vault.delete_secret("CARDSIGHT_API_KEY") is True
    assert secret_vault.get_secret("CARDSIGHT_API_KEY") is None

    # Create legacy JSON files containing plaintext keys under Data/, Cache/, Inventory/
    legacy_data = isolated_sandbox_env / "Data" / "legacy_keys.json"
    legacy_cache = isolated_sandbox_env / "Cache" / "Sales_and_Market" / "market_cfg.json"
    legacy_inv = isolated_sandbox_env / "Inventory" / "ebay_oauth.json"
    legacy_data.parent.mkdir(parents=True, exist_ok=True)
    legacy_cache.parent.mkdir(parents=True, exist_ok=True)
    legacy_inv.parent.mkdir(parents=True, exist_ok=True)

    legacy_data.write_text(
        json.dumps({"CARDSIGHT_API_KEY": "legacy_cs_secret_9001", "GEMINI_API_KEY": "legacy_gem_secret_9002"}),
        encoding="utf-8",
    )
    legacy_cache.write_text(
        json.dumps({"nested": {"CARDHEDGER_API_KEY": "legacy_ch_secret_9003"}}),
        encoding="utf-8",
    )
    legacy_inv.write_text(
        json.dumps({"ebay_client_id": "legacy_ebay_id_9004", "ebay_client_secret": "legacy_ebay_sec_9005"}),
        encoding="utf-8",
    )

    mig = secret_vault.migrate_legacy_plaintext_keys(base_dir=isolated_sandbox_env)
    assert mig["migrated_count"] == 5
    assert set(mig["migrated_keys"]) == set(secret_vault.SUPPORTED_SECRET_KEYS)
    assert len(mig["scrubbed_files"]) == 3

    # Verify vault received all 5 keys and JSON files were scrubbed to empty strings
    assert secret_vault.get_secret("CARDSIGHT_API_KEY").reveal() == "legacy_cs_secret_9001"
    assert secret_vault.get_secret("GEMINI_API_KEY").reveal() == "legacy_gem_secret_9002"
    assert secret_vault.get_secret("CARDHEDGE_API_KEY").reveal() == "legacy_ch_secret_9003"
    assert secret_vault.get_secret("EBAY_CLIENT_ID").reveal() == "legacy_ebay_id_9004"
    assert secret_vault.get_secret("EBAY_CLIENT_SECRET").reveal() == "legacy_ebay_sec_9005"

    for p in (legacy_data, legacy_cache, legacy_inv):
        disk_text = p.read_text(encoding="utf-8")
        for leaked in ("9001", "9002", "9003", "9004", "9005"):
            assert leaked not in disk_text


def test_mobile_bearer_token_sha256_hashing_revocation_and_loopback() -> None:
    created = secret_vault.create_mobile_device_token("Pixel 9 Pro (Tailscale)")
    raw_token = created["token"]
    device_id = created["device_id"]
    assert raw_token.startswith("tch_mob_")

    # Verify disk file stores SHA-256 hex digest ONLY, never raw token
    mob_file = secret_vault._get_mobile_devices_path()
    disk_raw = mob_file.read_text(encoding="utf-8")
    assert raw_token not in disk_raw
    expected_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    assert expected_hash in disk_raw

    # Public listing never exposes raw token or sha256 digest
    devices = secret_vault.list_mobile_devices()
    assert len(devices) == 1
    assert "token" not in devices[0]
    assert "token_sha256" not in devices[0]

    # Verification succeeds before revocation and fails immediately after revocation
    verified = secret_vault.verify_mobile_bearer_token(raw_token)
    assert verified is not None
    assert verified["device_id"] == device_id
    assert verified["last_used_at"] is not None
    assert secret_vault.verify_mobile_bearer_token("tch_mob_invalid_token") is None

    assert secret_vault.revoke_mobile_device(device_id) is True
    assert secret_vault.verify_mobile_bearer_token(raw_token) is None

    # Loopback vs remote IP classification
    for local_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"):
        assert secret_vault.is_loopback_client_ip(local_ip) is True
    for remote_ip in ("100.64.1.25", "192.168.1.50", "10.0.0.12", ""):
        assert secret_vault.is_loopback_client_ip(remote_ip) is False


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows Credential Manager DPAPI test")
def test_win32_dpapi_credman_isolated_prefix_roundtrip() -> None:
    temp_prefix = f"TabulasCardHub_Pytest_{uuid.uuid4().hex[:12]}:"
    backend = secret_vault.Win32CredBackend(target_prefix=temp_prefix)
    test_keys = ("CARDSIGHT_API_KEY", "GEMINI_API_KEY")
    try:
        assert backend.get_secret("CARDSIGHT_API_KEY") is None
        backend.set_secret("CARDSIGHT_API_KEY", "dpapi_roundtrip_secret_αβγ_1234")
        assert backend.get_secret("CARDSIGHT_API_KEY") == "dpapi_roundtrip_secret_αβγ_1234"

        # Overwrite in place
        backend.set_secret("CARDSIGHT_API_KEY", "dpapi_updated_secret_5678")
        assert backend.get_secret("CARDSIGHT_API_KEY") == "dpapi_updated_secret_5678"

        assert backend.delete_secret("CARDSIGHT_API_KEY") is True
        assert backend.get_secret("CARDSIGHT_API_KEY") is None
        assert backend.delete_secret("CARDSIGHT_API_KEY") is False
    finally:
        for k in test_keys:
            try:
                backend.delete_secret(k)
            except Exception:
                pass


# ==============================================================================
# 2. 3-Tier Dynamic Cache TTL, Stack Deduplication & Force Refresh
# ==============================================================================
def test_dynamic_3tier_cache_ttl_classification() -> None:
    # 3d Hot: 2026 Rookie, Serial Numbered, Listed, Rip Card, Autograph
    assert classify_cache_ttl_tier({"Set": "2026 Topps Baseball", "Subset": "Base", "Attributes": "RC"}) == (TTL_TIER_HOT, 3)
    assert classify_cache_ttl_tier({"Set": "2024 Topps Baseball", "Subset": "Gold", "Print_Run": "2024"}) == (TTL_TIER_HOT, 3)
    assert classify_cache_ttl_tier({"Set": "2023 Topps Baseball", "Subset": "Base", "Status": "Listed"}) == (TTL_TIER_HOT, 3)
    assert classify_cache_ttl_tier({"Set": "2026 Topps Allen & Ginter", "Subset": "Rip Cards", "Card_Number": "RIP-1"}) == (TTL_TIER_HOT, 3)
    assert classify_cache_ttl_tier({"Set": "2022 Topps Chrome", "Subset": "Rookie Autographs", "Attributes": "AU"}) == (TTL_TIER_HOT, 3)

    # 7d Active: >= $5 Market Value, non-current-year Parallels, Graded Slabs
    assert classify_cache_ttl_tier({"Set": "2024 Topps Baseball", "Subset": "Base", "Player": "Shohei Ohtani"}, market_value=6.50) == (TTL_TIER_ACTIVE, 7)
    assert classify_cache_ttl_tier({"Set": "2024 Topps Baseball", "Subset": "Pink Foil", "Player": "Veteran"}, market_value=1.50) == (TTL_TIER_ACTIVE, 7)
    assert classify_cache_ttl_tier(
        {"Set": "2023 Topps Baseball", "Subset": "Base", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"},
        market_value=20.0,
    ) == (TTL_TIER_ACTIVE, 7)

    # 30d Stable: Unlisted <$5 Base commons and standard inserts
    assert classify_cache_ttl_tier({"Set": "2026 Topps Baseball", "Subset": "Base", "Player": "Common Player"}, market_value=0.35) == (TTL_TIER_STABLE, 30)
    assert classify_cache_ttl_tier({"Set": "2025 Topps Baseball", "Subset": "Stars of MLB", "Player": "Insert Player"}, market_value=1.25) == (TTL_TIER_STABLE, 30)


def test_stack_deduplication_10_copies_single_transport_and_force_refresh(tmp_path: Path) -> None:
    assert SPORTSCARDSPRO_RETIRED is True
    db_file = tmp_path / "stack_test.sqlite3"
    calls: list[dict[str, Any]] = []

    def _mock_transport(req: dict[str, Any]) -> list[dict[str, Any]]:
        calls.append(req)
        if req["source"] == "130point":
            return [
                {"title": "2026 Topps Baseball #150 Dylan Crews RC", "item_price": 3.50, "shipping_price": 0.99, "sale_date": "2026-12-01"},
                {"title": "2026 Topps #150 Dylan Crews Rookie RC", "item_price": 4.25, "shipping_price": 1.10, "sale_date": "2026-11-28"},
                {"title": "2026 Topps Baseball Dylan Crews #150 RC", "item_price": 3.99, "shipping_price": 0.00, "sale_date": "2026-11-20"},
            ]
        return []

    stack_cards = [
        {
            "SKU": f"10000{i:02d}",
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "150",
            "Player": "Dylan Crews",
            "Attributes": "RC",
            "Copy_Number": str(i),
            "Est_PSA": "10" if i == 1 else "9",
        }
        for i in range(1, 11)
    ]

    batch_out = price_card_batch(stack_cards, transport=_mock_transport, db_path=db_file)
    assert batch_out["total_cards"] == 10
    assert batch_out["unique_stacks"] == 1
    assert batch_out["network_lookups"] == 1
    assert len([c for c in calls if c["source"] == "130point"]) == 1
    assert len(batch_out["results"]) == 10

    # Copy 1 (Est_PSA 10) should have higher EV_PSA than Copy 2 (Est_PSA 9) despite sharing 1 market lookup
    r1 = batch_out["results_by_sku"]["1000001"]
    r2 = batch_out["results_by_sku"]["1000002"]
    assert r1["Market_Value"] == r2["Market_Value"]
    assert r1["EV_PSA"] > r2["EV_PSA"]

    # Subsequent single-card call hits SQLite cache with 0 new network calls
    cached_single = price_single_card(stack_cards[0], transport=_mock_transport, db_path=db_file)
    assert cached_single["cache_hit"] is True
    assert len([c for c in calls if c["source"] == "130point"]) == 1

    # force_refresh=True bypasses cache and triggers a fresh transport lookup
    refreshed = price_single_card(stack_cards[0], force_refresh=True, transport=_mock_transport, db_path=db_file)
    assert refreshed["cache_hit"] is False
    assert len([c for c in calls if c["source"] == "130point"]) == 2

    # Verify WAL pragma on SQLite database
    with sqlite3.connect(str(db_file)) as check_conn:
        mode = check_conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"


# ==============================================================================
# 3. Strict Bidirectional Comp Gate, Shipping Gouge, MAD Trimming & Recency
# ==============================================================================
def test_rip_card_bidirectional_comp_gate() -> None:
    unripped_card = {
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset": "Rip Cards",
        "Card_Number": "RIP-15",
        "Player": "Shohei Ohtani",
        "Print_Run": "99",
    }
    is_rip, status = detect_rip_card_info(unripped_card)
    assert (is_rip, status) == (True, "Unripped")

    # Unripped must allow "UNRIPPED" / "Not Ripped" and veto ripped/opened/torn/no mini
    ok_unrip = evaluate_comp_candidate(
        unripped_card,
        {"title": "2026 Topps Allen & Ginter Shohei Ohtani Rip Card #RIP-15 /99 UNRIPPED", "item_price": 185.0},
    )
    assert ok_unrip["accepted"] is True

    for bad_title in (
        "2026 Topps Allen & Ginter Shohei Ohtani Rip Card #RIP-15 /99 RIPPED",
        "2026 Allen & Ginter Shohei Ohtani #RIP-15 /99 Already Ripped No Mini",
        "2026 Allen & Ginter Shohei Ohtani #RIP-15 /99 Opened Torn Back",
    ):
        rej = evaluate_comp_candidate(unripped_card, {"title": bad_title, "item_price": 42.0})
        assert rej["accepted"] is False
        assert rej["veto_reason"] == "Vetoed: Ripped"

    # Ripped card must veto Unripped/Unopened/Factory Sealed and allow Ripped
    ripped_card = dict(unripped_card, Rip_Status="Ripped")
    rej_unrip = evaluate_comp_candidate(
        ripped_card,
        {"title": "2026 Topps Allen & Ginter Shohei Ohtani Rip Card #RIP-15 /99 UNRIPPED", "item_price": 185.0},
    )
    assert rej_unrip["accepted"] is False
    assert rej_unrip["veto_reason"] == "Vetoed: Unripped"

    ok_ripped = evaluate_comp_candidate(
        ripped_card,
        {"title": "2026 Topps Allen & Ginter Shohei Ohtani Rip Card #RIP-15 /99 Ripped No Mini", "item_price": 38.0},
    )
    assert ok_ripped["accepted"] is True


def test_bidirectional_parallel_serial_card_number_and_junk_vetoes() -> None:
    # 1. #CDVA-CCA /10 Autograph: vetoes Red Ink 1/1 and base #59
    cdva_card = {
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset": "Carte de Visite Autograph",
        "Card_Number": "CDVA-CCA",
        "Player": "Corbin Carroll",
        "Print_Run": "10",
        "Attributes": "AU, SN",
    }
    v_red = evaluate_comp_candidate(
        cdva_card,
        {"title": "2026 Allen & Ginter Corbin Carroll Carte de Visite Auto #CDVA-CCA Red Ink 1/1", "item_price": 450.0},
    )
    assert v_red["accepted"] is False
    assert v_red["veto_reason"] == "Vetoed: Red Ink 1/1"

    v_wrong_num = evaluate_comp_candidate(
        cdva_card,
        {"title": "2026 Topps Allen & Ginter Corbin Carroll #59 Base", "item_price": 1.25},
    )
    assert v_wrong_num["accepted"] is False
    assert v_wrong_num["veto_reason"] == "Vetoed: Wrong Card #59"

    ok_cdva = evaluate_comp_candidate(
        cdva_card,
        {"title": "2026 Topps Allen & Ginter Corbin Carroll Carte de Visite Autograph #CDVA-CCA 04/10", "item_price": 140.0},
    )
    assert ok_cdva["accepted"] is True

    # 2. Pink Holo Foil: vetoes Pink Diamante and /399
    pink_holo = {
        "Set": "2026 Topps Baseball",
        "Subset": "Pink Holo Foil",
        "Card_Number": "200",
        "Player": "Bobby Witt Jr",
    }
    v_diamante = evaluate_comp_candidate(
        pink_holo,
        {"title": "2026 Topps Baseball Bobby Witt Jr #200 Pink Diamante Foil", "item_price": 12.00},
    )
    assert v_diamante["accepted"] is False
    assert v_diamante["veto_reason"] == "Vetoed: Pink Diamante"

    v_serial = evaluate_comp_candidate(
        pink_holo,
        {"title": "2026 Topps Baseball Bobby Witt Jr #200 Pink Holo Foil /399", "item_price": 18.00},
    )
    assert v_serial["accepted"] is False
    assert v_serial["veto_reason"] == "Vetoed: Serial /399"

    ok_pink = evaluate_comp_candidate(
        pink_holo,
        {"title": "2026 Topps Baseball Bobby Witt Jr #200 Pink Holo Foil", "item_price": 8.50},
    )
    assert ok_pink["accepted"] is True

    # 3. [Base] card: vetoes parallels/variations, allows team name "Boston Red Sox", vetoes junk/slab/shipping gouge
    base_card = {
        "Set": "2026 Topps Baseball",
        "Subset": "Base",
        "Card_Number": "88",
        "Player": "Rafael Devers",
        "Team": "Boston Red Sox",
    }
    ok_red_sox = evaluate_comp_candidate(
        base_card,
        {"title": "2026 Topps Baseball #88 Rafael Devers Boston Red Sox", "item_price": 0.99, "shipping_price": 1.12},
    )
    assert ok_red_sox["accepted"] is True
    assert ok_red_sox["item_price"] == 0.99  # Pure item price only!

    v_gm = evaluate_comp_candidate(
        base_card,
        {"title": "2026 Topps Baseball #88 Rafael Devers Golden Mirror SSP", "item_price": 89.00},
    )
    assert v_gm["accepted"] is False
    assert "Parallel on Base" in v_gm["veto_reason"]

    v_pick = evaluate_comp_candidate(
        base_card,
        {"title": "2026 Topps Series 1 You Pick Complete Your Set #1-350 Rafael Devers #88", "item_price": 0.99},
    )
    assert v_pick["accepted"] is False
    assert v_pick["veto_reason"] == "Vetoed: Pick Your Card"

    v_cys = evaluate_comp_candidate(
        base_card,
        {"title": "2026 Topps Complete Your Set #88 Rafael Devers", "item_price": 0.99},
    )
    assert v_cys["accepted"] is False
    assert v_cys["veto_reason"] == "Vetoed: Complete Your Set"

    v_slab = evaluate_comp_candidate(
        base_card,
        {"title": "2026 Topps Baseball #88 Rafael Devers PSA 10 Gem Mint", "item_price": 29.99},
    )
    assert v_slab["accepted"] is False
    assert v_slab["veto_reason"] == "Vetoed: Graded Slab on Raw"

    v_gouge = evaluate_comp_candidate(
        base_card,
        {"title": "2026 Topps Baseball #88 Rafael Devers", "item_price": 0.99, "shipping_price": 9.99},
    )
    assert v_gouge["accepted"] is False
    assert v_gouge["veto_reason"] == "Vetoed: Shipping Gouge"


def test_mad_outlier_trimming_and_30d_2x_recency_weighting() -> None:
    ref_now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
    card = {
        "Set": "2026 Topps Chrome",
        "Subset": "Refractor",
        "Card_Number": "25",
        "Player": "Paul Skenes",
    }
    candidates = [
        {"title": "2026 Topps Chrome #25 Paul Skenes Refractor", "item_price": 10.00, "sale_date": "2026-10-05"},
        {"title": "2026 Topps Chrome #25 Paul Skenes Refractor", "item_price": 10.50, "sale_date": "2026-10-12"},
        {"title": "2026 Topps Chrome #25 Paul Skenes Refractor", "item_price": 14.00, "sale_date": "2026-11-28"},
        {"title": "2026 Topps Chrome #25 Paul Skenes Refractor", "item_price": 15.00, "sale_date": "2026-12-03"},
        # Shill/outlier listing to be trimmed by MAD
        {"title": "2026 Topps Chrome #25 Paul Skenes Refractor", "item_price": 249.99, "sale_date": "2026-11-20"},
    ]
    accepted, vetoed = filter_and_trim_comps(card, candidates, reference_now=ref_now)
    assert len(accepted) == 4
    assert any(v["veto_reason"] == "Vetoed: MAD Price Outlier" and v["item_price"] == 249.99 for v in vetoed)

    weights_by_price = {c["item_price"]: c["recency_weight"] for c in accepted}
    assert weights_by_price[10.00] == 1.0  # >30d ago
    assert weights_by_price[14.00] == 2.0  # <=30d ago
    assert weights_by_price[15.00] == 2.0  # <=30d ago

    weighted_dual = compute_dual_pricing(
        [c["item_price"] for c in accepted],
        comp_weights=[c["recency_weight"] for c in accepted],
        card=card,
    )
    unweighted_dual = compute_dual_pricing([c["item_price"] for c in accepted], card=card)
    # 2x weight on recent $14/$15 sales shifts Market_Value above unweighted 55th percentile
    assert weighted_dual["market_value"] > unweighted_dual["market_value"]


# ==============================================================================
# 4. CardSightAI Quota Governor, Scarcity Model, AI Deep-Comp & Pricing Policy
# ==============================================================================
def test_cardsight_quota_governor_bulk_batching_and_zero_quota_pop(tmp_path: Path) -> None:
    db_file = tmp_path / "quota.sqlite3"
    secret_vault.set_secret("CARDSIGHT_API_KEY", "cs_quota_test_key_123456")

    # 1. Common base card never burns single-card CardSight quota
    allowed_base, reason_base = can_spend_cardsight_quota(
        {"Set": "2026 Topps Baseball", "Subset": "Base", "Player": "Common Guy"},
        db_path=db_file,
    )
    assert allowed_base is False
    assert "Common base" in reason_base

    # 2. 0-quota population.card check
    pop_info = fetch_cardsight_population(
        {"Set": "2026 Topps Chrome", "Subset": "Refractor", "Card_Number": "1", "Player": "Star"},
        transport=lambda req: {"psa10_pop": 120, "total_pop": 600},
    )
    assert pop_info == {"psa10_pop": 120, "total_pop": 600, "gem_rate": 0.2}
    assert get_quota_status(db_path=db_file)["cardsight"]["used"] == 0

    # 3. Bulk pricing chunks 150 unique cards into 2 API calls (100 + 50) = 2 quota units
    bulk_calls = 0

    def _bulk_transport(req: dict[str, Any]) -> dict[str, Any]:
        nonlocal bulk_calls
        assert req["endpoint"] == "pricing.bulk"
        assert len(req["cards"]) <= 100
        bulk_calls += 1
        return {"prices": {c["stack_key"]: {"raw_price": 4.25} for c in req["cards"]}}

    cards_150 = [
        {"Set": "2026 Topps Chrome", "Subset": "Refractor", "Card_Number": str(i), "Player": f"Player {i}"}
        for i in range(1, 151)
    ]
    bulk_res = fetch_cardsight_bulk_pricing(cards_150, transport=_bulk_transport, db_path=db_file)
    assert bulk_calls == 2
    assert len(bulk_res) == 150
    assert get_quota_status(db_path=db_file)["cardsight"]["used"] == 2

    # 4. Advance usage into reserve buffer (used=655 => remaining=95 <= 100 reserve_buffer)
    increment_quota_usage("cardsight", 653, db_path=db_file)
    q_res = get_quota_status(db_path=db_file)["cardsight"]
    assert q_res["remaining"] == 95
    assert q_res["in_reserve"] is True

    parallel_card = {"Set": "2026 Topps Chrome", "Subset": "Gold Refractor", "Print_Run": "50", "Player": "Star"}
    assert can_spend_cardsight_quota(parallel_card, is_bulk=False, explicit_high_value=False, db_path=db_file)[0] is False
    assert can_spend_cardsight_quota(parallel_card, is_bulk=False, explicit_high_value=True, db_path=db_file)[0] is True
    assert can_spend_cardsight_quota(parallel_card, is_bulk=True, db_path=db_file)[0] is True


def test_tier4_log_print_run_interpolation_and_scarcity_curve(tmp_path: Path) -> None:
    db_file = tmp_path / "scarcity.sqlite3"
    record_scarcity_anchor(
        {"Player": "Jackson Chourio", "Set": "2026 Topps Baseball", "Subset": "Green Foil", "Print_Run": "99"},
        22.00,
        db_path=db_file,
    )
    record_scarcity_anchor(
        {"Player": "Jackson Chourio", "Set": "2026 Topps Baseball", "Subset": "Orange Foil", "Print_Run": "25"},
        68.00,
        db_path=db_file,
    )

    interp = estimate_scarcity_model_value(
        {"Player": "Jackson Chourio", "Set": "2026 Topps Baseball", "Subset": "Black", "Print_Run": "10"},
        db_path=db_file,
    )
    assert interp["method"] == "log_print_run_interpolation"
    assert interp["confidence"] == "interpolated_scarcity"
    assert interp["estimated_market_value"] > 68.00

    # Fallback scarcity curve monotonicity when no player anchors exist
    v_499 = estimate_scarcity_model_value({"Player": "New Prospect", "Set": "2026 Bowman", "Subset": "Refractor", "Print_Run": "499"}, db_path=db_file)["estimated_market_value"]
    v_50 = estimate_scarcity_model_value({"Player": "New Prospect", "Set": "2026 Bowman", "Subset": "Gold", "Print_Run": "50"}, db_path=db_file)["estimated_market_value"]
    v_5 = estimate_scarcity_model_value({"Player": "New Prospect", "Set": "2026 Bowman", "Subset": "Red", "Print_Run": "5"}, db_path=db_file)["estimated_market_value"]
    assert 1.50 <= v_499 < v_50 < v_5


def test_ai_deep_comp_analyst_grounded_search_and_schema_sync(tmp_path: Path) -> None:
    db_file = tmp_path / "ai_comp.sqlite3"
    secret_vault.set_secret("GEMINI_API_KEY", "gem_test_secret_hydrogen_8899")
    assert "gemini-4-hydrogen" in SUPPORTED_AI_COMP_MODELS

    captured_req: dict[str, Any] = {}

    def _mock_gemini_transport(req: dict[str, Any]) -> dict[str, Any]:
        captured_req.update(req)
        fenced_json = (
            "```json\n"
            + json.dumps(
                {
                    "market_value": 165.00,
                    "suggested_list_price": 215.00,
                    "projected_psa9": 240.00,
                    "projected_psa10": 420.00,
                    "confidence": "high",
                    "direct_comps": [
                        {
                            "title": "2026 Allen & Ginter Corbin Carroll Carte de Visite Auto #CDVA-CCA /10",
                            "price": 162.50,
                            "sale_date": "2026-11-29",
                            "source": "130point",
                            "url": "https://www.ebay.com/itm/1234567890",
                        }
                    ],
                    "lateral_comps": [
                        {
                            "title": "2026 Allen & Ginter Gunnar Henderson Carte de Visite Auto /10",
                            "price": 175.00,
                            "sale_date": "2026-11-18",
                            "relationship": "Same-Set Comparable Star /10",
                            "url": "https://www.ebay.com/itm/2234567890",
                        }
                    ],
                    "rationale": "Anchored by 1 exact /10 sale at $162.50 and comparable star /10 sales at $175.",
                }
            )
            + "\n```"
        )
        return {
            "candidates": [
                {
                    "content": {"parts": [{"text": fenced_json}]},
                    "groundingMetadata": {
                        "groundingChunks": [{"web": {"title": "130point Sales", "uri": "https://130point.com/sales/"}}]
                    },
                }
            ]
        }

    card = {
        "SKU": "1009999",
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset_Parallel": "Carte de Visite Autograph",
        "Card_Number": "CDVA-CCA",
        "Player": "Corbin Carroll",
        "Print_Run": "10",
        "Attributes": "AU, SN",
        "Est_PSA": "9.5",
    }
    res = run_ai_deep_comp(card, model_id="gemini-4-hydrogen", transport=_mock_gemini_transport, db_path=db_file)
    assert captured_req["headers"]["x-goog-api-key"] == "gem_test_secret_hydrogen_8899"
    assert captured_req["json"]["tools"] == [{"google_search": {}}]

    assert res["comp_tier"] == "ai_grounded_comp"
    assert res["model_id"] == "gemini-4-hydrogen"
    assert res["Market_Value"] >= 162.50
    assert res["Suggested_List_Price"] == 215.00
    assert res["Shipping_Tier"] == SHIPPING_TIER_GROUND  # >= $50 triggers Ground Advantage
    assert len(res["direct_comps"]) == 1
    assert len(res["lateral_comps"]) == 1
    assert get_quota_status(db_path=db_file)["gemini_grounded_search"]["used"] == 1

    # Audit drawer lookup returns persisted AI deep comp
    audit = get_card_valuation_audit("1009999", db_path=db_file)
    assert audit["SKU"] == "1009999"
    assert "AI Grounded Comp" in audit["Comp_Source"]


def test_pricing_policy_shipping_bundles_grading_ev_and_csv_persistence(tmp_path: Path) -> None:
    pol_path = tmp_path / "custom_policy.json"
    pol = save_pricing_policy({"marketplace_floors": {"collx": 0.99, "ebay": 1.25}}, path=pol_path)
    assert load_pricing_policy(path=pol_path)["marketplace_floors"]["ebay"] == 1.25

    # Dual pricing floors
    base_dual = compute_dual_pricing([], card={"Set": "2026 Topps", "Subset": "Base"}, marketplace="collx", policy=pol)
    assert base_dual["market_value"] == 0.20
    assert base_dual["collx_list_price"] == 0.99
    assert base_dual["ebay_list_price"] == 1.25

    sn_dual = compute_dual_pricing([], card={"Set": "2026 Topps", "Subset": "Gold", "Print_Run": "2026"}, policy=pol)
    assert sn_dual["market_value"] == 1.50
    assert sn_dual["suggested_list_price"] >= 2.00

    # PWE vs USPS Ground Advantage
    pwe = calculate_shipping_tier(12.00, card={"Set": "2026 Topps", "Subset": "Base"}, card_count=1, policy=pol)
    assert pwe["shipping_tier"] == SHIPPING_TIER_PWE
    assert 0.78 <= pwe["shipping_cost_est"] <= 3.83

    ga_val = calculate_shipping_tier(55.00, card={"Set": "2026 Topps", "Subset": "Gold"}, card_count=1, policy=pol)
    assert ga_val["shipping_tier"] == SHIPPING_TIER_GROUND
    assert 5.90 <= ga_val["shipping_cost_est"] <= 12.00

    ga_slab = calculate_shipping_tier(
        20.00,
        card={"Set": "2026 Topps", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "9"},
        policy=pol,
    )
    assert ga_slab["shipping_tier"] == SHIPPING_TIER_GROUND

    # Bundle discount tiers (1 -> 0%, 3 -> 10%, 5 -> 15%, 10 -> 25%)
    b1 = calculate_bundle_and_net_profit(0.99, card_count=1, policy=pol)
    b3 = calculate_bundle_and_net_profit(1.50, card_count=3, policy=pol)
    b5 = calculate_bundle_and_net_profit(1.50, card_count=5, policy=pol)
    b10 = calculate_bundle_and_net_profit(1.50, card_count=10, policy=pol)
    assert b1["requires_bundle_min_order"] is True
    assert (b1["discount_pct"], b3["discount_pct"], b5["discount_pct"], b10["discount_pct"]) == (0.0, 10.0, 15.0, 25.0)
    assert isinstance(b5["Net_Pocket_Profit"], float)

    # All 4 Grading EV Action Badges: 💎 Grade, 💵 Sell Raw, 📦 Bundle Base, ⚠️ Pop Trap
    ev_grade = calculate_grading_ev_and_roi(25.0, projected_psa9=45.0, projected_psa10=140.0, est_psa=9.5, policy=pol)
    assert ev_grade["Recommended_Action"] == ACTION_GRADE

    ev_bundle = calculate_grading_ev_and_roi(0.25, projected_psa9=8.0, projected_psa10=18.0, est_psa=8.5, policy=pol)
    assert ev_bundle["Recommended_Action"] == ACTION_BUNDLE_BASE

    ev_raw = calculate_grading_ev_and_roi(12.0, projected_psa9=18.0, projected_psa10=32.0, est_psa=8.5, policy=pol)
    assert ev_raw["Recommended_Action"] == ACTION_SELL_RAW

    ev_trap = calculate_grading_ev_and_roi(
        8.0,
        projected_psa9=15.0,
        projected_psa10=48.0,
        est_psa=9.5,
        psa10_pop=1800,
        total_pop=9000,  # 20% gem rate + 1800 pop + PSA 9 loses money after fee
        policy=pol,
    )
    assert ev_trap["Recommended_Action"] == ACTION_POP_TRAP

    # CSV persistence helper check on isolated temp CSV
    inv_csv = tmp_path / "Inventory.csv"
    pd.DataFrame([{"SKU": "1000500", "Set": "2026 Topps", "Subset": "Base", "Card Number": "1", "Player": "Test"}]).to_csv(
        inv_csv, index=False
    )
    priced = price_single_card({"SKU": "1000500", "Set": "2026 Topps", "Subset": "Base", "Card Number": "1", "Player": "Test"}, offline_only=True)
    upd = apply_valuation_to_inventory_and_batches({"1000500": priced}, inventory_path=inv_csv)
    assert upd["inventory_rows_updated"] == 1
    reloaded = pd.read_csv(inv_csv, dtype=str)
    assert float(reloaded.loc[0, "Raw_Price"]) == priced["Raw_Price"]
    assert reloaded.loc[0, "Recommended_Action"] == priced["Recommended_Action"]


def test_step0_schema_aliases_html_best_offer_parser_and_ebay_browse_floor(tmp_path: Path) -> None:
    db_file = tmp_path / "step0.sqlite3"
    secret_vault.set_secret("EBAY_CLIENT_ID", "ebay_cid_test_123456")
    secret_vault.set_secret("EBAY_CLIENT_SECRET", "ebay_csec_test_654321")

    sample_html = """
    <table>
      <tr>
        <td><a href="https://www.ebay.com/itm/99887766">2026 Topps Baseball #101 Gunnar Henderson Gold /2026</a></td>
        <td>Listed $55.00 - Best Offer Accepted: $42.50 + $4.50 shipping Sold Nov 30, 2026</td>
      </tr>
    </table>
    """

    def _transport(req: dict[str, Any]) -> Any:
        if req["source"] == "130point":
            return {"html": sample_html}
        if req["source"] == "ebay_browse":
            return {
                "itemSummaries": [
                    {"title": "2026 Topps Baseball #101 Gunnar Henderson Gold /2026", "price": {"value": "46.00"}, "itemWebUrl": "https://www.ebay.com/itm/111"},
                    {"title": "2026 Topps Baseball #101 Gunnar Henderson Base", "price": {"value": "0.99"}, "itemWebUrl": "https://www.ebay.com/itm/222"},
                ]
            }
        return {}

    # Pass Inventory.csv style column names (`Subset`, `Card Number`, `Print Run`)
    card_inv_style = {
        "SKU": "1000777",
        "Set": "2026 Topps Baseball",
        "Subset": "Gold",
        "Card Number": "101",
        "Player": "Gunnar Henderson",
        "Print Run": "2026",
    }
    res = price_single_card(card_inv_style, transport=_transport, db_path=db_file)
    assert res["Comp_Count"] == 1
    assert res["accepted_comps"][0]["item_price"] == 42.50  # Best offer accepted, no shipping added
    assert res["active_bin_floor"] == 46.00  # Base $0.99 vetoed on Gold /2026
    assert res["active_bin_count"] == 1

    required_canonical = (
        "Raw_Price", "Rec_Sale_Price", "Min_Sale_Price", "Valuation_Source",
        "PSA_9_Price", "BGS_9_5_Price", "PSA_10_Price", "Est_Graded_PSA", "Est_Graded_BGS",
        "EV_PSA", "EV_BGS", "Best_Grader", "Max_Net_Gain", "Recommended_Action",
    )
    required_v29 = (
        "Market_Value", "Est_Value", "Suggested_List_Price", "Comp_Source",
        "Projected_PSA9", "Projected_PSA10", "Shipping_Tier", "Shipping_Cost_Est",
        "Rip_Status", "Is_Rip_Card", "Net_Pocket_Profit", "Grading_Net_EV",
        "Grading_Net_Gain", "Grading_ROI_Pct", "Cache_TTL_Tier", "Comp_Count", "Comp_Confidence",
    )
    for k in required_canonical + required_v29:
        assert k in res, f"Missing required schema key {k}"

