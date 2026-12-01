"""Queue turns by WhatsApp: number, presence, service day and the one «ahead» (Q0+Q1).

Protected guarantees: INV-QUEUE-TURN-001 (readable number per queue and day, never
reused, consecutive under concurrency), INV-QUEUE-TURN-002 (a remote turn is never
called while away and keeps its place: on arrival it is next), INV-QUEUE-TURN-003
(remote admission respects intake stop, opening time, caps and turns per number;
the holder's number only reaches the holder's own turns), INV-QUEUE-TURN-004 (a past
service day never blocks or inflates today: closed by the next touch), INV-QUEUE-TURN-005
(one definition of «ahead»: staff status, client ticket and live-capacity agree), and
INV-QUEUE-ATTENDANCE-001 (in-person arrival records the appointment's attendance, so
the automatic no-show cannot mark a present patient absent).

Plausible defects that must turn this red: ``queue.join`` creating a turn while intake
is stopped (B3) or marking a remote client present; call_next calling a remote turn
still at home, or the passed turn losing its place on arrival; another number reading
or arriving the holder's turn; yesterday's waiting entry blocking today (B4) or still
waiting after a touch; a called patient who was there closed as cancelled (the owner's
numbers say nobody was attended) or one who never came closed as served;
``queue.status`` and the ticket disagreeing on «ahead» with a held and a skipped entry
(B2); two concurrent joins getting the same number; the
automatic no-show marking a patient who checked in to the queue (B1); an appointment
whose hour has come still waiting behind earlier walk-ins (B11).

Execution boundary: the real application over ASGI with the runtime role on
PostgreSQL 18. Preconditions (tenant, parties, contact points, a stopped intake, a past
day's entry, a reservation that has started) use the admin connection; outcomes are
read back from authoritative rows.
"""

import asyncio
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

JUAN, ANA, OTHER = "+18095550111", "+18095550122", "+18095550199"
AGENT = frozenset(
    {
        "queue.join",
        "queue.status",
        "queue.leave",
        "queue.read_own",
        "queue.arrive",
        "channels.attest_inbound_contact",
    }
)
STAFF = frozenset(
    {
        "queue.check_in",
        "queue.call_next",
        "queue.staff_read",
        "queue.skip",
        "queue.recall_hold",
        "queue.read_configuration",
        "queue.configure_policy",
        "queue.status",
        "queue.subject_override",
    }
)


def row_id(conn: PgConnection, sql: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def turn_party(conn: PgConnection, org: UUID, name: str, number: str | None) -> UUID:
    party = row_id(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', %s) RETURNING id",
        (org, name),
    )
    if number is not None:
        conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator')",
            (org, party, number),
        )
    return party


def turn_world(conn: PgConnection, prefix: str) -> tuple[TenantSandbox, dict[str, ActorContext]]:
    sandbox = seed_tenant_sandbox(conn, prefix)
    # No opening hours: the time gate is proven separately through the policy, so the
    # suite does not depend on the weekday or hour it runs at.
    conn.execute(
        "DELETE FROM request_engine.location_operational_hours WHERE organization_id = %s",
        (sandbox.organization_id,),
    )
    agent_id = row_id(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
        (sandbox.organization_id, f"turns-{uuid4().hex}"),
    )
    actors = {
        "agent": ActorContext(
            organization_id=sandbox.organization_id,
            principal_id=agent_id,
            capabilities=AGENT,
            principal_kind=PrincipalKind.AGENT,
        ),
        "staff": ActorContext(
            organization_id=sandbox.organization_id,
            principal_id=sandbox.principal_id,
            capabilities=STAFF,
        ),
    }
    return sandbox, actors


def turn_headers(
    contact: str | None = None, token: str = "agent", key: bool = False
) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


async def remote_join(
    client: AsyncClient, queue_id: UUID, party: UUID, number: str
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/queues/{queue_id}/join",
        json={"subject_party_id": str(party), "presence": "remote"},
        headers=turn_headers(number, key=True),
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def desk_check_in(client: AsyncClient, queue_id: UUID, party: UUID) -> dict[str, Any]:
    response = await client.post(
        f"/v1/queues/{queue_id}/check-in",
        json={"subject_party_id": str(party)},
        headers=turn_headers(token="staff", key=True),
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def call_next_turn(client: AsyncClient, queue_id: UUID) -> dict[str, Any] | None:
    response = await client.post(
        f"/v1/queues/{queue_id}/call-next", headers=turn_headers(token="staff", key=True)
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any] | None, response.json())


async def mine_tickets(client: AsyncClient, number: str) -> list[dict[str, Any]]:
    response = await client.get("/v1/queue-tickets/mine", headers=turn_headers(number))
    assert response.status_code == 200, response.text
    return cast(list[dict[str, Any]], response.json())


@pytest.mark.asyncio
async def test_remote_turn_waits_at_home_keeps_its_place_and_is_next_on_arrival(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-remote")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    walk_in = turn_party(e2e_admin_conn, org, "Pedro", None)
    late = turn_party(e2e_admin_conn, org, "Rosa", None)
    turn_party(e2e_admin_conn, org, "Otro", OTHER)
    async with client_with_actors(e2e_session_factory, actors) as client:
        assert (
            await client.get("/v1/queue-tickets/mine", headers=turn_headers())
        ).status_code == 400
        joined = await remote_join(client, queue, juan, JUAN)
        assert (joined["ticket_number"], joined["present"]) == (1, False)
        assert (await desk_check_in(client, queue, walk_in))["ticket_number"] == 2
        assert (await desk_check_in(client, queue, late))["ticket_number"] == 3

        # The professional never waits for somebody at home: Pedro (#2) is called.
        called = await call_next_turn(client, queue)
        assert called is not None and called["ticket_number"] == 2
        passed = e2e_admin_conn.execute(
            "SELECT status, arrived_at, passed_while_remote_at IS NOT NULL "
            "FROM request_engine.queue_entries WHERE id = %s",
            (joined["id"],),
        ).fetchone()
        assert passed == ("waiting", None, True)

        tickets = await mine_tickets(client, JUAN)
        assert len(tickets) == 1
        ticket = tickets[0]
        assert ticket["ticket_number"] == 1
        assert ticket["now_serving_number"] == 2
        assert ticket["present"] is False and ticket["passed_while_remote"] is True
        assert ticket["ahead"] == {"total": 0, "on_site": 0, "remote": 0}
        assert ticket["estimate"]["state"] in {"cold_start", "known", "doctor_not_started"}
        assert ticket["subject_display_name"] == "Juan"

        # Another number can neither read nor arrive Juan's turn, nor list it.
        assert await mine_tickets(client, OTHER) == []
        foreign = await client.get(
            f"/v1/queue-entries/{joined['id']}/ticket", headers=turn_headers(OTHER)
        )
        assert foreign.status_code == 403, foreign.text
        foreign_arrive = await client.post(
            f"/v1/queue-entries/{joined['id']}/arrive",
            json={"expected_revision": ticket["expected_revision"]},
            headers=turn_headers(OTHER, key=True),
        )
        assert foreign_arrive.status_code == 403, foreign_arrive.text

        arrived = await client.post(
            f"/v1/queue-entries/{joined['id']}/arrive",
            json={"expected_revision": ticket["expected_revision"]},
            headers=turn_headers(JUAN, key=True),
        )
        assert arrived.status_code == 200, arrived.text
        assert arrived.json()["present"] is True
        assert arrived.json()["ticket_number"] == 1

        # keep_place: Juan (#1, admitted first) goes before Rosa (#3), who was present.
        nxt = await call_next_turn(client, queue)
        assert nxt is not None and nxt["ticket_number"] == 1
        third = await call_next_turn(client, queue)
        assert third is not None and third["ticket_number"] == 3

    events = e2e_admin_conn.execute(
        "SELECT event_type FROM request_engine.outbox_messages "
        "WHERE organization_id = %s AND aggregate_id = %s ORDER BY id",
        (org, UUID(joined["id"])),
    ).fetchall()
    assert [row[0] for row in events] == [
        "queue.entry_joined.v1",
        "queue.entry_arrived.v1",
        "queue.entry_called.v1",
    ]


@pytest.mark.asyncio
async def test_remote_join_respects_intake_stop_but_a_held_turn_still_checks_in(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-intake")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    async with client_with_actors(e2e_session_factory, actors) as client:
        held = await remote_join(client, queue, juan, JUAN)
        e2e_admin_conn.execute(
            "UPDATE request_engine.service_queue_intake_controls "
            "SET accepting = false, reason = 'llena', revision = revision + 1 "
            "WHERE organization_id = %s AND service_queue_id = %s",
            (org, queue),
        )
        refused = await client.post(
            f"/v1/queues/{queue}/join",
            json={"subject_party_id": str(ana), "presence": "remote"},
            headers=turn_headers(ANA, key=True),
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "queue_intake_stopped"
        assert e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.queue_entries WHERE subject_party_id = %s",
            (ana,),
        ).fetchone() == (0,)
        # Juan already holds a turn: the desk checks him in (same turn, now present).
        arrived = await desk_check_in(client, queue, juan)
        assert arrived["id"] == held["id"]
        assert arrived["ticket_number"] == 1 and arrived["arrived_at"] is not None


@pytest.mark.asyncio
async def test_policy_caps_and_opening_time_gate_remote_turns(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-caps")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    walk_in = turn_party(e2e_admin_conn, org, "Pedro", None)
    second_queue = row_id(
        e2e_admin_conn,
        "INSERT INTO request_engine.service_queues (organization_id, location_id, queue_key, "
        "display_name) VALUES (%s, %s, %s, 'Segunda') RETURNING id",
        (org, sandbox.location_id, f"second-{uuid4().hex}"),
    )
    policy = {
        "ordering": "appointment_first",
        "remote_tickets": True,
        "remote_open_at": None,
        "on_site_reserved_percent": 50,
        "daily_cap": 2,
        "max_tickets_per_contact_per_day": 1,
        "missed_turn": "keep_place",
        "approaching_ahead_present": 2,
        "approaching_lead_minutes": 45,
        "max_auto_notices_per_ticket": 4,
    }
    async with client_with_actors(e2e_session_factory, actors) as client:
        defaults = await client.get(
            f"/v1/queues/{queue}/policy", headers=turn_headers(token="staff")
        )
        assert defaults.status_code == 200, defaults.text
        # The owner defaults (2026-11-10/11) apply until something is stored.
        assert defaults.json()["revision"] == 0
        assert defaults.json()["on_site_reserved_percent"] == 30
        assert defaults.json()["ordering"] == "appointment_first"
        stored = await client.put(
            f"/v1/queues/{queue}/policy",
            json={**policy, "expected_revision": 0},
            headers=turn_headers(token="staff", key=True),
        )
        assert stored.status_code == 200, stored.text
        assert stored.json()["revision"] == 1
        stale = await client.put(
            f"/v1/queues/{queue}/policy",
            json={**policy, "expected_revision": 0},
            headers=turn_headers(token="staff", key=True),
        )
        assert stale.status_code == 409

        await remote_join(client, queue, juan, JUAN)
        # remote cap = 2 * (100 - 50) % = 1
        second = await client.post(
            f"/v1/queues/{queue}/join",
            json={"subject_party_id": str(ana), "presence": "remote"},
            headers=turn_headers(ANA, key=True),
        )
        assert second.status_code == 409
        assert second.json()["error"]["details"]["reason"] == "remote_cap_reached"
        # The walk-in reserve is for the desk: an in-person check-in still gets a number.
        assert (await desk_check_in(client, queue, walk_in))["ticket_number"] == 2
        # Turns per number count across the business's queues (default policy there).
        other_queue = await client.post(
            f"/v1/queues/{second_queue}/join",
            json={"subject_party_id": str(juan), "presence": "remote"},
            headers=turn_headers(JUAN, key=True),
        )
        assert other_queue.status_code == 201, other_queue.text
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.service_queue_policies (organization_id, "
            "service_queue_id, ordering, remote_tickets, remote_open_at, "
            "on_site_reserved_percent, max_tickets_per_contact_per_day, missed_turn, "
            "approaching_ahead_present, approaching_lead_minutes, max_auto_notices_per_ticket, "
            "updated_by_principal_id) VALUES (%s, %s, 'arrival', true, '23:59:59', 0, 2, "
            "'keep_place', 2, 45, 4, %s)",
            (org, second_queue, sandbox.principal_id),
        )
        not_open = await client.post(
            f"/v1/queues/{second_queue}/join",
            json={"subject_party_id": str(ana), "presence": "remote"},
            headers=turn_headers(ANA, key=True),
        )
        assert not_open.status_code == 409
        details = not_open.json()["error"]["details"]
        assert details["reason"] == "remote_turns_not_open_yet"
        assert details["opens_at_local"] == "23:59"
        # A stored policy without advance_days (0 = today only, ADR 0030) takes no later
        # day; a queue without a stored policy takes 7 days ahead, not 2099.
        for target, reason in (
            (second_queue, "future_day_not_supported"),
            (queue, "beyond_advance_days"),
        ):
            future = await client.post(
                f"/v1/queues/{target}/join",
                json={
                    "subject_party_id": str(ana),
                    "presence": "remote",
                    "service_date": "2099-01-01",
                },
                headers=turn_headers(ANA, key=True),
            )
            assert future.status_code == 409
            assert future.json()["error"]["details"]["reason"] == reason


@pytest.mark.asyncio
async def test_contact_cap_counts_turns_taken_from_one_number_today(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-contact")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    queues = [
        row_id(
            e2e_admin_conn,
            "INSERT INTO request_engine.service_queues (organization_id, location_id, "
            "queue_key, display_name) VALUES (%s, %s, %s, %s) RETURNING id",
            (org, sandbox.location_id, f"q{index}-{uuid4().hex}", f"Fila {index}"),
        )
        for index in range(2)
    ]
    async with client_with_actors(e2e_session_factory, actors) as client:
        await remote_join(client, queue, juan, JUAN)
        await remote_join(client, queues[0], juan, JUAN)
        third = await client.post(
            f"/v1/queues/{queues[1]}/join",
            json={"subject_party_id": str(juan), "presence": "remote"},
            headers=turn_headers(JUAN, key=True),
        )
        assert third.status_code == 409, third.text
        assert third.json()["error"]["details"]["reason"] == "contact_ticket_cap_reached"


@pytest.mark.asyncio
async def test_a_past_service_day_is_closed_and_never_blocks_today(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-day")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    stayed = turn_party(e2e_admin_conn, org, "Marta", None)
    yesterday_remote = row_id(
        e2e_admin_conn,
        "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
        "subject_party_id, joined_presence, admitted_at) "
        "VALUES (%s, %s, %s, 'remote', clock_timestamp() - interval '2 days') RETURNING id",
        (org, queue, juan),
    )
    yesterday_present = row_id(
        e2e_admin_conn,
        "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
        "subject_party_id, admitted_at) "
        "VALUES (%s, %s, %s, clock_timestamp() - interval '2 days') RETURNING id",
        (org, queue, stayed),
    )
    # The office only says «llama al siguiente»: these two were called that day and
    # nobody started a ServiceSession. Seen was there; Late held a remote turn, was
    # called and never came (simulated week 2026-11: every attended turn ended cancelled).
    seen = turn_party(e2e_admin_conn, org, "Seen", None)
    late = turn_party(e2e_admin_conn, org, "Late", None)
    called_present = row_id(
        e2e_admin_conn,
        "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
        "subject_party_id, admitted_at) "
        "VALUES (%s, %s, %s, clock_timestamp() - interval '2 days') RETURNING id",
        (org, queue, seen),
    )
    called_absent = row_id(
        e2e_admin_conn,
        "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
        "subject_party_id, joined_presence, admitted_at) "
        "VALUES (%s, %s, %s, 'remote', clock_timestamp() - interval '2 days') RETURNING id",
        (org, queue, late),
    )
    e2e_admin_conn.execute(
        "UPDATE request_engine.queue_entries SET status = 'called', "
        "called_at = admitted_at + interval '10 minutes', revision = revision + 1 "
        "WHERE id = ANY(%s)",
        ([called_present, called_absent],),
    )
    past_day_row = e2e_admin_conn.execute(
        "SELECT service_date FROM request_engine.queue_entries WHERE id = %s",
        (called_present,),
    ).fetchone()
    assert past_day_row is not None
    past_day = past_day_row[0]
    actors["owner"] = ActorContext(
        organization_id=org,
        principal_id=sandbox.principal_id,
        capabilities=frozenset({"queue.read_metrics"}),
    )
    async with client_with_actors(e2e_session_factory, actors) as client:
        today = await remote_join(client, queue, juan, JUAN)
        assert today["ticket_number"] == 1  # numbering restarts each service day
        metrics = await client.get(
            f"/v1/queues/{queue}/metrics",
            params={"from_date": str(past_day), "to_date": str(past_day)},
            headers=turn_headers(token="owner"),
        )
        assert metrics.status_code == 200, metrics.text
    rows = dict(
        e2e_admin_conn.execute(
            "SELECT id, status FROM request_engine.queue_entries "
            "WHERE id = ANY(%s) AND day_closed_at IS NOT NULL",
            ([yesterday_remote, yesterday_present, called_present, called_absent],),
        ).fetchall()
    )
    assert rows == {
        yesterday_remote: "no_show",
        yesterday_present: "cancelled",
        called_present: "completed",
        called_absent: "no_show",
    }
    # Served by the close, not by Delivery: no execution times are invented.
    assert e2e_admin_conn.execute(
        "SELECT service_started_at, completed_at FROM request_engine.queue_entries WHERE id = %s",
        (called_present,),
    ).fetchone() == (None, None)
    closed = e2e_admin_conn.execute(
        "SELECT payload FROM request_engine.outbox_messages "
        "WHERE organization_id = %s AND event_type = 'queue.day_closed.v1'",
        (org,),
    ).fetchall()
    assert len(closed) == 1
    assert closed[0][0]["remote_never_arrived"] == 2
    assert closed[0][0]["present_not_served"] == 1
    assert closed[0][0]["called_and_present"] == 1
    # The owner's numbers of that day say one patient was attended.
    days = metrics.json()["days"]
    assert len(days) == 1
    assert (days[0]["turns_given"], days[0]["called"], days[0]["served"]) == (4, 2, 1)
    assert (days[0]["no_show"], days[0]["cancelled"]) == (2, 1)


@pytest.mark.asyncio
async def test_staff_status_client_ticket_and_live_capacity_agree_on_ahead(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-ahead")
    org, queue = sandbox.organization_id, sandbox.queue_id
    people = [turn_party(e2e_admin_conn, org, f"P{index}", None) for index in range(3)]
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        entries = [await desk_check_in(client, queue, party) for party in people]
        mine = await remote_join(client, queue, juan, JUAN)
        skipped = await client.post(
            f"/v1/queue-entries/{entries[0]['id']}/skip",
            json={"reason": "no_response", "expected_revision": entries[0]["revision"]},
            headers=turn_headers(token="staff", key=True),
        )
        assert skipped.status_code == 200, skipped.text
        held = await client.post(
            f"/v1/queue-entries/{entries[1]['id']}/recall-hold",
            json={
                "condition_kind": "until_customer_initiates",
                "expected_revision": entries[1]["revision"],
                "reason": "fue a buscar resultados",
            },
            headers=turn_headers(token="staff", key=True),
        )
        assert held.status_code == 200, held.text
        status = await client.get(
            f"/v1/queues/{queue}/status",
            params={"subject_party_id": str(juan)},
            headers=turn_headers(token="staff"),
        )
        assert status.status_code == 200, status.text
        ticket = await client.get(
            f"/v1/queue-entries/{mine['id']}/ticket", headers=turn_headers(JUAN)
        )
        assert ticket.status_code == 200, ticket.text
    # Independent oracle: skipped (P0) and P2 are ahead, the held P1 is parked.
    assert status.json()["entries_ahead"] == 2
    assert ticket.json()["ahead"] == {"total": 2, "on_site": 2, "remote": 0}


@pytest.mark.asyncio
async def test_concurrent_joins_get_distinct_consecutive_numbers(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-race")
    org, queue = sandbox.organization_id, sandbox.queue_id
    people = [turn_party(e2e_admin_conn, org, f"C{index}", None) for index in range(20)]
    async with client_with_actors(e2e_session_factory, actors) as client:
        results = await asyncio.gather(
            *(
                client.post(
                    f"/v1/queues/{queue}/check-in",
                    json={"subject_party_id": str(party)},
                    headers=turn_headers(token="staff", key=True),
                )
                for party in people
            )
        )
    assert all(result.status_code == 201 for result in results)
    numbers = sorted(result.json()["ticket_number"] for result in results)
    assert numbers == list(range(1, 21))
    assert e2e_admin_conn.execute(
        "SELECT last_number FROM request_engine.queue_day_counters "
        "WHERE organization_id = %s AND service_queue_id = %s",
        (org, queue),
    ).fetchone() == (20,)


def started_reservation(conn: PgConnection, sandbox: TenantSandbox, party: UUID) -> UUID:
    assignment = row_id(
        conn,
        "SELECT id FROM request_engine.resource_location_assignments "
        "WHERE organization_id = %s AND resource_id = %s",
        (sandbox.organization_id, sandbox.resource_id),
    )
    with conn.transaction():
        reservation = row_id(
            conn,
            "INSERT INTO request_engine.reservations (organization_id, offering_version_id, "
            "subject_party_id, location_id, during) VALUES (%s, %s, %s, %s, "
            "tstzrange(date_trunc('minute', clock_timestamp()) - interval '10 minutes', "
            "date_trunc('minute', clock_timestamp()) + interval '20 minutes', '[)')) "
            "RETURNING id",
            (sandbox.organization_id, sandbox.offering_version_id, party, sandbox.location_id),
        )
        conn.execute(
            "INSERT INTO request_engine.capacity_claims (organization_id, resource_id, "
            "requirement_id, reservation_id, resource_location_assignment_id, during, quantity) "
            "SELECT organization_id, %s, %s, id, %s, during, 1 "
            "FROM request_engine.reservations WHERE id = %s",
            (sandbox.resource_id, sandbox.requirement_id, assignment, reservation),
        )
    return reservation


@pytest.mark.asyncio
async def test_appointment_whose_hour_came_goes_first_and_arrival_is_attendance(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "turns-appointment")
    org, queue = sandbox.organization_id, sandbox.queue_id
    walk_ins = [turn_party(e2e_admin_conn, org, f"W{index}", None) for index in range(2)]
    patient = turn_party(e2e_admin_conn, org, "Con cita", None)
    reservation = started_reservation(e2e_admin_conn, sandbox, patient)
    async with client_with_actors(e2e_session_factory, actors) as client:
        for party in walk_ins:
            await desk_check_in(client, queue, party)
        booked = await client.post(
            f"/v1/queues/{queue}/check-in",
            json={"subject_party_id": str(patient), "reservation_id": str(reservation)},
            headers=turn_headers(token="staff", key=True),
        )
        assert booked.status_code == 201, booked.text
        assert booked.json()["ticket_number"] == 3
        first = await call_next_turn(client, queue)
    # Owner default appointment_first: the appointment's hour came, so #3 goes first.
    assert first is not None and first["id"] == booked.json()["id"]
    assert e2e_admin_conn.execute(
        "SELECT status, source_key FROM request_engine.reservation_attendance "
        "WHERE reservation_id = %s",
        (reservation,),
    ).fetchone() == ("checked_in", "queue:arrival")
    # The no-show evaluation it would have scheduled can no longer mark this patient.
    assert e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions WHERE subject_id = %s "
        "AND owner_module = 'booking' AND status = 'pending'",
        (reservation,),
    ).fetchone() == (0,)


@pytest.mark.asyncio
async def test_ticket_tells_the_client_his_own_queue_missed_turn_rule(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Audit 2026-12-01: «llego tarde» is answered with the rule of HIS queue. The
    assistant cannot read the operator policy (queue.read_configuration), so the ticket it
    reads (queue_tickets_list_mine) carries missed_turn. Defects: the field missing, a
    hardcoded value, or another queue's rule."""

    sandbox, actors = turn_world(e2e_admin_conn, "turns-missed-rule")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        await remote_join(client, queue, juan, JUAN)
        # The assistant has no operator read of the policy itself.
        denied = await client.get(f"/v1/queues/{queue}/policy", headers=turn_headers())
        assert denied.status_code == 403
        (ticket,) = await mine_tickets(client, JUAN)
        assert ticket["missed_turn"] == "keep_place"  # the owner default

        current = await client.get(
            f"/v1/queues/{queue}/policy", headers=turn_headers(token="staff")
        )
        assert current.status_code == 200, current.text
        body = {
            key: value
            for key, value in current.json().items()
            if key not in {"revision", "queue_id", "configured"}
        }
        stored = await client.put(
            f"/v1/queues/{queue}/policy",
            json={**body, "missed_turn": "lose_place", "expected_revision": 0},
            headers=turn_headers(token="staff", key=True),
        )
        assert stored.status_code == 200, stored.text
        (ticket,) = await mine_tickets(client, JUAN)
        assert ticket["missed_turn"] == "lose_place"
