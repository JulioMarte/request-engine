"""Default «Equilibrado» booking policy of a new service and booking origin (PostgreSQL 18).

Protected guarantees: INV-DEFAULT-BOOKING-POLICY-001, INV-BOOKING-ORIGIN-CONTEXT-001.

Plausible defects that must turn this red:

* a bookable service created without a booking policy (the panel, the owner bot by
  chat, onboarding and the dev seed all omit it) storing every message off, so no
  patient is ever confirmed or asked whether they come;
* the default carrying ``sms`` (not carried by channels: one failed hop per message)
  or a separate reminder next to the attendance request (two messages the same day),
  or ``decline_action = cancel`` (a misread «no» cancelling an appointment);
* an explicit policy - even everything off - being replaced by the default;
* a never-bookable product receiving appointment messages in its policy;
* ``appointment_confirmation`` render_context not telling channels that the patient
  booked by chat from the very number (``booked_via`` / ``booked_by_contact``), or
  claiming a chat origin for a staff booking.

Execution boundary: offerings are created through the real public ASGI app on the
least-privilege runtime role; the tenant, its principal and the ``catalog.manage``
grant are provisioning preconditions. The booking-origin case books through the real
ASGI app and runs the Outbox through the real worker composition (``World.drain``).
Oracles are the owner rows read with the admin connection; the expected default is
written out literally below, not computed with the production constant.
"""

import json
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from request_engine.platform.db.session import SessionFactory

from . import operational_support as support
from .tenant_sandbox import client_with_actors, seed_tenant_sandbox
from .test_catalog_product_offerings import (
    _authority,  # pyright: ignore[reportPrivateUsage]
    _clients,  # pyright: ignore[reportPrivateUsage]
    _key,  # pyright: ignore[reportPrivateUsage]
    _post_offering,  # pyright: ignore[reportPrivateUsage]
    _seed_tenant,  # pyright: ignore[reportPrivateUsage]
)
from .test_patient_notices_http import JUAN, World, appointment_slots, book_appointment

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.contract, pytest.mark.invariant]

EQUILIBRADO: dict[str, object] = {
    "slot_step_minutes": 30,
    "attendance": {
        "confirmation_required": True,
        "attendance_request_before_minutes": 1440,
        "decline_action": "keep",
        "no_response_action": "keep",
        "no_show_after_minutes": None,
    },
    "communications": {
        "confirmation": True,
        "reminders_before_minutes": [],
        "channel_policy": {
            "channels": ["whatsapp", "email"],
            "reconcile_after_seconds": 300,
            "retry_after_seconds": 60,
        },
    },
    "slot_recovery": {"enabled": False, "minimum_lead_minutes": 30},
}
ALL_OFF: dict[str, object] = {
    "slot_step_minutes": 30,
    "attendance": {
        "confirmation_required": False,
        "attendance_request_before_minutes": None,
        "decline_action": "keep",
        "no_response_action": "keep",
        "no_show_after_minutes": None,
    },
    "communications": {
        "confirmation": False,
        "reminders_before_minutes": [],
        "channel_policy": {},
    },
    "slot_recovery": {"enabled": False, "minimum_lead_minutes": 30},
}


def _stored_policy(conn: support.PgConnection, version_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT booking_policy FROM request_engine.offering_versions WHERE id = %s",
        (UUID(version_id),),
    ).fetchone()
    assert row is not None
    return cast(dict[str, Any], row[0])


@pytest.mark.asyncio
async def test_new_service_gets_equilibrado_unless_the_creator_sent_a_policy(
    e2e_admin_conn: support.PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    tenant = _seed_tenant(e2e_admin_conn)
    client, operations = _clients(e2e_session_factory, tenant)
    async with client, operations:
        party = str(await _authority(client, tenant))

        def body(key: str, **extra: object) -> dict[str, object]:
            return {
                "authority_party_id": party,
                "offering_key": f"{key}-{uuid4().hex[:8]}",
                "display_name": key,
                "duration_minutes": 30,
                **extra,
            }

        # No policy at all (what the panel, the owner bot and the dev seed send).
        omitted = await _post_offering(client, tenant, body("consulta"))
        assert omitted.status_code == 201, omitted.text
        assert _stored_policy(e2e_admin_conn, omitted.json()["offering_version_id"]) == EQUILIBRADO

        # null is "none sent" too.
        null = await _post_offering(client, tenant, body("control", reservation_policy=None))
        assert null.status_code == 201, null.text
        assert _stored_policy(e2e_admin_conn, null.json()["offering_version_id"]) == EQUILIBRADO

        # An explicit policy with everything off is respected as sent.
        off = await _post_offering(client, tenant, body("sin-avisos", reservation_policy={}))
        assert off.status_code == 201, off.text
        assert _stored_policy(e2e_admin_conn, off.json()["offering_version_id"]) == ALL_OFF

        # An explicit custom policy is stored as sent, not merged with the default.
        custom = await _post_offering(
            client,
            tenant,
            body(
                "propio",
                reservation_policy={
                    "reminders_before_minutes": [60],
                    "channel_policy": {"channels": ["email"]},
                },
            ),
        )
        assert custom.status_code == 201, custom.text
        stored = _stored_policy(e2e_admin_conn, custom.json()["offering_version_id"])
        assert stored["communications"] == {
            "confirmation": False,
            "reminders_before_minutes": [60],
            "channel_policy": {
                "channels": ["email"],
                "reconcile_after_seconds": 300,
                "retry_after_seconds": 60,
            },
        }
        assert stored["attendance"]["confirmation_required"] is False

        # A product that is never booked keeps every message off.
        product = await _post_offering(
            client,
            tenant,
            {
                "authority_party_id": party,
                "offering_key": f"galon-{uuid4().hex[:8]}",
                "display_name": "Pintura",
                "bookable": False,
                "requestable": True,
            },
        )
        assert product.status_code == 201, product.text
        assert _stored_policy(e2e_admin_conn, product.json()["offering_version_id"]) == ALL_OFF

        # Idempotent replay of an omitted policy returns the same service, no second one.
        key = _key("replay")
        replay_body = body("replay")
        first = await _post_offering(client, tenant, replay_body, key=key)
        again = await _post_offering(client, tenant, replay_body, key=key)
        assert first.status_code == again.status_code == 201
        assert first.json() == again.json()


@pytest.mark.asyncio
async def test_equilibrado_lifecycle_and_booking_origin_in_render_context(
    e2e_admin_conn: support.PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "equilibrado"))
    sandbox = world.sandbox
    # Configuration precondition: the sandbox service carries exactly the default policy.
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
        "offering_version_id, revision, booking_policy) VALUES (%s, %s, 1, %s::jsonb)",
        (sandbox.organization_id, sandbox.offering_version_id, json.dumps(EQUILIBRADO)),
    )
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        by_chat = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        by_staff = await book_appointment(client, slots[1], world.ana, "staff", None)
        await world.drain(e2e_session_factory)

    chat_confirmation = world.tasks(by_chat["id"], "appointment_confirmation")
    staff_confirmation = world.tasks(by_staff["id"], "appointment_confirmation")
    assert len(chat_confirmation) == len(staff_confirmation) == 1
    chat_context = chat_confirmation[0]["render_context"]
    assert chat_context["booked_via"] == "inbound_contact"
    # Same canonical form as the destination channels receives (contact normalized value).
    assert chat_context["booked_by_contact"] == {"channel": "whatsapp", "value": JUAN}
    staff_context = staff_confirmation[0]["render_context"]
    assert staff_context["booked_via"] == "business"
    assert staff_context["booked_by_contact"] is None
    assert chat_confirmation[0]["channel_policy"]["channels"] == ["whatsapp", "email"]

    for reservation in (by_chat, by_staff):
        # No separate reminder; one attendance request the day before that doubles as it.
        assert world.tasks(reservation["id"], "appointment_reminder") == []
        (request,) = world.tasks(reservation["id"], "attendance_confirmation_request")
        start = datetime.fromisoformat(reservation["start_at"])
        assert request["expires_at"] == start
        assert (start - request["not_before"]).total_seconds() == 1440 * 60
    (chat_request,) = world.tasks(by_chat["id"], "attendance_confirmation_request")
    assert chat_request["render_context"]["booked_via"] == "inbound_contact"

    # Replaying every fact creates nothing new (render_context is part of the identity).
    before = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.communication_tasks WHERE organization_id = %s",
        (sandbox.organization_id,),
    ).fetchone()
    await world.replay_all(e2e_session_factory)
    after = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.communication_tasks WHERE organization_id = %s",
        (sandbox.organization_id,),
    ).fetchone()
    assert before == after
