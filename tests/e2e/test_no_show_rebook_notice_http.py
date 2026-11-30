"""The same-day rebook offer after «no vino» (owner decision 2026-11-30).

Protected guarantee: INV-NO-SHOW-REBOOK-001 (a turn the desk marked ``no_show`` today, or
an appointment recorded as a no-show today, gets exactly one blame-free offer of another
day over WhatsApp, also across Outbox retries; never when the office was closed, never for
a turn that is not a no-show).

Plausible defects that must turn this red: the notice not created at all; a replay of the
same fact telling the patient twice; a closed Location still followed by «no le vimos»;
a cancelled (not no-show) turn told; the notice sent by email/SMS by default, or living
past the end of the turn's day; the appointment notice dropped because the appointment
already began (the generic «useless once started» rule), or sent inside a closed day.

Execution boundary: the desk's call and «no vino» go through the real ASGI app on the
runtime role; the Outbox fact is fed to the real worker handlers (Queue reader +
Communications intent, Booking reader + Communications intent) on the same login. The
admin connection seeds the tenant, a closure, the appointment and its recorded no-show
(the triggering fact), and reads the authoritative task rows as the oracle.
"""

from datetime import date, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent
from request_engine.entrypoints.worker.patient_notice_events import PatientNoticeOutboxHandler
from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.entrypoints.worker.reservation_lifecycle import PatientNoticeComposition
from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresFollowUpRecallGuard,
    PostgresReservationNoticeReader,
)
from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    PostgresPatientNoticeIntent,
)
from request_engine.modules.communications.adapters.db.queue_turn_notice_intent import (
    PostgresQueueTurnNoticeIntent,
)
from request_engine.modules.queue.adapters.db.turn_no_show_notice import (
    PostgresTurnNoShowNotice,
)
from request_engine.modules.queue.adapters.db.turn_notice_reader import PostgresTurnNoticeReader
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors
from .test_queue_turns_http import (
    ANA,
    JUAN,
    STAFF,
    call_next_turn,
    desk_check_in,
    started_reservation,
    turn_headers,
    turn_party,
    turn_world,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
]

DESK = STAFF | {"queue.mark_no_show"}


def world(conn: PgConnection, prefix: str) -> tuple[TenantSandbox, dict[str, ActorContext]]:
    sandbox, actors = turn_world(conn, prefix)
    staff = actors["staff"]
    actors["staff"] = ActorContext(
        organization_id=staff.organization_id,
        principal_id=staff.principal_id,
        capabilities=frozenset(DESK),
    )
    return sandbox, actors


def handler(factory: SessionFactory) -> QueueTurnNoticeHandler:
    return QueueTurnNoticeHandler(
        PostgresTurnNoticeReader(factory),
        PostgresQueueTurnNoticeIntent(factory),
        no_shows=PostgresTurnNoShowNotice(factory),
    )


def tasks(conn: PgConnection, source: UUID, purpose: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT channel_policy, render_context, expires_at "
            "FROM request_engine.communication_tasks WHERE source_id = %s AND purpose = %s",
            (source, purpose),
        ).fetchall()
    ]


def no_show_event(conn: PgConnection, org: UUID, entry: UUID) -> OutboxEvent:
    row = conn.execute(
        "SELECT id, payload FROM request_engine.outbox_messages WHERE organization_id = %s "
        "AND event_type = 'queue.entry_no_show.v1' AND aggregate_id = %s",
        (org, entry),
    ).fetchone()
    assert row is not None
    return OutboxEvent(
        id=cast(UUID, row[0]),
        organization_id=org,
        event_type="queue.entry_no_show.v1",
        schema_version=1,
        aggregate_kind="QueueEntry",
        aggregate_id=entry,
        payload=cast(dict[str, object], row[1]),
    )


async def called_then_no_show(
    client: AsyncClient, conn: PgConnection, queue: UUID, party: UUID
) -> UUID:
    turn = await desk_check_in(client, queue, party)
    called = await call_next_turn(client, queue)
    assert called is not None and called["id"] == turn["id"]
    revision = conn.execute(
        "SELECT revision FROM request_engine.queue_entries WHERE id = %s", (turn["id"],)
    ).fetchone()
    assert revision is not None
    marked = await client.post(
        f"/v1/queue-entries/{turn['id']}/no-show",
        json={"expected_revision": revision[0]},
        headers=turn_headers(token="staff", key=True),
    )
    assert marked.status_code == 200, marked.text
    return UUID(turn["id"])


def service_day(conn: PgConnection, org: UUID, queue: UUID) -> tuple[date, str]:
    row = conn.execute(
        "SELECT (clock_timestamp() AT TIME ZONE "
        "request_engine.service_queue_timezone(%s, %s))::date, "
        "request_engine.service_queue_timezone(%s, %s)",
        (org, queue, org, queue),
    ).fetchone()
    assert row is not None
    return cast(date, row[0]), cast(str, row[1])


@pytest.mark.asyncio
async def test_a_turn_marked_no_vino_is_offered_another_day_once_over_whatsapp(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "no-show-rebook")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, juan)
    event = no_show_event(e2e_admin_conn, org, entry)
    notices = handler(e2e_session_factory)
    await notices.handle_no_show(event)
    await notices.handle_no_show(event)  # an Outbox retry tells nobody twice

    told = tasks(e2e_admin_conn, entry, "queue_turn_no_show")
    assert len(told) == 1
    policy, context, expires = told[0]
    assert policy == {"channels": ["whatsapp"]}
    assert (context["ticket_number"], context["queue_entry_id"]) == (1, str(entry))
    today, tz = service_day(e2e_admin_conn, org, queue)
    assert context["service_date"] == today.isoformat()
    end_of_day = datetime.combine(today + timedelta(days=1), datetime.min.time(), ZoneInfo(tz))
    assert expires == end_of_day
    assert e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions s "
        "JOIN request_engine.communication_tasks t ON t.id = s.subject_id "
        "WHERE t.source_id = %s AND t.purpose = 'queue_turn_no_show' "
        "AND s.action_type = 'dispatch_task'",
        (entry,),
    ).fetchone() == (1,)


@pytest.mark.asyncio
async def test_no_message_on_a_closed_day_or_for_a_turn_that_is_not_a_no_show(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "no-show-closed")
    org, queue = sandbox.organization_id, sandbox.queue_id
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, ana)
    # The Location closed today (an hours exception that covers the call): no «no le vimos».
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.location_hours_exceptions (organization_id, location_id, "
        "during, exception_kind) VALUES (%s, %s, tstzrange(clock_timestamp() - "
        "interval '2 hours', clock_timestamp() + interval '2 hours', '[)'), 'unavailable')",
        (org, sandbox.location_id),
    )
    notices = handler(e2e_session_factory)
    await notices.handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    assert tasks(e2e_admin_conn, entry, "queue_turn_no_show") == []

    # A fact about a turn that is not a no-show (forged or stale) tells nothing either.
    walk_in = turn_party(e2e_admin_conn, org, "Sin falta", "+18095550177")
    async with client_with_actors(e2e_session_factory, actors) as client:
        waiting = await desk_check_in(client, queue, walk_in)
    stale = OutboxEvent(
        id=uuid4(),
        organization_id=org,
        event_type="queue.entry_no_show.v1",
        schema_version=1,
        aggregate_kind="QueueEntry",
        aggregate_id=UUID(waiting["id"]),
        payload={"queue_entry_id": waiting["id"], "queue_id": str(queue)},
    )
    await notices.handle_no_show(stale)
    assert tasks(e2e_admin_conn, UUID(waiting["id"]), "queue_turn_no_show") == []


def record_no_show(conn: PgConnection, org: UUID, reservation: UUID) -> None:
    conn.execute(
        "INSERT INTO request_engine.reservation_attendance (organization_id, reservation_id, "
        "status, no_show_at, source_key) VALUES (%s, %s, 'no_show', clock_timestamp(), "
        "'scheduled:no_show') ON CONFLICT (organization_id, reservation_id) DO UPDATE SET "
        "status = 'no_show', no_show_at = clock_timestamp(), source_key = 'scheduled:no_show'",
        (org, reservation),
    )


def reservation_event(org: UUID, reservation: UUID) -> OutboxEvent:
    return OutboxEvent(
        id=uuid4(),
        organization_id=org,
        event_type="reservation.no_show_recorded.v1",
        schema_version=1,
        aggregate_kind="Reservation",
        aggregate_id=reservation,
        payload={"reservation_id": str(reservation)},
    )


@pytest.mark.asyncio
async def test_an_appointment_no_show_is_offered_another_date_once_but_not_on_a_closed_day(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, _actors = world(e2e_admin_conn, "no-show-appointment")
    org = sandbox.organization_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    reservation = started_reservation(e2e_admin_conn, sandbox, juan)
    composition = PatientNoticeComposition(
        reader=PostgresReservationNoticeReader(e2e_session_factory),
        notices=PostgresPatientNoticeIntent(
            e2e_session_factory, follow_up_guard=PostgresFollowUpRecallGuard()
        ),
    )
    patient_notices = PatientNoticeOutboxHandler(composition)
    # A fact for an appointment whose attendance is not a no-show (forged or stale).
    await patient_notices.handle_no_show(reservation_event(org, reservation))
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []
    record_no_show(e2e_admin_conn, org, reservation)

    # While the Location's closure covers the appointment: never «no le vimos».
    closure = e2e_admin_conn.execute(
        "INSERT INTO request_engine.location_hours_exceptions (organization_id, location_id, "
        "during, exception_kind) VALUES (%s, %s, tstzrange(clock_timestamp() - "
        "interval '2 hours', clock_timestamp() + interval '2 hours', '[)'), 'unavailable') "
        "RETURNING id",
        (org, sandbox.location_id),
    ).fetchone()
    assert closure is not None
    await patient_notices.handle_no_show(reservation_event(org, reservation))
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []

    # The closure lifted (an open day): told once, although the appointment already began,
    # and an Outbox retry tells nobody twice.
    e2e_admin_conn.execute(
        "UPDATE request_engine.location_hours_exceptions SET active = false WHERE id = %s",
        (closure[0],),
    )
    await patient_notices.handle_no_show(reservation_event(org, reservation))
    await patient_notices.handle_no_show(reservation_event(org, reservation))
    told = tasks(e2e_admin_conn, reservation, "appointment_no_show")
    assert len(told) == 1
    policy, context, _expires = told[0]
    assert policy == {"channels": ["whatsapp"]}
    assert context["reservation_id"] == str(reservation)
    assert context["start_at"] is not None
