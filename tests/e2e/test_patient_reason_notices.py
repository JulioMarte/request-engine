"""Patient-facing reason codes on business-change notices (PostgreSQL 18).

Protected guarantees: INV-PATIENT-NOTICE-001 (render contexts never carry free-text
reasons; patient_reason is a closed code), INV-AUTHORITY-001.

Plausible defects that must turn this red:

* the operator's ``patient_reason`` not reaching the notice ``render_context`` of a
  business reschedule, cancellation, provider block or declared holiday;
* the internal free-text ``reason`` of a cancellation / closure leaking into any
  CommunicationTask render context (it is in the Outbox fact next to the code);
* a patient-side change (holder contact) silently accepting a reason that will never
  be sent instead of rejecting it (422 patient_reason_not_applicable), or mutating the
  Reservation before rejecting;
* a free-text value accepted as ``patient_reason`` (the field is a closed enum);
* ``patient_reason`` missing from notices that carry none (the key is always present,
  null when not given), so templates cannot rely on it.

Execution boundary: cancel / reschedule run through the real ASGI app on the
least-privilege application login; the provider block and holidays through the real
owner command adapters; the Outbox rows are fed to the real worker composition
(``World.drain``). The admin connection only seeds the tenant and reads authoritative
rows as the oracle.
"""

import json
from datetime import date, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.modules.booking.adapters.db.resource_schedule_exception_commands import (
    PostgresResourceScheduleExceptionCommands,
)
from request_engine.modules.booking.application.commands.set_resource_schedule_exception import (
    SetResourceScheduleExceptionCommand,
)
from request_engine.modules.catalog.adapters.db.organization_holiday_commands import (
    PostgresOrganizationHolidayCommands,
)
from request_engine.modules.catalog.application.commands.declare_organization_holidays import (
    DeclareOrganizationHolidaysCommand,
    OrganizationHolidayInput,
)
from request_engine.platform.db.session import SessionFactory

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors, seed_tenant_sandbox
from .test_patient_notices_http import (
    ANA,
    DAY,
    JUAN,
    World,
    appointment_slots,
    book_appointment,
    notice_headers,
    reservation_status,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
]

SECRET = "Dr. Perez internal note 7f3a"


def _all_render_contexts(conn: PgConnection, organization_id: UUID) -> str:
    rows = conn.execute(
        "SELECT render_context FROM request_engine.communication_tasks WHERE organization_id = %s",
        (organization_id,),
    ).fetchall()
    assert rows, "the scenario must have produced notices to inspect"
    return json.dumps([row[0] for row in rows])


async def _post(
    client: AsyncClient, path: str, body: dict[str, Any], token: str, contact: str | None
) -> Any:
    return await client.post(path, json=body, headers=notice_headers(token, contact, key=True))


@pytest.mark.asyncio
async def test_business_reschedule_and_cancel_carry_the_code_never_the_note(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "preason"))
    org = world.sandbox.organization_id
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        juan = await book_appointment(client, slots[0], world.juan, "agent", JUAN)

        # A free-text value is not a reason code.
        invalid = await _post(
            client,
            f"/v1/appointments/{juan['id']}/reschedule",
            {
                "option_id": slots[1]["option_id"],
                "expected_revision": juan["revision"],
                "patient_reason": "the doctor is at a wedding",
            },
            "staff",
            None,
        )
        assert invalid.status_code == 422, invalid.text

        # The patient moves their own appointment by chat: a reason is refused, and
        # the Reservation is left untouched.
        own = await _post(
            client,
            f"/v1/appointments/{juan['id']}/reschedule",
            {
                "option_id": slots[1]["option_id"],
                "expected_revision": juan["revision"],
                "patient_reason": "schedule_change",
            },
            "agent",
            JUAN,
        )
        assert own.status_code == 422, own.text
        assert own.json()["error"]["code"] == "patient_reason_not_applicable"
        row = e2e_admin_conn.execute(
            "SELECT revision FROM request_engine.reservations WHERE id = %s",
            (UUID(juan["id"]),),
        ).fetchone()
        assert row == (juan["revision"],)

        # Staff moves it with a code: the notice carries exactly that code.
        moved = await _post(
            client,
            f"/v1/appointments/{juan['id']}/reschedule",
            {
                "option_id": slots[2]["option_id"],
                "expected_revision": juan["revision"],
                "patient_reason": "doctor_unavailable",
            },
            "staff",
            None,
        )
        assert moved.status_code == 200, moved.text
        juan = moved.json()
        await world.drain(e2e_session_factory)
        changed = world.tasks(juan["id"], "reservation_changed")
        assert [t["render_context"]["patient_reason"] for t in changed] == ["doctor_unavailable"]
        assert changed[0]["render_context"]["reason"] == "rescheduled_by_business"

        # Staff cancels with an internal note AND a code: only the code is sent.
        cancelled = await _post(
            client,
            f"/v1/appointments/{juan['id']}/cancel",
            {
                "expected_revision": juan["revision"],
                "reason": SECRET,
                "patient_reason": "illness",
            },
            "staff",
            None,
        )
        assert cancelled.status_code == 200, cancelled.text
        await world.drain(e2e_session_factory)
        notice = world.tasks(juan["id"], "reservation_cancelled")
        assert [t["render_context"]["patient_reason"] for t in notice] == ["illness"]
        # The note is recorded where staff reads it (Outbox fact / audit), not sent.
        fact = e2e_admin_conn.execute(
            "SELECT payload FROM request_engine.outbox_messages WHERE organization_id = %s "
            "AND event_type = 'reservation.cancelled.v1' AND aggregate_id = %s",
            (org, UUID(juan["id"])),
        ).fetchone()
        assert fact is not None
        assert fact[0]["reason"] == SECRET
        assert fact[0]["patient_reason"] == "illness"

        # Without a code the key is present and null.
        ana = await book_appointment(client, slots[3], world.ana, "agent", ANA)
        plain = await _post(
            client,
            f"/v1/appointments/{ana['id']}/cancel",
            {"expected_revision": ana["revision"], "reason": SECRET},
            "staff",
            None,
        )
        assert plain.status_code == 200, plain.text
        await world.drain(e2e_session_factory)
        ana_notice = world.tasks(ana["id"], "reservation_cancelled")
        assert len(ana_notice) == 1
        assert "patient_reason" in ana_notice[0]["render_context"]
        assert ana_notice[0]["render_context"]["patient_reason"] is None

        # A patient cancelling by chat may not attach a reason either.
        mine = await book_appointment(client, slots[4], world.ana, "agent", ANA)
        refused = await _post(
            client,
            f"/v1/appointments/{mine['id']}/cancel",
            {"expected_revision": mine["revision"], "patient_reason": "emergency"},
            "agent",
            ANA,
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "patient_reason_not_applicable"
        assert reservation_status(e2e_admin_conn, mine["id"]) == "confirmed"

    # Replay creates nothing new and the internal note is in no render context.
    await world.replay_all(e2e_session_factory)
    assert len(world.tasks(juan["id"], "reservation_cancelled")) == 1
    assert SECRET not in _all_render_contexts(e2e_admin_conn, org)


@pytest.mark.asyncio
async def test_provider_block_and_holiday_carry_the_code_never_the_note(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "preason-closure"))
    sandbox = world.sandbox
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        early = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        late = await book_appointment(client, slots[4], world.ana, "agent", ANA)
    await world.drain(e2e_session_factory)

    revision = e2e_admin_conn.execute(
        "SELECT availability_revision FROM request_engine.resources WHERE id = %s",
        (sandbox.resource_id,),
    ).fetchone()
    assert revision is not None
    blocks = PostgresResourceScheduleExceptionCommands(e2e_session_factory)
    block = await blocks.set_resource_schedule_exception(
        SetResourceScheduleExceptionCommand(
            organization_id=sandbox.organization_id,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            resource_id=sandbox.resource_id,
            start_at=DAY,
            end_at=DAY + timedelta(hours=1),
            exception_kind="unavailable",
            expected_resource_availability_revision=cast(int, revision[0]),
            idempotency_key=f"block-{uuid4().hex}",
            reason=SECRET,
            patient_reason="illness",
        )
    )
    assert block.patient_reason == "illness"
    await world.drain(e2e_session_factory)
    early_notice = world.tasks(early["id"], "reservation_changed")
    assert [(t["template_key"], t["render_context"]["patient_reason"]) for t in early_notice] == [
        ("reservation_changed.day_closed", "illness")
    ]
    assert world.tasks(late["id"], "reservation_changed") == []

    # Declared holiday over the whole day, coded as a holiday: Ana (not covered by the
    # block) is told "holiday"; Juan gets a second notice for this second closure.
    local_day = date(2030, 1, 7)
    holidays = await PostgresOrganizationHolidayCommands(
        e2e_session_factory
    ).declare_organization_holidays(
        DeclareOrganizationHolidaysCommand(
            organization_id=sandbox.organization_id,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            holidays=(
                OrganizationHolidayInput(date=local_day, reason=SECRET, patient_reason="holiday"),
            ),
            idempotency_key=f"holiday-{uuid4().hex}",
        )
    )
    assert holidays.exceptions_created == 1
    assert holidays.holidays[0].patient_reason == "holiday"
    await world.drain(e2e_session_factory)
    late_notice = world.tasks(late["id"], "reservation_changed")
    assert [
        (t["render_context"]["closure_kind"], t["render_context"]["patient_reason"])
        for t in late_notice
    ] == [("location_closed", "holiday")]
    assert sorted(
        cast(str, t["render_context"]["patient_reason"])
        for t in world.tasks(early["id"], "reservation_changed")
    ) == ["holiday", "illness"]

    await world.replay_all(e2e_session_factory)
    assert len(world.tasks(early["id"], "reservation_changed")) == 2
    assert len(world.tasks(late["id"], "reservation_changed")) == 1
    assert SECRET not in _all_render_contexts(e2e_admin_conn, sandbox.organization_id)
    assert {
        reservation_status(e2e_admin_conn, early["id"]),
        reservation_status(e2e_admin_conn, late["id"]),
    } == {"confirmed"}
