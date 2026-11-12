"""Anti-ban spreading of automated patient notices on PostgreSQL 18.

Protected guarantee: INV-SEND-SPREAD-001.

Plausible defects that must turn this red:

* a closed day dispatching every patient's notice at the same instant (a burst from
  one WhatsApp number), or spreading them beyond 20 minutes;
* a business reschedule / cancellation notice delayed by more than 2 minutes, or past
  the appointment start;
* a reminder or attendance request dispatched AFTER its planned instant, more than 15
  minutes before it, or before the task was created;
* a random (non-replayable) offset: an Outbox replay moving an already scheduled
  dispatch or scheduling a second one.

Execution boundary: bookings / staff changes through the real ASGI app on the
least-privilege login, the provider block through the real owner command adapter, the
Outbox through the real worker composition (``World.drain``). The admin connection
seeds the tenant and the per-service booking policy (configuration, not the outcome)
and reads ``scheduled_actions`` / ``communication_tasks`` as the oracle. Bounds are
taken from the database clock around each drain, independently of the spreading code.
"""

import json
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest

from request_engine.modules.booking.adapters.db.resource_schedule_exception_commands import (
    PostgresResourceScheduleExceptionCommands,
)
from request_engine.modules.booking.application.commands.set_resource_schedule_exception import (
    SetResourceScheduleExceptionCommand,
)
from request_engine.platform.db.session import SessionFactory

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors, seed_tenant_sandbox
from .test_patient_notices_http import (
    DAY,
    JUAN,
    World,
    appointment_slots,
    book_appointment,
    notice_headers,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
]


def _db_now(conn: PgConnection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    return cast(datetime, row[0])


def _dispatches(conn: PgConnection, organization_id: UUID, purpose: str) -> dict[UUID, datetime]:
    rows = conn.execute(
        "SELECT t.id, sa.execute_at FROM request_engine.communication_tasks t "
        "JOIN request_engine.scheduled_actions sa ON sa.organization_id = t.organization_id "
        "AND sa.subject_kind = 'CommunicationTask' AND sa.subject_id = t.id "
        "AND sa.action_type = 'dispatch_task' AND sa.status = 'pending' "
        "WHERE t.organization_id = %s AND t.purpose = %s",
        (organization_id, purpose),
    ).fetchall()
    result = {cast(UUID, row[0]): cast(datetime, row[1]) for row in rows}
    assert len(result) == len(rows), "one pending dispatch per task"
    return result


@pytest.mark.asyncio
async def test_closed_day_notices_are_spread_and_business_changes_are_prompt(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "spread"))
    sandbox = world.sandbox
    org = sandbox.organization_id
    patients = [world.party(f"Paciente {index}") for index in range(5)]
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        assert len(slots) >= 6
        booked = [
            await book_appointment(client, slots[index], patient, "staff", None)
            for index, patient in enumerate(patients)
        ]
        await world.drain(e2e_session_factory)

        # Staff cancels one appointment: urgent, 0..2 minutes, before the start.
        target = booked[4]
        before = _db_now(e2e_admin_conn)
        response = await client.post(
            f"/v1/appointments/{target['id']}/cancel",
            json={"expected_revision": target["revision"]},
            headers=notice_headers("staff", None, key=True),
        )
        assert response.status_code == 200, response.text
        await world.drain(e2e_session_factory)
        after = _db_now(e2e_admin_conn)
        cancelled = _dispatches(e2e_admin_conn, org, "reservation_cancelled")
        assert len(cancelled) == 1
        (cancel_at,) = cancelled.values()
        assert before <= cancel_at <= after + timedelta(minutes=2)
        assert cancel_at < datetime.fromisoformat(target["start_at"])

    # A provider block over the whole morning covers the four remaining patients.
    revision = e2e_admin_conn.execute(
        "SELECT availability_revision FROM request_engine.resources WHERE id = %s",
        (sandbox.resource_id,),
    ).fetchone()
    assert revision is not None
    await PostgresResourceScheduleExceptionCommands(
        e2e_session_factory
    ).set_resource_schedule_exception(
        SetResourceScheduleExceptionCommand(
            organization_id=org,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            resource_id=sandbox.resource_id,
            start_at=DAY,
            end_at=DAY + timedelta(hours=4),
            exception_kind="unavailable",
            expected_resource_availability_revision=cast(int, revision[0]),
            idempotency_key=f"block-{uuid4().hex}",
        )
    )
    before = _db_now(e2e_admin_conn)
    await world.drain(e2e_session_factory)
    after = _db_now(e2e_admin_conn)
    closed = _dispatches(e2e_admin_conn, org, "reservation_changed")
    assert len(closed) == 4  # one per covered patient
    assert all(before <= at <= after + timedelta(minutes=20) for at in closed.values())
    # Not one burst: created back to back (well under a second apart), they must leave
    # minutes apart. Four offsets over 1201 seconds span < 60 s with p ~ 5e-4.
    assert max(closed.values()) - min(closed.values()) >= timedelta(seconds=60)

    # Replaying the facts these notices came from: nothing new, nothing moved. (Only
    # these facts: replaying an older reservation.created.v1 re-runs the lifecycle
    # reconcile, which supersedes pending reservation_changed tasks - a pre-existing
    # behaviour outside this guarantee.)
    for row in e2e_admin_conn.execute(
        "SELECT id FROM request_engine.outbox_messages WHERE organization_id = %s "
        "AND event_type = ANY(%s)",
        (org, ["booking.resource_unavailable.v1", "reservation.cancelled.v1"]),
    ).fetchall():
        world.processed.discard(cast(UUID, row[0]))
    assert await world.drain(e2e_session_factory) == 2
    assert _dispatches(e2e_admin_conn, org, "reservation_changed") == closed
    assert _dispatches(e2e_admin_conn, org, "reservation_cancelled") == cancelled


@pytest.mark.asyncio
async def test_reminders_and_attendance_requests_go_early_never_late(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "spread-rem"))
    sandbox = world.sandbox
    org = sandbox.organization_id
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
        "offering_version_id, revision, booking_policy) VALUES (%s, %s, 1, %s::jsonb)",
        (
            org,
            sandbox.offering_version_id,
            json.dumps(
                {
                    "slot_step_minutes": 30,
                    "communications": {
                        "reminders_before_minutes": [1440, 60],
                        "channel_policy": {"channels": ["whatsapp"]},
                    },
                    "attendance": {
                        "confirmation_required": True,
                        "attendance_request_before_minutes": 120,
                    },
                }
            ),
        ),
    )
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        before = _db_now(e2e_admin_conn)
        reservations = [
            await book_appointment(client, slots[0], world.juan, "agent", JUAN),
            await book_appointment(client, slots[1], world.ana, "staff", None),
        ]
        await world.drain(e2e_session_factory)

    # N1: each reminder / attendance request is a scheduler step whose fire action runs
    # up to 15 min early (deterministic per step), never late; the task is written and
    # dispatched when the step fires.
    def fires() -> dict[UUID, tuple[datetime, datetime]]:
        rows = e2e_admin_conn.execute(
            "SELECT s.id, s.due_at, a.execute_at FROM request_engine.notification_steps s "
            "JOIN request_engine.scheduled_actions a ON a.organization_id = s.organization_id "
            "AND a.subject_kind = 'NotificationStep' AND a.subject_id = s.id "
            "AND a.status = 'pending' WHERE s.organization_id = %s AND s.purpose = ANY(%s)",
            (org, ["appointment_reminder", "attendance_confirmation_request"]),
        ).fetchall()
        return {cast(UUID, r[0]): (cast(datetime, r[1]), cast(datetime, r[2])) for r in rows}

    planned = fires()
    assert len(planned) == 6  # 2 reminders + 1 attendance request per Reservation
    starts = {datetime.fromisoformat(r["start_at"]) for r in reservations}
    expected_planned = {
        start - timedelta(minutes=offset) for start in starts for offset in (1440, 60, 120)
    }
    assert {due for due, _ in planned.values()} == expected_planned  # exact instants
    for due, at in planned.values():
        assert due - timedelta(minutes=15) <= at <= due
        assert at >= before
    assert sum(1 for due, at in planned.values() if at != due) >= 4  # actually spread

    await world.replay_all(e2e_session_factory)
    assert fires() == planned  # a replay plans nothing new and moves nothing
