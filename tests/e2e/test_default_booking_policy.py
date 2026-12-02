"""Default «Equilibrado» booking policy of a new service and booking origin (PostgreSQL 18).

Protected guarantees: INV-DEFAULT-BOOKING-POLICY-001, INV-BOOKING-ORIGIN-CONTEXT-001,
INV-APPOINTMENT-NOTICE-WORDS-001.

Plausible defects that must turn this red:

* a bookable service created without a booking policy (the panel, the owner bot by
  chat, onboarding and the dev seed all omit it) storing every message off, so no
  patient is ever confirmed or asked whether they come;
* the default carrying ``sms`` (not carried by channels: one failed hop per message)
  or a separate reminder next to the attendance request (two messages the same day),
  or ``decline_action = cancel`` (a misread «no» cancelling an appointment);
* the default missing the reminder 3 days before, or leaving freed times out of the
  waitlist (slot recovery off: the assistant's waitlist would never receive an offer);
* an explicit policy - even everything off - being replaced by the default;
* a never-bookable product receiving appointment messages in its policy;
* ``appointment_confirmation`` render_context not telling channels that the patient
  booked by chat from the very number (``booked_via`` / ``booked_by_contact``), or
  claiming a chat origin for a staff booking;
* appointment notices not naming the service, professional, place, address and patient
  (``service_name``, ``resource_name``, ``location_name``, ``location_address``,
  ``patient_name``), naming the booker instead of the patient, guessing one of two held
  Resources as "the professional", inventing an address, or a later rename rewriting or
  duplicating an already written notice.

Execution boundary: offerings are created through the real public ASGI app on the
least-privilege runtime role; the tenant, its principal and the ``catalog.manage``
grant are provisioning preconditions. The booking-origin case books through the real
ASGI app and runs the Outbox through the real worker composition (``World.drain``).
Oracles are the owner rows read with the admin connection; the expected default is
written out literally below, not computed with the production constant.
"""

import json
from datetime import datetime
from typing import Any, LiteralString, cast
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
        # The reminder 3 days before (owner decision 2026-11-30).
        "reminders_before_minutes": [4320],
        "channel_policy": {
            "channels": ["whatsapp", "email"],
            "reconcile_after_seconds": 300,
            "retry_after_seconds": 60,
        },
    },
    # Freed times go to the waitlist when they start at least 2 hours later (2026-11-30).
    "slot_recovery": {"enabled": True, "minimum_lead_minutes": 120},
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
        # One reminder 3 days before and one attendance request the day before that
        # doubles as the day-before reminder (planned steps until their moment, N1), and
        # no call: the default call delay (60 min after the question) is planned, voice
        # stays off until switched on. The booking is years ahead, so both are planned.
        start = datetime.fromisoformat(reservation["start_at"])
        (reminder,) = world.steps(reservation["id"], "appointment_reminder")
        assert (start - reminder["due_at"]).total_seconds() == 4320 * 60
        (request,) = world.steps(reservation["id"], "attendance_confirmation_request")
        assert request["expires_at"] == start
        assert (start - request["due_at"]).total_seconds() == 1440 * 60
        assert request["task_dedupe_key"] == (
            f"reservation:{reservation['id']}:attendance-request:{start.isoformat()}:v1"
        )
    await world.fire_steps(e2e_session_factory, by_chat["id"], "attendance_confirmation_request")
    (chat_request,) = world.tasks(by_chat["id"], "attendance_confirmation_request")
    assert chat_request["render_context"]["booked_via"] == "inbound_contact"
    assert chat_request["expires_at"] == datetime.fromisoformat(by_chat["start_at"])

    # Replaying every fact creates nothing new (no task, no step).
    def counts() -> tuple[object, ...] | None:
        return e2e_admin_conn.execute(
            "SELECT (SELECT count(*) FROM request_engine.communication_tasks "
            "WHERE organization_id = %s), (SELECT count(*) FROM "
            "request_engine.notification_steps WHERE organization_id = %s)",
            (sandbox.organization_id, sandbox.organization_id),
        ).fetchone()

    before = counts()
    await world.replay_all(e2e_session_factory)
    assert counts() == before


_DISPLAY_NAME_SQL: dict[str, LiteralString] = {
    "offerings": "SELECT display_name FROM request_engine.offerings WHERE id = %s",
    "locations": "SELECT display_name FROM request_engine.locations WHERE id = %s",
    "resources": "SELECT display_name FROM request_engine.resources WHERE id = %s",
}


def _display_name(conn: support.PgConnection, table: str, row_id: UUID) -> str:
    row = conn.execute(_DISPLAY_NAME_SQL[table], (row_id,)).fetchone()
    assert row is not None
    return cast(str, row[0])


def _add_room_requirement(conn: support.PgConnection, world: World) -> None:
    """Configuration precondition: the service also needs a room (doctor + room)."""

    sandbox = world.sandbox
    org = sandbox.organization_id
    capability = world.id(
        "INSERT INTO request_engine.resource_capabilities (organization_id, capability_key, "
        "display_name) VALUES (%s, %s, 'Consultorio') RETURNING id",
        (org, f"room-{uuid4().hex[:8]}"),
    )
    conn.execute(
        "INSERT INTO request_engine.offering_resource_requirements (organization_id, "
        "offering_version_id, capability_id, ordinal, quantity) VALUES (%s, %s, %s, 2, 1)",
        (org, sandbox.offering_version_id, capability),
    )
    room = world.id(
        "INSERT INTO request_engine.resources (organization_id, resource_key, display_name, "
        "capacity_model, capacity_units) VALUES (%s, %s, 'Consultorio 2', 'exclusive', 1) "
        "RETURNING id",
        (org, f"room-{uuid4().hex[:8]}"),
    )
    conn.execute(
        "INSERT INTO request_engine.resource_capability_assignments (organization_id, "
        "resource_id, capability_id) VALUES (%s, %s, %s)",
        (org, room, capability),
    )
    assignment = world.id(
        "INSERT INTO request_engine.resource_location_assignments (organization_id, "
        "resource_id, location_id, effective_during) VALUES (%s, %s, %s, "
        "tstzrange('2000-01-01T00:00:00+00', NULL, '[)')) RETURNING id",
        (org, room, sandbox.location_id),
    )
    conn.execute(
        "INSERT INTO request_engine.resource_location_availability (organization_id, "
        "resource_location_assignment_id, weekday, local_start, local_end) "
        "VALUES (%s, %s, 0, '09:00', '12:00')",
        (org, assignment),
    )


def _equilibrado_world(conn: support.PgConnection, prefix: str) -> World:
    world = World(conn, seed_tenant_sandbox(conn, prefix))
    conn.execute(
        "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
        "offering_version_id, revision, booking_policy) VALUES (%s, %s, 1, %s::jsonb)",
        (world.sandbox.organization_id, world.sandbox.offering_version_id, json.dumps(EQUILIBRADO)),
    )
    return world


APPOINTMENT_PURPOSES = ("appointment_confirmation", "attendance_confirmation_request")


@pytest.mark.asyncio
async def test_appointment_notice_words_name_service_professional_place_and_patient(
    e2e_admin_conn: support.PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = _equilibrado_world(e2e_admin_conn, "palabras")
    sandbox = world.sandbox
    # The Location's address as the owner typed it (blank second line is left out).
    e2e_admin_conn.execute(
        "UPDATE request_engine.locations SET address_line1 = 'Calle El Conde #5', "
        "address_line2 = '  ', locality = 'Zona Colonial', "
        "administrative_area = 'Santo Domingo' WHERE id = %s",
        (sandbox.location_id,),
    )
    sofia = world.party("Sofía Pérez")  # a patient with no number of her own
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        by_chat = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        for_sofia = await book_appointment(client, slots[1], sofia, "staff", None)
        await world.drain(e2e_session_factory)
        await world.fire_steps(e2e_session_factory)

    # Independent oracle: the seeded owner rows, read directly.
    service = _display_name(e2e_admin_conn, "offerings", sandbox.offering_id)
    place = _display_name(e2e_admin_conn, "locations", sandbox.location_id)
    doctor = _display_name(e2e_admin_conn, "resources", sandbox.resource_id)
    for reservation, patient in ((by_chat, "Juan"), (for_sofia, "Sofía Pérez")):
        for purpose in APPOINTMENT_PURPOSES:
            (task,) = world.tasks(reservation["id"], purpose)
            context = task["render_context"]
            assert context["service_name"] == service
            assert context["resource_name"] == doctor
            assert context["location_name"] == place
            assert context["location_address"] == "Calle El Conde #5, Zona Colonial, Santo Domingo"
            assert context["patient_name"] == patient

    # A later rename does not rewrite an already written notice, and a replay of every
    # fact neither fails nor writes a second one with the new words.
    e2e_admin_conn.execute(
        "UPDATE request_engine.offerings SET display_name = 'Consulta general' WHERE id = %s",
        (sandbox.offering_id,),
    )
    await world.replay_all(e2e_session_factory)
    for purpose in APPOINTMENT_PURPOSES:
        (task,) = world.tasks(by_chat["id"], purpose)
        assert task["render_context"]["service_name"] == service


@pytest.mark.asyncio
async def test_appointment_notice_words_null_for_two_resources_and_no_address(
    e2e_admin_conn: support.PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = _equilibrado_world(e2e_admin_conn, "doctor-sala")
    sandbox = world.sandbox
    _add_room_requirement(e2e_admin_conn, world)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        booked = await book_appointment(client, slots[0], world.ana, "staff", None)
        await world.drain(e2e_session_factory)
        await world.fire_steps(e2e_session_factory)

    # Precondition really holds: the appointment holds the doctor and the room.
    held = e2e_admin_conn.execute(
        "SELECT count(DISTINCT resource_id) FROM request_engine.capacity_claims "
        "WHERE reservation_id = %s AND status = 'active'",
        (UUID(booked["id"]),),
    ).fetchone()
    assert held == (2,)
    service = _display_name(e2e_admin_conn, "offerings", sandbox.offering_id)
    place = _display_name(e2e_admin_conn, "locations", sandbox.location_id)
    for purpose in APPOINTMENT_PURPOSES:
        (task,) = world.tasks(booked["id"], purpose)
        context = task["render_context"]
        # Which of the two is the professional is unknown: say nothing rather than guess.
        assert context["resource_name"] is None
        # The Location has a name but no address.
        assert context["location_name"] == place
        assert context["location_address"] is None
        assert context["service_name"] == service
        assert context["patient_name"] == "Ana"
