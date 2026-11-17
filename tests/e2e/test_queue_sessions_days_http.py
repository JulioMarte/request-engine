"""The complete arrival-order queue over HTTP (ADR 0030, F2-F8 and F10).

Protected guarantees: INV-QUEUE-SESSION-001 (a turn belongs to one session; numbers
restart per (queue, day, session); sessions sharing a weekday never overlap; a session
with active turns is never removed silently), INV-QUEUE-FUTURE-001 (a turn for a later
day only within ``advance_days``, never in the room, never past the session's cap minus
the walk-in reserve; every counted refusal is a durable, contact-free fact),
INV-QUEUE-REPRESENTATION-001 (a client-to-client Representation that may book or manage
the patient's appointments may take and manage their turn; the number that took a turn
for someone without a number manages it; a stranger's number does neither), and
INV-QUEUE-RELEASE-001 (a closed day releases exactly the waiting turns whose whole day
it covers, records why, and tells each patient once).

Plausible defects that must turn this red: one counter shared by both sessions; a
later-day turn without a session on a two-session day; the session cap ignored or the
walk-in reserve not applied to it; a refusal not recorded (or a past-day mistake
counted); a session removed while it still has turns; a stranger taking or reading a
turn for somebody; a representative's turn not listed in «mis turnos»; a delay or
day-before notice told twice or to a turn taken after it; a closure releasing a turn of
another day, or a retry telling a patient twice; an in-person arrival with somebody
else's appointment admitted.

Execution boundary: the real application over ASGI with the runtime role on PostgreSQL
18; the worker's notice reader, closure release and Communications intent run for real
against the same database. Preconditions (tenant, parties, contact points,
representations, an appointment that started, a turn taken yesterday for tomorrow) use
the admin connection; outcomes are read back from authoritative rows.
"""

import json
from datetime import date, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent
from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.modules.communications.adapters.db.queue_turn_notice_intent import (
    PostgresQueueTurnNoticeIntent,
)
from request_engine.modules.queue.adapters.db.turn_closure_release import (
    PostgresTurnClosureRelease,
)
from request_engine.modules.queue.adapters.db.turn_notice_reader import PostgresTurnNoticeReader
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors as client_for
from .test_queue_turns_http import (
    ANA,
    JUAN,
    OTHER,
    STAFF,
    remote_join,
    row_id,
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
    pytest.mark.security,
]

MOM, ROSA = "+18095550133", "+18095550144"
DESK = STAFF | {
    "queue.configure_sessions",
    "queue.report_delay",
    "queue.issue_turn",
    "queue.read_metrics",
    "queue.list",
    "queue.set_priority",
}


def world(conn: PgConnection, prefix: str) -> tuple[Any, dict[str, ActorContext]]:
    sandbox, actors = turn_world(conn, prefix)
    staff = actors["staff"]
    actors["staff"] = ActorContext(
        organization_id=staff.organization_id,
        principal_id=staff.principal_id,
        capabilities=frozenset(DESK),
    )
    return sandbox, actors


def queue_today(conn: PgConnection, org: UUID, queue: UUID) -> date:
    row = conn.execute(
        "SELECT (clock_timestamp() AT TIME ZONE "
        "request_engine.service_queue_timezone(%s, %s))::date, "
        "request_engine.service_queue_timezone(%s, %s)",
        (org, queue, org, queue),
    ).fetchone()
    assert row is not None
    return cast(date, row[0])


def queue_zone(conn: PgConnection, org: UUID, queue: UUID) -> ZoneInfo:
    row = conn.execute(
        "SELECT request_engine.service_queue_timezone(%s, %s)", (org, queue)
    ).fetchone()
    assert row is not None
    return ZoneInfo(cast(str, row[0]))


def desk(key: bool = True) -> dict[str, str]:
    return turn_headers(token="staff", key=key)


async def create_session(client: AsyncClient, queue: UUID, **body: object) -> dict[str, Any]:
    response = await client.post(f"/v1/queues/{queue}/sessions", json=body, headers=desk())
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def join_on(
    client: AsyncClient, queue: UUID, party: UUID, number: str, day: date, session: str | None
) -> Any:
    body: dict[str, object] = {
        "subject_party_id": str(party),
        "presence": "remote",
        "service_date": day.isoformat(),
    }
    if session is not None:
        body["queue_session_id"] = session
    return await client.post(
        f"/v1/queues/{queue}/join", json=body, headers=turn_headers(number, key=True)
    )


@pytest.mark.asyncio
async def test_sessions_number_per_session_and_later_day_rules(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "queue-sessions")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    rosa = turn_party(e2e_admin_conn, org, "Rosa", ROSA)
    pedro = turn_party(e2e_admin_conn, org, "Pedro", None)
    today = queue_today(e2e_admin_conn, org, queue)
    day = today + timedelta(days=2)
    every_day = [1, 2, 3, 4, 5, 6, 7]
    async with client_for(e2e_session_factory, actors) as client:
        # A queue created after ADR 0030 takes turns 7 days ahead without any policy row.
        policy = await client.get(f"/v1/queues/{queue}/policy", headers=desk(False))
        assert policy.status_code == 200
        assert (policy.json()["advance_days"], policy.json()["revision"]) == (7, 0)

        morning = await create_session(
            client,
            queue,
            display_name="Mañana",
            iso_weekdays=every_day,
            starts_at="00:00",
            ends_at="12:00",
            turn_cap=3,
        )
        afternoon = await create_session(
            client, queue, display_name="Tarde", iso_weekdays=every_day, starts_at="12:00"
        )
        overlap = await client.post(
            f"/v1/queues/{queue}/sessions",
            json={"display_name": "Otra", "iso_weekdays": [3], "starts_at": "11:00"},
            headers=desk(),
        )
        assert overlap.status_code == 409
        assert overlap.json()["error"]["code"] == "queue_session_overlap"
        taken = await client.post(
            f"/v1/queues/{queue}/sessions",
            json={"display_name": "mañana", "iso_weekdays": [3], "starts_at": "20:00"},
            headers=desk(),
        )
        assert taken.json()["error"]["code"] == "queue_session_name_taken"

        # Two sessions that day: the caller must say which one.
        required = await join_on(client, queue, juan, JUAN, day, None)
        assert required.status_code == 422, required.text
        error = required.json()["error"]
        assert error["code"] == "queue_session_required"
        assert [item["display_name"] for item in error["details"]["sessions"]] == [
            "Mañana",
            "Tarde",
        ]

        first = await join_on(client, queue, juan, JUAN, day, morning["queue_session_id"])
        second = await join_on(client, queue, ana, ANA, day, morning["queue_session_id"])
        assert first.status_code == second.status_code == 201, second.text
        assert (first.json()["ticket_number"], second.json()["ticket_number"]) == (1, 2)
        assert first.json()["queue_session_id"] == morning["queue_session_id"]
        assert first.json()["service_date"] == day.isoformat()

        # The desk gives Pedro (no WhatsApp) the afternoon: its own notebook starts at 1.
        issued = await client.post(
            f"/v1/queues/{queue}/turns",
            json={
                "subject_party_id": str(pedro),
                "service_date": day.isoformat(),
                "queue_session_id": afternoon["queue_session_id"],
            },
            headers=desk(),
        )
        assert issued.status_code == 201, issued.text
        assert (issued.json()["ticket_number"], issued.json()["present"]) == (1, False)

        # Cap 3 minus the 30 % walk-in reserve = 2 remote turns in the morning.
        full = await join_on(client, queue, rosa, ROSA, day, morning["queue_session_id"])
        assert full.status_code == 409
        details = full.json()["error"]["details"]
        assert (details["reason"], details["cap"]) == ("remote_cap_reached", 2)
        assert details["queue_session_id"] == morning["queue_session_id"]

        beyond = await join_on(
            client, queue, rosa, ROSA, today + timedelta(days=8), afternoon["queue_session_id"]
        )
        assert beyond.status_code == 409
        assert beyond.json()["error"]["details"]["reason"] == "beyond_advance_days"
        assert (
            beyond.json()["error"]["details"]["max_date"] == (today + timedelta(days=7)).isoformat()
        )
        past = await join_on(
            client, queue, rosa, ROSA, today - timedelta(days=1), afternoon["queue_session_id"]
        )
        assert past.json()["error"]["details"]["reason"] == "past_day"
        in_room = await client.post(
            f"/v1/queues/{queue}/join",
            json={
                "subject_party_id": str(rosa),
                "presence": "on_site",
                "service_date": day.isoformat(),
            },
            headers=turn_headers(ROSA, key=True),
        )
        assert in_room.json()["error"]["details"]["reason"] == "on_site_requires_today"

        availability = await client.get(
            f"/v1/queues/{queue}/turn-availability",
            params={"from_date": day.isoformat(), "days": 1},
            headers=desk(False),
        )
        assert availability.status_code == 200, availability.text
        sessions = {
            item["display_name"]: item for item in availability.json()["days"][0]["sessions"]
        }
        assert availability.json()["days"][0]["open"] is True
        assert (sessions["Mañana"]["turns_given"], sessions["Mañana"]["places_left"]) == (2, 1)
        assert sessions["Mañana"]["remote_places_left"] == 0
        assert (sessions["Tarde"]["turns_given"], sessions["Tarde"]["places_left"]) == (1, None)

        mine = await client.get("/v1/queue-tickets/mine", headers=turn_headers(ANA))
        assert mine.status_code == 200, mine.text
        ticket = next(item for item in mine.json() if item["service_date"] == day.isoformat())
        assert (ticket["ticket_number"], ticket["session_display_name"]) == (2, "Mañana")
        assert ticket["ahead"]["total"] == 1

        metrics = await client.get(
            f"/v1/queues/{queue}/metrics",
            params={"from_date": today.isoformat(), "to_date": day.isoformat()},
            headers=desk(False),
        )
        assert metrics.status_code == 200, metrics.text
        body = metrics.json()
        row = next(
            item for item in body["days"] if item["queue_session_id"] == morning["queue_session_id"]
        )
        assert (row["turns_given"], row["remote_turns_given"], row["refused"]) == (2, 2, 1)
        assert row["refused_by_reason"] == {"remote_cap_reached": 1}
        assert (body["refused_future_day"], body["refused_total"]) == (1, 2)

        # The morning still has turns on that day: it cannot lose that weekday or vanish.
        dropped = await client.put(
            f"/v1/queues/{queue}/sessions/{morning['queue_session_id']}",
            json={
                "display_name": "Mañana",
                "iso_weekdays": [weekday for weekday in every_day if weekday != day.isoweekday()],
                "starts_at": "00:00",
                "ends_at": "12:00",
                "turn_cap": 3,
                "expected_revision": morning["revision"],
            },
            headers=desk(),
        )
        assert dropped.status_code == 409
        assert dropped.json()["error"]["code"] == "queue_session_has_active_turns"
        removed = await client.post(
            f"/v1/queues/{queue}/sessions/{morning['queue_session_id']}/deactivate",
            json={"expected_revision": morning["revision"]},
            headers=desk(),
        )
        assert removed.json()["error"]["details"]["active_turns"] == 2

    rows = e2e_admin_conn.execute(
        "SELECT s.display_name, e.ticket_number FROM request_engine.queue_entries e "
        "JOIN request_engine.queue_sessions s ON s.id = e.queue_session_id "
        "WHERE e.organization_id = %s AND e.service_date = %s ORDER BY 1, 2",
        (org, day),
    ).fetchall()
    assert rows == [("Mañana", 1), ("Mañana", 2), ("Tarde", 1)]
    refusals = e2e_admin_conn.execute(
        "SELECT reason, joined_via FROM request_engine.queue_turn_refusals "
        "WHERE organization_id = %s ORDER BY reason",
        (org,),
    ).fetchall()
    # past_day and on_site_requires_today are mistakes, not demand: not counted.
    assert refusals == [("beyond_advance_days", "agent"), ("remote_cap_reached", "agent")]
    assert e2e_admin_conn.execute(
        "SELECT active FROM request_engine.queue_sessions WHERE id = %s",
        (morning["queue_session_id"],),
    ).fetchone() == (True,)


@pytest.mark.asyncio
async def test_turn_for_a_daughter_by_representation_and_by_the_desk(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "queue-for-another")
    org, queue = sandbox.organization_id, sandbox.queue_id
    mom = turn_party(e2e_admin_conn, org, "Mamá", MOM)
    daughter = turn_party(e2e_admin_conn, org, "Hija", None)
    turn_party(e2e_admin_conn, org, "Extraño", OTHER)
    for scope in ("appointments.book", "appointments.manage"):
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.party_representations (organization_id, "
            "representative_party_id, represented_party_id, scope_key, authority_kind, "
            "grant_source, granted_by_principal_id, provenance_reference, valid_until) "
            "VALUES (%s, %s, %s, %s, 'authorized_contact', 'holder_channel', %s, 'probe', "
            "clock_timestamp() + interval '60 days')",
            (org, mom, daughter, scope, sandbox.principal_id),
        )
    async with client_for(e2e_session_factory, actors) as client:
        stranger = await client.post(
            f"/v1/queues/{queue}/join",
            json={"subject_party_id": str(daughter), "presence": "remote"},
            headers=turn_headers(OTHER, key=True),
        )
        assert stranger.status_code == 403
        assert stranger.json()["error"]["code"] == "party_authority_required"

        joined = await remote_join(client, queue, daughter, MOM)
        mine = await client.get("/v1/queue-tickets/mine", headers=turn_headers(MOM))
        assert [item["queue_entry_id"] for item in mine.json()] == [joined["id"]]
        assert mine.json()[0]["subject_display_name"] == "Hija"
        foreign = await client.get(
            f"/v1/queue-entries/{joined['id']}/ticket", headers=turn_headers(OTHER)
        )
        assert foreign.status_code == 403

        # Without the manage Representation, the number that took the turn for somebody
        # without a number of their own still manages it (joined-by).
        e2e_admin_conn.execute(
            "UPDATE request_engine.party_representations SET status = 'revoked', "
            "revoked_at = clock_timestamp(), revoked_by_principal_id = %s, "
            "revocation_reason = 'probe', revision = revision + 1 "
            "WHERE organization_id = %s AND scope_key = 'appointments.manage'",
            (sandbox.principal_id, org),
        )
        left = await client.post(
            f"/v1/queues/{queue}/entries/{joined['id']}/leave",
            json={"expected_revision": joined["revision"], "reason": "day_before_declined"},
            headers=turn_headers(MOM, key=True),
        )
        assert left.status_code == 200, left.text
        assert left.json()["status"] == "cancelled"

        pedro = turn_party(e2e_admin_conn, org, "Pedro", None)
        issued = await client.post(
            f"/v1/queues/{queue}/turns",
            json={"subject_party_id": str(pedro), "priority": "preferential"},
            headers=desk(),
        )
        assert issued.status_code == 201, issued.text

    audit = e2e_admin_conn.execute(
        "SELECT details->'subject_authority'->>'mode', details->>'joined_via' "
        "FROM request_engine.audit_records WHERE organization_id = %s "
        "AND command_name IN ('queue.join', 'queue.issue_turn') ORDER BY created_at",
        (org,),
    ).fetchall()
    assert audit == [("party_representation", "agent"), ("operator", "staff")]
    left_by = e2e_admin_conn.execute(
        "SELECT details->'subject_authority'->>'mode' FROM request_engine.audit_records "
        "WHERE organization_id = %s AND command_name = 'queue.leave'",
        (org,),
    ).fetchone()
    assert left_by == ("joined_by",)
    assert e2e_admin_conn.execute(
        "SELECT joined_via, joined_presence FROM request_engine.queue_entries WHERE id = %s",
        (issued.json()["id"],),
    ).fetchone() == ("staff", "remote")


@pytest.mark.asyncio
async def test_holder_arrives_with_todays_appointment(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "queue-arrival-booking")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    reservation = started_reservation(e2e_admin_conn, sandbox, juan)
    async with client_for(e2e_session_factory, actors) as client:
        borrowed = await client.post(
            f"/v1/queues/{queue}/join",
            json={
                "subject_party_id": str(ana),
                "presence": "on_site",
                "reservation_id": str(reservation),
            },
            headers=turn_headers(ANA, key=True),
        )
        assert borrowed.status_code in (409, 422), borrowed.text
        arrived = await client.post(
            f"/v1/queues/{queue}/join",
            json={
                "subject_party_id": str(juan),
                "presence": "on_site",
                "reservation_id": str(reservation),
            },
            headers=turn_headers(JUAN, key=True),
        )
        assert arrived.status_code == 201, arrived.text
        assert arrived.json()["present"] is True
    assert e2e_admin_conn.execute(
        "SELECT reservation_id FROM request_engine.queue_entries WHERE id = %s",
        (arrived.json()["id"],),
    ).fetchone() == (reservation,)
    assert e2e_admin_conn.execute(
        "SELECT status FROM request_engine.reservation_attendance WHERE reservation_id = %s",
        (reservation,),
    ).fetchone() == ("checked_in",)
    assert e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.queue_entries WHERE subject_party_id = %s",
        (ana,),
    ).fetchone() == (0,)


def tomorrow_turn_taken_yesterday(
    conn: PgConnection, org: UUID, queue: UUID, party: UUID, tomorrow: date
) -> UUID:
    """A remote turn somebody took yesterday for tomorrow (a valid prior state)."""

    contact = row_id(
        conn,
        "SELECT id FROM request_engine.party_contact_points WHERE party_id = %s",
        (party,),
    )
    return row_id(
        conn,
        "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
        "subject_party_id, admitted_at, service_date, joined_presence, joined_via, "
        "joined_contact_point_id) VALUES (%s, %s, %s, clock_timestamp() - interval '1 day', "
        "%s, 'remote', 'agent', %s) RETURNING id",
        (org, queue, party, tomorrow, contact),
    )


def task_purposes(conn: PgConnection, entry: UUID) -> list[str]:
    return [
        cast(str, row[0])
        for row in conn.execute(
            "SELECT purpose FROM request_engine.communication_tasks "
            "WHERE source_kind = 'QueueEntry' AND source_id = %s ORDER BY purpose",
            (entry,),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_delay_day_before_and_closed_day_tell_each_turn_once(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "queue-notices")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    rosa = turn_party(e2e_admin_conn, org, "Rosa", ROSA)
    today = queue_today(e2e_admin_conn, org, queue)
    tomorrow = today + timedelta(days=1)
    zone = queue_zone(e2e_admin_conn, org, queue)
    first = tomorrow_turn_taken_yesterday(e2e_admin_conn, org, queue, juan, tomorrow)
    second = tomorrow_turn_taken_yesterday(e2e_admin_conn, org, queue, ana, tomorrow)
    handler = QueueTurnNoticeHandler(
        PostgresTurnNoticeReader(e2e_session_factory),
        PostgresQueueTurnNoticeIntent(e2e_session_factory),
        closures=PostgresTurnClosureRelease(e2e_session_factory),
    )
    async with client_for(e2e_session_factory, actors) as client:
        policy = (await client.get(f"/v1/queues/{queue}/policy", headers=desk(False))).json()
        policy.pop("queue_id", None)
        policy["expected_revision"] = policy.pop("revision")
        policy["day_before_notice_at"] = "00:00:00"
        stored = await client.put(f"/v1/queues/{queue}/policy", json=policy, headers=desk())
        assert stored.status_code == 200, stored.text
        delay = await client.post(
            f"/v1/queues/{queue}/delays",
            json={
                "service_date": tomorrow.isoformat(),
                "starts_at_local": "10:00",
                "reason": "congreso",
            },
            headers=desk(),
        )
        assert delay.status_code == 201, delay.text
        assert delay.json()["affected_turns"] == 2
        # Taken after the report: the conversation already told Rosa the new start.
        late = await remote_join_on(client, queue, rosa, ROSA, tomorrow)
        ticket = await client.get(
            f"/v1/queue-entries/{late['id']}/ticket", headers=turn_headers(ROSA)
        )
        assert ticket.status_code == 200, ticket.text
        assert datetime.fromisoformat(ticket.json()["reported_start_at"]) == datetime(
            tomorrow.year, tomorrow.month, tomorrow.day, 10, 0, tzinfo=zone
        )

    created = await handler.notify_queue(org, queue)
    again = await handler.notify_queue(org, queue)
    assert again == 0
    assert created == 4
    assert task_purposes(e2e_admin_conn, first) == [
        "queue_session_delayed",
        "queue_turn_day_before",
    ]
    assert task_purposes(e2e_admin_conn, second) == [
        "queue_session_delayed",
        "queue_turn_day_before",
    ]
    assert task_purposes(e2e_admin_conn, UUID(late["id"])) == []
    context = e2e_admin_conn.execute(
        "SELECT render_context FROM request_engine.communication_tasks "
        "WHERE source_id = %s AND purpose = 'queue_turn_day_before'",
        (first,),
    ).fetchone()
    assert context is not None
    day_before = cast(dict[str, Any], context[0])
    assert (day_before["ticket_number"], day_before["service_date"]) == (1, tomorrow.isoformat())
    assert day_before["reported_start_at"] is not None
    assert "congreso" not in json.dumps(day_before)

    # The location closes all of tomorrow: tomorrow's waiting turns are released and told.
    today_turn = turn_party(e2e_admin_conn, org, "Hoy", OTHER)
    async with client_for(e2e_session_factory, actors) as client:
        kept = await remote_join(client, queue, today_turn, OTHER)
    start = datetime.combine(tomorrow, datetime.min.time(), zone)
    closure = uuid4()
    event = OutboxEvent(
        id=uuid4(),
        organization_id=org,
        event_type="catalog.location_closed.v1",
        schema_version=1,
        aggregate_kind="LocationHoursException",
        aggregate_id=closure,
        payload={
            "location_id": str(sandbox.location_id),
            "exception_id": str(closure),
            "start_at": start.isoformat(),
            "end_at": (start + timedelta(days=1)).isoformat(),
        },
    )
    await handler.handle_closure(event)
    await handler.handle_closure(event)
    released = e2e_admin_conn.execute(
        "SELECT e.id, e.status FROM request_engine.queue_entry_releases r "
        "JOIN request_engine.queue_entries e ON e.id = r.queue_entry_id "
        "WHERE r.closure_id = %s ORDER BY e.ticket_number",
        (closure,),
    ).fetchall()
    assert {row[0] for row in released} == {first, second, UUID(late["id"])}
    assert {row[1] for row in released} == {"cancelled"}
    for entry in (first, second, UUID(late["id"])):
        assert task_purposes(e2e_admin_conn, entry).count("queue_turn_released") == 1
    assert e2e_admin_conn.execute(
        "SELECT status FROM request_engine.queue_entries WHERE id = %s", (kept["id"],)
    ).fetchone() == ("waiting",)


async def remote_join_on(
    client: AsyncClient, queue: UUID, party: UUID, number: str, day: date
) -> dict[str, Any]:
    response = await join_on(client, queue, party, number, day, None)
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


@pytest.mark.asyncio
async def test_staff_list_groups_by_session_and_reads_a_later_day(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """The board groups turns by session and lists a later day by name (ADR 0030).

    Plausible defects: two «#1» without their session; a later day answering only counts
    (or today's turns); a past day or a day beyond advance_days listed; another tenant
    reading the queue.
    """

    sandbox, actors = world(e2e_admin_conn, "queue-staff-days")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    rosa = turn_party(e2e_admin_conn, org, "Rosa", ROSA)
    today = queue_today(e2e_admin_conn, org, queue)
    later = today + timedelta(days=3)
    every_day = [1, 2, 3, 4, 5, 6, 7]
    foreign, foreign_actors = world(e2e_admin_conn, "queue-staff-days-foreign")
    actors["foreign"] = foreign_actors["staff"]
    async with client_for(e2e_session_factory, actors) as client:
        morning = await create_session(
            client, queue, display_name="Mañana", iso_weekdays=every_day, starts_at="00:00"
        )
        afternoon = await create_session(
            client, queue, display_name="Tarde", iso_weekdays=every_day, starts_at="12:00"
        )
        for party, session_id, day, presence in (
            (juan, morning["queue_session_id"], today, "on_site"),
            (ana, afternoon["queue_session_id"], today, "on_site"),
            (rosa, morning["queue_session_id"], later, "remote"),
        ):
            issued = await client.post(
                f"/v1/queues/{queue}/turns",
                json={
                    "subject_party_id": str(party),
                    "presence": presence,
                    "service_date": day.isoformat(),
                    "queue_session_id": session_id,
                },
                headers=desk(),
            )
            assert issued.status_code == 201, issued.text

        board = await client.get(f"/v1/queues/{queue}/staff", headers=desk(False))
        assert board.status_code == 200, board.text
        rows = {
            (item["subject_display_name"], item["session_display_name"]): item
            for item in board.json()
        }
        assert set(rows) == {("Juan", "Mañana"), ("Ana", "Tarde")}
        assert {item["ticket_number"] for item in board.json()} == {1}
        assert rows[("Juan", "Mañana")]["queue_session_id"] == morning["queue_session_id"]
        assert rows[("Ana", "Tarde")]["service_date"] == today.isoformat()

        ahead = await client.get(
            f"/v1/queues/{queue}/staff",
            params={"service_date": later.isoformat()},
            headers=desk(False),
        )
        assert ahead.status_code == 200, ahead.text
        assert [
            (item["subject_display_name"], item["session_display_name"], item["ticket_number"])
            for item in ahead.json()
        ] == [("Rosa", "Mañana", 1)]
        assert ahead.json()[0]["service_date"] == later.isoformat()
        assert ahead.json()[0]["present"] is False
        assert ahead.json()[0]["order_position"] == 1

        for day, reason in (
            (today - timedelta(days=1), "past_day"),
            (today + timedelta(days=8), "beyond_advance_days"),
        ):
            refused = await client.get(
                f"/v1/queues/{queue}/staff",
                params={"service_date": day.isoformat()},
                headers=desk(False),
            )
            assert refused.status_code == 422, refused.text
            assert refused.json()["error"]["code"] == "queue_day_range_invalid"
            assert refused.json()["error"]["details"]["reason"] == reason

        other = await client.get(
            f"/v1/queues/{queue}/staff",
            params={"service_date": later.isoformat()},
            headers={"Authorization": "Bearer foreign"},
        )
        # Another tenant's queue lists nothing (unchanged behaviour of this read).
        assert other.status_code == 200, other.text
        assert other.json() == []
    assert foreign.organization_id != org


@pytest.mark.asyncio
async def test_afternoon_turn_is_told_after_the_morning_line_and_never_before_it_starts(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """One line per day, served in order: «la tarde» goes as the morning line moves.

    Protected risk (owner, 2026-11-16): with 16 people in the morning, an afternoon #1
    told «a las 2:00» (or, worse, «a las 11:20», before the afternoon even starts) arrives
    and waits for hours. Plausible defects that must turn this red: the afternoon range
    counted from its own start with the whole morning ahead (2:00 + 16 visits); counted
    from the morning start without the floor (an afternoon turn before 2:00 on a light
    morning); the staff board and the patient's ticket disagreeing.

    Oracle: the queue's configured duration (cold start: no calls yet), the session starts
    and the turn counts; only monotonic and floor relations are asserted, not the
    estimator's own arithmetic.
    """

    sandbox, actors = world(e2e_admin_conn, "queue-afternoon-floor")
    org, queue = sandbox.organization_id, sandbox.queue_id
    duration = e2e_admin_conn.execute(
        "SELECT v.duration_minutes FROM request_engine.service_queues q "
        "JOIN request_engine.offering_versions v "
        "ON v.organization_id = q.organization_id AND v.offering_id = q.offering_id "
        "WHERE q.organization_id = %s AND q.id = %s ORDER BY v.version DESC LIMIT 1",
        (org, queue),
    ).fetchone()
    assert duration is not None and duration[0]
    minutes = int(duration[0])
    zone = queue_zone(e2e_admin_conn, org, queue)
    day = queue_today(e2e_admin_conn, org, queue) + timedelta(days=2)
    afternoon_start = datetime.combine(day, datetime.min.time(), zone).replace(hour=14)
    # Enough morning turns that, at the configured pace (and the 15 % remote no-show
    # prior), the morning line runs past 2:00 - the owner's «16 delante» case or more.
    heavy = max(16, int(6 * 60 / (minutes * 1.15 * 0.85)) + 3)
    every_day = [1, 2, 3, 4, 5, 6, 7]
    async with client_for(e2e_session_factory, actors) as client:
        morning = await create_session(
            client, queue, display_name="Mañana", iso_weekdays=every_day, starts_at="08:00"
        )
        afternoon = await create_session(
            client, queue, display_name="Tarde", iso_weekdays=every_day, starts_at="14:00"
        )

        async def issue(name: str, number: str, session_id: str) -> str:
            party = turn_party(e2e_admin_conn, org, name, number)
            issued = await client.post(
                f"/v1/queues/{queue}/turns",
                json={
                    "subject_party_id": str(party),
                    "presence": "remote",
                    "service_date": day.isoformat(),
                    "queue_session_id": session_id,
                },
                headers=desk(),
            )
            assert issued.status_code == 201, issued.text
            return cast(str, issued.json()["id"])

        async def board() -> dict[str, dict[str, Any]]:
            listed = await client.get(
                f"/v1/queues/{queue}/staff",
                params={"service_date": day.isoformat()},
                headers=desk(False),
            )
            assert listed.status_code == 200, listed.text
            return {cast(str, item["queue_entry_id"]): item for item in listed.json()}

        def at(item: dict[str, Any]) -> datetime:
            value = item["estimated_call_at"]
            assert value is not None, item
            return datetime.fromisoformat(cast(str, value))

        # A light morning: two turns. The afternoon #1 is never before 2:00.
        light = [
            await issue(f"M{i}", f"+1809555{7000 + i:04d}", morning["queue_session_id"])
            for i in range(2)
        ]
        # The patient takes this one by WhatsApp, so the ticket is read as they read it.
        joined = await join_on(
            client,
            queue,
            turn_party(e2e_admin_conn, org, "Tarde Uno", "+18095557900"),
            "+18095557900",
            day,
            afternoon["queue_session_id"],
        )
        assert joined.status_code == 201, joined.text
        first_afternoon = cast(str, joined.json()["id"])
        second_afternoon = await issue("Tarde Dos", "+18095557901", afternoon["queue_session_id"])
        rows = await board()
        assert at(rows[light[0]]) < at(rows[light[1]]) < afternoon_start
        assert at(rows[first_afternoon]) >= afternoon_start
        assert at(rows[second_afternoon]) > at(rows[first_afternoon])
        # Not «2:00 + the whole morning»: the morning was over long before.
        assert at(rows[first_afternoon]) < afternoon_start + timedelta(minutes=minutes)

        ticket = await client.get(
            f"/v1/queue-entries/{first_afternoon}/ticket", headers=turn_headers("+18095557900")
        )
        assert ticket.status_code == 200, ticket.text
        told = ticket.json()
        assert told["ahead"]["total"] == 2  # the whole line ahead, morning included
        assert datetime.fromisoformat(told["estimate"]["likely_at"]) == at(rows[first_afternoon])

        # A heavy morning: the afternoon goes as the line moves, after the last morning turn.
        for i in range(2, heavy):
            await issue(f"M{i}", f"+1809555{7000 + i:04d}", morning["queue_session_id"])
        rows = await board()
        morning_times = sorted(
            at(item)
            for item in rows.values()
            if item["queue_session_id"] == morning["queue_session_id"]
        )
        assert len(morning_times) == heavy
        assert morning_times[-1] > afternoon_start  # the morning really runs past 2:00
        assert at(rows[first_afternoon]) > morning_times[-1]
        assert at(rows[second_afternoon]) > at(rows[first_afternoon])
        told = (
            await client.get(
                f"/v1/queue-entries/{first_afternoon}/ticket",
                headers=turn_headers("+18095557900"),
            )
        ).json()
        assert told["ahead"]["total"] == heavy
        assert datetime.fromisoformat(told["estimate"]["likely_at"]) == at(rows[first_afternoon])
