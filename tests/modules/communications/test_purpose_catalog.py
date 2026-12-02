"""The notification purpose catalog is the single source (N0).

Plausible defects: the committed channels contract (``docs/contracts/
notification-purposes.json``) is stale; a derived set (organization channel purposes,
quiet-hours always-shift, payment purposes) drifts from the behavior it had before the
catalog; the HTTP purpose path accepts fewer purposes than the catalog.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import cast

from request_engine.modules.communications.adapters.db.payment_notice_intent import (
    PAYMENT_PURPOSES,
)
from request_engine.modules.communications.domain.delivery_policy import (
    ORGANIZATION_CHANNEL_PURPOSES,
    ChannelPolicyPurpose,
)
from request_engine.modules.communications.domain.purpose_catalog import (
    EXPIRE_IN_QUIET_HOURS_PURPOSE_KEYS,
    PURPOSE_CATALOG,
    catalog_contract,
)
from request_engine.modules.communications.domain.quiet_hours import (
    ALWAYS_SHIFT_PURPOSES,
    PATIENT_PURPOSES,
)

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "docs/contracts/notification-purposes.json"

# Behavior before N0, written out independently of the catalog (the oracle).
_PRE_N0_PURPOSES = {
    "appointment_confirmation",
    "appointment_reminder",
    "attendance_confirmation_request",
    "slot_offer_available",
    "operational_recovery_impact",
    "operational_recovery_rescheduled",
    "third_party_consent",
    "reservation_changed",
    "reservation_cancelled",
    "follow_up_due",
    "queue_turn_approaching",
    "queue_turn_window_changed",
    "queue_turn_next",
    "queue_called",
    "queue_doctor_delayed",
    "queue_day_cancelled",
    "queue_hold_return",
    "payment_due_soon",
    "payment_due_today",
    "payment_overdue",
    # N1 (migration 0040): the unanswered-attendance call step.
    "attendance_confirmation_call",
    # ADR 0030 (migration 0053): the day before, a reported delay, a closed day.
    "queue_turn_day_before",
    "queue_session_delayed",
    "queue_turn_released",
    # Owner decision 2026-11-30 (migration 0062): one same-day rebook offer after «no vino».
    "queue_turn_no_show",
    "appointment_no_show",
}


def test_derived_sets_keep_the_behavior_they_had_before_the_catalog() -> None:
    assert set(ORGANIZATION_CHANNEL_PURPOSES) == _PRE_N0_PURPOSES
    assert set(PATIENT_PURPOSES) == _PRE_N0_PURPOSES
    assert {item.value for item in ChannelPolicyPurpose} == _PRE_N0_PURPOSES
    assert set(ALWAYS_SHIFT_PURPOSES) == {
        "follow_up_due",
        "reservation_changed",
        "reservation_cancelled",
    }
    assert set(PAYMENT_PURPOSES) == {"payment_due_soon", "payment_due_today", "payment_overdue"}
    # ``expire`` (dropped inside quiet hours, never sent; migration 0063, audit
    # 2026-12-01): the same-day «no vino» offers and the waitlist offer, nothing else.
    assert set(EXPIRE_IN_QUIET_HOURS_PURPOSE_KEYS) == {
        "queue_turn_no_show",
        "appointment_no_show",
        "slot_offer_available",
    }


def test_committed_channels_contract_is_generated_from_the_catalog() -> None:
    committed = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert committed == json.loads(json.dumps(catalog_contract()))
    assert [item["key"] for item in committed["purposes"]] == [s.key for s in PURPOSE_CATALOG]
    check = subprocess.run(
        [sys.executable, str(ROOT / "scripts/dev/export_notification_purposes.py"), "--check"],
        capture_output=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_every_render_schema_is_an_open_object_with_known_required_keys() -> None:
    for spec in PURPOSE_CATALOG:
        schema = cast(dict[str, object], spec.as_contract()["render_context_schema"])
        assert schema["type"] == "object" and schema["additionalProperties"] is True
        properties = cast(dict[str, object], schema["properties"])
        required = cast(list[str], schema["required"])
        assert set(required) <= set(properties), spec.key


def test_http_purpose_path_accepts_every_catalog_purpose() -> None:
    from request_engine.modules.communications.api.channel_policy_router import PurposePath

    assert {item.value for item in PurposePath} == _PRE_N0_PURPOSES
