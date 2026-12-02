"""The reply signal's payload and the delivery settings document (N1, pure).

Protected contract: apps/channels (commit 80e50b9) reports a reply as
``{event_type: "reply_received", dedupe_key, delivery_id, received_at,
provider_message_id}`` through the signed provider-event callback; the engine must
accept exactly that shape (a ``Z`` timestamp included) and reject a report it cannot
place (no identity, naive or unparsable time, no message id). Voice is off unless a
business switches it on; other channels default on.

Plausible defects: a ``Z`` suffix rejected (every channels report poisoned); a naive
timestamp accepted (ambiguous order against the delivery); voice defaulting on (calls
placed for businesses that never enabled them).
"""

from uuid import uuid4

import pytest

from request_engine.modules.communications.adapters.worker.delivery_outcome_interpretation import (
    MalformedDeliveryOutcomeReport,
    interpret_reply_report,
    is_reply_report,
)
from request_engine.modules.communications.domain.delivery_settings import (
    DEFAULT_DELIVERY_SETTINGS,
    DeliverySettingsInvalid,
    build_delivery_settings,
    delivery_settings_from_data,
)

pytestmark = [pytest.mark.contract]


def test_the_channels_reply_payload_is_accepted_as_sent() -> None:
    delivery = uuid4()
    payload = {
        "event_type": "reply_received",
        "dedupe_key": f"communication:{uuid4()}:attempt:1",
        "delivery_id": str(delivery),
        "received_at": "2026-11-12T14:03:22.120Z",
        "provider_message_id": "wamid.HBgLMTgwOTU1NTA2MDEVAgASGBQzQTk",
    }
    assert is_reply_report(payload)
    report = interpret_reply_report(payload)
    assert report.delivery_id == delivery
    assert report.provider_idempotency_key == payload["dedupe_key"]
    assert report.received_at.utcoffset() is not None
    assert report.provider_message_id == payload["provider_message_id"]


@pytest.mark.parametrize(
    "change",
    [
        {"dedupe_key": None, "delivery_id": None},
        {"delivery_id": "not-a-uuid"},
        {"received_at": "2026-11-12T14:03:22"},
        {"received_at": "ayer"},
        {"provider_message_id": ""},
        {"provider_message_id": None},
    ],
)
def test_a_reply_report_that_cannot_be_placed_is_rejected(change: dict[str, object]) -> None:
    payload: dict[str, object] = {
        "event_type": "reply_received",
        "dedupe_key": "k",
        "delivery_id": str(uuid4()),
        "received_at": "2026-11-12T14:03:22Z",
        "provider_message_id": "m",
        **change,
    }
    with pytest.raises(MalformedDeliveryOutcomeReport):
        interpret_reply_report(payload)


def test_a_delivery_outcome_is_not_a_reply_report() -> None:
    assert not is_reply_report({"dedupe_key": "k", "status": "delivered"})


def test_voice_is_off_unless_switched_on_and_the_document_round_trips() -> None:
    assert not DEFAULT_DELIVERY_SETTINGS.channel_enabled("voice")
    assert DEFAULT_DELIVERY_SETTINGS.channel_enabled("whatsapp")
    assert DEFAULT_DELIVERY_SETTINGS.attendance_call_after_minutes == 60
    settings = build_delivery_settings(
        channels={"voice": True, "sms": False}, attendance_call_after_minutes=90
    )
    restored = delivery_settings_from_data(settings.as_data())
    assert restored.channel_enabled("voice") and not restored.channel_enabled("sms")
    assert restored.attendance_call_after_minutes == 90
    with pytest.raises(DeliverySettingsInvalid):
        build_delivery_settings(channels={"fax": True}, attendance_call_after_minutes=None)
    with pytest.raises(DeliverySettingsInvalid):
        build_delivery_settings(channels={}, attendance_call_after_minutes=2)
