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
Audit 2026-12-01 adds: a turn of an earlier day, one already closed by the end-of-day
close or covered by the professional's closure being told; a patient with another turn
in line or a later appointment asked «¿le buscamos otro día?»; two messages for one visit
(a remote turn linked to the appointment); a stale offer sent because nothing re-checks it
when it is about to go out. The appointment's «no vino» now comes from the real
``evaluate_no_show`` (the service's automatic no-show time), not from seeded attendance.
Quiet hours (``expire``) are proven in tests/db/test_quiet_hours.py.

Execution boundary: the desk's call and «no vino» go through the real ASGI app on the
runtime role; the Outbox fact is fed to the real worker handlers (Queue reader +
Communications intent, Booking reader + Communications intent) on the same login. The
admin connection seeds the tenant, a closure, the appointment and its recorded no-show
(the triggering fact), and reads the authoritative task rows as the oracle.
"""

from datetime import date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent
from request_engine.entrypoints.worker.patient_notice_events import PatientNoticeOutboxHandler
from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.entrypoints.worker.reservation_lifecycle import PatientNoticeComposition
from request_engine.modules.booking.adapters.db.attendance_commands import (
    PostgresAttendanceCommands,
)
from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresFollowUpRecallGuard,
    PostgresNoShowNoticeGuard,
    PostgresReservationNoticeReader,
)
from request_engine.modules.booking.application.commands.evaluate_no_show import (
    EvaluateNoShowCommand,
    evaluate_no_show,
)
from request_engine.modules.booking.contracts.attendance import AttendanceOutcomeStatus
from request_engine.modules.communications.adapters.db.delivery_store import (
    DeliveryWorkKind,
    prepare_dispatch,
)
from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    PostgresPatientNoticeIntent,
)
from request_engine.modules.communications.adapters.db.queue_turn_notice_intent import (
    PostgresQueueTurnNoticeIntent,
)
from request_engine.modules.queue.adapters.db.turn_no_show_notice import (
    PostgresTurnNoShowGuard,
    PostgresTurnNoShowNotice,
)
from request_engine.modules.queue.adapters.db.turn_notice_reader import PostgresTurnNoticeReader
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.context import ActorContext

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors
from .test_queue_turns_http import (
    ANA,
    JUAN,
    STAFF,
    call_next_turn,
    desk_check_in,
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


@pytest.fixture(autouse=True)
def not_around_local_midnight() -> None:
    """Every case here is about «the same local day»: a visit set 20 minutes ago or a turn
    admitted a moment ago belongs to yesterday right after midnight. Skip that band
    (23:55-00:30 Santo Domingo, the sandbox's clock) instead of proving a different day."""

    local = datetime.now(ZoneInfo("America/Santo_Domingo")).time()
    if local >= time(23, 55) or local < time(0, 30):
        pytest.skip("same-day proofs do not run around local midnight")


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
    reservation = no_show_reservation(e2e_admin_conn, sandbox, juan)
    patient_notices = patient_notice_handler(e2e_session_factory)
    # A fact for an appointment whose attendance is not a no-show (forged or stale).
    await patient_notices.handle_no_show(reservation_event(org, reservation))
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []
    # The real «no vino»: the service's automatic no-show time elapsed (audit 2026-12-01:
    # the only way an appointment gets one today) and Booking records it.
    recorded = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)

    # While the Location's closure covers the appointment: never «no le vimos».
    closure = e2e_admin_conn.execute(
        "INSERT INTO request_engine.location_hours_exceptions (organization_id, location_id, "
        "during, exception_kind) VALUES (%s, %s, tstzrange(clock_timestamp() - "
        "interval '2 hours', clock_timestamp() + interval '2 hours', '[)'), 'unavailable') "
        "RETURNING id",
        (org, sandbox.location_id),
    ).fetchone()
    assert closure is not None
    await patient_notices.handle_no_show(recorded)
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []

    # The closure lifted (an open day): told once, although the appointment already began,
    # and an Outbox retry tells nobody twice.
    e2e_admin_conn.execute(
        "UPDATE request_engine.location_hours_exceptions SET active = false WHERE id = %s",
        (closure[0],),
    )
    await patient_notices.handle_no_show(recorded)
    await patient_notices.handle_no_show(recorded)
    told = tasks(e2e_admin_conn, reservation, "appointment_no_show")
    assert len(told) == 1
    policy, context, _expires = told[0]
    assert policy == {"channels": ["whatsapp"]}
    assert context["reservation_id"] == str(reservation)
    assert context["start_at"] is not None


# --- Audit 2026-12-01 -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_by", ["past_day", "day_closed", "professional_closure"])
async def test_no_message_for_a_past_day_a_closed_day_or_the_professionals_closure(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory, closed_by: str
) -> None:
    """A turn of an earlier day (never closed), one the end-of-day close already closed,
    or one whose professional closed the time is never told «no le vimos». Defects: the
    same-day check missing, ``day_closed_at`` ignored, the professional's schedule
    exception (only the Location's hours exception) checked."""

    sandbox, actors = world(e2e_admin_conn, f"no-show-{closed_by.replace('_', '-')}")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, juan)
    if closed_by == "past_day":
        # A turn of yesterday that the end-of-day close never reached (its service day is
        # immutable, so it is admitted on that day and walked through call and «no vino»).
        row = e2e_admin_conn.execute(
            "WITH t AS (SELECT clock_timestamp() - interval '1 day' AS at) "
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id, service_date, admitted_at, arrived_at) SELECT %s, %s, %s, "
            "(clock_timestamp() AT TIME ZONE request_engine.service_queue_timezone(%s, %s))"
            "::date - 1, t.at, t.at FROM t RETURNING id",
            (org, queue, juan, org, queue),
        ).fetchone()
        assert row is not None
        entry = cast(UUID, row[0])
        for change in (
            "status = 'called', called_at = clock_timestamp() - interval '1 day'",
            "status = 'no_show'",
        ):
            e2e_admin_conn.execute(
                "UPDATE request_engine.queue_entries SET "
                + change
                + ", revision = revision + 1 WHERE id = %s",
                (entry,),
            )
        stale = OutboxEvent(
            id=uuid4(),
            organization_id=org,
            event_type="queue.entry_no_show.v1",
            schema_version=1,
            aggregate_kind="QueueEntry",
            aggregate_id=entry,
            payload={"queue_entry_id": str(entry), "queue_id": str(queue)},
        )
        await handler(e2e_session_factory).handle_no_show(stale)
        assert tasks(e2e_admin_conn, entry, "queue_turn_no_show") == []
        return
    if closed_by == "day_closed":
        e2e_admin_conn.execute(
            "UPDATE request_engine.queue_entries SET day_closed_at = clock_timestamp(), "
            "revision = revision + 1 WHERE id = %s",
            (entry,),
        )
    else:
        e2e_admin_conn.execute(
            "UPDATE request_engine.service_queues SET resource_id = %s, "
            "revision = revision + 1 WHERE id = %s",
            (sandbox.resource_id, queue),
        )
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.schedule_exceptions (organization_id, resource_id, "
            "during, exception_kind) VALUES (%s, %s, tstzrange(clock_timestamp() - "
            "interval '2 hours', clock_timestamp() + interval '2 hours', '[)'), "
            "'unavailable')",
            (org, sandbox.resource_id),
        )
    await handler(e2e_session_factory).handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    assert tasks(e2e_admin_conn, entry, "queue_turn_no_show") == []


@pytest.mark.asyncio
async def test_no_message_when_the_patient_already_has_another_turn_in_line(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Defect: «¿le buscamos otro día?» to a patient who already took another turn."""

    sandbox, actors = world(e2e_admin_conn, "no-show-other-turn")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, juan)
        await desk_check_in(client, queue, juan)  # he is back in line today
    await handler(e2e_session_factory).handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    assert tasks(e2e_admin_conn, entry, "queue_turn_no_show") == []


def no_show_reservation(
    conn: PgConnection, sandbox: TenantSandbox, party: UUID, *, start: str = "20 minutes"
) -> UUID:
    """An appointment of today whose start passed, with the automatic «no vino» time
    (``no_show_after_minutes``) its service must have for the appointment notice."""

    assignment = conn.execute(
        "SELECT id FROM request_engine.resource_location_assignments "
        "WHERE organization_id = %s AND resource_id = %s",
        (sandbox.organization_id, sandbox.resource_id),
    ).fetchone()
    assert assignment is not None
    policy = '{"slot_step_minutes": 15, "attendance": {"no_show_after_minutes": 15}}'
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO request_engine.reservations (organization_id, offering_version_id, "
            "subject_party_id, location_id, during, booking_policy_snapshot) VALUES "
            "(%s, %s, %s, %s, tstzrange(date_trunc('minute', clock_timestamp()) - "
            "CAST(%s AS interval), date_trunc('minute', clock_timestamp()) - CAST(%s AS "
            "interval) + interval '30 minutes', '[)'), CAST(%s AS jsonb)) RETURNING id",
            (
                sandbox.organization_id,
                sandbox.offering_version_id,
                party,
                sandbox.location_id,
                start,
                start,
                policy,
            ),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO request_engine.capacity_claims (organization_id, resource_id, "
            "requirement_id, reservation_id, resource_location_assignment_id, during, quantity) "
            "SELECT organization_id, %s, %s, id, %s, during, 1 "
            "FROM request_engine.reservations WHERE id = %s",
            (sandbox.resource_id, sandbox.requirement_id, assignment[0], row[0]),
        )
    return cast(UUID, row[0])


async def evaluated_no_show(
    conn: PgConnection, factory: SessionFactory, sandbox: TenantSandbox, reservation: UUID
) -> OutboxEvent:
    """The real «no vino» of an appointment (``evaluate_no_show``) and its Outbox fact."""

    state = await evaluate_no_show(
        PostgresAttendanceCommands(factory),
        EvaluateNoShowCommand(
            organization_id=sandbox.organization_id,
            principal_id=sandbox.principal_id,
            reservation_id=reservation,
            idempotency_key=f"no-show-{uuid4().hex}",
        ),
    )
    assert state.outcome_status is AttendanceOutcomeStatus.NO_SHOW
    row = conn.execute(
        "SELECT id, payload FROM request_engine.outbox_messages WHERE organization_id = %s "
        "AND event_type = 'reservation.no_show_recorded.v1' AND aggregate_id = %s",
        (sandbox.organization_id, reservation),
    ).fetchone()
    assert row is not None
    return OutboxEvent(
        id=cast(UUID, row[0]),
        organization_id=sandbox.organization_id,
        event_type="reservation.no_show_recorded.v1",
        schema_version=1,
        aggregate_kind="Reservation",
        aggregate_id=reservation,
        payload=cast(dict[str, object], row[1]),
    )


def patient_notice_handler(factory: SessionFactory) -> PatientNoticeOutboxHandler:
    return PatientNoticeOutboxHandler(
        PatientNoticeComposition(
            reader=PostgresReservationNoticeReader(factory),
            notices=PostgresPatientNoticeIntent(
                factory, follow_up_guard=PostgresFollowUpRecallGuard()
            ),
        )
    )


@pytest.mark.asyncio
async def test_no_appointment_message_when_another_appointment_is_already_booked(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, _actors = world(e2e_admin_conn, "no-show-later-visit")
    juan = turn_party(e2e_admin_conn, sandbox.organization_id, "Juan", JUAN)
    reservation = no_show_reservation(e2e_admin_conn, sandbox, juan)
    # He already holds another appointment later (any service): nothing to rebook.
    no_show_reservation(e2e_admin_conn, sandbox, juan, start="-3 hours")
    event = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)
    await patient_notice_handler(e2e_session_factory).handle_no_show(event)
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []


@pytest.mark.asyncio
async def test_remote_turn_of_an_appointment_marked_no_vino_sends_one_message_not_two(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """A remote turn linked to today's appointment: the desk marks the turn «no vino»
    (``queue_turn_no_show``) and later the appointment's automatic no-show fires. Defect:
    the patient gets two «no le vimos» for one visit."""

    sandbox, actors = world(e2e_admin_conn, "no-show-one-visit")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    reservation = no_show_reservation(e2e_admin_conn, sandbox, juan)
    async with client_with_actors(e2e_session_factory, actors) as client:
        joined = await client.post(
            f"/v1/queues/{queue}/join",
            json={
                "subject_party_id": str(juan),
                "presence": "remote",
                "reservation_id": str(reservation),
            },
            headers=turn_headers(JUAN, key=True),
        )
        assert joined.status_code == 201, joined.text
        entry = UUID(joined.json()["id"])
        # Precondition: the desk called him (a remote patient is called when it is his
        # turn; how is proven in the queue suite).
        e2e_admin_conn.execute(
            "UPDATE request_engine.queue_entries SET status = 'called', "
            "called_at = clock_timestamp(), revision = revision + 1 WHERE id = %s",
            (entry,),
        )
        revision = e2e_admin_conn.execute(
            "SELECT revision FROM request_engine.queue_entries WHERE id = %s", (entry,)
        ).fetchone()
        assert revision is not None
        marked = await client.post(
            f"/v1/queue-entries/{entry}/no-show",
            json={"expected_revision": revision[0]},
            headers=turn_headers(token="staff", key=True),
        )
        assert marked.status_code == 200, marked.text
    await handler(e2e_session_factory).handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    event = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)
    await patient_notice_handler(e2e_session_factory).handle_no_show(event)

    assert len(tasks(e2e_admin_conn, entry, "queue_turn_no_show")) == 1
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []


async def prepare(factory: SessionFactory, org: UUID, task_id: UUID) -> Any:
    async with tenant_transaction(factory, org) as session:
        return await prepare_dispatch(
            session,
            organization_id=org,
            communication_task_id=task_id,
            configured_provider_keys=("provider-a",),
            no_show_guards={
                "appointment_no_show": PostgresNoShowNoticeGuard(),
                "queue_turn_no_show": PostgresTurnNoShowGuard(),
            },
        )


def task_id_and_status(conn: PgConnection, source: UUID, purpose: str) -> tuple[UUID, str]:
    row = conn.execute(
        "SELECT id, status FROM request_engine.communication_tasks "
        "WHERE source_id = %s AND purpose = %s",
        (source, purpose),
    ).fetchone()
    assert row is not None
    return cast(UUID, row[0]), cast(str, row[1])


@pytest.mark.asyncio
async def test_offer_is_rechecked_when_it_is_about_to_be_sent(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Created while due, stale when sent: the turn's office closed after the call, the
    appointment's patient booked another visit. Defect: the send-time path trusting the
    creation-time read (no re-check), so the stale offer goes out."""

    sandbox, actors = world(e2e_admin_conn, "no-show-dispatch-guard")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, juan)
    await handler(e2e_session_factory).handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    reservation = no_show_reservation(e2e_admin_conn, sandbox, ana)
    event = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)
    await patient_notice_handler(e2e_session_factory).handle_no_show(event)
    turn_task, _ = task_id_and_status(e2e_admin_conn, entry, "queue_turn_no_show")
    appointment_task, _ = task_id_and_status(e2e_admin_conn, reservation, "appointment_no_show")

    e2e_admin_conn.execute(
        "INSERT INTO request_engine.location_hours_exceptions (organization_id, location_id, "
        "during, exception_kind) VALUES (%s, %s, tstzrange(clock_timestamp() - "
        "interval '2 hours', clock_timestamp() + interval '2 hours', '[)'), 'unavailable')",
        (org, sandbox.location_id),
    )
    work = await prepare(e2e_session_factory, org, turn_task)
    assert work.skip_reason == "no_show_superseded"
    assert task_id_and_status(e2e_admin_conn, entry, "queue_turn_no_show")[1] == "cancelled"

    e2e_admin_conn.execute(
        "UPDATE request_engine.location_hours_exceptions SET active = false "
        "WHERE organization_id = %s",
        (org,),
    )
    no_show_reservation(e2e_admin_conn, sandbox, ana, start="-3 hours")
    work = await prepare(e2e_session_factory, org, appointment_task)
    assert work.skip_reason == "no_show_superseded"
    assert task_id_and_status(e2e_admin_conn, reservation, "appointment_no_show")[1] == (
        "cancelled"
    )
    assert e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.communication_deliveries d "
        "JOIN request_engine.communication_tasks t ON t.id = d.communication_task_id "
        "WHERE t.id IN (%s, %s)",
        (turn_task, appointment_task),
    ).fetchone() == (0,)


# --- Round-2 audit (2026-12-01) ---------------------------------------------------------


@pytest.mark.asyncio
async def test_no_turn_message_when_the_patient_already_has_a_later_appointment(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Defect: the queue side only looks at other turns, so a patient who already booked
    an appointment for later is asked «¿le buscamos otro día?»."""

    sandbox, actors = world(e2e_admin_conn, "no-show-turn-then-appointment")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, juan)
    no_show_reservation(e2e_admin_conn, sandbox, juan, start="-3 hours")
    await handler(e2e_session_factory).handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    assert tasks(e2e_admin_conn, entry, "queue_turn_no_show") == []


@pytest.mark.asyncio
async def test_no_appointment_message_when_the_patient_is_in_line_today(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Defect: the appointment side only looks at other appointments, so a patient who
    took a queue turn (not linked to the appointment) is asked to rebook."""

    sandbox, actors = world(e2e_admin_conn, "no-show-appointment-then-turn")
    juan = turn_party(e2e_admin_conn, sandbox.organization_id, "Juan", JUAN)
    reservation = no_show_reservation(e2e_admin_conn, sandbox, juan)
    async with client_with_actors(e2e_session_factory, actors) as client:
        await desk_check_in(client, sandbox.queue_id, juan)
    event = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)
    await patient_notice_handler(e2e_session_factory).handle_no_show(event)
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []


@pytest.mark.asyncio
async def test_still_valid_offer_passes_the_send_time_recheck(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """The positive side of the send-time re-check: a still-valid «no vino» goes out
    through the real guards (quiet hours off for this organization so the proof does not
    depend on the hour). Defect: a guard that always refuses (no offer ever sent)."""

    sandbox, actors = world(e2e_admin_conn, "no-show-guard-sends")
    org, queue = sandbox.organization_id, sandbox.queue_id
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.organization_quiet_hours (organization_id, enabled, "
        "local_start, local_end, revision) VALUES (%s, false, '21:00', '07:00', 1)",
        (org,),
    )
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entry = await called_then_no_show(client, e2e_admin_conn, queue, juan)
    await handler(e2e_session_factory).handle_no_show(no_show_event(e2e_admin_conn, org, entry))
    reservation = no_show_reservation(e2e_admin_conn, sandbox, ana)
    event = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)
    await patient_notice_handler(e2e_session_factory).handle_no_show(event)

    for source, purpose in ((entry, "queue_turn_no_show"), (reservation, "appointment_no_show")):
        task_id, _ = task_id_and_status(e2e_admin_conn, source, purpose)
        work = await prepare(e2e_session_factory, org, task_id)
        assert work.kind is DeliveryWorkKind.SEND, (purpose, work.skip_reason)
        assert task_id_and_status(e2e_admin_conn, source, purpose)[1] == "delivering"


@pytest.mark.asyncio
async def test_appointment_of_yesterday_night_marked_after_midnight_is_not_told(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Round-3 audit: an appointment at 23:50 whose «no vino» is recorded after midnight
    (the next local day) gets no «¿le buscamos otro día?» - the same day is over, and the
    send-time re-check agrees. Defect: «today» judged in UTC or from the record instant."""

    sandbox, _actors = world(e2e_admin_conn, "no-show-after-midnight")
    org = sandbox.organization_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    row = e2e_admin_conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    zone = ZoneInfo("America/Santo_Domingo")
    now = cast(datetime, row[0])
    yesterday_night = datetime.combine(
        now.astimezone(zone).date() - timedelta(days=1), time(23, 50), zone
    )
    ago = int((now - yesterday_night).total_seconds())
    reservation = no_show_reservation(e2e_admin_conn, sandbox, juan, start=f"{ago} seconds")
    event = await evaluated_no_show(e2e_admin_conn, e2e_session_factory, sandbox, reservation)
    await patient_notice_handler(e2e_session_factory).handle_no_show(event)
    assert tasks(e2e_admin_conn, reservation, "appointment_no_show") == []
    async with tenant_transaction(e2e_session_factory, org) as session:
        assert not await PostgresNoShowNoticeGuard().no_show_notice_still_due(
            session, organization_id=org, source_id=reservation
        )
