from __future__ import annotations

import copy
from pathlib import Path

import pytest

import Core.config as cfg
import Core.marketplace_hub as mh


@pytest.fixture
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    return data_dir


# ==============================================================================
# 1. CONNECTORS & REGISTRY (OFFLINE / SANDBOX GUARANTEE)
# ==============================================================================

def test_connector_registry_and_all_four_connectors():
    assert set(mh.CONNECTOR_REGISTRY.keys()) == {
        "ebay",
        "card_dealer_pro",
        "collx",
        "custom",
    }

    ebay = mh.get_connector("ebay")
    cdp = mh.get_connector("card_dealer_pro")
    collx = mh.get_connector("collx")
    custom = mh.get_connector("my_shop", config={"name": "My Shop", "integration_mode": "custom"})

    assert isinstance(ebay, mh.EbayConnector)
    assert isinstance(cdp, mh.CardDealerProConnector)
    assert isinstance(collx, mh.CollxConnector)
    assert isinstance(custom, mh.CustomMarketplaceConnector)
    assert custom.platform_id == "my_shop"
    assert custom.display_name == "My Shop"

    sample_item = {
        "sku": "1000001",
        "card_title": "2024 Topps Chrome #150 Shohei Ohtani",
        "current_price": 25.0,
        "target_price": 29.99,
    }

    for conn in (ebay, cdp, collx, custom):
        assert isinstance(conn.capabilities, dict)
        assert set(conn.capabilities.keys()) == set(mh.CAPABILITY_KEYS)

        for method_name, expected_action in (
            ("post_listing", "post"),
            ("refresh_listing", "refresh"),
            ("update_price", "reprice"),
            ("delist", "delist"),
        ):
            res = getattr(conn, method_name)(sample_item, {"sandbox_mode": True})
            assert res["ok"] is True
            assert res["simulated"] is True
            assert res["sandbox_mode"] is True
            assert res["live_executed"] is False
            assert res["action"] == expected_action
            assert res["sku"] == "1000001"
            assert res["external_listing_id"].startswith("sim-")

        # Even if sandbox_mode=False, foundation connectors must stay 100% offline
        live_res = conn.post_listing(sample_item, {"sandbox_mode": False})
        assert live_res["ok"] is False
        assert live_res["simulated"] is False
        assert live_res["sandbox_mode"] is False
        assert live_res["live_executed"] is False
        assert live_res["error"] == "live_adapter_not_wired"

    with pytest.raises(ValueError):
        mh.get_connector("")


def test_connector_validate_config():
    ebay = mh.get_connector("ebay")
    v_sandbox = ebay.validate_config({"sandbox_mode": True, "integration_mode": "official_api", "credentials": {}})
    assert v_sandbox["valid"] is True
    assert v_sandbox["status"] == "sandbox_ready"

    v_live_missing = ebay.validate_config({"sandbox_mode": False, "integration_mode": "official_api", "credentials": {}})
    assert v_live_missing["valid"] is False
    assert v_live_missing["status"] == "not_configured"
    assert len(v_live_missing["errors"]) >= 1

    v_live_ready = ebay.validate_config(
        {
            "sandbox_mode": False,
            "integration_mode": "official_api",
            "credentials": {
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        }
    )
    assert v_live_ready["valid"] is True
    assert v_live_ready["status"] == "connected"


# ==============================================================================
# 2. PLATFORM CONFIG STORE, CUSTOM CRUD & SECRET MASKING
# ==============================================================================

def test_default_builtins_seeded_and_custom_crud(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"
    loaded = mh.load_marketplace_config(path=cfg_path)
    ids = [p["id"] for p in loaded["platforms"]]
    assert ids == ["ebay", "card_dealer_pro", "collx"]
    for p in loaded["platforms"]:
        assert p["is_builtin"] is True
        assert p["enabled"] is False
        assert p["sandbox_mode"] is True
        assert p["require_manual_approval"] is True

    # Add custom platform
    created = mh.add_custom_marketplace(
        {
            "name": "MySlabs Local",
            "integration_mode": "custom",
            "enabled": True,
            "credentials": {"api_key": "super-secret-9876"},
            "automation_rules": {"markup_pct": 12.5, "min_floor_price": 5.0},
        },
        path=cfg_path,
    )
    assert created["id"] == "myslabs_local"
    assert created["is_builtin"] is False
    assert created["enabled"] is True
    assert created["credentials"]["api_key"] == "••••9876"
    assert created["automation_rules"]["markup_pct"] == 12.5
    assert cfg_path.exists()

    # Duplicate custom ID rejected
    with pytest.raises(ValueError, match="already exists"):
        mh.add_custom_marketplace({"id": "myslabs_local", "name": "Dup"}, path=cfg_path)

    # Reserved built-in ID rejected
    with pytest.raises(ValueError, match="built-in"):
        mh.add_custom_marketplace({"id": "ebay", "name": "Fake eBay"}, path=cfg_path)

    # Built-in deletion rejected
    with pytest.raises(ValueError, match="Cannot delete built-in"):
        mh.delete_custom_marketplace("ebay", path=cfg_path)

    # Delete custom platform succeeds
    del_res = mh.delete_custom_marketplace("myslabs_local", path=cfg_path)
    assert del_res["deleted"] is True
    assert mh.get_marketplace_platform("myslabs_local", path=cfg_path) is None


def test_config_validation_errors(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"

    with pytest.raises(ValueError):
        mh.add_custom_marketplace({"name": ""}, path=cfg_path)

    with pytest.raises(ValueError):
        mh.add_custom_marketplace({"id": "x", "name": "Too Short ID"}, path=cfg_path)

    with pytest.raises(ValueError, match="integration_mode"):
        mh.add_custom_marketplace(
            {"id": "bad_mode", "name": "Bad Mode", "integration_mode": "magic_api"},
            path=cfg_path,
        )

    with pytest.raises(ValueError, match="min_floor_price"):
        mh.update_marketplace_config(
            "ebay",
            {"automation_rules": {"min_floor_price": -2.0}},
            path=cfg_path,
        )

    with pytest.raises(ValueError, match="refresh_interval_days"):
        mh.update_marketplace_config(
            "ebay",
            {"automation_rules": {"refresh_interval_days": 0}},
            path=cfg_path,
        )

    with pytest.raises(ValueError, match="not found"):
        mh.update_marketplace_config("nonexistent_market", {"enabled": True}, path=cfg_path)


def test_credential_masking_and_secret_preservation(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"

    updated = mh.update_marketplace_config(
        "ebay",
        {
            "credentials": {
                "client_id": "prod-client-1234",
                "client_secret": "abcd",
                "refresh_token": "tok-xyz-9999",
            }
        },
        path=cfg_path,
        mask_secrets=True,
    )
    assert updated["credentials"]["client_id"] == "••••1234"
    assert updated["credentials"]["client_secret"] == "••••••••"
    assert updated["credentials"]["refresh_token"] == "••••9999"

    # Raw secrets stored on disk
    unmasked = mh.get_marketplace_platform("ebay", path=cfg_path, mask_secrets=False)
    assert unmasked["credentials"]["client_id"] == "prod-client-1234"
    assert unmasked["credentials"]["client_secret"] == "abcd"
    assert unmasked["credentials"]["refresh_token"] == "tok-xyz-9999"

    # Re-saving masked placeholders via update_marketplace_config MUST preserve stored secrets
    mh.update_marketplace_config(
        "ebay",
        {
            "enabled": True,
            "credentials": {
                "client_id": "••••1234",
                "client_secret": "••••••••",
                "refresh_token": "new-tok-5678",
            },
        },
        path=cfg_path,
    )
    after_update = mh.get_marketplace_platform("ebay", path=cfg_path, mask_secrets=False)
    assert after_update["enabled"] is True
    assert after_update["credentials"]["client_id"] == "prod-client-1234"
    assert after_update["credentials"]["client_secret"] == "abcd"
    assert after_update["credentials"]["refresh_token"] == "new-tok-5678"

    # Re-saving masked config via save_marketplace_config also preserves raw secrets
    masked_store = mh.load_marketplace_config(path=cfg_path, mask_secrets=True)
    mh.save_marketplace_config(masked_store, path=cfg_path)
    after_save = mh.get_marketplace_platform("ebay", path=cfg_path, mask_secrets=False)
    assert after_save["credentials"]["client_id"] == "prod-client-1234"
    assert after_save["credentials"]["refresh_token"] == "new-tok-5678"


# ==============================================================================
# 3. QUEUE ACTIONS, MANUAL APPROVAL GATING & DRY-RUN DISPATCH
# ==============================================================================

def test_queue_approval_gating_and_lifecycle_actions(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"
    q_path = isolated_data_dir / "marketplace_queue.json"

    # ebay keeps require_manual_approval=True; set card_dealer_pro to False
    mh.update_marketplace_config("card_dealer_pro", {"require_manual_approval": False}, path=cfg_path)

    enq = mh.enqueue_marketplace_actions(
        [
            {
                "action": "post",
                "platform_id": "ebay",
                "sku": "SKU-001",
                "card_title": "Ohtani Chrome",
                "current_price": 20.0,
                "target_price": 25.0,
            },
            {
                "action": "reprice",
                "platform_id": "card_dealer_pro",
                "sku": "SKU-002",
                "card_title": "Judge Refractor",
                "current_price": 40.0,
                "target_price": 48.0,
                "scheduled_for": "2026-12-05T12:00:00Z",
            },
            {
                "action": "refresh",
                "platform_id": "ebay",
                "sku": "SKU-003",
                "card_title": "Soto Base",
            },
            {
                "action": "delist",
                "platform_id": "collx",
                "sku": "SKU-004",
                "card_title": "Witt Jr RC",
            },
        ],
        config_path=cfg_path,
        queue_path=q_path,
    )
    assert enq["enqueued_count"] == 4
    it1, it2, it3, it4 = enq["enqueued_items"]

    assert it1["approval_status"] == "pending_approval"
    assert it1["execution_status"] == "queued"

    assert it2["approval_status"] == "approved"
    assert it2["execution_status"] == "scheduled"
    assert it2["scheduled_for"] == "2026-12-05T12:00:00+00:00"

    # Approve it1, pause it3, cancel it4
    app_res = mh.approve_queue_items([it1["id"]], queue_path=q_path)
    assert app_res["updated_ids"] == [it1["id"]]

    pause_res = mh.pause_queue_items([it3["id"]], queue_path=q_path)
    assert pause_res["updated_ids"] == [it3["id"]]

    cancel_res = mh.cancel_queue_items([it4["id"]], queue_path=q_path)
    assert cancel_res["updated_ids"] == [it4["id"]]

    # Delete cancelled item
    del_res = mh.delete_queue_items([it4["id"]], queue_path=q_path)
    assert del_res["deleted_count"] == 1
    assert len(mh.load_marketplace_queue(path=q_path)["items"]) == 3


def test_dry_run_dispatch_enforces_approval_schedule_and_audit_log(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"
    q_path = isolated_data_dir / "marketplace_queue.json"

    mh.update_marketplace_config("card_dealer_pro", {"require_manual_approval": False}, path=cfg_path)

    enq = mh.enqueue_marketplace_actions(
        [
            # Approved + queued -> SHOULD dispatch
            {"action": "post", "platform_id": "card_dealer_pro", "sku": "S1", "target_price": 15.0},
            # Approved + past scheduled -> SHOULD dispatch
            {
                "action": "reprice",
                "platform_id": "card_dealer_pro",
                "sku": "S2",
                "current_price": 20.0,
                "target_price": 25.0,
                "scheduled_for": "2026-12-01T10:00:00Z",
            },
            # Approved + future scheduled -> SHOULD skip (future)
            {
                "action": "refresh",
                "platform_id": "card_dealer_pro",
                "sku": "S3",
                "scheduled_for": "2026-12-10T10:00:00Z",
            },
            # Unapproved (ebay default) -> SHOULD skip (unapproved)
            {"action": "post", "platform_id": "ebay", "sku": "S4", "target_price": 30.0},
            # Approved then paused -> SHOULD skip (paused)
            {"action": "delist", "platform_id": "card_dealer_pro", "sku": "S5"},
        ],
        config_path=cfg_path,
        queue_path=q_path,
    )
    items = enq["enqueued_items"]
    mh.pause_queue_items([items[4]["id"]], queue_path=q_path)

    res = mh.run_dry_run_dispatch(
        now_iso="2026-12-02T00:00:00Z",
        config_path=cfg_path,
        queue_path=q_path,
    )
    assert res["dispatched_count"] == 2
    assert {d["sku"] for d in res["dispatched_items"]} == {"S1", "S2"}
    assert res["skipped_unapproved"] == 1
    assert res["skipped_future_scheduled"] == 1
    assert res["skipped_paused"] == 1
    assert res["skipped_other"] == 0

    for d in res["dispatched_items"]:
        assert d["execution_status"] == "simulated_done"
        assert d["simulated_at"] == "2026-12-02T00:00:00+00:00"
        assert d["last_result"]["simulated"] is True
        assert d["last_result"]["live_executed"] is False

    dispatch_logs = [e for e in res["activity_log"] if e["event"] == "dry_run_dispatch"]
    assert len(dispatch_logs) == 2

    # Advance time past S3's scheduled_for and dispatch again -> only S3 runs
    res2 = mh.run_dry_run_dispatch(
        now_iso="2026-12-11T00:00:00Z",
        config_path=cfg_path,
        queue_path=q_path,
    )
    assert res2["dispatched_count"] == 1
    assert res2["dispatched_items"][0]["sku"] == "S3"
    # S1 and S2 are now simulated_done -> counted as skipped_other
    assert res2["skipped_other"] == 2
    assert res2["skipped_unapproved"] == 1
    assert res2["skipped_paused"] == 1


# ==============================================================================
# 4. AUTO-REPRICING ENGINE
# ==============================================================================

def test_evaluate_reprice_candidates_rules_overrides_and_inactive_exclusion(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"
    mh.update_marketplace_config(
        "ebay",
        {
            "automation_rules": {
                "markup_pct": 10.0,
                "min_floor_price": 5.0,
                "min_reprice_delta_pct": 5.0,
            }
        },
        path=cfg_path,
    )

    inventory = [
        # 1. Raw card: market=20 -> proposed=22, current=18 -> +22.22% -> CANDIDATE
        {
            "SKU": "1001",
            "Status": "In Stock",
            "Set": "2024 Topps Chrome",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Raw_Price": "20.00",
            "PSA_10_Price": "250.00",
            "Listing_Price": "18.00",
        },
        # 2. Graded PSA 10: market=100 -> proposed=110, current=108 -> +1.85% (<5% delta) -> SKIPPED
        {
            "SKU": "1002",
            "Status": "In Stock",
            "Set": "2024 Topps Chrome",
            "Card Number": "99",
            "Player": "Aaron Judge",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "Raw_Price": "10.00",
            "PSA_10_Price": "100.00",
            "Listing_Price": "108.00",
        },
        # 3. Graded PSA 9 with custom comp override: effective=60 -> proposed=66, current=50 -> +32% -> CANDIDATE
        {
            "SKU": "1003",
            "Status": "Listed",
            "Set": "2024 Topps Chrome",
            "Card Number": "50",
            "Player": "Bobby Witt Jr.",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "9",
            "PSA_9_Price": "40.00",
            "List_Price": "50.00",
        },
        # 4. Cheap raw card hitting min_floor_price: market=2 -> raw_proposed=2.20 -> floor=5.00 -> CANDIDATE
        {
            "SKU": "1004",
            "Status": "In Stock",
            "Set": "2024 Topps",
            "Card Number": "1",
            "Player": "Common Player",
            "Raw_Price": "2.00",
            "Asking_Price": "3.00",
        },
        # 5. Sold card -> MUST be excluded
        {
            "SKU": "1005",
            "Status": "Sold",
            "Set": "2024 Topps",
            "Card Number": "2",
            "Player": "Sold Player",
            "Raw_Price": "50.00",
            "Listing_Price": "20.00",
        },
        # 6. Manual override on raw card without current listing price -> CANDIDATE (delta_usd=None)
        {
            "SKU": "1006",
            "Status": "In Stock",
            "Set": "2024 Bowman",
            "Card Number": "10",
            "Player": "Paul Skenes",
            "Raw_Price": "15.00",
        },
    ]
    inv_snapshot = copy.deepcopy(inventory)

    overrides = {
        "manual_values": {
            "1006": {"amount": 40.0, "source": "Manual Entry", "updated_at": "2026-12-01T00:00:00Z"}
        },
        "custom_comps": {
            "1003": {
                "effective_value": 60.0,
                "source": "Comp: 2024 Chrome Witt PSA 9",
                "updated_at": "2026-12-01T00:00:00Z",
            }
        },
    }

    result = mh.evaluate_reprice_candidates(
        inventory,
        overrides=overrides,
        platform_id="ebay",
        config_path=cfg_path,
    )

    # Inventory must never be mutated
    assert inventory == inv_snapshot

    assert result["platform_id"] == "ebay"
    assert result["evaluated_count"] == 5  # SKU 1005 Sold excluded before evaluation
    assert result["candidate_count"] == 4
    assert result["skipped_count"] == 2  # SKU 1005 (Sold) + SKU 1002 (delta < 5%)

    by_sku = {c["sku"]: c for c in result["candidates"]}
    assert set(by_sku.keys()) == {"1001", "1003", "1004", "1006"}

    # Raw card never inflated to PSA 10
    assert by_sku["1001"]["state"] == "raw"
    assert by_sku["1001"]["market_value"] == 20.0
    assert by_sku["1001"]["proposed_price"] == 22.0
    assert by_sku["1001"]["delta_usd"] == 4.0
    assert by_sku["1001"]["floor_applied"] is False

    # Graded card with comp override
    assert by_sku["1003"]["state"] == "graded"
    assert by_sku["1003"]["grade_label"] == "PSA 9"
    assert by_sku["1003"]["market_value"] == 60.0
    assert by_sku["1003"]["proposed_price"] == 66.0
    assert by_sku["1003"]["market_source"] == "Comp: 2024 Chrome Witt PSA 9"

    # Floor price applied
    assert by_sku["1004"]["proposed_price"] == 5.0
    assert by_sku["1004"]["floor_applied"] is True

    # Manual override without current list price
    assert by_sku["1006"]["market_value"] == 40.0
    assert by_sku["1006"]["proposed_price"] == 44.0
    assert by_sku["1006"]["current_list_price"] is None
    assert by_sku["1006"]["delta_usd"] is None


# ==============================================================================
# 5. OVERVIEW AGGREGATOR
# ==============================================================================

def test_build_marketplace_overview_summary_accuracy(isolated_data_dir: Path):
    cfg_path = isolated_data_dir / "marketplace_config.json"
    q_path = isolated_data_dir / "marketplace_queue.json"

    mh.update_marketplace_config(
        "ebay",
        {"enabled": True, "credentials": {"client_secret": "top-secret-4321"}},
        path=cfg_path,
    )
    mh.add_custom_marketplace({"name": "Whatnot Shop", "enabled": True}, path=cfg_path)

    mh.enqueue_marketplace_actions(
        [
            {"action": "post", "platform_id": "ebay", "sku": "A1", "target_price": 10.0},
            {
                "action": "post",
                "platform_id": "whatnot_shop",
                "sku": "A2",
                "target_price": 20.0,
                "scheduled_for": "2026-12-20T18:00:00Z",
            },
        ],
        config_path=cfg_path,
        queue_path=q_path,
    )

    overview = mh.build_marketplace_overview(
        inventory_records=[
            {"SKU": "A1", "Status": "In Stock"},
            {"SKU": "A2", "Status": "Sold"},
        ],
        config_path=cfg_path,
        queue_path=q_path,
    )

    summary = overview["summary"]
    assert summary["total_platforms"] == 4
    assert summary["builtin_platforms"] == 3
    assert summary["custom_platforms"] == 1
    assert summary["enabled_platforms"] == 2
    assert summary["sandbox_platforms"] == 4
    assert summary["total_queue_items"] == 2
    assert summary["pending_approval_count"] == 2
    assert summary["scheduled_drops_count"] == 1
    assert summary["by_execution_status"]["queued"] == 1
    assert summary["by_execution_status"]["scheduled"] == 1
    assert summary["active_inventory_count"] == 1

    # Secrets must be masked in overview
    ebay_plat = next(p for p in overview["platforms"] if p["id"] == "ebay")
    assert ebay_plat["credentials"]["client_secret"] == "••••4321"
    assert len(overview["scheduled_drops"]) == 1
    assert overview["scheduled_drops"][0]["sku"] == "A2"
    assert len(overview["recent_activity"]) >= 2
