from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import Core.collx_messaging as cm
import Core.config as cfg


def test_default_seeding_and_summary(tmp_path: Path) -> None:
    store_path = tmp_path / "collx_messaging.json"
    state = cm.load_collx_messaging_state(path=store_path)

    assert store_path.exists()
    assert state["version"] == 1
    assert state["settings"] == {
        "enabled": False,
        "sandbox_mode": True,
        "require_manual_approval": True,
        "daily_send_cap": 25,
        "min_delay_seconds": 45,
        "dedupe_window_hours": 72,
        "quiet_hours_start": "21:00",
        "quiet_hours_end": "09:00",
    }
    ids = [t["id"] for t in state["templates"]]
    assert ids == [
        "new_offer_followup",
        "bundle_deal_pitch",
        "price_drop_alert",
        "liked_card_outreach",
        "post_sale_thank_you",
    ]
    assert all(t["is_default"] is True for t in state["templates"])
    assert "{buyer_name}" in cm.PLACEHOLDER_TOKENS
    assert "{tracking_number}" in cm.PLACEHOLDER_TOKENS
    assert state["summary"] == {
        "total_outbox": 0,
        "pending_approval_count": 0,
        "approved_count": 0,
        "sent_count": 0,
        "simulated_sent_count": 0,
        "rejected_count": 0,
        "sent_today_count": 0,
        "daily_remaining": 25,
        "template_count": 5,
    }


def test_template_crud_and_reset(tmp_path: Path) -> None:
    store_path = tmp_path / "collx_messaging.json"

    created = cm.save_template(
        {
            "id": "graded_slab_pitch",
            "name": "Graded Slab Pitch",
            "category": "slabs",
            "description": "Follow up on PSA/BGS slabs",
            "body": "Hi {buyer_name}, {card_title} is {list_price}.",
        },
        path=store_path,
    )
    assert created["id"] == "graded_slab_pitch"
    assert created["is_default"] is False

    updated = cm.save_template(
        {
            "id": "graded_slab_pitch",
            "name": "Graded Slab Pitch v2",
            "body": "Hey {buyer_name}, {card_title} is now {offer_price}.",
        },
        path=store_path,
    )
    assert updated["name"] == "Graded Slab Pitch v2"

    # Modify a default template, then reset defaults while preserving custom template
    cm.save_template(
        {
            "id": "new_offer_followup",
            "name": "Modified Default",
            "body": "Changed body",
        },
        path=store_path,
    )
    reset_res = cm.reset_default_templates(path=store_path)
    assert reset_res["reset_count"] == 5
    assert reset_res["template_count"] == 6
    ids = {t["id"] for t in reset_res["templates"]}
    assert "graded_slab_pitch" in ids
    restored = next(t for t in reset_res["templates"] if t["id"] == "new_offer_followup")
    assert restored["name"] == "New Offer Follow-Up"

    del_res = cm.delete_template("graded_slab_pitch", path=store_path)
    assert del_res["deleted"] is True
    assert del_res["template_count"] == 5

    del_missing = cm.delete_template("does_not_exist", path=store_path)
    assert del_missing["deleted"] is False


def test_render_collx_template_safe_placeholders() -> None:
    tpl = (
        "Hi {buyer_name}, {card_title} ({set_name}) by {player} is {offer_price} "
        "vs {list_price}. Unknown: {unknown_token}. Braces: { unclosed or {bad!fmt}."
    )
    rendered = cm.render_collx_template(
        tpl,
        {
            "buyer_name": "Alex",
            "card_title": "1993 SP #279 Derek Jeter",
            "list_price": "$45.00",
            "offer_price": "$38.00",
            "extra_unused": "ignored",
        },
    )
    assert "Hi Alex, 1993 SP #279 Derek Jeter () by  is $38.00 vs $45.00." in rendered
    assert "Unknown: ." in rendered
    assert "{ unclosed or {bad!fmt}." in rendered


def test_settings_validation_and_quiet_hours(tmp_path: Path) -> None:
    store_path = tmp_path / "collx_messaging.json"

    updated = cm.update_collx_settings(
        {
            "enabled": True,
            "daily_send_cap": 10,
            "min_delay_seconds": 30,
            "dedupe_window_hours": 48,
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "08:30",
        },
        path=store_path,
    )
    assert updated["enabled"] is True
    assert updated["daily_send_cap"] == 10
    assert updated["quiet_hours_start"] == "22:00"
    assert updated["quiet_hours_end"] == "08:30"

    with pytest.raises(ValueError):
        cm.update_collx_settings({"daily_send_cap": 0}, path=store_path)
    with pytest.raises(ValueError):
        cm.update_collx_settings({"min_delay_seconds": -1}, path=store_path)
    with pytest.raises(ValueError):
        cm.update_collx_settings({"dedupe_window_hours": -5}, path=store_path)
    with pytest.raises(ValueError):
        cm.update_collx_settings({"quiet_hours_start": "25:00"}, path=store_path)

    # Overnight quiet hours: 21:00 -> 09:00
    assert cm.is_within_quiet_hours(datetime(2026, 5, 1, 22, 30, tzinfo=timezone.utc), "21:00", "09:00") is True
    assert cm.is_within_quiet_hours(datetime(2026, 5, 2, 8, 59, tzinfo=timezone.utc), "21:00", "09:00") is True
    assert cm.is_within_quiet_hours(datetime(2026, 5, 2, 9, 0, tzinfo=timezone.utc), "21:00", "09:00") is False
    assert cm.is_within_quiet_hours(datetime(2026, 5, 2, 14, 0, tzinfo=timezone.utc), "21:00", "09:00") is False

    # Same-day quiet hours: 12:00 -> 14:00
    assert cm.is_within_quiet_hours("2026-05-02T12:30:00Z", "12:00", "14:00") is True
    assert cm.is_within_quiet_hours("2026-05-02T14:00:00Z", "12:00", "14:00") is False


def test_buyer_cooldown_enforcement_and_overrides(tmp_path: Path) -> None:
    store_path = tmp_path / "collx_messaging.json"

    first = cm.enqueue_collx_message(
        buyer_handle="@CardCollector99",
        template_id="liked_card_outreach",
        context={"card_title": "2024 Topps Chrome #1", "list_price": "$12.00"},
        sku="SKU-001",
        now_iso="2026-05-01T12:00:00Z",
        path=store_path,
    )
    assert first["status"] == "pending_approval"
    assert first["cooldown_override"] is False

    # Same buyer (different case, no @) within 72h window -> blocked
    with pytest.raises(cm.CooldownBlockedError) as exc_info:
        cm.enqueue_collx_message(
            buyer_handle="cardcollector99",
            template_id="price_drop_alert",
            now_iso="2026-05-02T12:00:00Z",
            path=store_path,
        )
    assert exc_info.value.details["normalized_handle"] == "cardcollector99"
    assert exc_info.value.details["hours_elapsed"] == 24.0

    # Force override succeeds and marks cooldown_override=True
    forced = cm.enqueue_collx_message(
        buyer_handle="cardcollector99",
        template_id="price_drop_alert",
        force=True,
        now_iso="2026-05-02T12:00:00Z",
        path=store_path,
    )
    assert forced["cooldown_override"] is True

    # Rejecting both messages clears cooldown block
    cm.reject_collx_messages([first["id"], forced["id"]], note="Not needed", path=store_path)
    after_reject = cm.enqueue_collx_message(
        buyer_handle="@CardCollector99",
        template_id="liked_card_outreach",
        now_iso="2026-05-02T13:00:00Z",
        path=store_path,
    )
    assert after_reject["cooldown_override"] is False

    # After 72h expires from after_reject, a new message is allowed without force
    after_window = cm.enqueue_collx_message(
        buyer_handle="@CardCollector99",
        template_id="bundle_deal_pitch",
        now_iso="2026-05-05T14:00:00Z",
        path=store_path,
    )
    assert after_window["cooldown_override"] is False


def test_approval_workflow_simulate_dispatch_caps_and_export(tmp_path: Path) -> None:
    store_path = tmp_path / "collx_messaging.json"
    cm.update_collx_settings(
        {
            "daily_send_cap": 2,
            "dedupe_window_hours": 0,
            "quiet_hours_start": "21:00",
            "quiet_hours_end": "09:00",
        },
        path=store_path,
    )

    m1 = cm.enqueue_collx_message(
        "buyer1",
        template_id="liked_card_outreach",
        sku="SKU-1",
        now_iso="2026-05-01T10:00:00Z",
        path=store_path,
    )
    m2 = cm.enqueue_collx_message(
        "buyer2",
        template_id="liked_card_outreach",
        sku="SKU-2",
        now_iso="2026-05-01T10:05:00Z",
        path=store_path,
    )
    m3 = cm.enqueue_collx_message(
        "buyer3",
        template_id="liked_card_outreach",
        sku="SKU-3",
        now_iso="2026-05-01T10:10:00Z",
        path=store_path,
    )
    m4 = cm.enqueue_collx_message(
        "buyer4",
        custom_body="Custom note for {buyer_name}",
        sku="SKU-4",
        now_iso="2026-05-01T10:15:00Z",
        path=store_path,
    )

    # Approve m1, m2, m3; leave m4 pending_approval
    app_res = cm.approve_collx_messages([m1["id"], m2["id"], m3["id"]], path=store_path)
    assert app_res["approved_count"] == 3

    # Export companion batch filtered to m1 & m3
    batch = cm.export_collx_companion_batch(msg_ids=[m1["id"], m3["id"]], path=store_path)
    assert batch["platform"] == "collx"
    assert batch["sandbox_mode"] is True
    assert batch["count"] == 2
    assert [m["id"] for m in batch["messages"]] == [m1["id"], m3["id"]]
    assert batch["messages"][0]["min_delay_after_sec"] == 45

    # Quiet hours block dispatch (23:00 UTC)
    quiet_res = cm.simulate_collx_dispatch(now_iso="2026-05-01T23:00:00Z", path=store_path)
    assert quiet_res["in_quiet_hours"] is True
    assert quiet_res["dispatched_count"] == 0
    assert quiet_res["skipped_quiet_hours"] == 3
    assert quiet_res["skipped_unapproved"] == 1

    # Daytime dispatch respects daily_send_cap=2 (sends m1, m2; skips m3 due to cap)
    day_res = cm.simulate_collx_dispatch(now_iso="2026-05-01T15:00:00Z", path=store_path)
    assert day_res["in_quiet_hours"] is False
    assert day_res["dispatched_count"] == 2
    assert [d["id"] for d in day_res["dispatched"]] == [m1["id"], m2["id"]]
    assert day_res["skipped_cap"] == 1
    assert day_res["skipped_unapproved"] == 1
    assert day_res["sent_today"] == 2

    # Mark m3 manually sent next day, delete m4
    sent_m3 = cm.mark_collx_message_sent(
        m3["id"], note="Sent in CollX app", now_iso="2026-05-02T11:00:00Z", path=store_path
    )
    assert sent_m3["status"] == "sent"
    del_res = cm.delete_collx_messages([m4["id"]], path=store_path)
    assert del_res["deleted_count"] == 1

    final_state = cm.load_collx_messaging_state(path=store_path, now_iso="2026-05-02T12:00:00Z")
    assert final_state["summary"]["simulated_sent_count"] == 2
    assert final_state["summary"]["sent_count"] == 1
    assert final_state["summary"]["sent_today_count"] == 1
    assert final_state["summary"]["daily_remaining"] == 1
    assert final_state["summary"]["total_outbox"] == 3


def test_default_data_dir_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))
    state = cm.load_collx_messaging_state()
    expected_file = tmp_path / "collx_messaging.json"
    assert expected_file.exists()
    raw = json.loads(expected_file.read_text(encoding="utf-8"))
    assert raw["version"] == state["version"]
