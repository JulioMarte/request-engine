"""Queue turn notices and the worker's queue-day stream (design ``fila`` Q2).

Protected guarantees: INV-QUEUE-NOTICE-001 (the right turn gets «le están llamando»,
«es el próximo» and «ya casi le toca», each at most once per turn, within the owner's
per-turn cap, and never repeated on replay), INV-QUEUE-ESTIMATE-001 (a range told by a
notice is logged; the log stays advisory), INV-QUEUE-TURN-004 (the worker closes a past
service day nobody touched).

Plausible defects that must turn this red: the called patient not notified (B7: the
``queue.entry_called.v1`` event without a consumer), the next patient computed by
admission instead of the turn order (a remote turn ahead ignored), a replay or the minute
sweep creating a second notice, the cap counting nothing, a told range not logged, the
discovery function leaking rows or the past day left open.

Execution boundary: the real application over ASGI (runtime role) creates the turns and
the call; the worker composition (Queue reader + Communications intent, domain role) and
the queue-day stream (worker role discovery) run as in production on PostgreSQL 18.
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.modules.communications.adapters.db.queue_turn_notice_intent import (
    PostgresQueueTurnNoticeIntent,
)
from request_engine.modules.queue.adapters.db.turn_notice_reader import PostgresTurnNoticeReader
from request_engine.modules.queue.adapters.worker.queue_day import QueueDayRuntime
from request_engine.platform.db.session import SessionFactory

from .operational_support import PgConnection
from .test_queue_turns_http import (
    JUAN,
    call_next_turn,
    desk_check_in,
    remote_join,
    row_id,
    turn_party,
    turn_world,
)

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.invariant]


def _tasks(conn: PgConnection, org: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT source_id, purpose, render_context->>'ticket_number', dedupe_key "
        "FROM request_engine.communication_tasks WHERE organization_id = %s "
        "AND source_kind = 'QueueEntry' ORDER BY purpose, source_id",
        (org,),
    ).fetchall()


@pytest.mark.asyncio
async def test_call_notifies_the_called_the_next_and_the_remote_turn_once(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    from .tenant_sandbox import client_with_actors

    sandbox, actors = turn_world(e2e_admin_conn, "turn-notices")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    first = turn_party(e2e_admin_conn, org, "Ana", "+18095550133")
    later = turn_party(e2e_admin_conn, org, "Luis", "+18095550144")
    handler = QueueTurnNoticeHandler(
        PostgresTurnNoticeReader(e2e_session_factory),
        PostgresQueueTurnNoticeIntent(e2e_session_factory),
    )
    async with client_with_actors(e2e_session_factory, actors) as client:
        ana = await desk_check_in(client, queue, first)  # 1
        remote = await remote_join(client, queue, juan, JUAN)  # 2, at home
        luis = await desk_check_in(client, queue, later)  # 3
        assert await handler.notify_queue(org, queue) == 0  # nobody called yet
        called = await call_next_turn(client, queue)
        assert called is not None and called["id"] == ana["id"]

    assert await handler.notify_queue(org, queue) == 3
    tasks = _tasks(e2e_admin_conn, org)
    assert [(row[0], row[1], row[2]) for row in tasks] == sorted(
        [
            (UUID(ana["id"]), "queue_called", "1"),
            (UUID(remote["id"]), "queue_turn_next", "2"),
            (UUID(remote["id"]), "queue_turn_approaching", "2"),
        ],
        key=lambda item: (item[1], str(item[0])),
    )
    # Luis (#3) has Juan's remote turn ahead: not «es el próximo».
    assert all(row[0] != UUID(luis["id"]) for row in tasks)
    # Replays (outbox retry, the minute sweep) create nothing.
    assert await handler.notify_queue(org, queue) == 0
    assert len(_tasks(e2e_admin_conn, org)) == 3
    told = e2e_admin_conn.execute(
        "SELECT issued_via, earliest_at <= likely_at AND likely_at <= latest_at "
        "FROM request_engine.queue_estimate_log WHERE queue_entry_id = %s",
        (UUID(remote["id"]),),
    ).fetchall()
    assert told == [("notice", True)]
    context = cast(
        dict[str, Any],
        e2e_admin_conn.execute(
            "SELECT render_context FROM request_engine.communication_tasks "
            "WHERE source_id = %s AND purpose = 'queue_turn_approaching'",
            (UUID(remote["id"]),),
        ).fetchone()[0],  # type: ignore[index]
    )
    assert context["present"] is False
    assert context["now_serving_number"] == 1
    assert context["earliest_at"] is not None and context["latest_at"] is not None
    channels = e2e_admin_conn.execute(
        "SELECT DISTINCT channel_policy FROM request_engine.communication_tasks "
        "WHERE organization_id = %s",
        (org,),
    ).fetchall()
    assert channels == [({"channels": ["whatsapp"]},)]


@pytest.mark.asyncio
async def test_owner_cap_limits_automatic_notices_per_turn(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    from .tenant_sandbox import client_with_actors

    sandbox, actors = turn_world(e2e_admin_conn, "turn-notice-cap")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    first = turn_party(e2e_admin_conn, org, "Ana", None)
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.service_queue_policies (organization_id, "
        "service_queue_id, ordering, remote_tickets, on_site_reserved_percent, "
        "max_tickets_per_contact_per_day, missed_turn, approaching_ahead_present, "
        "approaching_lead_minutes, max_auto_notices_per_ticket, updated_by_principal_id) "
        "VALUES (%s, %s, 'arrival', true, 30, 2, 'keep_place', 2, 45, 1, %s)",
        (org, queue, sandbox.principal_id),
    )
    handler = QueueTurnNoticeHandler(
        PostgresTurnNoticeReader(e2e_session_factory),
        PostgresQueueTurnNoticeIntent(e2e_session_factory),
    )
    async with client_with_actors(e2e_session_factory, actors) as client:
        await desk_check_in(client, queue, first)
        remote = await remote_join(client, queue, juan, JUAN)
        await call_next_turn(client, queue)
    await handler.notify_queue(org, queue)
    juan_tasks = [row for row in _tasks(e2e_admin_conn, org) if row[0] == UUID(remote["id"])]
    assert len(juan_tasks) == 1  # «es el próximo» or «ya casi», never both under cap 1


@pytest.mark.asyncio
async def test_queue_day_stream_closes_a_past_day_nobody_touched(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    sandbox, _ = turn_world(e2e_admin_conn, "turn-day-stream")
    org, queue = sandbox.organization_id, sandbox.queue_id
    stale = row_id(
        e2e_admin_conn,
        "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
        "subject_party_id, joined_presence, admitted_at) VALUES (%s, %s, %s, 'remote', "
        "clock_timestamp() - interval '3 days') RETURNING id",
        (org, queue, turn_party(e2e_admin_conn, org, f"Ayer {uuid4().hex[:4]}", None)),
    )
    seen: list[tuple[UUID, UUID]] = []

    async def on_scope(organization_id: UUID, queue_id: UUID) -> None:
        seen.append((organization_id, queue_id))

    runtime = QueueDayRuntime(e2e_worker_session_factory, e2e_session_factory, on_scope)
    await runtime.run_once()
    assert (org, queue) in seen
    assert e2e_admin_conn.execute(
        "SELECT status, day_closed_at IS NOT NULL FROM request_engine.queue_entries WHERE id = %s",
        (stale,),
    ).fetchone() == ("no_show", True)
