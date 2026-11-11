"""F7g: a desk placement and ``call_next`` serialize on the service-queue lock.

Protected guarantee: INV-QUEUE-ORDER-001 (an order fact is written under the queue lock,
so ``call_next`` sees all of a placement or none of it).

Plausible defects that must turn this red: the placement written without the queue
lock (``call_next`` reads the old order and calls the head while the desk's placement
before that head also commits, leaving a placement anchored on a called turn), or the
anchor checked outside the lock (two outcomes at once, two call events).

Execution boundary: two independent runtime-role transactions held behind a third
connection's lock on the ServiceQueue row, released together (deterministic barrier on
``pg_stat_activity`` lock waits), PostgreSQL 18.
"""

from uuid import uuid4

import pytest

from request_engine.modules.queue.adapters.db.queue_order_commands import (
    PostgresQueueOrderCommands,
)
from request_engine.modules.queue.adapters.db.service_queue_commands import (
    PostgresServiceQueueCommands,
)
from request_engine.modules.queue.application.commands.call_next import CallNextCommand, call_next
from request_engine.modules.queue.application.commands.queue_order import PlaceTurnCommand
from request_engine.modules.queue.application.triage_errors import QueueAnchorInvalid
from request_engine.modules.queue.contracts.queue_order import QueueOrderResult
from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.db.session import SessionFactory

from .triage_race_support import race_behind_queue_lock
from .triage_scenario import PgConnection, create_world


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.concurrency
@pytest.mark.invariant
async def test_place_before_the_head_and_call_next_serialize(
    admin_conn: PgConnection,
    app_session_factory: SessionFactory,
) -> None:
    organization_id, principal_id, queue_id, entries = create_world(admin_conn, 3)
    head, last = entries[0], entries[2]
    call_result, place_result = await race_behind_queue_lock(
        admin_conn,
        organization_id,
        queue_id,
        call_next(
            PostgresServiceQueueCommands(app_session_factory),
            CallNextCommand(
                organization_id=organization_id,
                principal_id=principal_id,
                queue_id=queue_id,
                idempotency_key=f"call-{uuid4().hex}",
            ),
        ),
        PostgresQueueOrderCommands(app_session_factory).place(
            PlaceTurnCommand(
                organization_id=organization_id,
                principal_id=principal_id,
                queue_entry_id=last,
                before_queue_entry_id=head,
                expected_revision=1,
                idempotency_key=f"place-{uuid4().hex}",
            )
        ),
    )
    called = admin_conn.execute(
        "SELECT id FROM request_engine.queue_entries "
        "WHERE organization_id = %s AND status = 'called'",
        (organization_id,),
    ).fetchall()
    facts = admin_conn.execute(
        "SELECT count(*) FROM request_engine.queue_entry_placements WHERE organization_id = %s",
        (organization_id,),
    ).fetchone()
    events = admin_conn.execute(
        "SELECT count(*) FROM request_engine.outbox_messages "
        "WHERE organization_id = %s AND event_type = 'queue.entry_called.v1'",
        (organization_id,),
    ).fetchone()
    assert events == (1,)
    assert isinstance(call_result, QueueEntry)
    if isinstance(place_result, QueueOrderResult):
        # The placement committed first: the placed turn is the one called.
        assert place_result.position == 1
        assert called == [(last,)] and call_result.id == last
        assert facts == (1,)
    else:
        # The call committed first: the anchor is no longer waiting, nothing is written.
        assert isinstance(place_result, QueueAnchorInvalid)
        assert place_result.reason == "not_waiting"
        assert called == [(head,)] and call_result.id == head
        assert facts == (0,)
        assert admin_conn.execute(
            "SELECT revision FROM request_engine.queue_entries WHERE id = %s", (last,)
        ).fetchone() == (1,)
